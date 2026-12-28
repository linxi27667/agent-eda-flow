# AgentEDA-Flow · Agent-authored hardware

Minimal ground rules. Full docs & playbooks live in [`docs/REFERENCE_AND_HISTORY.md`](docs/REFERENCE_AND_HISTORY.md), [`docs/AGENT_PATH_MAP.md`](docs/AGENT_PATH_MAP.md), and [`docs/DESIGN_QUALITY.md`](docs/DESIGN_QUALITY.md).

## 1. Default design path

Start with [the short drawing guide](docs/AGENT_DRAWING.md) and the user's actual requirements. Keep existing work. Read the accepted page and a dense detail if available. Use references only as needed.

- Trace power, enable, reset, boot and the selected interface with `signal --path INPUT --pin REF.PIN`. Preserve branches and distinct nets. Verify MPN, supplier code, physical pin, package, assembly state and board constraints before deciding.
- Choose the composition, orientation and all wire vertices yourself. Probe `draw-sch --design design.json --geometry`, write to a fresh directory with `--out`, and use `--base` when redrawing the same circuit. Compact Chinese carbon-a4 pages, black SHORT_DASH partitions, 10-unit gaps, left-to-right flow. Never copy coordinates from a sample. Wire directly inside each dashed module box; NEVER pierce black SHORT_DASH borders with long wires (decouple cross-module same-sheet signals with short outward semantic net labels via `sch-compose` `modules`/`cross_module_net_labels:true`; OPC cross-sheet only) and NEVER wrap dual-row connectors/ESDs in concentric wire loops (fan out left/right separately).
- After full schematic acceptance AND user approval, follow the **"70% placement, 30% routing" IPC-7351 placement discipline**: keep same-side SMD parts `>= 12 mil` apart (`< 8 mil` brick-wall error), reserve `>= 28 mil` via streets between passive rows, keep both faces `>= 55 mil` clear of M2–M4 mounting-hole outer rings (`P21` hard floor `50 mil`), and keep silkscreen `0` overlap / `0` over-body; use `pcb-ruler place_array` for explicit neat rows/grids with live board obstacle & M3 keepout verification. Choose placements, angles, layers, turns and vias yourself via `draw-pcb` on new copies (`follow_silk: true` only when translating moved parts' silkscreen). **NEVER hand-roll `heapq`/A* grid pathfinders in board-level scripts**: draft multi-line buses, multi-pair differential highways, decoupling fanouts, shielding via fences, and trace smoothing strictly via `pcb-ruler` (`place_array` / `bundle_inspect` → `diff_bundle` / `bus_river` / `power_fanout` / `via_fence` → `gloss` → `pcb-audit` P20/P21 check + HD visual inspection). Reopen, inspect `signal --views`, measure and check DRC, power, return paths and timing. Revert by returning to the parent copy.

## 2. Four Universal Physical & Safety Bottom Lines

1. **No automatic design**. Do not invoke automatic placement, routing, path search, optimization or repair, including the legacy in-house engines, and **never write ad-hoc `heapq`/A* grid routers in board scripts**. Legacy examples, test suites and capability lists do not override this. Native client operations need permission. No upload, order or publication by default.
2. **Real Library Pins, Honest Facts & Freshness**: Never fabricate pins, footprints, coordinates, DRC, or solver numbers. Verify parts via `SYS_LIB` / `lcsc-pins` (no `C99*` codes). Mark unexecuted checks `UNMEASURED`. Cross-version runs must start fresh (`agent_build_manifest.json` + `tapeout-signoff`).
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
