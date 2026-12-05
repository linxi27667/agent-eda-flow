"""Comprehensive test suite & clean-room hygiene gate for `agent-eda-flow`."""

from __future__ import annotations

import copy
import io
import json
import re
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from agent_eda_flow.audit import LCSC_RE, audit_enet_data
from agent_eda_flow.blocks import get_block, instantiate_block, list_blocks
from agent_eda_flow.cli import main as cli_main
from agent_eda_flow.env_paths import assert_not_inside_obsidian_vault
from agent_eda_flow.handoff import generate_handoff_bundle
from agent_eda_flow.mcp_server import dispatch_tool, run_mcp_stdio
from agent_eda_flow.sch_kit import (
    build_4pin_crystal_plan,
    check_boxes_against_frames,
    compute_bento_frame_rect,
    compute_pin_gap_bridges,
    get_opc_spec,
    is_valid_sys_lib_uuid,
    snap5,
)
from agent_eda_flow.spec_gate import init_task_workspace, validate_design_spec

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_DIR = REPO_ROOT / "examples" / "stm32f407-industrial-4g"

BANNED_CLEANROOM_PATTERNS = re.compile(
    r"(高昌|GcCarLifts|GcMes|GcBenxin|K3Cloud|juncheng\.liu|GZDZ0098|10\.1\.3\.)",
    re.IGNORECASE,
)


def test_cleanroom_hygiene_zero_employer_leaks():
    """Ensure the public repository contains zero employer/internal identifiers."""
    checked = 0
    for p in REPO_ROOT.rglob("*"):
        if not p.is_file():
            continue
        if any(part in p.parts for part in (".git", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache")):
            continue
        if p.name == "test_agent_eda_flow.py":
            continue
        if p.suffix.lower() in {".py", ".md", ".json", ".toml", ".yml", ".yaml", ".js", ".mjs"}:
            txt = p.read_text(encoding="utf-8", errors="ignore")
            m = BANNED_CLEANROOM_PATTERNS.search(txt)
            assert m is None, f"Clean-room leak '{m.group(0)}' found in {p.relative_to(REPO_ROOT)}"
            checked += 1
    assert checked >= 12


def test_vault_isolation_and_spec_freeze_gate():
    with tempfile.TemporaryDirectory() as tmp:
        fake_vault = Path(tmp) / "ObsVault"
        (fake_vault / ".obsidian").mkdir(parents=True)
        with pytest.raises(ValueError):
            assert_not_inside_obsidian_vault(fake_vault / "work")

        wdir = Path(tmp) / "ext_work"
        manifest = init_task_workspace("pilot-board", "uuid-001", wdir)
        spec_file = Path(manifest["designSpec"])
        assert not validate_design_spec(spec_file)["passed"]

    example_spec = EXAMPLE_DIR / "design-spec.md"
    res = validate_design_spec(example_spec)
    assert res["passed"] is True, res


def test_geometry_crystal_and_bento_overflow():
    assert snap5(12.6) == 15
    assert is_valid_sys_lib_uuid("0819f05c4eef4c71ace90d822a990e87")
    assert not is_valid_sys_lib_uuid("short_id")
    assert get_opc_spec("LEFT", "OUT", "MCU_TX", 100, 200)["rotation"] == 180
    assert get_opc_spec("RIGHT", "OUT", "MCU_TX", 300, 200)["rotation"] == 0

    plan = build_4pin_crystal_plan(
        cx=500,
        cy=500,
        xtal_pins={
            "1": {"x": 480, "y": 490},
            "2": {"x": 520, "y": 490},
            "3": {"x": 520, "y": 510},
            "4": {"x": 480, "y": 510},
        },
        left_cap_pins=((440, 475), (440, 435)),
        right_cap_pins=((560, 495), (560, 455)),
        left_sig=("BI", "MCU_HSE_IN"),
        right_sig=("BI", "MCU_HSE_OUT"),
    )
    assert sorted(f[4] for f in plan["flags"]) == [0, 0, 0, 180]

    rect = compute_bento_frame_rect([(100, 200, 300, 400)])
    frame = {"id": "F1", "title": "Power", "rect": rect}
    assert check_boxes_against_frames([{"kind": "part:U1", "box": [100, 200, 300, 400]}], [], [frame]) == []
    assert len(check_boxes_against_frames([{"kind": "lbl:OPC", "box": [10, 200, 300, 400]}], [], [frame])) == 1
    assert compute_pin_gap_bridges({"1": (100, 220)}, {"1": (100, 215)}) == [[100, 215, 100, 220]]


def test_13_industrial_blocks_and_multi_instance_isolation():
    blocks = list_blocks()
    assert len(blocks) == 13
    for bmeta in blocks:
        blk = get_block(bmeta["id"])
        assert len(blk["pcb_layout_redlines"]) >= 1
        for part in blk["bom"]:
            assert LCSC_RE.match(part["lcsc"])

    ch0 = instantiate_block("ind.io.do_24v_highside_pmos", instance_idx=0)
    ch1 = instantiate_block("ind.io.do_24v_highside_pmos", instance_idx=1)
    assert ch0["resolved_ports"]["VALVE_OUT"] == "24V_OUT0"
    assert ch1["resolved_ports"]["VALVE_OUT"] == "24V_OUT1"
    i0 = {n for p in ch0["parts"] for n in p["pins"].values() if n.startswith("_")}
    i1 = {n for p in ch1["parts"] for n in p["pins"].values() if n.startswith("_")}
    assert i0.isdisjoint(i1)


def test_audit_gates_and_fault_injections():
    enet = json.loads((EXAMPLE_DIR / "sample_clean.enet").read_text(encoding="utf-8"))
    ok_res = audit_enet_data(enet)
    assert ok_res["passed"] is True, ok_res

    bad_sp = copy.deepcopy(enet)
    bad_sp["components"]["u_mcu"]["pinInfoMap"]["1"]["net"] = "MCU_TYPO_ORPHAN"
    assert any(e["gate"] == "G1_SINGLE_PIN_NET" for e in audit_enet_data(bad_sp)["errors"])

    bad_can = copy.deepcopy(enet)
    bad_can["components"]["u_can"]["pinInfoMap"]["7"]["net"] = "GND"
    assert any(e["gate"] == "G2_BUS_GND_SHORT" for e in audit_enet_data(bad_can)["errors"])

    bad_op = copy.deepcopy(enet)
    bad_op["components"]["u_opamp"]["pinInfoMap"]["6"]["net"] = ""
    assert any(e["gate"] == "G4_UNTERMINATED_OPAMP" for e in audit_enet_data(bad_op)["errors"])


def test_cli_and_mcp_stdio_roundtrip():
    enet_path = str(EXAMPLE_DIR / "sample_clean.enet")
    spec_path = str(EXAMPLE_DIR / "design-spec.md")
    assert cli_main(["audit", "--enet", enet_path, "--spec", spec_path, "--json"]) == 0

    with tempfile.TemporaryDirectory() as tmp:
        assert cli_main(["handoff", "--enet", enet_path, "--out-dir", tmp, "--project", "ci_pilot"]) == 0
        hw = json.loads((Path(tmp) / "hardware_spec.json").read_text(encoding="utf-8"))
        assert hw["mcu"] == "STM32F407ZET6"
        assert (Path(tmp) / "board_pins.h").is_file()

    bundle = generate_handoff_bundle(json.loads(Path(enet_path).read_text(encoding="utf-8")))
    assert "BOARD_UART1_TX_PORT_NAME" in bundle["board_pins_h"]

    # Test MCP stdio server initialize + tools/list + tools/call
    reqs = "\n".join(
        [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "eda_blocks_list", "arguments": {"category": "power"}},
                }
            ),
        ]
    )
    out_buf = io.StringIO()
    with patch("sys.stdin", io.StringIO(reqs + "\n")), patch("sys.stdout", out_buf):
        assert run_mcp_stdio() == 0
    lines = [json.loads(ln) for ln in out_buf.getvalue().strip().splitlines()]
    assert len(lines) == 3
    assert len(lines[1]["result"]["tools"]) == 8
    assert len(dispatch_tool("eda_blocks_list", {"category": "power"})) == 4
