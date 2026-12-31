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
from .eprj3_parser import (
    active_copper_layers,
    expand_filleted_polygon,
    filleted_polygon_to_v4_path,
    load_project_docs,
    parse_path_points,
    parse_pcb_from_docs,
    points_bbox,
    polygon_signed_area,
)
from .pcb_writer import (
    DEFAULT_INTERFACE_NET_PALETTE,
    NATIVE_NET_ATTR_FIELDS,
    CutoutSlotSpec,
    FillSpec,
    PcbPatch,
    PlacementUpdate,
    PourSpec,
    RegionSpec,
    SilkTextSpec,
    TrackSpec,
    ViaSpec,
    _infer_palette_color,
    _merge_net_attr_body,
    _normalize_native_net_attr_dict,
    _polygon_to_v4_path,
    _pour_polygon_to_v4_path,
    _sanitize_pour_polygon,
    apply_authored_fab_rules_to_record,
    build_default_inner_layer_body,
    build_named_diff_rule_body,
    build_native_net_attributes_from_manifest,
    named_diff_rule_key,
    synthesize_guarded_outer_gnd_pour,
    write_pcb_patch,
)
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
    fp_uuid = str(props.get("Footprint") or "").strip()
    name = props.get("FootprintName")
    if fp_uuid and fp_uuid in by_id:
        title, digest = by_id[fp_uuid]
    elif name in by_id:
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


def _hydrate_passives_for_live(raw: dict) -> int:
    """When `--live` is explicitly authorized, upgrade LCSC-tagged 2-pin passives (`RES`/`CAP`/`IND`)
    to `ic` + `lcsc` so EasyEDA Pro `SYS_LIB` places official symbols, footprints, and 3D models."""
    upgraded = 0
    std_syms = {"RES", "CAP", "IND"}
    parts_out = []
    for p in raw.get("parts") or []:
        if not isinstance(p, dict):
            parts_out.append(p)
            continue
        lcsc = str(p.get("lcsc") or "").strip().upper()
        sym = p.get("symbol")
        pins = p.get("pins") or {}
        if (
            not p.get("ic")
            and not p.get("libraryRef")
            and p.get("hydrate", True) is not False
            and not p.get("keepOfflineSymbol")
            and isinstance(sym, str)
            and sym.upper() in std_syms
            and isinstance(pins, dict)
            and len(pins) == 2
            and re.fullmatch(r"C\d{4,}", lcsc)
            and not re.match(r"^C99\d{6,}$", lcsc)
        ):
            np = {k: v for k, v in p.items() if k not in {"symbol", "footprint"}}
            np["ic"] = str(p.get("mpn") or p.get("value") or lcsc)
            np["lcsc"] = lcsc
            parts_out.append(np)
            upgraded += 1
        else:
            parts_out.append(p)
    if upgraded:
        raw["parts"] = parts_out
    return upgraded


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
    if live:
        _hydrate_passives_for_live(raw)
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


_MM_TO_MIL = 1.0 / 0.0254
_VALID_REGION_PROHIBIT_TYPES = frozenset(
    {"COMPONENT", "VIA", "TRACK", "FILL", "COPPER", "PLANE", "POUR", "ALL"}
)
_VALID_STACKUP_LAYER_ROLES = frozenset(
    {"SIGNAL", "PLANE", "GND_PLANE", "PWR_PLANE", "POWER_PLANE", "MIXED"}
)
_VALID_STACKUP_LAYER_COUNTS = frozenset({2, 4, 6, 8, 10, 12})


def _fields(item, required, optional=()):
    if not isinstance(item, dict) or not set(required) <= item.keys() <= set(required) | set(
        optional
    ):
        raise ValueError(f"Expected fields {required}, optional {optional}, got {item!r}")


def _number(x):
    if type(x) not in (float, int) or not math.isfinite(x):
        raise ValueError(f"Expected finite number, got {x!r}")
    return round(x, 3)


def _scaled(x, scale: float) -> float:
    if type(x) not in (float, int) or not math.isfinite(x):
        raise ValueError(f"Expected finite number, got {x!r}")
    return round(float(x) * scale, 3)


def _bool(x, label: str) -> bool:
    if type(x) is not bool:
        raise ValueError(f"Expected boolean for {label}, got {x!r}")
    return x


def _int(x, label: str) -> int:
    if type(x) is not int:
        raise ValueError(f"Expected integer for {label}, got {x!r}")
    return x


def _non_empty_str(x, label: str) -> str:
    if not isinstance(x, str) or not x.strip():
        raise ValueError(f"Expected non-empty string for {label}, got {x!r}")
    return x.strip()


def _point(xy, scale: float = 1.0):
    if not isinstance(xy, (list, tuple)) or len(xy) != 2:
        raise ValueError("Expected [x, y] coordinate pair")
    return (_scaled(xy[0], scale), _scaled(xy[1], scale))


def _polygon(raw, scale: float, label: str) -> list[tuple[float, float]]:
    if not isinstance(raw, (list, tuple)) or len(raw) < 3:
        raise ValueError(f"{label} requires at least 3 [x, y] vertices")
    pts = [_point(p, scale) for p in raw]
    if abs(polygon_signed_area(pts)) <= 1e-3:
        raise ValueError(f"{label} polygon is degenerate (area <= 0)")
    return pts


def _cutout_vertices(raw, scale: float, label: str) -> list[tuple[float, float, float]]:
    if not isinstance(raw, (list, tuple)) or len(raw) < 3:
        raise ValueError(f"{label} requires at least 3 vertices")
    verts: list[tuple[float, float, float]] = []
    for item in raw:
        if not isinstance(item, (list, tuple)) or len(item) not in (2, 3):
            raise ValueError(f"{label} vertices must be [x, y] or [x, y, bulge/radius]")
        vx = _scaled(item[0], scale)
        vy = _scaled(item[1], scale)
        vr = _scaled(item[2], scale) if len(item) == 3 else 0.0
        if vr < 0:
            raise ValueError(f"{label} vertex arc radius/bulge must be >= 0, got {item[2]!r}")
        verts.append((vx, vy, vr))
    if abs(polygon_signed_area([(v[0], v[1]) for v in verts])) <= 1e-3:
        raise ValueError(f"{label} vertices form a degenerate polygon (area <= 0)")
    return verts


def _is_cutout_record(rtype: str, body: dict | None) -> bool:
    if not isinstance(body, dict):
        return False
    lid_c = int(body.get("layerId") or 0)
    ptype_c = str(body.get("polyType") or "").upper()
    rtype_c = str(body.get("regionType") or "").upper()
    return (
        (rtype == "FILL" and lid_c in {12, 47})
        or (
            rtype == "POLY"
            and (ptype_c in {"BOARD_CUTOUT", "SLOT", "SLOTREGION", "SLOT_REGION"} or lid_c in {12, 47})
        )
        or (rtype in {"SLOT", "SLOTREGION", "SLOT_REGION"})
        or (
            rtype == "REGION"
            and (
                lid_c in {12, 47}
                or rtype_c in {"SLOT", "SLOTREGION", "SLOT_REGION", "BOARD_CUTOUT", "CUTOUT"}
            )
        )
    )


def _expected_outline_path(patch: PcbPatch) -> list | None:
    cr = round(max(0.0, float(patch.board_corner_radius_mil)), 3)

    def _rounded_rect_path(rx0: float, ry0: float, bw: float, bh: float, cr_i: float) -> list:
        if cr_i > 0.0:
            x0, y0 = round(rx0, 3), round(ry0 - bh, 3)
            x1, y1 = round(rx0 + bw, 3), round(ry0, 3)
            r = round(min(cr_i, bw * 0.45, bh * 0.45), 3)
            return [
                round(x0 + r, 3), y0, "L", round(x1 - r, 3), y0,
                "ARC", 90, x1, round(y0 + r, 3), "L", x1, round(y1 - r, 3),
                "ARC", 90, round(x1 - r, 3), y1, "L", round(x0 + r, 3), y1,
                "ARC", 90, x0, round(y1 - r, 3), "L", x0, round(y0 + r, 3),
                "ARC", 90, round(x0 + r, 3), y0,
            ]
        return ["R", round(rx0, 3), round(ry0, 3), round(bw, 3), round(bh, 3), 0, 0]

    if patch.board_outline_polygon is not None:
        pts = list(patch.board_outline_polygon)
        ring = list(pts[:-1]) if (len(pts) >= 2 and pts[0] == pts[-1]) else list(pts)
        rect_bb = None
        if len(ring) == 4:
            xs = sorted({round(float(p[0]), 2) for p in ring})
            ys = sorted({round(float(p[1]), 2) for p in ring})
            if len(xs) == 2 and len(ys) == 2:
                corners = {(xs[0], ys[0]), (xs[1], ys[0]), (xs[1], ys[1]), (xs[0], ys[1])}
                if {(round(float(p[0]), 2), round(float(p[1]), 2)) for p in ring} == corners:
                    rect_bb = (xs[0], ys[0], xs[1], ys[1])
        if cr > 0.0:
            if rect_bb is not None:
                ox1, oy1, ox2, oy2 = rect_bb
                return _rounded_rect_path(ox1, oy2, ox2 - ox1, oy2 - oy1, cr)
            return filleted_polygon_to_v4_path(pts, default_radius_mil=cr)
        return _polygon_to_v4_path([(float(p[0]), float(p[1])) for p in pts])
    if patch.board_size_mil is not None:
        bw, bh = patch.board_size_mil
        return _rounded_rect_path(0.0, round(bh, 3), bw, bh, cr)
    return None


def _authored_patch(pcb, doc, data):
    _fields(
        data,
        (),
        (
            "units",
            "stackup",
            "fab_rules",
            "placements",
            "follow_silk_for_moved",
            "tracks",
            "vias",
            "colors",
            "net_attrs",
            "auto_color_interfaces",
            "preserve_manual_net_attrs",
            "remove_track_ids",
            "remove_via_ids",
            "pours",
            "remove_pour_ids",
            "outer_layer_gnd_pour",
            "fills",
            "remove_fill_ids",
            "silk_texts",
            "remove_silk_text_ids",
            "hide_designators",
            "via_tented",
            "regions",
            "remove_region_ids",
            "cutouts",
            "clear_existing_cutouts",
            "outline",
        ),
    )
    units_raw = data.get("units", "mil")
    if units_raw not in ("mil", "mm"):
        raise ValueError(f"Invalid units {units_raw!r}; expected 'mil' or 'mm'")
    scale = _MM_TO_MIL if units_raw == "mm" else 1.0

    patch = PcbPatch(authored_only=True, preserve_manual_net_attrs=False)

    # Explicit 2/4/6/8/10/12-layer copper stackup activation (evaluated BEFORE tracks/vias/pours pre-checks)
    if "stackup" in data:
        st_raw = data["stackup"]
        _fields(st_raw, ("copper_layers",), ("layer_names", "layer_roles"))
        raw_cu = st_raw["copper_layers"]
        if not isinstance(raw_cu, list) or not raw_cu:
            raise ValueError("stackup.copper_layers must be a non-empty list of copper layer IDs")
        cu_list: list[int] = []
        for idx_l, lid_raw in enumerate(raw_cu):
            lid = _int(lid_raw, f"stackup.copper_layers[{idx_l}]")
            if lid not in {1, 2} and not (15 <= lid <= 46):
                raise ValueError(
                    f"stackup.copper_layers[{idx_l}]={lid} is not a valid copper layer ID (1, 2, or 15..46)"
                )
            if lid in cu_list:
                raise ValueError(f"Duplicate copper layer ID {lid} in stackup.copper_layers")
            cu_list.append(lid)
        if 1 not in cu_list or 2 not in cu_list:
            raise ValueError("stackup.copper_layers must include outer copper layers 1 (Top) and 2 (Bottom)")
        if len(cu_list) not in _VALID_STACKUP_LAYER_COUNTS:
            raise ValueError(
                f"stackup.copper_layers count {len(cu_list)} unsupported; expected one of {sorted(_VALID_STACKUP_LAYER_COUNTS)}"
            )
        cu_set = set(cu_list)
        # Fail-fast if deactivating an inner layer that still carries tracks or pours not removed in this batch
        rm_t_pre = set(data.get("remove_track_ids") or ())
        rm_p_pre = set(data.get("remove_pour_ids") or ())
        for tr in pcb.tracks:
            if 15 <= tr.layer_id <= 46 and tr.layer_id not in cu_set and tr.track_id not in rm_t_pre:
                raise ValueError(
                    f"Cannot deactivate inner layer {tr.layer_id}: existing track {tr.track_id} ({tr.net}) still lives on it"
                )
        for pr in pcb.pours:
            if 15 <= pr.layer_id <= 46 and pr.layer_id not in cu_set and pr.pour_id not in rm_p_pre:
                raise ValueError(
                    f"Cannot deactivate inner layer {pr.layer_id}: existing pour {pr.pour_id} ({pr.name}) still lives on it"
                )
        patch.stackup_copper_layers = list(cu_list)

        if "layer_names" in st_raw:
            ln_raw = st_raw["layer_names"]
            if not isinstance(ln_raw, dict):
                raise ValueError("stackup.layer_names must be an object mapping layer_id -> name")
            for k_lid, v_name in ln_raw.items():
                try:
                    lid_i = int(k_lid)
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"Invalid layer ID key {k_lid!r} in stackup.layer_names") from exc
                if lid_i not in cu_set:
                    raise ValueError(
                        f"stackup.layer_names references layer {lid_i} not in stackup.copper_layers"
                    )
                patch.stackup_layer_names[lid_i] = _non_empty_str(
                    v_name, f"stackup.layer_names[{k_lid!r}]"
                )

        if "layer_roles" in st_raw:
            lr_raw = st_raw["layer_roles"]
            if not isinstance(lr_raw, dict):
                raise ValueError("stackup.layer_roles must be an object mapping layer_id -> role")
            for k_lid, v_role in lr_raw.items():
                try:
                    lid_i = int(k_lid)
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"Invalid layer ID key {k_lid!r} in stackup.layer_roles") from exc
                if lid_i not in cu_set:
                    raise ValueError(
                        f"stackup.layer_roles references layer {lid_i} not in stackup.copper_layers"
                    )
                role_norm = _non_empty_str(v_role, f"stackup.layer_roles[{k_lid!r}]").upper()
                if role_norm not in _VALID_STACKUP_LAYER_ROLES:
                    raise ValueError(
                        f"Invalid role {v_role!r} for layer {lid_i}; allowed: {sorted(_VALID_STACKUP_LAYER_ROLES)}"
                    )
                patch.stackup_layer_roles[lid_i] = role_norm

    # Explicit native fab_rules synchronization (EasyEDA Pro RULE records)
    fr_clean: dict[str, object] = {}
    if "fab_rules" in data:
        fr_raw = data["fab_rules"]
        _fields(
            fr_raw,
            (),
            (
                "copper_clearance_mil",
                "min_track_mil",
                "min_drill_mil",
                "min_annular_ring_mil",
                "min_hole_gap_mil",
                "via_tented",
                "via_top_expan_mil",
                "via_bot_expan_mil",
                "diff_rules",
            ),
        )
        if not fr_raw:
            raise ValueError("fab_rules must specify at least one rule field")
        for rk, floor_val in (
            ("copper_clearance_mil", 1.5),
            ("min_track_mil", 1.5),
            ("min_drill_mil", 3.0),
            ("min_annular_ring_mil", 1.5),
            ("min_hole_gap_mil", 3.0),
        ):
            if rk in fr_raw:
                rv = _number(fr_raw[rk])
                if rv < floor_val:
                    raise ValueError(f"fab_rules.{rk}={rv} must be >= {floor_val} mil")
                fr_clean[rk] = rv
        if "via_tented" in fr_raw:
            fr_clean["via_tented"] = _bool(fr_raw["via_tented"], "fab_rules.via_tented")
        for ek in ("via_top_expan_mil", "via_bot_expan_mil"):
            if ek in fr_raw:
                fr_clean[ek] = _number(fr_raw[ek])
        if "diff_rules" in fr_raw:
            dr_raw = fr_raw["diff_rules"]
            _diff_fields = (
                "min_width_mil",
                "default_width_mil",
                "max_width_mil",
                "min_gap_mil",
                "default_gap_mil",
                "max_skew_mil",
                "impedance_ohm",
                "nets",
                "pairs",
            )

            def _clean_one_diff_rule(item_raw: dict, *, require_name: bool, label: str) -> dict[str, object]:
                req = ("name",) if require_name else ()
                opt = _diff_fields if require_name else ("name", *_diff_fields)
                _fields(item_raw, req, opt)
                if not item_raw:
                    raise ValueError(f"{label} must specify at least one rule field")
                out_d: dict[str, object] = {}
                if "name" in item_raw:
                    out_d["name"] = _non_empty_str(item_raw["name"], f"{label}.name")
                for dk in (
                    "min_width_mil",
                    "default_width_mil",
                    "max_width_mil",
                    "min_gap_mil",
                    "default_gap_mil",
                    "max_skew_mil",
                    "impedance_ohm",
                ):
                    if dk in item_raw:
                        dv = _number(item_raw[dk])
                        if dk == "max_skew_mil":
                            if dv < 0.0:
                                raise ValueError(f"{label}.{dk} must be >= 0, got {dv!r}")
                        elif dv <= 0.0:
                            raise ValueError(f"{label}.{dk} must be > 0, got {dv!r}")
                        out_d[dk] = dv
                if "nets" in item_raw:
                    nlist = item_raw["nets"]
                    if not isinstance(nlist, list) or not all(isinstance(n, str) and n.strip() for n in nlist):
                        raise ValueError(f"{label}.nets must be a list of non-empty strings")
                    out_d["nets"] = [n.strip() for n in nlist]
                if "pairs" in item_raw:
                    plist = item_raw["pairs"]
                    if not isinstance(plist, list) or not all(
                        isinstance(p, (list, tuple)) and len(p) == 2 and all(isinstance(x, str) and x.strip() for x in p)
                        for p in plist
                    ):
                        raise ValueError(f"{label}.pairs must be a list of [p_net, n_net] pairs")
                    out_d["pairs"] = [[p[0].strip(), p[1].strip()] for p in plist]
                if len(out_d) == (1 if "name" in out_d else 0):
                    raise ValueError(f"{label} must specify at least one numeric/target diff rule field")
                return out_d

            if isinstance(dr_raw, dict):
                fr_clean["diff_rules"] = _clean_one_diff_rule(
                    dr_raw, require_name=False, label="fab_rules.diff_rules"
                )
            elif isinstance(dr_raw, list):
                if not dr_raw:
                    raise ValueError("fab_rules.diff_rules list must be non-empty")
                seen_dr_names: set[str] = set()
                dr_list_clean: list[dict[str, object]] = []
                for idx_dr, item_dr in enumerate(dr_raw):
                    cleaned = _clean_one_diff_rule(
                        item_dr, require_name=True, label=f"fab_rules.diff_rules[{idx_dr}]"
                    )
                    rname_l = str(cleaned["name"])
                    if rname_l in seen_dr_names:
                        raise ValueError(f"Duplicate diff_rules name {rname_l!r}")
                    seen_dr_names.add(rname_l)
                    dr_list_clean.append(cleaned)
                fr_clean["diff_rules"] = dr_list_clean
            else:
                raise ValueError("fab_rules.diff_rules must be an object or a list of named diff-rule objects")
        patch.fab_rules = fr_clean
    if "via_tented" in data:
        vt_top = _bool(data["via_tented"], "via_tented")
        if patch.fab_rules is None:
            patch.fab_rules = {"via_tented": vt_top}
        elif "via_tented" not in patch.fab_rules:
            patch.fab_rules["via_tented"] = vt_top

    layers = sorted(patch.stackup_copper_layers) if patch.stackup_copper_layers is not None else active_copper_layers(pcb)
    valid_region_layers = set(pcb.layers.keys()) | set(layers)
    nets = {p.net for c in pcb.components.values() for p in c.pads if p.net}

    des_attr_by_comp = {
        str(body.get("parentId") or ""): rid
        for rid, (_, kind, body) in doc.records.items()
        if kind == "ATTR" and isinstance(body, dict) and body.get("key") == "Designator"
    }

    follow_silk_global = (
        _bool(data["follow_silk_for_moved"], "follow_silk_for_moved")
        if "follow_silk_for_moved" in data
        else False
    )

    placements_raw = data.get("placements", {})
    if not isinstance(placements_raw, dict):
        raise ValueError("placements must be an object mapping designator -> placement spec")
    for ref, spec in placements_raw.items():
        _fields(spec, (), ("pos_mil", "angle", "layer_id", "silk", "follow_silk"))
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
        follow_silk_item = (
            _bool(spec["follow_silk"], f"placements.{ref}.follow_silk")
            if "follow_silk" in spec
            else follow_silk_global
        )
        if "silk" in spec and spec.get("follow_silk") is True:
            raise ValueError(f"placements.{ref}: specify either explicit 'silk' or 'follow_silk': true, not both")
        if "silk" in spec:
            silk = spec["silk"]
            _fields(silk, ("x", "y"), ("angle", "mirror", "visible", "font_size", "origin"))
            akey = des_attr_by_comp.get(comp.comp_id)
            if not akey or akey not in doc.records:
                raise ValueError(f"No Designator silkscreen ATTR record for {ref}")
            if doc.records[akey][2].get("locked"):
                raise ValueError(f"Locked silkscreen for {ref}")
            sx = _scaled(silk["x"], scale)
            sy = _scaled(silk["y"], scale)
            s_ang = round(_number(silk["angle"]), 2) % 360 if "angle" in silk else None
            s_mir = _bool(silk["mirror"], f"placements.{ref}.silk.mirror") if "mirror" in silk else None
            s_vis = _bool(silk["visible"], f"placements.{ref}.silk.visible") if "visible" in silk else None
            s_fs = None
            if "font_size" in silk:
                s_fs = _scaled(silk["font_size"], scale)
                if s_fs <= 0:
                    raise ValueError(f"placements.{ref}.silk.font_size must be > 0, got {silk['font_size']!r}")
            s_org = None
            if "origin" in silk:
                s_org = str(silk["origin"]).strip().upper()
                valid_origins = {
                    "CENTER_MIDDLE",
                    "LEFT_BOTTOM",
                    "LEFT_MIDDLE",
                    "LEFT_TOP",
                    "CENTER_BOTTOM",
                    "CENTER_TOP",
                    "RIGHT_BOTTOM",
                    "RIGHT_MIDDLE",
                    "RIGHT_TOP",
                }
                if s_org not in valid_origins:
                    raise ValueError(
                        f"placements.{ref}.silk.origin must be one of {sorted(valid_origins)}, got {silk['origin']!r}"
                    )
            patch.placements[ref] = PlacementUpdate(
                x,
                y,
                angle,
                layer,
                silk_x=sx,
                silk_y=sy,
                silk_mirror=s_mir,
                silk_visible=s_vis,
                silk_font_size=s_fs,
                update_silk=True,
                silk_angle_override=s_ang,
                silk_origin=s_org,
            )
        elif follow_silk_item and (x != comp.x or y != comp.y or int(layer) != int(comp.layer_id)):
            akey = des_attr_by_comp.get(comp.comp_id)
            if akey and akey in doc.records:
                abody = doc.records[akey][2]
                if abody.get("locked"):
                    raise ValueError(f"Locked silkscreen for {ref} (follow_silk enabled)")
                dx_m = float(x) - float(comp.x)
                dy_m = float(y) - float(comp.y)
                old_sx = float(abody.get("x") if abody.get("x") is not None else comp.x)
                old_sy = float(abody.get("y") if abody.get("y") is not None else comp.y)
                new_sx = round(old_sx + dx_m, 3)
                new_sy = round(old_sy + dy_m, 3)
                new_mir = (int(layer) == 2) if int(layer) != int(comp.layer_id) else None
                old_org = str(abody.get("origin") or "CENTER_MIDDLE")
                patch.placements[ref] = PlacementUpdate(
                    x,
                    y,
                    angle,
                    layer,
                    silk_x=new_sx,
                    silk_y=new_sy,
                    silk_mirror=new_mir,
                    update_silk=True,
                    silk_origin=old_org,
                )
            else:
                patch.placements[ref] = PlacementUpdate(x, y, angle, layer)
        else:
            patch.placements[ref] = PlacementUpdate(x, y, angle, layer)

    tracks_raw = data.get("tracks", [])
    if not isinstance(tracks_raw, list):
        raise ValueError("tracks must be a list")
    for t in tracks_raw:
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
    vias_raw = data.get("vias", [])
    if not isinstance(vias_raw, list):
        raise ValueError("vias must be a list")
    for via in vias_raw:
        _fields(via, ("net", "pos_mil", "od_mil", "drill_mil"), ("top_solder_expan_mil", "bot_solder_expan_mil"))
        od, drill = _number(via["od_mil"]), _number(via["drill_mil"])
        if not od > drill > 0 or od < min_od or drill < min_drill:
            raise ValueError(
                f"Invalid or undersized through via: {via} "
                f"({len(layers)}L board requires od_mil >= {min_od}, drill_mil >= {min_drill}, od_mil > drill_mil)"
            )
        t_exp = _number(via["top_solder_expan_mil"]) if "top_solder_expan_mil" in via else None
        b_exp = _number(via["bot_solder_expan_mil"]) if "bot_solder_expan_mil" in via else None
        patch.vias.append(
            ViaSpec(
                via["net"],
                *_point(via["pos_mil"]),
                od,
                drill,
                top_solder_expansion=t_exp,
                bottom_solder_expansion=b_exp,
            )
        )

    preserve_manual_net_attrs = (
        _bool(data["preserve_manual_net_attrs"], "preserve_manual_net_attrs")
        if "preserve_manual_net_attrs" in data
        else True
    )
    patch.preserve_manual_net_attrs = preserve_manual_net_attrs

    existing_net_bodies: dict[str, dict] = {}
    for rid_n, (_, kind_n, body_n) in doc.records.items():
        if kind_n == "NET" and isinstance(body_n, dict):
            try:
                parsed_n = json.loads(rid_n)
                if isinstance(parsed_n, list) and len(parsed_n) >= 2 and parsed_n[1]:
                    existing_net_bodies[str(parsed_n[1])] = dict(body_n)
            except (json.JSONDecodeError, TypeError, ValueError):
                pass

    colors_raw = data.get("colors", {})
    if not isinstance(colors_raw, dict):
        raise ValueError("colors must be an object mapping net -> #RRGGBB")
    for net, color in colors_raw.items():
        if not isinstance(color, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
            raise ValueError(f"Invalid #RRGGBB color {color!r}")
        patch.net_attributes[net] = {"specialColor": color.lower()}

    auto_col_raw = data.get("auto_color_interfaces")
    if auto_col_raw is not None and auto_col_raw is not False:
        if auto_col_raw is True:
            for net_n in sorted(nets):
                inferred = _infer_palette_color(net_name=net_n)
                if not inferred:
                    continue
                if net_n in patch.net_attributes and patch.net_attributes[net_n].get("specialColor"):
                    continue
                ex_body = existing_net_bodies.get(net_n)
                if preserve_manual_net_attrs and ex_body and str(ex_body.get("specialColor") or "").strip():
                    continue
                merged_auto = _merge_net_attr_body(
                    ex_body,
                    {"specialColor": inferred},
                    preserve_manual=preserve_manual_net_attrs,
                )
                patch.net_attributes[net_n] = merged_auto
        elif isinstance(auto_col_raw, (list, dict)):
            built_attrs = build_native_net_attributes_from_manifest(
                auto_col_raw,
                existing_net_bodies if preserve_manual_net_attrs else None,
                preserve_manual=preserve_manual_net_attrs,
            )
            for net_n, bdict in built_attrs.items():
                if net_n not in nets:
                    continue
                merged_n = _merge_net_attr_body(
                    patch.net_attributes.get(net_n) or existing_net_bodies.get(net_n),
                    bdict,
                    preserve_manual=preserve_manual_net_attrs,
                )
                patch.net_attributes[net_n] = merged_n
        else:
            raise ValueError(
                "auto_color_interfaces must be a boolean, interface manifest dict, or list of interface entries"
            )

    net_attrs_raw = data.get("net_attrs", {})
    if not isinstance(net_attrs_raw, dict):
        raise ValueError("net_attrs must be an object mapping net -> EasyEDA NET attributes")
    _allowed_net_attr_keys = {
        *NATIVE_NET_ATTR_FIELDS,
        "special_color",
        "color",
        "net_type",
        "differential_name",
        "diff_pair",
        "is_positive_net",
        "is_positive",
        "equal_length_group_name",
        "equal_length_group",
        "ret_line",
    }
    for net_n, raw_attr in net_attrs_raw.items():
        if not isinstance(raw_attr, dict) or not raw_attr:
            raise ValueError(f"net_attrs[{net_n!r}] must be a non-empty object")
        bad_keys = sorted(set(raw_attr) - _allowed_net_attr_keys)
        if bad_keys:
            raise ValueError(
                f"Unknown net_attrs[{net_n!r}] field(s): {bad_keys}; allowed: {sorted(NATIVE_NET_ATTR_FIELDS)}"
            )
        norm_attr = _normalize_native_net_attr_dict(raw_attr)
        # Keep explicit colors override behavior predictable when `colors` and `net_attrs` both touch a net
        prior_body = existing_net_bodies.get(net_n)
        if net_n in patch.net_attributes:
            combined_base = dict(prior_body or {})
            combined_base.update(patch.net_attributes[net_n])
            prior_body = combined_base
        patch.net_attributes[net_n] = _merge_net_attr_body(
            prior_body,
            norm_attr,
            preserve_manual=preserve_manual_net_attrs,
        )
    # Expose palette size check sanity for callers
    assert DEFAULT_INTERFACE_NET_PALETTE

    pours_raw = data.get("pours", [])
    if not isinstance(pours_raw, list):
        raise ValueError("pours must be a list")
    for idx_p, pr in enumerate(pours_raw):
        _fields(
            pr,
            ("net", "layer_id", "polygon", "name"),
            ("order", "fineness", "keep_island", "force_rect"),
        )
        p_net = _non_empty_str(pr["net"], f"pours[{idx_p}].net")
        p_layer = _int(pr["layer_id"], f"pours[{idx_p}].layer_id")
        if p_layer not in layers:
            raise ValueError(
                f"Invalid pour layer_id {p_layer!r}; active copper layers on this board: {sorted(layers)}"
            )
        p_poly = _polygon(pr["polygon"], scale, f"pours[{idx_p}].polygon")
        p_name = _non_empty_str(pr["name"], f"pours[{idx_p}].name")
        p_order = _int(pr["order"], f"pours[{idx_p}].order") if "order" in pr else 0
        p_fineness = _int(pr["fineness"], f"pours[{idx_p}].fineness") if "fineness" in pr else 3
        if p_fineness < 1:
            raise ValueError(f"pours[{idx_p}].fineness must be >= 1, got {p_fineness!r}")
        p_keep_island = _bool(pr["keep_island"], f"pours[{idx_p}].keep_island") if "keep_island" in pr else False
        p_force_rect = _bool(pr["force_rect"], f"pours[{idx_p}].force_rect") if "force_rect" in pr else False
        sanitized = _sanitize_pour_polygon(p_poly)
        if len(sanitized) < 3 or abs(polygon_signed_area(sanitized)) <= 1e-3:
            raise ValueError(f"pours[{idx_p}].polygon collapses after vertex sanitization (area <= 0)")
        patch.pours.append(
            PourSpec(
                net=p_net,
                layer_id=p_layer,
                polygon=p_poly,
                name=p_name,
                order=p_order,
                fineness=p_fineness,
                keep_island=p_keep_island,
                force_rect=p_force_rect,
            )
        )

    fills_raw = data.get("fills", [])
    if not isinstance(fills_raw, list):
        raise ValueError("fills must be a list")
    for idx_f, fl in enumerate(fills_raw):
        _fields(
            fl,
            ("net", "layer_id"),
            ("polygon", "vertices", "name", "width_mil", "fill_style", "locked", "is_bridging_copper"),
        )
        f_net = _non_empty_str(fl["net"], f"fills[{idx_f}].net")
        f_layer = _int(fl["layer_id"], f"fills[{idx_f}].layer_id")
        if f_layer not in layers:
            raise ValueError(
                f"Invalid fill layer_id {f_layer!r}; active copper layers on this board: {sorted(layers)}"
            )
        has_fp = "polygon" in fl
        has_fv = "vertices" in fl
        if has_fp == has_fv:
            raise ValueError(f"fills[{idx_f}] must specify exactly one of 'polygon' or 'vertices'")
        f_name = str(fl["name"]).strip() if "name" in fl else ""
        f_width = _number(fl["width_mil"]) if "width_mil" in fl else 0.2
        if f_width < 0.0:
            raise ValueError(f"fills[{idx_f}].width_mil must be >= 0, got {f_width!r}")
        f_style = str(fl.get("fill_style", "SOLID") or "SOLID").strip().upper()
        if f_style not in {"SOLID", "NONE", "GRID"}:
            raise ValueError(f"fills[{idx_f}].fill_style must be SOLID/NONE/GRID, got {f_style!r}")
        f_locked = _bool(fl["locked"], f"fills[{idx_f}].locked") if "locked" in fl else False
        f_bridge = (
            _bool(fl["is_bridging_copper"], f"fills[{idx_f}].is_bridging_copper")
            if "is_bridging_copper" in fl
            else False
        )
        if has_fv:
            f_verts = _cutout_vertices(fl["vertices"], scale, f"fills[{idx_f}].vertices")
            if not filleted_polygon_to_v4_path(f_verts):
                raise ValueError(f"fills[{idx_f}].vertices produced empty fill path")
            has_arc = any(v[2] > 1e-3 for v in f_verts)
            f_poly = expand_filleted_polygon(f_verts) if has_arc else [(v[0], v[1]) for v in f_verts]
            patch.fills.append(
                FillSpec(
                    net=f_net,
                    layer_id=f_layer,
                    polygon=f_poly,
                    name=f_name,
                    width_mil=f_width,
                    fill_style=f_style,
                    locked=f_locked,
                    is_bridging_copper=f_bridge,
                    vertices=f_verts,
                )
            )
        else:
            f_poly = _polygon(fl["polygon"], scale, f"fills[{idx_f}].polygon")
            patch.fills.append(
                FillSpec(
                    net=f_net,
                    layer_id=f_layer,
                    polygon=f_poly,
                    name=f_name,
                    width_mil=f_width,
                    fill_style=f_style,
                    locked=f_locked,
                    is_bridging_copper=f_bridge,
                )
            )

    silk_texts_raw = data.get("silk_texts", [])
    if not isinstance(silk_texts_raw, list):
        raise ValueError("silk_texts must be a list")
    valid_silk_origins = {
        "CENTER_MIDDLE",
        "LEFT_BOTTOM",
        "LEFT_MIDDLE",
        "LEFT_TOP",
        "CENTER_BOTTOM",
        "CENTER_TOP",
        "RIGHT_BOTTOM",
        "RIGHT_MIDDLE",
        "RIGHT_TOP",
    }
    for idx_s, st in enumerate(silk_texts_raw):
        _fields(
            st,
            ("text", "layer_id", "pos_mil"),
            ("font_size_mil", "stroke_width_mil", "angle", "bold", "origin", "mirror", "font_family", "locked"),
        )
        s_txt = _non_empty_str(st["text"], f"silk_texts[{idx_s}].text")
        s_lid = _int(st["layer_id"], f"silk_texts[{idx_s}].layer_id")
        if s_lid not in {3, 4} and s_lid not in valid_region_layers:
            raise ValueError(f"Invalid silk_texts[{idx_s}].layer_id {s_lid!r}; expected 3 (Top Silk) or 4 (Bottom Silk)")
        sx, sy = _point(st["pos_mil"], 1.0)
        s_fs = _number(st["font_size_mil"]) if "font_size_mil" in st else 40.0
        if s_fs <= 0.0:
            raise ValueError(f"silk_texts[{idx_s}].font_size_mil must be > 0, got {s_fs!r}")
        s_sw = _number(st["stroke_width_mil"]) if "stroke_width_mil" in st else round(max(4.0, min(12.0, s_fs * 0.2)), 2)
        if s_sw <= 0.0:
            raise ValueError(f"silk_texts[{idx_s}].stroke_width_mil must be > 0, got {s_sw!r}")
        s_ang = _number(st["angle"]) % 360.0 if "angle" in st else 0.0
        s_bold = _bool(st["bold"], f"silk_texts[{idx_s}].bold") if "bold" in st else True
        s_org = str(st.get("origin", "LEFT_BOTTOM") or "LEFT_BOTTOM").strip().upper()
        if s_org not in valid_silk_origins:
            raise ValueError(f"silk_texts[{idx_s}].origin invalid: {s_org!r}")
        s_mir = _bool(st["mirror"], f"silk_texts[{idx_s}].mirror") if "mirror" in st else False
        s_ff = _non_empty_str(st["font_family"], f"silk_texts[{idx_s}].font_family") if "font_family" in st else "default"
        s_locked = _bool(st["locked"], f"silk_texts[{idx_s}].locked") if "locked" in st else False
        patch.silk_texts.append(
            SilkTextSpec(
                layer_id=s_lid,
                x=sx,
                y=sy,
                text=s_txt,
                font_size=s_fs,
                stroke_width=s_sw,
                angle=s_ang,
                bold=s_bold,
                origin=s_org,
                mirror=s_mir,
                font_family=s_ff,
                locked=s_locked,
            )
        )

    if "hide_designators" in data:
        hd_raw = data["hide_designators"]
        target_vis: bool = False
        chosen_refs: list[str] = []
        if isinstance(hd_raw, list):
            for r_tok in hd_raw:
                r_s = _non_empty_str(r_tok, "hide_designators[]")
                if r_s not in pcb.components:
                    raise ValueError(f"Unknown designator in hide_designators: {r_s!r}")
                chosen_refs.append(r_s)
        elif isinstance(hd_raw, dict):
            _fields(hd_raw, (), ("refs", "packages", "keep_refs", "all", "visible"))
            if "visible" in hd_raw:
                target_vis = _bool(hd_raw["visible"], "hide_designators.visible")
            keep_set: set[str] = set()
            if "keep_refs" in hd_raw:
                kr_raw = hd_raw["keep_refs"]
                if not isinstance(kr_raw, list):
                    raise ValueError("hide_designators.keep_refs must be a list")
                for kr in kr_raw:
                    ks = _non_empty_str(kr, "hide_designators.keep_refs[]")
                    if ks not in pcb.components:
                        raise ValueError(f"Unknown designator in hide_designators.keep_refs: {ks!r}")
                    keep_set.add(ks)
            if "refs" in hd_raw:
                rf_raw = hd_raw["refs"]
                if not isinstance(rf_raw, list):
                    raise ValueError("hide_designators.refs must be a list")
                for rr in rf_raw:
                    rs = _non_empty_str(rr, "hide_designators.refs[]")
                    if rs not in pcb.components:
                        raise ValueError(f"Unknown designator in hide_designators.refs: {rs!r}")
                    if rs not in keep_set:
                        chosen_refs.append(rs)
            if "packages" in hd_raw:
                pk_raw = hd_raw["packages"]
                if not isinstance(pk_raw, list) or not pk_raw:
                    raise ValueError("hide_designators.packages must be a non-empty list of package tokens")
                pk_tokens = [_non_empty_str(pt, "hide_designators.packages[]").upper() for pt in pk_raw]
                for des_k, comp_k in sorted(pcb.components.items()):
                    if des_k in keep_set:
                        continue
                    fp_u = (comp_k.footprint_name or "").upper()
                    if any(tok in fp_u for tok in pk_tokens):
                        chosen_refs.append(des_k)
            if hd_raw.get("all"):
                if _bool(hd_raw["all"], "hide_designators.all"):
                    for des_k in sorted(pcb.components):
                        if des_k not in keep_set:
                            chosen_refs.append(des_k)
        else:
            raise ValueError("hide_designators must be a list of refs or a filter object")
        for des_h in dict.fromkeys(chosen_refs):
            akey_h = des_attr_by_comp.get(pcb.components[des_h].comp_id)
            if akey_h and akey_h in doc.records and doc.records[akey_h][2].get("locked"):
                raise ValueError(f"Locked Designator ATTR for {des_h} in hide_designators")
            patch.designator_visibility[des_h] = target_vis

    regions_raw = data.get("regions", [])
    if not isinstance(regions_raw, list):
        raise ValueError("regions must be a list")
    for idx_r, reg in enumerate(regions_raw):
        _fields(reg, ("layer_id", "polygon", "prohibit_types"), ("name", "locked"))
        r_layer = _int(reg["layer_id"], f"regions[{idx_r}].layer_id")
        if r_layer not in valid_region_layers:
            raise ValueError(
                f"Invalid region layer_id {r_layer!r}; valid layers on this board: {sorted(valid_region_layers)}"
            )
        r_poly = _polygon(reg["polygon"], scale, f"regions[{idx_r}].polygon")
        raw_pt = reg["prohibit_types"]
        if not isinstance(raw_pt, list) or not raw_pt:
            raise ValueError(f"regions[{idx_r}].prohibit_types must be a non-empty list of strings")
        r_prohibit: list[str] = []
        for tok in raw_pt:
            if not isinstance(tok, str) or not tok.strip():
                raise ValueError(f"regions[{idx_r}].prohibit_types contains invalid entry {tok!r}")
            norm = tok.strip().upper()
            if norm not in _VALID_REGION_PROHIBIT_TYPES:
                raise ValueError(
                    f"Unknown prohibit_type {tok!r}; allowed: {sorted(_VALID_REGION_PROHIBIT_TYPES)}"
                )
            if norm in r_prohibit:
                raise ValueError(f"Duplicate prohibit_type {norm!r} in regions[{idx_r}]")
            r_prohibit.append(norm)
        r_name = ""
        if "name" in reg:
            if not isinstance(reg["name"], str):
                raise ValueError(f"regions[{idx_r}].name must be a string")
            r_name = reg["name"].strip()
        r_locked = _bool(reg["locked"], f"regions[{idx_r}].locked") if "locked" in reg else True
        patch.regions.append(
            RegionSpec(
                layer_id=r_layer,
                polygon=r_poly,
                prohibit_types=r_prohibit,
                name=r_name,
                locked=r_locked,
            )
        )

    if "clear_existing_cutouts" in data:
        patch.clear_existing_cutouts = _bool(data["clear_existing_cutouts"], "clear_existing_cutouts")
    cutouts_raw = data.get("cutouts", [])
    if not isinstance(cutouts_raw, list):
        raise ValueError("cutouts must be a list")
    for idx_c, cut in enumerate(cutouts_raw):
        _fields(cut, (), ("polygon", "vertices", "name", "locked"))
        has_poly = "polygon" in cut
        has_verts = "vertices" in cut
        if has_poly == has_verts:
            raise ValueError(f"cutouts[{idx_c}] must specify exactly one of 'polygon' or 'vertices'")
        c_name = ""
        if "name" in cut:
            if not isinstance(cut["name"], str):
                raise ValueError(f"cutouts[{idx_c}].name must be a string")
            c_name = cut["name"].strip()
        c_locked = _bool(cut["locked"], f"cutouts[{idx_c}].locked") if "locked" in cut else True
        if has_verts:
            verts = _cutout_vertices(cut["vertices"], scale, f"cutouts[{idx_c}].vertices")
            if not filleted_polygon_to_v4_path(verts):
                raise ValueError(f"cutouts[{idx_c}].vertices produced empty cutout path")
            has_arc = any(v[2] > 1e-3 for v in verts)
            c_poly = expand_filleted_polygon(verts) if has_arc else [(v[0], v[1]) for v in verts]
            patch.cutouts.append(
                CutoutSlotSpec(polygon=c_poly, name=c_name, locked=c_locked, vertices=verts)
            )
        else:
            c_poly = _polygon(cut["polygon"], scale, f"cutouts[{idx_c}].polygon")
            patch.cutouts.append(CutoutSlotSpec(polygon=c_poly, name=c_name, locked=c_locked))

    if "outline" in data:
        outline = data["outline"]
        _fields(outline, (), ("polygon", "size_mil", "size", "corner_radius_mil", "corner_radius"))
        has_opoly = "polygon" in outline
        has_size_mil = "size_mil" in outline
        has_size = "size" in outline
        if has_size_mil and has_size:
            raise ValueError("outline cannot specify both 'size_mil' and 'size'")
        if has_opoly == (has_size_mil or has_size):
            raise ValueError("outline must specify either 'polygon' or 'size_mil'/'size'")
        if "corner_radius_mil" in outline and "corner_radius" in outline:
            raise ValueError("outline cannot specify both 'corner_radius_mil' and 'corner_radius'")
        cr = 0.0
        if "corner_radius_mil" in outline:
            cr = _number(outline["corner_radius_mil"])
        elif "corner_radius" in outline:
            cr = _scaled(outline["corner_radius"], scale)
        if cr < 0:
            raise ValueError(f"outline corner radius must be >= 0, got {cr!r}")
        if has_opoly:
            patch.board_outline_polygon = _polygon(outline["polygon"], scale, "outline.polygon")
            patch.board_corner_radius_mil = cr
        else:
            raw_sz = outline["size_mil"] if has_size_mil else outline["size"]
            sz_scale = 1.0 if has_size_mil else scale
            if not isinstance(raw_sz, (list, tuple)) or len(raw_sz) != 2:
                raise ValueError("outline size must be [width, height]")
            bw = _scaled(raw_sz[0], sz_scale)
            bh = _scaled(raw_sz[1], sz_scale)
            if bw <= 0 or bh <= 0:
                raise ValueError(f"outline width and height must be > 0, got {[bw, bh]!r}")
            if cr >= 0.5 * min(bw, bh):
                raise ValueError(
                    f"outline corner radius {cr} mil must be < half of min(width, height)={0.5 * min(bw, bh):.3f} mil"
                )
            patch.board_size_mil = (bw, bh)
            patch.board_corner_radius_mil = cr

    guarded_outer_summary: dict | None = None
    if "outer_layer_gnd_pour" in data:
        ogp_raw = data["outer_layer_gnd_pour"]
        if isinstance(ogp_raw, dict):
            _fields(
                ogp_raw,
                (),
                (
                    "mode",
                    "net",
                    "layers",
                    "edge_inset_mil",
                    "hs_clearance_mil",
                    "crystal_clearance_mil",
                    "slot_pullback_mil",
                    "keep_island",
                    "remove_dead_copper",
                    "inherit_keepouts",
                    "order",
                    "fineness",
                    "diff_nets",
                    "crystal_nets",
                    "crystal_refs",
                    "extra_keepout_polygons",
                ),
            )
        elif not isinstance(ogp_raw, str):
            raise ValueError("outer_layer_gnd_pour must be 'guarded', 'none', or a config object")
        outline_ovr = patch.board_outline_polygon
        bbox_ovr = None
        if patch.board_size_mil is not None:
            bx1_o, by1_o = pcb.board_bbox[0], pcb.board_bbox[1]
            bbox_ovr = (bx1_o, by1_o, bx1_o + patch.board_size_mil[0], by1_o + patch.board_size_mil[1])
            outline_ovr = [
                (bx1_o, by1_o),
                (bx1_o + patch.board_size_mil[0], by1_o),
                (bx1_o + patch.board_size_mil[0], by1_o + patch.board_size_mil[1]),
                (bx1_o, by1_o + patch.board_size_mil[1]),
            ]
        elif outline_ovr is not None:
            xs_o = [p[0] for p in outline_ovr]
            ys_o = [p[1] for p in outline_ovr]
            bbox_ovr = (min(xs_o), min(ys_o), max(xs_o), max(ys_o))
        synth = synthesize_guarded_outer_gnd_pour(
            pcb,
            ogp_raw,
            extra_tracks=patch.tracks,
            remove_track_ids=data.get("remove_track_ids") or (),
            extra_regions=patch.regions,
            extra_cutouts=patch.cutouts,
            outline_override=outline_ovr,
            board_bbox_override=bbox_ovr,
            extra_net_attrs=patch.net_attributes,
        )
        patch.pours.extend(synth["pours"])
        patch.regions.extend(synth["regions"])
        guarded_outer_summary = synth["summary"]
    patch._guarded_outer_pour_summary = guarded_outer_summary  # type: ignore[attr-defined]

    sorted_nets = sorted(nets)
    for name in [*patch.net_attributes, *(e.net for e in [*patch.tracks, *patch.vias, *patch.pours, *patch.fills])]:
        if name not in nets:
            close = get_close_matches(name, sorted_nets, n=5, cutoff=0.6)
            hint = f"; did you mean {close}" if close else ""
            raise ValueError(f"Unknown pad net {name!r}; use the exact name{hint}")

    for key, known, target, check_locked in [
        (
            "remove_track_ids",
            {t.track_id for t in pcb.tracks if t.layer_id in layers},
            patch.remove_track_ids,
            True,
        ),
        ("remove_via_ids", {v.via_id for v in pcb.vias}, patch.remove_via_ids, True),
        (
            "remove_pour_ids",
            {rid for rid, (_, kind, _) in doc.records.items() if kind == "POUR"},
            patch.remove_pour_ids,
            True,
        ),
        (
            "remove_region_ids",
            {rid for rid, (_, kind, _) in doc.records.items() if kind == "REGION"},
            patch.remove_region_ids,
            False,
        ),
        (
            "remove_fill_ids",
            {rid for rid, (_, kind, body) in doc.records.items() if kind == "FILL" and int((body or {}).get("layerId") or 0) in layers},
            patch.remove_fill_ids,
            True,
        ),
        (
            "remove_silk_text_ids",
            {rid for rid, (_, kind, _) in doc.records.items() if kind == "STRING"},
            patch.remove_silk_text_ids,
            True,
        ),
    ]:
        raw_ids = data.get(key, [])
        if not isinstance(raw_ids, list):
            raise ValueError(f"{key} must be a list of record IDs")
        for rid in raw_ids:
            if not isinstance(rid, str) or rid not in known:
                raise ValueError(f"Unknown {key}: {rid}")
            if rid in target:
                raise ValueError(f"Duplicate {key}: {rid}")
            if check_locked and doc.records[rid][2].get("locked"):
                raise ValueError(f"Locked {key}: {rid}")
            target.append(rid)

    has_outline_update = patch.board_outline_polygon is not None or patch.board_size_mil is not None
    if not any(
        (
            patch.stackup_copper_layers is not None,
            patch.fab_rules,
            patch.placements,
            patch.tracks,
            patch.vias,
            patch.net_attributes,
            patch.remove_track_ids,
            patch.remove_via_ids,
            patch.pours,
            patch.remove_pour_ids,
            patch.fills,
            patch.remove_fill_ids,
            patch.silk_texts,
            patch.remove_silk_text_ids,
            patch.designator_visibility,
            patch.regions,
            patch.remove_region_ids,
            patch.cutouts,
            patch.clear_existing_cutouts,
            has_outline_update,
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
    # except for the explicitly selected coordinates, silkscreens, outline, deletions and NET colors.
    expected = {k: (kind, body) for k, (_, kind, body) in original.records.items()}
    des_attr_by_comp = {
        str(body.get("parentId") or ""): rid
        for rid, (_, kind, body) in original.records.items()
        if kind == "ATTR" and isinstance(body, dict) and body.get("key") == "Designator"
    }
    updated_silkscreens: list[dict] = []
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
        if move.update_silk:
            akey = des_attr_by_comp[cid]
            nab = dict(expected[akey][1])
            nab["x"] = round(move.silk_x, 3)
            nab["y"] = round(move.silk_y, 3)
            if move.silk_angle_override is not None:
                nab["angle"] = round(move.silk_angle_override % 360.0, 2)
            nab["layerId"] = 4 if int(move.layer_id) == 2 else 3
            nab["origin"] = move.silk_origin or "CENTER_MIDDLE"
            if move.silk_mirror is not None:
                nab["mirror"] = bool(move.silk_mirror)
            else:
                nab["mirror"] = int(move.layer_id) == 2
            if move.silk_visible is not None:
                nab["valueVisible"] = bool(move.silk_visible)
                if "showValue" in nab:
                    nab["showValue"] = bool(move.silk_visible)
            if move.silk_font_size is not None and move.silk_font_size > 0.0:
                fs = round(float(move.silk_font_size), 1)
                nab["fontSize"] = fs
                nab["strokeWidth"] = round(max(4.0, min(8.0, fs * 0.14)), 1)
            expected[akey] = ("ATTR", nab)
            updated_silkscreens.append(
                {
                    "ref": ref,
                    "id": akey,
                    "x_mil": nab["x"],
                    "y_mil": nab["y"],
                    "angle": nab.get("angle"),
                    "layer_id": nab["layerId"],
                    "origin": nab.get("origin"),
                    "mirror": nab.get("mirror"),
                    "visible": nab.get("valueVisible"),
                    "font_size": nab.get("fontSize"),
                }
            )
        if (not move.update_silk) and int(move.layer_id) != int(pcb.components[ref].layer_id):
            akey = des_attr_by_comp.get(cid)
            if akey and akey in expected:
                nab = dict(expected[akey][1])
                nab["layerId"] = 4 if int(move.layer_id) == 2 else 3
                nab["mirror"] = int(move.layer_id) == 2
                expected[akey] = ("ATTR", nab)
                updated_silkscreens.append(
                    {
                        "ref": ref,
                        "id": akey,
                        "x_mil": nab.get("x"),
                        "y_mil": nab.get("y"),
                        "angle": nab.get("angle"),
                        "layer_id": nab["layerId"],
                        "origin": nab.get("origin"),
                        "mirror": nab["mirror"],
                        "visible": nab.get("valueVisible"),
                        "font_size": nab.get("fontSize"),
                    }
                )

    for des_v, vis_flag in (patch.designator_visibility or {}).items():
        cid_v = pcb.components[des_v].comp_id
        akey_v = des_attr_by_comp.get(cid_v)
        if akey_v and akey_v in expected:
            nab_v = dict(expected[akey_v][1])
            nab_v["valueVisible"] = bool(vis_flag)
            if "showValue" in nab_v:
                nab_v["showValue"] = bool(vis_flag)
            expected[akey_v] = ("ATTR", nab_v)

    for rid in (
        patch.remove_track_ids
        + patch.remove_via_ids
        + patch.remove_pour_ids
        + patch.remove_region_ids
        + patch.remove_fill_ids
        + patch.remove_silk_text_ids
    ):
        del expected[rid]

    if patch.remove_pour_ids:
        rm_pours = set(patch.remove_pour_ids)
        for rid in [
            k
            for k, (kind, _b) in expected.items()
            if kind == "POURED" and any(pid in str(k) for pid in rm_pours)
        ]:
            del expected[rid]

    cleared_cutout_ids: list[str] = []
    if patch.clear_existing_cutouts:
        for rid in [k for k, (kind, body) in expected.items() if _is_cutout_record(kind, body)]:
            cleared_cutout_ids.append(rid)
            del expected[rid]

    outline_updated = False
    expected_new_outline_path = None
    if patch.board_outline_polygon is not None or patch.board_size_mil is not None:
        exp_path = _expected_outline_path(patch)
        outline_key = None
        for rid, (kind, body) in expected.items():
            if (
                kind == "POLY"
                and isinstance(body, dict)
                and str(body.get("polyType") or "").upper() != "BOARD_CUTOUT"
                and (int(body.get("layerId") or 0) == 11 or body.get("polyType") == "BOARD_OUTLINE")
            ):
                outline_key = rid
                break
        if outline_key is not None:
            expected[outline_key] = (
                "POLY",
                {
                    **expected[outline_key][1],
                    "layerId": 11,
                    "polyType": "BOARD_OUTLINE",
                    "path": exp_path,
                },
            )
        else:
            expected_new_outline_path = exp_path
        outline_updated = True

    missing = set(patch.net_attributes)
    for rid, (kind, body) in expected.items():
        if kind == "NET":
            name = json.loads(rid)[1]
            if name in patch.net_attributes:
                missing.remove(name)
                expected[rid] = (
                    kind,
                    _merge_net_attr_body(
                        body,
                        patch.net_attributes[name],
                        preserve_manual=patch.preserve_manual_net_attrs,
                    ),
                )
    if missing:
        raise ValueError(f"No native NET record for {sorted(missing)}")

    # Expected LAYER updates & newly synthesized inner LAYER records from explicit `stackup`
    expected_new_layer_recs: dict[str, dict] = {}
    if patch.stackup_copper_layers is not None:
        target_cu = {int(lid) for lid in patch.stackup_copper_layers}
        seen_cu_lids: set[int] = set()
        for rid, (kind, body) in list(expected.items()):
            if kind == "LAYER" and isinstance(body, dict):
                lid_l = int(body.get("layerId") or 0)
                if lid_l in {1, 2} or 15 <= lid_l <= 46:
                    seen_cu_lids.add(lid_l)
                    nb_l = dict(body)
                    active = lid_l in target_cu
                    nb_l["use"] = active
                    nb_l["show"] = active
                    if lid_l in patch.stackup_layer_names:
                        nb_l["layerName"] = str(patch.stackup_layer_names[lid_l])
                    if lid_l in patch.stackup_layer_roles:
                        nb_l["layerRole"] = str(patch.stackup_layer_roles[lid_l])
                    expected[rid] = (kind, nb_l)
        for lid_m in sorted(lid for lid in target_cu if lid not in seen_cu_lids and 15 <= lid <= 46):
            rec_key = json.dumps(["LAYER", lid_m], separators=(",", ":"))
            expected_new_layer_recs[rec_key] = build_default_inner_layer_body(
                lid_m,
                layer_name=patch.stackup_layer_names.get(lid_m),
                layer_role=patch.stackup_layer_roles.get(lid_m),
            )

    # Expected RULE updates & newly synthesized named DIFFER_ENTAIL rules from explicit `fab_rules`
    expected_new_rule_recs: dict[str, dict] = {}
    if patch.fab_rules:
        default_diff_tpl: dict | None = None
        for rid, (kind, body) in list(expected.items()):
            if kind == "RULE" and isinstance(body, dict):
                if rid == '["RULE","DIFFER_ENTAIL","differentialPair"]':
                    default_diff_tpl = body
                nb_r = apply_authored_fab_rules_to_record(rid, body, patch.fab_rules)
                if nb_r != body:
                    expected[rid] = (kind, nb_r)
        if isinstance(patch.fab_rules.get("diff_rules"), (list, tuple)):
            for dr in patch.fab_rules["diff_rules"]:
                if not isinstance(dr, dict) or not dr.get("name"):
                    continue
                rkey = named_diff_rule_key(str(dr["name"]))
                if rkey not in expected:
                    expected_new_rule_recs[rkey] = build_named_diff_rule_body(dr, default_diff_tpl)
        solder_rkey = '["RULE","SOLDER","solderMaskExpansion"]'
        if solder_rkey not in expected and any(
            k in patch.fab_rules for k in ("via_tented", "via_top_expan_mil", "via_bot_expan_mil")
        ):
            base_solder = {
                "ruleState": "DEFAULT",
                "ruleContext": {
                    "unit": "mil",
                    "padTopExpan": 2,
                    "padBotExpan": 2,
                    "viaTopExpan": 0,
                    "viaBotExpan": 0,
                    "testPointTopExpan": 2,
                    "testPointBotExpan": 2,
                },
            }
            expected_new_rule_recs[solder_rkey] = apply_authored_fab_rules_to_record(
                solder_rkey, base_solder, patch.fab_rules
            )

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
    added_pour_recs = [(rid, actual[rid][1]) for rid in sorted(added) if actual[rid][0] == "POUR"]
    added_region_recs = [(rid, actual[rid][1]) for rid in sorted(added) if actual[rid][0] == "REGION"]
    added_cutout_recs = [
        (rid, actual[rid][1])
        for rid in sorted(added)
        if actual[rid][0] == "FILL" and int((actual[rid][1] or {}).get("layerId") or 0) == 12
    ]
    added_fill_recs = [
        (rid, actual[rid][1])
        for rid in sorted(added)
        if actual[rid][0] == "FILL" and int((actual[rid][1] or {}).get("layerId") or 0) != 12
    ]
    added_silk_text_recs = [
        (rid, actual[rid][1])
        for rid in sorted(added)
        if actual[rid][0] == "STRING"
    ]
    added_outline_recs = [
        (rid, actual[rid][1])
        for rid in sorted(added)
        if actual[rid][0] == "POLY" and (actual[rid][1] or {}).get("polyType") == "BOARD_OUTLINE"
    ]
    added_layer_recs = {rid: actual[rid][1] for rid in sorted(added) if actual[rid][0] == "LAYER"}
    added_rule_recs = {rid: actual[rid][1] for rid in sorted(added) if actual[rid][0] == "RULE"}

    def lines(items):
        return Counter((t.net, t.layer_id, t.x1, t.y1, t.x2, t.y2, t.width) for t in items)

    def holes(items):
        return Counter((v.net, v.x, v.y, v.via_d, v.hole_d) for v in items)

    def pour_sig_spec(p: PourSpec):
        return (
            p.net,
            int(p.layer_id),
            p.name,
            int(p.order),
            int(p.fineness),
            bool(p.keep_island),
            json.dumps(
                [_pour_polygon_to_v4_path(p.polygon, force_rect=bool(p.force_rect))],
                separators=(",", ":"),
            ),
        )

    def pour_sig_rec(body: dict):
        pt = body.get("pourType") if isinstance(body.get("pourType"), dict) else {}
        return (
            str(body.get("netName") or ""),
            int(body.get("layerId") or 0),
            str(body.get("name") or ""),
            int(body.get("order") or 0),
            int(pt.get("fineness") or 3),
            bool(body.get("keepIsland", False)),
            json.dumps(body.get("path"), separators=(",", ":")),
        )

    def region_sig_spec(r: RegionSpec):
        return (
            int(r.layer_id),
            tuple(r.prohibit_types),
            r.name,
            bool(r.locked),
            json.dumps([_polygon_to_v4_path(r.polygon)], separators=(",", ":")),
        )

    def region_sig_rec(body: dict):
        return (
            int(body.get("layerId") or 0),
            tuple(body.get("prohibitType") or ()),
            str(body.get("name") or ""),
            bool(body.get("locked", False)),
            json.dumps(body.get("path"), separators=(",", ":")),
        )

    def cutout_sig_spec(c: CutoutSlotSpec):
        cpath = (
            filleted_polygon_to_v4_path(c.vertices)
            if (c.vertices and len(c.vertices) >= 3)
            else _polygon_to_v4_path(c.polygon)
        )
        return (
            c.name,
            bool(c.locked),
            json.dumps([cpath], separators=(",", ":")),
        )

    def cutout_sig_rec(body: dict):
        return (
            str(body.get("name") or ""),
            bool(body.get("locked", False)),
            json.dumps(body.get("path"), separators=(",", ":")),
        )

    def fill_sig_spec(f: FillSpec):
        fpath = (
            filleted_polygon_to_v4_path(f.vertices)
            if (f.vertices and len(f.vertices) >= 3)
            else _polygon_to_v4_path(f.polygon)
        )
        return (
            f.net,
            int(f.layer_id),
            f.name,
            str(f.fill_style or "SOLID").upper(),
            bool(f.locked),
            bool(f.is_bridging_copper),
            json.dumps([fpath], separators=(",", ":")),
        )

    def fill_sig_rec(body: dict):
        return (
            str(body.get("netName") or ""),
            int(body.get("layerId") or 0),
            str(body.get("name") or ""),
            str(body.get("fillStyle") or "SOLID").upper(),
            bool(body.get("locked", False)),
            bool(body.get("isBridgingCopper", False)),
            json.dumps(body.get("path"), separators=(",", ":")),
        )

    def silk_text_sig_spec(s: SilkTextSpec):
        return (
            int(s.layer_id),
            round(float(s.x), 3),
            round(float(s.y), 3),
            str(s.text),
            round(float(s.font_size), 2),
            round(float(s.angle) % 360.0, 2),
            bool(s.mirror),
            bool(s.bold),
            str(s.origin or "LEFT_BOTTOM"),
        )

    def silk_text_sig_rec(body: dict):
        return (
            int(body.get("layerId") or 0),
            round(float(body.get("x") or 0.0), 3),
            round(float(body.get("y") or 0.0), 3),
            str(body.get("text") or ""),
            round(float(body.get("fontSize") or 0.0), 2),
            round(float(body.get("angle") or 0.0) % 360.0, 2),
            bool(body.get("mirror", False)),
            bool(body.get("bold", 0)),
            str(body.get("origin") or "LEFT_BOTTOM"),
        )

    expected_outline_added = 1 if expected_new_outline_path is not None else 0
    if (
        len(added)
        != len(tracks)
        + len(vias)
        + len(added_pour_recs)
        + len(added_region_recs)
        + len(added_cutout_recs)
        + len(added_fill_recs)
        + len(added_silk_text_recs)
        + len(added_outline_recs)
        + len(added_layer_recs)
        + len(added_rule_recs)
        or added_layer_recs != expected_new_layer_recs
        or added_rule_recs != expected_new_rule_recs
        or len(added_outline_recs) != expected_outline_added
        or (
            expected_new_outline_path is not None
            and added_outline_recs[0][1].get("path") != expected_new_outline_path
        )
        or lines(tracks) != lines(patch.tracks)
        or holes(vias) != holes(patch.vias)
        or Counter(pour_sig_rec(b) for _, b in added_pour_recs)
        != Counter(pour_sig_spec(p) for p in patch.pours)
        or Counter(region_sig_rec(b) for _, b in added_region_recs)
        != Counter(region_sig_spec(r) for r in patch.regions)
        or Counter(cutout_sig_rec(b) for _, b in added_cutout_recs)
        != Counter(cutout_sig_spec(c) for c in patch.cutouts)
        or Counter(fill_sig_rec(b) for _, b in added_fill_recs)
        != Counter(fill_sig_spec(f) for f in patch.fills)
        or Counter(silk_text_sig_rec(b) for _, b in added_silk_text_recs)
        != Counter(silk_text_sig_spec(s) for s in patch.silk_texts)
    ):
        raise ValueError(
            "PCB geometry readback mismatch; check for duplicated lines, overlapping vias, or malformed pours/regions/cutouts"
        )

    # Extract clean native RULE readback when fab_rules was applied
    fab_rules_readback: dict[str, object] | None = None
    if patch.fab_rules:
        fab_rules_readback = {}
        r_safe = actual.get('["RULE","SAFE","copperThickness1oz"]')
        if r_safe and isinstance(r_safe[1], dict):
            ss = (r_safe[1].get("ruleContext") or {}).get("safeSpacing") or []
            if ss and isinstance(ss[0], dict) and isinstance(ss[0].get("content"), list) and len(ss[0]["content"]) > 1:
                fab_rules_readback["copper_clearance_mil"] = ss[0]["content"][1][0]
        r_trk = actual.get('["RULE","TRACK","copperThickness1oz"]')
        if r_trk and isinstance(r_trk[1], dict):
            tc = ((r_trk[1].get("ruleContext") or {}).get("track") or {}).get("content") or []
            if tc and isinstance(tc[0], dict) and "stroMin" in tc[0]:
                fab_rules_readback["min_track_mil"] = tc[0]["stroMin"]
        r_via = actual.get('["RULE","RADIUS","viaSize"]')
        if r_via and isinstance(r_via[1], dict):
            rc = r_via[1].get("ruleContext") or {}
            if isinstance(rc.get("minInner"), (int, float)):
                fab_rules_readback["min_drill_mil"] = round(float(rc["minInner"]) * 2.0, 4)
            if isinstance(rc.get("minRadius"), (int, float)) and isinstance(rc.get("minInner"), (int, float)):
                fab_rules_readback["min_annular_ring_mil"] = round(float(rc["minRadius"]) - float(rc["minInner"]), 4)
        r_oth = actual.get('["RULE","OTHER","otherClearance"]')
        if r_oth and isinstance(r_oth[1], dict):
            rc = r_oth[1].get("ruleContext") or {}
            if isinstance(rc.get("holeClearance"), (int, float)):
                fab_rules_readback["min_hole_gap_mil"] = rc["holeClearance"]
        r_sld = actual.get('["RULE","SOLDER","solderMaskExpansion"]')
        if r_sld and isinstance(r_sld[1], dict):
            rc = r_sld[1].get("ruleContext") or {}
            if "viaTopExpan" in rc:
                fab_rules_readback["via_top_expan_mil"] = rc["viaTopExpan"]
            if "viaBotExpan" in rc:
                fab_rules_readback["via_bot_expan_mil"] = rc["viaBotExpan"]
            if "viaTopExpan" in rc and "viaBotExpan" in rc:
                fab_rules_readback["via_tented"] = (
                    float(rc["viaTopExpan"]) <= -100.0 and float(rc["viaBotExpan"]) <= -100.0
                )
        if "diff_rules" in patch.fab_rules:
            def _extract_diff_rb(rule_body: dict, name: str | None = None) -> dict[str, object]:
                rc = rule_body.get("ruleContext") or {}
                sw_c = ((rc.get("stroWidth") or {}).get("content") or [{}])[0]
                sp_c = ((rc.get("spacing") or {}).get("content") or [{}])[0]
                rec_d: dict[str, object] = {}
                if name is not None:
                    rec_d["name"] = name
                rec_d.update(
                    {
                        "min_width_mil": sw_c.get("stroMin"),
                        "default_width_mil": sw_c.get("stroDef"),
                        "max_width_mil": sw_c.get("stroMax"),
                        "min_gap_mil": sp_c.get("spacMin"),
                        "default_gap_mil": sp_c.get("spacDef"),
                        "max_skew_mil": rc.get("differPairLenTolerMax"),
                    }
                )
                if "impedanceOhm" in rc:
                    rec_d["impedance_ohm"] = rc.get("impedanceOhm")
                if "targetNets" in rc:
                    rec_d["nets"] = rc.get("targetNets")
                if "targetPairs" in rc:
                    rec_d["pairs"] = rc.get("targetPairs")
                return rec_d

            if isinstance(patch.fab_rules["diff_rules"], dict):
                r_diff = actual.get('["RULE","DIFFER_ENTAIL","differentialPair"]')
                if r_diff and isinstance(r_diff[1], dict):
                    fab_rules_readback["diff_rules"] = _extract_diff_rb(r_diff[1])
            elif isinstance(patch.fab_rules["diff_rules"], list):
                rb_list: list[dict[str, object]] = []
                for dr in patch.fab_rules["diff_rules"]:
                    rname = str(dr["name"])
                    r_item = actual.get(named_diff_rule_key(rname))
                    if r_item and isinstance(r_item[1], dict):
                        rb_list.append(_extract_diff_rb(r_item[1], name=rname))
                fab_rules_readback["diff_rules"] = rb_list

    active_cu_after = sorted(active_copper_layers(after))
    layer_names_after = {
        str(lid): str((after.layers.get(lid) or {}).get("layerName") or "")
        for lid in active_cu_after
        if lid in after.layers
    }
    layer_roles_after = {
        str(lid): str((after.layers.get(lid) or {}).get("layerRole") or "")
        for lid in active_cu_after
        if lid in after.layers and (after.layers.get(lid) or {}).get("layerRole")
    }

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
        "added_pours": [
            {
                "id": rid,
                "net": str(b.get("netName") or ""),
                "layer_id": int(b.get("layerId") or 0),
                "name": str(b.get("name") or ""),
                "order": int(b.get("order") or 0),
                "fineness": int((b.get("pourType") or {}).get("fineness") or 3),
                "keep_island": bool(b.get("keepIsland", False)),
                "bbox_mil": list(points_bbox(parse_path_points(b.get("path")))),
            }
            for rid, b in added_pour_recs
        ],
        "removed_pours": list(patch.remove_pour_ids),
        "added_fills": [
            {
                "id": rid,
                "net": str(b.get("netName") or ""),
                "layer_id": int(b.get("layerId") or 0),
                "name": str(b.get("name") or ""),
                "fill_style": str(b.get("fillStyle") or "SOLID"),
                "bbox_mil": list(points_bbox(parse_path_points(b.get("path")))),
            }
            for rid, b in added_fill_recs
        ],
        "removed_fills": list(patch.remove_fill_ids),
        "added_silk_texts": [
            {
                "id": rid,
                "layer_id": int(b.get("layerId") or 0),
                "text": str(b.get("text") or ""),
                "pos_mil": [b.get("x"), b.get("y")],
                "font_size_mil": b.get("fontSize"),
                "bold": bool(b.get("bold", 0)),
            }
            for rid, b in added_silk_text_recs
        ],
        "removed_silk_texts": list(patch.remove_silk_text_ids),
        "hidden_designators": sorted(k for k, v in (patch.designator_visibility or {}).items() if not v),
        "shown_designators": sorted(k for k, v in (patch.designator_visibility or {}).items() if v),
        "added_regions": [
            {
                "id": rid,
                "layer_id": int(b.get("layerId") or 0),
                "prohibit_types": list(b.get("prohibitType") or ()),
                "name": str(b.get("name") or ""),
                "locked": bool(b.get("locked", False)),
                "bbox_mil": list(points_bbox(parse_path_points(b.get("path")))),
            }
            for rid, b in added_region_recs
        ],
        "removed_regions": list(patch.remove_region_ids),
        "added_cutouts": [
            {
                "id": rid,
                "name": str(b.get("name") or ""),
                "locked": bool(b.get("locked", False)),
                "bbox_mil": list(points_bbox(parse_path_points(b.get("path")))),
            }
            for rid, b in added_cutout_recs
        ],
        "cleared_existing_cutouts": bool(patch.clear_existing_cutouts),
        "cleared_cutout_ids": cleared_cutout_ids,
        "updated_silkscreens": updated_silkscreens,
        "outline_updated": outline_updated,
        "board_bbox_mil": [round(v, 3) for v in after.board_bbox],
        "removed_ids": (
            patch.remove_track_ids
            + patch.remove_via_ids
            + patch.remove_pour_ids
            + patch.remove_region_ids
            + patch.remove_fill_ids
            + patch.remove_silk_text_ids
        ),
        "placements": list(patch.placements),
        "colors": list(patch.net_attributes),
        "net_attrs_updated": {k: dict(v) for k, v in patch.net_attributes.items()},
        "unchanged_pad_count": pad_map(after).total(),
        "pcb_uuid": after.uuid,
        "active_copper_layers": active_cu_after,
        "stackup_updated": patch.stackup_copper_layers is not None,
        "layer_names": layer_names_after,
        "layer_roles": layer_roles_after,
        "fab_rules_updated": bool(patch.fab_rules),
        "fab_rules_readback": fab_rules_readback,
        "guarded_outer_pour": getattr(patch, "_guarded_outer_pour_summary", None),
        "units": {"coords": "mil", "angle": "ccw_deg"},
    }


def _offline_drc(path, fab_rules: dict | None = None):
    drc_args = ["--dir", str(path), "--json", "--routed"]
    if isinstance(fab_rules, dict):
        if "min_track_mil" in fab_rules:
            drc_args.extend(["--min-track", str(fab_rules["min_track_mil"])])
        if "copper_clearance_mil" in fab_rules:
            drc_args.extend(["--clearance", str(fab_rules["copper_clearance_mil"])])
    result = run_eprj3_script("drc", drc_args)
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
        drc = _offline_drc(stage, fab_rules=patch.fab_rules)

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
