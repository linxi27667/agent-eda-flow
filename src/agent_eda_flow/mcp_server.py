"""Zero-dependency stdio MCP Server for `agent-eda-flow` v1.8.0 (53 Agent-native tools, Native Zero-DRC Closed Loop, Workspace Publishing & Showcase Generator)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from . import __version__
from .audit import audit_enet_data
from .auto_layout import run_autonomous_layout
from .blocks import get_block, instantiate_block, list_blocks
from .board_plan import load_board_plan
from .bom_optimizer import export_jlcpcb_cart_csv, optimize_bom_from_enet
from .diff_engine import diff_projects
from .eda_client_bridge import (
    client_project_ops,
    lcsc_get_pins,
    lcsc_search_parts,
    open_project_in_client,
    run_client_verification,
)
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
from .mcp_installer import install_mcp_config
from .mcu_pinmux_validator import validate_mcu_and_board_pinmux
from .parts_catalog import resolve_part_by_lcsc_or_id
from .pcb_audit import audit_pcb_file
from .pcb_placer import (
    run_crystal_macro_file,
    run_keepout_gen_file,
    run_pcb_place_file,
    run_pcb_silk_file,
)
from .pcb_router import run_pcb_pour_file, run_pcb_route_file
from .physics_solver import solve_schematic_physics
from .pin_swap import run_pin_swap_file
from .review_runner import run_one_shot_review
from .sch_builder import build_schematic_from_spec, patch_schematic_project
from .sch_engine import (
    annotate_schematic_project,
    audit_schematic_canvas,
    synthesize_offsheet_layout_panels,
)
from .showcase import generate_showcase_site
from .si_pi_engine import (
    audit_pcb_power_integrity,
    build_stackup_design_profile,
    calc_ipc2152_trace_current,
    solve_width_for_target_impedance,
)
from .signoff_engine import run_ground_stitch_file, run_signoff_file
from .spec_gate import init_task_workspace, validate_design_spec
from .specctra_dsn import export_pcb_to_dsn, import_ses_to_project
from .spice_verify import run_spice_verification
from .tapeout_signoff import run_tapeout_mutation_benchmark, run_tapeout_signoff_file
from .workflow_compiler import (
    build_agent_roadmap,
    build_staged_coroute_plan,
    clone_channel_array_file,
    compile_board_architecture,
    evaluate_workflow_gates,
)

LEGACY_FROZEN_TOOL_NAMES: frozenset[str] = frozenset(
    {"eda_pcb_place", "eda_pcb_route", "eda_auto_layout"}
)


def _legacy_auto_allowed(args: dict[str, Any] | None = None) -> bool:
    if isinstance(args, dict) and bool(args.get("allow_legacy_auto")):
        return True
    return os.environ.get("AGENT_EDA_ALLOW_LEGACY_AUTO", "").strip().lower() in {"1", "true", "yes"}


def _legacy_auto_error(name: str) -> str:
    return (
        f"LEGACY_AUTO_FROZEN: '{name}' is frozen per docs/PLUGIN_AND_BASE_CHARTER.md "
        "(Iron Rule 1: automatic placement/routing solvers are frozen non-goals). "
        "Use the agent-authored tools instead: eda_signal -> eda_draw_sch / eda_draw_pcb. "
        "For historical compatibility runs only, pass allow_legacy_auto=True or set AGENT_EDA_ALLOW_LEGACY_AUTO=1."
    )


TOOLS: list[dict[str, Any]] = [
    {
        "name": "eda_signal",
        "description": "FIRST-CLASS AGENT-AUTHORED TOOL: Read a local signal across series passives and branches from electrical_topology.json, a bundle directory, or a single-board EasyEDA project (.eprj3/.epro2), with optional schematic SVG / PCB detail PNG views.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Electrical topology JSON, bundle directory, or single-board EasyEDA project"},
                "net": {"type": "string", "description": "Exact net name (mutually exclusive with pin)"},
                "pin": {"type": "string", "description": "Physical REF.PIN endpoint (mutually exclusive with net)"},
                "hops": {"type": "integer", "description": "Maximum passive crossings (0..8, default 3)"},
                "limit": {"type": "integer", "description": "Max terminals listed per net (1..512, default 32)"},
                "views": {"type": "string", "description": "Optional fresh external directory for schematic SVG / PCB detail PNG"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "eda_draw_sch",
        "description": "FIRST-CLASS AGENT-AUTHORED TOOL: Probe exact symbol pin tips (geometry=true) or emit a fresh schematic copy from explicit design.json coordinates (+Y up, 1 sheet unit = 10 mil) with Fail-Fast readback and strict canvas audit.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "design_path": {"type": "string", "description": "Path to explicit design.json (alternative to inline design object)"},
                "design": {"type": "object", "description": "Inline explicit design JSON object (parts, sch.place, sch.wires)"},
                "out_dir": {"type": "string", "description": "Fresh output directory (omit when geometry=true)"},
                "geometry": {"type": "boolean", "description": "When true, return local and world placed pin tips without building"},
                "base_path": {"type": "string", "description": "Optional earlier schematic to enforce exact BOM & pin-net invariance"},
                "extend_base_path": {"type": "string", "description": "Optional earlier schematic whose BOM & pin nets must stay unchanged while allowing new sheets/parts"},
                "live": {"type": "boolean", "description": "Explicit permission to access live SYS_LIB client for ic parts"},
            },
        },
    },
    {
        "name": "eda_draw_pcb",
        "description": "FIRST-CLASS AGENT-AUTHORED TOOL: Apply explicit PCB placements, silkscreen coordinates, tracks, vias, pours, keepout regions, cutouts, board outline, and net colors to a fresh project copy with Fail-Fast pre-validation and reopen readback proof.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string", "description": "Source single-PCB .eprj3 project directory"},
                "out_dir": {"type": "string", "description": "Fresh output directory outside project_path"},
                "actions": {"type": "object", "description": "Manual PCB actions dict (units, placements, tracks, vias, colors, pours, regions, cutouts, outline, remove_*_ids)"},
                "patch_path": {"type": "string", "description": "Alternative path to manual PCB actions JSON file"},
            },
            "required": ["project_path", "out_dir"],
        },
    },
    {
        "name": "eda_get_roadmap",
        "description": "FIRST CALL FOR ANY AGENT: Checks existing project progress (`project_path`, optional) to decide 3-way entry (greenfield vs from-existing-schematic vs resume-partial-PCB), returns the canonical 6-phase path, rule-source mode, compact JSON contracts (`sch_spec`, `eco_patch`, `board_plan`), and enforces the strict ban on EasyEDA native auto-layout/auto-routing.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "has_knowledge_base": {"type": "boolean"},
                "project_path": {"type": "string", "description": "Optional existing .eprj3/.epro2 path to check progress first and skip already-finished phases"},
            },
        },
    },
    {
        "name": "eda_detect_env",
        "description": "Detect EasyEDA Pro Desktop CLI (lceda-pro/easyeda-pro), vendored eprj3 v2.2.11, and external workspace root.",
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
        "name": "eda_pcb_pour_and_fanout",
        "description": "Synthesize post-route Dog-Bone vias (24/12 mil on 2-4L, 14/8 mil free vias on 6L+), EP thermal vias, stackup-aware full-field GND stitching vias, and multi-layer/multi-rail split POUR zones (supports split_power_plane, include_agnd_island, arbitrary N-vertex custom_pours, or direct surgical_patch JSON mutations).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "out_path": {"type": "string"},
                "plan_path": {"type": "string", "description": "Optional board-plan.json with custom pours/stitching/auto_split_power/outer_layer_gnd_pour"},
                "outer_layer_gnd_pour": {"type": "string", "enum": ["both", "top-only", "bottom-only", "none", "auto"]},
                "pour_l3_gnd": {"type": "boolean", "description": "Pour GND shield on L3 (Inner2) for 6L+ boards (default true)"},
                "interior_stitch_pitch_mil": {"type": "number", "description": "Interior GND stitching grid pitch in mil (default auto 180 6L+ / 260 4L; 0 disables)"},
                "include_stitch": {"type": "boolean"},
                "fineness": {"type": "integer", "description": "EasyEDA Pro POUR fineness (default 3, avoids copper slivers)"},
                "split_power_plane": {"type": "boolean", "description": "Partition inner power plane (L4 on 6L+, L3 on 4L) into multi-rail chamfered copper islands using EasyEDA Pro V4 POUR.order priority"},
                "include_agnd_island": {"type": "boolean", "description": "Carve an isolated AGND copper island on inner ground plane"},
                "custom_pours": {"type": "array", "items": {"type": "object"}, "description": "Explicit Agent-authored POUR specs with arbitrary N-vertex polygon_mm/polygon_mil/rect_mm, net, layer_id, order, fineness"},
                "surgical_patch": {"type": "object", "description": "Direct surgical PCB JSON patch (move components, add/remove tracks/vias/pours/keepouts, set outline) applied verbatim without overwriting untouched copper"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "eda_pcb_silk_align",
        "description": "Dual-mode aesthetic Designator silkscreen solver with high-density policies ('all', 'dense-clean' for 0-collision 3D cleanliness, 'ic-only').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "out_path": {"type": "string"},
                "style": {"type": "string", "enum": ["on-body-tight", "smt-outside"]},
                "policy": {"type": "string", "enum": ["all", "dense-clean", "ic-only"], "description": "High-density silkscreen policy (default 'all'; use 'dense-clean' on dense 0402 boards for 0 silk collisions)"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "eda_dsn_export",
        "description": "Export .eprj3 / .epro2 PCB to Specctra .dsn supporting 2L/4L/6L/8L+ stackups, rounded/custom outlines, and JLCPCB-free vias.",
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
        "description": "Import Specctra .ses interchange file back into .eprj3 / .epro2 (read/import interchange utility only).",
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
        "description": "Run deterministic electrical, surge-derating, single-pin, stealth-short, BOM LCSC gates, and optional W6 module contracts on .eprj3, .epro2, or .enet.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "enet_path": {"type": "string"},
                "spec_path": {"type": "string"},
                "allow_single_pin_nets": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional boundary single-pin nets to allow in netlist audit",
                },
                "module_contracts": {"type": "string", "description": "Optional path to agent-eda-flow/module-contract/v1 JSON"},
                "firmware_path": {"type": "string", "description": "Optional firmware header/dir for digital-interface contract verification"},
                "verify_spice": {"type": "boolean", "description": "Execute embedded W4 SPICE specs inside analog contracts"},
                "power_tree_svg": {"type": "string", "description": "Optional output path for topology-derived DC power-tree & burn-board SVG"},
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
                "pcb_title": {"type": "string", "description": "Optional PCB document title (e.g. 'PCB1'); omit to auto-select the active PCB document"},
                "svg_out": {"type": "string"},
                "board_plan_path": {"type": "string", "description": "Optional board-plan.json path to audit declared diff-pair coupling (P18)"},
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
                "module_contracts": {"type": "string", "description": "Optional path to agent-eda-flow/module-contract/v1 JSON for change-impact analysis"},
                "declared_scope": {"type": "array", "items": {"type": "string"}, "description": "Expected changed component/wildcard/net scope for zero-collateral ECO proof"},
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
        "description": "Generate a validated ngspice / LTspice .cir deck from .eprj3, .epro2, or .enet, and optionally execute controlled ngspice simulation with numeric DC/AC spec assertions, load comparison, and tolerance corner sweeps (W4). Deck generation alone never proves performance; missing simulator or unverified metrics exit 2.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "focus_net": {"type": "string"},
                "stim_net": {"type": "string"},
                "hops": {"type": "integer"},
                "out_cir": {"type": "string"},
                "run_ngspice": {"type": "boolean"},
                "verify_spec": {"type": "string", "description": "Optional path to agent-eda-flow/spice-spec/v1 JSON"},
                "f_start_hz": {"type": "number"},
                "f_stop_hz": {"type": "number"},
                "points_per_dec": {"type": "integer"},
                "load_ohm": {"type": "number"},
                "load_pf": {"type": "number"},
                "sweep_corners": {"type": "boolean"},
                "ngspice_bin": {"type": "string"},
                "report_md_out": {"type": "string"},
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
        "description": "Synthesize collision-free stackup-aware (14/8 mil 6L+, 24.2/12.1 mil 2-4L) GND perimeter fence, full-field interior stitching matrix, high-speed companion return vias, and rebuilt-island/open-pocket stitching vias to eliminate floating copper islands.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "out_path": {"type": "string"},
                "gnd_net": {"type": "string"},
                "perimeter_pitch_mil": {"type": "number"},
                "interior_pitch_mil": {"type": "number", "description": "Interior GND stitching matrix pitch in mil (default auto 180 6L+ / 260 4L; 0 disables)"},
                "interior_grid_style": {"type": "string", "enum": ["ortho", "staggered"]},
                "via_diam_mil": {"type": "number", "description": "Override via outer diameter in mil (auto 14.0 6L+ / 24.2 2-4L)"},
                "hole_diam_mil": {"type": "number", "description": "Override via drill diameter in mil (auto 8.0 6L+ / 12.1 2-4L)"},
                "clearance_mil": {"type": "number", "description": "Override copper clearance in mil (auto 8.5 6L+ / 14.0 2-4L)"},
                "edge_inset_mil": {"type": "number"},
                "stitch_islands": {"type": "boolean", "description": "Enable Pass 5 rebuilt-island & open-pocket stitching (default true)"},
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
        "description": "Scoped design/fabrication checks. PASS 0, FAIL 1, UNMEASURED 2. Unsupported artwork cannot pass. Self-tests and offline results never authorize release. report_md_out also saves JSON.",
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
                "lvs_only": {"type": "boolean", "description": "Skip full-stack eprj3 ERC/LINT/DRC and PCB 10-gate checks; run 4-source LVS only"},
                "strict_freshness": {"type": "boolean", "description": "Fail sign-off when artifact generator version is stale or spec_sha256 drifted (default: true)"},
                "compact": {"type": "boolean", "description": "Summarize when report_md_out stores full JSON (default true)."},
                "report_md_out": {"type": "string", "description": "Optional signoff card, JSON and local copper SVG details"},
                "native_batch": {"type":"string","description":"Path to native batch.json for byte verification"},
                "revision": {"type":"string"},
                "plane_plan": {"type":"string"},
                "release_check": {"type":"boolean","default":False},
                "reference_gerber": {"type":"string", "description":"Independent ZIP/directory for visual comparison only, requires report_md_out"},
                "board_plan_path": {"type": "string", "description": "Optional board-plan.json path to apply explicit fabrication DRC rules"},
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
                "focus_group": {"type": "string", "enum": ["active_ics", "polarized", "connectors", "crystals", "all"]},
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
    {
        "name": "eda_plan_init",
        "description": "Auto-discover functional macro zones, isomorphic N-channel arrays, 2D floorplan & starter board-plan.json — OR pass inspect_view ('summary'|'power'|'timing'|'aesthetics'|'nets'|'components'|'islands'|'region') for spatial X-ray PCB inspection, diff-pair/bus timing X-ray, routing aesthetics craftsmanship audit, and multi-rail split-power planning.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "stackup_code": {"type": "string"},
                "out_plan_path": {"type": "string"},
                "inspect_view": {"type": "string", "enum": ["summary", "power", "timing", "aesthetics", "congestion", "nets", "components", "islands", "region"], "description": "When set, runs spatial X-ray PCB inspection instead of starter plan generation"},
                "svg_out": {"type": "string", "description": "Optional SVG output path for inspect_view='congestion'"},
                "inspect_net": {"type": "string", "description": "Net substring filter for inspect_view='nets'"},
                "inspect_side": {"type": "string", "enum": ["top", "bottom"], "description": "Side filter for inspect_view='components'"},
                "inspect_rect_mm": {"type": "array", "items": {"type": "number"}, "description": "[x1, y1, x2, y2] mm query box for inspect_view='region'"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "eda_clone_channels",
        "description": "Stamp Master Channel 0's human/expert micro-placement — and optionally its hand-routed artisan copper tracks & vias! — onto 1xN, Nx1, or RxC (2x3) isomorphic channel arrays with automatic net remapping.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "out_path": {"type": "string"},
                "group_id": {"type": "string"},
                "anchor_seed": {"type": "string"},
                "rows": {"type": "integer"},
                "cols": {"type": "integer"},
                "pitch_x_mil": {"type": "number"},
                "pitch_y_mil": {"type": "number"},
                "copy_copper": {"type": "boolean"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "eda_crystal_macro",
        "description": "Snap passive crystal clusters {C_L1, C_L2, X} to the ST AN2867 Inline Back-to-Back Pi-Sandwich geometry (IC -> inward-signal/outward-GND C_L1/C_L2 -> X), sync full-cluster 3-layer keepouts (preserving solid L2_GND), and route 10 mil 45-deg zero-stub inline L1 tracks.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "out_path": {"type": "string"},
                "pcb_title": {"type": "string"},
                "xtal_refs": {"type": "array", "items": {"type": "string"}},
                "route_tracks": {"type": "boolean"},
                "width_mil": {"type": "number"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "eda_keepout_gen",
        "description": "Synthesize multi-layer ST AN2867 crystal keepouts, TI SLVA477 inductor belly keepouts, RJ45/220VAC barriers + milled slots, plus optional custom/RF-antenna all-layer keepouts from board-plan.json or custom_keepouts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "out_path": {"type": "string"},
                "include_slots": {"type": "boolean"},
                "plan_path": {"type": "string", "description": "Optional board-plan.json with custom keepouts"},
                "custom_keepouts": {"type": "array", "items": {"type": "object"}, "description": "Optional list of custom keepout objects ({name, layers: 'all'|[...], prohibit, rect_mm|polygon_mm})"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "eda_route_plan",
        "description": "Partition all PCB nets into 6 human-AI co-routing waves (50-ohm RF -> Diff/Clk -> 220V/24V Trunks -> Cloned Channel Arrays -> Bus Rivers -> Planes/Dogbones) with stackup-derived impedance widths.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "stackup_code": {"type": "string"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "eda_workflow_check",
        "description": "Full-stack dumb-model-proof state-machine gatekeeper (S0_SPEC .. S8_TAPEOUT): audits live schematic & PCB readiness, blocks out-of-order jumps, and returns the exact next deterministic command.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "spec_path": {"type": "string"},
                "fab_dir": {"type": "string"},
                "run_dir": {"type": "string", "description": "Optional R5 out-of-tree orchestration run directory to inspect scope, next_step, blockers, and resume_point."},
                "quality_gate": {"type": "boolean", "description": "Audit the datasheet, schematic, PCB and silk gate; includes legacy inspection."},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "eda_parts_search",
        "description": "Search curated EasyEDA Pro SYS_LIB (32-char UUID) & JLCPCB Basic-first standard components (optionally querying live EasyEDA Pro Desktop SYS_LIB via live=true).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "lcsc": {"type": "string"},
                "category": {"type": "string"},
                "basic_only": {"type": "boolean"},
                "live": {"type": "boolean"},
                "resolve": {"type": "string"},
            },
        },
    },
    {
        "name": "eda_lcsc_pins",
        "description": "Return authoritative physical datasheet / EasyEDA Pro SYS_LIB pin numbers and pin names for an IC, connector, or LCSC C-code (never guesses sequential pins).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "identifier": {"type": "string", "description": "LCSC C-code (e.g. 'C404010') or MPN (e.g. 'STM32H750VBT6')"},
                "live": {"type": "boolean", "description": "Force live query against EasyEDA Pro Desktop Client SYS_LIB"},
            },
            "required": ["identifier"],
        },
    },
    {
        "name": "eda_sch_build",
        "description": "Build a schema-valid multi-sheet .eprj3 schematic + right-side #D60000 PCB panels from an Agent-authored spec. Recommended: preset='carbon-a4' (compact A4-first 1170x825, crisp #000000 SHORT_DASH dashed module frames w/ clean 10-mil inter-block gutter; 'a4-solid' / frame.zoneStroke='SOLID' also supported, 11+ Left->Right datasheet topologies, zero vertical poles/floating sticks). Supports per-block keep_intact/layout ([x,y,rot]), auto_decompose=false, A4/A3/A2/A1/A4-A3 paper, 0402/0603 JLCPCB Basic auto-binding, 100% live SYS_LIB symbols & immediate canvas/PinMux/physics verification.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "spec": {"type": "object", "description": "Agent-authored structured circuit spec (board_name, preset='carbon-a4', passive_package='0402'|'0603', auto_decompose, board, sheets, blocks[title,sheet,parts,keep_intact,layout], block_instances, parts)"},
                "spec_path": {"type": "string", "description": "Alternative path to spec JSON file"},
                "out_dir": {"type": "string"},
                "use_client_lib": {"type": ["boolean", "string"], "description": "Place authentic EasyEDA Pro SYS_LIB symbols, official PCB footprints & 3D models via desktop client ('auto' default: uses live SYS_LIB automatically when EasyEDA Pro client is running; pass false for offline CI builds)"},
                "auto_hydrate": {"type": "boolean", "description": "Auto-hydrate out-of-catalog LCSC C-codes from live EasyEDA Pro SYS_LIB (default true)"},
            },
            "required": ["out_dir"],
        },
    },
    {
        "name": "eda_sch_patch",
        "description": "Apply an Agent-authored incremental ECO patch (rewire_pins, update_parts, add_parts, remove_parts, add_block_instances, rename_nets) to an existing .eprj3 project while preserving 0.0 mil PCB placement drift on untouched parts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "patch": {
                    "type": "object",
                    "description": "ECO patch object, e.g. {\"rewire_pins\": {\"U1\": {\"9\": \"NC\", \"71\": \"MCU_USB_DP\"}}, \"rename_nets\": {\"OLD\": \"NEW\"}, \"update_parts\": {\"R1\": {\"value\": \"10k\"}}, \"remove_parts\": [\"R9\"], \"add_parts\": []}",
                },
                "patch_path": {"type": "string"},
                "out_dir": {"type": "string", "description": "Optional output directory; omit to patch project_path in-place without spawning extra directories"},
                "eco_md_out": {"type": "string"},
                "diff_svg_out": {"type": "string"},
                "use_client_lib": {"type": "boolean"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "eda_pinmux_check",
        "description": "Validate MCU hardware peripheral capabilities (ETH/QSPI/USB/CAN-FD), package pin existence, datasheet AF/PinMux legality, VCAP core-LDO wiring, ESP32-S3 PSRAM pins, and multi-channel independent control nets (returns legal_candidates for Agent self-healing).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "eda_client_verify",
        "description": "Run real EasyEDA Pro Desktop Client (V4.1.94+) verification (doctor, native sch-drc, native pcb-drc with copper-pour rebuild, real Gerber/BOM/CPL fab export, client netlist export, and high-res schematic/PCB PNG screenshots for multimodal Agent visual inspection).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "run_sch_drc": {"type": "boolean"},
                "run_pcb_drc": {"type": "boolean"},
                "rebuild_pours": {"type": "boolean"},
                "netlist_out": {"type": "string"},
                "capture_batch":{"type":"string","description":"New directory for a complete native export from a disposable board copy"},
                "revision":{"type":"string"},
                "plane_plan":{"type":"string"},
                "export_fab_dir": {"type": "string"},
                "screenshot_dir": {"type": "string"},
                "screenshot_doc": {"type": "string", "enum": ["sch", "pcb", "both"]},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "eda_client_project",
        "description": "List, create, or publish projects inside EasyEDA Pro Desktop Client workspaces & folders (e.g. Personal -> Agent测试) safely without disturbing user windows.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "create", "publish"]},
                "name": {"type": "string"},
                "team": {"type": "string"},
                "folder": {"type": "string"},
                "create_folder": {"type": "boolean"},
                "description": {"type": "string"},
                "path": {"type": "string"},
                "init_local_dir": {"type": "string"},
                "rebuild_pours": {"type": "boolean"},
                "open_gui": {"type": "boolean"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "eda_client_open",
        "description": "Open a local .eprj3 folder or EasyEDA Pro workspace project in a new visible GUI window safely without touching existing user windows.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "project_uuid": {"type": "string"},
                "name": {"type": "string"},
                "team": {"type": "string"},
                "folder": {"type": "string"},
                "doc": {"type": "string", "enum": ["pcb", "sch", "none"]},
            },
        },
    },
    {
        "name": "eda_sch_audit",
        "description": "9-gate schematic canvas visual & structural auditor on .eprj3 / .epro2 (>>- OPC vs NetPort, text collision, wire-through-label, LEFT_TOP drift, Bento overflow, symbol/port/flag collisions, delivery_ready gate, off-sheet #D60000 panel).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "strict_opc": {"type": "boolean"},
                "require_offsheet_panel": {"type": "boolean"},
                "strict_visual": {"type": "boolean"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "eda_sch_panel",
        "description": "Synthesize idempotent right-side off-sheet (x = sheet_w + 60) #000000 SHORT_DASH + #D60000 bold-red PCB layout callout panels bound to each sheet's actual designators.",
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
        "name": "eda_sch_annotate",
        "description": "Clone a production schematic into an isolated A2/A1 4-color textbook annotated schematic branch (electrical_changes == 0, bottom-left origin expansion, zero-collision equal-height cards, A/B 100nF split) and optional Obsidian Markdown chapters.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "out_dir": {"type": "string"},
                "obsidian_dir": {"type": "string"},
            },
            "required": ["project_path", "out_dir"],
        },
    },
    {
        "name": "eda_mcp_install",
        "description": "Safely install or merge the agent-eda-flow stdio MCP server config into WorkBuddy, Cursor, Claude, Codex, or Antigravity without clobbering existing MCP servers.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "client": {"type": "string", "enum": ["workbuddy", "cursor", "claude", "codex", "antigravity", "all"]},
                "config_path": {"type": "string"},
                "server_name": {"type": "string"},
                "dry_run": {"type": "boolean"},
            },
            "required": ["client"],
        },
    },
    {
        "name": "eda_generate_showcase",
        "description": "Generate an offline-ready Swiss Hardware Technical Monograph GitHub Pages site (docs/index.html + interactive 4L SVG PCB + iBOM + C11 handoff + Gerber/BOM/CPL deliverables) for an .eprj3 project.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "out_dir": {"type": "string"},
                "fab_dir": {"type": "string"},
                "screenshots_dir": {"type": "string"},
                "signoff_md": {"type": "string"},
                "handoff_dir": {"type": "string"},
                "evals_dir": {"type": "string"},
                "title": {"type": "string"},
                "video_url": {"type": "string"},
                "workspace_folder": {"type": "string"},
                "workspace_project_uuid": {"type": "string"},
            },
            "required": ["project_path", "out_dir"],
        },
    },
]

LEGACY_FROZEN_TOOLS: list[dict[str, Any]] = [
    {
        "name": "eda_pcb_place",
        "description": "[LEGACY-FROZEN] Historical PCB auto-placer frozen per docs/PLUGIN_AND_BASE_CHARTER.md. Hidden from default MCP tools; blocked unless allow_legacy_auto=true or AGENT_EDA_ALLOW_LEGACY_AUTO=1. Use eda_signal + eda_draw_pcb instead.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "out_path": {"type": "string"},
                "board_plan_path": {"type": "string"},
                "auto_plan": {"type": "boolean"},
                "seed": {"type": "integer"},
                "auto_resize_board": {"type": "boolean"},
                "corner_radius_mil": {"type": "number"},
                "compact": {"type": "boolean"},
                "dual_side": {"type": "boolean"},
                "single_side": {"type": "boolean"},
                "decongest": {"type": "boolean"},
                "allow_nudge_anchors": {"type": "boolean"},
                "allow_legacy_auto": {"type": "boolean", "description": "Explicit opt-in required to invoke this [LEGACY-FROZEN] tool"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "eda_pcb_route",
        "description": "[LEGACY-FROZEN] Historical multi-layer auto-router frozen per docs/PLUGIN_AND_BASE_CHARTER.md. Hidden from default MCP tools; blocked unless allow_legacy_auto=true or AGENT_EDA_ALLOW_LEGACY_AUTO=1. Use eda_signal + eda_draw_pcb instead.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "out_path": {"type": "string"},
                "engine": {"type": "string", "enum": ["builtin"]},
                "stackup_code": {"type": "string"},
                "board_plan_path": {"type": "string"},
                "grid_mil": {"type": "number"},
                "with_fanout_and_pour": {"type": "boolean"},
                "rescue_seconds": {"type": "number"},
                "max_passes": {"type": "integer"},
                "timeout_s": {"type": "integer"},
                "allow_legacy_auto": {"type": "boolean", "description": "Explicit opt-in required to invoke this [LEGACY-FROZEN] tool"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "eda_auto_layout",
        "description": "[LEGACY-FROZEN] Historical end-to-end auto-layout pipeline frozen per docs/PLUGIN_AND_BASE_CHARTER.md. Hidden from default MCP tools; blocked unless allow_legacy_auto=true or AGENT_EDA_ALLOW_LEGACY_AUTO=1. Use eda_signal + eda_draw_sch / eda_draw_pcb instead.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "out_path": {"type": "string"},
                "stackup_code": {"type": "string"},
                "engine": {"type": "string", "enum": ["builtin"]},
                "grid_mil": {"type": "number"},
                "seed": {"type": "integer"},
                "auto_resize_board": {"type": "boolean"},
                "compact": {"type": "boolean"},
                "dual_side": {"type": "boolean"},
                "corner_radius_mil": {"type": "number"},
                "board_plan_path": {"type": "string"},
                "native_verify": {"type": "boolean"},
                "svg_out": {"type": "string"},
                "ibom_out": {"type": "string"},
                "with_ground_stitch": {"type": "boolean"},
                "optimize_candidates": {"type": "boolean"},
                "local_repair_patch": {"type": "string"},
                "verification_plan": {"type": "string"},
                "max_rounds": {"type": "integer"},
                "max_wall_seconds": {"type": "number"},
                "allow_legacy_auto": {"type": "boolean", "description": "Explicit opt-in required to invoke this [LEGACY-FROZEN] tool"},
            },
            "required": ["project_path"],
        },
    },
]

ALL_TOOLS: list[dict[str, Any]] = [*TOOLS, *LEGACY_FROZEN_TOOLS]


def list_exposed_tools(*, include_legacy: bool | None = None) -> list[dict[str, Any]]:
    """Return MCP tools exposed to clients (hiding [LEGACY-FROZEN] auto-solvers by default)."""
    if include_legacy is None:
        include_legacy = _legacy_auto_allowed()
    return list(ALL_TOOLS) if include_legacy else list(TOOLS)


def _load_any_netlist(path_str: str) -> dict[str, Any]:
    p = Path(path_str)
    if p.is_dir() or p.suffix.lower() in {".eprj3", ".epro2", ".epcb2", ".esch2", ".epru"}:
        return extract_enet_from_project(p)
    return json.loads(p.read_text(encoding="utf-8"))


def dispatch_tool(name: str, args: dict[str, Any]) -> Any:
    if name in LEGACY_FROZEN_TOOL_NAMES and not _legacy_auto_allowed(args):
        raise ValueError(_legacy_auto_error(name))
    if name == "eda_signal":
        from .signal_trace import trace_signal

        return trace_signal(
            Path(str(args["path"])),
            net=str(args["net"]) if args.get("net") else None,
            pin=str(args["pin"]) if args.get("pin") else None,
            hops=int(args.get("hops", 3)),
            limit=int(args.get("limit", 32)),
            views=Path(str(args["views"])) if args.get("views") else None,
        )
    if name == "eda_draw_sch":
        from .manual_design import draw_schematic

        out_arg = args.get("out_dir") or args.get("out")
        out_p = None if bool(args.get("geometry", False)) else (Path(str(out_arg)) if out_arg else None)
        base_p = Path(str(args["base_path"])) if args.get("base_path") else None
        ext_p = Path(str(args["extend_base_path"])) if args.get("extend_base_path") else None
        live = bool(args.get("live", False))
        if args.get("design_path"):
            return draw_schematic(
                Path(str(args["design_path"])),
                out_p,
                base=base_p,
                extend_base=ext_p,
                live=live,
            )
        if isinstance(args.get("design"), dict):
            with tempfile.TemporaryDirectory() as td:
                design_f = Path(td) / "design.json"
                design_f.write_text(
                    json.dumps(args["design"], ensure_ascii=False, allow_nan=False),
                    encoding="utf-8",
                )
                return draw_schematic(
                    design_f,
                    out_p,
                    base=base_p,
                    extend_base=ext_p,
                    live=live,
                )
        raise ValueError("eda_draw_sch requires 'design_path' or inline 'design' object")
    if name == "eda_draw_pcb":
        from .manual_design import draw_pcb

        out_arg = args.get("out_dir") or args.get("out_path") or args.get("out")
        if not out_arg:
            raise ValueError("eda_draw_pcb requires 'out_dir' (or 'out_path')")
        actions_obj = args.get("actions")
        if actions_obj is None and args.get("patch_path"):
            actions_obj = json.loads(Path(str(args["patch_path"])).read_text(encoding="utf-8-sig"))
        if not isinstance(actions_obj, dict):
            raise ValueError("eda_draw_pcb requires 'actions' (object) or 'patch_path' (JSON file)")
        return draw_pcb(Path(str(args["project_path"])), actions_obj, Path(str(out_arg)))
    if name == "eda_get_roadmap":
        return build_agent_roadmap(
            has_knowledge_base=args.get("has_knowledge_base") if "has_knowledge_base" in args else None,
            project_path=Path(str(args["project_path"])) if args.get("project_path") else None,
        )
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
        bp = load_board_plan(Path(args["board_plan_path"])) if args.get("board_plan_path") else None
        return run_pcb_place_file(
            Path(args["project_path"]),
            out_path=op,
            seed=int(args.get("seed", 42)),
            auto_resize_board=bool(args.get("auto_resize_board", False)),
            board_plan=bp,
            auto_plan=bool(args.get("auto_plan", False)),
            corner_radius_mil=float(args.get("corner_radius_mil", 0.0)),
            compact=bool(args.get("compact", False)),
            dual_side=bool(args.get("dual_side", False)),
            single_side=bool(args.get("single_side", False)),
            decongest=bool(args.get("decongest", False)),
            allow_nudge_anchors=bool(args.get("allow_nudge_anchors", False)),
        )
    if name == "eda_pcb_route":
        op = Path(args["out_path"]) if args.get("out_path") else None
        bp = load_board_plan(Path(args["board_plan_path"])) if args.get("board_plan_path") else None
        return run_pcb_route_file(
            Path(args["project_path"]),
            out_path=op,
            engine=str(args.get("engine", "builtin")),
            grid_mil=float(args.get("grid_mil", 15.0)),
            with_fanout_and_pour=bool(args.get("with_fanout_and_pour", True)),
            rescue_seconds=args.get("rescue_seconds"),
            stackup_code=str(args.get("stackup_code", "JLC04161H-7628")),
            board_plan=bp,
            max_passes=int(args["max_passes"]) if args.get("max_passes") is not None else None,
            timeout_s=int(args["timeout_s"]) if args.get("timeout_s") is not None else None,
        )
    if name == "eda_auto_layout":
        if args.get("local_repair_patch"):
            from .local_repair import run_local_repair_from_spec

            if not args.get("out_path"):
                raise ValueError("local_repair_patch requires an explicit separate out_path")
            return run_local_repair_from_spec(
                Path(args["project_path"]),
                Path(args["local_repair_patch"]),
                work_dir=Path(args["out_path"]),
                vplan=Path(args["verification_plan"]) if args.get("verification_plan") else None,
            )
        if args.get("optimize_candidates") or args.get("verification_plan"):
            from .candidate_optimizer import optimize_board_candidates

            if not args.get("out_path"):
                raise ValueError("optimize_candidates / verification_plan requires an explicit separate out_path")
            return optimize_board_candidates(
                Path(args["project_path"]),
                out_path=Path(args["out_path"]),
                stackup_code=args.get("stackup_code"),
                board_plan_path=Path(args["board_plan_path"]) if args.get("board_plan_path") else None,
                verification_plan=Path(args["verification_plan"]) if args.get("verification_plan") else None,
                engine=str(args.get("engine", "builtin")),
                grid_mil=float(args.get("grid_mil", 15.0)),
                seed=int(args.get("seed", 42)),
                max_rounds=int(args["max_rounds"]) if args.get("max_rounds") is not None else None,
                max_wall_seconds=float(args["max_wall_seconds"]) if args.get("max_wall_seconds") is not None else None,
                auto_resize_board=bool(args.get("auto_resize_board", True)),
            )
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
            with_ground_stitch=bool(args.get("with_ground_stitch", False)),
            compact=bool(args.get("compact", False)),
            dual_side=bool(args.get("dual_side", False)),
            corner_radius_mil=float(args.get("corner_radius_mil", 0.0) or 0.0),
        )
    if name == "eda_pcb_pour_and_fanout":
        op = Path(args["out_path"]) if args.get("out_path") else None
        return run_pcb_pour_file(
            Path(args["project_path"]),
            out_path=op,
            plan_path=Path(args["plan_path"]) if args.get("plan_path") else None,
            outer_layer_gnd_pour=args.get("outer_layer_gnd_pour"),
            pour_l3_gnd=args.get("pour_l3_gnd"),
            interior_stitch_pitch_mil=float(args["interior_stitch_pitch_mil"]) if args.get("interior_stitch_pitch_mil") is not None else None,
            include_stitch=bool(args.get("include_stitch", True)),
            fineness=int(args.get("fineness", 3)),
            split_power_plane=args.get("split_power_plane"),
            include_agnd_island=args.get("include_agnd_island"),
            custom_pours=args.get("custom_pours"),
            surgical_patch=args.get("surgical_patch"),
        )
    if name == "eda_pcb_silk_align":
        op = Path(args["out_path"]) if args.get("out_path") else None
        return run_pcb_silk_file(
            Path(args["project_path"]),
            out_path=op,
            style=str(args.get("style", "on-body-tight")),
            policy=str(args.get("policy", "all")),
        )
    if name == "eda_dsn_export":
        docs = load_project_docs(Path(args["project_path"]))
        pcb = parse_pcb_from_docs(docs)
        return export_pcb_to_dsn(pcb, Path(args["dsn_out"]))
    if name == "eda_ses_import":
        op = Path(args["out_path"]) if args.get("out_path") else None
        return import_ses_to_project(Path(args["project_path"]), Path(args["ses_path"]), out_path=op)
    if name == "eda_audit_netlist":
        enet = _load_any_netlist(args["enet_path"])
        allow_raw = args.get("allow_single_pin_nets") or []
        allow = {str(s).strip() for s in allow_raw if str(s).strip()}
        nl_res = audit_enet_data(enet, allow_single_pin_nets=allow)
        spec_res = validate_design_spec(Path(args["spec_path"])) if args.get("spec_path") else None
        passed = nl_res["passed"] and (spec_res["passed"] if spec_res else True)
        exit_code = 0 if passed else 1
        verdict = "PASS" if passed else "FAIL"
        out: dict[str, Any] = {"passed": passed, "verdict": verdict, "exit_code": exit_code, "spec_gate": spec_res, "netlist_gate": nl_res}
        if args.get("module_contracts"):
            from .module_contracts import verify_module_contracts

            mc_res = verify_module_contracts(
                enet,
                Path(args["module_contracts"]),
                firmware_path=Path(args["firmware_path"]) if args.get("firmware_path") else None,
                verify_spice=bool(args.get("verify_spice", False)),
            )
            out["module_contracts"] = mc_res
            if mc_res["exit_code"] == 1:
                out["passed"] = False
                out["exit_code"] = 1
                out["verdict"] = "FAIL"
            elif mc_res["exit_code"] == 2 and exit_code == 0:
                out["passed"] = False
                out["exit_code"] = 2
                out["verdict"] = "UNMEASURED"
        from .power_graph import build_power_tree_report, render_power_tree_svg

        pt_rep = build_power_tree_report(enet)
        out["power_tree_summary"] = pt_rep["summary"]
        if args.get("power_tree_svg"):
            pt_out = Path(args["power_tree_svg"])
            pt_out.parent.mkdir(parents=True, exist_ok=True)
            pt_out.write_text(render_power_tree_svg(pt_rep), encoding="utf-8")
            out["power_tree_svg"] = str(pt_out.resolve())
        return out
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
        bp_p = Path(args["board_plan_path"]) if args.get("board_plan_path") else None
        return audit_pcb_file(Path(args["project_path"]), pcb_title=args.get("pcb_title"), svg_out=svg_p, board_plan_path=bp_p)
    if name == "eda_export_ibom":
        return export_ibom_html(Path(args["project_path"]), Path(args["out_html"]), pcb_title=args.get("pcb_title"))
    if name == "eda_diff_revisions":
        svg_p = Path(args["svg_out"]) if args.get("svg_out") else None
        bp_p = Path(args["board_plan_path"]) if args.get("board_plan_path") else None
        eco_p = Path(args["eco_md_out"]) if args.get("eco_md_out") else None
        mc_p = Path(args["module_contracts"]) if args.get("module_contracts") else None
        raw_scope = args.get("declared_scope")
        scope_arg = [str(x).strip() for x in raw_scope if str(x).strip()] if isinstance(raw_scope, list) else None
        return diff_projects(
            Path(args["old_path"]),
            Path(args["new_path"]),
            svg_out=svg_p,
            board_plan_path=bp_p,
            eco_md_out=eco_p,
            module_contracts_path=mc_p,
            declared_scope=scope_arg or None,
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
        return run_spice_verification(
            enet,
            focus_net=args.get("focus_net"),
            stim_net=args.get("stim_net"),
            hops=int(args.get("hops", 2)),
            out_cir=Path(args["out_cir"]) if args.get("out_cir") else None,
            run_ngspice=bool(args.get("run_ngspice", False)),
            verify_spec=Path(args["verify_spec"]) if args.get("verify_spec") else None,
            ac_start_hz=float(args.get("f_start_hz", 0.1)),
            ac_stop_hz=float(args.get("f_stop_hz", 100_000.0)),
            ac_points_per_dec=int(args.get("points_per_dec", 50)),
            load_ohm=float(args["load_ohm"]) if args.get("load_ohm") is not None else None,
            load_pf=float(args["load_pf"]) if args.get("load_pf") is not None else None,
            ngspice_bin=args.get("ngspice_bin"),
            report_md=Path(args["report_md_out"]) if args.get("report_md_out") else None,
            sweep_corners=bool(args.get("sweep_corners", False)),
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
            perimeter_pitch_mil=float(args["perimeter_pitch_mil"]) if args.get("perimeter_pitch_mil") is not None else None,
            interior_pitch_mil=float(args["interior_pitch_mil"]) if args.get("interior_pitch_mil") is not None else None,
            interior_grid_style=str(args.get("interior_grid_style", "ortho")),
            edge_inset_mil=float(args["edge_inset_mil"]) if args.get("edge_inset_mil") is not None else None,
            via_diam_mil=float(args["via_diam_mil"]) if args.get("via_diam_mil") is not None else None,
            hole_diam_mil=float(args["hole_diam_mil"]) if args.get("hole_diam_mil") is not None else None,
            clearance_mil=float(args["clearance_mil"]) if args.get("clearance_mil") is not None else None,
            stitch_islands=bool(args.get("stitch_islands", True)),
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
            if args.get("release_check") or args.get("native_batch"):
                raise ValueError("Do not combine native checks with fixture generation.")
            return run_tapeout_mutation_benchmark(proj_p)
        result = run_tapeout_signoff_file(
            proj_p,
            gerber_path=Path(args["gerber_path"]) if args.get("gerber_path") else None,
            native_batch=Path(args["native_batch"]) if args.get("native_batch") else None,
            revision=args.get("revision"), release_check=bool(args.get("release_check",False)),
            plane_plan_path=Path(args["plane_plan"]) if args.get("plane_plan") else None,
            reference_gerber=Path(args["reference_gerber"]) if args.get("reference_gerber") else None,
            bom_path=Path(args["bom_path"]) if args.get("bom_path") else None,
            cpl_path=Path(args["cpl_path"]) if args.get("cpl_path") else None,
            variant_name=args.get("variant_name"),
            self_test_golden=bool(args.get("self_test_golden", False)),
            require_full_fab=bool(args.get("require_full_fab", False)),
            lvs_only=bool(args.get("lvs_only", False)),
            strict_freshness=bool(args.get("strict_freshness", True)),
            report_md_out=Path(args["report_md_out"]) if args.get("report_md_out") else None,
            board_plan_path=Path(args["board_plan_path"]) if args.get("board_plan_path") else None,
        )
        if result.get("report_json") and args.get("compact", True):
            from .evidence import compact_report
            return compact_report(result)
        return result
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
    if name == "eda_plan_init":
        if args.get("inspect_view"):
            from .pcb_inspector import run_pcb_inspect_file

            raw_rect = args.get("inspect_rect_mm")
            rect_t = (
                (float(raw_rect[0]), float(raw_rect[1]), float(raw_rect[2]), float(raw_rect[3]))
                if isinstance(raw_rect, list) and len(raw_rect) == 4
                else None
            )
            return run_pcb_inspect_file(
                Path(args["project_path"]),
                view=str(args["inspect_view"]),
                net_filter=args.get("inspect_net"),
                side_filter=args.get("inspect_side"),
                rect_mm=rect_t,
                svg_out=(Path(args["svg_out"]) if args.get("svg_out") else None),
            )
        arch = compile_board_architecture(
            Path(args["project_path"]),
            stackup_code=str(args.get("stackup_code", "JLC04161H-7628")),
        )
        if args.get("out_plan_path"):
            out_p = Path(args["out_plan_path"])
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps(arch["starter_board_plan"], ensure_ascii=False, indent=2), encoding="utf-8")
            arch["written_board_plan"] = str(out_p)
        return arch
    if name == "eda_clone_channels":
        op = Path(args["out_path"]) if args.get("out_path") else None
        return clone_channel_array_file(
            Path(args["project_path"]),
            out_path=op,
            group_id=args.get("group_id"),
            anchor_seed=args.get("anchor_seed"),
            rows=int(args["rows"]) if args.get("rows") is not None else None,
            cols=int(args["cols"]) if args.get("cols") is not None else None,
            pitch_x_mil=float(args.get("pitch_x_mil", 200.0)),
            pitch_y_mil=float(args.get("pitch_y_mil", -500.0)),
            copy_copper=bool(args.get("copy_copper", True)),
        )
    if name == "eda_crystal_macro":
        op = Path(args["out_path"]) if args.get("out_path") else None
        return run_crystal_macro_file(
            Path(args["project_path"]),
            out_path=op,
            pcb_title=args.get("pcb_title"),
            xtal_refs=list(args["xtal_refs"]) if args.get("xtal_refs") else None,
            route_tracks=bool(args.get("route_tracks", True)),
            width_mil=float(args.get("width_mil", 10.0)),
        )
    if name == "eda_keepout_gen":
        op = Path(args["out_path"]) if args.get("out_path") else None
        return run_keepout_gen_file(
            Path(args["project_path"]),
            out_path=op,
            include_slots=bool(args.get("include_slots", True)),
            plan_path=Path(args["plan_path"]) if args.get("plan_path") else None,
            custom_keepouts=args.get("custom_keepouts"),
        )
    if name == "eda_route_plan":
        return build_staged_coroute_plan(
            Path(args["project_path"]),
            stackup_code=str(args.get("stackup_code", "JLC04161H-7628")),
        )
    if name == "eda_workflow_check":
        if args.get("quality_gate"):
            from .quality_gate import audit_project_quality

            return audit_project_quality(Path(args["project_path"]), require=True)
        res = evaluate_workflow_gates(
            Path(args["project_path"]),
            spec_path=Path(args["spec_path"]) if args.get("spec_path") else None,
            fab_dir=Path(args["fab_dir"]) if args.get("fab_dir") else None,
        )
        if args.get("run_dir"):
            from .board_orchestrator import inspect_orchestration_status

            res["orchestration"] = inspect_orchestration_status(Path(str(args["run_dir"])))
        return res
    if name == "eda_parts_search":
        if args.get("resolve"):
            res_ident = str(args["resolve"]).strip()
            try:
                return resolve_part_by_lcsc_or_id(res_ident)
            except KeyError:
                is_c = res_ident.upper().startswith("C") and res_ident[1:].isdigit()
                return lcsc_search_parts(
                    "" if is_c else res_ident,
                    lcsc=res_ident if is_c else None,
                    live=True,
                )
        return lcsc_search_parts(
            str(args.get("query", "")),
            lcsc=args.get("lcsc"),
            category=args.get("category"),
            basic_only=bool(args.get("basic_only", False)),
            live=bool(args.get("live", False)),
        )
    if name == "eda_lcsc_pins":
        return lcsc_get_pins(str(args["identifier"]), live=bool(args.get("live", False)))
    if name == "eda_sch_build":
        spec_obj = args.get("spec")
        if spec_obj is None and args.get("spec_path"):
            spec_obj = json.loads(Path(str(args["spec_path"])).read_text(encoding="utf-8"))
        if not isinstance(spec_obj, dict):
            raise ValueError("eda_sch_build requires `spec` (object) or `spec_path` (JSON file path)")
        return build_schematic_from_spec(
            spec_obj,
            Path(str(args["out_dir"])),
            use_client_lib=args.get("use_client_lib", "auto"),
            auto_hydrate=bool(args.get("auto_hydrate", True)),
        )
    if name == "eda_sch_patch":
        patch_obj = args.get("patch")
        if patch_obj is None and args.get("patch_path"):
            patch_obj = json.loads(Path(str(args["patch_path"])).read_text(encoding="utf-8"))
        if not isinstance(patch_obj, dict):
            raise ValueError("eda_sch_patch requires `patch` (object) or `patch_path` (JSON file path)")
        return patch_schematic_project(
            Path(str(args["project_path"])),
            patch_obj,
            out_dir=Path(str(args["out_dir"])) if args.get("out_dir") else None,
            use_client_lib=(bool(args["use_client_lib"]) if "use_client_lib" in args and args.get("use_client_lib") is not None else None),
            eco_md_out=Path(str(args["eco_md_out"])) if args.get("eco_md_out") else None,
            diff_svg_out=Path(str(args["diff_svg_out"])) if args.get("diff_svg_out") else None,
        )
    if name == "eda_pinmux_check":
        return validate_mcu_and_board_pinmux(_load_any_netlist(str(args["project_path"])))
    if name == "eda_client_verify":
        if args.get("capture_batch"):
            from .native_batch import capture_batch
            if not args.get("revision") or not args.get("run_sch_drc",True) or not args.get("rebuild_pours",True) or args.get("screenshot_doc","both")!="both" or any(args.get(k) for k in ("export_fab_dir","netlist_out","screenshot_dir")):
                raise ValueError("Capture requires a revision, both documents and a single new directory.")
            return capture_batch(Path(args["project_path"]),Path(args["capture_batch"]),args["revision"],
                                 Path(args["plane_plan"]) if args.get("plane_plan") else None)
        return run_client_verification(
            Path(str(args["project_path"])),
            run_sch_drc=bool(args.get("run_sch_drc", True)),
            run_pcb_drc=bool(args.get("run_pcb_drc", False)),
            rebuild_pours=bool(args.get("rebuild_pours", True)),
            export_netlist_path=Path(str(args["netlist_out"])) if args.get("netlist_out") else None,
            export_fab_dir=Path(str(args["export_fab_dir"])) if args.get("export_fab_dir") else None,
            screenshot_dir=Path(str(args["screenshot_dir"])) if args.get("screenshot_dir") else None,
            screenshot_doc=str(args.get("screenshot_doc", "both")),
        )
    if name == "eda_client_project":
        return client_project_ops(
            str(args["action"]),
            name=str(args["name"]) if args.get("name") else None,
            team=str(args.get("team", "Personal")),
            folder=str(args["folder"]) if args.get("folder") else None,
            create_folder=bool(args.get("create_folder", False)),
            description=str(args.get("description", "")),
            project_path=Path(str(args["path"])) if args.get("path") else None,
            init_local_dir=Path(str(args["init_local_dir"])) if args.get("init_local_dir") else None,
            rebuild_pours=bool(args.get("rebuild_pours", True)),
            open_gui=bool(args.get("open_gui", False)),
        )
    if name == "eda_client_open":
        return open_project_in_client(
            project_path=Path(str(args["path"])) if args.get("path") else None,
            project_uuid=str(args["project_uuid"]) if args.get("project_uuid") else None,
            name=str(args["name"]) if args.get("name") else None,
            team=str(args.get("team", "Personal")),
            folder=str(args["folder"]) if args.get("folder") else None,
            doc=str(args.get("doc", "pcb")),
        )
    if name == "eda_sch_audit":
        return audit_schematic_canvas(
            Path(args["project_path"]),
            strict_opc=bool(args.get("strict_opc", False)),
            require_offsheet_panel=bool(args.get("require_offsheet_panel", False)),
            strict_visual=bool(args.get("strict_visual", False)),
        )
    if name == "eda_sch_panel":
        op = Path(args["out_path"]) if args.get("out_path") else None
        return synthesize_offsheet_layout_panels(Path(args["project_path"]), out_path=op)
    if name == "eda_sch_annotate":
        obs_d = Path(args["obsidian_dir"]) if args.get("obsidian_dir") else None
        return annotate_schematic_project(Path(args["project_path"]), Path(args["out_dir"]), obsidian_dir=obs_d)
    if name == "eda_mcp_install":
        return install_mcp_config(
            str(args["client"]),
            config_path=Path(str(args["config_path"])) if args.get("config_path") else None,
            server_name=str(args.get("server_name", "agent-eda-flow")),
            dry_run=bool(args.get("dry_run", False)),
        )
    if name == "eda_generate_showcase":
        return generate_showcase_site(
            Path(str(args["project_path"])),
            Path(str(args["out_dir"])),
            fab_dir=Path(str(args["fab_dir"])) if args.get("fab_dir") else None,
            screenshots_dir=Path(str(args["screenshots_dir"])) if args.get("screenshots_dir") else None,
            signoff_md=Path(str(args["signoff_md"])) if args.get("signoff_md") else None,
            handoff_dir=Path(str(args["handoff_dir"])) if args.get("handoff_dir") else None,
            evals_dir=Path(str(args["evals_dir"])) if args.get("evals_dir") else None,
            title=str(args["title"]) if args.get("title") else None,
            video_url=str(args["video_url"]) if args.get("video_url") else None,
            workspace_folder=str(args["workspace_folder"]) if args.get("workspace_folder") else None,
            workspace_project_uuid=str(args["workspace_project_uuid"]) if args.get("workspace_project_uuid") else None,
        )
    raise ValueError(f"Unknown MCP tool: {name}")


def run_mcp_stdio() -> int:
    for _stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            try:
                _stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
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
                result = {"tools": list_exposed_tools()}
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
