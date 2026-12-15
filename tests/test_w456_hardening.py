"""Red-team hardening tests locking down 16 defects found during W4-W6 audit."""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path

from agent_eda_flow.blocks import instantiate_block
from agent_eda_flow.candidate_optimizer import (
    VERIFICATION_PLAN_SCHEMA,
    measure_board_candidate,
    optimize_board_candidates,
)
from agent_eda_flow.cli import main as cli_main
from agent_eda_flow.diff_engine import diff_projects
from agent_eda_flow.eprj3_parser import (
    extract_enet_from_project,
    load_project_docs,
    parse_pcb_from_docs,
)
from agent_eda_flow.mcp_server import dispatch_tool
from agent_eda_flow.module_contracts import (
    CONTRACT_SCHEMA,
    analyze_contract_change_impact,
    verify_module_contracts,
)
from agent_eda_flow.pcb_writer import PcbPatch, TrackSpec, write_pcb_patch
from agent_eda_flow.spice_gen import generate_spice_deck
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
CASE3_B = REPO_ROOT / "examples" / "case3-industrial-io-spice-handoff" / "rev_b"


def _blocks_to_enet(block_instances: list[dict], extra_comps: dict | None = None, start_idx: int = 1) -> dict:
    comps: dict[str, dict] = {}
    counters: dict[str, int] = {}
    cid = 1
    for blk in block_instances:
        for p in blk["parts"]:
            pref = p["ref_prefix"]
            counters[pref] = counters.get(pref, start_idx - 1) + 1
            des = f"{pref}{counters[pref]}"
            comps[f"c{cid}"] = {
                "props": {
                    "Designator": des,
                    "Value": p.get("value") or "",
                    "Manufacturer Part": p.get("mpn") or "",
                    "Supplier Part": p.get("lcsc") or "",
                    "FootprintName": p.get("footprint") or "",
                    "Add into BOM": "no" if p.get("dnp") else "yes",
                },
                "pinInfoMap": {str(k): {"net": v} for k, v in p["pins"].items()},
            }
            cid += 1
    if extra_comps:
        for k, v in extra_comps.items():
            comps[k] = copy.deepcopy(v)
    return {"components": comps}


def test_w4_hardening_boundless_target_unmeasured_corners_spaces_and_fb_dnp(tmp_path):
    # W4-1: `target` without `rel_tol`/`abs_tol`/`min`/`max` MUST be UNMEASURED, never PASS!
    rows, _ = evaluate_assertions(
        {"f_3db_hz": 99999.0},
        {
            "schema": SPEC_SCHEMA,
            "limit_source": "test",
            "assertions": [{"id": "NO_TOL", "metric": "f_3db_hz", "target": 175.0}],
        },
    )
    assert rows[0]["verdict"] == "UNMEASURED"
    assert rows[0].get("reason") == "NO_TOLERANCE_DECLARED_FOR_TARGET"

    # W4-2a: Empty tolerances in corners/MC MUST be UNMEASURED, never PASS!
    enet_a = extract_enet_from_project(CASE3_A)
    c_empty = run_tolerance_corners(enet_a, focus_net="MCU_ADC0", stim_net="VDD24V", tolerances={})
    assert c_empty["verdict"] == "UNMEASURED"
    mc_empty = run_monte_carlo(
        enet_a,
        focus_net="MCU_ADC0",
        stim_net="VDD24V",
        tolerances={},
        mc_config={"distribution": "uniform", "seed": 1, "samples": 2},
    )
    assert mc_empty["verdict"] == "UNMEASURED"

    # W4-4: Ferrite bead with Value="DNP" lands in skipped_dnp, NOT invalid_elements!
    fb_enet = {
        "components": {
            "r1": {"props": {"Designator": "R1", "Value": "10kΩ"}, "pinInfoMap": {"1": {"net": "SIG_IN"}, "2": {"net": "SIG_OUT"}}},
            "c1": {"props": {"Designator": "C1", "Value": "100nF"}, "pinInfoMap": {"1": {"net": "SIG_OUT"}, "2": {"net": "GND"}}},
            "fb1": {"props": {"Designator": "FB1", "Value": "DNP"}, "pinInfoMap": {"1": {"net": "SIG_OUT"}, "2": {"net": "SIG_ALT"}}},
        }
    }
    deck = generate_spice_deck(fb_enet, focus_net="SIG_OUT", stim_net="SIG_IN")
    assert deck["ok"] is True
    assert any(d["des"] == "FB1" for d in deck["skipped_dnp"])

    if find_ngspice() is not None:
        # W4-2b: Spec missing limit_source makes every corner UNMEASURED -> corners MUST be UNMEASURED, never PASS!
        unm_spec = {
            "schema": SPEC_SCHEMA,
            "focus_net": "MCU_ADC0",
            "stim_net": "VDD24V",
            "assertions": [{"id": "FC_NO_SRC", "metric": "f_3db_hz", "target": 175.0, "rel_tol": 0.1}],
        }
        c_unm = run_tolerance_corners(enet_a, focus_net="MCU_ADC0", stim_net="VDD24V", tolerances={"R1": 0.01}, spec=unm_spec)
        assert c_unm["verdict"] == "UNMEASURED"
        mc_unm = run_monte_carlo(
            enet_a,
            focus_net="MCU_ADC0",
            stim_net="VDD24V",
            tolerances={"R1": 0.01},
            mc_config={"distribution": "uniform", "seed": 42, "samples": 2},
            spec=unm_spec,
        )
        assert mc_unm["verdict"] == "UNMEASURED"

        # W4-3: Artifact dir containing BOTH non-ASCII Chinese & spaces works cleanly in ngspice batch mode!
        spaced_dir = tmp_path / "测试目录 with spaces"
        good_spec = {
            "schema": SPEC_SCHEMA,
            "name": "safe\n.include /etc/passwd",
            "focus_net": "MCU_ADC0",
            "stim_net": "VDD24V",
            "limit_source": "1/(2*pi*9.09k*100nF)=175.07Hz",
            "assertions": [{"id": "FC", "metric": "f_3db_hz", "target": 175.07, "rel_tol": 0.02}],
        }
        sp_res = run_spice_verification(enet_a, verify_spec=good_spec, artifact_dir=spaced_dir)
        assert sp_res["verdict"] == "PASS" and sp_res["exit_code"] == 0

    # W4-7: Zero AC magnitude (dead/shorted output) produces real measurements -> FAIL, not parse crash/UNMEASURED
    dc_f = tmp_path / "dc_dead.dat"
    ac_f = tmp_path / "ac_dead.dat"
    dc_f.write_text("v(out)\n0.0\n", encoding="utf-8")
    ac_f.write_text("frequency vdb(out) vm(out) vp(out)\n1.0 -300.0 0.0 0.0\n10.0 -300.0 0.0 0.0\n100.0 -300.0 0.0 0.0\n", encoding="utf-8")
    from agent_eda_flow.spice_verify import extract_measurements

    dead_meas = extract_measurements(dc_f, ac_f, focus_node="out")
    assert dead_meas["dc_v"] == 0.0 and dead_meas["f_3db_hz"] is None
    dead_rows, _ = evaluate_assertions(
        dead_meas,
        {
            "schema": SPEC_SCHEMA,
            "limit_source": "dead-output test",
            "assertions": [{"id": "FC", "metric": "f_3db_hz", "target": 175.0, "rel_tol": 0.05}],
        },
    )
    assert dead_rows[0]["verdict"] == "FAIL"


def test_w5_hardening_locked_nets_unmeasured_limits_and_missing_loop_ref(tmp_path):
    src = tmp_path / "case1_src"
    shutil.copytree(CASE1, src)

    # First produce a routed board so we can test immutable locked_nets directly
    routed = tmp_path / "case1_routed"
    base_res = optimize_board_candidates(
        src,
        out_path=routed,
        stackup_code="JLC04161H-7628",
        strategies=[{"id": "A_only", "grid_scale": 1.0, "seed_offset": 0, "with_ground_stitch": False}],
        max_rounds=0,
    )
    assert base_res["verdict"] == "PASS"
    base_pcb = parse_pcb_from_docs(load_project_docs(routed))
    sample_net = next(t.net for t in base_pcb.tracks if t.net and t.net.upper() != "GND")

    # W5-1: Verification plan with max_length_mil but NO limit_source -> MUST return UNMEASURED / 2, never PASS!
    plan_no_src = {
        "schema": VERIFICATION_PLAN_SCHEMA,
        "source": "hardening-test",
        "immutable": {"preserve_outline": False},
        "paths": [{"id": "P1", "net": sample_net, "max_length_mil": 50000.0}],
    }
    res_unm = optimize_board_candidates(
        src,
        out_path=tmp_path / "case1_unm",
        stackup_code="JLC04161H-7628",
        verification_plan=plan_no_src,
        strategies=[{"id": "A_only", "grid_scale": 1.0, "seed_offset": 0, "with_ground_stitch": False}],
        max_rounds=0,
    )
    assert res_unm["verdict"] == "UNMEASURED" and res_unm["exit_code"] == 2

    # W5-2: Mutating a track on a locked_net MUST trigger IMMUTABLE_LOCKED_NET_CHANGED!
    mutated = tmp_path / "case1_mut_net"
    shutil.copytree(routed, mutated)
    write_pcb_patch(
        mutated,
        PcbPatch(tracks=[TrackSpec(net=sample_net, layer_id=1, x1=100.0, y1=100.0, x2=250.0, y2=100.0, width=10.0)]),
    )
    plan_locked = {
        "schema": VERIFICATION_PLAN_SCHEMA,
        "source": "hardening-test",
        "immutable": {"locked_nets": [sample_net], "preserve_outline": True},
    }
    m_lock = measure_board_candidate(
        mutated,
        baseline_pcb=base_pcb,
        frozen_required_nets={sample_net},
        vplan=plan_locked,
    )
    assert any(v["code"] == "IMMUTABLE_LOCKED_NET_CHANGED" for v in m_lock["immutable_violations"])
    assert m_lock["verdict"] == "FAIL"

    # W5-3: Missing cap_ref / ic_ref in power_loops MUST FAIL (never silently skip!)
    plan_bad_loop = {
        "schema": VERIFICATION_PLAN_SCHEMA,
        "source": "hardening-test",
        "power_loops": [{"id": "MISSING_CAP", "cap_ref": "C999_NOPE", "ic_ref": "U1", "max_distance_mil": 200.0, "limit_source": "datasheet"}],
    }
    m_loop = measure_board_candidate(
        routed,
        baseline_pcb=base_pcb,
        frozen_required_nets={sample_net},
        vplan=plan_bad_loop,
    )
    assert m_loop["loop_violations"] >= 1
    assert "POWER_LOOP_REF_MISSING" in m_loop["hard_error_codes"]
    assert m_loop["verdict"] == "FAIL"

    # W5-6: Failed eprj3 netcheck or board_plan inside layout_res MUST count as hard errors (never PASS!)
    m_nc = measure_board_candidate(
        routed,
        baseline_pcb=base_pcb,
        frozen_required_nets={sample_net},
        layout_res={"signoff": {"netcheck_ok": False, "erc_errors": 1, "board_plan": {"passed": False}}},
    )
    assert m_nc["verdict"] == "FAIL"
    assert {"EPRJ3_NETCHECK_FAILED", "EPRJ3_ERC_ERROR", "BOARD_PLAN_FAILED"}.issubset(set(m_nc["hard_error_codes"]))


def test_w6_hardening_power_en_gnd_multi_reg_and_sw_cap():
    buck_5v = instantiate_block("ind.power.buck_24v_5v_tps54360", 0)
    # Build a second TPS54360 (24V -> 3.3V) sharing VDD24V
    buck_3v3 = instantiate_block(
        "ind.power.buck_24v_5v_tps54360",
        1,
        port_bindings={"VIN_24V": "VDD24V", "VOUT_5V": "VCC3V3"},
    )
    # Adjust buck_3v3 top resistor to ~31.6k for ~3.3V (0.8 * (1 + 31.6/10.2) = 3.28V)
    for p in buck_3v3["parts"]:
        if p.get("value") == "53.6kΩ":
            p["value"] = "31.6kΩ"

    enet_dual = _blocks_to_enet([buck_5v, buck_3v3])
    contract_5v = {
        "schema": CONTRACT_SCHEMA,
        "modules": [
            {
                "id": "buck_5v",
                "kind": "power",
                "datasheet_source": "TI TPS54360 SLVSBB4E",
                "regulator_mpn": "TPS54360",
                "vin_net": "VDD24V",
                "vout_net": "VCC5V",
                "vin_pin": "2",
                "sw_pin": "8",
                "fb_pin": "5",
                "en_pin": "3",
                "target_vout_v": 5.0,
                "vref_v": 0.80,
                "min_output_caps": 2,
            }
        ],
    }
    assert verify_module_contracts(enet_dual, contract_5v)["verdict"] == "PASS"

    # W6-2: Short active-high EN pin of 5V regulator (U1) to GND -> MUST FAIL with MOD_PWR_EN_TIED_TO_GND!
    en_gnd = copy.deepcopy(enet_dual)
    u5v = next(c for c in en_gnd["components"].values() if c["props"]["Designator"] == "U1")
    u5v["pinInfoMap"]["3"]["net"] = "GND"
    r_en = verify_module_contracts(en_gnd, contract_5v)
    assert r_en["verdict"] == "FAIL"
    assert any(f["code"] == "MOD_PWR_EN_TIED_TO_GND" for f in r_en["findings"])
    # Explicit active-low enable polarity allows EN tied to GND
    contract_act_low = copy.deepcopy(contract_5v)
    contract_act_low["modules"][0]["en_active_low"] = True
    assert verify_module_contracts(en_gnd, contract_act_low)["verdict"] == "PASS"

    # W6-3a: Break 5V buck inductor (DNP) on dual-buck board -> MUST NOT mistakenly select the 3.3V regulator!
    # Should locate the 5V regulator via its FB divider to VCC5V and report MOD_PWR_SUPPLY_PATH_BROKEN!
    open_l = copy.deepcopy(enet_dual)
    for c in open_l["components"].values():
        if c["props"]["Designator"].startswith("L") and any(p["net"] == "VCC5V" for p in c["pinInfoMap"].values()):
            c["props"]["Add into BOM"] = "no"
    r_open_l = verify_module_contracts(open_l, contract_5v)
    assert r_open_l["verdict"] == "FAIL"
    assert any(f["code"] == "MOD_PWR_SUPPLY_PATH_BROKEN" for f in r_open_l["findings"])

    # W6-3b: A capacitor placed on the SW node (upstream of inductor L) MUST NOT count as a VCC5V output decoupling cap!
    single_buck = _blocks_to_enet([buck_5v])
    sw_net = next(
        c["pinInfoMap"]["8"]["net"]
        for c in single_buck["components"].values()
        if "TPS54360" in c["props"]["Manufacturer Part"]
    )
    # Remove all real VCC5V output caps, then add 2 bogus caps on SW->GND
    to_del = [
        cid
        for cid, c in single_buck["components"].items()
        if c["props"]["Designator"].startswith("C")
        and any(p["net"] == "VCC5V" for p in c["pinInfoMap"].values())
        and any(p["net"] == "GND" for p in c["pinInfoMap"].values())
    ]
    for cid in to_del:
        del single_buck["components"][cid]
    single_buck["components"]["c_sw1"] = {"props": {"Designator": "C91", "Value": "22uF"}, "pinInfoMap": {"1": {"net": sw_net}, "2": {"net": "GND"}}}
    single_buck["components"]["c_sw2"] = {"props": {"Designator": "C92", "Value": "22uF"}, "pinInfoMap": {"1": {"net": sw_net}, "2": {"net": "GND"}}}
    r_swcap = verify_module_contracts(single_buck, contract_5v)
    assert r_swcap["verdict"] == "FAIL"
    assert any(f["code"] == "MOD_PWR_DECOUPLING_MISSING" for f in r_swcap["findings"])


def test_w6_hardening_analog_spice_unmeasured_custom_opamp_and_load(monkeypatch):
    # W6-4: Custom dual op-amp OPA1656 + output load resistor R_LOAD
    enet = {
        "components": {
            "r1": {"props": {"Designator": "R1", "Value": "10kΩ"}, "pinInfoMap": {"1": {"net": "AUD_IN"}, "2": {"net": "AUD_FILT"}}},
            "c1": {"props": {"Designator": "C1", "Value": "1nF"}, "pinInfoMap": {"1": {"net": "AUD_FILT"}, "2": {"net": "GND"}}},
            "u_op": {
                "props": {"Designator": "U1", "Value": "OPA1656", "Manufacturer Part": "OPA1656IDR"},
                "pinInfoMap": {
                    "1": {"net": "AUD_OUT"},
                    "2": {"net": "AUD_OUT"},
                    "3": {"net": "AUD_FILT"},
                    "4": {"net": "GND"},
                    "8": {"net": "VCC5V"},
                },
            },
            "r_load": {"props": {"Designator": "R2", "Value": "10kΩ"}, "pinInfoMap": {"1": {"net": "AUD_OUT"}, "2": {"net": "GND"}}},
            "tp1": {"props": {"Designator": "TP1", "Value": "TP"}, "pinInfoMap": {"1": {"net": "AUD_OUT"}}},
        }
    }
    contract = {
        "schema": CONTRACT_SCHEMA,
        "modules": [
            {
                "id": "opa1656_stage",
                "kind": "analog_channel",
                "datasheet_source": "TI OPA1656 SBOS910",
                "input_net": "AUD_IN",
                "output_net": "AUD_OUT",
                "opamp_mpn": "OPA1656",
                "opamp_unit": "A",
                "testpoint_nets": ["AUD_OUT"],
                "load_check": {"net": "AUD_OUT", "min_ohm": 1000.0, "max_ohm": 50000.0},
                "spice_spec": {
                    "schema": SPEC_SCHEMA,
                    "name": "opa_pre_rc",
                    "focus_net": "AUD_FILT",
                    "stim_net": "AUD_IN",
                    "limit_source": "1/(2*pi*10k*1nF)=15915Hz",
                    "assertions": [{"id": "FC", "metric": "f_3db_hz", "target": 15915.49, "rel_tol": 0.02}],
                },
            }
        ],
    }

    # Custom OPA1656 + valid 10k load passes!
    assert verify_module_contracts(enet, contract, verify_spice=False)["verdict"] == "PASS"

    # Drop output load resistor -> MOD_ANA_LOAD_MISSING!
    no_load = copy.deepcopy(enet)
    del no_load["components"]["r_load"]
    r_nl = verify_module_contracts(no_load, contract, verify_spice=False)
    assert r_nl["verdict"] == "FAIL" and any(f["code"] == "MOD_ANA_LOAD_MISSING" for f in r_nl["findings"])

    # Invalid opamp_unit="C" -> fails explicitly instead of silently skipping!
    bad_unit = copy.deepcopy(contract)
    bad_unit["modules"][0]["opamp_unit"] = "C"
    assert verify_module_contracts(enet, bad_unit, verify_spice=False)["verdict"] == "FAIL"

    # W6-1: verify_spice=True when ngspice is unavailable MUST return UNMEASURED / 2, NEVER PASS!
    import agent_eda_flow.spice_verify as sv

    monkeypatch.setattr(sv, "find_ngspice", lambda _bin=None: None)
    r_unm = verify_module_contracts(enet, contract, verify_spice=True)
    assert r_unm["verdict"] == "UNMEASURED" and r_unm["exit_code"] == 2


def test_w6_hardening_change_impact_dnp_internal_nets_and_diff_cli_mcp(tmp_path, capsys):
    # W6-5: DNP toggle & internal net value change MUST trigger affected_modules & invalidated_evidence!
    enet_old = {
        "components": {
            "r1": {"props": {"Designator": "R1", "Value": "10kΩ", "Add into BOM": "yes"}, "pinInfoMap": {"1": {"net": "AUD_IN"}, "2": {"net": "AUD_FILT"}}},
            "c1": {"props": {"Designator": "C1", "Value": "1nF", "Add into BOM": "yes"}, "pinInfoMap": {"1": {"net": "AUD_FILT"}, "2": {"net": "GND"}}},
            "fb1": {"props": {"Designator": "FB1", "Value": "600Ω@100MHz", "Add into BOM": "yes"}, "pinInfoMap": {"1": {"net": "VCC5V"}, "2": {"net": "VCC5V_FILT"}}},
            "u1": {
                "props": {"Designator": "U1", "Value": "LM358", "Manufacturer Part": "LM358", "Add into BOM": "yes"},
                "pinInfoMap": {"1": {"net": "AUD_OUT"}, "2": {"net": "AUD_OUT"}, "3": {"net": "AUD_FILT"}, "4": {"net": "GND"}, "8": {"net": "VCC5V_FILT"}},
            },
        }
    }
    contract = {
        "schema": CONTRACT_SCHEMA,
        "modules": [
            {
                "id": "aud_ch",
                "kind": "analog_channel",
                "datasheet_source": "TI LM358",
                "input_net": "AUD_IN",
                "output_net": "AUD_OUT",
                "opamp_mpn": "LM358",
                "opamp_unit": "A",
            }
        ],
    }

    # Change internal filter cap C1 (AUD_FILT -> GND) from 1nF to 10nF
    enet_c1 = copy.deepcopy(enet_old)
    enet_c1["components"]["c1"]["props"]["Value"] = "10nF"
    imp_c1 = analyze_contract_change_impact(enet_old, enet_c1, contract)
    assert "aud_ch" in imp_c1["affected_modules"]
    assert "SPICE_SIMULATION" in imp_c1["invalidated_evidence"]

    # Toggle FB1 DNP (Add into BOM yes -> no) -> MUST be recorded in changed_pins!
    enet_dnp = copy.deepcopy(enet_old)
    enet_dnp["components"]["fb1"]["props"]["Add into BOM"] = "no"
    imp_dnp = analyze_contract_change_impact(enet_old, enet_dnp, contract)
    assert any(ch.get("ref") == "FB1" and ch.get("change") == "dnp_toggled" for ch in imp_dnp["changed_pins"])

    # W6-6 & W6-7: CLI `audit` emits top-level verdict/exit_code, AND `diff` CLI/MCP expose `--module-contracts` + ECO.md section!
    c3_contract = {
        "schema": CONTRACT_SCHEMA,
        "modules": [
            {
                "id": "adc_input",
                "kind": "analog_channel",
                "datasheet_source": "Case 3 ADC divider",
                "input_net": "VDD24V",
                "output_net": "MCU_ADC0",
            }
        ],
    }
    con_p = tmp_path / "c3_contracts.json"
    con_p.write_text(json.dumps(c3_contract, indent=2), encoding="utf-8")
    eco_p = tmp_path / "ECO.md"

    # CLI audit verdict/exit_code parity
    rc_aud = cli_main(["audit", "--project", str(CASE3_A), "--module-contracts", str(con_p), "--json"])
    aud_cli = json.loads(capsys.readouterr().out)
    assert "verdict" in aud_cli and "exit_code" in aud_cli and aud_cli["exit_code"] == rc_aud

    # diff_projects + CLI diff + MCP eda_diff_revisions all populate contract_impact & ECO.md
    d_py = diff_projects(CASE3_A, CASE3_B, eco_md_out=eco_p, module_contracts_path=con_p)
    assert "adc_input" in d_py["contract_impact"]["affected_modules"]
    assert "SPICE_SIMULATION" in d_py["contract_impact"]["invalidated_evidence"]
    eco_txt = eco_p.read_text(encoding="utf-8")
    assert "adc_input" in eco_txt and "SPICE_SIMULATION" in eco_txt

    rc_diff = cli_main(["diff", "--old", str(CASE3_A), "--new", str(CASE3_B), "--module-contracts", str(con_p), "--json"])
    diff_cli = json.loads(capsys.readouterr().out)
    diff_mcp = dispatch_tool("eda_diff_revisions", {"old_path": str(CASE3_A), "new_path": str(CASE3_B), "module_contracts": str(con_p)})
    assert rc_diff == 0
    assert diff_cli["contract_impact"]["affected_modules"] == diff_mcp["contract_impact"]["affected_modules"] == ["adc_input"]
