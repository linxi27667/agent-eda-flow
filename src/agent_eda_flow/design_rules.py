"""Unified five-category design rule foundation, blocker explainer, capability matrix, and config provenance (`v6.0`).

Separates immutable engineering facts, user-locked requirements, scoped engineering rules,
tradeable optimization preferences, and non-blocking historical references so CLI, MCP,
Studio, planners, and signoff checkers share one machine-readable source of truth.
"""

from __future__ import annotations

import fnmatch
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class RuleCategory(StrEnum):
    """Five-tier rule classification governing Agent authority and conflict handling."""

    ENGINEERING_FACT = "ENGINEERING_FACT"
    USER_LOCKED = "USER_LOCKED"
    SCOPED_ENGINEERING_RULE = "SCOPED_ENGINEERING_RULE"
    OPTIMIZATION_PREFERENCE = "OPTIMIZATION_PREFERENCE"
    HISTORICAL_REFERENCE = "HISTORICAL_REFERENCE"


RULE_CATEGORY_AUTHORITY: dict[RuleCategory, dict[str, Any]] = {
    RuleCategory.ENGINEERING_FACT: {
        "hard_blocker": True,
        "agent_may_modify_rule": False,
        "agent_may_switch_candidate": True,
        "default_conflict_policy": "rebind_candidate_or_report_infeasible",
        "guidance": (
            "Immutable physical, datasheet, or fab capability fact. Never rewrite the fact; "
            "switch part/process candidate and rebind verified provenance."
        ),
    },
    RuleCategory.USER_LOCKED: {
        "hard_blocker": True,
        "agent_may_modify_rule": False,
        "agent_may_switch_candidate": False,
        "default_conflict_policy": "reject_and_report_minimal_conflict",
        "guidance": (
            "Mandatory requirement locked by the user or project specification. All candidates "
            "must satisfy it; on conflict, report the minimal conflict set and relaxation impact "
            "without silently altering the requirement."
        ),
    },
    RuleCategory.SCOPED_ENGINEERING_RULE: {
        "hard_blocker": True,
        "agent_may_modify_rule": False,
        "agent_may_switch_candidate": True,
        "default_conflict_policy": "enforce_when_in_scope_else_justify",
        "guidance": (
            "Conditional engineering constraint scoped by part, interface, process, region, or "
            "revision. Enforce when scope matches, mark UNMEASURED when evidence is missing, "
            "and record explicit justification when scope does not apply."
        ),
    },
    RuleCategory.OPTIMIZATION_PREFERENCE: {
        "hard_blocker": False,
        "agent_may_modify_rule": True,
        "agent_may_switch_candidate": True,
        "default_conflict_policy": "allow_deviation_with_tradeoff",
        "guidance": (
            "Tradeable engineering preference (cost, footprint, orientation, default routing "
            "direction). May deviate while recording cost/benefit; upgrades to USER_LOCKED "
            "when explicitly mandated by the project."
        ),
    },
    RuleCategory.HISTORICAL_REFERENCE: {
        "hard_blocker": False,
        "agent_may_modify_rule": True,
        "agent_may_switch_candidate": True,
        "default_conflict_policy": "reference_only_never_block",
        "guidance": (
            "Historical board case or regression precedent. Useful for candidate generation and "
            "defect reproduction only; prohibited as a global hard restriction on new boards."
        ),
    },
}


class CapabilityStatus(StrEnum):
    """Honest status taxonomy for cross-layer and process capabilities."""

    SUPPORTED = "SUPPORTED"
    PARTIAL = "PARTIAL"
    UNMEASURED = "UNMEASURED"
    UNSUPPORTED = "UNSUPPORTED"
    NOT_APPLICABLE = "NOT_APPLICABLE"


def _coerce_category(value: RuleCategory | str) -> RuleCategory:
    if isinstance(value, RuleCategory):
        return value
    raw = str(value or "").strip().upper()
    try:
        return RuleCategory(raw)
    except ValueError as exc:
        raise ValueError(
            f"Unknown rule category {value!r}; expected one of {[c.value for c in RuleCategory]}"
        ) from exc


def _normalize_str_tuple(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        s = raw.strip()
        return (s,) if s else ()
    if isinstance(raw, Sequence):
        return tuple(str(x).strip() for x in raw if str(x).strip())
    raise ValueError(f"Expected string or sequence of strings, got {type(raw).__name__}")


@dataclass(frozen=True)
class DesignRule:
    """Machine-readable design rule shared across CLI, MCP, Studio, planners, and auditors."""

    rule_id: str
    category: RuleCategory
    source: str
    version: str
    scope: dict[str, Any]
    unit: str
    target: str
    check_method: str
    allow_alternative_search: bool
    conflict_policy: str
    invalidation_conditions: tuple[str, ...]
    summary: str = ""
    owner: str = ""
    location: str = ""
    alternative_actions: tuple[str, ...] = ()
    enabled: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "category", _coerce_category(self.category))
        for fname in ("rule_id", "source", "version", "target", "check_method", "conflict_policy"):
            val = getattr(self, fname)
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"DesignRule.{fname} must be a non-empty string")
            object.__setattr__(self, fname, val.strip())
        if not isinstance(self.unit, str):
            raise ValueError("DesignRule.unit must be a string")
        object.__setattr__(self, "unit", self.unit.strip())
        if not isinstance(self.scope, Mapping):
            raise ValueError("DesignRule.scope must be a mapping")
        object.__setattr__(self, "scope", dict(self.scope))
        if not isinstance(self.allow_alternative_search, bool):
            raise ValueError("DesignRule.allow_alternative_search must be a bool")
        object.__setattr__(
            self,
            "invalidation_conditions",
            _normalize_str_tuple(self.invalidation_conditions),
        )
        object.__setattr__(
            self,
            "alternative_actions",
            _normalize_str_tuple(self.alternative_actions),
        )
        if not isinstance(self.enabled, bool):
            raise ValueError("DesignRule.enabled must be a bool")

    def is_hard_blocker(self) -> bool:
        """Return True iff this rule category can legally block an action."""
        return self.enabled and bool(RULE_CATEGORY_AUTHORITY[self.category]["hard_blocker"])

    def matches_target(self, target: str, context: Mapping[str, Any] | None = None) -> bool:
        """Check whether this rule applies to `target` (supports exact, `kind:id`, and glob)."""
        t_norm = target.strip().lower()
        r_norm = self.target.strip().lower()
        if not t_norm:
            return False
        if r_norm == "*" or r_norm == t_norm:
            return True
        if fnmatch.fnmatchcase(t_norm, r_norm):
            return True
        if ":" in t_norm:
            t_kind, _, t_id = t_norm.partition(":")
            scope_kind = str(self.scope.get("target_kind") or "").strip().lower()
            if r_norm == t_id and (not scope_kind or scope_kind == t_kind):
                return True
            if r_norm == f"{t_kind}:*":
                return True
        if context:
            ctx_kind = str(context.get("target_kind") or "").strip().lower()
            if ctx_kind and r_norm == f"{ctx_kind}:{t_norm}":
                return True
        return False

    def matches_scope(
        self,
        context: Mapping[str, Any] | None = None,
        *,
        strict_scope: bool = False,
    ) -> tuple[bool, str]:
        """Evaluate whether `self.scope` applies in `context`, returning `(applies, reason)`."""
        if not self.scope:
            return True, "Global rule scope applies."
        ctx = dict(context or {})
        for key, expected in self.scope.items():
            if expected is None or expected == "*":
                continue
            if key not in ctx:
                if strict_scope:
                    return (
                        False,
                        f"Scope condition '{key}' (expected {expected!r}) is absent from context.",
                    )
                continue
            actual = ctx[key]
            if isinstance(expected, Mapping) and ({"min", "max"} & set(expected.keys())):
                if isinstance(actual, bool) or not isinstance(actual, (int, float)):
                    return (
                        False,
                        f"Scope condition '{key}' requires numeric range {dict(expected)}, got {actual!r}.",
                    )
                if "min" in expected and float(actual) < float(expected["min"]):
                    return (
                        False,
                        f"Scope condition '{key}' requires >= {expected['min']}, got {actual}.",
                    )
                if "max" in expected and float(actual) > float(expected["max"]):
                    return (
                        False,
                        f"Scope condition '{key}' requires <= {expected['max']}, got {actual}.",
                    )
                continue
            if isinstance(expected, (list, tuple, set, frozenset)):
                exp_list = list(expected)
                matched = False
                if isinstance(actual, str):
                    matched = actual.strip().lower() in {
                        str(x).strip().lower() for x in exp_list
                    }
                else:
                    matched = actual in exp_list
                if not matched:
                    return (
                        False,
                        f"Scope condition '{key}' requires one of {exp_list!r}, got {actual!r}.",
                    )
                continue
            if isinstance(expected, str) and isinstance(actual, str):
                if actual.strip().lower() != expected.strip().lower():
                    return (
                        False,
                        f"Scope condition '{key}' requires {expected!r}, got {actual!r}.",
                    )
            elif actual != expected:
                return (
                    False,
                    f"Scope condition '{key}' requires {expected!r}, got {actual!r}.",
                )
        return True, "All scope conditions match context."

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "category": self.category.value,
            "source": self.source,
            "version": self.version,
            "scope": dict(self.scope),
            "unit": self.unit,
            "target": self.target,
            "check_method": self.check_method,
            "allow_alternative_search": self.allow_alternative_search,
            "conflict_policy": self.conflict_policy,
            "invalidation_conditions": list(self.invalidation_conditions),
            "summary": self.summary,
            "owner": self.owner,
            "location": self.location,
            "alternative_actions": list(self.alternative_actions),
            "enabled": self.enabled,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DesignRule:
        return cls(
            rule_id=str(data["rule_id"]),
            category=_coerce_category(data["category"]),
            source=str(data["source"]),
            version=str(data["version"]),
            scope=dict(data.get("scope") or {}),
            unit=str(data.get("unit", "")),
            target=str(data["target"]),
            check_method=str(data["check_method"]),
            allow_alternative_search=bool(data.get("allow_alternative_search", False)),
            conflict_policy=str(data["conflict_policy"]),
            invalidation_conditions=_normalize_str_tuple(data.get("invalidation_conditions")),
            summary=str(data.get("summary", "")),
            owner=str(data.get("owner", "")),
            location=str(data.get("location", "")),
            alternative_actions=_normalize_str_tuple(data.get("alternative_actions")),
            enabled=bool(data.get("enabled", True)),
        )


def _default_alternative_actions(rule: DesignRule, action: str) -> list[str]:
    if rule.alternative_actions:
        return list(rule.alternative_actions)
    if rule.category == RuleCategory.ENGINEERING_FACT:
        return [
            "Switch to a compatible part, footprint, or fabrication stackup candidate and rebind provenance.",
            "Report capability gap rather than overriding verified physical facts.",
        ]
    if rule.category == RuleCategory.USER_LOCKED:
        return [
            f"Keep '{rule.target}' unchanged during '{action}' and explore alternative surrounding placements/routes.",
            "Present minimal conflict set and relaxation impact to the user for explicit approval.",
        ]
    if rule.category == RuleCategory.SCOPED_ENGINEERING_RULE:
        if rule.allow_alternative_search:
            return [
                f"Select an eligible alternative layer, corridor, or role outside rule '{rule.rule_id}'.",
                "Modify the upstream condition that triggered this scoped rule and invalidate stale evidence.",
            ]
        return [
            f"Satisfy scoped rule '{rule.rule_id}' within its active scope or document out-of-scope proof."
        ]
    if rule.category == RuleCategory.OPTIMIZATION_PREFERENCE:
        return [
            f"Deviate from preference '{rule.rule_id}' while logging cost, margin, and routability trade-offs."
        ]
    return [
        f"Treat historical case '{rule.rule_id}' as candidate inspiration only; do not block new designs."
    ]


def _normalize_target_and_context(
    target: str | Mapping[str, Any],
    context: Mapping[str, Any] | None,
) -> tuple[str, dict[str, Any]]:
    ctx = dict(context or {})
    if isinstance(target, Mapping):
        if "target" in target and target["target"]:
            target_str = str(target["target"]).strip()
        elif "kind" in target and "id" in target:
            target_str = f"{str(target['kind']).strip()}:{str(target['id']).strip()}"
            ctx.setdefault("target_kind", str(target["kind"]).strip())
        else:
            raise ValueError("Target mapping must provide 'target' or both 'kind' and 'id'")
        for k, v in target.items():
            if k not in {"target", "kind", "id"}:
                ctx.setdefault(k, v)
    else:
        target_str = str(target or "").strip()
    if not target_str:
        raise ValueError("target must be a non-empty string or target descriptor mapping")
    return target_str, ctx


def explain_blocker(
    target: str | Mapping[str, Any],
    rules: Sequence[DesignRule | Mapping[str, Any]],
    context: Mapping[str, Any] | None = None,
    *,
    strict_scope: bool = False,
) -> dict[str, Any]:
    """Explain why `target` cannot be moved, selected, or routed under `rules` and `context`.

    Returns structured blockers with blocker owner, rule_id, location, reason, conflict policy,
    and actionable alternatives, while keeping `OPTIMIZATION_PREFERENCE` advisory and ensuring
    `HISTORICAL_REFERENCE` never acts as a hard blocker.
    """
    target_str, ctx = _normalize_target_and_context(target, context)
    action = str(ctx.get("action") or "modify").strip()
    default_location = str(ctx.get("location") or target_str)

    blockers: list[dict[str, Any]] = []
    advisory_preferences: list[dict[str, Any]] = []
    ignored_historical: list[dict[str, Any]] = []
    out_of_scope: list[dict[str, Any]] = []

    for raw_rule in rules:
        rule = raw_rule if isinstance(raw_rule, DesignRule) else DesignRule.from_dict(raw_rule)
        if not rule.enabled:
            continue
        if not rule.matches_target(target_str, ctx):
            continue
        in_scope, scope_reason = rule.matches_scope(ctx, strict_scope=strict_scope)
        if not in_scope:
            out_of_scope.append(
                {
                    "rule_id": rule.rule_id,
                    "category": rule.category.value,
                    "source": rule.source,
                    "reason": scope_reason,
                }
            )
            continue

        blocker_owner = rule.owner or rule.source
        location = rule.location or str(rule.scope.get("location") or default_location)
        alts = _default_alternative_actions(rule, action)
        reason = rule.summary or (
            f"Rule {rule.rule_id} ({rule.category.value}) from {rule.source} v{rule.version} "
            f"constrains '{target_str}' during '{action}' via {rule.check_method}."
        )
        entry = {
            "rule_id": rule.rule_id,
            "category": rule.category.value,
            "blocker": blocker_owner,
            "owner": blocker_owner,
            "source": rule.source,
            "version": rule.version,
            "location": location,
            "scope": dict(rule.scope),
            "unit": rule.unit,
            "check_method": rule.check_method,
            "reason": reason,
            "conflict_policy": rule.conflict_policy,
            "allow_alternative_search": rule.allow_alternative_search,
            "alternative_actions": alts,
            "invalidation_conditions": list(rule.invalidation_conditions),
        }

        if rule.is_hard_blocker():
            blockers.append(entry)
        elif rule.category == RuleCategory.OPTIMIZATION_PREFERENCE:
            advisory_preferences.append(entry)
        elif rule.category == RuleCategory.HISTORICAL_REFERENCE:
            entry["non_blocking_reason"] = (
                "HISTORICAL_REFERENCE rules are advisory precedents only and are prohibited "
                "from acting as hard blockers on new designs."
            )
            ignored_historical.append(entry)

    all_alts: list[str] = []
    seen_alts: set[str] = set()
    for blk in blockers:
        for alt in blk["alternative_actions"]:
            if alt not in seen_alts:
                seen_alts.add(alt)
                all_alts.append(alt)

    return {
        "target": target_str,
        "action": action,
        "blocked": bool(blockers),
        "blocker_count": len(blockers),
        "blockers": blockers,
        "minimal_conflict_set": [b["rule_id"] for b in blockers],
        "alternative_actions": all_alts,
        "advisory_preferences": advisory_preferences,
        "ignored_historical_references": ignored_historical,
        "out_of_scope_rules": out_of_scope,
    }


def why_blocked(
    target: str | Mapping[str, Any],
    rules: Sequence[DesignRule | Mapping[str, Any]],
    context: Mapping[str, Any] | None = None,
    *,
    strict_scope: bool = False,
) -> dict[str, Any]:
    """Alias for `explain_blocker` returning blocker owner, rule_id, location, reason, and alternatives."""
    return explain_blocker(target, rules, context, strict_scope=strict_scope)


@dataclass(frozen=True)
class ProcessCapabilityEntry:
    """Honest per-process capability record separating 6 independent evidence columns."""

    key: str
    kind: str  # "layer_count" | "process_feature"
    layer_count: int | None
    status: CapabilityStatus
    supported: bool
    preset_codes: tuple[str, ...]
    via_types_supported: tuple[str, ...]
    evidence_columns: dict[str, str]
    gaps: tuple[str, ...]
    summary: str
    rejection_enforced: bool = True

    def __post_init__(self) -> None:
        # Rejecting an unsupported request is never counted as support.
        if self.status == CapabilityStatus.UNSUPPORTED and self.supported:
            raise ValueError(
                f"ProcessCapabilityEntry({self.key!r}): UNSUPPORTED entries must have supported=False"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "kind": self.kind,
            "layer_count": self.layer_count,
            "status": self.status.value,
            "supported": self.supported,
            "rejection_enforced": self.rejection_enforced,
            "preset_codes": list(self.preset_codes),
            "via_types_supported": list(self.via_types_supported),
            "evidence_columns": dict(self.evidence_columns),
            "gaps": list(self.gaps),
            "summary": self.summary,
        }


def _supported_columns(*, hardware_bringup: str = CapabilityStatus.UNMEASURED.value) -> dict[str, str]:
    return {
        "file_roundtrip": CapabilityStatus.SUPPORTED.value,
        "fab_capability_validation": CapabilityStatus.SUPPORTED.value,
        "routing_and_layer_semantics": CapabilityStatus.SUPPORTED.value,
        "verification_and_si_pi": CapabilityStatus.SUPPORTED.value,
        "manufacturing_export": CapabilityStatus.SUPPORTED.value,
        "hardware_bringup_evidence": hardware_bringup,
    }


def _unsupported_columns() -> dict[str, str]:
    return {
        "file_roundtrip": CapabilityStatus.UNSUPPORTED.value,
        "fab_capability_validation": CapabilityStatus.UNSUPPORTED.value,
        "routing_and_layer_semantics": CapabilityStatus.UNSUPPORTED.value,
        "verification_and_si_pi": CapabilityStatus.UNSUPPORTED.value,
        "manufacturing_export": CapabilityStatus.UNSUPPORTED.value,
        "hardware_bringup_evidence": CapabilityStatus.NOT_APPLICABLE.value,
    }


LAYER_CAPABILITY_MATRIX: dict[str, ProcessCapabilityEntry] = {
    "1L": ProcessCapabilityEntry(
        key="1L",
        kind="layer_count",
        layer_count=1,
        status=CapabilityStatus.UNSUPPORTED,
        supported=False,
        preset_codes=(),
        via_types_supported=(),
        evidence_columns=_unsupported_columns(),
        gaps=(
            "Single-sided copper carrier verification (proving zero opposite-side copper) is not implemented.",
            "No built-in 1L fab stackup preset, single-sided Gerber/drill export contract, or jumper-bridge routing model.",
            "Must fail honestly instead of silently promoting to 2L or 4L.",
        ),
        summary="1-layer single-sided PCB process is UNSUPPORTED; requests are rejected explicitly.",
    ),
    "2L": ProcessCapabilityEntry(
        key="2L",
        kind="layer_count",
        layer_count=2,
        status=CapabilityStatus.SUPPORTED,
        supported=True,
        preset_codes=("JLC-2L-1.6MM", "JLC-2L-1.2MM", "JLC-2L-1.0MM", "JLC-2L-0.8MM"),
        via_types_supported=("through_hole",),
        evidence_columns=_supported_columns(),
        gaps=(
            "No dedicated internal reference plane; controlled impedance relies on thick core or coplanar return.",
            "Blind/buried vias and BGA VIPPO are not supported on 2L.",
        ),
        summary="2-layer standard FR-4 through-hole process (4 built-in presets + custom stackup data).",
    ),
    "4L": ProcessCapabilityEntry(
        key="4L",
        kind="layer_count",
        layer_count=4,
        status=CapabilityStatus.SUPPORTED,
        supported=True,
        preset_codes=(
            "JLC04161H-7628",
            "JLC04161H-3313",
            "JLC04161H-1080",
            "JLC04161H-2116",
            "JLC04121H-7628",
            "JLC04121H-3313",
            "JLC04101H-3313",
            "JLC04101H-1080",
            "JLC04081H-3313",
            "JLC04162H-7628-2OZ",
        ),
        via_types_supported=("through_hole",),
        evidence_columns=_supported_columns(),
        gaps=(
            "BGA VIPPO resin-plugged via-in-pad requires 6L+ fab capability.",
            "Blind/buried vias are not supported.",
        ),
        summary="4-layer FR-4 through-hole process (10 built-in presets + custom stackup data).",
    ),
    "6L": ProcessCapabilityEntry(
        key="6L",
        kind="layer_count",
        layer_count=6,
        status=CapabilityStatus.SUPPORTED,
        supported=True,
        preset_codes=("JLC06161H-3313", "JLC06161H-2116", "JLC06161H-1080"),
        via_types_supported=("through_hole", "vippo_bga_through"),
        evidence_columns=_supported_columns(),
        gaps=("Blind/buried microvias and sequential lamination are not supported.",),
        summary="6-layer FR-4 through-hole + BGA VIPPO process (3 built-in presets + custom stackup data).",
    ),
    "8L": ProcessCapabilityEntry(
        key="8L",
        kind="layer_count",
        layer_count=8,
        status=CapabilityStatus.SUPPORTED,
        supported=True,
        preset_codes=("JLC08161H-3313", "JLC08161H-2116"),
        via_types_supported=("through_hole", "vippo_bga_through"),
        evidence_columns=_supported_columns(),
        gaps=("Blind/buried microvias and sequential lamination are not supported.",),
        summary="8-layer FR-4 through-hole + BGA VIPPO process (2 built-in presets + custom stackup data).",
    ),
    "10L": ProcessCapabilityEntry(
        key="10L",
        kind="layer_count",
        layer_count=10,
        status=CapabilityStatus.SUPPORTED,
        supported=True,
        preset_codes=("JLC10161H-3313",),
        via_types_supported=("through_hole", "vippo_bga_through"),
        evidence_columns=_supported_columns(),
        gaps=("Only one built-in 10L preset (3313); alternate 10L builds require custom_stackup data.",),
        summary="10-layer FR-4 through-hole + BGA VIPPO process (1 built-in preset + custom stackup data).",
    ),
    "12L": ProcessCapabilityEntry(
        key="12L",
        kind="layer_count",
        layer_count=12,
        status=CapabilityStatus.SUPPORTED,
        supported=True,
        preset_codes=("JLC12161H-3313", "JLC12161H-1080"),
        via_types_supported=("through_hole", "vippo_bga_through"),
        evidence_columns=_supported_columns(),
        gaps=("Blind/buried microvias, back-drilling, and sequential HDI lamination are not supported.",),
        summary="12-layer FR-4 through-hole + BGA VIPPO process (2 built-in presets + custom stackup data).",
    ),
    "14L": ProcessCapabilityEntry(
        key="14L",
        kind="layer_count",
        layer_count=14,
        status=CapabilityStatus.UNSUPPORTED,
        supported=False,
        preset_codes=(),
        via_types_supported=(),
        evidence_columns=_unsupported_columns(),
        gaps=(
            "No verified 14-layer fab stackup cross-sections, master routing/plane profile, or symbolic layer schema beyond inner10 (12L).",
            "14L Gerber/drill signoff and native round-trip verification have not been implemented.",
            "Must fail honestly instead of silently aliasing to 8L or 12L.",
        ),
        summary="14-layer PCB process is UNSUPPORTED; requests are rejected explicitly.",
    ),
    "16L": ProcessCapabilityEntry(
        key="16L",
        kind="layer_count",
        layer_count=16,
        status=CapabilityStatus.UNSUPPORTED,
        supported=False,
        preset_codes=(),
        via_types_supported=(),
        evidence_columns=_unsupported_columns(),
        gaps=(
            "No verified 16-layer fab stackup cross-sections, master routing/plane profile, or inner11..inner14 routing/export signoff.",
            "High-aspect-ratio drill/back-drill rules for 16L are not modeled.",
            "Must fail honestly instead of silently aliasing to 8L or 12L.",
        ),
        summary="16-layer PCB process is UNSUPPORTED; requests are rejected explicitly.",
    ),
    "32L": ProcessCapabilityEntry(
        key="32L",
        kind="layer_count",
        layer_count=32,
        status=CapabilityStatus.UNSUPPORTED,
        supported=False,
        preset_codes=(),
        via_types_supported=(),
        evidence_columns=_unsupported_columns(),
        gaps=(
            "No 32-layer fab stackup cross-sections, backplane aspect-ratio/back-drill rules, or verified 32L routing/Gerber signoff.",
            "Native eprj3 writer range check alone does not constitute 32L layout or signoff support.",
            "Must fail honestly instead of silently aliasing to 8L or 12L.",
        ),
        summary="32-layer PCB process is UNSUPPORTED; requests are rejected explicitly.",
    ),
    "BLIND_BURIED_VIA": ProcessCapabilityEntry(
        key="BLIND_BURIED_VIA",
        kind="process_feature",
        layer_count=None,
        status=CapabilityStatus.UNSUPPORTED,
        supported=False,
        preset_codes=(),
        via_types_supported=(),
        evidence_columns=_unsupported_columns(),
        gaps=(
            "Parser, writer, routers, and Gerber/Excellon export only model full-span through-hole vias (start=1, end=N).",
            "Per-drill-pair span clearance, lamination cycle grouping, and multi-file NC drill export are not implemented.",
        ),
        summary="Blind and buried vias are UNSUPPORTED; only full-span through-hole vias (and 6L+ BGA VIPPO) are modeled.",
    ),
    "HDI_MICROVIA": ProcessCapabilityEntry(
        key="HDI_MICROVIA",
        kind="process_feature",
        layer_count=None,
        status=CapabilityStatus.UNSUPPORTED,
        supported=False,
        preset_codes=(),
        via_types_supported=(),
        evidence_columns=_unsupported_columns(),
        gaps=(
            "Laser-drilled microvias (1+N+1 / 2+N+2 / any-layer HDI), stacked/staggered reliability checks, and <3 mil mSAP rules are not implemented.",
            "No sequential build-up dielectric stackup or laser drill export support.",
        ),
        summary="HDI laser microvia and sequential build-up processes are UNSUPPORTED.",
    ),
    "RIGID_FLEX": ProcessCapabilityEntry(
        key="RIGID_FLEX",
        kind="process_feature",
        layer_count=None,
        status=CapabilityStatus.UNSUPPORTED,
        supported=False,
        preset_codes=(),
        via_types_supported=(),
        evidence_columns=_unsupported_columns(),
        gaps=(
            "Zone-dependent stackup transitions (rigid vs flex layer counts), bend-radius DRC, coverlay/stiffener layers, and hatched flex ground rules are not implemented.",
            "Outline and fabrication export assume a single uniform rigid stackup across the entire board.",
        ),
        summary="Rigid-flex and flex-circuit processes are UNSUPPORTED.",
    ),
}

SUPPORTED_LAYER_COUNTS: tuple[int, ...] = tuple(
    sorted(
        entry.layer_count
        for entry in LAYER_CAPABILITY_MATRIX.values()
        if entry.kind == "layer_count" and entry.supported and entry.layer_count is not None
    )
)


def list_supported_layer_counts() -> tuple[int, ...]:
    """Return the exact sorted tuple of supported copper layer counts `(2, 4, 6, 8, 10, 12)`."""
    return SUPPORTED_LAYER_COUNTS


def get_layer_capability(key_or_layers: int | str) -> ProcessCapabilityEntry:
    """Look up honest process capability by integer layer count or matrix key (`'1L'`, `'HDI_MICROVIA'`, etc.)."""
    if isinstance(key_or_layers, bool):
        raise ValueError("Layer capability key cannot be a boolean")
    if isinstance(key_or_layers, int):
        n = key_or_layers
        k = f"{n}L"
        if k in LAYER_CAPABILITY_MATRIX:
            return LAYER_CAPABILITY_MATRIX[k]
        return ProcessCapabilityEntry(
            key=k,
            kind="layer_count",
            layer_count=n,
            status=CapabilityStatus.UNSUPPORTED,
            supported=False,
            preset_codes=(),
            via_types_supported=(),
            evidence_columns=_unsupported_columns(),
            gaps=(
                f"Layer count {n} is not in supported set {list(SUPPORTED_LAYER_COUNTS)}.",
                "No built-in stackup geometry, master routing/plane profile, or verified fabrication signoff exists.",
                "Must fail honestly instead of silently aliasing to an adjacent layer count.",
            ),
            summary=f"{n}-layer PCB process is UNSUPPORTED; requests are rejected explicitly.",
        )

    raw = str(key_or_layers or "").strip().upper()
    if raw in LAYER_CAPABILITY_MATRIX:
        return LAYER_CAPABILITY_MATRIX[raw]
    if raw.isdigit():
        return get_layer_capability(int(raw))
    if raw.endswith("L") and raw[:-1].isdigit():
        return get_layer_capability(int(raw[:-1]))
    raise ValueError(
        f"Unknown capability key {key_or_layers!r}; known keys: {sorted(LAYER_CAPABILITY_MATRIX)}"
    )


@dataclass
class ResolvedDesignConfig:
    """Resolved project/board configuration with explicit per-key value & provenance tracking."""

    config_id: str = "default"
    values: dict[str, Any] = field(default_factory=dict)
    sources: dict[str, dict[str, Any]] = field(default_factory=dict)
    active_rules: tuple[DesignRule, ...] = ()
    invalidation_tokens: dict[str, str] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()

    def set_value(
        self,
        key: str,
        value: Any,
        *,
        source: str,
        category: RuleCategory | str = RuleCategory.OPTIMIZATION_PREFERENCE,
        rule_id: str = "",
        is_default: bool = False,
        raw_input: Any = None,
    ) -> None:
        cat = _coerce_category(category)
        k = str(key).strip()
        if not k:
            raise ValueError("Config key must be a non-empty string")
        self.values[k] = value
        self.sources[k] = {
            "source": str(source).strip() or "unknown",
            "category": cat.value,
            "rule_id": str(rule_id).strip(),
            "is_default": bool(is_default),
            "raw_input": raw_input,
        }

    def get(self, key: str, default: Any = None) -> Any:
        return self.values.get(key, default)

    def source_of(self, key: str) -> dict[str, Any] | None:
        entry = self.sources.get(key)
        return dict(entry) if entry is not None else None

    def defaults_used(self) -> list[str]:
        return sorted(k for k, meta in self.sources.items() if meta.get("is_default"))

    def user_locked_keys(self) -> list[str]:
        return sorted(
            k
            for k, meta in self.sources.items()
            if meta.get("category") == RuleCategory.USER_LOCKED.value
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_id": self.config_id,
            "values": dict(self.values),
            "sources": {k: dict(v) for k, v in self.sources.items()},
            "defaults_used": self.defaults_used(),
            "user_locked_keys": self.user_locked_keys(),
            "active_rules": [r.to_dict() for r in self.active_rules],
            "invalidation_tokens": dict(self.invalidation_tokens),
            "warnings": list(self.warnings),
        }


def builtin_core_rules() -> tuple[DesignRule, ...]:
    """Canonical core rule set spanning all 5 categories for stackup & layer-eligibility governance."""
    return (
        DesignRule(
            rule_id="CORE_STACKUP_NO_SILENT_ALIAS",
            category=RuleCategory.ENGINEERING_FACT,
            source="agent-eda-flow.stackup_resolver",
            version="6.0",
            scope={"target_kind": "stackup"},
            unit="layers",
            target="stackup:*",
            check_method="resolve_stackup",
            allow_alternative_search=True,
            conflict_policy="reject_unsupported_or_conflicting_stackup",
            invalidation_conditions=("stackup_changed", "layer_count_changed"),
            summary="Layer count and stackup code must match a supported physical stackup; never silently alias or downgrade.",
            owner="stackup_resolver",
            alternative_actions=(
                "Select a supported layer count from (2, 4, 6, 8, 10, 12) with matching stackup preset.",
                "Provide a verified custom_stackup cross-section for a supported layer count.",
            ),
        ),
        DesignRule(
            rule_id="CORE_PLANE_LAYER_NO_SIGNAL_ROUTE",
            category=RuleCategory.SCOPED_ENGINEERING_RULE,
            source="agent-eda-flow.stackup_resolver",
            version="6.0",
            scope={"layer_role": "PLANE", "action": "route"},
            unit="layer_id",
            target="layer:*",
            check_method="resolve_eligible_layers",
            allow_alternative_search=True,
            conflict_policy="reject_explicit_plane_routing_conflict",
            invalidation_conditions=("layer_roles_swapped", "plane_layers_changed"),
            summary="Dedicated PLANE copper layers cannot carry signal, bus, or differential-pair routing.",
            owner="stackup_resolver",
            alternative_actions=(
                "Route on an eligible SIGNAL or MIXED copper layer.",
                "Swap layer roles via swap_layer_roles(...) and re-run reference-plane and impedance checks.",
            ),
        ),
        DesignRule(
            rule_id="CORE_VIPPO_MIN_6L",
            category=RuleCategory.ENGINEERING_FACT,
            source="jlcpcb.capabilities",
            version="2026",
            scope={"layers": [2, 4], "via_type": "vippo"},
            unit="layers",
            target="via:vippo",
            check_method="validate_via_capabilities",
            allow_alternative_search=True,
            conflict_policy="rebind_candidate_or_upgrade_layers",
            invalidation_conditions=("layer_count_changed", "fab_vendor_changed"),
            summary="Resin-plugged via-in-pad (VIPPO) is not available on standard 2L/4L processes.",
            owner="fab_capability_matrix",
            alternative_actions=(
                "Use dogbone fanout with standard through-hole vias on 2L/4L.",
                "Evaluate a 6L+ stackup candidate if fine-pitch BGA VIPPO is required.",
            ),
        ),
        DesignRule(
            rule_id="PREF_SINGLE_INNER_BUS_RIVER",
            category=RuleCategory.OPTIMIZATION_PREFERENCE,
            source="agent-eda-flow.master_rules",
            version="6.0",
            scope={"action": "route_bus"},
            unit="vias_per_net",
            target="bus:*",
            check_method="score_master_taishan_aesthetics",
            allow_alternative_search=True,
            conflict_policy="allow_deviation_with_tradeoff",
            invalidation_conditions=("layer_roles_swapped", "routing_layers_changed"),
            summary="Prefer keeping each parallel bus on a single eligible inner signal layer when available.",
            owner="master_rules",
            alternative_actions=(
                "Route the bus on eligible outer layers [1, 2] when all inner layers are dedicated planes.",
            ),
        ),
        DesignRule(
            rule_id="HIST_4L_INDUSTRIAL_L3_SPLIT",
            category=RuleCategory.HISTORICAL_REFERENCE,
            source="examples.case4_industrial_4l",
            version="4.0",
            scope={"layers": 4},
            unit="layer_id",
            target="layer:16",
            check_method="case_study_only",
            allow_alternative_search=True,
            conflict_policy="reference_only_never_block",
            invalidation_conditions=("new_board_project",),
            summary="Historical 4-layer industrial case placed split power islands on L3(16); reference only, never a hard block.",
            owner="historical_case_library",
        ),
    )
