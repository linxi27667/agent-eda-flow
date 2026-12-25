"""v5.1 Track 3 regression tests: tapeout-signoff, artwork LVS, PCB audit, and CLI ergonomics.

All fixtures are synthetic and self-contained (zero external hardware files or host-specific paths):
  A. `tapeout_signoff.py` (`S4` P0-3): segmented thermal pad `(designator, pad_num)` deduplication;
  B. `artwork_lvs.py` (`S3` P1-13 + `S5` PP-04):
     1. Dark `G36/G37` copper region coverage for `POLY` SMD / WSON EPAD / M3 mounting hole pads
        while still flagging genuinely shifted standard `D03` flashes and `%LPC*%`-cleared copper;
     2. Multi-layer 3D-stitched split-ground plane continuity (`FAB_PLANE_DISCONNECTED`) while
        still flagging genuinely floating plane islands and empty/flash-only `SOLID` layers;
  C. `pcb_audit.py` (`S1, S3, S5`):
     1. Dynamic multi-layer `P17` copper-island check across 4L/6L/8L/10L/12L inner copper layers;
     2. `P14_DECAP_TOO_FAR` SMPS Buck output capacitor exemption within `<= 160 mil` of `L*` (not `LED*`);
     3. Forwarding `board_plan` into `audit_pcb_file` / `audit_pcb_geometry` for `P18` & `bga_vippo`;
  D. `cli.py` (`S1..S5`):
     1. Unescaped `%` fix in `tapeout-signoff --help`;
     2. `--json` flag acceptance on `signoff`, `tapeout-signoff`, and `ground-stitch`;
     3. `pcb-audit --plan` forwarding to `audit_pcb_file` and `--include-eprj3-drc` fabrication rules.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_eda_flow import cli
from agent_eda_flow.artwork_lvs import inspect as lvs_inspect
from agent_eda_flow.board_plan import BoardPlan, DiffPairPlan, Fabrication, Source
from agent_eda_flow.drill_ir import parse_excellon_drill
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbPour,
    PcbTrack,
    PcbVia,
    PouredIsland,
)
from agent_eda_flow.gerber_ir import parse_rs274x_gerber
from agent_eda_flow.pcb_audit import audit_pcb_file, audit_pcb_geometry
from agent_eda_flow.tapeout_signoff import (
    FabPackage,
    _build_net_groups_from_enet,
    _build_net_groups_from_pcb,
    verify_tapeout_package,
)

MM_TO_MIL = 1.0 / 0.0254


def _gcoord(mm: float) -> int:
    """Convert mm to FSLAX44Y44 Gerber coordinate integer."""
    return int(round(mm * 10000))


def _rect_g36(x1_mm: float, y1_mm: float, x2_mm: float, y2_mm: float) -> str:
    pts = [
        (x1_mm, y1_mm),
        (x2_mm, y1_mm),
        (x2_mm, y2_mm),
        (x1_mm, y2_mm),
        (x1_mm, y1_mm),
    ]
    cmds = [f"X{_gcoord(x)}Y{_gcoord(y)}D0{1 if idx else 2}*" for idx, (x, y) in enumerate(pts)]
    return "G36*\n" + "\n".join(cmds) + "\nG37*"


def _make_gerber(body_lines: list[str], extra_aps: list[str] | None = None) -> str:
    header = [
        "%MOMM*%",
        "%FSLAX44Y44*%",
        "%ADD10C,0.4500*%",
        "%ADD11C,0.6000*%",
        "%ADD12R,0.6000X0.6000*%",
        "%ADD13C,0.2500*%",
        *(extra_aps or []),
        "%LPD*%",
    ]
    return "\n".join([*header, *body_lines, "M02*"])


def _make_drl(hits_mm: list[tuple[float, float]], layers_span: tuple[int, int] = (1, 2)) -> str:
    lines = [
        "M48",
        f"; #@! TF.FileFunction,Plated,{layers_span[0]},{layers_span[1]},PTH",
        "METRIC,TZ",
        "T01C0.300",
        "%",
        "T01",
    ]
    for x, y in hits_mm:
        lines.append(f"X{x:.3f}Y{y:.3f}")
    lines.append("M30")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# A. tapeout_signoff.py (S4 P0-3): segmented thermal pad deduplication
# ---------------------------------------------------------------------------


def test_s4_p0_3_segmented_thermal_pad_dedup_topology() -> None:
    # ESP32-S3-WROOM-1U-like module U6 has 9 segmented thermal pads all numbered "41" on GND,
    # plus 9 segmented pads numbered "42" on an otherwise single-pin net `EP_ISOLATED`.
    u6_pads = [
        PcbPad("1", "u6_p1", "GND", 1, 100.0, 100.0, 30.0, 20.0),
        PcbPad("2", "u6_p2", "VDD3V3", 1, 100.0, 140.0, 30.0, 20.0),
    ]
    for idx in range(9):
        u6_pads.append(
            PcbPad(
                "41",
                f"u6_ep_{idx}",
                "GND",
                1,
                200.0 + (idx % 3) * 40.0,
                200.0 + (idx // 3) * 40.0,
                32.0,
                32.0,
            )
        )
        u6_pads.append(
            PcbPad(
                "42",
                f"u6_iso_{idx}",
                "EP_ISOLATED",
                1,
                350.0 + (idx % 3) * 20.0,
                200.0 + (idx // 3) * 20.0,
                16.0,
                16.0,
            )
        )

    r1_pads = [
        PcbPad("1", "r1_1", "VDD3V3", 1, 450.0, 140.0, 24.0, 24.0),
        PcbPad("2", "r1_2", "GND", 1, 500.0, 140.0, 24.0, 24.0),
    ]
    # 0-ohm strap R2 has both distinct pins (1 and 2) on GND: must preserve both distinct pins!
    r2_pads = [
        PcbPad("1", "r2_1", "GND", 1, 450.0, 240.0, 24.0, 24.0),
        PcbPad("2", "r2_2", "GND", 1, 500.0, 240.0, 24.0, 24.0),
    ]

    pcb = ParsedPcb(
        title="ESP32_SegEPAD",
        uuid="seg_epad",
        board_bbox=(0.0, 0.0, 800.0, 600.0),
        board_outline=[(0.0, 0.0), (800.0, 0.0), (800.0, 600.0), (0.0, 600.0)],
        cutouts=[],
        layers={1: {"layerName": "TopLayer"}, 2: {"layerName": "BottomLayer"}},
        nets={"GND", "VDD3V3", "EP_ISOLATED"},
        components={
            "U6": PcbComponent("u6", "U6", 1, 200.0, 200.0, 0.0, mpn="ESP32-S3-WROOM-1U", pads=u6_pads),
            "R1": PcbComponent("r1", "R1", 1, 475.0, 140.0, 0.0, value="10k", pads=r1_pads),
            "R2": PcbComponent("r2", "R2", 1, 475.0, 240.0, 0.0, value="0R", pads=r2_pads),
        },
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )

    enet = {
        "components": {
            "u6_a": {
                "props": {"Designator": "U6"},
                "pinInfoMap": {
                    "1": {"net": "GND"},
                    "2": {"net": "VDD3V3"},
                    "41": {"net": "GND"},
                    "42": {"net": "EP_ISOLATED"},
                },
            },
            # Simulate duplicate multi-unit schematic record repeating pin 41 on GND
            "u6_b": {
                "props": {"Designator": "U6"},
                "pinInfoMap": {"41": {"net": "GND"}},
            },
            "r1": {
                "props": {"Designator": "R1"},
                "pinInfoMap": {"1": {"net": "VDD3V3"}, "2": {"net": "GND"}},
            },
            "r2": {
                "props": {"Designator": "R2"},
                "pinInfoMap": {"1": {"net": "GND"}, "2": {"net": "GND"}},
            },
        }
    }

    non_polar = {"R1", "R2"}
    s1_groups = _build_net_groups_from_enet(enet, non_polar)
    s2_groups = _build_net_groups_from_pcb(pcb, non_polar)

    assert s1_groups == s2_groups
    assert s2_groups["GND"].count("U6.41") == 1
    assert s2_groups["GND"].count("R2.*") == 2
    assert "EP_ISOLATED" not in s1_groups
    assert "EP_ISOLATED" not in s2_groups

    rep = verify_tapeout_package(pcb, enet, fab=None)
    s1_s2_codes = {f["code"] for f in rep["findings"] if f["code"].startswith("S1_S2_")}
    assert s1_s2_codes == set(), rep["findings"]

    # Negative check 1: severing U6.2 into a single-pin net triggers S1_S2_EXTRA_PCB_NET
    enet_orphan = json.loads(json.dumps(enet))
    enet_orphan["components"]["u6_a"]["pinInfoMap"]["2"]["net"] = "WRONG_NET"
    rep_orphan = verify_tapeout_package(pcb, enet_orphan, fab=None)
    assert any(f["code"] == "S1_S2_EXTRA_PCB_NET" for f in rep_orphan["findings"])

    # Negative check 2: moving U6.2 onto GND triggers S1_S2_TOPOLOGY_MISMATCH
    enet_bad = json.loads(json.dumps(enet))
    enet_bad["components"]["u6_a"]["pinInfoMap"]["2"]["net"] = "GND"
    rep_bad = verify_tapeout_package(pcb, enet_bad, fab=None)
    assert any(f["code"] == "S1_S2_TOPOLOGY_MISMATCH" for f in rep_bad["findings"])


# ---------------------------------------------------------------------------
# B.1. artwork_lvs.py (S3 P1-13 + S5 PP-04): G36/G37 POLY pad coverage
# ---------------------------------------------------------------------------


def test_s3_s5_poly_pad_g36_g37_coverage_and_shifted_flash_detection() -> None:
    # 1) WSON-10 polygon EPAD `U18.11` (2.0 x 1.6 mm at (10, 10) mm) drawn as G36/G37 region
    #    with 4 thermal via D03 flashes at +/-0.4065 mm (~0.5749 mm from center) -> 0 false offset!
    #    PLUS M3 mounting hole `H1` with an annular G36/G37 ring pad (5.0 x 5.0 mm at (20, 10) mm,
    #    hollow central hole cleared by %LPC*%) and surrounding stitching vias at 0.6466 mm -> 0 false offset!
    #    PLUS standard SMD pad `R1.1` (0.6 x 0.6 mm at (5, 10) mm) on SIG with exact D03 flash.
    pcb = ParsedPcb(
        title="PolyPadLvs",
        uuid="poly_lvs",
        board_bbox=(0.0, 0.0, 30.0 * MM_TO_MIL, 20.0 * MM_TO_MIL),
        board_outline=[],
        cutouts=[],
        layers={1: {"layerName": "TopLayer"}, 2: {"layerName": "BottomLayer"}},
        nets={"GND", "SIG"},
        components={
            "U18": PcbComponent(
                "u18", "U18", 1, 10.0 * MM_TO_MIL, 10.0 * MM_TO_MIL, 0.0,
                pads=[
                    PcbPad("11", "u18_11", "GND", 1, 10.0 * MM_TO_MIL, 10.0 * MM_TO_MIL, 2.0 * MM_TO_MIL, 1.6 * MM_TO_MIL),
                ],
            ),
            "H1": PcbComponent(
                "h1", "H1", 1, 20.0 * MM_TO_MIL, 10.0 * MM_TO_MIL, 0.0,
                pads=[
                    PcbPad("1", "h1_1", "GND", 1, 20.0 * MM_TO_MIL, 10.0 * MM_TO_MIL, 5.0 * MM_TO_MIL, 5.0 * MM_TO_MIL),
                ],
            ),
            "R1": PcbComponent(
                "r1", "R1", 1, 5.0 * MM_TO_MIL, 10.0 * MM_TO_MIL, 0.0,
                pads=[
                    PcbPad("1", "r1_1", "SIG", 1, 5.0 * MM_TO_MIL, 10.0 * MM_TO_MIL, 0.6 * MM_TO_MIL, 0.6 * MM_TO_MIL),
                    PcbPad("2", "r1_2", "GND", 1, 5.0 * MM_TO_MIL, 13.0 * MM_TO_MIL, 0.6 * MM_TO_MIL, 0.6 * MM_TO_MIL),
                ],
            ),
        },
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )

    via_pts_u18 = [
        (10.0 - 0.4065, 10.0 - 0.4065),
        (10.0 + 0.4065, 10.0 - 0.4065),
        (10.0 - 0.4065, 10.0 + 0.4065),
        (10.0 + 0.4065, 10.0 + 0.4065),
    ]
    # Stitching vias around H1 at 0.6466 mm (and outer ring)
    via_pts_h1 = [(20.0 + 0.6466, 10.0), (20.0 - 0.6466, 10.0), (20.0, 10.0 + 0.6466), (20.0, 10.0 - 0.6466)]
    r1_gnd_via = (5.0, 13.0)

    top_lines = [
        # U18.11 WSON-10 polygon EPAD (G36/G37 dark region)
        _rect_g36(9.0, 9.2, 11.0, 10.8),
        # H1 annular mounting pad: 5x5 mm G36/G37 dark region with central 0.8 mm %LPC*% hole
        _rect_g36(17.5, 7.5, 22.5, 12.5),
        "%LPC*%",
        "D14*",
        f"X{_gcoord(20.0)}Y{_gcoord(10.0)}D03*",
        "%LPD*%",
        # Thermal via D03 flashes inside U18.11 (~0.5749 mm offset from center)
        "D10*",
        *[f"X{_gcoord(vx)}Y{_gcoord(vy)}D03*" for vx, vy in via_pts_u18],
        # Stitching via D03 flashes on H1 (0.6466 mm offset from center)
        "D10*",
        *[f"X{_gcoord(vx)}Y{_gcoord(vy)}D03*" for vx, vy in via_pts_h1],
        # Standard R1.1 (SIG) & R1.2 (GND) flashes
        "D12*",
        f"X{_gcoord(5.0)}Y{_gcoord(10.0)}D03*",
        f"X{_gcoord(5.0)}Y{_gcoord(13.0)}D03*",
    ]
    # Bottom solid GND plane unifying U18.11, H1, and R1.2 through plated drills
    bot_lines = [_rect_g36(2.0, 2.0, 26.0, 16.0)]

    def _run_lvs(t_lines: list[str], b_lines: list[str]) -> list[dict]:
        top_g = parse_rs274x_gerber(_make_gerber(t_lines, extra_aps=["%ADD14C,0.8000*%"]), 1, "Top.GTL")
        bot_g = parse_rs274x_gerber(_make_gerber(b_lines), 2, "Bot.GBL")
        drills = parse_excellon_drill(_make_drl([*via_pts_u18, *via_pts_h1, r1_gnd_via], (1, 2)), "PTH.DRL")
        fab = FabPackage(copper_layers={1: top_g, 2: bot_g}, drills=drills, source_kind="external_unbound")
        _res, findings, cu = lvs_inspect(pcb, fab)
        assert cu is not None, _res
        return findings

    clean_findings = _run_lvs(top_lines, bot_lines)
    assert clean_findings == [], clean_findings

    # Negative 1: shift standard R1.1 D03 flash by +0.22 mm (no G36/G37 region) -> MUST emit ARTWORK_PAD_OFFSET!
    shifted_r1_1 = [
        line.replace(f"X{_gcoord(5.0)}Y{_gcoord(10.0)}D03*", f"X{_gcoord(5.22)}Y{_gcoord(10.0)}D03*")
        for line in top_lines
    ]
    f_shift1 = _run_lvs(shifted_r1_1, bot_lines)
    assert any(f["code"] == "ARTWORK_PAD_OFFSET" and f["ref"] == "R1.1" for f in f_shift1), f_shift1

    # Negative 2: standard R1.2 pad inside a large board-wide solid G36/G37 GND pour, with its matching
    #             single 0.6x0.6 mm D03 flash shifted by +0.22 mm -> MUST STILL emit ARTWORK_PAD_OFFSET!
    shifted_r1_2_in_pour = [
        _rect_g36(2.0, 11.0, 8.0, 15.0),  # 6x4 mm = 24 mm^2 pour (> 4x 0.36 mm^2 pad area)
        *[
            line.replace(f"X{_gcoord(5.0)}Y{_gcoord(13.0)}D03*", f"X{_gcoord(5.22)}Y{_gcoord(13.0)}D03*")
            for line in top_lines
        ],
    ]
    f_shift2 = _run_lvs(shifted_r1_2_in_pour, bot_lines)
    assert any(f["code"] == "ARTWORK_PAD_OFFSET" and f["ref"] == "R1.2" for f in f_shift2), f_shift2

    # Negative 3: %LPC*% clear wipes out U18.11 copper completely -> MUST emit ARTWORK_PAD_NO_COPPER!
    cleared_u18 = [
        *top_lines,
        "%LPC*%",
        _rect_g36(8.5, 8.5, 11.5, 11.5),
        "%LPD*%",
    ]
    f_clear = _run_lvs(cleared_u18, bot_lines)
    assert any(f["code"] == "ARTWORK_PAD_NO_COPPER" and f["ref"] == "U18.11" for f in f_clear), f_clear


# ---------------------------------------------------------------------------
# B.2. artwork_lvs.py (S3): multi-layer 3D-stitched split-ground plane continuity
# ---------------------------------------------------------------------------


def test_s3_multilayer_3d_stitched_split_ground_planes() -> None:
    # 5-copper-layer stack (Top=1, L15=GND split, L18=GND split, L22=GND unified, Bot=2)
    # modeling a 10L mixed-signal board where L15 & L18 are intentionally split into left/right
    # GND islands and unified into one 3D connected component by L22 + plated stitching vias.
    v_left = (4.0, 5.0)
    v_right = (14.0, 5.0)
    pcb = ParsedPcb(
        title="SplitGnd10L",
        uuid="split_gnd",
        board_bbox=(0.0, 0.0, 20.0 * MM_TO_MIL, 10.0 * MM_TO_MIL),
        board_outline=[],
        cutouts=[],
        layers={
            1: {"layerName": "TopLayer"},
            15: {"layerName": "Inner1_GND"},
            18: {"layerName": "Inner4_GND"},
            22: {"layerName": "Inner8_GND"},
            2: {"layerName": "BottomLayer"},
        },
        nets={"GND"},
        components={
            "J1": PcbComponent(
                "j1", "J1", 1, v_left[0] * MM_TO_MIL, v_left[1] * MM_TO_MIL, 0.0,
                pads=[PcbPad("1", "j1_1", "GND", 1, v_left[0] * MM_TO_MIL, v_left[1] * MM_TO_MIL, 0.8 * MM_TO_MIL, 0.8 * MM_TO_MIL)],
            ),
            "J2": PcbComponent(
                "j2", "J2", 1, v_right[0] * MM_TO_MIL, v_right[1] * MM_TO_MIL, 0.0,
                pads=[PcbPad("1", "j2_1", "GND", 1, v_right[0] * MM_TO_MIL, v_right[1] * MM_TO_MIL, 0.8 * MM_TO_MIL, 0.8 * MM_TO_MIL)],
            ),
        },
        tracks=[],
        vias=[
            PcbVia("vg1", "GND", v_left[0] * MM_TO_MIL, v_left[1] * MM_TO_MIL, 12.0, 24.0),
            PcbVia("vg2", "GND", v_right[0] * MM_TO_MIL, v_right[1] * MM_TO_MIL, 12.0, 24.0),
        ],
        regions=[],
        pours=[
            PcbPour("p15", "GND", 15, "POUR_L2_SOLID_GND", (0.0, 0.0, 20.0 * MM_TO_MIL, 10.0 * MM_TO_MIL)),
            PcbPour("p18", "GND", 18, "POUR_L5_SOLID_GND", (0.0, 0.0, 20.0 * MM_TO_MIL, 10.0 * MM_TO_MIL)),
            PcbPour("p22", "GND", 22, "POUR_L9_SOLID_GND", (0.0, 0.0, 20.0 * MM_TO_MIL, 10.0 * MM_TO_MIL)),
        ],
        poured_count=3,
        silk_texts=[],
    )

    via_flashes = [
        "D11*",
        f"X{_gcoord(v_left[0])}Y{_gcoord(v_left[1])}D03*",
        f"X{_gcoord(v_right[0])}Y{_gcoord(v_right[1])}D03*",
    ]
    split_plane = [_rect_g36(1.0, 1.0, 8.0, 9.0), _rect_g36(11.0, 1.0, 18.0, 9.0)]
    solid_plane = [_rect_g36(1.0, 1.0, 18.0, 9.0)]

    def _run_stack(l15_lines: list[str], l18_lines: list[str], l22_lines: list[str]) -> list[dict]:
        cu_layers = {
            1: parse_rs274x_gerber(_make_gerber(via_flashes), 1, "Top.GTL"),
            15: parse_rs274x_gerber(_make_gerber(l15_lines), 15, "Inner1.G1"),
            18: parse_rs274x_gerber(_make_gerber(l18_lines), 18, "Inner4.G4"),
            22: parse_rs274x_gerber(_make_gerber(l22_lines), 22, "Inner8.G8"),
            2: parse_rs274x_gerber(_make_gerber(via_flashes), 2, "Bot.GBL"),
        }
        drills = parse_excellon_drill(_make_drl([v_left, v_right], (1, 5)), "PTH.DRL")
        fab = FabPackage(copper_layers=cu_layers, drills=drills, source_kind="external_unbound")
        _res, findings, cu = lvs_inspect(pcb, fab)
        assert cu is not None, _res
        return findings

    # Positive: L15 & L18 split into 2 GND islands each, unified in 3D via L22 -> 0 errors!
    ok_findings = _run_stack(split_plane, split_plane, solid_plane)
    assert ok_findings == [], ok_findings

    # Negative 1: L22 is ALSO split (genuinely floating right island, 2 separate 3D components!)
    #             -> MUST flag FAB_PLANE_DISCONNECTED + ARTWORK_OPEN!
    float_findings = _run_stack(split_plane, split_plane, split_plane)
    assert any(f["code"] == "FAB_PLANE_DISCONNECTED" and f["layer"] == 15 for f in float_findings), float_findings
    assert any(f["code"] == "FAB_PLANE_DISCONNECTED" and f["layer"] == 18 for f in float_findings), float_findings
    assert any(f["code"] == "ARTWORK_OPEN" for f in float_findings), float_findings

    # Negative 2: L18 is flash-only (no regions/segments at all) even though L22 connects vias in 3D
    #             -> MUST STILL flag FAB_PLANE_DISCONNECTED on L18!
    flash_only_findings = _run_stack(split_plane, via_flashes, solid_plane)
    assert any(f["code"] == "FAB_PLANE_DISCONNECTED" and f["layer"] == 18 for f in flash_only_findings), flash_only_findings
    assert not any(f["code"] == "FAB_PLANE_DISCONNECTED" and f["layer"] == 15 for f in flash_only_findings)


# ---------------------------------------------------------------------------
# C.1. pcb_audit.py (S3 P1-1): dynamic multi-layer P17 inner copper layers
# ---------------------------------------------------------------------------


def test_s3_p17_dynamic_multilayer_10l_12l_inner_copper_islands() -> None:
    def _make_nl_pcb(n_layers: int, frag_lid: int, *, sig_lid: int | None = None) -> ParsedPcb:
        layers: dict[int, dict[str, object]] = {
            1: {"layerName": "TopLayer"},
            2: {"layerName": "BottomLayer"},
        }
        for idx in range(1, n_layers - 1):
            lid = 14 + idx
            name = f"Inner{idx}_SIG" if lid == sig_lid else f"Inner{idx}_GND"
            layers[lid] = {"layerName": name}
        # 4 stitched GND islands on `frag_lid` (each has a GND via so n_dead=0, n_unst=0 -> only n_isl>2 triggers!)
        islands: list[PouredIsland] = []
        vias: list[PcbVia] = []
        for i in range(4):
            x0 = 100.0 + i * 300.0
            islands.append(
                PouredIsland(
                    pour_id=f"p_{frag_lid}",
                    pour_name=f"POUR_L{frag_lid}_GND",
                    net="GND",
                    layer_id=frag_lid,
                    bbox=(x0, 100.0, x0 + 200.0, 500.0),
                    polygon=[(x0, 100.0), (x0 + 200.0, 100.0), (x0 + 200.0, 500.0), (x0, 500.0)],
                    width_mil=200.0,
                    height_mil=400.0,
                    area_sq_mil=80000.0,
                )
            )
            vias.append(PcbVia(f"vg_{i}", "GND", x0 + 100.0, 300.0, 8.0, 14.0))
        tracks: list[PcbTrack] = []
        if sig_lid is not None:
            tracks.append(PcbTrack("ts1", "BUS_D0", sig_lid, 50.0, 200.0, 1200.0, 200.0, 5.0))
        return ParsedPcb(
            title=f"P17_{n_layers}L",
            uuid=f"p17_{n_layers}",
            board_bbox=(0.0, 0.0, 1600.0, 800.0),
            board_outline=[(0.0, 0.0), (1600.0, 0.0), (1600.0, 800.0), (0.0, 800.0)],
            cutouts=[],
            layers=layers,
            nets={"GND", "BUS_D0"},
            components={},
            tracks=tracks,
            vias=vias,
            regions=[],
            pours=[PcbPour(f"p_{frag_lid}", "GND", frag_lid, f"POUR_L{frag_lid}_GND", (0.0, 0.0, 1600.0, 800.0))],
            poured_count=4,
            silk_texts=[],
            poured_islands=islands,
        )

    # 10L board: fragmented GND plane on L22 (Inner8, previously ignored by hardcoded {15, 18}) -> MUST flag!
    rep10 = audit_pcb_geometry(_make_nl_pcb(10, frag_lid=22))
    assert any(
        f["gate"] == "P17_POUR_COPPER_ISLANDS" and f["item"].startswith("L22:") and "fragmented into 4 islands" in f["msg"]
        for f in rep10["findings"]
    ), rep10["findings"]

    # 12L board: fragmented GND plane on L24 (Inner10) -> MUST flag!
    rep12 = audit_pcb_geometry(_make_nl_pcb(12, frag_lid=24))
    assert any(
        f["gate"] == "P17_POUR_COPPER_ISLANDS" and f["item"].startswith("L24:") and "fragmented into 4 islands" in f["msg"]
        for f in rep12["findings"]
    ), rep12["findings"]

    # Inner routed signal layer L16 (Inner2_SIG) with coplanar stitched GND fill -> MUST NOT falsely flag solid GND split!
    rep_sig = audit_pcb_geometry(_make_nl_pcb(10, frag_lid=16, sig_lid=16))
    assert not any(f["gate"] == "P17_POUR_COPPER_ISLANDS" for f in rep_sig["findings"]), rep_sig["findings"]


# ---------------------------------------------------------------------------
# C.2. pcb_audit.py (S1 PP-NEW-15, S5 PP-14): SMPS Buck output cap exemption
# ---------------------------------------------------------------------------


def test_s1_s5_p14_smps_buck_output_cap_exemption() -> None:
    pcb = ParsedPcb(
        title="BuckDecapTest",
        uuid="buck_p14",
        board_bbox=(0.0, 0.0, 2200.0, 1200.0),
        board_outline=[(0.0, 0.0), (2200.0, 0.0), (2200.0, 1200.0), (0.0, 1200.0)],
        cutouts=[],
        layers={
            1: {"layerName": "TopLayer"},
            2: {"layerName": "BottomLayer"},
            15: {"layerName": "Inner1_GND"},
            16: {"layerName": "Inner2_PWR"},
        },
        nets={"VCC_3V3", "GND", "SW_NODE"},
        components={
            "U1": PcbComponent(
                "u1", "U1", 1, 200.0, 500.0, 0.0,
                pads=[
                    PcbPad("1", "u1_1", "VCC_3V3", 1, 200.0, 500.0, 20.0, 20.0),
                    PcbPad("2", "u1_2", "GND", 1, 240.0, 500.0, 20.0, 20.0),
                    PcbPad("3", "u1_3", "SIG_A", 1, 200.0, 540.0, 20.0, 20.0),
                    PcbPad("4", "u1_4", "SIG_B", 1, 240.0, 540.0, 20.0, 20.0),
                ],
            ),
            # Power inductor L1 far from MCU U1 (> 320 mil)
            "L1": PcbComponent(
                "l1", "L1", 1, 1100.0, 500.0, 0.0,
                pads=[
                    PcbPad("1", "l1_1", "SW_NODE", 1, 1050.0, 500.0, 40.0, 40.0),
                    PcbPad("2", "l1_2", "VCC_3V3", 1, 1150.0, 500.0, 40.0, 40.0),
                ],
            ),
            # LED1 must NOT be treated as a power inductor!
            "LED1": PcbComponent(
                "led1", "LED1", 1, 1750.0, 500.0, 0.0,
                pads=[
                    PcbPad("1", "led1_1", "VCC_3V3", 1, 1750.0, 500.0, 24.0, 24.0),
                    PcbPad("2", "led1_2", "GND", 1, 1790.0, 500.0, 24.0, 24.0),
                ],
            ),
            # 1) Buck output cap C10 within 80 mil (<= 160 mil) of L1.2 -> EXEMPT!
            "C10": PcbComponent(
                "c10", "C10", 1, 1250.0, 500.0, 0.0,
                pads=[
                    PcbPad("1", "c10_1", "VCC_3V3", 1, 1230.0, 500.0, 24.0, 24.0),
                    PcbPad("2", "c10_2", "GND", 1, 1270.0, 500.0, 24.0, 24.0),
                ],
            ),
            # 2) Stray cap C11 at 260 mil (> 160 mil) from L1.2 and > 320 mil from U1 -> MUST FLAG!
            "C11": PcbComponent(
                "c11", "C11", 1, 1430.0, 500.0, 0.0,
                pads=[
                    PcbPad("1", "c11_1", "VCC_3V3", 1, 1410.0, 500.0, 24.0, 24.0),
                    PcbPad("2", "c11_2", "GND", 1, 1450.0, 500.0, 24.0, 24.0),
                ],
            ),
            # 3) Cap C12 50 mil from LED1 (not an inductor!) and > 320 mil from U1 -> MUST FLAG!
            "C12": PcbComponent(
                "c12", "C12", 1, 1820.0, 500.0, 0.0,
                pads=[
                    PcbPad("1", "c12_1", "VCC_3V3", 1, 1800.0, 500.0, 24.0, 24.0),
                    PcbPad("2", "c12_2", "GND", 1, 1840.0, 500.0, 24.0, 24.0),
                ],
            ),
        },
        tracks=[],
        vias=[
            PcbVia("v1", "GND", 1290.0, 500.0, 12.1, 24.2),
            PcbVia("v2", "GND", 1470.0, 500.0, 12.1, 24.2),
            PcbVia("v3", "GND", 1860.0, 500.0, 12.1, 24.2),
        ],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )

    rep = audit_pcb_geometry(pcb)
    p14_items = [f["item"] for f in rep["findings"] if f["gate"] == "P14_DECAP_TOO_FAR"]
    assert not any(it.startswith("C10 ") for it in p14_items), p14_items
    assert any(it.startswith("C11 ") for it in p14_items), p14_items
    assert any(it.startswith("C12 ") for it in p14_items), p14_items
    assert rep["summary"]["decoupling_audit"]["smps_output_caps_exempted"] == 1


# ---------------------------------------------------------------------------
# C.3. pcb_audit.py: board_plan propagation for P18 & bga_vippo
# ---------------------------------------------------------------------------


def test_c3_board_plan_propagates_p18_and_bga_vippo(tmp_path: Path, monkeypatch) -> None:
    # 0.80 mm (31.5 mil) 8L BGA: default `bga_vippo=None` only auto-exempts 0.40..0.65 mm,
    # so `board_plan.bga_vippo=True` MUST be propagated for P4 exemption!
    pitch_mil = 0.80 * MM_TO_MIL
    cx, cy = 800.0, 800.0
    bga_pads: list[PcbPad] = []
    for r in range(8):
        for c in range(8):
            px = round(cx + (c - 3.5) * pitch_mil, 2)
            py = round(cy + (r - 3.5) * pitch_mil, 2)
            pnum = f"{'ABCDEFGH'[r]}{c + 1}"
            if (r, c) == (3, 3):
                net = "USB_DP"
            elif (r, c) == (3, 4):
                net = "USB_DN"
            else:
                net = f"BGA_{r}_{c}"
            bga_pads.append(PcbPad(pnum, f"b_{pnum}", net, 1, px, py, 14.0, 14.0))

    p_dp = next(p for p in bga_pads if p.net == "USB_DP")
    p_dn = next(p for p in bga_pads if p.net == "USB_DN")
    pcb = ParsedPcb(
        title="BgaVippoP18",
        uuid="bga_p18",
        board_bbox=(0.0, 0.0, 2000.0, 1600.0),
        board_outline=[(0.0, 0.0), (2000.0, 0.0), (2000.0, 1600.0), (0.0, 1600.0)],
        cutouts=[],
        layers={lid: {"layerName": f"L{lid}"} for lid in (1, 2, 15, 16, 17, 18, 19, 20)},
        nets={"USB_DP", "USB_DN", *(p.net for p in bga_pads)},
        components={
            "U1": PcbComponent("u1", "U1", 1, cx, cy, 0.0, footprint_name="BGA-64_P0.80", pads=bga_pads, bbox=(650.0, 650.0, 950.0, 950.0)),
            "J1": PcbComponent(
                "j1", "J1", 1, 1600.0, 800.0, 0.0,
                pads=[
                    PcbPad("1", "j1_1", "USB_DP", 1, 1600.0, 760.0, 20.0, 20.0),
                    PcbPad("2", "j1_2", "USB_DN", 1, 1600.0, 840.0, 20.0, 20.0),
                ],
            ),
        },
        # Deliberately wide-apart uncoupled traces so P18 triggers when board_plan is supplied
        tracks=[
            PcbTrack("t_dp", "USB_DP", 1, p_dp.x, p_dp.y, 1600.0, 200.0, 5.0),
            PcbTrack("t_dp2", "USB_DP", 1, 1600.0, 200.0, 1600.0, 760.0, 5.0),
            PcbTrack("t_dn", "USB_DN", 1, p_dn.x, p_dn.y, 1600.0, 1400.0, 5.0),
            PcbTrack("t_dn2", "USB_DN", 1, 1600.0, 1400.0, 1600.0, 840.0, 5.0),
        ],
        # VIPPO via centered inside U1 USB_DP ball pad (0.80 mm BGA)
        vias=[PcbVia("v_vippo", "USB_DP", p_dp.x, p_dp.y, 8.0, 14.0)],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )

    src = Source("https://example.com", "sec", "basis")
    bp = BoardPlan(
        stackup="JLC08161H-3313",
        fabrication=Fabrication(4.0, 4.0, 15.0, 8.0, 10.0, 3.0, src),
        anchors=(),
        proximity=(),
        nets=(),
        diff_pairs=(DiffPairPlan(pos="USB_DP", neg="USB_DN", width_mil=5.0, gap_mil=6.0),),
        bga_vippo=True,
    )

    # Without board_plan: 0.80 mm BGA VIPPO triggers P4 and P18 checks 0 pairs
    rep_no_plan = audit_pcb_geometry(pcb)
    assert any(f["gate"] == "P4_SMALL_SMD_VIA_IN_PAD" and f["item"].startswith("U1.") for f in rep_no_plan["findings"])
    assert rep_no_plan["summary"]["diff_pair_coupling_summary"]["pairs_checked"] == 0

    # With board_plan: P4 honors bga_vippo=True AND P18 evaluates USB_DP/USB_DN
    rep_with_plan = audit_pcb_geometry(pcb, board_plan=bp)
    assert not any(f["gate"] == "P4_SMALL_SMD_VIA_IN_PAD" for f in rep_with_plan["findings"])
    assert rep_with_plan["summary"]["diff_pair_coupling_summary"]["pairs_checked"] == 1
    assert any(f["gate"] == "P18_DIFF_PAIR_COUPLING" for f in rep_with_plan["findings"])

    # Also verify audit_pcb_file forwards pre-loaded `board_plan` cleanly
    from agent_eda_flow import pcb_audit as pcb_audit_mod

    monkeypatch.setattr(pcb_audit_mod, "load_project_docs", lambda _p: [])
    monkeypatch.setattr(pcb_audit_mod, "parse_pcb_from_docs", lambda _d, pcb_title=None: pcb)
    rep_file = audit_pcb_file(tmp_path / "dummy.eprj3", board_plan=bp)
    assert not any(f["gate"] == "P4_SMALL_SMD_VIA_IN_PAD" for f in rep_file["findings"])
    assert rep_file["summary"]["diff_pair_coupling_summary"]["pairs_checked"] == 1


# ---------------------------------------------------------------------------
# D. cli.py (S1..S5): --help escaping, --json ergonomics, pcb-audit --plan/DRC
# ---------------------------------------------------------------------------


def test_d_cli_tapeout_signoff_help_no_crash(capsys) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["tapeout-signoff", "--help"])
    assert exc.value.code == 0
    out = " ".join(capsys.readouterr().out.split())
    assert "100% recall check" in out
    assert "--json" in out


def test_d_cli_json_flags_and_pcb_audit_plan_drc_forwarding(tmp_path: Path, monkeypatch, capsys) -> None:
    # 1) signoff --json
    so_calls: list[dict] = []
    monkeypatch.setattr(
        cli,
        "run_signoff_file",
        lambda path, **kw: (so_calls.append({"path": path, **kw}) or {"passed": True, "ok": True}),
    )
    assert cli.main(["signoff", "--path", str(tmp_path), "--json"]) == 0
    assert len(so_calls) == 1
    assert json.loads(capsys.readouterr().out)["passed"] is True

    # 2) ground-stitch --json
    gs_calls: list[dict] = []
    monkeypatch.setattr(
        cli,
        "run_ground_stitch_file",
        lambda path, **kw: (gs_calls.append({"path": path, **kw}) or {"ok": True, "vias_added": 4}),
    )
    assert cli.main(["ground-stitch", "--path", str(tmp_path), "--json"]) == 0
    assert len(gs_calls) == 1
    assert json.loads(capsys.readouterr().out)["vias_added"] == 4

    # 3) tapeout-signoff --json
    tp_calls: list[dict] = []
    monkeypatch.setattr(
        cli,
        "run_tapeout_signoff_file",
        lambda path, **kw: (tp_calls.append({"path": path, **kw}) or {"verdict": "PASS", "exit_code": 0}),
    )
    assert cli.main(["tapeout-signoff", "--path", str(tmp_path), "--lvs-only", "--json"]) == 0
    assert len(tp_calls) == 1
    assert json.loads(capsys.readouterr().out)["verdict"] == "PASS"

    # 4) pcb-audit --plan + --include-eprj3-drc forwards BoardPlan & fabrication DRC options!
    plan_file = tmp_path / "board-plan.json"
    plan_file.write_text(
        json.dumps(
            {
                "schema": "agent-eda-flow/board-plan/v1",
                "stackup": "JLC08161H-3313",
                "bga_vippo": True,
                "fabrication": {
                    "min_track_mil": 3.5,
                    "copper_clearance_mil": 3.8,
                    "edge_clearance_mil": 12.0,
                    "min_drill_mil": 8.0,
                    "min_hole_gap_mil": 10.0,
                    "min_annular_ring_mil": 3.0,
                },
            }
        ),
        encoding="utf-8",
    )
    proj_dir = tmp_path / "proj_eprj3"
    proj_dir.mkdir()

    audit_calls: list[dict] = []
    drc_calls: list[dict] = []

    def _fake_audit(target, **kw):
        audit_calls.append({"target": target, **kw})
        return {"passed": True, "summary": {"error_count": 0}}

    def _fake_gates(edir, *, drc_options=None):
        drc_calls.append({"edir": edir, "drc_options": drc_options})
        return {"passed": True}

    monkeypatch.setattr(cli, "audit_pcb_file", _fake_audit)
    monkeypatch.setattr(cli, "run_full_eprj3_gates", _fake_gates)

    rc = cli.main(
        [
            "pcb-audit",
            "--path",
            str(proj_dir),
            "--plan",
            str(plan_file),
            "--include-eprj3-drc",
            "--json",
        ]
    )
    assert rc == 0
    parsed_out = json.loads(capsys.readouterr().out)
    assert parsed_out["passed"] is True
    assert len(audit_calls) == 1
    assert audit_calls[0]["board_plan"] is not None
    assert audit_calls[0]["board_plan"].bga_vippo is True
    assert audit_calls[0]["board_plan_path"] == plan_file
    assert len(drc_calls) == 1
    assert drc_calls[0]["drc_options"] == [
        "--routed",
        "--strict",
        "--min-track",
        "3.5",
        "--clearance",
        "3.8",
        "--edge",
        "12.0",
    ]
