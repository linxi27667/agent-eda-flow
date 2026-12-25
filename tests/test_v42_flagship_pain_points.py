"""Regression tests for v4.2 fixes discovered on 6L flagship boards."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from agent_eda_flow.eda_client_bridge import lcsc_get_pins
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbPour,
    PcbTrack,
    load_project_docs,
    parse_pcb_from_docs,
)
from agent_eda_flow.hs_router import BusRiverSpec, route_bus_rivers
from agent_eda_flow.pcb_audit import audit_pcb_geometry
from agent_eda_flow.pcb_router import tune_diff_pair_lengths
from agent_eda_flow.pcb_writer import PcbPatch, TrackSpec, write_pcb_patch
from agent_eda_flow.quality_gate import check_build_destination


def test_standard_parts_fixed_lcsc_mappings() -> None:
    parts_path = (
        Path(__file__).resolve().parent.parent
        / "src"
        / "agent_eda_flow"
        / "data"
        / "standard_parts.json"
    )
    data = json.loads(parts_path.read_text(encoding="utf-8"))
    by_id = {p["id"]: p for p in data["parts"]}

    assert by_id["res.45k3_0402"]["lcsc"] == "C26980"
    assert by_id["res.45k3_0402"]["lcsc"] != "C25893"
    assert by_id["cap.18pf_0402_c0g"]["lcsc"] == "C307443"
    assert by_id["cap.18pf_0402_c0g"]["lcsc"] != "C1550"


def test_lcsc_pins_fastpath_skips_multipin_led_and_diode() -> None:
    fake_catalog = [
        {"lcsc": "C2846045", "mpn": "WS2812B-3535", "category": "led", "footprint": "LED-SMD_4P-3535"},
        {"lcsc": "C8678", "mpn": "SS34", "category": "diode", "footprint": "SMA"},
        {"lcsc": "C25744", "mpn": "0402WGF1002TCE", "category": "resistor", "footprint": "R0402"},
    ]
    with (
        patch("agent_eda_flow.parts_catalog._load_merged_catalog_parts", return_value=fake_catalog),
        patch("agent_eda_flow.eda_client_bridge._load_pins_cache", return_value={}),
        patch("agent_eda_flow.eda_client_bridge.get_live_jlc_bridge", return_value=None),
        patch("agent_eda_flow.eda_client_bridge.find_verified_device_pinout", return_value=None),
    ):
        r_res = lcsc_get_pins("C25744", live=False)
        assert r_res["ok"] is True
        assert r_res["source"] == "standard_2pin_passive_fastpath"
        assert r_res["pin_count"] == 2

        # Must NOT short-circuit WS2812B LED or SS34 diode through the 2-pin passive fastpath
        for bad_lcsc in ("C2846045", "C8678"):
            out = lcsc_get_pins(bad_lcsc, live=False)
            assert out.get("source") != "standard_2pin_passive_fastpath"


def test_6l_inner2_coplanar_gnd_pour_allows_signals_while_protecting_l2_and_l5() -> None:
    layers = {
        1: {"layerName": "TopLayer"},
        2: {"layerName": "BottomLayer"},
        15: {"layerName": "Inner1"},
        16: {"layerName": "Inner2"},
        17: {"layerName": "Inner3"},
        18: {"layerName": "Inner4"},
    }
    full_poly = [(20.0, 20.0), (1980.0, 20.0), (1980.0, 1480.0), (20.0, 1480.0)]
    pcb = ParsedPcb(
        title="SixLayerCoplanar",
        uuid="u6l",
        board_bbox=(0.0, 0.0, 2000.0, 1500.0),
        board_outline=[(0.0, 0.0), (2000.0, 0.0), (2000.0, 1500.0), (0.0, 1500.0)],
        cutouts=[],
        layers=layers,
        nets={"GND", "VDD_3V3", "SPI_SCK"},
        components={},
        tracks=[PcbTrack("t_l3", "SPI_SCK", 16, 200.0, 200.0, 800.0, 200.0, 5.0)],
        vias=[],
        regions=[],
        pours=[
            PcbPour("p15", "GND", 15, "POUR_L15", (20.0, 20.0, 1980.0, 1480.0), full_poly),
            PcbPour("p16", "GND", 16, "POUR_L16", (20.0, 20.0, 1980.0, 1480.0), full_poly),
            PcbPour("p17", "VDD_3V3", 17, "POUR_L17", (20.0, 20.0, 1980.0, 1480.0), full_poly),
            PcbPour("p18", "GND", 18, "POUR_L18", (20.0, 20.0, 1980.0, 1480.0), full_poly),
        ],
        poured_count=4,
        silk_texts=[],
    )
    aud_ok = audit_pcb_geometry(pcb)
    assert not any(f["gate"] == "P2_INNER_PLANE_SIGNAL" for f in aud_ok["findings"])

    pcb.tracks.append(PcbTrack("t_bad_l5", "SPI_SCK", 18, 200.0, 400.0, 800.0, 400.0, 5.0))
    aud_bad = audit_pcb_geometry(pcb)
    assert any(f["gate"] == "P2_INNER_PLANE_SIGNAL" for f in aud_bad["findings"])


def test_bus_river_rolls_back_atomically_on_partial_failure() -> None:
    u_src = PcbComponent(
        "u1", "U1", 1, 200.0, 500.0, 0.0,
        pads=[
            PcbPad("1", "e1", "BUS0", 1, 240.0, 460.0, 24.0, 12.0),
            PcbPad("2", "e2", "BUS1", 1, 240.0, 540.0, 24.0, 12.0),
        ],
        bbox=(180.0, 420.0, 260.0, 580.0),
    )
    u_dst = PcbComponent(
        "u2", "U2", 1, 1000.0, 500.0, 0.0,
        pads=[
            PcbPad("1", "e3", "BUS0", 1, 960.0, 460.0, 24.0, 12.0),
            PcbPad("2", "e4", "BUS1", 1, 960.0, 540.0, 24.0, 12.0),
        ],
        bbox=(940.0, 420.0, 1020.0, 580.0),
    )
    # Place a solid GND blocker wall straight across BUS1 so BUS0 can pass but BUS1 fails.
    blocker = PcbComponent(
        "b1", "B1", 1, 600.0, 540.0, 0.0,
        pads=[PcbPad("1", "eb", "GND", 1, 600.0, 540.0, 160.0, 80.0)],
        bbox=(520.0, 500.0, 680.0, 580.0),
    )
    pcb = ParsedPcb(
        title="AtomicRiver",
        uuid="u_ar",
        board_bbox=(0.0, 0.0, 1200.0, 1000.0),
        board_outline=[(0.0, 0.0), (1200.0, 0.0), (1200.0, 1000.0), (0.0, 1000.0)],
        cutouts=[],
        layers={1: {}, 2: {}, 15: {}, 16: {}, 17: {}, 18: {}},
        nets={"BUS0", "BUS1", "GND"},
        components={"U1": u_src, "U2": u_dst, "B1": blocker},
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    # Fully enclose BUS1 destination pad with blocker pads
    blocker.pads.extend([
        PcbPad("2", "eb2", "GND", 1, 960.0, 540.0, 5.0, 5.0),
    ])
    res = route_bus_rivers(
        pcb,
        [BusRiverSpec("PARTIAL_BUS", ("BUS0", "BUS1"), layer_id=1, width_mil=5.0, pitch_mil=14.0, grid_trunk_mode="parallel_river")],
        fab_clearance_mil=4.5,
    )
    assert res["rivers"][0]["rolled_back"] is True
    assert res["rivers"][0]["routed_nets"] == 0
    assert res["tracks"] == []
    assert res["vias"] == []


def test_tune_diff_pair_skips_xtal_and_analog_unless_explicit() -> None:
    raw = [
        TrackSpec(net="P4_XTAL_P", layer_id=1, x1=100.0, y1=200.0, x2=600.0, y2=200.0, width=8.0),
        TrackSpec(net="P4_XTAL_N", layer_id=1, x1=100.0, y1=260.0, x2=540.0, y2=260.0, width=8.0),
        TrackSpec(net="AMP_INP", layer_id=1, x1=100.0, y1=400.0, x2=600.0, y2=400.0, width=8.0),
        TrackSpec(net="AMP_INN", layer_id=1, x1=100.0, y1=460.0, x2=540.0, y2=460.0, width=8.0),
        TrackSpec(net="USB_DP", layer_id=1, x1=100.0, y1=600.0, x2=600.0, y2=600.0, width=8.0),
        TrackSpec(net="USB_DM", layer_id=1, x1=100.0, y1=660.0, x2=540.0, y2=660.0, width=8.0),
    ]
    _, meta = tune_diff_pair_lengths(raw, [], (0.0, 0.0, 1200.0, 900.0))
    tuned_text = " ".join(str(m.get("pair") or "") for m in meta)
    assert "USB_DP" in tuned_text and "USB_DM" in tuned_text
    assert "P4_XTAL" not in tuned_text
    assert "AMP_IN" not in tuned_text


def test_check_build_destination_accepts_manifest_after_native_save(tmp_path: Path) -> None:
    proj = tmp_path / "owned_after_save"
    (proj / "pcb").mkdir(parents=True)
    (proj / "sch" / "doc1").mkdir(parents=True)
    (proj / "pcb" / "PCB1.epcb2").write_text("", encoding="utf-8")
    # Native EasyEDA Pro save strips `_stamp` from `.eprj3`
    (proj / "board.eprj3").write_text(json.dumps({"boards": []}), encoding="utf-8")
    (proj / "agent_build_manifest.json").write_text(
        json.dumps({"schema": "agent-eda-flow/build-manifest/v1", "generator": {"tool": "agent-eda-flow"}}),
        encoding="utf-8",
    )
    check_build_destination(proj, strict=False)

    # Genuine foreign project without owned manifest must still be rejected
    foreign = tmp_path / "foreign_proj"
    (foreign / "pcb").mkdir(parents=True)
    (foreign / "sch" / "doc1").mkdir(parents=True)
    (foreign / "pcb" / "PCB1.epcb2").write_text("", encoding="utf-8")
    (foreign / "other.eprj3").write_text(json.dumps({"boards": []}), encoding="utf-8")
    with pytest.raises(ValueError, match="foreign project"):
        check_build_destination(foreign, strict=False)


def test_pcb_writer_clears_locked_and_rounds_rect_outline_polygon(tmp_path: Path) -> None:
    proj = tmp_path / "board_v42"
    (proj / "pcb").mkdir(parents=True)
    epcb = proj / "pcb" / "PCB1.epcb2"
    def _rec(rtype: str, ticket: int, rid: str, body: dict) -> str:
        return (
            json.dumps({"type": rtype, "ticket": ticket, "id": rid}, separators=(",", ":"))
            + "||"
            + json.dumps(body, separators=(",", ":"))
            + "|"
        )

    header = (
        json.dumps({"type": "DOCHEAD", "ticket": 1}, separators=(",", ":"))
        + "||"
        + json.dumps({"docType": "PCB", "uuid": "p1", "title": "PCB1"}, separators=(",", ":"))
        + "|"
    )
    outline_rec = _rec(
        "POLY",
        2,
        "out1",
        {"partitionId": "", "groupId": 0, "netName": "", "layerId": 11, "width": 10, "path": ["R", 0, 1000, 1000, 1000, 0, 0], "locked": False, "zIndex": -1, "polyType": "BOARD_OUTLINE"},
    )
    line_rec = _rec(
        "LINE",
        3,
        "l1",
        {"partitionId": "", "groupId": 0, "netName": "XTAL_P", "layerId": 1, "startX": 100, "startY": 100, "endX": 200, "endY": 100, "width": 8, "locked": True, "zIndex": -1},
    )
    via_rec = _rec(
        "VIA",
        4,
        "v1",
        {"partitionId": "", "groupId": 0, "netName": "GND", "ruleName": "viaSize", "centerX": 300, "centerY": 300, "holeDiameter": 12, "viaDiameter": 24, "viaType": "NORMAL", "locked": True, "zIndex": -1},
    )
    epcb.write_text("\n".join([header, outline_rec, line_rec, via_rec]) + "\n", encoding="utf-8")
    (proj / "board_v42.eprj3").write_text(
        json.dumps({"schematics": [], "pcbs": [{"uuid": "p1", "name": "PCB1", "file": "pcb/PCB1.epcb2"}]}),
        encoding="utf-8",
    )

    patch_in = PcbPatch(
        clear_existing_tracks=True,
        clear_existing_vias=True,
        clear_locked_tracks=True,
        clear_locked_vias=True,
        board_outline_polygon=[(0.0, 0.0), (2000.0, 0.0), (2000.0, 1500.0), (0.0, 1500.0)],
        board_corner_radius_mil=137.795,
    )
    write_pcb_patch(proj, patch_in)
    raw = epcb.read_text(encoding="utf-8")
    assert '"ARC",90' in raw or '"ARC", 90' in raw
    pcb_after = parse_pcb_from_docs(load_project_docs(proj))
    assert len(pcb_after.tracks) == 0
    assert len(pcb_after.vias) == 0
