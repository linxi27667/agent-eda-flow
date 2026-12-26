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
import copy
import heapq
import math
import re
from collections.abc import Mapping, Sequence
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
    ("MIPI_DPHY", re.compile(r"^(MIPI_DPHY\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("MIPI", re.compile(r"^(MIPI\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("HDMI", re.compile(r"^(HDMI\d*|TMDS\d*|EDP\d*|DP\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("PCIE", re.compile(r"^(PCIE\d*(?:_X\d+)?)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("USB3", re.compile(r"^(TYPEC\d*|USB3\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("RGMII", re.compile(r"^(RGMII\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("RMII", re.compile(r"^(RMII\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
    ("ETH", re.compile(r"^(ETH\d*|GMAC\d*|MAC\d*)_[A-Z0-9_]+$", re.IGNORECASE)),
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


_DDR_B0_RE = re.compile(
    r"(?:^|_)(?:DQ[A-D]?[0-7](?:_|$)|R?DQS[A-D]?0[PN]?(?:_|$)|WCK[A-D]?0[PN]?(?:_|$)|DMI?[A-D]?0(?:_|$))",
    re.IGNORECASE,
)
_DDR_B1_RE = re.compile(
    r"(?:^|_)(?:DQ[A-D]?(?:[89]|1[0-5])(?:_|$)|R?DQS[A-D]?1[PN]?(?:_|$)|WCK[A-D]?1[PN]?(?:_|$)|DMI?[A-D]?1(?:_|$))",
    re.IGNORECASE,
)
_DDR_SUBCH_END_RE = re.compile(r"_([A-D])$", re.IGNORECASE)
_DDR_SUBCH_MID_RE = re.compile(r"(?:^|_)(?:DQ|R?DQS|WCK|DMI?|CA)([A-D])\d", re.IGNORECASE)


def _build_topo_group_map(interface_groups: Sequence[Any] | None) -> dict[str, tuple[str, str]]:
    """Map every copper net from discovered `InterfaceGroupSpec`s to `(canonical_group, tier_tag)`.

    Allows unnamed series-resistor nets (e.g. `$4N967`, `$20N1422`, `$7N1346`) and LPDDR5 byte-lanes
    to stay unified in their real electrical interface group across BGA fanout & portal escape.
    """
    out: dict[str, tuple[str, str]] = {}
    if not interface_groups:
        return out
    for grp in interface_groups:
        gname = str(getattr(grp, "name", "") or "").strip()
        if not gname:
            continue
        itype = str(getattr(grp, "interface_type", "") or "").upper()
        tier = ""
        if itype in {"LPDDR5", "LPDDR4X", "DDR"}:
            gu = gname.upper()
            if "BYTE0" in gu or "_B0" in gu:
                tier = "B0"
            elif "BYTE1" in gu or "_B1" in gu:
                tier = "B1"
            elif "CA" in gu or "CK" in gu:
                tier = "CA"
        cnets = getattr(grp, "all_copper_nets", None) or getattr(grp, "copper_nets", None) or ()
        for n in cnets:
            ns = str(n or "").strip()
            if ns and ns not in out:
                out[ns] = (gname, tier)
    return out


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


def _effective_bus_group_key(
    net: str,
    large_ddr_groups: set[str],
    topo_group_map: Mapping[str, tuple[str, str]] | None = None,
) -> tuple[str | None, str]:
    """Return `(group_key, tier_tag)` using topology groups when provided or byte-lane sub-groups for wide DDR."""
    if topo_group_map and net in topo_group_map:
        return topo_group_map[net]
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
    topo_group_map: Mapping[str, tuple[str, str]] | None = None,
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
            gkey, tier = _effective_bus_group_key(net, large_ddr_groups, topo_group_map)
            if gkey is None:
                continue
            grp_balls[gkey].append((bga.designator, ball))
            if tier:
                grp_tier[gkey] = tier
                grp_parent_ddr[gkey] = classify_bga_bus_group(net) or gkey.split("_BYTE")[0].split("_CA")[0]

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


_PORTAL_META_KEYS: frozenset[str] = frozenset(
    {
        "x",
        "y",
        "layer_id",
        "exit_edge",
        "order_index",
        "bus_group",
        "bga_ref",
        "ball_num",
        "is_diff_leg",
        "diff_mate",
    }
)


class BgaPortalEntry(tuple):
    """D006 frozen BGA portal entry: 100% backward-compatible `(layer_id, x, y)` 3-tuple PLUS full metadata.

    Supports:
      - Legacy unpacking: `layer_id, x, y = entry` and `entry[0]`, `entry[1]`, `entry[2]`
      - Structured attribute access: `entry.x`, `entry.y`, `entry.layer_id`, `entry.exit_edge`,
        `entry.order_index`, `entry.bus_group`, `entry.bga_ref`, `entry.ball_num`,
        `entry.is_diff_leg`, `entry.diff_mate`, `entry.portal_xy`
      - Dict-style string access: `entry["exit_edge"]`, `entry.get("diff_mate")`, `entry.to_dict()`
    """

    def __new__(
        cls,
        layer_id: int,
        x: float,
        y: float,
        *,
        exit_edge: str = "",
        order_index: int = 0,
        bus_group: str = "",
        bga_ref: str = "",
        ball_num: str = "",
        is_diff_leg: bool = False,
        diff_mate: str | None = None,
    ) -> BgaPortalEntry:
        lid_i = int(layer_id)
        xf = round(float(x), 3)
        yf = round(float(y), 3)
        self = super().__new__(cls, (lid_i, xf, yf))
        self.layer_id = lid_i
        self.x = xf
        self.y = yf
        self.exit_edge = str(exit_edge or "")
        self.order_index = int(order_index)
        self.bus_group = str(bus_group or "")
        self.bga_ref = str(bga_ref or "")
        self.ball_num = str(ball_num or "")
        self.is_diff_leg = bool(is_diff_leg)
        self.diff_mate = str(diff_mate) if diff_mate else None
        return self

    @property
    def portal_xy(self) -> tuple[float, float]:
        return (self.x, self.y)

    def to_dict(self) -> dict[str, Any]:
        return {
            "x": self.x,
            "y": self.y,
            "layer_id": self.layer_id,
            "exit_edge": self.exit_edge,
            "order_index": self.order_index,
            "bus_group": self.bus_group,
            "bga_ref": self.bga_ref,
            "ball_num": self.ball_num,
            "is_diff_leg": self.is_diff_leg,
            "diff_mate": self.diff_mate,
        }

    def get(self, key: str, default: Any = None) -> Any:
        if key in _PORTAL_META_KEYS:
            return getattr(self, key)
        return default

    def keys(self) -> tuple[str, ...]:
        return (
            "x",
            "y",
            "layer_id",
            "exit_edge",
            "order_index",
            "bus_group",
            "bga_ref",
            "ball_num",
            "is_diff_leg",
            "diff_mate",
        )

    def __getitem__(self, item: Any) -> Any:
        if isinstance(item, str):
            if item in _PORTAL_META_KEYS:
                return getattr(self, item)
            raise KeyError(item)
        return super().__getitem__(item)

    def __contains__(self, item: object) -> bool:
        if isinstance(item, str) and item in _PORTAL_META_KEYS:
            return True
        return super().__contains__(item)


@dataclass(frozen=True)
class ViaOccupancyRecord:
    """Single via site classified into `committed`, `predicted`, or `unselected` occupancy (D006)."""

    x: float
    y: float
    net: str
    via_d: float
    hole_d: float
    status: str  # "committed" | "predicted" | "unselected"
    bga_ref: str = ""
    ball_num: str = ""
    role: str = ""  # "sig" | "pwr" | "gnd" | "return_gnd" | "nc" | "outer_escape" | "shared_bridge" | "obstacle"
    reason: str = ""
    candidate_id: str = ""
    layer_id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "x": round(float(self.x), 3),
            "y": round(float(self.y), 3),
            "net": self.net,
            "via_d": round(float(self.via_d), 3),
            "hole_d": round(float(self.hole_d), 3),
            "status": self.status,
            "bga_ref": self.bga_ref,
            "ball_num": self.ball_num,
            "role": self.role,
            "reason": self.reason,
            "candidate_id": self.candidate_id,
            "layer_id": self.layer_id,
        }


def infer_diff_pair_mates(
    nets: Sequence[str],
    explicit_mates: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build bidirectional differential-pair mate map from explicit declarations + verified present P/N pairs."""
    mates: dict[str, str] = {}
    if explicit_mates:
        for k, v in explicit_mates.items():
            ks, vs = str(k or "").strip(), str(v or "").strip()
            if ks and vs and ks != vs:
                mates[ks] = vs
                mates[vs] = ks

    net_set = {str(n or "").strip() for n in nets if str(n or "").strip()}
    upper_to_orig: dict[str, str] = {}
    for n in sorted(net_set):
        upper_to_orig.setdefault(n.upper(), n)

    def _pair_if_present(orig_a: str, cand_b_upper: str) -> None:
        if orig_a in mates:
            return
        orig_b = upper_to_orig.get(cand_b_upper)
        if orig_b and orig_b != orig_a and orig_b not in mates:
            mates[orig_a] = orig_b
            mates[orig_b] = orig_a

    for orig in sorted(net_set):
        if orig in mates:
            continue
        u = orig.upper()
        if u.endswith("_P"):
            _pair_if_present(orig, u[:-2] + "_N")
        elif u.endswith("_N"):
            _pair_if_present(orig, u[:-2] + "_P")
        elif u.endswith("P") and len(u) >= 3 and (u[-2].isdigit() or u[-2] == "D"):
            _pair_if_present(orig, u[:-1] + "N")
        elif u.endswith("N") and len(u) >= 3 and (u[-2].isdigit() or u[-2] == "D"):
            _pair_if_present(orig, u[:-1] + "P")
        elif u.endswith("_DP"):
            _pair_if_present(orig, u[:-3] + "_DM")
        elif u.endswith("_DM"):
            _pair_if_present(orig, u[:-3] + "_DP")
        elif re.search(r"_(?:CK|CLK)(?:_[A-D])?$", u):
            if re.search(r"_CK(_[A-D])?$", u):
                _pair_if_present(orig, re.sub(r"_CK(_[A-D])?$", r"_CKB\1", u))
        elif re.search(r"DQS\d+P(?:_[A-D])?$", u):
            _pair_if_present(orig, re.sub(r"(DQS\d+)P(_[A-D])?$", r"\1N\2", u))
        elif re.search(r"WCK\d+P(?:_[A-D])?$", u):
            _pair_if_present(orig, re.sub(r"(WCK\d+)P(_[A-D])?$", r"\1N\2", u))
        elif re.search(r"_[PN]_[A-D]$", u):
            if "_P_" in u:
                _pair_if_present(orig, re.sub(r"_P_([A-D])$", r"_N_\1", u))
            elif "_N_" in u:
                _pair_if_present(orig, re.sub(r"_N_([A-D])$", r"_P_\1", u))
    return mates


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
    ball_num: str = ""
    order_index: int = 0
    is_diff_leg: bool = False
    diff_mate: str | None = None

    @property
    def bga_ref(self) -> str:
        return self.bga_designator

    def to_portal_entry(self) -> BgaPortalEntry:
        return BgaPortalEntry(
            self.layer_id,
            self.portal_xy[0],
            self.portal_xy[1],
            exit_edge=self.exit_edge,
            order_index=self.order_index,
            bus_group=self.bus_group,
            bga_ref=self.bga_designator,
            ball_num=self.ball_num,
            is_diff_leg=self.is_diff_leg,
            diff_mate=self.diff_mate,
        )

    def to_metadata_dict(self) -> dict[str, Any]:
        return self.to_portal_entry().to_dict()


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
    release_via_balls: Mapping[str, set[str]] | None = None,
    speculative_mode: bool = False,
    candidate_id: str = "",
    target_bga_refs: set[str] | None = None,
    interface_groups: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """Synthesize 4-quadrant Dogbone or 6L/8L+ VIPPO fanout for all 2D BGA arrays in `pcb`.

    Returns:
      `{"ok", "arrays", "tracks", "vias", "layer_assignments", "vippo_pad_keys", "via_occupancy", "warnings", "stats"}`.
      `via_occupancy` separates `committed_vias` (hard real occupancy), `predicted_vias`
      (speculative candidate vias), and `unselected_vias` (released/skipped sites that never block
      backside decoupling or neighboring layouts).
    """
    cu_layers = active_copper_layers(pcb)
    layer_count = len(cu_layers)
    is_6plus = layer_count >= 6
    bga_arrays_all = detect_bga_arrays(pcb)
    bga_arrays = (
        [b for b in bga_arrays_all if b.designator in target_bga_refs]
        if target_bga_refs is not None
        else bga_arrays_all
    )
    empty_occ: dict[str, list[dict[str, Any]]] = {
        "committed_vias": [],
        "predicted_vias": [],
        "unselected_vias": [],
    }
    if not bga_arrays:
        return {
            "ok": True,
            "arrays": [],
            "tracks": [],
            "vias": [],
            "layer_assignments": {},
            "vippo_pad_keys": set(),
            "via_occupancy": empty_occ,
            "warnings": [],
            "stats": {
                "bga_count": 0,
                "tracks_added": 0,
                "vias_added": 0,
                "nc_skipped": 0,
                "xtal_skipped": 0,
                "gnd_shared_via_bridges": 0,
                "released_shared_via_bridges": 0,
            },
        }

    crystal_nets_upper = _collect_crystal_nets(pcb)
    extra_excluded = {n.strip() for n in (exclude_nets or ()) if n}
    net_widths_map = dict(net_min_widths or {})
    poured_upper = {n.strip().upper() for n in (poured_plane_nets or ()) if n}
    dp_mates_map = dict(diff_pair_mates or {})
    obs_tracks_in = list(obstacle_tracks or ())
    obs_vias_in = list(obstacle_vias or ())
    release_map = {str(k): {str(bn) for bn in v} for k, v in (release_via_balls or {}).items()}
    eff_hole_gap = float(min_hole_gap_mil) if min_hole_gap_mil is not None else (8.0 if is_6plus else 10.0)

    inner_sig_layers, gnd_planes, pwr_planes = _resolve_layer_roles(
        pcb, routing_layers=routing_layers, plane_layers=plane_layers
    )
    topo_group_map = _build_topo_group_map(interface_groups)
    large_ddr_groups = _detect_large_ddr_groups(bga_arrays_all, extra_excluded, crystal_nets_upper)
    global_bus_layer_map = _plan_global_bga_bus_layers(
        bga_arrays_all,
        layer_count=layer_count,
        inner_sig_layers=inner_sig_layers,
        excluded=extra_excluded,
        crystal_nets_upper=crystal_nets_upper,
        poured_upper=poured_upper,
        large_ddr_groups=large_ddr_groups,
        topo_group_map=topo_group_map,
        min_balls=2,
    )
    # Identify functional bus groups that have inner-ring balls (ring_depth >= 1) on at least one BGA so
    # Ring-0 bus balls in VIPPO mode drop matching VIPPO vias instead of stranding half the bus on L1!
    inner_ring_bus_groups: set[str] = set()
    for _bga_scan in bga_arrays_all:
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
                _gk_sc, _ = _effective_bus_group_key(_n_sc, large_ddr_groups, topo_group_map)
                if _gk_sc is not None:
                    inner_ring_bus_groups.add(_gk_sc)

    all_tracks: list[TrackSpec] = []
    all_vias: list[ViaSpec] = []
    layer_assignments: dict[str, int] = {}
    vippo_pad_keys: set[tuple[str, str]] = set()
    committed_occ: list[dict[str, Any]] = [
        ViaOccupancyRecord(
            x=ov.x,
            y=ov.y,
            net=ov.net,
            via_d=ov.via_d,
            hole_d=ov.hole_d,
            status="committed",
            role="obstacle",
            reason="existing_obstacle_via",
            candidate_id=candidate_id,
        ).to_dict()
        for ov in obs_vias_in
    ]
    predicted_occ: list[dict[str, Any]] = []
    unselected_occ: list[dict[str, Any]] = []
    warnings: list[str] = []
    array_reports: list[dict[str, Any]] = []
    total_nc = 0
    total_xtal = 0
    total_gnd_pwr_vias = 0
    total_sig_vias = 0
    total_outer_escapes = 0
    total_gnd_bridges = 0
    total_released_bridges = 0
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

        if mode == "vippo" and bga.pitch_mil < 22.0 and eff_od > 12.0:
            # Fine-pitch 0.50 mm BGA (e.g. eMMC FBGA-153): use compact JLCPCB 6L+ standard VIPPO (0.30/0.15 mm = 11.81/5.91 mil)
            # to open wider inter-via escape channels while keeping >= 3 mil annular ring & >= 7.8 mil via gap!
            eff_od = 11.81
            eff_dr = min(eff_dr, 5.91)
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
        bga_released_bridges = 0
        used_via_xy: list[tuple[float, float, float, float, str]] = []
        bga_release_nums = release_map.get(bga.designator, set())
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
        via_rc_by_net: dict[str, set[tuple[int, int]]] = collections.defaultdict(set)
        balls_by_rc: dict[tuple[int, int], BgaBall] = {(b.row_idx, b.col_idx): b for b in bga.balls}
        # Only non-signal (power / GND) balls may be deferred for L1 shared-via pocket release.
        released_pg_rc: set[tuple[int, int]] = {
            (b.row_idx, b.col_idx)
            for b in bga.balls
            if b.pad.num in bga_release_nums and _eff_role(b) in {"gnd", "pwr"}
        }

        # Deterministic sorting: primary balls first, deferred GND bridges second, released pocket balls last
        ordered_balls = sorted(
            bga.balls,
            key=lambda b: (
                2 if (b.row_idx, b.col_idx) in released_pg_rc else (1 if (b.row_idx, b.col_idx) in gnd_deferred_bridge else 0),
                b.ring_depth,
                b.quadrant,
                b.row_idx,
                b.col_idx,
            ),
        )
        released_bridged_rc: set[tuple[int, int]] = set()
        released_bfs_done = False

        def _record_dropped_via(
            vx_r: float,
            vy_r: float,
            od_r: float,
            dr_r: float,
            net_r: str,
            ball_r: BgaBall,
            role_r: str,
            tlid_r: int,
            *,
            _bga_des: str = bga.designator,
            _via_rc_map: dict[str, set[tuple[int, int]]] = via_rc_by_net,
        ) -> None:
            rec = ViaOccupancyRecord(
                x=vx_r,
                y=vy_r,
                net=net_r,
                via_d=od_r,
                hole_d=dr_r,
                status=("predicted" if speculative_mode else "committed"),
                bga_ref=_bga_des,
                ball_num=ball_r.pad.num,
                role=role_r,
                reason=("speculative_candidate_via" if speculative_mode else "committed_bga_fanout_via"),
                candidate_id=candidate_id,
                layer_id=tlid_r,
            ).to_dict()
            if speculative_mode:
                predicted_occ.append(rec)
            else:
                committed_occ.append(rec)
            _via_rc_map[net_r].add((ball_r.row_idx, ball_r.col_idx))

        def _record_unselected_ball(
            ball_u: BgaBall,
            role_u: str,
            reason_u: str,
            tlid_u: int | None = None,
            *,
            _bga_des: str = bga.designator,
            _od_u: float = eff_od,
            _dr_u: float = eff_dr,
        ) -> None:
            unselected_occ.append(
                ViaOccupancyRecord(
                    x=ball_u.pad.x,
                    y=ball_u.pad.y,
                    net=ball_u.pad.net,
                    via_d=_od_u,
                    hole_d=_dr_u,
                    status="unselected",
                    bga_ref=_bga_des,
                    ball_num=ball_u.pad.num,
                    role=role_u,
                    reason=reason_u,
                    candidate_id=candidate_id,
                    layer_id=tlid_u,
                ).to_dict()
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
        # (e.g., LPDDR4/LPDDR5/MIPI/eMMC/SDMMC buses whose sibling balls sit on Ring 1+) so the entire bus stays
        # unified on inner layers with zero L1 BGA-edge congestion! Non-bus Ring-0 signals still escape on L1.
        bus_force_inner_nets: set[str] = set()
        if mode == "vippo" and inner_sig_layers:
            for rb in bga.balls:
                if rb.ring_depth == 0 and _eff_role(rb) == "sig" and rb.pad.net:
                    if rb.pad.net in extra_excluded or _is_crystal_net(rb.pad.net, crystal_nets_upper):
                        continue
                    gk_r0, _ = _effective_bus_group_key(rb.pad.net, large_ddr_groups, topo_group_map)
                    if gk_r0 is not None and gk_r0 in inner_ring_bus_groups and gk_r0 in bus_group_layer_map:
                        bus_force_inner_nets.add(rb.pad.net)

        for ball in ordered_balls:
            eff_role = _eff_role(ball)
            if eff_role == "nc":
                bga_nc += 1
                _record_unselected_ball(ball, "nc", "nc_ball_no_via", bga.layer_id)
                continue
            p = ball.pad
            net = p.net
            lid = bga.layer_id

            # v4.5 Hard Crystal Whitelist: NEVER drop dogbone/VIPPO vias or stubs on crystal oscillation balls!
            if _is_crystal_net(net, crystal_nets_upper) or net in extra_excluded:
                bga_xtal += 1
                _record_unselected_ball(ball, "xtal_excluded", "crystal_or_excluded_no_via", lid)
                continue

            # Once all primary + GND-deferred balls have been processed, execute multi-hop L1 BFS bridging
            # for all requested `released_pg_rc` power/GND pocket balls so contiguous pockets share committed
            # perimeter vias on L1 with ZERO floating balls and ZERO through-hole vias blocking bottom caps!
            if released_pg_rc and not released_bfs_done and (ball.row_idx, ball.col_idx) in released_pg_rc:
                released_bfs_done = True
                rel_by_net: dict[str, set[tuple[int, int]]] = collections.defaultdict(set)
                for rrc in released_pg_rc:
                    rb_obj = balls_by_rc[rrc]
                    if rb_obj.pad.net:
                        rel_by_net[rb_obj.pad.net].add(rrc)
                for rnet, pending_rcs in sorted(rel_by_net.items()):
                    anchors = sorted(via_rc_by_net.get(rnet, set()))
                    if not anchors:
                        continue
                    q_bfs: collections.deque[tuple[int, int]] = collections.deque(anchors)
                    visited_net: set[tuple[int, int]] = set(anchors)
                    b_w = max(trace_width_mil, min(8.0, net_widths_map.get(rnet, 0.0) or 6.0))
                    t_lid_net = gnd_planes[0] if _classify_ball_net(rnet) == "gnd" else pwr_planes[0]
                    while q_bfs:
                        cur_rc = q_bfs.popleft()
                        cur_b = balls_by_rc[cur_rc]
                        for dr_b, dc_b in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                            nxt_rc = (cur_rc[0] + dr_b, cur_rc[1] + dc_b)
                            if nxt_rc not in pending_rcs or nxt_rc in visited_net:
                                continue
                            nxt_b = balls_by_rc[nxt_rc]
                            if nxt_b.pad.net != rnet:
                                continue
                            if _seg_ok(nxt_b.pad.x, nxt_b.pad.y, cur_b.pad.x, cur_b.pad.y, lid, b_w, rnet):
                                bga_tracks.append(
                                    TrackSpec(
                                        rnet,
                                        lid,
                                        round(nxt_b.pad.x, 3),
                                        round(nxt_b.pad.y, 3),
                                        round(cur_b.pad.x, 3),
                                        round(cur_b.pad.y, 3),
                                        b_w,
                                        True,
                                    )
                                )
                                layer_assignments.setdefault(rnet, t_lid_net)
                                visited_net.add(nxt_rc)
                                released_bridged_rc.add(nxt_rc)
                                bga_released_bridges += 1
                                if _eff_role(nxt_b) == "gnd":
                                    bga_gnd_bridges += 1
                                _record_unselected_ball(
                                    nxt_b,
                                    "shared_bridge",
                                    "shared_via_l1_bridge_released_for_decoupling",
                                    t_lid_net,
                                )
                                q_bfs.append(nxt_rc)

            if (ball.row_idx, ball.col_idx) in released_bridged_rc:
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
                        _record_unselected_ball(ball, "shared_bridge", "gnd_shared_via_l1_bridge", gnd_planes[0])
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
                        _record_unselected_ball(ball, "outer_escape", "outer_layer_escape_no_via", lid)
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
                            _record_unselected_ball(ball, "outer_escape", "outer_layer_ring1_escape_no_via", lid)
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
                    _record_unselected_ball(ball, eff_role, "vippo_via_blocked_not_committed", target_lid)
                    continue
                v = ViaSpec(net, vx, vy, eff_od, eff_dr, True)
                bga_vias.append(v)
                used_via_xy.append((vx, vy, eff_od, eff_dr, net))
                vippo_pad_keys.add((bga.designator, p.num))
                _record_dropped_via(vx, vy, eff_od, eff_dr, net, ball, eff_role, target_lid)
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
                    _record_dropped_via(vx, vy, eff_od, eff_dr, net, ball, eff_role, target_lid)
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
                _record_unselected_ball(ball, eff_role, "dogbone_via_blocked_not_committed", target_lid)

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
        total_released_bridges += bga_released_bridges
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
                "released_shared_via_bridges": bga_released_bridges,
                "inner_signal_layers": inner_sig_layers,
                "integrity_issues": integrity_issues,
            }
        )

    via_occupancy = {
        "committed_vias": committed_occ,
        "predicted_vias": predicted_occ,
        "unselected_vias": unselected_occ,
    }
    return {
        "ok": all_ok,
        "arrays": array_reports,
        "tracks": all_tracks,
        "vias": all_vias,
        "layer_assignments": layer_assignments,
        "vippo_pad_keys": vippo_pad_keys,
        "via_occupancy": via_occupancy,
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
            "released_shared_via_bridges": total_released_bridges,
            "committed_vias_count": len(committed_occ),
            "predicted_vias_count": len(predicted_occ),
            "unselected_vias_count": len(unselected_occ),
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
    diff_pair_mates: Mapping[str, str] | None = None,
    preferred_exit_edges: Mapping[str, str] | None = None,
    preferred_bus_layers: Mapping[str, int] | None = None,
    target_bga_refs: set[str] | None = None,
    interface_groups: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """Fan BGA functional bus nets out on a single inner layer through `0.5 * pitch` midpoint channels to ordered perimeter portals.

    Each functional bus group (`LPDDR4`/`DDR*`, `MIPI*`, `HDMI*`, `PCIE*`, `ETH*`/`RGMII*`,
    `SDIO*`/`MMC*`/`EMMC*`, `FMC*`, `RGB*`) is assigned a single inner signal layer stratified by
    ring depth (`Ring 0 -> L1`, `Ring 1-3 -> L3/L4`, `Ring 4+ -> L6/L8/L9/L10`), and every fanned-out
    bus via escapes through an unclaimed `0.5 * pitch_mil` (`12.795 mil` on `0.65 mm` BGA) inter-via
    channel at `3.5-4.0 mil` width to an ordered perimeter portal just outside the BGA moat so
    `river_router.route_master_bus_rivers()` can launch zero-crossover parallel bus ribbons directly!

    D006 Contract:
      - `portals_by_net` and `portals_list_by_net` return `BgaPortalEntry` objects that unpack cleanly
        as legacy `(layer_id, x, y)` 3-tuples while exposing structured metadata (`x`, `y`, `layer_id`,
        `exit_edge`, `order_index`, `bus_group`, `bga_ref`, `ball_num`, `is_diff_leg`, `diff_mate`).
      - `portal_metadata_by_net` and `portal_metadata_list_by_net` expose pure JSON dicts.
      - `congestion_feedback` reports channel deficits, crossing/inversion counts, blockers, and
        actionable upstream recommendations (`rotate_part` / `move_part` / `change_fanout_edge` / `change_layer`).
    """
    cu_layers = active_copper_layers(pcb)
    layer_count = len(cu_layers)
    bga_arrays_all = detect_bga_arrays(pcb)
    bga_arrays = (
        [b for b in bga_arrays_all if b.designator in target_bga_refs]
        if target_bga_refs is not None
        else bga_arrays_all
    )
    if not bga_arrays or layer_count < 6:
        return {
            "ok": True,
            "portals": [],
            "portals_by_net": {},
            "portals_list_by_net": {},
            "portal_metadata_by_net": {},
            "portal_metadata_list_by_net": {},
            "tracks": [],
            "bus_groups": [],
            "congestion_feedback": [],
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
    pref_edges = {str(k): str(v).strip().upper() for k, v in (preferred_exit_edges or {}).items() if str(v).strip().upper() in {"E", "W", "N", "S"}}
    pref_layers = {str(k): int(v) for k, v in (preferred_bus_layers or {}).items() if int(v) in inner_sig_set}
    all_pcb_nets = sorted({n for n in pcb.nets if n} | {p.net for c in pcb.components.values() for p in c.pads if p.net})
    dp_mates_resolved = infer_diff_pair_mates(all_pcb_nets, explicit_mates=diff_pair_mates)
    bx_bd0, by_bd0, bx_bd1, by_bd1 = pcb.board_bbox
    edge_guard = 18.0

    # Global cross-BGA bus-group layer plan (splits wide >= 20-net DDR channels into B0/B1/CA byte-lanes
    # and guarantees dual-BGA partners like U1 <-> U2/U3/U4 always emerge on the EXACT same inner signal layer!)
    topo_group_map = _build_topo_group_map(interface_groups)
    large_ddr_groups = _detect_large_ddr_groups(bga_arrays_all, excluded, crystal_nets_upper)
    global_group_layers = _plan_global_bga_bus_layers(
        bga_arrays_all,
        layer_count=layer_count,
        inner_sig_layers=inner_sig_layers,
        excluded=excluded,
        crystal_nets_upper=crystal_nets_upper,
        poured_upper=set(),
        large_ddr_groups=large_ddr_groups,
        topo_group_map=topo_group_map,
        min_balls=min_bus_nets,
    )
    # Lock canonical layer per bus group across ALL BGAs once resolved (honoring explicit preferred_bus_layers!)
    locked_group_lid: dict[str, int] = dict(global_group_layers)
    for k_pl, lid_pl in pref_layers.items():
        locked_group_lid[k_pl] = lid_pl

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
    portals_by_net: dict[str, BgaPortalEntry] = {}
    portals_list_by_net: dict[str, list[BgaPortalEntry]] = {}
    portal_metadata_by_net: dict[str, dict[str, Any]] = {}
    portal_metadata_list_by_net: dict[str, list[dict[str, Any]]] = {}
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
            bgrp, _tier = _effective_bus_group_key(net, large_ddr_groups, topo_group_map)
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

        # Spatial bucket index (80-mil cells) for `_lvias` so `_inner_seg_clear` runs O(1) instead of scanning all 761 U139 vias!
        _lvia_buckets: dict[tuple[int, int], list[ViaSpec]] = collections.defaultdict(list)
        for _ov in bga_local_vias:
            _lvia_buckets[(int(math.floor(_ov.x / 80.0)), int(math.floor(_ov.y / 80.0)))].append(_ov)

        def _inner_seg_clear(
            x1: float,
            y1: float,
            x2: float,
            y2: float,
            lid_s: int,
            w_s: float,
            net_s: str,
            *,
            _lvia_bkt: dict[tuple[int, int], list[ViaSpec]] = _lvia_buckets,
            _tht: list[PcbPad] = near_tht_pads,
            _holes: list[tuple[float, float, float, float]] = near_holes,
            _clr: float = eff_clr,
            _vbkt: float = 80.0,
        ) -> bool:
            hw = 0.5 * w_s
            sx0 = x1 if x1 < x2 else x2
            sx1 = x2 if x1 < x2 else x1
            sy0 = y1 if y1 < y2 else y2
            sy1 = y2 if y1 < y2 else y1
            if (
                sx0 < bx_bd0 + edge_guard + hw
                or sx1 > bx_bd1 - edge_guard - hw
                or sy0 < by_bd0 + edge_guard + hw
                or sy1 > by_bd1 - edge_guard - hw
            ):
                return False
            for hx1, hy1, hx2, hy2 in _holes:
                if sx1 + hw + 13.0 < hx1 or hx2 < sx0 - hw - 13.0 or sy1 + hw + 13.0 < hy1 or hy2 < sy0 - hw - 13.0:
                    continue
                if _seg_rect_dist(x1, y1, x2, y2, hx1, hy1, hx2, hy2) < hw + 12.5:
                    return False
            for reg in pcb.regions:
                if reg.layer_id in {lid_s, 12} and any(
                    pt.upper() in {"TRACK", "ALL"} for pt in reg.prohibit_types
                ):
                    rb = reg.bbox
                    if _seg_rect_dist(x1, y1, x2, y2, rb[0], rb[1], rb[2], rb[3]) < hw + 5.0:
                        return False
            vm = hw + 12.0 + _clr
            vx0, vx1 = int(math.floor((sx0 - vm) / _vbkt)), int(math.floor((sx1 + vm) / _vbkt))
            vy0, vy1 = int(math.floor((sy0 - vm) / _vbkt)), int(math.floor((sy1 + vm) / _vbkt))
            for vix in range(vx0, vx1 + 1):
                for viy in range(vy0, vy1 + 1):
                    for ov in _lvia_bkt.get((vix, viy), ()):
                        if ov.net == net_s:
                            continue
                        rm = hw + 0.5 * ov.via_d + _clr - 0.05
                        if ov.x < sx0 - rm or ov.x > sx1 + rm or ov.y < sy0 - rm or ov.y > sy1 + rm:
                            continue
                        if _seg_pt_dist(x1, y1, x2, y2, ov.x, ov.y) < rm:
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
            tm_base = hw + _clr + 5.0
            for ot in existing_tracks_by_layer.get(lid_s, ()):
                if ot.net == net_s:
                    continue
                if (
                    (ot.x1 if ot.x1 > ot.x2 else ot.x2) < sx0 - tm_base
                    or (ot.x1 if ot.x1 < ot.x2 else ot.x2) > sx1 + tm_base
                    or (ot.y1 if ot.y1 > ot.y2 else ot.y2) < sy0 - tm_base
                    or (ot.y1 if ot.y1 < ot.y2 else ot.y2) > sy1 + tm_base
                ):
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

            # Always try destination-facing `primary_edge` FIRST, then fall back to the closest perimeter
            # edge(s) `d_edges[0..1]` if `primary_edge` must punch through a deep BGA interior (e.g. a
            # corner or back-edge PCIe/HDMI/USB3/MIPI ball group on a 1,088-ball SoC!).
            explicit_edge = (
                pref_edges.get(f"{bga.designator}:{bgrp}")
                or pref_edges.get(bgrp)
                or pref_edges.get(bga.designator)
            )
            edge_try_list = [explicit_edge] if explicit_edge else [primary_edge]
            if explicit_edge and primary_edge != explicit_edge:
                edge_try_list.append(primary_edge)
            for _d_e, _e_nm in d_edges[:2]:
                if _e_nm not in edge_try_list and (_d_e <= 0.38 * max(bx1 - bx0, by1 - by0) or p_mil < 22.0):
                    edge_try_list.append(_e_nm)

            best_edge_result: tuple[int, str, float, float, list[BgaBusPortal], list[TrackSpec], list[float]] | None = None
            min_portal_sep = esc_w + eff_clr + 0.5
            _data_lane_re = re.compile(r"(?:^|_)(?:DQ|D)\d+(?:$|_)", re.IGNORECASE)
            has_mixed_data_ctrl = (
                len(items) > 8
                and any(_data_lane_re.search(b_it.pad.net) for b_it, _v_it in items)
                and any(not _data_lane_re.search(b_it.pad.net) for b_it, _v_it in items)
            )

            def _escape_batch_on_layer(
                batch_items: list[tuple[BgaBall, ViaSpec]],
                lid_use: int,
                cand_edge: str,
                *,
                _bga: Any = bga,
                _bgrp: str = bgrp,
                _edge_meta: dict[str, tuple[float, float, float]] = edge_meta,
                _x_mids: list[float] = x_mids,
                _y_mids: list[float] = y_mids,
                _xs_cols: list[float] = xs_cols,
                _ys_rows: list[float] = ys_rows,
                _net_dest_xy: dict[str, tuple[float, float]] = net_dest_xy,
                _p_mil: float = p_mil,
                _hp_mil: float = hp_mil,
                _esc_w: float = esc_w,
                _min_psep: float = min_portal_sep,
                _chamf: float = chamf_alley,
                _used_lats: dict[tuple[str, int], list[float]] = used_portal_lats_by_edge_lid,
                _seg_ok: Any = _inner_seg_clear,
                _data_first: bool = has_mixed_data_ctrl,
                _prim_lid: int = target_lid,
                _data_re: re.Pattern[str] = _data_lane_re,
            ) -> tuple[float, float, list[BgaBusPortal], list[TrackSpec], list[float]]:
                ux, uy, exit_axis = _edge_meta[cand_edge]
                tx, ty = -uy, ux
                is_horiz_exit = abs(ux) > 0.5
                mid_axis_coords = _y_mids if is_horiz_exit else _x_mids
                perp_axis_coords = _x_mids if is_horiz_exit else _y_mids

                def _dest_lat_for(
                    net_d: str,
                    _is_h: bool = is_horiz_exit,
                    _nd_xy: dict[str, tuple[float, float]] = _net_dest_xy,
                ) -> float | None:
                    xy_d = _nd_xy.get(net_d)
                    if xy_d is None:
                        return None
                    return xy_d[1] if _is_h else xy_d[0]

                partner_matched = sum(1 for b_it, _v_it in batch_items if b_it.pad.net in portals_by_net)
                use_partner_order = partner_matched >= max(2, len(batch_items) // 2)

                ordered_items = sorted(
                    batch_items,
                    key=lambda item, _tx=tx, _ty=ty, _ux=ux, _uy=uy, _upo=use_partner_order, _lid=lid_use: (
                        0 if (_data_first and _lid == _prim_lid and _data_re.search(item[0].pad.net)) else (
                            1 if (_data_first and _lid == _prim_lid) else 0
                        ),
                        round(
                            (
                                (_net_dest_xy[item[0].pad.net][0] * _tx + _net_dest_xy[item[0].pad.net][1] * _ty)
                                if (_upo and item[0].pad.net in _net_dest_xy)
                                else (item[1].x * _tx + item[1].y * _ty)
                            ),
                            2,
                        ),
                        round(-(item[1].x * _ux + item[1].y * _uy), 2),
                        round(
                            (
                                (_net_dest_xy[item[0].pad.net][0] * _tx + _net_dest_xy[item[0].pad.net][1] * _ty)
                                if item[0].pad.net in _net_dest_xy
                                else 0.0
                            ),
                            2,
                        ),
                        item[0].pad.net,
                    ),
                )

                dest_lats_valid = [
                    _dest_lat_for(b_it.pad.net) for b_it, _v_it in ordered_items if _dest_lat_for(b_it.pad.net) is not None
                ]
                local_lats = [v_it.y if is_horiz_exit else v_it.x for _b_it, v_it in ordered_items]
                local_lo = min(local_lats) - 1.5 * _p_mil
                local_hi = max(local_lats) + 1.5 * _p_mil
                d_lo = min(dest_lats_valid) if dest_lats_valid else local_lo
                d_hi = max(dest_lats_valid) if dest_lats_valid else local_hi

                trial_tracks: list[TrackSpec] = []
                trial_portals: list[BgaBusPortal] = []
                base_used_lats = list(_used_lats[(cand_edge, lid_use)])
                trial_used_lats: list[float] = list(base_used_lats)
                trial_existing_on_lid = existing_tracks_by_layer[lid_use]
                prev_lid_len = len(trial_existing_on_lid)
                unescaped_for_astar: list[tuple[int, BgaBall, ViaSpec, float]] = []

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
                        row_key_sr = int(round((v_sr.y if is_horiz_exit else v_sr.x) / max(1.0, _p_mil * 0.5)))
                        pn_row_mates[(base_sr, row_key_sr)].append((n_sr, d_sr))

                # If a dense bus mixes multi-bit data lanes (e.g. D0..D7) with control pins on the primary layer,
                # run ALL escape stages (Path A + Path B + Path C A*) for data lanes FIRST so D0..D7 stay 100%
                # co-layered together before control pins claim remaining slots or overflow to a secondary layer!
                if _data_first and lid_use == _prim_lid:
                    item_phases = [
                        [it for it in ordered_items if _data_re.search(it[0].pad.net)],
                        [it for it in ordered_items if not _data_re.search(it[0].pad.net)],
                    ]
                else:
                    item_phases = [ordered_items]

                for phase_items in item_phases:
                    if not phase_items:
                        continue
                    unescaped_for_astar: list[tuple[int, BgaBall, ViaSpec, float]] = []
                    for lane_i, (ball, via) in enumerate(phase_items):
                        net = ball.pad.net
                        v_lat = via.y if is_horiz_exit else via.x
                        v_ax = via.x if is_horiz_exit else via.y
                        d_lat = _dest_lat_for(net)
                        base_i = _pn_base(net)
                        row_key_i = int(round(v_lat / max(1.0, _p_mil * 0.5)))
                        row_peers = pn_row_mates.get((base_i, row_key_i), ()) if base_i is not None else ()
                        has_radial_mate = (not use_partner_order) and d_lat is not None and len(row_peers) == 2
                        if has_radial_mate and d_lat is not None:
                            peer_mean = sum(pv for _pn_n, pv in row_peers) / len(row_peers)
                            if abs(d_lat - peer_mean) > 1.0:
                                pref_lat = v_lat + (0.55 * _hp_mil if d_lat > peer_mean else -0.55 * _hp_mil)
                            else:
                                pref_lat = v_lat
                        elif d_lat is not None and (d_hi - d_lo) > 1.0:
                            frac_d = (d_lat - d_lo) / (d_hi - d_lo)
                            mapped_lat = local_lo + frac_d * (local_hi - local_lo)
                            w_bias = 0.45 if use_partner_order else 0.06
                            pref_lat = (1.0 - w_bias) * v_lat + w_bias * mapped_lat
                        else:
                            pref_lat = v_lat

                        chan_cands: list[float] = sorted(
                            mid_axis_coords,
                            key=lambda mc, _vl=v_lat, _plat=pref_lat, _pm=_p_mil, _upo=use_partner_order, _hrm=has_radial_mate: (
                                0 if abs(mc - _vl) <= 4.8 * _pm else 1,
                                round(abs(mc - _plat) + (0.25 if (_upo or _hrm) else 0.75) * abs(mc - _vl), 3),
                            ),
                        )[:24]
                        if not has_radial_mate and all(abs(mc - v_lat) > 1.0 for mc in chan_cands):
                            chan_cands.insert(1 if (d_lat is not None and not use_partner_order) else 0, round(v_lat, 3))

                        ax_dir = ux if is_horiz_exit else uy
                        ax_mids_near = sorted(
                            perp_axis_coords,
                            key=lambda am, _va=v_ax, _ad=ax_dir, _hp=_hp_mil: (0 if (am - _va) * _ad >= 0.0 else 1, abs(am - (_va + _ad * _hp))),
                        )[:10]

                        placed_portal: BgaBusPortal | None = None
                        for ch_lat in chan_cands:
                            if any(abs(ch_lat - ul) < _min_psep for ul in trial_used_lats):
                                continue
                            lat_delta = ch_lat - v_lat
                            step_ax = abs(lat_delta)
                            cand_polys: list[list[tuple[float, float]]] = []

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

                            if step_ax > 0.65 * _p_mil:
                                sgn_l = 1.0 if lat_delta > 0.0 else -1.0
                                ax_step1 = round(v_ax + ax_dir * _hp_mil, 3)
                                for ax_m in ax_mids_near:
                                    d_ax_step = abs(ax_m - v_ax)
                                    if (exit_axis - ax_m) * ax_dir < _chamf + 2.0:
                                        continue
                                    if d_ax_step <= 0.85 * _p_mil:
                                        lat_enter = round(v_lat + sgn_l * d_ax_step, 3)
                                        rem_lat = abs(ch_lat - lat_enter)
                                        if (ch_lat - lat_enter) * sgn_l < -0.5:
                                            continue
                                        c_use = min(_chamf, max(0.0, rem_lat - 0.5))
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
                                    elif (ax_m - ax_step1) * ax_dir >= _chamf + 2.0:
                                        for side_step in (sgn_l, -sgn_l):
                                            lat_step1 = round(v_lat + side_step * _hp_mil, 3)
                                            hop_sgn = 1.0 if ch_lat > lat_step1 else -1.0
                                            if abs(ch_lat - lat_step1) < _chamf + 1.0:
                                                continue
                                            c1 = min(_chamf, max(0.0, abs(ax_m - ax_step1) - 0.5), max(0.0, abs(ch_lat - lat_step1) * 0.45))
                                            ax_pre = round(ax_m - ax_dir * c1, 3)
                                            lat_post = round(lat_step1 + hop_sgn * c1, 3)
                                            c2 = min(_chamf, max(0.0, abs(ch_lat - lat_post) - 0.5))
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
                                    _seg_ok(a[0], a[1], b[0], b[1], lid_use, _esc_w, net)
                                    for a, b in zip(raw_pts, raw_pts[1:], strict=False)
                                ):
                                    segs = tuple(
                                        TrackSpec(net, lid_use, a[0], a[1], b[0], b[1], _esc_w, True)
                                        for a, b in zip(raw_pts, raw_pts[1:], strict=False)
                                    )
                                    for sg in segs:
                                        trial_existing_on_lid.append(sg)
                                        trial_tracks.append(sg)
                                    trial_used_lats.append(ch_lat)
                                    p_xy_final = raw_pts[-1]
                                    d_mate_p = dp_mates_resolved.get(net)
                                    placed_portal = BgaBusPortal(
                                        bga_designator=_bga.designator,
                                        bus_group=_bgrp,
                                        net=net,
                                        layer_id=lid_use,
                                        portal_xy=p_xy_final,
                                        via_xy=(round(via.x, 3), round(via.y, 3)),
                                        exit_edge=cand_edge,
                                        lane_order=lane_i,
                                        ring_depth=ball.ring_depth,
                                        tracks=segs,
                                        ball_num=ball.pad.num,
                                        order_index=lane_i,
                                        is_diff_leg=bool(d_mate_p),
                                        diff_mate=d_mate_p,
                                    )
                                    trial_portals.append(placed_portal)
                                    break
                            if placed_portal is not None:
                                break
                        if placed_portal is None:
                            unescaped_for_astar.append((lane_i, ball, via, pref_lat))

                    if unescaped_for_astar and len(_x_mids) >= 2 and len(_y_mids) >= 2:
                        if _p_mil < 23.0:
                            gx_set = {round(v, 3) for v in (*_x_mids, *_xs_cols)}
                            gy_set = {round(v, 3) for v in (*_y_mids, *_ys_rows)}
                            gx_set.add(round(min(_xs_cols) - _p_mil, 3))
                            gx_set.add(round(max(_xs_cols) + _p_mil, 3))
                            gy_set.add(round(min(_ys_rows) - _p_mil, 3))
                            gy_set.add(round(max(_ys_rows) + _p_mil, 3))
                            gx_vals = sorted(gx_set)
                            gy_vals = sorted(gy_set)
                        else:
                            gx_vals = sorted(_x_mids)
                            gy_vals = sorted(_y_mids)
                        nx_g, ny_g = len(gx_vals), len(gy_vals)
                        goal_xi = (nx_g - 1) if cand_edge == "E" else (0 if cand_edge == "W" else -1)
                        goal_yi = (ny_g - 1) if cand_edge == "N" else (0 if cand_edge == "S" else -1)
                        goal_ax = gx_vals[goal_xi] if is_horiz_exit else gy_vals[goal_yi]
                        base_bm = 8.0 if _bga.ball_count <= 260 else 4.5
                        band_margin = max(base_bm, 0.70 * len(batch_items)) * _p_mil
                        band_lo = min(local_lats) - band_margin
                        band_hi = max(local_lats) + band_margin
                        near_k = 5 if _p_mil < 23.0 else 2
                        seed_span = _p_mil * (1.15 if _p_mil < 23.0 else 0.9)
                        max_exp = 2400 if _p_mil < 23.0 else 900
                        if _p_mil < 23.0:
                            astar_dirs: tuple[tuple[int, int], ...] = (
                                (1, 0), (-1, 0), (0, 1), (0, -1),
                                (1, 1), (1, -1), (-1, 1), (-1, -1),
                                (2, 2), (2, -2), (-2, 2), (-2, -2),
                            )
                        else:
                            astar_dirs = ((1, 0), (-1, 0), (0, 1), (0, -1))

                        for lane_i, ball, via, pref_lat in unescaped_for_astar:
                            net = ball.pad.net
                            v_pt = (round(via.x, 3), round(via.y, 3))
                            xi_near = sorted(range(nx_g), key=lambda i_x, _vx=via.x, _gx=gx_vals: abs(_gx[i_x] - _vx))[:near_k]
                            yi_near = sorted(range(ny_g), key=lambda i_y, _vy=via.y, _gy=gy_vals: abs(_gy[i_y] - _vy))[:near_k]
                            pq_c: list[tuple[float, float, int, int, int]] = []
                            g_cost_c: dict[tuple[int, int, int], float] = {}
                            parent_c: dict[tuple[int, int, int], tuple[int, int, int] | None] = {}
                            for xi0 in xi_near:
                                for yi0 in yi_near:
                                    sx0, sy0 = gx_vals[xi0], gy_vals[yi0]
                                    if abs(sx0 - via.x) > seed_span or abs(sy0 - via.y) > seed_span:
                                        continue
                                    if math.hypot(sx0 - v_pt[0], sy0 - v_pt[1]) < 0.25:
                                        continue
                                    if not _seg_ok(v_pt[0], v_pt[1], sx0, sy0, lid_use, _esc_w, net):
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

                            while pq_c and expanded_c < max_exp:
                                _fc, gc, cx_i, cy_i, cdir = heapq.heappop(pq_c)
                                st_c = (cx_i, cy_i, cdir)
                                if gc > g_cost_c.get(st_c, math.inf) + 1e-6:
                                    continue
                                expanded_c += 1
                                wx_c, wy_c = gx_vals[cx_i], gy_vals[cy_i]
                                at_goal = (cx_i == goal_xi) if is_horiz_exit else (cy_i == goal_yi)
                                if at_goal:
                                    ch_lat_c = wy_c if is_horiz_exit else wx_c
                                    if all(abs(ch_lat_c - ul) >= _min_psep for ul in trial_used_lats):
                                        ep_c = (exit_axis, ch_lat_c) if is_horiz_exit else (ch_lat_c, exit_axis)
                                        if _seg_ok(wx_c, wy_c, ep_c[0], ep_c[1], lid_use, _esc_w, net):
                                            found_goal = st_c
                                            found_lat = ch_lat_c
                                            break
                                for d_idx, (dxi, dyi) in enumerate(astar_dirs):
                                    nxi, nyi = cx_i + dxi, cy_i + dyi
                                    if nxi < 0 or nxi >= nx_g or nyi < 0 or nyi >= ny_g:
                                        continue
                                    n_lat_chk = gy_vals[nyi] if is_horiz_exit else gx_vals[nxi]
                                    if n_lat_chk < band_lo or n_lat_chk > band_hi:
                                        continue
                                    ek = (cx_i, cy_i, nxi, nyi) if (cx_i, cy_i) < (nxi, nyi) else (nxi, nyi, cx_i, cy_i)
                                    ok_e = edge_clear_cache.get(ek)
                                    if ok_e is None:
                                        ok_e = _seg_ok(wx_c, wy_c, gx_vals[nxi], gy_vals[nyi], lid_use, _esc_w, net)
                                        edge_clear_cache[ek] = ok_e
                                    if not ok_e:
                                        continue
                                    step_c = math.hypot(gx_vals[nxi] - wx_c, gy_vals[nyi] - wy_c)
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
                                chamf_pts: list[tuple[float, float]] = [simp_g[0]]
                                for idx_p in range(1, len(simp_g) - 1):
                                    pa_p, pb_p, pc_p = chamf_pts[-1], simp_g[idx_p], simp_g[idx_p + 1]
                                    d1x, d1y = pb_p[0] - pa_p[0], pb_p[1] - pa_p[1]
                                    d2x, d2y = pc_p[0] - pb_p[0], pc_p[1] - pb_p[1]
                                    l1, l2 = math.hypot(d1x, d1y), math.hypot(d2x, d2y)
                                    is_90_hv = idx_p >= 2 and (
                                        (abs(d1x) < 0.1 and abs(d2y) < 0.1) or (abs(d1y) < 0.1 and abs(d2x) < 0.1)
                                    )
                                    if is_90_hv and l1 >= 4.0 and l2 >= 4.0:
                                        c_sz = round(min(3.5, 0.30 * l1, 0.30 * l2), 3)
                                        q1 = (round(pb_p[0] - (d1x / l1) * c_sz, 3), round(pb_p[1] - (d1y / l1) * c_sz, 3))
                                        q2 = (round(pb_p[0] + (d2x / l2) * c_sz, 3), round(pb_p[1] + (d2y / l2) * c_sz, 3))
                                        if (
                                            _seg_ok(pa_p[0], pa_p[1], q1[0], q1[1], lid_use, _esc_w, net)
                                            and _seg_ok(q1[0], q1[1], q2[0], q2[1], lid_use, _esc_w, net)
                                            and _seg_ok(q2[0], q2[1], pc_p[0], pc_p[1], lid_use, _esc_w, net)
                                        ):
                                            chamf_pts.append(q1)
                                            chamf_pts.append(q2)
                                            continue
                                    chamf_pts.append(pb_p)
                                chamf_pts.append(simp_g[-1])

                                if len(chamf_pts) >= 2 and all(
                                    _seg_ok(a[0], a[1], b[0], b[1], lid_use, _esc_w, net)
                                    for a, b in zip(chamf_pts, chamf_pts[1:], strict=False)
                                ):
                                    segs_c = tuple(
                                        TrackSpec(net, lid_use, a[0], a[1], b[0], b[1], _esc_w, True)
                                        for a, b in zip(chamf_pts, chamf_pts[1:], strict=False)
                                    )
                                    for sg in segs_c:
                                        trial_existing_on_lid.append(sg)
                                        trial_tracks.append(sg)
                                    trial_used_lats.append(found_lat)
                                    d_mate_c = dp_mates_resolved.get(net)
                                    trial_portals.append(
                                        BgaBusPortal(
                                            bga_designator=_bga.designator,
                                            bus_group=_bgrp,
                                            net=net,
                                            layer_id=lid_use,
                                            portal_xy=chamf_pts[-1],
                                            via_xy=v_pt,
                                            exit_edge=cand_edge,
                                            lane_order=lane_i,
                                            ring_depth=ball.ring_depth,
                                            tracks=segs_c,
                                            ball_num=ball.pad.num,
                                            order_index=lane_i,
                                            is_diff_leg=bool(d_mate_c),
                                            diff_mate=d_mate_c,
                                        )
                                    )

                del trial_existing_on_lid[prev_lid_len:]
                return (tx, ty, trial_portals, trial_tracks, trial_used_lats[len(base_used_lats) :])

            # v6.6 Peer-BGA Multi-Layer Portal Matching: if an earlier BGA in this same call ALREADY
            # escaped members of `items` across multiple inner signal layers (e.g. primary `L17` +
            # overflow `L16`/`L21`), partition `items` by each net's prior-BGA escaped layer so BOTH
            # ends of every BGA-to-BGA bus match layers 1-to-1 (0 cross-layer via walls for eMMC/LPDDR5!).
            prior_lid_buckets: dict[int, list[tuple[BgaBall, ViaSpec]]] = collections.defaultdict(list)
            unmatched_items: list[tuple[BgaBall, ViaSpec]] = []
            for _b_p, _v_p in items:
                _p_ex = portals_by_net.get(_b_p.pad.net)
                if (
                    _p_ex is not None
                    and _p_ex.bga_ref != bga.designator
                    and _p_ex.layer_id in inner_sig_set
                ):
                    prior_lid_buckets[_p_ex.layer_id].append((_b_p, _v_p))
                else:
                    unmatched_items.append((_b_p, _v_p))

            use_peer_layer_split = len(prior_lid_buckets) >= 2
            primary_batch = (
                list(prior_lid_buckets.get(target_lid, ())) + unmatched_items
                if use_peer_layer_split
                else items
            )
            if not primary_batch and use_peer_layer_split:
                target_lid = max(prior_lid_buckets.keys(), key=lambda lid_k: len(prior_lid_buckets[lid_k]))
                primary_batch = list(prior_lid_buckets[target_lid]) + unmatched_items

            for cand_edge in edge_try_list:
                tx, ty, trial_portals, trial_tracks, new_lats_e = _escape_batch_on_layer(primary_batch, target_lid, cand_edge)
                if best_edge_result is None or len(trial_portals) > best_edge_result[0]:
                    best_edge_result = (len(trial_portals), cand_edge, tx, ty, trial_portals, trial_tracks, new_lats_e)
                if len(trial_portals) >= len(primary_batch):
                    break

            # If `target_lid` was completely saturated along all candidate edges (`best == 0`), probe alternate
            # inner signal layers (`inner_sig_layers`) before giving up!
            if (best_edge_result is None or best_edge_result[0] == 0) and len(inner_sig_layers) >= 2:
                alt_lids = sorted(
                    [lid_a for lid_a in inner_sig_layers if lid_a != target_lid],
                    key=lambda lid_a: (occupied_layer_counts[lid_a], inner_sig_layers.index(lid_a)),
                )
                for alt_lid in alt_lids:
                    alt_best = None
                    for cand_edge in edge_try_list:
                        tx, ty, trial_portals, trial_tracks, new_lats_e = _escape_batch_on_layer(primary_batch, alt_lid, cand_edge)
                        if alt_best is None or len(trial_portals) > alt_best[0]:
                            alt_best = (len(trial_portals), cand_edge, tx, ty, trial_portals, trial_tracks, new_lats_e)
                        if len(trial_portals) >= len(primary_batch):
                            break
                    if alt_best is not None and alt_best[0] > 0:
                        target_lid = alt_lid
                        locked_group_lid[bgrp] = alt_lid
                        best_edge_result = alt_best
                        break

            if best_edge_result is not None and best_edge_result[0] > 0:
                _cnt_b, exit_edge, tx, ty, group_portals, commit_trks, new_lats = best_edge_result

                # Enforce differential-pair P/N co-layer atomicity before committing primary layer:
                # if only one leg of a diff pair escaped on `target_lid`, hold both legs for an overflow layer!
                esc_nets_prim = {bp.net for bp in group_portals}
                all_grp_nets = {b_it.pad.net for b_it, _v_it in items}
                orphan_dp_nets: set[str] = set()
                for bp in group_portals:
                    dm = bp.diff_mate
                    if dm and dm in all_grp_nets and dm not in esc_nets_prim:
                        orphan_dp_nets.add(bp.net)
                if orphan_dp_nets and len(inner_sig_layers) >= 2:
                    group_portals = [bp for bp in group_portals if bp.net not in orphan_dp_nets]
                    commit_trks = [tr for tr in commit_trks if tr.net not in orphan_dp_nets]
                    is_h_ex = abs(edge_meta[exit_edge][0]) > 0.5
                    new_lats = [bp.portal_xy[1] if is_h_ex else bp.portal_xy[0] for bp in group_portals]

                existing_tracks_by_layer[target_lid].extend(commit_trks)
                emitted_tracks.extend(commit_trks)
                used_portal_lats_by_edge_lid[(exit_edge, target_lid)].extend(new_lats)
                committed_all_portals: list[BgaBusPortal] = list(group_portals)
                escaped_nets_so_far: set[str] = {bp.net for bp in group_portals}

                # First escape any peer-matched secondary layer buckets directly on their matched layer!
                if use_peer_layer_split:
                    for peer_lid, peer_batch in sorted(prior_lid_buckets.items()):
                        if peer_lid == target_lid:
                            continue
                        p_rem = [(b_it, v_it) for b_it, v_it in peer_batch if b_it.pad.net not in escaped_nets_so_far]
                        if not p_rem:
                            continue
                        _tx_p, _ty_p, p_portals, p_trks, p_lats = _escape_batch_on_layer(p_rem, peer_lid, exit_edge)
                        if not p_portals:
                            continue
                        esc_p = {bp.net for bp in p_portals}
                        rem_p_set = {b_it.pad.net for b_it, _v_it in p_rem}
                        orph_p = {
                            bp.net for bp in p_portals
                            if bp.diff_mate and bp.diff_mate in rem_p_set and bp.diff_mate not in esc_p
                        }
                        if orph_p:
                            p_portals = [bp for bp in p_portals if bp.net not in orph_p]
                            p_trks = [tr for tr in p_trks if tr.net not in orph_p]
                            is_h_ex = abs(edge_meta[exit_edge][0]) > 0.5
                            p_lats = [bp.portal_xy[1] if is_h_ex else bp.portal_xy[0] for bp in p_portals]
                        if p_portals:
                            existing_tracks_by_layer[peer_lid].extend(p_trks)
                            emitted_tracks.extend(p_trks)
                            used_portal_lats_by_edge_lid[(exit_edge, peer_lid)].extend(p_lats)
                            committed_all_portals.extend(p_portals)
                            escaped_nets_so_far.update(bp.net for bp in p_portals)
                            occupied_layer_counts[peer_lid] += 1

                # v6.6 Multi-Layer Overflow BGA Escape: when physical alley capacity on `target_lid` is
                # saturated (e.g. 3x4 12-ball 0.65mm block has max 9 alleys/layer, or dense LPDDR5/MIPI edges),
                # cleanly overflow remaining balls onto secondary inner signal layers (preserving P/N atomicity!).
                remaining_ov = [(b_it, v_it) for b_it, v_it in items if b_it.pad.net not in escaped_nets_so_far]
                if remaining_ov and len(inner_sig_layers) >= 2:
                    partner_ov_votes = collections.Counter(
                        portals_by_net[b_it.pad.net].layer_id
                        for b_it, _v_it in remaining_ov
                        if b_it.pad.net in portals_by_net and portals_by_net[b_it.pad.net].layer_id in inner_sig_set
                    )
                    ov_lids = sorted(
                        [lid_o for lid_o in inner_sig_layers if lid_o != target_lid],
                        key=lambda lid_o, _pov=partner_ov_votes, _ee=exit_edge: (
                            -_pov.get(lid_o, 0),
                            len(used_portal_lats_by_edge_lid[(_ee, lid_o)]),
                            occupied_layer_counts[lid_o],
                            inner_sig_layers.index(lid_o),
                        ),
                    )
                    for ov_lid in ov_lids:
                        if not remaining_ov:
                            break
                        _tx_o, _ty_o, ov_portals, ov_trks, ov_lats = _escape_batch_on_layer(remaining_ov, ov_lid, exit_edge)
                        if not ov_portals:
                            continue
                        esc_ov = {bp.net for bp in ov_portals}
                        rem_set = {b_it.pad.net for b_it, _v_it in remaining_ov}
                        orph_ov = {
                            bp.net for bp in ov_portals
                            if bp.diff_mate and bp.diff_mate in rem_set and bp.diff_mate not in esc_ov
                        }
                        if orph_ov:
                            ov_portals = [bp for bp in ov_portals if bp.net not in orph_ov]
                            ov_trks = [tr for tr in ov_trks if tr.net not in orph_ov]
                            is_h_ex = abs(edge_meta[exit_edge][0]) > 0.5
                            ov_lats = [bp.portal_xy[1] if is_h_ex else bp.portal_xy[0] for bp in ov_portals]
                        if not ov_portals:
                            continue
                        existing_tracks_by_layer[ov_lid].extend(ov_trks)
                        emitted_tracks.extend(ov_trks)
                        used_portal_lats_by_edge_lid[(exit_edge, ov_lid)].extend(ov_lats)
                        committed_all_portals.extend(ov_portals)
                        escaped_nets_so_far.update(bp.net for bp in ov_portals)
                        occupied_layer_counts[ov_lid] += 1
                        remaining_ov = [(b_it, v_it) for b_it, v_it in remaining_ov if b_it.pad.net not in escaped_nets_so_far]

                committed_all_portals.sort(key=lambda bp: (bp.layer_id != target_lid, bp.portal_xy[0] * tx + bp.portal_xy[1] * ty))
                ordered_group_portals: list[BgaBusPortal] = []
                for ord_idx, bp_raw in enumerate(committed_all_portals):
                    bp_c = BgaBusPortal(
                        bga_designator=bp_raw.bga_designator,
                        bus_group=bp_raw.bus_group,
                        net=bp_raw.net,
                        layer_id=bp_raw.layer_id,
                        portal_xy=bp_raw.portal_xy,
                        via_xy=bp_raw.via_xy,
                        exit_edge=bp_raw.exit_edge,
                        lane_order=bp_raw.lane_order,
                        ring_depth=bp_raw.ring_depth,
                        tracks=bp_raw.tracks,
                        ball_num=bp_raw.ball_num,
                        order_index=ord_idx,
                        is_diff_leg=bp_raw.is_diff_leg,
                        diff_mate=bp_raw.diff_mate,
                    )
                    ordered_group_portals.append(bp_c)
                    portals_out.append(bp_c)
                    p_entry = bp_c.to_portal_entry()
                    p_meta = p_entry.to_dict()
                    portals_by_net.setdefault(bp_c.net, p_entry)
                    portals_list_by_net.setdefault(bp_c.net, []).append(p_entry)
                    portal_metadata_by_net.setdefault(bp_c.net, p_meta)
                    portal_metadata_list_by_net.setdefault(bp_c.net, []).append(p_meta)
                occupied_layer_counts[target_lid] += 1
                bus_group_reports.append(
                    {
                        "bga": bga.designator,
                        "bus_group": bgrp,
                        "layer_id": target_lid,
                        "layers_used": sorted({bp.layer_id for bp in ordered_group_portals}),
                        "exit_edge": exit_edge,
                        "escaped_count": len(ordered_group_portals),
                        "total_bus_vias": len(items),
                        "channel_margin": len(ordered_group_portals) - len(items),
                        "trace_width_mil": esc_w,
                        "nets": [bp.net for bp in ordered_group_portals],
                        "ball_nums": [bp.ball_num for bp in ordered_group_portals],
                        "portals": [list(bp.portal_xy) for bp in ordered_group_portals],
                        "portal_metadata": [bp.to_metadata_dict() for bp in ordered_group_portals],
                    }
                )

    dual_bga_matched = sum(1 for plist in portals_list_by_net.values() if len(plist) >= 2)
    dual_bga_same_layer = sum(
        1 for plist in portals_list_by_net.values() if len(plist) >= 2 and len({p[0] for p in plist}) == 1
    )
    congestion_feedback = _build_bus_congestion_feedback(
        pcb,
        bga_arrays=bga_arrays,
        bus_group_reports=bus_group_reports,
        portals_list_by_net=portals_list_by_net,
        ext_pads_by_net=ext_pads_by_net,
    )

    return {
        "ok": True,
        "portals": portals_out,
        "portals_by_net": portals_by_net,
        "portals_list_by_net": portals_list_by_net,
        "portal_metadata_by_net": portal_metadata_by_net,
        "portal_metadata_list_by_net": portal_metadata_list_by_net,
        "tracks": emitted_tracks,
        "bus_groups": bus_group_reports,
        "congestion_feedback": congestion_feedback,
        "stats": {
            "portals_created": len(portals_out),
            "tracks_added": len(emitted_tracks),
            "bus_groups_count": len(bus_group_reports),
            "dual_bga_matched_nets": dual_bga_matched,
            "dual_bga_same_layer_nets": dual_bga_same_layer,
        },
    }


# ---------------------------------------------------------------------------
# D006 Joint Power Decoupling, Via Occupancy & Congestion Feedback Engine (v6.2)
# ---------------------------------------------------------------------------

_MM_PER_MIL = 0.0254


def _segments_strictly_cross(
    a: tuple[float, float],
    b: tuple[float, float],
    c: tuple[float, float],
    d: tuple[float, float],
) -> bool:
    def _orient(p: tuple[float, float], q: tuple[float, float], r: tuple[float, float]) -> float:
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    o1 = _orient(a, b, c)
    o2 = _orient(a, b, d)
    o3 = _orient(c, d, a)
    o4 = _orient(c, d, b)
    return (o1 * o2 < -1e-9) and (o3 * o4 < -1e-9)


def _count_flyline_crossings(
    pairs: Sequence[tuple[str, tuple[float, float], tuple[float, float]]],
) -> tuple[int, float]:
    """Return `(strict_crossing_pairs, total_euclidean_length_mm)` across endpoint pairs."""
    n = len(pairs)
    crossings = 0
    total_mil = 0.0
    for i in range(n):
        _, a1, a2 = pairs[i]
        total_mil += math.hypot(a1[0] - a2[0], a1[1] - a2[1])
        for j in range(i + 1, n):
            _, b1, b2 = pairs[j]
            if _segments_strictly_cross(a1, a2, b1, b2):
                crossings += 1
    return crossings, round(total_mil * _MM_PER_MIL, 3)


def _count_order_inversions(seq_a: Sequence[str], seq_b: Sequence[str]) -> int:
    """Return minimum pairwise order inversions between two endpoint net orderings (allowing full reversal)."""
    common = [n for n in seq_a if n in set(seq_b)]
    if len(common) < 2:
        return 0
    pos_b = {n: i for i, n in enumerate(seq_b)}
    ranks = [pos_b[n] for n in common]
    inv_fwd = sum(1 for i in range(len(ranks)) for j in range(i + 1, len(ranks)) if ranks[i] > ranks[j])
    total_pairs = len(ranks) * (len(ranks) - 1) // 2
    return min(inv_fwd, total_pairs - inv_fwd)


def _transform_comp_pt_local(
    comp: PcbComponent,
    wx0: float,
    wy0: float,
    new_x: float,
    new_y: float,
    new_angle: float,
    new_layer: int | None = None,
) -> tuple[float, float]:
    """Transform a point on `comp` to `(new_x, new_y, new_angle, new_layer)` respecting EasyEDA Bottom Y-mirror."""
    target_l = comp.layer_id if new_layer is None else int(new_layer)
    if target_l == comp.layer_id:
        diff = (new_angle - comp.angle) % 360.0
        dx0, dy0 = wx0 - comp.x, wy0 - comp.y
        if abs(diff) < 1e-3:
            return (new_x + dx0, new_y + dy0)
        rad = math.radians(diff)
        ca, sa = math.cos(rad), math.sin(rad)
        return (new_x + dx0 * ca - dy0 * sa, new_y + dx0 * sa + dy0 * ca)
    rad0 = math.radians(-comp.angle)
    c0, s0 = math.cos(rad0), math.sin(rad0)
    dx0, dy0 = wx0 - comp.x, wy0 - comp.y
    lx = dx0 * c0 - dy0 * s0
    ly = -(dx0 * s0 + dy0 * c0)
    rad1 = math.radians(new_angle)
    c1, s1 = math.cos(rad1), math.sin(rad1)
    return (new_x + lx * c1 - ly * s1, new_y + lx * s1 + ly * c1)


def _evaluate_partner_orientations(
    src_pts_by_net: Mapping[str, tuple[float, float]],
    partner_comp: PcbComponent,
    *,
    trial_orientations: Sequence[float] = (0.0, 90.0, 180.0, 270.0),
) -> list[dict[str, Any]]:
    """Evaluate flyline crossings and total length across candidate orientations of `partner_comp`."""
    partner_pads_by_net: dict[str, PcbPad] = {}
    for p in partner_comp.pads:
        if p.net and p.net in src_pts_by_net and p.net not in partner_pads_by_net:
            partner_pads_by_net[p.net] = p
    shared_nets = sorted(partner_pads_by_net)
    if len(shared_nets) < 2:
        return []
    out: list[dict[str, Any]] = []
    for ang in trial_orientations:
        pairs: list[tuple[str, tuple[float, float], tuple[float, float]]] = []
        for net in shared_nets:
            p = partner_pads_by_net[net]
            tx, ty = _transform_comp_pt_local(
                partner_comp, p.x, p.y, partner_comp.x, partner_comp.y, float(ang), partner_comp.layer_id
            )
            pairs.append((net, src_pts_by_net[net], (tx, ty)))
        cross, tot_mm = _count_flyline_crossings(pairs)
        out.append(
            {
                "angle": float(ang) % 360.0,
                "crossing_pairs": cross,
                "max_pairs": len(shared_nets) * (len(shared_nets) - 1) // 2,
                "total_wirelength_mm": tot_mm,
                "shared_nets": len(shared_nets),
            }
        )
    return out


def _build_bus_congestion_feedback(
    pcb: ParsedPcb,
    *,
    bga_arrays: Sequence[BgaArrayInfo],
    bus_group_reports: Sequence[Mapping[str, Any]],
    portals_list_by_net: Mapping[str, Sequence[BgaPortalEntry]],
    ext_pads_by_net: Mapping[str, Sequence[tuple[str, PcbPad]]],
) -> list[dict[str, Any]]:
    """Synthesize D006 actionable `congestion_feedback` from BGA bus escape capacity, crossings & partner orientation."""
    bga_by_des = {b.designator: b for b in bga_arrays}
    feedback: list[dict[str, Any]] = []
    edge_load_counter: dict[tuple[str, str, int], int] = collections.Counter()
    for rep in bus_group_reports:
        edge_load_counter[(str(rep["bga"]), str(rep["exit_edge"]), int(rep["layer_id"]))] += int(
            rep.get("total_bus_vias", 0)
        )

    for rep in bus_group_reports:
        bga_des = str(rep["bga"])
        bgrp = str(rep["bus_group"])
        lid = int(rep["layer_id"])
        exit_edge = str(rep["exit_edge"])
        req_ch = int(rep.get("total_bus_vias", 0))
        avail_ch = int(rep.get("escaped_count", 0))
        nets_esc = list(rep.get("nets") or ())
        bga = bga_by_des.get(bga_des)
        if bga is None:
            continue

        # Gather ALL bus nets belonging to this BGA & group (including unescaped ones!)
        all_grp_balls: dict[str, BgaBall] = {}
        for ball in bga.balls:
            if ball.net_role != "sig" or not ball.pad.net:
                continue
            bg_c = classify_bga_bus_group(ball.pad.net)
            if bg_c is not None and (bgrp == bg_c or bgrp.startswith(f"{bg_c}_")):
                all_grp_balls.setdefault(ball.pad.net, ball)
        if not all_grp_balls:
            for n_e in nets_esc:
                hit_b = next((b for b in bga.balls if b.pad.net == n_e), None)
                if hit_b is not None:
                    all_grp_balls[n_e] = hit_b

        # Find dominant partner component sharing these bus nets
        partner_counts: dict[str, int] = collections.Counter()
        for n_g in all_grp_balls:
            for des_e, _p_e in ext_pads_by_net.get(n_g, ()):
                if des_e != bga_des:
                    partner_counts[des_e] += 1
        partner_ref = partner_counts.most_common(1)[0][0] if partner_counts else ""
        partner_comp = pcb.components.get(partner_ref) if partner_ref else None

        # Region bbox spans the bus balls + exit moat on this BGA
        bxs = [b.pad.x for b in all_grp_balls.values()] or [bga.center_x]
        bys = [b.pad.y for b in all_grp_balls.values()] or [bga.center_y]
        reg_bbox = [
            round(min(bxs) - 2.0 * bga.pitch_mil, 2),
            round(min(bys) - 2.0 * bga.pitch_mil, 2),
            round(max(bxs) + 2.0 * bga.pitch_mil, 2),
            round(max(bys) + 2.0 * bga.pitch_mil, 2),
        ]

        # Compute flyline crossings & portal order inversions against dominant partner
        crossing_pairs = 0
        total_wl_mm = 0.0
        order_inversions = 0
        orient_evals: list[dict[str, Any]] = []
        if partner_comp is not None:
            src_pts = {n_g: (b_g.pad.x, b_g.pad.y) for n_g, b_g in all_grp_balls.items()}
            orient_evals = _evaluate_partner_orientations(src_pts, partner_comp)
            cur_ang = float(partner_comp.angle) % 360.0
            cur_eval = min(orient_evals, key=lambda e: abs(((e["angle"] - cur_ang + 180.0) % 360.0) - 180.0), default=None)
            if cur_eval is not None:
                crossing_pairs = int(cur_eval["crossing_pairs"])
                total_wl_mm = float(cur_eval["total_wirelength_mm"])
            # Order inversions between escaped portals on this BGA and partner portals/pads
            if len(nets_esc) >= 2:
                is_h = exit_edge in {"E", "W"}
                partner_lats: list[tuple[float, str]] = []
                for n_e in nets_esc:
                    plist_n = portals_list_by_net.get(n_e, ())
                    partner_p = next((pe for pe in plist_n if pe.bga_ref == partner_ref), None)
                    if partner_p is not None:
                        p_is_h = partner_p.exit_edge in {"E", "W"}
                        partner_lats.append((partner_p.y if p_is_h else partner_p.x, n_e))
                    else:
                        pp = next((p for p in partner_comp.pads if p.net == n_e), None)
                        if pp is not None:
                            partner_lats.append((pp.y if is_h else pp.x, n_e))
                partner_lats.sort(key=lambda t: t[0])
                order_inversions = _count_order_inversions(nets_esc, [t[1] for t in partner_lats])

        # Identify concrete blockers & suggested upstream action
        blockers: list[dict[str, Any]] = []
        unescaped_nets = sorted(set(all_grp_balls) - set(nets_esc))
        if unescaped_nets:
            blockers.append(
                {
                    "kind": "channel_deficit",
                    "missing_nets": unescaped_nets,
                    "deficit": max(0, req_ch - avail_ch),
                    "bga_pitch_mm": bga.pitch_mm,
                }
            )
        if partner_comp is not None and crossing_pairs >= 4:
            blockers.append(
                {
                    "kind": "endpoint_crossing",
                    "partner_ref": partner_ref,
                    "partner_angle": round(float(partner_comp.angle) % 360.0, 1),
                    "crossing_pairs": crossing_pairs,
                    "order_inversions": order_inversions,
                }
            )

        # Check if rotating the partner significantly improves crossings/wirelength
        best_rot: dict[str, Any] | None = None
        if partner_comp is not None and orient_evals:
            best_rot = min(orient_evals, key=lambda e: (e["crossing_pairs"], e["total_wirelength_mm"]))
        rot_improves = (
            best_rot is not None
            and partner_comp is not None
            and abs(((best_rot["angle"] - (float(partner_comp.angle) % 360.0) + 180.0) % 360.0) - 180.0) >= 45.0
            and (
                best_rot["crossing_pairs"] <= crossing_pairs - 3
                or (best_rot["crossing_pairs"] < crossing_pairs and best_rot["total_wirelength_mm"] < total_wl_mm * 0.92)
            )
        )

        # Check if exit edge faces away from dominant partner
        edge_faces_away = False
        ideal_edge = exit_edge
        if partner_comp is not None:
            dx_p = partner_comp.x - bga.center_x
            dy_p = partner_comp.y - bga.center_y
            ideal_edge = ("E" if dx_p >= 0 else "W") if abs(dx_p) >= abs(dy_p) else ("N" if dy_p >= 0 else "S")
            if ideal_edge != exit_edge:
                edge_faces_away = True
                blockers.append(
                    {
                        "kind": "non_facing_exit_edge",
                        "current_exit_edge": exit_edge,
                        "ideal_exit_edge": ideal_edge,
                        "partner_ref": partner_ref,
                    }
                )

        # Determine actionable upstream recommendation
        suggested_action = "none"
        action_detail: dict[str, Any] = {}
        severity = "LOW"
        if rot_improves and best_rot is not None and partner_comp is not None:
            suggested_action = "rotate_part"
            severity = "HIGH" if (crossing_pairs >= 8 or avail_ch < req_ch) else "MEDIUM"
            action_detail = {
                "target_ref": partner_ref,
                "current_angle": round(float(partner_comp.angle) % 360.0, 1),
                "recommended_angle": best_rot["angle"],
                "current_crossings": crossing_pairs,
                "recommended_crossings": best_rot["crossing_pairs"],
                "current_wirelength_mm": total_wl_mm,
                "recommended_wirelength_mm": best_rot["total_wirelength_mm"],
            }
        elif avail_ch < req_ch and edge_faces_away:
            suggested_action = "change_fanout_edge"
            severity = "HIGH"
            action_detail = {
                "target_ref": bga_des,
                "bus_group": bgrp,
                "current_exit_edge": exit_edge,
                "recommended_exit_edge": ideal_edge,
            }
        elif avail_ch < req_ch and edge_load_counter[(bga_des, exit_edge, lid)] > req_ch:
            suggested_action = "change_layer"
            severity = "HIGH"
            action_detail = {
                "target_ref": bga_des,
                "bus_group": bgrp,
                "current_layer_id": lid,
                "co_edge_load": edge_load_counter[(bga_des, exit_edge, lid)],
            }
        elif avail_ch < req_ch:
            suggested_action = "move_part" if partner_ref else "change_fanout_edge"
            severity = "MEDIUM"
            action_detail = {
                "target_ref": partner_ref or bga_des,
                "bus_group": bgrp,
                "deficit": req_ch - avail_ch,
            }
        elif order_inversions >= 4:
            suggested_action = "rotate_part" if partner_ref else "change_fanout_edge"
            severity = "MEDIUM"
            action_detail = {
                "target_ref": partner_ref or bga_des,
                "order_inversions": order_inversions,
            }

        if blockers or suggested_action != "none":
            feedback.append(
                {
                    "interface": bgrp,
                    "bga_ref": bga_des,
                    "partner_ref": partner_ref,
                    "region_bbox_mil": reg_bbox,
                    "layer_id": lid,
                    "exit_edge": exit_edge,
                    "required_channels": req_ch,
                    "available_channels": avail_ch,
                    "channel_margin": avail_ch - req_ch,
                    "crossing_pairs": crossing_pairs,
                    "order_inversions": order_inversions,
                    "total_wirelength_mm": total_wl_mm,
                    "blockers": blockers,
                    "severity": severity,
                    "suggested_upstream_action": suggested_action,
                    "action_detail": action_detail,
                }
            )
    return feedback


def _cap_transformed_geometry(
    comp: PcbComponent,
    cx: float,
    cy: float,
    angle: float,
    layer_id: int,
    *,
    body_local_mil: tuple[float, float, float, float] | None = None,
) -> tuple[tuple[float, float, float, float], list[tuple[str, str, float, float, float, float, float, float]]]:
    """Return `(world_bbox, pad_rects)` where each pad rect is `(num, net, x1, y1, x2, y2, px, py)`."""
    rot90 = int(round(abs(angle - comp.angle))) % 180 == 90
    xs: list[float] = []
    ys: list[float] = []
    b0 = comp.bbox
    for bx_c, by_c in ((b0[0], b0[1]), (b0[2], b0[1]), (b0[2], b0[3]), (b0[0], b0[3])):
        tx, ty = _transform_comp_pt_local(comp, bx_c, by_c, cx, cy, angle, layer_id)
        xs.append(tx)
        ys.append(ty)
    if body_local_mil is not None:
        lx1, ly1, lx2, ly2 = body_local_mil
        rad = math.radians(angle)
        ca, sa = math.cos(rad), math.sin(rad)
        for lx, ly_raw in ((lx1, ly1), (lx2, ly1), (lx2, ly2), (lx1, ly2)):
            ly = -ly_raw if layer_id == 2 else ly_raw
            xs.append(cx + lx * ca - ly * sa)
            ys.append(cy + lx * sa + ly * ca)

    pad_rects: list[tuple[str, str, float, float, float, float, float, float]] = []
    for p in comp.pads:
        px, py = _transform_comp_pt_local(comp, p.x, p.y, cx, cy, angle, layer_id)
        pw, ph = (p.height, p.width) if rot90 else (p.width, p.height)
        x1, y1, x2, y2 = px - 0.5 * pw, py - 0.5 * ph, px + 0.5 * pw, py + 0.5 * ph
        xs.extend((x1, x2))
        ys.extend((y1, y2))
        pad_rects.append((p.num, p.net or "", x1, y1, x2, y2, px, py))
    return ((min(xs), min(ys), max(xs), max(ys)), pad_rects)


def _can_l1_bridge_released_set(
    released_rcs: set[tuple[int, int]],
    all_net_rcs: set[tuple[int, int]],
    *,
    min_committed_count: int = 1,
) -> bool:
    """Verify via 4-connected BFS that every ball in `released_rcs` reaches >= 1 remaining committed ball on L1."""
    committed = all_net_rcs - released_rcs
    if len(committed) < min_committed_count:
        return False
    if not released_rcs:
        return True
    q: collections.deque[tuple[int, int]] = collections.deque(committed)
    visited: set[tuple[int, int]] = set(committed)
    while q:
        r, c = q.popleft()
        for dr, dc in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nr, nc = r + dr, c + dc
            if (nr, nc) in released_rcs and (nr, nc) not in visited:
                visited.add((nr, nc))
                q.append((nr, nc))
    return released_rcs.issubset(visited)


def _cap_p4_min_dam_against_vias(
    pad_rects: Sequence[tuple[str, str, float, float, float, float, float, float]],
    vias: Sequence[Any],
    *,
    min_smd_via_dam_mil: float = 5.5,
    foreign_via_clearance_mil: float = 4.0,
) -> tuple[bool, float, dict[str, Any] | None]:
    """Strictly verify ordinary SMD P4 solder-mask dam & foreign via clearance on EVERY pad."""
    min_dam = float("inf")
    worst_blocker: dict[str, Any] | None = None
    for pnum, pnet, x1, y1, x2, y2, px, py in pad_rects:
        for v in vias:
            vx = float(v["x"]) if isinstance(v, Mapping) else float(v.x)
            vy = float(v["y"]) if isinstance(v, Mapping) else float(v.y)
            if abs(vx - px) > 90.0 or abs(vy - py) > 90.0:
                continue
            vd = float(v["via_d"]) if isinstance(v, Mapping) else float(v.via_d)
            vnet = str(v["net"]) if isinstance(v, Mapping) else str(v.net or "")
            edge_d = _pt_rect_dist(vx, vy, x1, y1, x2, y2)
            dam = edge_d - 0.5 * vd
            if dam < min_dam:
                min_dam = dam
            same_net = bool(pnet and vnet and pnet == vnet)
            req = min_smd_via_dam_mil if same_net else max(foreign_via_clearance_mil, min_smd_via_dam_mil)
            if dam < req - 1e-4:
                worst_blocker = {
                    "blocker_type": "pad_p4_tombstone" if same_net else "foreign_via_clearance",
                    "pad_num": pnum,
                    "pad_net": pnet,
                    "via_net": vnet,
                    "via_xy_mil": [round(vx, 2), round(vy, 2)],
                    "dam_mil": round(dam, 3),
                    "required_dam_mil": round(req, 3),
                }
                return (False, round(min_dam, 3), worst_blocker)
    return (True, round(min_dam if math.isfinite(min_dam) else 999.0, 3), None)


def plan_bga_power_decoupling_and_escape(
    pcb: ParsedPcb,
    *,
    bga_ref: str | None = None,
    power_domains: Sequence[str] | None = None,
    signal_interfaces: Sequence[str] | None = None,
    bga_vippo: bool | None = None,
    trace_width_mil: float = 3.5,
    clearance_mil: float = 3.5,
    via_od_mil: float | None = None,
    via_drill_mil: float | None = None,
    min_smd_via_dam_mil: float = 5.5,
    min_hole_gap_mil: float | None = None,
    routing_layers: tuple[int, ...] = (),
    plane_layers: tuple[int, ...] = (),
    exclude_nets: set[str] | None = None,
    diff_pair_mates: Mapping[str, str] | None = None,
    body_outlines_mil: Mapping[str, tuple[float, float, float, float]] | None = None,
    preferred_exit_edges: Mapping[str, str] | None = None,
    preferred_bus_layers: Mapping[str, int] | None = None,
    target_bga_refs: set[str] | None = None,
    allow_pocket_release: bool = True,
    max_caps_per_domain: int | None = None,
    candidate_id: str = "joint_v62",
    interface_groups: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """Jointly solve BGA power-domain local decoupling, power/GND via selection, return paths, and signal escape.

    Within ONE coherent candidate:
      1. Separates `committed_vias` (hard real occupancy), `predicted_vias` (speculative), and
         `unselected_vias` (NC balls, Ring-0 outer escapes, and L1-bridged shared power/GND pocket balls
         that are legally released and NEVER block backside decoupling or neighboring layouts).
      2. Protects ALL signal balls and signal escape channels (power decoupling pockets NEVER steal
         signal vias or block high-speed bus alleys).
      3. Strictly enforces ordinary SMD pad P4 (`dam >= min_smd_via_dam_mil`), hole/cutout clearances,
         and true entity-body assembly rules on every backside decoupling capacitor.
      4. Returns full D006 contract fields: `via_occupancy`, `decoupling_report`, `congestion_feedback`,
         `portals_by_net`, `portals_list_by_net`, `portal_metadata_by_net`, `tracks`, `vias`, `placements`.
    """
    bga_arrays_all = detect_bga_arrays(pcb)
    if not bga_arrays_all:
        return {
            "ok": True,
            "bga_ref": "",
            "via_occupancy": {"committed_vias": [], "predicted_vias": [], "unselected_vias": []},
            "decoupling_report": {"domains": {}, "worst_domain": None, "rejected_candidates": [], "p4_all_caps_clean": True},
            "congestion_feedback": [],
            "portals": [],
            "portals_by_net": {},
            "portals_list_by_net": {},
            "portal_metadata_by_net": {},
            "portal_metadata_list_by_net": {},
            "tracks": [],
            "vias": [],
            "layer_assignments": {},
            "vippo_pad_keys": set(),
            "placements": {},
            "bus_groups": [],
            "warnings": [],
            "stats": {},
        }

    if bga_ref and any(b.designator == bga_ref for b in bga_arrays_all):
        primary_bga = next(b for b in bga_arrays_all if b.designator == bga_ref)
    else:
        primary_bga = max(bga_arrays_all, key=lambda b: (b.ball_count, b.designator))

    cu_layers = active_copper_layers(pcb)
    layer_count = len(cu_layers)
    is_6plus = layer_count >= 6
    default_od = 14.0 if is_6plus else 24.2
    default_dr = 8.0 if is_6plus else 12.1
    eff_od = float(via_od_mil) if via_od_mil is not None else default_od
    eff_dr = float(via_drill_mil) if via_drill_mil is not None else default_dr
    mode = select_bga_fanout_mode(primary_bga, layer_count, bga_vippo=bga_vippo)
    if mode == "vippo" and (primary_bga.pitch_mil - eff_od) < 3.5:
        eff_od = round(max(10.0, primary_bga.pitch_mil - 4.0), 2)
        eff_dr = round(min(eff_dr, max(4.0, eff_od - 4.0)), 2)

    via_r = 0.5 * eff_od
    opp_lid = 2 if primary_bga.layer_id == 1 else 1
    body_map = dict(body_outlines_mil or {})
    bx_bd0, by_bd0, bx_bd1, by_bd1 = pcb.board_bbox
    edge_guard = 16.0
    hole_boxes = list(pcb.cutouts) + list(pcb.footprint_holes)

    # Identify partner BGAs sharing requested signal interfaces so dual-BGA portals stay synchronized
    eff_bga_refs: set[str] | None = set(target_bga_refs) if target_bga_refs is not None else None
    if eff_bga_refs is None and signal_interfaces:
        iface_uppers = tuple(str(s).strip().upper() for s in signal_interfaces if str(s).strip())
        matched_refs = {primary_bga.designator}
        for arr in bga_arrays_all:
            if arr.designator == primary_bga.designator:
                continue
            if any(
                b.pad.net and any(iu in b.pad.net.upper() for iu in iface_uppers)
                for b in arr.balls
            ):
                matched_refs.add(arr.designator)
        eff_bga_refs = matched_refs

    # Group primary BGA balls by net & grid coordinates
    balls_by_rc: dict[tuple[int, int], BgaBall] = {(b.row_idx, b.col_idx): b for b in primary_bga.balls}
    net_rcs: dict[str, set[tuple[int, int]]] = collections.defaultdict(set)
    for b in primary_bga.balls:
        if b.pad.net and b.net_role != "nc":
            net_rcs[b.pad.net].add((b.row_idx, b.col_idx))

    # Discover target power domains on primary BGA
    if power_domains is not None:
        domain_list = [str(d).strip() for d in power_domains if str(d).strip() and str(d).strip() in net_rcs]
    else:
        domain_list = sorted(
            {
                b.pad.net
                for b in primary_bga.balls
                if b.net_role == "pwr" and b.pad.net and len(net_rcs.get(b.pad.net, ())) >= 2
            },
            key=lambda n: (-len(net_rcs[n]), n),
        )

    # Discover 2-pin SMD decoupling capacitors for each domain (preserve caps already co-designed inside another BGA's belly!)
    other_bga_bboxes = [arr.bbox for arr in bga_arrays_all if arr.designator != primary_bga.designator]
    domain_caps: dict[str, list[PcbComponent]] = {}
    all_target_cap_refs: set[str] = set()
    for dom in domain_list:
        caps_d: list[PcbComponent] = []
        for ref, comp in sorted(pcb.components.items()):
            if not ref.upper().startswith("C") or len(comp.pads) != 2:
                continue
            if any(p.hole_d > 0.1 or p.layer_id == 12 for p in comp.pads):
                continue
            if comp.layer_id == opp_lid and any(
                obx0 <= comp.x <= obx1 and oby0 <= comp.y <= oby1 for obx0, oby0, obx1, oby1 in other_bga_bboxes
            ):
                continue
            pnets = [p.net or "" for p in comp.pads]
            if dom in pnets and any(GND_NET_RE.match(pn) for pn in pnets):
                caps_d.append(comp)
                all_target_cap_refs.add(ref)
        # Small HF caps (0201 -> 0402 -> 0603) claim tight belly pockets first!
        caps_d.sort(
            key=lambda c: (
                round((c.bbox[2] - c.bbox[0]) * (c.bbox[3] - c.bbox[1]), 1),
                c.designator,
            )
        )
        if max_caps_per_domain is not None and max_caps_per_domain > 0:
            caps_d = caps_d[:max_caps_per_domain]
        domain_caps[dom] = caps_d

    # Precompute baseline planar distances for every domain before joint pocket search
    baseline_domain_dists: dict[str, list[float]] = {}
    for dom in domain_list:
        load_balls_d = [balls_by_rc[rc] for rc in sorted(net_rcs[dom])]
        dists_b: list[float] = []
        for cap in domain_caps.get(dom, ()):
            pwr_pads = [p for p in cap.pads if p.net == dom]
            if pwr_pads and load_balls_d:
                d_mm = min(math.hypot(pp.x - lb.pad.x, pp.y - lb.pad.y) for pp in pwr_pads for lb in load_balls_d) * _MM_PER_MIL
                dists_b.append(round(d_mm, 3))
        baseline_domain_dists[dom] = dists_b

    # Existing opposite-side fixed components (excluding target caps being jointly placed)
    placed_opp_boxes: list[tuple[str, tuple[float, float, float, float]]] = []
    for ref_o, comp_o in sorted(pcb.components.items()):
        if ref_o == primary_bga.designator or ref_o in all_target_cap_refs:
            continue
        if comp_o.layer_id == opp_lid:
            bb_o, _ = _cap_transformed_geometry(
                comp_o,
                comp_o.x,
                comp_o.y,
                comp_o.angle,
                comp_o.layer_id,
                body_local_mil=body_map.get(ref_o) or body_map.get(comp_o.footprint_name),
            )
            placed_opp_boxes.append((ref_o, bb_o))

    # External fixed committed vias (outside primary_bga's ball positions) PLUS predicted VIPPO sites
    # on ALL other BGA arrays (`cap_guard_vias`) so perimeter apron caps never land on partner-BGA vias!
    bga_ball_pts = [(b.pad.x, b.pad.y) for b in primary_bga.balls]
    fixed_ext_vias: list[Any] = [
        v
        for v in (*pcb.vias, *pcb.footprint_vias)
        if all(math.hypot(v.x - bx, v.y - by) > 2.5 for bx, by in bga_ball_pts)
    ]
    cap_guard_vias: list[Any] = list(fixed_ext_vias)
    for other_arr in bga_arrays_all:
        if other_arr.designator == primary_bga.designator:
            continue
        o_od = 11.81 if (is_6plus and other_arr.pitch_mil < 22.0) else eff_od
        o_dr = 5.91 if (is_6plus and other_arr.pitch_mil < 22.0) else eff_dr
        for ob in other_arr.balls:
            if ob.net_role != "nc":
                cap_guard_vias.append(ViaSpec(ob.pad.net, ob.pad.x, ob.pad.y, o_od, o_dr, True))

    # Jointly select pockets & place backside decoupling capacitors
    released_rcs_global: set[tuple[int, int]] = set()
    released_rcs_by_net: dict[str, set[tuple[int, int]]] = collections.defaultdict(set)
    updated_cap_placements: dict[str, tuple[float, float, float, int]] = {}
    cap_assignment_meta: dict[str, dict[str, Any]] = {}
    rejected_candidates: list[dict[str, Any]] = []
    assembly_clear = 10.0

    # Spatial bucket indices (100-mil cells) for O(1) assembly, P4-via, and BGA-ball lookup (20x faster on 1,500-part boards!)
    _BKT = 100.0
    opp_box_buckets: dict[tuple[int, int], list[tuple[str, tuple[float, float, float, float]]]] = collections.defaultdict(list)

    def _index_opp_box(ref_i: str, bb_i: tuple[float, float, float, float]) -> None:
        ix0, ix1 = int(math.floor((bb_i[0] - 12.0) / _BKT)), int(math.floor((bb_i[2] + 12.0) / _BKT))
        iy0, iy1 = int(math.floor((bb_i[1] - 12.0) / _BKT)), int(math.floor((bb_i[3] + 12.0) / _BKT))
        for ix in range(ix0, ix1 + 1):
            for iy in range(iy0, iy1 + 1):
                opp_box_buckets[(ix, iy)].append((ref_i, bb_i))

    def _query_opp_asm_hit(bb_q: tuple[float, float, float, float], clear_q: float) -> str | None:
        ix0, ix1 = int(math.floor((bb_q[0] - clear_q) / _BKT)), int(math.floor((bb_q[2] + clear_q) / _BKT))
        iy0, iy1 = int(math.floor((bb_q[1] - clear_q) / _BKT)), int(math.floor((bb_q[3] + clear_q) / _BKT))
        q0, q1, q2, q3 = bb_q[0] - clear_q, bb_q[1] - clear_q, bb_q[2] + clear_q, bb_q[3] + clear_q
        for ix in range(ix0, ix1 + 1):
            for iy in range(iy0, iy1 + 1):
                for ref_o, ob in opp_box_buckets.get((ix, iy), ()):
                    if q2 > ob[0] and ob[2] > q0 and q3 > ob[1] and ob[3] > q1:
                        return ref_o
        return None

    for ref_o, bb_o in placed_opp_boxes:
        _index_opp_box(ref_o, bb_o)

    via_guard_buckets: dict[tuple[int, int], list[Any]] = collections.defaultdict(list)
    for gv in cap_guard_vias:
        vx_g = float(gv["x"]) if isinstance(gv, Mapping) else float(gv.x)
        vy_g = float(gv["y"]) if isinstance(gv, Mapping) else float(gv.y)
        via_guard_buckets[(int(math.floor(vx_g / _BKT)), int(math.floor(vy_g / _BKT)))].append(gv)

    def _nearby_guard_vias(cx_q: float, cy_q: float) -> list[Any]:
        bx_q, by_q = int(math.floor(cx_q / _BKT)), int(math.floor(cy_q / _BKT))
        out_v: list[Any] = []
        for dx_b in (-1, 0, 1):
            for dy_b in (-1, 0, 1):
                lst_v = via_guard_buckets.get((bx_q + dx_b, by_q + dy_b))
                if lst_v:
                    out_v.extend(lst_v)
        return out_v

    gnd_balls_all = [b for b in primary_bga.balls if b.net_role == "gnd"]
    bga_balls_list = list(primary_bga.balls)
    bga_ball_buckets: dict[tuple[int, int], list[BgaBall]] = collections.defaultdict(list)
    for b_i in bga_balls_list:
        bga_ball_buckets[(int(math.floor(b_i.pad.x / _BKT)), int(math.floor(b_i.pad.y / _BKT)))].append(b_i)
    p_mil = primary_bga.pitch_mil
    bx0_b, by0_b, bx1_b, by1_b = primary_bga.bbox

    # Precompute per-domain load balls, nearby GND balls & lattice candidate centers once, then place HF caps
    # round-robin across ALL core domains so every rail receives tight <2 mm belly decoupling before bulk caps!
    domain_geom: dict[str, tuple[list[BgaBall], float, float, list[BgaBall], list[tuple[float, float, float]]]] = {}
    for dom in domain_list:
        load_balls_d = [balls_by_rc[rc] for rc in sorted(net_rcs[dom])]
        if not load_balls_d:
            continue
        dom_cx_d = sum(b.pad.x for b in load_balls_d) / len(load_balls_d)
        dom_cy_d = sum(b.pad.y for b in load_balls_d) / len(load_balls_d)
        near_gnd_d = [
            gb
            for gb in gnd_balls_all
            if min(math.hypot(gb.pad.x - lb.pad.x, gb.pad.y - lb.pad.y) for lb in load_balls_d) <= 3.5 * p_mil
        ]
        anchor_balls_d = load_balls_d + near_gnd_d
        cand_centers_d: list[tuple[float, float, float]] = []
        seen_xy_d: set[tuple[int, int]] = set()
        for ab in anchor_balls_d:
            for ox, oy in ((0.0, 0.0), (0.5 * p_mil, 0.0), (0.0, 0.5 * p_mil), (0.5 * p_mil, 0.5 * p_mil)):
                tx = round(ab.pad.x + ox, 2)
                ty = round(ab.pad.y + oy, 2)
                key_xy = (int(round(tx * 2.0)), int(round(ty * 2.0)))
                if key_xy in seen_xy_d:
                    continue
                seen_xy_d.add(key_xy)
                d_dom = min(math.hypot(tx - lb.pad.x, ty - lb.pad.y) for lb in load_balls_d)
                if d_dom <= 4.0 * p_mil:
                    cand_centers_d.append((d_dom, tx, ty))
        cand_centers_d.sort(key=lambda t: t[0])
        domain_geom[dom] = (load_balls_d, dom_cx_d, dom_cy_d, near_gnd_d, cand_centers_d)

    # Fair round-robin queue: HF 0201/0402 caps interleaved across all domains first, then larger bulk caps
    hf_queues: dict[str, list[PcbComponent]] = {}
    bulk_queues: dict[str, list[PcbComponent]] = {}
    for dom in domain_list:
        if dom not in domain_geom:
            continue
        hf_queues[dom] = [
            c for c in domain_caps.get(dom, ())
            if max(c.bbox[2] - c.bbox[0], c.bbox[3] - c.bbox[1]) <= 65.0
        ]
        bulk_queues[dom] = [
            c for c in domain_caps.get(dom, ())
            if max(c.bbox[2] - c.bbox[0], c.bbox[3] - c.bbox[1]) > 65.0
        ]
    ordered_dom_caps: list[tuple[str, PcbComponent]] = []
    for q_map in (hf_queues, bulk_queues):
        max_len = max((len(v) for v in q_map.values()), default=0)
        for idx_rr in range(max_len):
            for dom in domain_list:
                lst_q = q_map.get(dom)
                if lst_q and idx_rr < len(lst_q):
                    ordered_dom_caps.append((dom, lst_q[idx_rr]))

    for dom, cap in ordered_dom_caps:
        load_balls, dom_cx, dom_cy, near_gnd_balls, cand_centers = domain_geom[dom]
        if True:
            c_ref = cap.designator
            c_body_local = body_map.get(c_ref) or body_map.get(cap.footprint_name)
            cap_w = cap.bbox[2] - cap.bbox[0]
            cap_h = cap.bbox[3] - cap.bbox[1]
            # Standard IPC/JLC SMT courtyard: 6.0 mil (0.15 mm) for 0201/0402 HF caps, 10.0 mil for larger bulk packages
            cap_asm_clear = 6.0 if max(cap_w, cap_h) <= 65.0 else assembly_clear

            best_slot: tuple[float, float, float, float, tuple[float, float, float, float], set[tuple[int, int]], dict[str, Any]] | None = None
            sample_rejections: list[dict[str, Any]] = []

            for _d_dom, cx_c, cy_c in cand_centers:
                # Early prune once we already have a tight belly solution much closer than remaining centers
                if best_slot is not None and _d_dom > best_slot[0] + 2.5 * p_mil:
                    break
                for ang_c in (0.0, 90.0, 180.0, 270.0):
                    bb_c, pad_rects = _cap_transformed_geometry(
                        cap, cx_c, cy_c, ang_c, opp_lid, body_local_mil=c_body_local
                    )
                    # 1. Board boundary check
                    if (
                        bb_c[0] < bx_bd0 + edge_guard
                        or bb_c[2] > bx_bd1 - edge_guard
                        or bb_c[1] < by_bd0 + edge_guard
                        or bb_c[3] > by_bd1 - edge_guard
                    ):
                        if len(sample_rejections) < 3:
                            sample_rejections.append(
                                {
                                    "cap_ref": c_ref,
                                    "power_domain": dom,
                                    "xy_mil": [cx_c, cy_c],
                                    "angle": ang_c,
                                    "blocker_type": "board_edge",
                                    "reason": "Component exceeds board edge guard.",
                                }
                            )
                        continue
                    # 2. Hole / cutout clearance check
                    hole_hit = next(
                        (
                            h
                            for h in hole_boxes
                            if min(bb_c[2], h[2] + 12.0) > max(bb_c[0], h[0] - 12.0)
                            and min(bb_c[3], h[3] + 12.0) > max(bb_c[1], h[1] - 12.0)
                        ),
                        None,
                    )
                    if hole_hit is not None:
                        if len(sample_rejections) < 3:
                            sample_rejections.append(
                                {
                                    "cap_ref": c_ref,
                                    "power_domain": dom,
                                    "xy_mil": [cx_c, cy_c],
                                    "angle": ang_c,
                                    "blocker_type": "hole_clearance",
                                    "blocker_bbox_mil": list(hole_hit),
                                    "reason": "Component encroaches cutout or mounting hole clearance.",
                                }
                            )
                        continue
                    # 3. Assembly / entity body overlap with other opposite-side components (O(1) spatial query)
                    asm_hit = _query_opp_asm_hit(bb_c, cap_asm_clear)
                    if asm_hit is not None:
                        if len(sample_rejections) < 3:
                            sample_rejections.append(
                                {
                                    "cap_ref": c_ref,
                                    "power_domain": dom,
                                    "xy_mil": [cx_c, cy_c],
                                    "angle": ang_c,
                                    "blocker_type": "assembly_body_collision",
                                    "blocker_ref": asm_hit,
                                    "reason": f"Opposite-side body collides with {asm_hit} (assembly clearance {assembly_clear} mil).",
                                }
                            )
                        continue
                    # 4. External fixed committed vias + partner BGA via sites strict P4 check (O(1) spatial query)
                    near_gvs = _nearby_guard_vias(cx_c, cy_c) if cap_guard_vias else []
                    if near_gvs:
                        ext_ok, _ext_dam, ext_blk = _cap_p4_min_dam_against_vias(
                            pad_rects,
                            near_gvs,
                            min_smd_via_dam_mil=min_smd_via_dam_mil,
                            foreign_via_clearance_mil=max(clearance_mil, 4.0),
                        )
                        if not ext_ok:
                            if len(sample_rejections) < 3:
                                sample_rejections.append(
                                    {
                                        "cap_ref": c_ref,
                                        "power_domain": dom,
                                        "xy_mil": [cx_c, cy_c],
                                        "angle": ang_c,
                                        **(ext_blk or {"blocker_type": "committed_via"}),
                                        "reason": "Fixed committed via infringes ordinary SMD pad P4 solder-mask dam.",
                                    }
                                )
                            continue

                    # 5. Inspect BGA ball via grid under & around this capacitor (strict P4 + body keepout, O(1) spatial query)
                    pad_hull = (
                        min(pr[2] for pr in pad_rects),
                        min(pr[3] for pr in pad_rects),
                        max(pr[4] for pr in pad_rects),
                        max(pr[5] for pr in pad_rects),
                    )
                    conflicting_balls: list[BgaBall] = []
                    h_pad_m = via_r + min_smd_via_dam_mil + 4.0
                    bix0, bix1 = int(math.floor((pad_hull[0] - h_pad_m) / _BKT)), int(math.floor((pad_hull[2] + h_pad_m) / _BKT))
                    biy0, biy1 = int(math.floor((pad_hull[1] - h_pad_m) / _BKT)), int(math.floor((pad_hull[3] + h_pad_m) / _BKT))
                    for bix in range(bix0, bix1 + 1):
                        for biy in range(biy0, biy1 + 1):
                            for b in bga_ball_buckets.get((bix, biy), ()):
                                if (
                                    b.pad.x < pad_hull[0] - h_pad_m
                                    or b.pad.x > pad_hull[2] + h_pad_m
                                    or b.pad.y < pad_hull[1] - h_pad_m
                                    or b.pad.y > pad_hull[3] + h_pad_m
                                ):
                                    continue
                                if b.net_role == "nc":
                                    continue  # Unselected NC ball has NO via -> free pocket space!
                                hits_pad_or_body = False
                                for _pnum, pnet, x1, y1, x2, y2, _px, _py in pad_rects:
                                    d_pad = _pt_rect_dist(b.pad.x, b.pad.y, x1, y1, x2, y2) - via_r
                                    req_d = min_smd_via_dam_mil if (pnet and b.pad.net == pnet) else max(clearance_mil, min_smd_via_dam_mil)
                                    if d_pad < req_d - 1e-4:
                                        hits_pad_or_body = True
                                        break
                                if not hits_pad_or_body:
                                    if _pt_rect_dist(b.pad.x, b.pad.y, pad_hull[0], pad_hull[1], pad_hull[2], pad_hull[3]) < via_r + 1.0:
                                        hits_pad_or_body = True
                                if hits_pad_or_body:
                                    conflicting_balls.append(b)

                    # Classify every conflicting ball: NEVER release signal balls or violate L1 bridging / via quota!
                    hard_blk: dict[str, Any] | None = None
                    new_rel_by_net: dict[str, set[tuple[int, int]]] = collections.defaultdict(set)
                    for cb in conflicting_balls:
                        rc_cb = (cb.row_idx, cb.col_idx)
                        if rc_cb in released_rcs_global:
                            continue
                        if cb.net_role == "sig":
                            hard_blk = {
                                "blocker_type": "signal_ball",
                                "ball_num": cb.pad.num,
                                "net": cb.pad.net,
                                "xy_mil": [round(cb.pad.x, 2), round(cb.pad.y, 2)],
                                "reason": f"Signal ball {primary_bga.designator}.{cb.pad.num} ({cb.pad.net}) via is protected for signal escape.",
                            }
                            break
                        if not allow_pocket_release:
                            hard_blk = {
                                "blocker_type": "pad_p4_tombstone" if cb.pad.net in {pr[1] for pr in pad_rects} else "committed_via",
                                "ball_num": cb.pad.num,
                                "net": cb.pad.net,
                                "xy_mil": [round(cb.pad.x, 2), round(cb.pad.y, 2)],
                                "reason": f"Pocket release disabled; ball {primary_bga.designator}.{cb.pad.num} ({cb.pad.net}) via violates P4 dam.",
                            }
                            break
                        new_rel_by_net[cb.pad.net].add(rc_cb)

                    if hard_blk is not None:
                        if len(sample_rejections) < 3:
                            sample_rejections.append(
                                {
                                    "cap_ref": c_ref,
                                    "power_domain": dom,
                                    "xy_mil": [cx_c, cy_c],
                                    "angle": ang_c,
                                    **hard_blk,
                                }
                            )
                        continue

                    # Verify every affected power/GND net keeps L1 BFS bridge connectivity + via density quota!
                    quota_ok = True
                    for rnet, add_rcs in new_rel_by_net.items():
                        all_rcs_n = net_rcs.get(rnet, set())
                        tot_n = len(all_rcs_n)
                        comb_rel = released_rcs_by_net.get(rnet, set()) | add_rcs
                        min_keep = 1 if tot_n <= 2 else max(2, math.ceil(0.40 * tot_n))
                        if not _can_l1_bridge_released_set(comb_rel, all_rcs_n, min_committed_count=min_keep):
                            quota_ok = False
                            if len(sample_rejections) < 3:
                                sample_rejections.append(
                                    {
                                        "cap_ref": c_ref,
                                        "power_domain": dom,
                                        "xy_mil": [cx_c, cy_c],
                                        "angle": ang_c,
                                        "blocker_type": "power_via_quota_or_l1_bridge",
                                        "net": rnet,
                                        "reason": f"Releasing {len(add_rcs)} via(s) on {rnet} would disconnect L1 bridge or breach minimum committed via quota ({min_keep}/{tot_n}).",
                                    }
                                )
                            break
                    if not quota_ok:
                        continue

                    # Verify a committed domain power via AND a committed GND return via sit cleanly nearby!
                    cand_rel_all = released_rcs_global | {rc for s in new_rel_by_net.values() for rc in s}
                    pwr_pad = next((pr for pr in pad_rects if pr[1] == dom), pad_rects[0])
                    gnd_pad = next((pr for pr in pad_rects if pr[1] != dom), pad_rects[-1])
                    rem_dom_balls = [lb for lb in load_balls if (lb.row_idx, lb.col_idx) not in cand_rel_all]
                    rem_gnd_balls = [gb for gb in near_gnd_balls if (gb.row_idx, gb.col_idx) not in cand_rel_all]
                    if not rem_dom_balls or not rem_gnd_balls:
                        continue
                    best_pv = min(rem_dom_balls, key=lambda b: math.hypot(b.pad.x - pwr_pad[6], b.pad.y - pwr_pad[7]))
                    best_gv = min(rem_gnd_balls, key=lambda b: math.hypot(b.pad.x - gnd_pad[6], b.pad.y - gnd_pad[7]))
                    d_pv = math.hypot(best_pv.pad.x - pwr_pad[6], best_pv.pad.y - pwr_pad[7])
                    d_gv = math.hypot(best_gv.pad.x - gnd_pad[6], best_gv.pad.y - gnd_pad[7])
                    if d_pv > 4.2 * p_mil or d_gv > 4.2 * p_mil:
                        continue

                    new_rel_flat = {rc for s in new_rel_by_net.values() for rc in s}
                    nearest_lb = min(load_balls, key=lambda b: math.hypot(b.pad.x - pwr_pad[6], b.pad.y - pwr_pad[7]))
                    d_lb = math.hypot(nearest_lb.pad.x - pwr_pad[6], nearest_lb.pad.y - pwr_pad[7])
                    score_slot = d_pv + d_gv + 0.5 * d_lb + 3.5 * len(new_rel_flat)
                    if best_slot is None or score_slot < best_slot[0]:
                        best_slot = (
                            score_slot,
                            cx_c,
                            cy_c,
                            ang_c,
                            bb_c,
                            new_rel_flat,
                            {
                                "placement_zone": "bga_belly",
                                "served_ball_nums": sorted(
                                    [
                                        b.pad.num
                                        for b in sorted(
                                            load_balls,
                                            key=lambda lb: math.hypot(lb.pad.x - pwr_pad[6], lb.pad.y - pwr_pad[7]),
                                        )[:4]
                                    ]
                                ),
                                "nearest_ball_num": nearest_lb.pad.num,
                                "nearest_ball_planar_dist_mil": round(d_lb, 2),
                                "nearest_ball_planar_dist_mm": round(d_lb * _MM_PER_MIL, 3),
                                "pwr_via_ball_num": best_pv.pad.num,
                                "pwr_via_xy_mil": [round(best_pv.pad.x, 2), round(best_pv.pad.y, 2)],
                                "pwr_path_mil": round(d_pv, 2),
                                "pwr_path_mm": round(d_pv * _MM_PER_MIL, 3),
                                "gnd_return_via_ball_num": best_gv.pad.num,
                                "gnd_return_via_xy_mil": [round(best_gv.pad.x, 2), round(best_gv.pad.y, 2)],
                                "return_path_mil": round(d_gv, 2),
                                "return_path_mm": round(d_gv * _MM_PER_MIL, 3),
                                "estimated_loop_mm": round(
                                    (d_pv + d_gv + math.hypot(pwr_pad[6] - gnd_pad[6], pwr_pad[7] - gnd_pad[7]))
                                    * _MM_PER_MIL,
                                    3,
                                ),
                                "released_ball_nums": sorted(balls_by_rc[rc].pad.num for rc in new_rel_flat),
                            },
                        )

            if best_slot is not None:
                _sc, cx_ok, cy_ok, ang_ok, bb_ok, rel_ok, meta_ok = best_slot
                updated_cap_placements[c_ref] = (cx_ok, cy_ok, ang_ok, opp_lid)
                placed_opp_boxes.append((c_ref, bb_ok))
                _index_opp_box(c_ref, bb_ok)
                for rc in rel_ok:
                    released_rcs_global.add(rc)
                    released_rcs_by_net[balls_by_rc[rc].pad.net].add(rc)
                cap_assignment_meta[c_ref] = {
                    "cap_ref": c_ref,
                    "footprint": cap.footprint_name,
                    "value": cap.value,
                    "power_domain": dom,
                    "layer_id": opp_lid,
                    "xy_mil": [cx_ok, cy_ok],
                    "angle": ang_ok,
                    **meta_ok,
                }
            else:
                # Belly could not legally accommodate this package (e.g., bulky C0603/C0805 or saturated pockets):
                # record exact rejection blockers + place cleanly in legal BGA perimeter apron if space allows!
                primary_rej = (
                    sample_rejections[0]
                    if sample_rejections
                    else {
                        "cap_ref": c_ref,
                        "power_domain": dom,
                        "blocker_type": "package_too_large_for_belly_pocket",
                        "reason": f"{c_ref} ({cap.footprint_name}, {cap_w:.1f}x{cap_h:.1f} mil) cannot fit in belly without violating signal balls, P4 dam, or via quota.",
                    }
                )
                primary_rej.setdefault(
                    "suggested_action",
                    "swap_package" if max(cap_w, cap_h) > 85.0 else "move_part",
                )
                rejected_candidates.append(primary_rej)

                # Perimeter apron fallback outside BGA bbox on opp_lid
                apron_placed = False
                short_s = min(cap_w, cap_h)
                long_s = max(cap_w, cap_h)
                apron_step = max(30.0, round((short_s + cap_asm_clear) / 5.0) * 5.0)
                apron_cands: list[tuple[float, float, float, float]] = []
                for ring_a in range(3):
                    off_a = 18.0 + 0.5 * long_s + ring_a * (long_s + cap_asm_clear + 6.0)
                    for ka in range(-8, 9):
                        for cx_a, cy_a, ang_a in (
                            (round(dom_cx + ka * apron_step, 2), round(by1_b + off_a, 2), 90.0),
                            (round(dom_cx + ka * apron_step, 2), round(by0_b - off_a, 2), 90.0),
                            (round(bx1_b + off_a, 2), round(dom_cy + ka * apron_step, 2), 0.0),
                            (round(bx0_b - off_a, 2), round(dom_cy + ka * apron_step, 2), 0.0),
                        ):
                            apron_cands.append((math.hypot(cx_a - dom_cx, cy_a - dom_cy), cx_a, cy_a, ang_a))
                apron_cands.sort(key=lambda t: t[0])
                for _da, cx_a, cy_a, ang_a in apron_cands:
                    bb_a, pad_rects_a = _cap_transformed_geometry(
                        cap, cx_a, cy_a, ang_a, opp_lid, body_local_mil=c_body_local
                    )
                    if (
                        bb_a[0] < bx_bd0 + edge_guard
                        or bb_a[2] > bx_bd1 - edge_guard
                        or bb_a[1] < by_bd0 + edge_guard
                        or bb_a[3] > by_bd1 - edge_guard
                    ):
                        continue
                    if any(
                        min(bb_a[2], h[2] + 12.0) > max(bb_a[0], h[0] - 12.0)
                        and min(bb_a[3], h[3] + 12.0) > max(bb_a[1], h[1] - 12.0)
                        for h in hole_boxes
                    ):
                        continue
                    if _query_opp_asm_hit(bb_a, cap_asm_clear) is not None:
                        continue
                    near_gvs_a = _nearby_guard_vias(cx_a, cy_a) if cap_guard_vias else []
                    # Also guard perimeter apron caps against primary_bga's own non-released outer-ring VIPPO vias!
                    pad_hull_a = (
                        min(pr[2] for pr in pad_rects_a),
                        min(pr[3] for pr in pad_rects_a),
                        max(pr[4] for pr in pad_rects_a),
                        max(pr[5] for pr in pad_rects_a),
                    )
                    h_pad_a = via_r + min_smd_via_dam_mil + 4.0
                    apron_hits_own = False
                    for bix_a in range(int(math.floor((pad_hull_a[0] - h_pad_a) / _BKT)), int(math.floor((pad_hull_a[2] + h_pad_a) / _BKT)) + 1):
                        for biy_a in range(int(math.floor((pad_hull_a[1] - h_pad_a) / _BKT)), int(math.floor((pad_hull_a[3] + h_pad_a) / _BKT)) + 1):
                            for b_own in bga_ball_buckets.get((bix_a, biy_a), ()):
                                if b_own.net_role == "nc" or (b_own.row_idx, b_own.col_idx) in released_rcs_global:
                                    continue
                                if _pt_rect_dist(b_own.pad.x, b_own.pad.y, pad_hull_a[0], pad_hull_a[1], pad_hull_a[2], pad_hull_a[3]) - via_r < min_smd_via_dam_mil:
                                    apron_hits_own = True
                                    break
                            if apron_hits_own:
                                break
                        if apron_hits_own:
                            break
                    if apron_hits_own:
                        continue
                    if near_gvs_a:
                        ok_a, _, _ = _cap_p4_min_dam_against_vias(
                            pad_rects_a, near_gvs_a, min_smd_via_dam_mil=min_smd_via_dam_mil
                        )
                        if not ok_a:
                            continue
                    pwr_pad_a = next((pr for pr in pad_rects_a if pr[1] == dom), pad_rects_a[0])
                    gnd_pad_a = next((pr for pr in pad_rects_a if pr[1] != dom), pad_rects_a[-1])
                    rem_dom = [lb for lb in load_balls if (lb.row_idx, lb.col_idx) not in released_rcs_global] or load_balls
                    rem_gnd = [gb for gb in gnd_balls_all if (gb.row_idx, gb.col_idx) not in released_rcs_global] or gnd_balls_all
                    best_pv = min(rem_dom, key=lambda b: math.hypot(b.pad.x - pwr_pad_a[6], b.pad.y - pwr_pad_a[7]))
                    best_gv = min(rem_gnd, key=lambda b: math.hypot(b.pad.x - gnd_pad_a[6], b.pad.y - gnd_pad_a[7]))
                    d_pv = math.hypot(best_pv.pad.x - pwr_pad_a[6], best_pv.pad.y - pwr_pad_a[7])
                    d_gv = math.hypot(best_gv.pad.x - gnd_pad_a[6], best_gv.pad.y - gnd_pad_a[7])
                    updated_cap_placements[c_ref] = (cx_a, cy_a, ang_a, opp_lid)
                    placed_opp_boxes.append((c_ref, bb_a))
                    _index_opp_box(c_ref, bb_a)
                    cap_assignment_meta[c_ref] = {
                        "cap_ref": c_ref,
                        "footprint": cap.footprint_name,
                        "value": cap.value,
                        "power_domain": dom,
                        "layer_id": opp_lid,
                        "xy_mil": [cx_a, cy_a],
                        "angle": ang_a,
                        "placement_zone": "bga_perimeter",
                        "served_ball_nums": [best_pv.pad.num],
                        "nearest_ball_num": best_pv.pad.num,
                        "nearest_ball_planar_dist_mil": round(d_pv, 2),
                        "nearest_ball_planar_dist_mm": round(d_pv * _MM_PER_MIL, 3),
                        "pwr_via_ball_num": best_pv.pad.num,
                        "pwr_via_xy_mil": [round(best_pv.pad.x, 2), round(best_pv.pad.y, 2)],
                        "pwr_path_mil": round(d_pv, 2),
                        "pwr_path_mm": round(d_pv * _MM_PER_MIL, 3),
                        "gnd_return_via_ball_num": best_gv.pad.num,
                        "gnd_return_via_xy_mil": [round(best_gv.pad.x, 2), round(best_gv.pad.y, 2)],
                        "return_path_mil": round(d_gv, 2),
                        "return_path_mm": round(d_gv * _MM_PER_MIL, 3),
                        "estimated_loop_mm": round(
                            (d_pv + d_gv + math.hypot(pwr_pad_a[6] - gnd_pad_a[6], pwr_pad_a[7] - gnd_pad_a[7]))
                            * _MM_PER_MIL,
                            3,
                        ),
                        "released_ball_nums": [],
                    }
                    apron_placed = True
                    break
                if not apron_placed:
                    # Keep original placement for reporting
                    cap_assignment_meta[c_ref] = {
                        "cap_ref": c_ref,
                        "footprint": cap.footprint_name,
                        "value": cap.value,
                        "power_domain": dom,
                        "layer_id": cap.layer_id,
                        "xy_mil": [round(cap.x, 2), round(cap.y, 2)],
                        "angle": cap.angle,
                        "placement_zone": "original",
                        "served_ball_nums": [],
                        "nearest_ball_planar_dist_mm": (
                            baseline_domain_dists[dom][0] if baseline_domain_dists.get(dom) else 0.0
                        ),
                        "estimated_loop_mm": (
                            baseline_domain_dists[dom][0] * 2.0 if baseline_domain_dists.get(dom) else 0.0
                        ),
                        "released_ball_nums": [],
                    }

    # Build shallow-cloned trial PCB with updated backside cap placements applied (never mutates caller's pcb!)
    trial_pcb = copy.copy(pcb)
    trial_comps = dict(pcb.components)
    for c_ref, (nx, ny, nang, nlid) in updated_cap_placements.items():
        orig_c = pcb.components[c_ref]
        new_c = copy.copy(orig_c)
        bb_new, prects = _cap_transformed_geometry(
            orig_c,
            nx,
            ny,
            nang,
            nlid,
            body_local_mil=body_map.get(c_ref) or body_map.get(orig_c.footprint_name),
        )
        new_pads: list[PcbPad] = []
        for orig_p, (_pn, _pnet, x1, y1, x2, y2, px, py) in zip(orig_c.pads, prects, strict=False):
            np = copy.copy(orig_p)
            np.x = px
            np.y = py
            np.width = x2 - x1
            np.height = y2 - y1
            np.layer_id = nlid
            new_pads.append(np)
        new_c.x = nx
        new_c.y = ny
        new_c.angle = nang
        new_c.layer_id = nlid
        new_c.bbox = bb_new
        new_c.pads = new_pads
        trial_comps[c_ref] = new_c
    trial_pcb.components = trial_comps

    # Synthesize joint BGA fanout using exact `release_via_balls` so L1 bridges & via_occupancy are 100% consistent!
    release_ball_nums = {primary_bga.designator: {balls_by_rc[rc].pad.num for rc in released_rcs_global}}
    fan_res = synthesize_bga_fanout(
        trial_pcb,
        bga_vippo=bga_vippo,
        trace_width_mil=trace_width_mil,
        clearance_mil=clearance_mil,
        via_od_mil=via_od_mil,
        via_drill_mil=via_drill_mil,
        routing_layers=routing_layers,
        plane_layers=plane_layers,
        exclude_nets=exclude_nets,
        diff_pair_mates=dict(diff_pair_mates) if diff_pair_mates else None,
        obstacle_vias=[
            ViaSpec(v.net, v.x, v.y, max(v.via_d, v.hole_d), v.hole_d) for v in fixed_ext_vias
        ],
        min_hole_gap_mil=min_hole_gap_mil,
        release_via_balls=release_ball_nums,
        candidate_id=candidate_id,
        target_bga_refs=eff_bga_refs,
        interface_groups=interface_groups,
    )

    portal_res = plan_bga_bus_escape_portals(
        trial_pcb,
        fanout_tracks=fan_res["tracks"],
        fanout_vias=fan_res["vias"],
        obstacle_vias=[
            ViaSpec(v.net, v.x, v.y, max(v.via_d, v.hole_d), v.hole_d) for v in fixed_ext_vias
        ],
        layer_assignments=fan_res["layer_assignments"],
        bga_vippo=bga_vippo,
        trace_width_mil=trace_width_mil,
        clearance_mil=clearance_mil,
        routing_layers=routing_layers,
        plane_layers=plane_layers,
        exclude_nets=exclude_nets,
        diff_pair_mates=diff_pair_mates,
        preferred_exit_edges=preferred_exit_edges,
        preferred_bus_layers=preferred_bus_layers,
        target_bga_refs=eff_bga_refs,
        interface_groups=interface_groups,
    )

    # Independent geometric P4 verification on EVERY assigned decoupling cap against ACTUAL committed vias!
    actual_committed_vias = fan_res["via_occupancy"]["committed_vias"]
    p4_all_clean = True
    for c_ref, meta in cap_assignment_meta.items():
        c_obj = trial_pcb.components[c_ref]
        pad_rects_chk = [
            (p.num, p.net or "", p.x - 0.5 * p.width, p.y - 0.5 * p.height, p.x + 0.5 * p.width, p.y + 0.5 * p.height, p.x, p.y)
            for p in c_obj.pads
        ]
        p4_ok, min_dam, blk = _cap_p4_min_dam_against_vias(
            pad_rects_chk,
            actual_committed_vias,
            min_smd_via_dam_mil=min_smd_via_dam_mil,
            foreign_via_clearance_mil=max(clearance_mil, 4.0),
        )
        meta["p4_min_dam_mil"] = min_dam
        meta["p4_ok"] = p4_ok
        if not p4_ok:
            p4_all_clean = False
            meta["p4_violation"] = blk

    # Assemble structured per-domain `decoupling_report` (D006)
    domains_report: dict[str, dict[str, Any]] = {}
    worst_domain_entry: dict[str, Any] | None = None
    for dom in domain_list:
        load_balls = [balls_by_rc[rc] for rc in sorted(net_rcs[dom])]
        assigned_d = [
            cap_assignment_meta[c.designator]
            for c in domain_caps.get(dom, ())
            if c.designator in cap_assignment_meta
        ]
        belly_d = [a for a in assigned_d if a["placement_zone"] == "bga_belly"]
        perim_d = [a for a in assigned_d if a["placement_zone"] == "bga_perimeter"]
        after_dists = [float(a["nearest_ball_planar_dist_mm"]) for a in assigned_d]
        after_loops = [float(a["estimated_loop_mm"]) for a in assigned_d]
        b_dists = baseline_domain_dists.get(dom, [])
        dom_min_d = round(min(after_dists), 3) if after_dists else None
        dom_worst_d = round(max(after_dists), 3) if after_dists else None
        dom_worst_loop = round(max(after_loops), 3) if after_loops else None
        dom_min_loop = round(min(after_loops), 3) if after_loops else None
        dom_committed_vias = sum(
            1
            for v in actual_committed_vias
            if v.get("bga_ref") == primary_bga.designator and v.get("net") == dom
        )
        dom_released_vias = len(released_rcs_by_net.get(dom, ()))
        dom_rej = [r for r in rejected_candidates if r.get("power_domain") == dom]
        dom_rec = {
            "power_domain": dom,
            "load_ball_count": len(load_balls),
            "load_balls": [
                {
                    "ball_num": lb.pad.num,
                    "x": round(lb.pad.x, 2),
                    "y": round(lb.pad.y, 2),
                    "row": lb.row_idx,
                    "col": lb.col_idx,
                    "ring_depth": lb.ring_depth,
                }
                for lb in load_balls
            ],
            "committed_power_vias": dom_committed_vias,
            "released_power_vias": dom_released_vias,
            "assigned_caps": assigned_d,
            "belly_cap_count": len(belly_d),
            "perimeter_cap_count": len(perim_d),
            "baseline_min_planar_dist_mm": min(b_dists) if b_dists else None,
            "baseline_worst_planar_dist_mm": max(b_dists) if b_dists else None,
            "after_min_planar_dist_mm": dom_min_d,
            "after_worst_planar_dist_mm": dom_worst_d,
            "after_min_loop_mm": dom_min_loop,
            "after_worst_loop_mm": dom_worst_loop,
            "rejected_candidates": dom_rej,
        }
        domains_report[dom] = dom_rec
        if dom_worst_loop is not None:
            if worst_domain_entry is None or dom_worst_loop > float(worst_domain_entry["worst_loop_mm"]):
                worst_domain_entry = {
                    "power_domain": dom,
                    "min_planar_dist_mm": dom_min_d,
                    "worst_planar_dist_mm": dom_worst_d,
                    "min_loop_mm": dom_min_loop,
                    "worst_loop_mm": dom_worst_loop,
                }

    # Combine bus congestion feedback + decoupling package-rejection feedback
    congestion_feedback: list[dict[str, Any]] = list(portal_res.get("congestion_feedback") or ())
    for rej in rejected_candidates:
        if rej.get("suggested_action") == "swap_package":
            congestion_feedback.append(
                {
                    "interface": str(rej.get("power_domain") or "PDN"),
                    "bga_ref": primary_bga.designator,
                    "partner_ref": str(rej.get("cap_ref") or ""),
                    "region_bbox_mil": [round(v, 2) for v in primary_bga.bbox],
                    "layer_id": opp_lid,
                    "exit_edge": "",
                    "required_channels": 1,
                    "available_channels": 0,
                    "channel_margin": -1,
                    "blockers": [rej],
                    "severity": "MEDIUM",
                    "suggested_upstream_action": "swap_package",
                    "action_detail": {
                        "target_ref": str(rej.get("cap_ref") or ""),
                        "power_domain": str(rej.get("power_domain") or ""),
                        "reason": str(rej.get("reason") or ""),
                    },
                }
            )

    decoupling_report = {
        "bga_ref": primary_bga.designator,
        "domains": domains_report,
        "worst_domain": worst_domain_entry,
        "rejected_candidates": rejected_candidates,
        "p4_all_caps_clean": p4_all_clean,
        "total_belly_caps": sum(d["belly_cap_count"] for d in domains_report.values()),
        "total_perimeter_caps": sum(d["perimeter_cap_count"] for d in domains_report.values()),
        "total_released_pocket_vias": len(released_rcs_global),
    }

    return {
        "ok": bool(fan_res["ok"] and portal_res["ok"] and p4_all_clean),
        "bga_ref": primary_bga.designator,
        "via_occupancy": fan_res["via_occupancy"],
        "decoupling_report": decoupling_report,
        "congestion_feedback": congestion_feedback,
        "portals": portal_res["portals"],
        "portals_by_net": portal_res["portals_by_net"],
        "portals_list_by_net": portal_res["portals_list_by_net"],
        "portal_metadata_by_net": portal_res["portal_metadata_by_net"],
        "portal_metadata_list_by_net": portal_res["portal_metadata_list_by_net"],
        "tracks": [*fan_res["tracks"], *portal_res["tracks"]],
        "vias": fan_res["vias"],
        "layer_assignments": fan_res["layer_assignments"],
        "vippo_pad_keys": fan_res["vippo_pad_keys"],
        "placements": updated_cap_placements,
        "bus_groups": portal_res["bus_groups"],
        "warnings": list(fan_res["warnings"]),
        "stats": {
            **fan_res["stats"],
            "bus_portals": portal_res["stats"],
            "total_belly_caps": decoupling_report["total_belly_caps"],
            "total_released_pocket_vias": len(released_rcs_global),
            "p4_all_caps_clean": p4_all_clean,
        },
    }


def plan_fine_pitch_perimeter_fanout(
    pcb: ParsedPcb,
    *,
    existing_tracks: Sequence[TrackSpec] = (),
    existing_vias: Sequence[ViaSpec] = (),
    target_nets: set[str] | None = None,
    via_od_mil: float = 14.0,
    via_drill_mil: float = 8.0,
    trace_width_mil: float = 3.5,
    clearance_mil: float = 3.58,
    min_hole_gap_mil: float = 9.0,
    min_smd_via_dam_mil: float = 5.5,
    max_pitch_mil: float = 25.0,
    min_smd_pads: int = 14,
    stagger_step_mil: float = 24.0,
) -> dict[str, Any]:
    """Sawtooth-staggered outer-layer breakout fanout for fine-pitch perimeter SMD ICs & connectors (`v6.6`).

    For non-BGA fine-pitch perimeter packages (`<= 22 mil` / `0.35–0.50 mm` pitch, `>= 16` SMD pads — e.g.
    WQFN-48/68, M.2 connectors, FPC camera/DSI connectors, Type-C receptacles), adjacent pin pitch (`13.78–19.68 mil`)
    is narrower than `via_od + clearance + trace_width` (`21.1 mil`), so naive non-staggered breakout vias seal
    neighboring pins.

    Because `pitch >= 13.78 mil > via_od/2 + trace_width/2 + clearance` (`12.33 mil`), a straight 3-tier sawtooth
    stagger centered on each pin's own outward normal legally clears every adjacent pin's straight trace and via
    simultaneously, giving all inner stripline layers clean, P4/DRC-verified breakout vias before bus routing!
    """
    from .pcb_placer import OrdinarySmdViaGuard

    bga_refs = {arr.designator for arr in detect_bga_arrays(pcb)}
    bx0, by0, bx1, by1 = pcb.board_bbox
    vr = via_od_mil * 0.5
    hr = via_drill_mil * 0.5
    hw = trace_width_mil * 0.5
    inset = max(22.0, vr + 12.0)

    p4_guard = OrdinarySmdViaGuard(pcb)
    holes = list(pcb.cutouts) + list(pcb.footprint_holes)
    all_pads = [p for c in pcb.components.values() for p in c.pads]

    # Spatial buckets (`64 mil`) for fast exact clearance verification
    bkt_sz = 64.0
    inv_bkt = 1.0 / bkt_sz

    def _br(lo: float, hi: float) -> range:
        return range(int(math.floor(lo * inv_bkt)), int(math.floor(hi * inv_bkt)) + 1)

    pad_bkt: dict[tuple[int, int], list[PcbPad]] = {}
    for p in all_pads:
        m = max(p.width, p.height) * 0.5 + 24.0
        for ix in _br(p.x - m, p.x + m):
            for iy in _br(p.y - m, p.y + m):
                pad_bkt.setdefault((ix, iy), []).append(p)

    trk_bkt: dict[tuple[int, int, int], list[TrackSpec]] = {}
    via_bkt: dict[tuple[int, int], list[ViaSpec]] = {}

    def _add_trk(t: TrackSpec) -> None:
        m = t.width * 0.5 + 20.0
        for ix in _br(min(t.x1, t.x2) - m, max(t.x1, t.x2) + m):
            for iy in _br(min(t.y1, t.y2) - m, max(t.y1, t.y2) + m):
                trk_bkt.setdefault((t.layer_id, ix, iy), []).append(t)

    def _add_via(v: ViaSpec) -> None:
        m = max(v.via_d, v.hole_d) * 0.5 + 24.0
        for ix in _br(v.x - m, v.x + m):
            for iy in _br(v.y - m, v.y + m):
                via_bkt.setdefault((ix, iy), []).append(v)

    for t0 in existing_tracks:
        _add_trk(t0)
    for v0 in existing_vias:
        _add_via(v0)
    for fv in pcb.footprint_vias:
        _add_via(ViaSpec(fv.net, fv.x, fv.y, max(fv.via_d, fv.hole_d), fv.hole_d, True))

    all_signal_lids = sorted({lid for lid in pcb.layers if lid in (1, 2) or 15 <= lid <= 46})
    prohibit_track_rects: list[tuple[int, float, float, float, float]] = []
    for reg in pcb.regions:
        if any(pt.upper() in {"TRACK", "ALL", "VIA"} for pt in reg.prohibit_types):
            prohibit_track_rects.append((reg.layer_id, *reg.bbox))

    def _pt_rect_d(px: float, py: float, x0: float, y0: float, x1: float, y1: float) -> float:
        dx = max(0.0, x0 - px, px - x1)
        dy = max(0.0, y0 - py, py - y1)
        return math.hypot(dx, dy)

    def _seg_pt_d(ax: float, ay: float, bx: float, by: float, px: float, py: float) -> float:
        dx, dy = bx - ax, by - ay
        l2 = dx * dx + dy * dy
        if l2 < 1e-9:
            return math.hypot(px - ax, py - ay)
        u = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
        return math.hypot(px - (ax + u * dx), py - (ay + u * dy))

    def _seg_rect_d(ax: float, ay: float, bx: float, by: float, rx0: float, ry0: float, rx1: float, ry1: float) -> float:
        # Axis-aligned stub fast exact distance to axis-aligned rect
        sx0, sx1 = (ax, bx) if ax <= bx else (bx, ax)
        sy0, sy1 = (ay, by) if ay <= by else (by, ay)
        if abs(ay - by) < 1e-4 or abs(ax - bx) < 1e-4:
            dx = max(0.0, rx0 - sx1, sx0 - rx1)
            dy = max(0.0, ry0 - sy1, sy0 - ry1)
            return math.hypot(dx, dy)
        return min(
            _pt_rect_d(ax, ay, rx0, ry0, rx1, ry1),
            _pt_rect_d(bx, by, rx0, ry0, rx1, ry1),
            _seg_pt_d(ax, ay, bx, by, rx0, ry0),
            _seg_pt_d(ax, ay, bx, by, rx1, ry0),
            _seg_pt_d(ax, ay, bx, by, rx0, ry1),
            _seg_pt_d(ax, ay, bx, by, rx1, ry1),
        )

    def _seg_seg_d(ax: float, ay: float, bx: float, by: float, cx: float, cy: float, dx: float, dy: float) -> float:
        # Check intersection first via orientation, else endpoint-to-segment min
        def _ccw(p1x: float, p1y: float, p2x: float, p2y: float, p3x: float, p3y: float) -> float:
            return (p2x - p1x) * (p3y - p1y) - (p2y - p1y) * (p3x - p1x)

        o1 = _ccw(ax, ay, bx, by, cx, cy)
        o2 = _ccw(ax, ay, bx, by, dx, dy)
        o3 = _ccw(cx, cy, dx, dy, ax, ay)
        o4 = _ccw(cx, cy, dx, dy, bx, by)
        if (o1 * o2 < 0.0) and (o3 * o4 < 0.0):
            return 0.0
        return min(
            _seg_pt_d(ax, ay, bx, by, cx, cy),
            _seg_pt_d(ax, ay, bx, by, dx, dy),
            _seg_pt_d(cx, cy, dx, dy, ax, ay),
            _seg_pt_d(cx, cy, dx, dy, bx, by),
        )

    def _via_and_stub_legal(
        net: str,
        lid: int,
        px: float,
        py: float,
        vx: float,
        vy: float,
    ) -> bool:
        if vx < bx0 + inset or vx > bx1 - inset or vy < by0 + inset or vy > by1 - inset:
            return False
        for hx0, hy0, hx1, hy1 in holes:
            if _pt_rect_d(vx, vy, hx0, hy0, hx1, hy1) < vr + 12.5:
                return False
            if _seg_rect_d(px, py, vx, vy, hx0, hy0, hx1, hy1) < hw + 12.5:
                return False
        for rlid, rx0, ry0, rx1, ry1 in prohibit_track_rects:
            if _pt_rect_d(vx, vy, rx0, ry0, rx1, ry1) < vr + 6.0:
                return False
            if rlid in (lid, 12) and _seg_rect_d(px, py, vx, vy, rx0, ry0, rx1, ry1) < hw + 5.0:
                return False
        if not p4_guard.via_ok(vx, vy, via_od_mil, net, foreign_via_clearance_mil=clearance_mil):
            return False
        # Check via against all foreign pads, tracks on all layers, and vias
        m_q = max(vr + clearance_mil, hr + 25.0 + min_hole_gap_mil) + 4.0
        for ix in _br(vx - m_q, vx + m_q):
            for iy in _br(vy - m_q, vy + m_q):
                for op in pad_bkt.get((ix, iy), ()):
                    if op.hole_d > 0.1 and math.hypot(vx - op.x, vy - op.y) < hr + op.hole_d * 0.5 + min_hole_gap_mil:
                        return False
                    if op.net != net and _pt_rect_d(
                        vx, vy, op.x - op.width * 0.5, op.y - op.height * 0.5, op.x + op.width * 0.5, op.y + op.height * 0.5
                    ) < vr + clearance_mil:
                        return False
                for ov in via_bkt.get((ix, iy), ()):
                    dv = math.hypot(vx - ov.x, vy - ov.y)
                    if dv < hr + ov.hole_d * 0.5 + min_hole_gap_mil:
                        return False
                    if ov.net != net and dv < vr + ov.via_d * 0.5 + clearance_mil:
                        return False
                for slid in all_signal_lids:
                    for ot in trk_bkt.get((slid, ix, iy), ()):
                        if ot.net != net and _seg_pt_d(ot.x1, ot.y1, ot.x2, ot.y2, vx, vy) < vr + ot.width * 0.5 + clearance_mil:
                            return False
        # Check stub segment on `lid` against all foreign pads, tracks on `lid`, and vias
        m_s = hw + clearance_mil + 8.0
        for ix in _br(min(px, vx) - m_s, max(px, vx) + m_s):
            for iy in _br(min(py, vy) - m_s, max(py, vy) + m_s):
                for op in pad_bkt.get((ix, iy), ()):
                    if op.net == net or (op.layer_id != lid and op.layer_id != 12):
                        continue
                    if _seg_rect_d(
                        px, py, vx, vy, op.x - op.width * 0.5, op.y - op.height * 0.5, op.x + op.width * 0.5, op.y + op.height * 0.5
                    ) < hw + clearance_mil:
                        return False
                for ot in trk_bkt.get((lid, ix, iy), ()):
                    if ot.net != net and _seg_seg_d(px, py, vx, vy, ot.x1, ot.y1, ot.x2, ot.y2) < hw + ot.width * 0.5 + clearance_mil:
                        return False
                for ov in via_bkt.get((ix, iy), ()):
                    if ov.net != net and _seg_pt_d(px, py, vx, vy, ov.x, ov.y) < hw + ov.via_d * 0.5 + clearance_mil:
                        return False
        return True

    out_tracks: list[TrackSpec] = []
    out_vias: list[ViaSpec] = []
    per_comp_stats: dict[str, dict[str, int]] = {}
    gnd_names = {"GND", "AGND", "DGND", "PGND", "GNDA", "GND_ISO", "VSS"}

    for ref, comp in sorted(pcb.components.items()):
        if ref in bga_refs or len(comp.pads) >= 120:
            continue
        smd = [
            p for p in comp.pads
            if p.layer_id in (1, 2) and p.hole_d <= 0.1 and not (p.width >= 55.0 and p.height >= 55.0)
        ]
        if len(smd) < min_smd_pads:
            continue
        # Check minimum pin pitch
        min_p = 999.0
        for i_a, pa in enumerate(smd[:80]):
            for pb in smd[i_a + 1 : 80]:
                if pa.layer_id == pb.layer_id:
                    d_ab = math.hypot(pa.x - pb.x, pa.y - pb.y)
                    if 1.0 < d_ab < min_p:
                        min_p = d_ab
        if min_p > max_pitch_mil:
            continue

        # Cluster perimeter pins into collinear straight rows (vertical rows of horizontal pads, horizontal rows of vertical pads)
        v_rows: dict[tuple[int, int], list[PcbPad]] = {}
        h_rows: dict[tuple[int, int], list[PcbPad]] = {}
        for p in smd:
            if p.width > p.height * 1.25:
                v_rows.setdefault((p.layer_id, int(round(p.x / 6.0))), []).append(p)
            elif p.height > p.width * 1.25:
                h_rows.setdefault((p.layer_id, int(round(p.y / 6.0))), []).append(p)

        comp_cx = 0.5 * (comp.bbox[0] + comp.bbox[2])
        comp_cy = 0.5 * (comp.bbox[1] + comp.bbox[3])
        c_fanned = 0
        c_attempted = 0

        row_tasks: list[tuple[bool, int, list[PcbPad]]] = []
        for (rlid, _kx), rps in sorted(v_rows.items()):
            if len(rps) >= 4:
                row_tasks.append((True, rlid, sorted(rps, key=lambda pp: pp.y)))
        for (rlid, _ky), rps in sorted(h_rows.items()):
            if len(rps) >= 4:
                row_tasks.append((False, rlid, sorted(rps, key=lambda pp: pp.x)))

        for is_vert_row, rlid, rps in row_tasks:
            # Verify tight adjacent pitch in this row
            adj_ds = [
                abs((rps[i + 1].y - rps[i].y) if is_vert_row else (rps[i + 1].x - rps[i].x))
                for i in range(len(rps) - 1)
            ]
            if not adj_ds or min(adj_ds) > max_pitch_mil + 0.5:
                continue
            avg_coord = sum(p.x if is_vert_row else p.y for p in rps) / len(rps)
            if is_vert_row:
                nx = 1.0 if avg_coord >= comp_cx else -1.0
                # If pointing straight off board edge (< 120 mil room), flip inward!
                room_out = (bx1 - avg_coord) if nx > 0 else (avg_coord - bx0)
                if room_out < 120.0:
                    nx = -nx
                ny = 0.0
            else:
                ny = 1.0 if avg_coord >= comp_cy else -1.0
                room_out = (by1 - avg_coord) if ny > 0 else (avg_coord - by0)
                if room_out < 120.0:
                    ny = -ny
                nx = 0.0

            # Avoid fanning straight into an existing dense inner-layer bus corridor (e.g. LPDDR5 CH1 next to CN2)
            # when the opposite normal has >= 120 mil board room and far fewer inner-layer tracks!
            def _count_inner_trks_in_apron(
                dnx_a: float,
                dny_a: float,
                _is_v: bool = is_vert_row,
                _rps: list[PcbPad] = rps,
                _avg: float = avg_coord,
            ) -> int:
                half_p_a = max(p.width if _is_v else p.height for p in _rps) * 0.5
                if _is_v:
                    ax0 = _avg + half_p_a if dnx_a > 0 else _avg - half_p_a - 115.0
                    ax1 = _avg + half_p_a + 115.0 if dnx_a > 0 else _avg - half_p_a
                    ay0, ay1 = min(p.y for p in _rps), max(p.y for p in _rps)
                else:
                    ay0 = _avg + half_p_a if dny_a > 0 else _avg - half_p_a - 115.0
                    ay1 = _avg + half_p_a + 115.0 if dny_a > 0 else _avg - half_p_a
                    ax0, ax1 = min(p.x for p in _rps), max(p.x for p in _rps)
                seen_tid: set[int] = set()
                for slid in all_signal_lids:
                    if slid < 15:
                        continue
                    for ix_a in _br(ax0, ax1):
                        for iy_a in _br(ay0, ay1):
                            for ot_a in trk_bkt.get((slid, ix_a, iy_a), ()):
                                if max(ot_a.x1, ot_a.x2) >= ax0 and min(ot_a.x1, ot_a.x2) <= ax1 and max(ot_a.y1, ot_a.y2) >= ay0 and min(ot_a.y1, ot_a.y2) <= ay1:
                                    seen_tid.add(id(ot_a))
                return len(seen_tid)

            opp_room = ((bx1 - avg_coord) if (-nx) > 0 else (avg_coord - bx0)) if is_vert_row else ((by1 - avg_coord) if (-ny) > 0 else (avg_coord - by0))
            if opp_room >= 120.0:
                c_prim = _count_inner_trks_in_apron(nx, ny)
                c_opp = _count_inner_trks_in_apron(-nx, -ny)
                if c_prim >= 8 and c_opp * 3 < c_prim:
                    nx, ny = -nx, -ny

            n_tiers = 3 if min(adj_ds) <= 17.5 else 2
            for row_idx, p in enumerate(rps):
                if not p.net or p.net.upper() in gnd_names:
                    continue
                if target_nets is not None and p.net not in target_nets:
                    continue
                # Skip if this net already has a breakout via within 75 mil of this pad
                has_near_v = False
                for ix in _br(p.x - 75.0, p.x + 75.0):
                    for iy in _br(p.y - 75.0, p.y + 75.0):
                        for ov in via_bkt.get((ix, iy), ()):
                            if ov.net == p.net and math.hypot(ov.x - p.x, ov.y - p.y) <= 75.0:
                                has_near_v = True
                                break
                        if has_near_v:
                            break
                    if has_near_v:
                        break
                if has_near_v:
                    continue

                c_attempted += 1
                half_out = 0.5 * (p.width if is_vert_row else p.height)
                tier_pref = row_idx % n_tiers
                tier_order = [tier_pref] + [t for t in range(n_tiers) if t != tier_pref]
                base_dists = [half_out + 18.0 + t * stagger_step_mil for t in tier_order]
                extra_dists = [half_out + 18.0 + (n_tiers + k) * stagger_step_mil for k in range(5)]
                placed_p = False
                # Try primary outward normal first; if blocked by a sibling row of a 2-row connector
                # (e.g. USB-C Row B behind Row A) or board fixture, also allow opposite normal!
                for dnx, dny in ((nx, ny), (-nx, -ny)):
                    for dist in (*base_dists, *extra_dists):
                        vx = round(p.x + dnx * dist, 3)
                        vy = round(p.y + dny * dist, 3)
                        if _via_and_stub_legal(p.net, rlid, p.x, p.y, vx, vy):
                            ts = TrackSpec(p.net, rlid, round(p.x, 3), round(p.y, 3), vx, vy, trace_width_mil, True)
                            vs = ViaSpec(p.net, vx, vy, via_od_mil, via_drill_mil, True)
                            out_tracks.append(ts)
                            out_vias.append(vs)
                            _add_trk(ts)
                            _add_via(vs)
                            c_fanned += 1
                            placed_p = True
                            break
                    if placed_p:
                        break
                if not placed_p:
                    continue

        if c_attempted > 0:
            per_comp_stats[ref] = {"fanned": c_fanned, "attempted": c_attempted}

    return {
        "ok": True,
        "tracks": out_tracks,
        "vias": out_vias,
        "per_component": per_comp_stats,
        "stats": {
            "components_fanned": len(per_comp_stats),
            "pins_fanned": len(out_vias),
            "pins_attempted": sum(v["attempted"] for v in per_comp_stats.values()),
            "tracks_added": len(out_tracks),
            "vias_added": len(out_vias),
        },
    }
