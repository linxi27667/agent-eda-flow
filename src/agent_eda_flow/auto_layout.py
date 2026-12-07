"""One-Click Closed-Loop Autonomous PCB Layout Compiler (`agent-eda auto-layout` / MCP `eda_auto_layout`).

Executes the complete Principal-Hardware-Engineer physical implementation pipeline in one deterministic pass:
  1. Stackup SI Field Profile (`build_stackup_design_profile`: `50Ω` CPWG/Microstrip, `90Ω` USB, `100Ω` ETH/CAN);
  2. Pin-Rotation-Aware (`0°/90°/180°/270°`) SA Auto-Placer + Collinear `Connector -> Fuse/TVS -> IC` Chains
     + 220VAC Creepage Moat + AN2867/SLVA477 Keepout Synthesis (`run_pcb_place_file`);
  3. Stackup-Width Steiner `45° Octilinear` A* (or headless `Freerouting 2.5.0`) + `135°` Diff Trombone Length Tuning
     + Post-Route `>=8 mil` Dam Dog-Bone Fanouts + `EP` Thermal Vias + 4-Layer `POUR` Zones (`run_pcb_route_file`);
  4. Courtyard-Aware 8-Slot Zero-Overlap Silkscreen Solver (`run_pcb_silk_file`);
  5. Full Sign-Off Verification: 10-Gate Industrial 4-Layer PCB Auditor + IPC-2152 Power-Integrity / IR-Drop Audit
     + Official `easyeda-eprj3` 4-Gate DRC (`validate/erc/lint-layout/drc` when `.eprj3` folder) + Annotated SVG & iBOM!
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from .eprj3_bridge import run_full_eprj3_gates
from .eprj3_parser import load_project_docs, parse_pcb_from_docs
from .ibom import export_ibom_html
from .pcb_audit import audit_pcb_file
from .pcb_placer import run_pcb_place_file, run_pcb_silk_file
from .pcb_router import run_pcb_route_file
from .si_pi_engine import audit_pcb_power_integrity, build_stackup_design_profile


def run_autonomous_layout(
    project_path: Path,
    *,
    out_path: Path | None = None,
    stackup_code: str = "JLC04161H-7628",
    engine: str = "builtin",
    grid_mil: float = 15.0,
    seed: int = 42,
    auto_resize_board: bool = True,
    svg_out: Path | None = None,
    ibom_out: Path | None = None,
    freerouting_jar: Path | None = None,
) -> dict[str, Any]:
    """Compile an unplaced/unrouted `.eprj3` folder, `.epcb2`, or `.epro2` into a fully placed, routed, poured & DRC-verified board."""
    src = project_path.resolve()
    if src.is_file() and src.suffix.lower() == ".eprj3":
        src = src.parent

    # Determine working target so `out_path` never mutates `src` when requested
    if src.is_dir():
        if out_path is not None and out_path.resolve() != src and out_path.suffix.lower() != ".epcb2":
            work_target = out_path.resolve()
            if work_target.exists():
                shutil.rmtree(work_target)
            shutil.copytree(src, work_target)
            place_res = run_pcb_place_file(work_target, out_path=None, seed=seed, auto_resize_board=auto_resize_board)
        else:
            work_target = out_path.resolve() if (out_path and out_path.suffix.lower() == ".epcb2") else src
            step_out = work_target if work_target != src else None
            if step_out is not None:
                place_res = run_pcb_place_file(src, out_path=step_out, seed=seed, auto_resize_board=auto_resize_board)
                work_target = step_out
            else:
                place_res = run_pcb_place_file(work_target, out_path=None, seed=seed, auto_resize_board=auto_resize_board)
    else:
        if out_path is not None and out_path.resolve() != src:
            work_target = out_path.resolve()
            place_res = run_pcb_place_file(src, out_path=work_target, seed=seed, auto_resize_board=auto_resize_board)
        else:
            work_target = src
            place_res = run_pcb_place_file(work_target, out_path=None, seed=seed, auto_resize_board=auto_resize_board)

    stackup_profile = build_stackup_design_profile(stackup_code)

    route_res = run_pcb_route_file(
        work_target,
        out_path=None,
        engine=engine,
        grid_mil=grid_mil,
        with_fanout_and_pour=True,
        freerouting_jar=freerouting_jar,
        stackup_code=stackup_code,
    )

    silk_res = run_pcb_silk_file(work_target, out_path=None)

    pcb_audit_res = audit_pcb_file(work_target, svg_out=svg_out)
    docs_after = load_project_docs(work_target)
    pcb_after = parse_pcb_from_docs(docs_after)
    pi_res = audit_pcb_power_integrity(pcb_after)

    artifacts: dict[str, str] = {}
    if svg_out is not None:
        artifacts["pcb_audit_svg"] = str(svg_out.resolve())
    if ibom_out is not None:
        export_ibom_html(work_target, ibom_out)
        artifacts["ibom_html"] = str(ibom_out.resolve())

    eprj3_gates: dict[str, Any] | None = None
    if work_target.is_dir() and any(work_target.glob("*.eprj3")):
        eprj3_gates = run_full_eprj3_gates(work_target)

    overall_ok = (
        bool(route_res.get("ok"))
        and bool(pcb_audit_res.get("passed"))
        and (bool(eprj3_gates["passed"]) if eprj3_gates is not None else True)
    )

    return {
        "ok": overall_ok,
        "target_path": str(work_target),
        "stackup_profile": {
            "stackup": stackup_profile["stackup"],
            "rf_50ohm_cpwg_mil": stackup_profile["rf_50ohm_cpwg_12mil_gap"]["solved_width_mil"],
            "usb_90ohm_diff_mil": stackup_profile["usb_90ohm_diff_7mil_space"]["solved_width_mil"],
            "eth_100ohm_diff_mil": stackup_profile["eth_can_100ohm_diff_8mil_space"]["solved_width_mil"],
        },
        "placement": place_res,
        "routing": route_res,
        "silkscreen": silk_res,
        "signoff": {
            "pcb_10gate_passed": pcb_audit_res["passed"],
            "pcb_errors": pcb_audit_res["summary"]["error_count"],
            "pcb_warnings": pcb_audit_res["summary"]["warning_count"],
            "power_integrity": pi_res,
            "eprj3_gates": eprj3_gates,
        },
        "artifacts": artifacts,
    }
