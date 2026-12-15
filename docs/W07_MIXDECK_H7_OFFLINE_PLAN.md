# W7 / R7a MixDeck-H7 Offline Verification Preparation Plan

> Stage status:
> - **R7a (Offline Preparation)**: Implemented & drill-verified via synthetic positive/negative fixtures (`src/agent_eda_flow/mixdeck_verification.py`).
> - **R7b (Schematic/PCB Design & Fabrication Submission)**: `UNMEASURED` — gated on explicit user authorization and native 6-layer fabrication evidence.
> - **R7c (Prototype Hardware Bench `MD01–MD05`)**: `UNMEASURED` — gated on prototype board arrival, fixture setup, and measurement authorization.

## 1. First-Revision Scope vs Deferred Scope

- **v1 Scope**: 1× stereo line input, 1× stereo master output, SD continuous record & playback (`10 min` v1 / `60 min` extended), SDRAM declared safe-window read/write integrity, and LED off → full-on → off audio noise-floor delta.
- **Deferred Scope**: 8-track concurrent mixing and full physical auxiliary I/O (not counted toward v1 closure).

## 2. MD01–MD05 Machine-Readable Criteria

| Test ID | Verification Target | Limit Source | Default Hardware Status |
| :--- | :--- | :--- | :---: |
| `MD01` | Board ID, revision, fab hash, firmware SHA, build config, 48 kHz clock | MixDeck-H7 v1 identity & 48 kHz ±500 ppm | `UNMEASURED` |
| `MD02` | SDRAM safe-window read/write error count (`0`) + uncovered range disclosure | MixDeck-H7 v1 zero-error requirement | `UNMEASURED` |
| `MD03` | 48 kHz stereo L (`1 kHz`) / R (`2 kHz`) separation `≥ 20 dB`, `0` clipping, no L/R swap | MixDeck-H7 v1 stereo channel contract | `UNMEASURED` |
| `MD04` | LED off → full-on → off RMS noise delta (same termination/gain/rate) | `None` (collect-only `UNMEASURED` until noise target frozen) | `UNMEASURED` |
| `MD05` | Continuous SD record/playback: `0` frame jumps, `0` dropped frames, `0` overflows, byte-exact readback | MixDeck-H7 v1 streaming integrity requirement | `UNMEASURED` |

## 3. Mandatory 12-Field Record Schema & Anti-Fraud Rule

Every record in `agent-eda-flow/mixdeck-test-record/v1` preserves:
`board_id`, `revision`, `fab_hash`, `firmware_sha`, `build_config`, `test_id`, `source_kind` (`synthetic` | `hardware_bench`), `conditions`, `limit_source`, `raw_artifacts`, `result`, `retest_of`.

- **Synthetic boundary**: `source_kind="synthetic"` verifies host analysis scripts only; `hardware_bench_result` remains `"UNMEASURED"`, and `assert_hardware_bench_claim()` rejects synthetic records with `SYNTHETIC_DATA_NOT_HARDWARE_BENCH`.
- **External binary storage**: Raw WAV files, EasyEDA projects, and Gerber/BOM/CPL packages stay outside the Obsidian knowledge vault; notes record paths and SHA-256 digests only.
