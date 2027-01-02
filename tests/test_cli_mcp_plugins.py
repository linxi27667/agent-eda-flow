"""End-to-end CLI & 47-tool MCP integration tests for Wave 8.0 Hot-Pluggable Module Bus & Optional Sim."""

from __future__ import annotations

import json
from pathlib import Path

from agent_eda_flow import cli, mcp_server

REPO_ROOT = Path(__file__).resolve().parents[1]
CASE1_DIR = REPO_ROOT / "examples" / "case1-555-typec-breath-led" / "board_eprj3"
CASE2_FIXED = REPO_ROOT / "examples" / "case2-4layer-mcu-emc-audit" / "fixed_board"


def test_mcp_surface_remains_frozen_at_47_tools() -> None:
    assert len(mcp_server.TOOLS) == 47
    names = [t["name"] for t in mcp_server.TOOLS]
    assert len(names) == len(set(names))
    # Verify Wave 8.0 hot-plug parameters exist on composite tools without bloating tool count
    by_name = {t["name"]: t for t in mcp_server.TOOLS}
    assert "auto_sim" in by_name["eda_export_spice"]["inputSchema"]["properties"]
    assert "plugin_action" in by_name["eda_workflow_check"]["inputSchema"]["properties"]
    assert "with_plugins" in by_name["eda_tapeout_signoff"]["inputSchema"]["properties"]


def test_cli_plugin_lifecycle_list_enable_disable_scaffold_and_run(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("AGENT_EDA_PLUGIN_CONFIG", str(tmp_path / "user_plugins.json"))
    proj_dir = tmp_path / "my_board"
    proj_dir.mkdir()

    # 1. List defaults
    rc = cli.main(["plugin", "list", "--project", str(proj_dir), "--json"])
    assert rc == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["ok"] is True
    by_name = {p["name"]: p for p in listed["plugins"]}
    assert "sim" in by_name and by_name["sim"]["enabled"] is False
    assert "fab-cost" in by_name and by_name["fab-cost"]["enabled"] is True

    # 2. Enable sim in project config and verify persistence
    rc = cli.main(["plugin", "enable", "sim", "--project", str(proj_dir), "--scope", "project"])
    assert rc == 0
    capsys.readouterr()

    rc = cli.main(["plugin", "list", "--project", str(proj_dir)])
    assert rc == 0
    after_en = {p["name"]: p for p in json.loads(capsys.readouterr().out)["plugins"]}
    assert after_en["sim"]["enabled"] is True

    # 3. Disable sim again
    rc = cli.main(["plugin", "disable", "sim", "--project", str(proj_dir), "--scope", "project"])
    assert rc == 0
    capsys.readouterr()

    rc = cli.main(["plugin", "list", "--project", str(proj_dir)])
    assert rc == 0
    after_dis = {p["name"]: p for p in json.loads(capsys.readouterr().out)["plugins"]}
    assert after_dis["sim"]["enabled"] is False

    # 4. Scaffold a brand-new drop-in hot-plug module into project .agent-eda/plugins/
    dropin_dir = proj_dir / ".agent-eda" / "plugins"
    rc = cli.main(
        [
            "plugin",
            "scaffold",
            "custom-clearance",
            "--target-dir",
            str(dropin_dir),
            "--title",
            "Custom Clearance Guard",
        ]
    )
    assert rc == 0
    scf = json.loads(capsys.readouterr().out)
    assert Path(scf["plugin_file"]).is_file()

    # 5. Hot-discover and run the freshly scaffolded drop-in plugin immediately with zero core edits!
    rc = cli.main(["plugin", "run", "custom-clearance", str(proj_dir)])
    assert rc == 0
    run_out = json.loads(capsys.readouterr().out)
    assert run_out["plugin"] == "custom-clearance"
    assert run_out["verdict"] == "PASS"
    assert run_out["exit_code"] == 0


def test_cli_plugin_pipeline_and_doctor_on_real_case(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("AGENT_EDA_PLUGIN_CONFIG", str(tmp_path / "user_plugins.json"))

    rc = cli.main(["plugin", "doctor", "--project", str(CASE1_DIR)])
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["load_errors"] == []
    assert any(p["name"] == "sim" for p in doc["plugins"])

    # Run fab-cost + mcu-pinmux pipeline via CLI (skipping sim explicitly)
    rc = cli.main(
        [
            "plugin",
            "pipeline",
            str(CASE2_FIXED),
            "--stage",
            "audit",
            "--with-plugins",
            "fab-cost",
            "--without-plugins",
            "sim,eco-diff,sipi-thermal,mcu-pinmux",
        ]
    )
    assert rc in {0, 1, 2}
    pipe = json.loads(capsys.readouterr().out)
    assert [r["plugin"] for r in pipe["results"]] == ["fab-cost"]


def test_mcp_workflow_check_hotplug_router_and_auto_sim(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_EDA_PLUGIN_CONFIG", str(tmp_path / "user_plugins.json"))
    proj_dir = tmp_path / "mcp_board"
    proj_dir.mkdir()

    # 1. MCP list plugins via eda_workflow_check
    res_list = mcp_server.dispatch_tool(
        "eda_workflow_check",
        {"project_path": str(proj_dir), "plugin_action": "list"},
    )
    assert res_list["ok"] is True
    assert any(p["name"] == "sim" for p in res_list["plugins"])

    # 2. MCP scaffold + run drop-in plugin in 1 roundtrip!
    res_scf = mcp_server.dispatch_tool(
        "eda_workflow_check",
        {
            "project_path": str(proj_dir),
            "plugin_action": "scaffold",
            "plugin_name": "mcp-dropin-check",
        },
    )
    assert Path(res_scf["plugin_file"]).is_file()

    res_run = mcp_server.dispatch_tool(
        "eda_workflow_check",
        {
            "project_path": str(proj_dir),
            "plugin_action": "run",
            "plugin_name": "mcp-dropin-check",
        },
    )
    assert res_run["verdict"] == "PASS"
    assert res_run["exit_code"] == 0

    # 3. MCP eda_export_spice with auto_sim=True (analytical mode works deterministically everywhere)
    html_out = tmp_path / "mcp_sim.html"
    res_sim = mcp_server.dispatch_tool(
        "eda_export_spice",
        {
            "project_path": str(CASE1_DIR),
            "auto_sim": True,
            "sim_mode": "analytical",
            "html_out": str(html_out),
        },
    )
    assert res_sim["plugin"] == "sim"
    assert res_sim["verdict"] in {"PASS", "FAIL", "UNMEASURED"}
    assert html_out.is_file()
