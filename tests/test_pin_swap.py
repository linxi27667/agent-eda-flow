"""Unit and CLI/MCP integration tests for MCU Four-Edge Zero-Crossing Pin-Swap Optimizer."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

from agent_eda_flow.eprj3_parser import ParsedPcb, PcbComponent, PcbPad
from agent_eda_flow.mcp_server import dispatch_tool
from agent_eda_flow.pin_swap import optimize_mcu_pin_swap, render_pin_swap_svg, run_pin_swap_file

REPO_ROOT = Path(__file__).resolve().parent.parent
CASE3_REV_B = REPO_ROOT / "examples" / "case3-industrial-io-spice-handoff" / "rev_b"


def _make_tangled_4edge_mcu_pcb() -> ParsedPcb:
    """Create a 16-pin QFP MCU surrounded by N/E/S/W peripherals with deliberately crossed signal assignments."""
    # Fixed rails: Pin 1=VCC3V3, Pin 2=GND, Pin 9=NRST, Pin 10=SWDIO
    # 12 swappable signal pins intentionally assigned to opposite edges to create heavy crossing tangles
    mcu_pads = [
        # West edge (x=900)
        PcbPad("1", "p1", "VCC3V3", 1, 900.0, 950.0, 20.0, 40.0),
        PcbPad("2", "p2", "GND", 1, 900.0, 880.0, 20.0, 40.0),
        PcbPad("3", "p3", "SIG_EAST_1", 1, 900.0, 810.0, 20.0, 40.0),
        PcbPad("4", "p4", "SIG_NORTH_2", 1, 900.0, 740.0, 20.0, 40.0),
        # South edge (y=680)
        PcbPad("5", "p5", "SIG_NORTH_1", 1, 960.0, 680.0, 20.0, 40.0),
        PcbPad("6", "p6", "SIG_EAST_2", 1, 1030.0, 680.0, 20.0, 40.0),
        PcbPad("7", "p7", "SIG_WEST_1", 1, 1100.0, 680.0, 20.0, 40.0),
        PcbPad("8", "p8", "SIG_NORTH_3", 1, 1170.0, 680.0, 20.0, 40.0),
        # East edge (x=1230)
        PcbPad("9", "p9", "NRST", 1, 1230.0, 740.0, 20.0, 40.0),
        PcbPad("10", "p10", "SWDIO", 1, 1230.0, 810.0, 20.0, 40.0),
        PcbPad("11", "p11", "SIG_WEST_2", 1, 1230.0, 880.0, 20.0, 40.0),
        PcbPad("12", "p12", "SIG_SOUTH_1", 1, 1230.0, 950.0, 20.0, 40.0),
        # North edge (y=1010)
        PcbPad("13", "p13", "SIG_SOUTH_2", 1, 1170.0, 1010.0, 20.0, 40.0),
        PcbPad("14", "p14", "SIG_WEST_3", 1, 1100.0, 1010.0, 20.0, 40.0),
        PcbPad("15", "p15", "SIG_SOUTH_3", 1, 1030.0, 1010.0, 20.0, 40.0),
        PcbPad("16", "p16", "SIG_EAST_3", 1, 960.0, 1010.0, 20.0, 40.0),
    ]
    u1 = PcbComponent(
        comp_id="c_u1",
        designator="U1",
        layer_id=1,
        x=1065.0,
        y=845.0,
        angle=0.0,
        pads=mcu_pads,
        bbox=(880.0, 660.0, 1250.0, 1030.0),
    )

    periphs: dict[str, PcbComponent] = {"U1": u1}
    specs = [
        ("J_N1", "SIG_NORTH_1", 860.0, 1460.0),
        ("J_N2", "SIG_NORTH_2", 1065.0, 1460.0),
        ("J_N3", "SIG_NORTH_3", 1270.0, 1460.0),
        ("J_E1", "SIG_EAST_1", 1860.0, 1040.0),
        ("J_E2", "SIG_EAST_2", 1860.0, 845.0),
        ("J_E3", "SIG_EAST_3", 1860.0, 650.0),
        ("J_S1", "SIG_SOUTH_1", 1270.0, 220.0),
        ("J_S2", "SIG_SOUTH_2", 1065.0, 220.0),
        ("J_S3", "SIG_SOUTH_3", 860.0, 220.0),
        ("J_W1", "SIG_WEST_1", 260.0, 650.0),
        ("J_W2", "SIG_WEST_2", 260.0, 845.0),
        ("J_W3", "SIG_WEST_3", 260.0, 1040.0),
    ]
    for des, net, x, y in specs:
        periphs[des] = PcbComponent(
            comp_id=f"c_{des}",
            designator=des,
            layer_id=1,
            x=x,
            y=y,
            angle=0.0,
            pads=[PcbPad("1", f"p_{des}", net, 1, x, y, 50.0, 50.0)],
            bbox=(x - 50.0, y - 50.0, x + 50.0, y + 50.0),
        )

    return ParsedPcb(
        title="Open_4Edge_MCU_PinSwap",
        uuid="pinswap_demo",
        board_bbox=(0.0, 0.0, 2120.0, 1680.0),
        board_outline=[(0.0, 0.0), (2120.0, 0.0), (2120.0, 1680.0), (0.0, 1680.0)],
        cutouts=[],
        layers={1: {"name": "Top"}, 2: {"name": "Bottom"}},
        nets={p.net for c in periphs.values() for p in c.pads},
        components=periphs,
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )


def test_four_edge_pin_swap_eliminates_all_crossings_and_preserves_fixed_rails():
    pcb = _make_tangled_4edge_mcu_pcb()
    res = optimize_mcu_pin_swap(pcb, mcu_des="U1")
    assert res["ok"] is True
    assert res["fixed_pins_preserved"] == 4
    assert res["swappable_count"] == 12
    assert res["before_crossings"] >= 10
    assert res["after_crossings"] == 0
    assert res["crossings_eliminated_pct"] == 100.0
    assert res["after_hpwl_mil"] < res["before_hpwl_mil"]

    svg = render_pin_swap_svg(pcb, res)
    assert "ZERO CROSSINGS" in svg
    assert "<svg" in svg and "</svg>" in svg


def test_pin_swap_cli_mcp_and_handoff_sync_on_real_eprj3():
    with tempfile.TemporaryDirectory() as tmp:
        svg_path = Path(tmp) / "pinswap_diff.svg"
        ho_dir = Path(tmp) / "handoff"
        res = run_pin_swap_file(CASE3_REV_B, svg_out=svg_path, handoff_dir=ho_dir, project_name="open_io_swapped")
        assert res["ok"] is True
        assert res["mcu_designator"] == "U1"
        assert svg_path.is_file()
        assert (ho_dir / "board_pins.h").is_file()

        mcp_res = dispatch_tool(
            "eda_pin_swap",
            {"project_path": str(CASE3_REV_B), "svg_out": str(Path(tmp) / "mcp_ps.svg")},
        )
        assert mcp_res["ok"] is True
        assert Path(tmp, "mcp_ps.svg").is_file()

        proc = subprocess.run(
            [sys.executable, "-m", "agent_eda_flow.cli", "pin-swap", "--path", str(CASE3_REV_B)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert proc.returncode == 0, proc.stderr
        cli_rep = json.loads(proc.stdout)
        assert cli_rep["ok"] is True
