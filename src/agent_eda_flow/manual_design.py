"""Copy-only entry points for Agent-authored EasyEDA geometry. No solver calls."""

from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
import tempfile
import time
from collections import Counter
from difflib import get_close_matches
from pathlib import Path

from .eprj3_bridge import run_eprj3_script
from .eprj3_parser import active_copper_layers, load_project_docs, parse_pcb_from_docs
from .pcb_writer import PcbPatch, PlacementUpdate, TrackSpec, ViaSpec, write_pcb_patch
from .quality_gate import audit_project_electrical_rules, audit_project_quality
from .sch_engine import audit_schematic_canvas, parse_schematics_from_docs
from .tapeout_signoff import _extract_pure_schematic_enet


def _destination(out, base=None):
    dest = out.resolve()
    if dest.exists() or out.is_symlink():
        raise FileExistsError(f"Use a fresh output directory: {out}")
    if base:
        src = base.resolve()
        if src.is_file() and src.suffix.lower() == ".eprj3":
            src = src.parent
        if dest.is_relative_to(src):
            raise ValueError("Output must be outside the source project")
    dest.parent.mkdir(parents=True, exist_ok=True)
    return dest


def _publish_stage(stage: Path, dest: Path) -> None:
    """Publish staged directory atomically, tolerating transient Windows handle locks."""
    for attempt in range(5):
        try:
            stage.rename(dest)
            return
        except PermissionError:
            if attempt < 4:
                time.sleep(0.35 * (attempt + 1))
    if dest.exists():
        raise FileExistsError(f"Output directory appeared during publish: {dest}")
    shutil.copytree(stage, dest)


def _library_footprints(docs):
    """SYS_LIB and inline footprints may regenerate metadata IDs. Hash physical records only."""
    by_id = {}
    by_title = {}
    for doc in docs:
        if doc.doc_type != "FOOTPRINT":
            continue
        title = doc.records.get("META", (None, None, {}))[2].get("title")
        # Ticket numbers, record order, and DOCHEAD/META UUIDs or timestamps belong to this import.
        bodies = sorted(
            json.dumps([kind, body], sort_keys=True, ensure_ascii=False, allow_nan=False)
            for _, kind, body in doc.records.values()
            if kind not in {"DOCHEAD", "META"}
        )
        signature = hashlib.sha256("\n".join(bodies).encode("utf-8")).hexdigest()
        by_id[doc.uuid] = (title or doc.uuid, signature)
        if title:
            by_title.setdefault(title, set()).add(signature)
    return by_id, by_title


def _bom_for_comparison(props, by_id, by_title):
    name = props.get("FootprintName")
    if name in by_id:
        title, digest = by_id[name]
    elif name in by_title:
        if len(by_title[name]) != 1:
            raise ValueError(f"Ambiguous footprint title for {props['Designator']}: {name}")
        title, digest = name, next(iter(by_title[name]))
    else:
        return props
    return {**props, "FootprintName": title, "FootprintContent": digest}


def _schematic(path):
    docs = load_project_docs(path)
    enet = _extract_pure_schematic_enet(docs)
    if not enet or enet["net_conflicts"] or enet["native_net_opens"]:
        raise ValueError(f"Unreadable or conflicting schematic at {path}; check wires and OPCs")
    pins, bom = {}, {}
    by_id, by_title = _library_footprints(docs)
    for part in enet["components"].values():
        ref = part["props"]["Designator"]
        if ref in bom:
            raise ValueError(f"Ambiguous designator: {ref}")
        bom[ref] = _bom_for_comparison(part["props"], by_id, by_title)
        for num, info in part["pinInfoMap"].items():
            pins[ref, num] = info["net"]
    if not pins:
        raise ValueError("No readable symbol pins")
    return pins, bom, parse_schematics_from_docs(docs)


def _compare(before, after, label, *, subset_only: bool = False):
    keys = before.keys() if subset_only else (before.keys() | after.keys())
    for k in keys:
        if before.get(k) != after.get(k):
            raise ValueError(f"{label} changed at {k}: {before.get(k)!r} -> {after.get(k)!r}")


def _clean_unit(v: float) -> int | float:
    r = round(v, 3)
    if abs(r) < 1e-6:
        return 0
    if abs(r - 1.0) < 1e-6:
        return 1
    if abs(r + 1.0) < 1e-6:
        return -1
    return r


def _enrich_geometry(data: dict) -> dict:
    """Add world-space sheetBbox, sheetExtent, pin outwardDir, and unit conventions."""
    units = dict(data.get("units") or {})
    units.setdefault("schematic_detail", "1 sheet unit = 10 mil, origin bottom-left, +Y up, angle CCW deg")
    out_parts = []
    for part in data.get("parts", []):
        p_out = dict(part)
        place = p_out.get("place")
        bbox = p_out.get("bbox")
        xs: list[float] = []
        ys: list[float] = []
        if isinstance(place, (list, tuple)) and len(place) == 3 and isinstance(bbox, dict):
            cx, cy, ang = float(place[0]), float(place[1]), float(place[2])
            rad = math.radians(ang)
            ca, sa = math.cos(rad), math.sin(rad)
            corners = (
                (float(bbox["x1"]), float(bbox["y1"])),
                (float(bbox["x2"]), float(bbox["y1"])),
                (float(bbox["x2"]), float(bbox["y2"])),
                (float(bbox["x1"]), float(bbox["y2"])),
            )
            rxs = [cx + x * ca - y * sa for x, y in corners]
            rys = [cy + x * sa + y * ca for x, y in corners]
            sb = [round(min(rxs), 3), round(min(rys), 3), round(max(rxs), 3), round(max(rys), 3)]
            p_out["sheetBbox"] = sb
            xs.extend([sb[0], sb[2]])
            ys.extend([sb[1], sb[3]])
            pins_out = []
            for pin in p_out.get("pins", []):
                pin_copy = dict(pin)
                sat = pin_copy.get("sheetAt")
                if isinstance(sat, (list, tuple)) and len(sat) == 2:
                    xs.append(float(sat[0]))
                    ys.append(float(sat[1]))
                if "rotation" in pin_copy and isinstance(pin_copy["rotation"], (int, float)):
                    theta = math.radians((float(pin_copy["rotation"]) + ang) % 360.0)
                    pin_copy["outwardDir"] = [
                        _clean_unit(-math.cos(theta)),
                        _clean_unit(-math.sin(theta)),
                    ]
                pins_out.append(pin_copy)
            p_out["pins"] = pins_out
            if xs and ys:
                p_out["sheetExtent"] = [
                    round(min(xs), 3),
                    round(min(ys), 3),
                    round(max(xs), 3),
                    round(max(ys), 3),
                ]
        out_parts.append(p_out)
    return {**data, "units": units, "parts": out_parts}


def draw_schematic(
    design: Path,
    out: Path | None = None,
    *,
    base: Path | None = None,
    extend_base: Path | None = None,
    live: bool = False,
) -> dict:
    """Probe pin tips, or emit a fresh schematic from explicit V4 design.json geometry."""
    if base and extend_base:
        raise ValueError("Use either --base or --extend-base, not both")
    raw = json.loads(design.read_text(encoding="utf-8-sig"))
    if not live and any(p.get("ic") or p.get("libraryRef") for p in raw["parts"]):
        raise ValueError("SYS_LIB needs explicit --live permission; no client called")
    raw.setdefault("name", design.stem)
    for name in (
        raw.get("name"),
        raw.get("schematic"),
        raw.get("pcbName"),
        (raw.get("sheet") or {}).get("schematic"),
    ):
        if name and (re.search(r'[\\/:*?"<>|]', name) or name in {".", ".."}):
            raise ValueError(f"Expected a document name, not a path: {name}")
    raw["frame"] = {
        "paper": "A4",
        "standardPaper": True,
        "tightGrid": True,
        "cleanSchematic": True,
        "zoneStyle": "carbon",
        "zoneStroke": "SHORT_DASH",
        "zoneTitleInset": 14,
        **raw.get("frame", {}),
    }
    for w in raw.get("sch", {}).get("wires", []):
        w.setdefault("label", False)
    ref_base = base or extend_base
    dest = _destination(out, ref_base) if out is not None else None
    if ref_base and not dest:
        raise ValueError("--base / --extend-base requires --out")
    previous = _schematic(ref_base) if ref_base else None
    with tempfile.TemporaryDirectory(dir=dest.parent if dest else None, ignore_cleanup_errors=True) as tmp:
        spec = Path(tmp) / "design.json"
        stage = Path(tmp) / "candidate"
        spec.write_text(json.dumps(raw, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        flags = ["--design", str(spec), "--dir", str(stage), "--schematic-only"]
        report = Path(tmp) / "report.json"
        result = run_eprj3_script(
            "build", flags + (["--report", str(report)] if dest else ["--geometry"])
        )
        if not result["ok"]:
            # The builder writes ERC/lint/validate/intent details before exiting. Surface the
            # exact failing pins, layout rules, and coordinates without publishing a failed build.
            if report.is_file():
                rep = json.loads(report.read_text(encoding="utf-8"))
                erc_issues = rep.get("erc", {}).get("errors", [])
                if erc_issues:
                    details = json.dumps(erc_issues[:12], ensure_ascii=False)
                    raise ValueError(
                        f"ERC failed ({len(erc_issues)} errors). First findings: {details}"
                    )
                lint_issues = [
                    f
                    for f in rep.get("lint", {}).get("findings", [])
                    if isinstance(f, dict) and f.get("level") == "error"
                ]
                if lint_issues:
                    details = json.dumps(lint_issues[:12], ensure_ascii=False)
                    raise ValueError(
                        f"Layout lint failed ({len(lint_issues)} errors). First findings: {details}"
                    )
                val_issues = rep.get("validate", {}).get("errors", [])
                if val_issues:
                    details = json.dumps(val_issues[:12], ensure_ascii=False)
                    raise ValueError(
                        f"Format validation failed ({len(val_issues)} errors). First findings: {details}"
                    )
                intent_issues = (rep.get("intent") or {}).get("errors", [])
                if intent_issues:
                    details = json.dumps(intent_issues[:12], ensure_ascii=False)
                    raise ValueError(
                        f"Design intent failed ({len(intent_issues)} errors). First findings: {details}"
                    )
            raise ValueError(result["stderr"] or result["stdout"])
        if not dest:
            if not result["data"]:
                raise ValueError("No geometry returned")
            return _enrich_geometry(result["data"])
        erc = json.loads(report.read_text(encoding="utf-8"))["erc"]
        pins, bom, sheets = _schematic(stage)
        if previous:
            _compare(previous[0], pins, "Pin/net", subset_only=bool(extend_base))
            _compare(previous[1], bom, "BOM", subset_only=bool(extend_base))
        # Compare named nets too: an equivalence-class hash alone permits renaming.
        for p in raw["parts"]:
            for unit in p.get("units") or [p]:
                for num, net in unit.get("pins", {}).items():
                    key = (p["id"], num)
                    expected = "" if not net or re.fullmatch(r"D?NC\d*|N/C", net, re.I) else net
                    if pins.get(key) != expected:
                        raise ValueError(
                            f"Pin readback {key}: expected {expected!r}, found {pins.get(key)!r}"
                        )
        audit = audit_schematic_canvas(stage, strict_opc=True, strict_visual=True)
        _publish_stage(stage, dest)
    return {
        "path": str(dest),
        "scope": "new schematic only",
        "parts": len(bom),
        "pin_count": len(pins),
        "base_compared": bool(base),
        "extend_base_compared": bool(extend_base),
        "pages": [
            {"title": s.title, "size": s.size_name, "segments": len(s.wires)} for s in sheets
        ],
        "erc": {"errors": len(erc["errors"]), "warnings": len(erc["warnings"])},
        "canvas": {
            k: audit[k]
            for k in ("passed", "delivery_ready", "delivery_blockers", "summary", "errors")
        },
        "canvas_warnings": audit["warnings"][:8],
        "native_acceptance": "UNMEASURED",
        "eligible_for_release": False,
    }


def _fields(item, required, optional=()):
    if not isinstance(item, dict) or not set(required) <= item.keys() <= set(required) | set(
        optional
    ):
        raise ValueError(f"Expected fields {required}, optional {optional}, got {item!r}")


def _number(x):
    if type(x) not in (float, int) or not math.isfinite(x):
        raise ValueError(f"Expected finite number, got {x!r}")
    return round(x, 3)


def _point(xy):
    if not isinstance(xy, (list, tuple)) or len(xy) != 2:
        raise ValueError("Expected [x, y] in mil")
    return tuple(map(_number, xy))


def _authored_patch(pcb, doc, data):
    _fields(
        data, (), ("placements", "tracks", "vias", "colors", "remove_track_ids", "remove_via_ids")
    )
    patch = PcbPatch(authored_only=True, preserve_manual_net_attrs=False)
    layers = active_copper_layers(pcb)
    nets = {p.net for c in pcb.components.values() for p in c.pads if p.net}
    for ref, spec in data.get("placements", {}).items():
        _fields(spec, (), ("pos_mil", "angle", "layer_id"))
        comp = pcb.components.get(ref)
        if not comp or not spec:
            raise ValueError(f"Unknown or empty placement {ref}")
        if doc.records[comp.comp_id][2].get("locked"):
            raise ValueError(f"Locked component {ref}")
        x, y = _point(spec["pos_mil"]) if "pos_mil" in spec else (comp.x, comp.y)
        angle = round(_number(spec["angle"]), 2) % 360 if "angle" in spec else comp.angle
        layer = spec.get("layer_id", comp.layer_id)
        if type(layer) is not int or layer not in (1, 2):
            raise ValueError("Placement layer_id must be 1 or 2")
        patch.placements[ref] = PlacementUpdate(x, y, angle, layer)
    for t in data.get("tracks", []):
        _fields(t, ("net", "layer_id", "width_mil", "points_mil"))
        layer, width = t["layer_id"], _number(t["width_mil"])
        points = [_point(p) for p in t["points_mil"]]
        if type(layer) is not int or layer not in layers:
            raise ValueError(
                f"Invalid track layer_id {layer!r}; active copper layers on this board: {sorted(layers)}"
            )
        if width <= 0 or len(points) < 2:
            raise ValueError(f"Invalid track width_mil or points_mil: {t}")
        for a, b in zip(points, points[1:], strict=False):
            if a == b:
                raise ValueError(f"Zero-length track at {a}")
            patch.tracks.append(TrackSpec(t["net"], layer, *a, *b, width))
    min_od, min_drill = (14, 8) if len(layers) >= 6 else (24, 12)
    for via in data.get("vias", []):
        _fields(via, ("net", "pos_mil", "od_mil", "drill_mil"))
        od, drill = _number(via["od_mil"]), _number(via["drill_mil"])
        if not od > drill > 0 or od < min_od or drill < min_drill:
            raise ValueError(
                f"Invalid or undersized through via: {via} "
                f"({len(layers)}L board requires od_mil >= {min_od}, drill_mil >= {min_drill}, od_mil > drill_mil)"
            )
        patch.vias.append(ViaSpec(via["net"], *_point(via["pos_mil"]), od, drill))
    for net, color in data.get("colors", {}).items():
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
            raise ValueError(f"Invalid #RRGGBB color {color}")
        patch.net_attributes[net] = {"specialColor": color.lower()}
    sorted_nets = sorted(nets)
    for name in [*patch.net_attributes, *(e.net for e in patch.tracks + patch.vias)]:
        if name not in nets:
            close = get_close_matches(name, sorted_nets, n=5, cutoff=0.6)
            hint = f"; did you mean {close}" if close else ""
            raise ValueError(f"Unknown pad net {name!r}; use the exact name{hint}")
    for key, known, target in [
        (
            "remove_track_ids",
            {t.track_id for t in pcb.tracks if t.layer_id in layers},
            patch.remove_track_ids,
        ),
        ("remove_via_ids", {v.via_id for v in pcb.vias}, patch.remove_via_ids),
    ]:
        for rid in data.get(key, []):
            if rid not in known:
                raise ValueError(f"Unknown {key}: {rid}")
            if rid in target:
                raise ValueError(f"Duplicate {key}: {rid}")
            if doc.records[rid][2].get("locked"):
                raise ValueError(f"Locked {key}: {rid}")
            target.append(rid)
    if not any(
        (
            patch.placements,
            patch.tracks,
            patch.vias,
            patch.net_attributes,
            patch.remove_track_ids,
            patch.remove_via_ids,
        )
    ):
        raise ValueError("No actions specified")
    return patch


def _read_board(path):
    docs = load_project_docs(path)
    boards = [d for d in docs if d.doc_type == "PCB"]
    if len(boards) != 1:
        raise ValueError("Expected exactly one PCB")
    board = boards[0]
    refs = [
        b["value"]
        for _, kind, b in board.records.values()
        if kind == "ATTR" and b.get("key") == "Designator" and b.get("value")
    ]
    if len(refs) != len(set(refs)):
        raise ValueError("Duplicate PCB designator")
    return board, parse_pcb_from_docs(docs)


def _verify_board(original, pcb, patch, stage):
    updated, after = _read_board(stage)
    if updated.uuid != original.uuid:
        raise ValueError("Wrong board after reopening")
    # Tickets may be renumbered. All other original record bodies must be identical
    # except for the explicitly selected coordinates, deletions and NET colors.
    expected = {k: (kind, body) for k, (_, kind, body) in original.records.items()}
    for ref, move in patch.placements.items():
        cid = pcb.components[ref].comp_id
        expected[cid] = (
            "COMPONENT",
            {
                **expected[cid][1],
                "x": move.x,
                "y": move.y,
                "angle": move.angle,
                "layerId": move.layer_id,
            },
        )
    for rid in patch.remove_track_ids + patch.remove_via_ids:
        del expected[rid]
    missing = set(patch.net_attributes)
    for rid, (kind, body) in expected.items():
        if kind == "NET":
            name = json.loads(rid)[1]
            if name in patch.net_attributes:
                missing.remove(name)
                expected[rid] = (kind, {**body, **patch.net_attributes[name]})
    if missing:
        raise ValueError(f"No native NET record for {sorted(missing)}")
    actual = {k: (kind, body) for k, (_, kind, body) in updated.records.items()}
    added = actual.keys() - original.records.keys()
    _compare(expected, {k: v for k, v in actual.items() if k not in added}, "PCB record")

    def pad_map(board):
        return Counter(
            (ref, p.num, p.elem_id, p.net) for ref, c in board.components.items() for p in c.pads
        )

    if pad_map(pcb) != pad_map(after):
        raise ValueError("Physical pad/net map changed")
    tracks = [t for t in after.tracks if t.track_id in added]
    vias = [v for v in after.vias if v.via_id in added]

    def lines(items):
        return Counter((t.net, t.layer_id, t.x1, t.y1, t.x2, t.y2, t.width) for t in items)

    def holes(items):
        return Counter((v.net, v.x, v.y, v.via_d, v.hole_d) for v in items)

    if (
        len(added) != len(tracks) + len(vias)
        or lines(tracks) != lines(patch.tracks)
        or holes(vias) != holes(patch.vias)
    ):
        raise ValueError("Copper readback mismatch; check for duplicated lines or overlapping vias")
    return {
        "added_track_ids": [t.track_id for t in tracks],
        "added_via_ids": [v.via_id for v in vias],
        "added_tracks": [
            {
                "id": t.track_id,
                "net": t.net,
                "layer_id": t.layer_id,
                "points_mil": [[t.x1, t.y1], [t.x2, t.y2]],
                "width_mil": t.width,
            }
            for t in tracks
        ],
        "added_vias": [
            {
                "id": v.via_id,
                "net": v.net,
                "pos_mil": [v.x, v.y],
                "od_mil": v.via_d,
                "drill_mil": v.hole_d,
            }
            for v in vias
        ],
        "removed_ids": patch.remove_track_ids + patch.remove_via_ids,
        "placements": list(patch.placements),
        "colors": list(patch.net_attributes),
        "unchanged_pad_count": pad_map(after).total(),
        "pcb_uuid": after.uuid,
        "active_copper_layers": sorted(active_copper_layers(after)),
        "units": {"coords": "mil", "angle": "ccw_deg"},
    }


def _offline_drc(path):
    result = run_eprj3_script("drc", ["--dir", str(path), "--json", "--routed"])
    if not isinstance(result["data"], dict) or "findings" not in result["data"]:
        raise ValueError(f"Offline DRC unavailable: {result['stderr'] or result['stdout']}")
    return result["data"]


def draw_pcb(path: Path, actions: dict, out: Path) -> dict:
    """Use only explicit mil geometry on an independent, single-PCB project copy."""
    src = path.resolve()
    if src.is_file() and src.suffix.lower() == ".eprj3":
        src = src.parent
    if (
        not src.is_dir()
        or len(list(src.glob("*.eprj3"))) != 1
        or len(list(src.glob("pcb/*.epcb2"))) != 1
    ):
        raise ValueError("Supply one unpacked .eprj3 project with one pcb/*.epcb2 file")
    dest = _destination(out, src)
    for check in (audit_project_quality, audit_project_electrical_rules):
        report = check(src)
        if report is not None and not report["ok"]:
            raise ValueError(f"{check.__name__} blocked editing: {report['findings'][:4]}")
    doc, pcb = _read_board(src)
    patch = _authored_patch(pcb, doc, actions)
    with tempfile.TemporaryDirectory(dir=dest.parent, ignore_cleanup_errors=True) as tmp:
        stage = Path(tmp) / "candidate"
        write_pcb_patch(src, patch, out_path=stage, target_pcb_uuid=doc.uuid)
        result = _verify_board(doc, pcb, patch, stage)
        drc = _offline_drc(stage)

        # Partial drawings can have opens. Reject new cross-net contact reports
        # even if the declared PAD_NET records are unchanged.
        def contacts(report):
            return Counter(
                f["msg"] for f in report["findings"] if f["code"] == "D001" and f["gapMil"] == 0
            )

        if hits := contacts(drc):
            new = hits - contacts(_offline_drc(src))
            if new:
                raise ValueError(f"New D001 contact: {next(iter(new))}")
        result["offline_drc"] = {k: drc[k] for k in ("errors", "warnings", "mode")}
        result["offline_drc"]["findings"] = drc["findings"][:12]
        _publish_stage(stage, dest)
    return {
        **result,
        "path": str(dest),
        "scope": "manual PCB geometry and color only",
        "warning": "Existing copper and silk do not follow moves. Recheck shorts, opens, clearances and returns.",
        "native_drc": "UNMEASURED",
        "eligible_for_release": False,
    }
