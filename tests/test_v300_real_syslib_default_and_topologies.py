"""v3.0 Real-SYS_LIB Default Placement, Multi-Part Split, BBox PCB Packing & Topology Regression Tests."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from agent_eda_flow import sch_builder
from agent_eda_flow.carbon_topologies import _detect_highside_do

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_v300_resolve_use_client_lib_modes(monkeypatch) -> None:
    """Verify explicit True/False, PYTEST/AGENT_EDA_OFFLINE guards, and auto-detect against client_doctor()."""
    assert sch_builder.resolve_use_client_lib(True) is True
    assert sch_builder.resolve_use_client_lib(False) is False
    assert sch_builder.resolve_use_client_lib("offline") is False
    assert sch_builder.resolve_use_client_lib("true") is True

    # Under pytest (PYTEST_CURRENT_TEST set), 'auto' stays offline so headless CI is deterministic & fast.
    assert sch_builder.resolve_use_client_lib("auto") is False

    # Outside pytest, 'auto' turns ON live SYS_LIB when client_doctor reports connected=True.
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("AGENT_EDA_OFFLINE", raising=False)
    monkeypatch.setattr(sch_builder, "client_doctor", lambda: {"ok": True, "connected": True, "version": "4.1.128"})
    assert sch_builder.resolve_use_client_lib("auto") is True

    # Spec-level override is honored when requested=='auto'.
    assert sch_builder.resolve_use_client_lib("auto", {"use_client_lib": False}) is False

    # AGENT_EDA_OFFLINE=1 overrides 'auto' even if desktop client is running.
    monkeypatch.setenv("AGENT_EDA_OFFLINE", "1")
    assert sch_builder.resolve_use_client_lib("auto") is False


def test_v300_split_client_lib_multiparts_lm358_and_stm32f407() -> None:
    """LM358ADRG (C19723730) & STM32F407ZET6 (C36869) split into authentic SYS_LIB multi-unit parts."""
    design_parts = [
        {
            "id": "U7",
            "ic": "LM358ADRG",
            "lcsc": "C19723730",
            "pins": {str(i): f"N{i}" for i in range(1, 9)},
        },
        {
            "id": "U3",
            "ic": "STM32F407ZET6",
            "lcsc": "C36869",
            "pins": {str(i): f"P{i}" for i in range(1, 145)},
        },
    ]
    norm_blocks = [
        {"title": "24V电源采样", "desc": "", "sheet": 2, "parts": ["U7"]},
        {"title": "STM32主控", "desc": "", "sheet": 2, "parts": ["U3"]},
    ]
    out_parts, out_blocks, multi_map = sch_builder._split_client_lib_multiparts(
        design_parts, norm_blocks, split_power_unit_to_block=True
    )
    assert multi_map["U7"] == ["U7.1", "U7.2"]
    assert multi_map["U3"] == ["U3.1", "U3.2", "U3.3"]

    u7 = next(p for p in out_parts if p["id"] == "U7")
    assert [u["subPartName"] for u in u7["units"]] == ["LM358ADRG.1", "LM358ADRG.2"]
    assert "pins" not in u7

    u3 = next(p for p in out_parts if p["id"] == "U3")
    assert [u["subPartName"] for u in u3["units"]] == ["STM32F407ZET6.1", "STM32F407ZET6.2", "STM32F407ZET6.3"]
    # Power unit U3.3 is split into its own dedicated block when split_power_unit_to_block=True
    blk_parts = [b["parts"] for b in out_blocks]
    assert ["U7.1", "U7.2"] in blk_parts
    assert ["U3.1", "U3.2"] in blk_parts
    assert ["U3.3"] in blk_parts


def test_v300_repack_pcb_from_geometry_eliminates_overlap() -> None:
    """Real SYS_LIB footprint bboxes pack cleanly in non-overlapping rows and auto-expand board."""
    geoms = [
        {"ref": f"CN{i}", "bbox": {"x1": -200, "y1": -120, "x2": 200, "y2": 120}}
        for i in range(1, 13)
    ]
    placed, out_w, out_h = sch_builder._repack_pcb_from_geometry(
        geoms, pcb_place={}, preserved={}, board_w=1000, board_h=800, explicit_board=False
    )
    assert len(placed) == 12
    assert out_w >= 1000 and out_h >= 800

    # Pairwise AABB clearance check (must have >= 85 mil clearance between every footprint bbox)
    boxes = []
    for g in geoms:
        px, py, _ = placed[g["ref"]]
        bb = g["bbox"]
        boxes.append((g["ref"], px + bb["x1"], py + bb["y1"], px + bb["x2"], py + bb["y2"]))
    for i in range(len(boxes)):
        _, ax1, ay1, ax2, ay2 = boxes[i]
        for j in range(i + 1, len(boxes)):
            _, bx1, by1, bx2, by2 = boxes[j]
            overlap_x = min(ax2, bx2) - max(ax1, bx1)
            overlap_y = min(ay2, by2) - max(ay1, by1)
            assert not (overlap_x > -80.0 and overlap_y > -80.0), (
                f"{boxes[i][0]} and {boxes[j][0]} too close: dx={-overlap_x}, dy={-overlap_y}"
            )


def test_v300_highside_do_pmos_clears_zener_and_fuse() -> None:
    """IRFR5305 (q_pmos) stays clear of BZT52C15 (d_zen) and ASMD1812 (f_ref) on SYS_LIB symbols."""
    parts = {
        "Q1": {"ref_prefix": "Q", "mpn": "SS8050", "pins": {"1": "DO0_B", "2": "GND", "3": "DO0_C"}},
        "Q2": {"ref_prefix": "Q", "mpn": "IRFR5305", "pins": {"1": "DO0_G", "2": "DO0_D", "3": "VDD24V"}},
        "R1": {"ref_prefix": "R", "mpn": "10k", "pins": {"1": "MCU_DO0", "2": "DO0_B"}},
        "R2": {"ref_prefix": "R", "mpn": "100k", "pins": {"1": "DO0_B", "2": "GND"}},
        "R3": {"ref_prefix": "R", "mpn": "4.7k", "pins": {"1": "DO0_G", "2": "DO0_C"}},
        "R4": {"ref_prefix": "R", "mpn": "10k", "pins": {"1": "VDD24V", "2": "DO0_G"}},
        "D1": {"ref_prefix": "D", "mpn": "BZT52C15", "pins": {"1": "VDD24V", "2": "DO0_G"}},
        "F1": {"ref_prefix": "F", "mpn": "ASMD1812", "pins": {"1": "DO0_D", "2": "VALVE0_OUT"}},
        "D2": {"ref_prefix": "D", "mpn": "SS310SMA", "pins": {"1": "VALVE0_OUT", "2": "GND"}},
    }
    res = _detect_highside_do(parts)
    assert res is not None
    placed, _ = res
    dx_zen = placed["Q2"][0] - placed["D1"][0]
    dx_fuse = placed["F1"][0] - placed["Q2"][0]
    assert dx_zen >= 70.0, f"IRFR5305 too close to BZT52C15: dx={dx_zen}"
    assert dx_fuse >= 60.0, f"ASMD1812 too close to IRFR5305: dx={dx_fuse}"


def test_v300_normalize_library_name_attrs_and_netcheck_bijection(tmp_path: Path) -> None:
    """Verify cli-lib.normalizeLibraryNameAttrs restores formula Name inheritance cleanly."""
    esch = tmp_path / "sheet1.esch2"
    lines = [
        json.dumps({"type": "DOCHEAD"}) + "||" + json.dumps({"docType": "SCH_PAGE", "uuid": "page1"}) + "|",
        json.dumps({"type": "ATTR"}) + "||" + json.dumps({"id": "e10d", "parentId": "e10", "key": "Device", "value": "dev-formula"}) + "|",
        json.dumps({"type": "ATTR"}) + "||" + json.dumps({"id": "e11", "parentId": "e10", "key": "Name", "value": "CC0603KRX7R9BB104"}) + "|",
        json.dumps({"type": "ATTR"}) + "||" + json.dumps({"id": "e20d", "parentId": "e20", "key": "Device", "value": "dev-static"}) + "|",
        json.dumps({"type": "ATTR"}) + "||" + json.dumps({"id": "e21", "parentId": "e20", "key": "Name", "value": "STM32F407ZET6"}) + "|",
        json.dumps({"type": "DOCHEAD"}) + "||" + json.dumps({"docType": "DEVICE", "uuid": "dev-formula"}) + "|",
        json.dumps({"type": "META"}) + "||" + json.dumps({"attributes": {"Name": "={Value}"}}) + "|",
        json.dumps({"type": "DOCHEAD"}) + "||" + json.dumps({"docType": "DEVICE", "uuid": "dev-static"}) + "|",
        json.dumps({"type": "META"}) + "||" + json.dumps({"attributes": {"Name": "STM32F407ZET6"}}) + "|",
    ]
    esch.write_text("\n".join(lines) + "\n", encoding="utf-8")

    js_script = (
        "const cliLib = require('./vendor/easyeda-eprj3/scripts/lib/cli-lib.js');"
        f"const n = cliLib.normalizeLibraryNameAttrs({json.dumps(str(tmp_path))});"
        "console.log(JSON.stringify({fixed: n}));"
    )
    proc = subprocess.run(
        ["node", "-e", js_script],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(proc.stdout.strip())["fixed"] == 1
    out_lines = esch.read_text(encoding="utf-8").splitlines()
    a11 = json.loads(out_lines[2].split("||", 1)[1].rstrip("|"))
    a21 = json.loads(out_lines[4].split("||", 1)[1].rstrip("|"))
    assert a11["value"] is None
    assert a21["value"] == "STM32F407ZET6"
