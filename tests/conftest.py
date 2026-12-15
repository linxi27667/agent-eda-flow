from __future__ import annotations

import json
import re
import zipfile
from pathlib import Path

import pytest

from agent_eda_flow.board_plan import load_board_plan
from agent_eda_flow.eprj3_parser import active_copper_layers, load_project_docs, parse_pcb_from_docs
from agent_eda_flow.pcb_writer import PcbPatch, PourSpec, TrackSpec, ViaSpec, write_pcb_patch
from agent_eda_flow.sch_builder import build_schematic_from_spec


@pytest.fixture
def six_layer_board(tmp_path: Path):
    # 2. Build a real 6-layer .eprj3 project via sch_builder (board.layers = 6, stackup = JLC06161H-3313)
    proj_dir = tmp_path / "six_layer_demo"
    spec = {
        "schema": "agent-eda-flow/sch-spec/v1",
        "board_name": "SixLayer_Audio_Probe",
        "board": {"width_mil": 1800, "height_mil": 1200, "layers": 6, "stackup": "JLC06161H-3313"},
        "sheets": ["01_SixLayer_Core"],
        "blocks": [{"id": "blk_core", "title": "6L Core", "sheet": 1}],
        "parts": [
            {
                "id": "R1",
                "lcsc": "C17414",
                "value": "10k",
                "footprint": "R0603",
                "sheet": 1,
                "block": "blk_core",
                "pins": {"1": "VDD3V3", "2": "SIG_L4_BUS"},
            },
            {
                "id": "R2",
                "lcsc": "C17414",
                "value": "10k",
                "footprint": "R0603",
                "sheet": 1,
                "block": "blk_core",
                "pins": {"1": "SIG_L4_BUS", "2": "GND"},
            },
            {
                "id": "C1",
                "lcsc": "C14663",
                "value": "100nF",
                "footprint": "C0603",
                "sheet": 1,
                "block": "blk_core",
                "pins": {"1": "VDD3V3", "2": "GND"},
            },
        ],
    }
    sb = build_schematic_from_spec(spec, proj_dir, use_client_lib=False)
    assert sb["ok"] is True, sb

    pcb_seed = parse_pcb_from_docs(load_project_docs(proj_dir))
    assert active_copper_layers(pcb_seed) == [1, 2, 15, 16, 17, 18]

    # 3. Validate 6-layer BoardPlan (`JLC06161H-3313`) against the clean 6-layer seed
    plan_file = tmp_path / "six_layer_plan.json"
    plan_file.write_text(
        json.dumps(
            {
                "schema": "agent-eda-flow/board-plan/v1",
                "stackup": "JLC06161H-3313",
                "fabrication": {
                    "min_track_mil": 6.0,
                    "copper_clearance_mil": 6.0,
                    "edge_clearance_mil": 15.0,
                    "min_drill_mil": 12.0,
                    "min_hole_gap_mil": 12.0,
                    "min_annular_ring_mil": 5.0,
                    "source": {
                        "url": "https://jlcpcb.com/capabilities/pcb-capabilities",
                        "section": "6-Layer 1oz",
                        "basis": "Standard 6-layer rules",
                    },
                },
                "nets": [
                    {
                        "name": "SIG_L4_BUS",
                        "min_width_mil": 6.0,
                        "priority": True,
                        "layers": [1, 16, 17, 2],
                        "source": {
                            "url": "https://jlcpcb.com/capabilities/pcb-capabilities",
                            "section": "Inner signal",
                            "basis": "Route on inner L3/L4",
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    bp = load_board_plan(plan_file)
    bp.validate_board(pcb_seed)

    # 4. Route SIG_L4_BUS explicitly through plated through-vias onto inner layer 17 (G3),
    #    route VDD3V3 on inner layer 16 (G2), and pour solid GND planes on L2 (15) & L5 (18)!
    p_r1_1 = next(p for p in pcb_seed.components["R1"].pads if p.net == "VDD3V3")
    p_r1_2 = next(p for p in pcb_seed.components["R1"].pads if p.net == "SIG_L4_BUS")
    p_r2_1 = next(p for p in pcb_seed.components["R2"].pads if p.net == "SIG_L4_BUS")
    p_r2_2 = next(p for p in pcb_seed.components["R2"].pads if p.net == "GND")
    p_c1_1 = next(p for p in pcb_seed.components["C1"].pads if p.net == "VDD3V3")
    p_c1_2 = next(p for p in pcb_seed.components["C1"].pads if p.net == "GND")

    bx1, by1, bx2, by2 = pcb_seed.board_bbox
    pour_poly = [(bx1 + 30.0, by1 + 30.0), (bx2 - 30.0, by1 + 30.0), (bx2 - 30.0, by2 - 30.0), (bx1 + 30.0, by2 - 30.0)]

    v_sig_a = (p_r1_2.x, p_r1_2.y - 80.0)
    v_sig_b = (p_r2_1.x, p_r2_1.y - 80.0)
    v_vdd_a = (p_r1_1.x, p_r1_1.y + 160.0)
    v_vdd_b = (p_c1_1.x, p_c1_1.y + 160.0)
    v_gnd_a = (p_r2_2.x, p_r2_2.y + 80.0)
    v_gnd_b = (p_c1_2.x, p_c1_2.y - 80.0)

    patch = PcbPatch(
        tracks=[
            # SIG_L4_BUS: L1 stub -> via -> L4(17, G3) inner trace -> via -> L1 stub
            TrackSpec("SIG_L4_BUS", 1, p_r1_2.x, p_r1_2.y, v_sig_a[0], v_sig_a[1], 8.0),
            TrackSpec("SIG_L4_BUS", 17, v_sig_a[0], v_sig_a[1], v_sig_b[0], v_sig_b[1], 8.0),
            TrackSpec("SIG_L4_BUS", 1, v_sig_b[0], v_sig_b[1], p_r2_1.x, p_r2_1.y, 8.0),
            # VDD3V3: L1 stub -> via -> L3(16, G2) inner trace -> via -> L1 stub
            TrackSpec("VDD3V3", 1, p_r1_1.x, p_r1_1.y, v_vdd_a[0], v_vdd_a[1], 12.0),
            TrackSpec("VDD3V3", 16, v_vdd_a[0], v_vdd_a[1], v_vdd_b[0], v_vdd_b[1], 12.0),
            TrackSpec("VDD3V3", 1, v_vdd_b[0], v_vdd_b[1], p_c1_1.x, p_c1_1.y, 12.0),
            # GND: L1 stubs into through-vias anchored to solid L2(15) & L5(18) planes
            TrackSpec("GND", 1, p_r2_2.x, p_r2_2.y, v_gnd_a[0], v_gnd_a[1], 12.0),
            TrackSpec("GND", 1, p_c1_2.x, p_c1_2.y, v_gnd_b[0], v_gnd_b[1], 12.0),
        ],
        vias=[
            ViaSpec("SIG_L4_BUS", v_sig_a[0], v_sig_a[1], 24.2, 12.1),
            ViaSpec("SIG_L4_BUS", v_sig_b[0], v_sig_b[1], 24.2, 12.1),
            ViaSpec("VDD3V3", v_vdd_a[0], v_vdd_a[1], 24.2, 12.1),
            ViaSpec("VDD3V3", v_vdd_b[0], v_vdd_b[1], 24.2, 12.1),
            ViaSpec("GND", v_gnd_a[0], v_gnd_a[1], 24.2, 12.1),
            ViaSpec("GND", v_gnd_b[0], v_gnd_b[1], 24.2, 12.1),
        ],
        pours=[
            PourSpec("GND", 15, pour_poly, "POUR_L2_SOLID_GND", order=0),
            PourSpec("GND", 18, pour_poly, "POUR_L5_SOLID_GND", order=0),
        ],
    )
    write_pcb_patch(proj_dir, patch)

    pcb_6l = parse_pcb_from_docs(load_project_docs(proj_dir))
    assert active_copper_layers(pcb_6l) == [1, 2, 15, 16, 17, 18]

    return proj_dir, pcb_6l


def draw_stroke(data, points, width="0.2500"):
    aperture = max(map(int, re.findall(rb"%ADD([0-9]+)", data))) + 1
    a, b = points
    command = (f"%ADD{aperture}C,{width}*%\nD{aperture}*\n"
               f"X{a[0]}Y{a[1]}D02*\nX{b[0]}Y{b[1]}D01*\nM02*")
    assert data.count(b"M02*") == 1
    return data.replace(b"M02*", command.encode())


@pytest.fixture
def fab6(six_layer_board, tmp_path):
    """Keep legacy flash-only copper intact. Add measured paths to a separate ZIP."""
    from agent_eda_flow.tapeout_signoff import export_golden_fab_bundle

    project, board = six_layer_board
    bundle = export_golden_fab_bundle(project, tmp_path / "fab_6l")
    with zipfile.ZipFile(bundle["gerber_zip"]) as z:
        old = {name: z.read(name) for name in z.namelist()}
    ground = [(round(v.x * 254), round(v.y * 254)) for v in board.vias if v.net == "GND"]
    files = {k: draw_stroke(v, ground, "1.0000") if k.endswith((".G1", ".G4")) else v
             for k, v in old.items()}
    bundle["gerber_zip"] = tmp_path / "connections.zip"
    with zipfile.ZipFile(bundle["gerber_zip"], "w") as z:
        for k, data in files.items():
            z.writestr(k, data)
    return bundle, files, old
