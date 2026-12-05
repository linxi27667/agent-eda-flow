# agent-eda-flow

[![CI](https://github.com/linxi27667/agent-eda-flow/actions/workflows/ci.yml/badge.svg)](https://github.com/linxi27667/agent-eda-flow/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)
[![EasyEDA eprj3](https://img.shields.io/badge/EasyEDA_Pro-.eprj3_v2.2.11-0066FF.svg)](vendor/easyeda-eprj3)
[![MCP Server](https://img.shields.io/badge/MCP-17_Tools-0F766E.svg)](src/agent_eda_flow/mcp_server.py)

**AI-native EasyEDA Pro (嘉立创 EDA 专业版) `.eprj3`-first hardware engineering, physics/SMT cost verification & 4-layer PCB audit platform (`v0.3.0`)** — combining **"AI-Authored Deterministic Schematics"** with **"Human-Draws, Agent-Audits Industrial PCB & Bring-Up Verification"**.

**100% offline-ready, zero runtime `pip` or `npm` dependencies** (works directly on `.eprj3` folders and `.epro2` archives even without EasyEDA Pro Desktop installed, and unlocks headless `eda.js` DRC/ERC/Gerber when Desktop V4.1.94+ is present).

Part of the `agent-*` cross-surface & hardware-to-firmware automation suite:
- **`agent-eda-flow`** — `.eprj3`-first schematic synthesis, reverse physics/ESD solver, JLCPCB SMT feeder optimizer, standalone iBOM, 10-gate PCB red-circle auditor, PR diff SVG & MCU handoff
- [`agent-mcu-flow`](https://github.com/linxi27667/agent-mcu-flow) — Multi-MCU firmware, CubeMX/CMSIS-SVD/ELF gates & declarative HIL closed-loop automation
- [`agent-browser-bridge`](https://github.com/linxi27667/agent-browser-bridge) — Browser CDP & semantic snapshot automation
- [`agent-desktop`](https://github.com/linxi27667/agent-desktop) — Windows UIA/vision desktop automation
- [`agent-mobile-auto`](https://github.com/linxi27667/agent-mobile-auto) — Android/iOS mobile automation

---

## Core Capabilities (`v0.3.0`)

| Engine / CLI | What It Solves (Synthesizing Best-of-Breed Open-Source EDA Ideas for EasyEDA Pro) |
| :--- | :--- |
| **`agent-eda review`** | **Context-Economic 1-Shot Executive Snapshot**: parses `.eprj3` / `.epro2` once (`<1s`) and runs Spec + Netlist + Reverse Physics/ESD + JLCPCB BOM Cost + 10-Gate PCB Audit + emits `pcb_audit.svg` & `ibom.html`. |
| **`agent-eda physics`** | **Reverse Analog/Power Physics & Connector ESD Matrix**: parses `53.6kΩ / 10.2kΩ / 22pF` values to back-solve Buck/LDO `FB/ADJ` $V_{out}$ vs rail voltage, ADC voltage-divider full-scale $V_{adc} \le 3.35\text{V}$ & power, RC $f_c$, crystal $C_L$, and `CN*/J*/USB*` pin-by-pin ESD/TVS/Surge coverage. |
| **`agent-eda bom-optimize`** | **JLCPCB SMT Feeder-Fee (`¥20/Extended Part`) Optimizer**: classifies JLCPCB Basic (`¥0`) vs Extended (`¥20` setup fee) lines, recommends exact `<=0.5%` 1:1 Basic Part `C`-code swaps (preserving precision E96 dividers), plus optional `--live` LCSC stock checks. |
| **`agent-eda pcb-audit`** | **10-Gate 4-Layer Industrial PCB Auditor + Red-Circle SVG**: catches `220VAC` `<100 mil` creepage, `L2_GND` shield cuts, paid `<24/12 mil` microvias, `<5.5 mil` reflow tombstoning, `VCAP` distance, `50Ω` RF width, diff skew, missing `L1<->L4` high-speed return vias, and unpoured zones. |
| **`agent-eda ibom`** | **Zero-CDN Standalone Interactive HTML BOM & Probe Map**: generates a single offline `ibom.html` with Top/Bottom pan/zoom PCB canvas, `localStorage` soldering checkboxes, oscilloscope Net/Pin probe highlighting, and click-on-pad reverse lookup. |
| **`agent-eda diff`** | **Hardware Git PR Revision Diff + Red/Green Overlay SVG**: compares two `.eprj3` or `.epro2` snapshots -> reports added/removed/moved parts, pin rewires, and renders removed copper in `#EF4444` Red vs added copper in `#10B981` Green. |
| **`agent-eda lib-build`** | **Datasheet JSON -> `.eprj3` Custom Symbol & Footprint Stager**: validates Datasheet traceability, Pin-1 mark, and 100% Symbol-Pin <-> Footprint-Pad coverage before staging `.tmp/library/{symbol,footprint}/<name>.json`. |
| **`agent-eda blocks` / `handoff`** | **13 EMC-Verified Industrial Circuit Blocks + Zero-Typo Firmware Handoff**: exports `.eprj3` `design.json` fragments and `agent-mcu-flow` `hardware_spec.json` + C11 `board_pins.h` + `pcb_constraints.json`. |

---

## Architecture (`v0.3.0`)

```text
agent-eda-flow/
├── src/agent_eda_flow/
│   ├── cli.py                   # Unified `agent-eda` CLI (15 subcommands)
│   ├── review_runner.py         # Context-economic 1-shot full hardware review (`review` / `eda_review_snapshot`)
│   ├── eprj3_parser.py          # Pure-Python V4 eventual-consistency parser for `.eprj3` folders & `.epro2` archives
│   ├── physics_solver.py        # Reverse Buck/LDO Vout, ADC divider safety, RC fc, crystal CL & Connector ESD matrix
│   ├── bom_optimizer.py         # JLCPCB Basic vs Extended (`¥20/part`) SMT feeder cost optimizer (`data/jlcpcb_basic_parts.json`)
│   ├── pcb_audit.py             # 10-gate industrial 4-layer PCB auditor + numbered Red-Circle Callout SVG renderer
│   ├── ibom.py                  # Zero-CDN standalone Interactive HTML BOM & bring-up oscilloscope probe workbench
│   ├── diff_engine.py           # Hardware Git PR netlist/BOM/layout diff + Red/Green visual PCB diff SVG
│   ├── lib_builder.py           # Validated Datasheet JSON -> `.eprj3` custom Symbol & Footprint stager
│   ├── eprj3_bridge.py          # Node bridge to vendored `easyeda-eprj3@2.2.11` + Block -> `design.json` exporter
│   ├── spec_gate.py             # Phase-0 5-table hardware Datasheet & thermal/surge freeze gate
│   ├── blocks.py                # 13 production-verified EMC industrial & IoT circuit blocks (`data/industrial_blocks.json`)
│   ├── audit.py                 # Electrical netlist auditor (single-pin, stealth shorts, surge derating, OpAmp & BOM LCSC)
│   ├── handoff.py               # Direct `.eprj3 / .epro2 / .enet` -> `hardware_spec.json` + C11 `board_pins.h` + `pcb_constraints.json`
│   └── mcp_server.py            # Zero-dependency 17-tool JSON-RPC stdio MCP server
├── vendor/
│   ├── easyeda-eprj3/           # Official MIT `easyeda/easyeda-eprj3-skill@2.2.11` (headless V4.1.94+ `eda.js` + offline gates)
│   └── easyeda-format/          # Official MIT `easyeda/easyeda-format-skill` V4 JSON Schemas & validator
├── examples/stm32f407-industrial-4g/
├── skills/agent-eda-flow/SKILL.md
└── tests/test_agent_eda_flow.py
```

---

## Quick Start (100% Offline `.eprj3` & `.epro2` Workflow)

```bash
# Install Python dev tools (zero runtime pip or npm dependencies)
uv sync --extra dev

# 1. One-shot full-board executive review (Netlist + Physics/ESD + BOM Cost + 10-Gate PCB + SVG + iBOM)
uv run agent-eda review --path ./my_board --out-dir ./review_bundle

# 2. Standalone Reverse Physics & JLCPCB SMT Feeder-Fee Optimization
uv run agent-eda physics --project ./my_board
uv run agent-eda bom-optimize --project ./my_board            # add --live for real-time LCSC stock

# 3. Export Standalone Interactive HTML BOM & Hardware PR Red/Green Diff SVG
uv run agent-eda ibom --path ./my_board --out ./ibom.html
uv run agent-eda diff --old ./rev1.epro2 --new ./rev2.epro2 --svg ./pr_diff.svg

# 4. Stage a Datasheet-verified Custom IC into `.eprj3/.tmp/library` & Export C11 Firmware Handoff
uv run agent-eda lib-build --spec ./chip_spec.json --dir ./my_board
uv run agent-eda handoff --project-path ./my_board --out-dir ./handoff --project stm32_ctrl

# 5. Start 17-tool zero-dependency stdio MCP server
uv run agent-eda mcp
```

---

## 10-Gate Industrial PCB Deep Auditor (`agent-eda pcb-audit`)

| Gate | Catches (Beyond Native EasyEDA `DRC = 0`) |
| :--- | :--- |
| **`P1_HV_CREEPAGE`** | `220VAC` / relay contact nets `< 100 mil (2.54 mm)` clearance to low-voltage copper/vias across **all 4 layers** (IEC 60664-1) |
| **`P2_INNER_PLANE_INTEGRITY`** | Signal tracks routed on `L2 (GND)` / `L3 (PWR)` inner planes, or keepouts mistakenly cutting `L2_GND` Faraday shield under crystals/inductors (`AN2867` / `SLVA477`) |
| **`P3_JLCPCB_PAID_MICROVIA`** | Vias `< 24.0 / 12.0 mil (0.61 / 0.305 mm)` triggering JLCPCB 4-layer paid microvia surcharges |
| **`P4_SMD_TOMBSTONE_DAM`** | Same-net vias encroaching `< 5.5 mil` onto 2-pin SMD (`0402/0603`) pads without solder-mask dam (reflow solder-thieving / tombstoning) |
| **`P5_CRITICAL_CAP_DISTANCE`** | `STM32 VCAP` / internal-LDO bypass caps `> 400 mil` from IC pin (catches swapped `VCAP_1/2`) or crystal C0G caps `> 300 mil` |
| **`P6_RF_AND_DIFF_SKEW`** | `50Ω` RF feedlines deviating from `7628` `13.5 mil` width, or differential pairs (`ETH/USB/CAN/RS485`) length skew `> 45 mil` |
| **`P7_SMT_FIDUCIAL_AND_SILK`** | Multi-IC SMT boards missing `>= 3` `Mark-Point-1mm` fiducials, or unmirrored (`mirror=false`) bottom-layer silkscreen text |
| **`P8_MISSING_EP_THERMAL_VIAS`** | Power / QFN exposed ground pads (`EP`) missing `24/12 mil` thermal via stitching |
| **`P9_MISSING_RETURN_VIA`** | High-speed `L1 <-> L4` transition vias (`CLK/RMII/SPI/USB`) with no companion `GND` return via within `<= 220 mil` |
| **`P10_POUR_AND_POWER_TRUNK`** | Unrebuilt `POUR` copper zones (`0 POURED` polygons) or `24V / 3.8V` high-current power trunks routed `< 15 mil` |

## MCP Server Tools (`agent-eda mcp`, 17 Tools)

`eda_detect_env` · `eda_init_workspace` · `eda_spec_check` · `eda_blocks_list` · `eda_block_show` · `eda_block_instantiate` · `eda_block_to_eprj3` · `eda_audit_netlist` · `eda_solve_physics` · `eda_bom_optimize` · `eda_pcb_audit` · `eda_export_ibom` · `eda_diff_revisions` · `eda_build_custom_part` · `eda_review_snapshot` · `eda_eprj3_gates` · `eda_export_handoff`
