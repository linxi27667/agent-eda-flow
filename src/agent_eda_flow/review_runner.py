"""Context-Economic One-Shot Hardware Review Snapshot (`agent-eda review` / MCP `eda_review_snapshot`).

Inspired by `Konnect` & `salitronic/eda-agent` context-economy architecture:
loads an `.eprj3` folder or `.epro2` archive ONCE and executes all 5 deterministic engines in ~1 second:
  1. Optional 5-Table Hardware Spec Freeze Gate (`spec_gate`);
  2. Deterministic Netlist / Surge / BOM LCSC Gate (`audit`);
  3. Reverse Analog/Power Physics Solver & Connector ESD Coverage Matrix (`physics_solver`);
  4. JLCPCB Basic vs Extended (`¥20/part`) SMT Feeder Cost Optimizer (`bom_optimizer`);
  5. 10-Gate Industrial 4-Layer PCB Deep Auditor (`pcb_audit`) + optional `pcb_audit.svg` & `ibom.html`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .audit import audit_enet_data
from .bom_optimizer import optimize_bom_from_enet
from .eprj3_bridge import run_full_eprj3_gates
from .eprj3_parser import extract_enet_from_project, load_project_docs, parse_pcb_from_docs
from .ibom import render_ibom_html
from .pcb_audit import audit_pcb_geometry, render_pcb_audit_svg
from .physics_solver import solve_schematic_physics
from .si_pi_engine import audit_pcb_power_integrity
from .spec_gate import validate_design_spec


def run_one_shot_review(
    project_path: Path,
    *,
    spec_path: Path | None = None,
    out_dir: Path | None = None,
    pcb_title: str | None = None,
    live_stock: bool = False,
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
    pi_res: dict[str, Any] | None = None
    artifacts: dict[str, str] = {}

    if has_pcb:
        pcb = parse_pcb_from_docs(docs, pcb_title=pcb_title)
        pcb_res = audit_pcb_geometry(pcb)
        pi_res = audit_pcb_power_integrity(pcb)
        if out_dir is not None:
            out_dir.mkdir(parents=True, exist_ok=True)
            svg_file = out_dir / "pcb_audit.svg"
            ibom_file = out_dir / "ibom.html"
            svg_file.write_text(render_pcb_audit_svg(pcb, pcb_res), encoding="utf-8")
            ibom_file.write_text(render_ibom_html(pcb), encoding="utf-8")
            artifacts["pcb_audit_svg"] = str(svg_file.resolve())
            artifacts["ibom_html"] = str(ibom_file.resolve())

    eprj3_gates: dict[str, Any] | None = None
    if (project_path.is_dir() and any(project_path.glob("*.eprj3"))) or project_path.suffix.lower() == ".eprj3":
        edir = project_path if project_path.is_dir() else project_path.parent
        eprj3_gates = run_full_eprj3_gates(edir)

    overall_passed = (
        (spec_res["passed"] if spec_res else True)
        and netlist_res["passed"]
        and physics_res["passed"]
        and (pcb_res["passed"] if pcb_res else True)
        and (eprj3_gates["passed"] if eprj3_gates else True)
    )

    return {
        "passed": overall_passed,
        "project_path": str(project_path),
        "executive_summary": {
            "spec_passed": spec_res["passed"] if spec_res else None,
            "netlist_errors": netlist_res["summary"]["error_count"],
            "netlist_warnings": netlist_res["summary"]["warning_count"],
            "physics_errors": physics_res["summary"]["error_count"],
            "physics_warnings": physics_res["summary"]["warning_count"],
            "regulators_solved": physics_res["regulators"],
            "adc_dividers_solved": physics_res["adc_dividers"],
            "bom_unique_lines": bom_res["summary"]["unique_bom_lines"],
            "bom_extended_feeder_fee_cny": bom_res["summary"]["estimated_extended_feeder_fee_cny"],
            "bom_potential_savings_cny": bom_res["summary"]["potential_feeder_savings_cny"],
            "pcb_errors": pcb_res["summary"]["error_count"] if pcb_res else None,
            "pcb_warnings": pcb_res["summary"]["warning_count"] if pcb_res else None,
            "power_rails_ir_drop": pi_res["rails"] if pi_res else [],
            "eprj3_gates_passed": eprj3_gates["passed"] if eprj3_gates else None,
        },
        "artifacts": artifacts,
        "top_findings": {
            "netlist_errors": netlist_res["errors"][:15],
            "netlist_warnings": netlist_res["warnings"][:10],
            "physics_and_esd": physics_res["findings"][:15],
            "bom_basic_swaps": bom_res["basic_replacements"][:15],
            "pcb": (pcb_res["findings"][:20] if pcb_res else []),
            "power_integrity": (pi_res["pi_warnings"] if pi_res else []),
        },
    }
