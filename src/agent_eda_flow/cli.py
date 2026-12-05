"""Unified CLI entry point (`agent-eda`) for `agent-eda-flow` v0.3.0 (`.eprj3`-first)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .audit import audit_enet_data
from .blocks import get_block, instantiate_block, list_blocks
from .bom_optimizer import optimize_bom_from_enet
from .diff_engine import diff_projects
from .env_paths import detect_host_env
from .eprj3_bridge import (
    ALLOWED_EPRJ3_SCRIPTS,
    block_to_eprj3_fragment,
    get_vendor_eprj3_root,
    get_vendor_format_root,
    run_eprj3_script,
    run_full_eprj3_gates,
)
from .eprj3_parser import extract_enet_from_project
from .handoff import write_handoff_files
from .ibom import export_ibom_html
from .lib_builder import build_custom_part_from_file
from .mcp_server import run_mcp_stdio
from .pcb_audit import audit_pcb_file
from .physics_solver import solve_schematic_physics
from .review_runner import run_one_shot_review
from .spec_gate import init_task_workspace, validate_design_spec


def _load_netlist_any(enet_path: str | None, project_path: str | None) -> dict[str, Any]:
    if project_path:
        return extract_enet_from_project(Path(project_path))
    if enet_path:
        p = Path(enet_path)
        if p.is_dir() or p.suffix.lower() in {".eprj3", ".epro2", ".epcb2", ".esch2", ".epru"}:
            return extract_enet_from_project(p)
        return json.loads(p.read_text(encoding="utf-8"))
    raise ValueError("Provide either --project (.eprj3 folder / .epro2) or --enet (.enet file)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="agent-eda",
        description="AI-native EasyEDA Pro (.eprj3-first) schematic, physics/ESD solver, JLCPCB BOM optimizer, iBOM, 10-gate PCB auditor, PR diff & MCU handoff engine",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_det = sub.add_parser("detect", help="Detect local EasyEDA CLI, vendored eprj3 v2.2.11, and external work root")
    p_det.add_argument("--json", action="store_true")

    p_init = sub.add_parser("init", help="Initialize an external schematic workspace + 5-table design-spec.md")
    p_init.add_argument("--board", required=True, help="Board short slug")
    p_init.add_argument("--project-uuid", default="", help="Optional EasyEDA Pro project UUID")
    p_init.add_argument("--work-dir", default=None, help="Optional explicit external work directory")
    p_init.add_argument("--json", action="store_true")

    p_sc = sub.add_parser("spec-check", help="Validate 5-table hardware Design Spec freeze gate")
    p_sc.add_argument("spec_path", help="Path to design-spec.md")
    p_sc.add_argument("--json", action="store_true")

    p_blk = sub.add_parser("blocks", help="Query, instantiate, or export verified industrial circuit blocks")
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
    p_bex = blk_sub.add_parser("export-eprj3", help="Export block as an .eprj3 design.json parts/nets fragment")
    p_bex.add_argument("block_id")
    p_bex.add_argument("--instance", type=int, default=0)
    p_bex.add_argument("--bind", action="append", default=[])
    p_bex.add_argument("--json", action="store_true")

    p_aud = sub.add_parser("audit", help="Run deterministic electrical, surge-derating & BOM LCSC gates on .eprj3 / .epro2 / .enet")
    p_aud.add_argument("--enet", default=None, help="Path to .enet, .eprj3 folder, or .epro2 archive")
    p_aud.add_argument("--project", default=None, help="Path to .eprj3 folder or .epro2 archive")
    p_aud.add_argument("--spec", default=None, help="Optional path to design-spec.md")
    p_aud.add_argument("--allow-single-pin", default="", help="Comma-separated allowed single-pin nets")
    p_aud.add_argument("--json", action="store_true")

    p_phy = sub.add_parser("physics", help="Reverse-calculate regulator Vout, ADC full-scale dividers, RC cutoffs, crystal CL & Connector ESD coverage")
    p_phy.add_argument("--enet", default=None, help="Path to .enet, .eprj3 folder, or .epro2 archive")
    p_phy.add_argument("--project", default=None, help="Path to .eprj3 folder or .epro2 archive")
    p_phy.add_argument("--json", action="store_true")

    p_bom = sub.add_parser("bom-optimize", help="Analyze JLCPCB Basic vs Extended (¥20/part) SMT feeder fees & suggest Basic C-code swaps")
    p_bom.add_argument("--enet", default=None, help="Path to .enet, .eprj3 folder, or .epro2 archive")
    p_bom.add_argument("--project", default=None, help="Path to .eprj3 folder or .epro2 archive")
    p_bom.add_argument("--live", action="store_true", help="Query live LCSC stock levels via HTTPS")
    p_bom.add_argument("--json", action="store_true")

    p_paud = sub.add_parser("pcb-audit", help="Human-Draws, Agent-Audits: 10-gate 4-layer EMC/safety/SMT PCB audit + Red-Circle SVG")
    p_paud.add_argument("--path", required=True, help="Path to .eprj3 folder, .epcb2 file, or .epro2 archive")
    p_paud.add_argument("--pcb-title", default=None, help="Optional PCB document title (auto-selects main PCB if omitted)")
    p_paud.add_argument("--svg", default=None, help="Output path for numbered Red-Circle annotated SVG map")
    p_paud.add_argument("--include-eprj3-drc", action="store_true", help="Also run vendored easyeda-eprj3 4-gate checks if folder is .eprj3")
    p_paud.add_argument("--json", action="store_true")

    p_ibom = sub.add_parser("ibom", help="Export zero-dependency standalone Interactive HTML BOM & oscilloscope probe map")
    p_ibom.add_argument("--path", required=True, help="Path to .eprj3 folder, .epcb2 file, or .epro2 archive")
    p_ibom.add_argument("--out", required=True, help="Output path for standalone ibom.html")
    p_ibom.add_argument("--pcb-title", default=None, help="Optional PCB document title")
    p_ibom.add_argument("--json", action="store_true")

    p_diff = sub.add_parser("diff", help="Hardware Git PR revision diff (Netlist/BOM + PCB Red/Green visual copper overlay SVG)")
    p_diff.add_argument("--old", required=True, help="Old .eprj3 folder or .epro2 snapshot")
    p_diff.add_argument("--new", required=True, help="New .eprj3 folder or .epro2 snapshot")
    p_diff.add_argument("--svg", default=None, help="Optional output path for Red/Green PCB diff overlay SVG")
    p_diff.add_argument("--json", action="store_true")

    p_lib = sub.add_parser("lib-build", help="Validate Datasheet JSON spec & stage custom Symbol + Footprint into .eprj3/.tmp/library")
    p_lib.add_argument("--spec", required=True, help="Path to Datasheet chip spec JSON")
    p_lib.add_argument("--dir", required=True, help="Target .eprj3 project directory")
    p_lib.add_argument("--json", action="store_true")

    p_rev = sub.add_parser("review", help="One-shot executive hardware review (Spec + Netlist + Physics/ESD + BOM Cost + 10-Gate PCB + SVG/iBOM)")
    p_rev.add_argument("--path", required=True, help="Path to .eprj3 folder or .epro2 archive")
    p_rev.add_argument("--spec", default=None, help="Optional path to design-spec.md")
    p_rev.add_argument("--out-dir", default=None, help="Optional directory to emit pcb_audit.svg and ibom.html")
    p_rev.add_argument("--pcb-title", default=None, help="Optional PCB document title")
    p_rev.add_argument("--live", action="store_true", help="Include live LCSC stock checks")
    p_rev.add_argument("--json", action="store_true")

    p_ep = sub.add_parser("eprj3", help="Run vendored official easyeda-eprj3 v2.2.11 commands (init/build/validate/erc/drc/eda/...)")
    p_ep.add_argument("subcommand", choices=["gates", *sorted(ALLOWED_EPRJ3_SCRIPTS)])
    p_ep.add_argument("script_args", nargs=argparse.REMAINDER, help="Arguments passed directly to the eprj3 Node script")

    p_ho = sub.add_parser("handoff", help="Export hardware_spec.json (agent-mcu-flow), board_pins.h & pcb_constraints.json")
    p_ho.add_argument("--enet", default=None, help="Path to .enet, .eprj3 folder, or .epro2 archive")
    p_ho.add_argument("--project-path", default=None, help="Path to .eprj3 folder or .epro2 archive")
    p_ho.add_argument("--out-dir", required=True, help="Output directory")
    p_ho.add_argument("--project", default="board_ctrl", help="Project slug for generated firmware headers")
    p_ho.add_argument("--mcu-des", default=None)
    p_ho.add_argument("--json", action="store_true")

    sub.add_parser("mcp", help="Start zero-dependency stdio MCP server (17 tools)")

    args = parser.parse_args(argv)

    if args.cmd == "detect":
        env = detect_host_env()
        eprj_root = get_vendor_eprj3_root()
        fmt_root = get_vendor_format_root()
        print(
            json.dumps(
                {
                    "hostname": env.hostname,
                    "easyeda_bin": str(env.easyeda_bin),
                    "easyeda_exists": env.easyeda_bin.exists(),
                    "abb_cli": str(env.abb_cli) if env.abb_cli else None,
                    "vendor_eprj3_root": str(eprj_root),
                    "vendor_format_root": str(fmt_root),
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
        bmap: dict[str, str] = {}
        for item in getattr(args, "bind", []):
            if "=" not in item:
                parser.error(f"Invalid --bind '{item}'; expected KEY=NET_NAME")
            k, v = item.split("=", 1)
            bmap[k.strip()] = v.strip()
        if args.blk_cmd == "instantiate":
            print(json.dumps(instantiate_block(args.block_id, args.instance, bmap), ensure_ascii=False, indent=2))
            return 0
        if args.blk_cmd == "export-eprj3":
            print(json.dumps(block_to_eprj3_fragment(args.block_id, args.instance, bmap), ensure_ascii=False, indent=2))
            return 0

    if args.cmd == "audit":
        report: dict[str, Any] = {"passed": True, "spec_gate": None, "netlist_gate": None}
        if args.spec:
            sres = validate_design_spec(Path(args.spec))
            report["spec_gate"] = sres
            if not sres["passed"]:
                report["passed"] = False
        allow = {s.strip() for s in args.allow_single_pin.split(",") if s.strip()}
        enet = _load_netlist_any(args.enet, args.project)
        nl_res = audit_enet_data(enet, allow_single_pin_nets=allow)
        report["netlist_gate"] = nl_res
        if not nl_res["passed"]:
            report["passed"] = False
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["passed"] else 1

    if args.cmd == "physics":
        enet = _load_netlist_any(args.enet, args.project)
        pres = solve_schematic_physics(enet)
        print(json.dumps(pres, ensure_ascii=False, indent=2))
        return 0 if pres["passed"] else 1

    if args.cmd == "bom-optimize":
        enet = _load_netlist_any(args.enet, args.project)
        bres = optimize_bom_from_enet(enet, live_stock=args.live)
        print(json.dumps(bres, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "pcb-audit":
        target = Path(args.path)
        svg_path = Path(args.svg) if args.svg else None
        pcb_rep = audit_pcb_file(target, pcb_title=args.pcb_title, svg_out=svg_path)
        if args.include_eprj3_drc and (target.is_dir() or target.suffix.lower() == ".eprj3"):
            edir = target if target.is_dir() else target.parent
            eprj_gates = run_full_eprj3_gates(edir)
            pcb_rep["eprj3_gates"] = eprj_gates
            if not eprj_gates["passed"]:
                pcb_rep["passed"] = False
        print(json.dumps(pcb_rep, ensure_ascii=False, indent=2))
        return 0 if pcb_rep["passed"] else 1

    if args.cmd == "ibom":
        ires = export_ibom_html(Path(args.path), Path(args.out), pcb_title=args.pcb_title)
        print(json.dumps(ires, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "diff":
        svg_p = Path(args.svg) if args.svg else None
        dres = diff_projects(Path(args.old), Path(args.new), svg_out=svg_p)
        print(json.dumps(dres, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "lib-build":
        lres = build_custom_part_from_file(Path(args.spec), Path(args.dir))
        print(json.dumps(lres, ensure_ascii=False, indent=2))
        return 0 if lres.get("ok") else 1

    if args.cmd == "review":
        rres = run_one_shot_review(
            Path(args.path),
            spec_path=Path(args.spec) if args.spec else None,
            out_dir=Path(args.out_dir) if args.out_dir else None,
            pcb_title=args.pcb_title,
            live_stock=args.live,
        )
        print(json.dumps(rres, ensure_ascii=False, indent=2))
        return 0 if rres["passed"] else 1

    if args.cmd == "eprj3":
        raw_args = list(args.script_args)
        if raw_args and raw_args[0] == "--":
            raw_args = raw_args[1:]
        if args.subcommand == "gates":
            if not raw_args:
                parser.error("Usage: agent-eda eprj3 gates <eprj3_dir>")
            gres = run_full_eprj3_gates(Path(raw_args[0]))
            print(json.dumps(gres, ensure_ascii=False, indent=2))
            return 0 if gres["passed"] else 1
        res = run_eprj3_script(args.subcommand, raw_args)
        if res["stdout"]:
            print(res["stdout"])
        if res["stderr"]:
            print(res["stderr"], file=sys.stderr)
        return res["returncode"]

    if args.cmd == "handoff":
        enet = _load_netlist_any(args.enet, args.project_path)
        out = write_handoff_files(enet, Path(args.out_dir), project_name=args.project, mcu_des=args.mcu_des)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "mcp":
        return run_mcp_stdio()

    return 1


if __name__ == "__main__":
    sys.exit(main())
