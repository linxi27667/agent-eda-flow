# agent-eda-flow

[![CI](https://github.com/linxi27667/agent-eda-flow/actions/workflows/ci.yml/badge.svg)](https://github.com/linxi27667/agent-eda-flow/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)
[![EasyEDA eprj3](https://img.shields.io/badge/EasyEDA_Pro-.eprj3_v2.2.11-0066FF.svg)](vendor/easyeda-eprj3)
[![MCP Server](https://img.shields.io/badge/MCP-23_Tools-0F766E.svg)](src/agent_eda_flow/mcp_server.py)

**AI-native EasyEDA Pro (嘉立创 EDA 专业版) `.eprj3`-first full-stack hardware engineering, auto-placement, hybrid PCB routing & 10-gate verification platform (`v0.4.0`)** — supporting **both Autonomous End-to-End Layout/Routing AND Human-in-the-Loop Red-Circle Verification**.

**100% offline-ready, zero runtime `pip` or `npm` dependencies** (reads and writes V4 `.eprj3` folders and `.epro2` archives directly in `<0.5s` without browser WebSocket timeouts; automatically unlocks headless `Freerouting` / `Fastroute` and `lceda-pro` / `easyeda-pro` Desktop CLI V4.1.94–4.1.118+ when installed).

Part of the `agent-*` cross-surface & hardware-to-firmware automation suite:
- **`agent-eda-flow`** — `.eprj3`-first schematic synthesis, SA auto-placement, `45°` A* & Specctra/Freerouting PCB routing, post-route pour/fanout, reverse physics/ESD, JLCPCB SMT optimizer, standalone iBOM, 10-gate PCB auditor, PR diff & MCU handoff
- [`agent-mcu-flow`](https://github.com/linxi27667/agent-mcu-flow) — Multi-MCU firmware, CubeMX/CMSIS-SVD/ELF gates & declarative HIL closed-loop automation
- [`agent-browser-bridge`](https://github.com/linxi27667/agent-browser-bridge) — Browser CDP & semantic snapshot automation
- [`agent-desktop`](https://github.com/linxi27667/agent-desktop) — Windows UIA/vision desktop automation
- [`agent-mobile-auto`](https://github.com/linxi27667/agent-mobile-auto) — Android/iOS mobile automation

---

## Core Capabilities (`v0.4.0` · 21 CLI Subcommands · 23 MCP Tools)

| Engine / CLI | What It Solves (End-to-End Schematic -> Place -> Route -> Pour -> Audit -> Manufacture) |
| :--- | :--- |
| **`agent-eda pcb-place`** | **Satellite-Bound Simulated-Annealing Auto-Placer**: binds `VCAP`, crystals (`X*` + C0G caps), and `100nF` decaps `<160 mil` to parent IC pins *before* global HPWL annealing, enforces `>=130 mil` `220VAC` HV creepage moats, `0` courtyard overlaps, and auto-generates ST `AN2867` / `SLVA477` `L1` keepouts (never cutting `L2_GND`!). |
| **`agent-eda pcb-route`** | **Dual-Engine 4-Layer Safe PCB Router**: ① **Built-in pure-Python `45°` Octilinear Negotiated-Congestion A\*** (`L1` H-bias + `L4` V-bias, `0` inner-plane cuts, automatic companion `GND` return vias); ② **Headless `Freerouting` / `Fastroute`** via Specctra `.dsn/.ses` (`dsn-export` / `ses-import`). Achieves `100/100` on official `eprj3` DRC! |
| **`agent-eda pcb-pour` / `pcb-silk`** | **Post-Route Inclusive Dog-Bone Fanout, `POUR` & Silkscreen Solver**: places `>=8 mil`-dam Dog-Bone vias *after* signal routing (`0` reflow tombstoning, `0` inner-plane blockage), `2x2` `EP` thermal vias, perimeter `GND` stitch ring, 4-layer positive `POUR` zones, and collision-free `0°` upright silkscreen. |
| **`agent-eda review`** | **Context-Economic 1-Shot Executive Snapshot**: parses `.eprj3` / `.epro2` once (`<1s`) and runs Spec + Netlist + Reverse Physics/ESD + JLCPCB BOM Cost + 10-Gate PCB Audit + emits `pcb_audit.svg` & `ibom.html`. |
| **`agent-eda physics`** | **Reverse Analog/Power Physics & Connector ESD Matrix**: back-solves Buck/LDO `FB/ADJ` $V_{out}$ vs rail voltage, ADC voltage-divider full-scale $V_{adc} \le 3.35\text{V}$ & power, RC $f_c$, crystal $C_L$, and `CN*/J*/USB*` pin-by-pin ESD/TVS/Surge coverage. |
| **`agent-eda bom-optimize`** | **JLCPCB SMT Feeder-Fee (`¥20/Extended Part`) Optimizer**: classifies Basic (`¥0`) vs Extended (`¥20` setup fee) lines, recommends exact `<=0.5%` 1:1 Basic Part `C`-code swaps (preserving precision E96 dividers), plus optional `--live` LCSC stock checks. |
| **`agent-eda pcb-audit` / `ibom` / `diff`** | **10-Gate Red-Circle SVG Auditor + Zero-CDN Offline `ibom.html` + Git PR Red/Green Copper Diff SVG**. |
| **`agent-eda blocks` / `lib-build` / `handoff`** | **13 EMC-Verified Industrial Circuit Blocks + Datasheet Custom Symbol/Footprint Builder + Zero-Typo `agent-mcu-flow` C11 Handoff**. |

---

## Architecture (`v0.4.0`)

```text
agent-eda-flow/
├── src/agent_eda_flow/
│   ├── cli.py                   # Unified `agent-eda` CLI (21 subcommands)
│   ├── pcb_writer.py            # Pure-Python V4 `.epcb2` & `.epro2` direct offline transaction writer (<0.3s)
│   ├── pcb_placer.py            # Satellite-bound SA auto-placer + AN2867/220VAC keepouts + offline silkscreen solver
│   ├── pcb_router.py            # 45° Octilinear Negotiated-Congestion A* router + post-route Dog-Bone & POUR synthesizer
│   ├── specctra_dsn.py          # Universal Specctra `.dsn` exporter, `.ses` importer & headless Freerouting/Fastroute runner
│   ├── review_runner.py         # Context-economic 1-shot full hardware review (`review` / `eda_review_snapshot`)
│   ├── eprj3_parser.py          # Pure-Python V4 eventual-consistency parser for `.eprj3` folders & `.epro2` archives
│   ├── physics_solver.py        # Reverse Buck/LDO Vout, ADC divider safety, RC fc, crystal CL & Connector ESD matrix
│   ├── bom_optimizer.py         # JLCPCB Basic vs Extended (`¥20/part`) SMT feeder cost optimizer (`data/jlcpcb_basic_parts.json`)
│   ├── pcb_audit.py             # 10-gate industrial 4-layer PCB auditor + numbered Red-Circle Callout SVG renderer
│   ├── ibom.py                  # Zero-CDN standalone Interactive HTML BOM & bring-up oscilloscope probe workbench
│   ├── diff_engine.py           # Hardware Git PR netlist/BOM/layout diff + Red/Green visual PCB diff SVG
│   ├── lib_builder.py           # Validated Datasheet JSON -> `.eprj3` custom Symbol & Footprint stager
│   ├── env_paths.py             # Cross-platform `lceda-pro`/`easyeda-pro` Desktop CLI + Java/Freerouting detector
│   ├── eprj3_bridge.py          # Node bridge to vendored `easyeda-eprj3@2.2.11` + Block -> `design.json` exporter
│   ├── spec_gate.py             # Phase-0 5-table hardware Datasheet & thermal/surge freeze gate
│   ├── blocks.py                # 13 production-verified EMC industrial & IoT circuit blocks (`data/industrial_blocks.json`)
│   ├── audit.py                 # Electrical netlist auditor (single-pin, stealth shorts, surge derating, OpAmp & BOM LCSC)
│   ├── handoff.py               # Direct `.eprj3 / .epro2 / .enet` -> `hardware_spec.json` + C11 `board_pins.h` + `pcb_constraints.json`
│   └── mcp_server.py            # Zero-dependency 23-tool JSON-RPC stdio MCP server
├── vendor/
│   ├── easyeda-eprj3/           # Official MIT `easyeda/easyeda-eprj3-skill@2.2.11` (headless V4.1.94+ `eda.js` + offline gates)
│   └── easyeda-format/          # Official MIT `easyeda/easyeda-format-skill` V4 JSON Schemas & validator
├── examples/stm32f407-industrial-4g/
├── skills/agent-eda-flow/SKILL.md
└── tests/test_agent_eda_flow.py
```

---

## Quick Start (End-to-End Autonomous Place, Route & Audit)

```bash
uv sync --extra dev

# 1. Detect local EasyEDA Pro Desktop CLI (lceda-pro/easyeda-pro) & Freerouting/Fastroute engines
uv run agent-eda detect

# 2. Autonomous Offline PCB Placement, Routing (45° A* or Freerouting), Pour/Fanout & Silkscreen
uv run agent-eda pcb-place --path ./my_board --auto-resize-board
uv run agent-eda pcb-route --path ./my_board --engine builtin       # or --engine freerouting
uv run agent-eda pcb-silk  --path ./my_board

# 3. Or export/import Specctra .dsn / .ses for external autorouters
uv run agent-eda dsn-export --path ./my_board --out ./my_board.dsn
uv run agent-eda ses-import --path ./my_board --ses ./my_board.ses

# 4. One-shot full-board executive review (Netlist + Physics/ESD + BOM Cost + 10-Gate PCB + SVG + iBOM)
uv run agent-eda review --path ./my_board --out-dir ./review_bundle

# 5. Start 23-tool zero-dependency stdio MCP server
uv run agent-eda mcp
```

---

## MCP Server Tools (`agent-eda mcp`, 23 Tools)

`eda_detect_env` · `eda_init_workspace` · `eda_spec_check` · `eda_blocks_list` · `eda_block_show` · `eda_block_instantiate` · `eda_block_to_eprj3` · `eda_pcb_place` · `eda_pcb_route` · `eda_pcb_pour_and_fanout` · `eda_pcb_silk_align` · `eda_dsn_export` · `eda_ses_import` · `eda_audit_netlist` · `eda_solve_physics` · `eda_bom_optimize` · `eda_pcb_audit` · `eda_export_ibom` · `eda_diff_revisions` · `eda_build_custom_part` · `eda_review_snapshot` · `eda_eprj3_gates` · `eda_export_handoff`
