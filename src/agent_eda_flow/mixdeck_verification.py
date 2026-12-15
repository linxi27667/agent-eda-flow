"""R7a MixDeck-H7 Offline Verification Plan, Module Contracts, Signal Analyzers & Synthetic Drills.

Stage boundary:
  - R7a (this module): Offline verification preparation ONLY — machine-readable MD01..MD05 plan,
    testpoint & loopback fixture checklist, firmware serial-JSON contract, real WAV/telemetry
    analyzers, and deterministic synthetic positive/negative drills.
  - R7b (Design & Fabrication Submission): UNMEASURED / gated on explicit authorization & native 6L package.
  - R7c (Prototype Hardware Bench): UNMEASURED / gated on prototype hardware & measurement authorization.

Anti-fraud invariant:
  - Every test record stamps `source_kind` (`"synthetic"` | `"hardware_bench"`).
  - Synthetic playback verifies host analysis scripts ONLY; `hardware_bench_result` remains `"UNMEASURED"`.
  - Attempting to claim `source_kind="synthetic"` as a hardware bench PASS is strictly rejected.
"""

from __future__ import annotations

import json
import math
import random
import struct
import wave
from pathlib import Path
from typing import Any

from .evidence import sha
from .module_contracts import CONTRACT_SCHEMA

MIXDECK_PLAN_SCHEMA = "agent-eda-flow/mixdeck-verification-plan/v1"
MIXDECK_RECORD_SCHEMA = "agent-eda-flow/mixdeck-test-record/v1"
MIXDECK_FW_TELEMETRY_SCHEMA = "agent-eda-flow/mixdeck-fw-telemetry/v1"

REQUIRED_RECORD_FIELDS: tuple[str, ...] = (
    "board_id",
    "revision",
    "fab_hash",
    "firmware_sha",
    "build_config",
    "test_id",
    "source_kind",
    "conditions",
    "limit_source",
    "raw_artifacts",
    "result",
    "retest_of",
)


def build_mixdeck_offline_plan() -> dict[str, Any]:
    """Return the complete machine-readable R7a offline verification plan for MixDeck-H7 v1."""
    return {
        "schema": MIXDECK_PLAN_SCHEMA,
        "board_family": "MixDeck-H7",
        "v1_scope": "1x stereo line-in, 1x stereo master-out, SD save/playback, SDRAM safe-window test, LED noise delta",
        "deferred_scope": "8-track concurrent mixing & full auxiliary physical I/O (planned after v1 hardware closure)",
        "stage_status": {
            "R7a_offline_prep": "READY_FOR_REVIEW",
            "R7b_design_and_fab": "UNMEASURED",
            "R7c_prototype_bench": "UNMEASURED",
        },
        "testpoints_and_fixtures": {
            "required_testpoints": [
                {"id": "TP_3V3_DIG", "net": "VDD_3V3_DIG", "purpose": "Digital rail voltage & ripple probe"},
                {"id": "TP_3V3_ANA", "net": "VDDA_3V3_AUD", "purpose": "Analog audio rail noise probe during LED sweep"},
                {"id": "TP_MCLK", "net": "SAI1_MCLK_A", "purpose": "12.288 MHz (256*48kHz) audio master clock check"},
                {"id": "TP_IN_L", "net": "AUD_LINE_IN_L", "purpose": "Left stereo input stimulus injection / check"},
                {"id": "TP_IN_R", "net": "AUD_LINE_IN_R", "purpose": "Right stereo input stimulus injection / check"},
                {"id": "TP_OUT_L", "net": "AUD_MAIN_OUT_L", "purpose": "Left master output capture / loopback"},
                {"id": "TP_OUT_R", "net": "AUD_MAIN_OUT_R", "purpose": "Right master output capture / loopback"},
                {"id": "TP_GND_AUD", "net": "AGND", "purpose": "Short-lead audio ground spring reference"},
                {"id": "TP_UART_TX", "net": "UART_DBG_TX", "purpose": "Firmware JSON telemetry output"},
                {"id": "TP_SD_CLK", "net": "SDMMC1_CK", "purpose": "SD card clock probe for MD05 stall triage"},
            ],
            "external_fixtures": [
                {
                    "id": "FIX_STEREO_LOOPBACK",
                    "description": "Balanced/unbalanced TRS loopback cable with documented attenuation & channel labeling (L=Tip, R=Ring)",
                    "record_required": ["fixture_model", "attenuation_db", "wiring_photo_sha"],
                },
                {
                    "id": "FIX_USB_AUDIO_INTERFACE",
                    "description": "Calibrated 48 kHz / 24-bit host USB audio interface for MD03/MD04 WAV capture",
                    "record_required": ["interface_model", "sample_rate_hz", "input_gain_setting", "termination_ohm"],
                },
            ],
        },
        "firmware_telemetry_contract": {
            "schema": MIXDECK_FW_TELEMETRY_SCHEMA,
            "transport": "UART 115200 8N1 newline-delimited JSON (NDJSON)",
            "required_common_fields": [
                "schema",
                "board_id",
                "revision",
                "fab_hash",
                "firmware_sha",
                "build_config",
                "test_id",
            ],
            "md01_fields": ["measured_mclk_hz", "measured_fs_hz", "boot_ok", "boot_log_sha"],
            "md02_fields": [
                "safe_addr_start",
                "safe_addr_end",
                "uncovered_ranges",
                "pattern",
                "dcache_enabled",
                "dma_active",
                "error_count",
                "error_addresses",
            ],
            "md05_fields": [
                "duration_s",
                "frame_seq_start",
                "frame_seq_list",
                "dropped_frames",
                "buffer_overflow_count",
                "buffer_peak_pct",
                "max_write_stall_ms",
                "recorded_bytes",
                "expected_bytes",
                "write_sha256",
                "readback_sha256",
            ],
        },
        "module_contracts_template": {
            "schema": CONTRACT_SCHEMA,
            "modules": [
                {
                    "id": "mixdeck_audio_left",
                    "kind": "analog_channel",
                    "datasheet_source": "MixDeck-H7 v1 stereo target (48kHz, OPA2134 / codec path)",
                    "input_net": "AUD_LINE_IN_L",
                    "output_net": "AUD_MAIN_OUT_L",
                    "forbidden_cross_nets": ["AUD_MAIN_OUT_R"],
                    "testpoint_nets": ["AUD_MAIN_OUT_L"],
                },
                {
                    "id": "mixdeck_audio_right",
                    "kind": "analog_channel",
                    "datasheet_source": "MixDeck-H7 v1 stereo target (48kHz, OPA2134 / codec path)",
                    "input_net": "AUD_LINE_IN_R",
                    "output_net": "AUD_MAIN_OUT_R",
                    "forbidden_cross_nets": ["AUD_MAIN_OUT_L"],
                    "testpoint_nets": ["AUD_MAIN_OUT_R"],
                },
            ],
        },
        "tests": [
            {
                "test_id": "MD01",
                "name": "Board, Fabrication Package & Firmware Identity Consistency",
                "conditions": {"target_fs_hz": 48000, "target_mclk_hz": 12288000, "clk_tol_ppm": 500},
                "limit_source": "MixDeck-H7 v1 requirement: exact board/fab/firmware hash match & 48kHz audio clock",
                "collect_only": False,
                "hardware_bench_result": "UNMEASURED",
                "on_fail_route": "W6 PinMux/firmware contract or build provenance",
            },
            {
                "test_id": "MD02",
                "name": "SDRAM Declared Safe-Window Read/Write Verification",
                "conditions": {"pattern": "walking_ones_and_prbs32", "dcache_enabled": True, "dma_active": True},
                "limit_source": "MixDeck-H7 v1 requirement: 0 read/write errors in declared safe SDRAM window",
                "collect_only": False,
                "hardware_bench_result": "UNMEASURED",
                "on_fail_route": "FMC timing, 6L routing/length match, or firmware MPU/cache config",
            },
            {
                "test_id": "MD03",
                "name": "48 kHz Stereo Left/Right Channel Separation & Polarity",
                "conditions": {"sample_rate_hz": 48000, "left_tone_hz": 1000.0, "right_tone_hz": 2000.0, "min_separation_db": 20.0},
                "limit_source": "MixDeck-H7 v1 stereo requirement: distinct L(1kHz)/R(2kHz) >=20dB separation, 0 clipping",
                "collect_only": False,
                "hardware_bench_result": "UNMEASURED",
                "on_fail_route": "W4 analog load/path or W6 I2S/SAI slot mapping",
            },
            {
                "test_id": "MD04",
                "name": "LED Off -> Full-On -> Off Audio Noise Floor Delta",
                "conditions": {"sequence": ["led_off_before", "led_full_on", "led_off_after"], "sample_rate_hz": 48000, "bandwidth_hz": [20, 20000]},
                "limit_source": None,  # Collect-only until prototype noise floor target is frozen!
                "collect_only": True,
                "hardware_bench_result": "UNMEASURED",
                "on_fail_route": "Power rail isolation, AGND/DGND return path, LED PWM refresh rate",
            },
            {
                "test_id": "MD05",
                "name": "Continuous SD Record & Playback Integrity (10 min v1 / 60 min extended)",
                "conditions": {"v1_duration_s": 600, "extended_duration_s": 3600, "max_dropped_frames": 0, "max_buffer_overflows": 0},
                "limit_source": "MixDeck-H7 v1 requirement: 0 dropped frames, 0 buffer overflows, byte-exact readback",
                "collect_only": False,
                "hardware_bench_result": "UNMEASURED",
                "on_fail_route": "DMA double-buffer sizing, cache coherency, or SDMMC write stall",
            },
        ],
    }


def build_test_record(
    *,
    board_id: str,
    revision: str,
    fab_hash: str,
    firmware_sha: str,
    build_config: str,
    test_id: str,
    source_kind: str,
    conditions: dict[str, Any],
    limit_source: str | None,
    raw_artifacts: list[dict[str, Any]],
    result: str,
    retest_of: str | None = None,
    findings: list[dict[str, Any]] | None = None,
    metrics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a canonical 12-field MixDeck-H7 verification record enforcing `source_kind` separation."""
    if source_kind not in {"synthetic", "hardware_bench"}:
        raise ValueError(f"Invalid source_kind '{source_kind}'; must be 'synthetic' or 'hardware_bench'.")
    if result not in {"PASS", "FAIL", "UNMEASURED"}:
        raise ValueError(f"Invalid result '{result}'; must be PASS, FAIL, or UNMEASURED.")
    return {
        "schema": MIXDECK_RECORD_SCHEMA,
        "board_id": board_id,
        "revision": revision,
        "fab_hash": fab_hash,
        "firmware_sha": firmware_sha,
        "build_config": build_config,
        "test_id": test_id,
        "source_kind": source_kind,
        "conditions": dict(conditions),
        "limit_source": limit_source,
        "raw_artifacts": list(raw_artifacts),
        "result": result,
        "retest_of": retest_of,
        # Explicit anti-fraud separation: synthetic runs NEVER set hardware_bench_result to PASS!
        "script_drill_result": result if source_kind == "synthetic" else None,
        "hardware_bench_result": result if source_kind == "hardware_bench" else "UNMEASURED",
        "findings": list(findings or []),
        "metrics": dict(metrics or {}),
    }


def _finite_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _finite_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        if not math.isfinite(val) or not val.is_integer():
            return None
        return int(val)
    try:
        s = str(val).strip()
        if not s:
            return None
        return int(s)
    except (TypeError, ValueError):
        return None


def assert_hardware_bench_claim(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Validate whether a set of MD01..MD05 records legitimately supports a hardware bench PASS claim.

    Strictly rejects any synthetic record, missing MD01..MD05 coverage, empty identity fields,
    empty/invalid raw_artifacts, mixed `(board_id, revision, fab_hash, firmware_sha, build_config)`,
    or UNMEASURED / FAIL item.
    """
    required_ids = {"MD01", "MD02", "MD03", "MD04", "MD05"}
    blockers: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    identities: set[tuple[str, str, str, str, str]] = set()

    for rec in records:
        tid = str(rec.get("test_id") or "")
        seen_ids.add(tid)
        if rec.get("source_kind") != "hardware_bench":
            blockers.append(
                {
                    "code": "SYNTHETIC_DATA_NOT_HARDWARE_BENCH",
                    "test_id": tid,
                    "message": f"Record '{tid}' has source_kind='{rec.get('source_kind')}'; synthetic playback cannot count as hardware bench pass.",
                }
            )
        if rec.get("result") != "PASS":
            blockers.append(
                {
                    "code": f"BENCH_ITEM_NOT_PASS:{rec.get('result')}",
                    "test_id": tid,
                    "message": f"Record '{tid}' result is '{rec.get('result')}', not PASS.",
                }
            )
        if not (isinstance(rec.get("limit_source"), str) and rec["limit_source"].strip()):
            blockers.append(
                {
                    "code": "BENCH_LIMIT_SOURCE_MISSING",
                    "test_id": tid,
                    "message": f"Record '{tid}' lacks an explicit limit_source.",
                }
            )
        empty_id_fields = [
            fld
            for fld in ("board_id", "revision", "fab_hash", "firmware_sha", "build_config")
            if not (isinstance(rec.get(fld), str) and rec[fld].strip())
        ]
        if empty_id_fields:
            blockers.append(
                {
                    "code": "BENCH_IDENTITY_FIELD_EMPTY",
                    "test_id": tid,
                    "fields": empty_id_fields,
                    "message": f"Record '{tid}' has empty required identity field(s): {empty_id_fields}.",
                }
            )
        arts = rec.get("raw_artifacts")
        valid_arts = (
            isinstance(arts, list)
            and len(arts) > 0
            and all(
                isinstance(a, dict)
                and isinstance(a.get("path"), str)
                and bool(a["path"].strip())
                and isinstance(a.get("sha256"), str)
                and bool(a["sha256"].strip())
                for a in arts
            )
        )
        if not valid_arts:
            blockers.append(
                {
                    "code": "BENCH_RAW_ARTIFACTS_MISSING",
                    "test_id": tid,
                    "message": f"Record '{tid}' must attach non-empty raw_artifacts with valid path and sha256.",
                }
            )
        identities.add(
            (
                str(rec.get("board_id") or "").strip(),
                str(rec.get("revision") or "").strip(),
                str(rec.get("fab_hash") or "").strip(),
                str(rec.get("firmware_sha") or "").strip(),
                str(rec.get("build_config") or "").strip(),
            )
        )

    missing_ids = sorted(required_ids - seen_ids)
    if missing_ids:
        blockers.append(
            {
                "code": "MISSING_REQUIRED_BENCH_TESTS",
                "missing_tests": missing_ids,
                "message": f"Missing required hardware bench items: {missing_ids}",
            }
        )
    if len(identities) > 1:
        blockers.append(
            {
                "code": "MIXED_BOARD_OR_FIRMWARE_VERSIONS",
                "message": "MD01..MD05 records do not belong to the same (board_id, revision, fab_hash, firmware_sha, build_config).",
            }
        )

    hard_fail_codes = {
        "SYNTHETIC_DATA_NOT_HARDWARE_BENCH",
        "MIXED_BOARD_OR_FIRMWARE_VERSIONS",
        "BENCH_IDENTITY_FIELD_EMPTY",
        "BENCH_RAW_ARTIFACTS_MISSING",
    }
    if any(b["code"] in hard_fail_codes or b["code"].endswith(":FAIL") for b in blockers):
        verdict = "FAIL"
    elif blockers:
        verdict = "UNMEASURED"
    else:
        verdict = "PASS"

    return {
        "hardware_bench_claimed": verdict == "PASS",
        "verdict": verdict,
        "blockers": blockers,
    }


def generate_synthetic_stereo_wav(
    path: Path,
    *,
    sample_rate: int = 48000,
    duration_s: float = 0.05,
    left_freq_hz: float = 1000.0,
    right_freq_hz: float = 2000.0,
    left_amp: float = 0.45,
    right_amp: float = 0.45,
    noise_amp: float = 0.0,
    seed: int = 42,
    sample_width: int = 2,
) -> Path:
    """Generate a deterministic 16-bit or 24-bit stereo PCM WAV for offline R7a script verification."""
    if sample_width not in (2, 3):
        raise ValueError(f"sample_width must be 2 (16-bit) or 3 (24-bit), got {sample_width}")
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = max(1, int(round(sample_rate * duration_s)))
    rng = random.Random(seed)
    frames = bytearray()
    max_pos = 32767 if sample_width == 2 else 8388607
    min_neg = -32768 if sample_width == 2 else -8388608
    for i in range(n_frames):
        t = i / sample_rate
        l_val = left_amp * math.sin(2.0 * math.pi * left_freq_hz * t) + (rng.uniform(-noise_amp, noise_amp) if noise_amp else 0.0)
        r_val = right_amp * math.sin(2.0 * math.pi * right_freq_hz * t) + (rng.uniform(-noise_amp, noise_amp) if noise_amp else 0.0)
        li = max(min_neg, min(max_pos, int(round(l_val * max_pos))))
        ri = max(min_neg, min(max_pos, int(round(r_val * max_pos))))
        if sample_width == 2:
            frames.extend(struct.pack("<hh", li, ri))
        else:
            frames.extend(li.to_bytes(3, "little", signed=True))
            frames.extend(ri.to_bytes(3, "little", signed=True))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(sample_width)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))
    return path


def _read_stereo_pcm(path: Path) -> tuple[int, list[float], list[float], int, int]:
    """Read & validate a 16-bit or 24-bit stereo PCM WAV file; raises ValueError on corrupt/invalid files."""
    if not path.is_file() or path.stat().st_size < 44:
        raise ValueError(f"WAV file missing or truncated (<44 bytes): {path}")
    try:
        with wave.open(str(path), "rb") as wf:
            nch = wf.getnchannels()
            sw = wf.getsampwidth()
            sr = wf.getframerate()
            nf = wf.getnframes()
            raw = wf.readframes(nf)
    except (wave.Error, EOFError, OSError) as exc:
        raise ValueError(f"Corrupt WAV container: {exc}") from exc
    if nch != 2 or sw not in (2, 3):
        raise ValueError(f"Expected 2-channel 16-bit or 24-bit PCM WAV, got {nch}ch {sw * 8}-bit")
    if sr <= 0:
        raise ValueError(f"Invalid WAV sample rate: {sr}")
    expected_bytes = nf * nch * sw
    if nf == 0 or len(raw) != expected_bytes:
        raise ValueError(f"Truncated PCM payload: expected {expected_bytes} bytes, got {len(raw)}")
    left: list[float] = []
    right: list[float] = []
    clips = 0
    if sw == 2:
        for l_i, r_i in struct.iter_unpack("<hh", raw):
            if abs(l_i) >= 32767 or abs(r_i) >= 32767:
                clips += 1
            left.append(l_i / 32768.0)
            right.append(r_i / 32768.0)
    else:
        for off in range(0, len(raw), 6):
            l_i = int.from_bytes(raw[off : off + 3], "little", signed=True)
            r_i = int.from_bytes(raw[off + 3 : off + 6], "little", signed=True)
            if abs(l_i) >= 8388607 or abs(r_i) >= 8388607:
                clips += 1
            left.append(l_i / 8388608.0)
            right.append(r_i / 8388608.0)
    return sr, left, right, clips, sw * 8


def _read_stereo_pcm16(path: Path) -> tuple[int, list[float], list[float], int]:
    """Backward-compatible wrapper supporting both 16-bit and 24-bit stereo PCM WAV."""
    sr, left, right, clips, _bits = _read_stereo_pcm(path)
    return sr, left, right, clips


def _goertzel_mag(samples: list[float], sample_rate: int, target_hz: float) -> float:
    """Exact single-frequency Goertzel DFT amplitude normalized by N."""
    n = len(samples)
    if n == 0:
        return 0.0
    omega = 2.0 * math.pi * target_hz / sample_rate
    coeff = 2.0 * math.cos(omega)
    s_prev = 0.0
    s_prev2 = 0.0
    for x in samples:
        s = x + coeff * s_prev - s_prev2
        s_prev2 = s_prev
        s_prev = s
    power = s_prev2 * s_prev2 + s_prev * s_prev - coeff * s_prev * s_prev2
    return (2.0 * math.sqrt(max(0.0, power))) / n


def _rms_dbfs(samples: list[float]) -> float:
    if not samples:
        return -120.0
    rms = math.sqrt(sum(x * x for x in samples) / len(samples))
    if rms <= 1e-12:
        return -120.0
    return 20.0 * math.log10(rms)


def evaluate_md01_identity(
    expected: dict[str, Any],
    telemetry: dict[str, Any],
    *,
    source_kind: str = "synthetic",
    artifact_path: Path | None = None,
    retest_of: str | None = None,
) -> dict[str, Any]:
    """MD01: Verify board ID, revision, fab package hash, firmware SHA, build config & audio clock."""
    findings: list[dict[str, Any]] = []
    for fld, code in (
        ("board_id", "MD01_BOARD_ID_MISMATCH"),
        ("revision", "MD01_REVISION_MISMATCH"),
        ("fab_hash", "MD01_FAB_HASH_MISMATCH"),
        ("firmware_sha", "MD01_FIRMWARE_SHA_MISMATCH"),
        ("build_config", "MD01_BUILD_CONFIG_MISMATCH"),
    ):
        if str(telemetry.get(fld) or "") != str(expected.get(fld) or ""):
            findings.append(
                {
                    "code": code,
                    "field": fld,
                    "expected": expected.get(fld),
                    "actual": telemetry.get(fld),
                    "message": f"MD01 {fld} mismatch: expected '{expected.get(fld)}', got '{telemetry.get(fld)}'.",
                }
            )
    if not telemetry.get("boot_ok", False):
        findings.append({"code": "MD01_BOOT_FAIL", "message": "Firmware reported boot_ok=False."})

    target_fs = _finite_float(expected.get("target_fs_hz", 48000.0))
    clk_tol_ppm = _finite_float(expected.get("clk_tol_ppm", 500.0))
    meas_fs_raw = telemetry.get("measured_fs_hz")
    meas_fs = _finite_float(meas_fs_raw)
    if target_fs is None or target_fs <= 0.0 or clk_tol_ppm is None or clk_tol_ppm < 0.0:
        findings.append({"code": "MD01_INVALID_CONDITION", "message": "Non-finite or invalid target_fs_hz / clk_tol_ppm condition."})
    elif meas_fs_raw is None:
        findings.append({"code": "MD01_CLOCK_MISSING", "message": "Measured audio sample clock missing."})
    elif meas_fs is None or meas_fs <= 0.0:
        findings.append({"code": "MD01_INVALID_CLOCK_VALUE", "actual": str(meas_fs_raw), "message": f"Measured audio Fs '{meas_fs_raw}' is non-finite or non-positive."})
    else:
        ppm = abs(meas_fs - target_fs) / target_fs * 1e6
        if not math.isfinite(ppm) or ppm > clk_tol_ppm:
            findings.append({"code": "MD01_CLOCK_OUT_OF_TOL", "ppm": round(ppm, 2) if math.isfinite(ppm) else None, "message": f"Audio Fs error {ppm:.1f} ppm exceeds tolerance."})

    if "measured_mclk_hz" in telemetry and telemetry.get("measured_mclk_hz") is not None:
        mclk = _finite_float(telemetry.get("measured_mclk_hz"))
        if mclk is None or mclk <= 0.0:
            findings.append({"code": "MD01_INVALID_MCLK_VALUE", "message": f"Non-finite or non-positive measured_mclk_hz: {telemetry.get('measured_mclk_hz')}."})

    arts = [{"path": str(artifact_path), "sha256": sha(artifact_path.read_bytes())}] if artifact_path and artifact_path.is_file() else []
    res = "FAIL" if findings else "PASS"
    return build_test_record(
        board_id=str(telemetry.get("board_id") or expected.get("board_id") or ""),
        revision=str(telemetry.get("revision") or expected.get("revision") or ""),
        fab_hash=str(telemetry.get("fab_hash") or expected.get("fab_hash") or ""),
        firmware_sha=str(telemetry.get("firmware_sha") or expected.get("firmware_sha") or ""),
        build_config=str(telemetry.get("build_config") or expected.get("build_config") or ""),
        test_id="MD01",
        source_kind=source_kind,
        conditions={"target_fs_hz": target_fs, "clk_tol_ppm": clk_tol_ppm},
        limit_source="MixDeck-H7 v1 requirement: exact identity match & 48kHz clock within 500ppm",
        raw_artifacts=arts,
        result=res,
        retest_of=retest_of,
        findings=findings,
        metrics={"measured_fs_hz": meas_fs, "boot_ok": telemetry.get("boot_ok")},
    )


def evaluate_md02_sdram(
    telemetry: dict[str, Any],
    *,
    source_kind: str = "synthetic",
    artifact_path: Path | None = None,
    retest_of: str | None = None,
) -> dict[str, Any]:
    """MD02: Verify SDRAM declared safe window has zero read/write errors and discloses uncovered range."""
    findings: list[dict[str, Any]] = []
    err_cnt = _finite_int(telemetry.get("error_count"))
    err_addrs = list(telemetry.get("error_addresses") or [])
    start_ok = isinstance(telemetry.get("safe_addr_start"), str) and bool(telemetry["safe_addr_start"].strip())
    end_ok = isinstance(telemetry.get("safe_addr_end"), str) and bool(telemetry["safe_addr_end"].strip())
    if err_cnt is None or err_cnt < 0 or not start_ok or not end_ok:
        findings.append({"code": "MD02_INCOMPLETE_TELEMETRY", "message": "Missing, whitespace-only, or non-finite SDRAM address range or error_count."})
        res = "UNMEASURED" if telemetry.get("error_count") is None and start_ok and end_ok else "FAIL"
    elif err_cnt > 0 or err_addrs:
        findings.append(
            {
                "code": "MD02_SDRAM_BIT_ERROR",
                "error_count": max(err_cnt, len(err_addrs)),
                "error_addresses": err_addrs,
                "message": f"SDRAM verification failed with {max(err_cnt, len(err_addrs))} error(s) at {err_addrs[:8]}.",
            }
        )
        res = "FAIL"
    else:
        res = "PASS"

    arts = [{"path": str(artifact_path), "sha256": sha(artifact_path.read_bytes())}] if artifact_path and artifact_path.is_file() else []
    return build_test_record(
        board_id=str(telemetry.get("board_id") or ""),
        revision=str(telemetry.get("revision") or ""),
        fab_hash=str(telemetry.get("fab_hash") or ""),
        firmware_sha=str(telemetry.get("firmware_sha") or ""),
        build_config=str(telemetry.get("build_config") or ""),
        test_id="MD02",
        source_kind=source_kind,
        conditions={
            "safe_addr_start": telemetry.get("safe_addr_start"),
            "safe_addr_end": telemetry.get("safe_addr_end"),
            "uncovered_ranges": telemetry.get("uncovered_ranges") or [],
            "pattern": telemetry.get("pattern"),
            "dcache_enabled": telemetry.get("dcache_enabled"),
            "dma_active": telemetry.get("dma_active"),
        },
        limit_source="MixDeck-H7 v1 requirement: 0 SDRAM errors in declared safe address range",
        raw_artifacts=arts,
        result=res,
        retest_of=retest_of,
        findings=findings,
        metrics={"error_count": err_cnt, "error_addresses": err_addrs},
    )


def evaluate_md03_stereo_channels(
    wav_path: Path,
    *,
    identity: dict[str, Any],
    expected_sample_rate: int = 48000,
    left_freq_hz: float = 1000.0,
    right_freq_hz: float = 2000.0,
    min_separation_db: float = 20.0,
    min_driven_dbfs: float = -40.0,
    source_kind: str = "synthetic",
    retest_of: str | None = None,
) -> dict[str, Any]:
    """MD03: Analyze 16-bit or 24-bit stereo WAV for L/R separation, minimum signal level, swap, clipping, or corrupt file."""
    findings: list[dict[str, Any]] = []
    metrics: dict[str, Any] = {}
    arts = [{"path": str(wav_path), "sha256": sha(wav_path.read_bytes())}] if wav_path.is_file() else []

    exp_sr = _finite_int(expected_sample_rate)
    lf = _finite_float(left_freq_hz)
    rf = _finite_float(right_freq_hz)
    min_sep = _finite_float(min_separation_db)
    min_drv = _finite_float(min_driven_dbfs)
    if (
        exp_sr is None
        or exp_sr <= 0
        or lf is None
        or lf <= 0.0
        or rf is None
        or rf <= 0.0
        or abs(lf - rf) < 1e-6
        or min_sep is None
        or min_sep < 0.0
        or min_drv is None
        or min_drv > 0.0
    ):
        findings.append({"code": "MD03_INVALID_CONDITION", "message": "Non-finite or invalid MD03 frequency/threshold condition."})
        return build_test_record(
            **identity,
            test_id="MD03",
            source_kind=source_kind,
            conditions={
                "expected_sample_rate": exp_sr,
                "left_freq_hz": lf,
                "right_freq_hz": rf,
                "min_separation_db": min_sep,
                "min_driven_dbfs": min_drv,
            },
            limit_source="MixDeck-H7 v1 stereo 48kHz channel separation >=20dB, driven level >=-40dBFS, 0 clips",
            raw_artifacts=arts,
            result="FAIL",
            retest_of=retest_of,
            findings=findings,
            metrics=metrics,
        )

    try:
        sr, left, right, clips, bit_depth = _read_stereo_pcm(wav_path)
    except ValueError as exc:
        findings.append({"code": "MD03_RAW_FILE_CORRUPT", "message": str(exc)})
        return build_test_record(
            **identity,
            test_id="MD03",
            source_kind=source_kind,
            conditions={"expected_sample_rate": exp_sr, "left_freq_hz": lf, "right_freq_hz": rf},
            limit_source="MixDeck-H7 v1 stereo 48kHz channel separation >=20dB, driven level >=-40dBFS, 0 clips",
            raw_artifacts=arts,
            result="FAIL",
            retest_of=retest_of,
            findings=findings,
            metrics=metrics,
        )

    if sr != exp_sr:
        findings.append({"code": "MD03_SAMPLE_RATE_MISMATCH", "expected": exp_sr, "actual": sr, "message": f"Sample rate {sr} != {exp_sr} Hz."})
    if clips > 0:
        findings.append({"code": "MD03_CLIPPING_DETECTED", "clip_count": clips, "message": f"Detected {clips} clipped samples."})

    l_at_lf = _goertzel_mag(left, sr, lf)
    l_at_rf = _goertzel_mag(left, sr, rf)
    r_at_lf = _goertzel_mag(right, sr, lf)
    r_at_rf = _goertzel_mag(right, sr, rf)

    l_driven_dbfs = 20.0 * math.log10(max(l_at_lf, 1e-12))
    r_driven_dbfs = 20.0 * math.log10(max(r_at_rf, 1e-12))
    l_sep_db = 20.0 * math.log10(max(l_at_lf, 1e-9) / max(l_at_rf, 1e-9))
    r_sep_db = 20.0 * math.log10(max(r_at_rf, 1e-9) / max(r_at_lf, 1e-9))
    metrics = {
        "sample_rate_hz": sr,
        "bit_depth": bit_depth,
        "clip_count": clips,
        "left_at_left_hz": round(l_at_lf, 5),
        "left_at_right_hz": round(l_at_rf, 5),
        "right_at_left_hz": round(r_at_lf, 5),
        "right_at_right_hz": round(r_at_rf, 5),
        "left_driven_dbfs": round(l_driven_dbfs, 2),
        "right_driven_dbfs": round(r_driven_dbfs, 2),
        "left_separation_db": round(l_sep_db, 2),
        "right_separation_db": round(r_sep_db, 2),
    }

    if l_at_rf > l_at_lf and r_at_lf > r_at_rf:
        findings.append(
            {
                "code": "MD03_STEREO_CHANNEL_SWAP",
                "message": f"Left and Right channels are swapped (L={rf}Hz>{lf}Hz, R={lf}Hz>{rf}Hz).",
            }
        )
    else:
        if (not math.isfinite(l_driven_dbfs)) or (not math.isfinite(r_driven_dbfs)) or l_driven_dbfs < min_drv or r_driven_dbfs < min_drv:
            findings.append(
                {
                    "code": "MD03_SIGNAL_TOO_WEAK",
                    "left_driven_dbfs": round(l_driven_dbfs, 2),
                    "right_driven_dbfs": round(r_driven_dbfs, 2),
                    "min_driven_dbfs": min_drv,
                    "message": f"Driven channel level below {min_drv:.1f} dBFS (L={l_driven_dbfs:.1f} dBFS, R={r_driven_dbfs:.1f} dBFS); dead/silent channel cannot pass separation check.",
                }
            )
        if (not math.isfinite(l_sep_db)) or (not math.isfinite(r_sep_db)) or l_sep_db < min_sep or r_sep_db < min_sep:
            findings.append(
                {
                    "code": "MD03_LOW_CHANNEL_SEPARATION",
                    "message": f"Channel separation below {min_sep} dB (L={l_sep_db:.1f} dB, R={r_sep_db:.1f} dB).",
                }
            )

    return build_test_record(
        **identity,
        test_id="MD03",
        source_kind=source_kind,
        conditions={
            "expected_sample_rate": exp_sr,
            "left_freq_hz": lf,
            "right_freq_hz": rf,
            "min_separation_db": min_sep,
            "min_driven_dbfs": min_drv,
        },
        limit_source="MixDeck-H7 v1 stereo 48kHz channel separation >=20dB, driven level >=-40dBFS, 0 clips",
        raw_artifacts=arts,
        result="FAIL" if findings else "PASS",
        retest_of=retest_of,
        findings=findings,
        metrics=metrics,
    )


def evaluate_md04_led_noise(
    wav_off_before: Path,
    wav_full_on: Path,
    wav_off_after: Path,
    *,
    identity: dict[str, Any],
    max_delta_db: float | None = None,
    limit_source: str | None = None,
    source_kind: str = "synthetic",
    retest_of: str | None = None,
) -> dict[str, Any]:
    """MD04: Measure LED-off -> full-on -> off noise delta (16/24-bit WAV, matching sample rates); stays UNMEASURED if limit missing!"""
    findings: list[dict[str, Any]] = []
    arts = [
        {"role": role, "path": str(p), "sha256": sha(p.read_bytes()) if p.is_file() else None}
        for role, p in (("led_off_before", wav_off_before), ("led_full_on", wav_full_on), ("led_off_after", wav_off_after))
    ]
    try:
        sr1, l1, r1, _, b1 = _read_stereo_pcm(wav_off_before)
        sr2, l2, r2, _, b2 = _read_stereo_pcm(wav_full_on)
        sr3, l3, r3, _, b3 = _read_stereo_pcm(wav_off_after)
    except ValueError as exc:
        findings.append({"code": "MD04_RAW_FILE_CORRUPT", "message": str(exc)})
        return build_test_record(
            **identity,
            test_id="MD04",
            source_kind=source_kind,
            conditions={"sequence": ["led_off_before", "led_full_on", "led_off_after"]},
            limit_source=limit_source,
            raw_artifacts=arts,
            result="FAIL",
            retest_of=retest_of,
            findings=findings,
            metrics={},
        )

    off1_db = _rms_dbfs(l1 + r1)
    on_db = _rms_dbfs(l2 + r2)
    off2_db = _rms_dbfs(l3 + r3)
    baseline_db = 0.5 * (off1_db + off2_db)
    delta_db = on_db - baseline_db
    metrics = {
        "sample_rates_hz": [sr1, sr2, sr3],
        "bit_depths": [b1, b2, b3],
        "off_before_dbfs": round(off1_db, 2),
        "full_on_dbfs": round(on_db, 2),
        "off_after_dbfs": round(off2_db, 2),
        "noise_delta_db": round(delta_db, 2),
        "baseline_repeatability_db": round(abs(off2_db - off1_db), 2),
    }

    sr_mismatch = len({sr1, sr2, sr3}) > 1
    if sr_mismatch:
        findings.append(
            {
                "code": "MD04_SAMPLE_RATE_MISMATCH",
                "sample_rates_hz": [sr1, sr2, sr3],
                "message": f"MD04 WAV segments have inconsistent sample rates: {[sr1, sr2, sr3]}.",
            }
        )

    parsed_max_delta = _finite_float(max_delta_db) if max_delta_db is not None else None
    if max_delta_db is not None and parsed_max_delta is None:
        findings.append(
            {
                "code": "MD04_INVALID_THRESHOLD",
                "max_delta_db": str(max_delta_db),
                "message": f"Non-finite max_delta_db threshold '{max_delta_db}' is forbidden.",
            }
        )
        res = "FAIL"
    elif sr_mismatch:
        res = "FAIL"
    elif max_delta_db is None or not (limit_source and str(limit_source).strip()):
        findings.append(
            {
                "code": "MD04_NOISE_LIMIT_MISSING",
                "message": "Noise floor target or limit_source not frozen; recorded collect-only measurements as UNMEASURED.",
            }
        )
        res = "UNMEASURED"
    elif (not math.isfinite(delta_db)) or parsed_max_delta is None or delta_db > parsed_max_delta:
        findings.append(
            {
                "code": "MD04_LED_NOISE_EXCEEDED",
                "message": f"LED full-on noise increase +{delta_db:.2f} dB exceeds limit {parsed_max_delta:.2f} dB.",
            }
        )
        res = "FAIL"
    else:
        res = "PASS"

    return build_test_record(
        **identity,
        test_id="MD04",
        source_kind=source_kind,
        conditions={"sequence": ["led_off_before", "led_full_on", "led_off_after"], "max_delta_db": parsed_max_delta},
        limit_source=limit_source,
        raw_artifacts=arts,
        result=res,
        retest_of=retest_of,
        findings=findings,
        metrics=metrics,
    )


def evaluate_md05_continuous_record(
    telemetry: dict[str, Any],
    *,
    min_duration_s: float = 600.0,
    source_kind: str = "synthetic",
    artifact_path: Path | None = None,
    retest_of: str | None = None,
) -> dict[str, Any]:
    """MD05: Verify continuous SD record/playback frame continuity, zero drops/overflows & byte readback."""
    findings: list[dict[str, Any]] = []
    raw_seq = telemetry.get("frame_seq_list")
    seq = list(raw_seq) if isinstance(raw_seq, (list, tuple)) else []
    jumps: list[dict[str, int]] = []
    if len(seq) == 0:
        findings.append({"code": "MD05_FRAME_SEQ_EMPTY", "message": "frame_seq_list is empty; frame continuity cannot be verified."})
    elif len(seq) < 2:
        findings.append({"code": "MD05_FRAME_SEQ_TOO_SHORT", "message": "frame_seq_list requires at least 2 integer entries to verify continuity."})
    else:
        parsed_seq: list[int] = []
        seq_invalid = False
        for elem in seq:
            iv = _finite_int(elem)
            if iv is None:
                seq_invalid = True
                break
            parsed_seq.append(iv)
        if seq_invalid:
            findings.append({"code": "MD05_FRAME_SEQ_INVALID", "message": "frame_seq_list contains non-integer/non-finite entries."})
        else:
            for idx in range(1, len(parsed_seq)):
                if parsed_seq[idx] != parsed_seq[idx - 1] + 1:
                    jumps.append({"index": idx, "prev": parsed_seq[idx - 1], "curr": parsed_seq[idx]})
            if jumps:
                findings.append(
                    {
                        "code": "MD05_FRAME_SEQ_JUMP",
                        "jumps": jumps[:8],
                        "message": f"Detected {len(jumps)} frame sequence jump(s); first jump at idx {jumps[0]['index']} ({jumps[0]['prev']} -> {jumps[0]['curr']}).",
                    }
                )

    dropped = _finite_int(telemetry.get("dropped_frames"))
    if dropped is None or dropped < 0:
        findings.append({"code": "MD05_INVALID_DROPPED_FRAMES", "message": f"Invalid or negative dropped_frames: {telemetry.get('dropped_frames')}."})
    elif dropped > 0:
        findings.append({"code": "MD05_DROPPED_FRAMES", "dropped_frames": dropped, "message": f"Dropped {dropped} audio frames."})

    overflows = _finite_int(telemetry.get("buffer_overflow_count"))
    if overflows is None or overflows < 0:
        findings.append({"code": "MD05_INVALID_BUFFER_OVERFLOW", "message": f"Invalid or negative buffer_overflow_count: {telemetry.get('buffer_overflow_count')}."})
    elif overflows > 0:
        findings.append({"code": "MD05_BUFFER_OVERFLOW", "overflows": overflows, "message": f"Recorded {overflows} DMA/ring buffer overflow(s)."})

    w_sha = telemetry.get("write_sha256")
    r_sha = telemetry.get("readback_sha256")
    if not (isinstance(w_sha, str) and w_sha.strip()) or not (isinstance(r_sha, str) and r_sha.strip()):
        findings.append({"code": "MD05_HASH_MISSING", "message": "Missing or empty write_sha256 / readback_sha256."})
    elif w_sha.strip() != r_sha.strip():
        findings.append({"code": "MD05_READBACK_MISMATCH", "message": "SD file readback SHA-256 does not match written stream SHA-256."})

    rec_bytes = _finite_int(telemetry.get("recorded_bytes"))
    exp_bytes = _finite_int(telemetry.get("expected_bytes"))
    if rec_bytes is None or exp_bytes is None or rec_bytes <= 0 or exp_bytes <= 0:
        findings.append({"code": "MD05_INVALID_BYTE_COUNT", "message": f"Invalid or non-positive recorded/expected bytes ({rec_bytes}/{exp_bytes})."})
    elif rec_bytes != exp_bytes:
        findings.append({"code": "MD05_FILE_LENGTH_MISMATCH", "message": "Recorded file length does not match expected frame byte count."})

    min_dur = _finite_float(min_duration_s)
    dur_s = _finite_float(telemetry.get("duration_s"))
    if min_dur is None or min_dur <= 0.0 or dur_s is None or dur_s < 0.0:
        findings.append({"code": "MD05_INVALID_DURATION", "duration_s": str(telemetry.get("duration_s")), "message": f"Non-finite or invalid duration_s ({telemetry.get('duration_s')}) / min_duration_s ({min_duration_s})."})
    elif dur_s < min_dur:
        findings.append({"code": "MD05_DURATION_SHORT", "duration_s": dur_s, "min_duration_s": min_dur, "message": f"Run duration {dur_s}s < required {min_dur}s."})

    arts = [{"path": str(artifact_path), "sha256": sha(artifact_path.read_bytes())}] if artifact_path and artifact_path.is_file() else []
    return build_test_record(
        board_id=str(telemetry.get("board_id") or ""),
        revision=str(telemetry.get("revision") or ""),
        fab_hash=str(telemetry.get("fab_hash") or ""),
        firmware_sha=str(telemetry.get("firmware_sha") or ""),
        build_config=str(telemetry.get("build_config") or ""),
        test_id="MD05",
        source_kind=source_kind,
        conditions={"min_duration_s": min_dur, "max_dropped_frames": 0, "max_buffer_overflows": 0},
        limit_source="MixDeck-H7 v1 requirement: 0 frame jumps/drops/overflows, byte-exact SD readback",
        raw_artifacts=arts,
        result="FAIL" if findings else "PASS",
        retest_of=retest_of,
        findings=findings,
        metrics={
            "duration_s": dur_s,
            "frame_jumps": len(jumps),
            "dropped_frames": dropped,
            "buffer_overflow_count": overflows,
            "max_write_stall_ms": telemetry.get("max_write_stall_ms"),
        },
    )


def run_r7a_offline_drills(work_dir: Path) -> dict[str, Any]:
    """Execute complete R7a offline positive + 6 mandatory negative drills + anti-fraud guard check."""
    wdir = Path(work_dir).resolve()
    wdir.mkdir(parents=True, exist_ok=True)
    plan = build_mixdeck_offline_plan()

    ident = {
        "board_id": "MIXDECK-H7-EVT0",
        "revision": "rev0.1",
        "fab_hash": "fab_placeholder_r7a_synthetic",
        "firmware_sha": "fw_placeholder_r7a_synthetic",
        "build_config": "stm32h743_48k_release",
    }

    # Positive synthetic baselines
    pos_md01 = evaluate_md01_identity(
        {**ident, "target_fs_hz": 48000, "clk_tol_ppm": 500},
        {**ident, "measured_fs_hz": 48001.0, "boot_ok": True},
        source_kind="synthetic",
    )
    pos_md02 = evaluate_md02_sdram(
        {
            **ident,
            "safe_addr_start": "0xC0000000",
            "safe_addr_end": "0xC1F00000",
            "uncovered_ranges": ["0xC1F00000..0xC2000000 (stack/DMA scratch)"],
            "pattern": "walking_ones_and_prbs32",
            "dcache_enabled": True,
            "dma_active": True,
            "error_count": 0,
            "error_addresses": [],
        },
        source_kind="synthetic",
    )
    wav_stereo_ok = generate_synthetic_stereo_wav(wdir / "md03_good.wav", sample_rate=48000, left_freq_hz=1000.0, right_freq_hz=2000.0)
    pos_md03 = evaluate_md03_stereo_channels(wav_stereo_ok, identity=ident, source_kind="synthetic")

    wav_off1 = generate_synthetic_stereo_wav(wdir / "md04_off1.wav", left_amp=0.0, right_amp=0.0, noise_amp=0.0005, seed=1)
    wav_on = generate_synthetic_stereo_wav(wdir / "md04_on.wav", left_amp=0.0, right_amp=0.0, noise_amp=0.0006, seed=2)
    wav_off2 = generate_synthetic_stereo_wav(wdir / "md04_off2.wav", left_amp=0.0, right_amp=0.0, noise_amp=0.0005, seed=3)
    pos_md04_with_limit = evaluate_md04_led_noise(
        wav_off1, wav_on, wav_off2, identity=ident, max_delta_db=3.0, limit_source="Synthetic drill threshold +3.0dB", source_kind="synthetic"
    )
    pos_md05 = evaluate_md05_continuous_record(
        {
            **ident,
            "duration_s": 600.0,
            "frame_seq_list": list(range(100, 200)),
            "dropped_frames": 0,
            "buffer_overflow_count": 0,
            "max_write_stall_ms": 14.2,
            "recorded_bytes": 115200000,
            "expected_bytes": 115200000,
            "write_sha256": "abc123",
            "readback_sha256": "abc123",
        },
        source_kind="synthetic",
    )

    # 6 Mandatory R7a Negative Drills
    # 1. Board / firmware hash mismatch (MD01)
    neg1_md01_mismatch = evaluate_md01_identity(
        {**ident, "target_fs_hz": 48000},
        {**ident, "firmware_sha": "fw_OLD_STALE_HASH", "measured_fs_hz": 48000.0, "boot_ok": True},
        source_kind="synthetic",
    )
    # 2. SDRAM single-bit address error (MD02)
    neg2_md02_bit_err = evaluate_md02_sdram(
        {
            **ident,
            "safe_addr_start": "0xC0000000",
            "safe_addr_end": "0xC1F00000",
            "pattern": "walking_ones",
            "dcache_enabled": True,
            "dma_active": True,
            "error_count": 1,
            "error_addresses": ["0xC0042A10"],
        },
        source_kind="synthetic",
    )
    # 3. Left/Right stereo channel swap at 48 kHz (MD03)
    wav_swapped = generate_synthetic_stereo_wav(wdir / "md03_swapped.wav", sample_rate=48000, left_freq_hz=2000.0, right_freq_hz=1000.0)
    neg3_md03_swap = evaluate_md03_stereo_channels(wav_swapped, identity=ident, source_kind="synthetic")
    # 4. Missing noise limit -> collect-only UNMEASURED (MD04)
    neg4_md04_no_limit = evaluate_md04_led_noise(
        wav_off1, wav_on, wav_off2, identity=ident, max_delta_db=None, limit_source=None, source_kind="synthetic"
    )
    # 5. Frame counter jump & buffer overflow (MD05)
    bad_seq = list(range(100, 150)) + list(range(153, 200))
    neg5_md05_jump = evaluate_md05_continuous_record(
        {
            **ident,
            "duration_s": 600.0,
            "frame_seq_list": bad_seq,
            "dropped_frames": 3,
            "buffer_overflow_count": 1,
            "max_write_stall_ms": 210.5,
            "recorded_bytes": 115200000,
            "expected_bytes": 115200000,
            "write_sha256": "abc123",
            "readback_sha256": "abc123",
        },
        source_kind="synthetic",
    )
    # 6. Corrupt raw WAV file (MD03)
    wav_corrupt = wdir / "md03_corrupt.wav"
    wav_corrupt.write_bytes(b"RIFF_TRUNCATED_GARBAGE")
    neg6_corrupt_file = evaluate_md03_stereo_channels(wav_corrupt, identity=ident, source_kind="synthetic")

    # Anti-fraud check: attempting to claim all-PASS synthetic drills as hardware bench MUST FAIL!
    fraud_check = assert_hardware_bench_claim([pos_md01, pos_md02, pos_md03, pos_md04_with_limit, pos_md05])

    report = {
        "schema": MIXDECK_PLAN_SCHEMA,
        "stage_status": plan["stage_status"],
        "hardware_bench_status": "UNMEASURED",
        "positive_synthetic_drills": {
            "MD01": pos_md01,
            "MD02": pos_md02,
            "MD03": pos_md03,
            "MD04_with_limit": pos_md04_with_limit,
            "MD05": pos_md05,
        },
        "negative_drills": {
            "N1_identity_mismatch": neg1_md01_mismatch,
            "N2_sdram_single_bit": neg2_md02_bit_err,
            "N3_stereo_swap": neg3_md03_swap,
            "N4_noise_limit_missing": neg4_md04_no_limit,
            "N5_frame_jump_and_overflow": neg5_md05_jump,
            "N6_corrupt_raw_wav": neg6_corrupt_file,
        },
        "anti_synthetic_hardware_claim_guard": fraud_check,
    }
    (wdir / "r7a_offline_drill_report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return report


__all__ = [
    "MIXDECK_FW_TELEMETRY_SCHEMA",
    "MIXDECK_PLAN_SCHEMA",
    "MIXDECK_RECORD_SCHEMA",
    "REQUIRED_RECORD_FIELDS",
    "assert_hardware_bench_claim",
    "build_mixdeck_offline_plan",
    "build_test_record",
    "evaluate_md01_identity",
    "evaluate_md02_sdram",
    "evaluate_md03_stereo_channels",
    "evaluate_md04_led_noise",
    "evaluate_md05_continuous_record",
    "generate_synthetic_stereo_wav",
    "run_r7a_offline_drills",
]
