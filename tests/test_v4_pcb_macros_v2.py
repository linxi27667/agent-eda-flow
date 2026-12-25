"""Regression tests for v4 PCB macro rail regexes, crystal sandwich clearance & safe inspector."""

from __future__ import annotations

from agent_eda_flow.eprj3_parser import ParsedPcb, PcbComponent, PcbPad
from agent_eda_flow.pcb_inspector import inspect_pcb_spatial
from agent_eda_flow.pcb_macros import _GLOBAL_POWER_RE
from agent_eda_flow.pcb_placer import solve_an2867_crystal_sandwich


def _pad(num: str, net: str, x: float, y: float, w: float = 28.0, h: float = 28.0) -> PcbPad:
    return PcbPad(num=num, elem_id=f"e{num}", net=net, layer_id=1, x=x, y=y, width=w, height=h)


def _comp(des: str, x: float, y: float, pads: list[PcbPad], *, bbox: tuple[float, float, float, float], mpn: str = "", value: str = "") -> PcbComponent:
    return PcbComponent(
        comp_id=f"c_{des}",
        designator=des,
        layer_id=1,
        x=x,
        y=y,
        angle=0.0,
        footprint_name="FP",
        mpn=mpn,
        value=value,
        pads=pads,
        bbox=bbox,
    )


def _bbox_overlap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
    return a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1]


def test_global_power_regex_matches_plus_prefixed_rails() -> None:
    for rail in ("+3V3", "+5V", "+1V8", "+1V2", "+12V", "+24V", "+3.3V", "+3V3_RF", "VDD_HP_1V2", "GND"):
        assert _GLOBAL_POWER_RE.match(rail), f"Expected power rail match for {rail!r}"
    for sig in ("USB_DP", "SDIO_CLK", "P4_IO1", "C6_ANT", "XTAL_P"):
        assert not _GLOBAL_POWER_RE.match(sig), f"Unexpected power rail match for {sig!r}"


def test_crystal_sandwich_with_series_resistor_zero_overlap() -> None:
    # Build minimal MCU + X2 + C28/C29 + series damping resistor R15
    u = _comp(
        "U1", 1000.0, 1000.0,
        [_pad("1", "XTAL_P", 1100.0, 1020.0), _pad("2", "XTAL_N", 1100.0, 980.0)],
        bbox=(900.0, 900.0, 1100.0, 1100.0),
        mpn="ESP32-C6FH4",
    )
    xtal = _comp(
        "X2", 1300.0, 1000.0,
        [
            _pad("1", "XTAL_X", 1255.0, 965.0, 40.0, 40.0),
            _pad("2", "GND", 1345.0, 965.0, 40.0, 40.0),
            _pad("3", "XTAL_N", 1345.0, 1035.0, 40.0, 40.0),
            _pad("4", "GND", 1255.0, 1035.0, 40.0, 40.0),
        ],
        bbox=(1230.0, 945.0, 1370.0, 1055.0),
        value="40MHz",
    )
    c28 = _comp(
        "C28", 1200.0, 930.0,
        [_pad("1", "XTAL_X", 1170.0, 930.0), _pad("2", "GND", 1230.0, 930.0)],
        bbox=(1155.0, 910.0, 1245.0, 950.0),
        value="18pF",
    )
    c29 = _comp(
        "C29", 1200.0, 1070.0,
        [_pad("1", "XTAL_N", 1170.0, 1070.0), _pad("2", "GND", 1230.0, 1070.0)],
        bbox=(1155.0, 1050.0, 1245.0, 1090.0),
        value="18pF",
    )
    r15 = _comp(
        "R15", 1160.0, 1020.0,
        [_pad("1", "XTAL_P", 1130.0, 1020.0), _pad("2", "XTAL_X", 1190.0, 1020.0)],
        bbox=(1115.0, 1000.0, 1205.0, 1040.0),
        value="1k",
    )
    pcb = ParsedPcb(
        title="PCB1",
        uuid="u1",
        board_bbox=(0.0, 0.0, 3000.0, 2000.0),
        board_outline=[(0.0, 0.0), (3000.0, 0.0), (3000.0, 2000.0), (0.0, 2000.0)],
        cutouts=[],
        layers={1: {"name": "Top"}, 2: {"name": "Bottom"}, 15: {"name": "Inner1"}, 16: {"name": "Inner2"}},
        nets={"XTAL_P", "XTAL_X", "XTAL_N", "GND"},
        components={"U1": u, "X2": xtal, "C28": c28, "C29": c29, "R15": r15},
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    cluster = {
        "parent_ic": "U1",
        "xtal": "X2",
        "net_a": "XTAL_X",
        "net_b": "XTAL_N",
        "ic_net_a": "XTAL_P",
        "ic_net_b": "XTAL_N",
        "cap_a": "C28",
        "cap_b": "C29",
        "series_parts": ["R15"],
    }
    placed = solve_an2867_crystal_sandwich(pcb, cluster, (1000.0, 1000.0, 0.0, 1), (50.0, 50.0, 2950.0, 1950.0))
    assert {"X2", "C28", "C29", "R15"}.issubset(placed.keys())

    # Check placed component bboxes do not overlap pairwise
    def moved_bbox(des: str) -> tuple[float, float, float, float]:
        nx, ny, nang, _ly = placed[des]
        c = pcb.components[des]
        hw = (c.bbox[2] - c.bbox[0]) * 0.5
        hh = (c.bbox[3] - c.bbox[1]) * 0.5
        if abs((nang % 180.0) - 90.0) < 15.0:
            hw, hh = hh, hw
        return (nx - hw, ny - hh, nx + hw, ny + hh)

    refs = ["X2", "C28", "C29", "R15"]
    for i, r1 in enumerate(refs):
        for r2 in refs[i + 1 :]:
            assert not _bbox_overlap(moved_bbox(r1), moved_bbox(r2)), f"Overlap between {r1} {moved_bbox(r1)} and {r2} {moved_bbox(r2)}"


def test_pcb_inspector_minimal_board_no_seam_crossing_keyerror() -> None:
    d1 = _comp("D1", 500.0, 500.0, [_pad("1", "USB_DP", 480.0, 500.0), _pad("2", "GND", 520.0, 500.0)], bbox=(450.0, 450.0, 550.0, 550.0))
    pcb = ParsedPcb(
        title="PCB1",
        uuid="u2",
        board_bbox=(0.0, 0.0, 1000.0, 1000.0),
        board_outline=[(0.0, 0.0), (1000.0, 0.0), (1000.0, 1000.0), (0.0, 1000.0)],
        cutouts=[],
        layers={1: {"name": "Top"}, 2: {"name": "Bottom"}},
        nets={"USB_DP", "GND"},
        components={"D1": d1},
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    sum_view = inspect_pcb_spatial(pcb, view="summary")
    assert sum_view["power_plane_split_opportunity"]["seam_crossing_count"] == 0
    pwr_view = inspect_pcb_spatial(pcb, view="power")
    assert pwr_view["suggested_split_power_plan"]["seam_crossing_count"] == 0
