"""R2 Equal-Total-Budget Optimization Benchmark with Process-Tree CPU/Wall Metering & Independent Verification.

Core invariants:
  1. Each (board x start_seed x arm) runs in an isolated subprocess under ONE shared wall-clock cap
     AND ONE shared process-tree CPU-second cap covering candidates, retries, internal verification,
     selection, and replay (never re-issuing fresh budget per candidate);
  2. Windows uses Win32 Job Object (`JobObjectBasicAccountingInformation`) for kernel-accurate total
     process-tree CPU accounting (including spawned Node `eprj3` children) and full-tree termination;
     POSIX uses process groups (`os.killpg`) and `resource.getrusage(RUSAGE_SELF + RUSAGE_CHILDREN)`;
  3. Every trial output (including failed/timed-out/empty trials) stays in the denominator and is
     independently re-verified from disk (zero optimizer self-certification);
  4. Public and held-out boards are strictly separated; fixed-parameter presets (Arm C) are never
     conflated with LLM Agent decisions;
  5. Both budget caps and actual usage are reported, with a pre-registered 5% approx-equal-CPU flag
     and common-budget anytime recomputation from saved candidate timeseries.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from .candidate_optimizer import (
    GEOMETRY_FINGERPRINT_VERSION,
    _required_nets_from_pcb,
    describe_pcb_geometry,
    load_verification_plan,
    measure_board_candidate,
    optimize_board_candidates,
)
from .eprj3_bridge import run_eprj3_script
from .eprj3_parser import load_project_docs, parse_pcb_from_docs
from .evidence import digest, project_files
from .sch_builder import build_schematic_from_spec
from .tapeout_signoff import run_tapeout_signoff_file

BENCHMARK_SCHEMA = "agent-eda-flow/r2-equal-budget-bench/v1"
APPROX_EQUAL_CPU_REL_TOL = 0.05  # pre-registered 5% threshold per R2 protocol
PRIOR_W5_EXPOSED_TOKENS: tuple[str, ...] = (
    "h1_analog_sense",
    "h2_mcu_oscillator",
    "analog-sense-design",
    "mcu-oscillator-design",
    "blink",
    "case1-555",
    "case2-4layer",
    "case3-",
    "case4-",
    "coupon",
)
FROZEN_PRIMARY_METRIC_PROTOCOL: dict[str, Any] = {
    "manual_actions_mode": "automated_zero_unobservable",
    "primary_metric": "time_to_independent_pass_cpu_s",
    "primary_metric_note": (
        "Offline automated runs have manual_actions=0 (unobservable); per R2 protocol, fallback primary metric "
        "is frozen before execution as process-tree CPU seconds to achieve independent PASS without regressing "
        "full-sample independent pass rate."
    ),
    "target_improvement_pct": 20.0,
    "error_bound_pct": 5.0,
    "secondary_paired_metrics": ["matched_pair_wirelength_mil", "worst_path_mil"],
    "wirelength_meaningful_delta_mil": 5.0,
}

# ---------------------------------------------------------------------------
# Cross-Platform Process-Tree CPU & Wall-Clock Metered Subprocess Runner
# ---------------------------------------------------------------------------

if sys.platform == "win32":
    class _JOBOBJECT_BASIC_ACCOUNTING_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("TotalUserTime", ctypes.c_int64),
            ("TotalKernelTime", ctypes.c_int64),
            ("ThisPeriodTotalUserTime", ctypes.c_int64),
            ("ThisPeriodTotalKernelTime", ctypes.c_int64),
            ("TotalPageFaultCount", ctypes.c_uint32),
            ("TotalProcesses", ctypes.c_uint32),
            ("ActiveProcesses", ctypes.c_uint32),
            ("TotalTerminatedProcesses", ctypes.c_uint32),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    _kernel32.CreateJobObjectW.restype = ctypes.c_void_p
    _kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _kernel32.AssignProcessToJobObject.restype = ctypes.c_int
    _kernel32.QueryInformationJobObject.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
    ]
    _kernel32.QueryInformationJobObject.restype = ctypes.c_int
    _kernel32.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    _kernel32.TerminateJobObject.restype = ctypes.c_int
    _kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    _kernel32.CloseHandle.restype = ctypes.c_int
    _kernel32.GetCurrentProcess.argtypes = []
    _kernel32.GetCurrentProcess.restype = ctypes.c_void_p


def _query_win32_job_cpu_seconds(job_handle: int) -> tuple[float | None, int]:
    info = _JOBOBJECT_BASIC_ACCOUNTING_INFORMATION()
    ret_len = ctypes.c_uint32(0)
    ok = _kernel32.QueryInformationJobObject(
        job_handle,
        1,  # JobObjectBasicAccountingInformation
        ctypes.byref(info),
        ctypes.sizeof(info),
        ctypes.byref(ret_len),
    )
    if not ok:
        return None, 0
    total_100ns = int(info.TotalUserTime) + int(info.TotalKernelTime)
    return max(0.0, total_100ns * 1e-7), int(info.TotalProcesses)


def _sample_posix_proc_tree_cpu(
    root_pid: int,
    *,
    proc_root: Path = Path("/proc"),
    clk_tck: float | None = None,
) -> tuple[float | None, int]:
    """Sample live process-tree CPU seconds (parent + live descendants + reaped cutime/cstime) via `/proc`.

    Safe for process comm names containing spaces or nested parentheses (splits on last `)`).
    Returns `(None, 0)` when `/proc` is unavailable or `root_pid` is absent.
    """
    if not proc_root.is_dir():
        return None, 0
    if clk_tck is None:
        try:
            clk_tck = float(os.sysconf("SC_CLK_TCK"))
        except Exception:
            clk_tck = 100.0
    if clk_tck <= 0:
        clk_tck = 100.0

    parsed: dict[int, tuple[int, int, int]] = {}  # pid -> (ppid, pgrp, total_ticks)
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return None, 0

    for ent in entries:
        if not ent.name.isdigit():
            continue
        pid = int(ent.name)
        stat_p = ent / "stat"
        try:
            raw = stat_p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rparen = raw.rfind(")")
        if rparen < 0:
            continue
        rest = raw[rparen + 1 :].strip().split()
        # After "(comm)": 0=state, 1=ppid, 2=pgrp, ..., 11=utime, 12=stime, 13=cutime, 14=cstime
        if len(rest) < 15:
            continue
        try:
            ppid = int(rest[1])
            pgrp = int(rest[2])
            ticks = int(rest[11]) + int(rest[12]) + int(rest[13]) + int(rest[14])
        except ValueError:
            continue
        parsed[pid] = (ppid, pgrp, max(0, ticks))

    if root_pid not in parsed:
        return None, 0

    root_pgrp = parsed[root_pid][1]
    children_map: dict[int, list[int]] = {}
    for pid, (ppid, _pgrp, _ticks) in parsed.items():
        children_map.setdefault(ppid, []).append(pid)

    tree_pids: set[int] = {root_pid}
    stack = [root_pid]
    while stack:
        cur = stack.pop()
        for ch in children_map.get(cur, ()):
            if ch not in tree_pids:
                tree_pids.add(ch)
                stack.append(ch)
    # Also include any process sharing root's isolated process group (start_new_session=True)
    for pid, (_ppid, pgrp, _ticks) in parsed.items():
        if pgrp == root_pgrp:
            tree_pids.add(pid)

    total_ticks = sum(parsed[p][2] for p in tree_pids)
    return round(total_ticks / clk_tck, 6), len(tree_pids)


def _read_tail_text(fh: Any, max_chars: int = 2000) -> str:
    try:
        fh.flush()
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        start = max(0, size - max_chars * 4)
        fh.seek(start)
        raw = fh.read()
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
        return text[-max_chars:]
    except Exception:
        return ""


def run_metered_subprocess(
    argv: list[str],
    *,
    wall_budget_s: float,
    cpu_budget_s: float,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    poll_interval_s: float = 0.05,
    rusage_file: Path | None = None,
) -> dict[str, Any]:
    """Run a subprocess under hard process-tree wall-clock & CPU-second limits.

    Captures kernel-level CPU seconds across the entire spawned process tree (parent + children)
    on Windows via Win32 Job Objects, and on POSIX via live `/proc` tree sampling + periodic
    `resource.getrusage` heartbeat files. Redirects stdout/stderr to temporary files (zero PIPE
    64 KB deadlock risk on either platform).
    """
    run_env = dict(os.environ)
    if env:
        run_env.update(env)

    t0 = time.perf_counter()
    job_handle: int | None = None
    job_attached = False
    timed_out = False
    cpu_exceeded = False
    stop_reason = "EXITED"
    peak_cpu_s = 0.0
    total_processes = 1
    metering_method = "unavailable"
    stdout_tail = ""
    stderr_tail = ""

    stdout_fh = tempfile.TemporaryFile(mode="w+b")
    stderr_fh = tempfile.TemporaryFile(mode="w+b")

    popen_kwargs: dict[str, Any] = {
        "cwd": str(cwd) if cwd is not None else None,
        "env": run_env,
        "stdout": stdout_fh,
        "stderr": stderr_fh,
    }
    if sys.platform != "win32":
        popen_kwargs["start_new_session"] = True

    proc: subprocess.Popen[bytes] | None = None
    try:
        proc = subprocess.Popen(argv, **popen_kwargs)

        if sys.platform == "win32":
            jh = _kernel32.CreateJobObjectW(None, None)
            if jh:
                job_handle = int(jh)
                if _kernel32.AssignProcessToJobObject(job_handle, int(proc._handle)):
                    job_attached = True
                    metering_method = "win32_job_object_process_tree"
                else:
                    _kernel32.CloseHandle(job_handle)
                    job_handle = None

        def _sample_cpu() -> None:
            nonlocal peak_cpu_s, total_processes, metering_method
            if job_attached and job_handle is not None:
                c_s, t_procs = _query_win32_job_cpu_seconds(job_handle)
                if c_s is not None:
                    peak_cpu_s = max(peak_cpu_s, c_s)
                    total_processes = max(total_processes, t_procs)
                return
            if sys.platform != "win32":
                pc_s, p_cnt = _sample_posix_proc_tree_cpu(proc.pid)
                if pc_s is not None:
                    peak_cpu_s = max(peak_cpu_s, pc_s)
                    total_processes = max(total_processes, p_cnt)
                    metering_method = "posix_proc_tree_and_rusage"
            if rusage_file is not None and rusage_file.is_file():
                try:
                    ru = json.loads(rusage_file.read_text(encoding="utf-8"))
                    peak_cpu_s = max(peak_cpu_s, float(ru.get("cpu_s", 0.0)))
                    if metering_method == "unavailable":
                        metering_method = "posix_rusage_heartbeat"
                except Exception:
                    pass

        def _kill_tree() -> None:
            _sample_cpu()
            if sys.platform == "win32":
                if job_attached and job_handle is not None:
                    _kernel32.TerminateJobObject(job_handle, 124)
                else:
                    try:
                        subprocess.run(
                            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                            capture_output=True,
                            timeout=5,
                            check=False,
                        )
                    except Exception:
                        proc.kill()
            else:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:
                    proc.kill()

        while proc.poll() is None:
            elapsed_wall = time.perf_counter() - t0
            _sample_cpu()

            if elapsed_wall >= wall_budget_s:
                timed_out = True
                stop_reason = "WALL_BUDGET_EXHAUSTED"
                _kill_tree()
                break
            if peak_cpu_s >= cpu_budget_s:
                cpu_exceeded = True
                stop_reason = "CPU_BUDGET_EXHAUSTED"
                _kill_tree()
                break
            time.sleep(poll_interval_s)

        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            _kill_tree()
            proc.wait(timeout=5.0)

        # Final post-exit accounting read
        _sample_cpu()
        stdout_tail = _read_tail_text(stdout_fh, 2000)
        stderr_tail = _read_tail_text(stderr_fh, 2000)
    finally:
        if job_handle is not None:
            _kernel32.CloseHandle(job_handle)
        try:
            stdout_fh.close()
        except Exception:
            pass
        try:
            stderr_fh.close()
        except Exception:
            pass

    wall_s = time.perf_counter() - t0
    rc = int(proc.returncode if (proc is not None and proc.returncode is not None) else -1)
    if not timed_out and not cpu_exceeded and rc != 0:
        stop_reason = f"NONZERO_EXIT:{rc}"

    return {
        "returncode": rc,
        "wall_s": round(wall_s, 4),
        "cpu_s": round(peak_cpu_s, 4),
        "wall_budget_s": float(wall_budget_s),
        "cpu_budget_s": float(cpu_budget_s),
        "timed_out": timed_out,
        "cpu_exceeded": cpu_exceeded,
        "stop_reason": stop_reason,
        "total_processes": total_processes,
        "metering_method": metering_method,
        "metering_complete": metering_method != "unavailable",
        "stdout_tail": stdout_tail,
        "stderr_tail": stderr_tail,
    }


# ---------------------------------------------------------------------------
# Independent Disk Verifier & Mandatory Negative Controls (Zero Self-Cert)
# ---------------------------------------------------------------------------


def verify_candidate_independently(
    out_dir: Path,
    *,
    baseline_dir: Path,
    vplan: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Re-verify a materialized board strictly from disk against frozen baseline endpoints."""
    if not out_dir.is_dir() or not any(out_dir.rglob("*.epcb2")):
        return {
            "independent_verdict": "FAIL",
            "independent_passed": False,
            "independent_copper_connected": False,
            "reason": "EMPTY_OR_MISSING_OUTPUT",
            "artifact_hash": None,
            "geometry_version": GEOMETRY_FINGERPRINT_VERSION,
            "geometry_sha256": None,
            "total_track_length_mil": None,
            "via_count": None,
            "unrouted_nets": [],
            "worst_path_mil": None,
            "error_codes": ["EMPTY_OR_MISSING_OUTPUT"],
        }

    base_pcb = parse_pcb_from_docs(load_project_docs(baseline_dir))
    frozen_req = _required_nets_from_pcb(
        base_pcb,
        ((vplan or {}).get("immutable") or {}).get("required_connected_nets") or None,
    )
    pcb = parse_pcb_from_docs(load_project_docs(out_dir))
    geom = describe_pcb_geometry(pcb)
    artifact_hash = digest(project_files(out_dir))

    # 1. Independent `tapeout_signoff` (design + internal LVS + eprj3 gates)
    full_so = run_tapeout_signoff_file(out_dir, require_full_fab=False, lvs_only=False, strict_freshness=False)
    lvs_so = run_tapeout_signoff_file(out_dir, require_full_fab=False, lvs_only=True, strict_freshness=False)

    # 2. Official Node `vendor/easyeda-eprj3` independent gates
    val = run_eprj3_script("validate", ["--dir", str(out_dir)])
    erc = run_eprj3_script("erc", ["--dir", str(out_dir)])
    nc = run_eprj3_script("netcheck", ["--dir", str(out_dir)])
    drc = run_eprj3_script("drc", ["--dir", str(out_dir)])

    # 3. Independent disk geometry & frozen-endpoint copper re-measurement (`layout_res=None`)
    m_disk = measure_board_candidate(
        out_dir,
        baseline_pcb=base_pcb,
        frozen_required_nets=frozen_req,
        vplan=vplan,
        layout_res=None,
        allow_outline_resize=not ((vplan or {}).get("immutable") or {}).get("preserve_outline", False),
    )

    err_codes: set[str] = set()
    if full_so.get("verdict") != "PASS":
        for f in full_so.get("findings") or []:
            if str(f.get("severity", "")).lower() in {"error", "blocker"}:
                err_codes.add(str(f.get("code") or "TAPEOUT_ERROR"))
    if lvs_so.get("verdict") != "PASS":
        err_codes.add("INDEP_LVS_FAILED")
    if len(val.get("errors") or []) > 0:
        err_codes.add("EPRJ3_VALIDATE_ERROR")
    if len(erc.get("errors") or []) > 0:
        err_codes.add("EPRJ3_ERC_ERROR")
    if nc.get("match") is False:
        err_codes.add("EPRJ3_NETCHECK_MISMATCH")
    if int(drc.get("errors", 0)) > 0:
        err_codes.add("EPRJ3_DRC_ERROR")
    if m_disk["verdict"] == "FAIL":
        err_codes.update(m_disk.get("hard_error_codes") or ["DISK_CANDIDATE_FAIL"])

    unmeasured_flags: list[str] = []
    if full_so.get("verdict") == "UNMEASURED":
        unmeasured_flags.append("TAPEOUT_SIGNOFF_UNMEASURED")
    if m_disk["verdict"] == "UNMEASURED":
        unmeasured_flags.append("DISK_CANDIDATE_UNMEASURED")

    if err_codes:
        indep_verdict = "FAIL"
    elif unmeasured_flags:
        indep_verdict = "UNMEASURED"
    else:
        indep_verdict = "PASS"

    total_len = sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in pcb.tracks)
    path_lens = [p["length_mil"] for p in (m_disk.get("paths") or []) if isinstance(p.get("length_mil"), (int, float))]
    worst_path = max(path_lens) if path_lens else None
    unrouted_union = sorted(set(m_disk.get("unrouted_required_nets") or []) | set(m_disk.get("copper_open_nets") or []))
    copper_ok = bool(
        lvs_so.get("verdict") == "PASS"
        and m_disk.get("connectivity_verified")
        and not m_disk.get("copper_open_nets")
        and not m_disk.get("copper_short_groups")
        and not m_disk.get("missing_endpoint_nets")
    )

    return {
        "independent_verdict": indep_verdict,
        "independent_passed": indep_verdict == "PASS",
        "independent_copper_connected": copper_ok,
        "artifact_hash": artifact_hash,
        "geometry_version": geom["version"],
        "geometry_sha256": geom["sha256"],
        "geometry_comparable": geom["comparable"],
        "total_track_length_mil": round(total_len, 3),
        "via_count": len(pcb.vias),
        "unrouted_nets": unrouted_union,
        "worst_path_mil": round(worst_path, 3) if worst_path is not None else None,
        "drc_errors": int(drc.get("errors", 0)),
        "erc_errors": len(erc.get("errors") or []),
        "lvs_verdict": lvs_so.get("verdict"),
        "full_signoff_verdict": full_so.get("verdict"),
        "disk_measure_verdict": m_disk["verdict"],
        "error_codes": sorted(err_codes),
        "unmeasured_flags": unmeasured_flags,
    }


def run_negative_controls(routed_board: Path, work_dir: Path) -> dict[str, Any]:
    """Verify independent checker rejects broken trace, wrong copper layer, and mixed/unapproved batch."""
    work_dir.mkdir(parents=True, exist_ok=True)
    results: dict[str, Any] = {}

    def _split_rec(line: str) -> tuple[dict[str, Any], dict[str, Any], str] | None:
        if "||" not in line:
            return None
        hs, rest = line.split("||", 1)
        tr = "|" if rest.endswith("|") else ""
        bs = rest[:-1] if tr else rest
        return (json.loads(hs), json.loads(bs), tr) if bs.strip() else None

    def _fmt_rec(h: dict[str, Any], b: dict[str, Any], tr: str) -> str:
        return json.dumps(h, separators=(",", ":")) + "||" + json.dumps(b, separators=(",", ":")) + tr

    base_pcb = parse_pcb_from_docs(load_project_docs(routed_board))
    target_net = next(t.net for t in base_pcb.tracks if t.net and t.net.upper() != "GND")

    # 1. Broken trace negative control -> MUST FAIL
    d_open = work_dir / "neg_broken_trace"
    if d_open.exists():
        shutil.rmtree(d_open)
    shutil.copytree(routed_board, d_open)
    pf = next(d_open.rglob("*.epcb2"))
    lns = [ln for ln in pf.read_text(encoding="utf-8").splitlines() if not ((r := _split_rec(ln)) and r[0].get("type") == "LINE" and r[1].get("netName") == target_net)]
    pf.write_text("\n".join(lns) + "\n", encoding="utf-8")
    v_open = verify_candidate_independently(d_open, baseline_dir=routed_board)
    results["broken_trace"] = {
        "target_net": target_net,
        "independent_verdict": v_open["independent_verdict"],
        "error_codes": v_open["error_codes"],
        "caught": v_open["independent_verdict"] == "FAIL",
    }

    # 2. Wrong copper layer negative control (move all signal tracks of target_net to disconnected inner layer 15) -> MUST FAIL
    d_layer = work_dir / "neg_wrong_layer"
    if d_layer.exists():
        shutil.rmtree(d_layer)
    shutil.copytree(routed_board, d_layer)
    pf2 = next(d_layer.rglob("*.epcb2"))
    out_lns: list[str] = []
    for ln in pf2.read_text(encoding="utf-8").splitlines():
        r = _split_rec(ln)
        if r and r[0].get("type") == "LINE" and r[1].get("netName") == target_net:
            h, b, tr = r
            b["layerId"] = 16 if int(b.get("layerId", 1)) != 16 else 15
            out_lns.append(_fmt_rec(h, b, tr))
        else:
            out_lns.append(ln)
    pf2.write_text("\n".join(out_lns) + "\n", encoding="utf-8")
    v_layer = verify_candidate_independently(d_layer, baseline_dir=routed_board)
    results["wrong_layer"] = {
        "target_net": target_net,
        "independent_verdict": v_layer["independent_verdict"],
        "error_codes": v_layer["error_codes"],
        "caught": v_layer["independent_verdict"] == "FAIL",
    }

    # 3. Mixed batch manifest + release-check without approval
    import zipfile

    d_batch = work_dir / "neg_mixed_batch"
    if d_batch.exists():
        shutil.rmtree(d_batch)
    fab_dir = d_batch / "fab"
    fab_dir.mkdir(parents=True)
    gz = fab_dir / "Gerber.zip"
    with zipfile.ZipFile(gz, "w") as zf:
        zf.writestr("Gerber_TopLayer.GTL", "%MOMM*%\n%FSLAX44Y44*%\nM02*\n")
    bom = fab_dir / "BOM.csv"
    bom.write_text("Comment,Designator,Footprint,LCSC Part #\n", encoding="utf-8")
    cpl = fab_dir / "CPL.csv"
    cpl.write_text("Designator,Mid X,Mid Y,Layer,Rotation\n", encoding="utf-8")
    fake_batch = d_batch / "batch.json"
    fake_batch.write_text(
        json.dumps(
            {
                "schema": "agent-eda-flow/native-batch/v1",
                "id": "mixed-batch-neg",
                "started_utc": "2026-12-15T00:00:00+00:00",
                "completed_utc": "2026-12-15T00:01:00+00:00",
                "revision": "R2-NEG",
                "variant": None,
                "source": "0" * 64,
                "board": "0" * 64,  # intentionally wrong board digest -> mixed batch!
                "files": {},
                "plane_plan": None,
                "native": {"passed": True, "checks": {"client": True}},
            }
        ),
        encoding="utf-8",
    )
    mixed_res = run_tapeout_signoff_file(
        routed_board,
        gerber_path=gz,
        bom_path=bom,
        cpl_path=cpl,
        revision="R2-NEG",
        require_full_fab=False,
        lvs_only=False,
        strict_freshness=False,
        native_batch=fake_batch,
    )
    unapproved_release = run_tapeout_signoff_file(
        routed_board,
        require_full_fab=False,
        lvs_only=False,
        strict_freshness=False,
        release_check=True,
    )
    results["mixed_batch"] = {
        "verdict": mixed_res["verdict"],
        "codes": sorted({f.get("code") for f in mixed_res.get("findings") or [] if f.get("code")}),
        "caught": mixed_res["verdict"] == "FAIL",
    }
    results["unapproved_release_check"] = {
        "verdict": unapproved_release["verdict"],
        "eligible_for_release": unapproved_release["eligible_for_release"],
        "missing": unapproved_release.get("missing") or [],
        "held_unmeasured_or_blocked": (not unapproved_release["eligible_for_release"]) and unapproved_release["verdict"] != "PASS",
    }

    all_ok = (
        results["broken_trace"]["caught"]
        and results["wrong_layer"]["caught"]
        and results["mixed_batch"]["caught"]
        and results["unapproved_release_check"]["held_unmeasured_or_blocked"]
    )
    return {"all_negative_controls_passed": all_ok, "controls": results}


# ---------------------------------------------------------------------------
# Common-Budget Anytime Re-computation (When Arms Differ in Actual CPU > 5%)
# ---------------------------------------------------------------------------


def _candidate_tree_cpu_s(c: dict[str, Any]) -> float:
    for key in ("cum_tree_cpu_s", "cum_proc_cpu_s", "cum_wall_s"):
        val = c.get(key)
        if isinstance(val, (int, float)) and math.isfinite(float(val)):
            return float(val)
    return 0.0


def recompute_anytime_at_budget(
    trials: list[dict[str, Any]],
    *,
    common_cpu_budget_s: float | None = None,
    common_cpu_budget_by_task: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Recompute deliverable best result per trial at per-task shared process-tree CPU cutoffs.

    Strictly distinguishes:
      - `DELIVERABLE_PASS`: verified passing replay completed within cutoff;
      - `COMPLETED_FAIL` / `COMPLETED_UNMEASURED`: trial completed within cutoff but did not pass
        (NEVER counted in `uncompleted_replay_count`);
      - `UNCOMPLETED_REPLAY`: trial exceeded cutoff without a replay-verified passing candidate by cutoff.
    """
    cutoffs: dict[str, float] = {}
    if common_cpu_budget_by_task is not None:
        cutoffs = {str(k): float(v) for k, v in common_cpu_budget_by_task.items()}
    elif common_cpu_budget_s is None:
        by_task: dict[str, list[dict[str, Any]]] = {}
        for tr in trials:
            by_task.setdefault(str(tr["task"]), []).append(tr)
        for tk, rows in by_task.items():
            bc = [float(r["cpu_s"]) for r in rows if r["arm"] in {"B_multi_seed", "C_guided_preset"} and float(r.get("cpu_s", 0.0)) > 0]
            pool = bc or [float(r["cpu_s"]) for r in rows if float(r.get("cpu_s", 0.0)) > 0]
            if pool:
                cutoffs[tk] = min(pool)

    by_arm: dict[str, list[dict[str, Any]]] = {}
    for tr in trials:
        tk = str(tr["task"])
        cutoff = float(cutoffs[tk]) if tk in cutoffs else float(common_cpu_budget_s if common_cpu_budget_s is not None else 0.0)
        total_cpu = float(tr.get("cpu_s", 0.0))
        indep_v = str(tr.get("independent_verdict") or "FAIL").upper()
        cands = tr.get("candidates") or []

        chosen = None
        chosen_replayed = None
        evals_within = 0
        for c in cands:
            c_cpu = _candidate_tree_cpu_s(c)
            if c_cpu <= cutoff:
                evals_within += 1
                if chosen is None or c.get("decision") == "ACCEPT":
                    chosen = c
                rep_cpu = c.get("replay_completed_tree_cpu_s")
                if (
                    c.get("replay_verified") is True
                    and isinstance(rep_cpu, (int, float))
                    and float(rep_cpu) <= cutoff
                    and (c.get("metrics") or {}).get("passed")
                ):
                    if chosen_replayed is None or c.get("decision") == "ACCEPT":
                        chosen_replayed = c

        trial_finished_within = total_cpu <= cutoff
        if trial_finished_within:
            if indep_v == "PASS" and (chosen is None or (chosen.get("metrics") or {}).get("passed", True)):
                outcome = "DELIVERABLE_PASS"
                deliverable = True
                completed_fail = False
                completed_unm = False
                uncompleted_replay = False
                delivered_cand = chosen
            elif indep_v == "UNMEASURED":
                outcome = "COMPLETED_UNMEASURED"
                deliverable = False
                completed_fail = False
                completed_unm = True
                uncompleted_replay = False
                delivered_cand = None
            else:
                outcome = "COMPLETED_FAIL"
                deliverable = False
                completed_fail = True
                completed_unm = False
                uncompleted_replay = False
                delivered_cand = None
        else:
            if chosen_replayed is not None:
                outcome = "DELIVERABLE_PASS"
                deliverable = True
                completed_fail = False
                completed_unm = False
                uncompleted_replay = False
                delivered_cand = chosen_replayed
            else:
                outcome = "UNCOMPLETED_REPLAY"
                deliverable = False
                completed_fail = False
                completed_unm = False
                uncompleted_replay = True
                delivered_cand = None

        t_len = None
        if delivered_cand is not None:
            t_len = (delivered_cand.get("metrics") or {}).get("total_track_length_mil")
        elif deliverable:
            t_len = tr.get("total_track_length_mil")

        by_arm.setdefault(tr["arm"], []).append(
            {
                "task": tk,
                "seed": tr["seed"],
                "cutoff_cpu_s": round(cutoff, 4),
                "evals_within_budget": evals_within,
                "outcome": outcome,
                "completed_within_budget": trial_finished_within,
                "replay_completed_within_budget": not uncompleted_replay,
                "deliverable_at_cutoff": deliverable,
                "completed_fail_within_budget": completed_fail,
                "completed_unmeasured_within_budget": completed_unm,
                "uncompleted_replay": uncompleted_replay,
                "track_length_mil": t_len,
            }
        )

    summary: dict[str, Any] = {}
    for arm, rows in by_arm.items():
        n = len(rows)
        deliv = [r for r in rows if r["deliverable_at_cutoff"]]
        comp_fail = [r for r in rows if r["completed_fail_within_budget"]]
        comp_unm = [r for r in rows if r["completed_unmeasured_within_budget"]]
        unreplayed = [r for r in rows if r["uncompleted_replay"]]
        lens = [r["track_length_mil"] for r in deliv if isinstance(r["track_length_mil"], (int, float))]
        summary[arm] = {
            "trials": n,
            "deliverable_count": len(deliv),
            "completed_fail_count": len(comp_fail),
            "completed_unmeasured_count": len(comp_unm),
            "uncompleted_replay_count": len(unreplayed),
            "uncompleted_replay_trials": [f"{r['task']}:s{r['seed']}" for r in unreplayed],
            "completed_fail_trials": [f"{r['task']}:s{r['seed']}" for r in comp_fail],
            "avg_track_length_deliverable_mil": round(sum(lens) / len(lens), 2) if lens else None,
        }
    return {
        "common_cpu_budget_s": round(common_cpu_budget_s, 4) if common_cpu_budget_s is not None else None,
        "common_cpu_budget_by_task": {k: round(v, 4) for k, v in sorted(cutoffs.items())},
        "cpu_metric": "unified_process_tree_cpu_s",
        "summary_by_arm": summary,
    }


# ---------------------------------------------------------------------------
# Interleaved 4-Arm Equal-Budget Benchmark Runner (A0 Ref, A First-Pass, B, C)
# ---------------------------------------------------------------------------


def _arm_config(arm: str) -> dict[str, Any]:
    if arm == "A0_single_ref":
        return {
            "strategies": [{"id": "A0_std", "grid_scale": 1.0, "seed_offset": 0, "with_ground_stitch": False}],
            "max_rounds": 0,
            "stall_rounds": 1,
            "stop_on_first_pass": False,
        }
    if arm == "A_first_pass":
        return {
            "strategies": [
                {"id": "A_s0", "grid_scale": 1.0, "seed_offset": 0, "with_ground_stitch": False},
                {"id": "A_s1", "grid_scale": 1.0, "seed_offset": 1, "with_ground_stitch": False},
                {"id": "A_s2", "grid_scale": 1.0, "seed_offset": 2, "with_ground_stitch": False},
                {"id": "A_s3", "grid_scale": 1.0, "seed_offset": 3, "with_ground_stitch": False},
            ],
            "max_rounds": 12,
            "stall_rounds": 12,
            "stop_on_first_pass": True,
        }
    if arm == "B_multi_seed":
        return {
            "strategies": [
                {"id": "B_s0", "grid_scale": 1.0, "seed_offset": 0, "with_ground_stitch": False},
                {"id": "B_s1", "grid_scale": 1.0, "seed_offset": 1, "with_ground_stitch": False},
                {"id": "B_s2", "grid_scale": 1.0, "seed_offset": 2, "with_ground_stitch": False},
                {"id": "B_s3", "grid_scale": 1.0, "seed_offset": 3, "with_ground_stitch": False},
            ],
            "max_rounds": 12,
            "stall_rounds": 12,
            "stop_on_first_pass": False,
        }
    if arm == "C_guided_preset":
        return {
            "strategies": [
                {"id": "C_base", "grid_scale": 1.0, "seed_offset": 0, "with_ground_stitch": False},
                {"id": "C_fine_0p8", "grid_scale": 0.8, "seed_offset": 1, "with_ground_stitch": False},
                {"id": "C_stitch_0p8", "grid_scale": 0.8, "seed_offset": 2, "with_ground_stitch": True},
                {"id": "C_fine_s3", "grid_scale": 0.8, "seed_offset": 3, "with_ground_stitch": False},
            ],
            "max_rounds": 12,
            "stall_rounds": 12,
            "stop_on_first_pass": False,
        }
    raise ValueError(f"Unknown R2 arm: {arm}")


def _summarize_group(trials: list[dict[str, Any]], arms: tuple[str, ...]) -> dict[str, Any]:
    by_arm: dict[str, Any] = {}
    for arm in arms:
        ts = [t for t in trials if t["arm"] == arm]
        n = len(ts)
        if not n:
            continue
        ind_pass = sum(1 for t in ts if t["independent_verdict"] == "PASS")
        false_pass = sum(1 for t in ts if t["verdict"] == "PASS" and t["independent_verdict"] != "PASS")
        false_rej = sum(1 for t in ts if t["verdict"] != "PASS" and t["independent_verdict"] == "PASS")
        unm = sum(1 for t in ts if t["independent_verdict"] == "UNMEASURED")
        timeouts = sum(1 for t in ts if t["timed_out"] or t["cpu_exceeded"])
        fails = sum(1 for t in ts if t["independent_verdict"] == "FAIL")
        pass_lens = [t["total_track_length_mil"] for t in ts if t["independent_verdict"] == "PASS" and t["total_track_length_mil"] is not None]
        pass_vias = [t["via_count"] for t in ts if t["independent_verdict"] == "PASS" and t["via_count"] is not None]
        by_arm[arm] = {
            "trials": n,
            "independent_passed": ind_pass,
            "independent_pass_rate": round(ind_pass / n, 4),
            "false_passes": false_pass,
            "false_rejects": false_rej,
            "unmeasured": unm,
            "timeouts_or_budget_kills": timeouts,
            "failed": fails,
            "total_cpu_s": round(sum(t["cpu_s"] for t in ts), 4),
            "total_wall_s": round(sum(t["wall_s"] for t in ts), 4),
            "avg_attempts": round(sum(t["attempts"] for t in ts) / n, 2),
            "avg_track_length_passed_mil": round(sum(pass_lens) / len(pass_lens), 2) if pass_lens else None,
            "avg_vias_passed": round(sum(pass_vias) / len(pass_vias), 2) if pass_vias else None,
        }

    # Matched-pair comparison ONLY where BOTH arms independently passed!
    pairs_out: dict[str, Any] = {}
    idx = {(t["task"], t["seed"], t["arm"]): t for t in trials}
    keys = sorted({(t["task"], t["seed"]) for t in trials})
    for a1, a2 in [
        ("A0_single_ref", "B_multi_seed"),
        ("A0_single_ref", "C_guided_preset"),
        ("A_first_pass", "B_multi_seed"),
        ("A_first_pass", "C_guided_preset"),
        ("B_multi_seed", "C_guided_preset"),
    ]:
        if a1 not in by_arm or a2 not in by_arm:
            continue
        matched: list[tuple[dict[str, Any], dict[str, Any]]] = []
        excluded: list[dict[str, Any]] = []
        for tk, sd in keys:
            t1, t2 = idx.get((tk, sd, a1)), idx.get((tk, sd, a2))
            if t1 is None or t2 is None:
                continue
            if t1["independent_verdict"] == "PASS" and t2["independent_verdict"] == "PASS":
                matched.append((t1, t2))
            else:
                excluded.append({"task": tk, "seed": sd, a1: t1["independent_verdict"], a2: t2["independent_verdict"]})
        if matched:
            l1 = sum(x["total_track_length_mil"] for x, _ in matched) / len(matched)
            l2 = sum(y["total_track_length_mil"] for _, y in matched) / len(matched)
            delta_mil = round(l2 - l1, 2)
            delta_pct = round((l2 - l1) / l1 * 100.0, 2) if l1 > 0 else 0.0
            c1 = sum(x["cpu_s"] for x, _ in matched)
            c2 = sum(y["cpu_s"] for _, y in matched)
            cpu_delta_s = round(c2 - c1, 4)
            cpu_delta_pct = round((c2 - c1) / c1 * 100.0, 2) if c1 > 0 else 0.0
            cpu_rel_diff = round(abs(c2 - c1) / max(c1, c2, 1e-9), 4)
            wp_pairs = [
                (x["worst_path"], y["worst_path"])
                for x, y in matched
                if isinstance(x.get("worst_path"), (int, float)) and isinstance(y.get("worst_path"), (int, float))
            ]
            wp_cmp = None
            if wp_pairs:
                w1 = sum(a for a, _ in wp_pairs) / len(wp_pairs)
                w2 = sum(b for _, b in wp_pairs) / len(wp_pairs)
                wp_cmp = {
                    "paired_count": len(wp_pairs),
                    f"{a1}_avg_worst_path_mil": round(w1, 2),
                    f"{a2}_avg_worst_path_mil": round(w2, 2),
                    "worst_path_delta_pct": round((w2 - w1) / w1 * 100.0, 2) if w1 > 0 else 0.0,
                }
            pairs_out[f"{a1}__vs__{a2}"] = {
                "matched_pairs": len(matched),
                "excluded_pairs": excluded,
                "wirelength_comparison": {
                    f"{a1}_avg_len_mil": round(l1, 2),
                    f"{a2}_avg_len_mil": round(l2, 2),
                    "wirelength_delta_mil": delta_mil,
                    "wirelength_delta_pct": delta_pct,
                    f"{a2}_strictly_shorter": sum(1 for x, y in matched if y["total_track_length_mil"] + 5.0 < x["total_track_length_mil"]),
                    f"{a1}_strictly_shorter": sum(1 for x, y in matched if x["total_track_length_mil"] + 5.0 < y["total_track_length_mil"]),
                },
                "cpu_comparison": {
                    f"{a1}_total_cpu_s": round(c1, 4),
                    f"{a2}_total_cpu_s": round(c2, 4),
                    "cpu_delta_s": cpu_delta_s,
                    "cpu_delta_pct": cpu_delta_pct,
                    "cpu_rel_diff": cpu_rel_diff,
                    "approx_equal_cpu_within_5pct": cpu_rel_diff <= APPROX_EQUAL_CPU_REL_TOL,
                },
                "worst_path_comparison": wp_cmp,
                f"{a1}_avg_len_mil": round(l1, 2),
                f"{a2}_avg_len_mil": round(l2, 2),
                "len_delta_pct": delta_pct,
                f"{a2}_strictly_shorter": sum(1 for x, y in matched if y["total_track_length_mil"] + 5.0 < x["total_track_length_mil"]),
                f"{a1}_strictly_shorter": sum(1 for x, y in matched if x["total_track_length_mil"] + 5.0 < y["total_track_length_mil"]),
                f"{a1}_total_cpu_s": round(c1, 4),
                f"{a2}_total_cpu_s": round(c2, 4),
                "cpu_rel_diff": cpu_rel_diff,
                "approx_equal_cpu_within_5pct": cpu_rel_diff <= APPROX_EQUAL_CPU_REL_TOL,
            }
        else:
            pairs_out[f"{a1}__vs__{a2}"] = {"matched_pairs": 0, "excluded_pairs": excluded}

    # Per-task common-budget cutoff (NEVER crush a complex 4L/6L board with a 2L board's CPU!)
    cutoffs_by_task: dict[str, float] = {}
    for tk in sorted({str(t["task"]) for t in trials}):
        bc_cpus = [
            float(t["cpu_s"])
            for t in trials
            if str(t["task"]) == tk and t["arm"] in {"B_multi_seed", "C_guided_preset"} and float(t.get("cpu_s", 0.0)) > 0
        ]
        pool = bc_cpus or [float(t["cpu_s"]) for t in trials if str(t["task"]) == tk and float(t.get("cpu_s", 0.0)) > 0]
        if pool:
            cutoffs_by_task[tk] = min(pool)

    return {
        "summary_by_arm": by_arm,
        "matched_pairs": pairs_out,
        "common_budget_recompute": (
            recompute_anytime_at_budget(trials, common_cpu_budget_by_task=cutoffs_by_task) if cutoffs_by_task else None
        ),
    }


def _classify_task_provenance(task: dict[str, Any]) -> dict[str, Any]:
    tid = str(task["id"])
    group = str(task.get("group", "public"))
    proj_str = str(task.get("project_path", ""))
    combined = f"{tid} {proj_str}".lower()
    if "prior_w5_exposure" in task:
        exposed = bool(task["prior_w5_exposure"])
    else:
        exposed = any(tok in combined for tok in PRIOR_W5_EXPOSED_TOKENS)
    return {
        "task_id": tid,
        "group": group,
        "prior_w5_exposure": exposed,
        "unseen_holdout_verified": bool(group != "public" and not exposed),
        "exposure_note": (
            "DISCLOSED: This board was previously used in prior W5 75-trial benchmark / repo examples and is NOT a brand-new unseen holdout."
            if exposed
            else "Fresh unseen board constructed exclusively for this R2 holdout evaluation (zero prior W5 tuning exposure)."
        ),
    }


def build_fresh_r2_holdout_boards(work_dir: Path) -> list[dict[str, Any]]:
    """Build genuinely fresh unseen 4-layer holdout boards with zero prior W5 benchmark exposure."""
    work_dir = Path(work_dir).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    specs = [
        (
            "H3_fresh_rs485_node_4l",
            {
                "schema": "agent-eda-flow/sch-spec/v1",
                "board_name": "H3_Fresh_RS485_Node_4L",
                "board": {"width_mil": 2400, "height_mil": 1500, "layers": 4, "stackup": "JLC04161H-7628"},
                "sheets": ["01_RS485_Node"],
                "blocks": [{"id": "blk_bus", "title": "RS485 Transceiver Node", "sheet": 1}],
                "parts": [
                    {"id": "R1", "lcsc": "C17414", "value": "120R", "footprint": "R0603", "sheet": 1, "block": "blk_bus", "pins": {"1": "BUS_A", "2": "BUS_B"}},
                    {"id": "R2", "lcsc": "C17414", "value": "10k", "footprint": "R0603", "sheet": 1, "block": "blk_bus", "pins": {"1": "VCC3V3", "2": "BUS_A"}},
                    {"id": "R3", "lcsc": "C17414", "value": "10k", "footprint": "R0603", "sheet": 1, "block": "blk_bus", "pins": {"1": "BUS_B", "2": "GND"}},
                    {"id": "R4", "lcsc": "C17414", "value": "1k", "footprint": "R0603", "sheet": 1, "block": "blk_bus", "pins": {"1": "VCC3V3", "2": "TX_DRV"}},
                    {"id": "R5", "lcsc": "C17414", "value": "1k", "footprint": "R0603", "sheet": 1, "block": "blk_bus", "pins": {"1": "TX_DRV", "2": "GND"}},
                    {"id": "C1", "lcsc": "C14663", "value": "100nF", "footprint": "C0603", "sheet": 1, "block": "blk_bus", "pins": {"1": "VCC3V3", "2": "GND"}},
                    {"id": "C2", "lcsc": "C14663", "value": "100nF", "footprint": "C0603", "sheet": 1, "block": "blk_bus", "pins": {"1": "VCC3V3", "2": "GND"}},
                ],
            },
        ),
        (
            "H4_fresh_buck_monitor_4l",
            {
                "schema": "agent-eda-flow/sch-spec/v1",
                "board_name": "H4_Fresh_Buck_Monitor_4L",
                "board": {"width_mil": 2400, "height_mil": 1500, "layers": 4, "stackup": "JLC04161H-7628"},
                "sheets": ["01_Buck_Monitor"],
                "blocks": [{"id": "blk_mon", "title": "Buck Sense Monitor", "sheet": 1}],
                "parts": [
                    {"id": "R10", "lcsc": "C17414", "value": "47k", "footprint": "R0603", "sheet": 1, "block": "blk_mon", "pins": {"1": "VIN_12V", "2": "FB_MON"}},
                    {"id": "R11", "lcsc": "C17414", "value": "10k", "footprint": "R0603", "sheet": 1, "block": "blk_mon", "pins": {"1": "FB_MON", "2": "GND"}},
                    {"id": "R12", "lcsc": "C17414", "value": "10k", "footprint": "R0603", "sheet": 1, "block": "blk_mon", "pins": {"1": "VIN_12V", "2": "PGOOD_SENSE"}},
                    {"id": "R13", "lcsc": "C17414", "value": "10k", "footprint": "R0603", "sheet": 1, "block": "blk_mon", "pins": {"1": "PGOOD_SENSE", "2": "GND"}},
                    {"id": "C10", "lcsc": "C14663", "value": "100nF", "footprint": "C0603", "sheet": 1, "block": "blk_mon", "pins": {"1": "VIN_12V", "2": "GND"}},
                    {"id": "C11", "lcsc": "C14663", "value": "10nF", "footprint": "C0603", "sheet": 1, "block": "blk_mon", "pins": {"1": "FB_MON", "2": "GND"}},
                ],
            },
        ),
    ]
    tasks: list[dict[str, Any]] = []
    for tid, spec in specs:
        out_dir = work_dir / tid
        if out_dir.exists():
            shutil.rmtree(out_dir)
        res = build_schematic_from_spec(spec, out_dir, use_client_lib=False)
        if not res.get("ok"):
            raise RuntimeError(f"Failed to build fresh R2 holdout '{tid}': {res}")
        tasks.append(
            {
                "id": tid,
                "group": "held_out",
                "project_path": str(out_dir),
                "stackup": "JLC04161H-7628",
                "auto_resize_board": True,
                "wall_budget_s": 14.0,
                "cpu_budget_s": 14.0,
                "prior_w5_exposure": False,
            }
        )
    return tasks


def run_equal_budget_benchmark(
    tasks: list[dict[str, Any]],
    *,
    work_root: Path,
    seeds: tuple[int, ...] = (42, 43, 44),
    arms: tuple[str, ...] = ("A0_single_ref", "A_first_pass", "B_multi_seed", "C_guided_preset"),
    python_exe: str | None = None,
) -> dict[str, Any]:
    """Run interleaved equal-budget R2 benchmark across public & held-out boards in metered subprocesses."""
    work_root.mkdir(parents=True, exist_ok=True)
    trials_dir = work_root / "trials"
    trials_dir.mkdir(exist_ok=True)
    py = python_exe or sys.executable
    repo_src = str(Path(__file__).resolve().parent.parent)

    trials: list[dict[str, Any]] = []
    task_provenance: dict[str, dict[str, Any]] = {}
    # Interleave arms per (task, seed) to neutralize host thermal/cache drift
    for task in tasks:
        tid = str(task["id"])
        task_provenance[tid] = _classify_task_provenance(task)
        group = str(task.get("group", "public"))
        proj = Path(task["project_path"]).resolve()
        proj_sha = digest(project_files(proj))
        wall_cap = float(task.get("wall_budget_s", 15.0))
        cpu_cap = float(task.get("cpu_budget_s", wall_cap))
        vplan = load_verification_plan(task.get("verification_plan")) if task.get("verification_plan") else None

        for sd in seeds:
            for arm in arms:
                tdir = trials_dir / f"{tid}__s{sd}__{arm}"
                if tdir.exists():
                    shutil.rmtree(tdir)
                tdir.mkdir(parents=True)
                out_board = tdir / "board_out"
                cfg_file = tdir / "worker_cfg.json"
                res_file = tdir / "worker_res.json"
                ru_file = tdir / "rusage.json"

                acfg = _arm_config(arm)
                inner_wall = max(0.5, min(wall_cap * 0.70, wall_cap - 2.5))
                inner_cpu = max(0.5, min(cpu_cap * 0.70, cpu_cap - 2.5))
                worker_payload = {
                    "project_path": str(proj),
                    "out_path": str(out_board),
                    "stackup_code": task.get("stackup"),
                    "board_plan_path": str(Path(task["board_plan"]).resolve()) if task.get("board_plan") else None,
                    "verification_plan": vplan,
                    "seed": int(sd),
                    "strategies": acfg["strategies"],
                    "max_rounds": acfg["max_rounds"],
                    "stall_rounds": acfg["stall_rounds"],
                    "stop_on_first_pass": acfg["stop_on_first_pass"],
                    "max_wall_seconds": inner_wall,
                    "max_cpu_seconds": inner_cpu,
                    "auto_resize_board": bool(task.get("auto_resize_board", True)),
                    "track_anytime_replay": arm in {"B_multi_seed", "C_guided_preset"},
                    "result_file": str(res_file),
                    "rusage_file": str(ru_file),
                }
                cfg_file.write_text(json.dumps(worker_payload, indent=2, ensure_ascii=False), encoding="utf-8")

                env = {"AGENT_EDA_OFFLINE": "1", "PYTHONPATH": repo_src}
                meter = run_metered_subprocess(
                    [py, "-m", "agent_eda_flow.equal_budget_bench", "--worker", str(cfg_file)],
                    wall_budget_s=wall_cap,
                    cpu_budget_s=cpu_cap,
                    env=env,
                    rusage_file=ru_file,
                )

                opt_res: dict[str, Any] = {}
                if res_file.is_file():
                    try:
                        opt_res = json.loads(res_file.read_text(encoding="utf-8"))
                    except Exception:
                        opt_res = {}

                # Independent verification strictly from disk (even if worker failed/timed out/wrote nothing!)
                indep = verify_candidate_independently(out_board, baseline_dir=proj, vplan=vplan)

                opt_verdict = str(opt_res.get("verdict") or "FAIL")
                if meter["timed_out"]:
                    stop_r = "WALL_BUDGET_EXHAUSTED"
                elif meter["cpu_exceeded"]:
                    stop_r = "CPU_BUDGET_EXHAUSTED"
                elif meter["returncode"] != 0 and not opt_res:
                    stop_r = meter["stop_reason"]
                else:
                    stop_r = str(opt_res.get("stop_reason") or meter["stop_reason"])

                cands_compact = [
                    {
                        "round": c.get("round"),
                        "strategy": c.get("strategy"),
                        "seed": c.get("seed"),
                        "compute_s": c.get("compute_s"),
                        "cum_wall_s": c.get("cum_wall_s"),
                        "cum_proc_cpu_s": c.get("cum_proc_cpu_s"),
                        "cum_tree_cpu_s": c.get("cum_tree_cpu_s"),
                        "replay_verified": c.get("replay_verified"),
                        "replay_completed_tree_cpu_s": c.get("replay_completed_tree_cpu_s"),
                        "duplicate_geometry": c.get("duplicate_geometry", False),
                        "decision": c.get("decision"),
                        "reason": c.get("reason"),
                        "metrics": {
                            "passed": (c.get("metrics") or {}).get("passed"),
                            "verdict": (c.get("metrics") or {}).get("verdict"),
                            "total_track_length_mil": (c.get("metrics") or {}).get("total_track_length_mil"),
                            "hard_errors": (c.get("metrics") or {}).get("hard_errors"),
                            "geometry_sha256": (c.get("metrics") or {}).get("geometry_sha256"),
                        }
                        if c.get("metrics")
                        else None,
                    }
                    for c in (opt_res.get("candidates") or [])
                ]

                trials.append(
                    {
                        "task": tid,
                        "group": group,
                        "input_sha256": proj_sha,
                        "seed": int(sd),
                        "arm": arm,
                        "attempts": len(cands_compact),
                        "cpu_s": meter["cpu_s"],
                        "wall_s": meter["wall_s"],
                        "cpu_budget_s": cpu_cap,
                        "wall_budget_s": wall_cap,
                        "timed_out": meter["timed_out"],
                        "cpu_exceeded": meter["cpu_exceeded"],
                        "metering_method": meter["metering_method"],
                        "metering_complete": meter["metering_complete"],
                        "total_processes": meter["total_processes"],
                        "stop_reason": stop_r,
                        "selected": opt_res.get("selected_strategy"),
                        "verdict": opt_verdict,
                        "independent_verdict": indep["independent_verdict"],
                        "independent_copper_connected": indep["independent_copper_connected"],
                        "fab_scope": "internal_eprj3_plus_lvs_only (W3_native_unmeasured_in_offline_r2)",
                        "manual_actions": 0,
                        "worst_path": indep["worst_path_mil"],
                        "total_track_length_mil": indep["total_track_length_mil"],
                        "via_count": indep["via_count"],
                        "unrouted_nets": indep["unrouted_nets"],
                        "error_codes": indep["error_codes"],
                        "artifact_hash": indep["artifact_hash"],
                        "geometry_version": indep["geometry_version"],
                        "geometry_sha256": indep["geometry_sha256"],
                        "candidates": cands_compact,
                    }
                )

    public_trials = [t for t in trials if t["group"] == "public"]
    held_out_trials = [t for t in trials if t["group"] != "public"]

    false_passes_total = sum(1 for t in trials if t["verdict"] == "PASS" and t["independent_verdict"] != "PASS")
    return {
        "schema": BENCHMARK_SCHEMA,
        "geometry_version": GEOMETRY_FINGERPRINT_VERSION,
        "approx_equal_cpu_rel_tol": APPROX_EQUAL_CPU_REL_TOL,
        "primary_metric_protocol": dict(FROZEN_PRIMARY_METRIC_PROTOCOL),
        "task_provenance": task_provenance,
        "total_trials": len(trials),
        "public_trials_count": len(public_trials),
        "held_out_trials_count": len(held_out_trials),
        "false_passes_total": false_passes_total,
        "fixed_preset_disclaimer": "Arm C uses fixed grid/seed/stitch presets only; LLM Agent decision gain (Arm D) is not evaluated here.",
        "public_summary": _summarize_group(public_trials, arms) if public_trials else None,
        "held_out_summary": _summarize_group(held_out_trials, arms) if held_out_trials else None,
        "trials": trials,
    }


# ---------------------------------------------------------------------------
# Subprocess Worker Entrypoint (Unified Process-Tree CPU + POSIX Heartbeat)
# ---------------------------------------------------------------------------


def _run_worker(cfg_path: Path) -> int:
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    ru_path = Path(cfg["rusage_file"])
    res_path = Path(cfg["result_file"])

    inner_job_handle: int | None = None
    if sys.platform == "win32":
        jh = _kernel32.CreateJobObjectW(None, None)
        if jh:
            if _kernel32.AssignProcessToJobObject(int(jh), _kernel32.GetCurrentProcess()):
                inner_job_handle = int(jh)
            else:
                _kernel32.CloseHandle(int(jh))

    def _current_tree_cpu_s() -> float:
        if sys.platform == "win32" and inner_job_handle is not None:
            c_s, _ = _query_win32_job_cpu_seconds(inner_job_handle)
            if c_s is not None:
                return c_s
        if sys.platform != "win32":
            import resource

            r_self = resource.getrusage(resource.RUSAGE_SELF)
            r_child = resource.getrusage(resource.RUSAGE_CHILDREN)
            ru_cpu = (r_self.ru_utime + r_self.ru_stime) + (r_child.ru_utime + r_child.ru_stime)
            proc_cpu, _ = _sample_posix_proc_tree_cpu(os.getpid())
            return max(ru_cpu, proc_cpu or 0.0)
        return time.process_time()

    def _dump_rusage() -> None:
        if sys.platform != "win32":
            cpu_s = _current_tree_cpu_s()
            tmp = ru_path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"cpu_s": round(cpu_s, 6)}), encoding="utf-8")
            os.replace(tmp, ru_path)

    stop_hb = threading.Event()
    hb_thread: threading.Thread | None = None
    if sys.platform != "win32":
        def _hb_loop() -> None:
            while not stop_hb.wait(0.05):
                try:
                    _dump_rusage()
                except Exception:
                    pass

        _dump_rusage()
        hb_thread = threading.Thread(target=_hb_loop, daemon=True)
        hb_thread.start()

    try:
        res = optimize_board_candidates(
            Path(cfg["project_path"]),
            out_path=Path(cfg["out_path"]),
            stackup_code=cfg.get("stackup_code"),
            board_plan_path=Path(cfg["board_plan_path"]) if cfg.get("board_plan_path") else None,
            verification_plan=cfg.get("verification_plan"),
            seed=int(cfg["seed"]),
            strategies=cfg["strategies"],
            max_rounds=int(cfg["max_rounds"]),
            stall_rounds=int(cfg["stall_rounds"]),
            max_wall_seconds=float(cfg["max_wall_seconds"]),
            max_cpu_seconds=float(cfg["max_cpu_seconds"]),
            stop_on_first_pass=bool(cfg.get("stop_on_first_pass", False)),
            auto_resize_board=bool(cfg.get("auto_resize_board", True)),
            tree_cpu_clock=_current_tree_cpu_s,
            track_anytime_replay=bool(cfg.get("track_anytime_replay", False)),
        )
        _dump_rusage()
        res_path.write_text(json.dumps(res, ensure_ascii=False, default=str), encoding="utf-8")
        return 0
    except Exception as exc:
        _dump_rusage()
        res_path.write_text(
            json.dumps({"verdict": "FAIL", "stop_reason": f"WORKER_EXCEPTION:{type(exc).__name__}:{exc}"}),
            encoding="utf-8",
        )
        return 1
    finally:
        stop_hb.set()
        if hb_thread is not None:
            hb_thread.join(timeout=0.5)
        if inner_job_handle is not None:
            _kernel32.CloseHandle(inner_job_handle)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="R2 Equal-Budget Benchmark Worker")
    parser.add_argument("--worker", type=Path, required=True)
    args = parser.parse_args(argv)
    return _run_worker(args.worker)


if __name__ == "__main__":
    raise SystemExit(main())
