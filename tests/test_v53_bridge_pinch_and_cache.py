"""v5.3 Track C regression tests:
1. Geo-cache guard against empty pins / incomplete symbol metadata (`P1-4`, `eda_client_bridge.py`);
2. Automatic split-pour boundary via/THT de-pinching (`P1-7`, `pcb_inspector.py`, `cli.py`);
3. Fast single-session multi-sheet schematic screenshots (`P2-1`) & post-rebuild second-pass
   dead-island pruning hook (`P1-1`, `eda_client_bridge.py`, `cli.py`);
4. Gate P17 `< 30 mil^2` numerical micro-dot calibration & `edge_overhang_allow` D003 calibration
   (`pcb_audit.py`).

All fixtures are 100% synthetic and self-contained (zero GUI launches or host-specific paths).
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest

from agent_eda_flow import cli, eda_client_bridge
from agent_eda_flow.board_plan import BoardPlan, Fabrication, Source
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbPour,
    PcbTrack,
    PcbVia,
    PouredIsland,
    load_project_docs,
    parse_pcb_from_docs,
    point_in_polygon,
)
from agent_eda_flow.pcb_audit import audit_pcb_geometry, calibrate_eprj3_drc_edge_overhang
from agent_eda_flow.pcb_inspector import (
    audit_pour_boundary_via_clearance,
    depinch_split_pour_polygons,
    detect_pour_boundary_pinch_risks,
)
from agent_eda_flow.pcb_writer import PcbPatch, PourSpec, RegionSpec, write_pcb_patch

_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


# ---------------------------------------------------------------------------
# 1. P1-4: Geo-Cache Guard Against Empty Pins & Incomplete Batch Entries
# ---------------------------------------------------------------------------


def test_p1_4_geo_cache_rejects_empty_pins_incomplete_tf01a_and_non_clobber(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    geo_path = tmp_path / "agent-eda-syslib-geo-cache-v1.json"
    hyd_path = tmp_path / "hydrated_pinouts.json"
    pins_cache_path = tmp_path / "syslib_pins_cache.json"

    # Vacuous loop regression: valid bodyBBox + empty pins=[] MUST return False!
    assert (
        eda_client_bridge.has_valid_syslib_symbol_geometry(
            {
                "uuid": "sym-empty",
                "bodyBBox": {"minX": -50.0, "minY": -50.0, "maxX": 50.0, "maxY": 50.0},
                "pins": [],
            }
        )
        is False
    )

    # Explicitly empty symbol.uuid MUST return False even with finite pin coordinates
    assert (
        eda_client_bridge.has_valid_syslib_symbol_geometry(
            {
                "uuid": "",
                "bodyBBox": {"minX": -50.0, "minY": -50.0, "maxX": 50.0, "maxY": 50.0},
                "pins": [{"pinNumber": "1", "x": -60.0, "y": 0.0}],
            }
        )
        is False
    )

    # Real-world TF-01A / C91145 failure mode: footprint.bbox present, empty symbol.uuid & pins=[]
    broken_tf01a = {
        "lcsc": "C91145",
        "mpn": "TF-01A",
        "uuid": "dev-tf01a",
        "symbol": {
            "uuid": "",
            "bodyBBox": {"minX": -80.0, "minY": -120.0, "maxX": 80.0, "maxY": 120.0},
            "pins": [],
        },
        "footprint": {
            "bbox": [-280.0, -300.0, 280.0, 300.0],
            "pads": [{"padNumber": str(i), "x": i * 20.0, "y": 0.0, "width": 16.0, "height": 28.0} for i in range(1, 14)],
        },
    }
    assert eda_client_bridge.save_syslib_geo_cache_entry(broken_tf01a, geo_cache_path=geo_path) is None
    assert not geo_path.exists()

    # Valid complete 13-pin TF-01A record -> accepted and persisted
    complete_tf01a = {
        "lcsc": "C91145",
        "mpn": "TF-01A",
        "uuid": "dev-tf01a-real",
        "symbol": {
            "uuid": "sym-tf01a-real",
            "bodyBBox": {"minX": -80.0, "minY": -120.0, "maxX": 80.0, "maxY": 120.0},
            "pins": [
                {"pinNumber": str(i), "pinName": f"P{i}", "x": -100.0, "y": float(100 - i * 15)}
                for i in range(1, 14)
            ],
        },
        "pins": [
            {"num": str(i), "name": f"P{i}", "x": -100.0, "y": float(100 - i * 15), "side": "left"}
            for i in range(1, 14)
        ],
        "pads": [[str(i), i * 20.0, 0.0, 16.0, 28.0] for i in range(1, 14)],
    }
    written = eda_client_bridge.save_syslib_geo_cache_entry(complete_tf01a, geo_cache_path=geo_path)
    assert written == geo_path.resolve()
    ck = json.dumps(["C91145", "TF-01A", ""], separators=(",", ":"))
    cached = json.loads(geo_path.read_text(encoding="utf-8"))[ck]
    assert len(cached["symbol"]["pins"]) == 13
    assert cached["symbol"]["uuid"] == "sym-tf01a-real"

    # Non-clobbering guards in save_syslib_geo_cache_entry:
    # (a) Fewer pins (4 < 13) -> refused
    fewer_pins = {
        **complete_tf01a,
        "symbol": {
            "uuid": "sym-tf01a-real",
            "bodyBBox": complete_tf01a["symbol"]["bodyBBox"],
            "pins": complete_tf01a["symbol"]["pins"][:4],
        },
    }
    assert eda_client_bridge.save_syslib_geo_cache_entry(fewer_pins, geo_cache_path=geo_path) is None

    # (b) Missing symbol.uuid when existing entry has verified symbol.uuid -> refused
    no_sym_uuid = {
        **complete_tf01a,
        "symbol": {
            "bodyBBox": complete_tf01a["symbol"]["bodyBBox"],
            "pins": complete_tf01a["symbol"]["pins"],
        },
    }
    assert eda_client_bridge.save_syslib_geo_cache_entry(no_sym_uuid, geo_cache_path=geo_path) is None

    # (c) Missing footprint pads when existing entry has 13 pads and pin count does not grow -> refused
    no_pads = {**complete_tf01a, "pads": [], "footprint": {"pads": []}}
    assert eda_client_bridge.save_syslib_geo_cache_entry(no_pads, geo_cache_path=geo_path) is None

    # Verify original 13-pin entry is completely untouched
    after_guard = json.loads(geo_path.read_text(encoding="utf-8"))[ck]
    assert len(after_guard["symbol"]["pins"]) == 13
    assert after_guard["symbol"]["uuid"] == "sym-tf01a-real"
    assert len(after_guard["footprint"]["pads"]) == 13

    # Non-clobbering guard in save_hydrated_device_pinout: empty pins must never overwrite hydrated device
    eda_client_bridge.save_hydrated_device_pinout(complete_tf01a, cache_path=hyd_path, geo_cache_path=geo_path)
    eda_client_bridge.save_hydrated_device_pinout(
        {"lcsc": "C91145", "mpn": "TF-01A", "pins": []},
        cache_path=hyd_path,
        geo_cache_path=geo_path,
    )
    hyd_after = eda_client_bridge.find_verified_device_pinout("C91145", include_hydrated=True, cache_path=hyd_path)
    assert hyd_after is not None and len(hyd_after["pins"]) == 13

    # Batch live fetch returning 0-pin TF-01A must NEVER poison geo-cache, hydrated cache, or pins cache!
    monkeypatch.setattr(eda_client_bridge, "get_live_jlc_bridge", lambda: None)
    monkeypatch.setattr(eda_client_bridge, "_pins_cache_path", lambda: pins_cache_path)
    monkeypatch.setattr(
        eda_client_bridge,
        "_fetch_syslib_devices_multipart_batch_live",
        lambda idents, timeout_ms=120_000: {"C91145": broken_tf01a},
    )
    batch_res = eda_client_bridge.lcsc_get_pins_batch(
        ["C91145"],
        live=True,
        cache_path=hyd_path,
        geo_cache_path=geo_path,
    )
    # Falls back to our previously hydrated 13-pin snapshot instead of poisoning with 0 pins!
    assert batch_res["by_code"]["C91145"]["pin_count"] == 13
    assert batch_res["by_code"]["C91145"]["source"] == "verified_sys_lib_snapshot_fallback"
    assert not pins_cache_path.exists()
    assert len(json.loads(geo_path.read_text(encoding="utf-8"))[ck]["symbol"]["pins"]) == 13


# ---------------------------------------------------------------------------
# 2. P1-7: Split-Pour Boundary Via/THT Auto-De-Pinching (Shapely & Pure-Python)
# ---------------------------------------------------------------------------


def _make_synthetic_split_pour_pcb() -> tuple[ParsedPcb, list[PourSpec], BoardPlan]:
    src = Source("synthetic://v53", "fab", "6L 3.5mil")
    bp = BoardPlan(
        stackup="JLC06161H-3313",
        fabrication=Fabrication(3.5, 3.5, 12.0, 8.0, 10.0, 3.0, src),
        anchors=(),
        proximity=(),
        nets=(),
    )
    # Rectangular split pour on L17: [250..650] x [250..650]
    rect_poly = [(250.0, 250.0), (650.0, 250.0), (650.0, 650.0), (250.0, 650.0)]
    # Concave L-shaped custom split pour on L18
    l_poly = [
        (800.0, 200.0),
        (1350.0, 200.0),
        (1350.0, 500.0),
        (1050.0, 500.0),
        (1050.0, 850.0),
        (800.0, 850.0),
    ]
    full_poly = [(20.0, 20.0), (1580.0, 20.0), (1580.0, 1180.0), (20.0, 1180.0)]

    comps = {
        "U1": PcbComponent(
            "u1",
            "U1",
            1,
            450.0,
            450.0,
            0.0,
            pads=[
                PcbPad("1", "u1_1", "VDD_1V8", 1, 400.0, 450.0, 20.0, 20.0),
                PcbPad("2", "u1_2", "VDD_1V8", 1, 560.0, 450.0, 20.0, 20.0),
                # Same-net pad close to east edge of rect_poly (x=632) right next to pinched foreign via at x=656!
                PcbPad("3", "u1_3", "VDD_1V8", 1, 632.0, 560.0, 16.0, 16.0),
            ],
            bbox=(380.0, 430.0, 645.0, 575.0),
        ),
        "U2": PcbComponent(
            "u2",
            "U2",
            1,
            950.0,
            350.0,
            0.0,
            pads=[
                PcbPad("1", "u2_1", "VDD_LOG", 1, 900.0, 350.0, 20.0, 20.0),
                PcbPad("2", "u2_2", "VDD_LOG", 1, 1200.0, 350.0, 20.0, 20.0),
                PcbPad("3", "u2_3", "VDD_LOG", 1, 900.0, 720.0, 20.0, 20.0),
            ],
            bbox=(880.0, 330.0, 1220.0, 740.0),
        ),
        # Foreign THT pad pinching the north edge of rect_poly (y=650, pad at y=664, r=14 -> gap=0 < 12 mil)
        "J1": PcbComponent(
            "j1",
            "J1",
            1,
            450.0,
            664.0,
            0.0,
            pads=[PcbPad("1", "j1_1", "GND", 12, 450.0, 664.0, 28.0, 28.0, 16.0)],
            bbox=(435.0, 650.0, 465.0, 678.0),
        ),
    }
    vias = [
        # Foreign vias pinching rect_poly east edge (x=650): one far from same-net pads (y=360), one close to U1.3 (y=560)
        PcbVia("v_p1", "GND", 658.0, 360.0, 8.0, 14.0),
        PcbVia("v_p2", "SIG_X", 656.0, 560.0, 8.0, 14.0),
        # Foreign vias pinching L-shaped pour inner notch corner & east/west edges
        PcbVia("v_p3", "GND", 1058.0, 650.0, 8.0, 14.0),
        PcbVia("v_p4", "SIG_Y", 1180.0, 508.0, 8.0, 14.0),
        PcbVia("v_p5", "GND", 792.0, 500.0, 8.0, 14.0),
        # Same-net vias inside pours (must stay 100% covered)
        PcbVia("v_s1", "VDD_1V8", 400.0, 450.0, 8.0, 14.0),
        PcbVia("v_s2", "VDD_LOG", 900.0, 350.0, 8.0, 14.0),
        PcbVia("v_s3", "VDD_LOG", 900.0, 720.0, 8.0, 14.0),
    ]
    pour_specs = [
        PourSpec("GND", 1, full_poly, "POUR_L1_GND", order=8, force_rect=True),
        PourSpec("GND", 15, full_poly, "POUR_L2_SOLID_GND", order=0, force_rect=True),
        PourSpec("VDD_1V8", 17, rect_poly, "POUR_L4_VDD_1V8", order=0, force_rect=False),
        PourSpec("VDD_LOG", 18, l_poly, "POUR_L5_VDD_LOG", order=0, force_rect=False),
    ]
    pcb = ParsedPcb(
        title="DepinchSynth",
        uuid="dp_synth",
        board_bbox=(0.0, 0.0, 1600.0, 1200.0),
        board_outline=[(0.0, 0.0), (1600.0, 0.0), (1600.0, 1200.0), (0.0, 1200.0)],
        cutouts=[],
        layers={1: {}, 2: {}, 15: {}, 16: {}, 17: {}, 18: {}},
        nets={"GND", "VDD_1V8", "VDD_LOG", "SIG_X", "SIG_Y"},
        components=comps,
        tracks=[],
        vias=vias,
        regions=[],
        pours=[
            PcbPour(f"id_{i}", ps.net, ps.layer_id, ps.name, (min(p[0] for p in ps.polygon), min(p[1] for p in ps.polygon), max(p[0] for p in ps.polygon), max(p[1] for p in ps.polygon)), polygon=list(ps.polygon), order=ps.order)
            for i, ps in enumerate(pour_specs)
        ],
        poured_count=0,
        silk_texts=[],
    )
    return pcb, pour_specs, bp


def test_p1_7_depinch_split_pours_shapely_and_pure_fallback() -> None:
    assert detect_pour_boundary_pinch_risks is audit_pour_boundary_via_clearance

    for force_pure in (False, True):
        pcb, pour_specs, bp = _make_synthetic_split_pour_pcb()
        before_audit = audit_pcb_geometry(pcb, board_plan=bp)
        assert before_audit["summary"]["pour_boundary_pinch_audit"]["count"] >= 5

        out_pours, stats = depinch_split_pour_polygons(
            pcb,
            pour_specs,
            min_clearance_mil=12.0,
            relief_margin_mil=15.0,
            _force_pure_fallback=force_pure,
        )
        assert stats["engine"] == ("pure_python" if force_pure else "shapely")
        assert stats["pours_checked"] == 2  # outer L1 and full-board L15 skipped!
        assert stats["pours_modified"] == 2
        assert stats["pinches_before"] >= 6
        assert stats["pinches_after"] == 0, stats
        assert stats["same_net_points_preserved"] == stats["same_net_points_total"]
        # Outer L1 & full-board L15 polygons untouched verbatim
        assert out_pours[0].polygon == pour_specs[0].polygon
        assert out_pours[1].polygon == pour_specs[1].polygon
        assert out_pours[2].force_rect is False
        assert out_pours[3].force_rect is False

        # Verify zero residual boundary pinches in pcb_audit.py AND pcb_inspector.py
        assert audit_pour_boundary_via_clearance(pcb, out_pours, clearance_mil=12.0) == []
        for idx, ps in enumerate(out_pours):
            pcb.pours[idx].polygon = list(ps.polygon)
            pcb.pours[idx].bbox = (
                min(p[0] for p in ps.polygon),
                min(p[1] for p in ps.polygon),
                max(p[0] for p in ps.polygon),
                max(p[1] for p in ps.polygon),
            )
        after_audit = audit_pcb_geometry(pcb, board_plan=bp)
        assert after_audit["summary"]["pour_boundary_pinch_audit"]["count"] == 0


def test_p1_7_depinch_dense_12l_bga_vippo_multirail_split_pours() -> None:
    """Realistic 0.65 mm (25.59 mil) BGA VIPPO array with 3 adjacent L18/L19 custom power polygons."""
    src = Source("synthetic://v53-bga", "fab", "12L 3.5mil 14/8mil VIPPO")
    bp = BoardPlan(
        stackup="JLC12161H-1080",
        fabrication=Fabrication(3.5, 3.5, 12.0, 8.0, 9.0, 3.0, src),
        anchors=(),
        proximity=(),
        nets=(),
        bga_vippo=True,
    )
    pitch = 25.59
    ox, oy = 1200.0, 900.0
    vias: list[PcbVia] = []
    bga_pads: list[PcbPad] = []
    idx = 0
    for r in range(24):
        for c in range(24):
            idx += 1
            x = round(ox + c * pitch, 2)
            y = round(oy + r * pitch, 2)
            if 2 <= c <= 10 and 2 <= r <= 10 and (r + c) % 3 == 0:
                net = "VDDQ_DDR_S3"
            elif 12 <= c <= 21 and 2 <= r <= 10 and (r + c) % 3 == 0:
                net = "VDD_LOG_S0"
            elif 4 <= c <= 18 and 13 <= r <= 21 and (r + c) % 3 == 0:
                net = "VCC_3V3_S0"
            elif (r + c) % 2 == 0:
                net = "GND"
            else:
                net = f"DQ_{r}_{c}"
            vias.append(PcbVia(f"bv_{idx}", net, x, y, 8.0, 14.0))
            bga_pads.append(PcbPad(str(idx), f"bp_{idx}", net, 1, x, y, 12.0, 12.0))

    # Custom polygons whose edges sit ~8.9 mil outside adjacent foreign 14/8 mil BGA VIPPO vias
    # (copper gap ~1.9 mil < 3.5 mil fabrication clearance -> triggers dozens of boundary pinches!)
    poly_ddr = [
        (ox + 1.35 * pitch, oy + 1.35 * pitch),
        (ox + 10.65 * pitch, oy + 1.35 * pitch),
        (ox + 10.65 * pitch, oy + 10.65 * pitch),
        (ox + 1.35 * pitch, oy + 10.65 * pitch),
    ]
    poly_log = [
        (ox + 11.35 * pitch, oy + 1.35 * pitch),
        (ox + 21.65 * pitch, oy + 1.35 * pitch),
        (ox + 21.65 * pitch, oy + 7.65 * pitch),
        (ox + 16.35 * pitch, oy + 7.65 * pitch),
        (ox + 16.35 * pitch, oy + 10.65 * pitch),
        (ox + 11.35 * pitch, oy + 10.65 * pitch),
    ]
    poly_3v3 = [
        (ox + 3.35 * pitch, oy + 12.35 * pitch),
        (ox + 18.65 * pitch, oy + 12.35 * pitch),
        (ox + 18.65 * pitch, oy + 21.65 * pitch),
        (ox + 3.35 * pitch, oy + 21.65 * pitch),
    ]
    pour_specs = [
        PourSpec("VDDQ_DDR_S3", 18, poly_ddr, "POUR_L18_VDDQ_DDR_S3", order=0),
        PourSpec("VDD_LOG_S0", 18, poly_log, "POUR_L18_VDD_LOG_S0", order=1),
        PourSpec("VCC_3V3_S0", 19, poly_3v3, "POUR_L19_VCC_3V3_S0", order=0),
    ]
    pcb = ParsedPcb(
        title="BGA12LDepinch",
        uuid="bga12l",
        board_bbox=(0.0, 0.0, 3200.0, 2600.0),
        board_outline=[(0.0, 0.0), (3200.0, 0.0), (3200.0, 2600.0), (0.0, 2600.0)],
        cutouts=[],
        layers={lid: {} for lid in (1, 2, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24)},
        nets={v.net for v in vias},
        components={
            "U1": PcbComponent("u1", "U1", 1, ox + 12 * pitch, oy + 12 * pitch, 0.0, footprint_name="BGA-576", pads=bga_pads, bbox=(ox, oy, ox + 24 * pitch, oy + 24 * pitch))
        },
        tracks=[],
        vias=vias,
        regions=[],
        pours=[
            PcbPour(f"p_{i}", ps.net, ps.layer_id, ps.name, (min(p[0] for p in ps.polygon), min(p[1] for p in ps.polygon), max(p[0] for p in ps.polygon), max(p[1] for p in ps.polygon)), polygon=list(ps.polygon), order=ps.order)
            for i, ps in enumerate(pour_specs)
        ],
        poured_count=0,
        silk_texts=[],
    )

    aud_before = audit_pcb_geometry(pcb, board_plan=bp)
    pinches_before_35 = aud_before["summary"]["pour_boundary_pinch_audit"]["count"]
    assert pinches_before_35 >= 40, pinches_before_35

    depinched, stats = depinch_split_pour_polygons(pcb, pour_specs, min_clearance_mil=12.0, relief_margin_mil=15.0)
    assert stats["pinches_before"] >= 60
    assert stats["pinches_after"] == 0, stats
    assert stats["same_net_points_preserved"] == stats["same_net_points_total"]
    assert stats["same_net_points_total"] > 100

    for i, ps in enumerate(depinched):
        pcb.pours[i].polygon = list(ps.polygon)
        pcb.pours[i].bbox = (
            min(p[0] for p in ps.polygon),
            min(p[1] for p in ps.polygon),
            max(p[0] for p in ps.polygon),
            max(p[1] for p in ps.polygon),
        )
    aud_after = audit_pcb_geometry(pcb, board_plan=bp)
    assert aud_after["summary"]["pour_boundary_pinch_audit"]["count"] == 0


def test_p1_7_cli_pcb_pour_depinch_pours_default_on_and_opt_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Build a minimal valid .epcb2 file with a pinched custom inner split pour
    epcb2 = tmp_path / "PCB1.epcb2"
    lines = [
        json.dumps({"type": "DOCHEAD", "ticket": 1}) + "||" + json.dumps({"docType": "PCB", "uuid": "pcb-u1", "title": "PCB1"}) + "|",
        json.dumps({"type": "LAYER", "id": "l1", "ticket": 2}) + "||" + json.dumps({"layerId": 1, "layerName": "TopLayer"}) + "|",
        json.dumps({"type": "LAYER", "id": "l2", "ticket": 3}) + "||" + json.dumps({"layerId": 2, "layerName": "BottomLayer"}) + "|",
        json.dumps({"type": "LAYER", "id": "l15", "ticket": 4}) + "||" + json.dumps({"layerId": 15, "layerName": "Inner1_GND"}) + "|",
        json.dumps({"type": "LAYER", "id": "l16", "ticket": 5}) + "||" + json.dumps({"layerId": 16, "layerName": "Inner2_PWR"}) + "|",
        json.dumps({"type": "POLY", "id": "bo1", "ticket": 6}) + "||" + json.dumps({"layerId": 11, "polyType": "BOARD_OUTLINE", "path": [0, 0, "L", 1200, 0, 1200, 1000, 0, 1000, 0, 0]}) + "|",
        json.dumps({"type": "NET", "id": '["NET","GND"]', "ticket": 7}) + "||" + json.dumps({"name": "GND"}) + "|",
        json.dumps({"type": "NET", "id": '["NET","VDD_3V3"]', "ticket": 8}) + "||" + json.dumps({"name": "VDD_3V3"}) + "|",
        json.dumps({"type": "VIA", "id": "v_pinch", "ticket": 9}) + "||" + json.dumps({"netName": "GND", "centerX": 608.0, "centerY": 500.0, "holeDiameter": 8.0, "viaDiameter": 14.0}) + "|",
        json.dumps({"type": "VIA", "id": "v_own", "ticket": 10}) + "||" + json.dumps({"netName": "VDD_3V3", "centerX": 400.0, "centerY": 500.0, "holeDiameter": 8.0, "viaDiameter": 14.0}) + "|",
    ]
    epcb2.write_text("\n".join(lines) + "\n", encoding="utf-8")
    split_spec = PourSpec("VDD_3V3", 16, [(250.0, 300.0), (600.0, 300.0), (600.0, 700.0), (250.0, 700.0)], "POUR_L3_VDD_3V3", order=0)
    write_pcb_patch(epcb2, PcbPatch(pours=[split_spec]), target_pcb_uuid="pcb-u1")

    def _fake_pour_file(project_path: Path, **kwargs: Any) -> dict[str, Any]:
        # Simulate run_pcb_pour_file writing the pinched custom pour to disk
        write_pcb_patch(project_path, PcbPatch(clear_existing_pours=True, pours=[split_spec]), target_pcb_uuid="pcb-u1")
        return {"ok": True, "written_path": str(project_path), "stats": {"pour_zones_created": 1}}

    monkeypatch.setattr(cli, "run_pcb_pour_file", _fake_pour_file)

    # 1) Default (no flag) -> --depinch-pours is ON and slashes pinch to 0!
    rc1 = cli.main(["pcb-pour", "--path", str(epcb2)])
    assert rc1 == 0
    payload1 = json.loads(capsys.readouterr().out)
    dp_stats = payload1["stats"]["depinch_pours"]
    assert dp_stats["pours_modified"] == 1
    assert dp_stats["pinches_before"] == 1
    assert dp_stats["pinches_after"] == 0
    pcb_disk = parse_pcb_from_docs(load_project_docs(epcb2))
    assert audit_pcb_geometry(pcb_disk)["summary"]["pour_boundary_pinch_audit"]["count"] == 0
    assert point_in_polygon(400.0, 500.0, pcb_disk.pours[0].polygon)

    # 2) Explicit --no-depinch-pours -> skips depinching
    rc2 = cli.main(["pcb-pour", "--path", str(epcb2), "--no-depinch-pours"])
    assert rc2 == 0
    payload2 = json.loads(capsys.readouterr().out)
    assert "depinch_pours" not in payload2["stats"]
    pcb_disk2 = parse_pcb_from_docs(load_project_docs(epcb2))
    assert audit_pcb_geometry(pcb_disk2)["summary"]["pour_boundary_pinch_audit"]["count"] == 1


def test_v531_cli_pcb_pour_depinch_preserves_pruned_and_clean_island_regions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """v5.3.1 BUG #1 regression: `--depinch-pours` must NEVER wipe PRUNED_NO_POUR_* / CLEAN_ISLAND_* masks."""
    epcb2 = tmp_path / "PCB_pruned.epcb2"
    lines = [
        json.dumps({"type": "DOCHEAD", "ticket": 1}) + "||" + json.dumps({"docType": "PCB", "uuid": "pcb-pr1", "title": "PCB1"}) + "|",
        json.dumps({"type": "LAYER", "id": "l1", "ticket": 2}) + "||" + json.dumps({"layerId": 1, "layerName": "TopLayer"}) + "|",
        json.dumps({"type": "LAYER", "id": "l2", "ticket": 3}) + "||" + json.dumps({"layerId": 2, "layerName": "BottomLayer"}) + "|",
        json.dumps({"type": "LAYER", "id": "l15", "ticket": 4}) + "||" + json.dumps({"layerId": 15, "layerName": "Inner1_GND"}) + "|",
        json.dumps({"type": "LAYER", "id": "l16", "ticket": 5}) + "||" + json.dumps({"layerId": 16, "layerName": "Inner2_PWR"}) + "|",
        json.dumps({"type": "POLY", "id": "bo1", "ticket": 6}) + "||" + json.dumps({"layerId": 11, "polyType": "BOARD_OUTLINE", "path": [0, 0, "L", 1200, 0, 1200, 1000, 0, 1000, 0, 0]}) + "|",
        json.dumps({"type": "NET", "id": '["NET","GND"]', "ticket": 7}) + "||" + json.dumps({"name": "GND"}) + "|",
        json.dumps({"type": "NET", "id": '["NET","VDD_3V3"]', "ticket": 8}) + "||" + json.dumps({"name": "VDD_3V3"}) + "|",
        json.dumps({"type": "VIA", "id": "v_pinch", "ticket": 9}) + "||" + json.dumps({"netName": "GND", "centerX": 608.0, "centerY": 500.0, "holeDiameter": 8.0, "viaDiameter": 14.0}) + "|",
        json.dumps({"type": "VIA", "id": "v_own", "ticket": 10}) + "||" + json.dumps({"netName": "VDD_3V3", "centerX": 400.0, "centerY": 500.0, "holeDiameter": 8.0, "viaDiameter": 14.0}) + "|",
    ]
    epcb2.write_text("\n".join(lines) + "\n", encoding="utf-8")

    emc_keepout = RegionSpec(1, [(50.0, 50.0), (150.0, 50.0), (150.0, 150.0), (50.0, 150.0)], ["POUR"], name="XTAL_AN2867_L1_0")
    pruned_l1 = RegionSpec(1, [(200.0, 200.0), (300.0, 200.0), (300.0, 260.0), (200.0, 260.0)], ["POUR"], name="PRUNED_NO_POUR_L1_0")
    pruned_l2 = RegionSpec(2, [(200.0, 300.0), (320.0, 300.0), (320.0, 360.0), (200.0, 360.0)], ["POUR"], name="PRUNED_NO_POUR_L2_0")
    clean_l1 = RegionSpec(1, [(700.0, 200.0), (760.0, 200.0), (760.0, 240.0), (700.0, 240.0)], ["POUR"], name="CLEAN_ISLAND_L1_0")
    split_spec = PourSpec("VDD_3V3", 16, [(250.0, 300.0), (600.0, 300.0), (600.0, 700.0), (250.0, 700.0)], "POUR_L3_VDD_3V3", order=0)
    write_pcb_patch(epcb2, PcbPatch(regions=[emc_keepout]), target_pcb_uuid="pcb-pr1")

    def _fake_pour_with_pruned(project_path: Path, **kwargs: Any) -> dict[str, Any]:
        write_pcb_patch(
            project_path,
            PcbPatch(
                clear_existing_pours=True,
                pours=[split_spec],
                regions=[pruned_l1, pruned_l2, clean_l1],
            ),
            target_pcb_uuid="pcb-pr1",
        )
        return {"ok": True, "written_path": str(project_path), "stats": {"pour_zones_created": 1, "pruned_no_pour_regions": 2}}

    monkeypatch.setattr(cli, "run_pcb_pour_file", _fake_pour_with_pruned)

    rc = cli.main(["pcb-pour", "--path", str(epcb2), "--outer-gnd-pour", "pruned", "--depinch-pours"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    dp_stats = payload["stats"]["depinch_pours"]
    assert dp_stats["pours_modified"] == 1
    assert dp_stats["pinches_before"] == 1
    assert dp_stats["pinches_after"] == 0

    pcb_after = parse_pcb_from_docs(load_project_docs(epcb2))
    assert audit_pcb_geometry(pcb_after)["summary"]["pour_boundary_pinch_audit"]["count"] == 0
    reg_names = sorted(r.name for r in pcb_after.regions)
    assert reg_names == [
        "CLEAN_ISLAND_L1_0",
        "PRUNED_NO_POUR_L1_0",
        "PRUNED_NO_POUR_L2_0",
        "XTAL_AN2867_L1_0",
    ]

    # Default PcbPatch(clear_existing_pours=True) keeps clearing old cleanup regions for fresh pours
    write_pcb_patch(epcb2, PcbPatch(clear_existing_pours=True, pours=[split_spec]), target_pcb_uuid="pcb-pr1")
    pcb_fresh = parse_pcb_from_docs(load_project_docs(epcb2))
    assert [r.name for r in pcb_fresh.regions] == ["XTAL_AN2867_L1_0"]


# ---------------------------------------------------------------------------
# 3. P2-1 + P1-1: Single-Session Multi-Sheet Screenshots & Post-Rebuild Pruning
# ---------------------------------------------------------------------------


def test_p2_1_single_session_multi_sheet_sch_screenshots_script_and_flow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proj = tmp_path / "Flagship21"
    (proj / "sch" / "Schematic1").mkdir(parents=True)
    (proj / "Flagship21.eprj3").write_text("{}", encoding="utf-8")
    for idx in range(1, 22):
        (proj / "sch" / "Schematic1" / f"Sheet{idx:02d}.esch2").write_text("", encoding="utf-8")
    shot_dir = tmp_path / "shots"

    js_script = eda_client_bridge._build_single_session_sch_screenshots_js(shot_dir)
    # Single batch loop inside ONE open session: calls pagesOf() once, switches sheets via openDocument,
    # zooms, captures via getCurrentRenderedAreaImage, and avoids per-page getPngFile on multi-page docs!
    assert "await pagesOf();" in js_script
    assert "for (let i = 0; i < pages.length; i += 1)" in js_script
    assert "eda.dmt_EditorControl.openDocument(p.uuid)" in js_script
    assert "eda.dmt_EditorControl.zoomToAllPrimitives(tab)" in js_script
    assert "eda.dmt_EditorControl.getCurrentRenderedAreaImage(tab)" in js_script
    assert "if (!multiPage)" in js_script
    assert "saveFileToFileSystem" in js_script

    cli_calls: list[list[str]] = []
    closed_sids: list[str] = []
    b64_png = base64.b64encode(_TINY_PNG).decode("ascii")

    def _fake_run_cli(bin_path: str, cmd_args: list[str], *, timeout: int = 120) -> dict[str, Any]:
        cli_calls.append(list(cmd_args))
        if cmd_args[0] == "open":
            return {"ok": True, "value": {"sessionId": "sid-single-21"}}
        if cmd_args[0] == "invoke":
            # Mix direct disk saves (sheets 1..15) and base64 fallback (sheets 16..21)
            pages_out = []
            for i in range(1, 22):
                fpath = shot_dir / f"Sheet{i:02d}.png"
                if i <= 15:
                    fpath.write_bytes(_TINY_PNG)
                    pages_out.append({"index": i, "name": f"Sheet{i:02d}", "uuid": f"u{i}", "file": str(fpath), "size": len(_TINY_PNG), "mime": "image/png", "savedToDisk": True})
                else:
                    pages_out.append({"index": i, "name": f"Sheet{i:02d}", "uuid": f"u{i}", "file": str(fpath), "size": len(_TINY_PNG), "mime": "image/png", "savedToDisk": False, "base64": b64_png})
            return {"ok": True, "value": {"ok": True, "mode": "single_session_batch", "session_count": 1, "pageCount": 21, "pages": pages_out}}
        return {"ok": True, "value": {}}

    monkeypatch.setattr(
        eda_client_bridge,
        "client_doctor",
        lambda: {"ok": True, "connected": True, "version": "4.1.128", "bin": "lceda-pro"},
    )
    monkeypatch.setattr(
        eda_client_bridge,
        "_ensure_lceda_server_connected",
        lambda bin_path: {"ok": True, "session_id": None, "booted": False},
    )
    monkeypatch.setattr(eda_client_bridge, "_run_lceda_cli", _fake_run_cli)
    monkeypatch.setattr(eda_client_bridge, "_close_lceda_session", lambda bin_path, sid: closed_sids.append(str(sid)))

    res = eda_client_bridge.run_client_verification(
        proj,
        run_sch_drc=False,
        run_pcb_drc=False,
        rebuild_pours=False,
        screenshot_dir=shot_dir,
        screenshot_doc="sch",
    )
    assert res["ok"] is True
    sch_shot = res["screenshots"]["schematic"]
    assert sch_shot["mode"] == "single_session_batch"
    assert sch_shot["session_count"] == 1
    assert sch_shot["pages_exported"] == 21
    assert len(list(shot_dir.glob("*.png"))) == 21
    # Exactly ONE `open` + ONE `invoke` for all 21 sheets (zero per-page reloads!)
    assert [c[0] for c in cli_calls] == ["open", "invoke"]
    assert closed_sids == ["sid-single-21"]


def test_p1_1_post_rebuild_second_pass_island_pruning_hook_and_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    proj = tmp_path / "PruneBoard"
    (proj / "pcb").mkdir(parents=True)
    (proj / "PruneBoard.eprj3").write_text("{}", encoding="utf-8")
    epcb2 = proj / "pcb" / "PCB1.epcb2"

    # Seed a 4L PCB with L1 GND pour, a real unanchored dead outer island (12x60 = 720 mil^2 >= 30),
    # a stitchable dead outer island (220x220 = 48400 mil^2), and a tiny 12 mil^2 numerical micro-dot.
    base_lines = [
        json.dumps({"type": "DOCHEAD", "ticket": 1}) + "||" + json.dumps({"docType": "PCB", "uuid": "pcb-p1", "title": "PCB1"}) + "|",
        json.dumps({"type": "LAYER", "id": "l1", "ticket": 2}) + "||" + json.dumps({"layerId": 1, "layerName": "TopLayer"}) + "|",
        json.dumps({"type": "LAYER", "id": "l2", "ticket": 3}) + "||" + json.dumps({"layerId": 2, "layerName": "BottomLayer"}) + "|",
        json.dumps({"type": "LAYER", "id": "l15", "ticket": 4}) + "||" + json.dumps({"layerId": 15, "layerName": "Inner1_GND"}) + "|",
        json.dumps({"type": "LAYER", "id": "l16", "ticket": 5}) + "||" + json.dumps({"layerId": 16, "layerName": "Inner2_PWR"}) + "|",
        json.dumps({"type": "POLY", "id": "bo1", "ticket": 6}) + "||" + json.dumps({"layerId": 11, "polyType": "BOARD_OUTLINE", "path": [0, 0, "L", 1400, 0, 1400, 1000, 0, 1000, 0, 0]}) + "|",
        json.dumps({"type": "NET", "id": '["NET","GND"]', "ticket": 7}) + "||" + json.dumps({"name": "GND"}) + "|",
        json.dumps({"type": "VIA", "id": "vg0", "ticket": 8}) + "||" + json.dumps({"netName": "GND", "centerX": 150.0, "centerY": 150.0, "holeDiameter": 12.1, "viaDiameter": 24.2}) + "|",
        json.dumps({"type": "POUR", "id": "pour1", "ticket": 9}) + "||" + json.dumps({"netName": "GND", "layerId": 1, "name": "POUR_L1_GND", "order": 8, "path": [20, 20, "L", 1380, 20, 1380, 980, 20, 980, 20, 20]}) + "|",
        json.dumps({"type": "POURED", "id": '["POURED","pour1"]', "ticket": 10}) + "||" + json.dumps({
            "pourId": "pour1",
            "layerId": 1,
            "netName": "GND",
            "pourFill": [
                {"fill": True, "path": [[80, 80, "L", 300, 80, 300, 300, 80, 300, 80, 80]]},  # anchored by vg0
                {"fill": True, "path": [[600, 200, "L", 820, 200, 820, 420, 600, 420, 600, 200]]},  # dead stitchable
                {"fill": True, "path": [[950, 200, "L", 962, 200, 962, 260, 950, 260, 950, 200]]},  # dead un-stitchable sliver
                {"fill": True, "path": [[1050, 200, "L", 1054, 200, 1054, 203, 1050, 203, 1050, 200]]},  # 12 mil^2 micro-dot
            ],
        }) + "|",
    ]
    epcb2.write_text("\n".join(base_lines) + "\n", encoding="utf-8")

    pcb_drc_calls: list[bool] = []

    def _fake_pcb_drc(pdir: Path, *, rebuild_pours: bool = True) -> dict[str, Any]:
        pcb_drc_calls.append(rebuild_pours)
        if len(pcb_drc_calls) >= 2:
            # Simulate EasyEDA Pro's second rebuild honoring newly patched CLEAN_ISLAND mask & stitch via:
            # dead sliver erased, stitchable island now anchored by the newly patched GND via!
            txt = epcb2.read_text(encoding="utf-8")
            assert "CLEAN_ISLAND_L1_" in txt
            out_lines = []
            for ln in txt.splitlines():
                if '"type": "POURED"' in ln or '"type":"POURED"' in ln:
                    out_lines.append(
                        json.dumps({"type": "POURED", "id": '["POURED","pour1"]', "ticket": 99})
                        + "||"
                        + json.dumps({
                            "pourId": "pour1",
                            "layerId": 1,
                            "netName": "GND",
                            "pourFill": [
                                {"fill": True, "path": [[80, 80, "L", 300, 80, 300, 300, 80, 300, 80, 80]]},
                                {"fill": True, "path": [[600, 200, "L", 820, 200, 820, 420, 600, 420, 600, 200]]},
                                {"fill": True, "path": [[1050, 200, "L", 1054, 200, 1054, 203, 1050, 203, 1050, 200]]},
                            ],
                        })
                        + "|"
                    )
                else:
                    out_lines.append(ln)
            epcb2.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
        return {
            "ok": True,
            "passed": True,
            "zones_total": 1,
            "copper_regions_rebuilt": 1,
            "saved": True,
            "netlist_synced": False,
            "total_violations": 0,
            "groups": [],
            "error": None,
        }

    monkeypatch.setattr(eda_client_bridge, "client_doctor", lambda: {"ok": True, "connected": True, "version": "4.1.128"})
    monkeypatch.setattr(eda_client_bridge, "run_client_pcb_drc", _fake_pcb_drc)

    # Invoke through CLI `--prune-rebuilt-islands` to verify end-to-end CLI wiring too!
    rc = cli.main(["client-verify", "--path", str(proj), "--no-sch-drc", "--pcb-drc", "--prune-rebuilt-islands"])
    assert rc == 0
    cv_out = json.loads(capsys.readouterr().out)
    assert cv_out["ok"] is True
    pr_rep = cv_out["post_rebuild_island_pruning"]
    assert pr_rep["triggered"] is True
    assert pr_rep["dead_outer_islands_before"] == 2  # excludes 12 mil^2 micro-dot!
    assert pr_rep["micro_dots_ignored"] == 1
    assert pr_rep["stitch_vias_added"] >= 1
    assert pr_rep["cleanup_regions_added"] >= 1
    assert pr_rep["dead_outer_islands_after"] == 0
    assert pr_rep["p17_errors_after"] == 0
    assert pr_rep["p17_passed"] is True
    assert len(pcb_drc_calls) == 2

    # Subsequent run when only the 12 mil^2 micro-dot remains -> must NOT trigger a redundant rebuild!
    pcb_drc_calls.clear()
    cv_clean = eda_client_bridge.run_client_verification(
        proj,
        run_sch_drc=False,
        run_pcb_drc=True,
        rebuild_pours=True,
        prune_rebuilt_islands=True,
    )
    assert cv_clean["ok"] is True
    assert cv_clean["post_rebuild_island_pruning"]["triggered"] is False
    assert cv_clean["post_rebuild_island_pruning"]["p17_passed"] is True
    assert len(pcb_drc_calls) == 1


# ---------------------------------------------------------------------------
# 4. P17 Micro-Dot Calibration & Edge-Overhang D003 Calibration
# ---------------------------------------------------------------------------


def test_p17_micro_dot_calibration_and_edge_overhang_d003_calibration() -> None:
    def _make_island_pcb(islands: list[PouredIsland]) -> ParsedPcb:
        return ParsedPcb(
            title="P17Cal",
            uuid="p17cal",
            board_bbox=(0.0, 0.0, 1200.0, 1000.0),
            board_outline=[(0.0, 0.0), (1200.0, 0.0), (1200.0, 1000.0), (0.0, 1000.0)],
            cutouts=[],
            layers={1: {}, 2: {}, 15: {}, 16: {}},
            nets={"GND"},
            components={},
            tracks=[],
            vias=[PcbVia("vg1", "GND", 200.0, 200.0, 12.1, 24.2)],
            regions=[],
            pours=[PcbPour("p1", "GND", 1, "POUR_L1_GND", (20.0, 20.0, 1180.0, 980.0))],
            poured_count=len(islands),
            silk_texts=[],
            poured_islands=islands,
        )

    stitched_main = PouredIsland(
        "p1", "POUR_L1_GND", "GND", 1, (100.0, 100.0, 300.0, 300.0),
        [(100.0, 100.0), (300.0, 100.0), (300.0, 300.0), (100.0, 300.0)], 200.0, 200.0, 40000.0,
    )
    micro_dots = [
        PouredIsland("p1", "POUR_L1_GND", "GND", 1, (500.0, 500.0, 500.0, 500.0), [], 0.0, 0.0, 0.0),
        PouredIsland("p1", "POUR_L1_GND", "GND", 1, (520.0, 500.0, 522.0, 501.5), [], 2.0, 1.5, 2.9),
        PouredIsland("p1", "POUR_L1_GND", "GND", 1, (540.0, 500.0, 545.0, 503.0), [], 5.0, 3.0, 15.0),
        PouredIsland("p1", "POUR_L1_GND", "GND", 1, (560.0, 500.0, 565.5, 505.3), [], 5.5, 5.3, 29.15),
    ]

    # 1) Tiny < 30 mil^2 boolean micro-dots alone -> 0 P17 errors, micro_dots_ignored_total == 4!
    rep_dots = audit_pcb_geometry(_make_island_pcb([stitched_main, *micro_dots]))
    assert not any(f["gate"] == "P17_POUR_COPPER_ISLANDS" for f in rep_dots["findings"])
    pi_aud = rep_dots["summary"]["poured_islands_audit"]
    assert pi_aud["micro_dots_ignored_total"] == 4
    assert pi_aud["dead_islands_total"] == 0
    assert pi_aud["p17_error_count"] == 0

    # 2) ONE real unanchored dead island >= 30 mil^2 (35 mil^2) -> MUST strictly error!
    real_dead = PouredIsland(
        "p1", "POUR_L1_GND", "GND", 1, (700.0, 500.0, 707.0, 505.0),
        [(700.0, 500.0), (707.0, 500.0), (707.0, 505.0), (700.0, 505.0)], 7.0, 5.0, 35.0,
    )
    rep_dead = audit_pcb_geometry(_make_island_pcb([stitched_main, *micro_dots, real_dead]))
    assert rep_dead["passed"] is False
    assert rep_dead["summary"]["poured_islands_audit"]["dead_islands_total"] == 1
    assert any(f["gate"] == "P17_POUR_COPPER_ISLANDS" and f["severity"] == "error" for f in rep_dead["findings"])

    # 3) ONE large unstitched outer island (has GND track, 0 vias) -> MUST strictly error!
    pcb_unst = _make_island_pcb([
        stitched_main,
        PouredIsland(
            "p1", "POUR_L1_GND", "GND", 1, (700.0, 600.0, 920.0, 820.0),
            [(700.0, 600.0), (920.0, 600.0), (920.0, 820.0), (700.0, 820.0)], 220.0, 220.0, 48400.0,
        ),
    ])
    pcb_unst.tracks.append(PcbTrack("t_g1", "GND", 1, 750.0, 700.0, 850.0, 700.0, 10.0))
    rep_unst = audit_pcb_geometry(pcb_unst)
    assert rep_unst["passed"] is False
    assert any(f["gate"] == "P17_POUR_COPPER_ISLANDS" and "unstitched 0-via outer" in f["msg"] for f in rep_unst["findings"])

    # 4) Edge-overhang calibration: score_pcb_layout honors board_plan.edge_overhang_allow, and
    #    calibrate_eprj3_drc_edge_overhang exempts ONLY connector mechanical/GND shell pads (never signal/power/tracks!)
    j5 = PcbComponent(
        "j5",
        "J5",
        1,
        500.0,
        985.0,
        0.0,
        mpn="TYPE-C-16P",
        footprint_name="USB-C-SMD_16P",
        pads=[
            PcbPad("SH1", "j5_sh1", "GND", 12, 420.0, 1015.0, 40.0, 60.0, 25.0),
            PcbPad("M1", "j5_m1", "", 12, 580.0, 1015.0, 40.0, 60.0, 25.0),
            PcbPad("A6", "j5_dp", "USB_DP", 1, 500.0, 995.0, 12.0, 30.0),
            PcbPad("A4", "j5_vbus", "VBUS_5V", 1, 470.0, 995.0, 16.0, 30.0),
        ],
        bbox=(400.0, 940.0, 600.0, 1045.0),  # overhangs north edge (y=1000) by 45 mil (<= 180 mil)
    )
    u1 = PcbComponent(
        "u1", "U1", 1, 200.0, 995.0, 0.0, mpn="MCU", footprint_name="QFN-16",
        pads=[PcbPad("1", "u1_1", "GND", 1, 200.0, 995.0, 16.0, 16.0)],
        bbox=(180.0, 960.0, 220.0, 1010.0),
    )
    pcb_ov = ParsedPcb(
        title="EdgeOvCal", uuid="eov",
        board_bbox=(0.0, 0.0, 1000.0, 1000.0),
        board_outline=[(0.0, 0.0), (1000.0, 0.0), (1000.0, 1000.0), (0.0, 1000.0)],
        cutouts=[], layers={1: {}, 2: {}}, nets={"GND", "USB_DP", "VBUS_5V"},
        components={"J5": j5}, tracks=[], vias=[], regions=[], pours=[], poured_count=0, silk_texts=[],
    )
    src = Source("synthetic://v53-ov", "fab", "2L")
    bp_allow = BoardPlan("JLC-2L-1.6MM", Fabrication(5.0, 5.0, 12.0, 12.0, 12.0, 5.0, src), (), (), (), edge_overhang_allow=True)
    bp_forbid = BoardPlan("JLC-2L-1.6MM", Fabrication(5.0, 5.0, 12.0, 12.0, 12.0, 5.0, src), (), (), (), edge_overhang_allow=False)

    assert audit_pcb_geometry(pcb_ov, board_plan=bp_allow)["layout_score"]["offboard"] == 0
    assert audit_pcb_geometry(pcb_ov, board_plan=bp_forbid)["layout_score"]["offboard"] == 1

    pcb_ov.components["U1"] = u1
    fake_gates = {
        "passed": False,
        "validate": {"errors": 0},
        "erc": {"errors": 0},
        "lint_layout": {"errors": 0},
        "drc": {
            "errors": 5,
            "warnings": 0,
            "findings": [
                {"code": "D003", "level": "error", "net": "GND", "msg": "pad J5.SH1 crosses the board outline"},
                {"code": "D003", "level": "error", "net": "", "msg": "pad J5.M1 is 4.0 mil from the board edge — min 12"},
                {"code": "D003", "level": "error", "net": "USB_DP", "msg": "pad J5.A6 is 5.0 mil from the board edge — min 12"},
                {"code": "D003", "level": "error", "net": "GND", "msg": "pad U1.1 is 5.0 mil from the board edge — min 12"},
                {"code": "D003", "level": "error", "net": "USB_DP", "msg": "track crosses the board outline"},
            ],
        },
    }
    cal = calibrate_eprj3_drc_edge_overhang(pcb_ov, fake_gates, edge_overhang_allow=True)
    assert cal["drc"]["exempted_edge_overhang_d003"] == 2
    assert cal["drc"]["errors"] == 3  # signal pad J5.A6, IC pad U1.1, and track MUST remain errors!
    assert cal["passed"] is False
    by_msg = {f["msg"]: f for f in cal["drc"]["findings"]}
    assert by_msg["pad J5.SH1 crosses the board outline"]["level"] == "info"
    assert by_msg["pad J5.SH1 crosses the board outline"]["exempt"] is True
    assert by_msg["pad J5.M1 is 4.0 mil from the board edge — min 12"]["level"] == "info"
    assert by_msg["pad J5.A6 is 5.0 mil from the board edge — min 12"]["level"] == "error"
    assert by_msg["pad U1.1 is 5.0 mil from the board edge — min 12"]["level"] == "error"
    assert by_msg["track crosses the board outline"]["level"] == "error"

    # When ONLY mechanical/GND shell D003 findings existed, calibration upgrades passed -> True!
    mech_only_gates = {
        "passed": False,
        "validate": {"errors": 0},
        "erc": {"errors": 0},
        "lint_layout": {"errors": 0},
        "drc": {
            "errors": 2,
            "warnings": 0,
            "findings": [
                {"code": "D003", "level": "error", "net": "GND", "msg": "pad J5.SH1 crosses the board outline"},
                {"code": "D003", "level": "error", "net": "", "msg": "pad J5.M1 crosses the board outline"},
            ],
        },
    }
    cal_pass = calibrate_eprj3_drc_edge_overhang(pcb_ov, mech_only_gates, edge_overhang_allow=True)
    assert cal_pass["drc"]["errors"] == 0
    assert cal_pass["passed"] is True
