"""Build three clean PCB seeds and verify independent layout through the board-plan path."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from agent_eda_flow.auto_layout import run_autonomous_layout
from agent_eda_flow.eprj3_bridge import run_eprj3_script

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
PLANS = EXAMPLES / "board-plan"


def build_seed(design: Path, out: Path) -> None:
    build = run_eprj3_script("build", ["--design", str(design), "--dir", str(out)])
    if not build["ok"]:
        raise RuntimeError(build["stderr"] or build["stdout"])


def run_examples(out: Path) -> dict[str, dict]:
    out.mkdir(parents=True, exist_ok=False)
    analog = out / "analog-seed"
    build_seed(PLANS / "analog-sense-design.json", analog)

    mcu_design = json.loads(
        (EXAMPLES / "case2-4layer-mcu-emc-audit" / "design_fixed.json").read_text(encoding="utf-8")
    )
    mcu_design["pcb"] = {
        "mode": "placed-only",
        "place": {
            part["id"]: [220 + (index % 4) * 390, 220 + (index // 4) * 345, 0]
            for index, part in enumerate(mcu_design["parts"])
        },
    }
    reference_design = out / "mcu-seed-design.json"
    reference_design.write_text(json.dumps(mcu_design, indent=2) + "\n", encoding="utf-8")
    mcu = out / "mcu-seed"
    build_seed(reference_design, mcu)

    cases = {
        "555": (EXAMPLES / "case1-555-typec-breath-led" / "board_eprj3", "555-plan.json"),
        "analog-sense": (analog, "analog-sense-plan.json"),
        "mcu-oscillator": (mcu, "mcu-oscillator-plan.json"),
    }
    return {
        name: run_autonomous_layout(source, out_path=out / name, board_plan_path=PLANS / filename)
        for name, (source, filename) in cases.items()
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--out-dir", type=Path, required=True, help="New directory for the seeds and routed results"
    )
    results = run_examples(parser.parse_args().out_dir.resolve())
    summary = {
        name: {
            "passed": report["ok"],
            "connections": report["routing"]["connections_routed"],
            "drc_score": report["signoff"]["eprj3_gates"]["drc"]["score"],
            "attempts": len(report["attempts"]),
            "report": report["artifacts"]["layout_report"],
        }
        for name, report in results.items()
    }
    print(json.dumps(summary, indent=2))
    return 0 if all(item["passed"] for item in summary.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
