"""R5 Whole-Board Offline Orchestrator & Checkpoint/Resume Acceptance Suite.

Covers all 11 mandatory R5 acceptance scenarios plus lock conflict & 5-domain invalidation:
  1. Normal straight run (confirmed) vs interrupted-and-resumed run parity (excluding timestamps);
  2. Plan rejected -> zero builds/writes;
  3. Parameter changed after confirmation -> approval invalidated with plan_diff & re-confirm required;
  4. Partial assembly (3 channels declared, 2 present -> FAIL; unverified count -> UNMEASURED; neither promotes);
  5. Interrupt after module step + resume -> matches straight run;
  6. Interrupt mid-board-write -> partial .tmp cleaned, resumes cleanly without corruption;
  7. Report written without checkpoint -> detected & re-verified on resume;
  8. Double resume -> zero extra board writes & zero double budget billing;
  9. External input mutation (part value / pin / DNP / raw file) -> invalidates dependent steps;
 10. Corrupted artifact on disk -> SHA mismatch detected & step re-executed cleanly;
 11. Missing or stale release approval -> `eligible_for_release=False`, plus exact CLI/MCP parity.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_eda_flow.board_orchestrator import (
    PIPELINE_STEPS,
    build_plan_preview,
    make_plan_confirmation,
    make_release_approval,
    run_board_orchestration,
)
from agent_eda_flow.cli import main as cli_main
from agent_eda_flow.eprj3_bridge import get_vendor_eprj3_root, run_eprj3_script
from agent_eda_flow.mcp_server import dispatch_tool


def _make_blink_project(dest: Path) -> Path:
    fixture = get_vendor_eprj3_root() / "test" / "fixtures" / "blink.json"
    res = run_eprj3_script("build", ["--design", str(fixture), "--dir", str(dest)])
    assert res["ok"], res
    return dest


def _base_plan_config(**overrides) -> dict:
    cfg = {
        "plan_version": "1.0",
        "scope": "design_offline",
        "stackup": "JLC-2L-1.6MM",
        "modules": [
            {
                "id": "led_indicator",
                "required": True,
                "count": 1,
                "expected_instance_refs": ["D1"],
            }
        ],
        "interfaces": [{"name": "LED_DRV", "direction": "out", "domain": "5V"}],
        "power_domains": [{"net": "VCC", "voltage_v": 5.0}],
        "acceptance_limits": [{"id": "DRC_ZERO", "limit_source": "JLCPCB 2L standard"}],
        "budget": {"max_wall_seconds": 30.0, "max_cpu_seconds": 30.0, "max_rounds": 0},
        "allowed_edits": {"pcb_local_trace_only": True},
        "immutable": {"locked_refs": [], "locked_nets": []},
        "unresolved_items": [],
    }
    cfg.update(overrides)
    return cfg


def test_r5_confirmation_gates_rejection_param_drift_and_partial_assembly(tmp_path):
    proj = _make_blink_project(tmp_path / "blink_src")
    plan_cfg = _base_plan_config()

    # Reject in-tree run_dir immediately
    with pytest.raises(ValueError, match="strictly outside"):
        run_board_orchestration(proj, proj / "nested_run", plan_config=plan_cfg)

    # 1. Waiting confirmation / timeout -> zero build steps
    r_wait = run_board_orchestration(proj, tmp_path / "run_wait", plan_config=plan_cfg, confirmation=None)
    assert r_wait["status"] == "WAITING_CONFIRMATION"
    assert r_wait["verdict"] == "UNMEASURED"
    assert r_wait["completed_steps"] == []
    assert r_wait["budget_used"]["board_writes"] == 0

    preview = build_plan_preview(proj, plan_cfg)
    r_timeout = run_board_orchestration(
        proj,
        tmp_path / "run_timeout",
        plan_config=plan_cfg,
        confirmation=make_plan_confirmation(preview, decision="timeout"),
    )
    assert r_timeout["status"] == "WAITING_CONFIRMATION"
    assert r_timeout["blockers"][0]["code"] == "CONFIRMATION_TIMEOUT"

    # 2. Plan rejected -> abort with 0 builds
    r_rej = run_board_orchestration(
        proj,
        tmp_path / "run_rej",
        plan_config=plan_cfg,
        confirmation=make_plan_confirmation(preview, decision="rejected"),
    )
    assert r_rej["status"] == "REJECTED"
    assert r_rej["verdict"] == "FAIL"
    assert r_rej["completed_steps"] == []
    assert r_rej["budget_used"]["board_writes"] == 0

    # 3. Parameter changed AFTER confirmation -> old approval MUST NOT authorize new plan!
    old_confirm = make_plan_confirmation(preview, decision="approved")
    changed_cfg = _base_plan_config(stackup="JLC04161H-7628")
    r_drift = run_board_orchestration(
        proj,
        tmp_path / "run_param_drift",
        plan_config=changed_cfg,
        confirmation=old_confirm,
    )
    assert r_drift["status"] == "WAITING_CONFIRMATION"
    assert r_drift["blockers"][0]["code"] == "CONFIRMATION_PLAN_MISMATCH"
    assert r_drift["completed_steps"] == []

    # 4a. Partial assembly: declared 3 channels, only 2 present (D1, R1 exist; D99 missing) -> FAIL & no promotion!
    partial_cfg = _base_plan_config(
        modules=[
            {
                "id": "sense_channels",
                "required": True,
                "count": 3,
                "expected_instance_refs": ["D1", "R1", "D99"],
            }
        ]
    )
    p_part = build_plan_preview(proj, partial_cfg)
    assert p_part["partial_assembly_preview"]["missing_instances"] == ["D99"]
    r_part = run_board_orchestration(
        proj,
        tmp_path / "run_partial_fail",
        plan_config=partial_cfg,
        confirmation=make_plan_confirmation(p_part, decision="approved"),
        seed=43,
    )
    assert r_part["status"] == "BLOCKED"
    assert r_part["verdict"] == "FAIL"
    assert r_part["eligible_for_release"] is False
    assert "board_layout_and_verify" not in r_part["completed_steps"]

    # 4b. Unverified count -> UNMEASURED & no promotion!
    unver_cfg = _base_plan_config(
        modules=[
            {
                "id": "sense_channels",
                "required": True,
                "count": 3,
                "count_verified": False,
            }
        ]
    )
    p_unver = build_plan_preview(proj, unver_cfg)
    r_unver = run_board_orchestration(
        proj,
        tmp_path / "run_partial_unmeasured",
        plan_config=unver_cfg,
        confirmation=make_plan_confirmation(p_unver, decision="approved"),
        seed=43,
    )
    assert r_unver["status"] == "BLOCKED"
    assert r_unver["verdict"] == "UNMEASURED"
    assert r_unver["eligible_for_release"] is False
    assert "board_layout_and_verify" not in r_unver["completed_steps"]


def test_r5_straight_vs_resume_mid_write_uncheckpointed_double_resume_and_cli_mcp_parity(tmp_path, capsys):
    proj = _make_blink_project(tmp_path / "blink_src")
    plan_cfg = _base_plan_config()
    preview = build_plan_preview(proj, plan_cfg)
    confirm = make_plan_confirmation(preview, decision="approved")

    # 5a. Normal straight run (seed=43 passes blink cleanly!)
    straight_dir = tmp_path / "run_straight"
    r_straight = run_board_orchestration(
        proj,
        straight_dir,
        plan_config=plan_cfg,
        confirmation=confirm,
        seed=43,
    )
    assert r_straight["status"] == "COMPLETED"
    assert r_straight["verdict"] == "PASS"
    assert r_straight["completed_steps"] == list(PIPELINE_STEPS)
    # 11. Without release approval + native batch -> eligible_for_release MUST stay False!
    assert r_straight["eligible_for_release"] is False
    assert any(b["code"] == "RELEASE_APPROVAL_MISSING" for b in r_straight["blockers"])

    # Stale release approval for wrong revision MUST NOT authorize release
    stale_approval = make_release_approval(board_sha="deadbeef", revision="revOLD", approved=True)
    r_stale_rel = run_board_orchestration(
        proj,
        tmp_path / "run_stale_rel",
        plan_config=plan_cfg,
        confirmation=confirm,
        release_approval=stale_approval,
        revision="revA",
        seed=43,
    )
    assert r_stale_rel["eligible_for_release"] is False
    assert any(b["code"] == "RELEASE_APPROVAL_REVISION_MISMATCH" for b in r_stale_rel["blockers"])

    # 5b. Interrupt after module_and_interface_verify -> resume -> matches straight run (excluding timestamps!)
    resumed_dir = tmp_path / "run_resumed"
    r_int1 = run_board_orchestration(
        proj,
        resumed_dir,
        plan_config=plan_cfg,
        confirmation=confirm,
        seed=43,
        interrupt_after_step="module_and_interface_verify",
    )
    assert r_int1["status"] == "INTERRUPTED"
    assert r_int1["resume_point"] == "board_layout_and_verify"
    assert r_int1["completed_steps"] == ["plan_and_confirm", "input_snapshot", "module_and_interface_verify"]

    # 6. Simulate crash MID board write on resume attempt
    r_mid = run_board_orchestration(
        proj,
        resumed_dir,
        plan_config=plan_cfg,
        confirmation=confirm,
        seed=43,
        interrupt_mid_board_write=True,
    )
    assert r_mid["status"] == "INTERRUPTED"
    assert r_mid["resume_point"] == "board_layout_and_verify"
    assert (resumed_dir / "artifacts" / "board_candidate.tmp").exists()

    # 7. Simulate crash AFTER report write BEFORE checkpoint commit on `board_layout_and_verify`
    r_nocp = run_board_orchestration(
        proj,
        resumed_dir,
        plan_config=plan_cfg,
        confirmation=confirm,
        seed=43,
        interrupt_after_report_before_checkpoint_step="board_layout_and_verify",
    )
    assert r_nocp["status"] == "INTERRUPTED"
    assert r_nocp["recovered_from_incomplete_write"] is True
    assert not (resumed_dir / "artifacts" / "board_candidate.tmp").exists()
    assert (resumed_dir / "artifacts" / "board_layout_and_verify_report.json").is_file()
    assert not (resumed_dir / "checkpoints" / "board_layout_and_verify.json").is_file()

    # Now resume cleanly to completion
    r_final = run_board_orchestration(
        proj,
        resumed_dir,
        plan_config=plan_cfg,
        confirmation=confirm,
        seed=43,
    )
    assert r_final["status"] == "COMPLETED"
    assert r_final["verdict"] == "PASS"
    assert any(inv["reason"] == "UNCHECKPOINTED_REPORT_DETECTED" for inv in r_final["invalidated_steps"])
    assert r_final["reused_steps"] == ["plan_and_confirm", "input_snapshot", "module_and_interface_verify"]
    # Compare straight run vs resumed run (verdict, steps, step_verdicts, ledger, release gate — excluding timestamps!)
    assert r_final["verdict"] == r_straight["verdict"]
    assert r_final["completed_steps"] == r_straight["completed_steps"]
    assert r_final["step_verdicts"] == r_straight["step_verdicts"]
    assert r_final["ledger_summary"] == r_straight["ledger_summary"]
    assert r_final["eligible_for_release"] == r_straight["eligible_for_release"]

    # 8. Double resume -> ZERO executed steps, ZERO extra board writes, ZERO extra budget billing!
    writes_before = r_final["budget_used"]["board_writes"]
    wall_before = r_final["budget_used"]["wall_s"]
    cpu_before = r_final["budget_used"]["cpu_s"]
    r_double = run_board_orchestration(
        proj,
        resumed_dir,
        plan_config=plan_cfg,
        confirmation=confirm,
        seed=43,
    )
    assert r_double["status"] == "COMPLETED"
    assert r_double["executed_steps"] == []
    assert r_double["reused_steps"] == list(PIPELINE_STEPS)
    assert r_double["budget_used"]["board_writes"] == writes_before
    assert r_double["budget_used"]["wall_s"] == wall_before
    assert r_double["budget_used"]["cpu_s"] == cpu_before

    # 11b. Exact CLI vs MCP parity on `scope / next_step / blockers / resume_point`
    rc = cli_main(["workflow-check", "--path", str(proj), "--run-dir", str(resumed_dir)])
    cli_out = json.loads(capsys.readouterr().out)
    assert rc == 0
    mcp_out = dispatch_tool("eda_workflow_check", {"project_path": str(proj), "run_dir": str(resumed_dir)})
    for key in ("scope", "next_step", "blockers", "resume_point", "status", "verdict", "eligible_for_release"):
        assert cli_out["orchestration"][key] == mcp_out["orchestration"][key]


def test_r5_external_mutation_invalidation_corrupt_artifact_and_writer_lock(tmp_path):
    proj = _make_blink_project(tmp_path / "blink_mut")
    run_dir = tmp_path / "run_mut"
    plan_cfg = _base_plan_config()
    preview = build_plan_preview(proj, plan_cfg)
    confirm = make_plan_confirmation(preview, decision="approved")

    r1 = run_board_orchestration(proj, run_dir, plan_config=plan_cfg, confirmation=confirm, seed=43)
    assert r1["status"] == "COMPLETED" and r1["verdict"] == "PASS"

    # Single-writer lock conflict: active lockfile blocks concurrent writer cleanly
    lock_file = run_dir / ".writer.lock"
    lock_file.write_text('{"pid": 999999}', encoding="utf-8")
    try:
        r_lock = run_board_orchestration(proj, run_dir, plan_config=plan_cfg, confirmation=confirm, seed=43)
        assert r_lock["status"] == "LOCK_CONFLICT"
        assert r_lock["ok"] is False
    finally:
        lock_file.unlink(missing_ok=True)

    # 10. Corrupted artifact on disk -> SHA mismatch detected & rebuilt cleanly!
    rep_s4 = run_dir / "artifacts" / "board_layout_and_verify_report.json"
    rep_s4.write_text("{corrupted_bytes", encoding="utf-8")
    r_corrupt = run_board_orchestration(proj, run_dir, plan_config=plan_cfg, confirmation=confirm, seed=43)
    assert r_corrupt["status"] == "COMPLETED" and r_corrupt["verdict"] == "PASS"
    assert any(
        inv["step"] == "board_layout_and_verify" and "ARTIFACT_CORRUPTED" in inv["reason"]
        for inv in r_corrupt["invalidated_steps"]
    )
    assert "board_layout_and_verify" in r_corrupt["executed_steps"]
    assert "module_and_interface_verify" in r_corrupt["reused_steps"]

    # 9. External input mutation (DNP variant added) -> invalidates input_snapshot + module + board + fab!
    (proj / "dnp_override.evar").write_text(json.dumps({"dnp": ["R1"]}), encoding="utf-8")
    r_ext = run_board_orchestration(proj, run_dir, plan_config=plan_cfg, confirmation=confirm, seed=43)
    assert r_ext["status"] == "COMPLETED" and r_ext["verdict"] == "PASS"
    assert r_ext["reused_steps"] == ["plan_and_confirm"]
    assert "input_snapshot" in r_ext["executed_steps"]
    assert "module_and_interface_verify" in r_ext["executed_steps"]
    assert "board_layout_and_verify" in r_ext["executed_steps"]
    assert r_ext["input_fingerprints"]["spec_sha256"] != r1["input_fingerprints"]["spec_sha256"]
    assert r_ext["input_fingerprints"]["raw_files_sha"] != r1["input_fingerprints"]["raw_files_sha"]


def test_r5_b1_to_b5_step5_repair_locked_fail_candidate_hash_unverified_count_and_cli_exit(tmp_path, capsys):
    """R5-B1..B5 regression covering all 5 P0/High/Med Codex review counterexamples:
    - R5-B1: Real broken-trace board -> Step 4 FAIL -> Step 5 R4 diagnosis -> R3 apply_guarded_local_repair -> replay PASS (no TypeError, no hardcoded PASS!);
    - R5-B2: Locked refs/nets violated by optimizer (`blink`, lock D1/R1/LED_A, seed=46) -> orchestrator MUST return FAIL (never PASS!);
    - R5-B3: Overwriting `artifacts/board_candidate/pcb/PCB1.epcb2` with garbage MUST trigger ARTIFACT_CORRUPTED & rebuild;
    - R5-B4: Declaring 3 instances of `missing_buck_array` with no refs/prefix MUST return UNMEASURED (never PASS 3/3!);
    - R5-B5: Release approval scope mismatch rejected (`RELEASE_APPROVAL_SCOPE_MISMATCH`), and `workflow-check --run-dir <corrupt>` exits with code 2 (UNMEASURED), never 0.
    """
    import math
    import shutil

    from agent_eda_flow.candidate_optimizer import optimize_board_candidates
    from agent_eda_flow.pcb_writer import PcbPatch, TrackSpec

    proj = _make_blink_project(tmp_path / "blink_b15")

    # R5-B4: Declaring 3x `missing_buck_array` with no refs/prefix MUST NOT silently return PASS 3/3!
    unver_mod_cfg = _base_plan_config(
        modules=[{"id": "missing_buck_array", "required": True, "count": 3}]
    )
    p_b4 = build_plan_preview(proj, unver_mod_cfg)
    assert p_b4["partial_assembly_preview"]["verdict"] == "UNMEASURED"
    r_b4 = run_board_orchestration(
        proj,
        tmp_path / "run_r5_b4",
        plan_config=unver_mod_cfg,
        confirmation=make_plan_confirmation(p_b4, decision="approved"),
        seed=43,
    )
    assert r_b4["verdict"] == "UNMEASURED" and r_b4["status"] == "BLOCKED"

    # R5-B2: Exact Codex counterexample — lock D1, R1, LED_A on unrouted blink with seed=46 -> optimizer FAIL -> orchestrator MUST return FAIL!
    locked_cfg = _base_plan_config(immutable={"locked_refs": ["D1", "R1"], "locked_nets": ["LED_A"]})
    p_b2 = build_plan_preview(proj, locked_cfg)
    r_b2 = run_board_orchestration(
        proj,
        tmp_path / "run_r5_b2_locked_fail",
        plan_config=locked_cfg,
        confirmation=make_plan_confirmation(p_b2, decision="approved"),
        seed=46,
    )
    assert r_b2["verdict"] == "FAIL", f"Locked violation silently passed: {r_b2}"
    assert r_b2["ok"] is False and r_b2["eligible_for_release"] is False

    # R5-B1: Real end-to-end Step 5 local repair (broken LED_A track -> R4 diagnosis -> R3 local repair -> replay PASS!)
    routed_clean = tmp_path / "blink_routed_clean"
    assert optimize_board_candidates(proj, out_path=routed_clean, stackup_code="JLC-2L-1.6MM", seed=43, max_rounds=0)["verdict"] == "PASS"
    broken_board = tmp_path / "blink_broken_step5"
    shutil.copytree(routed_clean, broken_board)

    # Shorten longest LED_A track in half to create a genuine open circuit
    epcb = next(broken_board.rglob("*.epcb2"))
    lines = epcb.read_text(encoding="utf-8").splitlines()
    best_i, best_len = -1, -1.0
    for i, ln in enumerate(lines):
        if "||" not in ln:
            continue
        hs, rest = ln.split("||", 1)
        bs = rest[:-1] if rest.endswith("|") else rest
        if not bs.strip():
            continue
        h, b = json.loads(hs), json.loads(bs)
        if h.get("type") == "LINE" and b.get("netName") == "LED_A":
            sl = math.hypot(float(b["endX"]) - float(b["startX"]), float(b["endY"]) - float(b["startY"]))
            if sl > best_len:
                best_len, best_i = sl, i
    assert best_i >= 0
    hs, rest = lines[best_i].split("||", 1)
    tr = "|" if rest.endswith("|") else ""
    h, b = json.loads(hs), json.loads(rest[:-1] if tr else rest)
    sx, sy, old_ex, old_ey = float(b["startX"]), float(b["startY"]), float(b["endX"]), float(b["endY"])
    mx, my = round((sx + old_ex) / 2.0, 3), round((sy + old_ey) / 2.0, 3)
    b["endX"], b["endY"] = mx, my
    lines[best_i] = json.dumps(h, separators=(",", ":")) + "||" + json.dumps(b, separators=(",", ":")) + tr
    epcb.write_text("\n".join(lines) + "\n", encoding="utf-8")

    repair_patch = PcbPatch(tracks=[TrackSpec("LED_A", int(b["layerId"]), mx, my, old_ex, old_ey, float(b["width"]))])
    cfg_s5 = _base_plan_config(
        immutable={"locked_refs": [], "locked_nets": ["GND"]},
        allowed_repair_nets=["LED_A"],
    )
    p_s5 = build_plan_preview(broken_board, cfg_s5)
    run_s5 = tmp_path / "run_r5_b1_step5_repair"
    r_s5 = run_board_orchestration(
        broken_board,
        run_s5,
        plan_config=cfg_s5,
        confirmation=make_plan_confirmation(p_s5, decision="approved"),
        skip_layout=True,
        local_repair_patch=repair_patch,
    )
    assert r_s5["status"] == "COMPLETED"
    assert r_s5["verdict"] == "PASS"
    assert r_s5["step_verdicts"]["board_layout_and_verify"] == "FAIL"
    assert r_s5["step_verdicts"]["diagnose_and_local_repair"] == "PASS"
    assert r_s5["step_verdicts"]["independent_fab_and_release_gate"] == "PASS"
    s5_rep = json.loads((run_s5 / "artifacts" / "diagnose_and_local_repair_report.json").read_text(encoding="utf-8"))
    assert s5_rep["repair_attempted"] is True
    assert s5_rep["repair_result"]["accepted"] is True
    assert s5_rep["repair_result"]["replay_ok"] is True

    # R5-B3: Tampering with `artifacts/board_candidate/pcb/*.epcb2` MUST be caught on resume!
    cand_epcb = next((run_s5 / "artifacts" / "board_candidate").rglob("*.epcb2"))
    cand_epcb.write_text("CORRUPTED_GARBAGE_PCB_TEXT", encoding="utf-8")
    r_b3 = run_board_orchestration(
        broken_board,
        run_s5,
        plan_config=cfg_s5,
        confirmation=make_plan_confirmation(p_s5, decision="approved"),
        skip_layout=True,
        local_repair_patch=repair_patch,
    )
    assert any("ARTIFACT_CORRUPTED" in inv["reason"] for inv in r_b3["invalidated_steps"])
    assert "board_layout_and_verify" in r_b3["executed_steps"]
    assert r_b3["verdict"] == "PASS"

    # R5-B5a: Release approval with WRONG scope (`design_offline` instead of `fab_release`) MUST be rejected!
    cand_sha = json.loads((run_s5 / "artifacts" / "independent_fab_and_release_gate_report.json").read_text(encoding="utf-8"))["candidate_files_sha"]
    bad_scope_app = make_release_approval(board_sha=cand_sha, revision="revA", scope="design_offline", approved=True)
    r_b5_scope = run_board_orchestration(
        broken_board,
        tmp_path / "run_r5_b5_scope",
        plan_config=cfg_s5,
        confirmation=make_plan_confirmation(p_s5, decision="approved"),
        release_approval=bad_scope_app,
        revision="revA",
        skip_layout=True,
        local_repair_patch=repair_patch,
    )
    assert r_b5_scope["eligible_for_release"] is False
    assert any(b["code"] == "RELEASE_APPROVAL_SCOPE_MISMATCH" for b in r_b5_scope["blockers"])

    # R5-B5b: CLI `workflow-check --run-dir <corrupt>` MUST exit with code 2 (UNMEASURED), NEVER 0!
    corrupt_run = tmp_path / "run_corrupt_cli"
    corrupt_run.mkdir()
    (corrupt_run / "run_state.json").write_text("{corrupt_json", encoding="utf-8")
    rc_corrupt = cli_main(["workflow-check", "--path", str(proj), "--run-dir", str(corrupt_run)])
    cli_corrupt_out = json.loads(capsys.readouterr().out)
    assert cli_corrupt_out["orchestration"]["status"] == "CORRUPT_STATE"
    assert cli_corrupt_out["orchestration"]["verdict"] == "UNMEASURED"
    assert rc_corrupt == 2

    # CLI `workflow-check --run-dir <FAIL run>` MUST exit with code 1!
    rc_fail = cli_main(["workflow-check", "--path", str(proj), "--run-dir", str(tmp_path / "run_r5_b2_locked_fail")])
    _ = capsys.readouterr()
    assert rc_fail == 1
