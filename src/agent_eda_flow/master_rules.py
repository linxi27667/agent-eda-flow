"""Realistic Master-Grade 2L/4L/6L/8L/10L/12L PCB Design Profiles & TaishanPi Quantitative Aesthetics Scorer (`v5.0`).

Calibrated directly against production-verified multi-layer open-source reference boards:
  - 6-layer compact MCU/RF flagship (98.9% single-inner-layer signals, 1.12 avg vias/net,
    98.7% 45° octilinear, 100% 14/8 mil free vias, clean L2/L5 solid GND planes);
  - 12-layer flagship SoC/LPDDR4/PCIe SBC (97.7% single-inner-layer signals, 1.06 avg vias/net,
    99.7% 45° octilinear, 99.7% 14/8 mil vias, alternating GND02/07/09/11 + dedicated ribbon layers).
"""

from __future__ import annotations

import collections
import math
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any

from .design_rules import SUPPORTED_LAYER_COUNTS, get_layer_capability
from .eprj3_parser import ParsedPcb, active_copper_layers
from .stackup_resolver import ResolvedStackup, resolve_stackup

_GND_NET_RE = re.compile(
    r"^(GND|AGND|PGND|DGND|VSS|GNDA|GNDD|GND_.*|.*_GND|EARTH|CHASSIS_GND)$",
    re.IGNORECASE,
)

_POWER_RAIL_RE = re.compile(
    r"(?:^|_)(?:VDD|VCC|VCCA|VCCQ|VDDQ|VDD1|VDD2|VDD2H|VDD2L|VDDL|AVCC|AVDD|DVDD|PVDD|"
    r"VBUS|VSYS|VBAT|VIN|VOUT|VREG|VREF|VMEM|VCORE|VPP|V3P3|V5P0|V1P8|V1P2|V0P8|"
    r"3V3|5V0|5V|1V8|1V5|1V2|1V1|0V9|0V85|0V8|0V75|2V8|12V|24V|4V0)(?:_|\d|$)",
    re.IGNORECASE,
)

_NON_PLANE_SIG_SUFFIX_RE = re.compile(
    r"(?:_(?:EN|PG|PGOOD|FB|COMP|SNS|SENSE|DET|MON|INT|RST|RESET|CLK|SCL|SDA|TX|RX|CS|IRQ|PWM|SW_EN))$",
    re.IGNORECASE,
)

_BUS_ROLE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("DDR", re.compile(r"(?:^|_)(?:LPDDR\d*X?|DDR\d*|SDRAM|FMC_D|FMC_A|FMC_)", re.IGNORECASE)),
    ("MIPI", re.compile(r"(?:^|_)(?:MIPI|CSI\d*|DSI\d*|DPHY|CAM_D)", re.IGNORECASE)),
    ("ETH", re.compile(r"(?:^|_)(?:RGMII|RMII|ETH\d*|GMAC|PHY_)", re.IGNORECASE)),
    ("HDMI", re.compile(r"(?:^|_)(?:HDMI|DP\d*|EDP|TMDS|LVDS)", re.IGNORECASE)),
    ("USB3", re.compile(r"(?:^|_)(?:USB3|SSRX|SSTX|TYPEC\d*_SS|PCIE\d*)", re.IGNORECASE)),
    ("SPI", re.compile(r"(?:^|_)(?:QSPI|OSPI|FSPI|SDMMC\d*|MMC\d*|EMMC\d*|SDIO|SPI\d*)", re.IGNORECASE)),
    ("LCD", re.compile(r"(?:^|_)(?:LCD|RGB|LTDC|TFT)", re.IGNORECASE)),
    ("GPIO", re.compile(r"(?:^|_)(?:HDR_GPIO|GPIO\d*|EXP_|JTAG|UART\d*|I2C\d*)", re.IGNORECASE)),
)

OUTER_GND_POUR_MODES: frozenset[str] = frozenset(
    {"both", "top-only", "bottom-only", "none", "auto", "pruned"}
)


def normalize_outer_gnd_pour_mode(mode: str | None, layer_count: int | str) -> str:
    """Validate and resolve outer-layer GND pour mode (`both`, `top-only`, `bottom-only`, `none`, `pruned`, `auto`)."""
    prof = get_master_profile(layer_count)
    if mode is None:
        return "none" if prof.layer_count >= 6 else "both"
    norm = str(mode).strip().lower()
    if norm not in OUTER_GND_POUR_MODES:
        raise ValueError(
            f"Unsupported outer_layer_gnd_pour mode {mode!r}; expected one of {sorted(OUTER_GND_POUR_MODES)}"
        )
    if norm == "auto":
        return "none" if prof.layer_count >= 6 else "both"
    return norm


@dataclass(frozen=True)
class MasterLayerProfile:
    """Realistic manufacturable master-grade rule profile for a given PCB layer count."""

    tier: str
    layer_count: int
    default_stackup: str
    all_copper_layers: tuple[int, ...]
    gnd_reference_layers: tuple[int, ...]
    power_plane_layers: tuple[int, ...]
    signal_layers: tuple[int, ...]
    dedicated_inner_bus_layers: tuple[int, ...]
    bus_layer_assignments: dict[str, tuple[int, ...]]
    min_trace_mil: float
    nominal_trace_mil: float
    power_trace_min_mil: float
    power_trace_max_mil: float
    clearance_mil: float
    via_od_mil: float
    via_drill_mil: float
    alt_via_od_mil: float | None
    alt_via_drill_mil: float | None
    vippo_supported: bool
    outer_gnd_pour_policy: str
    gnd_stitch_fence: bool
    max_vias_per_bus_net: int
    single_inner_target_pct: float
    avg_vias_target: float
    octilinear_45deg_target_pct: float
    bus_parallelism_target_pct: float
    ref_plane_purity_target_pct: float
    via_standardization_target_pct: float
    stackup_notes: str
    supported_outer_gnd_pour_modes: tuple[str, ...] = (
        "both",
        "top-only",
        "bottom-only",
        "none",
        "pruned",
    )

    def supports_outer_gnd_pour_mode(self, mode: str) -> bool:
        norm = str(mode or "").strip().lower()
        return norm == "auto" or norm in self.supported_outer_gnd_pour_modes

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


MASTER_LAYER_PROFILES: dict[str, MasterLayerProfile] = {
    "2L": MasterLayerProfile(
        tier="2L",
        layer_count=2,
        default_stackup="JLC-2L-1.6MM",
        all_copper_layers=(1, 2),
        gnd_reference_layers=(2,),
        power_plane_layers=(),
        signal_layers=(1, 2),
        dedicated_inner_bus_layers=(),
        bus_layer_assignments={
            "DDR": (1, 2),
            "MIPI": (1, 2),
            "ETH": (1, 2),
            "HDMI": (1, 2),
            "USB3": (1, 2),
            "SPI": (1, 2),
            "LCD": (1, 2),
            "GPIO": (1, 2),
        },
        min_trace_mil=6.0,
        nominal_trace_mil=8.0,
        power_trace_min_mil=20.0,
        power_trace_max_mil=40.0,
        clearance_mil=6.0,
        via_od_mil=24.0,
        via_drill_mil=12.0,
        alt_via_od_mil=20.0,
        alt_via_drill_mil=10.0,
        vippo_supported=False,
        outer_gnd_pour_policy="both_dead_copper_free_with_via_fence",
        gnd_stitch_fence=True,
        max_vias_per_bus_net=2,
        single_inner_target_pct=100.0,
        avg_vias_target=1.8,
        octilinear_45deg_target_pct=97.0,
        bus_parallelism_target_pct=55.0,
        ref_plane_purity_target_pct=70.0,
        via_standardization_target_pct=85.0,
        stackup_notes=(
            "2L standard 1.6mm: L1 primary signal/power, L2 continuous return GND "
            "(no cuts under crystals/HS signals), dead-copper-free top/bottom pours + GND via fence."
        ),
    ),
    "4L": MasterLayerProfile(
        tier="4L",
        layer_count=4,
        default_stackup="JLC04161H-7628",
        all_copper_layers=(1, 15, 16, 2),
        gnd_reference_layers=(15,),
        power_plane_layers=(16,),
        signal_layers=(1, 2),
        dedicated_inner_bus_layers=(),
        bus_layer_assignments={
            "DDR": (1, 2),
            "MIPI": (1, 2),
            "ETH": (1, 2),
            "HDMI": (1, 2),
            "USB3": (1, 2),
            "SPI": (1, 2),
            "LCD": (2, 1),
            "GPIO": (2, 1),
        },
        min_trace_mil=5.0,
        nominal_trace_mil=6.0,
        power_trace_min_mil=15.0,
        power_trace_max_mil=35.0,
        clearance_mil=5.0,
        via_od_mil=24.2,
        via_drill_mil=12.1,
        alt_via_od_mil=20.0,
        alt_via_drill_mil=10.0,
        vippo_supported=False,
        outer_gnd_pour_policy="both_zero_dead_copper_or_dense_clean",
        gnd_stitch_fence=True,
        max_vias_per_bus_net=2,
        single_inner_target_pct=95.0,
        avg_vias_target=1.6,
        octilinear_45deg_target_pct=98.0,
        bus_parallelism_target_pct=65.0,
        ref_plane_purity_target_pct=97.0,
        via_standardization_target_pct=90.0,
        stackup_notes=(
            "4L JLC04161H-7628: L1 top signal, L2(15) 100% solid GND (no splits), "
            "L3(16) split power islands + coplanar GND fill, L4(2) bottom signal; "
            "clean outer GND pour (P17=0 zero dead islands) or dense-clean no-sliver outer."
        ),
    ),
    "6L": MasterLayerProfile(
        tier="6L",
        layer_count=6,
        default_stackup="JLC06161H-3313",
        all_copper_layers=(1, 15, 16, 17, 18, 2),
        gnd_reference_layers=(15, 18),
        power_plane_layers=(17,),
        signal_layers=(1, 16, 2),
        dedicated_inner_bus_layers=(16,),
        bus_layer_assignments={
            "DDR": (16, 1, 2),
            "MIPI": (16, 1, 2),
            "ETH": (16, 2, 1),
            "HDMI": (16, 1, 2),
            "USB3": (1, 16, 2),
            "SPI": (16, 1, 2),
            "LCD": (16, 2, 1),
            "GPIO": (2, 16, 1),
        },
        min_trace_mil=3.5,
        nominal_trace_mil=5.0,
        power_trace_min_mil=12.0,
        power_trace_max_mil=30.0,
        clearance_mil=3.5,
        via_od_mil=14.0,
        via_drill_mil=8.0,
        alt_via_od_mil=None,
        alt_via_drill_mil=None,
        vippo_supported=True,
        outer_gnd_pour_policy="pruned_zero_dead_island_or_none",
        gnd_stitch_fence=True,
        max_vias_per_bus_net=2,
        single_inner_target_pct=95.0,
        avg_vias_target=1.4,
        octilinear_45deg_target_pct=98.5,
        bus_parallelism_target_pct=70.0,
        ref_plane_purity_target_pct=98.0,
        via_standardization_target_pct=95.0,
        stackup_notes=(
            "6L JLC06161H-3313: L1 top, L2(15) solid GND, L3(16) dedicated HS stripline bus river, "
            "L4(17) split power islands, L5(18) solid GND, L6(2) bottom/backside decoupling; "
            "unified JLCPCB free 14/8 mil vias."
        ),
    ),
    "8L": MasterLayerProfile(
        tier="8L",
        layer_count=8,
        default_stackup="JLC08161H-3313",
        all_copper_layers=(1, 15, 16, 17, 18, 19, 20, 2),
        gnd_reference_layers=(15, 20),
        power_plane_layers=(18,),
        signal_layers=(1, 16, 17, 19, 2),
        dedicated_inner_bus_layers=(16, 17, 19),
        bus_layer_assignments={
            "DDR": (16, 17, 19),
            "MIPI": (16, 19, 17),
            "ETH": (17, 16, 19),
            "SPI": (17, 19, 16),
            "HDMI": (19, 16, 17),
            "USB3": (19, 16, 17),
            "LCD": (17, 19, 16),
            "GPIO": (19, 2, 17, 1),
        },
        min_trace_mil=3.5,
        nominal_trace_mil=4.5,
        power_trace_min_mil=12.0,
        power_trace_max_mil=28.0,
        clearance_mil=3.5,
        via_od_mil=14.0,
        via_drill_mil=8.0,
        alt_via_od_mil=None,
        alt_via_drill_mil=None,
        vippo_supported=True,
        outer_gnd_pour_policy="pruned_zero_dead_island_or_none",
        gnd_stitch_fence=True,
        max_vias_per_bus_net=2,
        single_inner_target_pct=95.0,
        avg_vias_target=1.3,
        octilinear_45deg_target_pct=99.0,
        bus_parallelism_target_pct=72.0,
        ref_plane_purity_target_pct=98.0,
        via_standardization_target_pct=95.0,
        stackup_notes=(
            "8L JLC08161H-3313: alternating L2(15)/L7(20) solid GND + L5(18) power plane, "
            "dedicated bus rivers L3(16)=DDR/MIPI, L4(17)=ETH/RGMII/SPI, L6(19)=HDMI/USB3/PCIe; "
            "strict single-layer bus trunks (<= 2 vias/net) with unified 14/8 mil VIPPO/dogbone."
        ),
    ),
    "10L": MasterLayerProfile(
        tier="10L",
        layer_count=10,
        default_stackup="JLC10161H-3313",
        all_copper_layers=(1, 15, 16, 17, 18, 19, 20, 21, 22, 2),
        gnd_reference_layers=(15, 18, 22),
        power_plane_layers=(19,),
        signal_layers=(1, 16, 17, 20, 21, 2),
        dedicated_inner_bus_layers=(16, 17, 20, 21),
        bus_layer_assignments={
            "DDR": (16, 20, 17),
            "MIPI": (16, 20, 21),
            "ETH": (17, 20, 21),
            "SPI": (17, 21, 20),
            "HDMI": (21, 20, 16),
            "USB3": (21, 20, 16),
            "LCD": (20, 17, 21),
            "GPIO": (21, 2, 17, 1),
        },
        min_trace_mil=3.5,
        nominal_trace_mil=4.0,
        power_trace_min_mil=12.0,
        power_trace_max_mil=28.0,
        clearance_mil=3.5,
        via_od_mil=14.0,
        via_drill_mil=8.0,
        alt_via_od_mil=None,
        alt_via_drill_mil=None,
        vippo_supported=True,
        outer_gnd_pour_policy="pruned_zero_dead_island_or_none",
        gnd_stitch_fence=True,
        max_vias_per_bus_net=2,
        single_inner_target_pct=95.0,
        avg_vias_target=1.3,
        octilinear_45deg_target_pct=99.0,
        bus_parallelism_target_pct=74.0,
        ref_plane_purity_target_pct=98.0,
        via_standardization_target_pct=95.0,
        stackup_notes=(
            "10L JLC10161H-3313: sandwich GND L2(15)/L5(18)/L9(22) + L6(19) power plane, "
            "dedicated stripline rivers L3(16)=DDR/MIPI, L4(17)=ETH/SPI, L7(20)=LCD/DDR, "
            "L8(21)=HDMI/USB3/PCIe; unified 14/8 mil VIPPO, single-layer bus trunks (<= 2 vias/net)."
        ),
    ),
    "12L": MasterLayerProfile(
        tier="12L",
        layer_count=12,
        default_stackup="JLC12161H-3313",
        all_copper_layers=(1, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 2),
        gnd_reference_layers=(15, 20, 22, 24),
        power_plane_layers=(18, 19),
        signal_layers=(1, 16, 17, 21, 23, 2),
        dedicated_inner_bus_layers=(16, 17, 21, 23),
        bus_layer_assignments={
            "DDR": (16, 23, 21),
            "MIPI": (16, 21, 23),
            "ETH": (17, 21, 23),
            "SPI": (17, 23, 21),
            "HDMI": (21, 23, 16),
            "USB3": (21, 23, 16),
            "LCD": (23, 21, 17),
            "GPIO": (23, 2, 21, 1),
        },
        min_trace_mil=3.5,
        nominal_trace_mil=4.0,
        power_trace_min_mil=12.0,
        power_trace_max_mil=28.0,
        clearance_mil=3.5,
        via_od_mil=14.0,
        via_drill_mil=8.0,
        alt_via_od_mil=None,
        alt_via_drill_mil=None,
        vippo_supported=True,
        outer_gnd_pour_policy="pruned_zero_dead_island_or_none",
        gnd_stitch_fence=True,
        max_vias_per_bus_net=2,
        single_inner_target_pct=95.0,
        avg_vias_target=1.3,
        octilinear_45deg_target_pct=99.0,
        bus_parallelism_target_pct=75.0,
        ref_plane_purity_target_pct=98.5,
        via_standardization_target_pct=96.0,
        stackup_notes=(
            "12L JLC12161H-3313: flagship alternating GND L2(15)/L7(20)/L9(22)/L11(24) + "
            "L5(18)/L6(19) multi-rail power planes + dedicated ribbon striplines "
            "S03(16)=DDR/MIPI, S04(17)=ETH/RGMII/SPI, S08(21)=HDMI/USB3/PCIe, S10(23)=LCD/GPIO; "
            "unified 14/8 mil free VIPPO/dogbone, single-layer bus runs (<= 2 vias/net)."
        ),
    ),
}


def get_master_profile(layer_count: int | str | ResolvedStackup) -> MasterLayerProfile:
    """Resolve the master-grade layer profile strictly for supported `{2, 4, 6, 8, 10, 12}` layers or stackup codes.

    Raises `ValueError` for unsupported layer counts (`1, 3, 5, 14, 16, 32`, etc.) or unknown
    stackup codes instead of silently aliasing/downgrading.
    """
    if isinstance(layer_count, bool):
        raise ValueError(f"Unsupported layer_count {layer_count!r}; booleans are not valid layer counts")

    if isinstance(layer_count, ResolvedStackup):
        n = layer_count.layer_count
    elif isinstance(layer_count, str):
        raw = layer_count.strip().upper()
        if not raw:
            raise ValueError(
                f"Unsupported empty master tier/stackup; supported layer counts are {list(SUPPORTED_LAYER_COUNTS)}"
            )
        if raw in MASTER_LAYER_PROFILES:
            return MASTER_LAYER_PROFILES[raw]
        m_tier = re.match(r"^(\d+)L$", raw)
        if m_tier:
            n = int(m_tier.group(1))
        elif raw.isdigit():
            n = int(raw)
        else:
            resolved = resolve_stackup(stackup_code=raw)
            n = resolved.layer_count
    elif isinstance(layer_count, int):
        n = layer_count
    else:
        raise ValueError(
            f"Unsupported master tier/stackup {layer_count!r}; expected int, '<N>L', stackup code, or ResolvedStackup"
        )

    tier_key = f"{n}L"
    if tier_key not in MASTER_LAYER_PROFILES:
        cap = get_layer_capability(n)
        gap_text = "; ".join(cap.gaps) if cap.gaps else cap.summary
        raise ValueError(
            f"Unsupported layer count {n} ({cap.key} is {cap.status.value}); "
            f"supported master profiles are {list(SUPPORTED_LAYER_COUNTS)}. Gap: {gap_text}"
        )
    return MASTER_LAYER_PROFILES[tier_key]


def classify_bus_role(bus_name: str, net_names: Sequence[str] = ()) -> str:
    """Map a bus name / sample net names to its functional role key in `bus_layer_assignments`."""
    probe_items = [bus_name, *list(net_names[:8])]
    for role, rx in _BUS_ROLE_PATTERNS:
        if any(rx.search(item or "") for item in probe_items):
            return role
    return "GPIO"


def recommend_bus_layer(
    bus_name: str,
    layer_count: int | str | ResolvedStackup,
    *,
    net_names: Sequence[str] = (),
    available_layers: Sequence[int] | None = None,
    occupied_counts: dict[int, int] | None = None,
    stackup: ResolvedStackup | None = None,
) -> int:
    """Pick the single dedicated signal layer for a parallel bus strictly within `available_layers`.

    Raises `ValueError` if `available_layers` is empty, contains illegal copper layer IDs, or
    leaves no eligible layer rather than falling back to a forbidden/plane layer.
    """
    resolved_st = stackup if stackup is not None else (
        layer_count if isinstance(layer_count, ResolvedStackup) else None
    )
    prof = get_master_profile(resolved_st if resolved_st is not None else layer_count)
    role = classify_bus_role(bus_name, net_names)
    valid_cu = set(resolved_st.eda_layer_ids) if resolved_st is not None else set(prof.all_copper_layers)
    default_sig = resolved_st.signal_layer_ids if resolved_st is not None else prof.signal_layers

    if available_layers is None:
        avail_ordered = list(default_sig)
        if not avail_ordered:
            raise ValueError(
                f"recommend_bus_layer({bus_name!r}): stackup {prof.tier} has no routable signal layers"
            )
    else:
        raw_avail = list(available_layers)
        if not raw_avail:
            raise ValueError(
                f"recommend_bus_layer({bus_name!r}): available_layers is empty for {prof.tier}; "
                "cannot fall back to disabled or plane layers"
            )
        invalid = [
            lid for lid in raw_avail if isinstance(lid, bool) or not isinstance(lid, int) or lid not in valid_cu
        ]
        if invalid:
            raise ValueError(
                f"recommend_bus_layer({bus_name!r}): available_layers contains invalid copper layer ID(s) "
                f"{invalid} for {prof.tier} (valid copper layers: {sorted(valid_cu)})"
            )
        avail_ordered = list(dict.fromkeys(raw_avail))

    avail = set(avail_ordered)
    role_pref = [lid for lid in prof.bus_layer_assignments.get(role, default_sig) if lid in avail]

    # When inner layer roles were swapped away from default dedicated inner layers, promote the
    # eligible inner signal layer(s) ahead of outer fallback layers for non-GPIO buses.
    swapped_inner_avail = [
        lid
        for lid in avail_ordered
        if 15 <= lid <= 46 and lid not in prof.dedicated_inner_bus_layers
    ]
    has_default_inner_in_pref = any(lid in prof.dedicated_inner_bus_layers for lid in role_pref)

    pref: list[int] = []
    if swapped_inner_avail and not has_default_inner_in_pref and role != "GPIO":
        pref.extend(swapped_inner_avail)
    for lid in role_pref:
        if lid not in pref:
            pref.append(lid)
    for lid in default_sig:
        if lid in avail and lid not in pref:
            pref.append(lid)
    for lid in avail_ordered:
        if lid not in pref:
            pref.append(lid)

    if not pref:
        raise ValueError(
            f"recommend_bus_layer({bus_name!r}): no eligible routing layer in intersection for {prof.tier}"
        )
    if not occupied_counts:
        return pref[0]
    inner_set = {lid for lid in avail if 15 <= lid <= 46}
    return min(
        pref,
        key=lambda lid: (
            0 if lid in inner_set else 1,
            occupied_counts.get(lid, 0),
            pref.index(lid),
        ),
    )


def _is_power_or_gnd_net(net_name: str, poured_nets_upper: set[str]) -> bool:
    u = (net_name or "").strip().upper()
    if not u:
        return True
    if _GND_NET_RE.match(u):
        return True
    if u in poured_nets_upper:
        return True
    if _POWER_RAIL_RE.search(u) and not _NON_PLANE_SIG_SUFFIX_RE.search(u):
        return True
    return False


def _quantize_octilinear_angle(dx: float, dy: float, tol_deg: float = 2.5) -> float | None:
    if abs(dx) < 1e-6 and abs(dy) < 1e-6:
        return 0.0
    ang = math.degrees(math.atan2(dy, dx)) % 180.0
    for target in (0.0, 45.0, 90.0, 135.0):
        if abs(ang - target) <= tol_deg or (target == 0.0 and abs(ang - 180.0) <= tol_deg):
            return target
    return None


def _compute_bus_parallelism_pct(
    pcb: ParsedPcb,
    poured_nets_upper: set[str],
    *,
    min_seg_mil: float = 35.0,
    max_lateral_mil: float = 55.0,
) -> tuple[float, int]:
    """Measure % of long octilinear signal trace length running shoulder-to-shoulder in parallel bundles."""
    by_la: dict[tuple[int, float], list[tuple[str, float, float, float, float]]] = collections.defaultdict(list)
    for tr in pcb.tracks:
        if not tr.net or _is_power_or_gnd_net(tr.net, poured_nets_upper):
            continue
        dx, dy = tr.x2 - tr.x1, tr.y2 - tr.y1
        sl = math.hypot(dx, dy)
        if sl < min_seg_mil:
            continue
        qang = _quantize_octilinear_angle(dx, dy, tol_deg=2.5)
        if qang is None:
            continue
        rad = math.radians(qang)
        ux, uy = math.cos(rad), math.sin(rad)
        nx_v, ny_v = -uy, ux
        u1 = tr.x1 * ux + tr.y1 * uy
        u2 = tr.x2 * ux + tr.y2 * uy
        n_pos = tr.x1 * nx_v + tr.y1 * ny_v
        by_la[(tr.layer_id, qang)].append((tr.net, min(u1, u2), max(u1, u2), n_pos, sl))

    tot_long_len = 0.0
    par_len = 0.0
    tot_long_cnt = 0

    for segs in by_la.values():
        segs.sort(key=lambda item: item[3])
        m = len(segs)
        for i in range(m):
            net_i, u0_i, u1_i, n_i, sl_i = segs[i]
            tot_long_len += sl_i
            tot_long_cnt += 1
            need_ov = min(25.0, 0.35 * sl_i)
            found = False
            for j in range(i + 1, m):
                dn = segs[j][3] - n_i
                if dn > max_lateral_mil:
                    break
                if dn < 2.0 or segs[j][0] == net_i:
                    continue
                if min(u1_i, segs[j][2]) - max(u0_i, segs[j][1]) >= need_ov:
                    found = True
                    break
            if not found:
                for j in range(i - 1, -1, -1):
                    dn = n_i - segs[j][3]
                    if dn > max_lateral_mil:
                        break
                    if dn < 2.0 or segs[j][0] == net_i:
                        continue
                    if min(u1_i, segs[j][2]) - max(u0_i, segs[j][1]) >= need_ov:
                        found = True
                        break
            if found:
                par_len += sl_i

    if tot_long_cnt == 0 or tot_long_len <= 1e-6:
        return 100.0, 0
    return round(100.0 * par_len / tot_long_len, 2), tot_long_cnt


def _compute_non_fanout_micro_jitter_pct(pcb: ParsedPcb) -> tuple[float, float, int]:
    """Compute true mid-trace micro-jitter % excluding pad/via escape stubs and tuning meanders."""
    tot = len(pcb.tracks)
    if tot == 0:
        return 0.0, 0.0, 0

    # Spatial bucket for pads and vias so we distinguish clean pad/BGA dogbone fanouts from mid-run stairs
    bucket = 60.0
    anchor_buckets: dict[tuple[int, int], list[tuple[float, float]]] = collections.defaultdict(list)
    for comp in pcb.components.values():
        for p in comp.pads:
            ix, iy = int(math.floor(p.x / bucket)), int(math.floor(p.y / bucket))
            anchor_buckets[(ix, iy)].append((p.x, p.y))
    for v in (*pcb.vias, *pcb.footprint_vias):
        ix, iy = int(math.floor(v.x / bucket)), int(math.floor(v.y / bucket))
        anchor_buckets[(ix, iy)].append((v.x, v.y))

    def _near_anchor(x: float, y: float, r_mil: float = 16.0) -> bool:
        ix, iy = int(math.floor(x / bucket)), int(math.floor(y / bucket))
        r2 = r_mil * r_mil
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for ax, ay in anchor_buckets.get((ix + dx, iy + dy), ()):
                    if (x - ax) ** 2 + (y - ay) ** 2 <= r2:
                        return True
        return False

    raw_micro = 0
    true_jitter = 0
    short_oct_by_nl: dict[tuple[str, int], int] = collections.Counter()
    for tr in pcb.tracks:
        sl = math.hypot(tr.x2 - tr.x1, tr.y2 - tr.y1)
        if sl < 10.0:
            raw_micro += 1
            if _near_anchor(tr.x1, tr.y1) or _near_anchor(tr.x2, tr.y2):
                continue
            qang = _quantize_octilinear_angle(tr.x2 - tr.x1, tr.y2 - tr.y1, tol_deg=2.5)
            if qang is not None and tr.net:
                short_oct_by_nl[(tr.net, tr.layer_id)] += 1
            true_jitter += 1

    # Discount structured tuning meanders (clusters of >= 4 short octilinear segments on one net/layer)
    meander_discount = sum(cnt for cnt in short_oct_by_nl.values() if cnt >= 6)
    adj_jitter = max(0, true_jitter - int(meander_discount * 0.75))
    return (
        round(100.0 * adj_jitter / tot, 2),
        round(100.0 * raw_micro / tot, 2),
        adj_jitter,
    )


def score_master_taishan_aesthetics(
    pcb: ParsedPcb,
    *,
    tier_override: int | str | None = None,
) -> dict[str, Any]:
    """Quantitatively score any routed PCB (0–100) across 6 master craftsmanship dimensions.

    Dimensions (weighted sum = 100):
      1. `single_inner_layer_pct` (22%): signal nets touching <= 1 inner copper layer;
      2. `avg_vias_per_sig_net` (20%): low via budget per signal net + zero mid-run ping-pong;
      3. `octilinear_45deg_pct` (16%): strict 0°/45°/90°/135° angle discipline;
      4. `bus_parallelism_pct` (18%): shoulder-to-shoulder parallel ribbon routing on same layer;
      5. `reference_plane_purity_pct` (12%): zero/near-zero routing intrusion on solid GND reference planes;
      6. `via_standardization_pct` + `micro_jitter_pct` (12%): uniform drill/pad standard + clean straight runs.
    """
    cu_layers = active_copper_layers(pcb)
    n_cu = len(cu_layers)
    prof = get_master_profile(tier_override if tier_override is not None else n_cu)

    poured_nets_upper = {pr.net.strip().upper() for pr in pcb.pours if pr.net}
    sig_inner_layers: dict[str, set[int]] = collections.defaultdict(set)
    sig_nets_from_tracks: set[str] = set()
    layer_track_counts: dict[int, int] = collections.Counter()

    oct_total = 0
    oct_ok = 0
    for tr in pcb.tracks:
        layer_track_counts[tr.layer_id] += 1
        dx, dy = tr.x2 - tr.x1, tr.y2 - tr.y1
        sl = math.hypot(dx, dy)
        if sl >= 1.5:
            oct_total += 1
            if _quantize_octilinear_angle(dx, dy, tol_deg=2.5) is not None:
                oct_ok += 1
        if not tr.net or _is_power_or_gnd_net(tr.net, poured_nets_upper):
            continue
        sig_nets_from_tracks.add(tr.net)
        if 15 <= tr.layer_id <= 46:
            sig_inner_layers[tr.net].add(tr.layer_id)

    sig_vias_by_net: dict[str, int] = collections.Counter()
    via_size_counts: dict[tuple[float, float], int] = collections.Counter()
    for v in pcb.vias:
        via_size_counts[(round(v.via_d, 1), round(v.hole_d, 1))] += 1
        if v.net and not _is_power_or_gnd_net(v.net, poured_nets_upper):
            sig_vias_by_net[v.net] += 1

    sig_nets = sig_nets_from_tracks | set(sig_vias_by_net)
    n_sig = len(sig_nets)

    # 1. Single-inner-layer discipline
    if n_sig == 0:
        single_inner_pct = 100.0
    else:
        le1 = sum(1 for n in sig_nets if len(sig_inner_layers.get(n, ())) <= 1)
        single_inner_pct = round(100.0 * le1 / n_sig, 2)

    # 2. Average vias per signal net + via distribution
    tot_sig_vias = sum(sig_vias_by_net.values())
    avg_vias = round(tot_sig_vias / max(1, n_sig), 2)
    v0 = sum(1 for n in sig_nets if sig_vias_by_net.get(n, 0) == 0)
    v1 = sum(1 for n in sig_nets if sig_vias_by_net.get(n, 0) == 1)
    v2 = sum(1 for n in sig_nets if sig_vias_by_net.get(n, 0) == 2)
    v3p = sum(1 for n in sig_nets if sig_vias_by_net.get(n, 0) >= 3)
    three_plus_pct = round(100.0 * v3p / max(1, n_sig), 2)

    # 3. 45-degree octilinear discipline
    octilinear_pct = round(100.0 * oct_ok / oct_total, 2) if oct_total > 0 else 100.0

    # 4. Parallel bus ribbon density
    bus_parallel_pct, long_sig_segs = _compute_bus_parallelism_pct(pcb, poured_nets_upper)

    # 5. Solid reference GND plane purity
    tot_tracks = max(1, len(pcb.tracks))
    if prof.layer_count >= 4:
        # Combine profile GND reference layers with any inner layer whose pours are strictly GND-family
        ref_lids = {lid for lid in prof.gnd_reference_layers if lid in cu_layers}
        for lid in cu_layers:
            if 15 <= lid <= 46:
                l_pours = [pr.net for pr in pcb.pours if pr.layer_id == lid and pr.net]
                if l_pours and all(_GND_NET_RE.match(pn.strip()) for pn in l_pours):
                    lname = str((pcb.layers.get(lid) or {}).get("layerName", "")).upper()
                    if "GND" in lname or lid in prof.gnd_reference_layers:
                        ref_lids.add(lid)
        ref_tracks = sum(layer_track_counts.get(lid, 0) for lid in ref_lids)
        ref_purity_pct = round(max(0.0, 100.0 * (1.0 - ref_tracks / tot_tracks)), 2)
    else:
        # 2L board: measure how much of bottom layer stays quiet for continuous return GND
        ref_lids = {2}
        bot_pct = 100.0 * layer_track_counts.get(2, 0) / tot_tracks
        has_gnd_pour = any(pr.layer_id == 2 and _GND_NET_RE.match(pr.net.strip()) for pr in pcb.pours if pr.net)
        ref_purity_pct = round(max(0.0, min(100.0, (100.0 - max(0.0, bot_pct - 25.0) * 1.4) if has_gnd_pour else (85.0 - bot_pct * 0.7))), 2)

    # 6. Via standardization + non-fanout micro-jitter cleanliness
    if pcb.vias:
        dom_via_size, dom_via_cnt = via_size_counts.most_common(1)[0]
        via_std_pct = round(100.0 * dom_via_cnt / len(pcb.vias), 2)
    else:
        dom_via_size = (prof.via_od_mil, prof.via_drill_mil)
        via_std_pct = 100.0
    micro_jitter_pct, raw_micro_jitter_pct, adj_jitter_cnt = _compute_non_fanout_micro_jitter_pct(pcb)

    # ---- Dimension Subscores (0..100 each; hitting tier target = 92, scaling smoothly to 100 at ideal) ----
    # Dim 1 (22%): single_inner_layer_pct
    if single_inner_pct >= prof.single_inner_target_pct:
        span1 = max(0.5, 100.0 - prof.single_inner_target_pct)
        s_single = 92.0 + 8.0 * min(1.0, (single_inner_pct - prof.single_inner_target_pct) / span1)
    else:
        s_single = max(0.0, 92.0 - (prof.single_inner_target_pct - single_inner_pct) * 2.4)

    # Dim 2 (20%): avg_vias_per_sig_net (+ ping-pong >=3 vias penalty)
    if avg_vias <= prof.avg_vias_target:
        # Ideal <= 0.8 -> 100, target -> 92
        ideal_v = max(0.5, prof.avg_vias_target - 0.5)
        s_vias = 92.0 + 8.0 * min(1.0, max(0.0, (prof.avg_vias_target - avg_vias) / max(0.1, prof.avg_vias_target - ideal_v)))
    else:
        s_vias = max(0.0, 92.0 - (avg_vias - prof.avg_vias_target) * 38.0)
    if three_plus_pct > 15.0:
        s_vias = max(0.0, s_vias - min(32.0, (three_plus_pct - 15.0) * 1.0))

    # Dim 3 (16%): octilinear_45deg_pct
    if octilinear_pct >= prof.octilinear_45deg_target_pct:
        span3 = max(0.5, 100.0 - prof.octilinear_45deg_target_pct)
        s_oct = 92.0 + 8.0 * min(1.0, (octilinear_pct - prof.octilinear_45deg_target_pct) / span3)
    else:
        s_oct = max(0.0, 92.0 - (prof.octilinear_45deg_target_pct - octilinear_pct) * 4.5)

    # Dim 4 (18%): bus_parallelism_pct
    if long_sig_segs < 4:
        s_par = 85.0
    elif bus_parallel_pct >= prof.bus_parallelism_target_pct:
        span4 = max(5.0, 95.0 - prof.bus_parallelism_target_pct)
        s_par = 92.0 + 8.0 * min(1.0, (bus_parallel_pct - prof.bus_parallelism_target_pct) / span4)
    else:
        s_par = max(0.0, 92.0 * (bus_parallel_pct / max(1.0, prof.bus_parallelism_target_pct)))

    # Dim 5 (12%): reference_plane_purity_pct
    if ref_purity_pct >= prof.ref_plane_purity_target_pct:
        span5 = max(0.5, 100.0 - prof.ref_plane_purity_target_pct)
        s_ref = 92.0 + 8.0 * min(1.0, (ref_purity_pct - prof.ref_plane_purity_target_pct) / span5)
    else:
        s_ref = max(0.0, 92.0 - (prof.ref_plane_purity_target_pct - ref_purity_pct) * 3.8)

    # Dim 6 (12% = 6% via_std + 6% jitter)
    if via_std_pct >= prof.via_standardization_target_pct:
        span6 = max(1.0, 100.0 - prof.via_standardization_target_pct)
        s_vstd = 92.0 + 8.0 * min(1.0, (via_std_pct - prof.via_standardization_target_pct) / span6)
    else:
        s_vstd = max(0.0, 92.0 - (prof.via_standardization_target_pct - via_std_pct) * 2.0)
    if micro_jitter_pct <= 12.0:
        s_jit = 92.0 + 8.0 * min(1.0, max(0.0, (12.0 - micro_jitter_pct) / 10.0))
    else:
        s_jit = max(0.0, 92.0 - (micro_jitter_pct - 12.0) * 2.8)
    s_std_jit = round(0.5 * s_vstd + 0.5 * s_jit, 1)

    total_score = round(
        0.22 * s_single
        + 0.20 * s_vias
        + 0.16 * s_oct
        + 0.18 * s_par
        + 0.12 * s_ref
        + 0.12 * s_std_jit,
        1,
    )

    if total_score >= 85.0:
        grade = "MASTER"
    elif total_score >= 75.0:
        grade = "PRO"
    elif total_score >= 65.0:
        grade = "PRODUCTION"
    else:
        grade = "NEEDS_WORK"

    gaps: list[str] = []
    if single_inner_pct < prof.single_inner_target_pct:
        gaps.append(
            f"single_inner_layer_pct={single_inner_pct:.1f}% < {prof.single_inner_target_pct:.1f}% "
            "(keep each bus/signal on <= 1 inner signal layer)"
        )
    if avg_vias > prof.avg_vias_target:
        gaps.append(
            f"avg_vias_per_sig_net={avg_vias:.2f} > {prof.avg_vias_target:.2f} "
            "(eliminate mid-run layer ping-pong)"
        )
    if octilinear_pct < prof.octilinear_45deg_target_pct:
        gaps.append(
            f"octilinear_45deg_pct={octilinear_pct:.2f}% < {prof.octilinear_45deg_target_pct:.1f}% "
            "(enforce strict 0/45/90-deg segments)"
        )
    if long_sig_segs >= 4 and bus_parallel_pct < prof.bus_parallelism_target_pct:
        gaps.append(
            f"bus_parallelism_pct={bus_parallel_pct:.1f}% < {prof.bus_parallelism_target_pct:.1f}% "
            "(route parallel buses via Topology-First Bus River engine)"
        )
    if ref_purity_pct < prof.ref_plane_purity_target_pct:
        gaps.append(
            f"reference_plane_purity_pct={ref_purity_pct:.1f}% < {prof.ref_plane_purity_target_pct:.1f}% "
            f"(remove routing intrusions from GND reference layers {sorted(ref_lids)})"
        )
    if via_std_pct < prof.via_standardization_target_pct:
        gaps.append(
            f"via_standardization_pct={via_std_pct:.1f}% < {prof.via_standardization_target_pct:.1f}% "
            f"(unify vias to {prof.via_od_mil:g}/{prof.via_drill_mil:g} mil)"
        )
    if micro_jitter_pct > 15.0:
        gaps.append(
            f"micro_jitter_pct={micro_jitter_pct:.1f}% > 15.0% "
            "(run rubber_band_gloss_tracks to straighten mid-run staircases)"
        )

    # Outer-layer GND copper pour audit metadata (recognizes geometry-pruned L1/L2 pours cleanly)
    outer_gnd_pour_layers = sorted(
        {
            int(pr.layer_id)
            for pr in pcb.pours
            if int(pr.layer_id) in {1, 2} and pr.net and _GND_NET_RE.match(pr.net.strip())
        }
    )
    outer_nopour_masks_count = sum(
        1
        for reg in pcb.regions
        if int(reg.layer_id) in {1, 2}
        and any(pt.upper() in {"POUR", "COPPER", "PLANE"} for pt in reg.prohibit_types)
        and (
            (reg.name or "").strip().upper().startswith(("PRUNED_NO_POUR_", "CLEAN_ISLAND_"))
            or any(pt.upper() == "POUR" for pt in reg.prohibit_types)
        )
    )
    if outer_gnd_pour_layers and outer_nopour_masks_count > 0:
        outer_gnd_pour_mode = "pruned"
    elif outer_gnd_pour_layers == [1, 2]:
        outer_gnd_pour_mode = "both"
    elif outer_gnd_pour_layers == [1]:
        outer_gnd_pour_mode = "top-only"
    elif outer_gnd_pour_layers == [2]:
        outer_gnd_pour_mode = "bottom-only"
    else:
        outer_gnd_pour_mode = "none"

    return {
        "tier": prof.tier,
        "layer_count": n_cu,
        "recommended_stackup": prof.default_stackup,
        "outer_gnd_pour_mode": outer_gnd_pour_mode,
        "outer_gnd_pour_policy": prof.outer_gnd_pour_policy,
        "outer_gnd_pour_layers": outer_gnd_pour_layers,
        "outer_nopour_masks_count": outer_nopour_masks_count,
        "score": total_score,
        "grade": grade,
        "signal_nets_count": n_sig,
        "metrics": {
            "single_inner_layer_pct": single_inner_pct,
            "avg_vias_per_sig_net": avg_vias,
            "octilinear_45deg_pct": octilinear_pct,
            "bus_parallelism_pct": bus_parallel_pct,
            "reference_plane_purity_pct": ref_purity_pct,
            "ref_plane_purity_pct": float(ref_purity_pct),
            "via_standardization_pct": via_std_pct,
            "micro_jitter_pct": micro_jitter_pct,
            "raw_micro_jitter_pct": raw_micro_jitter_pct,
            "non_fanout_jitter_tracks": adj_jitter_cnt,
            "long_signal_segments": long_sig_segs,
            "dominant_via_mil": [dom_via_size[0], dom_via_size[1]],
            "reference_gnd_layers_checked": sorted(ref_lids),
            "outer_gnd_pour_mode": outer_gnd_pour_mode,
            "outer_nopour_masks_count": outer_nopour_masks_count,
        },
        "via_distribution": {
            "zero_via_pct": round(100.0 * v0 / max(1, n_sig), 1),
            "one_via_pct": round(100.0 * v1 / max(1, n_sig), 1),
            "two_via_pct": round(100.0 * v2 / max(1, n_sig), 1),
            "three_plus_via_pct": three_plus_pct,
        },
        "subscores": {
            "single_inner_layer": round(s_single, 1),
            "via_efficiency": round(s_vias, 1),
            "octilinear_45deg": round(s_oct, 1),
            "bus_parallelism": round(s_par, 1),
            "reference_plane_purity": round(s_ref, 1),
            "via_std_and_jitter": s_std_jit,
        },
        "targets": {
            "single_inner_layer_pct": prof.single_inner_target_pct,
            "avg_vias_per_sig_net": prof.avg_vias_target,
            "octilinear_45deg_pct": prof.octilinear_45deg_target_pct,
            "bus_parallelism_pct": prof.bus_parallelism_target_pct,
            "reference_plane_purity_pct": prof.ref_plane_purity_target_pct,
            "via_standardization_pct": prof.via_standardization_target_pct,
        },
        "gaps": gaps,
    }
