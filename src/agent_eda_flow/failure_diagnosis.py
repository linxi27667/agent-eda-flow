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

from typing import Any

DIAGNOSIS_SCHEMA = "agent-eda-flow/failure-diagnosis/v1"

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


__all__ = ["DIAGNOSIS_SCHEMA", "TIER_PRIORITY", "diagnose_failure_evidence"]
