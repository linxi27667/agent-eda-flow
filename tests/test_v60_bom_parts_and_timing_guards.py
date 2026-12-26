"""v6.0 Regression & Guard Tests: Parts Package Filtering, SCH Revision/Stackup Strictness,
HS Tuning Completeness/DDR Byte-Group Audits, and PCB Body-Outline / Series-Path Inspection.
"""

from __future__ import annotations

import math
from typing import Any

import pytest

from agent_eda_flow import hs_router, parts_catalog, pcb_inspector, sch_builder
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbTrack,
    PcbVia,
    RawDoc,
)
from agent_eda_flow.pcb_writer import TrackSpec
from agent_eda_flow.si_pi_engine import JLCPCB_STACKUPS

MM_TO_MIL = 1.0 / 0.0254


def _make_empty_pcb(
    *,
    components: dict[str, PcbComponent] | None = None,
    tracks: list[PcbTrack] | None = None,
    vias: list[PcbVia] | None = None,
    nets: set[str] | None = None,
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
        title="V60_TEST",
        uuid="v60-test-pcb",
        board_bbox=(0.0, 0.0, width_mil, height_mil),
        board_outline=[(0.0, 0.0), (width_mil, 0.0), (width_mil, height_mil), (0.0, height_mil)],
        cutouts=[],
        layers={lid: {"layerId": lid, "use": True} for lid in (1, 2, 15, 16, 17, 18)},
        nets=all_nets,
        components=comps,
        tracks=trks,
        vias=vs,
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )


# ---------------------------------------------------------------------------
# 1. parts_catalog.py: Canonical package parser, hard filtering & consistency
# ---------------------------------------------------------------------------


def test_v60_canonical_package_parser_imperial_metric_and_aliases() -> None:
    cases = [
        ("01005", "01005"),
        ("0402(metric 01005)", "01005"),
        ("R0201", "0201"),
        ("C0201", "0201"),
        ("RES-SMD_0201", "0201"),
        ("0603(metric 0201)", "0201"),
        ("0201 (0603 Metric)", "0201"),
        ("metric 0603", "0201"),
        ("0603M", "0201"),
        ("R0402", "0402"),
        ("1005", "0402"),
        ("C1005", "0402"),
        ("R0603", "0603"),
        ("1608", "0603"),
        ("C0805", "0805"),
        ("2012", "0805"),
        ("R1206", "1206"),
        ("3216", "1206"),
        ("C1210", "1210"),
        ("R2010", "2010"),
        ("R2512", "2512"),
        ("SMA", "SMA"),
        ("SMA_L4.3-W2.6-LS5.0-RD", "SMA"),
        ("DO-214AC", "SMA"),
        ("SMB_L4.3-W3.6-LS5.4-BI", "SMB"),
        ("SMC_L7.1-W6.2-LS8.1-RD", "SMC"),
        ("SOD-323", "SOD-323"),
        ("SOT-23", "SOT-23-3"),
        ("SOT-23_L2.9-W1.3-P1.90-LS2.4-BR", "SOT-23-3"),
        ("SOT-23-5_L3.0-W1.7-P0.95-LS2.8-BR", "SOT-23-5"),
        ("DFN1006", "DFN1006"),
        ("DFN-1006-2", "DFN1006"),
        ("SOD-882", "DFN1006"),
        ("DFN2510-10_L2.5-W1.0-P0.50-BL", "DFN2510-10"),
        ("FBGA-153_L13.0-W11.5-P0.50_KLMAG1JETD-B041", "FBGA-153"),
    ]
    for raw, expected in cases:
        assert parts_catalog.parse_canonical_package(raw) == expected, f"Failed for {raw!r}"

    assert parts_catalog.packages_compatible("R0201", "0603(metric 0201)") is True
    assert parts_catalog.packages_compatible("R0201", "R0603") is False
    assert parts_catalog.packages_compatible("0603(metric 0201)", "R0603") is False
    assert parts_catalog.packages_compatible("R0402", "1005") is True
    assert parts_catalog.packages_compatible("R0402", "R0603") is False
    assert parts_catalog.packages_compatible("SOT-23-5", "SOT-23") is False
    assert parts_catalog.packages_compatible("DO-214AC", "SMA_L4.3-W2.6-LS5.0-RD") is True


def test_v60_standardize_part_spec_hard_filters_explicit_package_and_hv_derating() -> None:
    # Negative: R0201 10k is not in local catalog -> MUST NOT bind R0603 C25804!
    for req_fp in ("R0201", "0603(metric 0201)", "RES-SMD_0201"):
        res, bound = parts_catalog.standardize_part_spec(
            {
                "id": "R1",
                "ref_prefix": "R",
                "footprint": req_fp,
                "value": "10k",
                "pins": {"1": "DATA", "2": "GND"},
            }
        )
        assert bound is False
        assert not res.get("lcsc")
        assert res.get("supplier_footprint") != "R0603"
        assert res.get("part_match_status") == "UNMATCHED_PACKAGE"
        assert "0201" in str(res.get("missing_package_reason") or "")

    # Negative: C0201 100nF -> MUST NOT bind C0402/C0603
    c0201, bound_c0201 = parts_catalog.standardize_part_spec(
        {
            "id": "C1",
            "ref_prefix": "C",
            "footprint": "C0201",
            "value": "100nF",
            "pins": {"1": "VDD3V3", "2": "GND"},
        }
    )
    assert bound_c0201 is False
    assert not c0201.get("lcsc")
    assert c0201["part_match_status"] == "UNMATCHED_PACKAGE"

    # Positive: R0402 10k (and metric 1005 alias) matches genuine R0402 Basic Part C25744
    for req_fp in ("R0402", "1005", "RES-SMD_0402"):
        r0402, bound_0402 = parts_catalog.standardize_part_spec(
            {
                "id": "R2",
                "ref_prefix": "R",
                "footprint": req_fp,
                "value": "10k",
                "pins": {"1": "DATA", "2": "GND"},
            }
        )
        assert bound_0402 is True
        assert r0402["lcsc"] == "C25744"
        assert r0402["supplier_footprint"] == "R0402"
        assert r0402["part_match_status"] == "MATCHED"

    # Electrical + Package hard filter: 100nF C0402 on 24V rail fails >=50V derating (catalog C0402 is 16V)
    c_hv_0402, bound_hv_0402 = parts_catalog.standardize_part_spec(
        {
            "id": "C2",
            "ref_prefix": "C",
            "footprint": "C0402",
            "value": "100nF",
            "pins": {"1": "VDD24V", "2": "GND"},
        }
    )
    assert bound_hv_0402 is False
    assert not c_hv_0402.get("lcsc")
    assert c_hv_0402["part_match_status"] == "UNMATCHED_PACKAGE"
    assert "50V" in str(c_hv_0402.get("missing_package_reason") or "")

    # Positive HV + C0603: 100nF/50V C0603 C14663 matches cleanly
    c_hv_0603, bound_hv_0603 = parts_catalog.standardize_part_spec(
        {
            "id": "C3",
            "ref_prefix": "C",
            "footprint": "C0603",
            "value": "100nF",
            "pins": {"1": "VDD24V", "2": "GND"},
        }
    )
    assert bound_hv_0603 is True
    assert c_hv_0603["lcsc"] == "C14663"

    # Unspecified footprint keeps existing 0603 Basic-First & HV derating compatibility
    r_any, bound_any = parts_catalog.standardize_part_spec(
        {
            "id": "R3",
            "ref_prefix": "R",
            "value": "10k",
            "footprint": "",
            "pins": {"1": "VDD3V3", "2": "NRST"},
        }
    )
    assert bound_any is True
    assert r_any["lcsc"] == "C25804"
    assert r_any["supplier_footprint"] == "R0603"


def test_v60_audit_part_consistency_catches_mismatches_and_pending() -> None:
    good = parts_catalog.audit_part_consistency(
        {
            "id": "R10",
            "mpn": "0402WGF1002TCE",
            "lcsc": "C25744",
            "footprint": "R0402",
            "supplier_footprint": "R0402",
            "pins": {"1": "A", "2": "B"},
        }
    )
    assert good["status"] == "VERIFIED" and good["ok"] is True

    pkg_bad = parts_catalog.audit_part_consistency(
        {
            "id": "R11",
            "mpn": "0603WAF1002T5E",
            "lcsc": "C25804",
            "footprint": "R0201",
            "supplier_footprint": "R0603",
            "pins": {"1": "A", "2": "B"},
        }
    )
    assert pkg_bad["status"] == "MISMATCH"
    codes = {m["code"] for m in pkg_bad["mismatches"]}
    assert "SUPPLIER_PACKAGE_MISMATCH" in codes
    assert "CATALOG_PACKAGE_MISMATCH" in codes

    pad_bad = parts_catalog.audit_part_consistency(
        {
            "id": "R12",
            "mpn": "0402WGF1002TCE",
            "lcsc": "C25744",
            "footprint": "R0402",
            "pins": {"1": "A", "2": "B", "3": "C"},
        }
    )
    assert pad_bad["status"] == "MISMATCH"
    assert any(m["code"] == "PAD_COUNT_MISMATCH" for m in pad_bad["mismatches"])

    pending = parts_catalog.audit_part_consistency(
        {
            "id": "R13",
            "mpn": "",
            "lcsc": "",
            "footprint": "R0201",
            "pins": {"1": "A", "2": "B"},
        }
    )
    assert pending["status"] == "PENDING_VERIFICATION" and pending["ok"] is False
    assert {p["field"] for p in pending["pending_checks"]} >= {"lcsc", "mpn"}


# ---------------------------------------------------------------------------
# 2. sch_builder.py: Circuit revision decoupling & strict layer/stackup rules
# ---------------------------------------------------------------------------


def test_v60_sch_builder_decouples_bom_from_paper_preset_and_empty_quality() -> None:
    def _bom_snapshot(preset: str, **extra: Any) -> dict[str, dict[str, Any]]:
        spec: dict[str, Any] = {
            "preset": preset,
            "block_instances": [{"block_id": "ind.power.buck_24v_5v_tps54360"}],
            **extra,
        }
        parts = sch_builder._normalize_spec_to_flat_parts_and_blocks(spec)[2]
        return {
            p["id"]: {k: p.get(k) for k in ("value", "mpn", "lcsc", "footprint", "pins")}
            for p in parts
        }

    a4 = _bom_snapshot("carbon-a4")
    a3 = _bom_snapshot("carbon-a3")
    empty_q = _bom_snapshot("carbon-a4", quality={})

    assert len(a4) == 14
    assert a3 == a4, "Switching paper preset A4 -> A3 must NOT mutate BOM or pin netlist"
    assert empty_q == a4, "Adding empty quality={} dict must NOT mutate BOM or pin netlist"

    # Explicit circuit revision / assembly options or datasheet-v1 profile opt in cleanly
    ref_v2 = _bom_snapshot("carbon-a4", circuit_revision="reference-v2")
    inc_flag = _bom_snapshot("carbon-a4", include_reference_parts=True)
    ds_v1 = _bom_snapshot("carbon-a4", quality={"profile": "datasheet-v1"})
    assert len(ref_v2) == 16
    assert ref_v2 == inc_flag == ds_v1
    assert sorted(set(ref_v2) - set(a4)) == ["C6", "C7"]

    # Explicit legacy-v1 takes precedence over quality.profile
    leg_override = _bom_snapshot("carbon-a3", circuit_revision="legacy-v1", quality={"profile": "datasheet-v1"})
    assert leg_override == a4

    # Block-instance override works per instance
    bi_spec = {
        "preset": "carbon-a4",
        "block_instances": [
            {"block_id": "ind.power.buck_24v_5v_tps54360", "include_reference_parts": True}
        ],
    }
    bi_parts = sch_builder._normalize_spec_to_flat_parts_and_blocks(bi_spec)[2]
    assert len(bi_parts) == 16

    with pytest.raises(ValueError, match="Unsupported circuit_revision"):
        _bom_snapshot("carbon-a4", circuit_revision="invalid-rev-99")


def test_v60_resolve_board_layers_and_stackup_strict_mapping_and_conflict_rejection() -> None:
    expected_defaults = {
        2: "JLC-2L-1.6MM",
        4: "JLC04161H-7628",
        6: "JLC06161H-3313",
        8: "JLC08161H-3313",
        10: "JLC10161H-3313",
        12: "JLC12161H-3313",
    }
    for n, code in expected_defaults.items():
        assert sch_builder._resolve_board_layers_and_stackup({"board": {"layers": n}}) == (n, code)
        assert JLCPCB_STACKUPS[code].layers == n

    # All registered stackups resolve to their exact layer count
    for code, preset in JLCPCB_STACKUPS.items():
        assert sch_builder._resolve_board_layers_and_stackup({"board": {"stackup": code}}) == (preset.layers, code)

    # Preserve v5.2 compatibility: consistent inferred-layer custom stackup code is accepted
    assert sch_builder._resolve_board_layers_and_stackup(
        {"board": {"layers": 6, "stackup": "JLC06161H-7628"}}
    ) == (6, "JLC06161H-7628")

    # Unsupported layer counts must raise ValueError (no silent aliasing!)
    for bad_n in (0, 1, 3, 5, 14, 16, 32, -4, True):
        with pytest.raises(ValueError):
            sch_builder._resolve_board_layers_and_stackup({"board": {"layers": bad_n}})

    # Conflicting layers vs stackup must raise ValueError!
    for bad_spec in (
        {"board": {"layers": 12, "stackup": "JLC04161H-7628"}},
        {"board": {"layers": 4, "stackup": "JLC08161H-3313"}},
        {"pcb_layers": 10, "stackup": "JLC06161H-3313"},
        {"board": {"layers": 6}, "pcb_layers": 8},
        {"board": {"stackup": "JLC04161H-7628"}, "stackup": "JLC06161H-3313"},
    ):
        with pytest.raises(ValueError):
            sch_builder._resolve_board_layers_and_stackup(bad_spec)


# ---------------------------------------------------------------------------
# 3. hs_router.py: Completeness gate, 4-state report, no diff split, DDR audit
# ---------------------------------------------------------------------------


def _mk_two_pad_bus_pcb(
    nets: list[str],
    *,
    x_start: float = 400.0,
    x_end: float = 1600.0,
    y_base: float = 300.0,
    y_step: float = 80.0,
    layer_id: int = 1,
) -> ParsedPcb:
    pads_u1: list[PcbPad] = []
    pads_u2: list[PcbPad] = []
    for i, net in enumerate(nets):
        y = y_base + i * y_step
        pads_u1.append(PcbPad(f"A{i+1}", f"p1_{i}", net, layer_id, x_start, y, 16.0, 16.0))
        pads_u2.append(PcbPad(f"B{i+1}", f"p2_{i}", net, layer_id, x_end, y, 16.0, 16.0))
    u1 = PcbComponent("c1", "U1", layer_id, x_start, y_base, 0.0, "BGA", pads=pads_u1)
    u2 = PcbComponent("c2", "U2", layer_id, x_end, y_base, 0.0, "PHY", pads=pads_u2)
    return _make_empty_pcb(components={"U1": u1, "U2": u2})


def test_v60_tune_length_groups_incomplete_missing_txd0_and_emmc_d4_stub_preserve_copper() -> None:
    # Case A: RGMII0_TX missing TXD0 (remaining 5 nets tightly matched within 79 mil!)
    rgmii_nets = ["RGMII0_TXD0", "RGMII0_TXD1", "RGMII0_TXD2", "RGMII0_TXD3", "RGMII0_TXEN", "RGMII0_TXCLK"]
    pcb_rgmii = _mk_two_pad_bus_pcb(rgmii_nets, x_start=400.0, x_end=1600.0, y_base=300.0, y_step=80.0)
    rgmii_tracks: list[TrackSpec] = []
    for i, net in enumerate(rgmii_nets):
        if net == "RGMII0_TXD0":
            continue  # Missing member!
        y = 300.0 + i * 80.0
        rgmii_tracks.append(TrackSpec(net, 1, 400.0, y, 1600.0, y, 5.0, False))

    orig_rgmii = list(rgmii_tracks)
    out_t, rep = hs_router.tune_length_groups(
        pcb_rgmii,
        rgmii_tracks,
        [],
        [hs_router.LengthGroupSpec("RGMII0_TX", tuple(rgmii_nets), max_skew_mil=150.0)],
        clearance_mil=4.5,
    )
    assert out_t == orig_rgmii, "INCOMPLETE group must not mutate copper tracks"
    assert len(rep) == 1
    r0 = rep[0]
    assert r0["status"] == "INCOMPLETE"
    assert r0["converged"] is False
    assert r0["missing_nets"] == ["RGMII0_TXD0"]
    assert r0["incomplete_nets"] == ["RGMII0_TXD0"]
    assert r0["tuned_nets"] == 0

    # Case B: EMMC_DATA where EMMC_D4 has only a 3.50 mm (~138 mil) disconnected stub
    emmc_nets = [f"EMMC_D{i}" for i in range(8)]
    pcb_emmc = _mk_two_pad_bus_pcb(emmc_nets, x_start=400.0, x_end=1500.0, y_base=250.0, y_step=80.0)
    emmc_tracks: list[TrackSpec] = []
    for i, net in enumerate(emmc_nets):
        y = 250.0 + i * 80.0
        if net == "EMMC_D4":
            emmc_tracks.append(TrackSpec(net, 1, 400.0, y, 537.8, y, 5.0, False))  # ~3.50 mm stub
        else:
            # Make other nets have wide skew (250 mil) that old tuner would try to meander!
            detour_y = y + (125.0 if i == 0 else 0.0)
            if detour_y != y:
                emmc_tracks.extend(
                    [
                        TrackSpec(net, 1, 400.0, y, 400.0, detour_y, 5.0, False),
                        TrackSpec(net, 1, 400.0, detour_y, 1500.0, detour_y, 5.0, False),
                        TrackSpec(net, 1, 1500.0, detour_y, 1500.0, y, 5.0, False),
                    ]
                )
            else:
                emmc_tracks.append(TrackSpec(net, 1, 400.0, y, 1500.0, y, 5.0, False))

    orig_emmc = list(emmc_tracks)
    out_emmc, rep_emmc = hs_router.tune_length_groups(
        pcb_emmc,
        emmc_tracks,
        [],
        [hs_router.LengthGroupSpec("EMMC_DATA", tuple(emmc_nets), max_skew_mil=100.0)],
        clearance_mil=4.5,
    )
    assert out_emmc == orig_emmc, "Disconnected stub group must not mutate copper tracks"
    assert rep_emmc[0]["status"] == "INCOMPLETE"
    assert rep_emmc[0]["converged"] is False
    assert rep_emmc[0]["disconnected_nets"] == ["EMMC_D4"]
    assert rep_emmc[0]["missing_nets"] == []
    assert rep_emmc[0]["tuned_nets"] == 0


def test_v60_tune_length_groups_pass_fail_unmeasured_and_no_diff_split() -> None:
    nets = ["BUS_D0", "BUS_D1", "BUS_D2", "BUS_D3"]
    pcb = _mk_two_pad_bus_pcb(nets, x_start=300.0, x_end=1500.0, y_base=300.0, y_step=150.0)

    def _connected_tracks(d0_detour: float) -> list[TrackSpec]:
        tr: list[TrackSpec] = []
        for i, net in enumerate(nets):
            y = 300.0 + i * 150.0
            if i == 0 and d0_detour > 0.0:
                tr.extend(
                    [
                        TrackSpec(net, 1, 300.0, y, 300.0, y - d0_detour, 5.0, False),
                        TrackSpec(net, 1, 300.0, y - d0_detour, 1500.0, y - d0_detour, 5.0, False),
                        TrackSpec(net, 1, 1500.0, y - d0_detour, 1500.0, y, 5.0, False),
                    ]
                )
            else:
                tr.append(TrackSpec(net, 1, 300.0, y, 1500.0, y, 5.0, False))
        return tr

    # 1. PASS: complete, connected, tunes cleanly within 50 mil budget
    t_pass, rep_pass = hs_router.tune_length_groups(
        pcb,
        _connected_tracks(60.0),
        [],
        [hs_router.LengthGroupSpec("BUS_PASS", tuple(nets), max_skew_mil=50.0)],
        clearance_mil=4.5,
    )
    assert rep_pass[0]["status"] == "PASS"
    assert rep_pass[0]["converged"] is True
    assert rep_pass[0]["new_spread_mil"] <= 50.0
    assert len(t_pass) > len(_connected_tracks(60.0))

    # 2. FAIL: complete, connected, exceeds impossible budget (all tracks locked so cannot meander)
    locked_tracks = [
        TrackSpec(t.net, t.layer_id, t.x1, t.y1, t.x2, t.y2, t.width, True)
        for t in _connected_tracks(120.0)
    ]
    t_fail, rep_fail = hs_router.tune_length_groups(
        pcb,
        locked_tracks,
        [],
        [hs_router.LengthGroupSpec("BUS_FAIL", tuple(nets), max_skew_mil=20.0)],
        clearance_mil=4.5,
    )
    assert t_fail == locked_tracks
    assert rep_fail[0]["status"] == "FAIL"
    assert rep_fail[0]["converged"] is False
    assert rep_fail[0]["new_spread_mil"] > 20.0
    assert rep_fail[0]["worst_member"] in nets

    # 3. UNMEASURED: complete & connected, but no budget (`max_skew_mil=None` or `budget_source="MISSING"`)
    tr_unm = _connected_tracks(90.0)
    for spec_unm in (
        hs_router.LengthGroupSpec("BUS_UNM_NONE", tuple(nets), max_skew_mil=None),
        hs_router.LengthGroupSpec("BUS_UNM_SRC", tuple(nets), max_skew_mil=50.0, budget_source="MISSING"),
    ):
        t_unm, rep_unm = hs_router.tune_length_groups(pcb, tr_unm, [], [spec_unm], clearance_mil=4.5)
        assert t_unm == tr_unm, "UNMEASURED group must not mutate copper tracks"
        assert rep_unm[0]["status"] == "UNMEASURED"
        assert rep_unm[0]["converged"] is False
        assert rep_unm[0]["tuned_nets"] == 0

    # 4. No silent split of a coupled differential pair when common-mode trombone is blocked!
    dp_nets = ["DQS0_P", "DQS0_N", "DQS1_P", "DQS1_N"]
    dp_pcb = _make_empty_pcb(nets=set(dp_nets))
    # Pair 0 is tightly coupled (pitch 9.5 mil) but too short (< 70 mil straight run) so common-mode cannot meander;
    # unlocked=False still must NEVER silently split into single-ended meanders!
    dp_tracks = [
        TrackSpec("DQS0_P", 16, 400.0, 400.0, 465.0, 400.0, 4.5, False),
        TrackSpec("DQS0_N", 16, 400.0, 409.5, 465.0, 409.5, 4.5, False),
        TrackSpec("DQS0_P", 16, 465.0, 400.0, 520.0, 455.0, 4.5, False),
        TrackSpec("DQS0_N", 16, 465.0, 409.5, 520.0, 464.5, 4.5, False),
        TrackSpec("DQS0_P", 16, 520.0, 455.0, 580.0, 455.0, 4.5, False),
        TrackSpec("DQS0_N", 16, 520.0, 464.5, 580.0, 464.5, 4.5, False),
        TrackSpec("DQS1_P", 16, 400.0, 700.0, 900.0, 700.0, 4.5, False),
        TrackSpec("DQS1_N", 16, 400.0, 709.5, 900.0, 709.5, 4.5, False),
    ]
    # Add an extra 90-mil uncoupled-looking stub ONLY on DQS0_P? No, keep both coupled on all straight runs,
    # and add a blocking obstacle right beside DQS0 so common-mode fails while single-ended might try to sneak out.
    blocker = TrackSpec("BLOCKER", 16, 400.0, 385.0, 600.0, 385.0, 5.0, True)
    blocker2 = TrackSpec("BLOCKER", 16, 400.0, 425.0, 600.0, 425.0, 5.0, True)
    dp_in = [*dp_tracks, blocker, blocker2]
    dp_out, dp_rep = hs_router.tune_length_groups(
        dp_pcb,
        dp_in,
        [],
        [
            hs_router.LengthGroupSpec(
                "DDR_DQS",
                tuple(dp_nets),
                max_skew_mil=25.0,
                diff_pairs=(("DQS0_P", "DQS0_N"), ("DQS1_P", "DQS1_N")),
            )
        ],
        clearance_mil=4.5,
    )
    assert dp_rep[0]["status"] == "FAIL"
    assert dp_rep[0]["converged"] is False
    assert ["DQS0_P", "DQS0_N"] in (dp_rep[0].get("diff_pair_split_prevented") or [])
    assert dp_out == dp_in


def test_v60_build_lpddr4_length_groups_abcd_suffixes_and_half_dqs_audit() -> None:
    # Full 4-subchannel (_A/_B/_C/_D) LPDDR4X netlist plus WCK sample
    nets: list[str] = []
    for ch_prefix, sub in (("LPDDR4_CH0", "A"), ("LPDDR4_CH0", "B"), ("LPDDR4_CH1", "C"), ("LPDDR4_CH1", "D")):
        for b in range(16):
            nets.append(f"{ch_prefix}_DQ{b}_{sub}")
        for byte_i in (0, 1):
            nets.append(f"{ch_prefix}_DM{byte_i}_{sub}")
            nets.append(f"{ch_prefix}_DQS{byte_i}P_{sub}")
            nets.append(f"{ch_prefix}_DQS{byte_i}N_{sub}")
        for a in range(6):
            nets.append(f"{ch_prefix}_A{a}_{sub}")
        nets.extend([f"{ch_prefix}_CK_{sub}", f"{ch_prefix}_CKB_{sub}", f"{ch_prefix}_CKE0_{sub}", f"{ch_prefix}_CS0_{sub}"])
    # Also test DDR_DQ0_A / DDR_DQS0_P_A / DDR_WCK0_P_A style
    nets.extend(
        [
            *[f"DDR_DQ{i}_A" for i in range(8)],
            "DDR_DM0_A",
            "DDR_DQS0_P_A",
            "DDR_DQS0_N_A",
            "DDR_WCK0_P_A",
            "DDR_WCK0_N_A",
            "VDDQ_DDR_S3",
            "LPDDR4_CH0_RESET_N",
        ]
    )

    groups = hs_router.build_lpddr4_length_groups(nets, include_diff_pairs=True)
    gnames = {g.name for g in groups}
    for exp_g in (
        "LPDDR4_CH0_A_BYTE0",
        "LPDDR4_CH0_A_BYTE1",
        "LPDDR4_CH0_B_BYTE0",
        "LPDDR4_CH0_B_BYTE1",
        "LPDDR4_CH1_C_BYTE0",
        "LPDDR4_CH1_C_BYTE1",
        "LPDDR4_CH1_D_BYTE0",
        "LPDDR4_CH1_D_BYTE1",
        "LPDDR4_CH0_A_CA_CLK",
        "LPDDR4_CH0_B_CA_CLK",
        "LPDDR4_CH1_C_CA_CLK",
        "LPDDR4_CH1_D_CA_CLK",
        "DDR_A_BYTE0",
    ):
        assert exp_g in gnames, f"Missing recognized DDR group {exp_g}; got {sorted(gnames)}"

    by_name = {g.name: g for g in groups}
    assert by_name["LPDDR4_CH0_B_BYTE1"].ref_net == "LPDDR4_CH0_DQS1P_B"
    assert ("LPDDR4_CH0_DQS1P_B", "LPDDR4_CH0_DQS1N_B") in by_name["LPDDR4_CH0_B_BYTE1"].diff_pairs
    assert by_name["LPDDR4_CH0_B_CA_CLK"].ref_net == "LPDDR4_CH0_CK_B"
    assert ("LPDDR4_CH0_CK_B", "LPDDR4_CH0_CKB_B") in by_name["LPDDR4_CH0_B_CA_CLK"].diff_pairs
    assert "DDR_WCK0_P_A" in by_name["DDR_A_BYTE0"].nets

    # Half-DQS interception Case 1: netlist itself drops DQS1P_B (only DQS1N_B remains)
    broken_nets = [n for n in nets if n != "LPDDR4_CH0_DQS1P_B"]
    aud_netlist = hs_router.audit_ddr_byte_groups(broken_nets)
    assert aud_netlist["ok"] is False
    assert any(
        v["group"] == "LPDDR4_CH0_B_BYTE1" and v["reason"] == "half_dqs_recognized" and v["present_leg"] == "LPDDR4_CH0_DQS1N_B"
        for v in aud_netlist["half_dqs_violations"]
    )

    # Half-DQS interception Case 2: both legs exist in PCB netlist, but ONLY DQS1N_B is connected in copper!
    b1_nets = [f"LPDDR4_CH0_DQ{i}_B" for i in range(8, 16)] + [
        "LPDDR4_CH0_DM1_B",
        "LPDDR4_CH0_DQS1P_B",
        "LPDDR4_CH0_DQS1N_B",
    ]
    pcb_b1 = _mk_two_pad_bus_pcb(b1_nets, x_start=400.0, x_end=1200.0, y_base=200.0, y_step=60.0)
    # Connect all except DQS1P_B (keep DQS1N_B connected!)
    for idx, n in enumerate(b1_nets):
        if n == "LPDDR4_CH0_DQS1P_B":
            continue
        y = 200.0 + idx * 60.0
        pcb_b1.tracks.append(PcbTrack(f"t{idx}", n, 1, 400.0, y, 1200.0, y, 5.0, False))

    aud_pcb = hs_router.audit_ddr_byte_groups(
        pcb_b1,
        expected_groups={"LPDDR4_CH0_B_BYTE1": b1_nets},
    )
    assert aud_pcb["ok"] is False
    assert aud_pcb["connectivity_checked"] is True
    assert len(aud_pcb["half_dqs_violations"]) == 1
    hv = aud_pcb["half_dqs_violations"][0]
    assert hv["reason"] == "half_dqs_connected"
    assert hv["present_leg"] == "LPDDR4_CH0_DQS1N_B"
    assert hv["missing_leg"] == "LPDDR4_CH0_DQS1P_B"
    g0 = aud_pcb["groups"][0]
    assert g0["dqs_pair_complete"] is False
    assert len(g0["planned_members"]) == 11
    assert len(g0["recognized_members"]) == 11
    assert len(g0["connected_members"]) == 10
    assert g0["diffs"]["recognized_minus_connected"] == ["LPDDR4_CH0_DQS1P_B"]
    assert g0["diffs"]["planned_minus_connected"] == ["LPDDR4_CH0_DQS1P_B"]


# ---------------------------------------------------------------------------
# 4. pcb_inspector.py: Layer-48 body discrepancy & series signal path recovery
# ---------------------------------------------------------------------------


def _mk_l48_footprint_doc(fp_uuid: str, title: str, width_mm: float | None, height_mm: float | None) -> RawDoc:
    records: dict[str, tuple[int, str, dict[str, Any]]] = {
        "META": (1, "META", {"title": title}),
        "c0": (2, "CANVAS", {"originX": 0.0, "originY": 0.0}),
    }
    if width_mm is not None and height_mm is not None:
        hw = (width_mm * 0.5) * MM_TO_MIL
        hh = (height_mm * 0.5) * MM_TO_MIL
        records["l48_0"] = (
            3,
            "POLY",
            {"layerId": 48, "path": [[-hw, -hh, "L", hw, -hh, hw, hh, -hw, hh, -hw, -hh]]},
        )
    return RawDoc(doc_type="FOOTPRINT", uuid=fp_uuid, client="test", records=records)


def _mk_pcb_doc_for_comps(comp_fp_pairs: list[tuple[str, str, str]]) -> RawDoc:
    records: dict[str, tuple[int, str, dict[str, Any]]] = {"META": (1, "META", {"title": "PCB1"})}
    seq = 2
    for cid, des, fp_uuid in comp_fp_pairs:
        records[cid] = (seq, "COMPONENT", {"id": cid})
        records[f"{cid}_des"] = (seq + 1, "ATTR", {"parentId": cid, "key": "Designator", "value": des})
        records[f"{cid}_fp"] = (seq + 2, "ATTR", {"parentId": cid, "key": "Footprint", "value": fp_uuid})
        seq += 3
    return RawDoc(doc_type="PCB", uuid="pcb-1", client="test", records=records)


def test_v60_audit_footprint_body_discrepancies_u4_shrunk_and_missing_l48() -> None:
    u4_x, u4_y = 1440.0, 1720.0
    u4 = PcbComponent(
        "c_u4",
        "U4",
        1,
        u4_x,
        u4_y,
        0.0,
        "FBGA-153_L13.0-W11.5-P0.50_KLMAG1JETD-B041",
        mpn="KLMAG1JETD-B041",
        pads=[PcbPad(f"P{i}", f"e{i}", "", 1, u4_x, u4_y, 10.0, 10.0) for i in range(153)],
    )
    c176 = PcbComponent(
        "c_c176",
        "C176",
        1,
        u4_x + 4.572 * MM_TO_MIL,
        u4_y + 5.334 * MM_TO_MIL,
        0.0,
        "C0402",
        pads=[
            PcbPad("1", "c1", "VCC", 1, u4_x + 4.992 * MM_TO_MIL, u4_y + 5.334 * MM_TO_MIL, 20.0, 20.0),
            PcbPad("2", "c2", "GND", 1, u4_x + 4.152 * MM_TO_MIL, u4_y + 5.334 * MM_TO_MIL, 20.0, 20.0),
        ],
    )
    r40 = PcbComponent(
        "c_r40",
        "R40",
        1,
        u4_x - 1.651 * MM_TO_MIL,
        u4_y - 6.096 * MM_TO_MIL,
        0.0,
        "R0402",
        pads=[
            PcbPad("1", "r1", "EMMC_CLKOUT", 1, u4_x - 1.651 * MM_TO_MIL, u4_y - 6.529 * MM_TO_MIL, 20.0, 20.0),
            PcbPad("2", "r2", "$17N20", 1, u4_x - 1.651 * MM_TO_MIL, u4_y - 5.663 * MM_TO_MIL, 20.0, 20.0),
        ],
    )
    x4 = PcbComponent(
        "c_x4",
        "X4",
        1,
        u4_x + 6.223 * MM_TO_MIL,
        u4_y + 2.413 * MM_TO_MIL,
        0.0,
        "CRYSTAL-SMD_4P-L3.2-W2.5-BL",
        pads=[
            PcbPad("1", "x1", "XTAL_I", 1, u4_x + 7.323 * MM_TO_MIL, u4_y + 3.263 * MM_TO_MIL, 28.0, 24.0),
            PcbPad("2", "x2", "GND", 1, u4_x + 5.123 * MM_TO_MIL, u4_y + 3.263 * MM_TO_MIL, 28.0, 24.0),
            PcbPad("3", "x3", "XTAL_O", 1, u4_x + 5.123 * MM_TO_MIL, u4_y + 1.563 * MM_TO_MIL, 28.0, 24.0),
            PcbPad("4", "x4", "GND", 1, u4_x + 7.323 * MM_TO_MIL, u4_y + 1.563 * MM_TO_MIL, 28.0, 24.0),
        ],
    )
    # Bottom-side component underneath U4 must NOT trigger top-side assembly collision!
    c_bot = PcbComponent(
        "c_bot",
        "C_BOT1",
        2,
        u4_x,
        u4_y,
        0.0,
        "C0402",
        pads=[PcbPad("1", "b1", "GND", 2, u4_x, u4_y, 20.0, 20.0)],
    )
    # Second component with NO Layer 48 primitive: MUST report UNVERIFIED (never substitute pad bbox!)
    u_nol48 = PcbComponent(
        "c_u5",
        "U5",
        1,
        2500.0,
        1000.0,
        0.0,
        "QFN-32_NO_L48",
        pads=[
            PcbPad("1", "q1", "SIG", 1, 2400.0, 900.0, 20.0, 20.0),
            PcbPad("2", "q2", "GND", 1, 2600.0, 1100.0, 20.0, 20.0),
        ],
    )

    pcb = _make_empty_pcb(components={"U4": u4, "C176": c176, "R40": r40, "X4": x4, "C_BOT1": c_bot, "U5": u_nol48})
    docs = [
        _mk_l48_footprint_doc("fp-u4", u4.footprint_name, 7.258, 7.258),
        _mk_l48_footprint_doc("fp-u5", u_nol48.footprint_name, None, None),
        _mk_pcb_doc_for_comps([("c_u4", "U4", "fp-u4"), ("c_u5", "U5", "fp-u5")]),
    ]
    ref_outlines = {
        "FBGA-153_L13.0-W11.5-P0.50_KLMAG1JETD-B041": {"width_mm": 11.50, "height_mm": 13.00, "pad_count": 153},
        "U5": {"width_mm": 5.0, "height_mm": 5.0},
    }

    rep = pcb_inspector.audit_footprint_body_discrepancies(pcb, ref_outlines, docs=docs)
    assert rep["ok"] is False
    assert rep["shrunk_count"] == 1
    assert rep["unverified_count"] == 1
    by_des = {it["designator"]: it for it in rep["items"]}

    u4_it = by_des["U4"]
    assert u4_it["discrepancy_type"] == "SHRUNK_BODY"
    assert u4_it["body_source"] == "layer_48"
    assert abs(u4_it["actual_width_mm"] - 7.258) < 0.01
    assert abs(u4_it["actual_height_mm"] - 7.258) < 0.01
    assert u4_it["reference_width_mm"] == 11.5
    assert u4_it["reference_height_mm"] == 13.0
    assert set(u4_it["colliding_neighbor_refs"]) == {"C176", "R40", "X4"}
    assert "C_BOT1" not in u4_it["colliding_neighbor_refs"]
    x4_col = next(c for c in u4_it["neighbor_collisions"] if c["neighbor_ref"] == "X4")
    assert {p["pad"] for p in x4_col["colliding_pads"]} == {"2", "3"}

    u5_it = by_des["U5"]
    assert u5_it["status"] == "UNVERIFIED"
    assert u5_it["body_source"] == "MISSING_LAYER_48"
    assert u5_it["actual_width_mm"] is None
    assert u5_it["actual_height_mm"] is None
    assert u5_it["pad_bbox_mm_not_used_as_body"] is not None


def test_v60_reconstruct_series_signal_paths_emmc_clk_r40_r29_and_three_column_audit() -> None:
    u1 = PcbComponent(
        "c_u1",
        "U1",
        1,
        2000.0,
        1000.0,
        0.0,
        "FCBGA-1088",
        pads=[
            PcbPad("V34", "u1_clk", "EMMC_CLKOUT", 1, 2000.0, 1000.0, 14.0, 14.0),
            PcbPad("Y33", "u1_d0", "EMMC_D0", 1, 2000.0, 1100.0, 14.0, 14.0),
            PcbPad("Y32", "u1_d4", "EMMC_D4", 1, 2000.0, 1200.0, 14.0, 14.0),
        ],
    )
    r40 = PcbComponent(
        "c_r40",
        "R40",
        1,
        1400.0,
        1000.0,
        0.0,
        "R0402",
        value="22Ω",
        mpn="0402WGF220JTCE",
        pads=[
            PcbPad("1", "r40_1", "EMMC_CLKOUT", 1, 1420.0, 1000.0, 18.0, 18.0),
            PcbPad("2", "r40_2", "$17N20", 1, 1380.0, 1000.0, 18.0, 18.0),
        ],
    )
    r29 = PcbComponent(
        "c_r29",
        "R29",
        1,
        1700.0,
        800.0,
        0.0,
        "R0402",
        value="100Ω",
        mpn="0402WGF1000TCE",
        pads=[
            PcbPad("2", "r29_2", "EMMC_CLKOUT", 1, 1700.0, 820.0, 18.0, 18.0),
            PcbPad("1", "r29_1", "$13N43", 1, 1700.0, 780.0, 18.0, 18.0),
        ],
    )
    sw3 = PcbComponent(
        "c_sw3",
        "SW3",
        1,
        1700.0,
        500.0,
        0.0,
        "KEY-SMD",
        pads=[
            PcbPad("1", "sw3_1", "$13N43", 1, 1700.0, 500.0, 24.0, 24.0),
            PcbPad("2", "sw3_2", "GND", 1, 1760.0, 500.0, 24.0, 24.0),
        ],
    )
    u4 = PcbComponent(
        "c_u4",
        "U4",
        1,
        1000.0,
        1000.0,
        0.0,
        "FBGA-153",
        pads=[
            PcbPad("M6", "u4_clk", "$17N20", 1, 1000.0, 1000.0, 14.0, 14.0),
            PcbPad("A3", "u4_d0", "EMMC_D0", 1, 1000.0, 1100.0, 14.0, 14.0),
            PcbPad("B3", "u4_d4", "EMMC_D4", 1, 1000.0, 1200.0, 14.0, 14.0),
        ],
    )
    tracks = [
        # EMMC_CLKOUT connects U1.V34 -> R40.1 AND branches to R29.2
        PcbTrack("t1", "EMMC_CLKOUT", 1, 2000.0, 1000.0, 1420.0, 1000.0, 5.0),
        PcbTrack("t2", "EMMC_CLKOUT", 1, 1700.0, 1000.0, 1700.0, 820.0, 5.0),
        # $17N20 connects R40.2 -> U4.M6 (separate copper net!)
        PcbTrack("t3", "$17N20", 1, 1380.0, 1000.0, 1000.0, 1000.0, 5.0),
        # $13N43 connects R29.1 -> SW3.1 (branch!)
        PcbTrack("t4", "$13N43", 1, 1700.0, 780.0, 1700.0, 500.0, 5.0),
        # EMMC_D0 fully connected
        PcbTrack("t5", "EMMC_D0", 1, 2000.0, 1100.0, 1000.0, 1100.0, 5.0),
        # EMMC_D4 stub only (138 mil = 3.50 mm, disconnected from U4.B3!)
        PcbTrack("t6", "EMMC_D4", 1, 2000.0, 1200.0, 1862.0, 1200.0, 5.0),
    ]
    pcb = _make_empty_pcb(
        components={"U1": u1, "R40": r40, "R29": r29, "SW3": sw3, "U4": u4},
        tracks=tracks,
    )

    res = pcb_inspector.reconstruct_series_signal_paths(
        pcb,
        "U1",
        "U4",
        expected_signals=["EMMC_CLK", "EMMC_D0", "EMMC_D4"],
    )
    assert res["ok"] is False
    assert res["series_bridged_count"] == 1
    assert res["planned_members"] == ["EMMC_CLK", "EMMC_D0", "EMMC_D4"]
    assert res["recognized_members"] == ["EMMC_CLKOUT", "EMMC_D0", "EMMC_D4"]
    assert res["connected_members"] == ["EMMC_CLKOUT", "EMMC_D0"]
    assert res["diffs"]["planned_minus_recognized"] == ["EMMC_CLK"]
    assert res["diffs"]["recognized_minus_planned"] == ["EMMC_CLKOUT"]
    assert res["diffs"]["recognized_minus_connected"] == ["EMMC_D4"]

    clk_path = next(p for p in res["paths"] if p["root_net"] == "EMMC_CLKOUT")
    assert clk_path["is_series_bridged"] is True
    assert clk_path["nets"] == ["EMMC_CLKOUT", "$17N20"]
    assert [s["net"] for s in clk_path["segments"]] == ["EMMC_CLKOUT", "$17N20"]
    assert all(s["connected"] for s in clk_path["segments"])
    assert clk_path["all_segments_connected"] is True
    assert clk_path["series_components"][0]["ref"] == "R40"
    assert math.isclose(clk_path["segments"][1]["length_mil"], 380.0, abs_tol=1.0)

    # Verify R29 branch is preserved separately without polluting the main segment list
    assert len(clk_path["branches"]) == 1
    br = clk_path["branches"][0]
    assert br["via_component"] == "R29"
    assert br["terminal_endpoint"] == "SW3.1"
    assert br["nets"] == ["EMMC_CLKOUT", "$13N43"]
    assert br["all_segments_connected"] is True

    d4_path = next(p for p in res["paths"] if p["root_net"] == "EMMC_D4")
    assert d4_path["all_segments_connected"] is False
    assert math.isclose(d4_path["total_copper_length_mm"], 138.0 * 0.0254, abs_tol=0.05)
