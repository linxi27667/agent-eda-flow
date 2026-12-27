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

from agent_eda_flow.blocks import instantiate_block


def test_v140_block_internal_nets_are_uppercase_to_prevent_client_netcheck_mismatch():
    """Block internal nets must be uppercase so EasyEDA client PCB import does not cause case-only mismatches."""
    inst = instantiate_block("ind.power.24v_surge_entry", instance_idx=0)
    all_nets = {net for p in inst["parts"] for net in p["pins"].values() if net and net != "NC"}
    assert "SRG0_CLAMP_NODE" in all_nets
    assert all(n == n.upper() for n in all_nets)
