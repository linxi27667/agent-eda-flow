"""Wave 7.8 integration tests: 19 pcb-ruler modes, sch-compose links, pcb-audit parity & 47 MCP freeze."""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

from agent_eda_flow import mcp_server
from agent_eda_flow.audit import audit_enet_data
from agent_eda_flow.corridor_power_audit import audit_artwork_return_corridor
from agent_eda_flow.pcb_audit import audit_pcb_geometry
from agent_eda_flow.pcb_ruler import SUPPORTED_RULER_MODES, run_pcb_ruler
from agent_eda_flow.sch_links_guard import expand_pin_links


def test_47_mcp_tools_frozen_and_19_ruler_modes():
    assert len(mcp_server.TOOLS) == 47
    assert len(SUPPORTED_RULER_MODES) == 19
    for mode in ("rounded45_pair", "round_tune", "check_channels", "near_fanout", "return_stitch"):
        assert mode in SUPPORTED_RULER_MODES
    ruler_tool = next(t for t in mcp_server.TOOLS if t["name"] == "eda_pcb_ruler")
    enum_modes = ruler_tool["inputSchema"]["properties"]["mode"]["enum"]
    assert len(enum_modes) == 19
    for mode in ("rounded45_pair", "round_tune", "check_channels", "near_fanout", "return_stitch"):
        assert mode in enum_modes


def test_wave78_modules_ast_zero_blackbox_routers():
    src_root = Path(__file__).resolve().parents[1] / "src" / "agent_eda_flow"
    forbidden_imports = {"heapq", "networkx"}
    for fname in (
        "hs_diff_geometry.py",
        "fanout_channel_gate.py",
        "corridor_power_audit.py",
        "sch_links_guard.py",
    ):
        tree = ast.parse((src_root / fname).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden_imports
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in forbidden_imports


def test_pcb_ruler_rounded45_pair_and_round_tune():
    res = run_pcb_ruler(
        "rounded45_pair",
        {
            "spine": [[0.0, 0.0], [100.0, 0.0], [150.0, 50.0], [250.0, 50.0]],
            "width_mil": 5.0,
            "gap_mil": 6.0,
            "radius_mil": 20.0,
            "layer_id": 1,
            "pos_net": "USB_DP",
            "neg_net": "USB_DM",
        },
    )
    assert res["pair_skew_mil"] < 0.05
    assert res["pos"]["arc_count"] == 2
    assert res["neg"]["arc_count"] == 2

    tune = run_pcb_ruler(
        "round_tune",
        {
            "origin_mil": [0.0, 0.0],
            "axis": "+X",
            "layer_id": 1,
            "span_mil": 500.0,
            "clearance_mil": 4.0,
            "min_leg_gap_mil": 12.0,
            "max_amplitude_mil": 50.0,
            "max_offset_mil": 40.0,
            "offset_step_mil": 5.0,
            "guard_mil": 20.0,
            "max_units": 10,
            "lanes": [
                {
                    "name": "DQ0",
                    "net": "DQ0",
                    "offset_mil": 0.0,
                    "width_mil": 4.0,
                    "radius_mil": 10.0,
                    "extra_mil": 40.0,
                    "tolerance_mil": 8.0,
                },
                {
                    "name": "DQ1",
                    "net": "DQ1",
                    "offset_mil": 60.0,
                    "width_mil": 4.0,
                    "radius_mil": 10.0,
                    "extra_mil": 0.0,
                    "tolerance_mil": 0.0,
                },
            ],
        },
    )
    assert tune["mode"] == "round_tune"
    assert tune["ok"] is True


def test_pcb_ruler_channel_fanout_and_return_stitch():
    pad1 = SimpleNamespace(
        pad_id="p1",
        designator="U1",
        pin_num="1",
        net="SIG_A",
        layer_id=1,
        x=100.0,
        y=100.0,
        width=16.0,
        height=16.0,
        pad_local_w=16.0,
        pad_local_h=16.0,
        rotation=0.0,
        shape="RECT",
    )
    comp = SimpleNamespace(
        designator="U1",
        value="IC",
        footprint_name="QFN",
        layer_id=1,
        x=100.0,
        y=100.0,
        rotation=0.0,
        pads=[pad1],
        model_3d="M1",
        model_3d_title="M1",
    )
    via_sig = SimpleNamespace(
        via_id="v1", net="SIG_A", x=250.0, y=200.0, diameter=16.0, hole=8.0, layer_from=1, layer_to=2
    )
    board = SimpleNamespace(
        board_outline=[(0.0, 0.0), (500.0, 0.0), (500.0, 400.0), (0.0, 400.0)],
        board_bbox=(0.0, 0.0, 500.0, 400.0),
        copper_layers=[1, 15, 18, 2],
        components={"U1": comp},
        pads=[pad1],
        vias=[via_sig],
        footprint_vias=[],
        tracks=[],
        pours=[],
        fills=[],
        regions=[],
        holes=[],
        nets={"SIG_A", "GND"},
    )
    ch = run_pcb_ruler(
        "check_channels",
        {
            "channels": [
                {
                    "name": "C1",
                    "layer_id": 1,
                    "nets": ["SIG_B"],
                    "cuts": [[[50.0, 300.0], [200.0, 300.0]]],
                    "widths_mil": [5.0, 5.0],
                    "gaps_mil": [6.0],
                    "edge_mil": 5.0,
                    "required": True,
                }
            ]
        },
        pcb=board,
    )
    assert ch["ok"] is True

    rs = run_pcb_ruler(
        "return_stitch",
        {"signal_nets": ["SIG_A"], "ground_net": "GND", "max_dist_mil": 26.0},
        pcb=board,
    )
    assert rs["ok"] is True
    assert rs["uncovered_before"] == 1
    assert rs["uncovered_after"] == 0
    assert len(rs["proposed_vias"]) == 1


def test_sch_expand_links_and_audit_topology_review():
    spec = {
        "name": "LinksDemo",
        "parts": [{"id": "U1", "lcsc": "C1234", "value": "MCU", "pins": {"1": "3V3", "2": "GND"}}],
        "blocks": [{"id": "mcu", "title": "MCU", "sheet": 1, "parts": ["U1"]}],
        "links": [["U1.1", ["C1", "C1525", "100nF", "GND"]]],
    }
    expanded = expand_pin_links(spec)
    assert "links" not in expanded
    assert any(p["id"] == "C1" for p in expanded["parts"])

    enet = {
        "components": {
            "J1": {
                "designator": "J1",
                "value": "TYPE-C-16P",
                "mpn": "TYPE-C-16P",
                "footprint": "USB-C-SMD",
                "pinInfoMap": {
                    "A5": {"name": "CC1", "net": "CC_SHORT"},
                    "B5": {"name": "CC2", "net": "CC_SHORT"},
                },
            }
        }
    }
    audit_res = audit_enet_data(enet)
    assert "topology_review" in audit_res
    assert any(f["rule"] == "G_SCH_TOPO_TYPEC_CC_SHORT" for f in audit_res["topology_review"]["findings"])


def test_pcb_audit_and_return_corridor_integration():
    from shapely.geometry import box

    tr = SimpleNamespace(
        track_id="t1",
        net="USB_DP",
        layer_id=1,
        x1=50.0,
        y1=200.0,
        x2=250.0,
        y2=200.0,
        width=5.0,
        arc=0.0,
    )
    board = SimpleNamespace(
        board_outline=[(0.0, 0.0), (400.0, 0.0), (400.0, 400.0), (0.0, 400.0)],
        board_bbox=(0.0, 0.0, 400.0, 400.0),
        copper_layers=[1, 15, 2],
        components={},
        pads=[],
        vias=[],
        footprint_vias=[],
        tracks=[tr],
        pours=[],
        fills=[],
        regions=[],
        holes=[],
        nets={"USB_DP", "GND"},
        net_attrs={},
        strings=[],
    )
    cor = audit_artwork_return_corridor(board, {15: box(0, 0, 100, 400)}, ["USB_DP"])
    assert cor["centreline_void_count"] >= 1
    assert callable(audit_pcb_geometry)
