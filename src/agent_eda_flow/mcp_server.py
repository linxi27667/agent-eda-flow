"""Zero-dependency stdio MCP Server for `agent-eda-flow` v0.8.0 (33 tools, `.eprj3`-first)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .audit import audit_enet_data
from .auto_layout import run_autonomous_layout
from .blocks import get_block, instantiate_block, list_blocks
from .bom_optimizer import export_jlcpcb_cart_csv, optimize_bom_from_enet
from .diff_engine import diff_projects
from .env_paths import detect_host_env, serialize_host_env
from .eprj3_bridge import (
    block_to_eprj3_fragment,
    get_vendor_eprj3_root,
    get_vendor_format_root,
    run_full_eprj3_gates,
)
from .eprj3_parser import extract_enet_from_project, load_project_docs, parse_pcb_from_docs
from .handoff import verify_firmware_pin_contract, write_handoff_files
from .ibom import export_ibom_html
from .lens import run_lens_file
from .lib_builder import build_custom_part_in_eprj3
from .pcb_audit import audit_pcb_file
from .pcb_placer import run_pcb_place_file, run_pcb_silk_file
from .pcb_router import run_pcb_pour_file, run_pcb_route_file
from .physics_solver import solve_schematic_physics
from .pin_swap import run_pin_swap_file
from .review_runner import run_one_shot_review
from .si_pi_engine import (
    audit_pcb_power_integrity,
    build_stackup_design_profile,
    calc_ipc2152_trace_current,
    solve_width_for_target_impedance,
)
from .signoff_engine import run_ground_stitch_file, run_signoff_file
from .spec_gate import init_task_workspace, validate_design_spec
from .specctra_dsn import export_pcb_to_dsn, import_ses_to_project
from .spice_gen import generate_spice_deck
from .tapeout_signoff import run_tapeout_mutation_benchmark, run_tapeout_signoff_file

TOOLS: list[dict[str, Any]] = [
    {
        "name": "eda_detect_env",
        "description": "Detect EasyEDA Pro Desktop CLI (lceda-pro/easyeda-pro), Freerouting/Fastroute, vendored eprj3 v2.2.11, and external workspace root.",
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
        "name": "eda_pcb_place",
        "description": "Auto-place PCB components via Satellite-Bound Simulated Annealing + 220VAC creepage moat + AN2867/SLVA477 keepouts + collision-free silkscreen.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "out_path": {"type": "string"},
                "seed": {"type": "integer"},
                "auto_resize_board": {"type": "boolean"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "eda_pcb_route",
        "description": "Auto-route PCB signals on outer layers via built-in 45-deg Steiner A* (+ 135-deg diff length tuning) or headless Freerouting + post-route Dog-Bone fanout & POURs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "out_path": {"type": "string"},
                "engine": {"type": "string", "enum": ["builtin", "freerouting"]},
                "stackup_code": {"type": "string"},
                "grid_mil": {"type": "number"},
                "with_fanout_and_pour": {"type": "boolean"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "eda_auto_layout",
        "description": "Place, route and audit a PCB. Supply board_plan_path with a clean .eprj3 seed and a new out_path for a source-backed layout and routed DRC report.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "out_path": {"type": "string"},
                "stackup_code": {"type": "string"},
                "engine": {"type": "string", "enum": ["builtin", "freerouting"]},
                "grid_mil": {"type": "number"},
                "seed": {"type": "integer"},
                "auto_resize_board": {"type": "boolean"},
                "board_plan_path": {"type": "string", "description": "Path to an agent-eda-flow/board-plan/v1 JSON file"},
                "native_verify": {"type": "boolean", "description": "Run the installed EasyEDA client headless on a copy and export Gerber after native DRC"},
                "svg_out": {"type": "string"},
                "ibom_out": {"type": "string"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "eda_pcb_pour_and_fanout",
        "description": "Synthesize post-route >=8mil-dam Dog-Bone vias, EP 2x2 thermal vias, Faraday stitch ring, and 4-layer positive POUR zones.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "out_path": {"type": "string"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "eda_pcb_silk_align",
        "description": "Offline courtyard-aware zero-overlap Designator silkscreen solver (0 pad/via overlap, upright 0-deg, mirrored Bottom).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "out_path": {"type": "string"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "eda_dsn_export",
        "description": "Export .eprj3 / .epro2 PCB to Specctra .dsn with 4-layer outer-only signal lock and JLCPCB-free 24.2/12.1 mil vias.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "dsn_out": {"type": "string"},
            },
            "required": ["project_path", "dsn_out"],
        },
    },
    {
        "name": "eda_ses_import",
        "description": "Import routed Specctra .ses session (from Freerouting or Fastroute) back into .eprj3 / .epro2.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "ses_path": {"type": "string"},
                "out_path": {"type": "string"},
            },
            "required": ["project_path", "ses_path"],
        },
    },
    {
        "name": "eda_audit_netlist",
        "description": "Run deterministic electrical, surge-derating, single-pin, stealth-short & BOM LCSC gates on .eprj3, .epro2, or .enet.",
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
        "name": "eda_solve_physics",
        "description": "Reverse-calculate regulator FB/ADJ Vout, ADC voltage dividers & resistor power, RC cutoffs, crystal CL, and Connector ESD coverage.",
        "inputSchema": {
            "type": "object",
            "properties": {"project_path": {"type": "string"}},
            "required": ["project_path"],
        },
    },
    {
        "name": "eda_bom_optimize",
        "description": "Analyze JLCPCB Basic vs Extended (¥20/part) SMT feeder setup fees, suggest 1:1 Basic Part C-code swaps, and optionally export LCSC shopping-cart CSV.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "live_stock": {"type": "boolean"},
                "cart_csv_out": {"type": "string"},
                "board_sets": {"type": "integer"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "eda_pcb_audit",
        "description": "10-gate 4-layer EMC, 220VAC creepage, JLCPCB free-via, return-via & SMT tombstone audit + Red-Circle SVG.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "pcb_title": {"type": "string"},
                "svg_out": {"type": "string"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "eda_export_ibom",
        "description": "Generate a zero-dependency standalone Interactive HTML BOM & oscilloscope net/pin probe workbench (ibom.html).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "out_html": {"type": "string"},
                "pcb_title": {"type": "string"},
            },
            "required": ["project_path", "out_html"],
        },
    },
    {
        "name": "eda_diff_revisions",
        "description": "Compare two .eprj3 or .epro2 hardware revisions (Red/Green visual PCB diff SVG + High-Risk ECO triage + board-plan anchor lock 0-drift proof).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "old_path": {"type": "string"},
                "new_path": {"type": "string"},
                "svg_out": {"type": "string"},
                "board_plan_path": {"type": "string"},
                "eco_md_out": {"type": "string"},
            },
            "required": ["old_path", "new_path"],
        },
    },
    {
        "name": "eda_build_custom_part",
        "description": "Validate a Datasheet JSON chip spec (Pin-1 & pad parity) and stage custom Symbol + Footprint into <eprj3_dir>/.tmp/library.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "eprj3_dir": {"type": "string"},
                "spec": {"type": "object"},
            },
            "required": ["eprj3_dir", "spec"],
        },
    },
    {
        "name": "eda_review_snapshot",
        "description": "Context-economic 1-shot full hardware review: runs Spec + Netlist + Physics/Voltage-Propagation + BOM + 10-Gate PCB + 6-Gate Sign-Off + emits SVGs, ibom.html & signoff_workbench.html.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "spec_path": {"type": "string"},
                "out_dir": {"type": "string"},
                "html_out": {"type": "string"},
                "pcb_title": {"type": "string"},
                "live_stock": {"type": "boolean"},
                "compact": {"type": "boolean"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "eda_calc_impedance",
        "description": "JLCPCB stackup electromagnetic field solver (50-ohm Microstrip/CPWG, 90-ohm USB diff, 100-ohm ETH/CAN diff) across 7628, 3313, 1080, and 2L stackups.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "stackup_code": {"type": "string"},
                "mode": {"type": "string", "enum": ["cpwg", "microstrip", "diff"]},
                "target_ohm": {"type": "number"},
                "gap_mil": {"type": "number"},
            },
        },
    },
    {
        "name": "eda_audit_power_integrity",
        "description": "IPC-2152 trace ampacity / temp-rise calculator and routed PCB power-rail IR-drop (dV) & neck-width auditor.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "width_mil": {"type": "number"},
                "length_mil": {"type": "number"},
                "current_a": {"type": "number"},
                "cu_oz": {"type": "number"},
                "delta_t_c": {"type": "number"},
            },
        },
    },
    {
        "name": "eda_export_spice",
        "description": "Generate a ready-to-run ngspice / LTspice .cir simulation deck directly from .eprj3, .epro2, or .enet (supports focus_net neighborhood slicing).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "focus_net": {"type": "string"},
                "stim_net": {"type": "string"},
                "hops": {"type": "integer"},
                "out_cir": {"type": "string"},
                "run_ngspice": {"type": "boolean"},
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
                "enet_path": {"type": "string"},
                "out_dir": {"type": "string"},
                "project": {"type": "string"},
            },
            "required": ["enet_path", "out_dir"],
        },
    },
    {
        "name": "eda_signoff_audit",
        "description": "Run fourth-order 5-gate RF stub / 3W crosstalk / paid microvia & solder-mask dam / 6-point silkscreen / 0-via floating pour sign-off and optionally render a 4-layer inspection SVG.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "pcb_title": {"type": "string"},
                "rf_target_width_mil": {"type": "number"},
                "svg_out": {"type": "string"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "eda_ground_stitch",
        "description": "Synthesize collision-free JLCPCB free-spec (24.2/12.1 mil) GND perimeter fence, pour anchor & high-speed companion return stitching vias.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "out_path": {"type": "string"},
                "gnd_net": {"type": "string"},
                "perimeter_pitch_mil": {"type": "number"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "eda_pin_swap",
        "description": "PinMux-safe MCU four-edge zero-crossing pin-swap optimizer (protects ADC/AF/Strapping & EXTI line mutex), renders Before/After SVG, and optionally syncs board_pins.h or .eprj3 copy.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "mcu_des": {"type": "string"},
                "svg_out": {"type": "string"},
                "handoff_dir": {"type": "string"},
                "apply_copy_dir": {"type": "string"},
                "project_name": {"type": "string"},
                "allow_rotation_search": {"type": "boolean"},
                "enforce_pinmux": {"type": "boolean"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "eda_tapeout_signoff",
        "description": "4-source physical tapeout sign-off: reconstructs physical copper islands from RS-274X Gerber & Excellon drills, checks duplicate drills, and cross-checks SCH/PCB/Variant/BOM/CPL (+ 24-mutant benchmark).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "gerber_path": {"type": "string"},
                "bom_path": {"type": "string"},
                "cpl_path": {"type": "string"},
                "variant_name": {"type": "string"},
                "self_test_golden": {"type": "boolean"},
                "benchmark_mutations": {"type": "boolean"},
                "require_full_fab": {"type": "boolean"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "eda_render_lens",
        "description": "Render a high-magnification PCB microscope contact-sheet SVG (active_ics / polarized / connectors) with auto Bottom mirroring, Pin-1 target, +3mil solder-mask halo, CPL vector arrow & 0.5mm grid.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "out_svg": {"type": "string"},
                "focus_group": {"type": "string", "enum": ["active_ics", "polarized", "connectors", "all"]},
                "refs": {"type": "array", "items": {"type": "string"}},
                "margin_mil": {"type": "number"},
            },
            "required": ["project_path", "out_svg"],
        },
    },
    {
        "name": "eda_verify_firmware_contract",
        "description": "Bidirectionally audit existing C/C++ firmware headers/sources or CubeMX .ioc against schematic .eprj3/.enet to catch pin drift, reserved-pin misuse, multi-MCU contention & I2C pull-up/strap mismatches.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "firmware_path": {"type": "string"},
                "mcu_des": {"type": "string"},
            },
            "required": ["project_path"],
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
        return serialize_host_env(detect_host_env(), get_vendor_eprj3_root(), get_vendor_format_root())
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
    if name == "eda_pcb_place":
        op = Path(args["out_path"]) if args.get("out_path") else None
        return run_pcb_place_file(
            Path(args["project_path"]),
            out_path=op,
            seed=int(args.get("seed", 42)),
            auto_resize_board=bool(args.get("auto_resize_board", False)),
        )
    if name == "eda_pcb_route":
        op = Path(args["out_path"]) if args.get("out_path") else None
        return run_pcb_route_file(
            Path(args["project_path"]),
            out_path=op,
            engine=str(args.get("engine", "builtin")),
            grid_mil=float(args.get("grid_mil", 15.0)),
            with_fanout_and_pour=bool(args.get("with_fanout_and_pour", True)),
            stackup_code=str(args.get("stackup_code", "JLC04161H-7628")),
        )
    if name == "eda_auto_layout":
        return run_autonomous_layout(
            Path(args["project_path"]),
            out_path=Path(args["out_path"]) if args.get("out_path") else None,
            stackup_code=args.get("stackup_code"),
            engine=str(args.get("engine", "builtin")),
            grid_mil=float(args.get("grid_mil", 15.0)),
            seed=int(args.get("seed", 42)),
            auto_resize_board=bool(args.get("auto_resize_board", True)),
            svg_out=Path(args["svg_out"]) if args.get("svg_out") else None,
            ibom_out=Path(args["ibom_out"]) if args.get("ibom_out") else None,
            board_plan_path=Path(args["board_plan_path"]) if args.get("board_plan_path") else None,
            native_verify=bool(args.get("native_verify", False)),
        )
    if name == "eda_pcb_pour_and_fanout":
        op = Path(args["out_path"]) if args.get("out_path") else None
        return run_pcb_pour_file(Path(args["project_path"]), out_path=op)
    if name == "eda_pcb_silk_align":
        op = Path(args["out_path"]) if args.get("out_path") else None
        return run_pcb_silk_file(Path(args["project_path"]), out_path=op)
    if name == "eda_dsn_export":
        docs = load_project_docs(Path(args["project_path"]))
        pcb = parse_pcb_from_docs(docs)
        return export_pcb_to_dsn(pcb, Path(args["dsn_out"]))
    if name == "eda_ses_import":
        op = Path(args["out_path"]) if args.get("out_path") else None
        return import_ses_to_project(Path(args["project_path"]), Path(args["ses_path"]), out_path=op)
    if name == "eda_audit_netlist":
        enet = _load_any_netlist(args["enet_path"])
        nl_res = audit_enet_data(enet)
        spec_res = validate_design_spec(Path(args["spec_path"])) if args.get("spec_path") else None
        passed = nl_res["passed"] and (spec_res["passed"] if spec_res else True)
        return {"passed": passed, "spec_gate": spec_res, "netlist_gate": nl_res}
    if name == "eda_solve_physics":
        return solve_schematic_physics(_load_any_netlist(args["project_path"]))
    if name == "eda_bom_optimize":
        bres = optimize_bom_from_enet(_load_any_netlist(args["project_path"]), live_stock=bool(args.get("live_stock", False)))
        if args.get("cart_csv_out"):
            bres["shopping_cart"] = export_jlcpcb_cart_csv(
                bres, Path(args["cart_csv_out"]), board_sets=int(args.get("board_sets", 5))
            )
        return bres
    if name == "eda_pcb_audit":
        svg_p = Path(args["svg_out"]) if args.get("svg_out") else None
        return audit_pcb_file(Path(args["project_path"]), pcb_title=args.get("pcb_title"), svg_out=svg_p)
    if name == "eda_export_ibom":
        return export_ibom_html(Path(args["project_path"]), Path(args["out_html"]), pcb_title=args.get("pcb_title"))
    if name == "eda_diff_revisions":
        svg_p = Path(args["svg_out"]) if args.get("svg_out") else None
        bp_p = Path(args["board_plan_path"]) if args.get("board_plan_path") else None
        eco_p = Path(args["eco_md_out"]) if args.get("eco_md_out") else None
        return diff_projects(
            Path(args["old_path"]),
            Path(args["new_path"]),
            svg_out=svg_p,
            board_plan_path=bp_p,
            eco_md_out=eco_p,
        )
    if name == "eda_build_custom_part":
        return build_custom_part_in_eprj3(args["spec"], Path(args["eprj3_dir"]))
    if name == "eda_review_snapshot":
        return run_one_shot_review(
            Path(args["project_path"]),
            spec_path=Path(args["spec_path"]) if args.get("spec_path") else None,
            out_dir=Path(args["out_dir"]) if args.get("out_dir") else None,
            html_out=Path(args["html_out"]) if args.get("html_out") else None,
            pcb_title=args.get("pcb_title"),
            live_stock=bool(args.get("live_stock", False)),
            compact=bool(args.get("compact", True)),
        )
    if name == "eda_calc_impedance":
        scode = str(args.get("stackup_code", "JLC04161H-7628"))
        if args.get("target_ohm") is not None:
            return solve_width_for_target_impedance(
                scode,
                mode=str(args.get("mode", "cpwg")),
                target_ohm=float(args["target_ohm"]),
                gap_or_space_mil=float(args.get("gap_mil", 10.0)),
            )
        return build_stackup_design_profile(scode)
    if name == "eda_audit_power_integrity":
        out_pi: dict[str, Any] = {}
        if args.get("width_mil") is not None:
            out_pi["trace_calc"] = calc_ipc2152_trace_current(
                float(args["width_mil"]),
                float(args.get("length_mil", 1000.0)),
                cu_oz=float(args.get("cu_oz", 1.0)),
                delta_t_c=float(args.get("delta_t_c", 20.0)),
                load_current_a=float(args.get("current_a", 2.0)),
            )
        if args.get("project_path"):
            docs = load_project_docs(Path(args["project_path"]))
            pcb = parse_pcb_from_docs(docs)
            out_pi["pcb_power_integrity"] = audit_pcb_power_integrity(pcb, cu_oz=float(args.get("cu_oz", 1.0)))
        return out_pi
    if name == "eda_export_spice":
        enet = _load_any_netlist(args["project_path"])
        return generate_spice_deck(
            enet,
            focus_net=args.get("focus_net"),
            stim_net=args.get("stim_net"),
            hops=int(args.get("hops", 2)),
            out_cir=Path(args["out_cir"]) if args.get("out_cir") else None,
            run_ngspice=bool(args.get("run_ngspice", False)),
        )
    if name == "eda_eprj3_gates":
        return run_full_eprj3_gates(Path(args["eprj3_dir"]))
    if name == "eda_export_handoff":
        src_p = args.get("enet_path") or args.get("project_path")
        if not src_p:
            raise ValueError("eda_export_handoff requires 'enet_path' or 'project_path'")
        enet = _load_any_netlist(src_p)
        proj_name = args.get("project") or args.get("project_name") or "board_ctrl"
        return write_handoff_files(enet, Path(args["out_dir"]), proj_name)
    if name == "eda_signoff_audit":
        svg_p = Path(args["svg_out"]) if args.get("svg_out") else None
        rf_w = float(args["rf_target_width_mil"]) if args.get("rf_target_width_mil") is not None else None
        return run_signoff_file(
            Path(args["project_path"]),
            pcb_title=args.get("pcb_title"),
            svg_out=svg_p,
            rf_target_width_mil=rf_w,
        )
    if name == "eda_ground_stitch":
        op = Path(args["out_path"]) if args.get("out_path") else None
        return run_ground_stitch_file(
            Path(args["project_path"]),
            out_path=op,
            gnd_net=str(args.get("gnd_net", "GND")),
            perimeter_pitch_mil=float(args.get("perimeter_pitch_mil", 350.0)),
        )
    if name == "eda_pin_swap":
        svg_p = Path(args["svg_out"]) if args.get("svg_out") else None
        ho_d = Path(args["handoff_dir"]) if args.get("handoff_dir") else None
        ap_d = Path(args["apply_copy_dir"]) if args.get("apply_copy_dir") else None
        return run_pin_swap_file(
            Path(args["project_path"]),
            mcu_des=args.get("mcu_des"),
            svg_out=svg_p,
            handoff_dir=ho_d,
            apply_copy_dir=ap_d,
            project_name=str(args.get("project_name", "pinswap_board")),
            allow_rotation_search=bool(args.get("allow_rotation_search", True)),
            enforce_pinmux=bool(args.get("enforce_pinmux", True)),
        )
    if name == "eda_tapeout_signoff":
        proj_p = Path(args["project_path"])
        if args.get("benchmark_mutations"):
            return run_tapeout_mutation_benchmark(proj_p)
        return run_tapeout_signoff_file(
            proj_p,
            gerber_path=Path(args["gerber_path"]) if args.get("gerber_path") else None,
            bom_path=Path(args["bom_path"]) if args.get("bom_path") else None,
            cpl_path=Path(args["cpl_path"]) if args.get("cpl_path") else None,
            variant_name=args.get("variant_name"),
            self_test_golden=bool(args.get("self_test_golden", False)),
            require_full_fab=bool(args.get("require_full_fab", False)),
        )
    if name == "eda_render_lens":
        out_p = args.get("out_svg") or args.get("svg_out")
        if not out_p:
            raise ValueError("eda_render_lens requires 'out_svg' (or 'svg_out')")
        return run_lens_file(
            Path(args["project_path"]),
            Path(out_p),
            focus_group=str(args.get("focus_group", "active_ics")),
            refs=list(args["refs"]) if args.get("refs") else None,
            margin_mil=float(args.get("margin_mil", 95.0)),
        )
    if name == "eda_verify_firmware_contract":
        enet = _load_any_netlist(args["project_path"])
        fw_p = Path(args["firmware_path"]) if args.get("firmware_path") else None
        return verify_firmware_pin_contract(enet, fw_p, mcu_des=args.get("mcu_des"))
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
        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()
    return 0
