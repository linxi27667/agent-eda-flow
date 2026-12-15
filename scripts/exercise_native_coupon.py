"""Mutation experiments on copies of build_fab_coupon native exports only."""

import argparse
import json
import zipfile
from pathlib import Path

from agent_eda_flow.evidence import sha
from agent_eda_flow.tapeout_signoff import run_tapeout_signoff_file


def exercise(batch: Path, out: Path):
    project = batch / "board"
    fab = batch / "fab"
    archive = fab / "Gerber.zip"
    plan = batch.parent / "planes.json"
    layout = json.loads(plan.read_text(encoding="utf-8"))
    layers = layout["layers"]
    if layers not in (4, 6) or not (project / f"Coupon{layers}L.eprj3").is_file():
        raise ValueError("Use an isolated public coupon batch.")
    if out.resolve().is_relative_to(batch.resolve()):
        raise ValueError("Keep test outputs outside the original batch.")
    out.mkdir(parents=True, exist_ok=False)
    with zipfile.ZipFile(archive) as z:
        files = {p: z.read(p) for p in z.namelist()}
    top = "Gerber_TopLayer.GTL"
    ground = "Gerber_InnerLayer1.G1"
    signal = "Gerber_InnerLayer3.G3" if layers == 6 else "Gerber_BottomLayer.GBL"
    last = "Gerber_InnerLayer4.G4" if layers == 6 else "Gerber_InnerLayer2.G2"
    x1, x2, y = 483464, 634136, 558800
    cut_y = 355600 if layers == 6 else 396240
    midpoint = cut_y + round(46.5 * 2540)
    stroke = f"%ADD90C,0.250*%D90*G01X{x1}Y{y}D02*X{x2}Y{y}D01*"

    def rectangle(dy):
        bottom, upper = y - 10000 + dy, y + 10000 + dy
        return (
            f"G36*G01X{x1}Y{bottom}D02*X{x2}Y{bottom}D01*X{x2}Y{upper}D01*"
            f"X{x1}Y{upper}D01*X{x1}Y{bottom}D01*G37*"
        )

    cut = f"%ADD90C,0.500*%%LPC*%D90*X774700Y{cut_y}D03*%LPD*%"
    notch = f"%ADD90C,0.250*%%LPC*%D90*X{x2}Y{midpoint}D03*%LPD*%"
    scenarios = [
        ("G01", None, None, None),
        ("G02", top, stroke, "ARTWORK_SHORT"),
        ("G03", top, rectangle(0), "ARTWORK_SHORT"),
        ("G04", top, rectangle(640000), None),
        ("G05", signal, cut, "ARTWORK_OPEN"),
        ("G06", signal, cut + f"X774700Y{cut_y}D03*", None),
        ("G07", last, "remove", "FAB_MISSING_COPPER_LAYER"),
        ("G08", last, "empty", "FAB_REQUIRED_PLANE_EMPTY"),
        ("reference-gap", ground, notch, "FAB_RETURN_PATH_GAP"),
        (
            "reference-split",
            ground,
            "%ADD90C,0.250*%%LPC*%D90*G01X1200000Y0D02*X1200000Y3100000D01*%LPD*%",
            "FAB_REFERENCE_SPLIT",
        ),
    ]
    observed = {}
    for name, layer, edit, expected in scenarios:
        target = archive
        if edit:
            changed = files.copy()
            if edit == "remove":
                del changed[layer]
            elif edit == "empty":
                changed[layer] = b"%MOMM*%%FSLAX45Y45*%M02*"
            else:
                data = changed[layer]
                if b"%FSLAX45Y45*%" not in data or data.count(b"M02*") != 1 or b"%ADD90" in data:
                    raise ValueError("Unexpected Gerber format. Reconfirm mutation coordinates.")
                changed[layer] = data.replace(b"M02*", edit.encode() + b"M02*")
            target = out / (name + ".zip")
            with zipfile.ZipFile(target, "x") as z:
                for key, data in changed.items():
                    z.writestr(key, data)
        result = run_tapeout_signoff_file(
            project,
            gerber_path=target,
            bom_path=fab / "BOM.csv",
            cpl_path=fab / "CPL.csv",
            plane_plan_path=plan,
            require_full_fab=True,
            report_md_out=out / (name + ".md"),
            revision="A",
            native_batch=None if edit else batch / "batch.json",
            reference_gerber=archive if edit else None,
        )
        issues = result["findings"]
        match = next((f for f in issues if f.get("code") == expected), {})
        ok = (
            result["verdict"] == ("FAIL" if expected else "PASS")
            and not result["eligible_for_release"]
        )
        if expected:
            ok = ok and bool(match)
        if name in ("G02", "G03"):
            ok = (
                ok
                and match.get("layer") == 1
                and match.get("direct_pins") == ["R1.1", "R1.2"]
                and set(match["nets"]) == {"VDD3V3", "SIG_L4_BUS"}
            )
        if name == "G05":
            ok = (
                ok
                and match.get("layer") == (17 if layers == 6 else 2)
                and match.get("ref") == "SIG_L4_BUS"
                and match.get("pins") == ["R1.2", "R2.1"]
            )
        if name in ("G07", "G08"):
            ok = (
                ok
                and match.get("layer") == (18 if layers == 6 else 16)
                and match.get("ref") == last
            )
        if name.startswith("reference"):
            ok = ok and match.get("layer") == 15 and match.get("ref") == "GND"
        observed[name] = {
            "correct": ok,
            "verdict": result["verdict"],
            "sha256": sha(target.read_bytes()),
            "expected": expected,
            "codes": [f["code"] for f in issues],
            "missing": result["missing"],
            "location": [match.get(k) for k in ("layer", "x_mm", "y_mm")],
        }
        print(name, ok, result["verdict"], observed[name]["codes"][:6], flush=True)
    (out / "matrix.json").write_text(json.dumps(observed, indent=2), encoding="utf-8")
    return all(row["correct"] for row in observed.values())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    raise SystemExit(0 if exercise(args.batch, args.output) else 1)
