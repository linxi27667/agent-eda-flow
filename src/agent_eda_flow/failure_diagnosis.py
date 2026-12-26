"""R4 Evidence-Based Failure Diagnosis Engine (Read-Only, 6-Tier Attribution).

Separates failures strictly by observable evidence before recommending any design or PCB edit:
  Tier 1: `environment_or_runtime`       (wrong board, stale output, missing tool, cancel/timeout, mixed batch)
  Tier 2: `spec_or_target`               (invalid spec/tolerance/unit, missing target net/limit_source, empty slice)
  Tier 3: `stimulus_load_or_measurement` (missing load, open stimulus, wrong probe, missing sweep window/data)
  Tier 4: `model_or_solver`              (missing/uncovered model, pin-order error, non-convergence, solver crash)
  Tier 5: `circuit_or_interface`         (verified numeric limit exceedance, W6 power/PinMux/count/polarity/ERC fault)
  Tier 6: `pcb_export_or_parser`         (localized PCB open vs short vs export-only missing layer vs parser gap)
  Fallback: `unknown`                    (insufficient evidence -> never recommend automatic write)

Core invariants:
  - 100% read-only (ZERO file writes);
  - NEVER alters `verdict` (`FAIL` / `UNMEASURED` stays `FAIL` / `UNMEASURED`);
  - Distinguishes `confirmed`, `inferred`, and `unknown` certainty (NEVER fabricates numeric probabilities);
  - Preserves ALL co-occurring faults, ordered so upstream blockers that invalidate downstream checks come first;
  - Missing tool, invalid spec, missing load, export-only fault, or unknown cause NEVER recommends `circuit_reselect`
    or automatic PCB edits (`allow_auto_write = False`).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

DIAGNOSIS_SCHEMA = "agent-eda-flow/failure-diagnosis/v1"
REWORK_PLAN_SCHEMA = "agent-eda-flow/rework-plan/v1"

# Ordered 6-tier priority (lower number = must be resolved first because it invalidates downstream claims)
TIER_PRIORITY = {
    "environment_or_runtime": 1,
    "spec_or_target": 2,
    "stimulus_load_or_measurement": 3,
    "model_or_solver": 4,
    "circuit_or_interface": 5,
    "pcb_export_or_parser": 6,
    "unknown": 7,
}

# v6.5 explicit upstream rework stages (strictly ordered from upstream blockers down to local polish)
REWORK_STAGES: tuple[str, ...] = (
    "halt_no_auto_write",
    "circuit_change",
    "stackup_reselect",
    "swap_package",
    "re_place_or_rotate",
    "group_ripup_reroute",
    "local_trace_fix",
)

REWORK_STAGE_PRIORITY: dict[str, int] = {
    "halt_no_auto_write": 1,
    "circuit_change": 2,
    "stackup_reselect": 3,
    "swap_package": 4,
    "re_place_or_rotate": 5,
    "group_ripup_reroute": 6,
    "local_trace_fix": 7,
}

_PASSIVE_PACKAGE_DOWNSIZE_LADDER: dict[str, tuple[str, ...]] = {
    "1206": ("0805", "0603", "0402"),
    "0805": ("0603", "0402", "0201"),
    "0603": ("0402", "0201"),
    "0402": ("0201",),
}
_PKG_SIZE_RE = re.compile(r"(?:^|[^0-9])([RC]|CAP|RES)?(1206|0805|0603|0402|0201)(?:$|[^0-9])", re.IGNORECASE)


def _classify_single_item(item: dict[str, Any], *, context: dict[str, Any] | None = None) -> dict[str, Any]:
    ctx = context or {}
    code = str(item.get("code") or item.get("rule_id") or item.get("gate") or "").strip().upper()
    rule_id_raw = str(item.get("rule_id") or "").strip().upper()
    gate_raw = str(item.get("gate") or "").strip().upper()
    code_tags = f"{code} {rule_id_raw} {gate_raw}".strip()
    reason = str(item.get("reason") or "").strip().upper()
    msg = str(item.get("message") or "").strip()
    verdict = str(item.get("verdict") or "").strip().upper()
    combined = f"{code_tags} {reason} {msg.upper()}"

    affected: list[str] = []
    for k in ("net", "ref", "pin", "id", "via_id", "pour_id", "track_id", "module", "metric", "item", "focus_net"):
        val = item.get(k)
        if val:
            affected.append(f"{k}:{val}")
    if not affected and ctx.get("focus_net") and code.startswith("SPICE_"):
        affected.append(f"net:{ctx['focus_net']}")
    for k in ("nets", "endpoints", "missing_refs", "missing_endpoints"):
        vals = item.get(k)
        if isinstance(vals, (list, tuple)):
            for v in vals[:8]:
                affected.append(f"{k}:{v}")

    ev_raw = item.get("evidence")
    ev_list = [ev_raw] if isinstance(ev_raw, str) else list(ev_raw or [])
    ev_paths = list(dict.fromkeys(str(p) for p in [*ev_list, *(ctx.get("evidence_paths") or [])] if p))

    def _entry(
        *,
        attribution: str,
        domain: str,
        certainty: str,
        action: str,
        allow_auto_write: bool = False,
        missing_evidence: list[str] | None = None,
    ) -> dict[str, Any]:
        return {
            "rule_id": code or reason or "UNKNOWN",
            "code": code or reason or "UNKNOWN",
            "affected_objects": affected,
            "attribution": attribution,
            "domain": domain,
            "priority_rank": TIER_PRIORITY[attribution],
            "certainty": certainty,  # strictly "confirmed" | "inferred" | "unknown"
            "observation": msg or reason or code or "No diagnostic message provided.",
            "evidence_paths": ev_paths,
            "missing_evidence": list(missing_evidence or []),
            "recommended_action": action,
            "action": action,  # backward-compatible alias for classify_remediation
            "allow_auto_write": bool(allow_auto_write),
            "forbid_gerber_edit": True,
            "allow_constraint_relaxation": False,
        }

    # --- Tier 1: Input, Version & Runtime Environment ---
    if (
        any(
            tok in combined
            for tok in (
                "NGSPICE_NOT_FOUND",
                "NGSPICE_MISSING",
                "SPICE_NGSPICE_MISSING",
                "SPICE_TOOL_MISSING",
                "TOOL_MISSING",
                "STALE_OUTPUT",
                "STALE_MANIFEST",
                "STALE_SPEC",
                "STALE_ARTIFACT",
                "SOURCE_DRIFT",
                "CONCURRENT_SOURCE_DRIFT",
                "WALL_BUDGET_EXHAUSTED",
                "CPU_BUDGET_EXHAUSTED",
                "TIMEOUT",
                "CANCELLED",
                "WRITE_INTERRUPTED",
                "NATIVE_EVIDENCE_MISSING",
                "NATIVE_BATCH_MISMATCH",
                "EMPTY_OR_MISSING_OUTPUT",
            )
        )
        or (
            code == "SPICE_EXECUTION"
            and verdict == "UNMEASURED"
            and "INVALID_SPEC" not in combined
            and "MODEL" not in combined
            and "LOAD" not in combined
        )
    ):
        missing = []
        if "NGSPICE" in combined or "TOOL_MISSING" in combined:
            missing.append("ngspice_executable")
        if "NATIVE" in combined:
            missing.append("matching_native_batch")
        if "STALE" in combined or "DRIFT" in combined:
            missing.append("fresh_input_matching_run")
        return _entry(
            attribution="environment_or_runtime",
            domain="environment_audit",
            certainty="confirmed" if code else "inferred",
            action="Verify tool availability, run identity, input hashes, and exit reason before touching circuit or PCB.",
            allow_auto_write=False,
            missing_evidence=missing,
        )

    # --- Tier 2: Spec & Verification Target ---
    if any(
        tok in combined
        for tok in (
            "INVALID_SPEC",
            "SKIPPED_INVALID_SPEC",
            "SPICE_INVALID_SPEC",
            "SPICE_INVALID_UNIT",
            "SPICE_TARGET_NET_MISSING",
            "SPICE_EMPTY_SLICE",
            "SPICE_NO_ELEMENTS",
            "PATH_NET_MISSING",
            "UNMEASURED_NO_LIMIT_SOURCE",
            "DECLARED_LIMIT_PROVENANCE",
            "MOD_MISSING_DATASHEET_SOURCE",
            "MOD_PREBUILD_INVALID_NUMBER",
            "POWER_LOOP_REF_MISSING",
            "POWER_LOOP_NET_MISMATCH",
            "INVALID_TOLERANCE",
        )
    ):
        return _entry(
            attribution="spec_or_target",
            domain="spec_fix",
            certainty="confirmed",
            action="Fix verification spec fields, units, target net/component references, or limit_source; design performance remains unmeasured until spec is valid.",
            allow_auto_write=False,
            missing_evidence=["valid_verification_spec_or_limit_source"],
        )

    # --- Tier 3: Stimulus, Load & Measurement Conditions ---
    if (
        any(
            tok in combined
            for tok in (
                "SPICE_MISSING_LOAD",
                "SPICE_STIMULUS_DISCONNECTED",
                "SPICE_STIMULUS_MISSING",
                "SPICE_NO_MEASUREMENT",
                "SPICE_MEASUREMENT_MISSING",
                "NO_MEASUREMENTS",
                "SPICE_WINDOW_MISSING",
                "SPICE_SWEEP_INCOMPLETE",
                "SPICE_PROBE_MISMATCH",
                "MOD_ANA_LOAD_MISSING",
                "MOD_ANA_TESTPOINT_MISSING",
            )
        )
        or (code.startswith("SPICE_ASSERT") and verdict == "UNMEASURED")
    ):
        return _entry(
            attribution="stimulus_load_or_measurement",
            domain="measurement_setup_fix",
            certainty="confirmed",
            action="Verify simulation/testbench stimulus, load termination, probe node, and sweep window; re-measure without reusing stale curves.",
            allow_auto_write=False,
            missing_evidence=["complete_stimulus_load_and_sweep_measurement"],
        )

    # --- Tier 4: Device Model & Solver Convergence ---
    if any(
        tok in combined
        for tok in (
            "SPICE_MODEL_MISSING",
            "SPICE_UNSUPPORTED_MODEL",
            "SPICE_MODEL_PIN_ORDER",
            "SPICE_NON_CONVERGENCE",
            "SPICE_CONVERGENCE",
            "SPICE_SOLVER_ERROR",
            "MOD_MODEL_UNCOVERED",
        )
    ):
        return _entry(
            attribution="model_or_solver",
            domain="model_or_solver_audit",
            certainty="confirmed",
            action="Audit device model coverage, pin mapping, and solver convergence logs; keep circuit compliance unmeasured until model/solver succeeds.",
            allow_auto_write=False,
            missing_evidence=["verified_device_model_and_converged_solution"],
        )

    # --- Tier 5: Verified Circuit & Interface Defects ---
    # R4-B2: UNMEASURED module/G8 checks MUST NEVER classify as confirmed circuit_reselect!
    is_unmeasured_mod = code.startswith(("MOD_", "G8_")) and (verdict == "UNMEASURED" or "UNMEASURED" in combined)
    if is_unmeasured_mod:
        if any(tok in combined for tok in ("SPICE", "NGSPICE", "TOOL", "NOT RUN")):
            return _entry(
                attribution="environment_or_runtime",
                domain="environment_audit",
                certainty="inferred",
                action="Verify required simulation/tool execution before attributing unmeasured module check to circuit defect.",
                allow_auto_write=False,
                missing_evidence=["executed_module_verification_tool"],
            )
        if any(tok in combined for tok in ("DATASHEET", "LIMIT", "SPEC")):
            return _entry(
                attribution="spec_or_target",
                domain="spec_fix",
                certainty="inferred",
                action="Provide missing datasheet/limit specification before evaluating module compliance.",
                allow_auto_write=False,
                missing_evidence=["module_limit_or_datasheet_source"],
            )
        return _entry(
            attribution="stimulus_load_or_measurement",
            domain="measurement_setup_fix",
            certainty="inferred",
            action="Collect missing measurement/model evidence for unmeasured module check; do not alter circuit or PCB.",
            allow_auto_write=False,
            missing_evidence=["module_measurement_or_model_evidence"],
        )

    if "PINMUX" in code:
        return _entry(
            attribution="circuit_or_interface",
            domain="pinmux_reassign",
            certainty="confirmed",
            action="Return to PinMux assignment and re-verify schematic, PCB and firmware.",
            allow_auto_write=False,
        )
    if (
        (code.startswith("SPICE_ASSERT") and verdict != "UNMEASURED")
        or (code == "SPICE_MEASUREMENTS" and verdict == "FAIL" and ctx.get("has_spice_assert_fail"))
        or code in {"SPICE_LIMIT_EXCEEDED", "SPICE_CORNER_FAIL", "SPICE_MC_FAIL", "SPICE_PERFORMANCE_FAIL"}
        or (code.startswith(("MOD_PWR_", "MOD_REP_", "MOD_DIG_", "MOD_ANA_", "G8_")) and verdict != "UNMEASURED")
        or code in {"EPRJ3_ERC_ERROR", "EPRJ3_NETCHECK_FAILED", "EPRJ3_NETCHECK_MISMATCH"}
    ):
        return _entry(
            attribution="circuit_or_interface",
            domain="circuit_reselect",
            certainty="confirmed",
            action="Return to circuit topology, component value, or interface mapping with verified measurements and threshold basis.",
            allow_auto_write=False,
        )

    # --- Tier 6: PCB, Export & Parser ---
    # 6a. Export-only layer drop or parser/geometry unsupported gap -> NEVER reroute PCB!
    if any(
        tok in code
        for tok in (
            "FAB_MISSING_COPPER_LAYER",
            "FAB_EMPTY_PLANE",
            "DRILL_",
            "BOM_",
            "CPL_",
            "GEOMETRY_UNSUPPORTED",
            "GEOMETRY_CORRUPT",
            "COPPER_UNSUPPORTED",
            "COPPER_CORRUPT",
            "COPPER_INVALID_",
            "OUTLINE_GEOMETRY_UNSUPPORTED",
            "LOCKED_NET_GEOMETRY_UNSUPPORTED",
            "ARTWORK_UNSUPPORTED",
            "UNMEASURED_PLANE_ONLY",
        )
    ):
        is_export = code.startswith(("FAB_", "DRILL_", "BOM_", "CPL_"))
        return _entry(
            attribution="pcb_export_or_parser",
            domain="export_or_parser_audit",
            certainty="confirmed",
            action=(
                "Compare source PCB against exported fabrication package; fix export/layer/assembly mismatch instead of rerouting a healthy board."
                if is_export
                else "Inspect unsupported or corrupt geometry primitive in source PCB/parser; do not auto-route or treat as verified."
            ),
            allow_auto_write=False,
            missing_evidence=[] if is_export else ["supported_geometry_representation"],
        )

    # 6b. Cross-net shorts -> root-cause audit first, NEVER auto-edit Gerber or blind reroute!
    if "SHORT" in code:
        return _entry(
            attribution="pcb_export_or_parser",
            domain="root_cause_audit",
            certainty="confirmed",
            action="Isolate whether short originates from source PCB, native export, or parser before modifying layout; never edit Gerber.",
            allow_auto_write=False,
        )

    # 6c. Localized PCB open on an ordinary editable net -> FAIL-CLOSED!
    # R4-B1: Only eligible for R3 auto-write when caller explicitly confirmed source open,
    # verified net is unlocked (`net_lock_checked=True, net_is_locked=False`), and supplied endpoints.
    if any(tok in code for tok in ("UNROUTED", "OPEN", "PATH_LIMIT", "LOOP_EXCEEDED")):
        has_endpoints = bool(isinstance(item.get("endpoints"), (list, tuple)) and len(item["endpoints"]) >= 2) or bool(
            ctx.get("endpoints_confirmed") is True
        )
        is_r3_eligible = bool(
            code in {"COPPER_OPEN", "P0_UNROUTED_NET", "PATH_NET_OPEN"}
            and item.get("net")
            and has_endpoints
            and ctx.get("source_board_confirmed_open") is True
            and ctx.get("net_lock_checked") is True
            and ctx.get("net_is_locked") is False
            and not ctx.get("export_only_mismatch", False)
        )
        missing_ev: list[str] = []
        if not is_r3_eligible:
            if not item.get("net"):
                missing_ev.append("target_net")
            if not has_endpoints:
                missing_ev.append("physical_endpoints")
            if ctx.get("source_board_confirmed_open") is not True:
                missing_ev.append("source_board_open_confirmation")
            if ctx.get("net_lock_checked") is not True:
                missing_ev.append("locked_net_check")
        return _entry(
            attribution="pcb_export_or_parser",
            domain="local_reroute",
            certainty="confirmed",
            action=(
                "Apply bounded R3 local trace repair on confirmed editable open net and replay-verify."
                if is_r3_eligible
                else "Inspect open/routing constraint in source PCB; restrict auto-write until net/endpoints and lock status are confirmed."
            ),
            allow_auto_write=is_r3_eligible,
            missing_evidence=missing_ev,
        )

    # 6d. Placement / courtyard / proximity / DFM & real signoff PCB DRC/LVS codes -> manual/stage review
    if any(tok in code for tok in ("OVERLAP", "OFFBOARD", "CONN_BACKWARD", "SPLIT_ISLAND", "PROXIMITY")):
        return _entry(
            attribution="pcb_export_or_parser",
            domain="placement_adjust",
            certainty="confirmed",
            action="Return to placement stage to resolve orientation/courtyard/proximity violation.",
            allow_auto_write=False,
        )
    if (
        code in {"EPRJ3_DRC_ERROR", "S2_5_INTERNAL_LVS", "PCB_10GATE_ERROR", "PCB_10GATE_PASSED", "INDEP_LVS_FAILED", "REFERENCE_VOID"}
        or code.startswith("PCB_10GATE")
        or any(tok in code_tags for tok in ("SILK", "STUB", "STITCH", "POUR", "RETURN", "REFERENCE_VOID", "REF_PLANE", "SPLIT_CROSSING", "VIA", "CROSSTALK", "DRC", "LVS"))
    ):
        return _entry(
            attribution="pcb_export_or_parser",
            domain="dfm_and_signoff_polish",
            certainty="confirmed",
            action="Apply targeted ground-stitch, silkscreen, DRC clearance, or local trace/via review without relaxing hard gates.",
            allow_auto_write=False,
        )

    # --- Fallback: Unknown / Unlocatable ---
    return _entry(
        attribution="unknown",
        domain="manual_triage",
        certainty="unknown",
        action=f"Evidence insufficient to attribute '{code or msg[:60] or 'unknown'}'; collect raw logs/artifacts without modifying board.",
        allow_auto_write=False,
        missing_evidence=["sufficient_root_cause_evidence"],
    )


def diagnose_failure_evidence(
    findings: list[dict[str, Any]] | None = None,
    *,
    report: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Produce a read-only, evidence-backed 6-tier diagnosis from raw findings and/or full report.

    Preserves the original report verdict without ever downgrading FAIL/UNMEASURED to PASS.
    """
    raw_items: list[dict[str, Any]] = list(findings or [])
    ctx = dict(context or {})

    if report is not None:
        # Harvest concrete evidence paths & focus_net from SPICE / signoff / review reports
        rep_ev: list[str] = list(ctx.get("evidence_paths") or [])
        for k in ("report_json", "report_md", "project_path", "written_cir", "deck_path", "log_path", "dat_path"):
            val = report.get(k)
            if isinstance(val, str) and val:
                rep_ev.append(val)
        ng_meta = report.get("ngspice")
        if isinstance(ng_meta, dict):
            for k in ("deck_path", "log_path", "dat_path", "artifact_dir", "ac_dat", "dc_dat"):
                val = ng_meta.get(k)
                if isinstance(val, str) and val:
                    rep_ev.append(val)
            for ak in ("artifacts", "artifact_files"):
                ng_arts = ng_meta.get(ak)
                if isinstance(ng_arts, dict):
                    rep_ev.extend(str(v) for v in ng_arts.values() if v)
        rep_arts = report.get("artifacts")
        if isinstance(rep_arts, dict):
            rep_ev.extend(str(v) for v in rep_arts.values() if v)
        elif isinstance(rep_arts, list):
            rep_ev.extend(str(v) for v in rep_arts if v)
        if rep_ev:
            ctx["evidence_paths"] = list(dict.fromkeys(rep_ev))
        focus_net = report.get("focus_net") or (report.get("spec") or {}).get("focus_net")
        if focus_net and not ctx.get("focus_net"):
            ctx["focus_net"] = str(focus_net)

        # Detect whether real SPICE assertion checks failed (so SPICE_MEASUREMENTS rollup stays attributed cleanly)
        if any(
            str(chk.get("rule_id") or "").upper().startswith("SPICE_ASSERT")
            and str(chk.get("verdict") or "").upper() == "FAIL"
            for chk in (report.get("checks") or [])
        ):
            ctx.setdefault("has_spice_assert_fail", True)
        # Ingest structured checks (skip non-required optional external fab UNMEASURED checks!)
        for chk in report.get("checks") or []:
            v = str(chk.get("verdict") or "").upper()
            if chk.get("required") is False and v == "UNMEASURED":
                continue
            if v in {"FAIL", "UNMEASURED"}:
                raw_items.append(
                    {
                        "code": chk.get("code") or chk.get("rule_id"),
                        "rule_id": chk.get("rule_id"),
                        "verdict": v,
                        "reason": chk.get("reason") or "",
                        "message": chk.get("message") or chk.get("reason") or f"Check {chk.get('rule_id')} -> {v}",
                        "net": chk.get("net") or (focus_net if str(chk.get("rule_id") or "").upper().startswith("SPICE_") else None),
                        "nets": chk.get("nets"),
                        "metric": chk.get("metric"),
                        "evidence": chk.get("evidence"),
                    }
                )
        for fnd in report.get("findings") or []:
            sev = str(fnd.get("severity") or "").lower()
            v = str(fnd.get("verdict") or "").upper()
            if sev in {"error", "blocker", "warning", "warn"} or v in {"FAIL", "UNMEASURED"}:
                raw_items.append(fnd)
        for unm in report.get("unmeasured_geometry") or []:
            raw_items.append(unm)
        for unm in report.get("unmeasured_connectivity") or []:
            raw_items.append(unm)
        if report.get("unmeasured_limits"):
            raw_items.append(
                {
                    "code": "UNMEASURED_NO_LIMIT_SOURCE",
                    "verdict": "UNMEASURED",
                    "message": f"Declared limits lack limit_source: {report['unmeasured_limits']}",
                }
            )
        # SPICE-specific execution status / stale output flags
        exec_info = report.get("execution") or {}
        if isinstance(exec_info, dict) and exec_info.get("ran") is False and exec_info.get("reason"):
            raw_items.append(
                {
                    "code": str(exec_info.get("reason")).upper(),
                    "verdict": "UNMEASURED",
                    "message": str(exec_info.get("message") or exec_info.get("reason")),
                }
            )
        if report.get("stale_output_detected"):
            raw_items.append(
                {
                    "code": "STALE_OUTPUT",
                    "verdict": "UNMEASURED",
                    "message": "Previous output file does not match current run/input hash and cannot be reused.",
                }
            )

    # R4-B3: Honor context stale_previous_output even when report is None!
    if ctx.get("stale_previous_output"):
        raw_items.append(
            {
                "code": "STALE_OUTPUT",
                "verdict": "UNMEASURED",
                "message": "Previous output file does not match current run/input hash and cannot be reused.",
            }
        )

    if not raw_items:
        return {
            "schema": DIAGNOSIS_SCHEMA,
            "read_only": True,
            "write_calls": 0,
            "original_verdict": (report or {}).get("verdict"),
            "primary_attribution": "unknown" if (report or {}).get("verdict") in {"FAIL", "UNMEASURED"} else "none",
            "allow_any_auto_write": False,
            "diagnoses": [
                _classify_single_item({"code": "UNKNOWN", "message": "Failure reported without structured findings."}, context=ctx)
            ]
            if (report or {}).get("verdict") in {"FAIL", "UNMEASURED"}
            else [],
        }

    # Deduplicate identical (rule_id, attribution, affected, observation) while preserving ALL distinct co-occurring faults!
    diagnosed: list[dict[str, Any]] = []
    seen_sig: set[tuple[str, str, tuple[str, ...], str]] = set()
    for item in raw_items:
        d = _classify_single_item(item, context=ctx)
        sig = (d["rule_id"], d["attribution"], tuple(d["affected_objects"]), d["observation"])
        if sig in seen_sig:
            continue
        seen_sig.add(sig)
        diagnosed.append(d)

    # Sort by strict 6-tier priority so upstream blockers come before downstream effects
    diagnosed.sort(key=lambda d: (d["priority_rank"], d["rule_id"]))

    # If an upstream environment/spec/load/model blocker exists, disable auto-write on downstream guesses!
    has_upstream_blocker = any(d["priority_rank"] <= 4 for d in diagnosed)
    if has_upstream_blocker:
        for d in diagnosed:
            if d["priority_rank"] > 4:
                d["allow_auto_write"] = False

    return {
        "schema": DIAGNOSIS_SCHEMA,
        "read_only": True,
        "write_calls": 0,
        "original_verdict": (report or {}).get("verdict"),
        "primary_attribution": diagnosed[0]["attribution"],
        "has_upstream_blocker": has_upstream_blocker,
        "allow_any_auto_write": any(d["allow_auto_write"] for d in diagnosed),
        "diagnoses": diagnosed,
    }


# ---------------------------------------------------------------------------
# v6.5 Conflict-to-Action Upstream Auto-Rework Routing (Read-Only Planner)
# ---------------------------------------------------------------------------


def _suggest_downsized_packages(package_name: str | None) -> list[str]:
    """Return smaller standard SMD package candidates for a given passive package (e.g. C0805 -> C0402/C0201)."""
    raw = str(package_name or "").strip()
    if not raw:
        return ["C0402", "C0201"]
    m = _PKG_SIZE_RE.search(raw)
    if not m:
        return ["C0402", "C0201"]
    prefix = (m.group(1) or "C").upper()
    if prefix == "CAP":
        prefix = "C"
    elif prefix == "RES":
        prefix = "R"
    size = m.group(2)
    smaller = _PASSIVE_PACKAGE_DOWNSIZE_LADDER.get(size, ())
    return [f"{prefix}{sz}" for sz in smaller]


def _resolve_current_layer_count(
    evidence: Mapping[str, Any],
    *,
    current_layers: int | None = None,
    stackup_code: str | None = None,
) -> int | None:
    if isinstance(current_layers, int) and not isinstance(current_layers, bool) and current_layers >= 2:
        return current_layers
    for key in ("current_layers", "layer_count", "layers"):
        val = evidence.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 2:
            return val
    st_code = stackup_code or evidence.get("stackup_code") or evidence.get("stackup")
    if isinstance(st_code, str) and st_code.strip():
        try:
            from .stackup_resolver import resolve_stackup

            return resolve_stackup(stackup_code=st_code.strip()).layer_count
        except ValueError:
            pass
    return None


def assess_stackup_upgrade_necessity(
    evidence: Mapping[str, Any] | None = None,
    *,
    current_layers: int | None = None,
    stackup_code: str | None = None,
) -> dict[str, Any]:
    """Determine from physical density/impedance/reference-plane evidence whether a stackup upgrade is truly required.

    Explicitly protects low-cost 2L/4L boards from unnecessary layer/process upgrades when standard
    design rules suffice: returns `upgrade_required=False` and populates `stackup_upgrade_forbidden_reason`.
    """
    ev = dict(evidence or {})
    cur_n = _resolve_current_layer_count(ev, current_layers=current_layers, stackup_code=stackup_code)
    proofs: list[str] = []
    rec_min_layers: int | None = None

    def _bump_min(n: int) -> None:
        nonlocal rec_min_layers
        even_n = n if n % 2 == 0 else n + 1
        rec_min_layers = even_n if rec_min_layers is None else max(rec_min_layers, even_n)

    # 1. Explicit routing/escape layer deficit
    req_route = ev.get("required_routing_layers")
    if req_route is None:
        req_route = ev.get("bga_escape_layers_required")
    avail_route = ev.get("available_routing_layers")
    if isinstance(req_route, int) and isinstance(avail_route, int) and req_route > avail_route:
        proofs.append(f"escape_or_routing_layers_deficit:required={req_route}>available={avail_route}")
        plane_cnt = int(ev.get("min_required_reference_planes") or ev.get("available_plane_layers") or (2 if req_route >= 3 else 0))
        _bump_min(max((cur_n or 2) + 2, req_route + plane_cnt))

    # 2. Fine-pitch high-pin-count BGA escape physics on 2L/4L
    bga_pitch = ev.get("bga_pitch_mm")
    bga_balls = ev.get("bga_ball_count")
    bga_rows = ev.get("bga_signal_rows")
    if isinstance(bga_pitch, (int, float)) and bga_pitch <= 0.65:
        if (isinstance(bga_balls, int) and bga_balls >= 100) or (isinstance(bga_rows, int) and bga_rows >= 4):
            if cur_n is None or cur_n <= 4:
                proofs.append(
                    f"fine_pitch_bga_escape_infeasible:pitch_mm={bga_pitch},balls={bga_balls},rows={bga_rows},layers={cur_n}"
                )
                _bump_min(6 if (bga_balls or 0) < 250 else 8)

    # 3. Controlled-impedance / reference-plane physics impossibility
    min_ref_planes = ev.get("min_required_reference_planes")
    avail_planes = ev.get("available_plane_layers")
    if isinstance(min_ref_planes, int) and isinstance(avail_planes, int) and min_ref_planes > avail_planes:
        proofs.append(f"reference_plane_deficit:required={min_ref_planes}>available={avail_planes}")
        _bump_min(max(4, (cur_n or 2) + 2, min_ref_planes + int(avail_route or 2)))

    if ev.get("controlled_impedance_required") and (
        ev.get("has_adjacent_reference_plane") is False or ev.get("no_reference_plane_possible") is True
    ):
        proofs.append("controlled_impedance_missing_reference_plane")
        _bump_min(max(4, (cur_n or 2) + 2))

    imp_err = ev.get("impedance_error_pct")
    imp_tol = ev.get("max_impedance_tol_pct")
    if (
        isinstance(imp_err, (int, float))
        and isinstance(imp_tol, (int, float))
        and imp_err > imp_tol
        and (ev.get("standard_width_infeasible") or ev.get("dielectric_infeasible"))
    ):
        proofs.append(f"impedance_dielectric_infeasible:error_pct={imp_err}>tol_pct={imp_tol}")
        _bump_min(max(4, (cur_n or 2) + 2))

    # 4. Verified total layer saturation after placement & corridor reroute exhaustion
    if ev.get("density_infeasible") is True and ev.get("all_placement_and_reroute_exhausted") is True:
        proofs.append("verified_routing_density_saturation_after_rework_exhaustion")
        _bump_min(max(4, (cur_n or 2) + 2))

    if ev.get("stackup_physics_infeasible") is True and (ev.get("physics_reason") or ev.get("required_min_layers")):
        proofs.append(str(ev.get("physics_reason") or "stackup_physics_infeasible"))
        _bump_min(int(ev.get("required_min_layers") or max(4, (cur_n or 2) + 2)))

    if proofs:
        return {
            "upgrade_required": True,
            "current_layers": cur_n,
            "recommended_min_layers": rec_min_layers,
            "physics_proof": proofs,
            "stackup_upgrade_forbidden_reason": None,
        }

    if cur_n is not None and cur_n <= 4:
        forbidden = (
            f"Current low-cost {cur_n}L stackup is physically sufficient under standard rules "
            "(no proven escape-layer, reference-plane, or impedance infeasibility); "
            "preserve low-cost stackup and resolve via placement, corridor, or local rework."
        )
    else:
        forbidden = (
            "No physical density, reference-plane, or impedance infeasibility proven for current stackup; "
            "stackup upgrade forbidden until lower-cost rework stages are exhausted."
        )
    return {
        "upgrade_required": False,
        "current_layers": cur_n,
        "recommended_min_layers": None,
        "physics_proof": [],
        "stackup_upgrade_forbidden_reason": forbidden,
    }


def _collect_targets(item: Mapping[str, Any], ctx: Mapping[str, Any]) -> tuple[list[str], list[str], str | None]:
    refs: list[str] = []
    nets: list[str] = []
    for rk in ("ref", "target_ref", "partner_ref", "bga_ref", "cap_ref", "ic_ref"):
        val = item.get(rk)
        if val and str(val).strip() not in refs:
            refs.append(str(val).strip())
    detail = item.get("action_detail")
    if isinstance(detail, Mapping):
        tref = detail.get("target_ref")
        if tref and str(tref).strip() not in refs:
            refs.append(str(tref).strip())
    for rlist_k in ("refs", "colliding_neighbor_refs", "missing_refs"):
        vals = item.get(rlist_k)
        if isinstance(vals, (list, tuple)):
            for v in vals:
                if v and str(v).strip() not in refs:
                    refs.append(str(v).strip())

    for nk in ("net", "power_domain", "present_net", "focus_net"):
        val = item.get(nk)
        if val and str(val).strip() not in nets:
            nets.append(str(val).strip())
    for nlist_k in ("nets", "missing_nets", "missing_members", "present_members"):
        vals = item.get(nlist_k)
        if isinstance(vals, (list, tuple)):
            for v in vals:
                if v and str(v).strip() not in nets:
                    nets.append(str(v).strip())
    if not nets and ctx.get("focus_net"):
        nets.append(str(ctx["focus_net"]))

    group = (
        item.get("bus_group")
        or item.get("group_name")
        or item.get("group")
        or item.get("interface")
        or (detail.get("bus_group") if isinstance(detail, Mapping) else None)
    )
    return refs, nets, (str(group).strip() if group else None)


def classify_upstream_rework_action(
    item: Mapping[str, Any],
    *,
    context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Map one diagnostic finding / feedback item cleanly to an explicit v6.5 upstream rework stage.

    Stages (ordered by upstream authority):
      1. `halt_no_auto_write`: environment / stale artifact / missing tool / spec / model / unknown / export-only
      2. `circuit_change`: schematic / interface / pinmux / half-diff / missing required bus member / termination / ESD
      3. `stackup_reselect`: ONLY when density/impedance/reference-plane physics proves current stackup infeasible
      4. `swap_package`: passive/IC package downsizing (e.g. C0805 -> C0402/C0201) when pocket/dam blocked
      5. `re_place_or_rotate`: module/IC move, rotation, or fanout-edge change (order inversions, non-facing edges, body mismatch)
      6. `group_ripup_reroute`: atomic bus group rip-up & channel/layer reassignment (`ripup_and_reroute_bus_group`)
      7. `local_trace_fix`: minor clearance / detour / glossing / localized open fix on an already-feasible corridor
    """
    ctx = dict(context or {})
    item_dict = dict(item)
    merged_ev = {**ctx, **item_dict}
    code = str(item_dict.get("code") or item_dict.get("rule_id") or item_dict.get("gate") or "").strip().upper()
    reason = str(item_dict.get("reason") or "").strip().upper()
    msg = str(item_dict.get("message") or "").strip()
    combined = f"{code} {reason} {msg.upper()}"
    sugg_action = str(
        item_dict.get("suggested_upstream_action") or item_dict.get("suggested_action") or ""
    ).strip().lower()
    action_detail = dict(item_dict.get("action_detail") or {}) if isinstance(item_dict.get("action_detail"), Mapping) else {}
    blockers = list(item_dict.get("blockers") or ()) if isinstance(item_dict.get("blockers"), (list, tuple)) else []
    blocker_kinds = {str(b.get("kind") or "").strip().lower() for b in blockers if isinstance(b, Mapping)}

    r4 = _classify_single_item(item_dict, context=ctx)
    target_refs, target_nets, target_group = _collect_targets(item_dict, ctx)
    stackup_eval = assess_stackup_upgrade_necessity(merged_ev)

    def _build(
        *,
        stage: str,
        handler: str,
        rationale: str,
        parameters: dict[str, Any] | None = None,
        allow_auto_write: bool = False,
        certainty: str | None = None,
        stackup_forbidden_reason: str | None = None,
        missing_evidence: list[str] | None = None,
    ) -> dict[str, Any]:
        return {
            "stage": stage,
            "stage_priority": REWORK_STAGE_PRIORITY[stage],
            "rule_id": code or str(item_dict.get("interface") or reason or "UNKNOWN"),
            "code": code or reason or "UNKNOWN",
            "r4_attribution": r4["attribution"],
            "r4_domain": r4["domain"],
            "certainty": certainty or r4["certainty"],
            "affected_objects": list(r4["affected_objects"]),
            "target_refs": target_refs,
            "target_nets": target_nets,
            "target_group": target_group,
            "action_handler": handler,
            "parameters": dict(parameters or {}),
            "rationale": rationale,
            "allow_auto_write": bool(allow_auto_write),
            "forbid_gerber_edit": True,
            "allow_constraint_relaxation": False,
            "stackup_upgrade_forbidden_reason": stackup_forbidden_reason,
            "missing_evidence": list(missing_evidence if missing_evidence is not None else r4["missing_evidence"]),
        }

    # --- 1. HALT: Environment, Stale Artifact, Missing Tool, Spec/Load/Model, Export-only, Immutable ---
    if (
        r4["priority_rank"] <= 4
        or r4["domain"] == "export_or_parser_audit"
        or any(
            tok in combined
            for tok in (
                "STALE_ARTIFACT",
                "STALE_OUTPUT",
                "STALE_MANIFEST",
                "HASH_MISMATCH",
                "SHA256_MISMATCH",
                "MANIFEST_MISMATCH",
                "IMMUTABLE_",
                "PATCH_LOCKED_",
                "WRITER_LOCK_CONFLICT",
                "TOOL_MISSING",
            )
        )
        or bool(merged_ev.get("export_only_mismatch"))
        or bool(merged_ev.get("stale_artifact"))
        or str(item_dict.get("origin") or "").strip().lower() in {"export", "gerber_only", "unknown"}
    ):
        return _build(
            stage="halt_no_auto_write",
            handler="halt",
            rationale=r4["recommended_action"]
            if r4["priority_rank"] <= 4 or r4["domain"] == "export_or_parser_audit"
            else "Environment, stale-artifact, hash-mismatch, export-only, or locked-object fault detected; halt without auto-writing copper or relaxing constraints.",
            parameters={"r4_domain": r4["domain"], "reason": reason or code},
            allow_auto_write=False,
            certainty="confirmed" if code else r4["certainty"],
        )

    # --- 2. CIRCUIT CHANGE: Half-diff pair, missing required member, pin-swap, termination, ESD, Tier-5 ---
    if (
        any(
            tok in combined
            for tok in (
                "HALF_DIFF_PAIR",
                "MISSING_REQUIRED_MEMBER",
                "SERIES_NET_MERGED",
                "PIN_SWAP_REQUIRED",
                "MISSING_SERIES_TERMINATION",
                "MISSING_ESD",
                "TERMINATION_REQUIRED",
                "TOPOLOGY_DEFECT",
            )
        )
        or (code in {"TIMING_BUDGET_EXCEEDED", "SKEW_BUDGET_EXCEEDED"} and (item_dict.get("requires_series_termination") or item_dict.get("pin_swap_required")))
        or r4["attribution"] == "circuit_or_interface"
    ):
        return _build(
            stage="circuit_change",
            handler="schematic_circuit_change",
            rationale="Schematic/topology/interface defect (e.g. half-diff pair, missing bus member, pin-swap, series termination, ESD, or verified electrical failure) requires upstream circuit intervention.",
            parameters={
                "missing_members": list(item_dict.get("missing_members") or ()),
                "present_members": list(item_dict.get("present_members") or ()),
                "pin_swap_required": bool(item_dict.get("pin_swap_required")),
                "requires_series_termination": bool(item_dict.get("requires_series_termination")),
            },
            allow_auto_write=False,
            certainty="confirmed",
        )

    # --- 3. STACKUP RESELECT: ONLY when physical density/impedance/reference-plane infeasibility is proven ---
    wants_stackup_check = (
        sugg_action == "stackup_reselect"
        or bool(item_dict.get("request_stackup_upgrade"))
        or bool(item_dict.get("stackup_physics_infeasible"))
        or any(
            tok in combined
            for tok in (
                "STACKUP_INFEASIBLE",
                "STACKUP_DENSITY_INFEASIBLE",
                "IMPEDANCE_STACKUP_INFEASIBLE",
                "NO_REFERENCE_PLANE",
                "BGA_ESCAPE_LAYERS_EXCEEDED",
                "ALL_LAYERS_SATURATED",
            )
        )
        or (code == "LAYER_ROLE_CONFLICT" and item_dict.get("available_routing_layers") == 0)
    )
    if wants_stackup_check or stackup_eval["upgrade_required"]:
        if stackup_eval["upgrade_required"]:
            return _build(
                stage="stackup_reselect",
                handler="reselect_stackup",
                rationale=(
                    "Physical stackup infeasibility proven ("
                    + "; ".join(stackup_eval["physics_proof"])
                    + f"); upgrade stackup to >= {stackup_eval['recommended_min_layers']}L."
                ),
                parameters={
                    "current_layers": stackup_eval["current_layers"],
                    "recommended_min_layers": stackup_eval["recommended_min_layers"],
                    "physics_proof": stackup_eval["physics_proof"],
                },
                allow_auto_write=False,
                certainty="confirmed",
                stackup_forbidden_reason=None,
            )
        # Stackup upgrade requested/considered, but current (e.g. 2L/4L) stackup IS sufficient!
        # Downgrade cleanly to the lowest-cost feasible rework stage and record explicit forbidden reason.
        fallback_stage = (
            "group_ripup_reroute"
            if (target_group or "LAYER" in combined or "BUS" in combined or "CHANNEL" in combined)
            else "re_place_or_rotate"
            if ("CONGEST" in combined or "DENSITY" in combined)
            else "local_trace_fix"
        )
        fallback_handler = {
            "group_ripup_reroute": "ripup_and_reroute_bus_group",
            "re_place_or_rotate": "re_place_or_rotate_module",
            "local_trace_fix": "apply_guarded_local_repair",
        }[fallback_stage]
        return _build(
            stage=fallback_stage,
            handler=fallback_handler,
            rationale=(
                f"Stackup upgrade rejected: {stackup_eval['stackup_upgrade_forbidden_reason']} "
                f"Routing rework to '{fallback_stage}'."
            ),
            parameters={"current_layers": stackup_eval["current_layers"], "target_group": target_group},
            allow_auto_write=False,
            certainty="confirmed",
            stackup_forbidden_reason=stackup_eval["stackup_upgrade_forbidden_reason"],
        )

    # --- 4. SWAP PACKAGE: Decoupling pocket / BGA belly blocked or oversized passive package ---
    is_belly_p4 = (
        any(tok in combined for tok in ("P4_SMD_TOMBSTONE_DAM", "P4_SMALL_SMD_VIA_IN_PAD"))
        and (
            str(item_dict.get("placement_zone") or "").lower() == "bga_belly"
            or bool(item_dict.get("blocked_by_signal_vias"))
            or bool(item_dict.get("blocked_by_balls"))
            or bool(item_dict.get("package_too_large"))
        )
    )
    if (
        sugg_action == "swap_package"
        or is_belly_p4
        or any(
            tok in combined
            for tok in (
                "DECOUPLING_POCKET_BLOCKED",
                "CAP_PACKAGE_TOO_LARGE",
                "PACKAGE_DOWNSIZE_REQUIRED",
                "SWAP_PACKAGE",
                "BLOCKED_BY_SIGNAL_BALLS",
            )
        )
        or (
            bool(item_dict.get("blocked_by_signal_vias") or item_dict.get("blocked_by_balls"))
            and (item_dict.get("cap_ref") or item_dict.get("power_domain") or "DECOUP" in combined)
        )
    ):
        cur_pkg = str(item_dict.get("footprint") or item_dict.get("package") or action_detail.get("current_package") or "").strip()
        rec_pkgs = list(item_dict.get("recommended_packages") or _suggest_downsized_packages(cur_pkg))
        return _build(
            stage="swap_package",
            handler="swap_package_candidate",
            rationale=(
                f"Decoupling/passive pocket blocked under current package '{cur_pkg or 'unknown'}'; "
                f"downsize or substitute verified package ({' -> '.join(rec_pkgs) or 'smaller footprint'})."
            ),
            parameters={
                "target_ref": target_refs[0] if target_refs else None,
                "current_package": cur_pkg or None,
                "recommended_packages": rec_pkgs,
                "power_domain": item_dict.get("power_domain") or action_detail.get("power_domain"),
                "reason": reason or str(action_detail.get("reason") or "pocket_blocked"),
            },
            allow_auto_write=False,
            certainty="confirmed",
            stackup_forbidden_reason=stackup_eval["stackup_upgrade_forbidden_reason"],
        )

    # --- 5. RE-PLACE OR ROTATE: Congestion inversions, non-facing edges, footprint body mismatch, movable P4 ---
    order_inv = int(item_dict.get("order_inversions") or action_detail.get("order_inversions") or 0)
    non_facing = int(item_dict.get("non_facing_exit_edges") or 0)
    has_non_facing_blocker = "non_facing_exit_edge" in blocker_kinds or non_facing > 0
    has_crossing_blocker = "endpoint_crossing" in blocker_kinds or order_inv >= 2
    is_p4_movable = (
        any(tok in combined for tok in ("P4_SMD_TOMBSTONE_DAM", "P4_SMALL_SMD_VIA_IN_PAD"))
        and not bool(item_dict.get("via_only_repositionable"))
    )
    if (
        sugg_action in {"rotate_part", "move_part", "change_fanout_edge", "re_place_or_rotate"}
        or has_non_facing_blocker
        or has_crossing_blocker
        or is_p4_movable
        or any(
            tok in combined
            for tok in (
                "FOOTPRINT_BODY_MISMATCH",
                "SHRUNK_BODY",
                "OVERSIZED_BODY",
                "ROTATED_90_BODY",
                "BODY_COLLISION",
                "FOOTPRINT_COLLISION",
                "OVERLAP",
                "OFFBOARD",
                "CONN_BACKWARD",
                "SPLIT_ISLAND",
                "PROXIMITY",
                "POWER_LOOP_EXCEEDED",
                "DECOUPLING_LOOP_EXCEEDED",
            )
        )
    ):
        rec_angle = item_dict.get("recommended_angle", action_detail.get("recommended_angle"))
        rec_edge = item_dict.get("recommended_exit_edge", action_detail.get("recommended_exit_edge"))
        has_concrete_pose = (
            rec_angle is not None
            or item_dict.get("target_xy_mil") is not None
            or item_dict.get("delta_xy_mil") is not None
        )
        can_auto_place = bool(
            target_refs
            and has_concrete_pose
            and ctx.get("ref_lock_checked") is True
            and ctx.get("ref_is_locked") is False
        )
        return _build(
            stage="re_place_or_rotate",
            handler="re_place_or_rotate_module",
            rationale=(
                "Placement/orientation or entity-body conflict detected "
                f"(order_inversions={order_inv}, non_facing_edges={non_facing}, code={code or sugg_action}); "
                "re-place, rotate module, or realign exit edge before rerouting."
            ),
            parameters={
                "target_ref": target_refs[0] if target_refs else None,
                "suggested_subaction": sugg_action or ("rotate_part" if rec_angle is not None else "move_part"),
                "recommended_angle": rec_angle,
                "recommended_exit_edge": rec_edge,
                "target_xy_mil": item_dict.get("target_xy_mil"),
                "delta_xy_mil": item_dict.get("delta_xy_mil"),
                "order_inversions": order_inv,
                "non_facing_exit_edges": non_facing or (1 if has_non_facing_blocker else 0),
                "colliding_neighbor_refs": list(item_dict.get("colliding_neighbor_refs") or ()),
            },
            allow_auto_write=can_auto_place,
            certainty="confirmed",
            stackup_forbidden_reason=stackup_eval["stackup_upgrade_forbidden_reason"],
        )

    # --- 6. GROUP RIP-UP & REROUTE: Layer-role conflicts, fallback_to_trunk_required, timing/bus channel congestion ---
    is_timing_group = (
        bool(item_dict.get("fallback_to_trunk_required"))
        or (
            any(tok in combined for tok in ("TIMING_BUDGET_EXCEEDED", "SKEW_BUDGET_EXCEEDED", "INTRA_PAIR_SKEW_EXCEEDED"))
            and not bool(item_dict.get("meander_tunable"))
        )
    )
    has_channel_deficit = item_dict.get("channel_margin") is not None and int(item_dict["channel_margin"]) < 0
    is_bus_unrouted_or_short = (
        bool(target_group or item_dict.get("corridor_congested") or has_channel_deficit)
        and any(tok in combined for tok in ("UNROUTED", "OPEN", "SHORT", "CHANNEL", "DEFICIT", "CONGEST", "BUS", "GROUP"))
    )
    if (
        code in {"LAYER_ROLE_CONFLICT", "ILLEGAL_LAYER_ID", "BUS_CHANNEL_DEFICIT", "GROUP_ROUTING_BLOCKED", "CORRIDOR_CONGESTED"}
        or sugg_action == "change_layer"
        or is_timing_group
        or is_bus_unrouted_or_short
        or has_channel_deficit
        or "channel_deficit" in blocker_kinds
    ):
        return _build(
            stage="group_ripup_reroute",
            handler="ripup_and_reroute_bus_group",
            rationale=(
                "Bus/group corridor, layer-role, or trunk-timing conflict requires atomic group rip-up "
                "and channel/layer reassignment via ripup_and_reroute_bus_group."
            ),
            parameters={
                "target_group": target_group,
                "target_nets": target_nets,
                "current_layer_id": item_dict.get("layer_id") or action_detail.get("current_layer_id"),
                "preferred_layer_id": item_dict.get("recommended_layer_id"),
                "fallback_to_trunk_required": bool(item_dict.get("fallback_to_trunk_required")),
                "channel_margin": item_dict.get("channel_margin"),
            },
            allow_auto_write=bool(
                item_dict.get("target_river") is not None
                and ctx.get("net_lock_checked") is True
                and ctx.get("net_is_locked") is False
            ),
            certainty="confirmed",
            stackup_forbidden_reason=stackup_eval["stackup_upgrade_forbidden_reason"],
        )

    # --- 7. LOCAL TRACE FIX: Localized open/unrouted signal, source-confirmed clearance short, detour/gloss/DRC ---
    is_source_short = (
        code in {"SHORT_CIRCUIT", "COPPER_SHORT", "PATH_NET_SHORT"}
        and not ctx.get("net_is_locked", False)
        and not ctx.get("export_only_mismatch", False)
    )
    is_artwork_short_unconfirmed = "SHORT" in code and not is_source_short and not bool(item_dict.get("source_confirmed"))
    if is_artwork_short_unconfirmed:
        return _build(
            stage="halt_no_auto_write",
            handler="halt",
            rationale="Unconfirmed or export-side short requires root-cause isolation before modifying layout; never edit Gerber.",
            parameters={"r4_domain": r4["domain"]},
            allow_auto_write=False,
            certainty="confirmed",
        )

    if (
        is_source_short
        or any(
            tok in combined
            for tok in (
                "UNROUTED_SIGNAL",
                "P0_UNROUTED_NET",
                "COPPER_OPEN",
                "PATH_NET_OPEN",
                "PATH_NET_UNROUTED",
                "PATH_LIMIT_EXCEEDED",
                "DETOUR_EXCESS",
                "MEANDER_SELF_COUPLING",
                "TIMING_BUDGET_EXCEEDED",
                "MINOR_CLEARANCE",
                "CLEARANCE_VIOLATION",
                "P4_SMD_TOMBSTONE_DAM",
                "EPRJ3_DRC_ERROR",
                "DRC",
                "SILK",
                "STUB",
                "STITCH",
                "POUR",
                "RETURN",
                "REFERENCE_VOID",
                "SPLIT_CROSSING",
                "CROSSTALK",
            )
        )
        or r4["domain"] in {"local_reroute", "dfm_and_signoff_polish"}
    ):
        return _build(
            stage="local_trace_fix",
            handler="apply_guarded_local_repair",
            rationale=(
                "Localized clearance, detour, glossing, or open-signal fault on a feasible corridor; "
                "apply bounded local trace repair and re-verify independently."
            ),
            parameters={
                "target_nets": target_nets,
                "endpoints": list(item_dict.get("endpoints") or ()),
                "patch": item_dict.get("patch"),
                "is_short_clearance_fix": is_source_short,
            },
            allow_auto_write=bool(r4["allow_auto_write"]) or bool(
                (code == "UNROUTED_SIGNAL" or is_source_short)
                and target_nets
                and ctx.get("source_board_confirmed_open", is_source_short) is True
                and ctx.get("net_lock_checked") is True
                and ctx.get("net_is_locked") is False
            ),
            certainty="confirmed",
            stackup_forbidden_reason=stackup_eval["stackup_upgrade_forbidden_reason"],
        )

    # --- Fallback: Unknown fault -> strict fail-closed HALT ---
    return _build(
        stage="halt_no_auto_write",
        handler="halt",
        rationale=f"Unclassified or insufficient evidence for '{code or msg[:60] or 'unknown'}'; halt without modifying board.",
        parameters={"r4_domain": r4["domain"]},
        allow_auto_write=False,
        certainty="unknown",
        missing_evidence=["sufficient_root_cause_evidence"],
    )


def plan_rework_actions(
    findings: Sequence[Mapping[str, Any]] | None = None,
    *,
    report: Mapping[str, Any] | None = None,
    congestion_feedback: Sequence[Mapping[str, Any]] | None = None,
    decoupling_report: Mapping[str, Any] | None = None,
    timing_reports: Sequence[Mapping[str, Any]] | None = None,
    footprint_body_audit: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Synthesize a prioritized, read-only upstream rework plan from all diagnostic evidence sources."""
    ctx = dict(context or {})
    raw_items: list[dict[str, Any]] = [dict(f) for f in (findings or ())]

    rep_dict = dict(report) if report is not None else None
    r4_diag = diagnose_failure_evidence(
        [dict(f) for f in (findings or ())],
        report=rep_dict,
        context=ctx,
    )

    if rep_dict is not None:
        if rep_dict.get("stale_artifact_detected") or rep_dict.get("stale_output_detected"):
            raw_items.append(
                {
                    "code": "STALE_ARTIFACT",
                    "verdict": "FAIL",
                    "message": "Artifact/board hash mismatch detected; halt without modifying board.",
                }
            )
        for chk in rep_dict.get("checks") or ():
            if not isinstance(chk, Mapping):
                continue
            v = str(chk.get("verdict") or chk.get("state") or "").upper()
            if chk.get("required") is False and v in {"UNMEASURED", "NOT_APPLICABLE"}:
                continue
            if v == "FAIL" or (v == "UNMEASURED" and chk.get("required") is not False):
                raw_items.append(dict(chk))
        for fnd in rep_dict.get("findings") or ():
            if isinstance(fnd, Mapping):
                sev = str(fnd.get("severity") or "").lower()
                v = str(fnd.get("verdict") or "").upper()
                if sev in {"error", "blocker", "warning", "warn"} or v in {"FAIL", "UNMEASURED"}:
                    raw_items.append(dict(fnd))
        if congestion_feedback is None and isinstance(rep_dict.get("congestion_feedback"), Sequence):
            congestion_feedback = rep_dict["congestion_feedback"]
        if decoupling_report is None and isinstance(rep_dict.get("decoupling_report"), Mapping):
            decoupling_report = rep_dict["decoupling_report"]
        if timing_reports is None and isinstance(rep_dict.get("timing_reports"), Sequence):
            timing_reports = rep_dict["timing_reports"]
        if footprint_body_audit is None and isinstance(rep_dict.get("footprint_body_audit"), Mapping):
            footprint_body_audit = rep_dict["footprint_body_audit"]

    # Ingest D006 `congestion_feedback`
    for fb in congestion_feedback or ():
        if not isinstance(fb, Mapping):
            continue
        fb_copy = dict(fb)
        fb_copy.setdefault("code", "CONGESTION_FEEDBACK")
        raw_items.append(fb_copy)

    # Ingest D006 `decoupling_report`
    if isinstance(decoupling_report, Mapping):
        for rej in decoupling_report.get("rejected_candidates") or ():
            if not isinstance(rej, Mapping):
                continue
            rej_item = dict(rej)
            rej_item.setdefault("code", "DECOUPLING_POCKET_BLOCKED")
            if rej_item.get("cap_ref"):
                rej_item.setdefault("ref", rej_item["cap_ref"])
            raw_items.append(rej_item)
        if decoupling_report.get("p4_all_caps_clean") is False:
            raw_items.append(
                {
                    "code": "P4_SMD_TOMBSTONE_DAM",
                    "ref": decoupling_report.get("bga_ref"),
                    "placement_zone": "bga_belly",
                    "blocked_by_signal_vias": True,
                    "message": "Decoupling report flagged P4 SMD tombstone/via-dam violation in BGA belly.",
                }
            )

    # Ingest v6.4 timing/meander reports (`fallback_to_trunk_required` / `TIMING_BUDGET_EXCEEDED`)
    for trep in timing_reports or ():
        if not isinstance(trep, Mapping):
            continue
        if trep.get("fallback_to_trunk_required") or str(trep.get("status") or "").upper() == "FAIL":
            raw_items.append(
                {
                    "code": "TIMING_BUDGET_EXCEEDED",
                    "group": trep.get("group"),
                    "fallback_to_trunk_required": bool(trep.get("fallback_to_trunk_required")),
                    "meander_tunable": bool(
                        not trep.get("fallback_to_trunk_required")
                        and trep.get("self_coupling_ok", True)
                        and trep.get("neighbor_crosstalk_ok", True)
                    ),
                    "message": str(
                        trep.get("fallback_reason")
                        or f"Timing budget failed on group '{trep.get('group')}' (margin_ps={trep.get('worst_margin_ps')})."
                    ),
                }
            )

    # Ingest v6.2 footprint body outline audit (`FOOTPRINT_BODY_MISMATCH`)
    if isinstance(footprint_body_audit, Mapping):
        for bitem in footprint_body_audit.get("items") or ():
            if not isinstance(bitem, Mapping):
                continue
            b_status = str(bitem.get("status") or "").upper()
            n_col = list(bitem.get("colliding_neighbor_refs") or ())
            if b_status == "DISCREPANCY" or n_col:
                raw_items.append(
                    {
                        "code": "FOOTPRINT_BODY_MISMATCH",
                        "ref": bitem.get("ref"),
                        "discrepancy_type": bitem.get("discrepancy_type"),
                        "colliding_neighbor_refs": n_col,
                        "message": (
                            f"Footprint body discrepancy '{bitem.get('discrepancy_type')}' on "
                            f"'{bitem.get('ref')}' with neighbor collisions {n_col}."
                        ),
                    }
                )

    if ctx.get("stale_previous_output") or ctx.get("stale_artifact"):
        raw_items.append(
            {
                "code": "STALE_ARTIFACT",
                "verdict": "FAIL",
                "message": "Stale output/artifact context flag set; halt without modifying board.",
            }
        )

    stackup_summary = assess_stackup_upgrade_necessity(ctx)

    if not raw_items:
        if rep_dict is not None and str(rep_dict.get("verdict") or "").upper() in {"FAIL", "UNMEASURED"}:
            halt_act = classify_upstream_rework_action(
                {"code": "UNKNOWN", "message": "Failure reported without structured diagnostic evidence."},
                context=ctx,
            )
            return {
                "schema": REWORK_PLAN_SCHEMA,
                "read_only": True,
                "write_calls": 0,
                "primary_stage": "halt_no_auto_write",
                "halt_required": True,
                "allow_any_auto_write": False,
                "stackup_upgrade_allowed": False,
                "stackup_upgrade_forbidden_reason": stackup_summary["stackup_upgrade_forbidden_reason"],
                "stages_present": ["halt_no_auto_write"],
                "actions": [halt_act],
                "r4_diagnosis": r4_diag,
            }
        return {
            "schema": REWORK_PLAN_SCHEMA,
            "read_only": True,
            "write_calls": 0,
            "primary_stage": "none",
            "halt_required": False,
            "allow_any_auto_write": False,
            "stackup_upgrade_allowed": False,
            "stackup_upgrade_forbidden_reason": stackup_summary["stackup_upgrade_forbidden_reason"],
            "stages_present": [],
            "actions": [],
            "r4_diagnosis": r4_diag,
        }

    actions: list[dict[str, Any]] = []
    seen_keys: set[tuple[Any, ...]] = set()
    for item in raw_items:
        act = classify_upstream_rework_action(item, context=ctx)
        dedup_k = (
            act["stage"],
            act["rule_id"],
            tuple(act["target_refs"]),
            tuple(act["target_nets"]),
            act["target_group"],
            act["rationale"],
        )
        if dedup_k in seen_keys:
            continue
        seen_keys.add(dedup_k)
        actions.append(act)

    actions.sort(key=lambda a: (a["stage_priority"], a["rule_id"]))

    halt_required = any(a["stage"] == "halt_no_auto_write" for a in actions)
    if halt_required:
        for a in actions:
            a["allow_auto_write"] = False

    stackup_allowed = any(a["stage"] == "stackup_reselect" for a in actions) and not halt_required
    forbidden_reason: str | None = None
    if not stackup_allowed:
        forbidden_reason = next(
            (a["stackup_upgrade_forbidden_reason"] for a in actions if a.get("stackup_upgrade_forbidden_reason")),
            stackup_summary["stackup_upgrade_forbidden_reason"],
        )

    stages_present = list(dict.fromkeys(a["stage"] for a in actions))
    return {
        "schema": REWORK_PLAN_SCHEMA,
        "read_only": True,
        "write_calls": 0,
        "primary_stage": actions[0]["stage"],
        "halt_required": halt_required,
        "allow_any_auto_write": any(a["allow_auto_write"] for a in actions),
        "stackup_upgrade_allowed": stackup_allowed,
        "stackup_upgrade_forbidden_reason": forbidden_reason,
        "stages_present": stages_present,
        "actions": actions,
        "r4_diagnosis": r4_diag,
    }


__all__ = [
    "DIAGNOSIS_SCHEMA",
    "REWORK_PLAN_SCHEMA",
    "REWORK_STAGES",
    "REWORK_STAGE_PRIORITY",
    "TIER_PRIORITY",
    "assess_stackup_upgrade_necessity",
    "classify_upstream_rework_action",
    "diagnose_failure_evidence",
    "plan_rework_actions",
]
