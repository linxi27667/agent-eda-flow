---
name: agent-eda-flow
description: "Zero-black-box agent-authored schematic, multilayer PCB (4L/6L/8L+), and physical verification skill for EasyEDA Pro (.eprj3/.epro2) — 47 stdio MCP tools, 19 deterministic CAD drafting rulers, native WebGPU 3D/DRC gates, Shapely RS-274X copper LVS, and 16 hardware/EMC manuals."
version: 4.0.0
license: MIT
---

# AgentEDA-Flow (`v4.0.0`)

**Zero-Black-Box Agent-Authored EDA Base, Physical Verification MCP Platform & Companion Extension for EasyEDA Pro (`.eprj3` / `.epro2`).**

> **Philosophy — Real Eye · Real Ruler · Iron Gate（「真眼 · 真尺 · 铁闸」）**
> All 12 legacy black-box auto-placers / auto-routers were physically removed in `v7.0` (`-70,820` lines). Every component placement, fanout escape, trace corner, via coordinate, keepout, and copper pour decision belongs 100% to the engineer and the AI Agent — executed deterministically and verified against EasyEDA Pro native DRC, real-copper RS-274X LVS, and WebGPU 3D captures.

---

## 1. Quick Activation

```bash
# Install this Skill into Claude Code / Cursor / Codex / Antigravity / compatible hosts
npx skills add linxi27667/agent-eda-flow
```

```powershell
# Windows one-line environment & 47-tool MCP setup
irm https://raw.githubusercontent.com/linxi27667/agent-eda-flow/main/scripts/setup.ps1 | iex
```

```bash
# macOS / Linux one-line environment & 47-tool MCP setup
curl -fsSL https://raw.githubusercontent.com/linxi27667/agent-eda-flow/main/scripts/setup.sh | bash
```

- **5-Client 30-Second MCP Quickstart**: After installing, run `agent-eda init-mcp --client all` to preview copy-paste JSON/TOML snippets for Claude Code, Cursor, Codex CLI, Antigravity, and Windsurf (or `agent-eda init-mcp --client <name> --apply` to atomically merge with automatic `.bak` backup).
- **Zero-Python Companion Extension (`.eext v4.0.0`)**: Download [`agent-eda-flow-companion-4.0.0.eext`](https://github.com/linxi27667/agent-eda-flow/releases/download/v4.0.0/agent-eda-flow-companion-4.0.0.eext) and import in EasyEDA Pro (`高级(A) → 扩展管理器(E) → 导入`).
- **Full Chinese Redline Playbook**: [`skills/agent-eda-flow/SKILL.md`](skills/agent-eda-flow/SKILL.md)
- **Short Authoring Guide**: [`docs/AGENT_DRAWING.md`](docs/AGENT_DRAWING.md)
- **Source & Path Map**: [`docs/AGENT_PATH_MAP.md`](docs/AGENT_PATH_MAP.md)

---

## 2. Canonical Agent-Authored Workflow (47 Active MCP Tools)

Start every session with `agent-eda roadmap --path <PROJ>` (or MCP `eda_get_roadmap`) and never invoke legacy auto-solvers (`pcb-place` / `pcb-route` / `auto-layout` exit `2` by design) or ad-hoc `heapq`/A* routers.

| Phase | Core CLI / MCP Entry | Purpose & Hard Gate |
| :--- | :--- | :--- |
| **Phase 0 · Prep & Facts** | `roadmap`, `detect`, `parts`, `lcsc-pins`, `impedance`, `signal` (`eda_signal`) | Freeze 5-table spec, hydrate authentic LCSC / `SYS_LIB` pins (no fabricated `C99*`), compute 22 JLCPCB stackup impedances (`±0.2 mil` vs Si9000), trace nets & branches |
| **Phase 1 · Schematic** | `sch-compose` (`eda_sch_compose`), `draw-sch` (`eda_draw_sch`), `pinmux-check`, `physics`, `sch-audit`, `client-verify --doc sch` | Compact Chinese `carbon-a4` bento frames (`SHORT_DASH`, 10-unit gaps), declarative `links`, cross-module net labels, OPC cross-sheet only; pass `ERC 0/0`, `G_SCH1..19` (`--strict-opc --strict-visual --strict-craftsmanship`), native `sch-drc 0/0/0` |
| **Phase 2–4 · PCB Authoring** | `pcb-ruler` (`eda_pcb_ruler`, 19 modes), `draw-pcb` (`eda_draw_pcb`), `pcb-inspect` | **70% placement / 30% routing (IPC-7351)** & **Two-Stage Silkscreen (Stage A Place → Stage B Route & Pour → Stage C Silk)**; 19 deterministic ruler modes (`place_array`, `place_relative`, `via_pockets`, `qfn_escape`, `diff_pair`, `diff_bundle`, `bga_fanout`, `corridor`, `bus_river`, `power_fanout`, `via_fence`, `prune_redundant`, `gloss`, `bundle_inspect`, plus Wave 7.8 `rounded45_pair`, `round_tune`, `check_channels`, `near_fanout`, `return_stitch`); `outer_layer_gnd_pour: "guarded"`; Candis pure red-copper palette (`GND`/`FILL` `specialColor: null`, HS diff `#00FF00`, `50Ω` RF `#FFFF00`) |
| **Phase 5 · Iron Gate Sign-Off** | `pcb-audit`, `fab-cost`, `signoff`, `client-verify --pcb-drc --export-fab`, `tapeout-signoff`, `diff`, `ibom`, `handoff` | `P1..P26` (`--strict-3d` 100% 3D models, BOM uniformity, standalone `STRING` `S4`, white-box anti-sticking, dual-side `solderability_pad_clearance` & `tall_connector_solder_shadow`), JLCPCB free-fab & SMT cost guard (`fab-cost`), 1:1 native clearance parity (`11.8 mil` outline & `PROHIBIT`), Shapely RS-274X real-copper LVS & return-corridor projection, WebGPU 4-angle 3D `VERIFIED`, native `pcb-drc = 0`, tri-state verdict `PASS/FAIL/UNMEASURED` (`0/1/2`), C11 `board_pins.h` |

> **Pre-Tapeout Cost Self-Check (`fab-cost`)**: Before placing a fab/SMT order, run `agent-eda fab-cost --path <PROJ> --html out/fab_cost.html` to verify JLCPCB 2L/4L/6L free-coupon redlines (size, VIPPO, min drill), swap ¥15/SKU LCSC extended parts to basic parts, and export a zero-CDN cost-savings report.
>
> **Wave 8.0 Hot-Pluggable Optional Modules (`plugin` / `sim`)**: Keep core drafting fast while hot-toggling optional capabilities (`sim`, `fab-cost`, `mcu-pinmux`, `eco-diff`, `sipi-thermal`, or custom drop-in `.py` modules in `.agent-eda/plugins/`) with zero core edits — see [`docs/HOTPLUG_PLUGINS.md`](docs/HOTPLUG_PLUGINS.md):
> - `agent-eda plugin list / enable sim / disable sim / doctor / scaffold <name>` (or MCP `eda_workflow_check` with `plugin_action=...`, preserving the frozen `47` MCP surface);
> - `agent-eda sim <PROJ> --mode auto --html out/sim_report.html` (auto-discovers dividers/RC filters/LED branches, runs real `ngspice` `.op`/`.tran`/`.ac` sweeps when installed, and reports honest `UNMEASURED` exit `2` when absent).

### Four Non-Negotiable Bottom Lines
1. **No Black-Box Auto-Design**: Agent owns every coordinate, orientation, escape, layer transition, and pour polygon. Observe the **3-round `<1%` plateau stop-loss rule** — pause, freeze the best copy, and diagnose physical bottlenecks instead of thrashing.
2. **Real Parts & Honest Tri-State Facts**: Never invent pinouts, MPNs, coordinates, or DRC passes. Missing evidence or missing optional `geometry` (Shapely) exits `2` (`UNMEASURED`); offline `PASS` never auto-authorizes fabrication release.
3. **Immutable Copy-on-Write Discipline**: Never mutate source projects in place; always write to a fresh `--out` directory, reopen from disk to verify readback, and roll back via parent copies.
4. **Strict Physical & EMC Craftsmanship**: Keep `L2_GND` 100% solid beneath crystals (ST `AN2867`) and shielded buck inductors (TI `SLVA477`); never slit `L2_GND` under common-ground optocouplers; reserve full-layer `>= 100 mil` creepage + `pcb slot` only for true HV (`220VAC`) / isolated secondary barriers; keep M3 mounting holes `r >= 145 mil` copper-clear on outer layers.

---

## 3. Complete Hardware & Multilayer EMC Playbook (`16` Reference Manuals)

Load only the specific manual(s) required for the current circuit block or review stage:

### Workflow & Authoritative Threshold Sources (`2` Manuals)
| Manual | Scope & When to Load |
| :--- | :--- |
| [`skills/agent-eda-flow/references/pcb-design-workflow.md`](skills/agent-eda-flow/references/pcb-design-workflow.md) | Entering PCB layout/routing from an approved schematic: I/O contract, rule boundaries, and stage checkpoints |
| [`skills/agent-eda-flow/references/pcb-design-sources.md`](skills/agent-eda-flow/references/pcb-design-sources.md) | Authoritative lookup table for JLCPCB fab capabilities, Altium/IPC rules, and IC vendor app-note thresholds |

### Schematic Architecture, Standardization & Automation (`sch-00` – `sch-07` · `8` Manuals)
| Manual | Scope & When to Load |
| :--- | :--- |
| [`skills/agent-eda-flow/references/sch-00-peripheral-design-and-schematic-sop.md`](skills/agent-eda-flow/references/sch-00-peripheral-design-and-schematic-sop.md) | **[Core Master]** Datasheet 5-station extraction, 3 system ledgers (thermal / level-shift / TVS clamping cascade), 6-shell IC peripheral template, 10-step SOP |
| [`skills/agent-eda-flow/references/sch-01-v4-batch-sdk-crystal-and-bento-frames.md`](skills/agent-eda-flow/references/sch-01-v4-batch-sdk-crystal-and-bento-frames.md) | `>>-` Off-Page Connector rotation truth table, 4-pin crystal standard template, `#000000` dashed Bento frame zero-overflow assertions |
| [`skills/agent-eda-flow/references/sch-02-bento-layout-style-and-zero-overlap.md`](skills/agent-eda-flow/references/sch-02-bento-layout-style-and-zero-overlap.md) | 7 engineering layout rules, Bento Grid envelope sizing, diagonal 4×GND crystal law, QFN/LQFP stepped fanout |
| [`skills/agent-eda-flow/references/sch-03-industrial-emc-dfm-review-checklist.md`](skills/agent-eda-flow/references/sch-03-industrial-emc-dfm-review-checklist.md) | GB/T 17626 EMC & mass-production checklist: 24V 3-stage surge protection, LDO stability/dummy loads, `100V SS310SMA` flyback, `LAN8720A`/`PN532`/`EG800AK` errata |
| [`skills/agent-eda-flow/references/sch-04-lcsc-standardization-and-pin-verification.md`](skills/agent-eda-flow/references/sch-04-lcsc-standardization-and-pin-verification.md) | Verified LCSC standard `C`-code quick table, RF `DNP` / test point / fiducial zero-warning flags, tantalum & SOT-223 polarity guards |
| [`skills/agent-eda-flow/references/sch-05-offsheet-pcb-layout-callout-panel.md`](skills/agent-eda-flow/references/sch-05-offsheet-pcb-layout-callout-panel.md) | Right-of-frame (`x = sheet_w + 60`) dashed PCB layout callout panel with `#D60000` highlight callouts |
| [`skills/agent-eda-flow/references/sch-06-easyeda-schematic-and-sync-pitfalls.md`](skills/agent-eda-flow/references/sch-06-easyeda-schematic-and-sync-pitfalls.md) | 13 real EasyEDA Pro schematic & PCB sync pitfalls (`SYS_LIB` filtering, OPC ordering, `doc reload` save semantics) |
| [`skills/agent-eda-flow/references/sch-07-dual-branch-textbook-annotation.md`](skills/agent-eda-flow/references/sch-07-dual-branch-textbook-annotation.md) | Dual-branch 4-color textbook schematic annotation (`electrical_changes == 0` production lock + lossless A2/A1 expansion) |

### Multilayer Stackup, EMC Layout, Routing & 0-DRC Sign-Off (`pcb-01` – `pcb-06` · `6` Manuals)
| Manual | Scope & When to Load |
| :--- | :--- |
| [`skills/agent-eda-flow/references/pcb-01-4layer-stackup-zoning-and-mcu-pinswap.md`](skills/agent-eda-flow/references/pcb-01-4layer-stackup-zoning-and-mcu-pinswap.md) | Full-positive `L1-GND-PWR-L4` (and 6L `JLC06161H-3313`) stackups, P0–P7 placement priority, 7-zone planning, MCU pin-swap methodology |
| [`skills/agent-eda-flow/references/pcb-02-an2867-crystal-and-buck-inductor-keepouts.md`](skills/agent-eda-flow/references/pcb-02-an2867-crystal-and-buck-inductor-keepouts.md) | ST `AN2867` crystal & TI `SLVA477` shielded inductor keepouts (`L1 no-pours` + 100% solid `L2_GND`), `VCAP_1/2` placement & thermal via mask dams |
| [`skills/agent-eda-flow/references/pcb-03-highspeed-diff-rmii-rf-50ohm-cpwg.md`](skills/agent-eda-flow/references/pcb-03-highspeed-diff-rmii-rf-50ohm-cpwg.md) | JLCPCB `7628` vs `3313` controlled impedance, RMII `33Ω` source termination, zero-stub TVS pad-through routing, tangential RF `DNP` pads (`Stub = 0`), return vias |
| [`skills/agent-eda-flow/references/pcb-04-industrial-surge-220vac-creepage-and-opto.md`](skills/agent-eda-flow/references/pcb-04-industrial-surge-220vac-creepage-and-opto.md) | Dual 24V fault-isolation chain, `220VAC` 4-layer `pcb slot` `>= 2.54 mm` creepage barrier, why common-ground optocouplers must NOT split `L2_GND` |
| [`skills/agent-eda-flow/references/pcb-05-automated-pcb-keepouts-and-silkscreen.md`](skills/agent-eda-flow/references/pcb-05-automated-pcb-keepouts-and-silkscreen.md) | 7 PCB automation safety rules (delete old traces before moving parts), 4-layer `Region` CLI recipes, offline silkscreen anti-via/anti-body solver |
| [`skills/agent-eda-flow/references/pcb-06-4layer-emc-routing-pours-and-zero-drc.md`](skills/agent-eda-flow/references/pcb-06-4layer-emc-routing-pours-and-zero-drc.md) | **[Routing & Sign-Off Master]** Zero-guess parameter cheat sheet, 6-stage routing & post-containment fanout SOP, 4-step `45°` aesthetics pass, 33 real EasyEDA/SI/PI/SMT pitfalls |
