"""Exercise the source-backed path on clean two- and four-layer PCB projects."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from agent_eda_flow.board_plan import load_board_plan, verify_board_plan
from agent_eda_flow.eprj3_bridge import run_eprj3_script
from agent_eda_flow.eprj3_parser import (
    PcbVia,
    load_project_docs,
    parse_container_text,
    parse_pcb_from_docs,
)
from agent_eda_flow.pcb_writer import PcbPatch, apply_patch_to_container_text

ROOT = Path(__file__).resolve().parents[1]
PLANS = ROOT / "examples" / "board-plan"


def test_board_plan_examples_route_and_preserve_the_input(tmp_path: Path):
    source_pcb = ROOT / "examples/case1-555-typec-breath-led/board_eprj3/pcb/PCB1.epcb2"
    original = source_pcb.read_bytes()
    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/run_board_plan_examples.py"),
            "--out-dir",
            str(tmp_path / "examples"),
        ],
        check=True,
        capture_output=True,
        encoding="utf-8",
    )
    summary = json.loads(proc.stdout)
    assert source_pcb.read_bytes() == original
    assert {name: item["connections"] for name, item in summary.items()} == {
        "555": 18,
        "analog-sense": 7,
        "mcu-oscillator": 22,
    }
    for item in summary.values():
        assert item["passed"] and item["drc_score"] == 100 and 1 <= item["attempts"] <= 4
        report = json.loads(Path(item["report"]).read_text(encoding="utf-8"))
        assert report["signoff"]["outline_and_pad_nets_preserved"]
        assert report["signoff"]["board_plan"]["passed"]
        assert report["signoff"]["eprj3_gates"]["drc"]["mode"] == "routed"
        assert report["signoff"]["eprj3_gates"]["netcheck"]["match"]
        assert not report["signoff"]["eprj3_gates"]["drc"]["skipped"]
        assert report["signoff"]["pending_evidence"]
        assert all(Path(path).is_file() for path in report["artifacts"].values())
        assert Path(report["routing"]["written_path"]).is_file()

    mcu = json.loads(Path(summary["mcu-oscillator"]["report"]).read_text(encoding="utf-8"))
    checks = mcu["signoff"]["board_plan"]["checks"]
    assert {
        c["item"] for c in checks if c["rule"] == "net_layers" and c["actual_layers"] == [1]
    } == {
        "MCU_HSE_IN",
        "MCU_HSE_OUT",
    }


def test_board_plan_mcp_returns_failed_constraints_and_protects_output(tmp_path: Path):
    source = tmp_path / "source"
    build = run_eprj3_script(
        "build", ["--design", str(PLANS / "analog-sense-design.json"), "--dir", str(source)]
    )
    assert build["ok"], build
    original = (source / "pcb" / "PCB1.epcb2").read_bytes()
    plan_file = tmp_path / "plan.json"
    plan = json.loads((PLANS / "analog-sense-plan.json").read_text(encoding="utf-8"))
    plan["proximity"][0]["max_distance_mil"] = 1
    plan_file.write_text(json.dumps(plan), encoding="utf-8")
    destination = tmp_path / "routed"
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "eda_auto_layout",
            "arguments": {
                "allow_legacy_auto": True,
                "project_path": str(source),
                "out_path": str(destination),
                "board_plan_path": str(plan_file),
            },
        },
    }
    proc = subprocess.run(
        [sys.executable, "-m", "agent_eda_flow.cli", "mcp"],
        input=json.dumps(request) + "\n" + json.dumps({**request, "id": 2}) + "\n",
        check=True,
        capture_output=True,
        encoding="utf-8",
    )
    first, second = [json.loads(line) for line in proc.stdout.splitlines()]
    report = json.loads(first["result"]["content"][0]["text"])
    assert not report["ok"] and not report["signoff"]["board_plan"]["passed"]
    assert len(report["attempts"]) == 4
    failed = [check for check in report["signoff"]["board_plan"]["checks"] if not check["passed"]]
    assert any(
        check["rule"] == "pad_proximity" and check["actual_mil"] > 1 and check["source"]["url"]
        for check in failed
    )
    assert "new folder" in second["error"]["message"]
    assert (source / "pcb" / "PCB1.epcb2").read_bytes() == original
    assert (destination / "layout-report.json").is_file()


def test_same_net_drills_need_a_physical_gap():
    seed = ROOT / "examples/case1-555-typec-breath-led/board_eprj3"
    pcb = parse_pcb_from_docs(load_project_docs(seed))
    plan = load_board_plan(PLANS / "555-plan.json")
    pcb.vias = [
        PcbVia("v1", "PWM_OUT", 475, 350, 12.1, 24.2),
        PcbVia("v2", "PWM_OUT", 490, 350, 12.1, 24.2),
    ]
    result = verify_board_plan(pcb, plan)
    assert any(
        check["rule"] == "hole_gap" and check["actual_mil"] == 2.9 for check in result["checks"]
    )
    pcb.vias[1].x = 499.1
    result = verify_board_plan(pcb, plan)
    assert not any(check["rule"] == "hole_gap" for check in result["checks"])


def test_metadata_is_preserved_when_native_import_replaces_a_component():
    def row(kind: str, id_: str, body: dict) -> str:
        return json.dumps({"type": kind, "id": id_, "ticket": 1}) + "||" + json.dumps(body) + "|\n"

    text = row("DOCHEAD", "", {"docType": "PCB", "uuid": "pcb"})
    text += row("COMPONENT", "replacement", {"x": 40, "y": 10, "layerId": 1})
    text += row(
        "ATTR", "designator", {"parentId": "replacement", "key": "Designator", "value": "U1"}
    )
    text += row(
        "ATTR", "mpn", {"parentId": "original", "key": "Manufacturer Part", "value": "NE555DR"}
    )
    text += row("ATTR", "lcsc", {"parentId": "original", "key": "Supplier Part", "value": "C46749"})
    patched = apply_patch_to_container_text(
        text, PcbPatch(component_metadata_parents={"original": "replacement"})
    )
    records = parse_container_text(patched)[0].records
    assert records["mpn"][2] == {
        "parentId": "replacement",
        "key": "Manufacturer Part",
        "value": "NE555DR",
    }
    assert records["lcsc"][2] == {
        "parentId": "replacement",
        "key": "Supplier Part",
        "value": "C46749",
    }
