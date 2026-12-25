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

from pathlib import Path
from typing import Any

from .audit import audit_enet_data
from .bom_optimizer import optimize_bom_from_enet
from .eprj3_bridge import run_full_eprj3_gates
from .eprj3_parser import extract_enet_from_project, load_project_docs, parse_pcb_from_docs
from .evidence import digest, project_files, sha
from .handoff import generate_handoff_bundle
from .ibom import render_ibom_html
from .lens import render_contact_sheet_svg, render_signoff_workbench_html
from .pcb_audit import audit_pcb_geometry, render_pcb_audit_svg
from .physics_solver import solve_schematic_physics
from .power_graph import build_power_tree_report, render_power_tree_svg
from .si_pi_engine import audit_pcb_power_integrity
from .signoff_engine import render_signoff_layers_svg, run_production_signoff
from .spec_gate import validate_design_spec
from .verdict import check, decide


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
