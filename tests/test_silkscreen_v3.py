"""Unit tests for v3 silkscreen attribution lock (Rule #7), pad-corridor kiss (Rule #8), and Gate S4.7."""
from __future__ import annotations

from agent_eda_flow.eprj3_parser import ParsedPcb, PcbComponent, PcbPad, PcbSilkText
from agent_eda_flow.pcb_placer import solve_pcb_silkscreen
from agent_eda_flow.signoff_engine import audit_silkscreen_quality, run_production_signoff


def _make_vertical_0603(des: str, cx: float, cy: float) -> PcbComponent:
    return PcbComponent(
        comp_id=f"c_{des}",
        designator=des,
        layer_id=1,
        x=cx,
        y=cy,
        angle=90.0,
        footprint_name="C0603",
        value="100nF",
        bbox=(cx - 33.0, cy - 59.7, cx + 33.0, cy + 59.7),
        pads=[
            PcbPad(num="1", elem_id=f"{des}_p1", net="VCC", layer_id=1, x=cx, y=cy - 27.6, width=35.4, height=31.5),
            PcbPad(num="2", elem_id=f"{des}_p2", net="GND", layer_id=1, x=cx, y=cy + 27.6, width=35.4, height=31.5),
        ],
    )


def _make_pcb(bbox: tuple[float, float, float, float], comps: dict[str, PcbComponent], silks: list[PcbSilkText] | None = None) -> ParsedPcb:
    x0, y0, x1, y1 = bbox
    return ParsedPcb(
        title="test_silk_v3",
        uuid="pcb_test_silk_v3",
        board_bbox=bbox,
        board_outline=[(x0, y0), (x1, y0), (x1, y1), (x0, y1)],
        cutouts=[],
        layers={1: {"name": "TopLayer"}, 2: {"name": "BottomLayer"}, 3: {"name": "TopSilkLayer"}, 4: {"name": "BottomSilkLayer"}},
        nets={"VCC", "GND"},
        components=comps,
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=silks or [],
    )


def test_silk_attribution_prevents_riding_neighbor_and_gate_s47_catches_it() -> None:
    """Reproduces the real C72/C71 bug: C72 must NOT drift onto C71's head, and Gate S4.7 must catch it if it does."""
    c72 = _make_vertical_0603("C72", 3860.0, 4335.0)
    c71 = _make_vertical_0603("C71", 3936.0, 4335.0)
    c50 = _make_vertical_0603("C50", 3860.0, 4475.0)
    c55 = _make_vertical_0603("C55", 3936.0, 4475.0)

    pcb = _make_pcb(
        (3600.0, 4100.0, 4200.0, 4700.0),
        {"C72": c72, "C71": c71, "C50": c50, "C55": c55},
        [
            # Deliberately misattributed C72 sitting directly over C71!
            PcbSilkText(text_id="t1", layer_id=3, x=3936.0, y=4405.0, text="C72", font_size=24.0, angle=0.0, mirror=False),
            PcbSilkText(text_id="t2", layer_id=3, x=3985.0, y=4335.0, text="C71", font_size=24.0, angle=90.0, mirror=False),
            PcbSilkText(text_id="t3", layer_id=3, x=3860.0, y=4550.0, text="C50", font_size=24.0, angle=0.0, mirror=False),
            PcbSilkText(text_id="t4", layer_id=3, x=3936.0, y=4550.0, text="C55", font_size=24.0, angle=0.0, mirror=False),
        ],
    )

    rep = audit_silkscreen_quality(pcb)
    mis = rep["silk_misattributed"]
    assert any(m["designator"] == "C72" and m["riding_on"] == "C71" for m in mis), f"Expected C72->C71 misattribution, got {mis}"

    signoff = run_production_signoff(pcb)
    assert signoff["silkscreen_metrics"]["misattributed"] >= 1
    assert any(f["gate"] == "S4_SILK_MISATTRIBUTED" and f["item"] == "C72" for f in signoff["findings"])

    solved = solve_pcb_silkscreen(pcb, style="smt-outside")
    sx72, sy72, ang72, _ = solved["C72"]
    assert abs(sx72 - c72.x) < abs(sx72 - c71.x), f"C72 silk ({sx72},{sy72}) drifted closer to C71!"


def test_pad_corridor_yellow_arc_kiss_aligns_tight_row() -> None:
    """Reproduces C110/R165/C116 tight vertical corridor: solver finds clean upright slots without pad overlap."""
    c110 = _make_vertical_0603("C110", 894.0, 1405.0)
    r165 = _make_vertical_0603("R165", 970.0, 1405.0)
    c116 = _make_vertical_0603("C116", 1045.0, 1405.0)
    pcb = _make_pcb((600.0, 1100.0, 1300.0, 1700.0), {"C110": c110, "R165": r165, "C116": c116})
    solved = solve_pcb_silkscreen(pcb, style="smt-outside")
    for des, comp in pcb.components.items():
        sx, sy, ang, mir = solved[des]
        assert ang in (0.0, 90.0)
        assert not mir
        assert abs(sx - comp.x) <= 25.0
