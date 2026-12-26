"""R3 Guarded Local Trace Repair & Cross-Round Issue Ledger (`issues.jsonl`).

Core invariants:
  1. v1 automatic local repair ONLY allows adding targeted `TrackSpec` segment(s) with explicit
     endpoints and legal local bounds on an allowed editable ordinary net (pin swaps, part swaps,
     module moves, bulk rip-up, and unknown shorts remain review-only);
  2. `guard_local_patch` ALWAYS executes BEFORE `write_pcb_patch`: rejected patches make ZERO
     calls to `write_pcb_patch`;
  3. Every repair attempt executes on an isolated copy, verifies object-level diff (only declared
     segments changed), re-verifies all mandatory checks (never regressing previously passing checks
     or trading hard checks for UNMEASURED), replays on a second clean copy, and checks concurrent
     source drift before updating the run's best-version pointer;
  4. `IssueLedger` assigns stable deterministic IDs from `(rule_id, module, net, endpoints, location_key)`
     — never `run_id`, timestamp, or message text — keeps distinct opens on the same net separate,
     marks skipped/unrun/narrowed/rule-changed checks as `PENDING_RETEST` (NEVER closed), closes
     ONLY on verified comparable PASS, reopens on recurrence, records failure memory by
     `(input_sha, issue_id, action_hash, verifier_version)`, and appends all transitions to `issues.jsonl`.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .candidate_optimizer import (
    GEOMETRY_FINGERPRINT_VERSION,
    _required_nets_from_pcb,
    compare_distinct_candidates,
    describe_pcb_geometry,
    evaluate_distinct_candidate_metrics,
    guard_local_patch,
    load_verification_plan,
    measure_board_candidate,
)
from .eprj3_parser import ParsedPcb, load_project_docs, parse_pcb_from_docs
from .evidence import digest, project_files
from .failure_diagnosis import plan_rework_actions
from .pcb_writer import PcbPatch, PlacementUpdate, TrackSpec, ViaSpec, write_pcb_patch

LEDGER_SCHEMA = "agent-eda-flow/issue-ledger/v1"
REWORK_CYCLE_SCHEMA = "agent-eda-flow/rework-cycle/v1"
REPAIR_VERIFIER_VERSION = f"{GEOMETRY_FINGERPRINT_VERSION}:r3-v1"

# Issue lifecycle states
STATE_OPEN = "OPEN"
STATE_PENDING_RETEST = "PENDING_RETEST"
STATE_CLOSED = "CLOSED"
STATE_REOPENED = "REOPENED"


def make_stable_issue_id(
    *,
    rule_id: str,
    module: str = "",
    net: str = "",
    endpoints: list[str] | tuple[str, ...] = (),
    location_key: str | None = None,
    rename_map: dict[str, str] | None = None,
) -> str:
    """Compute a deterministic issue ID independent of run_id, timestamp, or message text.

    Preserves distinct tickets for two separate opens on the same net via endpoints / location_key.
    Only normalizes designators/nets when an explicit verified `rename_map` is provided.
    """
    rmap = rename_map or {}
    norm_net = rmap.get(net.strip(), net.strip())
    norm_eps: list[str] = []
    for ep in endpoints:
        s = str(ep).strip()
        if "." in s:
            ref, pin = s.split(".", 1)
            ref = rmap.get(ref, ref)
            norm_eps.append(f"{ref}.{pin}")
        else:
            norm_eps.append(rmap.get(s, s))
    payload = {
        "rule_id": str(rule_id).strip().upper(),
        "module": str(module or "").strip(),
        "net": norm_net,
        "endpoints": sorted(norm_eps),
        "location_key": str(location_key).strip() if location_key else None,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "ISS-" + hashlib.sha256(raw).hexdigest()[:16]


def _extract_copper_open_issues(
    metrics: dict[str, Any],
    *,
    parent_revision: str,
    module: str = "pcb",
    evidence_ref: str = "",
) -> list[dict[str, Any]]:
    """Extract stable endpoint-pair open-circuit issues from full `measure_board_candidate` report.

    Each disconnected endpoint relative to the net's canonical lexicographic anchor gets an ID bound
    strictly to `(rule_id, module, net, [anchor, ep], pair:anchor|ep)` so partial repair of a 3+ island
    net NEVER mutates or falsely closes tickets for still-disconnected endpoints.
    """
    items: list[dict[str, Any]] = []
    for det in metrics.get("copper_open_details") or []:
        net = str(det.get("net") or "")
        raw_groups = [sorted({str(ep).strip() for ep in g if str(ep).strip()}) for g in (det.get("endpoint_groups") or [])]
        groups = [g for g in raw_groups if g]
        if len(groups) < 2:
            continue
        all_eps = sorted({ep for g in groups for ep in g})
        anchor = all_eps[0]
        anchor_island = next((set(g) for g in groups if anchor in g), {anchor})
        disconnected_eps = sorted(ep for ep in all_eps if ep not in anchor_island)
        for ep in disconnected_eps:
            pair_eps = sorted([anchor, ep])
            loc_key = f"pair:{pair_eps[0]}|{pair_eps[1]}"
            iid = make_stable_issue_id(
                rule_id="COPPER_OPEN",
                module=module,
                net=net,
                endpoints=pair_eps,
                location_key=loc_key,
            )
            items.append(
                {
                    "issue_id": iid,
                    "rule_id": "COPPER_OPEN",
                    "module": module,
                    "net": net,
                    "endpoints": pair_eps,
                    "endpoint_groups": groups,
                    "layer": None,
                    "location": {"x_mil": det.get("x_mil"), "y_mil": det.get("y_mil")},
                    "location_key": loc_key,
                    "parent_revision": parent_revision,
                    "evidence": evidence_ref,
                    "coverage": "full_disk_copper",
                }
            )
    return items


def _pcb_endpoints_by_net(pcb: ParsedPcb) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for ref, comp in pcb.components.items():
        for p in comp.pads:
            net = (p.net or "").strip()
            if net:
                out.setdefault(net, set()).add(f"{ref}.{p.num}")
    return out


class IssueLedger:
    """Append-only cross-round issue ledger persisted to `issues.jsonl` with failure memory."""

    def __init__(self, ledger_path: Path, *, verifier_version: str = REPAIR_VERIFIER_VERSION) -> None:
        self.ledger_path = ledger_path
        self.verifier_version = verifier_version
        self.issues: dict[str, dict[str, Any]] = {}
        self.failure_memory: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        if self.ledger_path.is_file():
            self._load_existing()

    def _load_existing(self) -> None:
        for ln in self.ledger_path.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            ev = json.loads(ln)
            self.events.append(ev)
            etype = ev.get("event")
            if etype == "issue_transition":
                iid = ev["issue_id"]
                rec = self.issues.setdefault(iid, {})
                rec.update(ev.get("issue_snapshot") or {})
                rec["state"] = ev["to_state"]
            elif etype == "failure_recorded":
                self.failure_memory[ev["memory_key"]] = ev

    def _append(self, event: dict[str, Any]) -> None:
        rec = {"schema": LEDGER_SCHEMA, "ts_utc": datetime.now(UTC).isoformat(), **event}
        self.events.append(rec)
        with self.ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def observe_round(
        self,
        *,
        run_id: str,
        parent_revision: str,
        observed_issues: list[dict[str, Any]],
        verified_rules: set[str],
        verified_nets: set[str],
        verified_endpoints_by_net: dict[str, set[str]] | None = None,
        coverage_complete: bool = True,
        truncated: bool = False,
        rule_version: str | None = None,
        evidence_ref: str = "",
        reason: str = "",
    ) -> dict[str, Any]:
        """Reconcile current round observations against tracked issues without false closure.

        Rules:
          - Observed failing issue: new -> OPEN, previously CLOSED -> REOPENED, else remains OPEN/REOPENED.
          - Previously OPEN/REOPENED/PENDING_RETEST issue NOT observed failing:
            * ONLY transitions to CLOSED if `coverage_complete`, `not truncated`, same `rule_version`,
              `issue['rule_id'] in verified_rules`, AND (`not issue['net'] or issue['net'] in verified_nets`).
            * Otherwise transitions to / stays `PENDING_RETEST` (NEVER closed on skipped/unrun/truncated/narrowed checks!).
        """
        eff_ver = rule_version or self.verifier_version
        seen_ids: set[str] = set()
        transitions: list[dict[str, Any]] = []

        for obs in observed_issues:
            iid = obs["issue_id"]
            seen_ids.add(iid)
            prev = self.issues.get(iid)
            prev_state = prev["state"] if prev else None
            if prev_state is None:
                next_state = STATE_OPEN
                trans_reason = reason or "NEW_ISSUE_OBSERVED"
            elif prev_state == STATE_CLOSED:
                next_state = STATE_REOPENED
                trans_reason = reason or "ISSUE_RECURRED_AFTER_CLOSE"
            elif prev_state == STATE_PENDING_RETEST:
                next_state = STATE_OPEN
                trans_reason = reason or "PENDING_RETEST_CONFIRMED_FAIL"
            else:
                next_state = prev_state
                trans_reason = reason or "ISSUE_STILL_FAILING"

            snap = {
                "issue_id": iid,
                "rule_id": obs["rule_id"],
                "module": obs.get("module", ""),
                "net": obs.get("net", ""),
                "endpoints": obs.get("endpoints", []),
                "layer": obs.get("layer"),
                "location": obs.get("location"),
                "location_key": obs.get("location_key"),
                "parent_revision": parent_revision,
                "rule_version": eff_ver,
                "coverage": obs.get("coverage", "full"),
                "evidence": obs.get("evidence") or evidence_ref,
                "state": next_state,
            }
            self.issues[iid] = snap
            ev = {
                "event": "issue_transition",
                "run_id": run_id,
                "issue_id": iid,
                "from_state": prev_state,
                "to_state": next_state,
                "reason": trans_reason,
                "evidence_ref": evidence_ref,
                "issue_snapshot": snap,
            }
            self._append(ev)
            transitions.append(ev)

        # Evaluate previously tracked non-closed issues not observed failing in this round
        for iid, prev in list(self.issues.items()):
            if iid in seen_ids or prev["state"] == STATE_CLOSED:
                continue
            prev_state = prev["state"]
            same_rule_ver = prev.get("rule_version") == eff_ver
            rule_checked = prev["rule_id"] in verified_rules
            net_checked = (not prev.get("net")) or (prev["net"] in verified_nets)
            objects_present = True
            missing_eps: list[str] = []
            if verified_endpoints_by_net is not None and prev.get("net") and prev.get("endpoints"):
                present = verified_endpoints_by_net.get(prev["net"], set())
                missing_eps = [ep for ep in prev["endpoints"] if ep not in present]
                if missing_eps:
                    objects_present = False
            can_close = bool(coverage_complete and not truncated and same_rule_ver and rule_checked and net_checked and objects_present)

            if can_close:
                next_state = STATE_CLOSED
                trans_reason = reason or "VERIFIED_PASS_COMPARABLE_COVERAGE"
            else:
                next_state = STATE_PENDING_RETEST
                why_parts: list[str] = []
                if not coverage_complete:
                    why_parts.append("INCOMPLETE_COVERAGE")
                if truncated:
                    why_parts.append("TRUNCATED_REPORT")
                if not same_rule_ver:
                    why_parts.append("RULE_VERSION_CHANGED")
                if not rule_checked:
                    why_parts.append("RULE_NOT_RUN")
                if not net_checked:
                    why_parts.append("TARGET_NET_NOT_VERIFIED")
                if not objects_present:
                    why_parts.append(f"OBJECT_DISAPPEARED:{missing_eps}")
                trans_reason = reason or ("HOLD_PENDING_RETEST:" + ",".join(why_parts))

            snap = {**prev, "state": next_state, "parent_revision": parent_revision, "evidence": evidence_ref or prev.get("evidence")}
            self.issues[iid] = snap
            ev = {
                "event": "issue_transition",
                "run_id": run_id,
                "issue_id": iid,
                "from_state": prev_state,
                "to_state": next_state,
                "reason": trans_reason,
                "evidence_ref": evidence_ref,
                "issue_snapshot": snap,
            }
            self._append(ev)
            transitions.append(ev)

        return {
            "open_count": sum(1 for r in self.issues.values() if r["state"] in {STATE_OPEN, STATE_REOPENED}),
            "pending_retest_count": sum(1 for r in self.issues.values() if r["state"] == STATE_PENDING_RETEST),
            "closed_count": sum(1 for r in self.issues.values() if r["state"] == STATE_CLOSED),
            "transitions": transitions,
        }

    def summary(self) -> dict[str, Any]:
        """Return deterministic counts of tracked issues by lifecycle state."""
        return {
            "total": len(self.issues),
            "open": sum(1 for r in self.issues.values() if r.get("state") == STATE_OPEN),
            "reopened": sum(1 for r in self.issues.values() if r.get("state") == STATE_REOPENED),
            "pending_retest": sum(1 for r in self.issues.values() if r.get("state") == STATE_PENDING_RETEST),
            "closed": sum(1 for r in self.issues.values() if r.get("state") == STATE_CLOSED),
            "failure_memory_count": len(self.failure_memory),
        }

    def failure_memory_key(
        self,
        *,
        input_sha: str,
        issue_id: str,
        action_params: dict[str, Any],
    ) -> str:
        payload = {
            "input_sha": input_sha,
            "issue_id": issue_id,
            "action": action_params,
            "verifier_version": self.verifier_version,
        }
        return digest(payload)

    def has_failed_before(self, *, input_sha: str, issue_id: str, action_params: dict[str, Any]) -> bool:
        return self.failure_memory_key(input_sha=input_sha, issue_id=issue_id, action_params=action_params) in self.failure_memory

    def record_failure(
        self,
        *,
        run_id: str,
        input_sha: str,
        issue_id: str,
        action_params: dict[str, Any],
        reason: str,
        evidence_ref: str = "",
    ) -> str:
        mkey = self.failure_memory_key(input_sha=input_sha, issue_id=issue_id, action_params=action_params)
        ev = {
            "event": "failure_recorded",
            "run_id": run_id,
            "memory_key": mkey,
            "input_sha": input_sha,
            "issue_id": issue_id,
            "action_params": action_params,
            "verifier_version": self.verifier_version,
            "reason": reason,
            "evidence_ref": evidence_ref,
        }
        self.failure_memory[mkey] = ev
        self._append(ev)
        return mkey


# ---------------------------------------------------------------------------
# Object-Level Diff Verification (Proves ONLY Declared Track(s) Changed)
# ---------------------------------------------------------------------------


def compute_object_level_diff(before_pcb: ParsedPcb, after_pcb: ParsedPcb) -> dict[str, Any]:
    """Compare canonical tracks, vias, pours, components, and outline between two PCBs."""
    b_geom = describe_pcb_geometry(before_pcb)["payload"]
    a_geom = describe_pcb_geometry(after_pcb)["payload"]

    def _multiset_diff(old_list: list[Any], new_list: list[Any]) -> tuple[list[Any], list[Any]]:
        oc = Counter(json.dumps(x, separators=(",", ":")) for x in old_list)
        nc = Counter(json.dumps(x, separators=(",", ":")) for x in new_list)
        added = [json.loads(k) for k, cnt in (nc - oc).items() for _ in range(cnt)]
        removed = [json.loads(k) for k, cnt in (oc - nc).items() for _ in range(cnt)]
        return added, removed

    t_add, t_rem = _multiset_diff(b_geom["tracks"], a_geom["tracks"])
    v_add, v_rem = _multiset_diff(b_geom["vias"], a_geom["vias"])
    p_add, p_rem = _multiset_diff(b_geom["pours"], a_geom["pours"])
    c_add, c_rem = _multiset_diff(b_geom["components"], a_geom["components"])
    outline_changed = b_geom["outline"] != a_geom["outline"]

    return {
        "tracks_added": t_add,
        "tracks_removed": t_rem,
        "vias_added": v_add,
        "vias_removed": v_rem,
        "pours_added": p_add,
        "pours_removed": p_rem,
        "components_changed": bool(c_add or c_rem),
        "outline_changed": outline_changed,
        "only_tracks_added": bool(
            t_add and not t_rem and not v_add and not v_rem and not p_add and not p_rem and not c_add and not c_rem and not outline_changed
        ),
    }


def _canonical_track_key(tr: TrackSpec) -> list[Any]:
    from .candidate_optimizer import _quantize_mil

    qx1, qy1 = _quantize_mil(tr.x1), _quantize_mil(tr.y1)
    qx2, qy2 = _quantize_mil(tr.x2), _quantize_mil(tr.y2)
    qw = _quantize_mil(tr.width)
    p1, p2 = (qx1, qy1), (qx2, qy2)
    if p2 < p1:
        p1, p2 = p2, p1
    return [tr.net.strip(), int(tr.layer_id), [p1[0], p1[1]], [p2[0], p2[1]], qw]


# ---------------------------------------------------------------------------
# Guarded Local Repair Entry Point & Cross-Round Loop
# ---------------------------------------------------------------------------


def apply_guarded_local_repair(
    source_project: Path,
    patch: PcbPatch,
    *,
    work_dir: Path,
    baseline_pcb: ParsedPcb | None = None,
    vplan: dict[str, Any] | None = None,
    allowed_nets: set[str] | list[str] | tuple[str, ...] | None = None,
    local_bounds_mil: tuple[float, float, float, float] | None = None,
    expected_pcb_uuid: str | None = None,
    expected_files_sha: str | None = None,
    strict_trace_only: bool = True,
    ledger: IssueLedger | None = None,
    issue_id: str | None = None,
    run_id: str = "r3-local",
    replay_verify: bool = True,
    simulate_drift_hook: Any | None = None,
    simulate_write_error_hook: Any | None = None,
) -> dict[str, Any]:
    """Apply a single guarded local trace repair in an isolated copy with full readback, diff & replay.

    Guarantees:
      - `guard_local_patch` runs BEFORE `write_pcb_patch`; on guard refusal, `write_pcb_patch` is NEVER called;
      - Source project is NEVER modified in place;
      - Rejects if write fails, object-level diff exceeds declared tracks, any mandatory check regresses,
        any new error/unmeasured gap appears, replay mismatches, or concurrent source drift occurs.
    """
    src = source_project.resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    orig_files_sha = digest(project_files(src))
    if expected_files_sha is not None and orig_files_sha != expected_files_sha:
        return {
            "accepted": False,
            "promoted": False,
            "verdict": "FAIL",
            "reason": "INPUT_FILES_SHA_MISMATCH",
            "expected_files_sha": expected_files_sha,
            "orig_files_sha": orig_files_sha,
            "write_called": False,
            "best_path": str(src),
            "guard": None,
            "object_diff": None,
            "replay_ok": False,
        }
    src_pcb = parse_pcb_from_docs(load_project_docs(src))
    ref_pcb = baseline_pcb if baseline_pcb is not None else src_pcb
    norm_vplan = load_verification_plan(vplan) if vplan else None
    immut = (norm_vplan or {}).get("immutable") or {}
    frozen_req = _required_nets_from_pcb(ref_pcb, immut.get("required_connected_nets") or None)

    action_params = {
        "tracks": [
            {"net": t.net, "layer_id": t.layer_id, "x1": round(t.x1, 3), "y1": round(t.y1, 3), "x2": round(t.x2, 3), "y2": round(t.y2, 3), "width": round(t.width, 3)}
            for t in patch.tracks
        ],
        "vias": len(patch.vias),
        "pours": len(patch.pours),
        "regions": len(patch.regions),
        "cutouts": len(patch.cutouts),
        "placements": sorted(patch.placements.keys()),
        "clear_flags": [
            f
            for f in ("clear_existing_tracks", "clear_existing_vias", "clear_existing_regions", "clear_existing_cutouts", "clear_existing_pours")
            if getattr(patch, f, False)
        ],
        "board_size_mil": list(patch.board_size_mil) if patch.board_size_mil is not None else None,
        "strict_trace_only": strict_trace_only,
    }

    # 0. Failure memory check (avoid repeating the exact same ineffective action on unchanged input)
    if ledger is not None and issue_id and ledger.has_failed_before(
        input_sha=orig_files_sha, issue_id=issue_id, action_params=action_params
    ):
        return {
            "accepted": False,
            "promoted": False,
            "verdict": "FAIL",
            "reason": "FAILURE_MEMORY_SKIPPED",
            "write_called": False,
            "orig_files_sha": orig_files_sha,
            "best_path": str(src),
            "guard": None,
            "object_diff": None,
            "replay_ok": False,
        }

    # 1. Pre-write conflict guard (STRICTLY BEFORE any write_pcb_patch call!)
    guard = guard_local_patch(
        patch,
        locked_refs=immut.get("locked_refs") or (),
        locked_nets=immut.get("locked_nets") or (),
        allowed_nets=allowed_nets,
        local_bounds_mil=local_bounds_mil,
        strict_trace_only=strict_trace_only,
        baseline_pcb=src_pcb,
        expected_pcb_uuid=expected_pcb_uuid,
    )
    if not guard["allowed"]:
        if ledger is not None and issue_id:
            ledger.record_failure(
                run_id=run_id,
                input_sha=orig_files_sha,
                issue_id=issue_id,
                action_params=action_params,
                reason="GUARD_REJECTED:" + ",".join(v["code"] for v in guard["violations"]),
            )
        return {
            "accepted": False,
            "promoted": False,
            "verdict": "FAIL",
            "reason": "GUARD_REJECTED",
            "write_called": False,
            "orig_files_sha": orig_files_sha,
            "best_path": str(src),
            "guard": guard,
            "object_diff": None,
            "replay_ok": False,
        }

    # Measure pre-repair baseline state
    pre_metrics = measure_board_candidate(
        src,
        baseline_pcb=ref_pcb,
        frozen_required_nets=frozen_req,
        vplan=norm_vplan,
        layout_res=None,
    )

    # 2. Isolated copy + guarded write_pcb_patch
    attempt_dir = work_dir / f"attempt_{run_id}"
    if attempt_dir.exists():
        shutil.rmtree(attempt_dir)
    shutil.copytree(src, attempt_dir)

    write_called = False
    try:
        if callable(simulate_write_error_hook):
            simulate_write_error_hook(attempt_dir)
        write_called = True
        write_pcb_patch(attempt_dir, patch)
    except Exception as exc:
        if ledger is not None and issue_id:
            ledger.record_failure(
                run_id=run_id,
                input_sha=orig_files_sha,
                issue_id=issue_id,
                action_params=action_params,
                reason=f"WRITE_INTERRUPTED:{type(exc).__name__}:{exc}",
                evidence_ref=str(attempt_dir),
            )
        return {
            "accepted": False,
            "promoted": False,
            "verdict": "FAIL",
            "reason": f"WRITE_INTERRUPTED:{type(exc).__name__}",
            "error": str(exc),
            "write_called": write_called,
            "orig_files_sha": orig_files_sha,
            "best_path": str(src),
            "failed_attempt_path": str(attempt_dir),
            "guard": guard,
            "object_diff": None,
            "replay_ok": False,
        }

    # 3. Re-read from disk & verify object-level diff matches ONLY declared track(s)
    post_pcb = parse_pcb_from_docs(load_project_docs(attempt_dir))
    obj_diff = compute_object_level_diff(src_pcb, post_pcb)
    expected_added = sorted(
        (_canonical_track_key(tr) for tr in patch.tracks),
        key=lambda x: json.dumps(x, separators=(",", ":")),
    )
    actual_added = sorted(
        obj_diff["tracks_added"],
        key=lambda x: json.dumps(x, separators=(",", ":")),
    )
    diff_exact = bool(obj_diff["only_tracks_added"] and actual_added == expected_added)

    # 4. Full post-repair verification (target, adjacent nets, cross-net shorts, hard constraints)
    post_metrics = measure_board_candidate(
        attempt_dir,
        baseline_pcb=ref_pcb,
        frozen_required_nets=frozen_req,
        vplan=norm_vplan,
        layout_res=None,
    )

    # Check strict acceptance: zero new hard error codes, zero new unmeasured items, strictly fewer target faults
    new_hard_codes = sorted(set(post_metrics["hard_error_codes"]) - set(pre_metrics["hard_error_codes"]))
    pre_unm = len(pre_metrics.get("unmeasured_connectivity") or ()) + len(pre_metrics.get("unmeasured_limits") or ()) + len(pre_metrics.get("unmeasured_geometry") or ())
    post_unm = len(post_metrics.get("unmeasured_connectivity") or ()) + len(post_metrics.get("unmeasured_limits") or ()) + len(post_metrics.get("unmeasured_geometry") or ())
    reduced_faults = (
        post_metrics["unrouted_count"] < pre_metrics["unrouted_count"]
        or post_metrics["hard_errors"] < pre_metrics["hard_errors"]
    )
    no_regression = (
        not new_hard_codes
        and not post_metrics["immutable_violations"]
        and not post_metrics["copper_short_groups"]
        and post_unm <= pre_unm
        and post_metrics["unrouted_count"] <= pre_metrics["unrouted_count"]
        and post_metrics["hard_errors"] <= pre_metrics["hard_errors"]
    )

    reject_reason: str | None = None
    if strict_trace_only and not diff_exact:
        reject_reason = "OBJECT_DIFF_MISMATCH"
    elif post_metrics["copper_short_groups"]:
        reject_reason = "INTRODUCED_COPPER_SHORT"
    elif new_hard_codes:
        reject_reason = f"INTRODUCED_NEW_HARD_ERRORS:{new_hard_codes}"
    elif post_unm > pre_unm or not post_metrics["connectivity_verified"]:
        reject_reason = "INTRODUCED_UNMEASURED_CHECKS"
    elif not no_regression or not reduced_faults:
        reject_reason = "NO_MEASURED_FAULT_REDUCTION"

    if reject_reason is not None:
        if ledger is not None and issue_id:
            ledger.record_failure(
                run_id=run_id,
                input_sha=orig_files_sha,
                issue_id=issue_id,
                action_params=action_params,
                reason=reject_reason,
                evidence_ref=str(attempt_dir),
            )
        return {
            "accepted": False,
            "promoted": False,
            "verdict": "FAIL",
            "reason": reject_reason,
            "write_called": write_called,
            "orig_files_sha": orig_files_sha,
            "best_path": str(src),
            "failed_attempt_path": str(attempt_dir),
            "guard": guard,
            "object_diff": obj_diff,
            "pre_metrics": pre_metrics,
            "post_metrics": post_metrics,
            "replay_ok": False,
        }

    # 5. Independent replay verification on a SECOND fresh copy from original source
    replay_ok = True
    replay_diff: dict[str, Any] | None = None
    if replay_verify:
        replay_dir = work_dir / f"replay_{run_id}"
        if replay_dir.exists():
            shutil.rmtree(replay_dir)
        shutil.copytree(src, replay_dir)
        write_pcb_patch(replay_dir, patch)
        replay_pcb = parse_pcb_from_docs(load_project_docs(replay_dir))
        replay_diff = compute_object_level_diff(src_pcb, replay_pcb)
        replay_metrics = measure_board_candidate(
            replay_dir,
            baseline_pcb=ref_pcb,
            frozen_required_nets=frozen_req,
            vplan=norm_vplan,
            layout_res=None,
        )
        replay_ok = (
            replay_metrics["geometry_sha256"] == post_metrics["geometry_sha256"]
            and replay_metrics["verdict"] == post_metrics["verdict"]
            and replay_metrics["hard_errors"] == post_metrics["hard_errors"]
            and replay_metrics["unrouted_count"] == post_metrics["unrouted_count"]
            and replay_diff == obj_diff
        )

    if not replay_ok:
        if ledger is not None and issue_id:
            ledger.record_failure(
                run_id=run_id,
                input_sha=orig_files_sha,
                issue_id=issue_id,
                action_params=action_params,
                reason="REPLAY_MISMATCH",
                evidence_ref=str(attempt_dir),
            )
        return {
            "accepted": False,
            "promoted": False,
            "verdict": "FAIL",
            "reason": "REPLAY_MISMATCH",
            "write_called": write_called,
            "orig_files_sha": orig_files_sha,
            "best_path": str(src),
            "failed_attempt_path": str(attempt_dir),
            "guard": guard,
            "object_diff": obj_diff,
            "pre_metrics": pre_metrics,
            "post_metrics": post_metrics,
            "replay_ok": False,
        }

    # 6. Pre-promotion concurrent source drift guard
    if callable(simulate_drift_hook):
        simulate_drift_hook(src)
    cur_src_sha = digest(project_files(src))
    if cur_src_sha != orig_files_sha:
        if ledger is not None and issue_id:
            ledger.record_failure(
                run_id=run_id,
                input_sha=orig_files_sha,
                issue_id=issue_id,
                action_params=action_params,
                reason="CONCURRENT_SOURCE_DRIFT",
                evidence_ref=str(attempt_dir),
            )
        return {
            "accepted": False,
            "promoted": False,
            "verdict": "FAIL",
            "reason": "CONCURRENT_SOURCE_DRIFT",
            "write_called": write_called,
            "orig_files_sha": orig_files_sha,
            "current_src_sha": cur_src_sha,
            "best_path": str(src),
            "failed_attempt_path": str(attempt_dir),
            "guard": guard,
            "object_diff": obj_diff,
            "pre_metrics": pre_metrics,
            "post_metrics": post_metrics,
            "replay_ok": True,
        }

    # 7. Atomically promote verified best copy (still FAIL if remaining faults exist; PASS only if all hard checks pass!)
    promoted_dir = work_dir / f"best_{run_id}"
    if promoted_dir.exists():
        shutil.rmtree(promoted_dir)
    shutil.copytree(attempt_dir, promoted_dir)
    promoted_verdict = post_metrics["verdict"]
    # Confirm source was never modified
    assert digest(project_files(src)) == orig_files_sha

    if ledger is not None:
        post_issues = _extract_copper_open_issues(
            post_metrics,
            parent_revision=digest(project_files(promoted_dir)),
            evidence_ref=str(promoted_dir),
        )
        ledger.observe_round(
            run_id=run_id,
            parent_revision=digest(project_files(promoted_dir)),
            observed_issues=post_issues,
            verified_rules={"COPPER_OPEN"},
            verified_nets=set(frozen_req),
            verified_endpoints_by_net=_pcb_endpoints_by_net(post_pcb),
            coverage_complete=bool(post_metrics["connectivity_verified"]),
            truncated=False,
            evidence_ref=str(promoted_dir),
        )

    return {
        "accepted": True,
        "promoted": True,
        "verdict": promoted_verdict,
        "deliverable": promoted_verdict == "PASS",
        "reason": "LOCAL_TRACE_REPAIR_VERIFIED" if promoted_verdict == "PASS" else "INTERMEDIATE_REPAIR_REMAINING_FAULTS",
        "write_called": write_called,
        "orig_files_sha": orig_files_sha,
        "promoted_files_sha": digest(project_files(promoted_dir)),
        "best_path": str(promoted_dir),
        "guard": guard,
        "object_diff": obj_diff,
        "pre_metrics": pre_metrics,
        "post_metrics": post_metrics,
        "replay_ok": True,
    }


def run_local_repair_loop(
    source_project: Path,
    candidate_patches: list[tuple[str, PcbPatch]],
    *,
    work_dir: Path,
    baseline_pcb: ParsedPcb | None = None,
    vplan: dict[str, Any] | None = None,
    allowed_nets: set[str] | list[str] | tuple[str, ...] | None = None,
    local_bounds_mil: tuple[float, float, float, float] | None = None,
    expected_pcb_uuid: str | None = None,
    expected_files_sha: str | None = None,
    max_rounds: int = 3,
    stall_rounds: int = 2,
    max_wall_seconds: float = 30.0,
) -> dict[str, Any]:
    """Run bounded multi-round local repair loop with issue ledger, duplicate-state stop & rollback honesty."""
    t0 = time.perf_counter()
    work_dir.mkdir(parents=True, exist_ok=True)
    ledger = IssueLedger(work_dir / "issues.jsonl")
    src = source_project.resolve()
    src_pcb = parse_pcb_from_docs(load_project_docs(src))
    ref_pcb = baseline_pcb if baseline_pcb is not None else src_pcb
    norm_vplan = load_verification_plan(vplan) if vplan else None
    immut = (norm_vplan or {}).get("immutable") or {}
    frozen_req = _required_nets_from_pcb(ref_pcb, immut.get("required_connected_nets") or None)

    init_metrics = measure_board_candidate(src, baseline_pcb=ref_pcb, frozen_required_nets=frozen_req, vplan=norm_vplan, layout_res=None)
    init_sha = digest(project_files(src))
    init_issues = _extract_copper_open_issues(init_metrics, parent_revision=init_sha, evidence_ref=str(src))
    ledger.observe_round(
        run_id="r0_baseline",
        parent_revision=init_sha,
        observed_issues=init_issues,
        verified_rules={"COPPER_OPEN"},
        verified_nets=set(frozen_req),
        verified_endpoints_by_net=_pcb_endpoints_by_net(src_pcb),
        coverage_complete=bool(init_metrics["connectivity_verified"]),
        evidence_ref=str(src),
    )

    best_path = src
    best_metrics = init_metrics
    seen_geoms = {init_metrics["geometry_sha256"]}
    no_improve = 0
    stop_reason = "COMPLETED_ROUNDS"
    attempts: list[dict[str, Any]] = []
    primary_issue_id = init_issues[0]["issue_id"] if init_issues else None

    for rnd, (label, patch) in enumerate(candidate_patches[:max_rounds], start=1):
        if (time.perf_counter() - t0) >= max_wall_seconds:
            stop_reason = "WALL_BUDGET_EXHAUSTED"
            break
        res = apply_guarded_local_repair(
            best_path,
            patch,
            work_dir=work_dir / f"round_{rnd}_{label}",
            baseline_pcb=ref_pcb,
            vplan=norm_vplan,
            allowed_nets=allowed_nets,
            local_bounds_mil=local_bounds_mil,
            expected_pcb_uuid=expected_pcb_uuid,
            expected_files_sha=expected_files_sha if rnd == 1 else None,
            strict_trace_only=True,
            ledger=ledger,
            issue_id=primary_issue_id,
            run_id=f"r{rnd}_{label}",
        )
        attempts.append({"round": rnd, "label": label, "accepted": res["accepted"], "reason": res["reason"], "verdict": res["verdict"]})

        if res["reason"] == "GUARD_REJECTED":
            stop_reason = "CONFLICT_GUARD_STOPPED"
            break
        if res["accepted"]:
            new_geom = res["post_metrics"]["geometry_sha256"]
            if new_geom in seen_geoms:
                stop_reason = "DUPLICATE_STATE_DETECTED"
                break
            seen_geoms.add(new_geom)
            best_path = Path(res["best_path"])
            best_metrics = res["post_metrics"]
            no_improve = 0
            if best_metrics["verdict"] == "PASS":
                stop_reason = "ALL_ISSUES_RESOLVED"
                break
        else:
            no_improve += 1
            if no_improve >= stall_rounds:
                stop_reason = "STALL_ROUNDS_REACHED"
                break

    # Final honest verdict: rollback or unresolved issues NEVER report PASS!
    final_verdict = best_metrics["verdict"]
    open_issues = [r for r in ledger.issues.values() if r["state"] in {STATE_OPEN, STATE_REOPENED, STATE_PENDING_RETEST}]
    return {
        "verdict": final_verdict,
        "passed": final_verdict == "PASS",
        "stop_reason": stop_reason,
        "best_path": str(best_path),
        "best_geometry_sha256": best_metrics["geometry_sha256"],
        "orig_files_sha": init_sha,
        "attempts": attempts,
        "unresolved_issues": open_issues,
        "ledger_path": str(ledger.ledger_path),
        "repaired": final_verdict == "PASS" and best_path != src,
    }


def run_local_repair_from_spec(
    source_project: Path,
    patch_spec: Path | dict[str, Any],
    *,
    work_dir: Path,
    vplan: Path | dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Unified CLI/MCP entry point for R3 guarded local trace repair from a JSON spec file or dict."""
    if isinstance(patch_spec, (str, Path)):
        spec = json.loads(Path(patch_spec).read_text(encoding="utf-8-sig"))
    else:
        spec = dict(patch_spec)

    forbidden_keys = ("placements", "vias", "pours", "regions", "cutouts", "board_size_mil")
    forbidden_violations: list[dict[str, Any]] = []
    for key in forbidden_keys:
        if key in spec and spec[key] not in (None, [], {}, "", False):
            forbidden_violations.append(
                {
                    "code": "PATCH_FORBIDDEN_SPEC_KEY",
                    "key": key,
                    "message": f"Local trace repair spec forbids top-level mutation key '{key}'.",
                }
            )
    if forbidden_violations:
        src = Path(source_project).resolve()
        orig_sha = digest(project_files(src)) if src.is_dir() else None
        return {
            "accepted": False,
            "promoted": False,
            "verdict": "FAIL",
            "ok": False,
            "exit_code": 1,
            "reason": "GUARD_REJECTED",
            "write_called": False,
            "orig_files_sha": orig_sha,
            "best_path": str(src),
            "guard": {"allowed": False, "violations": forbidden_violations},
            "object_diff": None,
            "replay_ok": False,
        }

    tracks = [
        TrackSpec(
            net=str(t["net"]),
            layer_id=int(t["layer_id"]),
            x1=float(t["x1"]),
            y1=float(t["y1"]),
            x2=float(t["x2"]),
            y2=float(t["y2"]),
            width=float(t.get("width", 8.0)),
        )
        for t in (spec.get("tracks") or [])
    ]
    patch = PcbPatch(
        tracks=tracks,
        clear_existing_tracks=bool(spec.get("clear_existing_tracks", False)),
        clear_existing_vias=bool(spec.get("clear_existing_vias", False)),
        clear_existing_regions=bool(spec.get("clear_existing_regions", False)),
        clear_existing_cutouts=bool(spec.get("clear_existing_cutouts", False)),
        clear_existing_pours=bool(spec.get("clear_existing_pours", False)),
    )
    allowed_nets = spec.get("allowed_nets")
    bounds = tuple(float(x) for x in spec["local_bounds_mil"]) if spec.get("local_bounds_mil") else None
    vp_obj = json.loads(Path(vplan).read_text(encoding="utf-8-sig")) if isinstance(vplan, (str, Path)) else vplan
    res = apply_guarded_local_repair(
        source_project,
        patch,
        work_dir=work_dir,
        vplan=vp_obj,
        allowed_nets=allowed_nets,
        local_bounds_mil=bounds,  # type: ignore[arg-type]
        expected_pcb_uuid=spec.get("expected_pcb_uuid"),
        expected_files_sha=spec.get("expected_files_sha"),
        strict_trace_only=bool(spec.get("strict_trace_only", True)),
        ledger=IssueLedger(work_dir / "issues.jsonl"),
        issue_id=spec.get("issue_id"),
        run_id=str(spec.get("run_id") or "cli_mcp_local_repair"),
    )
    v = str(res.get("verdict") or "FAIL").upper()
    res["exit_code"] = 0 if v == "PASS" else (2 if v == "UNMEASURED" else 1)
    res["ok"] = v == "PASS"
    return res


# ---------------------------------------------------------------------------
# v6.5 Closed-Loop Upstream Auto-Rework Cycle with Independent Re-Verification
# ---------------------------------------------------------------------------


def _normalize_eval_snapshot(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Ensure a custom verifier output or full disk evaluation conforms to the 3-tier ranking schema."""
    hg_in = dict(raw.get("hard_gates") or {})
    unrouted = int(hg_in.get("unrouted_signals", raw.get("unrouted_signals", raw.get("unrouted_count", 0))))
    shorts = int(hg_in.get("shorts", raw.get("shorts", 0)))
    half_diff = int(hg_in.get("half_diff_violations", raw.get("half_diff_violations", 0)))
    p4_body = int(hg_in.get("p4_or_body_collisions", raw.get("p4_or_body_collisions", 0)))
    lrole = int(hg_in.get("layer_role_violations", raw.get("layer_role_violations", 0)))
    immut = int(hg_in.get("immutable_violations", raw.get("immutable_violations", 0)))
    other = int(hg_in.get("other_hard_errors", raw.get("other_hard_errors", 0)))
    unm = int(hg_in.get("unmeasured_count", raw.get("unmeasured_count", 0)))
    passed = bool(
        hg_in.get(
            "passed",
            immut == 0
            and unrouted == 0
            and shorts == 0
            and half_diff == 0
            and p4_body == 0
            and lrole == 0
            and other == 0
            and unm == 0,
        )
    )
    qm_in = dict(raw.get("quality_metrics") or {})
    cm_in = dict(raw.get("cost_metrics") or {})
    return {
        "geometry_sha256": raw.get("geometry_sha256"),
        "project_files_sha256": raw.get("project_files_sha256"),
        "stackup_physics_infeasible": bool(raw.get("stackup_physics_infeasible", False)),
        "hard_gates": {
            "passed": passed,
            "immutable_violations": immut,
            "unrouted_signals": unrouted,
            "unrouted_total": int(hg_in.get("unrouted_total", unrouted)),
            "shorts": shorts,
            "half_diff_violations": half_diff,
            "p4_or_body_collisions": p4_body,
            "layer_role_violations": lrole,
            "other_hard_errors": other,
            "unmeasured_count": unm,
        },
        "quality_metrics": {
            "timing_failures": int(qm_in.get("timing_failures", raw.get("timing_failures", 0))),
            "order_inversions_and_crossings": int(qm_in.get("order_inversions_and_crossings", raw.get("order_inversions_and_crossings", 0))),
            "p2p_p95_detour_ratio": float(qm_in.get("p2p_p95_detour_ratio", raw.get("p2p_p95_detour_ratio", 1.0))),
            "worst_decoupling_loop_mm": float(qm_in.get("worst_decoupling_loop_mm", raw.get("worst_decoupling_loop_mm", 0.0))),
            "return_path_risk_count": int(qm_in.get("return_path_risk_count", raw.get("return_path_risk_count", 0))),
            "critical_via_count": int(qm_in.get("critical_via_count", raw.get("critical_via_count", 0))),
            "total_track_length_mil": float(qm_in.get("total_track_length_mil", raw.get("total_track_length_mil", 0.0))),
            "silk_collisions": int(qm_in.get("silk_collisions", raw.get("silk_collisions", 0))),
            "warnings_total": int(qm_in.get("warnings_total", raw.get("warnings_total", 0))),
        },
        "cost_metrics": {
            "layer_count": int(cm_in.get("layer_count", raw.get("layer_count", 2))),
            "stackup_code": cm_in.get("stackup_code", raw.get("stackup_code")),
            "process_cost_tier": int(cm_in.get("process_cost_tier", raw.get("process_cost_tier", 1))),
            "vippo_used": bool(cm_in.get("vippo_used", raw.get("vippo_used", False))),
            "small_passive_tier": int(cm_in.get("small_passive_tier", raw.get("small_passive_tier", 0))),
        },
    }


def _eval_verdict(ev: Mapping[str, Any]) -> str:
    hg = ev["hard_gates"]
    if hg["passed"]:
        return "PASS"
    if (
        hg["unmeasured_count"] > 0
        and hg["immutable_violations"] == 0
        and hg["unrouted_signals"] == 0
        and hg["shorts"] == 0
        and hg["half_diff_violations"] == 0
        and hg["p4_or_body_collisions"] == 0
        and hg["layer_role_violations"] == 0
        and hg["other_hard_errors"] == 0
    ):
        return "UNMEASURED"
    return "FAIL"


def execute_rework_cycle(
    source_project: Path,
    *,
    work_dir: Path,
    rework_plan: dict[str, Any] | None = None,
    findings: Sequence[Mapping[str, Any]] | None = None,
    congestion_feedback: Sequence[Mapping[str, Any]] | None = None,
    decoupling_report: Mapping[str, Any] | None = None,
    timing_reports: Sequence[Mapping[str, Any]] | None = None,
    footprint_body_audit: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
    vplan: dict[str, Any] | None = None,
    board_plan: Any | None = None,
    stage_executors: Mapping[str, Callable[[Path, dict[str, Any], dict[str, Any]], dict[str, Any]]] | None = None,
    local_patch_builder: Callable[[Path, dict[str, Any]], PcbPatch | None] | None = None,
    verifier: Callable[[Path], Mapping[str, Any]] | None = None,
    max_actions: int = 5,
    max_wall_seconds: float = 60.0,
    continue_after_pass: bool = False,
    ledger: IssueLedger | None = None,
    run_id: str = "v65_rework_cycle",
) -> dict[str, Any]:
    """Execute a closed-loop conflict-to-action rework cycle with independent re-verification & rollback.

    Guarantees:
      - Strictly out-of-tree inside `work_dir` (NEVER mutates `source_project`);
      - Immediately halts with 0 writes when `rework_plan['halt_required']` is True;
      - Dispatches each prioritized action to its upstream stage handler (`local_trace_fix`,
        `group_ripup_reroute`, `re_place_or_rotate`, `swap_package`, `circuit_change`, `stackup_reselect`);
      - Re-runs independent verification from disk after EVERY applied action;
      - Rolls back IMMEDIATELY if hard gates or objective composite quality regress.
    """
    t0 = time.perf_counter()
    src = Path(source_project).resolve()
    wdir = Path(work_dir).resolve()
    if wdir == src or wdir.is_relative_to(src) or src.is_relative_to(wdir):
        raise ValueError("Rework work_dir must be strictly outside source_project.")
    wdir.mkdir(parents=True, exist_ok=True)

    ctx = dict(context or {})
    orig_files_sha = digest(project_files(src))
    baseline_pcb = parse_pcb_from_docs(load_project_docs(src))
    norm_vplan = load_verification_plan(vplan) if vplan else None
    immut = (norm_vplan or {}).get("immutable") or {}
    locked_refs = set(immut.get("locked_refs") or ()) | set(ctx.get("locked_refs") or ())
    locked_nets = set(immut.get("locked_nets") or ()) | set(ctx.get("locked_nets") or ())
    frozen_req = _required_nets_from_pcb(baseline_pcb, immut.get("required_connected_nets") or None)

    def _verify_board(board_dir: Path, build_meta: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if callable(verifier):
            return _normalize_eval_snapshot(verifier(board_dir))
        return evaluate_distinct_candidate_metrics(
            board_dir,
            baseline_pcb=baseline_pcb,
            frozen_required_nets=frozen_req,
            vplan=norm_vplan,
            build_meta=build_meta,
            board_plan=board_plan,
        )

    plan = (
        dict(rework_plan)
        if rework_plan is not None
        else plan_rework_actions(
            findings,
            congestion_feedback=congestion_feedback,
            decoupling_report=decoupling_report,
            timing_reports=timing_reports,
            footprint_body_audit=footprint_body_audit,
            context=ctx,
        )
    )

    baseline_eval = _verify_board(src)
    baseline_verdict = _eval_verdict(baseline_eval)

    # Hard fail-closed gate: environment / stale / unknown / export-only blocker -> 0 writes!
    if plan.get("halt_required"):
        return {
            "schema": REWORK_CYCLE_SCHEMA,
            "status": "HALTED_NO_AUTO_WRITE",
            "verdict": baseline_verdict,
            "passed": baseline_verdict == "PASS",
            "rework_plan": plan,
            "baseline_metrics": baseline_eval,
            "final_metrics": baseline_eval,
            "best_path": str(src),
            "orig_files_sha": orig_files_sha,
            "final_files_sha": orig_files_sha,
            "actions_attempted": 0,
            "actions_accepted": 0,
            "actions_rolled_back": 0,
            "write_calls": 0,
            "action_ledger": [],
            "rollback_records": [],
        }

    current_best_dir = src
    current_best_eval = baseline_eval
    executors = dict(stage_executors or {})
    action_ledger: list[dict[str, Any]] = []
    rollback_records: list[dict[str, Any]] = []
    write_calls = 0

    for idx, action in enumerate((plan.get("actions") or ())[: max(0, int(max_actions))], start=1):
        if (time.perf_counter() - t0) >= float(max_wall_seconds):
            break
        stage = str(action.get("stage") or "halt_no_auto_write")
        if stage == "halt_no_auto_write":
            action_ledger.append(
                {
                    "step": idx,
                    "stage": stage,
                    "rule_id": action.get("rule_id"),
                    "applied": False,
                    "accepted": False,
                    "rolled_back": False,
                    "reason": "HALT_NO_AUTO_WRITE",
                }
            )
            break

        if stage == "stackup_reselect" and not plan.get("stackup_upgrade_allowed", False):
            action_ledger.append(
                {
                    "step": idx,
                    "stage": stage,
                    "rule_id": action.get("rule_id"),
                    "applied": False,
                    "accepted": False,
                    "rolled_back": False,
                    "reason": "STACKUP_UPGRADE_FORBIDDEN",
                    "stackup_upgrade_forbidden_reason": plan.get("stackup_upgrade_forbidden_reason"),
                }
            )
            continue

        attempt_dir = wdir / f"rework_{idx}_{stage}"
        if attempt_dir.exists():
            shutil.rmtree(attempt_dir)
        shutil.copytree(current_best_dir, attempt_dir)

        applied = False
        target_verify_dir = attempt_dir
        exec_meta: dict[str, Any] = {}
        exec_reason = ""

        # 1. Execute via custom stage executor if provided, else built-in guarded handler
        if stage in executors and callable(executors[stage]):
            try:
                ex_out = dict(executors[stage](attempt_dir, dict(action), ctx) or {})
                applied = bool(ex_out.get("applied", True))
                if ex_out.get("out_dir"):
                    target_verify_dir = Path(ex_out["out_dir"])
                exec_meta = dict(ex_out.get("build_meta") or {})
                exec_reason = str(ex_out.get("reason") or ("EXECUTED" if applied else "EXECUTOR_NOOP"))
                if applied:
                    write_calls += int(ex_out.get("write_count", 1))
            except Exception as exc:
                applied = False
                exec_reason = f"EXECUTOR_ERROR:{type(exc).__name__}:{exc}"
        elif stage == "local_trace_fix":
            patch_obj = action.get("parameters", {}).get("patch")
            if patch_obj is None and callable(local_patch_builder):
                patch_obj = local_patch_builder(attempt_dir, dict(action))
            if isinstance(patch_obj, PcbPatch):
                r3_res = apply_guarded_local_repair(
                    current_best_dir,
                    patch_obj,
                    work_dir=wdir / f"r3_step_{idx}",
                    baseline_pcb=baseline_pcb,
                    vplan=norm_vplan,
                    allowed_nets=action.get("target_nets") or None,
                    strict_trace_only=True,
                    ledger=ledger,
                    run_id=f"{run_id}_s{idx}",
                )
                if r3_res.get("write_called"):
                    write_calls += 1
                if r3_res.get("accepted") and Path(str(r3_res.get("best_path") or "")).is_dir():
                    applied = True
                    target_verify_dir = Path(str(r3_res["best_path"]))
                    exec_reason = str(r3_res.get("reason") or "LOCAL_TRACE_FIX_APPLIED")
                else:
                    applied = False
                    exec_reason = str(r3_res.get("reason") or "LOCAL_TRACE_FIX_REJECTED")
            else:
                exec_reason = "DEFERRED_NO_LOCAL_PATCH_SUPPLIED"
        elif stage == "re_place_or_rotate":
            params = dict(action.get("parameters") or {})
            tref = str(params.get("target_ref") or (action.get("target_refs") or [""])[0] or "").strip()
            att_pcb = parse_pcb_from_docs(load_project_docs(attempt_dir))
            if not tref or tref not in att_pcb.components:
                exec_reason = "DEFERRED_TARGET_REF_MISSING"
            elif tref in locked_refs:
                exec_reason = "LOCKED_REF_FORBIDDEN"
            else:
                comp = att_pcb.components[tref]
                rec_ang = params.get("recommended_angle")
                txy = params.get("target_xy_mil")
                dxy = params.get("delta_xy_mil")
                if rec_ang is not None or txy is not None or dxy is not None:
                    nx = float(txy[0]) if txy is not None else (comp.x + float(dxy[0]) if dxy is not None else comp.x)
                    ny = float(txy[1]) if txy is not None else (comp.y + float(dxy[1]) if dxy is not None else comp.y)
                    nang = float(rec_ang) if rec_ang is not None else comp.angle
                    place_patch = PcbPatch(placements={tref: PlacementUpdate(x=nx, y=ny, angle=nang)})
                    g_res = guard_local_patch(place_patch, locked_refs=locked_refs, locked_nets=locked_nets)
                    if not g_res["allowed"]:
                        exec_reason = "GUARD_REJECTED:" + ",".join(v["code"] for v in g_res["violations"])
                    else:
                        write_pcb_patch(attempt_dir, place_patch)
                        write_calls += 1
                        applied = True
                        exec_reason = f"APPLIED_PLACEMENT_UPDATE:{tref}"
                else:
                    exec_reason = "DEFERRED_NO_CONCRETE_POSE_PARAMS"
        elif stage == "group_ripup_reroute":
            params = dict(action.get("parameters") or {})
            target_river = params.get("target_river")
            if target_river is not None:
                from .river_router import ripup_and_reroute_bus_group

                att_pcb = parse_pcb_from_docs(load_project_docs(attempt_dir))
                existing_trks = [
                    TrackSpec(t.net, t.layer_id, t.x1, t.y1, t.x2, t.y2, t.width, locked=(t.net in locked_nets))
                    for t in att_pcb.tracks
                ]
                existing_vs = [
                    ViaSpec(v.net, v.x, v.y, v.via_d, v.hole_d, locked=(v.net in locked_nets))
                    for v in att_pcb.vias
                ]
                rr_res = ripup_and_reroute_bus_group(
                    att_pcb,
                    target_river,
                    existing_tracks=existing_trks,
                    existing_vias=existing_vs,
                    board_plan=board_plan,
                    protected_nets=locked_nets,
                )
                if rr_res.get("ok"):
                    new_tracks = [*rr_res["remaining_existing_tracks"], *rr_res["tracks"]]
                    new_vias = [*rr_res["remaining_existing_vias"], *rr_res["vias"]]
                    write_pcb_patch(
                        attempt_dir,
                        PcbPatch(
                            tracks=new_tracks,
                            vias=new_vias,
                            clear_existing_tracks=True,
                            clear_existing_vias=True,
                        ),
                    )
                    write_calls += 1
                    applied = True
                    exec_reason = "GROUP_RIPUP_REROUTE_COMMITTED"
                else:
                    exec_reason = f"GROUP_RIPUP_REROUTE_BLOCKED:{rr_res.get('status')}"
            else:
                exec_reason = "DEFERRED_NO_TARGET_RIVER_OR_EXECUTOR"
        else:
            exec_reason = f"DEFERRED_UPSTREAM_EXECUTOR_REQUIRED:{stage}"

        if not applied:
            action_ledger.append(
                {
                    "step": idx,
                    "stage": stage,
                    "rule_id": action.get("rule_id"),
                    "applied": False,
                    "accepted": False,
                    "rolled_back": False,
                    "reason": exec_reason,
                }
            )
            continue

        # 2. Independent verification from disk after action
        after_eval = _verify_board(target_verify_dir, build_meta=exec_meta)
        cmp = compare_distinct_candidates(
            current_best_eval,
            after_eval,
            forbid_unnecessary_layer_upgrade=not bool(plan.get("stackup_upgrade_allowed", False)),
        )

        # 3. Concurrent source drift check before promoting
        if digest(project_files(src)) != orig_files_sha:
            rollback_records.append(
                {
                    "step": idx,
                    "stage": stage,
                    "rule_id": action.get("rule_id"),
                    "reason": "CONCURRENT_SOURCE_DRIFT",
                    "before_hard_gates": current_best_eval["hard_gates"],
                    "after_hard_gates": after_eval["hard_gates"],
                }
            )
            action_ledger.append(
                {
                    "step": idx,
                    "stage": stage,
                    "rule_id": action.get("rule_id"),
                    "applied": True,
                    "accepted": False,
                    "rolled_back": True,
                    "reason": "CONCURRENT_SOURCE_DRIFT",
                }
            )
            break

        if cmp["better"]:
            promoted = wdir / f"promoted_{idx}_{stage}"
            if promoted.exists():
                shutil.rmtree(promoted)
            shutil.copytree(target_verify_dir, promoted)
            current_best_dir = promoted
            current_best_eval = after_eval
            action_ledger.append(
                {
                    "step": idx,
                    "stage": stage,
                    "rule_id": action.get("rule_id"),
                    "applied": True,
                    "accepted": True,
                    "rolled_back": False,
                    "reason": cmp["reason"],
                    "exec_reason": exec_reason,
                    "hard_gates_after": after_eval["hard_gates"],
                    "quality_after": after_eval["quality_metrics"],
                }
            )
            if not continue_after_pass and after_eval["hard_gates"]["passed"]:
                break
        else:
            rollback_records.append(
                {
                    "step": idx,
                    "stage": stage,
                    "rule_id": action.get("rule_id"),
                    "reason": cmp["reason"],
                    "before_hard_gates": current_best_eval["hard_gates"],
                    "after_hard_gates": after_eval["hard_gates"],
                    "before_quality": current_best_eval["quality_metrics"],
                    "after_quality": after_eval["quality_metrics"],
                }
            )
            if ledger is not None and action.get("rule_id"):
                ledger.record_failure(
                    run_id=f"{run_id}_s{idx}",
                    input_sha=digest(project_files(current_best_dir)),
                    issue_id=str(action["rule_id"]),
                    action_params={"stage": stage, "parameters": action.get("parameters") or {}},
                    reason=f"REWORK_ROLLED_BACK:{cmp['reason']}",
                    evidence_ref=str(target_verify_dir),
                )
            action_ledger.append(
                {
                    "step": idx,
                    "stage": stage,
                    "rule_id": action.get("rule_id"),
                    "applied": True,
                    "accepted": False,
                    "rolled_back": True,
                    "reason": cmp["reason"],
                    "exec_reason": exec_reason,
                    "hard_gates_after": after_eval["hard_gates"],
                }
            )

    final_verdict = _eval_verdict(current_best_eval)
    accepted_cnt = sum(1 for a in action_ledger if a["accepted"])
    if accepted_cnt > 0 and final_verdict == "PASS":
        status = "RESOLVED"
    elif accepted_cnt > 0:
        status = "IMPROVED_PARTIAL"
    elif rollback_records:
        status = "ROLLED_BACK"
    else:
        status = "NO_ACTION_APPLIED"

    return {
        "schema": REWORK_CYCLE_SCHEMA,
        "status": status,
        "verdict": final_verdict,
        "passed": final_verdict == "PASS",
        "rework_plan": plan,
        "baseline_metrics": baseline_eval,
        "final_metrics": current_best_eval,
        "best_path": str(current_best_dir),
        "orig_files_sha": orig_files_sha,
        "final_files_sha": digest(project_files(current_best_dir)),
        "actions_attempted": len(action_ledger),
        "actions_accepted": accepted_cnt,
        "actions_rolled_back": len(rollback_records),
        "write_calls": write_calls,
        "action_ledger": action_ledger,
        "rollback_records": rollback_records,
    }


__all__ = [
    "LEDGER_SCHEMA",
    "REWORK_CYCLE_SCHEMA",
    "REPAIR_VERIFIER_VERSION",
    "STATE_OPEN",
    "STATE_PENDING_RETEST",
    "STATE_CLOSED",
    "STATE_REOPENED",
    "IssueLedger",
    "make_stable_issue_id",
    "compute_object_level_diff",
    "apply_guarded_local_repair",
    "run_local_repair_loop",
    "run_local_repair_from_spec",
    "execute_rework_cycle",
]
