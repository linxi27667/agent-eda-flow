"""Unified CLI entry point (`agent-eda`) for `agent-eda-flow` (Agent-authored hardware base, verification, Studio & Companion Plugin)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .audit import audit_enet_data
from .blocks import get_block, instantiate_block, list_blocks
from .board_plan import load_board_plan
from .bom_optimizer import export_jlcpcb_cart_csv, optimize_bom_from_enet
from .diff_engine import diff_projects
from .eda_client_bridge import (
    client_project_ops,
    lcsc_get_pins,
    lcsc_get_pins_batch,
    lcsc_search_parts,
    lcsc_search_parts_batch,
    open_project_in_client,
    run_client_verification,
)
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
from .fab_cost_audit import (
    DEFAULT_EXTENDED_FEE_CNY,
    audit_fab_cost,
    format_fab_cost_text,
    render_fab_cost_html,
)
from .handoff import verify_firmware_pin_contract, write_handoff_files
from .ibom import export_ibom_html
from .lens import run_lens_file
from .lib_builder import build_custom_part_from_file
from .mcp_installer import SUPPORTED_MCP_CLIENTS, install_mcp_config
from .mcp_quickstart import (
    ALL_ACCEPTED_CLIENTS as QUICKSTART_ACCEPTED_CLIENTS,
)
from .mcp_quickstart import (
    format_mcp_quickstart_text,
    init_mcp_quickstart,
)
from .mcp_server import TOOLS as MCP_TOOLS
from .mcp_server import run_mcp_stdio
from .mcu_pinmux_validator import validate_mcu_and_board_pinmux
from .parts_catalog import resolve_part_by_lcsc_or_id
from .pcb_audit import audit_pcb_file
from .physics_solver import solve_schematic_physics
from .plugins import get_registry as get_plugin_registry
from .review_runner import run_one_shot_review
from .sch_builder import build_schematic_from_spec, patch_schematic_project
from .sch_engine import (
    annotate_schematic_project,
    audit_schematic_canvas,
    synthesize_offsheet_layout_panels,
)
from .showcase import generate_showcase_site
from .si_pi_engine import (
    JLCPCB_STACKUPS,
    audit_pcb_power_integrity,
    build_stackup_design_profile,
    calc_ipc2152_trace_current,
    solve_width_for_target_impedance,
)
from .signoff_engine import run_ground_stitch_file, run_signoff_file
from .spec_gate import init_task_workspace, validate_design_spec
from .spice_verify import run_spice_verification
from .studio_server import run_studio_cli
from .tapeout_signoff import (
    export_golden_fab_bundle,
    run_tapeout_mutation_benchmark,
    run_tapeout_signoff_file,
)
from .workflow_compiler import (
    build_agent_roadmap,
    clone_channel_array_file,
    compile_board_architecture,
    evaluate_workflow_gates,
    inspect_orchestration_status,
)

LEGACY_REMOVED_CLI_COMMANDS = frozenset({"pcb-place", "pcb-route", "auto-layout"})


def _legacy_auto_removed_payload(command: str) -> dict[str, Any]:
    return {
        "ok": False,
        "error_code": "LEGACY_AUTO_REMOVED",
        "command": command,
        "error": (
            f"历史自动布局/布线引擎命令 '{command}' 已在物理大瘦身中按 docs/PLUGIN_AND_BASE_CHARTER.md 彻底移除；"
            "请改用 `agent-eda signal` + `agent-eda draw-sch` / `agent-eda draw-pcb` 完成自主绘改与验真。"
        ),
        "recommended_commands": [
            "signal",
            "draw-sch",
            "draw-pcb",
            "sch-audit",
            "pcb-audit",
            "client-verify",
            "lcsc-pins",
        ],
        "charter": "docs/PLUGIN_AND_BASE_CHARTER.md",
    }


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
    # Ensure UTF-8 JSON output never crashes with UnicodeEncodeError on cp1252/legacy Windows consoles
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            try:
                _stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = argparse.ArgumentParser(
        prog="agent-eda",
        description=(
            "Agent-authored EasyEDA Pro base CLI. "
            "Recommended core path: signal, draw-sch, draw-pcb, sch-audit, pcb-audit, client-verify, lcsc-pins. "
            "See docs/AGENT_DRAWING.md and docs/PLUGIN_AND_BASE_CHARTER.md."
        ),
        epilog=(
            "Recommended agent-authored commands: signal, draw-sch, draw-pcb, sch-audit, pcb-audit, client-verify, lcsc-pins.\n"
            "[REMOVED] Historical auto-solvers (pcb-place, pcb-route, auto-layout) were physically removed per "
            "docs/PLUGIN_AND_BASE_CHARTER.md and always exit 2 with guidance toward signal + draw-sch / draw-pcb."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    sig = sub.add_parser("signal", help="[RECOMMENDED] Read a local signal across series parts and branches, from circuit data or a project")
    sig.add_argument("--path", type=Path, required=True, help="Electrical topology JSON, bundle directory or single-board EasyEDA project")
    start = sig.add_mutually_exclusive_group(required=True)
    start.add_argument("--net", help="Exact net name")
    start.add_argument("--pin", help="Physical REF.PIN")
    sig.add_argument("--hops", type=int, default=3, help="Maximum passive crossings (0..8)")
    sig.add_argument("--limit", type=int, default=32, help="Max terminals listed per net (1..512, default 32)")
    sig.add_argument("--views", type=Path, help="Fresh external directory for schematic geometry SVG and/or PCB detail PNG")
    sig.add_argument("--json", action="store_true", help="Output JSON (default; accepted for CLI consistency)")
    sch = sub.add_parser("draw-sch", help="[RECOMMENDED] Probe pins or write only authored schematic geometry (sheet units, +Y up)")
    sch.add_argument("--design", type=Path, required=True, help="Explicit design.json (parts, sch.place, sch.wires)")
    mode = sch.add_mutually_exclusive_group(required=True)
    mode.add_argument("--geometry", action="store_true", help="Return local and placed pin tips without building")
    mode.add_argument("--out", type=Path, help="New candidate directory")
    sch_base = sch.add_mutually_exclusive_group()
    sch_base.add_argument("--base", type=Path, help="Reject any change to an earlier schematic's BOM and pin nets")
    sch_base.add_argument("--extend-base", type=Path, help="Require all earlier BOM/pin nets to stay unchanged while allowing new sheets/parts")
    sch.add_argument("--live", action="store_true", help="Permit real SYS_LIB client access for ic parts")
    sch.add_argument("--json", action="store_true", help="Output JSON (default; accepted for CLI consistency)")
    scmp = sub.add_parser(
        "sch-compose",
        help="[RECOMMENDED] Deterministic 0-token schematic subcircuit layout ruler (compiles sch-compose/v1 JSON to grid-10 draw-sch JSON and optional audited project)",
    )
    scmp.add_argument("--spec", type=Path, required=True, help="Path to agent-eda-flow/sch-compose/v1 JSON spec")
    scmp.add_argument("--emit-design", type=Path, default=None, help="Optional path to write transparent standard draw-sch design.json")
    scmp.add_argument("--out", type=Path, default=None, help="Optional fresh output directory to build and strictly audit the schematic")
    scmp_base = scmp.add_mutually_exclusive_group()
    scmp_base.add_argument("--base", type=Path, help="Reject any change to an earlier schematic's BOM and pin nets (requires --out)")
    scmp_base.add_argument("--extend-base", type=Path, help="Require all earlier BOM/pin nets to stay unchanged while allowing new sheets/parts (requires --out)")
    scmp.add_argument("--live", action="store_true", help="Permit real SYS_LIB client access for ic parts")
    scmp.add_argument("--json", action="store_true", help="Output JSON (default; accepted for CLI consistency)")
    board = sub.add_parser("draw-pcb", help="[RECOMMENDED] Apply exact stackup, fab_rules, placements, silk, tracks, vias, pours, regions, cutouts, outline and colors to a new copy")
    board.add_argument("--path", type=Path, required=True, help="Single-board .eprj3 project directory")
    board.add_argument("--patch", type=Path, required=True, help="Manual actions JSON (see docs/AGENT_DRAWING.md)")
    board.add_argument("--out", type=Path, required=True, help="New directory outside the input")
    board.add_argument("--json", action="store_true", help="Output JSON (default; accepted for CLI consistency)")
    pruler = sub.add_parser(
        "pcb-ruler",
        help="[RECOMMENDED] Master CAD deterministic PCB drafting rulers (diff_pair / bga_fanout / corridor / bus_river / diff_bundle / power_fanout / via_fence / gloss / bundle_inspect / place_array) outputting draw-pcb JSON fragments & exact obstacle checks (zero auto-solvers)",
    )
    pruler.add_argument(
        "mode",
        nargs="?",
        choices=[
            "diff_pair",
            "diff-pair",
            "bga_fanout",
            "bga-fanout",
            "corridor",
            "bus_river",
            "bus-river",
            "diff_bundle",
            "diff-bundle",
            "power_fanout",
            "power-fanout",
            "via_fence",
            "via-fence",
            "gloss",
            "bundle_inspect",
            "bundle-inspect",
            "place_array",
            "place-array",
            "place_relative",
            "place-relative",
            "via_pockets",
            "via-pockets",
            "prune_redundant",
            "prune-redundant",
            "qfn_escape",
            "qfn-escape",
            "rounded45_pair",
            "rounded45-pair",
            "round_tune",
            "round-tune",
            "check_channels",
            "check-channels",
            "near_fanout",
            "near-fanout",
            "return_stitch",
            "return-stitch",
        ],
        default=None,
        help="Ruler mode (19 deterministic modes incl. Wave 7.8 rounded45_pair, round_tune, check_channels, near_fanout, return_stitch)",
    )
    pruler.add_argument("--spec", type=Path, default=None, help="Path to JSON spec for the selected ruler mode")
    pruler.add_argument("--path", type=Path, default=None, help="Optional source .eprj3/.epcb2/.epro2 for pad lookup, BGA ref, collision pre-check, or corridor/bundle_inspect/gloss query")
    pruler.add_argument("--out", type=Path, default=None, help="Optional path to write the output JSON result")
    pruler.add_argument("--ref", default=None, help="BGA component designator for bga_fanout")
    pruler.add_argument("--layer", type=int, default=None, help="Copper layer_id (1, 2, or 15..46)")
    pruler.add_argument("--bbox", nargs=4, type=float, metavar=("X1", "Y1", "X2", "Y2"), default=None, help="Corridor / bundle_inspect bbox_mil [x1 y1 x2 y2]")
    pruler.add_argument("--axis", choices=["x", "y"], default=None, help="Corridor travel axis ('x' horizontal or 'y' vertical)")
    pruler.add_argument("--width", type=float, default=None, help="Track width_mil / track_width_mil")
    pruler.add_argument("--clearance", type=float, default=None, help="Clearance in mil")
    pruler.add_argument("--quadrant-mode", default=None, help="BGA fanout quadrant_mode ('4quad', 'explicit', 'vippo')")
    pruler.add_argument("--angle", type=float, default=None, help="Explicit angle_deg for bga_fanout")
    pruler.add_argument("--via-od", type=float, default=None, help="Via outer diameter in mil")
    pruler.add_argument("--via-drill", type=float, default=None, help="Via drill diameter in mil")
    pruler.add_argument("--render-png", type=Path, default=None, help="Optional output PNG path for bundle_inspect 200-mil coordinate grid view")
    pruler.add_argument("--nets", default=None, help="Optional comma-separated net names for bundle_inspect / gloss / bus_river")
    pruler.add_argument("--json", action="store_true", help="Output JSON (default; accepted for CLI consistency)")

    p_det = sub.add_parser("detect", help="Detect EasyEDA Desktop CLI (lceda-pro/easyeda-pro), vendored eprj3 v2.2.11 & work root")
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

    # --- Removed Historical Auto-Solvers (zero-dependency charter refusal stubs) ---
    for _removed_cmd in ("pcb-place", "pcb-route", "auto-layout"):
        _p_rem = sub.add_parser(
            _removed_cmd,
            help="[REMOVED] 历史自动布局/布线引擎已彻底移除，请改用 signal + draw-sch / draw-pcb",
        )
        _p_rem.add_argument("legacy_args", nargs=argparse.REMAINDER, help=argparse.SUPPRESS)

    p_ins = sub.add_parser("pcb-inspect", help="Spatial X-ray PCB inspector for AI Agents (power rail clusters + split-plane preview, timing/diff-pair coupling, aesthetics craftsmanship score, nets, components, poured islands, region query)")
    p_ins.add_argument("--path", required=True, help="Path to .eprj3 folder, .epcb2 file, or .epro2 archive")
    p_ins.add_argument("--view", choices=["summary", "power", "timing", "aesthetics", "congestion", "nets", "components", "islands", "region", "health", "dfm"], default="summary", help="Inspection view (default: summary)")
    p_ins.add_argument("--svg", default=None, help="Optional SVG output path for --view congestion")
    p_ins.add_argument("--net", default=None, help="Substring filter for --view nets")
    p_ins.add_argument("--side", choices=["top", "bottom"], default=None, help="Side filter for --view components")
    p_ins.add_argument("--rect-mm", nargs=4, type=float, metavar=("X1", "Y1", "X2", "Y2"), default=None, help="Query box in mm for --view region")
    p_ins.add_argument("--no-split-preview", action="store_true", help="Skip suggested split power plane synthesis in --view power")
    p_ins.add_argument("--pcb-title", default=None, help="Optional PCB document title")
    p_ins.add_argument("--json", action="store_true")

    p_pp = sub.add_parser("pcb-patch", help="Apply an Agent-authored surgical JSON patch directly to a PCB (placements, add/remove tracks/vias/pours/keepouts, board outline)")
    p_pp.add_argument("--path", required=True, help="Path to .eprj3 folder, .epcb2 file, or .epro2 archive")
    p_pp.add_argument("--patch", required=True, help="Path to surgical PCB patch JSON file")
    p_pp.add_argument("--out", default=None, help="Optional output path (in-place if omitted)")
    p_pp.add_argument("--verify-drc", action="store_true", help="Run vendored easyeda-eprj3 offline DRC immediately after patching")
    p_pp.add_argument("--json", action="store_true")

    # --- Verification, Physics, BOM, iBOM, Diff, Custom Lib & Review ---
    p_aud = sub.add_parser("audit", help="Run deterministic electrical, surge-derating & BOM LCSC gates on .eprj3 / .epro2 / .enet")
    p_aud.add_argument("--enet", default=None, help="Path to .enet, .eprj3 folder, or .epro2 archive")
    p_aud.add_argument("--project", default=None, help="Path to .eprj3 folder or .epro2 archive")
    p_aud.add_argument("--spec", default=None, help="Optional path to design-spec.md")
    p_aud.add_argument("--allow-single-pin", default="", help="Comma-separated allowed single-pin nets")
    p_aud.add_argument("--module-contracts", default=None, help="Optional W6 agent-eda-flow/module-contract/v1 JSON path")
    p_aud.add_argument("--firmware", default=None, help="Optional firmware header/dir for W6 digital-interface contract cross-check")
    p_aud.add_argument("--verify-spice", action="store_true", help="Run embedded W4 SPICE specs inside W6 analog module contracts")
    p_aud.add_argument("--power-tree-svg", default=None, help="Optional output path for topology-derived DC power-tree & burn-board SVG")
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

    p_paud = sub.add_parser("pcb-audit", help="[RECOMMENDED] 10-gate 4..12-layer EMC/safety/SMT/diff-pair/timing PCB deep audit + Red-Circle SVG")
    p_paud.add_argument("--path", required=True, help="Path to .eprj3 folder, .epcb2 file, or .epro2 archive")
    p_paud.add_argument("--pcb-title", default=None, help="Optional PCB document title")
    p_paud.add_argument("--svg", default=None, help="Output path for numbered Red-Circle annotated SVG map")
    p_paud.add_argument("--plan", "--board-plan", dest="plan", default=None, help="Optional board-plan.json path to enable P18 diff-pair coupling, bga_vippo & fabrication DRC rules")
    p_paud.add_argument("--stackup-roles", default=None, help="Optional JSON file mapping copper layer_id -> role (SIGNAL/GND_PLANE/PWR_PLANE/PLANE/MIXED)")
    p_paud.add_argument("--diff-pairs", default=None, help="Optional JSON file listing differential pairs for P18 coupling audit")
    p_paud.add_argument("--timing-groups", default=None, help="Optional JSON file listing high-speed timing_groups for P19 intra/inter-group skew audit")
    p_paud.add_argument("--check-diff-coupling", action="store_true", help="Auto-detect and audit differential-pair coupling even without --plan/--diff-pairs")
    p_paud.add_argument("--strict-3d", action="store_true", help="Escalate P26 missing 3D model bindings from warning to hard error")
    p_paud.add_argument("--include-eprj3-drc", action="store_true", help="Also run vendored easyeda-eprj3 4-gate checks if folder is .eprj3")
    p_paud.add_argument("--text", action="store_true", help="Print concise human-readable text report (including prominent P20 craftsmanship metrics) instead of JSON")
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
    p_diff.add_argument("--module-contracts", default=None, help="Optional W6 module-contract/v1 JSON for change-impact & invalidated-evidence analysis")
    p_diff.add_argument("--declared-scope", action="append", default=None, help="Expected changed component/wildcard/net scope (repeatable or comma-separated) for zero-collateral ECO proof")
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

    p_sp = sub.add_parser("spice", help="Generate ngspice / LTspice .cir simulation deck and optionally run W4 metric verification")
    p_sp.add_argument("--enet", default=None, help="Path to .enet, .eprj3 folder, or .epro2 archive")
    p_sp.add_argument("--project", default=None, help="Path to .eprj3 folder or .epro2 archive")
    p_sp.add_argument("--focus-net", default=None, help="Optional net name to slice local analog filter/divider neighborhood")
    p_sp.add_argument("--stim-net", default=None, help="Optional net name to inject AC 1.0V sweep source")
    p_sp.add_argument("--hops", type=int, default=2, help="Neighborhood BFS radius around --focus-net (default: 2)")
    p_sp.add_argument("--out", default=None, help="Optional output .cir file path")
    p_sp.add_argument("--run-ngspice", action="store_true", help="Execute controlled ngspice -b batch simulation")
    p_sp.add_argument("--verify-spec", default=None, help="Optional agent-eda-flow/spice-spec/v1 JSON path to assert numeric DC/AC limits")
    p_sp.add_argument("--f-start", type=float, default=0.1, help="AC sweep start frequency in Hz (default: 0.1)")
    p_sp.add_argument("--f-stop", type=float, default=100000.0, help="AC sweep stop frequency in Hz (default: 100000)")
    p_sp.add_argument("--points-per-dec", type=int, default=50, help="AC sweep points per decade (default: 50)")
    p_sp.add_argument("--load-ohm", type=float, default=None, help="Optional load resistance in ohms on focus_net -> GND")
    p_sp.add_argument("--load-pf", type=float, default=None, help="Optional load capacitance in pF on focus_net -> GND")
    p_sp.add_argument("--sweep-corners", action="store_true", help="Run worst-case corner sweep using spec tolerances")
    p_sp.add_argument("--ngspice-bin", default=None, help="Optional explicit ngspice executable path")
    p_sp.add_argument("--report-md", default=None, help="Optional Markdown + companion JSON verification card path")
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

    p_so = sub.add_parser("signoff", help="Fourth-order 7-gate RF stub / 3W crosstalk / solder-mask dam / silk / 0-via pour / return-split / diff-coupling & timing-group sign-off")
    p_so.add_argument("--path", required=True, help="Path to .eprj3 folder, .epro2 archive, or .epcb2 file")
    p_so.add_argument("--pcb-title", default=None, help="Optional PCB document title")
    p_so.add_argument("--rf-width", type=float, default=None, help="Optional target 50-ohm RF width in mil")
    p_so.add_argument("--stackup-roles", default=None, help="Optional JSON file mapping copper layer_id -> role")
    p_so.add_argument("--diff-pairs", default=None, help="Optional JSON file listing differential pairs")
    p_so.add_argument("--timing-groups", default=None, help="Optional JSON file listing high-speed timing_groups")
    p_so.add_argument("--strict-3d", action="store_true", help="Escalate P26 missing 3D model bindings from warning to hard error")
    p_so.add_argument("--svg", default=None, help="Optional multi-layer inspection sheet SVG output path")
    p_so.add_argument("--json", action="store_true")

    p_gs = sub.add_parser("ground-stitch", help="Synthesize collision-free stackup-aware (14/8 mil 6L+, 24.2/12.1 mil 2-4L) GND perimeter + interior matrix + island-seeking stitching vias")
    p_gs.add_argument("--path", required=True, help="Path to .eprj3 folder, .epro2 archive, or .epcb2 file")
    p_gs.add_argument("--out", default=None, help="Optional output path (in-place if omitted)")
    p_gs.add_argument("--gnd-net", default="GND", help="Ground net name (default GND)")
    p_gs.add_argument("--pitch", type=float, default=None, help="Board perimeter stitch pitch in mil (default: auto 200 mil 6L+ / 300 mil 2-4L)")
    p_gs.add_argument("--interior-pitch", type=float, default=None, help="Interior GND stitch grid pitch in mil (default: auto 180 mil 6L+ / 260 mil 4L; 0 disables)")
    p_gs.add_argument("--grid-style", choices=["ortho", "staggered"], default="ortho", help="Interior stitching matrix pattern (default: ortho)")
    p_gs.add_argument("--via-od", type=float, default=None, help="Stitching via outer diameter in mil (default: auto 14.0 6L+ / 24.2 2-4L)")
    p_gs.add_argument("--via-drill", type=float, default=None, help="Stitching via drill diameter in mil (default: auto 8.0 6L+ / 12.1 2-4L)")
    p_gs.add_argument("--clearance", type=float, default=None, help="Clearance to other copper in mil (default: auto 8.5 6L+ / 14.0 2-4L)")
    p_gs.add_argument("--edge-inset", type=float, default=None, help="Perimeter fence inset from board outline in mil (default: auto 45 6L+ / 70 2-4L)")
    p_gs.add_argument("--no-stitch-islands", action="store_true", help="Disable Pass 5 rebuilt-island & open-pocket stitching")
    p_gs.add_argument("--json", action="store_true")

    p_tp = sub.add_parser("tapeout-signoff", help="4-source physical tapeout sign-off (Gerber/Drill artwork netlist vs SCH/PCB/Variant/BOM/CPL + 24-mutant benchmark)")
    p_tp.add_argument("--path", required=True, help="Path to .eprj3 folder or .epro2 archive")
    p_tp.add_argument("--gerber", default=None, help="Optional Gerber ZIP or directory containing RS-274X & Excellon .drl")
    p_tp.add_argument("--reference-gerber", help="Optional comparison ZIP/folder for same-scale SVG details with --report-md")
    p_tp.add_argument("--bom", default=None, help="Optional production BOM CSV/TSV")
    p_tp.add_argument("--cpl", default=None, help="Optional pick-and-place CPL CSV / UTF-16LE TSV")
    p_tp.add_argument("--variant", default=None, help="Optional assembly variant name (.evar)")
    p_tp.add_argument("--self-test", action="store_true", help="Synthesize golden fab package in memory and run full 4-source verification")
    p_tp.add_argument("--export-golden-fab", default=None, help="Optional directory to export deterministic RS-274X Gerber ZIP + BOM + UTF-16LE CPL")
    p_tp.add_argument("--benchmark-mutations", action="store_true", help="Run 24-mutant surgical fault-injection benchmark (100%% recall check)")
    p_tp.add_argument("--require-full-fab", action="store_true", help="Return exit code 2 (UNMEASURED) if Gerber/BOM/CPL inputs are missing")
    p_tp.add_argument("--lvs-only", action="store_true", help="Skip full-stack eprj3 ERC/LINT/DRC and PCB 10-gate checks; run 4-source LVS only")
    p_tp.add_argument("--strict-freshness", action="store_true", default=True, help="Fail sign-off if artifact generator version is older or spec_sha256 drifted (enabled by default)")
    p_tp.add_argument("--allow-stale", action="store_true", help="Opt out of default strict freshness guard when auditing legacy or drifted artifacts")
    p_tp.add_argument("--native-batch", type=Path, help="Verify actual files against a native batch.json")
    p_tp.add_argument("--revision", help="Expected board revision from review")
    p_tp.add_argument("--plane-plan", type=Path, help="Explicit reference planes, anchors, openings and signal paths in mm")
    p_tp.add_argument("--release-check", action="store_true",help="Require matched batch, full checks, plane plan and independent approval")
    p_tp.add_argument("--report-md", default=None, help="Write sign-off card plus full .md.json evidence (offline only)")
    p_tp.add_argument("--compact", action="store_true", help="Summarize after saving full --report-md evidence")
    p_tp.add_argument("--plan", "--board-plan", dest="board_plan", default=None, help="Optional board-plan JSON path whose fabrication DRC rules apply")
    p_tp.add_argument("--with-plugins", default=None, help="Comma-separated optional hot-plug modules to run during signoff (e.g. sim,fab-cost,mcu-pinmux)")
    p_tp.add_argument("--without-plugins", default=None, help="Comma-separated hot-plug modules to skip during signoff")
    p_tp.add_argument("--json", action="store_true")

    p_ln = sub.add_parser("lens", help="Render high-magnification PCB microscope contact sheet SVG (auto Bottom mirror, Pin-1, CPL arrow, 0.5mm grid)")
    p_ln.add_argument("--path", required=True, help="Path to .eprj3 folder, .epro2 archive, or .epcb2 file")
    p_ln.add_argument("--out", required=True, help="Output contact-sheet SVG file path")
    p_ln.add_argument("--focus-group", choices=["active_ics", "polarized", "connectors", "crystals", "all"], default="active_ics")
    p_ln.add_argument("--refs", default=None, help="Optional comma-separated designators (e.g. U1,D1,C1)")
    p_ln.add_argument("--margin", type=float, default=95.0, help="Viewport margin around each component in mil (default 95)")
    p_ln.add_argument("--pcb-title", default=None)

    # --- v0.9.0 Cross-Tier Human-Seeded & Dumb-Model-Proof Workflow Subcommands ---
    p_pi0 = sub.add_parser("plan-init", help="Auto-discover functional zones, human golden seeds, isomorphic N-channel arrays, symmetric port swaps, 2D ASCII floorplan & starter board-plan")
    p_pi0.add_argument("--path", required=True, help="Path to .eprj3 folder or .epro2 archive")
    p_pi0.add_argument("--pcb-title", default=None, help="Optional PCB document title in multi-PCB archives (e.g. PCB2)")
    p_pi0.add_argument("--stackup", choices=sorted(JLCPCB_STACKUPS), default="JLC04161H-7628")
    p_pi0.add_argument("--out-plan", default=None, help="Optional path to write starter board-plan.json")
    p_pi0.add_argument("--json", action="store_true")

    p_cln = sub.add_parser("clone-channels", help="Stamp Master Channel 0 human/expert placement (and optional routed copper tracks & vias!) onto 1xN / Nx1 / RxC arrays")
    p_cln.add_argument("--path", required=True, help="Path to .eprj3 folder, .epcb2 file, or .epro2 archive")
    p_cln.add_argument("--out", default=None, help="Optional output path")
    p_cln.add_argument("--pcb-title", default=None)
    p_cln.add_argument("--group-id", default=None, help="Target isomorphic group_id from `plan-init`")
    p_cln.add_argument("--anchor-seed", default=None, help="Master channel anchor ref (e.g. U6, Q1, RLY1)")
    p_cln.add_argument("--rows", type=int, default=None)
    p_cln.add_argument("--cols", type=int, default=None)
    p_cln.add_argument("--pitch-x", type=float, default=200.0, help="Column pitch in mil (default: 200)")
    p_cln.add_argument("--pitch-y", type=float, default=-500.0, help="Row pitch in mil (default: -500)")
    p_cln.add_argument("--no-copy-copper", action="store_true", help="Clone component placement only without copying master copper tracks/vias")
    p_cln.add_argument("--json", action="store_true")

    p_wf = sub.add_parser("workflow-check", help="Full-stack dumb-model-proof workflow gatekeeper: reports stage status and exact next deterministic command")
    p_wf.add_argument("--path", required=True, help="Path to .eprj3 folder or .epro2 archive")
    p_wf.add_argument("--pcb-title", default=None)
    p_wf.add_argument("--spec", default=None, help="Optional path to design-spec.md")
    p_wf.add_argument("--fab-dir", default=None, help="Optional Gerber/BOM/CPL manufacturing directory")
    p_wf.add_argument("--run-dir", default=None, help="Optional R5 out-of-tree orchestration run directory to inspect")
    p_wf.add_argument("--json", action="store_true")

    p_quality = sub.add_parser("quality-check", help="Verify datasheet evidence, actual schematic/PCB endpoints and assembly silk")
    p_quality.add_argument("--path", help="Reload an existing .eprj3 candidate in place, read-only")
    p_quality.add_argument("--design", help="Structured design JSON for read-only pre-build review")
    p_quality.add_argument("--capture-footprint", metavar="REF", help="Capture one complete footprint from --path for an offline build")

    # --- v1.1.0 Agent-Native LCSC SYS_LIB Introspection, Structured Schematic Build/Patch & PinMux/Client Verification ---
    p_pts = sub.add_parser("parts", help="Search curated JLCPCB Basic-first & EasyEDA Pro SYS_LIB standard hardware components")
    p_pts.add_argument("--query", default="", help="Keyword, value, MPN, or LCSC C-code substring")
    p_pts.add_argument("--batch", default=None, help="Comma-separated search queries or LCSC C-codes resolved in ONE bridge session")
    p_pts.add_argument("--lcsc", default=None, help="Exact LCSC C-code (e.g. C404010)")
    p_pts.add_argument("--category", default=None, help="Filter by category (resistor/capacitor/crystal/oscillator/diode/protection/power_ic/mcu)")
    p_pts.add_argument("--package", default=None, help="Filter by package substring (e.g. 0402, QFN, DFN, SOT-23)")
    p_pts.add_argument("--basic-only", action="store_true", help="Only return JLCPCB Basic Library parts (zero feeder swap fee)")
    p_pts.add_argument("--limit", type=int, default=10, help="Maximum results returned per query (default: 10)")
    p_pts.add_argument("--live", action="store_true", help="Also query live EasyEDA Pro Desktop Client SYS_LIB (V4.1.94+)")
    p_pts.add_argument("--resolve", default=None, help="Exact part catalog id or LCSC C-number to resolve")
    p_pts.add_argument("--json", action="store_true")

    p_lpins = sub.add_parser("lcsc-pins", help="[RECOMMENDED] Query authoritative physical datasheet / EasyEDA SYS_LIB pin numbers & names for an IC or LCSC part")
    p_lpins.add_argument("identifier", nargs="?", default=None, help="LCSC C-code (e.g. C404010) or MPN (e.g. STM32H750VBT6)")
    p_lpins.add_argument("--batch", default=None, help="Comma-separated LCSC C-codes or MPNs to hydrate in ONE bridge session")
    p_lpins.add_argument("--live", action="store_true", help="Force live query against EasyEDA Pro Desktop Client SYS_LIB")
    p_lpins.add_argument("--json", action="store_true")

    p_sbld = sub.add_parser("sch-build", help="Build multi-sheet Bento .eprj3 schematic + #D60000 layout panels from an Agent-authored structured circuit JSON")
    p_sbld.add_argument("--spec", required=True, help="Path to Agent-authored schematic spec JSON (agent-eda-flow/sch-spec/v1)")
    p_sbld.add_argument("--out-dir", required=True, help="Output .eprj3 project directory")
    p_sbld.add_argument("--use-client-lib", action="store_true", help="Force live EasyEDA Pro SYS_LIB symbols & 3D footprints via installed desktop client (default: auto when client is running)")
    p_sbld.add_argument("--offline", action="store_true", help="Force offline portable symbol/footprint synthesis (skip live EasyEDA Pro SYS_LIB client)")
    p_sbld.add_argument("--no-auto-hydrate", action="store_true", help="Disable automatic live SYS_LIB pinout/pad hydration for out-of-catalog LCSC C-codes")
    p_sbld.add_argument("--json", action="store_true")

    p_sptc = sub.add_parser("sch-patch", help="Apply an Agent-authored incremental ECO patch to an existing .eprj3 project while preserving PCB placements")
    p_sptc.add_argument("--path", required=True, help="Source .eprj3 project directory")
    p_sptc.add_argument("--patch", required=True, help="Path to ECO patch JSON (rewire_pins/update_parts/add_parts/remove_parts/rename_nets)")
    p_sptc.add_argument("--out-dir", default=None, help="Optional output directory (patches in-place if omitted)")
    p_sptc.add_argument("--eco-md", default=None, help="Optional output path for ECO Markdown report")
    p_sptc.add_argument("--diff-svg", default=None, help="Optional output path for red/green revision Diff SVG")
    p_sptc.add_argument("--use-client-lib", action="store_true")
    p_sptc.add_argument("--json", action="store_true")

    p_pmux = sub.add_parser("pinmux-check", help="Validate MCU peripheral capabilities, package pin existence, datasheet PinMux/AF legality & VCAP/channel nets")
    p_pmux.add_argument("--project", default=None, help="Path to .eprj3 folder or .epro2 archive")
    p_pmux.add_argument("--enet", default=None, help="Optional path to extracted netlist JSON")
    p_pmux.add_argument("--json", action="store_true")

    p_cver = sub.add_parser("client-verify", help="[RECOMMENDED] Run real EasyEDA Pro Desktop Client (V4.1.94+) sch-drc, pcb-drc, fab export, netlist & high-res schematic/PCB PNG screenshots")
    p_cver.add_argument("--path", required=True, help="Path to .eprj3 project folder")
    p_cver.add_argument("--no-sch-drc", action="store_true", help="Skip client schematic DRC")
    p_cver.add_argument("--capture-batch", type=Path, help="Fresh external directory for a copied board and native evidence")
    p_cver.add_argument("--revision", help="Board revision for --capture-batch")
    p_cver.add_argument("--plane-plan", type=Path, help="Bind reference-plane intent before export")
    p_cver.add_argument("--pcb-drc", action="store_true", help="Run native EasyEDA Pro client PCB DRC")
    p_cver.add_argument("--no-rebuild-pours", action="store_true", help="Skip rebuilding copper pours before client pcb-drc / fab export / screenshots")
    p_cver.add_argument("--prune-rebuilt-islands", action="store_true", help="After rebuilding pours in EasyEDA Pro, detect remaining real P17 dead outer islands, stitch/mask them surgically, and run one fast rebuild pass")
    p_cver.add_argument("--export-fab", default=None, help="Optional output directory for native client-exported Gerber/BOM/CPL manufacturing bundle")
    p_cver.add_argument("--netlist-out", default=None, help="Optional output path for client-extracted netlist JSON")
    p_cver.add_argument("--screenshot-dir", default=None, help="Optional output directory for client-rendered PNG screenshots")
    p_cver.add_argument("--capture-3d", action="store_true", help="Also attempt real EasyEDA Pro V4.1.128 3D top/bottom/iso preview capture (honestly marks 3D_UNVERIFIED when unavailable/locked)")
    p_cver.add_argument("--doc", choices=["sch", "pcb", "both"], default="both")
    p_cver.add_argument("--json", action="store_true")

    p_cprj = sub.add_parser("client-project", help="List, create, or publish projects inside EasyEDA Pro Desktop Client workspaces & folders (e.g. Personal -> Agent测试)")
    p_cprj.add_argument("action", choices=["list", "create", "publish"], help="Workspace operation to run")
    p_cprj.add_argument("--name", default=None, help="Friendly project name in EasyEDA Pro workspace")
    p_cprj.add_argument("--team", default="Personal", help="Target workspace team name or UUID (default: Personal)")
    p_cprj.add_argument("--folder", default=None, help="Target workspace folder name or UUID (e.g. Agent测试)")
    p_cprj.add_argument("--create-folder", action="store_true", help="Create the folder automatically if missing in the target team")
    p_cprj.add_argument("--description", default="", help="Optional EasyEDA Pro project description")
    p_cprj.add_argument("--path", default=None, help="Local .eprj3 project directory (required for publish)")
    p_cprj.add_argument("--init-local-dir", default=None, help="Optional local workspace directory to scaffold with 5-table design-spec.md during create")
    p_cprj.add_argument("--open-gui", action="store_true", help="Open the created or published project in a visible EasyEDA Pro GUI window")
    p_cprj.add_argument("--no-rebuild-pours", action="store_true", help="Skip rebuilding copper pours before publish export")
    p_cprj.add_argument("--json", action="store_true")

    p_copn = sub.add_parser("client-open", help="Open a local .eprj3 project or workspace project in a new visible EasyEDA Pro GUI window safely")
    p_copn.add_argument("--path", default=None, help="Local .eprj3 project directory or file")
    p_copn.add_argument("--project-uuid", default=None, help="EasyEDA Pro workspace project UUID")
    p_copn.add_argument("--name", default=None, help="EasyEDA Pro workspace friendly project name (used when --path/--project-uuid omitted)")
    p_copn.add_argument("--team", default="Personal", help="Workspace team name or UUID (default: Personal)")
    p_copn.add_argument("--folder", default=None, help="Workspace folder name or UUID")
    p_copn.add_argument("--doc", choices=["pcb", "sch", "none"], default="pcb", help="Initial document tab to focus inside the opened window")
    p_copn.add_argument("--json", action="store_true")

    p_saud = sub.add_parser("sch-audit", help="[RECOMMENDED] Schematic canvas visual & structural auditor (>>- OPC vs NetPort, text collision, wire-through-text, Bento overflow, title-block keepout, symbol/port/flag collisions, G_SCH18 module-border piercing, G_SCH19 crossing & wrap-loop clutter, off-sheet #D60000 panel)")
    p_saud.add_argument("--path", required=True, help="Path to .eprj3 folder or .epro2 archive")
    p_saud.add_argument("--strict-opc", action="store_true", help="Fail if pentagon NetPorts are used instead of >>- Off-Page-Connectors")
    p_saud.add_argument("--require-panel", action="store_true", help="Fail if right-side off-sheet #D60000 PCB layout callout panel is missing")
    p_saud.add_argument("--strict-visual", action="store_true", help="Hard-fail on ANY text overlap, wire-through-text hit, or power/GND flag collision (required before schematic delivery)")
    p_saud.add_argument("--strict-craftsmanship", action="store_true", help="Escalate G_SCH18 (wire piercing dashed module border) and G_SCH19 (excessive non-junction crossings or >=3-layer component wrap-around loops) from warnings to hard errors")
    p_saud.add_argument("--json", action="store_true")

    p_spnl = sub.add_parser("sch-panel", help="Synthesize right-side off-sheet (x = sheet_w + 60) #000000 dashed + #D60000 bold-red PCB layout guidance panels")
    p_spnl.add_argument("--path", required=True, help="Path to .eprj3 folder or .epro2 archive")
    p_spnl.add_argument("--out", default=None, help="Optional output path (in-place if omitted)")
    p_spnl.add_argument("--json", action="store_true")

    p_sann = sub.add_parser("sch-annotate", help="Clone production project into an isolated A2/A1 4-color textbook annotated schematic branch (electrical_changes == 0) + Obsidian Markdown guide")
    p_sann.add_argument("--path", required=True, help="Source production .eprj3 folder or .epro2 archive")
    p_sann.add_argument("--out-dir", required=True, help="Isolated output directory/archive for the annotated teaching branch")
    p_sann.add_argument("--obsidian-dir", default=None, help="Optional output directory for companion numbered Obsidian hardware walkthrough .md chapters")
    p_sann.add_argument("--json", action="store_true")

    p_mcpi = sub.add_parser("mcp-install", help="Install/merge agent-eda-flow stdio MCP config into WorkBuddy, Cursor, Claude, Codex, or Antigravity")
    p_mcpi.add_argument("--client", choices=[*SUPPORTED_MCP_CLIENTS, "all"], default="workbuddy", help="Target Agent client (default: workbuddy)")
    p_mcpi.add_argument("--config-path", default=None, help="Optional explicit config file path override")
    p_mcpi.add_argument("--server-name", default="agent-eda-flow", help="MCP server key name")
    p_mcpi.add_argument("--dry-run", action="store_true", help="Preview config changes without writing to disk")
    p_mcpi.add_argument("--json", action="store_true")

    p_imcp = sub.add_parser(
        "init-mcp",
        help="30-second zero-friction MCP environment doctor & client configurator (claude/cursor/codex/antigravity/windsurf/all; default --dry-run, pass --apply to write with .bak backup)",
    )
    p_imcp.add_argument(
        "--client",
        choices=[*QUICKSTART_ACCEPTED_CLIENTS, "all"],
        default="all",
        help="Target MCP client (default: all)",
    )
    p_imcp.add_argument("--apply", action="store_true", help="Write merged MCP config to disk (automatically creates .bak backup if file exists)")
    p_imcp.add_argument("--dry-run", action="store_true", help="Preview copy-pasteable JSON/TOML without writing (default when --apply is omitted)")
    p_imcp.add_argument("--config-path", default=None, help="Optional explicit config file override (single client only)")
    p_imcp.add_argument("--server-name", default="agent-eda-flow", help="MCP server key name (default: agent-eda-flow)")
    p_imcp.add_argument("--executable", default=None, help="Optional portable executable override for MCP command")
    p_imcp.add_argument("--no-port-probe", action="store_true", help="Skip loopback TCP port checks for EasyEDA Pro")
    p_imcp.add_argument("--json", action="store_true", help="Output structured JSON")

    p_fc = sub.add_parser(
        "fab-cost",
        help="JLCPCB free-prototyping redline & SMT cost-saving auditor (.eprj3/.epro2/Gerber.zip/BOM.csv/CPL.csv + zero-CDN HTML report)",
    )
    p_fc.add_argument("input_path", nargs="?", default=None, help="Optional positional path to .eprj3/.epro2/Gerber.zip/BOM.csv/CPL.csv")
    p_fc.add_argument("--path", default=None, help="Path to .eprj3 folder, .epro2 archive, Gerber.zip, BOM.csv, or CPL.csv")
    p_fc.add_argument("--project", default=None, help="Explicit .eprj3/.epro2/.epcb2 project path")
    p_fc.add_argument("--gerber", default=None, help="Explicit Gerber ZIP or folder path")
    p_fc.add_argument("--bom", default=None, help="Explicit BOM CSV/TSV path")
    p_fc.add_argument("--cpl", default=None, help="Explicit CPL CSV/TSV path")
    p_fc.add_argument("--pcb-title", default=None, help="Optional PCB document title in multi-PCB archives")
    p_fc.add_argument("--thickness", type=float, default=1.6, help="Declared PCB thickness in mm (default: 1.6)")
    p_fc.add_argument("--mask", default="green", help="Solder mask color (default: green; supports matte_black/绿油/哑黑)")
    p_fc.add_argument("--material", default="FR-4", help="PCB substrate material (default: FR-4)")
    p_fc.add_argument("--finish", default=None, help="Surface finish override (HASL / ENIG; default auto by layer tier)")
    p_fc.add_argument("--copper-oz", type=float, default=1.0, help="Outer copper weight in oz (default: 1.0)")
    p_fc.add_argument("--qty", type=int, default=5, help="Prototype batch quantity for cost estimation (default: 5)")
    p_fc.add_argument("--extended-fee", type=float, default=DEFAULT_EXTENDED_FEE_CNY, help="SMT extended part feeder fee in CNY/SKU (default: 15.0)")
    p_fc.add_argument("--castellated", action="store_true", help="Explicitly declare castellated half-holes")
    p_fc.add_argument("--gold-fingers", action="store_true", help="Explicitly declare gold fingers / beveled edge")
    p_fc.add_argument("--blind-buried", action="store_true", help="Explicitly declare blind/buried vias")
    p_fc.add_argument("--html", default=None, help="Optional output path for zero-CDN Swiss Engineering HTML cost audit report")
    p_fc.add_argument("--json", action="store_true", help="Output structured JSON")

    p_plg = sub.add_parser(
        "plugin",
        help="[RECOMMENDED] Hot-pluggable optional capability bus (list/enable/disable/doctor/run/pipeline/scaffold — toggle sim, fab-cost, mcu-pinmux, eco-diff, sipi-thermal or drop-in .py modules without touching core)",
    )
    plg_sub = p_plg.add_subparsers(dest="plugin_action", required=True)

    plg_ls = plg_sub.add_parser("list", help="List built-in & drop-in hot-plug modules with effective enabled state")
    plg_ls.add_argument("--project", default=None, help="Optional project directory for project-local config & drop-in plugins")
    plg_ls.add_argument("--with-plugins", default=None, help="Comma-separated plugins to preview as enabled")
    plg_ls.add_argument("--without-plugins", default=None, help="Comma-separated plugins to preview as disabled")
    plg_ls.add_argument("--json", action="store_true")

    plg_en = plg_sub.add_parser("enable", help="Enable a hot-plug module in project or user config")
    plg_en.add_argument("name", help="Plugin name (e.g. sim, eco-diff, sipi-thermal)")
    plg_en.add_argument("--project", default=None, help="Project directory (defaults to CWD for --scope project)")
    plg_en.add_argument("--scope", choices=["project", "user"], default="project")
    plg_en.add_argument("--json", action="store_true")

    plg_dis = plg_sub.add_parser("disable", help="Disable a hot-plug module in project or user config")
    plg_dis.add_argument("name", help="Plugin name (e.g. sim, fab-cost)")
    plg_dis.add_argument("--project", default=None, help="Project directory (defaults to CWD for --scope project)")
    plg_dis.add_argument("--scope", choices=["project", "user"], default="project")
    plg_dis.add_argument("--json", action="store_true")

    plg_doc = plg_sub.add_parser("doctor", help="Check environment health, external solvers (ngspice), drop-in dirs & load errors")
    plg_doc.add_argument("--project", default=None, help="Optional project directory")
    plg_doc.add_argument("--json", action="store_true")

    plg_run = plg_sub.add_parser("run", help="Run a single hot-plug module on a project (.eprj3/.epro2/.enet)")
    plg_run.add_argument("name", help="Plugin name (e.g. sim, fab-cost, mcu-pinmux, eco-diff, sipi-thermal, or drop-in slug)")
    plg_run.add_argument("project_path", help="Path to .eprj3 folder, .epro2 archive, or .enet netlist")
    plg_run.add_argument("--stage", default="audit", help="Pipeline stage context (default: audit)")
    plg_run.add_argument("--param", action="append", default=[], help="Key=value parameter (repeatable, e.g. --param mode=auto --param html_out=sim.html)")
    plg_run.add_argument("--out-dir", default=None, help="Optional output directory for plugin artifacts")
    plg_run.add_argument("--no-force", action="store_true", help="Return UNMEASURED if the plugin is disabled instead of forcing execution")
    plg_run.add_argument("--json", action="store_true")

    plg_pipe = plg_sub.add_parser("pipeline", help="Run all effectively enabled hot-plug modules for a stage")
    plg_pipe.add_argument("project_path", help="Path to .eprj3 folder, .epro2 archive, or .enet netlist")
    plg_pipe.add_argument("--stage", default="audit", help="Target stage (schematic/pcb/signoff/audit/review; default: audit)")
    plg_pipe.add_argument("--with-plugins", default=None, help="Comma-separated plugins to force-enable for this run")
    plg_pipe.add_argument("--without-plugins", default=None, help="Comma-separated plugins to skip for this run")
    plg_pipe.add_argument("--param", action="append", default=[], help="Shared key=value parameter (repeatable)")
    plg_pipe.add_argument("--out-dir", default=None, help="Optional output directory for artifacts")
    plg_pipe.add_argument("--json", action="store_true")

    plg_scf = plg_sub.add_parser("scaffold", help="Generate a ready-to-run hot-pluggable drop-in plugin + pytest in one command")
    plg_scf.add_argument("name", help="New plugin slug (e.g. thermal-guard)")
    plg_scf.add_argument("--target-dir", default=".agent-eda/plugins", help="Destination directory (default: .agent-eda/plugins)")
    plg_scf.add_argument("--title", default=None, help="Optional human-readable title")
    plg_scf.add_argument("--category", default="custom", help="Category (simulation/manufacturing/firmware/review/physics/custom)")
    plg_scf.add_argument("--no-test", action="store_true", help="Do not generate companion pytest file")
    plg_scf.add_argument("--json", action="store_true")

    p_sim = sub.add_parser(
        "sim",
        help="[RECOMMENDED] Optional hot-pluggable circuit simulation & electrical audit (auto subcircuit discovery + real ngspice .op/.tran/.ac + zero-CDN SVG waveform HTML; PASS 0 / FAIL 1 / UNMEASURED 2)",
    )
    p_sim.add_argument("input_path", nargs="?", default=None, help="Optional positional path to .eprj3/.epro2/.enet")
    p_sim.add_argument("--path", default=None, help="Path to .eprj3 folder, .epro2 archive, or .enet netlist")
    p_sim.add_argument("--mode", choices=["auto", "spice", "analytical"], default="auto", help="Simulation mode (default: auto)")
    p_sim.add_argument("--focus-net", default=None, help="Optional net filter substring")
    p_sim.add_argument("--out-dir", default=None, help="Optional output directory for .cir decks & JSON")
    p_sim.add_argument("--html", default=None, help="Optional output path for zero-CDN SVG waveform HTML report")
    p_sim.add_argument("--ngspice-bin", default=None, help="Optional explicit path to ngspice_con / ngspice binary")
    p_sim.add_argument("--max-blocks", type=int, default=8, help="Max auto-discovered subcircuits to analyze (default: 8)")
    p_sim.add_argument("--doctor", action="store_true", help="Check ngspice availability and exit without running simulation")
    p_sim.add_argument("--json", action="store_true")

    p_rm = sub.add_parser("roadmap", help="Print progress-first 3-way entry map, canonical 6-phase path, rule mode, compact JSON contracts & module map")
    p_rm.add_argument("--path", "--project", dest="project_path", default=None, help="Optional existing .eprj3/.epro2 path to assess progress first and skip completed stages")
    p_rm.add_argument("--no-kb", action="store_true", help="Force project-only mode (simulate environment with no external knowledge base)")
    p_rm.add_argument("--json", action="store_true")

    p_shw = sub.add_parser("showcase", help="Generate offline-ready Swiss Technical Monograph GitHub Pages showcase site (4L interactive SVG PCB + iBOM + deliverables)")
    p_shw.add_argument("--path", required=True, help="Path to .eprj3 folder or .epro2 archive")
    p_shw.add_argument("--out-dir", default="docs", help="Output static showcase directory (default: docs)")
    p_shw.add_argument("--fab-dir", default=None, help="Optional directory containing Gerber.zip / BOM.csv / CPL.csv")
    p_shw.add_argument("--screenshots-dir", default=None, help="Optional directory containing client-exported pcb.png / schematic PNGs")
    p_shw.add_argument("--signoff-md", default=None, help="Optional path to SIGNOFF_SUMMARY.md")
    p_shw.add_argument("--handoff-dir", default=None, help="Optional directory containing generated board_pins.h")
    p_shw.add_argument("--evals-dir", default=None, help="Optional evals/ directory to populate cross-model benchmark ledger")
    p_shw.add_argument("--title", default=None, help="Display title override for the board dossier")
    p_shw.add_argument("--pcb-title", default=None, help="Optional specific PCB document title inside a multi-PCB archive")
    p_shw.add_argument("--gallery-json", default=None, help="Optional JSON file listing additional model-tagged autonomous boards")
    p_shw.add_argument("--repo-url", default="https://github.com/linxi27667/agent-eda-flow", help="GitHub repository URL")
    p_shw.add_argument("--video-url", default=None, help="Optional MP4 video path/URL to embed in the demo recording slot")
    p_shw.add_argument("--workspace-folder", default="Personal / Agent测试", help="Displayed EasyEDA Pro workspace folder label")
    p_shw.add_argument("--workspace-project-uuid", default=None, help="Optional EasyEDA Pro workspace project UUID")
    p_shw.add_argument("--json", action="store_true")

    sub.add_parser("mcp", help=f"Start zero-dependency stdio MCP server ({len(MCP_TOOLS)} tools)")

    p_st = sub.add_parser("studio", help="Start local AgentEDA-Flow Studio v4.0 web workbench & EasyEDA plugin bridge")
    p_st.add_argument("--host", default="127.0.0.1", help="Bind address (default loopback 127.0.0.1)")
    p_st.add_argument("--port", type=int, default=0, help="Port number (0 = auto free port)")
    p_st.add_argument("--project", default=None, help="Optional initial board project directory")
    p_st.add_argument("--workspace-root", default=None, help="Optional Studio workspace root directory")
    p_st.add_argument("--app", action="store_true", help="Open via Edge/Chrome frameless --app window")
    p_st.add_argument("--no-browser", action="store_true", help="Do not launch browser automatically")

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] in LEGACY_REMOVED_CLI_COMMANDS and not any(h in raw_argv[1:] for h in ("-h", "--help")):
        print(
            json.dumps(_legacy_auto_removed_payload(raw_argv[0]), ensure_ascii=False, indent=2),
            file=sys.stderr,
        )
        return 2

    args = parser.parse_args(raw_argv)

    if args.cmd in LEGACY_REMOVED_CLI_COMMANDS:
        print(
            json.dumps(_legacy_auto_removed_payload(args.cmd), ensure_ascii=False, indent=2),
            file=sys.stderr,
        )
        return 2

    if args.cmd in {"signal", "draw-sch", "sch-compose", "draw-pcb", "pcb-ruler"}:
        from .manual_design import draw_pcb, draw_schematic
        from .pcb_ruler import run_pcb_ruler
        from .sch_ruler import compose_schematic
        from .signal_trace import trace_signal

        try:
            if args.cmd == "signal":
                data = trace_signal(
                    args.path, net=args.net, pin=args.pin, hops=args.hops, limit=args.limit, views=args.views
                )
            elif args.cmd == "draw-sch":
                data = draw_schematic(
                    args.design, args.out, base=args.base, extend_base=args.extend_base, live=args.live
                )
            elif args.cmd == "sch-compose":
                data = compose_schematic(
                    args.spec,
                    emit_design=args.emit_design,
                    out=args.out,
                    base=args.base,
                    extend_base=args.extend_base,
                    live=args.live,
                )
            elif args.cmd == "pcb-ruler":
                spec_obj: dict[str, Any] = (
                    json.loads(args.spec.read_text(encoding="utf-8-sig")) if args.spec else {}
                )
                if not isinstance(spec_obj, dict):
                    raise ValueError("--spec JSON must be an object")
                if args.ref is not None:
                    spec_obj["ref"] = args.ref
                if args.layer is not None:
                    spec_obj["layer_id"] = args.layer
                if args.bbox is not None:
                    spec_obj["bbox_mil"] = list(args.bbox)
                if args.axis is not None:
                    spec_obj["axis"] = args.axis
                if args.width is not None:
                    if (args.mode or spec_obj.get("mode")) == "corridor":
                        spec_obj["track_width_mil"] = args.width
                    else:
                        spec_obj["width_mil"] = args.width
                if args.clearance is not None:
                    spec_obj["clearance_mil"] = args.clearance
                if args.quadrant_mode is not None:
                    spec_obj["quadrant_mode"] = args.quadrant_mode
                if args.angle is not None:
                    spec_obj["angle_deg"] = args.angle
                if args.via_od is not None:
                    spec_obj["via_od_mil"] = args.via_od
                if args.via_drill is not None:
                    spec_obj["via_drill_mil"] = args.via_drill
                if args.render_png is not None:
                    spec_obj["render_png"] = str(args.render_png)
                if args.nets is not None:
                    spec_obj["nets"] = [tok.strip() for tok in str(args.nets).split(",") if tok.strip()]
                eff_mode = args.mode or str(spec_obj.get("mode") or "")
                data = run_pcb_ruler(eff_mode, spec_obj, project_path=args.path)
                if args.out is not None:
                    args.out.parent.mkdir(parents=True, exist_ok=True)
                    args.out.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            else:
                data = draw_pcb(args.path, json.loads(args.patch.read_text(encoding="utf-8-sig")), args.out)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError) as error:
            print(json.dumps({"error": str(error)}, ensure_ascii=False), file=sys.stderr)
            return 2
        print(json.dumps(data, ensure_ascii=False, indent=2))
        if "canvas" in data and (not data["canvas"]["delivery_ready"] or any(data["erc"].values())):
            return 1
        return 0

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

    if args.cmd == "pcb-inspect":
        from .pcb_inspector import run_pcb_inspect_file

        rect_arg = tuple(args.rect_mm) if args.rect_mm else None
        ins_res = run_pcb_inspect_file(
            Path(args.path),
            view=args.view,
            net_filter=args.net,
            side_filter=args.side,
            rect_mm=rect_arg,
            include_split_preview=(not args.no_split_preview),
            pcb_title=args.pcb_title,
            svg_out=(Path(args.svg) if args.svg else None),
        )
        print(json.dumps(ins_res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "pcb-patch":
        from .pcb_writer import apply_pcb_patch_dict

        op = Path(args.out) if args.out else None
        p_dict = json.loads(Path(args.patch).read_text(encoding="utf-8-sig"))
        pp_res = apply_pcb_patch_dict(Path(args.path), p_dict, out_path=op)
        if args.verify_drc:
            drc_target = Path(pp_res["written_path"])
            if drc_target.is_file() and drc_target.parent.name.lower() == "pcb":
                drc_target = drc_target.parent.parent
            pp_res["eprj3_gates"] = run_full_eprj3_gates(drc_target)
        print(json.dumps(pp_res, ensure_ascii=False, indent=2))
        return 0 if (not args.verify_drc or pp_res.get("eprj3_gates", {}).get("passed", True)) else 1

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
        exit_code = 0 if report["passed"] else 1
        verdict = "PASS" if report["passed"] else "FAIL"
        if args.module_contracts:
            from .module_contracts import verify_module_contracts

            mc_res = verify_module_contracts(
                enet,
                Path(args.module_contracts),
                firmware_path=Path(args.firmware) if args.firmware else None,
                verify_spice=args.verify_spice,
            )
            report["module_contracts"] = mc_res
            if mc_res["exit_code"] == 1:
                report["passed"] = False
                exit_code = 1
                verdict = "FAIL"
            elif mc_res["exit_code"] == 2 and exit_code == 0:
                report["passed"] = False
                exit_code = 2
                verdict = "UNMEASURED"
        if args.power_tree_svg:
            from .power_graph import build_power_tree_report, render_power_tree_svg

            pt_rep = build_power_tree_report(enet)
            pt_out = Path(args.power_tree_svg)
            pt_out.parent.mkdir(parents=True, exist_ok=True)
            pt_out.write_text(render_power_tree_svg(pt_rep), encoding="utf-8")
            report["power_tree_svg"] = str(pt_out.resolve())
            report["power_tree_summary"] = pt_rep["summary"]
        report["verdict"] = verdict
        report["exit_code"] = exit_code
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return exit_code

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
        plan_path = Path(args.plan) if getattr(args, "plan", None) else None
        bp = load_board_plan(plan_path) if plan_path is not None else None
        sr_obj = json.loads(Path(args.stackup_roles).read_text(encoding="utf-8-sig")) if args.stackup_roles else None
        dp_obj = json.loads(Path(args.diff_pairs).read_text(encoding="utf-8-sig")) if args.diff_pairs else None
        tg_obj = json.loads(Path(args.timing_groups).read_text(encoding="utf-8-sig")) if args.timing_groups else None
        pcb_rep = audit_pcb_file(
            target,
            pcb_title=args.pcb_title,
            svg_out=svg_path,
            board_plan=bp,
            board_plan_path=plan_path,
            stackup_roles=sr_obj,
            diff_pairs=dp_obj,
            timing_groups=tg_obj,
            auto_detect_diff_pairs=bool(args.check_diff_coupling),
            strict_3d=bool(args.strict_3d),
        )
        if args.include_eprj3_drc and (target.is_dir() or target.suffix.lower() == ".eprj3"):
            edir = target if target.is_dir() else target.parent
            drc_options: list[str] | None = None
            if bp is not None and bp.fabrication is not None:
                min_track = getattr(bp.fabrication, "min_track_mil", None)
                min_clr = getattr(bp.fabrication, "copper_clearance_mil", None)
                if min_clr is None:
                    min_clr = getattr(bp.fabrication, "min_clearance_mil", None)
                edge_clr = getattr(bp.fabrication, "edge_clearance_mil", None)
                drc_opts: list[str] = ["--routed", "--strict"]
                if min_track is not None:
                    drc_opts.extend(["--min-track", str(min_track)])
                if min_clr is not None:
                    drc_opts.extend(["--clearance", str(min_clr)])
                if edge_clr is not None:
                    drc_opts.extend(["--edge", str(edge_clr)])
                if len(drc_opts) > 2:
                    drc_options = drc_opts
            eprj_gates = run_full_eprj3_gates(edir, drc_options=drc_options)
            if bp is not None and getattr(bp, "edge_overhang_allow", False) and target.exists():
                from .pcb_audit import calibrate_eprj3_drc_edge_overhang

                try:
                    pcb_for_cal = parse_pcb_from_docs(load_project_docs(target), pcb_title=args.pcb_title)
                    eprj_gates = calibrate_eprj3_drc_edge_overhang(
                        pcb_for_cal,
                        eprj_gates,
                        edge_overhang_allow=True,
                    )
                except Exception:
                    pass
            pcb_rep["eprj3_gates"] = eprj_gates
            if not eprj_gates["passed"]:
                pcb_rep["passed"] = False
        if getattr(args, "text", False) and not getattr(args, "json", False):
            from .pcb_audit import format_pcb_audit_text

            print(format_pcb_audit_text(pcb_rep))
        else:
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
        mc_p = Path(args.module_contracts) if args.module_contracts else None
        scope_items: list[str] = []
        for raw_s in args.declared_scope or []:
            scope_items.extend(tok.strip() for tok in str(raw_s).split(",") if tok.strip())
        dres = diff_projects(
            Path(args.old),
            Path(args.new),
            svg_out=svg_p,
            board_plan_path=bp_p,
            eco_md_out=eco_p,
            module_contracts_path=mc_p,
            declared_scope=scope_items or None,
        )
        print(json.dumps(dres, ensure_ascii=False, indent=2))
        zcp_ok = True if "zero_collateral_proof" not in dres else bool(dres["zero_collateral_proof"]["passed"])
        return 0 if (dres["risk_assessment"]["anchor_lock_violations"] == 0 and zcp_ok) else 1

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
        return rres["exit_code"]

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
        sres = run_spice_verification(
            enet,
            focus_net=args.focus_net,
            stim_net=args.stim_net,
            hops=args.hops,
            out_cir=ocir,
            run_ngspice=args.run_ngspice,
            verify_spec=Path(args.verify_spec) if args.verify_spec else None,
            ac_start_hz=args.f_start,
            ac_stop_hz=args.f_stop,
            ac_points_per_dec=args.points_per_dec,
            load_ohm=args.load_ohm,
            load_pf=args.load_pf,
            ngspice_bin=args.ngspice_bin,
            report_md=Path(args.report_md) if args.report_md else None,
            sweep_corners=args.sweep_corners,
        )
        if args.json or ocir is not None or args.verify_spec or args.report_md or not sres["ok"]:
            print(json.dumps({k: v for k, v in sres.items() if k != "deck_text" or ocir is None}, ensure_ascii=False, indent=2))
        else:
            print(sres["deck_text"])
        return sres["exit_code"]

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
        sr_so = json.loads(Path(args.stackup_roles).read_text(encoding="utf-8-sig")) if args.stackup_roles else None
        dp_so = json.loads(Path(args.diff_pairs).read_text(encoding="utf-8-sig")) if args.diff_pairs else None
        tg_so = json.loads(Path(args.timing_groups).read_text(encoding="utf-8-sig")) if args.timing_groups else None
        so_res = run_signoff_file(
            Path(args.path),
            pcb_title=args.pcb_title,
            svg_out=svg_p,
            rf_target_width_mil=args.rf_width,
            stackup_roles=sr_so,
            diff_pairs=dp_so,
            timing_groups=tg_so,
            strict_3d=bool(args.strict_3d),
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
            interior_pitch_mil=args.interior_pitch,
            interior_grid_style=args.grid_style,
            edge_inset_mil=args.edge_inset,
            via_diam_mil=args.via_od,
            hole_diam_mil=args.via_drill,
            clearance_mil=args.clearance,
            stitch_islands=(not args.no_stitch_islands),
        )
        print(json.dumps(gs_res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "tapeout-signoff":
        proj_p = Path(args.path)
        if (args.release_check or args.native_batch) and (args.export_golden_fab or args.benchmark_mutations):
            parser.error("A native batch check cannot be combined with fixture generation.")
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
            native_batch=args.native_batch, plane_plan_path=args.plane_plan,
            revision=args.revision, release_check=args.release_check,
            reference_gerber=Path(args.reference_gerber) if args.reference_gerber else None,
            bom_path=Path(args.bom) if args.bom else None,
            cpl_path=Path(args.cpl) if args.cpl else None,
            variant_name=args.variant,
            self_test_golden=args.self_test,
            require_full_fab=args.require_full_fab,
            lvs_only=args.lvs_only,
            strict_freshness=(not args.allow_stale),
            report_md_out=Path(args.report_md) if args.report_md else None,
            board_plan_path=Path(args.board_plan) if args.board_plan else None,
        )
        for w in (tp_res.get("provenance") or {}).get("warnings") or []:
            print(w, file=sys.stderr)
        if args.with_plugins or args.without_plugins:
            wp = [s.strip() for s in str(args.with_plugins).split(",") if s.strip()] if args.with_plugins else None
            wop = [s.strip() for s in str(args.without_plugins).split(",") if s.strip()] if args.without_plugins else None
            plg_pipe_res = get_plugin_registry(project_dir=proj_p).run_pipeline(
                proj_p,
                stage="signoff",
                with_plugins=wp,
                without_plugins=wop,
            )
            tp_res["plugins"] = plg_pipe_res
            if int(tp_res.get("exit_code", 0)) == 0 and int(plg_pipe_res.get("exit_code", 0)) != 0:
                tp_res["exit_code"] = int(plg_pipe_res["exit_code"])
        if args.compact:
            from .evidence import compact_report
            tp_res = compact_report(tp_res)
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

    if args.cmd == "plan-init":
        arch = compile_board_architecture(Path(args.path), stackup_code=args.stackup, pcb_title=args.pcb_title)
        if args.out_plan:
            out_p = Path(args.out_plan)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps(arch["starter_board_plan"], ensure_ascii=False, indent=2), encoding="utf-8")
            arch["written_board_plan"] = str(out_p)
        print(json.dumps(arch, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "clone-channels":
        op = Path(args.out) if args.out else None
        cl_res = clone_channel_array_file(
            Path(args.path),
            out_path=op,
            pcb_title=args.pcb_title,
            group_id=args.group_id,
            anchor_seed=args.anchor_seed,
            rows=args.rows,
            cols=args.cols,
            pitch_x_mil=args.pitch_x,
            pitch_y_mil=args.pitch_y,
            copy_copper=(not args.no_copy_copper),
        )
        print(json.dumps(cl_res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "workflow-check":
        wf_res = evaluate_workflow_gates(
            Path(args.path),
            pcb_title=args.pcb_title,
            spec_path=Path(args.spec) if args.spec else None,
            fab_dir=Path(args.fab_dir) if args.fab_dir else None,
        )
        if args.run_dir:
            wf_res["orchestration"] = inspect_orchestration_status(Path(args.run_dir))
        print(json.dumps(wf_res, ensure_ascii=False, indent=2))
        if (wf_res.get("design_quality") or {}).get("ok") is False:
            return 1
        if args.run_dir:
            ov = str((wf_res.get("orchestration") or {}).get("verdict") or "UNMEASURED").upper()
            if ov == "FAIL":
                return 1
            if ov == "UNMEASURED":
                return 2
        return 0

    if args.cmd == "quality-check":
        from .quality_gate import audit_design_quality, audit_project_quality, capture_footprint
        from .sch_builder import _normalize_spec_to_flat_parts_and_blocks

        if bool(args.path) == bool(args.design):
            p_quality.error("quality-check requires exactly one of --path or --design")
        if args.capture_footprint:
            if not args.path:
                p_quality.error("--capture-footprint requires --path")
            try:
                footprint = capture_footprint(Path(args.path), args.capture_footprint)
            except ValueError as exc:
                print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
                return 1
            print(json.dumps(footprint, ensure_ascii=False, indent=2))
            return 0
        if args.path:
            quality = audit_project_quality(Path(args.path), require=True)
        else:
            qspec = json.loads(Path(args.design).read_text(encoding="utf-8-sig"))
            _, qspec["blocks"], qspec["parts"] = _normalize_spec_to_flat_parts_and_blocks(qspec)
            quality = audit_design_quality(qspec)
        print(json.dumps(quality, ensure_ascii=False, indent=2))
        return 0 if quality and quality["ok"] else 1

    if args.cmd == "parts":
        if args.resolve:
            pt_res: Any = resolve_part_by_lcsc_or_id(args.resolve)
        elif args.batch:
            batch_queries = [q.strip() for q in str(args.batch).split(",") if q.strip()]
            pt_res = lcsc_search_parts_batch(
                batch_queries,
                live=args.live,
                package_filter=args.package,
                basic_only=args.basic_only,
                category=args.category,
                limit=args.limit,
            )
        else:
            pt_res = lcsc_search_parts(
                args.query,
                lcsc=args.lcsc,
                category=args.category,
                package_filter=args.package,
                basic_only=args.basic_only,
                live=args.live,
                limit=args.limit,
            )
        print(json.dumps(pt_res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "lcsc-pins":
        if args.batch:
            batch_codes = [c.strip() for c in str(args.batch).split(",") if c.strip()]
            lp_res = lcsc_get_pins_batch(batch_codes, live=args.live)
        elif args.identifier:
            lp_res = lcsc_get_pins(args.identifier, live=args.live)
        else:
            p_lpins.error("Provide <identifier> or --batch <C1,C2,...>")
        print(json.dumps(lp_res, ensure_ascii=False, indent=2))
        return 0 if lp_res.get("ok") else 1

    if args.cmd == "sch-build":
        spec_obj = json.loads(Path(args.spec).read_text(encoding="utf-8"))
        client_lib_mode: bool | str = False if getattr(args, "offline", False) else (True if args.use_client_lib else "auto")
        sb_res = build_schematic_from_spec(
            spec_obj,
            Path(args.out_dir),
            use_client_lib=client_lib_mode,
            auto_hydrate=(not args.no_auto_hydrate),
        )
        print(json.dumps(sb_res, ensure_ascii=False, indent=2))
        return 0 if sb_res.get("ok") else 1

    if args.cmd == "sch-patch":
        patch_obj = json.loads(Path(args.patch).read_text(encoding="utf-8"))
        sp_out = patch_schematic_project(
            Path(args.path),
            patch_obj,
            out_dir=Path(args.out_dir) if args.out_dir else None,
            use_client_lib=args.use_client_lib,
            eco_md_out=Path(args.eco_md) if args.eco_md else None,
            diff_svg_out=Path(args.diff_svg) if args.diff_svg else None,
        )
        print(json.dumps(sp_out, ensure_ascii=False, indent=2))
        return 0 if sp_out.get("ok") else 1

    if args.cmd == "pinmux-check":
        enet = _load_netlist_any(args.enet, args.project)
        pm_res = validate_mcu_and_board_pinmux(enet)
        print(json.dumps(pm_res, ensure_ascii=False, indent=2))
        return 0 if pm_res["passed"] else 1

    if args.cmd == "client-verify":
        if args.capture_batch:
            from .native_batch import capture_batch
            if not args.revision or args.no_sch_drc or args.no_rebuild_pours or args.doc!="both" or args.export_fab or args.screenshot_dir or args.netlist_out:
                parser.error("Batch capture requires --revision, both documents and a single new output directory.")
            try:
                batch = capture_batch(Path(args.path),args.capture_batch,args.revision,args.plane_plan)
            except (ValueError,OSError) as exc:
                batch = {"ok":False,"error":str(exc)}
            print(json.dumps(batch,ensure_ascii=False,indent=2))
            return 0 if batch["ok"] else 1
        cv_res = run_client_verification(
            Path(args.path),
            run_sch_drc=(not args.no_sch_drc),
            run_pcb_drc=args.pcb_drc,
            rebuild_pours=(not args.no_rebuild_pours),
            prune_rebuilt_islands=bool(args.prune_rebuilt_islands),
            export_netlist_path=Path(args.netlist_out) if args.netlist_out else None,
            export_fab_dir=Path(args.export_fab) if args.export_fab else None,
            screenshot_dir=Path(args.screenshot_dir) if args.screenshot_dir else None,
            screenshot_doc=args.doc,
            capture_3d=bool(args.capture_3d),
        )
        print(json.dumps(cv_res, ensure_ascii=False, indent=2))
        return 0 if cv_res.get("ok") else 1

    if args.cmd == "client-project":
        cp_res = client_project_ops(
            args.action,
            name=args.name,
            team=args.team,
            folder=args.folder,
            create_folder=bool(args.create_folder),
            description=args.description,
            project_path=Path(args.path) if args.path else None,
            init_local_dir=Path(args.init_local_dir) if args.init_local_dir else None,
            rebuild_pours=(not args.no_rebuild_pours),
            open_gui=bool(args.open_gui),
        )
        print(json.dumps(cp_res, ensure_ascii=False, indent=2))
        return 0 if cp_res.get("ok") else 1

    if args.cmd == "client-open":
        co_res = open_project_in_client(
            project_path=Path(args.path) if args.path else None,
            project_uuid=args.project_uuid,
            name=args.name,
            team=args.team,
            folder=args.folder,
            doc=args.doc,
        )
        print(json.dumps(co_res, ensure_ascii=False, indent=2))
        return 0 if co_res.get("ok") else 1

    if args.cmd == "sch-audit":
        sa_res = audit_schematic_canvas(
            Path(args.path),
            strict_opc=args.strict_opc,
            require_offsheet_panel=args.require_panel,
            strict_visual=args.strict_visual,
            strict_craftsmanship=args.strict_craftsmanship,
        )
        print(json.dumps(sa_res, ensure_ascii=False, indent=2))
        return 0 if sa_res["passed"] else 2

    if args.cmd == "sch-panel":
        op = Path(args.out) if args.out else None
        sp_res = synthesize_offsheet_layout_panels(Path(args.path), out_path=op)
        print(json.dumps(sp_res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "sch-annotate":
        obs_d = Path(args.obsidian_dir) if args.obsidian_dir else None
        an_res = annotate_schematic_project(Path(args.path), Path(args.out_dir), obsidian_dir=obs_d)
        print(json.dumps(an_res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "mcp-install":
        mi_res = install_mcp_config(
            args.client,
            config_path=Path(args.config_path) if args.config_path else None,
            server_name=args.server_name,
            dry_run=args.dry_run,
        )
        print(json.dumps(mi_res, ensure_ascii=False, indent=2))
        return 0 if mi_res.get("ok") else 1

    if args.cmd == "init-mcp":
        eff_apply = bool(args.apply) and not bool(args.dry_run)
        try:
            qs_res = init_mcp_quickstart(
                args.client,
                apply=eff_apply,
                server_name=args.server_name,
                config_path=Path(args.config_path) if args.config_path else None,
                executable_override=args.executable,
                probe_ports=(not bool(args.no_port_probe)),
            )
        except (OSError, ValueError) as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(qs_res, ensure_ascii=False, indent=2))
        else:
            print(format_mcp_quickstart_text(qs_res))
        return 0 if qs_res.get("ok") else 1

    if args.cmd == "fab-cost":
        eff_path = args.path or args.input_path
        try:
            fc_res = audit_fab_cost(
                path=Path(eff_path) if eff_path else None,
                project_path=Path(args.project) if args.project else None,
                gerber_path=Path(args.gerber) if args.gerber else None,
                bom_path=Path(args.bom) if args.bom else None,
                cpl_path=Path(args.cpl) if args.cpl else None,
                pcb_title=args.pcb_title,
                board_thickness_mm=args.thickness,
                solder_mask_color=args.mask,
                material=args.material,
                surface_finish=args.finish,
                copper_oz=args.copper_oz,
                qty=args.qty,
                extended_fee_cny=args.extended_fee,
                has_castellated=(True if args.castellated else None),
                has_gold_fingers=(True if args.gold_fingers else None),
                has_blind_buried=(True if args.blind_buried else None),
            )
            if args.html:
                html_out = Path(args.html)
                html_out.parent.mkdir(parents=True, exist_ok=True)
                html_out.write_text(render_fab_cost_html(fc_res), encoding="utf-8")
                fc_res["html_report"] = str(html_out.resolve())
        except (OSError, ValueError) as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(fc_res, ensure_ascii=False, indent=2))
        else:
            print(format_fab_cost_text(fc_res))
            if fc_res.get("html_report"):
                print(f"\nHTML Report : {fc_res['html_report']}")
        return 0

    if args.cmd == "plugin":
        def _parse_kv(items: list[str] | None) -> dict[str, Any]:
            parsed: dict[str, Any] = {}
            for raw in items or []:
                if "=" not in raw:
                    parsed[raw.strip()] = True
                    continue
                k, v = raw.split("=", 1)
                k = k.strip()
                vs = v.strip()
                low = vs.lower()
                if low == "true":
                    parsed[k] = True
                elif low == "false":
                    parsed[k] = False
                else:
                    try:
                        parsed[k] = int(vs) if vs.isdigit() or (vs.startswith("-") and vs[1:].isdigit()) else float(vs)
                    except ValueError:
                        parsed[k] = vs
            return parsed

        def _csv(raw: str | None) -> list[str] | None:
            if not raw:
                return None
            return [s.strip() for s in str(raw).split(",") if s.strip()]

        act = args.plugin_action
        if act == "list":
            pdir = Path(args.project) if args.project else Path.cwd()
            reg = get_plugin_registry(project_dir=pdir)
            rows = reg.list_plugins(
                project_dir=pdir,
                with_plugins=_csv(args.with_plugins),
                without_plugins=_csv(args.without_plugins),
            )
            print(json.dumps({"ok": True, "count": len(rows), "plugins": rows}, ensure_ascii=False, indent=2))
            return 0
        if act in {"enable", "disable"}:
            pdir = Path(args.project) if args.project else Path.cwd()
            reg = get_plugin_registry(project_dir=pdir)
            try:
                res_t = reg.set_enabled(args.name, act == "enable", project_dir=pdir, scope=args.scope)
            except (KeyError, ValueError) as exc:
                print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
                return 1
            print(json.dumps(res_t, ensure_ascii=False, indent=2))
            return 0
        if act == "doctor":
            pdir = Path(args.project) if args.project else Path.cwd()
            reg = get_plugin_registry(project_dir=pdir)
            doc_res = reg.doctor(project_dir=pdir)
            print(json.dumps(doc_res, ensure_ascii=False, indent=2))
            return 0
        if act == "run":
            ppath = Path(args.project_path)
            reg = get_plugin_registry(project_dir=ppath)
            r_obj = reg.run_plugin(
                args.name,
                ppath,
                params=_parse_kv(args.param),
                stage=args.stage,
                out_dir=Path(args.out_dir) if args.out_dir else None,
                force_enable=(not bool(args.no_force)),
                project_dir=ppath,
            )
            print(json.dumps(r_obj.to_dict(), ensure_ascii=False, indent=2))
            return int(r_obj.exit_code)
        if act == "pipeline":
            ppath = Path(args.project_path)
            reg = get_plugin_registry(project_dir=ppath)
            pipe_res = reg.run_pipeline(
                ppath,
                stage=args.stage,
                with_plugins=_csv(args.with_plugins),
                without_plugins=_csv(args.without_plugins),
                params=_parse_kv(args.param),
                out_dir=Path(args.out_dir) if args.out_dir else None,
            )
            print(json.dumps(pipe_res, ensure_ascii=False, indent=2))
            return int(pipe_res["exit_code"])
        if act == "scaffold":
            reg = get_plugin_registry(project_dir=Path.cwd())
            try:
                sc_res = reg.scaffold_plugin(
                    args.name,
                    Path(args.target_dir),
                    title=args.title,
                    category=args.category,
                    with_test=(not bool(args.no_test)),
                )
            except (ValueError, OSError) as exc:
                print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
                return 1
            print(json.dumps(sc_res, ensure_ascii=False, indent=2))
            return 0

    if args.cmd == "sim":
        if args.doctor:
            from .plugins.sim_suite import doctor_sim

            ds = doctor_sim(ngspice_bin=args.ngspice_bin)
            print(json.dumps(ds, ensure_ascii=False, indent=2))
            return 0 if ds.get("available") else 2
        eff_sim_path = args.path or args.input_path
        if not eff_sim_path:
            p_sim.error("sim requires <project_path> or --path <project_path> (or pass --doctor)")
        sim_p = Path(eff_sim_path)
        reg = get_plugin_registry(project_dir=sim_p)
        sim_params: dict[str, Any] = {
            "mode": args.mode,
            "focus_net": args.focus_net,
            "html_out": args.html,
            "ngspice_bin": args.ngspice_bin,
            "max_blocks": args.max_blocks,
        }
        sim_res = reg.run_plugin(
            "sim",
            sim_p,
            params=sim_params,
            stage="audit",
            out_dir=Path(args.out_dir) if args.out_dir else None,
            force_enable=True,
            project_dir=sim_p,
        )
        print(json.dumps(sim_res.to_dict(), ensure_ascii=False, indent=2))
        return int(sim_res.exit_code)

    if args.cmd == "roadmap":
        rm_res = build_agent_roadmap(
            has_knowledge_base=(False if args.no_kb else None),
            project_path=(Path(args.project_path) if args.project_path else None),
        )
        print(json.dumps(rm_res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "showcase":
        gallery_boards = (
            json.loads(Path(args.gallery_json).read_text(encoding="utf-8"))
            if args.gallery_json
            else None
        )
        sh_res = generate_showcase_site(
            Path(args.path),
            Path(args.out_dir),
            fab_dir=Path(args.fab_dir) if args.fab_dir else None,
            screenshots_dir=Path(args.screenshots_dir) if args.screenshots_dir else None,
            signoff_md=Path(args.signoff_md) if args.signoff_md else None,
            handoff_dir=Path(args.handoff_dir) if args.handoff_dir else None,
            evals_dir=Path(args.evals_dir) if args.evals_dir else None,
            title=args.title,
            pcb_title=args.pcb_title,
            repo_url=args.repo_url,
            video_url=args.video_url,
            workspace_folder=args.workspace_folder,
            workspace_project_uuid=args.workspace_project_uuid,
            gallery_boards=gallery_boards,
        )
        print(json.dumps(sh_res, ensure_ascii=False, indent=2))
        return 0 if sh_res.get("ok") else 1

    if args.cmd == "mcp":
        return run_mcp_stdio()

    if args.cmd == "studio":
        return run_studio_cli(
            host=args.host,
            port=args.port,
            project_dir=args.project,
            workspace_root=args.workspace_root,
            app_mode=args.app,
            no_browser=args.no_browser,
        )

    return 1


if __name__ == "__main__":
    sys.exit(main())
