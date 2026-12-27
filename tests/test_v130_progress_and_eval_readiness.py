"""`v1.3.0` Progress-First Routing, CLI/MCP Board-Plan Plumbing & External-Model Readiness Tests."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

from agent_eda_flow.cli import main as cli_main
from agent_eda_flow.mcp_server import dispatch_tool

REPO_ROOT = Path(__file__).resolve().parent.parent
CASE1_BOARD = REPO_ROOT / "examples" / "case1-555-typec-breath-led" / "board_eprj3"


def test_v130_roadmap_progress_first_three_way_entry_and_json_contracts(tmp_path: Path):
    """Verify `eda_get_roadmap` checks progress first, separates 3 entry modes, and exposes compact JSON contracts."""
    missing = tmp_path / "does_not_exist_yet"
    rm_new = dispatch_tool("eda_get_roadmap", {"project_path": str(missing)})
    assert rm_new["entry_mode"] == "greenfield_from_zero"
    assert rm_new["start_at_phase"] in {0, 1}
    assert "entry_branches" in rm_new and len(rm_new["entry_branches"]["branches"]) == 3
    assert set(rm_new["json_contracts"]) == {"sch_spec_v1", "eco_patch_v1", "board_plan_v1"}

    rm_sch = dispatch_tool("eda_get_roadmap", {"project_path": str(CASE1_BOARD)})
    assert rm_sch["entry_mode"] in {"from_existing_schematic", "resume_pcb_layout"}
    assert rm_sch["start_at_phase"] == 2
    assert 1 in rm_sch["progress_assessment"]["skip_phases"]


def test_v130_cli_pcb_place_accepts_plan_without_mutating_source_and_workflow_tracks_phases(tmp_path: Path):
    """Verify `pcb-place --plan` works on a fresh copy, `pcb-route --no-pour` advances S6 -> S7 Silkscreen, and pour completes S8."""
    plan_file = tmp_path / "board-plan.json"
    assert cli_main(["plan-init", "--path", str(CASE1_BOARD), "--out-plan", str(plan_file)]) == 0
    assert plan_file.is_file()

    work_dir = tmp_path / "case1_work"
    assert (
        cli_main(
            [
                "pcb-place",
                "--legacy-auto",
                "--path",
                str(CASE1_BOARD),
                "--out",
                str(work_dir),
                "--plan",
                str(plan_file),
            ]
        )
        == 0
    )
    assert work_dir.is_dir()

    rt = dispatch_tool(
        "eda_pcb_route",
        {
            "allow_legacy_auto": True,
            "project_path": str(work_dir),
            "engine": "builtin",
            "stackup_code": "JLC04161H-7628",
            "with_fanout_and_pour": False,
        },
    )
    assert rt["routing_completion_pct"] == 100.0
    wf_after_route = dispatch_tool("eda_workflow_check", {"project_path": str(work_dir)})
    assert any(st["stage"] == "S6_STAGED_6WAVE_COROUTING" and st["passed"] for st in wf_after_route["stages"])
    assert wf_after_route["current_blocking_stage"] in {"S7_ONBODY_TIGHT_SILKSCREEN", "S8_4SOURCE_TAPEOUT_SIGNOFF"}

    assert cli_main(["pcb-silk", "--path", str(work_dir), "--style", "on-body-tight"]) == 0
    assert cli_main(["pcb-pour", "--path", str(work_dir)]) == 0
    lvs = dispatch_tool("eda_tapeout_signoff", {"project_path": str(work_dir)})
    assert lvs["passed"] is True
    assert lvs["verdict"] == "PASS"


def test_v130_multi_model_bench_schemas_valid_for_gemini_openai_anthropic(tmp_path: Path):
    """Ensure all 53 MCP tool schemas serialize cleanly across Gemini, OpenAI, and Anthropic."""
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "evals" / "multi_model_bench.py"), "--mode", "validate-schemas"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    rep = json.loads(proc.stdout)
    assert rep["ok"] is True
    assert rep["tools_count"] == 53
    assert rep["gemini_empty_parameter_violations"] == []
    shutil.rmtree(tmp_path, ignore_errors=True)
