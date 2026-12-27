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

from agent_eda_flow.mcu_pinmux_validator import validate_mcu_and_board_pinmux
from agent_eda_flow.sch_builder import (
    SPEC_FILENAME,
    _normalize_rename_nets,
    _normalize_rewire_pins,
    _reconstruct_spec_from_eprj3,
    build_schematic_from_spec,
    patch_schematic_project,
)
from agent_eda_flow.workflow_compiler import evaluate_workflow_gates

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
