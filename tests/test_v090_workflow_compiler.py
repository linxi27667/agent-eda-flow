"""Regression tests for `agent-eda-flow` v0.9.0 cross-tier human-seeded & dumb-model-proof workflow compiler."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from agent_eda_flow.cli import main as cli_main
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    load_project_docs,
    parse_pcb_from_docs,
)
from agent_eda_flow.mcp_server import dispatch_tool
from agent_eda_flow.pcb_placer import solve_pcb_silkscreen, synthesize_emc_keepouts_and_slots
from agent_eda_flow.pcb_writer import PcbPatch, TrackSpec, ViaSpec, write_pcb_patch
from agent_eda_flow.workflow_compiler import (
    clone_channel_array_file,
    compile_board_architecture,
    discover_isomorphic_channels,
    discover_symmetric_port_swaps,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
CASE2_FIXED = REPO_ROOT / "examples" / "case2-4layer-mcu-emc-audit" / "fixed_board"
CASE3_REV_B = REPO_ROOT / "examples" / "case3-industrial-io-spice-handoff" / "rev_b"


def _make_synthetic_4layer_industrial_pcb() -> tuple[ParsedPcb, dict]:
    """Synthetic 4-layer board containing 4x Opto channels, X1 crystal, L1 Buck inductor, RLY1/RLY2 220VAC relays & crossed NFC balun."""
    comps: dict[str, PcbComponent] = {}

    # 4 isomorphic optocoupler channels (U6..U9 + R1..R4 + C1..C4)
    enet_comps = []
    enet_nets: dict[str, list[dict[str, str]]] = {"GND": [], "VDD3V3": []}
    for i in range(4):
        u_ref = f"U{6 + i}"
        r_ref = f"R{10 + i}"
        c_ref = f"C{10 + i}"
        x_base = 800.0 + i * 220.0
        comps[u_ref] = PcbComponent(
            comp_id=f"id_{u_ref}",
            designator=u_ref,
            layer_id=1,
            x=x_base,
            y=900.0,
            angle=0.0,
            footprint_name="SOP-4",
            mpn="EL357N",
            pads=[
                PcbPad("1", "e1", f"IN_LED_{i}", 1, x_base - 35.0, 810.0, 24.0, 40.0),
                PcbPad("2", "e2", "GND", 1, x_base + 35.0, 810.0, 24.0, 40.0),
                PcbPad("3", "e3", "GND", 1, x_base + 35.0, 990.0, 24.0, 40.0),
                PcbPad("4", "e4", f"MCU_DI_{i}", 1, x_base - 35.0, 990.0, 24.0, 40.0),
            ],
            bbox=(x_base - 85.0, 780.0, x_base + 85.0, 1020.0),
        )
        comps[r_ref] = PcbComponent(
            comp_id=f"id_{r_ref}",
            designator=r_ref,
            layer_id=1,
            x=x_base - 35.0,
            y=700.0,
            angle=90.0,
            footprint_name="R1206",
            mpn="5.1k",
            pads=[
                PcbPad("1", "e1", f"EXT_SW_{i}", 1, x_base - 35.0, 665.0, 35.0, 32.0),
                PcbPad("2", "e2", f"IN_LED_{i}", 1, x_base - 35.0, 735.0, 35.0, 32.0),
            ],
            bbox=(x_base - 65.0, 640.0, x_base - 5.0, 760.0),
        )
        comps[c_ref] = PcbComponent(
            comp_id=f"id_{c_ref}",
            designator=c_ref,
            layer_id=1,
            x=x_base - 35.0,
            y=1090.0,
            angle=0.0,
            footprint_name="C0603",
            mpn="680pF",
            pads=[
                PcbPad("1", "e1", f"MCU_DI_{i}", 1, x_base - 62.0, 1090.0, 30.0, 32.0),
                PcbPad("2", "e2", "GND", 1, x_base - 8.0, 1090.0, 30.0, 32.0),
            ],
            bbox=(x_base - 82.0, 1065.0, x_base + 12.0, 1115.0),
        )
        enet_comps.extend([
            {"designator": u_ref, "mpn": "EL357N", "footprint": "SOP-4"},
            {"designator": r_ref, "mpn": "5.1k", "footprint": "R1206"},
            {"designator": c_ref, "mpn": "680pF", "footprint": "C0603"},
        ])
        enet_nets[f"IN_LED_{i}"] = [{"ref": u_ref, "pin": "1"}, {"ref": r_ref, "pin": "2"}]
        enet_nets[f"EXT_SW_{i}"] = [{"ref": r_ref, "pin": "1"}]
        enet_nets[f"MCU_DI_{i}"] = [{"ref": u_ref, "pin": "4"}, {"ref": c_ref, "pin": "1"}]
        enet_nets["GND"].extend([{"ref": u_ref, "pin": "2"}, {"ref": u_ref, "pin": "3"}, {"ref": c_ref, "pin": "2"}])

    # X1 Crystal (ST AN2867) & L1 Buck Inductor (TI SLVA477)
    comps["X1"] = PcbComponent(
        comp_id="id_X1",
        designator="X1",
        layer_id=1,
        x=2000.0,
        y=2000.0,
        angle=0.0,
        footprint_name="SMD3225-4P",
        mpn="8MHz",
        pads=[
            PcbPad("1", "e1", "MCU_HSE_IN", 1, 1960.0, 1965.0, 45.0, 45.0),
            PcbPad("3", "e3", "MCU_HSE_OUT", 1, 2040.0, 2035.0, 45.0, 45.0),
        ],
        bbox=(1930.0, 1935.0, 2070.0, 2065.0),
    )
    comps["L1"] = PcbComponent(
        comp_id="id_L1",
        designator="L1",
        layer_id=1,
        x=1200.0,
        y=3000.0,
        angle=0.0,
        footprint_name="IND-SMD_6x6",
        mpn="FXL0630-8R2-M",
        pads=[
            PcbPad("1", "e1", "BUCK_SW", 1, 1080.0, 3000.0, 90.0, 140.0),
            PcbPad("2", "e2", "VCC5V", 1, 1320.0, 3000.0, 90.0, 140.0),
        ],
        bbox=(1030.0, 2870.0, 1370.0, 3130.0),
    )

    # RLY1 & RLY2 with 410 mil LV-to-HV gap + crossed dry-contact terminal CN9!
    for r_i, ry in enumerate((1800.0, 1200.0), start=1):
        r_ref = f"RLY{r_i}"
        cn_ref = f"CN{8 + r_i}"
        comps[r_ref] = PcbComponent(
            comp_id=f"id_{r_ref}",
            designator=r_ref,
            layer_id=1,
            x=3400.0,
            y=ry,
            angle=0.0,
            footprint_name="RELAY-HF32FV",
            mpn="HF32FV",
            pads=[
                PcbPad("1", "e1", "VCC5V", 1, 3100.0, ry - 120.0, 80.0, 80.0),
                PcbPad("2", "e2", f"RELAY{r_i}_COIL_N", 1, 3100.0, ry + 120.0, 80.0, 80.0),
                PcbPad("3", "e3", f"AC220V_COM_{r_i}", 1, 3620.0, ry - 120.0, 80.0, 80.0),
                PcbPad("4", "e4", f"AC220V_NO_{r_i}", 1, 3700.0, ry + 120.0, 80.0, 80.0),
            ],
            bbox=(3040.0, ry - 190.0, 3760.0, ry + 190.0),
        )
        # Intentionally cross RLY1 -> CN9 dry-contact pins (COM bottom->top, NO top->bottom)!
        y_com = ry + 100.0 if r_i == 1 else ry - 100.0
        y_no = ry - 100.0 if r_i == 1 else ry + 100.0
        comps[cn_ref] = PcbComponent(
            comp_id=f"id_{cn_ref}",
            designator=cn_ref,
            layer_id=1,
            x=4050.0,
            y=ry,
            angle=270.0,
            footprint_name="2EDGK-5.08-2P",
            mpn="2EDGK-2P",
            pads=[
                PcbPad("1", "e1", f"AC220V_COM_{r_i}", 12, 4050.0, y_com, 90.0, 90.0, 45.0),
                PcbPad("2", "e2", f"AC220V_NO_{r_i}", 12, 4050.0, y_no, 90.0, 90.0, 45.0),
            ],
            bbox=(3900.0, ry - 220.0, 4180.0, ry + 220.0),
        )

    pcb = ParsedPcb(
        title="SynthIndustrial4L",
        uuid="pcb_synth_v090",
        board_bbox=(0.0, 0.0, 4300.0, 3500.0),
        board_outline=[(0.0, 0.0), (4300.0, 0.0), (4300.0, 3500.0), (0.0, 3500.0)],
        cutouts=[],
        layers={1: {"name": "TopLayer"}, 2: {"name": "BottomLayer"}, 15: {"name": "Inner1"}, 16: {"name": "Inner2"}},
        nets=set(enet_nets.keys()) | {"MCU_HSE_IN", "MCU_HSE_OUT", "BUCK_SW", "VCC5V", "AC220V_COM_1", "AC220V_NO_1", "AC220V_COM_2", "AC220V_NO_2"},
        components=comps,
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    return pcb, {"components": enet_comps, "nets": enet_nets}


def test_isomorphic_channel_discovery_and_symmetric_port_untangling():
    pcb, enet = _make_synthetic_4layer_industrial_pcb()
    groups = discover_isomorphic_channels(enet, pcb, min_channels=3)
    assert len(groups) == 1
    g0 = groups[0]
    assert g0["channel_count"] == 4
    assert g0["parts_per_channel"] == 3
    anchors = [ch["anchor"] for ch in g0["channels"]]
    assert anchors == ["U6", "U7", "U8", "U9"]

    swaps = discover_symmetric_port_swaps(pcb)
    assert any(s["kind"] == "SYMMETRIC_DRY_CONTACT_SWAP" and s["component"] == "RLY1" for s in swaps)


def test_4layer_keepouts_preserve_solid_l2_gnd_and_generate_belly_and_hv_slots():
    pcb, _ = _make_synthetic_4layer_industrial_pcb()
    regions, slots = synthesize_emc_keepouts_and_slots(pcb)

    # 1. Crystal X1 and Buck inductor L1 must NEVER have any keepout on Layer 15 (L2_GND)!
    l15_names = [r.name for r in regions if r.layer_id == 15]
    assert not any("XTAL" in n or "BUCK" in n for n in l15_names)

    # 2. Crystal X1 has L1 no-pour + L3 (16) & L4 (2) track/pour keepouts
    assert any(r.name == "XTAL_AN2867_L1_X1" and r.layer_id == 1 and "TRACK" not in r.prohibit_types for r in regions)
    assert any(r.name == "XTAL_AN2867_L3_X1" and r.layer_id == 16 and "TRACK" in r.prohibit_types for r in regions)
    assert any(r.name == "XTAL_AN2867_L4_X1" and r.layer_id == 2 and "TRACK" in r.prohibit_types for r in regions)

    # 3. Buck L1 central belly no-wires slot is strictly inset between L1's two pads (no pad self-lock!)
    belly_l1 = next(r for r in regions if r.name == "BUCK_SLVA477_BELLY_L1_L1")
    xs = [pt[0] for pt in belly_l1.polygon]
    assert min(xs) > 1080.0 + 45.0 + 10.0  # clears left pad right edge (1125)
    assert max(xs) < 1320.0 - 45.0 - 10.0  # clears right pad left edge (1275)

    # 4. 220VAC Relays generated 4-layer primary-to-secondary barrier + physical milled air-isolation slot(s)!
    assert any(r.name == "HV_RELAY_BARRIER_L15" and "TRACK" in r.prohibit_types for r in regions)
    assert len(slots) >= 1


def test_dual_mode_silkscreen_on_body_tight_vs_smt_outside():
    pcb, _ = _make_synthetic_4layer_industrial_pcb()
    on_body = solve_pcb_silkscreen(pcb, style="on-body-tight")
    outside = solve_pcb_silkscreen(pcb, style="smt-outside")

    # SOP-4 Optocouplers U6..U9 have clean pad-free body centers (y=900, pads at y=810 & 990):
    # on-body-tight places U6 dead-center ON its body, whereas smt-outside places U6 outside!
    u6_bx0, u6_by0, u6_bx1, u6_by1 = pcb.components["U6"].bbox
    sx_in, sy_in, ang_in, mir_in = on_body["U6"]
    assert ang_in == 0.0 and mir_in is False
    assert u6_bx0 < sx_in < u6_bx1 and u6_by0 < sy_in < u6_by1

    sx_out, sy_out, _, _ = outside["U6"]
    assert not (u6_bx0 + 5.0 < sx_out < u6_bx1 - 5.0 and u6_by0 + 5.0 < sy_out < u6_by1 - 5.0)


def test_cli_and_mcp_v090_workflow_commands_and_copper_channel_cloning():
    with tempfile.TemporaryDirectory() as tmp:
        work_board = Path(tmp) / "board_copy"
        shutil.copytree(CASE2_FIXED, work_board)

        # 1. plan-init via MCP & CLI
        arch = dispatch_tool("eda_plan_init", {"project_path": str(work_board)})
        assert arch["component_total"] > 0
        assert "+" in arch["ascii_floorplan"]

        # 2. route-plan via MCP
        rplan = dispatch_tool("eda_route_plan", {"project_path": str(work_board), "stackup_code": "JLC04161H-7628"})
        assert len(rplan["waves"]) == 6
        assert rplan["waves"][0]["wave"] == "W1_RF_50OHM_ZERO_STUB"

        # 3. keepout-gen + pcb-silk (--style on-body-tight) + workflow-check via CLI
        assert cli_main(["keepout-gen", "--path", str(work_board), "--json"]) == 0
        assert cli_main(["pcb-silk", "--path", str(work_board), "--style", "on-body-tight", "--json"]) == 0
        wf = dispatch_tool("eda_workflow_check", {"project_path": str(work_board)})
        assert len(wf["stages"]) == 9
        assert any(st["stage"] == "S5_4LAYER_KEEPOUTS_AND_HV_SLOTS" and st["passed"] for st in wf["stages"])

        # 4. Verify clone-channels on CASE3_REV_B if multi-channel or synthetic round-trip
        work_c3 = Path(tmp) / "c3_copy"
        shutil.copytree(CASE3_REV_B, work_c3)
        c3_arch = compile_board_architecture(work_c3)
        if c3_arch["isomorphic_channel_arrays"]:
            grp = c3_arch["isomorphic_channel_arrays"][0]
            seed_anc = grp["channels"][0]["anchor"]
            seed_comp = parse_pcb_from_docs(load_project_docs(work_c3)).components[seed_anc]
            # Inject a hand-routed artisan track + via inside Channel 0's bbox and verify `--copy-copper` clones it!
            seed_net = next(p.net for p in seed_comp.pads if p.net and p.net != "GND")
            write_pcb_patch(
                work_c3,
                PcbPatch(
                    tracks=[TrackSpec(net=seed_net, layer_id=1, x1=seed_comp.x - 10, y1=seed_comp.y, x2=seed_comp.x + 10, y2=seed_comp.y, width=10.0)],
                    vias=[ViaSpec(net="GND", x=seed_comp.x, y=seed_comp.y, via_d=24.2, hole_d=12.1)],
                ),
            )
            cres = clone_channel_array_file(work_c3, group_id=grp["group_id"], copy_copper=True)
            assert cres["cloned_components"] >= grp["parts_per_channel"]
            assert cres["cloned_tracks"] >= 1
            assert cres["cloned_vias"] >= 1


def test_an2867_inline_back_to_back_crystal_macro_and_zero_stub_tracks():
    """Verify ST AN2867 Inline Back-to-Back Pi-Sandwich crystal macro (`IC -> inward-sig/outward-GND C_L1/C_L2 -> X`)."""
    import math

    from agent_eda_flow.pcb_placer import (
        auto_place_pcb,
        discover_crystal_clusters,
        solve_an2867_crystal_sandwich,
        synthesize_an2867_crystal_tracks,
    )
    from agent_eda_flow.workflow_compiler import audit_crystal_sandwich_order

    pcb, _ = _make_synthetic_4layer_industrial_pcb()
    # Add MCU U1 with right-edge HSE pins (2550, 2000; pins at x=2680, y=1990 / 2010)
    # and initially place X1 BETWEEN U1 and load caps C33/C34 (the exact open-stub anti-pattern!)
    pcb.components["U1"] = PcbComponent(
        comp_id="id_U1",
        designator="U1",
        layer_id=1,
        x=2500.0,
        y=2000.0,
        angle=0.0,
        footprint_name="LQFP-144",
        mpn="STM32F407ZET6",
        pads=[
            PcbPad("23", "e23", "MCU_HSE_IN", 1, 2680.0, 1990.0, 40.0, 12.0),
            PcbPad("24", "e24", "MCU_HSE_OUT", 1, 2680.0, 2010.0, 40.0, 12.0),
            PcbPad("1", "e1", "VDD3V3", 1, 2680.0, 2050.0, 40.0, 12.0),
            PcbPad("2", "e2", "GND", 1, 2680.0, 2070.0, 40.0, 12.0),
            PcbPad("3", "e3", "MCU_DI_0", 1, 2680.0, 1950.0, 40.0, 12.0),
            PcbPad("4", "e4", "MCU_DI_1", 1, 2680.0, 1930.0, 40.0, 12.0),
        ],
        bbox=(2300.0, 1800.0, 2700.0, 2200.0),
    )
    # Backwards initial X1 (closer to U1 than C33/C34!) + 4-pad SMD3225
    pcb.components["X1"] = PcbComponent(
        comp_id="id_X1",
        designator="X1",
        layer_id=1,
        x=2830.0,
        y=2000.0,
        angle=0.0,
        footprint_name="SMD3225-4P",
        mpn="8MHz",
        pads=[
            PcbPad("1", "e1", "MCU_HSE_IN", 1, 2865.0, 1957.0, 45.0, 38.0),
            PcbPad("2", "e2", "GND", 1, 2865.0, 2043.0, 45.0, 38.0),
            PcbPad("3", "e3", "MCU_HSE_OUT", 1, 2795.0, 2043.0, 45.0, 38.0),
            PcbPad("4", "e4", "GND", 1, 2795.0, 1957.0, 45.0, 38.0),
        ],
        bbox=(2755.0, 1925.0, 2905.0, 2075.0),
    )
    pcb.components["C33"] = PcbComponent(
        comp_id="id_C33",
        designator="C33",
        layer_id=1,
        x=3020.0,
        y=2065.0,
        angle=0.0,
        footprint_name="C0603",
        mpn="12pF",
        pads=[
            PcbPad("1", "e1", "MCU_HSE_OUT", 1, 2992.0, 2065.0, 30.0, 32.0),
            PcbPad("2", "e2", "GND", 1, 3048.0, 2065.0, 30.0, 32.0),
        ],
        bbox=(2965.0, 2033.0, 3075.0, 2097.0),
    )
    pcb.components["C34"] = PcbComponent(
        comp_id="id_C34",
        designator="C34",
        layer_id=1,
        x=3020.0,
        y=1935.0,
        angle=0.0,
        footprint_name="C0603",
        mpn="12pF",
        pads=[
            PcbPad("1", "e1", "MCU_HSE_IN", 1, 2992.0, 1935.0, 30.0, 32.0),
            PcbPad("2", "e2", "GND", 1, 3048.0, 1935.0, 30.0, 32.0),
        ],
        bbox=(2965.0, 1903.0, 3075.0, 1967.0),
    )

    # 1. Auditor catches the backwards `IC -> X1 -> C33/C34` open-stub arrangement!
    pre_audit = audit_crystal_sandwich_order(pcb)
    assert len(pre_audit) == 1
    assert pre_audit[0]["xtal"] == "X1"
    assert pre_audit[0]["inline_order_ok"] is False

    # 2. Solve AN2867 Inline Back-to-Back Pi-Sandwich
    clusters = discover_crystal_clusters(pcb)
    macro_pos = solve_an2867_crystal_sandwich(pcb, clusters[0], (2500.0, 2000.0, 0.0, 1), (65.0, 65.0, 4235.0, 3435.0))
    assert set(macro_pos.keys()) == {"X1", "C33", "C34"}

    # Verify inline order: BOTH C33 and C34 are strictly closer to U1's HSE pins (2680, 2000) than X1!
    d_c33 = math.hypot(macro_pos["C33"][0] - 2680.0, macro_pos["C33"][1] - 2000.0)
    d_c34 = math.hypot(macro_pos["C34"][0] - 2680.0, macro_pos["C34"][1] - 2000.0)
    d_x1 = math.hypot(macro_pos["X1"][0] - 2680.0, macro_pos["X1"][1] - 2000.0)
    assert d_c33 + 50.0 < d_x1
    assert d_c34 + 50.0 < d_x1

    # Verify full-cluster keepout wraps {X1, C33, C34} AND preserves 100% solid L2_GND (15)!
    pmap = {d: (c.x, c.y, c.angle, c.layer_id) for d, c in pcb.components.items()}
    pmap.update(macro_pos)
    regs, _ = synthesize_emc_keepouts_and_slots(pcb, pmap)
    assert not any(r.layer_id == 15 and "XTAL" in r.name for r in regs)
    k_l1 = next(r for r in regs if r.name == "XTAL_AN2867_L1_X1")
    kxs = [pt[0] for pt in k_l1.polygon]
    kys = [pt[1] for pt in k_l1.polygon]
    for m_ref in ("X1", "C33", "C34"):
        mx_c, my_c, _, _ = pmap[m_ref]
        assert min(kxs) < mx_c < max(kxs)
        assert min(kys) < my_c < max(kys)

    # Verify zero-stub 10-mil 45-deg L1 inline tracks are strictly octilinear (0/45/90 deg) on Layer 1
    xtracks = synthesize_an2867_crystal_tracks(pcb, pmap, width_mil=10.0)
    assert len(xtracks) >= 4
    assert {t.net for t in xtracks} == {"MCU_HSE_IN", "MCU_HSE_OUT"}
    for t in xtracks:
        assert t.layer_id == 1 and 6.0 <= t.width <= 10.0
        adx, ady = abs(t.x2 - t.x1), abs(t.y2 - t.y1)
        assert adx < 0.2 or ady < 0.2 or abs(adx - ady) < 0.35

    # Verify auto_place_pcb binds crystal macros atomically AND CLI/MCP `crystal-macro` runs cleanly on CASE2_FIXED
    ap = auto_place_pcb(pcb, seed=42, iterations=120)
    assert ap["stats"]["crystal_macros_bound"] == 1
    assert ap["stats"]["crystal_inline_tracks"] >= 4

    with tempfile.TemporaryDirectory() as tmp:
        wb = Path(tmp) / "c2_xtal"
        shutil.copytree(CASE2_FIXED, wb)
        res_mcp = dispatch_tool("eda_crystal_macro", {"project_path": str(wb), "xtal_refs": ["X1"]})
        assert res_mcp["ok"] is True
        assert res_mcp["l2_gnd_solid_preserved"] is True
        assert cli_main(["crystal-macro", "--path", str(wb), "--json"]) == 0
        lens_svg = Path(tmp) / "crystals_lens.svg"
        assert cli_main(["lens", "--path", str(wb), "--focus-group", "crystals", "--out", str(lens_svg)]) == 0
        svg_txt = lens_svg.read_text(encoding="utf-8")
        assert "X1" in svg_txt and "#966EEB" in svg_txt
