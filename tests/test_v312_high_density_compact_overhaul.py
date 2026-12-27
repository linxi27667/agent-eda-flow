"""Regression suite for v3.12 High-Density Compact Overhaul:
  - Pillar 1: 144-pin 4-sided SYS_LIB symmetric staircase schematic fanout & QFN-16 90-deg padAngle hydration
  - Pillar 2: Dual-side Top/Bottom assembly, THT vs SMD collision, compact packing, and rounded-corner ARC outlines
  - Pillar 3: 6-layer high-density 14/8 mil free vias, L3 inner signal routing + keepouts, DSN class compaction,
              VDD_3V3_DIG L4 selection, AGND-safe plane skip, HV_NET_RE audio false-positive fix
  - Pillar 4: Chunked >1MB `.epro2` cloud publish in `client_project_ops`
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_eda_flow.board_plan import load_board_plan
from agent_eda_flow.eda_client_bridge import (
    client_project_ops,
    convert_resolved_syslib_to_verified_device,
)
from agent_eda_flow.eprj3_bridge import run_eprj3_script
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    parse_container_text,
    parse_pcb_from_docs,
    point_in_polygon,
    rounded_rect_polygon,
)
from agent_eda_flow.pcb_writer import PcbPatch, apply_patch_to_container_text
from agent_eda_flow.sch_topology_layout import route_datasheet_schematic_wires


def _make_6l_pcb(
    *,
    bw: float = 2400.0,
    bh: float = 1600.0,
    corner_r: float = 157.5,
) -> ParsedPcb:
    outline = rounded_rect_polygon(0.0, 0.0, bw, bh, corner_r)
    u1_pads = [
        PcbPad("1", "p1", "VDD_3V3_DIG", 1, 1100.0, 820.0, 14.0, 48.0),
        PcbPad("2", "p2", "GND", 1, 1120.0, 820.0, 14.0, 48.0),
        PcbPad("3", "p3", "SIG_A", 1, 1140.0, 820.0, 14.0, 48.0),
        PcbPad("4", "p4", "SIG_B", 1, 1160.0, 820.0, 14.0, 48.0),
        PcbPad("5", "p5", "AGND", 1, 1180.0, 820.0, 14.0, 48.0),
        PcbPad("6", "p6", "AUD_OUT_L_INM", 1, 1200.0, 820.0, 14.0, 48.0),
        PcbPad("7", "p7", "VDD_3V3_DIG", 1, 1220.0, 820.0, 14.0, 48.0),
        PcbPad("8", "p8", "GND", 1, 1240.0, 820.0, 14.0, 48.0),
    ]
    u2_pads = [
        PcbPad("1", "p1", "VDD_3V3_DIG", 1, 1600.0, 820.0, 14.0, 48.0),
        PcbPad("2", "p2", "GND", 1, 1620.0, 820.0, 14.0, 48.0),
        PcbPad("3", "p3", "SIG_A", 1, 1640.0, 820.0, 14.0, 48.0),
        PcbPad("4", "p4", "SIG_B", 1, 1660.0, 820.0, 14.0, 48.0),
        PcbPad("5", "p5", "AGND", 1, 1680.0, 820.0, 14.0, 48.0),
        PcbPad("6", "p6", "AUD_OUT_L_INM", 1, 1700.0, 820.0, 14.0, 48.0),
    ]
    c1_pads = [
        PcbPad("1", "p1", "VDD_3V3_DIG", 1, 1100.0, 620.0, 22.0, 24.0),
        PcbPad("2", "p2", "GND", 1, 1140.0, 620.0, 22.0, 24.0),
    ]
    c2_pads = [
        PcbPad("1", "p1", "VDD_3V3_DIG", 2, 1110.0, 820.0, 22.0, 24.0),
        PcbPad("2", "p2", "GND", 2, 1150.0, 820.0, 22.0, 24.0),
    ]
    j1_pads = [
        PcbPad("1", "p1", "VBUS_5V", 12, 220.0, 800.0, 60.0, 60.0, hole_d=36.0),
        PcbPad("2", "p2", "GND", 12, 320.0, 800.0, 60.0, 60.0, hole_d=36.0),
    ]
    comps = {
        "U1": PcbComponent(
            comp_id="c1", designator="U1", layer_id=1, x=1170.0, y=820.0, angle=0.0,
            footprint_name="LQFP-144", mpn="STM32H743", lcsc="C114408", value="STM32H743",
            pads=u1_pads, bbox=(1080.0, 770.0, 1260.0, 870.0),
        ),
        "U2": PcbComponent(
            comp_id="c2", designator="U2", layer_id=1, x=1650.0, y=820.0, angle=0.0,
            footprint_name="HTQFP-64", mpn="PCM3168A", lcsc="C529289", value="PCM3168A",
            pads=u2_pads, bbox=(1580.0, 770.0, 1720.0, 870.0),
        ),
        "C1": PcbComponent(
            comp_id="c3", designator="C1", layer_id=1, x=1120.0, y=620.0, angle=0.0,
            footprint_name="C0402", mpn="100nF", lcsc="C1525", value="100nF",
            pads=c1_pads, bbox=(1085.0, 600.0, 1155.0, 640.0),
        ),
        "C2": PcbComponent(
            comp_id="c4", designator="C2", layer_id=2, x=1130.0, y=820.0, angle=0.0,
            footprint_name="C0402", mpn="100nF", lcsc="C1525", value="100nF",
            pads=c2_pads, bbox=(1095.0, 800.0, 1165.0, 840.0),
        ),
        "J1": PcbComponent(
            comp_id="c5", designator="J1", layer_id=1, x=270.0, y=800.0, angle=0.0,
            footprint_name="HDR-TH_2P", mpn="HDR-2P", lcsc="", value="HDR-2P",
            pads=j1_pads, bbox=(180.0, 750.0, 360.0, 850.0),
        ),
    }
    layers = {lid: {"layerId": lid, "use": True} for lid in (1, 2, 15, 16, 17, 18)}
    nets = {"VDD_3V3_DIG", "VBUS_5V", "GND", "AGND", "SIG_A", "SIG_B", "AUD_OUT_L_INM"}
    return ParsedPcb(
        uuid="pcb_6l_test",
        title="PCB1",
        board_outline=outline,
        board_bbox=(0.0, 0.0, bw, bh),
        layers=layers,
        nets=nets,
        components=comps,
        cutouts=[],
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )


def test_p1_dense_144pin_4sided_syslib_schematic_staircase():
    """A 144-pin 4-sided live SYS_LIB symbol (36 vertical pins Top + 36 Bottom at 10-mil pitch)
    must route with 0 collisions and 100% pin coverage (never raising `no collision-free port`)."""
    pins: list[dict] = []
    pnum = 1
    # Left 36 pins (x=-225, y=+175..-175)
    for k in range(36):
        y = 175.0 - k * 10.0
        net = "VDD_3V3_DIG" if k in (5, 18) else ("GND" if k in (6, 19) else f"SIG_L{k}")
        pins.append({"num": str(pnum), "name": f"PL{k}", "net": net, "sheetAt": [500.0 - 225.0, 500.0 + y], "rotation": 180})
        pnum += 1
    # Bottom 36 pins (y=-225, x=-175..+175)
    for k in range(36):
        x = -175.0 + k * 10.0
        net = "VDD_3V3_DIG" if k in (4, 15, 28) else ("GND" if k in (5, 16, 29) else f"SIG_B{k}")
        pins.append({"num": str(pnum), "name": f"PB{k}", "net": net, "sheetAt": [500.0 + x, 500.0 - 225.0], "rotation": 270})
        pnum += 1
    # Right 36 pins (x=+225, y=-175..+175)
    for k in range(36):
        y = -175.0 + k * 10.0
        net = "VDD_3V3_DIG" if k in (7, 22) else ("GND" if k in (8, 23) else f"SIG_R{k}")
        pins.append({"num": str(pnum), "name": f"PR{k}", "net": net, "sheetAt": [500.0 + 225.0, 500.0 + y], "rotation": 0})
        pnum += 1
    # Top 36 pins (y=+225, x=+175..-175)
    for k in range(36):
        x = 175.0 - k * 10.0
        net = "VDD_3V3_DIG" if k in (3, 17, 30) else ("GND" if k in (4, 18) else f"SIG_T{k}")
        pins.append({"num": str(pnum), "name": f"PT{k}", "net": net, "sheetAt": [500.0 + x, 500.0 + 225.0], "rotation": 90})
        pnum += 1

    geom_parts = [{
        "ref": "U1",
        "sheet": 1,
        "place": [500.0, 500.0, 0],
        "bbox": {"x1": -215.0, "y1": -215.0, "x2": 215.0, "y2": 215.0},
        "pins": pins,
    }]
    norm_blocks = [{"title": "MCU Core", "sheet": 1, "parts": ["U1"]}]
    wires, flags, ports, frames, stats = route_datasheet_schematic_wires(
        geom_parts,
        norm_blocks,
        {"VDD_3V3_DIG": "up", "GND": "down"},
        is_power_up_fn=lambda n: n == "VDD_3V3_DIG",
        is_gnd_down_fn=lambda n: n == "GND",
        link_all_islands=True,
        compact_frames=True,
    )
    assert len(wires) >= 144
    assert len(ports) >= 120
    assert len(flags) >= 4
    assert "1" in frames
    # All top/bottom staircase signals should sit strictly outside the IC body Y range
    top_ports = [p for p in ports if p["net"].startswith("SIG_T")]
    bot_ports = [p for p in ports if p["net"].startswith("SIG_B")]
    assert len(top_ports) == 31
    assert len(bot_ports) == 30
    assert all(p["at"][1] >= 735.0 for p in top_ports)
    assert all(p["at"][1] <= 265.0 for p in bot_ports)
    assert stats["shared_rail_comb_buses"] >= 4


def test_p1_hydrated_qfn16_pad_rotation_preserved():
    """Hydrating a SYS_LIB QFN-16 whose left/right pads have rotation=90 must swap width/height so pads never overlap."""
    raw = {
        "name": "TPA6132A2RTER",
        "supplierId": "C69901",
        "designator": "U?",
        "symbol": {
            "pins": [{"pinNumber": str(i), "pinName": f"P{i}", "side": "left"} for i in range(1, 5)],
        },
        "footprint": {
            "pads": [
                {"padNumber": "1", "x": -59.055, "y": 29.495, "rotation": 90, "width": 11.024, "height": 31.496},
                {"padNumber": "2", "x": -59.055, "y": 9.795, "rotation": 90, "width": 11.024, "height": 31.496},
                {"padNumber": "3", "x": -59.055, "y": -9.805, "rotation": 90, "width": 11.024, "height": 31.496},
                {"padNumber": "4", "x": -59.055, "y": -29.505, "rotation": 90, "width": 11.024, "height": 31.496},
            ],
        },
    }
    dev = convert_resolved_syslib_to_verified_device(raw)
    assert dev is not None
    # Pads must now be horizontal (width=31.496, height=11.024) with positive vertical gap (~8.67 mil)
    p1, p2 = dev["pads"][0], dev["pads"][1]
    assert p1[3] == pytest.approx(31.496, abs=0.01)
    assert p1[4] == pytest.approx(11.024, abs=0.01)
    gap_y = abs(p1[2] - p2[2]) - 0.5 * (p1[4] + p2[4])
    assert gap_y > 8.0


def test_p2_drc_js_allows_dual_side_smd_and_rounded_arc_outline(tmp_path: Path):
    """Node `drc.js` must allow back-to-back Top+Bottom SMD components, decode ARC rounded outlines, and pass 6L 14/8 mil vias."""
    from agent_eda_flow.pcb_writer import PlacementUpdate, ViaSpec
    from agent_eda_flow.sch_builder import build_schematic_from_spec

    spec = {
        "board_name": "DualSideRounded6L",
        "board": {"width": 1600, "height": 1200, "layers": 6},
        "sheets": ["Main"],
        "blocks": [{"title": "Dual-Side Bypass", "sheet": 1, "parts": ["R1", "R2"]}],
        "parts": [
            {"id": "R1", "symbol": "RES", "footprint": "R0402", "value": "10k", "pins": {"1": "VCC", "2": "GND"}},
            {"id": "R2", "symbol": "RES", "footprint": "R0402", "value": "10k", "pins": {"1": "VCC", "2": "GND"}},
        ],
    }
    pdir = tmp_path / "proj"
    res = build_schematic_from_spec(spec, pdir, use_client_lib=False, auto_hydrate=False)
    assert res["ok"], res

    # Move R2 directly onto Bottom layer at EXACT same (800, 600) beneath Top R1, add R=150 mil rounded ARC outline,
    # and add a 6-layer JLCPCB-free 14/8 mil via!
    pcb_file = pdir / "pcb" / "PCB1.epcb2"
    patched = apply_patch_to_container_text(
        pcb_file.read_text(encoding="utf-8"),
        PcbPatch(
            placements={
                "R1": PlacementUpdate(800.0, 600.0, 0.0, layer_id=1),
                "R2": PlacementUpdate(800.0, 600.0, 0.0, layer_id=2),
            },
            vias=[ViaSpec(net="GND", x=600.0, y=600.0, via_d=14.0, hole_d=8.0)],
            board_corner_radius_mil=150.0,
        ),
    )
    pcb_file.write_text(patched, encoding="utf-8")
    drc = run_eprj3_script("drc", ["--dir", str(pdir), "--placed-only", "--json"])
    assert drc["ok"], drc
    data = drc["data"]
    assert data["errors"] == 0, data["findings"]
    assert not any(f["code"] in {"D005", "D008", "D013", "D014", "D015", "D016"} for f in data["findings"])


def test_p4_chunked_publish_handles_large_epro2_payload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """`client_project_ops('publish')` must automatically stream >650KB base64 `.epro2` payloads via `import-epro2-chunk`."""
    pdir = tmp_path / "big_board"
    pdir.mkdir()
    (pdir / "big_board.eprj3").write_text("{}", encoding="utf-8")
    big_b64 = "A" * 1_450_000  # Exceeds 1 MB IPC CODE_TOO_LARGE limit!
    calls: list[dict] = []

    monkeypatch.setattr("agent_eda_flow.eda_client_bridge._find_lceda_cli_bin", lambda: "lceda-pro")
    monkeypatch.setattr("agent_eda_flow.eda_client_bridge._ensure_lceda_server_connected", lambda _b: {"ok": True, "session_id": "ws1"})
    monkeypatch.setattr("agent_eda_flow.eda_client_bridge._run_lceda_cli", lambda _b, _a, **_kw: {"ok": True, "value": {"sessionId": "src1"}})
    monkeypatch.setattr("agent_eda_flow.eda_client_bridge._close_lceda_session", lambda _b, _s: None)
    monkeypatch.setattr("agent_eda_flow.quality_gate.audit_project_quality", lambda _p: None)

    def _fake_invoke(_b: str, _sid: str, payload: dict, **_kw):
        calls.append(payload)
        act = payload["action"]
        if act == "export-epro2":
            return {"ok": True, "name": "big_board.epro2", "size": 1_087_500, "base64": big_b64}
        if act == "import-epro2-chunk":
            assert len(payload["chunk"]) <= 450_000
            return {"ok": True, "index": payload["index"], "total": payload["total"]}
        if act == "import-epro2":
            assert "base64" not in payload
            assert payload.get("transferId")
            return {"ok": True, "project_uuid": "uuid_big_ok", "verified_in_workspace_tree": True}
        raise AssertionError(f"Unexpected action: {act}")

    monkeypatch.setattr("agent_eda_flow.eda_client_bridge._invoke_project_ops_in_session", _fake_invoke)
    res = client_project_ops("publish", project_path=pdir, name="Big6L", team="Personal", folder="Agent测试")
    assert res["ok"] is True
    assert res["project_uuid"] == "uuid_big_ok"
    chunk_calls = [c for c in calls if c["action"] == "import-epro2-chunk"]
    assert len(chunk_calls) == 4
    assert "".join(c["chunk"] for c in chunk_calls) == big_b64


def test_v313_industrial_patterns_switch_matrix_pot_array_key_strip_and_bento_tiling(tmp_path: Path):
    """Verify v3.13 industrial-grade schematic patterns (switch_matrix, pot_fader_array, key_strip, keep_intact, Full-Canvas Bento Tiling)."""
    from agent_eda_flow.carbon_decomposer import decompose_carbon_subblocks
    from agent_eda_flow.sch_builder import build_schematic_from_spec
    from agent_eda_flow.sch_patterns import pattern_block_layout

    # 1. Switch Matrix 2x2 with anti-ghosting diodes & row pullups builds cleanly with 100/100 lint & 0 ERC
    spec = {
        "board_name": "IndustrialPatternSmoke",
        "preset": "carbon-auto",
        "schematic_only": True,
        "sheets": ["PadMatrix", "FadersAndKeys"],
        "blocks": [
            {
                "sheet": 1,
                "title": "2x2 Pad Matrix",
                "keep_intact": True,
                "parts": ["R1", "R2", "SW1", "D1", "SW2", "D2", "SW3", "D3", "SW4", "D4"],
            },
            {
                "sheet": 2,
                "title": "Transport Keys",
                "keep_intact": True,
                "parts": ["SW5", "R3", "SW6", "R4"],
            },
        ],
        "parts": [
            {"id": "R1", "sheet": 1, "mpn": "0402WGF1002TCE", "lcsc": "C25744", "footprint": "0402", "value": "10k", "pins": {"1": "VDD_3V3", "2": "KEY_ROW0"}},
            {"id": "R2", "sheet": 1, "mpn": "0402WGF1002TCE", "lcsc": "C25744", "footprint": "0402", "value": "10k", "pins": {"1": "VDD_3V3", "2": "KEY_ROW1"}},
            {"id": "SW1", "sheet": 1, "mpn": "TACT", "lcsc": "C49234124", "value": "PAD1", "pins": {"1": "KEY_ROW0", "2": "M00"}},
            {"id": "D1", "sheet": 1, "mpn": "1N4148WS", "lcsc": "C2128", "value": "1N4148", "pins": {"1": "KEY_COL0", "2": "M00"}},
            {"id": "SW2", "sheet": 1, "mpn": "TACT", "lcsc": "C49234124", "value": "PAD2", "pins": {"1": "KEY_ROW0", "2": "M01"}},
            {"id": "D2", "sheet": 1, "mpn": "1N4148WS", "lcsc": "C2128", "value": "1N4148", "pins": {"1": "KEY_COL1", "2": "M01"}},
            {"id": "SW3", "sheet": 1, "mpn": "TACT", "lcsc": "C49234124", "value": "PAD3", "pins": {"1": "KEY_ROW1", "2": "M10"}},
            {"id": "D3", "sheet": 1, "mpn": "1N4148WS", "lcsc": "C2128", "value": "1N4148", "pins": {"1": "KEY_COL0", "2": "M10"}},
            {"id": "SW4", "sheet": 1, "mpn": "TACT", "lcsc": "C49234124", "value": "PAD4", "pins": {"1": "KEY_ROW1", "2": "M11"}},
            {"id": "D4", "sheet": 1, "mpn": "1N4148WS", "lcsc": "C2128", "value": "1N4148", "pins": {"1": "KEY_COL1", "2": "M11"}},
            {"id": "SW5", "sheet": 2, "mpn": "TACT", "lcsc": "C49234124", "value": "PLAY", "pins": {"1": "BTN_PLAY", "2": "GND"}},
            {"id": "R3", "sheet": 2, "mpn": "0402WGF1002TCE", "lcsc": "C25744", "footprint": "0402", "value": "10k", "pins": {"1": "VDD_3V3", "2": "BTN_PLAY"}},
            {"id": "SW6", "sheet": 2, "mpn": "TACT", "lcsc": "C49234124", "value": "STOP", "pins": {"1": "BTN_STOP", "2": "GND"}},
            {"id": "R4", "sheet": 2, "mpn": "0402WGF1002TCE", "lcsc": "C25744", "footprint": "0402", "value": "10k", "pins": {"1": "VDD_3V3", "2": "BTN_STOP"}},
        ],
    }
    res = build_schematic_from_spec(spec, tmp_path / "pat_smoke", use_client_lib=False, auto_hydrate=False)
    assert res["ok"], res
    assert res["summary"]["lint_score"] == 100
    assert res["summary"]["erc_errors"] == 0
    assert res["canvas_audit"]["passed"] is True

    # 2. keep_intact prevents decomposer from shredding intentional cohesive blocks
    subs = decompose_carbon_subblocks(
        [{"id": f"U{i}", "pins": {str(k): f"N{k}" for k in range(1, 25)}} for i in range(1, 2)]
        + [{"id": "R9", "pins": {"1": "N1", "2": "GND"}}],
        [{"sheet": 1, "title": "IntactModule", "parts": ["U1", "R9"], "keep_intact": True}],
    )
    assert len(subs) == 1 and subs[0]["title"] == "IntactModule"

    # 3. pattern_block_layout detects pot_fader_array cleanly
    pot_parts = {
        f"R{i}": {"ref_prefix": "R", "pins": {"1": "AGND", "2": f"FADER_{i}", "3": "VDDA_3V3"}}
        for i in range(1, 5)
    }
    pot_hit = pattern_block_layout(pot_parts)
    assert pot_hit is not None and pot_hit[1]["kind"] == "pot_fader_array"


def test_v314_carbon_a4_solid_grid_and_horizontal_topologies(tmp_path: Path):
    """Verify v3.14 Carbon-A4 pure-A4 solid-line Bento grid and new horizontal topologies."""
    import re

    from agent_eda_flow.carbon_topologies import carbon_block_layout
    from agent_eda_flow.sch_builder import build_schematic_from_spec
    from agent_eda_flow.sch_patterns import pattern_block_layout

    # 1. `preset: "carbon-a4"` builds a pure A4 sheet with crisp #000000 SHORT_DASH dashed borders (10-mil gutter),
    # 100/100 lint & 0 warnings; `preset: "a4-solid"` remains available for opt-in SOLID shared borders.
    spec = {
        "board_name": "CarbonA4Smoke",
        "preset": "carbon-a4",
        "schematic_only": True,
        "sheets": ["AnalogPowerAndFilter"],
        "blocks": [
            {
                "sheet": 1,
                "title": "5V模拟电源滤波 (LC Pi)",
                "keep_intact": True,
                "parts": ["C0", "L1", "C1", "C2", "R1", "TP1"],
            },
            {
                "sheet": 1,
                "title": "模拟走带按键条",
                "keep_intact": True,
                "parts": ["SW1", "R2", "SW2", "R3"],
            },
        ],
        "parts": [
            {"id": "C0", "sheet": 1, "mpn": "CL05B104KO5NNNC", "lcsc": "C1525", "footprint": "0402", "value": "100nF", "pins": {"1": "VBUS_5V", "2": "GND"}},
            {"id": "L1", "sheet": 1, "mpn": "MMZ1608Y102B", "lcsc": "C1002", "footprint": "0603", "value": "1k@100MHz", "pins": {"1": "VBUS_5V", "2": "AVDD_5V"}},
            {"id": "C1", "sheet": 1, "mpn": "CL05A106MQ5NUNC", "lcsc": "C15525", "footprint": "0402", "value": "10uF", "pins": {"1": "AVDD_5V", "2": "AGND"}},
            {"id": "C2", "sheet": 1, "mpn": "CL05B104KO5NNNC", "lcsc": "C1525", "footprint": "0402", "value": "100nF", "pins": {"1": "AVDD_5V", "2": "AGND"}},
            {"id": "R1", "sheet": 1, "mpn": "0402WGF0000TCE", "lcsc": "C17168", "footprint": "0402", "value": "0R", "pins": {"1": "GND", "2": "AGND"}},
            {
                "id": "TP1", "sheet": 1, "mpn": "TP_1MM", "value": "TP_AVDD5V", "dnp": True,
                "pin_defs": {"1": "TP"},
                "footprint": {"name": "TP_1MM", "pads": [["1", 0, 0, 40, 40]], "outline": [-25, -25, 25, 25]},
                "pins": {"1": "AVDD_5V"},
            },
            {"id": "SW1", "sheet": 1, "mpn": "TACT", "lcsc": "C49234124", "value": "PLAY", "pins": {"1": "BTN_PLAY", "2": "GND"}},
            {"id": "R2", "sheet": 1, "mpn": "0402WGF1002TCE", "lcsc": "C25744", "footprint": "0402", "value": "10k", "pins": {"1": "VDD_3V3", "2": "BTN_PLAY"}},
            {"id": "SW2", "sheet": 1, "mpn": "TACT", "lcsc": "C49234124", "value": "STOP", "pins": {"1": "BTN_STOP", "2": "GND"}},
            {"id": "R3", "sheet": 1, "mpn": "0402WGF1002TCE", "lcsc": "C25744", "footprint": "0402", "value": "10k", "pins": {"1": "VDD_3V3", "2": "BTN_STOP"}},
        ],
    }
    pdir = tmp_path / "carbon_a4"
    res = build_schematic_from_spec(spec, pdir, use_client_lib=False, auto_hydrate=False)
    assert res["ok"], res
    assert res["summary"]["lint_score"] == 100
    assert res["summary"]["erc_errors"] == 0
    assert (res.get("lint_layout") or {}).get("warnings", 0) == 0
    assert res["canvas_audit"]["passed"] is True

    sch_files = list((pdir / "sch" / "Schematic1").glob("*.esch2"))
    assert len(sch_files) == 1
    sch_txt = sch_files[0].read_text(encoding="utf-8")
    assert re.search(r'"Page Size":"A4"', sch_txt)
    assert '"strokeColor":"#000000"' in sch_txt
    assert '"strokeStyle":"SHORT_DASH"' in sch_txt
    # Verify adjacent dashed module frames keep a clean >=10-mil gutter (no double-struck overlapping dashes)
    from agent_eda_flow.sch_engine import load_project_docs, parse_schematics_from_docs

    dashed_rects = [
        r
        for r in parse_schematics_from_docs(load_project_docs(pdir))[0].rects
        if r.x2 <= 1195.0 and r.stroke_style == "SHORT_DASH"
    ]
    assert len(dashed_rects) == 2
    r0, r1 = dashed_rects[0], dashed_rects[1]
    gap_x = max(r0.x1 - r1.x2, r1.x1 - r0.x2)
    gap_y = max(r0.y1 - r1.y2, r1.y1 - r0.y2)
    assert max(gap_x, gap_y) >= 10.0, f"Dashed frames overlap/touch: {dashed_rects}"

    # Explicit opt-in `preset: "a4-solid"` keeps thin #333333 SOLID shared borders unlocked
    solid_spec = {**spec, "board_name": "CarbonA4SolidOptIn", "preset": "a4-solid"}
    solid_dir = tmp_path / "carbon_a4_solid"
    solid_res = build_schematic_from_spec(solid_spec, solid_dir, use_client_lib=False, auto_hydrate=False)
    assert solid_res["ok"], solid_res
    solid_txt = next((solid_dir / "sch" / "Schematic1").glob("*.esch2")).read_text(encoding="utf-8")
    assert '"strokeColor":"#333333"' in solid_txt
    assert '"strokeStyle":"SOLID"' in solid_txt

    # 2. SYNC Buck with LED17 indicator must NOT miscount LED17 as a 2nd inductor
    buck_parts = {
        "U2": {"ref_prefix": "U", "mpn": "SY8089AAAC", "value": "SY8089", "pins": {"1": "EN_3V3", "2": "GND", "3": "SW_3V3", "4": "VBUS_5V", "5": "FB_3V3"}},
        "L1": {"ref_prefix": "L", "mpn": "NR4018T2R2M", "value": "2.2uH", "pins": {"1": "SW_3V3", "2": "VDD_3V3"}},
        "R5": {"ref_prefix": "R", "mpn": "0402", "value": "100k", "pins": {"1": "VBUS_5V", "2": "EN_3V3"}},
        "C3": {"ref_prefix": "C", "mpn": "0402", "value": "10uF", "pins": {"1": "VBUS_5V", "2": "GND"}},
        "R6": {"ref_prefix": "R", "mpn": "0402", "value": "45.3k", "pins": {"1": "VDD_3V3", "2": "FB_3V3"}},
        "R7": {"ref_prefix": "R", "mpn": "0402", "value": "10k", "pins": {"1": "FB_3V3", "2": "GND"}},
        "C5": {"ref_prefix": "C", "mpn": "0402", "value": "22uF", "pins": {"1": "VDD_3V3", "2": "GND"}},
        "R8": {"ref_prefix": "R", "mpn": "0402", "value": "1k", "pins": {"1": "VDD_3V3", "2": "LED_PWR_A"}},
        "LED17": {"ref_prefix": "LED", "mpn": "0603G", "value": "GREEN", "pins": {"1": "GND", "2": "LED_PWR_A"}},
        "TP11": {"ref_prefix": "TP", "mpn": "TP", "value": "TP_3V3", "pins": {"1": "VDD_3V3", "2": "GND"}},
    }
    buck_hit = carbon_block_layout(buck_parts)
    assert buck_hit is not None and buck_hit[1]["kind"] == "sync_buck"

    # 3. Dual Op-Amp stereo unity buffer & analog mux & LC Pi filter detectors
    opamp_parts = {
        "U7": {"ref_prefix": "U", "mpn": "OPA1678IDR", "value": "OPA1678", "pins": {
            "1": "L_OUT", "2": "L_OUT", "3": "L_BIAS", "4": "AGND",
            "5": "R_BIAS", "6": "R_OUT", "7": "R_OUT", "8": "AVDD_5V",
        }},
        "C10": {"ref_prefix": "C", "mpn": "0402", "value": "100nF", "pins": {"1": "AVDD_5V", "2": "AGND"}},
        "R10": {"ref_prefix": "R", "mpn": "0402", "value": "10k", "pins": {"1": "LINE_L", "2": "L_AC"}},
        "C11": {"ref_prefix": "C", "mpn": "0603", "value": "10uF", "pins": {"1": "L_AC", "2": "L_BIAS"}},
        "R11": {"ref_prefix": "R", "mpn": "0402", "value": "47k", "pins": {"1": "L_BIAS", "2": "VCOM"}},
        "R15": {"ref_prefix": "R", "mpn": "0402", "value": "10k", "pins": {"1": "LINE_R", "2": "R_AC"}},
        "C12": {"ref_prefix": "C", "mpn": "0603", "value": "10uF", "pins": {"1": "R_AC", "2": "R_BIAS"}},
        "R12": {"ref_prefix": "R", "mpn": "0402", "value": "47k", "pins": {"1": "R_BIAS", "2": "VCOM"}},
        "R13": {"ref_prefix": "R", "mpn": "0402", "value": "470R", "pins": {"1": "L_OUT", "2": "ADC_L"}},
        "C13": {"ref_prefix": "C", "mpn": "0402", "value": "1nF", "pins": {"1": "ADC_L", "2": "AGND"}},
        "R14": {"ref_prefix": "R", "mpn": "0402", "value": "470R", "pins": {"1": "R_OUT", "2": "ADC_R"}},
        "C14": {"ref_prefix": "C", "mpn": "0402", "value": "1nF", "pins": {"1": "ADC_R", "2": "AGND"}},
    }
    op_hit = pattern_block_layout(opamp_parts)
    assert op_hit is not None and op_hit[1]["kind"] == "dual_opamp_buffer"

    mux_parts = {
        "U11": {"ref_prefix": "U", "mpn": "CD74HC4051M", "value": "4051", "pins": {
            "1": "F4", "2": "F6", "3": "MUX_COM", "4": "F7", "5": "F5", "6": "MUX_EN",
            "7": "AGND", "8": "AGND", "9": "S2", "10": "S1", "11": "S0",
            "12": "F3", "13": "F0", "14": "F1", "15": "F2", "16": "VDDA_3V3",
        }},
        "C108": {"ref_prefix": "C", "mpn": "0402", "value": "100nF", "pins": {"1": "VDDA_3V3", "2": "AGND"}},
        "R61": {"ref_prefix": "R", "mpn": "0402", "value": "10k", "pins": {"1": "MUX_EN", "2": "AGND"}},
        "R62": {"ref_prefix": "R", "mpn": "0402", "value": "1k", "pins": {"1": "MUX_COM", "2": "ADC_MUX"}},
        "C109": {"ref_prefix": "C", "mpn": "0402", "value": "10nF", "pins": {"1": "ADC_MUX", "2": "AGND"}},
    }
    mux_hit = pattern_block_layout(mux_parts)
    assert mux_hit is not None and mux_hit[1]["kind"] == "analog_mux"


def test_v314_agent_freedom_0402_autobind_custom_block_layout_polygon_and_fast_zip(tmp_path: Path):
    """Verify v3.14 full agent freedom:
    - 0402 JLCPCB Basic auto-binding without specifying `lcsc` (6L auto-defaults to 0402)
    - Per-block custom `layout` ([x, y, rot]) + `auto_decompose: False` + automatic orthogonal wiring
    - Arbitrary custom L-shape polygon PCB outline (`board_outline_mm`) end-to-end
    - Single-shot `_schematics_bundle.zip` extraction in `_normalize_exported_screenshots`
    """
    import zipfile

    from agent_eda_flow.eda_client_bridge import _normalize_exported_screenshots
    from agent_eda_flow.sch_builder import build_schematic_from_spec

    # 1. 0402 auto-bind (no lcsc supplied!) + per-block custom layout + auto_decompose=False
    spec = {
        "board_name": "AgentFreedomSmoke",
        "preset": "carbon-a4",
        "auto_decompose": False,
        "schematic_only": True,
        "board": {"layers": 6},
        "sheets": ["CustomCircuit"],
        "blocks": [
            {
                "sheet": 1,
                "title": "Agent Custom Layout Block",
                "parts": ["C0", "R1", "R2", "C1"],
                "layout": {"C0": [-80, 60, 270], "R1": [0, 60, 270], "R2": [0, -20, 270], "C1": [80, -20, 270]},
            },
        ],
        "parts": [
            {"id": "C0", "sheet": 1, "value": "100nF", "pins": {"1": "VDD_3V3", "2": "GND"}},
            {"id": "R1", "sheet": 1, "value": "10k", "pins": {"1": "VDD_3V3", "2": "SENSE_MID"}},
            {"id": "R2", "sheet": 1, "value": "10k", "pins": {"1": "SENSE_MID", "2": "GND"}},
            {"id": "C1", "sheet": 1, "value": "100nF", "pins": {"1": "SENSE_MID", "2": "GND"}},
        ],
    }
    pdir = tmp_path / "freedom_sch"
    res = build_schematic_from_spec(spec, pdir, use_client_lib=False, auto_hydrate=False)
    assert res["ok"], res
    assert res["summary"]["lint_score"] == 100
    assert res["summary"]["erc_errors"] == 0
    saved_spec = json.loads((pdir / "agent_sch_spec.json").read_text(encoding="utf-8"))
    lcsc_by_id = {p["id"]: p["lcsc"] for p in saved_spec["parts"]}
    assert lcsc_by_id["R1"] == "C25744"
    assert lcsc_by_id["C1"] == "C1525"

    # 2. Arbitrary custom L-shape polygon PCB outline (`board_outline_mm`) through board_plan + pcb_writer + parser
    l_shape_mm = [[0, 0], [60, 0], [60, 25], [35, 25], [35, 45], [0, 45]]
    plan_file = tmp_path / "lshape_plan.json"
    plan_file.write_text(
        json.dumps(
            {
                "schema": "agent-eda-flow/board-plan/v1",
                "stackup": "JLC06161H-3313",
                "board_outline_mm": l_shape_mm,
                "fabrication": {
                    "min_track_mil": 4.5,
                    "copper_clearance_mil": 4.5,
                    "edge_clearance_mil": 15.0,
                    "min_drill_mil": 8.0,
                    "min_hole_gap_mil": 10.0,
                    "min_annular_ring_mil": 3.0,
                    "source": {"url": "https://jlcpcb.com/capabilities/pcb-capabilities", "section": "6L", "basis": "JLCPCB 6L"},
                },
            }
        ),
        encoding="utf-8",
    )
    bp = load_board_plan(plan_file)
    assert len(bp.board_outline_mil) == 6

    def _row(kind: str, id_: str, body: dict) -> str:
        return json.dumps({"type": kind, "id": id_, "ticket": 1}) + "||" + json.dumps(body) + "|\n"

    pcb_txt = (
        _row("DOCHEAD", "", {"docType": "PCB", "uuid": "p_poly"})
        + _row("LAYER", "l1", {"layerId": 1, "use": True})
        + _row("LAYER", "l2", {"layerId": 2, "use": True})
        + _row("POLY", "o1", {"layerId": 11, "polyType": "BOARD_OUTLINE", "path": ["R", 0, 1000, 1000, 1000, 0, 0]})
    )
    patched_poly = apply_patch_to_container_text(pcb_txt, PcbPatch(board_outline_polygon=list(bp.board_outline_mil)))
    parsed_poly = parse_pcb_from_docs(parse_container_text(patched_poly))
    assert len(parsed_poly.board_outline) >= 6
    assert point_in_polygon(500.0, 500.0, parsed_poly.board_outline)  # inside lower-left
    assert not point_in_polygon(2000.0, 1500.0, parsed_poly.board_outline)  # outside L-notch!

    # 3. Single-shot `_schematics_bundle.zip` extraction unpacks all sheet PNGs cleanly and deletes temp zip
    sdir = tmp_path / "shots"
    sdir.mkdir()
    fake_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    with zipfile.ZipFile(sdir / "_schematics_bundle.zip", "w") as zf:
        zf.writestr("SCH_Schematic1_1-01_Power_2026-12-18.png", fake_png)
        zf.writestr("SCH_Schematic1_2-02_MCU_2026-12-18.png", fake_png)
    norm = _normalize_exported_screenshots(sdir)
    assert len(norm) == 2
    assert not (sdir / "_schematics_bundle.zip").exists()
    assert (sdir / "01_Power.png").read_bytes() == fake_png
    assert (sdir / "02_MCU.png").read_bytes() == fake_png


def test_v315_tp_rot0_usblc6_bridge_decoupled_vbus_and_flag_audit(tmp_path: Path):
    """Verify v3.15 polish: rot=0 TP headers, continuous USBLC6 bridges, decoupled VBUS/Dual-ESD patterns, and G_SCH9 flag collision audit."""
    from agent_eda_flow.carbon_topologies import carbon_block_layout
    from agent_eda_flow.sch_builder import build_schematic_from_spec
    from agent_eda_flow.sch_engine import audit_schematic_canvas
    from agent_eda_flow.sch_patterns import (
        detect_dual_esd,
        detect_lc_pi_filter,
        detect_vbus_protection,
        wire_usblc6_bridge,
    )

    # 1. LC Pi filter keeps 2-pin TP header strictly at rot=0 (pins facing LEFT, zero body piercing)
    lc_parts = {
        "L3": {"ref_prefix": "L", "mpn": "BLM18PG121SN1D", "value": "120R", "pins": {"1": "VBUS_5V", "2": "AVCC_5V"}},
        "C13": {"ref_prefix": "C", "mpn": "C", "value": "22uF", "pins": {"1": "AVCC_5V", "2": "AGND"}},
        "R9": {"ref_prefix": "R", "mpn": "R", "value": "0R", "pins": {"1": "AGND", "2": "GND"}},
        "TP18": {"ref_prefix": "TP", "mpn": "PZ254V-11-02P", "value": "TP", "pins": {"1": "AGND", "2": "AGND"}},
    }
    hit_lc = detect_lc_pi_filter(lc_parts)
    assert hit_lc is not None
    assert hit_lc[0]["TP18"][2] == 0

    # 2. LDO & Sync-Buck keep 2-pin output TP headers strictly at rot=0
    ldo_parts = {
        "U3": {"ref_prefix": "U", "mpn": "ME6217C33M5G", "value": "ME6217", "pins": {"1": "VBUS_5V", "2": "AGND", "3": "VBUS_5V", "4": "NC", "5": "VDDA_3V3"}},
        "C9": {"ref_prefix": "C", "mpn": "C", "value": "10uF", "pins": {"1": "VBUS_5V", "2": "AGND"}},
        "C11": {"ref_prefix": "C", "mpn": "C", "value": "10uF", "pins": {"1": "VDDA_3V3", "2": "AGND"}},
        "TP12": {"ref_prefix": "TP", "mpn": "PZ254V-11-02P", "value": "TP", "pins": {"1": "VDDA_3V3", "2": "AGND"}},
    }
    hit_ldo = carbon_block_layout(ldo_parts)
    assert hit_ldo is not None and hit_ldo[1]["kind"] == "ldo"
    assert hit_ldo[0]["TP12"][2] == 0

    # 3. Decoupled VBUS protection + sense divider pattern (zero components under GND)
    vbus_parts = {
        "F1": {"ref_prefix": "F", "mpn": "BSMD1206-200-9V", "value": "2A", "pins": {"1": "VBUS_RAW", "2": "VBUS_5V"}},
        "D1": {"ref_prefix": "D", "mpn": "SMF5.0A", "value": "SMF5.0A", "pins": {"1": "VBUS_5V", "2": "GND"}},
        "C1": {"ref_prefix": "C", "mpn": "C", "value": "22uF", "pins": {"1": "VBUS_5V", "2": "GND"}},
        "C2": {"ref_prefix": "C", "mpn": "C", "value": "100nF", "pins": {"1": "VBUS_5V", "2": "GND"}},
        "R3": {"ref_prefix": "R", "mpn": "R", "value": "10k", "pins": {"1": "VBUS_5V", "2": "USB_VBUS_SNS"}},
        "R4": {"ref_prefix": "R", "mpn": "R", "value": "10k", "pins": {"1": "USB_VBUS_SNS", "2": "GND"}},
    }
    hit_vb = detect_vbus_protection(vbus_parts)
    assert hit_vb is not None and hit_vb[1]["kind"] == "vbus_protection"
    assert hit_vb[1]["vs_div"] == ("R3", "R4", "USB_VBUS_SNS")

    # 4. Standalone dual USBLC6 ESD array + continuous over-top / under-bottom bridge (0 duplicate islands!)
    esd_parts = {
        "D2": {"ref_prefix": "D", "mpn": "USBLC6-2SC6", "value": "USBLC6-2SC6", "pins": {"1": "USB_DP", "2": "GND", "3": "USB_DM", "4": "USB_DM", "5": "VBUS_5V", "6": "USB_DP"}},
        "D26": {"ref_prefix": "D", "mpn": "USBLC6-2SC6", "value": "USBLC6-2SC6", "pins": {"1": "USB_CC1", "2": "GND", "3": "USB_CC2", "4": "USB_CC2", "5": "VBUS_5V", "6": "USB_CC1"}},
    }
    hit_esd = detect_dual_esd(esd_parts)
    assert hit_esd is not None and abs(hit_esd[0]["D2"][1] - hit_esd[0]["D26"][1]) >= 150.0
    pts_esd = {
        "D2": {
            "1": {"x": 55.0, "y": 110.0, "cx": 100.0, "cy": 100.0, "net": "USB_DP"},
            "2": {"x": 55.0, "y": 100.0, "cx": 100.0, "cy": 100.0, "net": "GND"},
            "3": {"x": 55.0, "y": 90.0, "cx": 100.0, "cy": 100.0, "net": "USB_DM"},
            "4": {"x": 145.0, "y": 90.0, "cx": 100.0, "cy": 100.0, "net": "USB_DM"},
            "5": {"x": 145.0, "y": 100.0, "cx": 100.0, "cy": 100.0, "net": "VBUS_5V"},
            "6": {"x": 145.0, "y": 110.0, "cx": 100.0, "cy": 100.0, "net": "USB_DP"},
        }
    }
    w_esd, f_esd = [], []
    wire_usblc6_bridge("D2", pts_esd, w_esd, f_esd)
    bridged_nets = {net for net, _pts in w_esd}
    assert {"USB_DP", "USB_DM", "GND", "VBUS_5V"} <= bridged_nets
    assert len(f_esd) == 2

    # 5. End-to-end build with Chinese sheet name reports `total_flag_collisions == 0` in `audit_schematic_canvas`
    spec = {
        "board_name": "V315CleanPower",
        "preset": "carbon-a4",
        "board": {"width": 1600, "height": 1200, "layers": 4},
        "sheets": ["01_电源保护与检压"],
        "blocks": [{"sheet": 1, "title": "VBUS过流保护与检压", "parts": ["C0", "F1", "D1", "C1", "C2", "R3", "R4"], "keep_intact": True}],
        "parts": [
            {"id": "C0", "symbol": "CAP", "footprint": "C0402", "value": "100nF", "pins": {"1": "VBUS_RAW", "2": "GND"}},
            {"id": "F1", "symbol": "RES", "footprint": "R1206", "value": "2A", "mpn": "BSMD1206-200-9V", "lcsc": "C883186", "pins": {"1": "VBUS_RAW", "2": "VBUS_5V"}},
            {"id": "D1", "symbol": "DIODE", "footprint": "SOD-123", "value": "SMF5.0A", "mpn": "SMF5.0A", "lcsc": "C502300", "pins": {"1": "VBUS_5V", "2": "GND"}},
            {"id": "C1", "symbol": "CAP", "footprint": "C0805", "value": "22uF", "pins": {"1": "VBUS_5V", "2": "GND"}},
            {"id": "C2", "symbol": "CAP", "footprint": "C0402", "value": "100nF", "pins": {"1": "VBUS_5V", "2": "GND"}},
            {"id": "R3", "symbol": "RES", "footprint": "R0402", "value": "10k", "pins": {"1": "VBUS_5V", "2": "USB_VBUS_SNS"}},
            {"id": "R4", "symbol": "RES", "footprint": "R0402", "value": "10k", "pins": {"1": "USB_VBUS_SNS", "2": "GND"}},
        ],
    }
    pdir = tmp_path / "v315_proj"
    res = build_schematic_from_spec(spec, pdir, use_client_lib=False, auto_hydrate=False)
    assert res["ok"], res
    assert res["schematic_delivery_ready"] is True
    audit = audit_schematic_canvas(pdir, strict_opc=True, strict_visual=True)
    assert audit["passed"] is True
    assert audit["delivery_ready"] is True
    assert audit["summary"]["total_flag_collisions"] == 0
    assert audit["sheets"][0]["sheet"] == "01_电源保护与检压"

    # 6. Negative test: injecting a colliding GND flag must fail `strict_visual` AND block `client_project_ops('publish')`!
    import shutil
    bad_dir = tmp_path / "v315_bad_flag"
    shutil.copytree(pdir, bad_dir)
    esch_file = next((bad_dir / "sch").rglob("*.esch2"))
    esch_txt = esch_file.read_text(encoding="utf-8")
    # Duplicate the first GND power symbol record 5 mil away so two flags pile right on top of each other
    lines = esch_txt.splitlines()
    injected = False
    for idx_l, ln in enumerate(lines):
        if '"type":"COMPONENT"' in ln and '"DeviceName":null' in ln:
            # Find a power/gnd component in the sheet
            head_s, _, rest = ln.partition("||")
            head = json.loads(head_s)
            body_s = rest.rstrip("|")
            body = json.loads(body_s)
            cid = head["id"]
            has_gnn = any(f'"parentId":"{cid}"' in other and '"key":"Global Net Name"' in other and 'GND' in other for other in lines)
            if has_gnn:
                dup_id = "e_dup_gnd_collision"
                dup_head = dict(head, id=dup_id, ticket=999901)
                dup_body = dict(body, x=float(body["x"]) + 5.0)
                lines.insert(idx_l + 1, json.dumps(dup_head, separators=(",", ":")) + "||" + json.dumps(dup_body, separators=(",", ":")) + "|")
                lines.insert(
                    idx_l + 2,
                    json.dumps({"type": "ATTR", "id": "e_dup_gnd_attr", "ticket": 999902}, separators=(",", ":"))
                    + "||"
                    + json.dumps({"parentId": dup_id, "key": "Global Net Name", "value": "GND", "valueVisible": False}, separators=(",", ":"))
                    + "|",
                )
                injected = True
                break
    assert injected, "Expected a GND flag component in generated .esch2"
    esch_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    bad_audit = audit_schematic_canvas(bad_dir, strict_opc=True, strict_visual=True)
    assert bad_audit["passed"] is False
    assert bad_audit["delivery_ready"] is False
    assert bad_audit["summary"]["total_flag_collisions"] >= 1
    assert any(e["gate"] == "G_SCH9_FLAG_COLLISION" for e in bad_audit["errors"])

    pub_blocked = client_project_ops("publish", project_path=bad_dir, name="BlockedBadSch", team="Personal")
    assert pub_blocked["ok"] is False
    assert pub_blocked["stage"] == "schematic-perfection-gate"
