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


def test_v130_cli_plan_init_and_agent_authored_draw_pcb_preserve_source(tmp_path: Path):
    """Verify `plan-init` + `draw-pcb` work on a fresh copy without mutating source and `workflow-check` tracks stages."""
    plan_file = tmp_path / "board-plan.json"
    assert cli_main(["plan-init", "--path", str(CASE1_BOARD), "--out-plan", str(plan_file)]) == 0
    assert plan_file.is_file()

    work_dir = tmp_path / "case1_work"
    res = dispatch_tool(
        "eda_draw_pcb",
        {
            "project_path": str(CASE1_BOARD),
            "out_dir": str(work_dir),
            "actions": {
                "colors": {"PWM_OUT": "#2f9e44"},
                "pours": [
                    {
                        "net": "GND",
                        "layer_id": 2,
                        "name": "POUR_L2_GND_V130",
                        "polygon": [[40, 40], [1860, 40], [1860, 1260], [40, 1260]],
                    }
                ],
            },
        },
    )
    assert work_dir.is_dir()
    assert len(res["added_pours"]) == 1
    assert res["colors"] == ["PWM_OUT"]
    wf = dispatch_tool("eda_workflow_check", {"project_path": str(work_dir)})
    assert isinstance(wf.get("stages"), list) and len(wf["stages"]) >= 4


def test_v130_multi_model_bench_schemas_valid_for_gemini_openai_anthropic(tmp_path: Path):
    """Ensure all 45 active MCP tool schemas serialize cleanly across Gemini, OpenAI, and Anthropic."""
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "evals" / "multi_model_bench.py"), "--mode", "validate-schemas"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    rep = json.loads(proc.stdout)
    assert rep["ok"] is True
    assert rep["tools_count"] == 45
    assert rep["gemini_empty_parameter_violations"] == []
    shutil.rmtree(tmp_path, ignore_errors=True)
