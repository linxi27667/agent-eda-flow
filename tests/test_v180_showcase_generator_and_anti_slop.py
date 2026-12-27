"""v1.8.0 tests: Swiss Hardware Technical Monograph showcase generator, MCP registration & anti-AI-slop gate."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

from agent_eda_flow.mcp_server import TOOLS, dispatch_tool
from agent_eda_flow.showcase import generate_showcase_site

REPO_ROOT = Path(__file__).resolve().parent.parent
CASE1_BOARD = REPO_ROOT / "examples" / "case1-555-typec-breath-led" / "board_eprj3"

_SPEC = importlib.util.spec_from_file_location("test_agent_eda_flow", Path(__file__).with_name("test_agent_eda_flow.py"))
assert _SPEC is not None and _SPEC.loader is not None
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)
BANNED_CLEANROOM_PATTERNS = _MOD.BANNED_CLEANROOM_PATTERNS


def test_v180_mcp_tool_count_and_showcase_dispatch(tmp_path: Path):
    """Ensure 46 active MCP tools are exposed and `eda_generate_showcase` renders an offline-ready site."""
    names = {t["name"] for t in TOOLS}
    assert len(TOOLS) == 46
    assert "eda_generate_showcase" in names

    out_site = tmp_path / "site"
    res = dispatch_tool(
        "eda_generate_showcase",
        {
            "project_path": str(CASE1_BOARD),
            "out_dir": str(out_site),
            "evals_dir": str(REPO_ROOT / "evals"),
            "title": "Case1_Breath_LED",
        },
    )
    assert res["ok"] is True
    assert (out_site / "index.html").is_file()
    assert (out_site / ".nojekyll").is_file()
    assert (out_site / "showcase_manifest.json").is_file()
    assert (out_site / "assets" / "ibom.html").is_file()
    assert (out_site / "assets" / "board_pins.h").is_file()
    assert (out_site / "assets" / "SIGNOFF_SUMMARY.md").is_file()

    html_txt = (out_site / "index.html").read_text(encoding="utf-8")
    assert 'data-layer="l1"' in html_txt
    assert 'class="pcb-comp"' in html_txt
    assert "fonts.googleapis.com" not in html_txt
    assert "cdn.jsdelivr.net" not in html_txt
    assert BANNED_CLEANROOM_PATTERNS.search(html_txt) is None

    manifest = json.loads((out_site / "showcase_manifest.json").read_text(encoding="utf-8"))
    assert manifest["components"] >= 5
    assert BANNED_CLEANROOM_PATTERNS.search(json.dumps(manifest)) is None


def test_v180_anti_ui_slop_gate_and_clean_docs_if_present(tmp_path: Path):
    """Run deterministic check-ui-slop.cjs --offline-strict on generated site & repo docs/ if built."""
    site_dir = tmp_path / "gate_site"
    generate_showcase_site(
        CASE1_BOARD,
        site_dir,
        evals_dir=REPO_ROOT / "evals",
        title="Gate_Board",
    )

    gate_script = REPO_ROOT / "scripts" / "check-ui-slop.cjs"
    assert gate_script.is_file()
    proc = subprocess.run(
        ["node", str(gate_script), "--offline-strict", str(site_dir)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Anti-UI-Slop gate failed: {proc.stdout}\n{proc.stderr}"

    docs_site = REPO_ROOT / "docs"
    if (docs_site / "index.html").is_file():
        proc_docs = subprocess.run(
            ["node", str(gate_script), "--offline-strict", str(docs_site)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_docs.returncode == 0, f"Repo docs/ failed Anti-UI-Slop gate: {proc_docs.stdout}\n{proc_docs.stderr}"

        for p in docs_site.rglob("*"):
            if p.is_file() and p.suffix.lower() in {".html", ".json", ".md", ".csv", ".h"}:
                content = p.read_text(encoding="utf-8", errors="ignore")
                m = BANNED_CLEANROOM_PATTERNS.search(content)
                assert m is None, f"Clean-room leak '{m.group(0)}' found in {p.relative_to(REPO_ROOT)}"
                assert "C:\\Users\\" not in content and "C:/Users/" not in content, (
                    f"Host absolute path leaked into {p.relative_to(REPO_ROOT)}"
                )
