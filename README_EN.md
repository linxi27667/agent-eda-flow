# agent-eda-flow

Start with [Agent-authored drawing](docs/AGENT_DRAWING.md). Trace real pins with `signal`, compose clean modules with `sch-compose`, draft explicit geometry with `pcb-ruler`, `draw-sch`, and `draw-pcb`, then reopen and verify through offline gates, vector copper LVS, and native EasyEDA Pro DRC.

Offline checks report a scoped tri-state verdict (`PASS / FAIL / UNMEASURED`, exit codes `0 / 1 / 2`). Install the [geometry extra](docs/W02_ARTWORK_LVS.md) (Shapely) to reconstruct ordered RS-274X regions, clear polarity, and plated through-hole connectivity. Missing evidence or unavailable geometry exits `2`. Offline PASS never authorizes manufacturing release. See [W0–W1 baseline](docs/W01_VERIFICATION.md), [W3 native batch](docs/W03_NATIVE_VERIFICATION.md), [W4 SPICE](docs/W04_SPICE_VERIFICATION.md), [W5 candidate optimizer](docs/W05_CANDIDATE_OPTIMIZER.md), and [W6 module contracts](docs/W06_MODULE_CONTRACTS.md).

> **Live Showcase**: [linxi27667.github.io/agent-eda-flow](https://linxi27667.github.io/agent-eda-flow/) | **Chinese Docs**: [README.md](README.md) | **Acceptance Table**: [ACCEPTANCE.md](ACCEPTANCE.md) | **Design Contract**: [`DESIGN.md`](DESIGN.md)

[![CI](https://github.com/linxi27667/agent-eda-flow/actions/workflows/ci.yml/badge.svg)](https://github.com/linxi27667/agent-eda-flow/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)
[![EasyEDA eprj3](https://img.shields.io/badge/EasyEDA_Pro-.eprj3_v2.2.11-0066FF.svg)](vendor/easyeda-eprj3)
[![MCP Server](https://img.shields.io/badge/MCP-47_Tools-0F766E.svg)](src/agent_eda_flow/mcp_server.py)

**Zero-Black-Box Agent-Authored EasyEDA Pro (`.eprj3` / `.epro2`) Base, Physical Verification MCP Platform & Companion Extension (`v2.0.0` Protocol · `Wave 7.4` · `47` active MCP tools + `.eext v4.0.0`):**

- **12 Legacy Auto-Solvers Physically Removed (`v7.0`, `-70,820` lines)**: `pcb-place`, `pcb-route`, and `auto-layout` always exit `2` with guidance toward explicit Agent-authored commands (`signal`, `sch-compose`, `draw-sch`, `pcb-ruler`, `draw-pcb`).
- **Deterministic Drafting Rulers (`Wave 7.0–7.4`)**: `sch-compose` delivers 0-token Bento schematic modules with intra-box wires, cross-box semantic net labels, and dual-side ESD/Type-C fanout; `pcb-ruler` provides `diff_pair`, `bga_fanout`, `corridor`, `bus_river`, `diff_bundle`, `power_fanout`, `via_fence`, `gloss`, `bundle_inspect`, and IPC-7351 `place_array`.
- **Hard Verification Gates**: schematic craftsmanship `G_SCH1..19` (`G_SCH17` blank boxes, `G_SCH18` border crossings, `G_SCH19` crossings/loops), PCB audit `P1..P21` (`P18` diff coupling/skew, `P20` 45° routing aesthetics, `P21` IPC-7351 courtyards & M3 keepouts), optional Shapely RS-274X copper LVS, and native EasyEDA Pro `sch-drc` / `pcb-drc` with live pour rebuild.
- **Zero Runtime Dependencies**: `dependencies = []` in `pyproject.toml`; pure Python 3.11+ reads and writes V4 `.eprj3` / `.epro2` in `<0.5s`. `lceda-pro` Desktop CLI is used exclusively for `SYS_LIB` pin inspection, pour rebuild, screenshots, native DRC, and Gerber/BOM/CPL export (never auto-place / auto-route).
- **EasyEDA Pro Companion Extension (`v4.0.0` · [`extension/`](extension/README.md))**: zero-permission offline hardware toolbox (22 JLCPCB stackups, DFM/BOM checks, safe micro-fixes, GND stitching, `board_pins.h` export) plus optional local `127.0.0.1` Studio/MCP reverse-RPC acceleration bridge.

---

## Verified Real-Board Milestones (`Wave 7.4`)

| Board | Complexity | Verified Evidence | Honest Boundary |
| :--- | :---: | :--- | :--- |
| **`EdgeGate-S3-4L`** | `4L` · `96` real `SYS_LIB` parts | Live `V4.1.128` native `sch_drc 0/0/0` + `pcb_drc 0` + `12/12` pours rebuilt; USB/RS485/CAN diff skew `0.00 mil`; `98.4 MASTER` | Complete, fab-ready |
| **`ESP32-P4+C6 Media 6L`** | `6L` `76×52mm` · `225` parts / `8` sheets | `G_SCH1..19=0`, `171/171 (100%)` routed, `11/11` diff `P18=0E/0W`, `P16/P17/P20/P21=0E/0W`, live `sch_drc 0/0/0` + `pcb_drc 0` + `5/5` pours, `Gerber.zip (547 KB)` / `BOM.csv` / `CPL.csv` | Complete (offline Gerber polygon LVS requires optional Shapely) |
| **TaishanPi 4M RK3588** | `12L` 1,088-ball BGA · `1,497` parts / `47` sheets | Full schematic `s13_modular_verified` (`G_SCH18` `282→0`, loops `18→0`, native `0` errors / `0` dangling); 12L PCB `1,337→0` silk overlaps, M3 `>=72 mil`, LPDDR5 `151/151`, `67/67` diff `P18` green, `GND 100%`, Stage 3A `409/1,010` nets `0` shorts | Ongoing (`1,144` flywires remaining; not claimed complete) |

---

## Canonical Agent-Authored Path (`47` Active MCP Tools)

```mermaid
flowchart TD
    S["Start: agent-eda roadmap --path PROJ / eda_workflow_check"] --> P0["Phase 0: 5-Table Freeze, LCSC Pin Hydration & 22-Stackup SI"]
    P0 --> P1["Phase 1: sch-compose / draw-sch / sch-build -> pinmux-check -> sch-audit (G_SCH1..19) -> native sch-drc"]
    P1 --> P2["Phase 2: pcb-ruler (place_array / bga_fanout / diff_bundle / bus_river) -> draw-pcb explicit placement & pours"]
    P2 --> P3["Phase 3: ground-stitch + explicit silk via draw-pcb -> pcb-audit (P1..P21) -> gloss"]
    P3 --> P4["Phase 4: client-verify --pcb-drc --export-fab -> tapeout-signoff (PASS/FAIL/UNMEASURED) -> handoff"]
```

---

## Quick Start

```bash
uv sync --extra dev

# Phase 0: Roadmap, stackup impedance & authentic LCSC pins
uv run agent-eda roadmap
uv run agent-eda impedance --stackup JLC04161H-7628
uv run agent-eda lcsc-pins C404010

# Phase 1: Authored schematic & signal tracing
uv run agent-eda draw-sch --design examples/manual-link/design.json --out out/manual_link
uv run agent-eda signal   --path out/manual_link --pin R1.2

# Phase 2 -> 4: Explicit PCB authoring, stitching, audit & competition suite
uv run agent-eda draw-pcb --path examples/case1-555-typec-breath-led/board_eprj3 --patch examples/case1-555-typec-breath-led/patch_demo.json --out out/case1_authored
uv run python scripts/run_competition_cases.py --out-dir out/competition_demo
uv run agent-eda review   --path examples/case2-4layer-mcu-emc-audit/faulty_board --out-dir out/case2_faulty
uv run agent-eda client-verify --path out/manual_link_pcb --pcb-drc --export-fab out/fab
uv run agent-eda tapeout-signoff --path examples/case2-4layer-mcu-emc-audit/fixed_board --benchmark-mutations

# MCP Server (47 tools) & Schema validation
uv run python evals/multi_model_bench.py --mode validate-schemas
uv run python evals/multi_model_bench.py --mode deterministic-mcp
uv run agent-eda mcp
```

Build the EasyEDA Pro Companion Extension (`.eext v4.0.0`):

```bash
uv run python scripts/build_extension.py
# Output: extension/dist/agent-eda-flow-companion-4.0.0.eext
```

## Testing & CI

```bash
(cd vendor/easyeda-eprj3 && npm test)
uv run ruff check src tests evals scripts
uv run pytest -v
```

Part of the `agent-*` automation suite alongside [`agent-mcu-flow`](https://github.com/linxi27667/agent-mcu-flow), [`agent-browser-bridge`](https://github.com/linxi27667/agent-browser-bridge), [`agent-desktop`](https://github.com/linxi27667/agent-desktop), and [`agent-mobile-auto`](https://github.com/linxi27667/agent-mobile-auto).

See [`docs/AGENT_PATH_MAP.md`](docs/AGENT_PATH_MAP.md), [`docs/PLUGIN_AND_BASE_CHARTER.md`](docs/PLUGIN_AND_BASE_CHARTER.md), and [`skills/agent-eda-flow/SKILL.md`](skills/agent-eda-flow/SKILL.md) (16 open-source hardware & 4-layer EMC manuals).
