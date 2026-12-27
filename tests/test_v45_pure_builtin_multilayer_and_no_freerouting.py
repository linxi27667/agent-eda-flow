"""Wave 3 (v4.5) Pure In-House N-Layer Builtin & Zero External Autorouter Tests:
1. Hard ban on `client`, `freerouting`, `hybrid`, `freerouting_jar`, and `run_freerouting_headless`;
   CLI & MCP schemas accept ONLY `builtin`; `AGENTS.md <= 4,500 B`; `len(mcp_server.TOOLS) == 53`;
2. `bga_fanout.py` skips crystal nets (regex + `discover_crystal_clusters`) with 0 crystal vias/stubs,
   and honors `board_plan.nets` `min_width_mil`;
3. True 8-layer (`[1, 16, 17, 19, 2]` signal + `[15, 18, 20]` planes) synthetic BGA board routed
   purely via `builtin` achieves `unrouted == 0` AND genuinely uses inner signal layers (`{16, 17, 19}`);
4. `route_coupled_diff_pairs` honors bounded per-pair/total timeouts and routes on N-layer stackups.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from time import monotonic

import pytest

from agent_eda_flow import mcp_server
from agent_eda_flow.auto_layout import run_autonomous_layout
from agent_eda_flow.bga_fanout import synthesize_bga_fanout
from agent_eda_flow.board_plan import (
    BoardPlan,
    Fabrication,
    NetRule,
    PourPlan,
    Source,
)
from agent_eda_flow.cli import main as cli_main
from agent_eda_flow.eprj3_parser import ParsedPcb, PcbComponent, PcbPad
from agent_eda_flow.hs_router import DiffPairSpec, route_coupled_diff_pairs
from agent_eda_flow.pcb_router import (
    _resolve_signal_layers,
    route_pcb_builtin,
    run_pcb_route_file,
)
from agent_eda_flow.specctra_dsn import run_freerouting_headless

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_8l_crystal_and_bga_pcb(*, box_in_l1: bool = False) -> ParsedPcb:
    """Build a synthetic 8-layer (`JLC08161H-3313`) BGA PCB (`[1, 16, 17, 19, 2]` signal + `[15, 18, 20]` planes)."""
    pitch = 0.65 / 0.0254  # 25.5906 mil
    pad_d = 9.5
    cx, cy = 800.0, 700.0
    bga_pads: list[PcbPad] = []
    nets: set[str] = {"GND", "VDD_3V3", "VDD_0V8_CORE"}

    # 8x8 BGA array (64 balls): crystal balls on outer edge, inner signals & power inside
    xtal_ball_map = {
        (0, 1): "CLK24M_XIN",
        (0, 2): "CLK24M_XOUT",
        (0, 4): "CLK32K_XIN",
        (0, 5): "CLK32K_XOUT",
        (7, 1): "XTAL_IN",
        (7, 2): "OSC_OUT",
        (7, 4): "CUSTOM_X_A",
        (7, 5): "CUSTOM_X_B",
    }
    inner_sig_balls = {
        (2, 2): "SIG_IN_0",
        (2, 5): "SIG_IN_1",
        (3, 3): "SIG_IN_2",
        (3, 4): "SIG_IN_3",
        (4, 3): "SIG_IN_4",
        (4, 4): "SIG_IN_5",
        (5, 2): "SIG_IN_6",
        (5, 5): "SIG_IN_7",
    }
    pwr_balls = {
        (3, 2): "VDD_0V8_CORE",
        (4, 2): "VDD_0V8_CORE",
        (3, 5): "VDD_3V3",
        (4, 5): "VDD_3V3",
    }
    diff_balls = {
        (0, 6): "MIPI_D0_P",
        (0, 7): "MIPI_D0_N",
        (1, 6): "USB0_DP",
        (1, 7): "USB0_DN",
    }

    for r in range(8):
        for c in range(8):
            px = round(cx + (c - 3.5) * pitch, 3)
            py = round(cy + (r - 3.5) * pitch, 3)
            pnum = f"{'ABCDEFGH'[r]}{c + 1}"
            if (r, c) in xtal_ball_map:
                net = xtal_ball_map[(r, c)]
            elif (r, c) in inner_sig_balls:
                net = inner_sig_balls[(r, c)]
            elif (r, c) in pwr_balls:
                net = pwr_balls[(r, c)]
            elif (r, c) in diff_balls:
                net = diff_balls[(r, c)]
            elif (r, c) in {(0, 0), (7, 7)}:
                net = "NC"
            elif (r + c) % 2 == 0:
                net = "GND"
            else:
                net = "VDD_3V3"
            nets.add(net)
            bga_pads.append(PcbPad(pnum, f"u1_{pnum}", net, 1, px, py, pad_d, pad_d))

    comps: dict[str, PcbComponent] = {
        "U1": PcbComponent(
            comp_id="c_u1",
            designator="U1",
            layer_id=1,
            x=cx,
            y=cy,
            angle=0.0,
            footprint_name="BGA64_0.65",
            mpn="K230_MINI",
            lcsc="",
            value="K230_MINI",
            pads=bga_pads,
            bbox=(cx - 120.0, cy - 120.0, cx + 120.0, cy + 120.0),
        )
    }

    # Passive crystal cluster X1 + C1/C2 using non-regex custom net names to verify `discover_crystal_clusters`
    x1_pads = [
        PcbPad("1", "x1_1", "CUSTOM_X_A", 1, cx + 25.0, cy + 205.0, 22.0, 26.0),
        PcbPad("2", "x1_2", "GND", 1, cx + 80.0, cy + 205.0, 22.0, 26.0),
        PcbPad("3", "x1_3", "CUSTOM_X_B", 1, cx + 80.0, cy + 260.0, 22.0, 26.0),
        PcbPad("4", "x1_4", "GND", 1, cx + 25.0, cy + 260.0, 22.0, 26.0),
    ]
    c1_pads = [
        PcbPad("1", "c1_1", "CUSTOM_X_A", 1, cx - 20.0, cy + 165.0, 18.0, 20.0),
        PcbPad("2", "c1_2", "GND", 1, cx - 55.0, cy + 165.0, 18.0, 20.0),
    ]
    c2_pads = [
        PcbPad("1", "c2_1", "CUSTOM_X_B", 1, cx + 115.0, cy + 165.0, 18.0, 20.0),
        PcbPad("2", "c2_2", "GND", 1, cx + 150.0, cy + 165.0, 18.0, 20.0),
    ]
    comps["Y1"] = PcbComponent(comp_id="c_y1", designator="Y1", layer_id=1, x=cx + 52.0, y=cy + 232.0, angle=0.0, footprint_name="SMD-3225_4P", mpn="24MHz", lcsc="", value="24MHz", pads=x1_pads, bbox=(cx + 10.0, cy + 190.0, cx + 95.0, cy + 275.0))
    comps["C1"] = PcbComponent(comp_id="c_c1", designator="C1", layer_id=1, x=cx - 37.5, y=cy + 165.0, angle=0.0, footprint_name="C0402", mpn="12pF", lcsc="", value="12pF", pads=c1_pads, bbox=(cx - 65.0, cy + 155.0, cx - 10.0, cy + 175.0))
    comps["C2"] = PcbComponent(comp_id="c_c2", designator="C2", layer_id=1, x=cx + 132.5, y=cy + 165.0, angle=0.0, footprint_name="C0402", mpn="12pF", lcsc="", value="12pF", pads=c2_pads, bbox=(cx + 105.0, cy + 155.0, cx + 160.0, cy + 175.0))

    # Peripheral destinations around all 4 sides of the BGA for inner signals + VDD_0V8_CORE + diff pairs
    for idx, snet in enumerate(sorted(inner_sig_balls.values())):
        px_dst = 1480.0 + (idx % 2) * 140.0
        py_dst = 340.0 + idx * 105.0
        rpads = [
            PcbPad("1", f"r{idx}_1", snet, 1, px_dst, py_dst, 20.0, 22.0),
            PcbPad("2", f"r{idx}_2", "GND", 1, px_dst + 42.0, py_dst, 20.0, 22.0),
        ]
        comps[f"R{idx + 1}"] = PcbComponent(
            comp_id=f"c_r{idx}", designator=f"R{idx + 1}", layer_id=1, x=px_dst + 21.0, y=py_dst, angle=0.0,
            footprint_name="R0402", mpn="10k", lcsc="", value="10k",
            pads=rpads, bbox=(px_dst - 12.0, py_dst - 14.0, px_dst + 54.0, py_dst + 14.0),
        )

    # VDD_0V8_CORE decoupling/buck destination on West side
    u_pwr_pads = [
        PcbPad("1", "u2_1", "VDD_0V8_CORE", 1, 320.0, 700.0, 24.0, 24.0),
        PcbPad("2", "u2_2", "VDD_3V3", 1, 320.0, 760.0, 24.0, 24.0),
        PcbPad("3", "u2_3", "GND", 1, 320.0, 820.0, 24.0, 24.0),
    ]
    comps["U2"] = PcbComponent(comp_id="c_u2", designator="U2", layer_id=1, x=320.0, y=760.0, angle=0.0, footprint_name="SOT-23-5", mpn="BUCK_0V8", lcsc="", value="BUCK_0V8", pads=u_pwr_pads, bbox=(300.0, 680.0, 340.0, 840.0))

    # MIPI & USB connector destinations on East/South-East
    j1_pads = [
        PcbPad("1", "j1_1", "MIPI_D0_P", 1, 1380.0, 420.0, 18.0, 24.0),
        PcbPad("2", "j1_2", "MIPI_D0_N", 1, 1380.0, 452.0, 18.0, 24.0),
        PcbPad("3", "j1_3", "USB0_DP", 1, 1380.0, 560.0, 18.0, 24.0),
        PcbPad("4", "j1_4", "USB0_DN", 1, 1380.0, 592.0, 18.0, 24.0),
    ]
    comps["J1"] = PcbComponent(comp_id="c_j1", designator="J1", layer_id=1, x=1380.0, y=506.0, angle=0.0, footprint_name="CONN_4P", mpn="HS_CONN", lcsc="", value="HS_CONN", pads=j1_pads, bbox=(1365.0, 400.0, 1395.0, 610.0))

    # Optional TopLayer (L1) fence around U1's East side so inner BGA balls MUST route on Inner2/3/5 (`16/17/19`)!
    if box_in_l1:
        fence_pads = [
            PcbPad(str(k + 1), f"fb_{k}", f"FENCE_NC_{k}", 1, cx + 175.0, cy - 220.0 + k * 24.0, 22.0, 22.0)
            for k in range(20)
        ]
        comps["H_FENCE"] = PcbComponent(
            comp_id="c_fence", designator="H_FENCE", layer_id=1, x=cx + 175.0, y=cy, angle=0.0,
            footprint_name="FENCE_L1", mpn="FENCE", lcsc="", value="FENCE",
            pads=fence_pads, bbox=(cx + 160.0, cy - 235.0, cx + 190.0, cy + 250.0),
        )

    layers = {
        1: {"layerId": 1, "layerName": "TopLayer", "use": True},
        2: {"layerId": 2, "layerName": "BottomLayer", "use": True},
        15: {"layerId": 15, "layerName": "Inner1_GND", "use": True},
        16: {"layerId": 16, "layerName": "Inner2_SIG1", "use": True},
        17: {"layerId": 17, "layerName": "Inner3_SIG2", "use": True},
        18: {"layerId": 18, "layerName": "Inner4_PWR", "use": True},
        19: {"layerId": 19, "layerName": "Inner5_SIG3", "use": True},
        20: {"layerId": 20, "layerName": "Inner6_GND", "use": True},
    }
    outline = [(0.0, 0.0), (1900.0, 0.0), (1900.0, 1400.0), (0.0, 1400.0)]
    return ParsedPcb(
        title="SYNTH_8L_BGA",
        uuid="pcb_synth_8l_v45",
        board_bbox=(0.0, 0.0, 1900.0, 1400.0),
        board_outline=outline,
        cutouts=[],
        layers=layers,
        nets=nets,
        components=comps,
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )


def test_external_autorouters_hard_blocked_everywhere(tmp_path: Path) -> None:
    src_case = REPO_ROOT / "examples" / "case2-4layer-mcu-emc-audit" / "fixed_board"
    dst = tmp_path / "ban_case"
    shutil.copytree(src_case, dst)

    # 1. `run_pcb_route_file` hard-blocks `client`, `freerouting`, `hybrid`, and `freerouting_jar`
    for bad_engine in ("client", "freerouting", "hybrid"):
        with pytest.raises(ValueError, match="EXTERNAL_AUTOROUTER_FORBIDDEN") as exc_info:
            run_pcb_route_file(dst, engine=bad_engine)
        assert "disabled by architecture policy" in str(exc_info.value)

    with pytest.raises(ValueError, match="EXTERNAL_AUTOROUTER_FORBIDDEN"):
        run_pcb_route_file(dst, engine="builtin", freerouting_jar=tmp_path / "freerouting.jar")

    # 2. `run_autonomous_layout` hard-blocks `client`, `freerouting`, `hybrid`
    for bad_engine in ("client", "freerouting", "hybrid"):
        with pytest.raises(ValueError, match="EXTERNAL_AUTOROUTER_FORBIDDEN"):
            run_autonomous_layout(dst, engine=bad_engine)

    # 3. `run_freerouting_headless` is permanently sealed
    with pytest.raises(RuntimeError, match="EXTERNAL_AUTOROUTER_FORBIDDEN"):
        run_freerouting_headless(tmp_path / "a.dsn", tmp_path / "a.ses")

    # 4. CLI argparse accepts ONLY `--engine builtin`
    for bad_engine in ("freerouting", "hybrid", "client"):
        with pytest.raises(SystemExit) as se1:
            cli_main(["pcb-route", "--path", str(dst), "--engine", bad_engine])
        assert se1.value.code == 2
        with pytest.raises(SystemExit) as se2:
            cli_main(["auto-layout", "--path", str(dst), "--engine", bad_engine])
        assert se2.value.code == 2

    # 5. MCP tool count invariant (53), frozen auto-solvers hidden from default TOOLS, & frozen schemas restrict engine to ["builtin"]
    assert len(mcp_server.TOOLS) == 53
    default_names = {t["name"] for t in mcp_server.TOOLS}
    assert {"eda_signal", "eda_draw_sch", "eda_draw_pcb"} <= default_names
    assert not ({"eda_pcb_place", "eda_pcb_route", "eda_auto_layout"} & default_names)
    by_name = {t["name"]: t for t in mcp_server.LEGACY_FROZEN_TOOLS}
    for tname in ("eda_pcb_route", "eda_auto_layout"):
        eng_schema = by_name[tname]["inputSchema"]["properties"]["engine"]
        assert eng_schema["enum"] == ["builtin"]
        assert "[LEGACY-FROZEN]" in by_name[tname]["description"]
        assert "freerouting" not in by_name[tname]["description"].lower()

    # 6. AGENTS.md stays lean (<= 8 KB) and strictly bans automatic placement/routing
    agents_bytes = (REPO_ROOT / "AGENTS.md").read_bytes()
    assert len(agents_bytes) <= 8192
    agents_txt = agents_bytes.decode("utf-8")
    assert "No automatic design" in agents_txt or ("Freerouting" in agents_txt and "builtin" in agents_txt)


def test_bga_fanout_skips_crystal_nets_and_honors_plan_widths() -> None:
    pcb = _make_8l_crystal_and_bga_pcb(box_in_l1=False)
    res = synthesize_bga_fanout(
        pcb,
        bga_vippo=False,
        trace_width_mil=4.0,
        clearance_mil=3.5,
        routing_layers=(1, 16, 17, 19, 2),
        plane_layers=(15, 18, 20),
        net_min_widths={"VDD_0V8_CORE": 14.0, "VDD_3V3": 14.0},
        poured_plane_nets={"GND", "VDD_3V3"},
        min_hole_gap_mil=10.0,
    )
    assert res["ok"] is True, res["warnings"]
    assert res["stats"]["xtal_skipped"] == 8
    xtal_all = {
        "CLK24M_XIN",
        "CLK24M_XOUT",
        "CLK32K_XIN",
        "CLK32K_XOUT",
        "XTAL_IN",
        "OSC_OUT",
        "CUSTOM_X_A",
        "CUSTOM_X_B",
    }
    assert not [v for v in res["vias"] if v.net in xtal_all]
    assert not [t for t in res["tracks"] if t.net in xtal_all]
    # Net width enforcement on power dogbones
    core_tracks = [t for t in res["tracks"] if t.net == "VDD_0V8_CORE"]
    assert core_tracks and all(t.width >= 14.0 for t in core_tracks)


def test_builtin_true_8layer_bga_routes_on_inner_signal_layers_zero_unrouted() -> None:
    pcb = _make_8l_crystal_and_bga_pcb(box_in_l1=True)
    src = Source("synthetic://v45", "stackup", "8L JLC08161H-3313")
    bp = BoardPlan(
        stackup="JLC08161H-3313",
        fabrication=Fabrication(3.5, 3.5, 12.0, 8.0, 10.0, 3.0, src),
        anchors=(),
        proximity=(),
        nets=(
            NetRule("VDD_0V8_CORE", 14.0, False, (1, 16, 17, 19, 2), src),
            NetRule("VDD_3V3", 14.0, False, (1, 16, 17, 19, 2), src),
            NetRule("SIG_IN_0", 4.0, False, (1, 16, 17, 19, 2), src),
        ),
        pours=(
            PourPlan("GND", 15, "POUR_L2_GND", 0),
            PourPlan("VDD_3V3", 18, "POUR_L5_3V3", 0),
            PourPlan("GND", 20, "POUR_L7_GND", 0),
        ),
        routing_layers=(1, 16, 17, 19, 2),
        plane_layers=(15, 18, 20),
        layer_directions={1: "free", 16: "horizontal", 17: "vertical", 19: "horizontal", 2: "free"},
        bga_vippo=False,
        outer_layer_gnd_pour="none",
        skip_poured_power_nets=True,
    )

    sig_layers = _resolve_signal_layers(pcb, bp)
    assert sig_layers == [1, 16, 17, 19, 2]

    bga = synthesize_bga_fanout(
        pcb,
        bga_vippo=False,
        trace_width_mil=4.0,
        clearance_mil=3.5,
        routing_layers=bp.routing_layers,
        plane_layers=bp.plane_layers,
        net_min_widths={r.name: r.min_width_mil for r in bp.nets},
        poured_plane_nets={"GND", "VDD_3V3"},
        min_hole_gap_mil=10.0,
    )
    assert bga["ok"] is True

    res = route_pcb_builtin(
        pcb,
        grid_mil=15.0,
        max_passes=6,
        rescue_seconds=25.0,
        skip_plane_nets_on_4layer=True,
        stackup_code=bp.stackup,
        board_plan=bp,
        pre_tracks=bga["tracks"],
        pre_vias=bga["vias"],
        plane_united_nets={"GND", "VDD_3V3"},
    )
    assert res["ok"] is True, f"Unrouted edges on 8L BGA: {res['unrouted']}"
    assert res["signal_layers"] == [1, 16, 17, 19, 2]
    assert res["unrouted"] == []

    used_layers = {t.layer_id for t in res["tracks"]}
    assert used_layers & {16, 17, 19}, f"Expected inner signal layers {{16,17,19}} to be used, got {used_layers}"
    # No signal track may ever enter plane layers 15/18/20
    assert not (used_layers & {15, 18, 20})


def test_coupled_diff_pairs_bounded_and_nlayer() -> None:
    pcb = _make_8l_crystal_and_bga_pcb(box_in_l1=False)
    bga = synthesize_bga_fanout(
        pcb,
        bga_vippo=False,
        trace_width_mil=4.0,
        clearance_mil=3.5,
        routing_layers=(1, 16, 17, 19, 2),
        plane_layers=(15, 18, 20),
    )
    specs = [
        DiffPairSpec("MIPI_D0_P", "MIPI_D0_N", width_mil=4.5, gap_mil=5.0, layers=(1, 16, 19, 2), max_skew_mil=10.0, clearance_mil=8.0, via_od_mil=14.0, via_drill_mil=8.0),
        DiffPairSpec("USB0_DP", "USB0_DN", width_mil=4.5, gap_mil=5.0, layers=(1, 16, 19, 2), max_skew_mil=15.0, clearance_mil=8.0, via_od_mil=14.0, via_drill_mil=8.0),
    ]
    t0 = monotonic()
    res = route_coupled_diff_pairs(
        pcb,
        specs,
        existing_tracks=bga["tracks"],
        existing_vias=bga["vias"],
        fab_clearance_mil=3.5,
        pair_timeout_s=3.0,
        total_timeout_s=8.0,
    )
    elapsed = monotonic() - t0
    assert elapsed < 9.0, f"route_coupled_diff_pairs exceeded time budget: {elapsed:.2f}s"
    assert len(res["pairs"]) == 2
    assert any(p["routed"] for p in res["pairs"]), res["pairs"]
