---
name: agent-eda-flow
description: "EasyEDA Pro (.eprj3-first & offline .epro2) full-stack EDA platform (v0.4.0, 21 CLI / 23 MCP): Phase-0 5-table Datasheet freeze gate, 13 EMC blocks, custom Datasheet lib builder, Satellite-Bound SA PCB auto-placer, 45-deg Negotiated-Congestion A* & Specctra/Freerouting PCB router, post-route Dog-Bone fanout & 4-layer POUR synthesizer, offline silkscreen solver, reverse physics/ESD solver, JLCPCB SMT cost optimizer, standalone iBOM, 10-gate PCB auditor + Red-Circle SVG, PR diff SVG & agent-mcu-flow C11 handoff."
---

# `agent-eda-flow` (`v0.4.0` · Full-Stack Schematic + Place + Route + Audit Platform, 23 MCP Tools)

Works **100% offline** on `.eprj3` folders and `.epro2` archives via direct V4 container read/write (`<0.5s`, zero WebSocket timeouts), and automatically detects `lceda-pro`/`easyeda-pro` Desktop CLI (`V4.1.94+`) and `Freerouting`/`Fastroute` when installed.

1. **Author `.eprj3` Schematics & Custom Datasheet Parts**:
   - `uv run agent-eda init --board <slug>` -> fill 5 tables -> `uv run agent-eda spec-check <spec>`
   - `uv run agent-eda blocks export-eprj3 <block_id> --instance 0`
   - `uv run agent-eda lib-build --spec <chip.json> --dir <eprj3_dir>`
2. **Autonomous / Hybrid PCB Placement, Routing, Pour & Silkscreen**:
   - **Auto-Place + Keepouts**: `uv run agent-eda pcb-place --path <dir_or_epro2> [--auto-resize-board]` (binds `VCAP`/crystals/decaps to IC pins, isolates `220VAC` `>=130 mil`, writes `L1` `no-pours` without cutting `L2_GND`).
   - **Auto-Route + Post-Route Fanout/Pour**: `uv run agent-eda pcb-route --path <dir_or_epro2> --engine builtin` (pure-Python `45°` A* + companion `GND` vias + `>=8 mil`-dam Dog-Bone fanouts + `POUR` zones) or `--engine freerouting` (`Specctra .dsn/.ses` via `dsn-export` / `ses-import`).
   - **Offline Silkscreen Align**: `uv run agent-eda pcb-silk --path <dir_or_epro2>`.
3. **One-Shot Executive Verification, Cost, iBOM & PR Diff**:
   - `uv run agent-eda review --path <path> --out-dir <review_dir>`
   - `uv run agent-eda diff --old <old> --new <new> --svg <diff.svg>`
   - `uv run agent-eda handoff --project-path <path> --out-dir <out> --project <name>`
