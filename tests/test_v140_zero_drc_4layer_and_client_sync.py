"""`v1.4.0` Zero-DRC 4-Layer Fine-Pitch Routing & Clean Client Sync Regression Suite.

Verifies fixes for every failure exposed by real-board testing (`seed=6` 4L H750 industrial PLC &
`--use-client-lib` net-name/grid alignment):
  1. Block internal net prefixes are emitted uppercase (`_24V_SURGE_ENTRY_0_*`) matching EasyEDA PCB case normalization;
  2. Multi-sheet 4-layer industrial board (`Buck + LDO + STM32H750 + Dual 220VAC Relays`, `seed=6`) passes
     `route = 100%`, `run_full_eprj3_gates` (`validate 0`, `erc 0/0`, `lint 100`, `drc 0 errors`), `netcheck match=True`,
     and `tapeout-signoff` `PASS`;
  3. 4-layer explicit power-rail routing + single non-overlapping primary L3 power pour eliminates overlapping L3 islands
     and `D004` power-rail false failures.
"""

from __future__ import annotations

from pathlib import Path

from agent_eda_flow.blocks import instantiate_block
from agent_eda_flow.eprj3_bridge import run_eprj3_script, run_full_eprj3_gates
from agent_eda_flow.pcb_placer import run_pcb_place_file
from agent_eda_flow.pcb_router import run_pcb_route_file
from agent_eda_flow.sch_builder import build_schematic_from_spec
from agent_eda_flow.tapeout_signoff import run_tapeout_signoff_file


def test_v140_block_internal_nets_are_uppercase_to_prevent_client_netcheck_mismatch():
    """Block internal nets must be uppercase so EasyEDA client PCB import does not cause 95 case-only mismatches."""
    inst = instantiate_block("ind.power.24v_surge_entry", instance_idx=0)
    all_nets = {net for p in inst["parts"] for net in p["pins"].values() if net and net != "NC"}
    assert "_24V_SURGE_ENTRY_0_CLAMP_NODE" in all_nets
    assert not any(n.startswith("_24v_surge_entry_0_") for n in all_nets)


def test_v140_85part_4layer_industrial_seed6_passes_full_eprj3_drc_erc_lint_netcheck_and_lvs(tmp_path: Path):
    """End-to-end 4-layer H750 industrial board (`seed=6`) achieves 0 DRC errors, 0 ERC errors, and LVS PASS."""
    board_dir = tmp_path / "ind_85_seed6"
    spec = {
        "schema": "agent-eda-flow/sch-spec/v1",
        "board_name": "Ind_4L_Seed6_ZeroDRC",
        "board": {"width_mil": 4200, "height_mil": 3000, "layers": 4, "stackup": "JLC04161H-7628"},
        "sheets": ["01_Power", "02_MCU", "03_Relays"],
        "block_instances": [
            {"block_id": "ind.power.24v_surge_entry", "sheet": 1, "port_bindings": {"PROTECTED_24V": "VDD24V"}},
            {"block_id": "ind.power.buck_24v_5v_tps54360", "sheet": 1, "port_bindings": {"VIN_24V": "VDD24V", "VOUT_5V": "VCC5V"}},
            {"block_id": "ind.power.ldo_5v_3v3_1a_tlv1117lv", "sheet": 1, "port_bindings": {"VIN_5V": "VCC5V", "VOUT_3V3": "VDD3V3"}},
            {
                "block_id": "mcu.stm32h750vbt6_core_qspi",
                "sheet": 2,
                "unused_ports_nc": True,
                "pin_overrides": {"STM32H750VBT6": {"86": "MCU_RELAY0_EN", "87": "MCU_RELAY1_EN"}},
            },
            {"block_id": "ind.io.relay_220vac_uln2003", "instance": 0, "sheet": 3},
            {"block_id": "ind.io.relay_220vac_uln2003", "instance": 1, "sheet": 3},
        ],
    }
    sb = build_schematic_from_spec(spec, board_dir)
    assert sb["ok"] is True

    pl = run_pcb_place_file(board_dir, seed=6)
    assert pl["ok"] is True

    rt = run_pcb_route_file(board_dir, grid_mil=15.0, stackup_code="JLC04161H-7628")
    assert rt["routing_completion_pct"] == 100.0
    assert rt["unrouted"] == []
    assert rt["post_route_fanout_and_pours"]["plane_pads_unconnected"] == 0

    gates = run_full_eprj3_gates(board_dir)
    assert gates["passed"] is True, gates
    assert gates["erc"]["errors"] == []
    assert gates["lint_layout"]["errors"] == 0
    assert gates["lint_layout"]["score"] == 100
    assert gates["drc"]["errors"] == 0, gates["drc"]["findings"]
    assert gates["drc"]["score"] >= 95

    nc = run_eprj3_script("netcheck", ["--dir", str(board_dir), "--json"])
    assert nc["ok"] is True
    assert nc["data"]["match"] is True

    lvs = run_tapeout_signoff_file(board_dir)
    assert lvs["passed"] is True
    assert lvs["verdict"] == "PASS"
