"""W2 physical regression. Hand-written multilayer oracle + file-based six-layer control."""

import re
import sys
import zipfile
from xml.etree import ElementTree

import pytest
from test_w01_evidence import FIXTURE, manual_design, rectangle

from agent_eda_flow import copper_geometry
from agent_eda_flow.gerber_ir import parse_rs274x_gerber
from agent_eda_flow.provenance import format_signoff_summary_markdown
from agent_eda_flow.tapeout_signoff import (
    load_fab_package,
    run_tapeout_signoff_file,
    verify_tapeout_package,
)


@pytest.fixture
def board(tmp_path):
    for file in FIXTURE.glob("manual.*"):
        (tmp_path / file.name).write_bytes(file.read_bytes())
    return tmp_path


def edit(board, ext, old, new):
    p = board / ("manual." + ext)
    data = p.read_text()
    assert old in data
    p.write_text(data.replace(old, new))


def measure(board, **kw):
    return verify_tapeout_package(*manual_design(), load_fab_package(gerber_path=board), **kw)


def finding(report, rule):
    return next(f for f in report["findings"] if f["code"] == rule)


def test_order_unit_and_source_location(board):
    data = (board / "manual.G1").read_text()
    layer = parse_rs274x_gerber(data, 15, "manual.G1")
    assert [(op.kind, op.dark) for op in layer.operations] == [
        ("region", True),
        ("flash", False),
        ("flash", True),
    ]
    op = layer.operations[1]
    assert data[op.offset :].startswith("X30000Y30000D03*")
    assert op.line == data[: op.offset].count("\n") + 1 and op.sequence == 2
    assert op.fmt == "%FSLAX44Y44*%" and op.unit == "MM" and op.transform == "identity"
    old = measure(board)
    edit(board, "G1", "\n", "")
    new = measure(board)
    assert old["artwork"]["layers"] == new["artwork"]["layers"]
    assert old["input_hashes"]["finished_copper"] == new["input_hashes"]["finished_copper"]
    assert old["input_hashes"]["fab"] != new["input_hashes"]["fab"]


@pytest.mark.parametrize(
    "cmd,kind",
    [
        ("%LMX*%", "TRANSFORM"),
        ("%LR90*%", "TRANSFORM"),
        ("%LS2*%", "TRANSFORM"),
        ("%ABD11*%", "BLOCK"),
        ("%SRX2Y1I1J0*%", "REPEAT"),
        ("%IPNEG*%", "NEGATIVE"),
        ("%TF.FilePolarity,Negative*%", "NEGATIVE"),
        ("G74*", "COMMAND"),
    ],
)
def test_unsupported_keeps_location(board, cmd, kind):
    edit(board, "G1", "G36*", cmd + "\nG36*")
    result = measure(board)
    assert result["verdict"] == "UNMEASURED" and not result["artwork"]
    item = finding(result, "FAB_UNSUPPORTED_" + kind)
    assert item["layer"] == 15 and item["line"] == 7 and item["command"] == cmd and item["review"]


def test_arc_contour_and_clear_hole_are_not_xor():
    data = (
        "%FSLAX44Y44*%%MOMM*%%ADD10C,0.4*%G75*G36*"
        "X0Y10000D02*G03X20000Y10000I10000J0D01*G01X0Y10000D01*"
        "X8000Y5000D02*X12000Y5000D01*X9000Y8000D01*X8000Y5000D01*G37*"
        "%LPC*%D10*X10000Y3000D03*M02*"
    )
    layer = parse_rs274x_gerber(data, 1)
    assert len(layer.regions) == 2 and layer.operations[0].interpolation == "mixed"
    cu = copper_geometry.reconstruct(copper_geometry.prepare({1: layer}, [], 25), [])
    assert cu.component_count == 1 and len(cu.parts[1][0].interiors) == 1
    assert cu.parts[1][0].area / 10**12 == pytest.approx(3.14159265 * (0.5 - 0.04), abs=0.0003)


def test_antipad_and_thermal_spoke(board):
    good = measure(board)
    assert good["artwork"]["component_count"] == 2
    assert [wall["layers"] for wall in good["artwork"]["drill_contacts"]] == [[1, 2, 15, 16]] * 2
    edit(board, "G1", "M02*", "D11*X30000Y30000D02*X31000Y23000D01*M02*")
    bad = measure(board)
    assert bad["verdict"] == "FAIL"
    assert finding(bad, "ARTWORK_SHORT")["layer"] == 15
    assert finding(bad, "ARTWORK_SHORT")["objects"][0]["kind"] == "draw"
    assert bad["artwork"]["component_count"] == 1
    rule = {
        "pins": ["J1.1", "J1.2", "J2.1", "J2.2"],
        "nets": ["GND", "SIG"],
        "source": "manual review #17",
    }
    for invalid in ({**rule, "pins": ["J1.1", "J1.2"]}, {**rule, "source": " "}):
        assert measure(board, bridge_rules=(invalid,))["verdict"] == "FAIL"
    allowed = measure(board, bridge_rules=(rule,))
    assert (
        allowed["verdict"] == "PASS"
        and allowed["artwork"]["exemptions"][0]["source"] == rule["source"]
    )
    assert bad["artwork"]["geometry_sha256"] == allowed["artwork"]["geometry_sha256"]


def test_g85_slot_and_composite(board):
    slot = board / "NPTH.DRL"
    slot.write_text("M48\nMETRIC,TZ\nT01C0.300\n%\nT01\nX2.000Y0.700G85X2.000Y1.300\nM30\n")
    report = measure(board)
    issue = finding(report, "ARTWORK_OPEN")
    assert "line 6 · slot" in format_signoff_summary_markdown(report)
    assert issue["ref"] == "GND" and issue["objects"][0]["kind"] == "slot" and issue["x_mm"] == 2
    slot.write_text(slot.read_text().replace("Y1.300", "Y1.300G85X2.100Y2.000"))
    report = measure(board)
    assert report["verdict"] == "UNMEASURED"
    assert "NPTH.DRL:6" in finding(report, "FAB_UNSUPPORTED_DRILL")["ref"]


@pytest.mark.parametrize("change", ["", "Plated,1,2,PTH", "Plated,1,2,Blind", "Plated,2,3,Buried"])
def test_unknown_or_non_through_cannot_join(board, change):
    edit(
        board,
        "DRL",
        "TF.FileFunction,Plated,1,4,PTH",
        "TF.FileFunction," + change if change else "",
    )
    report = measure(board)
    assert report["verdict"] == "UNMEASURED" and not report["artwork"].get("layers")
    assert "manual.DRL" in finding(report, "FAB_UNSUPPORTED_SPAN")["ref"]


def test_split_pad_absent_copper_and_singleton(board):
    edit(board, "GTL", "M02*", "%LPC*%D11*X9500Y6000D02*X9500Y14000D01*M02*")
    report = measure(board)
    assert finding(report, "ARTWORK_OPEN")["ref"] == "GND"
    assert len(report["artwork"]["terminals"][0]["components"]) == 2
    pcb, enet = manual_design()
    pcb.components["J2"].pads[0].net = "SINGLE"
    enet["components"]["J2"]["pinInfoMap"]["1"]["net"] = "SINGLE"
    changed = verify_tapeout_package(pcb, enet, load_fab_package(gerber_path=board))
    assert changed["artwork"]["layers"] == report["artwork"]["layers"]
    assert finding(changed, "ARTWORK_SHORT")["nets"] == ["GND", "SINGLE"]
    assert not any(f["code"] == "ARTWORK_OPEN" for f in changed["findings"])
    edit(board, "GTL", "M02*", "%ADD20C,1.0*%D20*X10000Y10000D03*M02*")
    assert finding(measure(board), "ARTWORK_PAD_NO_COPPER")["ref"] == "J1.1"


@pytest.mark.parametrize("gap_nm", [0, 100, 200, 300, 500, 1000, 10000])
def test_resolution_guards(board, gap_nm):
    edit(board, "GTL", "M02*", f"D10*X10000Y45000D03*X{16000 + gap_nm // 100}Y45000D03*M02*")
    report = measure(board)
    if gap_nm <= 200:
        assert report["verdict"] == "UNMEASURED"
        item = finding(report, "FAB_GRID_UNRESOLVED")
        assert item["gap_nm"] == gap_nm and item["layer"] == 1
        if not gap_nm:
            assert item["risk"] == "zero_width_contact"
    else:
        assert report["verdict"] == "PASS" and report["artwork"]["component_count"] == 4
        assert report["artwork"]["precision"]["chord_sag"] == (25 if gap_nm < 1000 else 250)


def test_fail_closed_on_limits_and_no_backend(board, monkeypatch):
    monkeypatch.setattr(copper_geometry, "MAX_VERTICES", 1)
    limited = measure(board)
    assert limited["verdict"] == "UNMEASURED" and finding(limited, "FAB_GEOMETRY_LIMIT")
    monkeypatch.setitem(sys.modules, "agent_eda_flow.artwork_lvs", None)
    missing = measure(board)
    assert missing["verdict"] == "UNMEASURED" and finding(missing, "FAB_GEOMETRY_BACKEND_MISSING")


def test_same_scale_diff_preserves_evidence(six_layer_board, fab6, tmp_path):
    project, pcb = six_layer_board
    bundle, files, _ = fab6
    points = [(round(p.x * 254), round(p.y * 254)) for p in pcb.components["R1"].pads]
    target = tmp_path / "bridge.zip"
    with zipfile.ZipFile(target, "w") as z:
        for name, data in files.items():
            z.writestr(
                name, data.replace(b"M02*", rectangle(points)) if name.endswith(".GTL") else data
            )
    for label, ref in [("one", None), ("two", bundle["gerber_zip"])]:
        path = tmp_path / "new" / (label + ".md")
        r = run_tapeout_signoff_file(
            project, gerber_path=target, report_md_out=path, lvs_only=True, reference_gerber=ref
        )
        assert r["verdict"] == "FAIL"
        defect = finding(r, "ARTWORK_SHORT")
        assert (
            defect["direct_pins"] == ["R1.1", "R1.2"] and defect["objects"][0]["kind"] == "region"
        )
        assert defect["detail_svg"] in path.read_text(encoding="utf-8")
        svg = (path.parent / defect["detail_svg"]).read_text(encoding="utf-8")
        ElementTree.fromstring(svg)
        scales = re.findall('data-scale="(.*?)"', svg)
        assert len(scales) == (2 if ref else 1) and len(set(scales)) == 1
        assert ("Reference artwork" in svg) == bool(ref) and "PASS" not in svg


def test_disconnected_plane_details(six_layer_board, fab6, tmp_path):
    project, _ = six_layer_board
    bundle, files, old = fab6
    target = tmp_path / "broken.zip"
    with zipfile.ZipFile(target, "w") as archive:
        for name, data in files.items():
            if name.endswith(".G4"):
                data = old[name]
            archive.writestr(name, data)
    result = run_tapeout_signoff_file(
        project,
        gerber_path=target,
        lvs_only=True,
        report_md_out=tmp_path / "bad.md",
        reference_gerber=bundle["gerber_zip"],
    )
    issue = finding(result, "FAB_PLANE_DISCONNECTED")
    assert issue["layer"] == 18 and result["verdict"] == "FAIL"
    assert (tmp_path / issue["detail_svg"]).exists()
    assert "Layer 18" in (tmp_path / "bad.md").read_text(encoding="utf-8")


def test_declared_copper_stack_must_agree(board):
    edit(board, "G1", "%MOMM*%", "%MOMM*%%TF.FileFunction,Copper,L2,Inr,Plane*%")
    assert measure(board)["verdict"] == "PASS"
    edit(board, "G1", "L2,Inr", "L3,Inr")
    report = measure(board)
    assert report["verdict"] == "UNMEASURED"
    assert finding(report, "FAB_LAYER_CONFLICT")["line"] == 2
    edit(board, "G1", "L3,Inr", "L2,Inr")
    (board / "extra.G3").write_text("%FSLAX44Y44*%%MOMM*%M02*")
    report = measure(board)
    assert report["verdict"] == "UNMEASURED"
    assert finding(report, "FAB_UNEXPECTED_COPPER_LAYER")["layer"] == 17


def test_v531_cumulative_vertex_limit_scales_for_12l_and_keeps_per_layer_guard(monkeypatch):
    """v5.3.1 BUG #2 regression: multi-layer cumulative limit scales with copper layer count while keeping per-layer guard."""
    assert copper_geometry._cumulative_vertex_limit(1) == 8_000_000
    assert copper_geometry._cumulative_vertex_limit(4) == 8_000_000
    assert copper_geometry._cumulative_vertex_limit(12) == 18_000_000
    assert copper_geometry._cumulative_vertex_limit(16) == 24_000_000

    # With MAX_VERTICES=100 -> per_layer_limit=400, 4L total=400, 12L total=900
    monkeypatch.setattr(copper_geometry, "MAX_VERTICES", 100)
    assert copper_geometry._cumulative_vertex_limit(4) == 400
    assert copper_geometry._cumulative_vertex_limit(12) == 900

    def _rect_layer(lid: int, n_rects: int) -> object:
        # Each rectangular flash emits a 5-coordinate Polygon ring
        flashes = "".join(f"X{10000 + i * 2000}Y10000D03*" for i in range(n_rects))
        gbr = f"%FSLAX44Y44*%%MOMM*%%ADD10R,0.1X0.1*%D10*{flashes}M02*"
        return parse_rs274x_gerber(gbr, lid, f"L{lid}.gbr")

    lids_12 = [1, 2, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24]

    # 1) 12 layers x 11 rects x 5 coords = 660 verts (> 400 old fixed 4x cap, <= 900 scaled 12L cap) -> PASS
    layers_ok = {lid: _rect_layer(lid, 11) for lid in lids_12}
    images_ok = copper_geometry.prepare(layers_ok, [], 250)
    assert len(images_ok) == 12

    # 2) Single layer exceeds per-layer DoS guard (85 rects x 5 = 425 > 400) even though 12L total < 900 -> BLOCKED
    layers_single_dos = {lid: _rect_layer(lid, 85 if lid == 1 else 1) for lid in lids_12}
    with pytest.raises(copper_geometry.GeometryGap) as exc_single:
        copper_geometry.prepare(layers_single_dos, [], 250)
    assert exc_single.value.code == "FAB_GEOMETRY_LIMIT"

    # 3) Cumulative 12L vertices exceed scaled 12L cap (12 x 16 rects x 5 = 960 > 900) -> BLOCKED
    layers_cum_over = {lid: _rect_layer(lid, 16) for lid in lids_12}
    with pytest.raises(copper_geometry.GeometryGap) as exc_cum:
        copper_geometry.prepare(layers_cum_over, [], 250)
    assert exc_cum.value.code == "FAB_GEOMETRY_LIMIT"
