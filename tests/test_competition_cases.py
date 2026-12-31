"""End-to-end CI regression suite for the 3 open-source `.eprj3` competition cases & MCP eval contract."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_competition_3_eprj3_cases_end_to_end():
    """Run all 3 reproducible `.eprj3` competition cases and verify every acceptance threshold."""
    with tempfile.TemporaryDirectory() as tmp:
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "run_competition_cases.py"), "--out-dir", tmp],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert proc.returncode == 0, f"run_competition_cases failed:\n{proc.stdout}\n{proc.stderr}"
        rep = json.loads(proc.stdout)
        assert rep["all_cases_verified"] is True
        assert rep["case1_555_agent_authored"]["passed"] is True
        assert rep["case1_555_agent_authored"]["signal_start_net"] == "PWM_OUT"
        assert rep["case1_555_agent_authored"]["added_pours"] == 1
        assert rep["case2_4layer_emc_audit"]["faulty_passed"] is False
        assert rep["case2_4layer_emc_audit"]["faulty_bom_potential_savings_cny"] == 80.0
        assert rep["case2_4layer_emc_audit"]["fixed_passed"] is False
        assert rep["case2_4layer_emc_audit"]["fixed_pcb_errors"] == 0
        assert rep["case2_4layer_emc_audit"]["fixed_signoff_errors"] == 5
        assert rep["case3_spice_diff_handoff"]["handoff_mcu"] == "STM32F407ZET6"
        assert rep["case4_4layer_signoff"]["before_passed"] is False
        assert rep["case4_4layer_signoff"]["before_rf_stubs"] == 1
        assert rep["case4_4layer_signoff"]["before_3w_crosstalk"] == 1
        assert rep["case4_4layer_signoff"]["before_paid_microvias"] == 1
        assert rep["case4_4layer_signoff"]["before_floating_pours"] == 1
        assert rep["case4_4layer_signoff"]["before_silk_issues"] >= 3
        assert rep["case4_4layer_signoff"]["stitch_vias_added"] >= 10
        assert rep["case4_4layer_signoff"]["silk_issues_after_remediation"] == 0
        assert rep["case4_4layer_signoff"]["after_passed"] is True
        assert rep["case4_4layer_signoff"]["after_errors"] == 0
        # Wave 7.7 honestly surfaces 2 non-blocking warnings on the legacy Case 4 fixture:
        #   1) P21:silk_whitebox_sticking (J3<->RLY1 at 0.00 mil)
        #   2) P26:missing_3d (9/9 legacy pre-W7.7 fixture parts without 3D Model bindings)
        assert rep["case4_4layer_signoff"]["after_warnings"] == 2
        assert (Path(tmp) / "case1_pcb_audit.svg").is_file()
        assert (Path(tmp) / "case1_ibom.html").is_file()
        assert (Path(tmp) / "case2_faulty" / "pcb_audit.svg").is_file()
        assert (Path(tmp) / "case3_adc_filter.cir").is_file()
        assert (Path(tmp) / "case3_pr_diff.svg").is_file()
        assert (Path(tmp) / "case3_handoff" / "board_pins.h").is_file()
        assert (Path(tmp) / "case4_before_4layer.svg").is_file()
        assert (Path(tmp) / "case4_after_4layer.svg").is_file()


def test_deterministic_mcp_6task_eval_contract():
    """Verify the 6-task MCP compatibility benchmark runs cleanly over real JSON-RPC stdio."""
    from agent_eda_flow.mcp_server import TOOLS

    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "evals" / "multi_model_bench.py"), "--mode", "deterministic-mcp"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 0, f"multi_model_bench failed:\n{proc.stdout}\n{proc.stderr}"
    rep = json.loads(proc.stdout)
    assert rep["passed"] is True
    assert rep["tools_exposed"] == len(TOOLS)
    assert len(rep["tasks"]) == 6
    assert all(t["passed"] for t in rep["tasks"])


def test_readme_contains_required_competition_topic_and_acceptance_link():
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    acceptance = (REPO_ROOT / "ACCEPTANCE.md").read_text(encoding="utf-8")
    assert "#嘉立创EDA AI生态热身赛" in readme
    assert "ACCEPTANCE.md" in readme
    assert "scripts/run_competition_cases.py" in readme
    assert "#嘉立创EDA AI生态热身赛" in acceptance
