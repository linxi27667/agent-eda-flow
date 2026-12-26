"""v6.3 Multi-Layer Interface Topology, Corridor Planning, Atomic Group Routing & Isolated Real-Board Experiments.

Covers:
  1. `interface_topology.py`: eMMC (series CLK dual-net separation + branches), LPDDR4X (200-ball),
     INDEPENDENT LPDDR5 (315-ball: DQ+DMI+RDQS_t/c+WCK_t/c, CA0..6+CK_t/c+CS), RGMII (TX/RX split),
     PCIe, HDMI, MIPI, USB3, plus fail-fast half-diff-pair, missing-member & layer-role conflict checks.
  2. `river_router.py`: `route_fixed_boundary_bus_midspan`, `plan_multilayer_bus_corridors`,
     `ripup_and_reroute_bus_group`, strict atomic group commit, P/N co-commit/co-rollback,
     and non-locking `allow_partial_candidate=True` search candidate mode.
  3. `pcb_router.py`: reserved high-speed bus corridor protection against low-speed fill and
     strict `BoardPlan` layer-role / half-diff validation.
  4. All four isolated real-board experiments (read-only in-memory copies, zero copper peeking):
       - Exp 1: HUMAN eMMC D0..D7 fixed-boundary midspan (`-720..-520 mil` from U139, L3=16)
       - Exp 2: HUMAN eMMC released fanout with fixed components & zero cut-line hints
       - Exp 3: OLD redraw copy with corrected U4 11.50x13.00mm outline, free rotation & full eMMC path audit
       - Exp 4: OLD LPDDR4X byte groups (CH0_A high byte + siblings), HUMAN 315-ball LPDDR5 independent
                modeling (U143/U144 full coverage), and negative-case gates.
"""

from __future__ import annotations

import json
import math
import os
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from agent_eda_flow.bga_fanout import plan_bga_bus_escape_portals, synthesize_bga_fanout
from agent_eda_flow.board_plan import load_board_plan
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbRegion,
    PcbTrack,
    PcbVia,
    load_project_docs,
    parse_pcb_from_docs,
)
from agent_eda_flow.hs_router import audit_ddr_byte_groups
from agent_eda_flow.interface_topology import (
    InterfaceTopologyError,
    build_interface_group_from_nets,
    discover_interface_topologies,
    parse_diff_pair_identity,
    validate_interface_group,
)
from agent_eda_flow.pcb_inspector import reconstruct_series_signal_paths
from agent_eda_flow.pcb_router import route_pcb_builtin
from agent_eda_flow.pcb_writer import TrackSpec, ViaSpec
from agent_eda_flow.river_router import (
    MasterBusRiverSpec,
    _seg_to_rect_dist,
    _verify_net_connected,
    plan_multilayer_bus_corridors,
    ripup_and_reroute_bus_group,
    route_fixed_boundary_bus_midspan,
    route_master_bus_rivers,
)
from agent_eda_flow.stackup_resolver import resolve_stackup, swap_layer_roles


def _env_path(var_name: str) -> Path | None:
    raw = os.environ.get(var_name, "").strip()
    return Path(raw) if raw else None


HUMAN_EPRO2: Path | None = _env_path("AGENT_EDA_V63_HUMAN_EPRO2")
OLD_PRE_ROUTE: Path | None = _env_path("AGENT_EDA_V63_OLD_PRE_ROUTE")
OLD_BOARD_PLAN: Path | None = _env_path("AGENT_EDA_V63_OLD_BOARD_PLAN")


def _layers_dict(lids: tuple[int, ...]) -> dict[int, dict[str, Any]]:
    out: dict[int, dict[str, Any]] = {}
    for lid in lids:
        if lid == 1:
            name = "TopLayer"
        elif lid == 2:
            name = "BottomLayer"
        else:
            name = f"InnerLayer{lid - 14}"
        out[lid] = {"layerId": lid, "layerName": name, "use": True}
    return out


def _make_pcb(
    *,
    n_layers: int = 6,
    w: float = 2200.0,
    h: float = 1400.0,
    components: dict[str, PcbComponent] | None = None,
    regions: list[PcbRegion] | None = None,
    tracks: list[PcbTrack] | None = None,
    vias: list[PcbVia] | None = None,
) -> ParsedPcb:
    lids = (1, 2) if n_layers == 2 else (1, *range(15, 15 + n_layers - 2), 2)
    comps = dict(components or {})
    nets = {p.net for c in comps.values() for p in c.pads if p.net}
    return ParsedPcb(
        title=f"V63_SYNTH_{n_layers}L",
        uuid=f"v63-synth-{n_layers}l",
        board_bbox=(0.0, 0.0, w, h),
        board_outline=[(0.0, 0.0), (w, 0.0), (w, h), (0.0, h)],
        cutouts=[],
        layers=_layers_dict(lids),
        nets=nets,
        components=comps,
        tracks=list(tracks or ()),
        vias=list(vias or ()),
        regions=list(regions or ()),
        pours=[],
        poured_count=0,
        silk_texts=[],
    )


def _make_two_comp_bus_pcb(
    nets: list[str],
    *,
    n_layers: int = 6,
    pitch: float = 28.0,
    x_a: float = 320.0,
    x_b: float = 1680.0,
    y_base: float = 420.0,
    regions: list[PcbRegion] | None = None,
) -> ParsedPcb:
    u1_pads = [
        PcbPad(str(i + 1), f"u1_{i}", net, 1, x_a, y_base + i * pitch, 14.0, 12.0)
        for i, net in enumerate(nets)
    ]
    u2_pads = [
        PcbPad(str(i + 1), f"u2_{i}", net, 1, x_b, y_base + i * pitch, 14.0, 12.0)
        for i, net in enumerate(nets)
    ]
    y_hi = y_base + max(1, len(nets)) * pitch + 30.0
    comps = {
        "U1": PcbComponent("c1", "U1", 1, x_a - 40.0, 0.5 * (y_base + y_hi), 0.0, "QFP", pads=u1_pads, bbox=(x_a - 80.0, y_base - 30.0, x_a + 15.0, y_hi)),
        "U2": PcbComponent("c2", "U2", 1, x_b + 40.0, 0.5 * (y_base + y_hi), 0.0, "QFP", pads=u2_pads, bbox=(x_b - 15.0, y_base - 30.0, x_b + 80.0, y_hi)),
    }
    return _make_pcb(n_layers=n_layers, w=max(2200.0, x_b + 350.0), h=max(1400.0, y_hi + 260.0), components=comps, regions=regions)


# ---------------------------------------------------------------------------
# 1. Interface Topology Modeling & Strict Validation Tests
# ---------------------------------------------------------------------------


def test_v63_diff_pair_identity_no_false_positives_on_control_nets() -> None:
    assert parse_diff_pair_identity("LPDDR4_CH0_DQS1P_B") == ("LPDDR4_CH0_DQS1_B", "P")
    assert parse_diff_pair_identity("LPDDR4_CH0_DQS1N_B") == ("LPDDR4_CH0_DQS1_B", "N")
    assert parse_diff_pair_identity("LPDDR4_CH0_CK_A") == ("LPDDR4_CH0_CK_A", "P")
    assert parse_diff_pair_identity("LPDDR4_CH0_CKB_A") == ("LPDDR4_CH0_CK_A", "N")
    assert parse_diff_pair_identity("DDR_CH0_WCK0P_A") == ("DDR_CH0_WCK0_A", "P")
    assert parse_diff_pair_identity("DDR_CH0_WCK0N_A") == ("DDR_CH0_WCK0_A", "N")
    assert parse_diff_pair_identity("DDR_CH0_RDQS0_t_A") == ("DDR_CH0_RDQS0_A", "P")
    assert parse_diff_pair_identity("DDR_CH0_RDQS0_c_A") == ("DDR_CH0_RDQS0_A", "N")
    assert parse_diff_pair_identity("HDMI0_EARC+") == ("HDMI0_EARC", "P")
    assert parse_diff_pair_identity("HDMI0_EARC-") == ("HDMI0_EARC", "N")
    assert parse_diff_pair_identity("USB30_2_SSTX_P") == ("USB30_2_SSTX", "P")
    assert parse_diff_pair_identity("USB30_2_SSTX_N") == ("USB30_2_SSTX", "N")
    # Control / active-low signals must NOT be falsely classified as diff pairs!
    for se_net in (
        "EMMC_RSTN",
        "LPDDR4_CH0_RESET_N",
        "GMAC0_TXEN",
        "PCIE20X1_2_PERSTN_M0",
        "MIPI_CSI0_PDN",
        "EMMC_CLKOUT",
        "EMMC_CMD",
        "EMMC_DATA_STROBE",
    ):
        assert parse_diff_pair_identity(se_net) is None, f"False positive diff pair on {se_net}"


def test_v63_interface_topology_emmc_series_clk_and_branches_no_net_merge() -> None:
    u1_pads = [
        PcbPad(f"B{i}", f"u1_d{i}", f"EMMC_D{i}", 1, 1800.0, 400.0 + i * 25.0, 12.0, 12.0)
        for i in range(8)
    ] + [
        PcbPad("W34", "u1_cmd", "EMMC_CMD", 1, 1800.0, 625.0, 12.0, 12.0),
        PcbPad("V34", "u1_clk", "EMMC_CLKOUT", 1, 1800.0, 650.0, 12.0, 12.0),
        PcbPad("Y34", "u1_strb", "EMMC_DATA_STROBE", 1, 1800.0, 675.0, 12.0, 12.0),
        PcbPad("AA34", "u1_rst", "EMMC_RSTN", 1, 1800.0, 700.0, 12.0, 12.0),
    ]
    u4_pads = [
        PcbPad(pnum, f"u4_d{i}", f"EMMC_D{i}", 1, 700.0, 400.0 + i * 25.0, 12.0, 12.0)
        for i, pnum in enumerate(("A3", "A4", "A5", "B2", "B3", "B4", "B5", "B6"))
    ] + [
        PcbPad("M5", "u4_cmd", "EMMC_CMD", 1, 700.0, 625.0, 12.0, 12.0),
        PcbPad("M6", "u4_clk", "$17N20", 1, 700.0, 650.0, 12.0, 12.0),
        PcbPad("H5", "u4_strb", "EMMC_DATA_STROBE", 1, 700.0, 675.0, 12.0, 12.0),
        PcbPad("K5", "u4_rst", "EMMC_RSTN", 1, 700.0, 700.0, 12.0, 12.0),
    ]
    comps = {
        "U1": PcbComponent("c1", "U1", 1, 1850.0, 550.0, 0.0, "FCBGA-1088", pads=u1_pads, bbox=(1750.0, 350.0, 1950.0, 750.0)),
        "U4": PcbComponent("c4", "U4", 1, 650.0, 550.0, 0.0, "FBGA-153", pads=u4_pads, bbox=(550.0, 350.0, 750.0, 750.0)),
        "R40": PcbComponent("cr40", "R40", 1, 1200.0, 650.0, 0.0, "R0402", value="22Ω", pads=[
            PcbPad("1", "r40_1", "EMMC_CLKOUT", 1, 1220.0, 650.0, 18.0, 18.0),
            PcbPad("2", "r40_2", "$17N20", 1, 1180.0, 650.0, 18.0, 18.0),
        ]),
        "R29": PcbComponent("cr29", "R29", 1, 1500.0, 820.0, 0.0, "R0402", value="100Ω", pads=[
            PcbPad("2", "r29_2", "EMMC_CLKOUT", 1, 1500.0, 800.0, 18.0, 18.0),
            PcbPad("1", "r29_1", "$13N43", 1, 1500.0, 840.0, 18.0, 18.0),
        ]),
        "SW3": PcbComponent("csw3", "SW3", 1, 1500.0, 960.0, 0.0, "KEY-SMD", pads=[
            PcbPad("1", "sw3_1", "$13N43", 1, 1500.0, 940.0, 24.0, 24.0),
            PcbPad("2", "sw3_2", "GND", 1, 1500.0, 980.0, 24.0, 24.0),
        ]),
        "R41": PcbComponent("cr41", "R41", 1, 1100.0, 600.0, 0.0, "R0402", value="10kΩ", pads=[
            PcbPad("1", "r41_1", "EMMC_CMD", 1, 1100.0, 600.0, 18.0, 18.0),
            PcbPad("2", "r41_2", "VCC_1V8_S0", 1, 1100.0, 560.0, 18.0, 18.0),
        ]),
        "R43": PcbComponent("cr43", "R43", 1, 1100.0, 720.0, 0.0, "R0402", value="10kΩ", pads=[
            PcbPad("1", "r43_1", "EMMC_DATA_STROBE", 1, 1100.0, 720.0, 18.0, 18.0),
            PcbPad("2", "r43_2", "GND", 1, 1100.0, 760.0, 18.0, 18.0),
        ]),
    }
    pcb = _make_pcb(n_layers=6, components=comps)
    res = discover_interface_topologies(pcb, interfaces=["EMMC"])
    assert res["ok"] is True
    emmc = res["by_type"]["EMMC"][0]
    assert emmc.is_valid is True
    assert len(emmc.signals) == 12
    assert len(emmc.all_copper_nets) == 13  # D0..7 + CMD + STROBE + RST + EMMC_CLKOUT + $17N20!

    clk = next(s for s in emmc.signals if s.signal_role == "CLK")
    assert clk.is_series_bridged is True
    assert clk.copper_nets == ("EMMC_CLKOUT", "$17N20")  # Strictly separated across R40!
    assert clk.source_endpoint.ref_pin == "U1.V34"
    assert clk.sink_endpoint.ref_pin == "U4.M6"
    assert clk.series_elements[0].ref == "R40"
    assert clk.series_elements[0].entry_net == "EMMC_CLKOUT"
    assert clk.series_elements[0].exit_net == "$17N20"
    assert any(b.via_component == "R29" and b.terminal_endpoint == "SW3.1" for b in clk.branches)

    strb = next(s for s in emmc.signals if s.signal_role == "STROBE")
    assert any(b.branch_kind == "pull_down" and b.via_component == "R43" for b in strb.branches)


def test_v63_negative_half_diff_pair_missing_member_and_layer_role_conflict() -> None:
    st6 = resolve_stackup(stackup_code="JLC06161H-3313")
    # Default JLC06161H-3313: L2(15)=PLANE, L3(16)=SIGNAL, L4(17)=SIGNAL, L5(18)=PLANE
    # Swapped 6L: L2(15)=SIGNAL, L3(16)=PLANE, L4(17)=PLANE, L5(18)=SIGNAL
    st6_swapped = swap_layer_roles(st6, {15: "SIGNAL", 16: "PLANE", 17: "PLANE", 18: "SIGNAL"})

    # 1) Half differential pair (DQS1N_B present, DQS1P_B missing!)
    half_ddr_nets = [f"LPDDR4_CH0_DQ{i}_B" for i in range(8, 16)] + [
        "LPDDR4_CH0_DM1_B",
        "LPDDR4_CH0_DQS1N_B",
    ]
    pcb_half = _make_two_comp_bus_pcb(half_ddr_nets, n_layers=6)
    grp_half = build_interface_group_from_nets(
        pcb_half,
        name="LPDDR4X_CH0_B_BYTE1",
        interface_type="LPDDR4X",
        nets=half_ddr_nets,
        expected_roles=("DQ8", "DQ9", "DQ10", "DQ11", "DQ12", "DQ13", "DQ14", "DQ15", "DM1", "DQS1_P", "DQS1_N"),
        allowed_layers=(16,),
        resolved_stackup=st6,
        strict=False,
    )
    assert grp_half.is_valid is False
    assert grp_half.validation_status == "FAIL"
    codes_h = {iss.code for iss in grp_half.validation_issues}
    assert "HALF_DIFF_PAIR" in codes_h
    assert "MISSING_REQUIRED_MEMBER" in codes_h
    assert "DQS1_P" in grp_half.missing_roles
    with pytest.raises(InterfaceTopologyError, match="HALF_DIFF_PAIR|DQS1"):
        validate_interface_group(grp_half, resolved_stackup=st6, strict=True)

    # 2) Missing required member in RGMII TX (TXD0 dropped!)
    rgmii_missing = ["RGMII0_TXD1", "RGMII0_TXD2", "RGMII0_TXD3", "RGMII0_TXCLK", "RGMII0_TXEN"]
    pcb_rg = _make_two_comp_bus_pcb(rgmii_missing, n_layers=6)
    res_rg = discover_interface_topologies(pcb_rg, resolved_stackup=st6, interfaces=["RGMII"])
    assert res_rg["ok"] is False
    rg_grp = res_rg["by_type"]["RGMII"][0]
    assert rg_grp.validation_status == "FAIL"
    assert rg_grp.missing_roles == ("TXD0",)
    assert any(iss.code == "MISSING_REQUIRED_MEMBER" and "TXD0" in iss.missing_members for iss in rg_grp.validation_issues)

    # 3) Layer-role conflict: assign valid bus to PLANE layer 15 on default 6L, AND to PLANE layer 16 after role swap!
    full_rgmii = ["RGMII0_TXD0", "RGMII0_TXD1", "RGMII0_TXD2", "RGMII0_TXD3", "RGMII0_TXCLK", "RGMII0_TXEN"]
    pcb_ok = _make_two_comp_bus_pcb(full_rgmii, n_layers=6)
    grp_plane = build_interface_group_from_nets(
        pcb_ok,
        name="RGMII0_TX_ON_PLANE",
        interface_type="RGMII",
        nets=full_rgmii,
        expected_roles=("TXD0", "TXD1", "TXD2", "TXD3", "TXCLK", "TXEN"),
        allowed_layers=(15,),
        preferred_layer_id=15,
        resolved_stackup=st6,
        strict=False,
    )
    assert grp_plane.validation_status == "FAIL"
    assert any(iss.code == "LAYER_ROLE_CONFLICT" and iss.layer_id == 15 for iss in grp_plane.validation_issues)

    # Role-swapped 6L: layer 16 is now PLANE -> MUST fail! Layer 15 is now SIGNAL -> MUST pass!
    grp_swap_bad = build_interface_group_from_nets(
        pcb_ok,
        name="RGMII0_TX_SWAP_BAD",
        interface_type="RGMII",
        nets=full_rgmii,
        expected_roles=("TXD0", "TXD1", "TXD2", "TXD3", "TXCLK", "TXEN"),
        allowed_layers=(16,),
        preferred_layer_id=16,
        resolved_stackup=st6_swapped,
        strict=False,
    )
    assert grp_swap_bad.validation_status == "FAIL"
    assert any(iss.code == "LAYER_ROLE_CONFLICT" and iss.layer_id == 16 for iss in grp_swap_bad.validation_issues)

    grp_swap_ok = build_interface_group_from_nets(
        pcb_ok,
        name="RGMII0_TX_SWAP_OK",
        interface_type="RGMII",
        nets=full_rgmii,
        expected_roles=("TXD0", "TXD1", "TXD2", "TXD3", "TXCLK", "TXEN"),
        allowed_layers=(15,),
        preferred_layer_id=15,
        resolved_stackup=st6_swapped,
        strict=True,
    )
    assert grp_swap_ok.is_valid is True


# ---------------------------------------------------------------------------
# 2. River Router Atomic Group Transaction, P/N Co-Rollback, Corridor Planner & Rip-Up
# ---------------------------------------------------------------------------


def test_v63_atomic_group_commit_pn_co_rollback_and_partial_candidate_non_locking() -> None:
    st6 = resolve_stackup(stackup_code="JLC06161H-3313")
    # Build a 6-net bus containing a differential pair (DQS1P_B, DQS1N_B) where ONLY DQS1P_B's destination pad is blocked!
    nets = ["DDR_DQ8_B", "DDR_DQ9_B", "DDR_DQ10_B", "DDR_DQ11_B", "DDR_DQS1N_B", "DDR_DQS1P_B"]
    y_dqs1p = 420.0 + 5 * 28.0
    ko_dqs1p = PcbRegion("KO_DQS1P", 12, ["TRACK", "VIA"], (1600.0, y_dqs1p - 12.0, 1715.0, y_dqs1p + 14.0), [])
    pcb = _make_two_comp_bus_pcb(nets, n_layers=6, regions=[ko_dqs1p])
    spec = MasterBusRiverSpec("DDR_BYTE_PN", tuple(nets), layer_id=16, width_mil=4.5, pitch_mil=13.0)

    # A) Default mode: strict atomic all-or-nothing rollback (0 tracks committed, DQS1N dropped with DQS1P!)
    res_atomic = route_master_bus_rivers(
        pcb, [spec], auto_discover=False, allow_layer_fallback=False, resolved_stackup=st6
    )
    rep_a = res_atomic["rivers"][0]
    assert rep_a["rolled_back"] is True
    assert rep_a["committed_as_complete"] is False
    assert rep_a["status"] == "ROLLED_BACK"
    assert rep_a["routed_nets"] == 0
    assert res_atomic["tracks"] == []
    assert any(d["pair_stem"] == "DDR_DQS1_B" and "DDR_DQS1N_B" in d["dropped_nets"] for d in rep_a["dropped_half_diff_pairs"])

    # B) Candidate search mode (`allow_partial_candidate=True`): stores partial result ONLY in `partial_candidate`,
    # NEVER commits to live copper, NEVER includes lone DQS1N_B, and NEVER blocks a sibling river using the same corridor!
    res_cand = route_master_bus_rivers(
        pcb,
        [spec],
        auto_discover=False,
        allow_layer_fallback=False,
        allow_partial_candidate=True,
        resolved_stackup=st6,
    )
    rep_c = res_cand["rivers"][0]
    assert rep_c["status"] == "PARTIAL_CANDIDATE"
    assert rep_c["committed_as_complete"] is False
    assert rep_c["rolled_back"] is True
    assert rep_c["routed_nets"] == 0
    assert res_cand["tracks"] == []
    pc = rep_c["partial_candidate"]
    assert pc["committed_to_live_copper"] is False
    assert "DDR_DQS1N_B" not in pc["routed_nets"]
    assert "DDR_DQS1P_B" not in pc["routed_nets"]
    assert pc["routed_count"] == 4

    # C) Even under explicit legacy `allow_partial_commit=True`, P/N atomicity STILL refuses lone DQS1N_B!
    res_leg = route_master_bus_rivers(
        pcb,
        [spec],
        auto_discover=False,
        allow_layer_fallback=False,
        allow_partial_commit=True,
        resolved_stackup=st6,
    )
    rep_l = res_leg["rivers"][0]
    assert rep_l["committed_as_complete"] is False
    assert "DDR_DQS1N_B" not in rep_l["nets"]
    assert "DDR_DQS1P_B" not in rep_l["nets"]

    # D) Half-diff spec input (`DQS1N` without `DQS1P` declared) raises ValueError in strict mode!
    half_spec = MasterBusRiverSpec("HALF_SPEC", ("DDR_DQ8_B", "DDR_DQ9_B", "DDR_DQS1N_B"), layer_id=16)
    with pytest.raises(ValueError, match="incomplete differential pair"):
        route_master_bus_rivers(pcb, [half_spec], auto_discover=False, resolved_stackup=st6, strict_validation=True)

    # E) Plane-layer assignment raises ValueError in strict mode!
    plane_spec = MasterBusRiverSpec("PLANE_SPEC", ("DDR_DQ8_B", "DDR_DQ9_B", "DDR_DQ10_B"), layer_id=15)
    with pytest.raises(ValueError, match="PLANE|layer role"):
        route_master_bus_rivers(pcb, [plane_spec], auto_discover=False, resolved_stackup=st6, strict_validation=True)


def test_v63_plan_multilayer_bus_corridors_and_ripup_reroute_with_protection() -> None:
    st6 = resolve_stackup(stackup_code="JLC06161H-3313")
    nets = [f"SPI_D{i}" for i in range(4)]
    pcb = _make_two_comp_bus_pcb(nets, n_layers=6)
    spec = MasterBusRiverSpec("SPI_4B", tuple(nets), layer_id=16, width_mil=4.5, pitch_mil=13.0)

    # Consume D006 dict-style portal metadata cleanly
    d006_portals = {
        n: [{"x": 360.0, "y": 420.0 + i * 28.0, "layer_id": 16, "exit_edge": "E", "order_index": i, "bus_group": "SPI_4B"}]
        for i, n in enumerate(nets)
    }
    plan_res = plan_multilayer_bus_corridors(
        pcb, [spec], resolved_stackup=st6, portals_by_net=d006_portals, fab_clearance_mil=4.0
    )
    assert plan_res["ok"] is True
    gp = plan_res["plans"][0]
    assert gp["selected_layer_id"] == 16
    assert gp["exit_inversions"] == 0
    assert gp["reference_plane_continuous"] is True
    assert gp["available_channels"] >= 4

    # Plane-layer conflict in corridor planner MUST raise ValueError!
    with pytest.raises(ValueError, match="Layer-role conflict"):
        plan_multilayer_bus_corridors(
            pcb, [MasterBusRiverSpec("BAD_PLANE", tuple(nets), layer_id=15)], resolved_stackup=st6, strict_layer_roles=True
        )

    # Rip-up & reroute: place an unprotected full-height blocking fence across ALL signal layers
    # so Round 0 is truly blocked and Round 1 must rip up LOW_PRIO_1 to commit SPI_4B atomically!
    unprot_blockers = [
        TrackSpec("LOW_PRIO_1", lid, 1000.0, 20.0, 1000.0, 1380.0, 6.0, False)
        for lid in (16, 17, 1, 2)
    ]
    rr_ok = ripup_and_reroute_bus_group(
        pcb,
        MasterBusRiverSpec("SPI_4B", tuple(nets), layer_id=16, width_mil=4.5, pitch_mil=13.0),
        existing_tracks=unprot_blockers,
        existing_vias=[],
        resolved_stackup=st6,
        fab_clearance_mil=4.0,
    )
    assert rr_ok["ok"] is True
    assert rr_ok["status"] == "COMMITTED_AFTER_RIPUP"
    assert "LOW_PRIO_1" in rr_ok["displaced_nets"]
    assert len(rr_ok["tracks"]) > 0

    # Protected/locked full-height blockers MUST NOT be ripped up -> returns UPSTREAM_FALLBACK_REQUIRED cleanly!
    locked_blockers = [
        TrackSpec("CRIT_CLK", lid, 1000.0, 20.0, 1000.0, 1380.0, 6.0, True)
        for lid in (16, 17, 1, 2)
    ]
    rr_blk = ripup_and_reroute_bus_group(
        pcb,
        MasterBusRiverSpec("SPI_4B", tuple(nets), layer_id=16, width_mil=4.5, pitch_mil=13.0),
        existing_tracks=locked_blockers,
        existing_vias=[],
        resolved_stackup=st6,
        protected_nets={"CRIT_CLK"},
        fab_clearance_mil=4.0,
    )
    assert rr_blk["ok"] is False
    assert rr_blk["status"] == "UPSTREAM_FALLBACK_REQUIRED"
    assert rr_blk["remaining_existing_tracks"] == locked_blockers
    assert "CRIT_CLK" in rr_blk["protected_blockers"]
    assert rr_blk["suggested_upstream_action"]


def test_v63_pcb_router_reserved_bus_corridors_and_plan_validation(tmp_path: Path) -> None:
    # Ordinary low-speed net GPIO_SLOW runs across a corridor reserved on L1 for an unselected HS bus!
    pcb = _make_two_comp_bus_pcb(["GPIO_SLOW"], n_layers=2, x_a=300.0, x_b=1500.0, y_base=600.0)
    reserved = [
        {
            "group": "RESERVED_HS_BUS",
            "layer_id": 1,
            "bbox_mil": (750.0, 520.0, 1050.0, 680.0),
            "nets": {"HS_D0", "HS_D1", "HS_D2"},
        }
    ]
    res = route_pcb_builtin(
        pcb,
        grid_mil=15.0,
        max_passes=6,
        skip_plane_nets_on_4layer=False,
        reserved_bus_corridors=reserved,
        run_diff_tuning=False,
    )
    assert res["ok"] is True
    l1_tracks = [t for t in res["tracks"] if t.net == "GPIO_SLOW" and t.layer_id == 1]
    for t in l1_tracks:
        assert _seg_to_rect_dist(t.x1, t.y1, t.x2, t.y2, 750.0, 520.0, 1050.0, 680.0) >= t.width * 0.5, (
            f"Ordinary net GPIO_SLOW invaded reserved HS corridor on L1: {t}"
        )

    # BoardPlan with a half differential pair inside bus_rivers MUST be rejected by route_pcb_builtin!
    plan_file = tmp_path / "bad_half_plan.json"
    plan_file.write_text(
        json.dumps(
            {
                "schema": "agent-eda-flow/board-plan/v1",
                "stackup": "JLC06161H-3313",
                "fabrication": {
                    "min_track_mil": 4,
                    "copper_clearance_mil": 4,
                    "edge_clearance_mil": 12,
                    "min_drill_mil": 8,
                    "min_hole_gap_mil": 9,
                    "min_annular_ring_mil": 3,
                },
                "bus_rivers": [
                    {"name": "BAD_HALF_DDR", "nets": ["DDR_DQ0_A", "DDR_DQ1_A", "DDR_DQS0N_A"], "layer_id": 16}
                ],
            }
        ),
        encoding="utf-8",
    )
    bad_plan = load_board_plan(plan_file)
    pcb6 = _make_two_comp_bus_pcb(["DDR_DQ0_A", "DDR_DQ1_A", "DDR_DQS0N_A"], n_layers=6)
    with pytest.raises(ValueError, match="incomplete differential pair"):
        route_pcb_builtin(pcb6, board_plan=bad_plan, run_diff_tuning=False)


# ---------------------------------------------------------------------------
# 3. Four Mandatory Isolated Real-Board Experiments (Read-Only In-Memory Copies)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    HUMAN_EPRO2 is None or not HUMAN_EPRO2.exists(),
    reason="Set AGENT_EDA_V63_HUMAN_EPRO2 to run read-only 12L reference board Experiment 1",
)
def test_v63_exp1_human_emmc_fixed_boundary_midspan_zero_peeking() -> None:
    """Experiment 1: Erase HUMAN eMMC D0..D7 copper in [-720, -520] mil from U139 on L3(16) and re-route blind."""
    assert HUMAN_EPRO2 is not None
    human = parse_pcb_from_docs(load_project_docs(HUMAN_EPRO2))
    u139 = human.components["U139"]
    x_left = u139.x - 720.0
    x_right = u139.x - 520.0
    emmc_d = {f"EMMC_D{i}" for i in range(8)}

    def _cross_x(t: PcbTrack, xv: float) -> float | None:
        if (t.x1 - xv) * (t.x2 - xv) > 0 or abs(t.x2 - t.x1) < 1e-6:
            return None
        if not (min(t.x1, t.x2) <= xv <= max(t.x1, t.x2)):
            return None
        return t.y1 + (xv - t.x1) / (t.x2 - t.x1) * (t.y2 - t.y1)

    left_by_net: dict[str, tuple[float, float]] = {}
    right_by_net: dict[str, tuple[float, float]] = {}
    remaining_tracks: list[PcbTrack] = []
    erased_count = 0

    for t in human.tracks:
        if t.net in emmc_d and t.layer_id == 16:
            yl = _cross_x(t, x_left)
            yr = _cross_x(t, x_right)
            if yl is not None:
                left_by_net[t.net] = (x_left, yl)
            if yr is not None:
                right_by_net[t.net] = (x_right, yr)
            if min(t.x1, t.x2) >= x_left - 0.01 and max(t.x1, t.x2) <= x_right + 0.01:
                erased_count += 1
                continue
            if yl is not None:
                erased_count += 1
                if t.x1 < x_left - 0.05:
                    remaining_tracks.append(replace(t, x2=x_left, y2=yl))
                elif t.x2 < x_left - 0.05:
                    remaining_tracks.append(replace(t, x1=x_left, y1=yl))
            if yr is not None:
                erased_count += 1
                if t.x1 > x_right + 0.05:
                    remaining_tracks.append(replace(t, x2=x_right, y2=yr))
                elif t.x2 > x_right + 0.05:
                    remaining_tracks.append(replace(t, x1=x_right, y1=yr))
            if yl is None and yr is None:
                remaining_tracks.append(t)
        else:
            remaining_tracks.append(t)

    assert erased_count >= 50
    assert set(left_by_net) == emmc_d and set(right_by_net) == emmc_d

    # Solver receives ONLY the erased copy (zero visibility into original midspan D0..D7 copper!)
    human_blind = replace(human, tracks=remaining_tracks)
    boundary_pairs = [(n, left_by_net[n], right_by_net[n]) for n in sorted(emmc_d)]
    st12 = resolve_stackup(stackup_code="JLC12161H-1080")

    # Negative check: plane layer 15 MUST be rejected!
    with pytest.raises(ValueError, match="PLANE|conflicts"):
        route_fixed_boundary_bus_midspan(
            human_blind, boundary_pairs, layer_id=15, width_mil=4.0, clearance_mil=3.5, resolved_stackup=st12
        )

    res = route_fixed_boundary_bus_midspan(
        human_blind,
        boundary_pairs,
        layer_id=16,
        width_mil=4.0,
        clearance_mil=3.8,
        obstacle_tracks=remaining_tracks,
        obstacle_vias=human.vias,
        resolved_stackup=st12,
        timeout_s=25.0,
    )
    assert res["ok"] is True, res
    assert res["routed_count"] == 8
    assert res["vias_added"] == 0
    assert res["boundary_inversions"] == 0
    assert res["crossings"] == 0
    assert res["start_order"] == res["end_order"] == [
        "EMMC_D2", "EMMC_D6", "EMMC_D1", "EMMC_D7", "EMMC_D4", "EMMC_D5", "EMMC_D3", "EMMC_D0"
    ]
    assert all(t.layer_id == 16 for t in res["tracks"])
    aud = res["audit"]
    assert aud["violation_count"] == 0
    assert aud["min_inter_lane_clearance_mil"] >= 3.8
    assert aud["min_foreign_track_clearance_mil"] >= 3.8
    assert aud["min_foreign_via_clearance_mil"] >= 3.8


@pytest.mark.skipif(
    HUMAN_EPRO2 is None or not HUMAN_EPRO2.exists(),
    reason="Set AGENT_EDA_V63_HUMAN_EPRO2 to run read-only 12L reference board Experiment 2",
)
def test_v63_exp2_human_emmc_released_fanout_fixed_components() -> None:
    """Experiment 2: Fixed HUMAN components, zero cut-line exit hints, joint corridor capacity & fanout evaluation."""
    assert HUMAN_EPRO2 is not None
    human = parse_pcb_from_docs(load_project_docs(HUMAN_EPRO2))
    st12 = resolve_stackup(stackup_code="JLC12161H-1080")
    topo = discover_interface_topologies(human, resolved_stackup=st12, interfaces=["EMMC"])
    assert topo["ok"] is True
    emmc = topo["by_type"]["EMMC"][0]
    emmc_nets = set(emmc.all_copper_nets)
    emmc_d_nets = [s.root_net for s in emmc.signals if s.signal_role.startswith("D")]

    # Strip all eMMC copper while keeping ALL components and ALL foreign board obstacles strictly fixed!
    non_emmc_t = [TrackSpec(t.net, t.layer_id, t.x1, t.y1, t.x2, t.y2, t.width, True) for t in human.tracks if t.net not in emmc_nets]
    non_emmc_v = [ViaSpec(v.net, v.x, v.y, v.via_d, v.hole_d, True) for v in human.vias if v.net not in emmc_nets]
    human_fixed = replace(human, tracks=[], vias=[])

    # Global corridor capacity & exit-order planner across all 6 eligible 12L signal layers
    cplan = plan_multilayer_bus_corridors(
        human_fixed,
        [MasterBusRiverSpec("EMMC_D0_7", tuple(emmc_d_nets))],
        resolved_stackup=st12,
        existing_tracks=non_emmc_t,
        existing_vias=non_emmc_v,
        fab_clearance_mil=3.5,
        default_width_mil=4.0,
    )
    assert cplan["ok"] is True
    p0 = cplan["plans"][0]
    assert p0["selected_layer_id"] in {16, 17}
    assert p0["available_channels"] >= 8
    assert p0["reference_plane_continuous"] is True

    # Release fanout with zero cut-line hints on isolated eMMC nets and verify atomic / candidate-only contract
    fan = synthesize_bga_fanout(
        human_fixed,
        bga_vippo=True,
        trace_width_mil=3.5,
        clearance_mil=3.5,
        routing_layers=(1, 16, 17, 21, 23, 2),
        plane_layers=(15, 18, 19, 20, 22, 24),
        exclude_nets={n for n in human_fixed.nets if n not in emmc_nets},
        min_hole_gap_mil=8.0,
    )
    port = plan_bga_bus_escape_portals(
        human_fixed,
        fanout_tracks=fan["tracks"],
        fanout_vias=fan["vias"],
        layer_assignments=fan["layer_assignments"],
        bga_vippo=True,
        trace_width_mil=3.5,
        clearance_mil=3.5,
        routing_layers=(1, 16, 17, 21, 23, 2),
        plane_layers=(15, 18, 19, 20, 22, 24),
        exclude_nets={n for n in human_fixed.nets if n not in emmc_nets},
    )
    rv = route_master_bus_rivers(
        human_fixed,
        [MasterBusRiverSpec("EMMC_D0_7", tuple(emmc_d_nets), width_mil=3.5, clearance_mil=3.5)],
        auto_discover=False,
        existing_tracks=fan["tracks"] + port["tracks"],
        existing_vias=fan["vias"],
        bga_portals=port.get("portals_list_by_net"),
        fab_clearance_mil=3.5,
        min_hole_gap_mil=8.0,
        resolved_stackup=st12,
        allow_partial_commit=False,
        allow_partial_candidate=True,
        total_timeout_s=25.0,
    )
    rep = rv["rivers"][0]
    if rep["committed_as_complete"]:
        assert rep["routed_nets"] == 8
    else:
        # Strict v6.3 candidate-only guarantee: NEVER counted as complete or committed to live copper!
        assert rep["status"] == "PARTIAL_CANDIDATE"
        assert rep["routed_nets"] == 0
        assert rv["tracks"] == []
        assert rep["partial_candidate"]["routed_count"] >= 6
        assert rep["partial_candidate"]["missing_nets"]


@pytest.mark.skipif(
    OLD_PRE_ROUTE is None or OLD_BOARD_PLAN is None or not (OLD_PRE_ROUTE.exists() and OLD_BOARD_PLAN.exists()),
    reason="Set AGENT_EDA_V63_OLD_PRE_ROUTE and AGENT_EDA_V63_OLD_BOARD_PLAN to run Experiment 3",
)
def test_v63_exp3_old_emmc_released_placement_u4_outline_fix_and_series_clk() -> None:
    """Experiment 3: Fix U4 11.50x13.00mm body, release orientation (270 deg), route & verify full eMMC incl. R40/R29."""
    assert OLD_PRE_ROUTE is not None and OLD_BOARD_PLAN is not None
    old_pre = parse_pcb_from_docs(load_project_docs(OLD_PRE_ROUTE))
    plan_old = load_board_plan(OLD_BOARD_PLAN)

    def _transform(comp: PcbComponent, delta_deg: float = 0.0, dx: float = 0.0, dy: float = 0.0, bw_mm: float | None = None, bh_mm: float | None = None) -> PcbComponent:
        rad = math.radians(delta_deg)
        ca, sa = math.cos(rad), math.sin(rad)
        cx, cy = comp.x, comp.y
        new_pads = [
            replace(
                p,
                x=round(cx + dx + (p.x - cx) * ca - (p.y - cy) * sa, 3),
                y=round(cy + dy + (p.x - cx) * sa + (p.y - cy) * ca, 3),
                width=(p.height if abs(delta_deg) % 180 == 90 else p.width),
                height=(p.width if abs(delta_deg) % 180 == 90 else p.height),
            )
            for p in comp.pads
        ]
        ncx, ncy = cx + dx, cy + dy
        bw, bh = (bw_mm / 0.0254, bh_mm / 0.0254) if (bw_mm and bh_mm) else (comp.bbox[2] - comp.bbox[0], comp.bbox[3] - comp.bbox[1])
        if abs(delta_deg) % 180 == 90:
            bw, bh = bh, bw
        return replace(
            comp,
            x=round(ncx, 2),
            y=round(ncy, 2),
            angle=(comp.angle + delta_deg) % 360.0,
            pads=new_pads,
            bbox=(round(ncx - bw / 2.0, 2), round(ncy - bh / 2.0, 2), round(ncx + bw / 2.0, 2), round(ncy + bh / 2.0, 2)),
        )

    comps = dict(old_pre.components)
    u4_new = _transform(comps["U4"], delta_deg=270.0, dx=-40.0, dy=0.0, bw_mm=11.50, bh_mm=13.00)
    comps["U4"] = u4_new
    u4_m6 = next(p for p in u4_new.pads if p.num == "M6")
    comps["R40"] = _transform(comps["R40"], dx=(u4_new.bbox[2] + 90.0) - comps["R40"].x, dy=(u4_m6.y - 30.0) - comps["R40"].y)
    comps["C176"] = _transform(comps["C176"], dy=(u4_new.bbox[3] + 95.0) - comps["C176"].y)
    comps["X4"] = _transform(comps["X4"], dx=(u4_new.bbox[2] + 140.0) - comps["X4"].x, dy=(u4_new.bbox[3] + 90.0) - comps["X4"].y)

    # Confirm 0 top-side collisions with U4 true 11.50 x 13.00 mm assembly body
    ux0, uy0, ux1, uy1 = u4_new.bbox
    top_collisions = [
        ref for ref, c in comps.items()
        if ref != "U4" and c.layer_id == 1 and (
            (ux0 <= c.x <= ux1 and uy0 <= c.y <= uy1)
            or any(ux0 <= p.x <= ux1 and uy0 <= p.y <= uy1 for p in c.pads)
        )
    ]
    assert top_collisions == []

    pcb_exp3 = replace(old_pre, components=comps, tracks=[], vias=[])
    topo3 = discover_interface_topologies(pcb_exp3, board_plan=plan_old, interfaces=["EMMC"])
    assert topo3["ok"] is True
    emmc3 = topo3["by_type"]["EMMC"][0]
    emmc_all_nets = set(emmc3.all_copper_nets)
    for s in emmc3.signals:
        for br in s.branches:
            emmc_all_nets.update(br.copper_nets)

    fan3 = synthesize_bga_fanout(
        pcb_exp3, bga_vippo=True, trace_width_mil=3.5, clearance_mil=3.5,
        routing_layers=tuple(plan_old.eligible_routing_layers), plane_layers=tuple(plan_old.plane_layers),
        exclude_nets={n for n in pcb_exp3.nets if n not in emmc_all_nets}, min_hole_gap_mil=8.5,
    )
    port3 = plan_bga_bus_escape_portals(
        pcb_exp3, fanout_tracks=fan3["tracks"], fanout_vias=fan3["vias"], layer_assignments=fan3["layer_assignments"],
        bga_vippo=True, trace_width_mil=3.5, clearance_mil=3.5,
        routing_layers=tuple(plan_old.eligible_routing_layers), plane_layers=tuple(plan_old.plane_layers),
        exclude_nets={n for n in pcb_exp3.nets if n not in emmc_all_nets},
    )
    emmc_d_nets = [s.root_net for s in emmc3.signals if s.signal_role.startswith("D")]
    rv3 = route_master_bus_rivers(
        pcb_exp3,
        [MasterBusRiverSpec("EMMC_D0_7", tuple(emmc_d_nets), width_mil=3.5, clearance_mil=3.5)],
        auto_discover=False,
        existing_tracks=fan3["tracks"] + port3["tracks"],
        existing_vias=fan3["vias"],
        bga_portals=port3.get("portals_list_by_net"),
        fab_clearance_mil=3.5,
        min_hole_gap_mil=8.5,
        board_plan=plan_old,
        allow_partial_commit=False,
        allow_partial_candidate=True,
        total_timeout_s=25.0,
    )
    rem_nets = emmc_all_nets - set(rv3["routed_nets"])
    r3_ctrl = route_pcb_builtin(
        pcb_exp3, grid_mil=12.0, max_passes=6, board_plan=plan_old, rescue_seconds=15.0,
        pre_tracks=fan3["tracks"] + port3["tracks"] + rv3["tracks"],
        pre_vias=fan3["vias"] + rv3["vias"], skip_nets=set(pcb_exp3.nets) - rem_nets, run_diff_tuning=False,
    )
    assert r3_ctrl["ok"] is True

    all_t3 = fan3["tracks"] + port3["tracks"] + rv3["tracks"] + r3_ctrl["tracks"]
    all_v3 = fan3["vias"] + rv3["vias"] + r3_ctrl["vias"]
    pcb_routed = replace(
        pcb_exp3,
        tracks=[PcbTrack(f"t{i}", t.net, t.layer_id, t.x1, t.y1, t.x2, t.y2, t.width, t.locked) for i, t in enumerate(all_t3)],
        vias=[PcbVia(f"v{i}", v.net, v.x, v.y, v.via_d, v.hole_d, v.locked) for i, v in enumerate(all_v3)],
    )
    recon = reconstruct_series_signal_paths(pcb_routed, "U1", "U4")
    assert recon["ok"] is True
    assert recon["series_bridged_count"] == 1
    assert len(recon["connected_members"]) == 12
    clk_p = next(p for p in recon["paths"] if p["root_net"] == "EMMC_CLKOUT")
    assert clk_p["nets"] == ["EMMC_CLKOUT", "$17N20"]
    assert clk_p["all_segments_connected"] is True
    assert clk_p["series_components"][0]["ref"] == "R40"
    assert any(b["via_component"] == "R29" and b["all_segments_connected"] for b in clk_p["branches"])
    strb_p = next(p for p in recon["paths"] if p["root_net"] == "EMMC_DATA_STROBE")
    assert strb_p["all_segments_connected"] is True
    assert any(b["via_component"] == "R43" and b["all_segments_connected"] for b in strb_p["branches"])


@pytest.mark.skipif(
    OLD_PRE_ROUTE is None or OLD_BOARD_PLAN is None or not (OLD_PRE_ROUTE.exists() and OLD_BOARD_PLAN.exists()),
    reason="Set AGENT_EDA_V63_OLD_PRE_ROUTE and AGENT_EDA_V63_OLD_BOARD_PLAN to run Experiment 4A",
)
def test_v63_exp4a_old_lpddr4x_byte_group_atomic_and_half_dqs_rejection() -> None:
    """Experiment 4A: OLD LPDDR4X 200-ball byte group topology + atomic routing + zero half-DQS."""
    assert OLD_PRE_ROUTE is not None and OLD_BOARD_PLAN is not None
    old_pre = parse_pcb_from_docs(load_project_docs(OLD_PRE_ROUTE))
    plan_old = load_board_plan(OLD_BOARD_PLAN)
    topo = discover_interface_topologies(old_pre, board_plan=plan_old, interfaces=["LPDDR4X"])
    assert topo["ok"] is True
    lp4_groups = topo["by_type"]["LPDDR4X"]
    assert len(lp4_groups) == 12  # 8 byte groups + 4 CA_CK groups
    assert topo["coverage"]["LPDDR4X"]["role_coverage_pct"] == 100.0

    # Verify CH0_A_BYTE1 (exact prompt target: DQ8..15 + DM1 + DQS1P/N = 11 nets), CH0_B_BYTE1 & CH1_C_BYTE1
    # ALL route 11/11 atomically with 0 extra vias, 0 half-DQS violations, and 100% electrical connectivity!
    for target_name, audit_key in (
        ("LPDDR4X_CH0_A_BYTE1", "LPDDR4_CH0_A_BYTE1"),
        ("LPDDR4X_CH0_B_BYTE1", "LPDDR4_CH0_B_BYTE1"),
        ("LPDDR4X_CH1_C_BYTE1", "LPDDR4_CH1_C_BYTE1"),
    ):
        grp_t = next(g for g in lp4_groups if g.name == target_name)
        assert len(grp_t.signals) == 11
        assert len(grp_t.diff_pairs) == 1 and grp_t.diff_pairs[0].is_complete
        bnets = set(grp_t.all_copper_nets)
        fan = synthesize_bga_fanout(
            old_pre, bga_vippo=True, trace_width_mil=3.5, clearance_mil=3.5,
            routing_layers=tuple(plan_old.eligible_routing_layers), plane_layers=tuple(plan_old.plane_layers),
            exclude_nets={n for n in old_pre.nets if n not in bnets}, min_hole_gap_mil=8.5,
        )
        port = plan_bga_bus_escape_portals(
            old_pre, fanout_tracks=fan["tracks"], fanout_vias=fan["vias"], layer_assignments=fan["layer_assignments"],
            bga_vippo=True, trace_width_mil=3.5, clearance_mil=3.5,
            routing_layers=tuple(plan_old.eligible_routing_layers), plane_layers=tuple(plan_old.plane_layers),
            exclude_nets={n for n in old_pre.nets if n not in bnets},
        )
        rv = route_master_bus_rivers(
            old_pre,
            [MasterBusRiverSpec(target_name, tuple(sorted(bnets)), width_mil=3.5, clearance_mil=3.5)],
            auto_discover=False,
            existing_tracks=fan["tracks"] + port["tracks"],
            existing_vias=fan["vias"],
            bga_portals=port.get("portals_list_by_net"),
            fab_clearance_mil=3.5,
            min_hole_gap_mil=8.5,
            board_plan=plan_old,
            allow_partial_commit=False,
            allow_partial_candidate=True,
            total_timeout_s=35.0,
        )
        rep = rv["rivers"][0]
        assert rep["committed_as_complete"] is True, f"{target_name} failed atomic commit: {rep}"
        assert rep["status"] == "COMMITTED"
        assert rep["routed_nets"] == 11
        assert rep["vias_used"] == 0
        assert set(rep["layers_used"]) <= set(plan_old.eligible_routing_layers)

        all_t = fan["tracks"] + port["tracks"] + rv["tracks"]
        all_v = fan["vias"] + rv["vias"]
        for net in bnets:
            assert _verify_net_connected(
                old_pre, net, [t for t in all_t if t.net == net], [v for v in all_v if v.net == net]
            ), f"{target_name} net {net} disconnected!"

        pcb_chk = replace(
            old_pre,
            tracks=[PcbTrack(f"t{i}", t.net, t.layer_id, t.x1, t.y1, t.x2, t.y2, t.width, t.locked) for i, t in enumerate(all_t)],
            vias=[PcbVia(f"v{i}", v.net, v.x, v.y, v.via_d, v.hole_d, v.locked) for i, v in enumerate(all_v)],
        )
        aud = audit_ddr_byte_groups(pcb_chk, expected_groups={audit_key: sorted(bnets)})
        grp_aud = next(g for g in aud["groups"] if g["group"] == audit_key)
        assert grp_aud["ok"] is True, grp_aud
        assert grp_aud["dqs_pair_complete"] is True, grp_aud
        assert len(grp_aud["connected_members"]) == 11, grp_aud
        assert aud["half_dqs_violations"] == []


@pytest.mark.skipif(
    HUMAN_EPRO2 is None or not HUMAN_EPRO2.exists(),
    reason="Set AGENT_EDA_V63_HUMAN_EPRO2 to run read-only 12L reference board Experiment 4B",
)
def test_v63_exp4b_human_lpddr5_315ball_independent_modeling_full_coverage() -> None:
    """Experiment 4B: HUMAN 315-ball U143/U144 independently modeled as LPDDR5 (never LPDDR4X!) at 100% coverage."""
    assert HUMAN_EPRO2 is not None
    human = parse_pcb_from_docs(load_project_docs(HUMAN_EPRO2))
    st12 = resolve_stackup(stackup_code="JLC12161H-1080")
    topo = discover_interface_topologies(human, resolved_stackup=st12)
    assert topo["ok"] is True

    # Strictly LPDDR5, NEVER misclassified as LPDDR4X!
    assert "LPDDR4X" not in topo["by_type"]
    lp5 = topo["by_type"]["LPDDR5"]
    assert len(lp5) == 12  # 8 byte groups (CH0 A/B, CH1 C/D x BYTE0/1) + 4 CA_CK groups
    assert topo["coverage"]["LPDDR5"]["role_coverage_pct"] == 100.0
    assert topo["coverage"]["LPDDR5"]["signal_count"] == 148
    assert topo["coverage"]["LPDDR5"]["complete_diff_pair_count"] == 20  # 8 RDQS + 8 WCK + 4 CK

    byte_grps = [g for g in lp5 if "BYTE" in g.sub_group]
    ca_grps = [g for g in lp5 if "CA_CK" in g.sub_group]
    assert len(byte_grps) == 8
    assert len(ca_grps) == 4
    for bg in byte_grps:
        assert bg.metadata["memory_generation"] == "LPDDR5"
        assert bg.metadata["ball_count"] == 315
        assert bg.metadata["has_wck"] is True
        assert bg.metadata["has_rdqs"] is True
        assert len(bg.signals) == 13  # 8 DQ + 1 DMI + 2 RDQS + 2 WCK
        assert len(bg.diff_pairs) == 2 and all(dp.is_complete for dp in bg.diff_pairs)
    for cg in ca_grps:
        assert cg.metadata["ca_width"] == 7  # LPDDR5 has CA0..CA6 (7 bits, not LPDDR4X's 6!)
        assert len(cg.signals) == 11  # CA0..6 + CK_t/c + CS0 + CS1
        assert len(cg.diff_pairs) == 1 and cg.diff_pairs[0].is_complete

    # Also verify full multi-interface discovery on HUMAN
    assert topo["coverage"]["EMMC"]["role_coverage_pct"] == 100.0
    assert topo["coverage"]["RGMII"]["group_count"] == 4  # GMAC0/1 TX & RX strictly separated
    assert topo["coverage"]["RGMII"]["role_coverage_pct"] == 100.0
    assert topo["coverage"]["PCIE"]["group_count"] >= 4
    assert topo["coverage"]["HDMI"]["group_count"] >= 2
    assert topo["coverage"]["MIPI"]["group_count"] == 2
    assert topo["coverage"]["USB3"]["group_count"] >= 4
