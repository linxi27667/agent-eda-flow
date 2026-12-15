"""Single native export from a fresh, disposable board. No source changes or publication."""

from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from .evidence import digest, project_files, sha
from .quality_gate import compare_native_schematic_netlist

SCHEMA = "agent-eda-flow/native-batch/v1"
ROLES = {"gerber": "Gerber.zip", "bom": "BOM.csv", "cpl": "CPL.csv"}
PNG = b"\x89PNG\r\n\x1a\n"


def _save(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _artifacts(base):
    return {
        p.relative_to(base).as_posix(): sha(p.read_bytes())
        for folder in ("fab", "shots")
        for p in sorted((base / folder).rglob("*"))
        if p.is_file()
    } | {
        n: sha((base / n).read_bytes())
        for n in ("netlist.json", "client.json")
        if (base / n).is_file()
    }


def _read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _check_native(base, client, project):
    """Use the actual re-opened PCB, native files, screenshots and endpoint sets."""
    prep = client["rebuild"]
    readback = client["readback"]
    pcb = readback["pcb_drc"]
    sch = readback["sch_drc"]
    doctor = readback["doctor"]
    counts = sch.get("counts") or {}
    spec = project / "agent_sch_spec.json"
    netlist = _read(base / "netlist.json")
    if spec.is_file():
        spec_data = _read(spec)
    else:
        from .eprj3_parser import load_project_docs, parse_pcb_from_docs

        board = parse_pcb_from_docs(load_project_docs(project))
        spec_data = {
            "parts": [
                {"id": ref, "pins": {pad.num: pad.net for pad in comp.pads}}
                for ref, comp in board.components.items()
            ]
        }
    match = compare_native_schematic_netlist(spec_data, netlist)
    shots = readback["screenshots"]

    def complete_png(name):
        data = (base / "shots" / Path(name).name).read_bytes()
        return (
            len(data) > 45
            and data.startswith(PNG + b"\0\0\0\rIHDR")
            and data.endswith(b"IEND\xaeB\x60\x82")
            and int.from_bytes(data[16:20]) > 0
            and int.from_bytes(data[20:24]) > 0
            and b"IDAT" in data
        )

    def valid_shots(role):
        rows = shots[role].get("files") or shots[role].get("written") or []
        return bool(rows) and all(complete_png(row["file"]) for row in rows)

    gates = {
        "client": doctor.get("connected") is True
        and doctor.get("ok") is True
        and bool(doctor.get("version")),
        "saved": prep.get("saved") is True
        and prep.get("passed") is True
        and prep.get("zones_total") == prep.get("copper_regions_rebuilt")
        and prep.get("total_violations") == 0,
        "stable": digest(client["baseline"])
        == client["before_readback"]
        == client["after_readback"]
        == digest(project_files(project))
        and pcb.get("netlist_synced") is False,
        "pcb": pcb.get("passed") is True
        and pcb.get("total_violations") == 0
        and pcb.get("zones_total") == prep.get("zones_total"),
        "schematic": sch.get("passed") is True
        and counts.get("error") == counts.get("fatalError") == 0,
        "netlist": match["passed"] and bool(netlist.get("projectId")),
        "screenshots": valid_shots("schematic") and valid_shots("pcb"),
        "export": readback.get("ok") is True
        and readback["fab_export"].get("ok") is True
        and all(
            (base / "fab" / n).is_file() and (base / "fab" / n).stat().st_size
            for n in ROLES.values()
        ),
    }
    return {
        "passed": all(gates.values()),
        "checks": gates,
        "netlist": match,
        "project_id": netlist.get("projectId"),
        "client_version": doctor.get("version"),
        "sch_warnings": counts.get("warn"),
        "pcb_violations": pcb.get("total_violations"),
    }


def capture_batch(source: Path, destination: Path, revision: str, plane_plan: Path | None = None):
    from .eda_client_bridge import client_doctor, run_client_pcb_drc, run_client_verification

    source = source.resolve()
    destination = destination.resolve()
    if (
        not isinstance(revision, str)
        or not revision.strip()
        or not source.is_dir()
        or len(list(source.glob("*.eprj3"))) != 1
    ):
        raise ValueError("Supply a single project directory and a non-empty revision.")
    if destination.is_relative_to(source) or destination.exists():
        raise ValueError("Use a new batch directory outside the source project.")
    if any(p.is_symlink() or getattr(p, "is_junction", lambda: False)() for p in source.rglob("*")):
        raise ValueError("Linked project entries cannot be isolated.")
    plan_sha = sha(plane_plan.read_bytes()) if plane_plan else None
    doctor = client_doctor()
    if not doctor.get("ok") or not doctor.get("connected"):
        return {"ok": False, "doctor": doctor}
    start = datetime.now(UTC).isoformat()
    original = digest(project_files(source))
    board = destination / "board"
    destination.mkdir(parents=True, exist_ok=False)
    shutil.copytree(
        source, board, ignore=shutil.ignore_patterns(".git", ".venv", ".tmp", "__pycache__")
    )
    if original != digest(project_files(board)):
        raise ValueError("Source changed while copying the project.")
    # Each native call reopens the copied project in a fresh, headless CLI session.
    prep = run_client_pcb_drc(board, rebuild_pours=True)
    if not prep["saved"] or prep.get("error"):
        _save(destination / "client.json", {"rebuild": prep})
        return {"ok": False, "stage": "rebuild", "rebuild": prep}
    # The first open writes the document index and normalizes the SCH container
    # terminator. Finish this pass before taking the byte-exact baseline.
    warm = run_client_verification(board, run_sch_drc=True, run_pcb_drc=False, rebuild_pours=False)
    if not warm.get("client_available"):
        return {"ok": False, "stage": "warm-up", "doctor": warm.get("doctor")}
    baseline = project_files(board)
    before = digest(baseline)
    verification = run_client_verification(
        board,
        run_pcb_drc=True,
        rebuild_pours=False,
        export_netlist_path=destination / "netlist.json",
        export_fab_dir=destination / "fab",
        screenshot_dir=destination / "shots",
    )
    after = digest(project_files(board))
    client = {
        "rebuild": prep,
        "baseline": baseline,
        "warmup": warm,
        "readback": verification,
        "before_readback": before,
        "after_readback": after,
    }
    _save(destination / "client.json", client)
    if digest(project_files(source)) != original:
        return {"ok": False, "stage": "source-changed"}
    try:
        result = _check_native(destination, client, board)
    except (KeyError, TypeError, ValueError, OSError) as exc:
        return {"ok": False, "stage": "missing-artifact", "error": str(exc)}
    manifest = {
        "schema": SCHEMA,
        "id": uuid4().hex,
        "started_utc": start,
        "completed_utc": datetime.now(UTC).isoformat(),
        "revision": revision,
        "variant": None,
        "source": original,
        "board": after,
        "files": _artifacts(destination),
        "plane_plan": plan_sha,
        "native": result,
    }
    path = destination / "batch.json"
    _save(path, manifest)
    return {
        "ok": result["passed"],
        "batch": str(path),
        "batch_sha256": sha(path.read_bytes()),
        "native": result,
    }


def validate_batch(path, project, revision, variant, plane_hash, fab):
    """Recompute hashes from the actual inputs. A matching manifest is not an approval."""
    base = path.parent
    blob = path.read_bytes()
    manifest = json.loads(blob.decode("utf-8-sig"))
    if not isinstance(manifest, dict) or manifest.get("schema") != SCHEMA:
        raise ValueError("Invalid native batch schema")
    if not all(
        manifest.get(key) for key in ("id", "started_utc", "completed_utc", "source", "board")
    ):
        raise ValueError("Incomplete native batch identity")
    digest_map = _artifacts(base)
    if (
        not revision
        or revision != manifest.get("revision")
        or variant is not None
        or manifest["variant"] is not None
    ):
        raise ValueError("Revision or assembly variant differs from capture")
    if manifest.get("plane_plan") != plane_hash:
        raise ValueError("Plane plan differs from capture")
    if manifest["board"] != digest(project_files(project)):
        raise ValueError("Project files differ from capture")
    if not set(manifest["files"]).issubset(digest_map):
        raise FileNotFoundError("Native batch is missing an artifact")
    if digest_map != manifest["files"]:
        raise ValueError("Changed native artifacts")
    if not fab or fab.source_kind != "external_unbound":
        raise ValueError("An external, non-fixture Gerber ZIP is required")
    for key, file in ROLES.items():
        if not digest_map.get("fab/" + file) or digest_map["fab/" + file] != fab.hashes.get(
            "gerber_zip" if key == "gerber" else key
        ):
            raise ValueError(f"Submitted {key} does not match this export")
    client = _read(base / "client.json")
    result = _check_native(base, client, project)
    if manifest["native"] != result or not result["passed"]:
        raise ValueError("Native save, DRC, reload, screenshots or netlist checks failed")
    if digest_map != _artifacts(base) or path.read_bytes() != blob:
        raise ValueError("Export changed during verification")
    return {"id": manifest["id"], "revision": revision, "sha256": sha(blob), **result}


def bind_evidence(report, project, fab, native_batch, revision, release_check, self_test):
    """Attach native decisions before the final W1 aggregation."""
    hashes = report["input_hashes"]
    flags = report["unmeasured_gates"]
    if native_batch:
        try:
            if (
                not revision
                or not fab
                or not all(fab.hashes.get(key) for key in ("gerber_zip", "bom", "cpl"))
            ):
                raise FileNotFoundError("Provide revision, Gerber ZIP, BOM and CPL")
            native = validate_batch(
                native_batch,
                project,
                revision,
                report["variant_name"],
                hashes.get("plane_plan"),
                fab,
            )
            hashes["native_batch"] = native["sha256"]
            report["native_batch"] = native
            report["source_kind"] = "native_batch_matched"
        except (OSError, KeyError, TypeError, AttributeError, ValueError) as exc:
            missing = isinstance(exc, OSError)
            if missing:
                flags.append("NATIVE_EVIDENCE_MISSING")
            report["findings"].append(
                {
                    "code": "NATIVE_EVIDENCE_MISSING" if missing else "NATIVE_BATCH_MISMATCH",
                    "severity": "warning" if missing else "error",
                    "ref": "batch",
                    "message": str(exc),
                }
            )
    if not release_check:
        return
    if not (report.get("native_batch") or {}).get("passed"):
        flags.append("RELEASE_NATIVE_BATCH")
    if (
        self_test
        or report["lvs_only"]
        or not report["strict_freshness"]
        or not report["require_full_fab"]
    ):
        flags.append("RELEASE_FULL_STRICT_RUN")
    planes = report["artwork"].get("plane_verification") or {}
    if planes.get("intent") != "declared" or not any(p["paths"] for p in planes.get("planes", [])):
        flags.append("RELEASE_PLANE_INTENT")
    if not report["summary"].get("full_stack_gates_checked") or not report["provenance"].get(
        "fresh"
    ):
        flags.append("RELEASE_FRESH_FULL_STACK")
    if not hashes.get("finished_copper"):
        flags.append("RELEASE_COPPER")
    # Independent, operator-managed pin of a reviewed result. It cannot be set by an
    # MCP argument, by the batch manifest or by the project being checked.
    import os

    review = digest(
        {
            "schema": "agent-eda-flow/review/v1",
            "inputs": hashes,
            "revision": revision,
            "required_summary": report["summary"],
            "checks": report["findings"],
        }
    )
    approved = os.environ.get("AGENT_EDA_APPROVED_REVIEW_SHA256", "") == review
    report["release_review"] = {"sha256": review, "approval_matches": approved}
    if not approved:
        flags.append("RELEASE_APPROVAL")
