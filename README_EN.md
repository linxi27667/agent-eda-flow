# agent-eda-flow

[![CI](https://github.com/linxi27667/agent-eda-flow/actions/workflows/ci.yml/badge.svg)](https://github.com/linxi27667/agent-eda-flow/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)
[![EasyEDA eprj3](https://img.shields.io/badge/EasyEDA_Pro-.eprj3_v2.2.11-0066FF.svg)](vendor/easyeda-eprj3)
[![MCP Server](https://img.shields.io/badge/MCP-50_Tools-0F766E.svg)](src/agent_eda_flow/mcp_server.py)

**Agent-native EasyEDA Pro (嘉立创 EDA 专业版) `.eprj3`-first Hardware Engineering & Verification MCP Platform (`v1.5.0`): `100/100` Zero-DRC (`0` errors, `0` warnings, `D012=0`) / Zero-ERC (`0` errors) / Zero-Netlist-Mismatch on 4-layer fine-pitch industrial boards + 2-Pin SMD Solder-Dam Guard + Double-Reload Disk Parity + Progress-First 3-Way Entry (`workflow-check` / `roadmap`) + Strict EasyEDA Native Auto-Place/Auto-Route Ban + Canonical 6-Phase Agent Path (`Phase 0 Spec/Progress/Pins -> Phase 1 Schematic -> Phase 2 Rule-Driven Layout -> Phase 3 Rule-Driven Routing -> Phase 4 Silkscreen -> Phase 5 Final Layout Fine-Tune, Pour, DRC/LVS & Handoff`), LCSC `SYS_LIB` component search, authentic datasheet pinout introspection & live out-of-catalog `SYS_LIB` auto-hydration cache (`parts` / `lcsc-pins` / `sch-build`), Agent-authored structured multi-sheet Bento schematic synthesis & zero-drift incremental ECO patching (`sch-patch`), MCU peripheral & PinMux/AF legality validator (`pinmux-check`), 24 verified industrial & IoT circuit blocks, V4 schematic Bento/layout-panel/4-color textbook annotation engine, ST `AN2867` crystal $g_{m,\text{crit}}$ & internal-LDO physics solver, 17-stackup SI/PI field solver, industrial sub-circuit macro placement (`Buck` / `INA226` Kelvin / horizontal LV->HV relay column / mid-left SWD/UART zone / `M3 145 mil` keepout / `105 mil` MCU fanout moat / `25 mil` passive alignment), pre-route 4-layer belly-first plane fanout + PAVA `45°` escape + 8-pass PathFinder + octilinear `7.5 mil` zero-short rescue achieving `100%` zero-airwire 4-layer routing (`builtin / freerouting / hybrid`), always-on `S2.5` 3D Copper LVS & 4-source Gerber/Drill/BOM/CPL physical tapeout sign-off, native EasyEDA Pro `pcb-drc` & fab export (`client-verify --pcb-drc --export-fab`), cross-agent `mcp-install` (`workbuddy / cursor / claude / codex / antigravity`) & 50-tool stdio MCP Server**.

**100% offline-ready & dual-mode**: works with an external Knowledge Base / Skills or standalone purely from this repository's [Agent Path Map](docs/AGENT_PATH_MAP.md), [`AGENTS.md`](AGENTS.md), and [`skills/agent-eda-flow/`](skills/agent-eda-flow/SKILL.md). Reads and writes V4 `.eprj3` folders and `.epro2` archives directly in `<0.5s`, and integrates `Freerouting 2.5.0`, `ngspice`, and `lceda-pro` Desktop CLI V4.1.94+ exclusively for headless DRC, PNG rendering, and Gerber/BOM/CPL export (native client auto-place/auto-route is strictly forbidden).

Part of the `agent-*` cross-surface & hardware-to-firmware automation suite:
- **`agent-eda-flow`** — `.eprj3`-first schematic synthesis, JLCPCB SI/PI field solver, pin-rotation SA placement, Steiner `45°` A* & Specctra/Freerouting routing + diff length tuning, SPICE `.cir` export, reverse physics/ESD, JLCPCB SMT optimizer, standalone iBOM, 10-gate PCB auditor, PR diff & MCU handoff
- [`agent-mcu-flow`](https://github.com/linxi27667/agent-mcu-flow) — Multi-MCU firmware, CubeMX/CMSIS-SVD/ELF gates & declarative HIL closed-loop automation
- [`agent-browser-bridge`](https://github.com/linxi27667/agent-browser-bridge) — Browser CDP & semantic snapshot automation
- [`agent-desktop`](https://github.com/linxi27667/agent-desktop) — Windows UIA/vision desktop automation
- [`agent-mobile-auto`](https://github.com/linxi27667/agent-mobile-auto) — Android/iOS mobile automation

---

## Canonical 6-Phase Agent Path & Codebase Map (`47 CLI` · `50 MCP`)

See the full module-to-phase coding blueprint in [`docs/AGENT_PATH_MAP.md`](docs/AGENT_PATH_MAP.md) or run `uv run agent-eda roadmap` (`eda_get_roadmap`).

```mermaid
flowchart TD
    S["Start: agent-eda roadmap --path PROJ / eda_workflow_check"] --> KB{"External KB Available?"}
    KB -- "Yes" --> KBY["Load KB + skills/agent-eda-flow/references/"]
    KB -- "No" --> KBN["Use Repo Docs + board-plan.json + lcsc-pins Only"]
    KBY --> E{"Check Project Progress?"}
    KBN --> E
    E -- "From Zero" --> P0["Phase 0: 5-Table Freeze, LCSC Pin Hydration & Stackup SI"] --> P1["Phase 1: Draw Schematic First (sch-build -> pinmux-check -> sch-patch -> native sch-drc)"]
    E -- "Already Has Schematic" --> S1["Verify Existing Schematic Only (pinmux-check / audit / physics) -> Skip Rebuild"]
    E -- "Partial PCB" --> RS["Jump Straight to Blocking Stage (S2..S8)"]
    P1 --> P2["Phase 2: Rule-Driven Layout (plan-init -> pin-swap -> pcb-place --plan -> crystal-macro -> keepout-gen)"]
    S1 --> P2
    RS --> P2
    P2 --> P3["Phase 3: Rule-Driven Routing (route-plan -> pcb-route builtin/freerouting/hybrid | NO client autoroute)"]
    P3 --> P4["Phase 4: Silkscreen Placement (pcb-silk --style on-body-tight, Rule #7 attribution lock)"]
    P4 --> P5["Phase 5: Final Layout Micro-Adjust -> pcb-pour -> ground-stitch -> client-verify --pcb-drc --export-fab -> tapeout-signoff -> handoff"]
```

---

## Core Capabilities (`v1.5.0` · 47 CLI Subcommands · 50 MCP Tools)

| Engine / CLI | What It Solves (Phase 0 -> 1 -> 2 -> 3 -> 4 -> 5 End-to-End Closed Loop) |
| :--- | :--- |
| **`agent-eda roadmap` / `workflow-check`** | **Canonical 6-Phase Path & Dual-Mode Enforcer**: returns KB vs project-only routing, enforces the hard ban on EasyEDA native auto-place/auto-route, and reports exact next phase gates (`S0..S8`). |
| **`agent-eda parts` / `lcsc-pins` / `sch-build` / `sch-patch`** | **Authentic `SYS_LIB` Pinout Lookup, Live Out-of-Catalog Hydration, Bento Schematic Synthesis & Zero-Drift ECO**: queries 44 curated parts + live LCSC hydration cache (`40/40` `OpenPLC-H750` `uuid_hydrated`), synthesizes multi-sheet schematics, and verifies MCU PinMux/AF/`VCAP` rules via `pinmux-check`. |
| **`agent-eda impedance` / `pi-audit`** | **JLCPCB Stackup EM Field Solver & IPC-2152 Power-Integrity Auditor**: closed-form Polar-aligned `50Ω` Microstrip/CPWG, `90Ω` USB 2.0 diff, and `100Ω` ETH/CAN diff solver across `17` JLCPCB stackups + `IPC-2152` trace ampacity, $\Delta T$, and IR-drop detector. |
| **`agent-eda pcb-place` / `crystal-macro` / `keepout-gen`** | **Industrial Macro Auto-Placer + `ST AN2867` Crystal Keepout + `220VAC` Milled Slots**: aligns `Buck`/`INA226`/LV->HV relay columns, builds `105 mil` MCU fanout moats & `25 mil` passive alignment, and prevents `L2_GND` cuts. |
| **`agent-eda pcb-route` / `pcb-silk` / `pcb-pour` / `ground-stitch`** | **Pre-Route Belly-First Plane Fanout + PAVA `45°` Escape + PathFinder + `7.5 mil` Rescue (`100%` Zero-Airwire 4L)**: routes via `builtin` / `freerouting` / `hybrid` (no client autoroute), locks `on-body-tight` silkscreen, pours 4L `SIGNAL+POUR`, and stitches ground planes. |
| **`agent-eda client-verify` / `tapeout-signoff` / `handoff`** | **Native EasyEDA `sch-drc` / `pcb-drc`, `S2.5` 3D Copper LVS & Bidirectional `agent-mcu-flow` C11 Handoff**: exports production Gerber/Drill/BOM/CPL packages and proves schematic-to-Gerber physical equivalence without fake `PASS` states. |

---

## Quick Start (`Phase 0 -> Phase 5`)

```bash
uv sync --extra dev

# Phase 0: Inspect canonical roadmap, solve stackup widths & query authentic LCSC pins
uv run agent-eda roadmap
uv run agent-eda impedance --stackup JLC04161H-7628
uv run agent-eda lcsc-pins C404010

# Phase 1: Synthesize schematic -> check MCU PinMux -> run native schematic DRC
uv run agent-eda sch-build     --spec ./agent_topology.json --out-dir ./my_board
uv run agent-eda pinmux-check  --project ./my_board

# Phase 2 -> Phase 4: Plan -> Rule-driven Layout -> Rule-driven Route -> Silkscreen
uv run agent-eda plan-init  --path ./my_board --stackup JLC04161H-7628 --out-plan ./board-plan.json
uv run agent-eda pcb-place  --path ./my_board --plan ./board-plan.json
uv run agent-eda pcb-route  --path ./my_board --engine builtin --stackup JLC04161H-7628
uv run agent-eda pcb-silk   --path ./my_board --style on-body-tight

# Phase 5: Review, pour, native DRC/fab export, S2.5 4-source tapeout sign-off & 50-tool MCP server
uv run agent-eda review          --path ./my_board --out-dir ./review_bundle
uv run agent-eda client-verify   --path ./my_board --pcb-drc --export-fab ./fab
uv run agent-eda tapeout-signoff --path ./my_board --fab-dir ./fab --require-full-fab
uv run agent-eda mcp
```

---

## MCP Server (`agent-eda mcp`, 50 Tools)

Starts with `eda_get_roadmap` + `eda_detect_env`, covering all 6 phases across schematic synthesis (`eda_parts_search`, `eda_lcsc_pins`, `eda_sch_build`, `eda_sch_patch`, `eda_pinmux_check`), rule-driven placement/routing/silkscreen (`eda_plan_init`, `eda_pcb_place`, `eda_pcb_route`, `eda_pcb_silk_align`), and physical sign-off (`eda_pcb_pour`, `eda_client_verify`, `eda_tapeout_signoff`, `eda_export_handoff`). See [`docs/AGENT_PATH_MAP.md`](docs/AGENT_PATH_MAP.md) for the complete 43-module & 50-tool reference.
