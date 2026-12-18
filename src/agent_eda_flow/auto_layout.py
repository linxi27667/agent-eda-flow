"""One-Click Closed-Loop Autonomous PCB Layout Compiler (`agent-eda auto-layout` / MCP `eda_auto_layout`).

Executes the complete Principal-Hardware-Engineer physical implementation pipeline in one deterministic pass:
  1. Stackup SI Field Profile (`build_stackup_design_profile`: `50Ω` CPWG/Microstrip, `90Ω` USB, `100Ω` ETH/CAN);
  2. Pin-Rotation-Aware (`0°/90°/180°/270°`) SA Auto-Placer + Collinear `Connector -> Fuse/TVS -> IC` Chains
     + 220VAC Creepage Moat + AN2867/SLVA477 Keepout Synthesis (`run_pcb_place_file`);
  3. Stackup-Width Steiner `45° Octilinear` A* (or headless `Freerouting 2.5.0`) + `135°` Diff Trombone Length Tuning
     + Post-Route `>=8 mil` Dam Dog-Bone Fanouts + `EP` Thermal Vias + 4-Layer `POUR` Zones (`run_pcb_route_file`);
  4. Courtyard-Aware 8-Slot Zero-Overlap Silkscreen Solver (`run_pcb_silk_file`);
  5. Full Sign-Off Verification: 10-Gate Industrial 4-Layer PCB Auditor + IPC-2152 Power-Integrity / IR-Drop Audit
     + Official `easyeda-eprj3` 4-Gate DRC (`validate/erc/lint-layout/drc` when `.eprj3` folder) + Annotated SVG & iBOM!
"""

from __future__ import annotations

import json
import math
import shutil
import tempfile
from pathlib import Path
from typing import Any
from zipfile import BadZipFile

from .board_plan import BoardPlan, load_board_plan, verify_board_plan
from .eprj3_bridge import run_eprj3_script, run_full_eprj3_gates
from .eprj3_parser import ParsedPcb, load_project_docs, parse_pcb_from_docs
from .evidence import digest, project_files
from .ibom import export_ibom_html
from .native_board import run_native_board_action, verify_gerber_archive
from .pcb_audit import audit_pcb_file
from .pcb_placer import run_pcb_place_file, run_pcb_silk_file
from .pcb_router import run_pcb_route_file
from .pcb_writer import PcbPatch, write_pcb_patch
from .provenance import check_artifact_freshness, record_build_provenance
from .si_pi_engine import audit_pcb_power_integrity, build_stackup_design_profile
from .signoff_engine import run_ground_stitch_file
from .verdict import check, decide


def run_autonomous_layout(
    project_path: Path,
    *,
    out_path: Path | None = None,
    stackup_code: str | None = None,
    engine: str = "builtin",
    grid_mil: float = 15.0,
    seed: int = 42,
    auto_resize_board: bool = True,
    svg_out: Path | None = None,
    ibom_out: Path | None = None,
    freerouting_jar: Path | None = None,
    board_plan_path: Path | None = None,
    native_verify: bool = False,
    with_ground_stitch: bool = False,
    compact: bool = False,
    dual_side: bool = False,
    corner_radius_mil: float = 0.0,
) -> dict[str, Any]:
    """Compile an unplaced/unrouted `.eprj3` folder, `.epcb2`, or `.epro2` into a fully placed, routed, poured & DRC-verified board."""
    from .quality_gate import audit_project_quality

    design_quality = audit_project_quality(project_path)
    if design_quality is not None and not design_quality["ok"]:
        return {"ok": False, "stage": "design-quality", "design_quality": design_quality}
    if design_quality is not None and board_plan_path is None:
        return {"ok": False, "stage": "board-plan", "error": "Datasheet-profile auto-layout requires a BoardPlan"}
    src = project_path.resolve()
    if src.is_file() and src.suffix.lower() == ".eprj3":
        src = src.parent

    if board_plan_path is not None:
        board_plan = load_board_plan(board_plan_path)
        if stackup_code is not None and stackup_code != board_plan.stackup:
            raise ValueError(
                f"Requested stackup {stackup_code} disagrees with board plan {board_plan.stackup}"
            )
        if engine not in {"builtin", "hybrid", "freerouting"}:
            raise ValueError(
                "Board-plan routing requires engine 'builtin', 'hybrid', or 'freerouting' (when nets list is empty)"
            )
        return _run_board_plan(
            src,
            out_path,
            board_plan,
            grid_mil,
            seed,
            svg_out,
            ibom_out,
            native_verify=native_verify,
            engine=engine,
            freerouting_jar=freerouting_jar,
            with_ground_stitch=with_ground_stitch,
            compact=compact,
            dual_side=dual_side,
            corner_radius_mil=corner_radius_mil,
        )
    if native_verify:
        raise ValueError("Native verification requires a board plan")

    work_target = out_path.resolve() if out_path is not None else src
    eff_stackup = stackup_code or "JLC04161H-7628"
    if src.is_dir() and work_target.suffix.lower() != ".epcb2":
        if work_target != src:
            if work_target.exists():
                shutil.rmtree(work_target)
            shutil.copytree(src, work_target)
        with tempfile.TemporaryDirectory(
            prefix=".eda-auto-snap-", dir=work_target.parent
        ) as snap_tmp:
            snap_dir = Path(snap_tmp) / "src"
            shutil.copytree(src, snap_dir)
            place_res = run_pcb_place_file(
                work_target,
                out_path=None,
                seed=seed,
                auto_resize_board=auto_resize_board,
                compact=compact,
                dual_side=dual_side,
                corner_radius_mil=corner_radius_mil,
            )
            result = _route_and_verify(
                work_target,
                place_res,
                eff_stackup,
                grid_mil,
                engine=engine,
                freerouting_jar=freerouting_jar,
                with_ground_stitch=with_ground_stitch,
            )
            if not result["ok"]:
                def _nonplan_rank(res: dict[str, Any]) -> tuple[bool, int, int]:
                    unrouted = len(res["routing"].get("unrouted") or [])
                    drc = (res["signoff"].get("eprj3_gates") or {}).get("drc")
                    drc_score = drc.get("score") if isinstance(drc, dict) else None
                    return (not res["ok"], unrouted, -(drc_score or 0))

                best_rank = _nonplan_rank(result)
                best_dir: Path | None = None
                best_res = result
                fallback_candidates = [
                    (seed, max(1.0, grid_mil * 0.8)),
                    (seed + 1, grid_mil),
                    (seed + 1, max(1.0, grid_mil * 0.8)),
                ]
                for idx, (cand_seed, cand_grid) in enumerate(dict.fromkeys(fallback_candidates)):
                    if (cand_seed, cand_grid) == (seed, grid_mil):
                        continue
                    attempt_dir = Path(snap_tmp) / f"attempt-{idx + 1}"
                    shutil.copytree(snap_dir, attempt_dir)
                    cand_place = run_pcb_place_file(
                        attempt_dir,
                        out_path=None,
                        seed=cand_seed,
                        auto_resize_board=auto_resize_board,
                        compact=compact,
                        dual_side=dual_side,
                        corner_radius_mil=corner_radius_mil,
                    )
                    cand_res = _route_and_verify(
                        attempt_dir,
                        cand_place,
                        eff_stackup,
                        cand_grid,
                        engine=engine,
                        freerouting_jar=freerouting_jar,
                        with_ground_stitch=with_ground_stitch,
                    )
                    cand_rank = _nonplan_rank(cand_res)
                    if cand_rank < best_rank:
                        best_rank = cand_rank
                        best_dir = attempt_dir
                        best_res = cand_res
                    if cand_res["ok"]:
                        break
                if best_dir is not None:
                    for item in list(work_target.iterdir()):
                        if item.is_dir():
                            shutil.rmtree(item)
                        else:
                            item.unlink()
                    for item in best_dir.iterdir():
                        dest = work_target / item.name
                        if item.is_dir():
                            shutil.copytree(item, dest)
                        else:
                            shutil.copy2(item, dest)
                    for stage in ("placement", "routing", "silkscreen"):
                        if "written_path" in best_res.get(stage, {}):
                            wp = Path(best_res[stage]["written_path"])
                            if wp.is_relative_to(best_dir):
                                best_res[stage]["written_path"] = str(
                                    work_target / wp.relative_to(best_dir)
                                )
                    lint = (best_res.get("signoff", {}).get("eprj3_gates") or {}).get("lint_layout")
                    if isinstance(lint, dict):
                        for sheet in lint.get("sheets", []):
                            sf = Path(sheet["file"])
                            if sf.is_relative_to(best_dir):
                                sheet["file"] = str(work_target / sf.relative_to(best_dir))
                    result = best_res
        result["artifacts"] = _render_artifacts(work_target, svg_out, ibom_out)
        return result

    placement_source, placement_out = src, work_target if work_target != src else None
    place_res = run_pcb_place_file(
        placement_source, out_path=placement_out, seed=seed, auto_resize_board=auto_resize_board
    )
    result = _route_and_verify(
        work_target,
        place_res,
        eff_stackup,
        grid_mil,
        engine=engine,
        freerouting_jar=freerouting_jar,
        with_ground_stitch=with_ground_stitch,
    )
    result["artifacts"] = _render_artifacts(work_target, svg_out, ibom_out)
    return result


def _pad_assignments(pcb: ParsedPcb) -> set[tuple[str, str, str, str]]:
    return {
        (ref, pad.num, pad.elem_id, pad.net)
        for ref, comp in pcb.components.items()
        for pad in comp.pads
    }


def _physical_netlist(pcb: ParsedPcb) -> list[tuple[str, str, str]]:
    return sorted((ref, p.num, p.net) for ref, comp in pcb.components.items() for p in comp.pads)


def _verify_native_candidate(
    work: Path, plan: BoardPlan, baseline: ParsedPcb
) -> tuple[dict[str, Any], bytes | None]:
    finish = run_native_board_action(work, "finalize")
    result: dict[str, Any] = {"passed": False, "finalize": finish}
    if finish.get("passed") is not True:
        return result, None
    reloaded = run_native_board_action(work, "reopen")
    gerber = reloaded.pop("gerber", None)
    result["reopen"] = reloaded
    if reloaded.get("passed") is not True or not isinstance(gerber, str):
        return result, None
    pcb = parse_pcb_from_docs(load_project_docs(work))
    constraints = verify_board_plan(pcb, plan)
    final_audit = audit_pcb_file(work)
    intact = pcb.board_outline == baseline.board_outline and _physical_netlist(
        pcb
    ) == _physical_netlist(baseline)
    result["constraints_after_save"] = constraints
    result["pcb_audit_after_save"] = {
        "passed": final_audit["passed"],
        "summary": final_audit["summary"],
        "findings": final_audit["findings"],
    }
    result["outline_and_pad_nets_preserved"] = intact
    if not intact or not constraints["passed"] or not final_audit["passed"]:
        return result, None
    copper_files = {1: ".gtl", 2: ".gbl", **{14 + k: f".g{k}" for k in range(1, 15)}}
    copper = {item.layer_id for item in (*pcb.tracks, *pcb.pours)}
    required_files = {".gts", *(copper_files[layer] for layer in copper)}
    if constraints["drilled_copper_count"]:
        required_files.add(".drl")
    try:
        data, files = verify_gerber_archive(gerber, required_files)
    except (ValueError, BadZipFile) as exc:
        result["error"] = str(exc)
        return result, None
    result.update(passed=True, gerber_files=files, gerber_bytes=len(data))
    return result, data


def _run_board_plan(
    src: Path,
    out_path: Path | None,
    plan: BoardPlan,
    grid_mil: float,
    seed: int,
    svg_out: Path | None,
    ibom_out: Path | None,
    *,
    native_verify: bool,
    engine: str = "builtin",
    freerouting_jar: Path | None = None,
    with_ground_stitch: bool = False,
    compact: bool = False,
    dual_side: bool = False,
    corner_radius_mil: float = 0.0,
) -> dict[str, Any]:
    if not math.isfinite(grid_mil) or not 1 <= grid_mil <= 100:
        raise ValueError("Board-plan routing grid must be between 1 and 100 mil")
    if not src.is_dir() or len(list(src.glob("*.eprj3"))) != 1:
        raise ValueError("Board-plan layout requires a folder with one .eprj3 index")
    docs = load_project_docs(src)
    if sum(doc.doc_type == "PCB" for doc in docs) != 1:
        raise ValueError("Board-plan layout requires exactly one PCB document")
    source_pcb = parse_pcb_from_docs(docs)
    plan.validate_board(source_pcb)
    if out_path is None or out_path.suffix.lower() == ".epcb2":
        raise ValueError("Supply --out with a new folder for the board-plan deliverable")
    out = out_path.resolve()
    if out.exists() or out.is_relative_to(src) or src.is_relative_to(out):
        raise ValueError("Board-plan output must be a new folder separate from the source")
    svg_out = (svg_out or (out / "pcb-audit.svg")).resolve()
    outputs = [
        svg_out,
        *(p.resolve() for p in (ibom_out,) if p is not None),
        out / "layout-report.json",
    ]
    if native_verify:
        outputs.append(out / "board-plan-gerber.zip")
    for artifact in outputs:
        if artifact.exists() or artifact.is_relative_to(src) or artifact == out:
            raise ValueError(f"Artifact must be a new file separate from the source: {artifact}")
        if artifact.is_relative_to(out) and (
            artifact.parent != out or (src / artifact.name).exists()
        ):
            raise ValueError(f"In-project artifact must be a new top-level file: {artifact}")
    if len(set(outputs)) != len(outputs):
        raise ValueError("Artifact output paths must be distinct")

    out.parent.mkdir(parents=True, exist_ok=True)
    attempts = []
    gerber = None
    with tempfile.TemporaryDirectory(prefix=".eda-layout-", dir=out.parent) as attempt_dir:
        scratch = Path(attempt_dir)
        template = src
        native_prepare = None
        if native_verify:
            template = scratch / "native-seed"
            shutil.copytree(src, template)
            native_prepare = run_native_board_action(template, "prepare")
            if native_prepare.get("passed") is not True:
                return {**decide("layout", "internal", {"native_seed"}, [check("native_seed", False)]),
                        "ok": False, "stage": "native_seed", "native": native_prepare}
            normalized = parse_pcb_from_docs(load_project_docs(template))
            if normalized.board_outline != source_pcb.board_outline or _physical_netlist(
                normalized
            ) != _physical_netlist(source_pcb):
                return {
                    "ok": False,
                    **decide("layout", "internal", {"native_seed"}, [check("native_seed", False)]),
                    "stage": "native_seed",
                    "error": "Native synchronization changed the seed outline or pad-net assignments",
                    "native": native_prepare,
                }
            replaced = {
                comp.comp_id: normalized.components[ref].comp_id
                for ref, comp in source_pcb.components.items()
                if comp.comp_id != normalized.components[ref].comp_id
            }
            if replaced:
                write_pcb_patch(
                    template,
                    PcbPatch(component_metadata_parents=replaced),
                    target_pcb_uuid=normalized.uuid,
                )
                normalized = parse_pcb_from_docs(load_project_docs(template))
                native_prepare["replaced_component_ids"] = len(replaced)
            plan.validate_board(normalized)
            source_pcb = normalized
        candidates = [
            (seed, grid_mil),
            (seed + 1, grid_mil),
            (seed + 2, grid_mil),
            (seed, max(1.0, grid_mil * 0.8)),
        ]
        selected = None
        for index, (candidate_seed, candidate_grid) in enumerate(dict.fromkeys(candidates)):
            work = scratch / f"attempt-{index + 1}"
            shutil.copytree(template, work)
            placement = run_pcb_place_file(
                work,
                seed=candidate_seed,
                board_plan=plan,
                compact=compact,
                dual_side=dual_side,
                corner_radius_mil=corner_radius_mil,
            )
            eff_engine = "freerouting" if engine == "freerouting" else "builtin"
            result = _route_and_verify(
                work,
                placement,
                plan.stackup,
                candidate_grid,
                engine=eff_engine,
                freerouting_jar=freerouting_jar,
                board_plan=plan,
                with_ground_stitch=with_ground_stitch,
            )
            pcb = parse_pcb_from_docs(load_project_docs(work))
            intact = pcb.board_outline == source_pcb.board_outline and _pad_assignments(
                pcb
            ) == _pad_assignments(source_pcb)
            signoff = result["signoff"]
            signoff["outline_and_pad_nets_preserved"] = intact
            result["ok"] &= intact
            drc = signoff["eprj3_gates"]["drc"]
            drc_score = drc.get("score") if isinstance(drc, dict) else None
            failed_checks = sum(not check["passed"] for check in signoff["board_plan"]["checks"])
            attempt = {
                "seed": candidate_seed,
                "grid_mil": candidate_grid,
                "engine": eff_engine,
                "passed": result["ok"],
                "unrouted": len(result["routing"].get("unrouted") or []),
                "drc_score": drc_score,
                "failed_plan_checks": failed_checks,
            }
            attempts.append(attempt)
            rank = (
                not result["ok"],
                not intact,
                failed_checks,
                -(drc_score or 0),
                attempt["unrouted"],
            )
            if selected is None or rank < selected[0]:
                selected = (rank, work, result, index)
            if result["ok"]:
                break
        if engine == "hybrid" and selected is not None and not selected[2]["ok"]:
            from .env_paths import detect_external_autorouters

            ext = detect_external_autorouters()
            resolved_jar = freerouting_jar or ext.freerouting_jar
            if resolved_jar:
                fr_work = scratch / "attempt-hybrid-fr"
                shutil.copytree(template, fr_work)
                fr_place = run_pcb_place_file(fr_work, seed=seed, board_plan=plan)
                fr_res = _route_and_verify(
                    fr_work,
                    fr_place,
                    plan.stackup,
                    grid_mil,
                    engine="hybrid",
                    freerouting_jar=Path(resolved_jar),
                    board_plan=plan,
                    with_ground_stitch=with_ground_stitch,
                )
                fr_pcb = parse_pcb_from_docs(load_project_docs(fr_work))
                fr_intact = fr_pcb.board_outline == source_pcb.board_outline and _pad_assignments(
                    fr_pcb
                ) == _pad_assignments(source_pcb)
                fr_signoff = fr_res["signoff"]
                fr_signoff["outline_and_pad_nets_preserved"] = fr_intact
                fr_res["ok"] &= fr_intact
                fr_drc = fr_signoff["eprj3_gates"]["drc"]
                fr_drc_score = fr_drc.get("score") if isinstance(fr_drc, dict) else None
                fr_failed = sum(not check["passed"] for check in fr_signoff["board_plan"]["checks"])
                fr_unrouted = len(fr_res["routing"].get("unrouted") or [])
                attempts.append(
                    {
                        "seed": seed,
                        "grid_mil": grid_mil,
                        "engine": "hybrid_freerouting",
                        "passed": fr_res["ok"],
                        "unrouted": fr_unrouted,
                        "drc_score": fr_drc_score,
                        "failed_plan_checks": fr_failed,
                    }
                )
                fr_rank = (not fr_res["ok"], not fr_intact, fr_failed, -(fr_drc_score or 0), fr_unrouted)
                if fr_rank < selected[0]:
                    selected = (fr_rank, fr_work, fr_res, len(attempts) - 1)
        assert selected is not None
        _, work, result, index = selected
        published = work
        if native_prepare is not None:
            native = {
                "passed": False,
                "prepare": native_prepare,
                "skipped": "Offline layout did not pass",
            }
            if result["ok"]:
                native_copy = scratch / "native-routed"
                shutil.copytree(work, native_copy)
                native, gerber = _verify_native_candidate(native_copy, plan, source_pcb)
                native["prepare"] = native_prepare
                if native["passed"]:
                    published = native_copy
            result["signoff"]["native"] = native
            result.update(decide("layout", "internal", {*result["required_checks"], "native"},
                                 [*result["checks"], check("native", native["passed"])], result["input_hashes"]))
            result["ok"] = result["signoff"]["all_gates_passed"] = result["passed"]
            result["signoff"]["gate_summary"] = f"{result['verdict']} | native={native['passed']}"
        shutil.copytree(published, out)
    record_build_provenance(
        out,
        stage="auto-layout",
        extra={
            "fabrication": {
                "stackup": plan.stackup,
                "min_track_mil": plan.fabrication.min_track_mil,
                "copper_clearance_mil": plan.fabrication.copper_clearance_mil,
                "edge_clearance_mil": plan.fabrication.edge_clearance_mil,
                "min_drill_mil": plan.fabrication.min_drill_mil,
                "min_hole_gap_mil": plan.fabrication.min_hole_gap_mil,
                "min_annular_ring_mil": plan.fabrication.min_annular_ring_mil,
            }
        },
    )

    result["input_hashes"]["board"] = digest(project_files(out))
    result["target_path"] = str(out)
    for stage in ("placement", "routing", "silkscreen"):
        if "written_path" in result[stage]:
            result[stage]["written_path"] = str(
                out / Path(result[stage]["written_path"]).relative_to(work)
            )
    lint = result["signoff"]["eprj3_gates"]["lint_layout"]
    if isinstance(lint, dict):
        for sheet in lint.get("sheets", []):
            file = Path(sheet["file"])
            if file.is_relative_to(work):
                sheet["file"] = str(out / file.relative_to(work))
    result["attempts"] = attempts
    result["selected_attempt"] = index + 1
    result["signoff"]["pending_evidence"] = [
        "Rebuild copper pours in EasyEDA and verify the manufactured copper and solder-mask layers",
        "Verify application-specific SI, PI, EMC and circuit behavior against the actual hardware requirements",
    ]
    report_path = out / "layout-report.json"
    result["artifacts"] = _render_artifacts(out, svg_out, ibom_out)
    result["artifacts"]["layout_report"] = str(report_path)
    if gerber is not None:
        gerber_path = out / "board-plan-gerber.zip"
        gerber_path.write_bytes(gerber)
        result["artifacts"]["gerber"] = str(gerber_path)
        result["signoff"]["pending_evidence"][0] = (
            "Review the exported manufacturing copper, drill, and solder-mask geometry against the order"
        )
    report_path.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return result


def _render_artifacts(
    work_target: Path, svg_out: Path | None, ibom_out: Path | None
) -> dict[str, str]:
    artifacts = {}
    if svg_out is not None:
        audit_pcb_file(work_target, svg_out=svg_out)
        artifacts["pcb_audit_svg"] = str(svg_out.resolve())
    if ibom_out is not None:
        export_ibom_html(work_target, ibom_out)
        artifacts["ibom_html"] = str(ibom_out.resolve())
    return artifacts


def _route_and_verify(
    work_target: Path,
    place_res: dict[str, Any],
    stackup_code: str,
    grid_mil: float,
    *,
    engine: str = "builtin",
    freerouting_jar: Path | None = None,
    board_plan: BoardPlan | None = None,
    with_ground_stitch: bool = False,
) -> dict[str, Any]:

    provenance = check_artifact_freshness(work_target)
    stackup_profile = build_stackup_design_profile(stackup_code)

    route_res = run_pcb_route_file(
        work_target,
        out_path=None,
        engine=engine,
        grid_mil=grid_mil,
        with_fanout_and_pour=True,
        freerouting_jar=freerouting_jar,
        stackup_code=stackup_code,
        board_plan=board_plan,
    )
    if (
        engine == "builtin"
        and board_plan is None
        and grid_mil > 11.0
        and len(route_res.get("unrouted") or []) > 0
    ):
        fine_res = run_pcb_route_file(
            work_target,
            out_path=None,
            engine=engine,
            grid_mil=10.0,
            with_fanout_and_pour=True,
            freerouting_jar=freerouting_jar,
            stackup_code=stackup_code,
            board_plan=None,
        )
        if len(fine_res.get("unrouted") or []) <= len(route_res.get("unrouted") or []):
            route_res = fine_res

    stitch_res: dict[str, Any] | None = None
    if with_ground_stitch:
        stitch_res = run_ground_stitch_file(work_target, out_path=None)

    silk_res = run_pcb_silk_file(work_target, out_path=None)

    pcb_audit_res = audit_pcb_file(work_target)
    docs_after = load_project_docs(work_target)
    pcb_after = parse_pcb_from_docs(docs_after)
    pi_res = audit_pcb_power_integrity(pcb_after)

    eprj3_gates: dict[str, Any] | None = None
    planned_checks = None
    netcheck_ok: bool | None = None
    if board_plan is not None:
        fabrication = board_plan.fabrication
        eprj3_gates = run_full_eprj3_gates(
            work_target,
            drc_options=[
                "--routed",
                "--strict",
                "--min-track",
                str(fabrication.min_track_mil),
                "--clearance",
                str(fabrication.copper_clearance_mil),
                "--edge",
                str(fabrication.edge_clearance_mil),
            ],
        )
        netcheck = run_eprj3_script("netcheck", ["--dir", str(work_target), "--json"])
        eprj3_gates["netcheck"] = netcheck["data"] or netcheck["stderr"]
        netcheck_ok = bool(netcheck["ok"])
        eprj3_gates["passed"] &= netcheck_ok
        planned_checks = verify_board_plan(pcb_after, board_plan)
    elif work_target.is_dir() and any(work_target.glob("*.eprj3")):
        eprj3_gates = run_full_eprj3_gates(work_target)
        netcheck = run_eprj3_script("netcheck", ["--dir", str(work_target), "--json"])
        eprj3_gates["netcheck"] = netcheck["data"] or netcheck["stderr"]
        netcheck_ok = bool(netcheck["ok"])
        eprj3_gates["passed"] &= netcheck_ok

    record_build_provenance(work_target, stage="auto-layout")

    erc_data = (eprj3_gates or {}).get("erc")
    lint_data = (eprj3_gates or {}).get("lint_layout")
    drc_data = (eprj3_gates or {}).get("drc")
    erc_errors = len(erc_data.get("errors") or []) if isinstance(erc_data, dict) else None
    lint_score = int(lint_data.get("score", 0)) if isinstance(lint_data, dict) else None
    drc_errors = int(drc_data.get("errors", 0)) if isinstance(drc_data, dict) else None
    drc_warnings = int(drc_data.get("warnings", 0)) if isinstance(drc_data, dict) else None
    drc_score = int(drc_data.get("score", 0)) if isinstance(drc_data, dict) else None
    eprj3_passed = bool(eprj3_gates["passed"]) if eprj3_gates is not None else None

    stages = {"route": route_res.get("ok"), "pcb": pcb_audit_res.get("passed")}
    if eprj3_gates is not None:
        stages["eprj3"] = eprj3_passed
    if planned_checks is not None:
        stages["plan"] = planned_checks["passed"]
    decision = decide("layout", "internal", set(stages), [check(k, v) for k, v in stages.items()],
                      {"board": digest(project_files(work_target))})
    overall_ok = decision["passed"]

    route_str = f"{route_res.get('connections_routed', 0)}/{route_res.get('connections_total', 0)}"
    pcb_err = pcb_audit_res["summary"]["error_count"]
    pcb_warn = pcb_audit_res["summary"]["warning_count"]
    gate_parts = [
        f"all={'PASS' if overall_ok else 'FAIL'}",
        f"route={route_str}",
        f"pcb10={'PASS' if pcb_audit_res['passed'] else 'FAIL'}({pcb_err}e/{pcb_warn}w)",
    ]
    if eprj3_gates is not None:
        gate_parts.extend(
            [
                f"erc={erc_errors}",
                f"lint={lint_score}",
                f"drc={drc_score}({drc_errors}e/{drc_warnings}w)",
                f"netcheck={'OK' if netcheck_ok else 'FAIL'}",
            ]
        )
    if stitch_res is not None:
        gate_parts.append(f"stitch=+{stitch_res['stats'].get('total_added', stitch_res['stats'].get('vias_added', 0))}")
    if provenance.get("applicable"):
        gate_parts.append(f"fresh={provenance.get('fresh')}")
    gate_summary = " | ".join(gate_parts)

    result = {
        **decision, "ok": overall_ok,
        "target_path": str(work_target),
        "provenance": provenance,
        "stale_warnings": provenance.get("warnings") or [],
        "stackup_profile": {
            "stackup": stackup_profile["stackup"],
            "rf_50ohm_cpwg_mil": stackup_profile["rf_50ohm_cpwg_12mil_gap"]["solved_width_mil"],
            "usb_90ohm_diff_mil": stackup_profile["usb_90ohm_diff_7mil_space"]["solved_width_mil"],
            "eth_100ohm_diff_mil": stackup_profile["eth_can_100ohm_diff_8mil_space"][
                "solved_width_mil"
            ],
        },
        "placement": place_res,
        "routing": route_res,
        "silkscreen": silk_res,
        "signoff": {
            "all_gates_passed": overall_ok,
            "gate_summary": gate_summary,
            "pcb_side_gates_passed": pcb_audit_res["passed"],
            "pcb_10gate_passed": pcb_audit_res["passed"],
            "pcb_errors": pcb_err,
            "pcb_warnings": pcb_warn,
            "eprj3_gates_passed": eprj3_passed,
            "erc_errors": erc_errors,
            "lint_score": lint_score,
            "drc_errors": drc_errors,
            "drc_warnings": drc_warnings,
            "drc_score": drc_score,
            "netcheck_ok": netcheck_ok,
            "power_integrity": pi_res,
            "eprj3_gates": eprj3_gates,
        },
    }
    if stitch_res is not None:
        result["ground_stitch"] = stitch_res
    if planned_checks is not None:
        result["signoff"]["board_plan"] = planned_checks
        result["signoff"]["pcb_findings"] = pcb_audit_res["findings"]
    return result
