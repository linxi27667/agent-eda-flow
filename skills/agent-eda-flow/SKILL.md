---
name: agent-eda-flow
description: "EasyEDA Pro (.eprj3-first) schematic & 4-layer industrial PCB verification skill: combines Phase-0 5-table Datasheet freeze gate, 13 EMC-verified industrial circuit blocks, official easyeda-eprj3 v2.2.11 offline authoring/headless client CLI, 8-gate 4-layer PCB safety/EMC/SMT auditor with Red-Circle SVG callouts, and direct .eprj3/.epro2 -> agent-mcu-flow C11 handoff."
---

# `agent-eda-flow` (`v0.2.0` · `.eprj3`-First + Human-Draws/Agent-Audits PCB)

Use `agent-eda` CLI or `agent-eda mcp` (11 tools):

1. **Freeze Hardware Spec First**: `uv run agent-eda init --board <slug>` -> fill all 5 tables in `design-spec.md` -> `uv run agent-eda spec-check <spec>`.
2. **Author `.eprj3` Schematics Deterministically**:
   - Export verified industrial blocks: `uv run agent-eda blocks export-eprj3 <block_id> --instance 0`
   - Build & gate `.eprj3` folder projects via bundled official `easyeda-eprj3@2.2.11`: `uv run agent-eda eprj3 build -- --design design.json --dir <proj_dir>` and `uv run agent-eda eprj3 gates <proj_dir>` (full format & headless V4.1.94+ `eda.js` docs in `vendor/easyeda-eprj3/SKILL.md` & `vendor/easyeda-format/SKILL.md`).
3. **Human-Draws, Agent-Audits PCB (`pcb-audit`)**:
   - Let the human engineer place & route the PCB in EasyEDA Pro Desktop (`Ctrl+S` on `.eprj3` or export `.epro2`), then run:
     `uv run agent-eda pcb-audit --path <proj_dir_or_epro2> --include-eprj3-drc --svg <audit_map.svg>`
   - Inspect the numbered Red-Circle Callout SVG (`P1_HV_CREEPAGE`..`P8_MISSING_EP_THERMAL_VIAS`) and report exact `(x, y) mil` fixes.
4. **Zero-Typo Firmware & PCB Handoff**:
   - Directly from `.eprj3` or `.epro2` (no manual `.enet` export required):
     `uv run agent-eda handoff --project-path <proj_dir_or_epro2> --out-dir <out> --project <name>`
