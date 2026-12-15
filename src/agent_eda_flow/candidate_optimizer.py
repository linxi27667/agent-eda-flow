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
import shutil
import tempfile
import time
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


def classify_remediation(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Map verification findings into constrained repair domains without relaxing upstream rules."""
    actions: list[dict[str, Any]] = []
    for f in findings:
        code = str(f.get("code") or f.get("gate") or f.get("rule_id") or "").upper()
        msg = str(f.get("message") or f.get("msg") or "")
        if "SHORT" in code or code.startswith("ARTWORK_"):
            actions.append(
                {
                    "code": code,
                    "domain": "root_cause_audit",
                    "action": "Inspect source design, exporter, or parser; NEVER edit production Gerber directly.",
                    "forbid_gerber_edit": True,
                    "allow_constraint_relaxation": False,
                }
            )
        elif "UNROUTED" in code or "OPEN" in code:
            actions.append(
                {
                    "code": code,
                    "domain": "local_reroute",
                    "action": "Refine local routing order or grid step before adjusting unlocked placement.",
                    "forbid_gerber_edit": True,
                    "allow_constraint_relaxation": False,
                }
            )
        elif any(tok in code for tok in ("OVERLAP", "OFFBOARD", "CONN_BACKWARD", "SPLIT_ISLAND", "PROXIMITY")):
            actions.append(
                {
                    "code": code,
                    "domain": "placement_adjust",
                    "action": "Return to placement stage to resolve orientation/courtyard/proximity violation.",
                    "forbid_gerber_edit": True,
                    "allow_constraint_relaxation": False,
                }
            )
        elif "PINMUX" in code:
            actions.append(
                {
                    "code": code,
                    "domain": "pinmux_reassign",
                    "action": "Return to PinMux assignment and re-verify schematic, PCB and firmware.",
                    "forbid_gerber_edit": True,
                    "allow_constraint_relaxation": False,
                }
            )
        elif code.startswith("SPICE_"):
            actions.append(
                {
                    "code": code,
                    "domain": "circuit_reselect",
                    "action": "Return to circuit topology or component value selection.",
                    "forbid_gerber_edit": True,
                    "allow_constraint_relaxation": False,
                }
            )
        elif any(tok in code for tok in ("SILK", "STUB", "STITCH", "POUR", "RETURN", "VIA", "CROSSTALK")):
            actions.append(
                {
                    "code": code,
                    "domain": "dfm_and_signoff_polish",
                    "action": "Apply targeted ground-stitch, silkscreen, or local trace/via adjustment.",
                    "forbid_gerber_edit": True,
                    "allow_constraint_relaxation": False,
                }
            )
        else:
            actions.append(
                {
                    "code": code or "UNKNOWN",
                    "domain": "manual_triage",
                    "action": f"Inspect finding '{msg[:80]}' without weakening required gates.",
                    "forbid_gerber_edit": True,
                    "allow_constraint_relaxation": False,
                }
            )
    return actions


def guard_local_patch(
    patch: PcbPatch,
    *,
    locked_refs: set[str] | list[str] | tuple[str, ...] = (),
    locked_nets: set[str] | list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    """Enforce W5 conflict protection on local candidate patches."""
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

    return {"allowed": not violations, "violations": violations}


def _pcb_geometry_fingerprint(pcb: ParsedPcb) -> str:
    payload = {
        "outline": [(round(x, 3), round(y, 3)) for x, y in pcb.board_outline],
        "components": sorted(
            (ref, round(c.x, 3), round(c.y, 3), round(c.angle, 2), c.layer_id)
            for ref, c in pcb.components.items()
        ),
        "tracks": sorted(
            (t.net, t.layer_id, round(t.x1, 3), round(t.y1, 3), round(t.x2, 3), round(t.y2, 3), round(t.width, 3))
            for t in pcb.tracks
        ),
        "vias": sorted((v.net, round(v.x, 3), round(v.y, 3), round(v.via_d, 3), round(v.hole_d, 3)) for v in pcb.vias),
        "pours": sorted((p.net, p.layer_id, p.name, len(p.polygon)) for p in pcb.pours),
    }
    return digest(payload)


def _pad_net_set(pcb: ParsedPcb) -> set[tuple[str, str, str]]:
    return {(ref, str(p.num), (p.net or "").strip()) for ref, c in pcb.components.items() for p in c.pads}


def _net_copper_signature(pcb: ParsedPcb, net: str) -> dict[str, Any]:
    """Canonical copper signature (tracks + vias) for one net to enforce `immutable.locked_nets`."""
    tracks = sorted(
        (
            t.layer_id,
            round(min(t.x1, t.x2), 3),
            round(min(t.y1, t.y2), 3),
            round(max(t.x1, t.x2), 3),
            round(max(t.y1, t.y2), 3),
            round(t.width, 3),
        )
        for t in pcb.tracks
        if t.net == net
    )
    vias = sorted(
        (round(v.x, 3), round(v.y, 3), round(v.via_d, 3), round(v.hole_d, 3))
        for v in pcb.vias
        if v.net == net
    )
    return {"tracks": tracks, "vias": vias}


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
        r = max(float(v.via_d), float(v.hole_d)) / 2.0 if all(math.isfinite(x) for x in (v.x, v.y, v.via_d, v.hole_d)) else -1.0
        if r <= 0.0:
            if vnet in check_nets or not vnet:
                if vnet:
                    unmeasured_nets.add(vnet)
                unmeasured_reasons.append(
                    {
                        "code": "COPPER_INVALID_VIA_GEOMETRY",
                        "net": vnet or None,
                        "via_id": v.via_id,
                        "message": f"Via '{v.via_id}' has non-positive diameter or non-finite coordinates.",
                    }
                )
            continue
        valid_vias.append((v, r))

    valid_pours: list[Any] = []
    invalid_pour_nets: set[str] = set()
    for pr in pcb.pours:
        pnet = (pr.net or "").strip()
        poly_ok = (
            pr.layer_id in active_cu
            and len(pr.polygon) >= 3
            and all(math.isfinite(px) and math.isfinite(py) for px, py in pr.polygon)
        )
        if not poly_ok:
            if pnet in check_nets:
                invalid_pour_nets.add(pnet)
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
    pcb = parse_pcb_from_docs(load_project_docs(project_dir))
    geom_sha = _pcb_geometry_fingerprint(pcb)
    immutable_violations: list[dict[str, Any]] = []

    immut = (vplan or {}).get("immutable") or {}
    preserve_outline = immut.get("preserve_outline", not allow_outline_resize)
    if preserve_outline and pcb.board_outline != baseline_pcb.board_outline:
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
        if drift > 0.01 or (angle_diff > 0.01 and abs(angle_diff - 360.0) > 0.01):
            immutable_violations.append(
                {
                    "code": "IMMUTABLE_LOCKED_REF_DRIFT",
                    "ref": ref,
                    "drift_mil": round(drift, 4),
                    "angle_diff": round(angle_diff, 2),
                }
            )

    for lnet in immut.get("locked_nets") or ():
        if _net_copper_signature(pcb, lnet) != _net_copper_signature(baseline_pcb, lnet):
            immutable_violations.append(
                {
                    "code": "IMMUTABLE_LOCKED_NET_CHANGED",
                    "net": lnet,
                    "message": f"Locked net '{lnet}' tracks or vias drifted from baseline.",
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
    hard_ok = hard_errors == 0 and len(unrouted_nets) == 0 and not short_groups and not missing_endpoint_nets
    any_unmeasured = bool(unmeasured_limits or unmeasured_conn_reasons or not connectivity_verified)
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
        "geometry_sha256": geom_sha,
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
    base_deliverable = bool(base_ok and base_conn_ok and not baseline.get("unmeasured_limits"))
    cand_deliverable = bool(cand_ok and cand_conn_ok and not candidate.get("unmeasured_limits"))

    # Case 1: Baseline passed -> candidate MUST also pass all hard constraints.
    if base_ok and not cand_ok:
        return {"better": False, "decision": "REJECT", "reason": "REGRESSED_HARD_CONSTRAINT", "deliverable": False}

    # Case 1b: Baseline has verified copper connectivity -> unverified candidate can NEVER beat it!
    if base_ok and base_conn_ok and not cand_conn_ok:
        return {"better": False, "decision": "REJECT", "reason": "UNVERIFIED_CONNECTIVITY", "deliverable": False}

    # Case 2: Baseline failed, candidate passed hard constraints (and connectivity if baseline wasn't unverified) -> win!
    if not base_ok and cand_ok:
        if not cand_conn_ok:
            return {
                "better": False,
                "decision": "REJECT",
                "reason": "UNVERIFIED_CONNECTIVITY",
                "deliverable": False,
            }
        return {"better": True, "decision": "ACCEPT", "reason": "RESOLVED_ALL_HARD_CONSTRAINTS", "deliverable": cand_deliverable}

    # Case 3: Both failed -> allow intermediate progress ONLY if 0 new hard error codes & strictly fewer faults.
    if not base_ok and not cand_ok:
        new_codes = set(candidate["hard_error_codes"]) - set(baseline["hard_error_codes"])
        if new_codes:
            return {
                "better": False,
                "decision": "REJECT",
                "reason": f"INTRODUCED_NEW_HARD_ERRORS:{sorted(new_codes)}",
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

    # Case 4: Both passed hard constraints & connectivity status matches (if baseline wasn't verified, candidate verifying wins).
    if not base_conn_ok and cand_conn_ok:
        return {
            "better": True,
            "decision": "ACCEPT",
            "reason": "VERIFIED_COPPER_CONNECTIVITY",
            "deliverable": cand_deliverable,
        }
    if not base_conn_ok and not cand_conn_ok:
        return {"better": False, "decision": "KEEP_BASELINE", "reason": "BOTH_CONNECTIVITY_UNMEASURED", "deliverable": False}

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
    auto_resize_board: bool = True,
    replay_verify: bool = True,
    simulate_drift_hook: Any | None = None,
) -> dict[str, Any]:
    """Run isolated multi-candidate optimization with lexicographic selection, replay and drift guard."""
    t_wall_start = time.perf_counter()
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
        seen_geoms.add(baseline_metrics["geometry_sha256"])
        best_dir = base_dir
        best_metrics = baseline_metrics
        best_strategy_id = str(base_strat.get("id", "A_baseline"))
        records.append(
            {
                "round": 0,
                "strategy": best_strategy_id,
                "seed": seed + int(base_strat.get("seed_offset", 0)),
                "grid_mil": round(max(1.0, grid_mil * float(base_strat.get("grid_scale", 1.0))), 3),
                "compute_s": round(dt, 4),
                "decision": "BASELINE",
                "reason": "FROZEN_BASELINE",
                "metrics": baseline_metrics,
            }
        )

        # Step 2: Iterative candidate rounds with early stopping.
        cand_strats = strat_list[1:]
        no_improve_streak = 0
        for rnd in range(1, eff_max_rounds + 1):
            if (time.perf_counter() - t_wall_start) >= eff_max_wall:
                stop_reason = "WALL_BUDGET_EXHAUSTED"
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

            dup_geom = cand_metrics["geometry_sha256"] in seen_geoms
            seen_geoms.add(cand_metrics["geometry_sha256"])

            cmp = compare_candidates(best_metrics, cand_metrics)
            records.append(
                {
                    "round": rnd,
                    "strategy": str(strat.get("id", f"cand_{rnd}")),
                    "seed": cand_seed,
                    "grid_mil": round(cand_grid, 3),
                    "compute_s": round(dt, 4),
                    "duplicate_geometry": dup_geom,
                    "decision": cmp["decision"],
                    "reason": cmp["reason"],
                    "metrics": cand_metrics,
                }
            )
            if cmp["better"]:
                best_dir = cand_dir
                best_metrics = cand_metrics
                best_strategy_id = str(strat.get("id", f"cand_{rnd}"))
                no_improve_streak = 0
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
            replay_ok = (
                replay_geom_sha == best_metrics["geometry_sha256"]
                and replay_metrics["immutable_violations"] == best_metrics["immutable_violations"]
                and replay_metrics["copper_open_nets"] == best_metrics["copper_open_nets"]
                and replay_metrics["copper_short_groups"] == best_metrics["copper_short_groups"]
                and replay_metrics["missing_endpoint_nets"] == best_metrics["missing_endpoint_nets"]
                and replay_metrics["connectivity_verified"] == best_metrics["connectivity_verified"]
                and replay_metrics["unmeasured_connectivity"] == best_metrics["unmeasured_connectivity"]
                and set(replay_metrics["unrouted_required_nets"]).issubset(set(best_metrics["unrouted_required_nets"]))
                and replay_metrics["pcb_errors"] == best_metrics["pcb_errors"]
                and replay_metrics["signoff4_errors"] == best_metrics["signoff4_errors"]
                and replay_metrics["path_violations"] == best_metrics["path_violations"]
                and replay_metrics["paths"] == best_metrics["paths"]
                and replay_metrics["loop_violations"] == best_metrics["loop_violations"]
                and replay_metrics["unmeasured_limits"] == best_metrics["unmeasured_limits"]
                and (not best_metrics["passed"] or replay_metrics["passed"])
            )

        # Optional test hook to simulate concurrent external modification of source project.
        if callable(simulate_drift_hook):
            simulate_drift_hook(src)

        # Step 4: Pre-write source drift check. Never overwrite if source drifted!
        current_files_sha = digest(project_files(src))
        if current_files_sha != baseline_files_sha:
            wall_s = time.perf_counter() - t_wall_start
            hashes = {"source_baseline": baseline_files_sha, "source_current": current_files_sha}
            verdict = decide("layout", "internal", {"SOURCE_DRIFT_GUARD"}, [check("SOURCE_DRIFT_GUARD", False, reason="SOURCE_DRIFT_DETECTED")], hashes)
            return {
                **verdict,
                "ok": False,
                "status": "DRIFT_ABORTED",
                "rolled_back": True,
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

    wall_s = time.perf_counter() - t_wall_start
    hashes = {
        "source_baseline": baseline_files_sha,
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
        check("IMMUTABLE_CONSTRAINTS", not final_metrics["immutable_violations"]),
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
        check("REPLAY_PARITY", replay_ok),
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
    decision = decide("layout", "internal", req_rules, rows, hashes)
    return {
        **decision,
        "ok": decision["passed"],
        "status": "DELIVERED" if decision["passed"] else ("UNMEASURED" if decision["verdict"] == "UNMEASURED" else "INTERMEDIATE_FAIL"),
        "out_path": str(dst),
        "selected_strategy": best_strategy_id if replay_ok else str(base_strat.get("id", "A_baseline")),
        "rolled_back": rolled_back,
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
