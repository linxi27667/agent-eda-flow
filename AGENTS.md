# Agent Instructions (`agent-eda-flow`)

`agent-eda-flow` is an AI-native EasyEDA Pro (嘉立创 EDA 专业版) schematic design, EMC circuit-block instantiation, electrical truth-auditing, and 4-layer PCB / firmware handoff workflow engine.

## Before Editing Any Live EasyEDA Project

1. Read `README.md`, `skills/agent-eda-flow/SKILL.md`, and `docs/architecture-and-workflow.md`.
2. Initialize an external task workspace via `uv run agent-eda init --board <slug> --project-uuid <uuid>` and complete the Phase-0 5-table hardware design specification (`design-spec.md`) **before** placing or wiring components (`uv run agent-eda spec-check <spec>`).
3. Export a recoverable `.epro2` snapshot before mutating any live schematic or PCB document.
4. Prefer the 13 verified industrial & IoT circuit blocks (`uv run agent-eda blocks list`) over ad-hoc component selection.

## Execution & Gate Rules

- **PCB design and verification**: For new PCB layout, routing, or manufacturing-rule decisions, read [the board design workflow](skills/agent-eda-flow/references/pcb-design-workflow.md). Use a board plan to record the constraints and their sources before routing a clean seed.
- **CLI & Official API First**: Prefer `agent-eda` CLI / MCP tools (`agent-eda mcp`), typed `easyeda` CLI commands, and the guarded Official Run API Gateway helpers in `legacy_bridge/`.
- **Single-Writer Serialization**: Never run concurrent canvas mutations against the same EasyEDA project/document window; always pass explicit `--project <UUID> --doc <SHEET_UUID>`.
- **Netlist Truth Over Visual DRC**: EasyEDA's native `DRC = 0` does not catch surge breakdown ordering (`40V SS34` vs `53.3V SMBJ33CA`), internal LDO shorting (`VCAP`, `VDDCR`, `PN532 DVDD`), floating OpAmp channels, or stealth differential shorts. Always run `uv run agent-eda audit --enet <file.enet> --spec <design-spec.md>` and require `passed == true`.
- **Zero-Typo Downstream Handoff**: Generate `hardware_spec.json` (compatible with [`agent-mcu-flow`](https://github.com/linxi27667/agent-mcu-flow)), `board_pins.h` (C11 header), and `pcb_constraints.json` via `uv run agent-eda handoff`.
- **Clean-Room Hygiene**: Never commit `.epro2` binaries, temporary `.easyeda/` cache directories, credentials, or private board files into this repository.
