"""Artifact provenance tracking, spec-drift detection, and sign-off summary card generation.

Writes and verifies deterministic build provenance (`agent_build_manifest.json` plus an embedded
`config.agent_eda_flow` block inside `.eprj3` project index JSON) so downstream commands
(`auto-layout`, `pcb-route`, `workflow-check`, `tapeout-signoff`) never silently trust stale
artifacts built by older tool versions or out-of-sync schematic specs.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

MANIFEST_FILENAME = "agent_build_manifest.json"
SPEC_FILENAME = "agent_sch_spec.json"
TOOL_NAME = "agent-eda-flow"


def _current_tool_version() -> str:
    from . import __version__

    return str(__version__)


def _utc_now_iso() -> str:
    return datetime.now(UTC).astimezone().isoformat(timespec="seconds")


def parse_semver(version: str | None) -> tuple[int, int, int]:
    """Parse a semantic version string such as '1.6.0' into a comparable 3-tuple."""
    if not version:
        return (0, 0, 0)
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", str(version))
    if not m:
        return (0, 0, 0)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def compute_spec_sha256(spec: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 digest of a schematic spec dict (ignoring private `_` keys)."""
    cleaned = {k: v for k, v in spec.items() if not str(k).startswith("_")}
    canonical = json.dumps(cleaned, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _find_eprj3_index(project_dir: Path) -> Path | None:
    if not project_dir.is_dir():
        return None
    matches = sorted(project_dir.glob("*.eprj3"))
    return matches[0] if len(matches) == 1 else None


def _read_eprj3_stamp(project_dir: Path) -> dict[str, Any] | None:
    idx = _find_eprj3_index(project_dir)
    if idx is None:
        return None
    try:
        data = json.loads(idx.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    cfg = data.get("config")
    if isinstance(cfg, dict) and isinstance(cfg.get("agent_eda_flow"), dict):
        return dict(cfg["agent_eda_flow"])
    return None


def _embed_eprj3_stamp(project_dir: Path, stamp: dict[str, Any]) -> bool:
    idx = _find_eprj3_index(project_dir)
    if idx is None:
        return False
    try:
        raw = idx.read_text(encoding="utf-8-sig")
        data = json.loads(raw)
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    cfg = data.get("config")
    if not isinstance(cfg, dict):
        cfg = {}
    cfg["agent_eda_flow"] = dict(stamp)
    data["config"] = cfg
    idx.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return True


def record_build_provenance(
    project_path: Path,
    *,
    stage: str,
    spec: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Write or update `agent_build_manifest.json` (and `.eprj3` config stamp on schematic builds).

    Critical invariant: only schematic-originating stages (`sch-build`, `sch-patch`) set or refresh
    `manifest["generator"]` and `manifest["spec_sha256"]`. Downstream PCB stages (`pcb-place`,
    `pcb-route`, `pcb-silk`, `pcb-pour`, `ground-stitch`, `auto-layout`) preserve the original
    `generator` version so re-running PCB steps on a stale v1.1 project can never mask its age.
    """
    p = Path(project_path)
    if p.is_file():
        for anc in (p.parent, p.parent.parent):
            if anc.is_dir() and _find_eprj3_index(anc) is not None:
                p = anc
                break
    if not p.is_dir():
        return {}

    manifest_path = p / MANIFEST_FILENAME
    manifest: dict[str, Any] = {}
    if manifest_path.is_file():
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                manifest = loaded
        except (OSError, ValueError):
            manifest = {}

    cur_ver = _current_tool_version()
    now_iso = _utc_now_iso()
    is_sch_origin = stage in {"sch-build", "sch-patch"}

    if is_sch_origin:
        gen_block: dict[str, Any] = {
            "tool": TOOL_NAME,
            "version": cur_ver,
            "built_at": now_iso,
            "stage": stage,
        }
        if spec is not None:
            spec_hash = compute_spec_sha256(spec)
            gen_block["spec_sha256"] = spec_hash
            if isinstance(spec.get("quality"), dict):
                gen_block["quality_profile"] = spec["quality"].get("profile")
            manifest["spec_sha256"] = spec_hash
        manifest["schema"] = "agent-eda-flow/build-manifest/v1"
        manifest["generator"] = gen_block
        manifest["executed_stages"] = [stage]
        _embed_eprj3_stamp(p, gen_block)
    else:
        manifest.setdefault("schema", "agent-eda-flow/build-manifest/v1")
        if "generator" not in manifest:
            embedded = _read_eprj3_stamp(p)
            if embedded:
                manifest["generator"] = embedded
                if embedded.get("spec_sha256") and "spec_sha256" not in manifest:
                    manifest["spec_sha256"] = embedded["spec_sha256"]
        stages = list(manifest.get("executed_stages") or [])
        if stage not in stages:
            stages.append(stage)
        manifest["executed_stages"] = stages

    manifest["last_stage"] = {
        "stage": stage,
        "tool": TOOL_NAME,
        "version": cur_ver,
        "ran_at": now_iso,
    }
    if extra:
        manifest.setdefault("metadata", {}).update(extra)

    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


def check_artifact_freshness(
    project_path: Path,
    *,
    current_version: str | None = None,
) -> dict[str, Any]:
    """Inspect generator version stamp and spec hash to detect stale artifacts or spec drift."""
    p = Path(project_path)
    cur_ver = current_version or _current_tool_version()

    if not p.is_dir() or _find_eprj3_index(p) is None:
        return {
            "applicable": False,
            "fresh": True,
            "stale": False,
            "spec_drift": False,
            "reason": "not_an_eprj3_directory",
            "artifact_version": None,
            "current_version": cur_ver,
            "built_at": None,
            "spec_sha256": None,
            "current_spec_sha256": None,
            "executed_stages": [],
            "warnings": [],
        }

    manifest_path = p / MANIFEST_FILENAME
    manifest: dict[str, Any] = {}
    if manifest_path.is_file():
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                manifest = loaded
        except (OSError, ValueError):
            manifest = {}

    gen = manifest.get("generator") if isinstance(manifest.get("generator"), dict) else None
    if gen is None:
        gen = _read_eprj3_stamp(p)

    artifact_version = str(gen.get("version")) if isinstance(gen, dict) and gen.get("version") else None
    built_at = str(gen.get("built_at")) if isinstance(gen, dict) and gen.get("built_at") else None
    recorded_spec_sha = (
        str(manifest.get("spec_sha256") or (gen.get("spec_sha256") if isinstance(gen, dict) else "") or "")
        or None
    )
    executed_stages = list(manifest.get("executed_stages") or [])

    spec_file = p / SPEC_FILENAME
    has_agent_spec = spec_file.is_file()

    warnings: list[str] = []
    stale = False
    external_origin = False
    reason = "fresh"

    if not artifact_version:
        if has_agent_spec:
            stale = True
            reason = "legacy_agent_build_without_manifest"
            warnings.append(
                f"warn: this {TOOL_NAME} project contains `{SPEC_FILENAME}` but has no generator version manifest "
                f"(likely built by v1.5.0 or earlier); current tool is v{cur_ver}. "
                "Gate rules changed since then — rerun `sch-build` before trusting signoff results."
            )
        else:
            external_origin = True
            reason = "external_eprj3"
    elif parse_semver(artifact_version) < parse_semver(cur_ver):
        stale = True
        reason = "older_generator_version"
        ts_note = f" ({built_at})" if built_at else ""
        warnings.append(
            f"warn: this project was built by {TOOL_NAME} v{artifact_version}{ts_note}, "
            f"current tool is v{cur_ver}. Gate rules changed since then — rerun "
            "`sch-build` before trusting signoff results."
        )

    # Check on-disk schematic spec drift against recorded build hash
    spec_drift = False
    current_spec_sha: str | None = None
    if has_agent_spec:
        try:
            spec_obj = json.loads(spec_file.read_text(encoding="utf-8"))
            if isinstance(spec_obj, dict):
                current_spec_sha = compute_spec_sha256(spec_obj)
        except (OSError, ValueError):
            current_spec_sha = None
    if recorded_spec_sha and current_spec_sha and recorded_spec_sha != current_spec_sha:
        spec_drift = True
        if reason == "fresh":
            reason = "spec_sha256_drift"
        warnings.append(
            f"warn: on-disk `{SPEC_FILENAME}` changed after last `sch-build` "
            f"(spec_sha256 drift: built={recorded_spec_sha[:12]} vs current={current_spec_sha[:12]}) — "
            "rerun `sch-build` before trusting signoff results."
        )

    return {
        "applicable": True,
        "fresh": (not stale) and (not spec_drift),
        "stale": stale,
        "spec_drift": spec_drift,
        "external_origin": external_origin,
        "reason": reason,
        "artifact_version": artifact_version,
        "current_version": cur_ver,
        "built_at": built_at,
        "spec_sha256": recorded_spec_sha,
        "current_spec_sha256": current_spec_sha,
        "executed_stages": executed_stages,
        "warnings": warnings,
    }


def format_signoff_summary_markdown(report: dict[str, Any]) -> str:
    """Render a compact, tamper-evident Markdown tapeout sign-off card (`SIGNOFF_SUMMARY.md`)."""
    s = report.get("summary") or {}
    prov = report.get("provenance") or {}
    verdict = report.get("verdict", "UNKNOWN")
    def score(key, expected=0):
        if s.get(key) is None:
            return "UNMEASURED"
        if s[key] != expected:
            return "FAIL"
        if key == "lvs_error_count" and report.get("unmeasured_gates"):
            return "UNMEASURED"
        if key == "lint_errors" and s.get("lint_score") != 100:
            return "FAIL" if s.get("lint_score") is not None else "UNMEASURED"
        return "PASS"

    lines = [
        f"# Tapeout Sign-Off Card — `{report.get('pcb_title', 'PCB')}`",
        "",
        f"- **Verdict**: `{verdict}` (`exit_code={report.get('exit_code')}`, `completeness={report.get('completeness')}`)",
        f"- Scope · {report.get('scope')} / {report.get('source_kind')} · release eligible = false",
        f"- Missing · {', '.join(report.get('missing', [])) or 'none'}",
        f"- **Gate Summary**: `{s.get('gate_summary', 'N/A')}`",
        f"- **Tool / Artifact Version**: current `v{prov.get('current_version', _current_tool_version())}` | "
        f"artifact `{('v' + prov['artifact_version']) if prov.get('artifact_version') else 'UNKNOWN/LEGACY'}` | "
        f"fresh=`{prov.get('fresh')}` | spec_drift=`{prov.get('spec_drift')}`",
        f"- **Spec SHA-256**: `{prov.get('spec_sha256') or 'N/A'}`",
        f"- **Double-Reload Disk Parity**: `{s.get('double_reload_idempotent')}`",
        "",
        "## Gate Scorecard",
        "",
        "| Gate | Result | Details |",
        "|---|---|---|",
        f"| 4-Source / 3D Copper LVS | `{score('lvs_error_count')}` | "
        f"components={s.get('pcb_components', 0)}, fitted={s.get('expected_fitted_count', 0)}, "
        f"dnp={s.get('expected_dnp_count', 0)}, internal_lvs={s.get('internal_pcb_lvs_verified')} |",
        f"| Schematic ERC (`erc.js`) | `{score('erc_errors')}` | "
        f"errors={s.get('erc_errors', 'N/A')}, warnings={s.get('erc_warnings', 'N/A')} |",
        f"| Schematic Layout Lint (`lint-layout.js`) | `{score('lint_errors')}` | "
        f"score={s.get('lint_score', 'N/A')}/100, errors={s.get('lint_errors', 'N/A')}, warnings={s.get('lint_warnings', 'N/A')} |",
        f"| PCB Physical DRC (`drc.js`) | `{score('drc_errors')}` | "
        f"score={s.get('drc_score', 'N/A')}/100, errors={s.get('drc_errors', 'N/A')}, warnings={s.get('drc_warnings', 'N/A')} |",
        f"| SCH ↔ PCB Netcheck (`netcheck.js`) | `{score('netcheck_ok', True)}` | "
        f"netcheck_ok={s.get('netcheck_ok', 'N/A')} |",
        f"| PCB 10-Gate EMC / DFM Audit | `{score('pcb_10gate_passed', True)}` | "
        f"errors={s.get('pcb_10gate_errors', 'N/A')}, warnings={s.get('pcb_10gate_warnings', 'N/A')} |",
        "",
    ]
    stale_warns = prov.get("warnings") or []
    if stale_warns:
        lines.append("## Provenance Warnings")
        lines.append("")
        for w in stale_warns:
            lines.append(f"- {w}")
        lines.append("")

    if native:=report.get("native_batch"):
        lines.extend(["## Native batch", "",
                      f"- {native['id']} · revision {native['revision']} · client {native['client_version']}",
                      f"- Native schematic warnings {native['sch_warnings']} · PCB violations {native['pcb_violations']}",
                      f"- Compared connected pins {native['netlist']['native_connected_pins']} · project `{native['project_id']}`", ""])
    if review:=report.get("release_review"):
        lines.extend([f"- Review SHA-256 · `{review['sha256']}` · approval matches {review['approval_matches']}",""])
    artwork = report.get("artwork") or {}
    planes=artwork.get("plane_verification") or {}
    if planes.get("intent")=="declared":
        lines.extend(["## Reference planes",""])
        for row in planes["planes"]:
            minimum=(row.get("features") or {}).get("minimum_sample") or {}
            lines.append(f"- LID {row['layer']} · {row['net']} · common island {row['common_island']} · "
                         f"sampled width {minimum.get('width_mm','unmeasured')} mm at {minimum.get('at_mm','-')}")
            for path in row["paths"]:
                lines.append(f"  - {path['net']} · uncovered {path['uncovered_mm']} mm · excluded {path['excluded_mm']} mm")
        lines.append("")
    elif artwork.get("geometry_sha256"):
        lines.extend(["- Reference-plane intent unmeasured. No explicit plan evaluated.",""])
    if artwork.get("geometry_sha256"):
        lines.extend(["## Finished copper", "",
                      f"- {artwork['component_count']} components · {artwork['engine']}",
                      f"- Copper SHA-256 · `{artwork['geometry_sha256']}`",
                      f"- Grid {artwork['precision']['grid']} nm · sag {artwork['precision']['chord_sag']} nm · bounds agree"])
        if artwork.get("details"):
            details = artwork["details"]
            lines.append(f"- Reference · {details['reference_status']}")
            if details.get("reference_findings"):
                lines.append(f"- Reference findings · {', '.join(details['reference_findings'])}")
        for rule in artwork.get("exemptions", []):
            lines.append(f"- Bridge · {', '.join(rule['pins'])} · {rule['source']}")
        lines.append("")

    findings = report.get("findings") or []
    for title, severities in (("Blocking / Error Findings", {"blocker", "error"}), ("Warnings", {"warning"})):
        group = [f for f in findings if f.get("severity") in severities]
        lines.extend([f"## {title} ({len(group)})", ""])
        if not group:
            lines.append("- None.")
        for f in group[:40]:
            ref_lbl = f.get("ref") or f.get("item") or "N/A"
            msg_txt = f.get("message") or f.get("msg") or ""
            x_mm, y_mm = f.get("x_mm"), f.get("y_mm")
            coord_s = f" @ ({x_mm}, {y_mm}) mm" if x_mm is not None and y_mm is not None else ""
            code = f.get("code") or f.get("rule")
            lines.append(f"- **[{f['severity'].upper()}] `{code}`** (`{ref_lbl}`{coord_s}): {msg_txt}")
            if f.get("objects"):
                source = f["objects"][0]
                obj = source["kind"]
                if "operation" in source:
                    obj = f"object {source['operation']} ({obj}, {source['polarity']})"
                lines.append(f"  - Layer {source['layer']} · `{source['file']}` · line {source['line']} · {obj}")
            elif f.get("line"):
                lines.append(f"  - Layer {f.get('layer', '-')} · line {f['line']} · `{f.get('command', '')}`")
            if f.get("pins"):
                lines.append(f"  - Terminals · {', '.join(f.get('direct_pins') or f['pins'])}")
                others = sorted(set(f["pins"]) - set(f.get("direct_pins") or f["pins"]))
                if others:
                    lines.append(f"  - Also affected · {', '.join(others)}")
            if f.get("risk"):
                lines.append(f"  - Risk · {f['risk']} · gap {f.get('gap_nm', 'unknown')} nm")
            if f.get("detail_svg"):
                lines.append(f"  - [Inspect copper detail](<{f['detail_svg']}>)")
            if f.get("review"):
                lines.append(f"  - {f['review']}")
        if len(group) > 40:
            lines.append(f"- {len(group) - 40} more in the full JSON report.")
        lines.append("")
    return "\n".join(lines)
