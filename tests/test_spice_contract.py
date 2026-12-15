"""W4 SPICE Verification Contract: Input Integrity, Controlled ngspice Execution, Metrics & Sweeps."""

from __future__ import annotations

import copy
import json
import math
import subprocess
from pathlib import Path

import pytest

from agent_eda_flow import spice_gen
from agent_eda_flow.cli import main as cli_main
from agent_eda_flow.eprj3_parser import extract_enet_from_project
from agent_eda_flow.mcp_server import dispatch_tool
from agent_eda_flow.spice_gen import generate_spice_deck, parse_strict_spice_value
from agent_eda_flow.spice_verify import (
    SPEC_SCHEMA,
    check_deck_safety,
    compare_revisions,
    evaluate_assertions,
    extract_measurements,
    find_ngspice,
    parse_wrdata,
    run_monte_carlo,
    run_spice_verification,
    run_tolerance_corners,
)

CASE3_REV_A = Path("examples/case3-industrial-io-spice-handoff/rev_a")
CASE3_REV_B = Path("examples/case3-industrial-io-spice-handoff/rev_b")

HAS_NGSPICE = find_ngspice() is not None


def _case3_spec(rev: str) -> dict:
    # Analytical: R1=100k, R2=10k, V_in=24V -> V_dc = 24 * 10/110 = 2.181818 V, R_eq = 9090.909 Ohm
    # Rev A: C1=100nF -> f_c = 175.0704 Hz; Rev B: C1=1uF -> f_c = 17.5070 Hz
    target_fc = 175.070437 if rev == "rev_a" else 17.507044
    return {
        "schema": SPEC_SCHEMA,
        "name": f"case3_adc_filter_{rev}",
        "focus_net": "MCU_ADC0",
        "stim_net": "VDD24V",
        "hops": 2,
        "limit_source": f"Analytical ideal RC divider ({rev}, 1% software regression tolerance)",
        "sweep": {"f_start_hz": 0.1, "f_stop_hz": 100_000.0, "points_per_dec": 50},
        "assertions": [
            {
                "id": "DC_OP",
                "metric": "dc_v",
                "target": 2.181818,
                "rel_tol": 0.01,
                "limit_source": "24V * 10k / (100k + 10k) = 2.1818V",
            },
            {
                "id": "FC_3DB",
                "metric": "f_3db_hz",
                "target": target_fc,
                "rel_tol": 0.01,
                "limit_source": f"1 / (2*pi*9090.91*C1) = {target_fc:.2f} Hz",
            },
        ],
    }


def _mutate_part(enet: dict, designator: str, *, value: str | None = None, pin_override: dict[str, str] | None = None, delete: bool = False) -> dict:
    clone = copy.deepcopy(enet)
    comps = clone["components"]
    target_cid = next(cid for cid, c in comps.items() if (c.get("props") or {}).get("Designator") == designator)
    if delete:
        del comps[target_cid]
        return clone
    if value is not None:
        comps[target_cid]["props"]["Value"] = value
    if pin_override:
        for pno, new_net in pin_override.items():
            comps[target_cid]["pinInfoMap"][pno]["net"] = new_net
    return clone


# ---------------------------------------------------------------------------
# 1. Offline Input Integrity, Unit Rejection, Safety & Parser Unit Tests
# ---------------------------------------------------------------------------


def test_strict_value_parser_accepts_valid_and_rejects_wrong_units():
    assert parse_strict_spice_value("100kΩ", "R")[0] == pytest.approx(100_000.0)
    assert parse_strict_spice_value("4k7", "R")[0] == pytest.approx(4700.0)
    assert parse_strict_spice_value("0Ω", "R")[0] == pytest.approx(0.0)
    assert parse_strict_spice_value("100nF/50V", "C")[0] == pytest.approx(1e-7)
    assert parse_strict_spice_value("1µF", "C")[0] == pytest.approx(1e-6)
    assert parse_strict_spice_value("2u2", "C")[0] == pytest.approx(2.2e-6)
    assert parse_strict_spice_value("4.7uH", "L")[0] == pytest.approx(4.7e-6)

    for bad_c in ("100kΩ", "100nH", "100MF", "100Hz", "100", "TBD", "100xyz"):
        val, err = parse_strict_spice_value(bad_c, "C")
        assert val is None and err is not None, f"Should reject capacitor value {bad_c!r}"

    for bad_r in ("100nF", "10uH", "5V", "100n", "TBD", "bogus"):
        val, err = parse_strict_spice_value(bad_r, "R")
        assert val is None and err is not None, f"Should reject resistor value {bad_r!r}"


def test_invalid_unit_in_slice_fails_without_writing_or_dummy(tmp_path):
    enet = extract_enet_from_project(CASE3_REV_A)
    bad_cap = _mutate_part(enet, "C1", value="100kΩ")
    out_cir = tmp_path / "should_not_change.cir"
    out_cir.write_text("KEEP_OLD", encoding="utf-8")

    res = generate_spice_deck(bad_cap, focus_net="MCU_ADC0", stim_net="VDD24V", out_cir=out_cir)
    assert res["verdict"] == "FAIL" and res["exit_code"] == 1
    assert res["error"] == "SPICE_INVALID_VALUE"
    assert res["invalid_elements"][0]["des"] == "C1"
    assert "R_DUMMY" not in res["deck_text"]
    assert out_cir.read_text(encoding="utf-8") == "KEEP_OLD"


def test_component_table_and_unmodeled_parts_recorded():
    enet = extract_enet_from_project(CASE3_REV_A)
    res = generate_spice_deck(enet, focus_net="MCU_ADC0", stim_net="VDD24V")
    assert res["verdict"] == "PASS"
    assert res["elements_exported"] == 3
    by_des = {row["des"]: row for row in res["component_table"]}
    assert set(by_des) == {"R1", "R2", "C1"}
    assert by_des["R1"]["parsed_value"] == pytest.approx(100_000.0)
    assert by_des["R2"]["parsed_value"] == pytest.approx(10_000.0)
    assert by_des["C1"]["parsed_value"] == pytest.approx(1e-7)
    assert ".ac dec 50 0.1 100k" in res["deck_text"]

    unmodeled_des = {p["des"] for p in res["unmodeled_parts"]}
    assert "U1" in unmodeled_des and "J1" in unmodeled_des


def test_disconnected_stimulus_and_node_collision_fail():
    enet = extract_enet_from_project(CASE3_REV_A)
    # Disconnect R1 from VDD24V while VDD24V still exists on J1 -> disconnected target
    detached = _mutate_part(enet, "R1", pin_override={"1": "MCU_UART1_TX"})
    res = generate_spice_deck(detached, focus_net="MCU_ADC0", stim_net="VDD24V")
    assert res["verdict"] == "FAIL" and res["exit_code"] == 1
    assert res["error"] == "SPICE_DISCONNECTED_TARGET"

    # Node collision: MCU-ADC0 and MCU_ADC0 normalize to the same SPICE node
    colliding = {
        "components": {
            "r1": {"props": {"Designator": "R1", "Value": "10k"}, "pinInfoMap": {"1": {"net": "VDD24V"}, "2": {"net": "MCU-ADC0"}}},
            "r2": {"props": {"Designator": "R2", "Value": "10k"}, "pinInfoMap": {"1": {"net": "MCU-ADC0"}, "2": {"net": "MCU_ADC0"}}},
            "r3": {"props": {"Designator": "R3", "Value": "10k"}, "pinInfoMap": {"1": {"net": "MCU_ADC0"}, "2": {"net": "GND"}}},
        }
    }
    col_res = generate_spice_deck(colliding, focus_net="MCU_ADC0", stim_net="VDD24V")
    assert col_res["verdict"] == "FAIL" and col_res["error"] == "SPICE_NODE_COLLISION"


def test_deck_safety_and_model_provenance():
    assert check_deck_safety(".include /etc/passwd\n.end")
    assert check_deck_safety(".lib secrets.lib\n.end")
    assert check_deck_safety(".control\nshell calc.exe\n.endc")
    assert not check_deck_safety("* .include in comment is fine\nR1 a 0 1k\n.end")

    enet = extract_enet_from_project(CASE3_REV_A)
    bad_model = generate_spice_deck(
        enet,
        focus_net="MCU_ADC0",
        stim_net="VDD24V",
        approved_models={"M_BAD": {"card": ".include evil.lib", "source": "x", "version": "1", "pin_map": ["1", "2"]}},
    )
    assert bad_model["verdict"] == "FAIL" and "UNSAFE_MODEL_CARD" in bad_model["error"]

    incomplete = generate_spice_deck(
        enet,
        focus_net="MCU_ADC0",
        stim_net="VDD24V",
        approved_models={"M_NO_SRC": {"card": ".model M_NO_SRC D(Is=1e-12)"}},
    )
    assert incomplete["verdict"] == "FAIL" and "INCOMPLETE_MODEL_PROVENANCE" in incomplete["error"]


def test_offline_parser_interpolation_nan_guard_and_missing_limit_source(tmp_path):
    # Synthetic analytical 1st-order RC lowpass: V_dc=2.181818V, H0=10/110, f_c=175.070437 Hz
    dc_p = tmp_path / "dc.dat"
    ac_p = tmp_path / "ac.dat"
    dc_p.write_text("vdd24v v(mcu_adc0) v(vdd24v)\n24.0 2.18181818 24.0\n", encoding="utf-8")

    fc = 175.070437
    h0 = 10.0 / 110.0
    lines = ["frequency vdb(mcu_adc0) vm(mcu_adc0) vp(mcu_adc0) vm(vdd24v)"]
    for i in range(301):
        f = 0.1 * (10.0 ** (i / 50.0))
        mag = h0 / math.sqrt(1.0 + (f / fc) ** 2)
        db = 20.0 * math.log10(mag)
        ph = -math.atan(f / fc)
        lines.append(f"{f:.8e} {db:.8e} {mag:.8e} {ph:.8e} 1.00000000e+00")
    ac_p.write_text("\n".join(lines) + "\n", encoding="utf-8")

    meas = extract_measurements(dc_p, ac_p, focus_node="MCU_ADC0", stim_node="VDD24V")
    assert meas["dc_v"] == pytest.approx(2.18181818, rel=1e-6)
    assert meas["f_3db_hz"] == pytest.approx(fc, rel=1e-3)
    assert meas["phase_at_f3db_deg"] == pytest.approx(-45.0, abs=0.5)

    # Reject NaN / Inf
    bad_dc = tmp_path / "nan.dat"
    bad_dc.write_text("vdd24v v(mcu_adc0)\n24.0 nan\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Non-finite"):
        parse_wrdata(bad_dc)

    # Missing limit_source -> UNMEASURED (never silently PASS)
    spec_no_src = {
        "schema": SPEC_SCHEMA,
        "assertions": [{"id": "DC_OP", "metric": "dc_v", "target": 2.1818, "rel_tol": 0.01}],
    }
    rows, _ = evaluate_assertions(meas, spec_no_src)
    assert rows[0]["verdict"] == "UNMEASURED" and rows[0]["reason"] == "MISSING_LIMIT_SOURCE"


def test_offline_stale_output_convergence_failure_and_missing_ngspice(monkeypatch, tmp_path):
    enet = extract_enet_from_project(CASE3_REV_A)
    spec = _case3_spec("rev_a")

    # 1. Missing ngspice -> UNMEASURED / 2 even when verify_spec is supplied
    monkeypatch.setattr(spice_gen.shutil, "which", lambda _: None)
    r_missing = run_spice_verification(enet, verify_spec=spec)
    assert r_missing["verdict"] == "UNMEASURED" and r_missing["exit_code"] == 2
    assert r_missing["generation"] == "PASS"
    assert r_missing["execution"] == "UNMEASURED"
    assert r_missing["performance"] == "UNMEASURED"

    # 2. Convergence failure -> FAIL / 1
    monkeypatch.setattr(spice_gen.shutil, "which", lambda _: "ngspice")

    def run_conv_fail(*args, **kwargs):
        return subprocess.CompletedProcess([], 0, stdout="doAnalyses: TRAN: Timestep too small\n", stderr="")

    monkeypatch.setattr(spice_gen.subprocess, "run", run_conv_fail)
    r_conv = run_spice_verification(enet, verify_spec=spec)
    assert r_conv["verdict"] == "FAIL" and r_conv["exit_code"] == 1
    assert r_conv["execution"] == "FAIL"
    assert not r_conv["ngspice"]["converged"]

    # 3. Stale output reuse: fake process writes valid files into work_dir WITHOUT echoing current run_token
    def run_stale_reuse(cmd, **kwargs):
        if "-v" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="ngspice-45.2\n", stderr="")
        work_dir = Path(kwargs["cwd"])
        cir_name = Path(cmd[-1]).name
        tok = cir_name.removeprefix("batch_").removesuffix(".cir")
        (work_dir / f"dc_{tok}.dat").write_text("vdd24v v(mcu_adc0)\n24.0 2.181818\n", encoding="utf-8")
        (work_dir / f"ac_{tok}.dat").write_text(
            "frequency vdb(mcu_adc0) vm(mcu_adc0) vp(mcu_adc0)\n0.1 -20.8 0.0909 0\n175.0 -23.81 0.0643 -0.785\n100000 -75.9 0.00016 -1.57\n",
            encoding="utf-8",
        )
        # Missing / mismatched AEF_RUN_TOKEN simulates reused previous run log
        return subprocess.CompletedProcess(cmd, 0, stdout="AEF_RUN_TOKEN=OLD_PREVIOUS_RUN\n", stderr="")

    monkeypatch.setattr(spice_gen.subprocess, "run", run_stale_reuse)
    r_stale = run_spice_verification(enet, verify_spec=spec)
    assert r_stale["verdict"] == "FAIL" and r_stale["exit_code"] == 1
    assert r_stale["ngspice"]["reason"] == "SPICE_STALE_OUTPUT"
    assert r_stale["performance"] == "FAIL"

    # 4. Undeclared Monte Carlo distribution -> UNMEASURED
    mc_undef = run_monte_carlo(
        enet,
        focus_net="MCU_ADC0",
        stim_net="VDD24V",
        tolerances={"R1": 0.01},
        mc_config={"seed": 42, "samples": 4},
        spec=spec,
    )
    assert mc_undef["verdict"] == "UNMEASURED" and mc_undef["reason"] == "DISTRIBUTION_NOT_DECLARED"


# ---------------------------------------------------------------------------
# 2. Real ngspice Integration Tests (Case 3 Rev A/B, Negative Controls, Load, Audio, Sweeps)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not HAS_NGSPICE, reason="ngspice executable not available in this environment")
def test_real_ngspice_case3_rev_a_and_rev_b_analytical_and_ratio():
    enet_a = extract_enet_from_project(CASE3_REV_A)
    enet_b = extract_enet_from_project(CASE3_REV_B)
    cmp = compare_revisions(
        enet_a,
        enet_b,
        focus_net="MCU_ADC0",
        stim_net="VDD24V",
        spec_a=_case3_spec("rev_a"),
        spec_b=_case3_spec("rev_b"),
        ratio_metric="f_3db_hz",
        expected_ratio_min=9.8,
        expected_ratio_max=10.2,
    )
    assert cmp["verdict"] == "PASS" and cmp["exit_code"] == 0
    assert cmp["rev_a"]["generation"] == "PASS"
    assert cmp["rev_a"]["execution"] == "PASS"
    assert cmp["rev_a"]["performance"] == "PASS"
    assert cmp["rev_a"]["ngspice"]["fresh_output"] is True
    assert cmp["rev_a"]["ngspice"]["version"] is not None

    ma = cmp["rev_a"]["measurements"]
    mb = cmp["rev_b"]["measurements"]
    assert abs(ma["dc_v"] - 2.181818) / 2.181818 <= 0.01
    assert abs(mb["dc_v"] - 2.181818) / 2.181818 <= 0.01
    assert abs(ma["f_3db_hz"] - 175.070437) / 175.070437 <= 0.01
    assert abs(mb["f_3db_hz"] - 17.507044) / 17.507044 <= 0.01
    assert 9.8 <= cmp["ratio"] <= 10.2


@pytest.mark.skipif(not HAS_NGSPICE, reason="ngspice executable not available in this environment")
def test_real_ngspice_negative_controls_all_fail():
    enet_a = extract_enet_from_project(CASE3_REV_A)
    spec_a = _case3_spec("rev_a")

    # Control 1: Wrong capacitor scale (100nF -> 100pF -> f_c shifts 1000x out of sweep/spec)
    wrong_cap = _mutate_part(enet_a, "C1", value="100pF")
    r1 = run_spice_verification(wrong_cap, verify_spec=spec_a)
    assert r1["verdict"] == "FAIL" and r1["exit_code"] == 1
    assert any(c["rule_id"] == "SPICE_ASSERT_FC_3DB" and c["verdict"] == "FAIL" for c in r1["checks"])

    # Control 2: Delete pull-down resistor R2 -> DC jumps to ~24V, f_c drops to ~15.9 Hz
    no_r2 = _mutate_part(enet_a, "R2", delete=True)
    r2 = run_spice_verification(no_r2, verify_spec=spec_a)
    assert r2["verdict"] == "FAIL" and r2["exit_code"] == 1
    assert r2["measurements"]["dc_v"] > 23.0
    assert r2["measurements"]["f_3db_hz"] == pytest.approx(15.915, rel=0.02)

    # Control 3: Miswire C1 pin 1 to adjacent net MCU_UART1_TX -> no low-pass filter on MCU_ADC0
    miswired = _mutate_part(enet_a, "C1", pin_override={"1": "MCU_UART1_TX"})
    r3 = run_spice_verification(miswired, verify_spec=spec_a)
    assert r3["verdict"] == "FAIL" and r3["exit_code"] == 1
    assert r3["measurements"]["f_3db_hz"] is None
    assert any(c["rule_id"] == "SPICE_ASSERT_FC_3DB" and c["verdict"] == "FAIL" for c in r3["checks"])

    # Control 4: Mismatched expected token triggers stale output rejection even with real ngspice
    r4 = run_spice_verification(enet_a, verify_spec=spec_a, expected_token_override="FORCED_OLD_TOKEN")
    assert r4["verdict"] == "FAIL" and r4["exit_code"] == 1
    assert r4["ngspice"]["reason"] == "SPICE_STALE_OUTPUT"


@pytest.mark.skipif(not HAS_NGSPICE, reason="ngspice executable not available in this environment")
def test_real_ngspice_cli_mcp_parity_and_report_card(tmp_path, capsys):
    spec_path = tmp_path / "case3_rev_a_spec.json"
    spec_path.write_text(json.dumps(_case3_spec("rev_a"), indent=2), encoding="utf-8")
    md_cli = tmp_path / "cli_spice.md"
    md_mcp = tmp_path / "mcp_spice.md"

    rc = cli_main(
        [
            "spice",
            "--project",
            str(CASE3_REV_A),
            "--verify-spec",
            str(spec_path),
            "--report-md",
            str(md_cli),
            "--json",
        ]
    )
    cli_out = json.loads(capsys.readouterr().out)
    mcp_out = dispatch_tool(
        "eda_export_spice",
        {
            "project_path": str(CASE3_REV_A),
            "verify_spec": str(spec_path),
            "report_md_out": str(md_mcp),
        },
    )
    assert rc == 0
    for key in ("verdict", "exit_code", "generation", "execution", "performance", "missing"):
        assert cli_out[key] == mcp_out[key]
    assert cli_out["measurements"]["dc_v"] == pytest.approx(mcp_out["measurements"]["dc_v"], rel=1e-6)
    assert cli_out["measurements"]["f_3db_hz"] == pytest.approx(mcp_out["measurements"]["f_3db_hz"], rel=1e-6)
    assert md_cli.is_file() and md_mcp.is_file()
    assert Path(mcp_out["report_json"]).is_file()
    assert "## Extracted Components" in md_cli.read_text(encoding="utf-8")
    assert "## Measured Results" in md_cli.read_text(encoding="utf-8")


@pytest.mark.skipif(not HAS_NGSPICE, reason="ngspice executable not available in this environment")
def test_real_ngspice_load_comparison_audio_bandpass_and_sweeps():
    enet_a = extract_enet_from_project(CASE3_REV_A)

    # 1. Load comparison: 10k load in parallel with R2=10k -> R_down=5k, V_dc=24*5/105=1.14286V, R_eq=4761.9 Ohm -> f_c=334.225 Hz
    loaded_spec = {
        "schema": SPEC_SCHEMA,
        "name": "case3_loaded_10k",
        "focus_net": "MCU_ADC0",
        "stim_net": "VDD24V",
        "limit_source": "Analytical RC divider with 10k load",
        "load": {"r_ohm": 10_000.0},
        "assertions": [
            {"id": "DC_LOADED", "metric": "dc_v", "target": 1.142857, "rel_tol": 0.01},
            {"id": "FC_LOADED", "metric": "f_3db_hz", "target": 334.2254, "rel_tol": 0.01},
        ],
    }
    r_load = run_spice_verification(enet_a, verify_spec=loaded_spec)
    assert r_load["verdict"] == "PASS"
    cmp = r_load["load_comparison"]
    assert cmp is not None
    assert cmp["dc_v_unloaded"] == pytest.approx(2.1818, rel=0.01)
    assert cmp["dc_v_loaded"] == pytest.approx(1.1429, rel=0.01)
    assert cmp["dc_shift_pct"] < -45.0
    assert cmp["f_3db_shift_pct"] > 85.0

    # 2. Second circuit batch: Audio input AC-coupling HPF (10uF + 10k -> ~1.59 Hz) + LPF (1k + 10nF -> ~15.9 kHz)
    audio_enet = {
        "components": {
            "c_in": {"props": {"Designator": "C1", "Value": "10uF"}, "pinInfoMap": {"1": {"net": "AUDIO_IN"}, "2": {"net": "AUDIO_MID"}}},
            "r_bias": {"props": {"Designator": "R1", "Value": "10kΩ"}, "pinInfoMap": {"1": {"net": "AUDIO_MID"}, "2": {"net": "GND"}}},
            "r_lpf": {"props": {"Designator": "R2", "Value": "1kΩ"}, "pinInfoMap": {"1": {"net": "AUDIO_MID"}, "2": {"net": "AUDIO_OUT"}}},
            "c_lpf": {"props": {"Designator": "C2", "Value": "10nF"}, "pinInfoMap": {"1": {"net": "AUDIO_OUT"}, "2": {"net": "GND"}}},
        }
    }
    audio_spec = {
        "schema": SPEC_SCHEMA,
        "name": "audio_ac_coupled_bandpass",
        "focus_net": "AUDIO_OUT",
        "stim_net": "AUDIO_IN",
        "hops": 3,
        "limit_source": "MixDeck-H7 analog front-end 20Hz-20kHz audio passband envelope",
        "sweep": {"f_start_hz": 0.1, "f_stop_hz": 1_000_000.0, "points_per_dec": 40},
        "assertions": [
            {"id": "HPF_LOW", "metric": "f_hp_3db_hz", "min": 1.0, "max": 2.5},
            {"id": "LPF_HIGH", "metric": "f_3db_hz", "min": 14_000.0, "max": 20_000.0},
            {"id": "GAIN_1KHZ", "metric": "gain_db_at_hz", "freq_hz": 1000.0, "min": -0.5, "max": 0.1},
            {"id": "ATTEN_100KHZ", "metric": "attenuation_at_hz", "freq_hz": 100_000.0, "min": 14.0},
        ],
    }
    r_audio = run_spice_verification(audio_enet, verify_spec=audio_spec)
    assert r_audio["verdict"] == "PASS"
    assert r_audio["measurements"]["f_hp_3db_hz"] == pytest.approx(1.59, rel=0.15)
    assert r_audio["measurements"]["f_3db_hz"] == pytest.approx(17_500.0, rel=0.15)

    # 3. Worst-case corners (R1 +-1%, R2 +-1%, C1 +-10% => 8 corners): wide spec passes, tight 1% spec exposes out-of-spec corners
    wide_spec = {
        "schema": SPEC_SCHEMA,
        "name": "case3_rev_a_wide_tol",
        "focus_net": "MCU_ADC0",
        "stim_net": "VDD24V",
        "limit_source": "1% R + 10% C production envelope",
        "assertions": [
            {"id": "DC_ENV", "metric": "dc_v", "min": 2.10, "max": 2.26},
            {"id": "FC_ENV", "metric": "f_3db_hz", "min": 155.0, "max": 200.0},
        ],
    }
    wc_pass = run_tolerance_corners(
        enet_a,
        focus_net="MCU_ADC0",
        stim_net="VDD24V",
        tolerances={"R1": 0.01, "R2": 0.01, "C1": 0.10},
        spec=wide_spec,
    )
    assert wc_pass["verdict"] == "PASS"
    assert wc_pass["total_corners"] == 8
    assert wc_pass["non_converged_rate"] == 0.0
    assert wc_pass["out_of_spec_count"] == 0
    assert wc_pass["envelope"]["f_3db_hz"]["min"] < 161.0
    assert wc_pass["envelope"]["f_3db_hz"]["max"] > 192.0

    # Tight 1% spec with 10% C1 tolerance MUST report out-of-spec corners (never cherry-pick!)
    wc_fail = run_tolerance_corners(
        enet_a,
        focus_net="MCU_ADC0",
        stim_net="VDD24V",
        tolerances={"R1": 0.01, "R2": 0.01, "C1": 0.10},
        spec=_case3_spec("rev_a"),
    )
    assert wc_fail["verdict"] == "FAIL"
    assert wc_fail["out_of_spec_count"] == 8

    # 4. Seeded Monte Carlo with explicit Gaussian distribution
    mc_res = run_monte_carlo(
        enet_a,
        focus_net="MCU_ADC0",
        stim_net="VDD24V",
        tolerances={"R1": 0.01, "R2": 0.01, "C1": 0.10},
        mc_config={"distribution": "gaussian", "seed": 20261215, "samples": 6},
        spec=wide_spec,
    )
    assert mc_res["verdict"] == "PASS"
    assert mc_res["samples_requested"] == 6
    assert mc_res["non_converged_rate"] == 0.0
    assert mc_res["summary"]["f_3db_hz"]["count"] == 6
