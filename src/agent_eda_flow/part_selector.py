"""v6.1 Autonomous Component Selection, Physical Contract Verification & Full-Chain Reselection Impact Engine.

Design principles:
  - Hard electrical, derating, thermal, assembly-process, and physical-footprint constraints
    always precede commercial ranking (cost / Basic library / preference). Low price NEVER
    overrides failed derating, unverified body geometry, or pin/polarity incompatibility.
  - Physical contract verification checks pin/ball maps, pad count, polarity markers, real
    body outline (strictly prohibiting pad-bbox substitution), courtyard clearance, and
    datasheet provenance, returning honest PASS / PENDING_VERIFICATION / FAIL verdicts.
  - Multi-architecture candidate generation produces genuinely distinct BOM combinations
    (deduplicated by real parts/packages) and emits an explicit `no_alternative_rationale`
    whenever <= 1 feasible architecture exists.
  - Reselection impact analysis traces part/package/regulator/MCU changes across the DC
    power tree (rails, feedback divider, decoupling/derating), protection, boot/reset/debug,
    clocks, interfaces, MCU PinMux (`mcu_pinmux_validator`), firmware pin contract
    (`board_pins.h` via `handoff`), and `invalidated_evidence`.
  - Zero board-specific hardcoding and zero fabricated LCSC codes (`C99*`).
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from .design_rules import RuleCategory
from .eda_client_bridge import find_verified_device_pinout
from .handoff import (
    _detect_hse_mhz,
    _detect_mcu_component,
    _parse_pin_code,
    _resolve_mcu_hardware_profile,
    _sanitize_c_ident,
    generate_handoff_bundle,
    verify_firmware_pin_contract,
)
from .mcu_pinmux_validator import _detect_mcu_profile, validate_mcu_and_board_pinmux
from .part_facts import PartFactsStore
from .parts_catalog import (
    extract_current_rating_a,
    extract_power_rating_w,
    extract_voltage_rating_v,
    load_standard_parts,
    packages_compatible,
    parse_canonical_package,
    parse_package_info,
)
from .power_graph import (
    build_power_tree_report,
    parts_and_pins_from_enet,
    solve_dc_power_graph,
)

# ---------------------------------------------------------------------------
# Constants & Enums
# ---------------------------------------------------------------------------

JLCPCB_EXTENDED_FEEDER_FEE_USD = 3.0  # Standard ~$3 (20 CNY) extended part feeder fee
DEFAULT_AMORTIZATION_QTY = 10  # Amortize extended feeder fee across prototype batch size

_CHIP_SIZE_ORDER: dict[str, int] = {
    "01005": 1,
    "0201": 2,
    "0402": 3,
    "0603": 4,
    "0805": 5,
    "1206": 6,
    "1210": 7,
    "1812": 8,
    "2010": 9,
    "2512": 10,
    "2920": 11,
}

_ASSEMBLY_PROCESS_ALLOWED_TIERS: dict[str, frozenset[str]] = {
    "jlcpcb_smt_basic": frozenset({"basic_smt", "standard"}),
    "jlcpcb_smt_standard": frozenset({"basic_smt", "standard", "fine_pitch", "through_hole"}),
    "jlcpcb_smt_economic": frozenset({"basic_smt", "standard"}),
    "fine_pitch_bga": frozenset({"basic_smt", "standard", "fine_pitch", "bga_vippo", "through_hole"}),
    "hand_solder": frozenset({"basic_smt", "standard", "through_hole", "hand_solder"}),
}

_ASSEMBLY_TIER_COMPLEXITY_SCORE: dict[str, float] = {
    "basic_smt": 98.0,
    "standard": 88.0,
    "through_hole": 72.0,
    "fine_pitch": 68.0,
    "bga_vippo": 45.0,
    "hand_solder": 55.0,
}

_POLARIZED_CATEGORIES = frozenset(
    {
        "diode",
        "led",
        "tantalum",
        "electrolytic",
        "transistor",
        "mosfet",
        "bjt",
        "optocoupler",
        "power_ic",
        "mcu",
        "bus_ic",
        "analog_ic",
        "rf_ic",
        "memory",
        "oscillator",
        "audio_ic",
        "logic_ic",
        "driver_ic",
        "ic",
    }
)

_FORBIDDEN_BODY_SOURCES = frozenset(
    {
        "pad_bbox",
        "pad_bounding_box",
        "missing_layer_48",
        "inferred_from_pads",
        "pads_only",
    }
)

_VALID_PIN_TOKEN_RE = re.compile(r"^[A-Z0-9][A-Z0-9_./+-]{0,15}$", re.IGNORECASE)
_FAKE_LCSC_RE = re.compile(r"^C99\d{3,}$", re.IGNORECASE)
_VALID_LCSC_RE = re.compile(r"^C\d{3,12}$", re.IGNORECASE)


class RejectionCode(StrEnum):
    """Machine-readable rejection reason codes for autonomous selection and physical audits."""

    VOLTAGE_DERATING_INSUFFICIENT = "VOLTAGE_DERATING_INSUFFICIENT"
    CURRENT_DERATING_INSUFFICIENT = "CURRENT_DERATING_INSUFFICIENT"
    POWER_DERATING_INSUFFICIENT = "POWER_DERATING_INSUFFICIENT"
    THERMAL_MARGIN_INSUFFICIENT = "THERMAL_MARGIN_INSUFFICIENT"
    DC_BIAS_CAPACITANCE_INSUFFICIENT = "DC_BIAS_CAPACITANCE_INSUFFICIENT"
    PACKAGE_NOT_ASSEMBLABLE = "PACKAGE_NOT_ASSEMBLABLE"
    PACKAGE_INCOMPATIBLE = "PACKAGE_INCOMPATIBLE"
    OUT_OF_STOCK_OR_UNAVAILABLE = "OUT_OF_STOCK_OR_UNAVAILABLE"
    UNVERIFIED_BODY_OUTLINE = "UNVERIFIED_BODY_OUTLINE"
    PIN_OR_BALL_INCOMPATIBLE = "PIN_OR_BALL_INCOMPATIBLE"
    POLARITY_MISMATCH = "POLARITY_MISMATCH"
    COURTYARD_INVALID_OR_TOO_TIGHT = "COURTYARD_INVALID_OR_TOO_TIGHT"
    COST_OVER_BUDGET = "COST_OVER_BUDGET"
    INTERFACE_SPEED_INSUFFICIENT = "INTERFACE_SPEED_INSUFFICIENT"
    VIN_RANGE_MISMATCH = "VIN_RANGE_MISMATCH"
    VOUT_UNSUPPORTED = "VOUT_UNSUPPORTED"
    FABRICATED_PART_NUMBER = "FABRICATED_PART_NUMBER"
    USER_LOCKED_CONFLICT = "USER_LOCKED_CONFLICT"
    MISSING_DATASHEET_SOURCE = "MISSING_DATASHEET_SOURCE"
    ROLE_NO_FEASIBLE_PART = "ROLE_NO_FEASIBLE_PART"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _parse_dim_pair(raw: Any) -> tuple[float, float] | None:
    if raw is None:
        return None
    if isinstance(raw, Mapping):
        w = raw.get("length_mm", raw.get("width_mm", raw.get("w")))
        h = raw.get("width_mm", raw.get("height_mm", raw.get("h")))
        if "length_mm" in raw and "width_mm" in raw:
            w, h = raw["length_mm"], raw["width_mm"]
        elif "width_mm" in raw and "height_mm" in raw:
            w, h = raw["width_mm"], raw["height_mm"]
        if isinstance(w, (int, float)) and isinstance(h, (int, float)):
            return (float(w), float(h))
        return None
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        a, b = raw[0], raw[1]
        if (
            not isinstance(a, bool)
            and not isinstance(b, bool)
            and isinstance(a, (int, float))
            and isinstance(b, (int, float))
        ):
            return (float(a), float(b))
    return None


def _is_valid_positive_pair(dims: tuple[float, float] | None) -> bool:
    if dims is None or len(dims) != 2:
        return False
    a, b = dims
    return math.isfinite(a) and math.isfinite(b) and a > 0.0 and b > 0.0


def _optional_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if math.isfinite(f) else None
    try:
        f = float(str(val).strip())
        return f if math.isfinite(f) else None
    except ValueError:
        return None


def _optional_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float) and val.is_integer():
        return int(val)
    try:
        return int(str(val).strip())
    except ValueError:
        return None


def _known_local_lcsc_codes() -> set[str]:
    codes: set[str] = set()
    try:
        for item in load_standard_parts().get("parts") or []:
            lc = str(item.get("lcsc") or "").strip().upper()
            if lc:
                codes.add(lc)
    except Exception:
        pass
    return codes


def _infer_is_polarized(cand: PartCandidate) -> bool:
    if cand.is_polarized is not None:
        return bool(cand.is_polarized)
    cat = (cand.category or "").strip().lower()
    text = f"{cand.mpn} {cand.value} {cand.notes} {cand.package}".upper()
    if re.search(r"\b(?:SMBJ|SMCJ|SMAJ)\d+CA\b|BIDIRECTIONAL|\bBI\b", text):
        return False
    if cat in {"resistor", "inductor", "fuse", "crystal", "fiducial"}:
        return False
    if cat == "capacitor":
        return bool(re.search(r"(TANTAL|ELECTROL|ALUM|TAJ[ABC]|RV\d+V|CAP-SMD_BD)", text))
    if cat in _POLARIZED_CATEGORIES:
        return True
    if cand.pin_count is not None and cand.pin_count >= 3:
        return True
    return bool(re.search(r"(SCHOTTKY|DIODE|LED|CATHODE|ANODE|UNIDIRECTIONAL|TANTAL)", text))


def _normalize_polarity_token(token: str) -> tuple[str, str]:
    """Parse polarity descriptors like `'1'`, `'1:K'`, `'Pin1=+'`, `'A1'` into `(pin_key, polarity_role)`."""
    s = (token or "").strip()
    if not s:
        return ("", "")
    m = re.match(r"^(?:PIN\s*)?([A-Za-z0-9]+)\s*(?:[:=(]\s*([A-Za-z0-9_+-]+)\s*\)?)?$", s, re.I)
    if m:
        return (m.group(1).upper(), (m.group(2) or "").upper())
    return (s.upper(), "")


def _pin_electrical_class(name: str) -> str:
    """Coarse electrical class for catching glaring pinout swaps (e.g., VIN vs GND vs SW)."""
    u = re.sub(r"[^A-Z0-9_+/-]", "", (name or "").strip().upper())
    if not u:
        return ""
    if any(tok in u for tok in ("GND", "VSS", "PGND", "AGND", "DGND", "EP", "THERMAL")):
        return "GND"
    if u in {"VIN", "IN", "VCC", "VDD", "AVDD", "DVDD", "PVDD", "VBUS", "VBAT", "VSYS"} or u.startswith(("VDD", "VCC", "VIN")):
        return "PWR_IN"
    if u in {"VOUT", "OUT", "VO"} or u.startswith(("VOUT", "LDO_OUT")):
        return "PWR_OUT"
    if u in {"SW", "LX", "PH"}:
        return "SW"
    if u in {"FB", "VFB", "VSENSE", "ADJ"}:
        return "FB"
    if u in {"EN", "CE", "SHDN", "RUN"}:
        return "EN"
    if u in {"K", "CATHODE", "-"}:
        return "CATHODE"
    if u in {"A", "ANODE", "+"}:
        return "ANODE"
    return ""


def _infer_pitch_mm(package: str, explicit_pitch: float | None = None) -> float | None:
    if explicit_pitch is not None and explicit_pitch > 0:
        return float(explicit_pitch)
    m = re.search(r"(?:^|[-_])P(\d+(?:\.\d+)?)(?:$|[-_])", (package or "").upper())
    if m:
        val = float(m.group(1))
        if 0.2 <= val <= 10.0:
            return val
    canon = parse_canonical_package(package)
    defaults = {
        "0201": 0.35,
        "0402": 0.65,
        "0603": 1.0,
        "0805": 1.3,
        "1206": 2.0,
        "1210": 2.0,
        "2512": 4.0,
        "SMA": 3.5,
        "SMB": 3.8,
        "SMC": 5.5,
        "SOT-23-3": 0.95,
        "SOT-23-5": 0.95,
        "SOT-23-6": 0.95,
        "TSOT-23-5": 0.95,
        "TSOT-23-6": 0.95,
        "SOT-223": 2.3,
        "SOT-223-4": 2.3,
        "SOIC-8": 1.27,
        "SOP-8": 1.27,
        "MSOP-8": 0.65,
        "MSOP-10": 0.5,
        "VSON-8": 0.65,
    }
    return defaults.get(canon)


# ---------------------------------------------------------------------------
# Core Data Structures
# ---------------------------------------------------------------------------


@dataclass
class PartCandidate:
    """Rich electrical, commercial, thermal, and physical-footprint descriptor for one candidate part."""

    mpn: str
    lcsc: str
    package: str
    cost_usd: float | None = None
    jlcpcb_class: str = "Extended Part"
    availability: str = "in_stock"
    rated_voltage_v: float | None = None
    rated_current_a: float | None = None
    power_rating_w: float | None = None
    thermal_rja_c_w: float | None = None
    dc_bias_effective_uf: float | None = None
    pin_count: int | None = None
    pin_map: dict[str, str] = field(default_factory=dict)
    polarity_pin: str | None = None
    body_outline_mm: tuple[float, float] | None = None
    pad_count: int | None = None
    courtyard_mm: tuple[float, float] | None = None
    datasheet_source: str = ""
    assembly_tier: str = "standard"

    # Optional engineering & matching attributes
    category: str = ""
    role: str = ""
    roles: tuple[str, ...] = ()
    value: str = ""
    vin_min_v: float | None = None
    vin_max_v: float | None = None
    vout_v: float | None = None
    vout_range_v: tuple[float, float] | None = None
    vref_v: float | None = None
    regulator_topology: str = ""
    efficiency: float | None = None
    max_tj_c: float = 125.0
    max_speed_mbps: float | None = None
    stock_qty: int | None = None
    is_polarized: bool | None = None
    body_source: str = "datasheet"
    pitch_mm: float | None = None
    has_exposed_pad: bool = False
    notes: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.mpn = str(self.mpn or "").strip()
        self.lcsc = str(self.lcsc or "").strip().upper()
        self.package = str(self.package or "").strip()
        self.jlcpcb_class = str(self.jlcpcb_class or "Extended Part").strip()
        self.availability = str(self.availability or "unknown").strip().lower()
        self.assembly_tier = str(self.assembly_tier or "standard").strip().lower()
        self.body_source = str(self.body_source or "datasheet").strip().lower()
        self.body_outline_mm = _parse_dim_pair(self.body_outline_mm)
        self.courtyard_mm = _parse_dim_pair(self.courtyard_mm)
        self.vout_range_v = _parse_dim_pair(self.vout_range_v)
        self.pin_map = {str(k).strip().upper(): str(v).strip() for k, v in (self.pin_map or {}).items()}
        if self.roles and isinstance(self.roles, list):
            self.roles = tuple(str(r).strip() for r in self.roles if str(r).strip())
        if not self.has_exposed_pad and re.search(r"(?:^|[-_])EP(?:\d|$|[-_])", self.package.upper()):
            self.has_exposed_pad = True

    def matches_role(self, role_name: str, category_filter: str = "") -> bool:
        rn = (role_name or "").strip().lower()
        all_roles = {r.lower() for r in self.roles if r}
        if self.role:
            all_roles.add(self.role.strip().lower())
        if rn and all_roles:
            return rn in all_roles
        if category_filter:
            return (self.category or "").strip().lower() == category_filter.strip().lower()
        return not rn

    def courtyard_area_mm2(self) -> float:
        if _is_valid_positive_pair(self.courtyard_mm):
            assert self.courtyard_mm is not None
            return self.courtyard_mm[0] * self.courtyard_mm[1]
        if _is_valid_positive_pair(self.body_outline_mm):
            assert self.body_outline_mm is not None
            return (self.body_outline_mm[0] + 0.5) * (self.body_outline_mm[1] + 0.5)
        return 4.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "mpn": self.mpn,
            "lcsc": self.lcsc,
            "package": self.package,
            "canonical_package": parse_canonical_package(self.package),
            "cost_usd": self.cost_usd,
            "jlcpcb_class": self.jlcpcb_class,
            "availability": self.availability,
            "stock_qty": self.stock_qty,
            "rated_voltage_v": self.rated_voltage_v,
            "rated_current_a": self.rated_current_a,
            "power_rating_w": self.power_rating_w,
            "thermal_rja_c_w": self.thermal_rja_c_w,
            "dc_bias_effective_uf": self.dc_bias_effective_uf,
            "pin_count": self.pin_count,
            "pin_map": dict(self.pin_map),
            "polarity_pin": self.polarity_pin,
            "body_outline_mm": list(self.body_outline_mm) if self.body_outline_mm is not None else None,
            "body_source": self.body_source,
            "pad_count": self.pad_count,
            "courtyard_mm": list(self.courtyard_mm) if self.courtyard_mm is not None else None,
            "datasheet_source": self.datasheet_source,
            "assembly_tier": self.assembly_tier,
            "category": self.category,
            "role": self.role,
            "roles": list(self.roles),
            "value": self.value,
            "vin_min_v": self.vin_min_v,
            "vin_max_v": self.vin_max_v,
            "vout_v": self.vout_v,
            "vout_range_v": list(self.vout_range_v) if self.vout_range_v is not None else None,
            "vref_v": self.vref_v,
            "regulator_topology": self.regulator_topology,
            "efficiency": self.efficiency,
            "max_tj_c": self.max_tj_c,
            "max_speed_mbps": self.max_speed_mbps,
            "is_polarized": self.is_polarized,
            "pitch_mm": self.pitch_mm,
            "has_exposed_pad": self.has_exposed_pad,
            "notes": self.notes,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PartCandidate:
        if isinstance(data, PartCandidate):
            return data
        pkg = str(data.get("package") or data.get("footprint") or data.get("supplier_footprint") or "").strip()
        is_basic = data.get("basic")
        jlc_cls = str(
            data.get("jlcpcb_class")
            or data.get("jlcpcb_part_class")
            or ("Basic Part" if is_basic else "Extended Part")
        )
        rated_v = _optional_float(data.get("rated_voltage_v"))
        if rated_v is None:
            rated_v = extract_voltage_rating_v(dict(data))
        rated_a = _optional_float(data.get("rated_current_a"))
        if rated_a is None:
            rated_a = extract_current_rating_a(dict(data))
        power_w = _optional_float(data.get("power_rating_w"))
        if power_w is None:
            power_w = extract_power_rating_w(dict(data))
        raw_roles = data.get("roles") or ()
        roles_t = tuple(str(r).strip() for r in raw_roles if str(r).strip()) if isinstance(raw_roles, (list, tuple)) else ()
        return cls(
            mpn=str(data.get("mpn") or data.get("value") or ""),
            lcsc=str(data.get("lcsc") or ""),
            package=pkg,
            cost_usd=_optional_float(data.get("cost_usd", data.get("unit_price", data.get("price")))),
            jlcpcb_class=jlc_cls,
            availability=str(data.get("availability") or "in_stock"),
            rated_voltage_v=rated_v,
            rated_current_a=rated_a,
            power_rating_w=power_w,
            thermal_rja_c_w=_optional_float(data.get("thermal_rja_c_w")),
            dc_bias_effective_uf=_optional_float(data.get("dc_bias_effective_uf")),
            pin_count=_optional_int(data.get("pin_count")),
            pin_map=dict(data.get("pin_map") or {}),
            polarity_pin=str(data["polarity_pin"]).strip() if data.get("polarity_pin") is not None else None,
            body_outline_mm=_parse_dim_pair(data.get("body_outline_mm")),
            pad_count=_optional_int(data.get("pad_count")),
            courtyard_mm=_parse_dim_pair(data.get("courtyard_mm")),
            datasheet_source=str(data.get("datasheet_source") or ""),
            assembly_tier=str(
                data.get("assembly_tier")
                or ("basic_smt" if jlc_cls.lower().startswith("basic") else "standard")
            ),
            category=str(data.get("category") or ""),
            role=str(data.get("role") or ""),
            roles=roles_t,
            value=str(data.get("value") or ""),
            vin_min_v=_optional_float(data.get("vin_min_v")),
            vin_max_v=_optional_float(data.get("vin_max_v")),
            vout_v=_optional_float(data.get("vout_v")),
            vout_range_v=_parse_dim_pair(data.get("vout_range_v")),
            vref_v=_optional_float(data.get("vref_v")),
            regulator_topology=str(data.get("regulator_topology") or ""),
            efficiency=_optional_float(data.get("efficiency")),
            max_tj_c=_optional_float(data.get("max_tj_c")) or 125.0,
            max_speed_mbps=_optional_float(data.get("max_speed_mbps")),
            stock_qty=_optional_int(data.get("stock_qty", data.get("stock"))),
            is_polarized=data.get("is_polarized") if isinstance(data.get("is_polarized"), bool) else None,
            body_source=str(data.get("body_source") or "datasheet"),
            pitch_mm=_optional_float(data.get("pitch_mm")),
            has_exposed_pad=bool(data.get("has_exposed_pad", False)),
            notes=str(data.get("notes") or ""),
            metadata=dict(data.get("metadata") or {}),
        )


@dataclass
class RejectedAlternative:
    """Structured rejection record with explicit machine-readable reason codes and evidence."""

    candidate_id: str
    role: str
    mpn: str = ""
    lcsc: str = ""
    package: str = ""
    reason_codes: list[str] = field(default_factory=list)
    summary: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)
    rule_category: str = RuleCategory.SCOPED_ENGINEERING_RULE.value
    remediation_hint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "role": self.role,
            "module": self.role,
            "mpn": self.mpn,
            "lcsc": self.lcsc,
            "package": self.package,
            "reason_codes": list(self.reason_codes),
            "summary": self.summary,
            "reason": self.summary,
            "evidence": dict(self.evidence),
            "rule_category": self.rule_category,
            "remediation_hint": self.remediation_hint,
        }


@dataclass
class ArchitectureCandidate:
    """Complete, structurally distinct component architecture combination with multi-dimensional scoring."""

    candidate_id: str
    name: str
    strategy_profile: str
    parts_by_role: dict[str, PartCandidate]
    bom_cost_usd: float
    unit_parts_cost_usd: float
    feeder_fee_amortized_usd: float
    basic_part_count: int
    extended_part_count: int
    board_area_estimate_mm2: float
    worst_voltage_derating_margin: float | None
    worst_current_derating_margin: float | None
    worst_thermal_tj_c: float | None
    thermal_margin_c: float | None
    assembly_complexity_score: float
    fanout_friendliness_score: float
    availability_score: float
    dimension_scores: dict[str, float]
    hard_constraints_passed: bool
    hard_failures: list[RejectedAlternative] = field(default_factory=list)
    physical_verifications: dict[str, dict[str, Any]] = field(default_factory=dict)
    overall_score: float = 0.0
    tradeoff_summary: str = ""
    differences_from_baseline: list[str] = field(default_factory=list)

    def bom_signature(self) -> tuple[tuple[str, str, str, str], ...]:
        return tuple(
            (role, p.mpn, p.lcsc, parse_canonical_package(p.package) or p.package)
            for role, p in sorted(self.parts_by_role.items())
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "name": self.name,
            "strategy_profile": self.strategy_profile,
            "parts_by_role": {role: part.to_dict() for role, part in sorted(self.parts_by_role.items())},
            "bom_cost_usd": round(self.bom_cost_usd, 4),
            "unit_parts_cost_usd": round(self.unit_parts_cost_usd, 4),
            "feeder_fee_amortized_usd": round(self.feeder_fee_amortized_usd, 4),
            "basic_part_count": self.basic_part_count,
            "extended_part_count": self.extended_part_count,
            "board_area_estimate_mm2": round(self.board_area_estimate_mm2, 2),
            "worst_voltage_derating_margin": (
                round(self.worst_voltage_derating_margin, 3)
                if self.worst_voltage_derating_margin is not None
                else None
            ),
            "worst_current_derating_margin": (
                round(self.worst_current_derating_margin, 3)
                if self.worst_current_derating_margin is not None
                else None
            ),
            "worst_thermal_tj_c": round(self.worst_thermal_tj_c, 2) if self.worst_thermal_tj_c is not None else None,
            "thermal_margin_c": round(self.thermal_margin_c, 2) if self.thermal_margin_c is not None else None,
            "assembly_complexity_score": round(self.assembly_complexity_score, 2),
            "fanout_friendliness_score": round(self.fanout_friendliness_score, 2),
            "availability_score": round(self.availability_score, 2),
            "dimension_scores": {k: round(v, 2) for k, v in self.dimension_scores.items()},
            "hard_constraints_passed": self.hard_constraints_passed,
            "hard_failures": [f.to_dict() for f in self.hard_failures],
            "physical_verifications": dict(self.physical_verifications),
            "overall_score": round(self.overall_score, 2),
            "tradeoff_summary": self.tradeoff_summary,
            "differences_from_baseline": list(self.differences_from_baseline),
        }


@dataclass
class SelectionResult:
    """Final autonomous selection output with ranked architectures, rejections, and honest rationale."""

    ok: bool
    status: str  # "SELECTED" | "SELECTED_NO_ALTERNATIVE" | "NO_FEASIBLE_CANDIDATE"
    selected: ArchitectureCandidate | None
    candidates: list[ArchitectureCandidate]
    rejected_alternatives: list[RejectedAlternative]
    no_alternative_rationale: str | None = None
    evaluation_summary: dict[str, Any] = field(default_factory=dict)
    rules_applied: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "selected": self.selected.to_dict() if self.selected is not None else None,
            "candidates": [c.to_dict() for c in self.candidates],
            "rejected_alternatives": [r.to_dict() for r in self.rejected_alternatives],
            "no_alternative_rationale": self.no_alternative_rationale,
            "evaluation_summary": dict(self.evaluation_summary),
            "rules_applied": list(self.rules_applied),
        }


# ---------------------------------------------------------------------------
# 1. Physical Contract Verification
# ---------------------------------------------------------------------------


def _resolve_footprint_record(
    cand: PartCandidate,
    footprint_records: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
) -> dict[str, Any] | None:
    if not footprint_records:
        return None
    keys_try = [k for k in (cand.lcsc, cand.mpn, cand.package, parse_canonical_package(cand.package)) if k]
    keys_up = {k.upper() for k in keys_try}

    if isinstance(footprint_records, Mapping):
        direct_indicators = {
            "pad_count",
            "pads",
            "balls",
            "body_outline_mm",
            "actual_body_outline_mm",
            "courtyard_mm",
            "polarity_pin",
            "body_source",
        }
        if direct_indicators & set(footprint_records.keys()):
            return dict(footprint_records)
        for k, v in footprint_records.items():
            if str(k).strip().upper() in keys_up and isinstance(v, Mapping):
                return dict(v)
        return None

    if isinstance(footprint_records, Sequence):
        for rec in footprint_records:
            if not isinstance(rec, Mapping):
                continue
            rec_keys = {
                str(rec.get(f) or "").strip().upper()
                for f in ("lcsc", "mpn", "package", "footprint", "footprint_name", "name")
                if rec.get(f)
            }
            if rec_keys & keys_up:
                return dict(rec)
    return None


def verify_candidate_physical_contract(
    candidate: PartCandidate | Mapping[str, Any],
    *,
    footprint_records: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    body_tolerance_rel: float = 0.12,
    body_tolerance_abs_mm: float = 0.25,
) -> dict[str, Any]:
    """Verify physical contract: pin/ball map, pad count, polarity, real body outline, and courtyard.

    Strict semantics:
      - `PASS`: all physical contract dimensions are present, consistent, and verified.
      - `PENDING_VERIFICATION`: no contradiction detected, but one or more required physical
        facts (body outline, courtyard, pin/pad count, polarity pin, datasheet source) are missing.
      - `FAIL`: hard physical mismatch detected (pad-bbox used as body outline, shrunk/mismatched
        body outline, courtyard smaller than body, pin/ball/pad count conflict, polarity mismatch,
        or fabricated LCSC code).
    """
    cand = candidate if isinstance(candidate, PartCandidate) else PartCandidate.from_dict(candidate)
    pkg_info = parse_package_info(cand.package)
    canon_pkg = str(pkg_info.get("canonical") or "")
    fp_rec = _resolve_footprint_record(cand, footprint_records)
    verified_ic = find_verified_device_pinout(cand.lcsc or cand.mpn) if (cand.lcsc or cand.mpn) else None

    errors: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    rejection_codes: list[str] = []
    checks: dict[str, str] = {}

    def _add_err(code: RejectionCode, check_name: str, msg: str, **extra: Any) -> None:
        errors.append({"code": code.value, "check": check_name, "message": msg, **extra})
        if code.value not in rejection_codes:
            rejection_codes.append(code.value)

    def _add_pending(code: RejectionCode, check_name: str, msg: str, **extra: Any) -> None:
        pending.append({"code": code.value, "check": check_name, "message": msg, **extra})

    # 1. LCSC code authenticity guard (no fabricated C99* codes)
    if cand.lcsc:
        if not _VALID_LCSC_RE.fullmatch(cand.lcsc):
            _add_err(
                RejectionCode.FABRICATED_PART_NUMBER,
                "lcsc_format",
                f"Invalid LCSC part code format '{cand.lcsc}' for '{cand.mpn}'.",
                lcsc=cand.lcsc,
            )
            checks["lcsc"] = "FAIL"
        elif _FAKE_LCSC_RE.fullmatch(cand.lcsc) and cand.lcsc not in _known_local_lcsc_codes() and verified_ic is None:
            _add_err(
                RejectionCode.FABRICATED_PART_NUMBER,
                "lcsc_format",
                f"Suspicious fabricated placeholder LCSC code '{cand.lcsc}' for '{cand.mpn}' is prohibited.",
                lcsc=cand.lcsc,
            )
            checks["lcsc"] = "FAIL"
        else:
            checks["lcsc"] = "PASS"
    else:
        _add_pending(
            RejectionCode.OUT_OF_STOCK_OR_UNAVAILABLE,
            "lcsc_format",
            f"Candidate '{cand.mpn}' lacks verified LCSC supplier code.",
        )
        checks["lcsc"] = "PENDING_VERIFICATION"

    # 2. Pad count & pin count consistency
    pad_err_before = len(errors)
    pad_pend_before = len(pending)
    if cand.pin_count is None:
        _add_pending(RejectionCode.PIN_OR_BALL_INCOMPATIBLE, "pad_count", f"Missing pin_count for '{cand.mpn}'.")
    if cand.pad_count is None:
        _add_pending(RejectionCode.PIN_OR_BALL_INCOMPATIBLE, "pad_count", f"Missing pad_count for '{cand.mpn}'.")

    if cand.pin_count is not None and cand.pad_count is not None:
        if cand.pin_count <= 0 or cand.pad_count <= 0:
            _add_err(
                RejectionCode.PIN_OR_BALL_INCOMPATIBLE,
                "pad_count",
                f"Non-positive pin_count ({cand.pin_count}) or pad_count ({cand.pad_count}).",
            )
        else:
            is_conn = cand.category.lower() in {"connector", "switch", "mechanical"}
            allow_ep = cand.has_exposed_pad or bool(
                re.match(r"^(?:T|W|VF)?(?:QFN|DFN|SOIC|SOP|MSOP|TSSOP|WSON|VSON|SOT-223)", canon_pkg)
            )
            valid_pad_counts = {cand.pin_count, cand.pin_count + 1} if allow_ep else {cand.pin_count}
            if is_conn:
                if cand.pad_count < cand.pin_count:
                    _add_err(
                        RejectionCode.PIN_OR_BALL_INCOMPATIBLE,
                        "pad_count",
                        f"Connector pad_count ({cand.pad_count}) is fewer than electrical pin_count ({cand.pin_count}).",
                    )
            elif cand.pad_count not in valid_pad_counts:
                _add_err(
                    RejectionCode.PIN_OR_BALL_INCOMPATIBLE,
                    "pad_count",
                    f"pad_count ({cand.pad_count}) incompatible with pin_count ({cand.pin_count}) for '{cand.package}'.",
                    pin_count=cand.pin_count,
                    pad_count=cand.pad_count,
                )

    pkg_exp_pins = pkg_info.get("expected_pins")
    if pkg_exp_pins is not None and cand.pad_count is not None and cand.category.lower() != "connector":
        allow_ep_pkg = cand.has_exposed_pad or bool(
            re.match(r"^(?:T|W|VF)?(?:QFN|DFN|SOIC|SOP|MSOP|TSSOP|WSON|VSON|SOT-223)", canon_pkg)
        )
        valid_pkg_pads = {pkg_exp_pins, pkg_exp_pins + 1} if allow_ep_pkg else {pkg_exp_pins}
        if cand.pad_count not in valid_pkg_pads:
            _add_err(
                RejectionCode.PIN_OR_BALL_INCOMPATIBLE,
                "pad_count",
                f"pad_count ({cand.pad_count}) conflicts with package '{cand.package}' expected {pkg_exp_pins} pads.",
                expected_pad_count=pkg_exp_pins,
                actual_pad_count=cand.pad_count,
            )

    if fp_rec is not None:
        fp_pads_raw = fp_rec.get("pads") or fp_rec.get("balls")
        fp_pad_count = _optional_int(fp_rec.get("pad_count"))
        if fp_pad_count is None and isinstance(fp_pads_raw, (list, tuple, set, Mapping)):
            fp_pad_count = len(fp_pads_raw)
        if fp_pad_count is not None and cand.pad_count is not None and fp_pad_count != cand.pad_count:
            _add_err(
                RejectionCode.PIN_OR_BALL_INCOMPATIBLE,
                "pad_count",
                f"Candidate pad_count ({cand.pad_count}) disagrees with footprint record pad_count ({fp_pad_count}).",
                candidate_pad_count=cand.pad_count,
                footprint_pad_count=fp_pad_count,
            )

    checks["pad_count"] = (
        "FAIL"
        if len(errors) > pad_err_before
        else ("PENDING_VERIFICATION" if len(pending) > pad_pend_before else "PASS")
    )

    # 3. Pin / ball number & pin map verification
    pin_err_before = len(errors)
    pin_pend_before = len(pending)
    if cand.pin_map:
        for pkey, pname in cand.pin_map.items():
            if not _VALID_PIN_TOKEN_RE.fullmatch(pkey):
                _add_err(
                    RejectionCode.PIN_OR_BALL_INCOMPATIBLE,
                    "pin_ball_map",
                    f"Malformed pin/ball identifier '{pkey}' on '{cand.mpn}'.",
                    pin=pkey,
                )
            if not str(pname).strip():
                _add_err(
                    RejectionCode.PIN_OR_BALL_INCOMPATIBLE,
                    "pin_ball_map",
                    f"Empty signal/pin name for pin '{pkey}' on '{cand.mpn}'.",
                    pin=pkey,
                )
        max_allowed_pins = max(cand.pin_count or 0, cand.pad_count or 0)
        if max_allowed_pins > 0 and len(cand.pin_map) > max_allowed_pins:
            _add_err(
                RejectionCode.PIN_OR_BALL_INCOMPATIBLE,
                "pin_ball_map",
                f"pin_map has {len(cand.pin_map)} entries, exceeding max physical pins/pads ({max_allowed_pins}).",
            )
    elif (cand.pin_count or 0) >= 3:
        _add_pending(
            RejectionCode.PIN_OR_BALL_INCOMPATIBLE,
            "pin_ball_map",
            f"Multi-pin component '{cand.mpn}' ({cand.pin_count} pins) lacks explicit pin_map / ball map.",
        )

    # Compare pin_map against footprint_record pads/balls & pin_map
    if fp_rec is not None and cand.pin_map:
        fp_pads_raw = fp_rec.get("pads") or fp_rec.get("balls")
        fp_valid_pins: set[str] | None = None
        if isinstance(fp_pads_raw, Mapping):
            fp_valid_pins = {str(k).strip().upper() for k in fp_pads_raw}
        elif isinstance(fp_pads_raw, (list, tuple, set)):
            fp_valid_pins = {str(x).strip().upper() for x in fp_pads_raw}
        if fp_valid_pins is not None:
            unknown_balls = sorted(set(cand.pin_map.keys()) - fp_valid_pins)
            if unknown_balls:
                _add_err(
                    RejectionCode.PIN_OR_BALL_INCOMPATIBLE,
                    "pin_ball_map",
                    f"Candidate pin/ball key(s) {unknown_balls} do not exist in footprint record pad/ball set.",
                    unknown_pins=unknown_balls,
                )
        fp_pin_map = fp_rec.get("pin_map")
        if isinstance(fp_pin_map, Mapping):
            fp_pm_norm = {str(k).strip().upper(): str(v).strip() for k, v in fp_pin_map.items()}
            for pkey, cname in cand.pin_map.items():
                if pkey in fp_pm_norm:
                    c_cls = _pin_electrical_class(cname)
                    f_cls = _pin_electrical_class(fp_pm_norm[pkey])
                    if c_cls and f_cls and c_cls != f_cls:
                        _add_err(
                            RejectionCode.PIN_OR_BALL_INCOMPATIBLE,
                            "pin_ball_map",
                            f"Pin/ball '{pkey}' function mismatch: candidate='{cname}' ({c_cls}) vs footprint='{fp_pm_norm[pkey]}' ({f_cls}).",
                            pin=pkey,
                            candidate_pin_name=cname,
                            footprint_pin_name=fp_pm_norm[pkey],
                        )

    # Compare against repository verified_ic_pinouts.json when available
    if verified_ic is not None:
        v_pins = {str(p["num"]).strip().upper(): str(p["name"]).strip() for p in (verified_ic.get("pins") or [])}
        if v_pins and cand.pin_map:
            missing_in_verified = sorted(k for k in cand.pin_map if k not in v_pins)
            if missing_in_verified:
                _add_err(
                    RejectionCode.PIN_OR_BALL_INCOMPATIBLE,
                    "pin_ball_map",
                    f"Pin(s) {missing_in_verified} do not exist in verified datasheet pinout for '{verified_ic.get('mpn')}'.",
                    unknown_pins=missing_in_verified,
                )
            for pkey, cname in cand.pin_map.items():
                if pkey in v_pins:
                    c_cls = _pin_electrical_class(cname)
                    v_cls = _pin_electrical_class(v_pins[pkey])
                    if c_cls and v_cls and c_cls != v_cls:
                        _add_err(
                            RejectionCode.PIN_OR_BALL_INCOMPATIBLE,
                            "pin_ball_map",
                            f"Verified IC pinout conflict on pin '{pkey}': candidate='{cname}' ({c_cls}) vs verified='{v_pins[pkey]}' ({v_cls}).",
                            pin=pkey,
                            candidate_pin_name=cname,
                            verified_pin_name=v_pins[pkey],
                        )

    checks["pin_ball_map"] = (
        "FAIL"
        if len(errors) > pin_err_before
        else ("PENDING_VERIFICATION" if len(pending) > pin_pend_before else "PASS")
    )

    # 4. Polarity pin / Pin-1 orientation verification
    pol_err_before = len(errors)
    pol_pend_before = len(pending)
    polarized = _infer_is_polarized(cand)
    if polarized:
        if not cand.polarity_pin:
            _add_pending(
                RejectionCode.POLARITY_MISMATCH,
                "polarity",
                f"Polarized/oriented component '{cand.mpn}' ({cand.package}) lacks explicit polarity_pin / Pin-1 marker.",
            )
        else:
            p_key, p_role = _normalize_polarity_token(cand.polarity_pin)
            if cand.pin_map:
                names_up = {v.upper(): k for k, v in cand.pin_map.items()}
                if p_key not in cand.pin_map and p_key in names_up:
                    # Caller specified pin name (e.g. "K" or "+"); resolve to pin number + role
                    resolved_key = names_up[p_key]
                    if not p_role:
                        p_role = p_key
                    p_key = resolved_key
                if p_key not in cand.pin_map:
                    _add_err(
                        RejectionCode.POLARITY_MISMATCH,
                        "polarity",
                        f"polarity_pin '{cand.polarity_pin}' does not match any pin/ball in pin_map {sorted(cand.pin_map)}.",
                        polarity_pin=cand.polarity_pin,
                    )
                elif p_role:
                    declared_cls = _pin_electrical_class(p_role)
                    mapped_cls = _pin_electrical_class(cand.pin_map[p_key])
                    if declared_cls and mapped_cls and declared_cls != mapped_cls:
                        _add_err(
                            RejectionCode.POLARITY_MISMATCH,
                            "polarity",
                            f"polarity_pin '{cand.polarity_pin}' conflicts with pin_map[{p_key}]='{cand.pin_map[p_key]}'.",
                            polarity_pin=cand.polarity_pin,
                            pin_map_value=cand.pin_map[p_key],
                        )
            if fp_rec is not None and fp_rec.get("polarity_pin") is not None:
                fp_pol_key, fp_pol_role = _normalize_polarity_token(str(fp_rec["polarity_pin"]))
                if cand.pin_map and fp_pol_key not in cand.pin_map:
                    names_up = {v.upper(): k for k, v in cand.pin_map.items()}
                    if fp_pol_key in names_up:
                        if not fp_pol_role:
                            fp_pol_role = fp_pol_key
                        fp_pol_key = names_up[fp_pol_key]
                if p_key != fp_pol_key or (p_role and fp_pol_role and _pin_electrical_class(p_role) != _pin_electrical_class(fp_pol_role)):
                    _add_err(
                        RejectionCode.POLARITY_MISMATCH,
                        "polarity",
                        f"Polarity pin mismatch: candidate='{cand.polarity_pin}' vs footprint='{fp_rec['polarity_pin']}'.",
                        candidate_polarity_pin=cand.polarity_pin,
                        footprint_polarity_pin=fp_rec["polarity_pin"],
                    )
            if verified_ic is not None and p_key and p_role:
                v_pins = {str(p["num"]).strip().upper(): str(p["name"]).strip() for p in (verified_ic.get("pins") or [])}
                if p_key in v_pins:
                    c_cls = _pin_electrical_class(p_role)
                    v_cls = _pin_electrical_class(v_pins[p_key])
                    if c_cls and v_cls and c_cls != v_cls:
                        _add_err(
                            RejectionCode.POLARITY_MISMATCH,
                            "polarity",
                            f"Polarity pin '{cand.polarity_pin}' conflicts with verified pinout Pin {p_key}='{v_pins[p_key]}'.",
                            candidate_polarity_pin=cand.polarity_pin,
                            verified_pin_name=v_pins[p_key],
                        )
    checks["polarity"] = (
        "FAIL"
        if len(errors) > pol_err_before
        else ("PENDING_VERIFICATION" if len(pending) > pol_pend_before else ("PASS" if polarized else "NOT_APPLICABLE"))
    )

    # 5. Physical body outline verification (STRICTLY prohibit pad-bbox substitution!)
    body_err_before = len(errors)
    body_pend_before = len(pending)
    fp_body_source = str((fp_rec or {}).get("body_source") or "").strip().lower()
    if cand.body_source in _FORBIDDEN_BODY_SOURCES or fp_body_source in _FORBIDDEN_BODY_SOURCES:
        _add_err(
            RejectionCode.UNVERIFIED_BODY_OUTLINE,
            "body_outline",
            (
                f"Body outline source '{cand.body_source or fp_body_source}' is prohibited: "
                "pad bounding box must NEVER substitute for real physical body outline."
            ),
            body_source=cand.body_source or fp_body_source,
        )
    elif cand.body_outline_mm is None:
        _add_pending(
            RejectionCode.UNVERIFIED_BODY_OUTLINE,
            "body_outline",
            f"Missing verified physical body_outline_mm for '{cand.mpn}' ({cand.package}).",
        )
    elif not _is_valid_positive_pair(cand.body_outline_mm):
        _add_err(
            RejectionCode.UNVERIFIED_BODY_OUTLINE,
            "body_outline",
            f"Invalid non-positive body_outline_mm={cand.body_outline_mm!r} for '{cand.mpn}'.",
        )
    elif fp_rec is not None:
        fp_body = _parse_dim_pair(fp_rec.get("actual_body_outline_mm") or fp_rec.get("body_outline_mm"))
        if fp_body is not None and _is_valid_positive_pair(fp_body):
            c_min, c_max = sorted(cand.body_outline_mm)
            f_min, f_max = sorted(fp_body)
            d_min = abs(c_min - f_min)
            d_max = abs(c_max - f_max)
            tol_min = max(body_tolerance_abs_mm, c_min * body_tolerance_rel)
            tol_max = max(body_tolerance_abs_mm, c_max * body_tolerance_rel)
            if d_min > tol_min or d_max > tol_max:
                _add_err(
                    RejectionCode.UNVERIFIED_BODY_OUTLINE,
                    "body_outline",
                    (
                        f"Body outline mismatch for '{cand.mpn}': candidate={list(cand.body_outline_mm)} mm "
                        f"vs footprint actual={list(fp_body)} mm (shrunk or incompatible physical body)."
                    ),
                    candidate_body_mm=list(cand.body_outline_mm),
                    footprint_body_mm=list(fp_body),
                )

    checks["body_outline"] = (
        "FAIL"
        if len(errors) > body_err_before
        else ("PENDING_VERIFICATION" if len(pending) > body_pend_before else "PASS")
    )

    # 6. Assembly keepout / courtyard verification
    cy_err_before = len(errors)
    cy_pend_before = len(pending)
    if cand.courtyard_mm is None:
        _add_pending(
            RejectionCode.COURTYARD_INVALID_OR_TOO_TIGHT,
            "courtyard",
            f"Missing assembly courtyard_mm for '{cand.mpn}' ({cand.package}).",
        )
    elif not _is_valid_positive_pair(cand.courtyard_mm):
        _add_err(
            RejectionCode.COURTYARD_INVALID_OR_TOO_TIGHT,
            "courtyard",
            f"Invalid non-positive courtyard_mm={cand.courtyard_mm!r} for '{cand.mpn}'.",
        )
    elif _is_valid_positive_pair(cand.body_outline_mm):
        assert cand.body_outline_mm is not None and cand.courtyard_mm is not None
        b_min, b_max = sorted(cand.body_outline_mm)
        cy_min, cy_max = sorted(cand.courtyard_mm)
        if cy_min + 1e-6 < b_min or cy_max + 1e-6 < b_max:
            _add_err(
                RejectionCode.COURTYARD_INVALID_OR_TOO_TIGHT,
                "courtyard",
                (
                    f"Assembly courtyard {list(cand.courtyard_mm)} mm is smaller than physical body "
                    f"{list(cand.body_outline_mm)} mm."
                ),
                courtyard_mm=list(cand.courtyard_mm),
                body_outline_mm=list(cand.body_outline_mm),
            )
        elif (cy_min - b_min) < 0.08 or (cy_max - b_max) < 0.08:
            warnings.append(
                {
                    "code": "COURTYARD_TIGHT_IPC7351",
                    "check": "courtyard",
                    "message": (
                        f"Courtyard margin ({cy_min - b_min:.2f} mm / {cy_max - b_max:.2f} mm) "
                        "is tighter than IPC-7351B nominal allowance."
                    ),
                }
            )

    if fp_rec is not None:
        fp_cy = _parse_dim_pair(fp_rec.get("courtyard_mm"))
        if fp_cy is not None and _is_valid_positive_pair(fp_cy) and _is_valid_positive_pair(cand.body_outline_mm):
            assert cand.body_outline_mm is not None
            b_min, b_max = sorted(cand.body_outline_mm)
            fcy_min, fcy_max = sorted(fp_cy)
            if fcy_min + 1e-6 < b_min or fcy_max + 1e-6 < b_max:
                _add_err(
                    RejectionCode.COURTYARD_INVALID_OR_TOO_TIGHT,
                    "courtyard",
                    f"Footprint record courtyard {list(fp_cy)} mm cannot enclose physical body {list(cand.body_outline_mm)} mm.",
                )

    checks["courtyard"] = (
        "FAIL"
        if len(errors) > cy_err_before
        else ("PENDING_VERIFICATION" if len(pending) > cy_pend_before else "PASS")
    )

    # 7. Datasheet provenance
    if not cand.datasheet_source.strip():
        _add_pending(
            RejectionCode.MISSING_DATASHEET_SOURCE,
            "datasheet_source",
            f"Candidate '{cand.mpn}' lacks datasheet_source provenance.",
        )
        checks["datasheet_source"] = "PENDING_VERIFICATION"
    else:
        checks["datasheet_source"] = "PASS"

    if errors:
        status = "FAIL"
    elif pending:
        status = "PENDING_VERIFICATION"
    else:
        status = "PASS"

    return {
        "status": status,
        "ok": status == "PASS",
        "mpn": cand.mpn,
        "lcsc": cand.lcsc,
        "package": cand.package,
        "canonical_package": canon_pkg,
        "is_polarized": polarized,
        "checks": checks,
        "errors": errors,
        "pending": pending,
        "warnings": warnings,
        "rejection_codes": rejection_codes,
    }


# ---------------------------------------------------------------------------
# 2. Autonomous Multi-Architecture Candidate Generation & Evaluation
# ---------------------------------------------------------------------------


def _synthesize_roles_from_requirements(requirements: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Build role specs from explicit `roles`, or synthesize from `power_rails` + `interfaces`."""
    explicit_roles = requirements.get("roles")
    if isinstance(explicit_roles, Sequence) and explicit_roles:
        return [dict(r) for r in explicit_roles]

    roles: list[dict[str, Any]] = []
    for rail in requirements.get("power_rails") or ():
        rname = str(rail.get("name") or "rail").strip()
        vin = _optional_float(rail.get("vin_v"))
        vout = _optional_float(rail.get("vout_v"))
        i_load = _optional_float(rail.get("load_current_a"))
        roles.append(
            {
                "role": f"reg_{rname.lower()}",
                "category": "power_ic",
                "vin_v": vin,
                "vout_v": vout,
                "operating_voltage_v": vin or vout,
                "operating_current_a": i_load,
                "max_ripple_mv": _optional_float(rail.get("max_ripple_mv")),
                "topology": str(rail.get("topology") or ""),
                "quantity": 1,
            }
        )
        if rail.get("min_effective_cap_uf") is not None:
            roles.append(
                {
                    "role": f"cap_{rname.lower()}",
                    "category": "capacitor",
                    "operating_voltage_v": vout or vin,
                    "min_effective_uf": _optional_float(rail.get("min_effective_cap_uf")),
                    "quantity": int(rail.get("cap_quantity", 1)),
                }
            )
    for iface in requirements.get("interfaces") or ():
        iname = str(iface.get("name") or iface.get("protocol") or "bus").strip()
        roles.append(
            {
                "role": f"iface_{iname.lower()}",
                "category": "bus_ic",
                "speed_mbps": _optional_float(iface.get("speed_mbps")),
                "operating_voltage_v": _optional_float(iface.get("voltage_v")) or 3.3,
                "quantity": 1,
            }
        )
    return roles


def _estimate_part_power_and_tj(
    cand: PartCandidate,
    role_spec: Mapping[str, Any],
    ambient_temp_c: float,
) -> tuple[float | None, float | None]:
    """Compute realistic worst-case dissipated power (W) and junction temperature Tj (°C)."""
    p_diss = _optional_float(role_spec.get("operating_power_w"))
    vin = _optional_float(role_spec.get("vin_v"))
    vout = _optional_float(role_spec.get("vout_v"))
    i_op = _optional_float(role_spec.get("operating_current_a"))

    if p_diss is None and vin is not None and vout is not None and i_op is not None and i_op > 0:
        topo = (cand.regulator_topology or "").strip().lower()
        mpn_notes = f"{cand.mpn} {cand.notes}".upper()
        if not topo:
            if "LDO" in mpn_notes or "1117" in mpn_notes or "ME621" in mpn_notes or "LP5907" in mpn_notes:
                topo = "ldo"
            elif "BUCK" in mpn_notes or "DC-DC" in mpn_notes or "SYNC" in mpn_notes or "TPS54" in mpn_notes or "SY80" in mpn_notes or "TLV62" in mpn_notes:
                topo = "buck"
        if topo == "ldo" and vin >= vout:
            p_diss = (vin - vout) * i_op
        elif topo == "buck":
            eff = cand.efficiency if (cand.efficiency is not None and 0.3 <= cand.efficiency < 0.995) else 0.88
            p_diss = (vout * i_op) * (1.0 / eff - 1.0)
        elif vin > vout:
            eff = cand.efficiency if (cand.efficiency is not None and 0.3 <= cand.efficiency < 0.995) else 0.85
            p_diss = (vout * i_op) * (1.0 / eff - 1.0)

    tj_c: float | None = None
    if p_diss is not None and cand.thermal_rja_c_w is not None and cand.thermal_rja_c_w > 0:
        tj_c = ambient_temp_c + p_diss * cand.thermal_rja_c_w
    return p_diss, tj_c


def _extract_fact_max_voltage(fact: Mapping[str, Any]) -> float | None:
    txt = str(fact.get("voltage_limits") or "")
    if not txt:
        return None
    m_max = re.search(r"(\d+(?:\.\d+)?)\s*V\s*(?:max|abs)", txt, re.I)
    if m_max:
        return float(m_max.group(1))
    nums = [float(x) for x in re.findall(r"(\d+(?:\.\d+)?)\s*V\b", txt, re.I)]
    return max(nums) if nums else None


def _evaluate_part_for_role(
    cand: PartCandidate,
    role_spec: Mapping[str, Any],
    requirements: Mapping[str, Any],
    *,
    footprint_records: Any = None,
    part_facts_store: PartFactsStore | None = None,
) -> tuple[bool, dict[str, Any], RejectedAlternative | None]:
    """Run hard electrical, thermal, derating, assembly, fact, and physical checks on one candidate."""
    role = str(role_spec.get("role") or cand.role or cand.category or "part").strip()
    ambient_c = float(requirements.get("ambient_temp_c", 25.0))
    process = str(requirements.get("assembly_process") or "jlcpcb_smt_standard").strip().lower()
    allowed_tiers = _ASSEMBLY_PROCESS_ALLOWED_TIERS.get(process, frozenset({"basic_smt", "standard", "fine_pitch", "through_hole"}))
    min_chip_size = parse_canonical_package(requirements.get("min_chip_size") or "")
    forbidden_pkgs = {
        parse_canonical_package(p) or str(p).strip().upper()
        for p in (requirements.get("forbidden_packages") or ())
        if str(p).strip()
    }
    strict_physical = bool(requirements.get("strict_physical_verification", True))

    derating_cfg = dict(requirements.get("derating_policy") or {})
    default_v_derate = float(
        role_spec.get(
            "min_voltage_derating",
            derating_cfg.get(
                "voltage_cap" if cand.category.lower() == "capacitor" else "voltage_semi",
                1.5 if cand.category.lower() == "capacitor" else 1.2,
            ),
        )
    )
    default_i_derate = float(role_spec.get("min_current_derating", derating_cfg.get("current", 1.25)))
    default_p_derate = float(role_spec.get("min_power_derating", derating_cfg.get("power", 1.5)))
    thermal_margin_req_c = float(role_spec.get("min_thermal_margin_c", derating_cfg.get("thermal_margin_c", 15.0)))

    reason_codes: list[str] = []
    messages: list[str] = []
    evidence: dict[str, Any] = {}
    remediation: list[str] = []
    rule_cat = RuleCategory.SCOPED_ENGINEERING_RULE.value

    def _fail(code: RejectionCode, msg: str, hint: str = "", cat: str | None = None, **ev: Any) -> None:
        nonlocal rule_cat
        if code.value not in reason_codes:
            reason_codes.append(code.value)
        messages.append(msg)
        evidence.update(ev)
        if hint:
            remediation.append(hint)
        if cat:
            rule_cat = cat

    # A. User-locked part / package check
    locked_mpn = str(role_spec.get("locked_mpn") or "").strip()
    if locked_mpn and cand.mpn.upper() != locked_mpn.upper():
        _fail(
            RejectionCode.USER_LOCKED_CONFLICT,
            f"Role '{role}' is user-locked to '{locked_mpn}', rejecting '{cand.mpn}'.",
            f"Keep user-locked part '{locked_mpn}' or request explicit lock relaxation.",
            cat=RuleCategory.USER_LOCKED.value,
            locked_mpn=locked_mpn,
        )

    req_pkgs = role_spec.get("required_packages") or ()
    if isinstance(req_pkgs, str):
        req_pkgs = [req_pkgs]
    if req_pkgs and not any(packages_compatible(rp, cand.package) for rp in req_pkgs):
        _fail(
            RejectionCode.PACKAGE_INCOMPATIBLE,
            f"Package '{cand.package}' is incompatible with required package(s) {list(req_pkgs)}.",
            f"Select a part in one of {list(req_pkgs)}.",
            required_packages=list(req_pkgs),
            candidate_package=cand.package,
        )

    # B. Availability check
    if cand.availability in {"out_of_stock", "eol", "obsolete", "discontinued", "unavailable"} or (
        cand.stock_qty is not None and cand.stock_qty <= 0
    ):
        _fail(
            RejectionCode.OUT_OF_STOCK_OR_UNAVAILABLE,
            f"Part '{cand.mpn}' ({cand.lcsc}) is unavailable (availability='{cand.availability}', stock={cand.stock_qty}).",
            "Replace with an active in-stock JLCPCB/LCSC part.",
            availability=cand.availability,
            stock_qty=cand.stock_qty,
        )

    # C. Assembly process compatibility check
    canon_pkg = parse_canonical_package(cand.package)
    if cand.assembly_tier not in allowed_tiers:
        _fail(
            RejectionCode.PACKAGE_NOT_ASSEMBLABLE,
            f"Assembly tier '{cand.assembly_tier}' ({cand.package}) exceeds process '{process}' capability {sorted(allowed_tiers)}.",
            f"Choose a package compatible with '{process}' or upgrade assembly process explicitly.",
            assembly_tier=cand.assembly_tier,
            assembly_process=process,
        )
    if canon_pkg and canon_pkg in forbidden_pkgs:
        _fail(
            RejectionCode.PACKAGE_NOT_ASSEMBLABLE,
            f"Package '{canon_pkg}' is forbidden by assembly/board rules.",
            "Choose an allowed SMT package.",
            forbidden_package=canon_pkg,
        )
    if min_chip_size and canon_pkg in _CHIP_SIZE_ORDER and min_chip_size in _CHIP_SIZE_ORDER:
        if _CHIP_SIZE_ORDER[canon_pkg] < _CHIP_SIZE_ORDER[min_chip_size]:
            _fail(
                RejectionCode.PACKAGE_NOT_ASSEMBLABLE,
                f"Chip package '{canon_pkg}' is smaller than process minimum '{min_chip_size}'.",
                f"Use >={min_chip_size} passives for assembly process '{process}'.",
                candidate_chip=canon_pkg,
                min_chip_size=min_chip_size,
            )

    # D. Reusable PartFactsStore engineering-fact check
    fact_max_v: float | None = None
    fact_source = ""
    if part_facts_store is not None:
        for query_tok in (cand.mpn, cand.lcsc):
            if not query_tok:
                continue
            hits = part_facts_store.query_facts(query_tok, limit=3)
            for h in hits:
                if (cand.mpn and str(h.get("mpn") or "").upper() == cand.mpn.upper()) or (
                    cand.lcsc and str(h.get("lcsc") or "").upper() == cand.lcsc.upper()
                ):
                    fv = _extract_fact_max_voltage(h)
                    if fv is not None:
                        fact_max_v = fv if fact_max_v is None else min(fact_max_v, fv)
                        fact_source = str(h.get("source_ref") or "PartFactsStore")

    # E. Electrical checks: VIN range, VOUT support, Voltage / Current / Power / DC-bias / Speed / Thermal
    vin_req = _optional_float(role_spec.get("vin_v"))
    vout_req = _optional_float(role_spec.get("vout_v"))
    op_v = _optional_float(role_spec.get("operating_voltage_v"))
    if op_v is None:
        op_v = max(v for v in (vin_req, vout_req) if v is not None) if (vin_req is not None or vout_req is not None) else None
    op_i = _optional_float(role_spec.get("operating_current_a"))
    min_eff_uf = _optional_float(role_spec.get("min_effective_uf"))
    speed_req = _optional_float(role_spec.get("speed_mbps"))

    if vin_req is not None:
        if cand.vin_min_v is not None and vin_req < cand.vin_min_v:
            _fail(
                RejectionCode.VIN_RANGE_MISMATCH,
                f"Operating Vin={vin_req:g}V is below '{cand.mpn}' minimum Vin_min={cand.vin_min_v:g}V.",
                "Select a regulator supporting the minimum input rail voltage.",
                cat=RuleCategory.ENGINEERING_FACT.value,
                vin_v=vin_req,
                vin_min_v=cand.vin_min_v,
            )
        if cand.vin_max_v is not None and vin_req > cand.vin_max_v:
            _fail(
                RejectionCode.VIN_RANGE_MISMATCH,
                f"Operating Vin={vin_req:g}V exceeds '{cand.mpn}' maximum Vin_max={cand.vin_max_v:g}V.",
                "Select a higher-voltage regulator with >=1.25x input margin.",
                cat=RuleCategory.ENGINEERING_FACT.value,
                vin_v=vin_req,
                vin_max_v=cand.vin_max_v,
            )

    if vout_req is not None:
        if cand.vout_v is not None and abs(cand.vout_v - vout_req) > max(0.08, 0.05 * vout_req):
            _fail(
                RejectionCode.VOUT_UNSUPPORTED,
                f"Fixed output {cand.vout_v:g}V of '{cand.mpn}' does not match target Vout={vout_req:g}V.",
                "Select a matching fixed-output or adjustable regulator.",
                cat=RuleCategory.ENGINEERING_FACT.value,
                target_vout_v=vout_req,
                candidate_vout_v=cand.vout_v,
            )
        elif cand.vout_range_v is not None:
            vmin_o, vmax_o = sorted(cand.vout_range_v)
            if not (vmin_o - 1e-6 <= vout_req <= vmax_o + 1e-6):
                _fail(
                    RejectionCode.VOUT_UNSUPPORTED,
                    f"Target Vout={vout_req:g}V outside '{cand.mpn}' range [{vmin_o:g}V, {vmax_o:g}V].",
                    "Select a regulator covering target Vout.",
                    cat=RuleCategory.ENGINEERING_FACT.value,
                    target_vout_v=vout_req,
                    vout_range_v=[vmin_o, vmax_o],
                )

    v_margin: float | None = None
    eff_rated_v = cand.rated_voltage_v
    if fact_max_v is not None:
        eff_rated_v = min(eff_rated_v, fact_max_v) if eff_rated_v is not None else fact_max_v
    if op_v is not None and op_v > 0:
        # Enforce >=2.0x derating on >=20V rails for capacitors & tantalum/electrolytic caps unless overridden
        v_derate_req = default_v_derate
        if (
            "min_voltage_derating" not in role_spec
            and cand.category.lower() == "capacitor"
            and (op_v >= 20.0 or _infer_is_polarized(cand))
        ):
            v_derate_req = max(v_derate_req, 2.0)
        if eff_rated_v is not None:
            v_margin = eff_rated_v / op_v
            if v_margin + 1e-9 < v_derate_req:
                src_note = f" (PartFactsStore: {fact_source})" if fact_source else ""
                _fail(
                    RejectionCode.VOLTAGE_DERATING_INSUFFICIENT,
                    f"Voltage derating {v_margin:.2f}x ({eff_rated_v:g}V / {op_v:g}V) < required {v_derate_req:.2f}x{src_note}.",
                    f"Upgrade voltage rating to >={op_v * v_derate_req:.1f}V.",
                    rated_voltage_v=eff_rated_v,
                    operating_voltage_v=op_v,
                    voltage_derating_ratio=round(v_margin, 3),
                    required_voltage_derating=v_derate_req,
                )

    i_margin: float | None = None
    if op_i is not None and op_i > 0 and cand.rated_current_a is not None:
        i_margin = cand.rated_current_a / op_i
        if i_margin + 1e-9 < default_i_derate:
            _fail(
                RejectionCode.CURRENT_DERATING_INSUFFICIENT,
                f"Current derating {i_margin:.2f}x ({cand.rated_current_a:g}A / {op_i:g}A) < required {default_i_derate:.2f}x.",
                f"Select a part rated >={op_i * default_i_derate:.2f}A.",
                rated_current_a=cand.rated_current_a,
                operating_current_a=op_i,
                current_derating_ratio=round(i_margin, 3),
                required_current_derating=default_i_derate,
            )

    p_diss, tj_c = _estimate_part_power_and_tj(cand, role_spec, ambient_c)
    p_margin: float | None = None
    if p_diss is not None and p_diss > 0 and cand.power_rating_w is not None:
        p_margin = cand.power_rating_w / p_diss
        if p_margin + 1e-9 < default_p_derate:
            _fail(
                RejectionCode.POWER_DERATING_INSUFFICIENT,
                f"Power derating {p_margin:.2f}x ({cand.power_rating_w:g}W / {p_diss:.3f}W) < required {default_p_derate:.2f}x.",
                f"Use a larger package / higher wattage rating (>={p_diss * default_p_derate:.3f}W).",
                power_rating_w=cand.power_rating_w,
                operating_power_w=round(p_diss, 4),
                power_derating_ratio=round(p_margin, 3),
            )

    thermal_margin_c: float | None = None
    if tj_c is not None:
        thermal_margin_c = cand.max_tj_c - tj_c
        if thermal_margin_c + 1e-9 < thermal_margin_req_c:
            _fail(
                RejectionCode.THERMAL_MARGIN_INSUFFICIENT,
                f"Estimated Tj={tj_c:.1f}°C at Ta={ambient_c:.1f}°C (Pdiss={p_diss:.3f}W, Rja={cand.thermal_rja_c_w:g}°C/W) leaves {thermal_margin_c:.1f}°C margin < required {thermal_margin_req_c:.1f}°C.",
                "Switch to higher-efficiency synchronous Buck or lower-Rja exposed-pad package.",
                tj_est_c=round(tj_c, 2),
                max_tj_c=cand.max_tj_c,
                thermal_margin_c=round(thermal_margin_c, 2),
                required_thermal_margin_c=thermal_margin_req_c,
                pdiss_w=round(p_diss or 0.0, 4),
            )

    if min_eff_uf is not None and min_eff_uf > 0:
        if cand.dc_bias_effective_uf is None:
            _fail(
                RejectionCode.DC_BIAS_CAPACITANCE_INSUFFICIENT,
                f"Capacitor '{cand.mpn}' lacks verified dc_bias_effective_uf (required >={min_eff_uf:g}uF).",
                "Supply datasheet DC-bias effective capacitance or upgrade case size/voltage rating.",
                required_effective_uf=min_eff_uf,
            )
        elif cand.dc_bias_effective_uf + 1e-9 < min_eff_uf:
            _fail(
                RejectionCode.DC_BIAS_CAPACITANCE_INSUFFICIENT,
                f"Effective capacitance under DC bias ({cand.dc_bias_effective_uf:g}uF) < required {min_eff_uf:g}uF.",
                "Use larger case size (e.g. 0805/1206 X7R) or parallel capacitors to counter MLCC DC-bias collapse.",
                dc_bias_effective_uf=cand.dc_bias_effective_uf,
                required_effective_uf=min_eff_uf,
            )

    if speed_req is not None and speed_req > 0:
        if cand.max_speed_mbps is not None and cand.max_speed_mbps + 1e-9 < speed_req:
            _fail(
                RejectionCode.INTERFACE_SPEED_INSUFFICIENT,
                f"Interface part '{cand.mpn}' max speed {cand.max_speed_mbps:g}Mbps < required {speed_req:g}Mbps.",
                f"Upgrade transceiver/PHY to support >={speed_req:g}Mbps.",
                max_speed_mbps=cand.max_speed_mbps,
                required_speed_mbps=speed_req,
            )

    # F. Physical contract verification (ball/pin, polarity, body outline, pad count, courtyard)
    phys = verify_candidate_physical_contract(cand, footprint_records=footprint_records)
    if phys["status"] == "FAIL":
        for rc in phys["rejection_codes"]:
            if rc not in reason_codes:
                reason_codes.append(rc)
        for err in phys["errors"]:
            messages.append(err["message"])
        evidence["physical_verification"] = phys
        remediation.append("Fix footprint/pinout/polarity/body-outline discrepancy before approving part.")
        rule_cat = RuleCategory.ENGINEERING_FACT.value
    elif phys["status"] == "PENDING_VERIFICATION" and strict_physical:
        for pend in phys["pending"]:
            rc = pend["code"]
            if rc not in reason_codes:
                reason_codes.append(rc)
            messages.append(pend["message"])
        evidence["physical_verification"] = phys
        remediation.append("Complete missing physical footprint/courtyard/pinout verification data.")

    # Compute per-part multi-dimensional scores (0..100) using smooth log headroom (no premature saturation)
    is_basic = cand.jlcpcb_class.lower().startswith("basic")
    avail_score = {"in_stock": 95.0, "low_stock": 62.0, "unknown": 50.0}.get(cand.availability, 10.0)
    if is_basic and cand.availability == "in_stock":
        avail_score = 100.0
    elif cand.stock_qty is not None and cand.stock_qty >= 5000:
        avail_score = min(100.0, avail_score + 4.0)

    derate_parts: list[float] = []
    if v_margin is not None and v_margin > 0:
        derate_parts.append(max(0.0, min(100.0, 50.0 + 14.0 * math.log2(max(0.25, v_margin)))))
    if i_margin is not None and i_margin > 0:
        derate_parts.append(max(0.0, min(100.0, 50.0 + 18.0 * math.log2(max(0.25, i_margin)))))
    if p_margin is not None and p_margin > 0:
        derate_parts.append(max(0.0, min(100.0, 50.0 + 14.0 * math.log2(max(0.25, p_margin)))))
    elif cand.category.lower() == "protection" and cand.power_rating_w is not None and cand.power_rating_w > 0:
        # Surge clamping wattage headroom (e.g. 400W SMAJ vs 600W SMBJ vs 3000W SMCJ)
        derate_parts.append(max(0.0, min(100.0, 50.0 + 12.0 * math.log2(max(0.25, cand.power_rating_w / 200.0)))))
    if min_eff_uf and cand.dc_bias_effective_uf is not None and cand.dc_bias_effective_uf > 0:
        derate_parts.append(max(0.0, min(100.0, 50.0 + 15.0 * math.log2(max(0.25, cand.dc_bias_effective_uf / min_eff_uf)))))
    derating_score = sum(derate_parts) / len(derate_parts) if derate_parts else 72.0

    thermal_score = 78.0
    if thermal_margin_c is not None:
        thermal_score = max(0.0, min(100.0, 38.0 + thermal_margin_c * 0.72))

    asm_score = _ASSEMBLY_TIER_COMPLEXITY_SCORE.get(cand.assembly_tier, 75.0)
    if canon_pkg in {"0201", "01005"}:
        asm_score = max(30.0, asm_score - 16.0)
    elif canon_pkg == "0402":
        asm_score = max(40.0, asm_score - 6.0)
    if is_basic:
        asm_score = min(100.0, asm_score + 6.0)

    pitch = _infer_pitch_mm(cand.package, cand.pitch_mm)
    pin_cnt = cand.pin_count or 2
    if pitch is None:
        fanout_score = 78.0
    elif pitch >= 1.2:
        fanout_score = 96.0
    elif pitch >= 0.8:
        fanout_score = 88.0
    elif pitch >= 0.6:
        fanout_score = 80.0
    elif pitch >= 0.5:
        fanout_score = 72.0
    else:
        fanout_score = 55.0
    if pin_cnt >= 64:
        fanout_score = max(35.0, fanout_score - 12.0)
    elif pin_cnt >= 24:
        fanout_score = max(45.0, fanout_score - 5.0)

    func_score = 82.0
    if cand.efficiency is not None:
        func_score = min(100.0, func_score + (cand.efficiency - 0.80) * 80.0)
    if min_eff_uf and cand.dc_bias_effective_uf:
        func_score = min(100.0, func_score + min(15.0, (cand.dc_bias_effective_uf / min_eff_uf - 1.0) * 20.0))
    if speed_req and cand.max_speed_mbps:
        func_score = min(100.0, func_score + min(15.0, (cand.max_speed_mbps / speed_req - 1.0) * 10.0))

    metrics = {
        "role": role,
        "physical_verification": phys,
        "voltage_derating_margin": v_margin,
        "current_derating_margin": i_margin,
        "power_derating_margin": p_margin,
        "pdiss_w": p_diss,
        "tj_est_c": tj_c,
        "thermal_margin_c": thermal_margin_c,
        "courtyard_area_mm2": cand.courtyard_area_mm2(),
        "unit_cost_usd": cand.cost_usd if cand.cost_usd is not None else (0.01 if is_basic else 0.35),
        "is_basic": is_basic,
        "scores": {
            "functional": round(max(0.0, min(100.0, func_score)), 2),
            "availability": round(avail_score, 2),
            "derating": round(max(0.0, min(100.0, derating_score)), 2),
            "assembly": round(asm_score, 2),
            "thermal": round(thermal_score, 2),
            "pin_fanout": round(fanout_score, 2),
        },
    }

    if reason_codes:
        rej = RejectedAlternative(
            candidate_id=f"{role}::{cand.mpn or cand.lcsc}",
            role=role,
            mpn=cand.mpn,
            lcsc=cand.lcsc,
            package=cand.package,
            reason_codes=reason_codes,
            summary="; ".join(messages),
            evidence=evidence,
            rule_category=rule_cat,
            remediation_hint="; ".join(dict.fromkeys(remediation)),
        )
        return False, metrics, rej

    return True, metrics, None


_DEFAULT_STRATEGY_PROFILES: tuple[dict[str, Any], ...] = (
    {
        "id": "low_cost_basic_0603",
        "name": "Low-Cost JLCPCB Basic (0603/Standard SMT)",
        "preferred_chip": "0603",
        "weights": {
            "cost": 0.30,
            "assembly": 0.24,
            "availability": 0.14,
            "package": 0.12,
            "derating": 0.08,
            "thermal": 0.04,
            "functional": 0.04,
            "pin_fanout": 0.04,
        },
    },
    {
        "id": "compact_high_density_0402",
        "name": "Compact High-Density (0402 / Small-Footprint)",
        "preferred_chip": "0402",
        "weights": {
            "package": 0.42,
            "cost": 0.18,
            "thermal": 0.12,
            "functional": 0.10,
            "pin_fanout": 0.06,
            "derating": 0.04,
            "availability": 0.04,
            "assembly": 0.04,
        },
    },
    {
        "id": "high_reliability_derated",
        "name": "High-Voltage / High-Current Derated Industrial",
        "preferred_chip": "0805",
        "weights": {
            "derating": 0.42,
            "thermal": 0.26,
            "functional": 0.12,
            "availability": 0.06,
            "assembly": 0.05,
            "pin_fanout": 0.05,
            "cost": 0.02,
            "package": 0.02,
        },
    },
)


def _score_part_for_profile(
    cand: PartCandidate,
    metrics: Mapping[str, Any],
    profile: Mapping[str, Any],
    role_cost_span: tuple[float, float],
    role_area_span: tuple[float, float],
) -> float:
    weights = profile["weights"]
    sc = metrics["scores"]
    min_c, max_c = role_cost_span
    min_a, max_a = role_area_span
    eff_cost = float(metrics["unit_cost_usd"]) + (
        0.0 if metrics["is_basic"] else (JLCPCB_EXTENDED_FEEDER_FEE_USD / DEFAULT_AMORTIZATION_QTY)
    )
    # Use a meaningful cost floor ($0.10) so sub-cent passive differences do not distort strategy selection
    cost_denom = max(max_c - min_c, 0.10)
    cost_score = max(0.0, min(100.0, 100.0 - 80.0 * (eff_cost - min_c) / cost_denom))
    area = float(metrics["courtyard_area_mm2"])
    area_denom = max(max_a - min_a, 1.5)
    pkg_score = max(0.0, min(100.0, 100.0 - 80.0 * (area - min_a) / area_denom))

    pref_chip = str(profile.get("preferred_chip") or "")
    canon = parse_canonical_package(cand.package)
    if pref_chip and canon in _CHIP_SIZE_ORDER:
        if canon == pref_chip:
            pkg_score = min(100.0, pkg_score + 28.0)
        elif abs(_CHIP_SIZE_ORDER[canon] - _CHIP_SIZE_ORDER[pref_chip]) == 1:
            pkg_score = max(0.0, pkg_score - 10.0)
        elif abs(_CHIP_SIZE_ORDER[canon] - _CHIP_SIZE_ORDER[pref_chip]) >= 2:
            pkg_score = max(0.0, pkg_score - 24.0)

    total = (
        weights.get("cost", 0.0) * cost_score
        + weights.get("package", 0.0) * pkg_score
        + weights.get("availability", 0.0) * sc["availability"]
        + weights.get("derating", 0.0) * sc["derating"]
        + weights.get("assembly", 0.0) * sc["assembly"]
        + weights.get("thermal", 0.0) * sc["thermal"]
        + weights.get("functional", 0.0) * sc["functional"]
        + weights.get("pin_fanout", 0.0) * sc["pin_fanout"]
    )
    return total


def generate_part_candidates(
    requirements: Mapping[str, Any],
    catalog_entries: Sequence[PartCandidate | Mapping[str, Any]],
    *,
    part_facts_store: PartFactsStore | None = None,
) -> SelectionResult:
    """Generate genuinely distinct component architectures, enforce hard constraints first, and rank."""
    pool = [e if isinstance(e, PartCandidate) else PartCandidate.from_dict(e) for e in catalog_entries]
    roles = _synthesize_roles_from_requirements(requirements)
    footprint_records = requirements.get("footprint_records")
    budget_usd = _optional_float(requirements.get("budget_usd"))
    batch_qty = max(1, int(requirements.get("batch_qty", DEFAULT_AMORTIZATION_QTY)))
    density_tier = str(requirements.get("density_tier") or "standard").strip().lower()
    priority = str(requirements.get("priority") or "").strip().lower()

    rules_applied: list[dict[str, Any]] = [
        {
            "rule_id": "V61_HARD_CONSTRAINTS_BEFORE_COST",
            "category": RuleCategory.ENGINEERING_FACT.value,
            "summary": "Derating, thermal, assembly, and physical-contract failures cannot be overridden by low cost.",
        },
        {
            "rule_id": "V61_NO_PAD_BBOX_BODY_SUBSTITUTION",
            "category": RuleCategory.ENGINEERING_FACT.value,
            "summary": "Physical body outline must come from verified datasheet/Layer-48 geometry, never pad bbox.",
        },
    ]
    if budget_usd is not None:
        rules_applied.append(
            {
                "rule_id": "V61_USER_BUDGET_CAP",
                "category": RuleCategory.USER_LOCKED.value,
                "summary": f"Total BOM cost must stay <= ${budget_usd:.2f} USD.",
            }
        )

    feasible_by_role: dict[str, list[tuple[PartCandidate, dict[str, Any]]]] = {}
    all_rejected: list[RejectedAlternative] = []
    bottleneck_roles: list[str] = []

    for rspec in roles:
        rname = str(rspec.get("role") or rspec.get("category") or "part").strip()
        rcat = str(rspec.get("category") or "").strip().lower()
        role_pool = [c for c in pool if c.matches_role(rname, rcat)]
        ok_list: list[tuple[PartCandidate, dict[str, Any]]] = []
        for cand in role_pool:
            passed, metrics, rej = _evaluate_part_for_role(
                cand,
                rspec,
                requirements,
                footprint_records=footprint_records,
                part_facts_store=part_facts_store,
            )
            if passed:
                ok_list.append((cand, metrics))
            elif rej is not None:
                all_rejected.append(rej)
        feasible_by_role[rname] = ok_list
        if not ok_list:
            bottleneck_roles.append(rname)
            if not role_pool:
                all_rejected.append(
                    RejectedAlternative(
                        candidate_id=f"{rname}::EMPTY_POOL",
                        role=rname,
                        reason_codes=[RejectionCode.ROLE_NO_FEASIBLE_PART.value],
                        summary=f"No catalog candidates found for role '{rname}' (category='{rcat}').",
                        evidence={"role": rname, "category": rcat, "pool_size": 0},
                        remediation_hint="Add verified real catalog entries matching this role.",
                    )
                )

    if not roles or bottleneck_roles:
        reasons_preview = "; ".join(
            f"{r.role}({r.mpn or 'none'}):{','.join(r.reason_codes)}" for r in all_rejected[:6]
        )
        rationale = (
            f"No feasible architecture exists: bottleneck role(s) {bottleneck_roles} had 0 candidates passing "
            f"hard constraints. Key rejections: {reasons_preview or 'empty role specification'}."
        )
        return SelectionResult(
            ok=False,
            status="NO_FEASIBLE_CANDIDATE",
            selected=None,
            candidates=[],
            rejected_alternatives=all_rejected,
            no_alternative_rationale=rationale,
            evaluation_summary={
                "role_count": len(roles),
                "catalog_pool_size": len(pool),
                "feasible_architecture_count": 0,
                "rejected_part_count": len(all_rejected),
                "bottleneck_roles": bottleneck_roles,
            },
            rules_applied=rules_applied,
        )

    # Precompute per-role cost & area normalization spans across feasible parts
    cost_spans: dict[str, tuple[float, float]] = {}
    area_spans: dict[str, tuple[float, float]] = {}
    for rname, items in feasible_by_role.items():
        eff_costs = [
            float(m["unit_cost_usd"])
            + (0.0 if m["is_basic"] else (JLCPCB_EXTENDED_FEEDER_FEE_USD / batch_qty))
            for _, m in items
        ]
        areas = [float(m["courtyard_area_mm2"]) for _, m in items]
        cost_spans[rname] = (min(eff_costs), max(eff_costs))
        area_spans[rname] = (min(areas), max(areas))

    # Build candidate architectures from strategy profiles
    raw_profiles = requirements.get("strategy_profiles") or _DEFAULT_STRATEGY_PROFILES
    role_qty_map = {
        str(r.get("role") or r.get("category") or "part").strip(): max(1, int(r.get("quantity", 1)))
        for r in roles
    }

    built_archs: list[ArchitectureCandidate] = []
    seen_sigs: set[tuple[tuple[str, str, str, str], ...]] = set()

    def _assemble_architecture(
        cand_id: str,
        name: str,
        profile_id: str,
        chosen: dict[str, tuple[PartCandidate, dict[str, Any]]],
    ) -> ArchitectureCandidate:
        parts_map = {r: pair[0] for r, pair in chosen.items()}
        unit_cost = 0.0
        ext_unique: set[str] = set()
        basic_cnt = 0
        ext_cnt = 0
        area_mm2 = 0.0
        v_margins: list[float] = []
        i_margins: list[float] = []
        tjs: list[float] = []
        t_margins: list[float] = []
        phys_map: dict[str, dict[str, Any]] = {}
        dim_accum: dict[str, list[float]] = {
            "functional": [],
            "availability": [],
            "derating": [],
            "assembly": [],
            "thermal": [],
            "pin_fanout": [],
        }

        for rname, (part, met) in sorted(chosen.items()):
            qty = role_qty_map.get(rname, 1)
            unit_cost += float(met["unit_cost_usd"]) * qty
            if met["is_basic"]:
                basic_cnt += 1
            else:
                ext_cnt += 1
                ext_unique.add(part.lcsc or part.mpn)
            area_mm2 += float(met["courtyard_area_mm2"]) * qty * 1.35  # 1.35x routing/placement overhead
            if met["voltage_derating_margin"] is not None:
                v_margins.append(float(met["voltage_derating_margin"]))
            if met["current_derating_margin"] is not None:
                i_margins.append(float(met["current_derating_margin"]))
            if met["tj_est_c"] is not None:
                tjs.append(float(met["tj_est_c"]))
            if met["thermal_margin_c"] is not None:
                t_margins.append(float(met["thermal_margin_c"]))
            phys_map[rname] = dict(met["physical_verification"])
            for dk in dim_accum:
                dim_accum[dk].append(float(met["scores"][dk]))

        feeder_amort = (len(ext_unique) * JLCPCB_EXTENDED_FEEDER_FEE_USD) / batch_qty
        total_bom_cost = unit_cost + feeder_amort

        hard_failures: list[RejectedAlternative] = []
        if budget_usd is not None and total_bom_cost > budget_usd + 1e-9:
            hard_failures.append(
                RejectedAlternative(
                    candidate_id=cand_id,
                    role="architecture",
                    mpn=name,
                    reason_codes=[RejectionCode.COST_OVER_BUDGET.value],
                    summary=f"Architecture '{name}' total cost ${total_bom_cost:.2f} exceeds budget ${budget_usd:.2f}.",
                    evidence={
                        "bom_cost_usd": round(total_bom_cost, 4),
                        "unit_parts_cost_usd": round(unit_cost, 4),
                        "feeder_fee_amortized_usd": round(feeder_amort, 4),
                        "budget_usd": budget_usd,
                    },
                    rule_category=RuleCategory.USER_LOCKED.value,
                    remediation_hint="Use more JLCPCB Basic parts or relax BOM budget.",
                )
            )

        dim_scores = {dk: (sum(vals) / len(vals) if vals else 75.0) for dk, vals in dim_accum.items()}
        # Thermal reliability is governed by active heat-dissipating components (never diluted by cold passives)
        if t_margins:
            active_thermal_scores = [
                max(0.0, min(100.0, 38.0 + tm * 0.72))
                for tm in t_margins
            ]
            dim_scores["thermal"] = 0.65 * min(active_thermal_scores) + 0.35 * (
                sum(active_thermal_scores) / len(active_thermal_scores)
            )
        # Derating reliability weights weakest-link margin alongside average margin
        if dim_accum["derating"]:
            dim_scores["derating"] = 0.60 * (sum(dim_accum["derating"]) / len(dim_accum["derating"])) + 0.40 * min(
                dim_accum["derating"]
            )
        # Cost & package scores are refined across all built architectures below
        dim_scores["cost"] = 80.0
        dim_scores["package"] = 80.0

        return ArchitectureCandidate(
            candidate_id=cand_id,
            name=name,
            strategy_profile=profile_id,
            parts_by_role=parts_map,
            bom_cost_usd=total_bom_cost,
            unit_parts_cost_usd=unit_cost,
            feeder_fee_amortized_usd=feeder_amort,
            basic_part_count=basic_cnt,
            extended_part_count=ext_cnt,
            board_area_estimate_mm2=area_mm2,
            worst_voltage_derating_margin=min(v_margins) if v_margins else None,
            worst_current_derating_margin=min(i_margins) if i_margins else None,
            worst_thermal_tj_c=max(tjs) if tjs else None,
            thermal_margin_c=min(t_margins) if t_margins else None,
            assembly_complexity_score=dim_scores["assembly"],
            fanout_friendliness_score=dim_scores["pin_fanout"],
            availability_score=dim_scores["availability"],
            dimension_scores=dim_scores,
            hard_constraints_passed=not hard_failures,
            hard_failures=hard_failures,
            physical_verifications=phys_map,
        )

    for prof in raw_profiles:
        pid = str(prof["id"])
        chosen: dict[str, tuple[PartCandidate, dict[str, Any]]] = {}
        for rname, items in feasible_by_role.items():
            best_pair = max(
                items,
                key=lambda pair: (
                    _score_part_for_profile(pair[0], pair[1], prof, cost_spans[rname], area_spans[rname]),
                    1 if pair[1]["is_basic"] else 0,
                    pair[0].mpn,
                ),
            )
            chosen[rname] = best_pair
        arch = _assemble_architecture(f"arch_{pid}", str(prof["name"]), pid, chosen)
        sig = arch.bom_signature()
        if sig not in seen_sigs:
            seen_sigs.add(sig)
            built_archs.append(arch)

    # Normalize relative cost & package compactness across built architectures and compute overall ranking score
    if built_archs:
        costs = [a.bom_cost_usd for a in built_archs]
        areas = [a.board_area_estimate_mm2 for a in built_archs]
        min_c, max_c = min(costs), max(costs)
        min_a, max_a = min(areas), max(areas)

        # Target ranking weights reflect project density_tier / priority (preferences only; hard constraints dominate!)
        if priority == "cost" or density_tier == "low_cost":
            rank_w = {
                "cost": 0.28,
                "assembly": 0.18,
                "derating": 0.14,
                "thermal": 0.12,
                "availability": 0.10,
                "functional": 0.08,
                "package": 0.05,
                "pin_fanout": 0.05,
            }
        elif priority == "compact" or density_tier in {"compact", "high_density"}:
            rank_w = {
                "package": 0.28,
                "thermal": 0.18,
                "derating": 0.14,
                "functional": 0.12,
                "pin_fanout": 0.10,
                "cost": 0.08,
                "assembly": 0.05,
                "availability": 0.05,
            }
        elif priority in {"reliability", "derating", "industrial"}:
            rank_w = {
                "derating": 0.34,
                "thermal": 0.28,
                "functional": 0.14,
                "availability": 0.08,
                "assembly": 0.06,
                "pin_fanout": 0.06,
                "cost": 0.02,
                "package": 0.02,
            }
        else:
            rank_w = {
                "derating": 0.20,
                "thermal": 0.16,
                "cost": 0.16,
                "assembly": 0.12,
                "availability": 0.10,
                "functional": 0.10,
                "package": 0.08,
                "pin_fanout": 0.08,
            }

        for arch in built_archs:
            arch.dimension_scores["cost"] = (
                90.0
                if max_c <= min_c
                else max(35.0, min(100.0, 100.0 - 45.0 * (arch.bom_cost_usd - min_c) / max(min_c, 0.5)))
            )
            arch.dimension_scores["package"] = (
                90.0
                if max_a <= min_a
                else max(35.0, min(100.0, 100.0 - 40.0 * (arch.board_area_estimate_mm2 - min_a) / max(min_a, 50.0)))
            )
            arch.overall_score = sum(rank_w[k] * arch.dimension_scores[k] for k in rank_w)
            tj_txt = f"worst Tj={arch.worst_thermal_tj_c:.1f}°C" if arch.worst_thermal_tj_c is not None else "Tj=N/A"
            vd_txt = (
                f"min V-derate={arch.worst_voltage_derating_margin:.2f}x"
                if arch.worst_voltage_derating_margin is not None
                else "V-derate=N/A"
            )
            arch.tradeoff_summary = (
                f"{arch.name}: BOM=${arch.bom_cost_usd:.2f} (parts=${arch.unit_parts_cost_usd:.2f}, "
                f"Basic={arch.basic_part_count}, Ext={arch.extended_part_count}), "
                f"area≈{arch.board_area_estimate_mm2:.1f}mm², {vd_txt}, {tj_txt}."
            )

    feasible_archs = [a for a in built_archs if a.hard_constraints_passed]
    rejected_archs = [a for a in built_archs if not a.hard_constraints_passed]
    for ra in rejected_archs:
        all_rejected.extend(ra.hard_failures)

    # Hard constraints ALWAYS come first; score breaks ties only among feasible candidates!
    feasible_archs.sort(key=lambda a: (-a.overall_score, a.bom_cost_usd, a.candidate_id))

    if feasible_archs:
        base = feasible_archs[0]
        base.differences_from_baseline = []
        for alt in feasible_archs[1:]:
            diffs: list[str] = []
            for rname, part in sorted(alt.parts_by_role.items()):
                bp = base.parts_by_role[rname]
                if (part.mpn, part.lcsc, part.package) != (bp.mpn, bp.lcsc, bp.package):
                    diffs.append(f"{rname}: {bp.mpn}({bp.package}) -> {part.mpn}({part.package})")
            alt.differences_from_baseline = diffs

    if not feasible_archs:
        rationale = (
            f"All {len(built_archs)} synthesized architecture(s) violated architecture-level hard constraints "
            f"(e.g. budget cap ${budget_usd:.2f} USD). Inspect rejected_alternatives for exact remediation."
            if budget_usd is not None
            else "Zero feasible architectures passed hard constraints."
        )
        status = "NO_FEASIBLE_CANDIDATE"
        selected = None
        ok = False
    elif len(feasible_archs) == 1:
        rej_codes = sorted({rc for r in all_rejected for rc in r.reason_codes})
        rationale = (
            f"Only 1 genuinely distinct feasible architecture ('{feasible_archs[0].candidate_id}') satisfied all "
            f"hard constraints across {len(roles)} role(s); {len(all_rejected)} alternative part/architecture(s) "
            f"were eliminated due to {rej_codes or ['single_feasible_part_per_role']}."
        )
        status = "SELECTED_NO_ALTERNATIVE"
        selected = feasible_archs[0]
        ok = True
    else:
        rationale = None
        status = "SELECTED"
        selected = feasible_archs[0]
        ok = True

    req_digest = hashlib.sha256(
        json.dumps(
            {
                "roles": roles,
                "ambient_temp_c": requirements.get("ambient_temp_c", 25.0),
                "budget_usd": budget_usd,
                "density_tier": density_tier,
                "assembly_process": requirements.get("assembly_process", "jlcpcb_smt_standard"),
            },
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        ).encode("utf-8")
    ).hexdigest()[:16]

    return SelectionResult(
        ok=ok,
        status=status,
        selected=selected,
        candidates=feasible_archs,
        rejected_alternatives=all_rejected,
        no_alternative_rationale=rationale,
        evaluation_summary={
            "input_digest": req_digest,
            "role_count": len(roles),
            "catalog_pool_size": len(pool),
            "feasible_architecture_count": len(feasible_archs),
            "rejected_architecture_count": len(rejected_archs),
            "rejected_total_count": len(all_rejected),
            "budget_usd": budget_usd,
            "density_tier": density_tier,
            "priority": priority or "balanced",
        },
        rules_applied=rules_applied,
    )


# ---------------------------------------------------------------------------
# 3. Full-Chain Reselection Impact Analysis
# ---------------------------------------------------------------------------


_PROTECTION_RE = re.compile(r"(TVS|ESD|SMBJ|SMCJ|SMAJ|PSM712|PESD|USBLC|SRV05|FUSE|PTC|BSMD|ASMD|SS\d{2}|B5819|AO4407|ISO77)", re.I)
_CLOCK_RE = re.compile(r"(XTAL|CRYSTAL|OSC|HSE|LSE|X3225|FC-135|SG-8018|MHZ|KHZ|32\.768)", re.I)
_BOOT_DEBUG_RE = re.compile(r"(BOOT\d*|NRST|RESET|CHIP_PU|SWDIO|SWCLK|JTAG|JTMS|JTCK|VCAP|DEBUG|SWD)", re.I)
_INTERFACE_RE = re.compile(r"(RS485|RS232|CAN|FDCAN|ETH|RMII|RGMII|USB|SPI|QSPI|I2C|UART|USART|SDMMC|MIPI|THVD|SN65HVD|TCAN|LAN8720|RTL8211|CH343|TRS3232)", re.I)
_POWER_REG_RE = re.compile(r"(TPS54|TPS62|SY808|SY811|TLV62|TLV1117|AMS1117|ME621|LP5907|MP8759|MP2315|MIC29302|B0505|RK806|BUCK|LDO|PMIC)", re.I)


def _extract_spec_bundle(spec: Any) -> tuple[dict[str, dict[str, Any]], dict[str, Any] | None, dict[str, Any]]:
    """Normalize an ArchitectureCandidate, `.enet` dict, or hybrid spec dict into `(parts_map, enet, meta)`."""
    if isinstance(spec, ArchitectureCandidate):
        parts_map = {
            role: {
                "key": role,
                "mpn": p.mpn,
                "lcsc": p.lcsc,
                "package": p.package,
                "value": p.value or p.mpn,
                "category": p.category,
                "rated_voltage_v": p.rated_voltage_v,
                "rated_current_a": p.rated_current_a,
                "vref_v": p.vref_v,
                "vout_v": p.vout_v,
                "regulator_topology": p.regulator_topology,
                "dc_bias_effective_uf": p.dc_bias_effective_uf,
                "max_speed_mbps": p.max_speed_mbps,
                "pin_count": p.pin_count,
                "pin_map": dict(p.pin_map),
                "dnp": False,
                "pins": {},
            }
            for role, p in spec.parts_by_role.items()
        }
        return parts_map, None, {"architecture_id": spec.candidate_id}

    if not isinstance(spec, Mapping):
        raise TypeError(f"Unsupported spec type for reselection impact analysis: {type(spec).__name__}")

    enet: dict[str, Any] | None = None
    if isinstance(spec.get("enet"), Mapping) and "components" in spec["enet"]:
        enet = dict(spec["enet"])
    elif "components" in spec and isinstance(spec["components"], Mapping):
        enet = dict(spec)

    parts_map: dict[str, dict[str, Any]] = {}
    if isinstance(spec.get("parts_by_role"), Mapping):
        for role, raw_p in spec["parts_by_role"].items():
            p = raw_p if isinstance(raw_p, PartCandidate) else PartCandidate.from_dict(raw_p)
            parts_map[str(role)] = {
                "key": str(role),
                "mpn": p.mpn,
                "lcsc": p.lcsc,
                "package": p.package,
                "value": p.value or p.mpn,
                "category": p.category,
                "rated_voltage_v": p.rated_voltage_v,
                "rated_current_a": p.rated_current_a,
                "vref_v": p.vref_v,
                "vout_v": p.vout_v,
                "regulator_topology": p.regulator_topology,
                "dc_bias_effective_uf": p.dc_bias_effective_uf,
                "max_speed_mbps": p.max_speed_mbps,
                "pin_count": p.pin_count,
                "pin_map": dict(p.pin_map),
                "dnp": False,
                "pins": {},
            }

    if enet is not None:
        for _cid, comp in sorted((enet.get("components") or {}).items()):
            props = comp.get("props") or {}
            des = str(props.get("Designator") or "").strip()
            if not des:
                continue
            add_bom = str(props.get("Add into BOM") or "yes").strip().lower() not in {"no", "false", "0"}
            pmap: dict[str, str] = {}
            pin_names: dict[str, str] = {}
            for pno, pinfo in (comp.get("pinInfoMap") or {}).items():
                net = str((pinfo or {}).get("net") or "").strip()
                pname = str((pinfo or {}).get("name") or "").strip()
                if net and net.upper() != "NC":
                    pmap[str(pno)] = net
                if pname:
                    pin_names[str(pno)] = pname
            parts_map[des] = {
                "key": des,
                "mpn": str(props.get("Manufacturer Part") or "").strip(),
                "lcsc": str(props.get("Supplier Part") or "").strip().upper(),
                "package": str(props.get("FootprintName") or props.get("Supplier Footprint") or "").strip(),
                "value": str(props.get("Value") or "").strip(),
                "category": str(props.get("Category") or "").strip().lower(),
                "dnp": not add_bom,
                "pins": pmap,
                "pin_names": pin_names,
            }
    elif isinstance(spec.get("parts"), Sequence) and not parts_map:
        for idx, raw_p in enumerate(spec["parts"]):
            if not isinstance(raw_p, Mapping):
                continue
            key = str(raw_p.get("id") or raw_p.get("designator") or raw_p.get("role") or f"part_{idx}")
            parts_map[key] = {
                "key": key,
                "mpn": str(raw_p.get("mpn") or ""),
                "lcsc": str(raw_p.get("lcsc") or "").upper(),
                "package": str(raw_p.get("package") or raw_p.get("footprint") or ""),
                "value": str(raw_p.get("value") or ""),
                "category": str(raw_p.get("category") or "").lower(),
                "rated_voltage_v": _optional_float(raw_p.get("rated_voltage_v")),
                "vref_v": _optional_float(raw_p.get("vref_v")),
                "regulator_topology": str(raw_p.get("regulator_topology") or ""),
                "dc_bias_effective_uf": _optional_float(raw_p.get("dc_bias_effective_uf")),
                "dnp": bool(raw_p.get("dnp", False)),
                "pins": dict(raw_p.get("pins") or {}),
                "pin_names": dict(raw_p.get("pin_names") or {}),
            }

    return parts_map, enet, dict(spec)


def _extract_mcu_pin_map_from_enet(enet: dict[str, Any]) -> tuple[str, str, dict[str, tuple[str, str]]]:
    """Return `(mcu_des, mcu_mpn, {pin_no: (pin_name_or_gpio, net)})` for primary MCU in `.enet`."""
    comps = enet.get("components") or {}
    found = _detect_mcu_component(comps)
    if not found:
        return ("", "", {})
    des, comp = found
    mpn = str((comp.get("props") or {}).get("Manufacturer Part") or "").strip()
    out: dict[str, tuple[str, str]] = {}
    for pno, pinfo in (comp.get("pinInfoMap") or {}).items():
        pname = str((pinfo or {}).get("name") or pno).strip()
        net = str((pinfo or {}).get("net") or "").strip()
        if net and net.upper() != "NC":
            out[str(pno)] = (pname, net)
    return (des, mpn, out)


def analyze_reselection_impact(
    before_spec: Any,
    after_spec: Any,
    *,
    firmware_header_path: str | Path | None = None,
    mcu_model: str | None = None,
) -> dict[str, Any]:
    """Analyze full-chain impact of part/package/regulator/MCU reselection across hardware & firmware.

    Covers:
      1. Power tree: input/output rails, regulator Vref/feedback divider, decoupling & derating;
      2. Protection devices: TVS, fuses/PPTCs, reverse-polarity diodes/MOSFETs, ESD arrays, isolators;
      3. Boot / reset / debug interfaces: BOOT/NRST/SWD/JTAG/VCAP;
      4. Clocks: HSE/LSE crystals, active oscillators, load capacitors, frequency drift;
      5. Interfaces: fieldbus/high-speed transceivers, PHYs, termination/damping, peripheral support;
      6. MCU PinMux: invokes `mcu_pinmux_validator.validate_mcu_and_board_pinmux` and detects pin/AF regressions;
      7. Firmware contract: invokes `handoff.verify_firmware_pin_contract` & `generate_handoff_bundle` to list
         exact affected `board_pins.h` macros/pins and SHA-256 contract drift;
      8. Invalidated evidence & required re-checks.
    """
    before_parts, before_enet, before_meta = _extract_spec_bundle(before_spec)
    after_parts, after_enet, after_meta = _extract_spec_bundle(after_spec)

    changed_parts: list[dict[str, Any]] = []
    package_changed_refs: list[str] = []
    all_keys = sorted(set(before_parts) | set(after_parts))

    for key in all_keys:
        bp = before_parts.get(key)
        ap = after_parts.get(key)
        if bp is None and ap is not None:
            changed_parts.append({"ref": key, "change": "added", "after": ap})
            package_changed_refs.append(key)
            continue
        if ap is None and bp is not None:
            changed_parts.append({"ref": key, "change": "removed", "before": bp})
            package_changed_refs.append(key)
            continue
        assert bp is not None and ap is not None
        diffs: dict[str, Any] = {}
        for fld in ("mpn", "lcsc", "package", "value", "dnp", "rated_voltage_v", "rated_current_a", "vref_v", "regulator_topology", "dc_bias_effective_uf", "max_speed_mbps"):
            if bp.get(fld) != ap.get(fld):
                diffs[fld] = {"before": bp.get(fld), "after": ap.get(fld)}
        b_pins = bp.get("pins") or {}
        a_pins = ap.get("pins") or {}
        pin_changes: list[dict[str, str]] = []
        for pno in sorted(set(b_pins) | set(a_pins)):
            if b_pins.get(pno, "") != a_pins.get(pno, ""):
                pin_changes.append({"pin": pno, "before_net": b_pins.get(pno, ""), "after_net": a_pins.get(pno, "")})
        if pin_changes:
            diffs["pins"] = pin_changes
        if diffs:
            changed_parts.append(
                {
                    "ref": key,
                    "change": "modified",
                    "before_mpn": bp.get("mpn", ""),
                    "after_mpn": ap.get("mpn", ""),
                    "before_package": bp.get("package", ""),
                    "after_package": ap.get("package", ""),
                    "diffs": diffs,
                }
            )
            if "package" in diffs and not packages_compatible(bp.get("package"), ap.get("package")):
                package_changed_refs.append(key)

    # ---- Domain 1: Power Tree (rails, regulators, feedback divider, decoupling/derating) ----
    power_rails_changed: list[dict[str, Any]] = []
    regulators_changed: list[dict[str, Any]] = []
    fb_divider_impact: list[dict[str, Any]] = []
    decap_derating_impact: list[dict[str, Any]] = []
    before_pwr_findings: list[dict[str, Any]] = []
    after_pwr_findings: list[dict[str, Any]] = []
    new_pwr_findings: list[dict[str, Any]] = []

    if before_enet is not None and after_enet is not None:
        b_pt = build_power_tree_report(before_enet)
        a_pt = build_power_tree_report(after_enet)
        b_pg_parts, b_pg_pins = parts_and_pins_from_enet(before_enet)
        a_pg_parts, a_pg_pins = parts_and_pins_from_enet(after_enet)
        b_graph = solve_dc_power_graph(b_pg_parts, b_pg_pins)
        a_graph = solve_dc_power_graph(a_pg_parts, a_pg_pins)

        before_pwr_findings = list(b_pt.get("findings") or [])
        after_pwr_findings = list(a_pt.get("findings") or [])
        b_f_sigs = {(f.get("code"), f.get("ref"), f.get("net")) for f in before_pwr_findings}
        new_pwr_findings = [
            f for f in after_pwr_findings if (f.get("code"), f.get("ref"), f.get("net")) not in b_f_sigs
        ]

        b_rails = {r["net"]: r for r in (b_pt.get("rails") or [])}
        a_rails = {r["net"]: r for r in (a_pt.get("rails") or [])}
        for rnet in sorted(set(b_rails) | set(a_rails)):
            br, ar = b_rails.get(rnet), a_rails.get(rnet)
            if br is None or ar is None:
                power_rails_changed.append(
                    {
                        "net": rnet,
                        "change": "added" if br is None else "removed",
                        "before_v": br.get("nominal_v") if br else None,
                        "after_v": ar.get("nominal_v") if ar else None,
                    }
                )
            else:
                v_diff = br.get("nominal_v") != ar.get("nominal_v")
                src_diff = br.get("source_label") != ar.get("source_label")
                st_diff = br.get("status") != ar.get("status")
                if v_diff or src_diff or st_diff:
                    power_rails_changed.append(
                        {
                            "net": rnet,
                            "change": "modified",
                            "before_v": br.get("nominal_v"),
                            "after_v": ar.get("nominal_v"),
                            "before_source": br.get("source_label"),
                            "after_source": ar.get("source_label"),
                            "before_status": br.get("status"),
                            "after_status": ar.get("status"),
                        }
                    )
                if br.get("decap_count") != ar.get("decap_count"):
                    decap_derating_impact.append(
                        {
                            "rail": rnet,
                            "change": "decap_count_changed",
                            "before_decap_count": br.get("decap_count"),
                            "after_decap_count": ar.get("decap_count"),
                        }
                    )

        b_regs = {r["ref"]: r for r in (b_pt.get("regulators") or [])}
        a_regs = {r["ref"]: r for r in (a_pt.get("regulators") or [])}
        b_bucks = b_graph.get("buck_analyses") or {}
        a_bucks = a_graph.get("buck_analyses") or {}
        for rref in sorted(set(b_regs) | set(a_regs)):
            br, ar = b_regs.get(rref), a_regs.get(rref)
            if br != ar:
                regulators_changed.append({"ref": rref, "before": br, "after": ar})
                bb, ab = b_bucks.get(rref), a_bucks.get(rref)
                b_vref = bb.spec.vref if bb else None
                a_vref = ab.spec.vref if ab else None
                if (b_vref != a_vref) or (br and ar and br.get("formula") != ar.get("formula")) or (br and ar and br.get("kind") != ar.get("kind")):
                    fb_divider_impact.append(
                        {
                            "ref": rref,
                            "before_mpn": br.get("mpn") if br else "",
                            "after_mpn": ar.get("mpn") if ar else "",
                            "before_vref_v": b_vref,
                            "after_vref_v": a_vref,
                            "before_formula": br.get("formula") if br else "",
                            "after_formula": ar.get("formula") if ar else "",
                            "before_vout_v": br.get("nominal_v") if br else None,
                            "after_vout_v": ar.get("nominal_v") if ar else None,
                            "action": "Recalculate feedback divider R_top/R_bot and verify phase-margin compensation.",
                        }
                    )

    # Also detect power/decoupling impacts from changed_parts (works for both enet and ArchitectureCandidate diffs!)
    for cp in changed_parts:
        ref = cp["ref"]
        bp = before_parts.get(ref) or {}
        ap = after_parts.get(ref) or {}
        tag = f"{ref} {bp.get('category', '')} {ap.get('category', '')} {bp.get('mpn', '')} {ap.get('mpn', '')} {bp.get('value', '')} {ap.get('value', '')}"
        is_reg = bool(_POWER_REG_RE.search(tag)) or bp.get("category") == "power_ic" or ap.get("category") == "power_ic" or "reg_" in ref.lower() or "buck" in ref.lower() or "ldo" in ref.lower()
        is_cap = re.match(r"^C\d+$", ref, re.I) or "cap" in ref.lower() or bp.get("category") == "capacitor" or ap.get("category") == "capacitor"
        if is_reg:
            if not any(r["ref"] == ref for r in regulators_changed):
                regulators_changed.append(
                    {
                        "ref": ref,
                        "before": {"mpn": bp.get("mpn"), "package": bp.get("package"), "topology": bp.get("regulator_topology"), "vref_v": bp.get("vref_v")},
                        "after": {"mpn": ap.get("mpn"), "package": ap.get("package"), "topology": ap.get("regulator_topology"), "vref_v": ap.get("vref_v")},
                    }
                )
            if (bp.get("vref_v") != ap.get("vref_v") or bp.get("regulator_topology") != ap.get("regulator_topology")) and not any(f["ref"] == ref for f in fb_divider_impact):
                fb_divider_impact.append(
                    {
                        "ref": ref,
                        "before_mpn": bp.get("mpn", ""),
                        "after_mpn": ap.get("mpn", ""),
                        "before_vref_v": bp.get("vref_v"),
                        "after_vref_v": ap.get("vref_v"),
                        "before_topology": bp.get("regulator_topology", ""),
                        "after_topology": ap.get("regulator_topology", ""),
                        "action": "Update feedback divider network / buck inductor / output capacitor stability budget.",
                    }
                )
        if is_cap:
            decap_derating_impact.append(
                {
                    "ref": ref,
                    "change": cp["change"],
                    "before_mpn": bp.get("mpn", ""),
                    "after_mpn": ap.get("mpn", ""),
                    "before_package": bp.get("package", ""),
                    "after_package": ap.get("package", ""),
                    "before_value": bp.get("value", ""),
                    "after_value": ap.get("value", ""),
                    "before_rated_v": bp.get("rated_voltage_v"),
                    "after_rated_v": ap.get("rated_voltage_v"),
                    "before_dc_bias_uf": bp.get("dc_bias_effective_uf"),
                    "after_dc_bias_uf": ap.get("dc_bias_effective_uf"),
                }
            )

    power_impacted = bool(
        power_rails_changed or regulators_changed or fb_divider_impact or decap_derating_impact or new_pwr_findings
    )

    # ---- Domain 2: Protection ----
    protection_changes: list[dict[str, Any]] = []
    protection_notes: list[str] = []
    for cp in changed_parts:
        ref = cp["ref"]
        bp = before_parts.get(ref) or {}
        ap = after_parts.get(ref) or {}
        tag = f"{ref} {bp.get('category', '')} {ap.get('category', '')} {bp.get('mpn', '')} {ap.get('mpn', '')}"
        if (
            bp.get("category") in {"protection", "diode", "fuse"}
            or ap.get("category") in {"protection", "diode", "fuse"}
            or _PROTECTION_RE.search(tag)
            or any(k in ref.lower() for k in ("tvs", "esd", "fuse", "ptc", "prot"))
        ):
            protection_changes.append(cp)
    if any(r.get("before_v") != r.get("after_v") for r in power_rails_changed):
        protection_notes.append("Input/output rail voltage changed; re-verify TVS standoff/clamping voltage and PPTC hold rating.")
    if regulators_changed:
        protection_notes.append("Regulator changed; confirm reverse-polarity diode and upstream surge clamping stay below regulator abs-max Vin.")
    protection_impacted = bool(protection_changes or protection_notes)

    # ---- Domain 3: Boot / Reset / Debug ----
    boot_changes: list[dict[str, Any]] = []
    boot_notes: list[str] = []
    for cp in changed_parts:
        ref = cp["ref"]
        bp = before_parts.get(ref) or {}
        ap = after_parts.get(ref) or {}
        all_nets = set((bp.get("pins") or {}).values()) | set((ap.get("pins") or {}).values())
        tag = f"{ref} {bp.get('mpn', '')} {ap.get('mpn', '')} {' '.join(sorted(all_nets))}"
        if _BOOT_DEBUG_RE.search(tag) or bp.get("category") == "mcu" or ap.get("category") == "mcu":
            boot_changes.append(cp)

    # ---- Domain 4: Clock ----
    clock_changes: list[dict[str, Any]] = []
    clock_notes: list[str] = []
    b_hse_mhz = _detect_hse_mhz(before_enet.get("components") or {}) if before_enet else None
    a_hse_mhz = _detect_hse_mhz(after_enet.get("components") or {}) if after_enet else None
    for cp in changed_parts:
        ref = cp["ref"]
        bp = before_parts.get(ref) or {}
        ap = after_parts.get(ref) or {}
        all_nets = set((bp.get("pins") or {}).values()) | set((ap.get("pins") or {}).values())
        tag = f"{ref} {bp.get('category', '')} {ap.get('category', '')} {bp.get('mpn', '')} {ap.get('mpn', '')} {' '.join(sorted(all_nets))}"
        if bp.get("category") in {"crystal", "oscillator"} or ap.get("category") in {"crystal", "oscillator"} or _CLOCK_RE.search(tag):
            clock_changes.append(cp)
    if b_hse_mhz is not None and a_hse_mhz is not None and b_hse_mhz != a_hse_mhz:
        clock_notes.append(f"Primary MCU HSE crystal frequency changed: {b_hse_mhz} MHz -> {a_hse_mhz} MHz (reconfigure PLL dividers).")
    clock_impacted = bool(clock_changes or clock_notes)

    # ---- Domain 5: Interfaces ----
    interface_changes: list[dict[str, Any]] = []
    interface_notes: list[str] = []
    for cp in changed_parts:
        ref = cp["ref"]
        bp = before_parts.get(ref) or {}
        ap = after_parts.get(ref) or {}
        all_nets = set((bp.get("pins") or {}).values()) | set((ap.get("pins") or {}).values())
        tag = f"{ref} {bp.get('category', '')} {ap.get('category', '')} {bp.get('mpn', '')} {ap.get('mpn', '')} {' '.join(sorted(all_nets))}"
        if bp.get("category") in {"bus_ic", "connector", "rf_ic"} or ap.get("category") in {"bus_ic", "connector", "rf_ic"} or _INTERFACE_RE.search(tag):
            interface_changes.append(cp)
            if bp.get("max_speed_mbps") != ap.get("max_speed_mbps"):
                interface_notes.append(
                    f"Interface '{ref}' data rate changed ({bp.get('max_speed_mbps')} -> {ap.get('max_speed_mbps')} Mbps); re-verify impedance/termination."
                )
    interface_impacted = bool(interface_changes or interface_notes)

    # ---- Domain 6: MCU PinMux (calls mcu_pinmux_validator directly!) ----
    mcu_before = ""
    mcu_after = ""
    pin_diffs: list[dict[str, Any]] = []
    before_pm_passed: bool | None = None
    after_pm_passed: bool | None = None
    new_pm_errors: list[dict[str, Any]] = []
    resolved_pm_errors: list[dict[str, Any]] = []
    after_pm_validation: dict[str, Any] | None = None

    if before_enet is not None and after_enet is not None:
        eval_after_enet = after_enet
        b_des, mcu_before, b_m_pins = _extract_mcu_pin_map_from_enet(before_enet)
        a_des, mcu_after, a_m_pins = _extract_mcu_pin_map_from_enet(after_enet)
        if mcu_model and mcu_after and mcu_model.strip().upper() != mcu_after.strip().upper():
            eval_after_enet = copy.deepcopy(after_enet)
            for comp in (eval_after_enet.get("components") or {}).values():
                pr = comp.get("props") or {}
                if str(pr.get("Designator") or "").strip() == a_des:
                    pr["Manufacturer Part"] = mcu_model.strip()
                    pr["Value"] = mcu_model.strip()
                    pr.pop("Supplier Part", None)
            mcu_after = mcu_model.strip()
        elif mcu_model and not mcu_after:
            mcu_after = mcu_model.strip()

        b_pm = validate_mcu_and_board_pinmux(before_enet)
        a_pm = validate_mcu_and_board_pinmux(eval_after_enet)
        before_pm_passed = bool(b_pm.get("passed"))
        after_pm_passed = bool(a_pm.get("passed"))
        after_pm_validation = a_pm

        b_err_sigs = {(e.get("gate"), e.get("item"), e.get("msg")) for e in (b_pm.get("errors") or [])}
        a_err_sigs = {(e.get("gate"), e.get("item"), e.get("msg")) for e in (a_pm.get("errors") or [])}
        new_pm_errors = [e for e in (a_pm.get("errors") or []) if (e.get("gate"), e.get("item"), e.get("msg")) not in b_err_sigs]
        resolved_pm_errors = [e for e in (b_pm.get("errors") or []) if (e.get("gate"), e.get("item"), e.get("msg")) not in a_err_sigs]

        for pno in sorted(set(b_m_pins) | set(a_m_pins), key=lambda x: (int(x) if x.isdigit() else 9999, x)):
            bp_t = b_m_pins.get(pno)
            ap_t = a_m_pins.get(pno)
            if bp_t != ap_t:
                pin_diffs.append(
                    {
                        "mcu": a_des or b_des,
                        "pin": pno,
                        "before_name": bp_t[0] if bp_t else "",
                        "after_name": ap_t[0] if ap_t else "",
                        "before_net": bp_t[1] if bp_t else "",
                        "after_net": ap_t[1] if ap_t else "",
                    }
                )
    else:
        # Fallback MCU comparison for ArchitectureCandidate / part-list diffs
        for k in sorted(set(before_parts) | set(after_parts)):
            bp = before_parts.get(k) or {}
            ap = after_parts.get(k) or {}
            if bp.get("category") == "mcu" or ap.get("category") == "mcu" or "mcu" in k.lower():
                mcu_before = str(bp.get("mpn") or mcu_before)
                mcu_after = str(ap.get("mpn") or mcu_after)
        if mcu_model:
            mcu_after = mcu_model

    # Compare MCU architectural profiles (VCAP, pin count, ETH/QSPI peripherals)
    b_prof = _detect_mcu_profile(mcu_before, "") if mcu_before else None
    a_prof = _detect_mcu_profile(mcu_after, "") if mcu_after else None
    mcu_profile_diffs: dict[str, Any] = {}
    if b_prof and a_prof and b_prof.get("family") != a_prof.get("family"):
        mcu_profile_diffs = {
            "family_before": b_prof.get("family"),
            "family_after": a_prof.get("family"),
            "max_pins_before": b_prof.get("max_pins"),
            "max_pins_after": a_prof.get("max_pins"),
            "vcap_pins_before": sorted(b_prof.get("vcap_pins") or ()),
            "vcap_pins_after": sorted(a_prof.get("vcap_pins") or ()),
            "has_eth_before": b_prof.get("has_eth"),
            "has_eth_after": a_prof.get("has_eth"),
            "has_qspi_before": b_prof.get("has_qspi"),
            "has_qspi_after": a_prof.get("has_qspi"),
        }
        if set(b_prof.get("vcap_pins") or ()) != set(a_prof.get("vcap_pins") or ()):
            boot_notes.append(
                f"MCU core-LDO VCAP pins changed ({sorted(b_prof.get('vcap_pins') or ())} -> {sorted(a_prof.get('vcap_pins') or ())}); update VCAP stabilization capacitors."
            )
            power_impacted = True
        if b_prof.get("has_eth") and not a_prof.get("has_eth"):
            interface_notes.append(f"Target MCU '{mcu_after}' lacks Ethernet MAC peripheral present on '{mcu_before}'.")
            interface_impacted = True
        if b_prof.get("has_qspi") and not a_prof.get("has_qspi"):
            interface_notes.append(f"Target MCU '{mcu_after}' lacks QUADSPI peripheral present on '{mcu_before}'.")
            interface_impacted = True

    boot_impacted = bool(boot_changes or boot_notes)
    pinmux_impacted = bool(
        pin_diffs or new_pm_errors or (mcu_before and mcu_after and mcu_before.upper() != mcu_after.upper()) or (after_pm_passed is False)
    )

    # ---- Domain 7: Firmware Contract (`board_pins.h`) ----
    before_spec_sha: str | None = None
    after_spec_sha: str | None = None
    affected_fw_pins: list[dict[str, Any]] = []
    fw_findings: list[dict[str, Any]] = []
    fw_drift_detected = False

    if before_enet is not None:
        try:
            b_bundle = generate_handoff_bundle(before_enet)
            before_spec_sha = b_bundle["spec_sha256"]
            b_fw_pins = {p["label"]: p for p in b_bundle["hardware_spec"]["pins"]}
        except ValueError:
            b_fw_pins = {}
    else:
        b_fw_pins = {}

    if after_enet is not None:
        try:
            a_bundle = generate_handoff_bundle(after_enet)
            after_spec_sha = a_bundle["spec_sha256"]
            a_fw_pins = {p["label"]: p for p in a_bundle["hardware_spec"]["pins"]}
        except ValueError:
            a_fw_pins = {}
    else:
        a_fw_pins = {}

    for lbl in sorted(set(b_fw_pins) | set(a_fw_pins)):
        bf = b_fw_pins.get(lbl)
        af = a_fw_pins.get(lbl)
        if bf is None and af is not None:
            affected_fw_pins.append(
                {
                    "macro": f"BOARD_{lbl}",
                    "change": "added",
                    "before_pin": None,
                    "after_pin": af["pin"],
                    "net": af["net"],
                }
            )
        elif af is None and bf is not None:
            affected_fw_pins.append(
                {
                    "macro": f"BOARD_{lbl}",
                    "change": "removed",
                    "before_pin": bf["pin"],
                    "after_pin": None,
                    "net": bf["net"],
                }
            )
        elif bf is not None and af is not None and (bf["pin"] != af["pin"] or bf["net"] != af["net"]):
            affected_fw_pins.append(
                {
                    "macro": f"BOARD_{lbl}",
                    "change": "pin_reassigned",
                    "before_pin": bf["pin"],
                    "after_pin": af["pin"],
                    "before_net": bf["net"],
                    "after_net": af["net"],
                }
            )

    if before_spec_sha and after_spec_sha and before_spec_sha != after_spec_sha:
        fw_drift_detected = True

    if firmware_header_path is not None and after_enet is not None:
        fw_path = Path(firmware_header_path)
        fw_res = verify_firmware_pin_contract(
            after_enet,
            fw_path,
            expected_spec_sha256=after_spec_sha,
        )
        fw_findings = list(fw_res.get("findings") or [])
        if not fw_res.get("passed"):
            fw_drift_detected = True
        for fnd in fw_findings:
            code = str(fnd.get("code") or "")
            if code in {"PIN_NUMBER_MISMATCH", "FIRMWARE_PIN_ON_RESERVED", "FIRMWARE_PIN_DUPLICATE", "NET_NOT_IN_SCHEMATIC"}:
                item_lbl = str(fnd.get("item") or "").split(" ")[0]
                if not any(x["macro"] == f"BOARD_{item_lbl}" for x in affected_fw_pins):
                    affected_fw_pins.append(
                        {
                            "macro": f"BOARD_{item_lbl}" if not item_lbl.startswith("BOARD_") else item_lbl,
                            "change": code.lower(),
                            "detail": fnd.get("msg", ""),
                        }
                    )
    elif pin_diffs and not affected_fw_pins:
        for pd in pin_diffs:
            p_before = _parse_pin_code(pd["before_name"])
            p_after = _parse_pin_code(pd["after_name"])
            net_lbl = _sanitize_c_ident(pd["after_net"] or pd["before_net"] or f"PIN_{pd['pin']}")
            affected_fw_pins.append(
                {
                    "macro": f"BOARD_{net_lbl}",
                    "change": "pin_changed",
                    "before_pin": p_before[2] if p_before else pd["before_name"],
                    "after_pin": p_after[2] if p_after else pd["after_name"],
                    "before_net": pd["before_net"],
                    "after_net": pd["after_net"],
                }
            )

    # Check MCU memory/clock profile change impacting firmware even without pin changes
    if mcu_before and mcu_after and mcu_before.upper() != mcu_after.upper():
        b_hw = _resolve_mcu_hardware_profile(mcu_before)
        a_hw = _resolve_mcu_hardware_profile(mcu_after)
        if b_hw != a_hw:
            fw_drift_detected = True

    firmware_impacted = bool(affected_fw_pins or fw_drift_detected or clock_notes)

    # ---- Domain 8: Invalidated Evidence & Required Re-Checks ----
    invalidated: set[str] = set()
    rechecks: set[str] = set()

    if changed_parts:
        invalidated.add("BOM_AND_CPL")
        invalidated.add("SCHEMATIC_ERC_AND_DRC")
        rechecks.add("schematic_erc_and_drc")
    if package_changed_refs:
        invalidated.update({"PCB_PLACEMENT_AND_COURTYARD", "PCB_LAYOUT_AND_DRC", "NATIVE_FAB_BATCH", "PHYSICAL_FOOTPRINT_CONTRACT"})
        rechecks.update({"verify_candidate_physical_contract", "pcb_placement_and_courtyard_audit", "pcb_drc_and_fab_export"})
    if power_impacted:
        invalidated.update({"POWER_GRAPH_AND_DERATING", "THERMAL_AND_DECOUPLING_BUDGET", "PCB_POWER_LOOP_LAYOUT"})
        rechecks.update({"power_tree_and_fb_divider_verify", "capacitor_voltage_dc_bias_audit", "thermal_margin_recheck"})
    if protection_impacted:
        invalidated.add("SURGE_ESD_PROTECTION_AUDIT")
        rechecks.add("surge_tvs_and_fuse_derating_check")
    if boot_impacted:
        invalidated.add("BOOT_STRAP_AND_DEBUG_CONTRACT")
        rechecks.add("boot_reset_swd_vcap_verify")
    if clock_impacted:
        invalidated.update({"CLOCK_TREE_AND_XTAL_LOAD_CHECK", "FIRMWARE_CLOCK_CONFIG"})
        rechecks.update({"xtal_load_cap_and_gm_margin_check", "firmware_pll_clock_update"})
    if interface_impacted:
        invalidated.update({"INTERFACE_TOPOLOGY_AND_SI_BUDGET", "PCB_ROUTING_AND_IMPEDANCE"})
        rechecks.update({"interface_termination_and_impedance_check"})
    if pinmux_impacted:
        invalidated.add("MCU_PINMUX_VALIDATION")
        rechecks.add("mcu_pinmux_validate")
    if firmware_impacted:
        invalidated.add("FIRMWARE_PIN_CONTRACT")
        rechecks.add("regenerate_and_verify_board_pins_h")

    domains = {
        "power_tree": {
            "impacted": power_impacted,
            "rails_changed": power_rails_changed,
            "regulators_changed": regulators_changed,
            "feedback_divider_impact": fb_divider_impact,
            "decoupling_and_derating_impact": decap_derating_impact,
            "before_finding_count": len(before_pwr_findings),
            "after_finding_count": len(after_pwr_findings),
            "new_findings": new_pwr_findings,
        },
        "protection": {
            "impacted": protection_impacted,
            "changes": protection_changes,
            "notes": protection_notes,
        },
        "boot_reset_debug": {
            "impacted": boot_impacted,
            "changes": boot_changes,
            "notes": boot_notes,
        },
        "clock": {
            "impacted": clock_impacted,
            "before_hse_mhz": b_hse_mhz,
            "after_hse_mhz": a_hse_mhz,
            "changes": clock_changes,
            "notes": clock_notes,
        },
        "interfaces": {
            "impacted": interface_impacted,
            "changes": interface_changes,
            "notes": interface_notes,
        },
        "pinmux": {
            "impacted": pinmux_impacted,
            "mcu_before": mcu_before,
            "mcu_after": mcu_after,
            "mcu_profile_diffs": mcu_profile_diffs,
            "before_passed": before_pm_passed,
            "after_passed": after_pm_passed,
            "pin_diffs": pin_diffs,
            "new_errors": new_pm_errors,
            "resolved_errors": resolved_pm_errors,
            "after_validation": after_pm_validation,
        },
        "firmware": {
            "impacted": firmware_impacted,
            "drift_detected": fw_drift_detected,
            "header_path": str(firmware_header_path) if firmware_header_path is not None else None,
            "before_spec_sha256": before_spec_sha,
            "after_spec_sha256": after_spec_sha,
            "affected_pins": affected_fw_pins,
            "findings": fw_findings,
            "requires_board_pins_regen": bool(affected_fw_pins or fw_drift_detected),
        },
    }

    impacted_domains = sorted(k for k, v in domains.items() if v["impacted"])

    if new_pm_errors or new_pwr_findings or (after_pm_passed is False):
        severity = "CRITICAL"
    elif len(impacted_domains) >= 4 or (power_impacted and firmware_impacted):
        severity = "HIGH"
    elif len(impacted_domains) >= 2 or package_changed_refs:
        severity = "MEDIUM"
    elif impacted_domains or changed_parts:
        severity = "LOW"
    else:
        severity = "NONE"

    return {
        "summary": {
            "changed_part_count": len(changed_parts),
            "package_changed_count": len(package_changed_refs),
            "impacted_domain_count": len(impacted_domains),
            "severity": severity,
            "requires_schematic_recheck": bool(changed_parts),
            "requires_pcb_relayout": bool(package_changed_refs or power_impacted or interface_impacted),
            "requires_firmware_update": firmware_impacted,
            "before_ref": str(before_meta.get("architecture_id") or before_meta.get("name") or "before"),
            "after_ref": str(after_meta.get("architecture_id") or after_meta.get("name") or "after"),
        },
        "changed_parts": changed_parts,
        "package_changed_refs": sorted(set(package_changed_refs)),
        "impacted_domains": impacted_domains,
        "domains": domains,
        "invalidated_evidence": sorted(invalidated),
        "required_rechecks": sorted(rechecks),
    }
