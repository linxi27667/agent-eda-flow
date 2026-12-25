# Agent Instructions (`agent-eda-flow`)

Minimal physical & repository ground rules. Full architecture, historical notes, and board-specific playbooks live on demand in [`docs/REFERENCE_AND_HISTORY.md`](docs/REFERENCE_AND_HISTORY.md), [`docs/AGENT_PATH_MAP.md`](docs/AGENT_PATH_MAP.md), and [`docs/DESIGN_QUALITY.md`](docs/DESIGN_QUALITY.md).

## 1. Four Universal Physical & Safety Bottom Lines

1. **No Auto-Place / Auto-Route (Native OR External)**: Never call `pcb_Document.autoRouting`, `--engine client`, built-in auto-placement, or external autorouters (`Freerouting` / `Fastroute` / Specctra autorouting). Use the EasyEDA Desktop Client only for `SYS_LIB` introspection, native DRC (`client-verify`), screenshots, and official Gerber/BOM/CPL export. Route exclusively with the pure in-house `builtin` engine (`bga_fanout` + `hs_router` + N-layer 45° Steiner PathFinder + multi-layer fine-grid rescue) or AI-authored explicit tracks.
2. **Real Library Pins, Honest Facts & Fresh Provenance**: Never fabricate pins, footprints, coordinates, DRC results, or solver numbers. Verify parts via `SYS_LIB` / `lcsc-pins` (avoid `C99*` private codes). Label anything not actually executed or measured as `UNMEASURED`. Cross-version runs must start from a fresh directory (`agent_build_manifest.json` enforces freshness; `tapeout-signoff` blocks stale artifacts unless `--allow-stale`).
3. **Hard Physical, Fabrication & Visual Gates (Do Not Weaken)**:
   - Schematic: `ERC 0/0`, `pinmux`/`physics` PASS, native `sch-drc 0/0/0`, `sch-audit --strict-opc --strict-visual` (`docType 25` OPCs only, zero boxy `Netport`, zero collisions/overlaps/wire-text hits), and zoomed-crop visual inspection before delivery or PCB handoff.
   - PCB: `P0_UNROUTED_NET` == 0 and `P1–P17` hard gates enforced (`P4` solder-mask dam & non-BGA SMD via-in-pad stay strictly active; `6L+` legal 2D BGA VIPPO only; `P16` ST AN2867 inline crystal sandwich; `P17` rebuilt `POURED` copper-island fragmentation).
4. **Clean-Room Hygiene & Safe Repo Discipline**: Never commit `.epro2`, `.easyeda/`, secrets, employer identifiers, or private local paths. Never run `git add -A`, never touch unrelated dirty files, and never kill `lceda-pro.exe`.

## 2. Module Map (`src/agent_eda_flow/`)

| Layer | Key Modules |
| :--- | :--- |
| **CLI / MCP / Runtime** | `cli.py`, `mcp_server.py` (`53` tools), `agent_runtime.py`, `studio_*`, `mcp_installer.py` |
| **Prep & Catalog** | `workflow_compiler.py`, `env_paths.py`, `spec_gate.py`, `parts_catalog.py`, `eda_client_bridge.py`, `si_pi_engine.py` |
| **Schematic** | `sch_builder.py`, `sch_topology_layout.py`, `carbon_decomposer.py`, `carbon_topologies.py`, `sch_engine.py`, `power_graph.py`, `blocks.py`, `module_contracts.py`, `mcu_pinmux_validator.py`, `audit.py`, `physics_solver.py`, `spice_gen.py`, `spice_verify.py` |
| **Layout & Pin Swap** | `board_plan.py`, `pin_swap.py`, `pcb_placer.py`, `pcb_macros.py` |
| **Routing & High-Speed** | `pcb_router.py`, `bga_fanout.py`, `hs_router.py`, `river_router.py`, `master_rules.py`, `specctra_dsn.py`, `pcb_inspector.py` |
| **Master Rules & Rivers** | `master_rules.py` (`2L–12L` profiles & TaishanPi aesthetics scorer) + `river_router.py` (topology-first parallel bus ribbons & zero-gap rubber-band glosser) |
| **Audit & Sign-Off** | `pcb_audit.py`, `signoff_engine.py`, `tapeout_signoff.py`, `quality_gate.py`, `provenance.py`, `native_board.py`, `diff_engine.py`, `lens.py`, `ibom.py`, `handoff.py` |
| **Core I/O & Extension** | `eprj3_parser.py`, `pcb_writer.py`, `eprj3_bridge.py`, `bom_optimizer.py`, `extension/` + `scripts/build_extension.py` |

## 3. Mandatory Verification Before Commit

```bash
uv run ruff check src tests evals scripts
uv run python scripts/build_extension.py
node scripts/check-ui-slop.cjs --offline-strict extension/iframe
uv run python -c "from agent_eda_flow import mcp_server; assert len(mcp_server.TOOLS) == 53"
uv run pytest -q
```
