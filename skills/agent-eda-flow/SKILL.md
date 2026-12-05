---
name: agent-eda-flow
description: "Deterministic EasyEDA Pro schematic design, 13 EMC-verified industrial circuit blocks, netlist stealth-short/surge-derating gates, and zero-typo MCU/PCB handoff exporter (`hardware_spec.json` + `board_pins.h` + `pcb_constraints.json`)."
---

# agent-eda-flow Skill

Always run deterministic `agent-eda` CLI gates instead of ad-hoc scratch scripts:

1. **Initialize External Workspace & Freeze 5 Hardware Tables First**:
   - `uv run agent-eda init --board <slug>`
   - Fill all 5 tables in `design-spec.md` (Datasheet 5-stop table, Power/Thermal ledger, Surge `VC` cascade ledger, 6-layer IC peripheral shell, Sheet/OPC map), then enforce `uv run agent-eda spec-check <design-spec.md>`.
2. **Reuse Verified Industrial Circuit Blocks Before Hand-Wiring**:
   - `uv run agent-eda blocks list`
   - `uv run agent-eda blocks instantiate <block_id> --instance 0`
3. **Run Electrical & BOM Netlist Truth Gate Before PCB Sync**:
   - `uv run agent-eda audit --enet <netlist.enet> --spec <design-spec.md>`
4. **Export Downstream Firmware (`agent-mcu-flow`) & 4-Layer PCB Handoff Bundle**:
   - `uv run agent-eda handoff --enet <netlist.enet> --out-dir ./handoff --project <name>`
