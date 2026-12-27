"""W5 Multi-Candidate Optimizer: Lexicographic Dominance, Patch Guards, Drift Abort & A/B/C Benchmark."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from agent_eda_flow.candidate_optimizer import (
    VERIFICATION_PLAN_SCHEMA,
    classify_remediation,
    compare_candidates,
    guard_local_patch,
    load_verification_plan,
    optimize_board_candidates,
    run_ab_benchmark,
)
from agent_eda_flow.cli import main as cli_main
from agent_eda_flow.eprj3_bridge import get_vendor_eprj3_root, run_eprj3_script
from agent_eda_flow.mcp_server import dispatch_tool
from agent_eda_flow.pcb_writer import PcbPatch, PlacementUpdate, TrackSpec

CASE1_BOARD = Path("examples/case1-555-typec-breath-led/board_eprj3")


def _sample_metrics(**overrides) -> dict:
    base = {
        "geometry_sha256": "abc",
        "verdict": "PASS",
        "passed": True,
        "immutable_violations": [],
        "unrouted_required_nets": [],
        "unrouted_count": 0,
        "hard_errors": 0,
        "hard_error_codes": [],
        "worst_path_excess_mil": 0.0,
        "return_path_risk_count": 0,
        "critical_via_count": 4,
        "total_track_length_mil": 500.0,
        "warnings_total": 1,
    }
    base.update(overrides)
    return base


def test_lexicographic_hard_constraints_dominate_beauty_and_ties_keep_baseline():
    base = _sample_metrics(total_track_length_mil=500.0, critical_via_count=6, warnings_total=3)

    # Shorter track length CANNOT offset 1 hard error or immutable violation
    shorter_but_broken = _sample_metrics(
        passed=False, verdict="FAIL", hard_errors=1, hard_error_codes=["ARTWORK_SHORT"], total_track_length_mil=100.0, warnings_total=0
    )
    assert not compare_candidates(base, shorter_but_broken)["better"]
    assert compare_candidates(base, shorter_but_broken)["decision"] == "REJECT"

    immut_broken = _sample_metrics(immutable_violations=[{"code": "IMMUTABLE_LOCKED_REF_DRIFT", "ref": "J1"}], total_track_length_mil=100.0)
    assert compare_candidates(base, immut_broken)["reason"] == "IMMUTABLE_VIOLATION"

    # Tie within 5 mil epsilon keeps baseline
    tie_cand = _sample_metrics(total_track_length_mil=496.5, critical_via_count=6, warnings_total=3)
    assert not compare_candidates(base, tie_cand)["better"]
    assert compare_candidates(base, tie_cand)["reason"] == "TIE_WITHIN_EPSILON"

    # Genuine reduction in critical vias wins cleanly
    better_vias = _sample_metrics(total_track_length_mil=520.0, critical_via_count=4, warnings_total=3)
    assert compare_candidates(base, better_vias)["better"]
    assert compare_candidates(base, better_vias)["decision"] == "ACCEPT"

    # Starting from faulty baseline: intermediate progress allowed ONLY if 0 new error codes, stays non-deliverable!
    faulty_base = _sample_metrics(passed=False, verdict="FAIL", unrouted_count=3, hard_errors=3, hard_error_codes=["P0_UNROUTED_NET"])
    prog = _sample_metrics(passed=False, verdict="FAIL", unrouted_count=1, hard_errors=1, hard_error_codes=["P0_UNROUTED_NET"])
    res_prog = compare_candidates(faulty_base, prog)
    assert res_prog["better"] and res_prog["decision"] == "INTERMEDIATE_PROGRESS" and not res_prog["deliverable"]

    new_err = _sample_metrics(
        passed=False, verdict="FAIL", unrouted_count=1, hard_errors=2, hard_error_codes=["P0_UNROUTED_NET", "EPRJ3_DRC_ERROR"]
    )
    assert not compare_candidates(faulty_base, new_err)["better"]
    assert "INTRODUCED_NEW_HARD_ERRORS" in compare_candidates(faulty_base, new_err)["reason"]


def test_local_patch_guard_and_remediation_classification():
    # Bulk clear is forbidden on local candidate patches
    bad_clear = PcbPatch(clear_existing_tracks=True, clear_existing_pours=True)
    g1 = guard_local_patch(bad_clear)
    assert not g1["allowed"]
    assert {v["code"] for v in g1["violations"]} == {"PATCH_BULK_CLEAR_FORBIDDEN"}

    # Moving locked component or altering locked net is forbidden
    bad_lock = PcbPatch(
        placements={"J1": PlacementUpdate(100.0, 200.0)},
        tracks=[TrackSpec("CLK_24M", 1, 0, 0, 100, 0, 8)],
    )
    g2 = guard_local_patch(bad_lock, locked_refs={"J1"}, locked_nets={"CLK_24M"})
    assert not g2["allowed"]
    assert {v["code"] for v in g2["violations"]} == {"PATCH_LOCKED_REF_DRIFT", "PATCH_LOCKED_NET_MUTATION"}

    # Clean local patch passes
    ok_patch = PcbPatch(tracks=[TrackSpec("SIG_AUX", 1, 10, 10, 50, 10, 8)])
    assert guard_local_patch(ok_patch, locked_refs={"J1"}, locked_nets={"CLK_24M"})["allowed"]

    # Remediation triage never permits Gerber edits or constraint relaxation
    triaged = classify_remediation(
        [
            {"code": "ARTWORK_SHORT", "message": "bridge"},
            {"code": "P0_UNROUTED_NET", "message": "open"},
            {"code": "G7_PINMUX_SIGNAL_CONFLICT", "message": "PE2"},
            {"code": "SPICE_ASSERT_FC_3DB", "message": "cutoff"},
        ]
    )
    domains = [t["domain"] for t in triaged]
    assert domains == ["root_cause_audit", "local_reroute", "pinmux_reassign", "circuit_reselect"]
    assert all(t["forbid_gerber_edit"] and not t["allow_constraint_relaxation"] for t in triaged)


def test_verification_plan_validation():
    with pytest.raises(ValueError, match="schema"):
        load_verification_plan({"schema": "wrong", "source": "x"})
    with pytest.raises(ValueError, match="source"):
        load_verification_plan({"schema": VERIFICATION_PLAN_SCHEMA, "source": ""})
    vp = load_verification_plan(
        {
            "schema": VERIFICATION_PLAN_SCHEMA,
            "source": "Case1 engineering plan",
            "immutable": {"locked_refs": ["U1"], "preserve_outline": False},
            "paths": [{"id": "LED", "net": "LED_DRV"}],
            "budget": {"max_rounds": 2, "stall_rounds": 1},
        }
    )
    assert vp["immutable"]["locked_refs"] == ["U1"]
    assert vp["budget"]["max_rounds"] == 2


def test_optimize_board_candidates_replay_cli_mcp_and_drift_abort(tmp_path, capsys):
    # Copy Case 1 into isolated source dir so drift hook never touches repo examples
    src_copy = tmp_path / "case1_src"
    shutil.copytree(CASE1_BOARD, src_copy)

    vplan = {
        "schema": VERIFICATION_PLAN_SCHEMA,
        "source": "Case 1 555 LED verification plan",
        "immutable": {"preserve_outline": False},
        "paths": [{"id": "OUT_PATH", "net": "PWM_OUT"}],
        "budget": {"max_rounds": 2, "stall_rounds": 2, "max_wall_seconds": 60.0},
    }
    vplan_path = tmp_path / "vplan.json"
    vplan_path.write_text(json.dumps(vplan, indent=2), encoding="utf-8")

    # 1. CLI execution
    out_cli = tmp_path / "out_cli"
    rc = cli_main(
        [
            "auto-layout",
            "--legacy-auto",
            "--path",
            str(src_copy),
            "--out",
            str(out_cli),
            "--stackup",
            "JLC04161H-7628",
            "--optimize-candidates",
            "--verification-plan",
            str(vplan_path),
            "--max-rounds",
            "2",
        ]
    )
    cli_res = json.loads(capsys.readouterr().out)
    assert rc == 0 and cli_res["passed"] and cli_res["status"] == "DELIVERED"
    assert cli_res["selected"]["unrouted_count"] == 0
    assert cli_res["selected"]["paths"][0]["status"] == "MEASURED_ONLY"  # no limit_source -> never claims timing pass
    assert (out_cli / "typec_555_breath_led.eprj3").is_file()

    # 2. MCP execution matches CLI verdict & schema
    out_mcp = tmp_path / "out_mcp"
    mcp_res = dispatch_tool(
        "eda_auto_layout",
        {
            "allow_legacy_auto": True,
            "project_path": str(src_copy),
            "out_path": str(out_mcp),
            "stackup_code": "JLC04161H-7628",
            "optimize_candidates": True,
            "verification_plan": str(vplan_path),
            "max_rounds": 1,
        },
    )
    assert mcp_res["verdict"] == "PASS" and mcp_res["exit_code"] == 0
    assert mcp_res["selected"]["immutable_violations"] == []

    # 3. Pre-write source drift guard aborts overwrite without creating corrupted output
    out_drift = tmp_path / "out_drift"
    drift_res = optimize_board_candidates(
        src_copy,
        out_path=out_drift,
        stackup_code="JLC04161H-7628",
        max_rounds=1,
        simulate_drift_hook=lambda p: (p / "external_edit.evar").write_text('{"dnp":["R1"]}', encoding="utf-8"),
    )
    assert not drift_res["ok"] and drift_res["status"] == "DRIFT_ABORTED"
    assert drift_res["rolled_back"] is True
    assert not out_drift.exists()


def test_w5_same_budget_ab_benchmark_across_2l_4l_6l(tmp_path, six_layer_board):
    # 1. 2-layer board from official blink fixture
    blink_fixture = get_vendor_eprj3_root() / "test" / "fixtures" / "blink.json"
    b2 = tmp_path / "board_2l"
    res = run_eprj3_script("build", ["--design", str(blink_fixture), "--dir", str(b2)])
    assert res["ok"]

    # 2. 4-layer board from Case 1
    b4 = tmp_path / "board_4l"
    shutil.copytree(CASE1_BOARD, b4)

    # 3. 6-layer board from conftest fixture (strip existing copper tracks/vias/pours or run as-is)
    b6, _ = six_layer_board

    bench = run_ab_benchmark(
        [
            {"id": "blink_2l", "layers": 2, "project_path": str(b2), "stackup": "JLC-2L-1.6MM"},
            {"id": "case1_4l", "layers": 4, "project_path": str(b4), "stackup": "JLC04161H-7628"},
            {"id": "coupon_6l", "layers": 6, "project_path": str(b6), "stackup": "JLC06161H-3313"},
        ],
        seeds=(42, 43),
        max_wall_seconds=30.0,
    )
    assert bench["false_passes_total"] == 0
    assert bench["total_trials"] == 3 * 3 * 2  # 3 arms x 3 boards x 2 seeds
    for arm in ("arm_a_single", "arm_b_multi_seed", "arm_c_guided"):
        assert bench["summary_by_arm"][arm]["trials"] == 6
        assert bench["summary_by_arm"][arm]["false_passes"] == 0
