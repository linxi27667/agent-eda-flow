"""Regression tests for `agent-eda-flow` v0.9.0 cross-tier human-seeded & dumb-model-proof workflow compiler."""

from __future__ import annotations

from pathlib import Path

from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
)
from agent_eda_flow.pcb_metrics import synthesize_emc_keepouts_and_slots
from agent_eda_flow.workflow_compiler import (
    discover_isomorphic_channels,
    discover_symmetric_port_swaps,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
CASE2_FIXED = REPO_ROOT / "examples" / "case2-4layer-mcu-emc-audit" / "fixed_board"
CASE3_REV_B = REPO_ROOT / "examples" / "case3-industrial-io-spice-handoff" / "rev_b"


def _make_synthetic_4layer_industrial_pcb() -> tuple[ParsedPcb, dict]:
    """Synthetic 4-layer board containing 4x Opto channels, X1 crystal, L1 Buck inductor, RLY1/RLY2 220VAC relays & crossed NFC balun."""
    comps: dict[str, PcbComponent] = {}

    # 4 isomorphic optocoupler channels (U6..U9 + R1..R4 + C1..C4)
    enet_comps = []
    enet_nets: dict[str, list[dict[str, str]]] = {"GND": [], "VDD3V3": []}
    for i in range(4):
        u_ref = f"U{6 + i}"
        r_ref = f"R{10 + i}"
        c_ref = f"C{10 + i}"
        x_base = 800.0 + i * 220.0
        comps[u_ref] = PcbComponent(
            comp_id=f"id_{u_ref}",
            designator=u_ref,
            layer_id=1,
            x=x_base,
            y=900.0,
            angle=0.0,
            footprint_name="SOP-4",
            mpn="EL357N",
            pads=[
                PcbPad("1", "e1", f"IN_LED_{i}", 1, x_base - 35.0, 810.0, 24.0, 40.0),
                PcbPad("2", "e2", "GND", 1, x_base + 35.0, 810.0, 24.0, 40.0),
                PcbPad("3", "e3", "GND", 1, x_base + 35.0, 990.0, 24.0, 40.0),
                PcbPad("4", "e4", f"MCU_DI_{i}", 1, x_base - 35.0, 990.0, 24.0, 40.0),
            ],
            bbox=(x_base - 85.0, 780.0, x_base + 85.0, 1020.0),
        )
        comps[r_ref] = PcbComponent(
            comp_id=f"id_{r_ref}",
            designator=r_ref,
            layer_id=1,
            x=x_base - 35.0,
            y=700.0,
            angle=90.0,
            footprint_name="R1206",
            mpn="5.1k",
            pads=[
                PcbPad("1", "e1", f"EXT_SW_{i}", 1, x_base - 35.0, 665.0, 35.0, 32.0),
                PcbPad("2", "e2", f"IN_LED_{i}", 1, x_base - 35.0, 735.0, 35.0, 32.0),
            ],
            bbox=(x_base - 65.0, 640.0, x_base - 5.0, 760.0),
        )
        comps[c_ref] = PcbComponent(
            comp_id=f"id_{c_ref}",
            designator=c_ref,
            layer_id=1,
            x=x_base - 35.0,
            y=1090.0,
            angle=0.0,
            footprint_name="C0603",
            mpn="680pF",
            pads=[
                PcbPad("1", "e1", f"MCU_DI_{i}", 1, x_base - 62.0, 1090.0, 30.0, 32.0),
                PcbPad("2", "e2", "GND", 1, x_base - 8.0, 1090.0, 30.0, 32.0),
            ],
            bbox=(x_base - 82.0, 1065.0, x_base + 12.0, 1115.0),
        )
        enet_comps.extend([
            {"designator": u_ref, "mpn": "EL357N", "footprint": "SOP-4"},
            {"designator": r_ref, "mpn": "5.1k", "footprint": "R1206"},
            {"designator": c_ref, "mpn": "680pF", "footprint": "C0603"},
        ])
        enet_nets[f"IN_LED_{i}"] = [{"ref": u_ref, "pin": "1"}, {"ref": r_ref, "pin": "2"}]
        enet_nets[f"EXT_SW_{i}"] = [{"ref": r_ref, "pin": "1"}]
        enet_nets[f"MCU_DI_{i}"] = [{"ref": u_ref, "pin": "4"}, {"ref": c_ref, "pin": "1"}]
        enet_nets["GND"].extend([{"ref": u_ref, "pin": "2"}, {"ref": u_ref, "pin": "3"}, {"ref": c_ref, "pin": "2"}])

    # X1 Crystal (ST AN2867) & L1 Buck Inductor (TI SLVA477)
    comps["X1"] = PcbComponent(
        comp_id="id_X1",
        designator="X1",
        layer_id=1,
        x=2000.0,
        y=2000.0,
        angle=0.0,
        footprint_name="SMD3225-4P",
        mpn="8MHz",
        pads=[
            PcbPad("1", "e1", "MCU_HSE_IN", 1, 1960.0, 1965.0, 45.0, 45.0),
            PcbPad("3", "e3", "MCU_HSE_OUT", 1, 2040.0, 2035.0, 45.0, 45.0),
        ],
        bbox=(1930.0, 1935.0, 2070.0, 2065.0),
    )
    comps["L1"] = PcbComponent(
        comp_id="id_L1",
        designator="L1",
        layer_id=1,
        x=1200.0,
        y=3000.0,
        angle=0.0,
        footprint_name="IND-SMD_6x6",
        mpn="FXL0630-8R2-M",
        pads=[
            PcbPad("1", "e1", "BUCK_SW", 1, 1080.0, 3000.0, 90.0, 140.0),
            PcbPad("2", "e2", "VCC5V", 1, 1320.0, 3000.0, 90.0, 140.0),
        ],
        bbox=(1030.0, 2870.0, 1370.0, 3130.0),
    )

    # RLY1 & RLY2 with 410 mil LV-to-HV gap + crossed dry-contact terminal CN9!
    for r_i, ry in enumerate((1800.0, 1200.0), start=1):
        r_ref = f"RLY{r_i}"
        cn_ref = f"CN{8 + r_i}"
        comps[r_ref] = PcbComponent(
            comp_id=f"id_{r_ref}",
            designator=r_ref,
            layer_id=1,
            x=3400.0,
            y=ry,
            angle=0.0,
            footprint_name="RELAY-HF32FV",
            mpn="HF32FV",
            pads=[
                PcbPad("1", "e1", "VCC5V", 1, 3100.0, ry - 120.0, 80.0, 80.0),
                PcbPad("2", "e2", f"RELAY{r_i}_COIL_N", 1, 3100.0, ry + 120.0, 80.0, 80.0),
                PcbPad("3", "e3", f"AC220V_COM_{r_i}", 1, 3620.0, ry - 120.0, 80.0, 80.0),
                PcbPad("4", "e4", f"AC220V_NO_{r_i}", 1, 3700.0, ry + 120.0, 80.0, 80.0),
            ],
            bbox=(3040.0, ry - 190.0, 3760.0, ry + 190.0),
        )
        # Intentionally cross RLY1 -> CN9 dry-contact pins (COM bottom->top, NO top->bottom)!
        y_com = ry + 100.0 if r_i == 1 else ry - 100.0
        y_no = ry - 100.0 if r_i == 1 else ry + 100.0
        comps[cn_ref] = PcbComponent(
            comp_id=f"id_{cn_ref}",
            designator=cn_ref,
            layer_id=1,
            x=4050.0,
            y=ry,
            angle=270.0,
            footprint_name="2EDGK-5.08-2P",
            mpn="2EDGK-2P",
            pads=[
                PcbPad("1", "e1", f"AC220V_COM_{r_i}", 12, 4050.0, y_com, 90.0, 90.0, 45.0),
                PcbPad("2", "e2", f"AC220V_NO_{r_i}", 12, 4050.0, y_no, 90.0, 90.0, 45.0),
            ],
            bbox=(3900.0, ry - 220.0, 4180.0, ry + 220.0),
        )

    pcb = ParsedPcb(
        title="SynthIndustrial4L",
        uuid="pcb_synth_v090",
        board_bbox=(0.0, 0.0, 4300.0, 3500.0),
        board_outline=[(0.0, 0.0), (4300.0, 0.0), (4300.0, 3500.0), (0.0, 3500.0)],
        cutouts=[],
        layers={1: {"name": "TopLayer"}, 2: {"name": "BottomLayer"}, 15: {"name": "Inner1"}, 16: {"name": "Inner2"}},
        nets=set(enet_nets.keys()) | {"MCU_HSE_IN", "MCU_HSE_OUT", "BUCK_SW", "VCC5V", "AC220V_COM_1", "AC220V_NO_1", "AC220V_COM_2", "AC220V_NO_2"},
        components=comps,
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    return pcb, {"components": enet_comps, "nets": enet_nets}


def test_isomorphic_channel_discovery_and_symmetric_port_untangling():
    pcb, enet = _make_synthetic_4layer_industrial_pcb()
    groups = discover_isomorphic_channels(enet, pcb, min_channels=3)
    assert len(groups) == 1
    g0 = groups[0]
    assert g0["channel_count"] == 4
    assert g0["parts_per_channel"] == 3
    anchors = [ch["anchor"] for ch in g0["channels"]]
    assert anchors == ["U6", "U7", "U8", "U9"]

    swaps = discover_symmetric_port_swaps(pcb)
    assert any(s["kind"] == "SYMMETRIC_DRY_CONTACT_SWAP" and s["component"] == "RLY1" for s in swaps)


def test_4layer_keepouts_preserve_solid_l2_gnd_and_generate_belly_and_hv_slots():
    pcb, _ = _make_synthetic_4layer_industrial_pcb()
    regions, slots = synthesize_emc_keepouts_and_slots(pcb)

    # 1. Crystal X1 and Buck inductor L1 must NEVER have any keepout on Layer 15 (L2_GND)!
    l15_names = [r.name for r in regions if r.layer_id == 15]
    assert not any("XTAL" in n or "BUCK" in n for n in l15_names)

    # 2. Crystal X1 has L1 no-pour + L3 (16) & L4 (2) track/pour keepouts
    assert any(r.name == "XTAL_AN2867_L1_X1" and r.layer_id == 1 and "TRACK" not in r.prohibit_types for r in regions)
    assert any(r.name == "XTAL_AN2867_L3_X1" and r.layer_id == 16 and "TRACK" in r.prohibit_types for r in regions)
    assert any(r.name == "XTAL_AN2867_L4_X1" and r.layer_id == 2 and "TRACK" in r.prohibit_types for r in regions)

    # 3. Buck L1 central belly no-wires slot is strictly inset between L1's two pads (no pad self-lock!)
    belly_l1 = next(r for r in regions if r.name == "BUCK_SLVA477_BELLY_L1_L1")
    xs = [pt[0] for pt in belly_l1.polygon]
    assert min(xs) > 1080.0 + 45.0 + 10.0  # clears left pad right edge (1125)
    assert max(xs) < 1320.0 - 45.0 - 10.0  # clears right pad left edge (1275)

    # 4. 220VAC Relays generated 4-layer primary-to-secondary barrier + physical milled air-isolation slot(s)!
    assert any(r.name == "HV_RELAY_BARRIER_L15" and "TRACK" in r.prohibit_types for r in regions)
    assert len(slots) >= 1
