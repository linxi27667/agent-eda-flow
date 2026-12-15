"""Controlled SPICE Simulation Verification, Measurement Parsing & Tolerance Analysis (W4).

Separates three independent verification states:
  1. `generation` (`SPICE_DECK`): topology/unit/model-coverage integrity of the extracted slice;
  2. `execution` (`SPICE_EXECUTION`): isolated headless `ngspice` execution, version & convergence;
  3. `performance` (`SPICE_MEASUREMENTS` + declared assertions): finite machine-readable `.dat`
     measurements verified against explicit spec limits with `limit_source`.
"""

from __future__ import annotations

import itertools
import json
import math
import os
import random
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from .evidence import digest, sha
from .verdict import check, decide

SPEC_SCHEMA = "agent-eda-flow/spice-spec/v1"
_ORIG_WHICH = shutil.which

CONVERGENCE_ERROR_RE = re.compile(
    r"(doAnalyses:.*failed|timestep too small|singular matrix|no convergence|"
    r"simulation interrupted|run simulation\(s\) aborted|fatal error|"
    r"can't open|could not find|gmin stepping failed|source stepping failed)",
    re.IGNORECASE,
)
NGSPICE_VERSION_RE = re.compile(r"ngspice[- ]+(\d+(?:\.\d+)*)", re.IGNORECASE)
FORBIDDEN_DECK_RE = re.compile(
    r"^\s*(\.(?:include|inc|lib|control|cs|csparam)\b|shell\b|system\b)|`",
    re.IGNORECASE,
)


def find_ngspice(explicit_bin: str | Path | None = None) -> str | None:
    """Locate an `ngspice` executable without breaking unit-test `shutil.which` monkeypatches."""
    from . import spice_gen

    if explicit_bin is not None:
        raw = str(explicit_bin).strip()
        if not raw:
            return None
        p = Path(raw)
        if p.is_file():
            return str(p.resolve())
        return spice_gen.shutil.which(raw)

    env_bin = os.environ.get("AGENT_EDA_NGSPICE", "").strip()
    if env_bin:
        p = Path(env_bin)
        if p.is_file():
            return str(p.resolve())
        found = spice_gen.shutil.which(env_bin)
        if found:
            return found

    found = spice_gen.shutil.which("ngspice")
    if found:
        return found
    found = spice_gen.shutil.which("ngspice_con")
    if found:
        return found

    # Only probe local portable Windows install paths when `shutil.which` is NOT monkeypatched.
    if spice_gen.shutil.which is _ORIG_WHICH and os.name == "nt":
        candidates = [
            Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "ngspice" / "bin" / "ngspice_con.exe",
            Path(r"C:\Spice64\bin\ngspice_con.exe"),
        ]
        for cand in candidates:
            if cand.is_file():
                return str(cand.resolve())
    return None


def detect_ngspice_version(ngspice_bin: str) -> str | None:
    """Query `ngspice -v` and extract version string, e.g. `ngspice-45.2`."""
    from . import spice_gen

    try:
        proc = spice_gen.subprocess.run(
            [ngspice_bin, "-v"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, spice_gen.subprocess.TimeoutExpired):
        return None
    text = f"{proc.stdout}\n{proc.stderr}"
    m = NGSPICE_VERSION_RE.search(text)
    return f"ngspice-{m.group(1)}" if m else None


def check_deck_safety(deck_text: str) -> list[str]:
    """Reject untrusted `.include` / `.lib` / `.control` / shell-escape directives."""
    violations: list[str] = []
    for lineno, line in enumerate(deck_text.splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("*"):
            continue
        if FORBIDDEN_DECK_RE.search(stripped):
            violations.append(f"Line {lineno}: forbidden directive '{stripped[:80]}'")
    return violations


def build_controlled_batch_deck(
    base_deck_text: str,
    *,
    focus_node: str,
    stim_node: str | None,
    dc_path: Path,
    ac_path: Path,
    run_token: str,
    f_start_hz: float = 0.1,
    f_stop_hz: float = 100_000.0,
    points_per_dec: int = 50,
) -> str:
    """Wrap a validated circuit deck with an isolated `.control` measurement block."""
    violations = check_deck_safety(base_deck_text)
    if violations:
        raise ValueError("Unsafe SPICE deck: " + "; ".join(violations))

    cleaned: list[str] = []
    for line in base_deck_text.splitlines():
        low = line.strip().lower()
        if low in {".op", ".end"} or low.startswith(".ac "):
            continue
        cleaned.append(line)

    fnode = focus_node.lower()
    snode = stim_node.lower() if stim_node else None
    dc_vecs = f"v({fnode})" + (f" v({snode})" if snode and snode != fnode else "")
    ac_vecs = f"vdb({fnode}) vm({fnode}) vp({fnode})" + (f" vm({snode})" if snode and snode != fnode else "")
    # Use bare relative filenames inside ngspice's working directory so spaces or non-ASCII
    # characters in Windows user/temp paths never break ngspice's `wrdata` parser or fopen().
    dc_target = dc_path.name if dc_path.parent == ac_path.parent else dc_path.resolve().as_posix()
    ac_target = ac_path.name if dc_path.parent == ac_path.parent else ac_path.resolve().as_posix()

    control_lines = [
        "",
        "* --- Controlled W4 Batch Measurement Block ---",
        ".control",
        "set noaskquit",
        "set wr_singlescale",
        "set wr_vecnames",
        f"echo AEF_RUN_TOKEN={run_token}",
        "op",
        f"wrdata {dc_target} {dc_vecs}",
        f"ac dec {int(points_per_dec)} {f_start_hz:g} {f_stop_hz:g}",
        f"wrdata {ac_target} {ac_vecs}",
        "quit 0",
        ".endc",
        ".end",
        "",
    ]
    return "\n".join(cleaned + control_lines)


def parse_wrdata(path: Path) -> tuple[list[str], list[list[float]]]:
    """Parse an `ngspice` `wrdata` file with `wr_vecnames` and `wr_singlescale`."""
    if not path.is_file():
        raise FileNotFoundError(f"Missing simulation output file: {path}")
    raw = path.read_text(encoding="utf-8", errors="replace")
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if len(lines) < 2:
        raise ValueError(f"Empty or header-only wrdata file: {path.name}")

    headers = [h.strip().lower() for h in lines[0].split()]
    if not headers:
        raise ValueError(f"Missing wrdata column headers: {path.name}")

    rows: list[list[float]] = []
    for idx, ln in enumerate(lines[1:], start=2):
        parts = ln.split()
        if len(parts) != len(headers):
            raise ValueError(
                f"Malformed wrdata row {idx} in {path.name}: expected {len(headers)} cols, got {len(parts)}"
            )
        vals: list[float] = []
        for tok in parts:
            v = float(tok)
            if not math.isfinite(v):
                raise ValueError(f"Non-finite value '{tok}' at row {idx} in {path.name}")
            vals.append(v)
        rows.append(vals)
    return headers, rows


def interpolate_gain_db(freqs: list[float], gains_db: list[float], target_hz: float) -> float | None:
    """Log-frequency linear interpolation of gain in dB; returns None if out of swept band."""
    if not freqs or target_hz < freqs[0] or target_hz > freqs[-1] or target_hz <= 0:
        return None
    for i, f in enumerate(freqs):
        if math.isclose(f, target_hz, rel_tol=1e-12):
            return gains_db[i]
        if i + 1 < len(freqs) and freqs[i] <= target_hz <= freqs[i + 1]:
            lf0, lf1 = math.log10(freqs[i]), math.log10(freqs[i + 1])
            lt = math.log10(target_hz)
            t = (lt - lf0) / (lf1 - lf0)
            return gains_db[i] + t * (gains_db[i + 1] - gains_db[i])
    return None


def _interpolate_crossing_hz(
    freqs: list[float],
    gains_db: list[float],
    target_db: float,
    *,
    direction: str,
    start_idx: int = 0,
    end_idx: int | None = None,
) -> tuple[float | None, int | None]:
    """Find first crossing of `target_db` using log-frequency interpolation."""
    stop = len(freqs) - 1 if end_idx is None else min(end_idx, len(freqs) - 1)
    for i in range(max(0, start_idx), stop):
        g0, g1 = gains_db[i], gains_db[i + 1]
        if direction == "falling":
            crossed = g0 >= target_db >= g1 and g0 > g1
        else:
            crossed = g0 <= target_db <= g1 and g1 > g0
        if crossed:
            t = (target_db - g0) / (g1 - g0)
            lf = math.log10(freqs[i]) + t * (math.log10(freqs[i + 1]) - math.log10(freqs[i]))
            return 10.0**lf, i
    return None, None


def extract_measurements(
    dc_path: Path,
    ac_path: Path,
    *,
    focus_node: str,
    stim_node: str | None = None,
) -> dict[str, Any]:
    """Parse DC and AC `wrdata` files into finite, normalized engineering measurements."""
    fnode = focus_node.lower()
    snode = stim_node.lower() if stim_node else None

    dc_headers, dc_rows = parse_wrdata(dc_path)
    dc_col_name = f"v({fnode})"
    if dc_col_name not in dc_headers:
        raise ValueError(f"Column '{dc_col_name}' not found in {dc_path.name} (got {dc_headers})")
    dc_v = dc_rows[0][dc_headers.index(dc_col_name)]

    stim_dc_v: float | None = None
    if snode and f"v({snode})" in dc_headers:
        stim_dc_v = dc_rows[0][dc_headers.index(f"v({snode})")]

    ac_headers, ac_rows = parse_wrdata(ac_path)
    if len(ac_rows) < 3:
        raise ValueError("AC sweep has fewer than 3 frequency points.")
    freq_col = next((i for i, h in enumerate(ac_headers) if "freq" in h), 0)
    vm_col_name = f"vm({fnode})"
    vdb_col_name = f"vdb({fnode})"
    vp_col_name = f"vp({fnode})"
    if vm_col_name not in ac_headers:
        raise ValueError(f"Column '{vm_col_name}' not found in {ac_path.name} (got {ac_headers})")

    vm_idx = ac_headers.index(vm_col_name)
    vdb_idx = ac_headers.index(vdb_col_name) if vdb_col_name in ac_headers else None
    vp_idx = ac_headers.index(vp_col_name) if vp_col_name in ac_headers else None
    stim_vm_idx = ac_headers.index(f"vm({snode})") if (snode and f"vm({snode})" in ac_headers) else None

    freqs: list[float] = []
    gains_lin: list[float] = []
    gains_db: list[float] = []
    phases_deg: list[float] = []

    for row in ac_rows:
        f = row[freq_col]
        if f <= 0 or (freqs and f <= freqs[-1]):
            raise ValueError("AC frequency axis is not strictly increasing positive.")
        vm = row[vm_idx]
        if stim_vm_idx is not None:
            svm = row[stim_vm_idx]
            if svm <= 0:
                raise ValueError("Zero or negative stimulus AC magnitude.")
            h_lin = vm / svm
        else:
            h_lin = vm
        if h_lin < 0:
            raise ValueError("Negative AC transfer magnitude.")
        if h_lin == 0.0:
            h_db = -300.0
        else:
            h_db = 20.0 * math.log10(h_lin) if stim_vm_idx is not None or vdb_idx is None else row[vdb_idx]
        if not math.isfinite(h_db):
            raise ValueError("Non-finite gain in dB.")
        freqs.append(f)
        gains_lin.append(h_lin)
        gains_db.append(h_db)
        if vp_idx is not None:
            phases_deg.append(math.degrees(row[vp_idx]))

    low_gain_lin = gains_lin[0]
    low_gain_db = gains_db[0]
    high_gain_lin = gains_lin[-1]
    high_gain_db = gains_db[-1]
    low_flat_span_db = max(gains_db[:3]) - min(gains_db[:3])

    peak_idx = max(range(len(gains_db)), key=lambda i: gains_db[i])
    peak_gain_db = gains_db[peak_idx]
    peak_gain_lin = gains_lin[peak_idx]
    peak_freq_hz = freqs[peak_idx]

    # Exact half-power point (-20*log10(sqrt(2)) = -3.0103 dB) matches analytical 1/(2*pi*R*C).
    half_power_drop_db = 20.0 * math.log10(math.sqrt(2.0))

    # Determine whether response has a low-frequency passband plateau or is bandpass/highpass.
    dead_ac = peak_gain_lin <= 0.0
    is_lowpass_plateau = (not dead_ac) and (peak_gain_db - low_gain_db) <= 0.5 and low_flat_span_db <= 0.5
    ref_idx = 0 if is_lowpass_plateau else peak_idx
    ref_db = low_gain_db if is_lowpass_plateau else peak_gain_db

    f_3db_hz: float | None = None
    lp_cross_idx: int | None = None
    f_3db_exact_db_hz: float | None = None
    if not dead_ac:
        f_3db_hz, lp_cross_idx = _interpolate_crossing_hz(
            freqs, gains_db, ref_db - half_power_drop_db, direction="falling", start_idx=ref_idx
        )
        f_3db_exact_db_hz, _ = _interpolate_crossing_hz(
            freqs, gains_db, ref_db - 3.0, direction="falling", start_idx=ref_idx
        )

    f_hp_3db_hz: float | None = None
    if (not dead_ac) and peak_idx > 0 and (peak_gain_db - low_gain_db) > half_power_drop_db:
        f_hp_3db_hz, _ = _interpolate_crossing_hz(
            freqs, gains_db, peak_gain_db - half_power_drop_db, direction="rising", start_idx=0, end_idx=peak_idx
        )

    phase_at_f3db_deg: float | None = None
    if f_3db_hz is not None and lp_cross_idx is not None and phases_deg:
        lf0, lf1 = math.log10(freqs[lp_cross_idx]), math.log10(freqs[lp_cross_idx + 1])
        t = (math.log10(f_3db_hz) - lf0) / (lf1 - lf0)
        phase_at_f3db_deg = phases_deg[lp_cross_idx] + t * (phases_deg[lp_cross_idx + 1] - phases_deg[lp_cross_idx])

    bandwidth_hz: float | None = None
    if f_hp_3db_hz is not None and f_3db_hz is not None and f_3db_hz > f_hp_3db_hz:
        bandwidth_hz = f_3db_hz - f_hp_3db_hz

    return {
        "focus_node": focus_node,
        "stim_node": stim_node,
        "dc_v": round(dc_v, 9),
        "stim_dc_v": round(stim_dc_v, 9) if stim_dc_v is not None else None,
        "low_freq_gain_v_per_v": round(low_gain_lin, 9),
        "low_freq_gain_db": round(low_gain_db, 6),
        "low_freq_flat_span_db": round(low_flat_span_db, 6),
        "low_freq_plateau_valid": bool(is_lowpass_plateau),
        "high_freq_gain_v_per_v": round(high_gain_lin, 9),
        "high_freq_gain_db": round(high_gain_db, 6),
        "peak_gain_v_per_v": round(peak_gain_lin, 9),
        "peak_gain_db": round(peak_gain_db, 6),
        "peak_freq_hz": round(peak_freq_hz, 6),
        "passband_gain_db": round(ref_db, 6),
        "f_3db_hz": round(f_3db_hz, 6) if f_3db_hz is not None else None,
        "f_3db_exact_3db_hz": round(f_3db_exact_db_hz, 6) if f_3db_exact_db_hz is not None else None,
        "f_hp_3db_hz": round(f_hp_3db_hz, 6) if f_hp_3db_hz is not None else None,
        "bandwidth_hz": round(bandwidth_hz, 6) if bandwidth_hz is not None else None,
        "phase_at_f3db_deg": round(phase_at_f3db_deg, 4) if phase_at_f3db_deg is not None else None,
        "sweep_range_hz": [freqs[0], freqs[-1]],
        "points_count": len(freqs),
        "_freqs": freqs,
        "_gains_db": gains_db,
    }


def _public_measurements(meas: dict[str, Any] | None) -> dict[str, Any] | None:
    if meas is None:
        return None
    return {k: v for k, v in meas.items() if not k.startswith("_")}


def run_controlled_ngspice(
    base_deck_text: str,
    *,
    focus_node: str,
    stim_node: str | None = None,
    ngspice_bin: str | Path | None = None,
    f_start_hz: float = 0.1,
    f_stop_hz: float = 100_000.0,
    points_per_dec: int = 50,
    timeout_s: float = 30.0,
    artifact_dir: Path | None = None,
    expected_token_override: str | None = None,
) -> dict[str, Any]:
    """Execute `ngspice -b` inside an isolated directory with strict freshness token validation."""
    from . import spice_gen

    resolved_bin = find_ngspice(ngspice_bin)
    sim_info: dict[str, Any] = {
        "available": bool(resolved_bin),
        "binary": resolved_bin,
        "version": None,
        "executed": False,
        "converged": False,
        "fresh_output": False,
        "run_token": None,
    }
    if not resolved_bin:
        sim_info["reason"] = "NGSPICE_NOT_FOUND"
        return {"ngspice": sim_info, "execution_ok": None, "measurements": None, "stale_output": False}

    run_token = uuid4().hex[:16]
    sim_info["run_token"] = run_token
    expected_token = expected_token_override or run_token
    sim_info["version"] = detect_ngspice_version(resolved_bin)

    temp_ctx = None
    if artifact_dir is not None:
        work_dir = Path(artifact_dir).resolve()
        work_dir.mkdir(parents=True, exist_ok=True)
    else:
        temp_ctx = tempfile.TemporaryDirectory(prefix="aef-spice-")
        work_dir = Path(temp_ctx.name)

    try:
        cir_path = work_dir / f"batch_{run_token}.cir"
        dc_path = work_dir / f"dc_{run_token}.dat"
        ac_path = work_dir / f"ac_{run_token}.dat"
        batch_deck = build_controlled_batch_deck(
            base_deck_text,
            focus_node=focus_node,
            stim_node=stim_node,
            dc_path=dc_path,
            ac_path=ac_path,
            run_token=run_token,
            f_start_hz=f_start_hz,
            f_stop_hz=f_stop_hz,
            points_per_dec=points_per_dec,
        )
        cir_path.write_text(batch_deck, encoding="utf-8")
        started_ns = time.time_ns()

        try:
            proc = spice_gen.subprocess.run(
                [resolved_bin, "-b", cir_path.name],
                cwd=str(work_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                check=False,
            )
        except (spice_gen.subprocess.TimeoutExpired, OSError) as exc:
            sim_info["reason"] = type(exc).__name__
            return {"ngspice": sim_info, "execution_ok": None, "measurements": None, "stale_output": False}

        combined_log = f"{proc.stdout}\n{proc.stderr}"
        conv_match = CONVERGENCE_ERROR_RE.search(combined_log)
        converged = proc.returncode == 0 and conv_match is None
        sim_info.update(
            executed=True,
            returncode=proc.returncode,
            converged=converged,
            stdout_tail="\n".join(proc.stdout.splitlines()[-25:]),
            stderr_tail="\n".join(proc.stderr.splitlines()[-15:]),
            batch_deck_sha256=sha(batch_deck.encode("utf-8")),
        )
        if not converged:
            sim_info["reason"] = f"SOLVER_CONVERGENCE_ERROR:{conv_match.group(0)}" if conv_match else f"EXIT_{proc.returncode}"
            return {"ngspice": sim_info, "execution_ok": False, "measurements": None, "stale_output": False}

        # Process exited 0 with no convergence failure -> execution passed.
        token_found = f"AEF_RUN_TOKEN={expected_token}" in proc.stdout
        has_files = dc_path.is_file() and ac_path.is_file()

        if not has_files:
            sim_info["reason"] = "NO_MEASUREMENT_DATA"
            return {"ngspice": sim_info, "execution_ok": True, "measurements": None, "stale_output": False}

        # Freshness / anti-stale verification: both token and file mtime must belong to this run.
        slack_ns = 200_000_000  # 200ms tolerance for Windows coarse mtime resolution
        dc_fresh = dc_path.stat().st_mtime_ns >= started_ns - slack_ns
        ac_fresh = ac_path.stat().st_mtime_ns >= started_ns - slack_ns
        if not token_found or not dc_fresh or not ac_fresh:
            sim_info["reason"] = "SPICE_STALE_OUTPUT"
            return {"ngspice": sim_info, "execution_ok": True, "measurements": None, "stale_output": True}

        try:
            measurements = extract_measurements(dc_path, ac_path, focus_node=focus_node, stim_node=stim_node)
        except (ValueError, FileNotFoundError) as exc:
            sim_info["reason"] = f"MEASUREMENT_PARSE_ERROR:{exc}"
            return {"ngspice": sim_info, "execution_ok": True, "measurements": None, "stale_output": False}

        sim_info.update(
            fresh_output=True,
            dc_dat_sha256=sha(dc_path.read_bytes()),
            ac_dat_sha256=sha(ac_path.read_bytes()),
        )
        if artifact_dir is not None:
            sim_info["artifact_files"] = {
                "batch_cir": str(cir_path),
                "dc_dat": str(dc_path),
                "ac_dat": str(ac_path),
            }
        return {"ngspice": sim_info, "execution_ok": True, "measurements": measurements, "stale_output": False}
    finally:
        if temp_ctx is not None:
            temp_ctx.cleanup()


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant '{token}' is not allowed in SPICE spec.")


def _require_finite_number(
    val: Any,
    field: str,
    *,
    min_val: float | None = None,
    strictly_positive: bool = False,
) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{field} must be a finite number (got {type(val).__name__}: {val!r})")
    num = float(val)
    if not math.isfinite(num):
        raise ValueError(f"{field} must be finite (got {val!r})")
    if strictly_positive and num <= 0.0:
        raise ValueError(f"{field} must be > 0 (got {num})")
    if min_val is not None and num < min_val:
        raise ValueError(f"{field} must be >= {min_val} (got {num})")
    return num


def _require_positive_int(val: Any, field: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val < 1:
        raise ValueError(f"{field} must be a positive integer (got {val!r})")
    return int(val)


def validate_spice_spec(spec: dict[str, Any]) -> dict[str, Any]:
    """Validate SPICE verification spec schema, numeric finiteness, bounds, and assertions."""
    if not isinstance(spec, dict):
        raise ValueError("SPICE verification spec must be a JSON object.")
    if spec.get("schema") != SPEC_SCHEMA:
        raise ValueError(f"Unsupported SPICE verification spec schema (expected '{SPEC_SCHEMA}').")

    if spec.get("hops") is not None:
        _require_positive_int(spec["hops"], "hops")

    sweep_cfg = spec.get("sweep")
    if sweep_cfg is not None:
        if not isinstance(sweep_cfg, dict):
            raise ValueError("SPICE spec 'sweep' must be an object.")
        f_start = (
            _require_finite_number(sweep_cfg["f_start_hz"], "sweep.f_start_hz", strictly_positive=True)
            if sweep_cfg.get("f_start_hz") is not None
            else None
        )
        f_stop = (
            _require_finite_number(sweep_cfg["f_stop_hz"], "sweep.f_stop_hz", strictly_positive=True)
            if sweep_cfg.get("f_stop_hz") is not None
            else None
        )
        if f_start is not None and f_stop is not None and f_stop <= f_start:
            raise ValueError(f"sweep.f_stop_hz ({f_stop}) must be > sweep.f_start_hz ({f_start}).")
        if sweep_cfg.get("points_per_dec") is not None:
            _require_positive_int(sweep_cfg["points_per_dec"], "sweep.points_per_dec")

    load_cfg = spec.get("load")
    if load_cfg is not None:
        if not isinstance(load_cfg, dict):
            raise ValueError("SPICE spec 'load' must be an object.")
        if load_cfg.get("r_ohm") is not None:
            _require_finite_number(load_cfg["r_ohm"], "load.r_ohm", strictly_positive=True)
        if load_cfg.get("c_pf") is not None:
            _require_finite_number(load_cfg["c_pf"], "load.c_pf", min_val=0.0)

    tolerances = spec.get("tolerances")
    if tolerances is not None:
        if not isinstance(tolerances, dict):
            raise ValueError("SPICE spec 'tolerances' must be an object.")
        for des, tol in tolerances.items():
            tval = _require_finite_number(tol, f"tolerances.{des}", strictly_positive=True)
            if tval >= 1.0:
                raise ValueError(f"tolerances.{des} must be < 1.0 (got {tval})")

    mc_cfg = spec.get("monte_carlo")
    if mc_cfg is not None:
        if not isinstance(mc_cfg, dict):
            raise ValueError("SPICE spec 'monte_carlo' must be an object.")
        if mc_cfg.get("seed") is not None and (isinstance(mc_cfg["seed"], bool) or not isinstance(mc_cfg["seed"], int)):
            raise ValueError(f"monte_carlo.seed must be an integer (got {mc_cfg['seed']!r})")
        if mc_cfg.get("samples") is not None:
            _require_positive_int(mc_cfg["samples"], "monte_carlo.samples")
        if mc_cfg.get("sigma_divisor") is not None:
            _require_finite_number(mc_cfg["sigma_divisor"], "monte_carlo.sigma_divisor", strictly_positive=True)

    assertions = spec.get("assertions")
    if not isinstance(assertions, list) or not assertions:
        raise ValueError("SPICE verification spec must contain a non-empty 'assertions' list.")

    seen_ids: set[str] = set()
    for idx, item in enumerate(assertions):
        if not isinstance(item, dict):
            raise ValueError(f"assertions[{idx}] must be an object.")
        aid = str(item.get("id") or f"ASSERT_{idx + 1}").strip()
        if not aid:
            raise ValueError(f"assertions[{idx}] has empty id.")
        if aid in seen_ids:
            raise ValueError(f"Duplicate assertion id '{aid}'.")
        seen_ids.add(aid)

        metric = item.get("metric")
        if not isinstance(metric, str) or not metric.strip():
            raise ValueError(f"assertions[{aid}].metric must be a non-empty string.")
        metric_s = metric.strip()

        min_v = _require_finite_number(item["min"], f"assertions[{aid}].min") if item.get("min") is not None else None
        max_v = _require_finite_number(item["max"], f"assertions[{aid}].max") if item.get("max") is not None else None
        if min_v is not None and max_v is not None and min_v > max_v:
            raise ValueError(f"assertions[{aid}] has min ({min_v}) > max ({max_v}).")

        target_v = (
            _require_finite_number(item["target"], f"assertions[{aid}].target")
            if item.get("target") is not None
            else None
        )
        rel_tol_v = (
            _require_finite_number(item["rel_tol"], f"assertions[{aid}].rel_tol", min_val=0.0)
            if item.get("rel_tol") is not None
            else None
        )
        abs_tol_v = (
            _require_finite_number(item["abs_tol"], f"assertions[{aid}].abs_tol", min_val=0.0)
            if item.get("abs_tol") is not None
            else None
        )
        if (rel_tol_v is not None or abs_tol_v is not None) and target_v is None:
            raise ValueError(f"assertions[{aid}] declares rel_tol/abs_tol without 'target'.")

        if metric_s in {"gain_db_at_hz", "attenuation_at_hz"}:
            if item.get("freq_hz") is None:
                raise ValueError(f"assertions[{aid}] metric '{metric_s}' requires positive finite 'freq_hz'.")
            _require_finite_number(item["freq_hz"], f"assertions[{aid}].freq_hz", strictly_positive=True)
        elif item.get("freq_hz") is not None:
            _require_finite_number(item["freq_hz"], f"assertions[{aid}].freq_hz", strictly_positive=True)

    return spec


def _load_spec(spec: dict[str, Any] | Path | str | None) -> dict[str, Any] | None:
    if spec is None:
        return None
    if isinstance(spec, (Path, str)):
        loaded = json.loads(
            Path(spec).read_text(encoding="utf-8-sig"),
            parse_constant=_reject_json_constant,
        )
        if not isinstance(loaded, dict):
            raise ValueError("verify_spec JSON root must be an object.")
        return loaded
    if isinstance(spec, dict):
        return spec
    raise ValueError("verify_spec must be a dict or path to JSON.")


def evaluate_assertions(
    measurements: dict[str, Any] | None,
    spec: dict[str, Any],
) -> tuple[list[dict[str, Any]], set[str]]:
    """Evaluate declared numeric assertions against parsed simulation measurements."""
    validate_spice_spec(spec)
    assertions = spec["assertions"]

    default_source = str(spec.get("limit_source") or "").strip()
    rows: list[dict[str, Any]] = []
    req_ids: set[str] = set()

    for idx, item in enumerate(assertions):
        aid = str(item.get("id") or f"ASSERT_{idx + 1}").strip()
        rule_id = f"SPICE_ASSERT_{aid}"
        req_ids.add(rule_id)
        metric = str(item.get("metric") or "").strip()
        limit_source = str(item.get("limit_source") or default_source).strip()

        min_v = float(item["min"]) if item.get("min") is not None else None
        max_v = float(item["max"]) if item.get("max") is not None else None
        target_v = float(item["target"]) if item.get("target") is not None else None
        rel_tol_v = float(item["rel_tol"]) if item.get("rel_tol") is not None else None
        abs_tol_v = float(item["abs_tol"]) if item.get("abs_tol") is not None else None
        freq_v = float(item["freq_hz"]) if item.get("freq_hz") is not None else None

        detail: dict[str, Any] = {
            "metric": metric,
            "limit_source": limit_source or None,
        }
        for k, v in (
            ("min", min_v),
            ("max", max_v),
            ("target", target_v),
            ("rel_tol", rel_tol_v),
            ("abs_tol", abs_tol_v),
            ("freq_hz", freq_v),
        ):
            if v is not None:
                detail[k] = v

        if not limit_source:
            rows.append(check(rule_id, None, reason="MISSING_LIMIT_SOURCE", **detail))
            continue

        if measurements is None:
            rows.append(check(rule_id, None, reason="NO_MEASUREMENTS", **detail))
            continue

        measured: float | None = None
        if metric == "gain_db_at_hz":
            assert freq_v is not None
            measured = interpolate_gain_db(measurements.get("_freqs") or [], measurements.get("_gains_db") or [], freq_v)
        elif metric == "attenuation_at_hz":
            assert freq_v is not None
            gdb = interpolate_gain_db(measurements.get("_freqs") or [], measurements.get("_gains_db") or [], freq_v)
            ref = measurements.get("passband_gain_db")
            if gdb is not None and ref is not None:
                measured = ref - gdb
        else:
            raw_val = measurements.get(metric)
            if not isinstance(raw_val, bool) and isinstance(raw_val, (int, float)) and math.isfinite(raw_val):
                measured = float(raw_val)

        if measured is None or not math.isfinite(measured):
            rows.append(check(rule_id, False, measured=None, reason="METRIC_UNAVAILABLE_OR_NO_CROSSING", **detail))
            continue

        detail["measured"] = round(measured, 6)
        failures: list[str] = []

        if min_v is not None and measured < min_v:
            failures.append(f"measured {measured:.6g} < min {min_v:.6g}")
        if max_v is not None and measured > max_v:
            failures.append(f"measured {measured:.6g} > max {max_v:.6g}")
        if target_v is not None:
            abs_err = abs(measured - target_v)
            rel_err = (0.0 if abs_err == 0.0 else float("inf")) if target_v == 0.0 else abs_err / abs(target_v)
            detail["rel_error"] = round(rel_err, 6) if math.isfinite(rel_err) else None
            detail["abs_error"] = round(abs_err, 6)
            if rel_tol_v is not None and rel_err > rel_tol_v:
                failures.append(f"rel_err {rel_err * 100:.3f}% > {rel_tol_v * 100:.3f}%")
            if abs_tol_v is not None and abs_err > abs_tol_v:
                failures.append(f"abs_err {abs_err:.6g} > {abs_tol_v:.6g}")

        has_min_max = min_v is not None or max_v is not None
        has_target_tol = target_v is not None and (rel_tol_v is not None or abs_tol_v is not None)
        if not has_min_max and not has_target_tol:
            reason = (
                "NO_TOLERANCE_DECLARED_FOR_TARGET"
                if target_v is not None
                else "NO_LIMIT_BOUND_DECLARED"
            )
            rows.append(check(rule_id, None, reason=reason, **detail))
        elif failures:
            rows.append(check(rule_id, False, reason="; ".join(failures), **detail))
        else:
            rows.append(check(rule_id, True, **detail))

    return rows, req_ids


def run_tolerance_corners(
    enet: dict[str, Any],
    *,
    focus_net: str,
    stim_net: str | None,
    tolerances: dict[str, float],
    spec: dict[str, Any] | None = None,
    hops: int = 2,
    f_start_hz: float = 0.1,
    f_stop_hz: float = 100_000.0,
    points_per_dec: int = 50,
    load_ohm: float | None = None,
    load_pf: float | None = None,
    ngspice_bin: str | Path | None = None,
    max_corners: int = 64,
) -> dict[str, Any]:
    """Run worst-case corner sweep across `+-tol` bounds of declared passive components."""
    from .spice_gen import generate_spice_deck

    base = generate_spice_deck(
        enet,
        focus_net=focus_net,
        stim_net=stim_net,
        hops=hops,
        ac_start_hz=f_start_hz,
        ac_stop_hz=f_stop_hz,
        ac_points_per_dec=points_per_dec,
        load_ohm=load_ohm,
        load_pf=load_pf,
    )
    if not base["ok"]:
        return {"ok": False, "verdict": "FAIL", "reason": base.get("error", "BASE_DECK_FAILED"), "corners": []}

    nominal: dict[str, float] = {
        row["des"]: float(row["parsed_value"])
        for row in base.get("component_table", [])
        if row.get("parsed_value") is not None
    }
    ordered = sorted(tolerances.items())
    if not ordered:
        return {"ok": False, "verdict": "UNMEASURED", "reason": "EMPTY_TOLERANCES", "corners": []}
    for des, tol in ordered:
        if des not in nominal:
            return {"ok": False, "verdict": "FAIL", "reason": f"UNKNOWN_TOLERANCE_PART:{des}", "corners": []}
        if (
            isinstance(tol, bool)
            or not isinstance(tol, (int, float))
            or not math.isfinite(float(tol))
            or not (0.0 < float(tol) < 1.0)
        ):
            return {"ok": False, "verdict": "FAIL", "reason": f"INVALID_TOLERANCE:{des}={tol}", "corners": []}

    total = 2 ** len(ordered)
    if total > max_corners:
        return {
            "ok": False,
            "verdict": "UNMEASURED",
            "reason": f"CORNER_BUDGET_EXCEEDED:{total}>{max_corners}",
            "corners": [],
        }

    corners_out: list[dict[str, Any]] = []
    non_converged = 0
    unmeasured_corners = 0
    out_of_spec: list[dict[str, Any]] = []
    envelope: dict[str, dict[str, Any]] = {}
    tracked = ("dc_v", "f_3db_hz", "f_hp_3db_hz", "passband_gain_db")

    for signs in itertools.product((-1, 1), repeat=len(ordered)):
        overrides = {des: nominal[des] * (1.0 + s * float(tol)) for (des, tol), s in zip(ordered, signs, strict=True)}
        label = ",".join(f"{des}:{'+' if s > 0 else '-'}{tol * 100:g}%" for (des, tol), s in zip(ordered, signs, strict=True))
        res = run_spice_verification(
            enet,
            focus_net=focus_net,
            stim_net=stim_net,
            hops=hops,
            run_ngspice=True,
            verify_spec=spec,
            ac_start_hz=f_start_hz,
            ac_stop_hz=f_stop_hz,
            ac_points_per_dec=points_per_dec,
            load_ohm=load_ohm,
            load_pf=load_pf,
            value_overrides=overrides,
            ngspice_bin=ngspice_bin,
            run_sweeps=False,
        )
        converged = bool((res.get("ngspice") or {}).get("converged"))
        if not converged:
            non_converged += 1
        meas = res.get("measurements") or {}
        for mkey in tracked:
            val = meas.get(mkey)
            if isinstance(val, (int, float)) and math.isfinite(val):
                cur = envelope.setdefault(mkey, {"min": val, "min_corner": label, "max": val, "max_corner": label})
                if val < cur["min"]:
                    cur["min"], cur["min_corner"] = val, label
                if val > cur["max"]:
                    cur["max"], cur["max_corner"] = val, label
        row = {
            "corner": label,
            "overrides": {k: round(v, 12) for k, v in overrides.items()},
            "converged": converged,
            "verdict": res["verdict"],
            "measurements": {k: meas.get(k) for k in tracked if meas.get(k) is not None},
        }
        corners_out.append(row)
        if spec is not None and res["verdict"] == "FAIL":
            out_of_spec.append(row)
        elif spec is not None and res["verdict"] == "UNMEASURED":
            unmeasured_corners += 1

    if non_converged > 0 or out_of_spec:
        status = "FAIL"
    elif not find_ngspice(ngspice_bin) or unmeasured_corners > 0:
        status = "UNMEASURED"
    else:
        status = "PASS"
    return {
        "ok": status == "PASS",
        "verdict": status,
        "total_corners": total,
        "converged_corners": total - non_converged,
        "unmeasured_corners": unmeasured_corners,
        "non_converged_rate": round(non_converged / total, 6) if total else 0.0,
        "out_of_spec_count": len(out_of_spec),
        "out_of_spec_corners": out_of_spec,
        "envelope": envelope,
        "corners": corners_out,
    }


def run_monte_carlo(
    enet: dict[str, Any],
    *,
    focus_net: str,
    stim_net: str | None,
    tolerances: dict[str, float],
    mc_config: dict[str, Any],
    spec: dict[str, Any] | None = None,
    hops: int = 2,
    f_start_hz: float = 0.1,
    f_stop_hz: float = 100_000.0,
    points_per_dec: int = 50,
    load_ohm: float | None = None,
    load_pf: float | None = None,
    ngspice_bin: str | Path | None = None,
) -> dict[str, Any]:
    """Run seeded Monte Carlo sampling ONLY when statistical distribution is explicitly declared."""
    from .spice_gen import generate_spice_deck

    dist = str(mc_config.get("distribution") or "").strip().lower()
    if dist not in {"uniform", "gaussian"}:
        return {"ok": False, "verdict": "UNMEASURED", "reason": "DISTRIBUTION_NOT_DECLARED", "samples": []}
    raw_seed = mc_config.get("seed")
    raw_samples = mc_config.get("samples")
    if raw_seed is None or raw_samples is None:
        return {"ok": False, "verdict": "UNMEASURED", "reason": "SEED_OR_SAMPLES_MISSING", "samples": []}
    if isinstance(raw_seed, bool) or not isinstance(raw_seed, int):
        return {"ok": False, "verdict": "FAIL", "reason": f"INVALID_MC_SEED:{raw_seed!r}", "samples": []}
    if isinstance(raw_samples, bool) or not isinstance(raw_samples, int) or raw_samples < 1:
        return {"ok": False, "verdict": "FAIL", "reason": f"INVALID_MC_SAMPLES:{raw_samples!r}", "samples": []}

    raw_sigma = mc_config.get("sigma_divisor", 3.0)
    try:
        sigma_div = _require_finite_number(raw_sigma, "monte_carlo.sigma_divisor", strictly_positive=True)
    except ValueError as exc:
        return {"ok": False, "verdict": "FAIL", "reason": f"INVALID_MC_SIGMA:{exc}", "samples": []}

    seed = int(raw_seed)
    n_samples = int(raw_samples)

    base = generate_spice_deck(
        enet,
        focus_net=focus_net,
        stim_net=stim_net,
        hops=hops,
        ac_start_hz=f_start_hz,
        ac_stop_hz=f_stop_hz,
        ac_points_per_dec=points_per_dec,
        load_ohm=load_ohm,
        load_pf=load_pf,
    )
    if not base["ok"]:
        return {"ok": False, "verdict": "FAIL", "reason": base.get("error", "BASE_DECK_FAILED"), "samples": []}

    nominal = {
        row["des"]: float(row["parsed_value"])
        for row in base.get("component_table", [])
        if row.get("parsed_value") is not None
    }
    ordered = sorted(tolerances.items())
    if not ordered:
        return {"ok": False, "verdict": "UNMEASURED", "reason": "EMPTY_TOLERANCES", "samples": []}
    for des, tol in ordered:
        if (
            des not in nominal
            or isinstance(tol, bool)
            or not isinstance(tol, (int, float))
            or not math.isfinite(float(tol))
            or not (0.0 < float(tol) < 1.0)
        ):
            return {"ok": False, "verdict": "FAIL", "reason": f"INVALID_MC_TOLERANCE:{des}", "samples": []}

    rng = random.Random(seed)
    non_converged = 0
    unmeasured_samples = 0
    out_of_spec: list[dict[str, Any]] = []
    tracked = ("dc_v", "f_3db_hz", "f_hp_3db_hz", "passband_gain_db")
    values_by_metric: dict[str, list[float]] = {k: [] for k in tracked}

    for idx in range(n_samples):
        overrides: dict[str, float] = {}
        for des, tol in ordered:
            t = float(tol)
            if dist == "uniform":
                delta = rng.uniform(-t, t)
            else:
                delta = max(-0.95, min(0.95, rng.gauss(0.0, t / sigma_div)))
            overrides[des] = max(1e-15, nominal[des] * (1.0 + delta))
        res = run_spice_verification(
            enet,
            focus_net=focus_net,
            stim_net=stim_net,
            hops=hops,
            run_ngspice=True,
            verify_spec=spec,
            ac_start_hz=f_start_hz,
            ac_stop_hz=f_stop_hz,
            ac_points_per_dec=points_per_dec,
            load_ohm=load_ohm,
            load_pf=load_pf,
            value_overrides=overrides,
            ngspice_bin=ngspice_bin,
            run_sweeps=False,
        )
        converged = bool((res.get("ngspice") or {}).get("converged"))
        if not converged:
            non_converged += 1
        meas = res.get("measurements") or {}
        for k in tracked:
            v = meas.get(k)
            if isinstance(v, (int, float)) and math.isfinite(v):
                values_by_metric[k].append(float(v))
        if spec is not None and res["verdict"] == "FAIL":
            out_of_spec.append(
                {
                    "sample": idx,
                    "overrides": {k: round(v, 12) for k, v in overrides.items()},
                    "measurements": {k: meas.get(k) for k in tracked if meas.get(k) is not None},
                }
            )
        elif spec is not None and res["verdict"] == "UNMEASURED":
            unmeasured_samples += 1

    summary_stats = {
        k: {
            "min": round(min(vs), 6),
            "max": round(max(vs), 6),
            "mean": round(sum(vs) / len(vs), 6),
            "count": len(vs),
        }
        for k, vs in values_by_metric.items()
        if vs
    }
    if non_converged > 0 or out_of_spec:
        status = "FAIL"
    elif not find_ngspice(ngspice_bin) or unmeasured_samples > 0:
        status = "UNMEASURED"
    else:
        status = "PASS"
    return {
        "ok": status == "PASS",
        "verdict": status,
        "distribution": dist,
        "seed": seed,
        "samples_requested": n_samples,
        "converged_samples": n_samples - non_converged,
        "unmeasured_samples": unmeasured_samples,
        "non_converged_rate": round(non_converged / n_samples, 6),
        "out_of_spec_count": len(out_of_spec),
        "out_of_spec_samples": out_of_spec[:20],
        "summary": summary_stats,
    }


def format_spice_report_markdown(report: dict[str, Any]) -> str:
    """Render a concise, evidence-bound Markdown SPICE verification card."""
    lines = [
        f"# SPICE Verification Card — `{report.get('title') or report.get('focus_net') or 'subckt'}`",
        "",
        f"- **Verdict**: `{report.get('verdict', 'UNMEASURED')}` (`exit_code={report.get('exit_code', 2)}`)",
        f"- **Stages**: generation=`{report.get('generation')}` · execution=`{report.get('execution')}` · performance=`{report.get('performance')}`",
        f"- **Target**: focus=`{report.get('focus_net')}` · stim=`{report.get('stim_net')}` · elements=`{report.get('elements_exported', 0)}`",
        f"- **Missing**: {', '.join(report.get('missing') or []) or 'none'}",
    ]
    ng = report.get("ngspice") or {}
    if ng.get("executed"):
        lines.append(
            f"- **Simulator**: `{ng.get('version') or 'unknown'}` · returncode=`{ng.get('returncode')}` · converged=`{ng.get('converged')}` · fresh=`{ng.get('fresh_output')}`"
        )
    else:
        lines.append(f"- **Simulator**: not executed (`{ng.get('reason', 'not requested')}`)")

    comp_table = report.get("component_table") or []
    if comp_table:
        lines.extend(["", "## Extracted Components", "", "| Designator | SPICE | Kind | Value | Nets | Model Source |", "|---|---|---|---|---|---|"])
        for row in comp_table:
            lines.append(
                f"| `{row['des']}` | `{row['spice_name']}` | {row['kind']} | `{row['raw_value']}` | `{row['n1']} <-> {row['n2']}` | `{row['model_source']}` |"
            )

    unmodeled = report.get("unmodeled_parts") or []
    if unmodeled:
        lines.extend(["", "## Unmodeled Parts on Slice", ""])
        for part in unmodeled:
            lines.append(f"- `{part['des']}` ({part.get('value') or part.get('mpn') or 'unknown'}): pins on slice = {part.get('pins_on_slice')}")

    meas = report.get("measurements")
    if meas:
        lines.extend(["", "## Measured Results", ""])
        for k in ("dc_v", "stim_dc_v", "low_freq_gain_db", "passband_gain_db", "f_3db_hz", "f_hp_3db_hz", "bandwidth_hz", "phase_at_f3db_deg", "sweep_range_hz", "points_count"):
            if meas.get(k) is not None:
                lines.append(f"- `{k}`: `{meas[k]}`")

    load_cmp = report.get("load_comparison")
    if load_cmp:
        lines.extend(["", "## Load Comparison (No-Load vs Loaded)", ""])
        lines.append(f"- Load: `R_LOAD={load_cmp.get('load_ohm')} Ω`, `C_LOAD={load_cmp.get('load_pf')} pF`")
        for k in ("dc_v_unloaded", "dc_v_loaded", "dc_shift_pct", "f_3db_unloaded_hz", "f_3db_loaded_hz", "f_3db_shift_pct"):
            if load_cmp.get(k) is not None:
                lines.append(f"- `{k}`: `{load_cmp[k]}`")

    checks = report.get("checks") or []
    if checks:
        lines.extend(["", "## Verification Checks", "", "| Rule | Verdict | Detail |", "|---|---|---|"])
        for c in checks:
            detail_parts = []
            if c.get("measured") is not None:
                detail_parts.append(f"measured={c['measured']}")
            if c.get("target") is not None:
                detail_parts.append(f"target={c['target']}")
            if c.get("rel_error") is not None:
                detail_parts.append(f"rel_err={c['rel_error']*100:.3f}%")
            if c.get("reason"):
                detail_parts.append(str(c["reason"]))
            lines.append(f"| `{c['rule_id']}` | `{c['verdict']}` | {', '.join(detail_parts) or '-'} |")

    wc = report.get("worst_case")
    if wc:
        lines.extend(["", "## Worst-Case Corner Sweep", ""])
        lines.append(
            f"- Verdict: `{wc.get('verdict')}` · corners=`{wc.get('converged_corners')}/{wc.get('total_corners')}` · out_of_spec=`{wc.get('out_of_spec_count')}`"
        )
        for mk, mv in (wc.get("envelope") or {}).items():
            lines.append(f"- `{mk}` envelope: `[{mv['min']}, {mv['max']}]`")

    lines.append("")
    return "\n".join(lines)


def write_spice_report(report: dict[str, Any], path: Path | None) -> dict[str, Any]:
    if "diagnosis" not in report and report.get("verdict") in {"FAIL", "UNMEASURED"}:
        from .failure_diagnosis import diagnose_failure_evidence

        report["diagnosis"] = diagnose_failure_evidence(report=report)
    if path is None:
        return report
    md = Path(path)
    md.parent.mkdir(parents=True, exist_ok=True)
    companion = md.with_suffix(md.suffix + ".json")
    md_text = format_spice_report_markdown(report)
    md.write_bytes(md_text.encode("utf-8"))
    report.update(
        report_md=str(md.resolve()),
        report_json=str(companion.resolve()),
        markdown_sha256=sha(md.read_bytes()),
    )
    companion.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def run_spice_verification(
    enet: dict[str, Any],
    *,
    title: str = "agent_eda_flow_subckt",
    focus_net: str | None = None,
    stim_net: str | None = None,
    hops: int = 2,
    out_cir: Path | None = None,
    run_ngspice: bool = False,
    verify_spec: dict[str, Any] | Path | str | None = None,
    ac_start_hz: float = 0.1,
    ac_stop_hz: float = 100_000.0,
    ac_points_per_dec: int = 50,
    load_ohm: float | None = None,
    load_pf: float | None = None,
    value_overrides: dict[str, float] | None = None,
    approved_models: dict[str, dict[str, Any]] | None = None,
    ngspice_bin: str | Path | None = None,
    report_md: Path | None = None,
    sweep_corners: bool = False,
    run_sweeps: bool = True,
    artifact_dir: Path | None = None,
    expected_token_override: str | None = None,
) -> dict[str, Any]:
    """Unified W4 entry point for CLI (`agent-eda spice`) and MCP (`eda_export_spice`)."""
    from .spice_gen import _spice_node, generate_spice_deck

    def _invalid_spec_response(err_msg: str) -> dict[str, Any]:
        spec_hashes = {"netlist": digest(enet)}
        rows = [
            check("SPICE_DECK", None, reason="SKIPPED_INVALID_SPEC"),
            check("SPICE_EXECUTION", None, reason="SKIPPED_INVALID_SPEC"),
            check("SPICE_MEASUREMENTS", False, reason=f"INVALID_SPEC:{err_msg}"),
        ]
        decision = decide(
            "simulation",
            "internal",
            {"SPICE_DECK", "SPICE_EXECUTION", "SPICE_MEASUREMENTS"},
            rows,
            spec_hashes,
        )
        out = {
            **decision,
            "ok": False,
            "error": "SPICE_INVALID_SPEC",
            "title": title,
            "focus_net": focus_net,
            "stim_net": stim_net,
            "elements_exported": 0,
            "deck_text": "",
            "component_table": [],
            "unmodeled_parts": [],
            "generation": "UNMEASURED",
            "execution": "UNMEASURED",
            "performance": "FAIL",
            "ngspice": {"executed": False, "reason": f"INVALID_SPEC:{err_msg}"},
            "measurements": None,
            "load_comparison": None,
            "worst_case": None,
            "monte_carlo": None,
        }
        return write_spice_report(out, report_md)

    try:
        spec = _load_spec(verify_spec)
        if spec is not None:
            validate_spice_spec(spec)
            focus_net = focus_net or spec.get("focus_net")
            stim_net = stim_net or spec.get("stim_net")
            if spec.get("hops") is not None:
                hops = _require_positive_int(spec["hops"], "hops")
            sweep_cfg = spec.get("sweep") or {}
            if sweep_cfg.get("f_start_hz") is not None:
                ac_start_hz = _require_finite_number(sweep_cfg["f_start_hz"], "sweep.f_start_hz", strictly_positive=True)
            if sweep_cfg.get("f_stop_hz") is not None:
                ac_stop_hz = _require_finite_number(sweep_cfg["f_stop_hz"], "sweep.f_stop_hz", strictly_positive=True)
            if sweep_cfg.get("points_per_dec") is not None:
                ac_points_per_dec = _require_positive_int(sweep_cfg["points_per_dec"], "sweep.points_per_dec")
            load_cfg = spec.get("load") or {}
            if load_ohm is None and load_cfg.get("r_ohm") is not None:
                load_ohm = _require_finite_number(load_cfg["r_ohm"], "load.r_ohm", strictly_positive=True)
            if load_pf is None and load_cfg.get("c_pf") is not None:
                load_pf = _require_finite_number(load_cfg["c_pf"], "load.c_pf", min_val=0.0)
            run_ngspice = True
            if spec.get("name") and title == "agent_eda_flow_subckt":
                title = str(spec["name"])

        hops = _require_positive_int(hops, "hops")
        ac_start_hz = _require_finite_number(ac_start_hz, "ac_start_hz", strictly_positive=True)
        ac_stop_hz = _require_finite_number(ac_stop_hz, "ac_stop_hz", strictly_positive=True)
        if ac_stop_hz <= ac_start_hz:
            raise ValueError(f"ac_stop_hz ({ac_stop_hz}) must be > ac_start_hz ({ac_start_hz}).")
        ac_points_per_dec = _require_positive_int(ac_points_per_dec, "ac_points_per_dec")
        if load_ohm is not None:
            load_ohm = _require_finite_number(load_ohm, "load_ohm", strictly_positive=True)
        if load_pf is not None:
            load_pf = _require_finite_number(load_pf, "load_pf", min_val=0.0)
    except (ValueError, KeyError, TypeError, json.JSONDecodeError, OSError) as exc:
        return _invalid_spec_response(str(exc))

    # Always generate pure deck first via spice_gen (no ngspice execution inside spice_gen).
    deck_res = generate_spice_deck(
        enet,
        title=title,
        focus_net=focus_net,
        stim_net=stim_net,
        hops=hops,
        out_cir=out_cir,
        run_ngspice=False,
        ac_start_hz=ac_start_hz,
        ac_stop_hz=ac_stop_hz,
        ac_points_per_dec=ac_points_per_dec,
        load_ohm=load_ohm,
        load_pf=load_pf,
        value_overrides=value_overrides,
        approved_models=approved_models,
    )
    if not deck_res["ok"]:
        deck_res.setdefault("measurements", None)
        return write_spice_report(deck_res, report_md)

    hashes = dict(deck_res["input_hashes"])
    if spec is not None:
        hashes["verify_spec"] = digest(spec)

    if not run_ngspice:
        deck_res["measurements"] = None
        return write_spice_report(deck_res, report_md)

    # Require an explicit focus_net to measure node voltage & transfer function.
    eff_focus = focus_net
    if not eff_focus:
        rows = [
            check("SPICE_DECK", True),
            check("SPICE_EXECUTION", None, reason="FOCUS_NET_REQUIRED_FOR_MEASUREMENT"),
            check("SPICE_MEASUREMENTS", None, reason="FOCUS_NET_REQUIRED_FOR_MEASUREMENT"),
        ]
        decision = decide("simulation", "internal", {"SPICE_DECK", "SPICE_EXECUTION", "SPICE_MEASUREMENTS"}, rows, hashes)
        out = {
            **deck_res,
            **decision,
            "ok": decision["passed"],
            "generation": "PASS",
            "execution": "UNMEASURED",
            "performance": "UNMEASURED",
            "measurements": None,
        }
        return write_spice_report(out, report_md)

    focus_node = _spice_node(eff_focus)
    eff_stim = deck_res.get("stim_net")
    stim_node = _spice_node(eff_stim) if eff_stim else None

    sim = run_controlled_ngspice(
        deck_res["deck_text"],
        focus_node=focus_node,
        stim_node=stim_node,
        ngspice_bin=ngspice_bin,
        f_start_hz=ac_start_hz,
        f_stop_hz=ac_stop_hz,
        points_per_dec=ac_points_per_dec,
        artifact_dir=artifact_dir,
        expected_token_override=expected_token_override,
    )
    ng_info = sim["ngspice"]
    exec_ok = sim["execution_ok"]
    raw_meas = sim["measurements"]
    stale = bool(sim["stale_output"])
    if ng_info.get("batch_deck_sha256"):
        hashes["batch_deck"] = ng_info["batch_deck_sha256"]
    if ng_info.get("dc_dat_sha256"):
        hashes["dc_dat"] = ng_info["dc_dat_sha256"]
    if ng_info.get("ac_dat_sha256"):
        hashes["ac_dat"] = ng_info["ac_dat_sha256"]

    required = {"SPICE_DECK", "SPICE_EXECUTION", "SPICE_MEASUREMENTS"}
    rows = [
        check("SPICE_DECK", True),
        check("SPICE_EXECUTION", exec_ok, reason=ng_info.get("reason", "completed" if exec_ok else "failed")),
    ]

    if stale:
        rows.append(check("SPICE_MEASUREMENTS", False, reason="SPICE_STALE_OUTPUT"))
        perf_status = "FAIL"
    elif spec is None:
        # Process completed with or without parsed data, but without a declared spec we NEVER claim performance PASS.
        meas_reason = (
            "no declared verification spec (measurements collected only)"
            if raw_meas is not None
            else ng_info.get("reason", "no validated measurement contract")
        )
        rows.append(check("SPICE_MEASUREMENTS", None, reason=meas_reason))
        perf_status = "UNMEASURED"
    else:
        try:
            assert_rows, assert_req = evaluate_assertions(raw_meas, spec)
        except (ValueError, KeyError, TypeError) as exc:
            rows.append(check("SPICE_MEASUREMENTS", False, reason=f"INVALID_SPEC:{exc}"))
            perf_status = "FAIL"
        else:
            required.update(assert_req)
            if raw_meas is None:
                rows.append(check("SPICE_MEASUREMENTS", False if exec_ok is False else None, reason=ng_info.get("reason", "NO_MEASUREMENT_DATA")))
                rows.extend(assert_rows)
                perf_status = "FAIL" if exec_ok is False else "UNMEASURED"
            else:
                any_assert_fail = any(r["verdict"] == "FAIL" for r in assert_rows)
                any_assert_unmeas = any(r["verdict"] == "UNMEASURED" for r in assert_rows)
                meas_pass = False if any_assert_fail else (None if any_assert_unmeas else True)
                rows.append(check("SPICE_MEASUREMENTS", meas_pass))
                rows.extend(assert_rows)
                perf_status = "FAIL" if any_assert_fail else ("UNMEASURED" if any_assert_unmeas else "PASS")

    # Optional load comparison (unloaded baseline vs loaded) when load is specified.
    load_comparison: dict[str, Any] | None = None
    if run_sweeps and raw_meas is not None and (load_ohm is not None or load_pf is not None):
        unloaded = run_spice_verification(
            enet,
            title=f"{title}_unloaded",
            focus_net=eff_focus,
            stim_net=eff_stim,
            hops=hops,
            run_ngspice=True,
            verify_spec=None,
            ac_start_hz=ac_start_hz,
            ac_stop_hz=ac_stop_hz,
            ac_points_per_dec=ac_points_per_dec,
            load_ohm=None,
            load_pf=None,
            value_overrides=value_overrides,
            approved_models=approved_models,
            ngspice_bin=ngspice_bin,
            run_sweeps=False,
        )
        um = unloaded.get("measurements")
        if um:
            dc_u, dc_l = um.get("dc_v"), raw_meas.get("dc_v")
            fc_u, fc_l = um.get("f_3db_hz"), raw_meas.get("f_3db_hz")
            load_comparison = {
                "load_ohm": load_ohm,
                "load_pf": load_pf,
                "dc_v_unloaded": dc_u,
                "dc_v_loaded": dc_l,
                "dc_shift_pct": round((dc_l - dc_u) / dc_u * 100.0, 4) if (dc_u and dc_l is not None) else None,
                "f_3db_unloaded_hz": fc_u,
                "f_3db_loaded_hz": fc_l,
                "f_3db_shift_pct": round((fc_l - fc_u) / fc_u * 100.0, 4) if (fc_u and fc_l is not None) else None,
            }

    # Optional worst-case corners & explicit-distribution Monte Carlo.
    worst_case: dict[str, Any] | None = None
    monte_carlo_res: dict[str, Any] | None = None
    if run_sweeps and spec is not None and exec_ok is True:
        tolerances = spec.get("tolerances")
        if tolerances and (sweep_corners or spec.get("run_corners", False)):
            worst_case = run_tolerance_corners(
                enet,
                focus_net=eff_focus,
                stim_net=eff_stim,
                tolerances=tolerances,
                spec=spec,
                hops=hops,
                f_start_hz=ac_start_hz,
                f_stop_hz=ac_stop_hz,
                points_per_dec=ac_points_per_dec,
                load_ohm=load_ohm,
                load_pf=load_pf,
                ngspice_bin=ngspice_bin,
            )
            wc_pass = True if worst_case["verdict"] == "PASS" else (False if worst_case["verdict"] == "FAIL" else None)
            required.add("SPICE_WORST_CASE")
            rows.append(
                check(
                    "SPICE_WORST_CASE",
                    wc_pass,
                    out_of_spec_count=worst_case.get("out_of_spec_count"),
                    non_converged_rate=worst_case.get("non_converged_rate"),
                )
            )
            if wc_pass is False:
                perf_status = "FAIL"
            elif wc_pass is None and perf_status == "PASS":
                perf_status = "UNMEASURED"

        mc_cfg = spec.get("monte_carlo")
        if isinstance(mc_cfg, dict) and tolerances:
            monte_carlo_res = run_monte_carlo(
                enet,
                focus_net=eff_focus,
                stim_net=eff_stim,
                tolerances=tolerances,
                mc_config=mc_cfg,
                spec=spec,
                hops=hops,
                f_start_hz=ac_start_hz,
                f_stop_hz=ac_stop_hz,
                points_per_dec=ac_points_per_dec,
                load_ohm=load_ohm,
                load_pf=load_pf,
                ngspice_bin=ngspice_bin,
            )
            mc_pass = True if monte_carlo_res["verdict"] == "PASS" else (False if monte_carlo_res["verdict"] == "FAIL" else None)
            required.add("SPICE_MONTE_CARLO")
            rows.append(
                check(
                    "SPICE_MONTE_CARLO",
                    mc_pass,
                    reason=monte_carlo_res.get("reason"),
                    out_of_spec_count=monte_carlo_res.get("out_of_spec_count"),
                    non_converged_rate=monte_carlo_res.get("non_converged_rate"),
                )
            )
            if mc_pass is False:
                perf_status = "FAIL"
            elif mc_pass is None and perf_status == "PASS":
                perf_status = "UNMEASURED"

    decision = decide("simulation", "ngspice_batch" if ng_info.get("executed") else "internal", required, rows, hashes)
    out = {
        **deck_res,
        **decision,
        "ok": decision["passed"],
        "generation": "PASS",
        "execution": rows[1]["verdict"],
        "performance": perf_status,
        "ngspice": ng_info,
        "measurements": _public_measurements(raw_meas),
        "load_comparison": load_comparison,
        "worst_case": worst_case,
        "monte_carlo": monte_carlo_res,
    }
    return write_spice_report(out, report_md)


def compare_revisions(
    enet_a: dict[str, Any],
    enet_b: dict[str, Any],
    *,
    focus_net: str,
    stim_net: str | None,
    spec_a: dict[str, Any],
    spec_b: dict[str, Any],
    ratio_metric: str = "f_3db_hz",
    expected_ratio_min: float = 9.8,
    expected_ratio_max: float = 10.2,
    ngspice_bin: str | Path | None = None,
) -> dict[str, Any]:
    """Compare two board revisions independently and assert their measured metric ratio."""
    ratio_min = _require_finite_number(expected_ratio_min, "expected_ratio_min")
    ratio_max = _require_finite_number(expected_ratio_max, "expected_ratio_max")
    if ratio_min > ratio_max:
        raise ValueError(f"expected_ratio_min ({ratio_min}) must be <= expected_ratio_max ({ratio_max}).")
    res_a = run_spice_verification(
        enet_a,
        focus_net=focus_net,
        stim_net=stim_net,
        run_ngspice=True,
        verify_spec=spec_a,
        ngspice_bin=ngspice_bin,
    )
    res_b = run_spice_verification(
        enet_b,
        focus_net=focus_net,
        stim_net=stim_net,
        run_ngspice=True,
        verify_spec=spec_b,
        ngspice_bin=ngspice_bin,
    )
    va = (res_a.get("measurements") or {}).get(ratio_metric)
    vb = (res_b.get("measurements") or {}).get(ratio_metric)
    ratio: float | None = None
    ratio_ok: bool | None = None
    if (
        not isinstance(va, bool)
        and not isinstance(vb, bool)
        and isinstance(va, (int, float))
        and isinstance(vb, (int, float))
        and math.isfinite(va)
        and math.isfinite(vb)
        and vb != 0
    ):
        ratio = round(float(va) / float(vb), 6)
        ratio_ok = ratio_min <= ratio <= ratio_max
    elif res_a["verdict"] == "FAIL" or res_b["verdict"] == "FAIL":
        ratio_ok = False

    rows = [
        check("REV_A", True if res_a["verdict"] == "PASS" else (False if res_a["verdict"] == "FAIL" else None)),
        check("REV_B", True if res_b["verdict"] == "PASS" else (False if res_b["verdict"] == "FAIL" else None)),
        check(
            "REVISION_RATIO",
            ratio_ok,
            metric=ratio_metric,
            ratio=ratio,
            expected_min=expected_ratio_min,
            expected_max=expected_ratio_max,
        ),
    ]
    hashes = {
        "rev_a": digest(res_a.get("input_hashes") or {}),
        "rev_b": digest(res_b.get("input_hashes") or {}),
    }
    decision = decide("simulation", "ngspice_batch", {"REV_A", "REV_B", "REVISION_RATIO"}, rows, hashes)
    return {
        **decision,
        "ok": decision["passed"],
        "ratio_metric": ratio_metric,
        "ratio": ratio,
        "rev_a": res_a,
        "rev_b": res_b,
    }
