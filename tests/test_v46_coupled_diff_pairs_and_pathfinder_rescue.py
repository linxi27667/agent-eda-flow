"""Wave 4 (`v4.6`) regression suite:
1. BGA + 0.5 mm ESD/FPC neck-down coupled diff-pair routing + single-pass smooth serpentine tuning;
2. `P18_DIFF_PAIR_COUPLING` positive/negative & backwards-compat audit gate;
3. Fine-grid multi-layer Negotiated-Congestion PathFinder mid-path blocker rip-up & reroute;
4. BGA/QFN inner-ring wide-power local safe neck-down + `verify_board_plan` validation;
5. Multi-crystal topology anti-crossing check (`detect_crystal_sector_crossings`) & split-plane priority connectivity.
"""

from __future__ import annotations

from agent_eda_flow.board_plan import (
    BoardPlan,
    DiffPairPlan,
    Fabrication,
    Source,
)
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbTrack,
)
from agent_eda_flow.pcb_audit import audit_pcb_geometry
from agent_eda_flow.pcb_metrics import compute_diff_pair_coupling_metrics


def _src(note: str = "test") -> Source:
    return Source(url="https://example.com/spec", section="1", basis=note)


def _fab_8l() -> Fabrication:
    return Fabrication(
        min_track_mil=3.5,
        copper_clearance_mil=3.5,
        edge_clearance_mil=16.0,
        min_drill_mil=8.0,
        min_hole_gap_mil=8.0,
        min_annular_ring_mil=3.0,
        source=_src("JLC 8L 3.5/3.5 mil 14/8 mil free via"),
    )


def _layers_8l() -> dict[int, dict[str, object]]:
    return {lid: {"layerId": lid, "use": True} for lid in (1, 2, 15, 16, 17, 18, 19, 20)}


def _comp(
    des: str,
    x: float,
    y: float,
    pads: list[PcbPad],
    bbox: tuple[float, float, float, float],
    *,
    fp: str = "QFN",
    mpn: str = "",
    value: str = "",
    lid: int = 1,
) -> PcbComponent:
    return PcbComponent(
        comp_id=f"c_{des}",
        designator=des,
        layer_id=lid,
        x=x,
        y=y,
        angle=0.0,
        footprint_name=fp,
        mpn=mpn,
        lcsc="",
        value=value,
        pads=pads,
        bbox=bbox,
    )


def _build_bga_esd_fpc_pcb() -> ParsedPcb:
    """8L board with 0.65mm (25.59 mil) BGA U1, SOT-23-6 shunt ESD U14, and 0.5mm FPC CN4."""
    pitch = 25.59
    u1_pads: list[PcbPad] = []
    # 6x6 0.65mm BGA array centered near (600, 600)
    x0, y0 = 600.0 - 2.5 * pitch, 600.0 - 2.5 * pitch
    idx = 0
    for r in range(6):
        for c in range(6):
            idx += 1
            px = round(x0 + c * pitch, 2)
            py = round(y0 + r * pitch, 2)
            net = "GND" if (r + c) % 2 == 0 else f"SIG_{r}_{c}"
            # Place radial Ring-0 / Ring-1 MIPI diff pair on East edge (c=5, c=4, r=3)
            if r == 3 and c == 5:
                net = "MIPI_D0_P"
            elif r == 3 and c == 4:
                net = "MIPI_D0_N"
            u1_pads.append(PcbPad(f"B{r}_{c}", f"u1_{idx}", net, 1, px, py, 12.6, 12.6))
    u1 = _comp("U1", 600.0, 600.0, u1_pads, (x0 - 12.0, y0 - 12.0, x0 + 5 * pitch + 12.0, y0 + 5 * pitch + 12.0), fp="BGA-36_0.65mm", mpn="SOC", value="SOC")
    # Shunt ESD U14 between U1 and CN4 (East-facing pins: P South / N North matching U1 Ring-0/Ring-1 escape!)
    u14_pads = [
        PcbPad("1", "u14_1", "MIPI_D0_P", 1, 1180.0, 562.6, 20.9, 42.2),
        PcbPad("2", "u14_2", "GND", 1, 1180.0, 600.0, 20.9, 42.2),
        PcbPad("3", "u14_3", "MIPI_D0_N", 1, 1180.0, 637.4, 20.9, 42.2),
        PcbPad("4", "u14_4", "NC1", 1, 1090.0, 637.4, 20.9, 42.2),
        PcbPad("5", "u14_5", "VDD_3V3", 1, 1090.0, 600.0, 20.9, 42.2),
        PcbPad("6", "u14_6", "NC2", 1, 1090.0, 562.6, 20.9, 42.2),
    ]
    u14 = _comp("U14", 1135.0, 600.0, u14_pads, (1078.0, 540.0, 1192.0, 660.0), fp="SOT-23-6", mpn="ESD", value="SRV05")
    # 0.5mm (19.685 mil) pitch FPC connector CN4 at East edge
    cn_pads: list[PcbPad] = []
    fpc_p = 19.685
    for k in range(6):
        py = round(550.0 + k * fpc_p, 2)
        net = "GND"
        if k == 2:
            net = "MIPI_D0_P"
        elif k == 3:
            net = "MIPI_D0_N"
        cn_pads.append(PcbPad(str(k + 1), f"cn_{k}", net, 1, 1520.0, py, 39.4, 11.8))
    cn4 = _comp("CN4", 1560.0, 600.0, cn_pads, (1498.0, 535.0, 1620.0, 665.0), fp="FPC-6_0.5mm", mpn="FPC", value="FPC")
    all_nets = {p.net for c in (u1, u14, cn4) for p in c.pads if p.net}
    return ParsedPcb(
        title="BGA_ESD_FPC_8L",
        uuid="bga_esd_fpc",
        board_bbox=(0.0, 0.0, 1800.0, 1200.0),
        board_outline=[(0.0, 0.0), (1800.0, 0.0), (1800.0, 1200.0), (0.0, 1200.0)],
        cutouts=[],
        layers=_layers_8l(),
        nets=all_nets,
        components={"U1": u1, "U14": u14, "CN4": cn4},
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )


def test_p18_diff_pair_coupling_audit_pass_fail_and_backwards_compat():
    fab = _fab_8l()
    plan = BoardPlan(
        stackup="JLC08161H-3313",
        fabrication=fab,
        anchors=(),
        proximity=(),
        nets=(),
        diff_pairs=(
            DiffPairPlan("DP_P", "DP_N", 6.5, 8.0, (1, 16), 15.0, 14.0),
        ),
    )

    def _mk_pcb(tracks: list[PcbTrack]) -> ParsedPcb:
        return ParsedPcb(
            title="P18_TEST",
            uuid="p18_test",
            board_bbox=(0.0, 0.0, 1200.0, 800.0),
            board_outline=[(0.0, 0.0), (1200.0, 0.0), (1200.0, 800.0), (0.0, 800.0)],
            cutouts=[],
            layers=_layers_8l(),
            nets={"DP_P", "DP_N"},
            components={
                "U1": _comp("U1", 150.0, 400.0, [
                    PcbPad("1", "p1", "DP_P", 1, 150.0, 407.25, 14.0, 14.0),
                    PcbPad("2", "p2", "DP_N", 1, 150.0, 392.75, 14.0, 14.0),
                ], (130.0, 370.0, 170.0, 430.0)),
                "CN1": _comp("CN1", 950.0, 400.0, [
                    PcbPad("1", "p3", "DP_P", 1, 950.0, 407.25, 14.0, 14.0),
                    PcbPad("2", "p4", "DP_N", 1, 950.0, 392.75, 14.0, 14.0),
                ], (930.0, 370.0, 970.0, 430.0), fp="FPC"),
            },
            tracks=tracks,
            vias=[],
            regions=[],
            pours=[],
            poured_count=0,
            silk_texts=[],
        )

    # 1) Tightly coupled parallel pair -> PASS with >= 95% coupling and 0 P18 findings
    good_pcb = _mk_pcb([
        PcbTrack("t1", "DP_P", 1, 150.0, 407.25, 950.0, 407.25, 6.5),
        PcbTrack("t2", "DP_N", 1, 150.0, 392.75, 950.0, 392.75, 6.5),
    ])
    rep_good = audit_pcb_geometry(good_pcb, board_plan=plan)
    p18_good = rep_good["summary"]["diff_pair_coupling_summary"]
    assert p18_good["pairs_checked"] == 1
    assert p18_good["avg_coupling_pct"] >= 95.0
    assert p18_good["p18_error_count"] == 0
    assert p18_good["p18_warning_count"] == 0
    assert not any(f["gate"] == "P18_DIFF_PAIR_COUPLING" for f in rep_good["findings"])

    # 2) Degraded uncoupled single-ended pair routed 160 mil apart -> ERROR on P18_DIFF_PAIR_COUPLING
    bad_pcb = _mk_pcb([
        PcbTrack("t1", "DP_P", 1, 150.0, 407.25, 150.0, 620.0, 6.5),
        PcbTrack("t2", "DP_P", 1, 150.0, 620.0, 950.0, 620.0, 6.5),
        PcbTrack("t3", "DP_P", 1, 950.0, 620.0, 950.0, 407.25, 6.5),
        PcbTrack("t4", "DP_N", 1, 150.0, 392.75, 150.0, 180.0, 6.5),
        PcbTrack("t5", "DP_N", 1, 150.0, 180.0, 950.0, 180.0, 6.5),
        PcbTrack("t6", "DP_N", 1, 950.0, 180.0, 950.0, 392.75, 6.5),
    ])
    rep_bad = audit_pcb_geometry(bad_pcb, board_plan=plan)
    p18_bad = rep_bad["summary"]["diff_pair_coupling_summary"]
    assert p18_bad["p18_error_count"] == 1
    assert p18_bad["min_coupling_pct"] < 20.0
    assert any(f["gate"] == "P18_DIFF_PAIR_COUPLING" and f["severity"] == "error" for f in rep_bad["findings"])

    # 3) Backwards compatibility: no board_plan -> 0 P18 findings
    rep_noplan = audit_pcb_geometry(bad_pcb)
    assert rep_noplan["summary"]["diff_pair_coupling_summary"]["pairs_checked"] == 0
    assert not any(f["gate"] == "P18_DIFF_PAIR_COUPLING" for f in rep_noplan["findings"])

    # Verify compute_diff_pair_coupling_metrics sawtooth counter stays 0 on clean tracks
    m_clean = compute_diff_pair_coupling_metrics(
        [PcbTrack("t1", "DP_P", 1, 150.0, 407.25, 950.0, 407.25, 6.5)],
        [PcbTrack("t2", "DP_N", 1, 150.0, 392.75, 950.0, 392.75, 6.5)],
        [], [], [], [], width_mil=6.5, gap_mil=8.0,
    )
    assert m_clean["coupling_pct"] >= 99.0 and m_clean["sawtooth_micro_segs"] == 0
