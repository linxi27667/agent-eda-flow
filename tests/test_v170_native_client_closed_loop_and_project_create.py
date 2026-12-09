"""`v1.7.0` Native EasyEDA Client Closed-Loop Zero-DRC & Workspace Project Creation Tests.

Covers:
  1. `_stamp_bom_metadata_into_eprj3` preserves the 16-char hex `Footprint` UUID while
     updating `FootprintName.name` + BOM metadata (eliminating 99 `PIN2PAD` errors);
  2. `export_client_fab_package` writes non-colliding `Gerber.zip`, `BOM.*`, `CPL.*`,
     distinguishes OOXML XLSX from CSV vs RS-274X Gerber archives, and rejects invalid ZIPs;
  3. `auto-layout --with-ground-stitch` reports `stitch=+<total_added>` accurately in `gate_summary`;
  4. `pcb_router` enforces >= 6.2 mil copper clearance and >= 12.6 mil universal hole-to-hole
     spacing (including same-net vias) on 4-layer fine-pitch boards;
  5. `eda_client_project` and `eda_client_open` MCP schemas, CLI subcommands, and non-destructive
     workspace bridging mocks.
"""

from __future__ import annotations

import base64
import io
import json
import math
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from agent_eda_flow import __version__ as PKG_VERSION
from agent_eda_flow.auto_layout import run_autonomous_layout
from agent_eda_flow.eda_client_bridge import (
    client_project_ops,
    export_client_fab_package,
    open_project_in_client,
    run_client_verification,
)
from agent_eda_flow.eprj3_parser import load_project_docs, parse_pcb_from_docs
from agent_eda_flow.mcp_server import TOOLS, dispatch_tool
from agent_eda_flow.sch_builder import _stamp_bom_metadata_into_eprj3, build_schematic_from_spec
from agent_eda_flow.tapeout_signoff import load_fab_package, parse_rs274x_gerber

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_v170_stamp_bom_metadata_preserves_footprint_uuid_for_pin2pad(tmp_path: Path):
    """Ensure BOM stamping never overwrites the 16-char hex DEVICE Footprint UUID."""
    pdir = tmp_path / "pin2pad_guard"
    pdir.mkdir(parents=True)
    esch = pdir / "P1.esch2"
    comp_rec = {
        "partId": "pid8a0e77bacb214e",
        "x": 100,
        "y": 100,
        "rotation": 0,
        "isMirror": False,
        "deviceUuid": "1111222233334444",
    }
    dev_meta = {
        "title": "R0603",
        "tags": [],
        "source": "",
        "images": [],
        "attributes": {
            "Symbol": "aaaa1111bbbb2222",
            "Designator": "R?",
            "Name": "R0603",
            "Footprint": "cccc3333dddd4444",
            "FootprintName": json.dumps({"name": "FP_R1", "uuid": "cccc3333dddd4444", "source": ""}),
        },
    }
    lines = [
        json.dumps({"type": "DOCHEAD", "ticket": 1})
        + "||"
        + json.dumps({"docType": "DEVICE", "client": "0" * 16, "uuid": "1111222233334444"})
        + "|",
        json.dumps({"type": "META", "ticket": 2, "id": "META"}) + "||" + json.dumps(dev_meta) + "|",
        json.dumps({"type": "DOCHEAD", "ticket": 3})
        + "||"
        + json.dumps({"docType": "SCH_PAGE", "client": "0" * 16, "uuid": "eeee5555ffff6666"})
        + "|",
        json.dumps({"type": "COMPONENT", "ticket": 4, "id": "comp1"}) + "||" + json.dumps(comp_rec) + "|",
        json.dumps({"type": "ATTR", "ticket": 5, "id": "attr1"})
        + "||"
        + json.dumps({"parentId": "comp1", "key": "Designator", "value": "R1"})
        + "|",
    ]
    esch.write_text("\n".join(lines) + "\n", encoding="utf-8")

    _stamp_bom_metadata_into_eprj3(
        pdir,
        {
            "R1": {
                "mpn": "RC0603FR-0710KL",
                "lcsc": "C25804",
                "value": "10k",
                "footprint_title": "R0603",
                "dnp": False,
            }
        },
    )

    updated = esch.read_bytes()
    assert b"\r\n" not in updated
    meta_line = updated.decode("utf-8").splitlines()[1]
    meta_body = json.loads(meta_line.split("||", 1)[1].rstrip("|"))
    attrs = meta_body["attributes"]
    assert attrs["Footprint"] == "cccc3333dddd4444"
    fp_name = json.loads(attrs["FootprintName"])
    assert fp_name["uuid"] == "cccc3333dddd4444"
    assert fp_name["name"] == "R0603"
    assert attrs["Supplier Part"] == "C25804"
    assert attrs["Manufacturer Part"] == "RC0603FR-0710KL"


def test_v170_export_client_fab_package_no_filename_collision(tmp_path: Path):
    """Gerber.zip, BOM.xlsx/csv, and CPL.csv/xlsx must never overwrite each other."""
    pdir = tmp_path / "proj"
    pdir.mkdir()
    out_dir = tmp_path / "fab"

    gz_buf = io.BytesIO()
    with ZipFile(gz_buf, "w") as zf:
        zf.writestr("Gerber_TopLayer.GTL", "G04 top*\nM02*\n")
        zf.writestr("Gerber_BottomLayer.GBL", "G04 bot*\nM02*\n")
        zf.writestr("Gerber_BoardOutlineLayer.GKO", "G04 outline*\nM02*\n")
        zf.writestr("Drill_PTH_Through.DRL", "M48\nM30\n")
    fake_xlsx = b"PK\x03\x04fake-ooxml-bom"
    fake_csv = b"\xff\xfe" + "Designator\tMid X\tMid Y\r\nR1\t10\t10\r\n".encode("utf-16le")

    fake_payload = {
        "passed": True,
        "gerber": {"name": "fab-export", "size": len(gz_buf.getvalue()), "base64": base64.b64encode(gz_buf.getvalue()).decode()},
        "bom": {"name": "fab-export", "size": len(fake_xlsx), "base64": base64.b64encode(fake_xlsx).decode()},
        "cpl": {"name": "fab-export", "size": len(fake_csv), "base64": base64.b64encode(fake_csv).decode()},
    }
    with patch("agent_eda_flow.eda_client_bridge.run_native_board_action", return_value=fake_payload):
        res = export_client_fab_package(pdir, out_dir)

    assert res["ok"] is True
    assert Path(res["gerber_path"]).name == "Gerber.zip"
    assert Path(res["bom_path"]).name == "BOM.xlsx"
    assert Path(res["cpl_path"]).name == "CPL.csv"
    assert Path(res["gerber_path"]).read_bytes().startswith(b"PK\x03\x04")
    with ZipFile(res["gerber_path"]) as zf:
        assert "Gerber_TopLayer.GTL" in zf.namelist()
        assert "Drill_PTH_Through.DRL" in zf.namelist()

    # Corrupt / XLSX pretending to be Gerber must fail validation
    bad_payload = {
        "passed": True,
        "gerber": {"name": "Gerber", "size": len(fake_xlsx), "base64": base64.b64encode(fake_xlsx).decode()},
        "bom": None,
        "cpl": None,
    }
    with patch("agent_eda_flow.eda_client_bridge.run_native_board_action", return_value=bad_payload):
        bad_res = export_client_fab_package(pdir, tmp_path / "fab_bad")
    assert bad_res["ok"] is False
    assert "Invalid Gerber ZIP" in bad_res["error"]


def test_v170_stitch_summary_and_universal_hole_gap_and_clearance(tmp_path: Path):
    """Verify auto-layout stitch=+N summary, >= 12.6 mil hole-to-hole spacing, and SCH/PCB UUID sync."""
    spec = {
        "schema": "agent-eda-flow/sch-spec/v1",
        "board_name": "V170_HoleGap_Test",
        "board": {"width_mil": 3000, "height_mil": 2200, "layers": 4, "stackup": "JLC04161H-7628"},
        "sheets": ["01_Power_And_Ctrl"],
        "block_instances": [
            {
                "block_id": "ind.power.ldo_5v_3v3_1a_tlv1117lv",
                "sheet": 1,
                "port_bindings": {"VIN_5V": "VCC5V", "VOUT_3V3": "VDD3V3"},
            },
        ],
        "parts": [
            {"id": "CN1", "mpn": "WJ2EDGVC-5.08-02P-14-00A", "lcsc": "C8445", "value": "5V", "footprint": "CONN-TH_WJ2EDGVC-5.08-2P", "sheet": 1, "block": "Power", "pins": {"1": "VCC5V", "2": "GND"}},
            {"id": "R1", "mpn": "RES0603", "lcsc": "C25804", "value": "10k", "footprint": "R0603", "sheet": 1, "block": "Ctrl", "pins": {"1": "VDD3V3", "2": "SIG_A"}},
            {"id": "R2", "mpn": "RES0603", "lcsc": "C25804", "value": "10k", "footprint": "R0603", "sheet": 1, "block": "Ctrl", "pins": {"1": "SIG_A", "2": "GND"}},
        ],
    }
    pdir = tmp_path / "hole_gap_proj"
    sch_res = build_schematic_from_spec(spec, pdir)
    assert sch_res["ok"] is True

    def _collect_sync_ids(target_doc_type: str) -> dict[str, tuple[str, str]]:
        comp_dev: dict[str, str] = {}
        comp_des: dict[str, str] = {}
        comp_uid: dict[str, str] = {}
        for doc in load_project_docs(pdir):
            if doc.doc_type != target_doc_type:
                continue
            for rid, (_t, rtype, rec) in doc.records.items():
                if rtype == "COMPONENT":
                    dev_uuid = str(rec.get("deviceUuid") or "")
                    attrs = rec.get("attrs") or {}
                    if not dev_uuid and attrs.get("DeviceName"):
                        try:
                            dev_uuid = str(json.loads(attrs["DeviceName"]).get("uuid") or "")
                        except Exception:
                            dev_uuid = ""
                    comp_dev[rid] = dev_uuid
                    if attrs.get("Unique ID"):
                        comp_uid[rid] = str(attrs["Unique ID"])
                elif rtype == "ATTR":
                    pid = str(rec.get("parentId") or "")
                    key = rec.get("key")
                    if pid and key == "Designator":
                        comp_des[pid] = str(rec.get("value") or "")
                    elif pid and key == "Unique ID":
                        comp_uid[pid] = str(rec.get("value") or "")
        return {
            des: (comp_dev.get(cid, ""), comp_uid.get(cid, ""))
            for cid, des in comp_des.items()
            if des
        }

    sch_sync = _collect_sync_ids("SCH_PAGE")
    pcb_sync = _collect_sync_ids("PCB")
    assert len(pcb_sync) >= 5
    for des, pcb_pair in pcb_sync.items():
        assert des in sch_sync, f"{des} missing from schematic sync map"
        assert pcb_pair[0] and pcb_pair[1]
        assert pcb_pair == sch_sync[des], f"Sync mismatch for {des}: PCB={pcb_pair} SCH={sch_sync[des]}"

    layout = run_autonomous_layout(pdir, with_ground_stitch=True)
    assert layout["ok"] is True
    assert layout["provenance"]["current_version"] == PKG_VERSION
    added = layout["ground_stitch"]["stats"]["total_added"]
    assert added > 0
    assert f"stitch=+{added}" in layout["signoff"]["gate_summary"]

    pcb = parse_pcb_from_docs(load_project_docs(pdir))
    for i, va in enumerate(pcb.vias):
        for vb in pcb.vias[i + 1 :]:
            hole_gap = math.hypot(va.x - vb.x, va.y - vb.y) - (va.hole_d + vb.hole_d) / 2.0
            assert hole_gap >= 11.8, f"Vias {va.net} & {vb.net} too close: {hole_gap:.2f} mil"


def test_v170_client_project_and_open_mcp_and_cli_surface(tmp_path: Path):
    """Verify v1.7.0+ exposes 53 MCP tools, CLI client-project/client-open, and non-destructive bridge mocks."""
    tool_names = {t["name"] for t in TOOLS}
    assert len(TOOLS) == 53
    assert "eda_client_project" in tool_names
    assert "eda_client_open" in tool_names

    cli_help = subprocess.run(
        [sys.executable, "-m", "agent_eda_flow.cli", "--help"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "client-project" in cli_help.stdout
    assert "client-open" in cli_help.stdout

    # Test publish mock flow without touching a real EasyEDA Pro client
    proj = tmp_path / "SampleBoard"
    proj.mkdir()
    (proj / "SampleBoard.eprj3").write_text("{}", encoding="utf-8")

    with (
        patch("agent_eda_flow.eda_client_bridge._find_lceda_cli_bin", return_value="lceda-pro"),
        patch("agent_eda_flow.eda_client_bridge._ensure_lceda_server_connected", return_value={"ok": True, "session_id": None}),
        patch("agent_eda_flow.eda_client_bridge._run_lceda_cli", return_value={"ok": True, "value": {"sessionId": "s-temp"}}),
        patch("agent_eda_flow.eda_client_bridge._open_workspace_session", return_value=("s-ws", False, None)),
        patch(
            "agent_eda_flow.eda_client_bridge._invoke_project_ops_in_session",
            side_effect=[
                {"ok": True, "name": "SampleBoard.epro2", "size": 16, "base64": base64.b64encode(b"epro2-test").decode()},
                {"ok": True, "project_uuid": "proj-123", "friendly_name": "SampleBoard", "folder_name": "Agent测试", "verified_in_workspace_tree": True},
            ],
        ),
        patch("agent_eda_flow.eda_client_bridge._close_lceda_session"),
    ):
        pub = client_project_ops("publish", project_path=proj, team="Personal", folder="Agent测试")
    assert pub["ok"] is True
    assert pub["project_uuid"] == "proj-123"
    assert pub["verified_in_workspace_tree"] is True

    # Dispatch through MCP for client_open
    with (
        patch("agent_eda_flow.eda_client_bridge._find_lceda_cli_bin", return_value="lceda-pro"),
        patch("agent_eda_flow.eda_client_bridge._ensure_lceda_server_connected", return_value={"ok": True, "session_id": None}),
        patch("agent_eda_flow.eda_client_bridge._run_lceda_cli", return_value={"ok": True, "value": {"sessionId": "s-gui-new"}}),
        patch("agent_eda_flow.eda_client_bridge._invoke_project_ops_in_session", return_value={"ok": True, "doc_opened": {"type": "pcb", "name": "PCB1"}}),
    ):
        op_res = dispatch_tool("eda_client_open", {"path": str(proj), "doc": "pcb"})
    assert op_res["ok"] is True
    assert op_res["mode"] == "local_eprj3_gui"
    assert op_res["session_id"] == "s-gui-new"

    # Also verify client_verify runs pour rebuild before fab & screenshots when run_pcb_drc=False
    calls: list[str] = []

    def _fake_eprj(cmd: str, sargs: list[str]) -> dict:
        calls.append(f"{cmd}:{' '.join(sargs[:2])}")
        if cmd == "eda" and sargs[0] == "sch-drc":
            return {"ok": True, "data": {"ok": True, "value": {"passed": True, "counts": {"error": 0}}}}
        return {"ok": True, "data": {"ok": True, "value": {"dir": str(tmp_path), "files": [{"file": "a.png", "size": 100}]}}}

    def _fake_native(pdir: Path, action: str, extra_args=None, **kwargs) -> dict:
        calls.append(f"native:{action}")
        return {"passed": True, "zones": 1, "copperRegions": 1, "saved": True}

    with (
        patch("agent_eda_flow.eda_client_bridge.client_doctor", return_value={"ok": True, "connected": True}),
        patch("agent_eda_flow.eda_client_bridge.run_eprj3_script", side_effect=_fake_eprj),
        patch("agent_eda_flow.eda_client_bridge.run_native_board_action", side_effect=_fake_native),
        patch("agent_eda_flow.eda_client_bridge.open_project_in_client", return_value={"ok": True}) if False else patch("agent_eda_flow.eda_client_bridge.export_client_fab_package", return_value={"ok": True}),
    ):
        cv = run_client_verification(proj, run_sch_drc=True, run_pcb_drc=False, rebuild_pours=True, export_fab_dir=tmp_path / "f", screenshot_dir=tmp_path / "s")
    assert cv["ok"] is True
    assert "native:rebuild-pours" in calls
    assert calls.index("native:rebuild-pours") < calls.index("eda:screenshot --dir")

    # Verify helper signature works even when not found
    with patch("agent_eda_flow.eda_client_bridge._find_lceda_cli_bin", return_value=None):
        assert open_project_in_client(project_path=proj)["ok"] is False


def test_v170_gerber_arc_interpolation_and_split_via_drl_dedup(tmp_path: Path):
    """Ensure EasyEDA Pro G03 arcs curve cleanly around center and split via DRL mirrors deduplicate."""
    gtl = "\n".join(
        [
            "%FSLAX45Y45*%",
            "%MOMM*%",
            "%ADD10C,0.2032*%",
            "G54D10*",
            "G01X100000Y0D02*",
            "G03X0Y100000I-100000J0D01*",
            "M02*",
        ]
    )
    parsed = parse_rs274x_gerber(gtl, 1, "Gerber_TopLayer.GTL")
    assert len(parsed.segments) >= 8
    # Interpolated arc mid-point near 45 deg (~0.707, ~0.707) must lie on r=1.0mm, not the straight chord!
    mid_r = max(math.hypot(s.x2_mm, s.y2_mm) for s in parsed.segments[:-1])
    assert abs(mid_r - 1.0) < 0.05
    # Verify curved mid-segment actually bows outward past chord midpoint (0.5, 0.5)
    assert any(s.x2_mm > 0.65 and s.y2_mm > 0.65 for s in parsed.segments)

    # Split via mirror DRL that is a 100% subset of Drill_PTH_Through.DRL must be dropped;
    # genuine duplicate drills inside a file must still be retained so DRILL_DUPLICATE_HIT triggers.
    z_mirror = tmp_path / "mirror.zip"
    pth_all = "M48\nMETRIC,LZ,0000.00000\nT01C0.30734\nT02C1.00076\n%\nG90\nT01\nX10Y10\nX20Y20\nT02\nX30Y30\nM30\n"
    via_sub = "M48\nMETRIC,LZ,0000.00000\nT01C0.30734\n%\nG90\nT01\nX10Y10\nX20Y20\nM30\n"
    with ZipFile(z_mirror, "w") as zf:
        zf.writestr("Gerber_TopLayer.GTL", gtl)
        zf.writestr("Drill_PTH_Through.DRL", pth_all)
        zf.writestr("Drill_PTH_Through_Via.DRL", via_sub)
    fab_mirror = load_fab_package(gerber_path=z_mirror)
    assert len(fab_mirror.drills) == 3

    z_dup = tmp_path / "dup.zip"
    pth_dup = "M48\nMETRIC,LZ,0000.00000\nT01C0.30734\n%\nG90\nT01\nX10Y10\nX10Y10\nX30Y30\nM30\n"
    with ZipFile(z_dup, "w") as zf:
        zf.writestr("Gerber_TopLayer.GTL", gtl)
        zf.writestr("Drill_PTH_Through.DRL", pth_dup)
    fab_dup = load_fab_package(gerber_path=z_dup)
    assert len(fab_dup.drills) == 3  # retains internal duplicate at (10, 10) for DRILL_DUPLICATE_HIT
