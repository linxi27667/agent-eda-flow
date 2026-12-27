"""R3 Regression Suite: Guarded Local Trace Repair & Cross-Round Issue Ledger (`issues.jsonl`).

Covers every R3 acceptance criterion:
  1. Continuous issue ledger lifecycle (`OPEN -> PENDING_RETEST (not run / truncated / rule change)
     -> CLOSED (verified comparable PASS) -> REOPENED (recurred)`) persisted in `issues.jsonl`;
  2. Two distinct opens on the SAME net receive distinct stable issue IDs (no collision), and
     issue IDs are invariant to `run_id`, timestamps, and message text;
  3. Four refusal evidence cases (unauthorized patch with 0 `write_pcb_patch` calls, interrupted
     write, readback introducing a new cross-net short, concurrent external source drift) —
     preserving untouched original file SHA, unchanged best-version pointer, and open issues;
  4. Failure memory skipping identical ineffective action on unchanged state and re-evaluating
     once input changes;
  5. End-to-end real local open-circuit repair on routed `blink` + independent replay proving
     ONLY the declared segment changed and the issue transitions `OPEN -> CLOSED -> PASS`.
"""

from __future__ import annotations

import json
import math
import shutil
from pathlib import Path
from typing import Any

from agent_eda_flow import local_repair
from agent_eda_flow.candidate_optimizer import (
    VERIFICATION_PLAN_SCHEMA,
    optimize_board_candidates,
)
from agent_eda_flow.eprj3_bridge import get_vendor_eprj3_root, run_eprj3_script
from agent_eda_flow.eprj3_parser import load_project_docs, parse_pcb_from_docs
from agent_eda_flow.evidence import digest, project_files
from agent_eda_flow.local_repair import (
    STATE_CLOSED,
    STATE_OPEN,
    STATE_PENDING_RETEST,
    STATE_REOPENED,
    IssueLedger,
    apply_guarded_local_repair,
    compute_object_level_diff,
    make_stable_issue_id,
    run_local_repair_loop,
)
from agent_eda_flow.pcb_writer import PcbPatch, PlacementUpdate, PourSpec, TrackSpec, ViaSpec


def _split_rec(line: str) -> tuple[dict[str, Any], dict[str, Any], str] | None:
    if "||" not in line:
        return None
    hs, rest = line.split("||", 1)
    tr = "|" if rest.endswith("|") else ""
    bs = rest[:-1] if tr else rest
    return (json.loads(hs), json.loads(bs), tr) if bs.strip() else None


def _fmt_rec(h: dict[str, Any], b: dict[str, Any], tr: str) -> str:
    return json.dumps(h, separators=(",", ":")) + "||" + json.dumps(b, separators=(",", ":")) + tr


def _build_clean_routed_blink(tmp_path: Path) -> Path:
    bsrc = tmp_path / "blink_src"
    assert run_eprj3_script("build", ["--design", str(get_vendor_eprj3_root() / "test/fixtures/blink.json"), "--dir", str(bsrc)])["ok"]
    routed = tmp_path / "blink_routed"
    opt = optimize_board_candidates(bsrc, out_path=routed, stackup_code="JLC-2L-1.6MM", seed=43, max_rounds=0)
    assert opt["verdict"] == "PASS"
    return routed


def _cut_gap_in_track(proj_dir: Path, target_net: str) -> dict[str, Any]:
    """Shorten the longest track on `target_net` to create a clean local open gap; returns the missing segment."""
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
    assert best_i >= 0 and best_len > 30.0
    rec = _split_rec(lines[best_i])
    assert rec is not None
    h, b, tr = rec
    old_ex, old_ey = float(b["endX"]), float(b["endY"])
    sx, sy = float(b["startX"]), float(b["startY"])
    mx = round((sx + old_ex) / 2.0, 3)
    my = round((sy + old_ey) / 2.0, 3)
    b["endX"], b["endY"] = mx, my
    lines[best_i] = _fmt_rec(h, b, tr)
    pf.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {
        "net": target_net,
        "layer_id": int(b["layerId"]),
        "x1": mx,
        "y1": my,
        "x2": old_ex,
        "y2": old_ey,
        "width": float(b["width"]),
    }


def test_r3_issue_ledger_lifecycle_and_two_opens_same_net(tmp_path):
    ledger_p = tmp_path / "issues.jsonl"
    ledger = IssueLedger(ledger_p, verifier_version="v-test-1")

    # Stable ID ignores run_id/timestamp/message and separates TWO distinct opens on the SAME net!
    id_a1 = make_stable_issue_id(rule_id="COPPER_OPEN", module="led", net="LED_A", endpoints=["D1.1", "R1.2"], location_key="seg_a")
    id_a2 = make_stable_issue_id(rule_id="COPPER_OPEN", module="led", net="LED_A", endpoints=["D1.1", "R1.2"], location_key="seg_a")
    id_b = make_stable_issue_id(rule_id="COPPER_OPEN", module="led", net="LED_A", endpoints=["R1.2", "U1.3"], location_key="seg_b")
    assert id_a1 == id_a2
    assert id_a1 != id_b  # second open on the SAME net never collides!

    issue_a = {"issue_id": id_a1, "rule_id": "COPPER_OPEN", "module": "led", "net": "LED_A", "endpoints": ["D1.1", "R1.2"], "location_key": "seg_a"}
    issue_b = {"issue_id": id_b, "rule_id": "COPPER_OPEN", "module": "led", "net": "LED_A", "endpoints": ["R1.2", "U1.3"], "location_key": "seg_b"}

    # Round 1: Both opens detected -> OPEN
    ledger.observe_round(run_id="r1", parent_revision="rev1", observed_issues=[issue_a, issue_b], verified_rules={"COPPER_OPEN"}, verified_nets={"LED_A"})
    assert ledger.issues[id_a1]["state"] == STATE_OPEN
    assert ledger.issues[id_b]["state"] == STATE_OPEN

    # Round 2: Check NOT run / skipped (rule missing from verified_rules) -> MUST become PENDING_RETEST, NEVER CLOSED!
    ledger.observe_round(run_id="r2_skip", parent_revision="rev2", observed_issues=[], verified_rules=set(), verified_nets={"LED_A"})
    assert ledger.issues[id_a1]["state"] == STATE_PENDING_RETEST
    assert ledger.issues[id_b]["state"] == STATE_PENDING_RETEST

    # Round 2b: Truncated report or rule version changed -> STILL PENDING_RETEST!
    ledger.observe_round(run_id="r2_trunc", parent_revision="rev2b", observed_issues=[], verified_rules={"COPPER_OPEN"}, verified_nets={"LED_A"}, truncated=True)
    assert ledger.issues[id_a1]["state"] == STATE_PENDING_RETEST
    ledger.observe_round(run_id="r2_ver", parent_revision="rev2c", observed_issues=[], verified_rules={"COPPER_OPEN"}, verified_nets={"LED_A"}, rule_version="v-test-2")
    assert ledger.issues[id_a1]["state"] == STATE_PENDING_RETEST

    # Round 3: Comparable full check passes for issue_a while issue_b still fails -> issue_a CLOSED, issue_b OPEN!
    ledger.observe_round(run_id="r3_pass_a", parent_revision="rev3", observed_issues=[issue_b], verified_rules={"COPPER_OPEN"}, verified_nets={"LED_A"})
    assert ledger.issues[id_a1]["state"] == STATE_CLOSED
    assert ledger.issues[id_b]["state"] == STATE_OPEN

    # Round 4: issue_a recurs -> MUST transition to REOPENED!
    ledger.observe_round(run_id="r4_recur", parent_revision="rev4", observed_issues=[issue_a, issue_b], verified_rules={"COPPER_OPEN"}, verified_nets={"LED_A"})
    assert ledger.issues[id_a1]["state"] == STATE_REOPENED

    # Persistence check: reload from issues.jsonl produces identical state
    reloaded = IssueLedger(ledger_p, verifier_version="v-test-1")
    assert reloaded.issues[id_a1]["state"] == STATE_REOPENED
    assert reloaded.issues[id_b]["state"] == STATE_OPEN
    assert len(ledger_p.read_text(encoding="utf-8").splitlines()) >= 10


def test_r3_four_refusal_cases_and_failure_memory(tmp_path, monkeypatch):
    clean = _build_clean_routed_blink(tmp_path)
    broken = tmp_path / "blink_broken"
    shutil.copytree(clean, broken)
    gap = _cut_gap_in_track(broken, "LED_A")
    orig_sha = digest(project_files(broken))
    base_pcb = parse_pcb_from_docs(load_project_docs(clean))

    vplan = {
        "schema": VERIFICATION_PLAN_SCHEMA,
        "source": "R3 refusal tests",
        "immutable": {"locked_nets": ["GND"], "locked_refs": ["R1"], "preserve_outline": True},
    }
    ledger = IssueLedger(tmp_path / "refusal_issues.jsonl")
    issue_id = make_stable_issue_id(rule_id="COPPER_OPEN", net="LED_A", endpoints=["D1.1", "R1.2"])

    # Spy on write_pcb_patch to prove pre-write guard refusals invoke write_pcb_patch ZERO times!
    real_write = local_repair.write_pcb_patch
    write_counter = {"calls": 0}

    def _counting_write(*args: Any, **kwargs: Any) -> Any:
        write_counter["calls"] += 1
        return real_write(*args, **kwargs)

    monkeypatch.setattr(local_repair, "write_pcb_patch", _counting_write)

    # Refusal 1: Unauthorized patches (bulk clear, locked net pour, placement outside whitelist, out-of-bounds)
    bad_patches = [
        PcbPatch(clear_existing_tracks=True, tracks=[TrackSpec(gap["net"], gap["layer_id"], gap["x1"], gap["y1"], gap["x2"], gap["y2"], gap["width"])]),
        PcbPatch(pours=[PourSpec("GND", 1, [(10, 10), (50, 10), (50, 50)], "BAD")]),
        PcbPatch(placements={"R1": PlacementUpdate(100, 100)}, tracks=[TrackSpec(gap["net"], gap["layer_id"], gap["x1"], gap["y1"], gap["x2"], gap["y2"], gap["width"])]),
        PcbPatch(vias=[ViaSpec("LED_A", gap["x1"], gap["y1"])], tracks=[TrackSpec(gap["net"], gap["layer_id"], gap["x1"], gap["y1"], gap["x2"], gap["y2"], gap["width"])]),
        PcbPatch(tracks=[TrackSpec("VCC5V", gap["layer_id"], gap["x1"], gap["y1"], gap["x2"], gap["y2"], gap["width"])]),  # disallowed net
        PcbPatch(tracks=[TrackSpec(gap["net"], gap["layer_id"], -500.0, -500.0, 5000.0, 5000.0, gap["width"])]),  # out of bounds
    ]
    for idx, bp in enumerate(bad_patches):
        res = apply_guarded_local_repair(
            broken,
            bp,
            work_dir=tmp_path / f"ref1_{idx}",
            baseline_pcb=base_pcb,
            vplan=vplan,
            allowed_nets={"LED_A"},
            local_bounds_mil=(0.0, 0.0, 1200.0, 1200.0),
            strict_trace_only=True,
            ledger=ledger,
            issue_id=issue_id,
            run_id=f"ref1_{idx}",
        )
        assert res["accepted"] is False and res["reason"] == "GUARD_REJECTED"
        assert res["write_called"] is False
    assert write_counter["calls"] == 0  # STRICT ZERO write calls on all unauthorized patches!
    assert digest(project_files(broken)) == orig_sha

    # Refusal 2: Interrupted write -> rollback/discard failed attempt, best_path stays original, source untouched
    valid_patch = PcbPatch(tracks=[TrackSpec(gap["net"], gap["layer_id"], gap["x1"], gap["y1"], gap["x2"], gap["y2"], gap["width"])])
    r_int = apply_guarded_local_repair(
        broken,
        valid_patch,
        work_dir=tmp_path / "ref2_interrupt",
        baseline_pcb=base_pcb,
        vplan=vplan,
        allowed_nets={"LED_A"},
        strict_trace_only=True,
        simulate_write_error_hook=lambda _d: (_ for _ in ()).throw(OSError("simulated disk full mid-write")),
    )
    assert r_int["accepted"] is False and r_int["reason"].startswith("WRITE_INTERRUPTED")
    assert r_int["best_path"] == str(broken.resolve())
    assert digest(project_files(broken)) == orig_sha

    # Refusal 3: Readback introduces a new cross-net short (`COPPER_SHORT`) -> rejected & recorded in failure memory!
    # Bridge a Layer-1 LED_A pad directly to a Layer-1 pad on another net so physical copper islands short!
    led_pad = next(p for c in base_pcb.components.values() for p in c.pads if p.net == "LED_A")
    other_pad = next(
        p
        for c in base_pcb.components.values()
        for p in c.pads
        if p.net and p.net != "LED_A" and (p.layer_id == led_pad.layer_id or p.layer_id == 12 or led_pad.layer_id == 12)
    )
    bridge_layer = led_pad.layer_id if led_pad.layer_id in {1, 2} else (other_pad.layer_id if other_pad.layer_id in {1, 2} else 1)
    short_patch = PcbPatch(
        tracks=[
            TrackSpec(gap["net"], gap["layer_id"], gap["x1"], gap["y1"], gap["x2"], gap["y2"], gap["width"]),
            TrackSpec(gap["net"], bridge_layer, led_pad.x, led_pad.y, other_pad.x, other_pad.y, gap["width"]),
        ]
    )
    r_short = apply_guarded_local_repair(
        broken,
        short_patch,
        work_dir=tmp_path / "ref3_short",
        baseline_pcb=base_pcb,
        vplan=vplan,
        allowed_nets={"LED_A"},
        strict_trace_only=True,
        ledger=ledger,
        issue_id=issue_id,
        run_id="ref3_short",
    )
    assert r_short["accepted"] is False and r_short["reason"] == "INTRODUCED_COPPER_SHORT"
    assert r_short["best_path"] == str(broken.resolve())
    assert digest(project_files(broken)) == orig_sha

    # Failure memory check: retrying the EXACT same failing short_patch on unchanged input is immediately skipped!
    calls_before_mem = write_counter["calls"]
    r_mem = apply_guarded_local_repair(
        broken,
        short_patch,
        work_dir=tmp_path / "ref3_short_retry",
        baseline_pcb=base_pcb,
        vplan=vplan,
        allowed_nets={"LED_A"},
        strict_trace_only=True,
        ledger=ledger,
        issue_id=issue_id,
        run_id="ref3_short_retry",
    )
    assert r_mem["accepted"] is False and r_mem["reason"] == "FAILURE_MEMORY_SKIPPED"
    assert write_counter["calls"] == calls_before_mem  # ZERO extra writes!

    # Refusal 4: Concurrent external source modification during repair -> CONCURRENT_SOURCE_DRIFT, not promoted!
    broken_drift = tmp_path / "blink_broken_drift"
    shutil.copytree(broken, broken_drift)
    r_drift = apply_guarded_local_repair(
        broken_drift,
        valid_patch,
        work_dir=tmp_path / "ref4_drift",
        baseline_pcb=base_pcb,
        vplan=vplan,
        allowed_nets={"LED_A"},
        strict_trace_only=True,
        simulate_drift_hook=lambda p: (p / "concurrent_edit.evar").write_text('{"dnp":["R1"]}', encoding="utf-8"),
    )
    assert r_drift["accepted"] is False and r_drift["reason"] == "CONCURRENT_SOURCE_DRIFT"
    assert r_drift["promoted"] is False


def test_r3_end_to_end_real_local_open_repair_and_replay(tmp_path):
    clean = _build_clean_routed_blink(tmp_path)
    broken = tmp_path / "blink_broken_e2e"
    shutil.copytree(clean, broken)
    gap = _cut_gap_in_track(broken, "LED_A")
    orig_broken_sha = digest(project_files(broken))
    base_pcb = parse_pcb_from_docs(load_project_docs(clean))

    # Local bounds tightly enclosing the missing segment
    pad_margin = 5.0
    bounds = (
        min(gap["x1"], gap["x2"]) - pad_margin,
        min(gap["y1"], gap["y2"]) - pad_margin,
        max(gap["x1"], gap["x2"]) + pad_margin,
        max(gap["y1"], gap["y2"]) + pad_margin,
    )
    repair_patch = PcbPatch(
        tracks=[TrackSpec(gap["net"], gap["layer_id"], gap["x1"], gap["y1"], gap["x2"], gap["y2"], gap["width"])]
    )
    vplan = {
        "schema": VERIFICATION_PLAN_SCHEMA,
        "source": "R3 real local repair e2e",
        "immutable": {"locked_nets": ["GND"], "preserve_outline": True},
    }

    # First run loop with an ineffective patch (still fails) -> proves rollback/no-fix never claims PASS!
    noop_patch = PcbPatch(tracks=[TrackSpec(gap["net"], gap["layer_id"], gap["x1"], gap["y1"], gap["x1"] + 2.0, gap["y1"], gap["width"])])
    loop_fail = run_local_repair_loop(
        broken,
        [("too_short_1", noop_patch), ("too_short_2", noop_patch)],
        work_dir=tmp_path / "loop_fail",
        baseline_pcb=base_pcb,
        vplan=vplan,
        allowed_nets={"LED_A"},
        local_bounds_mil=bounds,
        max_rounds=3,
        stall_rounds=2,
    )
    assert loop_fail["verdict"] == "FAIL" and loop_fail["passed"] is False and loop_fail["repaired"] is False
    assert loop_fail["stop_reason"] == "STALL_ROUNDS_REACHED"
    assert len(loop_fail["unresolved_issues"]) >= 1
    assert digest(project_files(broken)) == orig_broken_sha  # original untouched!

    # Now run real local repair loop with valid bridging patch -> closes gap, object diff exact, ledger CLOSED, replay PASS!
    loop_ok = run_local_repair_loop(
        broken,
        [("bridge_gap", repair_patch)],
        work_dir=tmp_path / "loop_ok",
        baseline_pcb=base_pcb,
        vplan=vplan,
        allowed_nets={"LED_A"},
        local_bounds_mil=bounds,
        max_rounds=3,
        stall_rounds=2,
    )
    assert loop_ok["verdict"] == "PASS" and loop_ok["passed"] is True and loop_ok["repaired"] is True
    assert loop_ok["stop_reason"] == "ALL_ISSUES_RESOLVED"
    assert loop_ok["unresolved_issues"] == []
    assert digest(project_files(broken)) == orig_broken_sha  # original STILL untouched!

    # Independent object-level diff between broken and promoted best copy confirms ONLY 1 declared segment added!
    repaired_pcb = parse_pcb_from_docs(load_project_docs(Path(loop_ok["best_path"])))
    broken_pcb = parse_pcb_from_docs(load_project_docs(broken))
    diff = compute_object_level_diff(broken_pcb, repaired_pcb)
    assert diff["only_tracks_added"] is True
    assert len(diff["tracks_added"]) == 1
    assert diff["tracks_added"][0][0] == "LED_A"
    assert diff["tracks_added"][0][1] == gap["layer_id"]

    # Check issues.jsonl recorded OPEN -> CLOSED transition
    ledger_final = IssueLedger(Path(loop_ok["ledger_path"]))
    assert len(ledger_final.issues) == 1
    assert next(iter(ledger_final.issues.values()))["state"] == STATE_CLOSED


def test_r3_b1_exact_polygon_keepout_cutout_nonrect_outline_and_ref_plane():
    """R3-B1 regression: track whose endpoints & midpoint are ALL outside keepout/cutout/notch MUST be rejected."""
    from agent_eda_flow.candidate_optimizer import guard_local_patch
    from agent_eda_flow.eprj3_parser import ParsedPcb, PcbPour, PcbRegion

    # L-shaped board outline: 0..200 x 0..100 with a concave notch removed at [100..200] x [60..100]
    l_outline = [(0.0, 0.0), (200.0, 0.0), (200.0, 60.0), (100.0, 60.0), (100.0, 100.0), (0.0, 100.0)]
    keepout = PcbRegion(
        region_id="KO1",
        layer_id=1,
        prohibit_types=["TRACK"],
        bbox=(20.0, 40.0, 40.0, 60.0),
        polygon=[(20.0, 40.0), (40.0, 40.0), (40.0, 60.0), (20.0, 60.0)],
        name="CRYSTAL_KO",
    )
    # 4-layer PCB with split inner GND plane on layer 15: left half [0..60] and right half [110..200] (gap at 60..110!)
    pours = [
        PcbPour("P1", "GND", 15, "L2_GND_LEFT", (0.0, 0.0, 60.0, 100.0), [(0.0, 0.0), (60.0, 0.0), (60.0, 100.0), (0.0, 100.0)]),
        PcbPour("P2", "GND", 15, "L2_GND_RIGHT", (110.0, 0.0, 200.0, 100.0), [(110.0, 0.0), (200.0, 0.0), (200.0, 100.0), (110.0, 100.0)]),
    ]
    pcb = ParsedPcb(
        title="R3B1",
        uuid="pcb-r3-b1",
        board_bbox=(0.0, 0.0, 200.0, 100.0),
        board_outline=l_outline,
        cutouts=[(80.0, 30.0, 100.0, 70.0)],
        layers={1: {"name": "Top"}, 2: {"name": "Bottom"}, 15: {"name": "Inner1"}, 16: {"name": "Inner2"}},
        nets={"SIG", "GND"},
        components={},
        tracks=[],
        vias=[],
        regions=[keepout],
        pours=pours,
        poured_count=2,
        silk_texts=[],
    )

    # 1. Exact Codex counterexample: (0,50)->(150,50) passes through BOTH keepout [20..40]x[40..60] AND cutout [80..100]x[30..70]
    g_ko_cut = guard_local_patch(
        PcbPatch(tracks=[TrackSpec("SIG", 1, 5.0, 50.0, 150.0, 50.0, 8.0)]),
        baseline_pcb=pcb,
        strict_trace_only=True,
    )
    assert not g_ko_cut["allowed"]
    codes = {v["code"] for v in g_ko_cut["violations"]}
    assert "PATCH_KEEPOUT_VIOLATION" in codes
    assert "PATCH_BOARD_CUTOUT_VIOLATION" in codes
    assert "PATCH_REFERENCE_PLANE_VIOLATION" in codes

    # 2. Concave L-outline notch crossing: endpoints (80,80) and (150,50) are inside L, but segment crosses notch [100..200]x[60..100]!
    g_notch = guard_local_patch(
        PcbPatch(tracks=[TrackSpec("SIG", 1, 80.0, 85.0, 150.0, 55.0, 8.0)]),
        baseline_pcb=pcb,
        strict_trace_only=True,
    )
    assert not g_notch["allowed"]
    assert any(v["code"] == "PATCH_OUTSIDE_BOARD_OUTLINE" for v in g_notch["violations"])

    # 3. Clean short segment strictly inside board, clear of keepout/cutout, fully over L2_GND_LEFT -> ALLOWED!
    g_clean = guard_local_patch(
        PcbPatch(tracks=[TrackSpec("SIG", 1, 10.0, 10.0, 50.0, 10.0, 8.0)]),
        baseline_pcb=pcb,
        strict_trace_only=True,
    )
    assert g_clean["allowed"], g_clean


def test_r3_b2_b3_three_island_partial_repair_disappeared_object_and_expected_uuid_sha(tmp_path, monkeypatch):
    """R3-B2/B3 regression:
    1. 3 islands -> partial repair leaving 2 islands MUST NOT falsely close the still-open island;
    2. Disappeared endpoint MUST transition to PENDING_RETEST (never CLOSED);
    3. External expected_pcb_uuid / expected_files_sha mismatch MUST refuse with 0 write_pcb_patch calls.
    """
    from agent_eda_flow.local_repair import _extract_copper_open_issues

    ledger = IssueLedger(tmp_path / "r3_b2_issues.jsonl", verifier_version="v-r3-b2")
    m_3_islands = {
        "copper_open_details": [
            {"net": "SIG_BUS", "endpoint_groups": [["C1.1"], ["R1.1"], ["U1.1"]], "x_mil": 100.0, "y_mil": 100.0}
        ]
    }
    iss_r0 = _extract_copper_open_issues(m_3_islands, parent_revision="rev0")
    assert len(iss_r0) == 2
    r0 = ledger.observe_round(
        run_id="r0",
        parent_revision="rev0",
        observed_issues=iss_r0,
        verified_rules={"COPPER_OPEN"},
        verified_nets={"SIG_BUS"},
        verified_endpoints_by_net={"SIG_BUS": {"C1.1", "R1.1", "U1.1"}},
    )
    assert r0["open_count"] == 2 and r0["closed_count"] == 0

    # Partial repair bridges U1.1 <-> R1.1, leaving C1.1 STILL disconnected from BOTH!
    m_2_islands_c1_still_open = {
        "copper_open_details": [
            {"net": "SIG_BUS", "endpoint_groups": [["C1.1"], ["R1.1", "U1.1"]], "x_mil": 100.0, "y_mil": 100.0}
        ]
    }
    iss_r1 = _extract_copper_open_issues(m_2_islands_c1_still_open, parent_revision="rev1")
    r1 = ledger.observe_round(
        run_id="r1_partial",
        parent_revision="rev1",
        observed_issues=iss_r1,
        verified_rules={"COPPER_OPEN"},
        verified_nets={"SIG_BUS"},
        verified_endpoints_by_net={"SIG_BUS": {"C1.1", "R1.1", "U1.1"}},
    )
    assert r1["closed_count"] == 0, f"Still-disconnected C1.1 was falsely closed: {r1}"
    assert r1["open_count"] == 2

    # Next partial repair bridges C1.1 <-> R1.1 while U1.1 is still disconnected -> ONLY C1.1<->R1.1 closes!
    m_2_islands_u1_still_open = {
        "copper_open_details": [
            {"net": "SIG_BUS", "endpoint_groups": [["C1.1", "R1.1"], ["U1.1"]], "x_mil": 100.0, "y_mil": 100.0}
        ]
    }
    iss_r2 = _extract_copper_open_issues(m_2_islands_u1_still_open, parent_revision="rev2")
    r2 = ledger.observe_round(
        run_id="r2_bridge_c1_r1",
        parent_revision="rev2",
        observed_issues=iss_r2,
        verified_rules={"COPPER_OPEN"},
        verified_nets={"SIG_BUS"},
        verified_endpoints_by_net={"SIG_BUS": {"C1.1", "R1.1", "U1.1"}},
    )
    assert r2["closed_count"] == 1 and r2["open_count"] == 1

    # R3-B3: Now U1.1 disappears from board -> open U1.1 ticket MUST become PENDING_RETEST (NEVER CLOSED)!
    r3_disappear = ledger.observe_round(
        run_id="r3_u1_deleted",
        parent_revision="rev3",
        observed_issues=[],
        verified_rules={"COPPER_OPEN"},
        verified_nets={"SIG_BUS"},
        verified_endpoints_by_net={"SIG_BUS": {"C1.1", "R1.1"}},  # U1.1 disappeared!
    )
    assert r3_disappear["closed_count"] == 1
    assert r3_disappear["pending_retest_count"] == 1

    # R3-B3: External expected_pcb_uuid and expected_files_sha mismatch refuse BEFORE write_pcb_patch!
    clean = _build_clean_routed_blink(tmp_path)
    broken = tmp_path / "blink_b3"
    shutil.copytree(clean, broken)
    gap = _cut_gap_in_track(broken, "LED_A")
    valid_patch = PcbPatch(tracks=[TrackSpec(gap["net"], gap["layer_id"], gap["x1"], gap["y1"], gap["x2"], gap["y2"], gap["width"])])

    writes = {"n": 0}
    real_w = local_repair.write_pcb_patch

    def _spy(*a: Any, **kw: Any) -> Any:
        writes["n"] += 1
        return real_w(*a, **kw)

    monkeypatch.setattr(local_repair, "write_pcb_patch", _spy)
    r_bad_uuid = apply_guarded_local_repair(
        broken,
        valid_patch,
        work_dir=tmp_path / "b3_bad_uuid",
        allowed_nets={"LED_A"},
        expected_pcb_uuid="WRONG-PCB-UUID-0000",
    )
    assert r_bad_uuid["accepted"] is False and r_bad_uuid["write_called"] is False
    assert any(v["code"] == "PATCH_TARGET_PCB_MISMATCH" for v in (r_bad_uuid.get("guard") or {}).get("violations") or [])

    r_bad_sha = apply_guarded_local_repair(
        broken,
        valid_patch,
        work_dir=tmp_path / "b3_bad_sha",
        allowed_nets={"LED_A"},
        expected_files_sha="00000000deadbeef",
    )
    assert r_bad_sha["accepted"] is False and r_bad_sha["write_called"] is False
    assert r_bad_sha["reason"] == "INPUT_FILES_SHA_MISMATCH"
    assert writes["n"] == 0

    # R3-B3: CLI & MCP local-repair parity (restoring real write_pcb_patch)
    monkeypatch.setattr(local_repair, "write_pcb_patch", real_w)
    from agent_eda_flow.cli import main as cli_main
    from agent_eda_flow.mcp_server import dispatch_tool

    spec_p = tmp_path / "local_repair_spec.json"
    spec_p.write_text(
        json.dumps(
            {
                "tracks": [gap],
                "allowed_nets": ["LED_A"],
                "expected_files_sha": digest(project_files(broken)),
                "strict_trace_only": True,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    rc_cli = cli_main(["auto-layout", "--legacy-auto", "--path", str(broken), "--out", str(tmp_path / "cli_r3"), "--local-repair-patch", str(spec_p)])
    assert rc_cli == 0
    mcp_r3 = dispatch_tool(
        "eda_auto_layout",
        {"allow_legacy_auto": True, "project_path": str(broken), "out_path": str(tmp_path / "mcp_r3"), "local_repair_patch": str(spec_p)},
    )
    assert mcp_r3["verdict"] == "PASS" and mcp_r3["accepted"] is True and mcp_r3["exit_code"] == 0

    # Batch 1 polish: forbidden top-level mutation keys in JSON spec MUST be explicitly GUARD_REJECTED with 0 writes!
    from agent_eda_flow.local_repair import run_local_repair_from_spec

    for bad_key, bad_val in (
        ("placements", {"R1": {"x": 100.0, "y": 100.0, "rotation": 0.0}}),
        ("vias", [{"net": "LED_A", "x": 10.0, "y": 10.0, "drill_mil": 12.0, "od_mil": 24.0}]),
        ("pours", [{"net": "GND", "layer_id": 1, "polygon": [[0, 0], [100, 0], [100, 100]]}]),
        ("regions", [{"layer_id": 1, "bbox": [0, 0, 50, 50]}]),
        ("cutouts", [[10, 10, 30, 30]]),
        ("board_size_mil", [1200, 800]),
    ):
        bad_spec = {
            "tracks": [gap],
            "allowed_nets": ["LED_A"],
            bad_key: bad_val,
        }
        r_forbid = run_local_repair_from_spec(broken, bad_spec, work_dir=tmp_path / f"forbid_{bad_key}")
        assert r_forbid["accepted"] is False
        assert r_forbid["verdict"] == "FAIL"
        assert r_forbid["exit_code"] == 1
        assert r_forbid["reason"] == "GUARD_REJECTED"
        assert r_forbid["write_called"] is False
        assert any(v["code"] == "PATCH_FORBIDDEN_SPEC_KEY" and v.get("key") == bad_key for v in (r_forbid.get("guard") or {}).get("violations") or [])
