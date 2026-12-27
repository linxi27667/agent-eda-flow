"""Track A regression tests: Fail-Fast preflight, 5 realtime RPC primitives, safe-fix guards & Studio RPC gate."""

from __future__ import annotations

import json
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from agent_eda_flow.studio_server import (
    ALLOWED_PLUGIN_RPC_METHODS,
    StudioBackend,
    create_studio_server,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
EXT_DIR = REPO_ROOT / "extension"
APP_CORE_JS = EXT_DIR / "iframe" / "app_core.js"
APP_UI_JS = EXT_DIR / "iframe" / "app_ui.js"


def _run_node(script: str) -> dict:
    proc = subprocess.run(
        ["node", "-e", script],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"Node exited {proc.returncode}:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
    return json.loads(proc.stdout)


def _http_req(
    base: str,
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: dict | None = None,
    origin: str | None = None,
) -> tuple[int, dict | str]:
    headers: dict[str, str] = {}
    if token is not None:
        headers["X-AEF-Token"] = token
    if origin is not None:
        headers["Origin"] = origin
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return resp.status, json.loads(raw)
            except json.JSONDecodeError:
                return resp.status, raw
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, raw


def test_preflight_validate_canvas_edit_all_error_codes_and_layer_rules() -> None:
    res = _run_node(
        f"""
const Core = require({json.dumps(str(APP_CORE_JS))});

const board4L = {{
  docType: "pcb",
  layerCount: 4,
  activeCopperLayers: [1, 15, 16, 2],
  nets: ["GND", "VDD_3V3", "EMMC_CLK", "$4N967"],
  components: {{
    U1: {{ locked: false, layer_id: 1, x_mil: 1000, y_mil: 1000 }},
    U2: {{ locked: true, layer_id: 1, x_mil: 1500, y_mil: 1000 }},
  }},
  tracks: {{
    t1: {{ locked: false, layer_id: 1, net: "EMMC_CLK" }},
    t_lock: {{ locked: true, layer_id: 1, net: "EMMC_CLK" }},
  }},
  vias: {{
    v1: {{ locked: false, net: "GND" }},
    v_lock: {{ locked: true, net: "GND" }},
  }},
}};

const board6L = Object.assign({{}}, board4L, {{
  layerCount: 6,
  activeCopperLayers: [1, 15, 16, 17, 18, 2],
}});

const ok4L = Core.preflightValidateCanvasEdit(board4L, {{
  placements: {{ U1: {{ pos_mil: [1020.125, 980.5], angle: 90, layer_id: 1 }} }},
  tracks: [{{ net: "EMMC_CLK", layer_id: 15, width_mil: 6, points_mil: [[1000, 1000], [1200, 1000], [1250, 1050]] }}],
  vias: [{{ net: "GND", pos_mil: [1100, 1000], od_mil: 24, drill_mil: 12 }}],
  colors: {{ EMMC_CLK: "#00B4CC" }},
  remove_track_ids: ["t1"],
  remove_via_ids: ["v1"],
  dry_run: true,
}});

const ok6LVippo = Core.preflightValidateCanvasEdit(board6L, {{
  vias: [{{ net: "GND", pos_mil: [1100, 1000], od_mil: 14, drill_mil: 8 }}],
}});

const badUnknownField = Core.preflightValidateCanvasEdit(board4L, {{
  auto_route: true,
  placements: {{ U1: {{ pos_mil: [100, 100], magic: 1 }} }},
}});

const badUnknownNet = Core.preflightValidateCanvasEdit(board4L, {{
  tracks: [{{ net: "emmc_clk", layer_id: 1, width_mil: 6, points_mil: [[0, 0], [100, 0]] }}],
  vias: [{{ net: "MISSING_NET", pos_mil: [10, 10], od_mil: 24, drill_mil: 12 }}],
  colors: {{ FAKE_NET: "#ff0000" }},
}});

const badObjectsAndLocked = Core.preflightValidateCanvasEdit(board4L, {{
  placements: {{
    U99: {{ pos_mil: [10, 10] }},
    U2: {{ pos_mil: [10, 10] }},
  }},
  remove_track_ids: ["t_missing", "t_lock"],
  remove_via_ids: ["v_missing", "v_lock"],
}});

const badLayers = Core.preflightValidateCanvasEdit(board4L, {{
  placements: {{ U1: {{ layer_id: 15 }} }},
  tracks: [{{ net: "GND", layer_id: 17, width_mil: 8, points_mil: [[0, 0], [50, 0]] }}],
}});

const badGeom = Core.preflightValidateCanvasEdit(board4L, {{
  placements: {{ U1: {{ pos_mil: [NaN, 100], angle: Infinity }} }},
  tracks: [{{ net: "GND", layer_id: 1, width_mil: -2, points_mil: [[100, 100], [100, 100]] }}],
  colors: {{ GND: "red" }},
  remove_track_ids: ["t1", "t1"],
}});

const badVia4L = Core.preflightValidateCanvasEdit(board4L, {{
  vias: [
    {{ net: "GND", pos_mil: [10, 10], od_mil: 20, drill_mil: 12 }},
    {{ net: "GND", pos_mil: [20, 20], od_mil: 14, drill_mil: 8 }},
    {{ net: "GND", pos_mil: [30, 30], od_mil: 24, drill_mil: 24 }},
  ],
}});

const badVia6L = Core.preflightValidateCanvasEdit(board6L, {{
  vias: [
    {{ net: "GND", pos_mil: [10, 10], od_mil: 12, drill_mil: 8 }},
    {{ net: "GND", pos_mil: [20, 20], od_mil: 14, drill_mil: 6 }},
    {{ net: "GND", pos_mil: [30, 30], od_mil: 14, drill_mil: 14 }},
  ],
}});

const badEmpty = Core.preflightValidateCanvasEdit(board4L, {{}});

console.log(JSON.stringify({{
  ok4L, ok6LVippo, badUnknownField, badUnknownNet, badObjectsAndLocked,
  badLayers, badGeom, badVia4L, badVia6L, badEmpty
}}));
"""
    )

    assert res["ok4L"]["ok"] is True and res["ok4L"]["errors"] == []
    assert res["ok6LVippo"]["ok"] is True and res["ok6LVippo"]["errors"] == []

    unk_codes = {e["code"] for e in res["badUnknownField"]["errors"]}
    assert res["badUnknownField"]["ok"] is False and unk_codes == {"ERR_UNKNOWN_FIELD"}
    assert len(res["badUnknownField"]["errors"]) == 2

    assert res["badUnknownNet"]["ok"] is False
    assert all(e["code"] == "ERR_UNKNOWN_NET" for e in res["badUnknownNet"]["errors"])
    assert len(res["badUnknownNet"]["errors"]) == 3
    assert "EMMC_CLK" in res["badUnknownNet"]["errors"][0]["message"]

    obj_codes = [e["code"] for e in res["badObjectsAndLocked"]["errors"]]
    assert obj_codes.count("ERR_UNKNOWN_OBJECT") == 3
    assert obj_codes.count("ERR_LOCKED_OBJECT") == 3

    assert res["badLayers"]["ok"] is False
    assert [e["code"] for e in res["badLayers"]["errors"]] == ["ERR_INVALID_LAYER", "ERR_INVALID_LAYER"]

    assert res["badGeom"]["ok"] is False
    assert all(e["code"] == "ERR_INVALID_GEOMETRY" for e in res["badGeom"]["errors"])
    assert len(res["badGeom"]["errors"]) >= 6

    assert res["badVia4L"]["ok"] is False
    assert [e["code"] for e in res["badVia4L"]["errors"]] == [
        "ERR_VIA_UNDERSIZED",
        "ERR_VIA_UNDERSIZED",
        "ERR_VIA_UNDERSIZED",
    ]
    assert res["badVia6L"]["ok"] is False
    assert [e["code"] for e in res["badVia6L"]["errors"]] == [
        "ERR_VIA_UNDERSIZED",
        "ERR_VIA_UNDERSIZED",
        "ERR_VIA_UNDERSIZED",
    ]
    assert res["badEmpty"]["ok"] is False and res["badEmpty"]["errors"][0]["code"] == "ERR_INVALID_GEOMETRY"


def test_app_ui_five_realtime_rpc_primitives_and_transactional_rollback() -> None:
    """Exercise the real extension/iframe/app_ui.js RPC handlers in a Node VM against a stateful EasyEDA host."""
    script = f"""
const fs = require("node:fs");
const vm = require("node:vm");
const assert = require("node:assert/strict");
const Core = require({json.dumps(str(APP_CORE_JS))});
const uiSrc = fs.readFileSync({json.dumps(str(APP_UI_JS))}, "utf8");

function makeMockHost(opts) {{
  const layerCount = opts.layerCount || 4;
  const copperIds = layerCount >= 6 ? [1, 15, 16, 17, 18, 2] : [1, 15, 16, 2];
  const layers = copperIds.map((id) => ({{
    id,
    name: id === 1 ? "TopLayer" : (id === 2 ? "BottomLayer" : "Inner" + (id - 14)),
    visible: true,
  }}));
  const comps = [
    {{ primitiveId: "c_u1", designator: "U1", name: "STM32", footprintName: "LQFP48", layer: 1, x: 1000, y: 1000, rotation: 0, locked: false }},
    {{ primitiveId: "c_u2", designator: "U2", name: "EMMC", footprintName: "FBGA153", layer: 1, x: 1600, y: 1000, rotation: 90, locked: true }},
  ];
  const pads = [
    {{ primitiveId: "p1", designator: "U1", padNumber: "5", net: "EMMC_CLK", layer: 1, x: 1012.3456, y: 980.1254 }},
    {{ primitiveId: "p2", designator: "U2", padNumber: "M6", net: "EMMC_CLK", layer: 1, x: 1580.5, y: 1000.0 }},
    {{ primitiveId: "p3", designator: "U1", padNumber: "1", net: "$4N967", layer: 1, x: 990.0, y: 1020.0 }},
    {{ primitiveId: "p4", designator: "U1", padNumber: "2", net: "GND", layer: 1, x: 990.0, y: 980.0 }},
  ];
  const lines = [
    {{ primitiveId: "tr_1", net: "EMMC_CLK", layer: 1, startX: 1012.346, startY: 980.125, endX: 1200, endY: 980.125, lineWidth: 6, locked: false }},
  ];
  const vias = [
    {{ primitiveId: "via_1", net: "EMMC_CLK", x: 1200, y: 980.125, holeDiameter: 12, diameter: 24, locked: false }},
  ];
  const netColors = new Map();
  let seq = 100;
  let markers = [];
  let highlighted = new Set();
  let zoomCalls = [];
  let viewport = {{ minX: 0, minY: 0, maxX: 2500, maxY: 2000 }};
  let failViaCreate = false;
  let captureDataUrl = null;

  const eda = {{
    dmt_SelectControl: {{
      getCurrentDocumentInfo: async () => ({{ documentType: 3, name: "TestBoard4L" }}),
    }},
    pcb_Layer: {{
      getTheNumberOfCopperLayers: async () => layerCount,
      getAllLayers: async () => layers.map((l) => Object.assign({{}}, l)),
      setLayerVisible: async (id, vis) => {{
        const hit = layers.find((l) => l.id === id);
        if (hit) hit.visible = Boolean(vis);
      }},
    }},
    pcb_Net: {{
      getAllNetsName: async () => ["EMMC_CLK", "$4N967", "GND"],
      getNetColor: async (net) => netColors.get(net) || null,
      setNetColor: async (net, col) => {{
        if (col == null) netColors.delete(net);
        else netColors.set(net, col);
      }},
      clearNetColor: async (net) => {{ netColors.delete(net); }},
      highlightNet: async (net) => {{ highlighted.add(net); }},
      unhighlightAllNets: async () => {{ highlighted.clear(); }},
    }},
    pcb_PrimitivePolyline: {{
      getAll: async () => [[ "R", 0, 2000, 2500, 2000, 0, 0 ]],
    }},
    pcb_PrimitiveComponent: {{
      getAll: async () => comps.map((c) => Object.assign({{}}, c)),
      modify: async (pid, patch) => {{
        const c = comps.find((x) => x.primitiveId === pid);
        if (!c) return false;
        Object.assign(c, patch);
        return true;
      }},
    }},
    pcb_PrimitivePad: {{
      getAll: async () => pads.map((p) => Object.assign({{}}, p)),
    }},
    pcb_PrimitiveLine: {{
      getAll: async () => lines.map((l) => Object.assign({{}}, l)),
      create: async (net, layer, x1, y1, x2, y2, w) => {{
        const pid = "tr_new_" + (++seq);
        const rec = {{ primitiveId: pid, net, layer, startX: x1, startY: y1, endX: x2, endY: y2, lineWidth: w, locked: false }};
        lines.push(rec);
        return rec;
      }},
      delete: async (ids) => {{
        const s = new Set(Array.isArray(ids) ? ids : [ids]);
        for (let i = lines.length - 1; i >= 0; i -= 1) {{
          if (s.has(lines[i].primitiveId)) lines.splice(i, 1);
        }}
      }},
    }},
    pcb_PrimitiveVia: {{
      getAll: async () => vias.map((v) => Object.assign({{}}, v)),
      create: async (net, x, y, drill, od) => {{
        if (failViaCreate) throw new Error("Simulated via creation error");
        const pid = "via_new_" + (++seq);
        const rec = {{ primitiveId: pid, net, x, y, holeDiameter: drill, diameter: od, locked: false }};
        vias.push(rec);
        return rec;
      }},
      delete: async (ids) => {{
        const s = new Set(Array.isArray(ids) ? ids : [ids]);
        for (let i = vias.length - 1; i >= 0; i -= 1) {{
          if (s.has(vias[i].primitiveId)) vias.splice(i, 1);
        }}
      }},
    }},
    pcb_Document: {{
      getRatlines: async () => ({{
        total: 1,
        data: [{{ net: "EMMC_CLK", startX: 1200, startY: 980.125, endX: 1580.5, endY: 1000.0, fromPin: "via_1", toPin: "U2.M6" }}],
      }}),
      beginCommandGroup: async () => ({{ groupId: "grp_1" }}),
      commitCommandGroup: async () => true,
      undoLastCommandGroup: async () => true,
    }},
    pcb_SelectControl: {{
      getAllSelectedPrimitives: async () => [comps[0]],
      clearSelected: async () => true,
      doSelectPrimitives: async () => true,
    }},
    dmt_EditorControl: {{
      getCurrentViewport: async () => Object.assign({{}}, viewport),
      zoomToRegion: async (x1, x2, y2, y1) => {{ zoomCalls.push([x1, y1, x2, y2]); }},
      zoomToSelectedPrimitives: async () => true,
      generateIndicatorMarkers: async (m) => {{ markers = markers.concat(m); }},
      removeIndicatorMarkers: async () => {{ markers = []; }},
    }},
  }};

  return {{
    eda,
    state: {{ comps, lines, vias, layers, netColors, highlighted, zoomCalls, getMarkers: () => markers }},
    setFailViaCreate: (v) => {{ failViaCreate = v; }},
    setCaptureApi: (dataUrl) => {{
      captureDataUrl = dataUrl;
      if (dataUrl) {{
        eda.dmt_EditorControl.getCurrentDocumentScreenshot = async () => captureDataUrl;
      }} else {{
        delete eda.dmt_EditorControl.getCurrentDocumentScreenshot;
      }}
    }},
  }};
}}

function bootAppUi(eda) {{
  const fakeEl = () => ({{
    classList: {{ add() {{}}, remove() {{}}, toggle() {{}} }},
    style: {{ setProperty() {{}}, removeProperty() {{}} }},
    dataset: {{}},
    value: "",
    textContent: "",
    innerHTML: "",
    checked: false,
    disabled: false,
    setAttribute() {{}},
    getAttribute() {{ return ""; }},
    remove() {{}},
    focus() {{}},
    select() {{}},
    appendChild() {{}},
    addEventListener() {{}},
    querySelector() {{ return null; }},
    querySelectorAll() {{ return []; }},
  }});
  const elCache = new Map();
  const document = {{
    getElementById(id) {{
      if (!elCache.has(id)) elCache.set(id, fakeEl());
      return elCache.get(id);
    }},
    querySelectorAll() {{ return []; }},
    createElement() {{ return fakeEl(); }},
    body: fakeEl(),
  }};
  const sandbox = {{
    window: null,
    document,
    navigator: {{}},
    localStorage: {{ getItem() {{ return null; }}, setItem() {{}} }},
    URLSearchParams,
    setTimeout,
    clearTimeout,
    setInterval: () => 0,
    clearInterval: () => {{}},
    Promise,
    Math,
    Number,
    String,
    Array,
    Object,
    Set,
    Map,
    Date,
    RegExp,
    JSON,
    Error,
    Uint8Array,
    Blob,
    btoa: (s) => Buffer.from(s, "binary").toString("base64"),
    atob: (s) => Buffer.from(s, "base64").toString("binary"),
    console,
  }};
  sandbox.window = sandbox;
  sandbox.window.eda = eda;
  sandbox.window.AgentEdaCore = Core;
  sandbox.window.AGENT_EDA_CATALOG = {{ version: "4.0.0", stackups: [], basicParts: [] }};
  sandbox.window.location = {{ search: "" }};
  sandbox.window.addEventListener = () => {{}};
  vm.runInNewContext(uiSrc, sandbox, {{ filename: "app_ui.js" }});
  return sandbox.window.__AEF_PLUGIN_RUNTIME__;
}}

(async () => {{
  const host = makeMockHost({{ layerCount: 4 }});
  const rt = bootAppUi(host.eda);

  // 1. canvas_inspect_board
  const insp = await rt.handlePluginRpcRequest({{ method: "canvas_inspect_board", params: {{}} }});
  assert.equal(insp.ok, true);
  assert.equal(insp.doc_type, "pcb");
  assert.equal(insp.layer_count, 4);
  assert.deepEqual(insp.active_copper_layers.map((l) => l.layer_id), [1, 15, 16, 2]);
  assert.equal(insp.counts.components, 2);
  assert.equal(insp.counts.pads, 4);
  assert.equal(insp.counts.tracks, 1);
  assert.equal(insp.counts.vias, 1);
  assert.equal(insp.counts.ratlines, 1);

  // 2. canvas_query_signal
  const sig = await rt.handlePluginRpcRequest({{
    method: "canvas_query_signal",
    params: {{ pins: ["U1.5"], nets: ["$4N967", "NO_SUCH_NET"] }},
  }});
  assert.equal(sig.ok, true);
  assert.deepEqual(sig.resolved_nets, ["$4N967", "EMMC_CLK"]);
  assert.deepEqual(sig.unknown_nets, ["NO_SUCH_NET"]);
  const pU15 = sig.pads.find((p) => p.pin === "U1.5");
  assert.equal(pU15.x_mil, 1012.346);
  assert.equal(pU15.y_mil, 980.125);
  assert.equal(sig.components.find((c) => c.designator === "U2").locked, true);
  assert.equal(sig.tracks.length, 1);
  assert.equal(sig.vias.length, 1);
  assert.equal(sig.ratlines.length, 1);

  // 3. canvas_highlight_nets (fail-fast unknown net -> valid highlight -> clear)
  const hlBad = await rt.handlePluginRpcRequest({{
    method: "canvas_highlight_nets",
    params: {{ colors: {{ "#ff0000": ["GHOST_NET"] }} }},
  }});
  assert.equal(hlBad.ok, false);
  assert.equal(hlBad.errors[0].code, "ERR_UNKNOWN_NET");

  const hlOk = await rt.handlePluginRpcRequest({{
    method: "canvas_highlight_nets",
    params: {{ colors: {{ "#ff3366": ["EMMC_CLK", "$4N967"] }}, focus_refs: ["U1"], bbox_mil: [900, 900, 1700, 1100] }},
  }});
  assert.equal(hlOk.ok, true);
  assert.equal(host.state.netColors.get("EMMC_CLK"), "#ff3366");
  assert.ok(host.state.getMarkers().length > 0);

  const hlClear = await rt.handlePluginRpcRequest({{
    method: "canvas_highlight_nets",
    params: {{ clear: true }},
  }});
  assert.equal(hlClear.ok, true);
  assert.equal(hlClear.cleared, true);
  assert.equal(host.state.netColors.size, 0);
  assert.equal(host.state.getMarkers().length, 0);

  // 4. canvas_capture_viewport (honest unsupported + layer restore, then real capture)
  const capUnsup = await rt.handlePluginRpcRequest({{
    method: "canvas_capture_viewport",
    params: {{ bbox_mil: [900, 900, 1700, 1100], visible_layers: [1], restore_view: true }},
  }});
  assert.equal(capUnsup.ok, false);
  assert.equal(capUnsup.unsupported, true);
  assert.equal(capUnsup.view_restored, true);
  assert.ok(host.state.layers.every((l) => l.visible === true), "layer visibility must be restored in finally");

  const fakePngDataUrl = "data:image/png;base64," + Buffer.alloc(64, 7).toString("base64");
  host.setCaptureApi(fakePngDataUrl);
  const capOk = await rt.handlePluginRpcRequest({{
    method: "canvas_capture_viewport",
    params: {{ bbox_mil: [900, 900, 1700, 1100], restore_view: true }},
  }});
  assert.equal(capOk.ok, true);
  assert.equal(capOk.data_url, fakePngDataUrl);
  assert.equal(capOk.view_restored, true);

  // 5a. canvas_apply_explicit_patch: preflight fail-fast aborts before mutate
  const patchBad = await rt.handlePluginRpcRequest({{
    method: "canvas_apply_explicit_patch",
    params: {{
      placements: {{ U1: {{ pos_mil: [1050, 1050] }} }},
      vias: [{{ net: "GND", pos_mil: [1050, 1050], od_mil: 20, drill_mil: 12 }}],
    }},
  }});
  assert.equal(patchBad.ok, false);
  assert.equal(patchBad.error, "PREFLIGHT_FAILED");
  assert.equal(host.state.comps[0].x, 1000, "U1 must NOT be mutated on preflight failure");

  // 5b. canvas_apply_explicit_patch: dry_run mutates nothing
  const patchDry = await rt.handlePluginRpcRequest({{
    method: "canvas_apply_explicit_patch",
    params: {{
      placements: {{ U1: {{ pos_mil: [1050, 1050], angle: 180, layer_id: 1 }} }},
      dry_run: true,
    }},
  }});
  assert.equal(patchDry.ok, true);
  assert.equal(patchDry.dry_run, true);
  assert.equal(host.state.comps[0].x, 1000);

  // 5c. canvas_apply_explicit_patch: real write + readback_diff + undo by txn_id
  const patchOk = await rt.handlePluginRpcRequest({{
    method: "canvas_apply_explicit_patch",
    params: {{
      placements: {{ U1: {{ pos_mil: [1050.25, 1025.5], angle: 180, layer_id: 1 }} }},
      tracks: [{{ net: "EMMC_CLK", layer_id: 15, width_mil: 6, points_mil: [[1200, 980.125], [1580.5, 1000]] }}],
      vias: [{{ net: "GND", pos_mil: [1100, 960], od_mil: 24, drill_mil: 12 }}],
      remove_track_ids: ["tr_1"],
    }},
  }});
  assert.equal(patchOk.ok, true);
  assert.ok(patchOk.txn_id && patchOk.txn_id.startsWith("txn_"));
  assert.equal(patchOk.readback_diff.matched, true);
  assert.equal(host.state.comps[0].x, 1050.25);
  assert.equal(host.state.lines.length, 1);
  assert.equal(host.state.vias.length, 2);

  const undoRes = await rt.revertTxnById(patchOk.txn_id);
  assert.equal(undoRes.ok, true);
  assert.equal(host.state.comps[0].x, 1000);
  assert.equal(host.state.comps[0].rotation, 0);
  assert.equal(host.state.vias.length, 1);
  assert.equal(host.state.lines.length, 1);

  // 5d. canvas_apply_explicit_patch: mid-write exception triggers automatic rollback
  host.setFailViaCreate(true);
  const patchRollback = await rt.handlePluginRpcRequest({{
    method: "canvas_apply_explicit_patch",
    params: {{
      placements: {{ U1: {{ pos_mil: [1111, 1222], angle: 90, layer_id: 1 }} }},
      tracks: [{{ net: "GND", layer_id: 1, width_mil: 10, points_mil: [[990, 980], [1100, 980]] }}],
      vias: [{{ net: "GND", pos_mil: [1100, 980], od_mil: 24, drill_mil: 12 }}],
    }},
  }});
  assert.equal(patchRollback.ok, false);
  assert.equal(patchRollback.error, "WRITE_FAILED_ROLLED_BACK");
  assert.equal(patchRollback.rolled_back, true);
  assert.equal(host.state.comps[0].x, 1000, "U1 must be rolled back after mid-write error");
  assert.equal(host.state.lines.length, 1, "Newly created track must be deleted during rollback");

  console.log(JSON.stringify({{ ok: true, txn_id: patchOk.txn_id }}));
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
    res = _run_node(script)
    assert res["ok"] is True


def test_app_ui_safe_fix_layer_guard_silk_anchor_and_gnd_validation() -> None:
    """Verify applySafeFixActionList obeys <=4L 24/12 vs >=6L 14/8 VIPPO, silk anchor compensation, and GND fail-fast."""
    script = f"""
const fs = require("node:fs");
const vm = require("node:vm");
const assert = require("node:assert/strict");
const Core = require({json.dumps(str(APP_CORE_JS))});
const uiSrc = fs.readFileSync({json.dumps(str(APP_UI_JS))}, "utf8");

function runScenario(layerCount, boardNets, failCreateVia) {{
  const vias = [
    {{ primitiveId: "v_vippo", net: "GND", x: 500, y: 500, holeDiameter: 8, diameter: 14, locked: false }},
    {{ primitiveId: "v_tiny", net: "GND", x: 600, y: 500, holeDiameter: 6, diameter: 12, locked: false }},
    {{ primitiveId: "v_locked", net: "GND", x: 700, y: 500, holeDiameter: 8, diameter: 16, locked: true }},
  ];
  const silks = [
    {{ primitiveId: "s1", layer: 3, text: "R1", x: 400, y: 300, rotation: 180, fontSize: 30, mirror: false, locked: false }},
  ];
  const createdVias = [];
  const eda = {{
    dmt_SelectControl: {{ getCurrentDocumentInfo: async () => ({{ documentType: 3, name: "FixTest" }}) }},
    pcb_Layer: {{ getTheNumberOfCopperLayers: async () => layerCount }},
    pcb_Net: {{ getAllNetsName: async () => boardNets }},
    pcb_PrimitivePolyline: {{ getAll: async () => [[ "R", 0, 1000, 1000, 1000, 0, 0 ]] }},
    pcb_PrimitiveComponent: {{ getAll: async () => [{{ primitiveId: "c1", designator: "U1", x: 500, y: 500 }}] }},
    pcb_PrimitivePad: {{ getAll: async () => [] }},
    pcb_PrimitiveLine: {{ getAll: async () => [] }},
    pcb_PrimitiveVia: {{
      getAll: async () => vias.map((v) => Object.assign({{}}, v)),
      modify: async (pid, patch) => {{
        const v = vias.find((x) => x.primitiveId === pid);
        if (!v) return false;
        Object.assign(v, patch);
        return true;
      }},
      create: async (net, x, y, drill, od) => {{
        if (failCreateVia) throw new Error("host create rejected");
        const rec = {{ primitiveId: "sv_" + (createdVias.length + 1), net, x, y, holeDiameter: drill, diameter: od }};
        createdVias.push(rec);
        return rec;
      }},
    }},
    pcb_PrimitiveString: {{
      getAll: async () => silks.map((s) => Object.assign({{}}, s)),
      modify: async (pid, patch) => {{
        const s = silks.find((x) => x.primitiveId === pid);
        if (!s) return false;
        Object.assign(s, patch);
        return true;
      }},
    }},
    pcb_Document: {{
      getRatlines: async () => ({{ total: 0, data: [] }}),
      beginCommandGroup: async () => ({{ groupId: "g1" }}),
      commitCommandGroup: async () => true,
    }},
  }};

  const fakeEl = () => ({{
    classList: {{ add() {{}}, remove() {{}}, toggle() {{}} }},
    style: {{ setProperty() {{}}, removeProperty() {{}} }},
    dataset: {{}},
    value: "",
    textContent: "",
    innerHTML: "",
    checked: false,
    disabled: false,
    setAttribute() {{}},
    getAttribute() {{ return ""; }},
    remove() {{}},
    focus() {{}},
    select() {{}},
    appendChild() {{}},
    addEventListener() {{}},
    querySelector() {{ return null; }},
    querySelectorAll() {{ return []; }},
  }});
  const elCache = new Map();
  const sandbox = {{
    window: null,
    document: {{
      getElementById(id) {{ if (!elCache.has(id)) elCache.set(id, fakeEl()); return elCache.get(id); }},
      querySelectorAll() {{ return []; }},
      createElement() {{ return fakeEl(); }},
      body: fakeEl(),
    }},
    navigator: {{}},
    localStorage: {{ getItem() {{ return null; }}, setItem() {{}} }},
    URLSearchParams,
    setTimeout,
    clearTimeout,
    setInterval: () => 0,
    clearInterval: () => {{}},
    Promise,
    Math,
    Number,
    String,
    Array,
    Object,
    Set,
    Map,
    Date,
    RegExp,
    JSON,
    Error,
    Uint8Array,
    Blob,
    console,
  }};
  sandbox.window = sandbox;
  sandbox.window.eda = eda;
  sandbox.window.AgentEdaCore = Core;
  sandbox.window.AGENT_EDA_CATALOG = {{ version: "4.0.0", stackups: [], basicParts: [] }};
  sandbox.window.location = {{ search: "" }};
  sandbox.window.addEventListener = () => {{}};
  vm.runInNewContext(uiSrc, sandbox, {{ filename: "app_ui.js" }});
  return {{ rt: sandbox.window.__AEF_PLUGIN_RUNTIME__, vias, silks, createdVias }};
}}

(async () => {{
  // 1. 4L board: expands microvias to 24/12, skips locked with structured error, shifts silk y by +fontSize
  const s4 = runScenario(4, ["GND", "VDD_3V3"], false);
  const undo4 = await s4.rt.beginTxn("4L fix");
  const r4 = await s4.rt.applySafeFixActionList(["fix_microvias", "fix_silkscreen", "add_stitch_vias"], null, undo4);
  assert.equal(s4.vias[0].diameter, 24);
  assert.equal(s4.vias[0].holeDiameter, 12);
  assert.equal(s4.vias[2].diameter, 16, "locked via must remain untouched");
  assert.ok(r4.errors.some((e) => e.code === "ERR_LOCKED_OBJECT" && e.target === "v_locked"));
  assert.equal(s4.silks[0].rotation, 0);
  assert.equal(s4.silks[0].y, 330, "free silk 180->0 must shift y by +fontSize (+30) via computeUprightSilkTransform");
  assert.equal(undo4.silkEdits.length, 1);
  assert.equal(undo4.silkEdits[0].y, 300);
  assert.ok(s4.createdVias.length > 0 && s4.createdVias.every((v) => v.diameter === 24 && v.holeDiameter === 12));

  // 2. 6L board: preserves legal >=14/8 VIPPO untouched (both 14/8 and 16/8), only enlarges 12/6 -> 14/8
  const s6 = runScenario(6, ["GND"], false);
  const undo6 = await s6.rt.beginTxn("6L fix");
  const r6 = await s6.rt.applySafeFixActionList(["fix_microvias"], null, undo6);
  assert.equal(s6.vias[0].diameter, 14, "6L legal 14/8 VIPPO must not be enlarged");
  assert.equal(s6.vias[0].holeDiameter, 8);
  assert.equal(s6.vias[1].diameter, 14);
  assert.equal(s6.vias[1].holeDiameter, 8);
  assert.equal(s6.vias[2].diameter, 16, "6L legal 16/8 VIPPO must not be enlarged");
  assert.equal(r6.results[0].preservedVippo, 2);

  // 3. Missing GND net: add_stitch_vias fails fast with ERR_UNKNOWN_NET
  const sNoGnd = runScenario(4, ["PGND", "VDD_3V3"], false);
  const rNoGnd = await sNoGnd.rt.applySafeFixActionList(["add_stitch_vias"], null, await sNoGnd.rt.beginTxn("no gnd"));
  assert.equal(rNoGnd.ok, false);
  assert.equal(rNoGnd.results[0].error, "ERR_UNKNOWN_NET");
  assert.equal(sNoGnd.createdVias.length, 0);

  // 4. Write failure is collected into structured errors (no silent empty catch!)
  const sFail = runScenario(4, ["GND"], true);
  const rFail = await sFail.rt.applySafeFixActionList(["add_stitch_vias"], null, await sFail.rt.beginTxn("fail write"));
  assert.equal(rFail.ok, false);
  assert.ok(rFail.errors.some((e) => e.code === "ERR_WRITE_FAILED"));

  console.log(JSON.stringify({{ ok: true }}));
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
    res = _run_node(script)
    assert res["ok"] is True


def test_studio_server_rpc_call_security_routing_charter_gate_and_signal(tmp_path: Path) -> None:
    bk = StudioBackend(
        workspace_root=tmp_path / "work",
        config_dir=tmp_path / "cfg",
        token="tok-rpc-call-test",
    )
    server, bk = create_studio_server(host="127.0.0.1", port=0, backend=bk)
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    stop_worker = threading.Event()
    try:
        # 1. Auth & loopback Origin protection on POST /api/plugin/rpc/call
        code, _ = _http_req(base, "POST", "/api/plugin/rpc/call", body={"method": "canvas_inspect_board"})
        assert code == 403
        code, err = _http_req(
            base,
            "POST",
            "/api/plugin/rpc/call",
            token="tok-rpc-call-test",
            origin="https://evil.example",
            body={"method": "canvas_inspect_board"},
        )
        assert code == 403 and err["error"] == "ORIGIN_REJECTED"

        # 2. Method whitelist validation
        code, bad_m = _http_req(
            base,
            "POST",
            "/api/plugin/rpc/call",
            token="tok-rpc-call-test",
            body={"method": "eval_js"},
        )
        assert code == 400 and bad_m["error"] == "UNSUPPORTED_RPC_METHOD"
        assert set(bad_m["allowed_methods"]) == set(ALLOWED_PLUGIN_RPC_METHODS)

        # 3. Offline plugin returns structured 503
        code, off = _http_req(
            base,
            "POST",
            "/api/plugin/rpc/call",
            token="tok-rpc-call-test",
            body={"method": "canvas_inspect_board"},
        )
        assert code == 503 and off["error"] == "PLUGIN_RPC_OFFLINE"

        # 4. Online plugin worker handles all 5 realtime canvas RPC methods + routed /api/plugin/actions
        ignore_next = {"flag": False}

        def _plugin_worker() -> None:
            while not stop_worker.is_set():
                c_p, polled = _http_req(base, "GET", "/api/plugin/rpc/poll?wait_ms=1000", token="tok-rpc-call-test")
                if c_p != 200 or not isinstance(polled, dict):
                    continue
                for req_item in polled.get("requests") or []:
                    if ignore_next["flag"]:
                        continue
                    m = req_item["method"]
                    p = req_item.get("params") or {}
                    if m == "canvas_inspect_board":
                        reply = {"ok": True, "doc_type": "pcb", "layer_count": 4, "counts": {"components": 12}}
                    elif m == "canvas_query_signal":
                        reply = {"ok": True, "resolved_nets": p.get("nets") or ["EMMC_CLK"], "pads": []}
                    elif m == "canvas_highlight_nets":
                        reply = {"ok": True, "highlighted_nets": ["EMMC_CLK"], "focused_refs": p.get("focus_refs") or []}
                    elif m == "canvas_capture_viewport":
                        reply = {"ok": False, "unsupported": True, "reason": "No screenshot API"}
                    elif m == "canvas_apply_explicit_patch":
                        reply = {"ok": True, "txn_id": "txn_demo_1", "readback_diff": {"matched": True}}
                    else:
                        reply = {"ok": True, "echo": m}
                    _http_req(
                        base,
                        "POST",
                        "/api/plugin/rpc/reply",
                        token="tok-rpc-call-test",
                        body={"rpc_id": req_item["rpc_id"], "result": reply},
                    )

        worker = threading.Thread(target=_plugin_worker, daemon=True)
        worker.start()
        deadline = time.monotonic() + 3.0
        while not bk.is_plugin_rpc_online() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert bk.is_plugin_rpc_online() is True

        # Status reports rpc_online=True
        code, st = _http_req(base, "GET", "/api/plugin/status", token="tok-rpc-call-test")
        assert code == 200 and st["rpc_online"] is True

        # All 5 new canvas RPC methods round-trip cleanly
        for method_name, payload in (
            ("canvas_inspect_board", {}),
            ("canvas_query_signal", {"nets": ["EMMC_CLK"]}),
            ("canvas_highlight_nets", {"colors": {"#ff0000": ["EMMC_CLK"]}}),
            ("canvas_capture_viewport", {"restore_view": True}),
            ("canvas_apply_explicit_patch", {"dry_run": True, "placements": {"U1": {"pos_mil": [10, 10]}}}),
        ):
            code, resp = _http_req(
                base,
                "POST",
                "/api/plugin/rpc/call",
                token="tok-rpc-call-test",
                body={"method": method_name, "params": payload, "timeout_s": 5.0},
            )
            assert code == 200 and resp["method"] == method_name
            if method_name == "canvas_capture_viewport":
                assert resp["ok"] is False and resp["result"]["unsupported"] is True
            else:
                assert resp["ok"] is True

        # /api/plugin/actions routes highlight_locate through unified reverse-RPC when online
        code, act_res = _http_req(
            base,
            "POST",
            "/api/plugin/actions",
            token="tok-rpc-call-test",
            body={"action": "highlight_locate", "params": {"refs": ["U1"]}},
        )
        assert code == 201 and act_res["routed_via_rpc"] is True
        assert act_res["rpc_method"] == "canvas_highlight_nets"
        assert act_res["action"]["status"] == "completed"

        # Timeout returns structured 503 PLUGIN_RPC_TIMEOUT
        ignore_next["flag"] = True
        code, tout = _http_req(
            base,
            "POST",
            "/api/plugin/rpc/call",
            token="tok-rpc-call-test",
            body={"method": "canvas_inspect_board", "timeout_s": 0.6},
        )
        assert code == 503 and tout["error"] == "PLUGIN_RPC_TIMEOUT"

        # 5. Charter freeze gate on /api/plugin/engine/run_pcb_pipeline
        code, created = _http_req(
            base,
            "POST",
            "/api/projects",
            token="tok-rpc-call-test",
            body={"name": "SignalDemo"},
        )
        assert code == 201
        pid = created["project"]["project_id"]
        code, frozen = _http_req(
            base,
            "POST",
            "/api/plugin/engine/run_pcb_pipeline",
            token="tok-rpc-call-test",
            body={"project_id": pid},
        )
        assert code == 410 and frozen["error"] == "LEGACY_AUTO_PIPELINE_FROZEN"
        assert "signal" in frozen["recommended_path"] and "draw-pcb" in frozen["recommended_path"]

        # 6. POST /api/projects/<id>/signal traces a real topology JSON inside project_dir
        proj_dir = Path(created["project"]["project_dir"])
        topo = {
            "nets": [
                {"net_name": "EMMC_CLK", "net_role": "signal", "pads": [{"designator": "U1", "pad_num": "5"}, {"designator": "R1", "pad_num": "1"}]},
                {"net_name": "$4N967", "net_role": "signal", "pads": [{"designator": "R1", "pad_num": "2"}, {"designator": "U2", "pad_num": "M6"}]},
            ],
            "components": [
                {"designator": "U1", "assembly_state": "FITTED", "pad_connections": {"5": {"net": "EMMC_CLK"}}},
                {"designator": "R1", "assembly_state": "FITTED", "pad_connections": {"1": {"net": "EMMC_CLK"}, "2": {"net": "$4N967"}}},
                {"designator": "U2", "assembly_state": "FITTED", "pad_connections": {"M6": {"net": "$4N967"}}},
            ],
        }
        (proj_dir / "electrical_topology.json").write_text(json.dumps(topo), encoding="utf-8")
        code, sig_res = _http_req(
            base,
            "POST",
            f"/api/projects/{pid}/signal",
            token="tok-rpc-call-test",
            body={"pin": "U1.5", "hops": 2},
        )
        assert code == 200 and sig_res["ok"] is True
        assert sig_res["signal"]["start_net"] == "EMMC_CLK"
        traced_nets = {n["net"] for n in sig_res["signal"]["nets"]}
        assert traced_nets == {"EMMC_CLK", "$4N967"}
    finally:
        stop_worker.set()
        bk.shutdown_rpc()
        server.shutdown()
        server.server_close()
