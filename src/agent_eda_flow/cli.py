"""Unified CLI entry point (`agent-eda`) for `agent-eda-flow` v0.8.0 (30 subcommands, `.eprj3`-first)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .audit import audit_enet_data
from .auto_layout import run_autonomous_layout
from .blocks import get_block, instantiate_block, list_blocks
from .bom_optimizer import export_jlcpcb_cart_csv, optimize_bom_from_enet
from .diff_engine import diff_projects
from .env_paths import detect_host_env, serialize_host_env
from .eprj3_bridge import (
    ALLOWED_EPRJ3_SCRIPTS,
    block_to_eprj3_fragment,
    get_vendor_eprj3_root,
    get_vendor_format_root,
    run_eprj3_script,
    run_full_eprj3_gates,
)
from .eprj3_parser import extract_enet_from_project, load_project_docs, parse_pcb_from_docs
from .handoff import verify_firmware_pin_contract, write_handoff_files
from .ibom import export_ibom_html
from .lens import run_lens_file
from .lib_builder import build_custom_part_from_file
from .mcp_server import run_mcp_stdio
from .pcb_audit import audit_pcb_file
from .pcb_placer import run_pcb_place_file, run_pcb_silk_file
from .pcb_router import run_pcb_pour_file, run_pcb_route_file
from .physics_solver import solve_schematic_physics
from .pin_swap import run_pin_swap_file
from .review_runner import run_one_shot_review
from .si_pi_engine import (
    JLCPCB_STACKUPS,
    audit_pcb_power_integrity,
    build_stackup_design_profile,
    calc_ipc2152_trace_current,
    solve_width_for_target_impedance,
)
from .signoff_engine import run_ground_stitch_file, run_signoff_file
from .spec_gate import init_task_workspace, validate_design_spec
from .specctra_dsn import export_pcb_to_dsn, import_ses_to_project
from .spice_gen import generate_spice_deck
from .tapeout_signoff import (
    export_golden_fab_bundle,
    run_tapeout_mutation_benchmark,
    run_tapeout_signoff_file,
)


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
        description="AI-native EasyEDA Pro (.eprj3-first) full-stack EDA platform: schematic, SA placement, 45-deg A* & Specctra/Freerouting routing, pour/fanout, physics/ESD, JLCPCB BOM, iBOM, 10-gate PCB auditor, PR diff & MCU handoff",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_det = sub.add_parser("detect", help="Detect EasyEDA Desktop CLI (lceda-pro/easyeda-pro), Freerouting, vendored eprj3 v2.2.11 & work root")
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

    # --- PCB Placement, Routing, Pour/Fanout, Silkscreen & Specctra DSN/SES ---
    p_plc = sub.add_parser("pcb-place", help="Satellite-bound Simulated-Annealing PCB auto-placer + AN2867/220VAC keepout synthesizer")
    p_plc.add_argument("--path", required=True, help="Path to .eprj3 folder, .epcb2 file, or .epro2 archive")
    p_plc.add_argument("--out", default=None, help="Optional output file path (defaults to updating target in place)")
    p_plc.add_argument("--seed", type=int, default=42, help="Deterministic random seed")
    p_plc.add_argument("--auto-resize-board", action="store_true", help="Auto-size board outline to ~2.6x part area")
    p_plc.add_argument("--json", action="store_true")

    p_rt = sub.add_parser("pcb-route", help="Route PCB tracks & vias via built-in 45-deg Steiner A* or headless Freerouting + diff length tuning")
    p_rt.add_argument("--path", required=True, help="Path to .eprj3 folder, .epcb2 file, or .epro2 archive")
    p_rt.add_argument("--out", default=None, help="Optional output file path")
    p_rt.add_argument("--engine", choices=["builtin", "freerouting"], default="builtin")
    p_rt.add_argument("--stackup", choices=sorted(JLCPCB_STACKUPS), default="JLC04161H-7628", help="JLCPCB stackup impedance preset")
    p_rt.add_argument("--grid", type=float, default=15.0, help="Routing grid step in mil (default: 15.0)")
    p_rt.add_argument("--no-pour", action="store_true", help="Skip automatic post-route Dog-Bone fanout & POUR zone synthesis")
    p_rt.add_argument("--freerouting-jar", default=None, help="Optional explicit path to freerouting.jar")
    p_rt.add_argument("--json", action="store_true")

    p_auto = sub.add_parser("auto-layout", help="One-click autonomous PCB compiler (SI Profile -> Pin-Rotation SA Place -> Steiner/Freerouting Route -> Pour -> Silk -> 10-Gate + DRC)")
    p_auto.add_argument("--path", required=True, help="Path to .eprj3 folder, .epcb2 file, or .epro2 archive")
    p_auto.add_argument("--out", default=None, help="Optional output path (leave empty to compile .eprj3 in place)")
    p_auto.add_argument("--stackup", choices=sorted(JLCPCB_STACKUPS), help="JLCPCB stackup code (defaults to the board plan or JLC04161H-7628)")
    p_auto.add_argument("--board-plan", type=Path, help="Apply a source-backed board plan to a clean .eprj3 seed in a new --out folder")
    p_auto.add_argument("--native-verify", action="store_true", help="Verify the board-plan output in a headless EasyEDA client and export Gerber")
    p_auto.add_argument("--engine", choices=["builtin", "freerouting"], default="builtin")
    p_auto.add_argument("--grid", type=float, default=15.0, help="Routing grid step in mil")
    p_auto.add_argument("--seed", type=int, default=42)
    p_auto.add_argument("--no-resize-board", action="store_true", help="Preserve existing board outline dimensions")
    p_auto.add_argument("--svg", default=None, help="Optional output path for Red-Circle PCB audit SVG")
    p_auto.add_argument("--ibom", default=None, help="Optional output path for standalone ibom.html")
    p_auto.add_argument("--freerouting-jar", default=None)
    p_auto.add_argument("--json", action="store_true")

    p_pr = sub.add_parser("pcb-pour", help="Synthesize post-route >=8mil-dam Dog-Bone fanouts, EP thermal vias, stitch ring & 4-layer POUR zones")
    p_pr.add_argument("--path", required=True, help="Path to .eprj3 folder, .epcb2 file, or .epro2 archive")
    p_pr.add_argument("--out", default=None, help="Optional output file path")
    p_pr.add_argument("--json", action="store_true")

    p_slk = sub.add_parser("pcb-silk", help="Offline courtyard-aware zero-overlap Designator silkscreen solver (0 pad/via collision, mirrored Bottom)")
    p_slk.add_argument("--path", required=True, help="Path to .eprj3 folder, .epcb2 file, or .epro2 archive")
    p_slk.add_argument("--out", default=None, help="Optional output file path")
    p_slk.add_argument("--json", action="store_true")

    p_dsn = sub.add_parser("dsn-export", help="Export .eprj3 / .epro2 PCB to Specctra .dsn (4-layer outer-only lock + net-class rules)")
    p_dsn.add_argument("--path", required=True, help="Path to .eprj3 folder, .epcb2 file, or .epro2 archive")
    p_dsn.add_argument("--out", required=True, help="Output .dsn file path")
    p_dsn.add_argument("--json", action="store_true")

    p_ses = sub.add_parser("ses-import", help="Import routed Specctra .ses session (Freerouting / Fastroute) back into .eprj3 / .epro2")
    p_ses.add_argument("--path", required=True, help="Path to .eprj3 folder, .epcb2 file, or .epro2 archive")
    p_ses.add_argument("--ses", required=True, help="Input .ses file path")
    p_ses.add_argument("--out", default=None, help="Optional output file path")
    p_ses.add_argument("--json", action="store_true")

    # --- Verification, Physics, BOM, iBOM, Diff, Custom Lib & Review ---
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

    p_bom = sub.add_parser("bom-optimize", help="Analyze JLCPCB Basic vs Extended (¥20/part) SMT feeder fees, suggest Basic swaps & export LCSC cart CSV")
    p_bom.add_argument("--enet", default=None, help="Path to .enet, .eprj3 folder, or .epro2 archive")
    p_bom.add_argument("--project", default=None, help="Path to .eprj3 folder or .epro2 archive")
    p_bom.add_argument("--live", action="store_true", help="Query live LCSC stock levels via HTTPS")
    p_bom.add_argument("--cart-csv", default=None, help="Optional output path for JLCPCB/LCSC shopping-cart CSV")
    p_bom.add_argument("--sets", type=int, default=5, help="Number of board sets for shopping-cart quantity multiplier")
    p_bom.add_argument("--json", action="store_true")

    p_paud = sub.add_parser("pcb-audit", help="10-gate 4-layer EMC/safety/SMT PCB deep audit + Red-Circle SVG")
    p_paud.add_argument("--path", required=True, help="Path to .eprj3 folder, .epcb2 file, or .epro2 archive")
    p_paud.add_argument("--pcb-title", default=None, help="Optional PCB document title")
    p_paud.add_argument("--svg", default=None, help="Output path for numbered Red-Circle annotated SVG map")
    p_paud.add_argument("--include-eprj3-drc", action="store_true", help="Also run vendored easyeda-eprj3 4-gate checks if folder is .eprj3")
    p_paud.add_argument("--json", action="store_true")

    p_ibom = sub.add_parser("ibom", help="Export zero-dependency standalone Interactive HTML BOM & oscilloscope probe map")
    p_ibom.add_argument("--path", required=True, help="Path to .eprj3 folder, .epcb2 file, or .epro2 archive")
    p_ibom.add_argument("--out", required=True, help="Output path for standalone ibom.html")
    p_ibom.add_argument("--pcb-title", default=None, help="Optional PCB document title")
    p_ibom.add_argument("--json", action="store_true")

    p_diff = sub.add_parser("diff", help="Hardware Git PR revision diff (Red/Green SVG + High-Risk ECO triage + board-plan anchor lock proof)")
    p_diff.add_argument("--old", required=True, help="Old .eprj3 folder or .epro2 snapshot")
    p_diff.add_argument("--new", required=True, help="New .eprj3 folder or .epro2 snapshot")
    p_diff.add_argument("--svg", default=None, help="Optional output path for Red/Green PCB diff overlay SVG")
    p_diff.add_argument("--board-plan", default=None, help="Optional board-plan JSON to verify 0-drift on locked anchors")
    p_diff.add_argument("--eco-md", default=None, help="Optional output path for structured Markdown ECO report")
    p_diff.add_argument("--json", action="store_true")

    p_lib = sub.add_parser("lib-build", help="Validate Datasheet JSON spec & stage custom Symbol + Footprint into .eprj3/.tmp/library")
    p_lib.add_argument("--spec", required=True, help="Path to Datasheet chip spec JSON")
    p_lib.add_argument("--dir", required=True, help="Target .eprj3 project directory")
    p_lib.add_argument("--json", action="store_true")

    p_rev = sub.add_parser("review", help="One-shot executive hardware review (Spec + Netlist + Physics + BOM + PCB + 4th-Order Signoff + HTML Workbench)")
    p_rev.add_argument("--path", required=True, help="Path to .eprj3 folder or .epro2 archive")
    p_rev.add_argument("--spec", default=None, help="Optional path to design-spec.md")
    p_rev.add_argument("--out-dir", default=None, help="Optional directory to emit SVGs, ibom.html & signoff_workbench.html")
    p_rev.add_argument("--html", default=None, help="Optional standalone single-file HTML5 signoff workbench output path")
    p_rev.add_argument("--pcb-title", default=None, help="Optional PCB document title")
    p_rev.add_argument("--live", action="store_true", help="Include live LCSC stock checks")
    p_rev.add_argument("--compact", action="store_true", help="Compact output capping findings for LLM context economy")
    p_rev.add_argument("--json", action="store_true")

    p_imp = sub.add_parser("impedance", help="JLCPCB stackup electromagnetic field solver (50-ohm Microstrip/CPWG, 90-ohm USB, 100-ohm ETH/CAN)")
    p_imp.add_argument("--stackup", default="JLC04161H-7628", help="JLCPCB stackup code (e.g. JLC04161H-7628, JLC04161H-3313, JLC-2L-1.6MM)")
    p_imp.add_argument("--mode", choices=["cpwg", "microstrip", "diff"], default="cpwg")
    p_imp.add_argument("--target-ohm", type=float, default=None, help="Solve exact width for target impedance (omit for full stackup profile)")
    p_imp.add_argument("--gap", type=float, default=10.0, help="CPWG ground gap or differential pair spacing in mil (default: 10.0)")
    p_imp.add_argument("--list-stackups", action="store_true", help="List all built-in JLCPCB stackup dielectric presets")
    p_imp.add_argument("--json", action="store_true")

    p_pi = sub.add_parser("pi-audit", help="IPC-2152 trace ampacity / temp-rise calculator & routed PCB power-rail IR-drop auditor")
    p_pi.add_argument("--path", default=None, help="Optional path to .eprj3 / .epcb2 / .epro2 to audit routed power rails")
    p_pi.add_argument("--width", type=float, default=None, help="Standalone trace width in mil for IPC-2152 calculation")
    p_pi.add_argument("--length", type=float, default=1000.0, help="Trace length in mil (default: 1000)")
    p_pi.add_argument("--current", type=float, default=2.0, help="Load current in Amps (default: 2.0)")
    p_pi.add_argument("--cu-oz", type=float, default=1.0, help="Finished copper weight in oz (default: 1.0)")
    p_pi.add_argument("--delta-t", type=float, default=20.0, help="Max allowed temperature rise in degC (default: 20.0)")
    p_pi.add_argument("--internal", action="store_true", help="Compute for internal stripline layer")
    p_pi.add_argument("--json", action="store_true")

    p_sp = sub.add_parser("spice", help="Generate ngspice / LTspice .cir simulation deck directly from .eprj3 / .epro2 / .enet")
    p_sp.add_argument("--enet", default=None, help="Path to .enet, .eprj3 folder, or .epro2 archive")
    p_sp.add_argument("--project", default=None, help="Path to .eprj3 folder or .epro2 archive")
    p_sp.add_argument("--focus-net", default=None, help="Optional net name to slice local analog filter/divider neighborhood")
    p_sp.add_argument("--stim-net", default=None, help="Optional net name to inject AC 1.0V sweep source")
    p_sp.add_argument("--hops", type=int, default=2, help="Neighborhood BFS radius around --focus-net (default: 2)")
    p_sp.add_argument("--out", default=None, help="Optional output .cir file path")
    p_sp.add_argument("--run-ngspice", action="store_true", help="Execute headless ngspice -b if installed on PATH")
    p_sp.add_argument("--json", action="store_true")

    p_ep = sub.add_parser("eprj3", help="Run vendored official easyeda-eprj3 v2.2.11 commands (init/build/validate/erc/drc/eda/...)")
    p_ep.add_argument("subcommand", choices=["gates", *sorted(ALLOWED_EPRJ3_SCRIPTS)])
    p_ep.add_argument("script_args", nargs=argparse.REMAINDER, help="Arguments passed directly to the eprj3 Node script")

    p_ho = sub.add_parser("handoff", help="Export C11 board_pins.h / hardware_spec.json OR reverse-verify firmware pin drift & I2C straps")
    p_ho.add_argument("--enet", default=None, help="Path to .enet, .eprj3 folder, or .epro2 archive")
    p_ho.add_argument("--project-path", default=None, help="Path to .eprj3 folder or .epro2 archive")
    p_ho.add_argument("--out-dir", default=None, help="Output directory for generated handoff bundle")
    p_ho.add_argument("--verify-firmware", default=None, help="Reverse-audit existing firmware dir / header / .ioc for pin drift")
    p_ho.add_argument("--project", default="board_ctrl", help="Project slug for generated firmware headers")
    p_ho.add_argument("--mcu-des", default=None)
    p_ho.add_argument("--json", action="store_true")

    p_so = sub.add_parser("signoff", help="Fourth-order 6-gate RF stub / 3W crosstalk / solder-mask dam / silk / 0-via pour / return-split sign-off")
    p_so.add_argument("--path", required=True, help="Path to .eprj3 folder, .epro2 archive, or .epcb2 file")
    p_so.add_argument("--pcb-title", default=None, help="Optional PCB document title")
    p_so.add_argument("--rf-width", type=float, default=None, help="Optional target 50-ohm RF width in mil")
    p_so.add_argument("--svg", default=None, help="Optional 4-layer inspection sheet SVG output path")

    p_gs = sub.add_parser("ground-stitch", help="Synthesize collision-free 24.2/12.1 mil GND perimeter & companion return stitch vias")
    p_gs.add_argument("--path", required=True, help="Path to .eprj3 folder, .epro2 archive, or .epcb2 file")
    p_gs.add_argument("--out", default=None, help="Optional output path (in-place if omitted)")
    p_gs.add_argument("--gnd-net", default="GND", help="Ground net name (default GND)")
    p_gs.add_argument("--pitch", type=float, default=350.0, help="Board perimeter stitch pitch in mil (default 350)")

    p_ps = sub.add_parser("pin-swap", help="PinMux-safe MCU four-edge zero-crossing pin-swap optimizer + ratsnest SVG + C11 header sync")
    p_ps.add_argument("--path", required=True, help="Path to .eprj3 folder, .epro2 archive, or .epcb2 file")
    p_ps.add_argument("--mcu-des", default=None, help="Target MCU designator (auto-detected if omitted)")
    p_ps.add_argument("--svg", default=None, help="Optional side-by-side Before/After ratsnest SVG output path")
    p_ps.add_argument("--handoff-dir", default=None, help="Optional directory to emit post-swap board_pins.h & hardware_spec.json")
    p_ps.add_argument("--apply-copy", default=None, help="Optional output .eprj3 directory to write swapped PAD_NET bindings")
    p_ps.add_argument("--project", default="pinswap_board", help="Project slug for synced firmware headers")
    p_ps.add_argument("--no-rotate", action="store_true", help="Disable 0/90/180/270 MCU rotation search")
    p_ps.add_argument("--no-pinmux", action="store_true", help="Disable PinMux / ADC / AF / EXTI hardware legality constraints")

    p_tp = sub.add_parser("tapeout-signoff", help="4-source physical tapeout sign-off (Gerber/Drill artwork netlist vs SCH/PCB/Variant/BOM/CPL + 24-mutant benchmark)")
    p_tp.add_argument("--path", required=True, help="Path to .eprj3 folder or .epro2 archive")
    p_tp.add_argument("--gerber", default=None, help="Optional Gerber ZIP or directory containing RS-274X & Excellon .drl")
    p_tp.add_argument("--bom", default=None, help="Optional production BOM CSV/TSV")
    p_tp.add_argument("--cpl", default=None, help="Optional pick-and-place CPL CSV / UTF-16LE TSV")
    p_tp.add_argument("--variant", default=None, help="Optional assembly variant name (.evar)")
    p_tp.add_argument("--self-test", action="store_true", help="Synthesize golden fab package in memory and run full 4-source verification")
    p_tp.add_argument("--export-golden-fab", default=None, help="Optional directory to export deterministic RS-274X Gerber ZIP + BOM + UTF-16LE CPL")
    p_tp.add_argument("--benchmark-mutations", action="store_true", help="Run 24-mutant surgical fault-injection benchmark (100% recall check)")
    p_tp.add_argument("--require-full-fab", action="store_true", help="Return exit code 2 (UNMEASURED) if Gerber/BOM/CPL inputs are missing")

    p_ln = sub.add_parser("lens", help="Render high-magnification PCB microscope contact sheet SVG (auto Bottom mirror, Pin-1, CPL arrow, 0.5mm grid)")
    p_ln.add_argument("--path", required=True, help="Path to .eprj3 folder, .epro2 archive, or .epcb2 file")
    p_ln.add_argument("--out", required=True, help="Output contact-sheet SVG file path")
    p_ln.add_argument("--focus-group", choices=["active_ics", "polarized", "connectors", "all"], default="active_ics")
    p_ln.add_argument("--refs", default=None, help="Optional comma-separated designators (e.g. U1,D1,C1)")
    p_ln.add_argument("--margin", type=float, default=95.0, help="Viewport margin around each component in mil (default 95)")
    p_ln.add_argument("--pcb-title", default=None)

    sub.add_parser("mcp", help="Start zero-dependency stdio MCP server (33 tools)")

    args = parser.parse_args(argv)

    if args.cmd == "detect":
        env = detect_host_env()
        out_det = serialize_host_env(env, get_vendor_eprj3_root(), get_vendor_format_root())
        print(json.dumps(out_det, ensure_ascii=False, indent=2))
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

    if args.cmd == "pcb-place":
        op = Path(args.out) if args.out else None
        pl_res = run_pcb_place_file(Path(args.path), out_path=op, seed=args.seed, auto_resize_board=args.auto_resize_board)
        print(json.dumps(pl_res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "pcb-route":
        op = Path(args.out) if args.out else None
        fjar = Path(args.freerouting_jar) if args.freerouting_jar else None
        rt_res = run_pcb_route_file(
            Path(args.path),
            out_path=op,
            engine=args.engine,
            grid_mil=args.grid,
            with_fanout_and_pour=(not args.no_pour),
            freerouting_jar=fjar,
            stackup_code=args.stackup,
        )
        print(json.dumps(rt_res, ensure_ascii=False, indent=2))
        return 0 if rt_res.get("ok") else 1

    if args.cmd == "auto-layout":
        op = Path(args.out) if args.out else None
        svg_p = Path(args.svg) if args.svg else None
        ibom_p = Path(args.ibom) if args.ibom else None
        fjar = Path(args.freerouting_jar) if args.freerouting_jar else None
        try:
            al_res = run_autonomous_layout(
                Path(args.path),
                out_path=op,
                stackup_code=args.stackup,
                engine=args.engine,
                grid_mil=args.grid,
                seed=args.seed,
                auto_resize_board=(not args.no_resize_board),
                svg_out=svg_p,
                ibom_out=ibom_p,
                freerouting_jar=fjar,
                board_plan_path=args.board_plan,
                native_verify=args.native_verify,
            )
        except (OSError, ValueError) as exc:
            al_res = {"ok": False, "error": str(exc)}
        print(json.dumps(al_res, indent=2))
        return 0 if al_res.get("ok") else 1

    if args.cmd == "pcb-pour":
        op = Path(args.out) if args.out else None
        pr_res = run_pcb_pour_file(Path(args.path), out_path=op)
        print(json.dumps(pr_res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "pcb-silk":
        op = Path(args.out) if args.out else None
        sk_res = run_pcb_silk_file(Path(args.path), out_path=op)
        print(json.dumps(sk_res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "dsn-export":
        docs = load_project_docs(Path(args.path))
        pcb = parse_pcb_from_docs(docs)
        dsn_res = export_pcb_to_dsn(pcb, Path(args.out))
        print(json.dumps(dsn_res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "ses-import":
        op = Path(args.out) if args.out else None
        ses_res = import_ses_to_project(Path(args.path), Path(args.ses), out_path=op)
        print(json.dumps(ses_res, ensure_ascii=False, indent=2))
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
        if args.cart_csv:
            bres["shopping_cart"] = export_jlcpcb_cart_csv(bres, Path(args.cart_csv), board_sets=args.sets)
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
        bp_p = Path(args.board_plan) if args.board_plan else None
        eco_p = Path(args.eco_md) if args.eco_md else None
        dres = diff_projects(Path(args.old), Path(args.new), svg_out=svg_p, board_plan_path=bp_p, eco_md_out=eco_p)
        print(json.dumps(dres, ensure_ascii=False, indent=2))
        return 0 if dres["risk_assessment"]["anchor_lock_violations"] == 0 else 1

    if args.cmd == "lib-build":
        lres = build_custom_part_from_file(Path(args.spec), Path(args.dir))
        print(json.dumps(lres, ensure_ascii=False, indent=2))
        return 0 if lres.get("ok") else 1

    if args.cmd == "review":
        rres = run_one_shot_review(
            Path(args.path),
            spec_path=Path(args.spec) if args.spec else None,
            out_dir=Path(args.out_dir) if args.out_dir else None,
            html_out=Path(args.html) if args.html else None,
            pcb_title=args.pcb_title,
            live_stock=args.live,
            compact=args.compact,
        )
        print(json.dumps(rres, ensure_ascii=False, indent=2))
        return 0 if rres["passed"] else 1

    if args.cmd == "impedance":
        if args.list_stackups:
            st_list = {k: {"layers": v.layers, "prepreg_h_mil": v.prepreg_h_mil, "er": v.er, "description": v.description} for k, v in JLCPCB_STACKUPS.items()}
            print(json.dumps(st_list, ensure_ascii=False, indent=2))
            return 0
        if args.target_ohm is not None:
            ires = solve_width_for_target_impedance(
                args.stackup,
                mode=args.mode,
                target_ohm=args.target_ohm,
                gap_or_space_mil=args.gap,
            )
        else:
            ires = build_stackup_design_profile(args.stackup)
        print(json.dumps(ires, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "pi-audit":
        pi_out: dict[str, Any] = {}
        if args.width is not None:
            pi_out["trace_calc"] = calc_ipc2152_trace_current(
                args.width,
                args.length,
                cu_oz=args.cu_oz,
                delta_t_c=args.delta_t,
                is_internal=args.internal,
                load_current_a=args.current,
            )
        if args.path:
            docs = load_project_docs(Path(args.path))
            pcb = parse_pcb_from_docs(docs)
            pi_out["pcb_power_integrity"] = audit_pcb_power_integrity(pcb, cu_oz=args.cu_oz)
        if not pi_out:
            parser.error("Provide --path <pcb_or_project> and/or --width <mil>")
        print(json.dumps(pi_out, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "spice":
        enet = _load_netlist_any(args.enet, args.project)
        ocir = Path(args.out) if args.out else None
        sres = generate_spice_deck(
            enet,
            focus_net=args.focus_net,
            stim_net=args.stim_net,
            hops=args.hops,
            out_cir=ocir,
            run_ngspice=args.run_ngspice,
        )
        if args.json or ocir is not None:
            print(json.dumps({k: v for k, v in sres.items() if k != "deck_text" or ocir is None}, ensure_ascii=False, indent=2))
        else:
            print(sres["deck_text"])
        return 0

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
        if args.verify_firmware:
            vres = verify_firmware_pin_contract(enet, Path(args.verify_firmware), mcu_des=args.mcu_des)
            if args.out_dir:
                vres["handoff"] = write_handoff_files(enet, Path(args.out_dir), project_name=args.project, mcu_des=args.mcu_des)
            print(json.dumps(vres, ensure_ascii=False, indent=2))
            return int(vres["exit_code"])
        if not args.out_dir:
            parser.error("handoff requires --out-dir (or --verify-firmware <path>)")
        out = write_handoff_files(enet, Path(args.out_dir), project_name=args.project, mcu_des=args.mcu_des)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "signoff":
        svg_p = Path(args.svg) if args.svg else None
        so_res = run_signoff_file(
            Path(args.path),
            pcb_title=args.pcb_title,
            svg_out=svg_p,
            rf_target_width_mil=args.rf_width,
        )
        print(json.dumps(so_res, ensure_ascii=False, indent=2))
        return 0 if so_res["passed"] else 1

    if args.cmd == "ground-stitch":
        op = Path(args.out) if args.out else None
        gs_res = run_ground_stitch_file(
            Path(args.path),
            out_path=op,
            gnd_net=args.gnd_net,
            perimeter_pitch_mil=args.pitch,
        )
        print(json.dumps(gs_res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "pin-swap":
        svg_p = Path(args.svg) if args.svg else None
        ho_d = Path(args.handoff_dir) if args.handoff_dir else None
        ap_d = Path(args.apply_copy) if args.apply_copy else None
        ps_res = run_pin_swap_file(
            Path(args.path),
            mcu_des=args.mcu_des,
            svg_out=svg_p,
            handoff_dir=ho_d,
            apply_copy_dir=ap_d,
            project_name=args.project,
            allow_rotation_search=(not args.no_rotate),
            enforce_pinmux=(not args.no_pinmux),
        )
        print(json.dumps(ps_res, ensure_ascii=False, indent=2))
        return 0 if ps_res.get("exti_conflicts_after", 0) == 0 else 1

    if args.cmd == "tapeout-signoff":
        proj_p = Path(args.path)
        if args.export_golden_fab:
            exp_res = export_golden_fab_bundle(proj_p, Path(args.export_golden_fab))
            print(json.dumps(exp_res, ensure_ascii=False, indent=2))
            return 0
        if args.benchmark_mutations:
            bm_res = run_tapeout_mutation_benchmark(proj_p)
            print(json.dumps(bm_res, ensure_ascii=False, indent=2))
            return 0 if bm_res["ok"] else 1
        tp_res = run_tapeout_signoff_file(
            proj_p,
            gerber_path=Path(args.gerber) if args.gerber else None,
            bom_path=Path(args.bom) if args.bom else None,
            cpl_path=Path(args.cpl) if args.cpl else None,
            variant_name=args.variant,
            self_test_golden=args.self_test,
            require_full_fab=args.require_full_fab,
        )
        print(json.dumps(tp_res, ensure_ascii=False, indent=2))
        return int(tp_res["exit_code"])

    if args.cmd == "lens":
        refs_list = [r.strip() for r in args.refs.split(",") if r.strip()] if args.refs else None
        ln_res = run_lens_file(
            Path(args.path),
            Path(args.out),
            pcb_title=args.pcb_title,
            focus_group=args.focus_group,
            refs=refs_list,
            margin_mil=args.margin,
        )
        print(json.dumps(ln_res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "mcp":
        return run_mcp_stdio()

    return 1


if __name__ == "__main__":
    sys.exit(main())
