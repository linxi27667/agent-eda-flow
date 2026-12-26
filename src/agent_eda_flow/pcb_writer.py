"""Pure-Python EasyEDA Pro V4 `.epcb2` & `.epro2` Offline Transaction Writer (`v0.4.0`).

Eliminates browser WebSocket timeouts (`ACTION_BUSY`, background tab freezes, and `via-bond` resets)
by directly reading and writing EasyEDA Pro V4 eventual-consistency records inside `.eprj3` folders
(`pcb/*.epcb2`) or `.epro2` zip archives:
  - Updates `COMPONENT` `(x, y, angle, layerId)` and synced `Designator` `ATTR` silkscreen positions;
  - Appends / replaces `LINE` (copper tracks), `VIA` (through vias), `REGION` (keepouts),
    `POUR` (positive copper pours), and `NET` declarations;
  - Preserves all embedded `SYMBOL`, `FOOTPRINT`, and `DEVICE` sub-documents 100% intact and
    maintains monotonically increasing `ticket` numbers compatible with `easyeda-eprj3` DRC & Desktop V4.
"""

from __future__ import annotations

import json
import logging
import math
import shutil
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_LOG = logging.getLogger(__name__)


def _rand_id() -> str:
    return "e" + uuid.uuid4().hex[:15]


def _fmt_record(rec_type: str, ticket: int, rec_id: str | None, body: dict[str, Any] | None) -> str:
    head: dict[str, Any] = {"type": rec_type, "ticket": ticket}
    if rec_id is not None:
        head["id"] = rec_id
    head_s = json.dumps(head, ensure_ascii=False, separators=(",", ":"))
    if body is None:
        return f"{head_s}|||"
    body_s = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    return f"{head_s}||{body_s}|"


@dataclass
class PlacementUpdate:
    x: float
    y: float
    angle: float = 0.0
    layer_id: int = 1
    silk_x: float | None = None
    silk_y: float | None = None
    silk_angle: float = 0.0
    silk_mirror: bool | None = None
    silk_visible: bool | None = None
    silk_font_size: float | None = None


@dataclass
class TrackSpec:
    net: str
    layer_id: int
    x1: float
    y1: float
    x2: float
    y2: float
    width: float
    locked: bool = False


@dataclass
class ViaSpec:
    net: str
    x: float
    y: float
    via_d: float = 24.2
    hole_d: float = 12.1
    locked: bool = False


@dataclass
class RegionSpec:
    layer_id: int
    polygon: list[tuple[float, float]]
    prohibit_types: list[str]
    name: str = ""
    locked: bool = True


@dataclass
class CutoutSlotSpec:
    polygon: list[tuple[float, float]]
    name: str = ""
    locked: bool = True
    vertices: list[tuple[float, float, float]] | None = None


@dataclass
class PourSpec:
    net: str
    layer_id: int
    polygon: list[tuple[float, float]]
    name: str
    order: int = 0
    fineness: int = 3
    keep_island: bool = False
    force_rect: bool = False


@dataclass
class PcbPatch:
    placements: dict[str, PlacementUpdate] = field(default_factory=dict)  # keyed by designator (e.g. "U1")
    clear_existing_tracks: bool = False
    clear_existing_vias: bool = False
    clear_locked_tracks: bool = False
    clear_locked_vias: bool = False
    clear_existing_regions: bool = False
    clear_all_regions: bool = False
    clear_existing_cutouts: bool = False
    clear_existing_pours: bool = False
    clear_cleanup_regions: bool = True
    remove_track_ids: list[str] = field(default_factory=list)
    remove_via_ids: list[str] = field(default_factory=list)
    remove_region_ids: list[str] = field(default_factory=list)
    remove_pour_ids: list[str] = field(default_factory=list)
    tracks: list[TrackSpec] = field(default_factory=list)
    vias: list[ViaSpec] = field(default_factory=list)
    regions: list[RegionSpec] = field(default_factory=list)
    cutouts: list[CutoutSlotSpec] = field(default_factory=list)
    pours: list[PourSpec] = field(default_factory=list)
    board_size_mil: tuple[float, float] | None = None
    board_corner_radius_mil: float = 0.0
    board_outline_polygon: list[tuple[float, float]] | list[tuple[float, float, float]] | None = None
    board_outline_vertices: list[tuple[float, float, float]] | None = None
    component_metadata_parents: dict[str, str] = field(default_factory=dict)
    fab_rules: dict[str, float] | None = None


def _polygon_to_v4_path(pts: list[tuple[float, float]]) -> list[Any]:
    if not pts:
        return []
    closed = list(pts)
    if closed[0] != closed[-1]:
        closed.append(closed[0])
    out: list[Any] = [round(closed[0][0], 3), round(closed[0][1], 3), "L"]
    for px, py in closed[1:]:
        out.extend([round(px, 3), round(py, 3)])
    return out


def _sanitize_pour_polygon(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Remove consecutive duplicate/micro-step (< 0.5 mil) and collinear vertices so EasyEDA Pro V4 accepts arbitrary N-vertex split polygons cleanly."""
    if not pts:
        return []
    raw = list(pts[:-1]) if (len(pts) >= 2 and pts[0] == pts[-1]) else list(pts)
    dedup: list[tuple[float, float]] = []
    for px, py in raw:
        rp = (round(float(px), 3), round(float(py), 3))
        if not dedup or abs(rp[0] - dedup[-1][0]) + abs(rp[1] - dedup[-1][1]) >= 0.5:
            dedup.append(rp)
    if len(dedup) >= 2 and abs(dedup[0][0] - dedup[-1][0]) + abs(dedup[0][1] - dedup[-1][1]) < 0.5:
        dedup.pop()
    if len(dedup) < 3:
        return dedup
    # Drop collinear interior points to keep V4 POUR paths crisp
    cleaned: list[tuple[float, float]] = []
    n = len(dedup)
    for i in range(n):
        ax, ay = dedup[(i - 1) % n]
        bx, by = dedup[i]
        cx, cy = dedup[(i + 1) % n]
        cross = abs((bx - ax) * (cy - by) - (by - ay) * (cx - bx))
        if cross > 1e-2:
            cleaned.append((bx, by))
    return cleaned if len(cleaned) >= 3 else dedup


def _pour_polygon_to_v4_path(pts: list[tuple[float, float]], *, force_rect: bool = False) -> list[Any]:
    """Serialize `POUR` outline for EasyEDA Pro V4:
      - Preserves arbitrary custom N-vertex polygons (L-shapes, chamfered split power/AGND islands) verbatim after vertex sanitization;
      - Uses a clean 4-corner bounding rectangle only when `force_rect=True` (for full-board background pours clipped natively to rounded `BOARD_OUTLINE`).
    """
    clean = _sanitize_pour_polygon(pts)
    if not clean:
        return []
    if force_rect and len(clean) > 4:
        xs = [p[0] for p in clean]
        ys = [p[1] for p in clean]
        x1, y1, x2, y2 = min(xs), min(ys), max(xs), max(ys)
        return _polygon_to_v4_path([(x1, y1), (x2, y1), (x2, y2), (x1, y2)])
    return _polygon_to_v4_path(clean)


def apply_patch_to_container_text(text: str, patch: PcbPatch, target_pcb_uuid: str | None = None) -> str:
    """Apply `PcbPatch` to a V4 `.epcb2` or `.epru` container text while keeping all other docs untouched."""
    raw_lines = text.splitlines()

    # Split container into document blocks starting at each DOCHEAD
    doc_blocks: list[dict[str, Any]] = []
    cur_block: dict[str, Any] | None = None

    for ln in raw_lines:
        if "||" in ln:
            h_str, rest = ln.split("||", 1)
            b_str = rest[:-1] if rest.endswith("|") else rest
            try:
                head = json.loads(h_str)
            except json.JSONDecodeError:
                head = {}
            if head.get("type") == "DOCHEAD":
                body = json.loads(b_str) if b_str.strip() else {}
                cur_block = {
                    "doc_type": str(body.get("docType") or ""),
                    "uuid": str(body.get("uuid") or ""),
                    "lines": [ln],
                }
                doc_blocks.append(cur_block)
                continue
        if cur_block is None:
            cur_block = {"doc_type": "_PREAMBLE", "uuid": "", "lines": [ln]}
            doc_blocks.append(cur_block)
        else:
            cur_block["lines"].append(ln)

    # Locate the active PCB block to patch
    pcb_blocks = [b for b in doc_blocks if b["doc_type"] == "PCB"]
    if not pcb_blocks:
        raise ValueError("No PCB document section found in V4 container")

    chosen = None
    if target_pcb_uuid:
        chosen = next((b for b in pcb_blocks if b["uuid"] == target_pcb_uuid), None)
    if chosen is None:
        chosen = max(pcb_blocks, key=lambda b: len(b["lines"]))

    # First pass on chosen PCB block: resolve final active state per record ID (respecting tombstones & ticket order)
    dochead_line = chosen["lines"][0]
    ordered_ids: list[str] = []
    rec_by_id: dict[str, tuple[int, str, str | None, dict[str, Any] | None]] = {}

    for idx, ln in enumerate(chosen["lines"][1:], start=1):
        if "||" not in ln:
            continue
        h_str, rest = ln.split("||", 1)
        b_str = rest[:-1] if rest.endswith("|") else rest
        try:
            head = json.loads(h_str)
        except json.JSONDecodeError:
            continue
        rtype = str(head.get("type") or "")
        raw_id = head.get("id")
        key = str(raw_id) if raw_id is not None else f"__NOID_{rtype}_{idx}"
        ticket = int(head.get("ticket") or 0)

        prev = rec_by_id.get(key)
        if prev is not None and prev[0] > ticket:
            continue
        if not b_str.strip():
            if rtype == "NET" and raw_id == '["NET",""]':
                if key not in ordered_ids:
                    ordered_ids.append(key)
                rec_by_id[key] = (ticket, rtype, str(raw_id), None)
                continue
            rec_by_id.pop(key, None)
            continue
        try:
            body = json.loads(b_str)
        except json.JSONDecodeError:
            continue
        if key not in ordered_ids:
            ordered_ids.append(key)
        rec_by_id[key] = (ticket, rtype, str(raw_id) if raw_id is not None else None, body)

    # Map designator -> (comp_key, des_attr_key)
    comp_to_des: dict[str, str] = {}
    des_to_attr_key: dict[str, str] = {}
    existing_nets: set[str] = set()

    for key in ordered_ids:
        item = rec_by_id.get(key)
        if not item:
            continue
        _t, rtype, raw_id, body = item
        if rtype == "ATTR" and body and body.get("key") == "Designator":
            pid = str(body.get("parentId") or "")
            des = str(body.get("value") or "").strip()
            if pid and des:
                comp_to_des[pid] = des
                des_to_attr_key[des] = key
        elif rtype == "NET" and raw_id:
            try:
                arr = json.loads(raw_id)
                if isinstance(arr, list) and len(arr) >= 2:
                    existing_nets.add(str(arr[1]))
            except json.JSONDecodeError:
                pass

    des_to_comp_key = {des: cid for cid, des in comp_to_des.items()}

    if patch.component_metadata_parents:
        metadata_keys = {"Supplier Part", "Manufacturer Part", "Value"}
        attrs = {
            (str(body.get("parentId")), body.get("key")): body
            for _ticket, kind, _id, body in rec_by_id.values()
            if kind == "ATTR" and body is not None and body.get("key") in metadata_keys
        }
        for key in ordered_ids:
            item = rec_by_id.get(key)
            if not item:
                continue
            _ticket, kind, _id, body = item
            if kind != "ATTR" or body is None or body.get("key") not in metadata_keys:
                continue
            if parent := patch.component_metadata_parents.get(str(body.get("parentId"))):
                existing = attrs.get((parent, body["key"]))
                if existing is not None and existing.get("value") not in (None, "", body.get("value")):
                    raise ValueError(f"Native synchronization changed {body['key']} for {comp_to_des.get(parent, parent)}")
                if existing is None:
                    body["parentId"] = parent
                    attrs[parent, body["key"]] = body
                else:
                    existing["value"] = body.get("value")
                    rec_by_id.pop(key)

    # Optional custom polygon outline (`board_outline_vertices` / `board_outline_polygon`),
    # board resize (`board_size_mil`), and/or rounded corner radius (`board_corner_radius_mil`)
    has_outline_verts = bool(patch.board_outline_vertices and len(patch.board_outline_vertices) >= 3)
    has_outline_poly = bool(patch.board_outline_polygon and len(patch.board_outline_polygon) >= 3)
    if has_outline_verts or has_outline_poly or patch.board_size_mil is not None or patch.board_corner_radius_mil > 0.0:
        from .eprj3_parser import filleted_polygon_to_v4_path, parse_path_points, points_bbox

        cr = round(max(0.0, float(patch.board_corner_radius_mil)), 3)

        def _axis_aligned_rect_bbox(pts: list[Any]) -> tuple[float, float, float, float] | None:
            ring = list(pts[:-1]) if (len(pts) >= 2 and (pts[0][0], pts[0][1]) == (pts[-1][0], pts[-1][1])) else list(pts)
            if len(ring) != 4:
                return None
            if any(len(p) >= 3 and float(p[2]) > 1e-3 for p in ring):
                return None
            xs = sorted({round(float(p[0]), 2) for p in ring})
            ys = sorted({round(float(p[1]), 2) for p in ring})
            if len(xs) != 2 or len(ys) != 2:
                return None
            corners = {(xs[0], ys[0]), (xs[1], ys[0]), (xs[1], ys[1]), (xs[0], ys[1])}
            if {(round(float(p[0]), 2), round(float(p[1]), 2)) for p in ring} != corners:
                return None
            return (xs[0], ys[0], xs[1], ys[1])

        raw_custom_verts: list[Any] | None = (
            list(patch.board_outline_vertices)
            if has_outline_verts
            else (list(patch.board_outline_polygon) if has_outline_poly else None)
        )
        has_per_vertex_fillet = bool(
            raw_custom_verts and any(len(v) >= 3 and float(v[2]) > 1e-3 for v in raw_custom_verts)
        )
        rect_outline_bb = _axis_aligned_rect_bbox(raw_custom_verts) if raw_custom_verts else None
        custom_poly_path: list[Any] | None = None
        if raw_custom_verts is not None:
            if has_per_vertex_fillet or (cr > 0.0 and rect_outline_bb is None):
                custom_poly_path = filleted_polygon_to_v4_path(raw_custom_verts, default_radius_mil=cr)
            elif not (cr > 0.0 and rect_outline_bb is not None):
                custom_poly_path = _polygon_to_v4_path([(float(v[0]), float(v[1])) for v in raw_custom_verts])

        def _make_outline_path(rx0_i: float, ry0_i: float, bw_i: float, bh_i: float, cr_i: float) -> list[Any]:
            if custom_poly_path is not None:
                return custom_poly_path
            if cr_i > 0.0:
                x0_i, y0_i = round(rx0_i, 3), round(ry0_i - bh_i, 3)
                x1_i, y1_i = round(rx0_i + bw_i, 3), round(ry0_i, 3)
                r_i = round(min(cr_i, bw_i * 0.45, bh_i * 0.45), 3)
                return [
                    round(x0_i + r_i, 3), y0_i, "L", round(x1_i - r_i, 3), y0_i,
                    "ARC", 90, x1_i, round(y0_i + r_i, 3), "L", x1_i, round(y1_i - r_i, 3),
                    "ARC", 90, round(x1_i - r_i, 3), y1_i, "L", round(x0_i + r_i, 3), y1_i,
                    "ARC", 90, x0_i, round(y1_i - r_i, 3), "L", x0_i, round(y0_i + r_i, 3),
                    "ARC", 90, round(x0_i + r_i, 3), y0_i,
                ]
            return ["R", round(rx0_i, 3), round(ry0_i, 3), round(bw_i, 3), round(bh_i, 3), 0, 0]

        updated_outline = False
        for key in ordered_ids:
            item = rec_by_id.get(key)
            if (
                item
                and item[1] == "POLY"
                and item[3]
                and str(item[3].get("polyType") or "").upper() != "BOARD_CUTOUT"
                and (int(item[3].get("layerId") or 0) == 11 or item[3].get("polyType") == "BOARD_OUTLINE")
            ):
                new_b = dict(item[3])
                new_b["layerId"] = 11
                new_b["polyType"] = "BOARD_OUTLINE"
                if custom_poly_path is not None:
                    new_b["path"] = custom_poly_path
                else:
                    if rect_outline_bb is not None and cr > 0.0:
                        ox1, oy1, ox2, oy2 = rect_outline_bb
                        rx0, ry0, bw, bh = ox1, oy2, ox2 - ox1, oy2 - oy1
                    elif patch.board_size_mil is not None:
                        bw, bh = patch.board_size_mil
                        rx0, ry0 = 0.0, round(bh, 3)
                    else:
                        old_p = new_b.get("path")
                        if isinstance(old_p, list) and len(old_p) >= 5 and old_p[0] == "R":
                            rx0, ry0, bw, bh = float(old_p[1]), float(old_p[2]), float(old_p[3]), float(old_p[4])
                        else:
                            old_pts = parse_path_points(old_p)
                            if not old_pts:
                                break
                            ox1, oy1, ox2, oy2 = points_bbox(old_pts)
                            rx0, ry0, bw, bh = ox1, oy2, ox2 - ox1, oy2 - oy1
                    new_b["path"] = _make_outline_path(rx0, ry0, bw, bh, cr)
                rec_by_id[key] = (item[0], item[1], item[2], new_b)
                updated_outline = True
                break
        if not updated_outline and (custom_poly_path is not None or patch.board_size_mil is not None or rect_outline_bb is not None):
            if custom_poly_path is not None:
                rect_path = custom_poly_path
            elif rect_outline_bb is not None:
                ox1, oy1, ox2, oy2 = rect_outline_bb
                rect_path = _make_outline_path(ox1, oy2, ox2 - ox1, oy2 - oy1, cr)
            else:
                assert patch.board_size_mil is not None
                bw, bh = patch.board_size_mil
                rect_path = _make_outline_path(0.0, round(bh, 3), bw, bh, cr)
            nid = _rand_id()
            ordered_ids.append(nid)
            rec_by_id[nid] = (
                0,
                "POLY",
                nid,
                {
                    "partitionId": "",
                    "groupId": 0,
                    "netName": "",
                    "layerId": 11,
                    "width": 10,
                    "path": rect_path,
                    "locked": False,
                    "zIndex": -1,
                    "polyType": "BOARD_OUTLINE",
                },
            )

    # Apply component placement & silkscreen updates
    for des, pupd in patch.placements.items():
        ckey = des_to_comp_key.get(des)
        if ckey and ckey in rec_by_id:
            t0, rt0, rid0, cbody = rec_by_id[ckey]
            nb = dict(cbody)
            nb["x"] = round(pupd.x, 3)
            nb["y"] = round(pupd.y, 3)
            nb["angle"] = round(pupd.angle % 360.0, 2)
            nb["layerId"] = int(pupd.layer_id)
            rec_by_id[ckey] = (t0, rt0, rid0, nb)

        akey = des_to_attr_key.get(des)
        if akey and akey in rec_by_id:
            t1, rt1, rid1, abody = rec_by_id[akey]
            nab = dict(abody)
            nab["x"] = round(pupd.silk_x if pupd.silk_x is not None else pupd.x, 3)
            nab["y"] = round(pupd.silk_y if pupd.silk_y is not None else pupd.y + 35.0, 3)
            nab["angle"] = round(pupd.silk_angle % 360.0, 2)
            nab["layerId"] = 4 if int(pupd.layer_id) == 2 else 3
            nab["mirror"] = bool(pupd.silk_mirror) if pupd.silk_mirror is not None else (int(pupd.layer_id) == 2)
            nab["origin"] = "CENTER_MIDDLE"
            if pupd.silk_visible is not None:
                nab["valueVisible"] = bool(pupd.silk_visible)
                if "showValue" in nab:
                    nab["showValue"] = bool(pupd.silk_visible)
            if pupd.silk_font_size is not None and pupd.silk_font_size > 0.0:
                fs = round(float(pupd.silk_font_size), 1)
                nab["fontSize"] = fs
                nab["strokeWidth"] = round(max(4.0, min(8.0, fs * 0.14)), 1)
            rec_by_id[akey] = (t1, rt1, rid1, nab)

    # Clear existing unlocked copper/regions/pours (plus idempotent auto-generated EMC keepouts/slots) when requested
    auto_region_prefixes = (
        "XTAL_AN2867_",
        "BUCK_SLVA477_",
        "ETH_RJ45_ISO_",
        "KEEP_HV_",
        "HV_BARRIER_",
        "HV_RELAY_BARRIER_",
        "M3_BODY_KEEPOUT_",
        "M3_ANTIBURR_",
        "CLEAN_ISLAND_",
        "PRUNED_NO_POUR_",
    )
    pour_cleanup_region_prefixes = (
        "CLEAN_ISLAND_",
        "PRUNED_NO_POUR_",
    )
    rm_tracks = set(patch.remove_track_ids or ())
    rm_vias = set(patch.remove_via_ids or ())
    rm_regions = set(patch.remove_region_ids or ())
    rm_pours = set(patch.remove_pour_ids or ())
    filtered_ids: list[str] = []
    for key in ordered_ids:
        item = rec_by_id.get(key)
        if not item:
            continue
        _t, rtype, _rid, body = item
        is_locked = bool(body.get("locked", False)) if body else False
        rec_name = str(body.get("name") or "") if body else ""
        if rtype == "LINE" and (key in rm_tracks or (_rid in rm_tracks)):
            rec_by_id.pop(key, None)
            continue
        if rtype == "VIA" and (key in rm_vias or (_rid in rm_vias)):
            rec_by_id.pop(key, None)
            continue
        if rtype == "REGION" and (key in rm_regions or (_rid in rm_regions) or rec_name in rm_regions):
            rec_by_id.pop(key, None)
            continue
        if rtype == "POUR" and (key in rm_pours or (_rid in rm_pours) or rec_name in rm_pours):
            rec_by_id.pop(key, None)
            continue
        if rtype == "POURED" and rm_pours:
            if any(pid in str(_rid) for pid in rm_pours):
                rec_by_id.pop(key, None)
                continue
        if patch.clear_existing_tracks and rtype == "LINE" and (patch.clear_locked_tracks or not is_locked):
            rec_by_id.pop(key, None)
            continue
        if patch.clear_existing_vias and rtype == "VIA" and (patch.clear_locked_vias or not is_locked):
            rec_by_id.pop(key, None)
            continue
        is_owned_region = rec_name.startswith(auto_region_prefixes) or bool(body.get("agentEdaOwned")) if body else False
        if (patch.clear_all_regions or (patch.clear_existing_regions and is_owned_region)) and rtype == "REGION":
            rec_by_id.pop(key, None)
            continue
        if patch.clear_existing_cutouts and body is not None:
            lid_c = int(body.get("layerId") or 0)
            ptype_c = str(body.get("polyType") or "").upper()
            rtype_c = str(body.get("regionType") or "").upper()
            is_cutout_rec = (
                (rtype == "FILL" and lid_c in {12, 47})
                or (rtype == "POLY" and (ptype_c in {"BOARD_CUTOUT", "SLOT", "SLOTREGION", "SLOT_REGION"} or lid_c in {12, 47}))
                or (rtype in {"SLOT", "SLOTREGION", "SLOT_REGION"})
                or (rtype == "REGION" and (lid_c in {12, 47} or rtype_c in {"SLOT", "SLOTREGION", "SLOT_REGION", "BOARD_CUTOUT", "CUTOUT"}))
            )
            if is_cutout_rec:
                rec_by_id.pop(key, None)
                continue
        if patch.clear_existing_pours and rtype in {"POUR", "POURED"} and not is_locked:
            rec_by_id.pop(key, None)
            continue
        if (
            patch.clear_existing_pours
            and patch.clear_cleanup_regions
            and rtype == "REGION"
            and rec_name.startswith(pour_cleanup_region_prefixes)
        ):
            rec_by_id.pop(key, None)
            continue
        filtered_ids.append(key)

    # Ensure NET declarations exist for any newly added tracks/vias/pours
    needed_nets = (
        {tr.net for tr in patch.tracks if tr.net}
        | {v.net for v in patch.vias if v.net}
        | {pr.net for pr in patch.pours if pr.net}
    ) - existing_nets

    net_insert_idx = 0
    for idx, k in enumerate(filtered_ids):
        if rec_by_id[k][1] in {"NET", "LAYER", "PREFERENCE", "META"}:
            net_insert_idx = idx + 1

    for net_name in sorted(needed_nets):
        net_id = json.dumps(["NET", net_name], ensure_ascii=False, separators=(",", ":"))
        rec_by_id[net_id] = (
            0,
            "NET",
            net_id,
            {
                "netType": None,
                "specialColor": None,
                "retLine": True,
                "differentialName": None,
                "isPositiveNet": False,
                "equalLengthGroupName": None,
            },
        )
        filtered_ids.insert(net_insert_idx, net_id)
        net_insert_idx += 1

    # Append new REGION, TRACK (`LINE`), VIA, and POUR records
    for reg in patch.regions:
        rid = _rand_id()
        rbody: dict[str, Any] = {
            "partitionId": "",
            "groupId": 0,
            "layerId": int(reg.layer_id),
            "width": 1,
            "prohibitType": list(reg.prohibit_types),
            "path": [_polygon_to_v4_path(reg.polygon)],
            "locked": bool(reg.locked),
            "zIndex": -1,
            "regionType": "PROHIBIT",
        }
        if reg.name:
            rbody["name"] = reg.name
        rec_by_id[rid] = (0, "REGION", rid, rbody)
        filtered_ids.append(rid)

    if patch.cutouts:
        from .eprj3_parser import filleted_polygon_to_v4_path as _filleted_cut_path

        for cut in patch.cutouts:
            cid_s = _rand_id()
            if cut.vertices and len(cut.vertices) >= 3:
                cut_path = _filleted_cut_path(cut.vertices)
            else:
                cut_path = _polygon_to_v4_path(cut.polygon)
            if not cut_path:
                continue
            fbody: dict[str, Any] = {
                "partitionId": "",
                "groupId": 0,
                "netName": "",
                "layerId": 12,
                "width": 0.2,
                "path": [cut_path],
                "fillStyle": "SOLID",
                "locked": bool(cut.locked),
                "zIndex": -1,
                "agentEdaOwned": True,
            }
            if cut.name:
                fbody["name"] = cut.name
            rec_by_id[cid_s] = (0, "FILL", cid_s, fbody)
            filtered_ids.append(cid_s)

    def _via_cell(vx: float, vy: float) -> tuple[int, int]:
        return (int(math.floor(vx)), int(math.floor(vy)))

    def _canon_track_key(
        net: str, layer_id: int, x1: float, y1: float, x2: float, y2: float, width: float
    ) -> tuple[str, int, float, float, float, float, float]:
        p1 = (round(float(x1), 2), round(float(y1), 2))
        p2 = (round(float(x2), 2), round(float(y2), 2))
        if p2 < p1:
            p1, p2 = p2, p1
        return (str(net or ""), int(layer_id), p1[0], p1[1], p2[0], p2[1], round(float(width), 2))

    # Index surviving vias & tracks (e.g. preserved locked BGA vias/tracks when
    # `clear_existing_vias=True, clear_locked_vias=False`) so re-emitting cloned
    # lists never creates 0.000 mil duplicate-via / duplicate-track shorts (`PP15`).
    via_grid: dict[tuple[int, int], list[tuple[float, float, float, str, bool]]] = {}
    seen_tracks: dict[tuple[str, int, float, float, float, float, float], bool] = {}

    def _register_via(vx: float, vy: float, hole_d: float, net: str, locked: bool) -> None:
        via_grid.setdefault(_via_cell(vx, vy), []).append((vx, vy, hole_d, net, locked))

    def _find_overlapping_via(
        vx: float, vy: float, hole_d: float, net: str, *, pos_tol: float = 0.25, drill_tol: float = 0.25
    ) -> tuple[float, float, float, str, bool] | None:
        cx, cy = _via_cell(vx, vy)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for ex, ey, eh, enet, elocked in via_grid.get((cx + dx, cy + dy), ()):
                    if enet != net:
                        continue
                    dist = math.hypot(vx - ex, vy - ey)
                    if dist <= pos_tol or (dist <= 0.05 and abs(hole_d - eh) <= drill_tol):
                        return (ex, ey, eh, enet, elocked)
        return None

    for key_surv in filtered_ids:
        _ts, rtype_s, _rids, body_s = rec_by_id[key_surv]
        if not body_s:
            continue
        is_locked_s = bool(body_s.get("locked", False))
        if rtype_s == "VIA":
            try:
                _register_via(
                    float(body_s.get("centerX") or 0.0),
                    float(body_s.get("centerY") or 0.0),
                    float(body_s.get("holeDiameter") or 0.0),
                    str(body_s.get("netName") or ""),
                    is_locked_s,
                )
            except (TypeError, ValueError):
                pass
        elif rtype_s == "LINE":
            try:
                tk_s = _canon_track_key(
                    str(body_s.get("netName") or ""),
                    int(body_s.get("layerId") or 0),
                    float(body_s.get("startX") or 0.0),
                    float(body_s.get("startY") or 0.0),
                    float(body_s.get("endX") or 0.0),
                    float(body_s.get("endY") or 0.0),
                    float(body_s.get("width") or 0.0),
                )
                seen_tracks[tk_s] = is_locked_s
            except (TypeError, ValueError):
                pass

    skipped_dup_tracks = 0
    skipped_dup_locked_tracks = 0
    for tr in patch.tracks:
        tk = _canon_track_key(tr.net, tr.layer_id, tr.x1, tr.y1, tr.x2, tr.y2, tr.width)
        if tk in seen_tracks:
            skipped_dup_tracks += 1
            if seen_tracks[tk]:
                skipped_dup_locked_tracks += 1
            continue
        seen_tracks[tk] = bool(tr.locked)
        tid = _rand_id()
        rec_by_id[tid] = (
            0,
            "LINE",
            tid,
            {
                "partitionId": "",
                "groupId": 0,
                "netName": tr.net,
                "layerId": int(tr.layer_id),
                "startX": round(tr.x1, 3),
                "startY": round(tr.y1, 3),
                "endX": round(tr.x2, 3),
                "endY": round(tr.y2, 3),
                "width": round(tr.width, 3),
                "locked": bool(tr.locked),
                "zIndex": -1,
            },
        )
        filtered_ids.append(tid)

    skipped_dup_vias = 0
    skipped_dup_locked_vias = 0
    for v in patch.vias:
        vx_r, vy_r, vh_r = round(float(v.x), 3), round(float(v.y), 3), round(float(v.hole_d), 3)
        vnet = str(v.net or "")
        dup_hit = _find_overlapping_via(vx_r, vy_r, vh_r, vnet)
        if dup_hit is not None:
            skipped_dup_vias += 1
            if dup_hit[4]:
                skipped_dup_locked_vias += 1
            continue
        _register_via(vx_r, vy_r, vh_r, vnet, bool(v.locked))
        vid = _rand_id()
        rec_by_id[vid] = (
            0,
            "VIA",
            vid,
            {
                "partitionId": "",
                "groupId": 0,
                "netName": v.net,
                "ruleName": "viaSize",
                "centerX": vx_r,
                "centerY": vy_r,
                "holeDiameter": vh_r,
                "viaDiameter": round(v.via_d, 3),
                "viaType": "NORMAL",
                "topSolderExpansion": None,
                "bottomSolderExpansion": None,
                "unusedInnerLayers": [],
                "locked": bool(v.locked),
                "zIndex": -1,
            },
        )
        filtered_ids.append(vid)

    if skipped_dup_vias or skipped_dup_tracks:
        _LOG.warning(
            "pcb_writer deduplicated %d via(s) (%d overlapping preserved locked) and %d track(s) (%d matching preserved locked)",
            skipped_dup_vias,
            skipped_dup_locked_vias,
            skipped_dup_tracks,
            skipped_dup_locked_tracks,
        )

    for pr in patch.pours:
        pid = _rand_id()
        rec_by_id[pid] = (
            0,
            "POUR",
            pid,
            {
                "partitionId": "",
                "groupId": 0,
                "netName": pr.net,
                "layerId": int(pr.layer_id),
                "width": 0.2,
                "name": pr.name,
                "order": int(pr.order),
                "path": [_pour_polygon_to_v4_path(pr.polygon, force_rect=bool(getattr(pr, "force_rect", False)))],
                "pourType": {"pourType": "SOLID", "fineness": int(getattr(pr, "fineness", 3))},
                "keepIsland": bool(getattr(pr, "keep_island", False)),
                "locked": False,
                "zIndex": -1,
            },
        )
        filtered_ids.append(pid)

    # Auto-activate any inner copper LAYER records (15..46) referenced by newly written tracks or pours
    used_inner_lids = {
        int(x.layer_id)
        for x in (*patch.tracks, *patch.pours)
        if 15 <= int(x.layer_id) <= 46
    }
    if used_inner_lids:
        for k_lay in filtered_ids:
            _rt_l, rtype_l, _rid_l, body_l = rec_by_id[k_lay]
            if rtype_l == "LAYER" and isinstance(body_l, dict):
                lid_l = int(body_l.get("layerId") or 0)
                if lid_l in used_inner_lids and not body_l.get("use", False):
                    body_l["use"] = True
                    body_l["show"] = True

    # For multi-layer solid inner planes (L15..L46) or explicit `fab_rules` (`v3.17.2`), sync EasyEDA Pro V4's
    # native `RULE` table (copper clearance, min track width, min via outer/drill radius, hole-to-hole clearance,
    # and solid direct via thermal relief) so native `pcb-drc` validates against true stackup fabrication rules!
    has_inner_pours = any(15 <= int(pr.layer_id) <= 46 for pr in patch.pours)
    has_6plus_copper = len(used_inner_lids) >= 3 or any(lid >= 17 for lid in used_inner_lids)
    fr_sync = dict(patch.fab_rules or {})
    if has_6plus_copper and not fr_sync:
        fr_sync = {
            "copper_clearance_mil": 4.5,
            "min_track_mil": 4.5,
            "min_drill_mil": 8.0,
            "min_annular_ring_mil": 3.0,
            "min_hole_gap_mil": 8.0,
        }
    if has_inner_pours or fr_sync:
        clr_lim = max(3.5, round(float(fr_sync["copper_clearance_mil"]) - 0.2, 3)) if "copper_clearance_mil" in fr_sync else None
        trk_lim = max(3.5, round(float(fr_sync["min_track_mil"]) - 0.2, 3)) if "min_track_mil" in fr_sync else None
        drill_lim = float(fr_sync["min_drill_mil"]) if "min_drill_mil" in fr_sync else None
        ring_lim = float(fr_sync.get("min_annular_ring_mil", 3.0)) if drill_lim is not None else None
        hole_gap_lim = float(fr_sync["min_hole_gap_mil"]) if "min_hole_gap_mil" in fr_sync else None

        for k_rule in filtered_ids:
            _rt_old, rtype_r, _rid_r, body_r = rec_by_id[k_rule]
            if rtype_r != "RULE" or not isinstance(body_r, dict):
                continue
            rctx = body_r.get("ruleContext")
            if not isinstance(rctx, dict):
                continue
            if k_rule == '["RULE","SAFE","copperThickness1oz"]':
                for ss in rctx.get("safeSpacing") or []:
                    mat = ss.get("content") if isinstance(ss, dict) else None
                    if not isinstance(mat, list):
                        continue
                    if clr_lim is not None:
                        for row_i in range(len(mat)):
                            if not isinstance(mat[row_i], list):
                                continue
                            for col_i in range(len(mat[row_i])):
                                val = mat[row_i][col_i]
                                # Cap copper-to-copper cells (<= 10.5 mil) while keeping >= 11.8 mil board-outline/slot cells intact
                                if isinstance(val, (int, float)) and val <= 10.5:
                                    mat[row_i][col_i] = min(float(val), clr_lim)
                    elif has_inner_pours and len(mat) > 7 and isinstance(mat[7], list):
                        mat[7] = [min(float(v), 6.0) if isinstance(v, (int, float)) else v for v in mat[7]]
                        for row_i in range(8, len(mat)):
                            if isinstance(mat[row_i], list) and len(mat[row_i]) > 7 and isinstance(mat[row_i][7], (int, float)):
                                mat[row_i][7] = min(float(mat[row_i][7]), 6.0)
            elif k_rule == '["RULE","TRACK","copperThickness1oz"]' and trk_lim is not None:
                trk_obj = rctx.get("track")
                if isinstance(trk_obj, dict) and isinstance(trk_obj.get("content"), list):
                    for item in trk_obj["content"]:
                        if isinstance(item, dict) and "stroMin" in item:
                            item["stroMin"] = min(float(item["stroMin"]), trk_lim)
            elif k_rule == '["RULE","RADIUS","viaSize"]' and drill_lim is not None and ring_lim is not None:
                min_inner_r = round(max(2.0, (drill_lim - 0.4) * 0.5), 3)
                min_outer_r = round(max(min_inner_r + 1.5, (drill_lim + 2.0 * ring_lim - 0.6) * 0.5), 3)
                if isinstance(rctx.get("minRadius"), (int, float)):
                    rctx["minRadius"] = min(float(rctx["minRadius"]), min_outer_r)
                if isinstance(rctx.get("minInner"), (int, float)):
                    rctx["minInner"] = min(float(rctx["minInner"]), min_inner_r)
            elif k_rule == '["RULE","OTHER","otherClearance"]' and hole_gap_lim is not None:
                if isinstance(rctx.get("holeClearance"), (int, float)):
                    rctx["holeClearance"] = min(float(rctx["holeClearance"]), round(min(hole_gap_lim, 7.87) if has_6plus_copper else hole_gap_lim, 3))
            elif k_rule == '["RULE","COPPER","copperRegion"]' and has_inner_pours:
                sgl = rctx.get("sglPad")
                if isinstance(sgl, dict):
                    sgl["content"] = [{"layerId": 1, "connType": "DIVERGENCE", "spoSpac": 6, "spoWidth": 6, "spoAng": 45}]
                mul = rctx.get("mulPad")
                if isinstance(mul, dict):
                    all_cu_lids = sorted({1, 2} | used_inner_lids)
                    mul["content"] = [{"layerId": lid_m, "connType": "DIRECT"} for lid_m in all_cu_lids]

    # Renumber tickets strictly 1..N in file order so V4 eventual-consistency & `validate.js` pass 100%
    rebuilt_pcb_lines = [dochead_line]
    for ticket_no, key in enumerate(filtered_ids, start=1):
        _old_t, rtype, raw_id, body = rec_by_id[key]
        rebuilt_pcb_lines.append(_fmt_record(rtype, ticket_no, raw_id, body))
    chosen["lines"] = rebuilt_pcb_lines

    out_lines = [ln for blk in doc_blocks for ln in blk["lines"]]
    return "\n".join(out_lines) + "\n"


def write_pcb_patch(project_path: Path, patch: PcbPatch, out_path: Path | None = None, target_pcb_uuid: str | None = None) -> Path:
    """Apply `PcbPatch` to an `.eprj3` folder, `.epcb2` file, or `.epro2` zip archive."""
    src = project_path.resolve()
    if src.is_file() and src.suffix.lower() == ".eprj3":
        src = src.parent

    if src.is_dir():
        epcb_files = sorted(p for p in src.glob("pcb/*.epcb2") if p.is_file())
        if not epcb_files:
            epcb_files = sorted(p for p in src.rglob("*.epcb2") if ".tmp" not in p.parts)
        if not epcb_files:
            raise FileNotFoundError(f"No .epcb2 file found inside {src}")
        target_file = epcb_files[0]
        patched = apply_patch_to_container_text(target_file.read_text(encoding="utf-8", errors="replace"), patch, target_pcb_uuid)
        if out_path is not None:
            resolved_out = out_path.resolve()
            if resolved_out.suffix.lower() in {".epcb2", ".epru"}:
                dest_file = resolved_out
                dest_file.parent.mkdir(parents=True, exist_ok=True)
            else:
                if resolved_out != src:
                    shutil.copytree(src, resolved_out, dirs_exist_ok=True)
                dest_file = resolved_out / target_file.relative_to(src)
                dest_file.parent.mkdir(parents=True, exist_ok=True)
        else:
            dest_file = target_file
        dest_file.write_text(patched, encoding="utf-8")
        return dest_file

    if src.is_file() and src.suffix.lower() in {".epcb2", ".epru"}:
        patched = apply_patch_to_container_text(src.read_text(encoding="utf-8", errors="replace"), patch, target_pcb_uuid)
        dest_file = out_path.resolve() if out_path else src
        dest_file.parent.mkdir(parents=True, exist_ok=True)
        dest_file.write_text(patched, encoding="utf-8")
        return dest_file

    if src.is_file() and src.suffix.lower() == ".epro2":
        dest_zip = out_path.resolve() if out_path else src
        dest_zip.parent.mkdir(parents=True, exist_ok=True)
        entries: list[tuple[zipfile.ZipInfo, bytes]] = []
        patched_any = False
        with zipfile.ZipFile(src, "r") as zf:
            for info in zf.infolist():
                raw_bytes = zf.read(info.filename)
                if not patched_any and info.filename.lower().endswith((".epcb2", ".epru")):
                    txt = raw_bytes.decode("utf-8", errors="replace")
                    if '"docType":"PCB"' in txt or '"docType": "PCB"' in txt:
                        new_txt = apply_patch_to_container_text(txt, patch, target_pcb_uuid)
                        raw_bytes = new_txt.encode("utf-8")
                        patched_any = True
                entries.append((info, raw_bytes))
        if not patched_any:
            raise ValueError(f"No PCB container found inside archive {src}")
        with zipfile.ZipFile(dest_zip, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for info, data in entries:
                zout.writestr(info.filename, data)
        return dest_zip

    raise FileNotFoundError(f"Unsupported PCB target path: {project_path}")


def _parse_xy_pair(item: dict[str, Any], k_mil: str, k_mm: str) -> tuple[float, float] | None:
    if k_mil in item and item[k_mil] is not None:
        v = item[k_mil]
        return (float(v[0]), float(v[1]))
    if k_mm in item and item[k_mm] is not None:
        v = item[k_mm]
        return (round(float(v[0]) / 0.0254, 3), round(float(v[1]) / 0.0254, 3))
    return None


def _parse_poly_from_dict(item: dict[str, Any]) -> list[tuple[float, float]]:
    if "polygon_mil" in item and item["polygon_mil"]:
        return [(float(pt[0]), float(pt[1])) for pt in item["polygon_mil"]]
    if "polygon_mm" in item and item["polygon_mm"]:
        return [(round(float(pt[0]) / 0.0254, 3), round(float(pt[1]) / 0.0254, 3)) for pt in item["polygon_mm"]]
    if "rect_mil" in item and item["rect_mil"]:
        x1, y1, x2, y2 = (float(v) for v in item["rect_mil"])
        return [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
    if "rect_mm" in item and item["rect_mm"]:
        x1, y1, x2, y2 = (round(float(v) / 0.0254, 3) for v in item["rect_mm"])
        return [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
    if "polygon" in item and item["polygon"]:
        return [(float(pt[0]), float(pt[1])) for pt in item["polygon"]]
    return []


def apply_pcb_patch_dict(
    project_path: Path,
    patch_dict: dict[str, Any],
    *,
    out_path: Path | None = None,
    target_pcb_uuid: str | None = None,
) -> dict[str, Any]:
    """Apply an Agent-authored surgical JSON patch directly to an `.eprj3`/`.epcb2`/`.epro2` PCB."""
    from .eprj3_parser import active_copper_layers, load_project_docs, parse_pcb_from_docs

    docs = load_project_docs(project_path)
    pcb = parse_pcb_from_docs(docs)
    cu_layers = active_copper_layers(pcb)

    placements: dict[str, PlacementUpdate] = {}
    for ref, spec in (patch_dict.get("placements") or {}).items():
        if not isinstance(spec, dict):
            continue
        xy = _parse_xy_pair(spec, "pos_mil", "pos_mm")
        if xy is None:
            if "x_mm" in spec and "y_mm" in spec:
                xy = (round(float(spec["x_mm"]) / 0.0254, 3), round(float(spec["y_mm"]) / 0.0254, 3))
            elif "x" in spec and "y" in spec:
                xy = (float(spec["x"]), float(spec["y"]))
            else:
                comp = pcb.components.get(ref)
                if comp is None:
                    raise ValueError(f"placements['{ref}'] missing x/y coordinates and component not found")
                xy = (comp.x, comp.y)
        side_raw = str(spec.get("side") or "").strip().lower()
        lid = int(spec["layer_id"]) if "layer_id" in spec else (2 if side_raw in {"bottom", "bot", "back", "b"} else (1 if side_raw else (pcb.components[ref].layer_id if ref in pcb.components else 1)))
        ang = float(spec.get("angle", pcb.components[ref].angle if ref in pcb.components else 0.0))
        placements[ref] = PlacementUpdate(
            x=xy[0],
            y=xy[1],
            angle=ang,
            layer_id=lid,
            silk_x=float(spec["silk_x"]) if spec.get("silk_x") is not None else None,
            silk_y=float(spec["silk_y"]) if spec.get("silk_y") is not None else None,
            silk_angle=float(spec.get("silk_angle", 0.0)),
            silk_visible=bool(spec["silk_visible"]) if "silk_visible" in spec else None,
            silk_font_size=float(spec["silk_font_size"]) if spec.get("silk_font_size") is not None else None,
        )

    tracks: list[TrackSpec] = []
    for item in (patch_dict.get("add_tracks") or patch_dict.get("tracks") or ()):
        scale = (1.0 / 0.0254) if str(item.get("unit") or "mil").lower() == "mm" else 1.0
        w_mil = float(item["width_mm"]) / 0.0254 if "width_mm" in item else float(item.get("width", item.get("width_mil", 6.0))) * scale
        if "points_mm" in item or "points_mil" in item or "points" in item:
            pts = (
                [(round(float(p[0]) / 0.0254, 3), round(float(p[1]) / 0.0254, 3)) for p in item["points_mm"]]
                if "points_mm" in item
                else [(float(p[0]) * scale, float(p[1]) * scale) for p in (item.get("points_mil") or item["points"])]
            )
            for (x1, y1), (x2, y2) in zip(pts, pts[1:], strict=False):
                tracks.append(TrackSpec(str(item["net"]), int(item.get("layer_id", item.get("layer", 1))), x1, y1, x2, y2, w_mil, bool(item.get("locked", False))))
        else:
            x1 = float(item["x1_mm"]) / 0.0254 if "x1_mm" in item else float(item["x1"]) * scale
            y1 = float(item["y1_mm"]) / 0.0254 if "y1_mm" in item else float(item["y1"]) * scale
            x2 = float(item["x2_mm"]) / 0.0254 if "x2_mm" in item else float(item["x2"]) * scale
            y2 = float(item["y2_mm"]) / 0.0254 if "y2_mm" in item else float(item["y2"]) * scale
            tracks.append(TrackSpec(str(item["net"]), int(item.get("layer_id", item.get("layer", 1))), x1, y1, x2, y2, w_mil, bool(item.get("locked", False))))

    vias: list[ViaSpec] = []
    default_vd, default_hd = (14.0, 8.0) if len(cu_layers) >= 6 else (24.2, 12.1)
    for item in (patch_dict.get("add_vias") or patch_dict.get("vias") or ()):
        scale = (1.0 / 0.0254) if str(item.get("unit") or "mil").lower() == "mm" else 1.0
        vx = float(item["x_mm"]) / 0.0254 if "x_mm" in item else float(item["x"]) * scale
        vy = float(item["y_mm"]) / 0.0254 if "y_mm" in item else float(item["y"]) * scale
        vd = float(item["via_d_mm"]) / 0.0254 if "via_d_mm" in item else float(item.get("via_d", item.get("via_od_mil", default_vd)))
        hd = float(item["hole_d_mm"]) / 0.0254 if "hole_d_mm" in item else float(item.get("hole_d", item.get("via_drill_mil", default_hd)))
        vias.append(ViaSpec(str(item["net"]), vx, vy, vd, hd, bool(item.get("locked", False))))

    regions: list[RegionSpec] = []
    for idx_r, item in enumerate(patch_dict.get("add_regions") or patch_dict.get("add_keepouts") or patch_dict.get("keepouts") or ()):
        poly = _parse_poly_from_dict(item)
        if len(poly) < 3:
            raise ValueError(f"keepout[{idx_r}] requires rect_mm/rect_mil/polygon_mm/polygon_mil")
        raw_layers = item.get("layers", item.get("layer_id", item.get("layer", [1])))
        if raw_layers == "all" or raw_layers == ["all"]:
            target_lids = list(cu_layers)
        elif isinstance(raw_layers, int):
            target_lids = [raw_layers]
        else:
            target_lids = [int(x) for x in raw_layers]
        prohibit = list(item.get("prohibit", item.get("prohibit_types", ["POUR", "TRACK", "VIA"])))
        base_name = str(item.get("name") or f"AGENT_KEEPOUT_{idx_r}")
        for lid_r in target_lids:
            regions.append(RegionSpec(lid_r, poly, prohibit, name=f"{base_name}_L{lid_r}" if len(target_lids) > 1 else base_name, locked=bool(item.get("locked", True))))

    cutouts: list[CutoutSlotSpec] = []
    mm2mil = 1.0 / 0.0254
    from .eprj3_parser import circle_vertices, expand_filleted_polygon, stadium_slot_vertices

    def _parse_patch_cutout(item_c: Any, idx_c: int, default_scale: float) -> CutoutSlotSpec:
        if isinstance(item_c, list):
            if len(item_c) == 4 and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in item_c):
                x1c, y1c, x2c, y2c = (round(float(v) * default_scale, 3) for v in item_c)
                poly_c = [(x1c, y1c), (x2c, y1c), (x2c, y2c), (x1c, y2c)]
                return CutoutSlotSpec(polygon=poly_c, name=f"AGENT_CUTOUT_{idx_c}", locked=True)
            verts_c = [
                (
                    round(float(pt[0]) * default_scale, 3),
                    round(float(pt[1]) * default_scale, 3),
                    round(float(pt[2]) * default_scale, 3) if len(pt) >= 3 else 0.0,
                )
                for pt in item_c
            ]
            poly_c = expand_filleted_polygon(verts_c) if any(v[2] > 1e-3 for v in verts_c) else [(v[0], v[1]) for v in verts_c]
            return CutoutSlotSpec(polygon=poly_c, name=f"AGENT_CUTOUT_{idx_c}", locked=True, vertices=verts_c if any(v[2] > 1e-3 for v in verts_c) else None)
        if not isinstance(item_c, dict):
            raise ValueError(f"cutout[{idx_c}] must be an object or coordinate list")
        cname = str(item_c.get("name") or f"AGENT_CUTOUT_{idx_c}")
        locked_c = bool(item_c.get("locked", True))
        ctype = str(item_c.get("type") or item_c.get("shape") or "").strip().lower()
        raw_circ = item_c.get("circle_mil") or item_c.get("circle_mm") or item_c.get("circle")
        if raw_circ is not None or ctype == "circle" or ("cx" in item_c and "cy" in item_c and any(k in item_c for k in ("r", "radius", "d", "diameter"))):
            sc_c = mm2mil if ("circle_mm" in item_c or (default_scale != 1.0 and "circle_mil" not in item_c)) else 1.0
            src_c = raw_circ if raw_circ is not None else item_c
            if isinstance(src_c, (list, tuple)) and len(src_c) == 3:
                cx_c, cy_c, r_c = (float(src_c[0]) * sc_c, float(src_c[1]) * sc_c, float(src_c[2]) * sc_c)
            else:
                cx_c = float(src_c["cx"]) * sc_c
                cy_c = float(src_c["cy"]) * sc_c
                r_c = (float(src_c["r"]) if "r" in src_c else (float(src_c["radius"]) if "radius" in src_c else float(src_c.get("d", src_c["diameter"])) * 0.5)) * sc_c
            verts_c = circle_vertices(cx_c, cy_c, r_c)
            return CutoutSlotSpec(polygon=expand_filleted_polygon(verts_c), name=cname, locked=locked_c, vertices=verts_c)
        raw_slot = item_c.get("slot_mil") or item_c.get("slot_mm") or item_c.get("slot")
        if raw_slot is not None or ctype == "slot" or ({"x1", "y1", "x2", "y2", "width"} <= item_c.keys()):
            sc_s = mm2mil if ("slot_mm" in item_c or (default_scale != 1.0 and "slot_mil" not in item_c)) else 1.0
            src_s = raw_slot if raw_slot is not None else item_c
            if isinstance(src_s, (list, tuple)) and len(src_s) == 5:
                sx1, sy1, sx2, sy2, sw = (float(v) * sc_s for v in src_s)
            else:
                sx1, sy1, sx2, sy2 = (float(src_s["x1"]) * sc_s, float(src_s["y1"]) * sc_s, float(src_s["x2"]) * sc_s, float(src_s["y2"]) * sc_s)
                sw = float(src_s.get("width", src_s.get("w"))) * sc_s
            verts_c = stadium_slot_vertices(sx1, sy1, sx2, sy2, sw)
            return CutoutSlotSpec(polygon=expand_filleted_polygon(verts_c), name=cname, locked=locked_c, vertices=verts_c)
        for pk, psc in (
            ("vertices_mil", 1.0),
            ("vertices_mm", mm2mil),
            ("polygon_mil", 1.0),
            ("polygon_mm", mm2mil),
            ("polygon", default_scale),
        ):
            if item_c.get(pk):
                cr_p = round(float(item_c.get("corner_radius", 0.0)) * psc, 3)
                verts_c = [
                    (
                        round(float(pt[0]) * psc, 3),
                        round(float(pt[1]) * psc, 3),
                        round(float(pt[2]) * psc, 3) if len(pt) >= 3 else cr_p,
                    )
                    for pt in item_c[pk]
                ]
                has_r = any(v[2] > 1e-3 for v in verts_c)
                poly_c = expand_filleted_polygon(verts_c) if has_r else [(v[0], v[1]) for v in verts_c]
                return CutoutSlotSpec(polygon=poly_c, name=cname, locked=locked_c, vertices=verts_c if has_r else None)
        poly_c = _parse_poly_from_dict(item_c)
        if not poly_c and ({"x1", "y1", "x2", "y2"} <= item_c.keys() or "rect" in item_c):
            raw_r = item_c.get("rect")
            if isinstance(raw_r, (list, tuple)) and len(raw_r) == 4:
                x1r, y1r, x2r, y2r = (round(float(v) * default_scale, 3) for v in raw_r)
            else:
                x1r, y1r, x2r, y2r = (
                    round(float(item_c["x1"]) * default_scale, 3),
                    round(float(item_c["y1"]) * default_scale, 3),
                    round(float(item_c["x2"]) * default_scale, 3),
                    round(float(item_c["y2"]) * default_scale, 3),
                )
            poly_c = [(x1r, y1r), (x2r, y1r), (x2r, y2r), (x1r, y2r)]
        if len(poly_c) < 3:
            raise ValueError(f"cutout[{idx_c}] requires rect/slot/circle/polygon geometry")
        return CutoutSlotSpec(polygon=poly_c, name=cname, locked=locked_c)

    for c_key, c_sc in (
        ("add_cutouts", 1.0),
        ("cutouts", 1.0),
        ("cutouts_mil", 1.0),
        ("cutouts_mm", mm2mil),
    ):
        for raw_cut in (patch_dict.get(c_key) or ()):
            cutouts.append(_parse_patch_cutout(raw_cut, len(cutouts), c_sc))

    pours: list[PourSpec] = []
    bx1, by1, bx2, by2 = pcb.board_bbox
    default_pour_poly = [(bx1 + 20.0, by1 + 20.0), (bx2 - 20.0, by1 + 20.0), (bx2 - 20.0, by2 - 20.0), (bx1 + 20.0, by2 - 20.0)]
    for idx_p, item in enumerate(patch_dict.get("add_pours") or patch_dict.get("pours") or ()):
        poly = _parse_poly_from_dict(item) or default_pour_poly
        lid_p = int(item.get("layer_id", item.get("layer", 1)))
        net_p = str(item["net"])
        pours.append(
            PourSpec(
                net=net_p,
                layer_id=lid_p,
                polygon=poly,
                name=str(item.get("name") or f"POUR_L{lid_p}_{net_p}_{idx_p}"),
                order=int(item.get("order", 0)),
                fineness=int(item.get("fineness", 3)),
                keep_island=bool(item.get("keep_island", False)),
                force_rect=bool(item.get("force_rect", False)),
            )
        )

    b_size = _parse_xy_pair(patch_dict, "board_size_mil", "board_size_mm")
    cr_mil = float(patch_dict["corner_radius_mm"]) * mm2mil if patch_dict.get("corner_radius_mm") is not None else float(patch_dict.get("corner_radius_mil", 0.0))
    outline_verts: list[tuple[float, float, float]] | None = None
    outline_poly: list[tuple[float, float]] | None = None
    for o_key, o_sc in (
        ("outline_polygon_mil", 1.0),
        ("outline_polygon_mm", mm2mil),
        ("board_outline_mil", 1.0),
        ("board_outline_mm", mm2mil),
    ):
        if patch_dict.get(o_key):
            raw_ov = patch_dict[o_key]
            outline_verts = [
                (
                    round(float(pt[0]) * o_sc, 3),
                    round(float(pt[1]) * o_sc, 3),
                    round(float(pt[2]) * o_sc, 3) if len(pt) >= 3 else cr_mil,
                )
                for pt in raw_ov
            ]
            outline_poly = [(v[0], v[1]) for v in outline_verts]
            break
    if outline_verts is None and patch_dict.get("outline_preset"):
        from .board_plan import get_outline_preset_vertices_mil

        outline_verts = list(get_outline_preset_vertices_mil(str(patch_dict["outline_preset"])))
        outline_poly = [(v[0], v[1]) for v in outline_verts]

    patch = PcbPatch(
        placements=placements,
        clear_existing_tracks=bool(patch_dict.get("clear_tracks", patch_dict.get("clear_existing_tracks", False))),
        clear_existing_vias=bool(patch_dict.get("clear_vias", patch_dict.get("clear_existing_vias", False))),
        clear_locked_tracks=bool(patch_dict.get("clear_locked_tracks", False)),
        clear_locked_vias=bool(patch_dict.get("clear_locked_vias", False)),
        clear_existing_regions=bool(patch_dict.get("clear_regions", patch_dict.get("clear_existing_regions", False))),
        clear_all_regions=bool(patch_dict.get("clear_all_regions", False)),
        clear_existing_cutouts=bool(patch_dict.get("clear_cutouts", patch_dict.get("clear_existing_cutouts", False))),
        clear_existing_pours=bool(patch_dict.get("clear_pours", patch_dict.get("clear_existing_pours", False))),
        clear_cleanup_regions=bool(patch_dict.get("clear_cleanup_regions", True)),
        remove_track_ids=list(patch_dict.get("remove_track_ids") or ()),
        remove_via_ids=list(patch_dict.get("remove_via_ids") or ()),
        remove_region_ids=list(patch_dict.get("remove_region_ids") or ()),
        remove_pour_ids=list(patch_dict.get("remove_pour_ids") or ()),
        tracks=tracks,
        vias=vias,
        regions=regions,
        cutouts=cutouts,
        pours=pours,
        board_size_mil=b_size,
        board_corner_radius_mil=cr_mil,
        board_outline_polygon=outline_poly,
        board_outline_vertices=outline_verts,
        fab_rules=patch_dict.get("fab_rules"),
    )
    written = write_pcb_patch(project_path, patch, out_path=out_path, target_pcb_uuid=target_pcb_uuid or pcb.uuid)
    return {
        "ok": True,
        "written_path": str(written),
        "applied": {
            "placements": len(placements),
            "added_tracks": len(tracks),
            "added_vias": len(vias),
            "added_regions": len(regions),
            "added_cutouts": len(cutouts),
            "added_pours": len(pours),
            "removed_tracks": len(patch.remove_track_ids),
            "removed_vias": len(patch.remove_via_ids),
            "removed_regions": len(patch.remove_region_ids),
            "removed_pours": len(patch.remove_pour_ids),
        },
    }
