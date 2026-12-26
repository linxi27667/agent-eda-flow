"""v6.0 unified integration tests: cross-module stackup, layer-role swap, parser orphan PAD_NET & orchestrator parity."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_eda_flow.board_orchestrator import build_plan_preview
from agent_eda_flow.board_plan import load_board_plan
from agent_eda_flow.candidate_optimizer import guard_local_patch
from agent_eda_flow.eprj3_parser import ParsedPcb, RawDoc, parse_pcb_from_docs
from agent_eda_flow.pcb_router import _derive_plane_layer_sets, _resolve_signal_layers
from agent_eda_flow.pcb_writer import PcbPatch, TrackSpec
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


def test_v60_same_layer_count_inner_role_swap_propagates_to_all_routing_entries(tmp_path: Path) -> None:
    """Swapping inner SIGNAL/PLANE roles on a 6L board forces board_plan, pcb_router, and local_repair to obey."""
    base_fab = {
        "min_track_mil": 4,
        "copper_clearance_mil": 4,
        "edge_clearance_mil": 12,
        "min_drill_mil": 8,
        "min_hole_gap_mil": 9,
        "min_annular_ring_mil": 3,
    }
    # Config A: L2(15)=PLANE, L3(16)=SIGNAL, L4(17)=SIGNAL, L5(18)=PLANE
    plan_a = load_board_plan(
        _write_plan(
            tmp_path / "a",
            {
                "schema": "agent-eda-flow/board-plan/v1",
                "stackup": "JLC06161H-3313",
                "fabrication": base_fab,
                "layer_roles": {"15": "PLANE", "16": "SIGNAL", "17": "SIGNAL", "18": "PLANE"},
                "bus_rivers": [{"name": "SPI_BUS", "nets": ["SPI_CLK", "SPI_MOSI"]}],
                "diff_pairs": [{"pos": "USB_DP", "neg": "USB_DM", "width_mil": 5, "gap_mil": 6}],
            },
        )
    )
    # Config B (swapped inner roles on SAME 6L stackup): L2(15)=SIGNAL, L3(16)=PLANE, L4(17)=PLANE, L5(18)=SIGNAL
    (tmp_path / "b").mkdir(parents=True, exist_ok=True)
    plan_b = load_board_plan(
        _write_plan(
            tmp_path / "b",
            {
                "schema": "agent-eda-flow/board-plan/v1",
                "stackup": "JLC06161H-3313",
                "fabrication": base_fab,
                "layer_roles": {"15": "SIGNAL", "16": "PLANE", "17": "PLANE", "18": "SIGNAL"},
                "bus_rivers": [{"name": "SPI_BUS", "nets": ["SPI_CLK", "SPI_MOSI"]}],
                "diff_pairs": [{"pos": "USB_DP", "neg": "USB_DM", "width_mil": 5, "gap_mil": 6}],
            },
        )
    )
    pcb = _synthetic_6l_pcb()

    sig_a = _resolve_signal_layers(pcb, plan_a)
    sig_b = _resolve_signal_layers(pcb, plan_b)
    assert set(sig_a) == {1, 16, 17, 2}
    assert set(sig_b) == {1, 15, 18, 2}
    assert plan_a.bus_rivers[0].layer_id in {1, 16, 17, 2}
    assert plan_b.bus_rivers[0].layer_id in {1, 15, 18, 2}
    assert set(plan_b.diff_pairs[0].layers) <= {1, 15, 18, 2}

    planes_a, _, _ = _derive_plane_layer_sets(pcb, plan_a)
    planes_b, _, _ = _derive_plane_layer_sets(pcb, plan_b)
    assert {15, 18} <= planes_a
    assert {16, 17} <= planes_b

    # Local repair guard must reject a track placed on swapped plane layer 16 under plan_b!
    bad_patch = PcbPatch(tracks=[TrackSpec("SPI_CLK", 16, 100.0, 100.0, 200.0, 100.0, 5.0)])
    g_bad = guard_local_patch(
        bad_patch,
        allowed_routing_layers=plan_b.eligible_routing_layers,
        forbidden_plane_layers=plan_b.resolved_stackup.plane_layer_ids,
    )
    assert g_bad["allowed"] is False
    codes = {v["code"] for v in g_bad["violations"]}
    assert "PATCH_DISALLOWED_LAYER" in codes
    assert "PATCH_PLANE_LAYER_CONFLICT" in codes

    # Valid track on newly promoted signal layer 15 passes layer guard!
    ok_patch = PcbPatch(tracks=[TrackSpec("SPI_CLK", 15, 100.0, 100.0, 200.0, 100.0, 5.0)])
    g_ok = guard_local_patch(
        ok_patch,
        allowed_routing_layers=plan_b.eligible_routing_layers,
        forbidden_plane_layers=plan_b.resolved_stackup.plane_layer_ids,
    )
    assert g_ok["allowed"] is True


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


def test_v60_orchestrator_preview_includes_unified_resolved_stackup(tmp_path: Path) -> None:
    prev = build_plan_preview(tmp_path, {"stackup": "JLC12161H-1080"})
    assert prev["resolved_stackup"] is not None
    assert prev["resolved_stackup"]["layer_count"] == 12
    assert prev["resolved_stackup"]["code"] == "JLC12161H-1080"
    assert prev["stackup_resolution_error"] is None

    bad = build_plan_preview(tmp_path, {"layers": 16, "stackup": "JLC12161H-1080"})
    assert bad["resolved_stackup"] is None
    assert bad["stackup_resolution_error"] is not None
