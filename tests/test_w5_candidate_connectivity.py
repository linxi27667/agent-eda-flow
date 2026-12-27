"""W5 Candidate Disk-Copper Connectivity Regression Suite (Control / Open / Repair & Boundaries).

Self-contained tests verifying that W5 candidate measurement, lexicographic ranking, replay,
CLI and MCP always verify true physical disk copper connectivity against frozen baseline
endpoints — never trusting lying router reports, track-existence heuristics, GND exemptions,
or the >20-track pre-layout heuristic in `pcb_audit`.
"""

from __future__ import annotations

import copy
import json
import math
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from agent_eda_flow import candidate_optimizer
from agent_eda_flow.candidate_optimizer import (
    VERIFICATION_PLAN_SCHEMA,
    _required_nets_from_pcb,
    compare_candidates,
    measure_board_candidate,
    optimize_board_candidates,
)
from agent_eda_flow.cli import main as cli_main
from agent_eda_flow.eprj3_bridge import get_vendor_eprj3_root
from agent_eda_flow.eprj3_parser import load_project_docs, parse_pcb_from_docs
from agent_eda_flow.mcp_server import dispatch_tool
from agent_eda_flow.pcb_audit import audit_pcb_file
from agent_eda_flow.tapeout_signoff import run_tapeout_signoff_file

REPO_ROOT = Path(__file__).resolve().parent.parent
CASE1_BOARD = REPO_ROOT / "examples" / "case1-555-typec-breath-led" / "board_eprj3"


# ---------------------------------------------------------------------------
# Self-contained `.epcb2` mutation helpers (zero dependency on external temp dirs)
# ---------------------------------------------------------------------------


def _split_epcb_record(line: str) -> tuple[dict[str, Any], dict[str, Any], str] | None:
    if "||" not in line:
        return None
    head_s, rest = line.split("||", 1)
    trail = "|" if rest.endswith("|") else ""
    body_s = rest[:-1] if trail else rest
    if not body_s.strip():
        return None
    return json.loads(head_s), json.loads(body_s), trail


def _fmt_epcb_record(head: dict[str, Any], body: dict[str, Any], trail: str) -> str:
    return json.dumps(head, separators=(",", ":")) + "||" + json.dumps(body, separators=(",", ":")) + trail


def _strip_pours(proj_dir: Path) -> None:
    pcb_file = next(proj_dir.rglob("*.epcb2"))
    kept = []
    for ln in pcb_file.read_text(encoding="utf-8").splitlines():
        rec = _split_epcb_record(ln)
        if rec and rec[0].get("type") in {"POUR", "POURED"}:
            continue
        kept.append(ln)
    pcb_file.write_text("\n".join(kept) + "\n", encoding="utf-8")


def _max_ticket(lines: list[str]) -> int:
    hi = 0
    for ln in lines:
        rec = _split_epcb_record(ln)
        if rec:
            hi = max(hi, int(rec[0].get("ticket") or 0))
    return hi


def _shorten_longest_track(proj_dir: Path, target_net: str, delta_mil: float = 70.9) -> dict[str, Any]:
    pcb_file = next(proj_dir.rglob("*.epcb2"))
    lines = pcb_file.read_text(encoding="utf-8").splitlines()
    best_idx = -1
    best_len = -1.0
    for idx, ln in enumerate(lines):
        rec = _split_epcb_record(ln)
        if rec and rec[0].get("type") == "LINE" and rec[1].get("netName") == target_net:
            obj = rec[1]
            seg_len = math.hypot(obj["endX"] - obj["startX"], obj["endY"] - obj["startY"])
            if seg_len > best_len:
                best_len = seg_len
                best_idx = idx
    assert best_idx >= 0 and best_len > delta_mil + 5.0
    rec = _split_epcb_record(lines[best_idx])
    assert rec is not None
    head, obj, trail = rec
    dx, dy = obj["endX"] - obj["startX"], obj["endY"] - obj["startY"]
    ux, uy = dx / best_len, dy / best_len
    old = dict(obj)
    obj["endX"] = round(obj["endX"] - ux * delta_mil, 3)
    obj["endY"] = round(obj["endY"] - uy * delta_mil, 3)
    lines[best_idx] = _fmt_epcb_record(head, obj, trail)
    pcb_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"old": old, "new": obj}


def _split_track_with_mid_gap(proj_dir: Path, target_net: str, gap_mil: float = 20.0) -> dict[str, Any]:
    pcb_file = next(proj_dir.rglob("*.epcb2"))
    lines = pcb_file.read_text(encoding="utf-8").splitlines()
    hi_ticket = _max_ticket(lines)
    best_idx = -1
    best_len = -1.0
    for idx, ln in enumerate(lines):
        rec = _split_epcb_record(ln)
        if rec and rec[0].get("type") == "LINE" and rec[1].get("netName") == target_net:
            obj = rec[1]
            seg_len = math.hypot(obj["endX"] - obj["startX"], obj["endY"] - obj["startY"])
            if seg_len > best_len:
                best_len = seg_len
                best_idx = idx
    assert best_idx >= 0 and best_len >= gap_mil + 10.0
    rec = _split_epcb_record(lines[best_idx])
    assert rec is not None
    head, obj, trail = rec
    dx, dy = obj["endX"] - obj["startX"], obj["endY"] - obj["startY"]
    ux, uy = dx / best_len, dy / best_len
    mx, my = (obj["startX"] + obj["endX"]) / 2.0, (obj["startY"] + obj["endY"]) / 2.0
    half = gap_mil / 2.0
    obj1 = dict(obj, endX=round(mx - ux * half, 3), endY=round(my - uy * half, 3))
    obj2 = dict(obj, startX=round(mx + ux * half, 3), startY=round(my + uy * half, 3))
    head2 = dict(head, id=f"{head['id']}_split2", ticket=hi_ticket + 10)
    lines[best_idx : best_idx + 1] = [_fmt_epcb_record(head, obj1, trail), _fmt_epcb_record(head2, obj2, trail)]
    pcb_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"old": obj, "part1": obj1, "part2": obj2}


def _pad_track_count_to(proj_dir: Path, target_tracks: int, donor_net: str) -> None:
    """Subdivide an existing connected track on `donor_net` (zero geometry change) to hit exact track count."""
    pcb_file = next(proj_dir.rglob("*.epcb2"))
    lines = pcb_file.read_text(encoding="utf-8").splitlines()
    cur_tracks = sum(1 for ln in lines if (r := _split_epcb_record(ln)) and r[0].get("type") == "LINE")
    need = target_tracks - cur_tracks
    assert need >= 0, f"Board already has {cur_tracks} > {target_tracks} tracks"
    if need == 0:
        return
    hi_ticket = _max_ticket(lines)
    donor_idx = next(
        idx
        for idx, ln in enumerate(lines)
        if (r := _split_epcb_record(ln)) and r[0].get("type") == "LINE" and r[1].get("netName") == donor_net
    )
    rec = _split_epcb_record(lines[donor_idx])
    assert rec is not None
    head, obj, trail = rec
    n_pieces = need + 1
    repl: list[str] = []
    for k in range(n_pieces):
        t0, t1 = k / n_pieces, (k + 1) / n_pieces
        seg = dict(
            obj,
            startX=round(obj["startX"] + (obj["endX"] - obj["startX"]) * t0, 3),
            startY=round(obj["startY"] + (obj["endY"] - obj["startY"]) * t0, 3),
            endX=round(obj["startX"] + (obj["endX"] - obj["startX"]) * t1, 3),
            endY=round(obj["startY"] + (obj["endY"] - obj["startY"]) * t1, 3),
        )
        h = head if k == 0 else dict(head, id=f"{head['id']}_sub{k}", ticket=hi_ticket + 10 + k)
        repl.append(_fmt_epcb_record(h, seg, trail))
    lines[donor_idx : donor_idx + 1] = repl
    pcb_file.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _build_blink_triplet(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    """Build fresh blink seed + routed control (0 pours) + broken LED_A open + restored repair."""
    seed_dir = tmp_path / "blink_seed"
    blink_json = get_vendor_eprj3_root() / "test" / "fixtures" / "blink.json"
    subprocess.run(
        ["node", str(get_vendor_eprj3_root() / "scripts" / "build.js"), "--design", str(blink_json), "--dir", str(seed_dir)],
        check=True,
        capture_output=True,
        text=True,
    )
    routed_dir = tmp_path / "blink_routed"
    opt = optimize_board_candidates(
        seed_dir,
        out_path=routed_dir,
        stackup_code="JLC-2L-1.6MM",
        grid_mil=12.0,
        seed=46,
        strategies=[{"id": "S", "grid_scale": 1.0, "seed_offset": 0, "with_ground_stitch": True}],
        max_rounds=0,
    )
    assert opt["verdict"] == "PASS"

    ctrl_dir = tmp_path / "blink_control"
    shutil.copytree(routed_dir, ctrl_dir)
    _strip_pours(ctrl_dir)

    open_dir = tmp_path / "blink_open"
    shutil.copytree(ctrl_dir, open_dir)
    _shorten_longest_track(open_dir, "LED_A", delta_mil=70.9)

    repair_dir = tmp_path / "blink_repair"
    shutil.copytree(ctrl_dir, repair_dir)
    return seed_dir, ctrl_dir, open_dir, repair_dir


def _blink_plan() -> dict[str, Any]:
    return {
        "schema": VERIFICATION_PLAN_SCHEMA,
        "source": "independent-test",
        "immutable": {"preserve_outline": False},
        "paths": [{"id": "required_p", "net": "LED_A", "max_length_mil": 500.0, "limit_source": "QA fixture"}],
    }


# ---------------------------------------------------------------------------
# 1. Core Blink Triplet (Control / Open / Repair) — Small Board, 0 Pours
# ---------------------------------------------------------------------------


def test_w5_blink_control_open_repair_no_pour_rejects_broken_candidate(tmp_path):
    _seed_dir, ctrl_dir, open_dir, repair_dir = _build_blink_triplet(tmp_path)
    base_pcb = parse_pcb_from_docs(load_project_docs(ctrl_dir))
    assert len(base_pcb.tracks) <= 20 and len(base_pcb.pours) == 0
    req_nets = _required_nets_from_pcb(base_pcb)
    vplan = _blink_plan()

    m_ctrl = measure_board_candidate(ctrl_dir, baseline_pcb=base_pcb, frozen_required_nets=req_nets, vplan=vplan)
    m_open = measure_board_candidate(open_dir, baseline_pcb=base_pcb, frozen_required_nets=req_nets, vplan=vplan)
    m_rep = measure_board_candidate(repair_dir, baseline_pcb=base_pcb, frozen_required_nets=req_nets, vplan=vplan)

    # Normal control: verified connected PASS, matches independent LVS
    assert m_ctrl["verdict"] == "PASS" and m_ctrl["passed"] is True
    assert m_ctrl["connectivity_verified"] is True
    assert m_ctrl["unrouted_count"] == 0 and m_ctrl["copper_open_nets"] == []
    assert m_ctrl["paths"][0]["status"] == "PASS"
    assert run_tapeout_signoff_file(ctrl_dir, lvs_only=True)["verdict"] == "PASS"

    # Broken LED_A: shorter total track length MUST FAIL, never beat control!
    assert m_open["total_track_length_mil"] < m_ctrl["total_track_length_mil"] - 50.0
    assert m_open["verdict"] == "FAIL" and m_open["passed"] is False and m_open["hard_constraints_passed"] is False
    assert m_open["unrouted_count"] == 1 and m_open["unrouted_required_nets"] == ["LED_A"]
    assert m_open["copper_open_nets"] == ["LED_A"]
    assert len(m_open["copper_open_details"]) == 1
    assert m_open["copper_open_details"][0]["net"] == "LED_A"
    assert m_open["copper_open_details"][0]["islands"] == 2
    assert len(m_open["copper_open_details"][0]["endpoint_groups"]) == 2
    assert m_open["paths"][0]["status"] == "FAIL"
    assert m_open["paths"][0]["reason"] == "PATH_NET_OPEN"
    assert {"COPPER_OPEN", "P0_UNROUTED_NET", "PATH_NET_OPEN"}.issubset(set(m_open["hard_error_codes"]))

    cmp_open = compare_candidates(m_ctrl, m_open)
    assert cmp_open["better"] is False
    assert cmp_open["decision"] == "REJECT"
    assert cmp_open["reason"] == "REGRESSED_HARD_CONSTRAINT"
    assert cmp_open["deliverable"] is False
    assert run_tapeout_signoff_file(open_dir, lvs_only=True)["verdict"] == "FAIL"

    # Restored repair matches control and passes cleanly
    assert m_rep["verdict"] == "PASS" and m_rep["passed"] is True
    assert m_rep["unrouted_count"] == 0 and m_rep["paths"][0]["status"] == "PASS"
    cmp_rep = compare_candidates(m_ctrl, m_rep)
    assert cmp_rep["better"] is False and cmp_rep["decision"] == "KEEP_BASELINE" and cmp_rep["deliverable"] is True
    assert run_tapeout_signoff_file(repair_dir, lvs_only=True)["verdict"] == "PASS"


# ---------------------------------------------------------------------------
# 2. Lying Router Report + End-to-End Optimizer CLI & MCP Parity
# ---------------------------------------------------------------------------


def test_w5_lying_router_report_and_optimizer_cli_mcp_reject_broken_candidate(tmp_path, capsys, monkeypatch):
    seed_dir, ctrl_dir, open_dir, _repair_dir = _build_blink_triplet(tmp_path)
    base_pcb = parse_pcb_from_docs(load_project_docs(ctrl_dir))
    req_nets = _required_nets_from_pcb(base_pcb)
    vplan = _blink_plan()

    # Direct measurement with lying routing report `unrouted: []` MUST still FAIL and flag contradiction
    m_lying = measure_board_candidate(
        open_dir,
        baseline_pcb=base_pcb,
        frozen_required_nets=req_nets,
        vplan=vplan,
        layout_res={"routing": {"unrouted": []}},
    )
    assert m_lying["verdict"] == "FAIL" and m_lying["unrouted_required_nets"] == ["LED_A"]
    assert m_lying["paths"][0]["status"] == "FAIL"
    assert "LED_A" in m_lying["routing_report_contradiction"]

    # End-to-end CLI & MCP: Round 0 returns valid `ctrl_dir`; Round 1 returns shorter broken `open_dir`
    # with lying `unrouted: []`. Optimizer MUST reject Round 1 and deliver Round 0!
    def _fake_layout_round0_ok_round1_broken(project_path, *, out_path, seed=42, **kwargs):
        src_pick = ctrl_dir if seed == 46 else open_dir
        if Path(out_path).exists():
            shutil.rmtree(out_path)
        shutil.copytree(src_pick, out_path)
        return {"ok": True, "routing": {"unrouted": []}, "signoff": {"netcheck_ok": True}}

    monkeypatch.setattr(candidate_optimizer, "run_autonomous_layout", _fake_layout_round0_ok_round1_broken)
    plan_path = tmp_path / "plan_blink.json"
    plan_path.write_text(json.dumps(vplan), encoding="utf-8")

    out_cli = tmp_path / "opt_cli"
    rc = cli_main(
        [
            "auto-layout",
            "--legacy-auto",
            "--path",
            str(seed_dir),
            "--out",
            str(out_cli),
            "--stackup",
            "JLC-2L-1.6MM",
            "--seed",
            "46",
            "--optimize-candidates",
            "--verification-plan",
            str(plan_path),
            "--max-rounds",
            "1",
        ]
    )
    cli_out = json.loads(capsys.readouterr().out)
    out_mcp = tmp_path / "opt_mcp"
    mcp_out = dispatch_tool(
        "eda_auto_layout",
        {
            "allow_legacy_auto": True,
            "project_path": str(seed_dir),
            "out_path": str(out_mcp),
            "stackup_code": "JLC-2L-1.6MM",
            "seed": 46,
            "optimize_candidates": True,
            "verification_plan": str(plan_path),
            "max_rounds": 1,
        },
    )
    assert rc == 0 and mcp_out["exit_code"] == 0
    assert cli_out["verdict"] == mcp_out["verdict"] == "PASS"
    assert cli_out["selected_strategy"] == mcp_out["selected_strategy"] == "A_baseline"
    assert cli_out["candidates"][1]["decision"] == mcp_out["candidates"][1]["decision"] == "REJECT"
    assert cli_out["selected"]["total_track_length_mil"] == pytest.approx(
        parse_pcb_from_docs(load_project_docs(ctrl_dir)).tracks and cli_out["baseline"]["total_track_length_mil"]
    )
    assert run_tapeout_signoff_file(out_cli, lvs_only=True)["verdict"] == "PASS"
    assert run_tapeout_signoff_file(out_mcp, lvs_only=True)["verdict"] == "PASS"

    # When even Round 0 baseline is broken with lying router report -> BOTH CLI & MCP return FAIL / 1!
    def _fake_layout_always_broken(project_path, *, out_path, **kwargs):
        if Path(out_path).exists():
            shutil.rmtree(out_path)
        shutil.copytree(open_dir, out_path)
        return {"ok": True, "routing": {"unrouted": []}, "signoff": {"netcheck_ok": True}}

    monkeypatch.setattr(candidate_optimizer, "run_autonomous_layout", _fake_layout_always_broken)
    rc_bad = cli_main(
        [
            "auto-layout",
            "--legacy-auto",
            "--path",
            str(seed_dir),
            "--out",
            str(tmp_path / "bad_cli"),
            "--stackup",
            "JLC-2L-1.6MM",
            "--optimize-candidates",
            "--verification-plan",
            str(plan_path),
            "--max-rounds",
            "0",
        ]
    )
    cli_bad = json.loads(capsys.readouterr().out)
    mcp_bad = dispatch_tool(
        "eda_auto_layout",
        {
            "allow_legacy_auto": True,
            "project_path": str(seed_dir),
            "out_path": str(tmp_path / "bad_mcp"),
            "stackup_code": "JLC-2L-1.6MM",
            "optimize_candidates": True,
            "verification_plan": str(plan_path),
            "max_rounds": 0,
        },
    )
    assert rc_bad == 1 and mcp_bad["exit_code"] == 1
    assert cli_bad["verdict"] == mcp_bad["verdict"] == "FAIL"
    assert cli_bad["status"] == mcp_bad["status"] == "INTERMEDIATE_FAIL"
    assert cli_bad["selected"]["unrouted_required_nets"] == mcp_bad["selected"]["unrouted_required_nets"] == ["LED_A"]
    assert cli_bad["selected"]["paths"][0]["status"] == mcp_bad["selected"]["paths"][0]["status"] == "FAIL"


# ---------------------------------------------------------------------------
# 3. 20 vs 21 Track Boundary Consistency & Pre-Layout `pcb_audit` Preservation
# ---------------------------------------------------------------------------


def test_w5_20_vs_21_track_boundary_identical_and_pre_layout_preserved(tmp_path):
    seed_dir, ctrl_dir, open_dir, _repair_dir = _build_blink_triplet(tmp_path)
    base_pcb = parse_pcb_from_docs(load_project_docs(ctrl_dir))
    req_nets = _required_nets_from_pcb(base_pcb)
    vplan = _blink_plan()

    # Pre-layout unrouted board (0 tracks, 0 pours): standalone `audit_pcb_file` MUST preserve pre-layout scope
    pre_audit = audit_pcb_file(seed_dir)
    assert not any(f.get("gate") == "P0_UNROUTED_NET" for f in pre_audit.get("findings") or [])

    # Build exact 20-track and 21-track copies of `blink_open` (0 pours, same broken LED_A)
    dir_20 = tmp_path / "open_20"
    dir_21 = tmp_path / "open_21"
    shutil.copytree(open_dir, dir_20)
    shutil.copytree(open_dir, dir_21)
    _pad_track_count_to(dir_20, 20, donor_net="GND")
    _pad_track_count_to(dir_21, 21, donor_net="GND")
    assert len(parse_pcb_from_docs(load_project_docs(dir_20)).tracks) == 20
    assert len(parse_pcb_from_docs(load_project_docs(dir_21)).tracks) == 21

    m20 = measure_board_candidate(dir_20, baseline_pcb=base_pcb, frozen_required_nets=req_nets, vplan=vplan)
    m21 = measure_board_candidate(dir_21, baseline_pcb=base_pcb, frozen_required_nets=req_nets, vplan=vplan)

    assert m20["verdict"] == m21["verdict"] == "FAIL"
    assert m20["unrouted_required_nets"] == m21["unrouted_required_nets"] == ["LED_A"]
    assert m20["unrouted_count"] == m21["unrouted_count"] == 1
    assert m20["hard_errors"] == m21["hard_errors"]
    assert m20["hard_error_codes"] == m21["hard_error_codes"]
    assert m20["paths"][0]["status"] == m21["paths"][0]["status"] == "FAIL"

    # Crossing 21 -> 20 tracks without fixing the open MUST NOT look like progress!
    cmp_21_to_20 = compare_candidates(m21, m20)
    assert cmp_21_to_20["better"] is False and cmp_21_to_20["decision"] == "KEEP_BASELINE"


# ---------------------------------------------------------------------------
# 4. Case 1 Large Board Mid-Trace 20 mil Gap (Unified Unrouted + Path Status)
# ---------------------------------------------------------------------------


def test_w5_case1_large_board_mid_trace_gap_unifies_fields_and_restore_passes(tmp_path):
    routed = tmp_path / "case1_routed"
    opt = optimize_board_candidates(
        CASE1_BOARD,
        out_path=routed,
        stackup_code="JLC04161H-7628",
        strategies=[{"id": "A", "grid_scale": 1.0, "seed_offset": 0, "with_ground_stitch": False}],
        max_rounds=0,
    )
    assert opt["verdict"] == "PASS"

    gapped = tmp_path / "case1_gap"
    shutil.copytree(routed, gapped)
    _split_track_with_mid_gap(gapped, "PWR_LED_A", gap_mil=20.0)

    restored = tmp_path / "case1_restored"
    shutil.copytree(routed, restored)

    base_pcb = parse_pcb_from_docs(load_project_docs(routed))
    req_nets = _required_nets_from_pcb(base_pcb)
    vplan = {
        "schema": VERIFICATION_PLAN_SCHEMA,
        "source": "Case1 mid-gap QA",
        "immutable": {"preserve_outline": False},
        "paths": [{"id": "p_led", "net": "PWR_LED_A", "max_length_mil": 500.0, "limit_source": "QA"}],
    }

    m_ctrl = measure_board_candidate(routed, baseline_pcb=base_pcb, frozen_required_nets=req_nets, vplan=vplan)
    m_gap = measure_board_candidate(gapped, baseline_pcb=base_pcb, frozen_required_nets=req_nets, vplan=vplan)
    m_res = measure_board_candidate(restored, baseline_pcb=base_pcb, frozen_required_nets=req_nets, vplan=vplan)

    assert m_ctrl["verdict"] == "PASS" and m_ctrl["paths"][0]["status"] == "PASS"
    assert m_gap["verdict"] == "FAIL"
    assert m_gap["unrouted_count"] >= 1 and "PWR_LED_A" in m_gap["unrouted_required_nets"]
    assert "PWR_LED_A" in m_gap["copper_open_nets"]
    assert m_gap["paths"][0]["status"] == "FAIL" and m_gap["paths"][0]["reason"] == "PATH_NET_OPEN"
    assert compare_candidates(m_ctrl, m_gap)["decision"] == "REJECT"
    assert m_res["verdict"] == "PASS" and m_res["unrouted_count"] == 0 and m_res["paths"][0]["status"] == "PASS"


# ---------------------------------------------------------------------------
# 5. Multi-Layer Via Interconnect, Broken Via, Non-Poured GND Break & Cross-Net Short
# ---------------------------------------------------------------------------


def test_w5_multilayer_via_break_nonpoured_gnd_open_and_cross_net_short(tmp_path):
    _seed_dir, ctrl_dir, _open_dir, _repair_dir = _build_blink_triplet(tmp_path)
    base_pcb = parse_pcb_from_docs(load_project_docs(ctrl_dir))
    req_nets = _required_nets_from_pcb(base_pcb)
    vplan = _blink_plan()

    # 5a. Convert longest LED_A L1 segment into an L1 -> Via1 -> L2 -> Via2 -> L1 bridge!
    ml_ok = tmp_path / "blink_ml_ok"
    shutil.copytree(ctrl_dir, ml_ok)
    pcb_file = next(ml_ok.rglob("*.epcb2"))
    lines = pcb_file.read_text(encoding="utf-8").splitlines()
    hi_t = _max_ticket(lines)
    idx_seg = max(
        (
            (math.hypot(r[1]["endX"] - r[1]["startX"], r[1]["endY"] - r[1]["startY"]), i)
            for i, ln in enumerate(lines)
            if (r := _split_epcb_record(ln))
            and r[0].get("type") == "LINE"
            and r[1].get("netName") == "LED_A"
            and r[1].get("layerId") == 1
        ),
        key=lambda item: item[0],
    )[1]
    rec = _split_epcb_record(lines[idx_seg])
    assert rec is not None
    head, obj, trail = rec
    x0, y0, x3, y3 = obj["startX"], obj["startY"], obj["endX"], obj["endY"]
    x1, y1 = round(x0 + (x3 - x0) * 0.3, 3), round(y0 + (y3 - y0) * 0.3, 3)
    x2, y2 = round(x0 + (x3 - x0) * 0.7, 3), round(y0 + (y3 - y0) * 0.7, 3)
    seg1 = dict(obj, layerId=1, startX=x0, startY=y0, endX=x1, endY=y1)
    seg2 = dict(obj, layerId=2, startX=x1, startY=y1, endX=x2, endY=y2)
    seg3 = dict(obj, layerId=1, startX=x2, startY=y2, endX=x3, endY=y3)
    via1 = {"netName": "LED_A", "centerX": x1, "centerY": y1, "holeDiameter": 12.0, "viaDiameter": 24.0}
    via2 = {"netName": "LED_A", "centerX": x2, "centerY": y2, "holeDiameter": 12.0, "viaDiameter": 24.0}
    lines[idx_seg : idx_seg + 1] = [
        _fmt_epcb_record(head, seg1, trail),
        _fmt_epcb_record(dict(head, id="ml_seg2", ticket=hi_t + 1), seg2, trail),
        _fmt_epcb_record(dict(head, id="ml_seg3", ticket=hi_t + 2), seg3, trail),
        _fmt_epcb_record({"type": "VIA", "ticket": hi_t + 3, "id": "ml_via1"}, via1, trail),
        _fmt_epcb_record({"type": "VIA", "ticket": hi_t + 4, "id": "ml_via2"}, via2, trail),
    ]
    pcb_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    m_ml_ok = measure_board_candidate(ml_ok, baseline_pcb=base_pcb, frozen_required_nets=req_nets, vplan=vplan)
    assert m_ml_ok["verdict"] == "PASS" and m_ml_ok["unrouted_count"] == 0
    assert m_ml_ok["paths"][0]["layers"] == [1, 2] and m_ml_ok["paths"][0]["via_count"] == 2

    # 5b. Delete `ml_via1`: L1 and L2 segments still share (x1, y1) in XY, but have NO via -> MUST FAIL!
    ml_no_via = tmp_path / "blink_ml_no_via"
    shutil.copytree(ml_ok, ml_no_via)
    pf2 = next(ml_no_via.rglob("*.epcb2"))
    pf2.write_text(
        "\n".join(ln for ln in pf2.read_text(encoding="utf-8").splitlines() if '"ml_via1"' not in ln) + "\n",
        encoding="utf-8",
    )
    m_ml_bad = measure_board_candidate(ml_no_via, baseline_pcb=base_pcb, frozen_required_nets=req_nets, vplan=vplan)
    assert m_ml_bad["verdict"] == "FAIL" and "LED_A" in m_ml_bad["copper_open_nets"]
    assert m_ml_bad["paths"][0]["status"] == "FAIL"

    # 5c. Non-poured GND cut in half -> MUST FAIL (GND_NETS never blindly exempted!)
    gnd_open = tmp_path / "blink_gnd_open"
    shutil.copytree(ctrl_dir, gnd_open)
    _split_track_with_mid_gap(gnd_open, "GND", gap_mil=45.0)
    m_gnd = measure_board_candidate(gnd_open, baseline_pcb=base_pcb, frozen_required_nets=req_nets, vplan=vplan)
    assert m_gnd["verdict"] == "FAIL" and "GND" in m_gnd["unrouted_required_nets"]
    assert "GND" in m_gnd["copper_open_nets"]

    # 5d. Physical cross-net copper short (LED_A L1 bridge touching a GND pad on L1) -> MUST FAIL with COPPER_SHORT!
    short_dir = tmp_path / "blink_short"
    shutil.copytree(ctrl_dir, short_dir)
    led_pad = next(p for c in base_pcb.components.values() for p in c.pads if p.net == "LED_A")
    gnd_pad = next(p for c in base_pcb.components.values() for p in c.pads if p.net == "GND")
    pf_s = next(short_dir.rglob("*.epcb2"))
    slines = pf_s.read_text(encoding="utf-8").splitlines()
    slines.append(
        _fmt_epcb_record(
            {"type": "LINE", "ticket": _max_ticket(slines) + 50, "id": "short_bridge"},
            {
                "partitionId": "",
                "groupId": 0,
                "netName": "LED_A",
                "layerId": 1,
                "startX": round(led_pad.x, 3),
                "startY": round(led_pad.y, 3),
                "endX": round(gnd_pad.x, 3),
                "endY": round(gnd_pad.y, 3),
                "width": 10.0,
                "locked": False,
                "zIndex": -1,
            },
            "|",
        )
    )
    pf_s.write_text("\n".join(slines) + "\n", encoding="utf-8")
    m_short = measure_board_candidate(short_dir, baseline_pcb=base_pcb, frozen_required_nets=req_nets, vplan=vplan)
    assert m_short["verdict"] == "FAIL" and "COPPER_SHORT" in m_short["hard_error_codes"]
    assert any({"GND", "LED_A"}.issubset(set(g["nets"])) for g in m_short["copper_short_groups"])
    assert m_short["paths"][0]["status"] == "FAIL" and m_short["paths"][0]["reason"] == "PATH_NET_SHORT"


# ---------------------------------------------------------------------------
# 6. Unmeasured Copper Geometry Forbids Delivery & Cannot Beat Verified Baseline
# ---------------------------------------------------------------------------


def test_w5_unmeasured_copper_geometry_forbids_pass_and_cannot_beat_baseline(tmp_path, monkeypatch):
    seed_dir, ctrl_dir, _open_dir, _repair_dir = _build_blink_triplet(tmp_path)
    base_pcb = parse_pcb_from_docs(load_project_docs(ctrl_dir))
    req_nets = _required_nets_from_pcb(base_pcb)
    vplan = _blink_plan()

    m_ctrl = measure_board_candidate(ctrl_dir, baseline_pcb=base_pcb, frozen_required_nets=req_nets, vplan=vplan)
    assert m_ctrl["verdict"] == "PASS"

    # Simulate an unparseable/zero-dimension pad on LED_A during candidate parse (cannot verify copper!)
    orig_parse = candidate_optimizer.parse_pcb_from_docs

    def _corrupt_led_pad(docs, pcb_title=None):
        pcb = copy.deepcopy(orig_parse(docs, pcb_title=pcb_title))
        for comp in pcb.components.values():
            for p in comp.pads:
                if p.net == "LED_A":
                    p.width = 0.0
                    break
        return pcb

    monkeypatch.setattr(candidate_optimizer, "parse_pcb_from_docs", _corrupt_led_pad)
    m_unm = measure_board_candidate(ctrl_dir, baseline_pcb=base_pcb, frozen_required_nets=req_nets, vplan=vplan)
    assert m_unm["verdict"] == "UNMEASURED" and m_unm["passed"] is False
    assert m_unm["connectivity_verified"] is False
    assert m_unm["unmeasured_connectivity"]
    assert m_unm["paths"][0]["status"] == "UNMEASURED_CONNECTIVITY"

    # Even if total_track_length_mil were artificially shorter, UNMEASURED candidate MUST NOT beat PASS baseline!
    shorter_unm = dict(m_unm, total_track_length_mil=100.0)
    cmp_unm = compare_candidates(m_ctrl, shorter_unm)
    assert cmp_unm["better"] is False and cmp_unm["decision"] == "REJECT" and cmp_unm["deliverable"] is False

    # And end-to-end optimize_board_candidates MUST return UNMEASURED / 2 (never DELIVERED!)
    def _fake_layout_ctrl(project_path, *, out_path, **kwargs):
        if Path(out_path).exists():
            shutil.rmtree(out_path)
        shutil.copytree(ctrl_dir, out_path)
        return {"ok": True, "routing": {"unrouted": []}, "signoff": {"netcheck_ok": True}}

    monkeypatch.setattr(candidate_optimizer, "run_autonomous_layout", _fake_layout_ctrl)
    opt_unm = optimize_board_candidates(
        seed_dir,
        out_path=tmp_path / "opt_unm",
        stackup_code="JLC-2L-1.6MM",
        verification_plan=vplan,
        max_rounds=0,
    )
    assert opt_unm["verdict"] == "UNMEASURED" and opt_unm["exit_code"] == 2
    assert opt_unm["status"] == "UNMEASURED" and opt_unm["ok"] is False


# ---------------------------------------------------------------------------
# 7. Replay Verification Parity Catches Post-Selection Connectivity Divergence
# ---------------------------------------------------------------------------


def test_w5_replay_parity_catches_connectivity_divergence_and_rolls_back(tmp_path, monkeypatch):
    seed_dir, ctrl_dir, open_dir, _repair_dir = _build_blink_triplet(tmp_path)
    vplan = _blink_plan()

    def _fake_layout_ctrl(project_path, *, out_path, **kwargs):
        if Path(out_path).exists():
            shutil.rmtree(out_path)
        shutil.copytree(ctrl_dir, out_path)
        return {"ok": True, "routing": {"unrouted": []}, "signoff": {"netcheck_ok": True}}

    orig_copy = candidate_optimizer._copy_dir_clean

    def _tamper_replay_copy(src: Path, dst: Path) -> None:
        orig_copy(src, dst)
        if dst.name == "replay_verify":
            orig_copy(open_dir, dst)

    monkeypatch.setattr(candidate_optimizer, "run_autonomous_layout", _fake_layout_ctrl)
    monkeypatch.setattr(candidate_optimizer, "_copy_dir_clean", _tamper_replay_copy)

    res = optimize_board_candidates(
        seed_dir,
        out_path=tmp_path / "replay_fail_out",
        stackup_code="JLC-2L-1.6MM",
        verification_plan=vplan,
        max_rounds=0,
        replay_verify=True,
    )
    assert res["verdict"] == "FAIL" and res["exit_code"] == 1
    assert res["rolled_back"] is True
    assert any(c["rule_id"] == "REPLAY_PARITY" and c["verdict"] == "FAIL" for c in res["checks"])

