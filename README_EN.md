# agent-eda-flow

[![CI](https://github.com/linxi27667/agent-eda-flow/actions/workflows/ci.yml/badge.svg)](https://github.com/linxi27667/agent-eda-flow/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)
[![EasyEDA eprj3](https://img.shields.io/badge/EasyEDA_Pro-.eprj3_v2.2.11-0066FF.svg)](vendor/easyeda-eprj3)
[![MCP Server](https://img.shields.io/badge/MCP-49_Tools-0F766E.svg)](src/agent_eda_flow/mcp_server.py)

**Agent-native EasyEDA Pro (嘉立创 EDA 专业版) `.eprj3`-first Hardware Engineering & Verification MCP Platform (`v1.2.0`): LCSC `SYS_LIB` component search, authentic datasheet pinout introspection & live out-of-catalog `SYS_LIB` auto-hydration cache (`parts` / `lcsc-pins` / `sch-build`), Agent-authored structured multi-sheet Bento schematic synthesis & zero-drift incremental ECO patching (`sch-patch`), MCU peripheral & PinMux/AF legality validator (`pinmux-check`), 24 verified industrial & IoT circuit blocks, V4 schematic Bento/layout-panel/4-color textbook annotation engine, ST `AN2867` crystal $g_{m,\text{crit}}$ & internal-LDO physics solver, 17-stackup SI/PI field solver, industrial sub-circuit macro placement (`Buck` / `INA226` Kelvin / horizontal LV->HV relay column / `105 mil` MCU fanout moat / `25 mil` passive alignment), pre-route 4-layer belly-first plane fanout + PAVA `45°` escape + 8-pass PathFinder + `7.5 mil` zero-short rescue achieving `100%` zero-airwire 4-layer routing (`builtin / freerouting / client / hybrid`), always-on `S2.5` 3D Copper LVS & 4-source Gerber/Drill/BOM/CPL physical tapeout sign-off, native EasyEDA Pro `pcb-drc` & fab export (`client-verify --pcb-drc --export-fab`), cross-agent `mcp-install` (`workbuddy / cursor / claude / codex / antigravity`) & 49-tool stdio MCP Server**.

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
├── examples/
│   ├── case1-555-typec-breath-led/          # Open .eprj3 benchmark 1: 1-click auto-layout -> 100/100 DRC
│   ├── case2-4layer-mcu-emc-audit/          # Open .eprj3 benchmark 2: faulty vs fixed 4-layer EMC/DFM & BOM cost
│   ├── case3-industrial-io-spice-handoff/   # Open .eprj3 benchmark 3: SPICE .cir, PR copper diff & C11 handoff
│   └── stm32f407-industrial-4g/
├── skills/agent-eda-flow/
│   ├── SKILL.md                             # Progressive-disclosure AI Agent Skill & 16 hardware/EMC redlines
│   └── references/                          # 13 battle-tested schematic & 4-layer EMC layout/routing manuals
│       ├── sch-00..sch-06-*.md              # Datasheet-to-schematic SOP, Bento frames, 4-pin crystal, EMC review, LCSC & pitfalls
│       └── pcb-01..pcb-06-*.md              # 4-layer stackup, MCU 4-edge pin-swap, AN2867 L2_GND, 50Ω CPWG, 220VAC slots & 33 pitfalls
└── tests/
    ├── test_agent_eda_flow.py
    └── test_competition_cases.py
```

---

## Open-Source Hardware Engineering & 4-Layer EMC Playbook (13 Battle-Tested Guides)

In addition to the executable Python/Node engines, [`skills/agent-eda-flow/`](skills/agent-eda-flow/SKILL.md) ships **13 comprehensive, production-proven hardware engineering & EasyEDA Pro automation manuals** distilled from zero-DRC 450+ component 4-layer industrial controller boards (`STM32F407 + 4G/GNSS + 100M Ethernet + NFC + Optocouplers + 24V High-Side PMOS + 220VAC Relays`) — ready for both human engineers and AI coding agents:

- **Master Skill Entry**: [`skills/agent-eda-flow/SKILL.md`](skills/agent-eda-flow/SKILL.md)
- **Schematic Design, Standardization & Automation (`7` Guides)**:
  - [`sch-00` From-Zero Peripheral Circuit Derivation & 10-Stage Schematic SOP](skills/agent-eda-flow/references/sch-00-peripheral-design-and-schematic-sop.md)
  - [`sch-01` Connection Self-Healing, `>>-` OPC Truth Table, `wire_4pin_crystal` & Zero-Overflow Bento Frames](skills/agent-eda-flow/references/sch-01-v4-batch-sdk-crystal-and-bento-frames.md)
  - [`sch-02` 7 Schematic Layout Rules, Bento Tiling Math & Planar QFN/LQFP Fan-Out](skills/agent-eda-flow/references/sch-02-bento-layout-style-and-zero-overlap.md)
  - [`sch-03` Production EMC (`GB/T 17626`) & DFM Schematic Review Checklist](skills/agent-eda-flow/references/sch-03-industrial-emc-dfm-review-checklist.md)
  - [`sch-04` JLCPCB LCSC Part Standardization, Zero-Warning DNP & Pin/Pad Polarity Verification](skills/agent-eda-flow/references/sch-04-lcsc-standardization-and-pin-verification.md)
  - [`sch-05` Off-Sheet Right-Side Red/Black PCB Layout Callout Panel Specification](skills/agent-eda-flow/references/sch-05-offsheet-pcb-layout-callout-panel.md)
  - [`sch-06` 13 Real-World EasyEDA Pro Schematic, 4-Edge Pin-Swap & PCB Sync Pitfalls](skills/agent-eda-flow/references/sch-06-easyeda-schematic-and-sync-pitfalls.md)
- **4-Layer PCB Stackup, EMC Placement, Hybrid Routing & Sign-Off (`6` Guides)**:
  - [`pcb-01` 4-Layer `SIGNAL+POUR` Stackup, 7-Zone Floorplanning & MCU 4-Edge Zero-Crossing Pin-Swap](skills/agent-eda-flow/references/pcb-01-4layer-stackup-zoning-and-mcu-pinswap.md)
  - [`pcb-02` ST `AN2867` Crystal & TI `SLVA477` Inductor Keepouts (Solid `L2_GND` Faraday Shielding)](skills/agent-eda-flow/references/pcb-02-an2867-crystal-and-buck-inductor-keepouts.md)
  - [`pcb-03` Controlled-Impedance Diff Pairs, RMII Source Damping & Zero-Stub `50Ω` CPWG RF Routing](skills/agent-eda-flow/references/pcb-03-highspeed-diff-rmii-rf-50ohm-cpwg.md)
  - [`pcb-04` Industrial `24V` Surge Chains, `220VAC` `pcb slot` Creepage & Shared-GND Optocoupler Return Rules](skills/agent-eda-flow/references/pcb-04-industrial-surge-220vac-creepage-and-opto.md)
  - [`pcb-05` Automated PCB Keepout `Region` Recipes & 3-Theorem Offline Silkscreen Solver](skills/agent-eda-flow/references/pcb-05-automated-pcb-keepouts-and-silkscreen.md)
  - [`pcb-06` 4-Layer EMC Critical-First Hybrid Routing, Inclusive Dog-Bone Fanout & 33 Production Pitfalls](skills/agent-eda-flow/references/pcb-06-4layer-emc-routing-pours-and-zero-drc.md)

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
