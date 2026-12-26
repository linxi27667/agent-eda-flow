"""v6.4 Comprehensive Tests: Delay-Budget Timing Engine, Detour Shortening & Disciplined Serpentines,
Native PCB `NET` Color/Class/Diff/Equal-Length Round-Trip, Unified 3-View & Blind-Review Export,
and Objective Routing Quality Extraction.
"""

from __future__ import annotations

import json
import math
import os
import zipfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from agent_eda_flow import board_views, hs_router, pcb_writer
from agent_eda_flow.candidate_optimizer import describe_pcb_geometry
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbSilkText,
    PcbTrack,
    PcbVia,
    load_project_docs,
    parse_pcb_from_docs,
)
from agent_eda_flow.pcb_writer import TrackSpec, ViaSpec
from agent_eda_flow.stackup_resolver import resolve_stackup


def _mk_pcb(
    *,
    title: str = "V64_SYNTH_BOARD",
    components: dict[str, PcbComponent] | None = None,
    tracks: list[PcbTrack] | None = None,
    vias: list[PcbVia] | None = None,
    silk_texts: list[PcbSilkText] | None = None,
    nets: set[str] | None = None,
    layers: tuple[int, ...] = (1, 2, 15, 16, 17, 18),
    width_mil: float = 3000.0,
    height_mil: float = 2200.0,
) -> ParsedPcb:
    comps = dict(components or {})
    trks = list(tracks or [])
    vs = list(vias or [])
    all_nets = set(nets or set())
    for c in comps.values():
        for p in c.pads:
            if p.net:
                all_nets.add(p.net)
    for t in trks:
        if t.net:
            all_nets.add(t.net)
    return ParsedPcb(
        title=title,
        uuid="v64-synth-pcb-uuid",
        board_bbox=(0.0, 0.0, width_mil, height_mil),
        board_outline=[(0.0, 0.0), (width_mil, 0.0), (width_mil, height_mil), (0.0, height_mil)],
        cutouts=[],
        layers={lid: {"layerId": lid, "use": True} for lid in layers},
        nets=all_nets,
        components=comps,
        tracks=trks,
        vias=vs,
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=list(silk_texts or []),
    )


def _mk_two_pad_bus_pcb(
    nets: list[str],
    *,
    x_start: float = 300.0,
    x_end: float = 1700.0,
    y_base: float = 300.0,
    y_step: float = 140.0,
    layer_id: int = 1,
    layers: tuple[int, ...] = (1, 2, 15, 16, 17, 18),
) -> ParsedPcb:
    pads_u1: list[PcbPad] = []
    pads_u2: list[PcbPad] = []
    for i, net in enumerate(nets):
        y = y_base + i * y_step
        pads_u1.append(PcbPad(f"A{i + 1}", f"p1_{i}", net, layer_id, x_start, y, 16.0, 16.0))
        pads_u2.append(PcbPad(f"B{i + 1}", f"p2_{i}", net, layer_id, x_end, y, 16.0, 16.0))
    u1 = PcbComponent(
        "c1", "U1", layer_id, x_start, y_base, 0.0, "BGA", pads=pads_u1, bbox=(x_start - 30, y_base - 30, x_start + 30, y_base + len(nets) * y_step)
    )
    u2 = PcbComponent(
        "c2", "U2", layer_id, x_end, y_base, 0.0, "IC", pads=pads_u2, bbox=(x_end - 30, y_base - 30, x_end + 30, y_base + len(nets) * y_step)
    )
    return _mk_pcb(components={"U1": u1, "U2": u2}, layers=layers, width_mil=max(2400.0, x_end + 600.0), height_mil=max(1800.0, y_base + len(nets) * y_step + 400.0))


def _make_minimal_epcb2_text(
    *,
    nets: Sequence[str],
    existing_net_attrs: dict[str, dict[str, Any]] | None = None,
) -> str:
    """Build a valid minimal EasyEDA Pro V4 `.epcb2` container with pads, tracks, vias, and `NET` records."""
    lines: list[str] = []
    # Minimal footprint doc with 2 pads
    lines.append('{"type":"DOCHEAD","ticket":1}||{"docType":"FOOTPRINT","uuid":"fp-2p","client":"test"}|')
    lines.append('{"type":"META","ticket":2,"id":"META"}||{"title":"R0402"}|')
    lines.append('{"type":"CANVAS","ticket":3,"id":"c0"}||{"originX":0,"originY":0}|')
    lines.append('{"type":"PAD","ticket":4,"id":"pad1"}||{"layerId":1,"padNumber":"1","x":-20,"y":0,"width":20,"height":20,"shape":"RECT"}|')
    lines.append('{"type":"PAD","ticket":5,"id":"pad2"}||{"layerId":1,"padNumber":"2","x":20,"y":0,"width":20,"height":20,"shape":"RECT"}|')

    # PCB doc
    lines.append('{"type":"DOCHEAD","ticket":1}||{"docType":"PCB","uuid":"pcb-v64","client":"test"}|')
    t = 2
    lines.append(f'{{"type":"META","ticket":{t},"id":"META"}}||{{"title":"V64_COLOR_TEST"}}|')
    t += 1
    lines.append(f'{{"type":"LAYER","ticket":{t},"id":"L1"}}||{{"layerId":1,"name":"TopLayer","use":true,"show":true}}|')
    t += 1
    lines.append(f'{{"type":"LAYER","ticket":{t},"id":"L2"}}||{{"layerId":2,"name":"BottomLayer","use":true,"show":true}}|')
    t += 1
    lines.append(
        f'{{"type":"POLY","ticket":{t},"id":"bo1"}}||{{"layerId":11,"polyType":"BOARD_OUTLINE","width":10,"path":["R",0,1600,2200,1600,0,0],"locked":false}}|'
    )
    t += 1
    lines.append(f'{{"type":"NET","ticket":{t},"id":"[\\"NET\\",\\"\\"]"}}|||')
    t += 1

    ex_map = existing_net_attrs or {}
    for n in nets:
        body = {
            "netType": None,
            "specialColor": None,
            "retLine": True,
            "differentialName": None,
            "isPositiveNet": False,
            "equalLengthGroupName": None,
        }
        if n in ex_map:
            body.update(ex_map[n])
        nid = json.dumps(["NET", n], separators=(",", ":"))
        lines.append(f'{{"type":"NET","ticket":{t},"id":{json.dumps(nid)}}}||{json.dumps(body, separators=(",", ":"))}|')
        t += 1

    # Add two components connected across the first two nets plus tracks & a via
    for ci, (des, cx, cy) in enumerate((("U1", 300.0, 500.0), ("U2", 1400.0, 500.0))):
        cid = f"comp_{ci}"
        lines.append(
            f'{{"type":"COMPONENT","ticket":{t},"id":"{cid}"}}||{{"layerId":1,"x":{cx},"y":{cy},"angle":0,"locked":false}}|'
        )
        t += 1
        lines.append(
            f'{{"type":"ATTR","ticket":{t},"id":"{cid}_d"}}||{{"parentId":"{cid}","key":"Designator","value":"{des}","layerId":3,"x":{cx},"y":{cy + 40},"fontSize":35,"angle":0,"mirror":false}}|'
        )
        t += 1
        lines.append(
            f'{{"type":"ATTR","ticket":{t},"id":"{cid}_f"}}||{{"parentId":"{cid}","key":"Footprint","value":"fp-2p"}}|'
        )
        t += 1
        if len(nets) >= 2:
            pn1 = json.dumps(["PAD_NET", cid, "1"], separators=(",", ":"))
            pn2 = json.dumps(["PAD_NET", cid, "2"], separators=(",", ":"))
            lines.append(
                f'{{"type":"PAD_NET","ticket":{t},"id":{json.dumps(pn1)}}}||{{"parentId":"{cid}","padNumber":"1","netName":{json.dumps(nets[0])}}}|'
            )
            t += 1
            lines.append(
                f'{{"type":"PAD_NET","ticket":{t},"id":{json.dumps(pn2)}}}||{{"parentId":"{cid}","padNumber":"2","netName":{json.dumps(nets[1])}}}|'
            )
            t += 1

    for idx, n in enumerate(nets[:6]):
        y = 300.0 + idx * 80.0
        lines.append(
            f'{{"type":"LINE","ticket":{t},"id":"trk_{idx}"}}||{{"netName":{json.dumps(n)},"layerId":1,"startX":320,"startY":{y},"endX":1380,"endY":{y},"width":5,"locked":false}}|'
        )
        t += 1
    lines.append(
        f'{{"type":"VIA","ticket":{t},"id":"via_0"}}||{{"netName":{json.dumps(nets[0])},"centerX":800,"centerY":300,"holeDiameter":8,"viaDiameter":16,"viaType":"NORMAL","locked":false}}|'
    )
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# (a) INCOMPLETE Gate: RGMII missing TXD0 & eMMC D4 disconnected stub
# ---------------------------------------------------------------------------


def test_v64_incomplete_rgmii_missing_txd0_and_emmc_d4_stub_zero_copper_mutation() -> None:
    st6 = resolve_stackup(stackup_code="JLC06161H-3313")

    # RGMII0_TX missing TXD0
    rgmii_nets = ["RGMII0_TXD0", "RGMII0_TXD1", "RGMII0_TXD2", "RGMII0_TXD3", "RGMII0_TXEN", "RGMII0_TXCLK"]
    pcb_rgmii = _mk_two_pad_bus_pcb(rgmii_nets, x_start=300.0, x_end=1500.0, y_base=300.0, y_step=90.0)
    rgmii_tracks = [
        TrackSpec(n, 1, 300.0, 300.0 + i * 90.0, 1500.0, 300.0 + i * 90.0, 5.0, False)
        for i, n in enumerate(rgmii_nets)
        if n != "RGMII0_TXD0"
    ]
    orig_rgmii = list(rgmii_tracks)
    out_r, rep_r = hs_router.tune_length_groups(
        pcb_rgmii,
        rgmii_tracks,
        [],
        [hs_router.LengthGroupSpec("RGMII0_TX", tuple(rgmii_nets), max_skew_mil=100.0, timing_budget_ps=50.0)],
        clearance_mil=4.5,
        resolved_stackup=st6,
        package_delay_reference_plane="PCB_PAD_TO_PAD",
    )
    assert out_r == orig_rgmii, "RGMII missing TXD0 must leave copper 100% untouched"
    assert rep_r[0]["status"] == "INCOMPLETE"
    assert rep_r[0]["converged"] is False
    assert rep_r[0]["missing_nets"] == ["RGMII0_TXD0"]
    assert rep_r[0]["tuned_nets"] == 0

    # eMMC D4 disconnected 3.50 mm (~138 mil) stub
    emmc_nets = [f"EMMC_D{i}" for i in range(8)]
    pcb_emmc = _mk_two_pad_bus_pcb(emmc_nets, x_start=300.0, x_end=1500.0, y_base=250.0, y_step=80.0)
    emmc_tracks: list[TrackSpec] = []
    for i, n in enumerate(emmc_nets):
        y = 250.0 + i * 80.0
        if n == "EMMC_D4":
            emmc_tracks.append(TrackSpec(n, 1, 300.0, y, 437.8, y, 5.0, False))
        else:
            emmc_tracks.append(TrackSpec(n, 1, 300.0, y, 1500.0, y, 5.0, False))
    orig_emmc = list(emmc_tracks)
    out_e, rep_e = hs_router.tune_length_groups(
        pcb_emmc,
        emmc_tracks,
        [],
        [hs_router.LengthGroupSpec("EMMC_DATA", tuple(emmc_nets), max_skew_mil=80.0, timing_budget_ps=35.0)],
        clearance_mil=4.5,
        resolved_stackup=st6,
        package_delay_reference_plane="PCB_PAD_TO_PAD",
    )
    assert out_e == orig_emmc, "eMMC D4 stub must leave copper 100% untouched"
    assert rep_e[0]["status"] == "INCOMPLETE"
    assert rep_e[0]["converged"] is False
    assert rep_e[0]["disconnected_nets"] == ["EMMC_D4"]
    assert rep_e[0]["tuned_nets"] == 0


# ---------------------------------------------------------------------------
# (b) Delay Engine Physics (Microstrip vs Stripline, Via Z, Package Delay)
#     & UNMEASURED / FAIL / PASS 4-State Semantics
# ---------------------------------------------------------------------------


def test_v64_propagation_delay_microstrip_vs_stripline_via_z_and_model_gaps() -> None:
    st6 = resolve_stackup(stackup_code="JLC06161H-3313")
    pcb = _mk_two_pad_bus_pcb(["SIG_MS", "SIG_SL"], x_start=300.0, x_end=1300.0, y_base=400.0, y_step=200.0)

    # Identical 1000 mil horizontal trace on L1 (outer microstrip) vs L3/eda=16 (inner stripline)
    t_ms = [TrackSpec("SIG_MS", 1, 300.0, 400.0, 1300.0, 400.0, 5.0, False)]
    t_sl = [TrackSpec("SIG_SL", 16, 300.0, 600.0, 1300.0, 600.0, 5.0, False)]
    # Add two vias connecting L1 pads to L3 stripline on SIG_SL
    v_sl = [
        ViaSpec("SIG_SL", 300.0, 600.0, via_d=14.0, hole_d=8.0),
        ViaSpec("SIG_SL", 1300.0, 600.0, via_d=14.0, hole_d=8.0),
    ]

    d_ms = hs_router.compute_path_propagation_delay_ps(
        pcb, t_ms, [], "SIG_MS", st6, package_delay_ps={"SIG_MS": 12.5}, package_delay_reference_plane="DIE_TO_BALL"
    )
    d_sl = hs_router.compute_path_propagation_delay_ps(
        pcb, t_sl, v_sl, "SIG_SL", st6, package_delay_ps={"SIG_SL": 12.5}, package_delay_reference_plane="DIE_TO_BALL"
    )
    assert d_ms["model_complete"] is True and d_ms["timing_model_gaps"] == []
    assert d_sl["model_complete"] is True and d_sl["timing_model_gaps"] == []
    assert d_ms["layer_breakdown"][0]["geometry_mode"] == "microstrip"
    assert d_sl["layer_breakdown"][0]["geometry_mode"] in {"stripline", "asymmetric_stripline"}
    # Inner stripline has higher Er_eff -> strictly slower velocity -> higher trace delay for same 1000 mil!
    assert d_sl["layer_breakdown"][0]["er_eff"] > d_ms["layer_breakdown"][0]["er_eff"]
    assert d_sl["trace_delay_ps"] > d_ms["trace_delay_ps"] + 10.0
    # Via Z-axis delay is strictly positive for L1 <-> L3 transitions
    assert d_sl["via_count"] == 2
    assert d_sl["via_z_length_mil"] > 0.0
    assert d_sl["via_delay_ps"] > 0.5
    assert abs(d_ms["total_delay_ps"] - (d_ms["pcb_delay_ps"] + 12.5)) < 1e-3

    # Missing stackup -> explicit timing_model_gaps, total_delay_ps=None (never fabricate!)
    d_no_st = hs_router.compute_path_propagation_delay_ps(pcb, t_ms, [], "SIG_MS", None)
    assert d_no_st["model_complete"] is False
    assert d_no_st["total_delay_ps"] is None
    assert "missing_resolved_stackup" in d_no_st["timing_model_gaps"]
    assert "missing_package_delay_model" in d_no_st["timing_model_gaps"]

    # Stackup present, package_delay omitted WITHOUT explicit PCB-only reference plane -> flags missing_package_delay_model!
    d_no_pkg = hs_router.compute_path_propagation_delay_ps(pcb, t_ms, [], "SIG_MS", st6)
    assert d_no_pkg["model_complete"] is False
    assert d_no_pkg["total_delay_ps"] is None
    assert d_no_pkg["pcb_delay_ps"] is not None
    assert "missing_package_delay_model" in d_no_pkg["timing_model_gaps"]


def test_v64_timing_budget_unmeasured_fail_and_cross_layer_ps_pass() -> None:
    st6 = resolve_stackup(stackup_code="JLC06161H-3313")
    nets = ["SIG_L1_FAST", "SIG_L3_SLOW"]
    pads_u1 = [
        PcbPad("A1", "p1_0", "SIG_L1_FAST", 1, 300.0, 400.0, 16.0, 16.0),
        PcbPad("A2", "p1_1", "SIG_L3_SLOW", 1, 300.0, 700.0, 16.0, 16.0),
    ]
    pads_u2 = [
        PcbPad("B1", "p2_0", "SIG_L1_FAST", 1, 1500.0, 400.0, 16.0, 16.0),
        PcbPad("B2", "p2_1", "SIG_L3_SLOW", 1, 1500.0, 700.0, 16.0, 16.0),
    ]
    pcb = _mk_pcb(
        components={
            "U1": PcbComponent("c1", "U1", 1, 300.0, 550.0, 0.0, "BGA", pads=pads_u1),
            "U2": PcbComponent("c2", "U2", 1, 1500.0, 550.0, 0.0, "BGA", pads=pads_u2),
        }
    )
    # Same 1200 mil physical length, but L3 stripline is slower in ps!
    tracks = [
        TrackSpec("SIG_L1_FAST", 1, 300.0, 400.0, 1500.0, 400.0, 5.0, False),
        TrackSpec("SIG_L3_SLOW", 16, 300.0, 700.0, 1500.0, 700.0, 5.0, False),
    ]
    vias = [
        ViaSpec("SIG_L3_SLOW", 300.0, 700.0, 14.0, 8.0),
        ViaSpec("SIG_L3_SLOW", 1500.0, 700.0, 14.0, 8.0),
    ]

    # 1) UNMEASURED when timing_budget_ps is given WITHOUT stackup OR WITHOUT package delay model
    t_unm1, r_unm1 = hs_router.tune_length_groups(
        pcb, tracks, vias,
        [hs_router.LengthGroupSpec("PS_NO_ST", tuple(nets), max_skew_mil=None, timing_budget_ps=10.0)],
        resolved_stackup=None,
    )
    assert t_unm1 == tracks
    assert r_unm1[0]["status"] == "UNMEASURED"
    assert "missing_resolved_stackup" in r_unm1[0]["timing_model_gaps"]

    t_unm2, r_unm2 = hs_router.tune_length_groups(
        pcb, tracks, vias,
        [hs_router.LengthGroupSpec("PS_NO_PKG", tuple(nets), max_skew_mil=None, timing_budget_ps=10.0)],
        resolved_stackup=st6,
        package_delay_ps=None,
        package_delay_reference_plane=None,
    )
    assert t_unm2 == tracks
    assert r_unm2[0]["status"] == "UNMEASURED"
    assert "missing_package_delay_model" in r_unm2[0]["timing_model_gaps"]

    # 2) FAIL + fallback_to_trunk_required=True when locked tracks exceed ps budget
    locked_tracks = [TrackSpec(t.net, t.layer_id, t.x1, t.y1, t.x2, t.y2, t.width, True) for t in tracks]
    t_fail, r_fail = hs_router.tune_length_groups(
        pcb, locked_tracks, vias,
        [hs_router.LengthGroupSpec("PS_FAIL", tuple(nets), max_skew_mil=None, timing_budget_ps=5.0)],
        resolved_stackup=st6,
        package_delay_reference_plane="PCB_PAD_TO_PAD",
    )
    assert t_fail == locked_tracks
    assert r_fail[0]["status"] == "FAIL"
    assert r_fail[0]["fallback_to_trunk_required"] is True
    assert r_fail[0]["old_spread_ps"] > 15.0

    # 3) PASS when substantiated stackup + ps budget lets faster L1 microstrip lengthen to match L3 stripline arrival!
    t_pass, r_pass = hs_router.tune_length_groups(
        pcb, tracks, vias,
        [hs_router.LengthGroupSpec("PS_CROSS_LAYER_PASS", tuple(nets), max_skew_mil=None, timing_budget_ps=8.0, budget_source="JEDEC_LPDDR4X")],
        clearance_mil=4.5,
        resolved_stackup=st6,
        package_delay_ps={"SIG_L1_FAST": 10.0, "SIG_L3_SLOW": 10.0},
        package_delay_reference_plane="DIE_TO_BALL",
    )
    assert r_pass[0]["status"] == "PASS"
    assert r_pass[0]["converged"] is True
    assert r_pass[0]["old_spread_ps"] > 15.0
    assert r_pass[0]["new_spread_ps"] <= 8.0
    assert r_pass[0]["fallback_to_trunk_required"] is False
    assert r_pass[0]["post_tune_verified"] is True
    assert len(r_pass[0]["meander_locations"]) >= 1
    assert r_pass[0]["self_coupling_ok"] is True


# ---------------------------------------------------------------------------
# (c) Excessive Detour Shortening + Reserved-Zone Disciplined Serpentines
# ---------------------------------------------------------------------------


def test_v64_shorten_detours_before_meander_and_reserved_zone_3w_hygiene() -> None:
    nets = ["D0", "D1", "D2", "D3"]
    pcb = _mk_two_pad_bus_pcb(nets, x_start=300.0, x_end=1700.0, y_base=400.0, y_step=160.0)

    # Part 1: D0 has an excessive 450 mil detour (ratio = 1850 / 1400 = 1.32 > 1.20)
    tracks_detour = [
        TrackSpec("D0", 1, 300.0, 400.0, 300.0, 175.0, 5.0, False),
        TrackSpec("D0", 1, 300.0, 175.0, 1700.0, 175.0, 5.0, False),
        TrackSpec("D0", 1, 1700.0, 175.0, 1700.0, 400.0, 5.0, False),
        TrackSpec("D1", 1, 300.0, 560.0, 1700.0, 560.0, 5.0, False),
        TrackSpec("D2", 1, 300.0, 720.0, 1700.0, 720.0, 5.0, False),
        TrackSpec("D3", 1, 300.0, 880.0, 1700.0, 880.0, 5.0, False),
    ]
    out_d, rep_d = hs_router.tune_length_groups(
        pcb,
        tracks_detour,
        [],
        [hs_router.LengthGroupSpec("DETOUR_FIRST", tuple(nets), max_skew_mil=25.0)],
        clearance_mil=4.5,
    )
    assert rep_d[0]["status"] == "PASS"
    assert rep_d[0]["detours_shortened_count"] >= 1
    assert rep_d[0]["detour_length_saved_mm"] > 10.0
    assert rep_d[0]["new_spread_mil"] <= 1.0
    assert len(out_d) == 4, "Shortening D0 detour eliminates need for ANY meanders on D1..D3!"

    # Part 2: Genuine length deficit tuned strictly inside `reserved_zone_bbox` with >= 3W anti-self-coupling!
    # Lock D0 with a real 100 mil obstacle detour (cannot shorten), so D1..D3 must meander inside X=[700, 1300].
    tracks_rz = [
        TrackSpec("D0", 1, 300.0, 400.0, 300.0, 350.0, 5.0, True),
        TrackSpec("D0", 1, 300.0, 350.0, 1700.0, 350.0, 5.0, True),
        TrackSpec("D0", 1, 1700.0, 350.0, 1700.0, 400.0, 5.0, True),
        TrackSpec("D1", 1, 300.0, 560.0, 1700.0, 560.0, 5.0, False),
        TrackSpec("D2", 1, 300.0, 720.0, 1700.0, 720.0, 5.0, False),
        TrackSpec("D3", 1, 300.0, 880.0, 1700.0, 880.0, 5.0, False),
    ]
    rz_bbox = (650.0, 480.0, 1350.0, 960.0)
    out_rz, rep_rz = hs_router.tune_length_groups(
        pcb,
        tracks_rz,
        [],
        [
            hs_router.LengthGroupSpec(
                "RZ_BUS",
                tuple(nets),
                max_skew_mil=25.0,
                reserved_zone_bbox=rz_bbox,
                min_pitch_to_width_ratio=3.0,
                min_lead_straight_mil=15.0,
                neighbor_clearance_mil=12.0,
                max_meander_amp_mil=42.0,
            )
        ],
        clearance_mil=5.0,
    )
    r_rz = rep_rz[0]
    assert r_rz["status"] == "PASS"
    assert r_rz["new_spread_mil"] < r_rz["old_spread_mil"]
    assert r_rz["new_spread_mil"] <= 25.0
    assert r_rz["self_coupling_ok"] is True
    assert r_rz["neighbor_crosstalk_ok"] is True
    assert len(r_rz["meander_locations"]) >= 3
    for loc in r_rz["meander_locations"]:
        assert loc["in_reserved_zone"] is True
        bx1, by1, bx2, by2 = loc["bbox_mil"]
        assert rz_bbox[0] <= bx1 <= bx2 <= rz_bbox[2], f"Meander escaped reserved X zone: {loc}"
        assert rz_bbox[1] <= by1 <= by2 <= rz_bbox[3], f"Meander escaped reserved Y zone: {loc}"
        assert loc["min_self_gap_mil"] is None or loc["min_self_gap_mil"] >= 14.5
        assert loc["lead_in_mil"] >= 15.0 and loc["lead_out_mil"] >= 15.0
    # Verify all generated meander tracks are strictly octilinear 0/45/90 deg
    for t in out_rz:
        assert hs_router._is_octilinear_seg((t.x1, t.y1), (t.x2, t.y2), tol_deg=1.5)


# ---------------------------------------------------------------------------
# (d) Differential Pair Intra-Pair Phase Bump vs Inter-Pair Common-Mode
#     & No Silent Pair Split + Fallback Flag
# ---------------------------------------------------------------------------


def test_v64_diff_pair_intra_vs_common_mode_and_no_silent_split() -> None:
    st6 = resolve_stackup(stackup_code="JLC06161H-3313")
    dp_nets = ["MIPI_D0_P", "MIPI_D0_N", "MIPI_D1_P", "MIPI_D1_N"]
    pcb = _mk_pcb(nets=set(dp_nets), width_mil=2400.0, height_mil=1600.0)

    # Pair 0 has an intra-pair launch mismatch of 30 mil (D0_P shorter near X=300..520) AND
    # is 140 mil shorter overall than Pair 1 (requiring inter-pair common-mode trombone!).
    tracks = [
        # Pair 0 launch (asymmetric P vs N) + long coupled trunk X=520..1420 (pitch=10 mil, width=4.5 mil)
        TrackSpec("MIPI_D0_P", 16, 300.0, 400.0, 520.0, 400.0, 4.5, False),
        TrackSpec("MIPI_D0_P", 16, 520.0, 400.0, 1420.0, 400.0, 4.5, False),
        TrackSpec("MIPI_D0_N", 16, 300.0, 425.0, 300.0, 410.0, 4.5, False),
        TrackSpec("MIPI_D0_N", 16, 300.0, 410.0, 520.0, 410.0, 4.5, False),
        TrackSpec("MIPI_D0_N", 16, 520.0, 410.0, 1420.0, 410.0, 4.5, False),
        # Pair 1 longer coupled trunk (1280 mil each)
        TrackSpec("MIPI_D1_P", 16, 300.0, 760.0, 1580.0, 760.0, 4.5, False),
        TrackSpec("MIPI_D1_N", 16, 300.0, 770.0, 1580.0, 770.0, 4.5, False),
    ]

    # Step 1: Intra-pair phase matching corrects D0_P vs D0_N near launch without touching D1!
    t_intra, rep_intra = hs_router.tune_diff_pair_intra_skew(
        pcb,
        tracks,
        [],
        "MIPI_D0_P",
        "MIPI_D0_N",
        max_intra_skew_mil=4.0,
        resolved_stackup=st6,
        package_delay_reference_plane="PCB_PAD_TO_PAD",
        clearance_mil=4.5,
    )
    assert rep_intra["mode"] == "intra_pair_phase_bump"
    assert rep_intra["status"] == "PASS"
    assert rep_intra["skew_before_mil"] == pytest.approx(15.0, abs=0.5)
    assert rep_intra["skew_after_mil"] <= 4.0
    assert len(rep_intra["compensation_locations"]) == 1

    # Step 2: Inter-pair common-mode tuning via tune_length_groups matches Pair 0 to Pair 1 together!
    t_cm, rep_cm = hs_router.tune_length_groups(
        pcb,
        tracks,
        [],
        [
            hs_router.LengthGroupSpec(
                "MIPI_LANES",
                tuple(dp_nets),
                max_skew_mil=25.0,
                intra_pair_max_skew_mil=5.0,
                diff_pairs=(("MIPI_D0_P", "MIPI_D0_N"), ("MIPI_D1_P", "MIPI_D1_N")),
            )
        ],
        clearance_mil=4.5,
        resolved_stackup=st6,
        package_delay_reference_plane="PCB_PAD_TO_PAD",
    )
    rc = rep_cm[0]
    assert rc["status"] == "PASS"
    assert rc["coupled_pairs_tuned"] >= 1
    assert len(rc["intra_pair_tuning"]) == 2
    assert len(rc["common_mode_tuning"]) >= 1
    assert rc["new_spread_mil"] <= 25.0
    assert hs_router._pair_is_physically_coupled(t_cm, "MIPI_D0_P", "MIPI_D0_N") is True

    # Step 3: Negative case — block Pair 0 tightly on both sides so common-mode cannot fit:
    # MUST NOT split pair, MUST mark FAIL + diff_pair_split_prevented + fallback_to_trunk_required=True!
    blocked = [
        TrackSpec("MIPI_D0_P", 16, 400.0, 400.0, 1000.0, 400.0, 4.5, False),
        TrackSpec("MIPI_D0_N", 16, 400.0, 409.5, 1000.0, 409.5, 4.5, False),
        TrackSpec("MIPI_D1_P", 16, 400.0, 760.0, 1300.0, 760.0, 4.5, False),
        TrackSpec("MIPI_D1_N", 16, 400.0, 769.5, 1300.0, 769.5, 4.5, False),
        TrackSpec("WALL_TOP", 16, 380.0, 384.0, 1020.0, 384.0, 5.0, True),
        TrackSpec("WALL_BOT", 16, 380.0, 425.0, 1020.0, 425.0, 5.0, True),
    ]
    t_blk, rep_blk = hs_router.tune_length_groups(
        pcb,
        blocked,
        [],
        [
            hs_router.LengthGroupSpec(
                "MIPI_BLOCKED",
                tuple(dp_nets),
                max_skew_mil=25.0,
                diff_pairs=(("MIPI_D0_P", "MIPI_D0_N"), ("MIPI_D1_P", "MIPI_D1_N")),
            )
        ],
        clearance_mil=4.5,
    )
    assert t_blk == blocked
    assert rep_blk[0]["status"] == "FAIL"
    assert ["MIPI_D0_P", "MIPI_D0_N"] in (rep_blk[0].get("diff_pair_split_prevented") or [])
    assert rep_blk[0]["fallback_to_trunk_required"] is True


# ---------------------------------------------------------------------------
# (g) Readback-Verified Cleanup: Redundant Layer-Bounce Removal & Glossing
# ---------------------------------------------------------------------------


def test_v64_cleanup_removes_redundant_layer_bounces_and_verifies_readback() -> None:
    pcb = _mk_two_pad_bus_pcb(["SIG_BOUNCE"], x_start=300.0, x_end=1400.0, y_base=500.0, y_step=100.0, layer_id=1)
    # Unnecessary L1 -> Via -> L16 -> Via -> L1 bounce with zero obstacles on L1 + collinear fragment splits
    tracks = [
        TrackSpec("SIG_BOUNCE", 1, 300.0, 500.0, 600.0, 500.0, 5.0, False),
        TrackSpec("SIG_BOUNCE", 16, 600.0, 500.0, 1000.0, 500.0, 5.0, False),
        TrackSpec("SIG_BOUNCE", 1, 1000.0, 500.0, 1200.0, 500.0, 5.0, False),
        TrackSpec("SIG_BOUNCE", 1, 1200.0, 500.0, 1400.0, 500.0, 5.0, False),
    ]
    vias = [
        ViaSpec("SIG_BOUNCE", 600.0, 500.0, 14.0, 8.0, False),
        ViaSpec("SIG_BOUNCE", 1000.0, 500.0, 14.0, 8.0, False),
    ]
    out_t, out_v, crep = hs_router.cleanup_pcb_routing(
        pcb, tracks, vias, fab_clearance_mil=4.5, remove_redundant_vias=True, plan_silkscreen=True
    )
    assert crep["readback_verified"] is True
    assert crep["redundant_bounces_removed"] == 1
    assert crep["vias_removed"] == 2
    assert len(out_v) == 0
    assert len(out_t) == 1
    assert crep["rolled_back_nets"] == []
    assert crep["silkscreen_updates_planned"] == 2
    ok_conn, _rsn, _tc = hs_router._verify_net_connected_full(pcb, "SIG_BOUNCE", out_t, out_v)
    assert ok_conn is True


# ---------------------------------------------------------------------------
# (e) Native NET Attributes Round-Trip (.epcb2 & .epro2) + Zero Copper Mutation
# ---------------------------------------------------------------------------


def test_v64_native_net_attributes_roundtrip_epcb2_and_epro2_preserve_manual_and_geometry(tmp_path: Path) -> None:
    nets = [
        "DDR_DQ0_A",
        "DDR_DQS0P_A",
        "DDR_DQS0N_A",
        "EMMC_D0",
        "PCIE_TX0_P",
        "PCIE_TX0_N",
        "MIPI_CSI0_D0P",
        "MIPI_CSI0_D0N",
        "MANUAL_CUSTOM_NET",
    ]
    epcb_txt = _make_minimal_epcb2_text(
        nets=nets,
        existing_net_attrs={
            "MANUAL_CUSTOM_NET": {
                "specialColor": "#abcdef",
                "netType": "USER_CUSTOM_CLASS",
                "equalLengthGroupName": "USER_MANUAL_EQ",
            }
        },
    )
    epcb_path = tmp_path / "board_v64.epcb2"
    epcb_path.write_text(epcb_txt, encoding="utf-8")

    # Also build a matching .epro2 archive
    epro2_path = tmp_path / "board_v64.epro2"
    with zipfile.ZipFile(epro2_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("board_v64.epru", epcb_txt.encode("utf-8"))

    manifest = [
        {"interface": "DDR", "role": "DATA", "nets": ["DDR_DQ0_A"], "equal_length_group": "DDR_A_B0"},
        {"interface": "DDR", "role": "STROBE", "diff_pairs": [("DDR_DQS0P_A", "DDR_DQS0N_A")], "equal_length_group": "DDR_A_B0"},
        {"interface": "EMMC", "nets": ["EMMC_D0"], "equal_length_group": "EMMC_DATA"},
        {"interface": "PCIE", "diff_pairs": [("PCIE_TX0_P", "PCIE_TX0_N")]},
        {"interface": "MIPI_CSI0", "diff_pairs": [("MIPI_CSI0_D0P", "MIPI_CSI0_D0N")]},
        # Attempt to overwrite MANUAL_CUSTOM_NET — must be preserved when preserve_manual=True!
        {"interface": "EMMC", "nets": ["MANUAL_CUSTOM_NET"], "color": "#111111", "equal_length_group": "OVERWRITE_ME"},
        # Also declare a brand-new net not yet present in NET records
        {"interface": "GMAC", "nets": ["RGMII0_TXCLK"], "equal_length_group": "RGMII0_TX"},
    ]

    before_attrs = pcb_writer.read_native_net_attributes(epcb_path)
    built = pcb_writer.build_native_net_attributes_from_manifest(manifest, before_attrs, preserve_manual=True)

    # Check high-contrast palette & preservation before write
    assert built["DDR_DQ0_A"]["specialColor"] == "#009900"
    assert built["DDR_DQS0P_A"]["specialColor"] == "#0000ff"
    assert built["DDR_DQS0P_A"]["differentialName"] == "DDR_DQS0_A"
    assert built["DDR_DQS0N_A"]["differentialName"] == "DDR_DQS0_A"
    assert built["DDR_DQS0P_A"]["isPositiveNet"] is True
    assert built["DDR_DQS0N_A"]["isPositiveNet"] is False
    assert built["EMMC_D0"]["specialColor"] == "#ffff00"
    assert built["PCIE_TX0_P"]["specialColor"] == "#00ff00"
    assert built["PCIE_TX0_P"]["differentialName"] == "PCIE_TX0"
    assert built["MIPI_CSI0_D0P"]["specialColor"] == "#ff00ff"
    assert built["MIPI_CSI0_D0P"]["differentialName"] == "MIPI_CSI0_D0"
    assert built["MANUAL_CUSTOM_NET"]["specialColor"] == "#abcdef"
    assert built["MANUAL_CUSTOM_NET"]["netType"] == "USER_CUSTOM_CLASS"
    assert built["MANUAL_CUSTOM_NET"]["equalLengthGroupName"] == "USER_MANUAL_EQ"

    # Test pure-color apply on BOTH .epcb2 AND .epro2 with strict zero geometry / copper / via / pad mutation!
    for src_path, out_name in ((epcb_path, "out_colored.epcb2"), (epro2_path, "out_colored.epro2")):
        out_p = tmp_path / out_name
        before_pcb = parse_pcb_from_docs(load_project_docs(src_path))
        before_fp = describe_pcb_geometry(before_pcb)["sha256"]

        res = pcb_writer.apply_net_attributes_only(src_path, built, out_path=out_p, preserve_manual=True)
        assert res["ok"] is True
        assert res["geometry_unchanged"] is True
        assert res["non_net_records_unchanged"] is True
        assert res["electrical_pad_nets_unchanged"] is True
        assert res["mismatches"] == []

        # Re-open from disk and check geometry fingerprint + per-net readback!
        after_docs = load_project_docs(out_p)
        after_pcb = parse_pcb_from_docs(after_docs)
        assert describe_pcb_geometry(after_pcb)["sha256"] == before_fp

        re_attrs = pcb_writer.read_native_net_attributes(after_docs)
        assert re_attrs["DDR_DQ0_A"]["specialColor"] == "#009900"
        assert re_attrs["DDR_DQ0_A"]["equalLengthGroupName"] == "DDR_A_B0"
        assert re_attrs["DDR_DQS0P_A"]["specialColor"] == "#0000ff"
        assert re_attrs["DDR_DQS0P_A"]["differentialName"] == "DDR_DQS0_A"
        assert re_attrs["DDR_DQS0N_A"]["differentialName"] == "DDR_DQS0_A"
        assert re_attrs["DDR_DQS0P_A"]["isPositiveNet"] is True
        assert re_attrs["DDR_DQS0N_A"]["isPositiveNet"] is False
        assert re_attrs["EMMC_D0"]["specialColor"] == "#ffff00"
        assert re_attrs["PCIE_TX0_P"]["specialColor"] == "#00ff00"
        assert re_attrs["MIPI_CSI0_D0P"]["specialColor"] == "#ff00ff"
        assert re_attrs["RGMII0_TXCLK"]["specialColor"] == "#ffff00"
        assert re_attrs["RGMII0_TXCLK"]["equalLengthGroupName"] == "RGMII0_TX"
        assert re_attrs["MANUAL_CUSTOM_NET"]["specialColor"] == "#abcdef"
        assert re_attrs["MANUAL_CUSTOM_NET"]["netType"] == "USER_CUSTOM_CLASS"
        assert re_attrs["MANUAL_CUSTOM_NET"]["equalLengthGroupName"] == "USER_MANUAL_EQ"


# ---------------------------------------------------------------------------
# (f) Three Views, Anonymous Blind-Review Exporter & Objective Routing Quality
# ---------------------------------------------------------------------------


def test_v64_three_views_blind_review_and_routing_quality_synthetic(tmp_path: Path) -> None:
    # Build a synthetic board with:
    #  - Routed eMMC bus (D0..D3, where D3 is intentionally UNROUTED -> must appear in View 3!)
    #  - One diff pair (MIPI_D0_P / MIPI_D0_N)
    #  - One 3-pad multi-branch net (I2C_SDA)
    #  - One power domain with IC + decoupling cap + GND via
    #  - One silkscreen overlapping a pad
    pads_u1 = [
        PcbPad("A1", "p1", "EMMC_D0", 1, 300.0, 300.0, 16.0, 16.0),
        PcbPad("A2", "p2", "EMMC_D1", 1, 300.0, 360.0, 16.0, 16.0),
        PcbPad("A3", "p3", "EMMC_D2", 1, 300.0, 420.0, 16.0, 16.0),
        PcbPad("A4", "p4", "EMMC_D3", 1, 300.0, 480.0, 16.0, 16.0),
        PcbPad("A5", "p5", "MIPI_D0_P", 1, 300.0, 620.0, 16.0, 16.0),
        PcbPad("A6", "p6", "MIPI_D0_N", 1, 300.0, 640.0, 16.0, 16.0),
        PcbPad("A7", "p7", "I2C_SDA", 1, 300.0, 800.0, 16.0, 16.0),
        PcbPad("A8", "p8", "VDD_3V3", 1, 300.0, 920.0, 16.0, 16.0),
    ]
    pads_u2 = [
        PcbPad("B1", "q1", "EMMC_D0", 1, 1300.0, 300.0, 16.0, 16.0),
        PcbPad("B2", "q2", "EMMC_D1", 1, 1300.0, 360.0, 16.0, 16.0),
        PcbPad("B3", "q3", "EMMC_D2", 1, 1300.0, 420.0, 16.0, 16.0),
        PcbPad("B4", "q4", "EMMC_D3", 1, 1300.0, 480.0, 16.0, 16.0),
        PcbPad("B5", "q5", "MIPI_D0_P", 1, 1300.0, 620.0, 16.0, 16.0),
        PcbPad("B6", "q6", "MIPI_D0_N", 1, 1300.0, 640.0, 16.0, 16.0),
        PcbPad("B7", "q7", "I2C_SDA", 1, 1300.0, 800.0, 16.0, 16.0),
    ]
    pads_u3 = [PcbPad("C1", "r1", "I2C_SDA", 1, 800.0, 950.0, 16.0, 16.0)]
    pads_c1 = [
        PcbPad("1", "c1_1", "VDD_3V3", 1, 380.0, 920.0, 18.0, 18.0),
        PcbPad("2", "c1_2", "GND", 1, 420.0, 920.0, 18.0, 18.0),
    ]
    tracks = [
        PcbTrack("t1", "EMMC_D0", 1, 300.0, 300.0, 1300.0, 300.0, 5.0),
        PcbTrack("t2", "EMMC_D1", 1, 300.0, 360.0, 1300.0, 360.0, 5.0),
        PcbTrack("t3", "EMMC_D2", 1, 300.0, 420.0, 1300.0, 420.0, 5.0),
        # EMMC_D3 deliberately left UNROUTED!
        PcbTrack("t4", "MIPI_D0_P", 1, 300.0, 620.0, 1300.0, 620.0, 4.5),
        PcbTrack("t5", "MIPI_D0_N", 1, 300.0, 640.0, 1300.0, 640.0, 4.5),
        PcbTrack("t6", "I2C_SDA", 1, 300.0, 800.0, 1300.0, 800.0, 5.0),
        PcbTrack("t7", "I2C_SDA", 1, 800.0, 800.0, 800.0, 950.0, 5.0),
        PcbTrack("t8", "VDD_3V3", 1, 300.0, 920.0, 380.0, 920.0, 10.0),
    ]
    vias = [PcbVia("v1", "GND", 440.0, 920.0, 8.0, 16.0)]
    silks = [PcbSilkText("s1", 3, 300.0, 300.0, "U1", 35.0, 0.0, False)]  # Deliberate silk_over_pad

    pcb_a = _mk_pcb(
        title="SECRET_AUTHOR_V64_ALPHA",
        components={
            "U1": PcbComponent("cu1", "U1", 1, 300.0, 600.0, 0.0, "BGA", pads=pads_u1, bbox=(250, 260, 350, 960)),
            "U2": PcbComponent("cu2", "U2", 1, 1300.0, 600.0, 0.0, "IC", pads=pads_u2, bbox=(1250, 260, 1350, 840)),
            "U3": PcbComponent("cu3", "U3", 1, 800.0, 950.0, 0.0, "IC", pads=pads_u3, bbox=(770, 920, 830, 980)),
            "C1": PcbComponent("cc1", "C1", 1, 400.0, 920.0, 0.0, "C0402", pads=pads_c1, bbox=(365, 905, 435, 935)),
        },
        tracks=tracks,
        vias=vias,
        silk_texts=silks,
        width_mil=1800.0,
        height_mil=1200.0,
    )
    manifest = [
        {"interface": "EMMC", "nets": ["EMMC_D0", "EMMC_D1", "EMMC_D2", "EMMC_D3"]},
        {"interface": "MIPI", "diff_pairs": [("MIPI_D0_P", "MIPI_D0_N")]},
    ]
    nattrs = pcb_writer.build_native_net_attributes_from_manifest(manifest)

    # 1. Three views export (SVG + PNG)
    views_dir = tmp_path / "three_views"
    tv = board_views.export_three_views(pcb_a, views_dir, net_attributes=nattrs, px_per_mm=6.0)
    for k in ("functional_color", "per_layer_neutral_all", "unrouted_airwires"):
        svg_p = Path(tv[k]["files"]["svg"])
        png_p = Path(tv[k]["files"]["png"])
        assert svg_p.exists() and "<svg" in svg_p.read_text(encoding="utf-8")
        assert png_p.exists() and png_p.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    # Functional view must contain native yellow #ffff00 and magenta #ff00ff
    func_svg = Path(tv["functional_color"]["files"]["svg"]).read_text(encoding="utf-8")
    assert "#ffff00" in func_svg and "#ff00ff" in func_svg
    # Unrouted view must highlight EMMC_D3 with U1.A4 & U2.B4!
    assert tv["unrouted_airwires"]["airwire_summary"]["unrouted_signal_net_count"] == 1
    aw_svg = Path(tv["unrouted_airwires"]["files"]["svg"]).read_text(encoding="utf-8")
    assert "U1.A4" in aw_svg and "U2.B4" in aw_svg

    # 2. Anonymous blind-review pair exporter (no author/title leaks, matched physical scale & window!)
    blind_dir = tmp_path / "blind_review"
    judge_map = tmp_path / "judge_only" / "blind_mapping.json"
    br = board_views.export_blind_review_pair(
        pcb_a,
        pcb_a,
        blind_dir,
        label_a="SECRET_HUMAN_REF",
        label_b="SECRET_AGENT_V64",
        net_attrs_a=nattrs,
        net_attrs_b=nattrs,
        region_crops=[{"name": "emmc_trunk", "center_mm": [20.0, 10.0], "width_mm": 15.0, "height_mm": 10.0, "layer_id": 1}],
        px_per_mm=6.0,
        shuffle_seed=42,
        judge_mapping_path=judge_map,
    )
    assert judge_map.exists()
    assert br["round1_neutral"]["LEFT"]["width_px"] == br["round1_neutral"]["RIGHT"]["width_px"]
    assert br["round1_neutral"]["LEFT"]["height_px"] == br["round1_neutral"]["RIGHT"]["height_px"]
    assert br["round1_neutral"]["LEFT"]["px_per_mm"] == br["round1_neutral"]["RIGHT"]["px_per_mm"]
    for slot in ("LEFT", "RIGHT"):
        neu_svg = Path(br["round1_neutral"][slot]["files"]["svg"]).read_text(encoding="utf-8")
        # Neutral blind view MUST turn OFF functional colors and strip all identifying titles/labels!
        assert "#ffff00" not in neu_svg and "#ff00ff" not in neu_svg
        assert "SECRET_AUTHOR_V64_ALPHA" not in neu_svg
        assert "SECRET_HUMAN_REF" not in neu_svg
        assert "SECRET_AGENT_V64" not in neu_svg

    # 3. Objective routing quality measurement
    mq = board_views.measure_routing_quality(
        pcb_a,
        interfaces=[{"interface": "EMMC", "nets": ["EMMC_D0", "EMMC_D1", "EMMC_D2", "EMMC_D3"]}],
        stackup="JLC06161H-3313",
        package_delay_reference_plane="PCB_PAD_TO_PAD",
        net_attributes=nattrs,
    )
    assert mq["flow_smoothness"]["p2p_detour_ratio"]["denominator"] == 5
    assert mq["flow_smoothness"]["p2p_detour_ratio"]["median"] == pytest.approx(1.0, abs=0.01)
    assert mq["flow_smoothness"]["multi_branch_detour_ratio"]["denominator"] == 1
    assert mq["bundling_order"]["interface_groups"][0]["complete_members"] == 3
    assert mq["bundling_order"]["interface_groups"][0]["planned_members"] == 4
    assert mq["bundling_order"]["interface_groups"][0]["missing_members"] == ["EMMC_D3"]
    assert set(mq["bundling_order"]["angle_consistency_by_zone"].keys()) == {"fanout_zone", "trunk_zone", "compensation_zone"}
    assert mq["engineering_readability"]["silkscreen"]["silk_over_pad_count"] == 1
    assert mq["engineering_readability"]["unrouted_signals"]["unrouted_signal_net_count"] == 1
    assert mq["layout_decoupling"]["power_domains"][0]["rail"] == "VDD_3V3"
    assert mq["layout_decoupling"]["power_domains"][0]["decoupling_caps_found"] == 1


def test_v64_old_board_readonly_copy_colors_views_and_quality(tmp_path: Path) -> None:
    """Optional real-board validation against a read-only copy supplied via `AGENT_EDA_V64_OLD_BOARD_PATH`."""
    raw_env = os.environ.get("AGENT_EDA_V64_OLD_BOARD_PATH", "").strip()
    if not raw_env:
        pytest.skip("Set AGENT_EDA_V64_OLD_BOARD_PATH to run real-board read-only copy verification")
    src = Path(raw_env)
    if not src.exists():
        pytest.skip(f"Read-only reference board not found at {src}")

    docs = load_project_docs(src)
    pcb = parse_pcb_from_docs(docs)
    before_attrs = pcb_writer.read_native_net_attributes(docs)
    assert len(before_attrs) >= 100

    # 1. Pure-color round-trip on temp copy preserves 100% geometry & electrical identity
    manifest = [
        {"interface": "EMMC", "nets": [f"EMMC_D{i}" for i in range(8)] + ["EMMC_CMD", "EMMC_CLKOUT"], "equal_length_group": "EMMC_DATA"},
        {"interface": "DDR", "role": "DATA", "nets": [n for n in sorted(pcb.nets) if "LPDDR" in n.upper() and "DQ" in n.upper() and "DQS" not in n.upper()][:16]},
        {"interface": "DDR", "role": "STROBE", "nets": [n for n in sorted(pcb.nets) if "DQS" in n.upper()][:8]},
        {"interface": "MIPI", "nets": [n for n in sorted(pcb.nets) if "MIPI" in n.upper()][:12]},
    ]
    attrs = pcb_writer.build_native_net_attributes_from_manifest(manifest, before_attrs, preserve_manual=True)
    out_copy = tmp_path / "old_colored_copy.epcb2"
    color_res = pcb_writer.apply_net_attributes_only(src, attrs, out_path=out_copy, preserve_manual=True)
    assert color_res["ok"] is True
    assert color_res["geometry_unchanged"] is True
    assert color_res["non_net_records_unchanged"] is True
    assert color_res["electrical_pad_nets_unchanged"] is True
    assert color_res["mismatches"] == []

    # 2. Export 3 views + objective routing quality on the colored copy
    re_attrs = pcb_writer.read_native_net_attributes(out_copy)
    tv = board_views.export_three_views(
        pcb, tmp_path / "old_views", net_attributes=re_attrs, px_per_mm=5.0, include_per_layer=False
    )
    for k in ("functional_color", "per_layer_neutral_all", "unrouted_airwires"):
        assert Path(tv[k]["files"]["svg"]).exists()
        assert Path(tv[k]["files"]["png"]).read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    assert tv["unrouted_airwires"]["airwire_summary"]["unrouted_signal_net_count"] > 0

    mq = board_views.measure_routing_quality(pcb, stackup="JLC12161H-3313", net_attributes=re_attrs)
    assert mq["flow_smoothness"]["p2p_detour_ratio"]["denominator"] > 50
    assert mq["engineering_readability"]["native_net_attributes"]["colored_nets"] >= 20
    assert math.isfinite(mq["flow_smoothness"]["p2p_detour_ratio"]["median"])
