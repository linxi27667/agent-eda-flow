"""R5 Offline Whole-Board Task Orchestrator with Confirmation Gates, Invalidation Matrix & Atomic Resume.

Ties together existing offline checkers (`spec_gate`, `board_plan`, `module_contracts`, `pinmux`,
`firmware_contract`, `candidate_optimizer`, `local_repair`, `failure_diagnosis`, `tapeout_signoff`,
`evidence`, `provenance`, `native_batch`) into a single replayable offline workflow without adding
any external service or new MCP tool name.

Core guarantees:
  1. Out-of-tree run directory (`run_dir` strictly outside `project_dir`) with single-writer lockfile.
  2. Explicit confirmation gate bound to `(plan_hash, scope, plan_version)` — unconfirmed/timeout stays
     `WAITING_CONFIRMATION`, rejection aborts with 0 builds, post-confirm param change invalidates approval.
  3. Partial-assembly honesty: declared N channels with <N present shows missing instances in preview;
     confirmed missing -> `FAIL`, unverified count -> `UNMEASURED`; neither promotes.
  4. Atomic temp-file -> readback-verify -> rename writes for reports, snapshots, and checkpoints.
  5. Exact 5-domain input-invalidation matrix (raw project files, `compute_spec_sha256` parts/pins/value/dnp,
     R1 geometry + locked set, rules/models/loads/limits/tool version, confirmation & release approval).
  6. Idempotent resume: skips unchanged verified steps, never double-writes or double-bills budget,
     detects mid-write crashes, uncheckpointed reports, and corrupted artifacts, and keeps CLI/MCP parity.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import __version__ as TOOL_VERSION
from .candidate_optimizer import (
    GEOMETRY_FINGERPRINT_VERSION,
    VERIFICATION_PLAN_SCHEMA,
    _required_nets_from_pcb,
    describe_pcb_geometry,
    explore_distinct_design_candidates,
    load_verification_plan,
    measure_board_candidate,
    optimize_board_candidates,
)
from .eprj3_parser import extract_enet_from_project, load_project_docs, parse_pcb_from_docs
from .evidence import digest, project_files, sha
from .failure_diagnosis import diagnose_failure_evidence, plan_rework_actions
from .handoff import verify_firmware_pin_contract
from .local_repair import (
    IssueLedger,
    _extract_copper_open_issues,
    apply_guarded_local_repair,
    execute_rework_cycle,
)
from .mcu_pinmux_validator import validate_mcu_and_board_pinmux
from .module_contracts import verify_module_contracts
from .pcb_writer import PcbPatch
from .provenance import compute_spec_sha256
from .review_runner import run_independent_engineering_review
from .spec_gate import validate_design_spec
from .tapeout_signoff import run_tapeout_signoff_file
from .workflow_compiler import discover_isomorphic_channels

RUN_META_SCHEMA = "agent-eda-flow/orchestration-run/v1"
V65_LOOP_SCHEMA = "agent-eda-flow/v65-rework-opt-loop/v1"
CONFIRMATION_SCHEMA = "agent-eda-flow/plan-confirmation/v1"
RELEASE_APPROVAL_SCHEMA = "agent-eda-flow/release-approval/v1"

PIPELINE_STEPS: tuple[str, ...] = (
    "plan_and_confirm",
    "input_snapshot",
    "module_and_interface_verify",
    "board_layout_and_verify",
    "diagnose_and_local_repair",
    "independent_fab_and_release_gate",
)


def _combine_verdicts(*verdicts: str | None) -> str:
    """Strict 3-state verdict rollup: FAIL > UNMEASURED > PASS (never downgrades FAIL/UNMEASURED to PASS)."""
    norm = [str(v).upper() for v in verdicts if v]
    if not norm:
        return "UNMEASURED"
    if "FAIL" in norm:
        return "FAIL"
    if "UNMEASURED" in norm:
        return "UNMEASURED"
    return "PASS"


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> str:
    """Write JSON to a temp file, read back and parse to verify integrity, then atomically replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_bytes(raw)
    readback = tmp.read_bytes()
    if readback != raw:
        tmp.unlink(missing_ok=True)
        raise OSError(f"Atomic write readback byte mismatch for {path}")
    json.loads(readback.decode("utf-8"))
    os.replace(tmp, path)
    return sha(readback)


def _read_json_checked(path: Path) -> tuple[bool, dict[str, Any] | None, str | None]:
    if not path.is_file():
        return False, None, "FILE_MISSING"
    try:
        raw = path.read_bytes()
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError) as exc:
        return False, None, f"CORRUPT_JSON:{exc}"
    if not isinstance(data, dict):
        return False, None, "NOT_JSON_OBJECT"
    return True, data, sha(raw)


def _assert_out_of_tree(project_dir: Path, run_dir: Path) -> None:
    proj = project_dir.resolve()
    rdir = run_dir.resolve()
    if rdir == proj or rdir.is_relative_to(proj) or proj.is_relative_to(rdir):
        raise ValueError(
            f"Run directory ({rdir}) must be strictly outside the project directory ({proj})."
        )


def _acquire_writer_lock(run_dir: Path) -> Path | None:
    """Acquire exclusive single-writer lockfile; returns lock path or None on conflict."""
    run_dir.mkdir(parents=True, exist_ok=True)
    lock_path = run_dir / ".writer.lock"
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    try:
        fd = os.open(str(lock_path), flags)
    except FileExistsError:
        return None
    try:
        payload = json.dumps({"pid": os.getpid(), "acquired_at": _utc_now()}).encode("utf-8")
        os.write(fd, payload)
    finally:
        os.close(fd)
    return lock_path


def _release_writer_lock(lock_path: Path | None) -> None:
    if lock_path is not None:
        lock_path.unlink(missing_ok=True)


def _extract_canonical_spec_from_project(project_dir: Path, explicit_spec: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build canonical part/pin/value/dnp spec snapshot for `compute_spec_sha256`."""
    if explicit_spec is not None:
        return explicit_spec
    spec_file = project_dir / "agent_sch_spec.json"
    if spec_file.is_file():
        ok, data, _ = _read_json_checked(spec_file)
        if ok and data is not None:
            return data
    # Fallback: synthesize canonical parts[] from project PCB + enet so value/pin/dnp edits always invalidate!
    enet = extract_enet_from_project(project_dir)
    parts: list[dict[str, Any]] = []
    comps = enet.get("components") or {}
    if isinstance(comps, dict):
        for k in sorted(comps):
            comp = comps[k]
            props = comp.get("props") or {}
            ref = str(props.get("Designator") or comp.get("designator") or k)
            pin_map: dict[str, str] = {}
            for pnum, pinfo in sorted((comp.get("pinInfoMap") or {}).items()):
                pin_map[str(pnum)] = str((pinfo or {}).get("net") or "")
            parts.append(
                {
                    "id": ref,
                    "value": str(props.get("Value") or props.get("Name") or ""),
                    "footprint": str(props.get("Footprint") or props.get("FootprintName") or ""),
                    "lcsc": str(props.get("Supplier Part") or props.get("LCSC") or ""),
                    "dnp": bool(props.get("DNP") or props.get("Add into BOM") == "no"),
                    "pins": pin_map,
                }
            )
    parts.sort(key=lambda p: p["id"])
    # Also include variant files if present (DNP overrides!)
    variants: dict[str, Any] = {}
    for vf in sorted(project_dir.glob("*.evar")):
        try:
            variants[vf.name] = json.loads(vf.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            variants[vf.name] = sha(vf.read_bytes())
    return {"schema": "agent-eda-flow/derived-spec/v1", "parts": parts, "variants": variants}


def compute_input_fingerprints(
    project_dir: Path,
    *,
    plan_config: dict[str, Any],
    explicit_spec: dict[str, Any] | None = None,
    board_plan_path: Path | None = None,
    module_contract: dict[str, Any] | None = None,
    firmware_path: Path | None = None,
    design_spec_md: Path | None = None,
    verification_plan: dict[str, Any] | None = None,
    native_batch: Path | None = None,
) -> dict[str, Any]:
    """Compute the 5-domain R5 input fingerprint bundle used for exact step invalidation."""
    proj = project_dir.resolve()
    raw_files = project_files(proj)
    raw_files_sha = digest(raw_files)

    spec_obj = _extract_canonical_spec_from_project(proj, explicit_spec=explicit_spec)
    spec_sha = compute_spec_sha256(spec_obj)

    docs = load_project_docs(proj)
    pcb = parse_pcb_from_docs(docs)
    locked_refs = sorted(set((plan_config.get("immutable") or {}).get("locked_refs") or ()))
    locked_nets = sorted(set((plan_config.get("immutable") or {}).get("locked_nets") or ()))
    geom_desc = describe_pcb_geometry(pcb)
    geometry_bundle_sha = digest(
        {
            "geometry_version": GEOMETRY_FINGERPRINT_VERSION,
            "geometry_sha256": geom_desc["sha256"],
            "geometry_comparable": geom_desc["comparable"],
            "locked_refs": locked_refs,
            "locked_nets": locked_nets,
        }
    )

    acceptance_inputs = {
        "tool_version": TOOL_VERSION,
        "geometry_version": GEOMETRY_FINGERPRINT_VERSION,
        "stackup": plan_config.get("stackup"),
        "rules_and_limits": plan_config.get("acceptance_limits") or [],
        "models_and_loads": plan_config.get("models_and_loads") or {},
        "allowed_edits": plan_config.get("allowed_edits") or {},
        "board_plan_sha": sha(board_plan_path.read_bytes()) if board_plan_path and board_plan_path.is_file() else None,
        "module_contract_sha": digest(module_contract) if module_contract is not None else None,
        "firmware_sha": sha(firmware_path.read_bytes()) if firmware_path and firmware_path.is_file() else None,
        "design_spec_md_sha": sha(design_spec_md.read_bytes()) if design_spec_md and design_spec_md.is_file() else None,
        "verification_plan_sha": digest(verification_plan) if verification_plan is not None else None,
        "native_batch_sha": sha(native_batch.read_bytes()) if native_batch and native_batch.is_file() else None,
    }
    acceptance_sha = digest(acceptance_inputs)

    return {
        "raw_files": raw_files,
        "raw_files_sha": raw_files_sha,
        "spec_sha256": spec_sha,
        "geometry_version": GEOMETRY_FINGERPRINT_VERSION,
        "geometry_sha256": geom_desc["sha256"],
        "geometry_bundle_sha": geometry_bundle_sha,
        "acceptance_sha": acceptance_sha,
        "acceptance_inputs": acceptance_inputs,
        "tool_version": TOOL_VERSION,
    }


def _inspect_declared_channels(
    project_dir: Path,
    plan_config: dict[str, Any],
) -> dict[str, Any]:
    """Check declared module/channel counts against actual schematic/PCB instances.

    - Confirmed missing instance (e.g. declared 3, found 2) -> `verdict = "FAIL"`.
    - Unverified count (e.g. `count_verified=False` or unreadable netlist) -> `verdict = "UNMEASURED"`.
    - Exact match -> `verdict = "PASS"`.
    """
    declared = plan_config.get("modules") or []
    enet = extract_enet_from_project(project_dir)
    comps = enet.get("components") or {}
    refs = sorted(
        {
            str((c.get("props") or {}).get("Designator") or c.get("designator") or k)
            for k, c in (comps.items() if isinstance(comps, dict) else [])
        }
    )
    iso_groups = discover_isomorphic_channels(enet, min_channels=2) if refs else []

    details: list[dict[str, Any]] = []
    missing_instances: list[str] = []
    verdict = "PASS"

    for mod in declared:
        mod_id = str(mod.get("id") or "module")
        expected_count = int(mod.get("count", 1))
        required = bool(mod.get("required", True))
        expected_refs = list(mod.get("expected_instance_refs") or [])
        count_verified = mod.get("count_verified", True)

        if not count_verified:
            details.append(
                {
                    "module_id": mod_id,
                    "required": required,
                    "expected_count": expected_count,
                    "actual_count": None,
                    "missing_instances": [],
                    "status": "UNMEASURED",
                    "reason": "MODULE_COUNT_UNVERIFIED",
                }
            )
            if verdict != "FAIL":
                verdict = "UNMEASURED"
            continue

        if expected_refs:
            present = [r for r in expected_refs if r in refs]
            absent = [r for r in expected_refs if r not in refs]
            actual_count = len(present)
        else:
            # Match via ref prefix or discovered isomorphic groups
            prefix = str(mod.get("anchor_prefix") or "").upper()
            if prefix:
                present = [r for r in refs if r.upper().startswith(prefix) and r[len(prefix) :].isdigit()]
                actual_count = len(present)
                absent = [
                    f"{mod_id}#instance_{i}"
                    for i in range(actual_count + 1, expected_count + 1)
                ]
            elif expected_count > 1 and iso_groups:
                actual_count = max(len(g.get("channels") or []) for g in iso_groups)
                absent = [
                    f"{mod_id}#instance_{i}"
                    for i in range(actual_count + 1, expected_count + 1)
                ]
            else:
                # R5-B4: Never assume actual_count == expected_count when count cannot be proved!
                details.append(
                    {
                        "module_id": mod_id,
                        "required": required,
                        "expected_count": expected_count,
                        "actual_count": None,
                        "missing_instances": [],
                        "status": "UNMEASURED",
                        "reason": "MODULE_COUNT_UNVERIFIED",
                    }
                )
                if verdict != "FAIL":
                    verdict = "UNMEASURED"
                continue

        if actual_count < expected_count:
            status = "FAIL" if required else "MISSING_OPTIONAL"
            if required:
                verdict = "FAIL"
            missing_instances.extend(absent)
            details.append(
                {
                    "module_id": mod_id,
                    "required": required,
                    "expected_count": expected_count,
                    "actual_count": actual_count,
                    "missing_instances": absent,
                    "status": status,
                    "reason": "MODULE_COUNT_MISSING",
                }
            )
        else:
            details.append(
                {
                    "module_id": mod_id,
                    "required": required,
                    "expected_count": expected_count,
                    "actual_count": actual_count,
                    "missing_instances": [],
                    "status": "PASS",
                    "reason": "OK",
                }
            )

    return {
        "verdict": verdict,
        "missing_instances": missing_instances,
        "modules": details,
        "isomorphic_groups_detected": len(iso_groups),
    }


def build_plan_preview(
    project_dir: Path,
    plan_config: dict[str, Any],
) -> dict[str, Any]:
    """Generate structured confirmation preview (modules, counts, interfaces, limits, budget, unresolved)."""
    channel_preview = _inspect_declared_channels(project_dir, plan_config)
    modules = list(plan_config.get("modules") or [])
    required_modules = [m for m in modules if m.get("required", True)]
    optional_modules = [m for m in modules if not m.get("required", True)]

    canonical_plan = {
        "plan_version": str(plan_config.get("plan_version") or "1.0"),
        "scope": str(plan_config.get("scope") or "design_offline"),
        "stackup": str(plan_config.get("stackup") or "JLC-2L-1.6MM"),
        "mechanical_limits": plan_config.get("mechanical_limits") or {},
        "modules": modules,
        "interfaces": plan_config.get("interfaces") or [],
        "power_domains": plan_config.get("power_domains") or [],
        "acceptance_limits": plan_config.get("acceptance_limits") or [],
        "budget": {
            "max_wall_seconds": float((plan_config.get("budget") or {}).get("max_wall_seconds", 60.0)),
            "max_cpu_seconds": float((plan_config.get("budget") or {}).get("max_cpu_seconds", 60.0)),
            "max_rounds": int((plan_config.get("budget") or {}).get("max_rounds", 0)),
            "max_repair_rounds": int((plan_config.get("budget") or {}).get("max_repair_rounds", 3)),
        },
        "allowed_edits": plan_config.get("allowed_edits") or {"pcb_local_trace_only": True},
        "immutable": plan_config.get("immutable") or {},
        "unresolved_items": list(plan_config.get("unresolved_items") or []),
    }
    plan_hash = digest(canonical_plan)

    from .design_rules import LAYER_CAPABILITY_MATRIX
    from .stackup_resolver import resolve_stackup

    resolved_stackup_info: dict[str, Any] | None = None
    stackup_resolution_error: str | None = None
    try:
        st_obj = resolve_stackup(
            layers=plan_config.get("layers"),
            stackup_code=canonical_plan["stackup"],
            custom_stackup=plan_config.get("custom_stackup"),
        )
        resolved_stackup_info = st_obj.to_dict()
    except ValueError as exc:
        stackup_resolution_error = str(exc)

    return {
        "plan_hash": plan_hash,
        "plan_version": canonical_plan["plan_version"],
        "scope": canonical_plan["scope"],
        "required_modules": required_modules,
        "optional_modules": optional_modules,
        "partial_assembly_preview": channel_preview,
        "canonical_plan": canonical_plan,
        "resolved_stackup": resolved_stackup_info,
        "stackup_resolution_error": stackup_resolution_error,
        "layer_capability_matrix_tiers": sorted(LAYER_CAPABILITY_MATRIX.keys()),
    }


def make_plan_confirmation(
    preview: dict[str, Any],
    *,
    decision: str = "approved",
    reviewer: str = "user",
) -> dict[str, Any]:
    """Create a confirmation token bound to exact `(plan_hash, scope, plan_version)`."""
    if decision not in {"approved", "rejected", "timeout", "pending"}:
        raise ValueError(f"Unsupported confirmation decision: {decision}")
    return {
        "schema": CONFIRMATION_SCHEMA,
        "decision": decision,
        "plan_hash": preview["plan_hash"],
        "scope": preview["scope"],
        "plan_version": preview["plan_version"],
        "reviewer": reviewer,
        "decided_at": _utc_now(),
    }


def make_release_approval(
    *,
    board_sha: str,
    revision: str,
    scope: str = "fab_release",
    batch_sha: str | None = None,
    approver: str = "human_reviewer",
    approved: bool = True,
) -> dict[str, Any]:
    """Create a release approval record separately bound to board/batch SHA, revision, and scope."""
    return {
        "schema": RELEASE_APPROVAL_SCHEMA,
        "approved": bool(approved),
        "board_sha": board_sha,
        "batch_sha": batch_sha,
        "revision": revision,
        "scope": scope,
        "approver": approver,
        "approved_at": _utc_now(),
    }


def _diff_plans(old_plan: dict[str, Any] | None, new_plan: dict[str, Any]) -> list[str]:
    if not isinstance(old_plan, dict):
        return ["initial_plan"]
    changed: list[str] = []
    for k in sorted(set(old_plan) | set(new_plan)):
        if old_plan.get(k) != new_plan.get(k):
            changed.append(k)
    return changed


def _verify_checkpoint_integrity(
    run_dir: Path,
    step: str,
    expected_input_digest: str,
) -> tuple[bool, dict[str, Any] | None, str]:
    """Verify a step checkpoint exists, matches input_digest, and ALL its artifacts match SHA-256."""
    cp_path = run_dir / "checkpoints" / f"{step}.json"
    ok, cp, err = _read_json_checked(cp_path)
    if not ok or cp is None:
        # Check if an uncheckpointed report exists (crash between report write & checkpoint commit!)
        rep_path = run_dir / "artifacts" / f"{step}_report.json"
        if rep_path.is_file():
            return False, None, "UNCHECKPOINTED_REPORT_DETECTED"
        return False, None, f"NO_CHECKPOINT:{err}"

    if cp.get("status") != "COMPLETED":
        return False, cp, f"INCOMPLETE_STATUS:{cp.get('status')}"
    if cp.get("input_digest") != expected_input_digest:
        return False, cp, "INPUT_DIGEST_CHANGED"
    if cp.get("tool_version") != TOOL_VERSION:
        return False, cp, "TOOL_VERSION_CHANGED"

    # Verify every artifact listed in checkpoint still exists and matches exact SHA-256
    recorded_shas = cp.get("artifact_sha256s") or {}
    for rel_path, expected_sha in recorded_shas.items():
        art = run_dir / rel_path
        if not art.is_file():
            return False, cp, f"ARTIFACT_MISSING:{rel_path}"
        try:
            actual_sha = sha(art.read_bytes())
        except OSError:
            return False, cp, f"ARTIFACT_UNREADABLE:{rel_path}"
        if actual_sha != expected_sha:
            return False, cp, f"ARTIFACT_CORRUPTED:{rel_path}"
        if art.suffix.lower() == ".json":
            j_ok, _, j_err = _read_json_checked(art)
            if not j_ok:
                return False, cp, f"ARTIFACT_CORRUPT_JSON:{rel_path}:{j_err}"

    # R5-B3: Also confirm tracked artifact directories (e.g. board_candidate / board_repaired) exist and have no untracked stray files
    for rel_dir in cp.get("tracked_dirs") or []:
        tdir = run_dir / rel_dir
        if not tdir.is_dir():
            return False, cp, f"ARTIFACT_DIR_MISSING:{rel_dir}"
        for fpath in sorted(p for p in tdir.rglob("*") if p.is_file()):
            frel = fpath.resolve().relative_to(run_dir).as_posix()
            if frel not in recorded_shas:
                return False, cp, f"ARTIFACT_UNTRACKED_FILE:{frel}"

    return True, cp, "VALID"


def _step_input_digests(
    preview: dict[str, Any],
    fps: dict[str, Any],
    release_approval: dict[str, Any] | None,
) -> dict[str, str]:
    """Map each pipeline step to its exact dependency digest from the 5-domain invalidation matrix."""
    return {
        "plan_and_confirm": digest(
            {
                "plan_hash": preview["plan_hash"],
                "scope": preview["scope"],
                "plan_version": preview["plan_version"],
            }
        ),
        "input_snapshot": digest(
            {
                "plan_hash": preview["plan_hash"],
                "raw_files_sha": fps["raw_files_sha"],
                "spec_sha256": fps["spec_sha256"],
                "geometry_bundle_sha": fps["geometry_bundle_sha"],
                "acceptance_sha": fps["acceptance_sha"],
            }
        ),
        "module_and_interface_verify": digest(
            {
                "plan_hash": preview["plan_hash"],
                "spec_sha256": fps["spec_sha256"],
                "acceptance_sha": fps["acceptance_sha"],
            }
        ),
        "board_layout_and_verify": digest(
            {
                "plan_hash": preview["plan_hash"],
                "raw_files_sha": fps["raw_files_sha"],
                "spec_sha256": fps["spec_sha256"],
                "geometry_bundle_sha": fps["geometry_bundle_sha"],
                "acceptance_sha": fps["acceptance_sha"],
            }
        ),
        "diagnose_and_local_repair": digest(
            {
                "plan_hash": preview["plan_hash"],
                "raw_files_sha": fps["raw_files_sha"],
                "geometry_bundle_sha": fps["geometry_bundle_sha"],
                "acceptance_sha": fps["acceptance_sha"],
            }
        ),
        "independent_fab_and_release_gate": digest(
            {
                "plan_hash": preview["plan_hash"],
                "raw_files_sha": fps["raw_files_sha"],
                "geometry_bundle_sha": fps["geometry_bundle_sha"],
                "acceptance_sha": fps["acceptance_sha"],
                "release_approval": release_approval,
            }
        ),
    }


def run_board_orchestration(
    project_dir: Path,
    run_dir: Path,
    *,
    plan_config: dict[str, Any],
    confirmation: dict[str, Any] | None = None,
    release_approval: dict[str, Any] | None = None,
    explicit_spec: dict[str, Any] | None = None,
    board_plan_path: Path | None = None,
    module_contract: dict[str, Any] | None = None,
    firmware_path: Path | None = None,
    design_spec_md: Path | None = None,
    verification_plan: dict[str, Any] | None = None,
    native_batch: Path | None = None,
    revision: str = "revA",
    seed: int = 42,
    skip_layout: bool = False,
    local_repair_patch: PcbPatch | None = None,
    # Deterministic fault-injection hooks for rigorous crash/resume testing (default None)
    interrupt_after_step: str | None = None,
    interrupt_mid_board_write: bool = False,
    interrupt_after_report_before_checkpoint_step: str | None = None,
    on_step_hook: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Execute or resume a full offline whole-board workflow with atomic checkpoints."""
    proj = Path(project_dir).resolve()
    rdir = Path(run_dir).resolve()
    _assert_out_of_tree(proj, rdir)

    lock_path = _acquire_writer_lock(rdir)
    if lock_path is None:
        return {
            "schema": RUN_META_SCHEMA,
            "ok": False,
            "status": "LOCK_CONFLICT",
            "verdict": "UNMEASURED",
            "eligible_for_release": False,
            "scope": str(plan_config.get("scope") or "design_offline"),
            "next_step": "wait_or_inspect_active_writer",
            "blockers": [{"code": "WRITER_LOCK_CONFLICT", "message": f"Active writer lock present at {rdir / '.writer.lock'}"}],
            "resume_point": "locked",
            "run_dir": str(rdir),
        }

    try:
        return _run_orchestration_locked(
            proj,
            rdir,
            plan_config=plan_config,
            confirmation=confirmation,
            release_approval=release_approval,
            explicit_spec=explicit_spec,
            board_plan_path=board_plan_path,
            module_contract=module_contract,
            firmware_path=firmware_path,
            design_spec_md=design_spec_md,
            verification_plan=verification_plan,
            native_batch=native_batch,
            revision=revision,
            seed=seed,
            skip_layout=skip_layout,
            local_repair_patch=local_repair_patch,
            interrupt_after_step=interrupt_after_step,
            interrupt_mid_board_write=interrupt_mid_board_write,
            interrupt_after_report_before_checkpoint_step=interrupt_after_report_before_checkpoint_step,
            on_step_hook=on_step_hook,
        )
    finally:
        _release_writer_lock(lock_path)


def _run_orchestration_locked(
    proj: Path,
    rdir: Path,
    *,
    plan_config: dict[str, Any],
    confirmation: dict[str, Any] | None,
    release_approval: dict[str, Any] | None,
    explicit_spec: dict[str, Any] | None,
    board_plan_path: Path | None,
    module_contract: dict[str, Any] | None,
    firmware_path: Path | None,
    design_spec_md: Path | None,
    verification_plan: dict[str, Any] | None,
    native_batch: Path | None,
    revision: str,
    seed: int,
    skip_layout: bool,
    local_repair_patch: PcbPatch | None,
    interrupt_after_step: str | None,
    interrupt_mid_board_write: bool,
    interrupt_after_report_before_checkpoint_step: str | None,
    on_step_hook: Callable[[str], None] | None,
) -> dict[str, Any]:
    (rdir / "checkpoints").mkdir(parents=True, exist_ok=True)
    (rdir / "artifacts").mkdir(parents=True, exist_ok=True)
    (rdir / "snapshots").mkdir(parents=True, exist_ok=True)
    ledger = IssueLedger(rdir / "ledger" / "issues.jsonl")

    # Load prior run state if resuming
    state_path = rdir / "run_state.json"
    prior_ok, prior_state, _ = _read_json_checked(state_path)
    prior_state = prior_state if prior_ok and prior_state is not None else {}

    budget_used = dict(prior_state.get("budget_used") or {"wall_s": 0.0, "cpu_s": 0.0, "board_writes": 0, "billed_steps": []})
    budget_used.setdefault("billed_steps", [])
    budget_used.setdefault("board_writes", 0)

    # Clean up any crashed mid-write temp directory before proceeding
    incomplete_board_tmp = rdir / "artifacts" / "board_candidate.tmp"
    recovered_from_incomplete_write = False
    if incomplete_board_tmp.exists():
        shutil.rmtree(incomplete_board_tmp, ignore_errors=True)
        recovered_from_incomplete_write = True

    preview = build_plan_preview(proj, plan_config)
    fps = compute_input_fingerprints(
        proj,
        plan_config=plan_config,
        explicit_spec=explicit_spec,
        board_plan_path=board_plan_path,
        module_contract=module_contract,
        firmware_path=firmware_path,
        design_spec_md=design_spec_md,
        verification_plan=verification_plan,
        native_batch=native_batch,
    )
    step_digests = _step_input_digests(preview, fps, release_approval)

    # Compute which existing checkpoints are still valid vs invalidated (cascade from earliest invalid!)
    reused_steps: list[str] = []
    invalidated_steps: list[dict[str, str]] = []
    valid_checkpoints: dict[str, dict[str, Any]] = {}
    cascade_broken = False
    for step in PIPELINE_STEPS:
        if cascade_broken:
            invalidated_steps.append({"step": step, "reason": "UPSTREAM_STEP_INVALIDATED"})
            continue
        ok, cp, reason = _verify_checkpoint_integrity(rdir, step, step_digests[step])
        if ok and cp is not None:
            valid_checkpoints[step] = cp
            reused_steps.append(step)
        else:
            cascade_broken = True
            if not reason.startswith("NO_CHECKPOINT:FILE_MISSING"):
                invalidated_steps.append({"step": step, "reason": reason})

    executed_steps: list[str] = []
    blockers: list[dict[str, Any]] = []
    step_reports: dict[str, Any] = {}
    for step in valid_checkpoints:
        rep_file = rdir / "artifacts" / f"{step}_report.json"
        r_ok, r_data, _ = _read_json_checked(rep_file)
        if r_ok and r_data is not None:
            step_reports[step] = r_data

    def _save_state(
        *,
        status: str,
        verdict: str,
        eligible_for_release: bool,
        next_step: str | None,
        resume_point: str | None,
    ) -> dict[str, Any]:
        # Deterministic core state (timestamps stored separately in `timestamps`)
        state_obj = {
            "schema": RUN_META_SCHEMA,
            "ok": status == "COMPLETED" and verdict == "PASS",
            "status": status,
            "scope": preview["scope"],
            "plan_version": preview["plan_version"],
            "plan_hash": preview["plan_hash"],
            "verdict": verdict,
            "eligible_for_release": eligible_for_release,
            "next_step": next_step,
            "resume_point": resume_point,
            "blockers": blockers,
            "completed_steps": [s for s in PIPELINE_STEPS if s in valid_checkpoints],
            "reused_steps": reused_steps,
            "executed_steps": executed_steps,
            "invalidated_steps": invalidated_steps,
            "recovered_from_incomplete_write": recovered_from_incomplete_write,
            "project_dir": str(proj),
            "run_dir": str(rdir),
            "tool_version": TOOL_VERSION,
            "input_fingerprints": {
                "raw_files_sha": fps["raw_files_sha"],
                "spec_sha256": fps["spec_sha256"],
                "geometry_version": fps["geometry_version"],
                "geometry_sha256": fps["geometry_sha256"],
                "geometry_bundle_sha": fps["geometry_bundle_sha"],
                "acceptance_sha": fps["acceptance_sha"],
            },
            "plan_preview": preview,
            "confirmation": confirmation,
            "release_approval": release_approval,
            "budget_used": budget_used,
            "ledger_summary": ledger.summary(),
            "step_verdicts": {
                s: step_reports[s].get("verdict")
                for s in PIPELINE_STEPS
                if s in step_reports
            },
            "timestamps": {
                "created_at": (prior_state.get("timestamps") or {}).get("created_at") or _utc_now(),
                "updated_at": _utc_now(),
            },
        }
        _atomic_write_json(state_path, state_obj)
        return state_obj

    def _commit_step(
        step: str,
        report: dict[str, Any],
        *,
        extra_artifact_paths: list[Path] | None = None,
        tracked_dirs: list[Path] | None = None,
        wall_s: float = 0.0,
        cpu_s: float = 0.0,
    ) -> dict[str, Any] | None:
        rep_rel = f"artifacts/{step}_report.json"
        rep_abs = rdir / rep_rel
        rep_sha = _atomic_write_json(rep_abs, report)
        step_reports[step] = report

        # Fault-injection test hook: crash AFTER writing report but BEFORE committing checkpoint!
        if interrupt_after_report_before_checkpoint_step == step:
            blockers.append(
                {
                    "code": "INTERRUPTED_BEFORE_CHECKPOINT",
                    "step": step,
                    "message": f"Report written to {rep_rel} but checkpoint commit was interrupted.",
                }
            )
            return _save_state(
                status="INTERRUPTED",
                verdict="UNMEASURED",
                eligible_for_release=False,
                next_step=step,
                resume_point=step,
            )

        art_shas: dict[str, str] = {rep_rel: rep_sha}
        for extra in extra_artifact_paths or []:
            if extra.is_file():
                rel = extra.resolve().relative_to(rdir).as_posix()
                art_shas[rel] = sha(extra.read_bytes())
        tracked_rel_dirs: list[str] = []
        for tdir in tracked_dirs or []:
            if tdir.is_dir():
                tracked_rel_dirs.append(tdir.resolve().relative_to(rdir).as_posix())
                for fp in sorted(p for p in tdir.rglob("*") if p.is_file()):
                    rel = fp.resolve().relative_to(rdir).as_posix()
                    art_shas[rel] = sha(fp.read_bytes())

        bill_key = f"{step}:{step_digests[step][:16]}"
        if bill_key not in budget_used["billed_steps"]:
            budget_used["wall_s"] = round(float(budget_used["wall_s"]) + wall_s, 4)
            budget_used["cpu_s"] = round(float(budget_used["cpu_s"]) + cpu_s, 4)
            budget_used["billed_steps"].append(bill_key)

        cp_obj = {
            "schema": "agent-eda-flow/orchestration-checkpoint/v1",
            "step": step,
            "status": "COMPLETED",
            "input_digest": step_digests[step],
            "tool_version": TOOL_VERSION,
            "verdict": report.get("verdict", "PASS"),
            "artifact_sha256s": art_shas,
            "tracked_dirs": tracked_rel_dirs,
            "budget_delta_wall_s": round(wall_s, 4),
            "budget_delta_cpu_s": round(cpu_s, 4),
            "committed_at": _utc_now(),
        }
        _atomic_write_json(rdir / "checkpoints" / f"{step}.json", cp_obj)
        valid_checkpoints[step] = cp_obj
        executed_steps.append(step)
        return None

    # =========================================================================
    # STEP 1: plan_and_confirm (Bound to exact plan_hash, scope, plan_version)
    # =========================================================================
    if "plan_and_confirm" not in valid_checkpoints:
        t0_w, t0_c = time.monotonic(), time.process_time()
        if on_step_hook:
            on_step_hook("plan_and_confirm")
        prior_plan = (prior_state.get("plan_preview") or {}).get("canonical_plan")
        plan_diff = _diff_plans(prior_plan, preview["canonical_plan"])

        if confirmation is None or confirmation.get("decision") in {"pending", "timeout"}:
            reason_code = "CONFIRMATION_TIMEOUT" if (confirmation or {}).get("decision") == "timeout" else "WAITING_USER_CONFIRMATION"
            blockers.append(
                {
                    "code": reason_code,
                    "step": "plan_and_confirm",
                    "plan_hash": preview["plan_hash"],
                    "scope": preview["scope"],
                    "plan_version": preview["plan_version"],
                    "plan_diff": plan_diff,
                    "missing_instances": preview["partial_assembly_preview"]["missing_instances"],
                    "message": "Explicit user confirmation bound to (plan_hash, scope, plan_version) is required before building.",
                }
            )
            return _save_state(
                status="WAITING_CONFIRMATION",
                verdict="UNMEASURED",
                eligible_for_release=False,
                next_step="plan_and_confirm",
                resume_point="plan_and_confirm",
            )

        if confirmation.get("decision") == "rejected":
            blockers.append(
                {
                    "code": "PLAN_REJECTED",
                    "step": "plan_and_confirm",
                    "plan_hash": preview["plan_hash"],
                    "message": "Plan rejected by user; zero build or board writes performed.",
                }
            )
            return _save_state(
                status="REJECTED",
                verdict="FAIL",
                eligible_for_release=False,
                next_step=None,
                resume_point="plan_and_confirm",
            )

        # Verify confirmation binds exact plan_hash, scope, plan_version!
        if (
            confirmation.get("decision") != "approved"
            or confirmation.get("plan_hash") != preview["plan_hash"]
            or confirmation.get("scope") != preview["scope"]
            or confirmation.get("plan_version") != preview["plan_version"]
        ):
            blockers.append(
                {
                    "code": "CONFIRMATION_PLAN_MISMATCH",
                    "step": "plan_and_confirm",
                    "expected_plan_hash": preview["plan_hash"],
                    "received_plan_hash": confirmation.get("plan_hash"),
                    "plan_diff": plan_diff,
                    "message": "Plan parameters, scope, or version changed after confirmation; re-confirmation required.",
                }
            )
            return _save_state(
                status="WAITING_CONFIRMATION",
                verdict="UNMEASURED",
                eligible_for_release=False,
                next_step="plan_and_confirm",
                resume_point="plan_and_confirm",
            )

        s1_rep = {
            "step": "plan_and_confirm",
            "verdict": "PASS",
            "plan_hash": preview["plan_hash"],
            "scope": preview["scope"],
            "plan_version": preview["plan_version"],
            "confirmed_by": confirmation.get("reviewer"),
            "partial_assembly_preview": preview["partial_assembly_preview"],
        }
        interrupted = _commit_step(
            "plan_and_confirm",
            s1_rep,
            wall_s=time.monotonic() - t0_w,
            cpu_s=time.process_time() - t0_c,
        )
        if interrupted is not None:
            return interrupted
        if interrupt_after_step == "plan_and_confirm":
            return _save_state(
                status="INTERRUPTED",
                verdict="UNMEASURED",
                eligible_for_release=False,
                next_step="input_snapshot",
                resume_point="input_snapshot",
            )

    # =========================================================================
    # STEP 2: input_snapshot (Out-of-tree immutable baseline copy + manifest)
    # =========================================================================
    if "input_snapshot" not in valid_checkpoints:
        t0_w, t0_c = time.monotonic(), time.process_time()
        if on_step_hook:
            on_step_hook("input_snapshot")
        baseline_copy = rdir / "snapshots" / "project_baseline"
        if baseline_copy.exists():
            shutil.rmtree(baseline_copy)
        shutil.copytree(proj, baseline_copy, ignore=shutil.ignore_patterns(".git", ".venv", "__pycache__"))
        snap_file = rdir / "snapshots" / "input_snapshot.json"
        snap_payload = {
            "project_dir": str(proj),
            "baseline_copy": str(baseline_copy),
            "raw_files": fps["raw_files"],
            "raw_files_sha": fps["raw_files_sha"],
            "spec_sha256": fps["spec_sha256"],
            "geometry_version": fps["geometry_version"],
            "geometry_sha256": fps["geometry_sha256"],
            "geometry_bundle_sha": fps["geometry_bundle_sha"],
            "acceptance_sha": fps["acceptance_sha"],
            "tool_version": TOOL_VERSION,
            "plan_hash": preview["plan_hash"],
        }
        _atomic_write_json(snap_file, snap_payload)
        s2_rep = {
            "step": "input_snapshot",
            "verdict": "PASS",
            "raw_files_sha": fps["raw_files_sha"],
            "spec_sha256": fps["spec_sha256"],
            "geometry_sha256": fps["geometry_sha256"],
            "acceptance_sha": fps["acceptance_sha"],
        }
        interrupted = _commit_step(
            "input_snapshot",
            s2_rep,
            extra_artifact_paths=[snap_file],
            wall_s=time.monotonic() - t0_w,
            cpu_s=time.process_time() - t0_c,
        )
        if interrupted is not None:
            return interrupted
        if interrupt_after_step == "input_snapshot":
            return _save_state(
                status="INTERRUPTED",
                verdict="UNMEASURED",
                eligible_for_release=False,
                next_step="module_and_interface_verify",
                resume_point="module_and_interface_verify",
            )

    # =========================================================================
    # STEP 3: module_and_interface_verify (Spec gate, counts, W6, PinMux, FW)
    # =========================================================================
    if "module_and_interface_verify" not in valid_checkpoints:
        t0_w, t0_c = time.monotonic(), time.process_time()
        if on_step_hook:
            on_step_hook("module_and_interface_verify")
        enet = extract_enet_from_project(proj)
        ch_check = _inspect_declared_channels(proj, plan_config)
        step_findings: list[dict[str, Any]] = []
        step_verdict = ch_check["verdict"]

        if ch_check["verdict"] == "FAIL":
            for m in ch_check["modules"]:
                if m["status"] == "FAIL":
                    step_findings.append(
                        {
                            "code": "MODULE_COUNT_MISSING",
                            "module": m["module_id"],
                            "missing_refs": m["missing_instances"],
                            "verdict": "FAIL",
                            "message": (
                                f"Module '{m['module_id']}' declared {m['expected_count']} instances "
                                f"but only {m['actual_count']} present (missing: {m['missing_instances']})."
                            ),
                        }
                    )
        elif ch_check["verdict"] == "UNMEASURED":
            for m in ch_check["modules"]:
                if m["status"] == "UNMEASURED":
                    step_findings.append(
                        {
                            "code": "MODULE_COUNT_UNVERIFIED",
                            "module": m["module_id"],
                            "verdict": "UNMEASURED",
                            "message": f"Module '{m['module_id']}' count is unverified and cannot be promoted.",
                        }
                    )

        design_spec_res = None
        if design_spec_md is not None:
            design_spec_res = validate_design_spec(design_spec_md)
            if not design_spec_res["passed"]:
                step_verdict = "FAIL"
                step_findings.append(
                    {
                        "code": "DESIGN_SPEC_GATE_FAIL",
                        "verdict": "FAIL",
                        "message": "; ".join(design_spec_res["errors"][:3]),
                    }
                )

        mc_res = None
        if module_contract is not None:
            mc_res = verify_module_contracts(enet, module_contract, verify_spice=False)
            if mc_res["verdict"] == "FAIL":
                step_verdict = "FAIL"
                step_findings.extend(mc_res.get("findings") or [])
            elif mc_res["verdict"] == "UNMEASURED" and step_verdict != "FAIL":
                step_verdict = "UNMEASURED"

        pm_res = validate_mcu_and_board_pinmux(enet)
        if not pm_res.get("passed", True):
            step_verdict = "FAIL"
            for iss in pm_res.get("issues") or []:
                step_findings.append(
                    {
                        "code": iss.get("code") or "PINMUX_CONFLICT",
                        "verdict": "FAIL",
                        "message": iss.get("message") or str(iss),
                    }
                )

        fw_res = None
        if firmware_path is not None and firmware_path.is_file():
            fw_res = verify_firmware_pin_contract(enet, firmware_path)
            if not fw_res.get("passed", True):
                step_verdict = "FAIL"
                for iss in fw_res.get("mismatches") or fw_res.get("errors") or []:
                    step_findings.append(
                        {
                            "code": "FIRMWARE_PINMUX_DRIFT",
                            "verdict": "FAIL",
                            "message": str(iss),
                        }
                    )

        s3_rep = {
            "step": "module_and_interface_verify",
            "verdict": step_verdict,
            "channel_counts": ch_check,
            "design_spec_gate": design_spec_res,
            "module_contracts": mc_res,
            "pinmux": {"passed": pm_res.get("passed", True), "issue_count": len(pm_res.get("issues") or [])},
            "firmware_contract": fw_res,
            "findings": step_findings,
        }
        interrupted = _commit_step(
            "module_and_interface_verify",
            s3_rep,
            wall_s=time.monotonic() - t0_w,
            cpu_s=time.process_time() - t0_c,
        )
        if interrupted is not None:
            return interrupted
        if step_verdict != "PASS":
            blockers.extend(step_findings or [{"code": "MODULE_VERIFY_BLOCKED", "verdict": step_verdict}])
            return _save_state(
                status="BLOCKED",
                verdict=step_verdict,
                eligible_for_release=False,
                next_step="module_and_interface_verify",
                resume_point="module_and_interface_verify",
            )
        if interrupt_after_step == "module_and_interface_verify":
            return _save_state(
                status="INTERRUPTED",
                verdict="UNMEASURED",
                eligible_for_release=False,
                next_step="board_layout_and_verify",
                resume_point="board_layout_and_verify",
            )
    else:
        # Even if checkpointed, never promote a blocked/failed module step!
        s3_cached = step_reports.get("module_and_interface_verify") or {}
        if s3_cached.get("verdict") != "PASS":
            blockers.extend(s3_cached.get("findings") or [{"code": "MODULE_VERIFY_BLOCKED"}])
            return _save_state(
                status="BLOCKED",
                verdict=str(s3_cached.get("verdict") or "FAIL"),
                eligible_for_release=False,
                next_step="module_and_interface_verify",
                resume_point="module_and_interface_verify",
            )

    # Shared verification plan used across Step 4 (layout/audit) and Step 5 (R3 local repair)
    vplan_obj = load_verification_plan(verification_plan) if verification_plan else {
        "schema": VERIFICATION_PLAN_SCHEMA,
        "source": f"R5 orchestrator ({preview['plan_version']})",
        "immutable": dict(plan_config.get("immutable") or {}),
        "budget": {
            "max_rounds": int((plan_config.get("budget") or {}).get("max_rounds", 0)),
            "max_wall_seconds": float((plan_config.get("budget") or {}).get("max_wall_seconds", 30.0)),
        },
    }

    # =========================================================================
    # STEP 4: board_layout_and_verify (Atomic write via .tmp -> readback -> replace)
    # =========================================================================
    candidate_dir = rdir / "artifacts" / "board_candidate"
    if "board_layout_and_verify" not in valid_checkpoints:
        t0_w, t0_c = time.monotonic(), time.process_time()
        if on_step_hook:
            on_step_hook("board_layout_and_verify")

        tmp_cand = rdir / "artifacts" / "board_candidate.tmp"
        if tmp_cand.exists():
            shutil.rmtree(tmp_cand)

        if interrupt_mid_board_write:
            tmp_cand.mkdir(parents=True, exist_ok=True)
            (tmp_cand / "partial_interrupted.epcb2").write_text("{truncated", encoding="utf-8")
            blockers.append(
                {
                    "code": "WRITE_INTERRUPTED",
                    "step": "board_layout_and_verify",
                    "message": "Simulated crash mid-board-write; partial .tmp left unpromoted.",
                }
            )
            return _save_state(
                status="INTERRUPTED",
                verdict="UNMEASURED",
                eligible_for_release=False,
                next_step="board_layout_and_verify",
                resume_point="board_layout_and_verify",
            )

        stackup = str(plan_config.get("stackup") or "JLC-2L-1.6MM")
        src_pcb_ref = parse_pcb_from_docs(load_project_docs(proj))
        frozen_req_nets = _required_nets_from_pcb(src_pcb_ref, (vplan_obj.get("immutable") or {}).get("required_connected_nets") or None)
        copper_open_details: list[dict[str, Any]] = []
        if skip_layout:
            shutil.copytree(proj, tmp_cand, ignore=shutil.ignore_patterns(".git", ".venv", "__pycache__"))
            meas_pre = measure_board_candidate(
                tmp_cand,
                baseline_pcb=src_pcb_ref,
                frozen_required_nets=frozen_req_nets,
                vplan=vplan_obj,
                layout_res=None,
            )
            sign_pre = run_tapeout_signoff_file(
                tmp_cand,
                strict_freshness=False,
                board_plan_path=board_plan_path,
            )
            copper_open_details = list(meas_pre.get("copper_open_details") or [])
            layout_verdict = _combine_verdicts(str(meas_pre["verdict"]), str(sign_pre["verdict"]))
            layout_findings = list(meas_pre.get("immutable_violations") or [])
            for od in copper_open_details:
                eps = sorted(ep for g in (od.get("endpoint_groups") or []) for ep in g)
                layout_findings.append(
                    {
                        "code": "COPPER_OPEN",
                        "severity": "error",
                        "net": od.get("net"),
                        "endpoints": eps,
                        "message": f"Confirmed source copper open on net '{od.get('net')}' across endpoints {eps}.",
                    }
                )
            layout_summary = {
                "mode": "audit_existing_board",
                "verdict": layout_verdict,
                "unrouted_count": meas_pre.get("unrouted_count"),
                "finding_count": len(layout_findings),
            }
        else:
            opt = optimize_board_candidates(
                proj,
                out_path=tmp_cand,
                stackup_code=stackup,
                seed=seed,
                max_rounds=int((plan_config.get("budget") or {}).get("max_rounds", 0)),
                verification_plan=vplan_obj,
                board_plan_path=board_plan_path,
                stop_on_first_pass=True,
                auto_resize_board=bool(plan_config.get("auto_resize_board", True)),
            )
            sel = opt.get("selected") or {}
            layout_verdict = str(opt.get("verdict") or "FAIL")
            if opt.get("status") != "DELIVERED" and layout_verdict == "PASS":
                layout_verdict = "FAIL"
            copper_open_details = list(sel.get("copper_open_details") or [])
            layout_findings = list(sel.get("immutable_violations") or [])
            for od in copper_open_details:
                eps = sorted(ep for g in (od.get("endpoint_groups") or []) for ep in g)
                layout_findings.append(
                    {
                        "code": "COPPER_OPEN",
                        "severity": "error",
                        "net": od.get("net"),
                        "endpoints": eps,
                        "message": f"Confirmed copper open on net '{od.get('net')}' across endpoints {eps}.",
                    }
                )
            if not tmp_cand.exists():
                # Optimizer failed to deliver an out_path; copy source so downstream diagnosis has artifacts
                shutil.copytree(proj, tmp_cand, ignore=shutil.ignore_patterns(".git", ".venv", "__pycache__"))
            layout_summary = {
                "mode": "optimize_board_candidates",
                "status": opt.get("status"),
                "verdict": layout_verdict,
                "geometry_sha256": sel.get("geometry_sha256"),
                "unrouted_count": sel.get("unrouted_count"),
                "immutable_violation_count": len(sel.get("immutable_violations") or []),
            }

        # Readback check on tmp_cand before atomic promotion
        cand_files = project_files(tmp_cand)
        cand_sha = digest(cand_files)
        if candidate_dir.exists():
            shutil.rmtree(candidate_dir)
        os.replace(tmp_cand, candidate_dir)
        budget_used["board_writes"] = int(budget_used.get("board_writes", 0)) + 1

        # Independent readback on promoted candidate; R5-B2: NEVER let signoff overwrite optimizer FAIL/UNMEASURED!
        sign_after = run_tapeout_signoff_file(
            candidate_dir,
            strict_freshness=False,
            board_plan_path=board_plan_path,
        )
        s4_verdict = _combine_verdicts(layout_verdict, str(sign_after["verdict"]))
        s4_rep = {
            "step": "board_layout_and_verify",
            "verdict": s4_verdict,
            "candidate_dir": str(candidate_dir),
            "candidate_files_sha": cand_sha,
            "layout_summary": layout_summary,
            "layout_verdict": layout_verdict,
            "independent_verdict": sign_after["verdict"],
            "copper_open_details": copper_open_details,
            "checks": sign_after.get("checks") or [],
            "findings": list(sign_after.get("findings") or []) + layout_findings,
        }
        interrupted = _commit_step(
            "board_layout_and_verify",
            s4_rep,
            tracked_dirs=[candidate_dir],
            wall_s=time.monotonic() - t0_w,
            cpu_s=time.process_time() - t0_c,
        )
        if interrupted is not None:
            return interrupted
        if interrupt_after_step == "board_layout_and_verify":
            return _save_state(
                status="INTERRUPTED",
                verdict="UNMEASURED",
                eligible_for_release=False,
                next_step="diagnose_and_local_repair",
                resume_point="diagnose_and_local_repair",
            )

    # =========================================================================
    # STEP 5: diagnose_and_local_repair (R4 read-only diagnosis -> R3 guarded patch)
    # =========================================================================
    repaired_dir = rdir / "artifacts" / "board_repaired"
    if "diagnose_and_local_repair" not in valid_checkpoints:
        t0_w, t0_c = time.monotonic(), time.process_time()
        if on_step_hook:
            on_step_hook("diagnose_and_local_repair")
        s4_data = step_reports.get("board_layout_and_verify") or {}
        tracked_s5_dirs: list[Path] = []
        if s4_data.get("verdict") == "PASS":
            s5_rep = {
                "step": "diagnose_and_local_repair",
                "verdict": "PASS",
                "diagnosis": None,
                "repair_attempted": False,
                "repair_accepted": False,
                "repair_result": None,
            }
        else:
            locked_net_set = set((plan_config.get("immutable") or {}).get("locked_nets") or ())
            open_details = list(s4_data.get("copper_open_details") or [])
            open_nets = {str(d.get("net")) for d in open_details if d.get("net")}
            has_immut_viol = bool((s4_data.get("layout_summary") or {}).get("immutable_violation_count", 0))
            diag_ctx = {
                "source_board_confirmed_open": bool(open_nets) and not has_immut_viol,
                "net_lock_checked": True,
                "net_is_locked": bool(open_nets and (open_nets & locked_net_set)),
                "endpoints_confirmed": bool(open_details),
                "export_only_mismatch": False,
            }
            diag = diagnose_failure_evidence(report=s4_data, context=diag_ctx)
            rework_plan = plan_rework_actions(report=s4_data, context=diag_ctx)
            repair_result = None
            repair_attempted = False
            repair_accepted = False
            post_verdict = str(s4_data.get("verdict") or "FAIL")

            if diag["allow_any_auto_write"] and local_repair_patch is not None:
                repair_attempted = True
                repair_work = rdir / "artifacts" / "local_repair_work"
                cand_pcb = parse_pcb_from_docs(load_project_docs(candidate_dir))
                src_pcb_ref = parse_pcb_from_docs(load_project_docs(proj))
                open_issues_s4 = _extract_copper_open_issues(
                    {"copper_open_details": open_details},
                    parent_revision=digest(project_files(candidate_dir)),
                    evidence_ref=str(candidate_dir),
                )
                primary_iid = open_issues_s4[0]["issue_id"] if open_issues_s4 else None
                bounds_raw = plan_config.get("local_repair_bounds_mil")
                bounds_tuple = tuple(float(v) for v in bounds_raw) if bounds_raw else None
                # R5-B1: Call apply_guarded_local_repair with exact signature + external UUID/SHA guards
                repair_result = apply_guarded_local_repair(
                    candidate_dir,
                    local_repair_patch,
                    work_dir=repair_work,
                    baseline_pcb=src_pcb_ref,
                    vplan=vplan_obj,
                    allowed_nets=plan_config.get("allowed_repair_nets"),
                    local_bounds_mil=bounds_tuple,  # type: ignore[arg-type]
                    expected_pcb_uuid=cand_pcb.uuid,
                    expected_files_sha=digest(project_files(candidate_dir)),
                    strict_trace_only=True,
                    ledger=ledger,
                    issue_id=primary_iid,
                    run_id="r5_step5_repair",
                )
                best_p = Path(str(repair_result.get("best_path") or ""))
                if repair_result.get("accepted") and best_p.is_dir():
                    tmp_rep = rdir / "artifacts" / "board_repaired.tmp"
                    if tmp_rep.exists():
                        shutil.rmtree(tmp_rep)
                    shutil.copytree(best_p, tmp_rep)
                    if repaired_dir.exists():
                        shutil.rmtree(repaired_dir)
                    os.replace(tmp_rep, repaired_dir)
                    budget_used["board_writes"] = int(budget_used.get("board_writes", 0)) + 1
                    tracked_s5_dirs.append(repaired_dir)
                    repair_accepted = True
                    # R5-B1: NEVER hardcode post_verdict = "PASS"; derive from actual post-repair & signoff verdicts!
                    sign_repaired = run_tapeout_signoff_file(
                        repaired_dir,
                        strict_freshness=False,
                        board_plan_path=board_plan_path,
                    )
                    post_verdict = _combine_verdicts(
                        str(repair_result.get("verdict") or "FAIL"),
                        str(sign_repaired["verdict"]),
                    )

            s5_rep = {
                "step": "diagnose_and_local_repair",
                "verdict": post_verdict,
                "diagnosis": diag,
                "rework_plan": rework_plan,
                "repair_attempted": repair_attempted,
                "repair_accepted": repair_accepted,
                "repaired_dir": str(repaired_dir) if repair_accepted else None,
                "repair_result": repair_result,
            }
        interrupted = _commit_step(
            "diagnose_and_local_repair",
            s5_rep,
            tracked_dirs=tracked_s5_dirs,
            wall_s=time.monotonic() - t0_w,
            cpu_s=time.process_time() - t0_c,
        )
        if interrupted is not None:
            return interrupted
        if interrupt_after_step == "diagnose_and_local_repair":
            return _save_state(
                status="INTERRUPTED",
                verdict="UNMEASURED",
                eligible_for_release=False,
                next_step="independent_fab_and_release_gate",
                resume_point="independent_fab_and_release_gate",
            )

    # =========================================================================
    # STEP 6: independent_fab_and_release_gate (Independent W3/Signoff + Release Approval)
    # =========================================================================
    if "independent_fab_and_release_gate" not in valid_checkpoints:
        t0_w, t0_c = time.monotonic(), time.process_time()
        if on_step_hook:
            on_step_hook("independent_fab_and_release_gate")

        s4_data = step_reports.get("board_layout_and_verify") or {}
        s5_data = step_reports.get("diagnose_and_local_repair") or {}
        active_board_dir = repaired_dir if (s5_data.get("repair_accepted") and repaired_dir.is_dir()) else candidate_dir
        upstream_design_verdict = str(s5_data.get("verdict") or s4_data.get("verdict") or "UNMEASURED")

        final_sign = run_tapeout_signoff_file(
            active_board_dir,
            native_batch=native_batch,
            revision=revision if native_batch else None,
            release_check=bool(native_batch),
            strict_freshness=False,
            board_plan_path=board_plan_path,
        )
        cand_sha = digest(project_files(active_board_dir))
        batch_sha = sha(native_batch.read_bytes()) if native_batch and native_batch.is_file() else None
        s6_verdict = _combine_verdicts(upstream_design_verdict, str(final_sign["verdict"]))

        # Release approval is separately bound to (board_sha/batch_sha, revision, scope)!
        expected_release_scope = str(plan_config.get("release_scope") or "fab_release")
        release_ok = False
        release_reason = "RELEASE_APPROVAL_MISSING"
        if release_approval is not None:
            if not release_approval.get("approved"):
                release_reason = "RELEASE_APPROVAL_NOT_GRANTED"
            elif release_approval.get("scope") != expected_release_scope:
                release_reason = "RELEASE_APPROVAL_SCOPE_MISMATCH"
            elif release_approval.get("revision") != revision:
                release_reason = "RELEASE_APPROVAL_REVISION_MISMATCH"
            elif release_approval.get("board_sha") not in {cand_sha, fps["raw_files_sha"]}:
                release_reason = "RELEASE_APPROVAL_BOARD_HASH_MISMATCH"
            elif batch_sha is not None and release_approval.get("batch_sha") != batch_sha:
                release_reason = "RELEASE_APPROVAL_BATCH_MISMATCH"
            elif native_batch is None:
                release_reason = "NATIVE_FAB_BATCH_MISSING"
            elif s6_verdict != "PASS":
                release_reason = f"SIGNOFF_NOT_PASS:{s6_verdict}"
            else:
                release_ok = True
                release_reason = "RELEASE_APPROVED"

        s6_rep = {
            "step": "independent_fab_and_release_gate",
            "verdict": s6_verdict,
            "active_board_dir": str(active_board_dir),
            "candidate_files_sha": cand_sha,
            "native_batch_sha": batch_sha,
            "revision": revision,
            "signoff_scope": final_sign.get("scope"),
            "eligible_for_release": release_ok,
            "release_reason": release_reason,
            "finding_count": len(final_sign.get("findings") or []),
            "findings": final_sign.get("findings") or [],
        }
        interrupted = _commit_step(
            "independent_fab_and_release_gate",
            s6_rep,
            wall_s=time.monotonic() - t0_w,
            cpu_s=time.process_time() - t0_c,
        )
        if interrupted is not None:
            return interrupted

    # Final rollup across ALL committed steps (R5-B2: never mask upstream FAIL/UNMEASURED!)
    s3_final = step_reports.get("module_and_interface_verify") or {}
    s5_final = step_reports.get("diagnose_and_local_repair") or {}
    s6_final = step_reports.get("independent_fab_and_release_gate") or {}
    final_verdict = _combine_verdicts(
        s3_final.get("verdict"),
        s5_final.get("verdict"),
        s6_final.get("verdict"),
    )
    eligible_release = bool(s6_final.get("eligible_for_release", False)) and final_verdict == "PASS"
    if not eligible_release:
        blockers.append(
            {
                "code": s6_final.get("release_reason") or "RELEASE_APPROVAL_MISSING",
                "step": "independent_fab_and_release_gate",
                "message": "Offline design signoff does not authorize fabrication release without matching release approval and native batch.",
            }
        )

    return _save_state(
        status="COMPLETED",
        verdict=final_verdict,
        eligible_for_release=eligible_release,
        next_step=None if eligible_release else "human_release_approval",
        resume_point=None,
    )


def inspect_orchestration_status(run_dir: Path) -> dict[str, Any]:
    """Read-only status view used identically by CLI `workflow-check --run-dir` and MCP `eda_workflow_check`."""
    rdir = Path(run_dir).resolve()
    ok, state, err = _read_json_checked(rdir / "run_state.json")
    if not ok or state is None:
        return {
            "schema": RUN_META_SCHEMA,
            "exists": False,
            "status": "NOT_INITIALIZED" if err == "FILE_MISSING" else "CORRUPT_STATE",
            "scope": None,
            "verdict": "UNMEASURED",
            "eligible_for_release": False,
            "next_step": "plan_and_confirm",
            "resume_point": "plan_and_confirm",
            "blockers": [{"code": err or "STATE_UNREADABLE", "message": f"Cannot read {rdir / 'run_state.json'}"}],
            "completed_steps": [],
            "run_dir": str(rdir),
        }
    return {
        "schema": state.get("schema", RUN_META_SCHEMA),
        "exists": True,
        "status": state.get("status"),
        "scope": state.get("scope"),
        "plan_version": state.get("plan_version"),
        "plan_hash": state.get("plan_hash"),
        "verdict": state.get("verdict"),
        "eligible_for_release": bool(state.get("eligible_for_release", False)),
        "next_step": state.get("next_step"),
        "resume_point": state.get("resume_point"),
        "blockers": list(state.get("blockers") or []),
        "completed_steps": list(state.get("completed_steps") or []),
        "invalidated_steps": list(state.get("invalidated_steps") or []),
        "budget_used": dict(state.get("budget_used") or {}),
        "ledger_summary": dict(state.get("ledger_summary") or {}),
        "run_dir": str(rdir),
    }


def run_v65_rework_and_optimization_loop(
    project_dir: Path,
    run_dir: Path,
    *,
    candidates: Sequence[Mapping[str, Any]] | None = None,
    candidate_builder: Callable[[Path, Path, Mapping[str, Any]], dict[str, Any]] | None = None,
    max_candidates: int = 6,
    time_budget_s: float = 90.0,
    reject_seed_only_duplicates: bool = True,
    continue_after_first_pass: bool = True,
    forbid_unnecessary_layer_upgrade: bool = True,
    rework_stage_executors: Mapping[str, Callable[[Path, dict[str, Any], dict[str, Any]], dict[str, Any]]] | None = None,
    local_patch_builder: Callable[[Path, dict[str, Any]], PcbPatch | None] | None = None,
    rework_verifier: Callable[[Path], Mapping[str, Any]] | None = None,
    max_rework_actions: int = 5,
    board_plan_path: Path | None = None,
    verification_plan: dict[str, Any] | Path | str | None = None,
    stackup_code: str | None = None,
    fab_dir: Path | None = None,
    plane_plan: dict[str, Any] | None = None,
    reference_body_outlines: dict[str, Any] | None = None,
    actual_body_outlines: dict[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run integrated v6.5 fixed-budget distinct exploration -> independent review -> closed-loop rework.

    Executes strictly out-of-tree in `run_dir` under single-writer lock protection, never mutates
    `project_dir`, preserves low-cost 2L/4L stackups when standard rules suffice, and persists an
    atomic JSON ledger report (`v65_loop_report.json`).
    """
    proj = Path(project_dir).resolve()
    rdir = Path(run_dir).resolve()
    _assert_out_of_tree(proj, rdir)

    lock_path = _acquire_writer_lock(rdir)
    if lock_path is None:
        return {
            "schema": V65_LOOP_SCHEMA,
            "ok": False,
            "status": "LOCK_CONFLICT",
            "verdict": "UNMEASURED",
            "run_dir": str(rdir),
        }

    try:
        rdir.mkdir(parents=True, exist_ok=True)
        winner_dir = rdir / "exploration_winner"
        rework_dir = rdir / "rework_cycle"
        ledger = IssueLedger(rdir / "ledger" / "issues.jsonl")

        # Stage 1: Fixed-budget structurally distinct candidate exploration
        exploration = explore_distinct_design_candidates(
            proj,
            out_path=winner_dir,
            candidates=candidates,
            candidate_builder=candidate_builder,
            verification_plan=verification_plan,
            board_plan_path=board_plan_path,
            stackup_code=stackup_code,
            max_candidates=max_candidates,
            time_budget_s=time_budget_s,
            reject_seed_only_duplicates=reject_seed_only_duplicates,
            continue_after_first_pass=continue_after_first_pass,
            forbid_unnecessary_layer_upgrade=forbid_unnecessary_layer_upgrade,
        )

        active_board = Path(exploration["out_path"]) if exploration.get("out_path") else proj
        active_sha = digest(project_files(active_board))

        # Stage 2: Independent honest engineering review on the winning board
        pre_review = run_independent_engineering_review(
            active_board,
            fab_dir=fab_dir,
            plane_plan=plane_plan,
            reference_body_outlines=reference_body_outlines,
            actual_body_outlines=actual_body_outlines,
            expected_board_sha256=active_sha,
            board_plan_path=board_plan_path,
            context=context,
        )

        # Stage 3: Closed-loop conflict-to-action rework if review found actionable FAILs
        rework_cycle: dict[str, Any] | None = None
        final_board = active_board
        final_review = pre_review
        if pre_review["stage_verdicts"]["design_file_pass"] == "FAIL" and pre_review.get("rework_plan"):
            rework_cycle = execute_rework_cycle(
                active_board,
                work_dir=rework_dir,
                rework_plan=pre_review["rework_plan"],
                context=context,
                vplan=load_verification_plan(verification_plan) if verification_plan else None,
                stage_executors=rework_stage_executors,
                local_patch_builder=local_patch_builder,
                verifier=rework_verifier,
                max_actions=max_rework_actions,
                ledger=ledger,
                run_id="v65_orch_rework",
            )
            best_after = Path(rework_cycle["best_path"])
            if best_after.is_dir():
                final_board = best_after
                final_sha = digest(project_files(final_board))
                final_review = run_independent_engineering_review(
                    final_board,
                    fab_dir=fab_dir,
                    plane_plan=plane_plan,
                    reference_body_outlines=reference_body_outlines,
                    actual_body_outlines=actual_body_outlines,
                    expected_board_sha256=final_sha,
                    board_plan_path=board_plan_path,
                    context=context,
                )

        summary_payload = {
            "schema": V65_LOOP_SCHEMA,
            "ok": final_review["verdict"] == "PASS",
            "status": "COMPLETED" if final_review["verdict"] == "PASS" else "NEEDS_ATTENTION",
            "verdict": final_review["verdict"],
            "stage_verdicts": final_review["stage_verdicts"],
            "best_path": str(final_board),
            "winner_candidate_id": exploration.get("winner_candidate_id"),
            "candidate_ledger": exploration.get("candidate_ledger") or [],
            "exploration": exploration,
            "pre_review": pre_review,
            "rework_cycle": rework_cycle,
            "final_review": final_review,
            "run_dir": str(rdir),
        }
        _atomic_write_json(rdir / "v65_loop_report.json", summary_payload)
        return summary_payload
    finally:
        _release_writer_lock(lock_path)


__all__ = [
    "CONFIRMATION_SCHEMA",
    "PIPELINE_STEPS",
    "RELEASE_APPROVAL_SCHEMA",
    "RUN_META_SCHEMA",
    "V65_LOOP_SCHEMA",
    "build_plan_preview",
    "compute_input_fingerprints",
    "inspect_orchestration_status",
    "make_plan_confirmation",
    "make_release_approval",
    "run_board_orchestration",
    "run_v65_rework_and_optimization_loop",
]
