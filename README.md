# agent-eda-flow

[![CI](https://github.com/linxi27667/agent-eda-flow/actions/workflows/ci.yml/badge.svg)](https://github.com/linxi27667/agent-eda-flow/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)
[![EasyEDA eprj3](https://img.shields.io/badge/EasyEDA_Pro-.eprj3_v2.2.11-0066FF.svg)](vendor/easyeda-eprj3)

**AI-native EasyEDA Pro (嘉立创 EDA 专业版) `.eprj3`-first hardware engineering & 4-layer PCB audit platform (`v0.2.0`)** — combining **"AI-Authored Deterministic Schematics"** with **"Human-Draws, Agent-Audits Industrial PCB Verification"**.

Zero runtime pip/npm dependencies. Bundles the latest official MIT [`easyeda-eprj3-skill@2.2.11`](https://github.com/easyeda/easyeda-eprj3-skill) + [`easyeda-format-skill`](https://github.com/easyeda/easyeda-format-skill) V4 schemas with **13 EMC-verified industrial circuit blocks**, **8-gate 4-layer PCB physics/safety/SMT auditor + Red-Circle SVG annotator**, zero-typo `.eprj3 / .epro2 -> agent-mcu-flow` firmware handoff, and an **11-tool stdio MCP server (`agent-eda mcp`)**.

Part of the `agent-*` cross-surface & hardware-to-firmware automation suite:
- **`agent-eda-flow`** — `.eprj3`-first schematic design, 13 EMC blocks, 4-layer PCB red-circle auditor & MCU handoff
- [`agent-mcu-flow`](https://github.com/linxi27667/agent-mcu-flow) — Multi-MCU firmware, CubeMX/CMSIS-SVD/ELF gates & declarative HIL closed-loop automation
- [`agent-browser-bridge`](https://github.com/linxi27667/agent-browser-bridge) — Browser CDP & semantic snapshot automation
- [`agent-desktop`](https://github.com/linxi27667/agent-desktop) — Windows UIA/vision desktop automation
- [`agent-mobile-auto`](https://github.com/linxi27667/agent-mobile-auto) — Android/iOS mobile automation

---

## Philosophy: Why "Agent-Builds Schematic, Human-Routes + Agent-Audits PCB"?

1. **Schematics are discrete topology graphs** — ideal for deterministic AI synthesis using Datasheet freeze gates (`spec-check`), our 13 EMC-verified industrial circuit blocks (`blocks export-eprj3`), and `.eprj3` folder generation (`eprj3 build`).
2. **4-Layer Mixed-Signal / High-Voltage PCBs are continuous 2D EM geometry** — human engineers place & route channels intuitively in minutes, while native `DRC = 0` misses fatal engineering bugs (`220VAC` creepage on inner planes, `40V SS34` vs `53.3V TVS` breakdown, swapped `STM32 VCAP` caps, paid `<24/12 mil` microvias, `<5.5 mil` reflow tombstoning, `50Ω` RF width mismatches).
3. **`.eprj3` Folder Format Unlocks Instant Offline Inspection** — save (`Ctrl+S`) in EasyEDA Pro V4.1.94+, and `agent-eda pcb-audit` parses every `.epcb2` / `.esch2` (or `.epro2`) record in `<0.6s` with **zero browser/WebSocket flakiness**, outputting a **numbered Red-Circle Callout SVG map** (`①`, `②`, `③`...) with exact `(x, y) mil` fixes!

---

## Architecture (`v0.2.0`)

```text
agent-eda-flow/
├── src/agent_eda_flow/
│   ├── cli.py                   # Unified `agent-eda` CLI (detect / init / spec-check / blocks / eprj3 / audit / pcb-audit / handoff / mcp)
│   ├── eprj3_parser.py          # Pure-Python V4 eventual-consistency parser for `.eprj3` folders & `.epro2` archives
│   ├── pcb_audit.py             # 8-gate industrial 4-layer PCB auditor + Red-Circle Callout SVG renderer
│   ├── eprj3_bridge.py          # Node bridge to vendored `easyeda-eprj3@2.2.11` + Block -> `design.json` exporter
│   ├── spec_gate.py             # Phase-0 5-table hardware Datasheet & thermal/surge freeze gate
│   ├── blocks.py                # 13 production-verified EMC industrial & IoT circuit blocks (`data/industrial_blocks.json`)
│   ├── audit.py                 # Electrical netlist auditor (single-pin, stealth shorts, surge derating, OpAmp & BOM LCSC)
│   ├── handoff.py               # Direct `.eprj3 / .epro2 / .enet` -> `hardware_spec.json` + C11 `board_pins.h` + `pcb_constraints.json`
│   └── mcp_server.py            # Zero-dependency 11-tool JSON-RPC stdio MCP server
├── vendor/
│   ├── easyeda-eprj3/           # Official MIT `easyeda/easyeda-eprj3-skill@2.2.11` (headless V4.1.94+ `eda.js` + 5 offline gates)
│   └── easyeda-format/          # Official MIT `easyeda/easyeda-format-skill` V4 JSON Schemas & validator
├── legacy_bridge/               # Official EasyEDA Pro Extension API helper scripts
├── examples/stm32f407-industrial-4g/
├── skills/agent-eda-flow/SKILL.md
└── tests/test_agent_eda_flow.py
```

---

## Quick Start (`.eprj3`-First Workflow)

```bash
# Install Python dev tools (zero runtime pip or npm dependencies)
uv sync --extra dev

# 1. Author or build a Git-friendly `.eprj3` folder project (via vendored eprj3 v2.2.11)
uv run agent-eda blocks export-eprj3 ind.io.do_24v_highside_pmos --instance 0 --bind MCU_DO=MCU_OUTPUT0
uv run agent-eda eprj3 build -- --design my_board.design.json --dir ./my_board

# 2. Human places/routes in EasyEDA Pro Desktop (V4.1.94+) & hits Ctrl+S -> Agent runs deep PCB audit + Red-Circle SVG!
uv run agent-eda pcb-audit --path ./my_board --include-eprj3-drc --svg ./my_board_audit.svg
# (Also works directly on legacy `.epro2` archives!)
uv run agent-eda pcb-audit --path ./board_backup.epro2 --svg ./board_audit.svg

# 3. Direct `.eprj3 / .epro2` electrical audit & firmware C11 handoff (no manual `.enet` export needed!)
uv run agent-eda audit --project ./my_board --spec ./design-spec.md
uv run agent-eda handoff --project-path ./my_board --out-dir ./handoff --project stm32_ctrl

# 4. Start 11-tool zero-dependency stdio MCP server
uv run agent-eda mcp
```

---

## 8-Gate Industrial PCB Deep Auditor (`agent-eda pcb-audit`)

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

## MCP Server Tools (`agent-eda mcp`, 11 Tools)

`eda_detect_env` · `eda_init_workspace` · `eda_spec_check` · `eda_blocks_list` · `eda_block_show` · `eda_block_instantiate` · `eda_block_to_eprj3` · `eda_audit_netlist` · `eda_pcb_audit` · `eda_eprj3_gates` · `eda_export_handoff`
