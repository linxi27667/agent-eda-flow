---
name: agent-eda-flow
description: "EasyEDA Pro (.eprj3-first & offline .epro2) full-stack hardware Copilot (v0.3.0): Phase-0 5-table Datasheet freeze gate, 13 EMC circuit blocks, custom Datasheet symbol/footprint builder, reverse Buck/LDO/ADC physics & Connector ESD solver, JLCPCB Basic/Extended (¥20/part) SMT feeder optimizer, standalone offline Interactive HTML BOM (ibom.html), 10-gate 4-layer PCB auditor + Red-Circle SVG, Git PR Red/Green diff SVG, and zero-typo agent-mcu-flow C11 handoff."
---

# `agent-eda-flow` (`v0.3.0` · `.eprj3`-First Hardware Copilot, 17 MCP Tools)

Works **100% offline** on `.eprj3` folders and `.epro2` archives (no desktop client required; headless `eda.js` unlocks automatically if EasyEDA Pro V4.1.94+ is installed later).

1. **One-Shot Executive Review (Context-Economic Default)**:
   - Run `uv run agent-eda review --path <proj_dir_or_epro2> --out-dir <review_dir>` (or MCP `eda_review_snapshot`) to execute Netlist Audit + Reverse Physics/ESD + JLCPCB BOM Feeder Cost + 10-Gate PCB Audit and emit `pcb_audit.svg` + `ibom.html` in a single `<1s` pass.
2. **Author `.eprj3` Schematics & Custom Datasheet Parts**:
   - Freeze spec: `uv run agent-eda init --board <slug>` -> fill 5 tables -> `uv run agent-eda spec-check <spec>`.
   - Export verified EMC blocks: `uv run agent-eda blocks export-eprj3 <block_id> --instance 0`.
   - Stage non-standard ICs safely from Datasheet JSON: `uv run agent-eda lib-build --spec <chip.json> --dir <eprj3_dir>`.
   - Build & gate `.eprj3`: `uv run agent-eda eprj3 build -- --design design.json --dir <eprj3_dir>` + `uv run agent-eda eprj3 gates <eprj3_dir>`.
3. **Physics, JLCPCB SMT Cost, iBOM & Hardware PR Diff**:
   - Reverse-solve Buck/LDO $V_{out}$, ADC dividers & Connector ESD gaps: `uv run agent-eda physics --project <path>`.
   - Cut `¥20/part` Extended SMT feeder fees: `uv run agent-eda bom-optimize --project <path> [--live]`.
   - Generate offline soldering & oscilloscope probe map: `uv run agent-eda ibom --path <path> --out <ibom.html>`.
   - Compare PCB/netlist revisions visually: `uv run agent-eda diff --old <old> --new <new> --svg <diff.svg>`.
4. **Zero-Typo Firmware Handoff (`agent-mcu-flow`)**:
   - `uv run agent-eda handoff --project-path <path> --out-dir <out> --project <name>`.
