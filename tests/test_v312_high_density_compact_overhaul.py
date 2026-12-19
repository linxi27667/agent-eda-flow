"""Regression suite for v3.12 High-Density Compact Overhaul:
  - Pillar 1: 144-pin 4-sided SYS_LIB symmetric staircase schematic fanout & QFN-16 90-deg padAngle hydration
  - Pillar 2: Dual-side Top/Bottom assembly, THT vs SMD collision, compact packing, and rounded-corner ARC outlines
  - Pillar 3: 6-layer high-density 14/8 mil free vias, L3 inner signal routing + keepouts, DSN class compaction,
              VDD_3V3_DIG L4 selection, AGND-safe plane skip, HV_NET_RE audio false-positive fix
  - Pillar 4: Chunked >1MB `.epro2` cloud publish in `client_project_ops`
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from agent_eda_flow.board_plan import load_board_plan
from agent_eda_flow.candidate_optimizer import describe_pcb_geometry
from agent_eda_flow.eda_client_bridge import (
    client_project_ops,
    convert_resolved_syslib_to_verified_device,
)
from agent_eda_flow.eprj3_bridge import run_eprj3_script
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbRegion,
    inset_board_polygon,
    inspect_path_geometry,
    parse_container_text,
    parse_path_points,
    parse_pcb_from_docs,
    point_in_polygon,
    rounded_rect_polygon,
)
from agent_eda_flow.pcb_audit import is_hv_net_name
from agent_eda_flow.pcb_placer import auto_place_pcb
from agent_eda_flow.pcb_router import synthesize_post_route_fanout_and_pours
from agent_eda_flow.pcb_writer import PcbPatch, apply_patch_to_container_text
from agent_eda_flow.sch_topology_layout import route_datasheet_schematic_wires
from agent_eda_flow.specctra_dsn import (
    export_pcb_to_dsn,
    parse_ses_routes,
    select_poured_gnd_nets,
    select_primary_4l_power_net,
)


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


def test_p2_rounded_arc_outline_and_dual_side_board_plan(tmp_path: Path):
    """BoardPlan + eprj3_parser + pcb_writer + candidate_optimizer must natively support rounded ARC outlines & dual-side anchors."""
    # 1. ARC outline parsed cleanly without unsupported token flag; POUR ARC still flagged!
    arc_path = [
        150.0, 0.0, "L", 2250.0, 0.0,
        "ARC", 90, 2400.0, 150.0, "L", 2400.0, 1450.0,
        "ARC", 90, 2250.0, 1600.0, "L", 150.0, 1600.0,
        "ARC", 90, 0.0, 1450.0, "L", 0.0, 150.0,
        "ARC", 90, 150.0, 0.0,
    ]
    rc_out, utoks_out = inspect_path_geometry(arc_path, allow_arc=True)
    assert rc_out == 1 and utoks_out == ()
    _, utoks_pour = inspect_path_geometry(arc_path, allow_arc=False)
    assert "UNSUPPORTED_TOKEN:ARC" in utoks_pour

    pts = parse_path_points(arc_path)
    assert len(pts) > 12
    assert not point_in_polygon(10.0, 10.0, pts)  # outside the R=150 bottom-left corner fillet!
    assert point_in_polygon(1200.0, 800.0, pts)

    # 2. pcb_writer round-trip with board_corner_radius_mil produces clean ARC outline with 0 unsupported items
    def row(kind: str, id_: str, body: dict) -> str:
        return json.dumps({"type": kind, "id": id_, "ticket": 1}) + "||" + json.dumps(body) + "|\n"

    pcb_txt = (
        row("DOCHEAD", "", {"docType": "PCB", "uuid": "p1"})
        + row("LAYER", "l1", {"layerId": 1, "use": True})
        + row("LAYER", "l2", {"layerId": 2, "use": True})
        + row("POLY", "outline1", {"layerId": 11, "polyType": "BOARD_OUTLINE", "path": ["R", 0, 1600, 2400, 1600, 0, 0]})
    )
    patched = apply_patch_to_container_text(pcb_txt, PcbPatch(board_corner_radius_mil=157.5))
    parsed_round = parse_pcb_from_docs(parse_container_text(patched))
    assert parsed_round.board_outline_unsupported == ()
    assert len(parsed_round.board_outline) > 12
    geom = describe_pcb_geometry(parsed_round)
    assert not any(it["code"] == "GEOMETRY_UNSUPPORTED_OUTLINE" for it in geom["unsupported_items"])

    # 3. BoardPlan accepts dual-side bottom anchor, cross-layer L1<->L2 proximity, and corner_radius_mm
    pcb = _make_6l_pcb(corner_r=157.5)
    plan_file = tmp_path / "plan6l.json"
    plan_file.write_text(
        json.dumps(
            {
                "schema": "agent-eda-flow/board-plan/v1",
                "stackup": "JLC06161H-3313",
                "corner_radius_mm": 4.0,
                "fabrication": {
                    "min_track_mil": 4.5,
                    "copper_clearance_mil": 4.5,
                    "edge_clearance_mil": 15.0,
                    "min_drill_mil": 8.0,
                    "min_hole_gap_mil": 10.0,
                    "min_annular_ring_mil": 3.0,
                    "source": {"url": "https://jlcpcb.com/capabilities/pcb-capabilities", "section": "6L", "basis": "JLCPCB 6L free"},
                },
                "anchors": [
                    {"ref": "U1", "x": 1170, "y": 820, "angle": 0, "side": "top"},
                    {"ref": "C2", "x": 1130, "y": 820, "angle": 0, "side": "bottom"},
                ],
                "proximity": [
                    {
                        "moving": "C2.1",
                        "reference": "U1.1",
                        "max_distance_mil": 120.0,
                        "source": {"url": "https://www.st.com/en/microcontrollers-microprocessors/stm32h743zi.html", "section": "Decoupling", "basis": "Bottom-side bypass directly under MCU VDD pin"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    bp = load_board_plan(plan_file)
    assert bp.corner_radius_mil == pytest.approx(4.0 / 0.0254, abs=0.1)
    assert bp.anchors[1].layer_id == 2
    bp.validate_board(pcb)  # Must pass cleanly with rounded outline + Top/Bottom parts + L1<->L2 proximity!

    # 4. auto_place_pcb preserves Bottom-side anchor directly under Top IC without pushing it away
    res = auto_place_pcb(pcb, board_plan=bp, compact=True, dual_side=True, corner_radius_mil=bp.corner_radius_mil)
    assert res["placements"]["U1"].layer_id == 1
    assert res["placements"]["C2"].layer_id == 2
    assert math.hypot(res["placements"]["C2"].x - 1130.0, res["placements"]["C2"].y - 820.0) < 0.1
    assert res["placements"]["C2"].silk_mirror is True


def test_p3_hv_regex_6l_dsn_vias_classes_keepouts_and_pours(tmp_path: Path):
    """Verify HV_NET_RE audio fix, 6L 14/8 mil vias, L3 keepouts & routing, grouped DSN classes, VDD_3V3_DIG L4, AGND-safe skip & rounded pours."""
    # 1. HV_NET_RE must NOT false-trigger audio left/right input nets, while keeping real AC/MAINS HV detection!
    assert is_hv_net_name("AUD_OUT_L_INM") is False
    assert is_hv_net_name("AUD_OUT_L_INP") is False
    assert is_hv_net_name("AUD_L_IN") is False
    assert is_hv_net_name("LINE_L_IN") is False
    assert is_hv_net_name("HP_L_IN") is False
    assert is_hv_net_name("AC_L_IN") is True
    assert is_hv_net_name("220V_L_IN") is True
    assert is_hv_net_name("MAINS_N_IN") is True
    assert is_hv_net_name("L_IN") is True
    assert is_hv_net_name("N_IN") is True

    # 2. Primary power rail picks VDD_3V3_DIG over VBUS_5V; AGND is NOT silently dropped when GND exists
    pcb = _make_6l_pcb(corner_r=157.5)
    pcb.regions.append(
        PcbRegion(
            region_id="reg_l3",
            layer_id=16,
            prohibit_types=("TRACK", "COPPER"),
            bbox=(900.0, 900.0, 1020.0, 1020.0),
            polygon=[(900.0, 900.0), (1020.0, 900.0), (1020.0, 1020.0), (900.0, 1020.0)],
        )
    )
    all_pads = [p for c in pcb.components.values() for p in c.pads]
    assert select_primary_4l_power_net(all_pads) == "VDD_3V3_DIG"
    assert select_poured_gnd_nets(all_pads) == {"GND"}

    # 3. 6L DSN export exposes 14/8 mil free vias, Inner2 (L3) routing + L3 keepout, AGND routed, rounded boundary
    dsn_path = tmp_path / "board6l.dsn"
    export_pcb_to_dsn(pcb, dsn_path)
    dsn_text = dsn_path.read_text(encoding="utf-8")
    assert "via_mil_14p0_8p0" in dsn_text
    assert "Inner2" in dsn_text
    assert "reg_0_16" in dsn_text  # L3 keepout exported!
    assert '"AGND"' in dsn_text  # AGND NOT silently skipped!
    assert '"AUD_OUT_L_INM"' in dsn_text
    assert "hv_220vac" not in dsn_text  # Audio net NOT misclassified as 220VAC!
    assert "Inner1" not in dsn_text and "Inner3" not in dsn_text and "Inner4" not in dsn_text  # L2/L4/L5 solid planes protected!

    # 4. parse_ses_routes preserves Inner2 (16) on 6L and decodes dynamic 14/8 mil vias
    ses_path = tmp_path / "board6l.ses"
    ses_path.write_text(
        '(session "board6l.ses" (routes (resolution mil 1000) (network_out '
        '(net "SIG_A" (wire (path Inner2 4500 1140000 820000 1640000 820000)) '
        '(via via_mil_14p0_8p0 1140000 820000)))))',
        encoding="utf-8",
    )
    parsed_ses = parse_ses_routes(ses_path, forbid_inner_layers=True, forbid_layers={15, 17, 18})
    assert len(parsed_ses["tracks"]) == 1
    assert parsed_ses["tracks"][0].layer_id == 16
    assert parsed_ses["tracks"][0].width == pytest.approx(4.5)
    assert len(parsed_ses["vias"]) == 1
    assert parsed_ses["vias"][0].via_d == pytest.approx(14.0)
    assert parsed_ses["vias"][0].hole_d == pytest.approx(8.0)

    # 5. 6L post-route fanout & pours use 14/8 mil vias and inset rounded-corner pour polygons
    fp = synthesize_post_route_fanout_and_pours(pcb, [], [], include_plane_fanout=True, include_perimeter_stitch=True, include_pours=True)
    assert any(p.layer_id == 17 and p.net == "VDD_3V3_DIG" for p in fp["pours"])
    assert any(p.layer_id == 15 and p.net == "GND" for p in fp["pours"])
    assert any(p.layer_id == 18 and p.net == "GND" for p in fp["pours"])
    assert all(len(p.polygon) > 4 for p in fp["pours"])
    assert all(v.via_d == pytest.approx(14.0) and v.hole_d == pytest.approx(8.0) for v in fp["fanout_vias"])
    inset_chk = inset_board_polygon(pcb.board_outline, 20.0, bbox=pcb.board_bbox)
    assert all(point_in_polygon(v.x, v.y, inset_chk, eps=1.0) for v in fp["fanout_vias"])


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


def test_v316_tht_pad_clearance_aligned_banks_and_dense_silk(tmp_path: Path) -> None:
    """v3.16 flagship PCB unshackling: THT-pad-only opposite-side clearance, declarative passive_banks,
    arbitrary anchor angle, dense-clean/ic-only silkscreen (`valueVisible: false`), large-IC XTAL scaling,
    structured passive bank placement, and quantitative `aesthetics` telemetry."""
    from agent_eda_flow.board_plan import load_board_plan
    from agent_eda_flow.pcb_macros import score_pcb_layout
    from agent_eda_flow.pcb_placer import (
        _pair_collides,
        auto_place_pcb,
        solve_pcb_silkscreen_detailed,
    )
    from agent_eda_flow.pcb_writer import PcbPatch, PlacementUpdate, write_pcb_patch

    # 1. True THT-pad-only opposite-side clearance:
    #    Top potentiometer (14x15mm body, THT pins ONLY at dy=+-200 mil) vs Bottom 0402 centered at (0,0) -> ZERO collision!
    #    Bottom 0402 sitting directly on a Top THT pin at (0,-200) -> MUST collide!
    pot = PcbComponent(
        comp_id="c_pot", designator="R81", layer_id=1, x=1500.0, y=1200.0, angle=0.0,
        pads=[
            PcbPad("1", "1", "FADER0", 12, 1340.0, 1000.0, 63.0, 63.0, 39.0),
            PcbPad("2", "2", "VDDA", 12, 1500.0, 1000.0, 63.0, 63.0, 39.0),
            PcbPad("3", "3", "AGND", 12, 1660.0, 1000.0, 63.0, 63.0, 39.0),
            PcbPad("4", "MH1", "AGND", 12, 1300.0, 1400.0, 63.0, 87.0, 47.0),
            PcbPad("5", "MH2", "AGND", 12, 1700.0, 1400.0, 63.0, 87.0, 47.0),
        ],
        bbox=(1225.0, 900.0, 1775.0, 1500.0),
        value="10k", footprint_name="RV09",
    )
    cap_center = PcbComponent(
        comp_id="c_ok", designator="C110", layer_id=2, x=1500.0, y=1200.0, angle=0.0,
        pads=[
            PcbPad("1", "1", "FADER0", 2, 1480.0, 1200.0, 26.0, 26.0, 0.0),
            PcbPad("2", "2", "AGND", 2, 1520.0, 1200.0, 26.0, 26.0, 0.0),
        ],
        bbox=(1465.0, 1180.0, 1535.0, 1220.0),
        value="100nF", footprint_name="C0402",
    )
    cap_on_pin = PcbComponent(
        comp_id="c_bad", designator="C111", layer_id=2, x=1500.0, y=1000.0, angle=0.0,
        pads=[
            PcbPad("1", "1", "FADER0", 2, 1480.0, 1000.0, 26.0, 26.0, 0.0),
            PcbPad("2", "2", "AGND", 2, 1520.0, 1000.0, 26.0, 26.0, 0.0),
        ],
        bbox=(1465.0, 980.0, 1535.0, 1020.0),
        value="100nF", footprint_name="C0402",
    )
    assert not _pair_collides(pot, pot.x, pot.y, pot.angle, pot.layer_id, cap_center, cap_center.x, cap_center.y, cap_center.angle, cap_center.layer_id)
    assert _pair_collides(pot, pot.x, pot.y, pot.angle, pot.layer_id, cap_on_pin, cap_on_pin.x, cap_on_pin.y, cap_on_pin.angle, cap_on_pin.layer_id)

    # 2. Large LQFP-144 MCU + close crystal (~3.1 mm edge gap, center dist ~565 mil > old 520 mil limit) -> NO false L_SPLIT_ISLAND!
    mcu = PcbComponent(
        comp_id="c_u1", designator="U1", layer_id=2, x=800.0, y=800.0, angle=0.0,
        pads=[
            PcbPad("23", "OSC_IN", "OSC_IN", 2, 850.0, 1240.0, 12.0, 48.0, 0.0),
            PcbPad("24", "OSC_OUT", "OSC_OUT", 2, 870.0, 1240.0, 12.0, 48.0, 0.0),
            PcbPad("1", "VDD", "VDD_3V3", 2, 340.0, 800.0, 48.0, 12.0, 0.0),
            PcbPad("2", "GND", "GND", 2, 340.0, 820.0, 48.0, 12.0, 0.0),
        ],
        bbox=(335.0, 335.0, 1265.0, 1265.0),
        value="STM32H743ZIT6", mpn="STM32H743ZIT6", footprint_name="LQFP-144",
    )
    xtal = PcbComponent(
        comp_id="c_x1", designator="X1", layer_id=2, x=860.0, y=1365.0, angle=0.0,
        pads=[
            PcbPad("1", "1", "OSC_IN", 2, 820.0, 1365.0, 35.0, 35.0, 0.0),
            PcbPad("3", "3", "OSC_OUT", 2, 900.0, 1365.0, 35.0, 35.0, 0.0),
        ],
        bbox=(780.0, 1300.0, 940.0, 1430.0),
        value="25MHz", footprint_name="SMD3225",
    )
    pcb_clean = ParsedPcb(
        title="v316_clean", uuid="u_clean",
        board_bbox=(0.0, 0.0, 2400.0, 1800.0),
        board_outline=[(0.0, 0.0), (2400.0, 0.0), (2400.0, 1800.0), (0.0, 1800.0)],
        cutouts=[], layers={1: {}, 2: {}, 15: {}, 16: {}, 17: {}, 18: {}},
        nets={"FADER0", "VDDA", "AGND", "OSC_IN", "OSC_OUT", "VDD_3V3", "GND"},
        components={"R81": pot, "C110": cap_center, "U1": mcu, "X1": xtal},
        tracks=[], vias=[], regions=[], pours=[], poured_count=0, silk_texts=[],
    )
    sc = score_pcb_layout(pcb_clean)
    assert sc["overlaps"] == 0
    assert not any(f["code"] == "L_SPLIT_ISLAND" for f in sc["findings"])
    assert "aesthetics" in sc and sc["aesthetics"]["passive_grid_alignment_pct"] == 100.0

    # Verify overlapping opposite-side THT pin IS still caught as L_OVERLAP!
    pcb_hit = ParsedPcb(
        title="v316_hit", uuid="u_hit",
        board_bbox=(0.0, 0.0, 2400.0, 1800.0),
        board_outline=[(0.0, 0.0), (2400.0, 0.0), (2400.0, 1800.0), (0.0, 1800.0)],
        cutouts=[], layers={1: {}, 2: {}, 15: {}, 16: {}, 17: {}, 18: {}},
        nets={"FADER0", "VDDA", "AGND"},
        components={"R81": pot, "C111": cap_on_pin},
        tracks=[], vias=[], regions=[], pours=[], poured_count=0, silk_texts=[],
    )
    assert score_pcb_layout(pcb_hit)["overlaps"] == 1

    # 3. Declarative `passive_banks`, arbitrary angle (`45.0`), and `silk_policy` in `board-plan.json`
    bp_file = tmp_path / "plan_v316.json"
    bp_file.write_text(json.dumps({
        "schema": "agent-eda-flow/board-plan/v1",
        "stackup": "JLC06161H-3313",
        "corner_radius_mm": 5.0,
        "silk_policy": "dense-clean",
        "fabrication": {
            "min_track_mil": 4.5, "copper_clearance_mil": 4.5, "edge_clearance_mil": 15.0,
            "min_drill_mil": 8.0, "min_hole_gap_mil": 10.0, "min_annular_ring_mil": 3.0,
            "source": {"url": "https://jlcpcb.com/capabilities/pcb-capabilities", "section": "6L", "basis": "6L free"},
        },
        "anchors": [{"ref": "U1", "x": 800, "y": 800, "angle": 45, "side": "bottom"}],
        "passive_banks": [
            {
                "name": "decouple_bank",
                "origin_mm": [10.0, 20.0],
                "pitch_mm": [2.0, 3.0],
                "cols": 2,
                "angle": 90.0,
                "side": "bottom",
                "refs": ["C1", "C2", "C3", "C4"],
            }
        ],
    }), encoding="utf-8")
    bp = load_board_plan(bp_file)
    assert bp.silk_policy == "dense-clean"
    assert len(bp.anchors) == 5
    by_ref = {a.ref: a for a in bp.anchors}
    assert by_ref["U1"].angle == 45.0 and by_ref["U1"].layer_id == 2
    assert abs(by_ref["C4"].x - (12.0 / 0.0254)) < 0.2
    assert abs(by_ref["C4"].y - (23.0 / 0.0254)) < 0.2
    assert by_ref["C4"].angle == 90.0 and by_ref["C4"].layer_id == 2

    # 4. Structured Passive Bank auto-placement + `ic-only` silkscreen (`valueVisible: false`) round-trip
    bank_comps: dict[str, PcbComponent] = {"U1": mcu}
    for k in range(1, 9):
        bank_comps[f"C{k}"] = PcbComponent(
            comp_id=f"cc{k}", designator=f"C{k}", layer_id=2, x=800.0 + k * 10.0, y=800.0, angle=0.0,
            pads=[
                PcbPad("1", "1", "VDD_3V3", 2, 780.0 + k * 10.0, 800.0, 26.0, 26.0, 0.0),
                PcbPad("2", "2", "GND", 2, 820.0 + k * 10.0, 800.0, 26.0, 26.0, 0.0),
            ],
            bbox=(765.0 + k * 10.0, 780.0, 835.0 + k * 10.0, 820.0),
            value="100nF", footprint_name="C0402",
        )
    pcb_bank = ParsedPcb(
        title="v316_bank", uuid="u_bank",
        board_bbox=(0.0, 0.0, 2400.0, 1800.0),
        board_outline=[(0.0, 0.0), (2400.0, 0.0), (2400.0, 1800.0), (0.0, 1800.0)],
        cutouts=[], layers={1: {}, 2: {}, 15: {}, 16: {}, 17: {}, 18: {}},
        nets={"VDD_3V3", "GND"}, components=bank_comps,
        tracks=[], vias=[], regions=[], pours=[], poured_count=0, silk_texts=[],
    )
    placed = auto_place_pcb(pcb_bank, compact=True, dual_side=True)
    assert placed["stats"]["structured_bank_passives"] >= 6
    silk_ic = solve_pcb_silkscreen_detailed(pcb_bank, style="on-body-tight", policy="ic-only")
    assert silk_ic["U1"]["visible"] is True
    assert all(silk_ic[f"C{k}"]["visible"] is False for k in range(1, 9))

    # Verify `valueVisible: false` persists cleanly in `.epcb2` and is respected by `parse_pcb_from_docs`!
    epcb_path = tmp_path / "silk_roundtrip.epcb2"
    epcb_lines = [
        '{"type":"DOCHEAD","ticket":1}||{ "docType":"PCB","uuid":"p1" }|',
        '{"type":"META","ticket":2,"id":"META"}||{"title":"PCB1"}|',
        '{"type":"POLY","ticket":3,"id":"o1"}||{"layerId":11,"polyType":"BOARD_OUTLINE","path":["R",0,1800,2400,1800,0,0]}|',
        '{"type":"COMPONENT","ticket":4,"id":"cu1"}||{"layerId":2,"x":800,"y":800,"angle":0}|',
        '{"type":"ATTR","ticket":5,"id":"au1"}||{"parentId":"cu1","layerId":4,"x":800,"y":800,"key":"Designator","value":"U1","valueVisible":true,"fontSize":45}|',
        '{"type":"COMPONENT","ticket":6,"id":"cc1"}||{"layerId":2,"x":1400,"y":800,"angle":0}|',
        '{"type":"ATTR","ticket":7,"id":"ac1"}||{"parentId":"cc1","layerId":4,"x":1400,"y":840,"key":"Designator","value":"C1","valueVisible":true,"fontSize":45}|',
    ]
    epcb_path.write_text("\n".join(epcb_lines) + "\n", encoding="utf-8")
    write_pcb_patch(
        epcb_path,
        PcbPatch(
            placements={
                "U1": PlacementUpdate(x=800.0, y=800.0, angle=0.0, layer_id=2, silk_x=800.0, silk_y=800.0, silk_visible=True, silk_font_size=40.0),
                "C1": PlacementUpdate(x=1400.0, y=800.0, angle=0.0, layer_id=2, silk_x=1400.0, silk_y=800.0, silk_visible=False, silk_font_size=28.0),
            }
        ),
    )
    reloaded = parse_pcb_from_docs(parse_container_text(epcb_path.read_text(encoding="utf-8")))
    visible_names = {s.text for s in reloaded.silk_texts}
    assert visible_names == {"U1"}


def test_v317_routing_unshackling_locked_tracks_and_6l_rules(tmp_path: Path) -> None:
    """v3.17 routing unshackling: 6L+ builtin free 14/8 mil vias, RF bottom/explicit layer honor in DSN,
    and preservation of model-authored locked pre-routed tracks."""
    from agent_eda_flow.board_plan import BoardPlan, Fabrication, NetRule, Source
    from agent_eda_flow.pcb_router import route_pcb_builtin
    from agent_eda_flow.specctra_dsn import export_pcb_to_dsn

    # 1. Bottom-mounted RF net + explicit Bottom layer rule must NOT be forced onto TopLayer (layer 1)!
    rf_a = PcbComponent(
        comp_id="c_rf1", designator="U1", layer_id=2, x=400.0, y=400.0, angle=0.0,
        pads=[PcbPad("1", "ANT", "RF_ANT_50R", 2, 400.0, 400.0, 24.0, 24.0, 0.0)],
        bbox=(350.0, 350.0, 450.0, 450.0), value="RF_IC",
    )
    rf_b = PcbComponent(
        comp_id="c_rf2", designator="J1", layer_id=2, x=900.0, y=400.0, angle=0.0,
        pads=[PcbPad("1", "ANT", "RF_ANT_50R", 2, 900.0, 400.0, 24.0, 24.0, 0.0)],
        bbox=(850.0, 350.0, 950.0, 450.0), value="UFL",
    )
    sig_a = PcbComponent(
        comp_id="c_s1", designator="R1", layer_id=1, x=400.0, y=700.0, angle=0.0,
        pads=[PcbPad("1", "1", "SIG_6L", 1, 400.0, 700.0, 24.0, 24.0, 0.0)],
        bbox=(380.0, 680.0, 420.0, 720.0), value="10k",
    )
    sig_b = PcbComponent(
        comp_id="c_s2", designator="R2", layer_id=2, x=900.0, y=700.0, angle=0.0,
        pads=[PcbPad("1", "1", "SIG_6L", 2, 900.0, 700.0, 24.0, 24.0, 0.0)],
        bbox=(880.0, 680.0, 920.0, 720.0), value="10k",
    )
    pcb6 = ParsedPcb(
        title="v317_6l", uuid="u_v317",
        board_bbox=(0.0, 0.0, 1400.0, 1100.0),
        board_outline=[(0.0, 0.0), (1400.0, 0.0), (1400.0, 1100.0), (0.0, 1100.0)],
        cutouts=[], layers={1: {}, 2: {}, 15: {}, 16: {}, 17: {}, 18: {}},
        nets={"RF_ANT_50R", "SIG_6L"},
        components={"U1": rf_a, "J1": rf_b, "R1": sig_a, "R2": sig_b},
        tracks=[], vias=[], regions=[], pours=[], poured_count=0, silk_texts=[],
    )
    src = Source("https://jlcpcb.com/capabilities/pcb-capabilities", "6L", "6L free")
    bp6 = BoardPlan(
        stackup="JLC06161H-3313",
        fabrication=Fabrication(4.5, 4.5, 15.0, 8.0, 10.0, 3.0, src),
        anchors=(),
        proximity=(),
        nets=(NetRule("RF_ANT_50R", 6.8, True, (2,), src),),
    )
    dsn_out = tmp_path / "v317_rf_bot.dsn"
    export_pcb_to_dsn(pcb6, dsn_out, board_plan=bp6)
    dsn_txt = dsn_out.read_text(encoding="utf-8")
    assert "(use_layer BottomLayer)" in dsn_txt

    # 2. Builtin router on 6L+ must use JLCPCB free 14/8 mil vias (not forced 24.2/12.1 mil!)
    res6 = route_pcb_builtin(pcb6, grid_mil=15.0, stackup_code="JLC06161H-3313", board_plan=bp6)
    assert res6["connections_routed"] == res6["connections_total"]
    assert res6["vias"], "Expected a cross-layer via for Top->Bottom SIG_6L"
    assert all(v.via_d <= 15.0 and v.hole_d <= 8.5 for v in res6["vias"])

    # 3. Dual-side 6L EMI keepouts: bottom-mounted X1 crystal & L1 buck inductor must NEVER emit a TRACK
    #    keepout on X1's own mounting layer (layer 2) or over opposite-side TopLayer LED2 (layer 1)!
    from agent_eda_flow.pcb_placer import synthesize_emc_keepouts_and_slots

    x1_bot = PcbComponent(
        comp_id="cx1", designator="X1", layer_id=2, x=500.0, y=500.0, angle=0.0,
        pads=[
            PcbPad("1", "1", "OSC_IN", 2, 460.0, 500.0, 35.0, 35.0, 0.0),
            PcbPad("3", "3", "OSC_OUT", 2, 540.0, 500.0, 35.0, 35.0, 0.0),
        ],
        bbox=(435.0, 450.0, 565.0, 550.0), value="25MHz",
    )
    l1_bot = PcbComponent(
        comp_id="cl1", designator="L1", layer_id=2, x=900.0, y=500.0, angle=0.0,
        pads=[
            PcbPad("1", "1", "SW", 2, 810.0, 500.0, 55.0, 110.0, 0.0),
            PcbPad("2", "2", "VDD", 2, 990.0, 500.0, 55.0, 110.0, 0.0),
        ],
        bbox=(780.0, 420.0, 1020.0, 580.0), value="4.7uH",
    )
    led2_top = PcbComponent(
        comp_id="cled2", designator="LED2", layer_id=1, x=900.0, y=500.0, angle=0.0,
        pads=[
            PcbPad("1", "1", "LED_DIN", 1, 880.0, 500.0, 30.0, 30.0, 0.0),
            PcbPad("2", "2", "LED_DOUT", 1, 920.0, 500.0, 30.0, 30.0, 0.0),
        ],
        bbox=(860.0, 470.0, 940.0, 530.0), value="WS2812B",
    )
    pcb_emi6 = ParsedPcb(
        title="v317_emi6", uuid="u_emi6",
        board_bbox=(0.0, 0.0, 1400.0, 1100.0),
        board_outline=[(0.0, 0.0), (1400.0, 0.0), (1400.0, 1100.0), (0.0, 1100.0)],
        cutouts=[], layers={1: {}, 2: {}, 15: {}, 16: {}, 17: {}, 18: {}},
        nets={"OSC_IN", "OSC_OUT", "SW", "VDD", "LED_DIN", "LED_DOUT"},
        components={"X1": x1_bot, "L1": l1_bot, "LED2": led2_top},
        tracks=[], vias=[], regions=[], pours=[], poured_count=0, silk_texts=[],
    )
    regs6, _slots6 = synthesize_emc_keepouts_and_slots(pcb_emi6)
    # X1 on BottomLayer must have NO TRACK keepout on BottomLayer (layer 2)!
    assert not any(
        r.layer_id == 2 and "X1" in r.name and "TRACK" in r.prohibit_types for r in regs6
    )
    # L1 on BottomLayer must have NO keepout on TopLayer (layer 1) trapping LED2!
    assert not any(r.layer_id == 1 and "L1" in r.name for r in regs6)
    assert any(r.layer_id == 2 and r.name == "BUCK_SLVA477_BELLY_L2_L1" for r in regs6)


def test_v318_island_free_pours_full_field_ground_stitch_and_surgical_patch(tmp_path: Path) -> None:
    """`v3.18` zero-island pouring, stackup-aware full-field + island-seeking ground-stitch,
    declarative board-plan pours/keepouts/stitching/per-net clearance, and surgical `pcb-patch`."""
    from agent_eda_flow.board_plan import load_board_plan
    from agent_eda_flow.eprj3_parser import ParsedPcb, PcbComponent, PcbPad, PcbPour, PouredIsland
    from agent_eda_flow.pcb_router import synthesize_post_route_fanout_and_pours
    from agent_eda_flow.pcb_writer import apply_pcb_patch_dict
    from agent_eda_flow.signoff_engine import (
        analyze_poured_islands_and_stitching,
        plan_ground_stitch_vias,
    )
    from agent_eda_flow.specctra_dsn import export_pcb_to_dsn

    # 1. BoardPlan declaratively accepts custom pours, all-layer keepouts (e.g. RF antenna void),
    #    stitching policy, outer_layer_gnd_pour, pour_l3_gnd, and per-net clearance_mil!
    plan_file = tmp_path / "v318-plan.json"
    plan_file.write_text(
        json.dumps(
            {
                "schema": "agent-eda-flow/board-plan/v1",
                "stackup": "JLC06161H-3313",
                "outer_layer_gnd_pour": "top-only",
                "pour_l3_gnd": True,
                "fabrication": {
                    "min_track_mil": 4.5,
                    "copper_clearance_mil": 4.5,
                    "edge_clearance_mil": 15.0,
                    "min_drill_mil": 8.0,
                    "min_hole_gap_mil": 10.0,
                    "min_annular_ring_mil": 3.0,
                    "source": {"url": "https://jlcpcb.com/capabilities/pcb-capabilities", "section": "6L", "basis": "JLCPCB 6L"},
                },
                "nets": [
                    {
                        "name": "RF_ANT_50R",
                        "min_width_mil": 6.0,
                        "clearance_mil": 12.0,
                        "priority": True,
                        "layers": [1],
                        "source": {"url": "https://jlcpcb.com/capabilities/pcb-capabilities", "section": "RF", "basis": "50 ohm CPWG"},
                    }
                ],
                "keepouts": [
                    {
                        "name": "RF_ANTENNA_VOID",
                        "layers": "all",
                        "prohibit": ["POUR", "TRACK", "VIA"],
                        "rect_mm": [28.0, 22.0, 35.0, 28.0],
                    }
                ],
                "pours": [
                    {"net": "GND", "layer": 1, "name": "POUR_L1_GND", "order": 8, "fineness": 3},
                    {"net": "GND", "layer": 15, "name": "POUR_L2_SOLID_GND", "order": 0, "fineness": 3},
                    {"net": "GND", "layer": 16, "name": "POUR_L3_GND", "order": 8, "fineness": 3},
                ],
                "stitching": {
                    "enabled": True,
                    "gnd_net": "GND",
                    "perimeter_pitch_mil": 200.0,
                    "interior_pitch_mil": 180.0,
                    "via_od_mil": 14.0,
                    "via_drill_mil": 8.0,
                    "clearance_mil": 8.5,
                    "grid_style": "ortho",
                    "stitch_islands": True,
                },
            }
        ),
        encoding="utf-8",
    )
    bp = load_board_plan(plan_file)
    assert bp.outer_layer_gnd_pour == "top-only"
    assert bp.pour_l3_gnd is True
    assert len(bp.keepouts) == 1 and len(bp.keepouts[0].layers) == 6
    assert len(bp.pours) == 3 and all(p.fineness == 3 for p in bp.pours)
    assert bp.nets[0].clearance_mil == 12.0
    assert bp.stitching is not None and bp.stitching.interior_pitch_mil == 180.0

    # 2. 6-layer PCB with rebuilt 0-via POURED island -> stackup-aware ground-stitch auto-uses 14/8 mil vias,
    #    runs default interior matrix, AND directly drops a stitching via inside the 0-via island!
    u1 = PcbComponent(
        comp_id="cu1", designator="U1", layer_id=1, x=300.0, y=300.0, angle=0.0,
        pads=[
            PcbPad("1", "ANT", "RF_ANT_50R", 1, 280.0, 300.0, 20.0, 20.0, 0.0),
            PcbPad("2", "GND", "GND", 1, 320.0, 300.0, 20.0, 20.0, 0.0),
        ],
        bbox=(260.0, 280.0, 340.0, 320.0), value="RF_IC",
    )
    j1 = PcbComponent(
        comp_id="cj1", designator="J1", layer_id=1, x=1100.0, y=300.0, angle=0.0,
        pads=[
            PcbPad("1", "SIG", "RF_ANT_50R", 1, 1080.0, 300.0, 20.0, 20.0, 0.0),
            PcbPad("2", "GND", "GND", 1, 1120.0, 300.0, 20.0, 20.0, 0.0),
        ],
        bbox=(1060.0, 280.0, 1140.0, 320.0), value="ANT",
    )
    dead_island = PouredIsland(
        pour_id="p_l6", pour_name="POUR_L6_GND", net="GND", layer_id=2,
        bbox=(620.0, 520.0, 720.0, 620.0),
        polygon=[(620.0, 520.0), (720.0, 520.0), (720.0, 620.0), (620.0, 620.0)],
        width_mil=100.0, height_mil=100.0, area_sq_mil=10000.0,
    )
    pcb6 = ParsedPcb(
        title="v318_6l", uuid="u_v318",
        board_bbox=(0.0, 0.0, 1400.0, 1100.0),
        board_outline=[(0.0, 0.0), (1400.0, 0.0), (1400.0, 1100.0), (0.0, 1100.0)],
        cutouts=[], layers={1: {}, 2: {}, 15: {}, 16: {}, 17: {}, 18: {}},
        nets={"RF_ANT_50R", "GND"},
        components={"U1": u1, "J1": j1},
        tracks=[], vias=[], regions=[],
        pours=[PcbPour("p_l6", "GND", 2, "POUR_L6_GND", (20.0, 20.0, 1380.0, 1080.0))],
        poured_count=1, silk_texts=[],
        poured_islands=[dead_island],
    )
    # Audit detects the dead copper island cleanly
    irep = analyze_poured_islands_and_stitching(pcb6)
    assert irep["dead_islands_total"] == 1
    assert irep["unstitched_islands_total"] == 1

    # Auto stackup-aware ground-stitch uses 14/8 mil vias + interior matrix + hits the dead island!
    gs = plan_ground_stitch_vias(pcb6)
    assert gs["via_spec_mil"] == [14.0, 8.0]
    assert gs["stats"]["interior_grid_vias"] > 0
    assert any(620.0 <= v.x <= 720.0 and 520.0 <= v.y <= 620.0 for v in gs["vias"])

    # Per-net clearance_mil (12.0 mil) reaches Specctra DSN
    dsn_p = tmp_path / "v318.dsn"
    export_pcb_to_dsn(pcb6, dsn_p, board_plan=bp)
    assert "(clearance 12)" in dsn_p.read_text(encoding="utf-8")

    # 6L default pours include L3 GND shield with fineness=3 + interior stitching vias
    fp_res = synthesize_post_route_fanout_and_pours(pcb6)
    assert any(pr.layer_id == 16 and pr.net == "GND" for pr in fp_res["pours"])
    assert all(pr.fineness == 3 for pr in fp_res["pours"])
    assert fp_res["stats"]["interior_stitch_vias_added"] > 0

    # 3. Surgical `apply_pcb_patch_dict` works cleanly on a real built .eprj3 project
    from agent_eda_flow.sch_builder import build_schematic_from_spec

    mini_spec = {
        "board_name": "V318MiniPatch",
        "preset": "carbon-a4",
        "board": {"width": 1400, "height": 1100, "layers": 6},
        "sheets": ["01_测试"],
        "blocks": [{"sheet": 1, "title": "测试", "parts": ["R1", "C1"], "keep_intact": True}],
        "parts": [
            {"id": "R1", "symbol": "RES", "footprint": "R0402", "value": "10k", "pins": {"1": "SIG1", "2": "GND"}},
            {"id": "C1", "symbol": "CAP", "footprint": "C0402", "value": "100nF", "pins": {"1": "SIG1", "2": "GND"}},
        ],
    }
    pdir = tmp_path / "v318_proj"
    bres = build_schematic_from_spec(mini_spec, pdir, use_client_lib=False, auto_hydrate=False)
    assert bres["ok"]
    pres = apply_pcb_patch_dict(
        pdir,
        {
            "add_vias": [{"net": "GND", "x_mm": 10.0, "y_mm": 10.0}],
            "add_keepouts": [{"name": "RF_VOID", "layers": "all", "prohibit": ["POUR", "VIA"], "rect_mm": [20.0, 15.0, 25.0, 20.0]}],
            "add_pours": [{"net": "GND", "layer": 1, "name": "POUR_L1_GND", "fineness": 3}],
        },
    )
    assert pres["ok"] is True
    assert pres["applied"]["added_vias"] == 1
    assert pres["applied"]["added_regions"] >= 2
    assert pres["applied"]["added_pours"] == 1


def test_v319_multi_rail_split_power_xray_inspector_and_custom_layer_freedom(tmp_path: Path):
    """v3.19: True N-vertex POUR polygons, multi-rail split power plane + seam audit, spatial X-ray inspector,
    concise board-plan.json (routing_layers, per-net custom vias, optional source), and 53-tool MCP invariance."""
    from agent_eda_flow.board_plan import load_board_plan
    from agent_eda_flow.eprj3_parser import ParsedPcb, PcbComponent, PcbPad, PcbPour, PcbTrack
    from agent_eda_flow.mcp_server import TOOLS, dispatch_tool
    from agent_eda_flow.pcb_inspector import inspect_pcb_spatial, plan_split_power_planes
    from agent_eda_flow.pcb_router import synthesize_post_route_fanout_and_pours
    from agent_eda_flow.pcb_writer import PourSpec, _pour_polygon_to_v4_path, apply_pcb_patch_dict
    from agent_eda_flow.sch_builder import build_schematic_from_spec
    from agent_eda_flow.specctra_dsn import export_pcb_to_dsn

    # 1. N-vertex L-shaped / chamfered POUR polygon MUST be preserved verbatim (not collapsed to 4-corner rect!)
    l_shape = [(100.0, 100.0), (500.0, 100.0), (500.0, 300.0), (300.0, 300.0), (300.0, 500.0), (100.0, 500.0)]
    v4_l = _pour_polygon_to_v4_path(l_shape, force_rect=False)
    assert v4_l[2] == "L" and len(v4_l) == 15  # 6-vertex closed L-polygon preserved (x0,y0,'L', 6 pairs)!
    v4_rect = _pour_polygon_to_v4_path(l_shape, force_rect=True)
    assert v4_rect[2] == "L" and len(v4_rect) == 11  # force_rect still collapses full-board rounded outlines cleanly!

    # 2. Build a synthetic 6-layer multi-rail PCB (VDD_3V3_DIG + VBUS_5V + AVCC_5V_AUD + AGND + GND + HS seam trace)
    comps: dict[str, PcbComponent] = {}
    for k in range(12):
        cx = 200.0 + (k % 6) * 180.0
        cy = 200.0 + (k // 6) * 600.0
        comps[f"D{k}"] = PcbComponent(
            f"cd{k}", f"D{k}", 1, cx, cy, 0.0,
            pads=[
                PcbPad("1", "VDD", "VDD_3V3_DIG", 1, cx - 20, cy, 20, 20, 0.0),
                PcbPad("2", "GND", "GND", 1, cx + 20, cy, 20, 20, 0.0),
            ],
            bbox=(cx - 35, cy - 15, cx + 35, cy + 15), value="DIG",
        )
    for k in range(8):
        cx = 160.0 + (k % 4) * 110.0
        cy = 420.0 + (k // 4) * 100.0
        comps[f"V{k}"] = PcbComponent(
            f"cv{k}", f"V{k}", 1, cx, cy, 0.0,
            pads=[
                PcbPad("1", "5V", "VBUS_5V", 1, cx - 18, cy, 20, 20, 0.0),
                PcbPad("2", "GND", "GND", 1, cx + 18, cy, 20, 20, 0.0),
            ],
            bbox=(cx - 32, cy - 15, cx + 32, cy + 15), value="PWR",
        )
    for k in range(8):
        cx = 920.0 + (k % 4) * 100.0
        cy = 440.0 + (k // 4) * 110.0
        comps[f"A{k}"] = PcbComponent(
            f"ca{k}", f"A{k}", 1, cx, cy, 0.0,
            pads=[
                PcbPad("1", "AVCC", "AVCC_5V_AUD", 1, cx - 18, cy, 20, 20, 0.0),
                PcbPad("2", "AGND", "AGND", 1, cx + 18, cy, 20, 20, 0.0),
            ],
            bbox=(cx - 32, cy - 15, cx + 32, cy + 15), value="AUD",
        )
    # High-speed SPI clock track on L3 (16) crossing the VBUS_5V island right seam on L4 (17)
    hs_seam_trk = PcbTrack("t_clk", "SPI1_SCK", 16, 420.0, 460.0, 750.0, 460.0, 5.0)
    pcb6 = ParsedPcb(
        title="v319_split", uuid="u_v319",
        board_bbox=(0.0, 0.0, 1500.0, 1100.0),
        board_outline=[(0.0, 0.0), (1500.0, 0.0), (1500.0, 1100.0), (0.0, 1100.0)],
        cutouts=[], layers={1: {}, 2: {}, 15: {}, 16: {}, 17: {}, 18: {}},
        nets={"VDD_3V3_DIG", "VBUS_5V", "AVCC_5V_AUD", "GND", "AGND", "SPI1_SCK"},
        components=comps, tracks=[hs_seam_trk], vias=[], regions=[],
        pours=[PcbPour("p1", "GND", 15, "POUR_L2", (20.0, 20.0, 1480.0, 1080.0))],
        poured_count=0, silk_texts=[],
    )

    # 3. Spatial X-ray inspector views (`summary`, `power`, `nets`, `components`, `region`, `islands`)
    pw = inspect_pcb_spatial(pcb6, view="power")
    assert pw["view"] == "power"
    assert pw["suggested_split_power_plan"]["primary_net"] == "VDD_3V3_DIG"
    assert set(pw["suggested_split_power_plan"]["secondary_nets"]) == {"VBUS_5V", "AVCC_5V_AUD"}
    assert pw["suggested_split_power_plan"]["seam_crossing_count"] >= 1
    assert inspect_pcb_spatial(pcb6, view="summary")["components"]["total"] == len(comps)
    assert inspect_pcb_spatial(pcb6, view="nets", net_filter="VBUS")["count"] == 1
    assert inspect_pcb_spatial(pcb6, view="components", side_filter="top")["count"] == len(comps)
    assert len(inspect_pcb_spatial(pcb6, view="region", rect_mm=(0.0, 0.0, 20.0, 20.0))["components"]) >= 1

    # 4. Split power plane synthesis + AGND island + multi-rail Dog-Bone & island anchor vias
    sp = plan_split_power_planes(pcb6, include_agnd_island=True)
    l4_pours = [pr for pr in sp["pours"] if pr.layer_id == 17]
    assert len(l4_pours) == 3  # 2 chamfered 8-vertex secondary islands + 1 primary background
    assert all(len(pr.polygon) == 8 for pr in l4_pours if pr.net != "VDD_3V3_DIG")
    assert sp["agnd_island"] is not None and sp["agnd_island"]["layer_id"] == 18

    fp_split = synthesize_post_route_fanout_and_pours(pcb6, split_power_plane=True, include_agnd_island=True)
    poured_l4_nets = {pr.net for pr in fp_split["pours"] if pr.layer_id == 17}
    assert poured_l4_nets == {"VDD_3V3_DIG", "VBUS_5V", "AVCC_5V_AUD"}
    assert any(pr.layer_id == 18 and pr.net == "AGND" for pr in fp_split["pours"])
    via_nets_added = {v.net for v in fp_split["fanout_vias"]}
    assert {"VDD_3V3_DIG", "VBUS_5V", "AVCC_5V_AUD", "GND"} <= via_nets_added

    # 5. Concise board-plan.json (optional source, custom routing_layers, per-net custom via_od/drill -> DSN!)
    bp_file = tmp_path / "v319_plan.json"
    bp_file.write_text(
        json.dumps(
            {
                "schema": "agent-eda-flow/board-plan/v1",
                "stackup": "JLC06161H-3313",
                "notes": "AI-authored concise plan without repetitive source boilerplate",
                "auto_split_power": True,
                "include_agnd_island": True,
                "routing_layers": [1, 16, 17, 2],
                "fabrication": {
                    "min_track_mil": 4.5,
                    "copper_clearance_mil": 4.5,
                    "edge_clearance_mil": 15.0,
                    "min_drill_mil": 8.0,
                    "min_hole_gap_mil": 10.0,
                    "min_annular_ring_mil": 3.0,
                },
                "nets": [
                    {
                        "name": "VBUS_5V",
                        "min_width_mil": 18.0,
                        "layers": [1, 16, 17, 2],
                        "via_od_mil": 22.0,
                        "via_drill_mil": 12.0,
                        "basis": "High-current 5V rail with 22/12 mil heavy vias",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    bp = load_board_plan(bp_file)
    assert bp.auto_split_power is True and bp.include_agnd_island is True
    assert bp.routing_layers == (1, 16, 17, 2)
    dsn_out = tmp_path / "v319_custom.dsn"
    dsn_res = export_pcb_to_dsn(pcb6, dsn_out, board_plan=bp)
    assert dsn_res["routing_layers"] == [1, 16, 17, 2]
    assert "via_mil_22_12" in dsn_res["custom_vias"]
    dsn_txt = dsn_out.read_text(encoding="utf-8")
    assert "Inner3" in dsn_txt and "via_mil_22_12" in dsn_txt

    # 6. MCP 53-tool invariant + inspect_view & surgical_patch via MCP!
    assert len(TOOLS) == 53
    mini_spec = {
        "board_name": "V319McpTest",
        "preset": "carbon-a4",
        "board": {"width": 1200, "height": 900, "layers": 6},
        "sheets": ["01_电源"],
        "blocks": [{"sheet": 1, "title": "电源", "parts": ["R1", "C1"], "keep_intact": True}],
        "parts": [
            {"id": "R1", "symbol": "RES", "footprint": "R0402", "value": "10k", "pins": {"1": "VBUS_5V", "2": "GND"}},
            {"id": "C1", "symbol": "CAP", "footprint": "C0402", "value": "100nF", "pins": {"1": "VBUS_5V", "2": "GND"}},
        ],
    }
    pdir = tmp_path / "v319_mcp_proj"
    assert build_schematic_from_spec(mini_spec, pdir, use_client_lib=False, auto_hydrate=False)["ok"]
    mcp_ins = dispatch_tool("eda_plan_init", {"project_path": str(pdir), "inspect_view": "power"})
    assert mcp_ins["view"] == "power"
    mcp_sp = dispatch_tool(
        "eda_pcb_pour_and_fanout",
        {
            "project_path": str(pdir),
            "surgical_patch": {
                "add_pours": [
                    {
                        "net": "VBUS_5V",
                        "layer": 17,
                        "name": "POUR_L4_CUSTOM_L",
                        "polygon_mm": [[4.0, 4.0], [18.0, 4.0], [18.0, 12.0], [10.0, 12.0], [10.0, 18.0], [4.0, 18.0]],
                    }
                ]
            },
        },
    )
    assert mcp_sp["ok"] is True and mcp_sp["applied"]["added_pours"] == 1
    assert PourSpec("VBUS_5V", 17, l_shape, "T", force_rect=False).force_rect is False
    assert apply_pcb_patch_dict is not None


def test_v320_coupled_diff_pair_bus_length_groups_3w_return_vias_and_timing_xray(tmp_path: Path):
    """Verify v3.20 commercial-grade high-speed SI engine:
    1. True edge-coupled diff-pair pre-router (`route_coupled_diff_pairs`) across both IC->ESD->IC & IC->discrete R/C pairs;
    2. Priority short clock pre-router (`route_priority_short_nets`) + trimmed 3W DSN guard halos & `auto_3w_hs_clearance` SMD-escape preservation;
    3. Multi-net parallel bus length matching (`tune_length_groups`);
    4. High-speed companion GND return-via injector (`plan_hs_companion_return_vias`, `still_missing_return == 0`);
    5. High-Z resistor-divider voltage-sense awareness in `audit_pcb_power_integrity` (0 false warnings on `USB_OTG_FS_VBUS`);
    6. `pcb-inspect --view timing` & MCP `eda_plan_init(inspect_view='timing')` with strict 53-tool invariant!
    """
    from agent_eda_flow.board_plan import load_board_plan
    from agent_eda_flow.eprj3_parser import ParsedPcb, PcbComponent, PcbPad, PcbTrack, PcbVia
    from agent_eda_flow.hs_router import (
        DiffPairSpec,
        LengthGroupSpec,
        audit_pcb_timing_and_diff_pairs,
        plan_hs_companion_return_vias,
        route_coupled_diff_pairs,
        route_priority_short_nets,
        tune_length_groups,
    )
    from agent_eda_flow.mcp_server import TOOLS, dispatch_tool
    from agent_eda_flow.pcb_inspector import inspect_pcb_spatial
    from agent_eda_flow.pcb_writer import TrackSpec, ViaSpec
    from agent_eda_flow.sch_builder import build_schematic_from_spec
    from agent_eda_flow.si_pi_engine import audit_pcb_power_integrity
    from agent_eda_flow.specctra_dsn import export_pcb_to_dsn

    # Synthetic 6-layer board (`2400 x 1600 mil`) with:
    # - USB-C (`CN1`) -> Pass-through ESD (`D2`) -> MCU (`U1`) on `USB_DP`/`USB_DM`
    # - Audio Codec (`U6`) -> Discrete cap pair (`C1`/`C2`) on `DAC_OUT_P`/`DAC_OUT_N`
    # - Priority clock `SAI1_MCLK_A` between `U1` and `U6`
    # - Resistor-divider VBUS sense `USB_OTG_FS_VBUS` (`R3` + `R4` + `U1.9`)
    def _mk_comp(ref: str, cx: float, cy: float, pads_spec: list[tuple[str, str, float, float, float, float]]) -> PcbComponent:
        pads = [PcbPad(num, num, net, 1, x, y, w, h, 0.0) for num, net, x, y, w, h in pads_spec]
        x1 = min(p.x - p.width / 2.0 for p in pads)
        y1 = min(p.y - p.height / 2.0 for p in pads)
        x2 = max(p.x + p.width / 2.0 for p in pads)
        y2 = max(p.y + p.height / 2.0 for p in pads)
        return PcbComponent(f"c_{ref}", ref, 1, cx, cy, 0.0, pads=pads, bbox=(x1, y1, x2, y2), value=ref)

    u1 = _mk_comp(
        "U1", 400.0, 400.0,
        [
            ("1", "USB_DP", 400.0, 440.0, 12.0, 40.0),
            ("2", "USB_DM", 424.0, 440.0, 12.0, 40.0),
            ("3", "SAI1_MCLK_A", 460.0, 440.0, 12.0, 40.0),
            ("4", "FMC_D0", 500.0, 440.0, 12.0, 40.0),
            ("5", "FMC_D1", 530.0, 440.0, 12.0, 40.0),
            ("9", "USB_OTG_FS_VBUS", 360.0, 440.0, 12.0, 40.0),
            ("10", "GND", 340.0, 440.0, 12.0, 40.0),
        ],
    )
    d2 = _mk_comp(
        "D2", 412.0, 900.0,
        [
            ("1", "USB_DP", 390.0, 860.0, 18.0, 34.0),
            ("3", "USB_DM", 434.0, 860.0, 18.0, 34.0),
            ("6", "USB_DP", 390.0, 940.0, 18.0, 34.0),
            ("4", "USB_DM", 434.0, 940.0, 18.0, 34.0),
            ("2", "GND", 412.0, 860.0, 18.0, 34.0),
        ],
    )
    cn1 = _mk_comp(
        "CN1", 412.0, 1380.0,
        [
            ("A6", "USB_DP", 400.0, 1340.0, 12.0, 40.0),
            ("A7", "USB_DM", 424.0, 1340.0, 12.0, 40.0),
        ],
    )
    u6 = _mk_comp(
        "U6", 1400.0, 600.0,
        [
            ("1", "DAC_OUT_P", 1440.0, 620.0, 40.0, 12.0),
            ("2", "DAC_OUT_N", 1440.0, 596.0, 40.0, 12.0),
            ("3", "SAI1_MCLK_A", 1360.0, 600.0, 40.0, 12.0),
        ],
    )
    c1 = _mk_comp("C1", 1950.0, 660.0, [("1", "DAC_OUT_P", 1930.0, 660.0, 22.0, 20.0), ("2", "GND", 1970.0, 660.0, 22.0, 20.0)])
    c2 = _mk_comp("C2", 1950.0, 590.0, [("1", "DAC_OUT_N", 1930.0, 590.0, 22.0, 20.0), ("2", "GND", 1970.0, 590.0, 22.0, 20.0)])
    r3 = _mk_comp("R3", 300.0, 700.0, [("1", "VBUS_5V", 280.0, 700.0, 20.0, 20.0), ("2", "USB_OTG_FS_VBUS", 320.0, 700.0, 20.0, 20.0)])
    r4 = _mk_comp("R4", 300.0, 620.0, [("1", "USB_OTG_FS_VBUS", 320.0, 620.0, 20.0, 20.0), ("2", "GND", 280.0, 620.0, 20.0, 20.0)])

    pcb = ParsedPcb(
        title="V320_SI_Test",
        uuid="pcb_v320",
        board_bbox=(0.0, 0.0, 2400.0, 1600.0),
        board_outline=[(0.0, 0.0), (2400.0, 0.0), (2400.0, 1600.0), (0.0, 1600.0)],
        cutouts=[],
        layers={1: {}, 2: {}, 15: {}, 16: {}, 17: {}, 18: {}},
        nets={"USB_DP", "USB_DM", "DAC_OUT_P", "DAC_OUT_N", "SAI1_MCLK_A", "FMC_D0", "FMC_D1", "USB_OTG_FS_VBUS", "VBUS_5V", "GND"},
        components={c.designator: c for c in (u1, d2, cn1, u6, c1, c2, r3, r4)},
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )

    # 1. Coupled diff-pair pre-routing across BOTH IC->ESD->IC (`USB`) AND IC->discrete caps (`DAC_OUT`)!
    dp_res = route_coupled_diff_pairs(
        pcb,
        [
            DiffPairSpec("USB_DP", "USB_DM", width_mil=7.83, gap_mil=7.0, layers=(1, 16, 2), max_skew_mil=15.0, clearance_mil=15.0),
            DiffPairSpec("DAC_OUT_P", "DAC_OUT_N", width_mil=5.0, gap_mil=5.0, layers=(1, 16, 2), max_skew_mil=15.0, clearance_mil=14.0),
        ],
        fab_clearance_mil=4.5,
    )
    assert {"USB_DP", "USB_DM", "DAC_OUT_P", "DAC_OUT_N"} <= dp_res["routed_nets"]
    assert all(p["routed"] for p in dp_res["pairs"])
    assert all(p["vias_pos"] == p["vias_neg"] for p in dp_res["pairs"])

    # 2. Priority short clock pre-routing (`SAI1_MCLK_A`)
    clk_res = route_priority_short_nets(
        pcb,
        [("SAI1_MCLK_A", 5.0, (1, 16, 2), 14.0, 1600.0)],
        existing_tracks=dp_res["tracks"],
        existing_vias=dp_res["vias"],
        fab_clearance_mil=4.5,
    )
    assert "SAI1_MCLK_A" in clk_res["routed_nets"]

    # 3. Multi-net parallel bus length matching (`tune_length_groups`)
    bus_tracks = [
        TrackSpec("FMC_D0", 1, 600.0, 300.0, 1100.0, 300.0, 5.0, False),
        TrackSpec("FMC_D1", 1, 600.0, 200.0, 1400.0, 200.0, 5.0, False),
    ]
    tuned_tracks, lg_rep = tune_length_groups(
        pcb,
        dp_res["tracks"] + clk_res["tracks"] + bus_tracks,
        dp_res["vias"] + clk_res["vias"],
        [LengthGroupSpec("FMC_DATA", ("FMC_D0", "FMC_D1"), max_skew_mil=60.0)],
        clearance_mil=5.0,
    )
    assert lg_rep and lg_rep[0]["new_spread_mm"] < lg_rep[0]["old_spread_mm"]

    # 4. High-speed companion GND return-via injector (`hs_vias_missing_return -> 0`)
    hs_vias_test = [ViaSpec("FMC_SDCLK", 1000.0, 1100.0, 14.0, 8.0), ViaSpec("SPI1_SCK", 1200.0, 1100.0, 14.0, 8.0)]
    comp_res = plan_hs_companion_return_vias(pcb, tuned_tracks, dp_res["vias"] + hs_vias_test)
    assert comp_res["companion_vias_added"] >= 2
    assert comp_res["still_missing_return"] == 0

    # 5. BoardPlan v3.20 schema + DSN trimmed 3W guard halos & auto_3w_hs_clearance SMD escape preservation
    bp_file = tmp_path / "plan_v320.json"
    bp_file.write_text(
        json.dumps(
            {
                "schema": "agent-eda-flow/board-plan/v1",
                "stackup": "JLC06161H-3313",
                "auto_3w_hs_clearance": True,
                "companion_return_vias": True,
                "fabrication": {
                    "min_track_mil": 4.5,
                    "copper_clearance_mil": 4.5,
                    "edge_clearance_mil": 15.0,
                    "min_drill_mil": 8.0,
                    "min_hole_gap_mil": 10.0,
                    "min_annular_ring_mil": 3.0,
                },
                "diff_pairs": [
                    {"pos": "USB_DP", "neg": "USB_DM", "width_mil": 7.83, "gap_mil": 7.0, "max_skew_mm": 0.3, "clearance_mil": 15.0}
                ],
                "length_groups": [
                    {"name": "FMC_DATA", "nets": ["FMC_D0", "FMC_D1"], "max_skew_mm": 4.0}
                ],
                "nets": [
                    {"name": "SAI1_MCLK_A", "min_width_mil": 5.0, "layers": [1, 16, 2], "max_length_mm": 45.0, "clearance_mil": 14.0}
                ],
            }
        ),
        encoding="utf-8",
    )
    bp = load_board_plan(bp_file)
    assert len(bp.diff_pairs) == 1 and len(bp.length_groups) == 1 and bp.auto_3w_hs_clearance is True
    dsn_file = tmp_path / "v320.dsn"
    export_pcb_to_dsn(
        pcb,
        dsn_file,
        board_plan=bp,
        skip_nets={"USB_DP", "USB_DM"},
        protected_tracks=dp_res["tracks"],
        protected_vias=dp_res["vias"],
        protected_track_clearance_map={"USB_DP": 15.0, "USB_DM": 15.0},
    )
    dsn_txt = dsn_file.read_text(encoding="utf-8")
    assert "prot_3w_" in dsn_txt
    assert "default_smd" in dsn_txt

    # 6. Timing X-ray (`audit_pcb_timing_and_diff_pairs` & `inspect_pcb_spatial(..., view="timing")`) + PI voltage-sense fix
    pcb.tracks = [PcbTrack(f"t{i}", t.net, t.layer_id, t.x1, t.y1, t.x2, t.y2, t.width, t.locked) for i, t in enumerate(tuned_tracks)] + [
        PcbTrack("t_vbus_sns", "USB_OTG_FS_VBUS", 1, 320.0, 700.0, 360.0, 440.0, 4.5, False)
    ]
    pcb.vias = [PcbVia(f"v{i}", v.net, v.x, v.y, v.via_d, v.hole_d, v.locked) for i, v in enumerate(dp_res["vias"] + clk_res["vias"])]
    xray = inspect_pcb_spatial(pcb, view="timing")
    assert xray["view"] == "timing"
    usb_rep = next(p for p in xray["diff_pairs"] if "USB_DP" in p["pair"])
    assert usb_rep["same_layer_coupled_pct"] >= 65.0
    assert usb_rep["median_center_gap_mil"] <= 16.5
    assert usb_rep["vias_pos"] == usb_rep["vias_neg"]

    pi_rep = audit_pcb_power_integrity(pcb)
    assert pi_rep["pi_warnings"] == []

    # 7. Strict 53-tool MCP invariant & `eda_plan_init(inspect_view='timing')`
    assert len(TOOLS) == 53
    mini_spec = {
        "board_name": "V320McpTiming",
        "preset": "carbon-a4",
        "board": {"width": 1200, "height": 900, "layers": 6},
        "sheets": ["01_时钟"],
        "blocks": [{"sheet": 1, "title": "时钟", "parts": ["R1", "C1"], "keep_intact": True}],
        "parts": [
            {"id": "R1", "symbol": "RES", "footprint": "R0402", "value": "33R", "pins": {"1": "SAI1_MCLK_A", "2": "GND"}},
            {"id": "C1", "symbol": "CAP", "footprint": "C0402", "value": "100nF", "pins": {"1": "SAI1_MCLK_A", "2": "GND"}},
        ],
    }
    pdir = tmp_path / "v320_mcp"
    assert build_schematic_from_spec(mini_spec, pdir, use_client_lib=False, auto_hydrate=False)["ok"]
    mcp_t = dispatch_tool("eda_plan_init", {"project_path": str(pdir), "inspect_view": "timing"})
    assert mcp_t["ok"] is True and mcp_t["view"] == "timing"
    assert audit_pcb_timing_and_diff_pairs is not None


def test_v321_bus_rivers_glosser_free_dsn_and_aesthetics_xray(tmp_path: Path) -> None:
    """v3.21 commercial-engineer routing aesthetics overhaul:
    1. Strict `0°/45°/90°` octilinear geometry (`off_45_deg_count == 0`);
    2. `route_bus_rivers` (`parallel_river` shoulder-to-shoulder lanes & `matrix_hv` straight grid spines);
    3. `gloss_pcb_tracks` (collinear merge + 0-DRC micro-jog straightening);
    4. Specctra DSN free-direction `(autoroute_settings)`, `via_cost_bias`, `footprint_outline_lines` keepouts,
       and `skip_poured_power_nets` multi-rail inner-plane promotion;
    5. `pcb-inspect --view aesthetics` & MCP `eda_plan_init(inspect_view='aesthetics')` (`len(TOOLS) == 53`).
    """
    from agent_eda_flow.board_plan import load_board_plan
    from agent_eda_flow.eprj3_parser import PcbTrack, PcbVia
    from agent_eda_flow.hs_router import (
        BusRiverSpec,
        audit_pcb_routing_aesthetics,
        gloss_pcb_tracks,
        route_bus_rivers,
    )
    from agent_eda_flow.mcp_server import TOOLS, dispatch_tool
    from agent_eda_flow.pcb_inspector import inspect_pcb_spatial
    from agent_eda_flow.pcb_writer import TrackSpec
    from agent_eda_flow.sch_builder import build_schematic_from_spec
    from agent_eda_flow.specctra_dsn import export_pcb_to_dsn, select_covered_inner_pour_nets

    # Build a synthetic 6L board with:
    # - 4-lane parallel bus (BUS0..3 from U_SRC on left to U_DST on right)
    # - 3-switch matrix row (KEY_ROW0 across S1, S2, S3)
    # - Covered L4 split power island (AVCC_5V_AUD) + footprint outline line (PJ-327A edge guide)
    u_src = PcbComponent(
        comp_id="c_src", designator="U1", layer_id=1, x=400.0, y=600.0, angle=0.0,
        pads=[
            PcbPad("1", "1", "BUS0", 1, 460.0, 540.0, 32.0, 12.0, 0.0),
            PcbPad("2", "2", "BUS1", 1, 460.0, 580.0, 32.0, 12.0, 0.0),
            PcbPad("3", "3", "BUS2", 1, 460.0, 620.0, 32.0, 12.0, 0.0),
            PcbPad("4", "4", "BUS3", 1, 460.0, 660.0, 32.0, 12.0, 0.0),
            PcbPad("5", "5", "AVCC_5V_AUD", 1, 340.0, 580.0, 32.0, 12.0, 0.0),
            PcbPad("6", "6", "GND", 1, 340.0, 620.0, 32.0, 12.0, 0.0),
        ],
        bbox=(320.0, 510.0, 480.0, 690.0),
        value="MCU", footprint_name="QFN-16",
    )
    u_dst = PcbComponent(
        comp_id="c_dst", designator="U2", layer_id=1, x=1500.0, y=600.0, angle=0.0,
        pads=[
            PcbPad("1", "1", "BUS0", 1, 1440.0, 540.0, 32.0, 12.0, 0.0),
            PcbPad("2", "2", "BUS1", 1, 1440.0, 580.0, 32.0, 12.0, 0.0),
            PcbPad("3", "3", "BUS2", 1, 1440.0, 620.0, 32.0, 12.0, 0.0),
            PcbPad("4", "4", "BUS3", 1, 1440.0, 660.0, 32.0, 12.0, 0.0),
            PcbPad("5", "5", "AVCC_5V_AUD", 1, 500.0, 460.0, 32.0, 12.0, 0.0),
            PcbPad("6", "6", "GND", 1, 1560.0, 620.0, 32.0, 12.0, 0.0),
        ],
        bbox=(1420.0, 510.0, 1580.0, 690.0),
        value="CODEC", footprint_name="QFN-16",
    )
    sws = {}
    for idx_s, sx in enumerate((500.0, 850.0, 1200.0), start=1):
        sws[f"SW{idx_s}"] = PcbComponent(
            comp_id=f"c_sw{idx_s}", designator=f"SW{idx_s}", layer_id=1, x=sx, y=1050.0, angle=0.0,
            pads=[
                PcbPad("1", "1", "KEY_ROW0", 12, sx, 1050.0, 52.0, 52.0, 32.0),
                PcbPad("2", "2", f"KEY_COL{idx_s}", 12, sx, 1180.0, 52.0, 52.0, 32.0),
            ],
            bbox=(sx - 40.0, 1010.0, sx + 40.0, 1220.0),
            value="KEY", footprint_name="SW_THT",
        )
    pcb = ParsedPcb(
        title="v321_art", uuid="u_v321",
        board_bbox=(0.0, 0.0, 1900.0, 1400.0),
        board_outline=[(0.0, 0.0), (1900.0, 0.0), (1900.0, 1400.0), (0.0, 1400.0)],
        cutouts=[], layers={1: {}, 2: {}, 15: {}, 16: {}, 17: {}, 18: {}},
        nets={"BUS0", "BUS1", "BUS2", "BUS3", "KEY_ROW0", "KEY_COL1", "KEY_COL2", "KEY_COL3", "AVCC_5V_AUD", "GND"},
        components={"U1": u_src, "U2": u_dst, **sws},
        tracks=[], vias=[], regions=[], pours=[], poured_count=0, silk_texts=[],
        footprint_outline_lines=[(200.0, 1360.0, 420.0, 1360.0)],
    )

    # 1. Parallel bus river (L3 / layer 16) + matrix_hv spine (L1 / layer 1)
    rv_res = route_bus_rivers(
        pcb,
        [
            BusRiverSpec("DATA_BUS", ("BUS0", "BUS1", "BUS2", "BUS3"), layer_id=1, width_mil=5.0, pitch_mil=14.0, grid_trunk_mode="parallel_river"),
            BusRiverSpec("KEY_ROWS", ("KEY_ROW0",), layer_id=1, width_mil=5.0, pitch_mil=12.0, grid_trunk_mode="matrix_hv"),
        ],
        fab_clearance_mil=4.5,
    )
    assert len(rv_res["routed_nets"]) == 5, rv_res
    assert "KEY_ROW0" in rv_res["routed_nets"]
    # Matrix spine should route 3 switches in <= 5 straight segments (not 50!)
    row_segs = [t for t in rv_res["tracks"] if t.net == "KEY_ROW0"]
    assert 1 <= len(row_segs) <= 5

    # 2. Glosser merges collinear splits and straightens a 6-mil micro-jog staircase cleanly with 0 collisions
    noisy_tracks = [
        TrackSpec("SIG_GLOSS", 16, 200.0, 200.0, 350.0, 200.0, 5.0, False),
        TrackSpec("SIG_GLOSS", 16, 350.0, 200.0, 500.0, 200.0, 5.0, False),  # collinear split!
        TrackSpec("SIG_GLOSS", 16, 500.0, 200.0, 506.0, 206.0, 5.0, False),  # 8.5 mil micro-jog up!
        TrackSpec("SIG_GLOSS", 16, 506.0, 206.0, 514.0, 206.0, 5.0, False),  # 8 mil top!
        TrackSpec("SIG_GLOSS", 16, 514.0, 206.0, 520.0, 200.0, 5.0, False),  # 8.5 mil micro-jog down!
        TrackSpec("SIG_GLOSS", 16, 520.0, 200.0, 900.0, 200.0, 5.0, False),
    ]
    glossed, g_stats = gloss_pcb_tracks(pcb, noisy_tracks, [], fab_clearance_mil=4.5)
    assert g_stats["segments_after"] < g_stats["segments_before"]
    assert g_stats["micro_jogs_straightened"] >= 1
    assert len(glossed) <= 2

    # 3. BoardPlan v3.21 schema + DSN `(autoroute_settings)`, `via_cost_bias`, `fpoline` keepout & covered inner pour skip
    bp_file = tmp_path / "plan_v321.json"
    bp_file.write_text(
        json.dumps(
            {
                "schema": "agent-eda-flow/board-plan/v1",
                "stackup": "JLC06161H-3313",
                "layer_directions": {"1": "free", "16": "free", "2": "free"},
                "via_cost_bias": "high",
                "skip_poured_power_nets": True,
                "gloss_tracks": True,
                "fabrication": {
                    "min_track_mil": 4.5,
                    "copper_clearance_mil": 4.5,
                    "edge_clearance_mil": 15.0,
                    "min_drill_mil": 8.0,
                    "min_hole_gap_mil": 10.0,
                    "min_annular_ring_mil": 3.0,
                },
                "pours": [
                    {
                        "name": "POUR_L4_AVCC",
                        "net": "AVCC_5V_AUD",
                        "layer_id": 17,
                        "order": 0,
                        "polygon_mil": [[250, 400], [600, 400], [600, 700], [250, 700]],
                    }
                ],
                "bus_rivers": [
                    {
                        "name": "DATA_BUS",
                        "nets": ["BUS0", "BUS1", "BUS2", "BUS3"],
                        "layer_id": 16,
                        "width_mil": 5.0,
                        "pitch_mil": 12.0,
                        "grid_trunk_mode": "parallel_river",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    bp = load_board_plan(bp_file)
    assert bp.via_cost_bias == "high"
    assert bp.layer_directions == {1: "free", 16: "free", 2: "free"}
    assert len(bp.bus_rivers) == 1
    covered = select_covered_inner_pour_nets(pcb, bp, {1, 16, 2})
    assert "AVCC_5V_AUD" in covered

    dsn_file = tmp_path / "v321.dsn"
    export_pcb_to_dsn(pcb, dsn_file, board_plan=bp, skip_plane_nets_on_4layer=True)
    dsn_txt = dsn_file.read_text(encoding="utf-8")
    rules_txt = dsn_file.with_suffix(".rules").read_text(encoding="utf-8")
    assert "(autoroute_settings" not in dsn_txt
    assert "(autoroute_settings" in rules_txt
    assert "(via_costs 85)" in rules_txt
    assert "(against_preferred_direction_trace_costs 1.22)" in rules_txt
    assert "fpoline_0_" in dsn_txt
    assert '(net AVCC_5V_AUD' not in dsn_txt and '(net "AVCC_5V_AUD"' not in dsn_txt

    # 4. Quantitative aesthetics X-ray (`audit_pcb_routing_aesthetics` + MCP `inspect_view='aesthetics'`)
    pcb.tracks = [PcbTrack(f"t{i}", t.net, t.layer_id, t.x1, t.y1, t.x2, t.y2, t.width, t.locked) for i, t in enumerate(rv_res["tracks"] + glossed)]
    pcb.vias = [PcbVia(f"v{i}", v.net, v.x, v.y, v.via_d, v.hole_d, v.locked) for i, v in enumerate(rv_res["vias"])]
    aes = inspect_pcb_spatial(pcb, view="aesthetics")
    assert aes["view"] == "aesthetics"
    assert aes["off_45_deg_count"] == 0
    assert aes["aesthetics_score"] >= 80.0
    assert audit_pcb_routing_aesthetics(pcb)["aesthetics_score"] == aes["aesthetics_score"]

    assert len(TOOLS) == 53
    mini_spec = {
        "board_name": "V321McpAes",
        "preset": "carbon-a4",
        "board": {"width": 1200, "height": 900, "layers": 6},
        "sheets": ["01_总线"],
        "blocks": [{"sheet": 1, "title": "总线", "parts": ["R1", "C1"], "keep_intact": True}],
        "parts": [
            {"id": "R1", "symbol": "RES", "footprint": "R0402", "value": "33R", "pins": {"1": "BUS0", "2": "GND"}},
            {"id": "C1", "symbol": "CAP", "footprint": "C0402", "value": "100nF", "pins": {"1": "BUS0", "2": "GND"}},
        ],
    }
    pdir = tmp_path / "v321_mcp"
    assert build_schematic_from_spec(mini_spec, pdir, use_client_lib=False, auto_hydrate=False)["ok"]
    mcp_a = dispatch_tool("eda_plan_init", {"project_path": str(pdir), "inspect_view": "aesthetics"})
    assert mcp_a["ok"] is True and mcp_a["view"] == "aesthetics"


def test_v322_blind_test_unshackled_defaults(tmp_path: Path) -> None:
    """v3.22 blind-test release fixes:
    1. 6L+ DSN defaults all signal layers (L1/L3/L6) to `free` + via_costs=72 (never turns L3 `off`!).
    2. Compact auto-sizer unlocks ultra-small/square boards (<40x30 mm) & preserves explicit `board_outline_mm`.
    3. Schematic off-sheet redline panels emit stackup-accurate 2L/4L/6L/8L+ discipline (never hardcoded 4L on 6L!).
    4. `eda_get_roadmap` surfaces v3.20–v3.21 capabilities (`bus_rivers`, `layer_directions`, `aesthetics`, `eda_pcb_inspect`).
    """
    from agent_eda_flow.board_plan import load_board_plan
    from agent_eda_flow.eprj3_parser import ParsedPcb, PcbComponent, PcbPad
    from agent_eda_flow.pcb_macros import estimate_compact_board_size_mil
    from agent_eda_flow.pcb_placer import auto_place_pcb
    from agent_eda_flow.sch_builder import build_schematic_from_spec
    from agent_eda_flow.specctra_dsn import export_pcb_to_dsn
    from agent_eda_flow.workflow_compiler import build_agent_roadmap

    # 1. 6-layer PCB without explicit `layer_directions` must default L1/L3/L6 to free (NOT `direction off`!)
    pcb6 = ParsedPcb(
        title="v322_6l",
        uuid="pcb_v322_6l",
        board_bbox=(0.0, 0.0, 1500.0, 1500.0),
        board_outline=[(0.0, 0.0), (1500.0, 0.0), (1500.0, 1500.0), (0.0, 1500.0)],
        cutouts=[],
        layers={1: {}, 15: {}, 16: {}, 17: {}, 18: {}, 2: {}},
        nets={"SIG_A", "GND"},
        components={
            "U1": PcbComponent(
                comp_id="c_u1",
                designator="U1",
                layer_id=1,
                x=750.0,
                y=750.0,
                angle=0.0,
                pads=[
                    PcbPad("1", "1", "SIG_A", 1, 650.0, 750.0, 12.0, 24.0, 0.0),
                    PcbPad("2", "2", "GND", 1, 670.0, 750.0, 12.0, 24.0, 0.0),
                ],
                bbox=(590.0, 590.0, 910.0, 910.0),
                value="ESP32-S31",
                footprint_name="QFN-80",
            ),
            "R1": PcbComponent(
                comp_id="c_r1",
                designator="R1",
                layer_id=1,
                x=1100.0,
                y=750.0,
                angle=0.0,
                pads=[
                    PcbPad("1", "1", "SIG_A", 1, 1080.0, 750.0, 20.0, 24.0, 0.0),
                    PcbPad("2", "2", "GND", 1, 1120.0, 750.0, 20.0, 24.0, 0.0),
                ],
                bbox=(1070.0, 730.0, 1130.0, 770.0),
                value="10k",
                footprint_name="R0402",
            ),
        },
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    dsn_path = tmp_path / "v322_6l_default.dsn"
    export_pcb_to_dsn(pcb6, dsn_path, board_plan=None, skip_plane_nets_on_4layer=True)
    dsn_txt = dsn_path.read_text(encoding="utf-8")
    rules_txt = dsn_path.with_suffix(".rules").read_text(encoding="utf-8")
    assert "(direction off)" not in dsn_txt
    assert "(direction horizontal)" not in dsn_txt
    assert "(direction vertical)" not in dsn_txt
    assert "(via_costs 72)" in rules_txt

    # 2. Compact auto-sizer unlocks tiny square boards (<1600x1200) & honors explicit `board_outline_mm` without anchors
    est_w, est_h = estimate_compact_board_size_mil(pcb6, compact=True, dual_side=True)
    assert est_w < 1200.0 and est_h < 1200.0
    assert 0.85 <= (est_w / est_h) <= 1.15  # Preserves 1:1 square aspect ratio instead of forcing 1.42 landscape!

    bp_path = tmp_path / "sq_plan.json"
    bp_path.write_text(
        json.dumps(
            {
                "schema": "agent-eda-flow/board-plan/v1",
                "stackup": "JLC06161H-3313",
                "fabrication": {
                    "min_track_mil": 4.0,
                    "copper_clearance_mil": 4.0,
                    "edge_clearance_mil": 15.0,
                    "min_drill_mil": 8.0,
                    "min_hole_gap_mil": 10.0,
                    "min_annular_ring_mil": 3.0,
                },
                "corner_radius_mm": 3.0,
                "board_outline_mm": [[0, 0], [38, 0], [38, 38], [0, 38]],
                "anchors": [],
            }
        ),
        encoding="utf-8",
    )
    bp_sq = load_board_plan(bp_path)
    placed_sq = auto_place_pcb(pcb6, auto_resize_board=True, board_plan=bp_sq, compact=True, dual_side=True)
    assert placed_sq.get("board_size_mil") is None  # Must NOT overwrite Agent's explicit 38x38 mm outline!

    # 3. Schematic off-sheet redline panel matches real 6L stackup (no false "四层板铁律" on 6L board!)
    spec6 = {
        "board_name": "V322SixLayerPanel",
        "preset": "carbon-a4",
        "schematic_only": True,
        "board": {"width_mil": 1500, "height_mil": 1500, "layers": 6, "stackup": "JLC06161H-3313"},
        "sheets": ["01_电源"],
        "blocks": [{"sheet": 1, "title": "电源退耦", "parts": ["R1", "C1", "C2"], "keep_intact": True}],
        "parts": [
            {"id": "R1", "sheet": 1, "mpn": "0402WGF1002TCE", "lcsc": "C25744", "footprint": "0402", "value": "10k", "pins": {"1": "VDD_3V3", "2": "EN_RC"}},
            {"id": "C1", "sheet": 1, "mpn": "CL05B104KO5NNNC", "lcsc": "C1525", "footprint": "0402", "value": "100nF", "pins": {"1": "EN_RC", "2": "GND"}},
            {"id": "C2", "sheet": 1, "mpn": "CL05B104KO5NNNC", "lcsc": "C1525", "footprint": "0402", "value": "100nF", "pins": {"1": "VDD_3V3", "2": "GND"}},
        ],
    }
    pdir6 = tmp_path / "v322_6l_sch"
    res6 = build_schematic_from_spec(spec6, pdir6, use_client_lib=False, auto_hydrate=False)
    assert res6["ok"], res6
    sch6_txt = next((pdir6 / "sch" / "Schematic1").glob("*.esch2")).read_text(encoding="utf-8")
    assert "六层叠层纪律" in sch6_txt and "六层板铁律" in sch6_txt
    assert "四层板铁律" not in sch6_txt

    # 4. `build_agent_roadmap` exposes v3.21 capabilities to first-time Agents
    rm = build_agent_roadmap()
    rm_txt = json.dumps(rm, ensure_ascii=False)
    assert "bus_rivers" in rm_txt
    assert "layer_directions" in rm_txt
    assert "pcb-inspect --path <OUT_DIR> --view aesthetics" in rm_txt
    assert "eda_pcb_inspect" in rm_txt
