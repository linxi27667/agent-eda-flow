"""Unit and CLI/MCP integration tests for fourth-order sign-off, ground-stitch & silkscreen solver."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from agent_eda_flow.eprj3_bridge import run_eprj3_script
from agent_eda_flow.mcp_server import dispatch_tool
from agent_eda_flow.pcb_placer import run_pcb_silk_file
from agent_eda_flow.signoff_engine import run_ground_stitch_file, run_signoff_file

REPO_ROOT = Path(__file__).resolve().parent.parent
CASE4_BEFORE = REPO_ROOT / "examples" / "case4-4layer-industrial-signoff" / "before_signoff"
CASE4_AFTER = REPO_ROOT / "examples" / "case4-4layer-industrial-signoff" / "after_signoff"


def test_signoff_catches_all_fourth_order_defects_on_before_board():
    with tempfile.TemporaryDirectory() as tmp:
        svg_path = Path(tmp) / "before_4layer.svg"
        rep = run_signoff_file(CASE4_BEFORE, rf_target_width_mil=13.5, svg_out=svg_path)
        assert rep["passed"] is False
        sm = rep["summary"]
        assert sm["rf_open_stubs"] == 1
        assert sm["crosstalk_3w_pairs"] == 1
        assert sm["paid_microvias"] == 1
        assert sm["floating_zero_via_pours"] == 1
        assert sm["silk_total_issues"] >= 3
        assert svg_path.is_file()
        assert "L1 — Top Signal &amp; Silkscreen" in svg_path.read_text(encoding="utf-8")


def test_ground_stitch_and_silk_solver_achieve_zero_error_signoff_and_valid_eprj3():
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp) / "case4_work"
        shutil.copytree(CASE4_AFTER, work)

        gs = run_ground_stitch_file(work)
        assert gs["ok"] is True
        assert gs["stats"]["total_added"] >= 10
        assert gs["stats"]["companion_return_vias"] == 1

        sk = run_pcb_silk_file(work)
        assert sk["ok"] is True
        assert sk["issues_after"] == 0

        svg_path = Path(tmp) / "after_4layer.svg"
        so = run_signoff_file(work, rf_target_width_mil=13.5, svg_out=svg_path)
        assert so["passed"] is True
        assert so["summary"]["error_count"] == 0
        assert so["summary"]["warning_count"] == 0
        assert svg_path.is_file()

        # Verify patched .eprj3 stays 100% valid under official easyeda-eprj3 validate & erc
        val = run_eprj3_script("validate", ["--dir", str(work)])
        assert val["ok"], f"official validate failed: {val}"
        erc = run_eprj3_script("erc", ["--dir", str(work)])
        assert erc["ok"], f"official erc failed: {erc}"


def test_mcp_and_cli_expose_signoff_and_ground_stitch():
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp) / "mcp_work"
        shutil.copytree(CASE4_AFTER, work)

        gs = dispatch_tool("eda_ground_stitch", {"project_path": str(work)})
        assert gs["ok"] is True and gs["stats"]["total_added"] >= 10

        dispatch_tool("eda_pcb_silk_align", {"project_path": str(work)})
        so = dispatch_tool(
            "eda_signoff_audit",
            {"project_path": str(work), "rf_target_width_mil": 13.5, "svg_out": str(Path(tmp) / "mcp_4l.svg")},
        )
        assert so["passed"] is True
        assert Path(tmp, "mcp_4l.svg").is_file()

        proc = subprocess.run(
            [sys.executable, "-m", "agent_eda_flow.cli", "signoff", "--path", str(work), "--rf-width", "13.5"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert proc.returncode == 0, proc.stderr
        cli_rep = json.loads(proc.stdout)
        assert cli_rep["passed"] is True
