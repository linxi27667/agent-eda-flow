"""Independent granular counterexample tests from the 2026-12-15 audit (W6 -> W5 -> W4)."""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path

import pytest

from agent_eda_flow.candidate_optimizer import (
    VERIFICATION_PLAN_SCHEMA,
    load_verification_plan,
    optimize_board_candidates,
)
from agent_eda_flow.cli import main as cli_main
from agent_eda_flow.eprj3_parser import extract_enet_from_project
from agent_eda_flow.mcp_server import dispatch_tool
from agent_eda_flow.module_contracts import CONTRACT_SCHEMA, verify_module_contracts
from agent_eda_flow.spice_verify import (
    SPEC_SCHEMA,
    evaluate_assertions,
    find_ngspice,
    run_monte_carlo,
    run_spice_verification,
    run_tolerance_corners,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
CASE1 = REPO_ROOT / "examples" / "case1-555-typec-breath-led" / "board_eprj3"
CASE3_A = REPO_ROOT / "examples" / "case3-industrial-io-spice-handoff" / "rev_a"


def _make_paired_filter_enet(*, split_ch2: bool = False, split_both: bool = False) -> dict:
    """Two-channel series-R + shunt-C filter matching the 2026-12-15 W6 audit counterexample."""
    r2_in = "SPLIT1" if split_both else "MID1"
    c2_in = "SPLIT1" if split_both else "MID1"
    r6_in = "SPLIT2" if (split_ch2 or split_both) else "MID2"
    c4_in = "SPLIT2" if (split_ch2 or split_both) else "MID2"
    parts = [
        ("c1", "R1", "5.1kΩ", "0603WAF5101T5E", "C23189", "R0603", {"1": "IN1", "2": "MID1"}),
        ("c2", "R2", "5.1kΩ", "0603WAF5101T5E", "C23189", "R0603", {"1": r2_in, "2": "OUT1"}),
        ("c3", "C1", "100nF", "CC0603KRX7R9BB104", "C14663", "C0603", {"1": "MID1", "2": "GND"}),
        ("c4", "C2", "10uF", "CL10A106KP8NNNC", "C19702", "C0603", {"1": c2_in, "2": "GND"}),
        ("c5", "R3", "100kΩ", "0603WAF1003T5E", "C25803", "R0603", {"1": "IN1", "2": "GND"}),
        ("c6", "R4", "10kΩ", "0603WAF1002T5E", "C25804", "R0603", {"1": "OUT1", "2": "GND"}),
        ("c7", "R5", "5.1kΩ", "0603WAF5101T5E", "C23189", "R0603", {"1": "IN2", "2": "MID2"}),
        ("c8", "R6", "5.1kΩ", "0603WAF5101T5E", "C23189", "R0603", {"1": r6_in, "2": "OUT2"}),
        ("c9", "C3", "100nF", "CC0603KRX7R9BB104", "C14663", "C0603", {"1": "MID2", "2": "GND"}),
        ("c10", "C4", "10uF", "CL10A106KP8NNNC", "C19702", "C0603", {"1": c4_in, "2": "GND"}),
        ("c11", "R7", "100kΩ", "0603WAF1003T5E", "C25803", "R0603", {"1": "IN2", "2": "GND"}),
        ("c12", "R8", "10kΩ", "0603WAF1002T5E", "C25804", "R0603", {"1": "OUT2", "2": "GND"}),
    ]
    return {
        "components": {
            cid: {
                "props": {
                    "Designator": des,
                    "Value": val,
                    "Manufacturer Part": mpn,
                    "Supplier Part": lcsc,
                    "FootprintName": fp,
                    "Add into BOM": "yes",
                },
                "pinInfoMap": {p: {"net": n} for p, n in pins.items()},
            }
            for cid, des, val, mpn, lcsc, fp, pins in parts
        }
    }


def _pair_contract(*, datasheet_source: str = "paired two series resistors fixture") -> dict:
    return {
        "schema": CONTRACT_SCHEMA,
        "modules": [
            {
                "kind": "repeated_channel",
                "id": "pair",
                "datasheet_source": datasheet_source,
                "channels": [
                    {"id": "1", "entry_net": "IN1", "exit_net": "OUT1"},
                    {"id": "2", "entry_net": "IN2", "exit_net": "OUT2"},
                ],
            }
        ],
    }


def test_w6_audit_pair_ok_and_renumber_rename_invariant(tmp_path, capsys):
    enet_ok = _make_paired_filter_enet()
    contract = _pair_contract()
    assert verify_module_contracts(enet_ok, contract)["verdict"] == "PASS"

    # Renumber CH2 parts & rename internal net MID2 -> CUSTOM_NODE_X -> still PASS
    enet_ren = copy.deepcopy(enet_ok)
    for cid in ("c7", "c8", "c9", "c10", "c11", "c12"):
        des = enet_ren["components"][cid]["props"]["Designator"]
        enet_ren["components"][cid]["props"]["Designator"] = des[0] + "9" + des[1:]
        for pinfo in enet_ren["components"][cid]["pinInfoMap"].values():
            if pinfo["net"] == "MID2":
                pinfo["net"] = "CUSTOM_NODE_X"
    assert verify_module_contracts(enet_ren, contract)["verdict"] == "PASS"

    # CLI & MCP parity on normal control
    ep = tmp_path / "pair_ok.json"
    cp = tmp_path / "pair.json"
    ep.write_text(json.dumps(enet_ok), encoding="utf-8")
    cp.write_text(json.dumps(contract), encoding="utf-8")
    rc = cli_main(["audit", "--enet", str(ep), "--module-contracts", str(cp), "--json"])
    cli_out = json.loads(capsys.readouterr().out)
    mcp_out = dispatch_tool("eda_audit_netlist", {"enet_path": str(ep), "module_contracts": str(cp)})
    assert rc == 0 and cli_out["verdict"] == mcp_out["verdict"] == "PASS"


def test_w6_audit_pair_split_ch2_fails_cli_and_mcp(tmp_path, capsys):
    # Counterexample 1: CH2 split MID2 vs SPLIT2 -> entry IN2 disconnected from exit OUT2!
    enet_split = _make_paired_filter_enet(split_ch2=True)
    contract = _pair_contract()

    ep = tmp_path / "pair_split.json"
    cp = tmp_path / "pair.json"
    ep.write_text(json.dumps(enet_split), encoding="utf-8")
    cp.write_text(json.dumps(contract), encoding="utf-8")

    rc = cli_main(["audit", "--enet", str(ep), "--module-contracts", str(cp), "--json"])
    cli_out = json.loads(capsys.readouterr().out)
    mcp_out = dispatch_tool("eda_audit_netlist", {"enet_path": str(ep), "module_contracts": str(cp)})
    assert rc == 1 and mcp_out["exit_code"] == 1
    assert cli_out["verdict"] == mcp_out["verdict"] == "FAIL"
    codes = {f["code"] for f in cli_out["module_contracts"]["findings"]}
    assert "MOD_REP_CHANNEL_OPEN" in codes
    assert "MOD_REP_TOPOLOGY_ASYMMETRY" in codes


def test_w6_audit_pair_both_open_fails():
    # Both CH1 and CH2 disconnected (symmetric open!) -> MUST FAIL, never pass by matching two broken channels!
    enet_both = _make_paired_filter_enet(split_both=True)
    res = verify_module_contracts(enet_both, _pair_contract())
    assert res["verdict"] == "FAIL" and res["exit_code"] == 1
    assert any(f["code"] == "MOD_REP_CHANNEL_OPEN" for f in res["findings"])


def test_w6_audit_internal_node_cap_swap_caught_by_exact_isomorphism():
    # Two-stage RC ladder (2 distinct internal nodes A, B): CH1 puts 100nF on A and 10uF on B;
    # CH2 stays fully connected IN2->OUT2 with the SAME bag of parts, but swaps 100nF onto B and 10uF onto A!
    def _ladder(prefix: str, in_n: str, out_n: str, swap_caps: bool) -> dict:
        na, nb = f"{prefix}_A", f"{prefix}_B"
        c_small_net = nb if swap_caps else na
        c_big_net = na if swap_caps else nb
        rows = [
            (f"{prefix}r1", f"R{prefix}1", "1kΩ", {"1": in_n, "2": na}),
            (f"{prefix}r2", f"R{prefix}2", "2kΩ", {"1": na, "2": nb}),
            (f"{prefix}r3", f"R{prefix}3", "3kΩ", {"1": nb, "2": out_n}),
            (f"{prefix}c1", f"C{prefix}1", "100nF", {"1": c_small_net, "2": "GND"}),
            (f"{prefix}c2", f"C{prefix}2", "10uF", {"1": c_big_net, "2": "GND"}),
        ]
        return {
            cid: {
                "props": {"Designator": des, "Value": val, "Add into BOM": "yes"},
                "pinInfoMap": {p: {"net": n} for p, n in pins.items()},
            }
            for cid, des, val, pins in rows
        }

    enet_ok = {"components": {**_ladder("1", "IN1", "OUT1", False), **_ladder("2", "IN2", "OUT2", False)}}
    enet_swapped = {"components": {**_ladder("1", "IN1", "OUT1", False), **_ladder("2", "IN2", "OUT2", True)}}
    assert verify_module_contracts(enet_ok, _pair_contract())["verdict"] == "PASS"
    res = verify_module_contracts(enet_swapped, _pair_contract())
    assert res["verdict"] == "FAIL"
    assert any(f["code"] == "MOD_REP_TOPOLOGY_ASYMMETRY" for f in res["findings"])


def test_w6_audit_missing_endpoint_and_unmeasured_source(tmp_path, capsys):
    enet_ok = _make_paired_filter_enet()
    # Missing endpoint (OUT2 doesn't exist) -> FAIL
    bad_con = _pair_contract()
    bad_con["modules"][0]["channels"][1]["exit_net"] = "NONEXISTENT_OUT2"
    r_miss = verify_module_contracts(enet_ok, bad_con)
    assert r_miss["verdict"] == "FAIL"
    assert any(f["code"] == "MOD_REP_ENDPOINT_MISSING" for f in r_miss["findings"])

    # Missing datasheet_source -> UNMEASURED / 2 on BOTH CLI and MCP
    ep = tmp_path / "pair_ok.json"
    cp = tmp_path / "pair_nosrc.json"
    ep.write_text(json.dumps(enet_ok), encoding="utf-8")
    cp.write_text(json.dumps(_pair_contract(datasheet_source="")), encoding="utf-8")
    rc = cli_main(["audit", "--enet", str(ep), "--module-contracts", str(cp), "--json"])
    cli_out = json.loads(capsys.readouterr().out)
    mcp_out = dispatch_tool("eda_audit_netlist", {"enet_path": str(ep), "module_contracts": str(cp)})
    assert rc == 2 and mcp_out["exit_code"] == 2
    assert cli_out["verdict"] == mcp_out["verdict"] == "UNMEASURED"


def test_w5_audit_ghost_net_path_fails_cli_and_mcp(tmp_path, capsys):
    # Counterexample 2: Ghost net `NET_DOES_NOT_EXIST` with max_length_mil=1.0 MUST FAIL on BOTH CLI & MCP!
    src = tmp_path / "case1"
    shutil.copytree(CASE1, src)
    ghost_plan = {
        "schema": VERIFICATION_PLAN_SCHEMA,
        "source": "independent-test",
        "immutable": {"preserve_outline": False},
        "paths": [{"id": "required_p", "net": "NET_DOES_NOT_EXIST", "max_length_mil": 1.0, "limit_source": "QA fixture"}],
    }
    gp = tmp_path / "ghost_net.json"
    gp.write_text(json.dumps(ghost_plan), encoding="utf-8")

    out_cli = tmp_path / "ghost_cli"
    rc = cli_main(
        [
            "auto-layout",
            "--legacy-auto",
            "--path",
            str(src),
            "--out",
            str(out_cli),
            "--stackup",
            "JLC04161H-7628",
            "--optimize-candidates",
            "--verification-plan",
            str(gp),
            "--max-rounds",
            "0",
        ]
    )
    cli_out = json.loads(capsys.readouterr().out)
    out_mcp = tmp_path / "ghost_mcp"
    mcp_out = dispatch_tool(
        "eda_auto_layout",
        {
            "allow_legacy_auto": True,
            "project_path": str(src),
            "out_path": str(out_mcp),
            "stackup_code": "JLC04161H-7628",
            "optimize_candidates": True,
            "verification_plan": str(gp),
            "max_rounds": 0,
        },
    )
    assert rc == 1 and mcp_out["exit_code"] == 1
    assert cli_out["verdict"] == mcp_out["verdict"] == "FAIL"
    assert cli_out["status"] != "DELIVERED" and mcp_out["status"] != "DELIVERED"
    assert "PATH_NET_MISSING" in cli_out["selected"]["hard_error_codes"]
    assert "PATH_NET_MISSING" in mcp_out["selected"]["hard_error_codes"]

    # Normal control: real net PWR_LED_A with realistic limit passes; with 1.0 mil limit fails with PATH_LIMIT_EXCEEDED
    ok_plan = copy.deepcopy(ghost_plan)
    ok_plan["paths"][0]["net"] = "PWR_LED_A"
    ok_plan["paths"][0]["max_length_mil"] = 500.0
    res_ok = optimize_board_candidates(
        src,
        out_path=tmp_path / "real_ok",
        stackup_code="JLC04161H-7628",
        verification_plan=ok_plan,
        max_rounds=0,
    )
    assert res_ok["verdict"] == "PASS" and res_ok["exit_code"] == 0 and res_ok["selected"]["passed"] is True

    tight_plan = copy.deepcopy(ok_plan)
    tight_plan["paths"][0]["max_length_mil"] = 1.0
    res_tight = optimize_board_candidates(
        src,
        out_path=tmp_path / "real_tight",
        stackup_code="JLC04161H-7628",
        verification_plan=tight_plan,
        max_rounds=0,
    )
    assert res_tight["verdict"] == "FAIL" and "PATH_LIMIT_EXCEEDED" in res_tight["selected"]["hard_error_codes"]


def test_w5_audit_unmeasured_limit_selected_passed_consistent(tmp_path):
    src = tmp_path / "case1"
    shutil.copytree(CASE1, src)
    no_src_plan = {
        "schema": VERIFICATION_PLAN_SCHEMA,
        "source": "independent-test",
        "immutable": {"preserve_outline": False},
        "paths": [{"id": "required_p", "net": "PWR_LED_A", "max_length_mil": 500.0}],
    }
    res = optimize_board_candidates(
        src,
        out_path=tmp_path / "no_src_out",
        stackup_code="JLC04161H-7628",
        verification_plan=no_src_plan,
        max_rounds=0,
    )
    assert res["verdict"] == "UNMEASURED" and res["exit_code"] == 2 and res["passed"] is False
    assert res["baseline"]["verdict"] == "UNMEASURED" and res["baseline"]["passed"] is False
    assert res["selected"]["verdict"] == "UNMEASURED" and res["selected"]["passed"] is False


def test_w5_audit_nonfinite_or_negative_plan_limits_rejected():
    for bad_val in ("NaN", "inf", float("nan"), -1.0, True):
        bad_plan = {
            "schema": VERIFICATION_PLAN_SCHEMA,
            "source": "bad-limit-test",
            "paths": [{"id": "p1", "net": "PWR_LED_A", "max_length_mil": bad_val, "limit_source": "QA"}],
        }
        with pytest.raises(ValueError):
            load_verification_plan(bad_plan)


def _w4_base_spec(assertion: dict, *, limit_source: str | None = "Analytical ideal RC divider") -> dict:
    spec: dict = {
        "schema": SPEC_SCHEMA,
        "name": "case3_adc_filter_rev_a",
        "focus_net": "MCU_ADC0",
        "stim_net": "VDD24V",
        "hops": 2,
        "sweep": {"f_start_hz": 0.1, "f_stop_hz": 100000.0, "points_per_dec": 50},
        "assertions": [assertion],
    }
    if limit_source is not None:
        spec["limit_source"] = limit_source
    return spec


def test_w4_audit_nan_abs_tol_fails_cli_and_mcp(tmp_path, capsys, monkeypatch):
    # Counterexample 3: exact `bad_spec.json` (`target=99, abs_tol="NaN"`) MUST FAIL on BOTH CLI & MCP!
    bad_spec = _w4_base_spec({"id": "dc", "metric": "dc_v", "target": 99, "abs_tol": "NaN"})
    sp = tmp_path / "bad_spec.json"
    sp.write_text(json.dumps(bad_spec), encoding="utf-8")
    keep_cir = tmp_path / "existing.cir"
    keep_cir.write_text("KEEP_OLD_DECK", encoding="utf-8")

    rc = cli_main(
        [
            "spice",
            "--project",
            str(CASE3_A),
            "--verify-spec",
            str(sp),
            "--out",
            str(keep_cir),
            "--json",
        ]
    )
    cli_out = json.loads(capsys.readouterr().out)
    mcp_out = dispatch_tool(
        "eda_export_spice",
        {"project_path": str(CASE3_A), "verify_spec": str(sp), "out_cir": str(keep_cir)},
    )
    assert rc == 1 and mcp_out["exit_code"] == 1
    assert cli_out["verdict"] == mcp_out["verdict"] == "FAIL"
    assert cli_out["ok"] is False and mcp_out["ok"] is False
    assert cli_out["performance"] == mcp_out["performance"] == "FAIL"
    assert keep_cir.read_text(encoding="utf-8") == "KEEP_OLD_DECK"

    # Even if ngspice is absent, an invalid spec MUST still fail with FAIL / 1 (never UNMEASURED / 2).
    from agent_eda_flow import spice_gen

    monkeypatch.setattr(spice_gen.shutil, "which", lambda _: None)
    r_no_ng = run_spice_verification(extract_enet_from_project(CASE3_A), verify_spec=bad_spec)
    assert r_no_ng["verdict"] == "FAIL" and r_no_ng["exit_code"] == 1
    monkeypatch.undo()

    # Normal, fault, and unmeasured controls with real ngspice (when available).
    if find_ngspice() is not None:
        enet_a = extract_enet_from_project(CASE3_A)
        r_ok = run_spice_verification(
            enet_a,
            verify_spec=_w4_base_spec({"id": "dc", "metric": "dc_v", "target": 2.181818, "abs_tol": 0.01}),
        )
        assert r_ok["verdict"] == "PASS" and r_ok["exit_code"] == 0

        r_fail = run_spice_verification(
            enet_a,
            verify_spec=_w4_base_spec({"id": "dc", "metric": "dc_v", "target": 99.0, "abs_tol": 0.01}),
        )
        assert r_fail["verdict"] == "FAIL" and r_fail["exit_code"] == 1

        r_unm = run_spice_verification(
            enet_a,
            verify_spec=_w4_base_spec(
                {"id": "dc", "metric": "dc_v", "target": 2.181818, "abs_tol": 0.01},
                limit_source=None,
            ),
        )
        assert r_unm["verdict"] == "UNMEASURED" and r_unm["exit_code"] == 2


def test_w4_audit_rejects_nonfinite_negative_bool_and_inverted_bounds():
    enet_a = extract_enet_from_project(CASE3_A)
    meas = {"dc_v": 2.181818, "f_3db_hz": 175.05, "_freqs": [1.0, 1000.0], "_gains_db": [0.0, -20.0]}

    bad_assertions = [
        {"id": "a", "metric": "dc_v", "target": 99, "abs_tol": "NaN"},
        {"id": "a", "metric": "dc_v", "target": 99, "abs_tol": "inf"},
        {"id": "a", "metric": "dc_v", "target": 99, "abs_tol": "-inf"},
        {"id": "a", "metric": "dc_v", "target": 99, "abs_tol": "0.01"},
        {"id": "a", "metric": "dc_v", "target": 99, "abs_tol": float("nan")},
        {"id": "a", "metric": "dc_v", "target": 99, "abs_tol": float("inf")},
        {"id": "a", "metric": "dc_v", "target": 99, "abs_tol": -0.01},
        {"id": "a", "metric": "dc_v", "target": 99, "abs_tol": True},
        {"id": "a", "metric": "dc_v", "target": 99, "rel_tol": "NaN"},
        {"id": "a", "metric": "dc_v", "target": 99, "rel_tol": -0.05},
        {"id": "a", "metric": "dc_v", "target": 99, "rel_tol": True},
        {"id": "a", "metric": "dc_v", "target": float("nan"), "abs_tol": 0.1},
        {"id": "a", "metric": "dc_v", "min": "NaN"},
        {"id": "a", "metric": "dc_v", "max": float("inf")},
        {"id": "a", "metric": "dc_v", "min": 5.0, "max": 2.0},
        {"id": "a", "metric": "dc_v", "rel_tol": 0.01},
        {"id": "a", "metric": "gain_db_at_hz", "min": -3.0},
        {"id": "a", "metric": "gain_db_at_hz", "freq_hz": 0.0, "min": -3.0},
        {"id": "a", "metric": "gain_db_at_hz", "freq_hz": "NaN", "min": -3.0},
    ]
    for bad in bad_assertions:
        spec = _w4_base_spec(bad)
        with pytest.raises(ValueError, match="."):
            evaluate_assertions(meas, spec)
        res = run_spice_verification(enet_a, verify_spec=spec)
        assert res["verdict"] == "FAIL" and res["exit_code"] == 1, f"Did not fail cleanly for {bad!r}"

    # Duplicate assertion IDs
    dup_spec = _w4_base_spec({"id": "DUP", "metric": "dc_v", "target": 2.18, "abs_tol": 0.1})
    dup_spec["assertions"].append({"id": "DUP", "metric": "dc_v", "target": 2.18, "abs_tol": 0.1})
    with pytest.raises(ValueError, match="Duplicate"):
        evaluate_assertions(meas, dup_spec)

    # Top-level bad sweep / hops / load / tolerances / monte_carlo MUST return structured FAIL / 1 (never crash!)
    top_bad_specs = [
        {**_w4_base_spec({"id": "dc", "metric": "dc_v", "target": 2.18, "abs_tol": 0.1}), "hops": True},
        {**_w4_base_spec({"id": "dc", "metric": "dc_v", "target": 2.18, "abs_tol": 0.1}), "sweep": {"f_start_hz": "NaN", "f_stop_hz": 1000.0}},
        {**_w4_base_spec({"id": "dc", "metric": "dc_v", "target": 2.18, "abs_tol": 0.1}), "sweep": {"f_start_hz": 1000.0, "f_stop_hz": 100.0}},
        {**_w4_base_spec({"id": "dc", "metric": "dc_v", "target": 2.18, "abs_tol": 0.1}), "load": {"r_ohm": -100.0}},
        {**_w4_base_spec({"id": "dc", "metric": "dc_v", "target": 2.18, "abs_tol": 0.1}), "tolerances": {"R1": "NaN"}},
        {
            **_w4_base_spec({"id": "dc", "metric": "dc_v", "target": 2.18, "abs_tol": 0.1}),
            "tolerances": {"R1": 0.01},
            "monte_carlo": {"distribution": "gaussian", "seed": 1, "samples": True, "sigma_divisor": 0.0},
        },
    ]
    for tspec in top_bad_specs:
        res = run_spice_verification(enet_a, verify_spec=tspec)
        assert res["verdict"] == "FAIL" and res["exit_code"] == 1


def test_w4_audit_zero_target_and_mc_corner_bool_nan_guards():
    # target=0.0 with rel_tol=0.01: exact 0.0 matches, nonzero fails.
    spec0 = _w4_base_spec({"id": "z", "metric": "dc_v", "target": 0.0, "rel_tol": 0.01})
    rows_eq, _ = evaluate_assertions({"dc_v": 0.0}, spec0)
    assert rows_eq[0]["verdict"] == "PASS"
    rows_ne, _ = evaluate_assertions({"dc_v": 0.001}, spec0)
    assert rows_ne[0]["verdict"] == "FAIL"

    # Corner & MC numeric guards against bool/NaN/zero sigma_divisor
    enet_a = extract_enet_from_project(CASE3_A)
    c_nan = run_tolerance_corners(enet_a, focus_net="MCU_ADC0", stim_net="VDD24V", tolerances={"R1": "NaN"})  # type: ignore[dict-item]
    assert c_nan["verdict"] == "FAIL"
    c_bool = run_tolerance_corners(enet_a, focus_net="MCU_ADC0", stim_net="VDD24V", tolerances={"R1": True})  # type: ignore[dict-item]
    assert c_bool["verdict"] == "FAIL"

    mc_bool_samples = run_monte_carlo(
        enet_a,
        focus_net="MCU_ADC0",
        stim_net="VDD24V",
        tolerances={"R1": 0.01},
        mc_config={"distribution": "gaussian", "seed": 1, "samples": True},
    )
    assert mc_bool_samples["verdict"] == "FAIL"

    mc_zero_sigma = run_monte_carlo(
        enet_a,
        focus_net="MCU_ADC0",
        stim_net="VDD24V",
        tolerances={"R1": 0.01},
        mc_config={"distribution": "gaussian", "seed": 1, "samples": 2, "sigma_divisor": 0.0},
    )
    assert mc_zero_sigma["verdict"] == "FAIL"

    mc_nan_tol = run_monte_carlo(
        enet_a,
        focus_net="MCU_ADC0",
        stim_net="VDD24V",
        tolerances={"R1": "NaN"},  # type: ignore[dict-item]
        mc_config={"distribution": "uniform", "seed": 1, "samples": 2},
    )
    assert mc_nan_tol["verdict"] == "FAIL"


def test_w6_audit_nonfinite_contract_numbers_rejected():
    enet = _make_paired_filter_enet()
    bad_pwr = {
        "schema": CONTRACT_SCHEMA,
        "modules": [
            {
                "kind": "power",
                "id": "p_nan",
                "regulator_mpn": "TPS54360",
                "vin_net": "VDD24V",
                "vout_net": "V5V",
                "target_vout_v": 5.0,
                "vout_tol_rel": "NaN",
                "datasheet_source": "test",
            }
        ],
    }
    res_p = verify_module_contracts(enet, bad_pwr)
    assert res_p["verdict"] == "FAIL" and any(f["code"] == "MOD_PREBUILD_INVALID_NUMBER" for f in res_p["findings"])

    bad_ana = {
        "schema": CONTRACT_SCHEMA,
        "modules": [
            {
                "kind": "analog_channel",
                "id": "a_nan",
                "input_net": "IN1",
                "output_net": "OUT1",
                "load_resistor": {"net": "OUT1", "min_ohm": "NaN"},
                "datasheet_source": "test",
            }
        ],
    }
    res_a = verify_module_contracts(enet, bad_ana)
    assert res_a["verdict"] == "FAIL" and any(f["code"] == "MOD_PREBUILD_INVALID_NUMBER" for f in res_a["findings"])



