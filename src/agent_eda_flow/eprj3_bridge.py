"""Bridge to vendored official `easyeda-eprj3` (v2.2.11) & Industrial Block -> `design.json` exporter."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .blocks import instantiate_block

ALLOWED_EPRJ3_SCRIPTS = {
    "init": "init.js",
    "build": "build.js",
    "validate": "validate.js",
    "erc": "erc.js",
    "drc": "drc.js",
    "lint-layout": "lint-layout.js",
    "intent": "intent.js",
    "netcheck": "netcheck.js",
    "netlist": "netlist.js",
    "autofix": "autofix.js",
    "eda": "eda.js",
    "open": "open.js",
    "recipe": "recipe.js",
    "generate-symbol": "generate-symbol.js",
    "generate-footprint": "generate-footprint.js",
    "load-library": "load-library.js",
    "add-symbol": "add-symbol.js",
    "add-footprint": "add-footprint.js",
}


def get_vendor_eprj3_root() -> Path:
    repo_candidate = Path(__file__).resolve().parent.parent.parent / "vendor" / "easyeda-eprj3"
    if repo_candidate.is_dir():
        return repo_candidate
    raise FileNotFoundError(f"Vendored easyeda-eprj3 not found at {repo_candidate}")


def get_vendor_format_root() -> Path:
    repo_candidate = Path(__file__).resolve().parent.parent.parent / "vendor" / "easyeda-format"
    if repo_candidate.is_dir():
        return repo_candidate
    raise FileNotFoundError(f"Vendored easyeda-format not found at {repo_candidate}")


def run_eprj3_script(subcommand: str, script_args: list[str]) -> dict[str, Any]:
    """Invoke a vendored `easyeda-eprj3` Node.js script (`node >= 18`, zero npm deps)."""
    if subcommand not in ALLOWED_EPRJ3_SCRIPTS:
        raise ValueError(f"Unsupported eprj3 script '{subcommand}'. Valid: {sorted(ALLOWED_EPRJ3_SCRIPTS)}")
    node_bin = shutil.which("node")
    if not node_bin:
        raise RuntimeError("Node.js (>=18) is required on PATH to run easyeda-eprj3 scripts")

    root = get_vendor_eprj3_root()
    script_path = root / "scripts" / ALLOWED_EPRJ3_SCRIPTS[subcommand]
    proc = subprocess.run(
        [node_bin, str(script_path), *script_args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    stdout = proc.stdout.strip()
    parsed_json: Any = None
    if stdout.startswith(("{", "[")):
        try:
            parsed_json = json.loads(stdout)
        except json.JSONDecodeError:
            parsed_json = None
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "command": [subcommand, *script_args],
        "data": parsed_json,
        "stdout": stdout,
        "stderr": proc.stderr.strip(),
    }


def run_full_eprj3_gates(eprj3_dir: Path, *, drc_options: list[str] | None = None) -> dict[str, Any]:
    """Run all 4 offline `easyeda-eprj3` checks (`validate`, `erc`, `lint-layout`, `drc`) on a `.eprj3` folder."""
    target = str(eprj3_dir.resolve())
    val = run_eprj3_script("validate", ["--dir", target, "--json"])
    erc = run_eprj3_script("erc", ["--dir", target, "--json"])
    lint = run_eprj3_script("lint-layout", ["--dir", target, "--json"])
    drc = run_eprj3_script("drc", ["--dir", target, "--json", *(drc_options or [])])
    return {
        "passed": val["ok"] and erc["ok"] and lint["ok"] and drc["ok"],
        "validate": val["data"] if val["data"] is not None else val["stdout"],
        "erc": erc["data"] if erc["data"] is not None else erc["stdout"],
        "lint_layout": lint["data"] if lint["data"] is not None else lint["stdout"],
        "drc": drc["data"] if drc["data"] is not None else drc["stdout"],
    }


def _map_preset_symbol(ref_prefix: str) -> str:
    p = ref_prefix.upper()
    if p == "R":
        return "RES"
    if p == "C":
        return "CAP"
    if p == "L":
        return "IND"
    if p == "LED":
        return "LED"
    if p == "D":
        return "DIODE"
    return "IC"


def block_to_eprj3_fragment(
    block_id: str,
    instance_idx: int = 0,
    port_bindings: dict[str, str] | None = None,
    start_index: int = 1,
) -> dict[str, Any]:
    """Export an instantiated industrial circuit block into an `.eprj3` `design.json` fragment."""
    inst = instantiate_block(block_id, instance_idx=instance_idx, port_bindings=port_bindings)
    counters: dict[str, int] = {}
    eprj3_parts: list[dict[str, Any]] = []
    powers: set[str] = set()

    for part in inst["parts"]:
        pref = part["ref_prefix"]
        idx = counters.get(pref, start_index + instance_idx * 20)
        counters[pref] = idx + 1
        refdes = f"{pref}{idx}"

        pins_clean: dict[str, str] = {}
        for k, net in part["pins"].items():
            pins_clean[k] = net
            if net in {"GND", "AGND", "PGND", "VCC3V3", "VDD3V3", "VCC5V", "VDD24V", "VPP24V", "VCC3V8"}:
                powers.add(net)

        eprj3_parts.append(
            {
                "id": refdes,
                "symbol": _map_preset_symbol(pref),
                "footprint": part["footprint"],
                "value": part["value"] or part["mpn"],
                "mpn": part["mpn"],
                "lcsc": part["lcsc"],
                "dnp": part["dnp"],
                "pins": pins_clean,
            }
        )

    return {
        "schema": "agent-eda-flow/eprj3-block-fragment/v1",
        "block_id": inst["block_id"],
        "title": inst["title"],
        "instance": instance_idx,
        "powers": sorted(powers),
        "parts": eprj3_parts,
        "pcb_layout_redlines": inst["pcb_layout_redlines"],
    }
