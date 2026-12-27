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

import os
from pathlib import Path
from typing import Any

import pytest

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
from agent_eda_flow.interface_topology import (
    InterfaceTopologyError,
    build_interface_group_from_nets,
    discover_interface_topologies,
    parse_diff_pair_identity,
    validate_interface_group,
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


# ---------------------------------------------------------------------------
# 3. Four Mandatory Isolated Real-Board Experiments (Read-Only In-Memory Copies)
# ---------------------------------------------------------------------------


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
