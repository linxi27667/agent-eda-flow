"""Core specifications, context, and 3-state verdict contracts for the Wave 8.0 plugin bus."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

PluginVerdict = Literal["PASS", "FAIL", "UNMEASURED"]

VERDICT_PASS: PluginVerdict = "PASS"
VERDICT_FAIL: PluginVerdict = "FAIL"
VERDICT_UNMEASURED: PluginVerdict = "UNMEASURED"

VERDICT_EXIT_CODES: dict[str, int] = {
    VERDICT_PASS: 0,
    VERDICT_FAIL: 1,
    VERDICT_UNMEASURED: 2,
}

VALID_VERDICTS: frozenset[str] = frozenset(VERDICT_EXIT_CODES)
VALID_CATEGORIES: frozenset[str] = frozenset(
    {"simulation", "manufacturing", "firmware", "review", "physics", "custom"}
)
VALID_STAGES: frozenset[str] = frozenset({"schematic", "pcb", "signoff", "audit", "review"})
VALID_SOURCES: frozenset[str] = frozenset(
    {"builtin", "project-dropin", "user-dropin", "env-dropin", "entrypoint"}
)

PLUGIN_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


def validate_plugin_name(name: str) -> str:
    """Validate and return a canonical plugin slug (`[a-z0-9][a-z0-9_-]*`)."""
    cleaned = str(name or "").strip()
    if not PLUGIN_NAME_RE.fullmatch(cleaned):
        raise ValueError(
            f"Invalid plugin name '{name}': must match '^[a-z0-9][a-z0-9_-]*$' "
            "(lowercase letters, digits, hyphens, underscores)."
        )
    return cleaned


@dataclass(frozen=True)
class PluginSpec:
    """Immutable metadata contract describing a hot-pluggable EDA capability."""

    name: str
    version: str
    title: str
    description: str
    category: str
    default_enabled: bool = False
    optional_deps: tuple[str, ...] = ()
    stages: tuple[str, ...] = ("audit",)
    author: str = "agent-eda-flow"
    source: str = "builtin"
    module_path: str = ""

    def __post_init__(self) -> None:
        validate_plugin_name(self.name)
        if not str(self.version or "").strip():
            raise ValueError(f"Plugin '{self.name}' must declare a non-empty version.")
        if self.category not in VALID_CATEGORIES:
            raise ValueError(
                f"Plugin '{self.name}' has unsupported category '{self.category}'. "
                f"Expected one of: {sorted(VALID_CATEGORIES)}."
            )
        if self.source not in VALID_SOURCES:
            raise ValueError(
                f"Plugin '{self.name}' has unsupported source '{self.source}'. "
                f"Expected one of: {sorted(VALID_SOURCES)}."
            )
        deps_tuple = tuple(str(d).strip() for d in self.optional_deps if str(d).strip())
        stages_tuple = tuple(str(s).strip() for s in self.stages if str(s).strip())
        if not stages_tuple:
            raise ValueError(f"Plugin '{self.name}' must declare at least one pipeline stage.")
        bad_stages = [s for s in stages_tuple if s not in VALID_STAGES]
        if bad_stages:
            raise ValueError(
                f"Plugin '{self.name}' declares unsupported stage(s) {bad_stages}. "
                f"Expected subset of: {sorted(VALID_STAGES)}."
            )
        object.__setattr__(self, "optional_deps", deps_tuple)
        object.__setattr__(self, "stages", stages_tuple)

    def with_source(self, source: str, module_path: str = "") -> PluginSpec:
        """Return a copy stamped with the effective discovery source and module path."""
        return replace(self, source=source, module_path=module_path)

    def to_dict(self) -> dict[str, Any]:
        """Serialize spec metadata into a JSON-friendly dictionary."""
        return {
            "name": self.name,
            "version": self.version,
            "title": self.title,
            "description": self.description,
            "category": self.category,
            "default_enabled": self.default_enabled,
            "optional_deps": list(self.optional_deps),
            "stages": list(self.stages),
            "author": self.author,
            "source": self.source,
            "module_path": self.module_path,
        }


@dataclass
class PluginContext:
    """Execution context passed to a plugin's `run(ctx)` entrypoint."""

    project_path: Path
    stage: str = "audit"
    params: dict[str, Any] = field(default_factory=dict)
    out_dir: Path | None = None
    config: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.project_path = Path(self.project_path)
        if self.out_dir is not None:
            self.out_dir = Path(self.out_dir)
        self.params = dict(self.params or {})
        self.config = dict(self.config or {})


@dataclass
class PluginResult:
    """Standardized 3-state (`PASS=0 / FAIL=1 / UNMEASURED=2`) plugin execution outcome."""

    plugin: str
    version: str
    verdict: str
    exit_code: int
    summary: str
    metrics: dict[str, Any] = field(default_factory=dict)
    findings: list[dict[str, Any]] = field(default_factory=list)
    artifacts: dict[str, str] = field(default_factory=dict)
    duration_ms: float = 0.0
    error: str | None = None

    def __post_init__(self) -> None:
        norm_verdict = str(self.verdict or "").strip().upper()
        if norm_verdict not in VERDICT_EXIT_CODES:
            norm_verdict = VERDICT_UNMEASURED
        self.verdict = norm_verdict
        self.exit_code = VERDICT_EXIT_CODES[norm_verdict]
        self.duration_ms = round(max(0.0, float(self.duration_ms or 0.0)), 3)
        self.metrics = dict(self.metrics or {})
        self.findings = [
            dict(item) if isinstance(item, Mapping) else {"message": str(item)}
            for item in (self.findings or [])
        ]
        self.artifacts = {str(k): str(v) for k, v in (self.artifacts or {}).items()}
        if self.error is not None:
            self.error = str(self.error)

    def to_dict(self) -> dict[str, Any]:
        """Serialize result into a JSON-friendly dictionary."""
        return {
            "plugin": self.plugin,
            "version": self.version,
            "verdict": self.verdict,
            "passed": self.verdict == VERDICT_PASS,
            "exit_code": self.exit_code,
            "summary": self.summary,
            "metrics": dict(self.metrics),
            "findings": list(self.findings),
            "artifacts": dict(self.artifacts),
            "duration_ms": self.duration_ms,
            "error": self.error,
        }


@dataclass(frozen=True)
class PluginHandler:
    """Binding of a `PluginSpec` with its executable `run` handler and optional `doctor` probe."""

    spec: PluginSpec
    run: Callable[[PluginContext], PluginResult | dict[str, Any]]
    doctor: Callable[[], dict[str, Any]] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.spec, PluginSpec):
            raise TypeError(f"PluginHandler.spec must be a PluginSpec, got {type(self.spec).__name__}")
        if not callable(self.run):
            raise TypeError(f"PluginHandler.run for '{self.spec.name}' must be callable.")
        if self.doctor is not None and not callable(self.doctor):
            raise TypeError(f"PluginHandler.doctor for '{self.spec.name}' must be callable or None.")

    def with_source(self, source: str, module_path: str = "") -> PluginHandler:
        """Return a handler copy with updated discovery source metadata on its spec."""
        return replace(self, spec=self.spec.with_source(source=source, module_path=module_path))


def _coerce_verdict(raw_verdict: Any, *, passed: Any = None, ok: Any = None) -> PluginVerdict:
    if raw_verdict is not None:
        candidate = str(raw_verdict).strip().upper()
        if candidate == VERDICT_PASS:
            return VERDICT_PASS
        if candidate == VERDICT_FAIL:
            return VERDICT_FAIL
        if candidate == VERDICT_UNMEASURED:
            return VERDICT_UNMEASURED
        return VERDICT_UNMEASURED
    if isinstance(passed, bool):
        return VERDICT_PASS if passed else VERDICT_FAIL
    if isinstance(ok, bool):
        return VERDICT_PASS if ok else VERDICT_FAIL
    return VERDICT_UNMEASURED


def normalize_result(
    plugin_name: str,
    version: str,
    raw: Any,
    duration_ms: float = 0.0,
) -> PluginResult:
    """Normalize a raw plugin return value into a strict 3-state `PluginResult` (`0 / 1 / 2`)."""
    eff_dur = round(max(0.0, float(duration_ms or 0.0)), 3)

    if isinstance(raw, PluginResult):
        verdict = _coerce_verdict(raw.verdict)
        dur = eff_dur if eff_dur > 0.0 else raw.duration_ms
        return PluginResult(
            plugin=raw.plugin or plugin_name,
            version=raw.version or version,
            verdict=verdict,
            exit_code=VERDICT_EXIT_CODES[verdict],
            summary=str(raw.summary or f"{plugin_name}: {verdict}"),
            metrics=dict(raw.metrics),
            findings=list(raw.findings),
            artifacts=dict(raw.artifacts),
            duration_ms=dur,
            error=raw.error,
        )

    if isinstance(raw, Mapping):
        verdict = _coerce_verdict(
            raw.get("verdict"),
            passed=raw.get("passed"),
            ok=raw.get("ok"),
        )
        raw_metrics = raw.get("metrics")
        metrics: dict[str, Any] = dict(raw_metrics) if isinstance(raw_metrics, Mapping) else {}

        raw_summary = raw.get("summary")
        if isinstance(raw_summary, Mapping):
            for k, v in raw_summary.items():
                metrics.setdefault(str(k), v)
            summary_str = str(raw.get("message") or f"{plugin_name}: {verdict}")
        elif raw_summary:
            summary_str = str(raw_summary)
        else:
            summary_str = str(raw.get("message") or f"{plugin_name}: {verdict}")

        raw_findings = raw.get("findings")
        findings: list[dict[str, Any]] = []
        if isinstance(raw_findings, list):
            for item in raw_findings:
                findings.append(dict(item) if isinstance(item, Mapping) else {"message": str(item)})

        raw_artifacts = raw.get("artifacts")
        artifacts: dict[str, str] = {}
        if isinstance(raw_artifacts, Mapping):
            artifacts = {str(k): str(v) for k, v in raw_artifacts.items() if v is not None}

        raw_dur = raw.get("duration_ms")
        dur = eff_dur
        if dur <= 0.0 and isinstance(raw_dur, (int, float)) and not isinstance(raw_dur, bool):
            dur = round(max(0.0, float(raw_dur)), 3)

        raw_err = raw.get("error")
        err_str = str(raw_err) if raw_err is not None and str(raw_err).strip() else None

        return PluginResult(
            plugin=str(raw.get("plugin") or plugin_name),
            version=str(raw.get("version") or version),
            verdict=verdict,
            exit_code=VERDICT_EXIT_CODES[verdict],
            summary=summary_str,
            metrics=metrics,
            findings=findings,
            artifacts=artifacts,
            duration_ms=dur,
            error=err_str,
        )

    return PluginResult(
        plugin=plugin_name,
        version=version,
        verdict=VERDICT_UNMEASURED,
        exit_code=VERDICT_EXIT_CODES[VERDICT_UNMEASURED],
        summary=f"Plugin '{plugin_name}' returned unsupported result type '{type(raw).__name__}'.",
        duration_ms=eff_dur,
        error=f"Unsupported plugin return type: {type(raw).__name__}",
    )


def aggregate_verdicts(verdicts: Iterable[str]) -> tuple[PluginVerdict, int]:
    """Aggregate multiple plugin verdicts: any FAIL -> FAIL(1), else any UNMEASURED -> UNMEASURED(2), else PASS(0)."""
    seen_unmeasured = False
    for raw in verdicts:
        v = str(raw or "").strip().upper()
        if v == VERDICT_FAIL:
            return (VERDICT_FAIL, VERDICT_EXIT_CODES[VERDICT_FAIL])
        if v != VERDICT_PASS:
            seen_unmeasured = True
    if seen_unmeasured:
        return (VERDICT_UNMEASURED, VERDICT_EXIT_CODES[VERDICT_UNMEASURED])
    return (VERDICT_PASS, VERDICT_EXIT_CODES[VERDICT_PASS])
