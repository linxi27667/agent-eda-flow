# AgentEDA-Flow · Agent-authored hardware

Minimal ground rules. Full docs & playbooks live in [`docs/REFERENCE_AND_HISTORY.md`](docs/REFERENCE_AND_HISTORY.md), [`docs/AGENT_PATH_MAP.md`](docs/AGENT_PATH_MAP.md), and [`docs/DESIGN_QUALITY.md`](docs/DESIGN_QUALITY.md).

## 1. Default design path

Start with [the short drawing guide](docs/AGENT_DRAWING.md) and the user's actual requirements. Keep existing work. Read the accepted page and a dense detail if available. Use references only as needed.

- Trace power, enable, reset, boot and the selected interface with `signal --path INPUT --pin REF.PIN`. Preserve branches and distinct nets. Verify MPN, supplier code, physical pin, package, assembly state and board constraints before deciding.
- Choose composition, orientation and all wire vertices yourself. Probe `draw-sch --design design.json --geometry`, write fresh via `--out`, use `--base` when redrawing. Compact Chinese `carbon-a4` (`1170×825`, black `SHORT_DASH`, 10-unit gaps, left-to-right). Wire directly inside each box; NEVER pierce black `SHORT_DASH` borders with long wires (use `sch-compose` `cross_module_net_labels:true`, `esd_column`, `butterfly_fanout`; OPC cross-sheet only) and NEVER wrap dual-row connectors/ESDs in concentric wire loops.
- After full schematic acceptance AND user approval, follow **"70% placement, 30% routing" IPC-7351**: check `body_bbox_local`/`silk_bbox_local`/`origin_to_edge_mil`, keep rotated OBB clear of foreign bodies/pads (hollow cavities exempt; pad gaps strict), `L3` silk clear (`>=0-2 mil`), `>=28 mil` via streets, `>=55 mil` clear of M2–M4 holes, flat-edge connectors clear of corner arcs (`<=65 mil` shell overhang if pads stay inside), `0` silk overlap/over-body. Use `outer_layer_gnd_pour:"guarded"` (18–20 mil HS diff/crystal guard + inherited keepouts + `keep_island:false`), `via_tented:true` (`-1000`), solid `FILL` power blocks, and 4 visual checkpoints (post-place, post-power, post-pour, 3D). Use `pcb-ruler` 14 modes (`place_array`/`place_relative`/`bundle_inspect`/`via_pockets` → `qfn_escape`/`diff_bundle`/`bus_river`/`power_fanout`/`via_fence` → `prune_redundant`/`gloss` → `pcb-audit` P20–P25 + 2D/3D); **NEVER hand-roll `heapq`/A* routers**. **Plateau Stop-Loss Iron Rule**: if 3 consecutive routing iterations gain `< 1%` newly completed nets, **STOP immediately**—freeze the peak checkpoint, cease blind rip/re-order on frozen placement/through-via stackup, and output physical root-cause diagnosis (placement de-congestion / blind-buried vias / inner plane re-split / layer-count upgrade). Revert via parent copy.

## 2. Four Universal Physical & Safety Bottom Lines

1. **No automatic design**. Never invoke automatic placement, routing, path search, optimization or repair (incl. legacy engines) and **never write ad-hoc `heapq`/A* grid routers**. Native client operations need permission. No upload, order or publication by default.
2. **Real Library Pins, Honest Facts & Freshness**: Never fabricate pins, footprints, coordinates, DRC, or solver numbers. Verify via `SYS_LIB` / `lcsc-pins` (no `C99*`). Mark unexecuted checks `UNMEASURED`. Cross-version runs start fresh (`agent_build_manifest.json` + `tapeout-signoff`; install `.[geometry]` for full offline Gerber LVS).
3. **Hard Physical, Fab & Visual Gates (Do Not Weaken)**:
   - Schematic: `ERC 0/0`, `pinmux`/`physics` PASS, native `sch-drc 0/0/0`, `sch-audit --strict-opc --strict-visual` (`docType 25` OPCs, zero `Netport`, zero collisions/wire-text hits) + `--strict-craftsmanship` (`G_SCH18` zero dashed-box wire piercing; `G_SCH19` `<=12` non-junction crossings/sheet & zero `>=3`-layer wrap loops), plus zoomed visual checks.
   - PCB: `P0_UNROUTED_NET == 0` and `P1–P21` enforced (`P1` isolation & `P1_DOMAIN_VIA_LEAK`, `P3` via/footprint-via min OD, `P4` solder-mask dam & non-BGA SMD via-in-pad; `6L+` legal 2D BGA VIPPO only; `P16` ST AN2867 crystal sandwich; `P17` pruned islands & split-pour boundary pinch; `P18` diff-pair coupling; `P19` timing groups; `P20` routing craftsmanship — `off_45_segments`, `staircase_clusters`, `excessive_detour_nets`, and native `11.8 mil` Slot Region / `footprint_holes` clearance; `P21` IPC-7351 placement DFM — `< 8 mil` courtyard error / `< 12 mil` warn, `50 mil` M2–M4 mounting-hole screw-head keepout, `S4_SILK_OVER_SILK`/`S4_SILK_OVER_BODY`, and `< 24 mil` passive via-channel cluster lockup).
4. **Clean-Room & Repo Hygiene**: Never commit `.epro2`, `.easyeda/`, secrets, employer strings, or private paths. Never run `git add -A`, touch unrelated files, or kill `lceda-pro.exe`.

## 3. Module Map (`src/agent_eda_flow/`)

| Layer | Key Modules |
| :--- | :--- |
| **CLI / MCP / Runtime** | `cli.py`, `mcp_server.py` (`47` tools), `agent_runtime.py`, `studio_*`, `mcp_installer.py` |
| **Prep & Catalog** | `workflow_compiler.py`, `env_paths.py`, `spec_gate.py`, `parts_catalog.py`, `eda_client_bridge.py`, `si_pi_engine.py` |
| **Schematic** | `manual_design.py`, `signal_trace.py`, `sch_builder.py`, `sch_topology_layout.py`, `carbon_decomposer.py`, `carbon_topologies.py`, `sch_engine.py`, `power_graph.py`, `blocks.py`, `module_contracts.py`, `mcu_pinmux_validator.py`, `audit.py`, `physics_solver.py`, `spice_gen.py`, `spice_verify.py` |
| **PCB Authoring & Metrics** | `manual_design.py`, `signal_trace.py`, `pcb_ruler.py`, `pcb_ruler_render.py`, `board_plan.py`, `pcb_macros.py`, `pcb_metrics.py`, `board_views.py`, `master_rules.py`, `pcb_inspector.py` |
| **Audit & Sign-Off** | `pcb_audit.py`, `signoff_engine.py`, `tapeout_signoff.py`, `artwork_lvs.py`, `copper_geometry.py`, `quality_gate.py`, `provenance.py`, `native_board.py`, `diff_engine.py`, `lens.py`, `ibom.py`, `handoff.py`, `showcase.py` |
| **Core I/O & Ext** | `eprj3_parser.py`, `pcb_writer.py`, `eprj3_bridge.py`, `bom_optimizer.py`, `extension/`, `scripts/build_extension.py` |

## 4. Mandatory Verification Before Commit

For manual-only development, run `python -m pytest tests/test_manual_design.py` plus applicable non-engine regressions. The historical full suite below runs automatic solvers and requires separate scope.

```bash
uv run ruff check src tests evals scripts
uv run python scripts/build_extension.py
node scripts/check-ui-slop.cjs --offline-strict extension/iframe
uv run python -c "from agent_eda_flow import mcp_server; assert len(mcp_server.TOOLS) == 47"
uv run pytest -q
```

## 5. Base & Companion Plugin Charter

Read [`docs/PLUGIN_AND_BASE_CHARTER.md`](docs/PLUGIN_AND_BASE_CHARTER.md) before changing `extension/`, `studio/`, or base read/write contracts. Five non-negotiable rules apply:

1. **Decision Authority & Explicit Non-Goal**: The Agent exclusively owns design decisions. The base and companion plugin only provide board facts, explicit geometry edits, visual feedback, and trustworthy verification. Adding automatic placement, automatic routing, or black-box solver pipelines is an explicit Non-Goal.
2. **Companion Plugin Role ("Precise Hand + Real Eye")**: `extension/` exposes only atomic read/introspection, real-time highlight/recoloring, viewport capture, controlled explicit edits, and transaction rollback. Never embed black-box autorouting or implicit re-layout.
3. **Fail-Fast, Zero Silent Damage**: Reject unknown nets, mismatched pins, invalid layers, unit conflicts, or locked targets immediately with clear errors. Never silently fabricate nets, swallow write failures, or move unspecified components/silkscreen.
4. **Single Fact Contract & Mandatory Reopen Check**: Plugin, Studio, CLI (`signal` / `draw-sch` / `draw-pcb`), and native EasyEDA Pro V4.1.128 share one coordinate/unit/pad/via contract; every write must be verified by reopening the copy and native DRC.
5. **Release Gate & Experiment Isolation**: Validate releases by having a fresh Agent independently trace (`signal`), author (`draw-sch` / `draw-pcb`), and verify on a reopened copy—never by autorouter completion counts. Keep experimental scripts out of mainline.
