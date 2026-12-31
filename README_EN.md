# agent-eda-flow

Start with [Agent-authored drawing](docs/AGENT_DRAWING.md). Trace real pins with `signal`, compose clean modules with `sch-compose` (now with declarative `links`), draft explicit geometry with the 19-mode `pcb-ruler`, `draw-sch`, and `draw-pcb`, then reopen and verify through offline gates, dual-side solderability hard gates, Wave 7.8 native-clearance parity, Shapely RS-274X copper LVS & return-corridor projection, native WebGPU 3D capture, and EasyEDA Pro native DRC.

Offline checks report a scoped tri-state verdict (`PASS / FAIL / UNMEASURED`, exit codes `0 / 1 / 2`). Install the [geometry extra](docs/W02_ARTWORK_LVS.md) (Shapely) to reconstruct ordered RS-274X regions, clear polarity, and plated through-hole connectivity. Missing evidence or unavailable geometry exits `2`. Offline PASS never authorizes manufacturing release. See [W0–W1 baseline](docs/W01_VERIFICATION.md), [W3 native batch](docs/W03_NATIVE_VERIFICATION.md), [W4 SPICE](docs/W04_SPICE_VERIFICATION.md), [W5 candidate optimizer](docs/W05_CANDIDATE_OPTIMIZER.md), and [W6 module contracts](docs/W06_MODULE_CONTRACTS.md).

> **Live Showcase**: [linxi27667.github.io/agent-eda-flow](https://linxi27667.github.io/agent-eda-flow/) | **Chinese Docs**: [README.md](README.md) | **Acceptance Table**: [ACCEPTANCE.md](ACCEPTANCE.md) | **Design Contract**: [`DESIGN.md`](DESIGN.md)

[![CI](https://github.com/linxi27667/agent-eda-flow/actions/workflows/ci.yml/badge.svg)](https://github.com/linxi27667/agent-eda-flow/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)
[![EasyEDA eprj3](https://img.shields.io/badge/EasyEDA_Pro-.eprj3_v2.2.11-0066FF.svg)](vendor/easyeda-eprj3)
[![MCP Server](https://img.shields.io/badge/MCP-47_Tools-0F766E.svg)](src/agent_eda_flow/mcp_server.py)
[![Milestone](https://img.shields.io/badge/Milestone-Wave_7.8-0E6B47.svg)](#wave-75--78-milestones)

**Zero-Black-Box Agent-Authored EasyEDA Pro (`.eprj3` / `.epro2`) Base, Physical Verification MCP Platform & Companion Extension (`v2.0.0` Protocol · **`Wave 7.8`** · `47` active MCP tools + `.eext v4.0.0`):**

- **12 Legacy Auto-Solvers Physically Removed (`v7.0`, `-70,820` lines)**: `pcb-place`, `pcb-route`, and `auto-layout` always exit `2` with guidance toward explicit Agent-authored commands (`signal`, `sch-compose`, `draw-sch`, `pcb-ruler`, `draw-pcb`).
- **Zero Runtime Dependencies**: `dependencies = []` in `pyproject.toml`; pure Python 3.11+ reads and writes V4 `.eprj3` / `.epro2` in `<0.5s`. `lceda-pro` Desktop CLI is used exclusively for `SYS_LIB` pin inspection, pour rebuild, WebGPU 3D / 2D capture, native DRC, and Gerber/BOM/CPL export (never auto-place / auto-route).
- **EasyEDA Pro Companion Extension (`v4.0.0` · [`extension/`](extension/README.md))**: zero-permission offline hardware toolbox (22 JLCPCB stackups, DFM/BOM checks, safe micro-fixes, GND stitching, `board_pins.h` export) plus optional local `127.0.0.1` Studio/MCP reverse-RPC bridge.

---

## Wave 7.5 → 7.8 Milestones

| Milestone | Key Engineering Upgrade | Verification |
| :--- | :--- | :--- |
| **`Wave 7.5`** (`8518b9c`) | 3-layer envelope (pad + silk + body) eliminating `P21` / `D013` body collisions; rounded-outline edge-connector `P22` / `D014` overhang gate; 2D audit red error boxes; automatic bottom silk `mirror=True`; `D004 fpVias`; `P23–P25` DFM/health profile; native `net_attrs` coloring. | Eliminates 3D enclosure/connector overhang blind spots. |
| **`Wave 7.5.1`** (`a29ff7b`) | Native WebGPU 4-angle 3D capture (`mil` camera + auto-crop, `review_3d: VERIFIED`); OBB SAT / hollow connector cavity exemption / `L11` closure / `P17` / `P22` calibrated on **9 open-source golden boards** (anchored on `Candis-ESP32S31`); artisan primitives (`via_tented: true`, `fills`, `silk_texts`, `hide_designators`) & `place_relative`. | Zero false positives on hollow cavities; repeatable 3D review. |
| **`Wave 7.6`** (`58d0394`) | Cross-board deterministic rulers (`via_pockets`, `prune_redundant`, `qfn_escape`) + P4 solder-mask dam guard; `outer_layer_gnd_pour: "guarded"` (18 mil HS diff / 20 mil crystal guards, `PROHIBIT ["COPPER","POUR"]` inheritance, `keep_island: false`); vendored `eprj3` `L010`/`L008`/`D010` fixes; **3-round `<1%` plateau stop-loss iron rule**. | `ESP32-P4+C6` achieves `0` dead / `0` slivers / `0` unstitched. |
| **`Wave 7.6.1`** (`bb43ad1`) | Dual-side per-pad OBB **`solderability_pad_clearance`** (cross-side `L12` TH ↔ opposite SMD `<6.0 mil` error; exempts ±135° RF Y-switch shared pads) and **`tall_connector_solder_shadow`** (`<8.0 mil` warning). | **9/9 golden boards `delta = +0` zero regression** vs `58d0394` (`sp=0E`, `sh=0`). |
| **`Wave 7.7`** (`48623eb`) | **100% passive 3D standardization, `P26`, standalone `STRING` `S4` gate, white-box anti-sticking, two-stage silkscreen flow & `Candis` pure red-copper palette**: `passive-3d.js` binds 13 verified official 3D models (`0201–1206` R/C & `L0201/L0402/L0603`), `--live` prefers `SYS_LIB` passive hydration; new **`P26_PART_STANDARDIZATION_AND_3D`** (`--strict-3d`, BOM fragmentation, `$1N*`/`$2N*` power/switch nets); `S4` now audits standalone `STRING` functional silkscreen (`layer_id in {3,4}`, exempts off-board legends & `JLCJLC*`); `P21` flags white-box touching/sticking (`<2.0 mil`). | 5/5 complete golden boards report **`100.0%` 3D**; native `V4.1.128` WebGPU capture confirms **`8/8` `0402/0603/0805` solids**; `eprj3 153/153 + 90/90`. |
| **`Wave 7.8`** | **Clean-room synthesis inspired by official `easyeda-enhanced-pcb-skill` / `easyeda-enhanced-schematic-skill` (zero black-box · 47 MCP frozen · `pcb-ruler` 14→19 modes)**: `hs_diff_geometry.py` (concentric rounded-45° diff pairs, true round-crest & joint bus tuning, ordered pair-window sampling with `via_stagger`/`station_delta`, same-layer & Type-C `A6/B6` checks, `<90°` tangent-angle audit); `fanout_channel_gate.py` (analytical arc/oval clearance, 1:1 native `ClearanceError` parity for `11.8 mil` outline & `PROHIBIT` overlap, non-summing contiguous channel capacity, near-pad escape gate, `<=26 mil` return stitching); `corridor_power_audit.py` (RS-274X return-corridor projection wired into `tapeout_signoff`, IPC-2221 branch current/IR budget, 4-wire Kelvin audit); `sch_links_guard.py` (declarative `sch-compose/v1` `links` + filter/CC/VBUS/XTAL topology guards). | `ruff 0`, `MCP=47`, AST zero-black-box, `+66` new tests passing. |

### `Candis-ESP32S31` Pure Red-Copper Dual-Color Palette (`Wave 7.7`)

Keep `GND` and power `FILL` copper blocks native red copper (`specialColor = null`, no yellow/cyan/orange patches over power copper/pads); highlight ONLY two critical classes board-wide: HS diff pairs (`#00FF00`) and `50Ω` RF traces (`#FFFF00`).

---

## Verified Real-Board Gallery (`Wave 7.8` · Native WebGPU 3D & 2D)

All images live under [`docs/assets/showcase_v761/`](docs/assets/showcase_v761/) and [`docs/assets/showcase_v78/`](docs/assets/showcase_v78/) (`<= 350 KB` each, EXIF stripped).

| Board & Specs | 3D Iso | 3D Top / Bottom | 2D Copper |
| :--- | :---: | :---: | :---: |
| **`TitanEdge-S31-4G-NFC 6L`**<br>`86×58mm R3.0` · `254` parsed (**`243/243 = 100%` 3D**) · `JLC06161H-3313`<br>`ESP32-S31` + `EG800AK` 4G/GNSS + `PN532` NFC + `LAN8720A` 100M ETH + triple Buck + `3×` fiducials<br>`189/189 (100%)`, companion **`94 A`**, native **`pcb_drc 0` (126 rules)**, `S4=0`, `solder 0E/0W`, `shadow 0`, **6L LVS `PASS` (1,093 drills)** | <img src="docs/assets/showcase_v78/titanedge_3d_iso.jpg" width="240" alt="TitanEdge 3D Iso"> | <img src="docs/assets/showcase_v78/titanedge_3d_top.jpg" width="210" alt="TitanEdge 3D Top"><br><img src="docs/assets/showcase_v78/titanedge_3d_bottom.jpg" width="210" alt="TitanEdge 3D Bottom"> | <img src="docs/assets/showcase_v78/titanedge_2d.jpg" width="220" alt="TitanEdge 2D Copper"> |
| **`CoreH7-SDRAM-RF 6L`**<br>`72×50mm` · `116` parts · `JLC06161H-3313`<br>`STM32H743IIT6` + backside 32MB TSOP-54 SDRAM + `W25Q128` + `SX1262` LoRa 50Ω SMA + dual CAN-FD + 40P RGB565<br>Native `sch_drc 0/0`, **`pcb_drc 0`**, `5/5` pours (`0` dead), `solder 0E/0W`, `shadow 0`, **6L copper LVS `PASS`** (116/116), 3 live dual-screen recordings | <img src="docs/assets/showcase_v761/coreh7_3d_iso.jpg" width="240" alt="CoreH7 3D Iso"> | <img src="docs/assets/showcase_v761/coreh7_3d_top.jpg" width="210" alt="CoreH7 3D Top"><br><img src="docs/assets/showcase_v761/coreh7_3d_bottom.jpg" width="210" alt="CoreH7 3D Bottom"> | <img src="docs/assets/showcase_v761/coreh7_2d.png" width="220" alt="CoreH7 2D Copper"> |
| **`ESP32-P4+C6 Media 6L v3`**<br>`76×52mm` · `225` parts / `8` sheets<br>`171/171 (100%)`, `11/11` HS diff (`P18=0E/0W`, `78.3%`), `7/7` guarded pours (`0` dead / `0` slivers), `300` GND vias<br>Native `sch_drc 0/0/0`, **`pcb_drc 0`**, `solder 0E/0W`, `shadow 0`, **6L copper LVS `PASS (full)`**, `Gerber 770.9 KB` | <img src="docs/assets/showcase_v761/esp32p4_3d_iso.jpg" width="240" alt="ESP32-P4 3D Iso"> | <img src="docs/assets/showcase_v761/esp32p4_3d_top.jpg" width="210" alt="ESP32-P4 3D Top"><br><img src="docs/assets/showcase_v761/esp32p4_3d_bottom.jpg" width="210" alt="ESP32-P4 3D Bottom"> | <img src="docs/assets/showcase_v761/esp32p4_2d.png" width="220" alt="ESP32-P4 2D Copper"> |
| **`PocketEdge-S3-Mini v2 candis`**<br>`40×30mm R2.2` · `88` parts (**`57×0201`**)<br>2.4GHz ceramic antenna + IPEX `±135°` Y-switch, 6L RF keepout + `28`-via GND fence, Candis 4-color (`GND=null`, 16 key nets)<br>Native `sch_drc 0/0/0`, **`pcb_drc 0`**, `5/5` pours (`0` dead), `P21=0E/2W`, `solder 0E/0W`, `shadow 0`, **6L LVS `0` err** | <img src="docs/assets/showcase_v761/pocketedge_3d_iso.jpg" width="240" alt="PocketEdge 3D Iso"> | <img src="docs/assets/showcase_v761/pocketedge_3d_top.jpg" width="210" alt="PocketEdge 3D Top"><br><img src="docs/assets/showcase_v761/pocketedge_3d_bottom.jpg" width="210" alt="PocketEdge 3D Bottom"> | <img src="docs/assets/showcase_v761/pocketedge_2d.png" width="220" alt="PocketEdge 2D Copper"> |
| **`MiniPSU-PD65 4L`**<br>`68×46mm` · `99` parts · `JLC04161H-7628`<br>65W USB-C PD + dual Buck `TPS54560`/`MP2451` + `11` solid `FILL` power blocks + Amass XT30<br>`P21=0E/0W`, `solder 0E/0W`, `shadow 0`, `pcb-audit 0E/5W`, `8/8` pours (`0` dead), **4L LVS `PASS`**, 3D `VERIFIED` | <img src="docs/assets/showcase_v761/minipsu_3d_iso.jpg" width="240" alt="MiniPSU 3D Iso"> | <img src="docs/assets/showcase_v761/minipsu_3d_top.jpg" width="210" alt="MiniPSU 3D Top"><br><img src="docs/assets/showcase_v761/minipsu_3d_bottom.jpg" width="210" alt="MiniPSU 3D Bottom"> | <img src="docs/assets/showcase_v761/minipsu_2d.png" width="220" alt="MiniPSU 2D Copper"> |

<img src="docs/assets/showcase_v78/titanedge_before_after_3d.jpg" width="760" alt="TitanEdge Wave 7.7 3D Standardization Before vs After">

<img src="docs/assets/showcase_v78/titanedge_native_0drc.jpg" width="372" alt="TitanEdge Native 0-DRC"> <img src="docs/assets/showcase_v78/titanedge_plugin_94a.jpg" width="372" alt="TitanEdge Companion Plugin 94 A">

<img src="docs/assets/showcase_v761/esp32p4_guarded_pour.jpg" width="760" alt="ESP32-P4+C6 L1 Guarded Outer GND Pour">

### Honest Boundaries (Incl. Baseline & Ongoing Stress Test)

- **`TitanEdge-S31-4G-NFC 6L`**: inherits two v1 Buck SW auto net names (`$1N79`/`$1N80`, `P26` warning only, LVS unaffected); 6 bottom `L4` standalone strings use `mirror:false` for forward-readable WebGPU 3D; physical fab bring-up pending.
- **`CoreH7-SDRAM-RF 6L`**: 1 discrete RX `P18` warning (`USB` `86.4%` PASS); `P20` 6 EPAD `off_45` / 2 `staircase` / 5 `detour`; VNA & bring-up pending.
- **`PocketEdge-S3-Mini v2 candis`**: offline `eprj3` flags 38 intentionally unmarked NC pins and a `FILL_VBUS_PROT_IN_L1` note.
- **`MiniPSU-PD65 4L`**: `cp4_verify.json` logs 4 duplicate `layerId:12` M3 cutout `Hole` `otherClearance` hints (4 physical corner holes verified in `GKO`/3D); upstream `sch/s5` has 19 unmarked NC pins.
- **`EdgeGate-S3-4L`** (baseline): `4L` · `96` real `SYS_LIB` parts, native `sch_drc 0/0/0` + `pcb_drc 0` + `12/12` pours, `skew=0.00 mil`, `98.4 MASTER`.
- **TaishanPi 4M RK3588 (`12L` stress test — ongoing, NOT claimed complete)**: `s13_modular_verified` 47-sheet A3 / `1,497` parts / `6,032` pins (`0` err / `0` dangling, `G_SCH18` `282→0`, loops `18→0`); Stage 3A `683/1,010` nets, `14/14` pours, `Clearance=0`, `67/67` diff `P18` green; Stage 3B `688/1,010` (`-372` collar vias, `16/16` pours, `ARTWORK_SHORT=0`); remaining `327` / `322` nets gated by pure `14/8 mil` through-via ceiling.

---

## Canonical Agent-Authored Path (`47` Active MCP Tools)

```mermaid
flowchart TD
    S["Start: agent-eda roadmap --path PROJ / eda_workflow_check"] --> P0["Phase 0: 5-Table Freeze, LCSC Pin Hydration & 22-Stackup SI"]
    P0 --> P1["Phase 1: sch-compose / draw-sch / sch-build -> pinmux-check -> sch-audit (G_SCH1..19) -> native sch-drc"]
    P1 --> P2["Phase 2: 19-mode pcb-ruler (incl. Wave 7.8 rounded45_pair / round_tune / check_channels / near_fanout / return_stitch) -> draw-pcb"]
    P2 --> P3["Phase 3: guarded outer GND pour + ground-stitch + Stage C STRING silk -> pcb-audit (P1..P26 --strict-3d)"]
    P3 --> P4["Phase 4: client-verify --pcb-drc --export-fab (3D VERIFIED) -> tapeout-signoff (0/1/2) -> handoff"]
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

## Testing & Verification (`Wave 7.8`)

```bash
(cd vendor/easyeda-eprj3 && npm test)
uv run ruff check src tests evals scripts
uv run pytest -v
```

- `ruff check src tests evals scripts`: **`All checks passed!`**
- `pytest -q` (dual-OS GitHub Actions CI **`52969559788`**): **`735 passed, 7 skipped, 0 failed`** (`742` total)
- `vendor/easyeda-eprj3`: `smoke.js` **`153/153`**, `dfm.js` **`90/90`**
- `validate-schemas`: **`47/47/47` · `0` violations**; `deterministic-mcp`: **`6/6 PASS`** (`47` tools)
- Golden calibration: 5/5 complete golden boards **`100.0%` 3D**, `+0` new white-box errors across 9/9 boards, native `V4.1.128` 3D **`8/8` `0402/0603/0805` solids**

Part of the `agent-*` automation suite alongside [`agent-mcu-flow`](https://github.com/linxi27667/agent-mcu-flow), [`agent-browser-bridge`](https://github.com/linxi27667/agent-browser-bridge), [`agent-desktop`](https://github.com/linxi27667/agent-desktop), and [`agent-mobile-auto`](https://github.com/linxi27667/agent-mobile-auto).

See [`docs/AGENT_PATH_MAP.md`](docs/AGENT_PATH_MAP.md), [`docs/PLUGIN_AND_BASE_CHARTER.md`](docs/PLUGIN_AND_BASE_CHARTER.md), and [`skills/agent-eda-flow/SKILL.md`](skills/agent-eda-flow/SKILL.md) (16 open-source hardware & 4-layer EMC manuals).
