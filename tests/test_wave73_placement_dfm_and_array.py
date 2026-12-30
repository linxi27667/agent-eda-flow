"""Wave 7.3 comprehensive regression tests:

1. `P21_PLACEMENT_DFM_CRAFTSMANSHIP` (`pcb_audit.py` + `signoff_engine.py`):
   - `courtyard_body_clearance`: `< 8.0 mil` error, `8.0–12.0 mil` warning, `>= 12.0 mil` clean,
     hollow heatsink (`U1`) & mechanical marker exemptions.
   - `mounting_hole_keepout`: M2/M2.5/M3/M4 mounting holes (pad drill >= 75 mil, NPTH standoff
     footprint_hole >= 75 mil, padless `M*` mechanical hole, circular board cutout) enforcing
     `>= 50.0 mil` screw-head clearance on BOTH board faces while excluding connector guide pegs.
   - `S4_SILK_OVER_SILK` & `S4_SILK_OVER_BODY` (with bottom-layer mirror & rotation awareness).
   - `passive_via_channel_pitch`: catches 2D-padlocked `< 24 mil` passive brick walls while passing
     spaced rows with `>= 28 mil` via streets.
2. `pcb-ruler place_array` (CLI + MCP `eda_pcb_ruler`, strictly 47 tools):
   - Pure Agent-explicit deterministic array coordinate & zero-collision silkscreen expansion
     (body_gap_mil hard floor >= 10.0 mil, default 14.0 / row_gap_mil 28.0).
   - Real-board `_BoardObstacleIndex` verification against existing components (`>= 12 mil`),
     board outline, `11.8 mil` slots, and `+50 mil` M3 mounting-hole keepout rings (NEVER auto-moves!).
   - End-to-end `draw-pcb` round-trip achieving `P21 = 0E/0W` and `S4 = 0`.
3. Adaptive Large-Board Cold-Mount Timeout (`eda.js` + `eda_client_bridge.py` + `cli-lib.js`):
   - Small project -> `30 s`; `> 3 MB` `.epcb2`/`.esch2` -> `180 s`; `AEF_CLIENT_MOUNT_TIMEOUT_S` override;
     zero extra wait once `getAllPcbsInfo()` / `getAllSchematicPagesInfo()` becomes ready.
4. `AGENTS.md` (<= 8,192 B) & `docs/AGENT_DRAWING.md` IPC-7351 placement discipline check.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from agent_eda_flow import cli, mcp_server
from agent_eda_flow.eda_client_bridge import (
    _build_single_session_sch_screenshots_js,
    compute_project_source_bytes,
    resolve_client_mount_timeout_s,
)
from agent_eda_flow.eprj3_bridge import run_eprj3_script
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbSilkText,
    load_project_docs,
    parse_pcb_from_docs,
)
from agent_eda_flow.manual_design import draw_pcb
from agent_eda_flow.pcb_audit import (
    audit_pcb_geometry,
    audit_placement_dfm_p21,
    format_pcb_audit_text,
)
from agent_eda_flow.pcb_ruler import compute_place_array, run_pcb_ruler
from agent_eda_flow.signoff_engine import audit_silkscreen_quality, run_production_signoff

REPO_ROOT = Path(__file__).resolve().parents[1]
VENDOR_ROOT = REPO_ROOT / "vendor" / "easyeda-eprj3"
NODE = pytest.mark.skipif(shutil.which("node") is None, reason="Node required for V4/eda.js checks")


def _circle_poly(cx: float, cy: float, r: float, n: int = 16) -> list[tuple[float, float]]:
    return [
        (round(cx + r * math.cos(2.0 * math.pi * k / n), 3), round(cy + r * math.sin(2.0 * math.pi * k / n), 3))
        for k in range(n)
    ]


def _make_0402(
    ref: str,
    x: float,
    y: float,
    *,
    layer_id: int = 1,
    angle: float = 0.0,
    net1: str = "VCC_3V3",
    net2: str = "GND",
) -> PcbComponent:
    """Create a realistic 0402 passive (`pad_bbox` 56 x 22 mil at 0°, 22 x 56 mil at 90°)."""
    rad = math.radians(angle % 360.0)
    ca, sa = math.cos(rad), math.sin(rad)
    swap = 45.0 <= (angle % 180.0) <= 135.0
    pw, ph = (22.0, 20.0) if swap else (20.0, 22.0)
    p1x, p1y = x - 18.0 * ca, y - 18.0 * sa
    p2x, p2y = x + 18.0 * ca, y + 18.0 * sa
    pads = [
        PcbPad("1", f"{ref}_p1", net1, layer_id, round(p1x, 3), round(p1y, 3), pw, ph),
        PcbPad("2", f"{ref}_p2", net2, layer_id, round(p2x, 3), round(p2y, 3), pw, ph),
    ]
    xs = [p.x - 0.5 * p.width for p in pads] + [p.x + 0.5 * p.width for p in pads]
    ys = [p.y - 0.5 * p.height for p in pads] + [p.y + 0.5 * p.height for p in pads]
    return PcbComponent(
        comp_id=f"c_{ref}",
        designator=ref,
        layer_id=layer_id,
        x=round(x, 3),
        y=round(y, 3),
        angle=angle,
        footprint_name="C0402" if ref.startswith("C") else "R0402",
        pads=pads,
        bbox=(min(xs) - 6.0, min(ys) - 6.0, max(xs) + 6.0, max(ys) + 6.0),
    )


def _make_board(
    *,
    components: dict[str, PcbComponent] | None = None,
    silk_texts: list[PcbSilkText] | None = None,
    cutouts: list[tuple[float, float, float, float]] | None = None,
    footprint_holes: list[tuple[float, float, float, float]] | None = None,
    footprint_hole_polygons: list[list[tuple[float, float]]] | None = None,
    footprint_hole_owners: list[str] | None = None,
    board_w: float = 2400.0,
    board_h: float = 1800.0,
) -> ParsedPcb:
    comps = dict(components or {})
    nets: set[str] = {"GND", "VCC_3V3"}
    for c in comps.values():
        for p in c.pads:
            if p.net:
                nets.add(p.net)
    return ParsedPcb(
        title="WAVE73_BENCH",
        uuid="w73_bench",
        board_bbox=(0.0, 0.0, board_w, board_h),
        board_outline=[(0.0, 0.0), (board_w, 0.0), (board_w, board_h), (0.0, board_h)],
        cutouts=list(cutouts or ()),
        layers={
            1: {"layerName": "Top", "layerRole": "SIGNAL"},
            15: {"layerName": "GND02", "layerRole": "GND_PLANE"},
            16: {"layerName": "PWR03", "layerRole": "PWR_PLANE"},
            2: {"layerName": "Bottom", "layerRole": "SIGNAL"},
        },
        nets=nets,
        components=comps,
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=list(silk_texts or ()),
        footprint_holes=list(footprint_holes or ()),
        footprint_hole_polygons=list(footprint_hole_polygons or ()),
        footprint_hole_owners=list(footprint_hole_owners or ()),
    )


# ---------------------------------------------------------------------------
# 1. P21_PLACEMENT_DFM_CRAFTSMANSHIP: courtyard, M3 keepout, silk & passive channels
# ---------------------------------------------------------------------------


def test_p21_courtyard_clearance_thresholds_and_heatsink_exemption() -> None:
    # Pair A: R1 & R2 vertical (22x56 mil) separated by 6.0 mil (< 8.0 mil -> ERROR)
    r1 = _make_0402("R1", 300.0, 400.0, angle=90.0)
    r2 = _make_0402("R2", 328.0, 400.0, angle=90.0)  # center diff 28 - 22 = 6.0 mil!
    # Pair B: R3 & R4 separated by 10.0 mil (8.0..12.0 mil -> WARNING)
    r3 = _make_0402("R3", 600.0, 400.0, angle=90.0)
    r4 = _make_0402("R4", 632.0, 400.0, angle=90.0)  # center diff 32 - 22 = 10.0 mil!
    # Pair C: R5 & R6 separated by 14.0 mil (>= 12.0 mil -> CLEAN)
    r5 = _make_0402("R5", 900.0, 400.0, angle=90.0)
    r6 = _make_0402("R6", 936.0, 400.0, angle=90.0)  # center diff 36 - 22 = 14.0 mil!
    # Hollow 38x38mm heatsink U1 spanning right over R5 & R6 (MUST be exempted from courtyard error!)
    u1_heatsink = PcbComponent(
        "c_u1",
        "U1",
        1,
        920.0,
        400.0,
        0.0,
        "38*38mm 散热器",
        pads=[
            PcbPad("1", "u1p1", "", 12, 220.0, 120.0, 130.0, 130.0, hole_d=126.0),
            PcbPad("2", "u1p2", "", 12, 1620.0, 1200.0, 130.0, 130.0, hole_d=126.0),
        ],
        bbox=(155.0, 55.0, 1685.0, 1265.0),
    )
    pcb = _make_board(components={"R1": r1, "R2": r2, "R3": r3, "R4": r4, "R5": r5, "R6": r6, "U1": u1_heatsink})
    p21 = audit_placement_dfm_p21(pcb)["summary"]
    cy = p21["courtyard_body_clearance"]
    assert cy["error_count"] == 1
    assert cy["errors"][0]["refs"] == ["R1", "R2"]
    assert cy["errors"][0]["gap_mil"] == pytest.approx(6.0, abs=0.1)
    assert cy["warning_count"] == 1
    assert cy["warnings"][0]["refs"] == ["R3", "R4"]
    assert cy["warnings"][0]["gap_mil"] == pytest.approx(10.0, abs=0.1)

    # Full audit_pcb_geometry & signoff_engine both propagate P21 error & text output
    aud = audit_pcb_geometry(pcb)
    assert aud["passed"] is False
    assert aud["summary"]["placement_dfm_p21"]["courtyard_body_clearance"]["error_count"] == 1
    assert any(f["gate"] == "P21_PLACEMENT_DFM_CRAFTSMANSHIP" and f["severity"] == "error" for f in aud["findings"])
    txt = format_pcb_audit_text(aud)
    assert "P21 IPC-7351 Placement DFM" in txt

    so = run_production_signoff(pcb)
    assert so["passed"] is False
    assert so["summary"]["placement_dfm_p21"]["courtyard_body_clearance"]["error_count"] == 1


def test_p21_mounting_hole_keepout_catches_top_and_bottom_and_exempts_connectors() -> None:
    # 1. Standoff U96 with 118.1 mil NPTH hole & outer pad ring r=90 mil at (740, 900)
    u96 = PcbComponent(
        "c_u96",
        "U96",
        2,
        740.0,
        900.0,
        0.0,
        "SMD_BD4.4-L4.4-D2.8",
        mpn="SMTWE2050MTJ",
        pads=[
            PcbPad("1", "u96p1", "GND", 2, 740.0 - 50.0, 900.0 - 50.0, 80.0, 80.0),
            PcbPad("1", "u96p2", "GND", 2, 740.0 + 50.0, 900.0 + 50.0, 80.0, 80.0),
        ],
        bbox=(650.0, 810.0, 830.0, 990.0),
    )
    # 2. Padless M3 mounting hole M1 at (1500, 900) with r=118 mil keepout outline
    m1 = PcbComponent(
        "c_m1", "M1", 1, 1500.0, 900.0, 0.0, "m3 125x300", value="M3", pads=[], bbox=(1382.0, 782.0, 1618.0, 1018.0)
    )
    # 3. Connector RJ1 with 128 mil plastic locating boss (NOT a screw mounting hole!)
    rj1 = PcbComponent(
        "c_rj1",
        "RJ1",
        1,
        2000.0,
        1400.0,
        0.0,
        "RJ45",
        pads=[PcbPad(str(k), f"rjp{k}", f"ETH{k}", 1, 1940.0 + k * 15.0, 1350.0, 10.0, 10.0) for k in range(1, 9)],
        bbox=(1900.0, 1300.0, 2100.0, 1500.0),
    )
    # Encroaching SMD parts:
    # - R168 on BOTTOM (layer 2) 15 mil from U96 outer ring (r=90 -> x=830; R168 left=845) -> CAUGHT!
    r168 = _make_0402("R168", 856.0, 900.0, layer_id=2, angle=90.0)
    # - R417 on TOP (layer 1, opposite face of U96!) 30 mil from U96 outer ring -> CAUGHT (both faces enforced)!
    r417 = _make_0402("R417", 609.0, 900.0, layer_id=1, angle=90.0)
    # - C514 on TOP 20 mil from M1 outer ring (r=118 -> x=1618; C514 left=1638) -> CAUGHT!
    c514 = _make_0402("C514", 1649.0, 900.0, layer_id=1, angle=90.0)
    # - R_SAFE 65 mil from U96 outer ring -> CLEAN!
    r_safe = _make_0402("R10", 740.0, 900.0 + 90.0 + 65.0 + 28.0, layer_id=1, angle=90.0)
    # - C_NEAR_RJ1 20 mil from RJ1 boss -> NOT flagged as mounting hole violation (connector boss exempt!)
    c_rj = _make_0402("C99", 2000.0, 1400.0 - 64.0 - 20.0 - 28.0, layer_id=1, angle=90.0)

    pcb = _make_board(
        components={"U96": u96, "M1": m1, "RJ1": rj1, "R168": r168, "R417": r417, "C514": c514, "R10": r_safe, "C99": c_rj},
        footprint_holes=[
            (740.0 - 59.05, 900.0 - 59.05, 740.0 + 59.05, 900.0 + 59.05),
            (2000.0 - 64.0, 1400.0 - 64.0, 2000.0 + 64.0, 1400.0 + 64.0),
        ],
        footprint_hole_polygons=[_circle_poly(740.0, 900.0, 59.05), _circle_poly(2000.0, 1400.0, 64.0)],
        footprint_hole_owners=["U96", "RJ1"],
    )
    mh = audit_placement_dfm_p21(pcb)["summary"]["mounting_hole_keepout"]
    assert mh["mounting_holes_detected"] == 2
    assert set(mh["violated_refs"]) == {"R168", "R417", "C514"}
    assert "R10" not in mh["violated_refs"]
    assert "C99" not in mh["violated_refs"]


def test_s4_and_p21_silk_over_silk_and_silk_over_body_including_bottom_mirror() -> None:
    r1 = _make_0402("R1", 400.0, 400.0, layer_id=1, angle=90.0)
    r2 = _make_0402("R2", 460.0, 400.0, layer_id=1, angle=90.0)
    r3 = _make_0402("R3", 700.0, 400.0, layer_id=2, angle=90.0)
    r4 = _make_0402("R4", 760.0, 400.0, layer_id=2, angle=90.0)
    silks = [
        # Top: R1 & R2 texts colliding on TopSilk (layer 3)
        PcbSilkText("s1", 3, 425.0, 450.0, "R1", 30.0, 0.0, False, "CENTER_MIDDLE"),
        PcbSilkText("s2", 3, 435.0, 450.0, "R2", 30.0, 0.0, False, "CENTER_MIDDLE"),
        # Bottom: R3 text mirrored with LEFT_MIDDLE origin extending left (-X) right onto R4 or own/other body
        # Place R3 label directly onto R4's pad_bbox at (760, 400) -> silk_over_body!
        PcbSilkText("s3", 4, 760.0, 400.0, "R3", 25.0, 0.0, True, "CENTER_MIDDLE"),
        # R4 label cleanly south of R4
        PcbSilkText("s4", 4, 760.0, 340.0, "R4", 25.0, 0.0, True, "CENTER_MIDDLE"),
    ]
    pcb = _make_board(components={"R1": r1, "R2": r2, "R3": r3, "R4": r4}, silk_texts=silks)

    p21_sk = audit_placement_dfm_p21(pcb)["summary"]["silk_collision"]
    assert p21_sk["silk_text_overlap_count"] == 1
    assert p21_sk["silk_text_overlap"][0]["pair"] == ["R1", "R2"]
    assert p21_sk["silk_text_over_other_body_count"] == 1
    assert p21_sk["silk_text_over_other_body"][0]["designator"] == "R3"
    assert p21_sk["silk_text_over_other_body"][0]["hit_component"] == "R4"

    sr = audit_silkscreen_quality(pcb)
    assert len(sr["silk_text_overlap"]) == 1
    assert len(sr["silk_text_over_other_body"]) == 1

    so = run_production_signoff(pcb)
    assert any(f["gate"] == "S4_SILK_OVER_SILK" for f in so["findings"])
    assert any(f["gate"] == "S4_SILK_OVER_BODY" for f in so["findings"])
    assert so["silkscreen_metrics"]["overlap"] == 1
    assert so["silkscreen_metrics"]["over_body"] == 1


def test_p21_passive_via_channel_flags_brickwall_and_passes_spaced_via_street() -> None:
    # 2x3 brick wall: col gap = 14 mil, row gap = 14 mil (< 24 mil on BOTH axes -> padlocked!)
    brick_comps: dict[str, PcbComponent] = {}
    idx = 1
    for r in range(2):
        for c in range(3):
            ref = f"C{idx}"
            brick_comps[ref] = _make_0402(ref, 400.0 + c * (22.0 + 14.0), 400.0 + r * (56.0 + 14.0), angle=90.0)
            idx += 1
    p21_brick = audit_placement_dfm_p21(_make_board(components=brick_comps))["summary"]["passive_via_channel_pitch"]
    assert p21_brick["padlocked_passives_count"] == 6
    assert p21_brick["raw_tight_pair_count"] >= 7
    assert p21_brick["advisory_only"] is True

    # 2x3 spaced array: col gap = 14 mil, row gap = 28 mil (clear 28 mil via street -> 0 padlocked!)
    clean_comps: dict[str, PcbComponent] = {}
    idx = 1
    for r in range(2):
        for c in range(3):
            ref = f"C{idx}"
            clean_comps[ref] = _make_0402(ref, 400.0 + c * (22.0 + 14.0), 400.0 + r * (56.0 + 28.0), angle=90.0)
            idx += 1
    p21_clean = audit_placement_dfm_p21(_make_board(components=clean_comps))["summary"]["passive_via_channel_pitch"]
    assert p21_clean["padlocked_passives_count"] == 0
    assert p21_clean["cluster_pair_count"] == 0


# ---------------------------------------------------------------------------
# 2. pcb-ruler place_array: explicit deterministic array + real obstacle checks + draw-pcb roundtrip
# ---------------------------------------------------------------------------


def test_place_array_explicit_grid_zero_collisions_and_obstacle_reporting() -> None:
    # Hard floor check: body_gap_mil < 10.0 must Fail-Fast!
    with pytest.raises(ValueError, match="hard floor"):
        compute_place_array(
            {
                "refs": [{"ref": "C1", "footprint": "C0402"}, {"ref": "C2", "footprint": "C0402"}],
                "origin_mil": [400, 400],
                "body_gap_mil": 8.0,
            }
        )

    # Board with an existing IC U10, an M3 mounting hole M1, and a connector slot hole
    u10 = PcbComponent(
        "c_u10",
        "U10",
        1,
        1200.0,
        500.0,
        0.0,
        "QFN-16",
        pads=[
            PcbPad("1", "up1", "A", 1, 1150.0, 450.0, 20.0, 20.0),
            PcbPad("2", "up2", "B", 1, 1250.0, 550.0, 20.0, 20.0),
        ],
        bbox=(1140.0, 440.0, 1260.0, 560.0),
    )
    m1 = PcbComponent(
        "c_m1", "M1", 1, 500.0, 500.0, 0.0, "m3 125x300", value="M3", pads=[], bbox=(382.0, 382.0, 618.0, 618.0)
    )
    # 8 target 0402 parts sitting somewhere messy initially
    targets = {f"C{i}": _make_0402(f"C{i}", 200.0 + i * 25.0, 1400.0, angle=0.0) for i in range(1, 9)}
    pcb = _make_board(
        components={"U10": u10, "M1": m1, **targets},
        footprint_holes=[(1600.0, 470.0, 1660.0, 530.0)],
        footprint_hole_polygons=[_circle_poly(1630.0, 500.0, 30.0)],
        footprint_hole_owners=["J_SLOT"],
    )

    # A. Clean open region -> 2x4 array on Top, rot=90, body_gap=14, row_gap=28 -> 0 collisions!
    res_clean = compute_place_array(
        {
            "refs": [f"C{i}" for i in range(1, 9)],
            "origin_mil": [800.0, 900.0],
            "side": "top",
            "rotation_deg": 90.0,
            "cols": 4,
            "body_gap_mil": 14.0,
            "row_gap_mil": 28.0,
            "silk_side": "auto_clear",
        },
        pcb=pcb,
    )
    assert res_clean["mode"] == "place_array"
    assert res_clean["summary"]["count"] == 8
    assert res_clean["summary"]["rows"] == 2
    assert res_clean["summary"]["cols"] == 4
    assert res_clean["summary"]["collision_count"] == 0, res_clean["collisions"]
    # Verify exact deterministic spacing: col step = 22 + 14 = 36 mil, row step = 56 + 28 = 84 mil
    assert res_clean["placements"]["C1"]["pos_mil"] == [800.0, 900.0]
    assert res_clean["placements"]["C2"]["pos_mil"] == [836.0, 900.0]
    assert res_clean["placements"]["C5"]["pos_mil"] == [800.0, 984.0]
    assert res_clean["draw_pcb_patch"]["placements"] == res_clean["placements"]

    # B. Deliberately place array right next to M1 (+50 mil keepout), U10 (<12 mil), and slot (<11.8 mil):
    # Ruler MUST report exact conflicts and NEVER auto-move components!
    res_mh = compute_place_array(
        {
            "refs": ["C1", "C2"],
            "origin_mil": [640.0, 500.0],  # 11 mil outside M1 outer ring (r=118 -> x=618) -> < 50 mil!
            "side": "bottom",  # Bottom side MUST still report M3 screw-head keepout!
            "rotation_deg": 90.0,
            "cols": 2,
        },
        pcb=pcb,
    )
    assert res_mh["placements"]["C1"]["pos_mil"] == [640.0, 500.0]  # NEVER auto-moved!
    assert res_mh["summary"]["mounting_hole_collision_count"] >= 1
    assert any(
        c["kind"] == "component_mounting_hole_keepout" and c["obstacle"] == "M1" for c in res_mh["collisions"]
    )

    res_ic = compute_place_array(
        {
            "refs": ["C1"],
            "origin_mil": [1276.0, 500.0],  # 5 mil from U10 right edge (1260) -> < 12 mil!
            "side": "top",
            "rotation_deg": 90.0,
        },
        pcb=pcb,
    )
    assert res_ic["summary"]["component_collision_count"] == 1
    assert res_ic["collisions"][0]["obstacle"] == "U10"

    res_slot = compute_place_array(
        {
            "refs": ["C1"],
            "origin_mil": [1675.0, 500.0],  # left edge 1664 is 4 mil from slot right 1660 (< 11.8 mil!)
            "side": "top",
            "rotation_deg": 90.0,
        },
        pcb=pcb,
    )
    assert res_slot["summary"]["slot_collision_count"] == 1


@NODE
def test_place_array_draw_pcb_roundtrip_achieves_zero_p21_and_zero_s4(tmp_path: Path) -> None:
    # Build a real V4 .eprj3 board with 8 x 0402 resistors (paired in 4 neat 2-resistor loops on schematic)
    parts = []
    sch_place = {}
    sch_wires = []
    for k in range(4):
        ra, rb = f"R{2 * k + 1}", f"R{2 * k + 2}"
        n_link = f"LINK_{k + 1}"
        n_ret = f"RET_{k + 1}"
        y0 = 180 + k * 140
        parts.append(
            {
                "id": ra,
                "symbol": "RES",
                "footprint": "R0402",
                "value": "10k",
                "pins": {"1": n_ret, "2": n_link},
            }
        )
        parts.append(
            {
                "id": rb,
                "symbol": "RES",
                "footprint": "R0402",
                "value": "10k",
                "pins": {"1": n_link, "2": n_ret},
            }
        )
        sch_place[ra] = [300, y0, 0]
        sch_place[rb] = [560, y0, 0]
        sch_wires.append({"net": n_link, "points": [[320, y0], [540, y0]], "label": False})
        sch_wires.append(
            {
                "net": n_ret,
                "points": [[280, y0], [240, y0], [240, y0 - 50], [620, y0 - 50], [620, y0], [580, y0]],
                "label": False,
            }
        )

    design = {
        "name": "wave73-array-roundtrip",
        "sheetNames": ["01_阵列验证"],
        "frame": {"paper": "A4", "tightGrid": True, "cleanSchematic": True},
        "blocks": [{"title": "0402阵列", "sheet": 1, "parts": [f"R{i}" for i in range(1, 9)]}],
        "parts": parts,
        "sch": {
            "place": sch_place,
            "wires": sch_wires,
            "frames": {"1": [190, 100, 680, 700]},
        },
        "board": {"width": 1600, "height": 1200, "layers": 4},
        "pcb": {
            "mode": "placed-only",
            # Deliberate brick-wall mess: col pitch = 28 mil (< 8 mil gap), row pitch = 68 mil!
            "place": {f"R{i}": [300 + ((i - 1) % 4) * 28, 300 + ((i - 1) // 4) * 68, 90] for i in range(1, 9)},
        },
    }
    design_file = tmp_path / "design.json"
    design_file.write_text(json.dumps(design, indent=2), encoding="utf-8")
    p_before = tmp_path / "p_before"
    r_b = run_eprj3_script("build", ["--design", str(design_file), "--dir", str(p_before), "--allow-drc"])
    assert r_b["ok"], f"{r_b['stdout']}\n{r_b['stderr']}"

    # Before board MUST trigger P21 courtyard errors & passive tight-channel advisory stats!
    pcb_before = parse_pcb_from_docs(load_project_docs(p_before))
    p21_b = audit_placement_dfm_p21(pcb_before)["summary"]
    assert p21_b["courtyard_body_clearance"]["error_count"] > 0
    assert p21_b["passive_via_channel_pitch"]["raw_tight_pair_count"] > 0

    # Run pcb-ruler place_array and apply directly with draw-pcb!
    arr = run_pcb_ruler(
        "place_array",
        {
            "refs": [f"R{i}" for i in range(1, 9)],
            "origin_mil": [400.0, 450.0],
            "side": "top",
            "rotation_deg": 90.0,
            "cols": 4,
            "body_gap_mil": 14.0,
            "row_gap_mil": 28.0,
            "silk_side": "auto_clear",
        },
        project_path=p_before,
    )
    assert arr["summary"]["collision_count"] == 0, arr["collisions"]

    p_after = tmp_path / "p_after"
    dp_res = draw_pcb(p_before, arr["draw_pcb_patch"], p_after)
    assert len(dp_res["updated_silkscreens"]) == 8

    # Reopen after board: P21 ALL ZERO & S4 silkscreen ALL ZERO!
    pcb_after = parse_pcb_from_docs(load_project_docs(p_after))
    p21_a = audit_placement_dfm_p21(pcb_after)["summary"]
    assert p21_a["error_count"] == 0, p21_a
    assert p21_a["warning_count"] == 0, p21_a
    assert p21_a["total_issues"] == 0, p21_a

    sr_a = audit_silkscreen_quality(pcb_after)
    assert sr_a["total_issues"] == 0, sr_a


def test_mcp_stays_47_tools_and_cli_dispatches_place_array(tmp_path: Path, capsys) -> None:
    assert len(mcp_server.TOOLS) == 47
    ruler_tool = next(t for t in mcp_server.TOOLS if t["name"] == "eda_pcb_ruler")
    assert "place_array" in ruler_tool["inputSchema"]["properties"]["mode"]["enum"]

    mcp_out = mcp_server.dispatch_tool(
        "eda_pcb_ruler",
        {
            "mode": "place_array",
            "spec": {
                "refs": [{"ref": "C1", "footprint": "C0402"}, {"ref": "C2", "footprint": "C0402"}],
                "origin_mil": [500, 500],
                "side": "top",
                "rotation_deg": 90,
                "cols": 2,
            },
        },
    )
    assert mcp_out["mode"] == "place_array" and mcp_out["summary"]["count"] == 2

    spec_p = tmp_path / "arr.json"
    spec_p.write_text(
        json.dumps(
            {
                "refs": [{"ref": "R1", "footprint": "R0603"}, {"ref": "R2", "footprint": "R0603"}],
                "origin_mil": [600, 600],
                "rotation_deg": 0,
                "cols": 2,
            }
        ),
        encoding="utf-8",
    )
    rc = cli.main(["pcb-ruler", "place_array", "--spec", str(spec_p), "--json"])
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["mode"] == "place_array" and cli_out["summary"]["count"] == 2


# ---------------------------------------------------------------------------
# 3. Large-Board Cold-Mount Timeout Adaptive Upgrade (eda.js + eda_client_bridge.py)
# ---------------------------------------------------------------------------


def test_python_adaptive_mount_timeout_small_large_and_env_override(tmp_path: Path) -> None:
    small_dir = tmp_path / "small_proj"
    (small_dir / "pcb").mkdir(parents=True)
    (small_dir / "pcb" / "PCB1.epcb2").write_bytes(b"x" * 1024)
    assert compute_project_source_bytes(small_dir) == 1024
    assert resolve_client_mount_timeout_s(small_dir, env={}) == 30.0

    large_dir = tmp_path / "large_proj"
    (large_dir / "pcb").mkdir(parents=True)
    (large_dir / "sch").mkdir(parents=True)
    # 3.5 MB total > 3 MB threshold -> 180.0 s!
    (large_dir / "pcb" / "PCB1.epcb2").write_bytes(b"x" * (3 * 1024 * 1024))
    (large_dir / "sch" / "P1.esch2").write_bytes(b"y" * (512 * 1024))
    assert compute_project_source_bytes(large_dir) > 3 * 1024 * 1024
    assert resolve_client_mount_timeout_s(large_dir, env={}) == 180.0

    # Explicit AEF_CLIENT_MOUNT_TIMEOUT_S overrides both small & large defaults
    assert resolve_client_mount_timeout_s(small_dir, env={"AEF_CLIENT_MOUNT_TIMEOUT_S": "240"}) == 240.0
    assert resolve_client_mount_timeout_s(large_dir, env={"AEF_CLIENT_MOUNT_TIMEOUT_S": "95"}) == 95.0

    # Verify JS snippet reflects 180s polling rounds (240 rounds @ 750ms)
    js_large = _build_single_session_sch_screenshots_js(tmp_path / "shots", mount_timeout_s=180.0)
    assert "i < 240" in js_large
    assert "after 180s" in js_large


@NODE
def test_eda_js_adaptive_mount_timeout_and_zero_extra_wait(tmp_path: Path) -> None:
    small_dir = tmp_path / "small"
    (small_dir / "pcb").mkdir(parents=True)
    (small_dir / "pcb" / "PCB1.epcb2").write_bytes(b"a" * 2048)

    large_dir = tmp_path / "large"
    (large_dir / "pcb").mkdir(parents=True)
    (large_dir / "pcb" / "PCB1.epcb2").write_bytes(b"b" * (4 * 1024 * 1024))

    eda_js_path = (VENDOR_ROOT / "scripts" / "eda.js").as_posix()
    node_code = f"""
const assert = require('assert');
const edaMod = require({json.dumps(eda_js_path)});
delete process.env.AEF_CLIENT_MOUNT_TIMEOUT_S;

assert.strictEqual(edaMod.computeMountTimeoutMs({json.dumps(small_dir.as_posix())}), 30000);
assert.strictEqual(edaMod.computeMountTimeoutMs({json.dumps(large_dir.as_posix())}), 180000);

process.env.AEF_CLIENT_MOUNT_TIMEOUT_S = '210';
assert.strictEqual(edaMod.computeMountTimeoutMs({json.dumps(small_dir.as_posix())}), 210000);
delete process.env.AEF_CLIENT_MOUNT_TIMEOUT_S;

const snippet = edaMod.readyHelperSnippet(180000);
assert.ok(snippet.includes('i < 240'), 'Expected 240 rounds for 180s budget');

// Verify zero extra wait: mock eda returning PCB immediately on first call!
const runner = new Function('eda', 'return (async () => {{ ' + snippet + ' return await pcbsOf(); }})();');
(async () => {{
  let calls = 0;
  const t0 = Date.now();
  const res = await runner({{
    dmt_Project: {{ waitForReady: async () => {{}} }},
    dmt_Pcb: {{ getAllPcbsInfo: async () => {{ calls += 1; return [{{ uuid: 'pcb1', name: 'PCB1' }}]; }} }},
    dmt_Schematic: {{ getAllSchematicPagesInfo: async () => [] }},
  }});
  const elapsed = Date.now() - t0;
  assert.strictEqual(calls, 1);
  assert.strictEqual(res.length, 1);
  assert.ok(elapsed < 400, 'Expected immediate return with zero wait, got ' + elapsed + 'ms');
  console.log('EDA_JS_MOUNT_TIMEOUT_OK');
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
    t0 = time.perf_counter()
    proc = subprocess.run(
        ["node", "-e", node_code],
        capture_output=True,
        text=True,
        env={k: v for k, v in os.environ.items() if k != "AEF_CLIENT_MOUNT_TIMEOUT_S"},
        check=False,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "EDA_JS_MOUNT_TIMEOUT_OK" in proc.stdout
    assert (time.perf_counter() - t0) < 10.0


# ---------------------------------------------------------------------------
# 4. AGENTS.md & docs/AGENT_DRAWING.md IPC-7351 Placement Discipline Guard
# ---------------------------------------------------------------------------


def test_docs_codify_ipc7351_placement_discipline_and_agents_size_cap() -> None:
    agents_bytes = (REPO_ROOT / "AGENTS.md").read_bytes()
    assert len(agents_bytes) <= 8192, f"AGENTS.md exceeds 8192 B: {len(agents_bytes)} B"
    agents_txt = agents_bytes.decode("utf-8")
    assert "P21" in agents_txt and "place_array" in agents_txt and "70% placement" in agents_txt

    drawing_txt = (REPO_ROOT / "docs" / "AGENT_DRAWING.md").read_text(encoding="utf-8")
    assert "七分布局、三分布线" in drawing_txt
    assert "place_array" in drawing_txt
    assert "P21_PLACEMENT_DFM_CRAFTSMANSHIP" in drawing_txt
