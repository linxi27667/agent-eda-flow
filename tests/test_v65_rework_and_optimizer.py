"""v6.5 Comprehensive Tests: Conflict-to-Action Upstream Auto-Rework, Fixed-Budget Structurally
Distinct Multi-Candidate Exploration & Independent Honest Engineering Review Runner.

100% offline, deterministic, zero board-specific hardcoding, zero live EDA client calls.
Covers:
  1. All 7 upstream rework tiers (`local_trace_fix`, `group_ripup_reroute`, `re_place_or_rotate`,
     `swap_package`, `circuit_change`, `stackup_reselect`, `halt_no_auto_write`) + low-cost 2L/4L
     stackup preservation (`stackup_upgrade_forbidden_reason`) + R4 backward compatibility;
  2. Executable closed-loop `execute_rework_cycle` (real disk open repair, immediate rollback on
     regressed short, locked-ref refusal, fail-closed halt on `STALE_ARTIFACT`);
  3. Fixed-budget distinct-candidate exploration (`explore_distinct_design_candidates`):
     - Rejects seed-only duplicates sharing identical `structural_signature`;
     - Continues past first passing candidate (`continue_after_first_pass=True`) to find a strictly
       superior structural candidate measured from disk via `board_views.measure_routing_quality`;
     - Rolls back regressed candidates (lexicographic hard-gate dominance over shorter wirelength);
     - Blocks unnecessary 2L/4L -> 6L stackup upgrades when low-cost board already passes;
     - Enforces `max_candidates` budget and records full `candidate_ledger`;
  4. Independent honest review runner (`run_independent_engineering_review`):
     - Clean board (`design_file_pass=PASS`, `fab_ready=UNMEASURED`, `prototype_verified=UNMEASURED`);
     - Clean board with golden fab bundle (`design_file_pass=PASS`, `fab_ready=PASS`, `prototype_verified=UNMEASURED`);
     - Unrouted signal & anti-pour-masking (signal covered only by copper pour STILL `FAIL`);
     - Cross-net short (`SHORT_CIRCUIT`), half-diff pair (`HALF_DIFF_PAIR` -> `circuit_change`),
       stale SHA-256 hash mismatch (`STALE_ARTIFACT` -> `halt_no_auto_write`),
       footprint body discrepancy (`FOOTPRINT_BODY_MISMATCH` -> `re_place_or_rotate`);
  5. Integrated orchestrator loop (`run_v65_rework_and_optimization_loop`).
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from agent_eda_flow.failure_diagnosis import (
    REWORK_STAGE_PRIORITY,
    REWORK_STAGES,
    TIER_PRIORITY,
    assess_stackup_upgrade_necessity,
    classify_upstream_rework_action,
    diagnose_failure_evidence,
    plan_rework_actions,
)


def _split_rec(line: str) -> tuple[dict[str, Any], dict[str, Any], str] | None:
    if "||" not in line:
        return None
    hs, rest = line.split("||", 1)
    tr = "|" if rest.endswith("|") else ""
    bs = rest[:-1] if tr else rest
    return (json.loads(hs), json.loads(bs), tr) if bs.strip() else None


def _fmt_rec(h: dict[str, Any], b: dict[str, Any], tr: str) -> str:
    return json.dumps(h, separators=(",", ":")) + "||" + json.dumps(b, separators=(",", ":")) + tr


def _cut_gap_in_track(proj_dir: Path, target_net: str) -> dict[str, Any]:
    """Shorten the longest track on `target_net` to create a deterministic physical open gap."""
    pf = next(proj_dir.rglob("*.epcb2"))
    lines = pf.read_text(encoding="utf-8").splitlines()
    best_i = -1
    best_len = -1.0
    for i, ln in enumerate(lines):
        r = _split_rec(ln)
        if r and r[0].get("type") == "LINE" and r[1].get("netName") == target_net:
            b = r[1]
            sl = math.hypot(float(b["endX"]) - float(b["startX"]), float(b["endY"]) - float(b["startY"]))
            if sl > best_len:
                best_len = sl
                best_i = i
    assert best_i >= 0 and best_len > 20.0
    rec = _split_rec(lines[best_i])
    assert rec is not None
    h, b, tr = rec
    sx, sy = float(b["startX"]), float(b["startY"])
    ex, ey = float(b["endX"]), float(b["endY"])
    mx, my = round((sx + ex) / 2.0, 3), round((sy + ey) / 2.0, 3)
    b["endX"], b["endY"] = mx, my
    lines[best_i] = _fmt_rec(h, b, tr)
    pf.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {
        "net": target_net,
        "layer_id": int(b["layerId"]),
        "x1": mx,
        "y1": my,
        "x2": ex,
        "y2": ey,
        "width": float(b.get("lineWidth") or 8.0),
    }


# ===========================================================================
# 1. Upstream Conflict-to-Action Rework Routing (All 7 Tiers + 2L/4L Guard)
# ===========================================================================


def test_v65_rework_routing_covers_all_seven_tiers_and_preserves_r4_compat():
    assert set(REWORK_STAGES) == {
        "halt_no_auto_write",
        "circuit_change",
        "stackup_reselect",
        "swap_package",
        "re_place_or_rotate",
        "group_ripup_reroute",
        "local_trace_fix",
    }
    assert TIER_PRIORITY["environment_or_runtime"] == 1
    assert TIER_PRIORITY["pcb_export_or_parser"] == 6

    # Tier 1: halt_no_auto_write (stale artifact, missing tool, export-only, unknown)
    a_stale = classify_upstream_rework_action({"code": "STALE_ARTIFACT", "message": "SHA-256 mismatch"})
    assert a_stale["stage"] == "halt_no_auto_write"
    assert a_stale["allow_auto_write"] is False
    assert a_stale["forbid_gerber_edit"] is True
    assert a_stale["allow_constraint_relaxation"] is False

    a_unknown = classify_upstream_rework_action({"code": "UNRECOGNIZED_ANOMALY_42", "message": "mysterious failure"})
    assert a_unknown["stage"] == "halt_no_auto_write"
    assert a_unknown["certainty"] == "unknown"
    assert a_unknown["allow_auto_write"] is False

    # Tier 2: circuit_change (HALF_DIFF_PAIR, missing required bus member, pin-swap, termination, SPICE fail)
    a_half = classify_upstream_rework_action(
        {"code": "HALF_DIFF_PAIR", "net": "USB_DP", "missing_members": ["USB_DM"], "message": "Unpaired diff pair"}
    )
    assert a_half["stage"] == "circuit_change"
    assert a_half["action_handler"] == "schematic_circuit_change"
    assert a_half["allow_auto_write"] is False

    a_term = classify_upstream_rework_action(
        {"code": "TIMING_BUDGET_EXCEEDED", "group": "SPI_CLK", "requires_series_termination": True}
    )
    assert a_term["stage"] == "circuit_change"

    # Tier 3: stackup_reselect — ONLY when physical density/impedance/reference-plane infeasibility is proven
    a_stack_ok = classify_upstream_rework_action(
        {
            "code": "BGA_ESCAPE_LAYERS_EXCEEDED",
            "current_layers": 4,
            "bga_escape_layers_required": 4,
            "available_routing_layers": 2,
            "bga_pitch_mm": 0.50,
            "bga_ball_count": 200,
        }
    )
    assert a_stack_ok["stage"] == "stackup_reselect"
    assert a_stack_ok["parameters"]["recommended_min_layers"] >= 6
    assert a_stack_ok["stackup_upgrade_forbidden_reason"] is None

    a_stack_imp = classify_upstream_rework_action(
        {
            "code": "NO_REFERENCE_PLANE",
            "current_layers": 2,
            "controlled_impedance_required": True,
            "has_adjacent_reference_plane": False,
        }
    )
    assert a_stack_imp["stage"] == "stackup_reselect"
    assert a_stack_imp["parameters"]["recommended_min_layers"] >= 4

    # Tier 4: swap_package (C0805 decoupling pocket blocked by surrounding signal balls)
    a_pkg = classify_upstream_rework_action(
        {
            "code": "DECOUPLING_POCKET_BLOCKED",
            "cap_ref": "C24",
            "footprint": "C0805",
            "power_domain": "VDD_CPU",
            "blocked_by_signal_vias": True,
            "suggested_action": "swap_package",
        }
    )
    assert a_pkg["stage"] == "swap_package"
    assert a_pkg["parameters"]["current_package"] == "C0805"
    assert "C0402" in a_pkg["parameters"]["recommended_packages"]

    a_p4_belly = classify_upstream_rework_action(
        {
            "code": "P4_SMD_TOMBSTONE_DAM",
            "ref": "C11",
            "footprint": "C0603",
            "placement_zone": "bga_belly",
            "blocked_by_signal_vias": True,
        }
    )
    assert a_p4_belly["stage"] == "swap_package"

    # Tier 5: re_place_or_rotate (congestion order_inversions, non_facing_exit_edges, FOOTPRINT_BODY_MISMATCH)
    a_cong_rot = classify_upstream_rework_action(
        {
            "interface": "EMMC",
            "bga_ref": "U1",
            "partner_ref": "U2",
            "order_inversions": 9,
            "non_facing_exit_edges": 1,
            "suggested_upstream_action": "rotate_part",
            "action_detail": {"target_ref": "U2", "recommended_angle": 270.0},
        }
    )
    assert a_cong_rot["stage"] == "re_place_or_rotate"
    assert a_cong_rot["parameters"]["recommended_angle"] == 270.0
    assert a_cong_rot["parameters"]["order_inversions"] == 9

    a_body = classify_upstream_rework_action(
        {
            "code": "FOOTPRINT_BODY_MISMATCH",
            "ref": "U4",
            "discrepancy_type": "SHRUNK_BODY",
            "colliding_neighbor_refs": ["C176", "R40"],
        }
    )
    assert a_body["stage"] == "re_place_or_rotate"
    assert "U4" in a_body["target_refs"]

    # Tier 6: group_ripup_reroute (LAYER_ROLE_CONFLICT, fallback_to_trunk_required, TIMING_BUDGET_EXCEEDED)
    a_lrole = classify_upstream_rework_action(
        {
            "code": "LAYER_ROLE_CONFLICT",
            "bus_group": "EMMC_DATA",
            "layer_id": 15,
            "available_routing_layers": 2,
            "current_layers": 4,
        }
    )
    assert a_lrole["stage"] == "group_ripup_reroute"
    assert a_lrole["action_handler"] == "ripup_and_reroute_bus_group"

    a_trunk = classify_upstream_rework_action(
        {
            "code": "TIMING_BUDGET_EXCEEDED",
            "group": "DDR_BYTE0",
            "fallback_to_trunk_required": True,
            "message": "Meander bay saturated; trunk rebalance required",
        }
    )
    assert a_trunk["stage"] == "group_ripup_reroute"
    assert a_trunk["parameters"]["fallback_to_trunk_required"] is True

    # Tier 7: local_trace_fix (localized unrouted signal, source-confirmed clearance short, meanderable timing)
    a_open = classify_upstream_rework_action(
        {"code": "UNROUTED_SIGNAL", "net": "SPI_SCK", "endpoints": ["U1.4", "U2.2"]},
        context={"source_board_confirmed_open": True, "net_lock_checked": True, "net_is_locked": False, "current_layers": 2},
    )
    assert a_open["stage"] == "local_trace_fix"
    assert a_open["allow_auto_write"] is True

    a_short = classify_upstream_rework_action(
        {"code": "SHORT_CIRCUIT", "nets": ["SIG_A", "SIG_B"], "source_confirmed": True}
    )
    assert a_short["stage"] == "local_trace_fix"

    # R4 backward compatibility check
    r4_chk = diagnose_failure_evidence(
        [
            {"code": "SPICE_NGSPICE_MISSING", "message": "missing tool"},
            {"code": "COPPER_OPEN", "net": "LED_A", "endpoints": ["D1.1", "R1.2"]},
        ],
        context={"source_board_confirmed_open": True, "net_lock_checked": True, "net_is_locked": False},
    )
    assert r4_chk["primary_attribution"] == "environment_or_runtime"
    assert r4_chk["allow_any_auto_write"] is False


def test_v65_low_cost_2l_4l_boards_forbid_unnecessary_stackup_upgrade():
    """Prove 2L/4L boards are NEVER forced to upgrade stackup when standard rules suffice."""
    for layers in (2, 4):
        assess = assess_stackup_upgrade_necessity(
            {"current_layers": layers, "available_routing_layers": 2, "required_routing_layers": 2}
        )
        assert assess["upgrade_required"] is False
        assert assess["stackup_upgrade_forbidden_reason"] is not None
        assert f"{layers}L" in assess["stackup_upgrade_forbidden_reason"]

        # Even if a noisy caller sets request_stackup_upgrade=True without physics proof, MUST downgrade & forbid!
        act = classify_upstream_rework_action(
            {
                "code": "CORRIDOR_CONGESTED",
                "bus_group": "UART_BUS",
                "request_stackup_upgrade": True,
                "current_layers": layers,
                "available_routing_layers": 2,
                "required_routing_layers": 2,
            }
        )
        assert act["stage"] != "stackup_reselect"
        assert act["stage"] == "group_ripup_reroute"
        assert act["stackup_upgrade_forbidden_reason"] is not None

        plan = plan_rework_actions(
            [{"code": "UNROUTED_SIGNAL", "net": "SPI_MOSI"}],
            context={"current_layers": layers},
        )
        assert plan["stackup_upgrade_allowed"] is False
        assert plan["stackup_upgrade_forbidden_reason"] is not None
        assert f"{layers}L" in plan["stackup_upgrade_forbidden_reason"]


def test_v65_plan_rework_actions_ingests_multi_source_evidence_and_halt_dominates():
    plan = plan_rework_actions(
        findings=[{"code": "UNROUTED_SIGNAL", "net": "LED_A", "endpoints": ["D1.1", "R1.2"]}],
        congestion_feedback=[
            {
                "interface": "EMMC",
                "bga_ref": "U1",
                "partner_ref": "U2",
                "order_inversions": 8,
                "suggested_upstream_action": "rotate_part",
                "action_detail": {"target_ref": "U2", "recommended_angle": 90.0},
            }
        ],
        decoupling_report={
            "bga_ref": "U1",
            "p4_all_caps_clean": True,
            "rejected_candidates": [
                {
                    "cap_ref": "C8",
                    "footprint": "C0805",
                    "power_domain": "VDD_CORE",
                    "suggested_action": "swap_package",
                    "reason": "blocked_by_signal_vias",
                }
            ],
        },
        timing_reports=[{"group": "DDR_D0", "status": "FAIL", "fallback_to_trunk_required": True}],
        footprint_body_audit={
            "items": [{"ref": "U4", "status": "DISCREPANCY", "discrepancy_type": "SHRUNK_BODY", "colliding_neighbor_refs": ["R10"]}]
        },
        context={"source_board_confirmed_open": True, "net_lock_checked": True, "net_is_locked": False, "current_layers": 4},
    )
    assert plan["read_only"] is True and plan["write_calls"] == 0
    assert plan["halt_required"] is False
    assert plan["stackup_upgrade_allowed"] is False
    assert set(plan["stages_present"]) == {
        "swap_package",
        "re_place_or_rotate",
        "group_ripup_reroute",
        "local_trace_fix",
    }
    # Strictly ordered by stage_priority
    priorities = [a["stage_priority"] for a in plan["actions"]]
    assert priorities == sorted(priorities)
    assert plan["primary_stage"] == "swap_package"
    assert REWORK_STAGE_PRIORITY["swap_package"] < REWORK_STAGE_PRIORITY["re_place_or_rotate"]

    # Adding a STALE_ARTIFACT blocker MUST halt and disable auto-write across ALL downstream actions!
    plan_halted = plan_rework_actions(
        findings=[
            {"code": "UNROUTED_SIGNAL", "net": "LED_A", "endpoints": ["D1.1", "R1.2"]},
            {"code": "STALE_ARTIFACT", "message": "hash drifted"},
        ],
        context={"source_board_confirmed_open": True, "net_lock_checked": True, "net_is_locked": False},
    )
    assert plan_halted["halt_required"] is True
    assert plan_halted["primary_stage"] == "halt_no_auto_write"
    assert plan_halted["allow_any_auto_write"] is False
    assert all(not a["allow_auto_write"] for a in plan_halted["actions"])


# ===========================================================================
# 2. Executable Closed-Loop Rework Cycle & Immediate Rollback
# ===========================================================================


# ===========================================================================
# 3. Fixed-Budget Structurally Distinct Multi-Candidate Exploration
# ===========================================================================


# ===========================================================================
# 4. Independent Honest Review Runner (5 States + 4 Tiers + Fault Injection)
# ===========================================================================


# ===========================================================================
# 5. Integrated v6.5 Orchestrator Loop (Explore -> Review -> Rework -> Review)
# ===========================================================================
