"""v6.0 Regression Suite: Five-Category Rules, Unified Stackup Resolver & Layer-Eligibility Enforcement.

Covers all 18 stackup/layer/eligibility contracts plus custom fab stackups, same-layer role swaps,
inner-layer SI/PI cross-sections, process capability matrix honesty, and blocker explanations.
Zero external files, private paths, or live EDA client dependencies.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from agent_eda_flow.board_plan import load_board_plan, verify_board_plan
from agent_eda_flow.design_rules import (
    LAYER_CAPABILITY_MATRIX,
    CapabilityStatus,
    DesignRule,
    ResolvedDesignConfig,
    RuleCategory,
    builtin_core_rules,
    explain_blocker,
    get_layer_capability,
    list_supported_layer_counts,
    why_blocked,
)
from agent_eda_flow.eprj3_parser import ParsedPcb, PcbComponent, PcbPad, PcbPour, PcbTrack
from agent_eda_flow.master_rules import get_master_profile, recommend_bus_layer
from agent_eda_flow.si_pi_engine import (
    JLCPCB_STACKUPS,
    build_stackup_design_profile,
    calc_diff_stripline_zdiff,
    calc_stripline_z0,
    get_layer_cross_section,
    get_stackup,
    solve_width_for_layer_impedance,
    solve_width_for_target_impedance,
)
from agent_eda_flow.stackup_resolver import (
    BUILTIN_RESOLVED_STACKUPS,
    PhysicalCopperLayer,
    ResolvedStackup,
    ViaCapability,
    expected_eda_copper_layers,
    list_stackup_candidates,
    resolve_board_layers_and_stackup,
    resolve_eligible_layers,
    resolve_stackup,
    swap_layer_roles,
)

_STD_FAB: dict[str, Any] = {
    "min_track_mil": 4.0,
    "copper_clearance_mil": 4.0,
    "edge_clearance_mil": 12.0,
    "min_drill_mil": 8.0,
    "min_hole_gap_mil": 9.0,
    "min_annular_ring_mil": 3.0,
}


def _write_plan(tmp_path: Path, name: str, payload: dict[str, Any]) -> Path:
    p = tmp_path / name
    p.write_text(json.dumps(payload), encoding="utf-8")
    return p


def _make_custom_6l_pcbway() -> dict[str, Any]:
    """Realistic external non-JLCPCB 6-layer stackup (PCBWay 6L 1.6mm 2116, SIG-GND-SIG-PWR-GND-SIG)."""
    return {
        "code": "PCBWAY-6L-1.6MM-2116",
        "vendor": "PCBWay",
        "description": "External PCBWay 6-layer 1.6mm 2116 stackup (FR-4 Tg170)",
        "board_thickness_mm": 1.6,
        "copper_layers": [
            {"physical_index": 1, "eda_layer_id": 1, "name": "L1_TOP", "role": "SIGNAL", "copper_oz": 1.0},
            {"physical_index": 2, "eda_layer_id": 15, "name": "L2_GND", "role": "PLANE", "copper_oz": 0.5, "plane_net_family": "GND"},
            {"physical_index": 3, "eda_layer_id": 16, "name": "L3_HS_SIG", "role": "SIGNAL", "copper_oz": 0.5},
            {"physical_index": 4, "eda_layer_id": 17, "name": "L4_PWR", "role": "PLANE", "copper_oz": 0.5, "plane_net_family": "POWER"},
            {"physical_index": 5, "eda_layer_id": 18, "name": "L5_GND", "role": "PLANE", "copper_oz": 0.5, "plane_net_family": "GND"},
            {"physical_index": 6, "eda_layer_id": 2, "name": "L6_BOT", "role": "SIGNAL", "copper_oz": 1.0},
        ],
        "dielectrics": [
            {"thickness_mil": 4.5, "er": 4.2},
            {"thickness_mil": 18.0, "er": 4.5},
            {"thickness_mil": 10.0, "er": 4.2},
            {"thickness_mil": 18.0, "er": 4.5},
            {"thickness_mil": 4.5, "er": 4.2},
        ],
        "via_capabilities": [
            {
                "via_type": "through_hole",
                "start_physical": 1,
                "end_physical": 6,
                "min_drill_mil": 8.0,
                "min_od_mil": 16.0,
                "vippo_allowed": True,
                "supported": True,
            }
        ],
    }


def _make_custom_4l_oshpark() -> dict[str, Any]:
    """Realistic external non-JLCPCB 4-layer FR408HR stackup (OSH Park)."""
    return {
        "code": "OSHPARK-4L-FR408HR",
        "vendor": "OSH Park",
        "description": "OSH Park 4-Layer FR408HR 1.6mm (Dk=3.66)",
        "board_thickness_mm": 1.6,
        "copper_layers": [
            {
                "physical_index": 1,
                "eda_layer_id": 1,
                "name": "L1_TOP",
                "role": "SIGNAL",
                "copper_oz": 1.0,
                "dielectric_below_mil": 6.7,
                "er_below": 3.66,
            },
            {
                "physical_index": 2,
                "eda_layer_id": 15,
                "name": "L2_GND",
                "role": "PLANE",
                "copper_oz": 0.5,
                "dielectric_above_mil": 6.7,
                "er_above": 3.66,
                "dielectric_below_mil": 47.0,
                "er_below": 3.66,
                "plane_net_family": "GND",
            },
            {
                "physical_index": 3,
                "eda_layer_id": 16,
                "name": "L3_PWR",
                "role": "PLANE",
                "copper_oz": 0.5,
                "dielectric_above_mil": 47.0,
                "er_above": 3.66,
                "dielectric_below_mil": 6.7,
                "er_below": 3.66,
                "plane_net_family": "POWER",
            },
            {
                "physical_index": 4,
                "eda_layer_id": 2,
                "name": "L4_BOT",
                "role": "SIGNAL",
                "copper_oz": 1.0,
                "dielectric_above_mil": 6.7,
                "er_above": 3.66,
            },
        ],
    }


# ---------------------------------------------------------------------------
# 1. Five-Category DesignRule, Blocker Explainer, Capability Matrix & Config
# ---------------------------------------------------------------------------


def test_five_rule_categories_and_explain_blocker_semantics() -> None:
    assert [c.value for c in RuleCategory] == [
        "ENGINEERING_FACT",
        "USER_LOCKED",
        "SCOPED_ENGINEERING_RULE",
        "OPTIMIZATION_PREFERENCE",
        "HISTORICAL_REFERENCE",
    ]

    rules = [
        DesignRule(
            rule_id="USER_LOCK_J1_EDGE",
            category=RuleCategory.USER_LOCKED,
            source="project_spec.mechanical",
            version="1.0",
            scope={"action": "move"},
            unit="mil",
            target="J1",
            check_method="anchor_lock_check",
            allow_alternative_search=False,
            conflict_policy="reject_and_report_minimal_conflict",
            invalidation_conditions=("enclosure_rev_changed",),
            summary="USB-C connector J1 is mechanically locked to enclosure cutout at x=0.",
            owner="user_mechanical_spec",
            location="board_west_edge (0, 600) mil",
            alternative_actions=("Move surrounding ESD/filter parts instead of J1.",),
        ),
        DesignRule(
            rule_id="SCOPED_PLANE_L15",
            category=RuleCategory.SCOPED_ENGINEERING_RULE,
            source="stackup_resolver",
            version="6.0",
            scope={"layer_role": "PLANE", "action": "route"},
            unit="layer_id",
            target="layer:15",
            check_method="resolve_eligible_layers",
            allow_alternative_search=True,
            conflict_policy="reject_plane_route",
            invalidation_conditions=("layer_roles_swapped",),
            summary="Layer 15 (L2_GND) is an unbroken GND plane and cannot carry signal routes.",
            owner="stackup_resolver",
            location="Inner1 (EDA ID 15)",
        ),
        DesignRule(
            rule_id="FACT_NO_VIPPO_4L",
            category=RuleCategory.ENGINEERING_FACT,
            source="jlcpcb.capabilities",
            version="2026",
            scope={"layers": [2, 4], "action": "select"},
            unit="layers",
            target="via:vippo",
            check_method="via_capability_check",
            allow_alternative_search=True,
            conflict_policy="rebind_candidate_or_upgrade",
            invalidation_conditions=("layer_count_changed",),
            summary="VIPPO resin-plugged via-in-pad is unsupported on 4L standard process.",
            owner="fab_capability_matrix",
        ),
        DesignRule(
            rule_id="PREF_0402_DEFAULT",
            category=RuleCategory.OPTIMIZATION_PREFERENCE,
            source="bom_policy",
            version="1.0",
            scope={"action": "select"},
            unit="package",
            target="R1",
            check_method="cost_rank",
            allow_alternative_search=True,
            conflict_policy="allow_deviation_with_tradeoff",
            invalidation_conditions=("density_override",),
            summary="Prefer 0402 basic part unless board density requires 0201.",
            owner="bom_optimizer",
        ),
        DesignRule(
            rule_id="HIST_PREV_BOARD_U4_ROT",
            category=RuleCategory.HISTORICAL_REFERENCE,
            source="examples.case_prev",
            version="4.0",
            scope={"action": "move"},
            unit="deg",
            target="U4",
            check_method="case_study_only",
            allow_alternative_search=True,
            conflict_policy="reference_only_never_block",
            invalidation_conditions=("new_project",),
            summary="Previous board rotated U4 to 90 deg; reference only.",
            owner="historical_case_library",
        ),
    ]

    # Round-trip serialization of every DesignRule
    for r in rules:
        rt = DesignRule.from_dict(r.to_dict())
        assert rt == r

    # 1) Cannot move USER_LOCKED J1
    blk_move = explain_blocker("J1", rules, {"action": "move"})
    assert blk_move["blocked"] is True
    assert blk_move["minimal_conflict_set"] == ["USER_LOCK_J1_EDGE"]
    assert blk_move["blockers"][0]["blocker"] == "user_mechanical_spec"
    assert blk_move["blockers"][0]["location"] == "board_west_edge (0, 600) mil"
    assert blk_move["alternative_actions"] == ["Move surrounding ESD/filter parts instead of J1."]

    # 2) Cannot route on PLANE layer 15, but becomes out-of-scope with explicit reason after role swap to SIGNAL
    blk_route_plane = why_blocked({"kind": "layer", "id": 15, "action": "route", "layer_role": "PLANE"}, rules)
    assert blk_route_plane["blocked"] is True
    assert blk_route_plane["minimal_conflict_set"] == ["SCOPED_PLANE_L15"]
    assert blk_route_plane["blockers"][0]["location"] == "Inner1 (EDA ID 15)"
    assert blk_route_plane["alternative_actions"]

    blk_route_sig = explain_blocker("layer:15", rules, {"action": "route", "layer_role": "SIGNAL"})
    assert blk_route_sig["blocked"] is False
    assert len(blk_route_sig["out_of_scope_rules"]) == 1
    assert blk_route_sig["out_of_scope_rules"][0]["rule_id"] == "SCOPED_PLANE_L15"
    assert "layer_role" in blk_route_sig["out_of_scope_rules"][0]["reason"]

    # 3) Cannot select VIPPO on 4L (ENGINEERING_FACT), allowed on 6L
    blk_vippo_4l = explain_blocker("via:vippo", rules, {"layers": 4, "action": "select"})
    assert blk_vippo_4l["blocked"] is True
    assert blk_vippo_4l["minimal_conflict_set"] == ["FACT_NO_VIPPO_4L"]
    blk_vippo_6l = explain_blocker("via:vippo", rules, {"layers": 6, "action": "select"})
    assert blk_vippo_6l["blocked"] is False
    assert blk_vippo_6l["out_of_scope_rules"][0]["rule_id"] == "FACT_NO_VIPPO_4L"

    # 4) OPTIMIZATION_PREFERENCE is advisory, NOT a hard blocker
    blk_pref = explain_blocker("R1", rules, {"action": "select"})
    assert blk_pref["blocked"] is False
    assert len(blk_pref["advisory_preferences"]) == 1
    assert blk_pref["advisory_preferences"][0]["rule_id"] == "PREF_0402_DEFAULT"

    # 5) HISTORICAL_REFERENCE must NEVER block a new board!
    blk_hist = explain_blocker("U4", rules, {"action": "move"})
    assert blk_hist["blocked"] is False
    assert len(blk_hist["ignored_historical_references"]) == 1
    assert blk_hist["ignored_historical_references"][0]["rule_id"] == "HIST_PREV_BOARD_U4_ROT"
    assert "prohibited" in blk_hist["ignored_historical_references"][0]["non_blocking_reason"]

    # Core builtin rules span all 5 categories
    core_cats = {r.category for r in builtin_core_rules()}
    assert {
        RuleCategory.ENGINEERING_FACT,
        RuleCategory.SCOPED_ENGINEERING_RULE,
        RuleCategory.OPTIMIZATION_PREFERENCE,
        RuleCategory.HISTORICAL_REFERENCE,
    } <= core_cats


def test_layer_capability_matrix_honesty_and_resolved_design_config() -> None:
    expected_keys = {
        "1L", "2L", "4L", "6L", "8L", "10L", "12L", "14L", "16L", "32L",
        "BLIND_BURIED_VIA", "HDI_MICROVIA", "RIGID_FLEX",
    }
    assert expected_keys <= set(LAYER_CAPABILITY_MATRIX.keys())
    assert list_supported_layer_counts() == (2, 4, 6, 8, 10, 12)

    # Unsupported entries must honestly report UNSUPPORTED, supported=False, and concrete gaps
    for k in ("1L", "14L", "16L", "32L", "BLIND_BURIED_VIA", "HDI_MICROVIA", "RIGID_FLEX"):
        entry = LAYER_CAPABILITY_MATRIX[k]
        assert entry.status == CapabilityStatus.UNSUPPORTED
        assert entry.supported is False
        assert len(entry.gaps) >= 1
        assert len(entry.evidence_columns) == 6
        assert all(v in {"UNSUPPORTED", "NOT_APPLICABLE"} for v in entry.evidence_columns.values())

    # Dynamic lookup for unlisted layer counts (3L, 5L, 18L) is also honestly UNSUPPORTED
    for odd_n in (3, 5, 18):
        cap = get_layer_capability(odd_n)
        assert cap.status == CapabilityStatus.UNSUPPORTED and cap.supported is False and cap.gaps

    # Supported layer counts match JLCPCB_STACKUPS presets 1-to-1
    matrix_presets = set()
    for n in (2, 4, 6, 8, 10, 12):
        entry = get_layer_capability(n)
        assert entry.status == CapabilityStatus.SUPPORTED and entry.supported is True
        assert entry.evidence_columns["hardware_bringup_evidence"] == CapabilityStatus.UNMEASURED.value
        matrix_presets.update(entry.preset_codes)
    assert matrix_presets == set(JLCPCB_STACKUPS.keys())

    # ResolvedDesignConfig provenance tracking
    cfg = ResolvedDesignConfig(config_id="unit_test")
    cfg.set_value("layers", 6, source="board_spec", category=RuleCategory.USER_LOCKED, is_default=False, raw_input=6)
    cfg.set_value(
        "outer_layer_gnd_pour",
        "none",
        source="board_plan.default",
        category=RuleCategory.OPTIMIZATION_PREFERENCE,
        is_default=True,
    )
    assert cfg.get("layers") == 6
    assert cfg.defaults_used() == ["outer_layer_gnd_pour"]
    assert cfg.user_locked_keys() == ["layers"]
    assert cfg.source_of("layers")["category"] == "USER_LOCKED"
    d = cfg.to_dict()
    assert d["values"]["layers"] == 6 and d["defaults_used"] == ["outer_layer_gnd_pour"]


# ---------------------------------------------------------------------------
# 2. Unified Stackup Resolution, 22 Presets, Conflict & Unsupported Rejection
# ---------------------------------------------------------------------------


def test_stackup_resolution_all_22_presets_and_same_layer_candidates() -> None:
    assert len(BUILTIN_RESOLVED_STACKUPS) == 22
    assert set(BUILTIN_RESOLVED_STACKUPS.keys()) == set(JLCPCB_STACKUPS.keys())

    # Every one of the 22 registered presets resolves cleanly with exact physical continuity
    for code, preset in JLCPCB_STACKUPS.items():
        st = resolve_stackup(stackup_code=code)
        assert st.code == code
        assert st.layer_count == preset.layers
        assert st.prepreg_h_mil == preset.prepreg_h_mil
        assert st.er == preset.er
        assert st.outer_cu_oz == preset.outer_cu_oz
        assert st.inner_cu_oz == preset.inner_cu_oz
        assert st.eda_layer_ids == expected_eda_copper_layers(preset.layers)
        assert resolve_board_layers_and_stackup({"board": {"stackup": code}}) == (preset.layers, code)
        assert get_master_profile(code).layer_count == preset.layers

        # Verify physical dielectric boundary continuity top-to-bottom
        assert st.copper_layers[0].dielectric_above_mil is None
        assert st.copper_layers[-1].dielectric_below_mil is None
        for i in range(st.layer_count - 1):
            assert st.copper_layers[i].dielectric_below_mil == st.copper_layers[i + 1].dielectric_above_mil
            assert st.copper_layers[i].er_below == st.copper_layers[i + 1].er_above

    # Same-layer candidate lookup: 10L ONLY returns 10L, 12L ONLY returns 12L
    cands_10 = list_stackup_candidates(10)
    assert [c.code for c in cands_10] == ["JLC10161H-3313"]
    assert all(c.layer_count == 10 for c in cands_10)

    cands_12 = list_stackup_candidates(12)
    assert [c.code for c in cands_12] == ["JLC12161H-3313", "JLC12161H-1080"]
    assert all(c.layer_count == 12 for c in cands_12)

    # Layer-only resolution returns exact matching layer count for all supported tiers
    for n, expected_default in (
        (2, "JLC-2L-1.6MM"),
        (4, "JLC04161H-7628"),
        (6, "JLC06161H-3313"),
        (8, "JLC08161H-3313"),
        (10, "JLC10161H-3313"),
        (12, "JLC12161H-3313"),
    ):
        st = resolve_stackup(layers=n)
        assert st.layer_count == n and st.code == expected_default
        assert resolve_board_layers_and_stackup({"board": {"layers": n}}) == (n, expected_default)
        assert get_master_profile(n).layer_count == n


@pytest.mark.parametrize("bad_layers", [1, 0, -2, 3, 5, 7, 9, 11, 14, 16, 32])
def test_unsupported_layer_counts_honestly_rejected_everywhere(bad_layers: int) -> None:
    with pytest.raises(ValueError, match="UNSUPPORTED"):
        resolve_stackup(layers=bad_layers)
    with pytest.raises(ValueError, match="UNSUPPORTED"):
        list_stackup_candidates(bad_layers)
    with pytest.raises(ValueError, match="UNSUPPORTED"):
        resolve_board_layers_and_stackup({"board": {"layers": bad_layers}})
    with pytest.raises(ValueError, match="UNSUPPORTED"):
        get_master_profile(bad_layers)


def test_conflicting_layers_and_stackup_rejected_explicitly(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="conflict"):
        resolve_stackup(layers=12, stackup_code="JLC04161H-7628")

    with pytest.raises(ValueError, match="conflict"):
        resolve_board_layers_and_stackup({"board": {"layers": 12, "stackup": "JLC04161H-7628"}})

    # Board-plan with conflicting layers vs stackup
    p_conflict = _write_plan(
        tmp_path,
        "conflict.json",
        {
            "schema": "agent-eda-flow/board-plan/v1",
            "layers": 12,
            "stackup": "JLC04161H-7628",
            "fabrication": _STD_FAB,
        },
    )
    with pytest.raises(ValueError, match="conflict"):
        load_board_plan(p_conflict)

    # Board-plan with conflicting master_tier vs stackup
    p_mt_conflict = _write_plan(
        tmp_path,
        "mt_conflict.json",
        {
            "schema": "agent-eda-flow/board-plan/v1",
            "stackup": "JLC12161H-3313",
            "master_tier": "6L",
            "fabrication": _STD_FAB,
        },
    )
    with pytest.raises(ValueError, match="conflicts"):
        load_board_plan(p_mt_conflict)


def test_persisted_pcb_stackup_readback_and_conflict_checks() -> None:
    pcb_6l = ParsedPcb(
        title="PERSISTED_6L",
        uuid="p6",
        board_bbox=(0.0, 0.0, 1000.0, 800.0),
        board_outline=[(0.0, 0.0), (1000.0, 0.0), (1000.0, 800.0), (0.0, 800.0)],
        cutouts=[],
        layers={
            1: {"layerName": "TopLayer"},
            15: {"layerName": "Inner1_GND"},
            16: {"layerName": "Inner2_SIG"},
            17: {"layerName": "Inner3_SIG"},
            18: {"layerName": "Inner4_GND"},
            2: {"layerName": "BottomLayer"},
        },
        nets={"GND", "SIG_A"},
        components={},
        tracks=[PcbTrack("t1", "SIG_A", 17, 100.0, 100.0, 400.0, 100.0, 5.0)],
        vias=[],
        regions=[],
        pours=[
            PcbPour("p1", "GND", 15, "L2_GND", (10.0, 10.0, 990.0, 790.0), []),
            PcbPour("p2", "GND", 18, "L5_GND", (10.0, 10.0, 990.0, 790.0), []),
        ],
        poured_count=2,
        silk_texts=[],
    )
    st_read = resolve_stackup(persisted_pcb=pcb_6l)
    assert st_read.layer_count == 6
    assert st_read.source == "persisted_pcb"
    assert st_read.plane_layer_ids == (15, 18)
    assert st_read.signal_layer_ids == (1, 16, 17, 2)
    assert st_read.get_layer_by_eda_id(17).reference_layers == (18,)

    # Persisted PCB layer count conflict vs explicit stackup_code must fail
    with pytest.raises(ValueError, match="conflict"):
        resolve_stackup(stackup_code="JLC04161H-7628", persisted_pcb=pcb_6l)

    # Persisted 14L PCB must be honestly rejected as UNSUPPORTED
    bad_14l_pcb = {"layers": {lid: {"layerName": f"L{lid}"} for lid in (1, *range(15, 27), 2)}}
    with pytest.raises(ValueError, match="UNSUPPORTED"):
        resolve_stackup(persisted_pcb=bad_14l_pcb)


# ---------------------------------------------------------------------------
# 3. Layer Eligibility Across 2L..12L & Explicit Conflict Fail-Fast (11+ Checks)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("n_layers", [2, 4, 6, 8, 10, 12])
def test_outer_only_routing_eligibility_across_2l_to_12l(tmp_path: Path, n_layers: int) -> None:
    prof = get_master_profile(n_layers)
    plane_lids = list(range(15, 15 + n_layers - 2))
    plan_file = _write_plan(
        tmp_path,
        f"outer_only_{n_layers}l.json",
        {
            "schema": "agent-eda-flow/board-plan/v1",
            "stackup": prof.default_stackup,
            "fabrication": _STD_FAB,
            "routing_layers": [1, 2],
            "plane_layers": plane_lids,
            "nets": [{"name": "CTRL_0", "min_width_mil": 5.0}],
            "bus_rivers": [{"name": "EMMC_HS400_BUS", "nets": ["EMMC_D0", "EMMC_D1"]}],
            "diff_pairs": [{"pos": "TEST_P", "neg": "TEST_N", "width_mil": 5.0, "gap_mil": 7.0}],
        },
    )
    bp = load_board_plan(plan_file)
    assert bp.eligible_routing_layers == (1, 2)
    assert bp.bus_rivers[0].layer_id in {1, 2}
    assert set(bp.diff_pairs[0].layers) <= {1, 2} and len(bp.diff_pairs[0].layers) >= 1
    assert set(bp.nets[0].layers) <= {1, 2}

    cfg = bp.to_resolved_design_config()
    assert cfg.get("eligible_routing_layers") == [1, 2]
    assert cfg.get("layers") == n_layers


@pytest.mark.parametrize("bad_layers", [[999], [1, 999], [15]])
def test_explicit_invalid_or_plane_layers_fail_fast_with_source_field(
    tmp_path: Path, bad_layers: list[int]
) -> None:
    base_plan: dict[str, Any] = {
        "schema": "agent-eda-flow/board-plan/v1",
        "stackup": "JLC12161H-3313",
        "fabrication": _STD_FAB,
        "routing_layers": [1, 2],
        "plane_layers": list(range(15, 25)),
    }

    # 1) diff_pairs[].layers
    dp_file = _write_plan(
        tmp_path,
        f"dp_{bad_layers[-1]}.json",
        {
            **base_plan,
            "diff_pairs": [
                {"pos": "TEST_P", "neg": "TEST_N", "width_mil": 5.0, "gap_mil": 7.0, "layers": bad_layers}
            ],
        },
    )
    with pytest.raises(ValueError, match=r"diff_pairs\[0\]\.layers"):
        load_board_plan(dp_file)

    # 2) nets[].layers
    net_file = _write_plan(
        tmp_path,
        f"net_{bad_layers[-1]}.json",
        {
            **base_plan,
            "nets": [{"name": "SIG_X", "min_width_mil": 5.0, "layers": bad_layers}],
        },
    )
    with pytest.raises(ValueError, match=r"nets\[0\]\.layers"):
        load_board_plan(net_file)

    # 3) bus_rivers[].layer_id
    br_file = _write_plan(
        tmp_path,
        f"br_{bad_layers[-1]}.json",
        {
            **base_plan,
            "bus_rivers": [{"name": "BUS_X", "nets": ["B0", "B1"], "layer_id": bad_layers[-1]}],
        },
    )
    with pytest.raises(ValueError, match=r"bus_rivers\[0\]\.layer_id"):
        load_board_plan(br_file)


def test_explicit_valid_outer_pair_and_recommend_bus_layer_strictness(tmp_path: Path) -> None:
    plan_ok = _write_plan(
        tmp_path,
        "dp_valid_1_2.json",
        {
            "schema": "agent-eda-flow/board-plan/v1",
            "stackup": "JLC12161H-3313",
            "fabrication": _STD_FAB,
            "routing_layers": [1, 2],
            "plane_layers": list(range(15, 25)),
            "diff_pairs": [
                {"pos": "TEST_P", "neg": "TEST_N", "width_mil": 5.0, "gap_mil": 7.0, "layers": [1, 2]}
            ],
        },
    )
    bp = load_board_plan(plan_ok)
    assert bp.diff_pairs[0].layers == (1, 2)

    # recommend_bus_layer must obey available_layers strictly and fail on empty or illegal sets
    for n in (6, 8, 10, 12):
        assert recommend_bus_layer("EMMC_HS400_BUS", n, available_layers=[1, 2]) in {1, 2}
    with pytest.raises(ValueError, match="empty"):
        recommend_bus_layer("EMMC_HS400_BUS", 8, available_layers=[])
    with pytest.raises(ValueError, match="invalid"):
        recommend_bus_layer("EMMC_HS400_BUS", 8, available_layers=[999])


def test_resolve_eligible_layers_intersections_and_layer_metadata() -> None:
    base = resolve_stackup(layers=8)
    # Add per-layer net restriction on L3(16) and region keepout on L4(17)
    constrained = swap_layer_roles(
        base,
        {
            16: {"role": "SIGNAL", "allowed_nets": ["DDR_*"]},
            17: {"role": "SIGNAL", "region_constraints": [{"region": "RF_ZONE", "prohibit": ["TRACK"]}]},
        },
    )
    # For a non-DDR net inside RF_ZONE, neither 16 (DDR-only) nor 17 (RF_ZONE blocked) is eligible
    elig = resolve_eligible_layers(
        constrained,
        net_allowed_layers=[1, 16, 17, 19],
        region_allowed_layers=[16, 17, 19, 2],
        ref_plane_required=True,
        net_name="SPI_CLK",
        region_name="RF_ZONE",
    )
    assert elig == (19,)

    # For a DDR net outside RF_ZONE, 16 IS eligible
    elig_ddr = resolve_eligible_layers(
        constrained,
        net_allowed_layers=[1, 16, 17, 19],
        region_allowed_layers=[16, 17, 19, 2],
        ref_plane_required=True,
        net_name="DDR_DQ0",
        region_name="MAIN_CORE",
    )
    assert elig_ddr == (16, 17, 19)

    # Empty intersection raises ValueError
    with pytest.raises(ValueError, match="no eligible routing layers"):
        resolve_eligible_layers(base, net_allowed_layers=[1], region_allowed_layers=[2])


# ---------------------------------------------------------------------------
# 4. Same-Layer Role Swap (SIGNAL <-> PLANE) & Reference/Evidence Invalidation
# ---------------------------------------------------------------------------


def test_swap_layer_roles_propagates_across_all_entrypoints(tmp_path: Path) -> None:
    st6 = resolve_stackup(layers=6)
    assert st6.signal_layer_ids == (1, 16, 2)
    assert st6.plane_layer_ids == (15, 17, 18)
    assert st6.get_layer_by_eda_id(1).reference_layers == (15,)
    assert st6.get_layer_by_eda_id(16).reference_layers == (15, 17)
    assert st6.evidence_status == "VALID"

    # Swap inner1 (15: PLANE -> SIGNAL) and inner2 (16: SIGNAL -> PLANE) on the same 6L stackup!
    swapped = swap_layer_roles(st6, {"inner1": "SIGNAL", "inner2": "PLANE"})
    assert swapped.layer_count == 6
    assert swapped.signal_layer_ids == (1, 15, 2)
    assert swapped.plane_layer_ids == (16, 17, 18)
    assert swapped.evidence_status == "INVALIDATED_BY_ROLE_SWAP"
    assert "reference_plane_continuity" in swapped.invalidated_evidence
    assert "impedance_cross_section" in swapped.invalidated_evidence

    # Reference layers automatically recomputed: L1(1) lost adjacent plane; L2(15) now references L3(16)
    assert swapped.get_layer_by_eda_id(1).reference_layers == ()
    assert swapped.get_layer_by_eda_id(15).reference_layers == (16,)
    assert swapped.get_layer_by_eda_id(2).reference_layers == (18,)

    # Eligibility & ref_plane_required obey new roles strictly
    assert resolve_eligible_layers(swapped) == (1, 15, 2)
    assert resolve_eligible_layers(swapped, ref_plane_required=True) == (15, 2)
    assert resolve_eligible_layers(swapped, explicit_layers=[15], source_field="test") == (15,)
    with pytest.raises(ValueError, match="PLANE"):
        resolve_eligible_layers(swapped, explicit_layers=[16], source_field="diff_pairs[0].layers")

    # Master rules bus assignment obeys swapped stackup (routes DDR on 15, NEVER on plane 16!)
    assert recommend_bus_layer("DDR_DQ", swapped) == 15

    # SI/PI cross-section reflects invalidated L1 reference & new L2(15) plane reference
    xs_l1 = get_layer_cross_section(swapped, 1)
    assert xs_l1["geometry_mode"] == "unreferenced_outer"
    assert xs_l1["adjacent_reference_layers"] == []
    xs_l15 = get_layer_cross_section(swapped, 15)
    assert xs_l15["adjacent_reference_layers"] == [16]

    # BoardPlan with `layer_roles` obeys the exact same swapped roles across nets, diff_pairs & bus_rivers
    swapped_plan = _write_plan(
        tmp_path,
        "swapped_6l.json",
        {
            "schema": "agent-eda-flow/board-plan/v1",
            "stackup": "JLC06161H-3313",
            "layer_roles": {"inner1": "SIGNAL", "inner2": "PLANE"},
            "fabrication": _STD_FAB,
            "nets": [{"name": "SIG_SWAPPED", "min_width_mil": 4.5, "layers": [1, 15, 2]}],
            "bus_rivers": [{"name": "DDR_BUS", "nets": ["DDR_D0", "DDR_D1"]}],
            "diff_pairs": [{"pos": "MIPI_P", "neg": "MIPI_N", "width_mil": 4.5, "gap_mil": 6.0}],
        },
    )
    bp = load_board_plan(swapped_plan)
    assert bp.eligible_routing_layers == (1, 15, 2)
    assert bp.bus_rivers[0].layer_id == 15
    assert bp.diff_pairs[0].layers == (1, 15, 2)
    assert bp.resolved_stackup is not None
    assert bp.resolved_stackup.evidence_status == "INVALIDATED_BY_ROLE_SWAP"

    # Attempting to route on newly-declared PLANE layer 16 must fail fast
    bad_swapped_plan = _write_plan(
        tmp_path,
        "swapped_6l_bad.json",
        {
            "schema": "agent-eda-flow/board-plan/v1",
            "stackup": "JLC06161H-3313",
            "layer_roles": {"inner1": "SIGNAL", "inner2": "PLANE"},
            "fabrication": _STD_FAB,
            "bus_rivers": [{"name": "DDR_BUS", "nets": ["DDR_D0", "DDR_D1"], "layer_id": 16}],
        },
    )
    with pytest.raises(ValueError, match=r"bus_rivers\[0\]\.layer_id"):
        load_board_plan(bad_swapped_plan)


# ---------------------------------------------------------------------------
# 5. Custom External Fab Stackups (Data-Driven, Zero Code Branches) & Inner SI/PI
# ---------------------------------------------------------------------------


def test_custom_external_fab_stackup_end_to_end_without_code_changes(tmp_path: Path) -> None:
    custom_6l = _make_custom_6l_pcbway()
    assert custom_6l["code"] not in JLCPCB_STACKUPS

    st = resolve_stackup(custom_stackup=custom_6l)
    assert isinstance(st, ResolvedStackup)
    assert st.code == "PCBWAY-6L-1.6MM-2116"
    assert st.vendor == "PCBWay"
    assert st.layer_count == 6
    assert st.is_custom is True
    assert st.signal_layer_ids == (1, 16, 2)
    assert st.plane_layer_ids == (15, 17, 18)

    # SI/PI works directly on custom stackup for both outer microstrip AND inner L3(16) stripline!
    prof = build_stackup_design_profile(st)
    assert prof["stackup"] == "PCBWAY-6L-1.6MM-2116" and prof["layers"] == 6
    assert 3.0 <= prof["rf_50ohm_cpwg_12mil_gap"]["solved_width_mil"] <= 40.0

    xs_l16 = get_layer_cross_section(st, 16)
    assert xs_l16["geometry_mode"] in {"stripline", "asymmetric_stripline"}
    assert xs_l16["adjacent_reference_layers"] == [15, 17]
    w_inner = solve_width_for_layer_impedance(st, eda_layer_id=16, mode="stripline", target_ohm=50.0)
    assert abs(w_inner["computed_ohm"] - 50.0) <= 1.0
    assert 2.0 <= w_inner["solved_width_mil"] <= 20.0

    # BoardPlan loads custom_stackup, validates PCB, and verifies board plan without JLCPCB_STACKUPS KeyError!
    custom_4l = _make_custom_4l_oshpark()
    plan_file = _write_plan(
        tmp_path,
        "custom_oshpark_4l.json",
        {
            "schema": "agent-eda-flow/board-plan/v1",
            "stackup": "OSHPARK-4L-FR408HR",
            "custom_stackup": custom_4l,
            "fabrication": _STD_FAB,
            "nets": [{"name": "SIG_A", "min_width_mil": 5.0, "layers": [1, 2]}],
            "bus_rivers": [{"name": "SPI_BUS", "nets": ["SPI_SCK", "SPI_MOSI"]}],
            "diff_pairs": [{"pos": "USB_DP", "neg": "USB_DM", "width_mil": 6.0, "gap_mil": 6.0}],
        },
    )
    bp = load_board_plan(plan_file)
    assert bp.stackup == "OSHPARK-4L-FR408HR"
    assert bp.stackup_layer_count == 4
    assert bp.eligible_routing_layers == (1, 2)
    assert bp.bus_rivers[0].layer_id in {1, 2}
    assert bp.diff_pairs[0].layers == (1, 2)

    pcb_4l = ParsedPcb(
        title="OSHPARK_TEST",
        uuid="osh4",
        board_bbox=(0.0, 0.0, 1000.0, 800.0),
        board_outline=[(0.0, 0.0), (1000.0, 0.0), (1000.0, 800.0), (0.0, 800.0)],
        cutouts=[],
        layers={
            1: {"layerName": "TopLayer"},
            15: {"layerName": "Inner1"},
            16: {"layerName": "Inner2"},
            2: {"layerName": "BottomLayer"},
        },
        nets={"SIG_A", "GND"},
        components={
            "R1": PcbComponent(
                "c1", "R1", 1, 200.0, 400.0, 0.0,
                pads=[PcbPad("1", "p1", "SIG_A", 1, 200.0, 400.0, 20.0, 20.0)],
                bbox=(180.0, 380.0, 220.0, 420.0),
            ),
            "R2": PcbComponent(
                "c2", "R2", 1, 600.0, 400.0, 0.0,
                pads=[PcbPad("1", "p2", "SIG_A", 1, 600.0, 400.0, 20.0, 20.0)],
                bbox=(580.0, 380.0, 620.0, 420.0),
            ),
        },
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    bp.validate_board(pcb_4l)
    pcb_4l.tracks = [PcbTrack("t1", "SIG_A", 1, 200.0, 400.0, 600.0, 400.0, 6.0)]
    rep = verify_board_plan(pcb_4l, bp)
    assert rep["passed"] is True

    # Negative custom_stackup checks: blind/buried vias, unsupported layer count, dielectric mismatch
    bad_hdi = {
        **custom_6l,
        "via_capabilities": [
            {
                "via_type": "blind_microvia",
                "start_physical": 1,
                "end_physical": 2,
                "min_drill_mil": 4.0,
                "min_od_mil": 10.0,
                "vippo_allowed": False,
                "supported": True,
            }
        ],
    }
    with pytest.raises(ValueError, match="UNSUPPORTED"):
        resolve_stackup(custom_stackup=bad_hdi)

    bad_14l = {
        "code": "CUSTOM-14L",
        "copper_layers": [{"physical_index": i + 1, "role": "SIGNAL"} for i in range(14)],
    }
    with pytest.raises(ValueError, match="UNSUPPORTED"):
        resolve_stackup(custom_stackup=bad_14l)

    bad_diel = {
        "code": "BAD-DIEL-2L",
        "copper_layers": [
            {"physical_index": 1, "eda_layer_id": 1, "name": "L1", "role": "SIGNAL", "dielectric_below_mil": 10.0, "er_below": 4.2},
            {"physical_index": 2, "eda_layer_id": 2, "name": "L2", "role": "SIGNAL", "dielectric_above_mil": 12.0, "er_above": 4.2},
        ],
    }
    with pytest.raises(ValueError, match="inconsistent dielectric"):
        resolve_stackup(custom_stackup=bad_diel)


def test_si_pi_engine_inner_stripline_and_backward_compatibility() -> None:
    # Existing get_stackup & solve_width_for_target_impedance remain compatible
    st4 = get_stackup("JLC04161H-7628")
    assert st4.layers == 4 and st4.prepreg_h_mil == 8.28
    rf_out = solve_width_for_target_impedance("JLC04161H-7628", mode="cpwg", target_ohm=50.0, gap_or_space_mil=10.0)
    assert abs(rf_out["computed_ohm"] - 50.0) <= 0.5

    # Inner stripline cross-sections across 6L, 8L, 10L, 12L
    for code, inner_lid in (
        ("JLC06161H-3313", 16),
        ("JLC08161H-3313", 19),
        ("JLC10161H-3313", 16),
        ("JLC12161H-3313", 21),
        ("JLC12161H-1080", 23),
    ):
        xs = get_layer_cross_section(code, inner_lid)
        assert xs["eda_layer_id"] == inner_lid and xs["is_outer"] is False
        assert xs["ref_above_h_mil"] is not None and xs["ref_below_h_mil"] is not None
        se = solve_width_for_layer_impedance(code, eda_layer_id=inner_lid, mode="auto", target_ohm=50.0)
        assert se["mode"] == "stripline" and abs(se["computed_ohm"] - 50.0) <= 1.0
        diff = solve_width_for_layer_impedance(
            code, eda_layer_id=inner_lid, mode="diff", target_ohm=85.0, gap_or_space_mil=5.0
        )
        assert diff["mode"] == "diff_stripline" and abs(diff["computed_ohm"] - 85.0) <= 1.5

    # Direct stripline monotonicity check: wider trace -> lower impedance
    z_narrow, _ = calc_stripline_z0(3.5, 4.72, 4.72, 4.2, cu_oz=0.5)
    z_wide, _ = calc_stripline_z0(8.0, 4.72, 4.72, 4.2, cu_oz=0.5)
    assert z_narrow > z_wide
    zd_narrow, _ = calc_diff_stripline_zdiff(3.5, 5.0, 4.72, 4.72, 4.2, cu_oz=0.5)
    zd_wide, _ = calc_diff_stripline_zdiff(8.0, 5.0, 4.72, 4.72, 4.2, cu_oz=0.5)
    assert zd_narrow > zd_wide

    # Sanity check direct dataclass invariants
    layer = PhysicalCopperLayer(1, 1, "L1", "SIGNAL", "POSITIVE", 1.0, None, 4.0, None, 4.1)
    assert layer.is_outer and layer.is_routable and not layer.is_plane
    vc = ViaCapability("through_hole", 1, 6, 8.0, 14.0, True, True)
    assert vc.spans_physical(3)
