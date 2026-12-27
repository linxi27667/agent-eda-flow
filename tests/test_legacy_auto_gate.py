"""Regression tests for the [LEGACY-FROZEN] auto-solver hard gate (CLI + MCP) and first-class agent-authored MCP tools."""

from __future__ import annotations

import io
import json
import shutil
from pathlib import Path

import pytest

from agent_eda_flow import cli, mcp_server
from agent_eda_flow.eprj3_bridge import run_eprj3_script

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/manual-link"
DESIGN = EXAMPLE / "design.json"
NODE = pytest.mark.skipif(not shutil.which("node"), reason="Node required for V4 writer")


@pytest.mark.parametrize("cmd", ["pcb-place", "pcb-route", "auto-layout"])
def test_cli_legacy_auto_commands_blocked_by_default(cmd: str, tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.delenv("AGENT_EDA_ALLOW_LEGACY_AUTO", raising=False)
    called = []
    monkeypatch.setattr(cli, "run_pcb_place_file", lambda *a, **kw: called.append("place") or {"ok": True})
    monkeypatch.setattr(cli, "run_pcb_route_file", lambda *a, **kw: called.append("route") or {"ok": True})
    monkeypatch.setattr(cli, "run_autonomous_layout", lambda *a, **kw: called.append("auto") or {"ok": True})

    rc = cli.main([cmd, "--path", str(tmp_path / "does_not_even_need_to_exist")])
    captured = capsys.readouterr()
    assert rc == 2
    assert called == [], f"{cmd} must fail-fast before invoking legacy solver"
    payload = json.loads(captured.err)
    assert payload["ok"] is False
    assert payload["error_code"] == "LEGACY_AUTO_FROZEN"
    assert payload["command"] == cmd
    assert "PLUGIN_AND_BASE_CHARTER.md" in payload["error"]
    assert "draw-pcb" in payload["error"]
    assert "--legacy-auto" in payload["error"]
    assert "AGENT_EDA_ALLOW_LEGACY_AUTO=1" in payload["error"]


@pytest.mark.parametrize(
    ("cmd", "patch_attr"),
    [
        ("pcb-place", "run_pcb_place_file"),
        ("pcb-route", "run_pcb_route_file"),
        ("auto-layout", "run_autonomous_layout"),
    ],
)
def test_cli_legacy_auto_allowed_via_flag_or_env(
    cmd: str, patch_attr: str, tmp_path: Path, monkeypatch, capsys
) -> None:
    monkeypatch.delenv("AGENT_EDA_ALLOW_LEGACY_AUTO", raising=False)
    calls: list[str] = []
    monkeypatch.setattr(cli, patch_attr, lambda *a, **kw: calls.append(cmd) or {"ok": True, "stub": cmd})

    # 1. Explicit --legacy-auto flag allows execution
    rc_flag = cli.main([cmd, "--legacy-auto", "--path", str(tmp_path)])
    assert rc_flag == 0
    assert json.loads(capsys.readouterr().out)["stub"] == cmd
    assert len(calls) == 1

    # 2. Explicit AGENT_EDA_ALLOW_LEGACY_AUTO=1 env var allows execution
    monkeypatch.setenv("AGENT_EDA_ALLOW_LEGACY_AUTO", "1")
    rc_env = cli.main([cmd, "--path", str(tmp_path)])
    assert rc_env == 0
    assert json.loads(capsys.readouterr().out)["stub"] == cmd
    assert len(calls) == 2


def test_cli_help_highlights_recommended_and_legacy_frozen(capsys) -> None:
    with pytest.raises(SystemExit) as se:
        cli.main(["--help"])
    assert se.value.code == 0
    help_text = capsys.readouterr().out
    for rec in ("signal", "draw-sch", "draw-pcb", "sch-audit", "pcb-audit", "client-verify", "lcsc-pins"):
        assert rec in help_text
    assert "[RECOMMENDED]" in help_text
    assert "[LEGACY-FROZEN]" in help_text
    assert "PLUGIN_AND_BASE_CHARTER.md" in help_text


def test_mcp_tools_expose_agent_authored_and_hide_legacy_frozen(monkeypatch) -> None:
    monkeypatch.delenv("AGENT_EDA_ALLOW_LEGACY_AUTO", raising=False)
    assert len(mcp_server.TOOLS) == 53
    names = [t["name"] for t in mcp_server.TOOLS]
    assert names[:3] == ["eda_signal", "eda_draw_sch", "eda_draw_pcb"]

    frozen_names = {t["name"] for t in mcp_server.LEGACY_FROZEN_TOOLS}
    assert frozen_names == {"eda_pcb_place", "eda_pcb_route", "eda_auto_layout"}
    assert not (frozen_names & set(names))

    default_exposed = {t["name"] for t in mcp_server.list_exposed_tools()}
    assert {"eda_signal", "eda_draw_sch", "eda_draw_pcb"} <= default_exposed
    assert not (frozen_names & default_exposed)

    monkeypatch.setenv("AGENT_EDA_ALLOW_LEGACY_AUTO", "1")
    env_exposed = {t["name"] for t in mcp_server.list_exposed_tools()}
    assert frozen_names <= env_exposed


@pytest.mark.parametrize(
    ("tool_name", "patch_attr"),
    [
        ("eda_pcb_place", "run_pcb_place_file"),
        ("eda_pcb_route", "run_pcb_route_file"),
        ("eda_auto_layout", "run_autonomous_layout"),
    ],
)
def test_mcp_dispatch_blocks_legacy_frozen_by_default_and_allows_opt_in(
    tool_name: str, patch_attr: str, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("AGENT_EDA_ALLOW_LEGACY_AUTO", raising=False)
    calls: list[str] = []
    monkeypatch.setattr(mcp_server, patch_attr, lambda *a, **kw: calls.append(tool_name) or {"ok": True, "stub": tool_name})

    with pytest.raises(ValueError, match=r"LEGACY_AUTO_FROZEN.*PLUGIN_AND_BASE_CHARTER\.md"):
        mcp_server.dispatch_tool(tool_name, {"project_path": str(tmp_path)})
    assert calls == []

    # Opt-in via allow_legacy_auto=True
    res1 = mcp_server.dispatch_tool(tool_name, {"project_path": str(tmp_path), "allow_legacy_auto": True})
    assert res1["stub"] == tool_name
    assert len(calls) == 1

    # Opt-in via AGENT_EDA_ALLOW_LEGACY_AUTO=1
    monkeypatch.setenv("AGENT_EDA_ALLOW_LEGACY_AUTO", "1")
    res2 = mcp_server.dispatch_tool(tool_name, {"project_path": str(tmp_path)})
    assert res2["stub"] == tool_name
    assert len(calls) == 2


def test_mcp_stdio_tools_list_and_legacy_error_roundtrip(monkeypatch) -> None:
    monkeypatch.delenv("AGENT_EDA_ALLOW_LEGACY_AUTO", raising=False)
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
    assert tool_names[:3] == ["eda_signal", "eda_draw_sch", "eda_draw_pcb"]
    assert "eda_pcb_place" not in tool_names
    assert "eda_pcb_route" not in tool_names
    assert "eda_auto_layout" not in tool_names

    err_msg = lines[1]["error"]["message"]
    assert "LEGACY_AUTO_FROZEN" in err_msg
    assert "eda_draw_pcb" in err_msg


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
