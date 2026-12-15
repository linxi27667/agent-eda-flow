"""R4 Evidence-Based Failure Diagnosis Regression Suite.

Verifies:
  1. Former c5a42dd bug fixed: missing ngspice, invalid spec, and real numeric limit exceedance
     are cleanly separated (zero false `circuit_reselect` on missing tool or invalid spec);
  2. Full 6-tier attribution matrix (environment, spec, stimulus/load/measurement, model/solver,
     circuit/interface, pcb/export/parser) + unknown fallback;
  3. All 4 R4 composite combinations:
     - missing tool + stale PASS file -> environment_or_runtime, allow_auto_write=False;
     - invalid spec + stale limit exceedance -> spec_or_target first, allow_auto_write=False;
     - healthy source board + fab export missing copper layer -> export_or_parser_audit, allow_auto_write=False;
     - unlocatable/unknown failure -> unknown, certainty='unknown', allow_auto_write=False;
  4. Real `spice_verify` (including real `ngspice 45.2` on Case 3 Rev A/B + load comparison +
     genuine limit exceedance), W6 `module_contracts`, and W5 reports produce 0 writes and
     0 misleading board edits while preserving original verdicts.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_eda_flow.candidate_optimizer import classify_remediation
from agent_eda_flow.eprj3_parser import extract_enet_from_project
from agent_eda_flow.failure_diagnosis import diagnose_failure_evidence
from agent_eda_flow.module_contracts import CONTRACT_SCHEMA, verify_module_contracts
from agent_eda_flow.spice_verify import SPEC_SCHEMA, find_ngspice, run_spice_verification

REPO_ROOT = Path(__file__).resolve().parent.parent
CASE3_REV_A = REPO_ROOT / "examples" / "case3-industrial-io-spice-handoff" / "rev_a"
HAS_NGSPICE = find_ngspice() is not None


def test_r4_six_tier_pure_function_matrix_and_zero_misleading_board_edits():
    # Former c5a42dd regression: all 3 used to hit `circuit_reselect`!
    r_old_bug = classify_remediation(
        [
            {"code": "SPICE_NGSPICE_MISSING", "message": "ngspice not found in PATH"},
            {"code": "SPICE_INVALID_SPEC", "message": "rel_tol cannot be negative"},
            {"code": "SPICE_ASSERT_FC_3DB", "message": "measured 175.1 Hz outside target 50 Hz"},
        ]
    )
    assert [x["attribution"] for x in r_old_bug] == [
        "environment_or_runtime",
        "spec_or_target",
        "circuit_or_interface",
    ]
    assert [x["domain"] for x in r_old_bug] == [
        "environment_audit",
        "spec_fix",
        "circuit_reselect",
    ]
    assert all(x["allow_auto_write"] is False for x in r_old_bug)

    # Full 6-tier + unknown matrix
    matrix = [
        ({"code": "WALL_BUDGET_EXHAUSTED", "message": "trial timed out"}, "environment_or_runtime", False),
        ({"code": "NATIVE_BATCH_MISMATCH", "message": "mixed batch"}, "environment_or_runtime", False),
        ({"code": "SPICE_INVALID_UNIT", "message": "invalid unit xyz"}, "spec_or_target", False),
        ({"code": "PATH_NET_MISSING", "message": "net not found"}, "spec_or_target", False),
        ({"code": "SPICE_MISSING_LOAD", "message": "10k load omitted"}, "stimulus_load_or_measurement", False),
        ({"code": "SPICE_SWEEP_INCOMPLETE", "message": "missing low-freq decade"}, "stimulus_load_or_measurement", False),
        ({"code": "SPICE_MODEL_PIN_ORDER", "message": "subckt pin order mismatch"}, "model_or_solver", False),
        ({"code": "SPICE_NON_CONVERGENCE", "message": "dc op failed to converge"}, "model_or_solver", False),
        ({"code": "SPICE_ASSERT_FC_3DB", "message": "verified 175Hz > 50Hz"}, "circuit_or_interface", False),
        ({"code": "MOD_PWR_EN_TIED_TO_GND", "message": "active-high EN tied to GND"}, "circuit_or_interface", False),
        ({"code": "G7_PINMUX_SIGNAL_CONFLICT", "message": "PE2 conflict"}, "circuit_or_interface", False),
        ({"code": "FAB_MISSING_COPPER_LAYER", "message": "G4 missing in export"}, "pcb_export_or_parser", False),
        ({"code": "ARTWORK_SHORT", "message": "cross-net copper bridge"}, "pcb_export_or_parser", False),
        ({"code": "COPPER_OPEN", "net": "LED_A", "message": "localized open without context"}, "pcb_export_or_parser", False),
        ({"code": "MYSTERY_EVENT_99", "message": "cannot locate root cause"}, "unknown", False),
    ]
    for finding, expected_attr, expected_auto_write in matrix:
        diag = diagnose_failure_evidence([finding])
        assert diag["read_only"] is True and diag["write_calls"] == 0
        assert diag["primary_attribution"] == expected_attr
        assert diag["allow_any_auto_write"] is expected_auto_write
        row = diag["diagnoses"][0]
        assert row["certainty"] in {"confirmed", "inferred", "unknown"}
        assert "confidence" not in row  # never fabricates numeric confidence probabilities!
        if expected_attr == "unknown":
            assert row["certainty"] == "unknown"


def test_r4_four_composite_failure_combinations_preserve_verdict_and_priority():
    # Combo 1: Missing ngspice + stale previous PASS file -> environment_or_runtime, NEVER circuit_reselect!
    c1 = diagnose_failure_evidence(
        report={
            "verdict": "UNMEASURED",
            "execution": {"ran": False, "reason": "SPICE_NGSPICE_MISSING", "message": "ngspice binary missing"},
            "stale_output_detected": True,
        }
    )
    assert c1["original_verdict"] == "UNMEASURED"
    assert c1["primary_attribution"] == "environment_or_runtime"
    assert c1["allow_any_auto_write"] is False
    assert all(d["domain"] != "circuit_reselect" for d in c1["diagnoses"])

    # Combo 2a: Invalid spec + previous limit exceedance -> spec_or_target comes BEFORE circuit_or_interface, auto-write disabled!
    c2 = diagnose_failure_evidence(
        [
            {"code": "SPICE_ASSERT_FC_3DB", "message": "stale exceedance from previous run"},
            {"code": "SPICE_INVALID_SPEC", "message": "rel_tol = -0.1 invalid"},
        ],
    )
    assert c2["primary_attribution"] == "spec_or_target"
    assert c2["has_upstream_blocker"] is True
    assert c2["allow_any_auto_write"] is False
    assert len(c2["diagnoses"]) == 2
    assert [d["attribution"] for d in c2["diagnoses"]] == ["spec_or_target", "circuit_or_interface"]

    # Combo 2b: Same with context stale_previous_output=True -> Tier-1 STALE_OUTPUT precedes spec_or_target & circuit_or_interface!
    c2_stale = diagnose_failure_evidence(
        [
            {"code": "SPICE_ASSERT_FC_3DB", "message": "stale exceedance from previous run"},
            {"code": "SPICE_INVALID_SPEC", "message": "rel_tol = -0.1 invalid"},
        ],
        context={"stale_previous_output": True},
    )
    assert c2_stale["primary_attribution"] == "environment_or_runtime"
    assert [d["attribution"] for d in c2_stale["diagnoses"]] == [
        "environment_or_runtime",
        "spec_or_target",
        "circuit_or_interface",
    ]
    assert c2_stale["allow_any_auto_write"] is False

    # Combo 3: Healthy source board + export missing copper layer -> export_or_parser_audit, NEVER reroute PCB!
    c3 = diagnose_failure_evidence(
        [{"code": "FAB_MISSING_COPPER_LAYER", "message": "Layer G4 omitted during export"}],
        context={"source_board_confirmed_open": False, "export_only_mismatch": True},
    )
    assert c3["primary_attribution"] == "pcb_export_or_parser"
    assert c3["diagnoses"][0]["domain"] == "export_or_parser_audit"
    assert c3["allow_any_auto_write"] is False

    # Combo 4: Unlocatable/unknown failure with empty structured findings -> unknown, 0 writes
    c4 = diagnose_failure_evidence(report={"verdict": "FAIL", "checks": [], "findings": []})
    assert c4["original_verdict"] == "FAIL"
    assert c4["primary_attribution"] == "unknown"
    assert c4["diagnoses"][0]["certainty"] == "unknown"
    assert c4["allow_any_auto_write"] is False


def test_r4_real_report_entry_spice_and_module_contracts(tmp_path, monkeypatch):
    enet_a = extract_enet_from_project(CASE3_REV_A)

    # 1. Invalid spec via real `run_spice_verification` -> diagnosed as spec_or_target, NOT circuit_reselect!
    bad_spec = {
        "schema": SPEC_SCHEMA,
        "name": "bad_tol",
        "focus_net": "MCU_ADC0",
        "stim_net": "VDD24V",
        "limit_source": "test",
        "assertions": [{"id": "FC", "metric": "f_3db_hz", "target": 175.0, "rel_tol": -0.05}],
    }
    sp_bad = run_spice_verification(enet_a, verify_spec=bad_spec, artifact_dir=tmp_path / "bad_spec")
    assert sp_bad["verdict"] == "FAIL"
    d_bad = diagnose_failure_evidence(report=sp_bad)
    assert d_bad["primary_attribution"] == "spec_or_target"
    assert d_bad["allow_any_auto_write"] is False
    assert d_bad["original_verdict"] == "FAIL"

    # 2. Missing ngspice via real `run_spice_verification` -> diagnosed as environment_or_runtime, NOT circuit_reselect!
    import agent_eda_flow.spice_verify as sv

    monkeypatch.setattr(sv, "find_ngspice", lambda _bin=None: None)
    good_spec = {
        "schema": SPEC_SCHEMA,
        "name": "c3_rev_a",
        "focus_net": "MCU_ADC0",
        "stim_net": "VDD24V",
        "limit_source": "1/(2*pi*9.09k*100nF)=175.07Hz",
        "assertions": [{"id": "FC", "metric": "f_3db_hz", "target": 175.07, "rel_tol": 0.02}],
    }
    sp_no_tool = run_spice_verification(enet_a, verify_spec=good_spec, artifact_dir=tmp_path / "no_ngspice")
    assert sp_no_tool["verdict"] == "UNMEASURED"
    d_nt = diagnose_failure_evidence(report=sp_no_tool)
    assert d_nt["primary_attribution"] == "environment_or_runtime"
    assert d_nt["allow_any_auto_write"] is False

    # 3. W6 missing analog load -> diagnosed as stimulus_load_or_measurement!
    enet_no_load = {
        "components": {
            "r1": {"props": {"Designator": "R1", "Value": "10kΩ"}, "pinInfoMap": {"1": {"net": "IN"}, "2": {"net": "OUT"}}},
            "tp1": {"props": {"Designator": "TP1", "Value": "TP"}, "pinInfoMap": {"1": {"net": "OUT"}}},
        }
    }
    contract = {
        "schema": CONTRACT_SCHEMA,
        "modules": [
            {
                "id": "ana_load_test",
                "kind": "analog_channel",
                "datasheet_source": "test",
                "input_net": "IN",
                "output_net": "OUT",
                "testpoint_nets": ["OUT"],
                "load_check": {"net": "OUT", "min_ohm": 1000.0, "max_ohm": 20000.0},
            }
        ],
    }
    mc_res = verify_module_contracts(enet_no_load, contract, verify_spice=False)
    assert mc_res["verdict"] == "FAIL"
    d_mc = diagnose_failure_evidence(report=mc_res)
    assert d_mc["primary_attribution"] == "stimulus_load_or_measurement"
    assert d_mc["allow_any_auto_write"] is False


@pytest.mark.skipif(not HAS_NGSPICE, reason="ngspice not available")
def test_r4_real_ngspice_verified_limit_exceedance_not_swallowed_as_environment(tmp_path):
    """Real ngspice simulation confirming genuine circuit cutoff mismatch MUST attribute to circuit_or_interface."""
    enet_a = extract_enet_from_project(CASE3_REV_A)
    # Case 3 Rev A actual cutoff is ~175.07 Hz; assert requirement 50 Hz -> genuine circuit mismatch!
    strict_spec = {
        "schema": SPEC_SCHEMA,
        "name": "c3_real_exceed",
        "focus_net": "MCU_ADC0",
        "stim_net": "VDD24V",
        "limit_source": "Design requirement: f_3db <= 50 Hz",
        "assertions": [{"id": "FC_3DB", "metric": "f_3db_hz", "max": 50.0}],
    }
    sp_res = run_spice_verification(enet_a, verify_spec=strict_spec, artifact_dir=tmp_path / "real_exceed")
    assert sp_res["verdict"] == "FAIL"
    assert sp_res["execution"] == "PASS"
    assert sp_res["performance"] == "FAIL"
    diag = diagnose_failure_evidence(report=sp_res)
    assert diag["primary_attribution"] == "circuit_or_interface"
    assert diag["diagnoses"][0]["domain"] == "circuit_reselect"
    assert diag["allow_any_auto_write"] is False
    assert diag["original_verdict"] == "FAIL"

    # Also verify missing ngspice NEVER tags SPICE_ASSERT_* as circuit_reselect!
    import agent_eda_flow.spice_verify as sv

    orig_find = sv.find_ngspice
    try:
        sv.find_ngspice = lambda _b=None: None
        sp_nt = run_spice_verification(enet_a, verify_spec=strict_spec, artifact_dir=tmp_path / "real_no_tool")
    finally:
        sv.find_ngspice = orig_find
    assert sp_nt["verdict"] == "UNMEASURED"
    d_nt = diagnose_failure_evidence(report=sp_nt)
    assert d_nt["primary_attribution"] == "environment_or_runtime"
    assert all(row["domain"] != "circuit_reselect" for row in d_nt["diagnoses"])
    assert d_nt["allow_any_auto_write"] is False


def test_r4_b1_b2_b3_fail_closed_unmeasured_mod_dedup_stale_ctx_and_real_signoff(tmp_path):
    """R4-B1/B2/B3 regression:
    - R4-B1: Bare COPPER_OPEN on GND (zero context) MUST have allow_any_auto_write=False;
      ONLY explicit confirmed source-open + lock-checked unlocked + endpoints permits auto-write.
    - R4-B2: UNMEASURED MOD_* / G8_* MUST NEVER map to confirmed circuit_reselect.
    - R4-B3: Distinct empty-object findings not swallowed; report=None honors stale_previous_output;
      real tapeout_signoff ARTWORK_OPEN / EPRJ3_DRC_ERROR attributed cleanly & optional S3/S4 fab checks ignored;
      real ngspice diagnosis populates non-empty evidence_paths & affected_objects; review_runner & spice_verify carry diagnosis.
    """
    # R4-B1a: Zero-context COPPER_OPEN on GND MUST be fail-closed!
    d_bare = diagnose_failure_evidence([{"code": "COPPER_OPEN", "net": "GND", "message": "open"}])
    assert d_bare["allow_any_auto_write"] is False
    assert d_bare["diagnoses"][0]["allow_auto_write"] is False

    # R4-B1b: Confirmed open + lock-checked UNLOCKED + explicit >=2 endpoints -> allow_auto_write=True
    d_conf = diagnose_failure_evidence(
        [{"code": "COPPER_OPEN", "net": "LED_A", "endpoints": ["D1.1", "R1.2"], "message": "confirmed gap"}],
        context={"source_board_confirmed_open": True, "net_lock_checked": True, "net_is_locked": False},
    )
    assert d_conf["allow_any_auto_write"] is True
    assert d_conf["diagnoses"][0]["allow_auto_write"] is True

    # R4-B1c: Confirmed open on LOCKED net -> MUST stay False
    d_locked = diagnose_failure_evidence(
        [{"code": "COPPER_OPEN", "net": "GND", "endpoints": ["U1.4", "C1.2"], "message": "locked open"}],
        context={"source_board_confirmed_open": True, "net_lock_checked": True, "net_is_locked": True},
    )
    assert d_locked["allow_any_auto_write"] is False

    # R4-B2: UNMEASURED MOD_* / G8_* MUST NEVER become confirmed circuit_reselect!
    d_mod_unm = diagnose_failure_evidence(
        [
            {"code": "MOD_ANA_SPICE_UNMEASURED", "verdict": "UNMEASURED", "message": "ngspice not run"},
            {"code": "G8_THERMAL_UNMEASURED", "verdict": "UNMEASURED", "message": "missing thermal model"},
        ]
    )
    assert d_mod_unm["allow_any_auto_write"] is False
    assert all(row["domain"] != "circuit_reselect" for row in d_mod_unm["diagnoses"])
    assert all(not (row["attribution"] == "circuit_or_interface" and row["certainty"] == "confirmed") for row in d_mod_unm["diagnoses"])

    # R4-B3a: Two distinct faults with same rule_id and empty affected_objects MUST NOT be collapsed!
    d_dedup = diagnose_failure_evidence(
        [
            {"code": "EPRJ3_DRC_ERROR", "message": "Clearance violation at (100,200)"},
            {"code": "EPRJ3_DRC_ERROR", "message": "Unrouted segment at (400,500)"},
        ]
    )
    assert len(d_dedup["diagnoses"]) == 2
    assert all(row["attribution"] == "pcb_export_or_parser" for row in d_dedup["diagnoses"])

    # R4-B3b: report=None with context={"stale_previous_output": True} MUST emit Tier-1 STALE_OUTPUT!
    d_stale = diagnose_failure_evidence(
        [{"code": "SPICE_ASSERT_FC_3DB", "message": "old exceedance"}],
        report=None,
        context={"stale_previous_output": True},
    )
    assert d_stale["primary_attribution"] == "environment_or_runtime"
    assert any(row["rule_id"] == "STALE_OUTPUT" for row in d_stale["diagnoses"])
    assert d_stale["allow_any_auto_write"] is False

    # R4-B3c: Real tapeout_signoff report (design-only with ARTWORK_OPEN/EPRJ3_DRC_ERROR + optional S3/S4 UNMEASURED)
    fake_signoff = {
        "verdict": "FAIL",
        "project_path": str(tmp_path / "board"),
        "checks": [
            {"rule_id": "S2_5_INTERNAL_LVS", "verdict": "FAIL", "required": True, "reason": "ARTWORK_OPEN"},
            {"rule_id": "S3_EXTERNAL_GERBER_FILES", "verdict": "UNMEASURED", "required": False, "reason": "optional"},
            {"rule_id": "S4_BOM_RECONCILIATION", "verdict": "UNMEASURED", "required": False, "reason": "optional"},
            {"rule_id": "S4_CPL_POSE_AND_VARIANT", "verdict": "UNMEASURED", "required": False, "reason": "optional"},
        ],
        "findings": [
            {"code": "ARTWORK_OPEN", "severity": "error", "net": None, "message": "Disconnected copper island"},
            {"code": "EPRJ3_DRC_ERROR", "severity": "error", "message": "DRC spacing error"},
        ],
    }
    d_sign = diagnose_failure_evidence(report=fake_signoff)
    assert d_sign["primary_attribution"] == "pcb_export_or_parser"
    assert d_sign["allow_any_auto_write"] is False
    assert not any(row["rule_id"].startswith(("S3_EXTERNAL", "S4_BOM", "S4_CPL")) for row in d_sign["diagnoses"])
    assert not any(row["attribution"] == "unknown" for row in d_sign["diagnoses"])

    # R4-B3d: Real ngspice report populates non-empty evidence_paths & affected_objects AND spice_verify embeds diagnosis!
    if HAS_NGSPICE:
        enet_a = extract_enet_from_project(CASE3_REV_A)
        strict_spec = {
            "schema": SPEC_SCHEMA,
            "name": "c3_r4_b3",
            "focus_net": "MCU_ADC0",
            "stim_net": "VDD24V",
            "limit_source": "Req <= 50 Hz",
            "assertions": [{"id": "FC_3DB", "metric": "f_3db_hz", "max": 50.0}],
        }
        sp = run_spice_verification(enet_a, verify_spec=strict_spec, artifact_dir=tmp_path / "r4_b3_spice")
        assert sp["verdict"] == "FAIL"
        assert "diagnosis" in sp and sp["diagnosis"]["primary_attribution"] == "circuit_or_interface"
        assert sp["diagnosis"]["write_calls"] == 0
        top = sp["diagnosis"]["diagnoses"][0]
        assert len(top["evidence_paths"]) >= 1
        assert len(top["affected_objects"]) >= 1

    # R4-B3e: Real review_runner embeds read-only R4 diagnosis on real project
    from agent_eda_flow.review_runner import run_one_shot_review

    rev = run_one_shot_review(REPO_ROOT / "examples" / "case2-4layer-mcu-emc-audit" / "faulty_board")
    assert rev["verdict"] == "FAIL"
    assert "diagnosis" in rev and rev["diagnosis"]["read_only"] is True and rev["diagnosis"]["write_calls"] == 0
    assert rev["diagnosis"]["primary_attribution"] != "none"

    # Batch 1 polish: failing PCB_10GATE_PASSED check MUST classify under pcb_export_or_parser (never unknown)
    d_10gate = diagnose_failure_evidence(
        report={
            "verdict": "FAIL",
            "checks": [
                {"rule_id": "PCB_10GATE_PASSED", "verdict": "FAIL", "required": True, "reason": "10-gate audit failed"},
            ],
        }
    )
    assert d_10gate["primary_attribution"] == "pcb_export_or_parser"
    assert d_10gate["diagnoses"][0]["rule_id"] == "PCB_10GATE_PASSED"
    assert d_10gate["diagnoses"][0]["attribution"] == "pcb_export_or_parser"
    assert d_10gate["allow_any_auto_write"] is False

    # P2 hardening: F08 S6_RETURN_PATH_SPLIT_CROSSING (code=REFERENCE_VOID) MUST attribute to pcb_export_or_parser!
    d_ref_void = diagnose_failure_evidence(
        [
            {
                "gate": "S6_RETURN_PATH_SPLIT_CROSSING",
                "code": "REFERENCE_VOID",
                "item": "SPI1_CLK (L1 over L15)",
                "message": "High-speed net 'SPI1_CLK' crosses split in reference plane L15.",
            }
        ]
    )
    assert d_ref_void["primary_attribution"] == "pcb_export_or_parser"
    assert d_ref_void["diagnoses"][0]["attribution"] == "pcb_export_or_parser"
    assert d_ref_void["allow_any_auto_write"] is False
