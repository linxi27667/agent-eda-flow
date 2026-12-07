---
name: agent-eda-flow
description: "EasyEDA Pro (.eprj3-first & offline .epro2) frontier EDA platform (v0.5.0, 25 CLI / 27 MCP): JLCPCB 7628/3313/1080 EM impedance & IPC-2152 IR-drop solver, 1-click auto-layout compiler, pin-rotation SA placer + inline TVS chains, Steiner 45-deg A* & Specctra/Freerouting router + 135-deg diff length tuning, post-route Dog-Bone fanout & 4-layer POURs, SPICE .cir deck generator, reverse physics/ESD, JLCPCB SMT optimizer, standalone iBOM, 10-gate PCB auditor + Red-Circle SVG, PR diff & agent-mcu-flow C11 handoff."
---

# `agent-eda-flow` (`v0.5.0` · Frontier SI/PI + Autonomous Place/Route + SPICE + 10-Gate Sign-Off, 27 MCP Tools)

Works **100% offline** on `.eprj3` folders and `.epro2` archives via direct V4 container read/write (`<0.5s`, zero WebSocket timeouts), and automatically unlocks `Freerouting 2.5.0`, `ngspice`, and `lceda-pro`/`easyeda-pro` Desktop CLI (`V4.1.94+`) when installed.

1. **Stackup EM Impedance & Schematic Authoring**:
   - `uv run agent-eda impedance --stackup JLC04161H-7628` (or `JLC04161H-3313` — `50Ω` CPWG/Microstrip, `90Ω` USB, `100Ω` ETH/CAN).
   - `uv run agent-eda init --board <slug>` -> fill 5 tables -> `uv run agent-eda spec-check <spec>`
   - `uv run agent-eda blocks export-eprj3 <block_id> --instance 0` · `uv run agent-eda lib-build --spec <chip.json> --dir <eprj3_dir>`
2. **One-Click Autonomous Layout OR Modular Place / Route / Pour / Silkscreen**:
   - **One-Click Closed-Loop (`100/100` DRC)**: `uv run agent-eda auto-layout --path <dir_or_epro2> --stackup JLC04161H-7628 [--engine builtin|freerouting] --svg <audit.svg> --ibom <ibom.html>`.
   - **Step-by-Step**: `pcb-place` (`0°/90°/180°/270°` SA + collinear `Connector->TVS->IC` + `AN2867` `L1` keepouts) -> `pcb-route` (Steiner `45°` A* + `135°` diff trombone skew tuning + `>=8 mil`-dam Dog-Bone fanouts + `POUR`s) -> `pcb-silk`.
3. **SPICE Simulation, IPC-2152 Power Integrity, Executive Review & MCU Handoff**:
   - `uv run agent-eda spice --project <path> [--focus-net <net>] --out <deck.cir>`
   - `uv run agent-eda pi-audit --path <path> --width 24 --length 1500 --current 2.0`
   - `uv run agent-eda review --path <path> --out-dir <review_dir>` · `uv run agent-eda handoff --project-path <path> --out-dir <out>`
