"""General Multi-Layer Interface Topology Mapping & Integrity Validation (`v6.3`).

Builds structured, board-agnostic interface models (`InterfaceGroupSpec`) from any `ParsedPcb`:
  - Physical pin endpoints (`ref.pin`), exact pad coordinates, and copper nets;
  - Series pass-through elements (resistors, 0-ohm jumpers, ferrite beads, high-speed AC caps)
    with STRICT separation of pre-series and post-series copper nets (never merged!);
  - Shunt/tap branches (pull-ups, pull-downs, RC filters, test points, MaskROM/switch taps);
  - Differential-pair polarity & mandatory P/N completeness checks;
  - Read-only consumption of `D006` BGA fanout portal metadata (`portals_by_net`);
  - Dedicated, independent topology models for:
      * eMMC (D0..D7, CMD, series-bridged CLK dual copper segments, STROBE/RCLK + branches, RST)
      * LPDDR4X (200-ball: per-byte DQ0..7+DM0+DQS0P/N, DQ8..15+DM1+DQS1P/N, CA0..5+CK_P/N+CKE/CS)
      * LPDDR5 (315-ball, INDEPENDENTLY modeled — NEVER reuses LPDDR4X grouping:
                per-byte DQ0..7+DMI0+RDQS0_t/c+WCK0_t/c, DQ8..15+DMI1+RDQS1_t/c+WCK1_t/c,
                CA0..6+CK_t/c+CS0/1)
      * RGMII/GMAC (strictly separated TX and RX groups)
      * PCIe, HDMI, MIPI (CSI/DSI), USB3 / Type-C
  - Fail-fast integrity and stackup/layer-role conflict validation against `ResolvedStackup`
    and `BoardPlan.eligible_routing_layers`.
"""

from __future__ import annotations

import collections
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from .eprj3_parser import ParsedPcb, PcbComponent, PcbPad, active_copper_layers
from .master_rules import _is_power_or_gnd_net
from .stackup_resolver import ResolvedStackup, resolve_eligible_layers, resolve_stackup

# ---------------------------------------------------------------------------
# Exceptions & Structured Validation Diagnostics
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TopologyValidationIssue:
    """Actionable minimal evidence for a topology, differential-pair, or layer-role failure."""

    code: str  # HALF_DIFF_PAIR | MISSING_REQUIRED_MEMBER | LAYER_ROLE_CONFLICT | ILLEGAL_LAYER_ID | NO_REFERENCE_PLANE | SERIES_NET_MERGED
    severity: str  # "FAIL" | "WARN"
    interface_name: str
    group_name: str
    message: str
    missing_members: tuple[str, ...] = ()
    present_members: tuple[str, ...] = ()
    layer_id: int | None = None
    blocker: str = ""
    suggested_action: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "interface_name": self.interface_name,
            "group_name": self.group_name,
            "message": self.message,
            "missing_members": list(self.missing_members),
            "present_members": list(self.present_members),
            "layer_id": self.layer_id,
            "blocker": self.blocker,
            "suggested_action": self.suggested_action,
        }


class InterfaceTopologyError(ValueError):
    """Raised when strict interface topology or layer-role validation fails."""

    def __init__(self, message: str, *, issues: Sequence[TopologyValidationIssue] = ()) -> None:
        super().__init__(message)
        self.issues: tuple[TopologyValidationIssue, ...] = tuple(issues)


# ---------------------------------------------------------------------------
# Core Structured Topology Data Models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PinEndpoint:
    """Physical PCB pad endpoint (`ref.pin`) with copper net and coordinate."""

    ref: str
    pin: str
    net: str
    layer_id: int
    x: float
    y: float

    @property
    def ref_pin(self) -> str:
        return f"{self.ref}.{self.pin}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref,
            "pin": self.pin,
            "ref_pin": self.ref_pin,
            "net": self.net,
            "layer_id": self.layer_id,
            "x": round(self.x, 3),
            "y": round(self.y, 3),
        }


@dataclass(frozen=True)
class SeriesElement:
    """Two-pin series component bridging two strictly separate copper nets (`entry_net != exit_net`)."""

    ref: str
    kind: str  # "resistor" | "zero_ohm" | "ferrite_bead" | "inductor" | "ac_cap" | "passive"
    value: str
    footprint: str
    entry_pin: str
    entry_net: str
    exit_pin: str
    exit_net: str
    x: float
    y: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref,
            "kind": self.kind,
            "value": self.value,
            "footprint": self.footprint,
            "entry_pin": self.entry_pin,
            "entry_net": self.entry_net,
            "exit_pin": self.exit_pin,
            "exit_net": self.exit_net,
            "x": round(self.x, 3),
            "y": round(self.y, 3),
        }


@dataclass(frozen=True)
class SignalBranch:
    """Non-main branch attached to a signal net (pull-up/down, RC filter, test point, switch tap)."""

    branch_kind: str  # "pull_up" | "pull_down" | "rc_filter" | "test_point" | "switch_stub" | "tap"
    tap_net: str
    via_component: str
    via_value: str
    terminal_endpoint: str | None
    copper_nets: tuple[str, ...]
    endpoints: tuple[PinEndpoint, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "branch_kind": self.branch_kind,
            "tap_net": self.tap_net,
            "via_component": self.via_component,
            "via_value": self.via_value,
            "terminal_endpoint": self.terminal_endpoint,
            "copper_nets": list(self.copper_nets),
            "endpoints": [ep.to_dict() for ep in self.endpoints],
        }


@dataclass(frozen=True)
class DiffPairMember:
    """Differential pair polarity & completeness record inside an interface group."""

    pair_name: str
    pos_signal: str
    neg_signal: str
    pos_net: str
    neg_net: str
    pos_copper_nets: tuple[str, ...] = ()
    neg_copper_nets: tuple[str, ...] = ()
    is_complete: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "pair_name": self.pair_name,
            "pos_signal": self.pos_signal,
            "neg_signal": self.neg_signal,
            "pos_net": self.pos_net,
            "neg_net": self.neg_net,
            "pos_copper_nets": list(self.pos_copper_nets),
            "neg_copper_nets": list(self.neg_copper_nets),
            "is_complete": self.is_complete,
        }


@dataclass(frozen=True)
class SignalPathSpec:
    """Single logical signal path between source and sink with separate series copper segments & branches."""

    signal_role: str
    root_net: str
    copper_nets: tuple[str, ...]
    source_endpoint: PinEndpoint
    sink_endpoint: PinEndpoint
    series_elements: tuple[SeriesElement, ...] = ()
    branches: tuple[SignalBranch, ...] = ()
    is_diff: bool = False
    diff_polarity: str | None = None  # "P" | "N" | None
    diff_stem: str | None = None
    diff_mate_net: str | None = None
    portals: tuple[dict[str, Any], ...] = ()

    @property
    def is_series_bridged(self) -> bool:
        return bool(self.series_elements)

    def to_dict(self) -> dict[str, Any]:
        return {
            "signal_role": self.signal_role,
            "root_net": self.root_net,
            "copper_nets": list(self.copper_nets),
            "is_series_bridged": self.is_series_bridged,
            "source_endpoint": self.source_endpoint.to_dict(),
            "sink_endpoint": self.sink_endpoint.to_dict(),
            "series_elements": [se.to_dict() for se in self.series_elements],
            "branches": [br.to_dict() for br in self.branches],
            "is_diff": self.is_diff,
            "diff_polarity": self.diff_polarity,
            "diff_stem": self.diff_stem,
            "diff_mate_net": self.diff_mate_net,
            "portals": [dict(p) for p in self.portals],
        }


@dataclass(frozen=True)
class InterfaceGroupSpec:
    """Structured interface routing/timing topology contract consumed by `river_router` and `pcb_router`."""

    name: str
    interface_type: str  # "EMMC" | "LPDDR4X" | "LPDDR5" | "RGMII" | "PCIE" | "HDMI" | "MIPI" | "USB3"
    sub_group: str
    source_ref: str
    sink_ref: str
    routing_group: str
    timing_group: str
    signals: tuple[SignalPathSpec, ...]
    diff_pairs: tuple[DiffPairMember, ...] = ()
    copper_nets: tuple[str, ...] = ()
    allowed_layers: tuple[int, ...] = ()
    preferred_layer_id: int | None = None
    require_reference_plane: bool = True
    reference_plane_families: tuple[str, ...] = ("GND",)
    tuning_margin_mil: float = 0.0
    max_skew_mil: float | None = None
    exit_portals: dict[str, tuple[dict[str, Any], ...]] = field(default_factory=dict)
    expected_roles: tuple[str, ...] = ()
    missing_roles: tuple[str, ...] = ()
    validation_status: str = "PASS"  # "PASS" | "FAIL"
    validation_issues: tuple[TopologyValidationIssue, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def is_valid(self) -> bool:
        return self.validation_status == "PASS" and not any(
            iss.severity == "FAIL" for iss in self.validation_issues
        )

    @property
    def root_nets(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(sig.root_net for sig in self.signals if sig.root_net))

    @property
    def all_copper_nets(self) -> tuple[str, ...]:
        if self.copper_nets:
            return self.copper_nets
        ordered: list[str] = []
        for sig in self.signals:
            for cn in sig.copper_nets:
                if cn and cn not in ordered:
                    ordered.append(cn)
        return tuple(ordered)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "interface_type": self.interface_type,
            "sub_group": self.sub_group,
            "source_ref": self.source_ref,
            "sink_ref": self.sink_ref,
            "routing_group": self.routing_group,
            "timing_group": self.timing_group,
            "signal_count": len(self.signals),
            "copper_net_count": len(self.all_copper_nets),
            "copper_nets": list(self.all_copper_nets),
            "signals": [s.to_dict() for s in self.signals],
            "diff_pairs": [dp.to_dict() for dp in self.diff_pairs],
            "allowed_layers": list(self.allowed_layers),
            "preferred_layer_id": self.preferred_layer_id,
            "require_reference_plane": self.require_reference_plane,
            "reference_plane_families": list(self.reference_plane_families),
            "tuning_margin_mil": self.tuning_margin_mil,
            "max_skew_mil": self.max_skew_mil,
            "expected_roles": list(self.expected_roles),
            "missing_roles": list(self.missing_roles),
            "validation_status": self.validation_status,
            "validation_issues": [iss.to_dict() for iss in self.validation_issues],
            "metadata": dict(self.metadata),
        }


# ---------------------------------------------------------------------------
# Universal Differential-Pair Polarity Parser (Zero False Positives on RSTN/TXEN)
# ---------------------------------------------------------------------------

# Explicit non-differential active-low / control names ending in N or P
_NON_DIFF_SUFFIX_RE = re.compile(
    r"(?:RSTN|RESETN|RESET_N|CS\d*N|CE\d*N|TXEN|RXEN|PWREN|EN|PDN|CLKREQN|PERSTN|WAKEN|"
    r"INTN|IRQN|WP_N|HOLD_N|OE_N|WE_N|RD_N|WR_N|CLK_PIN|CLKOUT|CLKIN|MCLKIN|STRB|STROBE|CMD|DM\d+|DMI\d+)$",
    re.IGNORECASE,
)

# 1) Plus/minus suffix: e.g. HDMI0_EARC+ / HDMI0_EARC-
_DIFF_PLUS_MINUS_RE = re.compile(r"^(.+?)([+\-])$")

# 2) Sub-channel suffix after differential token: e.g. DDR_CH0_DQS0P_A, DDR_CH0_WCK1N_D, DDR_CH0_RDQS0_t_A, LPDDR4_CH0_CK_A / CKB_A
_DIFF_DDR_SUBCH_PN_RE = re.compile(
    r"^(.+?(?:RDQS\d*|DQS\d*|WCK\d*|CLK\d*|CK\d*))(_?[PN])(_[A-D])$",
    re.IGNORECASE,
)
_DIFF_DDR_SUBCH_TC_RE = re.compile(
    r"^(.+?(?:RDQS\d*|DQS\d*|WCK\d*|CLK\d*|CK\d*))_([TC])(_[A-D])$",
    re.IGNORECASE,
)
_DIFF_DDR_SUBCH_CKB_RE = re.compile(
    r"^(.+?_)CK(B?)(_[A-D])$",
    re.IGNORECASE,
)
_DIFF_DDR_CKB_END_RE = re.compile(
    r"^(.+?_)CK(B?)$",
    re.IGNORECASE,
)

# 3) Explicit underscore polarity at end: _P/_N, _DP/_DN/_DM, _T/_C (on diff-capable stems)
_DIFF_UNDERSCORE_PN_RE = re.compile(r"^(.+?)_(P|N|DP|DN|DM)$", re.IGNORECASE)
_DIFF_UNDERSCORE_TC_RE = re.compile(
    r"^(.+?(?:RDQS\d*|DQS\d*|WCK\d*|CLK\d*|CK\d*|TX\d*|RX\d*|D\d+|LANE\d+))_(T|C)$",
    re.IGNORECASE,
)

# 4) Compact P/N suffix attached to known diff tokens (optionally followed by _PORT / _CON / _AC / _C / _R)
_DIFF_COMPACT_PN_RE = re.compile(
    r"^(.+?(?:RDQS\d*|DQS\d*|WCK\d*|CLK\d*|CK\d*|SSTX\d*|SSRX\d*|TX\d*|RX\d*|D\d+|LANE\d+|SBD|TMDS\d*|DIFF\d*))([PN])((?:_PORT|_CON|_CONN|_AC|_PHY|_SOC)?)$",
    re.IGNORECASE,
)

# 5) USB2 DP/DM at end without underscore after token (e.g. USB_DP / USB_DM already matched by #3, also USBDP/USBDM)
_DIFF_USB_DPDM_RE = re.compile(r"^(.+?(?:USB\d*|OTG|HOST|DEV|HUB\d*))(DP|DM|DN)$", re.IGNORECASE)


def parse_diff_pair_identity(net_name: str) -> tuple[str, str] | None:
    """Return `(canonical_pair_stem, 'P' | 'N')` for a differential net, or `None` if single-ended.

    Carefully avoids false positives on active-low/control nets (`RSTN`, `TXEN`, `PERSTN`, `PDN`, `CLK_PIN`, etc.)
    while accurately handling LPDDR4X (`DQS1P_B`/`DQS1N_B`, `CK_A`/`CKB_A`), LPDDR5 (`WCK0P_A`, `RDQS0_t`),
    PCIe, HDMI (`TX0P_PORT`, `EARC+/-`), MIPI, and USB3 (`SSTX_P`, `OTG_DP/DM`).
    """
    raw = (net_name or "").strip()
    if not raw or raw.startswith("$"):
        return None
    u = raw.upper()

    # Guard against active-low / control names unless explicitly ending with '+' or '-'
    if _NON_DIFF_SUFFIX_RE.search(u):
        # Exception: explicit _P / _N on a token like RESET_N is active-low, NOT diff pair!
        if not u.endswith("+"):
            return None

    m_pm = _DIFF_PLUS_MINUS_RE.match(u)
    if m_pm:
        return m_pm.group(1), ("P" if m_pm.group(2) == "+" else "N")

    m_sub_pn = _DIFF_DDR_SUBCH_PN_RE.match(u)
    if m_sub_pn:
        pol = "P" if m_sub_pn.group(2).endswith("P") else "N"
        return f"{m_sub_pn.group(1)}{m_sub_pn.group(3)}", pol

    m_sub_tc = _DIFF_DDR_SUBCH_TC_RE.match(u)
    if m_sub_tc:
        pol = "P" if m_sub_tc.group(2) == "T" else "N"
        return f"{m_sub_tc.group(1)}{m_sub_tc.group(3)}", pol

    m_sub_ckb = _DIFF_DDR_SUBCH_CKB_RE.match(u)
    if m_sub_ckb:
        pol = "N" if m_sub_ckb.group(2) == "B" else "P"
        return f"{m_sub_ckb.group(1)}CK{m_sub_ckb.group(3)}", pol

    m_us = _DIFF_UNDERSCORE_PN_RE.match(u)
    if m_us:
        stem, suf = m_us.group(1), m_us.group(2)
        if suf in {"P", "N"}:
            # Exclude obvious single-ended active-low reset/cs/enable nets (e.g., LPDDR4_CH0_RESET_N, SYS_RST_N)
            if suf == "N" and re.search(r"(?:^|_)(?:RST|RESET|CS\d*|CE\d*|EN|INT|IRQ|WP|OE|WE|PD|WAKE|REQ|PERST|PWR|SHDN|FAULT|ALERT|BUSY)$", stem):
                return None
            return stem, suf
        if suf == "DP":
            return f"{stem}_D", "P"
        if suf in {"DN", "DM"}:
            return f"{stem}_D", "N"

    m_tc = _DIFF_UNDERSCORE_TC_RE.match(u)
    if m_tc:
        return m_tc.group(1), ("P" if m_tc.group(2) == "T" else "N")

    m_cmp = _DIFF_COMPACT_PN_RE.match(u)
    if m_cmp:
        return f"{m_cmp.group(1)}{m_cmp.group(3)}", m_cmp.group(2)

    m_usb = _DIFF_USB_DPDM_RE.match(u)
    if m_usb:
        return f"{m_usb.group(1)}_D", ("P" if m_usb.group(2) == "DP" else "N")

    m_ckb = _DIFF_DDR_CKB_END_RE.match(u)
    if m_ckb and any(k in u for k in ("DDR", "LPDDR", "SDRAM", "MEM")):
        pol = "N" if m_ckb.group(2) == "B" else "P"
        return f"{m_ckb.group(1)}CK", pol

    return None


def find_diff_pair_map(nets: Sequence[str]) -> tuple[dict[str, tuple[str | None, str | None]], list[dict[str, Any]]]:
    """Group differential nets by canonical stem and report any unpaired (half-pair) violations."""
    buckets: dict[str, dict[str, list[str]]] = collections.defaultdict(lambda: {"P": [], "N": []})
    for net in nets:
        ident = parse_diff_pair_identity(net)
        if ident is None:
            continue
        stem, pol = ident
        if net not in buckets[stem][pol]:
            buckets[stem][pol].append(net)

    pairs: dict[str, tuple[str | None, str | None]] = {}
    half_violations: list[dict[str, Any]] = []
    for stem, sides in sorted(buckets.items()):
        p_net = sides["P"][0] if sides["P"] else None
        n_net = sides["N"][0] if sides["N"] else None
        pairs[stem] = (p_net, n_net)
        if (p_net is None) != (n_net is None):
            present = p_net or n_net or ""
            missing_pol = "P" if p_net is None else "N"
            expected_mate = f"{stem}_{missing_pol}"
            half_violations.append(
                {
                    "stem": stem,
                    "present_net": present,
                    "present_polarity": "P" if p_net is not None else "N",
                    "missing_polarity": missing_pol,
                    "expected_mate": expected_mate,
                }
            )
    return pairs, half_violations


# ---------------------------------------------------------------------------
# General Component-Pair Graph Traversal (Series Passives + Branches)
# ---------------------------------------------------------------------------

_GND_NET_RE = re.compile(r"(?:^|_)(?:GND|AGND|DGND|PGND|VSS|VSSA|EARTH)(?:_|$|\d)", re.IGNORECASE)
_PWR_NET_RE = re.compile(r"(?:^|_)(?:VCC|VDD|VBUS|VIN|VSYS|VBAT|VPP|VREF|AVDD|DVDD|IOVDD|3V3|1V8|1V2|0V85|5V|12V|24V)", re.IGNORECASE)


def _classify_rail_kind(net: str, poured_u: set[str]) -> str | None:
    u = (net or "").strip().upper()
    if not u:
        return None
    if _GND_NET_RE.search(u):
        return "GND"
    if _PWR_NET_RE.search(u) or _is_power_or_gnd_net(net, poured_u):
        return "PWR"
    return None


def _classify_two_pin_passive(comp: PcbComponent) -> str | None:
    """Return passive kind for 2-pin passives (`resistor`, `zero_ohm`, `ferrite_bead`, `inductor`, `ac_cap`), else None."""
    if len(comp.pads) != 2:
        return None
    des = comp.designator.strip().upper()
    val = (comp.value or "").strip().upper()
    if des.startswith("R") and not des.startswith(("RN", "RP", "RL")):
        if val in {"0", "0R", "0Ω", "0OHM", "0.0", "0R0"} or re.fullmatch(r"0(?:\.0+)?\s*(?:R|Ω|OHM)?", val):
            return "zero_ohm"
        return "resistor"
    if des.startswith(("FB", "B", "BEAD")):
        return "ferrite_bead"
    if des.startswith("L") and not des.startswith("LED"):
        return "inductor"
    if des.startswith("C") and not des.startswith(("CN", "CON")):
        return "ac_cap"
    return None


def _is_high_ohm_pull_resistor(value: str) -> bool:
    """Return True for high-ohm pull/bias resistors (>= 1k) that should not act as high-speed series bridges."""
    raw = (value or "").strip().upper().replace("Ω", "").replace("OHM", "").strip()
    m = re.match(r"^(\d+(?:\.\d+)?)\s*([KMR])?$", raw)
    if not m:
        return False
    num = float(m.group(1))
    unit = m.group(2) or ""
    if unit == "M":
        return True
    if unit == "K":
        return num >= 1.0
    return num >= 1000.0


def _pad_to_endpoint(ref: str, pad: PcbPad) -> PinEndpoint:
    return PinEndpoint(
        ref=ref,
        pin=str(pad.num),
        net=str(pad.net or ""),
        layer_id=int(pad.layer_id),
        x=float(pad.x),
        y=float(pad.y),
    )


def _normalize_portal_entries(
    net: str,
    portals_by_net: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], ...]:
    """Read-only consumption of `D006` frozen `portals_by_net` / `portals_list_by_net` entries."""
    if not portals_by_net or net not in portals_by_net:
        return ()
    raw = portals_by_net[net]
    if raw is None:
        return ()
    if (
        isinstance(raw, tuple | list)
        and len(raw) == 3
        and isinstance(raw[0], int)
        and isinstance(raw[1], int | float)
    ):
        items: list[Any] = [raw]
    elif isinstance(raw, Mapping) or hasattr(raw, "layer_id"):
        items = [raw]
    elif isinstance(raw, Sequence) and not isinstance(raw, str | bytes):
        items = list(raw)
    else:
        return ()

    out: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, tuple | list) and len(item) == 3:
            out.append({"layer_id": int(item[0]), "x": float(item[1]), "y": float(item[2]), "net": net})
        elif isinstance(item, Mapping):
            entry = dict(item)
            if "portal_xy" in entry and "x" not in entry:
                px, py = entry["portal_xy"]
                entry["x"] = float(px)
                entry["y"] = float(py)
            entry.setdefault("net", net)
            out.append(entry)
        elif hasattr(item, "layer_id"):
            px, py = getattr(item, "portal_xy", (getattr(item, "x", 0.0), getattr(item, "y", 0.0)))
            out.append(
                {
                    "layer_id": int(item.layer_id),
                    "x": float(px),
                    "y": float(py),
                    "exit_edge": getattr(item, "exit_edge", None),
                    "order_index": getattr(item, "lane_order", getattr(item, "order_index", None)),
                    "bus_group": getattr(item, "bus_group", None),
                    "bga_ref": getattr(item, "bga_designator", getattr(item, "bga_ref", None)),
                    "ball_num": getattr(item, "ball_num", None),
                    "is_diff_leg": getattr(item, "is_diff_leg", None),
                    "diff_mate": getattr(item, "diff_mate", None),
                    "net": net,
                }
            )
    return tuple(out)


def _trace_branches_for_nets(
    pcb: ParsedPcb,
    main_nets: Sequence[str],
    main_refs: set[str],
    net_to_comp_pads: Mapping[str, list[tuple[str, PcbPad]]],
    poured_u: set[str],
) -> tuple[SignalBranch, ...]:
    """Identify shunt/pull/filter/test-point/switch branches off any copper net in `main_nets`."""
    branches: list[SignalBranch] = []
    seen_keys: set[tuple[str, str]] = set()
    main_net_set = set(main_nets)

    for mnet in main_nets:
        for ref, pad in net_to_comp_pads.get(mnet, ()):
            if ref in main_refs:
                continue
            comp = pcb.components.get(ref)
            if comp is None:
                continue
            ref_u = ref.strip().upper()
            if (mnet, ref) in seen_keys:
                continue
            seen_keys.add((mnet, ref))

            if len(comp.pads) == 1 or ref_u.startswith("TP"):
                branches.append(
                    SignalBranch(
                        branch_kind="test_point",
                        tap_net=mnet,
                        via_component=ref,
                        via_value=str(comp.value or ""),
                        terminal_endpoint=f"{ref}.{pad.num}",
                        copper_nets=(mnet,),
                        endpoints=(_pad_to_endpoint(ref, pad),),
                    )
                )
                continue

            if len(comp.pads) == 2:
                other_pad = comp.pads[1] if comp.pads[0] is pad else comp.pads[0]
                other_net = str(other_pad.net or "")
                kind = _classify_two_pin_passive(comp)
                rail = _classify_rail_kind(other_net, poured_u)
                if rail == "PWR":
                    bkind = "pull_up" if kind in {"resistor", "zero_ohm", "ferrite_bead", "inductor"} else "rc_filter"
                    branches.append(
                        SignalBranch(
                            branch_kind=bkind,
                            tap_net=mnet,
                            via_component=ref,
                            via_value=str(comp.value or ""),
                            terminal_endpoint=other_net,
                            copper_nets=(mnet,),
                            endpoints=(_pad_to_endpoint(ref, pad), _pad_to_endpoint(ref, other_pad)),
                        )
                    )
                elif rail == "GND":
                    bkind = "rc_filter" if kind == "ac_cap" else "pull_down"
                    branches.append(
                        SignalBranch(
                            branch_kind=bkind,
                            tap_net=mnet,
                            via_component=ref,
                            via_value=str(comp.value or ""),
                            terminal_endpoint=other_net,
                            copper_nets=(mnet,),
                            endpoints=(_pad_to_endpoint(ref, pad), _pad_to_endpoint(ref, other_pad)),
                        )
                    )
                elif other_net and other_net not in main_net_set:
                    # Follow 1 hop on the branch side to identify terminal component (e.g., SW3.1 / TP / J*)
                    term_ep: str | None = None
                    term_eps: list[PinEndpoint] = [_pad_to_endpoint(ref, pad), _pad_to_endpoint(ref, other_pad)]
                    for t_ref, t_pad in net_to_comp_pads.get(other_net, ()):
                        if t_ref == ref or t_ref in main_refs:
                            continue
                        term_ep = f"{t_ref}.{t_pad.num}"
                        term_eps.append(_pad_to_endpoint(t_ref, t_pad))
                        break
                    bkind = "switch_stub" if term_ep and term_ep.upper().startswith(("SW", "KEY", "K", "J", "TP")) else "tap"
                    branches.append(
                        SignalBranch(
                            branch_kind=bkind,
                            tap_net=mnet,
                            via_component=ref,
                            via_value=str(comp.value or ""),
                            terminal_endpoint=term_ep or other_net,
                            copper_nets=(mnet, other_net),
                            endpoints=tuple(term_eps),
                        )
                    )
            else:
                branches.append(
                    SignalBranch(
                        branch_kind="tap",
                        tap_net=mnet,
                        via_component=ref,
                        via_value=str(comp.value or ""),
                        terminal_endpoint=f"{ref}.{pad.num}",
                        copper_nets=(mnet,),
                        endpoints=(_pad_to_endpoint(ref, pad),),
                    )
                )
    return tuple(branches)


def trace_component_pair_signals(
    pcb: ParsedPcb,
    source_ref: str,
    sink_ref: str,
    *,
    allow_series_caps: bool = False,
    max_series_hops: int = 2,
    portals_by_net: Mapping[str, Any] | None = None,
) -> list[SignalPathSpec]:
    """Trace all direct and series-bridged non-power/GND signal paths between `source_ref` and `sink_ref`.

    Strictly keeps pre-series and post-series copper nets separate in `SignalPathSpec.copper_nets`
    and separates pull-up/pull-down/RC/switch stubs into `SignalPathSpec.branches`.
    """
    src_comp = pcb.components.get(source_ref)
    snk_comp = pcb.components.get(sink_ref)
    if src_comp is None or snk_comp is None:
        return []

    poured_u = {pr.net.strip().upper() for pr in pcb.pours if pr.net}
    net_to_comp_pads: dict[str, list[tuple[str, PcbPad]]] = collections.defaultdict(list)
    for des, comp in pcb.components.items():
        for p in comp.pads:
            if p.net:
                net_to_comp_pads[p.net].append((des, p))

    snk_pads_by_net: dict[str, list[PcbPad]] = collections.defaultdict(list)
    for p in snk_comp.pads:
        if p.net and _classify_rail_kind(p.net, poured_u) is None:
            snk_pads_by_net[p.net].append(p)

    # Pre-index eligible 2-pin series bridges
    series_adj: dict[str, list[tuple[PcbComponent, PcbPad, PcbPad, str]]] = collections.defaultdict(list)
    for des, comp in pcb.components.items():
        if des in {source_ref, sink_ref}:
            continue
        pkind = _classify_two_pin_passive(comp)
        if pkind is None:
            continue
        if pkind == "ac_cap" and not allow_series_caps:
            continue
        if pkind == "resistor" and _is_high_ohm_pull_resistor(comp.value):
            continue
        p0, p1 = comp.pads[0], comp.pads[1]
        n0, n1 = str(p0.net or ""), str(p1.net or "")
        if not n0 or not n1 or n0 == n1:
            continue
        if _classify_rail_kind(n0, poured_u) is not None or _classify_rail_kind(n1, poured_u) is not None:
            continue
        series_adj[n0].append((comp, p0, p1, pkind))
        series_adj[n1].append((comp, p1, p0, pkind))

    paths: list[SignalPathSpec] = []
    used_sink_pins: set[str] = set()

    for sp in src_comp.pads:
        snet = str(sp.net or "")
        if not snet or _classify_rail_kind(snet, poured_u) is not None:
            continue

        # 1) Direct connection (0 series hops)
        if snet in snk_pads_by_net:
            tp = min(snk_pads_by_net[snet], key=lambda p: math.hypot(p.x - sp.x, p.y - sp.y))
            if tp.num in used_sink_pins:
                continue
            used_sink_pins.add(tp.num)
            branches = _trace_branches_for_nets(pcb, (snet,), {source_ref, sink_ref}, net_to_comp_pads, poured_u)
            portals = _normalize_portal_entries(snet, portals_by_net)
            paths.append(
                SignalPathSpec(
                    signal_role=snet,
                    root_net=snet,
                    copper_nets=(snet,),
                    source_endpoint=_pad_to_endpoint(source_ref, sp),
                    sink_endpoint=_pad_to_endpoint(sink_ref, tp),
                    series_elements=(),
                    branches=branches,
                    portals=portals,
                )
            )
            continue

        # 2) BFS up to `max_series_hops` through eligible 2-pin series elements
        queue: collections.deque[tuple[str, tuple[str, ...], tuple[SeriesElement, ...]]] = collections.deque(
            [(snet, (snet,), ())]
        )
        visited_nets: set[str] = {snet}
        found: tuple[PcbPad, tuple[str, ...], tuple[SeriesElement, ...]] | None = None
        while queue and found is None:
            cur_net, cur_nets, cur_elems = queue.popleft()
            if len(cur_elems) >= max_series_hops:
                continue
            for scomp, pin_in, pin_out, pkind in series_adj.get(cur_net, ()):
                nxt_net = str(pin_out.net or "")
                if not nxt_net or nxt_net in visited_nets:
                    continue
                se = SeriesElement(
                    ref=scomp.designator,
                    kind=pkind,
                    value=str(scomp.value or ""),
                    footprint=str(scomp.footprint_name or ""),
                    entry_pin=str(pin_in.num),
                    entry_net=cur_net,
                    exit_pin=str(pin_out.num),
                    exit_net=nxt_net,
                    x=float(scomp.x),
                    y=float(scomp.y),
                )
                nxt_nets = (*cur_nets, nxt_net)
                nxt_elems = (*cur_elems, se)
                if nxt_net in snk_pads_by_net:
                    tp = min(snk_pads_by_net[nxt_net], key=lambda p: math.hypot(p.x - sp.x, p.y - sp.y))
                    if tp.num not in used_sink_pins:
                        found = (tp, nxt_nets, nxt_elems)
                        break
                visited_nets.add(nxt_net)
                queue.append((nxt_net, nxt_nets, nxt_elems))

        if found is not None:
            tp, cn_tuple, se_tuple = found
            used_sink_pins.add(tp.num)
            main_refs = {source_ref, sink_ref, *(se.ref for se in se_tuple)}
            branches = _trace_branches_for_nets(pcb, cn_tuple, main_refs, net_to_comp_pads, poured_u)
            # Prefer a meaningful (non-anonymous `$...`) net name as root display role if one side is anonymous
            meaningful = [n for n in cn_tuple if not n.startswith("$")]
            role_label = meaningful[0] if meaningful else cn_tuple[0]
            all_portals: list[dict[str, Any]] = []
            for cn in cn_tuple:
                all_portals.extend(_normalize_portal_entries(cn, portals_by_net))
            paths.append(
                SignalPathSpec(
                    signal_role=role_label,
                    root_net=cn_tuple[0],
                    copper_nets=cn_tuple,
                    source_endpoint=_pad_to_endpoint(source_ref, sp),
                    sink_endpoint=_pad_to_endpoint(sink_ref, tp),
                    series_elements=se_tuple,
                    branches=branches,
                    portals=tuple(all_portals),
                )
            )

    return paths


# ---------------------------------------------------------------------------
# Diff-Pair Annotation & Hard Validation Engine
# ---------------------------------------------------------------------------


def _annotate_and_extract_diff_pairs(
    signals: Sequence[SignalPathSpec],
    *,
    expected_diff_roles: Sequence[tuple[str, str, str]] = (),
) -> tuple[tuple[SignalPathSpec, ...], tuple[DiffPairMember, ...], list[TopologyValidationIssue]]:
    """Annotate P/N differential polarity on `signals` and detect any half-pair violations."""
    by_stem: dict[str, dict[str, list[SignalPathSpec]]] = collections.defaultdict(lambda: {"P": [], "N": []})
    sig_ident: dict[int, tuple[str, str]] = {}

    for idx, sig in enumerate(signals):
        # Check meaningful copper net first (handles series-bridged diff signals where one side is `$...`)
        ident: tuple[str, str] | None = None
        for cand_name in (sig.signal_role, sig.root_net, *sig.copper_nets):
            ident = parse_diff_pair_identity(cand_name)
            if ident is not None:
                break
        if ident is not None:
            sig_ident[idx] = ident
            by_stem[ident[0]][ident[1]].append(sig)

    diff_pairs: list[DiffPairMember] = []
    issues: list[TopologyValidationIssue] = []
    mate_by_root: dict[str, str] = {}

    for stem, sides in sorted(by_stem.items()):
        p_sig = sides["P"][0] if sides["P"] else None
        n_sig = sides["N"][0] if sides["N"] else None
        is_complete = p_sig is not None and n_sig is not None
        if is_complete:
            assert p_sig is not None and n_sig is not None
            mate_by_root[p_sig.root_net] = n_sig.root_net
            mate_by_root[n_sig.root_net] = p_sig.root_net
        else:
            present_sig = p_sig or n_sig
            missing_pol = "P" if p_sig is None else "N"
            expected_mate = f"{stem}_{missing_pol}"
            issues.append(
                TopologyValidationIssue(
                    code="HALF_DIFF_PAIR",
                    severity="FAIL",
                    interface_name="",
                    group_name="",
                    message=(
                        f"Incomplete differential pair {stem!r}: present={present_sig.root_net if present_sig else None!r}, "
                        f"missing {missing_pol} leg ({expected_mate!r})."
                    ),
                    missing_members=(expected_mate,),
                    present_members=((present_sig.root_net,) if present_sig else ()),
                    blocker="incomplete_diff_pair",
                    suggested_action="Restore missing differential mate before routing or remove lone leg.",
                )
            )
        diff_pairs.append(
            DiffPairMember(
                pair_name=stem,
                pos_signal=(p_sig.signal_role if p_sig else f"{stem}_P"),
                neg_signal=(n_sig.signal_role if n_sig else f"{stem}_N"),
                pos_net=(p_sig.root_net if p_sig else ""),
                neg_net=(n_sig.root_net if n_sig else ""),
                pos_copper_nets=(p_sig.copper_nets if p_sig else ()),
                neg_copper_nets=(n_sig.copper_nets if n_sig else ()),
                is_complete=is_complete,
            )
        )

    # Also enforce explicitly expected role-level diff pairs (e.g., DQS0_P/DQS0_N, WCK0_T/WCK0_C, CK_T/CK_C)
    role_map = {sig.signal_role: sig for sig in signals}
    seen_pair_nets = {(dp.pos_net, dp.neg_net) for dp in diff_pairs}
    for pair_name, pos_role, neg_role in expected_diff_roles:
        p_sig = role_map.get(pos_role)
        n_sig = role_map.get(neg_role)
        if p_sig is None and n_sig is None:
            continue
        key = (p_sig.root_net if p_sig else "", n_sig.root_net if n_sig else "")
        if key in seen_pair_nets:
            continue
        seen_pair_nets.add(key)
        is_complete = p_sig is not None and n_sig is not None
        if is_complete:
            assert p_sig is not None and n_sig is not None
            mate_by_root[p_sig.root_net] = n_sig.root_net
            mate_by_root[n_sig.root_net] = p_sig.root_net
        else:
            missing_role = pos_role if p_sig is None else neg_role
            present_sig = p_sig or n_sig
            issues.append(
                TopologyValidationIssue(
                    code="HALF_DIFF_PAIR",
                    severity="FAIL",
                    interface_name="",
                    group_name="",
                    message=(
                        f"Incomplete expected differential pair {pair_name!r}: "
                        f"present={present_sig.root_net if present_sig else None!r}, missing role {missing_role!r}."
                    ),
                    missing_members=(missing_role,),
                    present_members=((present_sig.root_net,) if present_sig else ()),
                    blocker="incomplete_diff_pair",
                    suggested_action="Verify schematic/netlist connectivity for both P and N legs.",
                )
            )
        diff_pairs.append(
            DiffPairMember(
                pair_name=pair_name,
                pos_signal=pos_role,
                neg_signal=neg_role,
                pos_net=(p_sig.root_net if p_sig else ""),
                neg_net=(n_sig.root_net if n_sig else ""),
                pos_copper_nets=(p_sig.copper_nets if p_sig else ()),
                neg_copper_nets=(n_sig.copper_nets if n_sig else ()),
                is_complete=is_complete,
            )
        )

    annotated: list[SignalPathSpec] = []
    for idx, sig in enumerate(signals):
        ident = sig_ident.get(idx)
        if ident is not None:
            annotated.append(
                replace(
                    sig,
                    is_diff=True,
                    diff_polarity=ident[1],
                    diff_stem=ident[0],
                    diff_mate_net=mate_by_root.get(sig.root_net),
                )
            )
        elif sig.root_net in mate_by_root:
            pol = "P" if any(dp.pos_net == sig.root_net for dp in diff_pairs) else "N"
            stem = next(
                (dp.pair_name for dp in diff_pairs if sig.root_net in {dp.pos_net, dp.neg_net}),
                sig.signal_role,
            )
            annotated.append(
                replace(
                    sig,
                    is_diff=True,
                    diff_polarity=pol,
                    diff_stem=stem,
                    diff_mate_net=mate_by_root[sig.root_net],
                )
            )
        else:
            annotated.append(sig)

    return tuple(annotated), tuple(diff_pairs), issues


def validate_interface_group(
    group: InterfaceGroupSpec,
    *,
    board_plan: Any | None = None,
    resolved_stackup: ResolvedStackup | None = None,
    pcb: ParsedPcb | None = None,
    strict: bool = False,
) -> InterfaceGroupSpec:
    """Validate completeness, P/N differential pairing, series net separation, and stackup/layer-role compliance.

    When `strict=True`, raises `InterfaceTopologyError` on any `FAIL` issue with exact missing members,
    offending layer IDs, and blocker details.
    """
    issues: list[TopologyValidationIssue] = [
        replace(iss, interface_name=iss.interface_name or group.interface_type, group_name=iss.group_name or group.name)
        for iss in group.validation_issues
    ]
    existing_codes_msgs = {(iss.code, iss.message) for iss in issues}

    def _add(iss: TopologyValidationIssue) -> None:
        k = (iss.code, iss.message)
        if k not in existing_codes_msgs:
            existing_codes_msgs.add(k)
            issues.append(iss)

    # 1) Series net strict separation check
    for sig in group.signals:
        for se in sig.series_elements:
            if not se.entry_net or not se.exit_net or se.entry_net == se.exit_net:
                _add(
                    TopologyValidationIssue(
                        code="SERIES_NET_MERGED",
                        severity="FAIL",
                        interface_name=group.interface_type,
                        group_name=group.name,
                        message=(
                            f"Series element {se.ref} on signal {sig.signal_role!r} has merged/invalid nets "
                            f"({se.entry_net!r} -> {se.exit_net!r}); pre/post series copper nets must stay separate."
                        ),
                        blocker=se.ref,
                        suggested_action="Split pre-series and post-series copper nets at the series component pads.",
                    )
                )

    # 2) Differential pair P/N completeness check
    present_roots = {sig.root_net for sig in group.signals if sig.root_net}
    for dp in group.diff_pairs:
        has_p = bool(dp.pos_net and dp.pos_net in present_roots)
        has_n = bool(dp.neg_net and dp.neg_net in present_roots)
        if not (has_p and has_n):
            missing = tuple(
                m
                for m, ok in ((dp.pos_signal or f"{dp.pair_name}_P", has_p), (dp.neg_signal or f"{dp.pair_name}_N", has_n))
                if not ok
            )
            present = tuple(n for n, ok in ((dp.pos_net, has_p), (dp.neg_net, has_n)) if ok)
            _add(
                TopologyValidationIssue(
                    code="HALF_DIFF_PAIR",
                    severity="FAIL",
                    interface_name=group.interface_type,
                    group_name=group.name,
                    message=(
                        f"Group {group.name!r} ({group.interface_type}) has incomplete diff pair {dp.pair_name!r}: "
                        f"present={list(present)}, missing={list(missing)}."
                    ),
                    missing_members=missing,
                    present_members=present,
                    blocker="incomplete_diff_pair",
                    suggested_action="Both P and N legs must be present and routed as an atomic pair.",
                )
            )
    # Also scan signal net names directly for orphaned diff halves not listed in diff_pairs
    _, extra_halfs = find_diff_pair_map([s.signal_role for s in group.signals] + [s.root_net for s in group.signals])
    for hv in extra_halfs:
        if any(iss.code == "HALF_DIFF_PAIR" and hv["present_net"] in iss.present_members for iss in issues):
            continue
        _add(
            TopologyValidationIssue(
                code="HALF_DIFF_PAIR",
                severity="FAIL",
                interface_name=group.interface_type,
                group_name=group.name,
                message=(
                    f"Group {group.name!r} contains lone differential leg {hv['present_net']!r} "
                    f"(missing mate {hv['expected_mate']!r})."
                ),
                missing_members=(hv["expected_mate"],),
                present_members=(hv["present_net"],),
                blocker="incomplete_diff_pair",
                suggested_action="Restore missing differential mate before committing group.",
            )
        )

    # 3) Missing required member check
    present_roles = {sig.signal_role.upper() for sig in group.signals}
    missing_roles = tuple(r for r in group.expected_roles if r.upper() not in present_roles)
    if missing_roles:
        _add(
            TopologyValidationIssue(
                code="MISSING_REQUIRED_MEMBER",
                severity="FAIL",
                interface_name=group.interface_type,
                group_name=group.name,
                message=(
                    f"Group {group.name!r} ({group.interface_type}) is missing required member(s): "
                    f"{list(missing_roles)}."
                ),
                missing_members=missing_roles,
                present_members=tuple(sorted(sig.signal_role for sig in group.signals)),
                blocker="missing_required_members",
                suggested_action="Check schematic/netlist connectivity and component pin mapping before routing.",
            )
        )

    # 4) Stackup & Layer-Role Conflict Check
    stackup: ResolvedStackup | None = resolved_stackup
    if stackup is None and board_plan is not None:
        stackup = getattr(board_plan, "resolved_stackup", None)
    if stackup is None and pcb is not None:
        cu = active_copper_layers(pcb)
        if len(cu) in {2, 4, 6, 8, 10, 12}:
            stackup = resolve_stackup(layers=len(cu))

    routing_layers_arg = None
    plane_layers_arg = None
    if board_plan is not None:
        elig_bp = getattr(board_plan, "eligible_routing_layers", ())
        if elig_bp:
            routing_layers_arg = list(elig_bp)
        elif getattr(board_plan, "routing_layers", ()):
            routing_layers_arg = list(board_plan.routing_layers)
        if getattr(board_plan, "plane_layers", ()):
            plane_layers_arg = list(board_plan.plane_layers)
        elif stackup is not None and getattr(board_plan, "has_explicit_layer_roles", False):
            plane_layers_arg = list(stackup.plane_layer_ids)

    requested_layers: list[int] = list(group.allowed_layers)
    if group.preferred_layer_id is not None and group.preferred_layer_id not in requested_layers:
        requested_layers.insert(0, int(group.preferred_layer_id))

    if stackup is not None and requested_layers:
        effective_planes = (
            set(plane_layers_arg)
            if plane_layers_arg is not None
            else (
                set(stackup.plane_layer_ids) - set(routing_layers_arg)
                if routing_layers_arg is not None
                else set(stackup.plane_layer_ids)
            )
        )
        try:
            resolve_eligible_layers(
                stackup,
                routing_layers=routing_layers_arg,
                plane_layers=plane_layers_arg,
                ref_plane_required=group.require_reference_plane and len(stackup.plane_layer_ids) > 0,
                explicit_layers=requested_layers,
                source_field=f"interface_group[{group.name}].allowed_layers",
            )
        except ValueError as exc:
            # Pinpoint each offending layer with its exact stackup role & layer name
            copper_set = stackup.eda_layer_id_set
            for lid in requested_layers:
                if lid not in copper_set:
                    _add(
                        TopologyValidationIssue(
                            code="ILLEGAL_LAYER_ID",
                            severity="FAIL",
                            interface_name=group.interface_type,
                            group_name=group.name,
                            message=(
                                f"Group {group.name!r} specifies illegal copper layer {lid} "
                                f"not in stackup {stackup.code!r} ({list(stackup.eda_layer_ids)})."
                            ),
                            layer_id=lid,
                            blocker=f"illegal_layer_{lid}",
                            suggested_action=f"Select from eligible signal layers {list(stackup.signal_layer_ids)}.",
                        )
                    )
                elif lid in effective_planes:
                    layer_obj = stackup.get_layer_by_eda_id(lid)
                    _add(
                        TopologyValidationIssue(
                            code="LAYER_ROLE_CONFLICT",
                            severity="FAIL",
                            interface_name=group.interface_type,
                            group_name=group.name,
                            message=(
                                f"Group {group.name!r} requested layer {lid} ({layer_obj.name}), "
                                f"which is assigned as a PLANE layer in {stackup.code!r}: {exc}"
                            ),
                            layer_id=lid,
                            blocker=f"PLANE:{layer_obj.name}(L{lid})",
                            suggested_action=(
                                f"Reassign group {group.name!r} to an eligible signal layer "
                                f"({list(routing_layers_arg or stackup.signal_layer_ids)})."
                            ),
                        )
                    )
                else:
                    layer_obj = stackup.get_layer_by_eda_id(lid)
                    code = (
                        "NO_REFERENCE_PLANE"
                        if group.require_reference_plane and not layer_obj.reference_layers
                        else "LAYER_ROLE_CONFLICT"
                    )
                    _add(
                        TopologyValidationIssue(
                            code=code,
                            severity="FAIL",
                            interface_name=group.interface_type,
                            group_name=group.name,
                            message=f"Group {group.name!r} layer {lid} ({layer_obj.name}) rejected: {exc}",
                            layer_id=lid,
                            blocker=f"{layer_obj.role}:{layer_obj.name}(L{lid})",
                            suggested_action=(
                                f"Use an eligible signal layer with reference plane from "
                                f"{list(routing_layers_arg or stackup.signal_layer_ids)}."
                            ),
                        )
                    )

    status = "FAIL" if any(iss.severity == "FAIL" for iss in issues) else "PASS"
    updated = replace(
        group,
        missing_roles=missing_roles,
        validation_status=status,
        validation_issues=tuple(issues),
    )
    if strict and status == "FAIL":
        summary = "; ".join(iss.message for iss in issues if iss.severity == "FAIL")
        raise InterfaceTopologyError(
            f"Interface topology validation failed for {group.name!r}: {summary}",
            issues=tuple(iss for iss in issues if iss.severity == "FAIL"),
        )
    return updated


# ---------------------------------------------------------------------------
# Interface-Specific Builders (eMMC, LPDDR4X, LPDDR5 [Independent!], RGMII, PCIe, HDMI, MIPI, USB3)
# ---------------------------------------------------------------------------

_EMMC_DATA_RE = re.compile(r"(?:^|_)(?:EMMC|MMC\d*|SDMMC\d*)_?D([0-7])(?:$|_|/)", re.IGNORECASE)
_EMMC_CMD_RE = re.compile(r"(?:^|_)(?:EMMC|MMC\d*|SDMMC\d*)_?CMD(?:$|_)", re.IGNORECASE)
_EMMC_CLK_RE = re.compile(r"(?:^|_)(?:EMMC|MMC\d*|SDMMC\d*)_?(?:CLKOUT|CLK_PIN|CLK)(?:$|_)", re.IGNORECASE)
_EMMC_STRB_RE = re.compile(r"(?:^|_)(?:EMMC|MMC\d*|SDMMC\d*)_?(?:DATA_?STROBE|STRB|STROBE|RCLK|DS)(?:$|_)", re.IGNORECASE)
_EMMC_RST_RE = re.compile(r"(?:^|_)(?:EMMC|MMC\d*|SDMMC\d*)_?(?:RSTN|RST|RESETN|RESET_N)(?:$|_)", re.IGNORECASE)

# Standard FBGA-153 eMMC ball mapping fallback (JEDEC MO-276 standard ballout) used ONLY when a net is anonymous (`$...`)
_JEDEC_EMMC_FBGA153_BALL_ROLES: dict[str, str] = {
    "A3": "D0",
    "A4": "D1",
    "A5": "D2",
    "B2": "D3",
    "B3": "D4",
    "B4": "D5",
    "B5": "D6",
    "B6": "D7",
    "M5": "CMD",
    "M6": "CLK",
    "H5": "STROBE",
    "K5": "RST",
}


def _classify_emmc_role(sig: SignalPathSpec, *, sink_pad_count: int) -> str | None:
    for cand in (sig.signal_role, sig.root_net, *sig.copper_nets):
        u = (cand or "").strip().upper()
        if not u or u.startswith("$"):
            continue
        m_d = _EMMC_DATA_RE.search(u)
        if m_d:
            return f"D{m_d.group(1)}"
        if _EMMC_CMD_RE.search(u):
            return "CMD"
        if _EMMC_CLK_RE.search(u):
            return "CLK"
        if _EMMC_STRB_RE.search(u):
            return "STROBE"
        if _EMMC_RST_RE.search(u):
            return "RST"
    # JEDEC FBGA-153/169 physical ball fallback when both sides have anonymous `$...` net names
    if 148 <= sink_pad_count <= 172:
        ball = sig.sink_endpoint.pin.strip().upper()
        if ball in _JEDEC_EMMC_FBGA153_BALL_ROLES:
            return _JEDEC_EMMC_FBGA153_BALL_ROLES[ball]
    return None


def _build_emmc_groups(
    pcb: ParsedPcb,
    *,
    allowed_layers: tuple[int, ...] = (),
    portals_by_net: Mapping[str, Any] | None = None,
) -> list[InterfaceGroupSpec]:
    """Discover and build complete eMMC interface groups (D0..D7, CMD, series CLK, STROBE + branches, RST)."""
    groups: list[InterfaceGroupSpec] = []
    # Find candidate (host, emmc) component pairs sharing eMMC nets or FBGA-153/169 storage packages
    comp_emmc_nets: dict[str, set[str]] = collections.defaultdict(set)
    for des, comp in pcb.components.items():
        if len(comp.pads) < 12:
            continue
        for p in comp.pads:
            if p.net and ("EMMC" in p.net.upper() or re.match(r"^MMC\d*_(?:D[0-7]|CMD|CLK|STRB|RST)", p.net.upper())):
                comp_emmc_nets[des].add(p.net)

    cand_comps = [des for des, nets in comp_emmc_nets.items() if len(nets) >= 4]
    if len(cand_comps) < 2:
        return []

    # Pair largest-pin host controller with storage device(s)
    cand_comps.sort(key=lambda d: -len(pcb.components[d].pads))
    host_ref = cand_comps[0]
    for sink_ref in cand_comps[1:]:
        sink_comp = pcb.components[sink_ref]
        raw_paths = trace_component_pair_signals(
            pcb, host_ref, sink_ref, allow_series_caps=False, max_series_hops=2, portals_by_net=portals_by_net
        )
        emmc_sigs: list[SignalPathSpec] = []
        seen_roles: set[str] = set()
        for sp in raw_paths:
            role = _classify_emmc_role(sp, sink_pad_count=len(sink_comp.pads))
            if role is None or role in seen_roles:
                continue
            seen_roles.add(role)
            emmc_sigs.append(replace(sp, signal_role=role))

        if not emmc_sigs:
            continue

        role_order = {f"D{i}": i for i in range(8)}
        role_order.update({"CMD": 8, "CLK": 9, "STROBE": 10, "RST": 11})
        emmc_sigs.sort(key=lambda s: (role_order.get(s.signal_role, 99), s.signal_role))

        expected = ("D0", "D1", "D2", "D3", "D4", "D5", "D6", "D7", "CMD", "CLK")
        if "STROBE" in seen_roles:
            expected = (*expected, "STROBE")

        copper_nets: list[str] = []
        exit_portals: dict[str, tuple[dict[str, Any], ...]] = {}
        for s in emmc_sigs:
            for cn in s.copper_nets:
                if cn not in copper_nets:
                    copper_nets.append(cn)
            if s.portals:
                exit_portals[s.root_net] = s.portals

        groups.append(
            InterfaceGroupSpec(
                name=f"EMMC_{host_ref}_{sink_ref}",
                interface_type="EMMC",
                sub_group="FULL",
                source_ref=host_ref,
                sink_ref=sink_ref,
                routing_group=f"EMMC_{host_ref}_{sink_ref}_BUS",
                timing_group=f"EMMC_{host_ref}_{sink_ref}_HS400_TIMING",
                signals=tuple(emmc_sigs),
                diff_pairs=(),
                copper_nets=tuple(copper_nets),
                allowed_layers=allowed_layers,
                require_reference_plane=True,
                reference_plane_families=("GND",),
                tuning_margin_mil=25.0,
                max_skew_mil=20.0,
                exit_portals=exit_portals,
                expected_roles=expected,
                metadata={
                    "sink_pad_count": len(sink_comp.pads),
                    "sink_footprint": sink_comp.footprint_name,
                    "has_series_clk": any(s.signal_role == "CLK" and s.is_series_bridged for s in emmc_sigs),
                    "has_strobe": "STROBE" in seen_roles,
                    "has_rst": "RST" in seen_roles,
                },
            )
        )
    return groups


# ---------------------------------------------------------------------------
# Independent LPDDR4X (200-ball) vs LPDDR5 (315-ball) Modeling
# ---------------------------------------------------------------------------

_DDR_SUBCH_END_RE = re.compile(r"_([A-D])$", re.IGNORECASE)
_DDR_SUBCH_MID_RE = re.compile(r"(?:^|_)(?:DQ|DQS|RDQS|WCK|DM|DMI|CA|CK|CLK|CS|CKE)([A-D])\d", re.IGNORECASE)
_DDR_CH_RE = re.compile(r"(?:^|_)(CH\d+)(?:_|$)", re.IGNORECASE)

# LPDDR4X & LPDDR5 signal-role matchers (kept explicit and distinct!)
_DDR_DQ_RE = re.compile(r"(?:^|_)DQ[A-D]?(\d+)(?:_|$)", re.IGNORECASE)
_DDR_DM_RE = re.compile(r"(?:^|_)(?:DMI|DM)[A-D]?([01])(?:_|$)", re.IGNORECASE)
_DDR_RDQS_RE = re.compile(r"(?:^|_)(?:RDQS|DQS)[A-D]?([01])(?:_?([PNTC]))?(?:_|$)", re.IGNORECASE)
_DDR_WCK_RE = re.compile(r"(?:^|_)WCK[A-D]?([01])(?:_?([PNTC]))?(?:_|$)", re.IGNORECASE)
_DDR_CA_RE = re.compile(r"(?:^|_)(?:CA|A)[A-D]?([0-6])(?:_|$)", re.IGNORECASE)
_DDR_CK_RE = re.compile(r"(?:^|_)(?:CLK|CK)(B|_?[PNTC])?(?:_|$)", re.IGNORECASE)
_DDR_LP5_CS_RE = re.compile(r"(?:^|/|_)LP5_CS([01])(?:_|$)|(?:^|_)CS([01])(?:_|$)", re.IGNORECASE)
_DDR_LP4_CKE_RE = re.compile(r"(?:^|_)CKE([01])(?:_|$)", re.IGNORECASE)
_DDR_LP4_CS_RE = re.compile(r"(?:^|_)CS([01])(?:_|$)", re.IGNORECASE)
_DDR_RST_RE = re.compile(r"(?:^|_)(?:RESET_?N|RESET|RSTN)(?:_|$)", re.IGNORECASE)


def detect_ddr_memory_generation(comp: PcbComponent, signal_nets: Sequence[str]) -> str | None:
    """Independently classify a memory IC as `'LPDDR5'`, `'LPDDR4X'`, or `None`.

    Uses physical package facts (315-ball vs 200-ball, footprint/MPN) AND electrical signal facts
    (presence of WCK write clocks / 7-bit CA0..A6 / RDQS vs 6-bit CA0..A5 without WCK).
    NEVER falls back to LPDDR4X grouping when LPDDR5 facts are present!
    """
    fp_mpn = f"{comp.footprint_name} {comp.mpn} {comp.value}".upper()
    pad_cnt = len(comp.pads)
    nets_u = [n.upper() for n in signal_nets if n]

    has_wck = any(_DDR_WCK_RE.search(u) for u in nets_u)
    has_rdqs = any("RDQS" in u for u in nets_u)
    has_ca6 = any(re.search(r"(?:^|_)(?:CA|A)6(?:_|$)", u) for u in nets_u)
    has_lp5_token = ("LPDDR5" in fp_mpn or "LP5" in fp_mpn) or any("LP5_" in u for u in nets_u)
    has_lp4_token = ("LPDDR4" in fp_mpn or "MT53D" in fp_mpn) or any("LPDDR4" in u for u in nets_u)
    has_dq = sum(1 for u in nets_u if _DDR_DQ_RE.search(u)) >= 8

    if not has_dq and not (has_lp5_token or has_lp4_token):
        return None

    # Strong LPDDR5 physical/electrical evidence (315-ball OR WCK write clocks OR RDQS/CA6+LP5)
    if (300 <= pad_cnt <= 330) or has_wck or has_rdqs or (has_lp5_token and has_ca6):
        return "LPDDR5"

    # Strong LPDDR4X physical/electrical evidence (200-ball OR explicit LPDDR4 without WCK)
    if (190 <= pad_cnt <= 215) or (has_lp4_token and not has_wck):
        return "LPDDR4X"

    return None


def _extract_ddr_channel_subchannel(net: str) -> tuple[str, str]:
    u = net.strip().upper()
    m_ch = _DDR_CH_RE.search(u)
    ch = m_ch.group(1) if m_ch else "CH0"
    m_end = _DDR_SUBCH_END_RE.search(u)
    if m_end:
        return ch, m_end.group(1)
    m_mid = _DDR_SUBCH_MID_RE.search(u)
    if m_mid:
        return ch, m_mid.group(1)
    return ch, "A"


def _parse_lpddr5_signal_role(net: str) -> tuple[str, str] | None:
    """Independent LPDDR5 signal classifier -> `(bucket: 'BYTE0'|'BYTE1'|'CA_CK'|'RESET', canonical_role)`.

    Models LPDDR5 natively:
      - BYTE0: DQ0..DQ7, DMI0, RDQS0_T, RDQS0_C, WCK0_T, WCK0_C (13 signals, 2 diff pairs!)
      - BYTE1: DQ8..DQ15, DMI1, RDQS1_T, RDQS1_C, WCK1_T, WCK1_C (13 signals, 2 diff pairs!)
      - CA_CK: CA0..CA6 (7 bits!), CK_T, CK_C, CS0, CS1
    """
    u = net.strip().upper()
    if not u or u.startswith("$"):
        return None
    if _DDR_RST_RE.search(u):
        return "RESET", "RESET_N"

    m_dq = _DDR_DQ_RE.search(u)
    if m_dq:
        bit = int(m_dq.group(1))
        if 0 <= bit <= 7:
            return "BYTE0", f"DQ{bit}"
        if 8 <= bit <= 15:
            return "BYTE1", f"DQ{bit}"
        return None

    m_dm = _DDR_DM_RE.search(u)
    if m_dm:
        b = int(m_dm.group(1))
        return f"BYTE{b}", f"DMI{b}"

    m_wck = _DDR_WCK_RE.search(u)
    if m_wck:
        b = int(m_wck.group(1))
        ident = parse_diff_pair_identity(net)
        pol = ident[1] if ident else (
            "P" if (m_wck.group(2) or "").upper() in {"P", "T"} else "N"
        )
        return f"BYTE{b}", (f"WCK{b}_T" if pol == "P" else f"WCK{b}_C")

    m_rdqs = _DDR_RDQS_RE.search(u)
    if m_rdqs:
        b = int(m_rdqs.group(1))
        ident = parse_diff_pair_identity(net)
        pol = ident[1] if ident else (
            "P" if (m_rdqs.group(2) or "").upper() in {"P", "T"} else "N"
        )
        return f"BYTE{b}", (f"RDQS{b}_T" if pol == "P" else f"RDQS{b}_C")

    m_cs = _DDR_LP5_CS_RE.search(u)
    if m_cs:
        idx = m_cs.group(1) if m_cs.group(1) is not None else m_cs.group(2)
        return "CA_CK", f"CS{idx}"

    m_ck = _DDR_CK_RE.search(u)
    if m_ck and "WCK" not in u:
        ident = parse_diff_pair_identity(net)
        if ident is not None:
            return "CA_CK", ("CK_T" if ident[1] == "P" else "CK_C")

    m_ca = _DDR_CA_RE.search(u)
    if m_ca:
        bit = int(m_ca.group(1))
        return "CA_CK", f"CA{bit}"

    return None


def _parse_lpddr4x_signal_role(net: str) -> tuple[str, str] | None:
    """Independent LPDDR4X signal classifier -> `(bucket: 'BYTE0'|'BYTE1'|'CA_CK'|'RESET', canonical_role)`.

    Models LPDDR4X natively:
      - BYTE0: DQ0..DQ7, DM0, DQS0_P, DQS0_N (11 signals, 1 diff pair)
      - BYTE1: DQ8..DQ15, DM1, DQS1_P, DQS1_N (11 signals, 1 diff pair)
      - CA_CK: CA0..CA5 (6 bits), CK_P, CK_N, CKE0/1, CS0/1
    """
    u = net.strip().upper()
    if not u or u.startswith("$"):
        return None
    if _DDR_WCK_RE.search(u):
        # WCK is strictly an LPDDR5 signal, NEVER folded into LPDDR4X!
        return None
    if _DDR_RST_RE.search(u):
        return "RESET", "RESET_N"

    m_dq = _DDR_DQ_RE.search(u)
    if m_dq:
        bit = int(m_dq.group(1))
        if 0 <= bit <= 7:
            return "BYTE0", f"DQ{bit}"
        if 8 <= bit <= 15:
            return "BYTE1", f"DQ{bit}"
        return None

    m_dm = _DDR_DM_RE.search(u)
    if m_dm:
        b = int(m_dm.group(1))
        return f"BYTE{b}", f"DM{b}"

    m_dqs = _DDR_RDQS_RE.search(u)
    if m_dqs:
        b = int(m_dqs.group(1))
        ident = parse_diff_pair_identity(net)
        pol = ident[1] if ident else (
            "P" if (m_dqs.group(2) or "").upper() in {"P", "T"} else "N"
        )
        return f"BYTE{b}", (f"DQS{b}_P" if pol == "P" else f"DQS{b}_N")

    m_cke = _DDR_LP4_CKE_RE.search(u)
    if m_cke:
        return "CA_CK", f"CKE{m_cke.group(1)}"

    m_cs = _DDR_LP4_CS_RE.search(u)
    if m_cs:
        return "CA_CK", f"CS{m_cs.group(1)}"

    m_ck = _DDR_CK_RE.search(u)
    if m_ck:
        ident = parse_diff_pair_identity(net)
        if ident is not None:
            return "CA_CK", ("CK_P" if ident[1] == "P" else "CK_N")

    m_ca = _DDR_CA_RE.search(u)
    if m_ca:
        bit = int(m_ca.group(1))
        if 0 <= bit <= 5:
            return "CA_CK", f"CA{bit}"

    return None


def build_lpddr5_groups(
    pcb: ParsedPcb,
    host_ref: str,
    mem_ref: str,
    *,
    allowed_layers: tuple[int, ...] = (),
    portals_by_net: Mapping[str, Any] | None = None,
) -> list[InterfaceGroupSpec]:
    """Independently build all LPDDR5 (315-ball) byte groups (`DQ+DMI+RDQS_t/c+WCK_t/c`) and `CA_CK` groups."""
    mem_comp = pcb.components.get(mem_ref)
    if mem_comp is None:
        return []
    raw_paths = trace_component_pair_signals(
        pcb, host_ref, mem_ref, allow_series_caps=False, max_series_hops=1, portals_by_net=portals_by_net
    )

    # Partition by (channel, subchannel, bucket)
    buckets: dict[tuple[str, str, str], list[SignalPathSpec]] = collections.defaultdict(list)
    shared_reset: list[SignalPathSpec] = []
    for sp in raw_paths:
        parsed = _parse_lpddr5_signal_role(sp.signal_role)
        if parsed is None:
            continue
        bucket, role = parsed
        if bucket == "RESET":
            shared_reset.append(replace(sp, signal_role=role))
            continue
        ch, subch = _extract_ddr_channel_subchannel(sp.signal_role)
        buckets[(ch, subch, bucket)].append(replace(sp, signal_role=role))

    groups: list[InterfaceGroupSpec] = []
    for (ch, subch, bucket), sig_list in sorted(buckets.items()):
        if bucket == "BYTE0":
            expected_roles = (
                "DQ0", "DQ1", "DQ2", "DQ3", "DQ4", "DQ5", "DQ6", "DQ7",
                "DMI0", "RDQS0_T", "RDQS0_C", "WCK0_T", "WCK0_C",
            )
            expected_diffs = (("RDQS0", "RDQS0_T", "RDQS0_C"), ("WCK0", "WCK0_T", "WCK0_C"))
            timing_grp = f"LPDDR5_{ch}_{subch}_BYTE0_DQ_RDQS_WCK"
            max_skew = 10.0
            tuning_margin = 30.0
        elif bucket == "BYTE1":
            expected_roles = (
                "DQ8", "DQ9", "DQ10", "DQ11", "DQ12", "DQ13", "DQ14", "DQ15",
                "DMI1", "RDQS1_T", "RDQS1_C", "WCK1_T", "WCK1_C",
            )
            expected_diffs = (("RDQS1", "RDQS1_T", "RDQS1_C"), ("WCK1", "WCK1_T", "WCK1_C"))
            timing_grp = f"LPDDR5_{ch}_{subch}_BYTE1_DQ_RDQS_WCK"
            max_skew = 10.0
            tuning_margin = 30.0
        else:
            # LPDDR5 CA0..CA6 (7 bits) + CK_t/c + CS0 (plus optional CS1)
            expected_roles = ("CA0", "CA1", "CA2", "CA3", "CA4", "CA5", "CA6", "CK_T", "CK_C", "CS0")
            expected_diffs = (("CK", "CK_T", "CK_C"),)
            timing_grp = f"LPDDR5_{ch}_{subch}_CA_TO_CK"
            max_skew = 25.0
            tuning_margin = 20.0

        role_rank = {r: i for i, r in enumerate(expected_roles)}
        sig_list_sorted = sorted(sig_list, key=lambda s: (role_rank.get(s.signal_role, 99), s.signal_role))
        ann_sigs, diff_pairs, diff_issues = _annotate_and_extract_diff_pairs(
            sig_list_sorted, expected_diff_roles=expected_diffs
        )
        copper_nets = tuple(dict.fromkeys(cn for s in ann_sigs for cn in s.copper_nets))
        exit_portals = {s.root_net: s.portals for s in ann_sigs if s.portals}
        gname = f"LPDDR5_{ch}_{subch}_{bucket}"
        groups.append(
            InterfaceGroupSpec(
                name=gname,
                interface_type="LPDDR5",
                sub_group=f"{ch}_{subch}_{bucket}",
                source_ref=host_ref,
                sink_ref=mem_ref,
                routing_group=f"{gname}_{host_ref}_{mem_ref}",
                timing_group=timing_grp,
                signals=ann_sigs,
                diff_pairs=diff_pairs,
                copper_nets=copper_nets,
                allowed_layers=allowed_layers,
                require_reference_plane=True,
                reference_plane_families=("GND",),
                tuning_margin_mil=tuning_margin,
                max_skew_mil=max_skew,
                exit_portals=exit_portals,
                expected_roles=expected_roles,
                validation_issues=tuple(diff_issues),
                metadata={
                    "memory_generation": "LPDDR5",
                    "ball_count": len(mem_comp.pads),
                    "footprint": mem_comp.footprint_name,
                    "channel": ch,
                    "subchannel": subch,
                    "bucket": bucket,
                    "has_wck": any(s.signal_role.startswith("WCK") for s in ann_sigs),
                    "has_rdqs": any(s.signal_role.startswith("RDQS") for s in ann_sigs),
                    "ca_width": 7 if bucket == "CA_CK" else 0,
                    "shared_reset_nets": [r.root_net for r in shared_reset],
                },
            )
        )
    return groups


def build_lpddr4x_groups(
    pcb: ParsedPcb,
    host_ref: str,
    mem_ref: str,
    *,
    allowed_layers: tuple[int, ...] = (),
    portals_by_net: Mapping[str, Any] | None = None,
) -> list[InterfaceGroupSpec]:
    """Independently build all LPDDR4X (200-ball) byte groups (`DQ+DM+DQS_P/N`) and `CA_CK` groups."""
    mem_comp = pcb.components.get(mem_ref)
    if mem_comp is None:
        return []
    raw_paths = trace_component_pair_signals(
        pcb, host_ref, mem_ref, allow_series_caps=False, max_series_hops=1, portals_by_net=portals_by_net
    )

    buckets: dict[tuple[str, str, str], list[SignalPathSpec]] = collections.defaultdict(list)
    shared_reset: list[SignalPathSpec] = []
    for sp in raw_paths:
        parsed = _parse_lpddr4x_signal_role(sp.signal_role)
        if parsed is None:
            continue
        bucket, role = parsed
        if bucket == "RESET":
            shared_reset.append(replace(sp, signal_role=role))
            continue
        ch, subch = _extract_ddr_channel_subchannel(sp.signal_role)
        buckets[(ch, subch, bucket)].append(replace(sp, signal_role=role))

    groups: list[InterfaceGroupSpec] = []
    for (ch, subch, bucket), sig_list in sorted(buckets.items()):
        if bucket == "BYTE0":
            expected_roles = ("DQ0", "DQ1", "DQ2", "DQ3", "DQ4", "DQ5", "DQ6", "DQ7", "DM0", "DQS0_P", "DQS0_N")
            expected_diffs = (("DQS0", "DQS0_P", "DQS0_N"),)
            timing_grp = f"LPDDR4X_{ch}_{subch}_BYTE0_DQ_TO_DQS"
            max_skew = 15.0
            tuning_margin = 25.0
        elif bucket == "BYTE1":
            expected_roles = ("DQ8", "DQ9", "DQ10", "DQ11", "DQ12", "DQ13", "DQ14", "DQ15", "DM1", "DQS1_P", "DQS1_N")
            expected_diffs = (("DQS1", "DQS1_P", "DQS1_N"),)
            timing_grp = f"LPDDR4X_{ch}_{subch}_BYTE1_DQ_TO_DQS"
            max_skew = 15.0
            tuning_margin = 25.0
        else:
            expected_roles = ("CA0", "CA1", "CA2", "CA3", "CA4", "CA5", "CK_P", "CK_N", "CKE0", "CS0")
            expected_diffs = (("CK", "CK_P", "CK_N"),)
            timing_grp = f"LPDDR4X_{ch}_{subch}_CA_TO_CK"
            max_skew = 30.0
            tuning_margin = 20.0

        role_rank = {r: i for i, r in enumerate(expected_roles)}
        sig_list_sorted = sorted(sig_list, key=lambda s: (role_rank.get(s.signal_role, 99), s.signal_role))
        ann_sigs, diff_pairs, diff_issues = _annotate_and_extract_diff_pairs(
            sig_list_sorted, expected_diff_roles=expected_diffs
        )
        copper_nets = tuple(dict.fromkeys(cn for s in ann_sigs for cn in s.copper_nets))
        exit_portals = {s.root_net: s.portals for s in ann_sigs if s.portals}
        gname = f"LPDDR4X_{ch}_{subch}_{bucket}"
        groups.append(
            InterfaceGroupSpec(
                name=gname,
                interface_type="LPDDR4X",
                sub_group=f"{ch}_{subch}_{bucket}",
                source_ref=host_ref,
                sink_ref=mem_ref,
                routing_group=f"{gname}_{host_ref}_{mem_ref}",
                timing_group=timing_grp,
                signals=ann_sigs,
                diff_pairs=diff_pairs,
                copper_nets=copper_nets,
                allowed_layers=allowed_layers,
                require_reference_plane=True,
                reference_plane_families=("GND",),
                tuning_margin_mil=tuning_margin,
                max_skew_mil=max_skew,
                exit_portals=exit_portals,
                expected_roles=expected_roles,
                validation_issues=tuple(diff_issues),
                metadata={
                    "memory_generation": "LPDDR4X",
                    "ball_count": len(mem_comp.pads),
                    "footprint": mem_comp.footprint_name,
                    "channel": ch,
                    "subchannel": subch,
                    "bucket": bucket,
                    "has_wck": False,
                    "ca_width": 6 if bucket == "CA_CK" else 0,
                    "shared_reset_nets": [r.root_net for r in shared_reset],
                },
            )
        )
    return groups


def _build_ddr_groups(
    pcb: ParsedPcb,
    *,
    allowed_layers: tuple[int, ...] = (),
    portals_by_net: Mapping[str, Any] | None = None,
) -> list[InterfaceGroupSpec]:
    """Auto-detect memory ICs and dispatch independently to `build_lpddr5_groups` or `build_lpddr4x_groups`."""
    # Find host SoC (largest pin-count component touching DDR/LPDDR nets)
    comp_ddr_nets: dict[str, list[str]] = collections.defaultdict(list)
    for des, comp in pcb.components.items():
        if len(comp.pads) < 40:
            continue
        dnets = sorted(
            {
                p.net
                for p in comp.pads
                if p.net and any(k in p.net.upper() for k in ("DDR", "LPDDR")) and _DDR_DQ_RE.search(p.net.upper())
            }
        )
        if len(dnets) >= 8:
            comp_ddr_nets[des] = dnets

    if len(comp_ddr_nets) < 2:
        return []

    ranked = sorted(comp_ddr_nets.keys(), key=lambda d: -len(pcb.components[d].pads))
    host_ref = ranked[0]
    out: list[InterfaceGroupSpec] = []
    for mem_ref in ranked[1:]:
        mem_comp = pcb.components[mem_ref]
        all_mem_nets = [p.net for p in mem_comp.pads if p.net]
        gen = detect_ddr_memory_generation(mem_comp, all_mem_nets)
        if gen == "LPDDR5":
            out.extend(
                build_lpddr5_groups(
                    pcb, host_ref, mem_ref, allowed_layers=allowed_layers, portals_by_net=portals_by_net
                )
            )
        elif gen == "LPDDR4X":
            out.extend(
                build_lpddr4x_groups(
                    pcb, host_ref, mem_ref, allowed_layers=allowed_layers, portals_by_net=portals_by_net
                )
            )
    return out


# ---------------------------------------------------------------------------
# RGMII (Separated TX/RX), PCIe, HDMI, MIPI, USB3 Builders
# ---------------------------------------------------------------------------

_RGMII_PREFIX_RE = re.compile(r"^((?:RGMII|GMAC|ETH)\d*)_(.+)$", re.IGNORECASE)
_RGMII_TX_ROLE_MAP: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("TXD0", re.compile(r"^TXD0(?:_|$)", re.IGNORECASE)),
    ("TXD1", re.compile(r"^TXD1(?:_|$)", re.IGNORECASE)),
    ("TXD2", re.compile(r"^TXD2(?:_|$)", re.IGNORECASE)),
    ("TXD3", re.compile(r"^TXD3(?:_|$)", re.IGNORECASE)),
    ("TXCLK", re.compile(r"^TX(?:CLK|C)(?:_|$)", re.IGNORECASE)),
    ("TXEN", re.compile(r"^TX(?:EN|CTL)(?:_|$)", re.IGNORECASE)),
)
_RGMII_RX_ROLE_MAP: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("RXD0", re.compile(r"^RXD0(?:_|$)", re.IGNORECASE)),
    ("RXD1", re.compile(r"^RXD1(?:_|$)", re.IGNORECASE)),
    ("RXD2", re.compile(r"^RXD2(?:_|$)", re.IGNORECASE)),
    ("RXD3", re.compile(r"^RXD3(?:_|$)", re.IGNORECASE)),
    ("RXCLK", re.compile(r"^RX(?:CLK|C)(?:_|$)", re.IGNORECASE)),
    ("RXDV", re.compile(r"^RX(?:DV|CTL|DV_CRS)(?:_|$)", re.IGNORECASE)),
)


def _find_dominant_endpoint_pair_for_net(
    pcb: ParsedPcb,
    net: str,
    poured_u: set[str],
) -> tuple[PinEndpoint, PinEndpoint, tuple[SeriesElement, ...], tuple[str, ...]] | None:
    """Resolve two primary multi-pin/connector endpoints for a standalone net (or 1-hop series bridge)."""
    pads: list[tuple[str, PcbPad]] = []
    for des, comp in pcb.components.items():
        for p in comp.pads:
            if p.net == net:
                pads.append((des, p))
    if not pads:
        return None

    # Exclude 2-pin shunt passives to power/GND when picking primary endpoints
    primary: list[tuple[str, PcbPad]] = []
    series_hops: list[tuple[str, PcbComponent, PcbPad]] = []
    for des, p in pads:
        comp = pcb.components[des]
        pkind = _classify_two_pin_passive(comp)
        if pkind is not None:
            other = comp.pads[1] if comp.pads[0] is p else comp.pads[0]
            if _classify_rail_kind(str(other.net or ""), poured_u) is not None:
                continue
            series_hops.append((des, comp, p))
        else:
            primary.append((des, p))

    if len(primary) >= 2:
        (da, pa), (db, pb) = max(
            ((primary[i], primary[j]) for i in range(len(primary)) for j in range(i + 1, len(primary))),
            key=lambda ab: (
                len(pcb.components[ab[0][0]].pads) + len(pcb.components[ab[1][0]].pads),
                math.hypot(ab[0][1].x - ab[1][1].x, ab[0][1].y - ab[1][1].y),
            ),
        )
        if len(pcb.components[db].pads) > len(pcb.components[da].pads):
            da, pa, db, pb = db, pb, da, pa
        return _pad_to_endpoint(da, pa), _pad_to_endpoint(db, pb), (), (net,)

    # Single primary endpoint + 2-pin series passive -> trace 1 hop to sink endpoint
    if len(primary) == 1 and series_hops:
        da, pa = primary[0]
        for sdes, scomp, spin_in in series_hops:
            spin_out = scomp.pads[1] if scomp.pads[0] is spin_in else scomp.pads[0]
            nxt_net = str(spin_out.net or "")
            if not nxt_net or nxt_net == net:
                continue
            nxt_prim = [
                (d2, p2)
                for d2, c2 in pcb.components.items()
                if d2 not in {da, sdes} and _classify_two_pin_passive(c2) is None
                for p2 in c2.pads
                if p2.net == nxt_net
            ]
            if nxt_prim:
                db, pb = nxt_prim[0]
                se = SeriesElement(
                    ref=sdes,
                    kind=_classify_two_pin_passive(scomp) or "passive",
                    value=str(scomp.value or ""),
                    footprint=str(scomp.footprint_name or ""),
                    entry_pin=str(spin_in.num),
                    entry_net=net,
                    exit_pin=str(spin_out.num),
                    exit_net=nxt_net,
                    x=float(scomp.x),
                    y=float(scomp.y),
                )
                return _pad_to_endpoint(da, pa), _pad_to_endpoint(db, pb), (se,), (net, nxt_net)

    # Fallback: use furthest pair of pads on the net
    if len(pads) >= 2:
        (da, pa), (db, pb) = max(
            ((pads[i], pads[j]) for i in range(len(pads)) for j in range(i + 1, len(pads))),
            key=lambda ab: math.hypot(ab[0][1].x - ab[1][1].x, ab[0][1].y - ab[1][1].y),
        )
        return _pad_to_endpoint(da, pa), _pad_to_endpoint(db, pb), (), (net,)
    return None


def _build_rgmii_groups(
    pcb: ParsedPcb,
    *,
    allowed_layers: tuple[int, ...] = (),
    portals_by_net: Mapping[str, Any] | None = None,
) -> list[InterfaceGroupSpec]:
    """Discover RGMII/GMAC buses and strictly separate TX and RX groups."""
    poured_u = {pr.net.strip().upper() for pr in pcb.pours if pr.net}
    net_to_comp_pads: dict[str, list[tuple[str, PcbPad]]] = collections.defaultdict(list)
    for des, comp in pcb.components.items():
        for p in comp.pads:
            if p.net:
                net_to_comp_pads[p.net].append((des, p))

    tx_buckets: dict[str, list[SignalPathSpec]] = collections.defaultdict(list)
    rx_buckets: dict[str, list[SignalPathSpec]] = collections.defaultdict(list)

    for net in sorted(pcb.nets):
        m = _RGMII_PREFIX_RE.match(net.strip())
        if not m:
            continue
        prefix, tail = m.group(1).upper(), m.group(2).upper()
        matched_dir: str | None = None
        matched_role: str | None = None
        for rname, rx in _RGMII_TX_ROLE_MAP:
            if rx.match(tail):
                matched_dir, matched_role = "TX", rname
                break
        if matched_dir is None:
            for rname, rx in _RGMII_RX_ROLE_MAP:
                if rx.match(tail):
                    matched_dir, matched_role = "RX", rname
                    break
        if matched_dir is None or matched_role is None:
            continue
        ep_info = _find_dominant_endpoint_pair_for_net(pcb, net, poured_u)
        if ep_info is None:
            continue
        src_ep, snk_ep, se_tuple, cn_tuple = ep_info
        main_refs = {src_ep.ref, snk_ep.ref, *(se.ref for se in se_tuple)}
        branches = _trace_branches_for_nets(pcb, cn_tuple, main_refs, net_to_comp_pads, poured_u)
        portals = _normalize_portal_entries(net, portals_by_net)
        sig = SignalPathSpec(
            signal_role=matched_role,
            root_net=cn_tuple[0],
            copper_nets=cn_tuple,
            source_endpoint=src_ep,
            sink_endpoint=snk_ep,
            series_elements=se_tuple,
            branches=branches,
            portals=portals,
        )
        if matched_dir == "TX":
            tx_buckets[prefix].append(sig)
        else:
            rx_buckets[prefix].append(sig)

    groups: list[InterfaceGroupSpec] = []
    for direction, buckets, expected in (
        ("TX", tx_buckets, ("TXD0", "TXD1", "TXD2", "TXD3", "TXCLK", "TXEN")),
        ("RX", rx_buckets, ("RXD0", "RXD1", "RXD2", "RXD3", "RXCLK", "RXDV")),
    ):
        rank = {r: i for i, r in enumerate(expected)}
        for prefix, sigs in sorted(buckets.items()):
            if len(sigs) < 2:
                continue
            # Deduplicate same role keeping shortest/primary
            dedup: dict[str, SignalPathSpec] = {}
            for s in sigs:
                dedup.setdefault(s.signal_role, s)
            ordered = sorted(dedup.values(), key=lambda s: (rank.get(s.signal_role, 99), s.signal_role))
            src_ref = collections.Counter(s.source_endpoint.ref for s in ordered).most_common(1)[0][0]
            snk_ref = collections.Counter(s.sink_endpoint.ref for s in ordered).most_common(1)[0][0]
            copper_nets = tuple(dict.fromkeys(cn for s in ordered for cn in s.copper_nets))
            exit_portals = {s.root_net: s.portals for s in ordered if s.portals}
            groups.append(
                InterfaceGroupSpec(
                    name=f"{prefix}_{direction}",
                    interface_type="RGMII",
                    sub_group=direction,
                    source_ref=src_ref,
                    sink_ref=snk_ref,
                    routing_group=f"{prefix}_{direction}_BUS",
                    timing_group=f"{prefix}_{direction}_TIMING",
                    signals=tuple(ordered),
                    diff_pairs=(),
                    copper_nets=copper_nets,
                    allowed_layers=allowed_layers,
                    require_reference_plane=True,
                    reference_plane_families=("GND",),
                    tuning_margin_mil=25.0,
                    max_skew_mil=50.0,
                    exit_portals=exit_portals,
                    expected_roles=expected,
                    metadata={"direction": direction, "instance": prefix},
                )
            )
    return groups


_HS_DIFF_FAMILY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PCIE", re.compile(r"^(PCIE\d*(?:_[A-Z0-9]+)?)(?=_(?:TX|RX|CLK|LANE))", re.IGNORECASE)),
    ("HDMI", re.compile(r"^(HDMI\d*|TMDS\d*)(?=_(?:TX|RX|D\d|CLK|EARC|SBD))", re.IGNORECASE)),
    ("MIPI", re.compile(r"^((?:MIPI_)?(?:CSI|DSI|DPHY|DCPHY|CPHY)\d*(?:_(?:TX|RX))?)(?=_)", re.IGNORECASE)),
    ("USB3", re.compile(r"^(USB3\d*(?:_[0-9]+)?|USB3H\d*|TYPEC\d*)(?=_(?:SSTX|SSRX|TX|RX|OTG_D|DP|DM))", re.IGNORECASE)),
)


def _build_hs_diff_interface_groups(
    pcb: ParsedPcb,
    *,
    allowed_layers: tuple[int, ...] = (),
    portals_by_net: Mapping[str, Any] | None = None,
) -> list[InterfaceGroupSpec]:
    """Discover high-speed differential interfaces (`PCIE`, `HDMI`, `MIPI`, `USB3`) with P/N pairing & AC-cap awareness."""
    poured_u = {pr.net.strip().upper() for pr in pcb.pours if pr.net}
    net_to_comp_pads: dict[str, list[tuple[str, PcbPad]]] = collections.defaultdict(list)
    for des, comp in pcb.components.items():
        for p in comp.pads:
            if p.net:
                net_to_comp_pads[p.net].append((des, p))

    buckets: dict[tuple[str, str], list[SignalPathSpec]] = collections.defaultdict(list)
    seen_nets: set[str] = set()

    for net in sorted(pcb.nets):
        if net in seen_nets:
            continue
        ident = parse_diff_pair_identity(net)
        if ident is None:
            continue
        matched_fam: str | None = None
        matched_inst: str | None = None
        for fam, rx in _HS_DIFF_FAMILY_PATTERNS:
            m = rx.match(net.strip())
            if m:
                matched_fam = fam
                matched_inst = m.group(1).upper()
                break
        if matched_fam is None or matched_inst is None:
            continue
        ep_info = _find_dominant_endpoint_pair_for_net(pcb, net, poured_u)
        if ep_info is None:
            continue
        src_ep, snk_ep, se_tuple, cn_tuple = ep_info
        for cn in cn_tuple:
            seen_nets.add(cn)
        main_refs = {src_ep.ref, snk_ep.ref, *(se.ref for se in se_tuple)}
        branches = _trace_branches_for_nets(pcb, cn_tuple, main_refs, net_to_comp_pads, poured_u)
        portals = _normalize_portal_entries(net, portals_by_net)
        sig = SignalPathSpec(
            signal_role=net,
            root_net=cn_tuple[0],
            copper_nets=cn_tuple,
            source_endpoint=src_ep,
            sink_endpoint=snk_ep,
            series_elements=se_tuple,
            branches=branches,
            portals=portals,
        )
        buckets[(matched_fam, matched_inst)].append(sig)

    groups: list[InterfaceGroupSpec] = []
    for (fam, inst), sigs in sorted(buckets.items()):
        if not sigs:
            continue
        ann_sigs, diff_pairs, diff_issues = _annotate_and_extract_diff_pairs(sigs)
        src_ref = collections.Counter(s.source_endpoint.ref for s in ann_sigs).most_common(1)[0][0]
        snk_ref = collections.Counter(s.sink_endpoint.ref for s in ann_sigs).most_common(1)[0][0]
        copper_nets = tuple(dict.fromkeys(cn for s in ann_sigs for cn in s.copper_nets))
        exit_portals = {s.root_net: s.portals for s in ann_sigs if s.portals}
        skew_by_fam = {"PCIE": 5.0, "HDMI": 5.0, "MIPI": 5.0, "USB3": 5.0}
        groups.append(
            InterfaceGroupSpec(
                name=f"{fam}_{inst}",
                interface_type=fam,
                sub_group="DIFF_LANES",
                source_ref=src_ref,
                sink_ref=snk_ref,
                routing_group=f"{fam}_{inst}_DIFF_GROUP",
                timing_group=f"{fam}_{inst}_INTRA_INTER_SKEW",
                signals=ann_sigs,
                diff_pairs=diff_pairs,
                copper_nets=copper_nets,
                allowed_layers=allowed_layers,
                require_reference_plane=True,
                reference_plane_families=("GND",),
                tuning_margin_mil=20.0,
                max_skew_mil=skew_by_fam.get(fam, 10.0),
                exit_portals=exit_portals,
                expected_roles=(),
                validation_issues=tuple(diff_issues),
                metadata={"instance": inst, "pair_count": len(diff_pairs)},
            )
        )
    return groups


# ---------------------------------------------------------------------------
# Unified Top-Level Discovery & Coverage Audit
# ---------------------------------------------------------------------------


def discover_interface_topologies(
    pcb: ParsedPcb,
    *,
    board_plan: Any | None = None,
    resolved_stackup: ResolvedStackup | None = None,
    portals_by_net: Mapping[str, Any] | None = None,
    interfaces: Sequence[str] | None = None,
    strict: bool = False,
) -> dict[str, Any]:
    """Discover and validate all structured high-speed/parallel interfaces on `pcb`.

    Returns:
      `{"ok": bool, "groups": list[InterfaceGroupSpec], "by_type": dict[str, list[InterfaceGroupSpec]],
        "issues": list[TopologyValidationIssue], "coverage": dict[str, Any]}`
    """
    wanted = {s.strip().upper() for s in interfaces} if interfaces else {
        "EMMC", "LPDDR4X", "LPDDR5", "RGMII", "PCIE", "HDMI", "MIPI", "USB3"
    }

    default_allowed: tuple[int, ...] = ()
    if board_plan is not None and getattr(board_plan, "eligible_routing_layers", ()):
        default_allowed = tuple(board_plan.eligible_routing_layers)
    elif resolved_stackup is not None:
        default_allowed = tuple(resolved_stackup.signal_layer_ids)

    raw_groups: list[InterfaceGroupSpec] = []
    if "EMMC" in wanted:
        raw_groups.extend(_build_emmc_groups(pcb, allowed_layers=default_allowed, portals_by_net=portals_by_net))
    if "LPDDR4X" in wanted or "LPDDR5" in wanted:
        ddr_all = _build_ddr_groups(pcb, allowed_layers=default_allowed, portals_by_net=portals_by_net)
        raw_groups.extend(g for g in ddr_all if g.interface_type in wanted)
    if "RGMII" in wanted:
        raw_groups.extend(_build_rgmii_groups(pcb, allowed_layers=default_allowed, portals_by_net=portals_by_net))
    if wanted & {"PCIE", "HDMI", "MIPI", "USB3"}:
        hs_all = _build_hs_diff_interface_groups(pcb, allowed_layers=default_allowed, portals_by_net=portals_by_net)
        raw_groups.extend(g for g in hs_all if g.interface_type in wanted)

    validated: list[InterfaceGroupSpec] = [
        validate_interface_group(
            grp,
            board_plan=board_plan,
            resolved_stackup=resolved_stackup,
            pcb=pcb,
            strict=strict,
        )
        for grp in raw_groups
    ]

    by_type: dict[str, list[InterfaceGroupSpec]] = collections.defaultdict(list)
    all_issues: list[TopologyValidationIssue] = []
    for g in validated:
        by_type[g.interface_type].append(g)
        all_issues.extend(g.validation_issues)

    coverage: dict[str, Any] = {}
    for itype, glist in sorted(by_type.items()):
        total_expected = sum(len(g.expected_roles) for g in glist)
        total_missing = sum(len(g.missing_roles) for g in glist)
        total_sigs = sum(len(g.signals) for g in glist)
        total_copper = len({cn for g in glist for cn in g.all_copper_nets})
        total_pairs = sum(len(g.diff_pairs) for g in glist)
        complete_pairs = sum(1 for g in glist for dp in g.diff_pairs if dp.is_complete)
        coverage[itype] = {
            "group_count": len(glist),
            "valid_group_count": sum(1 for g in glist if g.is_valid),
            "signal_count": total_sigs,
            "unique_copper_nets": total_copper,
            "diff_pair_count": total_pairs,
            "complete_diff_pair_count": complete_pairs,
            "expected_role_count": total_expected,
            "missing_role_count": total_missing,
            "role_coverage_pct": (
                round(100.0 * (total_expected - total_missing) / total_expected, 2)
                if total_expected > 0
                else 100.0
            ),
        }

    return {
        "ok": all(g.is_valid for g in validated),
        "groups": validated,
        "by_type": dict(by_type),
        "issues": all_issues,
        "coverage": coverage,
    }


def build_interface_group_from_nets(
    pcb: ParsedPcb,
    *,
    name: str,
    interface_type: str,
    nets: Sequence[str],
    expected_roles: Sequence[str] = (),
    allowed_layers: Sequence[int] = (),
    preferred_layer_id: int | None = None,
    require_reference_plane: bool = True,
    board_plan: Any | None = None,
    resolved_stackup: ResolvedStackup | None = None,
    portals_by_net: Mapping[str, Any] | None = None,
    strict: bool = False,
) -> InterfaceGroupSpec:
    """Construct and validate an explicit `InterfaceGroupSpec` directly from a net list (for custom/negative tests)."""
    poured_u = {pr.net.strip().upper() for pr in pcb.pours if pr.net}
    net_to_comp_pads: dict[str, list[tuple[str, PcbPad]]] = collections.defaultdict(list)
    for des, comp in pcb.components.items():
        for p in comp.pads:
            if p.net:
                net_to_comp_pads[p.net].append((des, p))

    sigs: list[SignalPathSpec] = []
    for net in nets:
        ep_info = _find_dominant_endpoint_pair_for_net(pcb, net, poured_u)
        if ep_info is None:
            # Keep net as synthetic zero-pad signal so missing-member / half-diff checks still catch it accurately
            ep0 = PinEndpoint(ref="", pin="", net=net, layer_id=1, x=0.0, y=0.0)
            sigs.append(SignalPathSpec(signal_role=net, root_net=net, copper_nets=(net,), source_endpoint=ep0, sink_endpoint=ep0))
            continue
        src_ep, snk_ep, se_tuple, cn_tuple = ep_info
        main_refs = {src_ep.ref, snk_ep.ref, *(se.ref for se in se_tuple)}
        branches = _trace_branches_for_nets(pcb, cn_tuple, main_refs, net_to_comp_pads, poured_u)
        portals = _normalize_portal_entries(net, portals_by_net)
        role = net
        itype_u = interface_type.strip().upper()
        if itype_u == "LPDDR5":
            p5 = _parse_lpddr5_signal_role(net)
            if p5 is not None:
                role = p5[1]
        elif itype_u == "LPDDR4X":
            p4 = _parse_lpddr4x_signal_role(net)
            if p4 is not None:
                role = p4[1]
        elif itype_u == "RGMII":
            m_rg = _RGMII_PREFIX_RE.match(net.strip())
            if m_rg:
                tail = m_rg.group(2).upper()
                for rname, rx in (*_RGMII_TX_ROLE_MAP, *_RGMII_RX_ROLE_MAP):
                    if rx.match(tail):
                        role = rname
                        break
        sigs.append(
            SignalPathSpec(
                signal_role=role,
                root_net=cn_tuple[0],
                copper_nets=cn_tuple,
                source_endpoint=src_ep,
                sink_endpoint=snk_ep,
                series_elements=se_tuple,
                branches=branches,
                portals=portals,
            )
        )

    ann_sigs, diff_pairs, diff_issues = _annotate_and_extract_diff_pairs(sigs)
    src_ref = collections.Counter(s.source_endpoint.ref for s in ann_sigs if s.source_endpoint.ref).most_common(1)
    snk_ref = collections.Counter(s.sink_endpoint.ref for s in ann_sigs if s.sink_endpoint.ref).most_common(1)
    copper_nets = tuple(dict.fromkeys(cn for s in ann_sigs for cn in s.copper_nets))
    exit_portals = {s.root_net: s.portals for s in ann_sigs if s.portals}

    grp = InterfaceGroupSpec(
        name=name,
        interface_type=interface_type.strip().upper(),
        sub_group="EXPLICIT",
        source_ref=src_ref[0][0] if src_ref else "",
        sink_ref=snk_ref[0][0] if snk_ref else "",
        routing_group=name,
        timing_group=f"{name}_TIMING",
        signals=ann_sigs,
        diff_pairs=diff_pairs,
        copper_nets=copper_nets,
        allowed_layers=tuple(int(x) for x in allowed_layers),
        preferred_layer_id=(int(preferred_layer_id) if preferred_layer_id is not None else None),
        require_reference_plane=require_reference_plane,
        exit_portals=exit_portals,
        expected_roles=tuple(expected_roles),
        validation_issues=tuple(diff_issues),
    )
    return validate_interface_group(
        grp,
        board_plan=board_plan,
        resolved_stackup=resolved_stackup,
        pcb=pcb,
        strict=strict,
    )
