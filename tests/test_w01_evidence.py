import copy
import json
import zipfile
from hashlib import sha256
from pathlib import Path

import pytest
from conftest import draw_stroke

from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbVia,
    extract_enet_from_project,
    load_project_docs,
)
from agent_eda_flow.evidence import digest
from agent_eda_flow.showcase import _parse_signoff_metrics
from agent_eda_flow.spice_gen import generate_spice_deck
from agent_eda_flow.tapeout_signoff import (
    _extract_pure_schematic_enet,
    load_fab_package,
    parse_rs274x_gerber,
    run_tapeout_signoff_file,
    verify_tapeout_package,
)

FIXTURE = Path(__file__).parent / "fixtures" / "w01"
ORACLE = json.loads((FIXTURE / "expected.json").read_text())

CASE3 = Path("examples/case3-industrial-io-spice-handoff/rev_a")


def test_e01_child_pass():
    assert _parse_signoff_metrics("- **Verdict**: `FAIL`\n- child `PASS`")["verdict"] == "FAIL"


def test_s01_unknown():
    report = generate_spice_deck(
        extract_enet_from_project(CASE3), focus_net="NONEXISTENT_NET", stim_net="VDD24V"
    )
    assert not report["ok"] and report["exit_code"] == 1


def rectangle(points, offset=0, close=True):
    (x, y), (end, y2) = sorted(points)
    assert y == y2
    y += offset
    vertices = [
        (x - 1000, y - 1000),
        (end + 1000, y - 1000),
        (end + 1000, y + 1000),
        (x - 1000, y + 1000),
    ]
    if close:
        vertices.append(vertices[0])
    commands = [f"X{a}Y{b}D0{1 if i else 2}*" for i, (a, b) in enumerate(vertices)]
    return ("G36*\n" + "\n".join(commands) + "\nG37*\nM02*").encode()


@pytest.mark.parametrize(
    "case,expected,rule",
    [
        ("G01", "PASS", None),
        ("G02", "FAIL", "ARTWORK_SHORT"),
        ("G03", "FAIL", "ARTWORK_SHORT"),
        ("G04", "PASS", None),
        ("G05", "FAIL", "ARTWORK_OPEN"),
        ("G06", "PASS", None),
        ("G07", "FAIL", "FAB_MISSING_COPPER_LAYER"),
        ("G08", "FAIL", "FAB_REQUIRED_PLANE_EMPTY"),
        ("G09", "FAIL", "FAB_REQUIRED_PLANE_EMPTY"),
        ("G13", "FAIL", "FAB_DUPLICATE_COPPER_LAYER"),
        ("G14", "UNMEASURED", "FAB_UNSUPPORTED_MACRO"),
        ("G15", "FAIL", "FAB_INVALID_REGION"),
        ("G16", "FAIL", "ARTWORK_OPEN"),
        ("G20", "PASS", None),
        ("G21", "PASS", None),
        ("G22", "PASS", None),
        ("G23", "PASS", None),
        ("G24", "FAIL", "CPL_DNP_LEAK"),
    ],
)
def test_bytes(tmp_path, six_layer_board, fab6, case, expected, rule):
    project, board = six_layer_board
    bundle, files, old = fab6
    top = next(k for k in files if k.endswith(".GTL"))
    g4 = next(k for k in files if k.endswith(".G4"))
    points = [(round(p.x * 254), round(p.y * 254)) for p in board.components["R1"].pads]
    changed = files.copy()
    if case == "G02":
        changed[top] = draw_stroke(files[top], points)
    if case in {"G03", "G04", "G15"}:
        poly = rectangle(points, 30000 if case == "G04" else 0, close=case != "G15")
        changed[top] = files[top].replace(b"M02*", poly)
    if case in {"G05", "G06"}:
        # Sever the only SIG inner trace at its midpoint. G06 repaints the same disc.
        sig = [(round(v.x * 254), round(v.y * 254)) for v in board.vias if v.net == "SIG_L4_BUS"]
        x, y = [sum(axis) // 2 for axis in zip(*sig, strict=True)]
        cut = f"%ADD90C,0.5000*%\n%LPC*%\nD90*\nX{x}Y{y}D03*\n%LPD*%\n"
        if case == "G06":
            cut += f"X{x}Y{y}D03*\n"
        g3 = next(k for k in files if k.endswith(".G3"))
        changed[g3] = files[g3].replace(b"M02*", cut.encode() + b"M02*")
    if case == "G07":
        del changed[g4]
    if case == "G08":
        changed[g4] = b"%MOMM*%\n%FSLAX44Y44*%\nM02*"
    if case == "G09":
        changed[g4] = old[g4]
    if case == "G13":
        changed["copy/" + top] = files[top]
    if case == "G14":
        changed[top] = files[top].replace(b"M02*", b"%AMDOT*1,1,1,0,0*%%ADD89DOT*%D89*X0Y0D03*M02*")
    if case == "G16":
        for name in files:
            if name.endswith((".G1", ".G4")):
                changed[name] = draw_stroke(old[name], [(30000, 30000), (31000, 30000)])
    if case == "G20":
        cmd = b"%ADD89C,0.2*%D89*X30000Y30000D02*G03X32000Y30000I1000J0D01*G01*M02*"
        changed[top] = files[top].replace(b"M02*", cmd)
    if case == "G21":
        data = draw_stroke(files[top], [(30000, 30000), (31000, 30000)])
        changed[top] = draw_stroke(data, [(33600, 30000), (35000, 30000)])  # only 0.010 mm
    if case == "G22":
        changed = dict(reversed(files.items()))
    drill = next(k for k in files if k.endswith(".DRL"))
    if case == "G23":
        changed["Drill_PTH_Through_Via.DRL"] = files[drill]
    if case == "G24":
        (project / "test.evar").write_text('{"variants":{"no_R1":{"dnp":["R1"]}}}')
    before = sorted((k, sha256(data).hexdigest()) for k, data in files.items())
    with zipfile.ZipFile(tmp_path / "test.zip", "w") as z:
        for name, data in changed.items():
            z.writestr(name, data)
    report = run_tapeout_signoff_file(
        project,
        gerber_path=tmp_path / "test.zip",
        bom_path=Path(bundle["bom_csv"]),
        cpl_path=Path(bundle["cpl_csv"]),
        require_full_fab=True,
        lvs_only=True,
        variant_name="no_R1" if case == "G24" else None,
    )
    assert report["verdict"] == expected, report["findings"]
    if rule:
        assert rule in {f["code"] for f in report["findings"]}

    assert report["exit_code"] == {"PASS": 0, "UNMEASURED": 2, "FAIL": 1}[expected]
    assert report["eligible_for_release"] is False
    assert report["files"] == sorted((k, sha256(data).hexdigest()) for k, data in changed.items())
    baseline = load_fab_package(gerber_path=bundle["gerber_zip"])
    assert baseline.files == before
    assert (report["files"] == before) == (case in {"G01", "G22", "G24"})
    if case in {"G02", "G03"}:
        failure = next(f for f in report["findings"] if f["code"] == rule)
        bridge = ORACLE["six_layer_bridge"]
        assert failure["layer"] == bridge["layer"]
        assert set(bridge["nets"]) == set(failure["nets"])
        assert set(bridge["pins"]) <= set(failure["pins"])
        assert (failure["x_mm"], failure["y_mm"]) == pytest.approx(
            [n / 10000 for n in points[0]], abs=bridge["tolerance_mm"]
        )
    if case == "G05":
        assert any(
            f.get("layer") == 17 and f["ref"] == "SIG_L4_BUS" and f["code"] == "ARTWORK_OPEN"
            for f in report["findings"]
        )
    if case in {"G14", "G15"}:
        assert any(
            f.get("layer") == 1 and f["ref"] == top and f["code"] == rule
            for f in report["findings"]
        )
    if case == "G07":
        assert report["artwork"]["missing_layers"] == [18]
        assert report["summary"]["copper_layers_verified"] == [1, 2, 15, 16, 17]
    if case in {"G07", "G08", "G09"}:
        assert any(f["code"] == rule and f["ref"] == g4 for f in report["findings"])
    if case == "G16":
        assert any(f["code"] == rule and f["ref"] == "GND" for f in report["findings"])
    if case == "G14":
        from agent_eda_flow.provenance import format_signoff_summary_markdown

        card = format_signoff_summary_markdown(report)
        assert (
            "Blocking / Error Findings (0)" in card
            and "Warnings (" in card
            and "Warnings (0)" not in card
        )
        assert " @ (" not in card and report["findings"][0]["x_mm"] is None
    if case == "G22":
        assert baseline.hashes["fab"] == report["input_hashes"]["fab"]
        assert baseline.hashes["gerber_zip"] != report["input_hashes"]["gerber_zip"]
    if case == "G23":
        assert report["summary"]["drill_hits_verified"] == len(board.vias)
        changed["extra.DRL"] = files[drill]
        with zipfile.ZipFile(tmp_path / "test.zip", "a") as z:
            z.writestr("extra.DRL", files[drill])
        dup = run_tapeout_signoff_file(project, gerber_path=tmp_path / "test.zip", lvs_only=True)
        assert any(f["code"] == "DRILL_DUPLICATE_HIT" for f in dup["findings"])


def manual_design():
    components, enet = {}, {"components": {}}
    for pin, (lid, x, y, net) in ORACLE["pads"].items():
        ref, num = pin.split(".")
        c = components.setdefault(ref, PcbComponent(ref, ref, lid, 0, 0, 0))
        c.pads.append(
            PcbPad(num, pin, net, lid, x / 0.0254, y / 0.0254, 0.6 / 0.0254, 0.6 / 0.0254)
        )
        item = enet["components"].setdefault(ref, {"props": {"Designator": ref}, "pinInfoMap": {}})
        item["pinInfoMap"][num] = {"net": net}
    vias = [
        PcbVia(net, net, path[1][0] / 0.0254, path[1][1] / 0.0254, 0.3 / 0.0254, 0.6 / 0.0254)
        for net, path in ORACLE["paths"].items()
    ]
    pcb = ParsedPcb(
        "manual",
        "manual",
        (0, 0, 240, 160),
        [],
        [],
        {n: {} for n in ORACLE["layers"].values()},
        {"GND", "SIG"},
        components,
        [],
        vias,
        [],
        [],
        0,
        [],
    )
    return pcb, enet


def test_g10_g11_g12_antipad_and_barrel(tmp_path):
    pcb, enet = manual_design()
    for file in FIXTURE.glob("manual.*"):
        (tmp_path / file.name).write_bytes(file.read_bytes())

    def measure():
        fab = load_fab_package(gerber_path=tmp_path)
        return fab, verify_tapeout_package(pcb, enet, fab)

    fab, connected = measure()
    assert connected["verdict"] == "PASS", connected["findings"]
    assert connected["artwork"]["component_count"] == ORACLE["physical_expected"]["islands"]
    assert fab.copper_layers[15].regions == [
        [(0.5, 0.5), (5.5, 0.5), (5.5, 3.5), (0.5, 3.5), (0.5, 0.5)]
    ]
    for layer in ("GTL", "GBL"):
        lines = fab.copper_layers[ORACLE["layers"][layer]].segments
        for seg, key in zip(lines, ("ground", "signal"), strict=True):
            assert list(vars(seg).values()) == pytest.approx(
                ORACLE[layer][key], abs=ORACLE["tolerance"]
            )
    for hit, spec in zip(fab.drills, ORACLE["drills"], strict=True):
        assert [hit.x_mm, hit.y_mm, hit.diam_mm] == pytest.approx(spec, abs=ORACLE["tolerance"])
    # An empty internal layer is permitted here. Neither net needs it to cross layers.
    (tmp_path / "manual.G1").write_bytes(b"%FSLAX44Y44*%%MOMM*%M02*")
    fab, good = measure()
    assert good["verdict"] == "PASS", good["findings"]
    # Identical art, different expected netlist.
    wrong = copy.deepcopy(enet)
    wrong["components"]["J2"]["pinInfoMap"]["1"]["net"] = "SIG"
    drift = verify_tapeout_package(pcb, wrong, fab)
    assert good["input_hashes"]["artwork"] == drift["input_hashes"]["artwork"]
    assert any(f["code"] == "S1_S2_TOPOLOGY_MISMATCH" for f in drift["findings"])
    original = (tmp_path / "manual.DRL").read_bytes()
    (tmp_path / "manual.DRL").rename(tmp_path / "NPTH.DRL")
    (tmp_path / "NPTH.DRL").write_bytes(original.replace(b"Plated,1,4,PTH", b"NonPlated,1,4,NPTH"))
    _, bad = measure()
    assert bad["verdict"] == "FAIL"
    assert {f["ref"] for f in bad["findings"] if f["code"] == "ARTWORK_OPEN"} == {"GND", "SIG"}
    (tmp_path / "NPTH.DRL").rename(tmp_path / "manual.DRL")
    (tmp_path / "manual.DRL").write_bytes(original)
    assert measure()[1]["verdict"] == "PASS"


def test_g17_g18_pour_bounds_and_equal_counts(six_layer_board, fab6):
    project, pcb = six_layer_board
    enet = _extract_pure_schematic_enet(load_project_docs(project))
    fab = load_fab_package(gerber_path=fab6[0]["gerber_zip"])
    before = verify_tapeout_package(pcb, enet, fab)
    modified = copy.deepcopy(pcb)
    modified.pours[0].bbox = (0, 0, 1, 1)
    after = verify_tapeout_package(modified, enet, fab)
    assert before["input_hashes"]["artwork"] == after["input_hashes"]["artwork"]
    assert before["verdict"] == after["verdict"] == "PASS"
    assert before["input_hashes"]["geometry"] != after["input_hashes"]["geometry"]
    modified = copy.deepcopy(pcb)
    modified.tracks[0].x1 += 1
    assert len(modified.tracks) == len(pcb.tracks) and digest(modified) != digest(pcb)


def test_g19_equivalent_units():
    def draw(mode, w, x):
        src = f"%FSLAX44Y44*%%MO{mode}*%%ADD10C,{w}*%D10*X0Y0D02*X{x}Y0D01*M02*"
        return parse_rs274x_gerber(src, 1)

    mm, inch = draw("MM", "0.254", 25400), draw("IN", "0.010", 1000)
    assert not mm.gaps and not inch.gaps and len(mm.segments) == 1
    assert mm.semantic() == inch.semantic()
