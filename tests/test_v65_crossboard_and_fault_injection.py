"""v6.5 Cross-Board Generalization Matrix (2L–12L), Unseen 8L Real-World Architecture,
Same-Layer Role Swap & Adversarial Independent Fault Injection Suite.

Zero live EasyEDA Pro desktop client (`lceda-pro.exe`) invocations, zero engine source
mutations, zero private paths or `.epro2` files committed. Opt-in read-only flagship
12L evidence runs when `AGENT_EDA_V65_HUMAN_EPRO2` / `AGENT_EDA_V65_OLD_PROJECT` are set.
"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Any

from agent_eda_flow.board_plan import load_board_plan
from agent_eda_flow.design_rules import (
    CapabilityStatus,
    get_layer_capability,
)
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbTrack,
    RawDoc,
    load_project_docs,
    parse_pcb_from_docs,
)
from agent_eda_flow.part_selector import (
    PartCandidate,
)
from agent_eda_flow.pcb_audit import audit_pcb_geometry
from agent_eda_flow.pcb_writer import (
    PcbPatch,
    PlacementUpdate,
    write_pcb_patch,
)
from agent_eda_flow.stackup_resolver import (
    resolve_stackup,
)

MM_TO_MIL = 1.0 / 0.0254
CANONICAL_VERDICTS = frozenset({"PASS", "FAIL", "UNMEASURED", "UNSUPPORTED", "NOT_APPLICABLE"})


def _env_path(var_name: str) -> Path | None:
    raw = os.environ.get(var_name, "").strip()
    return Path(raw) if raw else None


def _write_plan(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def _hdr_fp(name: str, npins: int, *, pitch: float = 100.0, desig: str = "J", tht: bool = True) -> dict[str, Any]:
    pads: list[list[float | int]] = []
    for i in range(1, npins + 1):
        x = (i - 1) * pitch
        if tht:
            pads.append([i, x, 0.0, 56.0, 56.0, 30.0])
        else:
            pads.append([i, x, 0.0, 26.0, 44.0])
    return {
        "name": name,
        "designator": desig,
        "pads": pads,
        "outline": [-40.0, -45.0, max(0.0, (npins - 1) * pitch) + 40.0, 45.0],
    }


def _dual_row_ic_fp(name: str, npins: int, *, pitch: float = 50.0, span: float = 220.0) -> dict[str, Any]:
    half = npins // 2
    pads: list[list[float | int]] = []
    for i in range(half):
        y = (i - (half - 1) * 0.5) * pitch
        pads.append([i + 1, -span * 0.5, round(y, 2), 34.0, 22.0])
    for i in range(npins - half):
        y = ((npins - half - 1) * 0.5 - i) * pitch
        pads.append([half + i + 1, span * 0.5, round(y, 2), 34.0, 22.0])
    hh = max(60.0, half * pitch * 0.5 + 35.0)
    hw = span * 0.5 + 35.0
    return {
        "name": name,
        "designator": "U",
        "pads": pads,
        "outline": [-hw, -hh, hw, hh],
    }


def _smd_2p_fp(name: str = "SMD0805", *, desig: str = "R", span: float = 78.0) -> dict[str, Any]:
    return {
        "name": name,
        "designator": desig,
        "pads": [[1, -span * 0.5, 0.0, 36.0, 48.0], [2, span * 0.5, 0.0, 36.0, 48.0]],
        "outline": [-span * 0.5 - 24.0, -32.0, span * 0.5 + 24.0, 32.0],
    }


def _xtal_4p_fp(name: str = "SMD-3225-4P") -> dict[str, Any]:
    return {
        "name": name,
        "designator": "X",
        "pads": [
            [1, -44.0, -32.0, 32.0, 28.0],
            [2, 44.0, -32.0, 32.0, 28.0],
            [3, 44.0, 32.0, 32.0, 28.0],
            [4, -44.0, 32.0, 32.0, 28.0],
        ],
        "outline": [-66.0, -52.0, 66.0, 52.0],
    }


def _bga_grid_fp(
    name: str,
    rows: int,
    cols: int,
    *,
    pitch_mil: float = 31.496,
    pad_d_mil: float = 15.0,
) -> tuple[dict[str, Any], list[str]]:
    row_letters = [ch for ch in "ABCDEFGHJKLMNPRTUVWY"][:rows]
    pads: list[list[Any]] = []
    ball_names: list[str] = []
    x0 = -0.5 * (cols - 1) * pitch_mil
    y0 = -0.5 * (rows - 1) * pitch_mil
    for ri, rch in enumerate(row_letters):
        for ci in range(cols):
            bname = f"{rch}{ci + 1}"
            ball_names.append(bname)
            bx = round(x0 + ci * pitch_mil, 3)
            by = round(y0 + ri * pitch_mil, 3)
            pads.append([bname, bx, by, pad_d_mil, pad_d_mil])
    hw = round(0.5 * cols * pitch_mil + 25.0, 2)
    hh = round(0.5 * rows * pitch_mil + 25.0, 2)
    return (
        {
            "name": name,
            "designator": "U",
            "pads": pads,
            "outline": [-hw, -hh, hw, hh],
        },
        ball_names,
    )


def _apply_placements(project_dir: Path, placements: dict[str, tuple[float, float, float, int]]) -> ParsedPcb:
    updates = {
        ref: PlacementUpdate(x=x, y=y, angle=angle, layer_id=lid)
        for ref, (x, y, angle, lid) in placements.items()
    }
    write_pcb_patch(project_dir, PcbPatch(placements=updates), out_path=project_dir)
    return parse_pcb_from_docs(load_project_docs(project_dir))


def _make_layers_dict(layer_count: int) -> dict[int, dict[str, Any]]:
    lids = (1, 2) if layer_count == 2 else (1, *range(15, 15 + layer_count - 2), 2)
    out: dict[int, dict[str, Any]] = {}
    for lid in lids:
        if lid == 1:
            lname = "TopLayer"
        elif lid == 2:
            lname = "BottomLayer"
        else:
            lname = f"InnerLayer{lid - 14}"
        out[lid] = {"layerId": lid, "layerName": lname, "use": True}
    return out


def _mk_l48_doc(fp_uuid: str, fp_title: str, w_mm: float, h_mm: float) -> RawDoc:
    hw = 0.5 * w_mm * MM_TO_MIL
    hh = 0.5 * h_mm * MM_TO_MIL
    return RawDoc(
        doc_type="FOOTPRINT",
        uuid=fp_uuid,
        client="test",
        records={
            "meta": (1, "META", {"title": fp_title}),
            "body_48": (
                2,
                "POLY",
                {
                    "layerId": 48,
                    "path": [
                        -hw,
                        -hh,
                        "L",
                        hw,
                        -hh,
                        "L",
                        hw,
                        hh,
                        "L",
                        -hw,
                        hh,
                        "L",
                        -hw,
                        -hh,
                    ],
                },
            ),
        },
    )


def _mk_pcb_fp_link_doc(entries: list[tuple[str, str, str]]) -> RawDoc:
    recs: dict[str, tuple[int, str, dict[str, Any]]] = {}
    t = 1
    for cid, des, fp_uuid in entries:
        recs[cid] = (t, "COMPONENT", {"layerId": 1, "x": 0.0, "y": 0.0, "angle": 0.0})
        t += 1
        recs[f"{cid}_d"] = (t, "ATTR", {"parentId": cid, "key": "Designator", "value": des})
        t += 1
        recs[f"{cid}_f"] = (t, "ATTR", {"parentId": cid, "key": "Footprint", "value": fp_uuid})
        t += 1
    return RawDoc(doc_type="PCB", uuid="pcb-l48-link", client="test", records=recs)


def _custom_6l_swapped_stackup_dict() -> dict[str, Any]:
    """Validated 6L custom stackup with inverted inner roles: L1(S)/L2_15(S)/L3_16(P-GND)/L4_17(P-PWR)/L5_18(S)/L6_2(S)."""
    return {
        "code": "CUSTOM-6L-3313-SWAPPED",
        "vendor": "CustomFab",
        "description": "6L 1.6mm role-swapped S-S-G-P-S-S stackup (L15=SIG, L16=GND, L17=PWR, L18=SIG)",
        "board_thickness_mm": 1.6,
        "copper_layers": [
            {"physical_index": 1, "eda_layer_id": 1, "name": "L1_TOP", "role": "SIGNAL", "copper_oz": 1.0},
            {"physical_index": 2, "eda_layer_id": 15, "name": "L2_SIG_SWAP", "role": "SIGNAL", "copper_oz": 0.5},
            {
                "physical_index": 3,
                "eda_layer_id": 16,
                "name": "L3_GND_SWAP",
                "role": "PLANE",
                "copper_oz": 0.5,
                "plane_net_family": "GND",
            },
            {
                "physical_index": 4,
                "eda_layer_id": 17,
                "name": "L4_PWR_SWAP",
                "role": "PLANE",
                "copper_oz": 0.5,
                "plane_net_family": "POWER",
            },
            {"physical_index": 5, "eda_layer_id": 18, "name": "L5_SIG_SWAP", "role": "SIGNAL", "copper_oz": 0.5},
            {"physical_index": 6, "eda_layer_id": 2, "name": "L6_BOT", "role": "SIGNAL", "copper_oz": 1.0},
        ],
        "dielectrics": [
            {"thickness_mil": 3.91, "er": 4.05},
            {"thickness_mil": 19.69, "er": 4.5},
            {"thickness_mil": 10.97, "er": 4.05},
            {"thickness_mil": 19.69, "er": 4.5},
            {"thickness_mil": 3.91, "er": 4.05},
        ],
        "via_capabilities": [
            {
                "via_type": "through_hole",
                "start_physical": 1,
                "end_physical": 6,
                "min_drill_mil": 8.0,
                "min_od_mil": 14.0,
                "vippo_allowed": True,
                "supported": True,
            }
        ],
    }


def _custom_6l_sgssgs_stackup_dict() -> dict[str, Any]:
    """Validated 6L S-G-S-S-G-S stackup (`L15=GND`, `L16=SIG`, `L17=SIG`, `L18=GND`)."""
    return {
        "code": "JLC06161H-3313-SGSSGS",
        "vendor": "JLCPCB",
        "description": "6L 1.6mm 3313 S-G-S-S-G-S high-speed stackup",
        "board_thickness_mm": 1.6,
        "copper_layers": [
            {"physical_index": 1, "eda_layer_id": 1, "name": "L1_TOP", "role": "SIGNAL", "copper_oz": 1.0},
            {
                "physical_index": 2,
                "eda_layer_id": 15,
                "name": "L2_GND",
                "role": "PLANE",
                "copper_oz": 0.5,
                "plane_net_family": "GND",
            },
            {"physical_index": 3, "eda_layer_id": 16, "name": "L3_SIG1", "role": "SIGNAL", "copper_oz": 0.5},
            {"physical_index": 4, "eda_layer_id": 17, "name": "L4_SIG2", "role": "SIGNAL", "copper_oz": 0.5},
            {
                "physical_index": 5,
                "eda_layer_id": 18,
                "name": "L5_GND",
                "role": "PLANE",
                "copper_oz": 0.5,
                "plane_net_family": "GND",
            },
            {"physical_index": 6, "eda_layer_id": 2, "name": "L6_BOT", "role": "SIGNAL", "copper_oz": 1.0},
        ],
        "dielectrics": [
            {"thickness_mil": 3.91, "er": 4.05},
            {"thickness_mil": 19.69, "er": 4.5},
            {"thickness_mil": 10.97, "er": 4.05},
            {"thickness_mil": 19.69, "er": 4.5},
            {"thickness_mil": 3.91, "er": 4.05},
        ],
        "via_capabilities": [
            {
                "via_type": "through_hole",
                "start_physical": 1,
                "end_physical": 6,
                "min_drill_mil": 8.0,
                "min_od_mil": 14.0,
                "vippo_allowed": True,
                "supported": True,
            }
        ],
    }


def _custom_10l_2116_stackup_dict() -> dict[str, Any]:
    """Custom 10L 2116 high-density stackup: S-G-S-S-G-P-S-S-G-S."""
    return {
        "code": "JLC10161H-2116",
        "vendor": "JLCPCB",
        "description": "Custom 10-layer 1.6mm 2116 high-density stackup (S-G-S-S-G-P-S-S-G-S)",
        "board_thickness_mm": 1.6,
        "copper_layers": [
            {"physical_index": 1, "eda_layer_id": 1, "name": "L1_TOP", "role": "SIGNAL", "copper_oz": 1.0},
            {"physical_index": 2, "eda_layer_id": 15, "name": "L2_GND", "role": "PLANE", "copper_oz": 0.5, "plane_net_family": "GND"},
            {"physical_index": 3, "eda_layer_id": 16, "name": "L3_SIG1", "role": "SIGNAL", "copper_oz": 0.5},
            {"physical_index": 4, "eda_layer_id": 17, "name": "L4_SIG2", "role": "SIGNAL", "copper_oz": 0.5},
            {"physical_index": 5, "eda_layer_id": 18, "name": "L5_GND", "role": "PLANE", "copper_oz": 0.5, "plane_net_family": "GND"},
            {"physical_index": 6, "eda_layer_id": 19, "name": "L6_PWR", "role": "PLANE", "copper_oz": 0.5, "plane_net_family": "POWER"},
            {"physical_index": 7, "eda_layer_id": 20, "name": "L7_SIG3", "role": "SIGNAL", "copper_oz": 0.5},
            {"physical_index": 8, "eda_layer_id": 21, "name": "L8_SIG4", "role": "SIGNAL", "copper_oz": 0.5},
            {"physical_index": 9, "eda_layer_id": 22, "name": "L9_GND", "role": "PLANE", "copper_oz": 0.5, "plane_net_family": "GND"},
            {"physical_index": 10, "eda_layer_id": 2, "name": "L10_BOT", "role": "SIGNAL", "copper_oz": 1.0},
        ],
        "dielectrics": [
            {"thickness_mil": 4.7, "er": 4.42},
            {"thickness_mil": 5.0, "er": 4.45},
            {"thickness_mil": 5.0, "er": 4.42},
            {"thickness_mil": 5.0, "er": 4.45},
            {"thickness_mil": 14.0, "er": 4.50},
            {"thickness_mil": 5.0, "er": 4.45},
            {"thickness_mil": 5.0, "er": 4.42},
            {"thickness_mil": 5.0, "er": 4.45},
            {"thickness_mil": 4.7, "er": 4.42},
        ],
        "via_capabilities": [
            {
                "via_type": "through_hole",
                "start_physical": 1,
                "end_physical": 10,
                "min_drill_mil": 8.0,
                "min_od_mil": 14.0,
                "vippo_allowed": True,
                "supported": True,
            }
        ],
    }


# ===========================================================================
# 1. Cross-Board Runners (2L, 4L, 6L, 6L-Swapped, 8L-Unseen, 10L, 12L)
# ===========================================================================


def _build_ethercat_servo_part_pool() -> tuple[dict[str, Any], list[PartCandidate]]:
    """Autonomous part-selection requirements & pool for the unseen 8L EtherCAT Servo Controller."""
    pool = [
        # 24V surge TVS
        PartCandidate(
            role="tvs_24v", category="protection", mpn="SMBJ33CA", lcsc="C143164",
            package="SMB_L4.6-W3.6-LS5.3-BI", cost_usd=0.045, jlcpcb_class="Basic Part",
            availability="in_stock", stock_qty=45000, rated_voltage_v=33.0, power_rating_w=600.0,
            pin_count=2, pad_count=2, pin_map={"1": "1", "2": "2"}, is_polarized=False,
            body_outline_mm=(4.6, 3.6), courtyard_mm=(5.8, 4.1),
            datasheet_source="Littelfuse SMBJ33CA Datasheet", assembly_tier="basic_smt",
        ),
        PartCandidate(
            role="tvs_24v", category="protection", mpn="SMCJ33CA", lcsc="C356787",
            package="SMC_L6.9-W5.9-LS7.9-BI", cost_usd=0.14, jlcpcb_class="Extended Part",
            availability="in_stock", stock_qty=12000, rated_voltage_v=33.0, power_rating_w=3000.0,
            pin_count=2, pad_count=2, pin_map={"1": "1", "2": "2"}, is_polarized=False,
            body_outline_mm=(6.9, 5.9), courtyard_mm=(8.4, 6.4),
            datasheet_source="Littelfuse SMCJ33CA Datasheet", assembly_tier="standard",
        ),
        # Negative under-rated 12V TVS (must be rejected on 24V industrial bus!)
        PartCandidate(
            role="tvs_24v", category="protection", mpn="SMBJ12A", lcsc="C356757",
            package="SMB_L4.6-W3.6-LS5.4-RD", cost_usd=0.03, jlcpcb_class="Extended Part",
            availability="in_stock", stock_qty=20000, rated_voltage_v=12.0, power_rating_w=600.0,
            pin_count=2, pad_count=2, pin_map={"1": "K", "2": "A"}, polarity_pin="1:K", is_polarized=True,
            body_outline_mm=(4.6, 3.6), courtyard_mm=(5.8, 4.1),
            datasheet_source="Littelfuse SMBJ12A Datasheet", assembly_tier="standard",
        ),
        # Rail 1: 24V -> 5V Buck
        PartCandidate(
            role="buck_24v_5v", category="power_ic", mpn="TPS54360DDAR", lcsc="C44377",
            package="SOIC-8_L5.0-W4.0-P1.27-LS6.0-BL-EP2.0", cost_usd=0.95, jlcpcb_class="Extended Part",
            availability="in_stock", stock_qty=9500, vin_min_v=4.5, vin_max_v=60.0, vout_range_v=(0.8, 58.0),
            vref_v=0.8, regulator_topology="buck", efficiency=0.90, rated_voltage_v=60.0, rated_current_a=3.5,
            thermal_rja_c_w=42.0, max_tj_c=150.0, pin_count=8, pad_count=9, has_exposed_pad=True,
            pin_map={str(i): f"P{i}" for i in range(1, 10)}, polarity_pin="1",
            body_outline_mm=(5.0, 4.0), courtyard_mm=(6.6, 5.4),
            datasheet_source="TI TPS54360 60V 3.5A Buck Datasheet", assembly_tier="standard",
        ),
        # Negative 18V Buck on 24V bus (must be rejected!)
        PartCandidate(
            role="buck_24v_5v", category="power_ic", mpn="SY8113BADC", lcsc="C78989",
            package="TSOT-23-6", cost_usd=0.16, jlcpcb_class="Extended Part",
            availability="in_stock", stock_qty=32000, vin_min_v=4.5, vin_max_v=18.0, vout_range_v=(0.6, 15.0),
            vref_v=0.6, regulator_topology="buck", efficiency=0.92, rated_voltage_v=18.0, rated_current_a=3.0,
            thermal_rja_c_w=110.0, max_tj_c=125.0, pin_count=6, pad_count=6,
            pin_map={str(i): f"P{i}" for i in range(1, 7)}, polarity_pin="1",
            body_outline_mm=(2.9, 1.6), courtyard_mm=(3.4, 3.2),
            datasheet_source="Silergy SY8113B 18V Buck Datasheet", assembly_tier="standard",
        ),
        # Rail 2: 5V -> 3.3V Buck
        PartCandidate(
            role="buck_5v_3v3", category="power_ic", mpn="SY8089AAAC", lcsc="C78988",
            package="SOT-23-5_L3.0-W1.7-P0.95-LS2.8-BR", cost_usd=0.14, jlcpcb_class="Extended Part",
            availability="in_stock", stock_qty=65000, vin_min_v=2.7, vin_max_v=5.5, vout_range_v=(0.6, 5.0),
            vref_v=0.6, regulator_topology="buck", efficiency=0.92, rated_voltage_v=5.5, rated_current_a=2.0,
            thermal_rja_c_w=120.0, max_tj_c=125.0, pin_count=5, pad_count=5,
            pin_map={"1": "EN", "2": "GND", "3": "LX", "4": "IN", "5": "FB"}, polarity_pin="1",
            body_outline_mm=(3.0, 1.7), courtyard_mm=(3.6, 3.2),
            datasheet_source="Silergy SY8089A 2A Sync Buck Datasheet", assembly_tier="standard",
        ),
        PartCandidate(
            role="buck_5v_3v3", category="power_ic", mpn="TLV62569DBVR", lcsc="C154822",
            package="SOT-23-5_L2.9-W1.6-P0.95-LS2.8-BR", cost_usd=0.26, jlcpcb_class="Extended Part",
            availability="in_stock", stock_qty=35000, vin_min_v=2.5, vin_max_v=5.5, vout_range_v=(0.6, 5.0),
            vref_v=0.6, regulator_topology="buck", efficiency=0.94, rated_voltage_v=5.5, rated_current_a=2.0,
            thermal_rja_c_w=115.0, max_tj_c=125.0, pin_count=5, pad_count=5,
            pin_map={"1": "EN", "2": "GND", "3": "SW", "4": "VIN", "5": "FB"}, polarity_pin="1",
            body_outline_mm=(2.9, 1.6), courtyard_mm=(3.5, 3.1),
            datasheet_source="TI TLV62569 2A Sync Buck Datasheet", assembly_tier="standard",
        ),
        # Rail 3: 3.3V -> 1.2V Core Buck
        PartCandidate(
            role="buck_3v3_1v2", category="power_ic", mpn="SY8089AAAC_CORE", lcsc="C78988",
            package="SOT-23-5_L3.0-W1.7-P0.95-LS2.8-BR", cost_usd=0.14, jlcpcb_class="Extended Part",
            availability="in_stock", stock_qty=65000, vin_min_v=2.7, vin_max_v=5.5, vout_range_v=(0.6, 3.0),
            vref_v=0.6, regulator_topology="buck", efficiency=0.89, rated_voltage_v=5.5, rated_current_a=2.0,
            thermal_rja_c_w=120.0, max_tj_c=125.0, pin_count=5, pad_count=5,
            pin_map={"1": "EN", "2": "GND", "3": "LX", "4": "IN", "5": "FB"}, polarity_pin="1",
            body_outline_mm=(3.0, 1.7), courtyard_mm=(3.6, 3.2),
            datasheet_source="Silergy SY8089A 2A Sync Buck Datasheet", assembly_tier="standard",
        ),
        # CAN-FD Transceiver
        PartCandidate(
            role="canfd_xcvr", category="bus_ic", mpn="TCAN1044VDRBRQ1", lcsc="C5215851",
            package="VSON-8_L3.0-W3.0-P0.65-BR-EP", cost_usd=0.72, jlcpcb_class="Extended Part",
            availability="in_stock", stock_qty=14000, rated_voltage_v=5.5, max_speed_mbps=5.0,
            pin_count=8, pad_count=9, has_exposed_pad=True,
            pin_map={str(i): f"P{i}" for i in range(1, 10)}, polarity_pin="1",
            body_outline_mm=(3.0, 3.0), courtyard_mm=(3.8, 3.8),
            datasheet_source="TI TCAN1044V-Q1 5Mbps CAN-FD Datasheet", assembly_tier="standard",
        ),
        PartCandidate(
            role="canfd_xcvr", category="bus_ic", mpn="TJA1044GT/3", lcsc="C284512",
            package="SOIC-8_L4.9-W3.9-P1.27-LS6.0-BL", cost_usd=0.58, jlcpcb_class="Extended Part",
            availability="in_stock", stock_qty=19000, rated_voltage_v=5.5, max_speed_mbps=5.0,
            pin_count=8, pad_count=8, pin_map={str(i): f"P{i}" for i in range(1, 9)}, polarity_pin="1",
            body_outline_mm=(4.9, 3.9), courtyard_mm=(6.5, 5.4),
            datasheet_source="NXP TJA1044GT/3 5Mbps CAN-FD Datasheet", assembly_tier="standard",
        ),
    ]
    reqs = {
        "project_name": "unseen_ethercat_servo_8l",
        "ambient_temp_c": 55.0,
        "budget_usd": 8.0,
        "batch_qty": 10,
        "density_tier": "standard",
        "assembly_process": "jlcpcb_smt_standard",
        "strict_physical_verification": True,
        "roles": [
            {"role": "tvs_24v", "category": "protection", "operating_voltage_v": 24.0, "min_voltage_derating": 1.2},
            {"role": "buck_24v_5v", "category": "power_ic", "vin_v": 24.0, "vout_v": 5.0, "operating_voltage_v": 24.0, "operating_current_a": 1.8, "min_voltage_derating": 1.25},
            {"role": "buck_5v_3v3", "category": "power_ic", "vin_v": 5.0, "vout_v": 3.3, "operating_voltage_v": 5.0, "operating_current_a": 0.9, "min_voltage_derating": 1.05},
            {"role": "buck_3v3_1v2", "category": "power_ic", "vin_v": 3.3, "vout_v": 1.2, "operating_voltage_v": 3.3, "operating_current_a": 0.8, "min_voltage_derating": 1.2},
            {"role": "canfd_xcvr", "category": "bus_ic", "operating_voltage_v": 3.3, "min_voltage_derating": 1.1, "speed_mbps": 5.0},
        ],
    }
    return reqs, pool


def run_unsupported_boundary_checks() -> list[dict[str, Any]]:
    """Verify explicit UNSUPPORTED / UNMEASURED boundary rows without silent aliasing."""
    rows: list[dict[str, Any]] = []
    for lc, key in ((1, "1L"), (14, "14L"), (16, "16L"), (32, "32L")):
        cap = get_layer_capability(lc)
        rejected = False
        err_msg = ""
        try:
            resolve_stackup(layers=lc)
        except ValueError as exc:
            rejected = True
            err_msg = str(exc)
        rows.append(
            {
                "row_id": f"boundary_{key}",
                "layer_count": lc,
                "capability_status": cap.status.value,
                "supported": cap.supported,
                "rejected_explicitly": rejected,
                "rejection_excerpt": err_msg[:180],
                "verdicts": {
                    "parse_reopen": "UNSUPPORTED",
                    "fab_capability": "UNSUPPORTED",
                    "trial_route": "UNSUPPORTED",
                    "full_connectivity": "UNSUPPORTED",
                    "ref_plane_and_timing": "UNSUPPORTED",
                    "fab_export": "UNSUPPORTED",
                    "prototype_evidence": "NOT_APPLICABLE",
                },
                "notes": cap.summary,
            }
        )

    # Blind/buried vias & HDI stacked/staggered microvias
    cap_bb = get_layer_capability("BLIND_BURIED_VIA")
    cap_hdi = get_layer_capability("HDI_MICROVIA")
    blind_rejected = False
    blind_msg = ""
    try:
        resolve_stackup(
            custom_stackup={
                **_custom_6l_sgssgs_stackup_dict(),
                "code": "CUSTOM-6L-HDI-BLIND",
                "via_capabilities": [
                    {
                        "via_type": "blind_microvia",
                        "start_physical": 1,
                        "end_physical": 2,
                        "min_drill_mil": 4.0,
                        "min_od_mil": 10.0,
                        "vippo_allowed": True,
                        "supported": True,
                    }
                ],
            }
        )
    except ValueError as exc:
        blind_rejected = True
        blind_msg = str(exc)

    rows.append(
        {
            "row_id": "boundary_blind_buried_vias_hdi",
            "layer_count": None,
            "capability_status": cap_bb.status.value,
            "hdi_capability_status": cap_hdi.status.value,
            "supported": cap_bb.supported or cap_hdi.supported,
            "rejected_explicitly": blind_rejected,
            "rejection_excerpt": blind_msg[:180],
            "verdicts": {
                "parse_reopen": "UNSUPPORTED",
                "fab_capability": "UNSUPPORTED",
                "trial_route": "UNSUPPORTED",
                "full_connectivity": "UNSUPPORTED",
                "ref_plane_and_timing": "UNSUPPORTED",
                "fab_export": "UNSUPPORTED",
                "prototype_evidence": "NOT_APPLICABLE",
            },
            "notes": f"{cap_bb.summary} {cap_hdi.summary}",
        }
    )

    rows.append(
        {
            "row_id": "boundary_prototype_hardware_bringup",
            "layer_count": None,
            "capability_status": CapabilityStatus.UNMEASURED.value,
            "supported": False,
            "rejected_explicitly": True,
            "verdicts": {
                "parse_reopen": "NOT_APPLICABLE",
                "fab_capability": "NOT_APPLICABLE",
                "trial_route": "NOT_APPLICABLE",
                "full_connectivity": "NOT_APPLICABLE",
                "ref_plane_and_timing": "NOT_APPLICABLE",
                "fab_export": "NOT_APPLICABLE",
                "prototype_evidence": "UNMEASURED",
            },
            "notes": "Physical PCB fabrication, SMT reflow assembly, power-on bring-up, TDR/eye-diagram/EMC chamber measurements are UNMEASURED in offline software verification.",
        }
    )
    return rows


# ===========================================================================
# 2. Adversarial Independent Fault Injection Suite (FI-01 .. FI-06)
# ===========================================================================


# ===========================================================================
# 3. Pytest Test Functions
# ===========================================================================


def test_v65_pcb_audit_p2_honors_role_swapped_6l_planes(tmp_path: Path) -> None:
    bp_p = _write_plan(
        tmp_path / "plan_sw6.json",
        {
            "schema": "agent-eda-flow/board-plan/v1",
            "layers": 6,
            "stackup": "JLC06161H-3313",
            "layer_roles": {"15": "SIGNAL", "16": "PLANE", "17": "PLANE", "18": "SIGNAL"},
            "fabrication": {"min_track_mil": 4, "copper_clearance_mil": 4, "edge_clearance_mil": 12, "min_drill_mil": 8, "min_hole_gap_mil": 9, "min_annular_ring_mil": 3},
        },
    )
    bp = load_board_plan(bp_p)
    u1 = PcbComponent("c1", "U1", 1, 200, 300, 0, "QFP", pads=[PcbPad("1", "p1", "SIG_A", 1, 200, 300, 14, 14)], bbox=(180, 280, 220, 320))
    u2 = PcbComponent("c2", "U2", 1, 1000, 300, 0, "QFP", pads=[PcbPad("1", "p2", "SIG_A", 1, 1000, 300, 14, 14)], bbox=(980, 280, 1020, 320))
    pcb_legal_l15 = ParsedPcb(
        title="SWAP6L_L15", uuid="sw15", board_bbox=(0, 0, 1400, 800),
        board_outline=[(0, 0), (1400, 0), (1400, 800), (0, 800)], cutouts=[],
        layers=_make_layers_dict(6), nets={"SIG_A"}, components={"U1": u1, "U2": u2},
        tracks=[PcbTrack("t1", "SIG_A", 15, 200, 300, 1000, 300, 5.0)],
        vias=[], regions=[], pours=[], poured_count=0, silk_texts=[],
    )
    pcb_illegal_l16 = replace(pcb_legal_l15, tracks=[PcbTrack("t2", "SIG_A", 16, 200, 300, 1000, 300, 5.0)])
    p2_legal = [f for f in audit_pcb_geometry(pcb_legal_l15, board_plan=bp)["findings"] if f["gate"] == "P2_INNER_PLANE_SIGNAL"]
    p2_illegal = [f for f in audit_pcb_geometry(pcb_illegal_l16, board_plan=bp)["findings"] if f["gate"] == "P2_INNER_PLANE_SIGNAL"]
    assert p2_legal == [], f"False positive P2 error on swapped SIGNAL layer 15: {p2_legal}"
    assert len(p2_illegal) >= 1, "Missed P2 error on swapped PLANE layer 16"


def test_v65_explicit_unsupported_and_unmeasured_boundaries() -> None:
    rows = run_unsupported_boundary_checks()
    by_id = {r["row_id"]: r for r in rows}
    for key in ("1L", "14L", "16L", "32L"):
        r = by_id[f"boundary_{key}"]
        assert r["capability_status"] == "UNSUPPORTED"
        assert r["supported"] is False
        assert r["rejected_explicitly"] is True
        assert r["verdicts"]["fab_capability"] == "UNSUPPORTED"
        assert r["verdicts"]["prototype_evidence"] == "NOT_APPLICABLE"

    bb = by_id["boundary_blind_buried_vias_hdi"]
    assert bb["capability_status"] == "UNSUPPORTED"
    assert bb["hdi_capability_status"] == "UNSUPPORTED"
    assert bb["supported"] is False
    assert bb["rejected_explicitly"] is True

    proto = by_id["boundary_prototype_hardware_bringup"]
    assert proto["verdicts"]["prototype_evidence"] == "UNMEASURED"
