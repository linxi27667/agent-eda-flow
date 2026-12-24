"""Stage 3 tests: EasyEDA Pro Companion v4.0.0 `.eext` bridge, loopback security & attribution."""

from __future__ import annotations

import json
import subprocess
import sys
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
EXT_DIR = REPO_ROOT / "extension"


def test_v4_extension_build_manifest_and_attribution() -> None:
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "build_extension.py")],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    report = json.loads(proc.stdout)
    assert report["ok"] is True, report
    assert report["version"] == "4.0.0"

    eext = Path(report["archive"])
    assert eext.is_file()
    with zipfile.ZipFile(eext, "r") as zf:
        manifest = json.loads(zf.read("extension.json").decode("utf-8"))
        assert manifest["version"] == "4.0.0"
        assert manifest["publisher"] == "linxi27667"
        assert "Jeason Liu" in manifest["description"]
        idx_js = zf.read("dist/index.js").decode("utf-8")
        assert "openCopilot" in idx_js
        assert "openTools" in idx_js
        assert "openCockpit" in idx_js
        assert "openStudioBridge" in idx_js
        assert "grayscaleMask: false" in idx_js
        assert "/iframe/index.html?tab=" not in idx_js
        assert "Jeason Liu" in idx_js and "@linxi27667" in idx_js
        names = set(zf.namelist())
        assert {"dist/", "iframe/", "images/"}.issubset(names)
        html = zf.read("iframe/index.html").decode("utf-8")
        assert 'data-tab="copilot"' in html
        assert 'data-tab="tools"' in html
        assert 'data-tab="history"' in html
        assert 'id="btnBackHome"' in html
        assert 'id="historyList"' in html
        assert "Jeason Liu" in html and "@linxi27667" in html
        # Scripts must be inlined in the packaged .eext so EasyEDA Pro V4 blob: iframes execute them
        assert 'src="./catalog_data.js"' not in html
        assert 'src="./app_core.js"' not in html
        assert 'src="./app_ui.js"' not in html
        assert "window.AGENT_EDA_CATALOG" in html and "AgentEdaCore" in html
        # No external asset URLs allowed in iframe
        assert 'href="https://' not in html and 'src="https://' not in html


def test_v4_extension_core_loopback_and_action_helpers() -> None:
    script = (
        "const assert = require('node:assert/strict');"
        f"const core = require({json.dumps(str(EXT_DIR / 'iframe' / 'app_core.js'))});"
        "assert.equal(core.validateLoopbackStudioUrl('127.0.0.1:18432').ok, true);"
        "assert.equal(core.validateLoopbackStudioUrl('http://localhost:8080').ok, true);"
        "assert.equal(core.validateLoopbackStudioUrl('https://evil.example.com').ok, false);"
        "assert.equal(core.validateLoopbackStudioUrl('http://10.0.0.1:8080').ok, false);"
        "assert.equal(core.validateLoopbackStudioUrl('http://127.0.0.1:99999').ok, false);"
        "const act = core.normalizeStudioBridgeAction({id:'a1', action:'highlight_locate', params:{refs:['U1',' R2 ']}});"
        "assert.equal(act.ok, true);"
        "assert.deepEqual(act.params.refs, ['U1','R2']);"
        "assert.equal(core.normalizeStudioBridgeAction({action:'eval_js'}).ok, false);"
        "const snap = core.buildStudioCanvasSnapshot({doc:'PCB1', componentCount:42, copperLayers:6, liveDrcCount:0});"
        "assert.equal(snap.source, 'easyeda-pro-companion-v4.0.0');"
        "assert.equal(snap.component_count, 42);"
        "console.log('CORE_BRIDGE_OK');"
    )
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    assert "CORE_BRIDGE_OK" in proc.stdout


def test_v4_extension_physics_radar_report_and_markdown() -> None:
    from agent_eda_flow.si_pi_engine import (
        calc_cpwg_z0,
        calc_diff_microstrip_zdiff,
        calc_microstrip_z0,
    )

    py_ms, _ = calc_microstrip_z0(14.73, 8.28, 4.4, 1.0)
    py_cpwg, _ = calc_cpwg_z0(13.26, 12.0, 8.28, 4.4, 1.0)
    py_diff, _ = calc_diff_microstrip_zdiff(11.9, 7.0, 8.28, 4.4, 1.0)

    script = (
        "const assert = require('node:assert/strict');"
        f"const core = require({json.dumps(str(EXT_DIR / 'iframe' / 'app_core.js'))});"
        f"const ms = core.calcMicrostripZ0(14.73, 8.28, 4.4, 1.0);"
        f"const cpwg = core.calcCpwgZ0(13.26, 12.0, 8.28, 4.4, 1.0);"
        f"const diff = core.calcDiffMicrostripZdiff(11.9, 7.0, 8.28, 4.4, 1.0);"
        f"assert.ok(Math.abs(ms.z0 - {py_ms}) <= 0.15, 'ms ' + ms.z0 + ' vs {py_ms}');"
        f"assert.ok(Math.abs(cpwg.z0 - {py_cpwg}) <= 0.15, 'cpwg ' + cpwg.z0 + ' vs {py_cpwg}');"
        f"assert.ok(Math.abs(diff.zDiff - {py_diff}) <= 0.15, 'diff ' + diff.zDiff + ' vs {py_diff}');"
        "const ipc = core.calcIpc2152Metrics({widthMil:20, lengthMil:1000, cuOz:1.0, isInner:false, deltaTC:20, loadA:1.5});"
        "assert.ok(ipc.iMaxA > 1.5 && ipc.vDropMv > 0 && ipc.estDeltaTC > 0);"
        "const clean = core.computeBoardHealthScore({});"
        "assert.ok(clean.score >= 95 && clean.grade === 'A+' && clean.savings.totalRmb === 0);"
        "const bad = core.computeBoardHealthScore({dfmErrors:1, paidViaCount:3, bomSavableKinds:4, schTypoCount:1});"
        "assert.ok(bad.score < 85 && bad.savings.bomRmb === 80 && bad.savings.microviaRmb === 50 && bad.savings.totalRmb === 130);"
        "const radar = core.renderHealthRadarSvg(bad);"
        "assert.ok(radar.includes('<svg') && radar.includes('工艺红线') && radar.includes('</svg>'));"
        "const radarEmpty = core.renderHealthRadarSvg(null);"
        "assert.ok(radarEmpty.includes('<svg') && radarEmpty.includes('等待执行体检'));"
        "for (const layers of [2, 4, 6, 12]) {"
        "  const svg = core.renderStackupCrossSectionSvg({stackup:'T'+layers+'L', layers, rf_50ohm_cpwg_12mil_gap:{prepreg_h_mil:8.28, er:4.4}}, {mode: layers===4?'diff90':'cpwg', widthMil:13, gapMil:12});"
        "  assert.ok(svg.includes('<svg') && svg.includes('</svg>'));"
        "}"
        "const html = core.generateHealthReportHtml({docName:'TestBoard', health:bad, boardSummary:{outline:'80×60mm', layers:4, components:50}, findings:[{sev:'ERROR', dim:'DFM', rule:'R1', target:'U1', msg:'bad'}]});"
        "assert.ok(html.includes('<!DOCTYPE html>') && html.includes('<svg') && html.includes('Jeason Liu') && html.includes('@linxi27667'));"
        "const strippedHtml = html.replace(/http:\\/\\/www\\.w3\\.org\\/2000\\/svg/g, '');"
        "assert.ok(!/https?:\\/\\//i.test(strippedHtml), 'HTML report must be 100% offline');"
        "const md = core.renderSafeMarkdownLite('Check U1 and C12 <script>alert(1)</script> **now**\\n> 提示：请先配置模型\\n```\\nU99\\n```');"
        "assert.ok(!md.includes('<script>'));"
        "assert.ok(md.includes('data-ref=\"U1\"') && md.includes('data-ref=\"C12\"'));"
        "assert.ok(md.includes('<div class=\"chat-callout\">') && !md.includes('&gt; 提示：'));"
        "assert.ok(!md.includes('data-ref=\"U99\"'));"
        "console.log('COCKPIT_PHYSICS_OK');"
    )
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    assert "COCKPIT_PHYSICS_OK" in proc.stdout


def test_v4_copilot_presets_tools_parser_and_planners() -> None:
    script = (
        "const assert = require('node:assert/strict');"
        f"const core = require({json.dumps(str(EXT_DIR / 'iframe' / 'app_core.js'))});"
        "assert.ok(Array.isArray(core.LLM_PRESETS) && core.LLM_PRESETS.length >= 7);"
        "assert.ok(core.LLM_PRESETS.some(p => p.id === 'hualong' && p.model === 'cn:deepseek-v4.1-flash'));"
        "assert.equal(core.buildLlmEndpointUrl('https://api.deepseek.com/v1/').url, 'https://api.deepseek.com/v1/chat/completions');"
        "assert.equal(core.buildLlmEndpointUrl('https://example.com/v1/chat/completions').url, 'https://example.com/v1/chat/completions');"
        "assert.equal(core.buildLlmEndpointUrl('ftp://bad.host').ok, false);"
        "assert.equal(core.buildLlmEndpointUrl('').ok, false);"
        "assert.ok(Array.isArray(core.COPILOT_TOOLS) && core.COPILOT_TOOLS.length >= 20);"
        "const toolNames = new Set(core.COPILOT_TOOLS.map(t => t.function.name));"
        "['manage_project_and_docs','search_lcsc_devices','place_schematic_components','wire_schematic','run_schematic_drc_and_sync_to_pcb','create_or_resize_board_outline','manage_copper_pour','export_manufacturing_pack'].forEach(n => assert.ok(toolNames.has(n), 'missing tool ' + n));"
        "const orth = core.planSchOrthogonalWire({x:100,y:100,rotation:0},{x:300,y:200,rotation:180},{stubLen:20});"
        "assert.ok(orth.length >= 6 && orth.length % 2 === 0);"
        "for (let i = 0; i + 3 < orth.length; i += 2) { assert.ok(orth[i] === orth[i+2] || orth[i+1] === orth[i+3], 'non-orthogonal segment in ' + JSON.stringify(orth)); }"
        "const rrPoly = core.buildRoundedRectOutlinePoly(1000, -1000, 1600, 1000, 60);"
        "assert.ok(Array.isArray(rrPoly) && rrPoly.includes('ARC') && rrPoly.length >= 16);"
        "const rectPoly = core.buildRoundedRectOutlinePoly(0, 0, 1000, 800, 0);"
        "assert.equal(rectPoly[2], 'L');"
        "const pNative = core.parseLlmResponse({choices:[{message:{content:'checking',tool_calls:[{id:'tc1',function:{name:'move_components',arguments:'{\"moves\":[{\"designator\":\"C1\",\"x\":100,\"y\":200}]}'}}]}}],usage:{total_tokens:42}});"
        "assert.equal(pNative.toolCalls.length, 1);"
        "assert.equal(pNative.toolCalls[0].name, 'move_components');"
        "assert.equal(pNative.toolCalls[0].args.moves[0].designator, 'C1');"
        "const pFence = core.parseLlmResponse({choices:[{message:{content:'plan\\n```tool_call\\n{\"name\":\"run_fanout\",\"arguments\":{\"designators\":[\"U1\"]}}\\n```\\ndone'}}]});"
        "assert.equal(pFence.toolCalls.length, 1);"
        "assert.equal(pFence.toolCalls[0].name, 'run_fanout');"
        "assert.deepEqual(pFence.toolCalls[0].args.designators, ['U1']);"
        "assert.ok(!pFence.content.includes('tool_call'));"
        "const comps = ["
        "  {designator:'U1', name:'STM32F407', footprint:'LQFP100', x:1500, y:1000},"
        "  {designator:'U2', name:'AMS1117-3.3 LDO', footprint:'SOT223', x:400, y:1400},"
        "  {designator:'J1', name:'USB TYPE-C', footprint:'TYPE-C-16P', x:100, y:1000},"
        "  {designator:'J2', name:'PINHDR-4P', footprint:'HDR-1X4', x:2600, y:1000},"
        "  {designator:'C1', name:'100nF', footprint:'C0402', x:2400, y:300},"
        "  {designator:'Y1', name:'8MHz', footprint:'HC49', x:2200, y:1600},"
        "  {designator:'R1', name:'10k', footprint:'R0402', x:1800, y:1600}"
        "];"
        "const pins = {"
        "  U1: [{number:'1',net:'3V3',x:1300,y:1100},{number:'2',net:'HSE_IN',x:1700,y:1050},{number:'3',net:'GND',x:1300,y:900},{number:'4',net:'PA0',x:1500,y:1200},{number:'5',net:'PA1',x:1500,y:800},{number:'6',net:'NRST',x:1650,y:1150}],"
        "  C1: [{number:'1',net:'3V3',x:2380,y:300},{number:'2',net:'GND',x:2420,y:300}],"
        "  Y1: [{number:'1',net:'HSE_IN',x:2150,y:1600},{number:'2',net:'GND',x:2250,y:1600}],"
        "  R1: [{number:'1',net:'NRST',x:1780,y:1600},{number:'2',net:'3V3',x:1820,y:1600}]"
        "};"
        "const bbox = {minX:0, maxX:3000, minY:0, maxY:2000};"
        "const dec = core.planDecouplingPlacement({components:comps, pinsByDesignator:pins, bbox});"
        "assert.equal(dec.moves.length, 2);"
        "const c1m = dec.moves.find(m => m.designator==='C1');"
        "assert.ok(Math.hypot(c1m.x - 1300, c1m.y - 1100) < 260, 'C1 should snap near U1 3V3 pin');"
        "const fp = core.planModularFloorplan({components:comps, pinsByDesignator:pins, bbox, marginMil:120});"
        "assert.equal(fp.moves.length, comps.length);"
        "fp.moves.forEach(m => { assert.ok(m.x >= 120 && m.x <= 2880 && m.y >= 120 && m.y <= 1880, 'out of bounds ' + JSON.stringify(m)); });"
        "const j1m = fp.moves.find(m => m.designator==='J1');"
        "assert.ok(j1m.x <= 250, 'USB connector should snap to left edge');"
        "const multiCap = core.planDecouplingPlacement({"
        "  components:[{designator:'U1',name:'MCU',footprint:'LQFP48',x:1500,y:1000},{designator:'C1',name:'100nF',footprint:'C0402',x:100,y:100},{designator:'C2',name:'100nF',footprint:'C0402',x:200,y:100}],"
        "  pinsByDesignator:{"
        "    U1:[{number:'1',net:'3V3',x:1300,y:1100},{number:'2',net:'3V3',x:1700,y:900},{number:'3',net:'GND',x:1300,y:900},{number:'4',net:'PA0',x:1500,y:1200},{number:'5',net:'PA1',x:1500,y:800},{number:'6',net:'PA2',x:1700,y:1100}],"
        "    C1:[{number:'1',net:'3V3',x:90,y:100},{number:'2',net:'GND',x:110,y:100}],"
        "    C2:[{number:'1',net:'3V3',x:190,y:100},{number:'2',net:'GND',x:210,y:100}]"
        "  }, bbox"
        "});"
        "assert.equal(multiCap.moves.length, 2);"
        "assert.ok(Math.hypot(multiCap.moves[0].x - multiCap.moves[1].x, multiCap.moves[0].y - multiCap.moves[1].y) > 250, 'caps should spread across distinct VDD pins');"
        "const segs = core.planManhattan45Route({x:0,y:0},{x:100,y:40});"
        "assert.equal(segs.length, 2);"
        "assert.equal(Math.abs(segs[0].x2 - segs[0].x1), Math.abs(segs[0].y2 - segs[0].y1), 'first segment should be 45 deg');"
        "assert.equal(segs[1].x2, 100); assert.equal(segs[1].y2, 40);"
        "const straight = core.planManhattan45Route({x:10,y:20},{x:10,y:90});"
        "assert.equal(straight.length, 1);"
        "console.log('COPILOT_ENGINE_OK');"
    )
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    assert "COPILOT_ENGINE_OK" in proc.stdout
