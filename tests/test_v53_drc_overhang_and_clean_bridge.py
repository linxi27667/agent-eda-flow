"""Regression tests for Track D (v5.3):
  1. Zero dirty `run-*.js` / `debug.log` in git repo (`cli.js` `scratchDir()` -> `os.tmpdir()`);
  2. Commercial flush/overhanging edge-connector mechanical-pad `D003` exemption (`drc.js`);
  3. Dense `> 32`-pin QFN auto-split & uniform multi-unit attribute sync (`sch_builder.py`);
  4. Narrow-pitch `SYS_LIB` power-flag (`G_SCH9`), pin-zone crossing (`G_SCH10`), and half-grid (`2.5 mil`) pin alignment (`sch_topology_layout.py`).
"""

from __future__ import annotations

import json
import math
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from agent_eda_flow import sch_builder, sch_topology_layout
from agent_eda_flow.eprj3_parser import load_project_docs
from agent_eda_flow.sch_engine import audit_schematic_canvas

REPO_ROOT = Path(__file__).resolve().parent.parent
CLI_JS = REPO_ROOT / "vendor" / "easyeda-eprj3" / "scripts" / "lib" / "cli.js"
DRC_JS = REPO_ROOT / "vendor" / "easyeda-eprj3" / "scripts" / "lib" / "drc.js"


def _run_node(js: str, *args: str) -> dict[str, Any]:
    proc = subprocess.run(
        ["node", "-e", js, *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"node failed ({proc.returncode}):\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    return json.loads(proc.stdout.strip())


def _epcb2_rec(rtype: str, rid: str, body: dict[str, Any] | None) -> str:
    head = json.dumps({"type": rtype, "ticket": 1, "id": rid}, separators=(",", ":"))
    if body is None:
        return f"{head}|||"
    return f"{head}||{json.dumps(body, separators=(',', ':'))}|"


def _write_synthetic_epcb2(
    path: Path,
    *,
    components: list[dict[str, Any]],
    extra_lines: list[str] | None = None,
    width: float = 1000.0,
    height: float = 1000.0,
) -> Path:
    """Create a minimal schema-valid `.epcb2` PCB document for deterministic `drc.js` unit testing."""
    lines: list[str] = [
        f'{{"type":"DOCHEAD"}}||{json.dumps({"docType": "PCB", "uuid": "pcb1"}, separators=(",", ":"))}|',
        _epcb2_rec("POUR", "po_gnd", {"netName": "GND", "layerId": 1}),
        _epcb2_rec("POLY", "ol1", {"polyType": "BOARD_OUTLINE", "path": ["R", 0, height, width, height]}),
    ]
    fp_docs: list[str] = []
    for idx, comp in enumerate(components, 1):
        cid = f"c{idx}"
        fp_id = f"fp{idx}"
        ref = comp["ref"]
        cx, cy = float(comp.get("x", 0.0)), float(comp.get("y", 0.0))
        lines.append(_epcb2_rec("COMPONENT", cid, {"layerId": comp.get("layer", 1), "x": cx, "y": cy, "angle": comp.get("angle", 0)}))
        lines.append(_epcb2_rec("ATTR", f"a_fp_{idx}", {"parentId": cid, "key": "Footprint", "value": fp_id}))
        lines.append(_epcb2_rec("ATTR", f"a_ref_{idx}", {"parentId": cid, "key": "Designator", "value": ref}))
        for p_idx, pad in enumerate(comp["pads"], 1):
            peid = f"e_{idx}_{p_idx}"
            if pad.get("net"):
                pn_id = json.dumps(["PAD_NET", cid, str(pad["num"]), peid], separators=(",", ":"))
                lines.append(_epcb2_rec("PAD_NET", pn_id, {"padNet": str(pad["net"])}))
        fp_docs.append(
            f'{{"type":"DOCHEAD"}}||{json.dumps({"docType": "FOOTPRINT", "uuid": fp_id}, separators=(",", ":"))}|'
        )
        if comp.get("bbox"):
            fp_docs.append(_epcb2_rec("PART", f"part_{idx}", {"BBOX": comp["bbox"]}))
        for p_idx, pad in enumerate(comp["pads"], 1):
            peid = f"e_{idx}_{p_idx}"
            fp_docs.append(
                _epcb2_rec(
                    "PAD",
                    peid,
                    {
                        "num": str(pad["num"]),
                        "elemId": peid,
                        "layerId": pad.get("layer", 1),
                        "centerX": float(pad["x"]),
                        "centerY": float(pad["y"]),
                        "hole": pad.get("hole"),
                        "defaultPad": {"padType": "RECT", "width": float(pad.get("w", 24)), "height": float(pad.get("h", 24)), "radius": 0},
                    },
                )
            )
    if extra_lines:
        lines.extend(extra_lines)
    lines.extend(fp_docs)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# 1. P2-4: Bridge scratchDir() resides in os.tmpdir(), never inside git repo
# ---------------------------------------------------------------------------


def test_v53_cli_scratch_dir_uses_os_tmpdir_not_repo() -> None:
    src = CLI_JS.read_text(encoding="utf-8")
    assert "path.join(__dirname, '..', '..', 'tmp'" not in src
    assert "path.join(os.tmpdir(), 'agent-eda-bridge')" in src

    res = _run_node(
        """
        const os = require('os');
        const path = require('path');
        const cli = require(process.argv[1]);
        const sdir = cli.scratchDir();
        console.log(JSON.stringify({
          scratchDir: path.resolve(sdir),
          tmpdir: path.resolve(os.tmpdir()),
          repoRoot: path.resolve(process.argv[2])
        }));
        """,
        str(CLI_JS),
        str(REPO_ROOT),
    )
    scratch = Path(res["scratchDir"]).resolve()
    os_tmp = Path(res["tmpdir"]).resolve()
    repo_root = Path(res["repoRoot"]).resolve()
    assert scratch.is_dir()
    assert scratch == os_tmp / "agent-eda-bridge"
    assert not str(scratch).lower().startswith(str(repo_root).lower()), f"scratchDir leaked into repo: {scratch}"
    assert Path(tempfile.gettempdir()).resolve() in [scratch, *scratch.parents]


# ---------------------------------------------------------------------------
# 2. P1-2: Commercial flush/overhanging edge-connector D003 exemption
# ---------------------------------------------------------------------------


def test_v53_drc_d003_exempts_edge_connector_mech_pads_and_keeps_real_violations(tmp_path: Path) -> None:
    proj_dir = tmp_path / "board_proj"
    proj_dir.mkdir(parents=True, exist_ok=True)
    pcb_path = proj_dir / "pcb" / "PCB1.epcb2"
    (proj_dir / "board-plan.json").write_text(json.dumps({"edge_overhang_allow": True}), encoding="utf-8")

    # Board 1000x1000:
    # - J1 straddles top edge y=1000 with mechanical THT GND/SHIELD/NC lugs crossing edge + inner USB_DP signal pad
    # - CN1 sits flush inside bottom edge y=0 (body y1=4) with GND shell lug G1 4 mil from edge + inner UART_TX pad
    # - Includes a tombstoned empty-body LINE record (`{"type":"LINE",...}|||`) that must NOT trigger NaN D003
    _write_synthetic_epcb2(
        pcb_path,
        components=[
            {
                "ref": "J1",
                "x": 500.0,
                "y": 960.0,
                "bbox": [-120, -100, 120, 55],  # y2 = 1015 straddles board top y=1000
                "pads": [
                    {"num": "1", "x": -20, "y": -60, "w": 14, "h": 40, "net": "USB_DP", "layer": 1},
                    {"num": "S1", "x": -100, "y": 42, "w": 40, "h": 40, "hole": 24, "net": "GND", "layer": 12},
                    {"num": "SH1", "x": 100, "y": 42, "w": 40, "h": 40, "hole": 24, "net": "SHIELD", "layer": 12},
                    {"num": "MH1", "x": 0, "y": 42, "w": 40, "h": 40, "hole": 24, "net": "", "layer": 12},
                ],
            },
            {
                "ref": "CN1",
                "x": 300.0,
                "y": 80.0,
                "bbox": [-90, -76, 90, 60],  # y1 = 4 (flush within 12 mil of y=0)
                "pads": [
                    {"num": "1", "x": 0, "y": 30, "w": 20, "h": 20, "net": "UART_TX", "layer": 1},
                    {"num": "G1", "x": -70, "y": -56, "w": 40, "h": 40, "hole": 24, "net": "GND", "layer": 12},
                ],
            },
        ],
        extra_lines=[
            _epcb2_rec("LINE", "tomb_line_1", None),
        ],
    )

    drc_clean = _run_node(
        "const drc = require(process.argv[1]); console.log(JSON.stringify(drc.runDrc(process.argv[2], { placedOnly: true })));",
        str(DRC_JS),
        str(pcb_path),
    )
    d003_errs = [f for f in drc_clean["findings"] if f["code"] == "D003" and f["level"] == "error"]
    d003_infos = [f for f in drc_clean["findings"] if f["code"] == "D003" and f["level"] == "info"]
    assert d003_errs == [], f"Expected 0 D003 errors on flush/straddling connector shield lugs: {d003_errs}"
    assert len(d003_infos) == 4, f"Expected 4 exempted mechanical/shield lug info records, got: {d003_infos}"
    assert all(f.get("exempt") is True for f in d003_infos)

    # Strict opt-out (`strictEdge: true`) MUST re-flag all 4 mechanical lugs as D003 errors (while still skipping tombstone)
    drc_strict = _run_node(
        "const drc = require(process.argv[1]); console.log(JSON.stringify(drc.runDrc(process.argv[2], { placedOnly: true, strictEdge: true })));",
        str(DRC_JS),
        str(pcb_path),
    )
    d003_strict_errs = [f for f in drc_strict["findings"] if f["code"] == "D003" and f["level"] == "error"]
    assert len(d003_strict_errs) == 4, d003_strict_errs

    # Now add 5 REAL violations that MUST STILL fail D003 Error even with edgeOverhangAllow=true:
    # (1) signal pad on edge connector J1, (2) power-rail pad on edge connector J1,
    # (3) non-connector IC U1 GND pad at board edge, (4) GND copper track near edge, (5) GND via near edge.
    bad_pcb = proj_dir / "pcb" / "PCB_bad.epcb2"
    _write_synthetic_epcb2(
        bad_pcb,
        components=[
            {
                "ref": "J1",
                "x": 500.0,
                "y": 960.0,
                "bbox": [-120, -100, 120, 55],
                "pads": [
                    {"num": "1", "x": -40, "y": 38, "w": 16, "h": 20, "net": "HDMI_TX0P", "layer": 1},
                    {"num": "2", "x": 40, "y": 38, "w": 16, "h": 20, "net": "VBUS_5V", "layer": 1},
                    {"num": "S1", "x": -100, "y": 42, "w": 40, "h": 40, "hole": 24, "net": "GND", "layer": 12},
                ],
            },
            {
                "ref": "U1",
                "x": 100.0,
                "y": 15.0,
                "bbox": [-30, -12, 30, 30],
                "pads": [
                    {"num": "1", "x": 0, "y": -5, "w": 16, "h": 16, "net": "GND", "layer": 1},
                ],
            },
        ],
        extra_lines=[
            _epcb2_rec("LINE", "tr_edge", {"netName": "GND", "layerId": 1, "startX": 200, "startY": 4, "endX": 400, "endY": 4, "width": 8}),
            _epcb2_rec("VIA", "via_edge", {"netName": "GND", "centerX": 700, "centerY": 8, "viaDiameter": 24, "holeDiameter": 12}),
        ],
    )
    drc_bad = _run_node(
        "const drc = require(process.argv[1]); console.log(JSON.stringify(drc.runDrc(process.argv[2], { placedOnly: true, edgeOverhangAllow: true })));",
        str(DRC_JS),
        str(bad_pcb),
    )
    bad_d003 = [f for f in drc_bad["findings"] if f["code"] == "D003" and f["level"] == "error"]
    msgs = [f["msg"] for f in bad_d003]
    assert any("J1.1" in m for m in msgs), f"Signal pad J1.1 must NOT be exempted: {msgs}"
    assert any("J1.2" in m for m in msgs), f"Power rail pad J1.2 must NOT be exempted: {msgs}"
    assert any("U1.1" in m for m in msgs), f"Non-connector U1.1 GND pad must NOT be exempted: {msgs}"
    assert any(m.startswith("track") for m in msgs), f"Off-edge track must NOT be exempted: {msgs}"
    assert any(m.startswith("via") for m in msgs), f"Off-edge via must NOT be exempted: {msgs}"
    assert not any("J1.S1" in m for m in msgs), f"Mechanical lug J1.S1 should be exempted: {msgs}"


def test_v531_drc_d014_synced_with_d003_edge_overhang_exemption(tmp_path: Path) -> None:
    """v5.3.1 BUG #3 regression: D014 exempts commercial overhanging edge connectors (<=180 mil, center/electrical pins on-board),
    while strictly flagging non-connectors, wildly off-board footprints, off-board electrical pins, and --strict-edge.
    """
    proj_dir = tmp_path / "d014_proj"
    proj_dir.mkdir(parents=True, exist_ok=True)
    (proj_dir / "d014_proj.eprj3").write_text(
        json.dumps(
            {
                "format": "folder",
                "name": "d014_proj",
                "profile": {"pcbs": {"pcb1": {"title": "PCB1", "uuid": "pcb1"}}},
            }
        ),
        encoding="utf-8",
    )
    (proj_dir / "board-plan.json").write_text(json.dumps({"edge_overhang_allow": True}), encoding="utf-8")
    pcb_ok = proj_dir / "pcb" / "PCB1.epcb2"

    # 1000x1000 board with 6 overhanging commercial edge connectors (<= 180 mil, centers & electrical pins on-board)
    _write_synthetic_epcb2(
        pcb_ok,
        components=[
            {
                "ref": "J11",  # USB-C north overhang 15 mil
                "x": 500.0,
                "y": 950.0,
                "bbox": [-120, -100, 120, 65],  # y2 = 1015
                "pads": [
                    {"num": "A6", "x": -10, "y": -60, "w": 12, "h": 30, "net": "USB_DP", "layer": 1},
                    {"num": "S1", "x": -100, "y": 40, "w": 30, "h": 30, "hole": 16, "net": "GND", "layer": 12},
                ],
            },
            {
                "ref": "J16",  # FAN east overhang 10 mil
                "x": 920.0,
                "y": 500.0,
                "bbox": [-80, -80, 90, 80],  # x2 = 1010
                "pads": [
                    {"num": "1", "x": -50, "y": -20, "w": 20, "h": 20, "net": "VCC5V", "layer": 1},
                    {"num": "2", "x": -50, "y": 20, "w": 20, "h": 20, "net": "FAN_PWM", "layer": 1},
                    {"num": "3", "x": 65, "y": -50, "w": 24, "h": 24, "net": "GND", "layer": 1},
                ],
            },
            {
                "ref": "CN2",  # South overhang 120 mil (<= 180 mil)
                "x": 500.0,
                "y": 60.0,
                "bbox": [-80, -180, 80, 100],  # y1 = -120, center y=20 (inside!)
                "pads": [
                    {"num": "1", "x": 0, "y": 50, "w": 20, "h": 20, "net": "SIG_A", "layer": 1},
                ],
            },
            {
                "ref": "SW1",  # Side tactile switch west overhang 30 mil
                "x": 50.0,
                "y": 500.0,
                "bbox": [-80, -40, 60, 40],  # x1 = -30, center x=40 (inside!)
                "pads": [
                    {"num": "1", "x": 30, "y": -15, "w": 16, "h": 16, "net": "KEY_RST", "layer": 1},
                    {"num": "2", "x": 30, "y": 15, "w": 16, "h": 16, "net": "GND", "layer": 1},
                ],
            },
            {
                "ref": "CON1",  # North overhang 40 mil
                "x": 200.0,
                "y": 940.0,
                "bbox": [-50, -60, 50, 100],  # y2 = 1040, center y=960 (inside!)
                "pads": [
                    {"num": "1", "x": 0, "y": -20, "w": 18, "h": 18, "net": "SIG_B", "layer": 1},
                ],
            },
            {
                "ref": "P1",  # East overhang 25 mil
                "x": 930.0,
                "y": 250.0,
                "bbox": [-60, -40, 95, 40],  # x2 = 1025, center x=947.5 (inside!)
                "pads": [
                    {"num": "1", "x": -30, "y": 0, "w": 18, "h": 18, "net": "SIG_C", "layer": 1},
                ],
            },
        ],
    )

    # 1) Default mode: 0 D003 errors, 0 D014 errors, 6 D014 info exemptions, 100/100 score!
    drc_ok = _run_node(
        "const drc = require(process.argv[1]); console.log(JSON.stringify(drc.runDrc(process.argv[2], { placedOnly: true })));",
        str(DRC_JS),
        str(pcb_ok),
    )
    assert [f for f in drc_ok["findings"] if f["code"] == "D003" and f["level"] == "error"] == []
    assert [f for f in drc_ok["findings"] if f["code"] == "D014" and f["level"] == "error"] == []
    d014_infos = [f for f in drc_ok["findings"] if f["code"] == "D014" and f["level"] == "info"]
    assert sorted(f["ref"] for f in d014_infos) == ["CN2", "CON1", "J11", "J16", "P1", "SW1"]
    assert all(f.get("exempt") is True for f in d014_infos)
    assert drc_ok["errors"] == 0 and drc_ok["score"] == 100

    # 2) Strict mode (`--strict-edge` via CLI script AND `strictEdge: true` API): all 6 connectors re-flagged as D014 errors!
    drc_strict = _run_node(
        "const drc = require(process.argv[1]); console.log(JSON.stringify(drc.runDrc(process.argv[2], { placedOnly: true, strictEdge: true })));",
        str(DRC_JS),
        str(pcb_ok),
    )
    d014_strict_errs = [f for f in drc_strict["findings"] if f["code"] == "D014" and f["level"] == "error"]
    assert sorted(f["ref"] for f in d014_strict_errs) == ["CN2", "CON1", "J11", "J16", "P1", "SW1"]
    assert drc_strict["score"] < 100

    drc_cli_script = REPO_ROOT / "vendor" / "easyeda-eprj3" / "scripts" / "drc.js"
    proc_cli_ok = subprocess.run(
        ["node", str(drc_cli_script), "--dir", str(proj_dir), "--placed-only", "--json"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_cli_ok.returncode == 0, proc_cli_ok.stderr
    cli_ok_json = json.loads(proc_cli_ok.stdout)
    assert cli_ok_json["errors"] == 0 and cli_ok_json["score"] == 100

    proc_cli_strict = subprocess.run(
        ["node", str(drc_cli_script), "--dir", str(proj_dir), "--placed-only", "--strict-edge", "--json"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_cli_strict.returncode == 1, proc_cli_strict.stderr
    cli_strict_json = json.loads(proc_cli_strict.stdout)
    assert sorted(f["ref"] for f in cli_strict_json["findings"] if f["code"] == "D014" and f["level"] == "error") == [
        "CN2", "CON1", "J11", "J16", "P1", "SW1",
    ]

    # 3) Violations that MUST STILL strictly error D014 even with edgeOverhangAllow=true:
    #    - Non-connectors U1/R1/C1/L1/D1/Q1 overhanging by even 5 mil;
    #    - Wildly overhanging connector J99 (> 180 mil);
    #    - Completely detached off-board connector J98;
    #    - Reversed edge connector J97 whose electrical signal pin hangs off-board.
    pcb_bad = proj_dir / "pcb" / "PCB_d014_bad.epcb2"
    _write_synthetic_epcb2(
        pcb_bad,
        components=[
            {"ref": "U1", "x": 150, "y": 985, "bbox": [-25, -25, 25, 20], "pads": [{"num": "1", "x": 0, "y": -15, "w": 12, "h": 12, "net": "GND"}]},
            {"ref": "R1", "x": 250, "y": 985, "bbox": [-20, -15, 20, 20], "pads": [{"num": "1", "x": 0, "y": -10, "w": 12, "h": 12, "net": "GND"}]},
            {"ref": "C1", "x": 350, "y": 985, "bbox": [-20, -15, 20, 20], "pads": [{"num": "1", "x": 0, "y": -10, "w": 12, "h": 12, "net": "GND"}]},
            {"ref": "L1", "x": 450, "y": 985, "bbox": [-20, -15, 20, 20], "pads": [{"num": "1", "x": 0, "y": -10, "w": 12, "h": 12, "net": "GND"}]},
            {"ref": "D1", "x": 550, "y": 985, "bbox": [-20, -15, 20, 20], "pads": [{"num": "1", "x": 0, "y": -10, "w": 12, "h": 12, "net": "GND"}]},
            {"ref": "Q1", "x": 650, "y": 985, "bbox": [-20, -15, 20, 20], "pads": [{"num": "1", "x": 0, "y": -10, "w": 12, "h": 12, "net": "GND"}]},
            {
                "ref": "J99",  # Overhangs north by 220 mil > 180 mil limit!
                "x": 800,
                "y": 960,
                "bbox": [-50, -240, 50, 260],  # y2 = 1220 (overhang = 220 mil)
                "pads": [{"num": "1", "x": 0, "y": -40, "w": 18, "h": 18, "net": "SIG_X"}],
            },
            {
                "ref": "J98",  # Completely detached outside board!
                "x": 1200,
                "y": 500,
                "bbox": [-50, -50, 50, 50],
                "pads": [{"num": "1", "x": 0, "y": 0, "w": 18, "h": 18, "net": "SIG_Y"}],
            },
            {
                "ref": "J97",  # Overhang 30 mil, but electrical signal pad sits OUTSIDE board (y=1015)!
                "x": 500,
                "y": 950,
                "bbox": [-50, -80, 50, 80],  # y2 = 1030
                "pads": [{"num": "1", "x": 0, "y": 65, "w": 16, "h": 16, "net": "SIG_TX"}],
            },
        ],
    )
    drc_bad = _run_node(
        "const drc = require(process.argv[1]); console.log(JSON.stringify(drc.runDrc(process.argv[2], { placedOnly: true, edgeOverhangAllow: true })));",
        str(DRC_JS),
        str(pcb_bad),
    )
    bad_d014_refs = sorted(f["ref"] for f in drc_bad["findings"] if f["code"] == "D014" and f["level"] == "error")
    assert bad_d014_refs == ["C1", "D1", "J97", "J98", "J99", "L1", "Q1", "R1", "U1"], bad_d014_refs


# ---------------------------------------------------------------------------
# 3. P1-6 & P2-2: Dense 41-pin QFN auto-split + <=32-pin untouched + multi-unit ATTR sync
# ---------------------------------------------------------------------------


def _make_41pin_qfn_part(ref: str = "U16", mpn: str = "RTL8211FI-CG", lcsc: str = "C717681") -> dict[str, Any]:
    pin_defs: dict[str, str] = {}
    pins: dict[str, str] = {}
    pads: list[list[Any]] = []
    # 11 power/GND pins (pins 1..11)
    pwr_names = [
        ("VDD3V3_1", "VDD3V3"),
        ("VDD3V3_2", "VDD3V3"),
        ("AVDD33_1", "AVDD33"),
        ("AVDD33_2", "AVDD33"),
        ("VDD1V0_1", "VDD1V0"),
        ("VDD1V0_2", "VDD1V0"),
        ("VDD1V0_3", "VDD1V0"),
        ("VSS_1", "GND"),
        ("VSS_2", "GND"),
        ("VSS_3", "GND"),
        ("EP", "GND"),
    ]
    for idx, (pname, net) in enumerate(pwr_names, 1):
        pin_defs[str(idx)] = pname
        pins[str(idx)] = net
    # 6 clock/config/MDIO pins (pins 12..17)
    ctrl_names = ["XTAL_IN", "XTAL_OUT", "PHYRST_N", "MDC", "MDIO", "CLKOUT_125M"]
    for offset, cname in enumerate(ctrl_names):
        pno = str(12 + offset)
        pin_defs[pno] = cname
        pins[pno] = f"ETH_{cname}"
    # 24 high-speed / RGMII / MDI IO pins (pins 18..41)
    for offset in range(24):
        pno = str(18 + offset)
        pin_defs[pno] = f"RGMII_D{offset:02d}"
        pins[pno] = f"ETH_RGMII_D{offset:02d}"
    for i in range(1, 42):
        pads.append([i, ((i - 1) % 10) * 20.0 - 90.0, ((i - 1) // 10) * 20.0 - 40.0, 10.0, 18.0])
    return {
        "id": ref,
        "mpn": mpn,
        "lcsc": lcsc,
        "manufacturer": "Realtek",
        "value": mpn,
        "sheet": 1,
        "block": "Gigabit_PHY",
        "pin_defs": pin_defs,
        "footprint": {"name": "QFN-40_L5.0-W5.0-P0.40-EP", "designator": "U", "pads": pads, "outline": [-110, -110, 110, 110]},
        "pins": pins,
    }


def _make_32pin_qfn_part(ref: str = "U2") -> dict[str, Any]:
    pin_defs = {str(i): ("VDD3V3" if i <= 4 else ("GND" if i <= 8 else f"IO_{i}")) for i in range(1, 33)}
    pins = {str(i): ("VDD3V3" if i <= 4 else ("GND" if i <= 8 else f"SIG_{i}")) for i in range(1, 33)}
    pads = [[i, ((i - 1) % 8) * 20.0 - 70.0, ((i - 1) // 8) * 20.0 - 30.0, 10.0, 18.0] for i in range(1, 33)]
    return {
        "id": ref,
        "mpn": "QFN32_SMALL",
        "lcsc": "C112233",
        "manufacturer": "AcmeSemi",
        "value": "QFN32_SMALL",
        "sheet": 1,
        "block": "Small_IC",
        "pin_defs": pin_defs,
        "footprint": {"name": "QFN-32_L5.0-W5.0-P0.50", "designator": "U", "pads": pads, "outline": [-90, -90, 90, 90]},
        "pins": pins,
    }


def test_v53_auto_split_41pin_qfn_preserves_32pin_and_syncs_multi_unit_attrs(tmp_path: Path) -> None:
    u16 = _make_41pin_qfn_part()
    u2 = _make_32pin_qfn_part()
    spec = {
        "board_name": "v53_dense_qfn_autosplit",
        "preset": "carbon-a3",
        "sheets": ["01_PHY_And_SmallIC"],
        "blocks": [
            {"title": "Gigabit_PHY", "sheet": 1, "parts": ["U16", "C1", "C2", "C3"], "decompose": False},
            {"title": "Small_IC", "sheet": 1, "parts": ["U2"], "decompose": False},
        ],
        "parts": [
            u16,
            u2,
            {"id": "C1", "value": "100nF", "footprint": "0402", "pins": {"1": "VDD3V3", "2": "GND"}},
            {"id": "C2", "value": "100nF", "footprint": "0402", "pins": {"1": "AVDD33", "2": "GND"}},
            {"id": "C3", "value": "100nF", "footprint": "0402", "pins": {"1": "VDD1V0", "2": "GND"}},
        ],
    }

    out_dir = tmp_path / "proj_qfn41"
    res = sch_builder.build_schematic_from_spec(spec, out_dir, use_client_lib=False, auto_hydrate=False)
    assert res["structural_ok"] is True, res
    assert res["eprj3_validate_ok"] is True, res
    assert res["eprj3_erc_ok"] is True, res

    mu_map = res["topology_metrics"]["multi_unit_ics"]
    assert "U16" in mu_map, f"41-pin QFN U16 must be auto-split (>32 pins): {mu_map}"
    assert len(mu_map["U16"]) >= 2, mu_map["U16"]
    assert "U2" not in mu_map, f"32-pin IC U2 must remain single-unit (<=32 pins): {mu_map}"

    # Verify canvas audit reports 0 flag collisions
    canvas = audit_schematic_canvas(out_dir, require_offsheet_panel=True)
    assert canvas["summary"]["total_flag_collisions"] == 0, canvas

    # Verify ALL U16 sub-units in .esch2 AND embedded DEVICE META carry identical BOM attributes (zero ATTRMATCHCODE)
    docs = load_project_docs(out_dir)
    u16_unit_attrs: list[dict[str, str]] = []
    u16_dev_uuids: set[str] = set()
    for doc in docs:
        if doc.doc_type != "SCH_PAGE":
            continue
        by_parent: dict[str, dict[str, str]] = {}
        for _, rtype, body in doc.records.values():
            if rtype == "ATTR" and body.get("parentId"):
                by_parent.setdefault(str(body["parentId"]), {})[str(body.get("key") or "")] = str(body.get("value") or "")
        for _pid, amap in by_parent.items():
            des = amap.get("Designator", "")
            if des == "U16" or des.startswith("U16."):
                u16_unit_attrs.append(amap)
                if amap.get("Device"):
                    u16_dev_uuids.add(amap["Device"])
    assert len(u16_unit_attrs) == len(mu_map["U16"]), f"Expected {len(mu_map['U16'])} U16 unit instances, got {len(u16_unit_attrs)}"
    for amap in u16_unit_attrs:
        assert amap.get("Manufacturer Part") == "RTL8211FI-CG", amap
        assert amap.get("Supplier Part") == "C717681", amap
        assert amap.get("Manufacturer") == "Realtek", amap
        assert amap.get("Value") == "RTL8211FI-CG", amap

    dev_metas = [
        body.get("attributes") or {}
        for doc in docs
        if doc.doc_type == "DEVICE" and doc.uuid in u16_dev_uuids
        for _, rtype, body in doc.records.values()
        if rtype == "META"
    ]
    assert dev_metas, "Expected embedded DEVICE META docs for U16"
    for da in dev_metas:
        assert da.get("Manufacturer Part") == "RTL8211FI-CG"
        assert da.get("Supplier Part") == "C717681"
        assert da.get("Manufacturer") == "Realtek"

    # Also verify live-mode resolve_multi_unit_splits splits 41-pin IC (>32) and leaves 32-pin IC intact
    live_parts = [
        {"id": "U16", "ic": "RTL8211FI-CG", "lcsc": "C717681", "mpn": "RTL8211FI-CG", "value": "RTL8211FI-CG", "pins": u16["pins"]},
        {"id": "U2", "ic": "QFN32_SMALL", "lcsc": "C112233", "mpn": "QFN32_SMALL", "value": "QFN32_SMALL", "pins": u2["pins"]},
    ]
    raw_meta = {"U16": {**u16, "ref_prefix": "U"}, "U2": {**u2, "ref_prefix": "U"}}
    live_out, _live_blks, live_mu = sch_builder.resolve_multi_unit_splits(
        live_parts,
        [{"title": "Mixed", "sheet": 1, "parts": ["U16", "U2"]}],
        use_client_lib=True,
        auto_multi_unit=True,
        auto_hydrate=False,
        raw_parts_by_id=raw_meta,
    )
    assert "U16" in live_mu and "U2" not in live_mu
    u16_live_units = next(p["units"] for p in live_out if p["id"] == "U16")
    assert all(len(u["pins"]) <= 24 for u in u16_live_units), [len(u["pins"]) for u in u16_live_units]
    assert sum(len(u["pins"]) for u in u16_live_units) == 41


def test_v53_sync_multi_unit_attributes_repairs_divergent_subunits(tmp_path: Path) -> None:
    def _rec(h: dict[str, Any], b: dict[str, Any]) -> str:
        return json.dumps(h, separators=(",", ":")) + "||" + json.dumps(b, ensure_ascii=False, separators=(",", ":")) + "|"

    esch = tmp_path / "sch" / "S1" / "P1.esch2"
    esch.parent.mkdir(parents=True)
    lines = [
        _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "DEVICE", "uuid": "dev_u6"}),
        _rec(
            {"type": "META", "ticket": 2, "id": "META"},
            {"title": "RK806-2", "attributes": {"Manufacturer Part": "RK806-2", "Supplier Part": "C6054592"}},
        ),
        _rec({"type": "DOCHEAD", "ticket": 3}, {"docType": "SCH_PAGE", "uuid": "pg1"}),
        _rec({"type": "COMPONENT", "ticket": 4, "id": "c_u6_1"}, {"deviceUuid": "dev_u6"}),
        _rec({"type": "ATTR", "ticket": 5, "id": "a1"}, {"parentId": "c_u6_1", "key": "Designator", "value": "U6.1"}),
        _rec({"type": "ATTR", "ticket": 6, "id": "a2"}, {"parentId": "c_u6_1", "key": "Manufacturer Part", "value": "RK806-2"}),
        _rec({"type": "ATTR", "ticket": 7, "id": "a3"}, {"parentId": "c_u6_1", "key": "Supplier Part", "value": "C6054592"}),
        _rec({"type": "COMPONENT", "ticket": 8, "id": "c_u6_2"}, {"deviceUuid": "dev_u6"}),
        _rec({"type": "ATTR", "ticket": 9, "id": "a4"}, {"parentId": "c_u6_2", "key": "Designator", "value": "U6.2"}),
        # Divergent/missing Manufacturer Part & Supplier Part on unit .2!
        _rec({"type": "ATTR", "ticket": 10, "id": "a5"}, {"parentId": "c_u6_2", "key": "Manufacturer Part", "value": "RK806-OLD"}),
    ]
    esch.write_text("\n".join(lines) + "\n", encoding="utf-8")

    changed = sch_builder._sync_multi_unit_attributes_in_eprj3(
        tmp_path,
        {
            "U6": {
                "mpn": "RK806-2",
                "lcsc": "C6054592",
                "supplier": "LCSC",
                "manufacturer": "Rockchip",
                "value": "RK806-2",
            }
        },
        {"U6"},
        is_live_client_lib=True,
    )
    assert changed >= 4

    by_comp: dict[str, dict[str, Any]] = {}
    dev_attrs: dict[str, Any] = {}
    cur_doc = ""
    for ln in esch.read_text(encoding="utf-8").splitlines():
        h = json.loads(ln.split("||", 1)[0])
        b = json.loads(ln.split("||", 1)[1].rstrip("|"))
        if h["type"] == "DOCHEAD":
            cur_doc = b["docType"]
        elif cur_doc == "DEVICE" and h["type"] == "META":
            dev_attrs = b["attributes"]
        elif cur_doc == "SCH_PAGE" and h["type"] == "ATTR":
            by_comp.setdefault(b["parentId"], {})[b["key"]] = b["value"]

    for cid in ("c_u6_1", "c_u6_2"):
        assert by_comp[cid]["Manufacturer Part"] == "RK806-2"
        assert by_comp[cid]["Supplier Part"] == "C6054592"
        assert by_comp[cid]["Manufacturer"] == "Rockchip"
        assert "Value" not in by_comp[cid], "Live-split sync must not inject conflicting Value override"
    assert dev_attrs["Manufacturer"] == "Rockchip"
    assert dev_attrs["Supplier Part"] == "C6054592"


# ---------------------------------------------------------------------------
# 4. P1-6 & P2-2: Dense narrow-pitch flags (G_SCH9), pin-zone crossings (G_SCH10)
#    & half-grid 2.5 mil SYS_LIB pin alignment (NETOBJECTONGRID = 0)
# ---------------------------------------------------------------------------


def test_v53_dense_qfn_zero_flag_collisions_and_zero_pin_zone_crossings() -> None:
    # 16-pin 4-sided narrow-pitch QFN (10-mil pitch on all 4 edges, mixed rails sandwiched between signals)
    pins_qfn = [
        # Left edge (x=300, dir=(-1,0))
        {"num": "1", "name": "VIN", "net": "VIN_12V", "sheetAt": [300.0, 420.0], "rotation": 0},
        {"num": "2", "name": "EN", "net": "BUCK_EN", "sheetAt": [300.0, 410.0], "rotation": 0},
        {"num": "3", "name": "PGND", "net": "GND", "sheetAt": [300.0, 400.0], "rotation": 0},
        {"num": "4", "name": "VCC", "net": "VCC_3V3", "sheetAt": [300.0, 390.0], "rotation": 0},
        # Right edge (x=380, dir=(1,0))
        {"num": "5", "name": "SW", "net": "BUCK_SW", "sheetAt": [380.0, 420.0], "rotation": 180},
        {"num": "6", "name": "BST", "net": "BUCK_BST", "sheetAt": [380.0, 410.0], "rotation": 180},
        {"num": "7", "name": "FB", "net": "BUCK_FB", "sheetAt": [380.0, 400.0], "rotation": 180},
        {"num": "8", "name": "PG", "net": "BUCK_PG", "sheetAt": [380.0, 390.0], "rotation": 180},
        # Top edge (y=450, dir=(0,1))
        {"num": "9", "name": "SYNC", "net": "BUCK_SYNC", "sheetAt": [325.0, 450.0], "rotation": 270},
        {"num": "10", "name": "MODE", "net": "BUCK_MODE", "sheetAt": [335.0, 450.0], "rotation": 270},
        {"num": "11", "name": "AVDD", "net": "VCC_5V", "sheetAt": [345.0, 450.0], "rotation": 270},
        # Bottom edge (y=360, dir=(0,-1))
        {"num": "12", "name": "AGND", "net": "GND", "sheetAt": [325.0, 360.0], "rotation": 90},
        {"num": "13", "name": "SS", "net": "BUCK_SS", "sheetAt": [335.0, 360.0], "rotation": 90},
        {"num": "14", "name": "COMP", "net": "BUCK_COMP", "sheetAt": [345.0, 360.0], "rotation": 90},
    ]
    geom_parts = [
        {
            "ref": "U10",
            "sheet": 1,
            "place": [340.0, 405.0, 0],
            "bbox": {"x1": -40.0, "y1": -45.0, "x2": 40.0, "y2": 45.0},
            "pins": pins_qfn,
        }
    ]
    blocks = [{"title": "Dense_Buck_QFN", "sheet": 1, "parts": ["U10"]}]
    powers = {"VIN_12V": "up", "VCC_5V": "up", "VCC_3V3": "up", "GND": "down"}

    wires, flags, ports, _frames, _meta = sch_topology_layout.route_datasheet_schematic_wires(
        geom_parts,
        blocks,
        powers,
        is_power_up_fn=sch_builder._is_power_up_net,
        is_gnd_down_fn=sch_builder._is_gnd_down_net,
        link_all_islands=True,
        compact_frames=True,
    )

    assert len(flags) >= 4
    assert len(ports) >= 8

    # 1. Zero G_SCH9 flag-vs-flag piling (< 15 mil)
    for i in range(len(flags)):
        for j in range(i + 1, len(flags)):
            fa, fb = flags[i], flags[j]
            assert math.hypot(fa["at"][0] - fb["at"][0], fa["at"][1] - fb["at"][1]) >= 15.0, f"Flag piling: {fa} vs {fb}"

    # 2. Zero G_SCH9 flag-vs-foreign-wire collisions and flag-vs-body collisions
    u10_body = (300.0, 360.0, 380.0, 450.0)
    segs = [
        (w["net"], tuple(a), tuple(b))
        for w in wires
        for a, b in zip(w["points"], w["points"][1:], strict=False)
    ]
    for fl in flags:
        fx, fy = fl["at"]
        fbox = (fx - 10.0, fy - 18.0, fx + 10.0, fy) if fl["kind"] == "down" else (fx - 8.0, fy, fx + 8.0, fy + 14.0)
        assert not (
            min(fbox[2], u10_body[2] - 2.0) > max(fbox[0], u10_body[0] + 2.0) + 1.0
            and min(fbox[3], u10_body[3] - 2.0) > max(fbox[1], u10_body[1] + 2.0) + 1.0
        ), f"Flag {fl} overlaps U10 body"
        for _snet, a, b in segs:
            if math.hypot(a[0] - fx, a[1] - fy) <= 1.5 or math.hypot(b[0] - fx, b[1] - fy) <= 1.5:
                continue
            assert not sch_topology_layout._seg_intersects_rect(a[0], a[1], b[0], b[1], fbox, margin=0.5), (
                f"G_SCH9 flag {fl} hit by wire {a}->{b}"
            )

    # 3. Zero G_SCH10 pin-zone wire crossings inside [bbox - 45, bbox + 45]
    pz = (u10_body[0] - 45.0, u10_body[1] - 45.0, u10_body[2] + 45.0, u10_body[3] + 45.0)
    for i in range(len(segs)):
        na, a1, a2 = segs[i]
        for j in range(i + 1, len(segs)):
            nb, b1, b2 = segs[j]
            if na == nb:
                continue
            if sch_topology_layout._segs_properly_cross(a1, a2, b1, b2):
                # Compute crossing coordinate
                vx = a1[0] if abs(a1[0] - a2[0]) < 0.05 else b1[0]
                hy = b1[1] if abs(a1[0] - a2[0]) < 0.05 else a1[1]
                assert not (pz[0] <= vx <= pz[2] and pz[1] <= hy <= pz[3]), (
                    f"G_SCH10 pin-zone crossing at ({vx},{hy}) between {na} and {nb}"
                )


def test_v53_half_grid_2p5mil_syslib_pins_align_onto_5mil_grid() -> None:
    # Native SYS_LIB inductor/IC pins sitting on 2.5-mil half-grid coordinates (e.g., SWPA3015 / U13)
    pin_tips = {
        (187.5, 300.0),
        (212.5, 300.0),
        (300.0, 302.5),
        (362.5, 302.5),
        (332.5, 342.5),
    }
    geom_parts = [
        {
            "ref": "L1",
            "sheet": 1,
            "place": [200.0, 300.0, 0],
            "bbox": {"x1": -12.5, "y1": -7.5, "x2": 12.5, "y2": 7.5},
            "pins": [
                {"num": "1", "name": "1", "net": "LX_0V95_ETH", "sheetAt": [187.5, 300.0], "rotation": 0},
                {"num": "2", "name": "2", "net": "VDD_0V95_ETH", "sheetAt": [212.5, 300.0], "rotation": 180},
            ],
        },
        {
            "ref": "U13",
            "sheet": 1,
            "place": [330.0, 310.0, 0],
            "bbox": {"x1": -30.0, "y1": -20.0, "x2": 32.5, "y2": 32.5},
            "pins": [
                {"num": "1", "name": "SW", "net": "LX_0V95_ETH", "sheetAt": [300.0, 302.5], "rotation": 0},
                {"num": "2", "name": "FB", "net": "ETH_FB_0V95", "sheetAt": [362.5, 302.5], "rotation": 180},
                {"num": "3", "name": "VIN", "net": "VCC_5V", "sheetAt": [332.5, 342.5], "rotation": 270},
            ],
        },
    ]
    blocks = [{"title": "HalfGrid_Buck", "sheet": 1, "parts": ["L1", "U13"]}]
    powers = {"VDD_0V95_ETH": "up", "VCC_5V": "up", "GND": "down"}

    wires, flags, ports, _frames, _meta = sch_topology_layout.route_datasheet_schematic_wires(
        geom_parts,
        blocks,
        powers,
        is_power_up_fn=sch_builder._is_power_up_net,
        is_gnd_down_fn=sch_builder._is_gnd_down_net,
        link_all_islands=True,
        compact_frames=True,
    )

    # 1. Exact pin-tip contact on every half-grid pin (0 floating pins)
    wire_endpoints = {
        (round(float(pt[0]), 3), round(float(pt[1]), 3))
        for w in wires
        for pt in w["points"]
    }
    for tip in pin_tips:
        assert tip in wire_endpoints, f"Half-grid pin tip {tip} lost exact wire vertex contact"

    # 2. All flags and ports sit strictly on the 5-unit schematic grid (0 NETOBJECTONGRID)
    for fl in flags:
        fx, fy = fl["at"]
        assert abs(fx % 5.0) < 0.05 and abs(fy % 5.0) < 0.05, f"Off-5-grid flag: {fl}"
    for pt in ports:
        px, py = pt["at"]
        assert abs(px % 5.0) < 0.05 and abs(py % 5.0) < 0.05, f"Off-5-grid port: {pt}"

    # 3. group_schematic_conductors preserves 5-unit grid when splitting a 30-mil labeled wire (never 279/291!)
    grouped = sch_topology_layout.group_schematic_conductors(
        [{"sheet": 1, "net": "LX_0V95_ETH", "points": [[270.0, 320.0], [300.0, 320.0]]}],
        labeled_nets={"LX_0V95_ETH"},
    )
    assert len(grouped) == 1 and grouped[0]["label"] is True
    for seg in grouped[0]["segments"]:
        for vx, vy in seg:
            assert abs(vx % 5.0) < 0.05 and abs(vy % 5.0) < 0.05, f"Off-5-grid conductor split vertex: {(vx, vy)}"
