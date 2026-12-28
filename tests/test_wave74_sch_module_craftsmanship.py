"""Wave 7.4 unit and end-to-end tests: schematic module boundary & craftsmanship gates
(`G_SCH18` dashed-border piercing, `G_SCH19` non-junction crossings & >=3-layer wrap-around loops)
and `sch-compose` cross-module semantic net-label decoupling + dual-side connector fanout.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from agent_eda_flow import cli, mcp_server
from agent_eda_flow.eprj3_parser import load_project_docs
from agent_eda_flow.sch_engine import audit_schematic_canvas
from agent_eda_flow.sch_ruler import SCHEMA, compose_schematic, compose_schematic_design

NODE = pytest.mark.skipif(not shutil.which("node"), reason="Node required for V4 writer")


def _fmt(rtype: str, ticket: int, rid: str | None, body: dict[str, Any] | None) -> str:
    head: dict[str, Any] = {"type": rtype, "ticket": ticket}
    if rid is not None:
        head["id"] = rid
    hs = json.dumps(head, ensure_ascii=False, separators=(",", ":"))
    if body is None:
        return f"{hs}|||"
    return f"{hs}||{json.dumps(body, ensure_ascii=False, separators=(',', ':'))}|"


def _write_synthetic_sch_project(
    proj_dir: Path,
    *,
    title: str = "01_SyntheticCraft",
    width: int = 1170,
    height: int = 825,
    extra_records: list[tuple[str, str | None, dict[str, Any] | None]],
    symbol_docs: list[tuple[str, list[tuple[str, str | None, dict[str, Any] | None]]]] | None = None,
) -> Path:
    """Create a minimal schema-valid `.eprj3` schematic directory for deterministic parser/auditor tests."""
    sch_dir = proj_dir / "sch" / "Schematic1"
    sch_dir.mkdir(parents=True, exist_ok=True)
    (proj_dir / "demo.eprj3").write_text("{}", encoding="utf-8")

    lines: list[str] = []
    t = 1
    for sym_uuid, sym_recs in symbol_docs or ():
        lines.append(_fmt("DOCHEAD", t, None, {"docType": "SYMBOL", "uuid": sym_uuid}))
        t += 1
        for rtype, rid, body in sym_recs:
            lines.append(_fmt(rtype, t, rid, body))
            t += 1

    lines.append(_fmt("DOCHEAD", t, None, {"docType": "SCH_PAGE", "uuid": "page_0001"}))
    t += 1
    lines.append(_fmt("META", t, None, {"title": title}))
    t += 1
    # Drawing frame component so width/height match `width x height`
    lines.append(
        _fmt(
            "COMPONENT",
            t,
            "frame_comp",
            {"x": 0, "y": 0, "rotation": 0, "attrs": {"DeviceName": "Drawing-Symbol_A4"}},
        )
    )
    t += 1
    for k, v in (("Width", str(width)), ("Height", str(height)), ("Size", "A4"), ("Title Block", "0")):
        lines.append(_fmt("ATTR", t, f"fa_{k}", {"parentId": "frame_comp", "key": k, "value": v}))
        t += 1

    for rtype, rid, body in extra_records:
        lines.append(_fmt(rtype, t, rid, body))
        t += 1

    (sch_dir / f"{title}.esch2").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return proj_dir


def _r_part(ref: str, value: str, n1: str, n2: str, *, sym: str = "RES", fp: str = "R0402") -> dict[str, Any]:
    return {
        "id": ref,
        "symbol": sym,
        "footprint": fp,
        "mpn": f"MPN_{ref}",
        "lcsc": "C25804",
        "value": value,
        "displayValue": True,
        "pins": {"1": n1, "2": n2},
    }


def _c_part(ref: str, value: str, n1: str, n2: str) -> dict[str, Any]:
    return _r_part(ref, value, n1, n2, sym="CAP", fp="C0402")


def _ic_part(ref: str, name: str, pins_def: list[dict[str, str]], pin_nets: dict[str, str]) -> dict[str, Any]:
    pads = [[p["num"], i * 20, 0, 12, 16] for i, p in enumerate(pins_def)]
    return {
        "id": ref,
        "symbol": {
            "name": name,
            "designator": "U" if ref.startswith("U") else "J",
            "pitch": 100,
            "halfW": 130,
            "pins": pins_def,
        },
        "footprint": {
            "name": f"FP_{ref}",
            "designator": "U" if ref.startswith("U") else "J",
            "pads": pads,
            "outline": [-30, -30, max(30, len(pins_def) * 20), 30],
        },
        "mpn": name,
        "lcsc": "C44377",
        "value": name,
        "pins": pin_nets,
    }


def test_g_sch18_detects_rect_and_poly_border_piercing_and_excludes_outer_and_colored_panels(tmp_path: Path) -> None:
    """G_SCH18 detects wires piercing black SHORT_DASH RECT & 4-edge POLY boxes (plus vertex-on-border bends),
    ignores outer frame borders & red/blue/off-sheet panels, and escalates only under strict_craftsmanship."""
    recs: list[tuple[str, str | None, dict[str, Any] | None]] = [
        # Outer drawing border (MUST be ignored)
        ("RECT", "outer_border", {"dotX1": 5, "dotY1": 5, "dotX2": 1165, "dotY2": 820, "strokeColor": "#000000", "strokeStyle": "SHORT_DASH"}),
        # Right-side off-sheet PCB layout panel (MUST be ignored)
        ("RECT", "offsheet_panel", {"dotX1": 1220, "dotY1": 100, "dotX2": 1520, "dotY2": 750, "strokeColor": "#000000", "strokeStyle": "SHORT_DASH"}),
        # Red & Blue dashed callout boxes (MUST be ignored)
        ("RECT", "red_panel", {"dotX1": 50, "dotY1": 50, "dotX2": 300, "dotY2": 200, "strokeColor": "#D60000", "strokeStyle": "SHORT_DASH"}),
        ("RECT", "blue_panel", {"dotX1": 350, "dotY1": 50, "dotX2": 600, "dotY2": 200, "strokeColor": "#0066CC", "strokeStyle": "SHORT_DASH"}),
        # Module Box 1 (black SHORT_DASH RECT)
        ("RECT", "mod1", {"dotX1": 40, "dotY1": 300, "dotX2": 340, "dotY2": 700, "strokeColor": "#000000", "strokeStyle": "SHORT_DASH"}),
        ("TEXT", "mod1_t", {"x": 55, "y": 680, "value": "01_左侧驱动模块", "color": "#AA00AA", "fontSize": 14, "align": "LEFT_TOP"}),
        # Module Box 2 (black SHORT_DASH RECT)
        ("RECT", "mod2", {"dotX1": 380, "dotY1": 300, "dotX2": 680, "dotY2": 700, "strokeColor": "#000000", "strokeStyle": "SHORT_DASH"}),
        ("TEXT", "mod2_t", {"x": 395, "y": 680, "value": "02_右侧保护模块", "color": "#AA00AA", "fontSize": 14, "align": "LEFT_TOP"}),
        # Module Box 3 (black SHORT_DASH 4-edge POLY)
        (
            "POLY",
            "mod3_poly",
            {
                "polygon": [[720, 300], [1040, 300], [1040, 700], [720, 700], [720, 300]],
                "strokeColor": "#000000",
                "strokeStyle": "SHORT_DASH",
            },
        ),
        ("TEXT", "mod3_t", {"x": 735, "y": 680, "value": "03_输出连接器模块", "color": "#AA00AA", "fontSize": 14, "align": "LEFT_TOP"}),
        # Wire 1: Long cross-module wire piercing Box 1 right border (340, 500) AND Box 2 left border (380, 500)
        ("WIRE", "w_pierce", {"zIndex": 10}),
        ("ATTR", "w_pierce_a", {"parentId": "w_pierce", "key": "AgentEDA Net", "value": "EDP_BL_EN_3V3", "valueVisible": False}),
        ("LINE", "l_p1", {"startX": 200, "startY": 500, "endX": 500, "endY": 500, "lineGroup": "w_pierce"}),
        # Wire 2: Vertex-on-border bend exiting Box 3 left edge at x=720 (inside x=800 -> border x=720 -> outside x=690)
        ("WIRE", "w_poly_bend", {"zIndex": 11}),
        ("ATTR", "w_poly_bend_a", {"parentId": "w_poly_bend", "key": "NET", "value": "HDMI0_TX2N_PORT", "valueVisible": False}),
        ("LINE", "l_pb1", {"startX": 800, "startY": 460, "endX": 720, "endY": 460, "lineGroup": "w_poly_bend"}),
        ("LINE", "l_pb2", {"startX": 720, "startY": 460, "endX": 720, "endY": 420, "lineGroup": "w_poly_bend"}),
        ("LINE", "l_pb3", {"startX": 720, "startY": 420, "endX": 690, "endY": 420, "lineGroup": "w_poly_bend"}),
        # Wire 3: Strictly internal wire inside Box 1 (MUST NOT trigger)
        ("WIRE", "w_local", {"zIndex": 12}),
        ("ATTR", "w_local_a", {"parentId": "w_local", "key": "AgentEDA Net", "value": "LOCAL_SIG", "valueVisible": False}),
        ("LINE", "l_loc", {"startX": 100, "startY": 400, "endX": 260, "endY": 400, "lineGroup": "w_local"}),
        # Wire 4: Crossing red_panel / blue_panel only (MUST NOT trigger because red/blue panels are excluded)
        ("WIRE", "w_colored", {"zIndex": 13}),
        ("ATTR", "w_colored_a", {"parentId": "w_colored", "key": "AgentEDA Net", "value": "COLORED_ONLY", "valueVisible": False}),
        ("LINE", "l_col", {"startX": 100, "startY": 120, "endX": 500, "endY": 120, "lineGroup": "w_colored"}),
    ]
    proj = _write_synthetic_sch_project(tmp_path / "g18_proj", extra_records=recs)

    # Default mode: warnings only, zero false breakage on passed / delivery_ready
    res_def = audit_schematic_canvas(proj, strict_opc=True, strict_visual=True, strict_craftsmanship=False)
    assert res_def["passed"] is True
    assert res_def["delivery_ready"] is True
    assert res_def["errors"] == []
    sc = res_def["summary"]["schematic_craftsmanship"]
    assert sc["total_module_boxes"] == 3
    assert sc["g_sch18_wire_border_crossings"] == 3
    assert sc["passed_craftsmanship"] is False

    g18_warns = [w for w in res_def["warnings"] if w["gate"] == "G_SCH18_WIRE_CROSSES_MODULE_BORDER"]
    assert len(g18_warns) == 3
    hit_pairs = {(w["net"], w["box_title"], tuple(w["crossing_xy"])) for w in g18_warns}
    assert ("EDP_BL_EN_3V3", "01_左侧驱动模块", (340.0, 500.0)) in hit_pairs
    assert ("EDP_BL_EN_3V3", "02_右侧保护模块", (380.0, 500.0)) in hit_pairs
    assert any(net == "HDMI0_TX2N_PORT" and title == "03_输出连接器模块" and xy[0] == 720.0 for net, title, xy in hit_pairs)
    assert all(w["net"] not in {"LOCAL_SIG", "COLORED_ONLY"} for w in g18_warns)
    assert all("语义网络标签" in w["suggestion"] for w in g18_warns)

    # Strict craftsmanship mode: escalates G_SCH18 to hard blockers
    res_strict = audit_schematic_canvas(proj, strict_opc=True, strict_visual=True, strict_craftsmanship=True)
    assert res_strict["passed"] is False
    assert res_strict["delivery_ready"] is False
    assert any(e["gate"] == "G_SCH18_WIRE_CROSSES_MODULE_BORDER" for e in res_strict["errors"])
    assert any(b.startswith("wire_border_crossings=") for b in res_strict["delivery_blockers"])


def test_g_sch19_non_junction_crossings_and_explicit_junction_exemption(tmp_path: Path) -> None:
    """G_SCH19 counts non-junction orthogonal crossings (>12 threshold) and exempts explicit JUNCTION dots."""
    # 4 horizontal wires x 4 vertical wires = 16 crossings
    base_recs: list[tuple[str, str | None, dict[str, Any] | None]] = []
    for i in range(4):
        wid = f"wh_{i}"
        y = 300 + i * 20
        base_recs.append(("WIRE", wid, {"zIndex": 10 + i}))
        base_recs.append(("ATTR", f"a_{wid}", {"parentId": wid, "key": "AgentEDA Net", "value": f"H_NET_{i}", "valueVisible": False}))
        base_recs.append(("LINE", f"l_{wid}", {"startX": 100, "startY": y, "endX": 400, "endY": y, "lineGroup": wid}))
    for j in range(4):
        wid = f"wv_{j}"
        x = 160 + j * 20
        base_recs.append(("WIRE", wid, {"zIndex": 20 + j}))
        base_recs.append(("ATTR", f"a_{wid}", {"parentId": wid, "key": "AgentEDA Net", "value": f"V_NET_{j}", "valueVisible": False}))
        base_recs.append(("LINE", f"l_{wid}", {"startX": x, "startY": 240, "endX": x, "endY": 440, "lineGroup": wid}))

    p_excess = _write_synthetic_sch_project(tmp_path / "g19_excess", extra_records=base_recs)
    aud_exc = audit_schematic_canvas(p_excess, strict_craftsmanship=True)
    assert aud_exc["passed"] is False
    assert aud_exc["sheets"][0]["non_junction_wire_crossings"] == 16
    assert aud_exc["sheets"][0]["wire_crossing_excess"] is True
    g19_errs = [e for e in aud_exc["errors"] if e["gate"] == "G_SCH19_WIRE_CROSSING_AND_LOOP_CLUTTER"]
    assert len(g19_errs) == 1
    assert g19_errs[0]["subkind"] == "excessive_non_junction_crossings"
    assert g19_errs[0]["crossing_count"] == 16

    # Adding 4 explicit JUNCTION dots drops non-junction count to 12 (at threshold -> PASS!)
    junc_recs = list(base_recs)
    for k in range(4):
        junc_recs.append(("JUNCTION", f"j_{k}", {"x": 160 + k * 20, "y": 300 + k * 20}))
    p_ok = _write_synthetic_sch_project(tmp_path / "g19_junc_ok", extra_records=junc_recs)
    aud_ok = audit_schematic_canvas(p_ok, strict_craftsmanship=True)
    assert aud_ok["sheets"][0]["non_junction_wire_crossings"] == 12
    assert aud_ok["sheets"][0]["wire_crossing_excess"] is False
    assert aud_ok["passed"] is True


def test_g_sch19_concentric_wrap_loops_around_esd_with_zero_false_positive_on_clean_ic(tmp_path: Path) -> None:
    """G_SCH19 catches >=3 concentric wrap-around loop layers on an ESD/connector and stays 0 on a clean fanout IC."""
    sym_uuid = "sym_esd10"
    sym_recs: list[tuple[str, str | None, dict[str, Any] | None]] = [
        ("META", None, {"title": "ESD5304D", "docType": 1}),
        ("RECT", "sr1", {"dotX1": -35, "dotY1": -30, "dotX2": 35, "dotY2": 30}),
    ]
    # 5 left pins (-45, y) & 5 right pins (+45, y)
    pin_ys = [20, 10, 0, -10, -20]
    for idx, py in enumerate(pin_ys, start=1):
        sym_recs.append(("PIN", f"pl_{idx}", {"x": -45, "y": py, "rotation": 0, "length": 10}))
        sym_recs.append(("ATTR", f"pln_{idx}", {"parentId": f"pl_{idx}", "key": "Pin Number", "value": str(idx), "valueVisible": True}))
        sym_recs.append(("ATTR", f"plm_{idx}", {"parentId": f"pl_{idx}", "key": "Pin Name", "value": f"IO{idx}", "valueVisible": True}))
        rnum = 11 - idx
        sym_recs.append(("PIN", f"pr_{rnum}", {"x": 45, "y": py, "rotation": 180, "length": 10}))
        sym_recs.append(("ATTR", f"prn_{rnum}", {"parentId": f"pr_{rnum}", "key": "Pin Number", "value": str(rnum), "valueVisible": True}))
        sym_recs.append(("ATTR", f"prm_{rnum}", {"parentId": f"pr_{rnum}", "key": "Pin Name", "value": f"NC{idx}", "valueVisible": True}))

    recs: list[tuple[str, str | None, dict[str, Any] | None]] = [
        # U_WRAP at (300, 400): wrapped by 2 rings above + 2 rings below (= 4 concentric layers!)
        ("COMPONENT", "c_wrap", {"x": 300, "y": 400, "rotation": 0}),
        ("ATTR", "cw_d", {"parentId": "c_wrap", "key": "Designator", "value": "U69", "x": 265, "y": 440, "valueVisible": True}),
        ("ATTR", "cw_s", {"parentId": "c_wrap", "key": "Symbol", "value": sym_uuid}),
        ("ATTR", "cw_m", {"parentId": "c_wrap", "key": "Manufacturer Part", "value": "ESD5304D"}),
        # U_CLEAN at (800, 400): clean left/right outward stubs only (ZERO wrap loops!)
        ("COMPONENT", "c_clean", {"x": 800, "y": 400, "rotation": 0}),
        ("ATTR", "cc_d", {"parentId": "c_clean", "key": "Designator", "value": "U70_CLEAN", "x": 765, "y": 440, "valueVisible": True}),
        ("ATTR", "cc_s", {"parentId": "c_clean", "key": "Symbol", "value": sym_uuid}),
        ("ATTR", "cc_m", {"parentId": "c_clean", "key": "Manufacturer Part", "value": "ESD5304D"}),
    ]

    # Add 4 concentric wrap-around loops around U69 (2 above at y=445/455, 2 below at y=355/345)
    wraps = [
        ("TX2P", 420, 445, 20),
        ("TX2N", 410, 455, 35),
        ("TX1P", 390, 355, 20),
        ("TX1N", 380, 345, 35),
    ]
    for net, py, wy, xoff in wraps:
        wid = f"w_{net}"
        lx, rx = 300 - 45, 300 + 45
        recs.append(("WIRE", wid, {"zIndex": 20}))
        recs.append(("ATTR", f"a_{wid}", {"parentId": wid, "key": "AgentEDA Net", "value": net, "valueVisible": False}))
        pts = [(lx, py), (lx - xoff, py), (lx - xoff, wy), (rx + xoff, wy), (rx + xoff, py), (rx, py)]
        for k, (a, b) in enumerate(zip(pts, pts[1:], strict=False)):
            recs.append(("LINE", f"l_{wid}_{k}", {"startX": a[0], "startY": a[1], "endX": b[0], "endY": b[1], "lineGroup": wid}))

    # Add clean outward stubs on U70_CLEAN
    for idx, py in enumerate((420, 410, 390, 380)):
        for side, sx0, sx1 in (("L", 755, 725), ("R", 845, 875)):
            wid = f"wc_{side}_{idx}"
            recs.append(("WIRE", wid, {"zIndex": 30}))
            recs.append(("ATTR", f"a_{wid}", {"parentId": wid, "key": "NET", "value": f"CLN_{idx}", "valueVisible": True}))
            recs.append(("LINE", f"l_{wid}", {"startX": sx0, "startY": py, "endX": sx1, "endY": py, "lineGroup": wid}))

    proj = _write_synthetic_sch_project(
        tmp_path / "g19_wrap",
        extra_records=recs,
        symbol_docs=[(sym_uuid, sym_recs)],
    )
    aud = audit_schematic_canvas(proj, strict_craftsmanship=True)
    assert aud["passed"] is False
    loops = aud["sheets"][0]["component_wrap_loops"]
    assert len(loops) == 1
    assert loops[0]["designator"] == "U69"
    assert loops[0]["above_layers"] == 2
    assert loops[0]["below_layers"] == 2
    assert loops[0]["tb_layers"] == 4
    assert set(loops[0]["nets"]) == {"TX2P", "TX2N", "TX1P", "TX1N"}


@NODE
def test_sch_compose_modules_cross_module_net_labels_and_dual_side_connector_e2e(tmp_path: Path) -> None:
    """`sch-compose` with `modules` + `cross_module_net_labels: true` + `dual_side_net_labels: true`
    produces intra-module direct wires, cross-module short semantic NET labels, dual-side connector/ESD
    clean fanout, ERC 0/0, and G_SCH1..19 ALL 0 even under --strict-opc --strict-visual --strict-craftsmanship!"""
    esd_pins = [
        {"num": "1", "name": "IO1", "side": "L"},
        {"num": "2", "name": "IO2", "side": "L"},
        {"num": "3", "name": "GND", "side": "L"},
        {"num": "4", "name": "IO3", "side": "L"},
        {"num": "5", "name": "IO4", "side": "L"},
        {"num": "10", "name": "NC1", "side": "R"},
        {"num": "9", "name": "NC2", "side": "R"},
        {"num": "8", "name": "GND", "side": "R"},
        {"num": "7", "name": "NC3", "side": "R"},
        {"num": "6", "name": "NC4", "side": "R"},
    ]
    usbc_pins = [
        {"num": "A1", "name": "GND", "side": "L"},
        {"num": "A4", "name": "VBUS", "side": "L"},
        {"num": "A2", "name": "TX2P", "side": "L"},
        {"num": "A3", "name": "TX2N", "side": "L"},
        {"num": "A5", "name": "CC1", "side": "L"},
        {"num": "A6", "name": "DP1", "side": "L"},
        {"num": "A7", "name": "DN1", "side": "L"},
        {"num": "B1", "name": "GND", "side": "R"},
        {"num": "B4", "name": "VBUS", "side": "R"},
        {"num": "B2", "name": "TX1P", "side": "R"},
        {"num": "B3", "name": "TX1N", "side": "R"},
        {"num": "B5", "name": "CC2", "side": "R"},
        {"num": "B6", "name": "DP2", "side": "R"},
        {"num": "B7", "name": "DN2", "side": "R"},
    ]
    spec = {
        "schema": SCHEMA,
        "name": "Wave74ModularTypeC",
        "sheets": 2,
        "sheetNames": ["01_TypeC高速接口", "02_主控PHY"],
        "frame": {"paper": "A3"},
        "cross_module_net_labels": True,
        "dual_side_net_labels": True,
        "power_rails": ["3V3_SYS", "VBUS_5V"],
        "gnd_rails": ["GND"],
        "parts": [
            _c_part("C1", "220nF", "SOC_TX2P", "HS_TX2P"),
            _c_part("C2", "220nF", "SOC_TX2N", "HS_TX2N"),
            _c_part("C3", "220nF", "SOC_TX1P", "HS_TX1P"),
            _c_part("C4", "220nF", "SOC_TX1N", "HS_TX1N"),
            _r_part("R1", "5.1k", "TYPEC_CC1", "GND"),
            _r_part("R2", "5.1k", "TYPEC_CC2", "GND"),
            _r_part("R3", "10k", "3V3_SYS", "INTRA_NODE"),
            _r_part("R4", "10k", "INTRA_NODE", "GND"),
            _ic_part(
                "U1",
                "ESD5304D",
                esd_pins,
                {
                    "1": "HS_TX2P", "2": "HS_TX2N", "3": "GND", "4": "HS_TX1P", "5": "HS_TX1N",
                    "10": "HS_TX2P", "9": "HS_TX2N", "8": "GND", "7": "HS_TX1P", "6": "HS_TX1N",
                },
            ),
            _ic_part(
                "USB1",
                "TYPE-C_14P",
                usbc_pins,
                {
                    "A1": "GND", "A4": "VBUS_5V", "A2": "HS_TX2P", "A3": "HS_TX2N",
                    "A5": "TYPEC_CC1", "A6": "OTG_DP", "A7": "OTG_DN",
                    "B1": "GND", "B4": "VBUS_5V", "B2": "HS_TX1P", "B3": "HS_TX1N",
                    "B5": "TYPEC_CC2", "B6": "OTG_DP", "B7": "OTG_DN",
                },
            ),
            _ic_part(
                "U_SOC",
                "RK3588_PHY",
                [
                    {"num": "1", "name": "TX2P", "side": "R"},
                    {"num": "2", "name": "TX2N", "side": "R"},
                    {"num": "3", "name": "TX1P", "side": "R"},
                    {"num": "4", "name": "TX1N", "side": "R"},
                    {"num": "5", "name": "DP", "side": "R"},
                    {"num": "6", "name": "DN", "side": "R"},
                    {"num": "7", "name": "GND", "side": "L"},
                ],
                {
                    "1": "SOC_TX2P", "2": "SOC_TX2N", "3": "SOC_TX1P", "4": "SOC_TX1N",
                    "5": "OTG_DP", "6": "OTG_DN", "7": "GND",
                },
            ),
        ],
        "modules": [
            {
                "sheet": 1,
                "title": "01_高速AC耦合电容阵",
                "row": 0,
                "col": 0,
                "items": [
                    {"type": "series_chain", "refs": ["C1"], "nets": ["SOC_TX2P", "HS_TX2P"]},
                    {"type": "series_chain", "refs": ["C2"], "nets": ["SOC_TX2N", "HS_TX2N"]},
                    {"type": "series_chain", "refs": ["C3"], "nets": ["SOC_TX1P", "HS_TX1P"]},
                    {"type": "series_chain", "refs": ["C4"], "nets": ["SOC_TX1N", "HS_TX1N"]},
                ],
            },
            {
                "sheet": 1,
                "title": "02_CC下拉与同框分压",
                "row": 1,
                "col": 0,
                "layout": "horizontal",
                "items": [
                    {"type": "series_chain", "refs": ["R1"], "nets": ["TYPEC_CC1", "GND"]},
                    {"type": "series_chain", "refs": ["R2"], "nets": ["TYPEC_CC2", "GND"]},
                    {"type": "divider", "top_ref": "R3", "bot_ref": "R4", "tap_side": "none"},
                ],
            },
            {
                "sheet": 1,
                "title": "03_穿通型ESD5304D",
                "row": 0,
                "col": 1,
                "items": [{"type": "ic_fanout", "ref": "U1", "stub_len": 20}],
            },
            {
                "sheet": 1,
                "title": "04_Type-C双排接口",
                "row": 0,
                "col": 2,
                "items": [{"type": "ic_fanout", "ref": "USB1", "stub_len": 20}],
            },
            {
                "sheet": 2,
                "title": "05_主控高速PHY",
                "items": [{"type": "ic_fanout", "ref": "U_SOC", "stub_len": 30}],
            },
        ],
    }
    emit_path = tmp_path / "composed.json"
    out_dir = tmp_path / "composed_proj"
    res = compose_schematic(spec, emit_design=emit_path, out=out_dir)

    assert res["ok"] is True
    assert res["erc"] == {"errors": 0, "warnings": 0}
    stats = res["compose_stats"]
    assert stats["cross_module_net_labels"] is True
    assert stats["labeled_stubs"] >= 18
    assert {"U1", "USB1"} <= set(stats["dual_side_decoupled_parts"])

    # Only cross-sheet nets use >>- OPC ports; same-sheet cross-module nets use clean short-stub NET labels!
    design = json.loads(emit_path.read_text(encoding="utf-8"))
    port_nets = {p["net"] for p in design["sch"]["ports"]}
    assert port_nets == {"SOC_TX2P", "SOC_TX2N", "SOC_TX1P", "SOC_TX1N", "OTG_DP", "OTG_DN"}
    labeled_wire_nets = {w["net"] for w in design["sch"]["wires"] if w.get("label") is True}
    assert {"HS_TX2P", "HS_TX2N", "HS_TX1P", "HS_TX1N", "TYPEC_CC1", "TYPEC_CC2"} <= labeled_wire_nets
    # Intra-module INTRA_NODE uses direct unlabeled solid wire (zero net-label soup!)
    intra_wires = [w for w in design["sch"]["wires"] if w["net"] == "INTRA_NODE"]
    assert intra_wires and all(w.get("label") is False for w in intra_wires)

    # Strict 19-gate audit (G_SCH1..19 ALL ZERO!)
    aud = audit_schematic_canvas(out_dir, strict_opc=True, strict_visual=True, strict_craftsmanship=True)
    assert aud["passed"] is True
    assert aud["delivery_ready"] is True
    assert aud["errors"] == []
    sc = aud["summary"]["schematic_craftsmanship"]
    assert sc["passed_craftsmanship"] is True
    assert sc["g_sch18_wire_border_crossings"] == 0
    assert sc["g_sch19_non_junction_wire_crossings"] == 0
    assert sc["g_sch19_component_wrap_loops"] == 0

    # Verify generated .esch2 actually has visible NET ATTRs for cross-module semantic labels
    docs = load_project_docs(out_dir)
    sh1_doc = next(d for d in docs if d.doc_type == "SCH_PAGE" and "01_" in str(d.records["META"][2].get("title")))
    vis_net_attrs = [
        b["value"]
        for _rid, (_t, rt, b) in sh1_doc.records.items()
        if rt == "ATTR" and b.get("key") == "NET" and b.get("valueVisible") is True
    ]
    assert vis_net_attrs.count("HS_TX2P") >= 3  # C1 + U1 left + U1 right + USB1 left


@NODE
def test_sch_compose_cross_module_mode_options_and_fail_fast_guards() -> None:
    """Verify explicit cross_module_mode='opc', conflicting blocks+modules guard, and intra-module unwired fail-fast."""
    parts = [
        _r_part("R1", "10k", "3V3_SYS", "LINK_AB"),
        _r_part("R2", "10k", "LINK_AB", "GND"),
    ]
    # 1. Both blocks and modules -> fail fast
    with pytest.raises(ValueError, match="either 'blocks' or 'modules'"):
        compose_schematic_design(
            {
                "schema": SCHEMA,
                "name": "BothErr",
                "parts": parts,
                "blocks": [{"sheet": 1, "title": "A", "items": [{"type": "place", "ref": "R1", "at": [0, 0], "auto_rails": True}]}],
                "modules": [{"sheet": 1, "title": "B", "items": [{"type": "place", "ref": "R2", "at": [0, 0], "auto_rails": True}]}],
            }
        )

    # 2. Invalid cross_module_mode -> fail fast
    with pytest.raises(ValueError, match="Unsupported cross_module_mode"):
        compose_schematic_design(
            {
                "schema": SCHEMA,
                "name": "BadMode",
                "cross_module_mode": "invalid_mode",
                "parts": parts,
                "modules": [{"sheet": 1, "title": "A", "items": [{"type": "series_chain", "refs": ["R1", "R2"], "nets": ["3V3_SYS", "LINK_AB", "GND"]}]}],
            }
        )

    # 3. Auto-decoupling placed parts across modules with default cross_module_net_labels=True
    design_lbl, stats_lbl = compose_schematic_design(
        {
            "schema": SCHEMA,
            "name": "PlaceCrossModLabel",
            "power_rails": ["3V3_SYS"],
            "gnd_rails": ["GND"],
            "parts": parts,
            "modules": [
                {"sheet": 1, "title": "ModA", "items": [{"type": "place", "ref": "R1", "at": [0, 0], "auto_rails": True}]},
                {"sheet": 1, "title": "ModB", "items": [{"type": "place", "ref": "R2", "at": [0, 0], "auto_rails": True}]},
            ],
        }
    )
    assert stats_lbl["labeled_stubs"] == 2
    assert design_lbl["sch"]["ports"] == []
    assert any(w["net"] == "LINK_AB" and w["label"] is True for w in design_lbl["sch"]["wires"])

    # 4. Explicit cross_module_mode='opc' emits OPC ports instead of labeled stubs
    design_opc, stats_opc = compose_schematic_design(
        {
            "schema": SCHEMA,
            "name": "PlaceCrossModOpc",
            "cross_module_mode": "opc",
            "power_rails": ["3V3_SYS"],
            "gnd_rails": ["GND"],
            "parts": parts,
            "modules": [
                {"sheet": 1, "title": "ModA", "items": [{"type": "series_chain", "refs": ["R1"], "nets": ["3V3_SYS", "LINK_AB"]}]},
                {"sheet": 1, "title": "ModB", "items": [{"type": "series_chain", "refs": ["R2"], "nets": ["LINK_AB", "GND"]}]},
            ],
        }
    )
    assert stats_opc["labeled_stubs"] == 0
    assert {p["net"] for p in design_opc["sch"]["ports"]} == {"LINK_AB"}

    # 5. Unwired INTRA-module pin still fails fast!
    with pytest.raises(ValueError, match="has unwired pin"):
        compose_schematic_design(
            {
                "schema": SCHEMA,
                "name": "UnwiredIntra",
                "power_rails": ["3V3_SYS"],
                "gnd_rails": ["GND"],
                "parts": parts,
                "modules": [
                    {
                        "sheet": 1,
                        "title": "SameMod",
                        "items": [
                            {"type": "place", "ref": "R1", "at": [0, 0], "auto_rails": True},
                            {"type": "place", "ref": "R2", "at": [120, 0], "auto_rails": True},
                        ],
                    }
                ],
            }
        )


def test_cli_and_mcp_strict_craftsmanship_flag_and_47_tool_freeze(tmp_path: Path, capsys) -> None:
    """CLI `sch-audit --strict-craftsmanship` and MCP `eda_sch_audit(strict_craftsmanship=True)` enforce
    G_SCH18/G_SCH19 while preserving the frozen 47-tool MCP surface."""
    assert len(mcp_server.TOOLS) == 47
    sch_audit_tool = next(t for t in mcp_server.TOOLS if t["name"] == "eda_sch_audit")
    assert "strict_craftsmanship" in sch_audit_tool["inputSchema"]["properties"]

    recs: list[tuple[str, str | None, dict[str, Any] | None]] = [
        ("RECT", "m1", {"dotX1": 40, "dotY1": 300, "dotX2": 340, "dotY2": 600, "strokeColor": "#000000", "strokeStyle": "SHORT_DASH"}),
        ("TEXT", "m1t", {"x": 55, "y": 580, "value": "M1", "color": "#AA00AA", "fontSize": 14, "align": "LEFT_TOP"}),
        ("WIRE", "w1", {"zIndex": 10}),
        ("ATTR", "w1a", {"parentId": "w1", "key": "AgentEDA Net", "value": "PIERCE_NET", "valueVisible": False}),
        ("LINE", "l1", {"startX": 200, "startY": 450, "endX": 500, "endY": 450, "lineGroup": "w1"}),
    ]
    proj = _write_synthetic_sch_project(tmp_path / "cli_g18", extra_records=recs)

    # CLI default mode -> exit 0, warning emitted
    rc_warn = cli.main(["sch-audit", "--path", str(proj), "--strict-opc", "--strict-visual", "--json"])
    assert rc_warn == 0
    out_warn = json.loads(capsys.readouterr().out)
    assert out_warn["summary"]["schematic_craftsmanship"]["g_sch18_wire_border_crossings"] == 1

    # CLI --strict-craftsmanship -> exit 2, error escalated
    rc_strict = cli.main(
        ["sch-audit", "--path", str(proj), "--strict-opc", "--strict-visual", "--strict-craftsmanship", "--json"]
    )
    assert rc_strict == 2
    out_strict = json.loads(capsys.readouterr().out)
    assert out_strict["passed"] is False
    assert any(e["gate"] == "G_SCH18_WIRE_CROSSES_MODULE_BORDER" for e in out_strict["errors"])

    # MCP eda_sch_audit dispatch
    mcp_res = mcp_server.dispatch_tool(
        "eda_sch_audit",
        {"project_path": str(proj), "strict_opc": True, "strict_visual": True, "strict_craftsmanship": True},
    )
    assert mcp_res["passed"] is False
    assert mcp_res["summary"]["schematic_craftsmanship"]["g_sch18_wire_border_crossings"] == 1
