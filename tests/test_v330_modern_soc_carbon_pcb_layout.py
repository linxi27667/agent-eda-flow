"""v3.3 Modern Bare-Chip Multi-SoC Carbon PCB Layout Engine & v3.2.1 Schematic Polish Tests."""

from __future__ import annotations

import math
from pathlib import Path

from agent_eda_flow.eprj3_parser import ParsedPcb, PcbComponent, PcbPad
from agent_eda_flow.pcb_macros import (
    _edge_connector_angle,
    discover_pcb_architecture,
    estimate_compact_board_size_mil,
    score_pcb_layout,
    solve_carbon_hierarchical_layout,
    synthesize_carbon_board_plan,
)
from agent_eda_flow.sch_builder import build_schematic_from_spec


def _comp(
    ref: str,
    mpn: str,
    x: float,
    y: float,
    pads: list[tuple[str, str, float, float]],
    *,
    bbox_rel: tuple[float, float, float, float] | None = None,
    value: str = "",
    angle: float = 0.0,
) -> PcbComponent:
    p_objs = [PcbPad(num, f"p_{ref}_{i}", net, 1, x + dx, y + dy, 24.0, 24.0) for i, (num, net, dx, dy) in enumerate(pads)]
    if bbox_rel is not None:
        bbox = (x + bbox_rel[0], y + bbox_rel[1], x + bbox_rel[2], y + bbox_rel[3])
    else:
        xs = [p.x - 15.0 for p in p_objs] + [p.x + 15.0 for p in p_objs]
        ys = [p.y - 15.0 for p in p_objs] + [p.y + 15.0 for p in p_objs]
        bbox = (min(xs), min(ys), max(xs), max(ys))
    return PcbComponent(
        comp_id=f"c_{ref}",
        designator=ref,
        layer_id=1,
        x=x,
        y=y,
        angle=angle,
        mpn=mpn,
        value=value or mpn,
        pads=p_objs,
        bbox=bbox,
    )


def _pass2(ref: str, mpn: str, net1: str, net2: str, *, val: str = "100nF", w: float = 100.0, h: float = 55.0) -> PcbComponent:
    return _comp(
        ref,
        mpn,
        500.0,
        500.0,
        [("1", net1, -w / 2.0 + 18.0, 0.0), ("2", net2, w / 2.0 - 18.0, 0.0)],
        bbox_rel=(-w / 2.0, -h / 2.0, w / 2.0, h / 2.0),
        value=val,
    )


def _build_synthetic_modern_soc_pcb() -> ParsedPcb:
    """Build a realistic clean-room bare-chip Dual-SoC + Dual-Type-C + RF + Audio + MIPI + SD + HMI PCB."""
    comps: dict[str, PcbComponent] = {}

    # Main SoC (ESP32-P4 style QFN)
    u1_pads = [
        ("1", "XTAL_P", -100.0, 180.0),
        ("2", "XTAL_N", -60.0, 180.0),
        ("3", "SDIO_CMD", 80.0, 180.0),
        ("4", "SDIO_CLK", 120.0, 180.0),
        ("5", "CSI_D0P", 20.0, -180.0),
        ("6", "CSI_D0N", 60.0, -180.0),
        ("7", "FLASH_CS", -120.0, -180.0),
        ("8", "FLASH_CLK", -80.0, -180.0),
        ("9", "USB1_DP", -180.0, -80.0),
        ("10", "USB1_DM", -180.0, -40.0),
        ("11", "SD_CLK", -180.0, 80.0),
        ("12", "SD_CMD", -180.0, 120.0),
        ("13", "I2S_BCLK", 180.0, -80.0),
        ("14", "I2S_LRCK", 180.0, -40.0),
        ("15", "U0TXD", 180.0, 40.0),
        ("16", "U0RXD", 180.0, 80.0),
        ("17", "VO1", 180.0, 120.0),
        ("18", "VDD_HP", -180.0, 0.0),
        ("19", "VDD_3V3", 0.0, 180.0),
        ("20", "GND", 0.0, 0.0),
    ]
    comps["U1"] = _comp("U1", "ESP32-P4NRW32", 1800.0, 1400.0, u1_pads, bbox_rel=(-200.0, -200.0, 200.0, 200.0))

    # Wireless RF Co-Processor (ESP32-C6) + CLC RF Match + U.FL + X2
    comps["U2"] = _comp(
        "U2",
        "ESP32-C6FH4",
        2500.0,
        2000.0,
        [
            ("1", "RF_ANT", 0.0, 110.0),
            ("2", "C6_XTAL_P", 110.0, 20.0),
            ("3", "C6_XTAL_N", 110.0, -20.0),
            ("4", "SDIO_CMD", -110.0, 20.0),
            ("5", "SDIO_CLK", -110.0, -20.0),
            ("6", "VDD_3V3", 0.0, -110.0),
            ("7", "GND", 0.0, 0.0),
        ],
        bbox_rel=(-120.0, -120.0, 120.0, 120.0),
    )
    comps["CN5"] = _comp(
        "CN5",
        "U.FL-R-SMT-1(80)",
        2600.0,
        2400.0,
        [("1", "ANT_FEED", 0.0, -50.0), ("2", "GND", -60.0, 0.0), ("3", "GND", 60.0, 0.0)],
        bbox_rel=(-80.0, -60.0, 80.0, 80.0),
    )
    comps["C44"] = _pass2("C44", "0402_2.2pF", "RF_ANT", "GND", val="2.2pF", w=60.0, h=35.0)
    comps["L3"] = _pass2("L3", "LQP15MN2N2B02D", "RF_ANT", "ANT_FEED", val="2.2nH", w=60.0, h=35.0)
    comps["C45"] = _pass2("C45", "0402_1pF", "ANT_FEED", "GND", val="1pF", w=60.0, h=35.0)
    comps["X2"] = _comp(
        "X2",
        "40MHZ/3225",
        2700.0,
        2000.0,
        [("1", "C6_XTAL_P", -40.0, -30.0), ("2", "GND", 40.0, -30.0), ("3", "C6_XTAL_N", 40.0, 30.0), ("4", "GND", -40.0, 30.0)],
        bbox_rel=(-65.0, -50.0, 65.0, 50.0),
    )
    comps["C35"] = _pass2("C35", "0603_12pF", "C6_XTAL_P", "GND", val="12pF")
    comps["C36"] = _pass2("C36", "0603_12pF", "C6_XTAL_N", "GND", val="12pF")

    # Main SoC Crystal + Flash + VO1 cap + Decap bank
    comps["X1"] = _comp(
        "X1",
        "40MHZ/3225",
        1800.0,
        1800.0,
        [("1", "XTAL_P", -40.0, -30.0), ("2", "GND", 40.0, -30.0), ("3", "XTAL_N", 40.0, 30.0), ("4", "GND", -40.0, 30.0)],
        bbox_rel=(-65.0, -50.0, 65.0, 50.0),
    )
    comps["C15"] = _pass2("C15", "0603_12pF", "XTAL_P", "GND", val="12pF")
    comps["C16"] = _pass2("C16", "0603_12pF", "XTAL_N", "GND", val="12pF")
    comps["U3"] = _comp(
        "U3",
        "W25Q128JVSIQ",
        1600.0,
        900.0,
        [("1", "FLASH_CS", -80.0, 60.0), ("6", "FLASH_CLK", 80.0, 60.0), ("8", "VDD_3V3", -80.0, -60.0), ("4", "GND", 80.0, -60.0)],
        bbox_rel=(-100.0, -140.0, 100.0, 140.0),
    )
    comps["C20"] = _pass2("C20", "0603_1uF", "VO1", "GND", val="1uF")
    for idx in range(21, 30):
        comps[f"C{idx}"] = _pass2(f"C{idx}", "0603_100nF", "VDD_3V3", "GND", val="100nF")

    # Dual Type-C (realistic signal pads at +Y so WEST outward = 270 deg!)
    comps["CN1"] = _comp(
        "CN1",
        "TYPE-C-31-M-12",
        400.0,
        800.0,
        [("A6", "USB1_DP", 0.0, 136.0), ("A7", "USB1_DM", 15.0, 136.0), ("A5", "$6N24", -30.0, 136.0), ("B5", "$6N25", 30.0, 136.0), ("A4", "VBUS_1", -50.0, 136.0), ("S1", "GND", -170.0, -100.0), ("S2", "GND", 170.0, -100.0)],
        bbox_rel=(-190.0, -160.0, 190.0, 160.0),
    )
    comps["U10"] = _comp(
        "U10",
        "USBLC6-2SC6",
        700.0,
        800.0,
        [("1", "USB1_DP", -45.0, 30.0), ("3", "USB1_DM", -45.0, -30.0), ("5", "VBUS_1", 45.0, 30.0), ("2", "GND", 45.0, -30.0)],
        bbox_rel=(-65.0, -65.0, 65.0, 65.0),
    )
    comps["R1"] = _pass2("R1", "0603_5.1k", "$6N24", "GND", val="5.1k")
    comps["R2"] = _pass2("R2", "0603_5.1k", "$6N25", "GND", val="5.1k")
    comps["F1"] = _pass2("F1", "BSMD1206", "VBUS_1", "VBUS_F", val="1.5A", w=140.0, h=70.0)
    comps["D1"] = _pass2("D1", "SS34", "VBUS_F", "VBUS_5V", val="SS34", w=180.0, h=90.0)

    comps["CN2"] = _comp(
        "CN2",
        "TYPE-C-31-M-12",
        400.0,
        1800.0,
        [("A6", "USB2_DP", 0.0, 136.0), ("A7", "USB2_DM", 15.0, 136.0), ("A5", "USB2_CC1", -30.0, 136.0), ("B5", "USB2_CC2", 30.0, 136.0), ("A4", "VBUS_2", -50.0, 136.0), ("S1", "GND", -170.0, -100.0), ("S2", "GND", 170.0, -100.0)],
        bbox_rel=(-190.0, -160.0, 190.0, 160.0),
    )
    comps["U11"] = _comp(
        "U11",
        "USBLC6-2SC6",
        700.0,
        1800.0,
        [("1", "USB2_DP", -45.0, 30.0), ("3", "USB2_DM", -45.0, -30.0), ("5", "VBUS_2", 45.0, 30.0), ("2", "GND", 45.0, -30.0)],
        bbox_rel=(-65.0, -65.0, 65.0, 65.0),
    )
    comps["U4"] = _comp(
        "U4",
        "CH343P",
        1000.0,
        1800.0,
        [("1", "USB2_DP", -60.0, 30.0), ("2", "USB2_DM", -60.0, -30.0), ("3", "U0TXD", 60.0, 40.0), ("4", "U0RXD", 60.0, 10.0), ("5", "DTR", 60.0, -20.0), ("6", "RTS", 60.0, -50.0), ("7", "VDD_3V3", 0.0, 60.0), ("8", "GND", 0.0, -60.0)],
        bbox_rel=(-75.0, -75.0, 75.0, 75.0),
    )
    comps["R15"] = _pass2("R15", "0603_5.1k", "USB2_CC1", "GND", val="5.1k")
    comps["R16"] = _pass2("R16", "0603_5.1k", "USB2_CC2", "GND", val="5.1k")
    comps["R17"] = _pass2("R17", "0603_10k", "DTR", "Q1_B", val="10k")
    comps["R18"] = _pass2("R18", "0603_10k", "RTS", "Q2_B", val="10k")
    comps["Q1"] = _comp("Q1", "S8050", 1200.0, 1850.0, [("1", "Q1_B", -30.0, 0.0), ("2", "RTS", 30.0, 30.0), ("3", "P4_EN", 30.0, -30.0)], bbox_rel=(-55.0, -55.0, 55.0, 55.0))
    comps["Q2"] = _comp("Q2", "S8050", 1200.0, 1750.0, [("1", "Q2_B", -30.0, 0.0), ("2", "DTR", 30.0, 30.0), ("3", "P4_BOOT", 30.0, -30.0)], bbox_rel=(-55.0, -55.0, 55.0, 55.0))

    # Dual Sync-Buck Power Stages (3.3V & 1.2V VDD_HP)
    comps["U5"] = _comp("U5", "SY8089AAAC", 1000.0, 1000.0, [("4", "VBUS_5V", -45.0, 30.0), ("3", "SW_3V3", 45.0, 0.0), ("5", "FB_3V3", 45.0, -30.0), ("2", "GND", -45.0, -30.0)], bbox_rel=(-65.0, -60.0, 65.0, 60.0))
    comps["L1"] = _pass2("L1", "ZENR6045T2R2M", "SW_3V3", "VDD_3V3", val="2.2uH", w=240.0, h=240.0)
    comps["R4"] = _pass2("R4", "0603_470k", "VDD_3V3", "FB_3V3", val="470k")
    comps["R5"] = _pass2("R5", "0603_100k", "FB_3V3", "GND", val="100k")
    comps["U6"] = _comp("U6", "SY8089AAAC", 1300.0, 1400.0, [("4", "VBUS_5V", -45.0, 30.0), ("3", "SW_HP", 45.0, 0.0), ("5", "FB_HP", 45.0, -30.0), ("2", "GND", -45.0, -30.0)], bbox_rel=(-65.0, -60.0, 65.0, 60.0))
    comps["L2"] = _pass2("L2", "ASPI-4020HI-1R0M", "SW_HP", "VDD_HP", val="1.0uH", w=190.0, h=165.0)
    comps["R6"] = _pass2("R6", "0603_100k", "VDD_HP", "FB_HP", val="100k")
    comps["R7"] = _pass2("R7", "0603_100k", "FB_HP", "GND", val="100k")

    # MicroSD (TF-01A: signal pins at +Y -> NORTH outward = 180 deg)
    comps["CN3"] = _comp(
        "CN3",
        "TF-01A",
        1600.0,
        2400.0,
        [("1", "SD_CLK", -60.0, 260.0), ("2", "SD_CMD", 0.0, 260.0), ("3", "VDD_3V3", 60.0, 260.0), ("S1", "GND", -300.0, -180.0), ("S2", "GND", 300.0, -180.0)],
        bbox_rel=(-320.0, -280.0, 320.0, 300.0),
    )
    comps["R29"] = _pass2("R29", "0603_10k", "SD_CMD", "VDD_3V3", val="10k")

    # MIPI-CSI 15P FPC (signal pins at +Y -> SOUTH outward = 0 deg) + 1.8V LDO
    comps["CN4"] = _comp(
        "CN4",
        "AFA07-S15FCC-00",
        1800.0,
        300.0,
        [("1", "CSI_D0P", -100.0, 95.0), ("2", "CSI_D0N", -50.0, 95.0), ("3", "CAM_SCL", 0.0, 95.0), ("4", "VDD_1V8", 50.0, 95.0), ("S1", "GND", -400.0, -60.0), ("S2", "GND", 400.0, -60.0)],
        bbox_rel=(-430.0, -140.0, 430.0, 140.0),
    )
    comps["U7"] = _comp(
        "U7",
        "TLV74318PDBVR",
        2200.0,
        400.0,
        [("1", "VDD_3V3", -45.0, 25.0), ("2", "GND", -45.0, 0.0), ("3", "VDD_3V3", -45.0, -25.0), ("4", "", 45.0, -25.0), ("5", "VDD_1V8", 45.0, 25.0)],
        bbox_rel=(-65.0, -60.0, 65.0, 60.0),
    )

    # Quiet Audio Island (ES8311 Codec + LOE6050 Mic + NS4150B Amp + Gain R38/39 + PH2.0 SPK)
    comps["U8"] = _comp("U8", "ES8311", 3000.0, 900.0, [("1", "I2S_BCLK", -60.0, 40.0), ("2", "I2S_LRCK", -60.0, 0.0), ("3", "MIC_IN", -60.0, -40.0), ("4", "CODEC_OUT", 0.0, -60.0), ("5", "VDD_3V3", 60.0, 40.0), ("6", "GND", 0.0, 0.0)], bbox_rel=(-75.0, -75.0, 75.0, 75.0))
    comps["U13"] = _comp("U13", "LOE6050PLC321CA", 2700.0, 900.0, [("1", "MIC_IN", 40.0, 0.0), ("2", "GND", -40.0, 0.0)], bbox_rel=(-130.0, -130.0, 130.0, 130.0))
    comps["R38"] = _pass2("R38", "0603_20k", "CODEC_OUT", "AMP_INP", val="20k")
    comps["R39"] = _pass2("R39", "0603_20k", "GND", "AMP_INN", val="20k")
    comps["U9"] = _comp("U9", "NS4150B", 3000.0, 550.0, [("1", "AMP_INP", -30.0, 60.0), ("2", "AMP_INN", 30.0, 60.0), ("5", "SPK_P", -30.0, -60.0), ("8", "SPK_N", 30.0, -60.0), ("6", "VBUS_5V", 60.0, 0.0), ("7", "GND", -60.0, 0.0)], bbox_rel=(-70.0, -90.0, 70.0, 90.0))
    comps["CN6"] = _comp("CN6", "PH2.0-2P", 3000.0, 220.0, [("1", "SPK_P", -40.0, 118.0), ("2", "SPK_N", 40.0, 118.0), ("S1", "GND", -130.0, -80.0), ("S2", "GND", 130.0, -80.0)], bbox_rel=(-160.0, -180.0, 160.0, 180.0))

    # HMI & GPIO Expansion (CN7 intentionally shares U0TXD/U0RXD/CAM_SCL & SW1/SW2 share P4_EN/P4_BOOT to test zero cluster leak!)
    cn7_pads = [
        ("1", "VDD_3V3", -400.0, -50.0),
        ("2", "VBUS_5V", -400.0, 50.0),
        ("3", "U0TXD", -300.0, -50.0),
        ("4", "U0RXD", -300.0, 50.0),
        ("5", "CAM_SCL", -200.0, -50.0),
        ("6", "GND", -200.0, 50.0),
        ("7", "EXP_1", -100.0, -50.0),
        ("8", "EXP_2", -100.0, 50.0),
        ("9", "EXP_3", 100.0, -50.0),
        ("10", "EXP_4", 100.0, 50.0),
    ]
    comps["CN7"] = _comp("CN7", "HDR-F_2.54_2x10", 3500.0, 1400.0, cn7_pads, bbox_rel=(-500.0, -100.0, 500.0, 100.0))
    comps["SW1"] = _comp("SW1", "TS-1088", 400.0, 200.0, [("1", "P4_EN", -60.0, 0.0), ("2", "GND", 60.0, 0.0)], bbox_rel=(-100.0, -60.0, 100.0, 60.0))
    comps["SW2"] = _comp("SW2", "TS-1088", 700.0, 200.0, [("1", "P4_BOOT", -60.0, 0.0), ("2", "GND", 60.0, 0.0)], bbox_rel=(-100.0, -60.0, 100.0, 60.0))
    comps["SW3"] = _comp("SW3", "TS-1088", 1000.0, 200.0, [("1", "KEY_USER", -60.0, 0.0), ("2", "GND", 60.0, 0.0)], bbox_rel=(-100.0, -60.0, 100.0, 60.0))
    comps["LED1"] = _comp("LED1", "WS2812B", 1300.0, 200.0, [("1", "VBUS_5V", -50.0, 40.0), ("4", "RGB_5V", 50.0, 40.0), ("3", "GND", 50.0, -40.0)], bbox_rel=(-80.0, -70.0, 80.0, 70.0))
    comps["U12"] = _comp("U12", "SN74AHCT1G125DBVT", 1300.0, 400.0, [("2", "RGB_DIN", -40.0, 0.0), ("4", "RGB_5V", 40.0, 0.0), ("5", "VBUS_5V", 0.0, 40.0), ("3", "GND", 0.0, -40.0)], bbox_rel=(-65.0, -55.0, 65.0, 55.0))

    all_nets = {p.net for c in comps.values() for p in c.pads if p.net}
    return ParsedPcb(
        title="PCB1",
        uuid="pcb_v33",
        board_bbox=(0.0, 0.0, 3800.0, 2800.0),
        board_outline=[(0.0, 0.0), (3800.0, 0.0), (3800.0, 2800.0), (0.0, 2800.0)],
        cutouts=[],
        layers={1: {"layerType": "TOP"}, 2: {"layerType": "BOTTOM"}, 15: {"layerType": "SIGNAL"}, 16: {"layerType": "SIGNAL"}},
        nets=all_nets,
        components=comps,
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )


def _apply_placements(pcb: ParsedPcb, pos: dict[str, tuple[float, float, float, int]]) -> None:
    """Apply `(x, y, angle, layer)` onto `pcb.components` in-place for scorecard checks."""
    for ref, (nx, ny, nang, nlid) in pos.items():
        c = pcb.components[ref]
        dx_m, dy_m = nx - c.x, ny - c.y
        da = math.radians(nang - c.angle)
        cos_a, sin_a = math.cos(da), math.sin(da)
        for p in c.pads:
            rx, ry = p.x - c.x, p.y - c.y
            p.x = nx + rx * cos_a - ry * sin_a
            p.y = ny + rx * sin_a + ry * cos_a
        # Rotate bbox corners accurately
        bx1, by1, bx2, by2 = c.bbox
        corners = [
            (nx + (cx - c.x) * cos_a - (cy - c.y) * sin_a, ny + (cx - c.x) * sin_a + (cy - c.y) * cos_a)
            for cx, cy in ((bx1, by1), (bx2, by1), (bx2, by2), (bx1, by2))
        ]
        c.x, c.y, c.angle, c.layer_id = nx, ny, nang, nlid
        c.bbox = (min(pt[0] for pt in corners), min(pt[1] for pt in corners), max(pt[0] for pt in corners), max(pt[1] for pt in corners))
        _ = (dx_m, dy_m)


def test_v330_modern_asymmetric_connector_outward_angles() -> None:
    """Asymmetric SMD connectors must always rotate so cable/card mating openings face strictly outward."""
    pcb = _build_synthetic_modern_soc_pcb()
    assert _edge_connector_angle(pcb.components["CN1"], "WEST") == 270.0
    assert _edge_connector_angle(pcb.components["CN3"], "NORTH") == 180.0
    assert _edge_connector_angle(pcb.components["CN4"], "SOUTH") == 0.0
    assert _edge_connector_angle(pcb.components["CN6"], "SOUTH") == 0.0
    assert _edge_connector_angle(pcb.components["CN5"], "NORTH") == 0.0


def test_v330_modern_soc_architecture_discovery_no_cluster_leak() -> None:
    """USB-UART bridge must never absorb unrelated connectors (`CN4`/`CN7`) or switches (`SW1`/`SW2`), and Mic != Codec."""
    pcb = _build_synthetic_modern_soc_pcb()
    arch = discover_pcb_architecture(pcb)
    assert arch["is_industrial"] is False
    assert arch["main_mcu"] == "U1"
    assert len(arch["usb_clusters"]) == 2
    for ucl in arch["usb_clusters"]:
        assert "CN4" not in ucl["members"]
        assert "CN7" not in ucl["members"]
        assert "SW1" not in ucl["members"]
        assert "SW2" not in ucl["members"]
        assert len(ucl["cc_res"]) == 2
    assert arch["rf_coproc"] is not None and arch["rf_coproc"]["ic"] == "U2" and arch["rf_coproc"]["ant_conn"] == "CN5"
    assert arch["sd_cluster"] is not None and arch["sd_cluster"]["slot"] == "CN3"
    assert arch["mipi_cluster"] is not None and arch["mipi_cluster"]["fpc"] == "CN4" and arch["mipi_cluster"]["ldo"] == "U7"
    assert arch["audio_cluster"] is not None
    assert arch["audio_cluster"]["codec"] == "U8"
    assert arch["audio_cluster"]["amp"] == "U9"
    assert arch["audio_cluster"]["mic"] == "U13"
    assert arch["audio_cluster"]["spk_conn"] == "CN6"
    assert arch["hmi_cluster"] is not None
    assert arch["hmi_cluster"]["gpio_hdr"] == "CN7"
    assert set(arch["hmi_cluster"]["switches"]) == {"SW1", "SW2", "SW3"}
    assert len(arch["buck_stages"]) == 2


def test_v330_modern_soc_carbon_layout_zero_overlap_and_anchored_rerun() -> None:
    """Modern bare-chip 6-zone layout achieves 100 CARBON with 0 overlap even when re-run with auto-plan anchors."""
    pcb = _build_synthetic_modern_soc_pcb()
    est_w, est_h = estimate_compact_board_size_mil(pcb)
    assert 2200.0 <= est_w <= 4200.0
    assert 1600.0 <= est_h <= 3200.0
    bbox = (0.0, 0.0, 3800.0, 2800.0)
    plan = synthesize_carbon_board_plan(pcb, target_bbox=bbox)
    anchored = {a["ref"]: (float(a["x"]), float(a["y"]), float(a["angle"]), 1) for a in plan["anchors"]}
    assert "U1" in anchored and "U3" in anchored and "CN1" in anchored and "CN4" in anchored and "CN7" in anchored

    # Re-run with pre-anchored MCU & connectors (regression test for Zone F anchored-MCU decap/flash placement!)
    sol = solve_carbon_hierarchical_layout(pcb, bbox, anchored=anchored)
    assert sol["applicable"] is True
    assert sol["mode"] == "modern_soc_carbon"
    _apply_placements(pcb, sol["placements"])
    from agent_eda_flow.eprj3_parser import PcbRegion, points_bbox
    from agent_eda_flow.pcb_metrics import synthesize_emc_keepouts_and_slots

    exp_regs, _ = synthesize_emc_keepouts_and_slots(pcb)
    pcb.regions = [
        PcbRegion(f"reg_{i}", r.layer_id, list(r.prohibit_types), points_bbox(r.polygon), list(r.polygon), r.name)
        for i, r in enumerate(exp_regs)
    ]

    sc = score_pcb_layout(pcb)
    assert sc["score"] == 100
    assert sc["grade"] == "CARBON"
    assert sc["hard_blocked"] is False
    assert sc["overlaps"] == 0
    assert sc["offboard"] == 0
    assert sc["docked_connectors"] == sc["external_connectors"] == 7
    assert sc["findings"] == []

    # Verify tight physical subsystem distances (mm)
    def d_mm(a: str, b: str) -> float:
        return math.hypot(pcb.components[a].x - pcb.components[b].x, pcb.components[a].y - pcb.components[b].y) * 0.0254

    assert d_mm("CN1", "U10") <= 12.0
    assert d_mm("CN2", "U11") <= 12.0
    assert d_mm("U2", "CN5") <= 16.0
    assert d_mm("U8", "U9") <= 16.0
    assert d_mm("U8", "U13") <= 16.0
    assert d_mm("U5", "L1") <= 10.0
    assert d_mm("U6", "L2") <= 10.0
    assert d_mm("U1", "U3") <= 18.0


def test_v330_score_pcb_layout_catches_backward_connectors_and_split_islands() -> None:
    """Layout scorecard must flag backward connectors (`L_CONN_BACKWARD`) and split ESD/Audio (`L_SPLIT_ISLAND`)."""
    pcb = _build_synthetic_modern_soc_pcb()
    sol = solve_carbon_hierarchical_layout(pcb, pcb.board_bbox)
    _apply_placements(pcb, sol["placements"])

    # Corrupt CN1 to point downward (0 deg instead of 270 deg) and drag ESD/Amp far away
    c1 = pcb.components["CN1"]
    _apply_placements(pcb, {"CN1": (c1.x, c1.y, 0.0, 1)})
    _apply_placements(pcb, {"U10": (3400.0, 2400.0, 0.0, 1), "U9": (400.0, 2400.0, 0.0, 1)})

    sc = score_pcb_layout(pcb)
    codes = {f["code"] for f in sc["findings"]}
    assert "L_CONN_BACKWARD" in codes
    assert "L_SPLIT_ISLAND" in codes
    assert sc["score"] < 92
    assert sc["grade"] != "CARBON"


def test_v321_sync_buck_en_pulldown_and_power_side_led_pair(tmp_path: Path) -> None:
    """v3.2.1 schematic polish: sync-buck EN pull-down + 0R sense tap & power-side LED indicator pair build cleanly."""
    spec = {
        "board_name": "V321_Polish_Check",
        "preset": "carbon-a3",
        "sheets": ["01_电源树"],
        "parts": [
            {"id": "U6", "sheet": 1, "block": "1.2V核心电源", "mpn": "SY8089AAAC", "value": "SY8089", "footprint": "SOT-23-5", "lcsc": "C78988", "pins": {"1": "EN_DCDC", "2": "GND", "3": "SW_HP", "4": "VBUS_5V", "5": "FB_HP"}},
            {"id": "L2", "sheet": 1, "block": "1.2V核心电源", "mpn": "ASPI-4020HI-1R0M", "value": "1uH", "footprint": "IND-SMD_L4.0-W4.0", "lcsc": "C408335", "pins": {"1": "SW_HP", "2": "VDD_HP"}},
            {"id": "C8", "sheet": 1, "block": "1.2V核心电源", "mpn": "CL10A106KP8NNNC", "value": "10uF", "footprint": "0603", "pins": {"1": "VBUS_5V", "2": "GND"}},
            {"id": "C9", "sheet": 1, "block": "1.2V核心电源", "mpn": "CL10A106KP8NNNC", "value": "10uF", "footprint": "0603", "pins": {"1": "VDD_HP", "2": "GND"}},
            {"id": "R6", "sheet": 1, "block": "1.2V核心电源", "mpn": "0603WAF1003T5E", "value": "100kΩ", "footprint": "0603", "pins": {"1": "VDD_HP", "2": "FB_HP"}},
            {"id": "R7", "sheet": 1, "block": "1.2V核心电源", "mpn": "0603WAF1003T5E", "value": "100kΩ", "footprint": "0603", "pins": {"1": "FB_HP", "2": "GND"}},
            {"id": "R20", "sheet": 1, "block": "1.2V核心电源", "mpn": "0603WAF1003T5E", "value": "100kΩ", "footprint": "0603", "pins": {"1": "EN_DCDC", "2": "GND"}},
            {"id": "R8", "sheet": 1, "block": "1.2V核心电源", "mpn": "0603WAF0000T5E", "value": "0Ω", "footprint": "0603", "pins": {"1": "VDD_HP", "2": "VDD_HP_SENSE"}},
            {"id": "LED2", "sheet": 1, "block": "电源状态灯", "mpn": "KT-0603R", "value": "RED", "footprint": "0603", "lcsc": "C2286", "pins": {"1": "LED2_K", "2": "VBUS_5V"}},
            {"id": "R40", "sheet": 1, "block": "电源状态灯", "mpn": "0603WAF1001T5E", "value": "1kΩ", "footprint": "0603", "pins": {"1": "LED2_K", "2": "GND"}},
            {"id": "R41", "sheet": 1, "block": "电源测试口", "mpn": "0603WAF1002T5E", "value": "10kΩ", "footprint": "0603", "pins": {"1": "EN_DCDC", "2": "VBUS_5V"}},
            {"id": "R42", "sheet": 1, "block": "电源测试口", "mpn": "0603WAF1002T5E", "value": "10kΩ", "footprint": "0603", "pins": {"1": "VDD_HP_SENSE", "2": "GND"}},
        ],
    }
    res = build_schematic_from_spec(spec, tmp_path / "v321_out", use_client_lib=False)
    assert res["ok"] is True, res
    assert res["summary"]["lint_score"] == 100
    assert res["summary"]["erc_errors"] == 0
    assert res["canvas_audit"]["passed"] is True
