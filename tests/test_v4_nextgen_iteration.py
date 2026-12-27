"""Next-gen v4.0 iteration tests: dual-mode runtime, compact feedback, P14/P15 PCB gates & semantic pin silk."""

from __future__ import annotations

import json
import subprocess
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from agent_eda_flow.agent_runtime import (
    FREE_MODE_POWER_TOOLS,
    StudioProjectSession,
    build_system_prompt,
    compact_tool_payload_for_llm,
    get_tools_for_stage,
)
from agent_eda_flow.eprj3_parser import ParsedPcb, PcbComponent, PcbPad, PcbTrack, PcbVia
from agent_eda_flow.llm_gateway import ProfileStore
from agent_eda_flow.mcp_server import TOOLS as MCP_TOOLS
from agent_eda_flow.notify_webhook import WebhookNotifier
from agent_eda_flow.part_facts import PartFactsStore
from agent_eda_flow.pcb_audit import audit_pcb_geometry
from agent_eda_flow.studio_server import StudioBackend, create_studio_server

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_session(tmp_path: Path, transport=None, tool_executor=None, copilot_mode: str = "free") -> StudioProjectSession:
    cfg = tmp_path / "cfg"
    pstore = ProfileStore(cfg)
    pstore.save_config(
        {
            "architect_profile_id": "arch",
            "worker_profile_id": "work",
            "budget_limit_cny": 10.0,
            "profiles": [
                {
                    "id": "arch",
                    "preset": "deepseek",
                    "model": "mock-arch",
                    "role": "both",
                    "api_key": "sk-mock-key-0001",
                }
            ],
        }
    )
    return StudioProjectSession(
        project_id="proj_nextgen",
        name="NextGenBoard",
        project_dir=tmp_path / "proj",
        run_dir=tmp_path / "run",
        profile_store=pstore,
        part_facts_store=PartFactsStore(cfg / "part_facts"),
        webhook_notifier=WebhookNotifier(cfg),
        copilot_mode=copilot_mode,
        transport=transport,
        tool_executor=tool_executor,
    )


def test_dual_mode_prompt_tools_and_compact_feedback(tmp_path: Path) -> None:
    assert len(MCP_TOOLS) == 53
    p_free = build_system_prompt("requirements", "Demo", 1, 2, copilot_mode="free")
    p_strict = build_system_prompt("requirements", "Demo", 1, 2, copilot_mode="strict")
    assert "薄编排" in p_free
    assert len(p_free) < len(p_strict)

    free_tools = get_tools_for_stage("requirements", copilot_mode="free")
    strict_tools = get_tools_for_stage("requirements", copilot_mode="strict")
    assert len(free_tools) == len(FREE_MODE_POWER_TOOLS)
    assert len(free_tools) >= 35
    free_names = {t["name"] for t in free_tools}
    for must_have in (
        "eda_signal",
        "eda_draw_sch",
        "eda_draw_pcb",
        "eda_sch_build",
        "eda_sch_audit",
        "eda_ground_stitch",
        "eda_pcb_silk_align",
        "eda_client_verify",
        "eda_client_project",
        "eda_blocks_list",
    ):
        assert must_have in free_names, f"missing {must_have} in FREE_MODE_POWER_TOOLS"
    assert "eda_pcb_place" not in free_names and "eda_pcb_route" not in free_names
    assert len(strict_tools) <= 12

    # Verbose audit payload must be condensed to summary + prioritized top_findings
    verbose = {
        "ok": True,
        "result": {
            "passed": False,
            "pcb_title": "PCB1",
            "summary": {"error_count": 2, "warning_count": 20},
            "findings": [
                {"code": f"W_{i}", "severity": "warning", "target": f"C{i}", "x": i, "y": i * 2, "message": "warn msg " + "x" * 50, "fix": "move"}
                for i in range(20)
            ]
            + [
                {"code": "E_SHORT", "severity": "error", "target": "U1", "x": 100, "y": 200, "message": "critical short", "fix": "separate"}
            ],
        },
    }
    condensed = compact_tool_payload_for_llm(verbose, max_findings=5)
    assert condensed["passed"] is False
    assert len(condensed["top_findings"]) == 5
    assert condensed["top_findings"][0]["code"] == "E_SHORT"
    assert condensed["omitted_findings_count"] == 16

    # Session mode switch + artifacts_updated SSE event on tool file creation
    sess = _make_session(tmp_path)
    assert sess.snapshot()["copilot_mode"] == "free"
    assert sess.set_copilot_mode("strict") == "strict"
    with pytest.raises(ValueError):
        sess.set_copilot_mode("invalid")

    call_n = {"n": 0}

    def fake_transport(url: str, headers: dict, payload: dict, timeout: float) -> dict:
        call_n["n"] += 1
        if call_n["n"] == 1:
            return {
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "content": "",
                            "tool_calls": [
                                {"id": "tc1", "function": {"name": "eda_render_lens", "arguments": "{}"}}
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10},
            }
        return {
            "choices": [{"finish_reason": "stop", "message": {"content": "done"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }

    def fake_exec(name: str, args: dict) -> dict:
        out_dir = tmp_path / "s2" / "run"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "lens_top.svg").write_text("<svg></svg>", encoding="utf-8")
        return {"passed": True, "findings": []}

    sess2 = _make_session(tmp_path / "s2", transport=fake_transport, tool_executor=fake_exec)
    res = sess2.run_turn("render board")
    assert res["ok"] is True
    ev_types = [e["type"] for e in sess2.events.replay_since(0)]
    assert "artifacts_updated" in ev_types


def test_studio_server_mode_endpoint(tmp_path: Path) -> None:
    backend = StudioBackend(workspace_root=tmp_path / "work", config_dir=tmp_path / "cfg")
    sess = backend.create_or_open_project(name="ModeBoard")
    server, _bk = create_studio_server(host="127.0.0.1", port=0, backend=backend)
    port = int(server.server_address[1])
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/projects/{sess.project_id}/mode",
            data=json.dumps({"mode": "strict"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-AEF-Token": backend.token},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        assert resp.status == 200 and data["ok"] is True and data["copilot_mode"] == "strict"

        bad_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/projects/{sess.project_id}/mode",
            data=json.dumps({"mode": "turbo"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-AEF-Token": backend.token},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(bad_req, timeout=5)
        assert exc.value.code == 400
    finally:
        server.shutdown()


def _base_4l_pcb() -> ParsedPcb:
    pcb = ParsedPcb(
        title="Test4L",
        uuid="doc_test_p14_p15",
        board_bbox=(0.0, 0.0, 2000.0, 2000.0),
        board_outline=[(0.0, 0.0), (2000.0, 0.0), (2000.0, 2000.0), (0.0, 2000.0)],
        cutouts=[],
        layers={
            1: {"name": "TopLayer"},
            15: {"name": "Inner1"},
            16: {"name": "Inner2"},
            2: {"name": "BottomLayer"},
        },
        nets={"VCC_3V3", "GND", "USB_DP", "SIG1"},
        components={},
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    pcb.components["U1"] = PcbComponent(
        comp_id="u1",
        designator="U1",
        layer_id=1,
        x=500.0,
        y=500.0,
        angle=0.0,
        pads=[
            PcbPad(num="1", elem_id="p1", net="VCC_3V3", layer_id=1, x=480.0, y=500.0, width=20, height=20),
            PcbPad(num="2", elem_id="p2", net="GND", layer_id=1, x=520.0, y=500.0, width=20, height=20),
            PcbPad(num="3", elem_id="p3", net="USB_DP", layer_id=1, x=480.0, y=540.0, width=20, height=20),
            PcbPad(num="4", elem_id="p4", net="SIG1", layer_id=1, x=520.0, y=540.0, width=20, height=20),
        ],
    )
    pcb.nets = {"VCC_3V3", "GND", "USB_DP", "SIG1"}
    return pcb


def test_pcb_audit_p14_decoupling_and_p15_corners() -> None:
    # 1. Faulty board: far decap + missing nearby GND via + acute corner + HS 90° bend
    pcb_bad = _base_4l_pcb()
    pcb_bad.components["C1"] = PcbComponent(
        comp_id="c1",
        designator="C1",
        layer_id=1,
        x=1100.0,
        y=500.0,
        angle=0.0,
        pads=[
            PcbPad(num="1", elem_id="c1p1", net="VCC_3V3", layer_id=1, x=1080.0, y=500.0, width=20, height=20),
            PcbPad(num="2", elem_id="c1p2", net="GND", layer_id=1, x=1120.0, y=500.0, width=20, height=20),
        ],
    )
    pcb_bad.vias = [PcbVia(via_id="v1", net="GND", x=1600.0, y=500.0, hole_d=12.1, via_d=24.2)]
    # >20 tracks so 4L GND via check triggers; include an acute corner (<85°) and a 90° USB corner
    tracks = [
        # Acute bend (~45° interior angle) on SIG1 at (800, 800)
        PcbTrack(track_id="t_ac1", net="SIG1", layer_id=1, x1=700.0, y1=800.0, x2=800.0, y2=800.0, width=6.0),
        PcbTrack(track_id="t_ac2", net="SIG1", layer_id=1, x1=800.0, y1=800.0, x2=730.0, y2=870.0, width=6.0),
        # 90° bend on high-speed USB_DP at (900, 900)
        PcbTrack(track_id="t_hs1", net="USB_DP", layer_id=1, x1=800.0, y1=900.0, x2=900.0, y2=900.0, width=6.0),
        PcbTrack(track_id="t_hs2", net="USB_DP", layer_id=1, x1=900.0, y1=900.0, x2=900.0, y2=1000.0, width=6.0),
    ]
    for i in range(20):
        tracks.append(
            PcbTrack(track_id=f"td_{i}", net="SIG1", layer_id=1, x1=100.0 + i * 20, y1=1500.0, x2=110.0 + i * 20, y2=1500.0, width=6.0)
        )
    pcb_bad.tracks = tracks
    rep_bad = audit_pcb_geometry(pcb_bad)
    codes = {f["gate"] for f in rep_bad["findings"]}
    assert "P14_DECAP_TOO_FAR" in codes
    assert "P14_DECAP_GND_VIA_FAR" in codes
    assert "P15_ACUTE_TRACE_CORNER" in codes
    assert "P15_HS_RIGHT_ANGLE_CORNER" in codes
    assert rep_bad["summary"]["decoupling_audit"]["far_from_ic_count"] == 1
    assert rep_bad["summary"]["decoupling_audit"]["far_gnd_via_count"] == 1
    assert rep_bad["summary"]["corner_audit"]["acute_count"] == 1
    assert rep_bad["summary"]["corner_audit"]["hs_right_angle_count"] == 1

    # 2. Clean board: tight decap + close GND via + 135° chamfered HS bend + pad fanout 90° (ignored)
    pcb_ok = _base_4l_pcb()
    pcb_ok.components["C1"] = PcbComponent(
        comp_id="c1",
        designator="C1",
        layer_id=1,
        x=430.0,
        y=500.0,
        angle=0.0,
        pads=[
            PcbPad(num="1", elem_id="c1p1", net="VCC_3V3", layer_id=1, x=450.0, y=500.0, width=20, height=20),
            PcbPad(num="2", elem_id="c1p2", net="GND", layer_id=1, x=410.0, y=500.0, width=20, height=20),
        ],
    )
    pcb_ok.vias = [PcbVia(via_id="v1", net="GND", x=370.0, y=500.0, hole_d=12.1, via_d=24.2)]
    pcb_ok.tracks = [
        # 135° interior angle (normal 45° bend) on USB_DP
        PcbTrack(track_id="t1", net="USB_DP", layer_id=1, x1=480.0, y1=540.0, x2=600.0, y2=540.0, width=6.0),
        PcbTrack(track_id="t2", net="USB_DP", layer_id=1, x1=600.0, y1=540.0, x2=680.0, y2=620.0, width=6.0),
        # 90° vertex landing directly on U1.4 pad center (must be ignored!)
        PcbTrack(track_id="t3", net="USB_DP", layer_id=1, x1=520.0, y1=600.0, x2=520.0, y2=540.0, width=6.0),
    ]
    rep_ok = audit_pcb_geometry(pcb_ok)
    ok_codes = {f["gate"] for f in rep_ok["findings"]}
    assert "P14_DECAP_TOO_FAR" not in ok_codes
    assert "P14_DECAP_GND_VIA_FAR" not in ok_codes
    assert "P15_ACUTE_TRACE_CORNER" not in ok_codes
    assert "P15_HS_RIGHT_ANGLE_CORNER" not in ok_codes


def test_extension_semantic_header_silk_and_bridge_action() -> None:
    script = (
        "const assert = require('node:assert/strict');"
        f"const core = require({json.dumps(str(REPO_ROOT / 'extension' / 'iframe' / 'app_core.js'))});"
        "assert.equal(core.formatSemanticPinLabel('VCC_3V3'), '3V3');"
        "assert.equal(core.formatSemanticPinLabel('VDD_5V'), '5V');"
        "assert.equal(core.formatSemanticPinLabel('UART1_TX'), 'TX1');"
        "assert.equal(core.formatSemanticPinLabel('I2C1_SDA'), 'SDA');"
        "assert.equal(core.formatSemanticPinLabel('SWD_CLK'), 'SWCLK');"
        "assert.equal(core.formatSemanticPinLabel('NC'), '');"
        "assert.equal(core.formatSemanticPinLabel('$1N1234'), '');"
        "const plan = core.planHeaderPinSemanticSilk(["
        "  { designator: 'J1', pins: ["
        "    { number: '1', net: 'VCC_3V3', x: 100, y: 100 },"
        "    { number: '2', net: 'GND', x: 100, y: 200 },"
        "    { number: '3', net: 'UART1_TX', x: 100, y: 300 },"
        "    { number: '4', net: 'NC', x: 100, y: 400 }"
        "  ]}"
        "], [{ layer: 3, text: 'GND', cx: 210, cy: 200 }], { offsetMil: 50, layer: 3 });"
        "assert.equal(plan.headersScanned, 1);"
        "assert.equal(plan.totalLabels, 2);"
        "assert.deepEqual(plan.labels.map(x => x.text), ['3V3', 'TX1']);"
        "assert.equal(core.normalizeStudioBridgeAction({id:'a2', action:'label_header_pins'}).ok, true);"
        "console.log('SEMANTIC_SILK_OK');"
    )
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    assert "SEMANTIC_SILK_OK" in proc.stdout
