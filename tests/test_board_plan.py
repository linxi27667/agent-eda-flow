"""Exercise source-backed board-plan verification and metadata preservation."""

from __future__ import annotations

import json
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


def test_board_plan_verify_reports_failed_pad_proximity_with_source(tmp_path: Path):
    source = tmp_path / "source"
    build = run_eprj3_script(
        "build", ["--design", str(PLANS / "analog-sense-design.json"), "--dir", str(source)]
    )
    assert build["ok"], build
    plan_file = tmp_path / "plan.json"
    plan_raw = json.loads((PLANS / "analog-sense-plan.json").read_text(encoding="utf-8"))
    plan_raw["proximity"][0]["max_distance_mil"] = 1
    plan_file.write_text(json.dumps(plan_raw), encoding="utf-8")

    pcb = parse_pcb_from_docs(load_project_docs(source))
    plan = load_board_plan(plan_file)
    report = verify_board_plan(pcb, plan)
    assert not report["passed"]
    failed = [check for check in report["checks"] if not check["passed"]]
    assert any(
        check["rule"] == "pad_proximity" and check["actual_mil"] > 1 and check["source"]["url"]
        for check in failed
    )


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
