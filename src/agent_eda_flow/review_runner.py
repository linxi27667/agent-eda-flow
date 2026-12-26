"""Context-Economic One-Shot Hardware Review Snapshot (`agent-eda review` / MCP `eda_review_snapshot`).

Loads an `.eprj3` folder or `.epro2` archive ONCE and executes all deterministic engines in ~1 second:
  1. Optional 5-Table Hardware Spec Freeze Gate (`spec_gate`);
  2. Deterministic Netlist / Surge / BOM LCSC Gate (`audit`);
  3. Reverse Analog/Power Physics Solver, Rail Voltage Propagation & ESD Matrix (`physics_solver`);
  4. JLCPCB Basic vs Extended (`¥20/part`) SMT Feeder Cost Optimizer (`bom_optimizer`);
  5. 10-Gate Industrial PCB Deep Auditor (`pcb_audit`) + 6-Gate Fourth-Order Sign-Off (`signoff_engine`);
  6. Optional artifacts: `pcb_audit.svg`, `signoff_4layer.svg`, `contact_sheet.svg`, `ibom.html`,
     and single-file Flat-White + ISA-101 HTML5 `signoff_workbench.html`.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .audit import audit_enet_data
from .board_plan import load_board_plan
from .board_views import extract_unrouted_airwires, measure_routing_quality
from .bom_optimizer import optimize_bom_from_enet
from .candidate_optimizer import (
    _detect_layer_role_violations,
    _detect_pcb_half_diff_violations,
    _detect_pour_masked_unrouted_signals,
    _required_nets_from_pcb,
    describe_pcb_geometry,
    verify_candidate_copper_connectivity,
)
from .eprj3_bridge import run_full_eprj3_gates
from .eprj3_parser import (
    active_copper_layers,
    extract_enet_from_project,
    load_project_docs,
    parse_pcb_from_docs,
)
from .evidence import digest, project_files, sha
from .failure_diagnosis import diagnose_failure_evidence, plan_rework_actions
from .handoff import generate_handoff_bundle
from .ibom import render_ibom_html
from .lens import render_contact_sheet_svg, render_signoff_workbench_html
from .pcb_audit import audit_pcb_geometry, render_pcb_audit_svg
from .pcb_inspector import audit_footprint_body_discrepancies
from .physics_solver import solve_schematic_physics
from .power_graph import build_power_tree_report, render_power_tree_svg
from .si_pi_engine import audit_pcb_power_integrity
from .signoff_engine import render_signoff_layers_svg, run_production_signoff
from .spec_gate import validate_design_spec
from .verdict import check, decide

INDEPENDENT_REVIEW_SCHEMA = "agent-eda-flow/independent-engineering-review/v1"
REVIEW_STATES: tuple[str, ...] = ("PASS", "FAIL", "UNMEASURED", "UNSUPPORTED", "NOT_APPLICABLE")
MATURITY_TIERS: tuple[str, ...] = ("tool_test", "design_file_pass", "fab_ready", "prototype_verified")


def run_one_shot_review(
    project_path: Path,
    *,
    spec_path: Path | None = None,
    out_dir: Path | None = None,
    html_out: Path | None = None,
    pcb_title: str | None = None,
    live_stock: bool = False,
    compact: bool = False,
) -> dict[str, Any]:
    """Execute the full-stack hardware review in a single pass and return a compact executive snapshot."""
    spec_res = validate_design_spec(spec_path) if spec_path else None
    enet = extract_enet_from_project(project_path)
    netlist_res = audit_enet_data(enet)
    physics_res = solve_schematic_physics(enet)
    bom_res = optimize_bom_from_enet(enet, live_stock=live_stock)

    docs = load_project_docs(project_path)
    has_pcb = any(d.doc_type == "PCB" for d in docs)
    pcb_res: dict[str, Any] | None = None
    signoff_res: dict[str, Any] | None = None
    pi_res: dict[str, Any] | None = None
    artifacts: dict[str, str] = {}

    audit_svg_str = ""
    layers_svg_str = ""
    lens_svg_str = ""
    pins_h_str = ""
    power_tree_rep = build_power_tree_report(enet)
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
        pt_file = out_dir / "power_tree.svg"
        pt_file.write_text(render_power_tree_svg(power_tree_rep), encoding="utf-8")
        artifacts["power_tree_svg"] = str(pt_file.resolve())

    try:
        pins_h_str = generate_handoff_bundle(enet, project_name=project_path.stem)["board_pins_h"]
    except ValueError:
        pins_h_str = ""

    if has_pcb:
        pcb = parse_pcb_from_docs(docs, pcb_title=pcb_title)
        pcb_res = audit_pcb_geometry(pcb)
        signoff_res = run_production_signoff(pcb)
        pi_res = audit_pcb_power_integrity(pcb)
        if out_dir is not None or html_out is not None:
            audit_svg_str = render_pcb_audit_svg(pcb, pcb_res)
            layers_svg_str = render_signoff_layers_svg(pcb, signoff_res)
            lens_svg_str = render_contact_sheet_svg(pcb, focus_group="polarized")
        if out_dir is not None:
            out_dir.mkdir(parents=True, exist_ok=True)
            svg_file = out_dir / "pcb_audit.svg"
            layers_file = out_dir / "signoff_4layer.svg"
            lens_file = out_dir / "contact_sheet.svg"
            ibom_file = out_dir / "ibom.html"
            wb_file = out_dir / "signoff_workbench.html"
            svg_file.write_text(audit_svg_str, encoding="utf-8")
            layers_file.write_text(layers_svg_str, encoding="utf-8")
            lens_file.write_text(lens_svg_str, encoding="utf-8")
            ibom_file.write_text(render_ibom_html(pcb), encoding="utf-8")
            artifacts["pcb_audit_svg"] = str(svg_file.resolve())
            artifacts["signoff_4layer_svg"] = str(layers_file.resolve())
            artifacts["contact_sheet_svg"] = str(lens_file.resolve())
            artifacts["ibom_html"] = str(ibom_file.resolve())
            if html_out is None:
                html_out = wb_file

    eprj3_gates: dict[str, Any] | None = None
    if (project_path.is_dir() and any(project_path.glob("*.eprj3"))) or project_path.suffix.lower() == ".eprj3":
        edir = project_path if project_path.is_dir() else project_path.parent
        try:
            eprj3_gates = run_full_eprj3_gates(edir)
        except (OSError, RuntimeError):
            eprj3_gates = {"passed": None}

    requested = {"netlist": netlist_res, "physics": physics_res}
    if spec_path:
        requested["spec"] = spec_res
    if has_pcb:
        requested.update(pcb=pcb_res, fourth_order_signoff=signoff_res)
    if eprj3_gates is not None:
        requested["eprj3"] = eprj3_gates
    rows = [check(name, value.get("passed") if value else None) for name, value in requested.items()]
    hashes = {"board": digest(project_files(project_path))}
    if spec_path:
        hashes["spec"] = sha(spec_path.read_bytes())
    cap = 5 if compact else 15
    report: dict[str, Any] = {
        **decide("design", "internal", set(requested), rows, hashes),
        "project_path": str(project_path),
        "executive_summary": {
            "spec_passed": spec_res["passed"] if spec_res else None,
            "netlist_errors": netlist_res["summary"]["error_count"],
            "netlist_warnings": netlist_res["summary"]["warning_count"],
            "physics_errors": physics_res["summary"]["error_count"],
            "physics_warnings": physics_res["summary"]["warning_count"],
            "regulators_solved": physics_res["regulators"],
            "adc_dividers_solved": physics_res["adc_dividers"],
            "propagated_rail_voltages": physics_res.get("propagated_rail_voltages", {}),
            "bom_unique_lines": bom_res["summary"]["unique_bom_lines"],
            "bom_extended_feeder_fee_cny": bom_res["summary"]["estimated_extended_feeder_fee_cny"],
            "bom_potential_savings_cny": bom_res["summary"]["potential_feeder_savings_cny"],
            "pcb_errors": pcb_res["summary"]["error_count"] if pcb_res else None,
            "pcb_warnings": pcb_res["summary"]["warning_count"] if pcb_res else None,
            "signoff_errors": signoff_res["summary"]["error_count"] if signoff_res else None,
            "return_path_split_crossings": signoff_res["summary"]["return_path_split_crossings"] if signoff_res else 0,
            "power_rails_ir_drop": pi_res["rails"] if pi_res else [],
            "power_tree_summary": power_tree_rep["summary"],
            "eprj3_gates_passed": eprj3_gates["passed"] if eprj3_gates else None,
        },
        "artifacts": artifacts,
        "top_findings": {
            "netlist_errors": netlist_res["errors"][:cap],
            "netlist_warnings": netlist_res["warnings"][:cap],
            "physics_and_esd": physics_res["findings"][:cap],
            "bom_basic_swaps": bom_res["basic_replacements"][:cap],
            "pcb": (pcb_res["findings"][: (8 if compact else 20)] if pcb_res else []),
            "fourth_order_signoff": (signoff_res["findings"][:cap] if signoff_res else []),
            "power_integrity": (pi_res["pi_warnings"][:cap] if pi_res else []),
        },
    }

    if report.get("verdict") in {"FAIL", "UNMEASURED"}:
        from .failure_diagnosis import diagnose_failure_evidence

        raw_review_findings: list[dict[str, Any]] = []
        raw_review_findings.extend(netlist_res.get("errors") or [])
        raw_review_findings.extend(physics_res.get("findings") or [])
        if pcb_res:
            raw_review_findings.extend(pcb_res.get("findings") or [])
        if signoff_res:
            raw_review_findings.extend(signoff_res.get("findings") or [])
        report["diagnosis"] = diagnose_failure_evidence(raw_review_findings, report=report)

    if html_out is not None:
        html_out.parent.mkdir(parents=True, exist_ok=True)
        wb_html = render_signoff_workbench_html(
            report,
            audit_svg=audit_svg_str,
            signoff_layers_svg=layers_svg_str,
            contact_sheet_svg=lens_svg_str,
            board_pins_h=pins_h_str,
        )
        html_out.write_text(wb_html, encoding="utf-8")
        artifacts["signoff_workbench_html"] = str(html_out.resolve())

    return report


# ---------------------------------------------------------------------------
# v6.5 Independent Honest Engineering Review Runner
# ---------------------------------------------------------------------------


def _rollup_review_states(states: Sequence[str], *, ignore_na: bool = True) -> str:
    """Roll up 5-state honest check outcomes strictly: FAIL > UNSUPPORTED > UNMEASURED > PASS."""
    valid = [str(s).upper() for s in states if s]
    if ignore_na:
        valid = [s for s in valid if s != "NOT_APPLICABLE"]
    if not valid:
        return "NOT_APPLICABLE"
    if "FAIL" in valid:
        return "FAIL"
    if "UNSUPPORTED" in valid:
        return "UNSUPPORTED"
    if "UNMEASURED" in valid:
        return "UNMEASURED"
    return "PASS"


def _check_artifact_freshness(
    project_path: Path,
    actual_files: list[tuple[str, str]],
    actual_board_sha256: str,
    actual_geometry_sha256: str | None,
    *,
    expected_board_sha256: str | None = None,
    expected_manifest: Mapping[str, Any] | Path | str | None = None,
) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
    """Verify board SHA-256 and manifest freshness; NEVER marks stale or mismatched hashes as PASS."""
    if expected_board_sha256 is None and expected_manifest is None:
        return (
            "NOT_APPLICABLE",
            [],
            {
                "checked": False,
                "actual_board_sha256": actual_board_sha256,
                "actual_geometry_sha256": actual_geometry_sha256,
                "reason": "no_expected_hash_or_manifest_supplied",
            },
        )

    mismatches: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []

    if expected_board_sha256 is not None:
        exp_sha = str(expected_board_sha256).strip().lower()
        if exp_sha != actual_board_sha256.lower():
            mismatches.append(
                {
                    "field": "board_sha256",
                    "expected": exp_sha,
                    "actual": actual_board_sha256,
                }
            )
            findings.append(
                {
                    "code": "STALE_ARTIFACT",
                    "severity": "error",
                    "verdict": "FAIL",
                    "message": (
                        f"Board SHA-256 mismatch: expected '{exp_sha[:16]}...' "
                        f"but disk board is '{actual_board_sha256[:16]}...'."
                    ),
                }
            )

    manifest_data: dict[str, Any] | None = None
    if expected_manifest is not None:
        if isinstance(expected_manifest, (str, Path)):
            mpath = Path(expected_manifest)
            if not mpath.is_file():
                mismatches.append({"field": "manifest_file", "expected": str(mpath), "actual": "MISSING"})
                findings.append(
                    {
                        "code": "STALE_ARTIFACT",
                        "severity": "error",
                        "verdict": "FAIL",
                        "message": f"Expected manifest file does not exist: {mpath}.",
                    }
                )
            else:
                try:
                    loaded = json.loads(mpath.read_text(encoding="utf-8-sig"))
                    if not isinstance(loaded, dict):
                        raise ValueError("Manifest is not a JSON object")
                    manifest_data = loaded
                except (OSError, ValueError) as exc:
                    mismatches.append({"field": "manifest_file", "error": str(exc)})
                    findings.append(
                        {
                            "code": "STALE_ARTIFACT",
                            "severity": "error",
                            "verdict": "FAIL",
                            "message": f"Expected manifest file is unreadable/corrupt: {exc}.",
                        }
                    )
        else:
            manifest_data = dict(expected_manifest)

    if manifest_data is not None:
        for bkey in ("board_sha256", "project_files_sha256", "raw_files_sha", "board"):
            exp_val = manifest_data.get(bkey)
            if isinstance(exp_val, str) and exp_val.strip():
                if exp_val.strip().lower() != actual_board_sha256.lower():
                    mismatches.append({"field": f"manifest.{bkey}", "expected": exp_val, "actual": actual_board_sha256})
                    findings.append(
                        {
                            "code": "STALE_ARTIFACT",
                            "severity": "error",
                            "verdict": "FAIL",
                            "message": f"Manifest field '{bkey}' ({exp_val[:16]}...) does not match disk board ({actual_board_sha256[:16]}...).",
                        }
                    )
        exp_geom = manifest_data.get("geometry_sha256") or manifest_data.get("selected_geometry")
        if isinstance(exp_geom, str) and exp_geom.strip() and actual_geometry_sha256 is not None:
            if exp_geom.strip().lower() != actual_geometry_sha256.lower():
                mismatches.append({"field": "manifest.geometry_sha256", "expected": exp_geom, "actual": actual_geometry_sha256})
                findings.append(
                    {
                        "code": "STALE_ARTIFACT",
                        "severity": "error",
                        "verdict": "FAIL",
                        "message": f"Manifest geometry SHA-256 ({exp_geom[:16]}...) does not match disk PCB geometry ({actual_geometry_sha256[:16]}...).",
                    }
                )
        exp_files = manifest_data.get("files")
        if isinstance(exp_files, Mapping):
            actual_map = dict(actual_files)
            for rel_p, exp_fsha in sorted(exp_files.items()):
                act_fsha = actual_map.get(str(rel_p))
                if act_fsha is None or str(exp_fsha).strip().lower() != act_fsha.lower():
                    mismatches.append({"field": f"manifest.files[{rel_p}]", "expected": exp_fsha, "actual": act_fsha})
                    findings.append(
                        {
                            "code": "STALE_ARTIFACT",
                            "severity": "error",
                            "verdict": "FAIL",
                            "message": f"Manifest file '{rel_p}' hash mismatch or missing on disk.",
                        }
                    )

    state = "FAIL" if mismatches else "PASS"
    return (
        state,
        findings,
        {
            "checked": True,
            "actual_board_sha256": actual_board_sha256,
            "actual_geometry_sha256": actual_geometry_sha256,
            "mismatch_count": len(mismatches),
            "mismatches": mismatches,
        },
    )


def run_independent_engineering_review(
    project_path: Path | str,
    *,
    pcb_title: str | None = None,
    fab_dir: Path | str | None = None,
    plane_plan: dict[str, Any] | None = None,
    reference_body_outlines: dict[str, Any] | None = None,
    actual_body_outlines: dict[str, Any] | None = None,
    expected_board_sha256: str | None = None,
    expected_manifest: Mapping[str, Any] | Path | str | None = None,
    board_plan_path: Path | str | None = None,
    interfaces: Sequence[Any] | None = None,
    stackup: Any | None = None,
    hardware_lab_evidence: Mapping[str, Any] | None = None,
    tool_test_evidence: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute an independent, fresh-disk, honest 5-state / 4-tier engineering review.

    Honest 5-state contract:
      - `PASS`, `FAIL`, `UNMEASURED`, `UNSUPPORTED`, `NOT_APPLICABLE`
    Separated 4-tier maturity contract (`stage_verdicts`):
      - `tool_test`
      - `design_file_pass`
      - `fab_ready`
      - `prototype_verified` (ALWAYS `UNMEASURED` unless verified real hardware lab evidence is supplied)

    Core invariants:
      - Always re-reads project documents from disk (`load_project_docs` + `parse_pcb_from_docs`);
      - NEVER masks unrouted signal pins behind copper pours/planes;
      - NEVER marks stale/mismatched SHA-256 hashes or manifests as `PASS`;
      - Automatically attaches `diagnosis` + `rework_plan` whenever any check is `FAIL`.
    """
    proj = Path(project_path).resolve()
    actual_files = project_files(proj)
    actual_board_sha256 = digest(actual_files)
    docs = load_project_docs(proj)
    pcb = parse_pcb_from_docs(docs, pcb_title=pcb_title)
    geom_desc = describe_pcb_geometry(pcb)
    actual_geom_sha = geom_desc["sha256"]
    bp = load_board_plan(Path(board_plan_path)) if board_plan_path else None
    cu_layers = active_copper_layers(pcb)

    checks_map: dict[str, dict[str, Any]] = {}
    all_findings: list[dict[str, Any]] = []

    def _record_check(
        name: str,
        state: str,
        *,
        summary: str = "",
        detail: dict[str, Any] | None = None,
        findings: list[dict[str, Any]] | None = None,
    ) -> None:
        st_u = str(state).upper()
        if st_u not in REVIEW_STATES:
            st_u = "UNMEASURED"
        checks_map[name] = {
            "rule_id": name,
            "state": st_u,
            "verdict": st_u,
            "summary": summary,
            "detail": dict(detail or {}),
        }
        if findings:
            all_findings.extend(findings)

    # 1. Stale-artifact / SHA-256 hash consistency check
    fresh_state, fresh_findings, fresh_detail = _check_artifact_freshness(
        proj,
        actual_files,
        actual_board_sha256,
        actual_geom_sha,
        expected_board_sha256=expected_board_sha256,
        expected_manifest=expected_manifest,
    )
    _record_check(
        "artifact_freshness",
        fresh_state,
        summary="Fresh disk hash matches expected manifest/SHA-256."
        if fresh_state == "PASS"
        else ("No expected SHA-256/manifest supplied." if fresh_state == "NOT_APPLICABLE" else "Stale artifact or hash mismatch detected."),
        detail=fresh_detail,
        findings=fresh_findings,
    )

    # 2. True physical copper connectivity + anti-pour-masking signal check
    req_nets = _required_nets_from_pcb(pcb)
    conn = verify_candidate_copper_connectivity(pcb, pcb, req_nets)
    airwire_rep = extract_unrouted_airwires(pcb)
    pour_masked_sigs = _detect_pour_masked_unrouted_signals(pcb)
    unrouted_sig_nets = sorted(set(airwire_rep["unrouted_signal_nets"]) | set(pour_masked_sigs))
    conn_findings: list[dict[str, Any]] = []

    for snet in unrouted_sig_nets:
        is_pour_masked = snet in pour_masked_sigs
        conn_findings.append(
            {
                "code": "UNROUTED_SIGNAL",
                "severity": "error",
                "verdict": "FAIL",
                "net": snet,
                "pour_masked": is_pour_masked,
                "message": (
                    f"Signal net '{snet}' is unrouted by tracks and illegally masked behind a copper pour/plane."
                    if is_pour_masked
                    else f"Signal net '{snet}' has unrouted pin airwire(s)."
                ),
            }
        )
    for open_item in conn["open_nets"]:
        if open_item["net"] not in unrouted_sig_nets:
            conn_findings.append(
                {
                    "code": "COPPER_OPEN",
                    "severity": "error",
                    "verdict": "FAIL",
                    "net": open_item["net"],
                    "message": open_item["message"],
                }
            )
    for sg in conn["short_groups"]:
        conn_findings.append(
            {
                "code": "SHORT_CIRCUIT",
                "severity": "error",
                "verdict": "FAIL",
                "nets": sg["nets"],
                "endpoints": sg["endpoints"],
                "source_confirmed": True,
                "message": sg["message"],
            }
        )

    has_unsupported_geom = bool(conn["unmeasured_reasons"] or not geom_desc["comparable"])
    if conn_findings:
        conn_state = "FAIL"
    elif has_unsupported_geom:
        conn_state = "UNSUPPORTED"
    elif not conn["verified"]:
        conn_state = "UNMEASURED"
    else:
        conn_state = "PASS"

    _record_check(
        "copper_connectivity",
        conn_state,
        summary=(
            f"unrouted_signals={len(unrouted_sig_nets)}, pour_masked_signals={len(pour_masked_sigs)}, "
            f"open_nets={len(conn['open_nets'])}, shorts={len(conn['short_groups'])}"
        ),
        detail={
            "unrouted_signal_nets": unrouted_sig_nets,
            "pour_masked_signal_nets": pour_masked_sigs,
            "open_nets": [o["net"] for o in conn["open_nets"]],
            "short_groups": conn["short_groups"],
            "unmeasured_reasons": conn["unmeasured_reasons"],
            "geometry_unsupported_items": geom_desc["unsupported_items"],
            "airwire_summary": {
                "signal_airwire_count": airwire_rep["signal_airwire_count"],
                "power_gnd_airwire_count": airwire_rep["power_gnd_airwire_count"],
                "signal_routed_ratio": airwire_rep["signal_routed_ratio"],
            },
        },
        findings=conn_findings,
    )

    # 3. Differential pair completeness (pad-level & routed half-diff check)
    half_diff_viols = _detect_pcb_half_diff_violations(pcb, set(unrouted_sig_nets))
    half_diff_state = "FAIL" if half_diff_viols else "PASS"
    _record_check(
        "half_diff_check",
        half_diff_state,
        summary=f"half_diff_violations={len(half_diff_viols)}",
        detail={"violations": half_diff_viols},
        findings=half_diff_viols,
    )

    # 4. Layer-role integrity check (when board_plan provided)
    if bp is not None:
        lr_viols = _detect_layer_role_violations(pcb, bp)
        lr_state = "FAIL" if lr_viols else "PASS"
        _record_check(
            "layer_role_check",
            lr_state,
            summary=f"layer_role_violations={len(lr_viols)}",
            detail={"plane_layers": list(bp.plane_layers), "violations": lr_viols},
            findings=lr_viols,
        )
    else:
        _record_check(
            "layer_role_check",
            "NOT_APPLICABLE",
            summary="No board_plan supplied for explicit layer-role check.",
            detail={},
        )

    # 5. Industrial PCB geometry audit (`pcb_audit`)
    pcb_audit_res = audit_pcb_geometry(pcb, board_plan=bp)
    audit_errs = [f for f in (pcb_audit_res.get("findings") or []) if str(f.get("severity") or "").lower() == "error"]
    p4_hits = [
        f
        for f in (pcb_audit_res.get("findings") or [])
        if str(f.get("gate") or "") in {"P4_SMD_TOMBSTONE_DAM", "P4_SMALL_SMD_VIA_IN_PAD"}
    ]
    audit_fail_findings: list[dict[str, Any]] = []
    for f in audit_errs:
        # Avoid duplicate P0_UNROUTED_NET when already reported as UNROUTED_SIGNAL
        if str(f.get("gate") or "") == "P0_UNROUTED_NET" and str(f.get("ref") or "") in unrouted_sig_nets:
            continue
        audit_fail_findings.append(
            {
                "code": str(f.get("gate") or "PCB_AUDIT_ERROR"),
                "severity": "error",
                "verdict": "FAIL",
                "ref": f.get("ref"),
                "message": f.get("message") or str(f),
            }
        )
    for f in p4_hits:
        audit_fail_findings.append(
            {
                "code": str(f.get("gate") or "P4_SMD_TOMBSTONE_DAM"),
                "severity": "error",
                "verdict": "FAIL",
                "ref": f.get("ref"),
                "message": f.get("message") or str(f),
            }
        )
    pcb_audit_state = "FAIL" if (audit_errs or p4_hits) else "PASS"
    _record_check(
        "pcb_audit",
        pcb_audit_state,
        summary=f"errors={len(audit_errs)}, p4_tombstone_hits={len(p4_hits)}, warnings={pcb_audit_res['summary']['warning_count']}",
        detail={
            "error_count": len(audit_errs),
            "p4_count": len(p4_hits),
            "warning_count": pcb_audit_res["summary"]["warning_count"],
            "copper_layers": cu_layers,
        },
        findings=audit_fail_findings,
    )

    # 6. Objective Routing Quality (`board_views.measure_routing_quality`)
    rq_res = measure_routing_quality(pcb, interfaces=interfaces, stackup=stackup)
    rq_unrouted_sig = int(
        ((rq_res.get("engineering_readability") or {}).get("unrouted_signals") or {}).get("unrouted_signal_net_count", 0)
    )
    if not pcb.components:
        rq_state = "UNMEASURED"
    elif rq_unrouted_sig > 0 or pour_masked_sigs:
        rq_state = "FAIL"
    else:
        rq_state = "PASS"
    _record_check(
        "routing_quality",
        rq_state,
        summary=f"signal_nets={rq_res['signal_nets_count']}, unrouted_signals={max(rq_unrouted_sig, len(pour_masked_sigs))}",
        detail={
            "signal_nets_count": rq_res["signal_nets_count"],
            "flow_smoothness": rq_res["flow_smoothness"],
            "engineering_readability": rq_res["engineering_readability"],
            "layout_decoupling": rq_res["layout_decoupling"],
        },
    )

    # 7. Footprint Entity Body Discrepancy Audit (`audit_footprint_body_discrepancies`)
    body_audit_res: dict[str, Any] | None = None
    if reference_body_outlines is not None:
        body_audit_res = audit_footprint_body_discrepancies(
            pcb,
            reference_body_outlines,
            docs=docs,
            actual_body_outlines=actual_body_outlines,
        )
        body_findings: list[dict[str, Any]] = []
        for bitem in body_audit_res.get("items") or ():
            if bitem.get("status") == "DISCREPANCY" or bitem.get("colliding_neighbor_refs"):
                body_findings.append(
                    {
                        "code": "FOOTPRINT_BODY_MISMATCH",
                        "severity": "error",
                        "verdict": "FAIL",
                        "ref": bitem.get("ref"),
                        "discrepancy_type": bitem.get("discrepancy_type"),
                        "colliding_neighbor_refs": list(bitem.get("colliding_neighbor_refs") or ()),
                        "message": (
                            f"Footprint body discrepancy '{bitem.get('discrepancy_type')}' on '{bitem.get('ref')}' "
                            f"(collisions={bitem.get('colliding_neighbor_refs')})."
                        ),
                    }
                )
        if body_findings:
            body_state = "FAIL"
        elif int(body_audit_res.get("unverified_count", 0)) > 0:
            body_state = "UNMEASURED"
        else:
            body_state = "PASS"
        _record_check(
            "footprint_body_audit",
            body_state,
            summary=(
                f"discrepancies={body_audit_res.get('discrepancy_count', 0)}, "
                f"collisions={body_audit_res.get('total_neighbor_collisions', 0)}, "
                f"unverified={body_audit_res.get('unverified_count', 0)}"
            ),
            detail=body_audit_res,
            findings=body_findings,
        )
    else:
        _record_check(
            "footprint_body_audit",
            "NOT_APPLICABLE",
            summary="No reference mechanical body outlines supplied.",
            detail={},
        )

    # 8. Fabrication Artwork LVS & Plane Verification (only when fab_dir given)
    lvs_res: dict[str, Any] | None = None
    plane_res: dict[str, Any] | None = None
    if fab_dir is not None:
        from . import artwork_lvs, plane_verification
        from .tapeout_signoff import load_fab_package

        fpath = Path(fab_dir).resolve()
        if not fpath.exists():
            _record_check(
                "artwork_lvs",
                "FAIL",
                summary=f"Fab directory/archive does not exist: {fpath}",
                findings=[
                    {
                        "code": "FAB_NO_FILES",
                        "severity": "error",
                        "verdict": "FAIL",
                        "message": f"Supplied fab_dir does not exist: {fpath}.",
                    }
                ],
            )
            _record_check(
                "plane_verification",
                "UNMEASURED" if plane_plan is not None else "NOT_APPLICABLE",
                summary="Skipped because fab_dir was missing.",
            )
        else:
            gerber_target = fpath
            if fpath.is_dir():
                zips = sorted(fpath.glob("*.zip"))
                has_loose_gbr = any(
                    p.suffix.lower() in {".gbr", ".ger", ".pho", ".gtl", ".gbl", ".drl", ".xln"}
                    for p in fpath.rglob("*")
                    if p.is_file()
                )
                if zips and not has_loose_gbr:
                    gerber_target = zips[0]
            fab_pkg = load_fab_package(gerber_path=gerber_target)
            lvs_out, lvs_findings, copper_obj = artwork_lvs.inspect(pcb, fab_pkg)
            lvs_res = lvs_out
            lvs_err_findings: list[dict[str, Any]] = []
            for code_i, sev_i, msg_i in fab_pkg.issues:
                if sev_i == "error":
                    lvs_err_findings.append({"code": code_i, "severity": "error", "verdict": "FAIL", "message": msg_i})
            for lf in lvs_findings:
                if str(lf.get("severity") or "").lower() == "error":
                    lvs_err_findings.append(
                        {
                            "code": str(lf.get("code") or "ARTWORK_ERROR"),
                            "severity": "error",
                            "verdict": "FAIL",
                            "nets": lf.get("nets"),
                            "message": lf.get("message") or lf.get("msg") or str(lf),
                        }
                    )
            if lvs_out.get("gap"):
                gap_code = str(lvs_out["gap"])
                is_hard_gap = bool(lvs_out.get("hard", False))
                lvs_state = "FAIL" if is_hard_gap else "UNSUPPORTED"
                if is_hard_gap:
                    lvs_err_findings.append(
                        {
                            "code": gap_code,
                            "severity": "error",
                            "verdict": "FAIL",
                            "message": f"Artwork LVS hard gap: {gap_code} ({lvs_out.get('location')}).",
                        }
                    )
            elif lvs_err_findings:
                lvs_state = "FAIL"
            else:
                lvs_state = "PASS"

            _record_check(
                "artwork_lvs",
                lvs_state,
                summary=f"fab_findings={len(lvs_err_findings)}, gap={lvs_out.get('gap')}",
                detail={"result": lvs_out, "fab_hashes": fab_pkg.hashes},
                findings=lvs_err_findings,
            )

            if plane_plan is not None:
                if copper_obj is None:
                    _record_check(
                        "plane_verification",
                        "UNMEASURED",
                        summary="Cannot evaluate plane_plan because artwork copper reconstruction did not complete.",
                    )
                else:
                    try:
                        p_out, p_errs = plane_verification.evaluate(pcb, copper_obj, lvs_out.get("terminals") or {}, plane_plan)
                        plane_res = p_out
                        p_state = "FAIL" if p_errs else "PASS"
                        _record_check(
                            "plane_verification",
                            p_state,
                            summary=f"plane_errors={len(p_errs)}",
                            detail=p_out,
                            findings=[
                                {
                                    "code": str(pe.get("code") or "FAB_REFERENCE_SPLIT"),
                                    "severity": "error",
                                    "verdict": "FAIL",
                                    "nets": pe.get("nets"),
                                    "message": pe.get("message") or str(pe),
                                }
                                for pe in p_errs
                            ],
                        )
                    except ValueError as exc:
                        _record_check(
                            "plane_verification",
                            "FAIL",
                            summary=f"Invalid plane verification plan: {exc}",
                            findings=[
                                {
                                    "code": "INVALID_SPEC",
                                    "severity": "error",
                                    "verdict": "FAIL",
                                    "message": str(exc),
                                }
                            ],
                        )
            else:
                _record_check(
                    "plane_verification",
                    "NOT_APPLICABLE",
                    summary="No explicit plane_plan supplied.",
                )
    else:
        _record_check(
            "artwork_lvs",
            "UNMEASURED",
            summary="No fab Gerber/Drill directory supplied; fabrication artwork unmeasured.",
        )
        _record_check(
            "plane_verification",
            "UNMEASURED" if plane_plan is not None else "NOT_APPLICABLE",
            summary="No fab directory supplied for physical plane verification."
            if plane_plan is not None
            else "No plane_plan or fab directory supplied.",
        )

    # 9. Strictly separate 4 maturity tiers (`stage_verdicts`)
    # 9a. tool_test
    if isinstance(tool_test_evidence, Mapping) and "passed" in tool_test_evidence:
        tool_test_verdict = "PASS" if tool_test_evidence["passed"] is True else (
            "FAIL" if tool_test_evidence["passed"] is False else "UNMEASURED"
        )
    else:
        tool_test_verdict = "UNMEASURED"

    # 9b. design_file_pass
    design_states = [
        checks_map["artifact_freshness"]["state"],
        checks_map["copper_connectivity"]["state"],
        checks_map["half_diff_check"]["state"],
        checks_map["layer_role_check"]["state"],
        checks_map["pcb_audit"]["state"],
        checks_map["routing_quality"]["state"],
        checks_map["footprint_body_audit"]["state"],
    ]
    design_file_verdict = _rollup_review_states(design_states, ignore_na=True)

    # 9c. fab_ready
    if design_file_verdict == "FAIL":
        fab_ready_verdict = "FAIL"
    elif fab_dir is None:
        fab_ready_verdict = "UNMEASURED"
    else:
        fab_ready_verdict = _rollup_review_states(
            [
                design_file_verdict,
                checks_map["artwork_lvs"]["state"],
                checks_map["plane_verification"]["state"],
            ],
            ignore_na=True,
        )

    # 9d. prototype_verified (ALWAYS UNMEASURED unless real verified hardware lab evidence is supplied!)
    if (
        isinstance(hardware_lab_evidence, Mapping)
        and hardware_lab_evidence.get("measurements")
        and isinstance(hardware_lab_evidence.get("verified"), bool)
    ):
        if design_file_verdict == "FAIL" or fresh_state == "FAIL":
            prototype_verdict = "FAIL"
        else:
            prototype_verdict = "PASS" if hardware_lab_evidence["verified"] else "FAIL"
    else:
        prototype_verdict = "UNMEASURED"

    stage_verdicts = {
        "tool_test": tool_test_verdict,
        "design_file_pass": design_file_verdict,
        "fab_ready": fab_ready_verdict,
        "prototype_verified": prototype_verdict,
    }

    any_fail = any(c["state"] == "FAIL" for c in checks_map.values())
    overall_verdict = design_file_verdict if fab_dir is None else _rollup_review_states([design_file_verdict, fab_ready_verdict])

    # 10. Automatically attach `diagnosis` + `rework_plan` whenever ANY check is FAIL
    diagnosis: dict[str, Any] | None = None
    rework_plan: dict[str, Any] | None = None
    if any_fail:
        diag_ctx = dict(context or {})
        diag_ctx.setdefault("current_layers", len(cu_layers))
        if fresh_state == "FAIL":
            diag_ctx["stale_artifact"] = True
            diag_ctx["stale_previous_output"] = True
        stub_report = {
            "verdict": "FAIL",
            "project_path": str(proj),
            "stale_artifact_detected": fresh_state == "FAIL",
            "checks": []
            if all_findings
            else [
                {
                    "rule_id": c["rule_id"],
                    "code": c["rule_id"],
                    "verdict": c["state"],
                    "message": c["summary"],
                    "required": c["state"] != "NOT_APPLICABLE",
                }
                for c in checks_map.values()
                if c["state"] == "FAIL"
            ],
            "findings": all_findings,
        }
        diagnosis = diagnose_failure_evidence(report=stub_report, context=diag_ctx)
        rework_plan = plan_rework_actions(
            report=stub_report,
            footprint_body_audit=body_audit_res,
            context=diag_ctx,
        )

    return {
        "schema": INDEPENDENT_REVIEW_SCHEMA,
        "project_path": str(proj),
        "pcb_title": pcb.title,
        "copper_layers": cu_layers,
        "hashes": {
            "board_sha256": actual_board_sha256,
            "geometry_sha256": actual_geom_sha,
        },
        "verdict": overall_verdict,
        "passed": overall_verdict == "PASS",
        "stage_verdicts": stage_verdicts,
        "checks": checks_map,
        "findings": all_findings,
        "routing_quality": rq_res,
        "footprint_body_audit": body_audit_res,
        "artwork_lvs": lvs_res,
        "plane_verification": plane_res,
        "diagnosis": diagnosis,
        "rework_plan": rework_plan,
    }


__all__ = [
    "INDEPENDENT_REVIEW_SCHEMA",
    "MATURITY_TIERS",
    "REVIEW_STATES",
    "run_independent_engineering_review",
    "run_one_shot_review",
]
