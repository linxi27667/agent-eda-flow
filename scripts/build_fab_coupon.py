"""Create a disposable, three-part board and predeclare its expected connectivity."""

import argparse
import json
from pathlib import Path

from agent_eda_flow.eprj3_parser import load_project_docs, parse_pcb_from_docs
from agent_eda_flow.pcb_writer import PcbPatch, PourSpec, TrackSpec, ViaSpec, write_pcb_patch
from agent_eda_flow.sch_builder import build_schematic_from_spec


def build(target: Path, layers: int):
    target.mkdir(parents=True, exist_ok=False)
    project = target / "board"
    six = layers == 6
    signal = "SIG_L4_BUS"
    power = "VDD3V3"
    pairs = [("R1", power, signal), ("R2", signal, "GND"), ("C1", power, "GND")]
    spec = {
        "schema": "agent-eda-flow/sch-spec/v1",
        "board_name": f"Coupon{layers}L",
        "board": {
            "width_mil": 1800 if six else 1560,
            "height_mil": 1200 if six else 980,
            "layers": layers,
            "stackup": "JLC06161H-3313" if six else "JLC04161H-7628",
        },
        "sheets": ["01_Passive"],
        "blocks": [{"id": "core", "title": "Passive", "sheet": 1}],
        "parts": [
            {
                "id": ref,
                "lcsc": "C14663" if ref == "C1" else "C17414",
                "value": "100nF" if ref == "C1" else "10k",
                "footprint": ref[0] + "0603",
                "sheet": 1,
                "block": "core",
                "pins": {"1": left, "2": right},
            }
            for ref, left, right in pairs
        ],
    }
    result = build_schematic_from_spec(spec, project, use_client_lib=False)
    if not result["ok"]:
        raise ValueError(result.get("error", "schematic build failed"))
    pcb = parse_pcb_from_docs(load_project_docs(project))
    _, _, w, h = pcb.board_bbox
    poly = [(30, 30), (w - 30, 30), (w - 30, h - 30), (30, h - 30)]
    patch = PcbPatch()
    anchors = {}
    offsets = {"R1.1": 160, "R1.2": -80, "R2.1": -80, "R2.2": 80, "C1.1": 160, "C1.2": -80}
    for ref, _, _ in pairs:
        for p in pcb.components[ref].pads:
            key = f"{ref}.{p.num}"
            at = (p.x, p.y + offsets[key] * (1 if six else 0.8))
            anchors.setdefault(p.net, []).append(at)
            patch.tracks.append(TrackSpec(p.net, 1, p.x, p.y, *at, 8 if p.net == signal else 12))
            patch.vias.append(ViaSpec(p.net, *at))
    for net, lid in [(signal, 17 if six else 2)] + ([(power, 16)] if six else []):
        a, b = anchors[net]
        patch.tracks.append(TrackSpec(net, lid, *a, *b, 8 if net == signal else 12))
    planes = []
    for lid, net in [(15, "GND"), (18, "GND") if six else (16, power)]:
        patch.pours.append(PourSpec(net, lid, poly, f"POUR_{lid}_SOLID_{net}"))
        planes.append(
            {
                "layer": lid,
                "net": net,
                "anchors_mm": [[round(v * 0.0254, 6) for v in xy] for xy in anchors[net]],
                "allowed_voids_mm": [],
                "paths": [],
            }
        )
    a, b = anchors[signal]
    # A fixed segment of the signal lead above L2, excluding the via clearance at the end.
    planes[0]["paths"] = [
        {
            "net": signal,
            "signal_layer": 1,
            "points_mm": [
                [round(a[0] * 0.0254, 6), round((a[1] + offset) * 0.0254, 6)] for offset in [33, 60]
            ],
        }
    ]
    write_pcb_patch(project, patch)
    plan = {
        "schema": "agent-eda-flow/planes/v1",
        "source": f"Passive {layers}L coupon design intent, revision A",
        "layers": layers,
        "planes": planes,
    }
    (target / "planes.json").write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    return project


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--layers", choices=[4, 6], required=True, type=int)
    args = parser.parse_args()
    print(build(args.directory, args.layers))
