"""Zero-dependency stdio MCP Server for `agent-eda-flow` v0.2.0 (11 tools, `.eprj3`-first)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .audit import audit_enet_data
from .blocks import get_block, instantiate_block, list_blocks
from .env_paths import detect_host_env
from .eprj3_bridge import (
    block_to_eprj3_fragment,
    get_vendor_eprj3_root,
    get_vendor_format_root,
    run_full_eprj3_gates,
)
from .eprj3_parser import extract_enet_from_project
from .handoff import write_handoff_files
from .pcb_audit import audit_pcb_file
from .spec_gate import init_task_workspace, validate_design_spec

TOOLS: list[dict[str, Any]] = [
    {
        "name": "eda_detect_env",
        "description": "Detect local EasyEDA Pro CLI, vendored eprj3 v2.2.11 engine, and safe external workspace root.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "eda_init_workspace",
        "description": "Create an Obsidian-isolated external workspace and generate the mandatory 5-table design-spec.md.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "board": {"type": "string"},
                "project_uuid": {"type": "string"},
                "work_dir": {"type": "string"},
            },
            "required": ["board"],
        },
    },
    {
        "name": "eda_spec_check",
        "description": "Validate that design-spec.md has all 5 hardware freeze tables filled with zero TBD placeholders.",
        "inputSchema": {
            "type": "object",
            "properties": {"spec_path": {"type": "string"}},
            "required": ["spec_path"],
        },
    },
    {
        "name": "eda_blocks_list",
        "description": "List the 13 production-verified EMC industrial & IoT circuit blocks.",
        "inputSchema": {
            "type": "object",
            "properties": {"category": {"type": "string"}},
        },
    },
    {
        "name": "eda_block_show",
        "description": "Inspect full LCSC C-codes, footprints, pin-net topology, and PCB layout redlines of a block.",
        "inputSchema": {
            "type": "object",
            "properties": {"block_id": {"type": "string"}},
            "required": ["block_id"],
        },
    },
    {
        "name": "eda_block_instantiate",
        "description": "Instantiate a verified circuit block with port bindings and isolated internal nets.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "block_id": {"type": "string"},
                "instance": {"type": "integer"},
                "port_bindings": {"type": "object"},
            },
            "required": ["block_id"],
        },
    },
    {
        "name": "eda_block_to_eprj3",
        "description": "Export a verified industrial circuit block as an EasyEDA Pro .eprj3 design.json parts/nets fragment.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "block_id": {"type": "string"},
                "instance": {"type": "integer"},
                "port_bindings": {"type": "object"},
            },
            "required": ["block_id"],
        },
    },
    {
        "name": "eda_audit_netlist",
        "description": "Run deterministic electrical, surge-derating, single-pin, stealth-short & BOM LCSC gates on .eprj3, .epro2, or .enet.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "enet_path": {"type": "string", "description": "Path to .eprj3 folder, .epro2 archive, or .enet file"},
                "spec_path": {"type": "string"},
            },
            "required": ["enet_path"],
        },
    },
    {
        "name": "eda_pcb_audit",
        "description": "Human-Draws, Agent-Audits: deep 4-layer EMC, 220VAC creepage, JLCPCB free-via & SMT tombstone audit on .eprj3 / .epro2 + Red-Circle SVG output.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string", "description": "Path to .eprj3 folder, .epcb2 file, or .epro2 archive"},
                "pcb_title": {"type": "string"},
                "svg_out": {"type": "string", "description": "Optional output path for numbered Red-Circle annotated SVG"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "eda_eprj3_gates",
        "description": "Run the 4 official easyeda-eprj3 v2.2.11 offline gates (validate, erc, lint-layout, drc) on an .eprj3 project folder.",
        "inputSchema": {
            "type": "object",
            "properties": {"eprj3_dir": {"type": "string"}},
            "required": ["eprj3_dir"],
        },
    },
    {
        "name": "eda_export_handoff",
        "description": "Export agent-mcu-flow hardware_spec.json, board_pins.h & 4-layer pcb_constraints.json directly from .eprj3, .epro2, or .enet.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "enet_path": {"type": "string", "description": "Path to .eprj3 folder, .epro2 archive, or .enet file"},
                "out_dir": {"type": "string"},
                "project": {"type": "string"},
            },
            "required": ["enet_path", "out_dir"],
        },
    },
]


def _load_any_netlist(path_str: str) -> dict[str, Any]:
    p = Path(path_str)
    if p.is_dir() or p.suffix.lower() in {".eprj3", ".epro2", ".epcb2", ".esch2", ".epru"}:
        return extract_enet_from_project(p)
    return json.loads(p.read_text(encoding="utf-8"))


def dispatch_tool(name: str, args: dict[str, Any]) -> Any:
    if name == "eda_detect_env":
        env = detect_host_env()
        return {
            "hostname": env.hostname,
            "easyeda_bin": str(env.easyeda_bin),
            "easyeda_exists": env.easyeda_bin.exists(),
            "abb_cli": str(env.abb_cli) if env.abb_cli else None,
            "vendor_eprj3_root": str(get_vendor_eprj3_root()),
            "vendor_format_root": str(get_vendor_format_root()),
            "work_root": str(env.work_root),
        }
    if name == "eda_init_workspace":
        wdir = Path(args["work_dir"]) if args.get("work_dir") else None
        return init_task_workspace(args["board"], args.get("project_uuid", ""), wdir)
    if name == "eda_spec_check":
        return validate_design_spec(Path(args["spec_path"]))
    if name == "eda_blocks_list":
        return list_blocks(args.get("category"))
    if name == "eda_block_show":
        return get_block(args["block_id"])
    if name == "eda_block_instantiate":
        return instantiate_block(args["block_id"], int(args.get("instance", 0)), args.get("port_bindings"))
    if name == "eda_block_to_eprj3":
        return block_to_eprj3_fragment(args["block_id"], int(args.get("instance", 0)), args.get("port_bindings"))
    if name == "eda_audit_netlist":
        enet = _load_any_netlist(args["enet_path"])
        nl_res = audit_enet_data(enet)
        spec_res = validate_design_spec(Path(args["spec_path"])) if args.get("spec_path") else None
        passed = nl_res["passed"] and (spec_res["passed"] if spec_res else True)
        return {"passed": passed, "spec_gate": spec_res, "netlist_gate": nl_res}
    if name == "eda_pcb_audit":
        svg_p = Path(args["svg_out"]) if args.get("svg_out") else None
        return audit_pcb_file(Path(args["project_path"]), pcb_title=args.get("pcb_title"), svg_out=svg_p)
    if name == "eda_eprj3_gates":
        return run_full_eprj3_gates(Path(args["eprj3_dir"]))
    if name == "eda_export_handoff":
        enet = _load_any_netlist(args["enet_path"])
        return write_handoff_files(enet, Path(args["out_dir"]), args.get("project", "board_ctrl"))
    raise ValueError(f"Unknown MCP tool: {name}")


def run_mcp_stdio() -> int:
    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        req = json.loads(raw)
        method = req.get("method", "")
        msg_id = req.get("id")
        if method == "notifications/initialized":
            continue
        try:
            if method == "initialize":
                result: Any = {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "agent-eda-flow", "version": __version__},
                }
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                params = req.get("params") or {}
                out = dispatch_tool(params.get("name", ""), params.get("arguments") or {})
                result = {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False, indent=2)}]}
            else:
                result = {}
            resp = {"jsonrpc": "2.0", "id": msg_id, "result": result}
        except Exception as exc:
            resp = {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32000, "message": str(exc)}}
        sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    return 0
