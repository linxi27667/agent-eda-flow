import json
import shutil
import subprocess
from pathlib import Path

import pytest

from agent_eda_flow import review_runner, spice_gen
from agent_eda_flow.cli import main
from agent_eda_flow.eprj3_parser import extract_enet_from_project
from agent_eda_flow.mcp_server import dispatch_tool
from agent_eda_flow.provenance import format_signoff_summary_markdown
from agent_eda_flow.quality_gate import runtime_identity
from agent_eda_flow.showcase import generate_showcase_site
from agent_eda_flow.tapeout_signoff import run_tapeout_signoff_file
from agent_eda_flow.verdict import check, decide

CASE3 = Path("examples/case3-industrial-io-spice-handoff/rev_a")
CASE2 = Path("examples/case2-4layer-mcu-emc-audit")


def test_declared_checks_and_hard_failure():
    assert decide("design", "internal", set(), [])["exit_code"] == 2
    assert decide("design", "internal", {"X"}, [check("Y", True)])["exit_code"] == 2
    a = decide("design", "internal", {"X", "Y"}, [check("X", False)])
    assert a["exit_code"] == 1 and a["missing"] == ["Y"]
    b = decide("design", "internal", {"X"}, [check("X", True), check("Y", None)])
    assert b["passed"] and not b["eligible_for_release"]
    assert "`PASS`" not in format_signoff_summary_markdown({"summary": {}, "verdict": "UNMEASURED"})


def test_single_review_error(monkeypatch):
    original = review_runner.run_production_signoff

    def inject(pcb):
        report = original(pcb)
        report["summary"]["error_count"] = 1
        report.update(passed=False, findings=[{"severity": "error", "gate": "ONE"}])
        return report

    monkeypatch.setattr(review_runner, "run_production_signoff", inject)
    result = review_runner.run_one_shot_review(CASE2 / "fixed_board", compact=True)
    assert result["exit_code"] == 1 and result["executive_summary"]["signoff_errors"] == 1
    assert [r["rule_id"] for r in result["checks"] if r["verdict"] == "FAIL"] == [
        "fourth_order_signoff"
    ]


def test_e01_e02_e03_e04_bound_report(tmp_path, six_layer_board, fab6):
    project, _ = six_layer_board
    bundle = fab6[0]
    fab = tmp_path / "published"
    fab.mkdir()
    for src, dst in [("gerber_zip", "Gerber.zip"), ("bom_csv", "BOM.csv"), ("cpl_csv", "CPL.csv")]:
        shutil.copyfile(bundle[src], fab / dst)
    md = tmp_path / "signoff.md"
    site = tmp_path / "site"

    def expect(expected):
        result = generate_showcase_site(project, site, fab_dir=fab, signoff_md=md)
        manifest = json.loads((site / "showcase_manifest.json").read_text(encoding="utf-8"))
        html = (site / "index.html").read_text(encoding="utf-8")
        assert result["ok"] and result["verdict"] == manifest["verdict"] == expected
        assert manifest["signoff_passed"] == (expected == "PASS")
        assert not manifest["eligible_for_release"]
        assert f"Fabrication · {expected}" in html
        assert "0-DRC VERIFIED" not in html and "真机零DRC已验" not in html

    md.write_text("- **Verdict**: `FAIL`\n- component `PASS`")
    expect("FAIL")
    md.write_text("")
    expect("UNMEASURED")
    md.write_text("- **Verdict**: `PASS`")
    expect("UNMEASURED")
    control = run_tapeout_signoff_file(
        project, require_full_fab=True, self_test_golden=True, report_md_out=md
    )
    assert control["passed"] and not control["eligible_for_release"]
    expect("UNMEASURED")
    args = dict(
        gerber_path=fab / "Gerber.zip",
        bom_path=fab / "BOM.csv",
        cpl_path=fab / "CPL.csv",
        report_md_out=md,
        require_full_fab=True,
    )
    report = run_tapeout_signoff_file(project, **args)
    assert report["verdict"] == "PASS"
    expect("PASS")
    sidecar = Path(report["report_json"])
    sidecar.write_text("{}", encoding="utf-8")
    expect("UNMEASURED")
    sidecar.write_text(json.dumps(report), encoding="utf-8")
    cpl = fab / "CPL.csv"
    raw = cpl.read_bytes()
    cpl.write_bytes(raw + b"\n")
    expect("UNMEASURED")
    cpl.write_bytes(raw)
    (project / "changed.evar").write_text('{"dnp":["R1"]}')
    expect("UNMEASURED")
    failed = run_tapeout_signoff_file(project, **args)
    assert failed["exit_code"] == 1 and "`PASS`" in md.read_text(encoding="utf-8")
    expect("FAIL")


def test_cli_mcp_missing_and_failed(tmp_path, capsys, six_layer_board, fab6):
    project, _ = six_layer_board
    bundle, _, _ = fab6
    for code, extra, fields in [
        (2, [], {}),
        (
            1,
            ["--gerber", str(bundle["gerber_zip"]), "--bom", bundle["bom_csv"]],
            {"gerber_path": str(bundle["gerber_zip"]), "bom_path": bundle["bom_csv"]},
        ),
    ]:
        if code == 1:
            (project / "wrong.evar").write_text('{"dnp":["R1"]}')
        md = tmp_path / "mcp.md"
        capsys.readouterr()
        assert (
            main(
                [
                    "tapeout-signoff",
                    "--path",
                    str(project),
                    "--require-full-fab",
                    "--lvs-only",
                    *extra,
                ]
            )
            == code
        )
        cli = json.loads(capsys.readouterr().out)
        mcp = dispatch_tool(
            "eda_tapeout_signoff",
            {
                "project_path": str(project),
                "require_full_fab": True,
                "lvs_only": True,
                "report_md_out": str(md),
                **fields,
            },
        )
        full = json.loads(Path(mcp["report_json"]).read_text(encoding="utf-8"))
        for key in (
            "verdict",
            "exit_code",
            "eligible_for_release",
            "scope",
            "missing",
            "input_hashes",
        ):
            assert cli[key] == mcp[key] == full[key]
        assert mcp["finding_count"] == len(full["findings"])
        assert mcp["exit_code"] == code and "S4_CPL_POSE_AND_VARIANT" in mcp["missing"]
        assert "`UNMEASURED`" in md.read_text(encoding="utf-8")


def test_s01_s02_invalid_inputs_no_write(tmp_path, capsys):
    out = tmp_path / "unchanged.cir"
    out.write_text("existing")
    for name in ("--focus-net", "--stim-net"):
        assert main(["spice", "--project", str(CASE3), name, "NO_SUCH_NET", "--out", str(out)]) == 1
        cli = json.loads(capsys.readouterr().out)
        mcp = dispatch_tool(
            "eda_export_spice",
            {"project_path": str(CASE3), name[2:].replace("-", "_"): "NO_SUCH_NET"},
        )
        assert cli["error"] == mcp["error"] == "SPICE_UNKNOWN_NET"
        assert mcp["exit_code"] == 1
    empty = spice_gen.generate_spice_deck({"components": {}}, out_cir=out)
    assert empty["error"] == "SPICE_EMPTY_SLICE" and empty["exit_code"] == 1
    assert not empty["deck_text"] and out.read_text() == "existing"


@pytest.mark.parametrize("code", [None, 0, 1, "timeout"])
def test_s03_s04_process_is_not_measurement(code, monkeypatch, tmp_path, capsys):
    out = tmp_path / "test.cir"
    monkeypatch.setattr(
        spice_gen.shutil, "which", lambda _: "ngspice" if code is not None else None
    )

    def run(*args, **kwargs):
        if code == "timeout":
            raise subprocess.TimeoutExpired("ngspice", 30)
        return subprocess.CompletedProcess([], code, stdout="", stderr="")

    monkeypatch.setattr(spice_gen.subprocess, "run", run)
    args = {
        "project_path": str(CASE3),
        "out_cir": str(out),
        "focus_net": "MCU_ADC0",
        "run_ngspice": True,
    }
    expected = 1 if code == 1 else 2
    assert (
        main(
            [
                "spice",
                "--project",
                str(CASE3),
                "--out",
                str(out),
                "--focus-net",
                "MCU_ADC0",
                "--run-ngspice",
            ]
        )
        == expected
    )
    cli = json.loads(capsys.readouterr().out)
    mcp = dispatch_tool("eda_export_spice", args)
    assert cli["exit_code"] == mcp["exit_code"] == expected
    assert mcp["performance"] == "UNMEASURED" and not mcp["ok"]
    assert mcp["generation"] == "PASS" and (mcp["execution"] == "PASS") == (code == 0)
    assert "R_DUMMY" not in out.read_text(encoding="utf-8")
    deck = spice_gen.generate_spice_deck(extract_enet_from_project(CASE3))
    assert deck["passed"] and deck["performance"] == "UNMEASURED"


def test_engineering_score_reopens_faulty_output(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from evals import multi_model_bench as bench

    task = json.loads(Path("evals/tasks.json").read_text(encoding="utf-8"))["tasks"][0]
    called = [{"tool": k, "ok": True, "result": {"passed": True}} for k in task["required_tools"]]
    text = " ".join(task["answer_checks"])
    monkeypatch.setattr(bench, "REPO_ROOT", tmp_path)
    assert bench._score_task(task, called, text)["engineering"]["exit_code"] == 2
    shutil.copytree(CASE2 / "faulty_board", tmp_path / "out/eval_t1_authored")
    shutil.copytree(
        "examples/case1-555-typec-breath-led/board_eprj3",
        tmp_path / "examples/case1-555-typec-breath-led/board_eprj3",
    )
    report = bench._score_task(task, called, text)
    assert report["tool_passed"] and not report["passed"]
    assert report["engineering"]["verdict"] == "FAIL"


def test_runtime_metadata_and_dirty_state(tmp_path, monkeypatch):
    from agent_eda_flow import quality_gate

    module = tmp_path / "src/agent_eda_flow/quality_gate.py"
    module.parent.mkdir(parents=True)
    module.write_text("# clean")
    monkeypatch.setattr(quality_gate, "__file__", str(module))
    packaged = runtime_identity()
    assert packaged["git_commit"] is None and packaged["git_dirty"] is None
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "src"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "fixture",
        ],
        check=True,
    )
    clean = runtime_identity()
    module.write_text("# changed")
    dirty = runtime_identity()
    assert clean["git_dirty"] is False and dirty["git_dirty"] is True
    assert dirty["git_commit"] == clean["git_commit"]
    assert dirty["implementation_sha256"] != clean["implementation_sha256"]
    assert dirty["resource_sha256"] == clean["resource_sha256"]


def test_missing_node_cannot_pass(monkeypatch):
    from agent_eda_flow import eprj3_bridge

    def unavailable(*args, **kwargs):
        raise RuntimeError("node missing")

    monkeypatch.setattr(eprj3_bridge, "run_full_eprj3_gates", unavailable)
    report = run_tapeout_signoff_file(CASE2 / "fixed_board")
    assert report["verdict"] == "UNMEASURED" and "EPRJ3_TOOL" in report["missing"]
    assert report["summary"]["erc_errors"] is None


def test_design_scope_and_explicit_unsupported_input(tmp_path):
    project = CASE2 / "fixed_board"
    internal = run_tapeout_signoff_file(project, lvs_only=True)
    assert internal["verdict"] == "PASS" and "S2_5_INTERNAL_LVS" in internal["required_checks"]
    assert "S3_GERBER_ARTWORK_CONNECTIVITY" not in internal["required_checks"]
    missing = run_tapeout_signoff_file(project, gerber_path=tmp_path, lvs_only=True)
    assert missing["exit_code"] == 2 and "FAB_NO_FILES" in missing["missing"]
    unknown = run_tapeout_signoff_file(project, variant_name="NONEXISTENT_VARIANT", lvs_only=True)
    assert "S4_UNKNOWN_VARIANT" in unknown["missing"] and not unknown["passed"]
