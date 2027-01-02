"""Built-in hot-pluggable EDA capability adapters wrapping real `agent_eda_flow` engines."""

from __future__ import annotations

import json
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .. import __version__ as PKG_VERSION
from ..diff_engine import diff_projects
from ..eprj3_parser import (
    active_copper_layers,
    extract_enet_from_project,
    load_project_docs,
    parse_pcb_from_docs,
)
from ..fab_cost_audit import audit_fab_cost, render_fab_cost_html
from ..mcu_pinmux_validator import validate_mcu_and_board_pinmux
from ..physics_solver import solve_schematic_physics
from ..si_pi_engine import (
    audit_pcb_power_integrity,
    classify_impedance_tiers,
    get_stackup,
)
from .spec import (
    VERDICT_EXIT_CODES,
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_UNMEASURED,
    PluginContext,
    PluginHandler,
    PluginResult,
    PluginSpec,
    normalize_result,
)

_PLUGIN_VERSION = str(PKG_VERSION)


def _load_enet_safe(project_path: Path) -> dict[str, Any]:
    """Load an `.enet` JSON netlist or extract one from `.eprj3`/`.epro2`/`.esch2`/`.epcb2`."""
    p = Path(project_path)
    if not p.exists():
        raise FileNotFoundError(f"Project or netlist path not found: {p}")
    if p.is_file() and p.suffix.lower() in {".enet", ".json"}:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict) or "components" not in data:
            raise ValueError(f"File '{p}' is not a valid EasyEDA .enet netlist (missing 'components').")
        return data
    return extract_enet_from_project(p)


def _select_default_stackup(layer_count: int) -> str:
    if layer_count <= 2:
        return "JLC-2L-1.6MM"
    if layer_count <= 4:
        return "JLC04161H-7628"
    if layer_count <= 6:
        return "JLC06161H-3313"
    if layer_count <= 8:
        return "JLC08161H-3313"
    if layer_count <= 10:
        return "JLC10161H-3313"
    return "JLC12161H-3313"


def _as_optional_path(val: Any) -> Path | None:
    if val is None:
        return None
    s = str(val).strip()
    return Path(s) if s else None


def _as_optional_float(val: Any, default: float) -> float:
    if val is None:
        return default
    return float(val)


def _as_optional_int(val: Any, default: int) -> int:
    if val is None:
        return default
    return int(val)


def _as_optional_bool(val: Any) -> bool | None:
    if val is None:
        return None
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if s in {"1", "true", "yes", "on"}:
        return True
    if s in {"0", "false", "no", "off"}:
        return False
    return None


# ---------------------------------------------------------------------------
# 1. sim (SPICE / Mixed-Signal Simulation Suite — lazy-imported from sim_suite)
# ---------------------------------------------------------------------------


def _run_sim(ctx: PluginContext) -> PluginResult:
    try:
        from .sim_suite import run_sim_suite
    except ImportError as exc:
        return PluginResult(
            plugin="sim",
            version=_PLUGIN_VERSION,
            verdict=VERDICT_UNMEASURED,
            exit_code=VERDICT_EXIT_CODES[VERDICT_UNMEASURED],
            summary="Simulation suite module (agent_eda_flow.plugins.sim_suite) is not available.",
            error=str(exc),
        )

    if not ctx.project_path.exists():
        return PluginResult(
            plugin="sim",
            version=_PLUGIN_VERSION,
            verdict=VERDICT_UNMEASURED,
            exit_code=VERDICT_EXIT_CODES[VERDICT_UNMEASURED],
            summary=f"Input path not found for simulation: {ctx.project_path}",
            error=f"FileNotFoundError: {ctx.project_path}",
        )

    params = ctx.params
    try:
        max_blocks = _as_optional_int(params.get("max_blocks"), 8)
        raw = run_sim_suite(
            ctx.project_path,
            mode=str(params.get("mode", "auto")),
            focus_net=params.get("focus_net"),
            out_dir=ctx.out_dir,
            html_out=params.get("html_out"),
            ngspice_bin=params.get("ngspice_bin"),
            max_blocks=max_blocks,
        )
    except Exception as exc:
        return PluginResult(
            plugin="sim",
            version=_PLUGIN_VERSION,
            verdict=VERDICT_UNMEASURED,
            exit_code=VERDICT_EXIT_CODES[VERDICT_UNMEASURED],
            summary=f"Simulation suite could not complete: {exc}",
            error=f"{type(exc).__name__}: {exc}",
        )

    if isinstance(raw, PluginResult):
        return raw

    if isinstance(raw, Mapping):
        adapted = dict(raw)
        artifacts = dict(adapted.get("artifacts") or {}) if isinstance(adapted.get("artifacts"), Mapping) else {}
        if adapted.get("html_report") and "html_report" not in artifacts:
            artifacts["html_report"] = str(adapted["html_report"])
        if artifacts:
            adapted["artifacts"] = artifacts
        if "metrics" not in adapted or not isinstance(adapted.get("metrics"), Mapping):
            metrics: dict[str, Any] = {}
            for key in ("mode", "ngspice_available", "ngspice_used", "block_count", "blocks_simulated", "blocks_passed", "blocks_failed"):
                if key in adapted:
                    metrics[key] = adapted[key]
            if isinstance(adapted.get("blocks"), list) and "block_count" not in metrics:
                metrics["block_count"] = len(adapted["blocks"])
            if metrics:
                adapted["metrics"] = metrics
        return normalize_result("sim", _PLUGIN_VERSION, adapted, 0.0)

    return normalize_result("sim", _PLUGIN_VERSION, raw, 0.0)


def _doctor_sim() -> dict[str, Any]:
    try:
        from .sim_suite import doctor_sim
    except ImportError as exc:
        ngspice_bin = shutil.which("ngspice") or shutil.which("ngspice_con")
        return {
            "ok": False,
            "available": False,
            "ngspice_path": ngspice_bin,
            "detail": f"sim_suite module not yet available: {exc}",
        }
    try:
        info = doctor_sim()
        if isinstance(info, Mapping):
            return dict(info)
        return {"ok": bool(info), "available": bool(info), "detail": str(info)}
    except Exception as exc:
        return {"ok": False, "available": False, "detail": f"doctor_sim failed: {exc}"}


# ---------------------------------------------------------------------------
# 2. fab-cost (JLCPCB Free-Prototyping Redline & SMT Cost Audit)
# ---------------------------------------------------------------------------


def _run_fab_cost(ctx: PluginContext) -> PluginResult:
    params = ctx.params
    gerber_path = _as_optional_path(params.get("gerber_path") or params.get("gerber"))
    bom_path = _as_optional_path(params.get("bom_path") or params.get("bom"))
    cpl_path = _as_optional_path(params.get("cpl_path") or params.get("cpl"))
    has_aux = any(p is not None for p in (gerber_path, bom_path, cpl_path))

    if not ctx.project_path.exists() and not has_aux:
        return PluginResult(
            plugin="fab-cost",
            version=_PLUGIN_VERSION,
            verdict=VERDICT_UNMEASURED,
            exit_code=VERDICT_EXIT_CODES[VERDICT_UNMEASURED],
            summary=f"Project or fab input not found: {ctx.project_path}",
            error=f"FileNotFoundError: {ctx.project_path}",
        )

    try:
        eff_path = ctx.project_path if ctx.project_path.exists() else None
        report = audit_fab_cost(
            path=eff_path,
            gerber_path=gerber_path,
            bom_path=bom_path,
            cpl_path=cpl_path,
            pcb_title=params.get("pcb_title"),
            board_thickness_mm=_as_optional_float(
                params.get("board_thickness_mm", params.get("thickness")), 1.6
            ),
            solder_mask_color=str(params.get("solder_mask_color", params.get("mask", "green"))),
            material=str(params.get("material", "FR-4")),
            surface_finish=params.get("surface_finish", params.get("finish")),
            copper_oz=_as_optional_float(params.get("copper_oz"), 1.0),
            qty=_as_optional_int(params.get("qty"), 5),
            extended_fee_cny=_as_optional_float(
                params.get("extended_fee_cny", params.get("extended_fee")), 15.0
            ),
            has_castellated=_as_optional_bool(params.get("has_castellated")),
            has_gold_fingers=_as_optional_bool(params.get("has_gold_fingers")),
            has_blind_buried=_as_optional_bool(params.get("has_blind_buried")),
        )
    except Exception as exc:
        return PluginResult(
            plugin="fab-cost",
            version=_PLUGIN_VERSION,
            verdict=VERDICT_UNMEASURED,
            exit_code=VERDICT_EXIT_CODES[VERDICT_UNMEASURED],
            summary=f"Fab-cost audit could not evaluate input: {exc}",
            error=f"{type(exc).__name__}: {exc}",
        )

    verdict_raw = str(report.get("free_coupon_verdict") or VERDICT_UNMEASURED).upper()
    if verdict_raw not in VERDICT_EXIT_CODES:
        verdict_raw = VERDICT_UNMEASURED

    pcb_redlines = report.get("pcb_redlines") or {}
    smt = report.get("smt_audit") or {}
    est = report.get("cost_estimate") or {}
    summary_dict = report.get("summary") or {}

    findings: list[dict[str, Any]] = []
    for chk in pcb_redlines.get("checks") or []:
        st = str(chk.get("status") or "").upper()
        if st != "PASS":
            findings.append(
                {
                    "severity": "error" if st == "FAIL" else "warning",
                    "code": str(chk.get("code") or "FAB_REDLINE"),
                    "item": str(chk.get("name") or ""),
                    "measured": str(chk.get("measured") or ""),
                    "limit": str(chk.get("free_limit") or ""),
                    "msg": str(chk.get("advice") or ""),
                }
            )
    for act in report.get("savings_plan") or []:
        findings.append(
            {
                "severity": "info",
                "code": str(act.get("id") or "COST_SAVING"),
                "priority": str(act.get("priority") or "P2"),
                "item": str(act.get("title") or ""),
                "msg": str(act.get("action") or ""),
                "saving_cny_range": [
                    act.get("estimated_saving_cny_min", 0.0),
                    act.get("estimated_saving_cny_max", 0.0),
                ],
            }
        )

    artifacts: dict[str, str] = {}
    html_out = _as_optional_path(params.get("html_out") or params.get("html"))
    if html_out is None and ctx.out_dir is not None:
        html_out = ctx.out_dir / "fab_cost_report.html"
    if html_out is not None:
        try:
            html_out.parent.mkdir(parents=True, exist_ok=True)
            html_out.write_text(render_fab_cost_html(report), encoding="utf-8")
            artifacts["html_report"] = str(html_out.resolve())
        except OSError:
            pass

    size_mm = summary_dict.get("board_size_mm")
    size_txt = f"{size_mm[0]:.1f}x{size_mm[1]:.1f}mm" if isinstance(size_mm, list) and len(size_mm) == 2 else "unmeasured size"
    layers_txt = f"{summary_dict.get('layer_count') or '?'}L"
    cur_rng = est.get("order_current_cny_range") or [0.0, 0.0]
    sav_rng = est.get("order_potential_savings_cny_range") or [0.0, 0.0]
    summary = (
        f"JLCPCB free coupon {verdict_raw} ({report.get('free_coupon_tier', '')}); "
        f"{layers_txt} {size_txt}; SMT Basic={smt.get('basic_lines', 0)}/Ext={smt.get('extended_lines', 0)}; "
        f"est. ¥{cur_rng[0]:.0f}~¥{cur_rng[1]:.0f} (save ¥{sav_rng[0]:.0f}~¥{sav_rng[1]:.0f})."
    )

    return PluginResult(
        plugin="fab-cost",
        version=_PLUGIN_VERSION,
        verdict=verdict_raw,
        exit_code=VERDICT_EXIT_CODES[verdict_raw],
        summary=summary,
        metrics=dict(summary_dict),
        findings=findings,
        artifacts=artifacts,
    )


def _doctor_fab_cost() -> dict[str, Any]:
    return {
        "ok": True,
        "available": True,
        "detail": "Zero-dependency JLCPCB free-prototyping & SMT cost audit ready.",
    }


# ---------------------------------------------------------------------------
# 3. mcu-pinmux (MCU Resource, Package-Pin & Datasheet AF Validator)
# ---------------------------------------------------------------------------


def _run_mcu_pinmux(ctx: PluginContext) -> PluginResult:
    try:
        enet = _load_enet_safe(ctx.project_path)
    except Exception as exc:
        return PluginResult(
            plugin="mcu-pinmux",
            version=_PLUGIN_VERSION,
            verdict=VERDICT_UNMEASURED,
            exit_code=VERDICT_EXIT_CODES[VERDICT_UNMEASURED],
            summary=f"Could not extract schematic netlist from {ctx.project_path}: {exc}",
            error=f"{type(exc).__name__}: {exc}",
        )

    comps = enet.get("components") or {}
    if not comps:
        return PluginResult(
            plugin="mcu-pinmux",
            version=_PLUGIN_VERSION,
            verdict=VERDICT_UNMEASURED,
            exit_code=VERDICT_EXIT_CODES[VERDICT_UNMEASURED],
            summary=f"Extracted netlist from {ctx.project_path} contains 0 components.",
            metrics={"components_count": 0, "checked_mcu_count": 0},
        )

    try:
        pm_res = validate_mcu_and_board_pinmux(enet)
    except Exception as exc:
        return PluginResult(
            plugin="mcu-pinmux",
            version=_PLUGIN_VERSION,
            verdict=VERDICT_UNMEASURED,
            exit_code=VERDICT_EXIT_CODES[VERDICT_UNMEASURED],
            summary=f"MCU PinMux validator failed unexpectedly: {exc}",
            error=f"{type(exc).__name__}: {exc}",
        )

    checked_mcus = list(pm_res.get("checked_mcus") or [])
    errors = list(pm_res.get("errors") or [])
    warnings = list(pm_res.get("warnings") or [])
    require_mcu = bool(_as_optional_bool(ctx.params.get("require_mcu")))

    findings: list[dict[str, Any]] = []
    for err in errors:
        row = dict(err)
        row.setdefault("severity", "error")
        findings.append(row)
    for warn in warnings:
        row = dict(warn)
        row.setdefault("severity", "warning")
        findings.append(row)

    if errors:
        verdict = VERDICT_FAIL
        summary = (
            f"MCU PinMux/power validation FAILED: {len(errors)} error(s), "
            f"{len(warnings)} warning(s) across {len(checked_mcus)} covered MCU(s)."
        )
    elif not checked_mcus and require_mcu:
        verdict = VERDICT_UNMEASURED
        summary = (
            "No covered MCU detected in netlist (require_mcu=True; 0 MCUs checked, "
            f"{len(warnings)} warning(s))."
        )
    elif not checked_mcus:
        verdict = VERDICT_PASS
        summary = (
            f"No MCU present in netlist ({len(comps)} components scanned; "
            f"board-level power-graph/channel rules passed with 0 errors, {len(warnings)} warning(s))."
        )
    else:
        mcu_labels = ", ".join(f"{m.get('designator')}({m.get('family')})" for m in checked_mcus[:4])
        verdict = VERDICT_PASS
        summary = (
            f"Validated {len(checked_mcus)} MCU(s) [{mcu_labels}]: "
            f"0 errors, {len(warnings)} warning(s)."
        )

    return PluginResult(
        plugin="mcu-pinmux",
        version=_PLUGIN_VERSION,
        verdict=verdict,
        exit_code=VERDICT_EXIT_CODES[verdict],
        summary=summary,
        metrics={
            "components_count": len(comps),
            "checked_mcu_count": len(checked_mcus),
            "checked_mcus": checked_mcus,
            "error_count": len(errors),
            "warning_count": len(warnings),
        },
        findings=findings,
    )


def _doctor_mcu_pinmux() -> dict[str, Any]:
    return {
        "ok": True,
        "available": True,
        "detail": "Deterministic STM32/ESP32/RK3588 PinMux & power-graph validator ready.",
    }


# ---------------------------------------------------------------------------
# 4. eco-diff (Hardware Revision Diff, High-Risk ECO Triage & Zero-Collateral Proof)
# ---------------------------------------------------------------------------


def _run_eco_diff(ctx: PluginContext) -> PluginResult:
    params = ctx.params
    compare_raw = params.get("compare_with") or params.get("baseline") or params.get("old_path")
    compare_path = _as_optional_path(compare_raw)
    if compare_path is None:
        return PluginResult(
            plugin="eco-diff",
            version=_PLUGIN_VERSION,
            verdict=VERDICT_UNMEASURED,
            exit_code=VERDICT_EXIT_CODES[VERDICT_UNMEASURED],
            summary="Baseline snapshot required: pass --param compare_with=<baseline_eprj3_or_epro2>.",
            metrics={"compare_with_provided": False},
        )

    if not compare_path.exists():
        return PluginResult(
            plugin="eco-diff",
            version=_PLUGIN_VERSION,
            verdict=VERDICT_UNMEASURED,
            exit_code=VERDICT_EXIT_CODES[VERDICT_UNMEASURED],
            summary=f"Baseline snapshot not found: {compare_path}",
            error=f"FileNotFoundError: {compare_path}",
        )
    if not ctx.project_path.exists():
        return PluginResult(
            plugin="eco-diff",
            version=_PLUGIN_VERSION,
            verdict=VERDICT_UNMEASURED,
            exit_code=VERDICT_EXIT_CODES[VERDICT_UNMEASURED],
            summary=f"Target project snapshot not found: {ctx.project_path}",
            error=f"FileNotFoundError: {ctx.project_path}",
        )

    svg_out = _as_optional_path(params.get("svg_out"))
    eco_md_out = _as_optional_path(params.get("eco_md_out"))
    if ctx.out_dir is not None:
        if svg_out is None:
            svg_out = ctx.out_dir / "eco_diff.svg"
        if eco_md_out is None:
            eco_md_out = ctx.out_dir / "ECO.md"

    board_plan_path = _as_optional_path(params.get("board_plan"))
    module_contracts_path = _as_optional_path(params.get("module_contracts"))
    raw_scope = params.get("declared_scope")
    declared_scope: list[str] | None = None
    if isinstance(raw_scope, str) and raw_scope.strip():
        declared_scope = [tok.strip() for tok in raw_scope.split(",") if tok.strip()]
    elif isinstance(raw_scope, list):
        declared_scope = [str(tok).strip() for tok in raw_scope if str(tok).strip()]

    try:
        dres = diff_projects(
            compare_path,
            ctx.project_path,
            svg_out=svg_out,
            board_plan_path=board_plan_path,
            eco_md_out=eco_md_out,
            module_contracts_path=module_contracts_path,
            declared_scope=declared_scope,
        )
    except Exception as exc:
        return PluginResult(
            plugin="eco-diff",
            version=_PLUGIN_VERSION,
            verdict=VERDICT_UNMEASURED,
            exit_code=VERDICT_EXIT_CODES[VERDICT_UNMEASURED],
            summary=f"Hardware ECO diff could not compare snapshots: {exc}",
            error=f"{type(exc).__name__}: {exc}",
        )

    risk = dres.get("risk_assessment") or {}
    nd = dres.get("netlist_diff") or {}
    pd = dres.get("pcb_diff") or {}
    zcp = dres.get("zero_collateral_proof")
    high_cnt = int(risk.get("high_risk_count") or 0)
    med_cnt = int(risk.get("medium_risk_count") or 0)
    anchor_viols = int(risk.get("anchor_lock_violations") or 0)
    zcp_failed = isinstance(zcp, dict) and not bool(zcp.get("passed", True))

    if high_cnt > 0 or anchor_viols > 0 or zcp_failed:
        verdict = VERDICT_FAIL
    else:
        verdict = VERDICT_PASS

    findings: list[dict[str, Any]] = []
    for al in risk.get("alerts") or []:
        sev = str(al.get("severity") or "warning").lower()
        findings.append(
            {
                "severity": "error" if sev == "high" else ("warning" if sev == "medium" else "info"),
                "code": str(al.get("code") or "ECO_ALERT"),
                "item": str(al.get("target") or ""),
                "msg": str(al.get("msg") or ""),
            }
        )

    artifacts: dict[str, str] = {}
    if isinstance(pd, dict) and pd.get("diff_svg"):
        artifacts["diff_svg"] = str(pd["diff_svg"])
    if dres.get("eco_markdown"):
        artifacts["eco_markdown"] = str(dres["eco_markdown"])

    metrics: dict[str, Any] = {
        "compare_with_provided": True,
        "risk_level": str(risk.get("risk_level") or "CLEAN"),
        "high_risk_count": high_cnt,
        "medium_risk_count": med_cnt,
        "anchor_lock_violations": anchor_viols,
        "added_components_count": len(nd.get("added_components") or []),
        "removed_components_count": len(nd.get("removed_components") or []),
        "property_changes_count": int(nd.get("property_changes_count") or 0),
        "pin_net_changes_count": int(nd.get("pin_net_changes_count") or 0),
    }
    if isinstance(pd, dict) and pd:
        metrics.update(
            {
                "moved_components_count": int(pd.get("moved_components_count") or 0),
                "added_tracks_count": int(pd.get("added_tracks_count") or 0),
                "removed_tracks_count": int(pd.get("removed_tracks_count") or 0),
                "added_vias_count": int(pd.get("added_vias_count") or 0),
                "removed_vias_count": int(pd.get("removed_vias_count") or 0),
            }
        )
    if isinstance(zcp, dict):
        metrics["zero_collateral_passed"] = bool(zcp.get("passed"))
        metrics["collateral_component_count"] = int(zcp.get("collateral_component_count") or 0)

    summary = (
        f"ECO diff risk={metrics['risk_level']} "
        f"(high={high_cnt}, medium={med_cnt}, anchor_violations={anchor_viols}; "
        f"+{metrics['added_components_count']}/-{metrics['removed_components_count']} parts, "
        f"{metrics['pin_net_changes_count']} pin rewires)."
    )

    return PluginResult(
        plugin="eco-diff",
        version=_PLUGIN_VERSION,
        verdict=verdict,
        exit_code=VERDICT_EXIT_CODES[verdict],
        summary=summary,
        metrics=metrics,
        findings=findings,
        artifacts=artifacts,
    )


def _doctor_eco_diff() -> dict[str, Any]:
    return {
        "ok": True,
        "available": True,
        "detail": "Hardware revision diff & zero-collateral ECO verifier ready.",
    }


# ---------------------------------------------------------------------------
# 5. sipi-thermal (Schematic Reverse Physics + SI Impedance + PI Thermal/IR Audit)
# ---------------------------------------------------------------------------


def _run_sipi_thermal(ctx: PluginContext) -> PluginResult:
    if not ctx.project_path.exists():
        return PluginResult(
            plugin="sipi-thermal",
            version=_PLUGIN_VERSION,
            verdict=VERDICT_UNMEASURED,
            exit_code=VERDICT_EXIT_CODES[VERDICT_UNMEASURED],
            summary=f"Project path not found: {ctx.project_path}",
            error=f"FileNotFoundError: {ctx.project_path}",
        )

    params = ctx.params
    cu_oz = _as_optional_float(params.get("cu_oz"), 1.0)
    strict_pi = bool(_as_optional_bool(params.get("strict_pi_warnings")))
    requested_stackup = params.get("stackup")

    physics_rep: dict[str, Any] | None = None
    pi_rep: dict[str, Any] | None = None
    imp_tiers: dict[str, Any] | None = None
    stackup_code: str | None = None
    errors_notes: list[str] = []

    try:
        enet = _load_enet_safe(ctx.project_path)
        if enet.get("components"):
            physics_rep = solve_schematic_physics(enet)
    except Exception as exc:
        errors_notes.append(f"schematic-physics: {exc}")

    if not (ctx.project_path.is_file() and ctx.project_path.suffix.lower() in {".enet", ".json"}):
        try:
            docs = load_project_docs(ctx.project_path)
            if any(d.doc_type == "PCB" for d in docs):
                pcb = parse_pcb_from_docs(docs, pcb_title=params.get("pcb_title"))
                cu_layers = active_copper_layers(pcb)
                raw_st = str(requested_stackup).strip() if requested_stackup else _select_default_stackup(len(cu_layers))
                stackup_code = get_stackup(raw_st).code
                pi_rep = audit_pcb_power_integrity(pcb, cu_oz=cu_oz)
                imp_tiers = classify_impedance_tiers(sorted(pcb.nets), stackup_code=stackup_code)
        except Exception as exc:
            errors_notes.append(f"pcb-sipi: {exc}")

    if physics_rep is None and pi_rep is None:
        detail = "; ".join(errors_notes) or "no schematic netlist or PCB document found"
        return PluginResult(
            plugin="sipi-thermal",
            version=_PLUGIN_VERSION,
            verdict=VERDICT_UNMEASURED,
            exit_code=VERDICT_EXIT_CODES[VERDICT_UNMEASURED],
            summary=f"SI/PI & schematic physics could not measure {ctx.project_path}: {detail}",
            error=detail,
        )

    findings: list[dict[str, Any]] = []
    phys_errors = 0
    phys_warnings = 0
    if physics_rep is not None:
        for item in physics_rep.get("findings") or []:
            sev = str(item.get("severity") or "warning").lower()
            if sev == "error":
                phys_errors += 1
            elif sev == "warning":
                phys_warnings += 1
            findings.append(
                {
                    "severity": sev,
                    "code": str(item.get("category") or "PHYSICS"),
                    "item": str(item.get("item") or ""),
                    "msg": str(item.get("msg") or ""),
                    "source": "physics_solver",
                }
            )

    pi_warnings: list[dict[str, Any]] = []
    if pi_rep is not None:
        pi_warnings = list(pi_rep.get("pi_warnings") or [])
        for w in pi_warnings:
            findings.append(
                {
                    "severity": "error" if strict_pi else "warning",
                    "code": "PI_NECK_AMPACITY",
                    "item": str(w.get("rail") or ""),
                    "msg": str(w.get("msg") or ""),
                    "source": "si_pi_engine",
                }
            )

    if phys_errors > 0 or (strict_pi and len(pi_warnings) > 0):
        verdict = VERDICT_FAIL
    else:
        verdict = VERDICT_PASS

    metrics: dict[str, Any] = {
        "schematic_analyzed": physics_rep is not None,
        "pcb_analyzed": pi_rep is not None,
        "physics_error_count": phys_errors,
        "physics_warning_count": phys_warnings,
    }
    if physics_rep is not None:
        ps = physics_rep.get("summary") or {}
        metrics.update(
            {
                "regulators_verified": int(ps.get("regulators_verified") or 0),
                "propagated_rails_count": int(ps.get("propagated_rails_count") or 0),
                "adc_dividers_verified": int(ps.get("adc_dividers_verified") or 0),
                "rc_filters_detected": int(ps.get("rc_filters_detected") or 0),
                "crystals_verified": int(ps.get("crystals_verified") or 0),
                "connectors_audited": int(ps.get("connectors_audited") or 0),
            }
        )
    if pi_rep is not None:
        metrics["rails_analyzed"] = int(pi_rep.get("rails_analyzed") or 0)
        metrics["pi_warning_count"] = len(pi_warnings)
    if imp_tiers is not None:
        ts = imp_tiers.get("summary") or {}
        metrics["stackup_code"] = stackup_code
        metrics["impedance_tier1_count"] = int(ts.get("tier1_count") or 0)
        metrics["impedance_tier2_count"] = int(ts.get("tier2_count") or 0)
        metrics["impedance_tier3_count"] = int(ts.get("tier3_count") or 0)
        metrics["impedance_tier4_kelvin_count"] = int(ts.get("tier4_kelvin_count") or 0)

    parts_summary: list[str] = []
    if physics_rep is not None:
        parts_summary.append(
            f"physics errors={phys_errors}, warnings={phys_warnings}, "
            f"rails={metrics.get('propagated_rails_count', 0)}"
        )
    if pi_rep is not None:
        parts_summary.append(
            f"PI rails={metrics.get('rails_analyzed', 0)} (warnings={len(pi_warnings)})"
        )
    if imp_tiers is not None:
        parts_summary.append(
            f"SI({stackup_code}) tier1={metrics.get('impedance_tier1_count', 0)}"
        )

    return PluginResult(
        plugin="sipi-thermal",
        version=_PLUGIN_VERSION,
        verdict=verdict,
        exit_code=VERDICT_EXIT_CODES[verdict],
        summary=f"SI/PI & Physics {verdict}: " + "; ".join(parts_summary) + ".",
        metrics=metrics,
        findings=findings,
    )


def _doctor_sipi_thermal() -> dict[str, Any]:
    return {
        "ok": True,
        "available": True,
        "detail": "Zero-dependency schematic reverse-physics, IPC-2152 PI & stackup SI solver ready.",
    }


def get_builtin_plugins() -> list[PluginHandler]:
    """Return all 5 built-in hot-pluggable EDA capability adapters."""
    return [
        PluginHandler(
            spec=PluginSpec(
                name="sim",
                version=_PLUGIN_VERSION,
                title="SPICE & Circuit Simulation Suite",
                description=(
                    "Auto-extracts analog/power/RC/filter subcircuits from EasyEDA projects and runs "
                    "deterministic behavioral / ngspice verification with HTML waveform reports."
                ),
                category="simulation",
                default_enabled=False,
                optional_deps=("ngspice",),
                stages=("schematic", "pcb", "signoff", "audit"),
            ),
            run=_run_sim,
            doctor=_doctor_sim,
        ),
        PluginHandler(
            spec=PluginSpec(
                name="fab-cost",
                version=_PLUGIN_VERSION,
                title="JLCPCB Free-Fab & SMT Cost Auditor",
                description=(
                    "Verifies JLCPCB 2/4/6-layer free-prototyping redlines, single/double-sided SMT "
                    "tiers, Basic Library 1:1 swaps, and BOM defragmentation savings."
                ),
                category="manufacturing",
                default_enabled=True,
                optional_deps=(),
                stages=("pcb", "signoff", "audit"),
            ),
            run=_run_fab_cost,
            doctor=_doctor_fab_cost,
        ),
        PluginHandler(
            spec=PluginSpec(
                name="mcu-pinmux",
                version=_PLUGIN_VERSION,
                title="MCU Resource & Datasheet PinMux Validator",
                description=(
                    "Validates STM32/ESP32/RK3588 physical package pins, peripheral availability, "
                    "AF pinmux legality, VCAP wiring, and board power-graph rules."
                ),
                category="firmware",
                default_enabled=True,
                optional_deps=(),
                stages=("schematic", "signoff", "audit"),
            ),
            run=_run_mcu_pinmux,
            doctor=_doctor_mcu_pinmux,
        ),
        PluginHandler(
            spec=PluginSpec(
                name="eco-diff",
                version=_PLUGIN_VERSION,
                title="Hardware Revision Diff & ECO Triage",
                description=(
                    "Compares baseline vs candidate EasyEDA snapshots for netlist/PCB changes, "
                    "high-risk semantic ECO alerts, anchor locks, and zero-collateral proof."
                ),
                category="review",
                default_enabled=False,
                optional_deps=(),
                stages=("review", "signoff"),
            ),
            run=_run_eco_diff,
            doctor=_doctor_eco_diff,
        ),
        PluginHandler(
            spec=PluginSpec(
                name="sipi-thermal",
                version=_PLUGIN_VERSION,
                title="SI/PI Impedance, Thermal & Schematic Physics",
                description=(
                    "Runs 4-tier voltage propagation, regulator/ADC/crystal/ESD physics checks, "
                    "IPC-2152 trace ampacity/IR-drop audit, and stackup impedance tiering."
                ),
                category="physics",
                default_enabled=False,
                optional_deps=(),
                stages=("schematic", "pcb", "signoff", "audit"),
            ),
            run=_run_sipi_thermal,
            doctor=_doctor_sipi_thermal,
        ),
    ]
