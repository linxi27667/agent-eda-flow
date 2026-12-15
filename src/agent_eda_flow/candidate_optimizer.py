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
from .eprj3_parser import ParsedPcb, load_project_docs, parse_pcb_from_docs
from .evidence import digest, project_files, sha
from .pcb_audit import audit_pcb_file
from .pcb_writer import PcbPatch
from .physics_solver import GND_NETS
from .signoff_engine import run_production_signoff
from .verdict import check, decide

VERIFICATION_PLAN_SCHEMA = "agent-eda-flow/verification-plan/v1"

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


def _estimate_unrouted_required_nets(pcb: ParsedPcb, required_nets: set[str], routing_res: dict[str, Any] | None) -> list[str]:
    """Count unrouted required nets against the frozen net set (never shrunk by net deletion/rename)."""
    present_pads: dict[str, int] = {}
    for comp in pcb.components.values():
        for p in comp.pads:
            net = (p.net or "").strip()
            if net:
                present_pads[net] = present_pads.get(net, 0) + 1

    unrouted: set[str] = set()
    # Any frozen required net that disappeared from pads is strictly unrouted/dropped.
    for net in required_nets:
        if present_pads.get(net, 0) < 2:
            unrouted.add(net)

    if routing_res and isinstance(routing_res.get("unrouted"), list):
        for item in routing_res["unrouted"]:
            net_name = str(item.get("net") if isinstance(item, dict) else item).strip()
            if net_name in required_nets:
                unrouted.add(net_name)
    else:
        # Fallback topological check: a multi-pad non-GND net with 0 tracks and 0 pours is unrouted.
        routed_nets = {t.net for t in pcb.tracks if t.net} | {p.net for p in pcb.pours if p.net}
        for net in required_nets:
            if net.upper() not in GND_NETS and net not in routed_nets:
                unrouted.add(net)
    return sorted(unrouted)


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
    unrouted_nets = _estimate_unrouted_required_nets(pcb, frozen_required_nets, routing_res)

    # Independent disk audits (PCB 10-gate + 4th-order signoff)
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

    pcb_errors = int((pcb_audit.get("summary") or {}).get("error_count", 0))
    pcb_warnings = int((pcb_audit.get("summary") or {}).get("warning_count", 0))
    s4_errors = int((signoff4.get("summary") or {}).get("error_count", 0))
    s4_warnings = int((signoff4.get("summary") or {}).get("warning_count", 0))

    # Build frozen pad-count table per net from baseline_pcb so ghost / unrouted nets never pass as 0 mil!
    baseline_net_pads: dict[str, int] = {}
    for comp in baseline_pcb.components.values():
        for p in comp.pads:
            n = (p.net or "").strip()
            if n and n.upper() not in {"NC", "N/C", "NO_CONNECT"}:
                baseline_net_pads[n] = baseline_net_pads.get(n, 0) + 1
    poured_nets = {p.net for p in pcb.pours if p.net}

    # Measure declared verification-plan paths & power loops (no timing claim without limit_source!)
    path_results: list[dict[str, Any]] = []
    path_violations = 0
    path_limit_violations = 0
    path_missing_findings: list[dict[str, Any]] = []
    path_unrouted_findings: list[dict[str, Any]] = []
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

        # 2. Verify net is actually routed (never let 0-length unrouted copper pass max_length_mil!).
        is_poured = net in poured_nets or net.upper() in GND_NETS
        if net in unrouted_nets or (not net_tracks and not is_poured):
            path_violations += 1
            path_unrouted_findings.append(
                {
                    "code": "PATH_NET_UNROUTED",
                    "severity": "error",
                    "id": pid,
                    "net": net,
                    "message": f"Declared path net '{net}' is unrouted (0 tracks and no plane pour).",
                }
            )
            path_results.append(
                {
                    "id": pid,
                    "net": net,
                    "length_mil": None,
                    "via_count": len(net_vias),
                    "layers": layers_used,
                    "limit_source": src or None,
                    "status": "FAIL",
                    "reason": "PATH_NET_UNROUTED",
                    "excess_mil": 0.0,
                }
            )
            continue

        # 3. Plane-only pour with 0 tracks cannot verify a trace-length limit -> UNMEASURED (never 0.0 mil PASS!).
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

    hard_error_codes = sorted(
        {v["code"] for v in immutable_violations}
        | {str(f.get("gate") or f.get("code")) for f in (pcb_audit.get("findings") or []) if str(f.get("severity", "")).lower() == "error"}
        | {str(f.get("gate") or f.get("code")) for f in (signoff4.get("findings") or []) if str(f.get("severity", "")).lower() == "error"}
        | ({"EPRJ3_DRC_ERROR"} if drc_errors > 0 else set())
        | ({"EPRJ3_ERC_ERROR"} if erc_errors > 0 else set())
        | ({"EPRJ3_NETCHECK_FAILED"} if netcheck_failed else set())
        | ({"BOARD_PLAN_FAILED"} if board_plan_failed else set())
        | ({"PATH_NET_MISSING"} if path_missing_findings else set())
        | ({"PATH_NET_UNROUTED"} if path_unrouted_findings else set())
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
        + path_violations
        + loop_violations
    )
    hard_ok = hard_errors == 0 and len(unrouted_nets) == 0
    cand_verdict = "FAIL" if not hard_ok else ("UNMEASURED" if unmeasured_limits else "PASS")

    all_findings = [
        *immutable_violations,
        *path_missing_findings,
        *path_unrouted_findings,
        *loop_missing_refs,
        *loop_net_mismatches,
        *(pcb_audit.get("findings") or []),
        *(signoff4.get("findings") or []),
        *([{"code": "P0_UNROUTED_NET", "severity": "error", "nets": unrouted_nets}] if unrouted_nets else []),
    ]

    return {
        "geometry_sha256": geom_sha,
        "verdict": cand_verdict,
        "passed": cand_verdict == "PASS",
        "hard_constraints_passed": hard_ok,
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
    """Strict lexicographic comparison: hard constraints dominate, ties preserve baseline."""
    if candidate["immutable_violations"]:
        return {"better": False, "decision": "REJECT", "reason": "IMMUTABLE_VIOLATION", "deliverable": False}

    base_ok = bool(baseline.get("hard_constraints_passed", baseline["passed"]))
    cand_ok = bool(candidate.get("hard_constraints_passed", candidate["passed"]))
    cand_deliverable = bool(cand_ok and not candidate.get("unmeasured_limits"))

    # Case 1: Baseline passed -> candidate MUST also pass all hard constraints.
    if base_ok and not cand_ok:
        return {"better": False, "decision": "REJECT", "reason": "REGRESSED_HARD_CONSTRAINT", "deliverable": False}

    # Case 2: Baseline failed, candidate passed -> strict win!
    if not base_ok and cand_ok:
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

    # Case 4: Both passed all hard constraints -> compare secondary metrics lexicographically with tie epsilon.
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
                "deliverable": bool(base_ok and not baseline.get("unmeasured_limits")),
            }
    return {
        "better": False,
        "decision": "KEEP_BASELINE",
        "reason": "TIE_WITHIN_EPSILON",
        "deliverable": bool(base_ok and not baseline.get("unmeasured_limits")),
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
                and replay_metrics["pcb_errors"] == best_metrics["pcb_errors"]
                and replay_metrics["signoff4_errors"] == best_metrics["signoff4_errors"]
                and replay_metrics["path_violations"] == best_metrics["path_violations"]
                and replay_metrics["loop_violations"] == best_metrics["loop_violations"]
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
    rows = [
        check("IMMUTABLE_CONSTRAINTS", not final_metrics["immutable_violations"]),
        check("ROUTING_COMPLETENESS", final_metrics["unrouted_count"] == 0, unrouted=final_metrics["unrouted_count"]),
        check("HARD_CONSTRAINTS", final_metrics["hard_errors"] == 0, hard_errors=final_metrics["hard_errors"]),
        check("REPLAY_PARITY", replay_ok),
    ]
    req_rules = {"IMMUTABLE_CONSTRAINTS", "ROUTING_COMPLETENESS", "HARD_CONSTRAINTS", "REPLAY_PARITY"}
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
