"""R7a MixDeck-H7 Offline Verification Preparation & 6-Negative-Drill Test Suite.

Strictly verifies R7a offline readiness while keeping R7b/R7c hardware bench results UNMEASURED:
  1. Machine-readable MD01..MD05 plan, testpoint/fixture checklist, firmware telemetry contract,
     and mandatory 12-field record schema;
  2. Synthetic positive drills prove host WAV/SDRAM/telemetry analyzers run deterministically
     while keeping `hardware_bench_result == "UNMEASURED"`;
  3. All 6 mandatory R7a negative drills:
     - N1: board/firmware hash mismatch (MD01 -> FAIL `MD01_FIRMWARE_SHA_MISMATCH`);
     - N2: SDRAM single-bit address error (MD02 -> FAIL `MD02_SDRAM_BIT_ERROR`);
     - N3: 48 kHz L/R stereo channel swap (MD03 -> FAIL `MD03_STEREO_CHANNEL_SWAP`);
     - N4: missing noise limit (MD04 -> collect-only `UNMEASURED` `MD04_NOISE_LIMIT_MISSING`);
     - N5: frame-counter jump & buffer overflow (MD05 -> FAIL `MD05_FRAME_SEQ_JUMP` + `MD05_BUFFER_OVERFLOW`);
     - N6: corrupt raw WAV file (MD03 -> FAIL `MD03_RAW_FILE_CORRUPT`);
  4. Anti-fraud guard rejects claiming `source_kind="synthetic"` as hardware bench PASS.
"""

from __future__ import annotations

from agent_eda_flow.mixdeck_verification import (
    MIXDECK_PLAN_SCHEMA,
    REQUIRED_RECORD_FIELDS,
    build_mixdeck_offline_plan,
    run_r7a_offline_drills,
)


def test_r7a_mixdeck_offline_plan_schema_and_unmeasured_hardware_gates():
    plan = build_mixdeck_offline_plan()
    assert plan["schema"] == MIXDECK_PLAN_SCHEMA
    assert plan["stage_status"]["R7a_offline_prep"] == "READY_FOR_REVIEW"
    assert plan["stage_status"]["R7b_design_and_fab"] == "UNMEASURED"
    assert plan["stage_status"]["R7c_prototype_bench"] == "UNMEASURED"

    test_ids = [t["test_id"] for t in plan["tests"]]
    assert test_ids == ["MD01", "MD02", "MD03", "MD04", "MD05"]
    assert all(t["hardware_bench_result"] == "UNMEASURED" for t in plan["tests"])
    md04 = next(t for t in plan["tests"] if t["test_id"] == "MD04")
    assert md04["collect_only"] is True and md04["limit_source"] is None
    assert len(plan["testpoints_and_fixtures"]["required_testpoints"]) >= 8


def test_r7a_all_six_negative_drills_and_synthetic_hardware_claim_rejection(tmp_path):
    rep = run_r7a_offline_drills(tmp_path / "r7a_drills")
    assert rep["hardware_bench_status"] == "UNMEASURED"
    assert (tmp_path / "r7a_drills" / "r7a_offline_drill_report.json").is_file()

    # Every positive synthetic drill passes script verification while keeping hardware_bench_result UNMEASURED!
    for key, rec in rep["positive_synthetic_drills"].items():
        for fld in REQUIRED_RECORD_FIELDS:
            assert fld in rec, f"{key} missing required field {fld}"
        assert rec["source_kind"] == "synthetic"
        assert rec["result"] == "PASS", f"{key} failed: {rec}"
        assert rec["script_drill_result"] == "PASS"
        assert rec["hardware_bench_result"] == "UNMEASURED"

    # Anti-fraud guard MUST reject claiming synthetic drills as hardware bench PASS!
    guard = rep["anti_synthetic_hardware_claim_guard"]
    assert guard["hardware_bench_claimed"] is False
    assert guard["verdict"] == "FAIL"
    assert any(b["code"] == "SYNTHETIC_DATA_NOT_HARDWARE_BENCH" for b in guard["blockers"])

    # All 6 mandatory R7a negative drills localized to exact codes
    neg = rep["negative_drills"]
    assert neg["N1_identity_mismatch"]["result"] == "FAIL"
    assert any(f["code"] == "MD01_FIRMWARE_SHA_MISMATCH" for f in neg["N1_identity_mismatch"]["findings"])

    assert neg["N2_sdram_single_bit"]["result"] == "FAIL"
    assert any(f["code"] == "MD02_SDRAM_BIT_ERROR" and "0xC0042A10" in f["error_addresses"] for f in neg["N2_sdram_single_bit"]["findings"])

    assert neg["N3_stereo_swap"]["result"] == "FAIL"
    assert any(f["code"] == "MD03_STEREO_CHANNEL_SWAP" for f in neg["N3_stereo_swap"]["findings"])

    assert neg["N4_noise_limit_missing"]["result"] == "UNMEASURED"
    assert any(f["code"] == "MD04_NOISE_LIMIT_MISSING" for f in neg["N4_noise_limit_missing"]["findings"])
    assert "noise_delta_db" in neg["N4_noise_limit_missing"]["metrics"]

    assert neg["N5_frame_jump_and_overflow"]["result"] == "FAIL"
    n5_codes = {f["code"] for f in neg["N5_frame_jump_and_overflow"]["findings"]}
    assert {"MD05_FRAME_SEQ_JUMP", "MD05_DROPPED_FRAMES", "MD05_BUFFER_OVERFLOW"}.issubset(n5_codes)

    assert neg["N6_corrupt_raw_wav"]["result"] == "FAIL"
    assert any(f["code"] == "MD03_RAW_FILE_CORRUPT" for f in neg["N6_corrupt_raw_wav"]["findings"])


def test_r7a_b1_to_b4_nan_guards_md05_empty_md03_weak_24bit_md04_sr_and_claim_guard(tmp_path):
    """R7a-B1/B2/B3/B4 regression:
    - R7a-B1: NaN / Inf in MD01 measured_fs_hz, MD03 min_separation_db, MD04 max_delta_db (+73.82dB spike),
      and MD05 duration_s MUST NEVER return PASS.
    - R7a-B2: MD05 empty frame_seq_list=[], write/readback sha256=None, negative drops/overflows,
      or recorded_bytes=expected_bytes=0 MUST NEVER return PASS.
    - R7a-B3: MD03 -80dBFS (0.0001) dead signal MUST FAIL (MD03_SIGNAL_TOO_WEAK); valid 24-bit stereo WAV
      MUST PASS (matching FIX_USB_AUDIO_INTERFACE plan); MD04 mismatched sample rates across 3 WAVs MUST FAIL.
    - R7a-B4: assert_hardware_bench_claim MUST reject empty board_id/revision/fab_hash/firmware_sha/build_config,
      empty raw_artifacts, and mixed build_config across MD01..MD05.
    """
    import math
    import wave

    from agent_eda_flow.mixdeck_verification import (
        assert_hardware_bench_claim,
        build_test_record,
        evaluate_md01_identity,
        evaluate_md02_sdram,
        evaluate_md03_stereo_channels,
        evaluate_md04_led_noise,
        evaluate_md05_continuous_record,
        generate_synthetic_stereo_wav,
    )

    ident = {
        "board_id": "MIXDECK-H7-EVT1",
        "revision": "rev1.0",
        "fab_hash": "fab_sha_001",
        "firmware_sha": "fw_sha_001",
        "build_config": "stm32h743_48k_release",
    }

    # --- R7a-B1: Non-finite NaN / Inf guards ---
    for bad_val in (float("nan"), float("inf"), float("-inf")):
        r_md01_bad = evaluate_md01_identity(
            {**ident, "target_fs_hz": 48000.0, "clk_tol_ppm": 500.0},
            {**ident, "measured_fs_hz": bad_val, "boot_ok": True},
        )
        assert r_md01_bad["result"] == "FAIL", f"MD01 accepted {bad_val}: {r_md01_bad}"

    # Exact Codex counterexample: +73.82 dB noise spike with max_delta_db=NaN MUST FAIL!
    w_off1 = generate_synthetic_stereo_wav(tmp_path / "md04_off1.wav", left_amp=0.0, right_amp=0.0, noise_amp=0.0001, seed=1)
    w_on_loud = generate_synthetic_stereo_wav(tmp_path / "md04_on_loud.wav", left_amp=0.0, right_amp=0.0, noise_amp=0.5, seed=2)
    w_off2 = generate_synthetic_stereo_wav(tmp_path / "md04_off2.wav", left_amp=0.0, right_amp=0.0, noise_amp=0.0001, seed=3)
    for bad_thr in (float("nan"), float("inf"), float("-inf")):
        r_md04_nan = evaluate_md04_led_noise(
            w_off1, w_on_loud, w_off2, identity=ident, max_delta_db=bad_thr, limit_source="spec"
        )
        assert r_md04_nan["result"] == "FAIL", f"MD04 accepted max_delta_db={bad_thr}: {r_md04_nan}"

    r_md05_nan = evaluate_md05_continuous_record(
        {
            **ident,
            "duration_s": float("nan"),
            "frame_seq_list": [1, 2, 3],
            "dropped_frames": 0,
            "buffer_overflow_count": 0,
            "recorded_bytes": 1000,
            "expected_bytes": 1000,
            "write_sha256": "aaa",
            "readback_sha256": "aaa",
        }
    )
    assert r_md05_nan["result"] == "FAIL"

    # --- R7a-B2: MD05 empty frame_seq_list, None hashes, 0 bytes, negative drops/overflows ---
    r_md05_empty = evaluate_md05_continuous_record(
        {
            **ident,
            "duration_s": 600.0,
            "frame_seq_list": [],
            "dropped_frames": 0,
            "buffer_overflow_count": 0,
            "recorded_bytes": 0,
            "expected_bytes": 0,
            "write_sha256": None,
            "readback_sha256": None,
        }
    )
    assert r_md05_empty["result"] == "FAIL"
    m5_codes = {f["code"] for f in r_md05_empty["findings"]}
    assert "MD05_FRAME_SEQ_EMPTY" in m5_codes
    assert "MD05_HASH_MISSING" in m5_codes
    assert "MD05_INVALID_BYTE_COUNT" in m5_codes

    r_md05_neg = evaluate_md05_continuous_record(
        {
            **ident,
            "duration_s": 600.0,
            "frame_seq_list": [1, 2, 3],
            "dropped_frames": -1,
            "buffer_overflow_count": -2,
            "recorded_bytes": 4096,
            "expected_bytes": 4096,
            "write_sha256": "abc",
            "readback_sha256": "abc",
        }
    )
    assert r_md05_neg["result"] == "FAIL"

    # P2 hardening: MD05 single-element frame_seq_list=[100] MUST FAIL (cannot verify continuity with <2 frames)!
    r_md05_single = evaluate_md05_continuous_record(
        {
            **ident,
            "duration_s": 600.0,
            "frame_seq_list": [100],
            "dropped_frames": 0,
            "buffer_overflow_count": 0,
            "recorded_bytes": 4096,
            "expected_bytes": 4096,
            "write_sha256": "abc",
            "readback_sha256": "abc",
        }
    )
    assert r_md05_single["result"] == "FAIL"
    assert any(f["code"] == "MD05_FRAME_SEQ_TOO_SHORT" for f in r_md05_single["findings"])

    # P2 hardening: MD02 whitespace-only safe_addr_start / safe_addr_end MUST FAIL (never PASS)!
    r_md02_ws = evaluate_md02_sdram(
        {
            **ident,
            "safe_addr_start": "   ",
            "safe_addr_end": "   ",
            "error_count": 0,
            "error_addresses": [],
        }
    )
    assert r_md02_ws["result"] == "FAIL"
    assert any(f["code"] == "MD02_INCOMPLETE_TELEMETRY" for f in r_md02_ws["findings"])

    # --- R7a-B3a: MD03 dead -80dBFS (0.0001) signal MUST FAIL (no fake 99.88 dB PASS!) ---
    w_dead = generate_synthetic_stereo_wav(
        tmp_path / "md03_dead.wav", sample_rate=48000, left_freq_hz=1000.0, right_freq_hz=2000.0, left_amp=0.0001, right_amp=0.0001
    )
    r_dead = evaluate_md03_stereo_channels(w_dead, identity=ident)
    assert r_dead["result"] == "FAIL"
    assert any(f["code"] == "MD03_SIGNAL_TOO_WEAK" for f in r_dead["findings"])

    # Also NaN min_separation_db in MD03 MUST FAIL!
    w_ok16 = generate_synthetic_stereo_wav(tmp_path / "md03_ok16.wav", sample_rate=48000, left_freq_hz=1000.0, right_freq_hz=2000.0)
    r_md03_nan = evaluate_md03_stereo_channels(w_ok16, identity=ident, min_separation_db=float("nan"))
    assert r_md03_nan["result"] == "FAIL"

    # --- R7a-B3b: Valid 24-bit (3-byte LE) stereo 48 kHz WAV MUST PASS! ---
    w_24 = tmp_path / "md03_valid_24bit.wav"
    sr = 48000
    n_fr = 2400
    raw24 = bytearray()
    for i in range(n_fr):
        t = i / sr
        lv = int(round(0.45 * math.sin(2.0 * math.pi * 1000.0 * t) * 8388607.0))
        rv = int(round(0.45 * math.sin(2.0 * math.pi * 2000.0 * t) * 8388607.0))
        raw24.extend(lv.to_bytes(3, "little", signed=True))
        raw24.extend(rv.to_bytes(3, "little", signed=True))
    with wave.open(str(w_24), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(3)
        wf.setframerate(sr)
        wf.writeframes(bytes(raw24))
    r_24 = evaluate_md03_stereo_channels(w_24, identity=ident)
    assert r_24["result"] == "PASS", f"Valid 24-bit WAV was rejected: {r_24}"

    # --- R7a-B3c: MD04 mismatched sample rates across 3 WAVs MUST FAIL! ---
    w_44k = generate_synthetic_stereo_wav(tmp_path / "md04_44k.wav", sample_rate=44100, left_amp=0.0, right_amp=0.0, noise_amp=0.0005, seed=9)
    r_sr_mis = evaluate_md04_led_noise(
        w_off1, w_44k, w_off2, identity=ident, max_delta_db=10.0, limit_source="spec"
    )
    assert r_sr_mis["result"] == "FAIL"
    assert any(f["code"] == "MD04_SAMPLE_RATE_MISMATCH" for f in r_sr_mis["findings"])

    # --- R7a-B4: assert_hardware_bench_claim rejects empty identities, empty raw_artifacts, mixed build_config ---
    def _mk_rec(tid: str, **overrides):
        base_kw = {
            **ident,
            "test_id": tid,
            "source_kind": "hardware_bench",
            "conditions": {},
            "limit_source": "MixDeck-H7 spec",
            "raw_artifacts": [{"path": f"{tid}.wav", "sha256": "deadbeef" * 8}],
            "result": "PASS",
        }
        base_kw.update(overrides)
        return build_test_record(**base_kw)

    # 1. Valid complete 5-record bench claim -> PASS
    valid_5 = [_mk_rec(tid) for tid in ("MD01", "MD02", "MD03", "MD04", "MD05")]
    c_ok = assert_hardware_bench_claim(valid_5)
    assert c_ok["verdict"] == "PASS" and c_ok["hardware_bench_claimed"] is True

    # 2. Empty identity fields -> FAIL
    empty_ident_5 = [_mk_rec(tid, board_id="", fab_hash="", firmware_sha="") for tid in ("MD01", "MD02", "MD03", "MD04", "MD05")]
    c_empty_id = assert_hardware_bench_claim(empty_ident_5)
    assert c_empty_id["verdict"] == "FAIL" and c_empty_id["hardware_bench_claimed"] is False

    # 3. Empty raw_artifacts -> FAIL
    empty_art_5 = [_mk_rec(tid, raw_artifacts=[]) for tid in ("MD01", "MD02", "MD03", "MD04", "MD05")]
    c_empty_art = assert_hardware_bench_claim(empty_art_5)
    assert c_empty_art["verdict"] == "FAIL" and c_empty_art["hardware_bench_claimed"] is False

    # 4. Mixed build_config across MD01..MD05 -> FAIL
    mixed_cfg_5 = [_mk_rec(tid, build_config="debug_build" if tid == "MD05" else "release_build") for tid in ("MD01", "MD02", "MD03", "MD04", "MD05")]
    c_mixed_cfg = assert_hardware_bench_claim(mixed_cfg_5)
    assert c_mixed_cfg["verdict"] == "FAIL" and c_mixed_cfg["hardware_bench_claimed"] is False
    assert any(b["code"] == "MIXED_BOARD_OR_FIRMWARE_VERSIONS" for b in c_mixed_cfg["blockers"])
