"""Regression tests for v4 PCB macro rail regexes, crystal sandwich clearance & safe inspector."""

from __future__ import annotations

from agent_eda_flow.eprj3_parser import ParsedPcb, PcbComponent, PcbPad
from agent_eda_flow.pcb_inspector import inspect_pcb_spatial
from agent_eda_flow.pcb_macros import _GLOBAL_POWER_RE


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
