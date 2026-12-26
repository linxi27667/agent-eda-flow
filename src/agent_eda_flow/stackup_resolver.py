"""Unified physical copper stackup model, multi-source stackup resolver, and layer-eligibility engine (`v6.0`).

Separates physical top-to-bottom copper layer order (`physical_index = 1..N`), EasyEDA Pro native
layer IDs (`1`, `15..24`, `2`), and electrical roles (`SIGNAL`, `PLANE`, `MIXED`).

Single source of truth consumed by `si_pi_engine`, `master_rules`, `board_plan`, and downstream
schematic/PCB builders so layer counts, presets, custom fab stackups, role swaps, and explicit
layer conflicts are handled identically everywhere with zero silent aliasing or downgrade.
"""

from __future__ import annotations

import fnmatch
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from .design_rules import (
    LAYER_CAPABILITY_MATRIX,
    SUPPORTED_LAYER_COUNTS,
    get_layer_capability,
)

VALID_LAYER_ROLES: frozenset[str] = frozenset({"SIGNAL", "PLANE", "MIXED"})
VALID_LAYER_POLARITIES: frozenset[str] = frozenset({"POSITIVE", "NEGATIVE"})
_UNSUPPORTED_VIA_TYPES: frozenset[str] = frozenset(
    {"blind", "buried", "blind_via", "buried_via", "blind_microvia", "microvia", "hdi_microvia"}
)
_MM_PER_MIL = 0.0254
_MIL_PER_OZ = 1.378

_GND_NAME_RE = re.compile(r"(?:^|_)(?:GND|AGND|DGND|PGND|VSS|VSSA|EARTH)(?:_|$)", re.IGNORECASE)
_PWR_NAME_RE = re.compile(r"(?:^|_)(?:PWR|POWER|VCC|VDD|3V3|5V|12V|24V|1V8|1V2)(?:_|$)", re.IGNORECASE)


def expected_eda_copper_layers(layer_count: int) -> tuple[int, ...]:
    """Return physical top-to-bottom EasyEDA Pro copper layer IDs `(1, 15..14+N-2, 2)` for `N` layers."""
    if isinstance(layer_count, bool) or not isinstance(layer_count, int) or layer_count < 2:
        raise ValueError(f"Copper layer count must be an integer >= 2, got {layer_count!r}")
    if layer_count == 2:
        return (1, 2)
    return (1, *range(15, 15 + layer_count - 2), 2)


def _physical_to_eda_id(physical_index: int, total_layers: int) -> int:
    if physical_index == 1:
        return 1
    if physical_index == total_layers:
        return 2
    return 13 + physical_index  # physical 2 -> 15 (Inner1), ..., physical N-1 -> 12 + N


def parse_layer_token(raw: Any, label: str = "layer") -> int:
    """Parse an integer EasyEDA copper ID or symbolic name (`top`, `bottom`, `inner1..inner10`, `l3..l11`)."""
    if isinstance(raw, bool):
        raise ValueError(f"{label}: boolean {raw!r} is not a valid copper layer ID")
    if isinstance(raw, int):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{label}: invalid layer identifier {raw!r}")
    key = raw.strip().lower()
    if key in {"top", "toplayer", "l1", "1"}:
        return 1
    if key in {"bottom", "bottomlayer", "bot", "l2_bot", "2"}:
        return 2
    m_inner = re.match(r"^inner(?:layer)?(\d+)$", key)
    if m_inner:
        idx = int(m_inner.group(1))
        if idx < 1:
            raise ValueError(f"{label}: inner layer index must be >= 1, got {raw!r}")
        return 14 + idx
    m_lx = re.match(r"^l(\d+)$", key)
    if m_lx:
        phys = int(m_lx.group(1))
        if phys >= 3:
            return 13 + phys
        raise ValueError(f"{label}: ambiguous symbolic layer {raw!r}; use 'top', 'bottom', 'inner1', or integer EDA ID")
    try:
        return int(key)
    except ValueError as exc:
        raise ValueError(f"{label}: unknown layer identifier {raw!r}") from exc


def _parse_layer_count_arg(layers: int | str) -> int:
    if isinstance(layers, bool):
        raise ValueError(f"layers must be an integer or '<N>L' string, got bool {layers!r}")
    if isinstance(layers, int):
        return layers
    if isinstance(layers, str):
        raw = layers.strip().upper()
        m = re.match(r"^(\d+)L?$", raw)
        if m:
            return int(m.group(1))
    raise ValueError(f"Invalid layer count specification {layers!r}; expected integer or '<N>L'")


def _require_supported_layer_count(n: int, *, context_msg: str = "") -> None:
    if n in SUPPORTED_LAYER_COUNTS:
        return
    cap = get_layer_capability(n)
    gap_summary = "; ".join(cap.gaps) if cap.gaps else cap.summary
    prefix = f"{context_msg}: " if context_msg else ""
    raise ValueError(
        f"{prefix}Layer count {n} ({cap.key}) is {cap.status.value}. "
        f"Supported copper layer counts are {list(SUPPORTED_LAYER_COUNTS)}. "
        f"Capability gap: {gap_summary}"
    )


@dataclass(frozen=True)
class PhysicalCopperLayer:
    """Physical top-to-bottom copper layer descriptor with dielectric, Er, role, and eligibility metadata."""

    physical_index: int
    eda_layer_id: int
    name: str
    role: str
    polarity: str = "POSITIVE"
    copper_oz: float = 1.0
    dielectric_above_mil: float | None = None
    dielectric_below_mil: float | None = None
    er_above: float | None = None
    er_below: float | None = None
    reference_layers: tuple[int, ...] = ()
    allowed_nets: tuple[str, ...] = ()
    region_constraints: tuple[dict[str, Any], ...] = ()
    plane_net_family: str | None = None

    def __post_init__(self) -> None:
        if isinstance(self.physical_index, bool) or not isinstance(self.physical_index, int) or self.physical_index < 1:
            raise ValueError(f"PhysicalCopperLayer.physical_index must be int >= 1, got {self.physical_index!r}")
        if isinstance(self.eda_layer_id, bool) or not isinstance(self.eda_layer_id, int):
            raise ValueError(f"PhysicalCopperLayer.eda_layer_id must be int, got {self.eda_layer_id!r}")
        if self.eda_layer_id not in {1, 2} and not (15 <= self.eda_layer_id <= 46):
            raise ValueError(
                f"PhysicalCopperLayer.eda_layer_id {self.eda_layer_id} is not a valid EasyEDA copper layer ID (1, 2, or 15..46)"
            )
        role_u = str(self.role or "").strip().upper()
        if role_u not in VALID_LAYER_ROLES:
            raise ValueError(
                f"PhysicalCopperLayer({self.name!r}).role must be one of {sorted(VALID_LAYER_ROLES)}, got {self.role!r}"
            )
        object.__setattr__(self, "role", role_u)
        pol_u = str(self.polarity or "POSITIVE").strip().upper()
        if pol_u not in VALID_LAYER_POLARITIES:
            raise ValueError(
                f"PhysicalCopperLayer({self.name!r}).polarity must be one of {sorted(VALID_LAYER_POLARITIES)}, got {self.polarity!r}"
            )
        object.__setattr__(self, "polarity", pol_u)
        if isinstance(self.copper_oz, bool) or not isinstance(self.copper_oz, (int, float)) or not math.isfinite(self.copper_oz) or self.copper_oz <= 0:
            raise ValueError(f"PhysicalCopperLayer({self.name!r}).copper_oz must be positive finite, got {self.copper_oz!r}")
        object.__setattr__(self, "copper_oz", float(self.copper_oz))
        for fname in ("dielectric_above_mil", "dielectric_below_mil", "er_above", "er_below"):
            v = getattr(self, fname)
            if v is not None:
                if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0:
                    raise ValueError(f"PhysicalCopperLayer({self.name!r}).{fname} must be positive finite or None, got {v!r}")
                object.__setattr__(self, fname, float(v))
        object.__setattr__(self, "reference_layers", tuple(int(x) for x in self.reference_layers))
        object.__setattr__(self, "allowed_nets", tuple(str(x).strip() for x in self.allowed_nets if str(x).strip()))
        object.__setattr__(self, "region_constraints", tuple(dict(rc) for rc in self.region_constraints))

    @property
    def is_outer(self) -> bool:
        return self.eda_layer_id in {1, 2}

    @property
    def is_routable(self) -> bool:
        return self.role in {"SIGNAL", "MIXED"}

    @property
    def is_plane(self) -> bool:
        return self.role == "PLANE"

    @property
    def copper_thickness_mil(self) -> float:
        return round(self.copper_oz * _MIL_PER_OZ, 4)

    def allows_net(self, net_name: str | None) -> bool:
        if not net_name or not self.allowed_nets:
            return True
        u = net_name.strip().upper()
        return any(fnmatch.fnmatchcase(u, pat.upper()) for pat in self.allowed_nets)

    def allows_region(self, region_name: str | None, net_name: str | None = None) -> bool:
        if not region_name or not self.region_constraints:
            return True
        r_low = region_name.strip().lower()
        for rc in self.region_constraints:
            rc_reg = str(rc.get("region") or rc.get("name") or "").strip().lower()
            if rc_reg and rc_reg != "*" and rc_reg != r_low:
                continue
            prohibit = {str(p).strip().upper() for p in (rc.get("prohibit") or ())}
            if prohibit & {"TRACK", "ROUTE", "SIGNAL", "ALL"}:
                return False
            allowed = rc.get("allowed_nets")
            if allowed and net_name:
                u = net_name.strip().upper()
                if not any(fnmatch.fnmatchcase(u, str(pat).strip().upper()) for pat in allowed):
                    return False
        return True

    def to_dict(self) -> dict[str, Any]:
        return {
            "physical_index": self.physical_index,
            "eda_layer_id": self.eda_layer_id,
            "name": self.name,
            "role": self.role,
            "polarity": self.polarity,
            "copper_oz": self.copper_oz,
            "dielectric_above_mil": self.dielectric_above_mil,
            "dielectric_below_mil": self.dielectric_below_mil,
            "er_above": self.er_above,
            "er_below": self.er_below,
            "reference_layers": list(self.reference_layers),
            "allowed_nets": list(self.allowed_nets),
            "region_constraints": [dict(rc) for rc in self.region_constraints],
            "plane_net_family": self.plane_net_family,
        }


@dataclass(frozen=True)
class ViaCapability:
    """Drill/via capability spanning physical copper layers `[start_physical .. end_physical]`."""

    via_type: str
    start_physical: int
    end_physical: int
    min_drill_mil: float
    min_od_mil: float
    vippo_allowed: bool
    supported: bool
    unsupported_reason: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.via_type, str) or not self.via_type.strip():
            raise ValueError("ViaCapability.via_type must be a non-empty string")
        object.__setattr__(self, "via_type", self.via_type.strip())
        if self.start_physical < 1 or self.end_physical < self.start_physical:
            raise ValueError(
                f"ViaCapability invalid physical span {self.start_physical}..{self.end_physical}"
            )
        if self.min_drill_mil <= 0 or self.min_od_mil <= self.min_drill_mil:
            raise ValueError(
                f"ViaCapability requires 0 < min_drill_mil < min_od_mil, got drill={self.min_drill_mil}, od={self.min_od_mil}"
            )
        if not self.supported and not self.unsupported_reason:
            object.__setattr__(
                self,
                "unsupported_reason",
                f"Via type '{self.via_type}' ({self.start_physical}..{self.end_physical}) is UNSUPPORTED.",
            )

    def spans_physical(self, physical_index: int) -> bool:
        return self.supported and self.start_physical <= physical_index <= self.end_physical

    def to_dict(self) -> dict[str, Any]:
        return {
            "via_type": self.via_type,
            "start_physical": self.start_physical,
            "end_physical": self.end_physical,
            "min_drill_mil": self.min_drill_mil,
            "min_od_mil": self.min_od_mil,
            "vippo_allowed": self.vippo_allowed,
            "supported": self.supported,
            "unsupported_reason": self.unsupported_reason,
        }


def _recompute_reference_layers(
    layers: Sequence[PhysicalCopperLayer],
) -> tuple[PhysicalCopperLayer, ...]:
    """Recompute immediately adjacent `PLANE` reference layer IDs for every physical copper layer."""
    n = len(layers)
    updated: list[PhysicalCopperLayer] = []
    for i, layer in enumerate(layers):
        refs: list[int] = []
        if i > 0 and layers[i - 1].role == "PLANE":
            refs.append(layers[i - 1].eda_layer_id)
        if i + 1 < n and layers[i + 1].role == "PLANE":
            refs.append(layers[i + 1].eda_layer_id)
        updated.append(replace(layer, reference_layers=tuple(refs)))
    return tuple(updated)


@dataclass(frozen=True)
class ResolvedStackup:
    """Complete resolved physical stackup shared across SI/PI, rules, board-plan, and layout flows."""

    code: str
    vendor: str
    description: str
    layer_count: int
    board_thickness_mm: float
    copper_layers: tuple[PhysicalCopperLayer, ...]
    via_capabilities: tuple[ViaCapability, ...]
    source: str = "builtin_preset"
    is_custom: bool = False
    evidence_status: str = "VALID"
    invalidated_evidence: tuple[str, ...] = ()
    assumptions: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.copper_layers:
            raise ValueError("ResolvedStackup requires at least 2 physical copper layers")
        if self.layer_count != len(self.copper_layers):
            raise ValueError(
                f"ResolvedStackup({self.code!r}): layer_count={self.layer_count} != len(copper_layers)={len(self.copper_layers)}"
            )
        phys_indices = [layer.physical_index for layer in self.copper_layers]
        if phys_indices != list(range(1, self.layer_count + 1)):
            raise ValueError(
                f"ResolvedStackup({self.code!r}): physical_index must be 1..{self.layer_count}, got {phys_indices}"
            )
        eda_ids = [layer.eda_layer_id for layer in self.copper_layers]
        if len(set(eda_ids)) != len(eda_ids):
            raise ValueError(f"ResolvedStackup({self.code!r}): duplicate eda_layer_id values in {eda_ids}")

    @property
    def eda_layer_ids(self) -> tuple[int, ...]:
        return tuple(layer.eda_layer_id for layer in self.copper_layers)

    @property
    def eda_layer_id_set(self) -> frozenset[int]:
        return frozenset(layer.eda_layer_id for layer in self.copper_layers)

    @property
    def signal_layer_ids(self) -> tuple[int, ...]:
        return tuple(layer.eda_layer_id for layer in self.copper_layers if layer.is_routable)

    @property
    def plane_layer_ids(self) -> tuple[int, ...]:
        return tuple(layer.eda_layer_id for layer in self.copper_layers if layer.is_plane)

    @property
    def mixed_layer_ids(self) -> tuple[int, ...]:
        return tuple(layer.eda_layer_id for layer in self.copper_layers if layer.role == "MIXED")

    @property
    def outer_cu_oz(self) -> float:
        return self.copper_layers[0].copper_oz

    @property
    def inner_cu_oz(self) -> float:
        inners = [layer.copper_oz for layer in self.copper_layers if not layer.is_outer]
        return inners[0] if inners else 0.0

    @property
    def prepreg_h_mil(self) -> float:
        h = self.copper_layers[0].dielectric_below_mil
        if h is None:
            raise ValueError(f"ResolvedStackup({self.code!r}): missing L1 dielectric_below_mil")
        return h

    @property
    def er(self) -> float:
        e = self.copper_layers[0].er_below
        if e is None:
            raise ValueError(f"ResolvedStackup({self.code!r}): missing L1 er_below")
        return e

    def get_layer_by_eda_id(self, eda_layer_id: int) -> PhysicalCopperLayer:
        for layer in self.copper_layers:
            if layer.eda_layer_id == eda_layer_id:
                return layer
        raise ValueError(
            f"Layer ID {eda_layer_id} not found in stackup {self.code!r}; "
            f"available EDA copper layer IDs: {list(self.eda_layer_ids)}"
        )

    def get_layer_by_physical_index(self, physical_index: int) -> PhysicalCopperLayer:
        if 1 <= physical_index <= self.layer_count:
            return self.copper_layers[physical_index - 1]
        raise ValueError(
            f"Physical layer index {physical_index} out of range 1..{self.layer_count} for stackup {self.code!r}"
        )

    def reachable_eda_layers(self) -> tuple[int, ...]:
        """Return EDA layer IDs reachable via at least one supported `ViaCapability` (or outer access)."""
        supported_vias = [vc for vc in self.via_capabilities if vc.supported]
        if not supported_vias:
            return tuple(layer.eda_layer_id for layer in self.copper_layers if layer.is_outer)
        out: list[int] = []
        for layer in self.copper_layers:
            if layer.is_outer or any(vc.spans_physical(layer.physical_index) for vc in supported_vias):
                out.append(layer.eda_layer_id)
        return tuple(out)

    def get_cross_section(self, eda_layer_id: int) -> dict[str, Any]:
        """Return electromagnetic cross-section geometry for ANY physical copper layer (outer or inner)."""
        layer = self.get_layer_by_eda_id(eda_layer_id)
        idx = layer.physical_index - 1

        # Compute exact vertical distance & Er to nearest PLANE above and below (supports dual-stripline!)
        ref_above_id: int | None = None
        ref_above_h: float | None = None
        ref_above_er: float | None = None
        if idx > 0:
            acc_h = 0.0
            weighted_er = 0.0
            d_sum = 0.0
            for j in range(idx - 1, -1, -1):
                gap_h = self.copper_layers[j].dielectric_below_mil or 0.0
                gap_er = self.copper_layers[j].er_below or self.er
                acc_h += gap_h
                weighted_er += gap_h * gap_er
                d_sum += gap_h
                if self.copper_layers[j].role == "PLANE":
                    ref_above_id = self.copper_layers[j].eda_layer_id
                    ref_above_h = round(acc_h, 3)
                    ref_above_er = round(weighted_er / max(1e-6, d_sum), 3)
                    break
                acc_h += self.copper_layers[j].copper_thickness_mil

        ref_below_id: int | None = None
        ref_below_h: float | None = None
        ref_below_er: float | None = None
        if idx < self.layer_count - 1:
            acc_h = 0.0
            weighted_er = 0.0
            d_sum = 0.0
            for j in range(idx, self.layer_count - 1):
                gap_h = self.copper_layers[j].dielectric_below_mil or 0.0
                gap_er = self.copper_layers[j].er_below or self.er
                acc_h += gap_h
                weighted_er += gap_h * gap_er
                d_sum += gap_h
                nxt = self.copper_layers[j + 1]
                if nxt.role == "PLANE":
                    ref_below_id = nxt.eda_layer_id
                    ref_below_h = round(acc_h, 3)
                    ref_below_er = round(weighted_er / max(1e-6, d_sum), 3)
                    break
                acc_h += nxt.copper_thickness_mil

        if layer.is_outer:
            adj_h = layer.dielectric_below_mil if layer.physical_index == 1 else layer.dielectric_above_mil
            adj_er = layer.er_below if layer.physical_index == 1 else layer.er_above
            has_adj_ref = bool(layer.reference_layers)
            if has_adj_ref:
                mode = "microstrip"
                eff_h = adj_h
                eff_er = adj_er
            elif self.layer_count == 2:
                mode = "microstrip_2l_return"
                eff_h = adj_h
                eff_er = adj_er
            else:
                mode = "unreferenced_outer"
                eff_h = ref_below_h if layer.physical_index == 1 else ref_above_h
                eff_er = ref_below_er if layer.physical_index == 1 else ref_above_er
        else:
            if ref_above_h is not None and ref_below_h is not None:
                mode = (
                    "stripline"
                    if abs(ref_above_h - ref_below_h) <= 0.25
                    else "asymmetric_stripline"
                )
                eff_h = round(min(ref_above_h, ref_below_h), 3)
                eff_er = round(
                    ((ref_above_er or self.er) * ref_below_h + (ref_below_er or self.er) * ref_above_h)
                    / max(1e-6, ref_above_h + ref_below_h),
                    3,
                )
            elif ref_above_h is not None or ref_below_h is not None:
                mode = "embedded_microstrip"
                eff_h = ref_above_h if ref_above_h is not None else ref_below_h
                eff_er = ref_above_er if ref_above_er is not None else ref_below_er
            else:
                mode = "unreferenced_inner"
                eff_h = layer.dielectric_above_mil or layer.dielectric_below_mil
                eff_er = layer.er_above or layer.er_below

        return {
            "stackup": self.code,
            "vendor": self.vendor,
            "layers": self.layer_count,
            "eda_layer_id": layer.eda_layer_id,
            "physical_index": layer.physical_index,
            "layer_name": layer.name,
            "role": layer.role,
            "polarity": layer.polarity,
            "is_outer": layer.is_outer,
            "geometry_mode": mode,
            "copper_oz": layer.copper_oz,
            "copper_thickness_mil": layer.copper_thickness_mil,
            "dielectric_above_mil": layer.dielectric_above_mil,
            "dielectric_below_mil": layer.dielectric_below_mil,
            "er_above": layer.er_above,
            "er_below": layer.er_below,
            "adjacent_reference_layers": list(layer.reference_layers),
            "ref_above_eda_id": ref_above_id,
            "ref_above_h_mil": ref_above_h,
            "ref_above_er": ref_above_er,
            "ref_below_eda_id": ref_below_id,
            "ref_below_h_mil": ref_below_h,
            "ref_below_er": ref_below_er,
            "effective_h_mil": eff_h,
            "effective_er": eff_er,
            "evidence_status": self.evidence_status,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "vendor": self.vendor,
            "description": self.description,
            "layer_count": self.layer_count,
            "board_thickness_mm": self.board_thickness_mm,
            "eda_layer_ids": list(self.eda_layer_ids),
            "signal_layer_ids": list(self.signal_layer_ids),
            "plane_layer_ids": list(self.plane_layer_ids),
            "copper_layers": [layer.to_dict() for layer in self.copper_layers],
            "via_capabilities": [vc.to_dict() for vc in self.via_capabilities],
            "source": self.source,
            "is_custom": self.is_custom,
            "evidence_status": self.evidence_status,
            "invalidated_evidence": list(self.invalidated_evidence),
            "assumptions": list(self.assumptions),
        }


# ---------------------------------------------------------------------------
# Built-in 22 JLCPCB Stackup Presets (complete physical top-to-bottom model)
# ---------------------------------------------------------------------------

_DEFAULT_LAYER_LAYOUTS: dict[int, tuple[tuple[str, str, str | None], ...]] = {
    # (name, role, plane_net_family) ordered physical_index 1..N
    2: (
        ("L1_TOP", "SIGNAL", None),
        ("L2_BOT", "SIGNAL", None),
    ),
    4: (
        ("L1_TOP", "SIGNAL", None),
        ("L2_GND", "PLANE", "GND"),
        ("L3_PWR", "PLANE", "POWER"),
        ("L4_BOT", "SIGNAL", None),
    ),
    6: (
        ("L1_TOP", "SIGNAL", None),
        ("L2_GND", "PLANE", "GND"),
        ("L3_SIG1", "SIGNAL", None),
        ("L4_PWR", "PLANE", "POWER"),
        ("L5_GND", "PLANE", "GND"),
        ("L6_BOT", "SIGNAL", None),
    ),
    8: (
        ("L1_TOP", "SIGNAL", None),
        ("L2_GND", "PLANE", "GND"),
        ("L3_SIG1", "SIGNAL", None),
        ("L4_SIG2", "SIGNAL", None),
        ("L5_PWR", "PLANE", "POWER"),
        ("L6_SIG3", "SIGNAL", None),
        ("L7_GND", "PLANE", "GND"),
        ("L8_BOT", "SIGNAL", None),
    ),
    10: (
        ("L1_TOP", "SIGNAL", None),
        ("L2_GND", "PLANE", "GND"),
        ("L3_SIG1", "SIGNAL", None),
        ("L4_SIG2", "SIGNAL", None),
        ("L5_GND", "PLANE", "GND"),
        ("L6_PWR", "PLANE", "POWER"),
        ("L7_SIG3", "SIGNAL", None),
        ("L8_SIG4", "SIGNAL", None),
        ("L9_GND", "PLANE", "GND"),
        ("L10_BOT", "SIGNAL", None),
    ),
    12: (
        ("L1_TOP", "SIGNAL", None),
        ("L2_GND", "PLANE", "GND"),
        ("L3_SIG1", "SIGNAL", None),
        ("L4_SIG2", "SIGNAL", None),
        ("L5_PWR1", "PLANE", "POWER"),
        ("L6_PWR2", "PLANE", "POWER"),
        ("L7_GND2", "PLANE", "GND"),
        ("L8_SIG3", "SIGNAL", None),
        ("L9_GND3", "PLANE", "GND"),
        ("L10_SIG4", "SIGNAL", None),
        ("L11_GND4", "PLANE", "GND"),
        ("L12_BOT", "SIGNAL", None),
    ),
}


@dataclass(frozen=True)
class _BuiltinPresetSeed:
    code: str
    layers: int
    thickness_mm: float
    description: str
    prepreg_h_mil: float
    er: float
    outer_cu_oz: float
    inner_cu_oz: float
    # Optional explicit symmetric inner dielectric intervals (length = layers - 3 for >= 4L)
    inner_dielectrics: tuple[tuple[float, float], ...] = ()


_BUILTIN_PRESET_SEEDS: tuple[_BuiltinPresetSeed, ...] = (
    # 4L (canonical default JLC04161H-7628 first)
    _BuiltinPresetSeed(
        "JLC04161H-7628", 4, 1.6,
        "JLCPCB Default Free/Standard 4-Layer 1.6mm (7628 Prepreg 0.2104mm / 8.28 mil, Er=4.4)",
        8.28, 4.4, 1.0, 0.5, ((41.93, 4.6),),
    ),
    _BuiltinPresetSeed(
        "JLC04161H-3313", 4, 1.6,
        "JLCPCB High-Speed Fine-Line 4-Layer 1.6mm (3313 Prepreg 0.0994mm / 3.91 mil, Er=4.1)",
        3.91, 4.1, 1.0, 0.5, ((49.80, 4.6),),
    ),
    _BuiltinPresetSeed(
        "JLC04161H-1080", 4, 1.6,
        "JLCPCB Ultra-Thin Prepreg 4-Layer 1.6mm (1080 Prepreg 0.0764mm / 3.01 mil, Er=3.91)",
        3.01, 3.91, 1.0, 0.5, ((51.60, 4.6),),
    ),
    _BuiltinPresetSeed(
        "JLC04161H-2116", 4, 1.6,
        "JLCPCB Balanced 4-Layer 1.6mm (2116 Prepreg 0.1168mm / 4.60 mil, Er=4.16)",
        4.60, 4.16, 1.0, 0.5, ((48.42, 4.6),),
    ),
    _BuiltinPresetSeed(
        "JLC04121H-7628", 4, 1.2,
        "JLCPCB 4-Layer 1.2mm Standard (7628 Prepreg 0.2104mm / 8.28 mil, Er=4.4)",
        8.28, 4.4, 1.0, 0.5, ((26.55, 4.6),),
    ),
    _BuiltinPresetSeed(
        "JLC04121H-3313", 4, 1.2,
        "JLCPCB 4-Layer 1.2mm High-Speed (3313 Prepreg 0.0994mm / 3.91 mil, Er=4.1)",
        3.91, 4.1, 1.0, 0.5, ((35.29, 4.6),),
    ),
    _BuiltinPresetSeed(
        "JLC04101H-3313", 4, 1.0,
        "JLCPCB 4-Layer 1.0mm Compact High-Speed (3313 Prepreg 0.0994mm / 3.91 mil, Er=4.1)",
        3.91, 4.1, 1.0, 0.5, ((27.42, 4.6),),
    ),
    _BuiltinPresetSeed(
        "JLC04101H-1080", 4, 1.0,
        "JLCPCB 4-Layer 1.0mm Fine-Pitch (1080 Prepreg 0.0764mm / 3.01 mil, Er=3.91)",
        3.01, 3.91, 1.0, 0.5, ((29.22, 4.6),),
    ),
    _BuiltinPresetSeed(
        "JLC04081H-3313", 4, 0.8,
        "JLCPCB 4-Layer 0.8mm Slim Module (3313 Prepreg 0.0994mm / 3.91 mil, Er=4.1)",
        3.91, 4.1, 1.0, 0.5, ((19.55, 4.6),),
    ),
    _BuiltinPresetSeed(
        "JLC04162H-7628-2OZ", 4, 1.6,
        "JLCPCB Heavy-Power 4-Layer 1.6mm 2oz Outer / 1oz Inner (7628 Prepreg 8.28 mil, Er=4.4)",
        8.28, 4.4, 2.0, 1.0, ((38.17, 4.6),),
    ),
    # 2L (canonical default JLC-2L-1.6MM first)
    _BuiltinPresetSeed(
        "JLC-2L-1.6MM", 2, 1.6,
        "JLCPCB Standard 2-Layer 1.6mm FR-4 (Core 59.0 mil, Er=4.5)",
        59.0, 4.5, 1.0, 0.0,
    ),
    _BuiltinPresetSeed(
        "JLC-2L-1.2MM", 2, 1.2,
        "JLCPCB Standard 2-Layer 1.2mm FR-4 (Core 44.0 mil, Er=4.5)",
        44.0, 4.5, 1.0, 0.0,
    ),
    _BuiltinPresetSeed(
        "JLC-2L-1.0MM", 2, 1.0,
        "JLCPCB Compact 2-Layer 1.0mm FR-4 (Core 36.5 mil, Er=4.5)",
        36.5, 4.5, 1.0, 0.0,
    ),
    _BuiltinPresetSeed(
        "JLC-2L-0.8MM", 2, 0.8,
        "JLCPCB Thin 2-Layer 0.8mm FR-4 (Core 28.7 mil, Er=4.5)",
        28.7, 4.5, 1.0, 0.0,
    ),
    # 6L (canonical default JLC06161H-3313 first)
    _BuiltinPresetSeed(
        "JLC06161H-3313", 6, 1.6,
        "JLCPCB High-Density 6-Layer 1.6mm (3313 Prepreg 3.91 mil, Er=4.1)",
        3.91, 4.1, 1.0, 0.5, ((19.69, 4.5), (10.28, 4.2), (19.69, 4.5)),
    ),
    _BuiltinPresetSeed(
        "JLC06161H-2116", 6, 1.6,
        "JLCPCB Standard 6-Layer 1.6mm (2116 Prepreg 4.55 mil, Er=4.16)",
        4.55, 4.16, 1.0, 0.5, ((19.69, 4.5), (9.00, 4.2), (19.69, 4.5)),
    ),
    _BuiltinPresetSeed(
        "JLC06161H-1080", 6, 1.6,
        "JLCPCB Fine-BGA/DDR 6-Layer 1.6mm (1080 Prepreg 3.01 mil, Er=3.91)",
        3.01, 3.91, 1.0, 0.5, ((21.65, 4.5), (8.16, 4.1), (21.65, 4.5)),
    ),
    # 8L (canonical default JLC08161H-3313 first)
    _BuiltinPresetSeed(
        "JLC08161H-3313", 8, 1.6,
        "JLCPCB High-Speed SoC 8-Layer 1.6mm (3313 Prepreg 3.91 mil, Er=4.1, 1oz/0.5oz)",
        3.91, 4.1, 1.0, 0.5,
        ((7.87, 4.4), (9.84, 4.2), (12.86, 4.5), (9.84, 4.2), (7.87, 4.4)),
    ),
    _BuiltinPresetSeed(
        "JLC08161H-2116", 8, 1.6,
        "JLCPCB Balanced 8-Layer 1.6mm (2116 Prepreg 4.55 mil, Er=4.16, 1oz/0.5oz)",
        4.55, 4.16, 1.0, 0.5,
        ((7.87, 4.4), (9.05, 4.2), (13.16, 4.5), (9.05, 4.2), (7.87, 4.4)),
    ),
    # 10L (canonical default JLC10161H-3313)
    _BuiltinPresetSeed(
        "JLC10161H-3313", 10, 1.6,
        "JLCPCB High-Density SoC/DDR 10-Layer 1.6mm (3313 Prepreg 3.91 mil, Er=4.1, 1oz/0.5oz)",
        3.91, 4.1, 1.0, 0.5,
        ((5.91, 4.4), (7.09, 4.2), (5.91, 4.4), (8.98, 4.5), (5.91, 4.4), (7.09, 4.2), (5.91, 4.4)),
    ),
    # 12L (canonical default JLC12161H-3313 first, then JLC12161H-1080)
    _BuiltinPresetSeed(
        "JLC12161H-3313", 12, 1.6,
        "JLCPCB Flagship SoC/LPDDR5/PCIe3 12-Layer 1.6mm (3313 Prepreg 3.91 mil, Er=4.1, 1oz/0.5oz)",
        3.91, 4.1, 1.0, 0.5,
        (
            (4.72, 4.4), (5.12, 4.2), (4.72, 4.4), (5.12, 4.2),
            (6.02, 4.5),
            (5.12, 4.2), (4.72, 4.4), (5.12, 4.2), (4.72, 4.4),
        ),
    ),
    _BuiltinPresetSeed(
        "JLC12161H-1080", 12, 1.6,
        "JLCPCB Ultra-Fine-Line 12-Layer 1.6mm (1080 Prepreg 3.01 mil, Er=3.91, 1oz/0.5oz)",
        3.01, 3.91, 1.0, 0.5,
        (
            (4.72, 4.4), (5.51, 4.2), (4.72, 4.4), (5.51, 4.2),
            (6.24, 4.5),
            (5.51, 4.2), (4.72, 4.4), (5.51, 4.2), (4.72, 4.4),
        ),
    ),
)


def _default_via_capabilities(layer_count: int) -> tuple[ViaCapability, ...]:
    is_six_plus = layer_count >= 6
    vias = [
        ViaCapability(
            via_type="through_hole",
            start_physical=1,
            end_physical=layer_count,
            min_drill_mil=8.0 if is_six_plus else 12.0,
            min_od_mil=14.0 if is_six_plus else 24.0,
            vippo_allowed=is_six_plus,
            supported=True,
        ),
    ]
    if is_six_plus:
        vias.append(
            ViaCapability(
                via_type="vippo_bga_through",
                start_physical=1,
                end_physical=layer_count,
                min_drill_mil=8.0,
                min_od_mil=14.0,
                vippo_allowed=True,
                supported=True,
            )
        )
    vias.append(
        ViaCapability(
            via_type="blind_microvia",
            start_physical=1,
            end_physical=2,
            min_drill_mil=4.0,
            min_od_mil=10.0,
            vippo_allowed=False,
            supported=False,
            unsupported_reason=LAYER_CAPABILITY_MATRIX["BLIND_BURIED_VIA"].summary,
        )
    )
    return tuple(vias)


def _build_builtin_resolved_stackup(seed: _BuiltinPresetSeed) -> ResolvedStackup:
    layout = _DEFAULT_LAYER_LAYOUTS[seed.layers]
    if seed.layers == 2:
        gaps: list[tuple[float, float]] = [(seed.prepreg_h_mil, seed.er)]
    else:
        gaps = [(seed.prepreg_h_mil, seed.er), *seed.inner_dielectrics, (seed.prepreg_h_mil, seed.er)]
    assert len(gaps) == seed.layers - 1

    raw_layers: list[PhysicalCopperLayer] = []
    for idx, (lname, role, fam) in enumerate(layout):
        phys = idx + 1
        eda_id = _physical_to_eda_id(phys, seed.layers)
        cu_oz = seed.outer_cu_oz if phys in {1, seed.layers} else seed.inner_cu_oz
        d_above, er_above = (None, None) if idx == 0 else gaps[idx - 1]
        d_below, er_below = (None, None) if idx == seed.layers - 1 else gaps[idx]
        raw_layers.append(
            PhysicalCopperLayer(
                physical_index=phys,
                eda_layer_id=eda_id,
                name=lname,
                role=role,
                polarity="POSITIVE",
                copper_oz=cu_oz,
                dielectric_above_mil=d_above,
                dielectric_below_mil=d_below,
                er_above=er_above,
                er_below=er_below,
                plane_net_family=fam,
            )
        )
    copper_layers = _recompute_reference_layers(raw_layers)
    return ResolvedStackup(
        code=seed.code,
        vendor="JLCPCB",
        description=seed.description,
        layer_count=seed.layers,
        board_thickness_mm=seed.thickness_mm,
        copper_layers=copper_layers,
        via_capabilities=_default_via_capabilities(seed.layers),
        source="builtin_preset",
        is_custom=False,
    )


BUILTIN_RESOLVED_STACKUPS: dict[str, ResolvedStackup] = {
    seed.code: _build_builtin_resolved_stackup(seed) for seed in _BUILTIN_PRESET_SEEDS
}

_BUILTIN_BY_UPPER: dict[str, ResolvedStackup] = {
    k.upper(): v for k, v in BUILTIN_RESOLVED_STACKUPS.items()
}


def list_stackup_candidates(layers: int | str) -> list[ResolvedStackup]:
    """Return all built-in qualified stackup presets matching `layers` exactly (canonical default first).

    Raises `ValueError` for unsupported layer counts (`1, 3, 5, 14, 16, 32`, etc.) instead of
    silently aliasing or downgrading.
    """
    n = _parse_layer_count_arg(layers)
    _require_supported_layer_count(n, context_msg="list_stackup_candidates")
    cands = [st for st in BUILTIN_RESOLVED_STACKUPS.values() if st.layer_count == n]
    if not cands:
        raise ValueError(
            f"No built-in stackup presets available for {n}-layer process (UNSUPPORTED gap)."
        )
    return cands


def _parse_custom_stackup(
    raw: Mapping[str, Any] | ResolvedStackup,
    *,
    fallback_code: str | None = None,
) -> ResolvedStackup:
    if isinstance(raw, ResolvedStackup):
        _require_supported_layer_count(raw.layer_count, context_msg="custom_stackup")
        return raw
    if not isinstance(raw, Mapping):
        raise ValueError(f"custom_stackup must be a dict or ResolvedStackup, got {type(raw).__name__}")

    code = str(raw.get("code") or fallback_code or "").strip()
    if not code:
        raise ValueError("custom_stackup requires a non-empty 'code' string")
    vendor = str(raw.get("vendor") or "CUSTOM").strip()
    description = str(raw.get("description") or f"Custom {vendor} stackup {code}").strip()

    raw_layers = raw.get("copper_layers")
    if not isinstance(raw_layers, Sequence) or isinstance(raw_layers, (str, bytes)) or len(raw_layers) < 1:
        raise ValueError("custom_stackup.copper_layers must be a non-empty list of copper layer objects")

    n = len(raw_layers)
    _require_supported_layer_count(n, context_msg=f"custom_stackup '{code}'")

    raw_dielectrics = raw.get("dielectrics")
    diel_pairs: list[tuple[float, float]] | None = None
    if raw_dielectrics is not None:
        if not isinstance(raw_dielectrics, Sequence) or len(raw_dielectrics) != n - 1:
            raise ValueError(
                f"custom_stackup.dielectrics must contain exactly {n - 1} intervals for {n} copper layers"
            )
        diel_pairs = []
        for idx_d, d_item in enumerate(raw_dielectrics):
            if not isinstance(d_item, Mapping):
                raise ValueError(f"custom_stackup.dielectrics[{idx_d}] must be an object")
            th = d_item.get("thickness_mil")
            if th is None and d_item.get("thickness_mm") is not None:
                th = round(float(d_item["thickness_mm"]) / _MM_PER_MIL, 4)
            er_v = d_item.get("er", d_item.get("dk"))
            if th is None or er_v is None:
                raise ValueError(
                    f"custom_stackup.dielectrics[{idx_d}] requires thickness_mil (or thickness_mm) and er"
                )
            th_f, er_f = float(th), float(er_v)
            if th_f <= 0 or er_f <= 0:
                raise ValueError(
                    f"custom_stackup.dielectrics[{idx_d}] thickness and er must be positive"
                )
            diel_pairs.append((th_f, er_f))

    # Pre-normalize each copper layer entry
    entries: list[dict[str, Any]] = []
    for idx_l, item in enumerate(raw_layers):
        if not isinstance(item, Mapping):
            raise ValueError(f"custom_stackup.copper_layers[{idx_l}] must be an object")
        phys = int(item.get("physical_index", idx_l + 1))
        if phys != idx_l + 1:
            raise ValueError(
                f"custom_stackup.copper_layers[{idx_l}]: physical_index must be {idx_l + 1} (top-to-bottom), got {phys}"
            )
        raw_eda = item.get("eda_layer_id")
        eda_id = (
            _physical_to_eda_id(phys, n)
            if raw_eda is None
            else parse_layer_token(raw_eda, f"custom_stackup.copper_layers[{idx_l}].eda_layer_id")
        )
        name = str(item.get("name") or f"L{phys}").strip()
        role = str(item.get("role") or ("SIGNAL" if phys in {1, n} else "PLANE")).strip().upper()
        polarity = str(item.get("polarity") or "POSITIVE").strip().upper()
        cu_oz = float(item.get("copper_oz", 1.0 if phys in {1, n} else 0.5))

        d_above = item.get("dielectric_above_mil")
        if d_above is None and item.get("dielectric_above_mm") is not None:
            d_above = round(float(item["dielectric_above_mm"]) / _MM_PER_MIL, 4)
        d_below = item.get("dielectric_below_mil")
        if d_below is None and item.get("dielectric_below_mm") is not None:
            d_below = round(float(item["dielectric_below_mm"]) / _MM_PER_MIL, 4)
        er_above = item.get("er_above")
        er_below = item.get("er_below")

        if diel_pairs is not None:
            if idx_l > 0:
                if d_above is None:
                    d_above = diel_pairs[idx_l - 1][0]
                if er_above is None:
                    er_above = diel_pairs[idx_l - 1][1]
            if idx_l < n - 1:
                if d_below is None:
                    d_below = diel_pairs[idx_l][0]
                if er_below is None:
                    er_below = diel_pairs[idx_l][1]

        entries.append(
            {
                "physical_index": phys,
                "eda_layer_id": eda_id,
                "name": name,
                "role": role,
                "polarity": polarity,
                "copper_oz": cu_oz,
                "dielectric_above_mil": float(d_above) if d_above is not None else None,
                "dielectric_below_mil": float(d_below) if d_below is not None else None,
                "er_above": float(er_above) if er_above is not None else None,
                "er_below": float(er_below) if er_below is not None else None,
                "allowed_nets": tuple(item.get("allowed_nets") or ()),
                "region_constraints": tuple(item.get("region_constraints") or ()),
                "plane_net_family": item.get("plane_net_family"),
            }
        )

    # Mirror & validate adjacent dielectric consistency across every boundary i <-> i+1
    for i in range(n - 1):
        upper = entries[i]
        lower = entries[i + 1]
        h_u, h_l = upper["dielectric_below_mil"], lower["dielectric_above_mil"]
        if h_u is None and h_l is None:
            raise ValueError(
                f"custom_stackup '{code}': missing dielectric thickness between physical layer {i + 1} and {i + 2}"
            )
        if h_u is None:
            upper["dielectric_below_mil"] = h_l
        elif h_l is None:
            lower["dielectric_above_mil"] = h_u
        elif abs(h_u - h_l) > 0.05:
            raise ValueError(
                f"custom_stackup '{code}': inconsistent dielectric thickness between L{i + 1} (below={h_u} mil) "
                f"and L{i + 2} (above={h_l} mil)"
            )

        e_u, e_l = upper["er_below"], lower["er_above"]
        if e_u is None and e_l is None:
            raise ValueError(
                f"custom_stackup '{code}': missing dielectric Er between physical layer {i + 1} and {i + 2}"
            )
        if e_u is None:
            upper["er_below"] = e_l
        elif e_l is None:
            lower["er_above"] = e_u
        elif abs(e_u - e_l) > 0.05:
            raise ValueError(
                f"custom_stackup '{code}': inconsistent dielectric Er between L{i + 1} (below={e_u}) "
                f"and L{i + 2} (above={e_l})"
            )

    if entries[0]["dielectric_above_mil"] is not None or entries[-1]["dielectric_below_mil"] is not None:
        raise ValueError(
            f"custom_stackup '{code}': outer top cannot have dielectric_above_mil and outer bottom cannot have dielectric_below_mil"
        )

    copper_layers = _recompute_reference_layers([PhysicalCopperLayer(**e) for e in entries])

    # Validate via capabilities (explicitly reject blind/buried/HDI microvias marked supported/required)
    raw_vias = raw.get("via_capabilities")
    if raw_vias is None:
        via_caps = _default_via_capabilities(n)
    else:
        if not isinstance(raw_vias, Sequence) or isinstance(raw_vias, (str, bytes)):
            raise ValueError("custom_stackup.via_capabilities must be a list")
        parsed_vias: list[ViaCapability] = []
        for idx_v, v_item in enumerate(raw_vias):
            if not isinstance(v_item, Mapping):
                raise ValueError(f"custom_stackup.via_capabilities[{idx_v}] must be an object")
            v_type = str(v_item.get("via_type") or "through_hole").strip()
            s_p = int(v_item.get("start_physical", 1))
            e_p = int(v_item.get("end_physical", n))
            min_dr = float(v_item.get("min_drill_mil", 8.0 if n >= 6 else 12.0))
            min_od = float(v_item.get("min_od_mil", 14.0 if n >= 6 else 24.0))
            vippo = bool(v_item.get("vippo_allowed", n >= 6))
            sup = bool(v_item.get("supported", True))
            req = bool(v_item.get("required", False))
            reason = str(v_item.get("unsupported_reason") or "").strip()

            is_non_through = (
                s_p != 1
                or e_p != n
                or v_type.lower() in _UNSUPPORTED_VIA_TYPES
            )
            if is_non_through and (sup or req):
                gap_key = "HDI_MICROVIA" if "microvia" in v_type.lower() or "hdi" in v_type.lower() else "BLIND_BURIED_VIA"
                cap = LAYER_CAPABILITY_MATRIX[gap_key]
                raise ValueError(
                    f"custom_stackup '{code}' requires via capability '{v_type}' ({s_p}..{e_p}), "
                    f"which is {cap.status.value} ({gap_key}): {'; '.join(cap.gaps)}"
                )
            parsed_vias.append(
                ViaCapability(
                    via_type=v_type,
                    start_physical=s_p,
                    end_physical=e_p,
                    min_drill_mil=min_dr,
                    min_od_mil=min_od,
                    vippo_allowed=vippo,
                    supported=sup and not is_non_through,
                    unsupported_reason=reason,
                )
            )
        via_caps = tuple(parsed_vias)

    if raw.get("board_thickness_mm") is not None:
        thick_mm = round(float(raw["board_thickness_mm"]), 3)
    else:
        total_mil = sum(layer.copper_thickness_mil for layer in copper_layers) + sum(
            layer.dielectric_below_mil or 0.0 for layer in copper_layers[:-1]
        )
        thick_mm = round(total_mil * _MM_PER_MIL, 3)

    return ResolvedStackup(
        code=code,
        vendor=vendor,
        description=description,
        layer_count=n,
        board_thickness_mm=thick_mm,
        copper_layers=copper_layers,
        via_capabilities=via_caps,
        source="custom_stackup",
        is_custom=True,
        assumptions=tuple(str(a) for a in (raw.get("assumptions") or ())),
    )


def _extract_persisted_pcb_layers(
    persisted_pcb: Any,
) -> tuple[list[int], dict[int, str], dict[int, set[str]], set[int], str | None]:
    """Extract `(ordered_cu_ids, layer_names, poured_nets_by_layer, tracked_layers, embedded_stackup_code)` from a ParsedPcb or dict."""
    if isinstance(persisted_pcb, Mapping):
        raw_layers = persisted_pcb.get("layers") or {}
        raw_pours = persisted_pcb.get("pours") or ()
        raw_tracks = persisted_pcb.get("tracks") or ()
        embedded_code = persisted_pcb.get("stackup") or persisted_pcb.get("stackup_code")
    else:
        raw_layers = getattr(persisted_pcb, "layers", None) or {}
        raw_pours = getattr(persisted_pcb, "pours", None) or ()
        raw_tracks = getattr(persisted_pcb, "tracks", None) or ()
        embedded_code = getattr(persisted_pcb, "stackup", None) or getattr(persisted_pcb, "stackup_code", None)

    cu_set: set[int] = set()
    layer_names: dict[int, str] = {}
    if isinstance(raw_layers, Mapping):
        for k, meta in raw_layers.items():
            lid = parse_layer_token(k, "persisted_pcb.layers")
            if lid in {1, 2} or 15 <= lid <= 46:
                cu_set.add(lid)
                if isinstance(meta, Mapping):
                    lname = str(meta.get("layerName") or meta.get("name") or "").strip()
                    if lname:
                        layer_names[lid] = lname
    elif isinstance(raw_layers, Sequence):
        for item in raw_layers:
            lid = parse_layer_token(item, "persisted_pcb.layers")
            if lid in {1, 2} or 15 <= lid <= 46:
                cu_set.add(lid)

    poured_by_layer: dict[int, set[str]] = {}
    for pr in raw_pours:
        lid = int(pr.get("layer_id") if isinstance(pr, Mapping) else getattr(pr, "layer_id", 0))
        net = str((pr.get("net") if isinstance(pr, Mapping) else getattr(pr, "net", "")) or "").strip()
        if lid in {1, 2} or 15 <= lid <= 46:
            cu_set.add(lid)
            if net:
                poured_by_layer.setdefault(lid, set()).add(net)

    tracked_layers: set[int] = set()
    for tr in raw_tracks:
        lid = int(tr.get("layer_id") if isinstance(tr, Mapping) else getattr(tr, "layer_id", 0))
        if lid in {1, 2} or 15 <= lid <= 46:
            cu_set.add(lid)
            tracked_layers.add(lid)

    if not cu_set:
        raise ValueError("persisted_pcb contains zero readable copper layers")

    # Sort physically top-to-bottom: 1 first, inner 15..46 ascending, 2 last
    inner_sorted = sorted(lid for lid in cu_set if 15 <= lid <= 46)
    ordered: list[int] = []
    if 1 in cu_set:
        ordered.append(1)
    ordered.extend(inner_sorted)
    if 2 in cu_set:
        ordered.append(2)

    code_str = str(embedded_code).strip() if embedded_code else None
    return ordered, layer_names, poured_by_layer, tracked_layers, code_str


def _resolve_from_persisted_pcb(
    persisted_pcb: Any,
    *,
    base_stackup: ResolvedStackup | None = None,
) -> ResolvedStackup:
    ordered_ids, layer_names, poured_by_layer, tracked_layers, embedded_code = _extract_persisted_pcb_layers(persisted_pcb)
    n = len(ordered_ids)
    _require_supported_layer_count(n, context_msg="persisted_pcb")

    if base_stackup is not None:
        if base_stackup.layer_count != n:
            raise ValueError(
                f"Stackup conflict: persisted_pcb has {n} copper layers ({ordered_ids}) "
                f"but resolved stackup '{base_stackup.code}' expects {base_stackup.layer_count} layers."
            )
        seed_st = base_stackup
        source_tag = base_stackup.source
        assumptions = base_stackup.assumptions
    elif embedded_code and embedded_code.upper() in _BUILTIN_BY_UPPER:
        seed_st = _BUILTIN_BY_UPPER[embedded_code.upper()]
        if seed_st.layer_count != n:
            raise ValueError(
                f"Stackup conflict: persisted_pcb declares stackup '{embedded_code}' ({seed_st.layer_count}L) "
                f"but has {n} physical copper layers ({ordered_ids})."
            )
        source_tag = "persisted_pcb"
        assumptions = ()
    else:
        seed_st = list_stackup_candidates(n)[0]
        source_tag = "persisted_pcb"
        assumptions = (
            f"Dielectric cross-section defaulted from {seed_st.code} because persisted_pcb had no embedded stackup code.",
        )

    # Preserve persisted PCB layer names and infer inner PLANE vs SIGNAL roles when pours/tracks/names are explicit
    rebuilt: list[PhysicalCopperLayer] = []
    for base_layer in seed_st.copper_layers:
        lid = base_layer.eda_layer_id
        pname = layer_names.get(lid) or base_layer.name
        role = base_layer.role
        fam = base_layer.plane_net_family
        if not base_layer.is_outer:
            p_nets = poured_by_layer.get(lid, set())
            if p_nets:
                role = "PLANE"
                if all(_GND_NAME_RE.search(pn) for pn in p_nets):
                    fam = "GND"
                elif any(_PWR_NAME_RE.search(pn) for pn in p_nets):
                    fam = "POWER"
            elif lid in tracked_layers:
                role = "SIGNAL"
                fam = None
            elif lid in layer_names:
                u_name = layer_names[lid].upper()
                if "SIG" in u_name or "SIGNAL" in u_name:
                    role = "SIGNAL"
                    fam = None
                elif "GND" in u_name or "VSS" in u_name:
                    role = "PLANE"
                    fam = "GND"
                elif "PWR" in u_name or "POWER" in u_name or "VCC" in u_name or "VDD" in u_name:
                    role = "PLANE"
                    fam = "POWER"
        rebuilt.append(replace(base_layer, name=pname, role=role, plane_net_family=fam))

    copper_layers = _recompute_reference_layers(rebuilt)
    return replace(
        seed_st,
        copper_layers=copper_layers,
        source=source_tag,
        assumptions=assumptions,
    )


def resolve_stackup(
    layers: int | str | None = None,
    stackup_code: str | None = None,
    custom_stackup: Mapping[str, Any] | ResolvedStackup | None = None,
    persisted_pcb: Any | None = None,
) -> ResolvedStackup:
    """Resolve a complete `ResolvedStackup` from any combination of layer count, preset code, custom data, or persisted PCB.

    Enforces strict conflict detection and honest `UNSUPPORTED` rejection:
      - Conflicting `layers` vs `stackup_code` (e.g., `layers=12, stackup_code="JLC04161H-7628"`) raises `ValueError`.
      - Unsupported layer counts (`1, 3, 5, 14, 16, 32`, etc.) raise `ValueError` citing `LAYER_CAPABILITY_MATRIX`.
      - Built-in codes match exact presets (10L -> `JLC10161H-3313`, 12L -> `JLC12161H-3313` / `JLC12161H-1080`).
      - Arbitrary external fab stackups work purely via `custom_stackup` data without code changes.
    """
    parsed_layers: int | None = None
    if layers is not None:
        parsed_layers = _parse_layer_count_arg(layers)

    code_clean: str | None = None
    if stackup_code is not None:
        if not isinstance(stackup_code, str) or not stackup_code.strip():
            raise ValueError(f"stackup_code must be a non-empty string, got {stackup_code!r}")
        code_clean = stackup_code.strip()

    if parsed_layers is None and code_clean is None and custom_stackup is None and persisted_pcb is None:
        raise ValueError(
            "resolve_stackup requires at least one of layers, stackup_code, custom_stackup, or persisted_pcb"
        )

    # 1. Custom stackup data takes precedence when provided (and cross-checks against layers/stackup_code/persisted_pcb)
    if custom_stackup is not None:
        resolved = _parse_custom_stackup(custom_stackup, fallback_code=code_clean)
        if code_clean is not None and code_clean.upper() != resolved.code.upper():
            raise ValueError(
                f"Stackup conflict: stackup_code={code_clean!r} disagrees with custom_stackup.code={resolved.code!r}"
            )
        if parsed_layers is not None and parsed_layers != resolved.layer_count:
            raise ValueError(
                f"Stackup conflict: layers={parsed_layers} disagrees with custom_stackup '{resolved.code}' "
                f"({resolved.layer_count} copper layers)"
            )
        if persisted_pcb is not None:
            return _resolve_from_persisted_pcb(persisted_pcb, base_stackup=resolved)
        return resolved

    # 2. Explicit built-in stackup code
    if code_clean is not None:
        key = code_clean.upper()
        if key not in _BUILTIN_BY_UPPER:
            raise ValueError(
                f"Unknown stackup_code {code_clean!r}; available built-in presets: "
                f"{sorted(BUILTIN_RESOLVED_STACKUPS)}. Supply 'custom_stackup' for external fab stackups."
            )
        resolved = _BUILTIN_BY_UPPER[key]
        if parsed_layers is not None and parsed_layers != resolved.layer_count:
            raise ValueError(
                f"Stackup conflict: layers={parsed_layers} conflicts with stackup_code={resolved.code!r} "
                f"which defines {resolved.layer_count} copper layers"
            )
        if persisted_pcb is not None:
            return _resolve_from_persisted_pcb(persisted_pcb, base_stackup=resolved)
        return resolved

    # 3. Layer count only -> select canonical same-layer preset (never alias/downgrade!)
    if parsed_layers is not None:
        cands = list_stackup_candidates(parsed_layers)
        resolved = cands[0]
        if persisted_pcb is not None:
            return _resolve_from_persisted_pcb(persisted_pcb, base_stackup=resolved)
        return resolved

    # 4. Persisted PCB only
    return _resolve_from_persisted_pcb(persisted_pcb)


def resolve_board_layers_and_stackup(
    spec: Mapping[str, Any],
    *,
    default_layers: int | None = None,
) -> tuple[int, str]:
    """Unified drop-in resolver for schematic/board spec dicts (`board.layers`/`pcb_layers`/`board.stackup`/`custom_stackup`).

    Rejects unsupported layer counts (`1, 14, 16, 32`) and conflicting `(layers, stackup)` pairs
    with `ValueError` instead of silently downgrading.
    """
    board_cfg = spec.get("board") if isinstance(spec.get("board"), Mapping) else {}
    raw_custom = board_cfg.get("custom_stackup") or spec.get("custom_stackup")
    raw_stackup = board_cfg.get("stackup") or spec.get("stackup")
    raw_layers = board_cfg.get("layers")
    if raw_layers is None:
        raw_layers = spec.get("pcb_layers")
    if raw_layers is None:
        raw_layers = spec.get("layers")

    if raw_layers is None and raw_stackup is None and raw_custom is None:
        if default_layers is None:
            raise ValueError("Board specification must define board.layers, board.stackup, or custom_stackup")
        resolved = resolve_stackup(layers=default_layers)
        return resolved.layer_count, resolved.code

    resolved = resolve_stackup(
        layers=raw_layers,
        stackup_code=raw_stackup,
        custom_stackup=raw_custom,
    )
    return resolved.layer_count, resolved.code


def swap_layer_roles(
    resolved_stackup: ResolvedStackup,
    role_overrides: Mapping[int | str, str | Mapping[str, Any]],
) -> ResolvedStackup:
    """Swap or override copper layer roles (`SIGNAL`/`PLANE`/`MIXED`) on the same layer count.

    Automatically recomputes adjacent `reference_layers` and marks reference-plane/impedance
    evidence as invalidated whenever any layer's role changes.
    """
    if not isinstance(role_overrides, Mapping):
        raise ValueError("role_overrides must be a mapping from layer_id/symbol to role or layer attributes")

    parsed_overrides: dict[int, dict[str, Any]] = {}
    valid_ids = resolved_stackup.eda_layer_id_set
    for raw_k, raw_v in role_overrides.items():
        lid = parse_layer_token(raw_k, "role_overrides")
        if lid not in valid_ids:
            raise ValueError(
                f"role_overrides: layer {raw_k!r} (EDA ID {lid}) is not in stackup "
                f"{resolved_stackup.code!r} copper layers {list(resolved_stackup.eda_layer_ids)}"
            )
        if isinstance(raw_v, str):
            role_u = raw_v.strip().upper()
            if role_u not in VALID_LAYER_ROLES:
                raise ValueError(
                    f"role_overrides[{raw_k!r}]: role must be one of {sorted(VALID_LAYER_ROLES)}, got {raw_v!r}"
                )
            parsed_overrides[lid] = {"role": role_u}
        elif isinstance(raw_v, Mapping):
            upd: dict[str, Any] = {}
            if "role" in raw_v:
                role_u = str(raw_v["role"]).strip().upper()
                if role_u not in VALID_LAYER_ROLES:
                    raise ValueError(
                        f"role_overrides[{raw_k!r}].role must be one of {sorted(VALID_LAYER_ROLES)}, got {raw_v['role']!r}"
                    )
                upd["role"] = role_u
            if "polarity" in raw_v:
                pol_u = str(raw_v["polarity"]).strip().upper()
                if pol_u not in VALID_LAYER_POLARITIES:
                    raise ValueError(
                        f"role_overrides[{raw_k!r}].polarity must be one of {sorted(VALID_LAYER_POLARITIES)}"
                    )
                upd["polarity"] = pol_u
            if "name" in raw_v and raw_v["name"]:
                upd["name"] = str(raw_v["name"]).strip()
            if "plane_net_family" in raw_v:
                upd["plane_net_family"] = raw_v["plane_net_family"]
            if "allowed_nets" in raw_v:
                upd["allowed_nets"] = tuple(raw_v["allowed_nets"] or ())
            if "region_constraints" in raw_v:
                upd["region_constraints"] = tuple(raw_v["region_constraints"] or ())
            parsed_overrides[lid] = upd
        else:
            raise ValueError(
                f"role_overrides[{raw_k!r}] must be a role string or attribute mapping, got {type(raw_v).__name__}"
            )

    changed_roles = False
    new_layers: list[PhysicalCopperLayer] = []
    for layer in resolved_stackup.copper_layers:
        upd = parsed_overrides.get(layer.eda_layer_id)
        if not upd:
            new_layers.append(layer)
            continue
        new_role = upd.get("role", layer.role)
        if new_role != layer.role:
            changed_roles = True
        new_fam = upd.get("plane_net_family", layer.plane_net_family)
        if new_role == "SIGNAL" and "plane_net_family" not in upd:
            new_fam = None
        new_layers.append(
            replace(
                layer,
                role=new_role,
                polarity=upd.get("polarity", layer.polarity),
                name=upd.get("name", layer.name),
                plane_net_family=new_fam,
                allowed_nets=upd.get("allowed_nets", layer.allowed_nets),
                region_constraints=upd.get("region_constraints", layer.region_constraints),
            )
        )

    recomputed = _recompute_reference_layers(new_layers)
    if not changed_roles:
        return replace(resolved_stackup, copper_layers=recomputed)

    invalidated = tuple(
        dict.fromkeys(
            (
                *resolved_stackup.invalidated_evidence,
                "reference_plane_continuity",
                "impedance_cross_section",
                "return_path_audit",
                "routing_layer_assignment",
            )
        )
    )
    return replace(
        resolved_stackup,
        copper_layers=recomputed,
        source="role_override",
        evidence_status="INVALIDATED_BY_ROLE_SWAP",
        invalidated_evidence=invalidated,
    )


def _validate_layer_id_sequence(
    raw_layers: Sequence[int],
    valid_copper: frozenset[int],
    field_name: str,
    stackup_code: str,
) -> tuple[int, ...]:
    out: list[int] = []
    invalid: list[Any] = []
    for item in raw_layers:
        if isinstance(item, bool) or not isinstance(item, int):
            invalid.append(item)
        elif item not in valid_copper:
            invalid.append(item)
        else:
            out.append(item)
    if invalid:
        raise ValueError(
            f"{field_name}: illegal copper layer ID(s) {invalid} for stackup {stackup_code!r} "
            f"(valid copper layers: {sorted(valid_copper)})"
        )
    return tuple(out)


def resolve_eligible_layers(
    stackup: ResolvedStackup,
    *,
    routing_layers: Sequence[int] | None = None,
    plane_layers: Sequence[int] | None = None,
    net_allowed_layers: Sequence[int] | None = None,
    region_allowed_layers: Sequence[int] | None = None,
    ref_plane_required: bool = False,
    explicit_layers: Sequence[int] | None = None,
    source_field: str = "",
    net_name: str | None = None,
    region_name: str | None = None,
    allow_empty: bool = False,
) -> tuple[int, ...]:
    """Compute exact eligible routing layers via strict intersection and fail-fast explicit validation.

    Eligible set = copper_layers ∩ reachable_layers ∩ routable_layers ∩ net_allowed_layers
                   ∩ region_allowed_layers ∩ reference_plane_qualified_layers.

    If `explicit_layers` is supplied (even partially valid, e.g. `[1, 999]` or `[15]` on a plane),
    immediately raises `ValueError` naming `source_field` and the exact offending layer IDs; never
    drops invalid entries or falls back to default layers.
    """
    copper_ids = stackup.eda_layer_id_set
    reachable_ids = set(stackup.reachable_eda_layers())
    base_ids = copper_ids & reachable_ids

    rl_set: set[int] | None = None
    if routing_layers is not None:
        rl_tuple = _validate_layer_id_sequence(routing_layers, copper_ids, "routing_layers", stackup.code)
        if not rl_tuple:
            raise ValueError(f"routing_layers cannot be empty for stackup {stackup.code!r}")
        rl_set = set(rl_tuple)

    pl_set: set[int] | None = None
    if plane_layers is not None:
        pl_tuple = _validate_layer_id_sequence(plane_layers, copper_ids, "plane_layers", stackup.code)
        pl_set = set(pl_tuple)

    if rl_set is not None and pl_set is not None and (rl_set & pl_set):
        overlap = sorted(rl_set & pl_set)
        raise ValueError(
            f"routing_layers and plane_layers overlap on layer(s) {overlap} for stackup {stackup.code!r}"
        )

    # Determine effective routable set and effective plane set
    if rl_set is not None:
        routable_ids = rl_set - (pl_set or set())
    elif pl_set is not None:
        routable_ids = base_ids - pl_set
    else:
        routable_ids = set(stackup.signal_layer_ids)

    if pl_set is not None:
        effective_plane_ids = set(pl_set)
    elif rl_set is not None:
        effective_plane_ids = set(stackup.plane_layer_ids) - rl_set
    else:
        effective_plane_ids = set(stackup.plane_layer_ids)

    eligible = set(base_ids) & routable_ids

    if net_allowed_layers is not None:
        nal_tuple = _validate_layer_id_sequence(
            net_allowed_layers, copper_ids, f"{source_field or 'net'}.net_allowed_layers", stackup.code
        )
        eligible &= set(nal_tuple)

    if region_allowed_layers is not None:
        ral_tuple = _validate_layer_id_sequence(
            region_allowed_layers, copper_ids, f"{source_field or 'region'}.region_allowed_layers", stackup.code
        )
        eligible &= set(ral_tuple)

    # Apply per-layer allowed_nets / region_constraints metadata
    if net_name or region_name:
        eligible = {
            lid
            for lid in eligible
            if stackup.get_layer_by_eda_id(lid).allows_net(net_name)
            and stackup.get_layer_by_eda_id(lid).allows_region(region_name, net_name)
        }

    # Filter by adjacent reference plane requirement if requested
    if ref_plane_required:
        ref_ok: set[int] = set()
        n = stackup.layer_count
        for i, layer in enumerate(stackup.copper_layers):
            if layer.eda_layer_id not in eligible:
                continue
            has_adj_plane = (
                (i > 0 and stackup.copper_layers[i - 1].eda_layer_id in effective_plane_ids)
                or (i + 1 < n and stackup.copper_layers[i + 1].eda_layer_id in effective_plane_ids)
            )
            if has_adj_plane:
                ref_ok.add(layer.eda_layer_id)
        eligible &= ref_ok

    eligible_ordered = tuple(lid for lid in stackup.eda_layer_ids if lid in eligible)

    # Fail-fast validation of explicit_layers (never drop invalid entries or fall back to defaults!)
    if explicit_layers is not None:
        src = source_field.strip() or "explicit_layers"
        exp_list = list(explicit_layers)
        if not exp_list:
            raise ValueError(f"{src}: explicit layer list cannot be empty")
        offending: list[str] = []
        validated_explicit: list[int] = []
        for raw_lid in exp_list:
            if isinstance(raw_lid, bool) or not isinstance(raw_lid, int):
                offending.append(f"{raw_lid!r} (non-integer layer ID)")
                continue
            if raw_lid not in copper_ids:
                offending.append(
                    f"{raw_lid} (not a copper layer in {stackup.code}; valid={list(stackup.eda_layer_ids)})"
                )
                continue
            if raw_lid not in eligible:
                if raw_lid in effective_plane_ids:
                    offending.append(f"{raw_lid} (assigned as a PLANE layer, cannot route)")
                elif rl_set is not None and raw_lid not in rl_set:
                    offending.append(f"{raw_lid} (excluded by routing_layers={sorted(rl_set)})")
                elif ref_plane_required:
                    offending.append(f"{raw_lid} (lacks adjacent reference plane)")
                else:
                    offending.append(f"{raw_lid} (ineligible; allowed={list(eligible_ordered)})")
                continue
            validated_explicit.append(raw_lid)
        if offending:
            raise ValueError(
                f"{src}: invalid or ineligible layer(s) [{'; '.join(offending)}]. "
                f"Eligible routing layers: {list(eligible_ordered)}"
            )
        return tuple(validated_explicit)

    if not eligible_ordered and not allow_empty:
        src = f"{source_field}: " if source_field else ""
        raise ValueError(
            f"{src}no eligible routing layers remain for stackup {stackup.code!r} "
            f"(routing_layers={routing_layers}, plane_layers={plane_layers}, "
            f"ref_plane_required={ref_plane_required})"
        )
    return eligible_ordered
