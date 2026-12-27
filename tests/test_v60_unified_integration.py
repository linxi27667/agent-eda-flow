"""v6.0 unified integration tests: cross-module stackup, layer-role swap, parser orphan PAD_NET & orchestrator parity."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_eda_flow.eprj3_parser import ParsedPcb, RawDoc, parse_pcb_from_docs
from agent_eda_flow.sch_builder import _resolve_board_layers_and_stackup


def _write_plan(tmp_path: Path, payload: dict) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    p = tmp_path / "plan.json"
    p.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return p


def _synthetic_6l_pcb() -> ParsedPcb:
    return ParsedPcb(
        uuid="pcb_6l_test",
        title="Synthetic6L",
        board_bbox=(0.0, 0.0, 2000.0, 1500.0),
        board_outline=[(0.0, 0.0), (2000.0, 0.0), (2000.0, 1500.0), (0.0, 1500.0)],
        cutouts=[],
        layers={
            1: {"layerName": "TopLayer"},
            15: {"layerName": "InnerLayer1"},
            16: {"layerName": "InnerLayer2"},
            17: {"layerName": "InnerLayer3"},
            18: {"layerName": "InnerLayer4"},
            2: {"layerName": "BottomLayer"},
        },
        nets=set(),
        components={},
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )


def test_v60_sch_builder_delegates_to_stackup_resolver_and_supports_custom_stackup() -> None:
    assert _resolve_board_layers_and_stackup({"board": {"layers": 10}}) == (10, "JLC10161H-3313")
    assert _resolve_board_layers_and_stackup({"board": {"layers": 12}}) == (12, "JLC12161H-3313")
    assert _resolve_board_layers_and_stackup({"board": {"layers": 6, "stackup": "JLC06161H-7628"}}) == (
        6,
        "JLC06161H-7628",
    )
    with pytest.raises(ValueError):
        _resolve_board_layers_and_stackup({"board": {"layers": 1}})
    with pytest.raises(ValueError):
        _resolve_board_layers_and_stackup({"board": {"layers": 14}})
    with pytest.raises(ValueError):
        _resolve_board_layers_and_stackup({"board": {"layers": 12, "stackup": "JLC04161H-7628"}})

    custom = {
        "code": "FABX-6L-CUSTOM-1.6MM",
        "vendor": "FabX",
        "board_thickness_mm": 1.6,
        "copper_layers": [
            {"physical_index": 1, "eda_layer_id": 1, "name": "L1_TOP", "role": "SIGNAL", "copper_oz": 1.0, "dielectric_below_mil": 4.0, "er_below": 4.0},
            {"physical_index": 2, "eda_layer_id": 15, "name": "L2_GND", "role": "PLANE", "copper_oz": 0.5, "dielectric_below_mil": 16.0, "er_below": 4.2},
            {"physical_index": 3, "eda_layer_id": 16, "name": "L3_SIG", "role": "SIGNAL", "copper_oz": 0.5, "dielectric_below_mil": 16.0, "er_below": 4.2},
            {"physical_index": 4, "eda_layer_id": 17, "name": "L4_PWR", "role": "PLANE", "copper_oz": 0.5, "dielectric_below_mil": 16.0, "er_below": 4.2},
            {"physical_index": 5, "eda_layer_id": 18, "name": "L5_SIG", "role": "SIGNAL", "copper_oz": 0.5, "dielectric_below_mil": 4.0, "er_below": 4.0},
            {"physical_index": 6, "eda_layer_id": 2, "name": "L6_BOT", "role": "SIGNAL", "copper_oz": 1.0},
        ],
    }
    assert _resolve_board_layers_and_stackup({"board": {"custom_stackup": custom}}) == (6, "FABX-6L-CUSTOM-1.6MM")


def test_v60_parser_ignores_orphan_pad_net_records_from_replaced_footprint() -> None:
    """Regression for HUMAN-ANOM-02: orphan PAD_NET records with stale elem_id must NOT poison active pads."""
    fp_doc = RawDoc(
        doc_type="FOOTPRINT",
        uuid="fp_active",
        client="test",
        records={
            "e_pad1": (1, "PAD", {"num": "1", "layerId": 1, "centerX": 0.0, "centerY": 0.0, "defaultPad": {"width": 20.0, "height": 20.0}}),
            "e_pad2": (1, "PAD", {"num": "2", "layerId": 1, "centerX": 40.0, "centerY": 0.0, "defaultPad": {"width": 20.0, "height": 20.0}}),
        },
    )
    pcb_doc = RawDoc(
        doc_type="PCB",
        uuid="pcb_orphan_test",
        client="test",
        records={
            "c1": (1, "COMPONENT", {"layerId": 1, "x": 100.0, "y": 100.0, "rotation": 0.0}),
            "a1": (1, "ATTR", {"parentId": "c1", "key": "Designator", "value": "U1"}),
            "a2": (1, "ATTR", {"parentId": "c1", "key": "Footprint", "value": "fp_active"}),
            # Active pad 1 connected to VCC3V3; active pad 2 is legitimately unconnected!
            json.dumps(["PAD_NET", "c1", "1", "e_pad1"]): (2, "PAD_NET", {"padNet": "VCC3V3"}),
            # Historical orphan PAD_NET from a previous footprint had pad 2 connected to WRONG_NET and pad 1 to OLD_NET!
            json.dumps(["PAD_NET", "c1", "1", "e_stale_old1"]): (1, "PAD_NET", {"padNet": "OLD_NET"}),
            json.dumps(["PAD_NET", "c1", "2", "e_stale_old2"]): (1, "PAD_NET", {"padNet": "WRONG_NET"}),
        },
    )
    pcb = parse_pcb_from_docs([fp_doc, pcb_doc])
    u1_pads = {p.num: p.net for p in pcb.components["U1"].pads}
    assert u1_pads["1"] == "VCC3V3"
    assert u1_pads["2"] == ""
