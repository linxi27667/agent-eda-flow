"""Wave 7.6 cross-board upgrades: L010/D010 fixes, esd_column/butterfly_fanout,
via_pockets/prune_redundant/qfn_escape + P4 dam guard, guarded outer-layer GND pour,
47-MCP freeze & AGENTS.md 8 KiB budget.

100% self-contained synthetic tests (zero external private paths or live client calls).
"""

from __future__ import annotations

import json
import math
import shutil
from pathlib import Path

import pytest

from agent_eda_flow import cli, mcp_server
from agent_eda_flow.eprj3_bridge import run_eprj3_script
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbPour,
    PcbRegion,
    PcbTrack,
    PcbVia,
    load_project_docs,
    parse_pcb_from_docs,
)
from agent_eda_flow.manual_design import draw_pcb
from agent_eda_flow.pcb_audit import audit_pcb_file, audit_pcb_geometry
from agent_eda_flow.pcb_metrics import _is_octilinear_seg
from agent_eda_flow.pcb_ruler import (
    SUPPORTED_RULER_MODES,
    _BoardObstacleIndex,
    compute_power_fanout,
    compute_prune_redundant,
    compute_qfn_escape,
    compute_via_fence,
    compute_via_pockets,
    run_pcb_ruler,
)
from agent_eda_flow.sch_ruler import SCHEMA as SCH_SCHEMA
from agent_eda_flow.sch_ruler import compose_schematic

NODE = pytest.mark.skipif(shutil.which("node") is None, reason="Node.js required for eprj3 checks")
REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_6l_synthetic_pcb(
    *,
    components: dict[str, PcbComponent] | None = None,
    tracks: list[PcbTrack] | None = None,
    vias: list[PcbVia] | None = None,
    pours: list[PcbPour] | None = None,
    regions: list[PcbRegion] | None = None,
    cutout_polygons: list[list[tuple[float, float]]] | None = None,
    w: float = 2400.0,
    h: float = 1600.0,
) -> ParsedPcb:
    comps = components or {}
    trks = tracks or []
    vs = vias or []
    prs = pours or []
    nets = (
        {p.net for c in comps.values() for p in c.pads if p.net}
        | {t.net for t in trks if t.net}
        | {v.net for v in vs if v.net}
        | {pr.net for pr in prs if pr.net}
    )
    return ParsedPcb(
        title="Wave76Synth6L",
        uuid="pcb_wave76_synth",
        board_bbox=(0.0, 0.0, w, h),
        board_outline=[(0.0, 0.0), (w, 0.0), (w, h), (0.0, h)],
        cutouts=[],
        layers={
            1: {"layerId": 1, "layerName": "TopLayer", "use": True},
            2: {"layerId": 2, "layerName": "BottomLayer", "use": True},
            15: {"layerId": 15, "layerName": "GND02", "use": True},
            16: {"layerId": 16, "layerName": "S03", "use": True},
            17: {"layerId": 17, "layerName": "PWR04", "use": True},
            18: {"layerId": 18, "layerName": "GND05", "use": True},
        },
        nets=nets,
        components=comps,
        tracks=trks,
        vias=vs,
        regions=regions or [],
        pours=prs,
        poured_count=0,
        silk_texts=[],
        cutout_polygons=cutout_polygons or [],
    )


def _ic_part(ref: str, name: str, pins: list[dict], lcsc: str = "C5350875") -> dict:
    fp_pads = [
        {"num": str(p["num"]), "x": (idx - 1) * 50, "y": 0, "w": 24, "h": 40}
        for idx, p in enumerate(pins, start=1)
    ]
    return {
        "id": ref,
        "symbol": {"name": name, "pins": pins},
        "footprint": {"name": f"FP_{name}", "pads": fp_pads},
        "value": name,
        "mpn": name,
        "lcsc": lcsc,
        "pins": {str(p["num"]): str(p["net"]) for p in pins},
    }


# ---------------------------------------------------------------------------
# 1. eprj3.js L010 exact anchor fix + sch-compose esd_column & butterfly_fanout
# ---------------------------------------------------------------------------


@NODE
def test_eprj3_l010_zero_and_sch_compose_esd_column_butterfly_fanout(tmp_path: Path) -> None:
    spec = {
        "schema": SCH_SCHEMA,
        "name": "Wave76EsdButterfly",
        "sheets": 1,
        "sheetNames": ["01_高速接口与ESD防护"],
        "frame": {"paper": "A3"},
        "power_rails": ["VCC_3V3", "VBUS_5V"],
        "gnd_rails": ["GND"],
        "cross_module_net_labels": True,
        "parts": [
            _ic_part(
                "U1",
                "HOST_IF",
                [
                    {"num": "1", "name": "VCC", "side": "L", "net": "VCC_3V3"},
                    {"num": "2", "name": "GND", "side": "L", "net": "GND"},
                    {"num": "3", "name": "TX_P", "side": "R", "net": "HS_TX_P"},
                    {"num": "4", "name": "TX_N", "side": "R", "net": "HS_TX_N"},
                    {"num": "5", "name": "RX_P", "side": "R", "net": "HS_RX_P"},
                    {"num": "6", "name": "RX_N", "side": "R", "net": "HS_RX_N"},
                ],
                lcsc="C2040",
            ),
            _ic_part(
                "ESD1",
                "ESD5304D",
                [
                    {"num": "1", "name": "IO1", "side": "L", "net": "HS_TX_P"},
                    {"num": "2", "name": "IO2", "side": "L", "net": "HS_TX_N"},
                    {"num": "3", "name": "GND1", "side": "L", "net": "GND"},
                    {"num": "4", "name": "IO3", "side": "R", "net": "HS_TX_P"},
                    {"num": "5", "name": "IO4", "side": "R", "net": "HS_TX_N"},
                    {"num": "6", "name": "GND2", "side": "R", "net": "GND"},
                ],
            ),
            _ic_part(
                "ESD2",
                "ESD5304D",
                [
                    {"num": "1", "name": "IO1", "side": "L", "net": "HS_RX_P"},
                    {"num": "2", "name": "IO2", "side": "L", "net": "HS_RX_N"},
                    {"num": "3", "name": "GND1", "side": "L", "net": "GND"},
                    {"num": "4", "name": "IO3", "side": "R", "net": "HS_RX_P"},
                    {"num": "5", "name": "IO4", "side": "R", "net": "HS_RX_N"},
                    {"num": "6", "name": "GND2", "side": "R", "net": "GND"},
                ],
            ),
            _ic_part(
                "J1",
                "CONN_HS_8P",
                [
                    {"num": "1", "name": "VBUS", "side": "L", "net": "VBUS_5V"},
                    {"num": "2", "name": "TX_P", "side": "L", "net": "HS_TX_P"},
                    {"num": "3", "name": "TX_N", "side": "L", "net": "HS_TX_N"},
                    {"num": "4", "name": "GND1", "side": "L", "net": "GND"},
                    {"num": "5", "name": "VBUS2", "side": "R", "net": "VBUS_5V"},
                    {"num": "6", "name": "RX_P", "side": "R", "net": "HS_RX_P"},
                    {"num": "7", "name": "RX_N", "side": "R", "net": "HS_RX_N"},
                    {"num": "8", "name": "GND2", "side": "R", "net": "GND"},
                ],
                lcsc="C165948",
            ),
        ],
        "modules": [
            {
                "sheet": 1,
                "title": "01_主控接口输出",
                "items": [{"type": "ic_fanout", "ref": "U1", "stub_len": 30}],
            },
            {
                "sheet": 1,
                "title": "02_独立ESD防护分栏",
                "items": [{"type": "esd_column", "refs": ["ESD1", "ESD2"], "stub_len": 30, "gap_y": 50}],
            },
            {
                "sheet": 1,
                "title": "03_高速双排连接器蝴蝶扇出",
                "items": [{"type": "butterfly_fanout", "ref": "J1", "stub_len": 30, "stagger_step": 10}],
            },
        ],
    }

    spec_path = tmp_path / "compose.json"
    spec_path.write_text(json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8")
    out_dir = tmp_path / "sch_out"
    res = compose_schematic(spec_path, out=out_dir)

    assert res["canvas"]["delivery_ready"] is True
    assert res["canvas"]["errors"] == []
    assert res["erc"]["errors"] == 0 and res["erc"]["warnings"] == 0
    assert res["compose_stats"]["labeled_stubs"] >= 12

    # Critical Wave 7.6 L010 verification: lint-layout MUST score 100/100 with 0 L010!
    lint_res = run_eprj3_script("lint-layout", ["--dir", str(out_dir), "--json"])
    assert lint_res["ok"], lint_res["stderr"]
    lint_data = lint_res["data"]
    l010_hits = [
        f
        for sh in lint_data.get("sheets", [])
        for f in sh.get("findings", [])
        if f.get("code") == "L010"
    ]
    assert l010_hits == [], f"Unexpected L010 hits: {l010_hits}"
    assert lint_data["score"] == 100, lint_data


# ---------------------------------------------------------------------------
# 2. drc.js D010 SLOT pad annular ring fix (real USB-C TYPE-C-31-M-12 geometry)
# ---------------------------------------------------------------------------


@NODE
def test_drc_d010_slot_pad_no_false_positive_and_catches_undersized_slot(tmp_path: Path) -> None:
    src_demo = REPO_ROOT / "examples" / "case1-555-typec-breath-led" / "board_eprj3"
    ok_copy = tmp_path / "slot_ok"
    bad_copy = tmp_path / "slot_bad"
    shutil.copytree(src_demo, ok_copy)
    shutil.copytree(src_demo, bad_copy)

    def _inject_slot_pad(proj_dir: Path, pad_w: float, pad_h: float, hole_w: float, hole_h: float) -> None:
        epcb = next((proj_dir / "pcb").glob("*.epcb2"))
        lines = epcb.read_text(encoding="utf-8").splitlines()
        out_lines = []
        patched = False
        for line in lines:
            if not patched and '"type":"PAD"' in line and '"hole":' in line and "||" in line:
                h_s, rest = line.split("||", 1)
                tail = "|" if rest.endswith("|") else ""
                body = json.loads(rest[:-1] if tail else rest)
                # Authentic EasyEDA Pro SYS_LIB TYPE-C-31-M-12 axis-swapped SLOT shape
                body["layerId"] = 12
                body["hole"] = {"holeType": "SLOT", "width": hole_w, "height": hole_h}
                body["defaultPad"] = {"padType": "OVAL", "width": pad_w, "height": pad_h}
                out_lines.append(f"{h_s}||{json.dumps(body, separators=(',', ':'))}{tail}")
                patched = True
            else:
                out_lines.append(line)
        assert patched, "Failed to find a PAD record to mutate into a slotted pad"
        epcb.write_text("\n".join(out_lines) + "\n", encoding="utf-8")

    # Good USB-C slot: pad 47.244 x 78.74, slot 59.055 x 31.496 -> minor ring 7.87 mil, major ring 9.84 mil
    _inject_slot_pad(ok_copy, 47.244, 78.74, 59.055, 31.496)
    r_ok = run_eprj3_script("drc", ["--dir", str(ok_copy), "--json"])
    assert r_ok["ok"]
    d010_ok = [f for f in r_ok["data"]["findings"] if f["code"] == "D010"]
    assert d010_ok == [], f"False D010 on legal slotted pad: {d010_ok}"

    # Undersized slot: pad 36 x 64, slot 60 x 32 -> ring = 2.0 mil < 4.0 mil -> MUST still report D010!
    _inject_slot_pad(bad_copy, 36.0, 64.0, 60.0, 32.0)
    r_bad = run_eprj3_script("drc", ["--dir", str(bad_copy), "--json"])
    assert r_bad["ok"]
    d010_bad = [f for f in r_bad["data"]["findings"] if f["code"] == "D010"]
    assert len(d010_bad) >= 1, "Expected D010 warning on genuinely thin slotted pad"


# ---------------------------------------------------------------------------
# 3. via_pockets: single + paired + island polygon + exact obstacle verification
# ---------------------------------------------------------------------------


def test_via_pockets_single_paired_and_island_containment() -> None:
    u1 = PcbComponent(
        "c_u1",
        "U1",
        1,
        500.0,
        500.0,
        0.0,
        "QFN-16",
        pads=[PcbPad("1", "p1", "SIG_A", 1, 500.0, 500.0, 40.0, 40.0)],
        bbox=(470.0, 470.0, 530.0, 530.0),
    )
    pcb = _make_6l_synthetic_pcb(
        components={"U1": u1},
        tracks=[PcbTrack("t1", "SIG_X", 16, 400.0, 600.0, 900.0, 600.0, 6.0)],
        vias=[PcbVia("v1", "SIG_Y", 600.0, 500.0, 8.0, 14.0)],
        regions=[
            PcbRegion(
                region_id="r1",
                layer_id=12,
                prohibit_types=["VIA"],
                bbox=(700.0, 420.0, 780.0, 560.0),
                polygon=[(700.0, 420.0), (780.0, 420.0), (780.0, 560.0), (700.0, 560.0)],
                name="KEEP_NO_VIA",
            )
        ],
    )
    island = [[420.0, 420.0], [820.0, 420.0], [820.0, 680.0], [420.0, 680.0]]
    res = compute_via_pockets(
        {
            "bbox_mil": [400.0, 400.0, 850.0, 700.0],
            "layers": [1, 16],
            "stride_mil": 10.0,
            "via_od_mil": 14.0,
            "via_drill_mil": 8.0,
            "clearance_mil": 4.0,
            "inside_polygon": island,
            "polygon_margin_mil": 10.0,
            "near_mil": [500.0, 500.0],
            "find_pairs": True,
            "pair_min_pitch_mil": 18.5,
            "pair_max_pitch_mil": 24.0,
            "max_results": 120,
            "max_pairs": 40,
        },
        pcb=pcb,
    )
    assert res["mode"] == "via_pockets"
    assert res["summary"]["returned_single"] > 20
    assert res["summary"]["returned_pairs"] > 10

    obs = _BoardObstacleIndex(pcb)
    for pk in res["single_pockets"][:50]:
        vx, vy = pk["pos_mil"]
        assert 430.0 <= vx <= 810.0 and 430.0 <= vy <= 670.0
        assert obs.check_via("", vx, vy, 14.0, 8.0, clearance_mil=4.0, enforce_p4_dam=True) == []

    for pp in res["paired_pockets"][:20]:
        ax, ay = pp["via_a_mil"]
        bx, by = pp["via_b_mil"]
        d = math.hypot(bx - ax, by - ay)
        assert 18.4 <= d <= 24.1
        assert obs.check_via("", ax, ay, 14.0, 8.0, clearance_mil=4.0, enforce_p4_dam=True) == []
        assert obs.check_via("", bx, by, 14.0, 8.0, clearance_mil=4.0, enforce_p4_dam=True) == []


# ---------------------------------------------------------------------------
# 4. prune_redundant: zero-loss Union-Find pruning + diff/xtal/locked/pour safety
# ---------------------------------------------------------------------------


def test_prune_redundant_zero_loss_and_protections() -> None:
    u1 = PcbComponent(
        "c_u1",
        "U1",
        1,
        300.0,
        500.0,
        0.0,
        "QFN-16",
        pads=[
            PcbPad("1", "p1", "SIG_LOOP", 1, 300.0, 500.0, 20.0, 20.0),
            PcbPad("2", "p2", "USB_DP", 1, 300.0, 560.0, 20.0, 20.0),
            PcbPad("3", "p3", "USB_DN", 1, 300.0, 600.0, 20.0, 20.0),
            PcbPad("4", "p4", "SIG_LOCK", 1, 300.0, 700.0, 20.0, 20.0),
        ],
        bbox=(280.0, 480.0, 320.0, 720.0),
    )
    u2 = PcbComponent(
        "c_u2",
        "U2",
        1,
        700.0,
        500.0,
        0.0,
        "QFN-16",
        pads=[
            PcbPad("1", "p5", "SIG_LOOP", 1, 700.0, 500.0, 20.0, 20.0),
            PcbPad("2", "p6", "USB_DP", 1, 700.0, 560.0, 20.0, 20.0),
            PcbPad("3", "p7", "USB_DN", 1, 700.0, 600.0, 20.0, 20.0),
            PcbPad("4", "p8", "SIG_LOCK", 1, 700.0, 700.0, 20.0, 20.0),
        ],
        bbox=(680.0, 480.0, 720.0, 720.0),
    )
    tracks = [
        # Direct short link on SIG_LOOP (400 mil)
        PcbTrack("t_direct", "SIG_LOOP", 1, 300.0, 500.0, 700.0, 500.0, 5.0),
        # Redundant long detour branch (300 + 400 + 300 = 1000 mil!)
        PcbTrack("t_det1", "SIG_LOOP", 1, 300.0, 500.0, 300.0, 200.0, 5.0),
        PcbTrack("t_det2", "SIG_LOOP", 1, 300.0, 200.0, 700.0, 200.0, 5.0),
        PcbTrack("t_det3", "SIG_LOOP", 1, 700.0, 200.0, 700.0, 500.0, 5.0),
        # Dead dangling spur (150 mil)
        PcbTrack("t_spur", "SIG_LOOP", 1, 500.0, 500.0, 500.0, 650.0, 5.0),
        # Protected diff pair with an intentional redundant stub that MUST NOT be touched
        PcbTrack("t_dp_main", "USB_DP", 1, 300.0, 560.0, 700.0, 560.0, 4.0),
        PcbTrack("t_dp_extra", "USB_DP", 1, 500.0, 560.0, 500.0, 580.0, 4.0),
        PcbTrack("t_dn_main", "USB_DN", 1, 300.0, 600.0, 700.0, 600.0, 4.0),
        # Locked redundant track on SIG_LOCK MUST NOT be touched
        PcbTrack("t_lk_main", "SIG_LOCK", 1, 300.0, 700.0, 700.0, 700.0, 5.0),
        PcbTrack("t_lk_spur", "SIG_LOCK", 1, 500.0, 700.0, 500.0, 820.0, 5.0, locked=True),
    ]
    vias = [
        # Redundant via sitting on the dead spur of SIG_LOOP
        PcbVia("v_spur", "SIG_LOOP", 500.0, 650.0, 8.0, 14.0),
    ]
    pcb = _make_6l_synthetic_pcb(components={"U1": u1, "U2": u2}, tracks=tracks, vias=vias)

    res = compute_prune_redundant({}, pcb=pcb)
    assert res["mode"] == "prune_redundant"
    assert res["summary"]["connectivity_invariant_verified"] is True
    assert "t_det2" in res["remove_track_ids"]
    assert "t_spur" in res["remove_track_ids"]
    assert "t_direct" not in res["remove_track_ids"]
    assert "v_spur" in res["remove_via_ids"]
    assert res["summary"]["saved_track_length_mil"] >= 1100.0
    # Protected nets & locked track untouched
    assert "t_dp_extra" not in res["remove_track_ids"]
    assert "t_lk_spur" not in res["remove_track_ids"]
    assert "USB_DP" in res["protected_nets"]["diff_pairs"]


def test_prune_redundant_preserves_chamfers_via_necks_and_unrouted_escapes() -> None:
    """Strict centerline topology MUST NEVER eat 45-deg chamfers, via-entry necks, or unrouted BGA escapes."""
    u1 = PcbComponent(
        "c_u1",
        "U1",
        1,
        300.0,
        500.0,
        0.0,
        "QFN-16",
        pads=[
            PcbPad("1", "p1", "SIG_CHAMFER", 1, 300.0, 500.0, 20.0, 20.0),
            PcbPad("2", "p2", "SIG_UNROUTED", 1, 300.0, 600.0, 20.0, 20.0),
        ],
        bbox=(280.0, 480.0, 320.0, 620.0),
    )
    u2 = PcbComponent(
        "c_u2",
        "U2",
        1,
        700.0,
        500.0,
        0.0,
        "QFN-16",
        pads=[
            PcbPad("1", "p3", "SIG_CHAMFER", 1, 700.0, 500.0, 20.0, 20.0),
            PcbPad("2", "p4", "SIG_UNROUTED", 1, 700.0, 600.0, 20.0, 20.0),
        ],
        bbox=(680.0, 480.0, 720.0, 620.0),
    )
    tracks = [
        # 4.5-mil wide path with a tiny 4.24-mil 45-deg chamfer (3x3 mil) + 4.24-mil via neck
        PcbTrack("t_c1", "SIG_CHAMFER", 1, 300.0, 500.0, 497.0, 500.0, 4.5),
        PcbTrack("t_chamfer", "SIG_CHAMFER", 1, 497.0, 500.0, 500.0, 503.0, 4.5),
        PcbTrack("t_c2", "SIG_CHAMFER", 1, 500.0, 503.0, 500.0, 550.0, 4.5),
        PcbTrack("t_via_neck", "SIG_CHAMFER", 1, 500.0, 550.0, 504.0, 554.0, 4.5),
        PcbTrack("t_l2", "SIG_CHAMFER", 2, 504.0, 554.0, 700.0, 554.0, 4.5),
        PcbTrack("t_l2_up", "SIG_CHAMFER", 2, 700.0, 554.0, 700.0, 500.0, 4.5),
        # Intentional unrouted BGA escape stub on SIG_UNROUTED (must NOT be pruned by default!)
        PcbTrack("t_esc", "SIG_UNROUTED", 1, 300.0, 600.0, 325.0, 600.0, 4.0),
    ]
    vias = [
        PcbVia("v_mid", "SIG_CHAMFER", 504.0, 554.0, 8.0, 14.0),
        PcbVia("v_end", "SIG_CHAMFER", 700.0, 500.0, 8.0, 14.0),
        PcbVia("v_esc", "SIG_UNROUTED", 325.0, 600.0, 8.0, 14.0),
    ]
    pcb = _make_6l_synthetic_pcb(components={"U1": u1, "U2": u2}, tracks=tracks, vias=vias)
    res = compute_prune_redundant({}, pcb=pcb)
    assert res["remove_track_ids"] == []
    assert res["remove_via_ids"] == []
    assert res["summary"]["skipped_unrouted_nets"] == 1


# ---------------------------------------------------------------------------
# 5. qfn_escape + P4 solder-mask dam guard in power_fanout / via_fence
# ---------------------------------------------------------------------------


def test_qfn_escape_staggered_two_row_and_45deg_splay_fallback() -> None:
    # Build a 0.4mm (~15.75 mil) pitch QFN-16 + center thermal EPAD
    pads: list[PcbPad] = [
        PcbPad("EP", "p_ep", "GND", 1, 1000.0, 800.0, 80.0, 80.0),
    ]
    pitch = 16.0
    # 4 pins on each of W, E, N, S edges
    for i in range(4):
        off = (i - 1.5) * pitch
        pads.append(PcbPad(str(1 + i), f"pw{i}", f"W_SIG_{i}", 1, 900.0, 800.0 + off, 24.0, 9.0))
        pads.append(PcbPad(str(5 + i), f"pe{i}", f"E_SIG_{i}", 1, 1100.0, 800.0 + off, 24.0, 9.0))
        pads.append(PcbPad(str(9 + i), f"pn{i}", f"N_SIG_{i}", 1, 1000.0 + off, 900.0, 9.0, 24.0))
        pads.append(PcbPad(str(13 + i), f"ps{i}", f"S_SIG_{i}", 1, 1000.0 + off, 700.0, 9.0, 24.0))

    u_qfn = PcbComponent("c_qfn", "U1", 1, 1000.0, 800.0, 0.0, "QFN-16-EP", pads=pads, bbox=(880.0, 680.0, 1120.0, 920.0))
    # Block the straight axial path of E_SIG_1 so it exercises 45-deg splay cleanly!
    blocker_vias = [
        PcbVia("v_blk1", "FOREIGN_A", 1128.0, 800.0 - 0.5 * pitch, 8.0, 14.0),
        PcbVia("v_blk2", "FOREIGN_B", 1148.0, 800.0 - 0.5 * pitch, 8.0, 14.0),
        PcbVia("v_blk3", "FOREIGN_C", 1168.0, 800.0 - 0.5 * pitch, 8.0, 14.0),
    ]
    pcb = _make_6l_synthetic_pcb(components={"U1": u_qfn}, vias=blocker_vias)

    res = compute_qfn_escape(
        {
            "ref": "U1",
            "even_offset_mil": 26.0,
            "odd_offset_mil": 46.0,
            "track_width_mil": 3.5,
            "via_od_mil": 14.0,
            "via_drill_mil": 8.0,
            "clearance_mil": 4.0,
            "enforce_p4_dam": True,
        },
        pcb=pcb,
    )
    assert res["mode"] == "qfn_escape"
    assert res["summary"]["collision_count"] == 0
    assert res["summary"]["placed_count"] >= 14
    assert any(s["reason"] == "thermal_epad" for s in res["skipped"])
    # Verify even/odd staggering actually alternates inner/outer rows
    rows_seen = {p["row"] for p in res["placed"]}
    assert rows_seen == {"even_inner", "odd_outer"}
    # Every emitted segment must be strictly octilinear (0/45/90 -> P20 off_45 == 0)
    for tr in res["tracks"]:
        pts = tr["points_mil"]
        for a, b in zip(pts, pts[1:], strict=False):
            assert _is_octilinear_seg((a[0], a[1]), (b[0], b[1])), f"Non-octilinear escape seg: {a}->{b}"


def test_p4_solder_mask_dam_guard_blocks_too_close_passive_via() -> None:
    c1 = PcbComponent(
        "c1",
        "C1",
        1,
        500.0,
        500.0,
        0.0,
        "C0402",
        pads=[
            PcbPad("1", "p1", "VCC_3V3", 1, 480.0, 500.0, 22.0, 22.0),
            PcbPad("2", "p2", "GND", 1, 520.0, 500.0, 22.0, 22.0),
        ],
        bbox=(465.0, 485.0, 535.0, 515.0),
    )
    pcb = _make_6l_synthetic_pcb(components={"C1": c1})

    # Offset 20 mil -> pad half 11 + via half 7 = 18 -> dam = 2.0 mil < 5.8 mil -> MUST be blocked by P4 guard!
    res_bad = compute_power_fanout(
        {
            "pins": [{"ref": "C1", "pin": "2", "net": "GND", "dir": "E", "offset_mil": 20.0}],
            "via_od_mil": 14.0,
            "via_drill_mil": 8.0,
            "enforce_p4_dam": True,
        },
        pcb=pcb,
    )
    assert res_bad["summary"]["placed_count"] == 0
    assert res_bad["blocked"][0]["reasons"][0]["kind"] == "via_p4_solder_mask_dam"

    # Auto-offset with enforce_p4_dam=True succeeds cleanly with dam >= 5.8 mil!
    res_ok = compute_power_fanout(
        {
            "pins": [{"ref": "C1", "pin": "2", "net": "GND", "dir": "E"}],
            "via_od_mil": 14.0,
            "via_drill_mil": 8.0,
            "enforce_p4_dam": True,
        },
        pcb=pcb,
    )
    assert res_ok["summary"]["placed_count"] == 1
    assert res_ok["placed"][0]["stub_len_mil"] >= 24.0

    # via_fence also respects P4 dam on nearby 0402 GND pad!
    fence = compute_via_fence(
        {
            "path": [[540.0, 460.0], [540.0, 540.0]],
            "net": "GND",
            "pitch_mil": 40.0,
            "offset_mil": 0.0,
            "side": "center",
            "via_od_mil": 14.0,
            "via_drill_mil": 8.0,
            "enforce_p4_dam": True,
        },
        pcb=pcb,
    )
    assert any(s["reason"] == "via_p4_solder_mask_dam" for s in fence["skipped"])


# ---------------------------------------------------------------------------
# 6. Guarded outer-layer GND pour (`draw-pcb` + `pcb_audit` end-to-end)
# ---------------------------------------------------------------------------


@NODE
def test_guarded_outer_layer_gnd_pour_draw_pcb_and_audit(tmp_path: Path) -> None:
    src_demo = REPO_ROOT / "examples" / "case1-555-typec-breath-led" / "board_eprj3"
    out_dir = tmp_path / "guarded_out"

    # Inspect real nets on case1 board so we use authentic pad nets
    pcb0 = parse_pcb_from_docs(load_project_docs(src_demo))
    gnd_net = "GND"
    assert any(p.net == gnd_net for c in pcb0.components.values() for p in c.pads)

    # Pick an existing signal net to act as explicit diff_nets in guarded pour test
    sig_net = next(
        p.net
        for c in pcb0.components.values()
        for p in c.pads
        if p.net and p.net not in {"GND", "VCC", "VBUS", "5V", "3V3"}
    )

    bx1, by1, bx2, by2 = pcb0.board_bbox
    mx, my = round(0.5 * (bx1 + bx2), 1), round(0.5 * (by1 + by2), 1)

    actions = {
        "units": "mil",
        "regions": [
            {
                "layer_id": 2,
                "name": "KEEP_RF_ANT_DEMO",
                "prohibit_types": ["POUR"],
                "polygon": [[bx2 - 180.0, by2 - 180.0], [bx2 - 40.0, by2 - 180.0], [bx2 - 40.0, by2 - 40.0], [bx2 - 180.0, by2 - 40.0]],
                "locked": True,
            }
        ],
        "cutouts": [
            {
                "name": "SLOT_ISO_DEMO",
                "polygon": [[bx1 + 60.0, by1 + 60.0], [bx1 + 140.0, by1 + 60.0], [bx1 + 140.0, by1 + 90.0], [bx1 + 60.0, by1 + 90.0]],
            }
        ],
        "outer_layer_gnd_pour": {
            "mode": "guarded",
            "net": gnd_net,
            "layers": [1, 2],
            "edge_inset_mil": 16.0,
            "hs_clearance_mil": 18.0,
            "crystal_clearance_mil": 20.0,
            "slot_pullback_mil": 16.0,
            "remove_dead_copper": True,
            "inherit_keepouts": True,
            "diff_nets": [sig_net],
        },
    }
    res = draw_pcb(src_demo, actions, out_dir)
    gop = res["guarded_outer_pour"]
    assert gop["mode"] == "guarded"
    assert gop["layers"] == [1, 2]
    assert gop["pours_added"] == 2
    assert gop["keep_island"] is False
    assert gop["inherited_keepouts_added"] >= 1
    assert gop["slot_guards_added"] >= 2
    assert any(p["name"] == "POUR_L1_GND_GUARDED" and p["keep_island"] is False for p in res["added_pours"])
    assert any(p["name"] == "POUR_L2_GND_GUARDED" and p["keep_island"] is False for p in res["added_pours"])
    assert any("GUARD_INH_KEEP_RF_ANT_DEMO_L1" in r["name"] for r in res["added_regions"])
    assert all(r["prohibit_types"] == ["COPPER", "POUR"] for r in res["added_regions"] if r["name"].startswith("GUARD_"))

    # Audit the resulting board and verify outer_layer_gnd_pour summary
    audit = audit_pcb_file(out_dir)
    og_audit = audit["summary"]["outer_layer_gnd_pour"]
    assert og_audit["outer_gnd_pour_layers"] == [1, 2]
    assert og_audit["guarded_mode_detected"] is True
    assert og_audit["keep_island_enabled_layers"] == []

    # Synthetic check: outer HS diff & crystal tracks + keep_island=True warning
    pcb_warn = _make_6l_synthetic_pcb(
        tracks=[PcbTrack("t_dp", "USB_DP", 1, mx - 50, my, mx + 50, my, 4.0)],
        pours=[
            PcbPour(
                pour_id="pr_bad",
                net="GND",
                layer_id=1,
                name="POUR_L1_GND_BAD",
                bbox=(20.0, 20.0, 2380.0, 1580.0),
                polygon=[(20.0, 20.0), (2380.0, 20.0), (2380.0, 1580.0), (20.0, 1580.0)],
                keep_island=True,
                order=0,
            )
        ],
    )
    rep_warn = audit_pcb_geometry(pcb_warn)
    assert any(f["gate"] == "P17_OUTER_POUR_KEEP_ISLAND" for f in rep_warn["findings"])


# ---------------------------------------------------------------------------
# 7. Charter, 47 MCP tools freeze, CLI dispatch, AGENTS.md <= 8,192 B, pyproject
# ---------------------------------------------------------------------------


def test_wave76_47_mcp_freeze_cli_agents_budget_and_pyproject(tmp_path: Path, capsys) -> None:
    assert len(mcp_server.TOOLS) == 47
    ruler_tool = next(t for t in mcp_server.TOOLS if t["name"] == "eda_pcb_ruler")
    modes = set(ruler_tool["inputSchema"]["properties"]["mode"]["enum"])
    assert {"via_pockets", "prune_redundant", "qfn_escape"} <= modes
    assert {"rounded45_pair", "round_tune", "check_channels", "near_fanout", "return_stitch"} <= modes
    assert set(SUPPORTED_RULER_MODES) == modes and len(modes) == 19

    # AGENTS.md byte budget strictly <= 8,192 B
    agents_bytes = (REPO_ROOT / "AGENTS.md").stat().st_size
    assert agents_bytes <= 8192, f"AGENTS.md exceeds 8,192 B budget: {agents_bytes} B"
    agents_txt = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "Plateau Stop-Loss" in agents_txt and "via_pockets" in agents_txt and "prune_redundant" in agents_txt

    # pyproject.toml preserves zero-dep core + clear geometry & full extras
    pyproj = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "dependencies = []" in pyproj
    assert 'geometry = ["shapely>=2.1,<3"]' in pyproj
    assert "full = [" in pyproj

    # CLI dispatch for via_pockets on real example project
    src_demo = REPO_ROOT / "examples" / "case1-555-typec-breath-led" / "board_eprj3"
    rc = cli.main(["pcb-ruler", "via_pockets", "--path", str(src_demo), "--json"])
    assert rc == 0
    out_vp = json.loads(capsys.readouterr().out)
    assert out_vp["mode"] == "via_pockets" and out_vp["summary"]["returned_single"] > 0

    # CLI dispatch for prune_redundant on real example project
    rc2 = cli.main(["pcb-ruler", "prune_redundant", "--path", str(src_demo), "--json"])
    assert rc2 == 0
    out_pr = json.loads(capsys.readouterr().out)
    assert out_pr["mode"] == "prune_redundant" and out_pr["summary"]["connectivity_invariant_verified"] is True

    # Ensure charter anti-auto-solver guard remains intact
    with pytest.raises(ValueError, match="Unknown pcb_ruler mode"):
        run_pcb_ruler("maze_router", {})
