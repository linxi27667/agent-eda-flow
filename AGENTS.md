# Agent Instructions (`agent-eda-flow`)

> **READ THIS FIRST.** Whether you are **designing a circuit board** with `agent-eda-flow` or **modifying the codebase**, follow the single canonical path and hard policies below. Full diagrams & schemas live in [`docs/AGENT_PATH_MAP.md`](docs/AGENT_PATH_MAP.md).

## 1. Hard Architecture Policies (Never Violate)

1. **⛔ STRICTLY FORBIDDEN: EasyEDA Pro Built-In Auto-Place & Auto-Route**  
   - **NEVER** call EasyEDA Pro's native auto-router (`pcb_Document.autoRouting`, `--engine client`) or native auto-placer. Code guards in `eda_client_bridge.py` and `pcb_router.py` block them at runtime.
   - All circuit topology, PCB zoning (`board-plan.json`), placement (`pcb-place` / macros), routing (`pcb-route --engine builtin|freerouting|hybrid`), silkscreen (`pcb-silk`), and final layout refinement MUST be driven by the **AI Agent** using rules and deterministic engines.
   - Use the EasyEDA Desktop Client (`V4.1.94+`) **ONLY** for `SYS_LIB` part/pin introspection, live hydration (`lcsc-pins`), schematic/PCB native DRC (`client-verify`), screenshots, and official Gerber/BOM/CPL export.
2. **Knowledge Base vs. Project-Only Dual Mode**  
   - **If you have a Knowledge Base / Skills mounted** (e.g., Obsidian `04-系统知识/` / `10-Skill仓库/` or embedded `skills/agent-eda-flow/`): read `SKILL.md` + `references/sch-00..07` + `references/pcb-01..06` first and design according to those rules.
   - **If you have NO external Knowledge Base**: rely 100% on this repository's rules (`AGENTS.md`, `docs/AGENT_PATH_MAP.md`, `skills/agent-eda-flow/references/pcb-design-workflow.md`, `design-spec.md`, `board-plan.json`), live LCSC pin introspection (`eda_parts_search` / `eda_lcsc_pins`), and MCP gate errors/candidates (`eda_pinmux_check`, `eda_sch_audit`, `eda_tapeout_signoff`).
   - Run `uv run agent-eda roadmap` (or call MCP `eda_get_roadmap`) at session start to inspect your exact phase plan and rule mode.
3. **Clean-Room Hygiene**  
   - Never commit `.epro2` binaries, temporary `.easyeda/` caches, API keys/credentials, or private employer board files.
4. **Artifact Provenance & Cross-Version Hygiene (`v2.0.0`)**  
   - **任何跨版本对照或评测实验，必须用当前版本从干净目录重新运行 `sch-build` 生成全部产物，严禁复用历史产物目录。**
   - `sch-build` / `sch-patch` 自动在工程目录写入 `agent_build_manifest.json` 与 `.eprj3` 内嵌 `config.agent_eda_flow`（记录 `tool_version`、`built_at` 与规范 `spec_sha256`）；`workflow-check` / `auto-layout` / `pcb-route` / `tapeout-signoff` 消费产物时自动校验新鲜度，**`tapeout-signoff` 默认开启严格新鲜度拦截（`strict_freshness=True`，旧版本或 Spec 漂移直接拒判 `FAIL`，仅显式加 `--allow-stale` 放行）**。
   - `tapeout-signoff` 默认执行设计检查（内部近似 LVS、双轮磁盘重载、`eprj3` 的 `validate/erc/lint/drc/netcheck`、PCB 10 门禁与 `P0_UNROUTED_NET`）。`--lvs-only` 仅核对连通及相关输入。外部制造文件按 `--require-full-fab` 严格核对。先检查 `scope / source_kind / verdict / missing`，磁盘实铜检查使用 `uv run --extra geometry`，已支持简单区域、清除和补画，缺后端或未覆盖指令应为未测，不能将通过、自测或页面生成成功当作原生 DRC 或授权投板。参见 [实铜检查与取证](docs/W02_ARTWORK_LVS.md)。 原生复核按 [W3](docs/W03_NATIVE_VERIFICATION.md) 使用新目录和 `--capture-batch`。禁止从待审结果自行设置审批摘要。
5. **Datasheet-First Golden Schematic Standard & 5-Island 4-Edge Modular PCB Standard (`v2.0.0`)**  
   - **原厂芯片手册驱动原理图标准**：所有核心电路必须严格参照原厂芯片数据手册典型应用电路设计（先用 `lcsc-pins` 核验真实 `SYS_LIB` 引脚与焊盘，严禁捏造假引脚）。`sch-build` 通过 `sch_topology_layout.py` 自动输出**横向标准图框（`A4`/`A3`/`A2`/`A1` + 标题栏）**、清晰 Bento 功能框、**`>= 48` 脚芯片自动 Multi-Unit 拆分（`.1` 核心外设 / `.2` 扩展 IO / `.P` 电源地域）**、串联器件左→右水平直连、退耦/TVS/分压/上拉器件垂直摆放（电源朝上、GND 朝下 + 共享电源/地梳状母线）、模块内真实正交点对点连线（`lint=100/100`，跨模块/跨页才用 `docType 25` OPC）与右侧按图幅比例缩放的 `#D60000` 红字 `【PCB布局布线建议】` 面板。
   - **5 岛 4 边模块化工业 PCB 标准**：`pcb-place` 自动执行**4 边非对称外廓精准靠边泊位**（东侧 220VAC 高压端子 + 水平对齐继电器 + 外侧贴板框防撞 1.6mm 铣槽；西侧 24V 电源/USB/RJ45/总线/调试口；南侧成排 DI/DO 端子；北侧 RF/SMA/辅助口；四角 M3 安装孔；0 越界悬挑）、**5 大均衡功能岛**（左上电源浪涌岛、中央主控+晶振+存储核心岛、左下光耦 DI/总线岛、右上无线/RF/以太网岛、右下 LV PMOS 输出岛与东侧 220VAC 继电器隔离区），并硬约束 `VCAP`/`VDDCR`/`proximity` 关键退耦电容紧贴焊盘 + 显式汇报 `violated_proximity`。
6. **⛔ ZERO-DEFECT SCHEMATIC DELIVERY GATE (Schematic Must Reach Perfection Before Delivery or PCB)**  
   - **NEVER deliver, cloud-publish, or advance to PCB routing** when a schematic has ANY visual overlap, body-piercing wire, stacked power/GND flag (`G_SCH9_FLAG_COLLISION`), text overlap (`G_SCH2_TEXT_COLLISION`), monolithic over-coupled block (e.g. USB-C connector + VBUS protection + dual ESD tangled in one box), redundant duplicate `<->` ports around flow-through ESDs (`USBLC6-2SC6`), rotated 2-pin TP headers piercing bodies, or unnecessary A3 whitespace.
   - **Mandatory Code & Visual Perfection Checklist (ALL must pass before delivery)**:
     1. **Electrical & Native DRC**: `ERC = 0/0`, `pinmux = PASS (0/0)`, `physics = PASS (0/0)`, native EasyEDA Pro `client-verify --doc sch` `sch_drc = 0/0/0`.
     2. **Canvas Zero-Collision Gate**: `sch-audit --strict-opc --strict-visual` returns `passed: true` and `delivery_ready: true` (`sym_overlaps == 0`, `port_body_hits == 0`, `frame_crossings == 0`, `netports == 0`, `total_text_collisions == 0`, `total_flag_collisions == 0`, `total_wire_text_hits == 0`). `client-project publish` enforces this gate automatically and refuses to publish imperfect schematics.
     3. **Modular Decoupling, Compact A4 & Clean Naming**: Use `"preset": "carbon-a4"` (standard A4 `1170×825` for all peripheral sheets; only 144+ pin 4-sided Hero-IC sheets auto-upgrade to A3); decouple entry connectors, power protection/sense, ESD arrays, and regulators into cohesive, zero-crossing Left→Right blocks; bridge flow-through ESDs continuously; name sheets clearly (concise Chinese sheet names for Chinese projects, e.g. `01_USB入口与数字电源`).
     4. **Mandatory Zoomed-Crop Visual Inspection**: Export every sheet PNG via `client-verify --doc sch --screenshot-dir ...`, inspect full sheets AND **zoomed crops** of every dense region (power/USB entry, multi-pin amps/muxes, 2-pin TPs, ESD bridges, multi-row decoupling combs) with vision tools BEFORE presenting to the user. If ANY visual flaw appears, fix the engine or block decomposition and rebuild until spotless!

---

### Real-`SYS_LIB` Official Symbols/Footprints, Carbon A3 Schematic & Carbon Hierarchical PCB Layout (`v3.1.0`)

Use [the quality contract](docs/DESIGN_QUALITY.md) when formal external-PDF dossier auditing is required. Run `roadmap` to check the actually loaded source and target board.
- **✅ DEFAULT REAL-`SYS_LIB` PLACEMENT (`use_client_lib="auto"` in CLI/MCP)**: Whenever EasyEDA Pro Desktop Client (`V4.1.94+`) is running, `sch-build` / `eda_sch_build` **automatically** places **100% authentic EasyEDA Pro `SYS_LIB` (`0819f05c4eef4c71ace90d822a990e87`) official symbols** (real terminal blocks, PTC fuses, MOV varistors, bidirectional TVS, polarized electrolytics, optocouplers, MOSFETs, relays, RJ45 magnetics, coaxial RF connectors, multi-part triangle op-amps `LM358ADRG.1/.2` & `STM32F407.1/.2/.3`), **official `SYS_LIB` PCB footprints** (complete silkscreen, pin-1 dots, thermal vias & 3D models via `importChanges`), and **native blue/green `×` NC pin markers** — **ZERO fake empty boxes or bare-pad synthetic footprints**. Pass `--offline` / `use_client_lib=false` (or `AGENT_EDA_OFFLINE=1`) only for headless CI / no-client builds.
- **⛔ STRICTLY FORBIDDEN: Pentagon/Boxy `Netport` (`docType 19` 输入/输出/双向方框端口) & Inline Wire Net Labels**: Cross-block and cross-sheet signals MUST use ONLY the 3 official EasyEDA Pro **Off-Page Connectors (`docType 25` `Off-Page-Connector-In >>-` / `Off-Page-Connector-Out ->>` / `Off-Page-Connector-BI <->`)**. `sch-audit` (`strict_opc=True` by default) fails any schematic containing boxy `Netport` symbols.
- **Zero-Waste Component Selection & Rational BOM (`v3.2–v3.14`)**:
  - **Auto-bound standard `0402` & `0603` passives**: For standard 2-pin passives (`0Ω..1MΩ` **`0402`/`0603`** resistors, `18pF..22uF` **`0402`/`0603`/`0805`** capacitors, `SS34`/`1N4148WS`/`S8050`/`0603` LEDs), **omit `lcsc` in `agent_topology.json`** and simply specify `value` + `footprint` (or set top-level `"passive_package": "0402"` — 6+ layer boards auto-default to `0402`!). `sch-build` automatically binds verified JLCPCB Basic LCSC codes (`27` verified `0402` + `32` `0603` Basic parts built in)! **NEVER** waste turns calling `eda_parts_search(live=True)` or `eda_lcsc_pins` on standard 2-pin passives.
  - **Targeted live verification**: Only call `eda_parts_search(live=True)` + `eda_lcsc_pins` for **ICs, bare SoCs, connectors, crystals, power inductors, audio/RF parts, and switches** (`~10–18` parts total).
  - **Strictly avoid `C99*` private codes**: Always pick standard public LCSC stock codes (never `C99000...` private placeholders).
  - **Rational BOM & Bare-Chip Hardware Gates (`G8`)**: NEVER duplicate multi-channel driver ICs when one suffices (e.g. ONE `ULN2003` drives up to 7 relays; ONE dual op-amp drives 2 channels). On bare-chip SoC boards (`ESP32-P4`, `ESP32-C6`, etc.), strictly design: dedicated core rail DC-DC (`VDD_HP` `1.1V–1.25V` tied to `EN_DCDC`/`FB_DCDC`, NEVER `3.3V`/`5V`), external Flash if the SoC has none, `40MHz` crystals with matched load caps, `2.4GHz` RF `CLC` π-matching + U.FL/SMA antenna on `ANT`, and **two SEPARATE `5.1kΩ` pull-downs** on USB Type-C `CC1`/`CC2` (never NC or shorted together).
- **Compact Pure-A4 Solid-Line Horizontal-Flow Schematic Engine & Full Agent Freedom (`v3.13–v3.14`)**:
  - **Recommended Default Preset (`"preset": "carbon-a4"`, aliases `"a4"` / `"compact"` / `"a4-compact"` / `"a4-solid"`)**: Automatically packs every peripheral sheet onto **compact standard A4 (`1170×825`)** with crisp `#333333` thin **`SOLID` shared borders**, tight L-shape grid around the `700×180` title block (top band `1130×590` + left column `420×780`, `17–20 mil` clean white margin), multi-rail decoupling combs split per rail, and **11+ Left→Right engineering-readable horizontal topologies** (`sync_buck` w/ LED+TP, `usbc_entry` w/ dual ESD+TVS+VBUS sense, `ldo` w/ bead+TP, `lc_pi_filter`, `trs_esd`, `dual_opamp_buffer` & `dual_opamp_diff` mirror-symmetric real wires with zero floating resistor sticks, `headphone_amp` TPA6132A2, `midi_opto` 2-lane 6N137, `analog_mux` 4051, `switch_matrix` M×N anti-ghosting, `pot_fader_array`, `key_strip`, `encoder_array`, `led_array` WS2812B zero-crossing daisy chain). Only oversized 144+ pin 4-sided Hero-IC sheets auto-upgrade to `A3` (and `A2`/`A1` are also unlocked via `frame.paper`). Legacy `"preset": "carbon"` / `"carbon-a3"` (`SHORT_DASH`) remain supported for backward compatibility.
  - **Zero Artificial Restrictions on Agent Topology Authorship**: Agents retain full override freedom — set per-block `"keep_intact": true` (or top-level `"auto_decompose": false`) to keep intentional module boundaries intact, or supply per-block `"layout": {"U1": [0, 0, 0], "R1": [-90, 30, 0]}` to hand-author any bespoke circuit geometry while still getting automatic collision-free orthogonal wiring, rail combs, `docType 25` OPCs, zero-collision `ATTR` label settling, and A4 Bento packing.
  - **18× Faster Multi-Sheet Native Verification**: `eda.js` + `eda_client_bridge.py` detect EasyEDA Pro V4.1+ multi-sheet ZIP exports on the first call and unpack all pages in one shot (`~25s` instead of `7m+` for 15-sheet projects).
  - **Fast/Lightweight Runs**: Omit `"quality": {"profile": "datasheet-v1"}` unless the user explicitly asks for an external local-PDF SHA-256 dossier. Always preserve existing projects in place.
- **EasyEDA Pro Companion Extension (`v3.9`, `extension/` + `scripts/build_extension.py`)**: Zero-external-permission, zero-CDN `.eext` companion extension whose `extension/iframe/catalog_data.js` (`22` JLCPCB 2L–12L stackups + CPWG pour-gap sweeps + JLCPCB Basic `0402`/`0603` parts) is single-source synced from Python via `uv run python scripts/build_extension.py`. Whenever `si_pi_engine.py` or `data/standard_parts.json` changes, re-run `uv run python scripts/build_extension.py`.
- **High-Density Compact Dual-Side, Rounded/Polygon Outline & 2L–12L Multi-Layer Engine (`v3.12–v3.14`)**:
  - **100% Real `SYS_LIB` Standard Schematics (No `--offline` on Real Boards)**: Whenever EasyEDA Pro Desktop Client (`V4.1.94+`) is available, ALWAYS build with `use_client_lib="auto"`. `sch_topology_layout.py` natively supports 4-sided dense `SYS_LIB` symbols (`64/100/144/176`-pin LQFP/BGA such as `STM32H743ZIT6 C114408` & `PCM3168APAPR C529289`) via horizontal top/bottom power rail combs + symmetric non-crossing staircase fanout (`lint=99-100`, `sch-drc 0/0`). Hydrated offline fallback preserves `90°` `padAngle` pad orientation.
  - **Dual-Side Assembly, True THT-Pad Clearance, Structured Passive Banks & Flagship 3D Aesthetics (`v3.12–v3.16`)**:
    - `board-plan.json` supports `"side": "top"|"bottom"` / `"layer_id": 1|2` on anchors, **arbitrary rotation angles (`0..360°`)**, declarative **`"passive_banks"` / `"arrays"`** (1D/2D ruler-straight aligned grids in `mm` or `mil` expanded automatically into locked anchors), `"silk_policy": "all"|"dense-clean"|"ic-only"`, cross-layer `L1↔L2` decoupling proximity, `"corner_radius_mm"` / `"corner_radius_mil"` true circular-arc (`ARC`) rounded outlines, AND arbitrary custom polygon outlines via `"board_outline_mm"` / `"board_outline_mil"`.
    - **True THT-Pad-Only Opposite-Side Clearance (`pcb_placer`, `pcb_macros`, `drc.js`)**: Opposite-side SMD components collide ONLY with actual THT drill/pads (+solder-fillet keepout) rather than whole THT body bounding boxes — unlocking clean underside windows behind Top potentiometers, encoders, and wide headers for balanced dual-side density.
    - **Structured Passive Bank Placer & `dense-clean` Silkscreen**: In `--compact` / `--dual-side` mode, unanchored 2-pin SMD passives are grouped into 1-to-1 back-side channel pairings and ruler-straight uniform-pitch, uniform-angle IC rail banks BEFORE repulsion (zero scattered confetti). `pcb-silk --policy dense-clean` (or `ic-only`) keeps crisp zero-collision silk on all ICs, connectors, mechanical parts, LEDs, inductors, crystals, TPs, and `>= 0805` passives while cleanly hiding (`valueVisible: false`, BOM/CPL/iBOM 100% preserved) colliding ultra-dense `0402`/`0603` designators for flagship 3D cleanliness (`silk_issues == 0`). `layout_score` reports quantitative `aesthetics` telemetry (`passive_grid_alignment_pct`, `passive_angle_uniformity_pct`, `quadrant_balance_pct`, `silk_issues`).
  - **True 6L–12L High-Density Routing & Chunked Cloud Publish**: Supports 22 official JLCPCB 2L/4L/6L/8L/10L/12L stackups. On 6+ layer stackups (`JLC06161H-3313` etc.), `specctra_dsn` + `pcb_router` + `auto_layout` + `drc.js` unlock JLCPCB free standard `14/8 mil` (`0.35/0.20 mm`) through-vias, `4.0–4.5 mil` trace/space, inner signal routing (protecting solid GND/PWR reference planes) with all-layer keepout export, grouped DSN net-class compaction, `AGND`-safe plane skipping, and automatic `450 KB` chunked `.epro2` cloud publish (`client-project publish` handles `> 1 MB` boards seamlessly).
- **Carbon Hierarchical PCB Layout (`v3.3.0`, `pcb_macros.py` + `pcb-place --auto-resize-board --auto-plan`)**: Automatically discovers functional domains & channels purely from `.epcb2` topology (100% immune to EasyEDA Pro client auto-named local nets `$1N1`/`$2N14`) and automatically dispatches between:
  1. **Industrial PLC 8-Zone Floorplanner**: compacts to `4:3` Carbon density, docks all external terminals onto semantic 4 edges, builds structured multi-channel arrays (ruler-straight Opto-DI columns, `2×N` PMOS DO matrix + vertical fuse/TVS strip stack, 1:1 Y-aligned `220VAC` Relay + Terminal HV island + `ULN2003` driver column + `1.60 mm` milled slots, left-to-right Power corridor, CAN/RS485 bridges, tight RJ45+LAN8720A+XO & SMA+Balun+PN532 islands, MCU core halo).
  2. **Modern Bare-Chip Multi-SoC / Multimedia DevBoard 6-Zone Floorplanner (`v3.3.0`)**: compacts to `~1.4:1` devboard density, guarantees **100% outward-pluggable asymmetric connector rotation** (`TYPE-C`, `TF-01A` MicroSD, `MIPI-CSI/DSI` FPC, `PH2.0`, `U.FL`, `2×N` GPIO headers), places inline `USBLC6` ESD (`<= 8 mm`) + `CH343P`/NPN + tight sync-Buck hot loops on WEST, wireless RF co-processor (`ESP32-C6` etc.) + linear `CLC` matching + `U.FL` + `< 9 mm` crystal in NORTH-EAST, `TF-01A` MicroSD outward on NORTH, `MIPI` FPC + cohesive quiet Audio Island (`Codec -> Gain R -> Amp -> SPK` + `Mic`) on SOUTH/SOUTH-EAST, `2×N` GPIO header on EAST, accessible HMI switches/WS2812B on SOUTH-WEST, and main SoC (`ESP32-P4` etc.) at 4-angle HPWL-optimal orientation with ST AN2867 inline crystal, QSPI Flash (`<= 14 mm`), and ruler-straight radial decoupling banks in CENTER!
  - Deduplicates keepouts idempotently and outputs a strict **0–100 `layout_score`** (`CARBON >= 92`, `overlaps == 0`, `offboard == 0`, `L_CONN_BACKWARD == 0`, `L_SPLIT_ISLAND == 0`) — **ZERO manual PCB coordinates required!** Always pass `auto_plan=True, auto_resize_board=True` on fresh schematic-generated PCBs, and pass `route_tracks=False` to `eda_crystal_macro` during layout-only phases.

## 2. Progress-First 3-Way Entry & Canonical 6-Phase Hardware Path Map (`v2.0.0` · 50 CLI / 53 MCP)

Always check project progress FIRST (`uv run agent-eda workflow-check --path <PROJ>` or `eda_get_roadmap(project_path=...)`) so existing schematics or partially completed PCBs skip redundant work instead of rebuilding from zero.

```mermaid
flowchart LR
    P0[Phase 0: Rules, Progress Check & LCSC Pins<br/>roadmap --path / workflow-check / lcsc-pins / impedance]
    --> BR{Existing Project?}
    BR -- No / Empty --> P1[Phase 1: Schematic First 先画原理图<br/>sch-build -> pinmux-check/audit/physics -> sch-patch -> sch-drc]
    BR -- Already Has Schematic --> R1[Read & Verify Schematic Only<br/>pinmux-check / audit / physics]
    BR -- Partial PCB --> RS[Jump to Blocking Stage S2..S8]
    P1 --> P2[Phase 2: Rule Layout 再根据规则布局<br/>plan-init -> pin-swap -> pcb-place --plan -> crystal-macro -> keepout-gen]
    R1 --> P2
    RS --> P2
    P2 --> P3[Phase 3: Rule Route 再根据规则布线<br/>route-plan -> pcb-route builtin / freerouting / hybrid]
    --> P4[Phase 4: Silkscreen 再摆放丝印<br/>pcb-silk on-body-tight / smt-outside]
    --> P5[Phase 5: Final Layout Polish & Sign-Off 最后再Layout终调/铺铜/签核<br/>review/lens -> micro-adjust & re-silk -> pcb-pour -> ground-stitch -> pcb-drc -> tapeout-signoff -> handoff]
```

*Detailed Mermaid diagram & step-by-step payloads: [`docs/AGENT_PATH_MAP.md`](docs/AGENT_PATH_MAP.md).*

---

## 3. Where Code Lives (For Agents Coding in This Repo)

| Phase / Layer | Modules in `src/agent_eda_flow/` & `extension/` | Primary Tests |
| :--- | :--- | :--- |
| **CLI & MCP Entry** | `cli.py` (`50` cmds), `mcp_server.py` (`53` tools), `mcp_installer.py` | `tests/test_agent_eda_flow.py` |
| **Phase 0 · Prep & Catalog** | `workflow_compiler.py` (`roadmap`), `env_paths.py`, `spec_gate.py`, `parts_catalog.py`, `eda_client_bridge.py`, `si_pi_engine.py` | `tests/test_v110_agent_native_workflow.py` |
| **Phase 1 · Schematic** | `sch_builder.py`, `carbon_decomposer.py`, `carbon_topologies.py`, `sch_topology_layout.py`, `sch_engine.py`, `power_graph.py`, `blocks.py`, `module_contracts.py`, `mcu_pinmux_validator.py`, `audit.py`, `physics_solver.py`, `spice_gen.py`, `spice_verify.py`, `live_sch_sdk.py`, `lib_builder.py` | `tests/test_v200_datasheet_sch_and_modular_pcb.py`, `tests/test_v370_extension_and_schematic_layout.py`, `tests/test_spice_contract.py`, `tests/test_module_contracts.py` |
| **Phase 2 · Rule Layout** | `board_plan.py`, `pin_swap.py`, `pcb_placer.py`, `pcb_macros.py`, `workflow_compiler.py` | `tests/test_board_plan.py`, `tests/test_pin_swap.py`, `tests/test_v330_modern_soc_carbon_pcb_layout.py` |
| **Phase 3 · Rule Routing** | `pcb_router.py`, `specctra_dsn.py` | `tests/test_v110_agent_native_workflow.py`, `tests/test_v120_production_readiness.py` |
| **Phase 4 · Silkscreen** | `pcb_placer.py` (`solve_pcb_silkscreen`), `signoff_engine.py` (`audit_silkscreen_quality`) | `tests/test_silkscreen_v3.py` |
| **Phase 5 · Final Polish & Sign-Off** | `auto_layout.py`, `candidate_optimizer.py`, `review_runner.py`, `quality_gate.py`, `pcb_audit.py`, `signoff_engine.py`, `tapeout_signoff.py`, `provenance.py`, `native_board.py`, `lens.py`, `ibom.py`, `diff_engine.py`, `handoff.py` | `tests/test_v080_flagship_upgrades.py`, `tests/test_competition_cases.py`, `tests/test_signoff_engine.py`, `tests/test_v160_provenance_cli_e2e_and_signoff.py`, `tests/test_candidate_optimizer.py` |
| **EasyEDA Pro Extension (`.eext`)** | `extension/` (`extension.json`, `src/index.ts`, `dist/index.js`, `iframe/index.html`, `iframe/app_core.js`, `iframe/app_ui.js`, `iframe/catalog_data.js`), `scripts/build_extension.py` | `tests/test_v370_extension_and_schematic_layout.py`, `tests/test_v380_extension_toolkit.py` |
| **Core `.eprj3` I/O** | `eprj3_parser.py`, `pcb_writer.py`, `eprj3_bridge.py`, `bom_optimizer.py` | All suites |

## 4. Mandatory Verification After Any Edit

```bash
uv run ruff check src tests evals scripts
uv run python scripts/build_extension.py
uv run python evals/multi_model_bench.py --mode deterministic-mcp
uv run pytest -v
```
