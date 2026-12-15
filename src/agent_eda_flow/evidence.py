"""Stable evidence fingerprints. Preserve drawing order and hash the actual inputs."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any


def sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _canonical(value):
    if is_dataclass(value):
        value = asdict(value)
    if isinstance(value, dict):
        return {str(k): _canonical(v) for k, v in value.items()}
    if isinstance(value, (set, frozenset)):
        return sorted(_canonical(x) for x in value)
    if isinstance(value, (tuple, list)):
        return [_canonical(x) for x in value]
    if isinstance(value, float):
        return round(value, 10)
    if isinstance(value, Path):
        return value.as_posix()
    return value


def digest(value: Any) -> str:
    return sha(
        json.dumps(
            _canonical(value),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    )


def project_files(project: Path) -> dict[str, str]:
    if project.suffix.lower() == ".eprj3" and project.is_file():
        project = project.parent
    if project.is_file():
        return {project.name: sha(project.read_bytes())}
    suffixes = {".epcb2", ".esch2", ".epru", ".eprj3", ".ecfg", ".evar", ".enet"}
    return {
        p.relative_to(project).as_posix(): sha(p.read_bytes())
        for p in sorted(project.rglob("*"))
        if p.is_file()
        and (
            p.suffix.lower() in suffixes
            or p.name in {"agent_sch_spec.json", "agent_build_manifest.json"}
        )
    }


def write_report(report: dict, path: Path | None) -> dict:
    if path is None:
        return report
    from .provenance import format_signoff_summary_markdown

    md = Path(path)
    md.parent.mkdir(parents=True, exist_ok=True)
    companion = md.with_suffix(md.suffix + ".json")
    md.write_bytes(format_signoff_summary_markdown(report).encode())
    report.update(
        report_md=str(md.resolve()),
        report_json=str(companion.resolve()),
        markdown_sha256=sha(md.read_bytes()),
    )
    companion.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def compact_report(report: dict, limit: int = 5) -> dict:
    """Trim only after saving the exact decision and all raw results."""
    if not report.get("report_json"):
        return report
    fields = (
        "schema",
        "scope",
        "source_kind",
        "verdict",
        "passed",
        "exit_code",
        "eligible_for_release",
        "native_batch",
        "release_review",
        "input_hashes",
        "missing",
        "summary",
        "unmeasured_gates",
        "completeness",
        "report_json",
        "report_md",
    )
    issues = report["findings"]
    ordered = sorted(issues, key=lambda f: f.get("severity") not in {"error", "blocker"})
    return {
        **{k: report.get(k) for k in fields},
        "finding_count": len(issues),
        "findings": ordered[:limit],
        "check_count": len(report["checks"]),
        "checks": [r for r in report["checks"] if r["verdict"] != "PASS"][:limit],
    }
