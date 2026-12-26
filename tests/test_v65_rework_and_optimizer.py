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
import shutil
from pathlib import Path
from typing import Any

from agent_eda_flow.board_orchestrator import run_v65_rework_and_optimization_loop
from agent_eda_flow.candidate_optimizer import (
    compare_distinct_candidates,
    compute_candidate_structural_signature,
    diff_structural_axes,
    explore_distinct_design_candidates,
    optimize_board_candidates,
)
from agent_eda_flow.eprj3_bridge import get_vendor_eprj3_root, run_eprj3_script
from agent_eda_flow.eprj3_parser import load_project_docs, parse_pcb_from_docs
from agent_eda_flow.evidence import digest, project_files
from agent_eda_flow.failure_diagnosis import (
    REWORK_STAGE_PRIORITY,
    REWORK_STAGES,
    TIER_PRIORITY,
    assess_stackup_upgrade_necessity,
    classify_upstream_rework_action,
    diagnose_failure_evidence,
    plan_rework_actions,
)
from agent_eda_flow.local_repair import execute_rework_cycle
from agent_eda_flow.pcb_writer import PcbPatch, PourSpec, TrackSpec, write_pcb_patch
from agent_eda_flow.review_runner import (
    MATURITY_TIERS,
    REVIEW_STATES,
    run_independent_engineering_review,
    run_one_shot_review,
)
from agent_eda_flow.tapeout_signoff import export_golden_fab_bundle


def _split_rec(line: str) -> tuple[dict[str, Any], dict[str, Any], str] | None:
    if "||" not in line:
        return None
    hs, rest = line.split("||", 1)
    tr = "|" if rest.endswith("|") else ""
    bs = rest[:-1] if tr else rest
    return (json.loads(hs), json.loads(bs), tr) if bs.strip() else None


def _fmt_rec(h: dict[str, Any], b: dict[str, Any], tr: str) -> str:
    return json.dumps(h, separators=(",", ":")) + "||" + json.dumps(b, separators=(",", ":")) + tr


def _build_clean_routed_blink(tmp_path: Path, name: str = "blink_routed") -> Path:
    bsrc = tmp_path / f"{name}_src"
    res = run_eprj3_script(
        "build",
        ["--design", str(get_vendor_eprj3_root() / "test/fixtures/blink.json"), "--dir", str(bsrc)],
    )
    assert res["ok"], res
    routed = tmp_path / name
    opt = optimize_board_candidates(bsrc, out_path=routed, stackup_code="JLC-2L-1.6MM", seed=43, max_rounds=0)
    assert opt["verdict"] == "PASS", opt
    return routed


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


def _build_custom_eprj3(
    tmp_path: Path,
    name: str,
    *,
    net_ctrl: str = "CTRL",
    net_led: str = "LED_A",
    omit_nets: set[str] | None = None,
    extra_tracks: list[TrackSpec] | None = None,
    extra_pours: list[PourSpec] | None = None,
) -> Path:
    """Build a genuine, clean routed EasyEDA Pro V4 `.eprj3` 2-layer board with configurable nets & copper."""
    design = json.loads((get_vendor_eprj3_root() / "test/fixtures/blink.json").read_text(encoding="utf-8"))
    design["name"] = name
    rename = {"CTRL": net_ctrl, "LED_A": net_led}
    for part in design["parts"]:
        part["pins"] = {k: rename.get(v, v) for k, v in part["pins"].items()}
        if isinstance(part.get("symbol"), dict):
            part["symbol"]["pins"] = [
                f"{p.split(':', 1)[0]}:{rename.get(p.split(':', 1)[1], p.split(':', 1)[1])}"
                for p in part["symbol"]["pins"]
            ]
    for wire in design["sch"]["wires"]:
        wire["net"] = rename.get(wire["net"], wire["net"])
    for tr in design["pcb"]["tracks"]:
        tr["net"] = rename.get(tr["net"], tr["net"])

    design_file = tmp_path / f"{name}_design.json"
    design_file.write_text(json.dumps(design, indent=2), encoding="utf-8")
    raw_dir = tmp_path / f"{name}_raw"
    res = run_eprj3_script("build", ["--design", str(design_file), "--dir", str(raw_dir)])
    assert res["ok"], res

    out_dir = tmp_path / name
    opt = optimize_board_candidates(raw_dir, out_path=out_dir, stackup_code="JLC-2L-1.6MM", seed=43, max_rounds=0)
    assert opt["verdict"] == "PASS", opt

    if omit_nets:
        omitted = set(omit_nets)
        pf = next(out_dir.rglob("*.epcb2"))
        kept_lines: list[str] = []
        for ln in pf.read_text(encoding="utf-8").splitlines():
            r = _split_rec(ln)
            if r and r[0].get("type") == "LINE" and r[1].get("netName") in omitted:
                continue
            kept_lines.append(ln)
        pf.write_text("\n".join(kept_lines) + "\n", encoding="utf-8")

    if extra_tracks or extra_pours:
        write_pcb_patch(out_dir, PcbPatch(tracks=list(extra_tracks or ()), pours=list(extra_pours or ())))
    return out_dir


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


def test_v65_execute_rework_cycle_resolves_open_rolls_back_regression_and_halts_on_stale(tmp_path):
    clean_board = _build_clean_routed_blink(tmp_path, "blink_clean")
    broken_board = tmp_path / "blink_open"
    shutil.copytree(clean_board, broken_board)
    orig_sha = digest(project_files(broken_board))

    # Pick a signal net on blink and cut a physical open gap
    pcb = parse_pcb_from_docs(load_project_docs(broken_board))
    sig_net = next(t.net for t in pcb.tracks if t.net and t.net.upper() not in {"GND", "VCC", "5V", "3V3"})
    missing_seg = _cut_gap_in_track(broken_board, sig_net)
    broken_sha = digest(project_files(broken_board))
    assert broken_sha != orig_sha

    # 2a. Fail-closed HALT on STALE_ARTIFACT -> 0 writes!
    halt_res = execute_rework_cycle(
        broken_board,
        work_dir=tmp_path / "rework_halt",
        findings=[
            {"code": "STALE_ARTIFACT", "message": "manifest stale"},
            {"code": "UNROUTED_SIGNAL", "net": sig_net},
        ],
    )
    assert halt_res["status"] == "HALTED_NO_AUTO_WRITE"
    assert halt_res["write_calls"] == 0
    assert halt_res["actions_attempted"] == 0
    assert digest(project_files(broken_board)) == broken_sha

    # 2b. Regressing executor (introduces a cross-net short!) -> MUST roll back immediately!
    all_pads = [(c.designator, p) for c in pcb.components.values() for p in c.pads if p.net]
    other_pad = next(p for _r, p in all_pads if p.net != sig_net)
    sig_pad = next(p for _r, p in all_pads if p.net == sig_net)

    def _bad_short_executor(att_dir: Path, _action: dict[str, Any], _ctx: dict[str, Any]) -> dict[str, Any]:
        # Closes sig_net BUT illegally shorts it across other_pad!
        write_pcb_patch(
            att_dir,
            PcbPatch(
                tracks=[
                    TrackSpec(sig_net, missing_seg["layer_id"], missing_seg["x1"], missing_seg["y1"], missing_seg["x2"], missing_seg["y2"], missing_seg["width"]),
                    TrackSpec(sig_net, 1, sig_pad.x, sig_pad.y, other_pad.x, other_pad.y, 12.0),
                ]
            ),
        )
        return {"applied": True}

    rb_res = execute_rework_cycle(
        broken_board,
        work_dir=tmp_path / "rework_rollback",
        findings=[{"code": "UNROUTED_SIGNAL", "net": sig_net}],
        stage_executors={"local_trace_fix": _bad_short_executor},
    )
    assert rb_res["status"] == "ROLLED_BACK"
    assert rb_res["actions_accepted"] == 0
    assert rb_res["actions_rolled_back"] == 1
    assert rb_res["best_path"] == str(broken_board.resolve())
    assert rb_res["rollback_records"][0]["after_hard_gates"]["shorts"] >= 1

    # 2c. Positive closed-loop repair via built-in R3 local_trace_fix handler -> RESOLVED & PASS!
    patch = PcbPatch(
        tracks=[
            TrackSpec(
                net=missing_seg["net"],
                layer_id=missing_seg["layer_id"],
                x1=missing_seg["x1"],
                y1=missing_seg["y1"],
                x2=missing_seg["x2"],
                y2=missing_seg["y2"],
                width=missing_seg["width"],
            )
        ]
    )
    ok_res = execute_rework_cycle(
        broken_board,
        work_dir=tmp_path / "rework_resolve",
        findings=[{"code": "UNROUTED_SIGNAL", "net": sig_net, "patch": patch}],
        context={"source_board_confirmed_open": True, "net_lock_checked": True, "net_is_locked": False},
    )
    assert ok_res["status"] == "RESOLVED", ok_res
    assert ok_res["verdict"] == "PASS"
    assert ok_res["passed"] is True
    assert ok_res["actions_accepted"] == 1
    assert ok_res["actions_rolled_back"] == 0
    assert digest(project_files(broken_board)) == broken_sha  # Source never mutated!


# ===========================================================================
# 3. Fixed-Budget Structurally Distinct Multi-Candidate Exploration
# ===========================================================================


def test_v65_distinct_candidate_explorer_rejects_seed_clones_continues_past_first_pass_and_ranks_lexicographically(tmp_path):
    # Genuine 2-layer EasyEDA Pro V4 board with routed CTRL, LED_A, and GND
    src_board = _build_custom_eprj3(tmp_path, "explore_src", net_ctrl="SIG_A", net_led="SIG_B")
    src_pcb = parse_pcb_from_docs(load_project_docs(src_board))
    pads_a = [p for c in src_pcb.components.values() for p in c.pads if p.net == "SIG_A"]
    pads_b = [p for c in src_pcb.components.values() for p in c.pads if p.net == "SIG_B"]
    assert len(pads_a) == 2 and len(pads_b) == 2

    # Verify structural signature ignores seed-only variations
    sig0 = compute_candidate_structural_signature({"id": "c0", "seed": 1, "placement_mode": "wide_corridor", "layers": 2})
    sig0_clone = compute_candidate_structural_signature({"id": "c0_clone", "seed": 999, "placement_mode": "wide_corridor", "layers": 2})
    sig_other = compute_candidate_structural_signature({"id": "c2", "seed": 1, "placement_mode": "direct_aligned", "layers": 2})
    assert sig0["structural_signature"] == sig0_clone["structural_signature"]
    assert diff_structural_axes(sig0["axes_payload"], sig0_clone["axes_payload"]) == []
    assert diff_structural_axes(sig0["axes_payload"], sig_other["axes_payload"]) == ["placement_or_rotation"]

    def _builder(src: Path, dst: Path, spec: dict[str, Any]) -> dict[str, Any]:
        shutil.copytree(src, dst)
        mode = spec.get("placement_mode")
        if mode == "detoured_first_pass":
            # Feasible PASS, but extra detoured routing on SIG_A (worse detour ratio & inversions)
            p0, p1 = pads_a[0], pads_a[1]
            write_pcb_patch(
                dst,
                PcbPatch(
                    tracks=[
                        TrackSpec("SIG_A", 1, p0.x, p0.y, p0.x, 280.0, 10.0),
                        TrackSpec("SIG_A", 1, p0.x, 280.0, p1.x, 280.0, 10.0),
                        TrackSpec("SIG_A", 1, p1.x, 280.0, p1.x, p1.y, 10.0),
                    ],
                ),
            )
            return {"order_inversions": 4}
        if mode == "shorted_regression":
            # Introduces physical cross-net short SIG_A <-> SIG_B -> MUST ROLLBACK!
            write_pcb_patch(
                dst,
                PcbPatch(
                    tracks=[TrackSpec("SIG_A", 1, pads_a[0].x, pads_a[0].y, pads_b[0].x, pads_b[0].y, 10.0)],
                ),
            )
            return {"order_inversions": 0}
        if mode == "superior_direct":
            # Clean direct routing (0 inversions, shorter tracks, 0 hard errors) -> MUST WIN!
            return {"order_inversions": 0}
        if mode == "unnecessary_6l":
            # Unnecessary 6L stackup upgrade when 2L already passes cleanly -> MUST BE REJECTED!
            return {"order_inversions": 0, "stackup_physics_infeasible": False}
        return {}

    candidates = [
        {"id": "C0_first_pass", "seed": 1, "placement_mode": "detoured_first_pass", "layers": 2},
        {"id": "C0_seed_clone", "seed": 777, "placement_mode": "detoured_first_pass", "layers": 2},  # seed-only clone!
        {"id": "C1_regressed_short", "seed": 2, "placement_mode": "shorted_regression", "layers": 2},
        {"id": "C2_superior_direct", "seed": 3, "placement_mode": "superior_direct", "layers": 2},
        {"id": "C3_unnecessary_6L", "seed": 4, "placement_mode": "unnecessary_6l", "layers": 6, "stackup_code": "JLC06161H-3313"},
        {"id": "C4_over_budget", "seed": 5, "placement_mode": "extra_arch", "layers": 2},
    ]

    res = explore_distinct_design_candidates(
        src_board,
        out_path=tmp_path / "explore_winner",
        candidates=candidates,
        candidate_builder=_builder,
        max_candidates=4,
        time_budget_s=60.0,
        reject_seed_only_duplicates=True,
        continue_after_first_pass=True,
        forbid_unnecessary_layer_upgrade=True,
    )

    assert res["verdict"] == "PASS", res
    assert res["passed"] is True
    # 1. Seed-only clone rejected before evaluation!
    assert res["budget"]["rejected_seed_only_duplicates"] == 1
    assert res["budget"]["evaluated_candidates"] == 4
    # 2. Did NOT stop at first feasible pass (C0_first_pass); continued to find strictly better C2_superior_direct!
    assert res["first_pass_candidate_id"] == "C0_first_pass"
    assert res["continued_past_first_pass"] is True
    assert res["winner_candidate_id"] == "C2_superior_direct"
    assert res["winner_cost_metrics"]["layer_count"] == 2
    assert res["winner_quality_metrics"]["order_inversions_and_crossings"] == 0

    ledger_by_id = {row["candidate_id"]: row for row in res["candidate_ledger"]}
    assert ledger_by_id["C0_seed_clone"]["status"] == "REJECTED_SEED_ONLY_DUPLICATE"
    assert ledger_by_id["C0_seed_clone"]["evaluated"] is False
    assert ledger_by_id["C1_regressed_short"]["rolled_back"] is True
    assert ledger_by_id["C1_regressed_short"]["reason"] == "REGRESSED_HARD_GATES"
    assert ledger_by_id["C2_superior_direct"]["status"] == "ACCEPTED_NEW_WINNER"
    assert ledger_by_id["C3_unnecessary_6L"]["reason"] == "UNNECESSARY_STACKUP_UPGRADE_ON_LOW_COST_BOARD"
    assert ledger_by_id["C4_over_budget"]["status"] == "SKIPPED_BUDGET_EXHAUSTED"
    assert Path(res["out_path"]).is_dir()


# ===========================================================================
# 4. Independent Honest Review Runner (5 States + 4 Tiers + Fault Injection)
# ===========================================================================


def test_v65_independent_review_positive_clean_and_golden_fab_tiers(tmp_path):
    clean_board = _build_clean_routed_blink(tmp_path, "rev_clean")
    clean_sha = digest(project_files(clean_board))

    # 4a. Clean board WITHOUT fab_dir: design_file_pass=PASS, fab_ready=UNMEASURED, prototype_verified=UNMEASURED!
    rep = run_independent_engineering_review(clean_board, expected_board_sha256=clean_sha)
    assert set(rep["stage_verdicts"].keys()) == set(MATURITY_TIERS)
    assert all(v in REVIEW_STATES for v in rep["stage_verdicts"].values())
    assert rep["stage_verdicts"]["design_file_pass"] == "PASS"
    assert rep["stage_verdicts"]["fab_ready"] == "UNMEASURED"
    assert rep["stage_verdicts"]["prototype_verified"] == "UNMEASURED"
    assert rep["stage_verdicts"]["tool_test"] == "UNMEASURED"
    assert rep["checks"]["artifact_freshness"]["state"] == "PASS"
    assert rep["diagnosis"] is None
    assert rep["rework_plan"] is None

    # 4b. Clean board WITH golden fab package (auto-detects Gerber_Bundle.zip inside fab_out):
    #     fab_ready=PASS, prototype_verified STILL UNMEASURED!
    fab_out = tmp_path / "golden_fab"
    export_golden_fab_bundle(clean_board, fab_out)
    rep_fab = run_independent_engineering_review(
        clean_board,
        fab_dir=fab_out,
        expected_board_sha256=clean_sha,
    )
    assert rep_fab["stage_verdicts"]["design_file_pass"] == "PASS"
    assert rep_fab["stage_verdicts"]["fab_ready"] == "PASS", rep_fab["checks"]["artwork_lvs"]
    assert rep_fab["stage_verdicts"]["prototype_verified"] == "UNMEASURED"


def test_v65_independent_review_negative_faults_and_anti_pour_masking(tmp_path):
    # Neg 1: Unrouted signal -> FAIL + local_trace_fix rework routing
    b_unrouted = _build_custom_eprj3(
        tmp_path, "neg_unrouted", net_ctrl="SPI_MOSI", net_led="LED_A", omit_nets={"SPI_MOSI"}
    )
    r_unr = run_independent_engineering_review(b_unrouted)
    assert r_unr["stage_verdicts"]["design_file_pass"] == "FAIL"
    assert r_unr["stage_verdicts"]["fab_ready"] == "FAIL"
    assert r_unr["stage_verdicts"]["prototype_verified"] == "UNMEASURED"
    assert r_unr["checks"]["copper_connectivity"]["state"] == "FAIL"
    assert r_unr["diagnosis"] is not None
    assert r_unr["rework_plan"] is not None
    assert r_unr["rework_plan"]["primary_stage"] == "local_trace_fix"

    # Neg 1b: Anti-pour-masking! Signal net covered ONLY by a copper pour (0 signal tracks) -> STILL FAIL!
    b_pour_masked = _build_custom_eprj3(
        tmp_path,
        "neg_pour_masked",
        net_ctrl="SPI_MOSI",
        net_led="LED_A",
        omit_nets={"SPI_MOSI"},
        extra_pours=[PourSpec(net="SPI_MOSI", layer_id=1, polygon=[(10.0, 10.0), (430.0, 10.0), (430.0, 290.0), (10.0, 290.0)], name="POUR_MASK")],
    )
    r_pm = run_independent_engineering_review(b_pour_masked)
    assert r_pm["stage_verdicts"]["design_file_pass"] == "FAIL"
    assert "SPI_MOSI" in r_pm["checks"]["copper_connectivity"]["detail"]["pour_masked_signal_nets"]
    assert r_pm["rework_plan"]["primary_stage"] == "local_trace_fix"

    # Neg 2: Physical cross-net short -> FAIL + diagnosis + rework_plan
    b_short = _build_custom_eprj3(tmp_path, "neg_short", net_ctrl="SIG_A", net_led="SIG_B")
    sh_pcb = parse_pcb_from_docs(load_project_docs(b_short))
    pa = next(p for c in sh_pcb.components.values() for p in c.pads if p.net == "SIG_A")
    pb = next(p for c in sh_pcb.components.values() for p in c.pads if p.net == "SIG_B")
    write_pcb_patch(b_short, PcbPatch(tracks=[TrackSpec("SIG_A", 1, pa.x, pa.y, pb.x, pb.y, 10.0)]))
    r_sh = run_independent_engineering_review(b_short)
    assert r_sh["stage_verdicts"]["design_file_pass"] == "FAIL"
    assert r_sh["checks"]["copper_connectivity"]["state"] == "FAIL"
    assert any(f["code"] == "SHORT_CIRCUIT" for f in r_sh["findings"])
    assert r_sh["diagnosis"] is not None
    assert r_sh["rework_plan"] is not None
    assert r_sh["rework_plan"]["primary_stage"] == "local_trace_fix"

    # Neg 3: Half-diff pair (`USB_DP` present without `USB_DM`) -> FAIL + circuit_change
    b_half = _build_custom_eprj3(tmp_path, "neg_half_diff", net_ctrl="USB_DP", net_led="LED_A")
    r_hd = run_independent_engineering_review(b_half)
    assert r_hd["stage_verdicts"]["design_file_pass"] == "FAIL"
    assert r_hd["checks"]["half_diff_check"]["state"] == "FAIL"
    assert r_hd["rework_plan"]["primary_stage"] == "circuit_change"

    # Neg 4: Stale SHA-256 hash mismatch on an otherwise clean board -> FAIL + halt_no_auto_write!
    b_clean = _build_custom_eprj3(tmp_path, "neg_stale_base", net_ctrl="SIG_A", net_led="SIG_B")
    r_stale = run_independent_engineering_review(b_clean, expected_board_sha256="0" * 64)
    assert r_stale["stage_verdicts"]["design_file_pass"] == "FAIL"
    assert r_stale["checks"]["artifact_freshness"]["state"] == "FAIL"
    assert r_stale["rework_plan"]["primary_stage"] == "halt_no_auto_write"
    assert r_stale["rework_plan"]["halt_required"] is True
    assert r_stale["rework_plan"]["allow_any_auto_write"] is False

    # Neg 5: Footprint body mismatch -> FAIL + re_place_or_rotate
    r_body = run_independent_engineering_review(
        b_clean,
        reference_body_outlines={"J1": {"width_mm": 12.0, "height_mm": 12.0}},
        actual_body_outlines={"J1": {"width_mm": 7.0, "height_mm": 7.0}},
    )
    assert r_body["stage_verdicts"]["design_file_pass"] == "FAIL"
    assert r_body["checks"]["footprint_body_audit"]["state"] == "FAIL"
    assert r_body["rework_plan"]["primary_stage"] == "re_place_or_rotate"


# ===========================================================================
# 5. Integrated v6.5 Orchestrator Loop (Explore -> Review -> Rework -> Review)
# ===========================================================================


def test_v65_orchestrator_integrated_rework_and_optimization_loop(tmp_path):
    # Source board starts with 1 physical open on SIG_B; exploration picks structurally distinct candidate,
    # independent review catches the unrouted signal, closed-loop rework fixes it, final review PASSes!
    src_board = _build_custom_eprj3(tmp_path, "orch_src", net_ctrl="SIG_A", net_led="SIG_B")
    missing_seg = _cut_gap_in_track(src_board, "SIG_B")

    def _cand_builder(src: Path, dst: Path, spec: dict[str, Any]) -> dict[str, Any]:
        shutil.copytree(src, dst)
        # Keep SIG_B open in exploration so Stage 3 rework resolves it cleanly
        return {"order_inversions": 0 if spec.get("placement_mode") == "aligned" else 5}

    def _local_patch_builder(_att: Path, _action: dict[str, Any]) -> PcbPatch:
        return PcbPatch(
            tracks=[
                TrackSpec(
                    "SIG_B",
                    missing_seg["layer_id"],
                    missing_seg["x1"],
                    missing_seg["y1"],
                    missing_seg["x2"],
                    missing_seg["y2"],
                    missing_seg["width"],
                )
            ]
        )

    out = run_v65_rework_and_optimization_loop(
        src_board,
        tmp_path / "orch_run",
        candidates=[
            {"id": "A_unaligned", "seed": 1, "placement_mode": "unaligned", "layers": 2},
            {"id": "A_clone", "seed": 99, "placement_mode": "unaligned", "layers": 2},
            {"id": "B_aligned", "seed": 2, "placement_mode": "aligned", "layers": 2},
        ],
        candidate_builder=_cand_builder,
        local_patch_builder=_local_patch_builder,
        context={"source_board_confirmed_open": True, "net_lock_checked": True, "net_is_locked": False},
    )

    assert out["pre_review"]["stage_verdicts"]["design_file_pass"] == "FAIL"
    assert out["rework_cycle"] is not None
    assert out["rework_cycle"]["status"] == "RESOLVED", out["rework_cycle"]
    assert out["final_review"]["stage_verdicts"]["design_file_pass"] == "PASS"
    assert out["final_review"]["stage_verdicts"]["prototype_verified"] == "UNMEASURED"
    assert out["ok"] is True
    assert (tmp_path / "orch_run" / "v65_loop_report.json").is_file()


def test_v65_lexicographic_dominance_all_hard_gates_quality_and_cost():
    def _entry(
        *,
        unrouted: int = 0,
        shorts: int = 0,
        half_diff: int = 0,
        p4_body: int = 0,
        layer_role: int = 0,
        detour: float = 1.1,
        loop_mm: float = 2.0,
        layers: int = 4,
        stackup_infeasible: bool = False,
    ) -> dict[str, Any]:
        passed = (unrouted + shorts + half_diff + p4_body + layer_role) == 0
        return {
            "stackup_physics_infeasible": stackup_infeasible,
            "hard_gates": {
                "passed": passed,
                "immutable_violations": 0,
                "unrouted_signals": unrouted,
                "unrouted_total": unrouted,
                "shorts": shorts,
                "half_diff_violations": half_diff,
                "p4_or_body_collisions": p4_body,
                "layer_role_violations": layer_role,
                "other_hard_errors": 0,
                "unmeasured_count": 0,
            },
            "quality_metrics": {
                "timing_failures": 0,
                "order_inversions_and_crossings": 0,
                "p2p_p95_detour_ratio": detour,
                "worst_decoupling_loop_mm": loop_mm,
                "return_path_risk_count": 0,
                "critical_via_count": 2,
                "total_track_length_mil": 400.0,
                "silk_collisions": 0,
                "warnings_total": 0,
            },
            "cost_metrics": {
                "layer_count": layers,
                "stackup_code": f"{layers}L",
                "process_cost_tier": layers,
                "vippo_used": False,
                "small_passive_tier": 0,
            },
        }

    clean_4l = _entry(detour=1.25, loop_mm=2.5, layers=4)
    # Every single hard-gate violation loses & rolls back even with better detour/loop!
    for fault_kw in (
        {"unrouted": 1},
        {"shorts": 1},
        {"half_diff": 1},
        {"p4_body": 1},
        {"layer_role": 1},
    ):
        faulty = _entry(detour=1.0, loop_mm=0.5, layers=4, **fault_kw)
        cmp_res = compare_distinct_candidates(clean_4l, faulty)
        assert cmp_res["better"] is False and cmp_res["rolled_back"] is True

    # Better quality at same 4L wins cleanly
    better_4l = _entry(detour=1.05, loop_mm=1.2, layers=4)
    cmp_q = compare_distinct_candidates(clean_4l, better_4l)
    assert cmp_q["better"] is True and cmp_q["reason"] == "IMPROVED_OBJECTIVE_QUALITY"

    # Unnecessary 6L upgrade over passing 4L is rejected!
    unnecessary_6l = _entry(detour=1.01, loop_mm=0.8, layers=6, stackup_infeasible=False)
    cmp_6l = compare_distinct_candidates(clean_4l, unnecessary_6l, forbid_unnecessary_layer_upgrade=True)
    assert cmp_6l["better"] is False
    assert cmp_6l["reason"] == "UNNECESSARY_STACKUP_UPGRADE_ON_LOW_COST_BOARD"

    # Tied hard gates & quality -> lower-cost 2L beats 4L!
    same_2l = _entry(detour=1.25, loop_mm=2.5, layers=2)
    cmp_cost = compare_distinct_candidates(clean_4l, same_2l)
    assert cmp_cost["better"] is True and cmp_cost["reason"] == "IMPROVED_COST_MANUFACTURABILITY"


def test_v65_rework_replace_or_rotate_and_locked_ref_guard(tmp_path):
    clean_board = _build_clean_routed_blink(tmp_path, "rot_board")
    orig_sha = digest(project_files(clean_board))

    cong_fb = [
        {
            "interface": "CTRL_BUS",
            "bga_ref": "J1",
            "partner_ref": "R1",
            "order_inversions": 6,
            "non_facing_exit_edges": 1,
            "suggested_upstream_action": "rotate_part",
            "action_detail": {"target_ref": "R1", "recommended_angle": 90.0},
        }
    ]

    # Locked R1 -> MUST refuse with LOCKED_REF_FORBIDDEN and 0 writes!
    locked_res = execute_rework_cycle(
        clean_board,
        work_dir=tmp_path / "rot_locked",
        congestion_feedback=cong_fb,
        context={"locked_refs": ["R1"]},
    )
    assert locked_res["write_calls"] == 0
    assert locked_res["action_ledger"][0]["reason"] == "LOCKED_REF_FORBIDDEN"
    assert digest(project_files(clean_board)) == orig_sha

    # Unlocked R1 with verifier reflecting reduced order_inversions after 90-deg rotation -> ACCEPTED!
    def _angle_verifier(board_dir: Path) -> dict[str, Any]:
        pcb = parse_pcb_from_docs(load_project_docs(board_dir))
        ang = round(pcb.components["R1"].angle % 360.0, 1)
        return {
            "hard_gates": {"passed": True},
            "quality_metrics": {"order_inversions_and_crossings": 0 if abs(ang - 90.0) < 1.0 else 6},
            "cost_metrics": {"layer_count": 2},
        }

    ok_rot = execute_rework_cycle(
        clean_board,
        work_dir=tmp_path / "rot_ok",
        congestion_feedback=cong_fb,
        verifier=_angle_verifier,
    )
    assert ok_rot["actions_accepted"] == 1
    assert ok_rot["write_calls"] == 1
    rotated_pcb = parse_pcb_from_docs(load_project_docs(Path(ok_rot["best_path"])))
    assert abs((rotated_pcb.components["R1"].angle % 360.0) - 90.0) < 1.0
    assert digest(project_files(clean_board)) == orig_sha


def test_v65_review_runner_manifest_layer_role_lab_evidence_and_one_shot_compat(tmp_path):
    clean_board = _build_clean_routed_blink(tmp_path, "rev_extra")
    clean_sha = digest(project_files(clean_board))

    # 1. Stale manifest file mismatch -> FAIL + halt_no_auto_write
    bad_manifest = tmp_path / "stale_manifest.json"
    bad_manifest.write_text(json.dumps({"board_sha256": clean_sha, "geometry_sha256": "f" * 64}), encoding="utf-8")
    r_man = run_independent_engineering_review(clean_board, expected_manifest=bad_manifest)
    assert r_man["checks"]["artifact_freshness"]["state"] == "FAIL"
    assert r_man["stage_verdicts"]["design_file_pass"] == "FAIL"
    assert r_man["rework_plan"]["primary_stage"] == "halt_no_auto_write"

    # 2. Layer-role conflict via board_plan declaring Layer 1 as a plane layer -> FAIL + group_ripup_reroute
    bp_file = tmp_path / "bp_plane_conflict.json"
    bp_file.write_text(
        json.dumps(
            {
                "schema": "agent-eda-flow/board-plan/v1",
                "stackup": "JLC-2L-1.6MM",
                "fabrication": {
                    "min_track_mil": 4,
                    "copper_clearance_mil": 4,
                    "edge_clearance_mil": 12,
                    "min_drill_mil": 8,
                    "min_hole_gap_mil": 9,
                    "min_annular_ring_mil": 3,
                },
                "routing_layers": [2],
                "plane_layers": [1],
            }
        ),
        encoding="utf-8",
    )
    r_lr = run_independent_engineering_review(clean_board, board_plan_path=bp_file)
    assert r_lr["checks"]["layer_role_check"]["state"] == "FAIL"
    assert r_lr["stage_verdicts"]["design_file_pass"] == "FAIL"
    assert r_lr["rework_plan"]["primary_stage"] == "group_ripup_reroute"

    # 3. Real hardware lab evidence unlocks prototype_verified ONLY when design_file_pass is not FAIL!
    r_lab_ok = run_independent_engineering_review(
        clean_board,
        expected_board_sha256=clean_sha,
        hardware_lab_evidence={"verified": True, "measurements": [{"rail": "CTRL", "ripple_mv": 12.4}]},
    )
    assert r_lab_ok["stage_verdicts"]["prototype_verified"] == "PASS"

    r_lab_stale = run_independent_engineering_review(
        clean_board,
        expected_board_sha256="0" * 64,
        hardware_lab_evidence={"verified": True, "measurements": [{"rail": "CTRL", "ripple_mv": 12.4}]},
    )
    assert r_lab_stale["stage_verdicts"]["prototype_verified"] == "FAIL"

    # 4. Backward compatibility: run_one_shot_review still works identically!
    one_shot = run_one_shot_review(clean_board, compact=True)
    assert "executive_summary" in one_shot
    assert one_shot["verdict"] in {"PASS", "FAIL", "UNMEASURED"}
