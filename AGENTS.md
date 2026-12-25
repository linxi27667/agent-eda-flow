# Agent Instructions (`agent-eda-flow` v5.2)

Minimal ground rules. Full docs & playbooks live in [`docs/REFERENCE_AND_HISTORY.md`](docs/REFERENCE_AND_HISTORY.md), [`docs/AGENT_PATH_MAP.md`](docs/AGENT_PATH_MAP.md), and [`docs/DESIGN_QUALITY.md`](docs/DESIGN_QUALITY.md).

## 1. Unchained Commercial Engineering Freedom (`v5.2`)

You have **full creative & engineering freedom** to build real commercial hardware—never default to loose rectangles or sparse spacing:
- **Custom Outlines & Cutouts**: Author arbitrary non-rectangular, notched, L/T/round, or filleted outlines (`outline_polygon_mm` / `outline_preset`) and internal milled slots (`cutouts_mm`).
- **Commercial Dual-Side Density**: Use `density_mode="commercial"` for tight dual-side packing, flush/overhanging edge I/O (USB-C, HDMI, RJ45, SMA, microSD), and BGA bus rivers (`river_router.py`).
- **Compact LCSC Parts (Batched)**: Prefer modern `0402`/QFN/DFN1006 parts via batched `parts --live --batch` / `lcsc-pins --live --batch`.
- **Pruned Red Outer Copper**: Use `outer_layer_gnd_pour="pruned"` for TaishanPi-grade stitched outer GND copper with `P17=0` (zero dead islands, zero slivers).

## 2. Four Universal Physical & Safety Bottom Lines

1. **No Auto-Place / Auto-Route (Native OR External)**: Never call `pcb_Document.autoRouting`, `--engine client`, built-in auto-placement, or external autorouters (`Freerouting` / `Fastroute` / Specctra). Use EasyEDA Desktop Client only for `SYS_LIB` lookup, native DRC (`client-verify`), screenshots, and official Gerber/BOM/CPL export. Route exclusively with the pure in-house `builtin` engine (`bga_fanout` + `hs_router` + `river_router` + N-layer 45° Steiner PathFinder + fine-grid rescue) or AI-authored tracks.
2. **Real Library Pins, Honest Facts & Freshness**: Never fabricate pins, footprints, coordinates, DRC, or solver numbers. Verify parts via `SYS_LIB` / `lcsc-pins` (no `C99*` codes). Mark unexecuted checks `UNMEASURED`. Cross-version runs must start fresh (`agent_build_manifest.json` + `tapeout-signoff`).
3. **Hard Physical, Fab & Visual Gates (Do Not Weaken)**:
   - Schematic: `ERC 0/0`, `pinmux`/`physics` PASS, native `sch-drc 0/0/0`, `sch-audit --strict-opc --strict-visual` (`docType 25` OPCs, zero `Netport`, zero collisions/wire-text hits), plus zoomed visual checks.
   - PCB: `P0_UNROUTED_NET == 0` and `P1–P18` enforced (`P1` isolation & `P1_DOMAIN_VIA_LEAK`, `P3` via/footprint-via min OD, `P4` solder-mask dam & non-BGA SMD via-in-pad; `6L+` legal 2D BGA VIPPO only; `P16` ST AN2867 crystal sandwich; `P17` pruned islands & split-pour boundary pinch).
4. **Clean-Room & Repo Hygiene**: Never commit `.epro2`, `.easyeda/`, secrets, employer strings, or private paths. Never run `git add -A`, touch unrelated files, or kill `lceda-pro.exe`.

## 3. Module Map (`src/agent_eda_flow/`)

| Layer | Key Modules |
| :--- | :--- |
| **CLI / MCP / Runtime** | `cli.py`, `mcp_server.py` (`53` tools), `agent_runtime.py`, `studio_*`, `mcp_installer.py` |
| **Prep & Catalog** | `workflow_compiler.py`, `env_paths.py`, `spec_gate.py`, `parts_catalog.py`, `eda_client_bridge.py`, `si_pi_engine.py` |
| **Schematic** | `sch_builder.py`, `sch_topology_layout.py`, `carbon_decomposer.py`, `carbon_topologies.py`, `sch_engine.py`, `power_graph.py`, `blocks.py`, `module_contracts.py`, `mcu_pinmux_validator.py`, `audit.py`, `physics_solver.py`, `spice_gen.py`, `spice_verify.py` |
| **Layout & Routing** | `board_plan.py`, `pin_swap.py`, `pcb_placer.py`, `pcb_macros.py`, `pcb_router.py`, `bga_fanout.py`, `hs_router.py`, `river_router.py`, `master_rules.py`, `specctra_dsn.py`, `pcb_inspector.py` |
| **Audit & Sign-Off** | `pcb_audit.py`, `signoff_engine.py`, `tapeout_signoff.py`, `artwork_lvs.py`, `copper_geometry.py`, `quality_gate.py`, `provenance.py`, `native_board.py`, `diff_engine.py`, `lens.py`, `ibom.py`, `handoff.py`, `showcase.py` |
| **Core I/O & Ext** | `eprj3_parser.py`, `pcb_writer.py`, `eprj3_bridge.py`, `bom_optimizer.py`, `extension/`, `scripts/build_extension.py` |

## 4. Mandatory Verification Before Commit

```bash
uv run ruff check src tests evals scripts
uv run python scripts/build_extension.py
node scripts/check-ui-slop.cjs --offline-strict extension/iframe
uv run python -c "from agent_eda_flow import mcp_server; assert len(mcp_server.TOOLS) == 53"
uv run pytest -q
```
