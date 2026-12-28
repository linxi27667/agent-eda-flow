"""Validate a copied PCB in the installed EasyEDA client using the headless CLI."""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path
from typing import Any
from zipfile import BadZipFile, ZipFile

from .eprj3_bridge import run_eprj3_script

SCRIPT = Path(__file__).resolve().parent / "data" / "native_board_verification.js"


def run_native_board_action(
    project: Path,
    action: str,
    extra_args: dict[str, Any] | None = None,
    *,
    timeout_ms: int = 120000,
) -> dict[str, Any]:
    from .eda_client_bridge import resolve_client_mount_timeout_s

    mount_s = resolve_client_mount_timeout_s(project)
    eff_timeout_ms = max(int(timeout_ms), int((mount_s + 60.0) * 1000))
    args_payload: dict[str, Any] = {"action": action}
    if extra_args:
        args_payload.update(extra_args)
    call = run_eprj3_script(
        "eda",
        [
            "run",
            "--dir",
            str(project),
            "--file",
            str(SCRIPT),
            "--pcb",
            "--timeout",
            str(eff_timeout_ms),
            "--args",
            json.dumps(args_payload),
        ],
    )
    payload = call["data"]
    value = payload.get("value") if isinstance(payload, dict) else None
    if call["ok"] and isinstance(value, dict):
        return value
    error = payload.get("error") if isinstance(payload, dict) else None
    return {
        "passed": False,
        "error": error or call["stderr"] or call["stdout"] or "No client verification result",
    }


def verify_gerber_archive(encoded: str, required_files: set[str]) -> tuple[bytes, list[str]]:
    raw = base64.b64decode(encoded, validate=True)
    with ZipFile(io.BytesIO(raw)) as archive:
        files = archive.namelist()
        missing = {".gko", *required_files} - {Path(name).suffix.lower() for name in files}
        if missing:
            raise BadZipFile(
                f"Gerber archive is missing required layers or drills: {', '.join(sorted(missing))}"
            )
        invalid = archive.testzip()
        if invalid is not None:
            raise BadZipFile(f"Invalid Gerber archive member: {invalid}")
    return raw, files
