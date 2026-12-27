"""Source-backed requirements for an offline board layout run. PCB API units are mil."""

from __future__ import annotations

import json
import math
import re
from dataclasses import asdict, dataclass
from itertools import combinations
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .design_rules import ResolvedDesignConfig, RuleCategory, builtin_core_rules
from .eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    circle_vertices,
    distance_point_to_polygon_edges,
    expand_filleted_polygon,
    is_valid_board_outline,
    point_in_polygon,
    stadium_slot_vertices,
)
from .si_pi_engine import JLCPCB_STACKUPS
from .stackup_resolver import (
    ResolvedStackup,
    resolve_eligible_layers,
    resolve_stackup,
    swap_layer_roles,
)

MM_TO_MIL = 1.0 / 0.0254

# Commercial form-factor outline presets in millimeters: list of `(x_mm, y_mm, fillet_r_mm)` control vertices
OUTLINE_PRESETS: dict[str, dict[str, Any]] = {
    "taishanpi_4m": {
        "description": "116x82 mm commercial SBC outline with R3 mm rounded corners",
        "vertices_mm": ((0.0, 0.0, 3.0), (116.0, 0.0, 3.0), (116.0, 82.0, 3.0), (0.0, 82.0, 3.0)),
    },
    "rpi_standard": {
        "description": "85x56 mm Raspberry Pi standard HAT/SBC form factor with R3 mm corners",
        "vertices_mm": ((0.0, 0.0, 3.0), (85.0, 0.0, 3.0), (85.0, 56.0, 3.0), (0.0, 56.0, 3.0)),
    },
    "cm4_carrier": {
        "description": "100x80 mm CM4 carrier board form factor with R3 mm corners",
        "vertices_mm": ((0.0, 0.0, 3.0), (100.0, 0.0, 3.0), (100.0, 80.0, 3.0), (0.0, 80.0, 3.0)),
    },
    "credit_card": {
        "description": "85.6x54 mm ISO/IEC 7810 ID-1 credit-card form factor with R3.18 mm corners",
        "vertices_mm": ((0.0, 0.0, 3.18), (85.6, 0.0, 3.18), (85.6, 54.0, 3.18), (0.0, 54.0, 3.18)),
    },
    "m2_2280": {
        "description": "22x80 mm M.2 2280 module outline with top standoff notch",
        "vertices_mm": (
            (0.0, 0.0, 0.5),
            (22.0, 0.0, 0.5),
            (22.0, 80.0, 0.5),
            (13.75, 80.0, 0.3),
            (13.75, 76.75, 1.5),
            (8.25, 76.75, 1.5),
            (8.25, 80.0, 0.3),
            (0.0, 80.0, 0.5),
        ),
    },
    "round_45mm": {
        "description": "45 mm diameter circular wearable/sensor PCB outline",
        "vertices_mm": ((0.0, 0.0, 22.5), (45.0, 0.0, 22.5), (45.0, 45.0, 22.5), (0.0, 45.0, 22.5)),
    },
    "l_notch_demo": {
        "description": "100x80 mm L-shaped notched commercial enclosure outline (35x30 mm top-right cutout)",
        "vertices_mm": (
            (0.0, 0.0, 2.0),
            (100.0, 0.0, 2.0),
            (100.0, 50.0, 2.0),
            (65.0, 50.0, 2.0),
            (65.0, 80.0, 2.0),
            (0.0, 80.0, 2.0),
        ),
    },
}


def get_outline_preset_vertices_mil(name: str) -> tuple[tuple[float, float, float], ...]:
    """Return `(x_mil, y_mil, fillet_r_mil)` control vertices for a named form-factor preset."""
    key = str(name).strip().lower().replace("-", "_")
    if key not in OUTLINE_PRESETS:
        raise ValueError(f"Unknown outline_preset {name!r}; expected one of {sorted(OUTLINE_PRESETS)}")
    return tuple(
        (round(x * MM_TO_MIL, 3), round(y * MM_TO_MIL, 3), round(r * MM_TO_MIL, 3))
        for x, y, r in OUTLINE_PRESETS[key]["vertices_mm"]
    )


def _parse_vertex_list_mil(
    raw_verts: Any,
    label: str,
    *,
    scale: float = 1.0,
    default_radius_mil: float = 0.0,
) -> tuple[tuple[float, float, float], ...]:
    """Parse `[x, y]` or `[x, y, fillet_r]` vertices into finite mil tuples `(x, y, fillet_r)`."""
    if not isinstance(raw_verts, list) or len(raw_verts) < 3:
        raise ValueError(f"{label} must be a list of >= 3 [x, y] or [x, y, fillet_r] vertices")
    out: list[tuple[float, float, float]] = []
    for idx_pt, pt in enumerate(raw_verts):
        if not isinstance(pt, (list, tuple)) or len(pt) not in {2, 3}:
            raise ValueError(f"{label} vertex {idx_pt} must be [x, y] or [x, y, fillet_r]")
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in pt):
            raise ValueError(f"{label} vertex {idx_pt} coordinates must be numbers")
        vx = round(float(pt[0]) * scale, 3)
        vy = round(float(pt[1]) * scale, 3)
        vr = round(float(pt[2]) * scale, 3) if len(pt) == 3 else round(float(default_radius_mil), 3)
        if not (math.isfinite(vx) and math.isfinite(vy) and math.isfinite(vr)) or vr < 0.0:
            raise ValueError(f"{label} vertex {idx_pt} contains invalid coordinates or negative fillet radius")
        out.append((vx, vy, vr))
    return tuple(out)

_FIDUCIAL_REF_RE = re.compile(r"^(?:MARK|FID)(?:[\d_-].*)?$", re.IGNORECASE)
_FIDUCIAL_META_RE = re.compile(r"(?:fiducial|mark[-_ ]?point|optical[-_ ]?mark)", re.IGNORECASE)


def _is_optical_fiducial(comp: PcbComponent) -> bool:
    """Return True for optical fiducials (`MARK*`, `FID*`, `Mark-Point*`) that legitimately have 0 copper pads."""
    if _FIDUCIAL_REF_RE.match((comp.designator or "").strip()):
        return True
    meta = f"{comp.footprint_name} {comp.mpn} {comp.value}"
    return bool(_FIDUCIAL_META_RE.search(meta))


def _build_symbolic_layer_map() -> dict[str, int]:
    """Map symbolic layer names (`top`/`bottom`/`inner1..inner10`/`15..24`) to EasyEDA Pro copper layer IDs."""
    lmap: dict[str, int] = {
        "top": 1,
        "toplayer": 1,
        "l1": 1,
        "1": 1,
        "bottom": 2,
        "bottomlayer": 2,
        "bot": 2,
        "l2_bot": 2,
        "2": 2,
    }
    for inner_idx in range(1, 11):
        lid = 14 + inner_idx  # inner1 -> 15 ... inner10 -> 24 (supports up to 12-layer boards)
        lmap[f"inner{inner_idx}"] = lid
        lmap[f"innerlayer{inner_idx}"] = lid
        lmap[str(lid)] = lid
        if inner_idx >= 2:
            lmap[f"l{inner_idx + 1}"] = lid
    return lmap


_SYMBOLIC_LAYER_MAP: dict[str, int] = _build_symbolic_layer_map()


def _parse_symbolic_layer_id(raw: Any, label: str) -> int:
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    key = str(raw).strip().lower()
    if key in _SYMBOLIC_LAYER_MAP:
        return _SYMBOLIC_LAYER_MAP[key]
    try:
        return int(key)
    except ValueError as exc:
        raise ValueError(f"{label}: unknown layer key {raw!r}") from exc


@dataclass(frozen=True)
class Source:
    url: str
    section: str
    basis: str


@dataclass(frozen=True)
class Fabrication:
    min_track_mil: float
    copper_clearance_mil: float
    edge_clearance_mil: float
    min_drill_mil: float
    min_hole_gap_mil: float
    min_annular_ring_mil: float
    source: Source


@dataclass(frozen=True)
class Anchor:
    ref: str
    x: float
    y: float
    angle: float
    layer_id: int = 1


@dataclass(frozen=True)
class Proximity:
    moving: str
    reference: str
    max_distance_mil: float
    source: Source


@dataclass(frozen=True)
class NetRule:
    name: str
    min_width_mil: float
    priority: bool
    layers: tuple[int, ...]
    source: Source
    clearance_mil: float | None = None
    via_od_mil: float | None = None
    via_drill_mil: float | None = None
    diff_pair: str | None = None
    diff_gap_mil: float | None = None
    max_length_mil: float | None = None


@dataclass(frozen=True)
class DiffPairPlan:
    pos: str
    neg: str
    width_mil: float
    gap_mil: float
    layers: tuple[int, ...] = (1, 16, 2)
    max_skew_mil: float = 12.0
    clearance_mil: float = 15.0
    via_od_mil: float | None = None
    via_drill_mil: float | None = None


@dataclass(frozen=True)
class LengthGroupPlan:
    name: str
    nets: tuple[str, ...]
    max_skew_mil: float = 150.0
    max_length_mil: float | None = None
    ref_net: str | None = None


@dataclass(frozen=True)
class BusRiverPlan:
    name: str
    nets: tuple[str, ...]
    layer_id: int = 16
    width_mil: float = 5.0
    pitch_mil: float = 11.0
    waypoints_mil: tuple[tuple[float, float], ...] = ()
    clearance_mil: float = 5.0
    grid_trunk_mode: str = "parallel_river"
    lock_tracks: bool = True
    via_od_mil: float | None = None
    via_drill_mil: float | None = None
    length_match_tol_mil: float | None = None


@dataclass(frozen=True)
class PourPlan:
    net: str
    layer_id: int
    name: str
    order: int = 0
    fineness: int = 3
    keep_island: bool = False
    polygon_mil: tuple[tuple[float, float], ...] = ()


@dataclass(frozen=True)
class KeepoutPlan:
    name: str
    layers: tuple[int, ...]
    prohibit_types: tuple[str, ...]
    polygon_mil: tuple[tuple[float, float], ...]


@dataclass(frozen=True)
class CutoutPlan:
    name: str
    polygon_mil: tuple[tuple[float, float], ...]
    vertices_mil: tuple[tuple[float, float, float], ...] = ()
    shape: str = "polygon"


@dataclass(frozen=True)
class StitchingPlan:
    enabled: bool = True
    gnd_net: str = "GND"
    perimeter_pitch_mil: float | None = None
    interior_pitch_mil: float | None = None
    via_od_mil: float | None = None
    via_drill_mil: float | None = None
    clearance_mil: float | None = None
    grid_style: str = "ortho"
    stitch_islands: bool = True


@dataclass(frozen=True)
class BoardPlan:
    stackup: str
    fabrication: Fabrication
    anchors: tuple[Anchor, ...]
    proximity: tuple[Proximity, ...]
    nets: tuple[NetRule, ...]
    channel_arrays: tuple[tuple[str, int], ...] = ()
    corner_radius_mil: float = 0.0
    board_outline_mil: tuple[tuple[float, float], ...] = ()
    silk_policy: str = "all"
    pours: tuple[PourPlan, ...] = ()
    outer_layer_gnd_pour: str = "both"
    pour_l3_gnd: bool = True
    keepouts: tuple[KeepoutPlan, ...] = ()
    stitching: StitchingPlan | None = None
    auto_split_power: bool = False
    include_agnd_island: bool = False
    routing_layers: tuple[int, ...] = ()
    plane_layers: tuple[int, ...] = ()
    allow_existing_copper: bool = False
    diff_pairs: tuple[DiffPairPlan, ...] = ()
    length_groups: tuple[LengthGroupPlan, ...] = ()
    auto_3w_hs_clearance: bool = False
    companion_return_vias: bool = True
    bus_rivers: tuple[BusRiverPlan, ...] = ()
    layer_directions: dict[int, str] | None = None
    via_cost_bias: str = "balanced"
    skip_poured_power_nets: bool = True
    gloss_tracks: bool = True
    outer_layer_gnd_pour_explicit: bool = False
    allow_custom_crystal_geometry: bool = False
    bga_vippo: bool | None = None
    master_tier: str | None = None
    outline_preset: str | None = None
    outline_vertices_mil: tuple[tuple[float, float, float], ...] = ()
    cutouts: tuple[CutoutPlan, ...] = ()
    density_mode: str = "standard"
    edge_overhang_allow: bool = True
    eligible_routing_layers: tuple[int, ...] = ()
    resolved_stackup: ResolvedStackup | None = None
    has_explicit_layer_roles: bool = False

    @property
    def stackup_layer_count(self) -> int:
        if self.resolved_stackup is not None:
            return self.resolved_stackup.layer_count
        if self.stackup in JLCPCB_STACKUPS:
            return JLCPCB_STACKUPS[self.stackup].layers
        return resolve_stackup(stackup_code=self.stackup).layer_count

    def to_resolved_design_config(self, config_id: str = "board_plan") -> ResolvedDesignConfig:
        """Summarize resolved board-plan defaults and provenance via `ResolvedDesignConfig`."""
        st = self.resolved_stackup or resolve_stackup(stackup_code=self.stackup)
        cfg = ResolvedDesignConfig(
            config_id=config_id,
            active_rules=builtin_core_rules(),
            invalidation_tokens={"stackup_evidence_status": st.evidence_status},
        )
        cfg.set_value(
            "stackup",
            st.code,
            source="board_plan.custom_stackup" if st.is_custom else "board_plan.stackup",
            category=RuleCategory.USER_LOCKED,
            rule_id="CORE_STACKUP_NO_SILENT_ALIAS",
            is_default=False,
            raw_input=self.stackup,
        )
        cfg.set_value(
            "layers",
            st.layer_count,
            source=st.source,
            category=RuleCategory.ENGINEERING_FACT,
            rule_id="CORE_STACKUP_NO_SILENT_ALIAS",
            is_default=False,
            raw_input=st.layer_count,
        )
        cfg.set_value(
            "routing_layers",
            list(self.routing_layers) if self.routing_layers else list(st.signal_layer_ids),
            source="board_plan.routing_layers" if self.routing_layers else "stackup_resolver.default_signal_layers",
            category=RuleCategory.USER_LOCKED if self.routing_layers else RuleCategory.OPTIMIZATION_PREFERENCE,
            is_default=not bool(self.routing_layers),
            raw_input=list(self.routing_layers) if self.routing_layers else None,
        )
        cfg.set_value(
            "plane_layers",
            list(self.plane_layers) if self.plane_layers else list(st.plane_layer_ids),
            source="board_plan.plane_layers" if self.plane_layers else "stackup_resolver.default_plane_layers",
            category=RuleCategory.USER_LOCKED if self.plane_layers else RuleCategory.OPTIMIZATION_PREFERENCE,
            is_default=not bool(self.plane_layers),
            raw_input=list(self.plane_layers) if self.plane_layers else None,
        )
        elig = list(self.eligible_routing_layers) if self.eligible_routing_layers else list(st.signal_layer_ids)
        cfg.set_value(
            "eligible_routing_layers",
            elig,
            source="stackup_resolver.resolve_eligible_layers",
            category=RuleCategory.SCOPED_ENGINEERING_RULE,
            rule_id="CORE_PLANE_LAYER_NO_SIGNAL_ROUTE",
            is_default=False,
        )
        cfg.set_value(
            "outer_layer_gnd_pour",
            self.outer_layer_gnd_pour,
            source="board_plan.outer_layer_gnd_pour" if self.outer_layer_gnd_pour_explicit else "board_plan.default",
            category=RuleCategory.USER_LOCKED if self.outer_layer_gnd_pour_explicit else RuleCategory.OPTIMIZATION_PREFERENCE,
            is_default=not self.outer_layer_gnd_pour_explicit,
        )
        return cfg

    def validate_board(
        self,
        pcb: ParsedPcb,
        *,
        allow_existing_copper: bool | None = None,
        allow_cutouts: bool = True,
    ) -> None:
        copper = set(pcb.layers) & {1, 2, *range(15, 47)}
        if self.resolved_stackup is not None:
            expected = set(self.resolved_stackup.eda_layer_ids)
        else:
            stackup_layers = self.stackup_layer_count
            expected = {1, 2} if stackup_layers == 2 else ({1, 2} | set(range(15, 15 + stackup_layers - 2)))
        if copper != expected:
            raise ValueError(
                f"Stackup {self.stackup} expects copper layers {sorted(expected)}; found {sorted(copper)}"
            )
        x1, y1, x2, y2 = pcb.board_bbox
        if (
            getattr(pcb, "board_outline_unsupported", ())
            or not is_valid_board_outline(pcb.board_outline)
            or (not allow_cutouts and pcb.cutouts)
            or min(x2 - x1, y2 - y1) < 100
        ):
            raise ValueError(
                "Board-plan layout requires a valid closed board outline (rectangular or rounded/arc polygon), at least 100 mil per side"
            )
        eff_allow_copper = self.allow_existing_copper if allow_existing_copper is None else allow_existing_copper
        has_unlocked_copper = any(not t.locked for t in pcb.tracks) or bool(pcb.pours)
        if not eff_allow_copper and (has_unlocked_copper or (pcb.vias and not pcb.tracks) or pcb.regions):
            raise ValueError(
                "Board-plan layout requires a clean placement seed without unlocked copper or keepouts (set allow_existing_copper=true for ECO/pre-routed flows)"
            )
        if (
            not pcb.components
            or all(not c.pads for c in pcb.components.values())
            or any(not c.pads and not _is_optical_fiducial(c) for c in pcb.components.values())
        ):
            raise ValueError(
                "Board-plan layout requires placed or imported components with readable pad geometry"
            )
        if any(comp.layer_id not in {1, 2} for comp in pcb.components.values()):
            raise ValueError("Board-plan offline verification supports top (1) and bottom (2) assembly layers only")
        pads_by_net: dict[str, list[PcbPad]] = {}
        for component in pcb.components.values():
            for pad in component.pads:
                pads_by_net.setdefault(pad.net, []).append(pad)
        for rule in self.nets:
            pads = pads_by_net.get(rule.name, [])
            has_inner_route = any(15 <= lid <= 46 for lid in rule.layers)
            if len(pads) < 2 or (not has_inner_route and any(p.layer_id not in {12, *rule.layers} for p in pads)):
                raise ValueError(
                    f"nets: {rule.name!r} needs at least two pads compatible with layers {list(rule.layers)}"
                )
        for anchor in self.anchors:
            comp_a = pcb.components.get(anchor.ref)
            in_board = (
                point_in_polygon(anchor.x, anchor.y, pcb.board_outline, eps=-0.5)
                if len(pcb.board_outline) >= 3
                else (x1 < anchor.x < x2 and y1 < anchor.y < y2)
            )
            if not in_board and self.edge_overhang_allow and comp_a is not None:
                from .pcb_macros import is_edge_overhang_allowed_component

                if is_edge_overhang_allowed_component(anchor.ref, comp_a):
                    poly_chk = pcb.board_outline if len(pcb.board_outline) >= 3 else [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
                    in_board = distance_point_to_polygon_edges(anchor.x, anchor.y, poly_chk) <= 100.0
            if anchor.ref not in pcb.components or not in_board:
                raise ValueError(
                    f"anchors: {anchor.ref!r} must be a PCB component with coordinates inside the board"
                )
            if anchor.layer_id not in {1, 2}:
                raise ValueError(f"anchors: {anchor.ref!r} layer_id must be 1 (top) or 2 (bottom)")
        for rule in self.proximity:
            moving_ref, reference_ref = split_pad(rule.moving)[0], split_pad(rule.reference)[0]
            moving = find_pad(pcb, rule.moving)
            reference = find_pad(pcb, rule.reference)
            if moving_ref == reference_ref or not moving.net or moving.net != reference.net:
                raise ValueError(
                    f"proximity: {rule.moving} and {rule.reference} must be distinct components on the same connected net"
                )
            if moving.layer_id not in {1, 2, 12} or reference.layer_id not in {1, 2, 12}:
                raise ValueError(
                    f"proximity: {rule.moving} and {rule.reference} must lie on outer or through-hole copper layers"
                )


def _fields(
    value: Any, required: set[str], name: str, *, optional: set[str] | None = None
) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    missing = required - value.keys()
    unknown = value.keys() - required - (optional or set())
    if missing or unknown:
        raise ValueError(f"{name}: missing {sorted(missing)}, unknown {sorted(unknown)}")
    return value


def _text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a nonempty string")
    return value.strip()


def _number(value: Any, name: str, *, positive: bool = True) -> float:
    if type(value) not in {int, float} or not math.isfinite(value) or (positive and value <= 0):
        qualifier = "positive finite" if positive else "finite"
        raise ValueError(f"{name} must be a {qualifier} number")
    return float(value)


def _items(value: Any, name: str) -> list[Any]:
    if not isinstance(value, list):
        raise ValueError(f"{name} must be an array")
    return value


def _source(value: Any, *, default_basis: str | None = None) -> Source:
    if value is None and default_basis is not None:
        return Source("https://agent-eda-flow.local/agent-plan", "agent", default_basis)
    if isinstance(value, str) and value.strip():
        txt = value.strip()
        parsed = urlsplit(txt)
        if parsed.scheme in {"https", "http"} and parsed.hostname:
            return Source(txt, "agent", default_basis or "Agent engineering rule")
        return Source("https://agent-eda-flow.local/agent-plan", "agent", txt)
    if default_basis is not None and isinstance(value, dict):
        fields = _fields(value, set(), "source", optional={"url", "section", "basis"})
        url = _text(fields["url"], "source.url") if fields.get("url") else "https://agent-eda-flow.local/agent-plan"
        parsed_url = urlsplit(url)
        if parsed_url.scheme not in {"https", "http"} or not parsed_url.hostname:
            raise ValueError("source.url must be an absolute HTTP(S) URL")
        sec = _text(fields["section"], "source.section") if fields.get("section") else "agent"
        bas = _text(fields["basis"], "source.basis") if fields.get("basis") else default_basis
        return Source(url, sec, bas)
    fields = _fields(value, {"url", "section", "basis"}, "source")
    url = _text(fields["url"], "source.url")
    parsed_url = urlsplit(url)
    if parsed_url.scheme not in {"https", "http"} or not parsed_url.hostname:
        raise ValueError("source.url must be an absolute HTTP(S) URL")
    return Source(
        url, _text(fields["section"], "source.section"), _text(fields["basis"], "source.basis")
    )


def _parse_side_layer(item: dict[str, Any], name: str) -> int:
    raw_lid = item.get("layer_id")
    raw_side = item.get("side")
    if raw_lid is not None:
        if type(raw_lid) is not int or raw_lid not in {1, 2}:
            raise ValueError(f"{name}.layer_id must be 1 (top) or 2 (bottom)")
        return raw_lid
    if raw_side is not None:
        s = _text(raw_side, f"{name}.side").lower()
        if s in {"top", "front", "f", "t", "l1", "1"}:
            return 1
        if s in {"bottom", "bot", "back", "b", "l2", "2"}:
            return 2
        raise ValueError(f"{name}.side must be 'top' or 'bottom'")
    return 1


def load_board_plan(path: Path) -> BoardPlan:
    raw_doc = json.loads(path.read_text(encoding="utf-8-sig"))
    req_fields = {"schema", "fabrication"} if isinstance(raw_doc, dict) and raw_doc.get("custom_stackup") is not None else {"schema", "stackup", "fabrication"}
    data = _fields(
        raw_doc,
        req_fields,
        "board plan",
        optional={
            "stackup", "layers", "custom_stackup", "layer_roles",
            "anchors", "proximity", "nets", "channel_arrays",
            "passive_banks", "arrays", "silk_policy",
            "corner_radius_mil", "corner_radius_mm",
            "board_outline_mil", "board_outline_mm",
            "outline_polygon_mil", "outline_polygon_mm", "outline_preset",
            "cutouts_mil", "cutouts_mm", "cutouts",
            "density_mode", "edge_overhang_allow",
            "pours", "outer_layer_gnd_pour", "pour_l3_gnd",
            "keepouts", "stitching",
            "auto_split_power", "include_agnd_island",
            "routing_layers", "plane_layers", "allow_existing_copper",
            "diff_pairs", "length_groups", "auto_3w_hs_clearance", "companion_return_vias",
            "bus_rivers", "layer_directions", "via_cost_bias", "skip_poured_power_nets", "gloss_tracks",
            "allow_custom_crystal_geometry", "bga_vippo", "master_tier",
            "notes", "description", "comment", "version", "author",
        },
    )
    if data["schema"] != "agent-eda-flow/board-plan/v1":
        raise ValueError("Unsupported board plan schema; expected agent-eda-flow/board-plan/v1")

    raw_custom_stackup = data.get("custom_stackup")
    raw_stackup_code = _text(data["stackup"], "stackup") if data.get("stackup") is not None else None
    resolved_stackup = resolve_stackup(
        layers=data.get("layers"),
        stackup_code=raw_stackup_code,
        custom_stackup=raw_custom_stackup,
    )
    stackup = resolved_stackup.code
    stackup_layers = resolved_stackup.layer_count
    all_stackup_cu = resolved_stackup.eda_layer_ids
    allowed_net_layers = set(all_stackup_cu)

    # Parse layer_roles, routing_layers, plane_layers, and layer_directions BEFORE nets / diff_pairs / bus_rivers!
    effective_stackup = resolved_stackup
    raw_layer_roles = data.get("layer_roles")
    if raw_layer_roles is not None:
        effective_stackup = swap_layer_roles(effective_stackup, raw_layer_roles)

    routing_layers: tuple[int, ...] = ()
    if data.get("routing_layers") is not None:
        rl_raw = _items(data["routing_layers"], "routing_layers")
        if (
            not rl_raw
            or any(type(lid) is not int or lid not in allowed_net_layers for lid in rl_raw)
            or len(set(rl_raw)) != len(rl_raw)
        ):
            raise ValueError(
                f"routing_layers must select distinct copper layers from {sorted(allowed_net_layers)} for {stackup}"
            )
        routing_layers = tuple(rl_raw)

    plane_layers: tuple[int, ...] = ()
    if data.get("plane_layers") is not None:
        pl_raw = _items(data["plane_layers"], "plane_layers")
        if (
            any(type(lid) is not int or lid not in allowed_net_layers for lid in pl_raw)
            or len(set(pl_raw)) != len(pl_raw)
        ):
            raise ValueError(
                f"plane_layers must select distinct copper layers from {sorted(allowed_net_layers)} for {stackup}"
            )
        plane_layers = tuple(pl_raw)

    if routing_layers and plane_layers and (set(routing_layers) & set(plane_layers)):
        raise ValueError(
            f"routing_layers and plane_layers cannot overlap: {sorted(set(routing_layers) & set(plane_layers))}"
        )

    layer_directions: dict[int, str] | None = None
    raw_ld = data.get("layer_directions")
    explicit_dir_dict = False
    if raw_ld is not None:
        if isinstance(raw_ld, str):
            val_dir = raw_ld.strip().lower()
            if val_dir not in {"free", "horizontal", "vertical", "off"}:
                raise ValueError("layer_directions string must be 'free', 'horizontal', 'vertical', or 'off'")
            layer_directions = {lid: val_dir for lid in all_stackup_cu}
        elif isinstance(raw_ld, dict):
            explicit_dir_dict = True
            layer_directions = {}
            for k_ld, v_ld in raw_ld.items():
                lid_ld = _parse_symbolic_layer_id(k_ld, "layer_directions")
                if lid_ld not in allowed_net_layers:
                    raise ValueError(f"layer_directions: layer {lid_ld} is not in stackup {stackup}")
                d_val = str(v_ld).strip().lower()
                if d_val not in {"free", "horizontal", "vertical", "off"}:
                    raise ValueError(
                        f"layer_directions[{k_ld}]: must be 'free', 'horizontal', 'vertical', or 'off'"
                    )
                layer_directions[lid_ld] = d_val
        else:
            raise ValueError(
                "layer_directions must be a string ('free') or an object mapping layer_id -> direction"
            )

    # Synchronize effective stackup roles with explicit routing_layers / plane_layers / layer_directions
    role_sync: dict[int, str] = {}
    if routing_layers or plane_layers:
        for lid in plane_layers:
            role_sync[lid] = "PLANE"
        for lid in routing_layers:
            if effective_stackup.get_layer_by_eda_id(lid).role == "PLANE":
                role_sync[lid] = "SIGNAL"
    elif explicit_dir_dict and raw_layer_roles is None and raw_custom_stackup is None and layer_directions is not None:
        for lid, d_val in layer_directions.items():
            if d_val == "off":
                role_sync[lid] = "PLANE"
            elif effective_stackup.get_layer_by_eda_id(lid).role == "PLANE":
                role_sync[lid] = "SIGNAL"
    if role_sync:
        effective_stackup = swap_layer_roles(effective_stackup, role_sync)

    has_explicit_role_config = bool(
        routing_layers
        or plane_layers
        or raw_layer_roles is not None
        or raw_custom_stackup is not None
        or explicit_dir_dict
    )
    if routing_layers or plane_layers:
        eff_rl_arg: tuple[int, ...] | None = routing_layers or None
        eff_pl_arg: tuple[int, ...] | None = plane_layers or None
    elif explicit_dir_dict and raw_layer_roles is None and raw_custom_stackup is None and layer_directions is not None:
        off_lids = tuple(lid for lid, d_val in layer_directions.items() if d_val == "off")
        eff_rl_arg = None
        eff_pl_arg = off_lids or None
    else:
        eff_rl_arg = None
        eff_pl_arg = None

    eligible_routing_layers = resolve_eligible_layers(
        effective_stackup,
        routing_layers=eff_rl_arg,
        plane_layers=eff_pl_arg,
        source_field="board_plan",
    )
    auto_eligible_layers = eligible_routing_layers
    auto_eligible_set = set(auto_eligible_layers)
    # When a board plan declares explicit layer roles/routing/planes/custom_stackup/directions,
    # explicit net/diff_pair/bus_river layers MUST stay strictly within `eligible_routing_layers`.
    # For minimal legacy built-in plans that omit all role declarations, any valid stackup copper
    # layer remains allowed explicitly while illegal IDs (e.g. 999) are still rejected fail-fast.
    explicit_allowed_routing: tuple[int, ...] = (
        eligible_routing_layers if has_explicit_role_config else all_stackup_cu
    )
    explicit_plane_guard: tuple[int, ...] | None = (
        (eff_pl_arg if eff_pl_arg is not None else effective_stackup.plane_layer_ids)
        if has_explicit_role_config
        else None
    )
    corner_radius_mil = 0.0
    if "corner_radius_mil" in data and data["corner_radius_mil"] is not None:
        corner_radius_mil = _number(data["corner_radius_mil"], "corner_radius_mil", positive=False)
    elif "corner_radius_mm" in data and data["corner_radius_mm"] is not None:
        corner_radius_mil = round(_number(data["corner_radius_mm"], "corner_radius_mm", positive=False) * MM_TO_MIL, 3)

    outline_preset: str | None = None
    if data.get("outline_preset") is not None:
        outline_preset = _text(data["outline_preset"], "outline_preset").lower().replace("-", "_")
        if outline_preset not in OUTLINE_PRESETS:
            raise ValueError(f"Unknown outline_preset {data['outline_preset']!r}; expected one of {sorted(OUTLINE_PRESETS)}")

    outline_vertices_mil: tuple[tuple[float, float, float], ...] = ()
    board_outline_mil: list[tuple[float, float]] = []
    raw_outline = None
    outline_scale = 1.0
    outline_key_name = "board_outline"
    for k_out, sc_out in (
        ("outline_polygon_mil", 1.0),
        ("outline_polygon_mm", MM_TO_MIL),
        ("board_outline_mil", 1.0),
        ("board_outline_mm", MM_TO_MIL),
    ):
        if data.get(k_out) is not None:
            raw_outline = data[k_out]
            outline_scale = sc_out
            outline_key_name = k_out
            break
    if raw_outline is not None:
        outline_vertices_mil = _parse_vertex_list_mil(
            raw_outline,
            outline_key_name,
            scale=outline_scale,
            default_radius_mil=corner_radius_mil,
        )
    elif outline_preset is not None:
        outline_vertices_mil = get_outline_preset_vertices_mil(outline_preset)

    if outline_vertices_mil:
        has_fillet = any(v[2] > 1e-3 for v in outline_vertices_mil)
        if has_fillet:
            board_outline_mil = expand_filleted_polygon(outline_vertices_mil)
        else:
            board_outline_mil = [(v[0], v[1]) for v in outline_vertices_mil]

    def _parse_cutout_item(item_c: Any, label_c: str, default_scale: float) -> CutoutPlan:
        if isinstance(item_c, list):
            if len(item_c) == 4 and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in item_c):
                x1c, y1c, x2c, y2c = (round(float(v) * default_scale, 3) for v in item_c)
                verts_c = ((x1c, y1c, 0.0), (x2c, y1c, 0.0), (x2c, y2c, 0.0), (x1c, y2c, 0.0))
                return CutoutPlan(label_c, tuple((v[0], v[1]) for v in verts_c), verts_c, shape="rect")
            verts_c = _parse_vertex_list_mil(item_c, label_c, scale=default_scale)
            poly_c = tuple(expand_filleted_polygon(verts_c)) if any(v[2] > 1e-3 for v in verts_c) else tuple((v[0], v[1]) for v in verts_c)
            return CutoutPlan(label_c, poly_c, verts_c, shape="polygon")
        if not isinstance(item_c, dict):
            raise ValueError(f"{label_c} must be an object or coordinate list")
        cname = str(item_c.get("name") or label_c)
        c_type = str(item_c.get("type") or item_c.get("shape") or "").strip().lower()
        # Circle cutout
        raw_circ = item_c.get("circle_mil") or item_c.get("circle_mm") or item_c.get("circle")
        if raw_circ is not None or c_type == "circle" or ("cx" in item_c and "cy" in item_c and ("r" in item_c or "radius" in item_c or "d" in item_c or "diameter" in item_c)):
            sc_c = MM_TO_MIL if ("circle_mm" in item_c or (default_scale != 1.0 and "circle_mil" not in item_c)) else 1.0
            src_c = raw_circ if raw_circ is not None else item_c
            if isinstance(src_c, (list, tuple)) and len(src_c) == 3:
                cx_c, cy_c, r_c = (float(src_c[0]) * sc_c, float(src_c[1]) * sc_c, float(src_c[2]) * sc_c)
            elif isinstance(src_c, dict):
                cx_c = _number(src_c["cx"], f"{label_c}.cx", positive=False) * sc_c
                cy_c = _number(src_c["cy"], f"{label_c}.cy", positive=False) * sc_c
                if "r" in src_c or "radius" in src_c:
                    r_c = _number(src_c.get("r", src_c.get("radius")), f"{label_c}.r") * sc_c
                elif "d" in src_c or "diameter" in src_c:
                    r_c = _number(src_c.get("d", src_c.get("diameter")), f"{label_c}.d") * 0.5 * sc_c
                else:
                    raise ValueError(f"{label_c}: circle cutout requires r/radius or d/diameter")
            else:
                raise ValueError(f"{label_c}: invalid circle cutout spec")
            verts_c = tuple(circle_vertices(cx_c, cy_c, r_c))
            return CutoutPlan(cname, tuple(expand_filleted_polygon(verts_c)), verts_c, shape="circle")
        # Stadium slot cutout
        raw_slot = item_c.get("slot_mil") or item_c.get("slot_mm") or item_c.get("slot")
        if raw_slot is not None or c_type == "slot" or ({"x1", "y1", "x2", "y2", "width"} <= item_c.keys()):
            sc_s = MM_TO_MIL if ("slot_mm" in item_c or (default_scale != 1.0 and "slot_mil" not in item_c)) else 1.0
            src_s = raw_slot if raw_slot is not None else item_c
            if isinstance(src_s, (list, tuple)) and len(src_s) == 5:
                sx1, sy1, sx2, sy2, sw = (float(v) * sc_s for v in src_s)
            elif isinstance(src_s, dict):
                sx1 = _number(src_s["x1"], f"{label_c}.x1", positive=False) * sc_s
                sy1 = _number(src_s["y1"], f"{label_c}.y1", positive=False) * sc_s
                sx2 = _number(src_s["x2"], f"{label_c}.x2", positive=False) * sc_s
                sy2 = _number(src_s["y2"], f"{label_c}.y2", positive=False) * sc_s
                sw = _number(src_s.get("width", src_s.get("w")), f"{label_c}.width") * sc_s
            else:
                raise ValueError(f"{label_c}: slot cutout requires [x1, y1, x2, y2, width] or dict")
            verts_c = tuple(stadium_slot_vertices(sx1, sy1, sx2, sy2, sw))
            return CutoutPlan(cname, tuple(expand_filleted_polygon(verts_c)), verts_c, shape="slot")
        # Rectangle cutout
        raw_rect = item_c.get("rect_mil") or item_c.get("rect_mm") or item_c.get("rect")
        if raw_rect is not None or c_type == "rect" or ({"x1", "y1", "x2", "y2"} <= item_c.keys()) or ({"x", "y", "w", "h"} <= item_c.keys()):
            sc_r = MM_TO_MIL if ("rect_mm" in item_c or (default_scale != 1.0 and "rect_mil" not in item_c)) else 1.0
            if raw_rect is not None:
                if not isinstance(raw_rect, (list, tuple)) or len(raw_rect) != 4:
                    raise ValueError(f"{label_c}.rect must be [x1, y1, x2, y2]")
                x1r, y1r, x2r, y2r = (round(float(v) * sc_r, 3) for v in raw_rect)
            elif {"x1", "y1", "x2", "y2"} <= item_c.keys():
                x1r = round(_number(item_c["x1"], f"{label_c}.x1", positive=False) * sc_r, 3)
                y1r = round(_number(item_c["y1"], f"{label_c}.y1", positive=False) * sc_r, 3)
                x2r = round(_number(item_c["x2"], f"{label_c}.x2", positive=False) * sc_r, 3)
                y2r = round(_number(item_c["y2"], f"{label_c}.y2", positive=False) * sc_r, 3)
            else:
                x1r = round(_number(item_c["x"], f"{label_c}.x", positive=False) * sc_r, 3)
                y1r = round(_number(item_c["y"], f"{label_c}.y", positive=False) * sc_r, 3)
                x2r = round(x1r + _number(item_c["w"], f"{label_c}.w") * sc_r, 3)
                y2r = round(y1r + _number(item_c["h"], f"{label_c}.h") * sc_r, 3)
            cr_c = round(float(item_c.get("corner_radius", item_c.get("r", 0.0))) * sc_r, 3)
            verts_c = ((x1r, y1r, cr_c), (x2r, y1r, cr_c), (x2r, y2r, cr_c), (x1r, y2r, cr_c))
            poly_c = tuple(expand_filleted_polygon(verts_c)) if cr_c > 1e-3 else tuple((v[0], v[1]) for v in verts_c)
            return CutoutPlan(cname, poly_c, verts_c, shape="rect")
        # Polygon cutout
        for pk, psc in (
            ("polygon_mil", 1.0),
            ("polygon_mm", MM_TO_MIL),
            ("polygon", default_scale),
            ("points_mil", 1.0),
            ("points_mm", MM_TO_MIL),
            ("points", default_scale),
        ):
            if item_c.get(pk) is not None:
                cr_p = round(float(item_c.get("corner_radius", 0.0)) * psc, 3)
                verts_c = _parse_vertex_list_mil(item_c[pk], f"{label_c}.{pk}", scale=psc, default_radius_mil=cr_p)
                poly_c = tuple(expand_filleted_polygon(verts_c)) if any(v[2] > 1e-3 for v in verts_c) else tuple((v[0], v[1]) for v in verts_c)
                return CutoutPlan(cname, poly_c, verts_c, shape="polygon")
        raise ValueError(f"{label_c}: cutout requires rect/slot/circle/polygon geometry")

    cutouts_plan: list[CutoutPlan] = []
    for ckey, cscale in (("cutouts_mm", MM_TO_MIL), ("cutouts_mil", 1.0), ("cutouts", 1.0)):
        for raw_c in _items(data.get(ckey, []), ckey):
            cutouts_plan.append(_parse_cutout_item(raw_c, f"PLAN_CUTOUT_{len(cutouts_plan)}", cscale))

    fab_limits = (
        "min_track_mil",
        "copper_clearance_mil",
        "edge_clearance_mil",
        "min_drill_mil",
        "min_hole_gap_mil",
        "min_annular_ring_mil",
    )
    fab = _fields(data["fabrication"], {*fab_limits}, "fabrication", optional={"source", "basis", "note"})
    fab_src = fab.get("source") if fab.get("source") is not None else fab.get("basis", fab.get("note"))
    fabrication = Fabrication(
        **{name: _number(fab[name], name) for name in fab_limits},
        source=_source(fab_src, default_basis=f"Fabrication capability for {stackup}"),
    )
    anchors = []
    for value in _items(data.get("anchors", []), "anchors"):
        item = _fields(value, {"ref", "x", "y", "angle"}, "anchor", optional={"side", "layer_id"})
        angle = round(_number(item["angle"], "anchor.angle", positive=False) % 360.0, 2)
        anchors.append(
            Anchor(
                _text(item["ref"], "anchor.ref"),
                _number(item["x"], "anchor.x", positive=False),
                _number(item["y"], "anchor.y", positive=False),
                angle,
                _parse_side_layer(item, "anchor"),
            )
        )

    # Declarative 1D/2D aligned banks (`passive_banks` / `arrays`) expand into locked Anchors (`v3.16`)
    for bank_key in ("passive_banks", "arrays"):
        for idx_b, value in enumerate(_items(data.get(bank_key, []), bank_key)):
            bank = _fields(
                value,
                {"refs"},
                f"{bank_key}[{idx_b}]",
                optional={
                    "name", "origin", "origin_mm", "pitch", "pitch_mm",
                    "cols", "angle", "side", "layer_id",
                },
            )
            bname = str(bank.get("name") or f"{bank_key}[{idx_b}]")
            raw_org = bank.get("origin")
            scale = 1.0
            if raw_org is None and bank.get("origin_mm") is not None:
                raw_org = bank["origin_mm"]
                scale = 1.0 / 0.0254
            if not isinstance(raw_org, list) or len(raw_org) != 2:
                raise ValueError(f"{bname}: requires origin [x, y] or origin_mm [x_mm, y_mm]")
            ox_b = _number(raw_org[0], f"{bname}.origin[0]", positive=False) * scale
            oy_b = _number(raw_org[1], f"{bname}.origin[1]", positive=False) * scale
            raw_pitch = bank.get("pitch")
            p_scale = 1.0
            if raw_pitch is None and bank.get("pitch_mm") is not None:
                raw_pitch = bank["pitch_mm"]
                p_scale = 1.0 / 0.0254
            if raw_pitch is None:
                px_b, py_b = (70.0, 105.0)
            else:
                if not isinstance(raw_pitch, list) or len(raw_pitch) != 2:
                    raise ValueError(f"{bname}: pitch / pitch_mm must be [dx, dy]")
                px_b = _number(raw_pitch[0], f"{bname}.pitch[0]", positive=False) * p_scale
                py_b = _number(raw_pitch[1], f"{bname}.pitch[1]", positive=False) * p_scale
            refs_b = [_text(r, f"{bname}.refs") for r in _items(bank["refs"], f"{bname}.refs")]
            if not refs_b:
                raise ValueError(f"{bname}: refs must be non-empty")
            cols_b = int(bank.get("cols") or len(refs_b))
            if cols_b < 1:
                raise ValueError(f"{bname}: cols must be >= 1")
            ang_b = round(_number(bank.get("angle", 0.0), f"{bname}.angle", positive=False) % 360.0, 2)
            lid_b = _parse_side_layer(bank, bname)
            for k_r, ref_k in enumerate(refs_b):
                c_idx = k_r % cols_b
                r_idx = k_r // cols_b
                anchors.append(
                    Anchor(
                        ref_k,
                        round(ox_b + c_idx * px_b, 2),
                        round(oy_b + r_idx * py_b, 2),
                        ang_b,
                        lid_b,
                    )
                )

    arrays = []
    for value in _items(data.get("channel_arrays", []), "channel_arrays"):
        array = _fields(value, {"name", "origin", "pitch", "template", "channels"}, "channel_array")
        name = _text(array["name"], "channel_array.name")
        ox, oy = (_number(number, f"{name}.origin", positive=False) for number in _items(array["origin"], f"{name}.origin"))
        dx, dy = (_number(number, f"{name}.pitch", positive=False) for number in _items(array["pitch"], f"{name}.pitch"))
        if not (dx or dy):
            raise ValueError(f"{name}: repeated channels require a nonzero pitch")
        template = []
        for row in _items(array["template"], f"{name}.template"):
            slot = _fields(row, {"dx", "dy", "angle"}, "channel role", optional={"side", "layer_id"})
            local_x, local_y, angle = (
                _number(slot[key], f"{name}.template.{key}", positive=False)
                for key in ("dx", "dy", "angle")
            )
            angle = round(angle % 360.0, 2)
            template.append((local_x, local_y, angle, _parse_side_layer(slot, f"{name}.template")))
        channels = _items(array["channels"], f"{name}.channels")
        if not template or len(channels) < 2:
            raise ValueError(f"{name}: at least two channels and one role are required")
        for index, refs in enumerate(channels):
            refs = _items(refs, f"{name}.channels[{index}]")
            if len(refs) != len(template):
                raise ValueError(f"{name}: channel {index} must bind every template role")
            for ref, (local_x, local_y, angle, lid_slot) in zip(refs, template, strict=True):
                anchors.append(Anchor(_text(ref, f"{name}.ref"), ox + index * dx + local_x,
                                      oy + index * dy + local_y, angle, lid_slot))
        arrays.append((name, len(channels)))

    proximity = []
    for value in _items(data.get("proximity", []), "proximity"):
        item = _fields(
            value,
            {"moving", "reference", "max_distance_mil"},
            "proximity",
            optional={"source", "basis", "note"},
        )
        p_mov = _text(item["moving"], "proximity.moving")
        p_ref = _text(item["reference"], "proximity.reference")
        p_src = item.get("source") if item.get("source") is not None else item.get("basis", item.get("note"))
        proximity.append(
            Proximity(
                p_mov,
                p_ref,
                _number(item["max_distance_mil"], "proximity.max_distance_mil"),
                _source(p_src, default_basis=f"Keep {p_mov} close to {p_ref}"),
            )
        )

    nets = []
    for idx_n, value in enumerate(_items(data.get("nets", []), "nets")):
        item = _fields(
            value,
            {"name", "min_width_mil"},
            "net",
            optional={
                "priority", "source", "basis", "note",
                "layers", "clearance_mil", "via_od_mil", "via_drill_mil",
                "diff_pair", "diff_gap_mil", "max_length_mil", "max_length_mm",
            },
        )
        prio_raw = item.get("priority", False)
        if type(prio_raw) is not bool:
            raise ValueError("net.priority must be a boolean")
        n_name = _text(item["name"], "net.name")
        if "layers" in item and item["layers"] is not None:
            raw_net_layers = _items(item["layers"], f"nets[{idx_n}].layers")
            if not raw_net_layers or any(type(layer) is not int for layer in raw_net_layers):
                raise ValueError(
                    f"nets[{idx_n}].layers ({n_name!r}): must be a non-empty list of integer copper layer IDs"
                )
            if len(set(raw_net_layers)) != len(raw_net_layers):
                raise ValueError(
                    f"nets[{idx_n}].layers ({n_name!r}): duplicate layer IDs in {raw_net_layers}"
                )
            layers_tuple = resolve_eligible_layers(
                effective_stackup,
                routing_layers=explicit_allowed_routing,
                plane_layers=explicit_plane_guard,
                explicit_layers=raw_net_layers,
                source_field=f"nets[{idx_n}].layers ({n_name})",
            )
        else:
            default_nl = tuple(lid for lid in (1, 2) if lid in auto_eligible_set)
            layers_tuple = default_nl if default_nl else tuple(auto_eligible_layers)
        clr_n = _number(item["clearance_mil"], "net.clearance_mil") if item.get("clearance_mil") is not None else None
        vod_n = _number(item["via_od_mil"], "net.via_od_mil") if item.get("via_od_mil") is not None else None
        vdr_n = _number(item["via_drill_mil"], "net.via_drill_mil") if item.get("via_drill_mil") is not None else None
        dp_n = _text(item["diff_pair"], "net.diff_pair") if item.get("diff_pair") is not None else None
        dg_n = _number(item["diff_gap_mil"], "net.diff_gap_mil") if item.get("diff_gap_mil") is not None else None
        ml_n: float | None = None
        if item.get("max_length_mil") is not None:
            ml_n = _number(item["max_length_mil"], "net.max_length_mil")
        elif item.get("max_length_mm") is not None:
            ml_n = round(_number(item["max_length_mm"], "net.max_length_mm") / 0.0254, 2)
        n_src = item.get("source") if item.get("source") is not None else item.get("basis", item.get("note"))
        nets.append(
            NetRule(
                n_name,
                _number(item["min_width_mil"], "net.min_width_mil"),
                prio_raw,
                layers_tuple,
                _source(n_src, default_basis=f"Net rule for {n_name}"),
                clearance_mil=clr_n,
                via_od_mil=vod_n,
                via_drill_mil=vdr_n,
                diff_pair=dp_n,
                diff_gap_mil=dg_n,
                max_length_mil=ml_n,
            )
        )

    def _parse_optional_poly(item_d: dict[str, Any], label: str) -> tuple[tuple[float, float], ...]:
        if item_d.get("polygon_mil") is not None:
            pts_o = _items(item_d["polygon_mil"], f"{label}.polygon_mil")
            return tuple((_number(p[0], f"{label}.x", positive=False), _number(p[1], f"{label}.y", positive=False)) for p in pts_o)
        if item_d.get("polygon_mm") is not None:
            pts_o = _items(item_d["polygon_mm"], f"{label}.polygon_mm")
            return tuple((round(_number(p[0], f"{label}.x", positive=False) / 0.0254, 3), round(_number(p[1], f"{label}.y", positive=False) / 0.0254, 3)) for p in pts_o)
        if item_d.get("rect_mil") is not None:
            r = _items(item_d["rect_mil"], f"{label}.rect_mil")
            if len(r) != 4:
                raise ValueError(f"{label}.rect_mil must be [x1, y1, x2, y2]")
            x1r, y1r, x2r, y2r = (_number(v, f"{label}.rect_mil", positive=False) for v in r)
            return ((x1r, y1r), (x2r, y1r), (x2r, y2r), (x1r, y2r))
        if item_d.get("rect_mm") is not None:
            r = _items(item_d["rect_mm"], f"{label}.rect_mm")
            if len(r) != 4:
                raise ValueError(f"{label}.rect_mm must be [x1, y1, x2, y2]")
            x1r, y1r, x2r, y2r = (round(_number(v, f"{label}.rect_mm", positive=False) / 0.0254, 3) for v in r)
            return ((x1r, y1r), (x2r, y1r), (x2r, y2r), (x1r, y2r))
        return ()

    pours_plan: list[PourPlan] = []
    for idx_p, val_p in enumerate(_items(data.get("pours", []), "pours")):
        ip_d = _fields(
            val_p,
            {"net"},
            f"pours[{idx_p}]",
            optional={"layer", "layer_id", "name", "order", "fineness", "keep_island", "polygon_mil", "polygon_mm", "rect_mil", "rect_mm"},
        )
        lid_p = _parse_symbolic_layer_id(ip_d.get("layer_id", ip_d.get("layer", 1)), f"pours[{idx_p}].layer")
        if lid_p not in all_stackup_cu:
            raise ValueError(f"pours[{idx_p}]: layer {lid_p} not in stackup {stackup} copper layers {list(all_stackup_cu)}")
        net_p = _text(ip_d["net"], f"pours[{idx_p}].net")
        pours_plan.append(
            PourPlan(
                net=net_p,
                layer_id=lid_p,
                name=str(ip_d.get("name") or f"POUR_L{lid_p}_{net_p}"),
                order=int(ip_d.get("order", 0)),
                fineness=int(ip_d.get("fineness", 3)),
                keep_island=bool(ip_d.get("keep_island", False)),
                polygon_mil=_parse_optional_poly(ip_d, f"pours[{idx_p}]"),
            )
        )

    keepouts_plan: list[KeepoutPlan] = []
    for idx_k, val_k in enumerate(_items(data.get("keepouts", []), "keepouts")):
        ik_d = _fields(
            val_k,
            set(),
            f"keepouts[{idx_k}]",
            optional={"name", "layers", "layer", "layer_id", "prohibit", "prohibit_types", "polygon_mil", "polygon_mm", "rect_mil", "rect_mm"},
        )
        poly_k = _parse_optional_poly(ik_d, f"keepouts[{idx_k}]")
        if len(poly_k) < 3:
            raise ValueError(f"keepouts[{idx_k}] requires rect_mm/rect_mil/polygon_mm/polygon_mil")
        raw_lk = ik_d.get("layers", ik_d.get("layer_id", ik_d.get("layer", "all")))
        if raw_lk == "all" or raw_lk == ["all"]:
            lids_k = all_stackup_cu
        elif isinstance(raw_lk, int):
            lids_k = (raw_lk,)
        elif isinstance(raw_lk, str):
            lids_k = (_parse_symbolic_layer_id(raw_lk, f"keepouts[{idx_k}].layers"),)
        else:
            lids_k = tuple(_parse_symbolic_layer_id(x, f"keepouts[{idx_k}].layers") for x in _items(raw_lk, f"keepouts[{idx_k}].layers"))
        proh_k = tuple(str(x).upper() for x in _items(ik_d.get("prohibit", ik_d.get("prohibit_types", ["POUR", "TRACK", "VIA"])), f"keepouts[{idx_k}].prohibit"))
        keepouts_plan.append(
            KeepoutPlan(
                name=str(ik_d.get("name") or f"PLAN_KEEPOUT_{idx_k}"),
                layers=lids_k,
                prohibit_types=proh_k,
                polygon_mil=poly_k,
            )
        )

    stitching_plan: StitchingPlan | None = None
    if data.get("stitching") is not None:
        st_d = _fields(
            data["stitching"],
            set(),
            "stitching",
            optional={"enabled", "gnd_net", "perimeter_pitch_mil", "interior_pitch_mil", "via_od_mil", "via_drill_mil", "clearance_mil", "grid_style", "stitch_islands"},
        )
        stitching_plan = StitchingPlan(
            enabled=bool(st_d.get("enabled", True)),
            gnd_net=str(st_d.get("gnd_net") or "GND"),
            perimeter_pitch_mil=_number(st_d["perimeter_pitch_mil"], "stitching.perimeter_pitch_mil") if st_d.get("perimeter_pitch_mil") is not None else None,
            interior_pitch_mil=_number(st_d["interior_pitch_mil"], "stitching.interior_pitch_mil", positive=False) if st_d.get("interior_pitch_mil") is not None else None,
            via_od_mil=_number(st_d["via_od_mil"], "stitching.via_od_mil") if st_d.get("via_od_mil") is not None else None,
            via_drill_mil=_number(st_d["via_drill_mil"], "stitching.via_drill_mil") if st_d.get("via_drill_mil") is not None else None,
            clearance_mil=_number(st_d["clearance_mil"], "stitching.clearance_mil") if st_d.get("clearance_mil") is not None else None,
            grid_style=str(st_d.get("grid_style") or "ortho"),
            stitch_islands=bool(st_d.get("stitch_islands", True)),
        )

    raw_outer_pour = data.get("outer_layer_gnd_pour")
    if raw_outer_pour is None or str(raw_outer_pour).strip().lower() == "auto":
        outer_layer_gnd_pour = "none" if stackup_layers >= 6 else "both"
        outer_layer_gnd_pour_explicit = False
    else:
        outer_layer_gnd_pour = str(raw_outer_pour).strip().lower()
        if outer_layer_gnd_pour not in {"both", "top-only", "bottom-only", "none", "pruned"}:
            raise ValueError(
                "outer_layer_gnd_pour must be 'both', 'top-only', 'bottom-only', 'none', 'pruned', or 'auto'"
            )
        outer_layer_gnd_pour_explicit = True
    density_mode = str(data.get("density_mode") or "standard").strip().lower()
    if density_mode not in {"standard", "compact", "commercial"}:
        raise ValueError("density_mode must be 'standard', 'compact', or 'commercial'")
    raw_edge_ov = data.get("edge_overhang_allow", True)
    if type(raw_edge_ov) is not bool:
        raise ValueError("edge_overhang_allow must be a boolean")
    edge_overhang_allow = raw_edge_ov
    pour_l3_gnd = bool(data.get("pour_l3_gnd", True))
    auto_split_power = bool(data.get("auto_split_power", False))
    include_agnd_island = bool(data.get("include_agnd_island", False))
    allow_existing_copper = bool(data.get("allow_existing_copper", False))
    allow_custom_crystal_geometry = bool(data.get("allow_custom_crystal_geometry", False))
    raw_bga_vippo = data.get("bga_vippo")
    if raw_bga_vippo is None:
        bga_vippo: bool | None = None
    elif isinstance(raw_bga_vippo, bool):
        bga_vippo = raw_bga_vippo
    else:
        raise ValueError("bga_vippo must be a boolean or null")
    raw_master_tier = data.get("master_tier")
    master_tier: str | None = None
    if raw_master_tier is not None:
        mt_s = _text(raw_master_tier, "master_tier").upper()
        if mt_s == "AUTO":
            master_tier = f"{stackup_layers}L"
        elif mt_s in {"2L", "4L", "6L", "8L", "10L", "12L"}:
            if mt_s != f"{stackup_layers}L":
                raise ValueError(
                    f"master_tier {mt_s!r} conflicts with stackup {stackup!r} ({stackup_layers}L)"
                )
            master_tier = mt_s
        else:
            raise ValueError("master_tier must be one of '2L', '4L', '6L', '8L', '10L', '12L', or 'auto'")
    auto_3w_hs_clearance = bool(data.get("auto_3w_hs_clearance", False))
    companion_return_vias = bool(data.get("companion_return_vias", True))
    skip_poured_power_nets = bool(data.get("skip_poured_power_nets", True))
    gloss_tracks = bool(data.get("gloss_tracks", True))
    via_cost_bias = str(data.get("via_cost_bias") or "balanced").strip().lower()
    if via_cost_bias not in {"low", "balanced", "high"}:
        raise ValueError("via_cost_bias must be 'low', 'balanced', or 'high'")

    diff_pairs_plan: list[DiffPairPlan] = []
    seen_dp_keys: set[tuple[str, str]] = set()
    for idx_dp, val_dp in enumerate(_items(data.get("diff_pairs", []), "diff_pairs")):
        dp_d = _fields(
            val_dp,
            {"pos", "neg", "width_mil", "gap_mil"},
            f"diff_pairs[{idx_dp}]",
            optional={
                "layers", "max_skew_mil", "max_skew_mm", "clearance_mil",
                "via_od_mil", "via_drill_mil", "note", "basis",
            },
        )
        dp_pos = _text(dp_d["pos"], f"diff_pairs[{idx_dp}].pos")
        dp_neg = _text(dp_d["neg"], f"diff_pairs[{idx_dp}].neg")
        if dp_pos == dp_neg:
            raise ValueError(f"diff_pairs[{idx_dp}]: pos and neg cannot be the same net")
        dp_w = _number(dp_d["width_mil"], f"diff_pairs[{idx_dp}].width_mil")
        dp_g = _number(dp_d["gap_mil"], f"diff_pairs[{idx_dp}].gap_mil")
        if dp_d.get("layers") is not None:
            dp_l_raw = _items(dp_d["layers"], f"diff_pairs[{idx_dp}].layers")
            if not dp_l_raw or any(type(lid) is not int for lid in dp_l_raw):
                raise ValueError(
                    f"diff_pairs[{idx_dp}].layers: must be a non-empty list of integer copper layer IDs"
                )
            if len(set(dp_l_raw)) != len(dp_l_raw):
                raise ValueError(
                    f"diff_pairs[{idx_dp}].layers: duplicate layer IDs in {dp_l_raw}"
                )
            dp_l = resolve_eligible_layers(
                effective_stackup,
                routing_layers=explicit_allowed_routing,
                plane_layers=explicit_plane_guard,
                explicit_layers=dp_l_raw,
                source_field=f"diff_pairs[{idx_dp}].layers",
            )
        else:
            inner_eligible = [lid for lid in auto_eligible_layers if 15 <= lid <= 46]
            if stackup_layers >= 6 and inner_eligible:
                pref_inner = 16 if 16 in auto_eligible_set else inner_eligible[0]
                cand_dp = [lid for lid in (1, pref_inner, 2) if lid in auto_eligible_set]
                dp_l = tuple(cand_dp) if cand_dp else tuple(auto_eligible_layers)
            else:
                cand_dp = [lid for lid in (1, 2) if lid in auto_eligible_set]
                dp_l = tuple(cand_dp) if cand_dp else tuple(auto_eligible_layers)
        if dp_d.get("max_skew_mil") is not None:
            dp_skew = _number(dp_d["max_skew_mil"], f"diff_pairs[{idx_dp}].max_skew_mil")
        elif dp_d.get("max_skew_mm") is not None:
            dp_skew = round(_number(dp_d["max_skew_mm"], f"diff_pairs[{idx_dp}].max_skew_mm") / 0.0254, 2)
        else:
            dp_skew = 12.0
        dp_clr = _number(dp_d["clearance_mil"], f"diff_pairs[{idx_dp}].clearance_mil") if dp_d.get("clearance_mil") is not None else max(12.0, round(dp_w * 2.2, 2))
        dp_vod = _number(dp_d["via_od_mil"], f"diff_pairs[{idx_dp}].via_od_mil") if dp_d.get("via_od_mil") is not None else None
        dp_vdr = _number(dp_d["via_drill_mil"], f"diff_pairs[{idx_dp}].via_drill_mil") if dp_d.get("via_drill_mil") is not None else None
        pk = (min(dp_pos, dp_neg), max(dp_pos, dp_neg))
        if pk not in seen_dp_keys:
            seen_dp_keys.add(pk)
            diff_pairs_plan.append(DiffPairPlan(dp_pos, dp_neg, dp_w, dp_g, dp_l, dp_skew, dp_clr, dp_vod, dp_vdr))

    # Also auto-synthesize DiffPairPlan entries from NetRule(diff_pair=..., diff_gap_mil=...)
    for nr in nets:
        if nr.diff_pair:
            pk = (min(nr.name, nr.diff_pair), max(nr.name, nr.diff_pair))
            if pk not in seen_dp_keys:
                seen_dp_keys.add(pk)
                diff_pairs_plan.append(
                    DiffPairPlan(
                        nr.name,
                        nr.diff_pair,
                        nr.min_width_mil,
                        nr.diff_gap_mil if nr.diff_gap_mil is not None else max(fabrication.copper_clearance_mil, 6.0),
                        nr.layers,
                        12.0,
                        nr.clearance_mil if nr.clearance_mil is not None else max(12.0, round(nr.min_width_mil * 2.2, 2)),
                        nr.via_od_mil,
                        nr.via_drill_mil,
                    )
                )

    length_groups_plan: list[LengthGroupPlan] = []
    for idx_lg, val_lg in enumerate(_items(data.get("length_groups", []), "length_groups")):
        lg_d = _fields(
            val_lg,
            {"name", "nets"},
            f"length_groups[{idx_lg}]",
            optional={"max_skew_mil", "max_skew_mm", "max_length_mil", "max_length_mm", "ref_net", "note"},
        )
        lg_name = _text(lg_d["name"], f"length_groups[{idx_lg}].name")
        lg_nets = tuple(_text(n, f"{lg_name}.nets") for n in _items(lg_d["nets"], f"{lg_name}.nets"))
        if len(lg_nets) < 2:
            raise ValueError(f"length_groups[{idx_lg}] ({lg_name}): requires at least 2 nets")
        if lg_d.get("max_skew_mil") is not None:
            lg_skew = _number(lg_d["max_skew_mil"], f"{lg_name}.max_skew_mil")
        elif lg_d.get("max_skew_mm") is not None:
            lg_skew = round(_number(lg_d["max_skew_mm"], f"{lg_name}.max_skew_mm") / 0.0254, 2)
        else:
            lg_skew = 150.0
        lg_maxl: float | None = None
        if lg_d.get("max_length_mil") is not None:
            lg_maxl = _number(lg_d["max_length_mil"], f"{lg_name}.max_length_mil")
        elif lg_d.get("max_length_mm") is not None:
            lg_maxl = round(_number(lg_d["max_length_mm"], f"{lg_name}.max_length_mm") / 0.0254, 2)
        lg_ref = _text(lg_d["ref_net"], f"{lg_name}.ref_net") if lg_d.get("ref_net") is not None else None
        length_groups_plan.append(LengthGroupPlan(lg_name, lg_nets, lg_skew, lg_maxl, lg_ref))

    bus_rivers_plan: list[BusRiverPlan] = []
    for idx_br, val_br in enumerate(_items(data.get("bus_rivers", []), "bus_rivers")):
        br_d = _fields(
            val_br,
            {"name", "nets"},
            f"bus_rivers[{idx_br}]",
            optional={
                "layer_id", "width_mil", "pitch_mil", "waypoints_mil", "waypoints_mm",
                "clearance_mil", "grid_trunk_mode", "lock_tracks", "via_od_mil", "via_drill_mil",
                "length_match_tol_mil", "length_match_tol_mm", "note",
            },
        )
        br_name = _text(br_d["name"], f"bus_rivers[{idx_br}].name")
        br_nets = tuple(_text(n, f"{br_name}.nets") for n in _items(br_d["nets"], f"{br_name}.nets"))
        if not br_nets:
            raise ValueError(f"bus_rivers[{idx_br}] ({br_name}): requires at least 1 net")
        raw_br_lid = br_d.get("layer_id")
        if raw_br_lid is None or (isinstance(raw_br_lid, str) and raw_br_lid.strip().lower() == "auto"):
            from .master_rules import recommend_bus_layer

            br_lid = recommend_bus_layer(
                br_name,
                effective_stackup,
                net_names=br_nets,
                available_layers=auto_eligible_layers,
            )
        else:
            parsed_br_lid = _parse_symbolic_layer_id(raw_br_lid, f"bus_rivers[{idx_br}].layer_id")
            br_lid = resolve_eligible_layers(
                effective_stackup,
                routing_layers=explicit_allowed_routing,
                plane_layers=explicit_plane_guard,
                explicit_layers=[parsed_br_lid],
                source_field=f"bus_rivers[{idx_br}].layer_id ({br_name})",
            )[0]
        br_w = _number(br_d["width_mil"], f"{br_name}.width_mil") if br_d.get("width_mil") is not None else max(fabrication.min_track_mil, 5.0)
        br_pitch = _number(br_d["pitch_mil"], f"{br_name}.pitch_mil") if br_d.get("pitch_mil") is not None else round(br_w + fabrication.copper_clearance_mil + 1.5, 2)
        br_clr = _number(br_d["clearance_mil"], f"{br_name}.clearance_mil") if br_d.get("clearance_mil") is not None else max(fabrication.copper_clearance_mil + 0.3, 5.0)
        br_mode = str(br_d.get("grid_trunk_mode") or "parallel_river").strip().lower()
        if br_mode not in {"parallel_river", "matrix_hv"}:
            raise ValueError(f"bus_rivers[{idx_br}] ({br_name}): grid_trunk_mode must be 'parallel_river' or 'matrix_hv'")
        br_lock = bool(br_d.get("lock_tracks", True))
        br_vod = _number(br_d["via_od_mil"], f"{br_name}.via_od_mil") if br_d.get("via_od_mil") is not None else None
        br_vdr = _number(br_d["via_drill_mil"], f"{br_name}.via_drill_mil") if br_d.get("via_drill_mil") is not None else None
        br_lmt: float | None = None
        if br_d.get("length_match_tol_mil") is not None:
            br_lmt = _number(br_d["length_match_tol_mil"], f"{br_name}.length_match_tol_mil")
        elif br_d.get("length_match_tol_mm") is not None:
            br_lmt = round(_number(br_d["length_match_tol_mm"], f"{br_name}.length_match_tol_mm") / 0.0254, 2)
        raw_wp = br_d.get("waypoints_mil")
        wp_scale = 1.0
        if raw_wp is None and br_d.get("waypoints_mm") is not None:
            raw_wp = br_d["waypoints_mm"]
            wp_scale = 1.0 / 0.0254
        br_wps: list[tuple[float, float]] = []
        if raw_wp is not None:
            for idx_w, wpt in enumerate(_items(raw_wp, f"{br_name}.waypoints")):
                if not isinstance(wpt, (list, tuple)) or len(wpt) != 2:
                    raise ValueError(f"{br_name}.waypoints[{idx_w}] must be [x, y]")
                br_wps.append((round(float(wpt[0]) * wp_scale, 2), round(float(wpt[1]) * wp_scale, 2)))
        bus_rivers_plan.append(
            BusRiverPlan(
                br_name, br_nets, br_lid, br_w, br_pitch, tuple(br_wps),
                br_clr, br_mode, br_lock, br_vod, br_vdr, br_lmt,
            )
        )

    for keys, name in [
        ([a.ref for a in anchors], "anchors"),
        ([n.name for n in nets], "nets"),
        ([(r.moving, r.reference) for r in proximity], "proximity"),
    ]:
        if len(set(keys)) != len(keys):
            raise ValueError(f"{name} contains duplicate entries")
    if len({name for name, _ in arrays}) != len(arrays):
        raise ValueError("channel_arrays contains duplicate names")
    silk_policy = str(data.get("silk_policy") or "all").strip().lower()
    if silk_policy not in {"all", "dense-clean", "ic-only"}:
        raise ValueError("silk_policy must be 'all', 'dense-clean', or 'ic-only'")
    return BoardPlan(
        stackup,
        fabrication,
        tuple(anchors),
        tuple(proximity),
        tuple(nets),
        tuple(arrays),
        corner_radius_mil,
        tuple(board_outline_mil),
        silk_policy,
        tuple(pours_plan),
        outer_layer_gnd_pour,
        pour_l3_gnd,
        tuple(keepouts_plan),
        stitching_plan,
        auto_split_power=auto_split_power,
        include_agnd_island=include_agnd_island,
        routing_layers=routing_layers,
        plane_layers=plane_layers,
        allow_existing_copper=allow_existing_copper,
        diff_pairs=tuple(diff_pairs_plan),
        length_groups=tuple(length_groups_plan),
        auto_3w_hs_clearance=auto_3w_hs_clearance,
        companion_return_vias=companion_return_vias,
        bus_rivers=tuple(bus_rivers_plan),
        layer_directions=layer_directions,
        via_cost_bias=via_cost_bias,
        skip_poured_power_nets=skip_poured_power_nets,
        gloss_tracks=gloss_tracks,
        outer_layer_gnd_pour_explicit=outer_layer_gnd_pour_explicit,
        allow_custom_crystal_geometry=allow_custom_crystal_geometry,
        bga_vippo=bga_vippo,
        master_tier=master_tier,
        outline_preset=outline_preset,
        outline_vertices_mil=outline_vertices_mil,
        cutouts=tuple(cutouts_plan),
        density_mode=density_mode,
        edge_overhang_allow=edge_overhang_allow,
        eligible_routing_layers=eligible_routing_layers,
        resolved_stackup=effective_stackup,
        has_explicit_layer_roles=has_explicit_role_config,
    )


def split_pad(ref: str) -> tuple[str, str]:
    designator, sep, pin = ref.rpartition(".")
    if not sep or not designator or not pin:
        raise ValueError(f"Invalid pad reference {ref!r}; use reference.pad (e.g. C1.2)")
    return designator, pin


def find_pad(pcb: ParsedPcb, ref: str) -> PcbPad:
    designator, pin = split_pad(ref)
    component = pcb.components.get(designator)
    pads = [p for p in component.pads if p.num == pin] if component else []
    if len(pads) != 1:
        raise ValueError(f"Expected exactly one pad for {ref!r}; found {len(pads)}")
    return pads[0]


def verify_board_plan(pcb: ParsedPcb, plan: BoardPlan) -> dict[str, Any]:
    """Report design intent and manufacturing dimensions from the persisted PCB."""
    checks: list[dict[str, Any]] = []
    fabrication = plan.fabrication

    def limit(
        rule: str, item: str, actual: float, minimum: float, source: Source, x: float, y: float
    ) -> None:
        if actual + 0.001 < minimum:
            checks.append(
                {
                    "rule": rule,
                    "item": item,
                    "actual_mil": round(actual, 3),
                    "min_mil": minimum,
                    "at_mil": [x, y],
                    "passed": False,
                    "source": asdict(source),
                }
            )

    by_net = {rule.name: rule for rule in plan.nets}
    diff_pair_nets: set[str] = {dp.pos for dp in plan.diff_pairs} | {dp.neg for dp in plan.diff_pairs}
    # Detect fine-pitch BGA / QFN / dense-connector envelopes (`<= 26.5 mil` pitch, `>= 6` pads) where local
    # IPC-2152 safe neck-down is physically required (`8–10 mil` for wide power inside 0.65mm BGA/0.5mm QFN;
    # `4 mil` for diff pairs inside BGA/0.5mm ESD/FPC) before expanding back to full target trunk width outside!
    fine_pkg_boxes: list[tuple[float, float, float, float, set[str]]] = []
    compact_smd_boxes: list[tuple[float, float, float, float, set[str]]] = []
    for _des_fp, comp_fp in pcb.components.items():
        cnets_fp = {p.net for p in comp_fp.pads if p.net}
        if not cnets_fp:
            continue
        if len(comp_fp.pads) == 2 and all(
            p.layer_id in {1, 2} and max(p.width, p.height) <= 26.0 for p in comp_fp.pads
        ):
            cbx0, cby0, cbx1, cby1 = comp_fp.bbox
            compact_smd_boxes.append((cbx0 - 28.0, cby0 - 28.0, cbx1 + 28.0, cby1 + 28.0, cnets_fp))
            continue
        if len(comp_fp.pads) < 4:
            continue
        min_p = 999.0
        for i_p, pa_p in enumerate(comp_fp.pads):
            for pb_p in comp_fp.pads[i_p + 1 :]:
                if pa_p.layer_id != pb_p.layer_id and 12 not in {pa_p.layer_id, pb_p.layer_id}:
                    continue
                d_p = math.hypot(pa_p.x - pb_p.x, pa_p.y - pb_p.y)
                if 2.0 < d_p < min_p:
                    min_p = d_p
        if len(comp_fp.pads) >= 6 and min_p <= 26.5:
            cbx0, cby0, cbx1, cby1 = comp_fp.bbox
            pad_m = 36.0 if len(comp_fp.pads) >= 48 else 24.0
            fine_pkg_boxes.append((cbx0 - pad_m, cby0 - pad_m, cbx1 + pad_m, cby1 + pad_m, cnets_fp))
        elif min_p <= 40.0:
            cbx0, cby0, cbx1, cby1 = comp_fp.bbox
            compact_smd_boxes.append((cbx0 - 20.0, cby0 - 20.0, cbx1 + 20.0, cby1 + 20.0, cnets_fp))

    def _in_fine_pkg(x: float, y: float, net_n: str) -> bool:
        return any(bx0 <= x <= bx1 and by0 <= y <= by1 and net_n in cn for bx0, by0, bx1, by1, cn in fine_pkg_boxes)

    def _in_compact_smd(x: float, y: float, net_n: str) -> bool:
        return any(bx0 <= x <= bx1 and by0 <= y <= by1 and net_n in cn for bx0, by0, bx1, by1, cn in compact_smd_boxes)

    def _effective_track_min(net_name: str, x1: float, y1: float, x2: float, y2: float, rule_obj: NetRule | None) -> tuple[float, Source]:
        minimum = fabrication.min_track_mil
        source = fabrication.source
        if rule_obj is None or rule_obj.min_width_mil <= minimum:
            return minimum, source
        t_len = math.hypot(x2 - x1, y2 - y1)
        mx, my = 0.5 * (x1 + x2), 0.5 * (y1 + y2)
        in_neck_zone = (
            t_len <= 220.0
            and (_in_fine_pkg(mx, my, net_name) or (t_len <= 110.0 and (_in_fine_pkg(x1, y1, net_name) or _in_fine_pkg(x2, y2, net_name))))
        )
        if in_neck_zone:
            if net_name in diff_pair_nets:
                neck_floor = max(fabrication.min_track_mil, min(rule_obj.min_width_mil, 3.5 if fabrication.min_track_mil <= 4.0 else 4.0))
                return neck_floor, rule_obj.source
            if rule_obj.min_width_mil >= 10.0 and not re.search(r"(?:220V|AC_|MAINS|HV_|LINE|NEUTRAL)", net_name, re.IGNORECASE):
                # Inside <= 26.5 mil fine-pitch BGA/QFN (e.g. 0.65mm BGA 25.59 mil pitch with 14-mil vias:
                # max physical channel is 25.59 - 14 - 2*3.5 = 4.59 mil), allow bounded local escape neck-down
                # down to `fab.min_track_mil`, while still strictly enforcing full `min_width_mil` outside!
                neck_floor = max(fabrication.min_track_mil, min(rule_obj.min_width_mil, 3.5 if fabrication.min_track_mil <= 4.0 else 4.0))
                return neck_floor, rule_obj.source
        if (
            t_len <= 85.0
            and rule_obj.min_width_mil >= 15.5
            and not re.search(r"(?:220V|AC_|MAINS|HV_|LINE|NEUTRAL)", net_name, re.IGNORECASE)
            and (_in_compact_smd(mx, my, net_name) or _in_compact_smd(x1, y1, net_name) or _in_compact_smd(x2, y2, net_name))
        ):
            neck_floor = max(fabrication.min_track_mil, min(rule_obj.min_width_mil, 8.0))
            return neck_floor, rule_obj.source
        return rule_obj.min_width_mil, rule_obj.source

    layers_by_net: dict[str, set[int]] = {}
    tracks_by_net: dict[str, list[float]] = {}
    net_width_ok_all: dict[str, bool] = {}
    for track in pcb.tracks:
        tracks_by_net.setdefault(track.net, []).append(track.width)
        layers_by_net.setdefault(track.net, set()).add(track.layer_id)
        rule = by_net.get(track.net)
        eff_min, source = _effective_track_min(track.net, track.x1, track.y1, track.x2, track.y2, rule)
        if track.width + 0.001 < eff_min:
            net_width_ok_all[track.net] = False
        else:
            net_width_ok_all.setdefault(track.net, True)
        limit("track_width", track.net, track.width, eff_min, source, track.x1, track.y1)
    for rule in plan.nets:
        widths = tracks_by_net.get(rule.name, [])
        minimum = max(rule.min_width_mil, fabrication.min_track_mil)
        actual_layers = layers_by_net.get(rule.name, set())
        checks.append(
            {
                "rule": "net_width",
                "item": rule.name,
                "actual_mil": min(widths, default=None),
                "min_mil": minimum,
                "passed": bool(widths) and bool(net_width_ok_all.get(rule.name, False)),
                "source": asdict(
                    rule.source if rule.min_width_mil >= minimum else fabrication.source
                ),
            }
        )
        checks.append(
            {
                "rule": "net_layers",
                "item": rule.name,
                "actual_layers": sorted(actual_layers),
                "allowed_layers": sorted(rule.layers),
                "passed": bool(actual_layers) and actual_layers <= set(rule.layers),
                "source": asdict(rule.source),
            }
        )
    holes: list[tuple[str, float, float, float, float, bool]] = [
        (via.net, via.hole_d, (via.via_d - via.hole_d) / 2.0, via.x, via.y, True)
        for via in pcb.vias
    ]
    for c in pcb.components.values():
        for p in c.pads:
            if not (p.net and p.hole_d > 0):
                continue
            pad_w = p.pad_local_w if p.pad_local_w > 0 else p.width
            pad_h = p.pad_local_h if p.pad_local_h > 0 else p.height
            if p.hole_type == "SLOT" and p.hole_w > 0 and p.hole_h > 0:
                rad = math.radians(p.hole_rel_angle % 180.0)
                ca, sa = abs(math.cos(rad)), abs(math.sin(rad))
                eff_hw = p.hole_w * ca + p.hole_h * sa
                eff_hh = p.hole_w * sa + p.hole_h * ca
                ring_x = (pad_w - eff_hw) / 2.0 - abs(p.pad_offset_x)
                ring_y = (pad_h - eff_hh) / 2.0 - abs(p.pad_offset_y)
                annular = min(ring_x, ring_y)
            else:
                ecc = math.hypot(p.pad_offset_x, p.pad_offset_y)
                annular = (min(pad_w, pad_h) - p.hole_d) / 2.0 - ecc
            holes.append((f"{c.designator}.{p.num}", p.hole_d, annular, p.x, p.y, bool(p.plated)))
    for item, drill, annular, x, y, is_plated in holes:
        limit("drill", item, drill, fabrication.min_drill_mil, fabrication.source, x, y)
        if is_plated:
            limit(
                "annular_ring",
                item,
                annular,
                fabrication.min_annular_ring_mil,
                fabrication.source,
                x,
                y,
            )
    for (a, da, _aa, ax, ay, _pa), (b, db, _ab, bx, by, _pb) in combinations(holes, 2):
        gap = math.dist((ax, ay), (bx, by)) - (da + db) / 2
        limit(
            "hole_gap",
            f"{a} / {b}",
            gap,
            fabrication.min_hole_gap_mil,
            fabrication.source,
            (ax + bx) / 2,
            (ay + by) / 2,
        )
    xtal_enforced_members: set[str] = set()
    if not plan.allow_custom_crystal_geometry:
        from .pcb_metrics import discover_crystal_clusters

        for _cl in discover_crystal_clusters(pcb):
            if _cl.get("kind") == "passive_pi_sandwich" and _cl.get("parent_ic") in pcb.components:
                xtal_enforced_members.update(m for m in _cl.get("members", ()) if m in pcb.components)

    for anchor in plan.anchors:
        c = pcb.components[anchor.ref]
        exact_ok = (
            math.dist((c.x, c.y), (anchor.x, anchor.y)) <= 0.001
            and abs(c.angle % 360 - anchor.angle) <= 0.001
        )
        an2867_ok = (
            anchor.ref in xtal_enforced_members
            and not plan.allow_custom_crystal_geometry
            and math.dist((c.x, c.y), (anchor.x, anchor.y)) <= 450.0
        )
        checks.append(
            {
                "rule": "anchor",
                "item": anchor.ref,
                "actual": [c.x, c.y, c.angle % 360],
                "expected": [anchor.x, anchor.y, anchor.angle],
                "an2867_enforced": bool(an2867_ok and not exact_ok),
                "passed": exact_ok or an2867_ok,
            }
        )
    is_six_plus_plan = plan.stackup_layer_count >= 6
    for rule in plan.proximity:
        a, b = find_pad(pcb, rule.moving), find_pad(pcb, rule.reference)
        distance = math.dist((a.x, a.y), (b.x, b.y))
        same_layer = a.layer_id == b.layer_id or 12 in {a.layer_id, b.layer_id}
        moving_ref = split_pad(rule.moving)[0]
        moving_comp = pcb.components.get(moving_ref)
        # On 6+ layer dual-side boards, tightly placed backside decoupling/bypass capacitors directly beneath
        # their parent IC power pins connect through a short micro-via into inner planes (valid low-ESL decoupling).
        cross_layer_decap_ok = bool(
            not same_layer
            and is_six_plus_plan
            and moving_comp is not None
            and moving_ref.upper().startswith("C")
            and len(moving_comp.pads) == 2
            and a.layer_id in {1, 2}
            and b.layer_id in {1, 2}
            and a.layer_id != b.layer_id
            and distance <= rule.max_distance_mil + 0.001
        )
        checks.append(
            {
                "rule": "pad_proximity",
                "item": [rule.moving, rule.reference],
                "actual_mil": round(distance, 3),
                "max_mil": rule.max_distance_mil,
                "same_layer": same_layer,
                "cross_layer_decap_via_allowed": cross_layer_decap_ok,
                "at_mil": [a.x, a.y],
                "passed": (same_layer or cross_layer_decap_ok) and distance <= rule.max_distance_mil + 0.001,
                "source": asdict(rule.source),
            }
        )
    return {
        "passed": all(check["passed"] for check in checks),
        "checks": checks,
        "track_count": len(pcb.tracks),
        "drilled_copper_count": len(holes),
        "fabrication": asdict(fabrication),
    }
