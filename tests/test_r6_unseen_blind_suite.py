"""R6 Unseen Multi-Domain Complex Board Rehearsal & Sealed Blind-Suite Verification.

Verifies on a fresh multi-domain 4-layer board (`Aquila_MultiDomain_DAQ_4L`, zero overlap with
R2/W3/Case1-4/MixDeck-H7):
  - Baseline + 2 semantically equivalent variants (full refdes bijection + consistent net rename): 0 false rejects;
  - All 6 cross-module fault classes + 1 composite 3-domain fault: 100% detection & rule localization, 0 false passes;
  - Missing-evidence input (missing datasheet_source / missing native fab batch): strictly UNMEASURED (never PASS,
    never counted as detected fault);
  - Honest scope labeling: `suite_kind == "public_rehearsal"`, `independent_blind_test_status == "UNMEASURED"`.
"""

from __future__ import annotations

from agent_eda_flow.blind_suite import BLIND_SUITE_SCHEMA, run_sealed_blind_rehearsal


def test_r6_unseen_multidomain_sealed_rehearsal_100pct_localization_zero_false_pass(tmp_path):
    rep = run_sealed_blind_rehearsal(tmp_path / "r6_aquila")
    assert rep["schema"] == BLIND_SUITE_SCHEMA
    assert rep["suite_kind"] == "public_rehearsal"
    assert rep["independent_blind_test_status"] == "UNMEASURED"
    assert rep["design_scope_only"] is True
    assert rep["total_cases"] == 12
    assert rep["false_passes"] == 0
    assert rep["false_rejects"] == 0
    assert rep["faults_total"] == 8
    assert rep["faults_detected_and_localized"] == 8
    assert rep["fault_detection_recall"] == 1.0
    assert rep["unmeasured_total"] == 1
    assert rep["unmeasured_honest"] == 1
    assert rep["all_expectations_met"] is True
    assert (tmp_path / "r6_aquila" / "sealed_answers.json").is_file()
    assert (tmp_path / "r6_aquila" / "first_run_scorecard.json").is_file()


def test_r6_b1_b2_b3_single_source_eprj3_f05_track_delete_ref_split_and_target_scoring(tmp_path):
    """R6-B1/B2/B3 regression:
    - R6-B1: Aquila baseline MUST be ONE real multi-domain 4L .eprj3 (no 5-part dummy PCB disconnected
      from Python-dict enet); C01/C02/F01..F08 ALL run joint module+PCB verification on that .eprj3!
    - R6-B2: F05 deletes >0 real JSON LINE tracks in .epcb2 and triggers BOTH ARTWORK_OPEN & ARTWORK_SHORT;
      F08 injects a real L2 reference-plane split under a high-speed net and triggers S6_RETURN_PATH_SPLIT_CROSSING.
    - R6-B3: Scoring MUST verify expected_target hit (wrong target fails localization even when rule_id matches)
      and expose external blind bundle evaluator.
    """
    from agent_eda_flow.blind_suite import (
        build_aquila_multidomain_baseline,
        evaluate_sealed_blind_bundle,
    )
    from agent_eda_flow.eprj3_parser import extract_enet_from_project

    # R6-B1: Baseline .eprj3 itself MUST contain all 4 real domains (Buck TPS54360, MCU STM32, Dual OpAmp, 2x EL357N)!
    base = build_aquila_multidomain_baseline(tmp_path / "base_check")
    extracted = extract_enet_from_project(base["pcb_dir"])
    mpns = " ".join((c.get("props") or {}).get("Manufacturer Part", "") for c in extracted["components"].values()).upper()
    assert len(extracted["components"]) >= 30, f"Dummy small PCB detected ({len(extracted['components'])} parts)"
    assert "TPS54360" in mpns
    assert "STM32" in mpns
    assert "EL357" in mpns
    assert any(tok in mpns for tok in ("LM358", "OPA2134"))

    # Full rehearsal checks R6-B1 (joint_verified on every case), R6-B2 (F05 deleted_tracks>0 + OPEN+SHORT + F08 ref split),
    # and R6-B3 (target_localized=True on all fault cases).
    rep = run_sealed_blind_rehearsal(tmp_path / "r6_full")
    assert rep["suite_kind"] == "public_rehearsal"
    assert rep["independent_blind_test_status"] == "UNMEASURED"
    assert rep["single_source_eprj3"] is True
    by_id = {row["case_id"]: row for row in rep["scorecard"]}

    # Every case MUST have run BOTH module_contracts AND tapeout_signoff on the same .eprj3!
    for cid, row in by_id.items():
        assert row.get("ran_module_contracts") is True, f"{cid} skipped module_contracts"
        assert row.get("ran_pcb_signoff") is True, f"{cid} skipped pcb_signoff"

    # R6-B2a: F05 actually deleted >0 tracks and detected BOTH open & short!
    f05 = by_id["F05_board_copper_open_and_short"]
    assert f05["deleted_tracks_count"] > 0
    assert "ARTWORK_OPEN" in f05["observed_rules"]
    assert "ARTWORK_SHORT" in f05["observed_rules"]
    assert f05["target_localized"] is True

    # R6-B2b: F08 dedicated reference-plane split crossing sample!
    assert "F08_ref_plane_split_crossing" in by_id
    f08 = by_id["F08_ref_plane_split_crossing"]
    assert f08["actual_verdict"] == "FAIL"
    assert any(r in f08["observed_rules"] for r in ("S6_RETURN_PATH_SPLIT_CROSSING", "REFERENCE_VOID"))
    assert f08["target_localized"] is True

    # R6-B3: Target mismatch MUST fail localization (0 credit even when rule_id matches!)
    wrong_target_eval = evaluate_sealed_blind_bundle(
        cases_inputs=[
            {
                "case_id": "EXT_WRONG_TARGET",
                "kind": "single_fault",
                "pcb_dir": base["pcb_dir"],
                "contract": base["contract"],
                "firmware_path": base["firmware_path"],
                "strict_freshness": False,
                "injected_findings_override_for_test": [
                    {"code": "MOD_PWR_WRONG_DOMAIN", "item": "U99_WRONG", "message": "Wrong domain on U99_WRONG"}
                ],
            }
        ],
        answer_key={
            "EXT_WRONG_TARGET": {
                "expected_verdict": "FAIL",
                "expected_rules": ["MOD_PWR_WRONG_DOMAIN"],
                "expected_target": "U30",
            }
        },
        work_dir=tmp_path / "ext_wrong_target",
        suite_kind="external_blind",
    )
    row_wt = wrong_target_eval["scorecard"][0]
    assert row_wt["rules_localized"] is True
    assert row_wt["target_localized"] is False
    assert row_wt["matched_expectation"] is False
    assert wrong_target_eval["faults_detected_and_localized"] == 0

    # P2 hardening: unrelated finding mentioning U30 (e.g. S4_SILK_OVER_PAD) MUST NOT cross-credit MOD_PWR_WRONG_DOMAIN on U99_WRONG!
    cross_talk_eval = evaluate_sealed_blind_bundle(
        cases_inputs=[
            {
                "case_id": "EXT_CROSS_FINDING_SPOOF",
                "kind": "single_fault",
                "pcb_dir": base["pcb_dir"],
                "contract": base["contract"],
                "firmware_path": base["firmware_path"],
                "strict_freshness": False,
                "injected_findings_override_for_test": [
                    {"code": "MOD_PWR_WRONG_DOMAIN", "item": "U99_WRONG", "message": "Wrong domain on U99_WRONG"},
                    {"code": "S4_SILK_OVER_PAD", "gate": "S4_SILK_OVER_PAD", "item": "U30", "message": "Silk overlap on U30"},
                ],
            }
        ],
        answer_key={
            "EXT_CROSS_FINDING_SPOOF": {
                "expected_verdict": "FAIL",
                "expected_rules": ["MOD_PWR_WRONG_DOMAIN"],
                "expected_target": "U30",
            }
        },
        work_dir=tmp_path / "ext_cross_spoof",
        suite_kind="external_blind",
    )
    row_ct = cross_talk_eval["scorecard"][0]
    assert row_ct["rules_localized"] is True
    assert row_ct["target_localized"] is False
    assert row_ct["matched_expectation"] is False
    assert cross_talk_eval["faults_detected_and_localized"] == 0
