"""Unified CLI entry point (`agent-eda`) for `agent-eda-flow`."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .audit import audit_enet_data
from .blocks import get_block, instantiate_block, list_blocks
from .env_paths import detect_host_env
from .handoff import write_handoff_files
from .mcp_server import run_mcp_stdio
from .spec_gate import init_task_workspace, validate_design_spec


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="agent-eda",
        description="AI-native EasyEDA Pro schematic, EMC circuit blocks & PCB/MCU handoff engine",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_det = sub.add_parser("detect", help="Detect local EasyEDA CLI, Browser Bridge, and external work root")
    p_det.add_argument("--json", action="store_true")

    p_init = sub.add_parser("init", help="Initialize an external schematic workspace + 5-table design-spec.md")
    p_init.add_argument("--board", required=True, help="Board short slug")
    p_init.add_argument("--project-uuid", default="", help="Optional EasyEDA Pro project UUID")
    p_init.add_argument("--work-dir", default=None, help="Optional explicit external work directory")
    p_init.add_argument("--json", action="store_true")

    p_sc = sub.add_parser("spec-check", help="Validate 5-table hardware Design Spec freeze gate")
    p_sc.add_argument("spec_path", help="Path to design-spec.md")
    p_sc.add_argument("--json", action="store_true")

    p_blk = sub.add_parser("blocks", help="Query or instantiate verified industrial circuit blocks")
    blk_sub = p_blk.add_subparsers(dest="blk_cmd", required=True)
    p_bls = blk_sub.add_parser("list", help="List available circuit blocks")
    p_bls.add_argument("--category", default=None)
    p_bls.add_argument("--json", action="store_true")
    p_bsh = blk_sub.add_parser("show", help="Show full BOM & PCB redlines of a block")
    p_bsh.add_argument("block_id")
    p_bsh.add_argument("--json", action="store_true")
    p_bin = blk_sub.add_parser("instantiate", help="Instantiate a block with port bindings")
    p_bin.add_argument("block_id")
    p_bin.add_argument("--instance", type=int, default=0)
    p_bin.add_argument("--bind", action="append", default=[])
    p_bin.add_argument("--json", action="store_true")

    p_aud = sub.add_parser("audit", help="Run deterministic electrical, surge-derating & BOM LCSC gates on .enet")
    p_aud.add_argument("--enet", required=True, help="Path to EasyEDA Pro .enet netlist")
    p_aud.add_argument("--spec", default=None, help="Optional path to design-spec.md")
    p_aud.add_argument("--allow-single-pin", default="", help="Comma-separated allowed single-pin nets")
    p_aud.add_argument("--json", action="store_true")

    p_ho = sub.add_parser("handoff", help="Export hardware_spec.json (agent-mcu-flow), board_pins.h & pcb_constraints.json")
    p_ho.add_argument("--enet", required=True, help="Path to EasyEDA Pro .enet netlist")
    p_ho.add_argument("--out-dir", required=True, help="Output directory")
    p_ho.add_argument("--project", default="board_ctrl")
    p_ho.add_argument("--mcu-des", default=None)
    p_ho.add_argument("--json", action="store_true")

    sub.add_parser("mcp", help="Start zero-dependency stdio MCP server (8 tools)")

    args = parser.parse_args(argv)

    if args.cmd == "detect":
        env = detect_host_env()
        print(
            json.dumps(
                {
                    "hostname": env.hostname,
                    "easyeda_bin": str(env.easyeda_bin),
                    "easyeda_exists": env.easyeda_bin.exists(),
                    "abb_cli": str(env.abb_cli) if env.abb_cli else None,
                    "work_root": str(env.work_root),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.cmd == "init":
        wdir = Path(args.work_dir) if args.work_dir else None
        manifest = init_task_workspace(args.board, args.project_uuid, wdir)
        print(json.dumps({"ok": True, "manifest": manifest}, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "spec-check":
        res = validate_design_spec(Path(args.spec_path))
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["passed"] else 2

    if args.cmd == "blocks":
        if args.blk_cmd == "list":
            print(json.dumps(list_blocks(args.category), ensure_ascii=False, indent=2))
            return 0
        if args.blk_cmd == "show":
            print(json.dumps(get_block(args.block_id), ensure_ascii=False, indent=2))
            return 0
        if args.blk_cmd == "instantiate":
            bmap: dict[str, str] = {}
            for item in args.bind:
                if "=" not in item:
                    parser.error(f"Invalid --bind '{item}'; expected KEY=NET_NAME")
                k, v = item.split("=", 1)
                bmap[k.strip()] = v.strip()
            print(json.dumps(instantiate_block(args.block_id, args.instance, bmap), ensure_ascii=False, indent=2))
            return 0

    if args.cmd == "audit":
        report: dict[str, Any] = {"passed": True, "spec_gate": None, "netlist_gate": None}
        if args.spec:
            sres = validate_design_spec(Path(args.spec))
            report["spec_gate"] = sres
            if not sres["passed"]:
                report["passed"] = False
        allow = {s.strip() for s in args.allow_single_pin.split(",") if s.strip()}
        enet = json.loads(Path(args.enet).read_text(encoding="utf-8"))
        nl_res = audit_enet_data(enet, allow_single_pin_nets=allow)
        report["netlist_gate"] = nl_res
        if not nl_res["passed"]:
            report["passed"] = False
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["passed"] else 1

    if args.cmd == "handoff":
        enet = json.loads(Path(args.enet).read_text(encoding="utf-8"))
        out = write_handoff_files(enet, Path(args.out_dir), project_name=args.project, mcu_des=args.mcu_des)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "mcp":
        return run_mcp_stdio()

    return 1


if __name__ == "__main__":
    sys.exit(main())
