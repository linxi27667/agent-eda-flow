<div align="center">

# AgentEDA-Flow (`agent-eda-flow`)

**Deleted 70,820 lines of black-box autorouters — let AI draft 6-layer, 254-part, 0-DRC boards in EasyEDA Pro using 19 deterministic CAD rulers.**

[![Release v4.0.1](https://img.shields.io/badge/Release-v4.0.1_(Wave_8.0)-0E6B47.svg)](https://github.com/linxi27667/agent-eda-flow/releases/tag/v4.0.1)
[![Companion .eext](https://img.shields.io/badge/EasyEDA_Pro-.eext_v4.0.1-0066FF.svg)](https://github.com/linxi27667/agent-eda-flow/releases/download/v4.0.1/agent-eda-flow-companion-4.0.1.eext)
[![Demo Video](https://img.shields.io/badge/4K60_Demo_Video-Bilibili-FB7299.svg)](https://www.bilibili.com/video/BV1YB2YzEEdY/)
[![Live Showcase](https://img.shields.io/badge/Live_Showcase-GitHub_Pages-2563EB.svg)](https://linxi27667.github.io/agent-eda-flow/)
[![MCP Server](https://img.shields.io/badge/MCP-47_Tools-0F766E.svg)](src/agent_eda_flow/mcp_server.py)
[![CI](https://github.com/linxi27667/agent-eda-flow/actions/workflows/ci.yml/badge.svg)](https://github.com/linxi27667/agent-eda-flow/actions/workflows/ci.yml)
[![Tests](https://img.shields.io/badge/Tests-777_Passed-16A34A.svg)](https://github.com/linxi27667/agent-eda-flow/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

[**4K60 Demo Video (Bilibili)**](https://www.bilibili.com/video/BV1YB2YzEEdY/) · [**Judges 3-Min Guide (CN)**](docs/JUDGES_GUIDE.md) · [**Live Interactive Showcase**](https://linxi27667.github.io/agent-eda-flow/) · [**Download `.eext v4.0.1`**](https://github.com/linxi27667/agent-eda-flow/releases/download/v4.0.1/agent-eda-flow-companion-4.0.1.eext) · [**Acceptance Table**](ACCEPTANCE.md) · [**Agent Skill**](SKILL.md) · [**中文文档**](README.md)

<br>

<a href="https://linxi27667.github.io/agent-eda-flow/">
  <img src="https://raw.githubusercontent.com/linxi27667/agent-eda-flow/media/hero_demo.webp" width="900" alt="AgentEDA-Flow v4.0.0 15s Highlight Demo: 4 Boards 2,064 Parts -> AI Schematic & 6L PCB Routing -> 0 Unrouted / 126-Rule Native 0-DRC -> Companion Plugin 94 A -> WebGPU 3D">
</a>

<sub>15s live demo loop: 4 boards / 2,064 parts → dual-screen AI schematic & 6L PCB routing → TitanEdge-S31 V1 <b>0 unrouted / 126-rule native 0-DRC</b> → Companion Plugin <b>94 A</b> → WebGPU 3D <b>243/243 100% solids</b> (<a href="https://www.bilibili.com/video/BV1YB2YzEEdY/">Full 4K60 Demo Video</a> · <a href="https://linxi27667.github.io/agent-eda-flow/">Interactive Showcase</a>)</sub>

</div>

---

### Real Eye · Real Ruler · Iron Gate — Zero-Black-Box EDA (`v4.0.1` · Wave 8.0)

All **12 legacy black-box auto-placers/auto-routers were physically removed in `v7.0` (`-70,820` lines)** — `pcb-place`, `pcb-route`, and `auto-layout` exit `2` by design. Pure Python 3.11+ reads and writes V4 EasyEDA Pro `.eprj3` / `.epro2` files in `<0.5s` with **zero runtime dependencies** (`dependencies = []`), while every placement, fanout, corner, via, and copper pour decision stays 100% transparent under the engineer & AI Agent (see [Agent-Authored Drawing](docs/AGENT_DRAWING.md) · [`DESIGN.md`](DESIGN.md)):

- **Real Eye**: `47` atomic stdio MCP tools (`47/47/47` OpenAI / Anthropic / Gemini Schema zero violations) + **`.eext v4.0.1` EasyEDA Pro Companion Extension** ([`extension/`](extension/README.md)) + **Native WebGPU 4-angle 3D capture (`review_3d: VERIFIED`)**.
- **Real Ruler**: `sch-compose` (0-token compact `carbon-a4` modules + Wave 7.8 declarative `links`) + **19-mode deterministic `pcb-ruler`** (`place_array`, `place_relative`, `via_pockets`, `qfn_escape`, `diff_pair`, `diff_bundle`, `bga_fanout`, `corridor`, `bus_river`, `power_fanout`, `via_fence`, `prune_redundant`, `gloss`, `bundle_inspect`, plus Wave 7.8 `rounded45_pair`, `round_tune`, `check_channels`, `near_fanout`, `return_stitch`).
- **Iron Gate (Honest Tri-State `0 / 1 / 2`)**: Schematic `G_SCH1..19` → PCB `P1..P26` (`--strict-3d` 100% 3D models, standalone `STRING` `S4`, white-box anti-sticking, dual-side solderability/shadow, Wave 7.8 1:1 native clearance parity) → Shapely RS-274X real-copper LVS & return-corridor projection → EasyEDA Pro native DRC. Missing evidence or unavailable `geometry` exits `2` (`UNMEASURED`); offline `PASS` never authorizes manufacturing release. See [W0–W1](docs/W01_VERIFICATION.md) · [W2 LVS](docs/W02_ARTWORK_LVS.md) · [W3 Native](docs/W03_NATIVE_VERIFICATION.md) · [W4 SPICE](docs/W04_SPICE_VERIFICATION.md) · [W5 Optimizer](docs/W05_CANDIDATE_OPTIMIZER.md) · [W6 Contracts](docs/W06_MODULE_CONTRACTS.md).

<img src="docs/assets/showcase_v78/titanedge_before_after_3d.jpg" width="820" alt="TitanEdge Wave 7.7 3D Standardization Before vs After">

<img src="docs/assets/showcase_v78/titanedge_native_0drc.jpg" width="404" alt="TitanEdge Native 0-DRC"> <img src="docs/assets/showcase_v78/titanedge_plugin_94a.jpg" width="404" alt="TitanEdge Companion Plugin 94 A">

---

## 30-Second Onboarding (Pick Your Path)

- **Path A — Zero-Python 10s Companion Extension**: Download [`agent-eda-flow-companion-4.0.1.eext`](https://github.com/linxi27667/agent-eda-flow/releases/download/v4.0.1/agent-eda-flow-companion-4.0.1.eext) (`288 KB`, zero external permissions, fixes Issue #1 DRC grouping & 132-part honest BOM snapshot) and import into EasyEDA Pro, or open [`extension/iframe/index.html`](extension/iframe/index.html) directly in any browser with its built-in demo board.
- **Path B — One-Line Skill & 47-Tool MCP Install**:
  ```bash
  # Install Agent Skill + 16 hardware/EMC playbooks (Claude Code / Cursor / Codex / Antigravity)
  npx skills add linxi27667/agent-eda-flow

  # macOS / Linux one-line setup (uv preferred, pip fallback)
  curl -fsSL https://raw.githubusercontent.com/linxi27667/agent-eda-flow/main/scripts/setup.sh | bash
  ```
  ```powershell
  # Windows one-line setup (uv preferred, pip fallback)
  irm https://raw.githubusercontent.com/linxi27667/agent-eda-flow/main/scripts/setup.ps1 | iex
  ```
  Or use the built-in **30-second 5-client configurator** (`claude | cursor | codex | antigravity | windsurf | all`, keeping all 47 MCP tools strictly frozen):
  ```bash
  uv run agent-eda init-mcp --client all            # env doctor + zero-write JSON/TOML preview
  uv run agent-eda init-mcp --client cursor --apply # atomic merge with automatic .bak backup
  ```
- **Path C — 2-Second 4-Board Verification Suite & 10-Second Free-Fab Cost Guard**:
  ```bash
  git clone https://github.com/linxi27667/agent-eda-flow.git && cd agent-eda-flow
  uv sync --extra dev
  uv run python scripts/run_competition_cases.py --out-dir out/competition_demo
  uv run agent-eda tapeout-signoff --path examples/case1-555-typec-breath-led/board_eprj3 --benchmark-mutations

  # 10s JLCPCB free-coupon & SMT basic-part savings comparison (zero-CDN HTML report)
  uv run agent-eda fab-cost --path examples/case2-4layer-mcu-emc-audit/faulty_board --html out/case2_faulty_cost.html
  uv run agent-eda fab-cost --path examples/case2-4layer-mcu-emc-audit/fixed_board  --html out/case2_fixed_cost.html

  # Wave 8.0 hot-pluggable optional modules & toggleable ngspice simulation (47 MCP tools preserved)
  uv run agent-eda plugin list
  uv run agent-eda plugin enable sim
  uv run agent-eda sim examples/case1-555-typec-breath-led/board_eprj3 --html out/sim.html
  uv run agent-eda plugin scaffold my-check --target-dir .agent-eda/plugins
  ```
  `fab-cost` flags `faulty_board` as **`FAIL`** (2 signal via-in-pads + `0.203mm` drill + 4 basic swaps, 5-board order **`¥355~¥644 → ¥80~¥110`**) vs `fixed_board` as **`PASS`** (**`4L free coupon, 5 pcs ¥0`**, order `¥120~¥179`). See [**Wave 8.0 Hot-Pluggable Modules & Optional Sim Guide**](docs/HOTPLUG_PLUGINS.md) for drop-in `.py` plugin authoring, per-call `--with-plugins` overrides, and real `ngspice` waveform verification.

### Copy-Paste Prompts for Your AI Agent

> **Prompt 1 · Plan & Author a New Multilayer Board**
> ```text
> Use agent-eda-flow to design a 6-layer (JLC06161H-3313, 70x50mm) ESP32-S3 + USB-C + RS485 + 24V-to-3.3V Buck controller board:
> 1. Run roadmap, impedance, and lcsc-pins / SYS_LIB first to freeze real MPNs, pinouts, stackup widths, and thermal/TVS ledgers (never fabricate pins).
> 2. Draft a clean carbon-a4 schematic with sch-compose (zero dashed-box wire piercing), pass ERC 0/0 and sch-audit --strict-opc --strict-visual --strict-craftsmanship, then pause for my approval.
> 3. Follow 70% placement / 30% routing and the two-stage silkscreen flow using the 19-mode pcb-ruler + draw-pcb — never call legacy auto-routers.
> ```

> **Prompt 2 · Pre-Tapeout Hard Audit & Free-Fab / BOM Savings Report**
> ```text
> Use agent-eda-flow to run a strict pre-tapeout review on <PROJECT_PATH>:
> 1. Run review, fab-cost, bom-optimize, pi-audit, pcb-audit --strict-3d, and tapeout-signoff.
> 2. Report tri-state verdicts (PASS/FAIL/UNMEASURED), exact error coordinates, JLCPCB free-coupon redlines (size/VIPPO/min drill), 3D model coverage, LCSC basic-part fee savings, and standalone silk/solderability risks.
> 3. Mark any unexecuted check UNMEASURED (never fabricate DRC results) and rank minimal fix patches by severity and cost savings.
> ```

---

## Verified Real-Board Gallery (`Wave 7.8` · Native WebGPU 3D & 2D)

All images live under [`docs/assets/showcase_v78/`](docs/assets/showcase_v78/) and [`docs/assets/showcase_v761/`](docs/assets/showcase_v761/) (`<= 350 KB` each, EXIF stripped).

| Board & Specs | 3D Iso | 3D Top / Bottom | 2D Copper |
| :--- | :---: | :---: | :---: |
| **`TitanEdge-S31-4G-NFC 6L`**<br>`86×58mm R3.0` · `254` parsed (**`243/243 = 100%` 3D**) · `JLC06161H-3313`<br>`ESP32-S31` + `EG800AK` 4G/GNSS + `PN532` NFC + `LAN8720A` 100M ETH + triple Buck + `3×` fiducials<br>`189/189 (100%)`, companion **`94 A`**, native **`pcb_drc 0` (126 rules)**, `S4=0`, `solder 0E/0W`, `shadow 0`, **6L LVS `PASS` (1,093 drills)** | <img src="docs/assets/showcase_v78/titanedge_3d_iso.jpg" width="240" alt="TitanEdge 3D Iso"> | <img src="docs/assets/showcase_v78/titanedge_3d_top.jpg" width="210" alt="TitanEdge 3D Top"><br><img src="docs/assets/showcase_v78/titanedge_3d_bottom.jpg" width="210" alt="TitanEdge 3D Bottom"> | <img src="docs/assets/showcase_v78/titanedge_2d.jpg" width="220" alt="TitanEdge 2D Copper"> |
| **`CoreH7-SDRAM-RF 6L`**<br>`72×50mm` · `116` parts · `JLC06161H-3313`<br>`STM32H743IIT6` + backside 32MB TSOP-54 SDRAM + `W25Q128` + `SX1262` LoRa 50Ω SMA + dual CAN-FD + 40P RGB565<br>Native `sch_drc 0/0`, **`pcb_drc 0`**, `5/5` pours (`0` dead), `solder 0E/0W`, `shadow 0`, **6L copper LVS `PASS`** (116/116) | <img src="docs/assets/showcase_v761/coreh7_3d_iso.jpg" width="240" alt="CoreH7 3D Iso"> | <img src="docs/assets/showcase_v761/coreh7_3d_top.jpg" width="210" alt="CoreH7 3D Top"><br><img src="docs/assets/showcase_v761/coreh7_3d_bottom.jpg" width="210" alt="CoreH7 3D Bottom"> | <img src="docs/assets/showcase_v761/coreh7_2d.png" width="220" alt="CoreH7 2D Copper"> |
| **`ESP32-P4+C6 Media 6L v3`**<br>`76×52mm` · `225` parts / `8` sheets<br>`171/171 (100%)`, `11/11` HS diff (`P18=0E/0W`, `78.3%`), `7/7` guarded pours (`0` dead / `0` slivers), `300` GND vias<br>Native `sch_drc 0/0/0`, **`pcb_drc 0`**, `solder 0E/0W`, `shadow 0`, **6L copper LVS `PASS (full)`**, `Gerber 770.9 KB` | <img src="docs/assets/showcase_v761/esp32p4_3d_iso.jpg" width="240" alt="ESP32-P4 3D Iso"> | <img src="docs/assets/showcase_v761/esp32p4_3d_top.jpg" width="210" alt="ESP32-P4 3D Top"><br><img src="docs/assets/showcase_v761/esp32p4_3d_bottom.jpg" width="210" alt="ESP32-P4 3D Bottom"> | <img src="docs/assets/showcase_v761/esp32p4_2d.png" width="220" alt="ESP32-P4 2D Copper"> |
| **`PocketEdge-S3-Mini v2 candis`**<br>`40×30mm R2.2` · `88` parts (**`57×0201`**)<br>2.4GHz ceramic antenna + IPEX `±135°` Y-switch, 6L RF keepout + `28`-via GND fence, Candis palette (`GND=null`)<br>Native `sch_drc 0/0/0`, **`pcb_drc 0`**, `5/5` pours (`0` dead), `P21=0E/2W`, `solder 0E/0W`, `shadow 0`, **6L LVS `0` err** | <img src="docs/assets/showcase_v761/pocketedge_3d_iso.jpg" width="240" alt="PocketEdge 3D Iso"> | <img src="docs/assets/showcase_v761/pocketedge_3d_top.jpg" width="210" alt="PocketEdge 3D Top"><br><img src="docs/assets/showcase_v761/pocketedge_3d_bottom.jpg" width="210" alt="PocketEdge 3D Bottom"> | <img src="docs/assets/showcase_v761/pocketedge_2d.png" width="220" alt="PocketEdge 2D Copper"> |
| **`MiniPSU-PD65 4L`**<br>`68×46mm` · `99` parts · `JLC04161H-7628`<br>65W USB-C PD + dual Buck `TPS54560`/`MP2451` + `11` solid `FILL` power blocks + Amass XT30<br>`P21=0E/0W`, `solder 0E/0W`, `shadow 0`, `pcb-audit 0E/5W`, `8/8` pours (`0` dead), **4L LVS `PASS`**, 3D `VERIFIED` | <img src="docs/assets/showcase_v761/minipsu_3d_iso.jpg" width="240" alt="MiniPSU 3D Iso"> | <img src="docs/assets/showcase_v761/minipsu_3d_top.jpg" width="210" alt="MiniPSU 3D Top"><br><img src="docs/assets/showcase_v761/minipsu_3d_bottom.jpg" width="210" alt="MiniPSU 3D Bottom"> | <img src="docs/assets/showcase_v761/minipsu_2d.png" width="220" alt="MiniPSU 2D Copper"> |

<img src="docs/assets/showcase_v761/esp32p4_guarded_pour.jpg" width="760" alt="ESP32-P4+C6 L1 Guarded Outer GND Pour">

### Honest Boundaries (Incl. Baseline & Ongoing Stress Test)

- **`TitanEdge-S31-4G-NFC 6L`**: inherits two v1 Buck SW auto net names (`$1N79`/`$1N80`, `P26` warning only, LVS unaffected); 6 bottom `L4` standalone strings use `mirror:false` for forward-readable WebGPU 3D; physical fab bring-up pending.
- **`CoreH7-SDRAM-RF 6L`**: 1 discrete RX `P18` warning (`USB` `86.4%` PASS); `P20` 6 EPAD `off_45` / 2 `staircase` / 5 `detour`; VNA & bring-up pending.
- **`PocketEdge-S3-Mini v2 candis`**: offline `eprj3` flags 38 intentionally unmarked NC pins and a `FILL_VBUS_PROT_IN_L1` note.
- **`MiniPSU-PD65 4L`**: `cp4_verify.json` logs 4 duplicate `layerId:12` M3 cutout `Hole` `otherClearance` hints (4 physical corner holes verified in `GKO`/3D); upstream `sch/s5` has 19 unmarked NC pins.
- **`EdgeGate-S3-4L`** (baseline): `4L` · `96` real `SYS_LIB` parts, native `sch_drc 0/0/0` + `pcb_drc 0` + `12/12` pours, `skew=0.00 mil`, `98.4 MASTER`.
- **TaishanPi 4M RK3588 (`12L` stress test — ongoing, NOT claimed complete)**: `s13_modular_verified` 47-sheet A3 / `1,497` parts / `6,032` pins (`0` err / `0` dangling); Stage 3B `688/1,010` (`-372` collar vias, `16/16` pours, `ARTWORK_SHORT=0`, `67/67` diff `P18` green); remaining `322` nets gated by pure `14/8 mil` through-via ceiling.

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

<details>
<summary><b>Expand: Wave 7.5 → 7.9 Engineering Milestones & Candis Red-Copper Standard</b></summary>

<br>

| Milestone | Key Engineering Upgrade | Verification |
| :--- | :--- | :--- |
| **`Wave 7.5`** (`8518b9c`) | 3-layer envelope (pad + silk + body) eliminating `P21` / `D013` body collisions; rounded-outline edge-connector `P22` / `D014` overhang gate; 2D audit red error boxes; automatic bottom silk `mirror=True`; `D004 fpVias`; `P23–P25` DFM/health profile; native `net_attrs` coloring. | Eliminates 3D enclosure/connector overhang blind spots. |
| **`Wave 7.5.1`** (`a29ff7b`) | Native WebGPU 4-angle 3D capture (`mil` camera + auto-crop, `review_3d: VERIFIED`); OBB SAT / hollow connector cavity exemption / `L11` closure / `P17` / `P22` calibrated on **9 open-source golden boards** (anchored on `Candis-ESP32S31`); artisan primitives (`via_tented: true`, `fills`, `silk_texts`, `hide_designators`) & `place_relative`. | Zero false positives on hollow cavities; repeatable 3D review. |
| **`Wave 7.6`** (`58d0394`) | Cross-board deterministic rulers (`via_pockets`, `prune_redundant`, `qfn_escape`) + P4 solder-mask dam guard; `outer_layer_gnd_pour: "guarded"` (18 mil HS diff / 20 mil crystal guards, `PROHIBIT ["COPPER","POUR"]` inheritance, `keep_island: false`); vendored `eprj3` `L010`/`L008`/`D010` fixes; **3-round `<1%` plateau stop-loss iron rule**. | `ESP32-P4+C6` achieves `0` dead / `0` slivers / `0` unstitched. |
| **`Wave 7.6.1`** (`bb43ad1`) | Dual-side per-pad OBB **`solderability_pad_clearance`** (cross-side `L12` TH ↔ opposite SMD `<6.0 mil` error; exempts ±135° RF Y-switch shared pads) and **`tall_connector_solder_shadow`** (`<8.0 mil` warning). | **9/9 golden boards `delta = +0` zero regression** vs `58d0394` (`sp=0E`, `sh=0`). |
| **`Wave 7.7`** (`48623eb`) | **100% passive 3D standardization, `P26`, standalone `STRING` `S4` gate, white-box anti-sticking, two-stage silkscreen flow & `Candis` pure red-copper palette**: `passive-3d.js` binds 13 verified official 3D models (`0201–1206` R/C & `L0201/L0402/L0603`), `--live` prefers `SYS_LIB` passive hydration; new **`P26_PART_STANDARDIZATION_AND_3D`** (`--strict-3d`, BOM fragmentation, `$1N*`/`$2N*` power/switch nets); `S4` audits standalone `STRING` silkscreen (`layer_id in {3,4}`); `P21` flags white-box sticking (`<2.0 mil`). | 5/5 complete golden boards **`100.0%` 3D**; native `V4.1.128` WebGPU confirms **`8/8` `0402/0603/0805` solids**; `eprj3 153/153 + 90/90`. |
| **`Wave 7.8`** | **Clean-room synthesis inspired by official `easyeda-enhanced-pcb-skill` / `easyeda-enhanced-schematic-skill` (zero black-box · 47 MCP frozen · `pcb-ruler` 14→19 modes)**: `hs_diff_geometry.py`, `fanout_channel_gate.py`, `corridor_power_audit.py`, `sch_links_guard.py`. | `ruff 0`, `MCP=47`, AST zero-black-box, `+66` new tests passing. |
| **`Wave 7.9`** | **JLCPCB Free-Fab & SMT Cost Guard, 5-Client 30s MCP Quickstart & Portable Distribution**: `fab_cost_audit.py` (`agent-eda fab-cost` with zero-CDN HTML report), `mcp_quickstart.py` (`agent-eda init-mcp` env doctor + `.bak` atomic merge across Claude/Cursor/Codex/Antigravity/Windsurf), root `SKILL.md`, `docs/JUDGES_GUIDE.md`, and `packaging/` portable bundle. | `faulty_board FAIL ¥355~644→¥80~110` vs `fixed_board PASS 5 pcs ¥0`; `MCP=47/47/47` strictly frozen; zero-CDN UI gate `0` violations. |

**`Candis-ESP32S31` Pure Red-Copper Dual-Color Palette**: Keep `GND` and power `FILL` copper native red (`specialColor = null`); highlight ONLY HS diff pairs (`#00FF00`) and `50Ω` RF traces (`#FFFF00`).

</details>

<details>
<summary><b>Expand: Full CLI Workflow & Extension Build Commands</b></summary>

<br>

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
uv run agent-eda fab-cost --path examples/case2-4layer-mcu-emc-audit/faulty_board --html out/case2_faulty_cost.html
uv run agent-eda client-verify --path out/manual_link_pcb --pcb-drc --export-fab out/fab
uv run agent-eda tapeout-signoff --path examples/case2-4layer-mcu-emc-audit/fixed_board --benchmark-mutations

# 30s MCP Quickstart, MCP Server (47 tools), Schema validation & Companion Extension (.eext v4.0.0)
uv run agent-eda init-mcp --client all
uv run python evals/multi_model_bench.py --mode validate-schemas
uv run python evals/multi_model_bench.py --mode deterministic-mcp
uv run python scripts/build_extension.py
uv run agent-eda mcp
```

</details>

## Testing & Verification (`v4.0.0` · Wave 7.9)

```bash
(cd vendor/easyeda-eprj3 && npm test)
uv run ruff check src tests evals scripts packaging/pyinstaller_entry.py
uv run pytest -v
```

- `ruff check src tests evals scripts packaging/pyinstaller_entry.py`: **`All checks passed!`**
- `pytest -q`: **`748 passed, 2 skipped, 0 failed`** (`750` total; dual-OS GitHub Actions CI)
- `vendor/easyeda-eprj3`: `smoke.js` **`153/153`**, `dfm.js` **`90/90`** ([`vendor/easyeda-eprj3`](vendor/easyeda-eprj3))
- `validate-schemas`: **`47/47/47` · `0` violations**; `deterministic-mcp`: **`6/6 PASS`** (`47` tools)
- Golden calibration: 5/5 complete golden boards **`100.0%` 3D**, `+0` new white-box errors across 9/9 boards, native `V4.1.128` 3D **`8/8` `0402/0603/0805` solids**

Part of the `agent-*` automation suite alongside [`agent-mcu-flow`](https://github.com/linxi27667/agent-mcu-flow), [`agent-browser-bridge`](https://github.com/linxi27667/agent-browser-bridge), [`agent-desktop`](https://github.com/linxi27667/agent-desktop), and [`agent-mobile-auto`](https://github.com/linxi27667/agent-mobile-auto).

See [`docs/AGENT_PATH_MAP.md`](docs/AGENT_PATH_MAP.md), [`docs/PLUGIN_AND_BASE_CHARTER.md`](docs/PLUGIN_AND_BASE_CHARTER.md), [`SKILL.md`](SKILL.md), and [`skills/agent-eda-flow/SKILL.md`](skills/agent-eda-flow/SKILL.md) (16 open-source hardware & 4-layer EMC manuals).
