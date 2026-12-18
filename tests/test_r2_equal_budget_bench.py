"""R2 Equal-Total-Budget Benchmark & Metering Verification Tests.

Covers:
  1. Process-tree metering self-tests:
     (a) wall-clock timeout hard kill (including child tree),
     (b) subprocess CPU accounting capturing child process CPU & enforcing CPU budget cap,
     (c) empty / missing output failing independent verification in denominator;
  2. Independent verifier negative controls: broken trace, wrong copper layer, mixed batch manifest,
     and unapproved `--release-check` staying non-deliverable;
  3. Common-budget anytime recomputation & 5% equal-CPU flag with uncompleted-replay tracking;
  4. Interleaved 4-arm (A0, A, B, C) benchmark strictly separating public vs held-out results with
     zero false passes on top of R1 `aef-pcb-geom-v2`.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

from agent_eda_flow.candidate_optimizer import (
    GEOMETRY_FINGERPRINT_VERSION,
    optimize_board_candidates,
)
from agent_eda_flow.eprj3_bridge import get_vendor_eprj3_root, run_eprj3_script
from agent_eda_flow.equal_budget_bench import (
    BENCHMARK_SCHEMA,
    recompute_anytime_at_budget,
    run_equal_budget_benchmark,
    run_metered_subprocess,
    run_negative_controls,
    verify_candidate_independently,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
ANALOG_DESIGN = REPO_ROOT / "examples" / "board-plan" / "analog-sense-design.json"
ANALOG_PLAN = REPO_ROOT / "examples" / "board-plan" / "analog-sense-plan.json"


def test_r2_metering_timeout_child_cpu_and_empty_output(tmp_path):
    # 1. Wall-clock timeout cleanly terminates parent + child process tree
    sleep_code = (
        "import subprocess, sys, time; "
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
        "time.sleep(30)"
    )
    m_to = run_metered_subprocess(
        [sys.executable, "-c", sleep_code],
        wall_budget_s=0.45,
        cpu_budget_s=10.0,
        poll_interval_s=0.05,
    )
    assert m_to["timed_out"] is True
    assert m_to["stop_reason"] == "WALL_BUDGET_EXHAUSTED"
    assert m_to["wall_s"] < 3.5

    # 2. Subprocess CPU accounting captures CHILD process CPU burn & enforces CPU budget
    child_burn = (
        "import subprocess, sys; "
        "subprocess.run([sys.executable, '-c', 'x=0\\nfor i in range(4500000): x+=i*i'], check=True)"
    )
    ru_f = tmp_path / "rusage_child.json"
    if sys.platform != "win32":
        child_burn += (
            f"; import json, resource; "
            f"r1=resource.getrusage(resource.RUSAGE_SELF); r2=resource.getrusage(resource.RUSAGE_CHILDREN); "
            f"open({str(ru_f)!r}, 'w').write(json.dumps({{'cpu_s': r1.ru_utime+r1.ru_stime+r2.ru_utime+r2.ru_stime}}))"
        )
    m_cpu = run_metered_subprocess(
        [sys.executable, "-c", child_burn],
        wall_budget_s=20.0,
        cpu_budget_s=20.0,
        poll_interval_s=0.02,
        rusage_file=ru_f,
    )
    assert m_cpu["returncode"] == 0
    assert m_cpu["metering_complete"] is True
    assert m_cpu["cpu_s"] > 0.05  # kernel accounted child CPU burn!
    if sys.platform == "win32":
        assert m_cpu["total_processes"] >= 2

    # Enforce tight CPU cap on heavy child CPU burn -> CPU_BUDGET_EXHAUSTED
    infinite_burn = "x=0\nwhile True:\n x=(x+1)&0xfffffff\n"
    m_cap = run_metered_subprocess(
        [sys.executable, "-c", infinite_burn],
        wall_budget_s=15.0,
        cpu_budget_s=0.25,
        poll_interval_s=0.03,
    )
    if sys.platform == "win32" or Path("/proc").is_dir():
        assert m_cap["cpu_exceeded"] is True
        assert m_cap["stop_reason"] == "CPU_BUDGET_EXHAUSTED"
        assert m_cap["cpu_s"] > 0.0
        assert m_cap["wall_s"] < 5.0

    # 3. Empty/missing output directory -> independent verifier returns FAIL (never PASS!)
    empty_out = tmp_path / "empty_candidate"
    empty_out.mkdir()
    blink_fixture = get_vendor_eprj3_root() / "test" / "fixtures" / "blink.json"
    blink_dir = tmp_path / "blink_base"
    assert run_eprj3_script("build", ["--design", str(blink_fixture), "--dir", str(blink_dir)])["ok"]
    v_empty = verify_candidate_independently(empty_out, baseline_dir=blink_dir)
    assert v_empty["independent_verdict"] == "FAIL"
    assert v_empty["independent_passed"] is False
    assert "EMPTY_OR_MISSING_OUTPUT" in v_empty["error_codes"]


def test_r2_independent_negative_controls_and_anytime_recompute(tmp_path):
    blink_fixture = get_vendor_eprj3_root() / "test" / "fixtures" / "blink.json"
    blink_src = tmp_path / "blink_src"
    assert run_eprj3_script("build", ["--design", str(blink_fixture), "--dir", str(blink_src)])["ok"]
    routed = tmp_path / "blink_routed"
    opt = optimize_board_candidates(blink_src, out_path=routed, stackup_code="JLC-2L-1.6MM", seed=43, max_rounds=0)
    assert opt["verdict"] == "PASS"

    # Negative controls: broken trace, wrong copper layer, mixed batch, unapproved release-check
    neg = run_negative_controls(routed, tmp_path / "neg_work")
    assert neg["all_negative_controls_passed"] is True
    assert neg["controls"]["broken_trace"]["caught"] is True
    assert neg["controls"]["wrong_layer"]["caught"] is True
    assert neg["controls"]["mixed_batch"]["caught"] is True
    assert neg["controls"]["unapproved_release_check"]["held_unmeasured_or_blocked"] is True

    # Anytime common-budget recomputation separates uncompleted replay trials honestly
    synth_trials = [
        {
            "task": "T1",
            "seed": 42,
            "arm": "B_multi_seed",
            "cpu_s": 2.0,
            "independent_verdict": "PASS",
            "candidates": [
                {"round": 0, "cum_proc_cpu_s": 1.0, "decision": "BASELINE", "metrics": {"passed": True, "total_track_length_mil": 500.0}},
                {"round": 1, "cum_proc_cpu_s": 1.8, "decision": "ACCEPT", "metrics": {"passed": True, "total_track_length_mil": 460.0}},
            ],
        },
        {
            "task": "T1",
            "seed": 42,
            "arm": "C_guided_preset",
            "cpu_s": 4.5,  # replay NOT completed within 2.5s cutoff!
            "independent_verdict": "PASS",
            "candidates": [
                {"round": 0, "cum_proc_cpu_s": 1.0, "decision": "BASELINE", "metrics": {"passed": True, "total_track_length_mil": 500.0}},
                {"round": 1, "cum_proc_cpu_s": 2.1, "decision": "ACCEPT", "metrics": {"passed": True, "total_track_length_mil": 430.0}},
            ],
        },
    ]
    anytime = recompute_anytime_at_budget(synth_trials, common_cpu_budget_s=2.5)
    assert anytime["summary_by_arm"]["B_multi_seed"]["deliverable_count"] == 1
    assert anytime["summary_by_arm"]["B_multi_seed"]["uncompleted_replay_count"] == 0
    assert anytime["summary_by_arm"]["C_guided_preset"]["deliverable_count"] == 0
    assert anytime["summary_by_arm"]["C_guided_preset"]["uncompleted_replay_count"] == 1
    assert "T1:s42" in anytime["summary_by_arm"]["C_guided_preset"]["uncompleted_replay_trials"]


def test_r2_interleaved_four_arm_public_and_held_out_separation(tmp_path):
    # 1 public board (blink_2l) + 1 held-out board (H1_analog_sense_4l), 1 seed x 4 arms = 8 real metered trials
    blink_fixture = get_vendor_eprj3_root() / "test" / "fixtures" / "blink.json"
    b_pub = tmp_path / "pub_blink"
    assert run_eprj3_script("build", ["--design", str(blink_fixture), "--dir", str(b_pub)])["ok"]

    b_held = tmp_path / "held_analog"
    assert run_eprj3_script("build", ["--design", str(ANALOG_DESIGN), "--dir", str(b_held)])["ok"]
    plan_copy = tmp_path / "analog_plan.json"
    shutil.copy2(ANALOG_PLAN, plan_copy)

    rep = run_equal_budget_benchmark(
        [
            {"id": "blink_2l", "group": "public", "project_path": str(b_pub), "stackup": "JLC-2L-1.6MM", "wall_budget_s": 12.0, "cpu_budget_s": 12.0},
            {
                "id": "H1_analog_sense_4l",
                "group": "held_out",
                "project_path": str(b_held),
                "stackup": "JLC04161H-7628",
                "board_plan": str(plan_copy),
                "auto_resize_board": False,
                "wall_budget_s": 12.0,
                "cpu_budget_s": 12.0,
            },
        ],
        work_root=tmp_path / "r2_run",
        seeds=(42,),
    )
    assert rep["schema"] == BENCHMARK_SCHEMA
    assert rep["geometry_version"] == GEOMETRY_FINGERPRINT_VERSION
    assert rep["false_passes_total"] == 0
    assert rep["task_provenance"]["H1_analog_sense_4l"]["prior_w5_exposure"] is True
    assert rep["task_provenance"]["H1_analog_sense_4l"]["unseen_holdout_verified"] is False
    assert rep["public_trials_count"] == 4
    assert rep["held_out_trials_count"] == 4
    assert rep["public_summary"] is not None and rep["held_out_summary"] is not None
    for tr in rep["trials"]:
        assert tr["metering_complete"] is True
        assert tr["cpu_s"] > 0.0 and tr["wall_s"] > 0.0
        assert tr["artifact_hash"] and tr["geometry_sha256"]
        assert tr["geometry_version"] == GEOMETRY_FINGERPRINT_VERSION
    by_key = {(t["task"], t["arm"]): t for t in rep["trials"]}
    # On blink_2l s=42: with v3.17 compact-2L interlayer GND pour anchoring, all 4 arms pass cleanly
    # (zero floating-pour S5 regressions) and A_first_pass stops early on FIRST_PASS_FOUND.
    for arm in ("A0_single_ref", "A_first_pass", "B_multi_seed", "C_guided_preset"):
        assert by_key[("blink_2l", arm)]["independent_verdict"] == "PASS"
    assert by_key[("blink_2l", "A_first_pass")]["stop_reason"] == "FIRST_PASS_FOUND"
    assert by_key[("blink_2l", "A_first_pass")]["attempts"] >= 1
    # On held-out H1_analog_sense_4l s=42: all 4 arms pass, and A_first_pass stops at attempt 1
    for arm in ("A0_single_ref", "A_first_pass", "B_multi_seed", "C_guided_preset"):
        assert by_key[("H1_analog_sense_4l", arm)]["independent_verdict"] == "PASS"
    assert by_key[("H1_analog_sense_4l", "A_first_pass")]["stop_reason"] == "FIRST_PASS_FOUND"
    assert by_key[("H1_analog_sense_4l", "A_first_pass")]["attempts"] == 1


def test_r2_b1_b2_b3_pipe_deadlock_posix_live_cpu_anytime_and_provenance(tmp_path):
    """R2-B1/B2/B3 regression:
    - R2-B1a: >200KB stdout+stderr subprocess MUST NOT deadlock on 64KB PIPE buffer.
    - R2-B1b: POSIX live /proc tree CPU sampler sums parent + children + reaped cutime/cstime accurately.
    - R2-B2a: Completed FAIL within budget (0.70s <= 2.5s) MUST NOT count as uncompleted_replay.
    - R2-B2b: Per-task cutoffs & unified process-tree candidate replay timestamps avoid cross-board crushing.
    - R2-B3: Explicit prior W5 exposure disclosure on H1/H2, fresh unseen holdout builder, frozen primary metric
      with error bound, and separated wirelength vs CPU comparisons.
    """
    # R2-B1a: Heavy stdout + stderr (>200KB each) must complete cleanly without PIPE deadlock!
    noisy_code = (
        "import sys; "
        "sys.stdout.write('A' * 220000 + '\\n'); sys.stdout.flush(); "
        "sys.stderr.write('B' * 220000 + '\\n'); sys.stderr.flush(); "
        "print('NOISY_DONE')"
    )
    m_noisy = run_metered_subprocess(
        [sys.executable, "-c", noisy_code],
        wall_budget_s=3.0,
        cpu_budget_s=10.0,
        poll_interval_s=0.05,
    )
    assert m_noisy["timed_out"] is False, f"Subprocess deadlocked on PIPE buffer: {m_noisy}"
    assert m_noisy["returncode"] == 0
    assert "NOISY_DONE" in m_noisy["stdout_tail"]

    # R2-B1b: POSIX live /proc tree sampler works on parent + child + reaped children (even with parens/spaces in comm)
    from agent_eda_flow.equal_budget_bench import _sample_posix_proc_tree_cpu

    mock_proc = tmp_path / "mock_proc"
    # /proc/<pid>/stat format: pid (comm) state ppid pgrp session tty_nr tpgid flags minflt cminflt majflt cmajflt utime stime cutime cstime ...
    for pid, comm, ppid, pgrp, ut, st, cut, cst in (
        (100, "python3 worker", 1, 100, 120, 30, 50, 10),     # root: self=150, reaped_children=60
        (101, "node (eprj3)", 100, 100, 80, 20, 0, 0),        # active child in tree: self=100
        (200, "unrelated", 1, 200, 9999, 9999, 0, 0),         # unrelated process: MUST NOT be counted!
    ):
        d = mock_proc / str(pid)
        d.mkdir(parents=True)
        # fields after "(comm) ": state(0) ppid(1) pgrp(2) sess(3) tty(4) tpgid(5) flags(6) minflt(7) cminflt(8) majflt(9) cmajflt(10) utime(11) stime(12) cutime(13) cstime(14)
        stat_line = f"{pid} ({comm}) S {ppid} {pgrp} {pgrp} 0 -1 0 0 0 0 0 {ut} {st} {cut} {cst} 20 0 1 0 100\n"
        (d / "stat").write_text(stat_line, encoding="utf-8")

    cpu_s, n_procs = _sample_posix_proc_tree_cpu(100, proc_root=mock_proc, clk_tck=100.0)
    assert cpu_s is not None
    assert abs(cpu_s - 3.10) < 1e-6  # (120+30+50+10 + 80+20) / 100 = 3.10s
    assert n_procs == 2

    # R2-B2a & R2-B2b: Completed FAIL within budget MUST NOT be counted as uncompleted_replay;
    # per-task cutoffs evaluate each board independently with unified cum_tree_cpu_s!
    from agent_eda_flow.equal_budget_bench import _summarize_group

    mixed_trials = [
        # Small board: A0 finishes FAIL in 0.70s; B finishes PASS in 1.8s; C finishes PASS in 2.2s (round 0 replayed at 1.1s!)
        {
            "task": "small_2l",
            "seed": 42,
            "arm": "A0_single_ref",
            "cpu_s": 0.70,
            "wall_s": 0.80,
            "attempts": 1,
            "verdict": "FAIL",
            "independent_verdict": "FAIL",
            "timed_out": False,
            "cpu_exceeded": False,
            "total_track_length_mil": None,
            "via_count": None,
            "worst_path": None,
            "candidates": [
                {"round": 0, "cum_tree_cpu_s": 0.65, "decision": "BASELINE", "metrics": {"passed": False}},
            ],
        },
        {
            "task": "small_2l",
            "seed": 42,
            "arm": "B_multi_seed",
            "cpu_s": 1.80,
            "wall_s": 2.00,
            "attempts": 2,
            "verdict": "PASS",
            "independent_verdict": "PASS",
            "timed_out": False,
            "cpu_exceeded": False,
            "total_track_length_mil": 500.0,
            "via_count": 2,
            "worst_path": 120.0,
            "candidates": [
                {"round": 0, "cum_tree_cpu_s": 0.90, "replay_verified": True, "replay_completed_tree_cpu_s": 1.05, "decision": "BASELINE", "metrics": {"passed": True, "total_track_length_mil": 520.0}},
                {"round": 1, "cum_tree_cpu_s": 1.65, "replay_verified": True, "replay_completed_tree_cpu_s": 1.78, "decision": "ACCEPT", "metrics": {"passed": True, "total_track_length_mil": 500.0}},
            ],
        },
        {
            "task": "small_2l",
            "seed": 42,
            "arm": "C_guided_preset",
            "cpu_s": 2.20,
            "wall_s": 2.40,
            "attempts": 2,
            "verdict": "PASS",
            "independent_verdict": "PASS",
            "timed_out": False,
            "cpu_exceeded": False,
            "total_track_length_mil": 480.0,
            "via_count": 3,
            "worst_path": 110.0,
            "candidates": [
                {"round": 0, "cum_tree_cpu_s": 0.95, "replay_verified": True, "replay_completed_tree_cpu_s": 1.10, "decision": "BASELINE", "metrics": {"passed": True, "total_track_length_mil": 510.0}},
                {"round": 1, "cum_tree_cpu_s": 2.05, "replay_verified": True, "replay_completed_tree_cpu_s": 2.18, "decision": "ACCEPT", "metrics": {"passed": True, "total_track_length_mil": 480.0}},
            ],
        },
        # Large board: needs ~10s (must NOT be crushed by small_2l's 1.80s cutoff!)
        {
            "task": "large_4l",
            "seed": 42,
            "arm": "B_multi_seed",
            "cpu_s": 9.80,
            "wall_s": 10.5,
            "attempts": 2,
            "verdict": "PASS",
            "independent_verdict": "PASS",
            "timed_out": False,
            "cpu_exceeded": False,
            "total_track_length_mil": 2400.0,
            "via_count": 10,
            "worst_path": 400.0,
            "candidates": [
                {"round": 0, "cum_tree_cpu_s": 5.00, "replay_verified": True, "replay_completed_tree_cpu_s": 5.40, "decision": "BASELINE", "metrics": {"passed": True, "total_track_length_mil": 2500.0}},
                {"round": 1, "cum_tree_cpu_s": 9.30, "replay_verified": True, "replay_completed_tree_cpu_s": 9.75, "decision": "ACCEPT", "metrics": {"passed": True, "total_track_length_mil": 2400.0}},
            ],
        },
        {
            "task": "large_4l",
            "seed": 42,
            "arm": "C_guided_preset",
            "cpu_s": 10.40,
            "wall_s": 11.0,
            "attempts": 2,
            "verdict": "PASS",
            "independent_verdict": "PASS",
            "timed_out": False,
            "cpu_exceeded": False,
            "total_track_length_mil": 2300.0,
            "via_count": 12,
            "worst_path": 390.0,
            "candidates": [
                {"round": 0, "cum_tree_cpu_s": 5.10, "replay_verified": True, "replay_completed_tree_cpu_s": 5.50, "decision": "BASELINE", "metrics": {"passed": True, "total_track_length_mil": 2450.0}},
                {"round": 1, "cum_tree_cpu_s": 9.95, "replay_verified": True, "replay_completed_tree_cpu_s": 10.35, "decision": "ACCEPT", "metrics": {"passed": True, "total_track_length_mil": 2300.0}},
            ],
        },
    ]
    grp = _summarize_group(mixed_trials, ("A0_single_ref", "B_multi_seed", "C_guided_preset"))
    anytime = grp["common_budget_recompute"]
    assert anytime["common_cpu_budget_by_task"]["small_2l"] == 1.8
    assert anytime["common_cpu_budget_by_task"]["large_4l"] == 9.8
    # A0 finished FAIL at 0.70s <= 1.8s -> completed_fail_count=1, uncompleted_replay_count=0!
    assert anytime["summary_by_arm"]["A0_single_ref"]["completed_fail_count"] == 1
    assert anytime["summary_by_arm"]["A0_single_ref"]["uncompleted_replay_count"] == 0
    # Both B and C have deliverable verified candidates at per-task cutoffs on BOTH boards!
    assert anytime["summary_by_arm"]["B_multi_seed"]["deliverable_count"] == 2
    assert anytime["summary_by_arm"]["C_guided_preset"]["deliverable_count"] == 2
    assert anytime["summary_by_arm"]["C_guided_preset"]["uncompleted_replay_count"] == 0
    # R2-B3: separated wirelength vs CPU comparisons in matched_pairs
    pair_bc = grp["matched_pairs"]["B_multi_seed__vs__C_guided_preset"]
    assert "wirelength_comparison" in pair_bc and "cpu_comparison" in pair_bc
    assert "cpu_delta_s" in pair_bc["cpu_comparison"] and "wirelength_delta_mil" in pair_bc["wirelength_comparison"]

    # R2-B3: Fresh unseen holdout board builder + prior W5 exposure disclosure
    from agent_eda_flow.equal_budget_bench import build_fresh_r2_holdout_boards

    fresh_tasks = build_fresh_r2_holdout_boards(tmp_path / "fresh_holdouts")
    assert len(fresh_tasks) >= 1
    rep_fresh = run_equal_budget_benchmark(
        [fresh_tasks[0]],
        work_root=tmp_path / "r2_fresh_run",
        seeds=(42,),
        arms=("A0_single_ref", "A_first_pass"),
    )
    assert rep_fresh["false_passes_total"] == 0
    assert rep_fresh["primary_metric_protocol"]["primary_metric"] == "time_to_independent_pass_cpu_s"
    assert rep_fresh["primary_metric_protocol"]["error_bound_pct"] > 0
    prov = rep_fresh["task_provenance"][fresh_tasks[0]["id"]]
    assert prov["prior_w5_exposure"] is False
    assert prov["unseen_holdout_verified"] is True
