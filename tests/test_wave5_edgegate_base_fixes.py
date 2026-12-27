"""Wave 5 regression tests covering real 4-layer industrial PCB & schematic base fixes:

1. `sch_ruler.py`: `ic_fanout` `rail_dirs` priority (downward GND flag escaping upward) and `pcb` passthrough.
2. `pcb_audit.py`: shared-rail isolated domain merge vs independent islands, bridge-pad track-launch clip,
   isolated ground center-EPAD exemption, large-inductor SMPS output cap exemption, and `USB_VBUS` P15 exclusion.
3. `signoff_engine.py`: industrial power/ground reference-plane recognition, isolated-domain return-via pairing,
   and `PcbSilkText.origin`-aware bounding boxes (`LEFT_BOTTOM` vs `CENTER_MIDDLE`).
4. `eprj3_parser.py` + `pcb_writer.py` + `manual_design.py`: `draw-pcb` silkscreen `origin="CENTER_MIDDLE"`
   default & explicit override round-trip verification.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbPour,
    PcbSilkText,
    PcbTrack,
    PcbVia,
    load_project_docs,
    parse_pcb_from_docs,
)
from agent_eda_flow.manual_design import draw_pcb
from agent_eda_flow.pcb_audit import audit_pcb_geometry, detect_isolated_domains
from agent_eda_flow.sch_ruler import compose_schematic_design
from agent_eda_flow.signoff_engine import audit_silkscreen_quality, run_production_signoff

REPO_ROOT = Path(__file__).resolve().parent.parent
NODE = pytest.mark.skipif(shutil.which("node") is None, reason="node required")


# ---------------------------------------------------------------------------
# 1. sch_ruler: rail_dirs priority + optional pcb passthrough
# ---------------------------------------------------------------------------


def test_sch_ruler_rail_dirs_up_and_pcb_passthrough() -> None:
    spec = {
        "name": "Wave5RulerTest",
        "sheets": 1,
        "sheetNames": ["01_USB"],
        "powers": {"GND": "down", "3V3_SYS": "up"},
        "parts": [
            {
                "id": "U4",
                "name": "USBLC6-2SC6",
                "symbol": {
                    "name": "USBLC6",
                    "designator": "U?",
                    "pins": [
                        {"num": "1", "name": "IO1", "side": "R"},
                        {"num": "2", "name": "GND", "side": "R"},
                        {"num": "3", "name": "IO2", "side": "R"},
                    ],
                },
                "pins": {"1": "USB_DP", "2": "GND", "3": "USB_DN"},
            },
            {
                "id": "U3",
                "name": "MCU",
                "symbol": {
                    "name": "MCU",
                    "designator": "U?",
                    "pins": [
                        {"num": "1", "name": "DP", "side": "L"},
                        {"num": "2", "name": "DN", "side": "L"},
                    ],
                },
                "pins": {"1": "USB_DP", "2": "USB_DN"},
            },
        ],
        "pcb": {"board": {"width": 3543, "height": 2559, "layers": 4}, "mode": "placed-only"},
        "blocks": [
            {
                "id": "b1",
                "sheet": 1,
                "title": "01_ESD",
                "box": [100, 200, 480, 700],
                "items": [
                    {
                        "type": "ic_fanout",
                        "ref": "U4",
                        "rail_dirs": {"GND": "up"},
                    }
                ],
            },
            {
                "id": "b2",
                "sheet": 1,
                "title": "02_MCU",
                "box": [520, 200, 900, 700],
                "items": [
                    {
                        "type": "ic_fanout",
                        "ref": "U3",
                    }
                ],
            },
        ],
    }
    design, _diag = compose_schematic_design(spec)
    # 1) pcb section forwarded verbatim
    assert design["pcb"] == {"board": {"width": 3543, "height": 2559, "layers": 4}, "mode": "placed-only"}
    # 2) U4.2 GND flag placed ABOVE U4's body (y > pin y) instead of colliding below USB_DN
    gnd_flags = [f for f in design["sch"]["flags"] if f["net"] == "GND"]
    assert len(gnd_flags) == 1
    u4_y = design["sch"]["place"]["U4"][1]
    assert gnd_flags[0]["at"][1] > u4_y, f"Expected GND flag above U4 ({u4_y}), got {gnd_flags[0]}"


# ---------------------------------------------------------------------------
# 2. pcb_audit: shared isolated domain merge, bridge pad launch clip, EPAD & P14/P15
# ---------------------------------------------------------------------------


def _make_shared_iso_board(*, u8_track_toward_barrier: bool = False) -> ParsedPcb:
    layers = {1: {}, 2: {}, 15: {}, 16: {}}
    comps = {
        # Bridge DC-DC isolator U8 (B0505S SIP-4, 100 mil pitch: Pin2=5V0_SYS@370, Pin3=GND_ISO@470)
        "U8": PcbComponent(
            "u8",
            "U8",
            1,
            420.0,
            500.0,
            0.0,
            mpn="B0505S-1WR3",
            pads=[
                PcbPad("1", "u8_1", "GND", 12, 270.0, 500.0, 62.0, 62.0, 35.0),
                PcbPad("2", "u8_2", "5V0_SYS", 12, 370.0, 500.0, 62.0, 62.0, 35.0),
                PcbPad("3", "u8_3", "GND_ISO", 12, 470.0, 500.0, 62.0, 62.0, 35.0),
                PcbPad("4", "u8_4", "5V_ISO", 12, 570.0, 500.0, 62.0, 62.0, 35.0),
            ],
            bbox=(230.0, 460.0, 610.0, 540.0),
        ),
        # Pure-isolated RS-485 transceiver sharing 5V_ISO/GND_ISO with RS485_*_ISO
        "U7": PcbComponent(
            "u7",
            "U7",
            1,
            800.0,
            600.0,
            0.0,
            mpn="THVD1410",
            footprint_name="SOIC-8-EP",
            pads=[
                PcbPad("1", "u7_1", "RS485_TX_ISO", 1, 760.0, 620.0, 40.0, 20.0),
                PcbPad("5", "u7_5", "GND_ISO", 1, 840.0, 580.0, 40.0, 20.0),
                PcbPad("6", "u7_6", "RS485_A", 1, 840.0, 620.0, 40.0, 20.0),
                PcbPad("8", "u7_8", "5V_ISO", 1, 840.0, 660.0, 40.0, 20.0),
            ],
            bbox=(740.0, 560.0, 860.0, 680.0),
        ),
        # Pure-isolated CAN transceiver (VSON-8-EP) with GND_ISO center EPAD
        "U10": PcbComponent(
            "u10",
            "U10",
            1,
            800.0,
            300.0,
            0.0,
            mpn="TCAN1044",
            footprint_name="VSON-8-EP",
            pads=[
                PcbPad("1", "u10_1", "CAN_TX_ISO", 1, 743.0, 320.0, 31.5, 13.8),
                PcbPad("3", "u10_3", "5V_ISO", 1, 743.0, 280.0, 31.5, 13.8),
                PcbPad("7", "u10_7", "CANH", 1, 857.0, 300.0, 31.5, 13.8),
                PcbPad("9", "u10_9", "GND_ISO", 1, 800.0, 300.0, 55.0, 82.0),
            ],
            bbox=(720.0, 250.0, 880.0, 350.0),
        ),
        # Large 10x10mm Buck inductor L1 + nearby 5V0_SYS output bulk cap C5 (edge gap ~54 mil)
        "L1": PcbComponent(
            "l1",
            "L1",
            1,
            150.0,
            800.0,
            0.0,
            pads=[
                PcbPad("1", "l1_1", "SW_5V", 1, 80.0, 800.0, 120.0, 140.0),
                PcbPad("2", "l1_2", "5V0_SYS", 1, 220.0, 800.0, 120.0, 140.0),
            ],
            bbox=(20.0, 730.0, 280.0, 870.0),
        ),
        "C5": PcbComponent(
            "c5",
            "C5",
            1,
            220.0,
            620.0,
            0.0,
            pads=[
                PcbPad("1", "c5_1", "5V0_SYS", 1, 220.0, 660.0, 60.0, 44.0),
                PcbPad("2", "c5_2", "GND", 1, 220.0, 580.0, 60.0, 44.0),
            ],
            bbox=(190.0, 558.0, 250.0, 682.0),
        ),
    }

    if u8_track_toward_barrier:
        # Bad track: launches rightward TOWARD U8.3 (470, 500)!
        u8_trk = PcbTrack("t_u8", "5V0_SYS", 2, 370.0, 500.0, 420.0, 500.0, 20.0)
    else:
        # Clean track: launches strictly LEFT away from U8.3 (470, 500)
        u8_trk = PcbTrack("t_u8", "5V0_SYS", 2, 370.0, 500.0, 310.0, 500.0, 20.0)

    tracks = [
        u8_trk,
        # USB_VBUS DC 90-deg corner (must NOT trigger P15 high-speed right-angle warning!)
        PcbTrack("t_vbus1", "USB_VBUS", 1, 100.0, 200.0, 180.0, 200.0, 12.0),
        PcbTrack("t_vbus2", "USB_VBUS", 1, 180.0, 200.0, 180.0, 280.0, 12.0),
        # Isolated signal on L4 over L3 5V_ISO plane
        PcbTrack("t_iso_sig", "RS485_TX_ISO", 2, 650.0, 620.0, 760.0, 620.0, 8.0),
    ]
    vias = [
        PcbVia("v_gnd_pri", "GND", 220.0, 540.0, 12.1, 24.2),
        PcbVia("v_u10_ep", "GND_ISO", 800.0, 300.0, 12.1, 24.2),  # center EPAD thermal via on GND_ISO
        PcbVia("v_iso_tx", "RS485_TX_ISO", 650.0, 620.0, 12.1, 24.2),
        PcbVia("v_iso_ret", "GND_ISO", 690.0, 620.0, 12.1, 24.2),  # companion GND_ISO return via (40 mil away)
        PcbVia("v_5v_iso", "5V_ISO", 620.0, 500.0, 12.1, 24.2),
    ]
    pours = [
        PcbPour(
            "p_l2_gnd",
            "GND",
            15,
            "POUR_L2_GND",
            (20.0, 20.0, 310.0, 980.0),
            polygon=[(20.0, 20.0), (310.0, 20.0), (310.0, 980.0), (20.0, 980.0)],
        ),
        PcbPour(
            "p_l2_giso",
            "GND_ISO",
            15,
            "POUR_L2_GND_ISO",
            (520.0, 20.0, 980.0, 980.0),
            polygon=[(520.0, 20.0), (980.0, 20.0), (980.0, 980.0), (520.0, 980.0)],
        ),
        PcbPour(
            "p_l3_5viso",
            "5V_ISO",
            16,
            "POUR_L3_5V_ISO",
            (520.0, 20.0, 980.0, 980.0),
            polygon=[(520.0, 20.0), (980.0, 20.0), (980.0, 980.0), (520.0, 980.0)],
        ),
    ]
    return ParsedPcb(
        title="Wave5IsoBoard",
        uuid="w5iso",
        board_bbox=(0.0, 0.0, 1000.0, 1000.0),
        board_outline=[(0.0, 0.0), (1000.0, 0.0), (1000.0, 1000.0), (0.0, 1000.0)],
        cutouts=[],
        layers=layers,
        nets={
            "GND", "5V0_SYS", "SW_5V", "USB_VBUS",
            "GND_ISO", "5V_ISO", "RS485_TX_ISO", "RS485_A", "CAN_TX_ISO", "CANH",
        },
        components=comps,
        tracks=tracks,
        vias=vias,
        regions=[],
        pours=pours,
        poured_count=3,
        silk_texts=[],
    )


def test_shared_iso_domain_merge_bridge_clip_epad_and_signoff() -> None:
    pcb_ok = _make_shared_iso_board(u8_track_toward_barrier=False)
    doms = detect_isolated_domains(pcb_ok)
    assert set(doms.keys()) == {"ISO"}
    assert {"5V_ISO", "GND_ISO", "RS485_TX_ISO", "RS485_A", "CAN_TX_ISO", "CANH"} <= doms["ISO"]

    rep_ok = audit_pcb_geometry(pcb_ok)
    iso = rep_ok["summary"]["isolation_audit"]
    assert iso["domain_via_leaks"] == 0
    assert iso["primary_to_isolated_min_mil"]["ISO"] >= 85.0
    assert not any(f["gate"] == "P1_ISOLATION_CLEARANCE" for f in rep_ok["findings"])
    assert not any(f["gate"] == "P1_DOMAIN_VIA_LEAK" for f in rep_ok["findings"])
    assert not any(f["gate"] == "P4_SMALL_SMD_VIA_IN_PAD" and f["item"] == "U10.9" for f in rep_ok["findings"])
    assert not any(f["gate"] == "P14_DECAP_TOO_FAR" and f["item"].startswith("C5") for f in rep_ok["findings"])
    assert not any(f["gate"] == "P15_HS_RIGHT_ANGLE_CORNER" and "USB_VBUS" in f["item"] for f in rep_ok["findings"])

    # Negative check: track exiting U8.2 TOWARD U8.3 MUST still be caught as P1_ISOLATION_CLEARANCE!
    pcb_bad = _make_shared_iso_board(u8_track_toward_barrier=True)
    rep_bad = audit_pcb_geometry(pcb_bad)
    assert any(f["gate"] == "P1_ISOLATION_CLEARANCE" for f in rep_bad["findings"])

    # Signoff: L3 5V_ISO recognized as valid ref plane (0 S6_REF_PLANE_VOID),
    # USB_VBUS not treated as high-speed, and RS485_TX_ISO pairs with GND_ISO return via (0 S5)!
    so = run_production_signoff(pcb_ok)
    assert so["summary"]["ref_plane_void_warnings"] == 0
    assert so["summary"]["hs_vias_missing_return"] == 0


# ---------------------------------------------------------------------------
# 3. signoff_engine: PcbSilkText.origin-aware bounding box (LEFT_BOTTOM vs CENTER_MIDDLE)
# ---------------------------------------------------------------------------


def test_silkscreen_audit_respects_left_bottom_vs_center_middle_origin() -> None:
    def _pcb_with_silk(origin: str, sx: float, sy: float) -> ParsedPcb:
        r1 = PcbComponent(
            "r1",
            "R1",
            1,
            200.0,
            200.0,
            0.0,
            pads=[
                PcbPad("1", "r1_1", "N1", 1, 200.0, 175.0, 32.0, 30.0),
                PcbPad("2", "r1_2", "N2", 1, 200.0, 225.0, 32.0, 30.0),
            ],
            bbox=(184.0, 160.0, 216.0, 240.0),
        )
        return ParsedPcb(
            title="SilkOrigin",
            uuid="so",
            board_bbox=(0.0, 0.0, 500.0, 500.0),
            board_outline=[(0.0, 0.0), (500.0, 0.0), (500.0, 500.0), (0.0, 500.0)],
            cutouts=[],
            layers={1: {}, 2: {}},
            nets={"N1", "N2"},
            components={"R1": r1},
            tracks=[],
            vias=[],
            regions=[],
            pours=[],
            poured_count=0,
            silk_texts=[PcbSilkText("t1", 3, sx, sy, "R1", 38.0, 0.0, False, origin=origin)],
        )

    # Placed at (200, 138):
    # - With CENTER_MIDDLE: y in [121.85..154.15], pad1 bottom is 160 -> gap 5.85 mil >= 4.0 -> CLEAN!
    # - With LEFT_BOTTOM: y grows UPWARD [138..170.3] -> overlaps pad1 (160..190) -> MUST CATCH!
    rep_center = audit_silkscreen_quality(_pcb_with_silk("CENTER_MIDDLE", 200.0, 138.0))
    assert rep_center["silk_over_pad"] == []

    rep_lb = audit_silkscreen_quality(_pcb_with_silk("LEFT_BOTTOM", 200.0, 138.0))
    assert len(rep_lb["silk_over_pad"]) == 1 and rep_lb["silk_over_pad"][0]["designator"] == "R1"


# ---------------------------------------------------------------------------
# 4. draw-pcb silkscreen origin="CENTER_MIDDLE" default & explicit override
# ---------------------------------------------------------------------------


@NODE
def test_draw_pcb_silk_sets_center_middle_origin_and_parses_back(tmp_path: Path) -> None:
    from agent_eda_flow.eprj3_bridge import run_eprj3_script

    design = REPO_ROOT / "examples" / "manual-link" / "design.json"
    seed = tmp_path / "seed"
    r_build = run_eprj3_script("build", ["--design", str(design), "--dir", str(seed), "--force"])
    assert r_build.get("ok") is True, r_build

    out_default = tmp_path / "out_default"
    res = draw_pcb(seed, {"placements": {"R1": {"silk": {"x": 150.0, "y": 240.0, "font_size": 34.0}}}}, out_default)
    assert res["updated_silkscreens"][0]["origin"] == "CENTER_MIDDLE"
    parsed = parse_pcb_from_docs(load_project_docs(out_default))
    r1_silk = next(s for s in parsed.silk_texts if s.text == "R1")
    assert r1_silk.origin == "CENTER_MIDDLE"
    assert r1_silk.x == 150.0 and r1_silk.y == 240.0

    # Explicit origin override works too and rejects invalid values
    out_lb = tmp_path / "out_lb"
    res2 = draw_pcb(
        seed,
        {"placements": {"R1": {"silk": {"x": 150.0, "y": 240.0, "origin": "LEFT_BOTTOM"}}}},
        out_lb,
    )
    assert res2["updated_silkscreens"][0]["origin"] == "LEFT_BOTTOM"
    parsed2 = parse_pcb_from_docs(load_project_docs(out_lb))
    assert next(s for s in parsed2.silk_texts if s.text == "R1").origin == "LEFT_BOTTOM"

    with pytest.raises(ValueError, match="origin"):
        draw_pcb(seed, {"placements": {"R1": {"silk": {"x": 150.0, "y": 240.0, "origin": "BOGUS"}}}}, tmp_path / "bad")
