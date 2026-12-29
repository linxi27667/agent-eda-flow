"""v5.4 Schematic Zero-Crossing, Clean Spacing & Module Decoupling regression tests.

Covers all 5 defect classes plus negative fault-injection verification for the
permanent `G_SCH11_WIRE_THROUGH_SYMBOL` and `G_SCH12_BOX_BORDER_CLIP` audit gates:
  1. Dual-GND Y-cap (`ETH2_CHS_GND <-> GND`) & dual-power bridge: horizontal, >=25 mil
     outward pin-axis stubs, zero body stabs, zero wire-through-body.
  2. Multi-rail PMIC LDO bank (`>=4` distinct positive rails per edge): compact parallel
     horizontal ports with zero wire crossings and title cleanly below top dashed border.
  3. Series AC-coupling caps + ESD5304D + diagonally-pinned USBLC6: connected-component
     module decoupling, >=40 mil box gutter, local ESD GND, zero wire-through-port.
  4. PHY power sub-unit + inductor + long-MPN decoupling bank: zero blank/orphaned power
     flags, IC `Designator`/`Name`/`POWER` labels outside red IC rect, zero border clips.
  5. Breathable multi-block Bento gutter & full-text bottom/top margins (`GND`/titles).
  6. Negative fault-injection tests proving `G_SCH11_WIRE_THROUGH_SYMBOL`,
     `G_SCH12_BOX_BORDER_CLIP`, and `wire_crossings_count` catch regressions deterministically.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from agent_eda_flow import sch_builder
from agent_eda_flow.eprj3_parser import load_project_docs
from agent_eda_flow.sch_engine import audit_schematic_canvas, parse_schematics_from_docs


def _find_sch_page_path(proj_dir: Path) -> Path:
    pages = sorted((proj_dir / "sch").rglob("*.esch2"))
    assert pages, f"No .esch2 sheets found under {proj_dir}"
    return pages[0]


def test_v54_dual_gnd_ycap_and_dual_pwr_bridge_horizontal_no_body_stab(tmp_path: Path) -> None:
    spec: dict[str, Any] = {
        "board_name": "v54_dual_gnd_ycap",
        "preset": "carbon-a3",
        "sheets": ["01_Isolation_And_Bridge"],
        "parts": [
            {
                "id": "C186",
                "sheet": 1,
                "block": "ETH2壳体隔离电容",
                "value": "1nF/2kV",
                "mpn": "C1206C102KGRAC",
                "footprint": "1206",
                "pins": {"1": "ETH2_CHS_GND", "2": "GND"},
            },
            {
                "id": "L1",
                "sheet": 1,
                "block": "模拟电源磁珠桥",
                "value": "600R@100MHz",
                "mpn": "BLM18PG601SN1D",
                "footprint": "0603",
                "pins": {"1": "VCC_3V3", "2": "AVDD_3V3"},
            },
            {
                "id": "C1",
                "sheet": 1,
                "block": "模拟电源磁珠桥",
                "value": "100nF",
                "mpn": "CL05B104KO5NNNC",
                "footprint": "0402",
                "pins": {"1": "AVDD_3V3", "2": "GND"},
            },
            {
                "id": "C2",
                "sheet": 1,
                "block": "模拟电源磁珠桥",
                "value": "100nF",
                "mpn": "CL05B104KO5NNNC",
                "footprint": "0402",
                "pins": {"1": "VCC_3V3", "2": "GND"},
            },
        ],
    }

    out_dir = tmp_path / "proj_ycap"
    res = sch_builder.build_schematic_from_spec(spec, out_dir, use_client_lib=False, auto_hydrate=False)
    assert res["structural_ok"] is True, res
    assert res["eprj3_validate_ok"] is True, res
    assert res["eprj3_erc_ok"] is True, res

    audit = audit_schematic_canvas(out_dir, strict_opc=True, strict_visual=True, require_offsheet_panel=False)
    s = audit["summary"]
    assert s["total_flag_collisions"] == 0, audit["errors"]
    assert s["total_wire_through_symbol_hits"] == 0, audit["errors"]
    assert s["total_box_border_clips"] == 0, audit["errors"]
    assert s["wire_crossings_count"] == 0, audit["errors"]

    sheets = parse_schematics_from_docs(load_project_docs(out_dir))
    c186 = next(c for sh in sheets for c in sh.components if c.designator == "C186")
    assert int(round(c186.rotation)) % 180 == 0, f"Dual-GND Y-cap C186 must be horizontal, got rot={c186.rotation}"
    # Every GND flag near C186 must be cleanly outside C186's body (>=25 mil from center horizontally)
    sh0 = next(sh for sh in sheets if any(c.designator == "C186" for c in sh.components))
    ycap_flags = [f for f in sh0.components if f.kind == "power" and f.value in {"ETH2_CHS_GND", "GND"} and abs(f.y - c186.y) < 90.0]
    assert len(ycap_flags) >= 2
    for fl in ycap_flags:
        assert abs(fl.x - c186.x) >= 35.0, f"Flag {fl.value} stabbed too close to C186 body: {fl} vs {c186}"


def test_v54_multi_rail_pmic_ldo_zero_crossing_compact_fanout(tmp_path: Path) -> None:
    u5_pins = {
        "1": "VCCIO_SD_S0",
        "2": "VCC_1V8_S0",
        "3": "AVCC_1V8_S0",
        "4": "VDD_0V75_S3",
        "5": "VDD_0V85_S0",
        "6": "AVDD_0V85_DDR",
        "7": "AVDD_1V2_S0",
        "8": "VCC_3V3_S0",
        "9": "VCC_2V0_PLDO_S3",
        "10": "AVDD_1V2_CAM",
        "11": "VCC_1V8_S3",
        "12": "AVDD_0V75_S0",
        "13": "VCC_3V3_S3",
        "14": "GND",
    }
    u5_pdefs = {
        "1": "PLDO1",
        "2": "PLDO2",
        "3": "PLDO3",
        "4": "NLDO1",
        "5": "NLDO2",
        "6": "NLDO3",
        "7": "NLDO4",
        "8": "PLDO4",
        "9": "PLDO5",
        "10": "PLDO6",
        "11": "NLDO5",
        "12": "NLDO6",
        "13": "VCC_LDO",
        "14": "GND",
    }
    spec: dict[str, Any] = {
        "board_name": "v54_pmic_ldo_zero_crossing",
        "preset": "carbon-a3",
        "sheets": ["01_PMIC_LDO"],
        "parts": [
            {
                "id": "U5",
                "sheet": 1,
                "block": "RK806_1_LDO轨",
                "value": "RK806-1",
                "mpn": "RK806-1",
                "footprint": {
                    "name": "QFN-68",
                    "designator": "U",
                    "pads": [[i, i * 20.0, 0.0, 10.0, 18.0] for i in range(1, 15)],
                    "outline": [0, -30, 300, 30],
                },
                "pin_defs": u5_pdefs,
                "pins": u5_pins,
            },
            # Give every rail a decoupling cap in another block so ERC sees >=2 pins per net
            *[
                {
                    "id": f"C{i}",
                    "sheet": 1,
                    "block": "LDO输出退耦",
                    "value": "1uF",
                    "mpn": "CL05A105KA5NQNC",
                    "footprint": "0402",
                    "pins": {"1": rail, "2": "GND"},
                }
                for i, rail in enumerate(sorted({v for v in u5_pins.values() if v != "GND"}), start=1)
            ],
        ],
    }

    out_dir = tmp_path / "proj_ldo"
    res = sch_builder.build_schematic_from_spec(spec, out_dir, use_client_lib=False, auto_hydrate=False)
    assert res["structural_ok"] is True, res
    assert res["eprj3_validate_ok"] is True, res
    assert res["eprj3_erc_ok"] is True, res

    audit = audit_schematic_canvas(out_dir, strict_opc=True, strict_visual=True, require_offsheet_panel=False)
    s = audit["summary"]
    assert s["total_flag_collisions"] == 0, audit["errors"]
    assert s["total_wire_through_symbol_hits"] == 0, audit["errors"]
    assert s["total_box_border_clips"] == 0, audit["errors"]
    assert s["wire_crossings_count"] == 0, audit["errors"]

    sheets = parse_schematics_from_docs(load_project_docs(out_dir))
    sh = next(s_it for s_it in sheets if any(t.text == "RK806_1_LDO轨" for t in s_it.texts))
    title = next(t for t in sh.texts if t.text == "RK806_1_LDO轨")
    # Enclosing dashed Bento box must have purple title strictly BELOW top dashed line
    enclosing = min(
        [r for r in sh.rects if r.x2 - r.x1 > 120 and r.y2 - r.y1 > 80 and r.x1 <= title.x <= r.x2 and r.y1 <= title.y <= r.y2 + 5],
        key=lambda r: (r.x2 - r.x1) * (r.y2 - r.y1),
    )
    assert title.y <= enclosing.y2 - 14.0, f"Block title overlaps top dashed line: title.y={title.y}, box.y2={enclosing.y2}"
    assert (enclosing.x2 - enclosing.x1) <= 950.0, f"LDO block bloated excessively wide: {enclosing.x2 - enclosing.x1}"


def test_v54_series_ac_caps_and_esd5304d_decoupled_zero_wire_through_port(tmp_path: Path) -> None:
    spec: dict[str, Any] = {
        "board_name": "v54_usb3_esd_decoupled",
        "preset": "carbon-a3",
        "sheets": ["01_USB3_ESD"],
        "parts": [
            # Channel 1: C190/C191 + D12 (ESD5304D)
            {"id": "C190", "sheet": 1, "block": "OTG_AC耦合与ESD", "value": "100nF", "mpn": "CL05B104KO5NNNC", "footprint": "0402", "pins": {"1": "TYPEC0_TX1_P", "2": "J11_TX1_P"}},
            {"id": "C191", "sheet": 1, "block": "OTG_AC耦合与ESD", "value": "100nF", "mpn": "CL05B104KO5NNNC", "footprint": "0402", "pins": {"1": "TYPEC0_TX1_N", "2": "J11_TX1_N"}},
            {
                "id": "D12",
                "sheet": 1,
                "block": "OTG_AC耦合与ESD",
                "value": "ESD5304D",
                "mpn": "ESD5304D-10/TR",
                "footprint": {
                    "name": "DFN-10",
                    "designator": "D",
                    "pads": [[i, i * 20.0, 0.0, 10.0, 18.0] for i in range(1, 11)],
                    "outline": [0, -30, 220, 30],
                },
                "pin_defs": {
                    "1": "IO1", "2": "IO2", "3": "GND", "4": "IO3", "5": "IO4",
                    "6": "NC1", "7": "NC2", "8": "GND2", "9": "NC3", "10": "NC4",
                },
                "pins": {"1": "J11_TX1_P", "2": "J11_TX1_N", "3": "GND", "4": "TYPEC0_RX1_P", "5": "TYPEC0_RX1_N", "6": "NC", "7": "NC", "8": "GND", "9": "NC", "10": "NC"},
            },
            # Channel 2: C192/C193 + D13 (ESD5304D)
            {"id": "C192", "sheet": 1, "block": "OTG_AC耦合与ESD", "value": "100nF", "mpn": "CL05B104KO5NNNC", "footprint": "0402", "pins": {"1": "TYPEC0_TX2_P", "2": "J11_TX2_P"}},
            {"id": "C193", "sheet": 1, "block": "OTG_AC耦合与ESD", "value": "100nF", "mpn": "CL05B104KO5NNNC", "footprint": "0402", "pins": {"1": "TYPEC0_TX2_N", "2": "J11_TX2_N"}},
            {
                "id": "D13",
                "sheet": 1,
                "block": "OTG_AC耦合与ESD",
                "value": "ESD5304D",
                "mpn": "ESD5304D-10/TR",
                "footprint": {
                    "name": "DFN-10",
                    "designator": "D",
                    "pads": [[i, i * 20.0, 0.0, 10.0, 18.0] for i in range(1, 11)],
                    "outline": [0, -30, 220, 30],
                },
                "pin_defs": {
                    "1": "IO1", "2": "IO2", "3": "GND", "4": "IO3", "5": "IO4",
                    "6": "NC1", "7": "NC2", "8": "GND2", "9": "NC3", "10": "NC4",
                },
                "pins": {"1": "J11_TX2_P", "2": "J11_TX2_N", "3": "GND", "4": "TYPEC0_RX2_P", "5": "TYPEC0_RX2_N", "6": "NC", "7": "NC", "8": "GND", "9": "NC", "10": "NC"},
            },
            # Channel 3: Diagonally-pinned USBLC6-2SC6 (D11)
            {
                "id": "D11",
                "sheet": 1,
                "block": "OTG_AC耦合与ESD",
                "value": "USBLC6-2SC6",
                "mpn": "USBLC6-2SC6",
                "footprint": {
                    "name": "SOT-23-6",
                    "designator": "D",
                    "pads": [[i, i * 20.0, 0.0, 10.0, 18.0] for i in range(1, 7)],
                    "outline": [0, -30, 140, 30],
                },
                "pin_defs": {
                    "1": "IO1", "2": "GND", "3": "IO2",
                    "4": "IO2_B", "5": "VBUS", "6": "IO1_B",
                },
                "pins": {"1": "TYPEC0_DP", "2": "GND", "3": "TYPEC0_DM", "4": "TYPEC0_DM", "5": "VBUS_TYPEC0", "6": "TYPEC0_DP"},
            },
            # Sink connector block so every USB signal has >=2 pins for ERC
            {
                "id": "J11",
                "sheet": 1,
                "block": "USB3接口座",
                "value": "USB3_HDR_16P",
                "mpn": "USB3_HDR_16P",
                "footprint": {"name": "HDR_16P", "designator": "J", "pads": [[i, i * 20.0, 0.0, 12.0, 18.0] for i in range(1, 17)], "outline": [0, -30, 340, 30]},
                "pin_defs": {str(i): f"P{i}" for i in range(1, 17)},
                "pins": {
                    "1": "J11_TX1_P",
                    "2": "J11_TX1_N",
                    "3": "J11_TX2_P",
                    "4": "J11_TX2_N",
                    "5": "TYPEC0_RX1_P",
                    "6": "TYPEC0_RX1_N",
                    "7": "TYPEC0_RX2_P",
                    "8": "TYPEC0_RX2_N",
                    "9": "TYPEC0_TX1_P",
                    "10": "TYPEC0_TX1_N",
                    "11": "TYPEC0_TX2_P",
                    "12": "TYPEC0_TX2_N",
                    "13": "TYPEC0_DP",
                    "14": "TYPEC0_DM",
                    "15": "VBUS_TYPEC0",
                    "16": "GND",
                },
            },
        ],
    }

    out_dir = tmp_path / "proj_esd"
    res = sch_builder.build_schematic_from_spec(spec, out_dir, use_client_lib=False, auto_hydrate=False)
    assert res["structural_ok"] is True, res
    assert res["eprj3_validate_ok"] is True, res
    assert res["eprj3_erc_ok"] is True, res

    audit = audit_schematic_canvas(out_dir, strict_opc=True, strict_visual=True, require_offsheet_panel=False)
    s = audit["summary"]
    assert s["total_flag_collisions"] == 0, audit["errors"]
    assert s["total_wire_through_symbol_hits"] == 0, audit["errors"]
    assert s["total_box_border_clips"] == 0, audit["errors"]
    assert s["total_pin_zone_wire_crossings"] == 0, audit["errors"]
    assert s["wire_crossings_count"] == 0, f"Expected 0 crossings in decoupled ESD+AC-cap sheet, got {s}"

    # Verify OTG_AC耦合与ESD decoupled into 3 independent sub-blocks (+ J11 = >=4 dashed boxes total)
    sheets = parse_schematics_from_docs(load_project_docs(out_dir))
    dashed_boxes = [r for sh in sheets for r in sh.rects if r.x2 - r.x1 > 100 and r.y2 - r.y1 > 80 and r.x2 < sh.width]
    assert len(dashed_boxes) >= 4, f"Expected >=4 decoupled dashed boxes, got {len(dashed_boxes)}"


def test_v54_phy_power_unit_no_blank_flag_clean_ic_header_and_no_border_clip(tmp_path: Path) -> None:
    spec: dict[str, Any] = {
        "board_name": "v54_phy_1v0_clean",
        "preset": "carbon-a3",
        "sheets": ["01_PHY_1V0"],
        "schematic_units": {
            "U16": [
                {"id": "IO", "name": "RTL8211_IO", "sheet": 1, "block": "PHY_IO", "pins": ["1", "2", "4", "5", "6", "7"]},
                {"id": "P1", "name": "RTL8211_1V0", "sheet": 1, "block": "RTL8211_1V0供电", "pins": ["3", "8", "21", "38", "30"], "power": True},
            ]
        },
        "parts": [
            {
                "id": "U16",
                "sheet": 1,
                "block": "PHY_IO",
                "value": "PHY1G_TEST11",
                "mpn": "PHY1G_TEST11",
                "footprint": {"name": "QFN-11", "designator": "U", "pads": [[i, i * 20.0, 0.0, 10.0, 18.0] for i in [1, 2, 3, 4, 5, 6, 7, 8, 21, 30, 38]], "outline": [-40, -40, 40, 40]},
                "pin_defs": {
                    "1": "MDI0_P", "2": "MDI0_N", "3": "AVDD10", "4": "MDI1_P", "5": "MDI1_N", "6": "XTAL1", "7": "XTAL2",
                    "8": "DVDD10", "21": "DVDD10_2", "30": "REG_OUT", "38": "AVDD10_2",
                },
                "pins": {
                    "1": "MDI0_P", "2": "MDI0_N", "3": "VDD_1V0_PHY1", "4": "MDI1_P", "5": "MDI1_N", "6": "ETH1_XTAL1", "7": "ETH1_XTAL2",
                    "8": "VDD_1V0_PHY1", "21": "VDD_1V0_PHY1", "30": "PHY1_REG_OUT", "38": "VDD_1V0_PHY1",
                },
            },
            {"id": "L18", "sheet": 1, "block": "RTL8211_1V0供电", "value": "2.2uH", "mpn": "SWPA3015S2R2MT", "footprint": "0603", "pins": {"1": "PHY1_REG_OUT", "2": "VDD_1V0_PHY1"}},
            {"id": "C162", "sheet": 1, "block": "RTL8211_1V0供电", "value": "10uF/10V", "mpn": "CL05A106MQ5NUNC", "footprint": "0402", "pins": {"1": "VDD_1V0_PHY1", "2": "GND"}},
            {"id": "C163", "sheet": 1, "block": "RTL8211_1V0供电", "value": "100nF/16V", "mpn": "CL05B104KO5NNNC", "footprint": "0402", "pins": {"1": "VDD_1V0_PHY1", "2": "GND"}},
            {"id": "C164", "sheet": 1, "block": "RTL8211_1V0供电", "value": "100nF/16V", "mpn": "CL05B104KO5NNNC", "footprint": "0402", "pins": {"1": "VDD_1V0_PHY1", "2": "GND"}},
            # Peer connector + crystal so IO nets have >=2 pins for ERC
            {"id": "J1", "sheet": 1, "block": "RJ45接口", "value": "RJ45_5P", "mpn": "RJ45_5P", "footprint": {"name": "RJ45_5P", "designator": "J", "pads": [[i, i * 20.0, 0.0, 12.0, 18.0] for i in range(1, 6)], "outline": [0, -25, 120, 25]}, "pin_defs": {"1": "TXP", "2": "TXN", "3": "RXP", "4": "RXN", "5": "GND"}, "pins": {"1": "MDI0_P", "2": "MDI0_N", "3": "MDI1_P", "4": "MDI1_N", "5": "GND"}},
            {"id": "X3", "sheet": 1, "block": "ETH1_25MHz晶振X3", "value": "25MHz", "mpn": "X322525MOB4SI", "footprint": {"name": "SMD-3225-4P", "designator": "X", "pads": [[1, -20, -15, 14, 14], [2, 20, -15, 14, 14], [3, 20, 15, 14, 14], [4, -20, 15, 14, 14]], "outline": [-32, -25, 32, 25]}, "pin_defs": {"1": "X1", "2": "GND", "3": "X2", "4": "GND"}, "pins": {"1": "ETH1_XTAL1", "2": "GND", "3": "ETH1_XTAL2", "4": "GND"}},
            {"id": "C167", "sheet": 1, "block": "ETH1_25MHz晶振X3", "value": "18pF/50V", "mpn": "CL05C180JB5NNNC", "footprint": "0402", "pins": {"1": "ETH1_XTAL1", "2": "GND"}},
            {"id": "C168", "sheet": 1, "block": "ETH1_25MHz晶振X3", "value": "18pF/50V", "mpn": "CL05C180JB5NNNC", "footprint": "0402", "pins": {"1": "ETH1_XTAL2", "2": "GND"}},
        ],
    }

    out_dir = tmp_path / "proj_phy1v0"
    res = sch_builder.build_schematic_from_spec(spec, out_dir, use_client_lib=False, auto_hydrate=False)
    assert res["structural_ok"] is True, res
    assert res["eprj3_validate_ok"] is True, res
    assert res["eprj3_erc_ok"] is True, res

    audit = audit_schematic_canvas(out_dir, strict_opc=True, strict_visual=True, require_offsheet_panel=False)
    s = audit["summary"]
    assert s["total_flag_collisions"] == 0, audit["errors"]
    assert s["total_wire_through_symbol_hits"] == 0, audit["errors"]
    assert s["total_box_border_clips"] == 0, audit["errors"]
    assert s["total_pin_zone_wire_crossings"] == 0, audit["errors"]

    sheets = parse_schematics_from_docs(load_project_docs(out_dir))
    # 1. Every power flag must have its visible Name label tethered cleanly within <= 35 mil (zero blank T-flags!)
    for sh in sheets:
        labels_by_owner: dict[str, list[Any]] = {}
        for lb in sh.attr_labels:
            labels_by_owner.setdefault(lb.owner_id, []).append(lb)
        for comp in sh.components:
            if comp.kind == "power":
                name_lbs = [lb for lb in labels_by_owner.get(comp.comp_id, []) if lb.kind == "attr:Name" and lb.text.strip()]
                assert name_lbs, f"Blank/missing net label on power flag {comp.value} at ({comp.x},{comp.y})"
                d_lbl = math.hypot(name_lbs[0].x - comp.x, name_lbs[0].y - comp.y)
                assert d_lbl <= 35.0, f"Orphaned power flag label {name_lbs[0].text} drifted {d_lbl:.1f} mil from ({comp.x},{comp.y})"
            elif comp.kind == "part" and comp.designator.startswith("U16") and comp.body_bbox is not None:
                bx0, by0, bx1, by1 = comp.body_bbox
                for lb in labels_by_owner.get(comp.comp_id, []):
                    if lb.kind in {"attr:Designator", "attr:Value", "attr:Name"}:
                        # Must not sit squarely inside the red IC rectangle outline
                        inside_x = bx0 + 2.0 < 0.5 * (lb.bbox[0] + lb.bbox[2]) < bx1 - 2.0
                        inside_y = by0 + 1.0 < 0.5 * (lb.bbox[1] + lb.bbox[3]) < by1 - 1.0
                        assert not (inside_x and inside_y), f"IC label {lb.text} overlaps red IC body {comp.body_bbox}"

    # 2. Verify breathable >=40 mil gap between every pair of dashed Bento boxes on the same sheet!
    for sh in sheets:
        boxes = [r for r in sh.rects if r.x2 - r.x1 > 100 and r.y2 - r.y1 > 80 and r.x2 < sh.width]
        for i, a in enumerate(boxes):
            for b in boxes[i + 1 :]:
                dx_gap = max(b.x1 - a.x2, a.x1 - b.x2)
                dy_gap = max(b.y1 - a.y2, a.y1 - b.y2)
                sep = max(dx_gap, dy_gap)
                assert sep >= 39.0, f"Dashed Bento boxes too tight ({sep:.1f} mil < 40): {a} vs {b}"


def test_v54_audit_gates_catch_injected_wire_through_symbol_and_box_border_clip(tmp_path: Path) -> None:
    spec: dict[str, Any] = {
        "board_name": "v54_gate_fault_injection",
        "preset": "carbon-a3",
        "sheets": ["01_Gate_Check"],
        "parts": [
            {"id": "R1", "sheet": 1, "block": "信号测试块", "value": "10k", "mpn": "RC0402FR-0710KL", "footprint": "0402", "pins": {"1": "SIG_A", "2": "SIG_B"}},
            {"id": "R2", "sheet": 1, "block": "信号测试块", "value": "10k", "mpn": "RC0402FR-0710KL", "footprint": "0402", "pins": {"1": "SIG_B", "2": "GND"}},
            {"id": "R3", "sheet": 1, "block": "辅助块", "value": "10k", "mpn": "RC0402FR-0710KL", "footprint": "0402", "pins": {"1": "SIG_A", "2": "GND"}},
        ],
    }
    out_dir = tmp_path / "proj_gate"
    res = sch_builder.build_schematic_from_spec(spec, out_dir, use_client_lib=False, auto_hydrate=False)
    assert res["structural_ok"] is True

    # Baseline clean build must pass G_SCH11 and G_SCH12 with zero hits
    clean = audit_schematic_canvas(out_dir, strict_opc=True, strict_visual=True, require_offsheet_panel=False)
    assert clean["summary"]["total_wire_through_symbol_hits"] == 0, clean["errors"]
    assert clean["summary"]["total_box_border_clips"] == 0, clean["errors"]

    # Inject:
    #   (a) vertical wire slicing right through a PORT chevron (`G_SCH11_WIRE_THROUGH_SYMBOL`),
    #   (b) orthogonal crossing wire pair (`wire_crossings_count`),
    #   (c) purple block title moved onto the top dashed Bento border (`G_SCH12_BOX_BORDER_CLIP`),
    #   (d) GND label moved onto the bottom dashed Bento border (`G_SCH12_BOX_BORDER_CLIP`).
    sheets = parse_schematics_from_docs(load_project_docs(out_dir))
    sh = sheets[0]
    opc = next(c for c in sh.components if c.kind == "opc")
    bento = next(r for r in sh.rects if r.x2 - r.x1 > 100 and r.y2 - r.y1 > 80 and r.x2 < sh.width)
    title_t = next(t for t in sh.texts if bento.x1 <= t.x <= bento.x2 and bento.y1 <= t.y <= bento.y2 + 5)
    gnd_lb = next(lb for lb in sh.attr_labels if lb.text == "GND")

    # Compute exact chevron midpoint X so our injected wire slices directly through the chevron body
    ch_bb = opc.body_bbox or opc.bbox
    ch_x = round(0.5 * (ch_bb[0] + ch_bb[2]), 1)
    ch_y1 = round(ch_bb[1] - 20.0, 1)
    ch_y2 = round(ch_bb[3] + 20.0, 1)

    sch_path = _find_sch_page_path(out_dir)
    lines = sch_path.read_text(encoding="utf-8").splitlines()
    patched: list[str] = []
    for ln in lines:
        if "||" not in ln:
            patched.append(ln)
            continue
        head_s, raw_s = ln.split("||", 1)
        head = json.loads(head_s)
        if head.get("type") == "TEXT" and raw_s.endswith("|"):
            body = json.loads(raw_s[:-1])
            if body.get("value") == title_t.text:
                # Move title right onto top dashed border!
                body["y"] = bento.y2 + 2.0
                ln = f"{head_s}||{json.dumps(body, ensure_ascii=False, separators=(',', ':'))}|"
        elif head.get("type") == "ATTR" and head.get("id") == gnd_lb.record_id and raw_s.endswith("|"):
            body = json.loads(raw_s[:-1])
            # Move GND label directly onto bottom dashed border!
            body["x"] = round(0.5 * (bento.x1 + bento.x2), 1)
            body["y"] = bento.y1 + 1.0
            ln = f"{head_s}||{json.dumps(body, ensure_ascii=False, separators=(',', ':'))}|"
        patched.append(ln)

    # Append injected wire slicing OPC chevron + crossing wire pair in open space
    w_id1 = "einjwireslice01"
    w_id2 = "einjwirecross02"
    patched.append(json.dumps({"type": "WIRE", "ticket": 99901, "id": w_id1}, separators=(",", ":")) + "||" + json.dumps({"zIndex": 500, "yAxisDirection": "up"}, separators=(",", ":")) + "|")
    patched.append(json.dumps({"type": "LINE", "ticket": 99902, "id": "einjline01"}, separators=(",", ":")) + "||" + json.dumps({"startX": ch_x, "startY": ch_y1, "endX": ch_x, "endY": ch_y2, "lineGroup": w_id1}, separators=(",", ":")) + "|")
    patched.append(json.dumps({"type": "WIRE", "ticket": 99903, "id": w_id2}, separators=(",", ":")) + "||" + json.dumps({"zIndex": 501, "yAxisDirection": "up"}, separators=(",", ":")) + "|")
    patched.append(json.dumps({"type": "LINE", "ticket": 99904, "id": "einjline02"}, separators=(",", ":")) + "||" + json.dumps({"startX": ch_x - 30.0, "startY": ch_y1 + 5.0, "endX": ch_x + 30.0, "endY": ch_y1 + 5.0, "lineGroup": w_id2}, separators=(",", ":")) + "|")
    sch_path.write_text("\n".join(patched) + "\n", encoding="utf-8")

    faulted = audit_schematic_canvas(out_dir, strict_opc=True, strict_visual=True, require_offsheet_panel=False)
    fs = faulted["summary"]
    gates_hit = {e["gate"] for e in faulted["errors"]}
    assert "G_SCH11_WIRE_THROUGH_SYMBOL" in gates_hit, f"Expected G_SCH11 to trigger, got {faulted['errors']}"
    assert "G_SCH12_BOX_BORDER_CLIP" in gates_hit, f"Expected G_SCH12 to trigger, got {faulted['errors']}"
    assert fs["total_wire_through_symbol_hits"] >= 1, fs
    assert fs["total_box_border_clips"] >= 2, fs
    assert fs["wire_crossings_count"] >= 1, fs
    assert faulted["delivery_ready"] is False
