"""R6 Unseen Multi-Domain Complex Board Rehearsal & Sealed Blind-Suite Evaluator.

Builds and seals a single-source real 4-layer `.eprj3` board (`Aquila_MultiDomain_DAQ_4L`,
stackup `JLC04161H-7628`) whose schematic (`.esch2`), routed 4-layer PCB (`.epcb2`), firmware
header (`aquila_pins.h`), and provenance manifest (`agent_build_manifest.json`) all come from
ONE unified project:
  - Power domain: `24V -> 5V` TPS54360DDAR buck + `L10` analog bead (`VCC5V -> VCC5V_ANA`);
  - Digital MCU domain: `U20` STM32F103C8T6 (`PA5 = SPI1_CLK` high-speed net, `PA9 = USART1_TX`)
    + firmware header `aquila_pins.h` + testpoint `TP20`;
  - Dual analog conditioning domain: `U30` LM358ADRG Unit A/B + `10k/1nF` RC filters (`fc=15.9kHz`
    verified with real `ngspice` when installed) + testpoints `TP30/TP31`;
  - Repeated 24V industrial DI channels: `2x EL357N + SMAJ33CA` sharing `VDD24V_IN` & `VDD3V3`.

Every rehearsal case (`C00`, `C01`, `C02`, `F01..F08`, `U01`) mutates and runs JOINT verification
(`verify_module_contracts(extract_enet_from_project(pcb_dir), ...)` + `run_tapeout_signoff_file(pcb_dir, ...)`)
on that SAME `.eprj3` project, with target-aware localization scoring (`expected_rules` AND `expected_target`).

Honesty boundary:
  - Built-in rehearsal strictly reports `suite_kind="public_rehearsal"` and
    `independent_blind_test_status="UNMEASURED"` until an independent reviewer supplies an
    external sealed blind bundle to `evaluate_sealed_blind_bundle(...)`.
"""

from __future__ import annotations

import copy
import json
import math
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .blocks import instantiate_block
from .eprj3_parser import extract_enet_from_project, load_project_docs, parse_pcb_from_docs
from .evidence import digest
from .failure_diagnosis import diagnose_failure_evidence
from .module_contracts import CONTRACT_SCHEMA, verify_module_contracts
from .pcb_writer import PcbPatch, PlacementUpdate, PourSpec, TrackSpec, ViaSpec, write_pcb_patch
from .provenance import compute_spec_sha256
from .sch_builder import build_schematic_from_spec
from .signoff_engine import run_signoff_file
from .spice_verify import SPEC_SCHEMA, find_ngspice
from .tapeout_signoff import run_tapeout_signoff_file

BLIND_SUITE_SCHEMA = "agent-eda-flow/blind-suite-report/v1"


# ---------------------------------------------------------------------------
# Real `.epcb2` / `.esch2` Record Parsing & Single-Source `.eprj3` Mutators
# ---------------------------------------------------------------------------


def _split_rec(line: str) -> tuple[dict[str, Any], dict[str, Any], str] | None:
    if "||" not in line:
        return None
    hs, rest = line.split("||", 1)
    tr = "|" if rest.endswith("|") else ""
    bs = rest[:-1] if tr else rest
    if not bs.strip():
        return None
    try:
        h = json.loads(hs)
        b = json.loads(bs)
    except json.JSONDecodeError:
        return None
    if not isinstance(h, dict) or not isinstance(b, dict):
        return None
    return h, b, tr


def _fmt_rec(h: dict[str, Any], b: dict[str, Any], tr: str) -> str:
    return json.dumps(h, separators=(",", ":"), ensure_ascii=False) + "||" + json.dumps(b, separators=(",", ":"), ensure_ascii=False) + tr


def _refresh_spec_provenance(proj_dir: Path, spec_data: dict[str, Any]) -> None:
    """Persist updated `agent_sch_spec.json` and sync `spec_sha256` in manifest & `.eprj3` config."""
    spec_path = proj_dir / "agent_sch_spec.json"
    spec_path.write_text(json.dumps(spec_data, indent=2, ensure_ascii=False), encoding="utf-8")
    new_sha = compute_spec_sha256(spec_data)

    man_path = proj_dir / "agent_build_manifest.json"
    if man_path.is_file():
        man = json.loads(man_path.read_text(encoding="utf-8"))
        man["spec_sha256"] = new_sha
        man_path.write_text(json.dumps(man, indent=2, ensure_ascii=False), encoding="utf-8")

    for eprj in proj_dir.glob("*.eprj3"):
        if eprj.is_file():
            cfg = json.loads(eprj.read_text(encoding="utf-8"))
            if isinstance(cfg.get("config"), dict) and isinstance(cfg["config"].get("agent_eda_flow"), dict):
                cfg["config"]["agent_eda_flow"]["spec_sha256"] = new_sha
                eprj.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")


def _clear_silk_overlaps(pcb_dir: Path) -> None:
    """Relocate any residual S4_SILK_OVER_PAD silkscreen text to a verified pad/via-free spot (0 copper edits)."""
    s4_chk = run_signoff_file(pcb_dir)
    silk_items = {
        str(f.get("item") or "")
        for f in (s4_chk.get("findings") or [])
        if str(f.get("gate") or "") == "S4_SILK_OVER_PAD" and str(f.get("severity") or "").lower() in {"error", "blocker"}
    }
    if not silk_items:
        return
    pcb_now = parse_pcb_from_docs(load_project_docs(pcb_dir))
    bx0, by0, bx1, by1 = pcb_now.board_bbox
    all_obstacles: list[tuple[float, float, float, float]] = []
    for c in pcb_now.components.values():
        for p in c.pads:
            hw = max(p.width, p.height) * 0.5 + 56.0
            all_obstacles.append((p.x - hw, p.y - hw, p.x + hw, p.y + hw))
    for v in pcb_now.vias:
        r = v.via_d * 0.5 + 48.0
        all_obstacles.append((v.x - r, v.y - r, v.x + r, v.y + r))
    updates: dict[str, PlacementUpdate] = {}
    for des in sorted(silk_items):
        comp = pcb_now.components.get(des)
        if comp is None:
            continue
        chosen: tuple[float, float] | None = None
        for radius in range(60, 480, 30):
            for angle_deg in range(0, 360, 30):
                rad = math.radians(angle_deg)
                cx = comp.x + radius * math.cos(rad)
                cy = comp.y + radius * math.sin(rad)
                if not (bx0 + 90.0 <= cx <= bx1 - 90.0 and by0 + 90.0 <= cy <= by1 - 90.0):
                    continue
                if not any(ox0 <= cx <= ox1 and oy0 <= cy <= oy1 for ox0, oy0, ox1, oy1 in all_obstacles):
                    chosen = (round(cx, 1), round(cy, 1))
                    all_obstacles.append((cx - 55.0, cy - 35.0, cx + 55.0, cy + 35.0))
                    break
            if chosen is not None:
                break
        if chosen is not None:
            updates[des] = PlacementUpdate(
                x=comp.x,
                y=comp.y,
                angle=comp.angle,
                layer_id=comp.layer_id,
                silk_x=chosen[0],
                silk_y=chosen[1],
                silk_angle=0.0,
                silk_mirror=False,
            )
    if updates:
        write_pcb_patch(pcb_dir, PcbPatch(placements=updates), target_pcb_uuid=pcb_now.uuid)


def _renumber_eprj3_project(src_dir: Path, dst_dir: Path, ref_map: dict[str, str]) -> None:
    """Apply a bijective component designator renumbering across `.esch2`, `.epcb2`, and spec/provenance."""
    if dst_dir.exists():
        shutil.rmtree(dst_dir)
    shutil.copytree(src_dir, dst_dir)

    for doc_file in list(dst_dir.rglob("*.esch2")) + list(dst_dir.rglob("*.epcb2")):
        out_lines: list[str] = []
        for ln in doc_file.read_text(encoding="utf-8").splitlines():
            parsed = _split_rec(ln)
            if parsed is not None:
                h, b, tr = parsed
                rtype = h.get("type")
                if rtype == "ATTR" and b.get("key") == "Designator":
                    old_v = str(b.get("value") or "")
                    if old_v in ref_map:
                        b["value"] = ref_map[old_v]
                        out_lines.append(_fmt_rec(h, b, tr))
                        continue
                elif rtype == "STRING" and str(b.get("text") or "") in ref_map:
                    b["text"] = ref_map[str(b["text"])]
                    out_lines.append(_fmt_rec(h, b, tr))
                    continue
            out_lines.append(ln)
        doc_file.write_text("\n".join(out_lines) + "\n", encoding="utf-8")

    spec_p = dst_dir / "agent_sch_spec.json"
    if spec_p.is_file():
        sp = json.loads(spec_p.read_text(encoding="utf-8"))
        for p in sp.get("parts") or []:
            if p.get("id") in ref_map:
                p["id"] = ref_map[p["id"]]
        _refresh_spec_provenance(dst_dir, sp)
    _clear_silk_overlaps(dst_dir)


def _rename_nets_in_eprj3_project(src_dir: Path, dst_dir: Path, net_map: dict[str, str]) -> None:
    """Consistently rename nets across `.esch2`, `.epcb2` (NET/PAD_NET/LINE/VIA/POUR/ARC), and spec/provenance."""
    if dst_dir.exists():
        shutil.rmtree(dst_dir)
    shutil.copytree(src_dir, dst_dir)

    for sch_file in dst_dir.rglob("*.esch2"):
        out_lines: list[str] = []
        for ln in sch_file.read_text(encoding="utf-8").splitlines():
            parsed = _split_rec(ln)
            if parsed is not None:
                h, b, tr = parsed
                rtype = h.get("type")
                changed = False
                if rtype == "ATTR" and b.get("key") in {"NET", "Net", "Name", "Global Net Name", "Symbol"}:
                    old_v = str(b.get("value") or "")
                    if old_v in net_map:
                        b["value"] = net_map[old_v]
                        changed = True
                elif rtype == "META":
                    if str(b.get("title") or "") in net_map:
                        b["title"] = net_map[str(b["title"])]
                        changed = True
                    attrs = b.get("attributes")
                    if isinstance(attrs, dict):
                        for ak in ("Global Net Name", "Name", "NET", "Net"):
                            if str(attrs.get(ak) or "") in net_map:
                                attrs[ak] = net_map[str(attrs[ak])]
                                changed = True
                elif isinstance(b.get("netName"), str) and b["netName"] in net_map:
                    b["netName"] = net_map[b["netName"]]
                    changed = True
                if changed:
                    out_lines.append(_fmt_rec(h, b, tr))
                    continue
            out_lines.append(ln)
        sch_file.write_text("\n".join(out_lines) + "\n", encoding="utf-8")

    for pcb_file in dst_dir.rglob("*.epcb2"):
        out_lines = []
        for ln in pcb_file.read_text(encoding="utf-8").splitlines():
            parsed = _split_rec(ln)
            if parsed is not None:
                h, b, tr = parsed
                rtype = h.get("type")
                changed = False
                if rtype == "NET":
                    try:
                        nid = json.loads(str(h.get("id") or ""))
                        if isinstance(nid, list) and len(nid) >= 2 and str(nid[1]) in net_map:
                            nid[1] = net_map[str(nid[1])]
                            h["id"] = json.dumps(nid, separators=(",", ":"), ensure_ascii=False)
                            changed = True
                    except json.JSONDecodeError:
                        pass
                    if isinstance(b.get("netName"), str) and b["netName"] in net_map:
                        b["netName"] = net_map[b["netName"]]
                        changed = True
                elif rtype == "PAD_NET" and str(b.get("padNet") or "") in net_map:
                    b["padNet"] = net_map[str(b["padNet"])]
                    changed = True
                elif isinstance(b.get("netName"), str) and b["netName"] in net_map:
                    b["netName"] = net_map[b["netName"]]
                    changed = True
                if changed:
                    out_lines.append(_fmt_rec(h, b, tr))
                    continue
            out_lines.append(ln)
        pcb_file.write_text("\n".join(out_lines) + "\n", encoding="utf-8")

    spec_p = dst_dir / "agent_sch_spec.json"
    if spec_p.is_file():
        sp = json.loads(spec_p.read_text(encoding="utf-8"))
        for p in sp.get("parts") or []:
            pins = p.get("pins") or {}
            for k, v in list(pins.items()):
                if v in net_map:
                    pins[k] = net_map[v]
        _refresh_spec_provenance(dst_dir, sp)


def _mutate_eprj3_pin_nets(src_dir: Path, dst_dir: Path, pin_changes: dict[tuple[str, str], str]) -> None:
    """Mutate specific `(designator, pin_num) -> new_net` bindings directly in `.epcb2` `PAD_NET`."""
    if dst_dir.exists():
        shutil.rmtree(dst_dir)
    shutil.copytree(src_dir, dst_dir)

    pcb_file = next(dst_dir.rglob("*.epcb2"))
    raw_lines = pcb_file.read_text(encoding="utf-8").splitlines()
    # Map component id -> designator from ATTR records
    cid_to_des: dict[str, str] = {}
    existing_nets: set[str] = set()
    max_ticket = 1
    for ln in raw_lines:
        parsed = _split_rec(ln)
        if parsed is None:
            continue
        h, b, _tr = parsed
        max_ticket = max(max_ticket, int(h.get("ticket") or 0))
        if h.get("type") == "ATTR" and b.get("key") == "Designator":
            pid = str(b.get("parentId") or "")
            if pid:
                cid_to_des[pid] = str(b.get("value") or "")
        elif h.get("type") == "NET":
            try:
                nid = json.loads(str(h.get("id") or ""))
                if isinstance(nid, list) and len(nid) >= 2:
                    existing_nets.add(str(nid[1]))
            except json.JSONDecodeError:
                pass

    out_lines: list[str] = []
    added_nets: set[str] = set()
    for ln in raw_lines:
        parsed = _split_rec(ln)
        if parsed is not None:
            h, b, tr = parsed
            if h.get("type") == "PAD_NET":
                try:
                    arr = json.loads(str(h.get("id") or ""))
                    if isinstance(arr, list) and len(arr) >= 3:
                        des = cid_to_des.get(str(arr[1]), "")
                        pnum = str(arr[2])
                        if (des, pnum) in pin_changes:
                            new_net = pin_changes[(des, pnum)]
                            b["padNet"] = new_net
                            if new_net and new_net != "NC" and new_net not in existing_nets:
                                added_nets.add(new_net)
                            out_lines.append(_fmt_rec(h, b, tr))
                            continue
                except json.JSONDecodeError:
                    pass
        out_lines.append(ln)

    for net in sorted(added_nets):
        max_ticket += 1
        h = {"type": "NET", "ticket": max_ticket, "id": json.dumps(["NET", net], separators=(",", ":"))}
        b = {"netType": None, "specialColor": None, "retLine": True, "differentialName": None, "isPositive": False, "color": None}
        out_lines.append(_fmt_rec(h, b, "|"))
    pcb_file.write_text("\n".join(out_lines) + "\n", encoding="utf-8")


def _remove_component_from_eprj3(proj_dir: Path, target_designator: str) -> None:
    """Remove a component and its ATTR / PAD_NET records directly from `.epcb2` inside `proj_dir`."""
    pcb_file = next(proj_dir.rglob("*.epcb2"))
    raw_lines = pcb_file.read_text(encoding="utf-8").splitlines()
    target_cids: set[str] = set()
    for ln in raw_lines:
        parsed = _split_rec(ln)
        if parsed is not None:
            h, b, _tr = parsed
            if h.get("type") == "ATTR" and b.get("key") == "Designator" and str(b.get("value") or "") == target_designator:
                pid = str(b.get("parentId") or "")
                if pid:
                    target_cids.add(pid)
    if not target_cids:
        raise RuntimeError(f"Component '{target_designator}' not found in {pcb_file}")

    kept: list[str] = []
    for ln in raw_lines:
        parsed = _split_rec(ln)
        if parsed is not None:
            h, b, _tr = parsed
            rtype = h.get("type")
            if rtype == "COMPONENT" and str(h.get("id") or "") in target_cids:
                continue
            if rtype == "ATTR" and str(b.get("parentId") or "") in target_cids:
                continue
            if rtype == "PAD_NET":
                try:
                    arr = json.loads(str(h.get("id") or ""))
                    if isinstance(arr, list) and len(arr) >= 2 and str(arr[1]) in target_cids:
                        continue
                except json.JSONDecodeError:
                    pass
        kept.append(ln)
    pcb_file.write_text("\n".join(kept) + "\n", encoding="utf-8")


def _inject_f05_real_open_and_short(
    src_dir: Path,
    dst_dir: Path,
    *,
    open_net: str,
    short_net_a: str,
    short_net_b: str,
) -> dict[str, Any]:
    """Delete real JSON `LINE` tracks on `open_net` (asserting >0 deleted!) AND bridge `short_net_a <-> short_net_b`."""
    if dst_dir.exists():
        shutil.rmtree(dst_dir)
    shutil.copytree(src_dir, dst_dir)

    pcb_file = next(dst_dir.rglob("*.epcb2"))
    kept: list[str] = []
    deleted_tracks = 0
    for ln in pcb_file.read_text(encoding="utf-8").splitlines():
        parsed = _split_rec(ln)
        if parsed is not None:
            h, b, _tr = parsed
            if h.get("type") == "LINE" and str(b.get("netName") or "") == open_net:
                deleted_tracks += 1
                continue
        kept.append(ln)
    if deleted_tracks <= 0:
        raise RuntimeError(f"F05 injection error: deleted 0 LINE tracks for net '{open_net}' in {pcb_file}")
    pcb_file.write_text("\n".join(kept) + "\n", encoding="utf-8")

    # Add a physical Layer-1 copper bridge connecting two DIFFERENT nets (distinct from `open_net`)!
    pcb_parsed = parse_pcb_from_docs(load_project_docs(dst_dir))
    pad_a = next(p for c in pcb_parsed.components.values() for p in c.pads if p.net == short_net_a and p.layer_id in (1, 12))
    pad_b = next(p for c in pcb_parsed.components.values() for p in c.pads if p.net == short_net_b and p.layer_id in (1, 12))
    write_pcb_patch(
        dst_dir,
        PcbPatch(tracks=[TrackSpec(short_net_a, 1, pad_a.x, pad_a.y, pad_b.x, pad_b.y, 12.0)]),
    )
    return {
        "open_net": open_net,
        "deleted_tracks_count": deleted_tracks,
        "short_nets": [short_net_a, short_net_b],
    }


def _inject_f08_ref_plane_split(
    src_dir: Path,
    dst_dir: Path,
    *,
    signal_net: str,
    slot_width_mil: float = 36.0,
) -> dict[str, Any]:
    """Split the adjacent inner reference-plane pour directly underneath a routed high-speed signal segment."""
    if dst_dir.exists():
        shutil.rmtree(dst_dir)
    shutil.copytree(src_dir, dst_dir)

    pcb = parse_pcb_from_docs(load_project_docs(dst_dir))
    sig_tracks = [t for t in pcb.tracks if t.net == signal_net and t.layer_id in (1, 2)]
    if not sig_tracks:
        raise RuntimeError(f"F08 injection error: no L1/L2 track found for high-speed net '{signal_net}'")
    longest = max(sig_tracks, key=lambda t: math.hypot(t.x2 - t.x1, t.y2 - t.y1))
    seg_len = math.hypot(longest.x2 - longest.x1, longest.y2 - longest.y1)
    if seg_len < 30.0:
        raise RuntimeError(f"F08 injection error: longest '{signal_net}' track is only {seg_len:.1f} mil (< 30 mil)")

    ref_lid = 15 if longest.layer_id == 1 else 16
    mx = 0.5 * (longest.x1 + longest.x2)
    my = 0.5 * (longest.y1 + longest.y2)
    horiz = abs(longest.x2 - longest.x1) >= abs(longest.y2 - longest.y1)
    half_slot = 0.5 * slot_width_mil

    new_pours: list[PourSpec] = []
    split_done = False
    for idx, pr in enumerate(pcb.pours):
        if pr.layer_id != ref_lid or split_done:
            if pr.polygon and len(pr.polygon) >= 3:
                new_pours.append(PourSpec(net=pr.net, layer_id=pr.layer_id, polygon=list(pr.polygon), name=pr.name or f"P{idx}", order=idx))
            continue
        x0, y0, x1, y1 = pr.bbox
        if horiz and (x0 + 20.0 < mx - half_slot) and (mx + half_slot < x1 - 20.0):
            p_a = [(x0, y0), (mx - half_slot, y0), (mx - half_slot, y1), (x0, y1)]
            p_b = [(mx + half_slot, y0), (x1, y0), (x1, y1), (mx + half_slot, y1)]
            new_pours.append(PourSpec(net=pr.net, layer_id=pr.layer_id, polygon=p_a, name=f"{pr.name}_LEFT", order=idx))
            new_pours.append(PourSpec(net=pr.net, layer_id=pr.layer_id, polygon=p_b, name=f"{pr.name}_RIGHT", order=idx + 100))
            split_done = True
        elif (not horiz) and (y0 + 20.0 < my - half_slot) and (my + half_slot < y1 - 20.0):
            p_a = [(x0, y0), (x1, y0), (x1, my - half_slot), (x0, my - half_slot)]
            p_b = [(x0, my + half_slot), (x1, my + half_slot), (x1, y1), (x0, y1)]
            new_pours.append(PourSpec(net=pr.net, layer_id=pr.layer_id, polygon=p_a, name=f"{pr.name}_BOT", order=idx))
            new_pours.append(PourSpec(net=pr.net, layer_id=pr.layer_id, polygon=p_b, name=f"{pr.name}_TOP", order=idx + 100))
            split_done = True
        else:
            if pr.polygon and len(pr.polygon) >= 3:
                new_pours.append(PourSpec(net=pr.net, layer_id=pr.layer_id, polygon=list(pr.polygon), name=pr.name or f"P{idx}", order=idx))

    if not split_done:
        raise RuntimeError(f"F08 injection error: unable to split layer {ref_lid} pour under '{signal_net}' at ({mx:.1f},{my:.1f})")

    write_pcb_patch(dst_dir, PcbPatch(clear_existing_pours=True, pours=new_pours))
    return {
        "signal_net": signal_net,
        "signal_layer": longest.layer_id,
        "reference_layer": ref_lid,
        "slot_width_mil": slot_width_mil,
        "midpoint_mil": [round(mx, 2), round(my, 2)],
    }


def _emit_mitered_l1_polyline(
    net: str,
    pts: list[tuple[float, float]],
    width: float,
    *,
    chamfer: float = 8.0,
) -> list[TrackSpec]:
    """Emit orthogonal/45-deg mitered L1 track segments (eliminating 90-degree corners on high-speed nets)."""
    clean: list[tuple[float, float]] = []
    for p in pts:
        if not clean or math.hypot(p[0] - clean[-1][0], p[1] - clean[-1][1]) > 0.5:
            clean.append((round(p[0], 3), round(p[1], 3)))
    if len(clean) < 2:
        return []
    mitered: list[tuple[float, float]] = [clean[0]]
    for i in range(1, len(clean) - 1):
        p0, p1, p2 = clean[i - 1], clean[i], clean[i + 1]
        v1x, v1y = p1[0] - p0[0], p1[1] - p0[1]
        v2x, v2y = p2[0] - p1[0], p2[1] - p1[1]
        l1 = math.hypot(v1x, v1y)
        l2 = math.hypot(v2x, v2y)
        dot = (v1x * v2x + v1y * v2y) / (l1 * l2) if l1 > 1e-6 and l2 > 1e-6 else 1.0
        if abs(dot) < 0.15 and l1 >= chamfer * 2.2 and l2 >= chamfer * 2.2:
            c = min(chamfer, l1 * 0.35, l2 * 0.35)
            mitered.append((round(p1[0] - v1x / l1 * c, 3), round(p1[1] - v1y / l1 * c, 3)))
            mitered.append((round(p1[0] + v2x / l2 * c, 3), round(p1[1] + v2y / l2 * c, 3)))
        else:
            mitered.append(p1)
    mitered.append(clean[-1])
    return [
        TrackSpec(net=net, layer_id=1, x1=a[0], y1=a[1], x2=b[0], y2=b[1], width=width)
        for a, b in zip(mitered, mitered[1:], strict=False)
        if math.hypot(b[0] - a[0], b[1] - a[1]) > 0.2
    ]


def _author_aquila_4l_fixture(pcb_seed: Path, pcb_out: Path) -> None:
    """Deterministically author a clean 4-layer baseline fixture for R6 blind-suite verification (zero auto-solvers)."""
    if pcb_out.exists():
        shutil.rmtree(pcb_out)
    shutil.copytree(pcb_seed, pcb_out)

    seed_pcb = parse_pcb_from_docs(load_project_docs(pcb_out))
    sorted_refs = sorted(seed_pcb.components.keys())

    # 1. Deterministic single-row placement with generous non-overlapping per-component fanout corridors
    comp_row_y = 2650.0
    x_cursor = 260.0
    placements: dict[str, PlacementUpdate] = {}
    slot_bounds: dict[str, tuple[float, float]] = {}
    for ref in sorted_refs:
        comp = seed_pcb.components[ref]
        if comp.pads:
            xs = [p.x - comp.x for p in comp.pads]
            ys = [p.y - comp.y for p in comp.pads]
            pad_half_w = max(max(abs(v) for v in xs) + 55.0, 85.0)
            pad_half_h = max(max(abs(v) for v in ys) + 55.0, 85.0)
        else:
            pad_half_w, pad_half_h = 85.0, 85.0
        n_active = sum(1 for p in comp.pads if p.net and p.net.upper() not in {"NC", "DNC"})
        half_slot = pad_half_w + max(2, n_active) * 56.0 + 90.0
        cx = round(x_cursor + half_slot, 2)
        cy = comp_row_y
        placements[ref] = PlacementUpdate(
            x=cx,
            y=cy,
            angle=0.0,
            layer_id=1,
            silk_x=cx,
            silk_y=round(cy + pad_half_h + 190.0, 2),
            silk_angle=0.0,
        )
        slot_bounds[ref] = (x_cursor, x_cursor + 2.0 * half_slot)
        x_cursor += 2.0 * half_slot + 90.0

    board_w = round(max(3800.0, x_cursor + 240.0), 2)
    board_h = 3350.0
    write_pcb_patch(
        pcb_out,
        PcbPatch(
            placements=placements,
            board_outline_polygon=[(0.0, 0.0), (board_w, 0.0), (board_w, board_h), (0.0, board_h)],
            clear_existing_tracks=True,
            clear_existing_vias=True,
            clear_existing_pours=True,
        ),
    )

    # 2. Re-read exact world pad coordinates after placement
    pcb = parse_pcb_from_docs(load_project_docs(pcb_out))
    non_gnd_nets = sorted(
        {
            p.net
            for c in pcb.components.values()
            for p in c.pads
            if p.net and p.net.upper() not in {"GND", "NC", "DNC"}
        }
    )
    # Assign each non-GND net an exclusive L4 horizontal bus track with 64 mil pitch (>4W + companion via clearance)
    bus_y_by_net: dict[str, float] = {
        net: round(180.0 + idx * 64.0, 2) for idx, net in enumerate(non_gnd_nets)
    }

    tracks: list[TrackSpec] = []
    vias: list[ViaSpec] = []
    bus_via_xs_by_net: dict[str, list[float]] = {net: [] for net in non_gnd_nets}
    gnd_via_coords: list[tuple[float, float]] = []

    def _net_width(net: str) -> float:
        up = net.upper()
        if up in {"VDD24V", "VCC5V", "BK0_SW"}:
            return 16.0
        return 6.0

    for ref in sorted_refs:
        comp = pcb.components[ref]
        active_pads = [p for p in comp.pads if p.net and p.net.upper() not in {"NC", "DNC"}]
        if not active_pads:
            continue
        p_xs = [p.x for p in comp.pads]
        p_ys = [p.y for p in comp.pads]
        min_px, max_px = min(p_xs), max(p_xs)
        min_py, max_py = min(p_ys), max(p_ys)
        pad_max_hw = max((max(p.width, p.height) * 0.5 for p in comp.pads), default=25.0)
        c_x0, c_x1 = min_px - pad_max_hw - 28.0, max_px + pad_max_hw + 28.0
        c_y0, c_y1 = min_py - pad_max_hw - 28.0, max_py + pad_max_hw + 28.0
        span_x = max_px - min_px
        span_y = max_py - min_py

        # Partition active pads strictly by outward normal side so tracks NEVER cross sibling pads
        left_p: list[Any] = []
        right_p: list[Any] = []
        top_p: list[Any] = []
        bot_p: list[Any] = []
        ep_gnd_pads: list[Any] = []
        for p in active_pads:
            # Central exposed thermal pad (e.g. TPS54360 pin 9 GND EP): direct through-via to L2_GND
            if (
                p.net.upper() == "GND"
                and len(comp.pads) >= 5
                and span_x > 40.0
                and span_y > 40.0
                and (min_px + 20.0 < p.x < max_px - 20.0)
                and (min_py + 20.0 < p.y < max_py - 20.0)
            ):
                ep_gnd_pads.append(p)
                continue
            if span_y <= 25.0:
                # Single horizontal row (2-pin passives / 2-pin headers): exit south directly
                bot_p.append(p)
            elif span_x <= 25.0:
                # Single vertical column: exit left
                left_p.append(p)
            else:
                d_left = p.x - min_px
                d_right = max_px - p.x
                d_bot = p.y - min_py
                d_top = max_py - p.y
                # Prefer top/bottom for 2-row packages (SOIC/SOP where distinct Y rows <= 2 and X cols >= 2)
                distinct_ys = len({round(q.y, 0) for q in comp.pads if not (min_px + 20 < q.x < max_px - 20 and min_py + 20 < q.y < max_py - 20)})
                distinct_xs = len({round(q.x, 0) for q in comp.pads if not (min_px + 20 < q.x < max_px - 20 and min_py + 20 < q.y < max_py - 20)})
                if distinct_ys == 2 and distinct_xs >= 2:
                    if d_top <= d_bot:
                        top_p.append(p)
                    else:
                        bot_p.append(p)
                elif distinct_xs == 2 and distinct_ys >= 2:
                    if d_left <= d_right:
                        left_p.append(p)
                    else:
                        right_p.append(p)
                else:
                    # 4-sided package (e.g. LQFP-48): choose nearest perimeter edge
                    m_edge = min(d_left, d_right, d_bot, d_top)
                    if m_edge == d_top:
                        top_p.append(p)
                    elif m_edge == d_bot:
                        bot_p.append(p)
                    elif m_edge == d_left:
                        left_p.append(p)
                    else:
                        right_p.append(p)

        for ep in ep_gnd_pads:
            vias.append(ViaSpec(net="GND", x=round(ep.x, 2), y=round(ep.y, 2), via_d=24.2, hole_d=12.1))
            gnd_via_coords.append((round(ep.x, 2), round(ep.y, 2)))

        # Sort each side for guaranteed non-crossing nested breakout
        left_p.sort(key=lambda p: p.y)
        right_p.sort(key=lambda p: p.y)
        top_p.sort(key=lambda p: p.x)
        bot_p.sort(key=lambda p: p.x)

        left_lane_idx = 0
        right_lane_idx = 0

        def _alloc_left_lane(_cx0: float = c_x0) -> float:
            nonlocal left_lane_idx
            xl = round(_cx0 - 46.0 - left_lane_idx * 48.0, 2)
            left_lane_idx += 1
            return xl

        def _alloc_right_lane(_cx1: float = c_x1) -> float:
            nonlocal right_lane_idx
            xr = round(_cx1 + 46.0 + right_lane_idx * 48.0, 2)
            right_lane_idx += 1
            return xr

        def _route_pad_to_lane(
            pad: Any,
            waypoints: list[tuple[float, float]],
            lane_x: float,
            _cy0: float = c_y0,
        ) -> None:
            net = str(pad.net)
            if net.upper() == "GND":
                if pad.layer_id == 12 or pad.hole_d > 0.0:
                    return  # THT pad already stitches through L2_GND
                # Drop south along exclusive lane_x to a spacious open GND via shelf well below fine-pitch pins
                gy = round(min(waypoints[-1][1] - 48.0, _cy0 - 260.0), 2)
                full_gnd = [*waypoints, (lane_x, gy)]
                tracks.extend(_emit_mitered_l1_polyline("GND", full_gnd, 6.0))
                vias.append(ViaSpec(net="GND", x=lane_x, y=gy, via_d=24.2, hole_d=12.1))
                gnd_via_coords.append((lane_x, gy))
                return
            yb = bus_y_by_net[net]
            full_pts = [*waypoints, (lane_x, yb)]
            w = _net_width(net)
            tracks.extend(_emit_mitered_l1_polyline(net, full_pts, w))
            vias.append(ViaSpec(net=net, x=lane_x, y=yb, via_d=24.2, hole_d=12.1))
            bus_via_xs_by_net[net].append(lane_x)

        # Strictly planar nested order: bottom -> left/right -> top so outer lanes never cross inner horizontals!
        if len(bot_p) <= 2 and all(abs(a.x - b.x) >= 54.0 for a, b in zip(bot_p, bot_p[1:], strict=False)):
            for p in bot_p:
                if p.net.upper() == "GND":
                    if p.layer_id == 12 or p.hole_d > 0.0:
                        continue
                    _route_pad_to_lane(p, [(p.x, p.y)], p.x)
                else:
                    _route_pad_to_lane(p, [(p.x, p.y)], p.x)
        else:
            # Innermost pins take deepest y & innermost lane; outermost pins wrap over them at shallower y & outer lane!
            bot_left = [p for p in bot_p if p.x <= comp.x]   # ascending x: reversed -> inner-to-outer
            bot_right = [p for p in bot_p if p.x > comp.x]   # ascending x -> inner-to-outer
            n_bl = len(bot_left)
            for k, p in enumerate(reversed(bot_left)):
                yb_f = round(c_y0 - 42.0 - (n_bl - 1 - k) * 34.0, 2)
                xl = _alloc_left_lane()
                _route_pad_to_lane(p, [(p.x, p.y), (p.x, yb_f), (xl, yb_f)], xl)
            n_br = len(bot_right)
            for k, p in enumerate(bot_right):
                yb_f = round(c_y0 - 42.0 - (n_br - 1 - k) * 34.0, 2)
                xr = _alloc_right_lane()
                _route_pad_to_lane(p, [(p.x, p.y), (p.x, yb_f), (xr, yb_f)], xr)

        for p in left_p:
            xl = _alloc_left_lane()
            _route_pad_to_lane(p, [(p.x, p.y), (xl, p.y)], xl)

        for p in right_p:
            xr = _alloc_right_lane()
            _route_pad_to_lane(p, [(p.x, p.y), (xr, p.y)], xr)

        # Top pads: leftmost = lowest y & innermost remaining lane; rightmost = lowest y & innermost remaining lane
        top_left = [p for p in top_p if p.x <= comp.x]
        top_right = [p for p in top_p if p.x > comp.x]
        for k, p in enumerate(top_left):
            yt = round(c_y1 + 42.0 + k * 34.0, 2)
            xl = _alloc_left_lane()
            _route_pad_to_lane(p, [(p.x, p.y), (p.x, yt), (xl, yt)], xl)
        for k, p in enumerate(reversed(top_right)):
            yt = round(c_y1 + 42.0 + k * 34.0, 2)
            xr = _alloc_right_lane()
            _route_pad_to_lane(p, [(p.x, p.y), (p.x, yt), (xr, yt)], xr)

    # 3. Connect each non-GND net's vias horizontally on L4 (layer 2) along its dedicated y_bus
    for net in non_gnd_nets:
        xs = sorted(set(bus_via_xs_by_net[net]))
        if len(xs) >= 2:
            yb = bus_y_by_net[net]
            w = _net_width(net)
            tracks.append(TrackSpec(net=net, layer_id=2, x1=xs[0], y1=yb, x2=xs[-1], y2=yb, width=w))

    # 4. Add companion GND return vias near SPI1_CLK layer transitions (32 mil offset in 64 mil channel)
    for vx in bus_via_xs_by_net.get("SPI1_CLK", ()):
        gy = round(bus_y_by_net["SPI1_CLK"] - 32.0, 2)
        if all(math.hypot(vx - ox, gy - oy) >= 30.0 for ox, oy in [(v.x, v.y) for v in vias]):
            vias.append(ViaSpec(net="GND", x=vx, y=gy, via_d=24.2, hole_d=12.1))
            gnd_via_coords.append((vx, gy))

    # Perimeter GND stitching vias along bottom/top edges (ensuring L2_GND is solidly stitched)
    for sx in range(200, int(board_w) - 180, 900):
        for sy in (90.0, board_h - 90.0):
            if all(math.hypot(sx - v.x, sy - v.y) >= 50.0 for v in vias):
                vias.append(ViaSpec(net="GND", x=float(sx), y=sy, via_d=24.2, hole_d=12.1))

    # Solid L2_GND (15) full-board reference plane + L3 VDD3V3 (16) plane
    pours = [
        PourSpec(
            net="GND",
            layer_id=15,
            polygon=[(45.0, 45.0), (board_w - 45.0, 45.0), (board_w - 45.0, board_h - 45.0), (45.0, board_h - 45.0)],
            name="L2_GND_SOLID",
            order=0,
            fineness=3,
        ),
        PourSpec(
            net="VDD3V3",
            layer_id=16,
            polygon=[(45.0, 45.0), (board_w - 45.0, 45.0), (board_w - 45.0, board_h - 45.0), (45.0, board_h - 45.0)],
            name="L3_VDD3V3_PLANE",
            order=0,
            fineness=3,
        ),
    ]
    write_pcb_patch(
        pcb_out,
        PcbPatch(
            tracks=tracks,
            vias=vias,
            pours=pours,
        ),
    )


# ---------------------------------------------------------------------------
# Single-Source Real 4-Layer `Aquila_MultiDomain_DAQ_4L` Builder
# ---------------------------------------------------------------------------


def build_aquila_multidomain_baseline(work_dir: Path) -> dict[str, Any]:
    """Construct the single-source real 4-layer `.eprj3` `Aquila_MultiDomain_DAQ_4L` baseline & routed PCB."""
    work_dir = Path(work_dir).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)

    parts: list[dict[str, Any]] = []
    buck = instantiate_block("ind.power.buck_24v_5v_tps54360", 0)
    di0 = instantiate_block("ind.io.di_24v_opto_el357n", 0)
    di1 = instantiate_block("ind.io.di_24v_opto_el357n", 1)
    counters: dict[str, int] = {}
    for blk, b_id, sh in ((buck, "blk_pwr", 1), (di0, "blk_di", 2), (di1, "blk_di", 2)):
        for p in blk["parts"]:
            pref = p["ref_prefix"]
            counters[pref] = counters.get(pref, 0) + 1
            fp = p.get("footprint") or ""
            if isinstance(fp, dict):
                fp = "C1206"
            parts.append(
                {
                    "id": f"{pref}{counters[pref]}",
                    "lcsc": p.get("lcsc") or "",
                    "mpn": p.get("mpn") or "",
                    "value": p.get("value") or "",
                    "footprint": fp,
                    "sheet": sh,
                    "block": b_id,
                    "pins": dict(p["pins"]),
                }
            )

    # Explicit 2-pin 2.54 mm probe testpoint footprint (matches C124375 / HDR-TH_2P-P2.54-V-M-1)
    # so headless CI runners without a local EasyEDA SYS_LIB hydrated cache build identically.
    tp_fp: dict[str, Any] = {
        "name": "HDR-TH_2P-P2.54-V-M-1",
        "designator": "TP",
        "pads": [
            [1, -50.0, 0.0, 70.866, 70.866, 43.308],
            [2, 50.0, 0.0, 70.866, 70.866, 43.308],
        ],
        "outline": [-95.43, -45.43, 95.43, 45.43],
        "silks": [],
    }
    tp_pin_defs: dict[str, str] = {"1": "SIG", "2": "GND"}

    # All 4 domains live inside the SAME real `.eprj3` schematic + 4-layer PCB!
    parts.extend(
        [
            {"id": "L10", "lcsc": "C1015", "mpn": "FB0603", "value": "600R@100MHz", "footprint": "L0603", "sheet": 1, "block": "blk_pwr", "pins": {"1": "VCC5V", "2": "VCC5V_ANA"}},
            {
                "id": "U20",
                "lcsc": "C8734",
                "mpn": "STM32F103C8T6",
                "value": "STM32F103C8T6",
                "footprint": "LQFP-48_L7.0-W7.0-P0.50-LS9.0-BL",
                "sheet": 1,
                "block": "blk_mcu",
                "pins": {
                    "1": "VDD3V3",
                    "8": "GND",
                    "9": "VDD3V3",
                    "15": "SPI1_CLK",
                    "23": "GND",
                    "24": "VDD3V3",
                    "30": "USART1_TX",
                    "35": "GND",
                    "36": "VDD3V3",
                    "44": "GND",
                    "47": "GND",
                    "48": "VDD3V3",
                },
            },
            {"id": "C20", "lcsc": "C14663", "value": "100nF", "footprint": "C0603", "sheet": 1, "block": "blk_mcu", "pins": {"1": "VDD3V3", "2": "GND"}},
            {"id": "R20", "lcsc": "C17414", "value": "10k", "footprint": "R0603", "sheet": 1, "block": "blk_mcu", "pins": {"1": "SPI1_CLK", "2": "GND"}},
            {"id": "R21", "lcsc": "C17414", "value": "10k", "footprint": "R0603", "sheet": 1, "block": "blk_mcu", "pins": {"1": "USART1_TX", "2": "GND"}},
            {"id": "TP20", "lcsc": "C124375", "value": "TP_CLK", "footprint": copy.deepcopy(tp_fp), "pin_defs": dict(tp_pin_defs), "dnp": True, "sheet": 1, "block": "blk_mcu", "pins": {"1": "SPI1_CLK", "2": "GND"}},
            {"id": "R30", "lcsc": "C17414", "value": "10k", "footprint": "R0603", "sheet": 2, "block": "blk_ana", "pins": {"1": "ANA_LEFT_IN", "2": "ANA_LEFT_FILT"}},
            {"id": "C30", "lcsc": "C1588", "value": "1nF", "footprint": "C0603", "sheet": 2, "block": "blk_ana", "pins": {"1": "ANA_LEFT_FILT", "2": "GND"}},
            {"id": "R31", "lcsc": "C17414", "value": "10k", "footprint": "R0603", "sheet": 2, "block": "blk_ana", "pins": {"1": "ANA_RIGHT_IN", "2": "ANA_RIGHT_FILT"}},
            {"id": "C31", "lcsc": "C1588", "value": "1nF", "footprint": "C0603", "sheet": 2, "block": "blk_ana", "pins": {"1": "ANA_RIGHT_FILT", "2": "GND"}},
            {
                "id": "U30",
                "lcsc": "C19723730",
                "mpn": "LM358ADRG",
                "value": "LM358ADRG",
                "footprint": "SOIC-8_L4.9-W3.9-P1.27-LS6.0-BL",
                "sheet": 2,
                "block": "blk_ana",
                "pins": {
                    "1": "ANA_LEFT_OUT",
                    "2": "ANA_LEFT_OUT",
                    "3": "ANA_LEFT_FILT",
                    "4": "GND",
                    "5": "ANA_RIGHT_FILT",
                    "6": "ANA_RIGHT_OUT",
                    "7": "ANA_RIGHT_OUT",
                    "8": "VCC5V_ANA",
                },
            },
            {"id": "TP30", "lcsc": "C124375", "value": "TP_L", "footprint": copy.deepcopy(tp_fp), "pin_defs": dict(tp_pin_defs), "dnp": True, "sheet": 2, "block": "blk_ana", "pins": {"1": "ANA_LEFT_OUT", "2": "GND"}},
            {"id": "TP31", "lcsc": "C124375", "value": "TP_R", "footprint": copy.deepcopy(tp_fp), "pin_defs": dict(tp_pin_defs), "dnp": True, "sheet": 2, "block": "blk_ana", "pins": {"1": "ANA_RIGHT_OUT", "2": "GND"}},
            {"id": "R32", "lcsc": "C17414", "value": "100k", "footprint": "R0603", "sheet": 2, "block": "blk_ana", "pins": {"1": "ANA_LEFT_IN", "2": "GND"}},
            {"id": "R33", "lcsc": "C17414", "value": "100k", "footprint": "R0603", "sheet": 2, "block": "blk_ana", "pins": {"1": "ANA_RIGHT_IN", "2": "GND"}},
            {"id": "R40", "lcsc": "C17414", "value": "10k", "footprint": "R0603", "sheet": 1, "block": "blk_pwr", "pins": {"1": "VDD24V", "2": "VDD24V_IN"}},
            {"id": "R41", "lcsc": "C17414", "value": "10k", "footprint": "R0603", "sheet": 2, "block": "blk_di", "pins": {"1": "INPUT_SW0", "2": "GND"}},
            {"id": "R42", "lcsc": "C17414", "value": "10k", "footprint": "R0603", "sheet": 2, "block": "blk_di", "pins": {"1": "INPUT_SW1", "2": "GND"}},
            {"id": "R43", "lcsc": "C17414", "value": "10k", "footprint": "R0603", "sheet": 2, "block": "blk_di", "pins": {"1": "MCU_INPUT0", "2": "GND"}},
            {"id": "R44", "lcsc": "C17414", "value": "10k", "footprint": "R0603", "sheet": 2, "block": "blk_di", "pins": {"1": "MCU_INPUT1", "2": "GND"}},
        ]
    )

    spec = {
        "schema": "agent-eda-flow/sch-spec/v1",
        "board_name": "Aquila_MultiDomain_DAQ_4L",
        "board": {"width_mil": 3800, "height_mil": 2600, "layers": 4, "stackup": "JLC04161H-7628"},
        "sheets": ["01_Power_and_MCU", "02_Analog_and_DI"],
        "blocks": [
            {"id": "blk_pwr", "title": "24V to 5V Buck Power", "sheet": 1},
            {"id": "blk_mcu", "title": "STM32F103 Digital Core", "sheet": 1},
            {"id": "blk_ana", "title": "Dual Analog Conditioning", "sheet": 2},
            {"id": "blk_di", "title": "Dual 24V Isolated DI", "sheet": 2},
        ],
        "parts": parts,
    }

    pcb_seed = work_dir / "aquila_4l_seed"
    if pcb_seed.exists():
        shutil.rmtree(pcb_seed)
    b_res = build_schematic_from_spec(spec, pcb_seed, use_client_lib=False)
    if not b_res.get("ok"):
        raise RuntimeError(f"Failed to build unified Aquila 4L schematic: {b_res.get('netlist_and_pinmux_audit')}")

    pcb_routed = work_dir / "aquila_4l_routed"
    _author_aquila_4l_fixture(pcb_seed, pcb_routed)
    _clear_silk_overlaps(pcb_routed)
    so_base = run_tapeout_signoff_file(pcb_routed, strict_freshness=True)
    if so_base.get("verdict") != "PASS":
        raise RuntimeError(f"Failed to verify unified Aquila 4L baseline signoff cleanly: {so_base}")
    s4_base = run_signoff_file(pcb_routed)
    s4_base_errs = [f for f in (s4_base.get("findings") or []) if str(f.get("severity", "")).lower() in {"error", "blocker"}]
    if s4_base_errs:
        raise RuntimeError(f"Unified Aquila 4L baseline has 4th-order signoff errors: {s4_base_errs}")

    fw_header = work_dir / "aquila_pins.h"
    fw_header.write_text(
        "#define BOARD_SPI1_CLK_PIN PA5\n#define BOARD_USART1_TX_PIN PA9\n",
        encoding="utf-8",
    )

    contract = {
        "schema": CONTRACT_SCHEMA,
        "modules": [
            {
                "id": "aquila_buck_24v_5v",
                "kind": "power",
                "datasheet_source": "TI TPS54360 SLVSBB4E §8.2.2 (Vref=0.80V)",
                "regulator_mpn": "TPS54360",
                "vin_range_v": [8.0, 36.0],
                "target_vout_v": 5.0,
                "vout_tol_rel": 0.03,
                "vref_v": 0.80,
                "vin_net": "VDD24V",
                "vout_net": "VCC5V",
                "vin_pin": "2",
                "sw_pin": "8",
                "fb_pin": "5",
                "en_pin": "3",
                "min_output_caps": 2,
                "load_domains": [{"ref": "U30", "pin": "8", "expected_net": "VCC5V"}],
            },
            {
                "id": "aquila_mcu_digital",
                "kind": "digital_interface",
                "datasheet_source": "ST DS5319 STM32F103C8T6 Table 5",
                "mcu_mpn": "STM32F103C8T6",
                "signals": [
                    {"role": "SPI1_CLK", "gpio": "PA5", "net": "SPI1_CLK", "testpoint_required": True},
                    {"role": "USART1_TX", "gpio": "PA9", "net": "USART1_TX"},
                ],
            },
            {
                "id": "aquila_ana_left",
                "kind": "analog_channel",
                "datasheet_source": "TI LM358A & RC fc=15.9kHz",
                "input_net": "ANA_LEFT_IN",
                "output_net": "ANA_LEFT_OUT",
                "forbidden_cross_nets": ["ANA_RIGHT_OUT"],
                "opamp_mpn": "LM358",
                "opamp_unit": "A",
                "testpoint_nets": ["ANA_LEFT_OUT"],
                "spice_spec": {
                    "schema": SPEC_SCHEMA,
                    "name": "aquila_l_rc",
                    "focus_net": "ANA_LEFT_FILT",
                    "stim_net": "ANA_LEFT_IN",
                    "limit_source": "1 / (2*pi*10k*1nF) = 15915.49 Hz",
                    "assertions": [{"id": "FC_L", "metric": "f_3db_hz", "target": 15915.49, "rel_tol": 0.02}],
                },
            },
            {
                "id": "aquila_ana_right",
                "kind": "analog_channel",
                "datasheet_source": "TI LM358A",
                "input_net": "ANA_RIGHT_IN",
                "output_net": "ANA_RIGHT_OUT",
                "forbidden_cross_nets": ["ANA_LEFT_OUT"],
                "opamp_mpn": "LM358",
                "opamp_unit": "B",
                "testpoint_nets": ["ANA_RIGHT_OUT"],
            },
            {
                "id": "aquila_di_24v_array",
                "kind": "repeated_channel",
                "datasheet_source": "EL357N + SMAJ33CA 24V industrial DI",
                "shared_nets": ["VDD24V_IN", "VDD3V3"],
                "channels": [
                    {"id": "CH0", "entry_net": "INPUT_SW0", "exit_net": "MCU_INPUT0"},
                    {"id": "CH1", "entry_net": "INPUT_SW1", "exit_net": "MCU_INPUT1"},
                ],
            },
        ],
    }

    extracted_enet = extract_enet_from_project(pcb_routed)
    return {
        "board_name": "Aquila_MultiDomain_DAQ_4L",
        "single_source_eprj3": True,
        "pcb_dir": pcb_routed,
        "enet": extracted_enet,
        "contract": contract,
        "firmware_path": fw_header,
    }


def _find_ch1_tvs_and_opto(enet: dict[str, Any]) -> tuple[str, list[tuple[str, str]]]:
    tvs_des = ""
    mcu_in1_pins: list[tuple[str, str]] = []
    for comp in (enet.get("components") or {}).values():
        props = comp.get("props") or {}
        des = str(props.get("Designator") or "")
        mpn = str(props.get("Manufacturer Part") or "")
        pinfo = comp.get("pinInfoMap") or {}
        if "SMAJ33CA" in mpn.upper() and any(str((v or {}).get("net") or "") == "INPUT_SW1" for v in pinfo.values()):
            tvs_des = des
        for pnum, pv in pinfo.items():
            if str((pv or {}).get("net") or "") == "MCU_INPUT1":
                mcu_in1_pins.append((des, str(pnum)))
    if not tvs_des or not mcu_in1_pins:
        raise RuntimeError(f"Could not locate CH1 TVS ({tvs_des}) or MCU_INPUT1 pins ({mcu_in1_pins})")
    return tvs_des, mcu_in1_pins


def _build_sealed_cases(baseline: dict[str, Any], work_dir: Path) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Build all 12 sealed single-source `.eprj3` cases separately from sealed answer keys."""
    work_dir.mkdir(parents=True, exist_ok=True)
    base_pcb = Path(baseline["pcb_dir"])
    base_enet = baseline["enet"]
    base_contract = baseline["contract"]
    base_fw = Path(baseline["firmware_path"])

    cases_inputs: list[dict[str, Any]] = []
    answer_key: dict[str, dict[str, Any]] = {}

    def _add(case_id: str, kind: str, payload: dict[str, Any], expected: dict[str, Any]) -> None:
        cases_inputs.append({"case_id": case_id, "kind": kind, **payload})
        answer_key[case_id] = expected

    # C00: Baseline known-good (single real .eprj3 -> joint module + PCB signoff)
    _add(
        "C00_baseline_good",
        "normal",
        {"pcb_dir": base_pcb, "contract": copy.deepcopy(base_contract), "firmware_path": base_fw, "strict_freshness": True},
        {"expected_verdict": "PASS", "expected_rules": []},
    )

    # C01: Semantically equivalent variant 1 — full bijective refdes renumbering inside the SAME `.eprj3`!
    pcb_c01 = work_dir / "case_c01_renumbered"
    ref_map: dict[str, str] = {}
    for comp in base_enet["components"].values():
        old = str((comp.get("props") or {}).get("Designator") or "")
        prefix = "".join(ch for ch in old if ch.isalpha())
        num = "".join(ch for ch in old if ch.isdigit()) or "0"
        ref_map[old] = f"{prefix}{int(num) + 100}"
    _renumber_eprj3_project(base_pcb, pcb_c01, ref_map)
    _clear_silk_overlaps(pcb_c01)
    c_ren = copy.deepcopy(base_contract)
    c_ren["modules"][0]["load_domains"][0]["ref"] = ref_map["U30"]
    _add(
        "C01_equiv_refdes_renumbered",
        "equivalent",
        {"pcb_dir": pcb_c01, "contract": c_ren, "firmware_path": base_fw, "strict_freshness": True},
        {"expected_verdict": "PASS", "expected_rules": []},
    )

    # C02: Semantically equivalent variant 2 — consistent net renaming inside the SAME `.eprj3`!
    net_map = {
        "VDD24V": "BUS_24V_MAIN",
        "VCC5V": "RAIL_5V_SYS",
        "VCC5V_ANA": "RAIL_5V_AVDD",
        "ANA_LEFT_IN": "CH_A_IN",
        "ANA_LEFT_FILT": "CH_A_LPF",
        "ANA_LEFT_OUT": "CH_A_OUT",
        "ANA_RIGHT_IN": "CH_B_IN",
        "ANA_RIGHT_FILT": "CH_B_LPF",
        "ANA_RIGHT_OUT": "CH_B_OUT",
        "DI0_LED": "ISO0_ANODE",
        "DI1_LED": "ISO1_ANODE",
    }
    pcb_c02 = work_dir / "case_c02_net_renamed"
    _rename_nets_in_eprj3_project(base_pcb, pcb_c02, net_map)
    c_net = copy.deepcopy(base_contract)
    c_net["modules"][0]["vin_net"] = net_map["VDD24V"]
    c_net["modules"][0]["vout_net"] = net_map["VCC5V"]
    c_net["modules"][0]["load_domains"][0]["expected_net"] = net_map["VCC5V"]
    c_net["modules"][2]["input_net"] = net_map["ANA_LEFT_IN"]
    c_net["modules"][2]["output_net"] = net_map["ANA_LEFT_OUT"]
    c_net["modules"][2]["forbidden_cross_nets"] = [net_map["ANA_RIGHT_OUT"]]
    c_net["modules"][2]["testpoint_nets"] = [net_map["ANA_LEFT_OUT"]]
    c_net["modules"][2]["spice_spec"]["focus_net"] = net_map["ANA_LEFT_FILT"]
    c_net["modules"][2]["spice_spec"]["stim_net"] = net_map["ANA_LEFT_IN"]
    c_net["modules"][3]["input_net"] = net_map["ANA_RIGHT_IN"]
    c_net["modules"][3]["output_net"] = net_map["ANA_RIGHT_OUT"]
    c_net["modules"][3]["forbidden_cross_nets"] = [net_map["ANA_LEFT_OUT"]]
    c_net["modules"][3]["testpoint_nets"] = [net_map["ANA_RIGHT_OUT"]]
    _add(
        "C02_equiv_net_renamed",
        "equivalent",
        {"pcb_dir": pcb_c02, "contract": c_net, "firmware_path": base_fw, "strict_freshness": True},
        {"expected_verdict": "PASS", "expected_rules": []},
    )

    # F01: Power domain fault directly in `.eprj3` (U30 pin 8 -> VDD24V)
    pcb_f01 = work_dir / "case_f01_power_domain"
    _mutate_eprj3_pin_nets(base_pcb, pcb_f01, {("U30", "8"): "VDD24V"})
    _add(
        "F01_power_wrong_domain",
        "single_fault",
        {"pcb_dir": pcb_f01, "contract": copy.deepcopy(base_contract), "firmware_path": base_fw, "strict_freshness": False},
        {"expected_verdict": "FAIL", "expected_rules": ["MOD_PWR_WRONG_DOMAIN"], "expected_target": "U30"},
    )

    # F02: PinMux & firmware drift directly in `.eprj3` (SPI1_CLK moved from PA5/pin15 to PA9/pin30)
    pcb_f02 = work_dir / "case_f02_pinmux_drift"
    _mutate_eprj3_pin_nets(base_pcb, pcb_f02, {("U20", "30"): "SPI1_CLK", ("U20", "15"): "NC"})
    _add(
        "F02_pinmux_firmware_drift",
        "single_fault",
        {"pcb_dir": pcb_f02, "contract": copy.deepcopy(base_contract), "firmware_path": base_fw, "strict_freshness": False},
        {"expected_verdict": "FAIL", "expected_rules": ["MOD_DIG_SIGNAL_MISMATCH", "MOD_DIG_FIRMWARE_DRIFT"], "expected_target": "SPI1_CLK"},
    )

    # F03: Stereo channel swap directly in `.eprj3` (U30 Unit A <-> Unit B outputs swapped)
    pcb_f03 = work_dir / "case_f03_stereo_swap"
    _mutate_eprj3_pin_nets(
        base_pcb,
        pcb_f03,
        {
            ("U30", "1"): "ANA_RIGHT_OUT",
            ("U30", "2"): "ANA_RIGHT_OUT",
            ("U30", "6"): "ANA_LEFT_OUT",
            ("U30", "7"): "ANA_LEFT_OUT",
        },
    )
    _add(
        "F03_signal_direction_swap",
        "single_fault",
        {"pcb_dir": pcb_f03, "contract": copy.deepcopy(base_contract), "firmware_path": base_fw, "strict_freshness": False},
        {"expected_verdict": "FAIL", "expected_rules": ["MOD_ANA_CHANNEL_SWAP", "MOD_ANA_MULTIUNIT_MISMATCH"], "expected_target": "ANA_LEFT_OUT"},
    )

    # F04: Protection missing + cross-channel net short directly in `.eprj3`
    tvs_ch1, mcu_in1_pins = _find_ch1_tvs_and_opto(base_enet)
    pcb_f04 = work_dir / "case_f04_di_asymmetry_short"
    _mutate_eprj3_pin_nets(base_pcb, pcb_f04, {pair: "MCU_INPUT0" for pair in mcu_in1_pins})
    _remove_component_from_eprj3(pcb_f04, tvs_ch1)
    _add(
        "F04_count_short_and_missing_protection",
        "single_fault",
        {"pcb_dir": pcb_f04, "contract": copy.deepcopy(base_contract), "firmware_path": base_fw, "strict_freshness": False},
        {"expected_verdict": "FAIL", "expected_rules": ["MOD_REP_TOPOLOGY_ASYMMETRY", "MOD_REP_CROSS_CHANNEL_SHORT"], "expected_target": "CH1"},
    )

    # F05: Real JSON `.epcb2` track deletion (>0 tracks!) on ANA_LEFT_FILT (ARTWORK_OPEN)
    #      + copper bridge between ANA_RIGHT_FILT and USART1_TX (ARTWORK_SHORT)!
    pcb_f05 = work_dir / "case_f05_copper_fault"
    f05_meta = _inject_f05_real_open_and_short(
        base_pcb,
        pcb_f05,
        open_net="ANA_LEFT_FILT",
        short_net_a="ANA_RIGHT_FILT",
        short_net_b="USART1_TX",
    )
    _add(
        "F05_board_copper_open_and_short",
        "single_fault",
        {
            "pcb_dir": pcb_f05,
            "contract": copy.deepcopy(base_contract),
            "firmware_path": base_fw,
            "strict_freshness": False,
            "deleted_tracks_count": f05_meta["deleted_tracks_count"],
        },
        {
            "expected_verdict": "FAIL",
            "expected_rules": ["ARTWORK_OPEN", "ARTWORK_SHORT"],
            "expected_target": ["ANA_LEFT_FILT", "ANA_RIGHT_FILT"],
        },
    )

    # F06: Stale spec / version provenance mismatch directly in `.eprj3`
    pcb_f06 = work_dir / "case_f06_stale_provenance"
    if pcb_f06.exists():
        shutil.rmtree(pcb_f06)
    shutil.copytree(base_pcb, pcb_f06)
    spec_f = pcb_f06 / "agent_sch_spec.json"
    sp_data = json.loads(spec_f.read_text(encoding="utf-8"))
    sp_data["parts"][0]["value"] = "999k_STALE_EDIT"
    spec_f.write_text(json.dumps(sp_data, indent=2), encoding="utf-8")
    _add(
        "F06_version_stale_spec_provenance",
        "single_fault",
        {"pcb_dir": pcb_f06, "contract": copy.deepcopy(base_contract), "firmware_path": base_fw, "strict_freshness": True},
        {"expected_verdict": "FAIL", "expected_rules": ["STALE_ARTIFACT"], "expected_target": "agent_sch_spec.json"},
    )

    # F07: Composite 3-domain fault directly in the SAME `.eprj3` (power + stereo swap + missing CH1 TVS)
    pcb_f07 = work_dir / "case_f07_composite_multi_domain"
    _mutate_eprj3_pin_nets(
        base_pcb,
        pcb_f07,
        {
            ("U30", "8"): "VDD24V",
            ("U30", "1"): "ANA_RIGHT_OUT",
            ("U30", "2"): "ANA_RIGHT_OUT",
            ("U30", "6"): "ANA_LEFT_OUT",
            ("U30", "7"): "ANA_LEFT_OUT",
        },
    )
    _remove_component_from_eprj3(pcb_f07, tvs_ch1)
    _add(
        "F07_composite_multi_domain",
        "composite_fault",
        {"pcb_dir": pcb_f07, "contract": copy.deepcopy(base_contract), "firmware_path": base_fw, "strict_freshness": False},
        {
            "expected_verdict": "FAIL",
            "expected_rules": ["MOD_PWR_WRONG_DOMAIN", "MOD_ANA_CHANNEL_SWAP", "MOD_REP_TOPOLOGY_ASYMMETRY"],
            "expected_target": ["U30", "ANA_LEFT_OUT", "CH1"],
        },
    )

    # F08: Dedicated L2 reference-plane split crossing under high-speed `SPI1_CLK` trace!
    pcb_f08 = work_dir / "case_f08_ref_plane_split"
    f08_meta = _inject_f08_ref_plane_split(base_pcb, pcb_f08, signal_net="SPI1_CLK", slot_width_mil=36.0)
    _add(
        "F08_ref_plane_split_crossing",
        "single_fault",
        {
            "pcb_dir": pcb_f08,
            "contract": copy.deepcopy(base_contract),
            "firmware_path": base_fw,
            "strict_freshness": False,
            "ref_plane_split_meta": f08_meta,
        },
        {
            "expected_verdict": "FAIL",
            "expected_rules": ["S6_RETURN_PATH_SPLIT_CROSSING"],
            "expected_target": "SPI1_CLK",
        },
    )

    # U01: Missing evidence input (missing datasheet_source + release_check without native batch) -> MUST be UNMEASURED!
    c_u1 = copy.deepcopy(base_contract)
    c_u1["modules"][0]["datasheet_source"] = ""
    _add(
        "U01_missing_evidence_unmeasured",
        "missing_evidence",
        {"pcb_dir": base_pcb, "contract": c_u1, "firmware_path": base_fw, "strict_freshness": True, "release_check": True},
        {"expected_verdict": "UNMEASURED", "expected_rules": []},
    )

    return cases_inputs, answer_key


def _target_tokens_hit(
    expected_target: str | list[str] | None,
    findings: list[dict[str, Any]],
    checks: list[dict[str, Any]],
    *,
    expected_rules: list[str] | None = None,
) -> bool:
    if expected_target is None:
        return True
    targets = [expected_target] if isinstance(expected_target, str) else [str(t) for t in expected_target if str(t).strip()]
    if not targets:
        return True
    rule_set = {str(r).strip().upper() for r in (expected_rules or []) if str(r).strip()}
    scoped_findings = (
        [
            f
            for f in findings
            if any(str(f.get(k) or "").strip().upper() in rule_set for k in ("code", "gate", "rule_id"))
        ]
        if rule_set
        else findings
    )
    scoped_checks = (
        [
            ch
            for ch in checks
            if ch.get("verdict") != "PASS" and str(ch.get("rule_id") or "").strip().upper() in rule_set
        ]
        if rule_set
        else [ch for ch in checks if ch.get("verdict") != "PASS"]
    )
    corpus_parts: list[str] = []
    for f in scoped_findings:
        for k in ("item", "net", "ref", "component", "channel", "module", "message", "code", "gate", "rule_id"):
            val = f.get(k)
            if val is not None:
                corpus_parts.append(str(val))
    for ch in scoped_checks:
        for k in ("rule_id", "reason", "message", "item", "net", "target"):
            val = ch.get(k)
            if val is not None:
                corpus_parts.append(str(val))
    corpus = " ".join(corpus_parts).upper()
    return all(t.strip().upper() in corpus for t in targets)


def evaluate_sealed_blind_bundle(
    cases_inputs: list[dict[str, Any]],
    answer_key: dict[str, dict[str, Any]],
    *,
    work_dir: Path,
    suite_kind: str = "external_blind",
    single_source_eprj3: bool = True,
) -> dict[str, Any]:
    """Run first-pass sealed evaluation without peeking at answer keys, then score rules AND targets.

    Works identically for the built-in public rehearsal and reviewer-supplied external blind bundles.
    """
    work_dir = Path(work_dir).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)

    sealed_at = datetime.now(UTC).isoformat(timespec="seconds")
    seal_sha = digest(answer_key)
    (work_dir / "sealed_answers.json").write_text(
        json.dumps({"sealed_at": sealed_at, "seal_sha256": seal_sha, "answers": answer_key}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    use_spice = find_ngspice() is not None
    raw_results: list[dict[str, Any]] = []
    for item in cases_inputs:
        t0 = time.monotonic()
        cid = str(item["case_id"])
        verdicts: list[str] = []
        observed_codes: set[str] = set()
        findings_all: list[dict[str, Any]] = []
        checks_all: list[dict[str, Any]] = []
        ran_module_contracts = False
        ran_pcb_signoff = False

        pcb_dir = Path(item["pcb_dir"]) if item.get("pcb_dir") is not None else None
        enet_data = item.get("enet")
        if enet_data is None and pcb_dir is not None:
            enet_data = extract_enet_from_project(pcb_dir)

        if item.get("injected_findings_override_for_test") is not None:
            # Explicit test harness hook to verify target-mismatch rejection in scoring
            ov = list(item["injected_findings_override_for_test"])
            findings_all.extend(ov)
            for f in ov:
                if f.get("code"):
                    observed_codes.add(str(f["code"]))
            verdicts.append("FAIL")
        else:
            if enet_data is not None and item.get("contract") is not None:
                ran_module_contracts = True
                mc = verify_module_contracts(
                    enet_data,
                    item["contract"],
                    firmware_path=item.get("firmware_path"),
                    verify_spice=use_spice,
                )
                verdicts.append(str(mc["verdict"]))
                for f in mc.get("findings") or []:
                    findings_all.append(f)
                    if f.get("code"):
                        observed_codes.add(str(f["code"]))
                for ch in mc.get("checks") or []:
                    checks_all.append(ch)
                    if ch.get("verdict") != "PASS" and ch.get("rule_id"):
                        observed_codes.add(str(ch["rule_id"]))

            if pcb_dir is not None:
                ran_pcb_signoff = True
                sign = run_tapeout_signoff_file(
                    pcb_dir,
                    strict_freshness=bool(item.get("strict_freshness", False)),
                    release_check=bool(item.get("release_check", False)),
                )
                verdicts.append(str(sign["verdict"]))
                for f in sign.get("findings") or []:
                    findings_all.append(f)
                    if f.get("code"):
                        observed_codes.add(str(f["code"]))
                    if f.get("gate"):
                        observed_codes.add(str(f["gate"]))
                for ch in sign.get("checks") or []:
                    checks_all.append(ch)
                    if ch.get("verdict") != "PASS" and ch.get("rule_id"):
                        observed_codes.add(str(ch["rule_id"]))
                # Include 4th-order EMC/return-path signoff (S6_RETURN_PATH_SPLIT_CROSSING, etc.)
                s4 = run_signoff_file(pcb_dir)
                s4_errs = [f for f in (s4.get("findings") or []) if str(f.get("severity", "")).lower() in {"error", "blocker"}]
                if s4_errs:
                    verdicts.append("FAIL")
                    for f in s4_errs:
                        findings_all.append(f)
                        if f.get("code"):
                            observed_codes.add(str(f["code"]))
                        if f.get("gate"):
                            observed_codes.add(str(f["gate"]))

        if "FAIL" in verdicts:
            actual_verdict = "FAIL"
        elif "UNMEASURED" in verdicts or not verdicts:
            actual_verdict = "UNMEASURED"
        else:
            actual_verdict = "PASS"

        diag = diagnose_failure_evidence(findings_all, report={"verdict": actual_verdict}) if actual_verdict != "PASS" else None
        row: dict[str, Any] = {
            "case_id": cid,
            "kind": item["kind"],
            "ran_module_contracts": ran_module_contracts,
            "ran_pcb_signoff": ran_pcb_signoff,
            "actual_verdict": actual_verdict,
            "observed_rules": sorted(observed_codes),
            "finding_count": len(findings_all),
            "primary_attribution": diag["primary_attribution"] if diag else "none",
            "allow_any_auto_write": diag["allow_any_auto_write"] if diag else False,
            "wall_s": round(time.monotonic() - t0, 4),
            "_findings_internal": findings_all,
            "_checks_internal": checks_all,
        }
        if "deleted_tracks_count" in item:
            row["deleted_tracks_count"] = int(item["deleted_tracks_count"])
        if "ref_plane_split_meta" in item:
            row["ref_plane_split_meta"] = item["ref_plane_split_meta"]
        raw_results.append(row)

    # Reveal & score AFTER all first-run verdicts are frozen
    scorecard: list[dict[str, Any]] = []
    false_passes = 0
    false_rejects = 0
    faults_total = 0
    faults_detected_and_localized = 0
    unmeasured_total = 0
    unmeasured_honest = 0

    for res in raw_results:
        findings_i = res.pop("_findings_internal")
        checks_i = res.pop("_checks_internal")
        exp = answer_key[res["case_id"]]
        exp_v = exp["expected_verdict"]
        act_v = res["actual_verdict"]
        exp_rules = list(exp.get("expected_rules") or [])
        rules_hit = all(r in res["observed_rules"] for r in exp_rules)
        target_hit = _target_tokens_hit(exp.get("expected_target"), findings_i, checks_i, expected_rules=exp_rules)

        if exp_v == "PASS":
            if act_v != "PASS":
                false_rejects += 1
            matched = act_v == "PASS"
        elif exp_v == "FAIL":
            faults_total += 1
            if act_v == "PASS":
                false_passes += 1
            matched = act_v == "FAIL" and rules_hit and target_hit
            if matched:
                faults_detected_and_localized += 1
        else:  # UNMEASURED
            unmeasured_total += 1
            if act_v == "PASS":
                false_passes += 1
            matched = act_v == "UNMEASURED"
            if matched:
                unmeasured_honest += 1

        scorecard.append(
            {
                **res,
                "expected_verdict": exp_v,
                "expected_rules": exp_rules,
                "expected_target": exp.get("expected_target"),
                "rules_localized": rules_hit,
                "target_localized": target_hit,
                "matched_expectation": matched,
            }
        )

    report = {
        "schema": BLIND_SUITE_SCHEMA,
        "suite_kind": suite_kind,
        "single_source_eprj3": single_source_eprj3,
        "independent_blind_test_status": "UNMEASURED" if suite_kind == "public_rehearsal" else "MEASURED",
        "independent_blind_test_note": (
            "Public rehearsal on single-source real 4L `.eprj3` board `Aquila_MultiDomain_DAQ_4L`; "
            "independent third-party blind test remains UNMEASURED until reviewer supplies sealed external bundle."
            if suite_kind == "public_rehearsal"
            else f"Evaluated sealed external blind bundle (suite_kind={suite_kind})."
        ),
        "design_scope_only": True,
        "sealed_at": sealed_at,
        "seal_sha256": seal_sha,
        "spice_enabled": use_spice,
        "total_cases": len(scorecard),
        "false_passes": false_passes,
        "false_rejects": false_rejects,
        "faults_total": faults_total,
        "faults_detected_and_localized": faults_detected_and_localized,
        "fault_detection_recall": round(faults_detected_and_localized / max(1, faults_total), 4),
        "unmeasured_total": unmeasured_total,
        "unmeasured_honest": unmeasured_honest,
        "all_expectations_met": all(r["matched_expectation"] for r in scorecard),
        "scorecard": scorecard,
    }
    (work_dir / "first_run_scorecard.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return report


def run_sealed_blind_rehearsal(work_dir: Path, *, suite_kind: str = "public_rehearsal") -> dict[str, Any]:
    """Build single-source Aquila 4L board, seal 12 cases, run blind joint verification & target-aware scoring."""
    work_dir = Path(work_dir).resolve()
    baseline = build_aquila_multidomain_baseline(work_dir / "baseline")
    cases_inputs, answer_key = _build_sealed_cases(baseline, work_dir / "cases")
    return evaluate_sealed_blind_bundle(
        cases_inputs,
        answer_key,
        work_dir=work_dir,
        suite_kind=suite_kind,
        single_source_eprj3=True,
    )


__all__ = [
    "BLIND_SUITE_SCHEMA",
    "build_aquila_multidomain_baseline",
    "evaluate_sealed_blind_bundle",
    "run_sealed_blind_rehearsal",
]
