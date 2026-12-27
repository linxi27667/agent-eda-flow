"""v3.6 Clean-room tests for A5-01, A7-04/05, A9-01..08, and A10 polygon-pad / footprint-hole /
locked-route / crystal-series / MIPI-skew / series-path / copper-cutout / reference-void signoff.
"""

from __future__ import annotations

import copy

from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbPour,
    PcbRegion,
    PcbTrack,
    PcbVia,
)
from agent_eda_flow.signoff_engine import (
    compute_series_bus_paths,
    run_production_signoff,
)


def _mk_comp(
    des: str,
    mpn: str,
    x: float,
    y: float,
    pads_spec: list[tuple[str, float, float, str, float, float]],
    *,
    layer_id: int = 1,
) -> PcbComponent:
    pads = [
        PcbPad(pn, f"{des}_{pn}", net, layer_id, x + dx, y + dy, pw, ph)
        for pn, dx, dy, net, pw, ph in pads_spec
    ]
    xs = [p.x - p.width / 2.0 for p in pads] + [p.x + p.width / 2.0 for p in pads]
    ys = [p.y - p.height / 2.0 for p in pads] + [p.y + p.height / 2.0 for p in pads]
    return PcbComponent(des, des, layer_id, x, y, 0.0, mpn, mpn, "", mpn, True, pads, (min(xs), min(ys), max(xs), max(ys)))


def test_v360_a9_03_to_08_and_a7_04_05_production_signoff_mutations() -> None:
    """Single-mutation verification of MIPI_INTRA_SKEW, PATH_INCOMPLETE, RETURN_MISSING, RF_VIA, CLOCK_VIA, COPPER_CUTOUT, REFERENCE_VOID."""
    comps = {
        "U1": _mk_comp("U1", "ESP32-P4NRW32", 1000.0, 1000.0, [
            ("1", 80.0, 20.0, "P4_XTAL_P", 20.0, 20.0),
            ("2", 80.0, -20.0, "P4_XTAL_N", 20.0, 20.0),
            ("3", 80.0, 80.0, "CSI_CLKP", 20.0, 20.0),
            ("4", 80.0, 120.0, "CSI_CLKN", 20.0, 20.0),
            ("5", 80.0, 180.0, "SDIO_CLK_P4", 20.0, 20.0),
            ("6", -80.0, 0.0, "C6_ANT", 20.0, 20.0),
            ("7", 0.0, 0.0, "GND", 60.0, 60.0),
        ]),
        "X1": _mk_comp("X1", "40MHz", 1300.0, 1000.0, [
            ("1", -30.0, 20.0, "P4_XTAL_P", 24.0, 24.0), ("2", 30.0, 20.0, "GND", 24.0, 24.0),
            ("3", -30.0, -20.0, "P4_XTAL_N", 24.0, 24.0), ("4", 30.0, -20.0, "GND", 24.0, 24.0),
        ]),
        "C1": _mk_comp("C1", "18pF", 1180.0, 1020.0, [("1", -15.0, 0.0, "P4_XTAL_P", 18.0, 18.0), ("2", 15.0, 0.0, "GND", 18.0, 18.0)]),
        "C2": _mk_comp("C2", "18pF", 1180.0, 980.0, [("1", -15.0, 0.0, "P4_XTAL_N", 18.0, 18.0), ("2", 15.0, 0.0, "GND", 18.0, 18.0)]),
        "R23": _mk_comp("R23", "22R", 1250.0, 1180.0, [("1", -20.0, 0.0, "SDIO_CLK_P4", 18.0, 18.0), ("2", 20.0, 0.0, "SDIO_CLK", 18.0, 18.0)]),
        "U2": _mk_comp("U2", "ESP32-C6FH4", 1600.0, 1180.0, [("24", -40.0, 0.0, "SDIO_CLK", 20.0, 20.0), ("33", 0.0, 0.0, "GND", 60.0, 60.0)]),
        "ANT1": _mk_comp("ANT1", "ANT", 600.0, 1000.0, [("1", 20.0, 0.0, "C6_ANT", 24.0, 24.0), ("2", -20.0, 0.0, "GND", 24.0, 24.0)]),
    }
    tracks = [
        PcbTrack("t1", "P4_XTAL_P", 1, 1080.0, 1020.0, 1270.0, 1020.0, 6.0, locked=True),
        PcbTrack("t2", "P4_XTAL_N", 1, 1080.0, 980.0, 1270.0, 980.0, 6.0, locked=True),
        PcbTrack("t3", "CSI_CLKP", 1, 1080.0, 1080.0, 1580.0, 1080.0, 6.0),
        PcbTrack("t4", "CSI_CLKN", 1, 1080.0, 1120.0, 1580.0, 1120.0, 6.0),
        PcbTrack("t5", "SDIO_CLK_P4", 1, 1080.0, 1180.0, 1230.0, 1180.0, 6.0),
        PcbTrack("t6", "SDIO_CLK", 1, 1270.0, 1180.0, 1560.0, 1180.0, 6.0),
        PcbTrack("t7", "C6_ANT", 1, 920.0, 1000.0, 620.0, 1000.0, 13.3),
    ]
    vias = [
        PcbVia("v1", "GND", 1000.0, 1000.0, 12.1, 24.2),
        PcbVia("v2", "GND", 1600.0, 1180.0, 12.1, 24.2),
    ]
    pours = [
        PcbPour("pr1", "GND", 15, "L2_GND", (30.0, 30.0, 1970.0, 1970.0), [(30.0, 30.0), (1970.0, 30.0), (1970.0, 1970.0), (30.0, 1970.0)]),
    ]
    base_pcb = ParsedPcb(
        "PCB1", "u_s", (0.0, 0.0, 2000.0, 2000.0),
        [(0.0, 0.0), (2000.0, 0.0), (2000.0, 2000.0), (0.0, 2000.0)],
        [], {1: {}, 2: {}, 15: {}, 16: {}},
        {p.net for c in comps.values() for p in c.pads if p.net},
        comps, tracks, vias, [], pours, 0, [],
    )
    ok_rep = run_production_signoff(base_pcb)
    assert ok_rep["passed"] is True and ok_rep["summary"]["error_count"] == 0, ok_rep["findings"]
    sbp = compute_series_bus_paths(base_pcb)
    assert len(sbp) == 1 and sbp[0]["series_part"] == "R23" and sbp[0]["incomplete"] is False

    # A9-03: MIPI_INTRA_SKEW
    b_skew = copy.deepcopy(base_pcb)
    b_skew.tracks[2].x2 += 35.0
    r_skew = run_production_signoff(b_skew)
    assert r_skew["passed"] is False and any(f.get("code") == "MIPI_INTRA_SKEW" for f in r_skew["findings"])

    # A9-04: PATH_INCOMPLETE
    b_inc = copy.deepcopy(base_pcb)
    b_inc.tracks = [t for t in b_inc.tracks if t.net != "SDIO_CLK"]
    r_inc = run_production_signoff(b_inc)
    assert r_inc["passed"] is False and any(f.get("code") == "PATH_INCOMPLETE" for f in r_inc["findings"])

    # A9-05: RETURN_MISSING (HS via > 160 mil from nearest GND via)
    b_ret = copy.deepcopy(base_pcb)
    b_ret.vias.append(PcbVia("v_hs", "SDIO_CLK", 1300.0, 1400.0, 12.1, 24.2))
    r_ret = run_production_signoff(b_ret)
    assert any(f.get("code") == "RETURN_MISSING" for f in r_ret["findings"])

    # A9-07: RF_VIA
    b_rf = copy.deepcopy(base_pcb)
    b_rf.vias.append(PcbVia("v_rf", "C6_ANT", 760.0, 1000.0, 12.1, 24.2))
    r_rf = run_production_signoff(b_rf)
    assert r_rf["passed"] is False and any(f.get("code") == "RF_VIA" for f in r_rf["findings"])

    # A7-04: CLOCK_VIA
    b_ck = copy.deepcopy(base_pcb)
    b_ck.vias.append(PcbVia("v_ck", "P4_XTAL_P", 1150.0, 1020.0, 12.1, 24.2))
    r_ck = run_production_signoff(b_ck)
    assert r_ck["passed"] is False and any(f.get("code") == "CLOCK_VIA" for f in r_ck["findings"])

    # A9-08: COPPER_CUTOUT
    b_cut = copy.deepcopy(base_pcb)
    b_cut.cutouts = [(1300.0, 1060.0, 1360.0, 1100.0)]
    r_cut = run_production_signoff(b_cut)
    assert r_cut["passed"] is False and any(f.get("code") == "COPPER_CUTOUT" for f in r_cut["findings"])

    # A7-05: REFERENCE_VOID (L15 plane keepout crossing under L1 CSI_CLKP)
    b_rv = copy.deepcopy(base_pcb)
    b_rv.regions = [
        PcbRegion("r_l15", 15, ["COPPER", "PLANE"], (1260.0, 1050.0, 1340.0, 1110.0),
                  [(1260.0, 1050.0), (1340.0, 1050.0), (1340.0, 1110.0), (1260.0, 1110.0)], "SPLIT_L15")
    ]
    r_rv = run_production_signoff(b_rv)
    assert r_rv["passed"] is False and any(f.get("code") == "REFERENCE_VOID" for f in r_rv["findings"])
