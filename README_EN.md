# agent-eda-flow

[![CI](https://github.com/linxi27667/agent-eda-flow/actions/workflows/ci.yml/badge.svg)](https://github.com/linxi27667/agent-eda-flow/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)
[![EasyEDA eprj3](https://img.shields.io/badge/EasyEDA_Pro-.eprj3_v2.2.11-0066FF.svg)](vendor/easyeda-eprj3)
[![MCP Server](https://img.shields.io/badge/MCP-27_Tools-0F766E.svg)](src/agent_eda_flow/mcp_server.py)

**AI-native EasyEDA Pro (嘉立创 EDA 专业版) `.eprj3`-first frontier hardware engineering, SI/PI field solver, pin-rotation auto-placer, Steiner/Freerouting PCB router, SPICE deck generator & 10-gate verification platform (`v0.5.0`)** — supporting **both One-Click Autonomous Layout Compilation (`auto-layout`) AND Human-in-the-Loop Red-Circle Sign-Off**.

**100% offline-ready, zero runtime `pip` or `npm` dependencies** (reads and writes V4 `.eprj3` folders and `.epro2` archives directly in `<0.5s` without browser WebSocket timeouts; automatically unlocks headless `Freerouting 2.5.0` / `Fastroute`, `ngspice`, and `lceda-pro` / `easyeda-pro` Desktop CLI V4.1.94–4.1.118+ when installed).

Part of the `agent-*` cross-surface & hardware-to-firmware automation suite:
- **`agent-eda-flow`** — `.eprj3`-first schematic synthesis, JLCPCB SI/PI field solver, pin-rotation SA placement, Steiner `45°` A* & Specctra/Freerouting routing + diff length tuning, SPICE `.cir` export, reverse physics/ESD, JLCPCB SMT optimizer, standalone iBOM, 10-gate PCB auditor, PR diff & MCU handoff
- [`agent-mcu-flow`](https://github.com/linxi27667/agent-mcu-flow) — Multi-MCU firmware, CubeMX/CMSIS-SVD/ELF gates & declarative HIL closed-loop automation
- [`agent-browser-bridge`](https://github.com/linxi27667/agent-browser-bridge) — Browser CDP & semantic snapshot automation
- [`agent-desktop`](https://github.com/linxi27667/agent-desktop) — Windows UIA/vision desktop automation
- [`agent-mobile-auto`](https://github.com/linxi27667/agent-mobile-auto) — Android/iOS mobile automation

---

## Core Capabilities (`v0.5.0` · 25 CLI Subcommands · 27 MCP Tools)

| Engine / CLI | What It Solves (Frontier Schematic -> SI/PI -> Place -> Route -> SPICE -> Audit -> Manufacture) |
| :--- | :--- |
| **`agent-eda auto-layout`** | **One-Click Closed-Loop Autonomous Layout Compiler**: runs `Stackup SI Profile -> Pin-Rotation SA Place + Inline TVS -> Steiner/Freerouting Route + 135° Diff Tuning -> Post-Route Dog-Bone & POUR -> 8-Slot Silkscreen -> 10-Gate + IPC-2152 PI + Official eprj3 100/100 DRC` in one command! |
| **`agent-eda impedance` / `pi-audit`** | **JLCPCB Stackup EM Field Solver & IPC-2152 Power-Integrity Auditor**: closed-form Polar-aligned `50Ω` Microstrip/CPWG, `90Ω` USB 2.0 diff, and `100Ω` ETH/CAN diff solver across `JLC04161H-7628`, `3313`, `1080`, `2L-1.6MM`, `6L-3313` + `IPC-2152` trace ampacity, $\Delta T$, and routed PCB power-rail IR-drop ($\Delta V$) bottleneck detector. |
| **`agent-eda pcb-place`** | **Pin-Rotation-Aware (`0°/90°/180°/270°`) SA Auto-Placer + Inline Surge Chains**: binds `VCAP`/crystals/decaps `<160 mil` to IC pins, enforces collinear `Connector -> Fuse/TVS -> IC` zero-stub surge clamping, untangles crossed 2-pin entries via `180°` flip sweep, isolates `220VAC` `>=130 mil`, and writes `L1` `AN2867` keepouts without cutting `L2_GND`. |
| **`agent-eda pcb-route`** | **Steiner Multi-Source `45°` A\* + `135°` Diff Trombone Length Tuning + `Freerouting 2.5.0`**: stackup-driven RF/diff widths, multi-source Steiner T-taps, width-aware clearance halos, `90° -> 45°` mitered corner chamfering, `<=20 mil` skew `135°` trapezoid diff tuning, and Specctra `.dsn/.ses` (`dsn-export` / `ses-import`). |
| **`agent-eda spice`** | **Direct Schematic -> `ngspice` / LTspice `.cir` Simulation Deck Generator**: slices local analog filter/divider subcircuits (`--focus-net`, BFS radius `hops=2`), synthesizes DC supply rails & AC sweep sources, models ferrite beads (`600Ω@100MHz`) & Schottky/TVS diodes, and prevents singular `0Ω` matrices. |
| **`agent-eda review` / `physics` / `bom-optimize`** | **Context-Economic 1-Shot Executive Snapshot + Reverse `FB/ADJ`/ADC/ESD Physics + `¥20/Extended Part` JLCPCB Basic-Swap Optimizer**. |
| **`agent-eda pcb-audit` / `ibom` / `diff` / `handoff`** | **10-Gate Red-Circle SVG Auditor + Zero-CDN Offline `ibom.html` + Git PR Red/Green Copper Diff SVG + `agent-mcu-flow` C11 Handoff**. |

---

## Architecture (`v0.5.0`)

```text
agent-eda-flow/
├── src/agent_eda_flow/
│   ├── cli.py                   # Unified `agent-eda` CLI (25 subcommands)
│   ├── auto_layout.py           # 1-click closed-loop autonomous layout & 100/100 DRC sign-off compiler
│   ├── si_pi_engine.py          # JLCPCB 7628/3313/1080 EM impedance solver + IPC-2152 ampacity & PCB IR-drop auditor
│   ├── spice_gen.py             # Direct `.eprj3/.epro2/.enet` -> `ngspice`/LTspice `.cir` simulation deck generator
│   ├── pcb_writer.py            # Pure-Python V4 `.epcb2` & `.epro2` direct offline transaction writer (<0.3s)
│   ├── pcb_placer.py            # Pin-rotation SA placer + inline TVS chains + AN2867/220VAC keepouts + silkscreen solver
│   ├── pcb_router.py            # Steiner 45° A* + halo clearance + 45° chamfer + 135° diff length tuning + Dog-Bone/POUR
│   ├── specctra_dsn.py          # Universal Specctra `.dsn` exporter, `.ses` importer & headless Freerouting 2.5.0 runner
│   ├── review_runner.py         # Context-economic 1-shot full hardware review (`review` / `eda_review_snapshot`)
│   ├── eprj3_parser.py          # Pure-Python V4 eventual-consistency parser for `.eprj3` folders & `.epro2` archives
│   ├── physics_solver.py        # Reverse Buck/LDO Vout, ADC divider safety, RC fc, crystal CL & Connector ESD matrix
│   ├── bom_optimizer.py         # JLCPCB Basic vs Extended (`¥20/part`) SMT feeder cost optimizer (`data/jlcpcb_basic_parts.json`)
│   ├── pcb_audit.py             # 10-gate industrial 4-layer PCB auditor + numbered Red-Circle Callout SVG renderer
│   ├── ibom.py                  # Zero-CDN standalone Interactive HTML BOM & bring-up oscilloscope probe workbench
│   ├── diff_engine.py           # Hardware Git PR netlist/BOM/layout diff + Red/Green visual PCB diff SVG
│   ├── lib_builder.py           # Validated Datasheet JSON -> `.eprj3` custom Symbol & Footprint stager
│   ├── env_paths.py             # Cross-platform `lceda-pro`/`easyeda-pro` Desktop CLI + JDK 21+/Freerouting detector
│   ├── eprj3_bridge.py          # Node bridge to vendored `easyeda-eprj3@2.2.11` + Block -> `design.json` exporter
│   ├── spec_gate.py             # Phase-0 5-table hardware Datasheet & thermal/surge freeze gate
│   ├── blocks.py                # 13 production-verified EMC industrial & IoT circuit blocks (`data/industrial_blocks.json`)
│   ├── audit.py                 # Electrical netlist auditor (single-pin, stealth shorts, surge derating, OpAmp & BOM LCSC)
│   ├── handoff.py               # Direct `.eprj3 / .epro2 / .enet` -> `hardware_spec.json` + C11 `board_pins.h` + `pcb_constraints.json`
│   └── mcp_server.py            # Zero-dependency 27-tool JSON-RPC stdio MCP server
├── vendor/
│   ├── easyeda-eprj3/           # Official MIT `easyeda/easyeda-eprj3-skill@2.2.11` (headless V4.1.94+ `eda.js` + offline gates)
│   └── easyeda-format/          # Official MIT `easyeda/easyeda-format-skill` V4 JSON Schemas & validator
├── examples/stm32f407-industrial-4g/
├── skills/agent-eda-flow/SKILL.md
└── tests/test_agent_eda_flow.py
```

---

## Quick Start (One-Click Autonomous Compile, SI/PI, SPICE & Audit)

```bash
uv sync --extra dev

# 1. Solve exact controlled-impedance trace widths on JLCPCB 7628 vs 3313 4-layer stackups
uv run agent-eda impedance --stackup JLC04161H-7628
uv run agent-eda impedance --stackup JLC04161H-3313

# 2. One-Click Autonomous Layout Compiler (SI Profile -> SA Place -> Steiner Route -> Pour -> Silk -> 100/100 DRC)
uv run agent-eda auto-layout --path ./my_board --stackup JLC04161H-7628 --svg ./audit.svg --ibom ./ibom.html

# 3. Export focused SPICE .cir simulation deck & run IPC-2152 Power-Integrity / IR-Drop audit
uv run agent-eda spice    --project ./my_board --focus-net MCU_ADC0 --out ./adc_filter.cir
uv run agent-eda pi-audit --path ./my_board --width 24 --length 1500 --current 2.0

# 4. One-shot full-board executive review (Netlist + Physics/ESD + BOM Cost + 10-Gate PCB + PI + SVG + iBOM)
uv run agent-eda review --path ./my_board --out-dir ./review_bundle

# 5. Start 27-tool zero-dependency stdio MCP server
uv run agent-eda mcp
```

---

## MCP Server Tools (`agent-eda mcp`, 27 Tools)

`eda_detect_env` · `eda_init_workspace` · `eda_spec_check` · `eda_blocks_list` · `eda_block_show` · `eda_block_instantiate` · `eda_block_to_eprj3` · `eda_pcb_place` · `eda_pcb_route` · `eda_auto_layout` · `eda_pcb_pour_and_fanout` · `eda_pcb_silk_align` · `eda_dsn_export` · `eda_ses_import` · `eda_calc_impedance` · `eda_audit_power_integrity` · `eda_export_spice` · `eda_audit_netlist` · `eda_solve_physics` · `eda_bom_optimize` · `eda_pcb_audit` · `eda_export_ibom` · `eda_diff_revisions` · `eda_build_custom_part` · `eda_review_snapshot` · `eda_eprj3_gates` · `eda_export_handoff`
