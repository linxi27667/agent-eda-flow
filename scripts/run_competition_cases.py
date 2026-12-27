"""One-command reproducible runner for the official competition `.eprj3` test cases.

Usage:
    uv run python scripts/run_competition_cases.py
    uv run python scripts/run_competition_cases.py --out-dir out/competition_demo
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path
from typing import Any

from agent_eda_flow.diff_engine import diff_projects
from agent_eda_flow.eprj3_parser import extract_enet_from_project
from agent_eda_flow.handoff import generate_handoff_bundle
from agent_eda_flow.ibom import export_ibom_html
from agent_eda_flow.manual_design import draw_pcb
from agent_eda_flow.pcb_audit import audit_pcb_file
from agent_eda_flow.review_runner import run_one_shot_review
from agent_eda_flow.si_pi_engine import build_stackup_design_profile
from agent_eda_flow.signal_trace import trace_signal
from agent_eda_flow.signoff_engine import run_ground_stitch_file, run_signoff_file
from agent_eda_flow.spice_gen import generate_spice_deck

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLES_ROOT = REPO_ROOT / "examples"


def run_all_cases(out_dir: Path) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)

    # --- Case 1: Type-C 555 Breathing LED (Agent-Authored Explicit Draw + Readback + Audit + iBOM) ---
    c1_src = EXAMPLES_ROOT / "case1-555-typec-breath-led" / "board_eprj3"
    c1_out = out_dir / "case1_555_authored"
    if c1_out.exists():
        shutil.rmtree(c1_out)
    c1_svg = out_dir / "case1_pcb_audit.svg"
    c1_ibom = out_dir / "case1_ibom.html"
    c1_stackup = build_stackup_design_profile("JLC04161H-7628")
    c1_sig = trace_signal(c1_src, pin="U1.3", hops=2)
    c1_draw = draw_pcb(
        c1_src,
        {
            "colors": {"PWM_OUT": "#2f9e44", "VBUS5V": "#d9480f", "GND": "#1c7ed6"},
            "pours": [
                {
                    "net": "GND",
                    "layer_id": 2,
                    "name": "POUR_L2_GND_DEMO",
                    "polygon": [[40, 40], [1860, 40], [1860, 1260], [40, 1260]],
                    "order": 0,
                    "fineness": 3,
                }
            ],
        },
        c1_out,
    )
    c1_audit = audit_pcb_file(c1_out, svg_out=c1_svg)
    export_ibom_html(c1_out, c1_ibom)

    # --- Case 2: 4-Layer MCU EMC & DFM Audit (Faulty vs Fixed Paired Comparison) ---
    c2_faulty_src = EXAMPLES_ROOT / "case2-4layer-mcu-emc-audit" / "faulty_board"
    c2_fixed_src = EXAMPLES_ROOT / "case2-4layer-mcu-emc-audit" / "fixed_board"
    c2_faulty = run_one_shot_review(c2_faulty_src, out_dir=out_dir / "case2_faulty")
    c2_fixed = run_one_shot_review(c2_fixed_src, out_dir=out_dir / "case2_fixed")

    # --- Case 3: STM32F407 Industrial IO (SPICE + PR Diff + C11 Handoff) ---
    c3_rev_a = EXAMPLES_ROOT / "case3-industrial-io-spice-handoff" / "rev_a"
    c3_rev_b = EXAMPLES_ROOT / "case3-industrial-io-spice-handoff" / "rev_b"
    enet_a = extract_enet_from_project(c3_rev_a)
    c3_cir = out_dir / "case3_adc_filter.cir"
    c3_spice = generate_spice_deck(enet_a, focus_net="MCU_ADC0", stim_net="VDD24V", out_cir=c3_cir)

    c3_diff_svg = out_dir / "case3_pr_diff.svg"
    c3_diff = diff_projects(c3_rev_a, c3_rev_b, svg_out=c3_diff_svg)

    enet_b = extract_enet_from_project(c3_rev_b)
    c3_handoff_dir = out_dir / "case3_handoff"
    c3_handoff_dir.mkdir(parents=True, exist_ok=True)
    c3_handoff = generate_handoff_bundle(enet_b, project_name="open_io_node")
    (c3_handoff_dir / "hardware_spec.json").write_text(
        json.dumps(c3_handoff["hardware_spec"], indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    (c3_handoff_dir / "board_pins.h").write_text(c3_handoff["board_pins_h"], encoding="utf-8")
    (c3_handoff_dir / "pcb_constraints.json").write_text(
        json.dumps(c3_handoff["pcb_constraints"], indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    # --- Case 4: 4-Layer Industrial IoT Fourth-Order Sign-Off + Ground-Stitch + Explicit Silk Remediation ---
    c4_before_src = EXAMPLES_ROOT / "case4-4layer-industrial-signoff" / "before_signoff"
    c4_after_src = EXAMPLES_ROOT / "case4-4layer-industrial-signoff" / "after_signoff"
    c4_before_svg = out_dir / "case4_before_4layer.svg"
    c4_before = run_signoff_file(c4_before_src, rf_target_width_mil=13.5, svg_out=c4_before_svg)

    c4_stitched = out_dir / "case4_after_stitched"
    if c4_stitched.exists():
        shutil.rmtree(c4_stitched)
    shutil.copytree(c4_after_src, c4_stitched)
    c4_stitch = run_ground_stitch_file(c4_stitched)
    c4_work = out_dir / "case4_after_remediated"
    if c4_work.exists():
        shutil.rmtree(c4_work)
    draw_pcb(
        c4_stitched,
        {
            "placements": {
                "J1": {"silk": {"x": 260.0, "y": 1310.0, "angle": 0.0}},
                "J2": {"silk": {"x": 1460.0, "y": 280.0, "angle": 0.0}},
                "J3": {"silk": {"x": 2160.0, "y": 1220.0, "angle": 0.0}},
                "C1": {"silk": {"x": 680.0, "y": 1020.0, "angle": 0.0}},
                "C2": {"silk": {"x": 460.0, "y": 1190.0, "angle": 0.0}},
                "R1": {"silk": {"x": 1160.0, "y": 1110.0, "angle": 0.0}},
                "R2": {"silk": {"x": 1160.0, "y": 810.0, "angle": 0.0}},
                "U1": {"silk": {"x": 900.0, "y": 870.0, "angle": 0.0}},
            }
        },
        c4_work,
    )
    c4_after_svg = out_dir / "case4_after_4layer.svg"
    c4_after = run_signoff_file(c4_work, rf_target_width_mil=13.5, svg_out=c4_after_svg)

    report = {
        "case1_555_agent_authored": {
            "passed": bool(c1_draw.get("added_pours")) and bool(c1_sig.get("nets")),
            "stackup_50ohm_cpwg_mil": round(float(c1_stackup["rf_50ohm_cpwg_12mil_gap"]["solved_width_mil"]), 2),
            "signal_start_net": c1_sig.get("start_net"),
            "added_pours": len(c1_draw.get("added_pours") or []),
            "colored_nets": list(c1_draw.get("colors") or []),
            "pcb_audit_errors": c1_audit["summary"]["error_count"],
            "artifacts": [str(c1_svg), str(c1_ibom)],
        },
        "case2_4layer_emc_audit": {
            "faulty_passed": bool(c2_faulty["passed"]),
            "faulty_physics_errors": c2_faulty["executive_summary"]["physics_errors"],
            "faulty_pcb_errors": c2_faulty["executive_summary"]["pcb_errors"],
            "faulty_pcb_warnings": c2_faulty["executive_summary"]["pcb_warnings"],
            "faulty_bom_potential_savings_cny": c2_faulty["executive_summary"]["bom_potential_savings_cny"],
            "faulty_pi_warnings": len(c2_faulty["top_findings"]["power_integrity"]),
            "fixed_passed": bool(c2_fixed["passed"]),
            "fixed_signoff_errors": c2_fixed["executive_summary"]["signoff_errors"],
            "fixed_signoff_rules": sorted(f["gate"] for f in c2_fixed["top_findings"]["fourth_order_signoff"]
                                          if f["severity"] == "error"),
            "fixed_physics_errors": c2_fixed["executive_summary"]["physics_errors"],
            "fixed_pcb_errors": c2_fixed["executive_summary"]["pcb_errors"],
            "fixed_bom_potential_savings_cny": c2_fixed["executive_summary"]["bom_potential_savings_cny"],
            "fixed_eprj3_gates_passed": c2_fixed["executive_summary"]["eprj3_gates_passed"],
        },
        "case3_spice_diff_handoff": {
            "spice_ok": bool(c3_spice["ok"]),
            "spice_elements": c3_spice["elements_exported"],
            "diff_added_components": c3_diff["netlist_diff"]["added_components"],
            "diff_property_changes": c3_diff["netlist_diff"]["property_changes_count"],
            "diff_added_tracks": c3_diff["pcb_diff"]["added_tracks_count"],
            "handoff_mcu": c3_handoff["hardware_spec"]["mcu"],
            "handoff_active_pins": len(c3_handoff["hardware_spec"]["pins"]),
        },
        "case4_4layer_signoff": {
            "before_passed": bool(c4_before["passed"]),
            "before_errors": c4_before["summary"]["error_count"],
            "before_rf_stubs": c4_before["summary"]["rf_open_stubs"],
            "before_3w_crosstalk": c4_before["summary"]["crosstalk_3w_pairs"],
            "before_paid_microvias": c4_before["summary"]["paid_microvias"],
            "before_silk_issues": c4_before["summary"]["silk_total_issues"],
            "before_floating_pours": c4_before["summary"]["floating_zero_via_pours"],
            "stitch_vias_added": c4_stitch["stats"]["total_added"],
            "stitch_companion_return_vias": c4_stitch["stats"]["companion_return_vias"],
            "silk_issues_after_remediation": c4_after["summary"]["silk_total_issues"],
            "after_passed": bool(c4_after["passed"]),
            "after_errors": c4_after["summary"]["error_count"],
            "after_warnings": c4_after["summary"]["warning_count"],
            "artifacts": [str(c4_before_svg), str(c4_after_svg)],
        },
    }
    report["all_cases_verified"] = (
        report["case1_555_agent_authored"]["passed"]
        and (not report["case2_4layer_emc_audit"]["faulty_passed"])
        and report["case2_4layer_emc_audit"]["faulty_physics_errors"] >= 1
        and report["case2_4layer_emc_audit"]["faulty_pcb_errors"] >= 2
        and report["case2_4layer_emc_audit"]["faulty_bom_potential_savings_cny"] >= 60.0
        and not report["case2_4layer_emc_audit"]["fixed_passed"]
        and report["case2_4layer_emc_audit"]["fixed_physics_errors"] == 0
        and report["case2_4layer_emc_audit"]["fixed_pcb_errors"] == 0
        and report["case2_4layer_emc_audit"]["fixed_eprj3_gates_passed"]
        and report["case2_4layer_emc_audit"]["fixed_signoff_errors"] == 5
        and report["case2_4layer_emc_audit"]["fixed_signoff_rules"] == (["S4_SILK_OVER_PAD"] * 5)
        and report["case3_spice_diff_handoff"]["spice_ok"]
        and "R3" in report["case3_spice_diff_handoff"]["diff_added_components"]
        and report["case3_spice_diff_handoff"]["handoff_mcu"] == "STM32F407ZET6"
        and (not report["case4_4layer_signoff"]["before_passed"])
        and report["case4_4layer_signoff"]["before_rf_stubs"] >= 1
        and report["case4_4layer_signoff"]["before_3w_crosstalk"] >= 1
        and report["case4_4layer_signoff"]["before_paid_microvias"] >= 1
        and report["case4_4layer_signoff"]["before_floating_pours"] >= 1
        and report["case4_4layer_signoff"]["stitch_vias_added"] >= 4
        and report["case4_4layer_signoff"]["silk_issues_after_remediation"] == 0
        and report["case4_4layer_signoff"]["after_passed"]
    )
    summary_file = out_dir / "competition_cases_summary.json"
    summary_file.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return report


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Run all reproducible competition .eprj3 benchmark cases.")
    parser.add_argument("--out-dir", type=Path, default=REPO_ROOT / "out" / "competition_demo")
    args = parser.parse_args()
    rep = run_all_cases(args.out_dir.resolve())
    print(json.dumps(rep, indent=2, ensure_ascii=False))
    return 0 if rep["all_cases_verified"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
