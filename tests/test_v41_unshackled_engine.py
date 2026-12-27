"""Comprehensive regression tests for AgentEDA-Flow v4.1 unshackled upgrades.

Covers:
  1. Unshackled `free` mode runtime (all 53 MCP + 8 Studio internal tools exposed, thin prompt).
  2. Pre-route congestion X-ray heatmap, SVG rendering & zero-overlap auto-decongestion loop.
  3. Topology-derived DC power-tree SVG & universal burn-board checks (LED, Type-C CC, IC decap).
  4. Zero-collateral ECO `declared_scope` proof & deterministic SHA-256 certificate.
  5. Standalone offline companion plugin v4.1 helpers via Node (zero Studio dependency).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from agent_eda_flow.agent_runtime import (
    FREE_MODE_POWER_TOOLS,
    STUDIO_INTERNAL_TOOLS,
    build_system_prompt,
    get_tools_for_stage,
)
from agent_eda_flow.diff_engine import diff_projects, render_eco_markdown
from agent_eda_flow.eprj3_parser import ParsedPcb, PcbComponent, PcbPad
from agent_eda_flow.mcp_server import TOOLS as MCP_TOOLS
from agent_eda_flow.mcp_server import dispatch_tool
from agent_eda_flow.pcb_inspector import analyze_pcb_congestion, render_congestion_svg
from agent_eda_flow.pcb_placer import decongest_pcb_placement
from agent_eda_flow.power_graph import build_power_tree_report, render_power_tree_svg
from agent_eda_flow.studio_server import _classify_artifact_kind

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_v41_unshackled_free_mode_and_artifact_kinds() -> None:
    assert len(MCP_TOOLS) == 53
    free_tools = get_tools_for_stage("requirements", copilot_mode="free")
    free_names = {t["name"] for t in free_tools}
    assert len(free_tools) == len(FREE_MODE_POWER_TOOLS)
    assert len(free_names) == len(MCP_TOOLS) + len(STUDIO_INTERNAL_TOOLS)

    for previously_hidden in (
        "eda_diff_revisions",
        "eda_export_spice",
        "eda_bom_optimize",
        "eda_signoff_audit",
        "eda_crystal_macro",
        "eda_clone_channels",
        "eda_pin_swap",
        "eda_route_plan",
        "eda_export_ibom",
        "eda_verify_firmware_contract",
        "eda_signal",
        "eda_draw_sch",
        "eda_draw_pcb",
    ):
        assert previously_hidden in free_names, f"{previously_hidden} must be exposed in free mode"
    assert "eda_auto_layout" not in free_names, "frozen eda_auto_layout must stay hidden from default free mode"

    p_free = build_system_prompt("requirements", "Demo", 1, 1, copilot_mode="free")
    p_strict = build_system_prompt("requirements", "Demo", 1, 1, copilot_mode="strict")
    assert "薄编排" in p_free
    assert "第 1 轮" not in p_free
    assert "第 2 轮" not in p_free
    assert "use_client_lib=false" not in p_free
    assert len(p_free) < len(p_strict)

    assert _classify_artifact_kind(Path("power_tree.svg")) == "schematic"
    assert _classify_artifact_kind(Path("board_congestion.svg")) == "pcb"
    assert _classify_artifact_kind(Path("rev_diff.svg")) == "pcb"
    assert _classify_artifact_kind(Path("eco_overlay.svg")) == "pcb"


def _make_congested_pcb() -> ParsedPcb:
    # Fine-pitch 16-pin QFN (0.5mm ~= 19.7 mil pitch) at center (1000, 1000)
    pads_u1 = []
    for i in range(4):
        off = -30.0 + i * 20.0
        pads_u1.append(PcbPad(str(i + 1), f"e{i+1}", f"SIG_{i}", 1, 1000.0 + off, 940.0, 10.0, 22.0))
        pads_u1.append(PcbPad(str(i + 5), f"e{i+5}", f"SIG_{i+4}", 1, 1060.0, 1000.0 + off, 22.0, 10.0))
        pads_u1.append(PcbPad(str(i + 9), f"e{i+9}", f"SIG_{i+8}", 1, 1000.0 - off, 1060.0, 10.0, 22.0))
        pads_u1.append(PcbPad(str(i + 13), f"e{i+13}", "GND" if i == 0 else "VDD3V3", 1, 940.0, 1000.0 - off, 22.0, 10.0))
    u1 = PcbComponent(
        comp_id="c_u1",
        designator="U1",
        layer_id=1,
        x=1000.0,
        y=1000.0,
        angle=0.0,
        pads=pads_u1,
        bbox=(930.0, 930.0, 1070.0, 1070.0),
    )
    # Intruder connector placed inside U1's 1.8mm (~71 mil) escape moat
    j1 = PcbComponent(
        comp_id="c_j1",
        designator="CN1",
        layer_id=1,
        x=1120.0,
        y=1000.0,
        angle=0.0,
        pads=[PcbPad(str(k + 1), f"j{k+1}", f"SIG_{k}", 1, 1120.0, 970.0 + k * 20.0, 24.0, 14.0) for k in range(6)],
        bbox=(1095.0, 955.0, 1145.0, 1085.0),
    )
    # Decoupling cap sharing VDD3V3 & GND must NOT be flagged as intruder
    c1 = PcbComponent(
        comp_id="c_c1",
        designator="C1",
        layer_id=1,
        x=905.0,
        y=1000.0,
        angle=0.0,
        pads=[
            PcbPad("1", "cp1", "VDD3V3", 1, 895.0, 1000.0, 18.0, 20.0),
            PcbPad("2", "cp2", "GND", 1, 915.0, 1000.0, 18.0, 20.0),
        ],
        bbox=(885.0, 985.0, 922.0, 1015.0),
    )
    return ParsedPcb(
        uuid="pcb_test_v41",
        title="TestCongest",
        board_outline=[(0.0, 0.0), (2000.0, 0.0), (2000.0, 2000.0), (0.0, 2000.0)],
        board_bbox=(0.0, 0.0, 2000.0, 2000.0),
        cutouts=[],
        layers={1: "Top", 2: "Bottom", 15: "Inner1", 16: "Inner2"},
        nets=["GND", "VDD3V3"] + [f"SIG_{i}" for i in range(12)],
        components={"U1": u1, "CN1": j1, "C1": c1},
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )


def test_v41_congestion_xray_and_decongestion(tmp_path: Path) -> None:
    pcb = _make_congested_pcb()
    svg_path = tmp_path / "congestion.svg"
    before = analyze_pcb_congestion(pcb, moat_mm=1.8, svg_out=svg_path)
    assert before["fine_pitch_ics"][0]["ref"] == "U1"
    intr_refs = [x["ref"] for x in before["moat_intruders"]]
    assert "CN1" in intr_refs
    assert "C1" not in intr_refs
    assert svg_path.is_file()
    svg_text = render_congestion_svg(pcb, before)
    assert "Pre-Route Congestion X-Ray" in svg_text and "CN1" in svg_text

    res = decongest_pcb_placement(pcb, locked_refs={"U1"}, moat_mm=1.8)
    assert res["moved_count"] >= 1
    assert res["after_intruders"] == 0
    assert res["after_score"] >= res["before_score"]
    # Verify U1 never moved
    assert pcb.components["U1"].x == 1000.0 and pcb.components["U1"].y == 1000.0

    # MCP inspect_view="congestion" check
    case1 = REPO_ROOT / "examples" / "case1-555-typec-breath-led" / "board_eprj3"
    mcp_svg = tmp_path / "case1_cong.svg"
    mcp_res = dispatch_tool("eda_plan_init", {"project_path": str(case1), "inspect_view": "congestion", "svg_out": str(mcp_svg)})
    assert mcp_res["ok"] is True and mcp_res["view"] == "congestion" and mcp_svg.is_file()


def test_v41_power_tree_svg_and_burn_board_checks(tmp_path: Path) -> None:
    enet = {
        "components": {
            "j1": {
                "props": {"Designator": "CN1", "Manufacturer Part": "TYPE-C-16P", "Value": "USB-C"},
                "pinInfoMap": {
                    "A4": {"name": "VBUS", "net": "VBUS_5V"},
                    "A1": {"name": "GND", "net": "GND"},
                    "A5": {"name": "CC1", "net": "CC_SHARED"},
                    "B5": {"name": "CC2", "net": "CC_SHARED"},
                    "A6": {"name": "DP1", "net": "USB_DP"},
                    "A7": {"name": "DN1", "net": "USB_DN"},
                },
            },
            "u1": {
                "props": {"Designator": "U1", "Manufacturer Part": "SY8089AAAC", "Value": "SY8089"},
                "pinInfoMap": {
                    "1": {"net": "VBUS_5V"},
                    "2": {"net": "GND"},
                    "3": {"net": "SW_3V3"},
                    "4": {"net": "VBUS_5V"},
                    "5": {"net": "FB_3V3"},
                },
            },
            "l1": {
                "props": {"Designator": "L1", "Manufacturer Part": "2.2uH", "Value": "2.2uH"},
                "pinInfoMap": {"1": {"net": "SW_3V3"}, "2": {"net": "VDD_3V3"}},
            },
            "r1": {
                "props": {"Designator": "R1", "Value": "100k"},
                "pinInfoMap": {"1": {"net": "VDD_3V3"}, "2": {"net": "FB_3V3"}},
            },
            "r2": {
                "props": {"Designator": "R2", "Value": "22k"},
                "pinInfoMap": {"1": {"net": "FB_3V3"}, "2": {"net": "GND"}},
            },
            "led1": {
                "props": {"Designator": "LED1", "Value": "RED"},
                "pinInfoMap": {"1": {"net": "VDD_3V3"}, "2": {"net": "GND"}},
            },
        }
    }
    rep = build_power_tree_report(enet)
    codes = {f["code"] for f in rep["findings"]}
    assert "LED_NO_SERIES_RESISTOR" in codes
    assert "USBC_CC_SHORTED" in codes
    assert rep["summary"]["passed"] is False
    assert rep["regulators"][0]["nominal_v"] is not None
    assert abs(rep["regulators"][0]["nominal_v"] - 3.327) < 0.05

    svg = render_power_tree_svg(rep)
    assert "Topology-Derived DC Power Tree" in svg
    assert "0.6V*(1+100000/22000)=3.33V" in svg
    assert "LED_NO_SERIES_RESISTOR" in svg

    # Test MCP eda_audit_netlist power_tree_svg output
    enet_file = tmp_path / "demo.enet"
    enet_file.write_text(json.dumps(enet), encoding="utf-8")
    pt_svg = tmp_path / "pt.svg"
    res = dispatch_tool("eda_audit_netlist", {"enet_path": str(enet_file), "power_tree_svg": str(pt_svg)})
    assert pt_svg.is_file()
    assert "power_tree_summary" in res


def test_v41_diff_zero_collateral_scope_proof(tmp_path: Path) -> None:
    rev_a = REPO_ROOT / "examples" / "case3-industrial-io-spice-handoff" / "rev_a"
    rev_b = REPO_ROOT / "examples" / "case3-industrial-io-spice-handoff" / "rev_b"

    # Full declared scope should PASS zero-collateral proof
    svg_ok = tmp_path / "diff_ok.svg"
    res_ok = diff_projects(rev_a, rev_b, svg_out=svg_ok, declared_scope=["R3", "C1", "U1"])
    zcp_ok = res_ok["zero_collateral_proof"]
    assert zcp_ok["passed"] is True
    assert zcp_ok["collateral_component_count"] == 0
    assert len(zcp_ok["certificate_sha256"]) == 64
    assert "ZERO-COLLATERAL PASS" in svg_ok.read_text(encoding="utf-8")
    assert "零误伤作用域证明" in render_eco_markdown(res_ok)

    # Deliberately narrow scope must FAIL with collateral alert
    svg_bad = tmp_path / "diff_bad.svg"
    res_bad = diff_projects(rev_a, rev_b, svg_out=svg_bad, declared_scope=["R3"])
    zcp_bad = res_bad["zero_collateral_proof"]
    assert zcp_bad["passed"] is False
    assert zcp_bad["collateral_component_count"] >= 1
    alert_codes = {a["code"] for a in res_bad["risk_assessment"]["alerts"]}
    assert "COLLATERAL_CHANGE_OUTSIDE_SCOPE" in alert_codes
    assert "COLLATERAL" in svg_bad.read_text(encoding="utf-8")


def test_v41_extension_offline_power_tree_congestion_and_report_parser() -> None:
    script = (
        "const assert = require('node:assert/strict');"
        f"const Core = require({json.dumps(str(REPO_ROOT / 'extension' / 'iframe' / 'app_core.js'))});"
        "const comps = ["
        "  {designator:'CN1',name:'TYPE-C-16P',pins:[{number:'A4',name:'VBUS',net:'VBUS_5V'},{number:'A5',name:'CC1',net:'CC'},{number:'B5',name:'CC2',net:'CC'},{number:'A1',name:'GND',net:'GND'},{number:'A6',name:'DP',net:'USB_DP'},{number:'A7',name:'DN',net:'USB_DN'}]},"
        "  {designator:'U1',name:'SY8089',pins:[{number:'1',net:'VBUS_5V'},{number:'2',net:'GND'},{number:'4',net:'VBUS_5V'},{number:'5',net:'VDD_3V3'}]},"
        "  {designator:'LED1',name:'LED_RED',pins:[{number:'1',net:'VDD_3V3'},{number:'2',net:'GND'}]}"
        "];"
        "const pt = Core.analyzeSchematicPowerTree(comps);"
        "assert.equal(pt.sources.length, 1);"
        "assert.equal(pt.regulators.length, 1);"
        "assert.ok(pt.warnings.some(w => w.code === 'USBC_CC_SHORTED'));"
        "assert.ok(pt.warnings.some(w => w.code === 'LED_NO_RESISTOR'));"
        "const svg = Core.renderMiniPowerTreeSvg(pt);"
        "assert.ok(svg.includes('<svg') && svg.includes('VBUS_5V'));"
        "const pads = Array.from({length:16}, (_,i)=>({x:1000+(i%4)*19,y:1000+Math.floor(i/4)*19}));"
        "const pcb = ["
        "  {designator:'U1',x:1020,y:1020,w:120,h:120,layer:1,pads},"
        "  {designator:'CN1',x:1110,y:1020,w:40,h:80,layer:1,pads:[]},"
        "  {designator:'C1',x:955,y:1020,w:24,h:16,layer:1,pads:[]}"
        "];"
        "const cg = Core.auditPcbCongestionOffline(pcb);"
        "assert.equal(cg.fineIcCount, 1);"
        "assert.ok(cg.intruders.some(x => x.target.includes('CN1')));"
        "assert.ok(!cg.intruders.some(x => x.target.includes('C1')));"
        "const rep = Core.parseExternalReportFindings(JSON.stringify({moat_intruders:[{ref:'CN1',blocked_ic:'U1',clearance_mm:0.5,x_mm:25.4,y_mm:25.4}],zero_collateral_proof:{passed:false,collateral_components:['R9']}}));"
        "assert.equal(rep.ok, true);"
        "assert.equal(rep.count, 2);"
        "assert.equal(rep.findings[0].x, 1000);"
        "console.log('EXT_V41_OK');"
    )
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "EXT_V41_OK" in proc.stdout
