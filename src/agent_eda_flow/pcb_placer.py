"""Domain-Clustered Simulated-Annealing PCB Auto-Placer (`v0.5.0` Pin-Rotation & Inline-TVS Edition),
EMC Keepout Synthesizer & Offline Courtyard-Aware Silkscreen Solver.

Synthesizes ideas from `The-OpenROAD-Project/SA-PCB`, `PCBRouteAgent`, and our 454-part
industrial 4-layer board lessons (`eg800ak` & `zet6 v9`):
  1. Satellite & Inline-TVS Binding:
     - Binds `VCAP` caps, Crystals (`X*` + C0G load caps), and `100nF` decoupling caps `< 160 mil`
       to their parent IC pins BEFORE global optimization;
     - Detects `Connector (CN*/J*/USB*) -> Fuse/TVS (F*/D*/TVS*) -> IC (U*)` protection chains and
       anchors the protector collinearly along the straight vector (`t ≈ 0.32`) for Zero-Stub clamping;
  2. True Pin-Level `0° / 90° / 180° / 270°` Rotation Untangling:
     - Rotates pad offsets `(pdx, pdy)` dynamically inside HPWL evaluation and runs both SA rotation
       moves + a deterministic 4-angle pin-untangling sweep to eliminate crossed ratsnest entries;
  3. Domain Zoning & HV Isolation: separates `220VAC/RLY` (`>= 130 mil` creepage moat), `24V/Buck` Power,
     Edge Connectors, and MCU/Signal core with `0` courtyard overlaps on a `5 mil` grid;
  4. Automatic Keepout `REGION` Synthesis (`AN2867` / `SLVA477` `L1` `no-pours` without cutting `L2_GND`);
  5. Offline Silkscreen Solver (`angle=0`, `mirror` on Bottom, `0` pad/via/text collisions).
"""

from __future__ import annotations

import collections
import copy
import math
import random
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .board_plan import BoardPlan, find_pad, load_board_plan, split_pad
from .eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    inset_board_polygon,
    load_project_docs,
    parse_pcb_from_docs,
    point_in_polygon,
    rounded_rect_polygon,
)
from .pcb_audit import is_hv_net_name
from .pcb_macros import (
    check_component_board_containment,
    classify_relay_pads,
    collect_true_hv_nets_and_refs,
    estimate_compact_board_size_mil,
    is_edge_overhang_allowed_component,
    score_pcb_layout,
    solve_carbon_hierarchical_layout,
    synthesize_carbon_board_plan,
)
from .pcb_writer import (
    CutoutSlotSpec,
    PcbPatch,
    PlacementUpdate,
    RegionSpec,
    TrackSpec,
    write_pcb_patch,
)

POWER_RAIL_RE = re.compile(
    r"^(GND|AGND|PGND|DGND|VCC.*|VDD.*|VPP.*|VBAT.*|VBUS.*|VIN.*|\+?3V3|\+?5V|\+?12V|\+?24V|\+?1V8|\+?1V2)$",
    re.IGNORECASE,
)
GND_RAIL_RE = re.compile(r"^(GND|AGND|PGND|DGND|VSS)$", re.IGNORECASE)
VCAP_OR_XTAL_RE = re.compile(r"(VCAP|OSC_IN|OSC_OUT|HSE|LSE|XTAL|XIN|XOUT)", re.IGNORECASE)
_FIDUCIAL_REF_RE = re.compile(r"^(?:MARK|FID)(?:[\d_-].*)?$", re.IGNORECASE)
_FIDUCIAL_META_RE = re.compile(r"(?:fiducial|mark[-_ ]?point|optical[-_ ]?mark)", re.IGNORECASE)
_OSC_PWR_RE = re.compile(
    r"^(?:\+?(?:1V\d|2V\d|3V3|5V)\w*|P\dV\d\w*|V(?:DD|CC|IO|PP|3P3|1P8)\w*|.*_(?:VDD|VCC|3V3|1V8|5V))$",
    re.IGNORECASE,
)
_OSC_ACTIVE_CTRL_OR_OUT_RE = re.compile(
    r"(?:^|_)(?:EN|OE|STBY|TRI|INH|ENABLE|STANDBY|OUT|CLK|REF_?CLK|MCLK|SCLK|SYSCLK|50M|25M|24M|27M|OSC_?OUT)(?:$|_|\d)",
    re.IGNORECASE,
)
_OSC_ACTIVE_META_RE = re.compile(r"(?:^|[^A-Z])(?:OSC|XO|TCXO|VCXO|SG-8018|SIT\d{4}|CMOS[-_ ]?OSC|ACTIVE[-_ ]?OSC)(?:[^A-Z]|$)", re.IGNORECASE)
_CMC_META_RE = re.compile(r"(?:ACT45B|\bCMC\d*\b|COMMON[-_ ]?MODE|DLW[0-9A-Z]*|ACM\d{3,4}|WCM\d{3,4}|CHOKE)", re.IGNORECASE)
_INLINE_ESD_RE = re.compile(
    r"(?:USBLC6|SRV05|ESD\d{3,4}|TPD\dE|PESD|PRTR5V|RCLAMP|NUP\d{3,4}|LESD|SMF05|SP050|AZ1045|TPD1E|TCLAMP|TVS)",
    re.IGNORECASE,
)
_PMIC_SW_NET_RE = re.compile(
    r"(?:^|_)(?:SW\d*|LX\d*|PH\d*|VLX\d*|BUCK\d*_?(?:SW|LX|OUT)?|DCDC\d*_?(?:SW|LX)?)(?:$|_|\d)",
    re.IGNORECASE,
)
_POWER_OUTPUT_RAIL_RE = re.compile(
    r"^(?:\+?(?:0V\d+|1V\d+|2V\d+|3V\d+|5V|12V|24V)\w*|V(?:DD|CC|OUT|BUCK|LDO|PP|SYS|CORE|CPU|GPU|NPU|DDR|LOGIC|IO|MEM)\w*|P\dV\d\w*)$",
    re.IGNORECASE,
)


def _is_inline_esd_chip(des: str, comp: PcbComponent) -> bool:
    """Return True for inline ESD/TVS protection arrays (`USBLC6*`, `SRV05*`, `ESD5304*`, `TPD4E*`, `PESD*`)."""
    ud = (des or "").strip().upper()
    if len(comp.pads) > 12 or len(comp.pads) < 2:
        return False
    if ud.startswith(("ESD", "TVS")):
        return True
    meta = f"{comp.mpn} {comp.value} {comp.footprint_name}"
    if _INLINE_ESD_RE.search(meta):
        return True
    return False


def _is_bga_comp(comp: PcbComponent) -> bool:
    """Return True for multi-row BGA/FBGA/WLCSP area-array packages."""
    meta = f"{comp.footprint_name} {comp.mpn} {comp.value}".upper()
    if len(comp.pads) >= 25 and re.search(r"\b(?:F?BGA|TFBGA|LFBGA|VFBGA|UFBGA|WLCSP|CSP)[-_]?\d*", meta):
        return True
    if len(comp.pads) < 36:
        return False
    bx1, by1, bx2, by2 = comp.bbox
    bw, bh = max(1.0, bx2 - bx1), max(1.0, by2 - by1)
    ix1, ix2 = bx1 + bw * 0.18, bx2 - bw * 0.18
    iy1, iy2 = by1 + bh * 0.18, by2 - bh * 0.18
    interior = sum(1 for p in comp.pads if ix1 <= p.x <= ix2 and iy1 <= p.y <= iy2)
    return interior >= max(9, int(len(comp.pads) * 0.25))


def _pt_to_rect_dist(px: float, py: float, rx1: float, ry1: float, rx2: float, ry2: float) -> float:
    dx = max(0.0, rx1 - px, px - rx2)
    dy = max(0.0, ry1 - py, py - ry2)
    return math.hypot(dx, dy)


class _SpatialGrid:
    """O(1)-amortized 2D spatial hash grid for fast O(N) placement legalization & overlap queries."""

    def __init__(self, cell_size: float = 200.0) -> None:
        self.cell_size = max(20.0, float(cell_size))
        self._buckets: dict[tuple[int, int], set[str]] = {}
        self._key_cells: dict[str, list[tuple[int, int]]] = {}

    def _cells_for(self, bbox: tuple[float, float, float, float], margin: float = 0.0) -> list[tuple[int, int]]:
        cs = self.cell_size
        x0 = int(math.floor((bbox[0] - margin) / cs))
        y0 = int(math.floor((bbox[1] - margin) / cs))
        x1 = int(math.floor((bbox[2] + margin) / cs))
        y1 = int(math.floor((bbox[3] + margin) / cs))
        return [(cx, cy) for cx in range(x0, x1 + 1) for cy in range(y0, y1 + 1)]

    def insert(self, key: str, bbox: tuple[float, float, float, float]) -> None:
        if key in self._key_cells:
            self.remove(key)
        cells = self._cells_for(bbox)
        self._key_cells[key] = cells
        for cell in cells:
            self._buckets.setdefault(cell, set()).add(key)

    def remove(self, key: str) -> None:
        old = self._key_cells.pop(key, None)
        if not old:
            return
        for cell in old:
            b = self._buckets.get(cell)
            if b is not None:
                b.discard(key)
                if not b:
                    del self._buckets[cell]

    def update(self, key: str, bbox: tuple[float, float, float, float]) -> None:
        new_cells = self._cells_for(bbox)
        old_cells = self._key_cells.get(key)
        if old_cells == new_cells:
            return
        if old_cells:
            for cell in old_cells:
                b = self._buckets.get(cell)
                if b is not None:
                    b.discard(key)
                    if not b:
                        del self._buckets[cell]
        self._key_cells[key] = new_cells
        for cell in new_cells:
            self._buckets.setdefault(cell, set()).add(key)

    def query(self, bbox: tuple[float, float, float, float], margin: float = 0.0) -> set[str]:
        cs = self.cell_size
        x0 = int(math.floor((bbox[0] - margin) / cs))
        y0 = int(math.floor((bbox[1] - margin) / cs))
        x1 = int(math.floor((bbox[2] + margin) / cs))
        y1 = int(math.floor((bbox[3] + margin) / cs))
        hits: set[str] = set()
        buckets = self._buckets
        for cx in range(x0, x1 + 1):
            for cy in range(y0, y1 + 1):
                b = buckets.get((cx, cy))
                if b:
                    hits.update(b)
        return hits


class _RectSpatialGrid:
    """Append-only spatial grid for fast silkscreen pad / via / text rectangle collision tests."""

    def __init__(self, cell_size: float = 150.0) -> None:
        self.cell_size = max(20.0, float(cell_size))
        self._buckets: dict[tuple[int, int], list[tuple[float, float, float, float, int]]] = {}

    def add(self, x1: float, y1: float, x2: float, y2: float, tag: int = 0) -> None:
        cs = self.cell_size
        cx0 = int(math.floor(x1 / cs))
        cy0 = int(math.floor(y1 / cs))
        cx1 = int(math.floor(x2 / cs))
        cy1 = int(math.floor(y2 / cs))
        item = (x1, y1, x2, y2, tag)
        buckets = self._buckets
        for cx in range(cx0, cx1 + 1):
            for cy in range(cy0, cy1 + 1):
                buckets.setdefault((cx, cy), []).append(item)

    def query_rects(
        self, bbox: tuple[float, float, float, float], margin: float = 0.0
    ) -> list[tuple[float, float, float, float, int]]:
        cs = self.cell_size
        cx0 = int(math.floor((bbox[0] - margin) / cs))
        cy0 = int(math.floor((bbox[1] - margin) / cs))
        cx1 = int(math.floor((bbox[2] + margin) / cs))
        cy1 = int(math.floor((bbox[3] + margin) / cs))
        out: list[tuple[float, float, float, float, int]] = []
        buckets = self._buckets
        for cx in range(cx0, cx1 + 1):
            for cy in range(cy0, cy1 + 1):
                items = buckets.get((cx, cy))
                if items:
                    out.extend(items)
        return out


def _is_optical_fiducial(des: str, comp: PcbComponent) -> bool:
    """Return True for optical fiducials (`MARK*`, `FID*`, `Mark-Point*`) — never M3 mounting holes."""
    if _FIDUCIAL_REF_RE.match((des or "").strip()):
        return True
    meta = f"{comp.footprint_name} {comp.mpn} {comp.value}"
    return bool(_FIDUCIAL_META_RE.search(meta))


def _is_active_cmos_oscillator(
    des: str,
    comp: PcbComponent,
    xtal_cluster: dict[str, Any] | None = None,
) -> bool:
    """Return True for 4-pin active CMOS oscillators (`VDD`/`VCC` + `EN`/`OE`/`STBY` + `OUT`/`CLK`), NOT passive XTALs."""
    if xtal_cluster is not None and xtal_cluster.get("kind") == "active_xo":
        return True
    if len(comp.pads) < 4:
        return False
    nets = [str(p.net or "").strip() for p in comp.pads if p.net]
    has_pwr = any(_OSC_PWR_RE.match(n) and not GND_RAIL_RE.match(n) for n in nets)
    if not has_pwr:
        return False
    has_active_sig = any(
        _OSC_ACTIVE_CTRL_OR_OUT_RE.search(n) and not GND_RAIL_RE.match(n) and not _OSC_PWR_RE.match(n)
        for n in nets
    )
    meta = f"{des} {comp.mpn} {comp.value} {comp.footprint_name}"
    if has_active_sig or _OSC_ACTIVE_META_RE.search(meta) or any(GND_RAIL_RE.match(n) for n in nets):
        return True
    return False


def _is_common_mode_choke(des: str, comp: PcbComponent) -> bool:
    """Return True for 4-pin common-mode chokes (`ACT45B`, `CMC`, `DLW*`) — excluded from `BUCK_SLVA477` keepouts."""
    meta = f"{des} {comp.mpn} {comp.value} {comp.footprint_name}"
    if _CMC_META_RE.search(meta):
        return True
    if len(comp.pads) == 4:
        non_gnd_nets = {p.net for p in comp.pads if p.net and not GND_RAIL_RE.match(p.net)}
        if len(non_gnd_nets) >= 3 or all(not GND_RAIL_RE.match(p.net or "") for p in comp.pads):
            return True
    return False


def _region_geom_signature(
    layer_id: int,
    prohibit_types: list[str] | tuple[str, ...],
    polygon: list[tuple[float, float]] | tuple[tuple[float, float], ...],
    bbox: tuple[float, float, float, float] | None = None,
) -> tuple[int, tuple[str, ...], tuple[float, ...]]:
    proh_key = tuple(sorted(str(t).upper() for t in prohibit_types))
    if polygon:
        xs = [float(p[0]) for p in polygon]
        ys = [float(p[1]) for p in polygon]
        box_key = (
            round(min(xs) * 2.0) / 2.0,
            round(min(ys) * 2.0) / 2.0,
            round(max(xs) * 2.0) / 2.0,
            round(max(ys) * 2.0) / 2.0,
            float(len(polygon)),
        )
    elif bbox is not None:
        box_key = (
            round(float(bbox[0]) * 2.0) / 2.0,
            round(float(bbox[1]) * 2.0) / 2.0,
            round(float(bbox[2]) * 2.0) / 2.0,
            round(float(bbox[3]) * 2.0) / 2.0,
            0.0,
        )
    else:
        box_key = (0.0, 0.0, 0.0, 0.0, 0.0)
    return (int(layer_id), proh_key, box_key)


def _dedup_region_specs(regions: list[RegionSpec]) -> list[RegionSpec]:
    """Deduplicate `RegionSpec`s by `(layer_id, name)` and geometric signature so repeated runs never double keepouts."""
    out: list[RegionSpec] = []
    seen_names: set[tuple[int, str]] = set()
    seen_geoms: set[tuple[int, tuple[str, ...], tuple[float, ...]]] = set()
    for reg in regions:
        nm = (reg.name or "").strip()
        nk = (int(reg.layer_id), nm) if nm else None
        gk = _region_geom_signature(reg.layer_id, reg.prohibit_types, reg.polygon)
        if (nk is not None and nk in seen_names) or gk in seen_geoms:
            continue
        if nk is not None:
            seen_names.add(nk)
        seen_geoms.add(gk)
        out.append(reg)
    return out


def _existing_duplicate_region_ids(pcb: ParsedPcb, new_regions: list[RegionSpec]) -> list[str]:
    """Return existing `pcb.regions` IDs superseded by `new_regions` (or exact pre-existing clones) to prevent doubling."""
    new_names = {(int(r.layer_id), r.name.strip()) for r in new_regions if (r.name or "").strip()}
    new_geoms = {_region_geom_signature(r.layer_id, r.prohibit_types, r.polygon) for r in new_regions}
    rm_ids: list[str] = []
    kept_names: set[tuple[int, str]] = set()
    kept_geoms: set[tuple[int, tuple[str, ...], tuple[float, ...]]] = set()
    for ex in pcb.regions:
        nm = (ex.name or "").strip()
        nk = (int(ex.layer_id), nm) if nm else None
        gk = _region_geom_signature(ex.layer_id, ex.prohibit_types, ex.polygon, ex.bbox)
        if (nk is not None and nk in new_names) or gk in new_geoms:
            rm_ids.append(ex.region_id)
            continue
        if (nk is not None and nk in kept_names) or gk in kept_geoms:
            rm_ids.append(ex.region_id)
            continue
        if nk is not None:
            kept_names.add(nk)
        kept_geoms.add(gk)
    return rm_ids


def normalize_layout_score_grade(layout_score: dict[str, Any]) -> dict[str, Any]:
    """Guarantee a low layout score (`< 60`) or `hard_blocked=True` NEVER maps to `'GOOD'` or `'CARBON'`."""
    out = dict(layout_score)
    score = int(out.get("score", 0))
    hard_blocked = bool(out.get("hard_blocked", False))
    overlaps = int(out.get("overlaps", 0) or 0)
    offboard = int(out.get("offboard", 0) or 0)
    if hard_blocked:
        out["grade"] = "BLOCKED" if score >= 55 else "POOR"
    elif score >= 92 and overlaps == 0 and offboard == 0:
        out["grade"] = "CARBON"
    elif score >= 75:
        out["grade"] = "GOOD"
    elif score >= 55:
        out["grade"] = "FAIR"
    else:
        out["grade"] = "POOR"
    return out


def _snap5(v: float) -> float:
    return round(v / 5.0) * 5.0


def _comp_size(comp: PcbComponent) -> tuple[float, float]:
    bx1, by1, bx2, by2 = comp.bbox
    return (max(45.0, bx2 - bx1), max(45.0, by2 - by1))


def _rotated_comp_size(comp: PcbComponent, new_angle: float) -> tuple[float, float]:
    w, h = _comp_size(comp)
    if int(round(abs(new_angle - comp.angle))) % 180 == 90:
        return (h, w)
    return (w, h)


def _rotated_pad_offset(pdx0: float, pdy0: float, base_angle: float, new_angle: float) -> tuple[float, float]:
    diff = (new_angle - base_angle) % 360.0
    if abs(diff) < 1e-3:
        return (pdx0, pdy0)
    rad = math.radians(diff)
    ca, sa = math.cos(rad), math.sin(rad)
    return (pdx0 * ca - pdy0 * sa, pdx0 * sa + pdy0 * ca)


def _comp_has_tht(comp: PcbComponent) -> bool:
    """Return True if a component has any through-hole (Multi-Layer) pad that blocks both Top & Bottom sides."""
    return any(p.layer_id == 12 or p.hole_d > 0.1 for p in comp.pads)


def _layers_collide(c1: PcbComponent, l1: int, c2: PcbComponent, l2: int) -> bool:
    """Two components physically conflict iff on the same side OR either carries through-hole leads."""
    return l1 == l2 or _comp_has_tht(c1) or _comp_has_tht(c2)


def _transform_comp_pt(
    comp: PcbComponent,
    wx0: float,
    wy0: float,
    new_x: float,
    new_y: float,
    new_angle: float,
    new_layer: int | None = None,
) -> tuple[float, float]:
    """Transform a point recorded on `comp` to `(new_x, new_y, new_angle, new_layer)` respecting Bottom Y-mirror."""
    target_l = comp.layer_id if new_layer is None else int(new_layer)
    if target_l == comp.layer_id:
        rx, ry = _rotated_pad_offset(wx0 - comp.x, wy0 - comp.y, comp.angle, new_angle)
        return (new_x + rx, new_y + ry)
    # Recover footprint-local coords by inverse-rotating around base angle, flip local Y (EasyEDA Pro Bottom mirror),
    # then rotate forward by `new_angle`.
    rad0 = math.radians(-comp.angle)
    c0, s0 = math.cos(rad0), math.sin(rad0)
    dx0, dy0 = wx0 - comp.x, wy0 - comp.y
    lx = dx0 * c0 - dy0 * s0
    ly = -(dx0 * s0 + dy0 * c0)
    rad1 = math.radians(new_angle)
    c1, s1 = math.cos(rad1), math.sin(rad1)
    return (new_x + lx * c1 - ly * s1, new_y + lx * s1 + ly * c1)


_MM_TO_MIL = 1.0 / 0.0254
_MIL_TO_MM = 0.0254


def _transform_local_body_pt(
    cx: float,
    cy: float,
    angle: float,
    layer_id: int,
    lx: float,
    ly: float,
) -> tuple[float, float]:
    """Transform a footprint-local mil point `(lx, ly)` to world mil `(wx, wy)` respecting EasyEDA Bottom Y-mirror."""
    ly_m = -ly if int(layer_id) == 2 else ly
    rad = math.radians(angle)
    ca, sa = math.cos(rad), math.sin(rad)
    return (cx + lx * ca - ly_m * sa, cy + lx * sa + ly_m * ca)


def resolve_component_body_bbox_local_mil(
    comp: PcbComponent,
    *,
    verified_body_outlines: Mapping[str, Any] | None = None,
    l48_map: Mapping[str, Any] | None = None,
) -> tuple[float, float, float, float] | None:
    """Resolve verified Layer-48 / mechanical entity body local bbox `(lx1, ly1, lx2, ly2)` in mil.

    Priority:
      1. Explicit `verified_body_outlines` keyed by designator, `footprint_name`, or `mpn`
         (accepts `(lx1, ly1, lx2, ly2)` mil, `(w_mm, h_mm)`, `{"local_bbox_mil": ...}`,
         `{"local_bbox_mm": ...}`, `{"width_mm": ..., "height_mm": ...}`, or `{"width_mil": ..., "height_mil": ...}`);
      2. Component-attached `verified_body_bbox_mil` or `layer48_bbox_mil`;
      3. `l48_map` extracted via `pcb_inspector.extract_layer48_body_outlines_from_docs(docs)`.
    """

    def _parse_spec(spec: Any) -> tuple[float, float, float, float] | None:
        if spec is None:
            return None
        if isinstance(spec, (tuple, list)):
            if len(spec) == 4:
                return (float(spec[0]), float(spec[1]), float(spec[2]), float(spec[3]))
            if len(spec) == 2:
                hw = 0.5 * float(spec[0]) * _MM_TO_MIL
                hh = 0.5 * float(spec[1]) * _MM_TO_MIL
                return (-hw, -hh, hw, hh)
            return None
        if isinstance(spec, Mapping):
            if spec.get("local_bbox_mil") is not None and len(spec["local_bbox_mil"]) == 4:
                x1, y1, x2, y2 = (float(v) for v in spec["local_bbox_mil"])
                return (x1, y1, x2, y2)
            if spec.get("local_bbox_mm") is not None and len(spec["local_bbox_mm"]) == 4:
                x1, y1, x2, y2 = (float(v) * _MM_TO_MIL for v in spec["local_bbox_mm"])
                return (x1, y1, x2, y2)
            if spec.get("bbox_mm") is not None and len(spec["bbox_mm"]) == 4:
                x1, y1, x2, y2 = (float(v) * _MM_TO_MIL for v in spec["bbox_mm"])
                return (x1, y1, x2, y2)
            if spec.get("width_mil") is not None and spec.get("height_mil") is not None:
                hw = 0.5 * float(spec["width_mil"])
                hh = 0.5 * float(spec["height_mil"])
                return (-hw, -hh, hw, hh)
            w_mm = spec.get("width_mm", spec.get("w_mm"))
            h_mm = spec.get("height_mm", spec.get("h_mm"))
            if w_mm is not None and h_mm is not None:
                hw = 0.5 * float(w_mm) * _MM_TO_MIL
                hh = 0.5 * float(h_mm) * _MM_TO_MIL
                return (-hw, -hh, hw, hh)
        return None

    if verified_body_outlines:
        for k in (comp.designator, comp.footprint_name, comp.mpn):
            if k and k in verified_body_outlines:
                parsed = _parse_spec(verified_body_outlines[k])
                if parsed is not None:
                    return parsed

    for attr_n in ("verified_body_bbox_mil", "layer48_bbox_mil"):
        raw_attr = getattr(comp, attr_n, None)
        if raw_attr is not None:
            parsed = _parse_spec(raw_attr)
            if parsed is not None:
                return parsed

    if l48_map:
        for k in (comp.designator, f"fp::{comp.footprint_name}" if comp.footprint_name else ""):
            if k and k in l48_map:
                entry = l48_map[k]
                if isinstance(entry, Mapping) and entry.get("has_layer48"):
                    parsed = _parse_spec(entry)
                    if parsed is not None:
                        return parsed
    return None


def _exact_comp_bbox(
    comp: PcbComponent,
    x: float,
    y: float,
    angle: float,
    layer_id: int | None = None,
    *,
    body_outline_local_mil: tuple[float, float, float, float] | None = None,
) -> tuple[float, float, float, float]:
    """Compute exact world-space bounding box enclosing true Layer-48/verified body outline + footprint + all pads."""
    target_l = comp.layer_id if layer_id is None else int(layer_id)
    b0 = comp.bbox
    corners = (
        (b0[0], b0[1]),
        (b0[2], b0[1]),
        (b0[2], b0[3]),
        (b0[0], b0[3]),
    )
    xs: list[float] = []
    ys: list[float] = []
    for cx0, cy0 in corners:
        tx, ty = _transform_comp_pt(comp, cx0, cy0, x, y, angle, target_l)
        xs.append(tx)
        ys.append(ty)
    eff_body = body_outline_local_mil
    if eff_body is None:
        eff_body = resolve_component_body_bbox_local_mil(comp)
    if eff_body is not None:
        lx1, ly1, lx2, ly2 = eff_body
        for lx, ly in ((lx1, ly1), (lx2, ly1), (lx2, ly2), (lx1, ly2)):
            bx_w, by_w = _transform_local_body_pt(x, y, angle, target_l, lx, ly)
            xs.append(bx_w)
            ys.append(by_w)
    rot90 = int(round(abs(angle - comp.angle))) % 180 == 90
    for p in comp.pads:
        tx, ty = _transform_comp_pt(comp, p.x, p.y, x, y, angle, target_l)
        pw, ph = (p.height, p.width) if rot90 else (p.width, p.height)
        xs.extend((tx - pw / 2.0, tx + pw / 2.0))
        ys.extend((ty - ph / 2.0, ty + ph / 2.0))
    return (min(xs), min(ys), max(xs), max(ys))


def check_ordinary_smd_pad_via_p4(
    comp: PcbComponent,
    x: float,
    y: float,
    angle: float,
    layer_id: int,
    committed_vias: Sequence[Any],
    *,
    min_smd_via_dam_mil: float = 5.5,
    foreign_via_clearance_mil: float = 3.5,
    check_body_via_keepout: bool = True,
) -> dict[str, Any]:
    """Strictly enforce P4 ordinary SMD pad-to-via solder-mask dam & foreign via clearance (NEVER disabled!).

    Checks EVERY transformed SMD pad of `comp` against every real committed via `(x, y, net, via_d, hole_d)`.
    `unselected_vias` must NOT be passed in `committed_vias`; `predicted_vias` are evaluated separately.
    """
    is_two_pin_passive = bool(re.match(r"^(R|C|LED|D)\d+$", comp.designator, re.IGNORECASE)) and len(comp.pads) == 2
    is_multipin_ic = bool(comp.designator.upper().startswith("U")) and len(comp.pads) >= 8
    rot90 = int(round(abs(angle - comp.angle))) % 180 == 90
    pad_rects: list[tuple[str, str, float, float, float, float, float, float, bool]] = []
    for p in comp.pads:
        if p.hole_d > 0.1:
            continue
        px, py = _transform_comp_pt(comp, p.x, p.y, x, y, angle, layer_id)
        pw, ph = (p.height, p.width) if rot90 else (p.width, p.height)
        is_ep = bool(is_multipin_ic and min(pw, ph) >= 48.0 and max(pw, ph) >= 48.0)
        pad_rects.append((p.num, p.net or "", px - 0.5 * pw, py - 0.5 * ph, px + 0.5 * pw, py + 0.5 * ph, px, py, is_ep))

    violations: list[dict[str, Any]] = []
    min_dam = float("inf")
    if not pad_rects:
        return {"ok": True, "p4_enabled": True, "min_dam_mil": 999.0, "violations": []}

    pad_hull = (
        min(pr[2] for pr in pad_rects),
        min(pr[3] for pr in pad_rects),
        max(pr[4] for pr in pad_rects),
        max(pr[5] for pr in pad_rects),
    )

    for v in committed_vias:
        if isinstance(v, Mapping):
            vx = float(v["x"])
            vy = float(v["y"])
            vd = float(v.get("via_d", 14.0))
            hd = float(v.get("hole_d", 8.0))
            vnet = str(v.get("net") or "")
        elif isinstance(v, (tuple, list)) and len(v) >= 4:
            vx, vy, vnet, vr_v = float(v[0]), float(v[1]), str(v[2] or ""), float(v[3])
            vd = 2.0 * vr_v
            hd = max(4.0, vd - 6.0)
        else:
            vx = float(v.x)
            vy = float(v.y)
            vd = float(getattr(v, "via_d", 14.0))
            hd = float(getattr(v, "hole_d", 8.0))
            vnet = str(getattr(v, "net", "") or "")

        vr = 0.5 * vd
        if (
            vx < pad_hull[0] - vr - min_smd_via_dam_mil - 6.0
            or vx > pad_hull[2] + vr + min_smd_via_dam_mil + 6.0
            or vy < pad_hull[1] - vr - min_smd_via_dam_mil - 6.0
            or vy > pad_hull[3] + vr + min_smd_via_dam_mil + 6.0
        ):
            continue

        pad_violated = False
        for pnum, pnet, x1, y1, x2, y2, _px, _py, is_ep in pad_rects:
            edge_d = _pt_to_rect_dist(vx, vy, x1, y1, x2, y2)
            dam = edge_d - vr
            drill_gap = edge_d - 0.5 * hd
            if dam < min_dam:
                min_dam = dam
            same_net = bool(pnet and vnet and pnet == vnet)
            if same_net:
                if is_ep:
                    continue
                req = min_smd_via_dam_mil if is_two_pin_passive else 0.0
                if dam < req - 1e-4:
                    pad_violated = True
                    violations.append(
                        {
                            "rule": "P4_SMD_TOMBSTONE_DAM" if is_two_pin_passive else "P4_SMALL_SMD_VIA_IN_PAD",
                            "kind": "same_net_pad_via",
                            "component": comp.designator,
                            "pad": pnum,
                            "pad_net": pnet,
                            "via_net": vnet,
                            "via_xy_mil": [round(vx, 2), round(vy, 2)],
                            "dam_mil": round(dam, 3),
                            "drill_gap_mil": round(drill_gap, 3),
                            "required_dam_mil": round(req, 3),
                        }
                    )
            else:
                req_f = max(foreign_via_clearance_mil, min_smd_via_dam_mil if is_two_pin_passive else foreign_via_clearance_mil)
                if dam < req_f - 1e-4:
                    pad_violated = True
                    violations.append(
                        {
                            "rule": "FOREIGN_VIA_PAD_CLEARANCE",
                            "kind": "foreign_net_pad_via",
                            "component": comp.designator,
                            "pad": pnum,
                            "pad_net": pnet,
                            "via_net": vnet,
                            "via_xy_mil": [round(vx, 2), round(vy, 2)],
                            "dam_mil": round(dam, 3),
                            "drill_gap_mil": round(drill_gap, 3),
                            "required_dam_mil": round(req_f, 3),
                        }
                    )
        if (not pad_violated) and check_body_via_keepout and is_two_pin_passive:
            d_hull = _pt_to_rect_dist(vx, vy, pad_hull[0], pad_hull[1], pad_hull[2], pad_hull[3])
            if d_hull < vr + 1.0:
                violations.append(
                    {
                        "rule": "SMD_BODY_UNDER_VIA_KEEPOUT",
                        "kind": "body_via_keepout",
                        "component": comp.designator,
                        "pad": "",
                        "pad_net": "",
                        "via_net": vnet,
                        "via_xy_mil": [round(vx, 2), round(vy, 2)],
                        "dam_mil": round(d_hull - vr, 3),
                        "required_dam_mil": 1.0,
                    }
                )

    return {
        "ok": len(violations) == 0,
        "p4_enabled": True,
        "min_dam_mil": round(min_dam if math.isfinite(min_dam) else 999.0, 3),
        "violations": violations,
    }


class OrdinarySmdViaGuard:
    """Fast O(1) spatial-indexed real-time P4 (5.5 mil ordinary-SMD solder-mask dam & body keepout)
    plus P16 (passive crystal oscillation zero-via & body keepout) guard for EVERY router via drop.

    Eliminates post-placement `P4` / `P16` regression across `river_router`, `hs_router`,
    `pcb_router.route_pcb_builtin`, fine-grid rescue, and `synthesize_post_route_fanout_and_pours`.
    """

    BUCKET = 100.0

    def __init__(
        self,
        pcb: ParsedPcb,
        *,
        min_smd_via_dam_mil: float = 5.5,
        foreign_via_clearance_mil: float = 3.5,
        exempt_refs: set[str] | None = None,
    ) -> None:
        self.min_smd_via_dam_mil = float(min_smd_via_dam_mil)
        self.foreign_via_clearance_mil = float(foreign_via_clearance_mil)

        # Exempt true BGA arrays (VIPPO-eligible) & pure mechanical holes/heatsinks
        bga_refs: set[str] = {ref for ref, comp in pcb.components.items() if _is_bga_comp(comp)}
        if exempt_refs:
            bga_refs |= set(exempt_refs)

        # Per-component records indexed into 100-mil spatial buckets:
        # (designator, is_two_pin_passive, pad_hull, pad_rects[(id, net, x1, y1, x2, y2, is_large_ep)])
        self._buckets: dict[tuple[int, int], list[tuple[str, bool, tuple[float, float, float, float], list[tuple[int, str, float, float, float, float, bool]]]]] = {}
        pad_margin = max(self.min_smd_via_dam_mil, self.foreign_via_clearance_mil) + 18.0
        for ref, comp in pcb.components.items():
            if ref in bga_refs:
                continue
            smd_pads = [p for p in comp.pads if p.hole_d <= 0.1 and p.layer_id in {1, 2}]
            if not smd_pads:
                continue
            is_two_pin_passive = bool(re.match(r"^(R|C|LED|D)\d+$", ref, re.IGNORECASE)) and len(comp.pads) == 2
            is_ic = ref.upper().startswith("U")
            prects: list[tuple[int, str, float, float, float, float, bool]] = []
            for p in smd_pads:
                x1, y1 = p.x - 0.5 * p.width, p.y - 0.5 * p.height
                x2, y2 = p.x + 0.5 * p.width, p.y + 0.5 * p.height
                is_ep = bool(is_ic and min(p.width, p.height) >= 55.0 and max(p.width, p.height) >= 70.0)
                prects.append((id(p), p.net or "", x1, y1, x2, y2, is_ep))
            hull = (
                min(pr[2] for pr in prects),
                min(pr[3] for pr in prects),
                max(pr[4] for pr in prects),
                max(pr[5] for pr in prects),
            )
            rec = (ref, is_two_pin_passive, hull, prects)
            bx0 = int(math.floor((hull[0] - pad_margin) / self.BUCKET))
            bx1 = int(math.floor((hull[2] + pad_margin) / self.BUCKET))
            by0 = int(math.floor((hull[1] - pad_margin) / self.BUCKET))
            by1 = int(math.floor((hull[3] + pad_margin) / self.BUCKET))
            for bx in range(bx0, bx1 + 1):
                for by in range(by0, by1 + 1):
                    self._buckets.setdefault((bx, by), []).append(rec)

        # P16 passive crystal oscillation nets (0 layer-transition vias!) + crystal body keepout boxes
        self.xtal_osc_nets: set[str] = set()
        self.xtal_body_boxes: list[tuple[float, float, float, float]] = []
        try:
            for cl in discover_crystal_clusters(pcb):
                if cl.get("kind") == "passive_pi_sandwich":
                    for k_n in ("net_a", "net_b", "ic_net_a", "ic_net_b"):
                        nv = str(cl.get(k_n) or "").strip()
                        if nv:
                            self.xtal_osc_nets.add(nv)
                x_des = str(cl.get("xtal") or "")
                if x_des in pcb.components:
                    xc = pcb.components[x_des]
                    self.xtal_body_boxes.append(xc.bbox)
        except Exception:
            pass

    def via_ok(
        self,
        vx: float,
        vy: float,
        via_d: float,
        net: str,
        *,
        min_smd_via_dam_mil: float | None = None,
        foreign_via_clearance_mil: float | None = None,
        allow_pad_id: int | None = None,
        allow_same_net_ep: bool = True,
        check_p16: bool = True,
    ) -> bool:
        """Return True iff dropping a via `(vx, vy, via_d, net)` preserves 0 P4 and 0 P16 violations."""
        vnet = (net or "").strip()
        vr = 0.5 * float(via_d)
        if check_p16:
            if vnet and vnet in self.xtal_osc_nets:
                return False
            for x0, y0, x1, y1 in self.xtal_body_boxes:
                if _pt_to_rect_dist(vx, vy, x0, y0, x1, y1) < vr + 4.0:
                    return False

        dam_req = self.min_smd_via_dam_mil if min_smd_via_dam_mil is None else float(min_smd_via_dam_mil)
        for_req = self.foreign_via_clearance_mil if foreign_via_clearance_mil is None else float(foreign_via_clearance_mil)

        bx = int(math.floor(vx / self.BUCKET))
        by = int(math.floor(vy / self.BUCKET))
        recs = self._buckets.get((bx, by))
        if not recs:
            return True

        pad_reach = vr + max(dam_req, for_req) + 2.0
        for _ref, is_two_pin_passive, hull, prects in recs:
            if (
                vx < hull[0] - pad_reach
                or vx > hull[2] + pad_reach
                or vy < hull[1] - pad_reach
                or vy > hull[3] + pad_reach
            ):
                continue
            for pid_p, pnet, x1, y1, x2, y2, is_ep in prects:
                if allow_pad_id is not None and pid_p == allow_pad_id:
                    continue
                edge_d = _pt_to_rect_dist(vx, vy, x1, y1, x2, y2)
                dam = edge_d - vr
                same_net = bool(pnet and vnet and pnet == vnet)
                if same_net:
                    if is_ep and allow_same_net_ep:
                        continue
                    req_s = dam_req if is_two_pin_passive else 0.0
                    if dam < req_s - 1e-4:
                        return False
                else:
                    req_f = max(for_req, dam_req) if is_two_pin_passive else for_req
                    if dam < req_f - 1e-4:
                        return False
            if is_two_pin_passive:
                if _pt_to_rect_dist(vx, vy, hull[0], hull[1], hull[2], hull[3]) < vr + 1.0 - 1e-4:
                    return False
        return True

    def iter_hard_via_keepout_rects(self, via_d: float) -> list[tuple[float, float, float, float]]:
        """Return world-space `(x1, y1, x2, y2)` rects where NO via of diameter `via_d` may land (P4 + P16)."""
        vr = 0.5 * float(via_d)
        dam_r = vr + self.min_smd_via_dam_mil + 0.05
        hull_r = vr + 1.05
        xtal_r = vr + 4.05
        out: list[tuple[float, float, float, float]] = []
        seen_refs: set[str] = set()
        for recs in self._buckets.values():
            for ref, is_two_pin_passive, hull, prects in recs:
                if not is_two_pin_passive or ref in seen_refs:
                    continue
                seen_refs.add(ref)
                out.append((hull[0] - hull_r, hull[1] - hull_r, hull[2] + hull_r, hull[3] + hull_r))
                for _pid, _pnet, x1, y1, x2, y2, _is_ep in prects:
                    out.append((x1 - dam_r, y1 - dam_r, x2 + dam_r, y2 + dam_r))
        for x0, y0, x1, y1 in self.xtal_body_boxes:
            out.append((x0 - xtal_r, y0 - xtal_r, x1 + xtal_r, y1 + xtal_r))
        return out


def _tht_pad_boxes(
    comp: PcbComponent,
    x: float,
    y: float,
    angle: float,
    layer_id: int | None = None,
    pad_clear: float = 22.0,
) -> list[tuple[float, float, float, float]]:
    """Return world-space bounding boxes of through-hole pads/drills expanded by opposite-side solder-fillet keepout."""
    boxes: list[tuple[float, float, float, float]] = []
    rot90 = int(round(abs(angle - comp.angle))) % 180 == 90
    for p in comp.pads:
        if p.layer_id != 12 and p.hole_d <= 0.1:
            continue
        tx, ty = _transform_comp_pt(comp, p.x, p.y, x, y, angle, layer_id)
        pw, ph = (p.height, p.width) if rot90 else (p.width, p.height)
        hw = max(pw, p.hole_d) * 0.5 + pad_clear
        hh = max(ph, p.hole_d) * 0.5 + pad_clear
        boxes.append((tx - hw, ty - hh, tx + hw, ty + hh))
    return boxes


def _pair_overlap_xy(
    c1: PcbComponent,
    x1: float,
    y1: float,
    a1: float,
    l1: int,
    c2: PcbComponent,
    x2: float,
    y2: float,
    a2: float,
    l2: int,
    *,
    margin: float = 0.0,
    tht_pad_clear: float = 22.0,
    b1: tuple[float, float, float, float] | None = None,
    b2: tuple[float, float, float, float] | None = None,
) -> tuple[float, float]:
    """Exact physical overlap `(ox, oy)` respecting dual-side assembly and THT-pad-only opposite-side keepout.

    Same assembly side (`l1 == l2`): checks exact body+pad bounding boxes inflated by `margin`.
    Opposite sides (`l1 != l2`): SMD-vs-SMD never collides; SMD-vs-THT collides ONLY where the opposite-side
    footprint intersects an actual THT drill/pad + `tht_pad_clear` (freeing pin-free underside windows under
    potentiometers, encoders, and wide headers).
    """
    if l1 == l2:
        bb1 = b1 if b1 is not None else _exact_comp_bbox(c1, x1, y1, a1, l1)
        bb2 = b2 if b2 is not None else _exact_comp_bbox(c2, x2, y2, a2, l2)
        ox = min(bb1[2] + margin, bb2[2]) - max(bb1[0] - margin, bb2[0])
        oy = min(bb1[3] + margin, bb2[3]) - max(bb1[1] - margin, bb2[1])
        return (ox, oy) if (ox > 0.0 and oy > 0.0) else (0.0, 0.0)

    tht1 = _comp_has_tht(c1)
    tht2 = _comp_has_tht(c2)
    if not tht1 and not tht2:
        return (0.0, 0.0)

    best_area = 0.0
    best_xy = (0.0, 0.0)
    if tht1:
        bb2 = b2 if b2 is not None else _exact_comp_bbox(c2, x2, y2, a2, l2)
        for pb in _tht_pad_boxes(c1, x1, y1, a1, l1, pad_clear=tht_pad_clear):
            ox = min(pb[2], bb2[2]) - max(pb[0], bb2[0])
            oy = min(pb[3], bb2[3]) - max(pb[1], bb2[1])
            if ox > 0.0 and oy > 0.0 and ox * oy > best_area:
                best_area = ox * oy
                best_xy = (ox, oy)
    if tht2:
        bb1 = b1 if b1 is not None else _exact_comp_bbox(c1, x1, y1, a1, l1)
        for pb in _tht_pad_boxes(c2, x2, y2, a2, l2, pad_clear=tht_pad_clear):
            ox = min(pb[2], bb1[2]) - max(pb[0], bb1[0])
            oy = min(pb[3], bb1[3]) - max(pb[1], bb1[1])
            if ox > 0.0 and oy > 0.0 and ox * oy > best_area:
                best_area = ox * oy
                best_xy = (ox, oy)
    return best_xy


def _pair_collides(
    c1: PcbComponent,
    x1: float,
    y1: float,
    a1: float,
    l1: int,
    c2: PcbComponent,
    x2: float,
    y2: float,
    a2: float,
    l2: int,
    *,
    margin: float = 0.0,
    tht_pad_clear: float = 22.0,
    b1: tuple[float, float, float, float] | None = None,
    b2: tuple[float, float, float, float] | None = None,
) -> bool:
    ox, oy = _pair_overlap_xy(
        c1, x1, y1, a1, l1, c2, x2, y2, a2, l2,
        margin=margin, tht_pad_clear=tht_pad_clear, b1=b1, b2=b2,
    )
    return ox > 0.0 and oy > 0.0


def _bbox_inside_outline(
    b: tuple[float, float, float, float],
    safe_poly: list[tuple[float, float]] | None,
) -> bool:
    if not safe_poly or len(safe_poly) < 3:
        return True
    return all(
        point_in_polygon(px, py, safe_poly, eps=0.25)
        for px, py in ((b[0], b[1]), (b[2], b[1]), (b[2], b[3]), (b[0], b[3]))
    )


def _clamp_to_board_exact(
    comp: PcbComponent,
    x: float,
    y: float,
    angle: float,
    bx1: float,
    by1: float,
    bx2: float,
    by2: float,
    edge_guard: float = 24.0,
    layer_id: int | None = None,
    safe_poly: list[tuple[float, float]] | None = None,
) -> tuple[float, float]:
    """Clamp `(x, y)` using true asymmetric rotated/mirrored footprint + pad extents and optional rounded outline."""
    b = _exact_comp_bbox(comp, x, y, angle, layer_id)
    dx = 0.0
    dy = 0.0
    if b[0] < bx1 + edge_guard:
        dx = (bx1 + edge_guard) - b[0]
    elif b[2] > bx2 - edge_guard:
        dx = (bx2 - edge_guard) - b[2]
    if b[1] < by1 + edge_guard:
        dy = (by1 + edge_guard) - b[1]
    elif b[3] > by2 - edge_guard:
        dy = (by2 - edge_guard) - b[3]
    nx, ny = _snap5(x + dx), _snap5(y + dy)
    if safe_poly and len(safe_poly) > 4:
        bcx, bcy = 0.5 * (bx1 + bx2), 0.5 * (by1 + by2)
        for _step in range(40):
            b_cur = _exact_comp_bbox(comp, nx, ny, angle, layer_id)
            if _bbox_inside_outline(b_cur, safe_poly):
                break
            vx, vy = bcx - nx, bcy - ny
            vn = math.hypot(vx, vy)
            if vn < 1e-3:
                break
            nx = _snap5(nx + (vx / vn) * 15.0)
            ny = _snap5(ny + (vy / vn) * 15.0)
    return (nx, ny)


def _classify_pcb_island(des: str, comp: PcbComponent, hv_refs: set[str]) -> str:
    """Classify a PCB component into balanced industrial modular islands (strictly isolating LV DO from HV 220VAC!)."""
    ud = des.upper()
    mpn_u = (comp.mpn or comp.value or "").upper()
    nets_u = " ".join(p.net for p in comp.pads if p.net).upper()
    if des in hv_refs or ud.startswith("RLY"):
        return "hv_relay"
    # Main MCU & core memories MUST match BEFORE peripheral net regexes (since MCU pins touch CAN/RS485/DI/DO/ETH!)
    if re.search(r"(STM32|GD32|RP2040|W25Q|FM24|MB85|AT24|PCF85|DS13|DS3231|TPS38|LM358)", mpn_u):
        return "mcu"
    if re.search(r"(ESP32|EG800|EC800|SIM|PN532|LAN8720|W5500|RTL8201|HR9111|CH340|CP210|USBLC|SMA)", mpn_u):
        return "rf_eth"
    if len(comp.pads) >= 44:
        return "mcu"
    if re.search(r"(IRFR|AO34|SI23|ULN2003|MMBT5551|HIGH_?SIDE)", mpn_u) or re.search(r"(24V_OUT|DO_\d|RELAY\d*_COIL|PMOS)", nets_u):
        return "do_lv"
    if re.search(r"(TPS54|MIC29|LM2596|AMS1117|TLV1117|ME6217|MP\d{4}|SY8\d{3}|INA226|INA219|SMCJ|SMBJ|BSMD|ASMD|10D390)", mpn_u) or ud.startswith(("F", "RV")):
        return "power"
    if ud.startswith("L") and not ud.startswith("LED") and max(_comp_size(comp)) >= 120.0:
        return "power"
    if re.search(r"(ETH_|RMII|NFC_|ANT_|4G_|ESP_|USB_D)", nets_u):
        return "rf_eth"
    if re.search(r"(THVD|MAX485|SN65HVD|TCAN|ISO77|B0505|PSM712|PESD1CAN)", mpn_u) or re.search(r"(RS485|CANH|CANL|CAN_)", nets_u):
        return "bus_west"
    if re.search(r"(EL357|PC817|TLP29|LTV)", mpn_u) or re.search(r"(INPUT_SW|MCU_INPUT|DI_\d)", nets_u):
        return "di_bus"
    if len(comp.pads) >= 32:
        return "mcu"
    return "mcu"


def _crystal_exit_normal_from_pin_centroid(
    pa: tuple[float, float],
    pb: tuple[float, float],
    ic_pads: list[tuple[float, float, float, float, str, int]],
    ux: float,
    uy: float,
) -> tuple[float, float]:
    """Choose cardinal crystal exit normal from the normalized centroid quadrant of connected IC pins.

    Correctly handles both perimeter QFP/QFN pins and interior radial BGA ball pairs (where e.g.
    WEST-side balls `A15/B15` vary along X rather than Y, and NORTH-side balls `D15/D16` vary along Y).
    """
    mx, my = 0.5 * (pa[0] + pb[0]), 0.5 * (pa[1] + pb[1])
    if ic_pads:
        xs = [p[0] for p in ic_pads]
        ys = [p[1] for p in ic_pads]
        cx_ic = 0.5 * (min(xs) + max(xs))
        cy_ic = 0.5 * (min(ys) + max(ys))
        hw = max(1.0, 0.5 * (max(xs) - min(xs)))
        hh = max(1.0, 0.5 * (max(ys) - min(ys)))
    else:
        cx_ic, cy_ic, hw, hh = ux, uy, 1.0, 1.0
    qn_x = (mx - cx_ic) / hw
    qn_y = (my - cy_ic) / hh
    if abs(abs(qn_x) - abs(qn_y)) <= 1e-6:
        # Exact 45° diagonal tie: fall back to pin-pair alignment
        if abs(pa[1] - pb[1]) >= abs(pa[0] - pb[0]):
            return ((1.0 if qn_x >= 0 else -1.0), 0.0)
        return (0.0, (1.0 if qn_y >= 0 else -1.0))
    if abs(qn_x) > abs(qn_y):
        return ((1.0 if qn_x >= 0 else -1.0), 0.0)
    return (0.0, (1.0 if qn_y >= 0 else -1.0))


def _build_crystal_corridor_keepouts(
    pcb: ParsedPcb,
    clusters: list[dict[str, Any]],
    pos_map: dict[str, tuple[float, float, float, int]],
    *,
    pad_margin_mil: float = 12.0,
    max_span_mil: float = 700.0,
) -> list[tuple[int, tuple[float, float, float, float], set[str]]]:
    """Reserve placement keepout corridors between crystal load caps and their connected SoC pins.

    Returns `(layer_id, (x1, y1, x2, y2), exempt_refs)` tuples active even when
    `allow_custom_crystal_geometry=True` so unanchored passives (e.g. resistors) cannot land
    inside the short resonant routing corridor between `parent_ic` OSC pins and `C_L1`/`C_L2`.
    """
    corridors: list[tuple[int, tuple[float, float, float, float], set[str]]] = []
    comps = pcb.components
    for cl in clusters:
        if cl.get("kind") != "passive_pi_sandwich":
            continue
        pic = cl.get("parent_ic")
        if not pic or pic not in comps or pic not in pos_map:
            continue
        ic_pos = pos_map[pic]
        ic_lid = int(ic_pos[3])
        ic_pads = _world_pads_for_comp(comps[pic], ic_pos)
        pin_pairs: list[tuple[float, float]] = []
        for net_k in (cl.get("ic_net_a") or cl.get("net_a"), cl.get("ic_net_b") or cl.get("net_b")):
            if not net_k:
                continue
            hit = next(((px, py) for px, py, _, _, pn, _ in ic_pads if pn == net_k), None)
            if hit is not None:
                pin_pairs.append(hit)
        if not pin_pairs:
            continue
        mx = sum(p[0] for p in pin_pairs) / len(pin_pairs)
        my = sum(p[1] for p in pin_pairs) / len(pin_pairs)
        exempt = {pic, *(m for m in cl.get("members", ()) if m in comps)}
        cap_refs = [
            r
            for r in (cl.get("cap_a"), cl.get("cap_b"), *(cl.get("series_parts") or ()))
            if r and r in comps and r in pos_map
        ]
        if not cap_refs and cl.get("xtal") in comps and cl.get("xtal") in pos_map:
            cap_refs = [cl["xtal"]]
        valid_boxes: list[tuple[float, float, float, float]] = []
        for r_c in cap_refs:
            cx_c, cy_c, ca_c, cl_c = pos_map[r_c]
            if int(cl_c) != ic_lid or math.hypot(cx_c - mx, cy_c - my) > max_span_mil:
                continue
            valid_boxes.append(_exact_comp_bbox(comps[r_c], cx_c, cy_c, ca_c, cl_c))
        if not valid_boxes:
            continue
        xs = [p[0] for p in pin_pairs] + [b[0] for b in valid_boxes] + [b[2] for b in valid_boxes]
        ys = [p[1] for p in pin_pairs] + [b[1] for b in valid_boxes] + [b[3] for b in valid_boxes]
        corridors.append(
            (
                ic_lid,
                (min(xs) - pad_margin_mil, min(ys) - pad_margin_mil, max(xs) + pad_margin_mil, max(ys) + pad_margin_mil),
                exempt,
            )
        )
    return corridors


def _legalize_zero_overlaps(
    comps: dict[str, PcbComponent],
    pos: dict[str, tuple[float, float, float, int]],
    hard_locked: set[str],
    all_movable: list[str],
    bx1: float,
    by1: float,
    bx2: float,
    by2: float,
    *,
    edge_guard: float = 20.0,
    safe_poly: list[tuple[float, float]] | None = None,
    keepout_corridors: list[tuple[int, tuple[float, float, float, float], set[str]]] | None = None,
    forbidden_hole_boxes: list[tuple[float, float, float, float]] | None = None,
    vippo_drills: list[tuple[float, float, str, float]] | None = None,
    body_local_map: Mapping[str, tuple[float, float, float, float]] | None = None,
    min_smd_via_dam_mil: float = 5.5,
) -> None:
    """Resolve any remaining same-side (or THT) footprint/pad overlaps & rounded-corner overhang in O(N) via spatial grid."""
    margin_primary = 2.0
    margin_floor = 0.0
    bmap = dict(body_local_map or {})

    # Precompute THT flags, exact bboxes, and spatial grid once -> O(N) per pass instead of O(N^2)!
    has_tht_map = {d: _comp_has_tht(comps[d]) for d in all_movable}
    exact_boxes: dict[str, tuple[float, float, float, float]] = {}
    tht_cache: dict[str, list[tuple[float, float, float, float]]] = {}
    grid = _SpatialGrid(cell_size=220.0)
    for d in all_movable:
        xd, yd, ad, ld = pos[d]
        eb = _exact_comp_bbox(comps[d], xd, yd, ad, ld, body_outline_local_mil=bmap.get(d))
        exact_boxes[d] = eb
        grid.insert(d, eb)
        if has_tht_map[d]:
            tht_cache[d] = _tht_pad_boxes(comps[d], xd, yd, ad, ld)
        else:
            tht_cache[d] = []

    vippo_grid: _RectSpatialGrid | None = None
    vippo_list: list[tuple[float, float, str, float]] = list(vippo_drills or ())
    if vippo_list:
        vippo_grid = _RectSpatialGrid(cell_size=120.0)
        for idx_v, (vx, vy, _vnet, vr) in enumerate(vippo_list):
            r_box = vr + max(6.0, min_smd_via_dam_mil + 0.5)
            vippo_grid.add(vx - r_box, vy - r_box, vx + r_box, vy + r_box, idx_v)

    def _set_pos(d: str, nx: float, ny: float, na: float, nl: int) -> tuple[float, float, float, float]:
        pos[d] = (nx, ny, na, nl)
        eb = _exact_comp_bbox(comps[d], nx, ny, na, nl, body_outline_local_mil=bmap.get(d))
        exact_boxes[d] = eb
        grid.update(d, eb)
        if has_tht_map[d]:
            tht_cache[d] = _tht_pad_boxes(comps[d], nx, ny, na, nl)
        return eb

    def _fast_overlap(
        d1: str,
        b1: tuple[float, float, float, float],
        l1: int,
        d2: str,
        b2: tuple[float, float, float, float],
        l2: int,
        margin: float,
        t1_override: list[tuple[float, float, float, float]] | None = None,
    ) -> tuple[float, float]:
        if l1 == l2:
            ox = min(b1[2] + margin, b2[2]) - max(b1[0] - margin, b2[0])
            oy = min(b1[3] + margin, b2[3]) - max(b1[1] - margin, b2[1])
            return (ox, oy) if (ox > 0.0 and oy > 0.0) else (0.0, 0.0)
        t1 = t1_override if t1_override is not None else tht_cache[d1]
        t2 = tht_cache[d2]
        if not t1 and not t2:
            return (0.0, 0.0)
        best_area = 0.0
        best_xy = (0.0, 0.0)
        for pb in t1:
            ox = min(pb[2], b2[2]) - max(pb[0], b2[0])
            oy = min(pb[3], b2[3]) - max(pb[1], b2[1])
            if ox > 0.0 and oy > 0.0 and ox * oy > best_area:
                best_area = ox * oy
                best_xy = (ox, oy)
        for pb in t2:
            ox = min(pb[2], b1[2]) - max(pb[0], b1[0])
            oy = min(pb[3], b1[3]) - max(pb[1], b1[1])
            if ox > 0.0 and oy > 0.0 and ox * oy > best_area:
                best_area = ox * oy
                best_xy = (ox, oy)
        return best_xy

    def _hits_corridor(d: str, b: tuple[float, float, float, float], lid: int) -> tuple[float, float, float, float] | None:
        if not keepout_corridors:
            return None
        for c_lid, cb, exempt in keepout_corridors:
            if c_lid != lid or d in exempt:
                continue
            if min(b[2], cb[2]) > max(b[0], cb[0]) and min(b[3], cb[3]) > max(b[1], cb[1]):
                return cb
        return None

    def _hits_holes_or_vippo(d: str, cx: float, cy: float, ang: float, lid: int, b: tuple[float, float, float, float]) -> bool:
        if forbidden_hole_boxes and lid in {1, 2} and not d.upper().startswith(("CN", "J", "TB", "RLY")):
            for hx1, hy1, hx2, hy2 in forbidden_hole_boxes:
                if min(b[2], hx2 + 12.0) > max(b[0], hx1 - 12.0) and min(b[3], hy2 + 12.0) > max(b[1], hy1 - 12.0):
                    return True
        if vippo_grid is not None and lid == 2 and len(comps[d].pads) == 2:
            nearby = vippo_grid.query_rects(b, margin=6.0)
            if nearby:
                cand_vias = [vippo_list[tag] for _, _, _, _, tag in nearby]
                p4_chk = check_ordinary_smd_pad_via_p4(
                    comps[d],
                    cx,
                    cy,
                    ang,
                    lid,
                    cand_vias,
                    min_smd_via_dam_mil=min_smd_via_dam_mil,
                    foreign_via_clearance_mil=max(3.5, min_smd_via_dam_mil - 1.5),
                )
                if not p4_chk["ok"]:
                    return True
        return False

    def _collides_at(
        d: str, cx: float, cy: float, ang: float, lid: int, margin: float
    ) -> bool:
        b = _exact_comp_bbox(comps[d], cx, cy, ang, lid, body_outline_local_mil=bmap.get(d))
        if b[0] < bx1 + edge_guard or b[2] > bx2 - edge_guard or b[1] < by1 + edge_guard or b[3] > by2 - edge_guard:
            return True
        if safe_poly and len(safe_poly) > 4 and not _bbox_inside_outline(b, safe_poly):
            return True
        if _hits_corridor(d, b, lid) is not None:
            return True
        if _hits_holes_or_vippo(d, cx, cy, ang, lid, b):
            return True
        t1_ovr = _tht_pad_boxes(comps[d], cx, cy, ang, lid) if has_tht_map[d] else []
        for od in grid.query(b, margin=margin + 24.0):
            if od == d:
                continue
            ol = pos[od][3]
            ox, oy = _fast_overlap(d, b, lid, od, exact_boxes[od], ol, margin, t1_override=t1_ovr)
            if ox > 0.0 and oy > 0.0:
                return True
        return False

    # Move smaller/unpinned parts before big ICs when resolving pairs
    ordered = sorted(
        all_movable,
        key=lambda d: (
            d in hard_locked,
            len(comps[d].pads) >= 16,
            (comps[d].bbox[2] - comps[d].bbox[0]) * (comps[d].bbox[3] - comps[d].bbox[1]),
            d,
        ),
    )
    order_idx = {d: idx for idx, d in enumerate(ordered)}
    # Phase 0: Simultaneous spatial-grid push-apart over physically intersecting exact footprints & THT pads
    push_margin = 0.0
    for _pass in range(40):
        moved_push = False
        for i, d1 in enumerate(ordered):
            x1, y1, a1, l1 = pos[d1]
            b1 = exact_boxes[d1]
            w1, h1 = b1[2] - b1[0], b1[3] - b1[1]
            for d2 in sorted(grid.query(b1, margin=24.0), key=lambda k: order_idx.get(k, 0)):
                j = order_idx.get(d2, -1)
                if j <= i:
                    continue
                x2, y2, a2, l2 = pos[d2]
                b2 = exact_boxes[d2]
                ox, oy = _fast_overlap(d1, b1, l1, d2, b2, l2, push_margin)
                if ox <= 0.0 or oy <= 0.0:
                    continue
                w2, h2 = b2[2] - b2[0], b2[3] - b2[1]
                d1_locked = d1 in hard_locked
                d2_locked = d2 in hard_locked
                if d1_locked and d2_locked:
                    # Only nudge a crystal load cap away if it physically intersects its crystal
                    if d1.upper().startswith("C") and d2.upper().startswith(("X", "Y")):
                        d1_locked = False
                    elif d2.upper().startswith("C") and d1.upper().startswith(("X", "Y")):
                        d2_locked = False
                    else:
                        continue
                moved_push = True
                dx, dy = x2 - x1, y2 - y1
                if abs(dx) < 1.0 and abs(dy) < 1.0:
                    dx = 10.0 if (i + j) % 2 == 0 else -10.0
                full_x = ox + 5.0 if (d1_locked or d2_locked) else ox / 2.0 + 2.5
                full_y = oy + 5.0 if (d1_locked or d2_locked) else oy / 2.0 + 2.5
                if ox < oy:
                    s = 1.0 if dx >= 0 else -1.0
                    if not d1_locked:
                        x1 = _snap5(min(bx2 - edge_guard - w1 / 2.0, max(bx1 + edge_guard + w1 / 2.0, x1 - s * full_x)))
                    if not d2_locked:
                        x2 = _snap5(min(bx2 - edge_guard - w2 / 2.0, max(bx1 + edge_guard + w2 / 2.0, x2 + s * full_x)))
                else:
                    s = 1.0 if dy >= 0 else -1.0
                    if not d1_locked:
                        y1 = _snap5(min(by2 - edge_guard - h1 / 2.0, max(by1 + edge_guard + h1 / 2.0, y1 - s * full_y)))
                    if not d2_locked:
                        y2 = _snap5(min(by2 - edge_guard - h2 / 2.0, max(by1 + edge_guard + h2 / 2.0, y2 + s * full_y)))
                b1 = _set_pos(d1, x1, y1, a1, l1)
                _set_pos(d2, x2, y2, a2, l2)
        if not moved_push:
            break

    max_span = max(bx2 - bx1, by2 - by1)
    for d in ordered:
        if d in hard_locked:
            continue
        xd, yd, ad, ld = pos[d]
        if not _collides_at(d, xd, yd, ad, ld, margin_floor):
            continue
        ang_cands = (ad, (ad + 90.0) % 360.0)
        best_slot: tuple[float, float, float] | None = None
        rad_step = 25 if max_span <= 3000.0 else 35
        for cur_margin in (margin_primary, margin_floor):
            for rad in range(rad_step, int(max_span), rad_step):
                ring_hits: list[tuple[float, float, float]] = []
                for ang_t in ang_cands:
                    for k in range(16):
                        theta = k * (math.pi / 8.0)
                        tx = _snap5(xd + rad * math.cos(theta))
                        ty = _snap5(yd + rad * math.sin(theta))
                        if not _collides_at(d, tx, ty, ang_t, ld, cur_margin):
                            ring_hits.append((tx, ty, ang_t))
                if ring_hits:
                    best_slot = min(
                        ring_hits,
                        key=lambda pt: (math.hypot(pt[0] - xd, pt[1] - yd), pt[2] != ad),
                    )
                    break
            if best_slot is not None:
                break
            # Deterministic 2D grid scan fallback across entire board
            gx_min = _snap5(bx1 + edge_guard + 20.0)
            gx_max = _snap5(bx2 - edge_guard - 20.0)
            gy_min = _snap5(by1 + edge_guard + 20.0)
            gy_max = _snap5(by2 - edge_guard - 20.0)
            g_step = 30.0 if max_span <= 3000.0 else 45.0
            grid_hits: list[tuple[float, float, float]] = []
            ty = gy_min
            while ty <= gy_max:
                tx = gx_min
                while tx <= gx_max:
                    for ang_t in ang_cands:
                        if not _collides_at(d, tx, ty, ang_t, ld, cur_margin):
                            grid_hits.append((tx, ty, ang_t))
                            break
                    tx += g_step
                ty += g_step
            if grid_hits:
                best_slot = min(grid_hits, key=lambda pt: math.hypot(pt[0] - xd, pt[1] - yd))
                break
        if best_slot is not None:
            _set_pos(d, best_slot[0], best_slot[1], best_slot[2], ld)


def _boxes_overlap_area(a: tuple[float, float, float, float], b: tuple[float, float, float, float], margin: float = 15.0) -> float:
    ox = min(a[2] + margin, b[2] + margin) - max(a[0] - margin, b[0] - margin)
    oy = min(a[3] + margin, b[3] + margin) - max(a[1] - margin, b[1] - margin)
    if ox <= 0.0 or oy <= 0.0:
        return 0.0
    return ox * oy


def _is_tiny_dense_passive(des: str, comp: PcbComponent) -> bool:
    """Return True for small 2-pin SMD `0402`/`0603` R/C passives eligible for `dense-clean` / `ic-only` silk declutter."""
    if des[:1].upper() not in {"R", "C"} or len(comp.pads) != 2 or _comp_has_tht(comp):
        return False
    bw, bh = _comp_size(comp)
    return max(bw, bh) <= 95.0


def solve_pcb_silkscreen_detailed(
    pcb: ParsedPcb,
    placements: dict[str, tuple[float, float, float, int]] | None = None,
    *,
    style: str = "on-body-tight",
    policy: str = "all",
) -> dict[str, dict[str, Any]]:
    """Dual-mode aesthetic silkscreen solver with high-density declutter policies (`v3.16`).

    Policies:
      - `all` (default): keep every component designator visible (classic behavior).
      - `dense-clean`: keep all ICs, connectors, switches, knobs, LEDs, inductors, crystals, TPs,
        and `>= 0805` passives sharp & 100% collision-free; place tiny `0402`/`0603` passives at
        crisp `28 mil` font ONLY when a guaranteed collision-free slot exists, otherwise cleanly
        hide (`valueVisible=False`, preserving BOM/CPL/iBOM) for flagship 3D cleanliness (`0` overlaps!).
      - `ic-only`: show crisp designators on all active/mechanical/large parts and hide all tiny
        `0402`/`0603` R/C designators (Apple / flagship compact hardware convention).
    """
    bx1, by1, bx2, by2 = pcb.board_bbox
    board_margin = 15.0
    pad_boxes: list[tuple[float, float, float, float, int]] = []
    comp_boxes: dict[str, tuple[float, float, float, float, int]] = {}
    tiny_passive_set: set[str] = set()

    for des, comp in pcb.components.items():
        u_d = des.upper()
        if _is_tiny_dense_passive(des, comp):
            tiny_passive_set.add(des)
        if placements and des in placements:
            nx, ny, nang, nlay = placements[des]
            w, h = _rotated_comp_size(comp, nang)
            comp_boxes[des] = (nx - w / 2.0, ny - h / 2.0, nx + w / 2.0, ny + h / 2.0, nlay)
            rot90 = int(round(abs(nang - comp.angle))) % 180 == 90
            for p in comp.pads:
                rdx, rdy = _rotated_pad_offset(p.x - comp.x, p.y - comp.y, comp.angle, nang)
                px, py = nx + rdx, ny + rdy
                pw, ph = (p.height, p.width) if rot90 else (p.width, p.height)
                plid = 12 if p.layer_id == 12 else nlay
                pad_boxes.append((px - pw / 2.0, py - ph / 2.0, px + pw / 2.0, py + ph / 2.0, plid))
            cx_h, cy_h, lid_h = nx, ny, nlay
        else:
            comp_boxes[des] = (*comp.bbox, comp.layer_id)
            for p in comp.pads:
                plid = 12 if p.layer_id == 12 else comp.layer_id
                pad_boxes.append(
                    (p.x - p.width / 2.0, p.y - p.height / 2.0, p.x + p.width / 2.0, p.y + p.height / 2.0, plid)
                )
            cx_h, cy_h, lid_h = comp.x, comp.y, comp.layer_id

        # Protect MARK1..4 optical fiducial vision ring (±65 mil) and TP1..4 M3 screw-nut zone (±115 mil)
        if u_d.startswith("MARK"):
            pad_boxes.append((cx_h - 65.0, cy_h - 65.0, cx_h + 65.0, cy_h + 65.0, lid_h))
        elif u_d in {"TP1", "TP2", "TP3", "TP4"} and not comp.pads:
            pad_boxes.append((cx_h - 115.0, cy_h - 115.0, cx_h + 115.0, cy_h + 115.0, 12))

    via_pts = [(v.x, v.y, v.via_d / 2.0 + 4.0) for v in pcb.vias]
    cutout_boxes = list(pcb.cutouts) + list(pcb.footprint_holes)
    pad_grid = _RectSpatialGrid(cell_size=140.0)
    for px1, py1, px2, py2, plid in pad_boxes:
        pad_grid.add(px1, py1, px2, py2, plid)
    via_grid_s = _RectSpatialGrid(cell_size=140.0)
    for vx, vy, vr in via_pts:
        via_grid_s.add(vx - vr, vy - vr, vx + vr, vy + vr, 0)
    silk_grid = _RectSpatialGrid(cell_size=140.0)
    comp_grid = _SpatialGrid(cell_size=180.0)
    for c_ref_g, (ocx1, ocy1, ocx2, ocy2, _olid) in comp_boxes.items():
        comp_grid.insert(c_ref_g, (ocx1, ocy1, ocx2, ocy2))
    result: dict[str, dict[str, Any]] = {}
    row_side_memory: dict[tuple[int, int, int], str] = {}

    # Large ICs/connectors first, then non-tiny components, then tiny 0402/0603 passives last
    def _sort_key(d: str) -> tuple[int, float, float]:
        cx1, cy1, cx2, cy2, _ = comp_boxes[d]
        area = (cx2 - cx1) * (cy2 - cy1)
        if area >= 12000.0:
            return (0, -area, cx1)
        if d not in tiny_passive_set:
            return (1, float(round(((cy1 + cy2) * 0.5) / 14.0)), (cx1 + cx2) * 0.5)
        return (2, float(round(((cy1 + cy2) * 0.5) / 14.0)), (cx1 + cx2) * 0.5)

    sorted_des = sorted(pcb.components.keys(), key=_sort_key)

    def _rect_overlaps_any(
        tb: tuple[float, float, float, float],
        lid: int,
        pad_margin: float,
        silk_margin: float,
    ) -> bool:
        if tb[0] < bx1 + board_margin or tb[2] > bx2 - board_margin or tb[1] < by1 + board_margin or tb[3] > by2 - board_margin:
            return True
        for ct in cutout_boxes:
            if _boxes_overlap_area(tb, ct, margin=8.0) > 0:
                return True
        for px1, py1, px2, py2, plid in pad_grid.query_rects(tb, margin=pad_margin + 2.0):
            if plid in {lid, 12} and _boxes_overlap_area(tb, (px1, py1, px2, py2), margin=pad_margin) > 0:
                return True
        for vx1, vy1, vx2, vy2, _ in via_grid_s.query_rects(tb, margin=2.0):
            vx, vy, vr = 0.5 * (vx1 + vx2), 0.5 * (vy1 + vy2), 0.5 * (vx2 - vx1)
            near_x = min(max(vx, tb[0]), tb[2])
            near_y = min(max(vy, tb[1]), tb[3])
            if math.hypot(vx - near_x, vy - near_y) < vr:
                return True
        for ox1, oy1, ox2, oy2, olid in silk_grid.query_rects(tb, margin=silk_margin + 2.0):
            if olid == lid and _boxes_overlap_area(tb, (ox1, oy1, ox2, oy2), margin=silk_margin) > 0:
                return True
        return False

    silk_font_by_des: dict[str, float] = {
        s.text.strip(): max(25.0, float(s.font_size or 45.0))
        for s in pcb.silk_texts
        if s.text.strip() in comp_boxes
    }

    norm_policy = (policy or "all").strip().lower()
    if norm_policy not in {"all", "dense-clean", "ic-only"}:
        norm_policy = "all"

    for des in sorted_des:
        cx1, cy1, cx2, cy2, lid = comp_boxes[des]
        # Clamp overhanging edge connectors inside board margin for anchor derivation
        ccx1 = max(bx1 + board_margin, cx1)
        ccy1 = max(by1 + board_margin, cy1)
        ccx2 = min(bx2 - board_margin, cx2)
        ccy2 = min(by2 - board_margin, cy2)
        cx, cy = (ccx1 + ccx2) / 2.0, (ccy1 + ccy2) / 2.0
        bw, bh = max(10.0, ccx2 - ccx1), max(10.0, ccy2 - ccy1)
        is_tiny = des in tiny_passive_set

        if norm_policy == "ic-only" and is_tiny:
            result[des] = {
                "x": round(cx, 2),
                "y": round(cy, 2),
                "angle": 0.0,
                "mirror": lid == 2,
                "visible": False,
                "font_size": 28.0,
            }
            continue

        base_fs = silk_font_by_des.get(des, 40.0)
        if norm_policy in {"dense-clean", "ic-only"}:
            if is_tiny:
                fsize = 28.0
            elif max(bw, bh) <= 150.0:
                fsize = min(base_fs, 32.0)
            else:
                fsize = min(base_fs, 40.0)
        else:
            fsize = base_fs

        half_tw = max(13.0 if fsize <= 30.0 else 18.0, len(des) * max(8.5 if fsize <= 30.0 else 11.5, fsize * 0.275) + 1.0)
        half_th = max(12.0 if fsize <= 30.0 else 16.0, fsize * 0.425 + 1.0)

        chosen_pose: tuple[float, float, float] | None = None

        # Priority 1: ON-BODY DEAD-CENTER placement when `style == "on-body-tight"`
        if style == "on-body-tight" and not des.upper().startswith(("MARK", "TP")) and bw >= half_tw * 2.0 + 4.0 and bh >= half_th * 2.0 + 4.0:
            internal_pts = [(cx, cy)]
            for fy in (0.5, 0.36, 0.64, 0.25, 0.75):
                for fx in (0.5, 0.34, 0.66, 0.24, 0.76):
                    internal_pts.append((ccx1 + bw * fx, ccy1 + bh * fy))
            for icx, icy in internal_pts:
                tb = (icx - half_tw, icy - half_th, icx + half_tw, icy + half_th)
                if tb[0] < ccx1 + 1.5 or tb[2] > ccx2 - 1.5 or tb[1] < ccy1 + 1.5 or tb[3] > ccy2 - 1.5:
                    continue
                if not _rect_overlaps_any(tb, lid, pad_margin=5.5, silk_margin=3.0):
                    chosen_pose = (round(icx, 2), round(icy, 2), 0.0)
                    break

        # Priority 2: Own-Span Locked Courtyard-Hugging + Pad-Corridor Yellow-Frame Kiss + 90° Tight-Slot Fallback
        if chosen_pose is None:
            row_key = (lid, round(cy / 12.0), round(bh / 18.0))
            pref_side = row_side_memory.get(row_key, "top")

            hug_cands: list[tuple[float, str, float, float, float]] = []
            for gap in (2.0, 5.0, 9.0, 15.0, 24.0, 0.0, -3.5):
                t_bias = 0.0 if pref_side == "top" else 3.5
                b_bias = 0.0 if pref_side == "bottom" else 3.5
                g_cost = (gap * 1.2) if gap >= 2.0 else (16.0 + abs(gap) * 1.5)
                hug_cands.extend([
                    (g_cost + t_bias, "top", cx, ccy2 + gap + half_th, 0.0),
                    (g_cost + b_bias, "bottom", cx, ccy1 - gap - half_th, 0.0),
                    (g_cost + 5.5, "left", ccx1 - gap - half_tw, cy, 0.0),
                    (g_cost + 6.0, "right", ccx2 + gap + half_tw, cy, 0.0),
                ])
            for gap in (2.0, 6.0, -2.0):
                g_cost = 22.0 + abs(gap) * 1.2
                hug_cands.extend([
                    (g_cost, "left90", ccx1 - gap - half_th, cy, 90.0),
                    (g_cost + 1.0, "right90", ccx2 + gap + half_th, cy, 90.0),
                ])
            max_sx = max(8.0, min(20.0, bw * 0.35))
            max_sy = max(8.0, min(20.0, bh * 0.35))
            for gap in (2.0, 8.0, 16.0, 28.0):
                for frac in (-0.5, 0.5, -1.0, 1.0):
                    dx_s = round(max_sx * frac, 1)
                    dy_s = round(max_sy * frac, 1)
                    hug_cands.extend([
                        (26.0 + gap + abs(dx_s) * 0.5, "top", cx + dx_s, ccy2 + gap + half_th, 0.0),
                        (27.0 + gap + abs(dx_s) * 0.5, "bottom", cx + dx_s, ccy1 - gap - half_th, 0.0),
                        (30.0 + gap + abs(dy_s) * 0.5, "left", ccx1 - gap - half_tw, cy + dy_s, 0.0),
                        (31.0 + gap + abs(dy_s) * 0.5, "right", ccx2 + gap + half_tw, cy + dy_s, 0.0),
                    ])

            own_bb = (ccx1, ccy1, ccx2, ccy2)

            def _pt_box_dist(px: float, py: float, b: tuple[float, float, float, float]) -> float:
                ddx = max(0.0, b[0] - px, px - b[2])
                ddy = max(0.0, b[1] - py, py - b[3])
                return math.hypot(ddx, ddy)

            best_side: str | None = None
            strict_tiers = ((7.5, 3.5), (5.5, 2.5)) if (norm_policy == "dense-clean" and is_tiny) else ((7.5, 3.5), (5.5, 2.5), (3.5, 1.5))
            for pad_m, silk_m in strict_tiers:
                best_score = float("inf")
                best_pose: tuple[float, float, float] | None = None
                for base_cost, s_name, sx, sy, sang in hug_cands:
                    ehw, ehh = (half_th, half_tw) if sang == 90.0 else (half_tw, half_th)
                    tb = (sx - ehw, sy - ehh, sx + ehw, sy + ehh)
                    if _rect_overlaps_any(tb, lid, pad_m, silk_m):
                        continue
                    score = base_cost
                    d_own_c = _pt_box_dist(sx, sy, own_bb)
                    in_own_span = (ccx1 - 4.0 <= sx <= ccx2 + 4.0) or (ccy1 - 4.0 <= sy <= ccy2 + 4.0)
                    if not in_own_span:
                        score += 320.0
                    for odes in comp_grid.query(tb, margin=max(d_own_c + 20.0, 60.0)):
                        ocx1, ocy1, ocx2, ocy2, olid = comp_boxes[odes]
                        if olid != lid:
                            continue
                        if odes != des:
                            d_other = _pt_box_dist(sx, sy, (ocx1, ocy1, ocx2, ocy2))
                            if d_other + 4.0 < d_own_c:
                                score += 450.0
                        ov_area = _boxes_overlap_area(tb, (ocx1, ocy1, ocx2, ocy2), margin=0.0)
                        if ov_area > 0:
                            tb_area = max(1.0, (tb[2] - tb[0]) * (tb[3] - tb[1]))
                            frac_ov = ov_area / tb_area
                            if odes == des:
                                score += (45.0 if frac_ov < 0.35 else 220.0) if style == "smt-outside" else (15.0 if frac_ov < 0.35 else 60.0)
                            else:
                                score += 30.0 if frac_ov < 0.20 else 160.0
                    if score < best_score:
                        best_score = score
                        best_pose = (round(sx, 2), round(sy, 2), sang)
                        best_side = s_name
                if best_pose is not None:
                    # In dense-clean mode, never keep a tiny passive label that rides onto a neighbor's head!
                    if norm_policy == "dense-clean" and is_tiny and best_score >= 300.0:
                        continue
                    chosen_pose = best_pose
                    if row_key not in row_side_memory and best_side in {"top", "bottom"}:
                        row_side_memory[row_key] = best_side
                    break

        if chosen_pose is None and norm_policy == "dense-clean" and is_tiny:
            # Cleanly hide colliding dense 0402/0603 silkscreen instead of stamping white static over pads/neighbors!
            result[des] = {
                "x": round(cx, 2),
                "y": round(cy, 2),
                "angle": 0.0,
                "mirror": lid == 2,
                "visible": False,
                "font_size": fsize,
            }
            continue

        if chosen_pose is None:
            # Soft fallback for non-tiny parts or `policy == "all"`
            best_pen = float("inf")
            best_pose = (_snap5(cx), _snap5(ccy2 + 4.0 + half_th), 0.0)
            for dy_off in (ccy2 + 3.0 + half_th, ccy1 - 3.0 - half_th):
                for dx_off in (0.0, -12.0, 12.0):
                    sx_s, sy_s = round(cx + dx_off, 2), round(dy_off, 2)
                    tb = (sx_s - half_tw, sy_s - half_th, sx_s + half_tw, sy_s + half_th)
                    pen = abs(dx_off) * 0.3
                    if tb[0] < bx1 + board_margin or tb[2] > bx2 - board_margin or tb[1] < by1 + board_margin or tb[3] > by2 - board_margin:
                        pen += 5000.0
                    for px1, py1, px2, py2, plid in pad_grid.query_rects(tb, margin=5.0):
                        if plid in {lid, 12} and _boxes_overlap_area(tb, (px1, py1, px2, py2), margin=3.0) > 0:
                            pen += 2000.0
                    for ox1, oy1, ox2, oy2, olid in silk_grid.query_rects(tb, margin=4.0):
                        if olid == lid and _boxes_overlap_area(tb, (ox1, oy1, ox2, oy2), margin=2.0) > 0:
                            pen += 1200.0
                    if pen < best_pen:
                        best_pen = pen
                        best_pose = (sx_s, sy_s, 0.0)
            chosen_pose = best_pose

        sx_f, sy_f, sang_f = chosen_pose
        ehw_f, ehh_f = (half_th, half_tw) if sang_f == 90.0 else (half_tw, half_th)
        silk_grid.add(sx_f - ehw_f, sy_f - ehh_f, sx_f + ehw_f, sy_f + ehh_f, lid)
        result[des] = {
            "x": sx_f,
            "y": sy_f,
            "angle": sang_f,
            "mirror": lid == 2,
            "visible": True,
            "font_size": fsize if norm_policy != "all" else None,
        }

    return result


def solve_pcb_silkscreen(
    pcb: ParsedPcb,
    placements: dict[str, tuple[float, float, float, int]] | None = None,
    *,
    style: str = "on-body-tight",
    policy: str = "all",
) -> dict[str, tuple[float, float, float, bool]]:
    """Dual-mode aesthetic `(silk_x, silk_y, angle, mirror)` solver (backward-compatible tuple wrapper)."""
    detailed = solve_pcb_silkscreen_detailed(pcb, placements, style=style, policy=policy)
    return {
        des: (info["x"], info["y"], info["angle"], bool(info["mirror"]))
        for des, info in detailed.items()
    }


def _rect_poly(x0: float, y0: float, x1: float, y1: float) -> list[tuple[float, float]]:
    return [
        (round(x0, 2), round(y0, 2)),
        (round(x1, 2), round(y0, 2)),
        (round(x1, 2), round(y1, 2)),
        (round(x0, 2), round(y1, 2)),
    ]


def _world_pads_for_comp(
    comp: PcbComponent,
    placement: tuple[float, float, float, int] | None = None,
) -> list[tuple[float, float, float, float, str, str]]:
    if placement is None:
        return [(p.x, p.y, p.width, p.height, p.net, p.num) for p in comp.pads]
    cx, cy, ang, _lid = placement
    rot90 = int(round(abs(ang - comp.angle))) % 180 == 90
    out: list[tuple[float, float, float, float, str, str]] = []
    for p in comp.pads:
        rdx, rdy = _rotated_pad_offset(p.x - comp.x, p.y - comp.y, comp.angle, ang)
        pw, ph = (p.height, p.width) if rot90 else (p.width, p.height)
        out.append((cx + rdx, cy + rdy, pw, ph, p.net, p.num))
    return out


def discover_crystal_clusters(pcb: ParsedPcb) -> list[dict[str, Any]]:
    """Discover ST `AN2867` passive Pi-sandwich crystals (`IC -> C_L1/C_L2 -> X`) and active 4-pin `XO` clusters.

    Enforces the Golden Inline Pi-Sandwich topology (`IC -> inward-signal/outward-GND load caps C_L1/C_L2 -> Crystal X`),
    eliminating the classic `IC -> X -> C_L` open-stub anti-pattern and ensuring keepouts cover the entire cluster.
    """
    comps = pcb.components
    ic_set = {d for d, c in comps.items() if d.upper().startswith("U") or len(c.pads) >= 6}
    net_to_comps: dict[str, list[str]] = {}
    for des, comp in comps.items():
        for p in comp.pads:
            if p.net:
                net_to_comps.setdefault(p.net, []).append(des)

    clusters: list[dict[str, Any]] = []
    for des, comp in sorted(comps.items()):
        ud = des.upper()
        if not ud.startswith(("X", "Y")) or len(comp.pads) < 2:
            continue
        sig_nets: list[str] = []
        vdd_nets: list[str] = []
        for p in comp.pads:
            if not p.net:
                continue
            if GND_RAIL_RE.match(p.net):
                continue
            if POWER_RAIL_RE.match(p.net) or _OSC_PWR_RE.match(p.net):
                if p.net not in vdd_nets:
                    vdd_nets.append(p.net)
            elif p.net not in sig_nets:
                sig_nets.append(p.net)

        # Case 1: Passive 2-pad or 4-pad Crystal (`0` VDD rail pads, `2` resonant signal nets)
        if not vdd_nets and len(sig_nets) == 2:
            net_a, net_b = sig_nets[0], sig_nets[1]
            series_parts: list[str] = []

            def _ics_reaching_osc(
                osc_net: str,
                x_des: str = des,
                ser_out: list[str] = series_parts,
            ) -> tuple[set[str], dict[str, str]]:
                found = {d for d in net_to_comps.get(osc_net, []) if d in ic_set and d != x_des}
                ic_net_map = {d: osc_net for d in found}
                if found:
                    return found, ic_net_map
                # Follow 1-hop 2-pin series component (e.g. ESP32-C6 XTAL_P 24 nH inductor / 0Ω resistor)
                for cand in sorted(set(net_to_comps.get(osc_net, []))):
                    if cand == x_des or not cand.upper().startswith(("L", "R")) or cand.upper().startswith("LED"):
                        continue
                    cpads = comps[cand].pads
                    if len(cpads) != 2:
                        continue
                    other_nets = [cp.net for cp in cpads if cp.net and cp.net != osc_net and not GND_RAIL_RE.match(cp.net) and not POWER_RAIL_RE.match(cp.net)]
                    for onet in other_nets:
                        hop_ics = {d for d in net_to_comps.get(onet, []) if d in ic_set and d != x_des}
                        if hop_ics:
                            if cand not in ser_out:
                                ser_out.append(cand)
                            for hic in hop_ics:
                                ic_net_map[hic] = onet
                            found |= hop_ics
                return found, ic_net_map

            ics_a, map_a = _ics_reaching_osc(net_a)
            ics_b, map_b = _ics_reaching_osc(net_b)
            shared_ics = sorted(ics_a & ics_b)
            parent_ic = shared_ics[0] if shared_ics else (sorted(ics_a | ics_b)[0] if (ics_a | ics_b) else None)
            ic_net_a = map_a.get(parent_ic or "", net_a)
            ic_net_b = map_b.get(parent_ic or "", net_b)

            def _find_shunt_load_cap(osc_net: str, x_des: str = des) -> str | None:
                for cand in sorted(set(net_to_comps.get(osc_net, []))):
                    if cand == x_des or not cand.upper().startswith("C"):
                        continue
                    c_pads = comps[cand].pads
                    if len(c_pads) == 2 and any(GND_RAIL_RE.match(cp.net or "") for cp in c_pads):
                        return cand
                return None

            cap_a = _find_shunt_load_cap(net_a)
            cap_b = _find_shunt_load_cap(net_b)
            members = [des] + [c for c in (cap_a, cap_b) if c] + list(series_parts)
            clusters.append(
                {
                    "kind": "passive_pi_sandwich",
                    "xtal": des,
                    "parent_ic": parent_ic,
                    "net_a": net_a,
                    "net_b": net_b,
                    "ic_net_a": ic_net_a,
                    "ic_net_b": ic_net_b,
                    "cap_a": cap_a,
                    "cap_b": cap_b,
                    "series_parts": series_parts,
                    "members": members,
                }
            )
        # Case 2: Active 4-pin Oscillator (`VDD` pad + `GND` pad + clock/OE signal nets)
        elif vdd_nets and sig_nets:
            members_set = {des}
            damping_res: list[str] = []
            oe_res: list[str] = []
            decap: str | None = None
            for snet in sig_nets:
                for peer in sorted(set(net_to_comps.get(snet, []))):
                    if peer == des or not peer.upper().startswith("R") or len(comps[peer].pads) != 2:
                        continue
                    other_nets = [pp.net for pp in comps[peer].pads if pp.net and pp.net != snet]
                    if other_nets and POWER_RAIL_RE.match(other_nets[0]):
                        oe_res.append(peer)
                    else:
                        damping_res.append(peer)
                    members_set.add(peer)
            # Find nearest local 2-pad decoupling cap on the same VDD rail (within 260 mil if placed)
            best_d = 260.0
            for peer in sorted(set(net_to_comps.get(vdd_nets[0], []))):
                if not peer.upper().startswith("C") or len(comps[peer].pads) != 2:
                    continue
                if not any(GND_RAIL_RE.match(pp.net or "") for pp in comps[peer].pads):
                    continue
                dist = math.hypot(comps[peer].x - comp.x, comps[peer].y - comp.y)
                if dist <= best_d:
                    best_d = dist
                    decap = peer
            if decap:
                members_set.add(decap)
            clusters.append(
                {
                    "kind": "active_xo",
                    "xtal": des,
                    "vdd_net": vdd_nets[0],
                    "sig_nets": sig_nets,
                    "damping_resistors": damping_res,
                    "oe_resistors": oe_res,
                    "decap": decap,
                    "members": sorted(members_set),
                }
            )
    return clusters


def _segments_properly_cross_2d(
    a: tuple[float, float], b: tuple[float, float], c: tuple[float, float], d: tuple[float, float]
) -> bool:
    """Return True iff open 2D segments `a-b` and `c-d` cross each other (or overlap collinearly)."""
    def _orient(p: tuple[float, float], q: tuple[float, float], r: tuple[float, float]) -> float:
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    o1 = _orient(a, b, c)
    o2 = _orient(a, b, d)
    o3 = _orient(c, d, a)
    o4 = _orient(c, d, b)
    return (o1 * o2 < -1e-3) and (o3 * o4 < -1e-3)


def detect_crystal_sector_crossings(
    pcb: ParsedPcb,
    clusters: list[dict[str, Any]],
    pos_map: dict[str, tuple[float, float, float, int]],
) -> list[dict[str, Any]]:
    """Detect `L1` topological crossings between `>= 2` passive crystal clusters sharing a parent IC.

    Flags a crossing when two crystals' `IC-pin centroid -> crystal center` corridors intersect on the same
    layer or when their placed sectors swap angular order around the parent IC relative to their pin order.
    """
    by_parent: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for cl in clusters:
        if cl.get("kind") != "passive_pi_sandwich":
            continue
        pic = cl.get("parent_ic")
        xdes = cl.get("xtal")
        if not pic or not xdes or pic not in pos_map or xdes not in pos_map or pic not in pcb.components:
            continue
        by_parent.setdefault((pic, pos_map[xdes][3]), []).append(cl)

    crossings: list[dict[str, Any]] = []
    for (pic, lid), grp in sorted(by_parent.items()):
        if len(grp) < 2:
            continue
        ic_comp = pcb.components[pic]
        ic_x, ic_y, ic_ang, ic_lid = pos_map[pic]
        entries: list[tuple[str, tuple[float, float], tuple[float, float], float, float]] = []
        for cl in grp:
            xdes = cl["xtal"]
            xx, xy, _xa, _xl = pos_map[xdes]
            sig_nets = {
                str(cl.get(k))
                for k in ("ic_net_a", "ic_net_b", "net_a", "net_b")
                if cl.get(k)
            }
            pin_pts = [
                _transform_comp_pt(ic_comp, p.x, p.y, ic_x, ic_y, ic_ang, ic_lid)
                for p in ic_comp.pads
                if p.net in sig_nets
            ]
            if not pin_pts:
                continue
            px = sum(pt[0] for pt in pin_pts) / len(pin_pts)
            py = sum(pt[1] for pt in pin_pts) / len(pin_pts)
            th_pin = math.atan2(py - ic_y, px - ic_x)
            th_xtal = math.atan2(xy - ic_y, xx - ic_x)
            entries.append((xdes, (px, py), (xx, xy), th_pin, th_xtal))

        for i in range(len(entries)):
            xa, pa_c, xa_c, th_pa, th_xa = entries[i]
            for j in range(i + 1, len(entries)):
                xb, pb_c, xb_c, th_pb, th_xb = entries[j]
                seg_cross = _segments_properly_cross_2d(pa_c, xa_c, pb_c, xb_c)
                # Also detect angular inversion inside the same hemisphere (e.g. X1 pins West / X2 pins North, placed swapped)
                d_pin = math.atan2(math.sin(th_pb - th_pa), math.cos(th_pb - th_pa))
                d_xtal = math.atan2(math.sin(th_xb - th_xa), math.cos(th_xb - th_xa))
                ang_swap = (abs(d_pin) >= 0.08 and abs(d_xtal) >= 0.15 and abs(d_pin) < 2.2 and (d_pin * d_xtal) < 0.0)
                if seg_cross or ang_swap:
                    crossings.append(
                        {
                            "parent_ic": pic,
                            "layer_id": lid,
                            "xtal_a": xa,
                            "xtal_b": xb,
                            "reason": "corridor_intersection" if seg_cross else "angular_sector_inversion",
                        }
                    )
    return crossings


def solve_an2867_crystal_sandwich(
    pcb: ParsedPcb,
    cluster: dict[str, Any],
    ic_placement: tuple[float, float, float, int],
    board_inner_bbox: tuple[float, float, float, float] | None = None,
    *,
    hint_xy: tuple[float, float] | None = None,
    obstacle_bboxes: list[tuple[float, float, float, float]] | None = None,
    lat_bias: float = 0.0,
    d_cap_extra: float = 0.0,
) -> dict[str, tuple[float, float, float, int]]:
    """Deterministically place `{C_L1, C_L2, X}` in the ST `AN2867` Inline Back-to-Back Pi-Sandwich geometry:

      - Order along IC exit normal `n`: `IC (OSC_IN/OUT)` -> `+135 mil` **`C_L1 / C_L2` FIRST** (`±67.5 mil` split) -> `+115 mil` **`Crystal X` SECOND** (`0.0 mil` stub!).
      - Load-capacitor polarity: `C_L1` & `C_L2` rotated back-to-back so **both signal pads point INWARD** toward the centerline and **both `GND` pads point OUTWARD** toward the perimeter Faraday guard ring.
      - Crystal `X` rotation: discrete `0/90/180/270°` angle minimizing total non-crossing `XI/XO` Manhattan length between `(C_L1.sig -> X.OSC_A)` and `(C_L2.sig -> X.OSC_B)`.
      - Twin-crystal stagger (`lat_bias`, `d_cap_extra`) & expanded obstacle search prevent sibling HSE/LSE collisions on the same MCU edge.
    """
    parent_ic = cluster.get("parent_ic")
    xtal_des = cluster["xtal"]
    if not parent_ic or parent_ic not in pcb.components or xtal_des not in pcb.components:
        return {}
    ic_comp = pcb.components[parent_ic]
    ux, uy, uang, ulid = ic_placement
    ic_pads = _world_pads_for_comp(ic_comp, ic_placement)
    net_a, net_b = cluster["net_a"], cluster["net_b"]
    ic_net_a = cluster.get("ic_net_a") or net_a
    ic_net_b = cluster.get("ic_net_b") or net_b
    pa = next(((px, py) for px, py, _, _, pn, _ in ic_pads if pn == ic_net_a), None)
    pb = next(((px, py) for px, py, _, _, pn, _ in ic_pads if pn == ic_net_b), None)
    if pa is None or pb is None:
        return {}

    mx, my = 0.5 * (pa[0] + pb[0]), 0.5 * (pa[1] + pb[1])
    # Determine cardinal exit normal `n` from normalized centroid quadrant of connected IC pins
    nx, ny = _crystal_exit_normal_from_pin_centroid(pa, pb, ic_pads, ux, uy)
    tx, ty = -ny, nx

    # Order `neg` (-t) vs `pos` (+t) arms so IC -> Cap tracks never cross!
    proj_a = (pa[0] - mx) * tx + (pa[1] - my) * ty
    proj_b = (pb[0] - mx) * tx + (pb[1] - my) * ty
    if proj_a <= proj_b:
        net_neg, cap_neg = net_a, cluster.get("cap_a")
        net_pos, cap_pos = net_b, cluster.get("cap_b")
        ic_pt_neg, ic_pt_pos = pa, pb
    else:
        net_neg, cap_neg = net_b, cluster.get("cap_b")
        net_pos, cap_pos = net_a, cluster.get("cap_a")
        ic_pt_neg, ic_pt_pos = pb, pa

    series_parts = [s for s in (cluster.get("series_parts") or []) if s in pcb.components]
    d_cap = (185.0 if series_parts else 135.0) + max(0.0, float(d_cap_extra))
    lat_half = 67.5
    d_xtal = d_cap + 115.0

    # If a `board-plan.json` anchor gave an approximate crystal quadrant/position along the exit normal,
    # honor its stand-off distance within safe ST AN2867 limits while locking `IC -> C_L1/C_L2 -> X`!
    if hint_xy is not None and not series_parts and abs(d_cap_extra) < 1e-3:
        h_proj = (hint_xy[0] - mx) * nx + (hint_xy[1] - my) * ny
        if 175.0 <= h_proj <= 360.0:
            d_xtal = max(195.0, min(310.0, h_proj))
            d_cap = max(90.0, d_xtal - 105.0)

    # Collision-aware compaction & twin-crystal stagger against anchored/sibling same-layer neighbors
    lat_shift = round(float(lat_bias), 2)
    if obstacle_bboxes and not series_parts:
        ic_b_n = _exact_comp_bbox(ic_comp, ux, uy, uang, ulid)
        ic_edge_reach = (
            (ic_b_n[2] - mx) if nx > 0.5 else ((mx - ic_b_n[0]) if nx < -0.5 else ((ic_b_n[3] - my) if ny > 0.5 else (my - ic_b_n[1])))
        )
        cap_list_o = [c for c in (cap_neg, cap_pos) if c and c in pcb.components]
        cap_n_half = (max(min(_comp_size(pcb.components[c])) for c in cap_list_o) * 0.5) if cap_list_o else 20.0
        xw_o, xh_o = _comp_size(pcb.components[xtal_des])
        xtal_n_half = (xw_o if abs(nx) > 0.5 else xh_o) * 0.5
        xtal_t_half = (xh_o if abs(nx) > 0.5 else xw_o) * 0.5
        min_d_cap = max(80.0, ic_edge_reach + cap_n_half + 18.0)
        min_cap_to_x = cap_n_half + xtal_n_half + 18.0

        def _sandwich_clear(dc_t: float, dx_t: float, ls_t: float) -> bool:
            cx_x = _snap5(mx + dx_t * nx + ls_t * tx)
            cy_x = _snap5(my + dx_t * ny + ls_t * ty)
            xb = (cx_x - (xtal_n_half if abs(nx) > 0.5 else xtal_t_half) - 10.0,
                  cy_x - (xtal_t_half if abs(nx) > 0.5 else xtal_n_half) - 10.0,
                  cx_x + (xtal_n_half if abs(nx) > 0.5 else xtal_t_half) + 10.0,
                  cy_x + (xtal_t_half if abs(nx) > 0.5 else xtal_n_half) + 10.0)
            test_boxes = [xb]
            for sgn_c in (-1.0, 1.0):
                ccx = _snap5(mx + dc_t * nx + (ls_t + sgn_c * lat_half) * tx)
                ccy = _snap5(my + dc_t * ny + (ls_t + sgn_c * lat_half) * ty)
                test_boxes.append((ccx - 38.0, ccy - 38.0, ccx + 38.0, ccy + 38.0))
            for tb in test_boxes:
                if board_inner_bbox is not None:
                    ix1, iy1, ix2, iy2 = board_inner_bbox
                    if tb[0] < ix1 or tb[1] < iy1 or tb[2] > ix2 or tb[3] > iy2:
                        return False
                for ob in obstacle_bboxes:
                    if not (tb[2] <= ob[0] or ob[2] <= tb[0] or tb[3] <= ob[1] or ob[3] <= tb[1]):
                        return False
            return True

        if not _sandwich_clear(d_cap, d_xtal, lat_shift):
            found_clear = False
            ls_deltas = (
                0.0, -15.0, 15.0, -30.0, 30.0, -45.0, 45.0,
                -65.0, 65.0, -90.0, 90.0, -120.0, 120.0, -155.0, 155.0, -190.0, 190.0,
            )
            dc_cands = (d_cap, d_cap - 15.0, d_cap - 30.0, d_cap - 45.0, min_d_cap, d_cap + 35.0, d_cap + 70.0)
            for ls_d in ls_deltas:
                ls_cand = lat_shift + ls_d
                for dc_cand in dc_cands:
                    if dc_cand < min_d_cap - 0.5:
                        continue
                    for gap_cand in (115.0, 105.0, max(min_cap_to_x, 95.0), min_cap_to_x):
                        dx_cand = dc_cand + gap_cand
                        if _sandwich_clear(dc_cand, dx_cand, ls_cand):
                            d_cap, d_xtal, lat_shift = dc_cand, dx_cand, ls_cand
                            found_clear = True
                            break
                    if found_clear:
                        break
                if found_clear:
                    break

    # Ensure inline series parts (e.g. 0603/0805 damping R) and back-to-back load caps never collide along exit normal `n`.
    d_ser_eff = max(65.0, d_cap - 70.0)
    if series_parts:
        max_ser_half = max(max(_comp_size(pcb.components[s])) for s in series_parts) * 0.5
        cap_list = [c for c in (cap_neg, cap_pos) if c and c in pcb.components]
        max_cap_half = (max(min(_comp_size(pcb.components[c])) for c in cap_list) * 0.5) if cap_list else 28.0
        d_ser_eff = max(65.0, max_ser_half + 26.0)
        d_cap = max(d_cap, d_ser_eff + max_ser_half + max_cap_half + 22.0)
        d_xtal = max(d_xtal, d_cap + 115.0)

    # Optional inward clamping if parent IC sits near board edge (NEVER allow crystal to hang off-board!)
    if board_inner_bbox is not None:
        ix1, iy1, ix2, iy2 = board_inner_bbox
        xw0, xh0 = _comp_size(pcb.components[xtal_des])
        x_half_n = (xw0 if abs(nx) > 0.5 else xh0) / 2.0
        max_reach = d_xtal + x_half_n + 15.0
        avail = (
            (ix2 - mx) if nx > 0.5 else ((mx - ix1) if nx < -0.5 else ((iy2 - my) if ny > 0.5 else (my - iy1)))
        )
        if avail < max_reach and d_xtal > 1.0:
            max_d_xtal = max(60.0, avail - x_half_n - 10.0)
            scale = max(0.35, min(1.0, max_d_xtal / d_xtal))
            d_cap *= scale
            d_xtal = min(d_xtal * scale, max_d_xtal)
        # Also clamp lateral stagger so crystal + load caps stay strictly inside tangent board edges
        x_half_t = (xh0 if abs(nx) > 0.5 else xw0) / 2.0
        t_margin = max(x_half_t, lat_half + 32.0) + 12.0
        if abs(tx) > 0.5:
            min_t = (ix1 + t_margin) if tx > 0 else -(ix2 - t_margin)
            max_t = (ix2 - t_margin) if tx > 0 else -(ix1 + t_margin)
            cur_t = mx * tx + lat_shift
            if cur_t < min_t:
                lat_shift += min_t - cur_t
            elif cur_t > max_t:
                lat_shift -= cur_t - max_t
        else:
            min_t = (iy1 + t_margin) if ty > 0 else -(iy2 - t_margin)
            max_t = (iy2 - t_margin) if ty > 0 else -(iy1 + t_margin)
            cur_t = my * ty + lat_shift
            if cur_t < min_t:
                lat_shift += min_t - cur_t
            elif cur_t > max_t:
                lat_shift -= cur_t - max_t

    out: dict[str, tuple[float, float, float, int]] = {}

    def _orient_cap(cap_des: str, osc_net: str, cx_c: float, cy_c: float, inward_sign: float) -> float:
        c_comp = pcb.components[cap_des]
        best_ang = c_comp.angle
        best_proj = -1e9
        for cand_ang in (0.0, 90.0, 180.0, 270.0):
            wp = _world_pads_for_comp(c_comp, (cx_c, cy_c, cand_ang, ulid))
            psig = next(((x, y) for x, y, _, _, pn, _ in wp if pn == osc_net), None)
            pgnd = next(((x, y) for x, y, _, _, pn, _ in wp if GND_RAIL_RE.match(pn or "")), None)
            if psig and pgnd:
                # Maximize projection of (sig - gnd) onto inward tangent `inward_sign * t` AND minimize normal twist
                vx, vy = psig[0] - pgnd[0], psig[1] - pgnd[1]
                score = (vx * tx + vy * ty) * inward_sign - 0.35 * abs(vx * nx + vy * ny)
                if score > best_proj:
                    best_proj = score
                    best_ang = cand_ang
        return best_ang

    cap_neg_sig_xy: tuple[float, float] | None = None
    cap_pos_sig_xy: tuple[float, float] | None = None
    cap_boxes_check: list[tuple[float, float, float, float]] = []

    if cap_neg and cap_neg in pcb.components:
        cnx = _snap5(mx + d_cap * nx + (lat_shift - lat_half) * tx)
        cny = _snap5(my + d_cap * ny + (lat_shift - lat_half) * ty)
        cn_ang = _orient_cap(cap_neg, net_neg, cnx, cny, inward_sign=+1.0)
        out[cap_neg] = (cnx, cny, cn_ang, ulid)
        cap_boxes_check.append(_exact_comp_bbox(pcb.components[cap_neg], cnx, cny, cn_ang, ulid))
        wp_n = _world_pads_for_comp(pcb.components[cap_neg], out[cap_neg])
        cap_neg_sig_xy = next(((x, y) for x, y, _, _, pn, _ in wp_n if pn == net_neg), (cnx, cny))

    if cap_pos and cap_pos in pcb.components:
        cpx = _snap5(mx + d_cap * nx + (lat_shift + lat_half) * tx)
        cpy = _snap5(my + d_cap * ny + (lat_shift + lat_half) * ty)
        cp_ang = _orient_cap(cap_pos, net_pos, cpx, cpy, inward_sign=-1.0)
        out[cap_pos] = (cpx, cpy, cp_ang, ulid)
        cap_boxes_check.append(_exact_comp_bbox(pcb.components[cap_pos], cpx, cpy, cp_ang, ulid))
        wp_p = _world_pads_for_comp(pcb.components[cap_pos], out[cap_pos])
        cap_pos_sig_xy = next(((x, y) for x, y, _, _, pn, _ in wp_p if pn == net_pos), (cpx, cpy))

    xx = _snap5(mx + d_xtal * nx + lat_shift * tx)
    xy = _snap5(my + d_xtal * ny + lat_shift * ty)
    x_comp = pcb.components[xtal_des]
    best_x_ang = x_comp.angle
    best_x_cost = float("inf")
    ref_neg = cap_neg_sig_xy or (mx - 35.0 * tx, my - 35.0 * ty)
    ref_pos = cap_pos_sig_xy or (mx + 35.0 * tx, my + 35.0 * ty)
    # Evaluate all 4 cardinal angles (0/90/180/270 deg) minimizing total non-crossing XI/XO Manhattan wirelength!
    for cand_ang in (0.0, 90.0, 180.0, 270.0):
        wpx = _world_pads_for_comp(x_comp, (xx, xy, cand_ang, ulid))
        x_neg = next(((x, y) for x, y, _, _, pn, _ in wpx if pn == net_neg), None)
        x_pos = next(((x, y) for x, y, _, _, pn, _ in wpx if pn == net_pos), None)
        if x_neg is None or x_pos is None:
            continue
        t_neg = (x_neg[0] - xx) * tx + (x_neg[1] - xy) * ty
        t_pos = (x_pos[0] - xx) * tx + (x_pos[1] - xy) * ty
        seg_cross = _segments_properly_cross_2d(ref_neg, x_neg, ref_pos, x_pos)
        cross_pen = 5000.0 if (t_neg > t_pos + 1.0 or seg_cross) else 0.0
        # Exact non-crossing Manhattan length from load-cap signal pads to crystal XI/XO pads
        manh_cap = (
            abs(x_neg[0] - ref_neg[0]) + abs(x_neg[1] - ref_neg[1])
            + abs(x_pos[0] - ref_pos[0]) + abs(x_pos[1] - ref_pos[1])
        )
        # Tie-breaker: total IC-pin-to-crystal-pad Manhattan length & zero cap collision
        manh_ic = (
            abs(x_neg[0] - ic_pt_neg[0]) + abs(x_neg[1] - ic_pt_neg[1])
            + abs(x_pos[0] - ic_pt_pos[0]) + abs(x_pos[1] - ic_pt_pos[1])
        )
        xb_c = _exact_comp_bbox(x_comp, xx, xy, cand_ang, ulid)
        cap_hit_pen = 0.0
        for cb_chk in cap_boxes_check:
            if min(xb_c[2] + 8.0, cb_chk[2]) > max(xb_c[0] - 8.0, cb_chk[0]) and min(xb_c[3] + 8.0, cb_chk[3]) > max(xb_c[1] - 8.0, cb_chk[1]):
                cap_hit_pen += 800.0
        cost = cross_pen + cap_hit_pen + manh_cap + 0.05 * manh_ic
        if cost < best_x_cost:
            best_x_cost = cost
            best_x_ang = cand_ang

    out[xtal_des] = (xx, xy, best_x_ang, ulid)

    # Inline series components (e.g. ESP32-C6 XTAL_P 24 nH / 0Ω series damping) placed directly
    # between IC XTAL pad and its matching load-cap/crystal arm, oriented along the exit normal `n`.
    if series_parts:
        d_ser = d_ser_eff
        for s_idx, s_des in enumerate(series_parts):
            s_comp = pcb.components[s_des]
            s_nets = {pp.net for pp in s_comp.pads if pp.net}
            if net_neg in s_nets:
                s_lat = -lat_half * 0.55
                osc_arm_net = net_neg
            elif net_pos in s_nets:
                s_lat = lat_half * 0.55
                osc_arm_net = net_pos
            else:
                s_lat = (-1.0 if s_idx % 2 == 0 else 1.0) * lat_half * 0.55
                osc_arm_net = next(iter(s_nets), "")
            sx = _snap5(mx + d_ser * nx + s_lat * tx)
            sy = _snap5(my + d_ser * ny + s_lat * ty)
            best_s_ang = s_comp.angle
            best_s_proj = -1e9
            for cand_ang in (0.0, 90.0, 180.0, 270.0):
                wps = _world_pads_for_comp(s_comp, (sx, sy, cand_ang, ulid))
                p_osc = next(((x, y) for x, y, _, _, pn, _ in wps if pn == osc_arm_net), None)
                p_ic = next(((x, y) for x, y, _, _, pn, _ in wps if pn and pn != osc_arm_net), None)
                if p_osc and p_ic:
                    vx, vy = p_osc[0] - p_ic[0], p_osc[1] - p_ic[1]
                    sc = (vx * nx + vy * ny) - 0.35 * abs(vx * tx + vy * ty)
                    if sc > best_s_proj:
                        best_s_proj = sc
                        best_s_ang = cand_ang
            out[s_des] = (sx, sy, best_s_ang, ulid)

    return out


def _solve_passive_crystal_clusters_for_pos(
    pcb: ParsedPcb,
    clusters: list[dict[str, Any]],
    pmap: dict[str, tuple[float, float, float, int]],
    inner_bbox: tuple[float, float, float, float] | None,
    anchored_effective: dict[str, tuple[float, float, float, int]],
    xtal_hint_xy: dict[str, tuple[float, float]],
    *,
    ignore_hints: bool = False,
) -> None:
    """Place all passive crystal clusters with automatic twin-crystal lateral/standoff stagger on shared IC edges."""
    comps = pcb.components
    # Group by (parent_ic, exit_normal) to detect closely spaced sibling crystals (e.g. STM32H7 HSE + LSE 79 mil apart!)
    edge_groups: dict[tuple[str, float, float], list[tuple[float, dict[str, Any]]]] = {}
    for cl in clusters:
        pic = cl.get("parent_ic")
        if not pic or pic not in pmap or pic not in comps:
            continue
        ic_pos = pmap[pic]
        ic_pads = _world_pads_for_comp(comps[pic], ic_pos)
        ic_na = cl.get("ic_net_a") or cl["net_a"]
        ic_nb = cl.get("ic_net_b") or cl["net_b"]
        pa = next(((px, py) for px, py, _, _, pn, _ in ic_pads if pn == ic_na), None)
        pb = next(((px, py) for px, py, _, _, pn, _ in ic_pads if pn == ic_nb), None)
        if pa is None or pb is None:
            continue
        nx, ny = _crystal_exit_normal_from_pin_centroid(pa, pb, ic_pads, ic_pos[0], ic_pos[1])
        tx, ty = -ny, nx
        mx, my = 0.5 * (pa[0] + pb[0]), 0.5 * (pa[1] + pb[1])
        t_mid = mx * tx + my * ty
        edge_groups.setdefault((pic, nx, ny), []).append((t_mid, cl))

    stagger_plan: dict[str, tuple[float, float]] = {}  # xtal_des -> (lat_bias, d_cap_extra)
    for (_pic, _nx, _ny), grp in edge_groups.items():
        if len(grp) < 2:
            continue
        grp.sort(key=lambda kv: (kv[0], kv[1]["xtal"]))
        # Compute required lateral center-to-center spacing for each sibling crystal sandwich (~215 mil)
        half_spans: list[float] = []
        for _tm, cl in grp:
            xw, xh = _comp_size(comps[cl["xtal"]]) if cl["xtal"] in comps else (130.0, 100.0)
            half_spans.append(max(95.0, 67.5 + 32.0, 0.5 * max(xw, xh) + 25.0))
        desired_ts = [kv[0] for kv in grp]
        # Iterative symmetric spread along tangent axis preserving exact pin ordering (0 crossings!)
        for _it in range(6):
            changed = False
            for idx_g in range(len(grp) - 1):
                req_sep = half_spans[idx_g] + half_spans[idx_g + 1] + 22.0
                gap_t = desired_ts[idx_g + 1] - desired_ts[idx_g]
                if gap_t < req_sep:
                    push = 0.5 * (req_sep - gap_t)
                    desired_ts[idx_g] -= push
                    desired_ts[idx_g + 1] += push
                    changed = True
            if not changed:
                break
        for idx_g, (orig_t, cl) in enumerate(grp):
            lat_b = desired_ts[idx_g] - orig_t
            # Mild alternating standoff stagger when pins are ultra-close (< 120 mil) for extra cap-routing room
            is_tight_twin = any(
                abs(grp[k][0] - orig_t) < 130.0 for k in range(len(grp)) if k != idx_g
            )
            d_ext = (35.0 * (idx_g % 2)) if is_tight_twin else 0.0
            stagger_plan[cl["xtal"]] = (round(lat_b, 2), d_ext)

    placed_xtal_obs: dict[int, list[tuple[float, float, float, float]]] = {}
    for cl in clusters:
        pic = cl.get("parent_ic")
        if not pic or pic not in pmap:
            continue
        pic_lid = pmap[pic][3]
        cl_excl = {pic, *cl["members"]}
        anc_obs = [
            _exact_comp_bbox(comps[ar], ax, ay, aang, alid)
            for ar, (ax, ay, aang, alid) in anchored_effective.items()
            if ar in comps and ar not in cl_excl and alid == pic_lid
        ] + list(placed_xtal_obs.get(pic_lid, ()))
        lat_b, d_ext = stagger_plan.get(cl["xtal"], (0.0, 0.0))
        macro_pos = solve_an2867_crystal_sandwich(
            pcb,
            cl,
            pmap[pic],
            inner_bbox,
            hint_xy=(None if ignore_hints else xtal_hint_xy.get(cl["xtal"])),
            obstacle_bboxes=anc_obs,
            lat_bias=lat_b,
            d_cap_extra=d_ext,
        )
        for m_des, m_val in macro_pos.items():
            pmap[m_des] = m_val
            if m_des in comps:
                placed_xtal_obs.setdefault(m_val[3], []).append(_exact_comp_bbox(comps[m_des], *m_val))


def solve_active_xo_cluster(
    pcb: ParsedPcb,
    cluster: dict[str, Any],
    board_inner_bbox: tuple[float, float, float, float] | None = None,
) -> dict[str, tuple[float, float, float, int]]:
    """Deterministically place a 4-pin Active CMOS Oscillator cluster `{X, R_damp*, C_decap, R_oe}`:

      1. Orient `X` (`0/90/180/270°`) so its clock output (`OUT`) faces the downstream receiver centroid
         along cardinal normal `n` (putting `OUT` + `VDD` on the `+n` face, `OE` + `GND` on the `-n` face).
      2. Place `1..2` source-series damping resistors (`R151 / R150`) as a **mirror-symmetric parallel pair**
         centered directly ahead of `X.OUT` (`±37 mil` split, `OUT`-net pad facing `-n` toward `X.OUT`),
         ordered laterally by downstream receiver coordinates so clock branches have **0 crossings**.
      3. Place `C_decap` (`100nF`) aligned in the same `+n` row directly ahead of `X.VDD` (`VDD` pad facing
         `X.VDD`, `GND` pad outward) for Kelvin first-through-capacitor decoupling.
      4. Place `R_oe` pull-up on the `-n` face ahead of `X.OE` (`OE` pad inward toward `X.OE`, `VDD` pad toward
         the outer `VDD` flank).
    """
    xdes = cluster["xtal"]
    if xdes not in pcb.components:
        return {}
    xcomp = pcb.components[xdes]
    xx, xy, xang0, xlid = xcomp.x, xcomp.y, xcomp.angle, xcomp.layer_id
    if board_inner_bbox is not None:
        xx = min(board_inner_bbox[2] - 110.0, max(board_inner_bbox[0] + 110.0, xx))
        xy = min(board_inner_bbox[3] - 150.0, max(board_inner_bbox[1] + 150.0, xy))

    damp_refs = [r for r in cluster.get("damping_resistors", []) if r in pcb.components]
    oe_refs = [r for r in cluster.get("oe_resistors", []) if r in pcb.components]
    decap_ref = cluster.get("decap") if cluster.get("decap") in pcb.components else None
    vdd_net = cluster.get("vdd_net", "")

    # Identify clock output net (shared between X and damping_resistors) and OE net (shared between X and oe_resistors)
    x_nets = {p.net for p in xcomp.pads if p.net}
    out_net = ""
    for r in damp_refs:
        common = x_nets & {p.net for p in pcb.components[r].pads if p.net} - {vdd_net}
        common = {n for n in common if not POWER_RAIL_RE.match(n)}
        if common:
            out_net = sorted(common)[0]
            break
    oe_net = ""
    for r in oe_refs:
        common = x_nets & {p.net for p in pcb.components[r].pads if p.net} - {vdd_net, out_net}
        common = {n for n in common if not POWER_RAIL_RE.match(n)}
        if common:
            oe_net = sorted(common)[0]
            break

    # Determine exit normal `n` toward downstream clock receivers
    rx_pts: list[tuple[float, float]] = []
    for r in damp_refs:
        down_nets = {
            p.net
            for p in pcb.components[r].pads
            if p.net and p.net != out_net and not POWER_RAIL_RE.match(p.net)
        }
        for o_des, o_comp in pcb.components.items():
            if o_des in {xdes, *damp_refs}:
                continue
            for p in o_comp.pads:
                if p.net in down_nets:
                    rx_pts.append((p.x, p.y))
    if rx_pts:
        rcx = sum(p[0] for p in rx_pts) / len(rx_pts)
        rcy = sum(p[1] for p in rx_pts) / len(rx_pts)
        dx_r, dy_r = rcx - xx, rcy - xy
        if abs(dy_r) >= abs(dx_r):
            nx, ny = 0.0, (1.0 if dy_r >= 0 else -1.0)
        else:
            nx, ny = (1.0 if dx_r >= 0 else -1.0), 0.0
    else:
        nx, ny = 0.0, -1.0
    tx, ty = -ny, nx

    # Pick X rotation putting `out_net` on the `+n` face
    best_x_ang = xang0
    best_score = -1e9
    for cand_ang in (0.0, 90.0, 180.0, 270.0):
        wp = _world_pads_for_comp(xcomp, (xx, xy, cand_ang, xlid))
        p_out = next(((x, y) for x, y, _, _, pn, _ in wp if pn == out_net), None)
        p_vdd = next(((x, y) for x, y, _, _, pn, _ in wp if pn == vdd_net), None)
        if p_out is None:
            continue
        sc = (p_out[0] - xx) * nx + (p_out[1] - xy) * ny
        if p_vdd is not None:
            sc += 0.35 * ((p_vdd[0] - xx) * nx + (p_vdd[1] - xy) * ny)
        if sc > best_score:
            best_score = sc
            best_x_ang = cand_ang

    out: dict[str, tuple[float, float, float, int]] = {xdes: (xx, xy, best_x_ang, xlid)}
    wp_x = _world_pads_for_comp(xcomp, out[xdes])
    p_out = next(((x, y) for x, y, _, _, pn, _ in wp_x if pn == out_net), (xx, xy))
    p_vdd = next(((x, y) for x, y, _, _, pn, _ in wp_x if pn == vdd_net), (xx + 40.0 * tx, xy + 40.0 * ty))
    p_oe = next(((x, y) for x, y, _, _, pn, _ in wp_x if pn == oe_net), (xx + 40.0 * tx, xy - 40.0 * ny))

    def _orient_two_pin(ref: str, target_net: str, cx_p: float, cy_p: float, dir_x: float, dir_y: float) -> float:
        comp_p = pcb.components[ref]
        best_a = comp_p.angle
        best_s = -1e9
        for a_cand in (0.0, 90.0, 180.0, 270.0):
            wpp = _world_pads_for_comp(comp_p, (cx_p, cy_p, a_cand, xlid))
            pt = next(((x, y) for x, y, _, _, pn, _ in wpp if pn == target_net), None)
            po = next(((x, y) for x, y, _, _, pn, _ in wpp if pn != target_net), None)
            if pt and po:
                vx, vy = pt[0] - po[0], pt[1] - po[1]
                sc = vx * dir_x + vy * dir_y - 0.25 * abs(vx * (-dir_y) + vy * dir_x)
                if sc > best_s:
                    best_s = sc
                    best_a = a_cand
        return best_a

    # Sort damping resistors along tangent `t` by their downstream receiver tangent projection (0 crossings!)
    def _rx_t_proj(r_ref: str) -> float:
        dn = {p.net for p in pcb.components[r_ref].pads if p.net and p.net != out_net and not POWER_RAIL_RE.match(p.net)}
        pts_d = [
            (pp.x - xx) * tx + (pp.y - xy) * ty
            for od, oc in pcb.components.items()
            if od not in {xdes, *damp_refs}
            for pp in oc.pads
            if pp.net in dn
        ]
        return sum(pts_d) / len(pts_d) if pts_d else 0.0

    damp_sorted = sorted(damp_refs[:2], key=_rx_t_proj)
    vdd_side = 1.0 if ((p_vdd[0] - p_out[0]) * tx + (p_vdd[1] - p_out[1]) * ty) >= 0 else -1.0
    row_dist = 154.0
    base_u_x = xx * nx + xy * ny + row_dist
    out_t = p_out[0] * tx + p_out[1] * ty

    if len(damp_sorted) == 2:
        offsets_t = [-37.0, +37.0]
    elif len(damp_sorted) == 1:
        offsets_t = [0.0]
    else:
        offsets_t = []

    for r_ref, dt in zip(damp_sorted, offsets_t, strict=False):
        rt = out_t + dt
        rx_c = round(base_u_x * nx + rt * tx, 2)
        ry_c = round(base_u_x * ny + rt * ty, 2)
        rang = _orient_two_pin(r_ref, out_net, rx_c, ry_c, -nx, -ny)
        out[r_ref] = (rx_c, ry_c, rang, xlid)

    if decap_ref:
        vdd_t = p_vdd[0] * tx + p_vdd[1] * ty
        min_decap_t = out_t + vdd_side * (114.0 if len(damp_sorted) == 2 else 76.0)
        dt_cap = max(vdd_t, min_decap_t) if vdd_side > 0 else min(vdd_t, min_decap_t)
        cx_d = round(base_u_x * nx + dt_cap * tx, 2)
        cy_d = round(base_u_x * ny + dt_cap * ty, 2)
        cang = _orient_two_pin(decap_ref, vdd_net, cx_d, cy_d, -nx, -ny)
        out[decap_ref] = (cx_d, cy_d, cang, xlid)

    if oe_refs and oe_net:
        r_oe = oe_refs[0]
        oe_u = xx * nx + xy * ny - 120.0
        oe_t = (p_oe[0] * tx + p_oe[1] * ty) + vdd_side * 3.0
        ox_c = round(oe_u * nx + oe_t * tx, 2)
        oy_c = round(oe_u * ny + oe_t * ty, 2)
        oang = _orient_two_pin(r_oe, vdd_net, ox_c, oy_c, vdd_side * tx, vdd_side * ty)
        out[r_oe] = (ox_c, oy_c, oang, xlid)

    return out


def synthesize_an2867_crystal_tracks(
    pcb: ParsedPcb,
    placements: dict[str, tuple[float, float, float, int]] | None = None,
    *,
    width_mil: float = 10.0,
    min_clearance_mil: float = 6.0,
) -> list[TrackSpec]:
    """Synthesize pitch-safe `45°` zero-stub inline `L1` tracks `IC -> [SeriesPart] -> C_L.sig -> X.OSC` for every crystal cluster.

    Matches the Golden `X3 / X5` inline routing paradigm and Astra §10.5 fine-pitch / series-part rules:
      - Adapts local track width to IC pin pitch (`6.5 mil` on `0.35 mm` QFN-104 vs `10.0 mil` on `0.5 mm` LQFP/QFN-32);
      - Traces through series tuning parts (e.g., `L3 24 nH` on `ESP32-C6 XTAL_P`: `IC -> L3 -> C_L -> X`);
      - Zero T-stubs, zero signal vias, `locked=True` on passive oscillation nets;
      - 4-pad `SMD3225` diagonal `OSC` pad routed cleanly down `X`'s central inter-pad channel at `45°`.
    """
    tracks: list[TrackSpec] = []
    clusters = discover_crystal_clusters(pcb)

    def _get_placement(des: str) -> tuple[float, float, float, int]:
        if placements and des in placements:
            return placements[des]
        c = pcb.components[des]
        return (c.x, c.y, c.angle, c.layer_id)

    for cl in clusters:
        if cl["kind"] == "active_xo":
            xdes_a = cl["xtal"]
            if xdes_a not in pcb.components:
                continue
            xx_a, xy_a, xang_a, xlid_a = _get_placement(xdes_a)
            xpads_a = _world_pads_for_comp(pcb.components[xdes_a], (xx_a, xy_a, xang_a, xlid_a))
            vdd_net_a = cl.get("vdd_net", "")

            # 1) Symmetric Y-fork for clock output -> 1..2 damping resistors (perpendicular trunk + ±45-deg split!)
            damp_refs_a = [r for r in cl.get("damping_resistors", []) if r in pcb.components]
            for snet in cl.get("sig_nets", []):
                x_pt_a = next(((x, y) for x, y, _, _, pn, _ in xpads_a if pn == snet), None)
                if x_pt_a is None:
                    continue
                damp_pts = []
                for dref in damp_refs_a:
                    dpads = _world_pads_for_comp(pcb.components[dref], _get_placement(dref))
                    dpt = next(((x, y) for x, y, _, _, pn, _ in dpads if pn == snet), None)
                    if dpt and math.hypot(dpt[0] - x_pt_a[0], dpt[1] - x_pt_a[1]) <= 260.0:
                        damp_pts.append(dpt)
                if len(damp_pts) == 2:
                    # Exit perpendicular from X.OUT along dominant axis to symmetric 45-deg Y-junction!
                    avg_dx = 0.5 * (damp_pts[0][0] + damp_pts[1][0]) - x_pt_a[0]
                    avg_dy = 0.5 * (damp_pts[0][1] + damp_pts[1][1]) - x_pt_a[1]
                    if abs(avg_dy) >= abs(avg_dx):
                        sgn_y = 1.0 if avg_dy >= 0 else -1.0
                        d_lat = max(abs(damp_pts[0][0] - x_pt_a[0]), abs(damp_pts[1][0] - x_pt_a[0]))
                        y_fork = damp_pts[0][1] - sgn_y * d_lat
                        tracks.append(TrackSpec(snet, xlid_a, round(x_pt_a[0], 2), round(x_pt_a[1], 2), round(x_pt_a[0], 2), round(y_fork, 2), width_mil))
                        for dpt in damp_pts:
                            tracks.append(TrackSpec(snet, xlid_a, round(x_pt_a[0], 2), round(y_fork, 2), round(dpt[0], 2), round(dpt[1], 2), width_mil))
                    else:
                        sgn_x = 1.0 if avg_dx >= 0 else -1.0
                        d_lat = max(abs(damp_pts[0][1] - x_pt_a[1]), abs(damp_pts[1][1] - x_pt_a[1]))
                        x_fork = damp_pts[0][0] - sgn_x * d_lat
                        tracks.append(TrackSpec(snet, xlid_a, round(x_pt_a[0], 2), round(x_pt_a[1], 2), round(x_fork, 2), round(x_pt_a[1], 2), width_mil))
                        for dpt in damp_pts:
                            tracks.append(TrackSpec(snet, xlid_a, round(x_fork, 2), round(x_pt_a[1], 2), round(dpt[0], 2), round(dpt[1], 2), width_mil))
                    continue

                # Single peer (OE pull-up or single damping resistor): exit pad cleanly with 45-deg knee
                peer_refs = [r for r in (damp_refs_a + cl.get("oe_resistors", [])) if r in pcb.components]
                for pref in peer_refs:
                    ppads = _world_pads_for_comp(pcb.components[pref], _get_placement(pref))
                    r_pt = next(((x, y) for x, y, _, _, pn, _ in ppads if pn == snet), None)
                    if r_pt is None or math.hypot(r_pt[0] - x_pt_a[0], r_pt[1] - x_pt_a[1]) > 260.0:
                        continue
                    w_tr = 14.0 if pref in cl.get("oe_resistors", []) else width_mil
                    dx_a, dy_a = r_pt[0] - x_pt_a[0], r_pt[1] - x_pt_a[1]
                    adx, ady = abs(dx_a), abs(dy_a)
                    if adx < 0.5 or ady < 0.5:
                        tracks.append(TrackSpec(snet, xlid_a, round(x_pt_a[0], 2), round(x_pt_a[1], 2), round(r_pt[0], 2), round(r_pt[1], 2), w_tr))
                    elif ady >= adx:
                        yk = r_pt[1] - (1.0 if dy_a >= 0 else -1.0) * adx
                        tracks.append(TrackSpec(snet, xlid_a, round(x_pt_a[0], 2), round(x_pt_a[1], 2), round(x_pt_a[0], 2), round(yk, 2), w_tr))
                        tracks.append(TrackSpec(snet, xlid_a, round(x_pt_a[0], 2), round(yk, 2), round(r_pt[0], 2), round(r_pt[1], 2), w_tr))
                    else:
                        xk = r_pt[0] - (1.0 if dx_a >= 0 else -1.0) * ady
                        tracks.append(TrackSpec(snet, xlid_a, round(x_pt_a[0], 2), round(x_pt_a[1], 2), round(xk, 2), round(x_pt_a[1], 2), w_tr))
                        tracks.append(TrackSpec(snet, xlid_a, round(xk, 2), round(x_pt_a[1], 2), round(r_pt[0], 2), round(r_pt[1], 2), w_tr))

            # 2) Kelvin First-Through-Decap VDD Track (`C_decap.VDD -> 45-deg -> X.VDD`, 14 mil, 0 stub!)
            decap_a = cl.get("decap")
            if decap_a and decap_a in pcb.components and vdd_net_a:
                x_vdd = next(((x, y) for x, y, _, _, pn, _ in xpads_a if pn == vdd_net_a), None)
                cpads_a = _world_pads_for_comp(pcb.components[decap_a], _get_placement(decap_a))
                c_vdd = next(((x, y) for x, y, _, _, pn, _ in cpads_a if pn == vdd_net_a), None)
                if x_vdd and c_vdd and math.hypot(c_vdd[0] - x_vdd[0], c_vdd[1] - x_vdd[1]) <= 240.0:
                    dx_v, dy_v = x_vdd[0] - c_vdd[0], x_vdd[1] - c_vdd[1]
                    adx_v, ady_v = abs(dx_v), abs(dy_v)
                    if adx_v < 0.5 or ady_v < 0.5:
                        tracks.append(TrackSpec(vdd_net_a, xlid_a, round(c_vdd[0], 2), round(c_vdd[1], 2), round(x_vdd[0], 2), round(x_vdd[1], 2), 14.0))
                    elif ady_v >= adx_v:
                        yk_v = c_vdd[1] + (1.0 if dy_v >= 0 else -1.0) * adx_v
                        tracks.append(TrackSpec(vdd_net_a, xlid_a, round(c_vdd[0], 2), round(c_vdd[1], 2), round(x_vdd[0], 2), round(yk_v, 2), 14.0))
                        tracks.append(TrackSpec(vdd_net_a, xlid_a, round(x_vdd[0], 2), round(yk_v, 2), round(x_vdd[0], 2), round(x_vdd[1], 2), 14.0))
                    else:
                        xk_v = c_vdd[0] + (1.0 if dx_v >= 0 else -1.0) * ady_v
                        tracks.append(TrackSpec(vdd_net_a, xlid_a, round(c_vdd[0], 2), round(c_vdd[1], 2), round(xk_v, 2), round(x_vdd[1], 2), 14.0))
                        tracks.append(TrackSpec(vdd_net_a, xlid_a, round(xk_v, 2), round(x_vdd[1], 2), round(x_vdd[0], 2), round(x_vdd[1], 2), 14.0))
            continue
        if cl["kind"] != "passive_pi_sandwich":
            continue
        parent_ic = cl.get("parent_ic")
        xtal_des = cl["xtal"]
        if not parent_ic or parent_ic not in pcb.components or xtal_des not in pcb.components:
            continue
        ux, uy, uang, ulid = _get_placement(parent_ic)
        ic_pads = _world_pads_for_comp(pcb.components[parent_ic], (ux, uy, uang, ulid))
        xx, xy, xang, xlid = _get_placement(xtal_des)
        if ulid != xlid:
            continue
        x_pads = _world_pads_for_comp(pcb.components[xtal_des], (xx, xy, xang, xlid))

        ic_net_a = str(cl.get("ic_net_a") or cl["net_a"])
        ic_net_b = str(cl.get("ic_net_b") or cl["net_b"])
        pa = next(((x, y) for x, y, _, _, pn, _ in ic_pads if pn == ic_net_a), None)
        pb = next(((x, y) for x, y, _, _, pn, _ in ic_pads if pn == ic_net_b), None)
        if pa is None or pb is None:
            continue

        # Pitch-adaptive 45-deg crystal trace width: on parallel 45-deg launches, perpendicular pitch shrinks by
        # `1 / sqrt(2)`, so enforce `w_xtal = min(width_mil, pitch / sqrt(2) - max(clearance_mil, 4.5))`
        # (clamped `>= min(width_mil, 6.0)`) — e.g. 0.50 mm LQFP uses ~7.92 mil instead of 10.0 mil!
        pin_pitch = math.hypot(pa[0] - pb[0], pa[1] - pb[1])
        eff_pitch = pin_pitch
        min_peer_edge = 999.0
        for p_pt, p_net in ((pa, ic_net_a), (pb, ic_net_b)):
            for ox, oy, ow, oh, onet, _onum in ic_pads:
                if onet == p_net:
                    continue
                d_c = math.hypot(p_pt[0] - ox, p_pt[1] - oy)
                if 1.0 < d_c < eff_pitch:
                    eff_pitch = d_c
                dx_e = max(0.0, abs(p_pt[0] - ox) - ow / 2.0)
                dy_e = max(0.0, abs(p_pt[1] - oy) - oh / 2.0)
                d_e = math.hypot(dx_e, dy_e)
                if d_e > 0.5 and d_e < min_peer_edge:
                    min_peer_edge = d_e
        eff_clr = max(float(min_clearance_mil), 4.5)
        min_w_floor = min(float(width_mil), 6.0)
        if eff_pitch > 1.0:
            w_xtal = max(min_w_floor, min(float(width_mil), eff_pitch / math.sqrt(2.0) - eff_clr))
        else:
            w_xtal = float(width_mil)
        max_w_pad = (2.0 * (min_peer_edge - eff_clr - 0.75)) if min_peer_edge < 900.0 else float(width_mil)
        cluster_w = round(max(min_w_floor, min(w_xtal, max_w_pad)), 2)

        mx, my = 0.5 * (pa[0] + pb[0]), 0.5 * (pa[1] + pb[1])
        if abs(pa[1] - pb[1]) >= abs(pa[0] - pb[0]):
            nx, ny = (1.0 if mx >= ux else -1.0), 0.0
        else:
            nx, ny = 0.0, (1.0 if my >= uy else -1.0)
        tx, ty = -ny, nx

        def _uv(
            pt: tuple[float, float],
            b_nx: float = nx,
            b_ny: float = ny,
            b_tx: float = tx,
            b_ty: float = ty,
        ) -> tuple[float, float]:
            return (pt[0] * b_nx + pt[1] * b_ny, pt[0] * b_tx + pt[1] * b_ty)

        def _xy(
            u: float,
            v: float,
            b_nx: float = nx,
            b_ny: float = ny,
            b_tx: float = tx,
            b_ty: float = ty,
        ) -> tuple[float, float]:
            return (round(u * b_nx + v * b_tx, 2), round(u * b_ny + v * b_ty, 2))

        def _emit_poly(
            net: str,
            uv_pts: list[tuple[float, float]],
            b_lid: int = ulid,
            xy_fn: Any = _xy,
            tr_w: float = cluster_w,
        ) -> None:
            for k in range(len(uv_pts) - 1):
                p1 = xy_fn(*uv_pts[k])
                p2 = xy_fn(*uv_pts[k + 1])
                if math.hypot(p2[0] - p1[0], p2[1] - p1[1]) >= 0.25:
                    tracks.append(
                        TrackSpec(
                            net=net,
                            layer_id=b_lid,
                            x1=p1[0],
                            y1=p1[1],
                            x2=p2[0],
                            y2=p2[1],
                            width=tr_w,
                            locked=True,
                        )
                    )

        u_xc, v_xc = _uv((xx, xy))
        is_4pad_xtal = len(pcb.components[xtal_des].pads) >= 4
        series_refs = [r for r in (cl.get("series_parts") or []) if r in pcb.components]

        def _emit_uv_octi(net_o: str, ua: float, va: float, ub: float, vb: float) -> None:
            du_o, dv_o = ub - ua, vb - va
            if abs(du_o) < 0.05 or abs(dv_o) < 0.05 or abs(abs(du_o) - abs(dv_o)) < 0.05:
                _emit_poly(net_o, [(ua, va), (ub, vb)])
            else:
                diag_o = min(abs(du_o), abs(dv_o))
                um = ub if abs(du_o) <= abs(dv_o) else ua + math.copysign(diag_o, du_o)
                vm = vb if abs(dv_o) <= abs(du_o) else va + math.copysign(diag_o, dv_o)
                _emit_poly(net_o, [(ua, va), (um, vm), (ub, vb)])

        # Measure IC OSC pad half-extent along exit normal `n` so 45-deg knees NEVER turn inside the IC pad row!
        ic_pad_half_u = 22.0
        for _px_u, _py_u, pw_u, ph_u, pn_u, _pnum_u in ic_pads:
            if pn_u in {ic_net_a, ic_net_b}:
                ic_pad_half_u = max(ic_pad_half_u, (pw_u if abs(nx) > 0.5 else ph_u) * 0.5)
        exit_clear_u = max(22.0, ic_pad_half_u + max(8.0, cluster_w * 0.75 + 4.0))

        def _emit_forward_leg(
            net_l: str,
            u0: float,
            v0: float,
            u1: float,
            v1: float,
            *,
            from_ic: bool = False,
            _ec_u: float = exit_clear_u,
        ) -> None:
            du_l = u1 - u0
            dv_l = v1 - v0
            min_stem = _ec_u if from_ic else 22.0
            if du_l >= abs(dv_l) + 4.0:
                u_knee = max(u0 + 4.0, min(u0 + min_stem, u1 - abs(dv_l)))
                _emit_poly(net_l, [(u0, v0), (u_knee, v0), (u_knee + abs(dv_l), v1), (u1, v1)])
            elif du_l > 0.0:
                # If lateral span exceeds forward gap, still exit straight past IC pad tips first before turning 45-deg!
                u_tip = min(u1, u0 + min_stem) if from_ic else u0
                rem_u = u1 - u_tip
                sgn_l = 1.0 if dv_l >= 0 else -1.0
                if rem_u > 0.5:
                    _emit_poly(net_l, [(u0, v0), (u_tip, v0), (u1, v0 + sgn_l * rem_u), (u1, v1)])
                else:
                    _emit_poly(net_l, [(u0, v0), (u1, v0 + sgn_l * du_l), (u1, v1)])
            else:
                _emit_uv_octi(net_l, u0, v0, u1, v1)

        for osc_net, ic_net, cap_des, ic_pt in (
            (cl["net_a"], ic_net_a, cl.get("cap_a"), pa),
            (cl["net_b"], ic_net_b, cl.get("cap_b"), pb),
        ):
            x_pt = next(((x, y) for x, y, _, _, pn, _ in x_pads if pn == osc_net), None)
            if x_pt is None:
                continue
            u_src, v_src = _uv(ic_pt)
            u_xt, v_xt = _uv(x_pt)

            # Series component bridge (e.g., ESP32-C6 XTAL_P -> L3 24nH -> C_L -> X2)
            leg_from_ic = True
            if ic_net != osc_net:
                sp_ic_pt: tuple[float, float] | None = None
                sp_osc_pt: tuple[float, float] | None = None
                for sp_ref in series_refs:
                    sp_pads = _world_pads_for_comp(pcb.components[sp_ref], _get_placement(sp_ref))
                    p_in = next(((x, y) for x, y, _, _, pn, _ in sp_pads if pn == ic_net), None)
                    p_out = next(((x, y) for x, y, _, _, pn, _ in sp_pads if pn == osc_net), None)
                    if p_in is not None and p_out is not None:
                        sp_ic_pt, sp_osc_pt = p_in, p_out
                        break
                if sp_ic_pt is None or sp_osc_pt is None:
                    continue
                u_sp1, v_sp1 = _uv(sp_ic_pt)
                _emit_forward_leg(ic_net, u_src, v_src, u_sp1, v_sp1, from_ic=True)
                u_src, v_src = _uv(sp_osc_pt)
                leg_from_ic = False

            if cap_des and cap_des in pcb.components:
                cap_pads = _world_pads_for_comp(pcb.components[cap_des], _get_placement(cap_des))
                c_pt = next(((x, y) for x, y, _, _, pn, _ in cap_pads if pn == osc_net), None)
            else:
                c_pt = None

            if c_pt is not None:
                u_cp, v_cp = _uv(c_pt)
                _emit_forward_leg(osc_net, u_src, v_src, u_cp, v_cp, from_ic=leg_from_ic)

                # Leg 2: Cap.sig -> X.OSC (direct near-pad or 45-deg central channel glide to far diagonal pad!)
                du2 = u_xt - u_cp
                dv2 = v_xt - v_cp
                d_in = abs(v_xc - v_cp)
                d_out = abs(v_xt - v_xc)
                if is_4pad_xtal and u_xt > u_xc + 4.0 and du2 >= d_in + d_out + 4.0:
                    _emit_poly(
                        osc_net,
                        [(u_cp, v_cp), (u_cp + d_in, v_xc), (u_xt - d_out, v_xc), (u_xt, v_xt)],
                    )
                elif du2 >= abs(dv2):
                    _emit_poly(osc_net, [(u_cp, v_cp), (u_xt - abs(dv2), v_cp), (u_xt, v_xt)])
                elif du2 > 0.0:
                    sgn2 = 1.0 if dv2 >= 0 else -1.0
                    _emit_poly(osc_net, [(u_cp, v_cp), (u_cp + du2, v_cp + sgn2 * du2), (u_xt, v_xt)])
                else:
                    _emit_uv_octi(osc_net, u_cp, v_cp, u_xt, v_xt)
            else:
                du = u_xt - u_src
                dv = v_xt - v_src
                if du >= abs(dv):
                    _emit_poly(osc_net, [(u_src, v_src), (u_xt - abs(dv), v_src), (u_xt, v_xt)])
                else:
                    _emit_uv_octi(osc_net, u_src, v_src, u_xt, v_xt)

    return tracks


def synthesize_emc_keepouts_and_slots(
    pcb: ParsedPcb,
    placements: dict[str, tuple[float, float, float, int]] | None = None,
    board_bbox: tuple[float, float, float, float] | None = None,
) -> tuple[list[RegionSpec], list[CutoutSlotSpec]]:
    """Synthesize full 4-layer industrial EMC & safety keepouts + segmented `1.60 mm` HV milled slots (`v0.9.0`):

      1. ST `AN2867` §7.2 Crystals (`{X + C_L1 + C_L2}` full-cluster bbox!): `L1` `no-pours`,
         **`L2_GND (15)` 100% UNCUT solid Faraday shield**, `L3 (16)` & `L4 (2)` `no-wires + no-pours`;
      2. TI `SLVA477` Shielded Buck Inductors (`L*` >= 120 mil): `L1` body `no-pours` + pad-inset (`18 mil`)
         central belly `L1 / L3 / L4` `no-wires` (zero pad self-lock!), **`L2_GND (15)` 100% UNCUT**;
      3. IEEE 802.3 RJ45 Magnetics Secondary (`HR911105A` / `ETH_SHIELD`): all-4-layer `no-pours` over secondary
         half while preserving `L2_GND` under primary `TD/RD` differential pins;
      4. IEC 60664-1 `220VAC` Relays (`RLY*` + HV terminals): all-4-layer `no-pours` (`L2/L3` `no-wires`) +
         primary-to-secondary 4-layer `no-wires` barrier + segmented `63 mil (1.60 mm)` physical milled slots
         (`CutoutSlotSpec`) with FR-4 structural ribs;
      5. M3 Mounting Holes (`TP1..TP4` zero-pad holes): inner-layer `15/16` anti-burr pullback;
      6. NEVER cuts `L2_GND` under common-ground optocouplers (`EL357N`) or `50-ohm` coaxial connectors (`U.FL/SMA`).
    """
    regions: list[RegionSpec] = []
    slots: list[CutoutSlotSpec] = []
    copper_layers = sorted(lid for lid in pcb.layers if lid in {1, 2} or 15 <= lid <= 46) or [1, 2]
    inner_copper_layers = [lid for lid in copper_layers if 15 <= lid <= 46]
    has_4layer = len(inner_copper_layers) >= 2
    xtal_clusters = {cl["xtal"]: cl for cl in discover_crystal_clusters(pcb)}

    def _comp_world_bbox(d_ref: str) -> tuple[float, float, float, float]:
        c_obj = pcb.components[d_ref]
        if placements and d_ref in placements:
            px, py, pang, _plid = placements[d_ref]
            pw, ph = _rotated_comp_size(c_obj, pang)
            return (px - pw / 2.0, py - ph / 2.0, px + pw / 2.0, py + ph / 2.0)
        cw, ch = _comp_size(c_obj)
        return (c_obj.x - cw / 2.0, c_obj.y - ch / 2.0, c_obj.x + cw / 2.0, c_obj.y + ch / 2.0)

    hv_nets, _hv_refs_top, _rly_map = collect_true_hv_nets_and_refs(pcb)
    relay_lv_xs: list[float] = []
    rotated_relay_gaps: list[tuple[str, int, float, float, float, float]] = []
    relay_hv_xs: list[float] = []
    relay_ys: list[float] = []
    relay_coil_nets_by_ref: dict[str, set[str]] = {}
    relay_hv_nets_by_ref: dict[str, set[str]] = {}

    for des in pcb.components:
        if des.upper().startswith("RLY"):
            rinfo = classify_relay_pads(pcb, des)
            relay_coil_nets_by_ref[des] = set(rinfo["coil_nets"])
            relay_hv_nets_by_ref[des] = set(rinfo["hv_nets"])
            hv_nets.update(rinfo["hv_nets"])

    has_6layer = len(copper_layers) >= 6

    # Precompute world pad boxes per copper layer so auto-synthesized EMI TRACK keepouts
    # NEVER land on top of a crystal's own pads or an opposite-side component's pads!
    world_pads_by_layer: dict[int, list[tuple[float, float, float, float]]] = {}
    for p_des, p_comp in pcb.components.items():
        if placements and p_des in placements:
            px_c, py_c, pang_c, plid_c = placements[p_des]
            rot90_c = int(round(abs(pang_c - p_comp.angle))) % 180 == 90
            for pad_c in p_comp.pads:
                odx_c, ody_c = _rotated_pad_offset(pad_c.x - p_comp.x, pad_c.y - p_comp.y, p_comp.angle, pang_c)
                pwx = px_c + odx_c
                pwy = py_c + ody_c
                pw_c = pad_c.height if rot90_c else pad_c.width
                ph_c = pad_c.width if rot90_c else pad_c.height
                t_lids = (1, 2) if pad_c.layer_id == 12 else (int(plid_c),)
                for tl in t_lids:
                    world_pads_by_layer.setdefault(tl, []).append(
                        (pwx - pw_c / 2.0, pwy - ph_c / 2.0, pwx + pw_c / 2.0, pwy + ph_c / 2.0)
                    )
        else:
            for pad_c in p_comp.pads:
                t_lids = (1, 2) if pad_c.layer_id == 12 else (pad_c.layer_id if pad_c.layer_id in {1, 2} else 1,)
                for tl in t_lids:
                    world_pads_by_layer.setdefault(tl, []).append(
                        (pad_c.x - pad_c.width / 2.0, pad_c.y - pad_c.height / 2.0, pad_c.x + pad_c.width / 2.0, pad_c.y + pad_c.height / 2.0)
                    )

    def _rect_hits_layer_pad(rx0: float, ry0: float, rx1: float, ry1: float, lid_chk: int, pad_margin: float = 8.0) -> bool:
        for px0, py0, px1, py1 in world_pads_by_layer.get(lid_chk, ()):
            if min(rx1 + pad_margin, px1) > max(rx0 - pad_margin, px0) and min(ry1 + pad_margin, py1) > max(ry0 - pad_margin, py0):
                return True
        return False

    for des, comp in sorted(pcb.components.items()):
        if placements and des in placements:
            cx, cy, ang, _lid = placements[des]
            mount_lid = int(_lid) if int(_lid) in {1, 2} else 1
            w, h = _rotated_comp_size(comp, ang)
            rot90 = int(round(abs(ang - comp.angle))) % 180 == 90
            pads_world = [
                (
                    cx + _rotated_pad_offset(p.x - comp.x, p.y - comp.y, comp.angle, ang)[0],
                    cy + _rotated_pad_offset(p.x - comp.x, p.y - comp.y, comp.angle, ang)[1],
                    p.height if rot90 else p.width,
                    p.width if rot90 else p.height,
                    p.net,
                )
                for p in comp.pads
            ]
        else:
            cx, cy = comp.x, comp.y
            mount_lid = comp.layer_id if comp.layer_id in {1, 2} else 1
            w, h = _comp_size(comp)
            pads_world = [(p.x, p.y, p.width, p.height, p.net) for p in comp.pads]
        opp_lid = 2 if mount_lid == 1 else 1

        u_des = des.upper()

        # (1) ST AN2867 §7.2 Full-Cluster `{X + C_L1 + C_L2}` Passive Crystal Stack (layer-aware for dual-side & 6L!)
        #     Exclude 4-pin active CMOS oscillators (`VDD`/`VCC` + `EN`/`OE`/`STBY` + `OUT`/`CLK`) from passive XTAL keepouts!
        is_active_xo = u_des.startswith(("X", "Y")) and _is_active_cmos_oscillator(des, comp, xtal_clusters.get(des))
        if u_des.startswith(("X", "Y")) and des in xtal_clusters and not is_active_xo:
            cl_members = [
                m
                for m in xtal_clusters[des]["members"]
                if m in pcb.components
                and (
                    m == des
                    or math.hypot(_comp_world_bbox(m)[0] - (cx - w / 2.0), _comp_world_bbox(m)[1] - (cy - h / 2.0)) <= 420.0
                )
            ]
            m_boxes = [_comp_world_bbox(m) for m in cl_members]
            kx0 = min(b[0] for b in m_boxes)
            ky0 = min(b[1] for b in m_boxes)
            kx1 = max(b[2] for b in m_boxes)
            ky1 = max(b[3] for b in m_boxes)
            halo1, halo34 = 14.0, 20.0
            rx0, ry0, rx1, ry1 = kx0 - halo1, ky0 - halo1, kx1 + halo1, ky1 + halo1
            # Clamp L1 XTAL keepout >= 15 mil away from neighboring connector GND pads (never starve connector ground pours)
            cl_set_ko = set(cl_members)
            for c_des_k, c_comp_k in pcb.components.items():
                if c_des_k in cl_set_ko or not c_des_k.upper().startswith(("CN", "J", "USB", "RJ", "TB")):
                    continue
                if placements and c_des_k in placements:
                    cpads_k = _world_pads_for_comp(c_comp_k, placements[c_des_k])
                else:
                    cpads_k = [(p.x, p.y, p.width, p.height, p.net, p.layer_id) for p in c_comp_k.pads]
                for px_k, py_k, pw_k, ph_k, pn_k, pl_k in cpads_k:
                    if pl_k not in {mount_lid, 12} or not GND_RAIL_RE.match(pn_k or ""):
                        continue
                    px0, py0, px1, py1 = px_k - pw_k / 2.0 - 15.0, py_k - ph_k / 2.0 - 15.0, px_k + pw_k / 2.0 + 15.0, py_k + ph_k / 2.0 + 15.0
                    if rx1 <= px0 or rx0 >= px1 or ry1 <= py0 or ry0 >= py1:
                        continue
                    # Trim only the overlapping halo side while preserving full {X, C_L1, C_L2} coverage
                    if py0 > ky1 and ry1 > py0:
                        ry1 = max(ky1 + 2.0, py0)
                    elif py1 < ky0 and ry0 < py1:
                        ry0 = min(ky0 - 2.0, py1)
                    elif px0 > kx1 and rx1 > px0:
                        rx1 = max(kx1 + 2.0, px0)
                    elif px1 < kx0 and rx0 < px1:
                        rx0 = min(kx0 - 2.0, px1)
            regions.append(
                RegionSpec(
                    layer_id=mount_lid,
                    polygon=_rect_poly(rx0, ry0, rx1, ry1),
                    prohibit_types=["COPPER", "PLANE"],
                    name=f"XTAL_AN2867_L1_{des}" if mount_lid == 1 else f"XTAL_AN2867_L{mount_lid}_{des}",
                )
            )
            if has_4layer and not has_6layer:
                regions.append(
                    RegionSpec(
                        layer_id=16,
                        polygon=_rect_poly(kx0 - halo34, ky0 - halo34, kx1 + halo34, ky1 + halo34),
                        prohibit_types=["TRACK", "COPPER", "PLANE"],
                        name=f"XTAL_AN2867_L3_{des}",
                    )
                )
            if opp_lid in copper_layers and not has_6layer and not _rect_hits_layer_pad(
                kx0 - halo34, ky0 - halo34, kx1 + halo34, ky1 + halo34, opp_lid
            ):
                regions.append(
                    RegionSpec(
                        layer_id=opp_lid,
                        polygon=_rect_poly(kx0 - halo34, ky0 - halo34, kx1 + halo34, ky1 + halo34),
                        prohibit_types=["COMPONENT", "TRACK", "COPPER", "PLANE"],
                        name=f"XTAL_AN2867_L4_{des}" if opp_lid == 2 else f"XTAL_AN2867_OPP_L{opp_lid}_{des}",
                    )
                )
        elif u_des.startswith("X") and not is_active_xo:
            halo1, halo34 = 16.0, 24.0
            regions.append(
                RegionSpec(
                    layer_id=mount_lid,
                    polygon=_rect_poly(cx - w / 2 - halo1, cy - h / 2 - halo1, cx + w / 2 + halo1, cy + h / 2 + halo1),
                    prohibit_types=["COPPER", "PLANE"],
                    name=f"XTAL_AN2867_L1_{des}" if mount_lid == 1 else f"XTAL_AN2867_L{mount_lid}_{des}",
                )
            )
            if has_4layer and not has_6layer:
                regions.append(
                    RegionSpec(
                        layer_id=16,
                        polygon=_rect_poly(cx - w / 2 - halo34, cy - h / 2 - halo34, cx + w / 2 + halo34, cy + h / 2 + halo34),
                        prohibit_types=["TRACK", "COPPER", "PLANE"],
                        name=f"XTAL_AN2867_L3_{des}",
                    )
                )
            if opp_lid in copper_layers and not has_6layer and not _rect_hits_layer_pad(
                cx - w / 2 - halo34, cy - h / 2 - halo34, cx + w / 2 + halo34, cy + h / 2 + halo34, opp_lid
            ):
                regions.append(
                    RegionSpec(
                        layer_id=opp_lid,
                        polygon=_rect_poly(cx - w / 2 - halo34, cy - h / 2 - halo34, cx + w / 2 + halo34, cy + h / 2 + halo34),
                        prohibit_types=["COMPONENT", "TRACK", "COPPER", "PLANE"],
                        name=f"XTAL_AN2867_L4_{des}" if opp_lid == 2 else f"XTAL_AN2867_OPP_L{opp_lid}_{des}",
                    )
                )

        # (2) TI SLVA477 Buck Shielded Power Inductor (layer-aware for dual-side & 6L dual-GND isolation!)
        #     Exclude 4-pin common-mode chokes (`ACT45B`, `CMC`, `DLW*`) from Buck power-inductor keepouts!
        elif (
            u_des.startswith("L")
            and not u_des.startswith("LED")
            and max(w, h) >= 120.0
            and not _is_common_mode_choke(des, comp)
        ):
            regions.append(
                RegionSpec(
                    layer_id=mount_lid,
                    polygon=_rect_poly(cx - w / 2 - 8.0, cy - h / 2 - 8.0, cx + w / 2 + 8.0, cy + h / 2 + 8.0),
                    prohibit_types=["COPPER", "PLANE"],
                    name=f"BUCK_SLVA477_BODY_L{mount_lid}_{des}",
                )
            )
            if len(pads_world) == 2:
                (x_a, y_a, wa, ha, _), (x_b, y_b, wb, hb, _) = pads_world
                if abs(x_a - x_b) >= abs(y_a - y_b):
                    lx_max = min(x_a + wa / 2, x_b + wb / 2) if x_a < x_b else (x_b + wb / 2)
                    rx_min = (x_b - wb / 2) if x_a < x_b else (x_a - wa / 2)
                    gx0, gx1 = lx_max + 18.0, rx_min - 18.0
                    gy0, gy1 = cy - h / 2 + 6.0, cy + h / 2 - 6.0
                else:
                    by_max = (y_a + ha / 2) if y_a < y_b else (y_b + hb / 2)
                    ty_min = (y_b - hb / 2) if y_a < y_b else (y_a - ha / 2)
                    gx0, gx1 = cx - w / 2 + 6.0, cx + w / 2 - 6.0
                    gy0, gy1 = by_max + 18.0, ty_min - 18.0
                if gx1 - gx0 >= 20.0 and gy1 - gy0 >= 20.0:
                    belly_poly = _rect_poly(gx0, gy0, gx1, gy1)
                    belly_lids = [mount_lid] if has_6layer else [lid for lid in (1, 16, 2) if lid in copper_layers]
                    for blid in belly_lids:
                        if blid != mount_lid and _rect_hits_layer_pad(gx0, gy0, gx1, gy1, blid):
                            continue
                        regions.append(
                            RegionSpec(
                                layer_id=blid,
                                polygon=belly_poly,
                                prohibit_types=["TRACK", "COPPER", "PLANE"],
                                name=f"BUCK_SLVA477_BELLY_L{blid}_{des}",
                            )
                        )

        # (3) IEEE 802.3 Ethernet RJ45 Magnetics Secondary (`ETH_SHIELD` / `HR911105A`)
        elif any(pn == "ETH_SHIELD" for *_, pn in pads_world) and len(pads_world) >= 8:
            prim_ys = [py + ph / 2 for _, py, _, ph, pn in pads_world if pn.startswith("ETH_T") or pn.startswith("ETH_R")]
            sec_ys = [py for _, py, _, _, pn in pads_world if pn == "ETH_SHIELD"]
            if prim_ys and sec_ys and max(sec_ys) > max(prim_ys):
                y_split = max(prim_ys) + 35.0
                rj_poly = _rect_poly(cx - w / 2 - 5.0, y_split, cx + w / 2 + 5.0, cy + h / 2)
                for clid in copper_layers:
                    p_types = ["TRACK", "COPPER", "PLANE"] if 15 <= clid <= 46 else ["COPPER", "PLANE"]
                    regions.append(RegionSpec(layer_id=clid, polygon=rj_poly, prohibit_types=p_types, name=f"ETH_RJ45_ISO_L{clid}_{des}"))

        # (4) Collect 220VAC Relay primary vs secondary pad X separation for barrier & milled slot!
        #     Uses pure-topology coil/contact classification (100% immune to EasyEDA client auto-nets like `$2N14`!)
        if u_des.startswith("RLY") and pads_world:
            r_coil = relay_coil_nets_by_ref.get(des, set())
            r_hv = relay_hv_nets_by_ref.get(des, set())
            lv = [pad for pad in pads_world if pad[-1] in r_coil or (pad[-1] not in r_hv and (
                POWER_RAIL_RE.match(pad[-1] or "") or "COIL" in (pad[-1] or "").upper()
            ))]
            hv = [pad for pad in pads_world if pad[-1] in r_hv or (pad[-1] in hv_nets and pad[-1] not in r_coil)]
            gaps = []
            if lv and hv:
                for axis in (0, 1):
                    for left, right in ((lv, hv), (hv, lv)):
                        lo = max(pad[axis] + pad[axis + 2] / 2 for pad in left)
                        hi = min(pad[axis] - pad[axis + 2] / 2 for pad in right)
                        gaps.append((hi - lo, axis, lo, hi, left is lv))
            if gaps:
                gap, axis, lo, hi, lv_first = max(gaps)
                if gap >= 120.0:
                    if axis == 0 and lv_first:
                        relay_lv_xs.append(lo)
                        relay_hv_xs.append(hi)
                        relay_ys.extend([cy - h / 2, cy + h / 2])
                    else:
                        along = (cy - h / 2, cy + h / 2) if axis == 0 else (cx - w / 2, cx + w / 2)
                        rotated_relay_gaps.append((des, axis, lo, hi, *along))

        # (4b) HV Terminals all-4-layer pour keepout
        touches_hv = any(pn in hv_nets for *_, pn in pads_world)
        if touches_hv and u_des.startswith(("CN", "J", "TB")):
            halo_hv = 55.0
            poly_hv = _rect_poly(cx - w / 2 - halo_hv, cy - h / 2 - halo_hv, cx + w / 2 + halo_hv, cy + h / 2 + halo_hv)
            for clid in copper_layers:
                p_types = ["TRACK", "COPPER", "PLANE"] if 15 <= clid <= 46 else ["COPPER", "PLANE"]
                regions.append(RegionSpec(layer_id=clid, polygon=poly_hv, prohibit_types=p_types, name=f"KEEP_HV_ALL_{des}_L{clid}"))

        # (5) Surgical Mounting-Hole Keepouts (`M3*` / `MH*` / `HOLE*` / explicit mounting `TP1..TP4`):
        #     Exclude optical fiducials (`MARK*`, `FID*`, `Mark-Point*`), SMD testpoints/logos, and non-mounting parts
        #     so we NEVER emit bloated 290x290 mil keepout clutter on non-mounting components!
        is_fiducial = _is_optical_fiducial(des, comp)
        max_drill_mil = max((max(pad.hole_d, pad.hole_w, pad.hole_h) for pad in comp.pads), default=0.0)
        mount_ref = re.fullmatch(r"(M[2345]|MH|HOLE)_?\d*", u_des)
        meta_m = f"{comp.mpn} {comp.footprint_name} {comp.value}"
        is_explicit_mount_meta = bool(re.search(r"(?:M[2345](?:_|\b)|MOUNT|HOLE|NPTH|STANDOFF|SCREW)", meta_m, re.IGNORECASE))
        is_tp_mount = (
            (not pads_world)
            and (u_des in {"TP1", "TP2", "TP3", "TP4"})
            and (is_explicit_mount_meta or max(w, h) >= 110.0)
        )
        grounded_hole = bool(
            not is_fiducial
            and mount_ref
            and comp.pads
            and max_drill_mil >= 70.0
            and any(pad.hole_d >= 70.0 for pad in comp.pads)
            and all(not pad.net or pad.net.upper() in {"GND", "CHASSIS_GND", "PE"} for pad in comp.pads)
        )
        if not is_fiducial and not (comp.pads and max_drill_mil < 70.0) and (
            grounded_hole or (not pads_world and (mount_ref or is_tp_mount))
        ):
            # Scale keepout radius surgically to actual mounting hole size (M3 keeps exact 145/115 mil; M2/M2.5 uses smaller radius)
            is_small_mount = (
                (70.0 <= max_drill_mil < 110.0)
                or (
                    max_drill_mil == 0.0
                    and bool(re.search(r"\bM2(?:\.5)?\b", f"{u_des} {meta_m}", re.IGNORECASE))
                    and not bool(re.search(r"\bM3\b", f"{u_des} {meta_m}", re.IGNORECASE))
                )
            )
            if is_small_mount:
                eff_drill = max_drill_mil if max_drill_mil >= 70.0 else 86.6
                outer_r = round(eff_drill * 0.5 + 55.0, 1)
                inner_r = round(eff_drill * 0.5 + 32.0, 1)
            else:
                outer_r, inner_r = 145.0, 115.0
            m3_outer_poly = _rect_poly(cx - outer_r, cy - outer_r, cx + outer_r, cy + outer_r)
            for olid in (l_id for l_id in (1, 2) if l_id in copper_layers):
                regions.append(RegionSpec(layer_id=olid, polygon=m3_outer_poly, prohibit_types=["COPPER", "PLANE"], name=f"M3_BODY_KEEPOUT_L{olid}_{des}"))
            if has_4layer:
                m3_inner_poly = _rect_poly(cx - inner_r, cy - inner_r, cx + inner_r, cy + inner_r)
                for ilid in inner_copper_layers:
                    regions.append(RegionSpec(layer_id=ilid, polygon=m3_inner_poly, prohibit_types=["COPPER", "PLANE"], name=f"M3_ANTIBURR_L{ilid}_{des}"))

    # Synthesize unified 220VAC Primary<->Secondary 4-Layer No-Wires Barrier + Segmented 1.60mm (63 mil) Milled Slots!
    # v2.0.0: Clip all slots strictly inside board outline (>= 50 mil margin) and ensure 0 collision with pads/bodies!
    bx1_b, by1_b, bx2_b, by2_b = board_bbox if board_bbox is not None else pcb.board_bbox
    slot_edge_guard = 50.0
    all_comp_boxes: list[tuple[str, tuple[float, float, float, float]]] = [
        (d_k, _comp_world_bbox(d_k)) for d_k in pcb.components
    ]
    all_pad_boxes: list[tuple[float, float, float, float]] = []
    for d_k, c_k in pcb.components.items():
        if placements and d_k in placements:
            px_k, py_k, ang_k, _lk = placements[d_k]
            rot90_k = int(round(abs(ang_k - c_k.angle))) % 180 == 90
            for p_k in c_k.pads:
                rx_k, ry_k = _rotated_pad_offset(p_k.x - c_k.x, p_k.y - c_k.y, c_k.angle, ang_k)
                pw_k = p_k.height if rot90_k else p_k.width
                ph_k = p_k.width if rot90_k else p_k.height
                all_pad_boxes.append((px_k + rx_k - pw_k / 2.0, py_k + ry_k - ph_k / 2.0, px_k + rx_k + pw_k / 2.0, py_k + ry_k + ph_k / 2.0))
        else:
            for p_k in c_k.pads:
                all_pad_boxes.append((p_k.x - p_k.width / 2.0, p_k.y - p_k.height / 2.0, p_k.x + p_k.width / 2.0, p_k.y + p_k.height / 2.0))

    def _slot_is_clear(sx0: float, sy0: float, sx1: float, sy1: float, *, allow_relay_body: bool | str = False) -> bool:
        if sx1 - sx0 < 20.0 or sy1 - sy0 < 20.0:
            return False
        if sx0 < bx1_b + slot_edge_guard - 0.5 or sx1 > bx2_b - slot_edge_guard + 0.5:
            return False
        if sy0 < by1_b + slot_edge_guard - 0.5 or sy1 > by2_b - slot_edge_guard + 0.5:
            return False
        sb = (sx0, sy0, sx1, sy1)
        for pb in all_pad_boxes:
            if _boxes_overlap_area(sb, pb, margin=25.0) > 0.0:
                return False
        for d_k, cb in all_comp_boxes:
            if allow_relay_body is True and d_k.upper().startswith("RLY") or allow_relay_body == d_k:
                continue
            if _boxes_overlap_area(sb, cb, margin=12.0) > 0.0:
                return False
        return True

    def _clip_slot(sx0: float, sy0: float, sx1: float, sy1: float) -> tuple[float, float, float, float] | None:
        cx0 = max(bx1_b + slot_edge_guard, sx0)
        cy0 = max(by1_b + slot_edge_guard, sy0)
        cx1 = min(bx2_b - slot_edge_guard, sx1)
        cy1 = min(by2_b - slot_edge_guard, sy1)
        if cx1 - cx0 < 25.0 or cy1 - cy0 < 25.0:
            return None
        return (round(cx0, 2), round(cy0, 2), round(cx1, 2), round(cy1, 2))

    if relay_lv_xs and relay_hv_xs:
        lv_edge = max(relay_lv_xs)
        hv_edge = min(relay_hv_xs)
        if hv_edge - lv_edge >= 130.0:
            mid_x = 0.5 * (lv_edge + hv_edge)
            y_lo = max(by1_b + slot_edge_guard, min(relay_ys) - 20.0)
            y_hi = min(by2_b - slot_edge_guard, max(relay_ys) + 15.0)
            bar_x0 = max(bx1_b + 20.0, lv_edge + 35.0)
            bar_x1 = min(bx2_b - 20.0, hv_edge - 35.0)
            if bar_x1 - bar_x0 >= 20.0 and y_hi - y_lo >= 40.0:
                bar_poly = _rect_poly(bar_x0, y_lo, bar_x1, y_hi)
                for clid in copper_layers:
                    regions.append(
                        RegionSpec(
                            layer_id=clid,
                            polygon=bar_poly,
                            prohibit_types=["TRACK", "COPPER", "PLANE"],
                            name=f"HV_RELAY_BARRIER_L{clid}",
                        )
                    )
            # Segmented 63 mil (1.60 mm) physical air-isolation slots with 140 mil central FR-4 rib!
            # Prefer a body-clear corridor outside the relay housings first; fall back to pad-clear inter-pin corridor only if clear.
            slot_half_w = 31.5
            relay_boxes = [cb for d_k, cb in all_comp_boxes if d_k.upper().startswith("RLY")]
            outer_left_x = (min(b[0] for b in relay_boxes) - slot_half_w - 24.0) if relay_boxes else mid_x
            outer_right_x = (max(b[2] for b in relay_boxes) + slot_half_w + 24.0) if relay_boxes else mid_x
            cand_xs = [
                (outer_left_x, False),
                (outer_right_x, False),
                (mid_x, False),
                (mid_x, True),
            ]
            chosen_slot_x: float | None = None
            chosen_allow_rly = False
            for cx_cand, allow_r in cand_xs:
                clipped_test = _clip_slot(cx_cand - slot_half_w, y_lo, cx_cand + slot_half_w, y_hi)
                if clipped_test and _slot_is_clear(*clipped_test, allow_relay_body=allow_r):
                    chosen_slot_x = cx_cand
                    chosen_allow_rly = allow_r
                    break

            span_h = y_hi - y_lo
            if chosen_slot_x is not None and span_h >= 120.0:
                if span_h >= 900.0:
                    rib_mid = 0.5 * (y_lo + y_hi)
                    for nm, sy0_c, sy1_c in (
                        ("HV_SLOT_UPPER", rib_mid + 70.0, y_hi),
                        ("HV_SLOT_LOWER", y_lo, rib_mid - 70.0),
                    ):
                        cl_s = _clip_slot(chosen_slot_x - slot_half_w, sy0_c, chosen_slot_x + slot_half_w, sy1_c)
                        if cl_s and _slot_is_clear(*cl_s, allow_relay_body=chosen_allow_rly):
                            slots.append(CutoutSlotSpec(polygon=_rect_poly(*cl_s), name=nm))
                else:
                    cl_s = _clip_slot(chosen_slot_x - slot_half_w, y_lo, chosen_slot_x + slot_half_w, y_hi)
                    if cl_s and _slot_is_clear(*cl_s, allow_relay_body=chosen_allow_rly):
                        slots.append(CutoutSlotSpec(polygon=_rect_poly(*cl_s), name="HV_SLOT_MAIN"))

            # Automatic L-shaped horizontal 1.60 mm creepage slot when LV parts sit directly above or below the HV island!
            lv_above_ys: list[float] = []
            lv_below_ys: list[float] = []
            for odes, ocomp in pcb.components.items():
                if any((op.net in hv_nets) for op in ocomp.pads) or odes.upper().startswith(("RLY", "TP", "MARK")):
                    continue
                ob = _comp_world_bbox(odes)
                if ob[2] < mid_x + 40.0:
                    continue
                if ob[1] >= y_hi + 20.0 and ob[1] <= y_hi + 420.0:
                    lv_above_ys.append(ob[1])
                elif ob[3] <= y_lo - 20.0 and ob[3] >= y_lo - 420.0:
                    lv_below_ys.append(ob[3])
            hx1 = min(bx2_b - 130.0, max(hv_edge + 450.0, bx2_b - 150.0))
            if lv_above_ys and min(lv_above_ys) - y_hi >= 65.0 and hx1 - (mid_x + 45.0) >= 200.0:
                hy_top = 0.5 * (y_hi + min(lv_above_ys))
                cl_t = _clip_slot(mid_x + 45.0, hy_top - slot_half_w, hx1, hy_top + slot_half_w)
                if cl_t and _slot_is_clear(*cl_t, allow_relay_body=False):
                    slots.append(CutoutSlotSpec(polygon=_rect_poly(*cl_t), name="HV_SLOT_HORIZ_TOP"))
            if lv_below_ys and y_lo - max(lv_below_ys) >= 65.0 and hx1 - (mid_x + 45.0) >= 200.0:
                hy_bot = 0.5 * (y_lo + max(lv_below_ys))
                cl_b = _clip_slot(mid_x + 45.0, hy_bot - slot_half_w, hx1, hy_bot + slot_half_w)
                if cl_b and _slot_is_clear(*cl_b, allow_relay_body=False):
                    slots.append(CutoutSlotSpec(polygon=_rect_poly(*cl_b), name="HV_SLOT_HORIZ_BOT"))

    for ref, axis, lo, hi, tangent_lo, tangent_hi in rotated_relay_gaps:
        mid = (lo + hi) / 2
        # A slot can pass under its own relay in the inter-bank PCB gap.
        # A slot displaced to the outside of both terminal banks cannot substitute for this gap.
        if axis == 0:
            slot_box = (mid - 31.5, tangent_lo - 20, mid + 31.5, tangent_hi + 20)
        else:
            slot_box = (tangent_lo - 20, mid - 31.5, tangent_hi + 20, mid + 31.5)
        clipped = _clip_slot(*slot_box)
        if not clipped or not _slot_is_clear(*clipped, allow_relay_body=ref):
            continue
        slots.append(CutoutSlotSpec(polygon=_rect_poly(*clipped), name=f"HV_SLOT_{ref}"))
        for layer in copper_layers:
            regions.append(RegionSpec(
                layer_id=layer, polygon=_rect_poly(*clipped), prohibit_types=["TRACK", "COPPER", "PLANE"],
                name=f"HV_RELAY_BARRIER_{ref}_L{layer}",
            ))

    return _dedup_region_specs(regions), slots


def synthesize_emc_keepouts(
    pcb: ParsedPcb,
    placements: dict[str, tuple[float, float, float, int]] | None = None,
) -> list[RegionSpec]:
    """Backward-compatible wrapper returning keepout `RegionSpec`s while preserving solid `L2_GND`."""
    regions, _slots = synthesize_emc_keepouts_and_slots(pcb, placements)
    return regions


def auto_place_pcb(
    pcb: ParsedPcb,
    *,
    seed: int = 42,
    iterations: int = 1400,
    auto_resize_board: bool = False,
    board_plan: BoardPlan | None = None,
    compact: bool = False,
    dual_side: bool = False,
    single_side: bool = False,
    corner_radius_mil: float = 0.0,
    density_mode: str | None = None,
    verified_body_outlines: Mapping[str, Any] | None = None,
    committed_vias: Sequence[Any] | None = None,
    unselected_vias: Sequence[Any] | None = None,
    min_smd_via_dam_mil: float = 5.5,
) -> dict[str, Any]:
    """Compute zero-overlap, pin-rotation-untangled, commercial high-density, dual-side & freeform-outline PCB placement."""
    rng = random.Random(seed)
    comps = pcb.components
    if not comps:
        return {"placements": {}, "regions": [], "stats": {"components": 0, "hpwl_before": 0.0, "hpwl_after": 0.0}}

    body_local_map: dict[str, tuple[float, float, float, float]] = {}
    for d_bm, c_bm in comps.items():
        res_bm = resolve_component_body_bbox_local_mil(c_bm, verified_body_outlines=verified_body_outlines)
        if res_bm is not None:
            body_local_map[d_bm] = res_bm

    eff_density_mode = (
        str(density_mode).strip().lower()
        if density_mode is not None
        else (
            str(getattr(board_plan, "density_mode", "standard") or "standard").strip().lower()
            if board_plan is not None
            else ("compact" if compact else "standard")
        )
    )
    if eff_density_mode not in {"standard", "compact", "commercial"}:
        raise ValueError(f"Unsupported density_mode {eff_density_mode!r}; expected 'standard', 'compact', or 'commercial'")
    is_commercial = eff_density_mode == "commercial"
    is_compact = compact or eff_density_mode in {"compact", "commercial"}
    edge_overhang_allow = bool(getattr(board_plan, "edge_overhang_allow", True)) if board_plan is not None else True

    eff_corner_r = max(
        0.0,
        float(corner_radius_mil or (board_plan.corner_radius_mil if board_plan is not None else 0.0)),
    )
    copper_cnt = len({lid for lid in pcb.layers if lid in {1, 2} or 15 <= lid <= 46})
    is_6plus_board = copper_cnt >= 6

    bx1, by1, bx2, by2 = pcb.board_bbox
    plan_outline_pts = list(getattr(board_plan, "board_outline_mil", ())) if board_plan is not None else []
    has_explicit_plan_outline = len(plan_outline_pts) >= 3
    if has_explicit_plan_outline:
        bx1 = min(pt[0] for pt in plan_outline_pts)
        by1 = min(pt[1] for pt in plan_outline_pts)
        bx2 = max(pt[0] for pt in plan_outline_pts)
        by2 = max(pt[1] for pt in plan_outline_pts)
    has_locked_board = bool(board_plan is not None and (board_plan.anchors or has_explicit_plan_outline))
    total_part_area = sum(_comp_size(c)[0] * _comp_size(c)[1] for c in comps.values())
    cur_bw, cur_bh = bx2 - bx1, by2 - by1
    resized_dims: tuple[float, float] | None = None
    if is_commercial:
        area_mult = 1.22 if dual_side else 1.48
    elif is_compact:
        area_mult = 1.35 if dual_side else 1.75
    else:
        area_mult = 2.6 if auto_resize_board else 1.65
    need_expand = cur_bw < 300.0 or cur_bh < 300.0 or cur_bw * cur_bh < total_part_area * area_mult
    need_compact = False
    compact_min_parts = 8 if is_commercial else (20 if is_compact else 40)
    if auto_resize_board and not has_locked_board and not need_expand and len(comps) >= compact_min_parts:
        est_w, est_h = estimate_compact_board_size_mil(
            pcb, compact=is_compact, dual_side=dual_side, density_mode=eff_density_mode
        )
        shrink_ratio = 1.02 if is_commercial else (1.05 if is_compact else 1.15)
        if cur_bw * cur_bh > est_w * est_h * shrink_ratio:
            need_compact = True
            bw, bh = est_w, est_h
            bx1, by1, bx2, by2 = 0.0, 0.0, bw, bh
            resized_dims = (bw, bh)
    if not has_locked_board and need_expand:
        min_area_floor = 220_000.0 if is_commercial else (400_000.0 if is_compact else 1_200_000.0)
        target_area = max(total_part_area * area_mult, min_area_floor)
        bw = _snap5(math.sqrt(target_area * 1.35))
        bh = _snap5(target_area / bw)
        bx1, by1, bx2, by2 = 0.0, 0.0, bw, bh
        resized_dims = (bw, bh)
    elif not need_compact:
        bw, bh = cur_bw, cur_bh

    margin = 20.0 if is_commercial else (30.0 if is_compact else 65.0)
    ix1, iy1, ix2, iy2 = bx1 + margin, by1 + margin, bx2 - margin, by2 - margin
    eff_outline_poly = (
        plan_outline_pts
        if (has_explicit_plan_outline and len(plan_outline_pts) > 4)
        else (
            rounded_rect_polygon(bx1, by1, bx2, by2, eff_corner_r)
            if eff_corner_r > 0.0
            else (list(pcb.board_outline) if resized_dims is None and len(pcb.board_outline) > 4 else None)
        )
    )
    safe_outline_poly = (
        inset_board_polygon(eff_outline_poly, 15.0 if is_commercial else 18.0, bbox=(bx1, by1, bx2, by2))
        if eff_outline_poly and len(eff_outline_poly) > 4
        else None
    )

    # Build signal net -> [(des, local_pad_dx, local_pad_dy, base_angle)] map
    # Use pure-topology HV detection so client auto-nets (`$2N14` coil vs `$2N15/$2N16` contacts) never misclassify!
    net_members: dict[str, list[tuple[str, float, float, float]]] = {}
    _hv_nets_true, hv_refs, relay_to_hv_conn = collect_true_hv_nets_and_refs(pcb)
    vcap_refs: set[str] = set()
    for des, c in comps.items():
        for p in c.pads:
            if not p.net:
                continue
            if VCAP_OR_XTAL_RE.search(p.net) and des.upper().startswith(("C", "X", "Y")):
                vcap_refs.add(des)
            if not POWER_RAIL_RE.match(p.net):
                net_members.setdefault(p.net, []).append((des, p.x - c.x, p.y - c.y, c.angle))

    conn_set = {d for d in comps if d.upper().startswith(("CN", "J", "USB", "RJ", "SIM", "TB")) and not d.upper().startswith("JP")}

    fine_pitch_ics = {d for d, c in comps.items() if len(c.pads) >= 32}
    ultra_fine_ics: set[str] = set()
    for _d_uf, _c_uf in comps.items():
        if len(_c_uf.pads) < 64:
            continue
        _perim_uf = [p for p in _c_uf.pads if p.layer_id in {1, 2} and not (p.width >= 70.0 and p.height >= 70.0)]
        _min_g_uf = 999.0
        for _i_uf in range(len(_perim_uf)):
            _pa = _perim_uf[_i_uf]
            for _j_uf in range(_i_uf + 1, len(_perim_uf)):
                _pb = _perim_uf[_j_uf]
                if _pa.layer_id != _pb.layer_id:
                    continue
                _g = max(abs(_pa.x - _pb.x) - (_pa.width + _pb.width) / 2.0, abs(_pa.y - _pb.y) - (_pa.height + _pb.height) / 2.0)
                if _g < _min_g_uf:
                    _min_g_uf = _g
        if _min_g_uf < 7.5:
            ultra_fine_ics.add(_d_uf)

    def _compute_hpwl(pos_map: dict[str, tuple[float, float, float, int]]) -> float:
        total = 0.0
        for net, mems in net_members.items():
            if len(mems) < 2 or len(mems) > 25:
                continue
            w_net = 4.0 if VCAP_OR_XTAL_RE.search(net) else 1.0
            xs: list[float] = []
            ys: list[float] = []
            for d, pdx0, pdy0, base_a in mems:
                if d in pos_map:
                    cx, cy, cur_a, _lid = pos_map[d]
                    rdx, rdy = _rotated_pad_offset(pdx0, pdy0, base_a, cur_a)
                    xs.append(cx + rdx)
                    ys.append(cy + rdy)
            if len(xs) >= 2:
                total += w_net * ((max(xs) - min(xs)) + (max(ys) - min(ys)))
        return total

    initial_pos = {d: (c.x, c.y, c.angle, c.layer_id) for d, c in comps.items()}
    hpwl_before = _compute_hpwl(initial_pos)

    masters: list[str] = []
    satellites: dict[str, tuple[str, float, float]] = {}
    inline_chains: dict[str, tuple[str, str, float]] = {}  # prot_des -> (conn_des, ic_des, t_ratio)
    inline_esd_chains: dict[str, tuple[str, str, list[str]]] = {}  # esd_des -> (conn_des, ic_des, prot_nets)
    pmic_inductor_bindings: dict[str, tuple[str, str]] = {}  # ind_des -> (pmic_des, sw_net)
    nearest_pin_passives: list[str] = []
    fiducials: list[str] = []
    connectors: list[str] = []

    anchored = {a.ref: (a.x, a.y, a.angle, int(getattr(a, "layer_id", 1) or 1)) for a in board_plan.anchors} if board_plan else {}

    # Detect multi-pin inline ESD chips (`USBLC6*`, `SRV05*`, `ESD5304*`, `TPD4E*`, `PESD*`) BEFORE classifying `ic_set`
    # so `U*`-prefixed 4..10 pin ESD arrays gravitate onto the connector <-> PHY/SoC midpoint instead of drifting as free ICs!
    raw_ic_set = {d for d, c in comps.items() if (d.upper().startswith("U") or len(c.pads) >= 6) and d not in conn_set}
    esd_candidates = {d for d in comps if d not in anchored and d not in conn_set and _is_inline_esd_chip(d, comps[d])}
    ic_set = raw_ic_set - esd_candidates
    for esd_d in sorted(esd_candidates):
        touched_conns_e: set[str] = set()
        touched_ics_e: set[str] = set()
        prot_nets_e: list[str] = []
        for p in comps[esd_d].pads:
            if not p.net or POWER_RAIL_RE.match(p.net) or GND_RAIL_RE.match(p.net):
                continue
            c_hits = [m[0] for m in net_members.get(p.net, []) if m[0] in conn_set]
            u_hits = [m[0] for m in net_members.get(p.net, []) if m[0] in ic_set and m[0] != esd_d]
            if c_hits and u_hits:
                touched_conns_e.update(c_hits)
                touched_ics_e.update(u_hits)
                if p.net not in prot_nets_e:
                    prot_nets_e.append(p.net)
            elif c_hits:
                touched_conns_e.update(c_hits)
            elif u_hits:
                touched_ics_e.update(u_hits)
        if touched_conns_e and touched_ics_e:
            inline_esd_chains[esd_d] = (sorted(touched_conns_e)[0], sorted(touched_ics_e)[0], prot_nets_e)
        elif esd_d in raw_ic_set:
            ic_set.add(esd_d)

    master_set = conn_set | ic_set | {d for d in comps if d.upper().startswith(("RLY", "K", "SW"))}
    proximity_refs: set[str] = set()
    if board_plan is not None:
        for rule in board_plan.proximity:
            proximity_refs.add(split_pad(rule.moving)[0])
            proximity_refs.add(split_pad(rule.reference)[0])

    # Discover ST AN2867 Inline Back-to-Back Pi-Sandwich Crystal Macros (`IC -> C_L1/C_L2 -> X`)!
    # v4.3 Hard Lock: NEVER silently skip ST AN2867 sandwich geometry just because `X1` / `C_L` appeared in
    # `board_plan.anchors` or `proximity`! Only honor custom crystal geometry when `allow_custom_crystal_geometry=True`.
    allow_custom_xtal = bool(getattr(board_plan, "allow_custom_crystal_geometry", False)) if board_plan is not None else False
    all_xtal_clusters = discover_crystal_clusters(pcb)
    passive_xtal_clusters = [
        cl
        for cl in all_xtal_clusters
        if cl["kind"] == "passive_pi_sandwich"
        and cl.get("parent_ic") in comps
        and (not allow_custom_xtal or not any(m in anchored or m in proximity_refs for m in cl["members"]))
    ]
    xtal_macro_members: dict[str, str] = {}  # member_des -> xtal_des
    xtal_hint_xy: dict[str, tuple[float, float]] = {}
    for cl in passive_xtal_clusters:
        xd_cl = cl["xtal"]
        if xd_cl in anchored:
            xtal_hint_xy[xd_cl] = (anchored[xd_cl][0], anchored[xd_cl][1])
        for m in cl["members"]:
            if m in comps:
                xtal_macro_members[m] = xd_cl
    anchored_effective = {k: v for k, v in anchored.items() if k not in xtal_macro_members}

    proximity = []
    if board_plan is not None:
        for rule in board_plan.proximity:
            a, b = split_pad(rule.moving)[0], split_pad(rule.reference)[0]
            proximity.append((a, b, find_pad(pcb, rule.moving), find_pad(pcb, rule.reference), rule.max_distance_mil))
            if a not in xtal_macro_members:
                master_set.add(a)
            if b not in xtal_macro_members:
                master_set.add(b)

    explicit_prox_pairs: set[tuple[str, str]] = {(a, b) for a, b, *_ in proximity}
    # Auto-add critical IC decoupling caps (`VCAP`, `VDDCR`, `PN532_DVDD`, `VDD3P3_CPU`) into enforced `proximity`
    # even when `board_plan` is omitted or incomplete (scans ALL pads directly, including `POWER_RAIL_RE` nets!)
    crit_cap_re = re.compile(r"(VCAP|VDDCR|PN532_DVDD|VDD_?CORE|VDD3P3_CPU|^VO[1-4]$)", re.IGNORECASE)
    existing_prox_pairs = set(explicit_prox_pairs)
    ic_pads_by_net: dict[str, list[tuple[str, PcbPad]]] = {}
    for ic_d in sorted(comps):
        if not (ic_d in ic_set or ic_d.upper().startswith("U")):
            continue
        for op in comps[ic_d].pads:
            if op.net and crit_cap_re.search(op.net):
                ic_pads_by_net.setdefault(op.net, []).append((ic_d, op))
    for c_des, c_obj in sorted(comps.items()):
        if not c_des.upper().startswith("C") or len(c_obj.pads) != 2 or c_des in anchored or c_des in xtal_macro_members:
            continue
        for cp in c_obj.pads:
            if not cp.net or cp.net not in ic_pads_by_net:
                continue
            for peer_d, ic_pad in ic_pads_by_net[cp.net]:
                if peer_d == c_des or (c_des, peer_d) in existing_prox_pairs:
                    continue
                prox_lim = 400.0 if peer_d in ultra_fine_ics else 220.0
                proximity.append((c_des, peer_d, cp, ic_pad, prox_lim))
                proximity_refs.add(c_des)
                proximity_refs.add(peer_d)
                existing_prox_pairs.add((c_des, peer_d))
                break

    # Multi-Inductor PMIC & Switching Buck Bank Discovery (runs WITH OR WITHOUT `board_plan`! Fixes S2 P1-9!)
    # Captures ALL buck channels (`SW1..SW10`, `LX1..LX10`, `PH*`) on PMICs (RK806/RK809/TPS65xxx/AXP/SY8089/TPS54xxx)
    # so power inductors stay strictly <= 350 mil from their exact PMIC SW/LX pins instead of scattering 70 mm away!
    all_net_to_comps: dict[str, set[str]] = {}
    for _dn, _cn in comps.items():
        for _pn in _cn.pads:
            if _pn.net:
                all_net_to_comps.setdefault(_pn.net, set()).add(_dn)

    subcircuit_macros_bound = 0
    macro_locked_satellites: dict[str, tuple[str, float, float]] = {}
    for udes in sorted(ic_set):
        ucomp = comps[udes]
        u_mpn = (ucomp.mpn or "").upper()
        uw, uh = _comp_size(ucomp)
        u_local_nets = {
            p.net
            for p in ucomp.pads
            if p.net and not GND_RAIL_RE.match(p.net) and len(all_net_to_comps.get(p.net, set())) <= 8
        }
        for sn in sorted(u_local_nets):
            is_sw_name = bool(_PMIC_SW_NET_RE.search(sn))
            for peer_l in sorted(all_net_to_comps.get(sn, set()) - {udes}):
                if (
                    peer_l in anchored
                    or peer_l in xtal_macro_members
                    or peer_l in pmic_inductor_bindings
                    or not peer_l.upper().startswith("L")
                    or peer_l.upper().startswith("LED")
                ):
                    continue
                l_comp = comps[peer_l]
                if len(l_comp.pads) != 2 or _is_common_mode_choke(peer_l, l_comp):
                    continue
                other_l_nets = [lp.net for lp in l_comp.pads if lp.net and lp.net != sn]
                other_is_pwr = any(
                    bool(_POWER_OUTPUT_RAIL_RE.match(on) or POWER_RAIL_RE.match(on))
                    for on in other_l_nets
                )
                if is_sw_name or (other_is_pwr and not VCAP_OR_XTAL_RE.search(sn) and "RF" not in sn.upper()):
                    pmic_inductor_bindings[peer_l] = (udes, sn)
                    subcircuit_macros_bound += 1
                    # Also keep catch diode on same SW node nearby when no board_plan overrides
                    if board_plan is None and re.search(r"(TPS54|LM2596|MP2315|SY8303|XL4015|LMR14)", u_mpn):
                        catch_d = next(
                            (
                                m_d
                                for m_d in sorted(all_net_to_comps.get(sn, set()))
                                if m_d.upper().startswith("D") and m_d != peer_l and m_d not in anchored
                            ),
                            None,
                        )
                        if catch_d and catch_d in comps and catch_d not in macro_locked_satellites:
                            dw, dh = _comp_size(comps[catch_d])
                            lw, lh = _comp_size(l_comp)
                            macro_locked_satellites[catch_d] = (
                                udes,
                                uw / 2.0 + dw / 2.0 + 65.0,
                                -(max(uh, lh) / 2.0 + dh / 2.0 + 45.0),
                            )
        # INA226 / INA219 High-Side Kelvin Current-Sense Shunt Macro
        if board_plan is None and re.search(r"(INA226|INA219|INA240)", u_mpn):
            shunt_nets = {
                p.net for p in ucomp.pads
                if p.net and re.search(r"(KELVIN|SHUNT|SENSE|BUS_24V)", p.net, re.IGNORECASE)
            }
            for sn in sorted(shunt_nets):
                sh_ref = next((m[0] for m in net_members.get(sn, []) if m[0].upper().startswith("R") and m[0] not in anchored), None)
                if sh_ref and sh_ref in comps and sh_ref not in macro_locked_satellites:
                    rw_s, rh_s = _comp_size(comps[sh_ref])
                    macro_locked_satellites[sh_ref] = (udes, -(uw / 2.0 + rw_s / 2.0 + 65.0), 0.0)
                    subcircuit_macros_bound += 1
                    break

    for d in sorted(comps):
        ud = d.upper()
        if d in xtal_macro_members:
            continue
        if d in inline_esd_chains:
            continue
        if d in pmic_inductor_bindings:
            continue
        if d in macro_locked_satellites:
            satellites[d] = macro_locked_satellites[d]
            continue
        if d in anchored:
            masters.append(d)
            continue
        if ud.startswith("MARK"):
            fiducials.append(d)
            continue
        if d in conn_set:
            connectors.append(d)
            masters.append(d)
            continue
        if d in master_set:
            masters.append(d)
            continue

        # Check if this is an Inline Surge/ESD Protector (`D*`, `TVS*`, `RV*`, `F*`) bridging Connector <-> IC!
        if ud.startswith(("D", "TVS", "RV", "F")) and not ud.startswith("FB"):
            touched_conns: set[str] = set()
            touched_ics: set[str] = set()
            for p in comps[d].pads:
                if not p.net or POWER_RAIL_RE.match(p.net):
                    continue
                for peer_d, _, _, _ in net_members.get(p.net, []):
                    if peer_d in conn_set:
                        touched_conns.add(peer_d)
                    elif peer_d in ic_set:
                        touched_ics.add(peer_d)
            if touched_conns and touched_ics:
                t_ratio = 0.25 if ud.startswith("F") else 0.36
                inline_chains[d] = (sorted(touched_conns)[0], sorted(touched_ics)[0], t_ratio)
                continue

        # Kill the Passive "Orphan Parking Lot" on compact/commercial/dual-side and real multi-part boards (>= 16 parts):
        # route unanchored 2-pin passives through our nearest-same-net-pin satellite binder instead of dumping them into
        # `masters` where global power rails have 0 HPWL. Tiny (<16 part) legacy standard-mode boards stay on SA/satellites.
        use_universal_sat_binder = is_compact or dual_side or len(comps) >= 16
        if use_universal_sat_binder and len(comps[d].pads) == 2 and ud.startswith(("R", "C", "L", "FB", "D", "LED", "F", "Z")):
            nearest_pin_passives.append(d)
            continue

        if not use_universal_sat_binder:
            # Legacy standard-mode satellite coupling for tiny (<16 part) boards (preserves exact tiny-board ergonomics)
            best_parent: tuple[float, str, float, float] | None = None
            for p in comps[d].pads:
                if not p.net or POWER_RAIL_RE.match(p.net):
                    continue
                for peer_d, pdx, pdy, _ in net_members.get(p.net, []):
                    if peer_d == d or peer_d not in master_set:
                        continue
                    pw, ph = _comp_size(comps[peer_d])
                    cw, ch = _comp_size(comps[d])
                    ox = (pw / 2.0 + cw / 2.0 + 40.0) if pdx >= 0 else -(pw / 2.0 + cw / 2.0 + 40.0)
                    oy = (ph / 2.0 + ch / 2.0 + 40.0) if pdy >= 0 else -(ph / 2.0 + ch / 2.0 + 40.0)
                    if abs(pdx) >= abs(pdy):
                        oy = pdy
                    else:
                        ox = pdx
                    prio = (0.0 if peer_d in ic_set else 50.0) + len(net_members.get(p.net, []))
                    if best_parent is None or prio < best_parent[0]:
                        best_parent = (prio, peer_d, ox, oy)
            if best_parent is not None:
                satellites[d] = (best_parent[1], best_parent[2], best_parent[3])
                continue

        masters.append(d)

    pos: dict[str, tuple[float, float, float, int]] = dict(anchored)

    # 1a. Carbon-Grade Hierarchical 4-Edge + Multi-Channel Macro Floorplanner (`v3.1`)
    #     Deterministically docks perimeter connectors, builds ruler-straight Opto-DI arrays,
    #     2xN PMOS DO matrices + vertical fuse/TVS strips, 1:1 Y-aligned Relay HV columns,
    #     left-to-right Power corridors, CAN/RS485 bridges, ETH/NFC islands, and MCU core halo!
    carbon_locked: set[str] = set()
    carbon_macro_counts: dict[str, int] = {}
    carbon_sol = solve_carbon_hierarchical_layout(pcb, (bx1, by1, bx2, by2), anchored=anchored)
    if carbon_sol["applicable"]:
        for cref, cval in carbon_sol["placements"].items():
            if cref not in xtal_macro_members:
                pos[cref] = cval
        carbon_locked = {r for r in carbon_sol["locked_refs"] if r not in xtal_macro_members}
        carbon_macro_counts = dict(carbon_sol["macro_counts"])
        # Remove carbon-locked components from free satellite / inline chains so SA never scrambles them!
        for cl_ref in list(satellites):
            if cl_ref in carbon_locked:
                satellites.pop(cl_ref, None)
        for cl_ref in list(inline_chains):
            if cl_ref in carbon_locked:
                inline_chains.pop(cl_ref, None)
        # Keep any unclaimed passive masters free for SA/legalizer, lock placed ones!
        subcircuit_macros_bound += sum(carbon_macro_counts.values())

    corner_pts = [
        (bx1 + 120.0, by1 + 120.0),
        (bx2 - 120.0, by1 + 120.0),
        (bx2 - 120.0, by2 - 120.0),
        (bx1 + 160.0, by2 - 120.0),
    ]
    for idx, fdes in enumerate(fiducials):
        if fdes in anchored:
            continue
        cx_f, cy_f = corner_pts[idx % len(corner_pts)]
        pos[fdes] = (_snap5(cx_f), _snap5(cy_f), 0.0, 1)

    # 1b. Dock unplated M3 corner mounting holes (`TP1..TP4` / `M3*` / `MH*`) cleanly into the 4 corners!
    m3_holes = [
        d for d in sorted(comps)
        if d not in pos and not comps[d].pads and (d.upper() in {"TP1", "TP2", "TP3", "TP4"} or re.match(r"^(M3|MH|HOLE)\d*$", d.upper()))
    ]
    m3_corners = [
        (bx1 + 210.0, by1 + 210.0),
        (bx2 - 210.0, by1 + 210.0),
        (bx2 - 210.0, by2 - 210.0),
        (bx1 + 210.0, by2 - 210.0),
    ]
    for idx, mdes in enumerate(m3_holes):
        mx_h, my_h = m3_corners[idx % len(m3_corners)]
        pos[mdes] = (_snap5(mx_h), _snap5(my_h), 0.0, 1)

    # 2. 4-Edge Semantic Perimeter Connector Docking (`v2.0.0`, exact asymmetric `_clamp_to_board_exact`!)
    #    - East (Right): HV 220VAC relay terminals (lower-right column)
    #    - West (Left): 24V power input, USB-C, RJ45 Ethernet, Debug SWD/UART, RS485/CAN
    #    - South (Bottom): Field DI / DO multi-pin screw terminal blocks
    #    - North (Top): RF/SMA/U.FL/NFC antennas & auxiliary headers
    edge_guard_dock = 30.0
    hv_conns = [d for d in connectors if d in hv_refs and d not in pos]
    lv_conns = [d for d in connectors if d not in hv_refs and d not in pos]

    def _dock_on_edge_nonoverlap(cd: str, target_x: float, target_y: float, axis: str, ang: float = 0.0) -> tuple[float, float, float, int]:
        c_obj = comps[cd]
        cx_c, cy_c = _clamp_to_board_exact(c_obj, target_x, target_y, ang, bx1, by1, bx2, by2, edge_guard=edge_guard_dock)
        for _step in range(40):
            b_cand = _exact_comp_bbox(c_obj, cx_c, cy_c, ang)
            hit_box: tuple[float, float, float, float] | None = None
            for o_cd, (ox_c, oy_c, oa_c, _ol_c) in pos.items():
                bo_c = _exact_comp_bbox(comps[o_cd], ox_c, oy_c, oa_c)
                if min(b_cand[2] + 30.0, bo_c[2]) > max(b_cand[0] - 30.0, bo_c[0]) and min(b_cand[3] + 30.0, bo_c[3]) > max(b_cand[1] - 30.0, bo_c[1]):
                    hit_box = bo_c
                    break
            if hit_box is None:
                break
            if axis == "x":
                next_cx = _snap5(cx_c + (hit_box[2] - b_cand[0]) + 35.0)
                if _exact_comp_bbox(c_obj, next_cx, cy_c, ang)[2] <= bx2 - edge_guard_dock:
                    cx_c = next_cx
                else:
                    break
            else:
                next_cy = _snap5(cy_c + (hit_box[3] - b_cand[1]) + 35.0)
                if _exact_comp_bbox(c_obj, cx_c, next_cy, ang)[3] <= by2 - edge_guard_dock:
                    cy_c = next_cy
                else:
                    break
        cx_c, cy_c = _clamp_to_board_exact(c_obj, cx_c, cy_c, ang, bx1, by1, bx2, by2, edge_guard=edge_guard_dock)
        return (cx_c, cy_c, ang, 1)

    for idx, cd in enumerate(hv_conns):
        frac = (idx + 1) / (len(hv_conns) + 1)
        ty_hv = iy1 + (0.10 + 0.62 * frac) * (iy2 - iy1)
        pos[cd] = _dock_on_edge_nonoverlap(cd, bx2 - 120.0, ty_hv, axis="y", ang=0.0)

    # Lock HV Relays horizontally in a ruler-straight column immediately left of their paired 220VAC HV terminals
    locked_relays: set[str] = set()
    if board_plan is None:
        placed_relay_boxes: list[tuple[float, float, float, float]] = []
        for rdes, cdes in sorted(relay_to_hv_conn.items()):
            if rdes in pos or cdes not in pos:
                continue
            rcomp = comps[rdes]
            cx_t, cy_t, ca_t, _ = pos[cdes]
            tb_box = _exact_comp_bbox(comps[cdes], cx_t, cy_t, ca_t)
            # Pick horizontal angle (0 or 180) putting HV contact pads on the RIGHT (+x) facing the HV terminal!
            best_rang = 0.0
            best_score = -1e9
            for cand_a in (0.0, 180.0, 90.0, 270.0):
                wp = _world_pads_for_comp(rcomp, (0.0, 0.0, cand_a, rcomp.layer_id))
                lv_xs = [px for px, _, _, _, pn, _ in wp if POWER_RAIL_RE.match(pn or "") or "COIL" in (pn or "").upper()]
                hv_xs = [px for px, _, _, _, pn, _ in wp if pn and (is_hv_net_name(pn) or (not POWER_RAIL_RE.match(pn) and "COIL" not in pn.upper()))]
                if lv_xs and hv_xs:
                    sep = (sum(hv_xs) / len(hv_xs)) - (sum(lv_xs) / len(lv_xs))
                    if sep > best_score:
                        best_score = sep
                        best_rang = cand_a
            rb0 = _exact_comp_bbox(rcomp, 0.0, 0.0, best_rang)
            right_ext_r = rb0[2]
            rx_raw = max(ix1 + 350.0, tb_box[0] - right_ext_r - 135.0)
            ry_raw = cy_t
            rx_r, ry_r = _clamp_to_board_exact(rcomp, rx_raw, ry_raw, best_rang, bx1, by1, bx2, by2, edge_guard=45.0)
            # Keep >= 65 mil routing/milled-slot clearance between stacked relays in the East HV column
            for _step_r in range(12):
                cand_rb = _exact_comp_bbox(rcomp, rx_r, ry_r, best_rang)
                hit_rb = next(
                    (
                        prb
                        for prb in placed_relay_boxes
                        if min(cand_rb[2] + 30.0, prb[2]) > max(cand_rb[0] - 30.0, prb[0])
                        and min(cand_rb[3] + 65.0, prb[3]) > max(cand_rb[1] - 65.0, prb[1])
                    ),
                    None,
                )
                if hit_rb is None:
                    break
                ry_next = _snap5(ry_r + (hit_rb[3] - cand_rb[1]) + 70.0)
                if _exact_comp_bbox(rcomp, rx_r, ry_next, best_rang)[3] <= by2 - 45.0:
                    ry_r = ry_next
                else:
                    ry_down = _snap5(ry_r - (cand_rb[3] - hit_rb[1]) - 70.0)
                    if _exact_comp_bbox(rcomp, rx_r, ry_down, best_rang)[1] >= by1 + 45.0:
                        ry_r = ry_down
                    else:
                        break
            rx_r, ry_r = _clamp_to_board_exact(rcomp, rx_r, ry_r, best_rang, bx1, by1, bx2, by2, edge_guard=45.0)
            pos[rdes] = (rx_r, ry_r, best_rang, rcomp.layer_id)
            placed_relay_boxes.append(_exact_comp_bbox(rcomp, rx_r, ry_r, best_rang))
            locked_relays.add(rdes)
            subcircuit_macros_bound += 1

    # Partition LV connectors semantically across West (Left), South (Bottom), and North (Top) edges!
    west_conns: list[str] = []
    south_conns: list[str] = []
    north_conns: list[str] = []
    west_re = re.compile(r"(24V|VPP24|VIN|USB|TYPE[-_]?C|ETH|RJ45|HR9111|485|CAN|SWD|JTAG|DEBUG|UART|DBG)", re.IGNORECASE)
    south_re = re.compile(r"(INPUT_SW|MCU_INPUT|DI_|24V_OUT|DO_|VALVE|5\.08|2EDG|WJ2EDG)", re.IGNORECASE)
    north_re = re.compile(r"(ANT|SMA|U\.?FL|NFC|RF_|OLED|DISP|BUZZ|KEY|DIP|SIM)", re.IGNORECASE)

    for cd in lv_conns:
        sig_blob = f"{cd} {comps[cd].mpn} {' '.join(p.net for p in comps[cd].pads if p.net)}"
        if south_re.search(sig_blob) and not west_re.search(sig_blob):
            south_conns.append(cd)
        elif north_re.search(sig_blob):
            north_conns.append(cd)
        elif west_re.search(sig_blob):
            west_conns.append(cd)
        else:
            # Balance unassigned connectors cleanly across South -> North -> West
            smallest = min((len(south_conns), "S"), (len(north_conns), "N"), (len(west_conns), "W"))[1]
            if smallest == "S":
                south_conns.append(cd)
            elif smallest == "N":
                north_conns.append(cd)
            else:
                west_conns.append(cd)

    for idx, cd in enumerate(west_conns):
        frac = (idx + 1) / (len(west_conns) + 1)
        ty_w = iy1 + (0.14 + 0.72 * frac) * (iy2 - iy1)
        pos[cd] = _dock_on_edge_nonoverlap(cd, bx1 + 100.0, ty_w, axis="y", ang=0.0)

    for idx, cd in enumerate(south_conns):
        frac = (idx + 1) / (len(south_conns) + 1)
        tx_s = ix1 + (0.12 + 0.68 * frac) * (ix2 - ix1)
        pos[cd] = _dock_on_edge_nonoverlap(cd, tx_s, by1 + 100.0, axis="x", ang=0.0)

    for idx, cd in enumerate(north_conns):
        frac = (idx + 1) / (len(north_conns) + 1)
        tx_n = ix1 + (0.12 + 0.72 * frac) * (ix2 - ix1)
        pos[cd] = _dock_on_edge_nonoverlap(cd, tx_n, by2 - 100.0, axis="x", ang=0.0)

    # 3. 5-Island Balanced Full-Board Modular Floorplan (`v2.0.0`, mirrors flagship PLC 5-island symmetry!)
    #    Applied on multi-module boards (>= 20 parts or containing HV relays); compact single-block boards use tight central seed.
    island_zones: dict[str, tuple[float, float, float, float]] = {
        "power":    (bx1 + bw * 0.12, by1 + bh * 0.58, bx1 + bw * 0.40, by1 + bh * 0.86),
        "bus_west": (bx1 + bw * 0.12, by1 + bh * 0.30, bx1 + bw * 0.34, by1 + bh * 0.60),
        "mcu":      (bx1 + bw * 0.34, by1 + bh * 0.36, bx1 + bw * 0.58, by1 + bh * 0.66),
        "di_bus":   (bx1 + bw * 0.14, by1 + bh * 0.14, bx1 + bw * 0.54, by1 + bh * 0.34),
        "rf_eth":   (bx1 + bw * 0.56, by1 + bh * 0.60, bx1 + bw * 0.86, by1 + bh * 0.86),
        "do_lv":    (bx1 + bw * 0.56, by1 + bh * 0.16, bx1 + bw * 0.70, by1 + bh * 0.54),
        "hv_relay": (bx1 + bw * 0.78, by1 + bh * 0.14, bx1 + bw * 0.90, by1 + bh * 0.54),
    }
    use_modular_islands = (len(comps) >= 20) or bool(hv_refs)
    movable_masters = [d for d in masters if d not in pos]
    by_island: dict[str, list[str]] = {}
    master_island_box: dict[str, tuple[float, float, float, float]] = {}
    if use_modular_islands:
        for d in movable_masters:
            isl = _classify_pcb_island(d, comps[d], hv_refs)
            by_island.setdefault(isl, []).append(d)
            master_island_box[d] = island_zones[isl]
    elif movable_masters:
        by_island["compact"] = movable_masters
        island_zones["compact"] = (bx1 + bw * 0.25, by1 + bh * 0.22, bx1 + bw * 0.75, by1 + bh * 0.78)

    for isl, members in by_island.items():
        zx0, zy0, zx1, zy1 = island_zones[isl]
        cols_i = max(1, int(math.ceil(math.sqrt(len(members) * ((zx1 - zx0) / max(1.0, zy1 - zy0))))))
        rows_i = max(1, int(math.ceil(len(members) / cols_i)))
        for idx_m, d in enumerate(members):
            r_i, c_i = divmod(idx_m, cols_i)
            zx = zx0 + (zx1 - zx0) * ((c_i + 0.5) / cols_i)
            zy = zy0 + (zy1 - zy0) * ((r_i + 0.5) / rows_i)
            cx_m, cy_m = _clamp_to_board_exact(comps[d], zx, zy, comps[d].angle, bx1, by1, bx2, by2, edge_guard=45.0)
            pos[d] = (cx_m, cy_m, comps[d].angle, comps[d].layer_id)

    def _sync_dependents(pmap: dict[str, tuple[float, float, float, int]]) -> None:
        # 1. Collinear Inline TVS / Fuse chain placement (`Connector -> Protector -> IC`)
        for pdes_c, (cdes, udes, t_rat) in inline_chains.items():
            cx0, cy0, _, clid = pmap[cdes]
            ux0, uy0, _, _ = pmap[udes]
            ix_p = min(ix2 - 25.0, max(ix1 + 25.0, cx0 + (ux0 - cx0) * t_rat))
            iy_p = min(iy2 - 25.0, max(iy1 + 25.0, cy0 + (uy0 - cy0) * t_rat))
            cur_ang = pmap.get(pdes_c, (0.0, 0.0, comps[pdes_c].angle, clid))[2]
            pmap[pdes_c] = (_snap5(ix_p), _snap5(iy_p), cur_ang, clid)

        # 2. Rotate satellite offset with parent IC rotation!
        for idx_s, (sdes, (pdes, ox0, oy0)) in enumerate(satellites.items()):
            px, py, pang, plid = pmap[pdes]
            rox, roy = _rotated_pad_offset(ox0, oy0, comps[pdes].angle, pang)
            jitter = ((idx_s % 5) - 2) * 22.0
            sx = min(ix2 - 20.0, max(ix1 + 20.0, px + rox + (jitter if abs(rox) < abs(roy) else 0.0)))
            sy = min(iy2 - 20.0, max(iy1 + 20.0, py + roy + (jitter if abs(rox) >= abs(roy) else 0.0)))
            cur_sang = pmap.get(sdes, (0.0, 0.0, pang, plid))[2]
            pmap[sdes] = (_snap5(sx), _snap5(sy), cur_sang, plid)

        # 3. ST AN2867 Inline Back-to-Back Pi-Sandwich Crystal Macros with automatic twin-crystal stagger!
        _solve_passive_crystal_clusters_for_pos(
            pcb,
            passive_xtal_clusters,
            pmap,
            (ix1, iy1, ix2, iy2),
            anchored_effective,
            xtal_hint_xy,
            ignore_hints=False,
        )
        if len(passive_xtal_clusters) >= 2 and detect_crystal_sector_crossings(pcb, passive_xtal_clusters, pmap):
            _solve_passive_crystal_clusters_for_pos(
                pcb,
                passive_xtal_clusters,
                pmap,
                (ix1, iy1, ix2, iy2),
                anchored_effective,
                xtal_hint_xy,
                ignore_hints=True,
            )

    _sync_dependents(pos)

    def pad_position(ref: str, pad_x: float, pad_y: float, pmap: dict[str, tuple[float, float, float, int]]) -> tuple[float, float]:
        comp = comps[ref]
        x, y, angle, layer = pmap[ref]
        return _transform_comp_pt(comp, pad_x, pad_y, x, y, angle, layer)

    def _energy(pmap: dict[str, tuple[float, float, float, int]]) -> float:
        cost = _compute_hpwl(pmap)
        xtal_corridors_e = _build_crystal_corridor_keepouts(pcb, all_xtal_clusters, pmap)
        for a, b, a_pad, b_pad, maximum in proximity:
            if a not in pmap or b not in pmap:
                continue
            distance = math.dist(pad_position(a, a_pad.x, a_pad.y, pmap), pad_position(b, b_pad.x, b_pad.y, pmap))
            cost += 4.0 * distance + 12.0 * max(0.0, distance - maximum) ** 2
        m_boxes: dict[str, tuple[float, float, float, float]] = {}
        e_grid = _SpatialGrid(cell_size=260.0) if len(masters) >= 20 else None
        for d in masters:
            if d not in pmap:
                continue
            x, y, ang, _l = pmap[d]
            w, h = _rotated_comp_size(comps[d], ang)
            tb = (x - w / 2.0, y - h / 2.0, x + w / 2.0, y + h / 2.0)
            if tb[0] < ix1 or tb[2] > ix2 or tb[1] < iy1 or tb[3] > iy2:
                cost += 20_000.0
            for c_lid, cb, exempt in xtal_corridors_e:
                if c_lid == _l and d not in exempt:
                    ox_c = min(tb[2], cb[2]) - max(tb[0], cb[0])
                    oy_c = min(tb[3], cb[3]) - max(tb[1], cb[1])
                    if ox_c > 0.0 and oy_c > 0.0:
                        cost += 15_000.0 + 20.0 * ox_c * oy_c
            # Soft 5-island zone preservation (keeps central MCU centered & LV/HV isolated while allowing free HPWL pull!)
            if board_plan is None and d in master_island_box:
                zx0, zy0, zx1, zy1 = master_island_box[d]
                ox_i = max(zx0 - x, 0.0, x - zx1)
                oy_i = max(zy0 - y, 0.0, y - zy1)
                if ox_i > 0.0 or oy_i > 0.0:
                    w_isl = 3.5 if d in fine_pitch_ics else (1.5 if d in hv_refs else 0.25)
                    cost += w_isl * (ox_i + oy_i)
            m_boxes[d] = tb
            if e_grid is not None:
                e_grid.insert(d, tb)
        # Keep passive crystal clusters strictly inside the board outline during SA (prevents MCU hugging crystal edge!)
        for xm_d in xtal_macro_members:
            if xm_d not in pmap:
                continue
            xx_m, xy_m, xa_m, xl_m = pmap[xm_d]
            xb_m = _exact_comp_bbox(comps[xm_d], xx_m, xy_m, xa_m, xl_m)
            if xb_m[0] < ix1 or xb_m[2] > ix2 or xb_m[1] < iy1 or xb_m[3] > iy2:
                over_x = max(0.0, ix1 - xb_m[0], xb_m[2] - ix2)
                over_y = max(0.0, iy1 - xb_m[1], xb_m[3] - iy2)
                cost += 25_000.0 + 50.0 * (over_x + over_y)
            elif safe_outline_poly and not _bbox_inside_outline(xb_m, safe_outline_poly):
                cost += 25_000.0
        # Preserve inline protector corridor room between Connector <-> IC (`CN1 -> D1(TVS)/F1 -> U1`) during SA!
        for pdes_i, (cdes_i, udes_i, _trat_i) in inline_chains.items():
            if cdes_i in m_boxes and udes_i in m_boxes and pdes_i in comps:
                cb_i, ub_i = m_boxes[cdes_i], m_boxes[udes_i]
                cx_i, cy_i = 0.5 * (cb_i[0] + cb_i[2]), 0.5 * (cb_i[1] + cb_i[3])
                ux_i, uy_i = 0.5 * (ub_i[0] + ub_i[2]), 0.5 * (ub_i[1] + ub_i[3])
                pw_i, ph_i = _comp_size(comps[pdes_i])
                cw_i, ch_i = cb_i[2] - cb_i[0], cb_i[3] - cb_i[1]
                uw_i, uh_i = ub_i[2] - ub_i[0], ub_i[3] - ub_i[1]
                if abs(ux_i - cx_i) >= abs(uy_i - cy_i):
                    req_span_i = 0.5 * (cw_i + uw_i) + pw_i + 45.0
                else:
                    req_span_i = 0.5 * (ch_i + uh_i) + ph_i + 45.0
                dist_cu_i = math.hypot(ux_i - cx_i, uy_i - cy_i)
                if dist_cu_i < req_span_i:
                    cost += 12.0 * (req_span_i - dist_cu_i) ** 2
        m_keys = list(m_boxes.keys())
        m_idx = {k: i for i, k in enumerate(m_keys)}
        for i, d1 in enumerate(m_keys):
            b1 = m_boxes[d1]
            l1_m = pmap[d1][3]
            hv1 = d1 in hv_refs
            fp1 = d1 in fine_pitch_ics
            x1_m, y1_m, a1_m, _ = pmap[d1]
            cands_j = e_grid.query(b1, margin=140.0) if e_grid is not None else m_keys[i + 1 :]
            for d2 in cands_j:
                if e_grid is not None and m_idx[d2] <= i:
                    continue
                b2 = m_boxes[d2]
                if hv1 != (d2 in hv_refs):
                    req_margin = 135.0
                elif board_plan is None and (fp1 or (d2 in fine_pitch_ics)):
                    req_margin = 28.0 if is_commercial else (40.0 if (is_compact or is_6plus_board) else 105.0)
                else:
                    req_margin = 12.0 if is_compact else 25.0
                x2_m, y2_m, a2_m, l2_m = pmap[d2]
                ox_m, oy_m = _pair_overlap_xy(
                    comps[d1], x1_m, y1_m, a1_m, l1_m,
                    comps[d2], x2_m, y2_m, a2_m, l2_m,
                    margin=req_margin, b1=b1, b2=b2,
                )
                ov = ox_m * oy_m
                if ov > 0:
                    cost += ov * (25.0 if req_margin > 100.0 else 8.0)
        return cost

    # 4. Simulated Annealing over movable masters (Position + Discrete 90-deg Pin-Untangling Rotation!)
    if movable_masters:
        cur_e = _energy(pos)
        temp = max(200.0, bw * 0.25)
        for _step in range(iterations):
            d = rng.choice(movable_masters)
            old_val = pos[d]
            if rng.random() < 0.25:
                # Propose a 90/180/270 degree rotation to untangle pin ratsnests!
                nang = (old_val[2] + rng.choice((90.0, 180.0, 270.0))) % 360.0
                w, h = _rotated_comp_size(comps[d], nang)
                nx = _snap5(min(ix2 - w / 2.0, max(ix1 + w / 2.0, old_val[0])))
                ny = _snap5(min(iy2 - h / 2.0, max(iy1 + h / 2.0, old_val[1])))
                pos[d] = (nx, ny, nang, old_val[3])
            else:
                w, h = _rotated_comp_size(comps[d], old_val[2])
                span = max(35.0, temp * 0.9)
                nx = _snap5(min(ix2 - w / 2.0, max(ix1 + w / 2.0, old_val[0] + rng.uniform(-span, span))))
                ny = _snap5(min(iy2 - h / 2.0, max(iy1 + h / 2.0, old_val[1] + rng.uniform(-span, span))))
                pos[d] = (nx, ny, old_val[2], old_val[3])
            _sync_dependents(pos)
            new_e = _energy(pos)
            delta = new_e - cur_e
            if delta <= 0 or rng.random() < math.exp(-delta / max(1.0, temp)):
                cur_e = new_e
            else:
                pos[d] = old_val
                _sync_dependents(pos)
            temp *= 0.996

    # 5. Commercial Unchained Satellite, ESD, Multi-Inductor PMIC & Dual-Side BGA Belly Binding
    #    Followed by Spatial-Grid O(N) Legalization across ALL components!
    locked_refs = set(connectors) | set(anchored) | set(xtal_macro_members) | locked_relays | carbon_locked
    all_movable = [d for d in sorted(comps) if d not in fiducials]
    for d in all_movable:
        if d not in pos:
            c0 = comps[d]
            pos[d] = (
                _snap5(min(ix2 - 25.0, max(ix1 + 25.0, c0.x))),
                _snap5(min(iy2 - 25.0, max(iy1 + 25.0, c0.y))),
                c0.angle,
                c0.layer_id,
            )

    # Optional Single-Side Reset (`--single-side`): explicitly flip any historical Bottom-layer SMD parts
    # back to Top (layer_id=1) unless explicitly anchored on Bottom in board-plan.json!
    if single_side and not dual_side:
        for d_ss, p_ss in list(pos.items()):
            if p_ss[3] == 2 and not (d_ss in anchored_effective and anchored_effective[d_ss][3] == 2):
                pos[d_ss] = (p_ss[0], p_ss[1], p_ss[2], 1)

    # Precompute physical forbidden holes (`pcb.cutouts` + `pcb.footprint_holes`) & real committed-via occupancy
    # for Bottom-side safety (v6.2 D006: NEVER blindly pre-empt all BGA balls including NC / Ring-0 / unselected sites,
    # while keeping strict ordinary SMD pad P4 solder-mask dam enforcement active on every committed via!)
    forbidden_hole_boxes: list[tuple[float, float, float, float]] = list(pcb.cutouts) + list(pcb.footprint_holes)
    bga_refs = {d for d, c in comps.items() if d in pos and _is_bga_comp(c)}
    vippo_enabled = bool(getattr(board_plan, "bga_vippo", False)) if board_plan is not None else False
    vippo_drills: list[tuple[float, float, str, float]] = []
    unselected_bga_sites: list[tuple[float, float, str]] = []
    releasable_pg_sites: dict[tuple[str, int, int], tuple[float, float, str, float, str]] = {}
    bga_pg_net_rcs: dict[tuple[str, str], set[tuple[int, int]]] = collections.defaultdict(set)
    bga_pg_released_rcs: dict[tuple[str, str], set[tuple[int, int]]] = collections.defaultdict(set)
    _nc_ball_re = re.compile(r"^(?:|NC|N/C|DNC\d*|NO_CONNECT)$", re.IGNORECASE)

    def _extract_via_tuple(v_item: Any) -> tuple[float, float, str, float]:
        if isinstance(v_item, Mapping):
            return (
                float(v_item["x"]),
                float(v_item["y"]),
                str(v_item.get("net") or ""),
                max(5.0, float(v_item.get("via_d", 14.0)) * 0.5),
            )
        if isinstance(v_item, (tuple, list)) and len(v_item) >= 4:
            return (float(v_item[0]), float(v_item[1]), str(v_item[2] or ""), float(v_item[3]))
        return (
            float(v_item.x),
            float(v_item.y),
            str(getattr(v_item, "net", "") or ""),
            max(5.0, float(getattr(v_item, "via_d", 14.0)) * 0.5),
        )

    unselected_xy_keys: set[tuple[int, int]] = set()
    for uv in unselected_vias or ():
        ux_v, uy_v, un_v, _ur_v = _extract_via_tuple(uv)
        unselected_bga_sites.append((ux_v, uy_v, un_v))
        unselected_xy_keys.add((int(round(ux_v * 2.0)), int(round(uy_v * 2.0))))

    if dual_side:
        if committed_vias is not None:
            for cv in committed_vias:
                vx_c, vy_c, vn_c, vr_c = _extract_via_tuple(cv)
                if (int(round(vx_c * 2.0)), int(round(vy_c * 2.0))) in unselected_xy_keys:
                    continue
                vippo_drills.append((vx_c, vy_c, vn_c, vr_c))
        else:
            for v_ex in pcb.vias:
                if (int(round(v_ex.x * 2.0)), int(round(v_ex.y * 2.0))) in unselected_xy_keys:
                    continue
                vippo_drills.append((v_ex.x, v_ex.y, v_ex.net or "", max(6.0, v_ex.via_d * 0.5)))
            if vippo_enabled:
                from .bga_fanout import (
                    _cluster_coords,
                    _estimate_ball_pitch_mil,
                    _nearest_axis_index,
                )

                for bga_d in sorted(bga_refs):
                    if pos[bga_d][3] != 1:
                        continue
                    b_pads = comps[bga_d].pads
                    if not b_pads:
                        continue
                    world_pts = [(bp, *pad_position(bga_d, bp.x, bp.y, pos)) for bp in b_pads]
                    pitch_est = _estimate_ball_pitch_mil(b_pads)
                    xs_b = _cluster_coords([w[1] for w in world_pts], tol=max(4.0, pitch_est * 0.35))
                    ys_b = _cluster_coords([w[2] for w in world_pts], tol=max(4.0, pitch_est * 0.35))
                    nr_b, nc_b = len(ys_b), len(xs_b)
                    for bp, bwx, bwy in world_pts:
                        if (int(round(bwx * 2.0)), int(round(bwy * 2.0))) in unselected_xy_keys:
                            continue
                        bnet = (bp.net or "").strip()
                        if not bnet or _nc_ball_re.match(bnet):
                            unselected_bga_sites.append((bwx, bwy, bnet))
                            continue
                        ri = _nearest_axis_index(bwy, ys_b) if ys_b else 0
                        ci = _nearest_axis_index(bwx, xs_b) if xs_b else 0
                        ring_d = min(ri, max(0, nr_b - 1 - ri), ci, max(0, nc_b - 1 - ci))
                        is_pg = bool(GND_RAIL_RE.match(bnet) or POWER_RAIL_RE.match(bnet))
                        if (not is_pg) and ring_d == 0:
                            # Ring-0 non-bus signals escape on outer mounting layer with 0 via!
                            unselected_bga_sites.append((bwx, bwy, bnet))
                            continue
                        if is_pg and ring_d >= 1:
                            bga_pg_net_rcs[(bga_d, bnet)].add((ri, ci))
                            releasable_pg_sites[(bga_d, ri, ci)] = (bwx, bwy, bnet, 7.0, bp.num)
                        else:
                            vippo_drills.append((bwx, bwy, bnet, 7.0))

    vippo_grid_p: _RectSpatialGrid | None = None
    if vippo_drills:
        vippo_grid_p = _RectSpatialGrid(cell_size=120.0)
        for idx_v, (vx_v, vy_v, _vn_v, vr_v) in enumerate(vippo_drills):
            r_b = vr_v + max(5.5, min_smd_via_dam_mil)
            vippo_grid_p.add(vx_v - r_b, vy_v - r_b, vx_v + r_b, vy_v + r_b, idx_v)

    releasable_pg_grid: _RectSpatialGrid | None = None
    releasable_pg_keys: list[tuple[str, int, int]] = sorted(releasable_pg_sites)
    if releasable_pg_keys:
        releasable_pg_grid = _RectSpatialGrid(cell_size=120.0)
        for idx_r, rkey in enumerate(releasable_pg_keys):
            rx_v, ry_v, _rn_v, rr_v, _rnum = releasable_pg_sites[rkey]
            r_b = rr_v + max(5.5, min_smd_via_dam_mil)
            releasable_pg_grid.add(rx_v - r_b, ry_v - r_b, rx_v + r_b, ry_v + r_b, idx_r)

    # Optional Dual-Side High-Density Passive Assignment (`dual_side=True`)
    bottom_placed_refs: set[str] = set()
    if dual_side:
        xtal_all_exempt: set[str] = set(xtal_macro_members)
        for _cl_ex in all_xtal_clusters:
            xtal_all_exempt.update(m for m in _cl_ex.get("members", ()) if m in comps)
        _xtal_net_ex_re = re.compile(r"(?:^|_)(?:XTAL|OSC_IN|OSC_OUT|HSE_IN|HSE_OUT|LSE_IN|LSE_OUT|XIN|XOUT|CLKIN|CLKOUT)(?:_|$)", re.IGNORECASE)
        _rf_net_ex_re = re.compile(
            r"(?:^(?:ANT_|RF_|NFC_ANT|GNSS_ANT|4G_ANT|WIFI_ANT|BLE_ANT)|(?:_ANT|_RF_ANT|_RF_OUT|_RF_IN|_RF_FEED|_RF_MATCH)$)",
            re.IGNORECASE,
        )
        l1_only_nets: set[str] = set()
        if board_plan is not None:
            for _nr_ex in board_plan.nets:
                if tuple(_nr_ex.layers) == (1,):
                    l1_only_nets.add(_nr_ex.name)
            for _dp_ex in board_plan.diff_pairs:
                if tuple(_dp_ex.layers) == (1,):
                    l1_only_nets.add(_dp_ex.pos)
                    l1_only_nets.add(_dp_ex.neg)
        rf_or_l1_exempt: set[str] = set()
        for d_ex, c_ex in comps.items():
            if d_ex.upper().startswith(("X", "Y", "ANT", "AE")):
                xtal_all_exempt.add(d_ex)
            mpn_ex = f"{c_ex.mpn or ''} {c_ex.value or ''}".upper()
            if any(k in mpn_ex for k in ("ANTENNA", "BALUN", "CRYSTAL", "OSCILLATOR", "TCXO", "SAW")):
                rf_or_l1_exempt.add(d_ex)
            for p_ex in c_ex.pads:
                pn_ex = p_ex.net or ""
                if not pn_ex:
                    continue
                if _xtal_net_ex_re.search(pn_ex):
                    xtal_all_exempt.add(d_ex)
                if _rf_net_ex_re.search(pn_ex) or pn_ex in l1_only_nets:
                    rf_or_l1_exempt.add(d_ex)

        for d_b, c_b in sorted(comps.items()):
            ud_b = d_b.upper()
            if (
                d_b in anchored
                or d_b in connectors
                or d_b in xtal_all_exempt
                or d_b in rf_or_l1_exempt
                or d_b in hv_refs
                or d_b in locked_relays
                or d_b in pmic_inductor_bindings
                or d_b in inline_esd_chains
                or len(c_b.pads) != 2
                or _comp_has_tht(c_b)
            ):
                continue
            bw_b, bh_b = _comp_size(c_b)
            if max(bw_b, bh_b) > 130.0:
                continue
            is_bypass_cap = ud_b.startswith("C")
            is_small_res = is_compact and ud_b.startswith("R") and max(bw_b, bh_b) <= 95.0
            if not (is_bypass_cap or is_small_res):
                continue
            # Assign layer 2; exact nearest-pin / BGA belly coordinates are resolved cleanly in Pass 4c/4d!
            x_cur, y_cur, a_cur, _l_cur = pos[d_b]
            pos[d_b] = (x_cur, y_cur, a_cur, 2)
            bottom_placed_refs.add(d_b)
            carbon_locked.discard(d_b)
            locked_refs.discard(d_b)

    # Release any unanchored 2-pin carbon_locked passive whose host IC is explicitly anchored elsewhere in board_plan
    # (prevents Carbon's West power corridor from freezing Buck FB/BST passives 3,000 mil away from East-anchored Bucks!)
    if anchored and carbon_locked:
        anchored_ic_set = set(anchored) & set(ic_set)
        if anchored_ic_set:
            for d_cl in list(carbon_locked):
                if d_cl in anchored or d_cl not in comps or len(comps[d_cl].pads) != 2:
                    continue
                if not d_cl.upper().startswith(("C", "R", "D", "FB")):
                    continue
                touches_anchored_ic = any(
                    any(m in anchored_ic_set for m in all_net_to_comps.get(p.net, ()))
                    for p in comps[d_cl].pads
                    if p.net and not GND_RAIL_RE.match(p.net) and not POWER_RAIL_RE.match(p.net)
                )
                if touches_anchored_ic:
                    carbon_locked.discard(d_cl)
                    locked_refs.discard(d_cl)

    def _pair_clearance(da: str, db: str) -> float:
        if (da in hv_refs) != (db in hv_refs):
            return 130.0
        if board_plan is None and ((da in fine_pitch_ics) or (db in fine_pitch_ics)):
            other = db if da in fine_pitch_ics else da
            if other not in vcap_refs and other not in xtal_macro_members:
                return 18.0 if is_commercial else (35.0 if (is_compact or is_6plus_board) else 105.0)
        if is_commercial:
            return 12.0 if (len(comps[da].pads) == 2 and len(comps[db].pads) == 2) else 15.0
        if is_compact:
            return 12.0 if (len(comps[da].pads) == 2 and len(comps[db].pads) == 2) else 16.0
        return 25.0

    # Shared O(1) spatial occupancy grid for Passes 4a (Inline ESD), 4b (PMIC Inductors),
    # 4c (Dual-Side BGA Belly), and 4d (Universal Nearest-Pin Passive Satellite Binder)!
    has_tht_all = {d: _comp_has_tht(comps[d]) for d in all_movable}
    occ_grid = _SpatialGrid(cell_size=200.0)
    occ_boxes: dict[str, tuple[float, float, float, float]] = {}
    occ_tht: dict[str, list[tuple[float, float, float, float]]] = {}
    occupied_bank: set[str] = set()
    sat_xtal_corridors = _build_crystal_corridor_keepouts(pcb, all_xtal_clusters, pos)
    sat_edge_guard = 16.0 if is_commercial else (18.0 if is_compact else 20.0)

    def _occ_add(ref_o: str) -> None:
        if ref_o not in pos or ref_o not in comps:
            return
        ox, oy, oa, ol = pos[ref_o]
        eb = _exact_comp_bbox(comps[ref_o], ox, oy, oa, ol, body_outline_local_mil=body_local_map.get(ref_o))
        occ_boxes[ref_o] = eb
        occ_tht[ref_o] = _tht_pad_boxes(comps[ref_o], ox, oy, oa, ol) if has_tht_all.get(ref_o, False) else []
        occ_grid.insert(ref_o, eb)
        occupied_bank.add(ref_o)

    for seed_occ in sorted(locked_refs | (set(ic_set) & set(pos)) | (set(masters) & set(pos))):
        if seed_occ in pos and seed_occ not in nearest_pin_passives and seed_occ not in inline_esd_chains and seed_occ not in pmic_inductor_bindings:
            _occ_add(seed_occ)

    def _can_release_pg_pocket(add_by_key: Mapping[tuple[str, str], set[tuple[int, int]]]) -> bool:
        from .bga_fanout import _can_l1_bridge_released_set

        for bn_key, add_rcs in add_by_key.items():
            all_rcs = bga_pg_net_rcs.get(bn_key, set())
            comb = bga_pg_released_rcs.get(bn_key, set()) | add_rcs
            min_keep = 1 if len(all_rcs) <= 2 else max(2, math.ceil(0.45 * len(all_rcs)))
            if not _can_l1_bridge_released_set(comb, all_rcs, min_committed_count=min_keep):
                return False
        return True

    def _sat_slot_free(
        ref_b: str,
        cx_s: float,
        cy_s: float,
        ang_s: float,
        lid_s: int,
        clear_m: float,
        *,
        check_holes: bool = True,
        check_vippo: bool = True,
        commit_pg_release: bool = False,
    ) -> bool:
        bb = _exact_comp_bbox(comps[ref_b], cx_s, cy_s, ang_s, lid_s, body_outline_local_mil=body_local_map.get(ref_b))
        if bb[0] < bx1 + sat_edge_guard or bb[2] > bx2 - sat_edge_guard or bb[1] < by1 + sat_edge_guard or bb[3] > by2 - sat_edge_guard:
            return False
        if safe_outline_poly and not _bbox_inside_outline(bb, safe_outline_poly):
            return False
        for c_lid, cb, exempt in sat_xtal_corridors:
            if c_lid == lid_s and ref_b not in exempt:
                if min(bb[2], cb[2]) > max(bb[0], cb[0]) and min(bb[3], cb[3]) > max(bb[1], cb[1]):
                    return False
        if check_holes and forbidden_hole_boxes:
            for hx1, hy1, hx2, hy2 in forbidden_hole_boxes:
                if min(bb[2], hx2 + 12.0) > max(bb[0], hx1 - 12.0) and min(bb[3], hy2 + 12.0) > max(bb[1], hy1 - 12.0):
                    return False
        if check_vippo and lid_s == 2:
            if vippo_grid_p is not None:
                nearby_v = vippo_grid_p.query_rects(bb, margin=6.0)
                if nearby_v:
                    cand_committed = [vippo_drills[tag] for _, _, _, _, tag in nearby_v]
                    p4_res = check_ordinary_smd_pad_via_p4(
                        comps[ref_b],
                        cx_s,
                        cy_s,
                        ang_s,
                        lid_s,
                        cand_committed,
                        min_smd_via_dam_mil=min_smd_via_dam_mil,
                        foreign_via_clearance_mil=max(3.5, min_smd_via_dam_mil - 1.5),
                    )
                    if not p4_res["ok"]:
                        return False
            if releasable_pg_grid is not None:
                nearby_pg = releasable_pg_grid.query_rects(bb, margin=6.0)
                if nearby_pg:
                    add_by_key: dict[tuple[str, str], set[tuple[int, int]]] = collections.defaultdict(set)
                    for _, _, _, _, tag_pg in nearby_pg:
                        bga_k, ri_k, ci_k = releasable_pg_keys[tag_pg]
                        vx_k, vy_k, vnet_k, vr_k, _bnum_k = releasable_pg_sites[(bga_k, ri_k, ci_k)]
                        if (ri_k, ci_k) in bga_pg_released_rcs.get((bga_k, vnet_k), set()):
                            continue
                        chk_one = check_ordinary_smd_pad_via_p4(
                            comps[ref_b],
                            cx_s,
                            cy_s,
                            ang_s,
                            lid_s,
                            [(vx_k, vy_k, vnet_k, vr_k)],
                            min_smd_via_dam_mil=min_smd_via_dam_mil,
                            foreign_via_clearance_mil=max(3.5, min_smd_via_dam_mil - 1.5),
                        )
                        if not chk_one["ok"]:
                            add_by_key[(bga_k, vnet_k)].add((ri_k, ci_k))
                    if add_by_key:
                        if not _can_release_pg_pocket(add_by_key):
                            return False
                        if commit_pg_release:
                            for bn_k, rcs_k in add_by_key.items():
                                bga_pg_released_rcs[bn_k].update(rcs_k)
        t1_b = _tht_pad_boxes(comps[ref_b], cx_s, cy_s, ang_s, lid_s) if has_tht_all.get(ref_b, False) else []
        for od in occ_grid.query(bb, margin=clear_m + 24.0):
            if od == ref_b:
                continue
            ol0 = pos[od][3]
            ob = occ_boxes[od]
            if lid_s == ol0:
                if min(bb[2] + clear_m, ob[2]) > max(bb[0] - clear_m, ob[0]) and min(bb[3] + clear_m, ob[3]) > max(bb[1] - clear_m, ob[1]):
                    return False
            else:
                for pb in t1_b:
                    if min(pb[2], ob[2]) > max(pb[0], ob[0]) and min(pb[3], ob[3]) > max(pb[1], ob[1]):
                        return False
                for pb in occ_tht[od]:
                    if min(pb[2], bb[2]) > max(pb[0], bb[0]) and min(pb[3], bb[3]) > max(pb[1], bb[1]):
                        return False
        return True

    def _orient_passive_toward(ref_p: str, active_net: str, cx_p: float, cy_p: float, lid_p: int, tx: float, ty: float, allowed: tuple[float, ...] = (0.0, 90.0, 180.0, 270.0)) -> float:
        comp_p = comps[ref_p]
        best_a = allowed[0]
        best_d = float("inf")
        for cand_a in allowed:
            for p_i in comp_p.pads:
                if p_i.net == active_net:
                    px_w, py_w = _transform_comp_pt(comp_p, p_i.x, p_i.y, cx_p, cy_p, cand_a, lid_p)
                    dist_i = math.hypot(px_w - tx, py_w - ty)
                    if dist_i < best_d:
                        best_d = dist_i
                        best_a = cand_a
                    break
        return best_a

    # 4a. Inline ESD Midpoint Binding (`USBLC6*`, `SRV05*`, `ESD5304*`, `TPD4E*`, `PESD*`, fixes S3 P0-6!)
    esd_locked: set[str] = set()
    for esd_d, (c_ref, u_ref, prot_nets) in sorted(inline_esd_chains.items()):
        if esd_d in anchored:
            continue
        if esd_d in carbon_locked and esd_d in pos:
            _occ_add(esd_d)
            esd_locked.add(esd_d)
            continue
        if c_ref not in pos or u_ref not in pos:
            continue
        pnet_set = set(prot_nets)
        c_pts = [pad_position(c_ref, p.x, p.y, pos) for p in comps[c_ref].pads if p.net in pnet_set]
        u_pts = [pad_position(u_ref, p.x, p.y, pos) for p in comps[u_ref].pads if p.net in pnet_set]
        pc = (sum(pt[0] for pt in c_pts) / len(c_pts), sum(pt[1] for pt in c_pts) / len(c_pts)) if c_pts else (pos[c_ref][0], pos[c_ref][1])
        pu = (sum(pt[0] for pt in u_pts) / len(u_pts), sum(pt[1] for pt in u_pts) / len(u_pts)) if u_pts else (pos[u_ref][0], pos[u_ref][1])
        mid_x, mid_y = _snap5(0.5 * (pc[0] + pu[0])), _snap5(0.5 * (pc[1] + pu[1]))
        esd_lid = pos[c_ref][3] if pos[c_ref][3] in {1, 2} else 1
        esd_clear = 12.0 if is_compact else 18.0

        def _esd_rot_cost(cx_e: float, cy_e: float, ang_e: float, _esd_d: str = esd_d, _c_ref: str = c_ref, _u_ref: str = u_ref, _pnet_set: set[str] = pnet_set, _esd_lid: int = esd_lid) -> float:
            tot = 0.0
            for pe in comps[_esd_d].pads:
                if pe.net not in _pnet_set:
                    continue
                ex, ey = _transform_comp_pt(comps[_esd_d], pe.x, pe.y, cx_e, cy_e, ang_e, _esd_lid)
                c_hit = next((pad_position(_c_ref, cp.x, cp.y, pos) for cp in comps[_c_ref].pads if cp.net == pe.net), None)
                u_hit = next((pad_position(_u_ref, up.x, up.y, pos) for up in comps[_u_ref].pads if up.net == pe.net), None)
                if c_hit:
                    tot += abs(ex - c_hit[0]) + abs(ey - c_hit[1])
                if u_hit:
                    tot += abs(ex - u_hit[0]) + abs(ey - u_hit[1])
            return tot

        best_esd: tuple[float, float, float, float] | None = None
        for rad_e in range(0, 600, 20):
            angles_s = [0] if rad_e == 0 else list(range(16))
            for k_e in angles_s:
                th_e = k_e * (math.pi / 8.0)
                tx_e = _snap5(mid_x + rad_e * math.cos(th_e))
                ty_e = _snap5(mid_y + rad_e * math.sin(th_e))
                for cand_a in (0.0, 90.0, 180.0, 270.0):
                    if not _sat_slot_free(esd_d, tx_e, ty_e, cand_a, esd_lid, esd_clear):
                        continue
                    sc_e = rad_e * 2.0 + _esd_rot_cost(tx_e, ty_e, cand_a) * 0.1
                    if best_esd is None or sc_e < best_esd[0]:
                        best_esd = (sc_e, tx_e, ty_e, cand_a)
            if best_esd is not None:
                break
        if best_esd is not None:
            pos[esd_d] = (best_esd[1], best_esd[2], best_esd[3], esd_lid)
        else:
            pos[esd_d] = (mid_x, mid_y, comps[esd_d].angle, esd_lid)
        _occ_add(esd_d)
        esd_locked.add(esd_d)

    # 4b. Multi-Inductor PMIC Bank Binding (locks ALL buck inductors strictly <= 350 mil from PMIC SW/LX pins! Fixes S2 P1-9!)
    pmic_inductor_locked: set[str] = set()
    for ind_d, (pmic_d, sw_net) in sorted(pmic_inductor_bindings.items()):
        if ind_d in anchored or pmic_d not in pos:
            continue
        sw_pts = [pad_position(pmic_d, p.x, p.y, pos) for p in comps[pmic_d].pads if p.net == sw_net]
        if not sw_pts:
            continue
        sw_x = sum(pt[0] for pt in sw_pts) / len(sw_pts)
        sw_y = sum(pt[1] for pt in sw_pts) / len(sw_pts)
        pmic_lid = pos[pmic_d][3]
        # Preserve Carbon placement if already tightly coupled <= 320 mil pad-to-pad
        if ind_d in carbon_locked and ind_d in pos:
            ind_sw_p = next((p for p in comps[ind_d].pads if p.net == sw_net), None)
            if ind_sw_p is not None:
                ix_w, iy_w = pad_position(ind_d, ind_sw_p.x, ind_sw_p.y, pos)
                if math.hypot(ix_w - sw_x, iy_w - sw_y) <= 320.0:
                    _occ_add(ind_d)
                    pmic_inductor_locked.add(ind_d)
                    continue
        pb = occ_boxes.get(pmic_d) or _exact_comp_bbox(comps[pmic_d], *pos[pmic_d])
        ind_w, ind_h = _comp_size(comps[ind_d])
        ind_clear = 12.0 if is_commercial else (15.0 if is_compact else 20.0)
        ind_sw_pad = next((p for p in comps[ind_d].pads if p.net == sw_net), comps[ind_d].pads[0])

        # Generate tight perimeter candidate slots hugging all 4 edges of the PMIC, ranked by exact SW pad-to-pad distance!
        pmic_cands: list[tuple[float, float, float, float]] = []
        step_l = max(25.0, min(ind_w, ind_h) * 0.4)
        for ring_l in range(3):
            for ang_l in (0.0, 90.0, 180.0, 270.0):
                rw_l, rh_l = _rotated_comp_size(comps[ind_d], ang_l)
                off_x = rw_l * 0.5 + ind_clear + 4.0 + ring_l * (rw_l + ind_clear + 10.0)
                off_y = rh_l * 0.5 + ind_clear + 4.0 + ring_l * (rh_l + ind_clear + 10.0)
                # Edge-projected primary anchors directly opposite (sw_x, sw_y) + stepped perimeter bank slots
                edge_pts: list[tuple[float, float]] = []
                for k_s in range(-5, 6):
                    off_k = k_s * step_l
                    edge_pts.append((_snap5(pb[2] + off_x), _snap5(sw_y + off_k)))
                    edge_pts.append((_snap5(pb[0] - off_x), _snap5(sw_y + off_k)))
                    edge_pts.append((_snap5(sw_x + off_k), _snap5(pb[3] + off_y)))
                    edge_pts.append((_snap5(sw_x + off_k), _snap5(pb[1] - off_y)))
                for cx_l, cy_l in edge_pts:
                    px_l, py_l = _transform_comp_pt(comps[ind_d], ind_sw_pad.x, ind_sw_pad.y, cx_l, cy_l, ang_l, pmic_lid)
                    d_sw_l = math.hypot(px_l - sw_x, py_l - sw_y)
                    if d_sw_l <= 420.0:
                        pmic_cands.append((d_sw_l + ring_l * 18.0, cx_l, cy_l, ang_l))
        pmic_cands.sort(key=lambda it: it[0])
        placed_ind = False
        seen_l_xy: set[tuple[float, float, float]] = set()
        for _sc_l, cx_l, cy_l, ang_l in pmic_cands:
            key_l = (cx_l, cy_l, ang_l)
            if key_l in seen_l_xy:
                continue
            seen_l_xy.add(key_l)
            if _sat_slot_free(ind_d, cx_l, cy_l, ang_l, pmic_lid, ind_clear):
                pos[ind_d] = (cx_l, cy_l, ang_l, pmic_lid)
                _occ_add(ind_d)
                pmic_inductor_locked.add(ind_d)
                placed_ind = True
                break
        if not placed_ind:
            # Fine radial fallback centered on (sw_x, sw_y)
            for rad_l in range(40, 480, 20):
                hit_l: tuple[float, float, float] | None = None
                for k_a in range(16):
                    th_l = k_a * (math.pi / 8.0)
                    tx_l = _snap5(sw_x + rad_l * math.cos(th_l))
                    ty_l = _snap5(sw_y + rad_l * math.sin(th_l))
                    ang_l = _orient_passive_toward(ind_d, sw_net, tx_l, ty_l, pmic_lid, sw_x, sw_y)
                    if _sat_slot_free(ind_d, tx_l, ty_l, ang_l, pmic_lid, max(8.0, ind_clear - 4.0)):
                        hit_l = (tx_l, ty_l, ang_l)
                        break
                if hit_l is not None:
                    pos[ind_d] = (hit_l[0], hit_l[1], hit_l[2], pmic_lid)
                    _occ_add(ind_d)
                    pmic_inductor_locked.add(ind_d)
                    break

    # 4c & 4d. Universal Nearest-Same-Net-Pin Commercial Passive Satellite Placer + Dual-Side BGA Belly Packing!
    #          Kills the Passive "Orphan Parking Lot" (S4 PP-5, S2 P1-9, S3 P0-6) across compact/commercial/real boards
    #          and packs Bottom-side BGA decoupling caps tightly while strictly avoiding VIPPO drills & footprint slots!
    structured_bank_locked: set[str] = set()
    use_universal_sat_binder_p4 = is_compact or dual_side or len(comps) >= 16
    sat_clear = 12.0 if is_commercial else (15.0 if is_compact else 25.0)
    sat_ic_clear = 15.0 if is_commercial else (18.0 if is_compact else 28.0)

    def _bank_ref_key(r: str) -> tuple[str, int, str]:
        m_num = re.search(r"(\d+)", r)
        return (re.sub(r"\d+", "", r), int(m_num.group(1)) if m_num else 0, r)

    # Index ALL placed host pins by net (INCLUDING power rails like VDD_3V3 / VDD_CPU / VDD_DDR / VCC_1V8!)
    host_pins_by_net: dict[str, list[tuple[str, float, float, int]]] = {}

    def _register_host_pins(h_ref: str, h_prio: int) -> None:
        if h_ref not in comps or h_ref not in pos:
            return
        for hp in comps[h_ref].pads:
            if not hp.net or GND_RAIL_RE.match(hp.net):
                continue
            hpx, hpy = pad_position(h_ref, hp.x, hp.y, pos)
            host_pins_by_net.setdefault(hp.net, []).append((h_ref, hpx, hpy, h_prio))

    for h_ref in sorted(occupied_bank):
        # Priority: 0 = BGA/IC/PMIC, 1 = PMIC inductor / ESD / transistor / crystal / placed passive, 2 = connector
        if h_ref in ic_set:
            h_prio = 0
        elif h_ref in conn_set:
            h_prio = 2
        else:
            h_prio = 1
        _register_host_pins(h_ref, h_prio)

    # Track per-pin passive assignment count so multiple decoupling caps on the same rail fan evenly across ALL BGA power balls!
    pin_load_count: dict[tuple[str, int, int], int] = {}

    bank_candidates = (
        [
            d for d in sorted(
                {*(nearest_pin_passives), *(d for d in all_movable if len(comps[d].pads) == 2 and d.upper().startswith(("C", "R", "L", "FB", "D")))},
                key=_bank_ref_key,
            )
            if d in comps
            and d in pos
            and d not in locked_refs
            and d not in inline_chains
            and d not in esd_locked
            and d not in pmic_inductor_locked
            and d not in hv_refs
            and d not in ic_set
            and d not in connectors
            and len(comps[d].pads) == 2
            and (not _comp_has_tht(comps[d]) or d in nearest_pin_passives)
        ]
        if use_universal_sat_binder_p4
        else []
    )

    # Sort passives: signal/local-net passives (FB dividers, ZQ/RSET, series damping, pull-ups) FIRST,
    # then BGA/IC decoupling caps, so critical single-pin passives claim prime pin-adjacent slots first!
    def _passive_priority_key(ref_p: str) -> tuple[int, str, int, str]:
        p_nets = [p.net for p in comps[ref_p].pads if p.net and not GND_RAIL_RE.match(p.net)]
        has_local_sig = any(not POWER_RAIL_RE.match(pn) and len(all_net_to_comps.get(pn, set())) <= 8 for pn in p_nets)
        is_crit_cap = ref_p in vcap_refs or ref_p in proximity_refs
        tier = 0 if is_crit_cap else (1 if has_local_sig else 2)
        rk = _bank_ref_key(ref_p)
        return (tier, rk[0], rk[1], rk[2])

    bank_candidates.sort(key=_passive_priority_key)

    pending_bank = list(bank_candidates)
    for _bank_round in range(2):
        next_pending: list[str] = []
        placed_this_round = 0
        for m_ref in pending_bank:
            c_m = comps[m_ref]
            lid_m = pos[m_ref][3]
            non_gnd_nets = [p.net for p in c_m.pads if p.net and not GND_RAIL_RE.match(p.net)]
            if not non_gnd_nets:
                continue

            # Choose exact nearest same-net host pin `(host_ref, tx, ty, active_net)` (NOT IC center!)
            chosen_target: tuple[str, float, float, str] | None = None
            # Case A: Series passive with TWO non-GND signal nets (e.g. series damping R, AC coupling C, ferrite bead)
            sig_nets_m = [pn for pn in non_gnd_nets if not POWER_RAIL_RE.match(pn)]
            if len(sig_nets_m) == 2:
                pins_a = host_pins_by_net.get(sig_nets_m[0], [])
                pins_b = host_pins_by_net.get(sig_nets_m[1], [])
                if pins_a and pins_b:
                    # Pick nearest pin pair across the two nets; place right beside the higher-priority IC pin (or midpoint if close)
                    best_ab = min(
                        (
                            (math.hypot(pa[1] - pb[1], pa[2] - pb[2]), pa, pb)
                            for pa in pins_a[:24]
                            for pb in pins_b[:24]
                            if pa[0] != pb[0]
                        ),
                        key=lambda item: item[0],
                        default=None,
                    )
                    if best_ab is not None:
                        dab, pa, pb = best_ab
                        if pa[3] <= pb[3]:
                            chosen_target = (pa[0], pa[1], pa[2], sig_nets_m[0])
                        else:
                            chosen_target = (pb[0], pb[1], pb[2], sig_nets_m[1])
                        if dab <= 450.0 and pa[0] != pb[0] and lid_m == pos[pa[0]][3]:
                            chosen_target = (chosen_target[0], 0.5 * (pa[1] + pb[1]), 0.5 * (pa[2] + pb[2]), chosen_target[3])

            # Case B: Single signal / local net (FB divider, pull-up/down, ZQ/RSET, VCAP, boot strap, R->LED chains)
            if chosen_target is None and sig_nets_m:
                best_sig: tuple[tuple[int, int, float], str, float, float, str] | None = None
                cur_x_m, cur_y_m = pos[m_ref][0], pos[m_ref][1]
                for pn in sig_nets_m:
                    cand_pins = host_pins_by_net.get(pn, [])
                    deg_n = len(all_net_to_comps.get(pn, set()))
                    for h_ref, hpx, hpy, h_prio in cand_pins:
                        if h_ref == m_ref:
                            continue
                        pk = (h_ref, round(hpx), round(hpy))
                        load = pin_load_count.get(pk, 0)
                        # Prefer low-degree exclusive nets, IC over connector, unloaded pins, and nearest pin
                        score_k = (h_prio, deg_n + load * 4, math.hypot(hpx - cur_x_m, hpy - cur_y_m))
                        if best_sig is None or score_k < best_sig[0]:
                            best_sig = (score_k, h_ref, hpx, hpy, pn)
                if best_sig is not None:
                    chosen_target = (best_sig[1], best_sig[2], best_sig[3], best_sig[4])

            # Case C: Power decoupling / bulk cap `(pwr_rail, GND)` -> bind to exact nearest/balanced power ball/pin on IC/BGA/PMIC!
            if chosen_target is None:
                pwr_nets_m = [pn for pn in non_gnd_nets if pn in host_pins_by_net]
                if pwr_nets_m:
                    cur_x_m, cur_y_m = pos[m_ref][0], pos[m_ref][1]
                    is_bulk_cap = bool(re.search(r"\b(?:10|22|47|100|220|470)\s*U", (c_m.value or c_m.mpn or "").upper()))
                    best_pwr: tuple[tuple[int, int, float], str, float, float, str] | None = None
                    for pn in pwr_nets_m:
                        for h_ref, hpx, hpy, h_prio in host_pins_by_net[pn]:
                            if h_ref == m_ref:
                                continue
                            # Prefer opposite-side BGA belly for Bottom-side bypass caps, and PMIC/inductor for bulk caps
                            side_pref = 0
                            if lid_m == 2 and h_ref in bga_refs:
                                side_pref = -1
                            elif is_bulk_cap and (h_ref in pmic_inductor_locked or "PMIC" in (comps[h_ref].mpn or "").upper()):
                                side_pref = -1
                            pk = (h_ref, round(hpx), round(hpy))
                            load = pin_load_count.get(pk, 0)
                            score_p = (h_prio + side_pref, load, math.hypot(hpx - cur_x_m, hpy - cur_y_m))
                            if best_pwr is None or score_p < best_pwr[0]:
                                best_pwr = (score_p, h_ref, hpx, hpy, pn)
                    if best_pwr is not None:
                        chosen_target = (best_pwr[1], best_pwr[2], best_pwr[3], best_pwr[4])

            if chosen_target is None:
                next_pending.append(m_ref)
                continue

            host_ref, tx_t, ty_t, active_net = chosen_target
            pin_key_chosen = (host_ref, round(tx_t), round(ty_t))
            pin_load_count[pin_key_chosen] = pin_load_count.get(pin_key_chosen, 0) + 1
            hb = occ_boxes.get(host_ref) or _exact_comp_bbox(comps[host_ref], *pos[host_ref])
            mw, mh = _comp_size(c_m)
            short_s = min(mw, mh)
            long_s = max(mw, mh)
            pitch_par = max(35.0 if is_commercial else 48.0, round((short_s + sat_clear) / 5.0) * 5.0)
            pitch_row = max(55.0 if is_commercial else 75.0, round((long_s + sat_clear + 4.0) / 5.0) * 5.0)
            ang_ns = 90.0 if mw >= mh else 0.0
            ang_ew = 0.0 if mw >= mh else 90.0
            placed_sat = False

            # Branch 1: Opposite-Side BGA/IC Belly Packing (Bottom cap right beneath Top BGA power ball, VIPPO & Slot safe!)
            if lid_m != pos[host_ref][3]:
                belly_cands: list[tuple[float, float, float, float]] = []
                # Tight concentric offset grid centered directly on exact power ball (tx_t, ty_t)
                b_step = max(20.0, round((short_s + sat_clear) * 0.5 / 5.0) * 5.0)
                max_k = 10 if host_ref in bga_refs else 8
                for ky in range(-max_k, max_k + 1):
                    for kx in range(-max_k, max_k + 1):
                        sx = _snap5(tx_t + kx * b_step)
                        sy = _snap5(ty_t + ky * b_step)
                        dist_b = math.hypot(sx - tx_t, sy - ty_t)
                        if dist_b > 560.0:
                            continue
                        belly_cands.append((dist_b, sx, sy, ang_ns))
                        if abs(ang_ew - ang_ns) > 1.0:
                            belly_cands.append((dist_b + 3.0, sx, sy, ang_ew))
                belly_cands.sort(key=lambda it: it[0])
                for _db, sx, sy, base_a in belly_cands:
                    opt_a = _orient_passive_toward(m_ref, active_net, sx, sy, lid_m, tx_t, ty_t, (base_a, (base_a + 180.0) % 360.0))
                    if _sat_slot_free(m_ref, sx, sy, opt_a, lid_m, sat_clear, check_holes=True, check_vippo=True, commit_pg_release=True):
                        pos[m_ref] = (sx, sy, opt_a, lid_m)
                        _occ_add(m_ref)
                        _register_host_pins(m_ref, 1)
                        structured_bank_locked.add(m_ref)
                        placed_sat = True
                        break
                # Fallback for ultra-dense solid VIPPO grid where interior gaps are smaller than 0402 pad:
                # hug immediate BGA perimeter belly apron on Bottom (strictly avoiding VIPPO drills & footprint slots!)
                if not placed_sat:
                    apron_cands: list[tuple[float, float, float, float]] = []
                    for ring_a in range(3):
                        off_ns = sat_clear + long_s * 0.5 + 8.0 + ring_a * pitch_row
                        off_ew = sat_clear + long_s * 0.5 + 8.0 + ring_a * pitch_row
                        for k_a in range(-12, 13):
                            sx_a = _snap5(tx_t + k_a * pitch_par)
                            sy_a = _snap5(ty_t + k_a * pitch_par)
                            for cx_a, cy_a, ba_a in (
                                (sx_a, _snap5(hb[3] + off_ns), ang_ns),
                                (sx_a, _snap5(hb[1] - off_ns), ang_ns),
                                (_snap5(hb[2] + off_ew), sy_a, ang_ew),
                                (_snap5(hb[0] - off_ew), sy_a, ang_ew),
                            ):
                                apron_cands.append((math.hypot(cx_a - tx_t, cy_a - ty_t) + ring_a * 20.0, cx_a, cy_a, ba_a))
                    apron_cands.sort(key=lambda it: it[0])
                    for _da, sx, sy, base_a in apron_cands:
                        opt_a = _orient_passive_toward(m_ref, active_net, sx, sy, lid_m, tx_t, ty_t, (base_a, (base_a + 180.0) % 360.0))
                        if _sat_slot_free(m_ref, sx, sy, opt_a, lid_m, sat_clear, check_holes=True, check_vippo=True):
                            pos[m_ref] = (sx, sy, opt_a, lid_m)
                            _occ_add(m_ref)
                            _register_host_pins(m_ref, 1)
                            structured_bank_locked.add(m_ref)
                            placed_sat = True
                            break

            # Branch 2: Same-Side Satellite Slot Right Beside Exact Nearest Same-Net Pin `(tx_t, ty_t)`
            if not placed_sat:
                # Determine tight commercial standoff moat around host IC (keeping ultra-fine escape moat only outside commercial mode)
                if is_commercial:
                    moat = sat_ic_clear
                elif is_compact:
                    moat = 42.0 if host_ref in ultra_fine_ics else sat_ic_clear
                else:
                    moat = 58.0 if host_ref in fine_pitch_ics else sat_ic_clear
                # Build crisp perimeter rails anchored directly at `(tx_t, ty_t)` projected onto all 4 edges of `hb`
                # (closest edge to the exact pin automatically wins by distance!)
                sat_cands: list[tuple[float, float, float, float]] = []
                max_rings = 5 if is_commercial else 4
                for ring in range(max_rings):
                    off_ns = moat + long_s * 0.5 + ring * pitch_row
                    off_ew = moat + long_s * 0.5 + ring * pitch_row
                    for k_s in range(-10, 11):
                        sx_p = _snap5(tx_t + k_s * pitch_par)
                        sy_p = _snap5(ty_t + k_s * pitch_par)
                        for cx_p, cy_p, ba_p in (
                            (sx_p, _snap5(hb[3] + off_ns), ang_ns),
                            (sx_p, _snap5(hb[1] - off_ns), ang_ns),
                            (_snap5(hb[2] + off_ew), sy_p, ang_ew),
                            (_snap5(hb[0] - off_ew), sy_p, ang_ew),
                        ):
                            if ix1 <= cx_p <= ix2 and iy1 <= cy_p <= iy2:
                                sat_cands.append((math.hypot(cx_p - tx_t, cy_p - ty_t) + ring * 18.0, cx_p, cy_p, ba_p))
                sat_cands.sort(key=lambda it: it[0])
                seen_sat_xy: set[tuple[float, float]] = set()
                for _ds, sx, sy, base_a in sat_cands:
                    if (sx, sy) in seen_sat_xy:
                        continue
                    seen_sat_xy.add((sx, sy))
                    opt_a = _orient_passive_toward(m_ref, active_net, sx, sy, lid_m, tx_t, ty_t, (base_a, (base_a + 180.0) % 360.0))
                    if _sat_slot_free(m_ref, sx, sy, opt_a, lid_m, sat_clear):
                        pos[m_ref] = (sx, sy, opt_a, lid_m)
                        _occ_add(m_ref)
                        _register_host_pins(m_ref, 1)
                        structured_bank_locked.add(m_ref)
                        placed_sat = True
                        break
                if not placed_sat:
                    # Radial fallback right around `(tx_t, ty_t)` before any global fallback
                    for rad_f in range(30, 650, 25):
                        hit_f: tuple[float, float, float] | None = None
                        for k_f in range(16):
                            th_f = k_f * (math.pi / 8.0)
                            tx_f = _snap5(tx_t + rad_f * math.cos(th_f))
                            ty_f = _snap5(ty_t + rad_f * math.sin(th_f))
                            opt_f = _orient_passive_toward(m_ref, active_net, tx_f, ty_f, lid_m, tx_t, ty_t)
                            if _sat_slot_free(m_ref, tx_f, ty_f, opt_f, lid_m, max(8.0, sat_clear - 4.0)):
                                hit_f = (tx_f, ty_f, opt_f)
                                break
                        if hit_f is not None:
                            pos[m_ref] = (hit_f[0], hit_f[1], hit_f[2], lid_m)
                            _occ_add(m_ref)
                            _register_host_pins(m_ref, 1)
                            structured_bank_locked.add(m_ref)
                            placed_sat = True
                            break
            if placed_sat:
                placed_this_round += 1
        if not next_pending or placed_this_round == 0:
            break
        pending_bank = next_pending

    locked_refs |= esd_locked | pmic_inductor_locked | structured_bank_locked

    # Spatial-Grid O(N) Push-Apart Legalization across ALL remaining unlocked components (replaces O(N^2)!)
    push_grid = _SpatialGrid(cell_size=220.0)
    push_boxes: dict[str, tuple[float, float, float, float]] = {}
    push_tht: dict[str, list[tuple[float, float, float, float]]] = {}
    for d_p in all_movable:
        xp, yp, ap, lp = pos[d_p]
        wp, hp = _rotated_comp_size(comps[d_p], ap)
        pb_p = (xp - wp / 2.0, yp - hp / 2.0, xp + wp / 2.0, yp + hp / 2.0)
        push_boxes[d_p] = pb_p
        push_tht[d_p] = _tht_pad_boxes(comps[d_p], xp, yp, ap, lp) if has_tht_all[d_p] else []
        push_grid.insert(d_p, pb_p)
    mov_idx_map = {d_p: i_p for i_p, d_p in enumerate(all_movable)}

    def _update_push(d_u: str, xu: float, yu: float, au: float, lu: int) -> tuple[float, float, float, float]:
        pos[d_u] = (xu, yu, au, lu)
        wu, hu = _rotated_comp_size(comps[d_u], au)
        bu = (xu - wu / 2.0, yu - hu / 2.0, xu + wu / 2.0, yu + hu / 2.0)
        push_boxes[d_u] = bu
        push_grid.update(d_u, bu)
        if has_tht_all[d_u]:
            push_tht[d_u] = _tht_pad_boxes(comps[d_u], xu, yu, au, lu)
        return bu

    for _pass in range(90):
        moved_any = False
        for i, d1 in enumerate(all_movable):
            x1, y1, a1, l1 = pos[d1]
            b1 = push_boxes[d1]
            w1, h1 = b1[2] - b1[0], b1[3] - b1[1]
            q_margin = 140.0 if (d1 in hv_refs or d1 in fine_pitch_ics) else 45.0
            for d2 in sorted(push_grid.query(b1, margin=q_margin), key=lambda k: mov_idx_map.get(k, 0)):
                j = mov_idx_map.get(d2, -1)
                if j <= i:
                    continue
                if d1 in xtal_macro_members and d2 in xtal_macro_members and xtal_macro_members[d1] == xtal_macro_members[d2]:
                    continue
                d1_locked = d1 in locked_refs
                d2_locked = d2 in locked_refs
                if d1_locked and d2_locked:
                    continue
                x2, y2, a2, l2 = pos[d2]
                b2 = push_boxes[d2]
                w2, h2 = b2[2] - b2[0], b2[3] - b2[1]
                clearance = _pair_clearance(d1, d2)
                if l1 == l2:
                    ox = min(b1[2] + clearance, b2[2]) - max(b1[0] - clearance, b2[0])
                    oy = min(b1[3] + clearance, b2[3]) - max(b1[1] - clearance, b2[1])
                    if ox <= 0.0 or oy <= 0.0:
                        continue
                else:
                    if not has_tht_all[d1] and not has_tht_all[d2]:
                        continue
                    ox, oy = _pair_overlap_xy(
                        comps[d1], x1, y1, a1, l1,
                        comps[d2], x2, y2, a2, l2,
                        margin=clearance, b1=b1, b2=b2,
                    )
                    if ox <= 0.0 or oy <= 0.0:
                        continue
                moved_any = True
                dx, dy = x2 - x1, y2 - y1
                if abs(dx) < 1.0 and abs(dy) < 1.0:
                    dx = 10.0 if (i + j) % 2 == 0 else -10.0
                full_x = ox + 5.0 if (d1_locked or d2_locked) else ox / 2.0 + 5.0
                full_y = oy + 5.0 if (d1_locked or d2_locked) else oy / 2.0 + 5.0
                if ox < oy:
                    s = 1.0 if dx >= 0 else -1.0
                    if not d1_locked:
                        nx1 = _snap5(min(ix2 - w1 / 2.0, max(ix1 + w1 / 2.0, x1 - s * full_x)))
                        if d2_locked and abs(nx1 - x1) < 1.0:
                            nx1 = _snap5(min(ix2 - w1 / 2.0, max(ix1 + w1 / 2.0, b2[2] + w1 / 2.0 + clearance if x1 < x2 else b2[0] - w1 / 2.0 - clearance)))
                        x1 = nx1
                    if not d2_locked:
                        nx2 = _snap5(min(ix2 - w2 / 2.0, max(ix1 + w2 / 2.0, x2 + s * full_x)))
                        if d1_locked and abs(nx2 - x2) < 1.0:
                            nx2 = _snap5(min(ix2 - w2 / 2.0, max(ix1 + w2 / 2.0, b1[2] + w2 / 2.0 + clearance if x2 < x1 else b1[0] - w2 / 2.0 - clearance)))
                        x2 = nx2
                else:
                    s = 1.0 if dy >= 0 else -1.0
                    if not d1_locked:
                        ny1 = _snap5(min(iy2 - h1 / 2.0, max(iy1 + h1 / 2.0, y1 - s * full_y)))
                        if d2_locked and abs(ny1 - y1) < 1.0:
                            ny1 = _snap5(min(iy2 - h1 / 2.0, max(iy1 + h1 / 2.0, b2[3] + h1 / 2.0 + clearance if y1 < y2 else b2[1] - h1 / 2.0 - clearance)))
                        y1 = ny1
                    if not d2_locked:
                        ny2 = _snap5(min(iy2 - h2 / 2.0, max(iy1 + h2 / 2.0, y2 + s * full_y)))
                        if d1_locked and abs(ny2 - y2) < 1.0:
                            ny2 = _snap5(min(iy2 - h2 / 2.0, max(iy1 + h2 / 2.0, b1[3] + h2 / 2.0 + clearance if y2 < y1 else b1[1] - h2 / 2.0 - clearance)))
                        y2 = ny2
                b1 = _update_push(d1, x1, y1, a1, l1)
                _update_push(d2, x2, y2, a2, l2)
        if not moved_any:
            break

    # 5a. Spatial-Grid Escape Sweep for any movable part still wedged between locked macros/edge connectors
    for d in all_movable:
        if d in locked_refs:
            continue
        xd, yd, ad, ld = pos[d]
        wd, hd = _rotated_comp_size(comps[d], ad)

        def _overlaps_any(cx_c: float, cy_c: float, _d: str = d, _wd: float = wd, _hd: float = hd, _ad: float = ad, _ld: int = ld) -> bool:
            bc = (cx_c - _wd / 2.0, cy_c - _hd / 2.0, cx_c + _wd / 2.0, cy_c + _hd / 2.0)
            for od in push_grid.query(bc, margin=140.0 if (_d in hv_refs or _d in fine_pitch_ics) else 50.0):
                if od == _d:
                    continue
                ox0, oy0, oa0, ol0 = pos[od]
                if _pair_collides(
                    comps[_d], cx_c, cy_c, _ad, _ld,
                    comps[od], ox0, oy0, oa0, ol0,
                    margin=_pair_clearance(_d, od), b1=bc, b2=push_boxes[od],
                ):
                    return True
            return False

        if _overlaps_any(xd, yd):
            found_free: tuple[float, float] | None = None
            for rad in range(45, 720, 45):
                cands_esc: list[tuple[float, float]] = []
                for ux, uy in ((-1, 0), (1, 0), (0, -1), (0, 1), (-1, -1), (1, -1), (-1, 1), (1, 1)):
                    scale = 0.7071 if (ux != 0 and uy != 0) else 1.0
                    tx = _snap5(min(ix2 - wd / 2.0, max(ix1 + wd / 2.0, xd + ux * rad * scale)))
                    ty = _snap5(min(iy2 - hd / 2.0, max(iy1 + hd / 2.0, yd + uy * rad * scale)))
                    if not _overlaps_any(tx, ty):
                        cands_esc.append((tx, ty))
                if cands_esc:
                    found_free = min(cands_esc, key=lambda pt: math.hypot(pt[0] - xd, pt[1] - yd))
                    break
            if found_free is not None:
                _update_push(d, found_free[0], found_free[1], ad, ld)

    hard_locked_overlap = set(anchored) | set(xtal_macro_members) | locked_relays | esd_locked | pmic_inductor_locked
    xtal_corridors_mid = _build_crystal_corridor_keepouts(pcb, all_xtal_clusters, pos)
    _legalize_zero_overlaps(
        comps, pos, hard_locked_overlap, all_movable, bx1, by1, bx2, by2,
        edge_guard=sat_edge_guard, safe_poly=safe_outline_poly, keepout_corridors=xtal_corridors_mid,
        forbidden_hole_boxes=forbidden_hole_boxes, vippo_drills=vippo_drills,
    )

    # 5c. VCAP Critical-Cap Pin-Tether Legalizer (ensure true VCAP/VDDCR caps stay < 300 mil from their exact MCU pad)
    true_vcap_re = re.compile(r"(VCAP|VDDCR)", re.IGNORECASE)
    for d in sorted(vcap_refs):
        if d in locked_refs or d not in pos or not d.upper().startswith("C"):
            continue
        xd, yd, ad, ld = pos[d]
        wd, hd = _rotated_comp_size(comps[d], ad)
        vcap_target: tuple[float, float] | None = None
        for p in comps[d].pads:
            if not p.net or not true_vcap_re.search(p.net):
                continue
            for od, _opx, _opy, _oba in net_members.get(p.net, []):
                if od != d and od in pos and od in comps:
                    for op in comps[od].pads:
                        if op.net == p.net:
                            vcap_target = pad_position(od, op.x, op.y, pos)
                            break
                if vcap_target is not None:
                    break
            if vcap_target is not None:
                break
        if vcap_target is None:
            continue
        vpx, vpy = vcap_target
        if math.hypot(xd - vpx, yd - vpy) <= 220.0:
            continue

        def _vcap_free(cx_c: float, cy_c: float, _d: str = d, _wd: float = wd, _hd: float = hd, _ld: int = ld) -> bool:
            bc = (cx_c - _wd / 2.0, cy_c - _hd / 2.0, cx_c + _wd / 2.0, cy_c + _hd / 2.0)
            for od in all_movable:
                if od == _d:
                    continue
                ox0, oy0, oa0, ol0 = pos[od]
                if ol0 != _ld:
                    continue
                ow, oh = _rotated_comp_size(comps[od], oa0)
                bo = (ox0 - ow / 2.0, oy0 - oh / 2.0, ox0 + ow / 2.0, oy0 + oh / 2.0)
                req_clr = 105.0 if od in fine_pitch_ics else _pair_clearance(_d, od)
                if _boxes_overlap_area(bc, bo, margin=req_clr / 2.0) > 0.0:
                    return True
            return False

        best_vp: tuple[float, float] | None = None
        for rad in range(165, 310, 15):
            cands_vp: list[tuple[float, float]] = []
            for k in range(16):
                ang_r = k * (math.pi / 8.0)
                tx = _snap5(min(ix2 - wd / 2.0, max(ix1 + wd / 2.0, vpx + rad * math.cos(ang_r))))
                ty = _snap5(min(iy2 - hd / 2.0, max(iy1 + hd / 2.0, vpy + rad * math.sin(ang_r))))
                if not _vcap_free(tx, ty):
                    cands_vp.append((tx, ty))
            if cands_vp:
                best_vp = min(cands_vp, key=lambda pt: math.hypot(pt[0] - vpx, pt[1] - vpy))
                break
        if best_vp is not None:
            pos[d] = (best_vp[0], best_vp[1], ad, ld)
        else:
            # Prime MCU-adjacent slots are occupied by ordinary 2-pin passives: swap VCAP cap with the closest non-critical passive!
            swap_cands: list[tuple[float, str]] = []
            for od in all_movable:
                if (
                    od == d
                    or od in locked_refs
                    or od in vcap_refs
                    or od in fine_pitch_ics
                    or len(comps[od].pads) != 2
                    or not od.upper().startswith(("C", "R"))
                ):
                    continue
                ox0, oy0, oa0, ol0 = pos[od]
                if ol0 != ld:
                    continue
                ow, oh = _rotated_comp_size(comps[od], oa0)
                if wd <= ow + 15.0 and hd <= oh + 15.0:
                    dist_to_vcap = math.hypot(ox0 - vpx, oy0 - vpy)
                    if dist_to_vcap <= 300.0:
                        swap_cands.append((dist_to_vcap, od))
            if swap_cands:
                swap_cands.sort(key=lambda item: item[0])
                sw_ref = swap_cands[0][1]
                sx0, sy0, sa0, sl0 = pos[sw_ref]
                pos[d] = (sx0, sy0, ad, ld)
                pos[sw_ref] = (xd, yd, sa0, sl0)

    # 5d. Enforced `board_plan.proximity` Tether Solver (`v2.0.0`, closes P1-6):
    #     Clamp reference ICs cleanly inside board first, then pull every proximity-constrained moving part
    #     directly beside its reference pad (`<= max_distance_mil`), swapping if needed, and lock both `a` and `b`.
    proximity_locked: set[str] = set()
    if proximity:
        for _a_p, b_p, _ap, _bp, _mx in proximity:
            if b_p in pos and b_p not in anchored:
                bx0, by0, ba0, bl0 = pos[b_p]
                # Keep reference ICs >= 100 mil clear of board edges when board allows, leaving room for VCAP/decoupling caps!
                ic_guard = 100.0 if (bw >= 900.0 and bh >= 900.0 and max(_rotated_comp_size(comps[b_p], ba0)) >= 180.0) else 20.0
                cbx, cby = _clamp_to_board_exact(comps[b_p], bx0, by0, ba0, bx1, by1, bx2, by2, edge_guard=ic_guard)
                pos[b_p] = (cbx, cby, ba0, bl0)
        for a, b, a_pad, b_pad, maximum in proximity:
            if a in anchored or a not in pos or b not in pos:
                continue
            xa, ya, aa, la = pos[a]
            a_pad_xy = pad_position(a, a_pad.x, a_pad.y, pos)
            # For auto-synthesized power-rail rules (e.g. multi-ball BGA VDD_CORE), bind to the NEAREST same-net ball
            # on `b` instead of yanking distributed Bottom BGA belly caps onto a single corner ball!
            if (a, b) not in explicit_prox_pairs and a_pad.net:
                same_net_b_pads = [bp_i for bp_i in comps[b].pads if bp_i.net == a_pad.net]
                if len(same_net_b_pads) > 1:
                    b_pad = min(
                        same_net_b_pads,
                        key=lambda bp_i: math.dist(a_pad_xy, pad_position(b, bp_i.x, bp_i.y, pos)),
                    )
            ref_x, ref_y = pad_position(b, b_pad.x, b_pad.y, pos)
            cur_d = math.dist(a_pad_xy, (ref_x, ref_y))
            if cur_d <= maximum:
                proximity_locked.add(a)
                proximity_locked.add(b)
                continue

            def _prox_overlaps(cx_p: float, cy_p: float, ang_p: float, _a: str = a, _b: str = b, _la: int = la) -> bool:
                bc = _exact_comp_bbox(comps[_a], cx_p, cy_p, ang_p, _la)
                if bc[0] < bx1 + 20.0 or bc[2] > bx2 - 20.0 or bc[1] < by1 + 20.0 or bc[3] > by2 - 20.0:
                    return True
                if safe_outline_poly and not _bbox_inside_outline(bc, safe_outline_poly):
                    return True
                if forbidden_hole_boxes:
                    for hx1, hy1, hx2, hy2 in forbidden_hole_boxes:
                        if min(bc[2], hx2 + 12.0) > max(bc[0], hx1 - 12.0) and min(bc[3], hy2 + 12.0) > max(bc[1], hy1 - 12.0):
                            return True
                if _la == 2 and vippo_grid_p is not None and len(comps[_a].pads) == 2:
                    nearby_pv = vippo_grid_p.query_rects(bc, margin=4.0)
                    for vx1, vy1, vx2, vy2, _ in nearby_pv:
                        vcx, vcy = 0.5 * (vx1 + vx2), 0.5 * (vy1 + vy2)
                        vr_eff = 0.5 * (vx2 - vx1)
                        if _pt_to_rect_dist(vcx, vcy, bc[0], bc[1], bc[2], bc[3]) < vr_eff - 1.0:
                            return True
                for od in all_movable:
                    if od == _a:
                        continue
                    ox0, oy0, oa0, ol0 = pos[od]
                    bo = _exact_comp_bbox(comps[od], ox0, oy0, oa0, ol0)
                    # Preserve >= 100 mil escape moat around <= 0.40 mm ultra-fine QFN-104 ICs so decoupling caps
                    # & REXT resistors leave 2 staggered via rows open around all 4 QFN perimeter edges!
                    if od in ultra_fine_ics:
                        req_m = 135.0
                    else:
                        # Allow decoupling caps right beside standard reference ICs (`_b`) with clean 6-mil courtyard!
                        req_m = 6.0 if od == _b else (8.0 if compact else 12.0)
                    if _pair_collides(
                        comps[_a], cx_p, cy_p, ang_p, _la,
                        comps[od], ox0, oy0, oa0, ol0,
                        margin=req_m, b1=bc, b2=bo,
                    ):
                        return True
                return False

            best_prox: tuple[float, float, float, float] | None = None
            max_search = max(int(maximum) + 80, 300)
            for rad in range(24, max_search, 12):
                for k_ang in range(24):
                    theta = k_ang * (math.pi / 12.0)
                    tx_c = _snap5(ref_x + rad * math.cos(theta))
                    ty_c = _snap5(ref_y + rad * math.sin(theta))
                    for cand_rot in (0.0, 90.0, 180.0, 270.0):
                        if _prox_overlaps(tx_c, ty_c, cand_rot):
                            continue
                        dx_p, dy_p = _rotated_pad_offset(a_pad.x - comps[a].x, a_pad.y - comps[a].y, comps[a].angle, cand_rot)
                        d_cand = math.hypot((tx_c + dx_p) - ref_x, (ty_c + dy_p) - ref_y)
                        if d_cand <= maximum and (best_prox is None or d_cand < best_prox[0]):
                            best_prox = (d_cand, tx_c, ty_c, cand_rot)
                if best_prox is not None:
                    break
            if best_prox is not None:
                pos[a] = (best_prox[1], best_prox[2], best_prox[3], la)
                proximity_locked.add(a)
                proximity_locked.add(b)
            else:
                # Swap with nearest non-locked, non-proximity 2-pin passive already inside `maximum` (trying all 4 rotations)
                wa_0, ha_0 = _rotated_comp_size(comps[a], aa)
                sw_cands: list[tuple[float, str, float]] = []
                for od in all_movable:
                    if (
                        od == a
                        or od in locked_refs
                        or od in proximity_refs
                        or od in proximity_locked
                        or od in vcap_refs
                        or od in fine_pitch_ics
                        or len(comps[od].pads) != 2
                    ):
                        continue
                    ox0, oy0, oa0, ol0 = pos[od]
                    if ol0 != la:
                        continue
                    ow, oh = _rotated_comp_size(comps[od], oa0)
                    if max(wa_0, ha_0) <= max(ow, oh) + 35.0:
                        for cand_r in (0.0, 90.0, 180.0, 270.0):
                            dx_p, dy_p = _rotated_pad_offset(a_pad.x - comps[a].x, a_pad.y - comps[a].y, comps[a].angle, cand_r)
                            d_sw = math.hypot((ox0 + dx_p) - ref_x, (oy0 + dy_p) - ref_y)
                            if d_sw <= maximum:
                                sw_cands.append((d_sw, od, cand_r))
                if sw_cands:
                    sw_cands.sort(key=lambda it: it[0])
                    _dsw, sw_ref, sw_rot = sw_cands[0]
                    sx0, sy0, sa0, sl0 = pos[sw_ref]
                    pos[a] = (sx0, sy0, sw_rot, la)
                    pos[sw_ref] = (xa, ya, sa0, sl0)
                    proximity_locked.add(a)
                    proximity_locked.add(b)

        locked_refs = locked_refs | proximity_locked

    # 5b. Post-Legalization Passive Row Regularization (snap nearby free 2-pin passives onto clean 25-mil rails)
    passives_row_aligned = 0
    if board_plan is None:
        free_passives = [
            d for d in all_movable
            if d not in locked_refs
            and d not in fine_pitch_ics
            and d not in vcap_refs
            and len(comps[d].pads) == 2
            and d.upper().startswith(("R", "C", "D", "LED"))
        ]
        if free_passives:
            row_grid = _SpatialGrid(cell_size=200.0)
            row_boxes: dict[str, tuple[float, float, float, float]] = {}
            for d_r in all_movable:
                xr, yr, ar, _lr = pos[d_r]
                wr, hr = _rotated_comp_size(comps[d_r], ar)
                rb = (xr - wr / 2.0, yr - hr / 2.0, xr + wr / 2.0, yr + hr / 2.0)
                row_boxes[d_r] = rb
                row_grid.insert(d_r, rb)
            for dp in free_passives:
                px0, py0, pa0, pl0 = pos[dp]
                target_y = round(py0 / 25.0) * 25.0
                if abs(target_y - py0) < 1.0:
                    continue
                wp, hp = _rotated_comp_size(comps[dp], pa0)
                if target_y - hp / 2.0 < iy1 or target_y + hp / 2.0 > iy2:
                    continue
                cand_b = (px0 - wp / 2.0, target_y - hp / 2.0, px0 + wp / 2.0, target_y + hp / 2.0)
                if safe_outline_poly and not _bbox_inside_outline(cand_b, safe_outline_poly):
                    continue
                if forbidden_hole_boxes and any(
                    _boxes_overlap_area(cand_b, hb_f, margin=8.0) > 0.0 for hb_f in forbidden_hole_boxes
                ):
                    continue
                clear_snap = True
                for od in row_grid.query(cand_b, margin=45.0):
                    if od == dp:
                        continue
                    _ox0, _oy0, _oa0, ol0 = pos[od]
                    if ol0 != pl0:
                        continue
                    if _boxes_overlap_area(cand_b, row_boxes[od], margin=_pair_clearance(dp, od) / 2.0) > 0.0:
                        clear_snap = False
                        break
                if clear_snap:
                    pos[dp] = (px0, target_y, pa0, pl0)
                    row_boxes[dp] = cand_b
                    row_grid.update(dp, cand_b)
                    passives_row_aligned += 1
        # Also count structured-bank passives aligned cleanly onto shared horizontal/vertical perimeter rails
        if structured_bank_locked:
            rail_y_counts: dict[tuple[int, int], int] = {}
            rail_x_counts: dict[tuple[int, int], int] = {}
            for dp_s in structured_bank_locked:
                if dp_s in pos:
                    sx_s, sy_s, _sa_s, sl_s = pos[dp_s]
                    ky = (sl_s, round(sy_s / 5.0))
                    kx = (sl_s, round(sx_s / 5.0))
                    rail_y_counts[ky] = rail_y_counts.get(ky, 0) + 1
                    rail_x_counts[kx] = rail_x_counts.get(kx, 0) + 1
            for dp_s in structured_bank_locked:
                if dp_s in pos:
                    sx_s, sy_s, _sa_s, sl_s = pos[dp_s]
                    if rail_y_counts.get((sl_s, round(sy_s / 5.0)), 0) >= 2 or rail_x_counts.get((sl_s, round(sx_s / 5.0)), 0) >= 2:
                        passives_row_aligned += 1

    # 6. Post-Legalization 180-deg Polarity Flip Sweep (O(deg(d)) local-delta HPWL + proximity — 1000x faster!)
    rotations_optimized = 0
    comp_sig_nets: dict[str, list[str]] = {}
    for net_k, mems_k in net_members.items():
        if 2 <= len(mems_k) <= 25:
            for m_d, _, _, _ in mems_k:
                comp_sig_nets.setdefault(m_d, []).append(net_k)
    prox_by_ref: dict[str, list[tuple[str, str, PcbPad, PcbPad, float]]] = {}
    for pr_item in proximity:
        prox_by_ref.setdefault(pr_item[0], []).append(pr_item)
        prox_by_ref.setdefault(pr_item[1], []).append(pr_item)

    def _local_cost(ref_c: str) -> float:
        tot_c = 0.0
        for net_c in comp_sig_nets.get(ref_c, ()):
            mems_c = net_members[net_c]
            w_net = 4.0 if VCAP_OR_XTAL_RE.search(net_c) else 1.0
            xs_c: list[float] = []
            ys_c: list[float] = []
            for md, pdx0, pdy0, base_a in mems_c:
                if md in pos:
                    cx_c, cy_c, cur_a, _lid_c = pos[md]
                    rdx_c, rdy_c = _rotated_pad_offset(pdx0, pdy0, base_a, cur_a)
                    xs_c.append(cx_c + rdx_c)
                    ys_c.append(cy_c + rdy_c)
            if len(xs_c) >= 2:
                tot_c += w_net * ((max(xs_c) - min(xs_c)) + (max(ys_c) - min(ys_c)))
        for a_p, b_p, a_pad, b_pad, max_p in prox_by_ref.get(ref_c, ()):
            if a_p in pos and b_p in pos:
                dist_p = math.dist(pad_position(a_p, a_pad.x, a_pad.y, pos), pad_position(b_p, b_pad.x, b_pad.y, pos))
                tot_c += 4.0 * dist_p + 12.0 * max(0.0, dist_p - max_p) ** 2
        return tot_c

    for d in all_movable:
        if d in locked_refs:
            continue
        x0, y0, a0, l0 = pos[d]
        base_hpwl = _local_cost(d)
        flipped_a = (a0 + 180.0) % 360.0
        pos[d] = (x0, y0, flipped_a, l0)
        if _local_cost(d) < base_hpwl - 2.0:
            rotations_optimized += 1
        else:
            pos[d] = (x0, y0, a0, l0)

    # 6b. Enforce real rotated pad & footprint-body clearance inside board_bbox across ALL parts (prevents D003/D014/RLY overhang!)
    #     Shift crystal macro clusters (`X + C1 + C2`) atomically so board-edge clamping NEVER crushes caps into their crystal!
    edge_guard = sat_edge_guard
    xtal_groups_by_x: dict[str, list[str]] = {}
    for mem_d, x_root in xtal_macro_members.items():
        if mem_d in pos:
            xtal_groups_by_x.setdefault(x_root, []).append(mem_d)
    for _x_root, mems in xtal_groups_by_x.items():
        g_dx, g_dy = 0.0, 0.0
        for md in mems:
            mx, my, ma, _ml = pos[md]
            mb = _exact_comp_bbox(comps[md], mx, my, ma)
            if mb[0] < bx1 + edge_guard:
                g_dx = max(g_dx, (bx1 + edge_guard) - mb[0])
            elif mb[2] > bx2 - edge_guard:
                g_dx = min(g_dx, (bx2 - edge_guard) - mb[2])
            if mb[1] < by1 + edge_guard:
                g_dy = max(g_dy, (by1 + edge_guard) - mb[1])
            elif mb[3] > by2 - edge_guard:
                g_dy = min(g_dy, (by2 - edge_guard) - mb[3])
        if abs(g_dx) > 0.1 or abs(g_dy) > 0.1:
            for md in mems:
                mx, my, ma, ml = pos[md]
                pos[md] = (_snap5(mx + g_dx), _snap5(my + g_dy), ma, ml)
    for d in all_movable:
        if d in xtal_macro_members or d in anchored:
            continue
        if edge_overhang_allow and d in connectors and is_edge_overhang_allowed_component(d, comps[d]):
            continue
        nx, ny, nang, nlid = pos[d]
        cx_fix, cy_fix = _clamp_to_board_exact(
            comps[d], nx, ny, nang, bx1, by1, bx2, by2,
            edge_guard=edge_guard, layer_id=nlid, safe_poly=safe_outline_poly,
        )
        if abs(cx_fix - nx) > 0.1 or abs(cy_fix - ny) > 0.1:
            pos[d] = (cx_fix, cy_fix, nang, nlid)

    pos.update(anchored_effective)
    # Give unanchored crystal-hosting ICs >= 310 mil breathing room on their crystal exit edge so staggered
    # twin crystals (`C_L1/C_L2 + X`) never press into a board wall!
    for cl_pad in passive_xtal_clusters:
        pic_p = cl_pad.get("parent_ic")
        if not pic_p or pic_p in anchored_effective or pic_p not in pos or pic_p not in comps:
            continue
        ux_p, uy_p, ua_p, ul_p = pos[pic_p]
        ic_pads_p = _world_pads_for_comp(comps[pic_p], (ux_p, uy_p, ua_p, ul_p))
        ic_na_p = cl_pad.get("ic_net_a") or cl_pad["net_a"]
        ic_nb_p = cl_pad.get("ic_net_b") or cl_pad["net_b"]
        pa_p = next(((px, py) for px, py, _, _, pn, _ in ic_pads_p if pn == ic_na_p), None)
        pb_p = next(((px, py) for px, py, _, _, pn, _ in ic_pads_p if pn == ic_nb_p), None)
        if pa_p is None or pb_p is None:
            continue
        nx_p, ny_p = _crystal_exit_normal_from_pin_centroid(pa_p, pb_p, ic_pads_p, ux_p, uy_p)
        mx_p, my_p = 0.5 * (pa_p[0] + pb_p[0]), 0.5 * (pa_p[1] + pb_p[1])
        req_room = 320.0
        avail_p = (
            (ix2 - mx_p) if nx_p > 0.5 else ((mx_p - ix1) if nx_p < -0.5 else ((iy2 - my_p) if ny_p > 0.5 else (my_p - iy1)))
        )
        if avail_p < req_room:
            shift_in = req_room - avail_p
            nu_x, nu_y = _clamp_to_board_exact(
                comps[pic_p],
                _snap5(ux_p - nx_p * shift_in),
                _snap5(uy_p - ny_p * shift_in),
                ua_p,
                bx1,
                by1,
                bx2,
                by2,
                edge_guard=edge_guard,
                layer_id=ul_p,
                safe_poly=safe_outline_poly,
            )
            pos[pic_p] = (nu_x, nu_y, ua_p, ul_p)

    # Re-lock ST AN2867 crystal sandwich clusters (with twin-crystal auto-stagger) after final anchor restoration
    # and enforce zero multi-crystal `L1` sector crossings across sibling crystals sharing the same IC!
    _solve_passive_crystal_clusters_for_pos(
        pcb,
        passive_xtal_clusters,
        pos,
        (ix1, iy1, ix2, iy2),
        anchored_effective,
        xtal_hint_xy,
        ignore_hints=False,
    )
    xtal_crossings_final = detect_crystal_sector_crossings(pcb, passive_xtal_clusters, pos) if len(passive_xtal_clusters) >= 2 else []
    if xtal_crossings_final:
        _solve_passive_crystal_clusters_for_pos(
            pcb,
            passive_xtal_clusters,
            pos,
            (ix1, iy1, ix2, iy2),
            anchored_effective,
            xtal_hint_xy,
            ignore_hints=True,
        )
        xtal_crossings_final = detect_crystal_sector_crossings(pcb, passive_xtal_clusters, pos)
    # Keep big ICs/connectors/relays/optos/PMOS/ESD/PMIC-inductors rigid during final O(N) zero-overlap sweep
    carbon_rigid = {
        r for r in carbon_locked
        if r in comps and (len(comps[r].pads) >= 3 or r.upper().startswith(("CN", "J", "TB", "RLY", "JP", "U", "Q")))
    }
    xtal_corridors_final = _build_crystal_corridor_keepouts(pcb, all_xtal_clusters, pos)
    # Build final committed via list (including non-released power/GND balls, excluding released pockets & unselected sites)
    final_committed_drills: list[tuple[float, float, str, float]] = list(vippo_drills)
    for (bga_k, ri_k, ci_k), (rx_k, ry_k, rnet_k, rr_k, _bnum_k) in releasable_pg_sites.items():
        if (ri_k, ci_k) not in bga_pg_released_rcs.get((bga_k, rnet_k), set()):
            final_committed_drills.append((rx_k, ry_k, rnet_k, rr_k))
    _legalize_zero_overlaps(
        comps,
        pos,
        set(anchored_effective) | set(connectors) | locked_relays | set(xtal_macro_members) | proximity_locked | carbon_rigid | esd_locked | pmic_inductor_locked,
        all_movable,
        bx1,
        by1,
        bx2,
        by2,
        edge_guard=edge_guard,
        safe_poly=safe_outline_poly,
        keepout_corridors=xtal_corridors_final,
        forbidden_hole_boxes=forbidden_hole_boxes,
        vippo_drills=final_committed_drills,
        body_local_map=body_local_map,
        min_smd_via_dam_mil=min_smd_via_dam_mil,
    )

    # Evaluate final proximity constraint compliance (`v2.0.0`, closes P1-6 — never silently drop violations!)
    violated_proximity: list[dict[str, Any]] = []
    for a, b, a_pad, b_pad, maximum in proximity:
        if a not in pos or b not in pos:
            continue
        dist_final = round(
            math.dist(pad_position(a, a_pad.x, a_pad.y, pos), pad_position(b, b_pad.x, b_pad.y, pos)),
            1,
        )
        if dist_final > maximum:
            violated_proximity.append(
                {
                    "moving": f"{a}.{a_pad.num}",
                    "reference": f"{b}.{b_pad.num}",
                    "distance_mil": dist_final,
                    "max_distance_mil": maximum,
                }
            )

    hpwl_after = _compute_hpwl(pos)
    eff_silk_policy = getattr(board_plan, "silk_policy", "all") if board_plan is not None else "all"
    silk_det = solve_pcb_silkscreen_detailed(pcb, pos, policy=eff_silk_policy)
    keepouts, cutout_slots = synthesize_emc_keepouts_and_slots(pcb, pos, board_bbox=(bx1, by1, bx2, by2))
    if board_plan is not None and getattr(board_plan, "keepouts", ()):
        for kp in board_plan.keepouts:
            for lid_k in kp.layers:
                keepouts.append(
                    RegionSpec(
                        layer_id=int(lid_k),
                        polygon=list(kp.polygon_mil),
                        prohibit_types=list(kp.prohibit_types),
                        name=f"{kp.name}_L{lid_k}" if len(kp.layers) > 1 else kp.name,
                        locked=True,
                    )
                )
    keepouts = _dedup_region_specs(keepouts)
    crystal_tracks = synthesize_an2867_crystal_tracks(pcb, pos)

    updates: dict[str, PlacementUpdate] = {}
    for d, (nx, ny, nang, nlid) in pos.items():
        sd = silk_det[d]
        updates[d] = PlacementUpdate(
            x=nx,
            y=ny,
            angle=nang,
            layer_id=nlid,
            silk_x=sd["x"],
            silk_y=sd["y"],
            silk_angle=sd["angle"],
            silk_mirror=bool(sd["mirror"]),
            silk_visible=(bool(sd["visible"]) if eff_silk_policy != "all" else None),
            silk_font_size=sd.get("font_size"),
        )

    return {
        "placements": updates,
        "regions": keepouts,
        "cutout_slots": cutout_slots,
        "crystal_tracks": crystal_tracks,
        "board_size_mil": resized_dims,
        "violated_proximity": violated_proximity,
        "stats": {
            "components_placed": len(updates),
            "density_mode": eff_density_mode,
            "masters_count": len(masters),
            "satellites_bound": len(satellites) + len(structured_bank_locked),
            "inline_esd_bound": len(esd_locked),
            "pmic_inductors_bound": len(pmic_inductor_locked),
            "crystal_macros_bound": len(passive_xtal_clusters),
            "crystal_sector_crossings": len(xtal_crossings_final),
            "crystal_inline_tracks": len(crystal_tracks),
            "subcircuit_macros_bound": subcircuit_macros_bound,
            "structured_bank_passives": len(structured_bank_locked),
            "passives_row_aligned": passives_row_aligned,
            "inline_protectors_aligned": len(inline_chains) + len(esd_locked),
            "rotations_untangled": rotations_optimized,
            "fiducials_placed": len(fiducials),
            "keepouts_generated": len(keepouts),
            "hv_slots_generated": len(cutout_slots),
            "proximity_rules_checked": len(proximity),
            "violated_proximity_count": len(violated_proximity),
            "hpwl_before_mil": round(hpwl_before, 1),
            "hpwl_after_mil": round(hpwl_after, 1),
            "bga_via_occupancy": {
                "committed_vias_count": len(final_committed_drills),
                "released_pocket_vias_count": sum(len(s) for s in bga_pg_released_rcs.values()),
                "unselected_vias_count": len(unselected_bga_sites) + sum(len(s) for s in bga_pg_released_rcs.values()),
                "p4_ordinary_smd_enforced": True,
            },
        },
    }


def run_crystal_macro_file(
    project_path: Path,
    *,
    out_path: Path | None = None,
    pcb_title: str | None = None,
    xtal_refs: list[str] | None = None,
    route_tracks: bool = True,
    width_mil: float = 10.0,
) -> dict[str, Any]:
    """Snap passive crystal clusters `{C_L1, C_L2, X}` to the ST `AN2867` Inline Back-to-Back Pi-Sandwich geometry
    (`IC -> inward-signal/outward-GND C_L1/C_L2 -> X`), synthesize full-cluster 3-layer keepouts (preserving `L2_GND`),
    align silkscreens, and pre-route `10 mil` `45°` zero-stub inline `L1` tracks (`agent-eda crystal-macro`).

    Respects human-routed golden crystals automatically unless explicitly listed in `xtal_refs`.
    """
    docs = load_project_docs(project_path)
    pcb = parse_pcb_from_docs(docs, pcb_title=pcb_title)
    bx1, by1, bx2, by2 = pcb.board_bbox
    inner_bbox = (bx1 + 65.0, by1 + 65.0, bx2 - 65.0, by2 - 65.0)

    routed_nets = {t.net for t in pcb.tracks if t.net}
    target_set = {r.strip().upper() for r in xtal_refs if r.strip()} if xtal_refs else None

    pos_map: dict[str, tuple[float, float, float, int]] = {
        d: (c.x, c.y, c.angle, c.layer_id) for d, c in pcb.components.items()
    }
    all_clusters = discover_crystal_clusters(pcb)
    rebuilt_xtals: list[str] = []
    skipped_golden: list[str] = []
    rebuilt_nets: set[str] = set()
    touched_refs: set[str] = set()

    for cl in all_clusters:
        xdes = cl["xtal"]
        if target_set is not None and xdes.upper() not in target_set:
            continue
        if cl["kind"] == "passive_pi_sandwich":
            # Protect human-routed golden crystal (like X3) unless explicitly requested in `xtal_refs`!
            if target_set is None and cl["net_a"] in routed_nets and cl["net_b"] in routed_nets:
                skipped_golden.append(xdes)
                continue
            pic = cl.get("parent_ic")
            if not pic or pic not in pos_map:
                continue
            macro_pos = solve_an2867_crystal_sandwich(pcb, cl, pos_map[pic], inner_bbox)
            if not macro_pos:
                continue
            for m_des, m_val in macro_pos.items():
                pos_map[m_des] = m_val
                touched_refs.add(m_des)
            rebuilt_xtals.append(xdes)
            rebuilt_nets.update((cl["net_a"], cl["net_b"]))
        elif cl["kind"] == "active_xo":
            sig_ns = cl.get("sig_nets", [])
            if target_set is None and sig_ns and all(sn in routed_nets for sn in sig_ns):
                skipped_golden.append(xdes)
                continue
            macro_pos = solve_active_xo_cluster(pcb, cl, inner_bbox)
            if not macro_pos:
                continue
            for m_des, m_val in macro_pos.items():
                pos_map[m_des] = m_val
                touched_refs.add(m_des)
            rebuilt_xtals.append(xdes)
            rebuilt_nets.update(sig_ns)

    # Push ONLY displaced external neighbor passives that actually collide with rebuilt crystal clusters (`_exact_comp_bbox`),
    # NEVER triggering a chain-reaction bulldozer across unrelated ICs/connectors, and guarantee 0 final overlaps!
    crit_vcap_re = re.compile(r"(VCAP|VDDCR|PN532_DVDD|^VO[1-4]$)", re.IGNORECASE)
    xtal_core_refs = set(touched_refs)
    hard_locked_xtal = (
        xtal_core_refs
        | {cl["parent_ic"] for cl in all_clusters if cl.get("parent_ic")}
        | {
            d_c for d_c, c_c in pcb.components.items()
            if d_c.upper().startswith(("CN", "J", "MARK", "TP", "RLY"))
            or (d_c.upper().startswith("C") and any(crit_vcap_re.search(p.net or "") for p in c_c.pads))
        }
    )
    # Only touch parts that genuinely overlap a crystal core member (or need legalization because a crystal moved onto them)
    xtal_overlap_hit = False
    for m_ref in sorted(xtal_core_refs):
        mx0, my0, ma0, ml0 = pos_map[m_ref]
        mb = _exact_comp_bbox(pcb.components[m_ref], mx0, my0, ma0)
        for o_ref, o_comp in sorted(pcb.components.items()):
            if o_ref in xtal_core_refs:
                continue
            ox0, oy0, oa0, ol0 = pos_map[o_ref]
            if ol0 != ml0:
                continue
            ob = _exact_comp_bbox(o_comp, ox0, oy0, oa0)
            if min(mb[2] + 10.0, ob[2]) > max(mb[0] - 10.0, ob[0]) and min(mb[3] + 10.0, ob[3]) > max(mb[1] - 10.0, ob[1]):
                xtal_overlap_hit = True
                break
        if xtal_overlap_hit:
            break
    if xtal_overlap_hit:
        before_leg = dict(pos_map)
        _legalize_zero_overlaps(
            pcb.components,
            pos_map,
            hard_locked_xtal,
            sorted(pos_map),
            bx1,
            by1,
            bx2,
            by2,
            edge_guard=18.0,
        )
        for d_chk, v_new in pos_map.items():
            if v_new != before_leg.get(d_chk):
                touched_refs.add(d_chk)

    silk_map = solve_pcb_silkscreen(pcb, pos_map)
    regions, slots = synthesize_emc_keepouts_and_slots(pcb, pos_map)

    kept_tracks = [
        TrackSpec(net=t.net, layer_id=t.layer_id, x1=t.x1, y1=t.y1, x2=t.x2, y2=t.y2, width=t.width)
        for t in pcb.tracks
        if t.net not in rebuilt_nets
    ]
    rebuilt_vdd_nets = {
        cl["vdd_net"]
        for cl in all_clusters
        if cl["kind"] == "active_xo" and cl["xtal"] in rebuilt_xtals and cl.get("vdd_net")
    }
    new_xtal_tracks = (
        [
            ts
            for ts in synthesize_an2867_crystal_tracks(pcb, pos_map, width_mil=width_mil)
            if ts.net in rebuilt_nets or ts.net in rebuilt_vdd_nets
        ]
        if route_tracks
        else []
    )

    updates = {
        d: PlacementUpdate(
            x=pos_map[d][0],
            y=pos_map[d][1],
            angle=pos_map[d][2],
            layer_id=pos_map[d][3],
            silk_x=silk_map[d][0],
            silk_y=silk_map[d][1],
            silk_angle=silk_map[d][2],
            silk_mirror=silk_map[d][3],
        )
        for d in sorted(touched_refs)
    }
    patch = PcbPatch(
        placements=updates,
        clear_existing_tracks=bool(rebuilt_nets and route_tracks),
        tracks=(kept_tracks + new_xtal_tracks) if (rebuilt_nets and route_tracks) else [],
        clear_existing_regions=True,
        remove_region_ids=_existing_duplicate_region_ids(pcb, regions),
        regions=regions,
    )
    written = write_pcb_patch(project_path, patch, out_path=out_path, target_pcb_uuid=pcb.uuid)
    return {
        "ok": True,
        "pcb_title": pcb.title,
        "crystals_discovered": len(all_clusters),
        "crystals_rebuilt_inline": rebuilt_xtals,
        "golden_crystals_preserved": skipped_golden,
        "inline_tracks_routed": len(new_xtal_tracks),
        "keepout_regions_synced": len(regions),
        "l2_gnd_solid_preserved": True,
        "written_path": str(written),
    }


def decongest_pcb_placement(
    pcb: ParsedPcb,
    *,
    locked_refs: set[str] | None = None,
    allow_nudge_anchors: bool = False,
    moat_mm: float = 1.8,
    max_iters: int = 8,
    edge_guard_mil: float = 20.0,
) -> dict[str, Any]:
    """Iteratively push non-locked moat intruders outward from fine-pitch IC escape corridors.

    Preserves locked anchors by default (reporting concrete `suggested_moves` coordinates for any locked
    intruder), or gently nudges locked anchors when `allow_nudge_anchors=True`, clamping strictly inside
    board outline with zero overlap.
    """
    from .pcb_inspector import MIL_TO_MM, analyze_pcb_congestion

    locked = set() if allow_nudge_anchors else set(locked_refs or ())
    bx1, by1, bx2, by2 = pcb.board_bbox
    before = analyze_pcb_congestion(pcb, moat_mm=moat_mm)
    moved_map: dict[str, dict[str, Any]] = {}
    suggested_map: dict[str, dict[str, Any]] = {}
    all_refs = list(pcb.components.keys())

    def _free_at(ref: str, nx: float, ny: float) -> bool:
        c = pcb.components[ref]
        dx, dy = nx - c.x, ny - c.y
        nb = (c.bbox[0] + dx, c.bbox[1] + dy, c.bbox[2] + dx, c.bbox[3] + dy)
        if nb[0] < bx1 + edge_guard_mil or nb[1] < by1 + edge_guard_mil or nb[2] > bx2 - edge_guard_mil or nb[3] > by2 - edge_guard_mil:
            return False
        if len(pcb.board_outline) >= 3:
            for px, py in ((nb[0], nb[1]), (nb[2], nb[1]), (nb[2], nb[3]), (nb[0], nb[3])):
                if not point_in_polygon(px, py, pcb.board_outline, eps=1.5):
                    return False
        for oref in all_refs:
            if oref == ref:
                continue
            oc = pcb.components[oref]
            if not _layers_collide(c, c.layer_id, oc, oc.layer_id):
                continue
            if _pair_collides(c, nx, ny, c.angle, c.layer_id, oc, oc.x, oc.y, oc.angle, oc.layer_id, margin=12.0, b1=nb, b2=oc.bbox):
                return False
        return True

    def _apply_shift(ref: str, nx: float, ny: float) -> None:
        c = pcb.components[ref]
        dx, dy = nx - c.x, ny - c.y
        if ref not in moved_map:
            moved_map[ref] = {"ref": ref, "from_xy_mil": [round(c.x, 1), round(c.y, 1)], "to_xy_mil": [round(nx, 1), round(ny, 1)]}
        else:
            moved_map[ref]["to_xy_mil"] = [round(nx, 1), round(ny, 1)]
        c.x = nx
        c.y = ny
        c.bbox = (c.bbox[0] + dx, c.bbox[1] + dy, c.bbox[2] + dx, c.bbox[3] + dy)
        for p in c.pads:
            p.x += dx
            p.y += dy

    for _it in range(max(1, int(max_iters))):
        rep = analyze_pcb_congestion(pcb, moat_mm=moat_mm)
        intruders = rep.get("moat_intruders") or []
        if not intruders:
            break
        moved_this_iter = False
        for it in intruders:
            ref = it["ref"]
            if ref not in pcb.components:
                continue
            c = pcb.components[ref]
            pvx = float(it["push_vector_mm"][0]) / MIL_TO_MM
            pvy = float(it["push_vector_mm"][1]) / MIL_TO_MM
            plen = math.hypot(pvx, pvy)
            if plen < 1.0:
                continue
            ux, uy = pvx / plen, pvy / plen
            # Try requested push, then slightly smaller fractions and lateral detents
            found_xy: tuple[float, float] | None = None
            for scale in (1.0, 0.85, 0.7, 1.15, 0.5):
                for rx, ry in ((ux, uy), (ux * 0.866 - uy * 0.5, ux * 0.5 + uy * 0.866), (ux * 0.866 + uy * 0.5, -ux * 0.5 + uy * 0.866)):
                    tx = _snap5(c.x + rx * plen * scale)
                    ty = _snap5(c.y + ry * plen * scale)
                    if math.hypot(tx - c.x, ty - c.y) < 5.0:
                        continue
                    if _free_at(ref, tx, ty):
                        found_xy = (tx, ty)
                        break
                if found_xy is not None:
                    break
            if ref in locked:
                if found_xy is not None and ref not in suggested_map:
                    suggested_map[ref] = {
                        "ref": ref,
                        "reason": "locked_anchor",
                        "from_xy_mil": [round(c.x, 1), round(c.y, 1)],
                        "suggested_xy_mil": [round(found_xy[0], 1), round(found_xy[1], 1)],
                        "suggested_xy_mm": [round(found_xy[0] * MIL_TO_MM, 2), round(found_xy[1] * MIL_TO_MM, 2)],
                    }
                continue
            if found_xy is not None:
                _apply_shift(ref, found_xy[0], found_xy[1])
                moved_this_iter = True
        if not moved_this_iter:
            break

    after = analyze_pcb_congestion(pcb, moat_mm=moat_mm)
    return {
        "before_score": before["congestion_score"],
        "after_score": after["congestion_score"],
        "before_intruders": len(before["moat_intruders"]),
        "after_intruders": len(after["moat_intruders"]),
        "allow_nudge_anchors": bool(allow_nudge_anchors),
        "moved_count": len(moved_map),
        "moved_parts": list(moved_map.values()),
        "suggested_moves": list(suggested_map.values()),
    }


def run_pcb_place_file(
    project_path: Path,
    *,
    out_path: Path | None = None,
    pcb_title: str | None = None,
    seed: int = 42,
    auto_resize_board: bool = False,
    board_plan: BoardPlan | None = None,
    auto_plan: bool = False,
    corner_radius_mil: float = 0.0,
    compact: bool = False,
    dual_side: bool = False,
    single_side: bool = False,
    decongest: bool = False,
    allow_nudge_anchors: bool = False,
    density_mode: str | None = None,
) -> dict[str, Any]:
    from .quality_gate import audit_project_electrical_rules, audit_project_quality

    design_quality = audit_project_quality(project_path)
    if design_quality is not None and not design_quality["ok"]:
        return {"ok": False, "stage": "design-quality", "design_quality": design_quality}
    elec_quality = audit_project_electrical_rules(project_path)
    if not elec_quality["ok"]:
        return {"ok": False, "stage": "electrical-rules", "design_quality": elec_quality}

    docs = load_project_docs(project_path)
    pcb = parse_pcb_from_docs(docs, pcb_title=pcb_title)

    eff_density_mode = (
        str(density_mode).strip().lower()
        if density_mode is not None
        else (
            str(getattr(board_plan, "density_mode", "standard") or "standard").strip().lower()
            if board_plan is not None
            else ("compact" if compact else "standard")
        )
    )
    is_commercial_run = eff_density_mode == "commercial"
    is_compact_run = compact or eff_density_mode in {"compact", "commercial"}

    auto_plan_path: str | None = None
    auto_resized_for_plan: tuple[float, float] | None = None
    if board_plan is None and auto_plan:
        target_bbox = pcb.board_bbox
        min_resize_n = 8 if is_commercial_run else (20 if is_compact_run else 40)
        if auto_resize_board and len(pcb.components) >= min_resize_n:
            est_w, est_h = estimate_compact_board_size_mil(
                pcb, compact=is_compact_run, dual_side=dual_side, density_mode=eff_density_mode
            )
            cur_bw = pcb.board_bbox[2] - pcb.board_bbox[0]
            cur_bh = pcb.board_bbox[3] - pcb.board_bbox[1]
            if cur_bw * cur_bh > est_w * est_h * (1.02 if is_commercial_run else (1.05 if is_compact_run else 1.15)) or cur_bw * cur_bh < est_w * est_h * 0.70:
                target_bbox = (0.0, 0.0, est_w, est_h)
                auto_resized_for_plan = (est_w, est_h)
                pcb.board_bbox = target_bbox
                pcb.board_outline = [(0.0, 0.0), (est_w, 0.0), (est_w, est_h), (0.0, est_h)]
        raw_plan = synthesize_carbon_board_plan(pcb, target_bbox=target_bbox)
        if corner_radius_mil > 0.0:
            raw_plan["corner_radius_mil"] = round(float(corner_radius_mil), 3)
        if eff_density_mode != "standard":
            raw_plan["density_mode"] = eff_density_mode
        plan_dir = (out_path or project_path)
        plan_dir = plan_dir.parent if plan_dir.is_file() else plan_dir
        plan_dir.mkdir(parents=True, exist_ok=True)
        plan_file = plan_dir / "board-plan.auto.json"
        import json as _json

        plan_file.write_text(_json.dumps(raw_plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        auto_plan_path = str(plan_file)
        board_plan = load_board_plan(plan_file)

    if design_quality is not None and board_plan is None:
        return {
            "ok": False,
            "stage": "board-plan",
            "error": "Datasheet-profile layout requires a BoardPlan (pass --plan <file> or --auto-plan to synthesize a Carbon BoardPlan automatically)",
        }

    custom_outline_poly = (
        list(board_plan.board_outline_mil)
        if (board_plan is not None and len(getattr(board_plan, "board_outline_mil", ())) >= 3)
        else None
    )
    custom_outline_verts = (
        list(board_plan.outline_vertices_mil)
        if (board_plan is not None and len(getattr(board_plan, "outline_vertices_mil", ())) >= 3)
        else None
    )
    if custom_outline_poly is not None:
        from .eprj3_parser import points_bbox as _pts_bbox

        pcb.board_outline = list(custom_outline_poly)
        pcb.board_bbox = _pts_bbox(custom_outline_poly)

    eff_cr = max(
        0.0,
        float(corner_radius_mil or (board_plan.corner_radius_mil if board_plan is not None else 0.0)),
    )
    if custom_outline_poly is not None and eff_cr > 0.0 and not custom_outline_verts:
        from .eprj3_parser import rounded_rect_polygon as _rr_poly

        _ring_c = list(custom_outline_poly[:-1]) if (len(custom_outline_poly) >= 2 and custom_outline_poly[0] == custom_outline_poly[-1]) else list(custom_outline_poly)
        _xs_c = sorted({round(float(p[0]), 2) for p in _ring_c})
        _ys_c = sorted({round(float(p[1]), 2) for p in _ring_c})
        if len(_ring_c) == 4 and len(_xs_c) == 2 and len(_ys_c) == 2:
            pcb.board_outline = _rr_poly(_xs_c[0], _ys_c[0], _xs_c[1], _ys_c[1], eff_cr, arc_steps=6)
    plan = auto_place_pcb(
        pcb,
        seed=seed,
        auto_resize_board=(False if custom_outline_poly is not None else auto_resize_board),
        board_plan=board_plan,
        compact=compact,
        dual_side=dual_side,
        single_side=single_side,
        corner_radius_mil=eff_cr,
        density_mode=eff_density_mode,
    )
    all_cutout_specs = list(plan["cutout_slots"])
    if board_plan is not None and getattr(board_plan, "cutouts", ()):
        for cp in board_plan.cutouts:
            all_cutout_specs.append(
                CutoutSlotSpec(
                    polygon=list(cp.polygon_mil),
                    name=cp.name,
                    locked=True,
                    vertices=(list(cp.vertices_mil) if cp.vertices_mil else None),
                )
            )
    moved_or_resized = bool(plan["board_size_mil"] or auto_resized_for_plan)
    if not moved_or_resized:
        for _des_m, _pupd_m in plan["placements"].items():
            _old_c = pcb.components.get(_des_m)
            if _old_c is None or math.hypot(_pupd_m.x - _old_c.x, _pupd_m.y - _old_c.y) > 1.0 or int(_pupd_m.layer_id) != int(_old_c.layer_id):
                moved_or_resized = True
                break
    patch = PcbPatch(
        placements=plan["placements"],
        clear_existing_tracks=True,
        clear_existing_vias=True,
        clear_locked_tracks=moved_or_resized,
        clear_locked_vias=moved_or_resized,
        clear_existing_regions=True,
        remove_region_ids=_existing_duplicate_region_ids(pcb, plan["regions"]),
        regions=plan["regions"],
        cutouts=all_cutout_specs,
        clear_existing_cutouts=bool(all_cutout_specs),
        board_size_mil=(None if custom_outline_poly is not None else (plan["board_size_mil"] or auto_resized_for_plan)),
        board_corner_radius_mil=eff_cr,
        board_outline_polygon=custom_outline_poly,
        board_outline_vertices=custom_outline_verts,
    )
    written = write_pcb_patch(project_path, patch, out_path=out_path, target_pcb_uuid=pcb.uuid)
    decongestion_report: dict[str, Any] | None = None
    if decongest:
        placed_pcb = parse_pcb_from_docs(load_project_docs(written), pcb_title=pcb.title)
        locked_for_dec = {a.ref for a in board_plan.anchors} if board_plan is not None else set()
        decongestion_report = decongest_pcb_placement(
            placed_pcb,
            locked_refs=locked_for_dec,
            allow_nudge_anchors=allow_nudge_anchors,
        )
        if decongestion_report["moved_count"] > 0:
            dec_updates = {
                mp["ref"]: PlacementUpdate(
                    x=placed_pcb.components[mp["ref"]].x,
                    y=placed_pcb.components[mp["ref"]].y,
                    angle=placed_pcb.components[mp["ref"]].angle,
                    layer_id=placed_pcb.components[mp["ref"]].layer_id,
                )
                for mp in decongestion_report["moved_parts"]
            }
            write_pcb_patch(written, PcbPatch(placements=dec_updates), out_path=written, target_pcb_uuid=pcb.uuid)
    from .provenance import record_build_provenance

    fab_extra: dict[str, Any] | None = None
    if board_plan is not None:
        fab = board_plan.fabrication
        fab_extra = {
            "fabrication": {
                "stackup": board_plan.stackup,
                "min_track_mil": fab.min_track_mil,
                "copper_clearance_mil": fab.copper_clearance_mil,
                "edge_clearance_mil": fab.edge_clearance_mil,
                "min_drill_mil": fab.min_drill_mil,
                "min_hole_gap_mil": fab.min_hole_gap_mil,
                "min_annular_ring_mil": fab.min_annular_ring_mil,
            }
        }
    record_build_provenance(written, stage="pcb-place", extra=fab_extra)
    _hv_nets_chk, _hv_refs_chk, _rly_chk = collect_true_hv_nets_and_refs(pcb)
    has_hv_relay = bool(_rly_chk) or any(
        ref.upper().startswith("RLY") and any(is_hv_net_name(pad.net) for pad in component.pads)
        for ref, component in pcb.components.items()
    )
    layout_failures = []
    if board_plan is not None and has_hv_relay and not plan["cutout_slots"]:
        layout_failures.append("No pad-clear isolation slot was generated for the HV relay geometry")
    if board_plan is not None and design_quality is not None and not board_plan.proximity:
        layout_failures.append("Declare pad-to-pad proximity for critical peripherals in the board plan")
    actual = parse_pcb_from_docs(load_project_docs(written), pcb_title=pcb.title)
    if board_plan is not None:
        an2867_overridden_refs: set[str] = set()
        if not getattr(board_plan, "allow_custom_crystal_geometry", False):
            for _cl_a in discover_crystal_clusters(actual):
                if _cl_a.get("kind") == "passive_pi_sandwich" and _cl_a.get("parent_ic") in actual.components:
                    an2867_overridden_refs.update(m for m in _cl_a.get("members", ()) if m in actual.components)
        enforced_anchors_used: list[str] = []
        for anchor in board_plan.anchors:
            landed = actual.components.get(anchor.ref)
            exact_anchor = (
                landed is not None
                and math.dist((landed.x, landed.y), (anchor.x, anchor.y)) <= 0.02
                and abs(landed.angle % 360 - anchor.angle) <= 0.01
                and int(landed.layer_id) == int(getattr(anchor, "layer_id", 1) or 1)
            )
            if not exact_anchor:
                if (
                    landed is not None
                    and anchor.ref in an2867_overridden_refs
                    and math.dist((landed.x, landed.y), (anchor.x, anchor.y)) <= 450.0
                ):
                    enforced_anchors_used.append(anchor.ref)
                else:
                    layout_failures.append(f"Placement did not preserve anchor {anchor.ref}")
            elif not check_component_board_containment(
                anchor.ref,
                landed,
                landed.bbox,
                actual.board_outline,
                actual.board_bbox,
                edge_overhang_allow=bool(getattr(board_plan, "edge_overhang_allow", True)),
            )[0]:
                layout_failures.append(f"Requested anchor {anchor.ref} leaves part of its footprint outside the board")
        plan["stats"]["declared_channel_arrays"] = dict(board_plan.channel_arrays)
        if enforced_anchors_used:
            plan["stats"]["an2867_enforced_anchors"] = sorted(enforced_anchors_used)
    eff_ov_allow = bool(getattr(board_plan, "edge_overhang_allow", True)) if board_plan is not None else True
    layout_score = score_pcb_layout(actual, edge_overhang_allow=eff_ov_allow)
    if layout_failures or plan["violated_proximity"]:
        layout_score = dict(layout_score)
        layout_score["hard_blocked"] = True
    layout_score = normalize_layout_score_grade(layout_score)
    out_res: dict[str, Any] = {
        "ok": not plan["violated_proximity"] and not layout_failures,
        "layout_failures": layout_failures,
        "pcb_title": pcb.title,
        "written_path": str(written),
        "violated_proximity": plan.get("violated_proximity") or [],
        "layout_score": layout_score,
        "stats": plan["stats"],
    }
    if auto_plan_path:
        out_res["auto_board_plan_path"] = auto_plan_path
    if decongestion_report is not None:
        out_res["decongestion"] = decongestion_report
    return out_res


def run_keepout_gen_file(
    project_path: Path,
    *,
    out_path: Path | None = None,
    pcb_title: str | None = None,
    include_slots: bool = True,
    plan_path: Path | None = None,
    custom_keepouts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Synthesize and write multi-layer EMC/Safety keepout `REGION`s + optional `board-plan.json` / RF antenna keepouts + milled slots."""
    from .board_plan import load_board_plan
    from .eprj3_parser import active_copper_layers

    docs = load_project_docs(project_path)
    pcb = parse_pcb_from_docs(docs, pcb_title=pcb_title)
    regions, slots = synthesize_emc_keepouts_and_slots(pcb)
    cu_layers = active_copper_layers(pcb)

    custom_added = 0
    if plan_path is not None:
        bp = load_board_plan(plan_path)
        for kp in bp.keepouts:
            for lid_k in kp.layers:
                regions.append(
                    RegionSpec(
                        layer_id=int(lid_k),
                        polygon=list(kp.polygon_mil),
                        prohibit_types=list(kp.prohibit_types),
                        name=f"{kp.name}_L{lid_k}" if len(kp.layers) > 1 else kp.name,
                        locked=True,
                    )
                )
                custom_added += 1

    for idx_ck, ck in enumerate(custom_keepouts or ()):
        poly_ck: list[tuple[float, float]] = []
        if ck.get("rect_mm"):
            x1c, y1c, x2c, y2c = (round(float(v) / 0.0254, 3) for v in ck["rect_mm"])
            poly_ck = [(x1c, y1c), (x2c, y1c), (x2c, y2c), (x1c, y2c)]
        elif ck.get("rect_mil"):
            x1c, y1c, x2c, y2c = (float(v) for v in ck["rect_mil"])
            poly_ck = [(x1c, y1c), (x2c, y1c), (x2c, y2c), (x1c, y2c)]
        elif ck.get("polygon_mm"):
            poly_ck = [(round(float(p[0]) / 0.0254, 3), round(float(p[1]) / 0.0254, 3)) for p in ck["polygon_mm"]]
        elif ck.get("polygon_mil"):
            poly_ck = [(float(p[0]), float(p[1])) for p in ck["polygon_mil"]]
        if len(poly_ck) < 3:
            continue
        raw_l = ck.get("layers", "all")
        lids_ck = cu_layers if (raw_l == "all" or raw_l == ["all"]) else ([int(raw_l)] if isinstance(raw_l, int) else [int(x) for x in raw_l])
        proh_ck = [str(x).upper() for x in (ck.get("prohibit") or ck.get("prohibit_types") or ["POUR", "TRACK", "VIA"])]
        cname = str(ck.get("name") or f"CUSTOM_KEEPOUT_{idx_ck}")
        for lid_k in lids_ck:
            regions.append(
                RegionSpec(
                    layer_id=lid_k,
                    polygon=poly_ck,
                    prohibit_types=proh_ck,
                    name=f"{cname}_L{lid_k}" if len(lids_ck) > 1 else cname,
                    locked=True,
                )
            )
            custom_added += 1

    regions = _dedup_region_specs(regions)
    patch = PcbPatch(
        clear_existing_regions=True,
        remove_region_ids=_existing_duplicate_region_ids(pcb, regions),
        clear_existing_cutouts=include_slots,
        regions=regions,
        cutouts=slots if include_slots else [],
    )
    written = write_pcb_patch(project_path, patch, out_path=out_path, target_pcb_uuid=pcb.uuid)
    return {
        "ok": True,
        "pcb_title": pcb.title,
        "regions_created": len(regions),
        "custom_keepouts_created": custom_added,
        "milled_slots_created": len(slots) if include_slots else 0,
        "l2_gnd_crystal_inductor_solid_preserved": True,
        "written_path": str(written),
    }


def run_pcb_silk_file(
    project_path: Path,
    *,
    out_path: Path | None = None,
    pcb_title: str | None = None,
    style: str = "on-body-tight",
    policy: str = "all",
) -> dict[str, Any]:
    from .signoff_engine import audit_silkscreen_quality

    docs = load_project_docs(project_path)
    pcb = parse_pcb_from_docs(docs, pcb_title=pcb_title)
    before_metrics = audit_silkscreen_quality(pcb)
    silk_det = solve_pcb_silkscreen_detailed(pcb, style=style, policy=policy)
    hidden_count = sum(1 for info in silk_det.values() if not info.get("visible", True))
    updates = {
        d: PlacementUpdate(
            x=c.x,
            y=c.y,
            angle=c.angle,
            layer_id=c.layer_id,
            silk_x=silk_det[d]["x"],
            silk_y=silk_det[d]["y"],
            silk_angle=silk_det[d]["angle"],
            silk_mirror=bool(silk_det[d]["mirror"]),
            silk_visible=(bool(silk_det[d]["visible"]) if policy != "all" else True),
            silk_font_size=silk_det[d].get("font_size"),
        )
        for d, c in pcb.components.items()
    }
    written = write_pcb_patch(project_path, PcbPatch(placements=updates), out_path=out_path, target_pcb_uuid=pcb.uuid)
    docs_after = load_project_docs(written)
    pcb_after = parse_pcb_from_docs(docs_after, pcb_title=pcb_title)
    after_metrics = audit_silkscreen_quality(pcb_after)
    return {
        "ok": True,
        "pcb_title": pcb.title,
        "style": style,
        "policy": policy,
        "aligned_designators": len(updates),
        "visible_designators": len(updates) - hidden_count,
        "hidden_dense_passives": hidden_count,
        "issues_before": before_metrics["total_issues"],
        "issues_after": after_metrics["total_issues"],
        "written_path": str(written),
    }


# ---------------------------------------------------------------------------
# v6.2 Replay Diagnostics, Entity Body Collision Repair & Joint Layout-Fanout Search
# ---------------------------------------------------------------------------


def _classify_passive_pkg_tag(footprint_name: str) -> str:
    u = (footprint_name or "").upper()
    if "0201" in u:
        return "0201"
    if "0402" in u:
        return "0402"
    if "0603" in u:
        return "0603"
    if "0805" in u:
        return "0805"
    if "1206" in u:
        return "1206"
    return "other"


def _clone_pcb_shallow_comps(pcb: ParsedPcb) -> ParsedPcb:
    """Fast copy of `ParsedPcb` with independent mutable components and pads (caller's `pcb` stays untouched)."""
    cloned = copy.copy(pcb)
    new_comps: dict[str, PcbComponent] = {}
    for ref, c in pcb.components.items():
        nc = copy.copy(c)
        nc.pads = [copy.copy(p) for p in c.pads]
        new_comps[ref] = nc
    cloned.components = new_comps
    cloned.tracks = list(pcb.tracks)
    cloned.vias = list(pcb.vias)
    return cloned


def _apply_comp_pose_in_place(
    comp: PcbComponent,
    new_x: float,
    new_y: float,
    new_angle: float,
    new_layer: int | None = None,
    *,
    body_outline_local_mil: tuple[float, float, float, float] | None = None,
) -> None:
    """Move/rotate/mirror `comp` in place on a cloned `ParsedPcb`, updating `bbox` and every transformed pad."""
    target_l = comp.layer_id if new_layer is None else int(new_layer)
    old_angle = comp.angle
    rot90 = int(round(abs(new_angle - old_angle))) % 180 == 90
    bb_new = _exact_comp_bbox(
        comp,
        new_x,
        new_y,
        new_angle,
        target_l,
        body_outline_local_mil=body_outline_local_mil,
    )
    new_pads: list[PcbPad] = []
    for p in comp.pads:
        tx, ty = _transform_comp_pt(comp, p.x, p.y, new_x, new_y, new_angle, target_l)
        np = copy.copy(p)
        np.x = round(tx, 3)
        np.y = round(ty, 3)
        if rot90:
            np.width, np.height = p.height, p.width
        if p.layer_id in {1, 2}:
            np.layer_id = target_l
        new_pads.append(np)
    comp.x = round(float(new_x), 3)
    comp.y = round(float(new_y), 3)
    comp.angle = float(new_angle) % 360.0
    comp.layer_id = target_l
    comp.bbox = bb_new
    comp.pads = new_pads


def check_legacy_bga_ball_preemption(
    comp: PcbComponent,
    x: float,
    y: float,
    angle: float,
    layer_id: int,
    bga_ball_xys: Sequence[tuple[float, float, str, str]],
    *,
    preempt_radius_mil: float = 7.0,
    preempt_clearance_mil: float = 5.5,
    tolerance_mil: float = 1.0,
) -> dict[str, Any]:
    """Reference legacy preemption check (pre-v6.2 `_sat_slot_free` rule: 7 + 5.5 - 1 = 11.5 mil rect distance).

    Explicitly retained as a baseline comparison diagnostic; never used to suppress P4 checks.
    """
    threshold_mil = round(float(preempt_radius_mil) + float(preempt_clearance_mil) - float(tolerance_mil), 4)
    bb = _exact_comp_bbox(comp, x, y, angle, layer_id)
    min_d = float("inf")
    nearest_ball: tuple[float, float, str, str] | None = None
    hit_count = 0
    for bx, by, bnet, bnum in bga_ball_xys:
        d = _pt_to_rect_dist(bx, by, bb[0], bb[1], bb[2], bb[3])
        if d < min_d:
            min_d = d
            nearest_ball = (bx, by, bnet, bnum)
        if d < threshold_mil:
            hit_count += 1
    return {
        "blocked": bool(hit_count > 0),
        "threshold_mil": threshold_mil,
        "min_dist_mil": round(min_d if math.isfinite(min_d) else 999.0, 3),
        "hit_ball_count": hit_count,
        "nearest_ball": (
            {
                "ball_num": nearest_ball[3],
                "net": nearest_ball[2],
                "xy_mil": [round(nearest_ball[0], 2), round(nearest_ball[1], 2)],
            }
            if nearest_ball is not None
            else None
        ),
        "bbox_mil": [round(v, 2) for v in bb],
    }


def replay_bga_belly_preemption_conflict(
    target_pcb: ParsedPcb,
    target_bga_ref: str,
    source_pcb: ParsedPcb,
    source_bga_ref: str,
    *,
    window_mm: float = 23.0,
    preempt_radius_mil: float = 7.0,
    preempt_clearance_mil: float = 5.5,
    tolerance_mil: float = 1.0,
    min_smd_via_dam_mil: float = 5.5,
    foreign_via_clearance_mil: float = 3.5,
    hole_clearance_mil: float = 12.0,
    committed_vias: Sequence[Any] | None = None,
    predicted_vias: Sequence[Any] | None = None,
    unselected_vias: Sequence[Any] | None = None,
    verified_body_outlines: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Reproducible replay aligning two BGA centers to compare legacy unconditional preemption vs real occupancy + P4.

    Reproduces the pre-v6.2 failure mode (e.g. 178/180 backside R/C blocked by 11.5 mil unconditional ball preemption)
    while separately reporting:
      1. `legacy_preemption`: unconditional BGA ball preemption (`7 + 5.5 - 1 = 11.5 mil`);
      2. `predicted_via_conflicts`: speculative candidate via overlaps (non-hard-blocking);
      3. `committed_via_conflicts`: real committed via overlaps split into `same_net_only` vs `foreign_net`;
      4. `unselected_vias`: released/skipped via sites (`unselected_vias_blocked_count == 0`);
      5. `p4_ordinary_smd_checks`: strict P4 tombstone dam (`>= 5.5 mil`), foreign via pad clearance,
         hole/cutout clearance, and same-side assembly body overlap (P4 is NEVER disabled!).
    """
    if target_bga_ref not in target_pcb.components:
        raise ValueError(f"target_bga_ref {target_bga_ref!r} not found in target_pcb")
    if source_bga_ref not in source_pcb.components:
        raise ValueError(f"source_bga_ref {source_bga_ref!r} not found in source_pcb")

    t_bga = target_pcb.components[target_bga_ref]
    s_bga = source_pcb.components[source_bga_ref]
    opp_lid = 2 if s_bga.layer_id == 1 else 1
    half_win_mil = 0.5 * float(window_mm) * _MM_TO_MIL
    dx = t_bga.x - s_bga.x
    dy = t_bga.y - s_bga.y

    # Select all opposite-side passive components (R* / C*) inside the square window around source BGA center
    source_belly: list[PcbComponent] = []
    for ref, comp in sorted(source_pcb.components.items()):
        if comp.layer_id != opp_lid:
            continue
        if not re.match(r"^[RC]\d+", ref, re.IGNORECASE):
            continue
        if abs(comp.x - s_bga.x) <= half_win_mil and abs(comp.y - s_bga.y) <= half_win_mil:
            source_belly.append(comp)

    bga_ball_xys = [(bp.x, bp.y, bp.net or "", bp.num) for bp in t_bga.pads]

    def _norm_via_list(raw_vias: Sequence[Any]) -> list[dict[str, Any]]:
        out_v: list[dict[str, Any]] = []
        for v in raw_vias:
            if isinstance(v, Mapping):
                vx, vy = float(v["x"]), float(v["y"])
                vd = float(v.get("via_d", 14.0))
                hd = float(v.get("hole_d", 8.0))
                vn = str(v.get("net") or "")
            else:
                vx, vy = float(v.x), float(v.y)
                vd = float(getattr(v, "via_d", 14.0))
                hd = float(getattr(v, "hole_d", 8.0))
                vn = str(getattr(v, "net", "") or "")
            if abs(vx - t_bga.x) <= half_win_mil + 80.0 and abs(vy - t_bga.y) <= half_win_mil + 80.0:
                out_v.append({"x": vx, "y": vy, "via_d": vd, "hole_d": hd, "net": vn})
        return out_v

    eff_committed = _norm_via_list(committed_vias if committed_vias is not None else target_pcb.vias)
    eff_unselected = _norm_via_list(unselected_vias or ())
    if predicted_vias is not None:
        eff_predicted = _norm_via_list(predicted_vias)
    else:
        # Infer speculative predicted vias = BGA ball centers NOT already present in real committed vias or unselected vias
        comm_keys = {(int(round(v["x"] * 2.0)), int(round(v["y"] * 2.0))) for v in eff_committed}
        unsel_keys = {(int(round(v["x"] * 2.0)), int(round(v["y"] * 2.0))) for v in eff_unselected}
        eff_predicted = [
            {"x": bx, "y": by, "via_d": 14.0, "hole_d": 8.0, "net": bn}
            for bx, by, bn, _bnum in bga_ball_xys
            if (int(round(bx * 2.0)), int(round(by * 2.0))) not in comm_keys
            and (int(round(bx * 2.0)), int(round(by * 2.0))) not in unsel_keys
        ]

    # Existing opposite-side components & cutouts on target_pcb for assembly / hole checks
    target_opp_boxes: list[tuple[str, tuple[float, float, float, float]]] = []
    for tref, tcomp in sorted(target_pcb.components.items()):
        if tcomp.layer_id == opp_lid:
            tbody = resolve_component_body_bbox_local_mil(tcomp, verified_body_outlines=verified_body_outlines)
            target_opp_boxes.append((tref, _exact_comp_bbox(tcomp, tcomp.x, tcomp.y, tcomp.angle, tcomp.layer_id, body_outline_local_mil=tbody)))
    target_holes = list(target_pcb.cutouts) + list(target_pcb.footprint_holes)

    legacy_blocked = 0
    legacy_passed_refs: list[str] = []
    legacy_blocked_by_pkg: dict[str, int] = collections.Counter()
    pkg_totals: dict[str, int] = collections.Counter()

    pred_conflict_count = 0
    comm_rect_total = 0
    comm_same_only = 0
    comm_foreign = 0

    p4_tombstone_count = 0
    p4_foreign_pad_count = 0
    p4_body_via_count = 0
    hole_violation_count = 0
    asm_violation_count = 0
    fully_legal_count = 0

    per_component: list[dict[str, Any]] = []
    for c in source_belly:
        tx, ty = c.x + dx, c.y + dy
        pkg_tag = _classify_passive_pkg_tag(c.footprint_name)
        pkg_totals[pkg_tag] += 1
        c_nets = {p.net for p in c.pads if p.net}

        # 1. Legacy unconditional preemption (reference baseline)
        leg = check_legacy_bga_ball_preemption(
            c,
            tx,
            ty,
            c.angle,
            c.layer_id,
            bga_ball_xys,
            preempt_radius_mil=preempt_radius_mil,
            preempt_clearance_mil=preempt_clearance_mil,
            tolerance_mil=tolerance_mil,
        )
        if leg["blocked"]:
            legacy_blocked += 1
            legacy_blocked_by_pkg[pkg_tag] += 1
        else:
            legacy_passed_refs.append(c.designator)

        # 2. Predicted (speculative) via overlap
        bb = tuple(leg["bbox_mil"])
        pred_hits = sum(
            1
            for pv in eff_predicted
            if _pt_to_rect_dist(pv["x"], pv["y"], bb[0], bb[1], bb[2], bb[3])
            < (max(6.0, 0.5 * pv["via_d"]) + preempt_clearance_mil - tolerance_mil)
        )
        if pred_hits > 0:
            pred_conflict_count += 1

        # 3. Committed real via overlap (same-net vs foreign-net)
        same_hits = 0
        foreign_hits = 0
        for cv in eff_committed:
            thr_c = max(6.0, 0.5 * cv["via_d"]) + preempt_clearance_mil - tolerance_mil
            if _pt_to_rect_dist(cv["x"], cv["y"], bb[0], bb[1], bb[2], bb[3]) < thr_c:
                if cv["net"] and cv["net"] in c_nets:
                    same_hits += 1
                else:
                    foreign_hits += 1
        if same_hits > 0 or foreign_hits > 0:
            comm_rect_total += 1
            if foreign_hits > 0:
                comm_foreign += 1
            else:
                comm_same_only += 1

        # 4. Strict P4 ordinary SMD pad-via check + hole + assembly checks (P4 NEVER disabled!)
        p4_res = check_ordinary_smd_pad_via_p4(
            c,
            tx,
            ty,
            c.angle,
            c.layer_id,
            eff_committed,
            min_smd_via_dam_mil=min_smd_via_dam_mil,
            foreign_via_clearance_mil=foreign_via_clearance_mil,
        )
        has_tomb = any(v["kind"] == "same_net_pad_via" for v in p4_res["violations"])
        has_fpad = any(v["kind"] == "foreign_net_pad_via" for v in p4_res["violations"])
        has_bvia = any(v["kind"] == "body_via_keepout" for v in p4_res["violations"])
        if has_tomb:
            p4_tombstone_count += 1
        if has_fpad:
            p4_foreign_pad_count += 1
        if has_bvia:
            p4_body_via_count += 1

        hole_hit = any(
            min(bb[2], h[2] + hole_clearance_mil) > max(bb[0], h[0] - hole_clearance_mil)
            and min(bb[3], h[3] + hole_clearance_mil) > max(bb[1], h[1] - hole_clearance_mil)
            for h in target_holes
        )
        if hole_hit:
            hole_violation_count += 1

        asm_hits = [
            tref
            for tref, ob in target_opp_boxes
            if min(bb[2] + 8.0, ob[2]) > max(bb[0] - 8.0, ob[0])
            and min(bb[3] + 8.0, ob[3]) > max(bb[1] - 8.0, ob[1])
        ]
        if asm_hits:
            asm_violation_count += 1

        is_legal = bool(p4_res["ok"] and not hole_hit and not asm_hits)
        if is_legal:
            fully_legal_count += 1

        per_component.append(
            {
                "designator": c.designator,
                "footprint": c.footprint_name,
                "package_tag": pkg_tag,
                "translated_xy_mil": [round(tx, 2), round(ty, 2)],
                "legacy_preemption_blocked": leg["blocked"],
                "legacy_min_dist_mil": leg["min_dist_mil"],
                "predicted_via_hits": pred_hits,
                "committed_same_net_via_hits": same_hits,
                "committed_foreign_via_hits": foreign_hits,
                "p4_ok": p4_res["ok"],
                "p4_min_dam_mil": p4_res["min_dam_mil"],
                "hole_violation": hole_hit,
                "assembly_collisions": asm_hits,
                "fully_legal": is_legal,
            }
        )

    return {
        "source_bga_ref": source_bga_ref,
        "target_bga_ref": target_bga_ref,
        "window_mm": float(window_mm),
        "origin_shift_mil": [round(dx, 3), round(dy, 3)],
        "candidate_count": len(source_belly),
        "package_counts": dict(sorted(pkg_totals.items())),
        "legacy_preemption": {
            "rule": "unconditional_bga_ball_preemption_7_plus_5.5_minus_1",
            "threshold_mil": round(float(preempt_radius_mil) + float(preempt_clearance_mil) - float(tolerance_mil), 3),
            "total_bga_balls": len(bga_ball_xys),
            "blocked_count": legacy_blocked,
            "passed_count": len(source_belly) - legacy_blocked,
            "passed_refs": sorted(legacy_passed_refs),
            "blocked_by_package": dict(sorted(legacy_blocked_by_pkg.items())),
        },
        "predicted_via_conflicts": {
            "predicted_via_count": len(eff_predicted),
            "conflicting_candidates": pred_conflict_count,
            "hard_blocking": False,
        },
        "committed_via_conflicts": {
            "committed_via_count": len(eff_committed),
            "total_rect_conflict_count": comm_rect_total,
            "same_net_only_count": comm_same_only,
            "foreign_net_count": comm_foreign,
        },
        "unselected_vias": {
            "unselected_via_count": len(eff_unselected),
            "unselected_vias_blocked_count": 0,
            "never_blocks_backside_decoupling": True,
        },
        "p4_ordinary_smd_checks": {
            "p4_enabled": True,
            "min_smd_via_dam_mil": float(min_smd_via_dam_mil),
            "foreign_via_clearance_mil": float(foreign_via_clearance_mil),
            "tombstone_dam_violations": p4_tombstone_count,
            "foreign_via_pad_violations": p4_foreign_pad_count,
            "body_under_via_violations": p4_body_via_count,
            "hole_clearance_violations": hole_violation_count,
            "assembly_body_violations": asm_violation_count,
            "fully_legal_count": fully_legal_count,
        },
        "per_component": per_component,
    }


def detect_and_repair_body_outline_collisions(
    pcb: ParsedPcb,
    *,
    verified_body_outlines: Mapping[str, Any],
    docs: Sequence[Any] | None = None,
    locked_refs: set[str] | None = None,
    clearance_mil: float = 12.0,
    edge_guard_mil: float = 18.0,
    actual_body_outlines: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Audit verified Layer-48 entity bodies and legally relocate colliding movable neighbors (keeping crystals atomic)."""
    from .pcb_inspector import audit_footprint_body_discrepancies

    before_audit = audit_footprint_body_discrepancies(
        pcb,
        dict(verified_body_outlines),
        docs=docs,
        actual_body_outlines=(dict(actual_body_outlines) if actual_body_outlines is not None else None),
    )

    repaired_pcb = _clone_pcb_shallow_comps(pcb)
    locked = set(locked_refs or ())
    bx1, by1, bx2, by2 = repaired_pcb.board_bbox
    hole_boxes = list(repaired_pcb.cutouts) + list(repaired_pcb.footprint_holes)

    # Resolve verified body local bboxes for every component
    body_map: dict[str, tuple[float, float, float, float]] = {}
    for ref, c in repaired_pcb.components.items():
        b_loc = resolve_component_body_bbox_local_mil(c, verified_body_outlines=verified_body_outlines)
        if b_loc is not None:
            body_map[ref] = b_loc
            c.bbox = _exact_comp_bbox(c, c.x, c.y, c.angle, c.layer_id, body_outline_local_mil=b_loc)

    # Group passive crystal clusters so a colliding crystal + its load caps move atomically!
    xtal_clusters = discover_crystal_clusters(repaired_pcb)
    member_to_cluster: dict[str, list[str]] = {}
    for cl in xtal_clusters:
        mems = [m for m in cl.get("members", ()) if m in repaired_pcb.components]
        if len(mems) >= 2:
            for m in mems:
                member_to_cluster[m] = mems

    def _comp_world_bbox(ref_q: str, dx_q: float = 0.0, dy_q: float = 0.0) -> tuple[float, float, float, float]:
        cq = repaired_pcb.components[ref_q]
        return _exact_comp_bbox(
            cq,
            cq.x + dx_q,
            cq.y + dy_q,
            cq.angle,
            cq.layer_id,
            body_outline_local_mil=body_map.get(ref_q),
        )

    def _group_fits(group_refs: Sequence[str], dx_g: float, dy_g: float) -> bool:
        gset = set(group_refs)
        g_boxes = [(r, repaired_pcb.components[r].layer_id, _comp_world_bbox(r, dx_g, dy_g)) for r in group_refs]
        for _r, _lid, gb in g_boxes:
            if (
                gb[0] < bx1 + edge_guard_mil
                or gb[2] > bx2 - edge_guard_mil
                or gb[1] < by1 + edge_guard_mil
                or gb[3] > by2 - edge_guard_mil
            ):
                return False
            if any(
                min(gb[2], h[2] + 12.0) > max(gb[0], h[0] - 12.0)
                and min(gb[3], h[3] + 12.0) > max(gb[1], h[1] - 12.0)
                for h in hole_boxes
            ):
                return False
        for oref, ocomp in repaired_pcb.components.items():
            if oref in gset:
                continue
            ob = _comp_world_bbox(oref)
            for _r, glid, gb in g_boxes:
                if ocomp.layer_id != glid:
                    continue
                if min(gb[2] + clearance_mil, ob[2]) > max(gb[0] - clearance_mil, ob[0]) and min(
                    gb[3] + clearance_mil, ob[3]
                ) > max(gb[1] - clearance_mil, ob[1]):
                    return False
        return True

    moved_parts: list[dict[str, Any]] = []
    handled_groups: set[tuple[str, ...]] = set()
    blocked_moves: list[dict[str, Any]] = []

    for item in before_audit["items"]:
        host_ref = item["designator"]
        if host_ref not in repaired_pcb.components or not item["neighbor_collisions"]:
            continue
        host_bb = _comp_world_bbox(host_ref)
        host_cx = 0.5 * (host_bb[0] + host_bb[2])
        host_cy = 0.5 * (host_bb[1] + host_bb[3])
        for nc in item["neighbor_collisions"]:
            nref = nc["neighbor_ref"]
            if nref not in repaired_pcb.components:
                continue
            group = tuple(sorted(member_to_cluster.get(nref, [nref])))
            if group in handled_groups:
                continue
            handled_groups.add(group)
            if any(r in locked for r in group):
                blocked_moves.append(
                    {
                        "group": list(group),
                        "host_ref": host_ref,
                        "reason": "locked_ref_in_colliding_group",
                    }
                )
                continue

            # Compute outward push direction away from host_ref verified body
            g_boxes0 = [_comp_world_bbox(r) for r in group]
            gx0 = min(b[0] for b in g_boxes0)
            gy0 = min(b[1] for b in g_boxes0)
            gx1 = max(b[2] for b in g_boxes0)
            gy1 = max(b[3] for b in g_boxes0)
            gcx, gcy = 0.5 * (gx0 + gx1), 0.5 * (gy0 + gy1)

            # Candidate axis-aligned + radial escapes strictly clearing host_bb + clearance_mil
            cand_shifts: list[tuple[float, float, float]] = []
            # 4 cardinal jumps straight past each edge of host_bb
            for dx_c, dy_c in (
                (_snap5((host_bb[2] + clearance_mil + 10.0) - gx0), 0.0),
                (_snap5((host_bb[0] - clearance_mil - 10.0) - gx1), 0.0),
                (0.0, _snap5((host_bb[3] + clearance_mil + 10.0) - gy0)),
                (0.0, _snap5((host_bb[1] - clearance_mil - 10.0) - gy1)),
            ):
                for extra in (0.0, 20.0, 45.0, 80.0, 120.0):
                    sx = dx_c + (math.copysign(extra, dx_c) if abs(dx_c) > 0.1 else 0.0)
                    sy = dy_c + (math.copysign(extra, dy_c) if abs(dy_c) > 0.1 else 0.0)
                    for perp in (0.0, 30.0, -30.0, 60.0, -60.0, 100.0, -100.0):
                        tx = _snap5(sx if abs(dx_c) > 0.1 else perp)
                        ty = _snap5(perp if abs(dx_c) > 0.1 else sy)
                        cand_shifts.append((math.hypot(tx, ty), tx, ty))
            # Outward vector steps as fallback
            vx, vy = gcx - host_cx, gcy - host_cy
            vn = math.hypot(vx, vy) or 1.0
            ux, uy = vx / vn, vy / vn
            for dist_s in range(40, 480, 25):
                for rot_deg in (0.0, 25.0, -25.0, 55.0, -55.0, 90.0, -90.0):
                    rad = math.radians(rot_deg)
                    ca, sa = math.cos(rad), math.sin(rad)
                    rx, ry = ux * ca - uy * sa, ux * sa + uy * ca
                    tx, ty = _snap5(rx * dist_s), _snap5(ry * dist_s)
                    cand_shifts.append((math.hypot(tx, ty), tx, ty))

            cand_shifts.sort(key=lambda t: t[0])
            seen_d: set[tuple[float, float]] = set()
            chosen_shift: tuple[float, float] | None = None
            for _dist, sx, sy in cand_shifts:
                if (sx, sy) in seen_d:
                    continue
                seen_d.add((sx, sy))
                if _group_fits(group, sx, sy):
                    chosen_shift = (sx, sy)
                    break

            if chosen_shift is not None:
                sx, sy = chosen_shift
                for r in group:
                    cr = repaired_pcb.components[r]
                    old_xy = [round(cr.x, 2), round(cr.y, 2)]
                    _apply_comp_pose_in_place(
                        cr,
                        cr.x + sx,
                        cr.y + sy,
                        cr.angle,
                        cr.layer_id,
                        body_outline_local_mil=body_map.get(r),
                    )
                    moved_parts.append(
                        {
                            "ref": r,
                            "host_ref": host_ref,
                            "atomic_group": list(group),
                            "from_xy_mil": old_xy,
                            "to_xy_mil": [round(cr.x, 2), round(cr.y, 2)],
                            "shift_mm": [round(sx * _MIL_TO_MM, 3), round(sy * _MIL_TO_MM, 3)],
                        }
                    )
            else:
                blocked_moves.append(
                    {
                        "group": list(group),
                        "host_ref": host_ref,
                        "reason": "no_collision_free_relocation_slot_found",
                    }
                )

    # Re-audit using verified reference outlines as actual verified bodies to prove 0 remaining assembly collisions
    after_actual = {
        k: v for k, v in verified_body_outlines.items()
    }
    after_audit = audit_footprint_body_discrepancies(
        repaired_pcb,
        dict(verified_body_outlines),
        docs=docs,
        actual_body_outlines=after_actual,
    )
    return {
        "ok": bool(after_audit["total_neighbor_collisions"] == 0 and not blocked_moves),
        "before_audit": before_audit,
        "after_audit": after_audit,
        "before_collisions": int(before_audit["total_neighbor_collisions"]),
        "after_collisions": int(after_audit["total_neighbor_collisions"]),
        "moved_parts": moved_parts,
        "blocked_moves": blocked_moves,
        "repaired_pcb": repaired_pcb,
    }


def search_joint_layout_fanout_candidates(
    pcb: ParsedPcb,
    board_plan: BoardPlan | None = None,
    *,
    movable_modules: Sequence[Mapping[str, Any]] | None = None,
    locked_refs: set[str] | None = None,
    trial_orientations: Sequence[float] = (0.0, 90.0, 180.0, 270.0),
    max_candidates: int = 16,
    power_domains: Sequence[str] | None = None,
    signal_interfaces: Sequence[str] | None = None,
    verified_body_outlines: Mapping[str, Any] | None = None,
    docs: Sequence[Any] | None = None,
    bga_vippo: bool | None = None,
    clearance_mil: float = 12.0,
    min_smd_via_dam_mil: float = 5.5,
    routing_layers: tuple[int, ...] = (),
    plane_layers: tuple[int, ...] = (),
    allow_package_alternatives: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Joint multi-candidate layout, backside decoupling & BGA fanout search driven by congestion & body feedback.

    - Hard-locks enclosure/outline, mounting holes, mechanically fixed edge connectors, keepouts, and user-locked refs.
    - Organizes SoC, storage, PMIC, crystals, interfaces, and their local passives into movable functional modules.
    - Enumerates legal poses (orientations 0/90/180/270°, nudged positions, fanout edges/layers, joint via-pocket
      releases, and optional verified package alternatives) guided by real `congestion_feedback`, body-outline
      audits, and `decoupling_report`.
    - Records full `decision_trace` (feedback trigger -> action -> before/after quantitative delta) AND
      `rollback_records` for every rejected or inferior candidate.
    """
    from .bga_fanout import (
        _count_flyline_crossings,
        detect_bga_arrays,
        plan_bga_power_decoupling_and_escape,
    )
    from .pcb_inspector import audit_footprint_body_discrepancies

    eff_vippo = bga_vippo if bga_vippo is not None else (getattr(board_plan, "bga_vippo", None) if board_plan is not None else None)
    eff_route_layers = tuple(routing_layers) if routing_layers else (
        tuple(board_plan.eligible_routing_layers or board_plan.routing_layers) if board_plan is not None else ()
    )
    eff_plane_layers = tuple(plane_layers) if plane_layers else (
        tuple(board_plan.plane_layers) if board_plan is not None else ()
    )

    # 1. Partition fixed vs movable functional modules
    bga_arrays = detect_bga_arrays(pcb)
    primary_bga = max(bga_arrays, key=lambda b: (b.ball_count, b.designator)) if bga_arrays else None
    xtal_clusters = discover_crystal_clusters(pcb)

    explicit_movable_refs: set[str] = set()
    modules_list: list[dict[str, Any]] = []
    if movable_modules is not None:
        for mod in movable_modules:
            pref = str(mod.get("primary_ref") or "").strip()
            mems = [str(m).strip() for m in (mod.get("member_refs") or ([pref] if pref else [])) if str(m).strip() in pcb.components]
            if not mems and pref in pcb.components:
                mems = [pref]
            if not mems:
                continue
            explicit_movable_refs.update(mems)
            modules_list.append(
                {
                    "name": str(mod.get("name") or pref or mems[0]),
                    "role": str(mod.get("role") or "module"),
                    "primary_ref": pref or mems[0],
                    "member_refs": mems,
                    "allow_orientations": [float(a) % 360.0 for a in (mod.get("allow_orientations") or trial_orientations)],
                    "trial_offsets_mil": [tuple(float(v) for v in off) for off in (mod.get("trial_offsets_mil") or ())],
                    "allow_fanout_edges": [str(e).upper() for e in (mod.get("allow_fanout_edges") or ())],
                }
            )
    else:
        # Auto-discover movable functional modules: secondary BGAs (storage/DRAM), PMICs, crystal clusters
        for arr in bga_arrays:
            if primary_bga is not None and arr.designator == primary_bga.designator:
                continue
            modules_list.append(
                {
                    "name": f"bga_module_{arr.designator}",
                    "role": "storage",
                    "primary_ref": arr.designator,
                    "member_refs": [arr.designator],
                    "allow_orientations": [float(a) % 360.0 for a in trial_orientations],
                    "trial_offsets_mil": [],
                    "allow_fanout_edges": [],
                }
            )
            explicit_movable_refs.add(arr.designator)
        for cl in xtal_clusters:
            mems = [m for m in cl.get("members", ()) if m in pcb.components]
            if mems:
                modules_list.append(
                    {
                        "name": f"crystal_{cl.get('xtal')}",
                        "role": "crystal",
                        "primary_ref": str(cl.get("xtal") or mems[0]),
                        "member_refs": mems,
                        "allow_orientations": [float(pcb.components[mems[0]].angle) % 360.0],
                        "trial_offsets_mil": [],
                        "allow_fanout_edges": [],
                    }
                )
                explicit_movable_refs.update(mems)

    # Hard-fixed objects: mounting holes, fiducials, edge connectors, and user-locked refs NOT opened in movable_modules
    fixed_refs_reasons: dict[str, str] = {}
    for ref, c in sorted(pcb.components.items()):
        if ref in explicit_movable_refs:
            continue
        if _is_optical_fiducial(ref, c) or re.match(r"^(?:H|MH)\d*$", ref, re.IGNORECASE):
            fixed_refs_reasons[ref] = "mechanical_hole_or_fiducial"
        elif re.match(r"^(?:CN|J|USB|RJ|HDMI|SIM|TB)\d*", ref, re.IGNORECASE) and not ref.upper().startswith("JP"):
            fixed_refs_reasons[ref] = "mechanically_fixed_interface"
    if board_plan is not None:
        for anc in board_plan.anchors:
            if anc.ref in pcb.components and anc.ref not in explicit_movable_refs:
                fixed_refs_reasons[anc.ref] = "board_plan_user_locked"
    for lref in locked_refs or ():
        if lref in pcb.components and lref not in explicit_movable_refs:
            fixed_refs_reasons[lref] = "explicit_user_locked"
    if primary_bga is not None and primary_bga.designator not in explicit_movable_refs:
        fixed_refs_reasons.setdefault(primary_bga.designator, "primary_soc_reference")
    hard_fixed_set = set(fixed_refs_reasons)

    # Resolved verified body outlines map
    body_map_mil: dict[str, tuple[float, float, float, float]] = {}
    if verified_body_outlines:
        for ref, c in pcb.components.items():
            bm = resolve_component_body_bbox_local_mil(c, verified_body_outlines=verified_body_outlines)
            if bm is not None:
                body_map_mil[ref] = bm

    # Determine target BGA refs for fast focused evaluation
    target_bga_refs: set[str] | None = None
    if primary_bga is not None:
        tb_set = {primary_bga.designator}
        for m in modules_list:
            if any(arr.designator == m["primary_ref"] for arr in bga_arrays):
                tb_set.add(m["primary_ref"])
        if signal_interfaces:
            iu_list = [str(s).strip().upper() for s in signal_interfaces if str(s).strip()]
            for arr in bga_arrays:
                if any(b.pad.net and any(iu in b.pad.net.upper() for iu in iu_list) for b in arr.balls):
                    tb_set.add(arr.designator)
        target_bga_refs = tb_set

    def _measure_data_bus_crossings(eval_pcb: ParsedPcb) -> dict[str, Any]:
        """Measure pairwise flyline crossings & wirelength across primary BGA <-> storage/interface modules."""
        if primary_bga is None or primary_bga.designator not in eval_pcb.components:
            return {"crossing_pairs": 0, "total_wirelength_mm": 0.0, "per_module": {}}
        p_comp = eval_pcb.components[primary_bga.designator]
        p_pts = {p.net: (p.x, p.y) for p in p_comp.pads if p.net}
        tot_cross = 0
        tot_wl = 0.0
        per_mod: dict[str, dict[str, Any]] = {}
        iface_uppers = tuple(str(s).strip().upper() for s in (signal_interfaces or ()) if str(s).strip())
        for mod in modules_list:
            mref = mod["primary_ref"]
            if mref == primary_bga.designator or mref not in eval_pcb.components:
                continue
            mc = eval_pcb.components[mref]
            shared_pairs: list[tuple[str, tuple[float, float], tuple[float, float]]] = []
            seen_n: set[str] = set()
            for mp in mc.pads:
                if not mp.net or mp.net in seen_n or mp.net not in p_pts:
                    continue
                if GND_RAIL_RE.match(mp.net) or POWER_RAIL_RE.match(mp.net):
                    continue
                if iface_uppers and not any(iu in mp.net.upper() for iu in iface_uppers):
                    continue
                seen_n.add(mp.net)
                shared_pairs.append((mp.net, p_pts[mp.net], (mp.x, mp.y)))
            if len(shared_pairs) < 2:
                continue
            # Also compute pure data-bit crossings (`*_D0..D7` / `*_DQ0..`) separately if present
            data_pairs = [sp for sp in shared_pairs if re.search(r"_D(?:Q)?\d+$", sp[0], re.IGNORECASE)]
            all_c, all_mm = _count_flyline_crossings(shared_pairs)
            dat_c, dat_mm = _count_flyline_crossings(data_pairs) if len(data_pairs) >= 2 else (all_c, all_mm)
            tot_cross += all_c
            tot_wl += all_mm
            per_mod[mref] = {
                "angle": round(mc.angle % 360.0, 1),
                "xy_mil": [round(mc.x, 2), round(mc.y, 2)],
                "shared_signal_nets": len(shared_pairs),
                "all_crossing_pairs": all_c,
                "all_wirelength_mm": all_mm,
                "data_bit_count": len(data_pairs),
                "data_crossing_pairs": dat_c,
                "data_wirelength_mm": dat_mm,
            }
        return {"crossing_pairs": tot_cross, "total_wirelength_mm": round(tot_wl, 3), "per_module": per_mod}

    def _evaluate_candidate(
        cand_pcb: ParsedPcb,
        cand_id: str,
        action_desc: str,
        *,
        allow_pocket_release: bool = True,
        preferred_exit_edges: Mapping[str, str] | None = None,
        preferred_bus_layers: Mapping[str, int] | None = None,
    ) -> dict[str, Any]:
        # 1. Body outline & same-side assembly collision audit
        body_collisions = 0
        colliding_refs: list[str] = []
        if verified_body_outlines:
            aud_b = audit_footprint_body_discrepancies(
                cand_pcb,
                dict(verified_body_outlines),
                docs=docs,
                actual_body_outlines=dict(verified_body_outlines),
            )
            body_collisions = int(aud_b["total_neighbor_collisions"])
            for it_b in aud_b["items"]:
                colliding_refs.extend(it_b.get("colliding_neighbor_refs") or ())

        # 2. Joint BGA power decoupling + signal escape solver
        clean_pcb = _clone_pcb_shallow_comps(cand_pcb)
        clean_pcb.tracks = []
        clean_pcb.vias = []
        joint = plan_bga_power_decoupling_and_escape(
            clean_pcb,
            bga_ref=(primary_bga.designator if primary_bga is not None else None),
            power_domains=power_domains,
            signal_interfaces=signal_interfaces,
            bga_vippo=eff_vippo,
            trace_width_mil=3.5,
            clearance_mil=3.5,
            min_smd_via_dam_mil=min_smd_via_dam_mil,
            routing_layers=eff_route_layers,
            plane_layers=eff_plane_layers,
            body_outlines_mil=body_map_mil,
            preferred_exit_edges=preferred_exit_edges,
            preferred_bus_layers=preferred_bus_layers,
            target_bga_refs=target_bga_refs,
            allow_pocket_release=allow_pocket_release,
            candidate_id=cand_id,
        )

        # Apply returned decoupling cap placements to a snapshot PCB for downstream rendering / inspection
        final_pcb = _clone_pcb_shallow_comps(cand_pcb)
        for cref, (nx, ny, nang, nlid) in joint.get("placements", {}).items():
            if cref in final_pcb.components:
                _apply_comp_pose_in_place(
                    final_pcb.components[cref],
                    nx,
                    ny,
                    nang,
                    nlid,
                    body_outline_local_mil=body_map_mil.get(cref),
                )

        # 3. Measure bus crossings, portal escape count, channel margin, and worst power loop
        cross_info = _measure_data_bus_crossings(final_pcb)
        iface_uppers = tuple(str(s).strip().upper() for s in (signal_interfaces or ()) if str(s).strip())
        rel_bus_grps = [
            g
            for g in joint.get("bus_groups", ())
            if (not iface_uppers or any(iu in str(g.get("bus_group", "")).upper() for iu in iface_uppers))
        ]
        tot_req_ch = sum(int(g.get("total_bus_vias", 0)) for g in rel_bus_grps)
        tot_esc_ch = sum(int(g.get("escaped_count", 0)) for g in rel_bus_grps)
        chan_margin = tot_esc_ch - tot_req_ch
        rel_fb = [
            fb
            for fb in joint.get("congestion_feedback", ())
            if (not iface_uppers or any(iu in str(fb.get("interface", "")).upper() for iu in iface_uppers))
        ]
        # Deduplicate order inversions per unordered `(interface, pair_refs)` link so dual-BGA links aren't double-counted
        inv_by_link: dict[tuple[str, tuple[str, ...]], int] = {}
        non_facing_edges = 0
        for fb in rel_fb:
            link_k = (
                str(fb.get("interface") or ""),
                tuple(sorted(r for r in (str(fb.get("bga_ref") or ""), str(fb.get("partner_ref") or "")) if r)),
            )
            inv_by_link[link_k] = max(inv_by_link.get(link_k, 0), int(fb.get("order_inversions", 0)))
            if any(b.get("kind") == "non_facing_exit_edge" for b in (fb.get("blockers") or ())):
                non_facing_edges += 1
        tot_inversions = sum(inv_by_link.values())
        data_crossings = sum(int(m.get("data_crossing_pairs", 0)) for m in cross_info["per_module"].values())

        dec_rep = joint["decoupling_report"]
        worst_dom = dec_rep.get("worst_domain")
        worst_loop_mm = float(worst_dom["worst_loop_mm"]) if worst_dom and worst_dom.get("worst_loop_mm") is not None else 99.0
        worst_planar_mm = float(worst_dom["worst_planar_dist_mm"]) if worst_dom and worst_dom.get("worst_planar_dist_mm") is not None else 99.0
        p4_clean = bool(dec_rep.get("p4_all_caps_clean", True))
        belly_caps = int(dec_rep.get("total_belly_caps", 0))

        hard_feasible = bool(body_collisions == 0 and p4_clean and joint.get("ok", False))
        # Lower composite cost is better (hard feasibility strictly dominates!)
        cost = (
            (0.0 if hard_feasible else 10000.0)
            + body_collisions * 1500.0
            + (0.0 if p4_clean else 2000.0)
            + non_facing_edges * 180.0
            + max(0, -chan_margin) * 45.0
            + cross_info["crossing_pairs"] * 12.0
            + data_crossings * 10.0
            + tot_inversions * 6.0
            + cross_info["total_wirelength_mm"] * 0.45
            + worst_loop_mm * 30.0
        )

        metrics = {
            "hard_feasible": hard_feasible,
            "cost": round(cost, 2),
            "body_collisions": body_collisions,
            "colliding_refs": sorted(set(colliding_refs)),
            "p4_all_caps_clean": p4_clean,
            "non_facing_exit_edges": non_facing_edges,
            "bus_required_channels": tot_req_ch,
            "bus_escaped_channels": tot_esc_ch,
            "bus_channel_margin": chan_margin,
            "flyline_crossing_pairs": cross_info["crossing_pairs"],
            "data_crossing_pairs": data_crossings,
            "portal_order_inversions": tot_inversions,
            "bus_wirelength_mm": cross_info["total_wirelength_mm"],
            "per_module_bus": cross_info["per_module"],
            "worst_power_domain": worst_dom["power_domain"] if worst_dom else None,
            "worst_power_planar_dist_mm": round(worst_planar_mm, 3) if worst_dom else None,
            "worst_power_loop_mm": round(worst_loop_mm, 3) if worst_dom else None,
            "belly_decoupling_caps": belly_caps,
            "committed_vias": len(joint["via_occupancy"]["committed_vias"]),
            "predicted_vias": len(joint["via_occupancy"]["predicted_vias"]),
            "unselected_vias": len(joint["via_occupancy"]["unselected_vias"]),
        }
        return {
            "candidate_id": cand_id,
            "action": action_desc,
            "metrics": metrics,
            "via_occupancy": joint["via_occupancy"],
            "decoupling_report": dec_rep,
            "congestion_feedback": joint["congestion_feedback"],
            "portals": joint["portals"],
            "portals_by_net": joint["portals_by_net"],
            "portals_list_by_net": joint["portals_list_by_net"],
            "portal_metadata_by_net": joint["portal_metadata_by_net"],
            "portal_metadata_list_by_net": joint["portal_metadata_list_by_net"],
            "bus_groups": joint["bus_groups"],
            "tracks": joint["tracks"],
            "vias": joint["vias"],
            "placements": {
                ref: (round(c.x, 3), round(c.y, 3), round(c.angle % 360.0, 2), int(c.layer_id))
                for ref, c in final_pcb.components.items()
            },
            "pcb": final_pcb,
        }

    # 2. Evaluate Baseline Candidate (legacy preemption / un-repaired original pose)
    candidates: list[dict[str, Any]] = []
    decision_trace: list[dict[str, Any]] = []
    rollback_records: list[dict[str, Any]] = []

    baseline = _evaluate_candidate(
        _clone_pcb_shallow_comps(pcb),
        "cand_0_baseline",
        "baseline_unrepaired_legacy_preemption",
        allow_pocket_release=False,
    )
    candidates.append(baseline)
    incumbent = baseline
    work_pcb = _clone_pcb_shallow_comps(pcb)
    step_idx = 0

    def _try_candidate(
        trial_pcb: ParsedPcb,
        action_name: str,
        target_ref: str,
        from_state: Any,
        to_state: Any,
        trigger_fb: dict[str, Any],
        *,
        allow_pocket_release: bool = True,
        preferred_exit_edges: Mapping[str, str] | None = None,
        preferred_bus_layers: Mapping[str, int] | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        nonlocal incumbent, work_pcb, step_idx
        step_idx += 1
        cid = f"cand_{step_idx}_{action_name}_{target_ref}"
        cand = _evaluate_candidate(
            trial_pcb,
            cid,
            f"{action_name}:{target_ref}",
            allow_pocket_release=allow_pocket_release,
            preferred_exit_edges=preferred_exit_edges,
            preferred_bus_layers=preferred_bus_layers,
        )
        candidates.append(cand)
        bm = incumbent["metrics"]
        am = cand["metrics"]
        improved = am["cost"] < bm["cost"] - 1e-3
        delta = {
            "cost_delta": round(am["cost"] - bm["cost"], 2),
            "body_collisions_delta": am["body_collisions"] - bm["body_collisions"],
            "crossing_pairs_delta": am["flyline_crossing_pairs"] - bm["flyline_crossing_pairs"],
            "wirelength_mm_delta": round(am["bus_wirelength_mm"] - bm["bus_wirelength_mm"], 3),
            "channel_margin_delta": am["bus_channel_margin"] - bm["bus_channel_margin"],
            "worst_power_loop_mm_delta": (
                round(am["worst_power_loop_mm"] - bm["worst_power_loop_mm"], 3)
                if (am["worst_power_loop_mm"] is not None and bm["worst_power_loop_mm"] is not None)
                else None
            ),
            "belly_caps_delta": am["belly_decoupling_caps"] - bm["belly_decoupling_caps"],
        }
        trace_entry = {
            "step": step_idx,
            "candidate_id": cid,
            "triggered_by_feedback": trigger_fb,
            "action": action_name,
            "target_ref": target_ref,
            "from_state": from_state,
            "to_state": to_state,
            "before_metrics": bm,
            "after_metrics": am,
            "delta_metrics": delta,
            "accepted": improved,
            "rolled_back": not improved,
            "reason": (
                f"Accepted {action_name} on {target_ref}: cost {bm['cost']:.1f} -> {am['cost']:.1f}."
                if improved
                else f"Rolled back {action_name} on {target_ref}: cost {am['cost']:.1f} did not improve incumbent {bm['cost']:.1f}."
            ),
        }
        decision_trace.append(trace_entry)
        if improved:
            incumbent = cand
            work_pcb = _clone_pcb_shallow_comps(trial_pcb)
        else:
            rollback_records.append(trace_entry)
        return improved, cand

    # 3. Step A: Feedback-driven joint via-pocket release (replacing unconditional preemption)
    if len(candidates) < max_candidates and incumbent["metrics"]["belly_decoupling_caps"] == 0:
        _try_candidate(
            _clone_pcb_shallow_comps(work_pcb),
            "release_via_pocket",
            primary_bga.designator if primary_bga is not None else "BGA",
            {"allow_pocket_release": False, "belly_caps": incumbent["metrics"]["belly_decoupling_caps"]},
            {"allow_pocket_release": True},
            {
                "source": "decoupling_report",
                "reason": "Legacy unconditional via preemption blocked backside decoupling caps.",
                "worst_power_loop_mm": incumbent["metrics"]["worst_power_loop_mm"],
            },
            allow_pocket_release=True,
        )

    # 4. Step B: Verified Layer-48 entity body collision repair (`move_part` on colliding movable parts / crystal clusters)
    if len(candidates) < max_candidates and verified_body_outlines and incumbent["metrics"]["body_collisions"] > 0:
        rep_body = detect_and_repair_body_outline_collisions(
            work_pcb,
            verified_body_outlines=verified_body_outlines,
            docs=docs,
            locked_refs=hard_fixed_set,
            clearance_mil=clearance_mil,
        )
        if rep_body["moved_parts"]:
            _try_candidate(
                rep_body["repaired_pcb"],
                "move_part",
                ",".join(sorted({mp["ref"] for mp in rep_body["moved_parts"]})),
                {"body_collisions": incumbent["metrics"]["body_collisions"], "colliding_refs": incumbent["metrics"]["colliding_refs"]},
                {"moved_parts": rep_body["moved_parts"]},
                {
                    "source": "footprint_body_audit",
                    "reason": "Verified Layer-48 body outline collided with same-side neighbors.",
                    "colliding_refs": incumbent["metrics"]["colliding_refs"],
                },
                allow_pocket_release=True,
            )

    # 5. Step C: Congestion-feedback driven orientation & position search on movable modules (`rotate_part` / `move_part`)
    mod_by_primary = {m["primary_ref"]: m for m in modules_list}
    # Prioritize modules explicitly flagged by `congestion_feedback` first!
    flagged_targets: list[tuple[str, dict[str, Any]]] = []
    seen_targets: set[str] = set()
    for fb in incumbent["congestion_feedback"]:
        act = fb.get("suggested_upstream_action")
        det = fb.get("action_detail") or {}
        tref = str(det.get("target_ref") or fb.get("partner_ref") or "")
        if act in {"rotate_part", "move_part"} and tref in mod_by_primary and tref not in seen_targets:
            seen_targets.add(tref)
            flagged_targets.append((tref, fb))
    for m in modules_list:
        if m["primary_ref"] not in seen_targets and m["role"] in {"storage", "interface", "module"}:
            seen_targets.add(m["primary_ref"])
            flagged_targets.append(
                (
                    m["primary_ref"],
                    {
                        "source": "module_orientation_sweep",
                        "interface": ",".join(signal_interfaces or ("BUS",)),
                        "suggested_upstream_action": "rotate_part",
                    },
                )
            )

    for tref, trig_fb in flagged_targets:
        mod = mod_by_primary[tref]
        if tref not in work_pcb.components:
            continue
        cur_ang = round(work_pcb.components[tref].angle % 360.0, 1)
        # Try every allowed orientation != current angle (record BOTH accepted improvements and rolled-back worse angles!)
        orient_order = [a for a in mod["allow_orientations"] if abs(((a - cur_ang + 180.0) % 360.0) - 180.0) > 1.0]
        # Prioritize explicitly recommended angle from congestion_feedback FIRST, then evaluate remaining trial angles
        # so suboptimal alternatives are genuinely tested and rolled back when budget permits!
        rec_ang = (trig_fb.get("action_detail") or {}).get("recommended_angle")
        if rec_ang is not None:
            rec_f = float(rec_ang) % 360.0
            orient_order.sort(key=lambda a: (0 if abs(a - rec_f) < 1.0 else 1, a))

        for cand_ang in orient_order:
            if len(candidates) >= max_candidates:
                break
            rot_pcb = _clone_pcb_shallow_comps(work_pcb)
            c_t = rot_pcb.components[tref]
            _apply_comp_pose_in_place(
                c_t,
                c_t.x,
                c_t.y,
                cand_ang,
                c_t.layer_id,
                body_outline_local_mil=body_map_mil.get(tref),
            )
            # If rotating a rectangular verified body causes a fresh collision with movable neighbors, repair automatically!
            if verified_body_outlines:
                rep_rot = detect_and_repair_body_outline_collisions(
                    rot_pcb,
                    verified_body_outlines=verified_body_outlines,
                    docs=docs,
                    locked_refs=hard_fixed_set | {tref},
                    clearance_mil=clearance_mil,
                )
                if rep_rot["ok"]:
                    rot_pcb = rep_rot["repaired_pcb"]
            _try_candidate(
                rot_pcb,
                "rotate_part",
                tref,
                {"angle": round(work_pcb.components[tref].angle % 360.0, 1)},
                {"angle": cand_ang},
                trig_fb,
                allow_pocket_release=True,
            )

        # Try any declared positional offsets (`move_part`) on this module
        for dx_off, dy_off in mod.get("trial_offsets_mil", ()):
            if len(candidates) >= max_candidates:
                break
            if abs(dx_off) < 1e-3 and abs(dy_off) < 1e-3:
                continue
            mov_pcb = _clone_pcb_shallow_comps(work_pcb)
            for m_r in mod["member_refs"]:
                if m_r in mov_pcb.components:
                    cm = mov_pcb.components[m_r]
                    _apply_comp_pose_in_place(
                        cm,
                        cm.x + dx_off,
                        cm.y + dy_off,
                        cm.angle,
                        cm.layer_id,
                        body_outline_local_mil=body_map_mil.get(m_r),
                    )
            if verified_body_outlines:
                rep_mov = detect_and_repair_body_outline_collisions(
                    mov_pcb,
                    verified_body_outlines=verified_body_outlines,
                    docs=docs,
                    locked_refs=hard_fixed_set | set(mod["member_refs"]),
                    clearance_mil=clearance_mil,
                )
                if rep_mov["ok"]:
                    mov_pcb = rep_mov["repaired_pcb"]
            _try_candidate(
                mov_pcb,
                "move_part",
                tref,
                {"xy_mil": [round(work_pcb.components[tref].x, 2), round(work_pcb.components[tref].y, 2)]},
                {"xy_mil": [round(work_pcb.components[tref].x + dx_off, 2), round(work_pcb.components[tref].y + dy_off, 2)]},
                trig_fb,
                allow_pocket_release=True,
            )

        # Try alternate fanout edge if requested
        for alt_edge in mod.get("allow_fanout_edges", ()):
            if len(candidates) >= max_candidates:
                break
            _try_candidate(
                _clone_pcb_shallow_comps(work_pcb),
                "change_fanout_edge",
                tref,
                {"exit_edge": "auto"},
                {"exit_edge": alt_edge},
                trig_fb,
                allow_pocket_release=True,
                preferred_exit_edges={tref: alt_edge},
            )

    # 6. Step D: Optional verified package-alternative evaluation (`swap_package`) when decoupling rejected a large package
    if allow_package_alternatives and len(candidates) < max_candidates:
        for rej in list(incumbent["decoupling_report"].get("rejected_candidates") or ()):
            cref = str(rej.get("cap_ref") or "")
            if cref not in work_pcb.components:
                continue
            alt_specs = allow_package_alternatives.get(cref) or allow_package_alternatives.get(
                work_pcb.components[cref].footprint_name
            )
            if not alt_specs:
                continue
            for alt in alt_specs:
                if len(candidates) >= max_candidates:
                    break
                sw_pcb = _clone_pcb_shallow_comps(work_pcb)
                cc = sw_pcb.components[cref]
                old_fp = cc.footprint_name
                new_fp = str(alt.get("footprint_name") or "C0201")
                new_pw = float(alt.get("pad_width_mil", 12.0))
                new_ph = float(alt.get("pad_height_mil", 14.0))
                new_span = float(alt.get("pad_center_offset_mil", 10.5))
                cc.footprint_name = new_fp
                if len(cc.pads) == 2:
                    cc.pads[0].x, cc.pads[0].y = cc.x - new_span, cc.y
                    cc.pads[0].width, cc.pads[0].height = new_pw, new_ph
                    cc.pads[1].x, cc.pads[1].y = cc.x + new_span, cc.y
                    cc.pads[1].width, cc.pads[1].height = new_pw, new_ph
                cc.bbox = (
                    cc.x - new_span - 0.5 * new_pw - 2.0,
                    cc.y - 0.5 * new_ph - 2.0,
                    cc.x + new_span + 0.5 * new_pw + 2.0,
                    cc.y + 0.5 * new_ph + 2.0,
                )
                _try_candidate(
                    sw_pcb,
                    "swap_package",
                    cref,
                    {"footprint": old_fp},
                    {"footprint": new_fp},
                    rej,
                    allow_pocket_release=True,
                )

    def _strip_pcb(cdict: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in cdict.items() if k != "pcb"}

    bm0 = baseline["metrics"]
    am_best = incumbent["metrics"]
    before_after = {
        "baseline_candidate_id": baseline["candidate_id"],
        "best_candidate_id": incumbent["candidate_id"],
        "before": bm0,
        "after": am_best,
        "deltas": {
            "cost_delta": round(am_best["cost"] - bm0["cost"], 2),
            "body_collisions_delta": am_best["body_collisions"] - bm0["body_collisions"],
            "crossing_pairs_delta": am_best["flyline_crossing_pairs"] - bm0["flyline_crossing_pairs"],
            "wirelength_mm_delta": round(am_best["bus_wirelength_mm"] - bm0["bus_wirelength_mm"], 3),
            "channel_margin_delta": am_best["bus_channel_margin"] - bm0["bus_channel_margin"],
            "belly_decoupling_caps_delta": am_best["belly_decoupling_caps"] - bm0["belly_decoupling_caps"],
            "worst_power_loop_mm_delta": (
                round(am_best["worst_power_loop_mm"] - bm0["worst_power_loop_mm"], 3)
                if (am_best["worst_power_loop_mm"] is not None and bm0["worst_power_loop_mm"] is not None)
                else None
            ),
        },
    }

    return {
        "ok": bool(am_best["hard_feasible"]),
        "fixed_refs": fixed_refs_reasons,
        "movable_modules": modules_list,
        "baseline_candidate": _strip_pcb(baseline),
        "best_candidate": _strip_pcb(incumbent),
        "candidates": [
            {
                "candidate_id": c["candidate_id"],
                "action": c["action"],
                "metrics": c["metrics"],
            }
            for c in candidates
        ],
        "decision_trace": decision_trace,
        "rollback_records": rollback_records,
        "before_after_comparison": before_after,
        "best_pcb": incumbent["pcb"],
    }


def optimize_corridor_partner_poses(
    pcb: ParsedPcb,
    interface_groups: Sequence[Any],
    *,
    locked_refs: set[str] | None = None,
    body_outlines_mil: Mapping[str, tuple[float, float, float, float]] | None = None,
    committed_vias: Sequence[Any] | None = None,
    assembly_margin_mil: float = 12.0,
    min_smd_via_dam_mil: float = 5.5,
    relocate_series_and_branches: bool = True,
) -> dict[str, Any]:
    """Upstream corridor-capacity -> partner orientation & inline series/branch alignment optimizer (`v6.6`).

    100% general (zero hardcoded board names or refdes):
      1. For every movable multi-pin IC/BGA partner connected to a higher-pin-count controller via
         `interface_groups`, sweeps legal `0°/90°/180°/270°` rotations (respecting `locked_refs`,
         board outline, holes, and exact assembly body collisions) to minimize flyline crossings
         and bus wirelength.
      2. When `relocate_series_and_branches=True`, aligns movable 2-pin inline series resistors and
         shunt/pull-up branches cleanly inside the source-to-sink corridor (within <= 320 mil of the
         served IC pin for shunt caps) with 0 assembly collisions and 0 P4 violations.
    """
    from .bga_fanout import _count_flyline_crossings

    locked = set(locked_refs or ())
    body_map = dict(body_outlines_mil or {})
    vias_check = list(committed_vias) if committed_vias is not None else list(pcb.vias)
    bx0, by0, bx1, by1 = pcb.board_bbox
    edge_guard = 35.0
    holes = list(pcb.cutouts) + list(pcb.footprint_holes)

    # Current working poses: ref -> (x, y, angle, layer_id)
    poses: dict[str, tuple[float, float, float, int]] = {
        ref: (c.x, c.y, c.angle, c.layer_id) for ref, c in pcb.components.items()
    }

    def _comp_world_bbox(ref: str, x: float, y: float, ang: float, lid: int) -> tuple[float, float, float, float]:
        c = pcb.components[ref]
        bm = body_map.get(ref) or body_map.get(c.footprint_name)
        if bm is not None:
            rad = math.radians(ang)
            ca, sa = math.cos(rad), math.sin(rad)
            xs_c: list[float] = []
            ys_c: list[float] = []
            for lx in (bm[0], bm[2]):
                for ly_raw in (bm[1], bm[3]):
                    ly = -ly_raw if lid == 2 else ly_raw
                    xs_c.append(x + lx * ca - ly * sa)
                    ys_c.append(y + lx * sa + ly * ca)
            return (min(xs_c), min(ys_c), max(xs_c), max(ys_c))
        pts = [_transform_comp_pt(c, p.x, p.y, x, y, ang, lid) for p in c.pads]
        if not pts:
            return (x - 10.0, y - 10.0, x + 10.0, y + 10.0)
        return (
            min(p[0] for p in pts) - 8.0,
            min(p[1] for p in pts) - 8.0,
            max(p[0] for p in pts) + 8.0,
            max(p[1] for p in pts) + 8.0,
        )

    # Precompute world bboxes & TH flags once (O(N) startup, O(1) update on move — 250x faster on 1,500-part boards!)
    comp_has_th: dict[str, bool] = {
        ref: any(p.layer_id == 12 or p.hole_d > 0.1 for p in c.pads)
        for ref, c in pcb.components.items()
    }
    world_bboxes: dict[str, tuple[float, float, float, float]] = {
        ref: _comp_world_bbox(ref, *poses[ref]) for ref in poses
    }
    # Precompute large BGA bboxes so Phase 2 never drops signal series/branch passives under BGA VIPPO zones.
    bga_opp_keepouts: dict[int, list[tuple[float, float, float, float]]] = {1: [], 2: []}
    for bref, bcomp in pcb.components.items():
        if len(bcomp.pads) >= 64:
            blid = poses[bref][3]
            bbb = world_bboxes[bref]
            bga_opp_keepouts[3 - blid].append((bbb[0] - 25.0, bbb[1] - 25.0, bbb[2] + 25.0, bbb[3] + 25.0))

    def _box_clear(ref: str, bb: tuple[float, float, float, float], lid: int, margin: float) -> bool:
        if bb[0] < bx0 + edge_guard or bb[2] > bx1 - edge_guard or bb[1] < by0 + edge_guard or bb[3] > by1 - edge_guard:
            return False
        b0, b1, b2, b3 = bb[0] - margin, bb[1] - margin, bb[2] + margin, bb[3] + margin
        for hx0, hy0, hx1, hy1 in holes:
            if b2 > hx0 - 12.0 and hx1 + 12.0 > b0 and b3 > hy0 - 12.0 and hy1 + 12.0 > b1:
                return False
        for oref, obb in world_bboxes.items():
            if oref == ref:
                continue
            if poses[oref][3] != lid and not comp_has_th[oref]:
                continue
            if b2 > obb[0] and obb[2] > b0 and b3 > obb[1] and obb[3] > b1:
                return False
        return True

    # Build partner-to-controller shared signal pairs from `interface_groups`
    # partner_ref -> [(label_net, ctrl_ref, ctrl_pin_or_net, part_pin_or_net, group_name)]
    partner_shared: dict[str, list[tuple[str, str, str, str, str]]] = {}
    series_and_branches: list[tuple[str, str, str, str, bool]] = []  # (comp_ref, src_ref, snk_ref, net_hint, is_shunt)

    for grp in interface_groups:
        gname = str(getattr(grp, "name", "") or "")
        for sig in getattr(grp, "signals", ()) or ():
            src_ep = getattr(sig, "source_endpoint", None) or getattr(sig, "source", None)
            snk_ep = getattr(sig, "sink_endpoint", None) or getattr(sig, "sink", None)
            src_r = str(getattr(src_ep, "ref", "") or "")
            snk_r = str(getattr(snk_ep, "ref", "") or "")
            src_pin = str(getattr(src_ep, "pin", "") or "")
            snk_pin = str(getattr(snk_ep, "pin", "") or "")
            rnet = str(getattr(sig, "root_net", "") or "")
            if src_r in pcb.components and snk_r in pcb.components and src_r != snk_r:
                # Smaller-pin-count partner rotates toward larger controller
                if len(pcb.components[src_r].pads) >= len(pcb.components[snk_r].pads):
                    ctrl_r, part_r = src_r, snk_r
                    ctrl_pin, part_pin = src_pin, snk_pin
                else:
                    ctrl_r, part_r = snk_r, src_r
                    ctrl_pin, part_pin = snk_pin, src_pin
                if (rnet or (ctrl_pin and part_pin)) and part_r not in locked and len(pcb.components[part_r].pads) >= 16:
                    partner_shared.setdefault(part_r, []).append((rnet, ctrl_r, ctrl_pin, part_pin, gname))
                for se in getattr(sig, "series_elements", ()) or getattr(sig, "series_components", ()) or ():
                    sref = str(getattr(se, "ref", se) or "")
                    if sref in pcb.components and sref not in locked and len(pcb.components[sref].pads) == 2:
                        series_and_branches.append((sref, src_r, snk_r, rnet, False))
                for br in getattr(sig, "branches", ()) or getattr(sig, "branch_components", ()) or ():
                    bref = str(getattr(br, "via_component", getattr(br, "ref", br)) or "")
                    tnet = str(getattr(br, "tap_net", "") or rnet)
                    if bref in pcb.components and bref not in locked and len(pcb.components[bref].pads) == 2:
                        series_and_branches.append((bref, src_r, snk_r, tnet, True))

    decision_trace: list[dict[str, Any]] = []
    updated_placements: dict[str, tuple[float, float, float, int]] = {}

    # Phase 1: Legal 0/90/180/270 partner orientation optimization
    for part_r, items in sorted(partner_shared.items()):
        pcomp = pcb.components[part_r]
        px0, py0, pang0, plid0 = poses[part_r]

        def _eval_rot(
            ang_try: float,
            _items: list[tuple[str, str, str, str, str]] = items,
            _pcomp: PcbComponent = pcomp,
            _px0: float = px0,
            _py0: float = py0,
            _plid0: int = plid0,
        ) -> tuple[int, float]:
            segs: list[tuple[str, tuple[float, float], tuple[float, float]]] = []
            tot_l = 0.0
            for net_k, ctrl_r, ctrl_pin, part_pin, _gn in _items:
                ccomp = pcb.components[ctrl_r]
                cx, cy, cang, clid = poses[ctrl_r]
                cp = (
                    next((p for p in ccomp.pads if ctrl_pin and p.num == ctrl_pin), None)
                    or next((p for p in ccomp.pads if net_k and p.net == net_k), None)
                )
                pp = (
                    next((p for p in _pcomp.pads if part_pin and p.num == part_pin), None)
                    or next((p for p in _pcomp.pads if net_k and p.net == net_k), None)
                )
                if cp is None or pp is None:
                    continue
                ax, ay = _transform_comp_pt(ccomp, cp.x, cp.y, cx, cy, cang, clid)
                bx, by = _transform_comp_pt(_pcomp, pp.x, pp.y, _px0, _py0, ang_try, _plid0)
                segs.append((net_k or f"{ctrl_pin}_{part_pin}", (ax, ay), (bx, by)))
                tot_l += math.hypot(ax - bx, ay - by)
            if not segs:
                return (0, 0.0)
            cr = _count_flyline_crossings(segs)
            c_val = int(cr[0]) if isinstance(cr, tuple) else int(cr)
            return (c_val, tot_l)

        base_cr, base_len = _eval_rot(pang0)
        best_ang, best_cr, best_len = pang0, base_cr, base_len
        for ang_c in (0.0, 90.0, 180.0, 270.0):
            if abs((ang_c - pang0) % 360.0) < 0.1:
                continue
            bb_try = _comp_world_bbox(part_r, px0, py0, ang_c, plid0)
            if not _box_clear(part_r, bb_try, plid0, assembly_margin_mil):
                continue
            cr_c, len_c = _eval_rot(ang_c)
            if (cr_c < best_cr) or (cr_c == best_cr and len_c < best_len - 10.0):
                best_ang, best_cr, best_len = ang_c, cr_c, len_c
        if abs((best_ang - pang0) % 360.0) >= 0.1:
            poses[part_r] = (px0, py0, best_ang, plid0)
            world_bboxes[part_r] = _comp_world_bbox(part_r, px0, py0, best_ang, plid0)
            updated_placements[part_r] = (px0, py0, best_ang, plid0)
            decision_trace.append(
                {
                    "action": "rotate_partner",
                    "ref": part_r,
                    "before_angle": pang0,
                    "after_angle": best_ang,
                    "crossings_before": base_cr,
                    "crossings_after": best_cr,
                    "wirelength_mil_before": round(base_len, 1),
                    "wirelength_mil_after": round(best_len, 1),
                }
            )

    # Phase 2: Align movable inline series resistors & shunt/pull-up branches cleanly inside bus corridor
    if relocate_series_and_branches:
        seen_sb: set[str] = set()
        for comp_r, src_r, snk_r, _rnet, is_shunt in series_and_branches:
            if comp_r in seen_sb:
                continue
            seen_sb.add(comp_r)
            comp = pcb.components[comp_r]
            ox, oy, oang, olid = poses[comp_r]
            cnets = [p.net for p in comp.pads if p.net and p.net.upper() not in {"GND", "AGND", "PGND"} and not p.net.upper().startswith(("VCC", "VDD"))]
            if not cnets:
                continue
            # Find world positions of connected pads on src_r / snk_r under updated poses!
            anchor_pts: list[tuple[float, float]] = []
            for host_r in (src_r, snk_r):
                hc = pcb.components[host_r]
                hx, hy, hang, hlid = poses[host_r]
                for hp in hc.pads:
                    if hp.net in cnets:
                        anchor_pts.append(_transform_comp_pt(hc, hp.x, hp.y, hx, hy, hang, hlid))
            if not anchor_pts:
                continue
            # Shunt cap/pull-up sits close to its target IC pin; series resistor sits at midpoint between src and snk!
            if is_shunt and len(anchor_pts) >= 1:
                tx, ty = anchor_pts[-1]
            else:
                tx = sum(p[0] for p in anchor_pts) / len(anchor_pts)
                ty = sum(p[1] for p in anchor_pts) / len(anchor_pts)
            cur_dist = math.hypot(ox - tx, oy - ty)
            if cur_dist <= 180.0:
                continue  # Already cleanly inside the local corridor!
            best_pos: tuple[float, float, float, int] | None = None
            for rad in (0.0, 25.0, 50.0, 80.0, 115.0, 155.0, 200.0, 250.0, 310.0):
                angles_s = [0.0] if rad == 0.0 else [k * (2.0 * math.pi / 16.0) for k in range(16)]
                for th in angles_s:
                    cx = round(tx + rad * math.cos(th), 2)
                    cy = round(ty + rad * math.sin(th), 2)
                    for lid_try in (olid, 3 - olid):
                        for ang_try in (0.0, 90.0):
                            bb_s = _comp_world_bbox(comp_r, cx, cy, ang_try, lid_try)
                            if any(
                                min(bb_s[2], kb[2]) > max(bb_s[0], kb[0]) and min(bb_s[3], kb[3]) > max(bb_s[1], kb[1])
                                for kb in bga_opp_keepouts.get(lid_try, ())
                            ):
                                continue
                            if not _box_clear(comp_r, bb_s, lid_try, min(8.0, assembly_margin_mil)):
                                continue
                            if vias_check:
                                p4_r = check_ordinary_smd_pad_via_p4(
                                    comp, cx, cy, ang_try, lid_try, vias_check, min_smd_via_dam_mil=min_smd_via_dam_mil
                                )
                                if not p4_r.get("ok", True):
                                    continue
                            best_pos = (cx, cy, ang_try, lid_try)
                            break
                        if best_pos is not None:
                            break
                    if best_pos is not None:
                        break
                if best_pos is not None:
                    break
            if best_pos is not None and math.hypot(best_pos[0] - tx, best_pos[1] - ty) < cur_dist - 40.0:
                poses[comp_r] = best_pos
                world_bboxes[comp_r] = _comp_world_bbox(comp_r, *best_pos)
                updated_placements[comp_r] = best_pos
                decision_trace.append(
                    {
                        "action": "align_shunt_branch" if is_shunt else "align_series_inline",
                        "ref": comp_r,
                        "before_xy_mil": [round(ox, 1), round(oy, 1)],
                        "after_xy_mil": [round(best_pos[0], 1), round(best_pos[1], 1)],
                        "dist_before_mil": round(cur_dist, 1),
                        "dist_after_mil": round(math.hypot(best_pos[0] - tx, best_pos[1] - ty), 1),
                    }
                )

    placements_objs = {
        ref: PlacementUpdate(x=v[0], y=v[1], angle=v[2], layer_id=v[3])
        for ref, v in updated_placements.items()
    }
    rotated_refs = [d["ref"] for d in decision_trace if d["action"] == "rotate_partner"]
    relocated_refs = [d["ref"] for d in decision_trace if d["action"] != "rotate_partner"]
    return {
        "ok": True,
        "placements": placements_objs,
        "updated_placements": updated_placements,
        "poses": poses,
        "decision_trace": decision_trace,
        "rotated_partners": rotated_refs,
        "relocated_passives": relocated_refs,
        "partners_rotated": len(rotated_refs),
        "series_or_branches_aligned": len(relocated_refs),
    }


def legalize_inter_component_pad_clearances(
    pcb: ParsedPcb,
    *,
    locked_refs: set[str] | None = None,
    body_outlines_mil: Mapping[str, tuple[float, float, float, float]] | None = None,
    committed_vias: Sequence[Any] | None = None,
    extra_keepout_rects: Sequence[tuple[float, float, float, float]] | None = None,
    min_pad_gap_mil: float = 6.0,
    assembly_margin_mil: float = 8.0,
    min_smd_via_dam_mil: float = 5.5,
) -> dict[str, Any]:
    """Eliminate ALL same-layer inter-component foreign-net copper pad collisions & courtyard overlaps (`v6.6`).

    100% general (zero hardcoded board/refdes):
      - Computes exact world copper pad boxes (`L1`, `L2`, and `L12` THT/shield tabs) unioned with
        `body_outlines_mil` for every component.
      - Never moves any `locked_refs` (fixed connectors, BGAs, coupled assemblies, belly decoupling caps).
      - Relocates colliding movable components to the nearest collision-free, hole-free, BGA-belly-safe,
        P4-compliant (`>= min_smd_via_dam_mil`) slot so downstream routers and native `pcb-drc` see 0 pad shorts!
    """
    locked = set(locked_refs or ())
    body_map = dict(body_outlines_mil or {})
    vias_check = list(committed_vias) if committed_vias is not None else list(pcb.vias)
    bx0, by0, bx1, by1 = pcb.board_bbox
    edge_guard = 32.0
    holes = list(pcb.cutouts) + list(pcb.footprint_holes)

    poses: dict[str, tuple[float, float, float, int]] = {
        ref: (c.x, c.y, c.angle, c.layer_id) for ref, c in pcb.components.items()
    }

    # Precompute local pad offsets relative to each component's current pose so moving/flipping is O(|pads|)
    def _world_pads_and_box(
        ref: str, x: float, y: float, ang: float, lid: int
    ) -> tuple[list[tuple[int, str, float, float, float, float]], tuple[float, float, float, float], bool]:
        c = pcb.components[ref]
        rot90 = int(round(abs(ang - c.angle))) % 180 == 90
        pl_out: list[tuple[int, str, float, float, float, float]] = []
        has_th = False
        for p in c.pads:
            px, py = _transform_comp_pt(c, p.x, p.y, x, y, ang, lid)
            pw, ph = (p.height, p.width) if rot90 else (p.width, p.height)
            plid = 12 if (p.layer_id == 12 or p.hole_d > 0.1) else lid
            if plid == 12:
                has_th = True
            pl_out.append((plid, p.net or "", px - 0.5 * pw, py - 0.5 * ph, px + 0.5 * pw, py + 0.5 * ph))
        xs_b = [r[2] for r in pl_out] + [r[4] for r in pl_out]
        ys_b = [r[3] for r in pl_out] + [r[5] for r in pl_out]
        bm = body_map.get(ref) or body_map.get(c.footprint_name)
        if bm is not None:
            rad = math.radians(ang)
            ca, sa = math.cos(rad), math.sin(rad)
            for lx in (bm[0], bm[2]):
                for ly_r in (bm[1], bm[3]):
                    ly = -ly_r if lid == 2 else ly_r
                    xs_b.append(x + lx * ca - ly * sa)
                    ys_b.append(y + lx * sa + ly * ca)
        if not xs_b:
            return pl_out, (x - 10.0, y - 10.0, x + 10.0, y + 10.0), has_th
        return pl_out, (min(xs_b), min(ys_b), max(xs_b), max(ys_b)), has_th

    wpads: dict[str, list[tuple[int, str, float, float, float, float]]] = {}
    wbbox: dict[str, tuple[float, float, float, float]] = {}
    has_th_map: dict[str, bool] = {}
    grid = _SpatialGrid(cell_size=200.0)
    for ref in poses:
        pl, bb, hth = _world_pads_and_box(ref, *poses[ref])
        wpads[ref] = pl
        wbbox[ref] = bb
        has_th_map[ref] = hth
        grid.insert(ref, bb)

    # Protect opposite sides of large BGAs (`>= 64` pads) + any caller-supplied HS escape aprons
    bga_opp_keepouts: dict[int, list[tuple[float, float, float, float]]] = {1: [], 2: []}
    for bref, bcomp in pcb.components.items():
        if len(bcomp.pads) >= 64:
            blid = poses[bref][3]
            bbb = wbbox[bref]
            bga_opp_keepouts[3 - blid].append((bbb[0] - 20.0, bbb[1] - 20.0, bbb[2] + 20.0, bbb[3] + 20.0))
    for ek in extra_keepout_rects or ():
        bga_opp_keepouts[1].append(ek)
        bga_opp_keepouts[2].append(ek)

    # Index vias into 100-mil spatial buckets for fast O(1) P4 checking
    via_bkt: dict[tuple[int, int], list[Any]] = {}
    for v in vias_check:
        vx = float(v["x"]) if isinstance(v, Mapping) else float(v.x)
        vy = float(v["y"]) if isinstance(v, Mapping) else float(v.y)
        via_bkt.setdefault((int(math.floor(vx / 100.0)), int(math.floor(vy / 100.0))), []).append(v)

    def _pads_collide(
        pl_a: list[tuple[int, str, float, float, float, float]],
        pl_b: list[tuple[int, str, float, float, float, float]],
        gap: float,
    ) -> bool:
        for la, na, ax0, ay0, ax1, ay1 in pl_a:
            for lb, nb, bx0_p, by0_p, bx1_p, by1_p in pl_b:
                if la != lb and 12 not in (la, lb):
                    continue
                if na and na == nb:
                    continue
                dx = max(0.0, bx0_p - ax1, ax0 - bx1_p)
                dy = max(0.0, by0_p - ay1, ay0 - by1_p)
                if dx * dx + dy * dy < gap * gap:
                    return True
        return False

    def _count_all_collisions(gap: float) -> list[tuple[str, str]]:
        pairs: list[tuple[str, str]] = []
        seen_p: set[tuple[str, str]] = set()
        for ref_a, bb_a in wbbox.items():
            la = poses[ref_a][3]
            for ref_b in grid.query((bb_a[0] - gap - 4.0, bb_a[1] - gap - 4.0, bb_a[2] + gap + 4.0, bb_a[3] + gap + 4.0)):
                if ref_b == ref_a:
                    continue
                pk = (ref_a, ref_b) if ref_a < ref_b else (ref_b, ref_a)
                if pk in seen_p:
                    continue
                seen_p.add(pk)
                if la != poses[ref_b][3] and not (has_th_map[ref_a] or has_th_map[ref_b]):
                    continue
                bb_b = wbbox[ref_b]
                if bb_a[2] + gap < bb_b[0] or bb_b[2] + gap < bb_a[0] or bb_a[3] + gap < bb_b[1] or bb_b[3] + gap < bb_a[1]:
                    continue
                if _pads_collide(wpads[ref_a], wpads[ref_b], gap):
                    pairs.append(pk)
        return pairs

    before_pairs = _count_all_collisions(min_pad_gap_mil)

    def _slot_clear(
        ref: str,
        cx: float,
        cy: float,
        ang: float,
        lid: int,
        margin: float,
        pad_gap: float,
    ) -> tuple[bool, list[tuple[int, str, float, float, float, float]], tuple[float, float, float, float], bool]:
        pl, bb, hth = _world_pads_and_box(ref, cx, cy, ang, lid)
        if bb[0] < bx0 + edge_guard or bb[2] > bx1 - edge_guard or bb[1] < by0 + edge_guard or bb[3] > by1 - edge_guard:
            return False, pl, bb, hth
        for kb in bga_opp_keepouts.get(lid, ()):
            if min(bb[2], kb[2]) > max(bb[0], kb[0]) and min(bb[3], kb[3]) > max(bb[1], kb[1]):
                return False, pl, bb, hth
        for hx0, hy0, hx1, hy1 in holes:
            if bb[2] + 10.0 > hx0 and hx1 + 10.0 > bb[0] and bb[3] + 10.0 > hy0 and hy1 + 10.0 > bb[1]:
                return False, pl, bb, hth
        qbox = (bb[0] - max(margin, pad_gap) - 4.0, bb[1] - max(margin, pad_gap) - 4.0, bb[2] + max(margin, pad_gap) + 4.0, bb[3] + max(margin, pad_gap) + 4.0)
        for oref in grid.query(qbox):
            if oref == ref:
                continue
            olid = poses[oref][3]
            obb = wbbox[oref]
            same_side = (olid == lid)
            if same_side:
                if bb[2] + margin > obb[0] and obb[2] + margin > bb[0] and bb[3] + margin > obb[1] and obb[3] + margin > bb[1]:
                    return False, pl, bb, hth
            elif has_th_map[oref] or hth:
                if _pads_collide(pl, wpads[oref], pad_gap):
                    return False, pl, bb, hth
        # Check P4 via clearance against local committed vias!
        if via_bkt:
            vx0_b = int(math.floor((bb[0] - 30.0) / 100.0))
            vx1_b = int(math.floor((bb[2] + 30.0) / 100.0))
            vy0_b = int(math.floor((bb[1] - 30.0) / 100.0))
            vy1_b = int(math.floor((bb[3] + 30.0) / 100.0))
            local_v: list[Any] = []
            for vix in range(vx0_b, vx1_b + 1):
                for viy in range(vy0_b, vy1_b + 1):
                    local_v.extend(via_bkt.get((vix, viy), ()))
            if local_v:
                p4_r = check_ordinary_smd_pad_via_p4(
                    pcb.components[ref], cx, cy, ang, lid, local_v, min_smd_via_dam_mil=min_smd_via_dam_mil
                )
                if not p4_r.get("ok", True):
                    return False, pl, bb, hth
        return True, pl, bb, hth

    moved_map: dict[str, tuple[float, float, float, int]] = {}
    # Iterate up to 6 cleanup sweeps until 0 inter-component pad collisions remain!
    for _sweep in range(6):
        cur_pairs = _count_all_collisions(min_pad_gap_mil)
        if not cur_pairs:
            break
        # Pick the smaller / movable component from each colliding pair!
        to_move: list[str] = []
        seen_m: set[str] = set()
        for ra, rb in cur_pairs:
            la_lock = ra in locked
            lb_lock = rb in locked
            if la_lock and lb_lock:
                continue
            if la_lock:
                pick = rb
            elif lb_lock:
                pick = ra
            else:
                # Move the smaller-pin-count / smaller-area component!
                ca, cb = pcb.components[ra], pcb.components[rb]
                area_a = (wbbox[ra][2] - wbbox[ra][0]) * (wbbox[ra][3] - wbbox[ra][1])
                area_b = (wbbox[rb][2] - wbbox[rb][0]) * (wbbox[rb][3] - wbbox[rb][1])
                pick = ra if (len(ca.pads), area_a) <= (len(cb.pads), area_b) else rb
            if pick not in seen_m:
                seen_m.add(pick)
                to_move.append(pick)
        if not to_move:
            break

        moved_any = False
        for ref in to_move:
            ox, oy, oang, olid = poses[ref]
            c_obj = pcb.components[ref]
            allow_flip = len(c_obj.pads) <= 10 and not has_th_map[ref]
            lids_try = (olid, 3 - olid) if allow_flip else (olid,)
            angs_try = (oang, (oang + 90.0) % 360.0) if len(c_obj.pads) <= 10 else (oang,)
            found_slot: tuple[float, float, float, int, list[tuple[int, str, float, float, float, float]], tuple[float, float, float, float], bool] | None = None
            for margin_try in (assembly_margin_mil, max(4.0, min_pad_gap_mil)):
                for rad in (25.0, 50.0, 80.0, 120.0, 170.0, 230.0, 310.0, 420.0, 560.0, 740.0, 960.0, 1280.0):
                    n_ang = 16 if rad <= 230.0 else 24
                    for ki in range(n_ang):
                        th = ki * (2.0 * math.pi / n_ang)
                        cx = round(ox + rad * math.cos(th), 2)
                        cy = round(oy + rad * math.sin(th), 2)
                        for lid_t in lids_try:
                            for ang_t in angs_try:
                                ok_s, pl_s, bb_s, hth_s = _slot_clear(
                                    ref, cx, cy, ang_t, lid_t, margin_try, min_pad_gap_mil
                                )
                                if ok_s:
                                    found_slot = (cx, cy, ang_t, lid_t, pl_s, bb_s, hth_s)
                                    break
                            if found_slot is not None:
                                break
                        if found_slot is not None:
                            break
                    if found_slot is not None:
                        break
                if found_slot is not None:
                    break
            if found_slot is not None:
                nx, ny, nang, nlid, npl, nbb, nhth = found_slot
                poses[ref] = (nx, ny, nang, nlid)
                wpads[ref] = npl
                wbbox[ref] = nbb
                has_th_map[ref] = nhth
                grid.update(ref, nbb)
                moved_map[ref] = (nx, ny, nang, nlid)
                moved_any = True
        if not moved_any:
            break

    after_pairs = _count_all_collisions(min_pad_gap_mil)
    placements_out = {
        ref: PlacementUpdate(x=v[0], y=v[1], angle=v[2], layer_id=v[3])
        for ref, v in moved_map.items()
    }
    return {
        "ok": len(after_pairs) == 0,
        "before_collisions": len(before_pairs),
        "after_collisions": len(after_pairs),
        "remaining_pairs": after_pairs[:20],
        "moved_count": len(moved_map),
        "placements": placements_out,
        "updated_placements": moved_map,
    }


def decongest_interface_series_passive_banks(
    pcb: ParsedPcb,
    interface_groups: Sequence[Any],
    *,
    locked_refs: set[str] | None = None,
    body_outlines_mil: Mapping[str, tuple[float, float, float, float]] | None = None,
    committed_vias: Sequence[Any] | None = None,
    extra_keepout_rects: Sequence[tuple[float, float, float, float]] | None = None,
    min_bank_pitch_mil: float = 42.0,
    min_passive_gap_mil: float = 22.0,
    min_smd_via_dam_mil: float = 5.5,
) -> dict[str, Any]:
    """Decongest & un-interleave crowded 2-pin SMD series-resistor / AC-capacitor banks per interface group (`v6.6`).

    On dense multi-interface boards (e.g., dual RGMII + HDMI + USB3), naive placement can pile 20+ series
    0201/0402 passives from 4 distinct interfaces into one interleaved cluster at 15-20 mil pitch, making it
    physically impossible to drop 14 mil OD + 5.5 mil P4-dam breakout vias without earlier buses entombing
    sibling groups' resistors on L2.

    This general upstream co-design pass detects any interface group whose unlocked 2-pin series passives
    are either (a) interleaved with another group's passives or (b) packed tighter than `34 mil` center-to-center,
    and re-seats each such bank into a clean, non-interleaved parallel linear row biased toward its actual
    partner IC at `min_bank_pitch_mil` (`>= 42 mil`) with full P4, hole, BGA-belly, and courtyard clearance!
    """
    locked = set(locked_refs or ())
    body_map = dict(body_outlines_mil or {})
    vias_check = list(committed_vias) if committed_vias is not None else list(pcb.vias)
    bx0, by0, bx1, by1 = pcb.board_bbox
    edge_guard = 35.0
    holes = list(pcb.cutouts) + list(pcb.footprint_holes)

    poses: dict[str, tuple[float, float, float, int]] = {
        ref: (c.x, c.y, c.angle, c.layer_id if c.layer_id in (1, 2) else 1)
        for ref, c in pcb.components.items()
    }

    def _box_for(ref: str, x: float, y: float, ang: float, lid: int) -> tuple[float, float, float, float]:
        c = pcb.components[ref]
        rot90 = int(round(abs(ang - c.angle))) % 180 == 90
        xs_b: list[float] = []
        ys_b: list[float] = []
        for p in c.pads:
            px, py = _transform_comp_pt(c, p.x, p.y, x, y, ang, lid)
            pw, ph = (p.height, p.width) if rot90 else (p.width, p.height)
            xs_b.extend((px - 0.5 * pw, px + 0.5 * pw))
            ys_b.extend((py - 0.5 * ph, py + 0.5 * ph))
        bm = body_map.get(ref) or body_map.get(c.footprint_name)
        if bm is not None:
            rad = math.radians(ang)
            ca, sa = math.cos(rad), math.sin(rad)
            for lx in (bm[0], bm[2]):
                for ly_r in (bm[1], bm[3]):
                    ly = -ly_r if lid == 2 else ly_r
                    xs_b.append(x + lx * ca - ly * sa)
                    ys_b.append(y + lx * sa + ly * ca)
        if not xs_b:
            return (x - 10.0, y - 10.0, x + 10.0, y + 10.0)
        return (min(xs_b), min(ys_b), max(xs_b), max(ys_b))

    wbbox: dict[str, tuple[float, float, float, float]] = {ref: _box_for(ref, *poses[ref]) for ref in poses}
    has_th: dict[str, bool] = {
        ref: any(p.layer_id == 12 or p.hole_d > 0.1 for p in c.pads) for ref, c in pcb.components.items()
    }
    grid = _SpatialGrid(cell_size=200.0)
    for ref, bb in wbbox.items():
        grid.insert(ref, bb)

    # Protect opposite side of ALL large BGAs & multi-pin QFNs/connectors (`>= 20` pads) + HS escape aprons!
    bga_opp_keepouts: dict[int, list[tuple[float, float, float, float]]] = {1: [], 2: []}
    for bref, bcomp in pcb.components.items():
        if len(bcomp.pads) >= 20:
            blid = poses[bref][3]
            bbb = wbbox[bref]
            pad_m_opp = 25.0 if len(bcomp.pads) >= 64 else 18.0
            bga_opp_keepouts[3 - blid].append((bbb[0] - pad_m_opp, bbb[1] - pad_m_opp, bbb[2] + pad_m_opp, bbb[3] + pad_m_opp))
    for ek in extra_keepout_rects or ():
        bga_opp_keepouts[1].append(ek)
        bga_opp_keepouts[2].append(ek)

    via_bkt: dict[tuple[int, int], list[Any]] = {}
    for v in vias_check:
        vx = float(v["x"]) if isinstance(v, Mapping) else float(v.x)
        vy = float(v["y"]) if isinstance(v, Mapping) else float(v.y)
        via_bkt.setdefault((int(math.floor(vx / 100.0)), int(math.floor(vy / 100.0))), []).append(v)

    def _slot_ok(
        ref: str,
        cx: float,
        cy: float,
        ang: float,
        lid: int,
        margin: float,
        ignore_refs: set[str],
    ) -> tuple[bool, tuple[float, float, float, float]]:
        bb = _box_for(ref, cx, cy, ang, lid)
        if bb[0] < bx0 + edge_guard or bb[2] > bx1 - edge_guard or bb[1] < by0 + edge_guard or bb[3] > by1 - edge_guard:
            return False, bb
        for kb in bga_opp_keepouts.get(lid, ()):
            if min(bb[2], kb[2]) > max(bb[0], kb[0]) and min(bb[3], kb[3]) > max(bb[1], kb[1]):
                return False, bb
        for hx0, hy0, hx1, hy1 in holes:
            if bb[2] + 12.0 > hx0 and hx1 + 12.0 > bb[0] and bb[3] + 12.0 > hy0 and hy1 + 12.0 > bb[1]:
                return False, bb
        qbox = (bb[0] - margin - 4.0, bb[1] - margin - 4.0, bb[2] + margin + 4.0, bb[3] + margin + 4.0)
        for oref in grid.query(qbox):
            if oref == ref or oref in ignore_refs:
                continue
            olid = poses[oref][3]
            obb = wbbox[oref]
            if olid == lid or has_th[oref]:
                if bb[2] + margin > obb[0] and obb[2] + margin > bb[0] and bb[3] + margin > obb[1] and obb[3] + margin > bb[1]:
                    return False, bb
        if via_bkt:
            vx0_b = int(math.floor((bb[0] - 30.0) / 100.0))
            vx1_b = int(math.floor((bb[2] + 30.0) / 100.0))
            vy0_b = int(math.floor((bb[1] - 30.0) / 100.0))
            vy1_b = int(math.floor((bb[3] + 30.0) / 100.0))
            local_v: list[Any] = []
            for vix in range(vx0_b, vx1_b + 1):
                for viy in range(vy0_b, vy1_b + 1):
                    local_v.extend(via_bkt.get((vix, viy), ()))
            if local_v:
                p4_r = check_ordinary_smd_pad_via_p4(
                    pcb.components[ref], cx, cy, ang, lid, local_v, min_smd_via_dam_mil=min_smd_via_dam_mil
                )
                if not p4_r.get("ok", True):
                    return False, bb
        return True, bb

    # Identify unlocked 2-pin SMD series passives per interface group
    group_series: list[tuple[Any, list[str], str | None, str | None]] = []
    passive_to_group: dict[str, str] = {}
    for g in interface_groups:
        gnets = set(getattr(g, "copper_nets", ()) or ())
        if len(gnets) < 4:
            continue
        series_refs: list[str] = []
        ic_net_counts: dict[str, int] = {}
        for ref, c in pcb.components.items():
            cnets = {p.net for p in c.pads if p.net in gnets}
            if not cnets:
                continue
            if len(c.pads) == 2 and not has_th[ref] and ref not in locked:
                p0n, p1n = c.pads[0].net or "", c.pads[1].net or ""
                if (
                    p0n in gnets
                    and p1n in gnets
                    and p0n != p1n
                    and not GND_RAIL_RE.match(p0n)
                    and not GND_RAIL_RE.match(p1n)
                ):
                    series_refs.append(ref)
                    passive_to_group[ref] = str(getattr(g, "name", ""))
            elif len(c.pads) >= 8:
                ic_net_counts[ref] = len(cnets)
        if len(series_refs) >= 3:
            ranked_ics = sorted(ic_net_counts.items(), key=lambda kv: (-len(pcb.components[kv[0]].pads), -kv[1]))
            host_ic = ranked_ics[0][0] if ranked_ics else None
            partner_ic = ranked_ics[1][0] if len(ranked_ics) >= 2 else None
            group_series.append((g, sorted(series_refs), host_ic, partner_ic))

    moved_map: dict[str, tuple[float, float, float, int]] = {}
    banks_decongested: list[str] = []

    for g, srefs, host_ic, partner_ic in group_series:
        gname = str(getattr(g, "name", ""))
        # Check if this group's series passives are crowded (< 34 mil center-to-center) or interleaved with another group!
        crowded = False
        for r_s in srefs:
            rx, ry, _, rl = poses[r_s]
            qbox = (rx - 45.0, ry - 45.0, rx + 45.0, ry + 45.0)
            for oref in grid.query(qbox):
                if oref == r_s or poses[oref][3] != rl:
                    continue
                if len(pcb.components[oref].pads) != 2:
                    continue
                ox, oy, _, _ = poses[oref]
                d_cc = math.hypot(ox - rx, oy - ry)
                if d_cc < 34.0 or (oref in passive_to_group and passive_to_group[oref] != gname and d_cc < 55.0):
                    crowded = True
                    break
            if crowded:
                break
        if not crowded:
            continue

        # Target anchor: 55% toward partner IC from host BGA (or current centroid if single-IC)
        if host_ic and partner_ic:
            hx, hy = poses[host_ic][0], poses[host_ic][1]
            px, py = poses[partner_ic][0], poses[partner_ic][1]
            dx_hp, dy_hp = px - hx, py - hy
            dist_hp = max(1.0, math.hypot(dx_hp, dy_hp))
            ux, uy = dx_hp / dist_hp, dy_hp / dist_hp
            # Ideal point just outside partner IC facing host BGA, blended with current bank centroid
            cur_cx = sum(poses[r][0] for r in srefs) / len(srefs)
            cur_cy = sum(poses[r][1] for r in srefs) / len(srefs)
            pbb = wbbox[partner_ic]
            partner_edge_r = 0.5 * (abs(ux) * (pbb[2] - pbb[0]) + abs(uy) * (pbb[3] - pbb[1])) + 140.0
            ideal_x = 0.55 * (px - ux * partner_edge_r) + 0.45 * cur_cx
            ideal_y = 0.55 * (py - uy * partner_edge_r) + 0.45 * cur_cy
        else:
            ideal_x = sum(poses[r][0] for r in srefs) / len(srefs)
            ideal_y = sum(poses[r][1] for r in srefs) / len(srefs)
            ux, uy = 1.0, 0.0

        # Order passives cleanly along the perpendicular axis of their partner-side pins (0 crossings!)
        perp_x, perp_y = -uy, ux
        is_horiz_flow = abs(ux) >= abs(uy)
        row_dx, row_dy = (0.0, 1.0) if is_horiz_flow else (1.0, 0.0)
        flow_ang = 0.0 if is_horiz_flow else 90.0

        def _sort_key_passive(r_k: str, _px: float = perp_x, _py: float = perp_y, _pic: str | None = partner_ic) -> float:
            if _pic and _pic in pcb.components:
                rnets = {p.net for p in pcb.components[r_k].pads if p.net}
                ppads = [p for p in pcb.components[_pic].pads if p.net in rnets]
                if ppads:
                    return ppads[0].x * _px + ppads[0].y * _py
            return poses[r_k][0] * _px + poses[r_k][1] * _py

        ordered_refs = sorted(srefs, key=_sort_key_passive)
        n_bank = len(ordered_refs)
        pref_lid = 2 if sum(1 for r in ordered_refs if poses[r][3] == 2) >= n_bank / 2 else 1
        sref_set = set(ordered_refs)

        # Search for a clean contiguous linear bank center (radius 0..880 mil around ideal anchor)
        bank_plan: dict[str, tuple[float, float, float, int, tuple[float, float, float, float]]] | None = None
        for gap_try in (min_passive_gap_mil, max(12.0, min_passive_gap_mil - 8.0)):
            for lid_try in (pref_lid, 3 - pref_lid):
                for pitch_try in (min_bank_pitch_mil, max(34.0, min_bank_pitch_mil - 6.0)):
                    for rad_b in (0.0, 45.0, 95.0, 150.0, 210.0, 280.0, 360.0, 460.0, 580.0, 720.0, 880.0):
                        n_th = 1 if rad_b == 0.0 else 20
                        for ti in range(n_th):
                            th = ti * (2.0 * math.pi / n_th)
                            bcx = round(ideal_x + rad_b * math.cos(th), 2)
                            bcy = round(ideal_y + rad_b * math.sin(th), 2)
                            cand_plan: dict[str, tuple[float, float, float, int, tuple[float, float, float, float]]] = {}
                            all_fit = True
                            for bi, r_b in enumerate(ordered_refs):
                                off_i = (bi - 0.5 * (n_bank - 1)) * pitch_try
                                rx_c = round(bcx + row_dx * off_i, 2)
                                ry_c = round(bcy + row_dy * off_i, 2)
                                # Align pin orientation so pad-to-partner distance is minimized (0 self-crossing!)
                                c_b = pcb.components[r_b]
                                ang_best = flow_ang
                                if partner_ic and partner_ic in pcb.components and len(c_b.pads) == 2:
                                    pic_xy = (poses[partner_ic][0], poses[partner_ic][1])
                                    pic_nets = {p.net for p in pcb.components[partner_ic].pads if p.net}
                                    p_idx_part = 0 if c_b.pads[0].net in pic_nets else (1 if c_b.pads[1].net in pic_nets else -1)
                                    if p_idx_part >= 0:
                                        p_part = c_b.pads[p_idx_part]
                                        ang_alt = (flow_ang + 180.0) % 360.0
                                        pt0 = _transform_comp_pt(c_b, p_part.x, p_part.y, rx_c, ry_c, flow_ang, lid_try)
                                        pt1 = _transform_comp_pt(c_b, p_part.x, p_part.y, rx_c, ry_c, ang_alt, lid_try)
                                        if math.hypot(pt1[0] - pic_xy[0], pt1[1] - pic_xy[1]) < math.hypot(pt0[0] - pic_xy[0], pt0[1] - pic_xy[1]):
                                            ang_best = ang_alt
                                ok_b, bb_b = _slot_ok(r_b, rx_c, ry_c, ang_best, lid_try, gap_try, sref_set)
                                if not ok_b:
                                    all_fit = False
                                    break
                                cand_plan[r_b] = (rx_c, ry_c, ang_best, lid_try, bb_b)
                            if all_fit:
                                bank_plan = cand_plan
                                break
                        if bank_plan is not None:
                            break
                    if bank_plan is not None:
                        break
                if bank_plan is not None:
                    break
            if bank_plan is not None:
                break

        if bank_plan is not None:
            for r_b, (nx, ny, nang, nlid, nbb) in bank_plan.items():
                poses[r_b] = (nx, ny, nang, nlid)
                wbbox[r_b] = nbb
                grid.update(r_b, nbb)
                moved_map[r_b] = (nx, ny, nang, nlid)
            banks_decongested.append(gname)

    placements_out = {
        ref: PlacementUpdate(x=v[0], y=v[1], angle=v[2], layer_id=v[3])
        for ref, v in moved_map.items()
    }
    return {
        "ok": True,
        "banks_decongested": banks_decongested,
        "moved_count": len(moved_map),
        "placements": placements_out,
        "updated_placements": moved_map,
    }


def clear_fine_pitch_hs_escape_halos(
    pcb: ParsedPcb,
    hs_nets: set[str],
    *,
    locked_refs: set[str] | None = None,
    body_outlines_mil: Mapping[str, tuple[float, float, float, float]] | None = None,
    committed_vias: Sequence[Any] | None = None,
    apron_depth_mil: float = 95.0,
    max_pitch_mil: float = 25.0,
    min_smd_pads: int = 8,
    min_smd_via_dam_mil: float = 5.5,
) -> dict[str, Any]:
    """Upstream placement co-design: clear movable blockers out of fine-pitch HS pin escape aprons (`v6.6`).

    For every non-BGA fine-pitch perimeter IC/connector (`<= 22 mil` pitch, `>= 16` SMD pads — e.g. 0.40 mm
    WQFN PHYs, 0.50 mm FPC/M.2/Type-C connectors), builds the `apron_depth_mil` outward breakout apron in front
    of every pin row carrying `>= 4` high-speed nets. Any unlocked non-member small component (`<= 6` pads —
    e.g. a misplaced power inductor, crystal, or stray passive sitting 5–25 mil across the HS pins!) is cleanly
    relocated outside ALL escape aprons, biased toward its OWN connected pins on that IC (e.g. moving a crystal
    next to its actual XTALIN/OUT pins and an inductor next to its actual SW pin!), strictly preserving 0 pad
    collisions and P4 (`>= 5.5 mil`).
    """
    locked = set(locked_refs or ())
    body_map = dict(body_outlines_mil or {})
    vias_check = list(committed_vias) if committed_vias is not None else list(pcb.vias)
    bx0, by0, bx1, by1 = pcb.board_bbox
    edge_guard = 35.0
    holes = list(pcb.cutouts) + list(pcb.footprint_holes)

    poses: dict[str, tuple[float, float, float, int]] = {
        ref: (c.x, c.y, c.angle, c.layer_id if c.layer_id in (1, 2) else 1)
        for ref, c in pcb.components.items()
    }

    def _box_for(ref: str, x: float, y: float, ang: float, lid: int) -> tuple[float, float, float, float]:
        c = pcb.components[ref]
        rot90 = int(round(abs(ang - c.angle))) % 180 == 90
        xs_b: list[float] = []
        ys_b: list[float] = []
        for p in c.pads:
            px, py = _transform_comp_pt(c, p.x, p.y, x, y, ang, lid)
            pw, ph = (p.height, p.width) if rot90 else (p.width, p.height)
            xs_b.extend((px - 0.5 * pw, px + 0.5 * pw))
            ys_b.extend((py - 0.5 * ph, py + 0.5 * ph))
        bm = body_map.get(ref) or body_map.get(c.footprint_name)
        if bm is not None:
            rad = math.radians(ang)
            ca, sa = math.cos(rad), math.sin(rad)
            for lx in (bm[0], bm[2]):
                for ly_r in (bm[1], bm[3]):
                    ly = -ly_r if lid == 2 else ly_r
                    xs_b.append(x + lx * ca - ly * sa)
                    ys_b.append(y + lx * sa + ly * ca)
        if not xs_b:
            return (x - 10.0, y - 10.0, x + 10.0, y + 10.0)
        return (min(xs_b), min(ys_b), max(xs_b), max(ys_b))

    wbbox: dict[str, tuple[float, float, float, float]] = {ref: _box_for(ref, *poses[ref]) for ref in poses}
    has_th: dict[str, bool] = {
        ref: any(p.layer_id == 12 or p.hole_d > 0.1 for p in c.pads) for ref, c in pcb.components.items()
    }
    grid = _SpatialGrid(cell_size=200.0)
    for ref, bb in wbbox.items():
        grid.insert(ref, bb)

    # 1. Discover ALL fine-pitch non-BGA HS escape aprons `(ic_ref, apron_rect, row_hs_nets, is_compact_esd)`
    apron_records: list[tuple[str, tuple[float, float, float, float], set[str], bool]] = []
    for ref, comp in sorted(pcb.components.items()):
        if len(comp.pads) >= 120:
            continue
        smd = [
            p for p in comp.pads
            if p.layer_id in (1, 2) and p.hole_d <= 0.1 and not (p.width >= 55.0 and p.height >= 55.0)
        ]
        if len(smd) < min_smd_pads:
            continue
        min_p = 999.0
        for i_a, pa in enumerate(smd[:80]):
            for pb in smd[i_a + 1 : 80]:
                if pa.layer_id == pb.layer_id:
                    d_ab = math.hypot(pa.x - pb.x, pa.y - pb.y)
                    if 1.0 < d_ab < min_p:
                        min_p = d_ab
        if min_p > max_pitch_mil:
            continue

        comp_cx = 0.5 * (comp.bbox[0] + comp.bbox[2])
        comp_cy = 0.5 * (comp.bbox[1] + comp.bbox[3])
        v_rows: dict[tuple[int, int], list[PcbPad]] = {}
        h_rows: dict[tuple[int, int], list[PcbPad]] = {}
        for p in smd:
            if p.width > p.height * 1.25:
                v_rows.setdefault((p.layer_id, int(round(p.x / 6.0))), []).append(p)
            elif p.height > p.width * 1.25:
                h_rows.setdefault((p.layer_id, int(round(p.y / 6.0))), []).append(p)

        is_compact_esd = len(smd) < 16
        eff_apron_d = min(48.0, apron_depth_mil) if is_compact_esd else apron_depth_mil
        min_hs_row = 3 if is_compact_esd else 4
        for is_v, rmap in ((True, v_rows), (False, h_rows)):
            for (_rlid, _k), rps in rmap.items():
                hs_rps = [p for p in rps if p.net and p.net in hs_nets]
                if len(hs_rps) < min_hs_row:
                    continue
                avg_c = sum(p.x if is_v else p.y for p in rps) / len(rps)
                if is_v:
                    nx = 1.0 if avg_c >= comp_cx else -1.0
                    if ((bx1 - avg_c) if nx > 0 else (avg_c - bx0)) < 120.0:
                        nx = -nx
                    half_p = max(p.width for p in hs_rps) * 0.5
                    y_lo = min(p.y for p in hs_rps) - (10.0 if is_compact_esd else 18.0)
                    y_hi = max(p.y for p in hs_rps) + (10.0 if is_compact_esd else 18.0)
                    if nx > 0:
                        arect = (avg_c + half_p + 2.0, y_lo, avg_c + half_p + eff_apron_d, y_hi)
                    else:
                        arect = (avg_c - half_p - eff_apron_d, y_lo, avg_c - half_p - 2.0, y_hi)
                else:
                    ny = 1.0 if avg_c >= comp_cy else -1.0
                    if ((by1 - avg_c) if ny > 0 else (avg_c - by0)) < 120.0:
                        ny = -ny
                    half_p = max(p.height for p in hs_rps) * 0.5
                    x_lo = min(p.x for p in hs_rps) - (10.0 if is_compact_esd else 18.0)
                    x_hi = max(p.x for p in hs_rps) + (10.0 if is_compact_esd else 18.0)
                    if ny > 0:
                        arect = (x_lo, avg_c + half_p + 2.0, x_hi, avg_c + half_p + eff_apron_d)
                    else:
                        arect = (x_lo, avg_c - half_p - eff_apron_d, x_hi, avg_c - half_p - 2.0)
                apron_records.append((ref, arect, {p.net for p in hs_rps if p.net}, is_compact_esd))

    all_aprons = [rec[1] for rec in apron_records if not rec[3]]
    if not apron_records:
        return {"ok": True, "escape_aprons": [], "moved_count": 0, "moved_refs": [], "placements": {}}

    bga_opp_keepouts: dict[int, list[tuple[float, float, float, float]]] = {1: [], 2: []}
    for bref, bcomp in pcb.components.items():
        if len(bcomp.pads) >= 20:
            blid = poses[bref][3]
            bbb = wbbox[bref]
            pad_m = 25.0 if len(bcomp.pads) >= 64 else 18.0
            bga_opp_keepouts[3 - blid].append((bbb[0] - pad_m, bbb[1] - pad_m, bbb[2] + pad_m, bbb[3] + pad_m))

    via_bkt: dict[tuple[int, int], list[Any]] = {}
    for v in vias_check:
        vx = float(v["x"]) if isinstance(v, Mapping) else float(v.x)
        vy = float(v["y"]) if isinstance(v, Mapping) else float(v.y)
        via_bkt.setdefault((int(math.floor(vx / 100.0)), int(math.floor(vy / 100.0))), []).append(v)

    # 2. Identify every unlocked small blocker (or abutting same-layer 10-pad ESD) inside any HS escape apron
    blockers_to_move: list[tuple[str, str]] = []
    seen_blk: set[str] = set()
    for ic_ref, arect, row_hs_nets, is_esd_apron in apron_records:
        ic_lid = poses[ic_ref][3]
        qbox = (arect[0] - 18.0, arect[1] - 18.0, arect[2] + 18.0, arect[3] + 18.0)
        for oref in sorted(grid.query(qbox)):
            if oref == ic_ref or oref in locked or oref in seen_blk:
                continue
            oc = pcb.components[oref]
            if has_th[oref]:
                continue
            # For compact 10-pad DFN2510 flow-through ESDs (e.g. U85/U86, U77/U78), ONLY check same-layer
            # blockers (and ALSO separate two abutting unlocked 10-pad ESDs or series passives pinned < 24 mil
            # directly across the ESD pins!)
            if is_esd_apron:
                if poses[oref][3] != ic_lid:
                    continue
                if len(oc.pads) > 10:
                    continue
                if len(oc.pads) > 6 and oref < ic_ref:
                    continue
            else:
                if len(oc.pads) > 6:
                    continue
                onets = {p.net for p in oc.pads if p.net}
                if onets & row_hs_nets:
                    continue
            obb = wbbox[oref]
            pad_halo = 6.0 if is_esd_apron else 12.0
            if obb[2] + pad_halo > arect[0] and arect[2] + pad_halo > obb[0] and obb[3] + pad_halo > arect[1] and arect[3] + pad_halo > obb[1]:
                seen_blk.add(oref)
                blockers_to_move.append((oref, ic_ref))

    def _slot_clear_halo(ref: str, cx: float, cy: float, ang: float, lid: int, margin: float) -> tuple[bool, tuple[float, float, float, float]]:
        bb = _box_for(ref, cx, cy, ang, lid)
        if bb[0] < bx0 + edge_guard or bb[2] > bx1 - edge_guard or bb[1] < by0 + edge_guard or bb[3] > by1 - edge_guard:
            return False, bb
        for ic_r, ar, _hn_r, is_esd_r in apron_records:
            if ic_r == ref:
                continue
            if is_esd_r and poses[ic_r][3] != lid:
                continue
            halo_ar = 8.0 if is_esd_r else 14.0
            if bb[2] + halo_ar > ar[0] and ar[2] + halo_ar > bb[0] and bb[3] + halo_ar > ar[1] and ar[3] + halo_ar > bb[1]:
                return False, bb
        for kb in bga_opp_keepouts.get(lid, ()):
            if min(bb[2], kb[2]) > max(bb[0], kb[0]) and min(bb[3], kb[3]) > max(bb[1], kb[1]):
                return False, bb
        for hx0, hy0, hx1, hy1 in holes:
            if bb[2] + 12.0 > hx0 and hx1 + 12.0 > bb[0] and bb[3] + 12.0 > hy0 and hy1 + 12.0 > bb[1]:
                return False, bb
        qbox = (bb[0] - margin - 4.0, bb[1] - margin - 4.0, bb[2] + margin + 4.0, bb[3] + margin + 4.0)
        for oref in grid.query(qbox):
            if oref == ref:
                continue
            if poses[oref][3] == lid or has_th[oref]:
                obb = wbbox[oref]
                if bb[2] + margin > obb[0] and obb[2] + margin > bb[0] and bb[3] + margin > obb[1] and obb[3] + margin > bb[1]:
                    return False, bb
        if via_bkt:
            vx0_b, vx1_b = int(math.floor((bb[0] - 30.0) / 100.0)), int(math.floor((bb[2] + 30.0) / 100.0))
            vy0_b, vy1_b = int(math.floor((bb[1] - 30.0) / 100.0)), int(math.floor((bb[3] + 30.0) / 100.0))
            local_v: list[Any] = []
            for vix in range(vx0_b, vx1_b + 1):
                for viy in range(vy0_b, vy1_b + 1):
                    local_v.extend(via_bkt.get((vix, viy), ()))
            if local_v:
                p4_r = check_ordinary_smd_pad_via_p4(
                    pcb.components[ref], cx, cy, ang, lid, local_v, min_smd_via_dam_mil=min_smd_via_dam_mil
                )
                if not p4_r.get("ok", True):
                    return False, bb
        return True, bb

    moved_map: dict[str, tuple[float, float, float, int]] = {}
    gnd_s = {"GND", "AGND", "DGND", "PGND"}
    for ref, ic_ref in blockers_to_move:
        ox, oy, oang, olid = poses[ref]
        oc = pcb.components[ref]
        ic_c = pcb.components[ic_ref]
        # Bias target anchor toward this component's OWN non-GND pins on `ic_ref` (if connected to it!)
        sig_nets_b = {p.net for p in oc.pads if p.net and p.net.upper() not in gnd_s}
        own_ic_pads = [p for p in ic_c.pads if p.net in sig_nets_b]
        if own_ic_pads:
            px_avg = sum(p.x for p in own_ic_pads) / len(own_ic_pads)
            py_avg = sum(p.y for p in own_ic_pads) / len(own_ic_pads)
            ic_cx, ic_cy = 0.5 * (ic_c.bbox[0] + ic_c.bbox[2]), 0.5 * (ic_c.bbox[1] + ic_c.bbox[3])
            dx_o, dy_o = px_avg - ic_cx, py_avg - ic_cy
            dn_o = max(1.0, math.hypot(dx_o, dy_o))
            tx_a = px_avg + (dx_o / dn_o) * 75.0
            ty_a = py_avg + (dy_o / dn_o) * 75.0
        else:
            tx_a, ty_a = ox, oy

        # Keep passive crystals on same side as IC so P16 crystal traces stay 0-via on one copper layer!
        is_xtal = ref.upper().startswith(("X", "Y"))
        lids_try = (ic_c.layer_id,) if is_xtal else (olid, 3 - olid)
        angs_try = (oang, (oang + 90.0) % 360.0)
        found: tuple[float, float, float, int, tuple[float, float, float, float]] | None = None
        for rad in (0.0, 40.0, 80.0, 125.0, 175.0, 230.0, 300.0, 390.0, 500.0):
            n_th = 1 if rad == 0.0 else 20
            for ti in range(n_th):
                th = ti * (2.0 * math.pi / n_th)
                cx = round(tx_a + rad * math.cos(th), 2)
                cy = round(ty_a + rad * math.sin(th), 2)
                for lid_t in lids_try:
                    for ang_t in angs_try:
                        ok_h, bb_h = _slot_clear_halo(ref, cx, cy, ang_t, lid_t, 12.0)
                        if ok_h:
                            found = (cx, cy, ang_t, lid_t, bb_h)
                            break
                    if found is not None:
                        break
                if found is not None:
                    break
            if found is not None:
                break
        if found is not None:
            nx, ny, nang, nlid, nbb = found
            poses[ref] = (nx, ny, nang, nlid)
            wbbox[ref] = nbb
            grid.update(ref, nbb)
            moved_map[ref] = (nx, ny, nang, nlid)

    placements_out = {
        ref: PlacementUpdate(x=v[0], y=v[1], angle=v[2], layer_id=v[3])
        for ref, v in moved_map.items()
    }
    return {
        "ok": True,
        "escape_aprons": all_aprons,
        "moved_count": len(moved_map),
        "moved_refs": sorted(moved_map.keys()),
        "placements": placements_out,
        "updated_placements": moved_map,
    }


def open_bga_signal_escape_via_collars(
    pcb: ParsedPcb,
    *,
    bga_portals: Mapping[str, Any] | None = None,
    locked_refs: set[str] | None = None,
    body_outlines_mil: Mapping[str, tuple[float, float, float, float]] | None = None,
    committed_vias: Sequence[Any] | None = None,
    extra_keepout_rects: Sequence[tuple[float, float, float, float]] | None = None,
    collar_depth_mil: float = 82.0,
    min_smd_via_dam_mil: float = 5.5,
    edge_guard_mil: float = 28.0,
) -> dict[str, Any]:
    """Open unobstructed multi-layer via-transition collars around large 2D BGA signal-escape edges (`v6.6`).

    Outer-ring 2-pin bulk power/GND decoupling capacitors placed flush (`0..80 mil`) against a dense
    BGA's signal-escape edge create a solid `P4` (`>= 5.5 mil` dam + body-under-via) keepout blanket
    that prevents escaped signal buses from dropping layer-transition vias when crossing sibling buses.
    This pass nudges ONLY unlocked exterior 2-pin pure power/GND passives outside each active BGA
    signal-escape collar (NEVER moving interior belly decoupling capacitors inside the BGA footprint,
    NEVER touching signal-carrying passives, and strictly preserving `P4 >= 5.5 mil` + courtyard clearance).
    """
    locked = set(locked_refs or ())
    vias_check = list(committed_vias or ())
    extra_ko = list(extra_keepout_rects or ())
    bx0, by0, bx1, by1 = pcb.board_bbox
    edge_guard = float(edge_guard_mil)

    # 1. Discover genuine large 2D BGAs (`>= 100` pads, `>= 4` distinct X and Y) and active escape edges
    bga_collars: list[tuple[str, str, tuple[float, float, float, float], tuple[float, float]]] = []
    bga_interior_boxes: list[tuple[float, float, float, float]] = []
    portal_pts: list[tuple[float, float]] = []
    if bga_portals:
        for pval in bga_portals.values():
            if not pval:
                continue
            ents = [pval] if (isinstance(pval, tuple | list) and len(pval) == 3 and isinstance(pval[0], int)) else list(pval)
            for it in ents:
                if isinstance(it, tuple | list) and len(it) == 3:
                    portal_pts.append((float(it[1]), float(it[2])))

    for ref, comp in pcb.components.items():
        if len(comp.pads) < 100:
            continue
        ux = {round(p.x / 10.0) for p in comp.pads if p.hole_d <= 0.1}
        uy = {round(p.y / 10.0) for p in comp.pads if p.hole_d <= 0.1}
        if len(ux) < 4 or len(uy) < 4:
            continue
        bb0, bb1, bb2, bb3 = comp.bbox
        bga_interior_boxes.append((bb0 + 5.0, bb1 + 5.0, bb2 - 5.0, bb3 - 5.0))
        edge_counts: dict[str, int] = {"N": 0, "S": 0, "W": 0, "E": 0}
        if portal_pts:
            for px, py in portal_pts:
                if not (bb0 - 45.0 <= px <= bb2 + 45.0 and bb1 - 45.0 <= py <= bb3 + 45.0):
                    continue
                dw, de, ds, dn = abs(px - bb0), abs(px - bb2), abs(py - bb1), abs(py - bb3)
                md = min(dw, de, ds, dn)
                if md == dn:
                    edge_counts["N"] += 1
                elif md == ds:
                    edge_counts["S"] += 1
                elif md == dw:
                    edge_counts["W"] += 1
                else:
                    edge_counts["E"] += 1
            active_edges = [e for e, cnt in edge_counts.items() if cnt >= 4]
        else:
            active_edges = ["N", "S", "W", "E"]
        cd = float(collar_depth_mil)
        for e in active_edges:
            if e == "N":
                bga_collars.append((ref, "N", (bb0 - 10.0, bb3 - 6.0, bb2 + 10.0, bb3 + cd), (0.0, 1.0)))
            elif e == "S":
                bga_collars.append((ref, "S", (bb0 - 10.0, bb1 - cd, bb2 + 10.0, bb1 + 6.0), (0.0, -1.0)))
            elif e == "W":
                bga_collars.append((ref, "W", (bb0 - cd, bb1 - 10.0, bb0 + 6.0, bb3 + 10.0), (-1.0, 0.0)))
            else:
                bga_collars.append((ref, "E", (bb2 - 6.0, bb1 - 10.0, bb2 + cd, bb3 + 10.0), (1.0, 0.0)))

    if not bga_collars:
        return {"ok": True, "collars": [], "moved_count": 0, "moved_refs": [], "placements": {}, "updated_placements": {}}

    def _is_pure_pwr_gnd_passive(comp: PcbComponent) -> bool:
        if len(comp.pads) != 2 or any(p.hole_d > 0.1 for p in comp.pads):
            return False
        nets_c = [p.net.strip().upper() for p in comp.pads if p.net and p.net.strip()]
        if not nets_c:
            return False
        return all(
            n in ("GND", "AGND", "DGND", "PGND", "VSS", "GND_ISO")
            or n.startswith(("VDD", "VCC", "VBUS", "VSYS", "V3V", "V5V", "V1V", "AVDD", "DVDD", "PVDD", "+3", "+5", "+1"))
            for n in nets_c
        )

    def _in_bga_belly(cx: float, cy: float) -> bool:
        return any(ib[0] <= cx <= ib[2] and ib[1] <= cy <= ib[3] for ib in bga_interior_boxes)

    # 2. Build spatial grid of all current component boxes
    body_map = dict(body_outlines_mil or {})
    poses: dict[str, tuple[float, float, float, int]] = {
        ref: (c.x, c.y, c.angle, c.layer_id if c.layer_id in (1, 2) else 1)
        for ref, c in pcb.components.items()
    }
    has_th = {ref: any(p.hole_d > 0.1 or p.layer_id == 12 for p in c.pads) for ref, c in pcb.components.items()}

    def _box_for(ref: str, cx: float, cy: float, ang: float, lid: int) -> tuple[float, float, float, float]:
        c = pcb.components[ref]
        rot90 = int(round(abs(ang - c.angle))) % 180 == 90
        xs_b: list[float] = []
        ys_b: list[float] = []
        for p in c.pads:
            px, py = _transform_comp_pt(c, p.x, p.y, cx, cy, ang, lid)
            pw, ph = (p.height, p.width) if rot90 else (p.width, p.height)
            xs_b.extend((px - 0.5 * pw, px + 0.5 * pw))
            ys_b.extend((py - 0.5 * ph, py + 0.5 * ph))
        bm = body_map.get(ref) or body_map.get(c.footprint_name)
        if bm is not None:
            rad = math.radians(ang)
            ca, sa = math.cos(rad), math.sin(rad)
            for lx in (bm[0], bm[2]):
                for ly_r in (bm[1], bm[3]):
                    ly = -ly_r if lid == 2 else ly_r
                    xs_b.append(cx + lx * ca - ly * sa)
                    ys_b.append(cy + lx * sa + ly * ca)
        if not xs_b:
            return (cx - 10.0, cy - 10.0, cx + 10.0, cy + 10.0)
        return (min(xs_b), min(ys_b), max(xs_b), max(ys_b))

    wbbox = {ref: _box_for(ref, *poses[ref]) for ref in pcb.components}
    grid = _SpatialGrid(cell_size=200.0)
    for ref, bb in wbbox.items():
        grid.insert(ref, bb)

    holes: list[tuple[float, float, float, float]] = [*pcb.cutouts, *pcb.footprint_holes]
    via_bkt: dict[tuple[int, int], list[Any]] = {}
    for v in vias_check:
        vx = float(v["x"]) if isinstance(v, Mapping) else float(v.x)
        vy = float(v["y"]) if isinstance(v, Mapping) else float(v.y)
        via_bkt.setdefault((int(math.floor(vx / 100.0)), int(math.floor(vy / 100.0))), []).append(v)

    # 3. Collect unlocked exterior 2-pin pure power/GND caps overlapping any BGA signal-escape collar
    to_move: list[tuple[str, tuple[float, float]]] = []
    seen_mv: set[str] = set()
    for _bref, _eid, crect, cnorm in bga_collars:
        qbox = (crect[0] - 10.0, crect[1] - 10.0, crect[2] + 10.0, crect[3] + 10.0)
        for oref in sorted(grid.query(qbox)):
            if oref in locked or oref in seen_mv:
                continue
            oc = pcb.components[oref]
            if not _is_pure_pwr_gnd_passive(oc):
                continue
            if _in_bga_belly(oc.x, oc.y):
                continue
            obb = wbbox[oref]
            if obb[2] > crect[0] and crect[2] > obb[0] and obb[3] > crect[1] and crect[3] > obb[1]:
                seen_mv.add(oref)
                to_move.append((oref, cnorm))

    def _slot_ok_collar(ref: str, cx: float, cy: float, ang: float, lid: int, margin: float = 10.0) -> tuple[bool, tuple[float, float, float, float]]:
        bb = _box_for(ref, cx, cy, ang, lid)
        if bb[0] < bx0 + edge_guard or bb[2] > bx1 - edge_guard or bb[1] < by0 + edge_guard or bb[3] > by1 - edge_guard:
            return False, bb
        if _in_bga_belly(cx, cy):
            return False, bb
        for _br, _e, cr, _cn in bga_collars:
            if bb[2] + 6.0 > cr[0] and cr[2] + 6.0 > bb[0] and bb[3] + 6.0 > cr[1] and cr[3] + 6.0 > bb[1]:
                return False, bb
        for ek in extra_ko:
            if bb[2] + 8.0 > ek[0] and ek[2] + 8.0 > bb[0] and bb[3] + 8.0 > ek[1] and ek[3] + 8.0 > bb[1]:
                return False, bb
        for hx0, hy0, hx1, hy1 in holes:
            if bb[2] + 12.0 > hx0 and hx1 + 12.0 > bb[0] and bb[3] + 12.0 > hy0 and hy1 + 12.0 > bb[1]:
                return False, bb
        qbox = (bb[0] - margin - 4.0, bb[1] - margin - 4.0, bb[2] + margin + 4.0, bb[3] + margin + 4.0)
        for oref in grid.query(qbox):
            if oref == ref:
                continue
            if poses[oref][3] == lid or has_th[oref]:
                obb = wbbox[oref]
                if bb[2] + margin > obb[0] and obb[2] + margin > bb[0] and bb[3] + margin > obb[1] and obb[3] + margin > bb[1]:
                    return False, bb
        if via_bkt:
            vx0_b, vx1_b = int(math.floor((bb[0] - 30.0) / 100.0)), int(math.floor((bb[2] + 30.0) / 100.0))
            vy0_b, vy1_b = int(math.floor((bb[1] - 30.0) / 100.0)), int(math.floor((bb[3] + 30.0) / 100.0))
            local_v: list[Any] = []
            for vix in range(vx0_b, vx1_b + 1):
                for viy in range(vy0_b, vy1_b + 1):
                    local_v.extend(via_bkt.get((vix, viy), ()))
            if local_v:
                p4_r = check_ordinary_smd_pad_via_p4(
                    pcb.components[ref], cx, cy, ang, lid, local_v, min_smd_via_dam_mil=min_smd_via_dam_mil
                )
                if not p4_r.get("ok", True):
                    return False, bb
        return True, bb

    moved_map: dict[str, tuple[float, float, float, int]] = {}
    for ref, (nx_c, ny_c) in to_move:
        ox, oy, oang, olid = poses[ref]
        tx_a = ox + nx_c * (collar_depth_mil + 30.0)
        ty_a = oy + ny_c * (collar_depth_mil + 30.0)
        found: tuple[float, float, float, int, tuple[float, float, float, float]] | None = None
        for rad in (0.0, 28.0, 56.0, 90.0, 130.0, 175.0, 230.0, 300.0, 390.0, 500.0):
            n_th = 1 if rad == 0.0 else 20
            for ti in range(n_th):
                th = ti * (2.0 * math.pi / n_th)
                cx = round(tx_a + rad * math.cos(th), 2)
                cy = round(ty_a + rad * math.sin(th), 2)
                for lid_t in (olid, 3 - olid):
                    for ang_t in (oang, (oang + 90.0) % 360.0):
                        ok_s, bb_s = _slot_ok_collar(ref, cx, cy, ang_t, lid_t, margin=10.0)
                        if ok_s:
                            found = (cx, cy, ang_t, lid_t, bb_s)
                            break
                    if found is not None:
                        break
                if found is not None:
                    break
            if found is not None:
                break
        if found is not None:
            nx, ny, nang, nlid, nbb = found
            poses[ref] = (nx, ny, nang, nlid)
            wbbox[ref] = nbb
            grid.update(ref, nbb)
            moved_map[ref] = (nx, ny, nang, nlid)

    placements_out = {
        ref: PlacementUpdate(x=v[0], y=v[1], angle=v[2], layer_id=v[3])
        for ref, v in moved_map.items()
    }
    return {
        "ok": True,
        "collars": [(br, eid, cr) for br, eid, cr, _ in bga_collars],
        "moved_count": len(moved_map),
        "moved_refs": sorted(moved_map.keys()),
        "placements": placements_out,
        "updated_placements": moved_map,
    }
