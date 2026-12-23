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
        assert "openStudioBridge" in idx_js
        assert "Jeason Liu" in idx_js and "@linxi27667" in idx_js
        html = zf.read("iframe/index.html").decode("utf-8")
        assert 'data-tab="studio"' in html
        assert "Jeason Liu" in html and "@linxi27667" in html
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
