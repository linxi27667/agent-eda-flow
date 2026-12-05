"""Zero-dependency stdio MCP Server for `agent-eda-flow`."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .audit import audit_enet_data
from .blocks import get_block, instantiate_block, list_blocks
from .env_paths import detect_host_env
from .handoff import write_handoff_files
from .spec_gate import init_task_workspace, validate_design_spec

TOOLS: list[dict[str, Any]] = [
    {
        "name": "eda_detect_env",
        "description": "Detect local EasyEDA Pro CLI binary, browser bridge CLI, and safe external workspace root.",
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
        "name": "eda_audit_netlist",
        "description": "Run deterministic electrical, surge-derating, single-pin, stealth-short & BOM LCSC gates on .enet.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "enet_path": {"type": "string"},
                "spec_path": {"type": "string"},
            },
            "required": ["enet_path"],
        },
    },
    {
        "name": "eda_export_handoff",
        "description": "Export agent-mcu-flow hardware_spec.json, board_pins.h & 4-layer pcb_constraints.json from .enet.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "enet_path": {"type": "string"},
                "out_dir": {"type": "string"},
                "project": {"type": "string"},
            },
            "required": ["enet_path", "out_dir"],
        },
    },
]


def dispatch_tool(name: str, args: dict[str, Any]) -> Any:
    if name == "eda_detect_env":
        env = detect_host_env()
        return {
            "hostname": env.hostname,
            "easyeda_bin": str(env.easyeda_bin),
            "easyeda_exists": env.easyeda_bin.exists(),
            "abb_cli": str(env.abb_cli) if env.abb_cli else None,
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
    if name == "eda_audit_netlist":
        enet = json.loads(Path(args["enet_path"]).read_text(encoding="utf-8"))
        nl_res = audit_enet_data(enet)
        spec_res = validate_design_spec(Path(args["spec_path"])) if args.get("spec_path") else None
        passed = nl_res["passed"] and (spec_res["passed"] if spec_res else True)
        return {"passed": passed, "spec_gate": spec_res, "netlist_gate": nl_res}
    if name == "eda_export_handoff":
        enet = json.loads(Path(args["enet_path"]).read_text(encoding="utf-8"))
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
