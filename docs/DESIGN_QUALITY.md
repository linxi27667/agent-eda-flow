# Datasheet and assembly quality gates

> **Wave 7.8 Alignment Note (`v2.0.0` · `47` MCP · `19` Ruler Modes)**: Legacy `pcb-place` / `pcb-route` auto-solver commands shown in older examples below were physically removed in `v7.0` (they now exit `2`). For active Wave 7.8 authoring, use `signal`, `sch-compose` (now with declarative `links` and CC/VBUS/XTAL topology guards), `draw-sch`, `pcb-ruler` (**19 deterministic modes** incl. Wave 7.8 `rounded45_pair`, `round_tune`, `check_channels`, `near_fanout`, `return_stitch` plus `place_array`, `place_relative`, `via_pockets`, `prune_redundant`, `qfn_escape`), and `draw-pcb`, then follow the **two-stage silkscreen flow** (Stage A layout + `hide_designators` + 100% 3D, NO functional strings → Stage B routing + guarded GND pour + native red-copper `FILL`s → Stage C open-area functional `STRING`s) and the **`Candis` pure red-copper 2-color palette** (`GND`/power `FILL` `specialColor: null`; highlight ONLY HS diff `#00FF00` & 50Ω RF `#FFFF00`). Run `pcb-audit --strict-3d` (`P1..P26`, incl. `P21` white-box anti-sticking + standalone `STRING` S4 checks, `P22`, `P23–P25`, `P26` 3D standardization & BOM/anonymous power-net audit, `solderability_pad_clearance` + `tall_connector_solder_shadow`, and Wave 7.8 native clearance parity / acute tangent / round-tune telemetry), `outer_layer_gnd_pour: "guarded"`, `client-verify` (`review_3d: VERIFIED`), and `tapeout-signoff --require-full-fab` (with Wave 7.8 RS-274X return-corridor projection). See [`AGENT_DRAWING.md`](AGENT_DRAWING.md) for the live authoring workflow.

Use this entry for a new board intended to be reviewed for fabrication. `roadmap` and MCP `eda_get_roadmap` report the loaded package path, Git commit and implementation digest. Confirm the target board separately from the output directory. Keep a library reference and any existing EasyEDA project read-only. Use a fresh candidate directory, outside the repository and the knowledge vault. Legacy specs remain usable for old examples, migrations and reproduction. They cannot establish a datasheet-profile pass.

## Review the input

Set `quality.profile` to `datasheet-v1` in the structured `sch_spec.json`. Include the following fields.

| Field | Value |
|---|---|
| `quality.sources` | Named objects with the exact manufacturer HTTPS `url`, `document`, `revision`, absolute local snapshot `file`, and SHA-256 `sha256`. Keep the PDF/HTML outside the repo and vault. |
| `quality.devices` | Key by physical reference. Set exact `mpn`, named `source`, specific `locator`, and a `pins` map from physical pin number to expected net or NC. For listed NCs add a `nc_reasons` map. For programmable regulators record `parameters.output_v` as a number. For polarized ICs, diodes, transistors, connectors and relays, also record `footprint_marker: {pin, x_mil, y_mil}` from the verified artwork. Populate every critical device, and make the map cover power, boot, clock, protection, and essential peripheral pins. |
| `quality.direct_links` | List pairs like `["U1.8", "C1.1"]` for physical same-sheet wires. Declare representative mandatory pairs across every critical block. Verify local routing separately from net aliases. |
| `parts[].footprint` | A real capture made with `quality-check --path <authorized-library-candidate> --capture-footprint U1`; or a reviewed custom footprint with true pads, body outline and printable `silks`. Use an actual supported data-sheet package, package drawing and orientation, never an invented generic land pattern. The live-library route imports real parts but does not automatically split their native symbols. For native artwork with split symbols, use a captured footprint and the offline schematic builder. |

```powershell
uv run agent-eda roadmap --path <candidate>
uv run agent-eda quality-check --design <sch_spec.json>
uv run agent-eda sch-build --spec <sch_spec.json> --out-dir <empty-candidate>
uv run agent-eda quality-check --path <candidate>
uv run agent-eda workflow-check --path <candidate>
uv run agent-eda signal --path <candidate> --pin U1.1
uv run agent-eda pcb-ruler --spec <ruler-spec.json>
uv run agent-eda draw-pcb --path <candidate> --patch <actions.json> --out <next-candidate>
uv run agent-eda pcb-audit --path <next-candidate>
uv run agent-eda client-verify --path <next-candidate> --pcb-drc --export-fab <fab-dir>
```

`SPEC_PASS` only covers input. `PASS` from the readback checks the persisted geometric schematic netlist and PCB pad nets against spec, verifies each component's `partId` against the actual symbol's `PART` records, compares footprint artwork and printed refdes, and checks mandatory pair wires. The curated electrical rules currently cover ESP32-S3 external boot Flash, PN532 clock, TPS7A4700 ANY-OUT and the TPS54360 asynchronous buck reference circuit. A valid source hash establishes the integrity of the exact document passed for review. Engineer review still establishes pin function, source applicability, margins, timing, limits and any requirements beyond the implemented rules.

The code checks these conditions again before placement, routing, auto-layout and tapeout. A datasheet-profile candidate cannot be replaced with an in-place schematic build. Use a new output directory for an ECO. Never remove evidence or rename the quality section to make a failing candidate advance. The build stamp binds the entire canonical spec to the project.

## Carbon A3 One-Shot Schematic Standard (`"preset": "carbon-a3"`)

To generate Carbon-grade multi-zone A3 schematics in one shot **without authoring manual pixel coordinates**:

1. Set `"preset": "carbon-a3"` at the top level of `sch_spec.json` (works for both `schematic_only: true` and full SCH+PCB specs). This automatically enables standard landscape `A3` (`1680 × 1170`), `cleanSchematic: true` (merged conductors, single `GND` per flag, settled terminal labels), Carbon `SOLID` `#000000` Bento partition frames with bold `#AA00AA` magenta section headers, compact `100`-mil multi-unit IC pitch, horizontal multi-rail decoupling combs, straight horizontal signal spines (all 2-pin diodes/TVS/caps/resistors automatically oriented vertically to GND/COM), column-first repeated-channel stacking, and multi-order 2D Bento packing around the lower-right title block.
2. Organize your design into **6–9 logical functional sheets** (e.g. `01_电源电路`, `02_主控与存储`, `03_无线与USB`, `04_以太网与NFC`, `05_24V隔离数字输入`, `06_24V高边输出与继电器`, `07_隔离总线与模拟量`), or group finer sheets via `frame.sheetGroups`. Reuse verified `block_instances` from `industrial_blocks.json` (`list-blocks`) wherever applicable so pinouts, MPNs, and reference peripherals are authentic out of the box.
3. Inspect `canvas_audit.summary` after `sch-build`: verify `error_count == 0`, `warning_count == 0`, `sparse_sheets == []`, and check native LCEDA screenshots + ERC via `client-verify --doc sch`.

## Read and review the drawing

Draw local circuits with real wires. Use individual, readable functional blocks. Keep the input, protection, controller, output and feedback leg easy to trace. For MCU pages separate supplies, clock, boot, reset and functional groups. For repeated I/O, define one circuit and duplicate its roles in order. Keep power up, ground down, serial elements horizontal and shunts perpendicular. Use cross-page connectors at functional or page boundaries. Review whole pages and cropped views of each critical circuit on the built output.

The strict profile defaults to `frame.paper: "A4-A3"`. Set `"A4"` or `"A3"` for a fixed format. The builder can move whole functional blocks onto numbered continuation sheets. A block larger than the allowed paper returns `schematic-paper` with the page and required canvas size before exporting project files. Split it at a functional boundary and keep mandatory direct links within their circuit. Use `client-verify --doc sch --no-rebuild-pours --screenshot-dir <folder> --netlist-out <file>` on the same candidate. Inspect native warnings, actual pin connectivity, and one readable name per ground symbol. Native ERC and comparison against hardware requirements remain separate checks.

For schematic review only, set `schematic_only: true`. This produces no `.epcb2` and reports `assembly_checked: false`. For a large device, `schematic_units` maps its physical designator to rows with `name`, `sheet`, `block`, and `pins`. List each verified physical pin exactly once. A row can set `power: true` to display its power and ground groups. Keep local reference parts in the named block on that sheet. The builder retains one physical component in the netlist. `quality.channel_sets` can declare each repeated interface's required `count` and `channels` as arrays of unique fitted physical references. List shared drivers in their own block and use each channel's connector and exclusive parts as witnesses.

Use `schematic_direct_links` for designated physical pin pairs that must land on the same conductor island. This check applies even when the independent datasheet evidence is still being reviewed. If a connection is difficult to draw directly, place its two parts in the same block and use `schematic_pin_sides` to orient verified symbol pins toward each other. `schematic_rotations` overrides the rotation of a particular symbol by 0, 90, 180 or 270 degrees.

When `client-verify --doc sch --netlist-out` completes, `netlist_comparison` checks the native export against the canonical spec by physical pin sets. Local names assigned by the CAD client can differ. A split, shorted or missing native net group fails the check.

To review many pages, export the native PNG archive in one call with `node vendor/easyeda-eprj3/scripts/eda.js screenshot --dir <CANDIDATE> --doc sch --archive --out <FOLDER>`. The archive preserves actual client page names. Keep the native ERC report, pin-group comparison, and a separate design-evidence report together with the candidate.

Keep the TPS54360 reference application's IC, VIN bypass, UVLO divider, frequency resistor, bootstrap capacitor, catch diode, inductor, output bulk capacitors, feedback divider and Type-II compensation in one functional block to use the left-to-right drawing. The loader recognizes those roles from physical pin connectivity. Both terminals of the 100 nF bootstrap capacitor must use actual same-sheet wires to BOOT and SW, even when the author omits them from `quality.direct_links`. The topology gate checks for an output bulk capacitor and the required branches. Output capacitance under DC bias and load transients, loop stability and temperature margins are engineering checks for the actual design.

Catalog exports and fresh `datasheet-v1` block instances include the reference design's two 47 µF output capacitors. Existing legacy specs and their ECOs keep the original block BOM for stable reproduction.

For the PCB, a `channel_arrays` entry in `board-plan.json` contains `name`, `origin: [x,y]`, `pitch: [dx,dy]`, a positional `template: [{dx,dy,angle}, ...]` and `channels: [[ref-for-role-1, ref-for-role-2, ...], ...]`. All units are mil. Arrays expand into checked anchors, so do not repeat those refs in `anchors`. Start from one reviewed channel and order subsequent connectors by real pin numbering. Add pad-to-pad `proximity` for critical parts and apply verified manufacturing parameters to both builtin and DSN routing. Final review includes actual clearances, return paths, slots/creepage, two-side assembly output and native DRC. Report only the stages verified on the same artifact.

Local release should use the native Gerber/drill, BOM, CPL and `tapeout-signoff --require-full-fab`. Do not create, publish or modify a workspace project unless the user authorizes the target.

For the builtin router, `--rescue-seconds` caps the optional fine-grid rescue. An explicit `pad-escape-feasibility` failure identifies a pin whose centered launch cannot fit its required per-net width. Review the pin's actual land pattern and a separately verified narrow escape or plane connection before applying the trunk width. The current plan models the declared width across the net.
