"""Offline regression only. Synthetic client responses are never evidence of a native run."""

import base64
import copy
import json
import shutil
from pathlib import Path

import pytest
from shapely.geometry import Polygon
from test_w01_evidence import FIXTURE, manual_design

from agent_eda_flow import eda_client_bridge, native_batch
from agent_eda_flow.copper_geometry import GeometryGap, _cut_in
from agent_eda_flow.drill_ir import UnknownDrill, parse_excellon_drill
from agent_eda_flow.evidence import digest, project_files
from agent_eda_flow.mcp_server import dispatch_tool
from agent_eda_flow.plane_verification import _features
from agent_eda_flow.tapeout_signoff import (
    load_fab_package,
    run_tapeout_signoff_file,
    verify_tapeout_package,
)


def test_native_drill_metadata_requires_span_and_agreement():
    data = ";TYPE=PLATED\n;Layer: PTH_Through_Via\nM48\nMETRIC,LZ,0000.00000\nT01C0.30734\n%\nG05\nG90\nT01\nX4.83464Y9.652\nM30\n"
    hit = parse_excellon_drill(data, "export.DRL")[0]
    assert hit.plated and hit.through and hit.quantum_nm == 10
    assert not parse_excellon_drill(data.replace(";Layer: PTH_Through_Via", ""), "export.DRL")[
        0
    ].through
    for conflict in ("BLIND", "NPTH", "PTH_L2_L3"):
        with pytest.raises(UnknownDrill):
            parse_excellon_drill(data.replace("PTH_Through_Via", conflict), "Drill_PTH_Through.DRL")


def test_exact_cut_in_not_blanket_polygon_repair():
    outline = [(0, 0), (10, 0), (10, 10), (0, 10), (0, 2)]
    hole = [(2, 2), (2, 7), (7, 7), (7, 2), (2, 2)]
    end = [(0, 2), (0, 0)]
    part = _cut_in(outline + hole + end)
    assert part.area == 75 and len(part.interiors) == 1
    for malformed in [
        outline + hole[::-1] + end,
        outline + hole + [(0, 3), (0, 0)],
        [(0, 0), (3, 3), (0, 3), (3, 0), (0, 0)],
    ]:
        with pytest.raises(GeometryGap):
            _cut_in(malformed)


def test_copper_features_are_diagnostics():
    feature = _features(Polygon([(0, 0), (3000000, 0), (3000000, 300000), (0, 300000)]))
    assert feature["minimum_sample"]["width_mm"] == 0.3
    assert not feature["tips"]
    assert _features(Polygon([(0, 0), (5000000, 200000), (0, 400000)]))["tips"][0]["angle_deg"] < 5


@pytest.fixture()
def plane(tmp_path):
    folder = tmp_path / "fab"
    shutil.copytree(FIXTURE, folder)
    drl = folder / "manual.DRL"
    drl.write_text(drl.read_text().replace("M30", "X4.000Y2.000\nM30"))
    plan = {
        "source": "manual test rev A",
        "schema": "agent-eda-flow/planes/v1",
        "layers": 4,
        "planes": [
            {
                "net": "GND",
                "layer": 15,
                "anchors_mm": [[3, 1], [4, 2]],
                "allowed_voids_mm": [],
                "paths": [{"net": "SIG", "signal_layer": 1, "points_mm": [[1.1, 3], [2, 3]]}],
            }
        ],
    }
    return folder, plan


def check_plane(folder, plan):
    return verify_tapeout_package(
        *manual_design(), load_fab_package(gerber_path=folder), plane_plan=plan
    )


def test_plane_checks_distinguish_local_opening_and_split(plane):
    folder, plan = plane
    result = check_plane(folder, plan)
    assert result["verdict"] == "PASS"
    row = result["artwork"]["plane_verification"]["planes"][0]
    assert row["common_island"] and row["paths"][0]["uncovered_mm"] == 0
    layer = folder / "manual.G1"
    original = layer.read_text()
    layer.write_text(original.replace("M02*", "%LPC*%D11*X16000Y30000D03*M02*"))
    gap = check_plane(folder, plan)
    f = next(f for f in gap["findings"] if f["code"] == "FAB_RETURN_PATH_GAP")
    assert gap["verdict"] == "FAIL" and f["nets"] == ["GND", "SIG"] and f["x_mm"] == 1.6
    plan["planes"][0]["allowed_voids_mm"] = [[[1.4, 2.8], [1.8, 2.8], [1.8, 3.2], [1.4, 3.2]]]
    allowed = check_plane(folder, plan)
    assert allowed["verdict"] == "PASS"
    assert allowed["artwork"]["plane_verification"]["planes"][0]["paths"][0]["excluded_mm"] == 0.4
    layer.write_text(original.replace("M02*", "%LPC*%D11*X37200Y0D02*X37200Y40000D01*M02*"))
    failed = check_plane(folder, plan)
    assert "FAB_REFERENCE_SPLIT" in [x["code"] for x in failed["findings"]]


def test_bad_plane_intent_or_unknown_scope_cannot_pass(plane):
    folder, plan = plane
    assert check_plane(folder, None)["artwork"]["plane_verification"]["intent"] == "not_declared"
    for item in ({}, {**plan, "source": ""}, {**plan, "layers": 6}, {**plan, "planes": []}):
        assert check_plane(folder, item)["verdict"] == "UNMEASURED"
    plan["planes"][0]["allowed_voids_mm"] = [[[0, 0], [4, 0], [4, 4], [0, 4]]]
    assert check_plane(folder, plan)["verdict"] == "UNMEASURED"


@pytest.fixture()
def captured(tmp_path, monkeypatch, six_layer_board, fab6):
    source, _ = six_layer_board
    bundle = fab6[0]
    dest = tmp_path / "isolated"
    original = project_files(source)
    monkeypatch.setattr(eda_client_bridge, "client_doctor", lambda: {"ok": True, "connected": True})
    monkeypatch.setattr(
        eda_client_bridge,
        "run_client_pcb_drc",
        lambda *a, **kw: dict(
            saved=True, passed=True, zones_total=2, copper_regions_rebuilt=2, total_violations=0
        ),
    )

    def simulate(project, **kw):
        assert project == dest / "board" and kw["rebuild_pours"] is False
        if "export_netlist_path" not in kw:
            return {"client_available": True}
        spec = json.loads((source / "agent_sch_spec.json").read_text(encoding="utf-8"))
        netlist = {
            "projectId": "test-only",
            "parts": [{"ref": part["id"], "pins": part["pins"]} for part in spec["parts"]],
        }
        kw["export_netlist_path"].write_text(json.dumps(netlist))
        fab = kw["export_fab_dir"]
        fab.mkdir()
        for key, name in [
            ("gerber_zip", "Gerber.zip"),
            ("bom_csv", "BOM.csv"),
            ("cpl_csv", "CPL.csv"),
        ]:
            shutil.copyfile(bundle[key], fab / name)
        kw["screenshot_dir"].mkdir()
        for title in ["sch.png", "pcb.png"]:
            (kw["screenshot_dir"] / title).write_bytes(
                base64.b64decode(
                    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/aL8AAAAASUVORK5CYII="
                )
            )
        return dict(
            ok=True,
            doctor={"connected": True, "ok": True, "version": "test-double"},
            pcb_drc={
                "passed": True,
                "total_violations": 0,
                "netlist_synced": False,
                "zones_total": 2,
            },
            sch_drc={"passed": True, "counts": {"warn": 1, "error": 0, "fatalError": 0}},
            fab_export={"ok": True},
            screenshots={
                "schematic": {"files": [{"file": "sch.png"}]},
                "pcb": {"files": [{"file": "pcb.png"}]},
            },
        )

    monkeypatch.setattr(eda_client_bridge, "run_client_verification", simulate)
    result = native_batch.capture_batch(source, dest, "A")
    assert result["ok"] and original == project_files(source)
    return dest, source


def options(dest):
    return dict(
        project_path=dest / "board",
        native_batch=dest / "batch.json",
        revision="A",
        gerber_path=dest / "fab/Gerber.zip",
        bom_path=dest / "fab/BOM.csv",
        cpl_path=dest / "fab/CPL.csv",
        lvs_only=True,
    )


def test_native_evidence_is_scoped_and_not_authorization(captured, monkeypatch):
    dest, source = captured
    args = options(dest)
    r = run_tapeout_signoff_file(**args)
    assert (
        r["verdict"] == "PASS"
        and r["source_kind"] == "native_batch_matched"
        and not r["eligible_for_release"]
    )
    assert r["native_batch"]["netlist"]["native_connected_pins"] == 6
    with pytest.raises(ValueError):
        native_batch.capture_batch(source, dest, "A")
    with pytest.raises(ValueError):
        native_batch.capture_batch(source, source / "inside", "A")
    monkeypatch.delenv("AGENT_EDA_APPROVED_REVIEW_SHA256", raising=False)
    denied = run_tapeout_signoff_file(**args, release_check=True)
    assert denied["exit_code"] == 2 and "RELEASE_APPROVAL" in denied["missing"]
    assert "RELEASE_FULL_STRICT_RUN" in denied["missing"]
    mcp = dispatch_tool(
        "eda_tapeout_signoff",
        {
            **{k: str(v) if isinstance(v, Path) else v for k, v in args.items()},
            "release_check": True,
        },
    )
    assert mcp["verdict"] == denied["verdict"] and mcp["missing"] == denied["missing"]


@pytest.mark.parametrize(
    "change", ["revision", "project", "screenshot", "bom", "cpl", "mix", "netlist", "drift", "plan"]
)
def test_old_drc_cannot_follow_changed_inputs(captured, tmp_path, change):
    dest, _ = captured
    args = options(dest)
    if change == "revision":
        args["revision"] = "B"
    elif change == "mix":
        args["bom_path"] = tmp_path / "other.csv"
        args["bom_path"].write_bytes((dest / "fab/BOM.csv").read_bytes() + b"\n")
    elif change == "project":
        (dest / "board/new.evar").write_text("{}")
    elif change == "plan":
        args["plane_plan_path"] = tmp_path / "new.json"
        args["plane_plan_path"].write_text("{}")
    else:
        path = (
            dest
            / {
                "drift": "client.json",
                "screenshot": "shots/pcb.png",
                "bom": "fab/BOM.csv",
                "cpl": "fab/CPL.csv",
                "netlist": "netlist.json",
            }[change]
        )
        path.write_bytes(path.read_bytes() + b"\n")
    r = run_tapeout_signoff_file(**args)
    assert r["verdict"] == "FAIL" and not r["eligible_for_release"]
    assert any(f["code"] == "NATIVE_BATCH_MISMATCH" for f in r["findings"])


def test_missing_native_file_is_unmeasured(captured):
    dest, _ = captured
    r = run_tapeout_signoff_file(**{**options(dest), "native_batch": dest / "does-not-exist.json"})
    assert r["verdict"] == "UNMEASURED" and "NATIVE_EVIDENCE_MISSING" in r["missing"]


def test_release_requires_independent_review_of_same_inputs(monkeypatch):
    # Test the policy function in isolation. No native status or authorization is issued.
    report = {
        "input_hashes": {"finished_copper": "test", "board": "sample"},
        "unmeasured_gates": [],
        "summary": {"full_stack_gates_checked": True},
        "findings": [],
        "native_batch": {"passed": True},
        "lvs_only": False,
        "strict_freshness": True,
        "require_full_fab": True,
        "provenance": {"fresh": True},
        "artwork": {
            "plane_verification": {"intent": "declared", "planes": [{"paths": [{"net": "SIG"}]}]}
        },
    }

    def run(board):
        local = copy.deepcopy(report)
        local["input_hashes"]["board"] = digest(board)
        native_batch.bind_evidence(local, None, None, None, "A", True, False)
        return local

    monkeypatch.delenv("AGENT_EDA_APPROVED_REVIEW_SHA256", raising=False)
    preview = run("one")
    assert preview["unmeasured_gates"] == ["RELEASE_APPROVAL"]
    monkeypatch.setenv("AGENT_EDA_APPROVED_REVIEW_SHA256", preview["release_review"]["sha256"])
    assert run("one")["unmeasured_gates"] == []
    assert run("two")["unmeasured_gates"] == ["RELEASE_APPROVAL"]


def test_tangent_split_is_unmeasured(plane):
    folder, plan = plane
    layer = folder / "manual.G1"
    layer.write_text(
        layer.read_text().replace("M02*", "%LPC*%D11*X37000Y0D02*X37000Y40000D01*M02*")
    )
    result = check_plane(folder, plan)
    assert result["exit_code"] == 2 and "FAB_GRID_UNRESOLVED" in result["missing"]


def test_native_receipt_rechecks_file_bytes_even_if_claimed_pass(captured):
    dest, _ = captured
    path = dest / "client.json"
    summary = json.loads(path.read_text(encoding="utf-8"))
    summary["readback"]["pcb_drc"]["passed"] = False
    path.write_text(json.dumps(summary), encoding="utf-8")
    manifest = json.loads((dest / "batch.json").read_text(encoding="utf-8"))
    manifest["files"]["client.json"] = native_batch.sha(path.read_bytes())
    (dest / "batch.json").write_text(json.dumps(manifest), encoding="utf-8")
    result = run_tapeout_signoff_file(**options(dest))
    assert result["verdict"] == "FAIL" and "native_batch" not in result
