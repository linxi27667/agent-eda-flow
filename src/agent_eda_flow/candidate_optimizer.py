"""W5 Multi-Candidate Layout/Routing Optimizer, Conflict Guards, Rollback & Same-Budget Benchmarks.

Core invariants:
  1. Hard constraints strictly dominate secondary metrics (lexicographic comparison, never weighted scores);
  2. Every candidate runs in an isolated directory and is re-read from disk before scoring;
  3. Local candidate patches cannot use bulk-clear flags or move locked anchors/nets;
  4. Stopping rules enforce max rounds, stall rounds, duplicate-geometry detection, and wall-clock budget;
  5. Pre-write drift check aborts overwrite if the main project changed while candidates were running.
"""

from __future__ import annotations

import json
import math
import re
import shutil
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .auto_layout import run_autonomous_layout
from .board_plan import load_board_plan
from .eprj3_parser import (
    ParsedPcb,
    active_copper_layers,
    is_copper_layer_id,
    load_project_docs,
    parse_pcb_from_docs,
)
from .evidence import digest, project_files, sha
from .pcb_audit import audit_pcb_file
from .pcb_writer import PcbPatch
from .signoff_engine import run_production_signoff
from .verdict import check, decide

VERIFICATION_PLAN_SCHEMA = "agent-eda-flow/verification-plan/v1"
GEOMETRY_FINGERPRINT_VERSION = "aef-pcb-geom-v2"
GEOMETRY_COORD_QUANT_MIL = 0.001  # 0.001 mil (0.0254 um), matching .epcb2 3-decimal precision; half-step threshold 0.0005 mil
GEOMETRY_ANGLE_QUANT_DEG = 0.01   # 0.01 deg normalized mod 360 deg into [0, 36000)
_COORD_SCALE = 1000.0
_ANGLE_SCALE = 100.0
COPPER_CONTACT_EPS_MIL = 0.05
_NC_NETS = {"NC", "N/C", "NO_CONNECT"}

DEFAULT_STRATEGIES: tuple[dict[str, Any], ...] = (
    {"id": "A_baseline", "grid_scale": 1.0, "seed_offset": 0, "with_ground_stitch": False},
    {"id": "B_critical_channels", "grid_scale": 0.8, "seed_offset": 1, "with_ground_stitch": False},
    {"id": "C_power_analog_loop", "grid_scale": 1.0, "seed_offset": 2, "with_ground_stitch": True},
    {"id": "D_dfm_assembly", "grid_scale": 0.8, "seed_offset": 3, "with_ground_stitch": True},
)


def _validate_finite_nonneg(val: Any, field: str, *, integer: bool = False) -> float | int:
    """Strictly require finite, non-negative numeric limits (reject strings, bools, NaN, inf)."""
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"Field '{field}' must be a finite number, got {val!r}.")
    fval = float(val)
    if not math.isfinite(fval) or fval < 0.0:
        raise ValueError(f"Field '{field}' must be finite and >= 0, got {val!r}.")
    if integer:
        if not isinstance(val, int):
            raise ValueError(f"Field '{field}' must be a non-negative integer, got {val!r}.")
        return int(val)
    return fval


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant '{token}' is not allowed in verification plan.")


def load_verification_plan(plan: dict[str, Any] | Path | str | None) -> dict[str, Any] | None:
    """Load and validate an independent `agent-eda-flow/verification-plan/v1` contract."""
    if plan is None:
        return None
    data = (
        json.loads(Path(plan).read_text(encoding="utf-8-sig"), parse_constant=_reject_json_constant)
        if isinstance(plan, (Path, str))
        else dict(plan)
    )
    if not isinstance(data, dict) or data.get("schema") != VERIFICATION_PLAN_SCHEMA:
        raise ValueError(f"Expected verification plan schema '{VERIFICATION_PLAN_SCHEMA}'.")
    if not str(data.get("source") or "").strip():
        raise ValueError("Verification plan requires a non-empty 'source'.")
    immutable = data.get("immutable") or {}
    if not isinstance(immutable, dict):
        raise ValueError("'immutable' must be an object.")
    paths = data.get("paths") or []
    if not isinstance(paths, list):
        raise ValueError("'paths' must be a list.")
    for pspec in paths:
        if not isinstance(pspec, dict) or not str(pspec.get("net") or "").strip():
            raise ValueError("Each path entry requires a non-empty 'net'.")
        if pspec.get("max_length_mil") is not None:
            _validate_finite_nonneg(pspec["max_length_mil"], "paths[].max_length_mil")
        if pspec.get("max_vias") is not None:
            _validate_finite_nonneg(pspec["max_vias"], "paths[].max_vias", integer=True)
    loops = data.get("power_loops") or []
    if not isinstance(loops, list):
        raise ValueError("'power_loops' must be a list.")
    for lspec in loops:
        if not isinstance(lspec, dict):
            raise ValueError("Each power_loops entry must be an object.")
        if lspec.get("max_distance_mil") is not None:
            _validate_finite_nonneg(lspec["max_distance_mil"], "power_loops[].max_distance_mil")
    budget = data.get("budget") or {}
    if not isinstance(budget, dict):
        raise ValueError("'budget' must be an object.")
    max_rounds = int(_validate_finite_nonneg(budget.get("max_rounds", 3), "budget.max_rounds", integer=True))
    stall_rounds = int(_validate_finite_nonneg(budget.get("stall_rounds", 2), "budget.stall_rounds", integer=True))
    max_wall = float(_validate_finite_nonneg(budget.get("max_wall_seconds", 120.0), "budget.max_wall_seconds"))
    if max_wall <= 0.0:
        raise ValueError("budget.max_wall_seconds must be > 0.")
    max_workers = int(_validate_finite_nonneg(budget.get("max_workers", 1), "budget.max_workers", integer=True))
    return {
        "schema": VERIFICATION_PLAN_SCHEMA,
        "source": str(data["source"]).strip(),
        "immutable": {
            "locked_refs": sorted({str(r) for r in (immutable.get("locked_refs") or [])}),
            "locked_nets": sorted({str(n) for n in (immutable.get("locked_nets") or [])}),
            "required_connected_nets": sorted({str(n) for n in (immutable.get("required_connected_nets") or [])}),
            "preserve_outline": bool(immutable.get("preserve_outline", True)),
        },
        "paths": paths,
        "power_loops": loops,
        "layers": data.get("layers") or {},
        "budget": {
            "max_rounds": max_rounds,
            "stall_rounds": max(1, stall_rounds),
            "max_wall_seconds": max_wall,
            "max_workers": max(1, max_workers),
        },
    }


def classify_remediation(
    findings: list[dict[str, Any]],
    *,
    context: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Map verification findings into evidence-based 6-tier repair domains without relaxing upstream rules.

    Delegates to R4 `failure_diagnosis._classify_single_item` in input order so missing tools,
    invalid specs, missing loads, model errors, export-only gaps, and unknown causes NEVER
    misclassify into `circuit_reselect` or trigger auto-write.
    """
    from .failure_diagnosis import _classify_single_item

    actions = [_classify_single_item(f, context=context) for f in findings]
    if any(a["priority_rank"] <= 4 for a in actions):
        for a in actions:
            if a["priority_rank"] > 4:
                a["allow_auto_write"] = False
    return actions


def _seg_edge_intersect_params(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    ax: float,
    ay: float,
    bx: float,
    by: float,
) -> list[float]:
    """Return parametric intersection position(s) t in [0, 1] of segment (x1,y1)-(x2,y2) against edge (ax,ay)-(bx,by)."""
    rx, ry = x2 - x1, y2 - y1
    sx, sy = bx - ax, by - ay
    denom = rx * sy - ry * sx
    qpx, qpy = ax - x1, ay - y1
    if abs(denom) > 1e-12:
        t = (qpx * sy - qpy * sx) / denom
        u = (qpx * ry - qpy * rx) / denom
        if -1e-9 <= t <= 1.0 + 1e-9 and -1e-9 <= u <= 1.0 + 1e-9:
            return [max(0.0, min(1.0, t))]
        return []
    # Collinear overlap check
    if abs(qpx * ry - qpy * rx) > 1e-7:
        return []
    r2 = rx * rx + ry * ry
    if r2 <= 1e-12:
        return []
    ta = ((ax - x1) * rx + (ay - y1) * ry) / r2
    tb = ((bx - x1) * rx + (by - y1) * ry) / r2
    out = []
    for t in (ta, tb):
        if 0.0 <= t <= 1.0:
            out.append(t)
    return out


def _segment_intersects_polygon(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    polygon: list[tuple[float, float]],
    *,
    margin: float = 0.0,
) -> bool:
    """Exact 2D segment-vs-polygon collision (catches tracks whose endpoints AND midpoint are all outside)."""
    if len(polygon) < 3:
        return False
    if _pt_in_or_on_polygon(x1, y1, polygon, eps=margin) or _pt_in_or_on_polygon(x2, y2, polygon, eps=margin):
        return True
    n = len(polygon)
    for i in range(n):
        ax, ay = polygon[i]
        bx, by = polygon[(i + 1) % n]
        if _seg_seg_dist(x1, y1, x2, y2, ax, ay, bx, by) <= margin + 1e-6:
            return True
    return False


def _segment_inside_polygon(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    polygon: list[tuple[float, float]],
    *,
    eps: float = 1e-4,
) -> bool:
    """Exact check that an entire segment stays inside/on an arbitrary (possibly concave) polygon."""
    if len(polygon) < 3:
        return True
    if not (_pt_in_or_on_polygon(x1, y1, polygon, eps=eps) and _pt_in_or_on_polygon(x2, y2, polygon, eps=eps)):
        return False
    ts = [0.0, 1.0]
    n = len(polygon)
    for i in range(n):
        ax, ay = polygon[i]
        bx, by = polygon[(i + 1) % n]
        ts.extend(_seg_edge_intersect_params(x1, y1, x2, y2, ax, ay, bx, by))
    ts.sort()
    for i in range(len(ts) - 1):
        if ts[i + 1] - ts[i] <= 1e-9:
            continue
        tm = 0.5 * (ts[i] + ts[i + 1])
        mx = x1 + tm * (x2 - x1)
        my = y1 + tm * (y2 - y1)
        if not _pt_in_or_on_polygon(mx, my, polygon, eps=eps):
            return False
    return True


def _segment_covered_by_pours(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    pour_polygons: list[list[tuple[float, float]]],
    *,
    eps: float = 1e-4,
) -> bool:
    """Exact check that a trace does not cross a split/void gap in its adjacent reference-plane pours."""
    valid_polys = [p for p in pour_polygons if len(p) >= 3]
    if not valid_polys:
        return True
    ts = [0.0, 1.0]
    for poly in valid_polys:
        n = len(poly)
        for i in range(n):
            ax, ay = poly[i]
            bx, by = poly[(i + 1) % n]
            ts.extend(_seg_edge_intersect_params(x1, y1, x2, y2, ax, ay, bx, by))
    ts.sort()
    for i in range(len(ts) - 1):
        if ts[i + 1] - ts[i] <= 1e-9:
            continue
        tm = 0.5 * (ts[i] + ts[i + 1])
        mx = x1 + tm * (x2 - x1)
        my = y1 + tm * (y2 - y1)
        if not any(_pt_in_or_on_polygon(mx, my, poly, eps=eps) for poly in valid_polys):
            return False
    return True


def guard_local_patch(
    patch: PcbPatch,
    *,
    locked_refs: set[str] | list[str] | tuple[str, ...] = (),
    locked_nets: set[str] | list[str] | tuple[str, ...] = (),
    allowed_nets: set[str] | list[str] | tuple[str, ...] | None = None,
    local_bounds_mil: tuple[float, float, float, float] | None = None,
    strict_trace_only: bool = False,
    baseline_pcb: ParsedPcb | None = None,
    expected_pcb_uuid: str | None = None,
    reference_plane_map: dict[int, int] | None = None,
    allowed_routing_layers: set[int] | list[int] | tuple[int, ...] | None = None,
    forbidden_plane_layers: set[int] | list[int] | tuple[int, ...] | None = None,
) -> dict[str, Any]:
    """Enforce W5/R3 conflict protection on local candidate patches before any disk write."""
    violations: list[dict[str, Any]] = []
    bulk_flags = (
        "clear_existing_tracks",
        "clear_existing_vias",
        "clear_existing_regions",
        "clear_existing_cutouts",
        "clear_existing_pours",
    )
    for flag in bulk_flags:
        if getattr(patch, flag, False):
            violations.append(
                {
                    "code": "PATCH_BULK_CLEAR_FORBIDDEN",
                    "field": flag,
                    "message": f"Local candidate patch must not enable bulk-clear switch '{flag}'.",
                }
            )

    if strict_trace_only:
        if patch.placements:
            violations.append({"code": "PATCH_OUTSIDE_WHITELIST", "field": "placements", "message": "v1 local trace repair forbids moving components."})
        if patch.vias:
            violations.append({"code": "PATCH_OUTSIDE_WHITELIST", "field": "vias", "message": "v1 local trace repair forbids adding/modifying vias."})
        if patch.regions:
            violations.append({"code": "PATCH_OUTSIDE_WHITELIST", "field": "regions", "message": "v1 local trace repair forbids modifying keepout regions."})
        if patch.cutouts:
            violations.append({"code": "PATCH_OUTSIDE_WHITELIST", "field": "cutouts", "message": "v1 local trace repair forbids modifying board cutouts."})
        if patch.pours:
            violations.append({"code": "PATCH_OUTSIDE_WHITELIST", "field": "pours", "message": "v1 local trace repair forbids modifying copper pours."})
        if patch.component_metadata_parents:
            violations.append({"code": "PATCH_OUTSIDE_WHITELIST", "field": "component_metadata_parents", "message": "v1 local trace repair forbids metadata reparenting."})
        if not patch.tracks:
            violations.append({"code": "PATCH_EMPTY_TRACKS", "field": "tracks", "message": "v1 local trace repair requires at least one TrackSpec."})

    locked_ref_set = set(locked_refs)
    for ref in sorted(patch.placements):
        if ref in locked_ref_set:
            violations.append(
                {
                    "code": "PATCH_LOCKED_REF_DRIFT",
                    "ref": ref,
                    "message": f"Candidate patch attempted to move locked component '{ref}'.",
                }
            )

    locked_net_set = set(locked_nets)
    touched_locked_nets = sorted(
        {t.net for t in patch.tracks if t.net in locked_net_set}
        | {v.net for v in patch.vias if v.net in locked_net_set}
        | {p.net for p in patch.pours if p.net in locked_net_set}
    )
    for net in touched_locked_nets:
        violations.append(
            {
                "code": "PATCH_LOCKED_NET_MUTATION",
                "net": net,
                "message": f"Candidate patch attempted to alter locked net '{net}'.",
            }
        )

    if patch.board_size_mil is not None:
        violations.append(
            {
                "code": "PATCH_OUTLINE_MUTATION",
                "message": "Local candidate patch must not resize frozen board outline.",
            }
        )

    if allowed_nets is not None:
        allowed_set = set(allowed_nets)
        for tr in patch.tracks:
            if tr.net not in allowed_set:
                violations.append(
                    {
                        "code": "PATCH_DISALLOWED_NET",
                        "net": tr.net,
                        "message": f"Local patch track net '{tr.net}' is not in allowed repair nets {sorted(allowed_set)}.",
                    }
                )

    if allowed_routing_layers is not None:
        allow_l_set = {int(lid) for lid in allowed_routing_layers}
        for tr in patch.tracks:
            if int(tr.layer_id) not in allow_l_set:
                violations.append(
                    {
                        "code": "PATCH_DISALLOWED_LAYER",
                        "net": tr.net,
                        "layer_id": int(tr.layer_id),
                        "allowed_layers": sorted(allow_l_set),
                        "message": f"Local patch track on '{tr.net}' targets disallowed layer {tr.layer_id}; allowed={sorted(allow_l_set)}.",
                    }
                )

    if forbidden_plane_layers is not None:
        forbid_l_set = {int(lid) for lid in forbidden_plane_layers}
        for tr in patch.tracks:
            if int(tr.layer_id) in forbid_l_set:
                violations.append(
                    {
                        "code": "PATCH_PLANE_LAYER_CONFLICT",
                        "net": tr.net,
                        "layer_id": int(tr.layer_id),
                        "plane_layers": sorted(forbid_l_set),
                        "message": f"Local patch track on '{tr.net}' targets declared plane layer {tr.layer_id}.",
                    }
                )

    if local_bounds_mil is not None:
        bx1, by1, bx2, by2 = local_bounds_mil
        for tr in patch.tracks:
            if not (
                bx1 - 1e-6 <= tr.x1 <= bx2 + 1e-6
                and bx1 - 1e-6 <= tr.x2 <= bx2 + 1e-6
                and by1 - 1e-6 <= tr.y1 <= by2 + 1e-6
                and by1 - 1e-6 <= tr.y2 <= by2 + 1e-6
            ):
                violations.append(
                    {
                        "code": "PATCH_OUTSIDE_LOCAL_BOUNDS",
                        "net": tr.net,
                        "bounds_mil": list(local_bounds_mil),
                        "message": f"Track on '{tr.net}' ({tr.x1},{tr.y1})->({tr.x2},{tr.y2}) exceeds local repair bounds.",
                    }
                )

    if baseline_pcb is not None:
        if expected_pcb_uuid and baseline_pcb.uuid != expected_pcb_uuid:
            violations.append(
                {
                    "code": "PATCH_TARGET_PCB_MISMATCH",
                    "expected_uuid": expected_pcb_uuid,
                    "actual_uuid": baseline_pcb.uuid,
                    "message": f"Target PCB UUID '{baseline_pcb.uuid}' does not match expected '{expected_pcb_uuid}'.",
                }
            )
        active_cu = set(active_copper_layers(baseline_pcb))
        inner_cu = sorted(lid for lid in active_cu if 15 <= lid <= 46)
        eff_ref_map: dict[int, int] = dict(reference_plane_map or {})
        if not eff_ref_map and inner_cu:
            eff_ref_map[1] = inner_cu[0]
            eff_ref_map[2] = inner_cu[-1]
        pours_by_layer: dict[int, list[list[tuple[float, float]]]] = {}
        for pr in baseline_pcb.pours:
            if len(pr.polygon) >= 3:
                pours_by_layer.setdefault(int(pr.layer_id), []).append(pr.polygon)
        cutout_polys: list[list[tuple[float, float]]] = []
        for c in baseline_pcb.cutouts:
            if isinstance(c, (list, tuple)) and len(c) == 4 and all(isinstance(v, (int, float)) for v in c):
                cx1, cy1, cx2, cy2 = float(c[0]), float(c[1]), float(c[2]), float(c[3])
                cutout_polys.append([(cx1, cy1), (cx2, cy1), (cx2, cy2), (cx1, cy2)])
            elif isinstance(c, (list, tuple)) and len(c) >= 3 and isinstance(c[0], (list, tuple)):
                cutout_polys.append([(float(pt[0]), float(pt[1])) for pt in c])

        obx1, oby1, obx2, oby2 = baseline_pcb.board_bbox
        outline_poly = list(baseline_pcb.board_outline) if len(baseline_pcb.board_outline) >= 3 else []
        for tr in patch.tracks:
            if not all(math.isfinite(v) for v in (tr.x1, tr.y1, tr.x2, tr.y2, tr.width)) or tr.width <= 0.0:
                violations.append({"code": "PATCH_INVALID_TRACK_GEOMETRY", "net": tr.net, "message": "Track has non-finite coords or non-positive width."})
                continue
            if tr.layer_id not in active_cu:
                violations.append(
                    {
                        "code": "PATCH_INVALID_LAYER",
                        "net": tr.net,
                        "layer_id": tr.layer_id,
                        "message": f"Track layer {tr.layer_id} is not an active copper layer {sorted(active_cu)}.",
                    }
                )
            if outline_poly:
                if not _segment_inside_polygon(tr.x1, tr.y1, tr.x2, tr.y2, outline_poly):
                    violations.append(
                        {
                            "code": "PATCH_OUTSIDE_BOARD_OUTLINE",
                            "net": tr.net,
                            "message": f"Track on '{tr.net}' exits the board outline polygon (including non-rectangular notch).",
                        }
                    )
            elif obx2 > obx1 and oby2 > oby1:
                if not (obx1 <= tr.x1 <= obx2 and obx1 <= tr.x2 <= obx2 and oby1 <= tr.y1 <= oby2 and oby1 <= tr.y2 <= oby2):
                    violations.append(
                        {
                            "code": "PATCH_OUTSIDE_BOARD_OUTLINE",
                            "net": tr.net,
                            "message": f"Track on '{tr.net}' extends outside board bounding box.",
                        }
                    )
            half_w = tr.width / 2.0
            for reg in baseline_pcb.regions:
                if reg.layer_id not in (tr.layer_id, 0, 12) or len(reg.polygon) < 3:
                    continue
                prohib = {str(p).upper() for p in reg.prohibit_types}
                if prohib and not (prohib & {"TRACK", "ROUTING", "ALL", "COPPER", "WIRE"}):
                    continue
                if _segment_intersects_polygon(tr.x1, tr.y1, tr.x2, tr.y2, reg.polygon, margin=half_w):
                    violations.append(
                        {
                            "code": "PATCH_KEEPOUT_VIOLATION",
                            "net": tr.net,
                            "region": reg.name or reg.region_id,
                            "layer_id": tr.layer_id,
                            "message": f"Track on '{tr.net}' intersects keepout region '{reg.name or reg.region_id}' on layer {tr.layer_id}.",
                        }
                    )
            for c_idx, cpoly in enumerate(cutout_polys):
                if _segment_intersects_polygon(tr.x1, tr.y1, tr.x2, tr.y2, cpoly, margin=half_w):
                    violations.append(
                        {
                            "code": "PATCH_BOARD_CUTOUT_VIOLATION",
                            "net": tr.net,
                            "cutout_index": c_idx,
                            "layer_id": tr.layer_id,
                            "message": f"Track on '{tr.net}' intersects board cutout/milled slot #{c_idx}.",
                        }
                    )
            ref_lid = eff_ref_map.get(int(tr.layer_id))
            if ref_lid is not None and ref_lid in pours_by_layer:
                if not _segment_covered_by_pours(tr.x1, tr.y1, tr.x2, tr.y2, pours_by_layer[ref_lid]):
                    violations.append(
                        {
                            "code": "PATCH_REFERENCE_PLANE_VIOLATION",
                            "net": tr.net,
                            "layer_id": tr.layer_id,
                            "reference_layer_id": ref_lid,
                            "message": f"Track on '{tr.net}' (layer {tr.layer_id}) crosses a split/void in adjacent reference plane layer {ref_lid}.",
                        }
                    )

    return {"allowed": not violations, "violations": violations}


def _quantize_mil(val: Any) -> int | None:
    """Quantize a mil coordinate to integer thousandths of a mil (0.001 mil, round half away from zero)."""
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    fval = float(val)
    if not math.isfinite(fval):
        return None
    mag = int(math.floor(abs(fval) * _COORD_SCALE + 0.5))
    if mag == 0:
        return 0
    return -mag if fval < 0.0 else mag


def _quantize_angle_deg(val: Any) -> int | None:
    """Quantize an angle in degrees mod 360 to 0.01-deg integer steps in [0, 36000)."""
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    fval = float(val)
    if not math.isfinite(fval):
        return None
    norm = fval % 360.0
    return int(math.floor(norm * _ANGLE_SCALE + 0.5)) % 36000


def _orient_int(ax: int, ay: int, bx: int, by: int, cx: int, cy: int) -> int:
    return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)


def _on_seg_int(px: int, py: int, ax: int, ay: int, bx: int, by: int) -> bool:
    return min(ax, bx) <= px <= max(ax, bx) and min(ay, by) <= py <= max(ay, by)


def _segments_intersect_int(
    a: tuple[int, int],
    b: tuple[int, int],
    c: tuple[int, int],
    d: tuple[int, int],
) -> bool:
    """Exact integer 2D closed-segment intersection test."""
    o1 = _orient_int(a[0], a[1], b[0], b[1], c[0], c[1])
    o2 = _orient_int(a[0], a[1], b[0], b[1], d[0], d[1])
    o3 = _orient_int(c[0], c[1], d[0], d[1], a[0], a[1])
    o4 = _orient_int(c[0], c[1], d[0], d[1], b[0], b[1])
    if (o1 > 0 and o2 < 0 or o1 < 0 and o2 > 0) and (o3 > 0 and o4 < 0 or o3 < 0 and o4 > 0):
        return True
    if o1 == 0 and _on_seg_int(c[0], c[1], a[0], a[1], b[0], b[1]):
        return True
    if o2 == 0 and _on_seg_int(d[0], d[1], a[0], a[1], b[0], b[1]):
        return True
    if o3 == 0 and _on_seg_int(a[0], a[1], c[0], c[1], d[0], d[1]):
        return True
    if o4 == 0 and _on_seg_int(b[0], b[1], c[0], c[1], d[0], d[1]):
        return True
    return False


def _ring_has_self_intersection(ring: list[tuple[int, int]]) -> bool:
    """Return True if a simple-ring vertex sequence has crossing edges or 180-deg fold-back overlaps."""
    n = len(ring)
    if n < 3:
        return False
    # Check adjacent edges folding directly back onto each other (0-area spike)
    for i in range(n):
        prev_pt = ring[(i - 1) % n]
        cur_pt = ring[i]
        next_pt = ring[(i + 1) % n]
        if _orient_int(prev_pt[0], prev_pt[1], cur_pt[0], cur_pt[1], next_pt[0], next_pt[1]) == 0:
            v1x, v1y = cur_pt[0] - prev_pt[0], cur_pt[1] - prev_pt[1]
            v2x, v2y = next_pt[0] - cur_pt[0], next_pt[1] - cur_pt[1]
            if v1x * v2x + v1y * v2y < 0:
                return True
    if n < 4:
        return False
    for i in range(n):
        a, b = ring[i], ring[(i + 1) % n]
        for j in range(i + 2, n):
            if i == 0 and j == n - 1:
                continue  # adjacent closing edge
            c, d = ring[j], ring[(j + 1) % n]
            if _segments_intersect_int(a, b, c, d):
                return True
    return False


def _canonicalize_ring(
    points: list[tuple[float, float]],
) -> tuple[tuple[tuple[int, int], ...] | None, str | None]:
    """Canonicalize a single closed polygon ring under cyclic origin rotation & CW/CCW reversal.

    Removes consecutive duplicates and explicit closing vertex, preserves exact cyclic edge
    adjacency (never globally sorting the vertex set), and validates non-degenerate simple topology.
    """
    if not points:
        return None, "EMPTY_RING"
    quant: list[tuple[int, int]] = []
    for pt in points:
        if not isinstance(pt, (tuple, list)) or len(pt) < 2:
            return None, "MALFORMED_POINT"
        qx = _quantize_mil(pt[0])
        qy = _quantize_mil(pt[1])
        if qx is None or qy is None:
            return None, "NON_FINITE_COORD"
        qp = (qx, qy)
        if not quant or quant[-1] != qp:
            quant.append(qp)
    while len(quant) > 1 and quant[-1] == quant[0]:
        quant.pop()
    if len(quant) < 3:
        return None, "DEGENERATE_RING_LT3"

    # Dihedral canonicalization over all cyclic shifts of forward & reversed sequences
    min_pt = min(quant)
    rev = list(reversed(quant))
    cands = [tuple(quant[i:] + quant[:i]) for i, pt in enumerate(quant) if pt == min_pt]
    cands.extend(tuple(rev[i:] + rev[:i]) for i, pt in enumerate(rev) if pt == min_pt)
    canon = min(cands)

    if len(set(quant)) < len(quant):
        return canon, "SELF_TOUCHING_RING"

    area2 = 0
    n = len(quant)
    for i in range(n):
        x1, y1 = quant[i]
        x2, y2 = quant[(i + 1) % n]
        area2 += x1 * y2 - x2 * y1
    if area2 == 0:
        return canon, "ZERO_AREA_RING"

    if _ring_has_self_intersection(quant):
        return canon, "SELF_INTERSECTING_RING"

    return canon, None


def _canonicalize_copper_subset(
    pcb: ParsedPcb,
    *,
    net_filter: str | None = None,
) -> dict[str, Any]:
    """Shared canonical geometry representation for tracks, vias, and copper pours.

    Used by BOTH `_pcb_geometry_fingerprint` (full board) and `_net_copper_signature` (locked nets)
    so precision, endpoint sorting, via span/ring metadata, pour ring canonicalization, duplicate
    object multiplicity, and unsupported-geometry disclosure are strictly identical.
    """
    unsupported_items: list[dict[str, Any]] = []
    tracks_out: list[list[Any]] = []
    vias_out: list[list[Any]] = []
    pours_out: list[list[Any]] = []

    # 1. Tracks: sort the two full (x, y) endpoint pairs, keep net, layer, and width.
    for t in pcb.tracks:
        tnet = (t.net or "").strip()
        if net_filter is not None and tnet != net_filter:
            continue
        qx1, qy1 = _quantize_mil(t.x1), _quantize_mil(t.y1)
        qx2, qy2 = _quantize_mil(t.x2), _quantize_mil(t.y2)
        qw = _quantize_mil(t.width)
        lid = int(t.layer_id)
        if None in (qx1, qy1, qx2, qy2, qw) or (qw is not None and qw <= 0) or not is_copper_layer_id(lid):
            unsupported_items.append(
                {
                    "code": "GEOMETRY_CORRUPT_TRACK",
                    "object_type": "track",
                    "id": t.track_id,
                    "net": tnet,
                    "layer_id": lid,
                    "message": f"Track '{t.track_id}' on '{tnet}' has invalid coordinates, width, or non-copper layer {lid}.",
                }
            )
            tracks_out.append([tnet, lid, [qx1, qy1], [qx2, qy2], qw, "CORRUPT"])
            continue
        assert qx1 is not None and qy1 is not None and qx2 is not None and qy2 is not None and qw is not None
        p1, p2 = (qx1, qy1), (qx2, qy2)
        if p2 < p1:
            p1, p2 = p2, p1
        tracks_out.append([tnet, lid, [p1[0], p1[1]], [p2[0], p2[1]], qw])

    # 2. Vias: keep position, outer/hole diameters, and provable layer span; disclose unsupported ring/span.
    for v in pcb.vias:
        vnet = (v.net or "").strip()
        if net_filter is not None and vnet != net_filter:
            continue
        qx, qy = _quantize_mil(v.x), _quantize_mil(v.y)
        qvd, qhd = _quantize_mil(v.via_d), _quantize_mil(v.hole_d)
        vtype = str(getattr(v, "via_type", "NORMAL") or "NORMAL").strip().upper() or "NORMAL"
        s_lid = getattr(v, "start_layer_id", None)
        e_lid = getattr(v, "end_layer_id", None)
        unused_inner = sorted(int(x) for x in (getattr(v, "unused_inner_layers", ()) or ()))
        raw_unsup = getattr(v, "unsupported_reason", None)

        reasons: list[str] = []
        if raw_unsup:
            reasons.extend(str(raw_unsup).split(";"))
        if vtype not in {"NORMAL", "THROUGH"}:
            reasons.append(f"UNSUPPORTED_VIA_TYPE:{vtype}")
        if s_lid is not None or e_lid is not None:
            reasons.append(f"UNSUPPORTED_VIA_LAYER_SPAN:{s_lid}->{e_lid}")
        if unused_inner:
            reasons.append(f"UNSUPPORTED_VIA_UNUSED_INNER_LAYERS:{unused_inner}")
        if None in (qx, qy, qvd, qhd) or (qhd is not None and qhd <= 0) or (qvd is not None and qvd <= 0) or (
            qhd is not None and qvd is not None and qhd > qvd
        ):
            reasons.append("INVALID_VIA_RING_DIMENSIONS")

        dedup_reasons = list(dict.fromkeys(r for r in reasons if r))
        if dedup_reasons:
            is_span = any("SPAN" in r or "TYPE" in r or "LAYER" in r for r in dedup_reasons)
            unsupported_items.append(
                {
                    "code": "GEOMETRY_UNSUPPORTED_VIA_SPAN" if is_span else "GEOMETRY_UNSUPPORTED_VIA_RING",
                    "object_type": "via",
                    "id": v.via_id,
                    "net": vnet,
                    "via_type": vtype,
                    "start_layer_id": s_lid,
                    "end_layer_id": e_lid,
                    "unused_inner_layers": unused_inner,
                    "reasons": dedup_reasons,
                    "message": f"Via '{v.via_id}' on '{vnet}' has unsupported span/ring geometry: {dedup_reasons}.",
                }
            )
            span_repr: Any = ["UNSUPPORTED", vtype, s_lid, e_lid, unused_inner, dedup_reasons]
        else:
            span_repr = ["THROUGH", "ALL_COPPER"]

        vias_out.append([vnet, qx, qy, qvd, qhd, span_repr])

    # 3. Copper pours: compare by net, layer, and canonical single-ring boundary (never by name or vertex count).
    for pr in pcb.pours:
        pnet = (pr.net or "").strip()
        if net_filter is not None and pnet != net_filter:
            continue
        lid = int(pr.layer_id)
        ring_cnt = int(getattr(pr, "raw_ring_count", 1))
        utoks = list(getattr(pr, "unsupported_tokens", ()) or ())
        canon_ring, ring_err = _canonicalize_ring(pr.polygon)
        layer_bad = not is_copper_layer_id(lid)

        pour_issues: list[str] = []
        if layer_bad:
            pour_issues.append(f"NON_COPPER_LAYER:{lid}")
        if ring_cnt != 1 and "MULTI_RING" not in utoks:
            pour_issues.append(f"RING_COUNT:{ring_cnt}")
        pour_issues.extend(utoks)
        if ring_err:
            pour_issues.append(ring_err)
        dedup_pissues = list(dict.fromkeys(pour_issues))

        if dedup_pissues:
            is_unsup = bool(utoks) or ring_cnt > 1
            unsupported_items.append(
                {
                    "code": "GEOMETRY_UNSUPPORTED_POUR_CONTOUR" if is_unsup else "GEOMETRY_CORRUPT_POUR_CONTOUR",
                    "object_type": "pour",
                    "id": pr.pour_id,
                    "net": pnet,
                    "layer_id": lid,
                    "raw_ring_count": ring_cnt,
                    "unsupported_tokens": utoks,
                    "ring_error": ring_err,
                    "reasons": dedup_pissues,
                    "message": f"Pour '{pr.pour_id}' on '{pnet}' layer {lid} has unsupported or corrupt contour: {dedup_pissues}.",
                }
            )
        ring_repr = [[x, y] for x, y in canon_ring] if canon_ring is not None else None
        pours_out.append([pnet, lid, ring_repr, ring_cnt, utoks, ring_err])

    tracks_out.sort(key=lambda item: json.dumps(item, separators=(",", ":")))
    vias_out.sort(key=lambda item: json.dumps(item, separators=(",", ":")))
    pours_out.sort(key=lambda item: json.dumps(item, separators=(",", ":")))
    return {
        "tracks": tracks_out,
        "vias": vias_out,
        "pours": pours_out,
        "unsupported_items": unsupported_items,
        "comparable": not unsupported_items,
    }


def describe_pcb_geometry(pcb: ParsedPcb) -> dict[str, Any]:
    """Compute versioned canonical PCB geometry payload, SHA-256 fingerprint, and unsupported-geometry disclosures."""
    unsupported_items: list[dict[str, Any]] = []

    # Board outline (canonical single ring; disclose unsupported tokens or corrupt contour)
    outline_utoks = list(getattr(pcb, "board_outline_unsupported", ()) or ())
    outline_ring, outline_err = _canonicalize_ring(pcb.board_outline) if pcb.board_outline else (None, None)
    outline_issues = list(dict.fromkeys([*outline_utoks, *([outline_err] if outline_err else [])]))
    if outline_issues:
        unsupported_items.append(
            {
                "code": "GEOMETRY_UNSUPPORTED_OUTLINE" if outline_utoks else "GEOMETRY_CORRUPT_OUTLINE",
                "object_type": "outline",
                "net": None,
                "unsupported_tokens": outline_utoks,
                "ring_error": outline_err,
                "reasons": outline_issues,
                "message": f"Board outline has unsupported or corrupt contour: {outline_issues}.",
            }
        )
    outline_repr = [[x, y] for x, y in outline_ring] if outline_ring is not None else None

    # Components (pose: ref, x, y, normalized angle, layer)
    comps_out: list[list[Any]] = []
    for ref in sorted(pcb.components):
        c = pcb.components[ref]
        qx, qy = _quantize_mil(c.x), _quantize_mil(c.y)
        qa = _quantize_angle_deg(c.angle)
        lid = int(c.layer_id)
        if None in (qx, qy, qa):
            unsupported_items.append(
                {
                    "code": "GEOMETRY_CORRUPT_COMPONENT_POSE",
                    "object_type": "component",
                    "id": ref,
                    "net": None,
                    "message": f"Component '{ref}' has non-finite pose ({c.x}, {c.y}, {c.angle}).",
                }
            )
        comps_out.append([ref, qx, qy, qa, lid])

    copper = _canonicalize_copper_subset(pcb, net_filter=None)
    unsupported_items.extend(copper["unsupported_items"])

    payload = {
        "version": GEOMETRY_FINGERPRINT_VERSION,
        "coord_quant_mil": GEOMETRY_COORD_QUANT_MIL,
        "angle_quant_deg": GEOMETRY_ANGLE_QUANT_DEG,
        "outline": {"ring": outline_repr, "issues": outline_issues},
        "components": comps_out,
        "tracks": copper["tracks"],
        "vias": copper["vias"],
        "pours": copper["pours"],
    }
    return {
        "version": GEOMETRY_FINGERPRINT_VERSION,
        "coord_quant_mil": GEOMETRY_COORD_QUANT_MIL,
        "angle_quant_deg": GEOMETRY_ANGLE_QUANT_DEG,
        "comparable": not unsupported_items,
        "unsupported_items": unsupported_items,
        "outline_issues": outline_issues,
        "payload": payload,
        "sha256": digest(payload),
    }


def _pcb_geometry_fingerprint(pcb: ParsedPcb) -> str:
    return describe_pcb_geometry(pcb)["sha256"]


def _pad_net_set(pcb: ParsedPcb) -> set[tuple[str, str, str]]:
    return {(ref, str(p.num), (p.net or "").strip()) for ref, c in pcb.components.items() for p in c.pads}


def _net_copper_signature(pcb: ParsedPcb, net: str) -> dict[str, Any]:
    """Canonical copper signature (tracks + vias + pours) for one net, sharing full-board normalization."""
    sub = _canonicalize_copper_subset(pcb, net_filter=net)
    payload = {
        "version": GEOMETRY_FINGERPRINT_VERSION,
        "coord_quant_mil": GEOMETRY_COORD_QUANT_MIL,
        "net": net,
        "tracks": sub["tracks"],
        "vias": sub["vias"],
        "pours": sub["pours"],
    }
    return {
        "version": GEOMETRY_FINGERPRINT_VERSION,
        "net": net,
        "comparable": sub["comparable"],
        "unsupported_items": sub["unsupported_items"],
        "tracks": sub["tracks"],
        "vias": sub["vias"],
        "pours": sub["pours"],
        "sha256": digest(payload),
    }


def _required_nets_from_pcb(pcb: ParsedPcb, explicit: list[str] | None = None) -> set[str]:
    if explicit:
        return set(explicit)
    counts: dict[str, int] = {}
    for comp in pcb.components.values():
        for p in comp.pads:
            net = (p.net or "").strip()
            if net and net.upper() not in {"NC", "N/C", "NO_CONNECT"}:
                counts[net] = counts.get(net, 0) + 1
    return {net for net, cnt in counts.items() if cnt >= 2}


def _pt_seg_dist(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    dx, dy = x2 - x1, y2 - y1
    l2 = dx * dx + dy * dy
    if l2 <= 1e-12:
        return math.hypot(px - x1, py - y1)
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / l2))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def _seg_seg_dist(
    ax1: float,
    ay1: float,
    ax2: float,
    ay2: float,
    bx1: float,
    by1: float,
    bx2: float,
    by2: float,
) -> float:
    """Exact 2D Euclidean distance between two line segments (handles endpoints, T-taps, and X-crossings)."""
    def _orient(px: float, py: float, qx: float, qy: float, rx: float, ry: float) -> float:
        return (qx - px) * (ry - py) - (qy - py) * (rx - px)

    def _on_seg(px: float, py: float, qx: float, qy: float, rx: float, ry: float) -> bool:
        return min(px, rx) - 1e-9 <= qx <= max(px, rx) + 1e-9 and min(py, ry) - 1e-9 <= qy <= max(py, ry) + 1e-9

    o1 = _orient(ax1, ay1, ax2, ay2, bx1, by1)
    o2 = _orient(ax1, ay1, ax2, ay2, bx2, by2)
    o3 = _orient(bx1, by1, bx2, by2, ax1, ay1)
    o4 = _orient(bx1, by1, bx2, by2, ax2, ay2)
    if (o1 > 0.0) != (o2 > 0.0) and (o3 > 0.0) != (o4 > 0.0):
        return 0.0
    if abs(o1) <= 1e-9 and _on_seg(ax1, ay1, bx1, by1, ax2, ay2):
        return 0.0
    if abs(o2) <= 1e-9 and _on_seg(ax1, ay1, bx2, by2, ax2, ay2):
        return 0.0
    if abs(o3) <= 1e-9 and _on_seg(bx1, by1, ax1, ay1, bx2, by2):
        return 0.0
    if abs(o4) <= 1e-9 and _on_seg(bx1, by1, ax2, ay2, bx2, by2):
        return 0.0
    return min(
        _pt_seg_dist(ax1, ay1, bx1, by1, bx2, by2),
        _pt_seg_dist(ax2, ay2, bx1, by1, bx2, by2),
        _pt_seg_dist(bx1, by1, ax1, ay1, ax2, ay2),
        _pt_seg_dist(bx2, by2, ax1, ay1, ax2, ay2),
    )


def _seg_rect_dist(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    rx1: float,
    ry1: float,
    rx2: float,
    ry2: float,
) -> float:
    if (rx1 <= x1 <= rx2 and ry1 <= y1 <= ry2) or (rx1 <= x2 <= rx2 and ry1 <= y2 <= ry2):
        return 0.0
    return min(
        _seg_seg_dist(x1, y1, x2, y2, rx1, ry1, rx2, ry1),
        _seg_seg_dist(x1, y1, x2, y2, rx2, ry1, rx2, ry2),
        _seg_seg_dist(x1, y1, x2, y2, rx2, ry2, rx1, ry2),
        _seg_seg_dist(x1, y1, x2, y2, rx1, ry2, rx1, ry1),
    )


def _pt_in_or_on_polygon(x: float, y: float, poly: list[tuple[float, float]], eps: float = COPPER_CONTACT_EPS_MIL) -> bool:
    n = len(poly)
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = poly[i]
        xj, yj = poly[j]
        if _pt_seg_dist(x, y, xj, yj, xi, yi) <= eps:
            return True
        if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / (yj - yi) + xi):
            inside = not inside
        j = i
    return inside


def _pad_keys_from_pcb(pcb: ParsedPcb) -> list[tuple[tuple[str, str, str], str, Any]]:
    """Return deterministic `(pad_key, pin_label, PcbPad)` entries preserving multi-pad pins."""
    entries: list[tuple[tuple[str, str, str], str, Any]] = []
    for ref, comp in sorted(pcb.components.items()):
        seen_num: dict[str, int] = {}
        for p in comp.pads:
            pnum = str(p.num)
            occ = seen_num.get(pnum, 0)
            seen_num[pnum] = occ + 1
            key = (ref, pnum, p.elem_id or f"#{occ}")
            entries.append((key, f"{ref}.{pnum}", p))
    return entries


def _is_electrical_net(net: str) -> bool:
    cleaned = net.strip()
    return bool(cleaned) and cleaned.upper() not in _NC_NETS


def verify_candidate_copper_connectivity(
    pcb: ParsedPcb,
    baseline_pcb: ParsedPcb,
    frozen_required_nets: set[str],
    *,
    extra_nets: set[str] | None = None,
    eps_mil: float = COPPER_CONTACT_EPS_MIL,
) -> dict[str, Any]:
    """Verify true physical disk copper connectivity against frozen baseline endpoints.

    Never trusts net-name track existence, lying router reports, GND exemptions, or >20-track
    thresholds. Unions pads, tracks, and plated vias strictly by exact 2D per-layer copper
    contact + plated interlayer barrels; copper pours connect only same-net primitives inside
    the pour polygon on the pour layer. Detects physical opens, cross-net shorts, missing
    endpoints, and unmeasurable geometry (which strictly forbids PASS/delivery).
    """
    check_nets = set(frozen_required_nets) | set(extra_nets or ())
    active_cu = set(active_copper_layers(pcb))
    unmeasured_reasons: list[dict[str, Any]] = []
    unmeasured_nets: set[str] = set()

    if not pcb.components or not active_cu:
        unmeasured_reasons.append(
            {
                "code": "COPPER_NO_BOARD_GEOMETRY",
                "message": "Candidate PCB has no components or no active copper layers.",
            }
        )
        return {
            "verified": False,
            "unmeasured_reasons": unmeasured_reasons,
            "unmeasured_nets": sorted(check_nets),
            "missing_endpoint_nets": [],
            "open_nets": [],
            "short_groups": [],
            "checked_nets": sorted(check_nets),
        }

    # 1. Freeze expected endpoints per net from baseline_pcb.
    baseline_by_net: dict[str, list[tuple[tuple[str, str, str], str]]] = {}
    for key, label, pad in _pad_keys_from_pcb(baseline_pcb):
        net = (pad.net or "").strip()
        if _is_electrical_net(net):
            baseline_by_net.setdefault(net, []).append((key, label))

    # 2. Index candidate pads and validate pad geometry/layers.
    cand_entries = _pad_keys_from_pcb(pcb)
    n_p = len(cand_entries)
    key_to_pad_idx: dict[tuple[str, str, str], int] = {}
    ref_num_to_pad_indices: dict[tuple[str, str], list[int]] = {}
    pad_layers: list[set[int]] = []
    pad_valid: list[bool] = []
    pad_bboxes: list[tuple[float, float, float, float]] = []

    for idx, (key, label, p) in enumerate(cand_entries):
        key_to_pad_idx[key] = idx
        ref_num_to_pad_indices.setdefault((key[0], key[1]), []).append(idx)
        net = (p.net or "").strip()
        geom_ok = (
            all(math.isfinite(v) for v in (p.x, p.y, p.width, p.height))
            and p.width > 0.0
            and p.height > 0.0
        )
        layers: set[int] = set()
        if not geom_ok:
            if net in check_nets:
                unmeasured_nets.add(net)
                unmeasured_reasons.append(
                    {
                        "code": "COPPER_INVALID_PAD_GEOMETRY",
                        "net": net,
                        "pin": label,
                        "message": f"Pad {label} on '{net}' has invalid dimensions ({p.width}x{p.height}).",
                    }
                )
        elif p.layer_id == 12:
            if p.plated:
                layers = set(active_cu)
            elif net in check_nets:
                unmeasured_nets.add(net)
                unmeasured_reasons.append(
                    {
                        "code": "COPPER_UNPLATED_REQUIRED_PAD",
                        "net": net,
                        "pin": label,
                        "message": f"Required pad {label} on '{net}' is non-plated through-hole.",
                    }
                )
        elif p.layer_id in active_cu:
            layers = {p.layer_id}
        elif net in check_nets:
            unmeasured_nets.add(net)
            unmeasured_reasons.append(
                {
                    "code": "COPPER_UNKNOWN_PAD_LAYER",
                    "net": net,
                    "pin": label,
                    "layer_id": p.layer_id,
                    "message": f"Required pad {label} on '{net}' lies on non-copper layer {p.layer_id}.",
                }
            )
        pad_layers.append(layers)
        pad_valid.append(bool(geom_ok and layers))
        if geom_ok:
            pad_bboxes.append((p.x - p.width / 2.0, p.y - p.height / 2.0, p.x + p.width / 2.0, p.y + p.height / 2.0))
        else:
            pad_bboxes.append((0.0, 0.0, 0.0, 0.0))

    # 3. Validate tracks, vias, and pours before building physical contact graph.
    valid_tracks: list[Any] = []
    for t in pcb.tracks:
        tnet = (t.net or "").strip()
        geom_ok = all(math.isfinite(v) for v in (t.x1, t.y1, t.x2, t.y2, t.width)) and t.width > 0.0
        if not geom_ok:
            if tnet in check_nets or not tnet:
                if tnet:
                    unmeasured_nets.add(tnet)
                unmeasured_reasons.append(
                    {
                        "code": "COPPER_INVALID_TRACK_GEOMETRY",
                        "net": tnet or None,
                        "track_id": t.track_id,
                        "message": f"Track '{t.track_id}' has invalid width/coordinates.",
                    }
                )
            continue
        if not is_copper_layer_id(t.layer_id) or t.layer_id not in active_cu:
            if tnet in check_nets:
                unmeasured_nets.add(tnet)
                unmeasured_reasons.append(
                    {
                        "code": "COPPER_UNKNOWN_TRACK_LAYER",
                        "net": tnet,
                        "track_id": t.track_id,
                        "layer_id": t.layer_id,
                        "message": f"Track '{t.track_id}' on '{tnet}' uses non-copper layer {t.layer_id}.",
                    }
                )
            continue
        valid_tracks.append(t)

    all_vias_raw = [*pcb.vias, *pcb.footprint_vias]
    valid_vias: list[tuple[Any, float]] = []
    for v in all_vias_raw:
        vnet = (v.net or "").strip()
        v_unsup = getattr(v, "unsupported_reason", None)
        v_type = str(getattr(v, "via_type", "NORMAL") or "NORMAL").strip().upper() or "NORMAL"
        v_span_unsup = (
            v_type not in {"NORMAL", "THROUGH"}
            or getattr(v, "start_layer_id", None) is not None
            or getattr(v, "end_layer_id", None) is not None
            or bool(getattr(v, "unused_inner_layers", ()))
        )
        r = max(float(v.via_d), float(v.hole_d)) / 2.0 if all(math.isfinite(x) for x in (v.x, v.y, v.via_d, v.hole_d)) else -1.0
        ring_invalid = r <= 0.0 or (
            all(math.isfinite(x) for x in (v.hole_d, v.via_d))
            and (v.hole_d <= 0.0 or v.via_d <= 0.0 or v.hole_d > v.via_d)
        )
        if v_unsup or v_span_unsup or ring_invalid:
            if vnet in check_nets or not vnet:
                if vnet:
                    unmeasured_nets.add(vnet)
                code = (
                    "COPPER_UNSUPPORTED_VIA_SPAN"
                    if v_span_unsup or (v_unsup and ("SPAN" in v_unsup or "TYPE" in v_unsup or "LAYER" in v_unsup))
                    else "COPPER_INVALID_VIA_GEOMETRY"
                )
                unmeasured_reasons.append(
                    {
                        "code": code,
                        "net": vnet or None,
                        "via_id": v.via_id,
                        "reason": v_unsup or ("UNSUPPORTED_VIA_SPAN" if v_span_unsup else "INVALID_VIA_RING_DIMENSIONS"),
                        "message": f"Via '{v.via_id}' has unsupported span/ring geometry and cannot be assumed through-connected.",
                    }
                )
            continue
        valid_vias.append((v, r))

    valid_pours: list[Any] = []
    invalid_pour_nets: set[str] = set()
    for pr in pcb.pours:
        pnet = (pr.net or "").strip()
        ring_cnt = int(getattr(pr, "raw_ring_count", 1))
        utoks = tuple(getattr(pr, "unsupported_tokens", ()) or ())
        _c_ring, ring_err = _canonicalize_ring(pr.polygon)
        poly_ok = (
            pr.layer_id in active_cu
            and ring_cnt == 1
            and not utoks
            and ring_err is None
            and len(pr.polygon) >= 3
            and all(math.isfinite(px) and math.isfinite(py) for px, py in pr.polygon)
        )
        if not poly_ok:
            if pnet in check_nets:
                invalid_pour_nets.add(pnet)
                unmeasured_nets.add(pnet)
                unmeasured_reasons.append(
                    {
                        "code": "COPPER_UNSUPPORTED_POUR_CONTOUR" if (utoks or ring_cnt > 1) else "COPPER_CORRUPT_POUR_CONTOUR",
                        "net": pnet,
                        "pour_id": pr.pour_id,
                        "layer_id": pr.layer_id,
                        "raw_ring_count": ring_cnt,
                        "unsupported_tokens": list(utoks),
                        "ring_error": ring_err,
                        "message": f"Required net '{pnet}' pour '{pr.pour_id}' has unsupported or corrupt contour.",
                    }
                )
            continue
        if pnet:
            valid_pours.append(pr)

    # 4. Build physical copper union-find (spatial-hashed per layer; NEVER union by net string!).
    n_t = len(valid_tracks)
    n_v = len(valid_vias)
    n_pr = len(valid_pours)
    trk_off = n_p
    via_off = n_p + n_t
    pour_off = n_p + n_t + n_v
    parent = list(range(n_p + n_t + n_v + n_pr))

    def _find(a: int) -> int:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[rb] = ra

    cell = 100.0

    def _cells(x1: float, y1: float, x2: float, y2: float) -> list[tuple[int, int]]:
        cx0 = int(math.floor(x1 / cell))
        cx1 = int(math.floor(x2 / cell))
        cy0 = int(math.floor(y1 / cell))
        cy1 = int(math.floor(y2 / cell))
        return [(cx, cy) for cx in range(cx0, cx1 + 1) for cy in range(cy0, cy1 + 1)]

    # Spatial index for valid pads per layer
    pad_grid: dict[tuple[int, int, int], list[int]] = {}
    for i in range(n_p):
        if not pad_valid[i]:
            continue
        rx1, ry1, rx2, ry2 = pad_bboxes[i]
        for lid in pad_layers[i]:
            for cx, cy in _cells(rx1 - eps_mil, ry1 - eps_mil, rx2 + eps_mil, ry2 + eps_mil):
                pad_grid.setdefault((lid, cx, cy), []).append(i)

    # 4a. Pad <-> Pad physical contact on shared active layer
    seen_pp: set[tuple[int, int]] = set()
    for bucket in pad_grid.values():
        if len(bucket) < 2:
            continue
        for bi in range(len(bucket)):
            ia = bucket[bi]
            ax1, ay1, ax2, ay2 = pad_bboxes[ia]
            for bj in range(bi + 1, len(bucket)):
                ib = bucket[bj]
                pair = (ia, ib) if ia < ib else (ib, ia)
                if pair in seen_pp or _find(ia) == _find(ib):
                    continue
                seen_pp.add(pair)
                bx1, by1, bx2, by2 = pad_bboxes[ib]
                dx = max(0.0, max(ax1 - bx2, bx1 - ax2))
                dy = max(0.0, max(ay1 - by2, by1 - ay2))
                if math.hypot(dx, dy) <= eps_mil:
                    _union(ia, ib)

    # Spatial index for vias (all copper layers)
    via_grid: dict[tuple[int, int], list[int]] = {}
    for vi, (v, vr) in enumerate(valid_vias):
        for cx, cy in _cells(v.x - vr - eps_mil, v.y - vr - eps_mil, v.x + vr + eps_mil, v.y + vr + eps_mil):
            via_grid.setdefault((cx, cy), []).append(vi)

    # 4b. Via <-> Pad & Via <-> Via
    for vi, (v, vr) in enumerate(valid_vias):
        vnode = via_off + vi
        rad_eps = vr + eps_mil
        cand_pads: set[int] = set()
        for cx, cy in _cells(v.x - rad_eps, v.y - rad_eps, v.x + rad_eps, v.y + rad_eps):
            for lid in active_cu:
                cand_pads.update(pad_grid.get((lid, cx, cy), ()))
        for pi in cand_pads:
            if _find(pi) == _find(vnode):
                continue
            rx1, ry1, rx2, ry2 = pad_bboxes[pi]
            dx = max(0.0, max(rx1 - v.x, v.x - rx2))
            dy = max(0.0, max(ry1 - v.y, v.y - ry2))
            if math.hypot(dx, dy) <= rad_eps:
                _union(pi, vnode)

        cand_vias: set[int] = set()
        for cx, cy in _cells(v.x - rad_eps, v.y - rad_eps, v.x + rad_eps, v.y + rad_eps):
            cand_vias.update(via_grid.get((cx, cy), ()))
        for vj in cand_vias:
            if vj <= vi or _find(vnode) == _find(via_off + vj):
                continue
            v2, vr2 = valid_vias[vj]
            if math.hypot(v.x - v2.x, v.y - v2.y) <= vr + vr2 + eps_mil:
                _union(vnode, via_off + vj)

    # 4c. Track <-> Pad, Track <-> Via, and Track <-> Track (same layer only!)
    trk_grid: dict[tuple[int, int, int], list[int]] = {}
    trk_bboxes: list[tuple[float, float, float, float]] = []
    for ti, t in enumerate(valid_tracks):
        hw = t.width / 2.0 + eps_mil
        tx1, tx2 = min(t.x1, t.x2) - hw, max(t.x1, t.x2) + hw
        ty1, ty2 = min(t.y1, t.y2) - hw, max(t.y1, t.y2) + hw
        trk_bboxes.append((tx1, ty1, tx2, ty2))
        tnode = trk_off + ti
        tcells = _cells(tx1, ty1, tx2, ty2)

        cand_pads: set[int] = set()
        cand_vias: set[int] = set()
        cand_trks: set[int] = set()
        for cx, cy in tcells:
            cand_pads.update(pad_grid.get((t.layer_id, cx, cy), ()))
            cand_vias.update(via_grid.get((cx, cy), ()))
            cand_trks.update(trk_grid.get((t.layer_id, cx, cy), ()))
            trk_grid.setdefault((t.layer_id, cx, cy), []).append(ti)

        for pi in cand_pads:
            if _find(pi) == _find(tnode):
                continue
            rx1, ry1, rx2, ry2 = pad_bboxes[pi]
            if tx2 < rx1 or tx1 > rx2 or ty2 < ry1 or ty1 > ry2:
                continue
            if _seg_rect_dist(t.x1, t.y1, t.x2, t.y2, rx1, ry1, rx2, ry2) <= hw:
                _union(pi, tnode)

        for vi in cand_vias:
            vnode = via_off + vi
            if _find(vnode) == _find(tnode):
                continue
            v, vr = valid_vias[vi]
            if tx2 < v.x - vr or tx1 > v.x + vr or ty2 < v.y - vr or ty1 > v.y + vr:
                continue
            if _pt_seg_dist(v.x, v.y, t.x1, t.y1, t.x2, t.y2) <= vr + hw:
                _union(vnode, tnode)

        for tj in cand_trks:
            onode = trk_off + tj
            if _find(onode) == _find(tnode):
                continue
            ox1, oy1, ox2, oy2 = trk_bboxes[tj]
            if tx2 < ox1 or tx1 > ox2 or ty2 < oy1 or ty1 > oy2:
                continue
            ot = valid_tracks[tj]
            if _seg_seg_dist(t.x1, t.y1, t.x2, t.y2, ot.x1, ot.y1, ot.x2, ot.y2) <= (t.width + ot.width) / 2.0 + eps_mil:
                _union(tnode, onode)

    # 4d. Copper pours (design-level same-net copper polygon flood on matching layer)
    for pi_pr, pr in enumerate(valid_pours):
        prnode = pour_off + pi_pr
        bx1, by1, bx2, by2 = pr.bbox
        pnet = pr.net.strip()
        plid = pr.layer_id

        def _in_pour(px: float, py: float, _bx1: float = bx1, _by1: float = by1, _bx2: float = bx2, _by2: float = by2, _poly: list[tuple[float, float]] = pr.polygon) -> bool:
            if not (_bx1 - eps_mil <= px <= _bx2 + eps_mil and _by1 - eps_mil <= py <= _by2 + eps_mil):
                return False
            return _pt_in_or_on_polygon(px, py, _poly, eps=eps_mil)

        for i, (_k, _lbl, p) in enumerate(cand_entries):
            if pad_valid[i] and (p.net or "").strip() == pnet and plid in pad_layers[i] and _in_pour(p.x, p.y):
                _union(i, prnode)
        for vi, (v, _vr) in enumerate(valid_vias):
            if (v.net or "").strip() == pnet and _in_pour(v.x, v.y):
                _union(via_off + vi, prnode)
        for ti, t in enumerate(valid_tracks):
            if (t.net or "").strip() == pnet and t.layer_id == plid:
                mx, my = (t.x1 + t.x2) / 2.0, (t.y1 + t.y2) / 2.0
                if _in_pour(t.x1, t.y1) or _in_pour(t.x2, t.y2) or _in_pour(mx, my):
                    _union(trk_off + ti, prnode)

    # 5. Evaluate every checked net against frozen baseline endpoints + global cross-net shorts.
    missing_endpoint_nets: list[dict[str, Any]] = []
    open_nets: list[dict[str, Any]] = []

    for net in sorted(check_nets):
        expected_eps = baseline_by_net.get(net, [])
        if len(expected_eps) < 2:
            missing_endpoint_nets.append(
                {
                    "code": "REQUIRED_NET_MISSING_ENDPOINTS",
                    "severity": "error",
                    "net": net,
                    "expected_count": len(expected_eps),
                    "missing_endpoints": [],
                    "message": f"Required net '{net}' has only {len(expected_eps)} baseline pad(s) (need >= 2).",
                }
            )
            continue

        matched_indices: list[tuple[int, str]] = []
        missing_labels: list[str] = []
        used_fallback: set[int] = set()
        for key, label in expected_eps:
            pidx = key_to_pad_idx.get(key)
            if pidx is None:
                cands = [ci for ci in ref_num_to_pad_indices.get((key[0], key[1]), ()) if ci not in used_fallback]
                if cands:
                    pidx = cands[0]
                    used_fallback.add(pidx)
            if pidx is None:
                missing_labels.append(label)
            else:
                matched_indices.append((pidx, label))

        if missing_labels:
            missing_endpoint_nets.append(
                {
                    "code": "REQUIRED_NET_MISSING_ENDPOINTS",
                    "severity": "error",
                    "net": net,
                    "expected_count": len(expected_eps),
                    "missing_endpoints": sorted(missing_labels),
                    "message": f"Required net '{net}' lost frozen endpoint(s): {sorted(missing_labels)}.",
                }
            )
            continue

        if net in unmeasured_nets:
            continue

        groups_by_root: dict[int, list[str]] = {}
        first_pad = cand_entries[matched_indices[0][0]][2]
        for pidx, label in matched_indices:
            groups_by_root.setdefault(_find(pidx), []).append(label)

        if len(groups_by_root) > 1:
            if net in invalid_pour_nets:
                unmeasured_nets.add(net)
                unmeasured_reasons.append(
                    {
                        "code": "COPPER_INVALID_POUR_GEOMETRY",
                        "net": net,
                        "message": f"Required net '{net}' has invalid pour polygon and is not connected by tracks alone.",
                    }
                )
                continue
            endpoint_groups = sorted(sorted(g) for g in groups_by_root.values())
            open_nets.append(
                {
                    "code": "COPPER_OPEN",
                    "severity": "error",
                    "net": net,
                    "pad_count": len(matched_indices),
                    "islands": len(endpoint_groups),
                    "endpoint_groups": endpoint_groups,
                    "x_mil": round(first_pad.x, 3),
                    "y_mil": round(first_pad.y, 3),
                    "message": (
                        f"Net '{net}' ({len(matched_indices)} frozen endpoints) is split into "
                        f"{len(endpoint_groups)} disconnected copper islands: {endpoint_groups}."
                    ),
                }
            )

    # Global cross-net physical shorts (any copper island touching >= 2 distinct electrical nets).
    island_nets: dict[int, set[str]] = {}
    island_pins: dict[int, list[tuple[str, float, float]]] = {}
    for i, (_k, label, p) in enumerate(cand_entries):
        if not pad_valid[i]:
            continue
        net = (p.net or "").strip()
        if not _is_electrical_net(net):
            continue
        r = _find(i)
        island_nets.setdefault(r, set()).add(net)
        island_pins.setdefault(r, []).append((label, p.x, p.y))

    short_groups: list[dict[str, Any]] = []
    for root_id, nset in island_nets.items():
        if len(nset) >= 2:
            pins = sorted(island_pins[root_id])
            short_groups.append(
                {
                    "code": "COPPER_SHORT",
                    "severity": "error",
                    "nets": sorted(nset),
                    "endpoints": [lbl for lbl, _, _ in pins],
                    "x_mil": round(pins[0][1], 3),
                    "y_mil": round(pins[0][2], 3),
                    "message": f"Physical copper island shorts nets {sorted(nset)} across endpoints {[lbl for lbl, _, _ in pins][:8]}.",
                }
            )
    short_groups.sort(key=lambda g: g["nets"])

    return {
        "verified": not unmeasured_reasons,
        "unmeasured_reasons": unmeasured_reasons,
        "unmeasured_nets": sorted(unmeasured_nets),
        "missing_endpoint_nets": missing_endpoint_nets,
        "open_nets": open_nets,
        "short_groups": short_groups,
        "checked_nets": sorted(check_nets),
    }


def _estimate_unrouted_required_nets(
    pcb: ParsedPcb,
    required_nets: set[str],
    routing_res: dict[str, Any] | None,
    *,
    baseline_pcb: ParsedPcb | None = None,
    connectivity: dict[str, Any] | None = None,
) -> tuple[list[str], list[str]]:
    """Return `(unrouted_required_nets, routing_report_contradiction)` backed by disk copper connectivity."""
    conn = connectivity or verify_candidate_copper_connectivity(
        pcb,
        baseline_pcb if baseline_pcb is not None else pcb,
        required_nets,
    )
    physical_open = {item["net"] for item in conn["open_nets"] if item["net"] in required_nets}
    missing_ep = {item["net"] for item in conn["missing_endpoint_nets"] if item["net"] in required_nets}
    router_unrouted: set[str] = set()
    has_router_list = bool(routing_res and isinstance(routing_res.get("unrouted"), list))
    if has_router_list:
        assert routing_res is not None
        for item in routing_res["unrouted"]:
            net_name = str(item.get("net") if isinstance(item, dict) else item).strip()
            if net_name in required_nets:
                router_unrouted.add(net_name)

    contradiction = sorted(physical_open - router_unrouted) if has_router_list else []
    unrouted = sorted(physical_open | missing_ep | router_unrouted)
    return unrouted, contradiction


def measure_board_candidate(
    project_dir: Path,
    *,
    baseline_pcb: ParsedPcb,
    frozen_required_nets: set[str],
    vplan: dict[str, Any] | None = None,
    layout_res: dict[str, Any] | None = None,
    allow_outline_resize: bool = False,
) -> dict[str, Any]:
    """Re-read candidate from disk and collect hard constraints and secondary engineering metrics."""
    project_files_sha = digest(project_files(project_dir))
    pcb = parse_pcb_from_docs(load_project_docs(project_dir))
    geom_info = describe_pcb_geometry(pcb)
    base_geom_info = describe_pcb_geometry(baseline_pcb)
    geom_sha = geom_info["sha256"]
    immutable_violations: list[dict[str, Any]] = []
    unmeasured_geometry: list[dict[str, Any]] = []

    immut = (vplan or {}).get("immutable") or {}
    preserve_outline = immut.get("preserve_outline", not allow_outline_resize)
    outline_issues = [*geom_info["outline_issues"], *base_geom_info["outline_issues"]]
    if outline_issues:
        unmeasured_geometry.append(
            {
                "code": "OUTLINE_GEOMETRY_UNSUPPORTED",
                "reasons": list(dict.fromkeys(outline_issues)),
                "message": f"Board outline contains unsupported or corrupt geometry: {list(dict.fromkeys(outline_issues))}.",
            }
        )
    if preserve_outline and geom_info["payload"]["outline"] != base_geom_info["payload"]["outline"]:
        immutable_violations.append({"code": "IMMUTABLE_OUTLINE_CHANGED", "message": "Board outline drifted from baseline."})

    if _pad_net_set(pcb) != _pad_net_set(baseline_pcb):
        immutable_violations.append({"code": "IMMUTABLE_PAD_NETLIST_CHANGED", "message": "Pad-to-net assignment changed."})

    for ref in immut.get("locked_refs") or ():
        if ref not in pcb.components or ref not in baseline_pcb.components:
            immutable_violations.append({"code": "IMMUTABLE_LOCKED_REF_MISSING", "ref": ref})
            continue
        b_comp, c_comp = baseline_pcb.components[ref], pcb.components[ref]
        drift = math.hypot(c_comp.x - b_comp.x, c_comp.y - b_comp.y)
        angle_diff = abs((c_comp.angle - b_comp.angle) % 360.0)
        layer_changed = int(c_comp.layer_id) != int(b_comp.layer_id)
        if drift > 0.01 or (angle_diff > 0.01 and abs(angle_diff - 360.0) > 0.01) or layer_changed:
            immutable_violations.append(
                {
                    "code": "IMMUTABLE_LOCKED_REF_DRIFT",
                    "ref": ref,
                    "drift_mil": round(drift, 4),
                    "angle_diff": round(angle_diff, 2),
                    "layer_changed": layer_changed,
                }
            )

    locked_nets_list = list(immut.get("locked_nets") or ())
    locked_net_signatures: dict[str, dict[str, Any]] = {}
    for lnet in locked_nets_list:
        base_sig = _net_copper_signature(baseline_pcb, lnet)
        cand_sig = _net_copper_signature(pcb, lnet)
        changed_kinds = [
            kind for kind in ("tracks", "vias", "pours") if cand_sig[kind] != base_sig[kind]
        ]
        net_comparable = bool(base_sig["comparable"] and cand_sig["comparable"])
        net_unsup = [*base_sig["unsupported_items"], *cand_sig["unsupported_items"]]
        locked_net_signatures[lnet] = {
            "version": GEOMETRY_FINGERPRINT_VERSION,
            "baseline_sha256": base_sig["sha256"],
            "candidate_sha256": cand_sig["sha256"],
            "changed": bool(changed_kinds),
            "changed_kinds": changed_kinds,
            "comparable": net_comparable,
            "unsupported_items": net_unsup,
        }
        if changed_kinds:
            immutable_violations.append(
                {
                    "code": "IMMUTABLE_LOCKED_NET_CHANGED",
                    "net": lnet,
                    "changed_kinds": changed_kinds,
                    "baseline_sha256": base_sig["sha256"],
                    "candidate_sha256": cand_sig["sha256"],
                    "message": f"Locked net '{lnet}' copper ({', '.join(changed_kinds)}) drifted from baseline.",
                }
            )
        if not net_comparable:
            unmeasured_geometry.append(
                {
                    "code": "LOCKED_NET_GEOMETRY_UNSUPPORTED",
                    "net": lnet,
                    "items": net_unsup,
                    "message": f"Locked net '{lnet}' contains unsupported or corrupt geometry and cannot be verified equal.",
                }
            )

    routing_res = (layout_res or {}).get("routing")
    declared_path_nets = {
        str(pspec.get("net") or "").strip()
        for pspec in (vplan or {}).get("paths") or ()
        if str(pspec.get("net") or "").strip()
    }
    # Authoritative disk-copper connectivity against frozen baseline endpoints (never relies on >20-track
    # heuristic, GND net-name exemptions, track-existence checks, or lying router reports).
    baseline_net_pads: dict[str, int] = {}
    for comp in baseline_pcb.components.values():
        for p in comp.pads:
            n = (p.net or "").strip()
            if _is_electrical_net(n):
                baseline_net_pads[n] = baseline_net_pads.get(n, 0) + 1
    existing_path_nets = {n for n in declared_path_nets if baseline_net_pads.get(n, 0) >= 2}
    connectivity = verify_candidate_copper_connectivity(
        pcb,
        baseline_pcb,
        frozen_required_nets,
        extra_nets=existing_path_nets,
    )
    unrouted_nets, routing_contradiction = _estimate_unrouted_required_nets(
        pcb,
        frozen_required_nets,
        routing_res,
        baseline_pcb=baseline_pcb,
        connectivity=connectivity,
    )
    open_by_net = {item["net"]: item for item in connectivity["open_nets"]}
    missing_ep_by_net = {item["net"]: item for item in connectivity["missing_endpoint_nets"]}
    short_groups = connectivity["short_groups"]
    shorted_nets = {n for grp in short_groups for n in grp["nets"]}
    unmeasured_conn_reasons = connectivity["unmeasured_reasons"]
    unmeasured_conn_nets = set(connectivity["unmeasured_nets"])
    connectivity_verified = bool(connectivity["verified"])

    # Independent disk audits (PCB 10-gate + 4th-order signoff)
    # Exclude pcb_audit's >20-track pre-layout P0_UNROUTED_NET heuristic from pcb_errors here so
    # 20-track vs 21-track boards never double-count or diverge; copper connectivity is accounted once above.
    pcb_audit = audit_pcb_file(project_dir)
    signoff4 = run_production_signoff(pcb)

    drc_errors = 0
    drc_warnings = 0
    drc_score: int | None = None
    erc_errors = 0
    netcheck_failed = False
    board_plan_failed = False
    if layout_res and isinstance(layout_res.get("signoff"), dict):
        so = layout_res["signoff"]
        if isinstance(so.get("eprj3_gates"), dict):
            drc_data = so["eprj3_gates"].get("drc")
            if isinstance(drc_data, dict):
                drc_errors = int(drc_data.get("errors", 0))
                drc_warnings = int(drc_data.get("warnings", 0))
                drc_score = int(drc_data.get("score", 0))
        if isinstance(so.get("erc_errors"), int) and so["erc_errors"] > 0:
            erc_errors = int(so["erc_errors"])
        if so.get("netcheck_ok") is False:
            netcheck_failed = True
        if isinstance(so.get("board_plan"), dict) and so["board_plan"].get("passed") is False:
            board_plan_failed = True

    pcb_non_conn_findings = [
        f for f in (pcb_audit.get("findings") or []) if str(f.get("gate") or "") != "P0_UNROUTED_NET"
    ]
    pcb_errors = sum(1 for f in pcb_non_conn_findings if str(f.get("severity", "")).lower() == "error")
    pcb_warnings = int((pcb_audit.get("summary") or {}).get("warning_count", 0))
    s4_errors = int((signoff4.get("summary") or {}).get("error_count", 0))
    s4_warnings = int((signoff4.get("summary") or {}).get("warning_count", 0))

    poured_nets = {p.net.strip() for p in pcb.pours if p.net and len(p.polygon) >= 3}

    # Measure declared verification-plan paths & power loops (backed by the same copper connectivity result!)
    path_results: list[dict[str, Any]] = []
    path_violations = 0
    path_limit_violations = 0
    path_missing_findings: list[dict[str, Any]] = []
    path_open_findings: list[dict[str, Any]] = []
    path_unrouted_findings: list[dict[str, Any]] = []
    path_short_findings: list[dict[str, Any]] = []
    worst_path_excess = 0.0
    critical_nets: set[str] = set()
    for pspec in (vplan or {}).get("paths") or ():
        net = str(pspec.get("net") or "").strip()
        if not net:
            continue
        pid = str(pspec.get("id") or net)
        critical_nets.add(net)
        net_tracks = [t for t in pcb.tracks if t.net == net]
        net_vias = [v for v in pcb.vias if v.net == net]
        total_len = sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in net_tracks)
        layers_used = sorted({t.layer_id for t in net_tracks})
        max_len = pspec.get("max_length_mil")
        max_vias = pspec.get("max_vias")
        src = str(pspec.get("limit_source") or "").strip()
        excess = 0.0

        # 1. Verify net actually exists on frozen baseline endpoints (>= 2 pads).
        if baseline_net_pads.get(net, 0) < 2:
            path_violations += 1
            path_missing_findings.append(
                {
                    "code": "PATH_NET_MISSING",
                    "severity": "error",
                    "id": pid,
                    "net": net,
                    "message": f"Declared path net '{net}' has {baseline_net_pads.get(net, 0)} pad(s) on baseline PCB (need >= 2).",
                }
            )
            path_results.append(
                {
                    "id": pid,
                    "net": net,
                    "length_mil": None,
                    "via_count": 0,
                    "layers": [],
                    "limit_source": src or None,
                    "status": "FAIL",
                    "reason": "PATH_NET_MISSING",
                    "excess_mil": 0.0,
                }
            )
            continue

        # 2. Verify physical copper connectivity (no cross-net short, no open/broken trace, no missing endpoint).
        if net in shorted_nets:
            path_violations += 1
            short_hits = [g for g in short_groups if net in g["nets"]]
            path_short_findings.append(
                {
                    "code": "PATH_NET_SHORT",
                    "severity": "error",
                    "id": pid,
                    "net": net,
                    "nets": short_hits[0]["nets"] if short_hits else [net],
                    "message": f"Declared path net '{net}' is physically shorted to another net.",
                }
            )
            path_results.append(
                {
                    "id": pid,
                    "net": net,
                    "length_mil": round(total_len, 3) if net_tracks else None,
                    "via_count": len(net_vias),
                    "layers": layers_used,
                    "limit_source": src or None,
                    "status": "FAIL",
                    "reason": "PATH_NET_SHORT",
                    "short_with": sorted({n for g in short_hits for n in g["nets"] if n != net}),
                    "excess_mil": 0.0,
                }
            )
            continue

        is_poured = net in poured_nets
        if net in open_by_net or net in missing_ep_by_net or net in unrouted_nets or (not net_tracks and not is_poured):
            path_violations += 1
            open_det = open_by_net.get(net)
            has_copper = bool(net_tracks or is_poured)
            reason_code = "PATH_NET_OPEN" if (open_det is not None and has_copper) else "PATH_NET_UNROUTED"
            finding = {
                "code": reason_code,
                "severity": "error",
                "id": pid,
                "net": net,
                "message": (
                    open_det["message"]
                    if open_det is not None
                    else f"Declared path net '{net}' is unrouted or missing frozen endpoints."
                ),
            }
            if reason_code == "PATH_NET_OPEN":
                path_open_findings.append(finding)
            else:
                path_unrouted_findings.append(finding)
            entry: dict[str, Any] = {
                "id": pid,
                "net": net,
                "length_mil": round(total_len, 3) if net_tracks else None,
                "via_count": len(net_vias),
                "layers": layers_used,
                "limit_source": src or None,
                "status": "FAIL",
                "reason": reason_code,
                "excess_mil": 0.0,
            }
            if open_det is not None:
                entry["disconnected_islands"] = open_det["islands"]
                entry["endpoint_groups"] = open_det["endpoint_groups"]
            path_results.append(entry)
            continue

        # 3. If copper connectivity could not be verified for this net (or board geometry), never claim PASS!
        if net in unmeasured_conn_nets or not connectivity_verified:
            path_results.append(
                {
                    "id": pid,
                    "net": net,
                    "length_mil": round(total_len, 3) if net_tracks else None,
                    "via_count": len(net_vias),
                    "layers": layers_used,
                    "limit_source": src or None,
                    "status": "UNMEASURED_CONNECTIVITY",
                    "reason": "COPPER_CONNECTIVITY_UNMEASURED",
                    "excess_mil": 0.0,
                }
            )
            continue

        # 4. Plane-only pour with 0 tracks cannot verify a trace-length limit -> UNMEASURED (never 0.0 mil PASS!).
        if not net_tracks and is_poured and max_len is not None:
            path_results.append(
                {
                    "id": pid,
                    "net": net,
                    "length_mil": None,
                    "via_count": len(net_vias),
                    "layers": layers_used,
                    "limit_source": src or None,
                    "status": "UNMEASURED_PLANE_ONLY",
                    "excess_mil": 0.0,
                }
            )
            continue

        status = "MEASURED_ONLY"
        if (max_len is not None or max_vias is not None) and src:
            failed = False
            if max_len is not None and total_len > float(max_len):
                excess = max(excess, total_len - float(max_len))
                failed = True
            if max_vias is not None and len(net_vias) > int(max_vias):
                failed = True
            status = "FAIL" if failed else "PASS"
            if failed:
                path_violations += 1
                path_limit_violations += 1
                worst_path_excess = max(worst_path_excess, excess)
        elif max_len is not None or max_vias is not None:
            status = "UNMEASURED_NO_LIMIT_SOURCE"
        path_results.append(
            {
                "id": pid,
                "net": net,
                "length_mil": round(total_len, 3),
                "via_count": len(net_vias),
                "layers": layers_used,
                "limit_source": src or None,
                "status": status,
                "excess_mil": round(excess, 3),
            }
        )

    loop_results: list[dict[str, Any]] = []
    loop_violations = 0
    loop_missing_refs: list[dict[str, Any]] = []
    loop_net_mismatches: list[dict[str, Any]] = []
    for lspec in (vplan or {}).get("power_loops") or ():
        cap_ref = str(lspec.get("cap_ref") or "").strip()
        ic_ref = str(lspec.get("ic_ref") or "").strip()
        net = str(lspec.get("net") or "").strip()
        lid_name = str(lspec.get("id") or f"{cap_ref}->{ic_ref}")
        if cap_ref in pcb.components and ic_ref in pcb.components:
            cap_pads = [p for p in pcb.components[cap_ref].pads if not net or p.net == net]
            ic_pads = [p for p in pcb.components[ic_ref].pads if not net or p.net == net]
            if net and (not cap_pads or not ic_pads):
                loop_violations += 1
                loop_net_mismatches.append(
                    {
                        "code": "POWER_LOOP_NET_MISMATCH",
                        "severity": "error",
                        "id": lid_name,
                        "net": net,
                        "message": f"Power loop net '{net}' not present on both '{cap_ref}' and '{ic_ref}'.",
                    }
                )
                loop_results.append(
                    {
                        "id": lid_name,
                        "cap_ref": cap_ref,
                        "ic_ref": ic_ref,
                        "net": net,
                        "distance_mil": None,
                        "limit_source": str(lspec.get("limit_source") or "").strip() or None,
                        "status": "FAIL",
                        "reason": "POWER_LOOP_NET_MISMATCH",
                    }
                )
                continue
            if cap_pads and ic_pads:
                dist = min(math.hypot(a.x - b.x, a.y - b.y) for a in cap_pads for b in ic_pads)
            else:
                dist = math.hypot(pcb.components[cap_ref].x - pcb.components[ic_ref].x, pcb.components[cap_ref].y - pcb.components[ic_ref].y)
            max_d = lspec.get("max_distance_mil")
            src = str(lspec.get("limit_source") or "").strip()
            status = "MEASURED_ONLY"
            if max_d is not None and src:
                status = "FAIL" if dist > float(max_d) else "PASS"
                if status == "FAIL":
                    loop_violations += 1
            elif max_d is not None:
                status = "UNMEASURED_NO_LIMIT_SOURCE"
            loop_results.append(
                {
                    "id": lid_name,
                    "cap_ref": cap_ref,
                    "ic_ref": ic_ref,
                    "net": net,
                    "distance_mil": round(dist, 3),
                    "limit_source": src or None,
                    "status": status,
                }
            )
        else:
            loop_violations += 1
            missing = [r for r in (cap_ref, ic_ref) if r not in pcb.components]
            loop_missing_refs.append(
                {
                    "code": "POWER_LOOP_REF_MISSING",
                    "severity": "error",
                    "id": lid_name,
                    "missing_refs": missing,
                    "message": f"Power loop component(s) missing from PCB: {missing}.",
                }
            )
            loop_results.append(
                {
                    "id": lid_name,
                    "cap_ref": cap_ref,
                    "ic_ref": ic_ref,
                    "net": net,
                    "distance_mil": None,
                    "limit_source": str(lspec.get("limit_source") or "").strip() or None,
                    "status": "FAIL",
                    "missing_refs": missing,
                }
            )

    unmeasured_limits = [
        str(r["id"])
        for r in (*path_results, *loop_results)
        if str(r.get("status") or "").startswith("UNMEASURED")
    ]

    return_path_risks = sum(
        1
        for f in (signoff4.get("findings") or [])
        if str(f.get("gate") or "").startswith(("S5_", "S6_"))
    )
    critical_vias = sum(1 for v in pcb.vias if v.net in critical_nets) if critical_nets else len(pcb.vias)
    total_track_length = sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in pcb.tracks)

    copper_open_nets = sorted(open_by_net)
    missing_endpoint_nets = sorted(missing_ep_by_net)
    copper_hard_errors = len(unrouted_nets) + len(short_groups)

    hard_error_codes = sorted(
        {v["code"] for v in immutable_violations}
        | {str(f.get("gate") or f.get("code")) for f in pcb_non_conn_findings if str(f.get("severity", "")).lower() == "error"}
        | {str(f.get("gate") or f.get("code")) for f in (signoff4.get("findings") or []) if str(f.get("severity", "")).lower() == "error"}
        | ({"EPRJ3_DRC_ERROR"} if drc_errors > 0 else set())
        | ({"EPRJ3_ERC_ERROR"} if erc_errors > 0 else set())
        | ({"EPRJ3_NETCHECK_FAILED"} if netcheck_failed else set())
        | ({"BOARD_PLAN_FAILED"} if board_plan_failed else set())
        | ({"COPPER_OPEN"} if copper_open_nets else set())
        | ({"COPPER_SHORT"} if short_groups else set())
        | ({"REQUIRED_NET_MISSING_ENDPOINTS"} if missing_endpoint_nets else set())
        | ({"PATH_NET_MISSING"} if path_missing_findings else set())
        | ({"PATH_NET_OPEN"} if path_open_findings else set())
        | ({"PATH_NET_UNROUTED"} if path_unrouted_findings else set())
        | ({"PATH_NET_SHORT"} if path_short_findings else set())
        | ({"PATH_LIMIT_EXCEEDED"} if path_limit_violations > 0 else set())
        | ({"POWER_LOOP_EXCEEDED"} if loop_violations > len(loop_missing_refs) + len(loop_net_mismatches) else set())
        | ({"POWER_LOOP_REF_MISSING"} if loop_missing_refs else set())
        | ({"POWER_LOOP_NET_MISMATCH"} if loop_net_mismatches else set())
        | ({"P0_UNROUTED_NET"} if unrouted_nets else set())
    )
    hard_errors = (
        len(immutable_violations)
        + drc_errors
        + erc_errors
        + (1 if netcheck_failed else 0)
        + (1 if board_plan_failed else 0)
        + pcb_errors
        + s4_errors
        + copper_hard_errors
        + path_violations
        + loop_violations
    )
    mandatory_nets = set(frozen_required_nets) | set(declared_path_nets) | set(locked_nets_list)
    for item in geom_info["unsupported_items"]:
        inet = item.get("net")
        otype = item.get("object_type")
        if otype in {"outline", "component"}:
            if otype == "component":
                unmeasured_geometry.append(item)
            continue
        if inet in mandatory_nets or not inet:
            if not (inet in locked_nets_list and any(u.get("code") == "LOCKED_NET_GEOMETRY_UNSUPPORTED" and u.get("net") == inet for u in unmeasured_geometry)):
                unmeasured_geometry.append(item)

    hard_ok = hard_errors == 0 and len(unrouted_nets) == 0 and not short_groups and not missing_endpoint_nets
    any_unmeasured = bool(unmeasured_limits or unmeasured_conn_reasons or unmeasured_geometry or not connectivity_verified)
    cand_verdict = "FAIL" if not hard_ok else ("UNMEASURED" if any_unmeasured else "PASS")

    all_findings = [
        *immutable_violations,
        *connectivity["missing_endpoint_nets"],
        *connectivity["open_nets"],
        *short_groups,
        *path_missing_findings,
        *path_open_findings,
        *path_unrouted_findings,
        *path_short_findings,
        *loop_missing_refs,
        *loop_net_mismatches,
        *pcb_non_conn_findings,
        *(signoff4.get("findings") or []),
        *([{"code": "P0_UNROUTED_NET", "severity": "error", "nets": unrouted_nets}] if unrouted_nets else []),
    ]

    return {
        "project_files_sha256": project_files_sha,
        "geometry_version": geom_info["version"],
        "geometry_sha256": geom_sha,
        "geometry_comparable": geom_info["comparable"],
        "geometry_unsupported_items": geom_info["unsupported_items"],
        "unmeasured_geometry": unmeasured_geometry,
        "locked_net_signatures": locked_net_signatures,
        "verdict": cand_verdict,
        "passed": cand_verdict == "PASS",
        "hard_constraints_passed": hard_ok,
        "connectivity_verified": connectivity_verified,
        "unmeasured_connectivity": unmeasured_conn_reasons,
        "copper_open_nets": copper_open_nets,
        "copper_open_details": connectivity["open_nets"],
        "copper_short_groups": short_groups,
        "missing_endpoint_nets": missing_endpoint_nets,
        "routing_report_contradiction": routing_contradiction,
        "unmeasured_limits": unmeasured_limits,
        "immutable_violations": immutable_violations,
        "unrouted_required_nets": unrouted_nets,
        "unrouted_count": len(unrouted_nets),
        "hard_errors": hard_errors,
        "hard_error_codes": hard_error_codes,
        "drc_errors": drc_errors,
        "erc_errors": erc_errors,
        "netcheck_failed": netcheck_failed,
        "board_plan_failed": board_plan_failed,
        "drc_warnings": drc_warnings,
        "drc_score": drc_score,
        "pcb_errors": pcb_errors,
        "pcb_warnings": pcb_warnings,
        "signoff4_errors": s4_errors,
        "signoff4_warnings": s4_warnings,
        "path_violations": path_violations,
        "worst_path_excess_mil": round(worst_path_excess, 3),
        "loop_violations": loop_violations,
        "return_path_risk_count": return_path_risks,
        "critical_via_count": critical_vias,
        "total_track_length_mil": round(total_track_length, 3),
        "warnings_total": drc_warnings + pcb_warnings + s4_warnings,
        "paths": path_results,
        "power_loops": loop_results,
        "remediation_plan": classify_remediation([f for f in all_findings if str(f.get("severity", "error")).lower() in {"error", "blocker", "warning"}])[:12],
    }


def compare_candidates(
    baseline: dict[str, Any],
    candidate: dict[str, Any],
    *,
    length_epsilon_mil: float = 5.0,
) -> dict[str, Any]:
    """Strict lexicographic comparison: hard constraints & verified connectivity dominate, ties keep baseline."""
    if candidate["immutable_violations"]:
        return {"better": False, "decision": "REJECT", "reason": "IMMUTABLE_VIOLATION", "deliverable": False}

    base_ok = bool(baseline.get("hard_constraints_passed", baseline["passed"]))
    cand_ok = bool(candidate.get("hard_constraints_passed", candidate["passed"]))
    base_conn_ok = bool(baseline.get("connectivity_verified", True)) and not baseline.get("unmeasured_connectivity")
    cand_conn_ok = bool(candidate.get("connectivity_verified", True)) and not candidate.get("unmeasured_connectivity")
    base_unm_limits = list(baseline.get("unmeasured_limits") or ())
    cand_unm_limits = list(candidate.get("unmeasured_limits") or ())
    base_unm_geom = list(baseline.get("unmeasured_geometry") or ())
    cand_unm_geom = list(candidate.get("unmeasured_geometry") or ())
    base_unmeasured = bool(not base_conn_ok or base_unm_limits or base_unm_geom)
    cand_unmeasured = bool(not cand_conn_ok or cand_unm_limits or cand_unm_geom)
    base_deliverable = bool(base_ok and not base_unmeasured)
    cand_deliverable = bool(cand_ok and not cand_unmeasured)

    # Case 1: Baseline passed -> candidate MUST also pass all hard constraints.
    if base_ok and not cand_ok:
        return {"better": False, "decision": "REJECT", "reason": "REGRESSED_HARD_CONSTRAINT", "deliverable": False}

    # Case 1b: Baseline has verified copper connectivity -> unverified candidate can NEVER beat it!
    if base_ok and base_conn_ok and not cand_conn_ok:
        return {"better": False, "decision": "REJECT", "reason": "UNVERIFIED_CONNECTIVITY", "deliverable": False}

    # Case 1c: Baseline is fully measured/deliverable -> candidate introducing unmeasured checks can NEVER beat it!
    if base_deliverable and cand_unmeasured:
        return {"better": False, "decision": "REJECT", "reason": "UNMEASURED_REGRESSION", "deliverable": False}

    # Case 2: Baseline failed, candidate passed hard constraints -> win ONLY if fully measured (no unmeasured shortcut)!
    if not base_ok and cand_ok:
        if not cand_conn_ok:
            return {
                "better": False,
                "decision": "REJECT",
                "reason": "UNVERIFIED_CONNECTIVITY",
                "deliverable": False,
            }
        if cand_unmeasured:
            return {
                "better": False,
                "decision": "REJECT",
                "reason": "UNMEASURED_CANDIDATE",
                "deliverable": False,
            }
        return {"better": True, "decision": "ACCEPT", "reason": "RESOLVED_ALL_HARD_CONSTRAINTS", "deliverable": cand_deliverable}

    # Case 3: Both failed -> allow intermediate progress ONLY if 0 new hard error codes, no new unmeasured gaps, & strictly fewer faults.
    if not base_ok and not cand_ok:
        new_codes = set(candidate["hard_error_codes"]) - set(baseline["hard_error_codes"])
        if new_codes:
            return {
                "better": False,
                "decision": "REJECT",
                "reason": f"INTRODUCED_NEW_HARD_ERRORS:{sorted(new_codes)}",
                "deliverable": False,
            }
        base_unm_count = len(baseline.get("unmeasured_connectivity") or ()) + len(base_unm_limits) + len(base_unm_geom)
        cand_unm_count = len(candidate.get("unmeasured_connectivity") or ()) + len(cand_unm_limits) + len(cand_unm_geom)
        if cand_unm_count > base_unm_count or (base_conn_ok and not cand_conn_ok):
            return {
                "better": False,
                "decision": "REJECT",
                "reason": "INTRODUCED_UNMEASURED_CHECKS",
                "deliverable": False,
            }
        base_faults = (baseline["unrouted_count"], baseline["hard_errors"], baseline["worst_path_excess_mil"])
        cand_faults = (candidate["unrouted_count"], candidate["hard_errors"], candidate["worst_path_excess_mil"])
        if cand_faults < base_faults and candidate["unrouted_count"] <= baseline["unrouted_count"] and candidate["hard_errors"] <= baseline["hard_errors"]:
            return {
                "better": True,
                "decision": "INTERMEDIATE_PROGRESS",
                "reason": "REDUCED_TARGET_FAULTS_WITHOUT_NEW_ERRORS",
                "deliverable": False,
            }
        return {"better": False, "decision": "KEEP_BASELINE", "reason": "NO_FAULT_REDUCTION", "deliverable": False}

    # Case 4: Both passed hard constraints; resolving unmeasured gaps wins, otherwise never rank incomplete candidates.
    if base_unmeasured and not cand_unmeasured:
        reason = "VERIFIED_COPPER_CONNECTIVITY" if not base_conn_ok else "RESOLVED_UNMEASURED_CHECKS"
        return {
            "better": True,
            "decision": "ACCEPT",
            "reason": reason,
            "deliverable": cand_deliverable,
        }
    if base_unmeasured and cand_unmeasured:
        reason = "BOTH_CONNECTIVITY_UNMEASURED" if (not base_conn_ok and not cand_conn_ok) else "BOTH_UNMEASURED"
        return {"better": False, "decision": "KEEP_BASELINE", "reason": reason, "deliverable": False}

    comparisons = [
        ("worst_path_excess_mil", baseline["worst_path_excess_mil"], candidate["worst_path_excess_mil"], 0.01),
        ("return_path_risk_count", baseline["return_path_risk_count"], candidate["return_path_risk_count"], 0),
        ("critical_via_count", baseline["critical_via_count"], candidate["critical_via_count"], 0),
        ("total_track_length_mil", baseline["total_track_length_mil"], candidate["total_track_length_mil"], length_epsilon_mil),
        ("warnings_total", baseline["warnings_total"], candidate["warnings_total"], 0),
    ]
    for metric_name, bval, cval, eps in comparisons:
        if cval + eps < bval:
            return {
                "better": True,
                "decision": "ACCEPT",
                "reason": f"IMPROVED_{metric_name.upper()}:{bval}->{cval}",
                "deliverable": cand_deliverable,
            }
        if bval + eps < cval:
            return {
                "better": False,
                "decision": "KEEP_BASELINE",
                "reason": f"WORSE_{metric_name.upper()}:{bval}->{cval}",
                "deliverable": base_deliverable,
            }
    return {
        "better": False,
        "decision": "KEEP_BASELINE",
        "reason": "TIE_WITHIN_EPSILON",
        "deliverable": base_deliverable,
    }


def _copy_dir_clean(src: Path, dst: Path) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst)


def optimize_board_candidates(
    project_path: Path,
    *,
    out_path: Path,
    stackup_code: str | None = None,
    board_plan_path: Path | None = None,
    verification_plan: dict[str, Any] | Path | str | None = None,
    engine: str = "builtin",
    grid_mil: float = 15.0,
    seed: int = 42,
    strategies: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
    max_rounds: int | None = None,
    stall_rounds: int | None = None,
    max_wall_seconds: float | None = None,
    max_cpu_seconds: float | None = None,
    stop_on_first_pass: bool = False,
    auto_resize_board: bool = True,
    replay_verify: bool = True,
    simulate_drift_hook: Any | None = None,
    tree_cpu_clock: Any | None = None,
    track_anytime_replay: bool = False,
) -> dict[str, Any]:
    """Run isolated multi-candidate optimization with lexicographic selection, replay and drift guard."""
    t_wall_start = time.perf_counter()
    t_proc_start = time.process_time()
    t_tree_start = float(tree_cpu_clock()) if callable(tree_cpu_clock) else None

    def _cur_tree_cpu() -> float:
        if callable(tree_cpu_clock) and t_tree_start is not None:
            try:
                return max(0.0, float(tree_cpu_clock()) - t_tree_start)
            except Exception:
                pass
        return max(0.0, time.process_time() - t_proc_start)
    src = project_path.resolve()
    if src.is_file() and src.suffix.lower() == ".eprj3":
        src = src.parent
    dst = out_path.resolve()
    if dst.is_relative_to(src) or src.is_relative_to(dst):
        raise ValueError("Candidate optimizer output directory must be separate from source project.")

    vplan = load_verification_plan(verification_plan)
    budget = (vplan or {}).get("budget") or {}
    eff_max_rounds = int(max_rounds if max_rounds is not None else budget.get("max_rounds", 3))
    eff_stall_rounds = int(stall_rounds if stall_rounds is not None else budget.get("stall_rounds", 2))
    eff_max_wall = float(max_wall_seconds if max_wall_seconds is not None else budget.get("max_wall_seconds", 90.0))
    eff_max_cpu = float(max_cpu_seconds) if max_cpu_seconds is not None else (
        float(budget["max_cpu_seconds"]) if budget.get("max_cpu_seconds") is not None else None
    )

    bp = load_board_plan(board_plan_path) if board_plan_path else None
    eff_stackup = stackup_code or (bp.stackup if bp else "JLC04161H-7628")

    # Freeze baseline identity & required endpoints before running any candidate.
    baseline_files = project_files(src)
    baseline_files_sha = digest(baseline_files)
    baseline_pcb = parse_pcb_from_docs(load_project_docs(src))
    explicit_req = ((vplan or {}).get("immutable") or {}).get("required_connected_nets") or None
    frozen_required = _required_nets_from_pcb(baseline_pcb, explicit_req)

    strat_list = list(strategies or DEFAULT_STRATEGIES)
    if not strat_list:
        raise ValueError("Provide at least one candidate strategy.")

    records: list[dict[str, Any]] = []
    seen_geoms: set[str] = set()
    stop_reason = "COMPLETED_ROUNDS"
    compute_seconds = 0.0

    with tempfile.TemporaryDirectory(prefix="aef-w5-opt-") as tmp_root:
        root = Path(tmp_root)
        best_dir: Path | None = None
        best_metrics: dict[str, Any] | None = None
        best_strategy_id: str | None = None
        baseline_metrics: dict[str, Any] | None = None

        # Step 1: Run Strategy A baseline first (handle blocked/pre-layout failures cleanly without crashing).
        base_strat = strat_list[0]
        base_dir = root / "round0_baseline"
        t0 = time.perf_counter()
        try:
            base_layout = run_autonomous_layout(
                src,
                out_path=base_dir,
                stackup_code=eff_stackup,
                engine=engine,
                grid_mil=max(1.0, grid_mil * float(base_strat.get("grid_scale", 1.0))),
                seed=seed + int(base_strat.get("seed_offset", 0)),
                auto_resize_board=auto_resize_board if board_plan_path is None else False,
                board_plan_path=board_plan_path,
                with_ground_stitch=bool(base_strat.get("with_ground_stitch", False)),
            )
            dt = time.perf_counter() - t0
            compute_seconds += dt
            if not base_dir.exists() or not any(base_dir.rglob("*.epcb2")):
                raise RuntimeError(
                    base_layout.get("error") or f"Baseline auto-layout blocked at stage '{base_layout.get('stage', 'unknown')}'"
                )
        except Exception as exc:
            wall_s = time.perf_counter() - t_wall_start
            hashes = {"source_baseline": baseline_files_sha, "verification_plan": digest(vplan) if vplan else sha(b"none")}
            verdict = decide("layout", "internal", {"BASELINE_LAYOUT"}, [check("BASELINE_LAYOUT", False, reason=f"{type(exc).__name__}:{exc}")], hashes)
            return {
                **verdict,
                "ok": False,
                "status": "BASELINE_FAILED",
                "rolled_back": True,
                "selected_strategy": str(base_strat.get("id", "A_baseline")),
                "stop_reason": "BASELINE_LAYOUT_FAILED",
                "wall_seconds": round(wall_s, 4),
                "compute_seconds": round(compute_seconds, 4),
                "baseline": None,
                "selected": None,
                "candidates": [],
            }
        baseline_metrics = measure_board_candidate(
            base_dir,
            baseline_pcb=baseline_pcb,
            frozen_required_nets=frozen_required,
            vplan=vplan,
            layout_res=base_layout,
            allow_outline_resize=(auto_resize_board and board_plan_path is None and not ((vplan or {}).get("immutable") or {}).get("preserve_outline", False)),
        )
        base_circuit_fixed = not any(
            v.get("code") == "IMMUTABLE_PAD_NETLIST_CHANGED" for v in baseline_metrics["immutable_violations"]
        )
        if baseline_metrics.get("geometry_comparable", True) and base_circuit_fixed:
            seen_geoms.add(baseline_metrics["geometry_sha256"])
        best_dir = base_dir
        best_metrics = baseline_metrics
        best_strategy_id = str(base_strat.get("id", "A_baseline"))

        def _verify_candidate_replay_now(cand_path: Path, cand_m: dict[str, Any], tag: str) -> tuple[bool, float]:
            rdir = root / f"anytime_replay_{tag}"
            _copy_dir_clean(cand_path, rdir)
            rm = measure_board_candidate(
                rdir,
                baseline_pcb=baseline_pcb,
                frozen_required_nets=frozen_required,
                vplan=vplan,
                layout_res=None,
                allow_outline_resize=(auto_resize_board and board_plan_path is None and not ((vplan or {}).get("immutable") or {}).get("preserve_outline", False)),
            )
            ok_rep = bool(
                rm["geometry_sha256"] == cand_m["geometry_sha256"]
                and rm["immutable_violations"] == cand_m["immutable_violations"]
                and rm["copper_open_nets"] == cand_m["copper_open_nets"]
                and rm["copper_short_groups"] == cand_m["copper_short_groups"]
                and ((not cand_m["passed"]) or rm["passed"])
            )
            return ok_rep, round(_cur_tree_cpu(), 4)

        base_rec: dict[str, Any] = {
            "round": 0,
            "strategy": best_strategy_id,
            "seed": seed + int(base_strat.get("seed_offset", 0)),
            "grid_mil": round(max(1.0, grid_mil * float(base_strat.get("grid_scale", 1.0))), 3),
            "compute_s": round(dt, 4),
            "cum_wall_s": round(time.perf_counter() - t_wall_start, 4),
            "cum_proc_cpu_s": round(time.process_time() - t_proc_start, 4),
            "cum_tree_cpu_s": round(_cur_tree_cpu(), 4),
            "decision": "BASELINE",
            "reason": "FROZEN_BASELINE",
            "metrics": baseline_metrics,
        }
        if track_anytime_replay and baseline_metrics["passed"]:
            rep_ok0, rep_cpu0 = _verify_candidate_replay_now(base_dir, baseline_metrics, "r0")
            base_rec["replay_verified"] = rep_ok0
            base_rec["replay_completed_tree_cpu_s"] = rep_cpu0
        records.append(base_rec)

        # Step 2: Iterative candidate rounds with early stopping.
        cand_strats = strat_list[1:]
        no_improve_streak = 0
        if stop_on_first_pass and baseline_metrics["passed"]:
            stop_reason = "FIRST_PASS_FOUND"
        else:
            for rnd in range(1, eff_max_rounds + 1):
                if (time.perf_counter() - t_wall_start) >= eff_max_wall:
                    stop_reason = "WALL_BUDGET_EXHAUSTED"
                    break
                if eff_max_cpu is not None and _cur_tree_cpu() >= eff_max_cpu:
                    stop_reason = "CPU_BUDGET_EXHAUSTED"
                    break
                if not cand_strats:
                    stop_reason = "NO_EXTRA_STRATEGIES"
                    break

                strat = cand_strats[(rnd - 1) % len(cand_strats)]
                cand_seed = seed + int(strat.get("seed_offset", rnd)) + ((rnd - 1) // len(cand_strats)) * 10
                cand_grid = max(1.0, grid_mil * float(strat.get("grid_scale", 1.0)))
                cand_dir = root / f"round{rnd}_{strat.get('id', 'cand')}"

                t0 = time.perf_counter()
                try:
                    cand_layout = run_autonomous_layout(
                        src,
                        out_path=cand_dir,
                        stackup_code=eff_stackup,
                        engine=engine,
                        grid_mil=cand_grid,
                        seed=cand_seed,
                        auto_resize_board=auto_resize_board if board_plan_path is None else False,
                        board_plan_path=board_plan_path,
                        with_ground_stitch=bool(strat.get("with_ground_stitch", False)),
                    )
                    dt = time.perf_counter() - t0
                    compute_seconds += dt
                    cand_metrics = measure_board_candidate(
                        cand_dir,
                        baseline_pcb=baseline_pcb,
                        frozen_required_nets=frozen_required,
                        vplan=vplan,
                        layout_res=cand_layout,
                        allow_outline_resize=(auto_resize_board and board_plan_path is None and not ((vplan or {}).get("immutable") or {}).get("preserve_outline", False)),
                    )
                except Exception as exc:  # keep failure in denominator!
                    dt = time.perf_counter() - t0
                    compute_seconds += dt
                    records.append(
                        {
                            "round": rnd,
                            "strategy": str(strat.get("id", f"cand_{rnd}")),
                            "seed": cand_seed,
                            "grid_mil": round(cand_grid, 3),
                            "compute_s": round(dt, 4),
                            "cum_wall_s": round(time.perf_counter() - t_wall_start, 4),
                            "cum_proc_cpu_s": round(time.process_time() - t_proc_start, 4),
                            "cum_tree_cpu_s": round(_cur_tree_cpu(), 4),
                            "decision": "ERROR",
                            "reason": f"{type(exc).__name__}:{exc}",
                            "metrics": None,
                        }
                    )
                    no_improve_streak += 1
                    if no_improve_streak >= eff_stall_rounds:
                        stop_reason = "STALL_ROUNDS_REACHED"
                        break
                    continue

                cand_circuit_fixed = not any(
                    v.get("code") == "IMMUTABLE_PAD_NETLIST_CHANGED" for v in cand_metrics["immutable_violations"]
                )
                geom_comparable = bool(cand_metrics.get("geometry_comparable", True) and cand_circuit_fixed)
                dup_geom = bool(geom_comparable and cand_metrics["geometry_sha256"] in seen_geoms)
                if geom_comparable:
                    seen_geoms.add(cand_metrics["geometry_sha256"])

                cmp = compare_candidates(best_metrics, cand_metrics)
                cand_rec: dict[str, Any] = {
                    "round": rnd,
                    "strategy": str(strat.get("id", f"cand_{rnd}")),
                    "seed": cand_seed,
                    "grid_mil": round(cand_grid, 3),
                    "compute_s": round(dt, 4),
                    "cum_wall_s": round(time.perf_counter() - t_wall_start, 4),
                    "cum_proc_cpu_s": round(time.process_time() - t_proc_start, 4),
                    "cum_tree_cpu_s": round(_cur_tree_cpu(), 4),
                    "geometry_comparable": geom_comparable,
                    "duplicate_geometry": dup_geom,
                    "decision": cmp["decision"],
                    "reason": cmp["reason"],
                    "metrics": cand_metrics,
                }
                if cmp["better"] and track_anytime_replay and cand_metrics["passed"]:
                    rep_ok_i, rep_cpu_i = _verify_candidate_replay_now(cand_dir, cand_metrics, f"r{rnd}")
                    cand_rec["replay_verified"] = rep_ok_i
                    cand_rec["replay_completed_tree_cpu_s"] = rep_cpu_i
                records.append(cand_rec)
                if cmp["better"]:
                    best_dir = cand_dir
                    best_metrics = cand_metrics
                    best_strategy_id = str(strat.get("id", f"cand_{rnd}"))
                    no_improve_streak = 0
                    if stop_on_first_pass and best_metrics["passed"]:
                        stop_reason = "FIRST_PASS_FOUND"
                        break
                else:
                    no_improve_streak += 1
                    if dup_geom and no_improve_streak >= eff_stall_rounds:
                        stop_reason = "DUPLICATE_GEOMETRY_AND_STALL"
                        break
                    if no_improve_streak >= eff_stall_rounds:
                        stop_reason = "STALL_ROUNDS_REACHED"
                        break

        # Step 3: Independent replay verification on a fresh directory copy.
        replay_ok = True
        replay_geom_sha = best_metrics["geometry_sha256"]
        replay_mismatch_fields: list[str] = []
        if replay_verify:
            replay_dir = root / "replay_verify"
            _copy_dir_clean(best_dir, replay_dir)
            replay_metrics = measure_board_candidate(
                replay_dir,
                baseline_pcb=baseline_pcb,
                frozen_required_nets=frozen_required,
                vplan=vplan,
                layout_res=None,
                allow_outline_resize=(auto_resize_board and board_plan_path is None and not ((vplan or {}).get("immutable") or {}).get("preserve_outline", False)),
            )
            replay_geom_sha = replay_metrics["geometry_sha256"]
            parity_checks = [
                ("geometry_version", replay_metrics["geometry_version"] == best_metrics["geometry_version"]),
                ("geometry_sha256", replay_geom_sha == best_metrics["geometry_sha256"]),
                ("geometry_comparable", replay_metrics["geometry_comparable"] == best_metrics["geometry_comparable"]),
                ("unmeasured_geometry", replay_metrics["unmeasured_geometry"] == best_metrics["unmeasured_geometry"]),
                ("locked_net_signatures", replay_metrics["locked_net_signatures"] == best_metrics["locked_net_signatures"]),
                ("immutable_violations", replay_metrics["immutable_violations"] == best_metrics["immutable_violations"]),
                ("copper_open_nets", replay_metrics["copper_open_nets"] == best_metrics["copper_open_nets"]),
                ("copper_short_groups", replay_metrics["copper_short_groups"] == best_metrics["copper_short_groups"]),
                ("missing_endpoint_nets", replay_metrics["missing_endpoint_nets"] == best_metrics["missing_endpoint_nets"]),
                ("connectivity_verified", replay_metrics["connectivity_verified"] == best_metrics["connectivity_verified"]),
                ("unmeasured_connectivity", replay_metrics["unmeasured_connectivity"] == best_metrics["unmeasured_connectivity"]),
                ("unrouted_required_nets", set(replay_metrics["unrouted_required_nets"]).issubset(set(best_metrics["unrouted_required_nets"]))),
                ("pcb_errors", replay_metrics["pcb_errors"] == best_metrics["pcb_errors"]),
                ("signoff4_errors", replay_metrics["signoff4_errors"] == best_metrics["signoff4_errors"]),
                ("path_violations", replay_metrics["path_violations"] == best_metrics["path_violations"]),
                ("paths", replay_metrics["paths"] == best_metrics["paths"]),
                ("loop_violations", replay_metrics["loop_violations"] == best_metrics["loop_violations"]),
                ("unmeasured_limits", replay_metrics["unmeasured_limits"] == best_metrics["unmeasured_limits"]),
                ("verdict_not_regressed", (not best_metrics["passed"]) or replay_metrics["passed"]),
            ]
            replay_mismatch_fields = [fname for fname, ok_flag in parity_checks if not ok_flag]
            replay_ok = not replay_mismatch_fields

        # Optional test hook to simulate concurrent external modification of source project.
        if callable(simulate_drift_hook):
            simulate_drift_hook(src)

        # Step 4: Pre-write source drift check. Never overwrite if source drifted!
        current_files_sha = digest(project_files(src))
        if current_files_sha != baseline_files_sha:
            wall_s = time.perf_counter() - t_wall_start
            hashes = {
                "source_baseline": baseline_files_sha,
                "source_current": current_files_sha,
                "geometry_version": GEOMETRY_FINGERPRINT_VERSION,
            }
            verdict = decide("layout", "internal", {"SOURCE_DRIFT_GUARD"}, [check("SOURCE_DRIFT_GUARD", False, reason="SOURCE_DRIFT_DETECTED")], hashes)
            return {
                **verdict,
                "ok": False,
                "status": "DRIFT_ABORTED",
                "rolled_back": True,
                "geometry_version": GEOMETRY_FINGERPRINT_VERSION,
                "selected_strategy": best_strategy_id,
                "stop_reason": "SOURCE_DRIFT_DETECTED",
                "wall_seconds": round(wall_s, 4),
                "compute_seconds": round(compute_seconds, 4),
                "baseline": baseline_metrics,
                "selected": best_metrics,
                "candidates": records,
            }

        # Step 5: Materialize winning candidate (or rollback to baseline if replay failed).
        rolled_back = (best_strategy_id == str(base_strat.get("id", "A_baseline"))) or (not replay_ok)
        final_src = best_dir if replay_ok else base_dir
        final_metrics = best_metrics if replay_ok else baseline_metrics
        _copy_dir_clean(final_src, dst)
        selected_files_sha = digest(project_files(dst))

    wall_s = time.perf_counter() - t_wall_start
    hashes = {
        "source_baseline": baseline_files_sha,
        "selected_files": selected_files_sha,
        "geometry_version": GEOMETRY_FINGERPRINT_VERSION,
        "selected_geometry": final_metrics["geometry_sha256"],
        "replay_geometry": replay_geom_sha,
        "verification_plan": digest(vplan) if vplan else sha(b"none"),
    }
    conn_has_fail = bool(
        final_metrics.get("copper_open_nets")
        or final_metrics.get("copper_short_groups")
        or final_metrics.get("missing_endpoint_nets")
    )
    conn_verified = bool(final_metrics.get("connectivity_verified", False)) and not final_metrics.get("unmeasured_connectivity")
    conn_result: bool | None = False if conn_has_fail else (True if conn_verified else None)
    routing_result: bool | None = (
        False
        if final_metrics["unrouted_count"] > 0
        else (True if conn_verified else None)
    )
    rows = [
        check("IMMUTABLE_CONSTRAINTS", not final_metrics["immutable_violations"], violations=final_metrics["immutable_violations"]),
        check(
            "COPPER_CONNECTIVITY",
            conn_result,
            open_nets=final_metrics.get("copper_open_nets") or [],
            open_details=final_metrics.get("copper_open_details") or [],
            short_groups=final_metrics.get("copper_short_groups") or [],
            missing_endpoint_nets=final_metrics.get("missing_endpoint_nets") or [],
            unmeasured=final_metrics.get("unmeasured_connectivity") or [],
        ),
        check("ROUTING_COMPLETENESS", routing_result, unrouted=final_metrics["unrouted_count"], nets=final_metrics["unrouted_required_nets"]),
        check("HARD_CONSTRAINTS", final_metrics["hard_errors"] == 0, hard_errors=final_metrics["hard_errors"]),
        check("REPLAY_PARITY", replay_ok, mismatch_fields=replay_mismatch_fields),
    ]
    req_rules = {"IMMUTABLE_CONSTRAINTS", "COPPER_CONNECTIVITY", "ROUTING_COMPLETENESS", "HARD_CONSTRAINTS", "REPLAY_PARITY"}
    if final_metrics.get("unmeasured_limits"):
        req_rules.add("DECLARED_LIMIT_PROVENANCE")
        rows.append(
            check(
                "DECLARED_LIMIT_PROVENANCE",
                None,
                reason="UNMEASURED_NO_LIMIT_SOURCE",
                items=final_metrics["unmeasured_limits"],
            )
        )
    if final_metrics.get("unmeasured_geometry"):
        req_rules.add("GEOMETRY_COMPARABILITY")
        rows.append(
            check(
                "GEOMETRY_COMPARABILITY",
                None,
                reason="UNSUPPORTED_OR_CORRUPT_GEOMETRY",
                items=final_metrics["unmeasured_geometry"],
            )
        )
    decision = decide("layout", "internal", req_rules, rows, hashes)
    return {
        **decision,
        "ok": decision["passed"],
        "status": "DELIVERED" if decision["passed"] else ("UNMEASURED" if decision["verdict"] == "UNMEASURED" else "INTERMEDIATE_FAIL"),
        "out_path": str(dst),
        "geometry_version": GEOMETRY_FINGERPRINT_VERSION,
        "selected_strategy": best_strategy_id if replay_ok else str(base_strat.get("id", "A_baseline")),
        "rolled_back": rolled_back,
        "replay_mismatch_fields": replay_mismatch_fields,
        "improved_over_baseline": best_strategy_id != str(base_strat.get("id", "A_baseline")) and replay_ok,
        "stop_reason": stop_reason,
        "wall_seconds": round(wall_s, 4),
        "compute_seconds": round(compute_seconds, 4),
        "baseline": baseline_metrics,
        "selected": final_metrics,
        "candidates": records,
    }


def run_ab_benchmark(
    tasks: list[dict[str, Any]],
    *,
    seeds: tuple[int, ...] = (42, 43, 44),
    max_wall_seconds: float = 30.0,
) -> dict[str, Any]:
    """Same-input, same-budget A/B/C comparison across 2/4/6-layer tasks (failures kept in denominator)."""
    arm_defs = {
        "arm_a_single": lambda s: [{"id": "A_baseline", "grid_scale": 1.0, "seed_offset": 0, "with_ground_stitch": False}],
        "arm_b_multi_seed": lambda s: [
            {"id": "B_s0", "grid_scale": 1.0, "seed_offset": 0, "with_ground_stitch": False},
            {"id": "B_s1", "grid_scale": 1.0, "seed_offset": 1, "with_ground_stitch": False},
            {"id": "B_s2", "grid_scale": 1.0, "seed_offset": 2, "with_ground_stitch": False},
        ],
        "arm_c_guided": lambda s: [
            {"id": "C_base", "grid_scale": 1.0, "seed_offset": 0, "with_ground_stitch": False},
            {"id": "C_fine_channel", "grid_scale": 0.8, "seed_offset": 1, "with_ground_stitch": False},
            {"id": "C_stitch_polish", "grid_scale": 0.8, "seed_offset": 2, "with_ground_stitch": True},
        ],
    }

    trials: list[dict[str, Any]] = []
    summary_by_arm: dict[str, dict[str, Any]] = {}

    with tempfile.TemporaryDirectory(prefix="aef-w5-bench-") as tmp_dir:
        tmp = Path(tmp_dir)
        for arm_name, strat_fn in arm_defs.items():
            arm_trials: list[dict[str, Any]] = []
            for task in tasks:
                tid = str(task["id"])
                proj = Path(task["project_path"])
                stackup = task.get("stackup")
                bp = Path(task["board_plan"]) if task.get("board_plan") else None
                vplan = task.get("verification_plan")
                for sd in seeds:
                    out_dir = tmp / f"{arm_name}_{tid}_s{sd}"
                    res = optimize_board_candidates(
                        proj,
                        out_path=out_dir,
                        stackup_code=stackup,
                        board_plan_path=bp,
                        verification_plan=vplan,
                        seed=sd,
                        strategies=strat_fn(sd),
                        max_rounds=len(strat_fn(sd)) - 1,
                        stall_rounds=2,
                        max_wall_seconds=max_wall_seconds,
                        auto_resize_board=bool(task.get("auto_resize_board", True)),
                    )
                    sel = res.get("selected") or {}
                    false_pass = bool(
                        res["passed"]
                        and (
                            not sel
                            or sel.get("hard_errors", 1) > 0
                            or sel.get("unrouted_count", 0) > 0
                            or sel.get("copper_open_nets")
                            or sel.get("copper_short_groups")
                            or not sel.get("connectivity_verified", False)
                            or sel.get("unmeasured_connectivity")
                            or sel.get("immutable_violations")
                            or sel.get("unmeasured_limits")
                            or sel.get("unmeasured_geometry")
                        )
                    )
                    rec = {
                        "arm": arm_name,
                        "task": tid,
                        "layers": task.get("layers"),
                        "seed": sd,
                        "passed": res["passed"],
                        "false_pass": false_pass,
                        "selected_strategy": res.get("selected_strategy"),
                        "improved": bool(res.get("improved_over_baseline", False)),
                        "hard_errors": sel.get("hard_errors", 1),
                        "unrouted_count": sel.get("unrouted_count", 0),
                        "total_track_length_mil": sel.get("total_track_length_mil", 0.0),
                        "warnings_total": sel.get("warnings_total", 0),
                        "wall_seconds": res["wall_seconds"],
                        "compute_seconds": res["compute_seconds"],
                    }
                    arm_trials.append(rec)
                    trials.append(rec)

            n = len(arm_trials)
            pass_cnt = sum(1 for r in arm_trials if r["passed"])
            false_passes = sum(1 for r in arm_trials if r["false_pass"])
            summary_by_arm[arm_name] = {
                "trials": n,
                "passed_count": pass_cnt,
                "pass_rate": round(pass_cnt / n, 4) if n else 0.0,
                "false_passes": false_passes,
                "avg_track_length_mil": round(sum(r["total_track_length_mil"] for r in arm_trials) / n, 2) if n else 0.0,
                "avg_warnings": round(sum(r["warnings_total"] for r in arm_trials) / n, 2) if n else 0.0,
                "total_wall_seconds": round(sum(r["wall_seconds"] for r in arm_trials), 3),
                "total_compute_seconds": round(sum(r["compute_seconds"] for r in arm_trials), 3),
            }

    return {
        "schema": "agent-eda-flow/w5-ab-benchmark/v1",
        "total_trials": len(trials),
        "false_passes_total": sum(v["false_passes"] for v in summary_by_arm.values()),
        "summary_by_arm": summary_by_arm,
        "trials": trials,
    }


# ---------------------------------------------------------------------------
# v6.5 Fixed-Budget Structurally Distinct Multi-Candidate Exploration
# ---------------------------------------------------------------------------

DISTINCT_EXPLORATION_SCHEMA = "agent-eda-flow/distinct-candidate-exploration/v1"

STRUCTURAL_AXES: tuple[str, ...] = (
    "placement_or_rotation",
    "fanout_edge",
    "corridor_layer_plan",
    "package_selection",
    "stackup_family",
    "decoupling_strategy",
)

DEFAULT_DISTINCT_CANDIDATES: tuple[dict[str, Any], ...] = (
    {
        "id": "C0_baseline_arch",
        "grid_scale": 1.0,
        "with_ground_stitch": False,
        "compact": False,
        "dual_side": False,
    },
    {
        "id": "C1_fine_corridor_grid",
        "grid_scale": 0.8,
        "with_ground_stitch": False,
        "compact": False,
        "dual_side": False,
    },
    {
        "id": "C2_ground_stitch_reference",
        "grid_scale": 1.0,
        "with_ground_stitch": True,
        "compact": False,
        "dual_side": False,
    },
    {
        "id": "C3_compact_placement",
        "grid_scale": 0.8,
        "with_ground_stitch": True,
        "compact": True,
        "dual_side": False,
    },
)

_POWER_OR_GND_NET_RE = re.compile(
    r"^(?:GND|AGND|DGND|PGND|VSS|VSSA|EARTH|GNDA|GNDD|"
    r"VDD|VCC|AVDD|AVCC|DVDD|PVDD|VBAT|VBUS|VSYS|VIN|VOUT|PWR|"
    r"3V3|5V|1V8|1V2|1V1|0V8|24V|12V)(?:$|_|\d)",
    re.IGNORECASE,
)

_PROCESS_COST_TIER_BY_LAYERS: dict[int, int] = {
    2: 1,
    4: 2,
    6: 4,
    8: 6,
    10: 8,
    12: 10,
}

_NON_STRUCTURAL_KEYS = frozenset(
    {
        "id",
        "candidate_id",
        "name",
        "label",
        "description",
        "notes",
        "seed",
        "seed_offset",
        "random_seed",
        "rng_seed",
    }
)


def _canonicalize_nested(val: Any) -> Any:
    if isinstance(val, Mapping):
        return {str(k): _canonicalize_nested(val[k]) for k in sorted(val, key=str)}
    if isinstance(val, (list, tuple)):
        return [_canonicalize_nested(v) for v in val]
    if isinstance(val, set):
        return sorted(_canonicalize_nested(v) for v in val)
    if isinstance(val, float):
        return round(val, 4)
    return val


def compute_candidate_structural_signature(candidate_spec: Mapping[str, Any]) -> dict[str, Any]:
    """Compute a deterministic architectural structural signature, ignoring seed/id-only metadata.

    Two candidates that differ ONLY by `seed`, `seed_offset`, or `id` produce the EXACT same
    `structural_signature`, enabling strict deduplication of seed-only clones.
    """
    spec = dict(candidate_spec)
    extra_struct = dict(spec.get("structural_params") or {}) if isinstance(spec.get("structural_params"), Mapping) else {}

    def _pick(*keys: str) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k in keys:
            if k in spec and spec[k] is not None:
                out[k] = _canonicalize_nested(spec[k])
            elif k in extra_struct and extra_struct[k] is not None:
                out[k] = _canonicalize_nested(extra_struct[k])
        return out

    axes_payload: dict[str, Any] = {
        "placement_or_rotation": _pick(
            "placements",
            "rotations",
            "rotation_deg",
            "module_orientations",
            "placement_mode",
            "placement_strategy",
            "compact",
            "dual_side",
        ),
        "fanout_edge": _pick(
            "fanout_edges",
            "preferred_exit_edges",
            "bga_fanout_mode",
            "exit_edge",
        ),
        "corridor_layer_plan": _pick(
            "routing_layers",
            "plane_layers",
            "preferred_bus_layers",
            "corridor_plan",
            "layer_plan",
            "grid_scale",
            "with_ground_stitch",
        ),
        "package_selection": _pick(
            "package_overrides",
            "package_family",
            "passive_package",
            "package_swaps",
        ),
        "stackup_family": _pick(
            "stackup_code",
            "stackup",
            "layers",
            "layer_count",
            "bga_vippo",
        ),
        "decoupling_strategy": _pick(
            "allow_pocket_release",
            "decoupling_mode",
            "decoupling_strategy",
        ),
    }

    # Include any custom structural keys explicitly provided in `structural_params` not already captured
    known_subkeys = {k for sub in axes_payload.values() for k in sub}
    unmapped_struct = {
        str(k): _canonicalize_nested(v)
        for k, v in extra_struct.items()
        if k not in known_subkeys and k not in _NON_STRUCTURAL_KEYS and v is not None
    }
    if unmapped_struct:
        axes_payload["extra_structural"] = unmapped_struct

    non_empty_axes = [ax for ax, val in axes_payload.items() if val]
    return {
        "structural_signature": digest(axes_payload),
        "axes_payload": axes_payload,
        "active_axes": non_empty_axes,
    }


def diff_structural_axes(
    base_axes: Mapping[str, Any],
    cand_axes: Mapping[str, Any],
) -> list[str]:
    """Return sorted architectural axes that structurally differ between two candidate signatures."""
    all_keys = sorted(set(base_axes) | set(cand_axes))
    return [k for k in all_keys if base_axes.get(k) != cand_axes.get(k)]


def _detect_pour_masked_unrouted_signals(pcb: ParsedPcb) -> list[str]:
    """Detect non-power/non-GND signal nets whose connectivity relies ONLY on a copper pour/plane.

    Never allows a copper pour to hide unrouted true signal pins!
    """
    from dataclasses import replace as _dc_replace

    if not pcb.pours and not getattr(pcb, "fills", ()):
        return []
    sig_nets: set[str] = set()
    pad_counts: dict[str, int] = {}
    for comp in pcb.components.values():
        for p in comp.pads:
            n = (p.net or "").strip()
            if _is_electrical_net(n) and not _POWER_OR_GND_NET_RE.match(n):
                pad_counts[n] = pad_counts.get(n, 0) + 1
    sig_nets = {n for n, cnt in pad_counts.items() if cnt >= 2}
    if not sig_nets:
        return []

    # Re-evaluate physical copper connectivity with pours stripped for signal nets
    no_pour_pcb = _dc_replace(pcb, pours=[], fills=[])
    conn_no_pour = verify_candidate_copper_connectivity(no_pour_pcb, pcb, sig_nets)
    return sorted({item["net"] for item in conn_no_pour["open_nets"] if item["net"] in sig_nets})


def _detect_pcb_half_diff_violations(
    pcb: ParsedPcb,
    unrouted_signal_nets: set[str],
) -> list[dict[str, Any]]:
    """Detect both pad-level unpaired differential nets and routed half-diff pairs."""
    from .interface_topology import find_diff_pair_map

    pad_net_counts: dict[str, int] = {}
    for comp in pcb.components.values():
        for p in comp.pads:
            n = (p.net or "").strip()
            if _is_electrical_net(n):
                pad_net_counts[n] = pad_net_counts.get(n, 0) + 1
    track_nets = {(t.net or "").strip() for t in pcb.tracks if (t.net or "").strip()}

    pairs_map, pad_half = find_diff_pair_map(sorted(pad_net_counts))
    violations: list[dict[str, Any]] = []
    for hv in pad_half:
        violations.append(
            {
                "code": "HALF_DIFF_PAIR",
                "severity": "error",
                "stem": hv["stem"],
                "net": hv["present_net"],
                "present_members": [hv["present_net"]],
                "missing_members": [hv["expected_mate"]],
                "message": (
                    f"Differential pair '{hv['stem']}' has only '{hv['present_net']}' "
                    f"(missing mate '{hv['expected_mate']}')."
                ),
            }
        )

    for stem, (p_net, n_net) in sorted(pairs_map.items()):
        if not p_net or not n_net:
            continue
        if pad_net_counts.get(p_net, 0) < 2 or pad_net_counts.get(n_net, 0) < 2:
            continue
        p_routed = (p_net in track_nets) and (p_net not in unrouted_signal_nets)
        n_routed = (n_net in track_nets) and (n_net not in unrouted_signal_nets)
        if p_routed != n_routed:
            routed_leg = p_net if p_routed else n_net
            unrouted_leg = n_net if p_routed else p_net
            violations.append(
                {
                    "code": "HALF_DIFF_PAIR",
                    "severity": "error",
                    "stem": stem,
                    "net": unrouted_leg,
                    "present_members": [routed_leg],
                    "missing_members": [unrouted_leg],
                    "routed_half_diff": True,
                    "message": (
                        f"Differential pair '{stem}' is half-routed: '{routed_leg}' is routed "
                        f"while mate '{unrouted_leg}' is unrouted."
                    ),
                }
            )
    return violations


def _detect_layer_role_violations(pcb: ParsedPcb, board_plan: Any | None) -> list[dict[str, Any]]:
    """Detect signal tracks illegally routed on declared plane layers."""
    if board_plan is None:
        return []
    plane_layers = {int(lid) for lid in (getattr(board_plan, "plane_layers", ()) or ())}
    if not plane_layers:
        return []
    violations: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for t in pcb.tracks:
        net = (t.net or "").strip()
        if int(t.layer_id) in plane_layers and not _POWER_OR_GND_NET_RE.match(net):
            key = (net, int(t.layer_id))
            if key in seen:
                continue
            seen.add(key)
            violations.append(
                {
                    "code": "LAYER_ROLE_CONFLICT",
                    "severity": "error",
                    "net": net,
                    "layer_id": int(t.layer_id),
                    "message": f"Signal net '{net}' has copper track routed on declared PLANE layer {t.layer_id}.",
                }
            )
    return violations


def evaluate_distinct_candidate_metrics(
    project_dir: Path,
    *,
    baseline_pcb: ParsedPcb,
    frozen_required_nets: set[str],
    vplan: dict[str, Any] | None = None,
    build_meta: Mapping[str, Any] | None = None,
    candidate_spec: Mapping[str, Any] | None = None,
    board_plan: Any | None = None,
    allow_outline_resize: bool = False,
) -> dict[str, Any]:
    """Re-read candidate from disk and measure hard gates, objective quality (`board_views`), and cost."""
    from .board_views import measure_routing_quality

    meta = dict(build_meta or {})
    spec = dict(candidate_spec or {})
    pcb = parse_pcb_from_docs(load_project_docs(project_dir))
    base_meas = measure_board_candidate(
        project_dir,
        baseline_pcb=baseline_pcb,
        frozen_required_nets=frozen_required_nets,
        vplan=vplan,
        layout_res=meta.get("layout_res"),
        allow_outline_resize=allow_outline_resize,
    )
    rq = measure_routing_quality(pcb)

    # Anti-pour-masking check for true signal nets
    air_sig_info = (rq.get("engineering_readability") or {}).get("unrouted_signals") or {}
    unrouted_sig_by_air = int(air_sig_info.get("unrouted_signal_net_count", 0))
    pour_masked_sigs = _detect_pour_masked_unrouted_signals(pcb)
    open_sig_nets = {
        n for n in base_meas.get("unrouted_required_nets", ()) if not _POWER_OR_GND_NET_RE.match(n)
    } | set(pour_masked_sigs)
    unrouted_signals = max(unrouted_sig_by_air, len(open_sig_nets), int(meta.get("unrouted_signals", 0)))

    # Hard gates: shorts, half-diff, P4/body collisions, layer-role conflicts
    shorts = len(base_meas.get("copper_short_groups") or ()) + int(meta.get("extra_shorts", 0))
    half_diff_viols = _detect_pcb_half_diff_violations(pcb, open_sig_nets)
    half_diff_cnt = max(len(half_diff_viols), int(meta.get("half_diff_violations", 0)))

    pcb_audit_res = audit_pcb_file(project_dir)
    p4_findings_disk = [
        f
        for f in (pcb_audit_res.get("findings") or [])
        if str(f.get("gate") or "") in {"P4_SMD_TOMBSTONE_DAM", "P4_SMALL_SMD_VIA_IN_PAD"}
    ]
    p4_from_disk = len(p4_findings_disk)
    p4_err_from_disk = sum(1 for f in p4_findings_disk if str(f.get("severity") or "").lower() == "error")
    dec_rep = meta.get("decoupling_report") if isinstance(meta.get("decoupling_report"), Mapping) else None
    p4_from_dec = 1 if (dec_rep is not None and dec_rep.get("p4_all_caps_clean") is False) else 0
    p4_or_body = (
        max(p4_from_disk, int(meta.get("p4_violations", 0)), p4_from_dec)
        + int(meta.get("body_collisions", 0))
    )

    layer_role_viols = _detect_layer_role_violations(pcb, board_plan)
    layer_role_cnt = max(len(layer_role_viols), int(meta.get("layer_role_violations", 0)))

    immut_cnt = len(base_meas.get("immutable_violations") or ())
    other_hard = max(
        0,
        int(base_meas.get("hard_errors", 0))
        - immut_cnt
        - len(base_meas.get("copper_short_groups") or ())
        - int(base_meas.get("unrouted_count", 0))
        - p4_err_from_disk,
    )
    unmeasured_cnt = (
        len(base_meas.get("unmeasured_connectivity") or ())
        + len(base_meas.get("unmeasured_limits") or ())
        + len(base_meas.get("unmeasured_geometry") or ())
        + (0 if base_meas.get("connectivity_verified", True) else 1)
    )
    hard_passed = bool(
        immut_cnt == 0
        and unrouted_signals == 0
        and int(base_meas.get("unrouted_count", 0)) == 0
        and shorts == 0
        and half_diff_cnt == 0
        and p4_or_body == 0
        and layer_role_cnt == 0
        and other_hard == 0
        and unmeasured_cnt == 0
    )

    # Objective Routing / Timing / Decoupling quality
    timing_reps = list(meta.get("timing_reports") or ())
    timing_fails = sum(
        1
        for tr in timing_reps
        if isinstance(tr, Mapping)
        and (tr.get("fallback_to_trunk_required") or str(tr.get("status") or "").upper() == "FAIL")
    )
    timing_fails += int(meta.get("timing_failures", 0))

    cong_fb = list(meta.get("congestion_feedback") or ())
    inversions = sum(
        int(fb.get("order_inversions", 0)) + int(fb.get("crossing_pairs", 0))
        for fb in cong_fb
        if isinstance(fb, Mapping)
    )
    inversions += int(meta.get("order_inversions", 0)) + int(meta.get("flyline_crossing_pairs", 0))
    # Also include board_views bundling order inversions if measured
    bundling = rq.get("bundling_order") or {}
    for bgrp in bundling.get("bus_groups") or ():
        if isinstance(bgrp, Mapping):
            inversions += int(bgrp.get("order_inversions") or 0)

    p2p = (rq.get("flow_smoothness") or {}).get("point_to_point") or {}
    p95_detour = p2p.get("p95_detour_ratio")
    if p95_detour is None:
        p95_detour = meta.get("p2p_p95_detour_ratio", 1.0)
    p95_detour_f = round(float(p95_detour), 4)

    worst_loop_mm: float | None = None
    if dec_rep is not None and isinstance(dec_rep.get("worst_domain"), Mapping):
        wl = dec_rep["worst_domain"].get("worst_loop_mm")
        if wl is not None:
            worst_loop_mm = float(wl)
    if worst_loop_mm is None and meta.get("worst_decoupling_loop_mm") is not None:
        worst_loop_mm = float(meta["worst_decoupling_loop_mm"])
    if worst_loop_mm is None:
        pdoms = (rq.get("layout_decoupling") or {}).get("power_domains") or []
        measured_d = [
            float(d["worst_pin_to_cap_mm"])
            for d in pdoms
            if isinstance(d, Mapping) and d.get("worst_pin_to_cap_mm") is not None
        ]
        worst_loop_mm = max(measured_d) if measured_d else 0.0

    silk_info = (rq.get("engineering_readability") or {}).get("silkscreen") or {}
    silk_collisions = int(silk_info.get("silk_over_pad_count", 0)) + int(silk_info.get("silk_over_via_count", 0))

    # Cost / manufacturability metrics (preserving low-cost 2L/4L!)
    cu_layers = active_copper_layers(pcb)
    eff_layers = int(spec.get("layers") or spec.get("layer_count") or len(cu_layers) or 2)
    st_code = str(spec.get("stackup_code") or spec.get("stackup") or "") or None
    if st_code:
        try:
            from .stackup_resolver import resolve_stackup

            eff_layers = resolve_stackup(stackup_code=st_code).layer_count
        except ValueError:
            pass
    proc_tier = _PROCESS_COST_TIER_BY_LAYERS.get(eff_layers, eff_layers)
    vippo_used = bool(spec.get("bga_vippo") or meta.get("vippo_used", False))
    pkg_text = json.dumps(spec.get("package_overrides") or spec.get("passive_package") or "").upper()
    small_passive_tier = 1 if "0201" in pkg_text else int(meta.get("small_passive_tier", 0))

    return {
        "geometry_sha256": base_meas["geometry_sha256"],
        "project_files_sha256": base_meas["project_files_sha256"],
        "base_metrics": base_meas,
        "stackup_physics_infeasible": bool(meta.get("stackup_physics_infeasible", False)),
        "pour_masked_signals": pour_masked_sigs,
        "half_diff_details": half_diff_viols,
        "layer_role_details": layer_role_viols,
        "hard_gates": {
            "passed": hard_passed,
            "immutable_violations": immut_cnt,
            "unrouted_signals": unrouted_signals,
            "unrouted_total": int(base_meas.get("unrouted_count", 0)),
            "shorts": shorts,
            "half_diff_violations": half_diff_cnt,
            "p4_or_body_collisions": p4_or_body,
            "layer_role_violations": layer_role_cnt,
            "other_hard_errors": other_hard,
            "unmeasured_count": unmeasured_cnt,
        },
        "quality_metrics": {
            "timing_failures": timing_fails,
            "order_inversions_and_crossings": inversions,
            "p2p_p95_detour_ratio": p95_detour_f,
            "worst_decoupling_loop_mm": round(float(worst_loop_mm), 3),
            "return_path_risk_count": int(base_meas.get("return_path_risk_count", 0)),
            "critical_via_count": int(base_meas.get("critical_via_count", 0)),
            "total_track_length_mil": round(float(base_meas.get("total_track_length_mil", 0.0)), 3),
            "silk_collisions": silk_collisions,
            "warnings_total": int(base_meas.get("warnings_total", 0)),
            "signal_routed_ratio": float(air_sig_info.get("signal_routed_ratio", 1.0)),
        },
        "cost_metrics": {
            "layer_count": eff_layers,
            "stackup_code": st_code,
            "process_cost_tier": proc_tier,
            "vippo_used": vippo_used,
            "small_passive_tier": small_passive_tier,
        },
    }


def rank_distinct_candidate_key(
    eval_entry: Mapping[str, Any],
    *,
    length_epsilon_mil: float = 5.0,
) -> tuple[Any, ...]:
    """Strict 3-tier lexicographic key (smaller tuple is strictly better):
      Tier 0: Hard engineering gates (0 unrouted signals, 0 shorts, 0 half-diff, 0 P4/body, 0 layer-role)
      Tier 1: Objective routing/timing/decoupling quality (`board_views` + `decoupling_report`)
      Tier 2: Cost / manufacturability (low-cost 2L/4L preferred over pricier stacks)
    """
    hg = eval_entry["hard_gates"]
    qm = eval_entry["quality_metrics"]
    cm = eval_entry["cost_metrics"]
    len_bucket = round(float(qm["total_track_length_mil"]) / max(0.1, float(length_epsilon_mil)))
    tier0_hard = (
        0 if hg["passed"] else 1,
        int(hg["immutable_violations"]),
        int(hg["shorts"]),
        int(hg["half_diff_violations"]),
        int(hg["p4_or_body_collisions"]),
        int(hg["layer_role_violations"]),
        int(hg["unrouted_signals"]),
        int(hg.get("unrouted_total", hg["unrouted_signals"])),
        int(hg["other_hard_errors"]),
        int(hg["unmeasured_count"]),
    )
    tier1_quality = (
        int(qm["timing_failures"]),
        int(qm["order_inversions_and_crossings"]),
        round(float(qm["p2p_p95_detour_ratio"]), 3),
        round(float(qm["worst_decoupling_loop_mm"]), 3),
        int(qm["return_path_risk_count"]),
        int(qm["critical_via_count"]),
        len_bucket,
        int(qm["silk_collisions"]),
        int(qm["warnings_total"]),
    )
    tier2_cost = (
        int(cm["layer_count"]),
        int(cm["process_cost_tier"]),
        1 if cm["vippo_used"] else 0,
        int(cm["small_passive_tier"]),
    )
    return (tier0_hard, tier1_quality, tier2_cost)


def compare_distinct_candidates(
    incumbent: Mapping[str, Any],
    candidate: Mapping[str, Any],
    *,
    forbid_unnecessary_layer_upgrade: bool = True,
    length_epsilon_mil: float = 5.0,
) -> dict[str, Any]:
    """Lexicographically compare a structurally distinct candidate against the current incumbent."""
    cand_hg = candidate["hard_gates"]
    inc_hg = incumbent["hard_gates"]
    cand_cm = candidate["cost_metrics"]
    inc_cm = incumbent["cost_metrics"]

    if cand_hg["immutable_violations"] > 0:
        return {
            "better": False,
            "decision": "ROLLBACK",
            "reason": "IMMUTABLE_VIOLATION",
            "rolled_back": True,
        }

    # Hard gate regression check -> immediate rollback
    if inc_hg["passed"] and not cand_hg["passed"]:
        return {
            "better": False,
            "decision": "ROLLBACK",
            "reason": "REGRESSED_HARD_GATES",
            "rolled_back": True,
        }

    # Never trade one hard defect for a new cross-net short or any regressed safety/integrity gate!
    if int(cand_hg["shorts"]) > int(inc_hg["shorts"]):
        return {
            "better": False,
            "decision": "ROLLBACK",
            "reason": "INTRODUCED_SHORT_CIRCUIT",
            "rolled_back": True,
        }
    for gate_k in (
        "half_diff_violations",
        "p4_or_body_collisions",
        "layer_role_violations",
        "unmeasured_count",
    ):
        if int(cand_hg.get(gate_k, 0)) > int(inc_hg.get(gate_k, 0)):
            return {
                "better": False,
                "decision": "ROLLBACK",
                "reason": f"REGRESSED_HARD_GATE:{gate_k}",
                "rolled_back": True,
            }

    # Low-cost 2L/4L stackup protection: never force unnecessary layer upgrade when 2L/4L passes cleanly!
    if (
        forbid_unnecessary_layer_upgrade
        and inc_hg["passed"]
        and int(inc_cm["layer_count"]) <= 4
        and int(cand_cm["layer_count"]) > int(inc_cm["layer_count"])
        and not bool(candidate.get("stackup_physics_infeasible", False))
    ):
        return {
            "better": False,
            "decision": "REJECT",
            "reason": "UNNECESSARY_STACKUP_UPGRADE_ON_LOW_COST_BOARD",
            "rolled_back": True,
        }

    inc_k = rank_distinct_candidate_key(incumbent, length_epsilon_mil=length_epsilon_mil)
    cand_k = rank_distinct_candidate_key(candidate, length_epsilon_mil=length_epsilon_mil)

    if cand_k[0] < inc_k[0]:
        return {
            "better": True,
            "decision": "ACCEPT",
            "reason": "IMPROVED_HARD_GATES",
            "rolled_back": False,
        }
    if cand_k[0] > inc_k[0]:
        return {
            "better": False,
            "decision": "ROLLBACK",
            "reason": "WORSE_HARD_GATES",
            "rolled_back": True,
        }
    if cand_k[1] < inc_k[1]:
        return {
            "better": True,
            "decision": "ACCEPT",
            "reason": "IMPROVED_OBJECTIVE_QUALITY",
            "rolled_back": False,
        }
    if cand_k[1] > inc_k[1]:
        return {
            "better": False,
            "decision": "ROLLBACK",
            "reason": "REGRESSED_OBJECTIVE_QUALITY",
            "rolled_back": True,
        }
    if cand_k[2] < inc_k[2]:
        return {
            "better": True,
            "decision": "ACCEPT",
            "reason": "IMPROVED_COST_MANUFACTURABILITY",
            "rolled_back": False,
        }
    return {
        "better": False,
        "decision": "KEEP_INCUMBENT",
        "reason": "TIE_OR_HIGHER_COST",
        "rolled_back": False,
    }


def explore_distinct_design_candidates(
    project_path: Path,
    *,
    out_path: Path,
    candidates: Sequence[Mapping[str, Any]] | None = None,
    candidate_builder: Callable[[Path, Path, Mapping[str, Any]], dict[str, Any]] | None = None,
    verification_plan: dict[str, Any] | Path | str | None = None,
    board_plan_path: Path | None = None,
    stackup_code: str | None = None,
    max_candidates: int = 6,
    time_budget_s: float = 90.0,
    reject_seed_only_duplicates: bool = True,
    continue_after_first_pass: bool = True,
    forbid_unnecessary_layer_upgrade: bool = True,
    engine: str = "builtin",
    grid_mil: float = 15.0,
    seed: int = 42,
    auto_resize_board: bool = True,
    replay_verify: bool = True,
    simulate_drift_hook: Callable[[Path], None] | None = None,
) -> dict[str, Any]:
    """Fixed-budget structurally distinct multi-candidate exploration with lexicographic selection & ledger.

    Guarantees:
      1. Rejects seed-only clones sharing identical structural signatures (`reject_seed_only_duplicates=True`);
      2. Does NOT stop at the first feasible pass while remaining budget allows exploring distinct architectures
         (`continue_after_first_pass=True`);
      3. Strictly ranks hard gates -> objective routing/timing/decoupling quality -> cost/manufacturability,
         never forcing unnecessary layer upgrades on low-cost 2L/4L boards;
      4. Rolls back immediately on regression and records every tried/rejected/rolled-back candidate in `candidate_ledger`.
    """
    t_start = time.perf_counter()
    src = Path(project_path).resolve()
    if src.is_file() and src.suffix.lower() == ".eprj3":
        src = src.parent
    dst = Path(out_path).resolve()
    if dst.is_relative_to(src) or src.is_relative_to(dst):
        raise ValueError("Distinct candidate explorer output directory must be separate from source project.")

    eff_max_cands = max(1, int(max_candidates))
    eff_time_budget = max(0.1, float(time_budget_s))
    vplan = load_verification_plan(verification_plan)
    bp = load_board_plan(board_plan_path) if board_plan_path else None
    eff_stackup = stackup_code or (bp.stackup if bp else "JLC04161H-7628")

    baseline_files = project_files(src)
    baseline_files_sha = digest(baseline_files)
    baseline_pcb = parse_pcb_from_docs(load_project_docs(src))
    explicit_req = ((vplan or {}).get("immutable") or {}).get("required_connected_nets") or None
    frozen_required = _required_nets_from_pcb(baseline_pcb, explicit_req)
    allow_resize = bool(
        auto_resize_board
        and board_plan_path is None
        and not ((vplan or {}).get("immutable") or {}).get("preserve_outline", False)
    )

    cand_specs = [dict(c) for c in (candidates if candidates is not None else DEFAULT_DISTINCT_CANDIDATES)]
    if not cand_specs:
        raise ValueError("Provide at least one candidate specification.")

    candidate_ledger: list[dict[str, Any]] = []
    seen_struct_sigs: dict[str, str] = {}
    base_axes_payload: dict[str, Any] | None = None
    evaluated_count = 0
    rejected_dup_count = 0
    rollback_count = 0
    first_pass_cid: str | None = None
    continued_past_first_pass = False
    stop_reason = "ALL_CANDIDATES_EVALUATED"

    with tempfile.TemporaryDirectory(prefix="aef-v65-explore-") as tmp_root:
        root = Path(tmp_root)
        winner_dir: Path | None = None
        winner_eval: dict[str, Any] | None = None
        winner_cid: str | None = None
        winner_struct_sig: str | None = None
        winner_diff_axes: list[str] = []

        for idx, cspec in enumerate(cand_specs):
            cid = str(cspec.get("id") or cspec.get("candidate_id") or f"cand_{idx}")
            struct_info = compute_candidate_structural_signature(cspec)
            sig = struct_info["structural_signature"]

            if base_axes_payload is None:
                base_axes_payload = struct_info["axes_payload"]
            diff_axes = diff_structural_axes(base_axes_payload, struct_info["axes_payload"])

            # 1. Seed-only duplicate guard BEFORE consuming evaluation budget
            if reject_seed_only_duplicates and sig in seen_struct_sigs:
                rejected_dup_count += 1
                candidate_ledger.append(
                    {
                        "candidate_id": cid,
                        "index": idx,
                        "evaluated": False,
                        "status": "REJECTED_SEED_ONLY_DUPLICATE",
                        "decision": "REJECT",
                        "reason": "IDENTICAL_STRUCTURAL_SIGNATURE_SEED_ONLY_CLONE",
                        "duplicate_of": seen_struct_sigs[sig],
                        "structural_signature": sig,
                        "structural_diff_axes": [],
                        "hard_gates": None,
                        "quality_metrics": None,
                        "cost_metrics": None,
                        "rolled_back": False,
                        "elapsed_s": 0.0,
                    }
                )
                continue

            # 2. Fixed evaluation budget guards
            if evaluated_count >= eff_max_cands:
                stop_reason = "MAX_CANDIDATES_REACHED"
                candidate_ledger.append(
                    {
                        "candidate_id": cid,
                        "index": idx,
                        "evaluated": False,
                        "status": "SKIPPED_BUDGET_EXHAUSTED",
                        "decision": "SKIP",
                        "reason": "MAX_CANDIDATES_REACHED",
                        "structural_signature": sig,
                        "structural_diff_axes": diff_axes,
                        "hard_gates": None,
                        "quality_metrics": None,
                        "cost_metrics": None,
                        "rolled_back": False,
                        "elapsed_s": 0.0,
                    }
                )
                continue
            if (time.perf_counter() - t_start) >= eff_time_budget and evaluated_count > 0:
                stop_reason = "TIME_BUDGET_EXHAUSTED"
                candidate_ledger.append(
                    {
                        "candidate_id": cid,
                        "index": idx,
                        "evaluated": False,
                        "status": "SKIPPED_BUDGET_EXHAUSTED",
                        "decision": "SKIP",
                        "reason": "TIME_BUDGET_EXHAUSTED",
                        "structural_signature": sig,
                        "structural_diff_axes": diff_axes,
                        "hard_gates": None,
                        "quality_metrics": None,
                        "cost_metrics": None,
                        "rolled_back": False,
                        "elapsed_s": 0.0,
                    }
                )
                continue

            seen_struct_sigs[sig] = cid
            cand_dir = root / f"cand_{idx}_{re.sub(r'[^A-Za-z0-9_.-]+', '_', cid)}"
            if first_pass_cid is not None:
                continued_past_first_pass = True

            t_c0 = time.perf_counter()
            try:
                if callable(candidate_builder):
                    build_meta = dict(candidate_builder(src, cand_dir, cspec) or {})
                else:
                    cand_stack = str(cspec.get("stackup_code") or cspec.get("stackup") or eff_stackup)
                    cand_grid = max(1.0, float(grid_mil) * float(cspec.get("grid_scale", 1.0)))
                    cand_seed = int(cspec.get("seed", seed + int(cspec.get("seed_offset", idx))))
                    lres = run_autonomous_layout(
                        src,
                        out_path=cand_dir,
                        stackup_code=cand_stack,
                        engine=engine,
                        grid_mil=cand_grid,
                        seed=cand_seed,
                        auto_resize_board=allow_resize,
                        board_plan_path=board_plan_path,
                        with_ground_stitch=bool(cspec.get("with_ground_stitch", False)),
                        compact=bool(cspec.get("compact", False)),
                        dual_side=bool(cspec.get("dual_side", False)),
                    )
                    build_meta = {"layout_res": lres}

                if not cand_dir.exists() or not any(cand_dir.rglob("*.epcb2")):
                    raise RuntimeError(f"Candidate '{cid}' produced no readable PCB document in {cand_dir}.")

                eval_res = evaluate_distinct_candidate_metrics(
                    cand_dir,
                    baseline_pcb=baseline_pcb,
                    frozen_required_nets=frozen_required,
                    vplan=vplan,
                    build_meta=build_meta,
                    candidate_spec=cspec,
                    board_plan=bp,
                    allow_outline_resize=allow_resize,
                )
            except Exception as exc:
                dt = round(time.perf_counter() - t_c0, 4)
                evaluated_count += 1
                rollback_count += 1
                candidate_ledger.append(
                    {
                        "candidate_id": cid,
                        "index": idx,
                        "evaluated": True,
                        "status": "ERROR_ROLLED_BACK",
                        "decision": "ROLLBACK",
                        "reason": f"{type(exc).__name__}:{exc}",
                        "structural_signature": sig,
                        "structural_diff_axes": diff_axes,
                        "hard_gates": None,
                        "quality_metrics": None,
                        "cost_metrics": None,
                        "rolled_back": True,
                        "elapsed_s": dt,
                    }
                )
                continue

            dt = round(time.perf_counter() - t_c0, 4)
            evaluated_count += 1
            if first_pass_cid is None and eval_res["hard_gates"]["passed"]:
                first_pass_cid = cid

            if winner_eval is None:
                winner_dir = cand_dir
                winner_eval = eval_res
                winner_cid = cid
                winner_struct_sig = sig
                winner_diff_axes = diff_axes
                candidate_ledger.append(
                    {
                        "candidate_id": cid,
                        "index": idx,
                        "evaluated": True,
                        "status": "ACCEPTED_INITIAL_INCUMBENT",
                        "decision": "ACCEPT",
                        "reason": "INITIAL_CANDIDATE",
                        "structural_signature": sig,
                        "structural_diff_axes": diff_axes,
                        "geometry_sha256": eval_res["geometry_sha256"],
                        "hard_gates": eval_res["hard_gates"],
                        "quality_metrics": eval_res["quality_metrics"],
                        "cost_metrics": eval_res["cost_metrics"],
                        "rolled_back": False,
                        "elapsed_s": dt,
                    }
                )
            else:
                cmp = compare_distinct_candidates(
                    winner_eval,
                    eval_res,
                    forbid_unnecessary_layer_upgrade=forbid_unnecessary_layer_upgrade,
                )
                if cmp["better"]:
                    winner_dir = cand_dir
                    winner_eval = eval_res
                    winner_cid = cid
                    winner_struct_sig = sig
                    winner_diff_axes = diff_axes
                    status_lbl = "ACCEPTED_NEW_WINNER"
                else:
                    if cmp["rolled_back"]:
                        rollback_count += 1
                    status_lbl = "ROLLED_BACK" if cmp["rolled_back"] else "REJECTED_INFERIOR"
                candidate_ledger.append(
                    {
                        "candidate_id": cid,
                        "index": idx,
                        "evaluated": True,
                        "status": status_lbl,
                        "decision": cmp["decision"],
                        "reason": cmp["reason"],
                        "structural_signature": sig,
                        "structural_diff_axes": diff_axes,
                        "geometry_sha256": eval_res["geometry_sha256"],
                        "hard_gates": eval_res["hard_gates"],
                        "quality_metrics": eval_res["quality_metrics"],
                        "cost_metrics": eval_res["cost_metrics"],
                        "rolled_back": bool(cmp["rolled_back"]),
                        "elapsed_s": dt,
                    }
                )

            if not continue_after_first_pass and first_pass_cid is not None:
                stop_reason = "FIRST_PASS_FOUND"
                break

        if winner_dir is None or winner_eval is None:
            wall_s = round(time.perf_counter() - t_start, 4)
            return {
                "schema": DISTINCT_EXPLORATION_SCHEMA,
                "verdict": "FAIL",
                "passed": False,
                "ok": False,
                "status": "ALL_CANDIDATES_FAILED",
                "out_path": None,
                "winner_candidate_id": None,
                "winner_structural_signature": None,
                "winner_structural_diff_axes": [],
                "winner_hard_gates": None,
                "winner_quality_metrics": None,
                "winner_cost_metrics": None,
                "first_pass_candidate_id": None,
                "continued_past_first_pass": False,
                "stop_reason": stop_reason,
                "budget": {
                    "max_candidates": eff_max_cands,
                    "evaluated_candidates": evaluated_count,
                    "rejected_seed_only_duplicates": rejected_dup_count,
                    "time_budget_s": eff_time_budget,
                    "wall_seconds": wall_s,
                },
                "rollback_count": rollback_count,
                "candidate_ledger": candidate_ledger,
                "source_baseline_sha256": baseline_files_sha,
            }

        # Replay verification on winner copy
        replay_ok = True
        if replay_verify:
            rep_dir = root / "winner_replay_verify"
            _copy_dir_clean(winner_dir, rep_dir)
            rep_eval = evaluate_distinct_candidate_metrics(
                rep_dir,
                baseline_pcb=baseline_pcb,
                frozen_required_nets=frozen_required,
                vplan=vplan,
                build_meta=None,
                candidate_spec=None,
                board_plan=bp,
                allow_outline_resize=allow_resize,
            )
            replay_ok = bool(
                rep_eval["geometry_sha256"] == winner_eval["geometry_sha256"]
                and rep_eval["hard_gates"]["shorts"] == winner_eval["hard_gates"]["shorts"]
                and rep_eval["hard_gates"]["unrouted_signals"] <= winner_eval["hard_gates"]["unrouted_signals"]
            )

        if callable(simulate_drift_hook):
            simulate_drift_hook(src)
        current_src_sha = digest(project_files(src))
        if current_src_sha != baseline_files_sha:
            wall_s = round(time.perf_counter() - t_start, 4)
            return {
                "schema": DISTINCT_EXPLORATION_SCHEMA,
                "verdict": "FAIL",
                "passed": False,
                "ok": False,
                "status": "DRIFT_ABORTED",
                "out_path": None,
                "winner_candidate_id": winner_cid,
                "winner_structural_signature": winner_struct_sig,
                "winner_structural_diff_axes": winner_diff_axes,
                "winner_hard_gates": winner_eval["hard_gates"],
                "winner_quality_metrics": winner_eval["quality_metrics"],
                "winner_cost_metrics": winner_eval["cost_metrics"],
                "first_pass_candidate_id": first_pass_cid,
                "continued_past_first_pass": continued_past_first_pass,
                "stop_reason": "SOURCE_DRIFT_DETECTED",
                "budget": {
                    "max_candidates": eff_max_cands,
                    "evaluated_candidates": evaluated_count,
                    "rejected_seed_only_duplicates": rejected_dup_count,
                    "time_budget_s": eff_time_budget,
                    "wall_seconds": wall_s,
                },
                "rollback_count": rollback_count,
                "candidate_ledger": candidate_ledger,
                "source_baseline_sha256": baseline_files_sha,
                "source_current_sha256": current_src_sha,
            }

        _copy_dir_clean(winner_dir, dst)
        winner_files_sha = digest(project_files(dst))

    wall_s = round(time.perf_counter() - t_start, 4)
    hg = winner_eval["hard_gates"]
    if not replay_ok or not hg["passed"]:
        verdict = "UNMEASURED" if (hg["unmeasured_count"] > 0 and hg["shorts"] == 0 and hg["unrouted_signals"] == 0 and hg["half_diff_violations"] == 0 and hg["p4_or_body_collisions"] == 0 and hg["layer_role_violations"] == 0 and hg["other_hard_errors"] == 0 and replay_ok) else "FAIL"
    else:
        verdict = "PASS"

    return {
        "schema": DISTINCT_EXPLORATION_SCHEMA,
        "verdict": verdict,
        "passed": verdict == "PASS",
        "ok": verdict == "PASS",
        "status": "WINNER_SELECTED" if verdict == "PASS" else "BEST_NON_PASSING",
        "out_path": str(dst),
        "winner_candidate_id": winner_cid,
        "winner_structural_signature": winner_struct_sig,
        "winner_structural_diff_axes": winner_diff_axes,
        "winner_hard_gates": winner_eval["hard_gates"],
        "winner_quality_metrics": winner_eval["quality_metrics"],
        "winner_cost_metrics": winner_eval["cost_metrics"],
        "first_pass_candidate_id": first_pass_cid,
        "continued_past_first_pass": continued_past_first_pass,
        "replay_ok": replay_ok,
        "stop_reason": stop_reason,
        "budget": {
            "max_candidates": eff_max_cands,
            "evaluated_candidates": evaluated_count,
            "rejected_seed_only_duplicates": rejected_dup_count,
            "time_budget_s": eff_time_budget,
            "wall_seconds": wall_s,
        },
        "rollback_count": rollback_count,
        "candidate_ledger": candidate_ledger,
        "source_baseline_sha256": baseline_files_sha,
        "winner_files_sha256": winner_files_sha,
        "winner_geometry_sha256": winner_eval["geometry_sha256"],
    }
