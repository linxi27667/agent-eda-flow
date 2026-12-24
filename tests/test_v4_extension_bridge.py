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
        assert "openCockpit" in idx_js
        assert "openStudioBridge" in idx_js
        assert "/iframe/index.html?tab=" not in idx_js
        assert "Jeason Liu" in idx_js and "@linxi27667" in idx_js
        names = set(zf.namelist())
        assert {"dist/", "iframe/", "images/"}.issubset(names)
        html = zf.read("iframe/index.html").decode("utf-8")
        assert 'data-tab="cockpit"' in html
        assert 'data-tab="studio"' in html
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
        "const md = core.renderSafeMarkdownLite('Check U1 and C12 <script>alert(1)</script> **now**\\n```\\nU99\\n```');"
        "assert.ok(!md.includes('<script>'));"
        "assert.ok(md.includes('data-ref=\"U1\"') && md.includes('data-ref=\"C12\"'));"
        "assert.ok(!md.includes('data-ref=\"U99\"'));"
        "console.log('COCKPIT_PHYSICS_OK');"
    )
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    assert "COCKPIT_PHYSICS_OK" in proc.stdout
