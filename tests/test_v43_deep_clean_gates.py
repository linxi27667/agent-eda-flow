"""Comprehensive regression tests for v4.3 deep-clean physical hard gates & pain_points fixes."""

from __future__ import annotations

import json
from pathlib import Path

from agent_eda_flow import mcp_server
from agent_eda_flow.board_plan import (
    Anchor,
    BoardPlan,
    Fabrication,
    NetRule,
    Proximity,
    Source,
    load_board_plan,
    verify_board_plan,
)
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbVia,
    PouredIsland,
)
from agent_eda_flow.gerber_ir import parse_rs274x_gerber
from agent_eda_flow.handoff import _detect_hse_mhz
from agent_eda_flow.pcb_audit import audit_pcb_geometry
from agent_eda_flow.pcb_inspector import plan_split_power_planes
from agent_eda_flow.pcb_macros import estimate_compact_board_size_mil
from agent_eda_flow.pcb_placer import (
    auto_place_pcb,
    decongest_pcb_placement,
    synthesize_an2867_crystal_tracks,
    synthesize_emc_keepouts_and_slots,
)
from agent_eda_flow.pcb_router import (
    _rescue_unrouted_fine_grid,
    synthesize_post_route_fanout_and_pours,
)
from agent_eda_flow.power_graph import solve_dc_power_graph
from agent_eda_flow.workflow_compiler import build_agent_roadmap


def _layers_6l() -> dict[int, dict[str, str]]:
    return {
        1: {"layerName": "TopLayer"},
        2: {"layerName": "BottomLayer"},
        15: {"layerName": "Inner1"},
        16: {"layerName": "Inner2"},
        17: {"layerName": "Inner3"},
        18: {"layerName": "Inner4"},
    }


def _layers_4l() -> dict[int, dict[str, str]]:
    return {
        1: {"layerName": "TopLayer"},
        2: {"layerName": "BottomLayer"},
        15: {"layerName": "Inner1"},
        16: {"layerName": "Inner2"},
    }


def _make_xtal_pcb(*, sideways_caps: bool = False, flip_polarity: bool = False, cap_on_bot: bool = False, add_via: bool = False) -> ParsedPcb:
    # MCU U1 centered at (1000, 1000); OSC pins along south edge y=820
    u1 = PcbComponent(
        "u1", "U1", 1, 1000.0, 1000.0, 0.0,
        mpn="STM32H750VBT6",
        pads=[
            PcbPad("12", "p12", "HSE_IN", 1, 980.0, 820.0, 12.0, 40.0),
            PcbPad("13", "p13", "HSE_OUT", 1, 1020.0, 820.0, 12.0, 40.0),
            PcbPad("10", "p10", "GND", 1, 960.0, 820.0, 12.0, 40.0),
            PcbPad("11", "p11", "VDD3V3", 1, 1040.0, 820.0, 12.0, 40.0),
            PcbPad("48", "p48", "VCAP1", 1, 1180.0, 1000.0, 40.0, 12.0),
            PcbPad("49", "p49", "GND", 1, 1180.0, 1020.0, 40.0, 12.0),
        ],
        bbox=(820.0, 820.0, 1180.0, 1180.0),
    )
    if sideways_caps:
        # Bad sideways C27 -- X1 -- C28 at y=550
        x1 = PcbComponent(
            "x1", "X1", 1, 1000.0, 550.0, 0.0,
            mpn="X322525MOB4SI", value="25MHz",
            pads=[
                PcbPad("1", "xp1", "HSE_IN", 1, 960.0, 520.0, 40.0, 35.0),
                PcbPad("2", "xp2", "GND", 1, 1040.0, 520.0, 40.0, 35.0),
                PcbPad("3", "xp3", "HSE_OUT", 1, 1040.0, 580.0, 40.0, 35.0),
                PcbPad("4", "xp4", "GND", 1, 960.0, 580.0, 40.0, 35.0),
            ],
            bbox=(935.0, 500.0, 1065.0, 600.0),
        )
        c27 = PcbComponent(
            "c27", "C27", 2 if cap_on_bot else 1, 860.0, 550.0, 90.0,
            mpn="C0402", value="18pF",
            pads=[
                PcbPad("1", "c27p1", "HSE_IN", 2 if cap_on_bot else 1, 860.0, 570.0, 22.0, 22.0),
                PcbPad("2", "c27p2", "GND", 2 if cap_on_bot else 1, 860.0, 530.0, 22.0, 22.0),
            ],
            bbox=(845.0, 515.0, 875.0, 585.0),
        )
        c28 = PcbComponent(
            "c28", "C28", 1, 1140.0, 550.0, 90.0,
            mpn="C0402", value="18pF",
            pads=[
                PcbPad("1", "c28p1", "HSE_OUT", 1, 1140.0, 570.0, 22.0, 22.0),
                PcbPad("2", "c28p2", "GND", 1, 1140.0, 530.0, 22.0, 22.0),
            ],
            bbox=(1125.0, 515.0, 1155.0, 585.0),
        )
    else:
        # Compliant ST AN2867 sandwich: U1 (y=820) -> C27/C28 (y=685, inner-sig outer-GND) -> X1 (y=570)
        x1 = PcbComponent(
            "x1", "X1", 1, 1000.0, 570.0, 0.0,
            mpn="X322525MOB4SI", value="25MHz",
            pads=[
                PcbPad("1", "xp1", "HSE_IN", 1, 960.0, 595.0, 40.0, 35.0),
                PcbPad("2", "xp2", "GND", 1, 1040.0, 595.0, 40.0, 35.0),
                PcbPad("3", "xp3", "HSE_OUT", 1, 1040.0, 545.0, 40.0, 35.0),
                PcbPad("4", "xp4", "GND", 1, 960.0, 545.0, 40.0, 35.0),
            ],
            bbox=(935.0, 520.0, 1065.0, 620.0),
        )
        # Normal: C27 at x=932.5 -> sig pad inner (952.5), GND pad outer (912.5); flipped reverses them
        c27_sig_x, c27_gnd_x = (912.5, 952.5) if flip_polarity else (952.5, 912.5)
        c28_sig_x, c28_gnd_x = (1087.5, 1047.5) if flip_polarity else (1047.5, 1087.5)
        c27 = PcbComponent(
            "c27", "C27", 2 if cap_on_bot else 1, 932.5, 685.0, 0.0,
            mpn="C0402", value="18pF",
            pads=[
                PcbPad("1", "c27p1", "HSE_IN", 2 if cap_on_bot else 1, c27_sig_x, 685.0, 22.0, 22.0),
                PcbPad("2", "c27p2", "GND", 2 if cap_on_bot else 1, c27_gnd_x, 685.0, 22.0, 22.0),
            ],
            bbox=(898.0, 670.0, 967.0, 700.0),
        )
        c28 = PcbComponent(
            "c28", "C28", 1, 1067.5, 685.0, 180.0,
            mpn="C0402", value="18pF",
            pads=[
                PcbPad("1", "c28p1", "HSE_OUT", 1, c28_sig_x, 685.0, 22.0, 22.0),
                PcbPad("2", "c28p2", "GND", 1, c28_gnd_x, 685.0, 22.0, 22.0),
            ],
            bbox=(1033.0, 670.0, 1102.0, 700.0),
        )

    vias = [PcbVia("vx1", "HSE_IN", 960.0, 640.0, 14.0, 8.0)] if add_via else []
    return ParsedPcb(
        title="XtalTest",
        uuid="uxtal",
        board_bbox=(0.0, 0.0, 2000.0, 1800.0),
        board_outline=[(0.0, 0.0), (2000.0, 0.0), (2000.0, 1800.0), (0.0, 1800.0)],
        cutouts=[],
        layers=_layers_6l(),
        nets={"GND", "VDD3V3", "HSE_IN", "HSE_OUT", "VCAP1"},
        components={"U1": u1, "X1": x1, "C27": c27, "C28": c28},
        tracks=[],
        vias=vias,
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )


def test_6l_outer_gnd_pour_defaults_none_and_respects_explicit_override() -> None:
    pcb6 = _make_xtal_pcb()
    res_default = synthesize_post_route_fanout_and_pours(pcb6, include_plane_fanout=False, include_perimeter_stitch=False, include_pours=True)
    pour_layers_6 = {p.layer_id for p in res_default["pours"]}
    assert 1 not in pour_layers_6 and 2 not in pour_layers_6
    assert 15 in pour_layers_6 and 18 in pour_layers_6
    assert res_default["stats"]["outer_layer_gnd_pour_effective"] == "none"

    # Explicit override still allows outer pour when user asks for it
    res_explicit = synthesize_post_route_fanout_and_pours(
        pcb6, include_plane_fanout=False, include_perimeter_stitch=False, include_pours=True, outer_layer_gnd_pour="both"
    )
    pour_layers_exp = {p.layer_id for p in res_explicit["pours"]}
    assert {1, 2, 15, 18}.issubset(pour_layers_exp)

    # 4L still defaults to both outer GND pours
    pcb4 = _make_xtal_pcb()
    pcb4.layers = _layers_4l()
    res4 = synthesize_post_route_fanout_and_pours(pcb4, include_plane_fanout=False, include_perimeter_stitch=False, include_pours=True)
    assert res4["stats"]["outer_layer_gnd_pour_effective"] == "both"
    assert {1, 2, 15}.issubset({p.layer_id for p in res4["pours"]})


def test_per_island_zeroing_closure_stitches_and_erases_dead_slivers() -> None:
    pcb4 = _make_xtal_pcb()
    pcb4.layers = _layers_4l()
    # One large stitchable 0-via outer GND island + one tiny un-stitchable dead sliver
    pcb4.poured_islands = [
        PouredIsland(
            pour_id="p1", pour_name="POUR_L1_GND", net="GND", layer_id=1,
            bbox=(200.0, 200.0, 420.0, 420.0),
            polygon=[(200.0, 200.0), (420.0, 200.0), (420.0, 420.0), (200.0, 420.0)],
            width_mil=220.0, height_mil=220.0, area_sq_mil=48400.0,
        ),
        PouredIsland(
            pour_id="p1", pour_name="POUR_L1_GND", net="GND", layer_id=1,
            bbox=(600.0, 200.0, 612.0, 260.0),
            polygon=[(600.0, 200.0), (612.0, 200.0), (612.0, 260.0), (600.0, 260.0)],
            width_mil=12.0, height_mil=60.0, area_sq_mil=720.0,
        ),
    ]
    res = synthesize_post_route_fanout_and_pours(
        pcb4, include_plane_fanout=False, include_perimeter_stitch=False, include_interior_stitch=False, include_pours=True
    )
    assert res["stats"]["island_stitch_vias_added"] >= 1
    assert res["stats"]["island_nopour_regions_added"] >= 1
    assert any(r.name.startswith("CLEAN_ISLAND_L1_") and r.layer_id == 1 for r in res["cleanup_regions"])


def test_split_power_avoids_blanket_rect_and_depinches_foreign_via() -> None:
    # Primary VDD3V3 spread across board; secondary VBUS_5V spread across >50% of board (should NOT blindly blanket!);
    # localized VDDA_3V3 cluster with a foreign GND via sitting 4 mil outside its south edge (must be de-pinched!)
    comps: dict[str, PcbComponent] = {}
    for i in range(10):
        px, py = 200.0 + i * 160.0, 400.0 + (i % 3) * 350.0
        comps[f"C{i+1}"] = PcbComponent(
            f"c{i+1}", f"C{i+1}", 1, px, py, 0.0,
            pads=[PcbPad("1", f"p{i}", "VDD3V3", 1, px, py, 24.0, 24.0)],
            bbox=(px - 20, py - 20, px + 20, py + 20),
        )
    # Sprawling secondary VBUS_5V (6 pads from corner to corner -> bbox > 60% of board)
    sprawl_pts = [(120.0, 120.0), (1850.0, 120.0), (1850.0, 1380.0), (120.0, 1380.0), (900.0, 200.0), (1000.0, 1300.0)]
    for i, (px, py) in enumerate(sprawl_pts):
        comps[f"R{i+1}"] = PcbComponent(
            f"r{i+1}", f"R{i+1}", 1, px, py, 0.0,
            pads=[PcbPad("1", f"rp{i}", "VBUS_5V", 1, px, py, 24.0, 24.0)],
            bbox=(px - 20, py - 20, px + 20, py + 20),
        )
    # Localized VDDA_3V3 cluster in tight box x=[200..420], y=[1050..1220] -> island south edge ~ 995
    vdda_pts = [(200.0, 1050.0), (300.0, 1050.0), (420.0, 1050.0), (200.0, 1220.0), (310.0, 1220.0), (420.0, 1220.0)]
    for i, (px, py) in enumerate(vdda_pts):
        comps[f"L{i+1}"] = PcbComponent(
            f"l{i+1}", f"L{i+1}", 1, px, py, 0.0,
            pads=[PcbPad("1", f"lp{i}", "VDDA_3V3", 1, px, py, 24.0, 24.0)],
            bbox=(px - 20, py - 20, px + 20, py + 20),
        )
    # Place foreign GND via strictly outside south edge (y=995) at y=986 (dist = 9 mil < r=7 + 12 = 19 mil pinch!)
    pcb = ParsedPcb(
        title="SplitTest", uuid="usp",
        board_bbox=(0.0, 0.0, 2000.0, 1500.0),
        board_outline=[(0.0, 0.0), (2000.0, 0.0), (2000.0, 1500.0), (0.0, 1500.0)],
        cutouts=[], layers=_layers_6l(), nets={"GND", "VDD3V3", "VBUS_5V", "VDDA_3V3"},
        components=comps, tracks=[],
        vias=[PcbVia("v_pinch", "GND", 310.0, 986.0, 14.0, 8.0)],
        regions=[], pours=[], poured_count=0, silk_texts=[],
    )
    sp = plan_split_power_planes(pcb, power_layer_id=17)
    assert sp["primary_net"] == "VDD3V3"
    assert "VBUS_5V" not in sp["secondary_nets"]
    assert any(sk["net"] == "VBUS_5V" for sk in sp["skipped_trace_rails"])
    assert "VDDA_3V3" in sp["secondary_nets"]
    assert sp["boundary_pinch_risk_count"] == 0

    # Even 1 primary-rail pad sitting inside a localized secondary island MUST skip that auto island
    # (preventing primary plane Connection Errors on real 6L boards like R13/C44 under VBUS_USB)
    comps["C_INSIDE"] = PcbComponent(
        "c_in", "C_INSIDE", 1, 310.0, 1135.0, 0.0,
        pads=[PcbPad("1", "pin", "VDD3V3", 1, 310.0, 1135.0, 24.0, 24.0)],
        bbox=(290.0, 1115.0, 330.0, 1155.0),
    )
    sp2 = plan_split_power_planes(pcb, power_layer_id=17)
    assert "VDDA_3V3" not in sp2["secondary_nets"]
    assert any(
        sk["net"] == "VDDA_3V3" and sk.get("primary_pads_blanketed", 0) >= 1
        for sk in sp2["skipped_trace_rails"]
    )


def test_p17_pour_copper_islands_hard_error_gate() -> None:
    pcb = _make_xtal_pcb()
    # Add 12 fragmented outer L1 islands including a dead unanchored island
    pcb.poured_islands = [
        PouredIsland(
            pour_id="p1", pour_name="POUR_L1_GND", net="GND", layer_id=1,
            bbox=(100.0 + i * 90.0, 100.0, 150.0 + i * 90.0, 150.0),
            polygon=[(100.0 + i * 90.0, 100.0), (150.0 + i * 90.0, 100.0), (150.0 + i * 90.0, 150.0), (100.0 + i * 90.0, 150.0)],
            width_mil=50.0, height_mil=50.0, area_sq_mil=2500.0,
        )
        for i in range(12)
    ]
    aud_bad = audit_pcb_geometry(pcb)
    assert aud_bad["passed"] is False
    assert any(f["gate"] == "P17_POUR_COPPER_ISLANDS" and f["severity"] == "error" for f in aud_bad["findings"])
    assert aud_bad["layout_score"]["hard_blocked"] is True
    assert aud_bad["layout_score"]["score"] < 80

    # Clean board with single stitched L2_GND island passes P17 cleanly
    pcb.vias.append(PcbVia("vg1", "GND", 500.0, 500.0, 14.0, 8.0))
    pcb.poured_islands = [
        PouredIsland(
            pour_id="p2", pour_name="POUR_L2_SOLID_GND", net="GND", layer_id=15,
            bbox=(20.0, 20.0, 1980.0, 1780.0),
            polygon=[(20.0, 20.0), (1980.0, 20.0), (1980.0, 1780.0), (20.0, 1780.0)],
            width_mil=1960.0, height_mil=1760.0, area_sq_mil=3449600.0,
        )
    ]
    aud_ok = audit_pcb_geometry(pcb)
    assert not any(f["gate"] == "P17_POUR_COPPER_ISLANDS" for f in aud_ok["findings"])


def test_p16_xtal_topology_violation_positive_and_negative() -> None:
    # Positive: clean ST AN2867 sandwich passes P16 with 0 errors
    pcb_ok = _make_xtal_pcb(sideways_caps=False)
    aud_ok = audit_pcb_geometry(pcb_ok)
    assert not any(f["gate"] == "P16_XTAL_TOPOLOGY_VIOLATION" for f in aud_ok["findings"])

    # Negative 1: sideways C27 -- X1 -- C28 flanking
    aud_side = audit_pcb_geometry(_make_xtal_pcb(sideways_caps=True))
    assert aud_side["passed"] is False
    assert any(f["gate"] == "P16_XTAL_TOPOLOGY_VIOLATION" and f["severity"] == "error" for f in aud_side["findings"])

    # Negative 2: flipped polarity (GND facing inward)
    aud_pol = audit_pcb_geometry(_make_xtal_pcb(flip_polarity=True))
    assert any(f["gate"] == "P16_XTAL_TOPOLOGY_VIOLATION" for f in aud_pol["findings"])

    # Negative 3: load cap mounted on Bottom layer
    aud_bot = audit_pcb_geometry(_make_xtal_pcb(cap_on_bot=True))
    assert any(f["gate"] == "P16_XTAL_TOPOLOGY_VIOLATION" for f in aud_bot["findings"])

    # Negative 4: layer-transition via on passive crystal oscillation net
    aud_via = audit_pcb_geometry(_make_xtal_pcb(add_via=True))
    assert any(f["gate"] == "P16_XTAL_TOPOLOGY_VIOLATION" for f in aud_via["findings"])


def test_an2867_crystal_sandwich_locked_even_when_anchored_unless_opt_out() -> None:
    pcb = _make_xtal_pcb(sideways_caps=True)
    src = Source("https://example.com", "sec", "basis")
    fab = Fabrication(4.0, 4.0, 15.0, 8.0, 10.0, 3.0, src)
    plan_default = BoardPlan(
        stackup="JLC06161H-3313",
        fabrication=fab,
        anchors=(
            Anchor("U1", 1000.0, 1000.0, 0),
            Anchor("X1", 1000.0, 550.0, 0),
            Anchor("C27", 860.0, 550.0, 90),
            Anchor("C28", 1140.0, 550.0, 90),
        ),
        proximity=(Proximity("C27.1", "X1.1", 180.0, src),),
        nets=(),
        allow_custom_crystal_geometry=False,
    )
    placed = auto_place_pcb(pcb, board_plan=plan_default, iterations=120)
    pu_x1 = placed["placements"]["X1"]
    pu_c27 = placed["placements"]["C27"]
    pu_c28 = placed["placements"]["C28"]
    # Strictly enforced IC (y=820) -> C27/C28 (y ~ 685) -> X1 (y ~ 570)
    assert pu_c27.y > pu_x1.y + 40.0
    assert pu_c28.y > pu_x1.y + 40.0
    assert placed["stats"]["crystal_macros_bound"] == 1
    assert len(synthesize_an2867_crystal_tracks(pcb, {k: (v.x, v.y, v.angle, v.layer_id) for k, v in placed["placements"].items()})) >= 4

    # Explicit opt-out honors custom sideways anchors
    plan_optout = BoardPlan(
        stackup="JLC06161H-3313",
        fabrication=fab,
        anchors=plan_default.anchors,
        proximity=plan_default.proximity,
        nets=(),
        allow_custom_crystal_geometry=True,
    )
    placed_opt = auto_place_pcb(pcb, board_plan=plan_optout, iterations=120)
    assert abs(placed_opt["placements"]["C27"].x - 860.0) < 1.0
    assert abs(placed_opt["placements"]["C27"].y - 550.0) < 1.0


def test_dual_side_exempts_xtal_rf_l1_and_single_side_resets_bottom() -> None:
    pcb = _make_xtal_pcb(sideways_caps=False)
    # Add an RF matching cap, an L1-only net cap, and a regular bypass cap already stranded on Bottom (layer 2)
    pcb.components["C_RF"] = PcbComponent(
        "crf", "C_RF", 1, 500.0, 500.0, 0.0, mpn="C0402",
        pads=[PcbPad("1", "rf1", "C6_RF_ANT", 1, 490.0, 500.0, 20.0, 20.0), PcbPad("2", "rf2", "GND", 1, 510.0, 500.0, 20.0, 20.0)],
        bbox=(475.0, 485.0, 525.0, 515.0),
    )
    pcb.components["C_L1"] = PcbComponent(
        "cl1", "C_L1", 1, 600.0, 500.0, 0.0, mpn="C0402",
        pads=[PcbPad("1", "l1a", "TOP_ONLY_SIG", 1, 590.0, 500.0, 20.0, 20.0), PcbPad("2", "l1b", "GND", 1, 610.0, 500.0, 20.0, 20.0)],
        bbox=(575.0, 485.0, 625.0, 515.0),
    )
    pcb.components["C_BYP"] = PcbComponent(
        "cbyp", "C_BYP", 2, 1050.0, 1050.0, 0.0, mpn="C0402",
        pads=[PcbPad("1", "b1", "VDD3V3", 2, 1040.0, 1050.0, 20.0, 20.0), PcbPad("2", "b2", "GND", 2, 1060.0, 1050.0, 20.0, 20.0)],
        bbox=(1025.0, 1035.0, 1075.0, 1065.0),
    )
    pcb.nets.update({"C6_RF_ANT", "TOP_ONLY_SIG"})
    src = Source("https://example.com", "sec", "basis")
    bp = BoardPlan(
        stackup="JLC06161H-3313",
        fabrication=Fabrication(4.0, 4.0, 15.0, 8.0, 10.0, 3.0, src),
        anchors=(Anchor("U1", 1000.0, 1000.0, 0),),
        proximity=(),
        nets=(NetRule("TOP_ONLY_SIG", 6.0, False, (1,), src),),
    )
    dual = auto_place_pcb(pcb, board_plan=bp, dual_side=True, iterations=100)
    assert dual["placements"]["X1"].layer_id == 1
    assert dual["placements"]["C27"].layer_id == 1
    assert dual["placements"]["C28"].layer_id == 1
    assert dual["placements"]["C_RF"].layer_id == 1
    assert dual["placements"]["C_L1"].layer_id == 1
    assert dual["placements"]["C_BYP"].layer_id == 2

    # `--single-side` resets C_BYP from layer 2 back to layer 1!
    single = auto_place_pcb(pcb, board_plan=bp, dual_side=False, single_side=True, iterations=100)
    assert single["placements"]["C_BYP"].layer_id == 1


def test_xtal_keepout_clears_connector_gnd_pads_and_preserves_l2_gnd() -> None:
    pcb = _make_xtal_pcb(sideways_caps=False)
    # Place USB connector GND pad just 8 mil south of X1's south halo edge (X1 bbox y0=520, halo=14 -> 506)
    pcb.components["CN4"] = PcbComponent(
        "cn4", "CN4", 1, 1000.0, 470.0, 0.0,
        pads=[PcbPad("G1", "cng1", "GND", 1, 1000.0, 480.0, 50.0, 36.0)],
        bbox=(950.0, 450.0, 1050.0, 498.0),
    )
    regions, _ = synthesize_emc_keepouts_and_slots(pcb)
    assert not any(r.layer_id == 15 for r in regions)
    xtal_l1 = next(r for r in regions if r.name == "XTAL_AN2867_L1_X1")
    y_min_ko = min(pt[1] for pt in xtal_l1.polygon)
    # Connector GND pad top edge is at 480 + 18 = 498; >= 15 mil clearance means y_min_ko >= 513 (clamped to >=513..518)
    assert y_min_ko >= 512.9


def test_6l_fine_grid_rescue_opens_l3_inner_signal_layer() -> None:
    # Top (1) and Bottom (2) completely blocked by foreign tracks across x=500; L3 (16) is wide open!
    u1 = PcbComponent(
        "u1", "U1", 1, 200.0, 500.0, 0.0,
        pads=[PcbPad("1", "p1", "SIG_A", 1, 200.0, 500.0, 30.0, 30.0)],
        bbox=(180.0, 480.0, 220.0, 520.0),
    )
    u2 = PcbComponent(
        "u2", "U2", 1, 800.0, 500.0, 0.0,
        pads=[PcbPad("1", "p2", "SIG_A", 1, 800.0, 500.0, 30.0, 30.0)],
        bbox=(780.0, 480.0, 820.0, 520.0),
    )
    pcb = ParsedPcb(
        title="Rescue6L", uuid="ur6",
        board_bbox=(0.0, 0.0, 1000.0, 1000.0),
        board_outline=[(0.0, 0.0), (1000.0, 0.0), (1000.0, 1000.0), (0.0, 1000.0)],
        cutouts=[], layers=_layers_6l(), nets={"SIG_A", "BLOCKER"},
        components={"U1": u1, "U2": u2}, tracks=[], vias=[], regions=[], pours=[], poured_count=0, silk_texts=[],
    )
    from agent_eda_flow.pcb_writer import TrackSpec

    wall_tracks = [
        TrackSpec("BLOCKER", 1, 500.0, 10.0, 500.0, 990.0, 40.0),
        TrackSpec("BLOCKER", 2, 500.0, 10.0, 500.0, 990.0, 40.0),
    ]
    rt, rv, still = _rescue_unrouted_fine_grid(
        pcb,
        [("SIG_A", u1.pads[0], u2.pads[0], 6.0)],
        wall_tracks,
        [],
        [u1.pads[0], u2.pads[0]],
        14.0,
        8.0,
        clearance_mil=4.5,
    )
    assert still == []
    assert any(t.layer_id == 16 for t in rt)
    assert len(rv) >= 2


def test_compact_board_size_floor_for_fine_pitch_qfn() -> None:
    # 0.35 mm (~13.8 mil) pitch QFN-104 + 80 passives must NOT be crushed into 50x40 mm
    qfn_pads = [
        PcbPad(str(i + 1), f"qp{i}", f"S{i}", 1, 500.0 + (i % 26) * 13.8, 500.0 + (i // 26) * 140.0, 8.0, 24.0)
        for i in range(104)
    ]
    comps: dict[str, PcbComponent] = {
        "U1": PcbComponent("u1", "U1", 1, 680.0, 700.0, 0.0, pads=qfn_pads, bbox=(480.0, 480.0, 880.0, 880.0))
    }
    for k in range(80):
        comps[f"C{k+1}"] = PcbComponent(
            f"c{k+1}", f"C{k+1}", 1, 100.0, 100.0, 0.0,
            pads=[PcbPad("1", f"a{k}", "VDD", 1, 90.0, 100.0, 20.0, 20.0), PcbPad("2", f"b{k}", "GND", 1, 110.0, 100.0, 20.0, 20.0)],
            bbox=(78.0, 88.0, 122.0, 112.0),
        )
    pcb = ParsedPcb(
        title="QFN104", uuid="uqfn",
        board_bbox=(0.0, 0.0, 3000.0, 2200.0),
        board_outline=[(0.0, 0.0), (3000.0, 0.0), (3000.0, 2200.0), (0.0, 2200.0)],
        cutouts=[], layers=_layers_6l(), nets={"VDD", "GND"},
        components=comps, tracks=[], vias=[], regions=[], pours=[], poured_count=0, silk_texts=[],
    )
    w, h = estimate_compact_board_size_mil(pcb, compact=True, dual_side=True)
    # Area must be significantly larger than old crushed 50.8x40.6mm (2000x1600 = 3.2M sq mil)
    assert w * h >= 4_200_000.0


def test_decongest_suggests_locked_anchor_moves_and_nudges_when_allowed() -> None:
    # Fine-pitch IC U1 at (1000, 1000) with intruder U9 anchored right in its moat
    qfp_pads = [
        PcbPad(str(i + 1), f"p{i}", f"N{i}", 1, 850.0 + i * 19.7, 850.0, 11.0, 45.0)
        for i in range(16)
    ] + [
        PcbPad(str(i + 17), f"q{i}", f"M{i}", 1, 850.0 + i * 19.7, 1150.0, 11.0, 45.0)
        for i in range(16)
    ]
    u1 = PcbComponent("u1", "U1", 1, 1000.0, 1000.0, 0.0, pads=qfp_pads, bbox=(840.0, 825.0, 1160.0, 1175.0))
    u9 = PcbComponent(
        "u9", "U9", 1, 1000.0, 790.0, 0.0,
        pads=[PcbPad("1", "u9p1", "N1", 1, 1000.0, 790.0, 30.0, 30.0)],
        bbox=(975.0, 765.0, 1025.0, 815.0),
    )
    pcb = ParsedPcb(
        title="Decong", uuid="udec",
        board_bbox=(0.0, 0.0, 2000.0, 2000.0),
        board_outline=[(0.0, 0.0), (2000.0, 0.0), (2000.0, 2000.0), (0.0, 2000.0)],
        cutouts=[], layers=_layers_6l(), nets={"N1"},
        components={"U1": u1, "U9": u9}, tracks=[], vias=[], regions=[], pours=[], poured_count=0, silk_texts=[],
    )
    rep_locked = decongest_pcb_placement(pcb, locked_refs={"U1", "U9"}, allow_nudge_anchors=False)
    assert rep_locked["moved_count"] == 0
    assert any(s["ref"] == "U9" and "suggested_xy_mil" in s for s in rep_locked["suggested_moves"])

    rep_nudge = decongest_pcb_placement(pcb, locked_refs={"U1", "U9"}, allow_nudge_anchors=True)
    assert rep_nudge["moved_count"] >= 1
    assert any(m["ref"] == "U9" for m in rep_nudge["moved_parts"])


def test_6l_cross_layer_decap_proximity_allowed(tmp_path: Path) -> None:
    pcb = _make_xtal_pcb(sideways_caps=False)
    pcb.components["C23"] = PcbComponent(
        "c23", "C23", 2, 1180.0, 1000.0, 90.0, mpn="C0402",
        pads=[
            PcbPad("1", "c23p1", "VCAP1", 2, 1180.0, 1015.0, 20.0, 20.0),
            PcbPad("2", "c23p2", "GND", 2, 1180.0, 985.0, 20.0, 20.0),
        ],
        bbox=(1165.0, 970.0, 1195.0, 1030.0),
    )
    plan_file = tmp_path / "bp.json"
    plan_file.write_text(
        json.dumps(
            {
                "schema": "agent-eda-flow/board-plan/v1",
                "stackup": "JLC06161H-3313",
                "fabrication": {
                    "min_track_mil": 4.0, "copper_clearance_mil": 4.0, "edge_clearance_mil": 15.0,
                    "min_drill_mil": 8.0, "min_hole_gap_mil": 10.0, "min_annular_ring_mil": 3.0,
                },
                "proximity": [{"moving": "C23.1", "reference": "U1.48", "max_distance_mil": 160.0}],
            }
        ),
        encoding="utf-8",
    )
    bp = load_board_plan(plan_file)
    assert bp.outer_layer_gnd_pour == "none"
    chk = verify_board_plan(pcb, bp)
    prox_chk = next(c for c in chk["checks"] if c["rule"] == "pad_proximity")
    assert prox_chk["same_layer"] is False
    assert prox_chk["cross_layer_decap_via_allowed"] is True
    assert prox_chk["passed"] is True


def test_power_graph_penetrates_reverse_polarity_pmos() -> None:
    parts = {
        "CN1": {"id": "CN1", "ref_prefix": "CN", "mpn": "XT30PW-M", "value": "24V_IN", "dnp": False},
        "Q1": {"id": "Q1", "ref_prefix": "Q", "mpn": "AO4407A", "value": "AO4407A", "dnp": False},
        "F1": {"id": "F1", "ref_prefix": "F", "mpn": "BSMD1206-150-33V", "value": "1.5A", "dnp": False},
    }
    pins = {
        "CN1": {"1": "VIN_24V_RAW", "2": "GND"},
        "Q1": {"1": "VM_24V", "2": "VM_24V", "3": "VM_24V", "4": "PMOS_GATE", "5": "VIN_24V_RAW", "6": "VIN_24V_RAW", "7": "VIN_24V_RAW", "8": "VIN_24V_RAW"},
        "F1": {"1": "VM_24V", "2": "VIN_BUCK_24V"},
    }
    sol = solve_dc_power_graph(parts, pins)
    assert sol["rails"]["VIN_24V_RAW"].nominal_v == 24.0
    assert sol["rails"]["VM_24V"].nominal_v == 24.0
    assert sol["rails"]["VIN_BUCK_24V"].nominal_v == 24.0
    assert sol["rails"]["VIN_BUCK_24V"].kind != "unproven"


def test_handoff_detects_actual_xtal_frequency_40mhz_and_25mhz() -> None:
    comps_40 = {
        "u1": {"props": {"Designator": "U1", "Manufacturer Part": "ESP32-P4"}, "pinInfoMap": {"1": {"net": "P4_XTAL_P"}, "2": {"net": "P4_XTAL_N"}}},
        "x1": {"props": {"Designator": "X1", "Value": "40MHz", "Manufacturer Part": "X322540MOB4SI"}, "pinInfoMap": {"1": {"net": "P4_XTAL_P"}, "3": {"net": "P4_XTAL_N"}}},
    }
    assert _detect_hse_mhz(comps_40, mcu_comp=comps_40["u1"]) == 40

    comps_25 = {
        "u1": {"props": {"Designator": "U1", "Manufacturer Part": "STM32H750VBT6"}, "pinInfoMap": {"12": {"net": "HSE_IN"}, "13": {"net": "HSE_OUT"}}},
        "x2": {"props": {"Designator": "X2", "Value": "32.768kHz", "Manufacturer Part": "FC-135"}, "pinInfoMap": {"1": {"net": "LSE_IN"}, "2": {"net": "LSE_OUT"}}},
        "x1": {"props": {"Designator": "X1", "Value": "25MHz/12pF", "Manufacturer Part": "X322525MOB4SI"}, "pinInfoMap": {"1": {"net": "HSE_IN"}, "3": {"net": "HSE_OUT"}}},
    }
    assert _detect_hse_mhz(comps_25, mcu_comp=comps_25["u1"]) == 25


def test_gerber_ir_supports_easyeda_polygon_macro() -> None:
    gerber_txt = "\n".join(
        [
            "%MOMM*%",
            "%FSLAX45Y45*%",
            "%AMPolygonMacro1*4,1,4,-0.30,0.65,0.30,0.65,0.30,-0.65,-0.30,-0.65,-0.30,0.65,0*%",
            "%ADD22PolygonMacro1*%",
            "%LPD*%",
            "D22*",
            "X1000000Y2000000D03*",
            "M02*",
        ]
    )
    parsed = parse_rs274x_gerber(gerber_txt, 1, "Gerber_TopLayer.GTL")
    assert parsed.gaps == set()
    assert parsed.errors == set()
    assert len(parsed.regions) == 1
    assert len(parsed.flashes) == 1
    assert parsed.flashes[0].shape == "P"


def test_roadmap_split_power_attribution_and_mcp_tool_count() -> None:
    assert len(mcp_server.TOOLS) == 53
    rm = build_agent_roadmap()
    rm_txt = json.dumps(rm, ensure_ascii=False)
    assert "pcb-route --path <OUT_DIR> --engine hybrid --plan <WORK_DIR>/board-plan.json --stackup JLC06161H-3313 --split-power" not in rm_txt
    assert "pcb-pour --path <OUT_DIR> --plan <WORK_DIR>/board-plan.json --split-power" in rm_txt


def test_router_preflight_blocks_impossible_launch_width_and_reports_plane_fanout_reason(tmp_path: Path) -> None:
    from agent_eda_flow.pcb_router import run_pcb_route_file

    # Copy case2 fixed_board and declare impossible 95-mil width on tight pins + override GND plane net
    src_case = Path(__file__).resolve().parent.parent / "examples" / "case2-4layer-mcu-emc-audit" / "fixed_board"
    dst = tmp_path / "preflight_case"
    import shutil

    shutil.copytree(src_case, dst)
    src = Source("https://example.com", "sec", "basis")
    bp = BoardPlan(
        stackup="JLC04161H-7628",
        fabrication=Fabrication(6.0, 6.0, 15.0, 12.0, 12.0, 5.0, src),
        anchors=(),
        proximity=(),
        nets=(
            NetRule("GND", 6.0, False, (1, 2), src),
            NetRule("MCU_HSE_IN", 95.0, True, (1,), src),
        ),
    )
    # External autorouters are forbidden; pure builtin fails fast at 1s pre-flight BEFORE routing
    import pytest

    with pytest.raises(ValueError, match="EXTERNAL_AUTOROUTER_FORBIDDEN"):
        run_pcb_route_file(dst, engine="hybrid", board_plan=bp, with_fanout_and_pour=True)
    res = run_pcb_route_file(dst, engine="builtin", board_plan=bp, with_fanout_and_pour=True)
    assert res["ok"] is False
    assert res["stage"] == "pad-escape-feasibility"
    assert res["launch_conflicts"]
    assert res["plane_fanout_disabled_reason"] is not None
    assert "GND" in res["plane_fanout_disabled_reason"]

