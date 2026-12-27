"""R1 Regression Suite: Canonical Geometry Fingerprint, Locked-Net Comparison & Stall/Replay Guards.

Self-contained tests verifying:
  1. Case 1 single-variable counterexamples (control, POUR_L1_GND 10 mil vertex shift with unchanged
     vertex count, CTRL_CAP diagonal swap, CTRL_CAP endpoint reversal) under locked & unlocked plans;
  2. Canonical invariance & sensitivity: cyclic origin rotation, CW/CCW reversal, explicit closing
     point, `.epcb2` record order, pour rename, duplicate object multiplicity, layer/net/width/via
     diameter mutations, pour add/delete, same-vertex-set different-edges polygons, precision bounds;
  3. Explicit disclosure & non-passing handling for unsupported via spans/rings, multi-ring/curve
     pours, and corrupt/self-intersecting contours;
  4. Fixed-circuit stall & replay sequences (A->A, A->B->A, new geometry without improvement,
     genuine target-fault fix), anti-gaming (no improvement via unmeasured/relaxed checks),
     all-failing verdict, replay drift rollback, and CLI/MCP parity.
"""

from __future__ import annotations

import copy
import json
import math
import shutil
from pathlib import Path
from typing import Any

from agent_eda_flow import candidate_optimizer
from agent_eda_flow.candidate_optimizer import (
    GEOMETRY_COORD_QUANT_MIL,
    GEOMETRY_FINGERPRINT_VERSION,
    VERIFICATION_PLAN_SCHEMA,
    _net_copper_signature,
    _pcb_geometry_fingerprint,
    _required_nets_from_pcb,
    compare_candidates,
    describe_pcb_geometry,
    load_verification_plan,
    measure_board_candidate,
    optimize_board_candidates,
)
from agent_eda_flow.cli import main as cli_main
from agent_eda_flow.eprj3_parser import load_project_docs, parse_pcb_from_docs
from agent_eda_flow.evidence import digest, project_files
from agent_eda_flow.mcp_server import dispatch_tool

REPO_ROOT = Path(__file__).resolve().parent.parent
CASE1_BOARD = REPO_ROOT / "examples" / "case1-555-typec-breath-led" / "board_eprj3"


# ---------------------------------------------------------------------------
# Self-contained `.epcb2` single-object mutation helpers
# ---------------------------------------------------------------------------


def _split_rec(line: str) -> tuple[dict[str, Any], dict[str, Any], str] | None:
    if "||" not in line:
        return None
    head_s, rest = line.split("||", 1)
    trail = "|" if rest.endswith("|") else ""
    body_s = rest[:-1] if trail else rest
    if not body_s.strip():
        return None
    return json.loads(head_s), json.loads(body_s), trail


def _fmt_rec(head: dict[str, Any], body: dict[str, Any], trail: str) -> str:
    return json.dumps(head, separators=(",", ":")) + "||" + json.dumps(body, separators=(",", ":")) + trail


def _max_ticket(lines: list[str]) -> int:
    hi = 0
    for ln in lines:
        rec = _split_rec(ln)
        if rec:
            hi = max(hi, int(rec[0].get("ticket") or 0))
    return hi


def _build_routed_case1(tmp_path: Path, name: str = "case1_routed") -> Path:
    routed = tmp_path / name
    res = optimize_board_candidates(
        CASE1_BOARD,
        out_path=routed,
        stackup_code="JLC04161H-7628",
        seed=42,
        max_rounds=0,
    )
    assert res["verdict"] == "PASS" and res["exit_code"] == 0
    assert res["geometry_version"] == GEOMETRY_FINGERPRINT_VERSION
    return routed


def _mutate_single_record(
    proj_dir: Path,
    *,
    rec_type: str,
    predicate: Any,
    mutator: Any,
) -> dict[str, Any]:
    pcb_file = next(proj_dir.rglob("*.epcb2"))
    lines = pcb_file.read_text(encoding="utf-8").splitlines()
    hits: list[int] = []
    for idx, ln in enumerate(lines):
        rec = _split_rec(ln)
        if rec and rec[0].get("type") == rec_type and predicate(rec[0], rec[1]):
            hits.append(idx)
    assert len(hits) == 1, f"Expected exactly 1 {rec_type} match, got {len(hits)}"
    idx = hits[0]
    rec = _split_rec(lines[idx])
    assert rec is not None
    head, body, trail = rec
    old_body = copy.deepcopy(body)
    result = mutator(head, body, lines)
    if result == "DELETE":
        del lines[idx]
    elif isinstance(result, tuple) and result[0] == "APPEND":
        new_head, new_body = result[1], result[2]
        lines.append(_fmt_rec(new_head, new_body, trail))
    else:
        lines[idx] = _fmt_rec(head, body, trail)
    pcb_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"id": head["id"], "old": old_body, "new": body}


def _find_signal_diagonal_segment(pcb: Any) -> tuple[str, float, float, float, float]:
    """Locate the Case 1 CTRL_CAP 45-deg diagonal segment (745,820)->(820,895), or longest 2-pin signal diagonal > 10 mil."""
    for t in pcb.tracks:
        if t.net == "CTRL_CAP":
            pts = {(round(t.x1, 3), round(t.y1, 3)), (round(t.x2, 3), round(t.y2, 3))}
            if pts == {(745.0, 820.0), (820.0, 895.0)}:
                return (t.net, t.x1, t.y1, t.x2, t.y2)
    for t in pcb.tracks:
        if t.net == "CTRL_CAP" and abs(t.x2 - t.x1) > 10.0 and abs(t.y2 - t.y1) > 10.0:
            return (t.net, t.x1, t.y1, t.x2, t.y2)
    pad_counts: dict[str, int] = {}
    for comp in pcb.components.values():
        for p in comp.pads:
            if p.net:
                pad_counts[p.net] = pad_counts.get(p.net, 0) + 1
    cands = [
        (min(abs(t.x2 - t.x1), abs(t.y2 - t.y1)), t)
        for t in pcb.tracks
        if t.net
        and t.net not in {"GND", "VBUS5V", "VCC5V", "VDD3V3"}
        and pad_counts.get(t.net, 0) == 2
        and abs(t.x2 - t.x1) > 10.0
        and abs(t.y2 - t.y1) > 10.0
    ]
    if cands:
        cands.sort(key=lambda item: item[0], reverse=True)
        t = cands[0][1]
        return (t.net, t.x1, t.y1, t.x2, t.y2)
    raise AssertionError("No diagonal 2-pin signal track (> 10 mil) found in routed Case 1.")


def _plan_for(locked_nets: list[str], *, preserve_outline: bool = True) -> dict[str, Any]:
    return load_verification_plan(
        {
            "schema": VERIFICATION_PLAN_SCHEMA,
            "source": "regression",
            "immutable": {
                "locked_nets": locked_nets,
                "preserve_outline": preserve_outline,
            },
        }
    )


def _rewrite_pour_ring(body: dict[str, Any], ring: list[tuple[float, float]], *, explicit_close: bool = True) -> None:
    pts = list(ring)
    if explicit_close and pts and pts[0] != pts[-1]:
        pts.append(pts[0])
    flat: list[Any] = [pts[0][0], pts[0][1], "L"]
    for x, y in pts[1:]:
        flat.extend([x, y])
    body["path"] = [flat]


# ---------------------------------------------------------------------------
# 1. Case 1 Four-Group Single-Variable Counterexamples (Locked & Unlocked)
# ---------------------------------------------------------------------------


def test_r1_case1_four_group_counterexamples_locked_and_unlocked(tmp_path):
    routed = _build_routed_case1(tmp_path)
    base_pcb = parse_pcb_from_docs(load_project_docs(routed))
    req_nets = _required_nets_from_pcb(base_pcb)
    base_files_sha = digest(project_files(routed))
    base_geom_sha = _pcb_geometry_fingerprint(base_pcb)
    base_gnd_sig = _net_copper_signature(base_pcb, "GND")

    plan_gnd = _plan_for(["GND"])
    plan_ctrl = _plan_for(["CTRL_CAP"])
    plan_unlock = _plan_for([])

    # (1) Control copy: files, geometry, locked-net signatures identical -> PASS
    ctrl_dir = tmp_path / "c1_control"
    shutil.copytree(routed, ctrl_dir)
    m_ctrl_gnd = measure_board_candidate(ctrl_dir, baseline_pcb=base_pcb, frozen_required_nets=req_nets, vplan=plan_gnd, layout_res=None)
    m_ctrl_ctrl = measure_board_candidate(ctrl_dir, baseline_pcb=base_pcb, frozen_required_nets=req_nets, vplan=plan_ctrl, layout_res=None)
    assert digest(project_files(ctrl_dir)) == base_files_sha
    assert m_ctrl_gnd["geometry_sha256"] == base_geom_sha
    assert m_ctrl_gnd["verdict"] == "PASS" and m_ctrl_gnd["immutable_violations"] == []
    assert m_ctrl_ctrl["verdict"] == "PASS" and m_ctrl_ctrl["immutable_violations"] == []
    assert m_ctrl_gnd["locked_net_signatures"]["GND"]["changed"] is False
    assert m_ctrl_ctrl["locked_net_signatures"]["CTRL_CAP"]["changed"] is False

    # (2) POUR_L1_GND (1570,30) -> (1560,30), same vertex count -> files, geom, GND lock sig ALL change!
    pour_dir = tmp_path / "c1_pour_shift"
    shutil.copytree(routed, pour_dir)

    def _shift_pour_vertex(_h: dict[str, Any], b: dict[str, Any], _lines: list[str]) -> None:
        arr = b["path"][0]
        hits = 0
        j = 0
        while j + 1 < len(arr):
            if isinstance(arr[j], (int, float)) and isinstance(arr[j + 1], (int, float)):
                if abs(float(arr[j]) - 1570.0) < 1e-6 and abs(float(arr[j + 1]) - 30.0) < 1e-6:
                    arr[j] = 1560.0
                    hits += 1
                j += 2
            else:
                j += 1
        assert hits == 1

    _mutate_single_record(
        pour_dir,
        rec_type="POUR",
        predicate=lambda _h, b: b.get("netName") == "GND" and int(b.get("layerId", 0)) == 1 and b.get("name") == "POUR_L1_GND",
        mutator=_shift_pour_vertex,
    )
    pour_pcb = parse_pcb_from_docs(load_project_docs(pour_dir))
    pour_l1 = next(p for p in pour_pcb.pours if p.net == "GND" and p.layer_id == 1 and p.name == "POUR_L1_GND")
    assert (1560.0, 30.0) in pour_l1.polygon and (1570.0, 30.0) not in pour_l1.polygon
    assert len(pour_l1.polygon) == len(next(p for p in base_pcb.pours if p.name == "POUR_L1_GND").polygon)

    assert digest(project_files(pour_dir)) != base_files_sha
    assert _pcb_geometry_fingerprint(pour_pcb) != base_geom_sha
    assert _net_copper_signature(pour_pcb, "GND")["sha256"] != base_gnd_sig["sha256"]
    m_pour_locked = measure_board_candidate(pour_dir, baseline_pcb=base_pcb, frozen_required_nets=req_nets, vplan=plan_gnd, layout_res=None)
    m_pour_unlocked = measure_board_candidate(pour_dir, baseline_pcb=base_pcb, frozen_required_nets=req_nets, vplan=plan_unlock, layout_res=None)
    assert m_pour_locked["verdict"] == "FAIL"
    assert any(
        v["code"] == "IMMUTABLE_LOCKED_NET_CHANGED" and v["net"] == "GND" and "pours" in v["changed_kinds"]
        for v in m_pour_locked["immutable_violations"]
    )
    assert m_pour_unlocked["verdict"] == "PASS" and m_pour_unlocked["immutable_violations"] == []
    assert m_pour_unlocked["geometry_sha256"] != base_geom_sha

    # (3) Signal-net 45-deg diagonal (sx,sy)->(ex,ey) swapped to (sx,ey)->(ex,sy)
    diag_net, sx, sy, ex, ey = _find_signal_diagonal_segment(base_pcb)
    base_diag_sig = _net_copper_signature(base_pcb, diag_net)
    plan_diag = _plan_for([diag_net])
    diag_dir = tmp_path / "c1_diag_swap"
    shutil.copytree(routed, diag_dir)

    def _swap_diag(_h: dict[str, Any], b: dict[str, Any], _lines: list[str]) -> None:
        b["startX"], b["startY"], b["endX"], b["endY"] = sx, ey, ex, sy

    _mutate_single_record(
        diag_dir,
        rec_type="LINE",
        predicate=lambda _h, b: b.get("netName") == diag_net
        and {(round(float(b["startX"]), 3), round(float(b["startY"]), 3)), (round(float(b["endX"]), 3), round(float(b["endY"]), 3))}
        == {(round(sx, 3), round(sy, 3)), (round(ex, 3), round(ey, 3))},
        mutator=_swap_diag,
    )
    diag_pcb = parse_pcb_from_docs(load_project_docs(diag_dir))
    assert digest(project_files(diag_dir)) != base_files_sha
    assert _pcb_geometry_fingerprint(diag_pcb) != base_geom_sha
    assert _net_copper_signature(diag_pcb, diag_net)["sha256"] != base_diag_sig["sha256"]
    m_diag_locked = measure_board_candidate(diag_dir, baseline_pcb=base_pcb, frozen_required_nets=req_nets, vplan=plan_diag, layout_res=None)
    m_diag_unlocked = measure_board_candidate(diag_dir, baseline_pcb=base_pcb, frozen_required_nets=req_nets, vplan=plan_unlock, layout_res=None)
    assert m_diag_locked["verdict"] == "FAIL"
    # Must independently report BOTH locked-net violation AND real open circuit!
    assert any(
        v["code"] == "IMMUTABLE_LOCKED_NET_CHANGED" and v["net"] == diag_net and "tracks" in v["changed_kinds"]
        for v in m_diag_locked["immutable_violations"]
    )
    assert diag_net in m_diag_locked["copper_open_nets"]
    assert "IMMUTABLE_LOCKED_NET_CHANGED" in m_diag_locked["hard_error_codes"]
    assert "COPPER_OPEN" in m_diag_locked["hard_error_codes"]
    # Unlocked: NO locked-net violation, still detects real open circuit
    assert m_diag_unlocked["immutable_violations"] == []
    assert m_diag_unlocked["verdict"] == "FAIL" and diag_net in m_diag_unlocked["copper_open_nets"]

    # (4) Signal-net original segment endpoint reversal (sx,sy)->(ex,ey) => (ex,ey)->(sx,sy)
    rev_dir = tmp_path / "c1_endpoint_rev"
    shutil.copytree(routed, rev_dir)

    def _reverse_ep(_h: dict[str, Any], b: dict[str, Any], _lines: list[str]) -> None:
        b["startX"], b["startY"], b["endX"], b["endY"] = b["endX"], b["endY"], b["startX"], b["startY"]

    _mutate_single_record(
        rev_dir,
        rec_type="LINE",
        predicate=lambda _h, b: b.get("netName") == diag_net
        and {(round(float(b["startX"]), 3), round(float(b["startY"]), 3)), (round(float(b["endX"]), 3), round(float(b["endY"]), 3))}
        == {(round(sx, 3), round(sy, 3)), (round(ex, 3), round(ey, 3))},
        mutator=_reverse_ep,
    )
    rev_pcb = parse_pcb_from_docs(load_project_docs(rev_dir))
    assert digest(project_files(rev_dir)) != base_files_sha
    assert _pcb_geometry_fingerprint(rev_pcb) == base_geom_sha
    assert _net_copper_signature(rev_pcb, diag_net)["sha256"] == base_diag_sig["sha256"]
    m_rev_locked = measure_board_candidate(rev_dir, baseline_pcb=base_pcb, frozen_required_nets=req_nets, vplan=plan_diag, layout_res=None)
    assert m_rev_locked["verdict"] == "PASS" and m_rev_locked["immutable_violations"] == []
    assert m_rev_locked["project_files_sha256"] != base_files_sha
    assert m_rev_locked["geometry_sha256"] == base_geom_sha


# ---------------------------------------------------------------------------
# 2. Canonical Invariance, Structural Sensitivity & Precision Boundaries
# ---------------------------------------------------------------------------


def test_r1_canonical_invariance_sensitivity_same_vertices_and_precision(tmp_path):
    routed = _build_routed_case1(tmp_path)
    base_pcb = parse_pcb_from_docs(load_project_docs(routed))
    base_geom = _pcb_geometry_fingerprint(base_pcb)
    base_gnd = _net_copper_signature(base_pcb, "GND")["sha256"]
    base_ring = [(30.0, 30.0), (1570.0, 30.0), (1570.0, 970.0), (30.0, 970.0)]

    # 2a. Equivalent representations MUST preserve geometry_sha256 & locked_net_signature (while raw file SHA changes)
    # - Origin cyclic rotation
    d_rot = tmp_path / "eq_rot"
    shutil.copytree(routed, d_rot)
    _mutate_single_record(
        d_rot,
        rec_type="POUR",
        predicate=lambda _h, b: b.get("name") == "POUR_L1_GND",
        mutator=lambda _h, b, _l: _rewrite_pour_ring(b, base_ring[2:] + base_ring[:2], explicit_close=True),
    )
    p_rot = parse_pcb_from_docs(load_project_docs(d_rot))
    assert digest(project_files(d_rot)) != digest(project_files(routed))
    assert _pcb_geometry_fingerprint(p_rot) == base_geom
    assert _net_copper_signature(p_rot, "GND")["sha256"] == base_gnd

    # - Reversed winding (CW <-> CCW)
    d_rev = tmp_path / "eq_rev"
    shutil.copytree(routed, d_rev)
    _mutate_single_record(
        d_rev,
        rec_type="POUR",
        predicate=lambda _h, b: b.get("name") == "POUR_L1_GND",
        mutator=lambda _h, b, _l: _rewrite_pour_ring(b, list(reversed(base_ring)), explicit_close=True),
    )
    p_rev = parse_pcb_from_docs(load_project_docs(d_rev))
    assert _pcb_geometry_fingerprint(p_rev) == base_geom
    assert _net_copper_signature(p_rev, "GND")["sha256"] == base_gnd

    # - Implicit vs explicit closing point
    d_noclose = tmp_path / "eq_noclose"
    shutil.copytree(routed, d_noclose)
    _mutate_single_record(
        d_noclose,
        rec_type="POUR",
        predicate=lambda _h, b: b.get("name") == "POUR_L1_GND",
        mutator=lambda _h, b, _l: _rewrite_pour_ring(b, base_ring, explicit_close=False),
    )
    p_nc = parse_pcb_from_docs(load_project_docs(d_noclose))
    assert _pcb_geometry_fingerprint(p_nc) == base_geom
    assert _net_copper_signature(p_nc, "GND")["sha256"] == base_gnd

    # - Pour rename (name MUST NOT substitute for shape)
    d_rename = tmp_path / "eq_rename"
    shutil.copytree(routed, d_rename)
    _mutate_single_record(
        d_rename,
        rec_type="POUR",
        predicate=lambda _h, b: b.get("name") == "POUR_L1_GND",
        mutator=lambda _h, b, _l: b.__setitem__("name", "POUR_L1_GND_ALIAS"),
    )
    p_ren = parse_pcb_from_docs(load_project_docs(d_rename))
    assert _pcb_geometry_fingerprint(p_ren) == base_geom
    assert _net_copper_signature(p_ren, "GND")["sha256"] == base_gnd

    # - Object order in `.epcb2` swapped (swap two LINE records)
    d_order = tmp_path / "eq_order"
    shutil.copytree(routed, d_order)
    pcb_f = next(d_order.rglob("*.epcb2"))
    lns = pcb_f.read_text(encoding="utf-8").splitlines()
    line_idxs = [i for i, ln in enumerate(lns) if (r := _split_rec(ln)) and r[0].get("type") == "LINE"]
    assert len(line_idxs) >= 2
    lns[line_idxs[0]], lns[line_idxs[-1]] = lns[line_idxs[-1]], lns[line_idxs[0]]
    pcb_f.write_text("\n".join(lns) + "\n", encoding="utf-8")
    p_ord = parse_pcb_from_docs(load_project_docs(d_order))
    assert digest(project_files(d_order)) != digest(project_files(routed))
    assert _pcb_geometry_fingerprint(p_ord) == base_geom

    # 2b. Real structural mutations MUST change geometry_sha256 AND locked-net signature
    sample_track = next(t for t in base_pcb.tracks if t.net == "CTRL_CAP")
    sample_via = next(v for v in base_pcb.vias if v.net)

    # - Layer change on track
    d_layer = tmp_path / "mut_layer"
    shutil.copytree(routed, d_layer)
    _mutate_single_record(
        d_layer,
        rec_type="LINE",
        predicate=lambda h, _b: h.get("id") == sample_track.track_id,
        mutator=lambda _h, b, _l: b.__setitem__("layerId", 2 if int(b["layerId"]) == 1 else 1),
    )
    p_lay = parse_pcb_from_docs(load_project_docs(d_layer))
    assert _pcb_geometry_fingerprint(p_lay) != base_geom
    assert _net_copper_signature(p_lay, "CTRL_CAP")["sha256"] != _net_copper_signature(base_pcb, "CTRL_CAP")["sha256"]

    # - Net rename on track
    d_net = tmp_path / "mut_net"
    shutil.copytree(routed, d_net)
    _mutate_single_record(
        d_net,
        rec_type="LINE",
        predicate=lambda h, _b: h.get("id") == sample_track.track_id,
        mutator=lambda _h, b, _l: b.__setitem__("netName", "PWM_OUT"),
    )
    p_net = parse_pcb_from_docs(load_project_docs(d_net))
    assert _pcb_geometry_fingerprint(p_net) != base_geom
    assert _net_copper_signature(p_net, "CTRL_CAP")["sha256"] != _net_copper_signature(base_pcb, "CTRL_CAP")["sha256"]

    # - Track width change
    d_w = tmp_path / "mut_width"
    shutil.copytree(routed, d_w)
    _mutate_single_record(
        d_w,
        rec_type="LINE",
        predicate=lambda h, _b: h.get("id") == sample_track.track_id,
        mutator=lambda _h, b, _l: b.__setitem__("width", float(b["width"]) + 2.0),
    )
    p_w = parse_pcb_from_docs(load_project_docs(d_w))
    assert _pcb_geometry_fingerprint(p_w) != base_geom
    assert _net_copper_signature(p_w, "CTRL_CAP")["sha256"] != _net_copper_signature(base_pcb, "CTRL_CAP")["sha256"]

    # - Via hole diameter change
    d_vh = tmp_path / "mut_via_hole"
    shutil.copytree(routed, d_vh)
    _mutate_single_record(
        d_vh,
        rec_type="VIA",
        predicate=lambda h, _b: h.get("id") == sample_via.via_id,
        mutator=lambda _h, b, _l: b.__setitem__("holeDiameter", float(b["holeDiameter"]) - 2.0),
    )
    p_vh = parse_pcb_from_docs(load_project_docs(d_vh))
    assert _pcb_geometry_fingerprint(p_vh) != base_geom
    assert _net_copper_signature(p_vh, sample_via.net)["sha256"] != _net_copper_signature(base_pcb, sample_via.net)["sha256"]

    # - Pour deleted & pour duplicated (multiplicity preserved!)
    d_pdel = tmp_path / "mut_pour_del"
    shutil.copytree(routed, d_pdel)
    _mutate_single_record(
        d_pdel,
        rec_type="POUR",
        predicate=lambda _h, b: b.get("name") == "POUR_L1_GND",
        mutator=lambda _h, _b, _l: "DELETE",
    )
    p_pdel = parse_pcb_from_docs(load_project_docs(d_pdel))
    assert _pcb_geometry_fingerprint(p_pdel) != base_geom
    assert _net_copper_signature(p_pdel, "GND")["sha256"] != base_gnd

    d_pdup = tmp_path / "mut_pour_dup"
    shutil.copytree(routed, d_pdup)
    _mutate_single_record(
        d_pdup,
        rec_type="POUR",
        predicate=lambda _h, b: b.get("name") == "POUR_L1_GND",
        mutator=lambda h, b, lns: ("APPEND", {**h, "id": f"{h['id']}_dup", "ticket": _max_ticket(lns) + 10}, copy.deepcopy(b)),
    )
    p_pdup = parse_pcb_from_docs(load_project_docs(d_pdup))
    assert _pcb_geometry_fingerprint(p_pdup) != base_geom
    assert _net_copper_signature(p_pdup, "GND")["sha256"] != base_gnd

    # 2c. Same vertex set, DIFFERENT cyclic edge adjacency (both valid simple 6-gons!)
    poly_a = [(100.0, 100.0), (300.0, 100.0), (300.0, 300.0), (200.0, 300.0), (200.0, 200.0), (100.0, 200.0)]
    poly_b = [(100.0, 100.0), (300.0, 100.0), (200.0, 200.0), (300.0, 300.0), (200.0, 300.0), (100.0, 200.0)]
    assert set(poly_a) == set(poly_b) and len(poly_a) == len(poly_b) == 6
    d_sv_a = tmp_path / "same_verts_a"
    d_sv_b = tmp_path / "same_verts_b"
    shutil.copytree(routed, d_sv_a)
    shutil.copytree(routed, d_sv_b)
    _mutate_single_record(
        d_sv_a,
        rec_type="POUR",
        predicate=lambda _h, b: b.get("name") == "POUR_L1_GND",
        mutator=lambda _h, b, _l: _rewrite_pour_ring(b, poly_a, explicit_close=True),
    )
    _mutate_single_record(
        d_sv_b,
        rec_type="POUR",
        predicate=lambda _h, b: b.get("name") == "POUR_L1_GND",
        mutator=lambda _h, b, _l: _rewrite_pour_ring(b, poly_b, explicit_close=True),
    )
    pa = parse_pcb_from_docs(load_project_docs(d_sv_a))
    pb = parse_pcb_from_docs(load_project_docs(d_sv_b))
    assert describe_pcb_geometry(pa)["comparable"] is True
    assert describe_pcb_geometry(pb)["comparable"] is True
    assert _pcb_geometry_fingerprint(pa) != _pcb_geometry_fingerprint(pb)
    assert _net_copper_signature(pa, "GND")["sha256"] != _net_copper_signature(pb, "GND")["sha256"]

    # 2d. Precision boundary around GEOMETRY_COORD_QUANT_MIL = 0.001 mil (half-step = 0.0005 mil)
    assert math.isclose(GEOMETRY_COORD_QUANT_MIL, 0.001)
    for delta, expect_changed in [(0.0004, False), (0.0005, True), (0.0010, True)]:
        d_eps = tmp_path / f"prec_{str(delta).replace('.', '_')}"
        shutil.copytree(routed, d_eps)
        ring_shifted = [(30.0, 30.0), (1570.0 + delta, 30.0), (1570.0, 970.0), (30.0, 970.0)]
        _mutate_single_record(
            d_eps,
            rec_type="POUR",
            predicate=lambda _h, b: b.get("name") == "POUR_L1_GND",
            mutator=lambda _h, b, _l, r=ring_shifted: _rewrite_pour_ring(b, r, explicit_close=True),
        )
        p_eps = parse_pcb_from_docs(load_project_docs(d_eps))
        assert (_pcb_geometry_fingerprint(p_eps) != base_geom) is expect_changed
        assert (_net_copper_signature(p_eps, "GND")["sha256"] != base_gnd) is expect_changed


# ---------------------------------------------------------------------------
# 3. Unsupported Via Span/Ring, Multi-Ring/Curve Pour & Corrupt Outline Disclosure
# ---------------------------------------------------------------------------


def test_r1_unsupported_via_span_ring_pour_and_corrupt_outline_never_pass_or_equate(tmp_path):
    routed = _build_routed_case1(tmp_path)
    base_pcb = parse_pcb_from_docs(load_project_docs(routed))
    req_nets = _required_nets_from_pcb(base_pcb)
    sample_via = next(v for v in base_pcb.vias if v.net in req_nets)

    # 3a. Blind/buried via span on required & locked net -> disclosed, comparable=False, NEVER PASS!
    d_blind = tmp_path / "unsup_blind_via"
    shutil.copytree(routed, d_blind)
    _mutate_single_record(
        d_blind,
        rec_type="VIA",
        predicate=lambda h, _b: h.get("id") == sample_via.via_id,
        mutator=lambda _h, b, _l: b.update({"viaType": "BLIND_BURIED", "startLayerId": 1, "endLayerId": 15}),
    )
    p_blind = parse_pcb_from_docs(load_project_docs(d_blind))
    g_blind = describe_pcb_geometry(p_blind)
    assert g_blind["comparable"] is False
    assert any(it["code"] == "GEOMETRY_UNSUPPORTED_VIA_SPAN" for it in g_blind["unsupported_items"])
    # Even when baseline ALSO has the same blind via, locked-net comparison MUST NOT pass as equal!
    m_blind_same = measure_board_candidate(
        d_blind,
        baseline_pcb=p_blind,
        frozen_required_nets=req_nets,
        vplan=_plan_for([sample_via.net]),
        layout_res=None,
    )
    assert m_blind_same["verdict"] != "PASS"
    assert m_blind_same["geometry_comparable"] is False
    assert any(u["code"] == "LOCKED_NET_GEOMETRY_UNSUPPORTED" for u in m_blind_same["unmeasured_geometry"])

    # 3b. Invalid via ring (holeDiameter > viaDiameter) -> disclosed, NEVER PASS!
    d_ring = tmp_path / "unsup_via_ring"
    shutil.copytree(routed, d_ring)
    _mutate_single_record(
        d_ring,
        rec_type="VIA",
        predicate=lambda h, _b: h.get("id") == sample_via.via_id,
        mutator=lambda _h, b, _l: b.update({"holeDiameter": 30.0, "viaDiameter": 20.0}),
    )
    m_ring = measure_board_candidate(
        d_ring,
        baseline_pcb=base_pcb,
        frozen_required_nets=req_nets,
        vplan=_plan_for([]),
        layout_res=None,
    )
    assert m_ring["verdict"] != "PASS"
    assert m_ring["geometry_comparable"] is False
    assert any(it["code"] == "GEOMETRY_UNSUPPORTED_VIA_RING" for it in m_ring["geometry_unsupported_items"])

    # 3c. Multi-ring pour (outer + inner hole) -> disclosed, changes locked net, NEVER PASS!
    d_multi = tmp_path / "unsup_multi_ring"
    shutil.copytree(routed, d_multi)
    _mutate_single_record(
        d_multi,
        rec_type="POUR",
        predicate=lambda _h, b: b.get("name") == "POUR_L1_GND",
        mutator=lambda _h, b, _l: b.__setitem__(
            "path",
            [
                [30.0, 30.0, "L", 1570.0, 30.0, 1570.0, 970.0, 30.0, 970.0, 30.0, 30.0],
                [400.0, 400.0, "L", 600.0, 400.0, 600.0, 600.0, 400.0, 600.0, 400.0, 400.0],
            ],
        ),
    )
    m_multi_locked = measure_board_candidate(
        d_multi,
        baseline_pcb=base_pcb,
        frozen_required_nets=req_nets,
        vplan=_plan_for(["GND"]),
        layout_res=None,
    )
    assert m_multi_locked["verdict"] == "FAIL"
    assert any(v["code"] == "IMMUTABLE_LOCKED_NET_CHANGED" for v in m_multi_locked["immutable_violations"])
    assert any(u["code"] == "LOCKED_NET_GEOMETRY_UNSUPPORTED" for u in m_multi_locked["unmeasured_geometry"])
    assert m_multi_locked["geometry_comparable"] is False

    # 3d. Self-intersecting bow-tie pour contour (corrupt polygon with same 4 corners!)
    d_bowtie = tmp_path / "corrupt_bowtie"
    shutil.copytree(routed, d_bowtie)
    _mutate_single_record(
        d_bowtie,
        rec_type="POUR",
        predicate=lambda _h, b: b.get("name") == "POUR_L1_GND",
        mutator=lambda _h, b, _l: _rewrite_pour_ring(
            b,
            [(30.0, 30.0), (1570.0, 970.0), (1570.0, 30.0), (30.0, 970.0)],
            explicit_close=True,
        ),
    )
    m_bt = measure_board_candidate(
        d_bowtie,
        baseline_pcb=base_pcb,
        frozen_required_nets=req_nets,
        vplan=_plan_for([]),
        layout_res=None,
    )
    assert m_bt["verdict"] != "PASS"
    assert m_bt["geometry_comparable"] is False
    assert any(it["code"] == "GEOMETRY_CORRUPT_POUR_CONTOUR" for it in m_bt["geometry_unsupported_items"])

    # 3e. Corrupt board outline (collapsed 2-vertex outline) -> disclosed, NEVER PASS!
    d_out = tmp_path / "corrupt_outline"
    shutil.copytree(routed, d_out)
    _mutate_single_record(
        d_out,
        rec_type="POLY",
        predicate=lambda _h, b: int(b.get("layerId", 0)) == 11 or b.get("polyType") == "BOARD_OUTLINE",
        mutator=lambda _h, b, _l: b.__setitem__("path", [0.0, 0.0, "L", 100.0, 0.0]),
    )
    m_out = measure_board_candidate(
        d_out,
        baseline_pcb=base_pcb,
        frozen_required_nets=req_nets,
        vplan=_plan_for([], preserve_outline=False),
        layout_res=None,
    )
    assert m_out["verdict"] != "PASS"
    assert m_out["geometry_comparable"] is False
    assert any(u["code"] == "OUTLINE_GEOMETRY_UNSUPPORTED" for u in m_out["unmeasured_geometry"])


    # 3f. ARC curve token in pour path & via unusedInnerLayers -> explicitly disclosed, NEVER PASS!
    d_arc = tmp_path / "unsup_arc_pour"
    shutil.copytree(routed, d_arc)
    _mutate_single_record(
        d_arc,
        rec_type="POUR",
        predicate=lambda _h, b: b.get("name") == "POUR_L1_GND",
        mutator=lambda _h, b, _l: b.__setitem__(
            "path",
            [[30.0, 30.0, "L", 1570.0, 30.0, "ARC", 90.0, 1570.0, 970.0, "L", 30.0, 970.0, 30.0, 30.0]],
        ),
    )
    m_arc = measure_board_candidate(d_arc, baseline_pcb=base_pcb, frozen_required_nets=req_nets, vplan=_plan_for([]), layout_res=None)
    assert m_arc["verdict"] != "PASS" and m_arc["geometry_comparable"] is False
    assert any(
        it["code"] == "GEOMETRY_UNSUPPORTED_POUR_CONTOUR" and "UNSUPPORTED_TOKEN:ARC" in it.get("unsupported_tokens", [])
        for it in m_arc["geometry_unsupported_items"]
    )

    d_uil = tmp_path / "unsup_via_unused_inner"
    shutil.copytree(routed, d_uil)
    _mutate_single_record(
        d_uil,
        rec_type="VIA",
        predicate=lambda h, _b: h.get("id") == sample_via.via_id,
        mutator=lambda _h, b, _l: b.__setitem__("unusedInnerLayers", [15]),
    )
    m_uil = measure_board_candidate(d_uil, baseline_pcb=base_pcb, frozen_required_nets=req_nets, vplan=_plan_for([sample_via.net]), layout_res=None)
    assert m_uil["verdict"] == "FAIL" and m_uil["geometry_comparable"] is False
    assert any(v["code"] == "IMMUTABLE_LOCKED_NET_CHANGED" for v in m_uil["immutable_violations"])
    assert any(u["code"] == "LOCKED_NET_GEOMETRY_UNSUPPORTED" for u in m_uil["unmeasured_geometry"])

    # 3g. Component angle normalization boundary (360==0, -90==270, +0.004 same, +0.01 different)
    d_ang0 = tmp_path / "ang_360"
    d_ang_eps = tmp_path / "ang_eps"
    d_ang_big = tmp_path / "ang_big"
    shutil.copytree(routed, d_ang0)
    shutil.copytree(routed, d_ang_eps)
    shutil.copytree(routed, d_ang_big)
    sample_comp = next(iter(base_pcb.components.values()))
    base_geom = _pcb_geometry_fingerprint(base_pcb)
    _mutate_single_record(
        d_ang0,
        rec_type="COMPONENT",
        predicate=lambda h, _b: h.get("id") == sample_comp.comp_id,
        mutator=lambda _h, b, _l: b.__setitem__("angle", float(b.get("angle") or 0.0) + 360.0),
    )
    _mutate_single_record(
        d_ang_eps,
        rec_type="COMPONENT",
        predicate=lambda h, _b: h.get("id") == sample_comp.comp_id,
        mutator=lambda _h, b, _l: b.__setitem__("angle", float(b.get("angle") or 0.0) + 0.004),
    )
    _mutate_single_record(
        d_ang_big,
        rec_type="COMPONENT",
        predicate=lambda h, _b: h.get("id") == sample_comp.comp_id,
        mutator=lambda _h, b, _l: b.__setitem__("angle", float(b.get("angle") or 0.0) + 0.01),
    )
    assert _pcb_geometry_fingerprint(parse_pcb_from_docs(load_project_docs(d_ang0))) == base_geom
    assert _pcb_geometry_fingerprint(parse_pcb_from_docs(load_project_docs(d_ang_eps))) == base_geom
    assert _pcb_geometry_fingerprint(parse_pcb_from_docs(load_project_docs(d_ang_big))) != base_geom


# ---------------------------------------------------------------------------
# 4. Stall / Replay Sequences, Anti-Gaming, Drift Rollback & CLI/MCP Parity
# ---------------------------------------------------------------------------


def _make_endpoint_reversed_copy(src_dir: Path, dst_dir: Path) -> None:
    shutil.copytree(src_dir, dst_dir)
    pcb_file = next(dst_dir.rglob("*.epcb2"))
    lines = pcb_file.read_text(encoding="utf-8").splitlines()
    for idx, ln in enumerate(lines):
        rec = _split_rec(ln)
        if rec and rec[0].get("type") == "LINE":
            h, b, tr = rec
            b["startX"], b["startY"], b["endX"], b["endY"] = b["endX"], b["endY"], b["startX"], b["startY"]
            lines[idx] = _fmt_rec(h, b, tr)
            break
    pcb_file.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _make_longer_valid_copy(src_dir: Path, dst_dir: Path, frac: float = 0.4) -> None:
    """Create a valid board with distinct geometry but strictly WORSE wirelength (no improvement)."""
    shutil.copytree(src_dir, dst_dir)
    pcb_file = next(dst_dir.rglob("*.epcb2"))
    lines = pcb_file.read_text(encoding="utf-8").splitlines()
    hi = _max_ticket(lines)
    # Pick the longest track so different fractions always produce distinct non-crossing overlapping duplicates
    best_rec = None
    best_len = -1.0
    for ln in lines:
        r = _split_rec(ln)
        if r and r[0].get("type") == "LINE" and r[1].get("netName"):
            b = r[1]
            sl = math.hypot(float(b["endX"]) - float(b["startX"]), float(b["endY"]) - float(b["startY"]))
            if sl > best_len:
                best_len = sl
                best_rec = r
    assert best_rec is not None and best_len > 30.0
    h, b, tr = best_rec
    dx, dy = float(b["endX"]) - float(b["startX"]), float(b["endY"]) - float(b["startY"])
    new_b = dict(
        b,
        endX=round(float(b["startX"]) + dx * frac, 3),
        endY=round(float(b["startY"]) + dy * frac, 3),
    )
    new_h = dict(h, id=f"{h['id']}_extra_{int(round(frac * 100))}", ticket=hi + 20)
    lines.append(_fmt_rec(new_h, new_b, tr))
    pcb_file.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _make_broken_open_copy(src_dir: Path, dst_dir: Path, target_net: str = "CTRL_CAP") -> None:
    shutil.copytree(src_dir, dst_dir)
    pcb_file = next(dst_dir.rglob("*.epcb2"))
    lines = pcb_file.read_text(encoding="utf-8").splitlines()
    kept = []
    removed = 0
    for ln in lines:
        rec = _split_rec(ln)
        if rec and rec[0].get("type") == "LINE" and rec[1].get("netName") == target_net:
            removed += 1
            continue
        kept.append(ln)
    assert removed >= 1
    pcb_file.write_text("\n".join(kept) + "\n", encoding="utf-8")


def test_r1_stall_sequences_replay_drift_and_anti_gaming(tmp_path, monkeypatch):
    routed = _build_routed_case1(tmp_path)
    board_a = tmp_path / "board_A"
    shutil.copytree(routed, board_a)

    board_a_rev = tmp_path / "board_A_rev"
    _make_endpoint_reversed_copy(board_a, board_a_rev)

    board_b = tmp_path / "board_B_worse"
    _make_longer_valid_copy(board_a, board_b, frac=0.4)

    board_c = tmp_path / "board_C_worse"
    _make_longer_valid_copy(board_a, board_c, frac=0.8)

    geom_a = _pcb_geometry_fingerprint(parse_pcb_from_docs(load_project_docs(board_a)))
    geom_b = _pcb_geometry_fingerprint(parse_pcb_from_docs(load_project_docs(board_b)))
    geom_c = _pcb_geometry_fingerprint(parse_pcb_from_docs(load_project_docs(board_c)))
    assert len({geom_a, geom_b, geom_c}) == 3

    board_broken = tmp_path / "board_broken"
    _make_broken_open_copy(board_a, board_broken, target_net="CTRL_CAP")

    assert _pcb_geometry_fingerprint(parse_pcb_from_docs(load_project_docs(board_a))) == _pcb_geometry_fingerprint(
        parse_pcb_from_docs(load_project_docs(board_a_rev))
    )
    assert digest(project_files(board_a)) != digest(project_files(board_a_rev))

    def _run_sequence(
        seq_dirs: list[Path],
        out_name: str,
        *,
        stall_rounds: int = 2,
        max_rounds: int = 4,
        max_wall_seconds: float = 60.0,
        vplan: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        call_idx = {"n": 0}

        def _fake_layout(_src: Path, *, out_path: Path, **_kw: Any) -> dict[str, Any]:
            i = min(call_idx["n"], len(seq_dirs) - 1)
            call_idx["n"] += 1
            if out_path.exists():
                shutil.rmtree(out_path)
            shutil.copytree(seq_dirs[i], out_path)
            return {"ok": True, "routing": {"unrouted": []}}

        monkeypatch.setattr(candidate_optimizer, "run_autonomous_layout", _fake_layout)
        strats = [{"id": f"S{i}", "grid_scale": 1.0, "seed_offset": i, "with_ground_stitch": False} for i in range(max_rounds + 1)]
        return optimize_board_candidates(
            board_a,
            out_path=tmp_path / out_name,
            stackup_code="JLC04161H-7628",
            verification_plan=vplan,
            strategies=strats,
            max_rounds=max_rounds,
            stall_rounds=stall_rounds,
            max_wall_seconds=max_wall_seconds,
        )

    # Sequence 1: A -> A (via endpoint reversal: file differs, canonical geometry identical -> duplicate & stall!)
    r_aa = _run_sequence([board_a, board_a_rev], "out_aa", stall_rounds=1, max_rounds=3)
    assert r_aa["verdict"] == "PASS" and r_aa["status"] == "DELIVERED"
    assert r_aa["candidates"][1]["duplicate_geometry"] is True
    assert r_aa["candidates"][1]["decision"] == "KEEP_BASELINE"
    assert r_aa["stop_reason"] == "DUPLICATE_GEOMETRY_AND_STALL"
    assert len(r_aa["candidates"]) == 2  # stopped early at round 1, did not run round 2/3

    # Sequence 2: A -> B -> A (returns to already-seen geometry A -> duplicate & stall at round 2!)
    r_aba = _run_sequence([board_a, board_b, board_a_rev, board_c], "out_aba", stall_rounds=2, max_rounds=4)
    assert r_aba["verdict"] == "PASS" and r_aba["selected_strategy"] == "S0"
    assert r_aba["candidates"][1]["duplicate_geometry"] is False
    assert r_aba["candidates"][2]["duplicate_geometry"] is True
    assert r_aba["stop_reason"] == "DUPLICATE_GEOMETRY_AND_STALL"
    assert len(r_aba["candidates"]) == 3

    # Sequence 3: New geometry without improvement (A -> B -> C) -> geometry change gets ZERO reward, hits STALL_ROUNDS_REACHED
    r_new = _run_sequence([board_a, board_b, board_c], "out_new_no_imp", stall_rounds=2, max_rounds=4)
    assert r_new["verdict"] == "PASS" and r_new["selected_strategy"] == "S0"
    assert r_new["candidates"][1]["duplicate_geometry"] is False and r_new["candidates"][1]["decision"] == "KEEP_BASELINE"
    assert r_new["candidates"][2]["duplicate_geometry"] is False and r_new["candidates"][2]["decision"] == "KEEP_BASELINE"
    assert r_new["stop_reason"] == "STALL_ROUNDS_REACHED"

    # Sequence 4: Genuine target-fault fix (broken A -> repaired A) -> ACCEPT & DELIVERED
    r_fix = _run_sequence([board_broken, board_a], "out_fix", stall_rounds=2, max_rounds=1)
    assert r_fix["verdict"] == "PASS" and r_fix["status"] == "DELIVERED"
    assert r_fix["improved_over_baseline"] is True
    assert r_fix["candidates"][0]["metrics"]["verdict"] == "FAIL"
    assert r_fix["candidates"][1]["decision"] == "ACCEPT"
    assert r_fix["candidates"][1]["reason"] == "RESOLVED_ALL_HARD_CONSTRAINTS"
    assert r_fix["stop_reason"] == "COMPLETED_ROUNDS"

    # Sequence 5: All candidates have confirmed hard violations -> MUST FAIL!
    r_all_bad = _run_sequence([board_broken, board_broken], "out_all_bad", stall_rounds=1, max_rounds=2)
    assert r_all_bad["verdict"] == "FAIL" and r_all_bad["exit_code"] == 1 and r_all_bad["status"] == "INTERMEDIATE_FAIL"

    # Sequence 6: Corrupted candidate rejected while healthy baseline kept -> total PASS
    r_keep = _run_sequence([board_a, board_broken], "out_keep_base", stall_rounds=1, max_rounds=1)
    assert r_keep["verdict"] == "PASS" and r_keep["selected_strategy"] == "S0"
    assert r_keep["candidates"][1]["decision"] == "REJECT"

    # Sequence 6b: Wall-clock budget stop returns WALL_BUDGET_EXHAUSTED with last usable baseline
    r_budget = _run_sequence([board_a, board_b, board_c], "out_wall_budget", stall_rounds=3, max_rounds=3, max_wall_seconds=1e-6)
    assert r_budget["verdict"] == "PASS" and r_budget["stop_reason"] == "WALL_BUDGET_EXHAUSTED" and len(r_budget["candidates"]) == 1

    # Sequence 7: Anti-gaming — compare_candidates MUST reject replacing measured checks with unmeasured gaps!
    base_ok = {
        "geometry_sha256": "g1",
        "verdict": "PASS",
        "passed": True,
        "hard_constraints_passed": True,
        "connectivity_verified": True,
        "unmeasured_connectivity": [],
        "unmeasured_limits": [],
        "unmeasured_geometry": [],
        "immutable_violations": [],
        "unrouted_required_nets": [],
        "unrouted_count": 0,
        "hard_errors": 0,
        "hard_error_codes": [],
        "worst_path_excess_mil": 0.0,
        "return_path_risk_count": 0,
        "critical_via_count": 4,
        "total_track_length_mil": 500.0,
        "warnings_total": 1,
    }
    shorter_unm_geom = {**base_ok, "verdict": "UNMEASURED", "passed": False, "unmeasured_geometry": [{"code": "LOCKED_NET_GEOMETRY_UNSUPPORTED"}], "total_track_length_mil": 100.0}
    c_unm = compare_candidates(base_ok, shorter_unm_geom)
    assert not c_unm["better"] and c_unm["decision"] == "REJECT" and c_unm["reason"] == "UNMEASURED_REGRESSION" and not c_unm["deliverable"]

    faulty_base = {**base_ok, "verdict": "FAIL", "passed": False, "hard_constraints_passed": False, "hard_errors": 1, "hard_error_codes": ["COPPER_OPEN"], "unrouted_count": 1}
    c_fake_fix = compare_candidates(faulty_base, shorter_unm_geom)
    assert not c_fake_fix["better"] and c_fake_fix["decision"] == "REJECT" and c_fake_fix["reason"] == "UNMEASURED_CANDIDATE"

    # Sequence 8: Replay drift injection -> MUST fail REPLAY_PARITY, roll back, and NEVER deliver drifted copy!
    real_measure = candidate_optimizer.measure_board_candidate
    drift_state = {"calls": 0}

    def _drifting_measure(proj_dir: Path, **kw: Any) -> dict[str, Any]:
        drift_state["calls"] += 1
        # Call 1: round0 baseline (broken), Call 2: round1 winner (healthy board_a), Call 3: replay_verify copy -> mutate!
        if drift_state["calls"] == 3:
            _mutate_single_record(
                proj_dir,
                rec_type="POUR",
                predicate=lambda _h, b: b.get("name") == "POUR_L1_GND",
                mutator=lambda _h, b, _l: _rewrite_pour_ring(
                    b,
                    [(30.0, 30.0), (1560.0, 30.0), (1570.0, 970.0), (30.0, 970.0)],
                    explicit_close=True,
                ),
            )
        return real_measure(proj_dir, **kw)

    monkeypatch.setattr(candidate_optimizer, "measure_board_candidate", _drifting_measure)
    out_rdrift = tmp_path / "out_replay_drift"
    r_rdrift = _run_sequence([board_broken, board_a], "out_replay_drift", stall_rounds=2, max_rounds=1, vplan=_plan_for(["GND"]))
    assert r_rdrift["verdict"] == "FAIL" and r_rdrift["exit_code"] == 1
    assert r_rdrift["rolled_back"] is True
    assert "geometry_sha256" in r_rdrift["replay_mismatch_fields"]
    # Delivered output MUST be rolled back to round0 baseline, NOT the drifted replay copy!
    delivered_pcb = parse_pcb_from_docs(load_project_docs(out_rdrift))
    assert _pcb_geometry_fingerprint(delivered_pcb) == _pcb_geometry_fingerprint(parse_pcb_from_docs(load_project_docs(board_broken)))


def test_r1_cli_and_mcp_parity_for_locked_pour_violation_and_clean_pass(tmp_path, capsys, monkeypatch):
    routed = _build_routed_case1(tmp_path)
    board_ok = tmp_path / "cli_board_ok"
    shutil.copytree(routed, board_ok)

    board_bad_pour = tmp_path / "cli_board_bad_pour"
    shutil.copytree(routed, board_bad_pour)
    _mutate_single_record(
        board_bad_pour,
        rec_type="POUR",
        predicate=lambda _h, b: b.get("name") == "POUR_L1_GND",
        mutator=lambda _h, b, _l: _rewrite_pour_ring(
            b,
            [(30.0, 30.0), (1560.0, 30.0), (1570.0, 970.0), (30.0, 970.0)],
            explicit_close=True,
        ),
    )

    vplan_path = tmp_path / "r1_vplan.json"
    vplan_path.write_text(
        json.dumps(
            {
                "schema": VERIFICATION_PLAN_SCHEMA,
                "source": "R1 CLI/MCP parity check",
                "immutable": {"locked_nets": ["GND"], "preserve_outline": True},
                "budget": {"max_rounds": 1, "stall_rounds": 1, "max_wall_seconds": 30.0},
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    # Case A: Candidate 0 healthy, Candidate 1 shifts locked GND pour -> both CLI & MCP reject cand 1 and deliver healthy baseline PASS/0
    def _make_stub(seq: list[Path]):
        cnt = {"i": 0}

        def _stub(_src: Path, *, out_path: Path, **_kw: Any) -> dict[str, Any]:
            idx = min(cnt["i"], len(seq) - 1)
            cnt["i"] += 1
            if out_path.exists():
                shutil.rmtree(out_path)
            shutil.copytree(seq[idx], out_path)
            return {"ok": True, "routing": {"unrouted": []}}

        return _stub

    monkeypatch.setattr(candidate_optimizer, "run_autonomous_layout", _make_stub([board_ok, board_bad_pour]))
    rc_ok = cli_main(
        [
            "auto-layout",
            "--legacy-auto",
            "--path",
            str(board_ok),
            "--out",
            str(tmp_path / "cli_out_ok"),
            "--stackup",
            "JLC04161H-7628",
            "--optimize-candidates",
            "--verification-plan",
            str(vplan_path),
            "--max-rounds",
            "1",
        ]
    )
    cli_ok = json.loads(capsys.readouterr().out)

    monkeypatch.setattr(candidate_optimizer, "run_autonomous_layout", _make_stub([board_ok, board_bad_pour]))
    mcp_ok = dispatch_tool(
        "eda_auto_layout",
        {
            "allow_legacy_auto": True,
            "project_path": str(board_ok),
            "out_path": str(tmp_path / "mcp_out_ok"),
            "stackup_code": "JLC04161H-7628",
            "optimize_candidates": True,
            "verification_plan": str(vplan_path),
            "max_rounds": 1,
        },
    )
    assert rc_ok == 0 and cli_ok["verdict"] == "PASS" and mcp_ok["verdict"] == "PASS" and mcp_ok["exit_code"] == 0
    assert cli_ok["candidates"][1]["decision"] == "REJECT" and cli_ok["candidates"][1]["reason"] == "IMMUTABLE_VIOLATION"
    assert mcp_ok["candidates"][1]["decision"] == "REJECT" and mcp_ok["candidates"][1]["reason"] == "IMMUTABLE_VIOLATION"
    assert cli_ok["geometry_version"] == mcp_ok["geometry_version"] == GEOMETRY_FINGERPRINT_VERSION

    # Case B: All candidates mutate locked GND pour -> both CLI & MCP MUST return FAIL / 1!
    monkeypatch.setattr(candidate_optimizer, "run_autonomous_layout", _make_stub([board_bad_pour, board_bad_pour]))
    rc_fail = cli_main(
        [
            "auto-layout",
            "--legacy-auto",
            "--path",
            str(board_ok),
            "--out",
            str(tmp_path / "cli_out_fail"),
            "--stackup",
            "JLC04161H-7628",
            "--optimize-candidates",
            "--verification-plan",
            str(vplan_path),
            "--max-rounds",
            "1",
        ]
    )
    cli_fail = json.loads(capsys.readouterr().out)

    monkeypatch.setattr(candidate_optimizer, "run_autonomous_layout", _make_stub([board_bad_pour, board_bad_pour]))
    mcp_fail = dispatch_tool(
        "eda_auto_layout",
        {
            "allow_legacy_auto": True,
            "project_path": str(board_ok),
            "out_path": str(tmp_path / "mcp_out_fail"),
            "stackup_code": "JLC04161H-7628",
            "optimize_candidates": True,
            "verification_plan": str(vplan_path),
            "max_rounds": 1,
        },
    )
    assert rc_fail == 1 and cli_fail["verdict"] == "FAIL" and mcp_fail["verdict"] == "FAIL" and mcp_fail["exit_code"] == 1
    assert any(v["code"] == "IMMUTABLE_LOCKED_NET_CHANGED" for v in cli_fail["selected"]["immutable_violations"])
    assert any(v["code"] == "IMMUTABLE_LOCKED_NET_CHANGED" for v in mcp_fail["selected"]["immutable_violations"])


def test_r1_b1_unrelated_inner_layer_track_does_not_mutate_locked_net_via_signature(tmp_path):
    """R1-B1 regression: adding a track on an UNRELATED net on inner layer 17 must NEVER trigger
    IMMUTABLE_LOCKED_NET_CHANGED on locked GND via signature."""
    routed = _build_routed_case1(tmp_path)
    base_pcb = parse_pcb_from_docs(load_project_docs(routed))
    req_nets = _required_nets_from_pcb(base_pcb)
    base_gnd_sig = _net_copper_signature(base_pcb, "GND")
    base_geom = _pcb_geometry_fingerprint(base_pcb)
    assert any(v.net == "GND" for v in base_pcb.vias)

    mut_dir = tmp_path / "r1_b1_unrelated_l17"
    shutil.copytree(routed, mut_dir)
    # Add a track on an UNRELATED net on inner layer 17 (not previously in active_copper_layers)
    from agent_eda_flow.pcb_writer import PcbPatch, TrackSpec, write_pcb_patch

    write_pcb_patch(
        mut_dir,
        PcbPatch(tracks=[TrackSpec("UNRELATED_NET", 17, 200.0, 200.0, 300.0, 200.0, 8.0)]),
    )
    mut_pcb = parse_pcb_from_docs(load_project_docs(mut_dir))
    mut_gnd_sig = _net_copper_signature(mut_pcb, "GND")
    # Whole-board geometry MUST change (new track added), while locked GND copper signature MUST remain identical!
    assert _pcb_geometry_fingerprint(mut_pcb) != base_geom
    assert mut_gnd_sig["vias"] == base_gnd_sig["vias"]
    assert mut_gnd_sig["sha256"] == base_gnd_sig["sha256"]

    vplan_gnd = load_verification_plan(
        {
            "schema": VERIFICATION_PLAN_SCHEMA,
            "source": "R1-B1 locked GND regression",
            "immutable": {"locked_nets": ["GND"]},
        }
    )
    meas = measure_board_candidate(
        mut_dir,
        baseline_pcb=base_pcb,
        frozen_required_nets=req_nets,
        vplan=vplan_gnd,
        layout_res=None,
    )
    assert not any(v.get("code") == "IMMUTABLE_LOCKED_NET_CHANGED" for v in meas["immutable_violations"])
