"""Regression tests for Wave 3 physical removal of legacy auto-solvers, permanent refusal stubs, pcb_metrics, and first-class agent-authored MCP tools."""

from __future__ import annotations

import ast
import io
import json
import shutil
from pathlib import Path

import pytest

from agent_eda_flow import cli, mcp_server, pcb_metrics
from agent_eda_flow.eprj3_bridge import run_eprj3_script
from agent_eda_flow.eprj3_parser import load_project_docs, parse_pcb_from_docs

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = REPO_ROOT / "examples/manual-link"
DESIGN = EXAMPLE / "design.json"
CASE2_FIXED = REPO_ROOT / "examples/case2-4layer-mcu-emc-audit/fixed_board"
NODE = pytest.mark.skipif(not shutil.which("node"), reason="Node required for V4 writer")

REMOVED_LEGACY_SOLVER_MODULES = (
    "pcb_router",
    "pcb_placer",
    "hs_router",
    "river_router",
    "bga_fanout",
    "candidate_optimizer",
    "board_orchestrator",
    "local_repair",
    "specctra_dsn",
    "equal_budget_bench",
    "pin_swap",
    "auto_layout",
)


def test_12_legacy_auto_solver_files_physically_removed_and_zero_residual_imports() -> None:
    """Hard guard: none of the 12 legacy auto-solver files exist and src/evals/scripts have zero imports of them."""
    pkg_dir = REPO_ROOT / "src" / "agent_eda_flow"
    for mod in REMOVED_LEGACY_SOLVER_MODULES:
        assert not (pkg_dir / f"{mod}.py").exists(), f"Legacy auto-solver file must stay deleted: {mod}.py"

    removed_set = set(REMOVED_LEGACY_SOLVER_MODULES)
    residual_hits: list[str] = []
    for folder in ("src", "evals", "scripts", "tests"):
        base = REPO_ROOT / folder
        if not base.exists():
            continue
        for py_file in sorted(base.rglob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8", errors="replace"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    tail = (node.module or "").split(".")[-1]
                    if tail in removed_set:
                        residual_hits.append(f"{py_file.relative_to(REPO_ROOT)}:{node.lineno} -> {node.module}")
                    elif (node.module or "").endswith("agent_eda_flow") or node.module is None:
                        for alias in node.names:
                            if alias.name in removed_set:
                                residual_hits.append(
                                    f"{py_file.relative_to(REPO_ROOT)}:{node.lineno} -> from {node.module} import {alias.name}"
                                )
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        if any(part in removed_set for part in alias.name.split(".")):
                            residual_hits.append(f"{py_file.relative_to(REPO_ROOT)}:{node.lineno} -> {alias.name}")
    assert residual_hits == [], f"Residual imports of deleted legacy auto-solvers found: {residual_hits}"


@pytest.mark.parametrize("cmd", ["pcb-place", "pcb-route", "auto-layout"])
def test_cli_legacy_auto_commands_permanently_removed_exit_2(cmd: str, tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("AGENT_EDA_ALLOW_LEGACY_AUTO", "1")
    rc = cli.main([cmd, "--legacy-auto", "--path", str(tmp_path / "any")])
    captured = capsys.readouterr()
    assert rc == 2
    payload = json.loads(captured.err)
    assert payload["ok"] is False
    assert payload["error_code"] == "LEGACY_AUTO_REMOVED"
    assert payload["command"] == cmd
    assert "PLUGIN_AND_BASE_CHARTER.md" in payload["error"]
    assert "draw-pcb" in payload["error"]
    assert "signal" in payload["recommended_commands"]


def test_cli_help_highlights_recommended_and_removed_stubs(capsys) -> None:
    with pytest.raises(SystemExit) as se:
        cli.main(["--help"])
    assert se.value.code == 0
    help_text = capsys.readouterr().out
    for rec in ("signal", "draw-sch", "draw-pcb", "sch-audit", "pcb-audit", "client-verify", "lcsc-pins"):
        assert rec in help_text
    assert "[RECOMMENDED]" in help_text
    assert "[REMOVED]" in help_text
    assert "PLUGIN_AND_BASE_CHARTER.md" in help_text


def test_mcp_tools_expose_only_active_base_tools() -> None:
    assert len(mcp_server.TOOLS) == 46
    assert not hasattr(mcp_server, "LEGACY_FROZEN_TOOLS")
    names = [t["name"] for t in mcp_server.TOOLS]
    assert names[:4] == ["eda_signal", "eda_draw_sch", "eda_sch_compose", "eda_draw_pcb"]
    assert len(names) == len(set(names))

    exposed = {t["name"] for t in mcp_server.list_exposed_tools()}
    assert exposed == set(names)
    assert not (mcp_server.LEGACY_REMOVED_TOOL_NAMES & exposed)


@pytest.mark.parametrize(
    "tool_name",
    [
        "eda_pcb_place",
        "eda_pcb_route",
        "eda_auto_layout",
        "eda_pcb_pour_and_fanout",
        "eda_pcb_silk_align",
        "eda_dsn_export",
        "eda_ses_import",
        "eda_pin_swap",
        "eda_crystal_macro",
        "eda_keepout_gen",
        "eda_route_plan",
    ],
)
def test_mcp_dispatch_permanently_rejects_removed_legacy_tools(tool_name: str, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r"LEGACY_AUTO_REMOVED.*PLUGIN_AND_BASE_CHARTER\.md"):
        mcp_server.dispatch_tool(tool_name, {"project_path": str(tmp_path), "allow_legacy_auto": True})


def test_mcp_stdio_tools_list_and_legacy_error_roundtrip(monkeypatch) -> None:
    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "eda_pcb_route", "arguments": {"project_path": "dummy"}},
        },
    ]
    fake_in = io.StringIO("\n".join(json.dumps(r) for r in reqs) + "\n")
    fake_out = io.StringIO()
    monkeypatch.setattr(mcp_server.sys, "stdin", fake_in)
    monkeypatch.setattr(mcp_server.sys, "stdout", fake_out)

    assert mcp_server.run_mcp_stdio() == 0
    lines = [json.loads(ln) for ln in fake_out.getvalue().splitlines() if ln.strip()]
    assert len(lines) == 2

    tool_names = [t["name"] for t in lines[0]["result"]["tools"]]
    assert len(tool_names) == 46
    assert tool_names[:4] == ["eda_signal", "eda_draw_sch", "eda_sch_compose", "eda_draw_pcb"]
    for removed in ("eda_pcb_place", "eda_pcb_route", "eda_auto_layout", "eda_dsn_export", "eda_pin_swap"):
        assert removed not in tool_names

    err_msg = lines[1]["error"]["message"]
    assert "LEGACY_AUTO_REMOVED" in err_msg
    assert "eda_draw_pcb" in err_msg


def test_pcb_metrics_pure_readonly_functions_on_real_board() -> None:
    """Verify extracted pure read-only geometry/metrics/audit functions in pcb_metrics.py."""
    pcb = parse_pcb_from_docs(load_project_docs(CASE2_FIXED))

    # Geometry primitives & octilinear check
    assert pcb_metrics._is_octilinear_seg((0.0, 0.0), (100.0, 100.0)) is True
    assert pcb_metrics._is_octilinear_seg((0.0, 0.0), (100.0, 37.0)) is False
    assert pcb_metrics._seg_to_point_dist(0.0, 0.0, 100.0, 0.0, 50.0, 10.0) == pytest.approx(10.0)
    assert pcb_metrics._seg_to_seg_dist(0.0, 0.0, 100.0, 0.0, 0.0, 20.0, 100.0, 20.0) == pytest.approx(20.0)

    # Geometry fingerprint & required nets
    geom = pcb_metrics.describe_pcb_geometry(pcb)
    assert isinstance(geom.get("sha256"), str) and len(geom["sha256"]) == 64
    req_nets = pcb_metrics._required_nets_from_pcb(pcb)
    assert "GND" in req_nets

    # Crystal cluster discovery, EMC keepouts, grade normalization & 4L power selection
    clusters = pcb_metrics.discover_crystal_clusters(pcb)
    assert isinstance(clusters, list)
    regs, slots = pcb_metrics.synthesize_emc_keepouts_and_slots(pcb)
    assert isinstance(regs, list) and isinstance(slots, list)
    norm = pcb_metrics.normalize_layout_score_grade({"score": 72, "grade": "CARBON", "hard_blocked": True})
    assert norm["grade"] != "CARBON"
    all_pads = [p for c in pcb.components.values() for p in c.pads]
    assert "GND" in pcb_metrics.GND_PLANE_SET
    pwr4 = pcb_metrics.select_primary_4l_power_net(all_pads)
    assert pwr4 is None or isinstance(pwr4, str)

    # BGA detection, timing/aesthetics audits, copper connectivity
    assert isinstance(pcb_metrics.detect_bga_arrays(pcb), list)
    timing = pcb_metrics.audit_pcb_timing_and_diff_pairs(pcb)
    aesthetics = pcb_metrics.audit_pcb_routing_aesthetics(pcb)
    assert isinstance(timing, dict) and isinstance(aesthetics, dict)
    conn = pcb_metrics.verify_candidate_copper_connectivity(pcb, pcb, req_nets)
    assert isinstance(conn, dict)


@NODE
def test_mcp_first_class_eda_signal_draw_sch_and_draw_pcb_e2e(tmp_path: Path) -> None:
    # 1. eda_draw_sch geometry probe (design_path)
    geo = mcp_server.dispatch_tool("eda_draw_sch", {"design_path": str(DESIGN), "geometry": True})
    assert len(geo["parts"]) == 2
    assert "sheetBbox" in geo["parts"][0]

    # 2. eda_draw_sch build (inline design object)
    sch_dir = tmp_path / "mcp_sch"
    design_obj = json.loads(DESIGN.read_text(encoding="utf-8"))
    built = mcp_server.dispatch_tool("eda_draw_sch", {"design": design_obj, "out_dir": str(sch_dir)})
    assert built["parts"] == 2
    assert built["canvas"]["delivery_ready"] is True

    # 3. eda_signal readback
    sig = mcp_server.dispatch_tool("eda_signal", {"path": str(sch_dir), "pin": "R1.2", "hops": 0})
    assert sig["nets"][0]["net"] == "LINK"

    # 4. eda_draw_pcb on a real seed project
    seed = tmp_path / "seed_board"
    r = run_eprj3_script("build", ["--design", str(DESIGN), "--dir", str(seed)])
    assert r["ok"], r
    pcb_out = tmp_path / "mcp_pcb_out"
    res = mcp_server.dispatch_tool(
        "eda_draw_pcb",
        {
            "project_path": str(seed),
            "out_dir": str(pcb_out),
            "actions": {
                "colors": {"LINK": "#33aa55"},
                "pours": [
                    {
                        "net": "RETURN",
                        "layer_id": 2,
                        "name": "POUR_RET_L2",
                        "polygon": [[20, 20], [480, 20], [480, 330], [20, 330]],
                    }
                ],
            },
        },
    )
    assert len(res["added_pours"]) == 1
    assert res["added_pours"][0]["name"] == "POUR_RET_L2"
    assert res["colors"] == ["LINK"]
