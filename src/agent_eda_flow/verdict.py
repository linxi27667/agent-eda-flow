"""One decision for all consumers. A successful check is never a release authorization."""

from typing import Any

SCHEMA = "agent-eda-flow/verification/v1"
CODES = {"PASS": 0, "FAIL": 1, "UNMEASURED": 2}
FAB_GATE_PREFIXES = {
    "S1_PURE_SCHEMATIC_TOPOLOGY": ("S1_",),
    "S3_GERBER_ARTWORK_CONNECTIVITY": ("ARTWORK_", "FAB_", "DRILL_"),
    "S4_BOM_RECONCILIATION": ("BOM_",),
    "S4_CPL_POSE_AND_VARIANT": ("CPL_",),
}
STACK_CHECKS = ("erc_errors", "lint_errors", "drc_errors", "netcheck_ok", "pcb_10gate_passed")


def check(rule_id: str, result: bool | None, **detail: Any) -> dict[str, Any]:
    status = "UNMEASURED" if result is None else ("PASS" if result else "FAIL")
    return {"rule_id": rule_id, "verdict": status, **detail}


def decide(
    scope: str,
    source_kind: str,
    required: set[str],
    checks: list[dict[str, Any]],
    input_hashes: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Require positive evidence for every declared rule. Hard errors precede gaps."""
    rows = []
    seen = set()
    for raw in checks:
        key = raw["rule_id"]
        status = raw.get("verdict")
        rows.append(
            {
                **raw,
                "required": key in required,
                "verdict": status if status in CODES else "UNMEASURED",
            }
        )
        seen.add(key)
    for key in sorted(required - seen):
        rows.append(check(key, None, required=True, reason="no result"))
    missing = sorted(
        {row["rule_id"] for row in rows if row["required"] and row["verdict"] == "UNMEASURED"}
    )
    if not required:
        missing.append("REQUIRED_CHECKS")
    failed = any(row["verdict"] == "FAIL" and row["required"] for row in rows)
    verdict = "FAIL" if failed else ("UNMEASURED" if missing else "PASS")
    return {
        "schema": SCHEMA,
        "scope": scope,
        "source_kind": source_kind,
        "input_hashes": dict(input_hashes or {}),
        "checks": rows,
        "missing": missing,
        "required_checks": sorted(required),
        "eligible_for_release": False,
        "verdict": verdict,
        "passed": verdict == "PASS",
        "exit_code": CODES[verdict],
    }
