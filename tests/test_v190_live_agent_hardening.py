"""v1.9.0 tests: Live deepseek-v4.1-flash hardening fixes (PinMux, Windows rmSafe/netcheck, ECO patch, board-plan routing, overlaps & SSE bench)."""

from __future__ import annotations

import importlib.util
import io
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from agent_eda_flow import __version__ as PKG_VERSION
from agent_eda_flow.board_plan import load_board_plan
from agent_eda_flow.eprj3_parser import load_project_docs, parse_pcb_from_docs
from agent_eda_flow.mcp_server import dispatch_tool
from agent_eda_flow.mcu_pinmux_validator import validate_mcu_and_board_pinmux
from agent_eda_flow.pcb_placer import (
    _exact_comp_bbox,
    auto_place_pcb,
    run_pcb_place_file,
    run_pcb_silk_file,
)
from agent_eda_flow.pcb_router import (
    run_pcb_pour_file,
    run_pcb_route_file,
    synthesize_post_route_fanout_and_pours,
)
from agent_eda_flow.sch_builder import (
    SPEC_FILENAME,
    _normalize_rename_nets,
    _normalize_rewire_pins,
    _reconstruct_spec_from_eprj3,
    build_schematic_from_spec,
    patch_schematic_project,
)
from agent_eda_flow.tapeout_signoff import run_tapeout_signoff_file
from agent_eda_flow.workflow_compiler import compile_board_architecture, evaluate_workflow_gates

REPO_ROOT = Path(__file__).resolve().parent.parent
CASE1_DIR = REPO_ROOT / "examples" / "case1-555-typec-breath-led" / "board_eprj3"


def test_all_builtin_mcu_blocks_pass_pinmux_validator() -> None:
    blocks_path = REPO_ROOT / "src" / "agent_eda_flow" / "data" / "industrial_blocks.json"
    data = json.loads(blocks_path.read_text(encoding="utf-8"))
    mcu_blocks = [b for b in data.get("blocks", []) if b.get("category") == "mcu"]
    assert len(mcu_blocks) >= 3
    for blk in mcu_blocks:
        ports = blk.get("ports", {})
        comps: dict[str, Any] = {}
        for idx, part in enumerate(blk.get("bom", []), 1):
            des = f"{part.get('ref_prefix', 'U')}{idx}"
            pmap = {}
            for pno, net in (part.get("pins") or {}).items():
                resolved = ports.get(net[1:], net) if str(net).startswith("@") else net
                pmap[str(pno)] = {"name": str(pno), "net": resolved}
            comps[des] = {
                "props": {
                    "Designator": des,
                    "Manufacturer Part": part.get("mpn", ""),
                    "Supplier Part": part.get("lcsc", ""),
                    "FootprintName": part.get("footprint", ""),
                },
                "pinInfoMap": pmap,
            }
        res = validate_mcu_and_board_pinmux({"components": comps})
        assert res["passed"], f"{blk['id']} failed pinmux: {res['errors']}"
        assert res["error_count"] == 0


def test_chinese_path_overwrite_and_inplace_patch(tmp_path: Path) -> None:
    proj_dir = tmp_path / "agent测试" / "CN_Board"
    spec = {
        "board_name": "CN_Board",
        "board": {"width_mil": 1600, "height_mil": 1200, "layers": 2},
        "sheets": ["01_Main"],
        "parts": [
            {"id": "R1", "mpn": "0603WAF1002T5E", "lcsc": "C25804", "value": "10k", "footprint": "R0603", "sheet": 1, "pins": {"1": "VCC3V3", "2": "SIG_A"}},
            {"id": "R2", "mpn": "0603WAF1002T5E", "lcsc": "C25804", "value": "10k", "footprint": "R0603", "sheet": 1, "pins": {"1": "SIG_A", "2": "GND"}},
            {"id": "C1", "mpn": "CC0603KRX7R9BB104", "lcsc": "C14663", "value": "100nF", "footprint": "C0603", "sheet": 1, "pins": {"1": "VCC3V3", "2": "GND"}},
        ],
    }
    res1 = build_schematic_from_spec(spec, proj_dir, auto_hydrate=False)
    assert res1["ok"] is True

    # Rebuilding into the same Unicode directory must succeed cleanly (Node rmSafe + Python pre-clean)
    res2 = build_schematic_from_spec(spec, proj_dir, auto_hydrate=False)
    assert res2["ok"] is True

    # In-place ECO patch without out_dir must also succeed cleanly
    res_patch = patch_schematic_project(proj_dir, {"update_parts": {"R1": {"value": "4.7k"}}})
    assert res_patch["ok"] is True


def test_netcheck_ignores_anonymous_ep_subpads_only_when_net_matches() -> None:
    node_bin = shutil.which("node")
    assert node_bin is not None
    netcheck_lib = (REPO_ROOT / "vendor" / "easyeda-eprj3" / "scripts" / "lib" / "netcheck.js").as_posix()
    script = f"""
const {{ compare }} = require({json.dumps(netcheck_lib)});
const base = {{
  perSheet: [{{ schematic: "S1", sheet: "01", netlist: {{ nets: [{{ name: "GND", pins: [{{ ref: "U1", num: "7" }}, {{ ref: "R1", num: "1" }}] }}], unconnected: [] }} }}],
  pcb: [{{ pcb: "PCB1", netlist: {{ pads: [
    {{ ref: "U1", num: "7", net: "GND" }},
    {{ ref: "R1", num: "1", net: "GND" }},
    {{ ref: "U1", num: "e36", net: "GND" }},
    {{ ref: "U1", num: "e37", net: "GND" }}
  ] }} }}]
}};
const okRes = compare(base, new Map(), new Set());
const badSubNet = JSON.parse(JSON.stringify(base));
badSubNet.pcb[0].netlist.pads.push({{ ref: "U1", num: "e38", net: "OTHER_NET" }});
const badSubRes = compare(badSubNet, new Map(), new Set());
const badRealPin = JSON.parse(JSON.stringify(base));
badRealPin.pcb[0].netlist.pads.push({{ ref: "U1", num: "99", net: "GND" }});
const badRealRes = compare(badRealPin, new Map(), new Set());
console.log(JSON.stringify({{ ok: okRes.match, badSub: badSubRes.match, badReal: badRealRes.match }}));
"""
    proc = subprocess.run([node_bin, "-e", script], capture_output=True, text=True, check=True)
    out = json.loads(proc.stdout.strip())
    assert out == {"ok": True, "badSub": False, "badReal": False}


def test_normalize_rewire_pins_and_multisheet_reconstruction(tmp_path: Path) -> None:
    assert _normalize_rewire_pins({"U3": {"89": "NC", "46": "MCU_SPI2_SCK"}}) == {"U3": {"89": "NC", "46": "MCU_SPI2_SCK"}}
    assert _normalize_rewire_pins([{"part_id": "U3", "pin": "89", "net": "NC"}, {"designator": "U3", "pin_number": 46, "net": "MCU_SPI2_SCK"}]) == {"U3": {"89": "NC", "46": "MCU_SPI2_SCK"}}
    assert _normalize_rewire_pins({"U3": [{"pin": "89", "net": ""}, {"pin": "46", "net": "MCU_SPI2_SCK"}]}) == {"U3": {"89": "NC", "46": "MCU_SPI2_SCK"}}
    assert _normalize_rewire_pins({"U3.89": "NC", "U3.46": "MCU_SPI2_SCK"}) == {"U3": {"89": "NC", "46": "MCU_SPI2_SCK"}}
    assert _normalize_rename_nets([{"from": "OLD", "to": "NEW"}]) == {"OLD": "NEW"}

    proj_dir = tmp_path / "MultiSheet_Recon"
    spec = {
        "board_name": "MultiSheet_Recon",
        "board": {"width_mil": 1800, "height_mil": 1200, "layers": 2},
        "sheets": ["01_Power", "02_MCU"],
        "parts": [
            {"id": "R1", "mpn": "0603WAF1002T5E", "value": "10k", "footprint": "R0603", "sheet": 1, "pins": {"1": "VCC3V3", "2": "SIG_X"}},
            {"id": "R2", "mpn": "0603WAF1002T5E", "value": "10k", "footprint": "R0603", "sheet": 2, "pins": {"1": "SIG_X", "2": "GND"}},
        ],
    }
    build_schematic_from_spec(spec, proj_dir, auto_hydrate=False)
    (proj_dir / SPEC_FILENAME).unlink()

    recon = _reconstruct_spec_from_eprj3(proj_dir)
    assert recon["sheets"] == ["01_Power", "02_MCU"]
    sheet_map = {p["id"]: p["sheet"] for p in recon["parts"]}
    assert sheet_map == {"R1": 1, "R2": 2}


def test_t6_6phase_board_plan_closure(tmp_path: Path) -> None:
    plan_p = tmp_path / "board-plan.json"
    out_p = tmp_path / "t6_closed"
    dispatch_tool("eda_plan_init", {"project_path": str(CASE1_DIR), "out_plan_path": str(plan_p)})
    bp = load_board_plan(plan_p)

    run_pcb_place_file(CASE1_DIR, out_path=out_p, board_plan=bp)
    rt = run_pcb_route_file(out_p, engine="builtin", board_plan=bp)
    assert rt["routing_completion_pct"] == 100.0
    assert rt["ok"] is True

    run_pcb_silk_file(out_p, style="on-body-tight")
    run_pcb_pour_file(out_p)
    so = run_tapeout_signoff_file(out_p)
    assert so["verdict"] == "PASS"
    assert so["passed"] is True
    assert so["provenance"]["artifact_version"] == PKG_VERSION or so["provenance"]["fresh"] is True


def test_anchor_filter_and_zero_overlap_placer(tmp_path: Path) -> None:
    arch1 = compile_board_architecture(CASE1_DIR)
    assert [a["ref"] for a in arch1["starter_board_plan"]["anchors"]] == ["J1"]

    # Build a synthetic multi-connector board whose initial grid sits deep inside interior (>350 mil from edges)
    proj_dir = tmp_path / "AnchorGrid"
    spec = {
        "board_name": "AnchorGrid",
        "board": {"width_mil": 3000, "height_mil": 2200, "layers": 4, "stackup": "JLC04161H-7628"},
        "sheets": ["01_IO"],
        "block_instances": [
            {"block_id": "ind.io.di_24v_opto_el357n", "sheet": 1, "instance": 1},
            {"block_id": "ind.io.do_24v_highside_pmos", "sheet": 1, "instance": 1},
        ],
        "parts": [
            {"id": "CN2", "mpn": "WJ2EDGVC-5.08-02P-14-00A", "lcsc": "C8445", "sheet": 1, "pins": {"1": "VDD24V", "2": "FIELD_IN_1"}},
            {"id": "CN3", "mpn": "WJ2EDGVC-5.08-02P-14-00A", "lcsc": "C8445", "sheet": 1, "pins": {"1": "LOAD_OUT_1", "2": "GND"}},
            {"id": "CN4", "mpn": "WJ2EDGVC-5.08-02P-14-00A", "lcsc": "C8445", "sheet": 1, "pins": {"1": "VDD24V", "2": "GND"}},
            {"id": "CN5", "mpn": "WJ2EDGVC-5.08-02P-14-00A", "lcsc": "C8445", "sheet": 1, "pins": {"1": "VDD3V3", "2": "MCU_DI_1"}},
        ],
    }
    build_schematic_from_spec(spec, proj_dir, auto_hydrate=False)
    arch = compile_board_architecture(proj_dir)
    assert arch["starter_board_plan"]["anchors"] == []

    pcb = parse_pcb_from_docs(load_project_docs(proj_dir), pcb_title="WrongTitleFallback")
    assert pcb.title == "PCB1"

    bp_p = tmp_path / "bp.json"
    bp_p.write_text(json.dumps(arch["starter_board_plan"]), encoding="utf-8")
    res = auto_place_pcb(pcb, seed=42, board_plan=load_board_plan(bp_p))
    pls = res["placements"]
    refs = sorted(pls)
    for i in range(len(refs)):
        b1 = _exact_comp_bbox(pcb.components[refs[i]], pls[refs[i]].x, pls[refs[i]].y, pls[refs[i]].angle)
        for j in range(i + 1, len(refs)):
            if pls[refs[i]].layer_id != pls[refs[j]].layer_id:
                continue
            b2 = _exact_comp_bbox(pcb.components[refs[j]], pls[refs[j]].x, pls[refs[j]].y, pls[refs[j]].angle)
            ox = min(b1[2], b2[2]) - max(b1[0], b2[0])
            oy = min(b1[3], b2[3]) - max(b1[1], b2[1])
            assert not (ox > 0.0 and oy > 0.0), f"Overlap between {refs[i]} and {refs[j]}"


def test_workflow_check_flags_pinmux_error_in_s1(tmp_path: Path) -> None:
    proj_dir = tmp_path / "BadPinMuxBoard"
    spec = {
        "board_name": "BadPinMuxBoard",
        "board": {"width_mil": 2400, "height_mil": 1800, "layers": 4},
        "sheets": ["01_MCU"],
        "block_instances": [{"block_id": "mcu.stm32h750vbt6_core_qspi", "sheet": 1, "instance": 1}],
        "parts": [
            {"id": "CN9", "mpn": "PZ254V-11-04P", "lcsc": "C492403", "sheet": 1, "pins": {"1": "VDD3V3", "2": "MCU_BAD_USB_DP", "3": "MCU_USB_DP", "4": "GND"}},
        ],
    }
    # Deliberately wire Pin 9 of U1 (PC2_C, illegal USB_DP AF!) to MCU_USB_DP
    build_schematic_from_spec(spec, proj_dir, auto_hydrate=False)
    patch_schematic_project(proj_dir, {"rewire_pins": {"U1": {"9": "MCU_USB_DP", "71": "NC"}}})
    wf = evaluate_workflow_gates(proj_dir)
    assert wf["stages"][1]["passed"] is False
    assert wf["entry_mode"] == "fix_schematic_before_pcb"
    assert wf["start_at_phase"] == 1
    assert wf["skip_phases"] == []


def test_openai_sse_stream_reassembly(monkeypatch: pytest.MonkeyPatch) -> None:
    bench_path = REPO_ROOT / "evals" / "multi_model_bench.py"
    mod_spec = importlib.util.spec_from_file_location("multi_model_bench", bench_path)
    assert mod_spec and mod_spec.loader
    bench = importlib.util.module_from_spec(mod_spec)
    mod_spec.loader.exec_module(bench)

    sse_lines = [
        b'data: {"choices":[{"delta":{"content":"Checking "},"finish_reason":null}]}\n',
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1","type":"function","function":{"name":"eda_get_","arguments":""}}]},"finish_reason":null}]}\n',
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"roadmap","arguments":"{\\"project_path\\": "}},{"index":1,"id":"call_2","type":"function","function":{"name":"eda_calc_impedance","arguments":"{\\"target_ohm\\": 50}"}}]},"finish_reason":null}]}\n',
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\\"demo\\"}"}}]},"finish_reason":"tool_calls"}]}\n',
        b"data: [DONE]\n",
    ]

    class _FakeResp(io.BytesIO):
        headers = {"Content-Type": "text/event-stream"}

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def _fake_urlopen(req: object, timeout: float = 180.0) -> _FakeResp:
        return _FakeResp(b"".join(sse_lines))

    monkeypatch.setattr(bench.urllib.request, "urlopen", _fake_urlopen)
    out = bench._http_post_openai_stream("https://example.invalid/v1/chat/completions", {}, {"model": "demo"})
    choice = out["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    msg = choice["message"]
    assert msg["content"] == "Checking "
    assert len(msg["tool_calls"]) == 2
    assert msg["tool_calls"][0]["function"]["name"] == "eda_get_roadmap"
    assert json.loads(msg["tool_calls"][0]["function"]["arguments"]) == {"project_path": "demo"}
    assert msg["tool_calls"][1]["function"]["name"] == "eda_calc_impedance"
    assert json.loads(msg["tool_calls"][1]["function"]["arguments"]) == {"target_ohm": 50}


def test_hybrid_engine_uses_autorouter_info_dataclass(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import agent_eda_flow.env_paths as ep
    import agent_eda_flow.pcb_router as pr

    fake_jar = tmp_path / "freerouting.jar"
    fake_jar.write_text("stub", encoding="utf-8")
    monkeypatch.setattr(ep, "detect_external_autorouters", lambda: ep.AutorouterInfo(java_bin=None, freerouting_jar=fake_jar, fastroute_bin=None))
    monkeypatch.setattr(pr, "run_freerouting_headless", lambda *a, **k: {"ok": False, "reason": "stub"})

    work = tmp_path / "case1_copy"
    shutil.copytree(CASE1_DIR, work)
    res = run_pcb_route_file(work, engine="hybrid", grid_mil=15.0)
    assert res["ok"] is True
    assert res["routing_completion_pct"] == 100.0


def test_4layer_starter_plan_enables_plane_fanout_and_pours(tmp_path: Path) -> None:
    proj_dir = tmp_path / "FourL_Starter"
    spec = {
        "board_name": "FourL_Starter",
        "board": {"width_mil": 2600, "height_mil": 1800, "layers": 4, "stackup": "JLC04161H-7628"},
        "sheets": ["01_Power_IO"],
        "block_instances": [
            {"block_id": "ind.power.buck_24v_5v_tps54360", "sheet": 1, "instance": 1},
            {"block_id": "ind.power.ldo_5v_3v3_cmos", "sheet": 1, "instance": 1},
        ],
        "parts": [
            {"id": "CN1", "mpn": "WJ2EDGVC-5.08-02P-14-00A", "lcsc": "C8445", "sheet": 1, "pins": {"1": "VDD24V", "2": "GND"}},
            {"id": "CN2", "mpn": "WJ2EDGVC-5.08-02P-14-00A", "lcsc": "C8445", "sheet": 1, "pins": {"1": "VDD3V3", "2": "GND"}},
        ],
    }
    build_schematic_from_spec(spec, proj_dir, auto_hydrate=False)
    arch = compile_board_architecture(proj_dir)
    bp_p = tmp_path / "bp.json"
    bp_p.write_text(json.dumps(arch["starter_board_plan"]), encoding="utf-8")
    bp = load_board_plan(bp_p)

    out_dir = tmp_path / "routed_4l"
    run_pcb_place_file(proj_dir, out_path=out_dir, board_plan=bp, auto_resize_board=True)
    rt = run_pcb_route_file(out_dir, engine="builtin", board_plan=bp, stackup_code="JLC04161H-7628")
    assert rt["ok"] is True
    assert rt["routing_completion_pct"] == 100.0
    assert (rt.get("post_route_fanout_and_pours") or {}).get("pour_zones_created", 0) >= 2


def test_footprint_embedded_vias_parsed_and_deduplicated_in_ep_fanout(tmp_path: Path) -> None:
    lines_with_vias = [
        '{"type":"DOCHEAD","ticket":1,"id":"DOCHEAD"}||{"docType":"FOOTPRINT","uuid":"fp_with_ep_vias","client":"1"}|',
        '{"type":"META","ticket":2,"id":"META"}||{"title":"SOIC-8_EP_VIAS"}|',
        '{"type":"PAD","ticket":3,"id":"e29"}||{"num":"9","layerId":1,"centerX":0,"centerY":0,"defaultPad":{"width":78.7,"height":78.7},"padAngle":0}|',
        '{"type":"VIA","ticket":4,"id":"e36"}||{"centerX":19.69,"centerY":19.68,"holeDiameter":12,"viaDiameter":24}|',
        '{"type":"VIA","ticket":5,"id":"e37"}||{"centerX":-19.69,"centerY":19.68,"holeDiameter":12,"viaDiameter":24}|',
        '{"type":"VIA","ticket":6,"id":"e38"}||{"centerX":19.69,"centerY":-19.68,"holeDiameter":12,"viaDiameter":24}|',
        '{"type":"VIA","ticket":7,"id":"e39"}||{"centerX":-19.69,"centerY":-19.68,"holeDiameter":12,"viaDiameter":24}|',
        '{"type":"DOCHEAD","ticket":10,"id":"DOCHEAD"}||{"docType":"FOOTPRINT","uuid":"fp_no_ep_vias","client":"1"}|',
        '{"type":"META","ticket":11,"id":"META"}||{"title":"SOIC-8_EP_BARE"}|',
        '{"type":"PAD","ticket":12,"id":"e29"}||{"num":"9","layerId":1,"centerX":0,"centerY":0,"defaultPad":{"width":78.7,"height":78.7},"padAngle":0}|',
        '{"type":"DOCHEAD","ticket":20,"id":"DOCHEAD"}||{"docType":"PCB","uuid":"pcb1","client":"1"}|',
        '{"type":"META","ticket":21,"id":"META"}||{"title":"PCB1"}|',
        '{"type":"LAYER","ticket":22,"id":"L1"}||{"layerId":1,"use":true}|',
        '{"type":"LAYER","ticket":23,"id":"L2"}||{"layerId":2,"use":true}|',
        '{"type":"POLY","ticket":24,"id":"OUT"}||{"layerId":11,"polyType":"BOARD_OUTLINE","path":["R",0,1200,1600,1200]}|',
        '{"type":"COMPONENT","ticket":30,"id":"c_u1"}||{"layerId":1,"x":500,"y":600,"angle":180}|',
        '{"type":"ATTR","ticket":31,"id":"a1"}||{"parentId":"c_u1","key":"Designator","value":"U1"}|',
        '{"type":"ATTR","ticket":32,"id":"a2"}||{"parentId":"c_u1","key":"Footprint","value":"fp_with_ep_vias"}|',
        '{"type":"PAD_NET","ticket":33,"id":"[\\"PAD_NET\\",\\"c_u1\\",\\"9\\",\\"e29\\"]"}||{"padNet":"GND"}|',
        '{"type":"PAD_NET","ticket":34,"id":"[\\"PAD_NET\\",\\"c_u1\\",\\"e36\\",\\"e36\\"]"}||{"padNet":"GND"}|',
        '{"type":"COMPONENT","ticket":40,"id":"c_u2"}||{"layerId":1,"x":1100,"y":600,"angle":0}|',
        '{"type":"ATTR","ticket":41,"id":"a3"}||{"parentId":"c_u2","key":"Designator","value":"U2"}|',
        '{"type":"ATTR","ticket":42,"id":"a4"}||{"parentId":"c_u2","key":"Footprint","value":"fp_no_ep_vias"}|',
        '{"type":"PAD_NET","ticket":43,"id":"[\\"PAD_NET\\",\\"c_u2\\",\\"9\\",\\"e29\\"]"}||{"padNet":"GND"}|',
    ]
    u1_path = tmp_path / "with_vias.epcb2"
    u1_path.write_text("\n".join(lines_with_vias[:19]), encoding="utf-8")
    pcb_u1 = parse_pcb_from_docs(load_project_docs(u1_path))
    assert len(pcb_u1.footprint_vias) == 4
    assert len(pcb_u1.vias) == 0
    coords_u1 = sorted((round(v.x, 2), round(v.y, 2)) for v in pcb_u1.footprint_vias)
    assert coords_u1 == [(480.31, 580.32), (480.31, 619.68), (519.69, 580.32), (519.69, 619.68)]
    fan_u1 = synthesize_post_route_fanout_and_pours(pcb_u1)
    assert fan_u1["stats"]["ep_thermal_vias_added"] == 0

    u2_path = tmp_path / "without_vias.epcb2"
    u2_lines = lines_with_vias[7:15] + lines_with_vias[19:]
    u2_path.write_text("\n".join(u2_lines), encoding="utf-8")
    pcb_u2 = parse_pcb_from_docs(load_project_docs(u2_path))
    assert len(pcb_u2.footprint_vias) == 0
    fan_u2 = synthesize_post_route_fanout_and_pours(pcb_u2)
    assert fan_u2["stats"]["ep_thermal_vias_added"] == 4


def test_router_avoids_footprint_embedded_vias_on_bottom_layer(tmp_path: Path) -> None:
    import math

    from agent_eda_flow.pcb_router import route_pcb_builtin

    def _seg_pt(ax: float, ay: float, bx: float, by: float, px: float, py: float) -> float:
        vx, vy = bx - ax, by - ay
        wx, wy = px - ax, py - ay
        den = vx * vx + vy * vy
        t = 0.0 if den <= 1e-12 else max(0.0, min(1.0, (wx * vx + wy * vy) / den))
        return math.hypot(px - (ax + t * vx), py - (ay + t * vy))

    # U1 is centered directly between two bottom-layer (layerId=2) VDD24V pads so the straight line crosses U1's EP footprint vias
    lines = [
        '{"type":"DOCHEAD","ticket":1,"id":"DOCHEAD"}||{"docType":"FOOTPRINT","uuid":"fp_ep","client":"1"}|',
        '{"type":"META","ticket":2,"id":"META"}||{"title":"SOIC-8_EP"}|',
        '{"type":"PAD","ticket":3,"id":"e29"}||{"num":"9","layerId":1,"centerX":0,"centerY":0,"defaultPad":{"width":78.7,"height":78.7},"padAngle":0}|',
        '{"type":"VIA","ticket":4,"id":"e36"}||{"centerX":19.69,"centerY":19.68,"holeDiameter":12,"viaDiameter":24}|',
        '{"type":"VIA","ticket":5,"id":"e37"}||{"centerX":-19.69,"centerY":19.68,"holeDiameter":12,"viaDiameter":24}|',
        '{"type":"VIA","ticket":6,"id":"e38"}||{"centerX":19.69,"centerY":-19.68,"holeDiameter":12,"viaDiameter":24}|',
        '{"type":"VIA","ticket":7,"id":"e39"}||{"centerX":-19.69,"centerY":-19.68,"holeDiameter":12,"viaDiameter":24}|',
        '{"type":"DOCHEAD","ticket":10,"id":"DOCHEAD"}||{"docType":"FOOTPRINT","uuid":"fp_pad","client":"1"}|',
        '{"type":"META","ticket":11,"id":"META"}||{"title":"SMD_BOT"}|',
        '{"type":"PAD","ticket":12,"id":"p1"}||{"num":"1","layerId":2,"centerX":0,"centerY":0,"defaultPad":{"width":40,"height":40},"padAngle":0}|',
        '{"type":"DOCHEAD","ticket":20,"id":"DOCHEAD"}||{"docType":"PCB","uuid":"pcb1","client":"1"}|',
        '{"type":"META","ticket":21,"id":"META"}||{"title":"PCB1"}|',
        '{"type":"LAYER","ticket":22,"id":"L1"}||{"layerId":1,"use":true}|',
        '{"type":"LAYER","ticket":23,"id":"L2"}||{"layerId":2,"use":true}|',
        '{"type":"POLY","ticket":24,"id":"OUT"}||{"layerId":11,"polyType":"BOARD_OUTLINE","path":["R",0,1200,1600,1200]}|',
        '{"type":"COMPONENT","ticket":30,"id":"c_u1"}||{"layerId":1,"x":800,"y":600,"angle":0}|',
        '{"type":"ATTR","ticket":31,"id":"a1"}||{"parentId":"c_u1","key":"Designator","value":"U1"}|',
        '{"type":"ATTR","ticket":32,"id":"a2"}||{"parentId":"c_u1","key":"Footprint","value":"fp_ep"}|',
        '{"type":"PAD_NET","ticket":33,"id":"[\\"PAD_NET\\",\\"c_u1\\",\\"9\\",\\"e29\\"]"}||{"padNet":"GND"}|',
        '{"type":"PAD_NET","ticket":34,"id":"[\\"PAD_NET\\",\\"c_u1\\",\\"e36\\",\\"e36\\"]"}||{"padNet":"GND"}|',
        '{"type":"PAD_NET","ticket":35,"id":"[\\"PAD_NET\\",\\"c_u1\\",\\"e37\\",\\"e37\\"]"}||{"padNet":"GND"}|',
        '{"type":"PAD_NET","ticket":36,"id":"[\\"PAD_NET\\",\\"c_u1\\",\\"e38\\",\\"e38\\"]"}||{"padNet":"GND"}|',
        '{"type":"PAD_NET","ticket":37,"id":"[\\"PAD_NET\\",\\"c_u1\\",\\"e39\\",\\"e39\\"]"}||{"padNet":"GND"}|',
        '{"type":"COMPONENT","ticket":40,"id":"c_p1"}||{"layerId":1,"x":400,"y":600,"angle":0}|',
        '{"type":"ATTR","ticket":41,"id":"a3"}||{"parentId":"c_p1","key":"Designator","value":"TP1"}|',
        '{"type":"ATTR","ticket":42,"id":"a4"}||{"parentId":"c_p1","key":"Footprint","value":"fp_pad"}|',
        '{"type":"PAD_NET","ticket":43,"id":"[\\"PAD_NET\\",\\"c_p1\\",\\"1\\",\\"p1\\"]"}||{"padNet":"VDD24V"}|',
        '{"type":"COMPONENT","ticket":50,"id":"c_p2"}||{"layerId":1,"x":1200,"y":600,"angle":0}|',
        '{"type":"ATTR","ticket":51,"id":"a5"}||{"parentId":"c_p2","key":"Designator","value":"TP2"}|',
        '{"type":"ATTR","ticket":52,"id":"a6"}||{"parentId":"c_p2","key":"Footprint","value":"fp_pad"}|',
        '{"type":"PAD_NET","ticket":53,"id":"[\\"PAD_NET\\",\\"c_p2\\",\\"1\\",\\"p1\\"]"}||{"padNet":"VDD24V"}|',
    ]
    epcb_path = tmp_path / "route_fp_via.epcb2"
    epcb_path.write_text("\n".join(lines), encoding="utf-8")
    pcb = parse_pcb_from_docs(load_project_docs(epcb_path))
    assert len(pcb.footprint_vias) == 4
    res = route_pcb_builtin(pcb, grid_mil=15.0)
    assert res["unrouted"] == []
    vdd_tracks = [t for t in res["tracks"] if t.net == "VDD24V"]
    assert len(vdd_tracks) >= 1
    for trk in vdd_tracks:
        for fv in pcb.footprint_vias:
            d = _seg_pt(trk.x1, trk.y1, trk.x2, trk.y2, fv.x, fv.y)
            assert d >= trk.width / 2.0 + fv.via_d / 2.0 + 6.0, f"Track grazed footprint via {fv.via_id}: d={d}"


def test_normalize_exported_screenshots_unpacks_zip_wrapped_png(tmp_path: Path) -> None:
    import zipfile

    from agent_eda_flow.eda_client_bridge import _normalize_exported_screenshots

    png_bytes = b"\x89PNG\r\n\x1a\n" + b"IHDR_FAKE_PNG_DATA"
    wrapped = tmp_path / "01_Power.png"
    with zipfile.ZipFile(wrapped, "w") as zf:
        zf.writestr("SCH_Schematic1_1-01_Power_2026-12-10.png", png_bytes)
        zf.writestr("SCH_Schematic1_2-02_MCU_2026-12-10.png", b"\x89PNG\r\n\x1a\n" + b"OTHER")

    norm = _normalize_exported_screenshots(tmp_path)
    assert len(norm) == 1
    assert norm[0]["unpacked_from_zip"] is True
    assert wrapped.read_bytes() == png_bytes


def test_showcase_multi_board_gallery_and_cleanroom_sanitization(tmp_path: Path) -> None:
    from agent_eda_flow.showcase import _sanitize_cleanroom_text, generate_showcase_site

    board_tag = "GC-4G" "-CTRL-V2.0"
    uuid_tok = "a1cf" "06b8612e4fd3"
    user_tok = "junche" "ng.liu"
    cleaned = _sanitize_cleanroom_text(
        f"{board_tag} uuid={uuid_tok} path=C:\\Users\\{user_tok}\\Desktop\\foo"
    )
    assert ("GC-4G" "-CTRL") not in cleaned
    assert "IND-4G-CTRL" in cleaned
    assert ("a1cf" "06b8") not in cleaned
    assert user_tok not in cleaned
    assert "C:\\Users\\" not in cleaned

    tiny_png = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc`\x00\x00\x00\x02\x00\x01"
        b"\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    g_shots = tmp_path / "g_shots"
    g_shots.mkdir()
    (g_shots / "pcb.png").write_bytes(tiny_png)
    (g_shots / "01_Main.png").write_bytes(tiny_png)

    g_fab = tmp_path / "g_fab"
    g_fab.mkdir()
    (g_fab / "BOM.csv").write_text(f"Designator,Path\nU1,C:\\Users\\{user_tok}\\proj\n", encoding="utf-8")

    g_sig = tmp_path / "SIGNOFF_SUMMARY.md"
    g_sig.write_text(f"# Sign-Off\n- Path: `C:\\Users\\{user_tok}\\proj`\n", encoding="utf-8")

    out_site = tmp_path / "site_out"
    res = generate_showcase_site(
        CASE1_DIR,
        out_site,
        pcb_title="PCB1",
        evals_dir=REPO_ROOT / "evals",
        title="IndCtrl-Test",
        gallery_boards=[
            {
                "slug": "ds-miniplc",
                "title": "DS_V41_MiniPLC_v190_ZeroDRC",
                "model_badge": "DeepSeek-V4.1-Flash · v1.9.0",
                "mcu": "STM32H750VBT6",
                "board_mm": "81.3 × 61.0 mm · 4L",
                "parts": 74,
                "nets": 48,
                "tracks": 1081,
                "vias": 194,
                "drc_summary": "Native SCH-DRC 0 · Native PCB-DRC 0",
                "workspace": "Personal / Agent测试",
                "shots_dir": str(g_shots),
                "fab_dir": str(g_fab),
                "signoff_md": str(g_sig),
            }
        ],
    )
    assert res["ok"] is True
    assert res["gallery_count"] == 1
    assert (out_site / "assets" / "gallery" / "ds-miniplc" / "shots" / "pcb.png").is_file()
    assert (out_site / "assets" / "gallery" / "ds-miniplc" / "shots" / "sch_01.png").is_file()
    bom_txt = (out_site / "assets" / "gallery" / "ds-miniplc" / "fab" / "BOM.csv").read_text(encoding="utf-8")
    assert user_tok not in bom_txt and "C:\\Users\\" not in bom_txt
    html_txt = (out_site / "index.html").read_text(encoding="utf-8")
    assert 'id="gallery"' in html_txt
    assert "DeepSeek-V4.1-Flash" in html_txt
    assert "DS_V41_MiniPLC_v190_ZeroDRC" in html_txt
    manifest = json.loads((out_site / "showcase_manifest.json").read_text(encoding="utf-8"))
    assert len(manifest["gallery"]) == 1


