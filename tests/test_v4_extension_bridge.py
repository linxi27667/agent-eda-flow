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
    assert report["version"] == "4.0.1"
    assert (report.get("basic_part_count") or 0) >= 120

    eext = Path(report["archive"])
    assert eext.is_file()
    with zipfile.ZipFile(eext, "r") as zf:
        manifest = json.loads(zf.read("extension.json").decode("utf-8"))
        assert manifest["version"] == "4.0.1"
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
        "assert.equal(snap.source, 'easyeda-pro-companion-v4.0.1');"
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


def test_v4_copilot_presets_tools_parser_and_engine_bridge() -> None:
    script = (
        "const assert = require('node:assert/strict');"
        f"const core = require({json.dumps(str(EXT_DIR / 'iframe' / 'app_core.js'))});"
        "assert.ok(Array.isArray(core.LLM_PRESETS) && core.LLM_PRESETS.length >= 7);"
        "assert.ok(core.LLM_PRESETS.some(p => p.id === 'hualong' && p.model === 'cn:deepseek-v4.1-flash'));"
        "assert.equal(core.buildLlmEndpointUrl('https://api.deepseek.com/v1/').url, 'https://api.deepseek.com/v1/chat/completions');"
        "assert.equal(core.buildLlmEndpointUrl('https://example.com/v1/chat/completions').url, 'https://example.com/v1/chat/completions');"
        "assert.equal(core.buildLlmEndpointUrl('ftp://bad.host').ok, false);"
        "assert.equal(core.buildLlmEndpointUrl('').ok, false);"
        "assert.ok(Array.isArray(core.LOCAL_SURGICAL_TOOLS) && core.LOCAL_SURGICAL_TOOLS.length >= 5);"
        "const toolNames = new Set(core.LOCAL_SURGICAL_TOOLS.map(t => t.function.name));"
        "['run_drc_and_dfm_audit','apply_safe_fixes','highlight_and_locate','inspect_schematic_and_export_pins','sync_epro2_to_engine','import_epro2_from_engine'].forEach(n => assert.ok(toolNames.has(n), 'missing tool ' + n));"
        "assert.equal(core.COPILOT_TOOLS, undefined, 'legacy blind-drawing COPILOT_TOOLS must be removed');"
        "assert.ok(core.formatEngineToolLabel('eda_sch_build').includes('Carbon-A4'));"
        "assert.ok(core.formatEngineToolLabel('eda_pcb_route').includes('纯自研多层 45°'));"
        "assert.ok(core.formatEngineToolLabel('eda_pcb_audit').includes('15'));"
        "assert.equal(core.formatEngineToolLabel('custom_unknown_tool'), 'custom_unknown_tool');"
        "const pNative = core.parseLlmResponse({choices:[{message:{content:'checking',tool_calls:[{id:'tc1',function:{name:'apply_safe_fixes',arguments:'{\"actions\":[\"fix_microvias\"]}'}}]}}],usage:{total_tokens:42}});"
        "assert.equal(pNative.toolCalls.length, 1);"
        "assert.equal(pNative.toolCalls[0].name, 'apply_safe_fixes');"
        "assert.deepEqual(pNative.toolCalls[0].args.actions, ['fix_microvias']);"
        "const pFence = core.parseLlmResponse({choices:[{message:{content:'plan\\n```tool_call\\n{\"name\":\"run_drc_and_dfm_audit\",\"arguments\":{\"include_bom\":true}}\\n```\\ndone'}}]});"
        "assert.equal(pFence.toolCalls.length, 1);"
        "assert.equal(pFence.toolCalls[0].name, 'run_drc_and_dfm_audit');"
        "assert.ok(!pFence.content.includes('tool_call'));"
        "console.log('ENGINE_THIN_CLIENT_OK');"
    )
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    assert "ENGINE_THIN_CLIENT_OK" in proc.stdout


def test_v4_extension_forbids_native_autoroute_and_blind_sch_draw() -> None:
    banned_tokens = (
        "startAutoRouting",
        "autoRouting",
        "startAutoLayout",
        "Freerouting",
        "sch_PrimitiveComponent.create",
        "sch_PrimitiveWire.create",
    )
    for fname in ("app_core.js", "app_ui.js", "index.html"):
        text = (EXT_DIR / "iframe" / fname).read_text(encoding="utf-8")
        for tok in banned_tokens:
            assert tok not in text, f"Forbidden token {tok!r} found in extension/iframe/{fname}"

    # Dead heuristic auto-layout/autoroute solvers removed per Charter Rule #1 & #2
    core_text = (EXT_DIR / "iframe" / "app_core.js").read_text(encoding="utf-8")
    for dead_fn in (
        "planSchOrthogonalWire",
        "buildRoundedRectOutlinePoly",
        "planDecouplingPlacement",
        "planModularFloorplan",
        "planManhattan45Route",
    ):
        assert dead_fn not in core_text, f"Legacy heuristic solver {dead_fn!r} must stay removed from app_core.js"


def test_v4_plugin_helpers_and_pipeline_card() -> None:
    # Ensure zero JS syntax errors across all iframe source files
    for js_name in ("app_core.js", "app_ui.js", "catalog_data.js"):
        subprocess.run(["node", "--check", str(EXT_DIR / "iframe" / js_name)], check=True)

    script = (
        "const assert = require('node:assert/strict');"
        f"const core = require({json.dumps(str(EXT_DIR / 'iframe' / 'app_core.js'))});"
        "assert.equal(core.isFromScratchDesignPrompt('帮我画一个ESP32-P4+C6核心板'), true);"
        "assert.equal(core.isFromScratchDesignPrompt('从零设计一块4层电源板'), true);"
        "assert.equal(core.isFromScratchDesignPrompt('检查一下当前板DRC并重布'), false);"
        "assert.equal(core.shouldStartNewEngineProject('新建一个4层核心板', null, 'proj_1'), true);"
        "assert.equal(core.shouldStartNewEngineProject('继续当前工程（勿新建工程）', null, 'proj_1'), false);"
        "assert.equal(core.shouldStartNewEngineProject('不要从零开始，继续改 D1', null, 'proj_1'), false);"
        "assert.equal(core.formatUsageBadge({total_tokens: 12500, cost_cny: 0.058}), '12,500 tok · ¥0.058');"
        "assert.equal(core.formatUsageBadge({input_tokens: 100, output_tokens: 50}), '150 tok');"
        "assert.equal(core.formatProfileOptionLabel({id: 'p1', name: '华龙国模特惠', model: 'deepseek-v4-pro'}), '华龙国模特惠 (deepseek-v4-pro)');"
        "console.log('PLUGIN_HELPERS_OK');"
    )
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    assert "PLUGIN_HELPERS_OK" in proc.stdout
    html = (EXT_DIR / "iframe" / "index.html").read_text(encoding="utf-8")
    assert 'data-intent="engine_pcb_pipeline"' in html
    assert 'id="btnPullStudioProj"' in html
    assert 'id="cfgStudioProfileSelect"' in html
    assert "thinking-box" in html
    ui_js = (EXT_DIR / "iframe" / "app_ui.js").read_text(encoding="utf-8")
    assert 'route_engine: "auto"' in ui_js
    assert "/api/plugin/profiles/select" in ui_js
    assert "maxAttempts = 5" in ui_js
    assert "const stillBusy = Boolean(snap.busy);" in ui_js
    assert "继续跟踪后台任务" in ui_js
    assert 'id="btnToggleDock"' in html
    assert 'id="btnScrollBottom"' in html
    assert 'id="chkLiveDraw"' in html
    assert 'id="chkLiveDraw" checked' not in html
    assert 'class="tab-btn active" type="button" data-tab="tools"' in html
    assert 'class="panel active" id="panel-tools"' in html
    assert 'id="btnToolMarkCanvas"' in html
    assert 'id="bridgeEngineStatus"' in html
    assert 'id="bridgeRpcStatus"' in html
    assert 'id="btnBridgeOpenSettings"' in html
    assert 'id="jlcBridgePill"' in html
    assert "/api/plugin/rpc/poll" in ui_js
    assert "/api/plugin/rpc/reply" in ui_js

    # Verify offline-first menu order, clean capability claims, and zero employer/email leaks
    manifest = json.loads((EXT_DIR / "extension.json").read_text(encoding="utf-8"))
    for scope in ("home", "sch", "pcb"):
        items = manifest["headerMenus"][scope][0]["menuItems"]
        assert items[0]["registerFn"] == "openTools", f"{scope} first menu item must be openTools"
    readme_txt = (EXT_DIR / "README.md").read_text(encoding="utf-8")
    changelog_txt = (EXT_DIR / "CHANGELOG.md").read_text(encoding="utf-8")
    dist_js = (EXT_DIR / "dist" / "index.js").read_text(encoding="utf-8")
    assert "13 项原生画布" not in readme_txt
    assert "PANEL_WIDTH = 410" in dist_js
    for label, txt in (
        ("extension.json", json.dumps(manifest, ensure_ascii=False)),
        ("README.md", readme_txt),
        ("CHANGELOG.md", changelog_txt),
        ("dist/index.js", dist_js),
    ):
        low = txt.lower()
        assert ("corp.gao" + "chang") not in low, f"employer domain leaked in {label}"
        assert ("juncheng" + ".liu") not in low, f"employer user leaked in {label}"


def test_v4_sticky_scroll_progressive_esch2_and_live_svg() -> None:
    sample_esch2 = "\n".join([
        '{"type":"DOCHEAD"}||{"docType":"SCH_PAGE","uuid":"p1"}|',
        '{"type":"CANVAS","id":"CANVAS"}||{"originX":0,"originY":0}|',
        '{"type":"RECT","id":"r1"}||{"x":20,"y":20,"width":300,"height":240}|',
        '{"type":"RECT","id":"r2"}||{"x":360,"y":20,"width":300,"height":240}|',
        '{"type":"COMPONENT","id":"c1"}||{"x":120,"y":120}|',
        '{"type":"ATTR","id":"a1"}||{"parentId":"c1","key":"Designator","value":"U1"}|',
        '{"type":"WIRE","id":"w1"}||{"points":[100,120,160,120]}|',
        '{"type":"COMPONENT","id":"c2"}||{"x":480,"y":120}|',
        '{"type":"ATTR","id":"a2"}||{"parentId":"c2","key":"Designator","value":"U2"}|',
        '{"type":"WIRE","id":"w2"}||{"points":[460,120,520,120]}|',
    ])
    script = (
        "const assert = require('node:assert/strict');"
        f"const core = require({json.dumps(str(EXT_DIR / 'iframe' / 'app_core.js'))});"
        # 1. Sticky scroll state machine
        "const sc = core.createStickyScrollState(40);"
        "assert.equal(sc.shouldAutoScroll(), true);"
        "sc.onScroll(100, 500, 200); assert.equal(sc.isPinned(), false);"
        "assert.equal(sc.shouldAutoScroll(), false);"
        "sc.onScroll(275, 500, 200); assert.equal(sc.isPinned(), true);"
        "sc.onUserWheelUp(); assert.equal(sc.isPinned(), false);"
        "sc.pin(); assert.equal(sc.isPinned(), true);"
        # 2. Progressive .esch2 frames + verbatim final restore invariant
        f"const raw = {json.dumps(sample_esch2)};"
        "const prog = core.buildProgressiveSchFrames(raw, 6);"
        "assert.ok(prog.frames.length >= 3, 'expected >= 3 frames, got ' + prog.frames.length);"
        "assert.equal(prog.frames[0].compCount, 0);"
        "assert.ok(prog.frames[1].compCount >= 1);"
        "assert.equal(prog.frames[prog.frames.length - 1].source, raw, 'final frame must be verbatim originalSource');"
        # 3. Offline live schematic blueprint SVG (with per-block clipPath for long titles)
        "const svg = core.renderLiveSchematicPreviewSvg({sheets:[{name:'Power',bbox:[0,0,700,400],blocks:[{title:'USB Type-C 5V IN (SINK)',x1:20,y1:20,x2:200,y2:240}],parts:[{id:'U1',x:120,y:120}],wires:[[100,120,160,120]]}]}, 0);"
        "assert.ok(svg.includes('<svg') && svg.includes('U1') && svg.includes('</svg>'));"
        "assert.ok(svg.includes('<clipPath') && svg.includes('clip-path=\"url(#aef-blk-0-0)\"'));"
        "const stripped = svg.replace(/http:\\/\\/www\\.w3\\.org\\/2000\\/svg/g, '');"
        "assert.ok(!/https?:\\/\\//i.test(stripped), 'SVG preview must be 100% offline');"
        "console.log('STICKY_LIVE_DRAW_OK');"
    )
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    assert "STICKY_LIVE_DRAW_OK" in proc.stdout


def test_v42_selection_inspector_micro_calcs_setup_and_sample_mode() -> None:
    html = (EXT_DIR / "iframe" / "index.html").read_text(encoding="utf-8")
    for elem_id in (
        'id="selInspectorCard"',
        'id="btnScanStudio"',
        'id="setupWizardDetails"',
        'id="btnLoadSampleBoard"',
        'id="calcCard"',
    ):
        assert elem_id in html, f"missing {elem_id} in extension/iframe/index.html"

    script = (
        "const assert = require('node:assert/strict');"
        f"const core = require({json.dumps(str(EXT_DIR / 'iframe' / 'app_core.js'))});"
        # 1. Selection inspector: component (basic part), track, pad
        "const comp = core.inspectSelectedPrimitive("
        "  {kind:'component',designator:'C1',value:'100nF',footprint:'C0402',lcsc:'C1525',layer:1,pins:[{number:'1',net:'VDD_3V3'},{number:'2',net:'GND'}]},"
        "  {basicParts:[{lcsc:'C1525'}]}"
        ");"
        "assert.equal(comp.bomTone, 'pass');"
        "assert.ok(comp.bomBadge.includes('基础库'));"
        "const trk = core.inspectSelectedPrimitive({kind:'track',net:'VBUS_5V',widthMil:10,lengthMil:1200,layer:1});"
        "assert.equal(trk.kind, 'track');"
        "assert.ok(trk.metrics.some(m => m.includes('载流')));"
        "const pad = core.inspectSelectedPrimitive({kind:'pad',designator:'U1',padNumber:'5',net:'GND',layer:1,widthMil:20,heightMil:20});"
        "assert.equal(pad.title, 'U1.5');"
        # 2. Micro-calculators: divider (FB & ADC) + LED E24
        "const fb = core.calcDividerAndLed({mode:'divider',fbMode:true,vref:0.6,rTopKohm:100,rBotKohm:22});"
        "assert.ok(fb.ok && Math.abs(fb.vout - 3.327) < 0.01 && fb.adcSafe3v3 === true);"
        "const dv = core.calcDividerAndLed({mode:'divider',fbMode:false,vin:24,rTopKohm:10,rBotKohm:10});"
        "assert.ok(dv.ok && Math.abs(dv.vout - 12.0) < 0.01 && dv.adcSafe3v3 === false);"
        "const led = core.calcDividerAndLed({mode:'led',vin:5,vf:2,ifMa:10});"
        "assert.ok(led.ok && led.rE24Ohm === 300 && led.minPkg === '0402');"
        "const ledBad = core.calcDividerAndLed({mode:'led',vin:1.8,vf:2.1,ifMa:10});"
        "assert.equal(ledBad.ok, false);"
        # 3. Setup / MCP snippet builder
        "for (const id of ['win_setup','unix_setup','cursor','claude','codex','antigravity','workbuddy']) {"
        "  const sn = core.buildMcpClientSnippet(id, '/repo/agent-eda-flow');"
        "  assert.ok(sn.code.length > 20 && sn.title.length > 0);"
        "}"
        # 4. Offline sample board bundle (health score fields must align with computeBoardHealthScore)
        "const sample = core.getOfflineSampleBoardBundle();"
        "assert.equal(sample.docName, 'IndCtrl_4L_Sample');"
        "assert.ok(sample.health && sample.findings.length >= 4 && sample.schematicComponents.length >= 5);"
        "assert.equal(sample.health.score, 84);"
        "assert.equal(sample.health.grade, 'B');"
        "assert.equal(sample.health.savings.bomRmb, 40);"
        "assert.equal(sample.health.savings.microviaRmb, 50);"
        "assert.equal(sample.health.savings.totalRmb, 90);"
        "const ptree = core.analyzeSchematicPowerTree(sample.schematicComponents);"
        "assert.ok(ptree.warnings.some(w => w.code === 'LED_NO_RESISTOR'));"
        "console.log('EXT_V42_HELPERS_OK');"
    )
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    assert "EXT_V42_HELPERS_OK" in proc.stdout

    # 5. Verify 1-click setup scripts exist and setup.ps1 parses + runs cleanly in dry-run mode
    setup_ps1 = REPO_ROOT / "scripts" / "setup.ps1"
    setup_sh = REPO_ROOT / "scripts" / "setup.sh"
    assert setup_ps1.is_file() and setup_sh.is_file()
    sh_txt = setup_sh.read_text(encoding="utf-8")
    assert "uv sync" in sh_txt and "agent-eda detect" in sh_txt and "mcp-install" in sh_txt
    ps_run = subprocess.run(
        ["pwsh", "-NoProfile", "-File", str(setup_ps1), "-DryRun", "-SkipInstall", "-Client", "antigravity"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert ps_run.returncode == 0, f"setup.ps1 failed:\n{ps_run.stdout}\n{ps_run.stderr}"
    assert "DRY-RUN" in ps_run.stdout


def test_v401_issue1_drc_grouping_courtyard_and_honest_basic_parts() -> None:
    """Regression for GitHub Issue #1: flatten DRC group trees, separate Device<->Device courtyard warnings, and prevent false BOM extended-part penalties."""
    # Ensure catalog_data.js is rebuilt with merged standard_parts + jlcpcb_basic_parts
    subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "build_extension.py")],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    script = (
        "const assert = require('node:assert/strict');"
        "const fs = require('node:fs');"
        "const vm = require('node:vm');"
        f"const core = require({json.dumps(str(EXT_DIR / 'iframe' / 'app_core.js'))});"
        "const sandbox = { window: {} };"
        f"vm.runInNewContext(fs.readFileSync({json.dumps(str(EXT_DIR / 'iframe' / 'catalog_data.js'))}, 'utf8'), sandbox);"
        "const catalog = sandbox.window.AGENT_EDA_CATALOG;"
        "assert.ok(catalog.basicPartCount >= 120, 'expected >=120 merged basic parts, got ' + catalog.basicPartCount);"
        "const basicSet = new Set(catalog.basicParts.map(p => p.lcsc));"
        "for (const code of ['C23212', 'C23179', 'C19666', 'C14663', 'C25804']) {"
        "  assert.ok(basicSet.has(code), 'missing verified JLCPCB basic part ' + code);"
        "}"
        # 1. Grouped tree from check(false, false, true) containing 7 Device<->Device Other Spacing courtyard warnings
        "const courtyardLeaf = (x, y, minD) => ({errorType:'Other Spacing', ruleName:'Default', obj1Type:'Device', obj2Type:'Device', obj1:'R1', obj2:'C1', position:{x, y}, minDistance:minD, clearance:0.3937});"
        "const groupedTree = [{name:'Clearance Error', count:7, list:[{name:'Other Spacing', count:7, list:["
        "  courtyardLeaf(36.81, 16.12, 0.3167), courtyardLeaf(44.11, 16.54, 0), courtyardLeaf(12.87, 5.28, 0.3216),"
        "  courtyardLeaf(40.84, 16.54, 0), courtyardLeaf(68.82, 16.19, 0), courtyardLeaf(51.79, 17.47, 0), courtyardLeaf(36.85, 16.12, 0)"
        "]}]}];"
        "const normGroup = core.normalizePcbDrcResult(groupedTree, {gatePassed: false});"
        "assert.equal(normGroup.copperErrorCount, 0, 'Device<->Device courtyard warnings must not count as copper DRC errors');"
        "assert.equal(normGroup.courtyardWarningCount, 7);"
        "assert.equal(normGroup.advisoryWarningCount, 7);"
        "assert.equal(normGroup.totalViolations, 7);"
        "assert.ok(!normGroup.findings.some(f => f.sev === 'ERROR'), 'no ERROR findings for courtyard-only violations');"
        "assert.ok(normGroup.findings[0].msg.includes('非铜间距'));"
        # 2. Mixed checkDetailed() flat list: 7 courtyard + 1 genuine Track<->Pad copper clearance error
        "const mixedDetailed = ["
        "  courtyardLeaf(36.81, 16.12, 0.3167),"
        "  {errorType:'Track to Pad', ruleName:'Clearance', obj1Type:'Track', obj2Type:'Pad', obj1:'NET1', obj2:'U1.2', position:{x:10.5, y:20.2}, minDistance:0.08, clearance:0.127}"
        "];"
        "const normMixed = core.normalizePcbDrcResult(mixedDetailed, {gatePassed: false});"
        "assert.equal(normMixed.copperErrorCount, 1);"
        "assert.equal(normMixed.courtyardWarningCount, 1);"
        "assert.ok(normMixed.copperErrors[0].msg.includes('0.080mm'));"
        "assert.equal(normMixed.copperErrors[0].x, 10.5);"
        # 3. Boolean gate pass = true yields 0 violations
        "const normPass = core.normalizePcbDrcResult([], {gatePassed: true});"
        "assert.equal(normPass.copperErrorCount, 0);"
        "assert.equal(normPass.totalViolations, 0);"
        # 4. Honest 3-state BOM classification (C23212/C23179/C19666 basic, C9900004127 unverified INFO, not false ¥80)
        "const bomCls = core.classifyBomBasicLibrary(["
        "  {designator:'R1', lcsc:'C23212'}, {designator:'R21', lcsc:'C23179'}, {designator:'C1', lcsc:'C19666'},"
        "  {designator:'D1', lcsc:'C9900004127'}, {designator:'R99', lcsc:'C99999999', libraryType:'Extended'}"
        "], {basicParts: catalog.basicParts});"
        "assert.deepEqual(bomCls.basicKinds.sort(), ['C19666', 'C23179', 'C23212']);"
        "assert.deepEqual(bomCls.unverifiedPassiveKinds, ['C9900004127']);"
        "assert.deepEqual(bomCls.confirmedExtendedKinds, ['C99999999']);"
        # 5. Board with 7 courtyard warnings + 1 unverified passive keeps readiness=100, savings=0, grade A
        "const score = core.computeBoardHealthScore({dfmErrors: normGroup.copperErrorCount, dfmWarnings: normGroup.advisoryWarningCount, bomSavableKinds: 0});"
        "assert.equal(score.dimensions.find(d => d.key === 'readiness').score, 100);"
        "assert.equal(score.savings.totalRmb, 0);"
        "assert.ok(score.score >= 95, 'expected score >=95, got ' + score.score);"
        # 6. Selection inspector does not falsely flag unknown LCSC as extended part
        "const selUnk = core.inspectSelectedPrimitive({kind:'component', designator:'D1', lcsc:'C9900004127', layer:1}, {basicParts: catalog.basicParts});"
        "assert.equal(selUnk.bomTone, 'neutral');"
        "assert.ok(selUnk.bomBadge.includes('待下单页核验'));"
        # 7. HTML report supports INFO badge and snapshot disclaimer
        "const repHtml = core.generateHealthReportHtml({docName:'REPPO_R2', health:score, boardSummary:{outline:'77×35mm', layers:2, components:72, basicPartCount:catalog.basicPartCount}, findings:[{sev:'INFO', dim:'BOM', rule:'-', target:'1 种待核验', msg:'以嘉立创下单页为准'}]});"
        "assert.ok(repHtml.includes('tag info') && repHtml.includes('v4.0.1') && repHtml.includes(String(catalog.basicPartCount)));"
        "console.log('ISSUE1_REGRESSION_OK');"
    )
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    assert "ISSUE1_REGRESSION_OK" in proc.stdout
