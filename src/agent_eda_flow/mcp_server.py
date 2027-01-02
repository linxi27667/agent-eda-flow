"""Zero-dependency stdio MCP Server for `agent-eda-flow` (47 active Agent-authored base, verification, Studio & Companion Plugin tools)."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from . import __version__
from .audit import audit_enet_data
from .blocks import get_block, instantiate_block, list_blocks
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
    audit_pcb_power_integrity,
    build_stackup_design_profile,
    calc_ipc2152_trace_current,
    solve_width_for_target_impedance,
)
from .signoff_engine import run_ground_stitch_file, run_signoff_file
from .spec_gate import init_task_workspace, validate_design_spec
from .spice_verify import run_spice_verification
from .tapeout_signoff import run_tapeout_mutation_benchmark, run_tapeout_signoff_file
from .workflow_compiler import (
    build_agent_roadmap,
    clone_channel_array_file,
    compile_board_architecture,
    evaluate_workflow_gates,
    inspect_orchestration_status,
)

LEGACY_REMOVED_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "eda_pcb_place",
        "eda_pcb_route",
        "eda_auto_layout",
        "eda_pcb_pour_and_fanout",
        "eda_pcb_silk_align",
        "eda_dsn_export",
        "eda_ses_import",
        "eda_pin_swap",
        "eda_crystal_macro",
        "eda_keepout_gen",
        "eda_route_plan",
    }
)


def _legacy_auto_removed_error(name: str) -> str:
    return (
        f"LEGACY_AUTO_REMOVED: '{name}' was physically removed per docs/PLUGIN_AND_BASE_CHARTER.md "
        "(Iron Rule 1: legacy automatic placement/routing/fanout solvers are permanently removed). "
        "Use the active agent-authored tools instead: eda_signal -> eda_draw_sch / eda_draw_pcb."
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
        "name": "eda_sch_compose",
        "description": "FIRST-CLASS AGENT-AUTHORED TOOL: 0-token deterministic schematic subcircuit layout ruler. Compiles an explicit sch-compose/v1 spec (parts, Bento blocks/modules, cross_module_net_labels, dual-side connector fanout, series_chain/cap_comb/divider/ic_fanout/cell_row/place/connect primitives) via two-pass real --geometry pin queries into grid-10 draw-sch JSON, with optional fresh build + strict canvas audit.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "spec_path": {"type": "string", "description": "Path to agent-eda-flow/sch-compose/v1 JSON file (alternative to inline spec object)"},
                "spec": {"type": "object", "description": "Inline agent-eda-flow/sch-compose/v1 JSON object"},
                "emit_design_path": {"type": "string", "description": "Optional path to write the transparent compiled draw-sch design.json"},
                "out_dir": {"type": "string", "description": "Optional fresh output directory to build and strictly audit the schematic"},
                "base_path": {"type": "string", "description": "Optional earlier schematic to enforce exact BOM & pin-net invariance (requires out_dir)"},
                "extend_base_path": {"type": "string", "description": "Optional earlier schematic whose BOM & pin nets must stay unchanged (requires out_dir)"},
                "live": {"type": "boolean", "description": "Explicit permission to access live SYS_LIB client for ic parts"},
            },
        },
    },
    {
        "name": "eda_draw_pcb",
        "description": "FIRST-CLASS AGENT-AUTHORED TOOL: Apply explicit PCB stackup (2..12L), fab_rules, placements, silkscreen coordinates, tracks, vias, pours, guarded outer-layer GND pour (`outer_layer_gnd_pour: 'guarded'`), keepout regions, cutouts, board outline, and net colors to a fresh project copy with Fail-Fast pre-validation and reopen readback proof.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string", "description": "Source single-PCB .eprj3 project directory"},
                "out_dir": {"type": "string", "description": "Fresh output directory outside project_path"},
                "actions": {"type": "object", "description": "Manual PCB actions dict (units, stackup, fab_rules, placements, tracks, vias, colors, pours, outer_layer_gnd_pour, regions, cutouts, outline, remove_*_ids)"},
                "patch_path": {"type": "string", "description": "Alternative path to manual PCB actions JSON file"},
            },
            "required": ["project_path", "out_dir"],
        },
    },
    {
        "name": "eda_pcb_ruler",
        "description": "FIRST-CLASS AGENT-AUTHORED TOOL: Master CAD deterministic PCB drafting rulers (zero black-box solvers / zero A* / zero maze search). Supports 19 modes: 'diff_pair', 'bga_fanout', 'corridor', 'bus_river', 'diff_bundle', 'power_fanout', 'via_fence', 'gloss', 'bundle_inspect', 'place_array', 'place_relative', 'via_pockets', 'prune_redundant', 'qfn_escape', plus Wave 7.8 'rounded45_pair' (concentric tangent-arc diff pair), 'round_tune' (true round-crest & joint parallel-lane length tuning), 'check_channels' (contiguous net-width capacity), 'near_fanout' (near-pad obstacle-safe escape-via search & audit gate), and 'return_stitch' (shared GND return-via placement within 26 mil). Outputs draw-pcb JSON fragments and exact collision checks.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": [
                        "diff_pair",
                        "bga_fanout",
                        "corridor",
                        "bus_river",
                        "diff_bundle",
                        "power_fanout",
                        "via_fence",
                        "gloss",
                        "bundle_inspect",
                        "place_array",
                        "place_relative",
                        "via_pockets",
                        "prune_redundant",
                        "qfn_escape",
                        "rounded45_pair",
                        "round_tune",
                        "check_channels",
                        "near_fanout",
                        "return_stitch",
                    ],
                    "description": "Deterministic drafting ruler mode",
                },
                "spec": {"type": "object", "description": "Inline JSON spec for the chosen ruler mode"},
                "spec_path": {"type": "string", "description": "Alternative path to JSON spec file"},
                "project_path": {"type": "string", "description": "Optional source .eprj3/.epcb2/.epro2 path for pad lookup, BGA ref, real-board obstacle check, corridor, gloss, bundle_inspect, or place_array"},
            },
            "required": ["mode"],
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
        "description": "10-gate 4..12-layer EMC, 220VAC creepage, JLCPCB free-via, return-via, SMT tombstone, diff-pair coupling & timing-group audit + Red-Circle SVG.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "pcb_title": {"type": "string", "description": "Optional PCB document title (e.g. 'PCB1'); omit to auto-select the active PCB document"},
                "svg_out": {"type": "string"},
                "board_plan_path": {"type": "string", "description": "Optional board-plan.json path to audit declared diff-pair coupling (P18)"},
                "stackup_roles": {"type": "object", "description": "Optional map of copper layer_id -> role (SIGNAL/GND_PLANE/PWR_PLANE/PLANE/MIXED)"},
                "diff_pairs": {"type": "array", "items": {"type": "object"}, "description": "Optional explicit differential pairs list for P18 coupling audit"},
                "timing_groups": {"type": "array", "items": {"type": "object"}, "description": "Optional high-speed intra/inter-group length-matching rules (P19)"},
                "auto_detect_diff_pairs": {"type": "boolean", "description": "Auto-detect differential pairs for coupling audit even without board_plan/diff_pairs"},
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
                "auto_sim": {"type": "boolean", "description": "When true, runs the hot-pluggable Wave 8.0 auto-subcircuit simulation & electrical audit suite (sim plugin) with optional real ngspice waveforms and zero-CDN HTML report"},
                "sim_mode": {"type": "string", "enum": ["auto", "spice", "analytical"]},
                "html_out": {"type": "string", "description": "Optional output path for zero-CDN SVG waveform HTML report when auto_sim=true"},
                "out_dir": {"type": "string", "description": "Optional output directory for .cir decks and JSON when auto_sim=true"},
                "max_blocks": {"type": "integer", "description": "Max auto-discovered subcircuits when auto_sim=true (default 8)"},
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
        "description": "Run fourth-order 7-gate RF stub / 3W crosstalk / paid microvia & solder-mask dam / 6-point silkscreen / 0-via floating pour / diff-pair coupling & timing-group sign-off and optionally render a multi-layer inspection SVG.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "pcb_title": {"type": "string"},
                "rf_target_width_mil": {"type": "number"},
                "stackup_roles": {"type": "object", "description": "Optional map of copper layer_id -> role (SIGNAL/GND_PLANE/PWR_PLANE/PLANE/MIXED)"},
                "diff_pairs": {"type": "array", "items": {"type": "object"}, "description": "Optional explicit differential pairs list for S7 coupling & skew audit"},
                "timing_groups": {"type": "array", "items": {"type": "object"}, "description": "Optional high-speed intra/inter-group length-matching rules"},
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
                "with_plugins": {"type": "array", "items": {"type": "string"}, "description": "Optional hot-plug module names to run during signoff (e.g. ['sim', 'fab-cost', 'mcu-pinmux'])"},
                "without_plugins": {"type": "array", "items": {"type": "string"}, "description": "Optional hot-plug module names to skip during signoff"},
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
                "plugin_action": {"type": "string", "enum": ["list", "enable", "disable", "doctor", "run", "pipeline", "scaffold"], "description": "Optional Wave 8.0 hot-pluggable module bus action (preserves 47-tool MCP surface with zero bloat)"},
                "plugin_name": {"type": "string", "description": "Target plugin slug for enable/disable/run/scaffold"},
                "plugin_scope": {"type": "string", "enum": ["project", "user"]},
                "plugin_stage": {"type": "string", "description": "Stage filter for plugin run/pipeline (default: audit)"},
                "with_plugins": {"type": "array", "items": {"type": "string"}},
                "without_plugins": {"type": "array", "items": {"type": "string"}},
                "plugin_params": {"type": "object"},
                "target_dir": {"type": "string", "description": "Destination dir for plugin_action='scaffold'"},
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
        "description": "19-gate schematic canvas visual, structural & craftsmanship auditor on .eprj3 / .epro2 (>>- OPC vs NetPort, text collision, wire-through-label, LEFT_TOP drift, Bento overflow, symbol/port/flag collisions, G_SCH18 dashed module-border wire piercing, G_SCH19 non-junction crossings & >=3-layer wrap-around loops, delivery_ready gate, off-sheet #D60000 panel).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "strict_opc": {"type": "boolean"},
                "require_offsheet_panel": {"type": "boolean"},
                "strict_visual": {"type": "boolean"},
                "strict_craftsmanship": {"type": "boolean"},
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


def list_exposed_tools() -> list[dict[str, Any]]:
    """Return active MCP tools exposed to clients (all legacy auto-solvers physically removed)."""
    return list(TOOLS)


def _load_any_netlist(path_str: str) -> dict[str, Any]:
    p = Path(path_str)
    if p.is_dir() or p.suffix.lower() in {".eprj3", ".epro2", ".epcb2", ".esch2", ".epru"}:
        return extract_enet_from_project(p)
    return json.loads(p.read_text(encoding="utf-8"))


def dispatch_tool(name: str, args: dict[str, Any]) -> Any:
    if name in LEGACY_REMOVED_TOOL_NAMES:
        raise ValueError(_legacy_auto_removed_error(name))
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
    if name == "eda_sch_compose":
        from .sch_ruler import compose_schematic

        spec_arg: dict[str, Any] | Path
        if args.get("spec_path"):
            spec_arg = Path(str(args["spec_path"]))
        elif isinstance(args.get("spec"), dict):
            spec_arg = args["spec"]
        else:
            raise ValueError("eda_sch_compose requires 'spec_path' or inline 'spec' object")
        emit_arg = args.get("emit_design_path") or args.get("emit_design")
        out_arg = args.get("out_dir") or args.get("out")
        base_p = Path(str(args["base_path"])) if args.get("base_path") else None
        ext_p = Path(str(args["extend_base_path"])) if args.get("extend_base_path") else None
        return compose_schematic(
            spec_arg,
            emit_design=Path(str(emit_arg)) if emit_arg else None,
            out=Path(str(out_arg)) if out_arg else None,
            base=base_p,
            extend_base=ext_p,
            live=bool(args.get("live", False)),
        )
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
    if name == "eda_pcb_ruler":
        from .pcb_ruler import run_pcb_ruler

        spec_obj = args.get("spec")
        if spec_obj is None and args.get("spec_path"):
            spec_obj = json.loads(Path(str(args["spec_path"])).read_text(encoding="utf-8-sig"))
        if not isinstance(spec_obj, dict):
            raise ValueError("eda_pcb_ruler requires 'spec' (object) or 'spec_path' (JSON file)")
        proj_p = Path(str(args["project_path"])) if args.get("project_path") else None
        return run_pcb_ruler(str(args["mode"]), spec_obj, project_path=proj_p)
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
        return audit_pcb_file(
            Path(args["project_path"]),
            pcb_title=args.get("pcb_title"),
            svg_out=svg_p,
            board_plan_path=bp_p,
            stackup_roles=args.get("stackup_roles") if isinstance(args.get("stackup_roles"), dict) else None,
            diff_pairs=list(args["diff_pairs"]) if isinstance(args.get("diff_pairs"), list) else None,
            timing_groups=list(args["timing_groups"]) if isinstance(args.get("timing_groups"), list) else None,
            auto_detect_diff_pairs=bool(args.get("auto_detect_diff_pairs", False)),
        )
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
        if args.get("auto_sim"):
            proj_p = Path(args["project_path"])
            reg = get_plugin_registry(project_dir=proj_p)
            sim_params = {
                "mode": str(args.get("sim_mode", "auto")),
                "focus_net": args.get("focus_net"),
                "html_out": args.get("html_out"),
                "ngspice_bin": args.get("ngspice_bin"),
                "max_blocks": int(args.get("max_blocks", 8)),
            }
            return reg.run_plugin(
                "sim",
                proj_p,
                params=sim_params,
                stage="audit",
                out_dir=Path(args["out_dir"]) if args.get("out_dir") else None,
                force_enable=True,
                project_dir=proj_p,
            ).to_dict()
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
            stackup_roles=args.get("stackup_roles") if isinstance(args.get("stackup_roles"), dict) else None,
            diff_pairs=list(args["diff_pairs"]) if isinstance(args.get("diff_pairs"), list) else None,
            timing_groups=list(args["timing_groups"]) if isinstance(args.get("timing_groups"), list) else None,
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
        if args.get("with_plugins") or args.get("without_plugins"):
            wp = [str(x).strip() for x in (args.get("with_plugins") or []) if str(x).strip()] or None
            wop = [str(x).strip() for x in (args.get("without_plugins") or []) if str(x).strip()] or None
            plg_res = get_plugin_registry(project_dir=proj_p).run_pipeline(
                proj_p,
                stage="signoff",
                with_plugins=wp,
                without_plugins=wop,
            )
            result["plugins"] = plg_res
            if int(result.get("exit_code", 0)) == 0 and int(plg_res.get("exit_code", 0)) != 0:
                result["exit_code"] = int(plg_res["exit_code"])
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
    if name == "eda_workflow_check":
        if args.get("plugin_action"):
            act = str(args["plugin_action"])
            proj_p = Path(args["project_path"])
            reg = get_plugin_registry(project_dir=proj_p)
            wp = [str(x).strip() for x in (args.get("with_plugins") or []) if str(x).strip()] or None
            wop = [str(x).strip() for x in (args.get("without_plugins") or []) if str(x).strip()] or None
            pparams = dict(args.get("plugin_params") or {}) if isinstance(args.get("plugin_params"), dict) else {}
            if act == "list":
                rows = reg.list_plugins(project_dir=proj_p, with_plugins=wp, without_plugins=wop)
                return {"ok": True, "count": len(rows), "plugins": rows}
            if act in {"enable", "disable"}:
                if not args.get("plugin_name"):
                    raise ValueError(f"plugin_action='{act}' requires plugin_name")
                return reg.set_enabled(
                    str(args["plugin_name"]),
                    act == "enable",
                    project_dir=proj_p,
                    scope=str(args.get("plugin_scope", "project")),
                )
            if act == "doctor":
                return reg.doctor(project_dir=proj_p)
            if act == "run":
                if not args.get("plugin_name"):
                    raise ValueError("plugin_action='run' requires plugin_name")
                return reg.run_plugin(
                    str(args["plugin_name"]),
                    proj_p,
                    params=pparams,
                    stage=str(args.get("plugin_stage", "audit")),
                    force_enable=True,
                    project_dir=proj_p,
                ).to_dict()
            if act == "pipeline":
                return reg.run_pipeline(
                    proj_p,
                    stage=str(args.get("plugin_stage", "audit")),
                    with_plugins=wp,
                    without_plugins=wop,
                    params=pparams,
                )
            if act == "scaffold":
                if not args.get("plugin_name"):
                    raise ValueError("plugin_action='scaffold' requires plugin_name")
                tdir = Path(str(args.get("target_dir") or (proj_p / ".agent-eda" / "plugins")))
                return reg.scaffold_plugin(str(args["plugin_name"]), tdir)
            raise ValueError(f"Unknown plugin_action: {act}")
        if args.get("quality_gate"):
            from .quality_gate import audit_project_quality

            return audit_project_quality(Path(args["project_path"]), require=True)
        res = evaluate_workflow_gates(
            Path(args["project_path"]),
            spec_path=Path(args["spec_path"]) if args.get("spec_path") else None,
            fab_dir=Path(args["fab_dir"]) if args.get("fab_dir") else None,
        )
        if args.get("run_dir"):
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
            strict_craftsmanship=bool(args.get("strict_craftsmanship", False)),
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
