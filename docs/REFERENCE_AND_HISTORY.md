# Reference & Historical Architecture Notes (`agent-eda-flow`)

> Archived from the root `AGENTS.md` during Wave 2 cleanup so the root entry file stays lean (`<= 4.5 KB`) and never biases modern AI models with legacy board-specific layouts or v1–v3 release notes. Consult sections below **on demand only**.

---

## 1. Historical v1–v3 Chronicle & Industrial Controller Notes

- **Legacy 5-Island 4-Edge Industrial Controller Standard (`v2.0.0`)**:
  - Originally tailored to 4-layer industrial PLC controllers (e.g., `STM32F407` + `EG800AK` 4G/GNSS + `LAN8720A` + `PN532` + 10-ch opto DI + 6-ch 24V high-side DO + 3-ch 220VAC relays).
  - East edge: `220VAC` HV terminals + horizontal relays + `1.6 mm` milled creepage slots (`>= 100 mil / 2.54 mm`).
  - West edge: `24V` power / USB / RJ45 / RS485 / CAN / debug headers.
  - South edge: DI/DO terminal rows. North edge: RF/SMA/aux ports. Corner M3 mounting holes.
  - 5 zones: NW power/surge, Center MCU+XTAL+storage, SW opto DI/bus, NE wireless/RF/Ethernet, SE LV PMOS outputs + East HV relay zone.
  - Modern SoC/Linux/AI boards (e.g., `K230`, `ESP32-P4`, `RK3588`) do **NOT** follow the industrial 5-island 4-edge template — plan placement strictly from the target board's own interfaces, high-speed buses, and thermal domains.

- **Legacy Release Highlights (`v3.1–v3.21`, `v4.1–v4.3`)**:
  - `v3.1.0`: Default real `SYS_LIB` placement (`use_client_lib="auto"`), `docType 25` Off-Page Connectors (`>>-`, `->>`, `<->`) forbidding boxy `Netport` (`docType 19`).
  - `v3.2–v3.14`: Built-in JLCPCB Basic `0402`/`0603` passive lookup (`27` `0402` + `32` `0603` verified codes; 6+ layer boards auto-default to `0402`), avoiding `C99*` private codes; `carbon-a4` compact A4 horizontal-flow schematic preset with `SHORT_DASH` module frames (auto-upgrades oversized sheets to A3/A2/A1).
  - `v3.9`: Zero-permission offline EasyEDA Pro companion extension (`.eext`) synced from Python via `scripts/build_extension.py`.
  - `v3.12–v3.16`: Dual-side Top/Bottom assembly, arbitrary rotation, declarative `passive_banks` / `arrays`, rounded-arc (`ARC`) and polygon outlines, THT-pad-only opposite-side collision checks, `dense-clean` / `ic-only` silkscreen.
  - `v3.17–v3.21`: 22 official JLCPCB 2L–12L stackups, `pcb-inspect` X-ray views (`summary`, `power`, `timing`, `aesthetics`, `congestion`), `bus_rivers` (`parallel_river` / `matrix_hv`), free-direction Specctra `.rules`, `hs_router.py` edge-coupled diff pairs + `tune_length_groups` + `plan_hs_companion_return_vias`, multi-vertex N-order `POUR` split power planes, and surgical `pcb-patch`.
  - `v4.1–v4.3`: Dual-mode Studio runtime (`free` vs `strict`), congestion X-ray & decongest, power-tree SVG, zero-collateral ECO diff proofs, `P16` ST AN2867 inline crystal sandwich gate, `P17` rebuilt `POURED` copper-island fragmentation gate, and 6L+ `outer_layer_gnd_pour="none"` default.

---

## 2. Detailed Schematic & BOM Conventions (On Demand)

- **Standard Passive Auto-Binding**: For 2-pin `0402`/`0603`/`0805` passives (`R`/`C`/`SS34`/`1N4148WS`/`S8050`/`LED`), omit `lcsc` and specify `value` + `footprint` (or top-level `"passive_package": "0402"`). `sch-build` binds verified JLCPCB Basic codes automatically. Only call live `eda_parts_search(live=True)` + `eda_lcsc_pins` for ICs, SoCs, connectors, crystals, inductors, RF/audio parts, and switches.
- **Schematic Presets & Overrides**: `"preset": "carbon-a4"` (aliases `"a4"`, `"compact"`, `"a4-dashed"`), `"a4-solid"`, `"carbon"`, `"carbon-a3"`. Agents retain full override freedom via `"keep_intact": true`, `"auto_decompose": false`, `"schematic_positions"`, `"frame.preserveBlockOrder"`, and per-sheet `"frame.sheetPapers"`.
- **Multi-Unit Large IC Splitting**: Offline and Live (`use_client_lib=True`) modes both support multi-unit splitting via `schematic_units` or automatic splitting (`>= 48` pins offline, `>= 64` pins live). Native `SYS_LIB` `subPartName` definitions take priority when available; single-unit oversized BGA/SoC symbols fall back cleanly to validated multi-unit functional domains while keeping unique base designators, `lcsc`/`mpn` metadata, and 100% pin conservation.
- **Rational BOM Checks**: Reuse multi-channel drivers (e.g., one `ULN2003` for up to 7 loads); on bare-chip SoC boards verify core DC-DC rail, external Flash when required, crystal load caps, RF π-match, and two separate `5.1 kΩ` USB-C `CC1`/`CC2` pull-downs.
- **Fast Multi-Sheet Verification**: EasyEDA Pro `V4.1+` multi-sheet ZIP exports unpack all sheets in one shot via `eda.js` + `eda_client_bridge.py`.

---

## 3. High-Density Routing, BGA Fanout & Provenance Details

- **Provenance (`agent_build_manifest.json`)**: `sch-build` / `sch-patch` stamp `tool_version`, `built_at`, and canonical `spec_sha256` inside `agent_build_manifest.json` and `.eprj3` metadata. Always rebuild from a fresh directory for cross-version comparisons (`tapeout-signoff` enforces `strict_freshness=True` unless `--allow-stale` is explicitly passed).
- **Real Copper & Native Evidence**: Inspect `scope / source_kind / verdict / missing` before trusting any signoff result. Disk-level artwork checks require `uv run --extra geometry`. See [`docs/W02_ARTWORK_LVS.md`](W02_ARTWORK_LVS.md), [`docs/W03_NATIVE_VERIFICATION.md`](W03_NATIVE_VERIFICATION.md), and [`docs/DESIGN_QUALITY.md`](DESIGN_QUALITY.md).
- **2D BGA Fanout (`bga_fanout.py`)**:
  - Auto-detects genuine 2D ball arrays (`>= 36` SMD balls, `0.40–1.00 mm` pitch, interior grid balls present; never matches single-ring QFNs/QFPs).
  - `>= 0.65 mm` pitch (or `bga_vippo: false`): 4-quadrant Dogbone fanout (`14/8 mil` free via on `6L+`, Ring 0/1 straight outer escapes, inner rings 45° quadrant midpoint stubs).
  - `6L+` with `0.40–0.65 mm` pitch when `bga_vippo: true` (or `bga_vippo: null` and `pitch < 0.65 mm`): centered VIPPO vias skipping NC balls, assigning GND/PWR balls to inner reference planes and signal balls round-robin across inner signal layers.
  - `pcb_audit.py` exempts legal `6L+` BGA VIPPO vias from `P4_SMALL_SMD_VIA_IN_PAD` **without** relaxing `P4_SMD_TOMBSTONE_DAM` or `P4_SMALL_SMD_VIA_IN_PAD` for any `0402`/`0603`/QFN/QFP pad.
- **LPDDR4 Byte-Lane Safety**:
  - `pin_swap.py` locks `CLK/CK`, `DQS`, `DM/DMI`, `CA`, `CS`, `CKE`, `ODT`, `RESET`, and `ZQ` pins, and permits `DQ` swapping strictly within the same byte lane (`DQ0..7`, `DQ8..15`, etc.).
  - `hs_router.py` supports multi-wave `135°` meanders in `tune_length_groups` plus `build_lpddr4_length_groups()` for `DQ0..7+DQS0+DM0`, `DQ8..15+DQS1+DM1`, and `CLK+CA`.
- **Canonical 6-Phase Hardware Flow & Diagrams**: See [`docs/AGENT_PATH_MAP.md`](AGENT_PATH_MAP.md).

---

## 4. Wave 7.0–7.8 Evolution Ledger (Post-Removal of Auto-Solvers)

- **`v7.0`–`Wave 7.4` (`47` MCP · `.eext v4.0.0`)**: Physically removed 12 legacy auto-solvers (`-70,820` lines; legacy commands exit `2`); introduced `sch-compose`, `pcb-ruler`, `G_SCH1..19` (`G_SCH18` dashed-box crossing / `G_SCH19` wrap loops), and `P18/P20/P21`.
- **`Wave 7.5` (`8518b9c`)**: 3-layer envelope (pad + silk + body) eliminating `P21` / `D013` body collisions, rounded-outline edge-connector `P22` / `D014`, 2D audit error box overlays, automatic bottom-side silk `mirror=True`, `D004 fpVias` recognition, `P23–P25` DFM/health profile (`via_on_foreign_pad`, `trace_neckdown`, `decap_distance`), and native `net_attrs` coloring.
- **`Wave 7.5.1` (`a29ff7b`)**: Real EasyEDA Pro WebGPU 4-angle 3D capture (`mil` camera distance + auto-crop, `review_3d: VERIFIED`), OBB SAT / hollow connector cavity exemption / `L11` closure / `P17` / `P22` calibrated against **9 open-source golden boards** (anchored on `Candis-ESP32S31`), artisan primitives (`via_tented: true` `-1000`, `fills`, `silk_texts`, `hide_designators`), and `place_relative`.
- **`Wave 7.6` (`58d0394`)**: Cross-board deterministic rulers (`via_pockets`, `prune_redundant`, `qfn_escape`) with P4 solder-mask dam guard, `outer_layer_gnd_pour: "guarded"` (18 mil HS diff / 20 mil crystal guards + `PROHIBIT ["COPPER","POUR"]` keepout inheritance + `keep_island: false`), vendored `easyeda-eprj3` fixes (`L010`/`L008`/`D010`), and the **3-consecutive-round `<1%` plateau stop-loss rule**.
- **`Wave 7.6.1` (`bb43ad1`)**: Dual-side per-pad OBB **`solderability_pad_clearance`** (incl. cross-side `L12` TH ↔ opposite-side SMD `<6.0 mil` hard error, exempting ±135° RF Y-switch shared pads) and **`tall_connector_solder_shadow`** (`<8.0 mil` warning), achieving **9/9 golden boards `delta = +0` zero regression** (`sp=0E`, `sh=0`).
- **`Wave 7.7` (`48623eb`)**: 100% passive 3D standardization via `passive-3d.js` (13 verified official 3D models for `0201–1206` R/C & `L0201/L0402/L0603`, plus `--live` `SYS_LIB` passive hydration in `manual_design.py` and `build.js`), new **`P26_PART_STANDARDIZATION_AND_3D`** (`--strict-3d`, BOM fragmentation, `$1N*`/`$2N*` anonymous power/switch nets), upgraded `S4` covering standalone `layer_id in {3,4}` functional `STRING` silkscreen (exempting off-board legends and `JLCJLC*`), `P21` white-box (`silk_bbox`) anti-sticking tiers (`<2.0 mil`), two-stage silkscreen flow (Stage A→B→C), and `Candis` pure red-copper dual-color palette (`GND`/power `FILL` `specialColor = null`; highlight ONLY HS diff `#00FF00` & `50Ω` RF `#FFFF00`).
- **`Wave 7.8` (`e1a01de`)**: Clean-room synthesis of 4 high-speed/DFM/schematic modules (47 MCP frozen, `pcb-ruler` 14→19 modes, `735 passed, 7 skipped` dual-OS CI): `hs_diff_geometry.py` (concentric rounded-45° diff pairs, true round-crest & joint bus tuning, ordered pair-window sampling with `via_stagger`/`station_delta`, same-layer & Type-C `A6/B6` checks, `<90°` tangent-angle audit), `fanout_channel_gate.py` (analytical arc/oval clearance, 1:1 native `11.8 mil` outline & `PROHIBIT` parity, non-summing contiguous channel capacity, near-pad escape gate, `<=26 mil` return stitching), `corridor_power_audit.py` (RS-274X return-corridor projection wired into `tapeout_signoff`, IPC-2221 branch current/IR budget, 4-wire Kelvin audit), and `sch_links_guard.py` (declarative `sch-compose/v1` `links` + filter/CC/VBUS/XTAL topology guards).
- **Pure Red-Copper Dual-Color Palette (`Candis` Standard, Wave 7.7)**: Keep `GND` and power `FILL` blocks native red copper (`specialColor = null`); highlight ONLY HS diff (`#00FF00`) and `50Ω` RF (`#FFFF00`).
