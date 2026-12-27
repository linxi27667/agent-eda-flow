"""Unit and CLI/MCP integration tests for fourth-order sign-off, ground-stitch & silkscreen solver."""

from __future__ import annotations

import tempfile
from pathlib import Path

from agent_eda_flow.signoff_engine import run_signoff_file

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
