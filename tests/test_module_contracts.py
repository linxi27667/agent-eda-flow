"""W6 Reusable Circuit Module Contracts: Power, Digital Interface, Analog & Repeated Channels."""

from __future__ import annotations

import copy
import json

from agent_eda_flow.blocks import instantiate_block
from agent_eda_flow.cli import main as cli_main
from agent_eda_flow.mcp_server import dispatch_tool
from agent_eda_flow.module_contracts import (
    CONTRACT_SCHEMA,
    analyze_contract_change_impact,
    verify_module_contracts,
)
from agent_eda_flow.spice_verify import SPEC_SCHEMA, find_ngspice


def _blocks_to_enet(block_instances: list[dict], extra_comps: dict | None = None, start_idx: int = 1) -> dict:
    """Convert instantiated industrial blocks into an `.enet` dict with unique designators."""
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


def test_w6_power_contract_renumber_invariant_and_fault_injection():
    buck = instantiate_block("ind.power.buck_24v_5v_tps54360", 0)
    load_ic = {
        "u_load": {
            "props": {"Designator": "U50", "Value": "LOAD_5V", "Manufacturer Part": "LOAD_5V"},
            "pinInfoMap": {"1": {"net": "VCC5V_FILT"}, "2": {"net": "GND"}},
        },
        "fb_load": {
            "props": {"Designator": "FB1", "Value": "600Ω@100MHz", "Manufacturer Part": "FB0603"},
            "pinInfoMap": {"1": {"net": "VCC5V"}, "2": {"net": "VCC5V_FILT"}},
        },
    }
    enet = _blocks_to_enet([buck], extra_comps=load_ic)

    contract = {
        "schema": CONTRACT_SCHEMA,
        "modules": [
            {
                "id": "buck_24v_to_5v",
                "kind": "power",
                "datasheet_source": "TI TPS54360 SLVSBB4E §8.2.2 (Vref=0.80V)",
                "regulator_mpn": "TPS54360",
                "vin_range_v": [8.0, 36.0],
                "target_vout_v": 5.0,
                "vout_tol_rel": 0.03,
                "vref_v": 0.80,
                "vin_net": "VDD24V",
                "vout_net": "VCC5V",
                "vin_pin": "2",
                "sw_pin": "8",
                "fb_pin": "5",
                "en_pin": "3",
                "min_output_caps": 2,
                "load_domains": [{"ref": "U50", "pin": "1", "expected_net": "VCC5V"}],
            }
        ],
    }

    # 1. Nominal block passes
    ok = verify_module_contracts(enet, contract)
    assert ok["verdict"] == "PASS" and ok["exit_code"] == 0
    assert abs(ok["modules"]["buck_24v_to_5v"]["detail"]["computed_vout_v"] - 5.004) < 0.05

    # 2. Renumbering ALL block parts (+80 offset) & renaming nets still passes!
    buck_ren = instantiate_block(
        "ind.power.buck_24v_5v_tps54360", 1, port_bindings={"VIN_24V": "BUS_24V", "VOUT_5V": "RAIL_5V"}
    )
    load_ren = copy.deepcopy(load_ic)
    load_ren["fb_load"]["pinInfoMap"]["1"]["net"] = "RAIL_5V"
    enet_ren = _blocks_to_enet([buck_ren], extra_comps=load_ren, start_idx=80)
    contract_ren = copy.deepcopy(contract)
    contract_ren["modules"][0]["vin_net"] = "BUS_24V"
    contract_ren["modules"][0]["vout_net"] = "RAIL_5V"
    contract_ren["modules"][0]["load_domains"][0]["expected_net"] = "RAIL_5V"
    assert verify_module_contracts(enet_ren, contract_ren)["verdict"] == "PASS"

    # 3. Fault A: Swap feedback top/bottom resistors (53.6k <-> 10.2k => Vout drops to 0.95V!)
    swapped = copy.deepcopy(enet)
    for c in swapped["components"].values():
        if c["props"]["Value"] == "53.6kΩ":
            c["props"]["Value"] = "10.2kΩ"
        elif c["props"]["Value"] == "10.2kΩ":
            c["props"]["Value"] = "53.6kΩ"
    r_swap = verify_module_contracts(swapped, contract)
    assert r_swap["verdict"] == "FAIL"
    assert any(f["code"] == "MOD_PWR_FB_RATIO_MISMATCH" for f in r_swap["findings"])

    # 4. Fault B: Break series ferrite bead FB1 -> load loses expected power domain
    open_bead = copy.deepcopy(enet)
    open_bead["components"]["fb_load"]["props"]["Add into BOM"] = "no"
    r_bead = verify_module_contracts(open_bead, contract)
    assert r_bead["verdict"] == "FAIL"
    assert any(f["code"] == "MOD_PWR_WRONG_DOMAIN" for f in r_bead["findings"])

    # 5. Fault C: Connect load U50.1 to wrong voltage domain VDD24V
    wrong_rail = copy.deepcopy(enet)
    wrong_rail["components"]["u_load"]["pinInfoMap"]["1"]["net"] = "VDD24V"
    r_rail = verify_module_contracts(wrong_rail, contract)
    assert r_rail["verdict"] == "FAIL"
    assert any(f["code"] == "MOD_PWR_WRONG_DOMAIN" for f in r_rail["findings"])

    # 6. Missing datasheet_source -> UNMEASURED / 2 (never silently PASS)
    no_src = copy.deepcopy(contract)
    no_src["modules"][0]["datasheet_source"] = ""
    r_unm = verify_module_contracts(enet, no_src)
    assert r_unm["verdict"] == "UNMEASURED" and r_unm["exit_code"] == 2


def test_w6_digital_interface_pinmux_and_firmware_drift(tmp_path):
    # Minimal STM32H743ZI LQFP-144 MCU with QSPI_IO2 on legal PF7 (pin 19) + TP1
    enet = {
        "components": {
            "u1": {
                "props": {
                    "Designator": "U1",
                    "Value": "STM32H743ZIT6",
                    "Manufacturer Part": "STM32H743ZIT6",
                    "FootprintName": "LQFP-144",
                },
                "pinInfoMap": {
                    "1": {"name": "PE2", "net": "SAI1_MCLK_A"},
                    "19": {"name": "PF7", "net": "QSPI_IO2"},
                    "71": {"name": "VCAP_1", "net": "VCAP_1"},
                    "106": {"name": "VCAP_2", "net": "VCAP_2"},
                },
            },
            "c_vcap1": {"props": {"Designator": "C1", "Value": "2.2uF"}, "pinInfoMap": {"1": {"net": "VCAP_1"}, "2": {"net": "GND"}}},
            "c_vcap2": {"props": {"Designator": "C2", "Value": "2.2uF"}, "pinInfoMap": {"1": {"net": "VCAP_2"}, "2": {"net": "GND"}}},
            "tp1": {"props": {"Designator": "TP1", "Value": "TP"}, "pinInfoMap": {"1": {"net": "QSPI_IO2"}}},
        }
    }
    fw_good = tmp_path / "board_pins.h"
    fw_good.write_text("#define BOARD_QSPI_IO2_PIN PF7\n#define BOARD_SAI1_MCLK_A_PIN PE2\n", encoding="utf-8")

    contract = {
        "schema": CONTRACT_SCHEMA,
        "modules": [
            {
                "id": "h743_qspi_if",
                "kind": "digital_interface",
                "datasheet_source": "ST DS12110 STM32H743ZIT6 Table 11",
                "mcu_mpn": "STM32H743ZI",
                "signals": [
                    {"role": "QSPI_IO2", "gpio": "PF7", "net": "QSPI_IO2", "testpoint_required": True},
                    {"role": "SAI1_MCLK_A", "gpio": "PE2", "net": "SAI1_MCLK_A"},
                ],
            }
        ],
    }

    assert verify_module_contracts(enet, contract, firmware_path=fw_good)["verdict"] == "PASS"

    # Fault 1: Move QSPI_IO2 onto occupied PE2 -> fails both PinMux/signal binding and firmware drift!
    conflict = copy.deepcopy(enet)
    conflict["components"]["u1"]["pinInfoMap"]["1"]["net"] = "QSPI_IO2"
    conflict["components"]["u1"]["pinInfoMap"]["19"]["net"] = "NC"
    r_conf = verify_module_contracts(conflict, contract, firmware_path=fw_good)
    assert r_conf["verdict"] == "FAIL"
    codes = {f["code"] for f in r_conf["findings"]}
    assert "MOD_DIG_SIGNAL_MISMATCH" in codes
    assert "MOD_DIG_FIRMWARE_DRIFT" in codes

    # Fault 2: Impact analysis lists firmware macro & invalidated evidence
    impact = analyze_contract_change_impact(enet, conflict, contract)
    assert "h743_qspi_if" in impact["affected_modules"]
    assert "FIRMWARE_PIN_CONTRACT" in impact["invalidated_evidence"]
    assert any("QSPI_IO2" in item for item in impact["firmware_items_to_recheck"])


def test_w6_analog_stereo_opamp_mismatch_and_spice_link():
    # Stereo audio buffer using dual LM358: Unit A (1/2/3) = Left, Unit B (7/6/5) = Right + testpoints
    enet = {
        "components": {
            "r_l1": {"props": {"Designator": "R1", "Value": "10kΩ"}, "pinInfoMap": {"1": {"net": "AUD_L_IN"}, "2": {"net": "AUD_L_FILT"}}},
            "c_l1": {"props": {"Designator": "C1", "Value": "1nF"}, "pinInfoMap": {"1": {"net": "AUD_L_FILT"}, "2": {"net": "GND"}}},
            "r_r1": {"props": {"Designator": "R2", "Value": "10kΩ"}, "pinInfoMap": {"1": {"net": "AUD_R_IN"}, "2": {"net": "AUD_R_FILT"}}},
            "c_r1": {"props": {"Designator": "C2", "Value": "1nF"}, "pinInfoMap": {"1": {"net": "AUD_R_FILT"}, "2": {"net": "GND"}}},
            "u_op": {
                "props": {"Designator": "U1", "Value": "LM358", "Manufacturer Part": "LM358ADRG"},
                "pinInfoMap": {
                    "1": {"net": "AUD_L_OUT"},
                    "2": {"net": "AUD_L_OUT"},
                    "3": {"net": "AUD_L_FILT"},
                    "4": {"net": "GND"},
                    "5": {"net": "AUD_R_FILT"},
                    "6": {"net": "AUD_R_OUT"},
                    "7": {"net": "AUD_R_OUT"},
                    "8": {"net": "VCC5V"},
                },
            },
            "tp_l": {"props": {"Designator": "TP1", "Value": "TP"}, "pinInfoMap": {"1": {"net": "AUD_L_OUT"}}},
            "tp_r": {"props": {"Designator": "TP2", "Value": "TP"}, "pinInfoMap": {"1": {"net": "AUD_R_OUT"}}},
        }
    }
    contract = {
        "schema": CONTRACT_SCHEMA,
        "modules": [
            {
                "id": "stereo_left",
                "kind": "analog_channel",
                "datasheet_source": "TI LM358 SLOS068 & MixDeck-H7 LPF fc=15.9kHz",
                "input_net": "AUD_L_IN",
                "output_net": "AUD_L_OUT",
                "forbidden_cross_nets": ["AUD_R_OUT"],
                "opamp_mpn": "LM358",
                "opamp_unit": "A",
                "testpoint_nets": ["AUD_L_OUT"],
                "spice_spec": {
                    "schema": SPEC_SCHEMA,
                    "name": "left_rc_pre_buffer",
                    "focus_net": "AUD_L_FILT",
                    "stim_net": "AUD_L_IN",
                    "limit_source": "1 / (2*pi*10k*1nF) = 15915 Hz",
                    "assertions": [{"id": "FC_L", "metric": "f_3db_hz", "target": 15915.49, "rel_tol": 0.02}],
                },
            },
            {
                "id": "stereo_right",
                "kind": "analog_channel",
                "datasheet_source": "TI LM358 SLOS068",
                "input_net": "AUD_R_IN",
                "output_net": "AUD_R_OUT",
                "forbidden_cross_nets": ["AUD_L_OUT"],
                "opamp_mpn": "LM358",
                "opamp_unit": "B",
                "testpoint_nets": ["AUD_R_OUT"],
            },
        ],
    }

    res = verify_module_contracts(enet, contract, verify_spice=(find_ngspice() is not None))
    assert res["verdict"] == "PASS"

    # Fault 1: Swap Left & Right op-amp outputs -> catches both stereo channel swap & multi-unit mismatch!
    swapped = copy.deepcopy(enet)
    swapped["components"]["u_op"]["pinInfoMap"]["1"]["net"] = "AUD_R_OUT"
    swapped["components"]["u_op"]["pinInfoMap"]["2"]["net"] = "AUD_R_OUT"
    swapped["components"]["u_op"]["pinInfoMap"]["7"]["net"] = "AUD_L_OUT"
    swapped["components"]["u_op"]["pinInfoMap"]["6"]["net"] = "AUD_L_OUT"
    r_sw = verify_module_contracts(swapped, contract)
    assert r_sw["verdict"] == "FAIL"
    codes = {f["code"] for f in r_sw["findings"]}
    assert "MOD_ANA_CHANNEL_SWAP" in codes
    assert "MOD_ANA_MULTIUNIT_MISMATCH" in codes


def test_w6_repeated_channel_renumbering_asymmetry_short_and_cli_mcp(tmp_path, capsys):
    di0 = instantiate_block("ind.io.di_24v_opto_el357n", 0)
    di1 = instantiate_block("ind.io.di_24v_opto_el357n", 1)
    enet = _blocks_to_enet([di0, di1])

    contract = {
        "schema": CONTRACT_SCHEMA,
        "modules": [
            {
                "id": "di_24v_array",
                "kind": "repeated_channel",
                "datasheet_source": "EL357N & SMAJ33CA industrial DI standard",
                "shared_nets": ["VDD24V_IN", "VDD3V3"],
                "channels": [
                    {"id": "CH0", "entry_net": "INPUT_SW0", "exit_net": "MCU_INPUT0"},
                    {"id": "CH1", "entry_net": "INPUT_SW1", "exit_net": "MCU_INPUT1"},
                ],
            }
        ],
    }
    assert verify_module_contracts(enet, contract)["verdict"] == "PASS"

    # 1. Renumber CH1 parts randomly & rename internal nets -> STILL PASSES!
    enet_ren = copy.deepcopy(enet)
    for _cid, comp in enet_ren["components"].items():
        if any("DI1_" in (p.get("net") or "") for p in comp["pinInfoMap"].values()):
            comp["props"]["Designator"] = comp["props"]["Designator"][0] + "9" + comp["props"]["Designator"][1:]
            for pinfo in comp["pinInfoMap"].values():
                if pinfo["net"].startswith("DI1_"):
                    pinfo["net"] = pinfo["net"].replace("DI1_", "RENAMED_CH_B_")
    assert verify_module_contracts(enet_ren, contract)["verdict"] == "PASS"

    # 2. Fault A: Drop TVS protection diode SMAJ33CA on CH1 -> topology asymmetry!
    missing_tvs = copy.deepcopy(enet)
    tvs_ch1 = next(
        cid
        for cid, c in missing_tvs["components"].items()
        if c["props"]["Manufacturer Part"] == "SMAJ33CA"
        and any(p["net"] == "INPUT_SW1" for p in c["pinInfoMap"].values())
    )
    del missing_tvs["components"][tvs_ch1]
    r_asym = verify_module_contracts(missing_tvs, contract)
    assert r_asym["verdict"] == "FAIL"
    assert any(f["code"] == "MOD_REP_TOPOLOGY_ASYMMETRY" for f in r_asym["findings"])

    # 3. Fault B: Cross-channel short (adjacent channels share same exit net)
    shorted = copy.deepcopy(enet)
    for c in shorted["components"].values():
        for pinfo in c["pinInfoMap"].values():
            if pinfo["net"] == "MCU_INPUT1":
                pinfo["net"] = "MCU_INPUT0"
    r_sh = verify_module_contracts(shorted, contract)
    assert r_sh["verdict"] == "FAIL"
    assert any(f["code"] == "MOD_REP_CROSS_CHANNEL_SHORT" for f in r_sh["findings"])

    # 4. Fault C: Ref-as-net collision (a net mistakenly named 'R1' colliding with designator R1)
    ref_net = copy.deepcopy(enet)
    first_r = next(c["props"]["Designator"] for c in ref_net["components"].values() if c["props"]["Designator"].startswith("R"))
    ref_net["components"]["bad_tp"] = {
        "props": {"Designator": "TP9", "Value": "TP", "Manufacturer Part": "TP"},
        "pinInfoMap": {"1": {"net": first_r}},
    }
    r_col = verify_module_contracts(ref_net, contract)
    assert r_col["verdict"] == "FAIL"
    assert any(f["code"] == "MOD_CONTRACT_REF_AS_NET" for f in r_col["findings"])

    # 5. Fault D: Shared driver IC capacity exceeded (8 channels on 1 x ULN2003 max 7ch/IC -> FAIL; 2 x ULN2003 -> PASS)
    uln_enet = _blocks_to_enet(
        [instantiate_block("ind.io.di_24v_opto_el357n", i) for i in range(8)],
        extra_comps={
            "u_drv1": {
                "props": {"Designator": "U90", "Value": "ULN2003A", "Manufacturer Part": "ULN2003ADR"},
                "pinInfoMap": {"8": {"net": "GND"}, "9": {"net": "VDD24V_IN"}},
            }
        },
    )
    uln_contract = {
        "schema": CONTRACT_SCHEMA,
        "modules": [
            {
                "id": "do_uln_8ch",
                "kind": "repeated_channel",
                "datasheet_source": "TI ULN2003A SLRS027 (7 Darlington channels per IC)",
                "shared_nets": ["VDD24V_IN", "VDD3V3"],
                "shared_resource_caps": [{"mpn": "ULN2003", "max_channels_per_ic": 7}],
                "channels": [{"id": f"CH{i}", "entry_net": f"INPUT_SW{i}", "exit_net": f"MCU_INPUT{i}"} for i in range(8)],
            }
        ],
    }
    r_cap = verify_module_contracts(uln_enet, uln_contract)
    assert r_cap["verdict"] == "FAIL"
    assert any(f["code"] == "MOD_REP_CAPACITY_EXCEEDED" for f in r_cap["findings"])
    uln_enet["components"]["u_drv2"] = {
        "props": {"Designator": "U91", "Value": "ULN2003A", "Manufacturer Part": "ULN2003ADR"},
        "pinInfoMap": {"8": {"net": "GND"}, "9": {"net": "VDD24V_IN"}},
    }
    assert verify_module_contracts(uln_enet, uln_contract)["verdict"] == "PASS"

    # 6. CLI & MCP parity on JSON files (PASS -> 0, FAIL -> 1, UNMEASURED -> 2)
    enet_p = tmp_path / "di.enet"
    enet_p.write_text(json.dumps(enet, indent=2), encoding="utf-8")
    con_p = tmp_path / "contracts.json"
    con_p.write_text(json.dumps(contract, indent=2), encoding="utf-8")

    rc = cli_main(
        [
            "audit",
            "--enet",
            str(enet_p),
            "--allow-single-pin",
            "MCU_INPUT0,MCU_INPUT1",
            "--module-contracts",
            str(con_p),
            "--json",
        ]
    )
    cli_out = json.loads(capsys.readouterr().out)
    mcp_out = dispatch_tool(
        "eda_audit_netlist",
        {
            "enet_path": str(enet_p),
            "allow_single_pin_nets": ["MCU_INPUT0", "MCU_INPUT1"],
            "module_contracts": str(con_p),
        },
    )
    assert rc == 0 and mcp_out["exit_code"] == 0 and cli_out["module_contracts"]["verdict"] == mcp_out["module_contracts"]["verdict"] == "PASS"

    # CLI & MCP exit_code=2 when datasheet_source is omitted (UNMEASURED never silently passes)
    con_unm_p = tmp_path / "contracts_unm.json"
    con_unm = copy.deepcopy(contract)
    con_unm["modules"][0]["datasheet_source"] = ""
    con_unm_p.write_text(json.dumps(con_unm, indent=2), encoding="utf-8")
    rc_unm = cli_main(
        [
            "audit",
            "--enet",
            str(enet_p),
            "--allow-single-pin",
            "MCU_INPUT0,MCU_INPUT1",
            "--module-contracts",
            str(con_unm_p),
            "--json",
        ]
    )
    unm_out = json.loads(capsys.readouterr().out)
    mcp_unm = dispatch_tool(
        "eda_audit_netlist",
        {
            "enet_path": str(enet_p),
            "allow_single_pin_nets": ["MCU_INPUT0", "MCU_INPUT1"],
            "module_contracts": str(con_unm_p),
        },
    )
    assert rc_unm == 2 and mcp_unm["exit_code"] == 2 and unm_out["module_contracts"]["verdict"] == mcp_unm["verdict"] == "UNMEASURED"

    # CLI exit_code=1 on asymmetric channel fault
    bad_enet_p = tmp_path / "di_missing_tvs.enet"
    bad_enet_p.write_text(json.dumps(missing_tvs, indent=2), encoding="utf-8")
    rc_fail = cli_main(
        [
            "audit",
            "--enet",
            str(bad_enet_p),
            "--allow-single-pin",
            "MCU_INPUT0,MCU_INPUT1",
            "--module-contracts",
            str(con_p),
            "--json",
        ]
    )
    fail_out = json.loads(capsys.readouterr().out)
    assert rc_fail == 1 and fail_out["module_contracts"]["verdict"] == "FAIL"
