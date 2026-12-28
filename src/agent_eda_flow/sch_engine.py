"""EasyEDA Pro V4 (`.eprj3` / `.epro2`) Schematic Canvas Auditor, Off-Sheet `#D60000` Layout Panel
Synthesizer, and Dual-Branch 4-Color Textbook Annotation Engine (`v1.0.0`).

Consolidates the full schematic workflow from historical production scripts (`eda_common.py`,
`visual_perfection_audit.py`, `apply_pcb_layout_guides.py`, `annot_engine.py`, and
`find_module_free_slots.py`) into a zero-dependency, schema-valid V4 `.esch2` engine:
  1. `parse_schematic_sheets`: parses V4 `SCH_PAGE` components, wires, frames (`RECT`), and `TEXT`s;
  2. `audit_schematic_canvas`: 6-gate visual & structural auditor (NetPort vs `>>-` OPC, CJK/ASCII
     text collision, wire-through-label, `LEFT_TOP` alignment drift, Bento frame zero-overflow,
     and right-side off-sheet `#D60000` PCB layout panel check);
  3. `synthesize_offsheet_layout_panels`: auto-binds real sheet designators to EMC/SI/creepage rules
     and writes idempotent `#000000` `SHORT_DASH` + `#D60000` bold-red panels at `x = sheet_w + 60`;
  4. `annotate_schematic_project`: dual-branch zero-electrical-mutation (`electrical_changes == 0`)
     lossless `A2/A1` L-corridor 4-color textbook card synthesizer + Obsidian Markdown guide exporter.
"""

from __future__ import annotations

import json
import math
import re
import shutil
import struct
import uuid
import zipfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .eprj3_parser import (
    RawDoc,
    _build_device_lookup,
    _build_footprint_lookup,
    _build_symbol_pins,
    _filter_symbol_pins_for_part,
    extract_enet_from_project,
    load_project_docs,
)
from .physics_solver import solve_schematic_physics

TOKEN_WRAP_RE = re.compile(r"[A-Za-z0-9_./+\-~=<>()%Ωμ±×]+|.")
OFFSHEET_TAG = "[PCB布局与走线红线"
_ATTR_FORMULA_RE = re.compile(r"=\{([^}]+)\}")
_PASSIVE_DES_RE = re.compile(r"^(?:R|C|L|FB)\d+", re.IGNORECASE)


def _expand_attr_formula(text: str, kv: dict[str, str], dm: dict[str, str]) -> str:
    def _sub(match: re.Match[str]) -> str:
        key = match.group(1).strip()
        val = kv.get(key)
        if val is None or not str(val).strip():
            val = dm.get(key, "")
        return str(val or "").strip()

    return _ATTR_FORMULA_RE.sub(_sub, text).strip()


def _resolve_attr_display_text(
    akey: str,
    abody: dict[str, Any],
    kv: dict[str, str],
    dm: dict[str, str],
    des: str,
) -> str:
    """Resolve the actual rendered label string for a schematic ATTR (handling visibility, formulas & passive short values)."""
    if abody.get("valueVisible") is not True or abody.get("visible") is False:
        return ""
    aval = "" if abody.get("value") is None else str(abody.get("value")).strip()
    dev_name_tpl = str(dm.get("Name") or "").strip()
    mpn_candidates = {
        str(x).strip()
        for x in (kv.get("Manufacturer Part"), dm.get("Manufacturer Part"), dm.get("_title"))
        if x and str(x).strip()
    }
    short_val = str(kv.get("Value") or dm.get("Value") or "").strip()
    if not aval:
        inherited = str(dm.get(akey) or "").strip()
        if inherited:
            aval = inherited
        elif akey == "Name":
            aval = short_val or str(dm.get("_title") or "").strip()
    elif akey == "Name" and not aval.startswith("={"):
        if dev_name_tpl.startswith("={"):
            expanded_tpl = _expand_attr_formula(dev_name_tpl, kv, dm)
            if expanded_tpl and (
                aval in mpn_candidates
                or (len(expanded_tpl) < len(aval) and _PASSIVE_DES_RE.match(des or ""))
            ):
                aval = expanded_tpl
        elif (
            short_val
            and short_val != aval
            and len(short_val) < len(aval)
            and aval in mpn_candidates
            and _PASSIVE_DES_RE.match(des or "")
        ):
            aval = short_val
    if "={" in aval:
        expanded = _expand_attr_formula(aval, kv, dm)
        aval = expanded or (short_val if akey == "Name" else "")
    return aval


def _compute_title_block_bbox(
    width: float,
    height: float,
    kv: dict[str, str],
    dm: dict[str, str],
    sym_doc: RawDoc | None,
) -> tuple[float, float, float, float] | None:
    """Return the exact title-block keepout bbox `(x1, y1, x2, y2)` when Title Block is enabled on the sheet frame."""
    raw_tb = kv.get("Title Block")
    if raw_tb is None or not str(raw_tb).strip():
        raw_tb = dm.get("Title Block")
    tb_flag = str(raw_tb).strip() if raw_tb is not None and str(raw_tb).strip() != "" else None

    has_table = False
    table_w = 700.0
    table_h = 180.0
    table_top: float | None = None
    if sym_doc is not None:
        for _rid, (_t, rtype, body) in sym_doc.records.items():
            if rtype == "TABLE" and isinstance(body, dict):
                has_table = True
                col_sizes = body.get("colSizes")
                if isinstance(col_sizes, list) and col_sizes:
                    cw = sum(float(v or 0.0) for v in col_sizes)
                    if cw > 10.0:
                        table_w = round(cw, 2)
                row_sizes = body.get("rowSizes")
                if isinstance(row_sizes, list) and row_sizes:
                    rh = sum(float(v or 0.0) for v in row_sizes)
                    if rh > 10.0:
                        table_h = round(rh, 2)
                try:
                    sy = float(body.get("startY") or 0.0)
                    if sy > table_h:
                        table_top = sy
                except (TypeError, ValueError):
                    pass
                break

    if tb_flag == "0":
        return None
    if not (tb_flag == "1" or (tb_flag is None and has_table)):
        return None

    blade_w = 10.0
    for cand in (kv.get("Blade Width"), dm.get("Blade Width")):
        if cand is not None and str(cand).strip():
            try:
                bv = float(cand)
                if bv >= 0.0:
                    blade_w = bv
                    break
            except ValueError:
                pass
    pos = str(kv.get("Title Block Position") or dm.get("Title Block Position") or "3").strip()
    top_edge = min(height, table_top if table_top is not None else (blade_w + table_h + 3.0))
    if pos == "4":
        return (0.0, 0.0, round(min(width, blade_w + table_w), 2), round(top_edge, 2))
    if pos == "2":
        return (round(max(0.0, width - blade_w - table_w), 2), round(max(0.0, height - top_edge), 2), round(width, 2), round(height, 2))
    if pos == "1":
        return (0.0, round(max(0.0, height - top_edge), 2), round(min(width, blade_w + table_w), 2), round(height, 2))
    return (round(max(0.0, width - blade_w - table_w), 2), 0.0, round(width, 2), round(top_edge, 2))


def _rand_id() -> str:
    return "e" + uuid.uuid4().hex[:15]


def _snap5(v: float) -> int:
    return int(round(float(v) / 5.0) * 5)


def _fmt_rec(rec_type: str, ticket: int, rec_id: str | None, body: dict[str, Any] | None) -> str:
    head: dict[str, Any] = {"type": rec_type, "ticket": ticket}
    if rec_id is not None:
        head["id"] = rec_id
    hs = json.dumps(head, ensure_ascii=False, separators=(",", ":"))
    if body is None:
        return f"{hs}|||"
    bs = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    return f"{hs}||{bs}|"


def char_unit_width(ch: str, sz: float) -> float:
    code = ord(ch)
    if code <= 127:
        if ch in "iIl1|.,:;!'` ":
            return sz * 0.33
        if ch in "MW@#%&":
            return sz * 0.70
        return sz * 0.53
    if ch in "Ω±×÷≈≤≥≠→←↔•■▲◆":
        return sz * 0.82
    return sz * 0.93


def measure_text_width(text: str, sz: float) -> float:
    return sum(char_unit_width(ch, sz) for ch in str(text))


def est_text_bbox(
    x: float,
    y: float,
    text: str,
    sz: float = 10.0,
    rot: float = 0.0,
    align: str | int | None = "LEFT_TOP",
) -> tuple[float, float, float, float] | None:
    """Estimate schematic text BBox `(x0, y0, x1, y1)` in `0.01 inch` (10-mil / eprj3 mil) units."""
    if text is None or not str(text).strip():
        return None
    s = str(text)
    sz_f = max(float(sz or 9.0), 6.0)
    h = max(sz_f * 1.04, 7.2)
    w = measure_text_width(s, sz_f)
    if int(round(rot or 0)) % 360 in {90, 270}:
        w, h = h, w

    al_map = {
        1: "LEFT_TOP",
        2: "LEFT_MIDDLE",
        3: "LEFT_BOTTOM",
        4: "CENTER_TOP",
        5: "CENTER_MIDDLE",
        6: "CENTER_BOTTOM",
        7: "RIGHT_TOP",
        8: "RIGHT_MIDDLE",
        9: "RIGHT_BOTTOM",
    }
    al_s = al_map.get(align, str(align or "LEFT_BOTTOM").upper()) if isinstance(align, int) else str(align or "LEFT_BOTTOM").upper()
    if al_s.startswith("LEFT"):
        x0, x1 = x, x + w
    elif al_s.startswith("RIGHT"):
        x0, x1 = x - w, x
    else:
        x0, x1 = x - w / 2.0, x + w / 2.0

    if al_s.endswith("TOP"):
        y0, y1 = y - h, y
    elif al_s.endswith("MIDDLE") or al_s == "CENTER":
        y0, y1 = y - h / 2.0, y + h / 2.0
    else:
        y0, y1 = y, y + h
    return (round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2))


def wrap_line(text: str, max_w: float, sz: float, cont_indent: str = "   ") -> list[str]:
    """Token-aware CJK/ASCII line wrapper that never splits part numbers or starts lines with punctuation."""
    tokens = TOKEN_WRAP_RE.findall(str(text))
    lines: list[str] = []
    cur = ""
    cur_w = 0.0
    for tok in tokens:
        tw = measure_text_width(tok, sz)
        is_closing = tok in "，。；：！？、）》】],.;:!?"
        if cur and (cur_w + tw > max_w) and not is_closing:
            lines.append(cur.rstrip())
            cur = cont_indent + tok.lstrip()
            cur_w = measure_text_width(cur, sz)
        else:
            cur += tok
            cur_w += tw
    if cur.strip():
        lines.append(cur.rstrip())
    return lines


def rect_overlap(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    eps: float = 1.5,
) -> tuple[float, float] | None:
    ox = min(a[2], b[2]) - max(a[0], b[0])
    oy = min(a[3], b[3]) - max(a[1], b[1])
    if ox > eps and oy > eps:
        return (round(ox, 2), round(oy, 2))
    return None


def seg_crosses_rect(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    rect: tuple[float, float, float, float],
    margin: float = 1.0,
) -> bool:
    rx0, ry0, rx1, ry1 = rect[0] + margin, rect[1] + margin, rect[2] - margin, rect[3] - margin
    if rx0 >= rx1 or ry0 >= ry1:
        return False
    if abs(x1 - x2) < 0.01:
        if rx0 < x1 < rx1:
            ylo, yhi = min(y1, y2), max(y1, y2)
            if min(yhi, ry1) - max(ylo, ry0) > 1.5:
                return True
    elif abs(y1 - y2) < 0.01:
        if ry0 < y1 < ry1:
            xlo, xhi = min(x1, x2), max(x1, x2)
            if min(xhi, rx1) - max(xlo, rx0) > 1.5:
                return True
    return False


@dataclass
class SchComponentItem:
    comp_id: str
    kind: str  # "part" | "power" | "opc" | "netport" | "frame"
    designator: str
    value: str
    mpn: str
    lcsc: str
    add_into_bom: bool
    x: float
    y: float
    rotation: float
    bbox: tuple[float, float, float, float]
    pins: list[tuple[str, str, float, float]] = field(default_factory=list)
    body_bbox: tuple[float, float, float, float] | None = None
    flag_kind: str = ""  # "up" | "down" for kind == "power"
    symbol_uuid: str = ""
    part_id: str = ""


@dataclass
class SchLabelItem:
    owner_id: str
    owner_desc: str
    kind: str
    text: str
    x: float
    y: float
    font_size: float
    rotation: float
    align: str
    color: str
    bold: bool
    bbox: tuple[float, float, float, float]
    record_id: str = ""


@dataclass
class SchRectItem:
    rect_id: str
    x1: float
    y1: float
    x2: float
    y2: float
    stroke_color: str
    stroke_style: str
    stroke_width: float


@dataclass
class ParsedSchSheet:
    uuid: str
    title: str
    page_no: str
    size_name: str
    width: float
    height: float
    frame_comp_id: str
    components: list[SchComponentItem]
    wires: list[tuple[str, float, float, float, float]]
    rects: list[SchRectItem]
    texts: list[SchLabelItem]
    attr_labels: list[SchLabelItem]
    title_block_bbox: tuple[float, float, float, float] | None = None
    wire_net_names: dict[str, str] = field(default_factory=dict)
    poly_rects: list[SchRectItem] = field(default_factory=list)
    junctions: set[tuple[int, int]] = field(default_factory=set)


def _classify_special_symbol(sym_doc: RawDoc | None, dev_meta: dict[str, str], gnn: str) -> str:
    title = (dev_meta.get("_title") or "").upper()
    if sym_doc is not None:
        meta = sym_doc.records.get("META")
        dtype = int(meta[2].get("docType") or 0) if meta else 0
        stitle = str(meta[2].get("title") or "").upper() if meta else ""
        if dtype == 25 or "OFFPAGE" in stitle or "OFF-PAGE" in stitle:
            return "opc"
        if dtype == 19 or "NETPORT" in stitle:
            return "netport"
        if dtype == 18 or any(g in gnn.upper() for g in ("GND", "VCC", "VDD", "5V", "3V3", "24V", "3V8")):
            return "power"
    if "OFFPAGE" in title or "OFF-PAGE" in title:
        return "opc"
    if "NETPORT" in title or "PORT_" in title:
        return "netport"
    return "power"


def _extract_symbol_body_rects_and_flag_kinds(
    sym_docs: dict[str, RawDoc],
) -> tuple[
    dict[tuple[str, str], tuple[float, float, float, float]],
    dict[str, tuple[float, float, float, float]],
    dict[str, str],
]:
    """Extract local RECT body bboxes `(x1, y1, x2, y2)`, special-symbol PART.BBOXes, and power flag direction."""
    body_rects: dict[tuple[str, str], tuple[float, float, float, float]] = {}
    special_bboxes: dict[str, tuple[float, float, float, float]] = {}
    flag_kinds: dict[str, str] = {}
    for suuid, sdoc in sym_docs.items():
        part_rects: dict[str, list[tuple[float, float, float, float]]] = {}
        part_bboxes: dict[str, tuple[float, float, float, float]] = {}
        pin_rots: list[float] = []
        for _rid, (_t, rtype, body) in sdoc.records.items():
            if rtype == "RECT":
                pid = str(body.get("partId") or "")
                x1, y1 = float(body.get("dotX1") or 0.0), float(body.get("dotY1") or 0.0)
                x2, y2 = float(body.get("dotX2") or 0.0), float(body.get("dotY2") or 0.0)
                part_rects.setdefault(pid, []).append((min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)))
            elif rtype == "PART":
                pid = str(_rid or "")
                bb = body.get("BBOX")
                if isinstance(bb, list) and len(bb) == 4:
                    bx1, by1, bx2, by2 = float(bb[0]), float(bb[1]), float(bb[2]), float(bb[3])
                    part_bboxes[pid] = (min(bx1, bx2), min(by1, by2), max(bx1, bx2), max(by1, by2))
            elif rtype == "PIN":
                if body.get("rotation") is not None:
                    pin_rots.append(float(body.get("rotation") or 0.0) % 360.0)
        for pid, rlist in part_rects.items():
            bx = (
                min(r[0] for r in rlist),
                min(r[1] for r in rlist),
                max(r[2] for r in rlist),
                max(r[3] for r in rlist),
            )
            body_rects[(suuid, pid)] = bx
            if (suuid, "") not in body_rects:
                body_rects[(suuid, "")] = bx
        meta = sdoc.records.get("META")
        dtype = int(meta[2].get("docType") or 0) if meta else 0
        if dtype in {18, 19, 25} and part_bboxes:
            special_bboxes[suuid] = next(iter(part_bboxes.values()))
        if dtype == 18:
            if any(abs(pr - 270.0) < 1.0 for pr in pin_rots) or any(bb[1] < -5.0 for bb in part_bboxes.values()):
                flag_kinds[suuid] = "down"
            else:
                flag_kinds[suuid] = "up"
    return body_rects, special_bboxes, flag_kinds


def _parse_poly_points(body: dict[str, Any]) -> list[tuple[float, float]]:
    """Extract ordered (x, y) vertices from an EasyEDA V4 POLY record body."""
    raw = body.get("polygon") or body.get("points") or body.get("path") or body.get("coords")
    pts: list[tuple[float, float]] = []
    if isinstance(raw, list) and raw:
        if all(isinstance(v, (int, float)) for v in raw) and len(raw) >= 8:
            for i in range(0, len(raw) - 1, 2):
                pts.append((float(raw[i]), float(raw[i + 1])))
        elif all(isinstance(v, (list, tuple)) and len(v) >= 2 for v in raw):
            for v in raw:
                if isinstance(v[0], (int, float)) and isinstance(v[1], (int, float)):
                    pts.append((float(v[0]), float(v[1])))
        elif all(isinstance(v, dict) and "x" in v and "y" in v for v in raw):
            for v in raw:
                pts.append((float(v["x"]), float(v["y"])))
    elif isinstance(raw, str):
        nums = [float(m) for m in re.findall(r"-?\d+(?:\.\d+)?", raw)]
        for i in range(0, len(nums) - 1, 2):
            pts.append((nums[i], nums[i + 1]))
    return pts


def _poly_as_axis_aligned_rect(rid: str, body: dict[str, Any]) -> SchRectItem | None:
    """Convert a closed 4-edge axis-aligned rectangular POLY into a SchRectItem."""
    pts = _parse_poly_points(body)
    if len(pts) < 4:
        return None
    # Remove duplicate consecutive points and closing duplicate if present
    clean: list[tuple[float, float]] = []
    for px, py in pts:
        if not clean or abs(clean[-1][0] - px) > 1e-3 or abs(clean[-1][1] - py) > 1e-3:
            clean.append((px, py))
    closed = False
    if len(clean) >= 5 and abs(clean[0][0] - clean[-1][0]) <= 1.0 and abs(clean[0][1] - clean[-1][1]) <= 1.0:
        clean = clean[:-1]
        closed = True
    elif bool(body.get("closed")) or bool(body.get("isClosed")):
        closed = True
    if len(clean) != 4:
        return None
    # Verify all 4 edges are axis-aligned and form a closed rectangle
    edges = [(clean[i], clean[(i + 1) % 4]) for i in range(4)]
    for (ax, ay), (bx, by) in edges:
        if abs(ax - bx) > 1.0 and abs(ay - by) > 1.0:
            return None
    xs = [p[0] for p in clean]
    ys = [p[1] for p in clean]
    x1, x2 = min(xs), max(xs)
    y1, y2 = min(ys), max(ys)
    if x2 - x1 < 10.0 or y2 - y1 < 10.0:
        return None
    if not closed:
        # Four axis-aligned corners matching the 4 corners of (x1,y1)-(x2,y2) still define a rectangle
        corners = {(round(x1), round(y1)), (round(x2), round(y1)), (round(x2), round(y2)), (round(x1), round(y2))}
        got = {(round(px), round(py)) for px, py in clean}
        if got != corners:
            return None
    return SchRectItem(
        rect_id=rid,
        x1=x1,
        y1=y1,
        x2=x2,
        y2=y2,
        stroke_color=str(body.get("strokeColor") or "#000000"),
        stroke_style=str(body.get("strokeStyle") or "SOLID"),
        stroke_width=float(body.get("strokeWidth") or 1.0),
    )


def _dashed_lines_to_rects(
    graphic_lines: list[tuple[str, float, float, float, float, str, str, float]],
) -> list[SchRectItem]:
    """Detect axis-aligned rectangles drawn as 4 individual dashed graphic LINE segments."""
    if len(graphic_lines) < 4:
        return []
    h_lines: list[tuple[str, float, float, float, str, str, float]] = []
    v_lines: list[tuple[str, float, float, float, str, str, float]] = []
    for rid, x1, y1, x2, y2, col, st, sw in graphic_lines:
        if abs(y1 - y2) <= 1.0 and abs(x2 - x1) >= 40.0:
            h_lines.append((rid, 0.5 * (y1 + y2), min(x1, x2), max(x1, x2), col, st, sw))
        elif abs(x1 - x2) <= 1.0 and abs(y2 - y1) >= 40.0:
            v_lines.append((rid, 0.5 * (x1 + x2), min(y1, y2), max(y1, y2), col, st, sw))
    found: list[SchRectItem] = []
    seen: set[tuple[int, int, int, int]] = set()
    for i in range(len(h_lines)):
        rid_a, ya, xa1, xa2, col, st, sw = h_lines[i]
        for j in range(i + 1, len(h_lines)):
            _rid_b, yb, xb1, xb2, _cb, _sb, _swb = h_lines[j]
            if abs(xa1 - xb1) > 2.0 or abs(xa2 - xb2) > 2.0 or abs(ya - yb) < 40.0:
                continue
            y1, y2 = min(ya, yb), max(ya, yb)
            x1, x2 = 0.5 * (xa1 + xb1), 0.5 * (xa2 + xb2)
            has_left = any(abs(vx - x1) <= 2.0 and abs(vy1 - y1) <= 2.0 and abs(vy2 - y2) <= 2.0 for _, vx, vy1, vy2, _, _, _ in v_lines)
            has_right = any(abs(vx - x2) <= 2.0 and abs(vy1 - y1) <= 2.0 and abs(vy2 - y2) <= 2.0 for _, vx, vy1, vy2, _, _, _ in v_lines)
            if has_left and has_right:
                key = (round(x1), round(y1), round(x2), round(y2))
                if key not in seen:
                    seen.add(key)
                    found.append(
                        SchRectItem(
                            rect_id=f"poly_{rid_a}",
                            x1=x1,
                            y1=y1,
                            x2=x2,
                            y2=y2,
                            stroke_color=col,
                            stroke_style=st,
                            stroke_width=sw,
                        )
                    )
    return found


def parse_schematics_from_docs(docs: list[RawDoc]) -> list[ParsedSchSheet]:
    """Reconstruct all `SCH_PAGE` sheets from loaded `.eprj3` or `.epro2` V4 documents."""
    dev_lookup = _build_device_lookup(docs)
    sym_pins = _build_symbol_pins(docs)
    fp_lookup = _build_footprint_lookup(docs)
    sym_docs = {d.uuid: d for d in docs if d.doc_type == "SYMBOL"}
    sym_body_rects, sym_special_bboxes, sym_flag_kinds = _extract_symbol_body_rects_and_flag_kinds(sym_docs)

    sheets: list[ParsedSchSheet] = []
    for sdoc in (d for d in docs if d.doc_type == "SCH_PAGE"):
        meta = sdoc.records.get("META")
        stitle = str(meta[2].get("title") or sdoc.uuid) if meta else sdoc.uuid
        width = 1170.0
        height = 825.0
        size_name = "A4"
        page_no = "1"
        frame_comp_id = ""

        comps_raw: dict[str, dict[str, Any]] = {}
        attrs_by_parent: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        wire_ids: set[str] = {rid for rid, (_t, rt, _b) in sdoc.records.items() if rt == "WIRE"}
        wires: list[tuple[str, float, float, float, float]] = []
        graphic_dashed_lines: list[tuple[str, float, float, float, float, str, str, float]] = []
        rects: list[SchRectItem] = []
        poly_rects: list[SchRectItem] = []
        texts: list[SchLabelItem] = []
        junctions: set[tuple[int, int]] = set()
        netlabel_attrs: list[tuple[float, float, str]] = []

        for rid, (_t, rtype, body) in sdoc.records.items():
            if rtype == "COMPONENT":
                comps_raw[rid] = body
            elif rtype == "ATTR":
                pid = str(body.get("parentId") or "")
                if pid:
                    attrs_by_parent.setdefault(pid, []).append((rid, body))
                if str(body.get("key") or "") == "_NETLABEL_" and body.get("value"):
                    if body.get("x") is not None and body.get("y") is not None:
                        netlabel_attrs.append(
                            (float(body.get("x") or 0.0), float(body.get("y") or 0.0), str(body.get("value")).strip())
                        )
            elif rtype == "JUNCTION":
                if body.get("x") is not None and body.get("y") is not None:
                    junctions.add((round(float(body.get("x") or 0.0)), round(float(body.get("y") or 0.0))))
            elif rtype == "LINE":
                lg_raw = str(body.get("lineGroup") or "")
                st_raw = str(body.get("strokeStyle") or "").strip().upper()
                sx1 = float(body.get("startX") or 0.0)
                sy1 = float(body.get("startY") or 0.0)
                sx2 = float(body.get("endX") or 0.0)
                sy2 = float(body.get("endY") or 0.0)
                if lg_raw not in wire_ids and st_raw in {"SHORT_DASH", "LONG_DASH", "DASH", "DOT_DASH", "DOT", "DASHED"}:
                    graphic_dashed_lines.append(
                        (
                            rid,
                            sx1,
                            sy1,
                            sx2,
                            sy2,
                            str(body.get("strokeColor") or "#000000"),
                            st_raw,
                            float(body.get("strokeWidth") or 1.0),
                        )
                    )
                else:
                    wires.append((lg_raw or rid, sx1, sy1, sx2, sy2))
            elif rtype == "RECT":
                x1 = float(body.get("dotX1") or 0.0)
                y1 = float(body.get("dotY1") or 0.0)
                x2 = float(body.get("dotX2") or 0.0)
                y2 = float(body.get("dotY2") or 0.0)
                rects.append(
                    SchRectItem(
                        rect_id=rid,
                        x1=min(x1, x2),
                        y1=min(y1, y2),
                        x2=max(x1, x2),
                        y2=max(y1, y2),
                        stroke_color=str(body.get("strokeColor") or "#000000"),
                        stroke_style=str(body.get("strokeStyle") or "SOLID"),
                        stroke_width=float(body.get("strokeWidth") or 1.0),
                    )
                )
            elif rtype == "POLY":
                pr = _poly_as_axis_aligned_rect(rid, body)
                if pr is not None:
                    poly_rects.append(pr)
            elif rtype == "TEXT":
                val = str(body.get("value") or "")
                tx = float(body.get("x") or 0.0)
                ty = float(body.get("y") or 0.0)
                tsz = float(body.get("fontSize") or 10.0)
                trot = float(body.get("rotation") or 0.0)
                tal = str(body.get("align") or "LEFT_BOTTOM")
                bb = est_text_bbox(tx, ty, val, tsz, trot, tal)
                if bb:
                    texts.append(
                        SchLabelItem(
                            owner_id=rid,
                            owner_desc=f"TEXT:{rid}",
                            kind="text",
                            text=val,
                            x=tx,
                            y=ty,
                            font_size=tsz,
                            rotation=trot,
                            align=tal,
                            color=str(body.get("color") or "#000000"),
                            bold=bool(body.get("fontWeight")),
                            bbox=bb,
                        )
                    )

        comp_items: list[SchComponentItem] = []
        attr_labels: list[SchLabelItem] = []
        title_block_bbox: tuple[float, float, float, float] | None = None

        for cid, cbody in comps_raw.items():
            raw_attrs = cbody.get("attrs") or {}
            dev_name_json = str(raw_attrs.get("DeviceName") or "")
            cattrs = attrs_by_parent.get(cid, [])
            kv = {str(b.get("key") or ""): ("" if b.get("value") is None else str(b.get("value"))) for _, b in cattrs}

            is_drawing_frame = (
                "Drawing-Symbol" in dev_name_json
                or "Drawing-Symbol" in kv.get("DeviceName", "")
                or (
                    not kv.get("Designator", "").strip()
                    and not kv.get("Global Net Name", "").strip()
                    and "Width" in kv
                    and "Height" in kv
                )
            )
            if is_drawing_frame:
                frame_comp_id = cid
                frame_dev_uuid = kv.get("Device", "")
                frame_dm = dev_lookup.get(frame_dev_uuid, {})
                frame_sym_uuid = kv.get("Symbol") or frame_dm.get("Symbol", "")
                for cand_w in (kv.get("Width"), frame_dm.get("Width")):
                    if cand_w:
                        try:
                            width = float(cand_w)
                            break
                        except ValueError:
                            pass
                for cand_h in (kv.get("Height"), frame_dm.get("Height")):
                    if cand_h:
                        try:
                            height = float(cand_h)
                            break
                        except ValueError:
                            pass
                size_name = kv.get("Size") or kv.get("Page Size") or frame_dm.get("Size") or size_name
                page_no = kv.get("@Page No") or page_no
                frame_sym_doc = sym_docs.get(frame_sym_uuid)
                if frame_sym_doc is None:
                    frame_sym_doc = next(
                        (
                            sd for sd in sym_docs.values()
                            if sd.records.get("META") and int(sd.records["META"][2].get("docType") or 0) == 20
                        ),
                        None,
                    )
                title_block_bbox = _compute_title_block_bbox(width, height, kv, frame_dm, frame_sym_doc)
                continue

            cx = float(cbody.get("x") or 0.0)
            cy = float(cbody.get("y") or 0.0)
            rot = float(cbody.get("rotation") or 0.0)
            sym_uuid = kv.get("Symbol", "")
            dev_uuid = kv.get("Device", "")
            dm = dev_lookup.get(dev_uuid, {})
            if not sym_uuid:
                sym_uuid = dm.get("Symbol", "")
            gnn = kv.get("Global Net Name", "")
            des = kv.get("Designator", "").strip()

            if not des and gnn:
                skind = _classify_special_symbol(sym_docs.get(sym_uuid), dm, gnn)
                fkind = sym_flag_kinds.get(sym_uuid, "")
                if skind == "power" and not fkind:
                    fu = gnn.upper()
                    fkind = "down" if (fu in {"GND", "VSS", "AGND", "DGND", "PGND", "PE", "EARTH"} or fu.endswith(("_GND", "_VSS"))) else "up"
                spec_local = sym_special_bboxes.get(sym_uuid)
                spec_world_bb: tuple[float, float, float, float] | None = None
                if spec_local is not None:
                    rad_s = math.radians(rot)
                    ca_s, sa_s = math.cos(rad_s), math.sin(rad_s)
                    scorners = [
                        (spec_local[0], spec_local[1]),
                        (spec_local[2], spec_local[1]),
                        (spec_local[2], spec_local[3]),
                        (spec_local[0], spec_local[3]),
                    ]
                    sxs = [cx + sx * ca_s - sy * sa_s for sx, sy in scorners]
                    sys_ = [cy + sx * sa_s + sy * ca_s for sx, sy in scorners]
                    spec_world_bb = (round(min(sxs), 2), round(min(sys_), 2), round(max(sxs), 2), round(max(sys_), 2))
                comp_items.append(
                    SchComponentItem(
                        comp_id=cid,
                        kind=skind,
                        designator="",
                        value=gnn,
                        mpn="",
                        lcsc="",
                        add_into_bom=False,
                        x=cx,
                        y=cy,
                        rotation=rot,
                        bbox=(cx - 15.0, cy - 12.0, cx + 15.0, cy + 12.0),
                        body_bbox=spec_world_bb,
                        flag_kind=fkind,
                    )
                )
            else:
                part_id_s = str(cbody.get("partId") or "")
                sp_map = _filter_symbol_pins_for_part(sym_pins.get(sym_uuid, {}), part_id_s)
                rad = math.radians(rot)
                cos_a, sin_a = math.cos(rad), math.sin(rad)
                pts_x = [cx - 15.0, cx + 15.0]
                pts_y = [cy - 15.0, cy + 15.0]
                pin_list: list[tuple[str, str, float, float]] = []
                for pnum, pinfo in sorted(sp_map.items()):
                    px = -pinfo["x"] if cbody.get("isMirror") else pinfo["x"]
                    wx = cx + px * cos_a - pinfo["y"] * sin_a
                    wy = cy + px * sin_a + pinfo["y"] * cos_a
                    pin_list.append((pnum, pinfo["name"], round(wx, 2), round(wy, 2)))
                    pts_x.append(wx)
                    pts_y.append(wy)

                local_rect = sym_body_rects.get((sym_uuid, part_id_s)) or sym_body_rects.get((sym_uuid, ""))
                world_body_bbox: tuple[float, float, float, float] | None = None
                if local_rect is not None:
                    rcorners = [
                        (local_rect[0], local_rect[1]),
                        (local_rect[2], local_rect[1]),
                        (local_rect[2], local_rect[3]),
                        (local_rect[0], local_rect[3]),
                    ]
                    if cbody.get("isMirror"):
                        rcorners = [(-rx, ry) for rx, ry in rcorners]
                    rxs = [cx + rx * cos_a - ry * sin_a for rx, ry in rcorners]
                    rys = [cy + rx * sin_a + ry * cos_a for rx, ry in rcorners]
                    world_body_bbox = (round(min(rxs), 2), round(min(rys), 2), round(max(rxs), 2), round(max(rys), 2))
                    pts_x.extend([world_body_bbox[0], world_body_bbox[2]])
                    pts_y.extend([world_body_bbox[1], world_body_bbox[3]])

                val_s = kv.get("Value") or kv.get("Name") or dm.get("Value") or dm.get("_title", "")
                mpn_s = kv.get("Manufacturer Part") or dm.get("Manufacturer Part") or dm.get("_title", "")
                lcsc_s = kv.get("Supplier Part") or dm.get("Supplier Part") or ""
                fp_uuid = kv.get("Footprint") or dm.get("Footprint") or ""
                _ = fp_lookup.get(fp_uuid)
                bom_raw = (kv.get("Add into BOM") or dm.get("Add into BOM") or "yes").strip().lower()
                comp_items.append(
                    SchComponentItem(
                        comp_id=cid,
                        kind="part",
                        designator=des or cid,
                        value=val_s,
                        mpn=mpn_s,
                        lcsc=lcsc_s,
                        add_into_bom=bom_raw not in {"no", "false", "0"},
                        x=cx,
                        y=cy,
                        rotation=rot,
                        bbox=(min(pts_x), min(pts_y), max(pts_x), max(pts_y)),
                        pins=pin_list,
                        body_bbox=world_body_bbox,
                        symbol_uuid=sym_uuid,
                        part_id=part_id_s,
                    )
                )

            for _aid, abody in cattrs:
                akey = str(abody.get("key") or "")
                aval = _resolve_attr_display_text(akey, abody, kv, dm, des)
                if not aval or abody.get("x") is None or abody.get("y") is None:
                    continue
                ax = float(abody.get("x") or 0.0)
                ay = float(abody.get("y") or 0.0)
                asz = float(abody.get("fontSize") or 8.5)
                arot = float(abody.get("rotation") or 0.0)
                aal = str(abody.get("align") or "LEFT_BOTTOM")
                abb = est_text_bbox(ax, ay, aval, asz, arot, aal)
                if abb:
                    attr_labels.append(
                        SchLabelItem(
                            owner_id=cid,
                            owner_desc=f"{des or gnn or cid}.{akey}",
                            kind=f"attr:{akey}",
                            text=aval,
                            x=ax,
                            y=ay,
                            font_size=asz,
                            rotation=arot,
                            align=aal,
                            color=str(abody.get("color") or "#000000"),
                            bold=bool(abody.get("fontWeight")),
                            bbox=abb,
                            record_id=_aid,
                        )
                    )

        if graphic_dashed_lines:
            poly_rects.extend(_dashed_lines_to_rects(graphic_dashed_lines))

        wire_net_names: dict[str, str] = {}
        for wid in wire_ids:
            best_net = ""
            best_prio = -1
            for _aid, abody in attrs_by_parent.get(wid, []):
                akey = str(abody.get("key") or "")
                aval = str(abody.get("value") or "").strip()
                if not aval:
                    continue
                if akey in {"NET", "Name"} and best_prio < 2:
                    best_net, best_prio = aval, 2
                elif akey == "AgentEDA Net" and best_prio < 1:
                    best_net, best_prio = aval, 1
            if best_net:
                wire_net_names[wid] = best_net

        if netlabel_attrs and wires:
            for nx, ny, nval in netlabel_attrs:
                for lg, x1, y1, x2, y2 in wires:
                    if lg in wire_net_names:
                        continue
                    if (abs(y1 - y2) <= 0.1 and abs(ny - y1) <= 1.0 and min(x1, x2) - 1.0 <= nx <= max(x1, x2) + 1.0) or (
                        abs(x1 - x2) <= 0.1 and abs(nx - x1) <= 1.0 and min(y1, y2) - 1.0 <= ny <= max(y1, y2) + 1.0
                    ):
                        wire_net_names[lg] = nval
                        break

        # Fallback: associate unnamed wire lineGroups with any touching power/OPC terminal
        term_pts = [
            (c.x, c.y, c.value)
            for c in comp_items
            if c.kind in {"power", "opc", "netport"} and c.value
        ]
        if term_pts and wires:
            for lg, x1, y1, x2, y2 in wires:
                if lg in wire_net_names:
                    continue
                for tx, ty, tval in term_pts:
                    if (abs(y1 - y2) <= 0.1 and abs(ty - y1) <= 1.0 and min(x1, x2) - 1.0 <= tx <= max(x1, x2) + 1.0) or (
                        abs(x1 - x2) <= 0.1 and abs(tx - x1) <= 1.0 and min(y1, y2) - 1.0 <= ty <= max(y1, y2) + 1.0
                    ):
                        wire_net_names[lg] = tval
                        break

        sheets.append(
            ParsedSchSheet(
                uuid=sdoc.uuid,
                title=stitle,
                page_no=page_no,
                size_name=size_name,
                width=width,
                height=height,
                frame_comp_id=frame_comp_id,
                components=comp_items,
                wires=wires,
                rects=rects,
                texts=texts,
                attr_labels=attr_labels,
                title_block_bbox=title_block_bbox,
                wire_net_names=wire_net_names,
                poly_rects=poly_rects,
                junctions=junctions,
            )
        )
    return sheets


def _seg_intersects_seg(
    ax1: float, ay1: float, ax2: float, ay2: float,
    bx1: float, by1: float, bx2: float, by2: float,
) -> bool:
    """Return True if segment A properly crosses orthogonal segment B."""
    def _ccw(px: float, py: float, qx: float, qy: float, rx: float, ry: float) -> float:
        return (rx - px) * (qy - py) - (ry - py) * (qx - px)

    d1 = _ccw(ax1, ay1, ax2, ay2, bx1, by1)
    d2 = _ccw(ax1, ay1, ax2, ay2, bx2, by2)
    d3 = _ccw(bx1, by1, bx2, by2, ax1, ay1)
    d4 = _ccw(bx1, by1, bx2, by2, ax2, ay2)
    return (d1 * d2 < -1e-4) and (d3 * d4 < -1e-4)


def polish_schematic_titles_and_symbol_headers(project: Path) -> int:
    """Fix visual polish defects inside generated `.esch2` files with ZERO electrical mutations.

    1. Inside `SYMBOL` docs: prevents internal bank captions (`POWER`, `GND`, `ANALOG_PWR`, `VCAP`)
       from colliding with the symbol's top red `RECT` outline (`dotY2`);
    2. On `SCH_PAGE` docs: places multi-pin IC (`>=4` pins) `Designator` and `Name`/`Value` labels
       cleanly OUTSIDE the red symbol `RECT` (`>= 6 mil` margin);
    3. On `SCH_PAGE` docs: places purple `#AA00AA` Bento block titles strictly BELOW the top dashed
       border (`y2 - 20..22`, `x1 + 16`) so titles never touch or overlap the dashed border at any zoom!
    """
    docs = load_project_docs(project)
    pages = {page.uuid: page for page in parse_schematics_from_docs(docs)}
    adjusted = 0

    for path in sorted((project / "sch").rglob("*.esch2")):
        if ".tmp" in path.parts:
            continue
        raw_lines = path.read_text(encoding="utf-8-sig").splitlines()
        out_lines: list[str] = []

        # Split container into DOCHEAD-delimited doc blocks
        doc_blocks: list[tuple[str, str, list[str]]] = []
        cur_type, cur_uuid, cur_rows = "", "", []
        for ln in raw_lines:
            if "||" in ln:
                h_s, rest = ln.split("||", 1)
                try:
                    head = json.loads(h_s)
                except json.JSONDecodeError:
                    head = {}
                if head.get("type") == "DOCHEAD":
                    if cur_rows:
                        doc_blocks.append((cur_type, cur_uuid, cur_rows))
                    b_s = rest[:-1] if rest.endswith("|") else rest
                    try:
                        b_d = json.loads(b_s) if b_s.strip() else {}
                    except json.JSONDecodeError:
                        b_d = {}
                    cur_type = str(b_d.get("docType") or "")
                    cur_uuid = str(b_d.get("uuid") or "")
                    cur_rows = [ln]
                    continue
            cur_rows.append(ln)
        if cur_rows:
            doc_blocks.append((cur_type, cur_uuid, cur_rows))

        modified_file = False

        for dtype, duuid, drows in doc_blocks:
            if dtype == "SYMBOL":
                # Collect per-part RECT bounds and highest pin Y
                part_rect_idx: dict[str, tuple[int, dict[str, Any]]] = {}
                part_max_pin_y: dict[str, float] = {}
                part_bbox_idx: dict[str, tuple[int, dict[str, Any]]] = {}
                parsed_rows: list[tuple[dict[str, Any] | None, dict[str, Any] | None, str]] = []
                for idx_r, ln in enumerate(drows):
                    if "||" not in ln:
                        parsed_rows.append((None, None, ln))
                        continue
                    h_s, rest = ln.split("||", 1)
                    b_s = rest[:-1] if rest.endswith("|") else rest
                    try:
                        hh = json.loads(h_s)
                        bb = json.loads(b_s) if b_s.strip() else {}
                    except json.JSONDecodeError:
                        parsed_rows.append((None, None, ln))
                        continue
                    parsed_rows.append((hh, bb, ln))
                    rt = str(hh.get("type") or "")
                    if rt == "RECT":
                        pid = str(bb.get("partId") or "")
                        part_rect_idx[pid] = (idx_r, bb)
                    elif rt == "PART":
                        pid = str(hh.get("id") or "")
                        part_bbox_idx[pid] = (idx_r, bb)
                    elif rt == "PIN":
                        pid = str(bb.get("partId") or "")
                        py = float(bb.get("y") or 0.0)
                        if pid not in part_max_pin_y or py > part_max_pin_y[pid]:
                            part_max_pin_y[pid] = py

                # Fix internal symbol bank TEXTs (`POWER`, `GND`, etc.) overlapping top red RECT line
                for idx_r, (hh, bb, _ln) in enumerate(parsed_rows):
                    if not hh or not bb or hh.get("type") != "TEXT":
                        continue
                    pid = str(bb.get("partId") or "")
                    if pid not in part_rect_idx:
                        continue
                    r_idx, r_body = part_rect_idx[pid]
                    ry1 = min(float(r_body.get("dotY1") or 0.0), float(r_body.get("dotY2") or 0.0))
                    ry2 = max(float(r_body.get("dotY1") or 0.0), float(r_body.get("dotY2") or 0.0))
                    ty = float(bb.get("y") or 0.0)
                    tsz = float(bb.get("fontSize") or 9.0)
                    tal = str(bb.get("align") or "LEFT_BOTTOM").upper()
                    top_edge = (ty + tsz) if tal.endswith("BOTTOM") else (ty if tal.endswith("TOP") else ty + tsz * 0.5)
                    if top_edge > ry2 - 2.5 and ty >= ry1:
                        # Place caption cleanly inside the top of the symbol RECT with >=4 mil margin below dotY2
                        max_py = part_max_pin_y.get(pid, ry1)
                        min_top_y = max_py + 6.0 + tsz
                        need_ry2 = ry2
                        if ry2 - 4.0 < min_top_y:
                            need_ry2 = float(math.ceil((min_top_y + 4.0) / 5.0) * 5.0)
                        if need_ry2 > ry2:
                            if float(r_body.get("dotY2") or 0.0) >= float(r_body.get("dotY1") or 0.0):
                                r_body["dotY2"] = need_ry2
                            else:
                                r_body["dotY1"] = need_ry2
                            rh = parsed_rows[r_idx][0]
                            assert rh is not None
                            parsed_rows[r_idx] = (
                                rh,
                                r_body,
                                _fmt_rec("RECT", int(rh.get("ticket") or 0), rh.get("id"), r_body),
                            )
                            if pid in part_bbox_idx:
                                pb_idx, pb_body = part_bbox_idx[pid]
                                pbh = parsed_rows[pb_idx][0]
                                if isinstance(pb_body.get("BBOX"), list) and len(pb_body["BBOX"]) == 4 and pbh is not None:
                                    pb_body["BBOX"][3] = max(float(pb_body["BBOX"][3]), need_ry2)
                                    parsed_rows[pb_idx] = (
                                        pbh,
                                        pb_body,
                                        _fmt_rec("PART", int(pbh.get("ticket") or 0), pbh.get("id"), pb_body),
                                    )
                            ry2 = need_ry2
                        bb["align"] = "LEFT_TOP"
                        bb["y"] = round(ry2 - 4.0, 2)
                        parsed_rows[idx_r] = (
                            hh,
                            bb,
                            _fmt_rec("TEXT", int(hh.get("ticket") or 0), hh.get("id"), bb),
                        )
                        adjusted += 1
                        modified_file = True
                out_lines.extend(row[2] for row in parsed_rows)
                continue

            if dtype == "SCH_PAGE" and duuid in pages:
                sh = pages[duuid]
                bento_frames = [
                    r for r in sh.rects
                    if r.x2 <= sh.width + 25.0
                    and not (r.x1 <= 15.0 and r.x2 >= sh.width - 15.0 and r.y1 <= 15.0 and r.y2 >= sh.height - 15.0)
                ]
                parts_by_id = {c.comp_id: c for c in sh.components if c.kind == "part"}
                # Precompute highest inner content Y per Bento frame (excluding purple titles) so title never hits content
                frame_max_content_y: dict[str, float] = {}
                for fr in bento_frames:
                    hi_y = fr.y1 + 20.0
                    for c in sh.components:
                        if fr.x1 <= c.x <= fr.x2 and fr.y1 <= c.y <= fr.y2:
                            hi_y = max(hi_y, c.bbox[3])
                    for lb in sh.attr_labels:
                        cx_l = 0.5 * (lb.bbox[0] + lb.bbox[2])
                        cy_l = 0.5 * (lb.bbox[1] + lb.bbox[3])
                        if fr.x1 <= cx_l <= fr.x2 and fr.y1 <= cy_l <= fr.y2:
                            hi_y = max(hi_y, lb.bbox[3])
                    for _lg, wx1, wy1, wx2, wy2 in sh.wires:
                        if fr.x1 <= min(wx1, wx2) and max(wx1, wx2) <= fr.x2 and fr.y1 <= min(wy1, wy2) and max(wy1, wy2) <= fr.y2:
                            hi_y = max(hi_y, wy1, wy2)
                    frame_max_content_y[fr.rect_id] = hi_y

                new_drows: list[str] = []
                for ln in drows:
                    if "||" not in ln:
                        new_drows.append(ln)
                        continue
                    h_s, rest = ln.split("||", 1)
                    b_s = rest[:-1] if rest.endswith("|") else rest
                    try:
                        hh = json.loads(h_s)
                        bb = json.loads(b_s) if b_s.strip() else {}
                    except json.JSONDecodeError:
                        new_drows.append(ln)
                        continue
                    rt = str(hh.get("type") or "")

                    # 1. Move Bento purple block title `#AA00AA` strictly BELOW top dashed line (`y2 - 20..22`)
                    if rt == "TEXT" and str(bb.get("color") or "").upper() == "#AA00AA":
                        tx = float(bb.get("x") or 0.0)
                        ty = float(bb.get("y") or 0.0)
                        tsz = float(bb.get("fontSize") or 15.0)
                        owner_fr = next(
                            (
                                fr for fr in bento_frames
                                if fr.x1 - 5.0 <= tx <= fr.x2 and fr.y1 <= ty <= fr.y2 + 5.0
                            ),
                            None,
                        )
                        if owner_fr is not None:
                            title_h = max(tsz * 1.05, 11.0)
                            hi_content = frame_max_content_y.get(owner_fr.rect_id, owner_fr.y1 + 20.0)
                            # Preferred: 20..22 mil below top dashed line (so top never clips border at any zoom)
                            pref_y = owner_fr.y2 - 22.0
                            min_safe_y = hi_content + title_h + 6.0
                            max_safe_y = owner_fr.y2 - 14.0
                            target_y = max(min_safe_y, pref_y) if min_safe_y <= max_safe_y else max_safe_y
                            target_x = round(owner_fr.x1 + 16.0, 2)
                            if abs(ty - target_y) > 0.5 or abs(tx - target_x) > 0.5 or str(bb.get("align") or "") != "LEFT_TOP":
                                bb["x"] = target_x
                                bb["y"] = round(target_y, 2)
                                bb["align"] = "LEFT_TOP"
                                new_drows.append(_fmt_rec("TEXT", int(hh.get("ticket") or 0), hh.get("id"), bb))
                                adjusted += 1
                                modified_file = True
                                continue

                    # 2. Keep multi-pin IC (`>= 4` pins) Designator / Name / Value cleanly OUTSIDE symbol red RECT
                    if rt == "ATTR" and bb.get("valueVisible") is True and bb.get("x") is not None and bb.get("y") is not None:
                        pid = str(bb.get("parentId") or "")
                        akey = str(bb.get("key") or "")
                        owner_pt = parts_by_id.get(pid)
                        if owner_pt is not None and len(owner_pt.pins) >= 4 and owner_pt.body_bbox is not None and akey in {"Designator", "Name", "Value"}:
                            rx1, ry1, rx2, ry2 = owner_pt.body_bbox
                            ax, ay = float(bb.get("x") or 0.0), float(bb.get("y") or 0.0)
                            asz = float(bb.get("fontSize") or 8.5)
                            aal = str(bb.get("align") or "LEFT_BOTTOM")
                            abb = est_text_bbox(ax, ay, str(bb.get("value") or owner_pt.designator), asz, float(bb.get("rotation") or 0.0), aal)
                            if abb is not None:
                                # Check if label intrudes into or sits within 4 mil of the red symbol rectangle
                                padded_body = (rx1 - 2.0, ry1 - 4.0, rx2 + 2.0, ry2 + 4.0)
                                if rect_overlap(abb, padded_body, eps=0.1) or (akey == "Designator" and ay < ry2 + 4.0):
                                    if akey == "Designator":
                                        bb["x"] = round(rx1, 2)
                                        bb["y"] = round(ry2 + 6.0, 2)
                                        bb["align"] = "LEFT_BOTTOM"
                                    else:
                                        bb["x"] = round(rx1, 2)
                                        bb["y"] = round(ry1 - max(14.0, asz + 6.0), 2)
                                        bb["align"] = "LEFT_BOTTOM"
                                    new_drows.append(_fmt_rec("ATTR", int(hh.get("ticket") or 0), hh.get("id"), bb))
                                    adjusted += 1
                                    modified_file = True
                                    continue
                    new_drows.append(ln)
                out_lines.extend(new_drows)
                continue

            out_lines.extend(drows)

        if modified_file:
            path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    return adjusted


def settle_generated_terminal_labels(project: Path) -> int:
    """Relocate colliding schematic ATTR labels (terminals + components) without altering values or electrical records.

    Works safely on both offline and live `SYS_LIB` schematics because it NEVER edits `ATTR.value`
    (zero `ATTRMATCHCODE` impact) and NEVER modifies `COMPONENT`/`LINE`/`PIN` records.
    """
    pages = {page.uuid: page for page in parse_schematics_from_docs(load_project_docs(project))}
    moved = 0
    for path in (project / "sch").rglob("*.esch2"):
        rows = path.read_text(encoding="utf-8-sig").splitlines()
        headers = [json.loads(row.split("||", 1)[0]) if "||" in row else {} for row in rows]
        documents = (
            json.loads(row.split("||", 1)[1][:-1])
            for row, head in zip(rows, headers, strict=True)
            if head.get("type") == "DOCHEAD"
        )
        header = next((doc for doc in documents if doc.get("docType") == "SCH_PAGE"), None)
        if not header or (sheet := pages.get(header.get("uuid"))) is None:
            continue

        comp_by_id = {part.comp_id: part for part in sheet.components}
        terminals = {cid: p for cid, p in comp_by_id.items() if p.kind in {"power", "opc", "netport"}}
        parts_map = {cid: p for cid, p in comp_by_id.items() if p.kind == "part"}
        part_boxes_by_id = {cid: p.bbox for cid, p in parts_map.items()}
        placements: dict[str, tuple[float, float, str | None]] = {}
        labels = [*sheet.texts, *sheet.attr_labels]

        # Precompute Bento inner frame rectangles so settled labels stay cleanly inside their frame
        bento_rects = [
            (r.x1, r.y1, r.x2, r.y2)
            for r in sheet.rects
            if r.x2 <= sheet.width + 25.0
            and not (r.x1 <= 15.0 and r.x2 >= sheet.width - 15.0 and r.y1 <= 15.0 and r.y2 >= sheet.height - 15.0)
        ]

        def _owner_frame(
            cx: float, cy: float, _bento_rects: list[tuple[float, float, float, float]] = bento_rects,
        ) -> tuple[float, float, float, float] | None:
            hits = [br for br in _bento_rects if br[0] <= cx <= br[2] and br[1] <= cy <= br[3]]
            if not hits:
                return None
            return min(hits, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]))

        def _score_box(
            box: tuple[float, float, float, float],
            owner_id: str,
            record_id: str,
            is_terminal: bool,
            frame_box: tuple[float, float, float, float] | None,
            dist_cost: float,
            *,
            _sheet: ParsedSchSheet = sheet,
            _labels: list[SchLabelItem] = labels,
            _part_boxes: dict[str, tuple[float, float, float, float]] = part_boxes_by_id,
        ) -> tuple[int, int, int, float]:
            if box[0] < 15.0 or box[1] < 15.0 or box[2] > _sheet.width - 15.0 or box[3] > _sheet.height - 15.0:
                return (999, 999, 999, dist_cost)
            label_hits = 0
            for item in _labels:
                if item.record_id and item.record_id == record_id:
                    continue
                if not item.record_id and item.owner_id == owner_id:
                    continue
                if rect_overlap(box, item.bbox, eps=1.8):
                    label_hits += 1
            body_hits = 0
            for cid, pbox in _part_boxes.items():
                if not is_terminal and cid == owner_id:
                    # Component's own label may sit near its body, but penalize deeply intruding over own pins/center
                    ov = rect_overlap(box, pbox, eps=3.0)
                    if ov and ov[0] >= 6.0 and ov[1] >= 4.0:
                        body_hits += 1
                    continue
                if rect_overlap(box, pbox, eps=1.8):
                    body_hits += 2
            wire_hits = sum(1 for _, ax, ay, bx, by in _sheet.wires if seg_crosses_rect(ax, ay, bx, by, box, margin=0.8))
            frame_pen = 0
            if frame_box is not None:
                # Keep settled label inside its owner's Bento frame and below the purple header band
                if box[0] < frame_box[0] + 4.0 or box[2] > frame_box[2] - 4.0 or box[1] < frame_box[1] + 4.0 or box[3] > frame_box[3] - 24.0:
                    frame_pen = 1
            return (body_hits + label_hits * 2 + wire_hits * 2, frame_pen, wire_hits + label_hits, dist_cost)

        # Pass 1: Terminal labels (`power` / `opc` / `netport` Name)
        # Pass 2: Component labels (`Designator` / `Value` / `Name`, prioritizing colliding or wire-crossed ones)
        ordered_attrs = [
            lb for lb in sheet.attr_labels
            if lb.owner_id in terminals and lb.kind == "attr:Name"
        ] + [
            lb for lb in sheet.attr_labels
            if lb.owner_id in parts_map and lb.kind in {"attr:Designator", "attr:Value", "attr:Name"}
        ]

        for label in ordered_attrs:
            is_term = label.owner_id in terminals
            owner = comp_by_id.get(label.owner_id)
            if owner is None or not label.record_id:
                continue
            fbox = _owner_frame(owner.x, owner.y)
            cur_score = _score_box(label.bbox, label.owner_id, label.record_id, is_term, fbox, 0.0)
            if cur_score[0] == 0 and cur_score[1] == 0:
                continue

            best_score = cur_score
            best_choice: tuple[float, float, str | None, tuple[float, float, float, float]] | None = None

            if is_term:
                # Keep power/GND/OPC labels strictly tethered to their own symbol (<=15 mil) so
                # a flag NEVER loses its label across a foreign wire (blank-flag bug)!
                candidates: list[tuple[float, float, str | None]] = [
                    (label.x + dx, label.y + dy, None)
                    for dx, dy in (
                        (0, 6), (0, -6), (6, 0), (-6, 0),
                        (0, 10), (0, -10), (10, 0), (-10, 0),
                        (12, 6), (-12, 6), (12, -6), (-12, -6),
                        (14, 0), (-14, 0), (10, 10), (-10, 10), (10, -10), (-10, -10),
                    )
                ]
            else:
                pb = owner.bbox
                px0, py0, px1, py1 = pb
                pcx, pcy = 0.5 * (px0 + px1), 0.5 * (py0 + py1)
                y_slot = 0.0 if label.kind == "attr:Designator" else -12.0
                # Cardinal clean placements around component body + local nudges
                candidates = [
                    (label.x + dx, label.y + dy, None)
                    for dx, dy in (
                        (0, 12), (0, -12), (12, 0), (-12, 0),
                        (0, 22), (0, -22), (22, 0), (-22, 0),
                        (15, 12), (-15, 12), (15, -12), (-15, -12),
                        (0, 32), (0, -32), (32, 0), (-32, 0),
                    )
                ] + [
                    (px1 + 5.0, pcy + y_slot + 6.0, "LEFT_MIDDLE"),
                    (px0 - 5.0, pcy + y_slot + 6.0, "RIGHT_MIDDLE"),
                    (pcx, py1 + (16.0 if label.kind == "attr:Designator" else 5.0), "CENTER_BOTTOM"),
                    (pcx, py0 - (5.0 if label.kind == "attr:Designator" else 16.0), "CENTER_TOP"),
                    (px1 + 8.0, py1 + 4.0, "LEFT_BOTTOM"),
                    (px0 - 8.0, py1 + 4.0, "RIGHT_BOTTOM"),
                    (px1 + 8.0, py0 - 4.0, "LEFT_TOP"),
                    (px0 - 8.0, py0 - 4.0, "RIGHT_TOP"),
                ]
                if fbox is not None and cur_score[1] > 0:
                    # Also try inward-flipped horizontal & shifted vertical placements inside the Bento frame
                    candidates.extend([
                        (px0 - 5.0, label.y, "RIGHT_BOTTOM"),
                        (px1 + 5.0, label.y, "LEFT_BOTTOM"),
                        (px0 - 5.0, label.y, "RIGHT_TOP"),
                        (px1 + 5.0, label.y, "LEFT_TOP"),
                        (fbox[2] - 6.0, label.y, "RIGHT_BOTTOM"),
                        (fbox[0] + 6.0, label.y, "LEFT_BOTTOM"),
                    ])

            for cx_c, cy_c, cal_c in candidates:
                use_align = cal_c if cal_c is not None else label.align
                cand_box = est_text_bbox(cx_c, cy_c, label.text, label.font_size, label.rotation, use_align)
                if cand_box is None:
                    continue
                if is_term:
                    # Never jump a power/GND/OPC label across an intervening wire away from its own symbol!
                    l_cx = 0.5 * (cand_box[0] + cand_box[2])
                    l_cy = 0.5 * (cand_box[1] + cand_box[3])
                    if any(
                        _seg_intersects_seg(owner.x, owner.y, l_cx, l_cy, wx1, wy1, wx2, wy2)
                        for _, wx1, wy1, wx2, wy2 in sheet.wires
                    ):
                        continue
                dist = math.hypot(cx_c - label.x, cy_c - label.y)
                sc = _score_box(cand_box, label.owner_id, label.record_id, is_term, fbox, round(dist, 2))
                if sc < best_score:
                    best_score = sc
                    best_choice = (round(cx_c, 2), round(cy_c, 2), cal_c, cand_box)
                    if sc[0] == 0 and sc[1] == 0 and dist <= 20.0:
                        break

            if best_choice is not None and (best_score[0], best_score[1]) < (cur_score[0], cur_score[1]):
                nx, ny, nal, nbox = best_choice
                placements[label.record_id] = (nx, ny, nal)
                label.x, label.y = nx, ny
                if nal is not None:
                    label.align = nal
                label.bbox = nbox

        if not placements:
            continue
        for index, head in enumerate(headers):
            if head.get("type") != "ATTR" or (at := placements.get(head.get("id"))) is None:
                continue
            prefix, raw = rows[index].split("||", 1)
            body = json.loads(raw[:-1])
            body["x"], body["y"] = at[0], at[1]
            if at[2] is not None:
                body["align"] = at[2]
            rows[index] = f"{prefix}||{json.dumps(body, ensure_ascii=False, separators=(',', ':'))}|"
            moved += 1
        path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return moved


_SCH_GND_NET_RE = re.compile(
    r"^(?:[A-Z0-9_]*GND[A-Z0-9_]*|VSS[A-Z0-9_]*|DGND|AGND|PGND|CGND|SGND)$",
    re.I,
)
_SCH_PWR_RAIL_RE = re.compile(
    r"^(?:VDD|VCC|VBUS|VBAT|VSYS|VIN|VOUT|PWR|AVDD|DVDD|PVDD|IOVDD|3V3|5V0?|1V8|1V2|2V8|12V|24V|[+-]?\d+V\d*)(?:[_\-].*)?$",
    re.I,
)
_SCH_GENERIC_PASSIVE_VALS = frozenset(
    {"RES", "CAP", "IND", "DIODE", "RESISTOR", "CAPACITOR", "INDUCTOR"}
)
_SCH_PASSIVE_REF_RE = re.compile(r"^(?:R|C|L|D)\d+", re.I)
_SCH_DISCRETE_2PIN_REF_RE = re.compile(r"^(?:TVS|ESD|LED|KEY|SW|FB|F|D|R|C|L)\d+", re.I)
_SCH_RESISTOR_REF_RE = re.compile(r"^R\d+", re.I)
_SCH_NON_BOM_MECH_TOKENS = (
    "散热",
    "heatsink",
    "heat sink",
    "fiducial",
    "mounting",
    "hole",
    "mech",
    "logo",
    "shield",
)


def _inspect_symbol_blank_or_unstandardized(
    pt: SchComponentItem,
    sym_doc: RawDoc | None,
) -> str | None:
    """Return failure reason if component symbol is a blank unlabeled box or bare-RECT discrete fake (G_SCH17)."""
    if sym_doc is None:
        return None
    target_pid = str(pt.part_id or "")
    rect_dims: list[tuple[float, float]] = []
    other_gfx = 0
    pin_ids: set[str] = set()
    meta_title = ""
    for rid, (_t, rtype, body) in sym_doc.records.items():
        if not isinstance(body, dict):
            continue
        if rtype == "META":
            meta_title = str(body.get("title") or "")
            continue
        rec_pid = str(body.get("partId") or "")
        if target_pid and rec_pid and rec_pid != target_pid:
            continue
        if rtype == "RECT":
            w = abs(float(body.get("dotX2") or 0.0) - float(body.get("dotX1") or 0.0))
            h = abs(float(body.get("dotY2") or 0.0) - float(body.get("dotY1") or 0.0))
            rect_dims.append((round(w, 2), round(h, 2)))
        elif rtype in {"POLY", "LINE", "ARC", "CIRCLE", "ELLIPSE", "BEZIER"}:
            other_gfx += 1
        elif rtype == "PIN":
            pin_ids.add(rid)

    pin_count = len(pin_ids)
    only_bare_rect = len(rect_dims) >= 1 and other_gfx == 0
    if not only_bare_rect or pin_count < 2:
        return None

    vis_pin_labels = 0
    for _rid, (_t, rtype, body) in sym_doc.records.items():
        if rtype != "ATTR" or not isinstance(body, dict):
            continue
        if str(body.get("parentId") or "") not in pin_ids:
            continue
        if body.get("key") in {"Pin Name", "Pin Number"} and body.get("valueVisible") is True:
            vis_pin_labels += 1

    # Standard IEC 2-pin resistor (`R*` with narrow 20x8 or 20x10 rectangle body) is legitimately a bare RECT.
    is_iec_resistor = False
    if _SCH_RESISTOR_REF_RE.match(pt.designator or "") and pin_count == 2 and len(rect_dims) == 1:
        short_s = min(rect_dims[0])
        long_s = max(rect_dims[0])
        if short_s <= 10.5 and 14.0 <= long_s <= 24.0 and (long_s / max(short_s, 0.1)) >= 1.8:
            is_iec_resistor = True
    if is_iec_resistor:
        return None

    # Non-BOM mechanical parts (e.g. heatsinks, mounting holes, fiducials) are exempt.
    desc_blob = f"{pt.value} {pt.mpn} {meta_title}".lower()
    if (not pt.add_into_bom) and pin_count <= 2 and any(tok in desc_blob for tok in _SCH_NON_BOM_MECH_TOKENS):
        return None

    reasons: list[str] = []
    if vis_pin_labels == 0:
        reasons.append(f"blank_rect_all_{pin_count}_pin_labels_hidden")
    if pin_count == 2 and _SCH_DISCRETE_2PIN_REF_RE.match(pt.designator or ""):
        reasons.append("discrete_2pin_faked_with_bare_rect")
    if not reasons:
        return None
    return "+".join(reasons)


def _count_direct_part_wire_links(sh: ParsedSchSheet) -> tuple[int, int]:
    """Count distinct connected wire components touching >=2 distinct parts, plus micro-stub wires (<=2.5 units)."""
    adj: dict[tuple[int, int], set[tuple[int, int]]] = defaultdict(set)
    stub_wires = 0
    for w in sh.wires:
        x1, y1, x2, y2 = float(w[1]), float(w[2]), float(w[3]), float(w[4])
        if abs(x1 - x2) + abs(y1 - y2) <= 2.5:
            stub_wires += 1
        a = (round(x1), round(y1))
        b = (round(x2), round(y2))
        adj[a].add(b)
        adj[b].add(a)
    pt_parts: dict[tuple[int, int], set[str]] = defaultdict(set)
    for c in sh.components:
        if c.kind == "part":
            for _pn, _nm, px, py in c.pins:
                pt_parts[(round(px), round(py))].add(c.comp_id)
    visited: set[tuple[int, int]] = set()
    direct_part_links = 0
    for node in list(adj.keys()):
        if node in visited:
            continue
        stack = [node]
        comp_parts: set[str] = set()
        while stack:
            cur = stack.pop()
            if cur in visited:
                continue
            visited.add(cur)
            comp_parts |= pt_parts.get(cur, set())
            for nxt in adj[cur]:
                if nxt not in visited:
                    stack.append(nxt)
        if len(comp_parts) >= 2:
            direct_part_links += 1
    return direct_part_links, stub_wires


_DASHED_STROKE_STYLES = frozenset(
    {"SHORT_DASH", "LONG_DASH", "DASH", "DOT_DASH", "DOT", "DASHED"}
)


def _is_dashed_stroke(style: str | None) -> bool:
    return str(style or "").strip().upper() in _DASHED_STROKE_STYLES


def _is_dark_neutral_stroke(color: str | None) -> bool:
    """Return True for black/dark-neutral module partition strokes; reject red/blue layout panels."""
    raw = str(color or "").strip()
    if not raw or raw.lower() in {"none", "null", "black"}:
        return True
    m = re.fullmatch(r"#([0-9a-fA-F]{6})", raw)
    if m:
        hx = m.group(1)
        r, g, b = int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16)
        return max(r, g, b) <= 125 and (max(r, g, b) - min(r, g, b)) <= 45
    m3 = re.fullmatch(r"#([0-9a-fA-F]{3})", raw)
    if m3:
        hx = m3.group(1)
        r, g, b = int(hx[0] * 2, 16), int(hx[1] * 2, 16), int(hx[2] * 2, 16)
        return max(r, g, b) <= 125 and (max(r, g, b) - min(r, g, b)) <= 45
    return False


def _extract_module_boxes(sh: ParsedSchSheet) -> list[tuple[SchRectItem, str]]:
    """Identify functional black/dark dashed module boxes (RECT or 4-edge POLY), excluding outer border & colored/off-sheet panels."""
    candidates: list[SchRectItem] = []
    seen_keys: set[tuple[int, int, int, int]] = set()
    for r in (*sh.rects, *sh.poly_rects):
        if r.x2 > sh.width + 25.0 or r.x1 >= sh.width - 10.0:
            continue
        if not _is_dashed_stroke(r.stroke_style) or not _is_dark_neutral_stroke(r.stroke_color):
            continue
        if r.x1 <= 15.0 and r.x2 >= sh.width - 15.0 and r.y1 <= 15.0 and r.y2 >= sh.height - 15.0:
            continue
        if (r.x2 - r.x1) < 40.0 or (r.y2 - r.y1) < 40.0:
            continue
        key = (round(r.x1 / 2.0), round(r.y1 / 2.0), round(r.x2 / 2.0), round(r.y2 / 2.0))
        if key in seen_keys:
            continue
        seen_keys.add(key)
        candidates.append(r)

    out: list[tuple[SchRectItem, str]] = []
    for fr in candidates:
        enclosed_texts = [
            t
            for t in sh.texts
            if fr.x1 - 5.0 <= t.x <= fr.x2 + 5.0 and fr.y1 - 5.0 <= t.y <= fr.y2 + 5.0 and t.text.strip()
        ]
        # Exclude any off-sheet/PCB layout callout box placed inside/near right margin
        if any(OFFSHEET_TAG in t.text for t in enclosed_texts):
            continue
        purple_headers = [t for t in enclosed_texts if t.color.upper() == "#AA00AA"]
        if purple_headers:
            title_item = max(purple_headers, key=lambda t: (t.y, t.font_size, -t.x))
            box_title = title_item.text.strip()
        elif enclosed_texts:
            upper_texts = [t for t in enclosed_texts if t.y >= fr.y1 + 0.55 * (fr.y2 - fr.y1)]
            pool = upper_texts or enclosed_texts
            title_item = max(pool, key=lambda t: (t.bold, t.font_size, t.y, -t.x))
            box_title = title_item.text.strip()
        else:
            box_title = f"Box({fr.x1:.0f},{fr.y1:.0f},{fr.x2:.0f},{fr.y2:.0f})"
        out.append((fr, box_title))
    return out


def _seg_intersect_pt(
    ax1: float, ay1: float, ax2: float, ay2: float,
    bx1: float, by1: float, bx2: float, by2: float,
) -> tuple[float, float] | None:
    """Return strict interior intersection point of segment A and segment B, or None."""
    dax, day = ax2 - ax1, ay2 - ay1
    dbx, dby = bx2 - bx1, by2 - by1
    denom = dax * dby - day * dbx
    if abs(denom) < 1e-6:
        return None
    t = ((bx1 - ax1) * dby - (by1 - ay1) * dbx) / denom
    u = ((bx1 - ax1) * day - (by1 - ay1) * dax) / denom
    if 0.0 < t < 1.0 and 0.0 < u < 1.0:
        ix = ax1 + t * dax
        iy = ay1 + t * day
        # Require at least 1.0 sheet unit away from endpoints on both segments
        if (
            math.hypot(ix - ax1, iy - ay1) > 1.0
            and math.hypot(ix - ax2, iy - ay2) > 1.0
            and math.hypot(ix - bx1, iy - by1) > 1.0
            and math.hypot(ix - bx2, iy - by2) > 1.0
        ):
            return (round(ix, 2), round(iy, 2))
    return None


def _audit_wire_module_border_piercing(
    sh: ParsedSchSheet,
    module_boxes: list[tuple[SchRectItem, str]],
) -> list[dict[str, Any]]:
    """G_SCH18: Detect electrical wires piercing black dashed functional module box borders."""
    if not module_boxes or not sh.wires:
        return []

    lg_segs: dict[str, list[tuple[float, float, float, float]]] = defaultdict(list)
    lg_total_len: dict[str, float] = defaultdict(float)
    for lg, x1, y1, x2, y2 in sh.wires:
        seg_len = math.hypot(x2 - x1, y2 - y1)
        if seg_len < 0.1:
            continue
        lg_segs[lg].append((x1, y1, x2, y2))
        lg_total_len[lg] += seg_len

    suggestion = "若属同一信号链请合并进同一分区框；若属跨模块信号请改用同页语义网络标签解耦"
    findings: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, int, int]] = set()

    for fr, box_title in module_boxes:
        box_rect = [round(fr.x1, 1), round(fr.y1, 1), round(fr.x2, 1), round(fr.y2, 1)]
        edges = (
            ("left", fr.x1, fr.y1, fr.x1, fr.y2),
            ("right", fr.x2, fr.y1, fr.x2, fr.y2),
            ("bottom", fr.x1, fr.y1, fr.x2, fr.y1),
            ("top", fr.x1, fr.y2, fr.x2, fr.y2),
        )
        for lg, segs in lg_segs.items():
            net_name = sh.wire_net_names.get(lg) or lg[:12]
            total_len = round(lg_total_len[lg], 1)
            direct_hit = False
            for x1, y1, x2, y2 in segs:
                seg_len = round(math.hypot(x2 - x1, y2 - y1), 1)
                if abs(y1 - y2) <= 0.05:
                    y = 0.5 * (y1 + y2)
                    xlo, xhi = min(x1, x2), max(x1, x2)
                    if fr.y1 + 1.0 < y < fr.y2 - 1.0:
                        for edge_name, ex in (("left", fr.x1), ("right", fr.x2)):
                            if xlo + 1.0 < ex < xhi - 1.0:
                                direct_hit = True
                                k = (lg, fr.rect_id, edge_name, round(ex), round(y))
                                if k not in seen:
                                    seen.add(k)
                                    findings.append(
                                        {
                                            "sheet": sh.title,
                                            "net": net_name,
                                            "box_title": box_title,
                                            "box_rect": box_rect,
                                            "edge": edge_name,
                                            "crossing_xy": [round(ex, 2), round(y, 2)],
                                            "segment_length": seg_len,
                                            "wire_length": total_len,
                                            "suggestion": suggestion,
                                        }
                                    )
                elif abs(x1 - x2) <= 0.05:
                    x = 0.5 * (x1 + x2)
                    ylo, yhi = min(y1, y2), max(y1, y2)
                    if fr.x1 + 1.0 < x < fr.x2 - 1.0:
                        for edge_name, ey in (("bottom", fr.y1), ("top", fr.y2)):
                            if ylo + 1.0 < ey < yhi - 1.0:
                                direct_hit = True
                                k = (lg, fr.rect_id, edge_name, round(x), round(ey))
                                if k not in seen:
                                    seen.add(k)
                                    findings.append(
                                        {
                                            "sheet": sh.title,
                                            "net": net_name,
                                            "box_title": box_title,
                                            "box_rect": box_rect,
                                            "edge": edge_name,
                                            "crossing_xy": [round(x, 2), round(ey, 2)],
                                            "segment_length": seg_len,
                                            "wire_length": total_len,
                                            "suggestion": suggestion,
                                        }
                                    )
                else:
                    for edge_name, ex1, ey1, ex2, ey2 in edges:
                        ipt = _seg_intersect_pt(x1, y1, x2, y2, ex1, ey1, ex2, ey2)
                        if ipt is not None:
                            direct_hit = True
                            k = (lg, fr.rect_id, edge_name, round(ipt[0]), round(ipt[1]))
                            if k not in seen:
                                seen.add(k)
                                findings.append(
                                    {
                                        "sheet": sh.title,
                                        "net": net_name,
                                        "box_title": box_title,
                                        "box_rect": box_rect,
                                        "edge": edge_name,
                                        "crossing_xy": [ipt[0], ipt[1]],
                                        "segment_length": seg_len,
                                        "wire_length": total_len,
                                        "suggestion": suggestion,
                                    }
                                )

            # Also catch wires that bend right ON a dashed border (e.g. exiting at x=fr.x2 and turning down)
            if not direct_hit:
                has_inside = False
                has_outside = False
                border_pts: list[tuple[str, float, float, float]] = []
                for x1, y1, x2, y2 in segs:
                    seg_len = round(math.hypot(x2 - x1, y2 - y1), 1)
                    for px, py in ((x1, y1), (x2, y2)):
                        if fr.x1 + 2.0 < px < fr.x2 - 2.0 and fr.y1 + 2.0 < py < fr.y2 - 2.0:
                            has_inside = True
                        elif px < fr.x1 - 2.0 or px > fr.x2 + 2.0 or py < fr.y1 - 2.0 or py > fr.y2 + 2.0:
                            has_outside = True
                        else:
                            if abs(px - fr.x1) <= 1.5 and fr.y1 <= py <= fr.y2:
                                border_pts.append(("left", px, py, seg_len))
                            elif abs(px - fr.x2) <= 1.5 and fr.y1 <= py <= fr.y2:
                                border_pts.append(("right", px, py, seg_len))
                            elif abs(py - fr.y1) <= 1.5 and fr.x1 <= px <= fr.x2:
                                border_pts.append(("bottom", px, py, seg_len))
                            elif abs(py - fr.y2) <= 1.5 and fr.x1 <= px <= fr.x2:
                                border_pts.append(("top", px, py, seg_len))
                if has_inside and has_outside and border_pts:
                    edge_name, bx, by, slen = border_pts[0]
                    k = (lg, fr.rect_id, edge_name, round(bx), round(by))
                    if k not in seen:
                        seen.add(k)
                        findings.append(
                            {
                                "sheet": sh.title,
                                "net": net_name,
                                "box_title": box_title,
                                "box_rect": box_rect,
                                "edge": edge_name,
                                "crossing_xy": [round(bx, 2), round(by, 2)],
                                "segment_length": slen,
                                "wire_length": total_len,
                                "suggestion": suggestion,
                            }
                        )
    return findings


def _audit_wire_crossings_and_wrap_loops(
    sh: ParsedSchSheet,
    *,
    min_wrap_layers: int = 3,
) -> tuple[int, list[dict[str, Any]], list[dict[str, Any]]]:
    """G_SCH19: Count non-junction wire-wire crossings and detect >=min_wrap_layers concentric wrap-around loops around ICs/connectors/ESDs."""
    h_segs: list[tuple[str, float, float, float]] = []
    v_segs: list[tuple[str, float, float, float]] = []
    lg_segs: dict[str, list[tuple[float, float, float, float]]] = defaultdict(list)

    for lg, wx1, wy1, wx2, wy2 in sh.wires:
        lg_segs[lg].append((wx1, wy1, wx2, wy2))
        if abs(wy1 - wy2) < 0.05 and abs(wx1 - wx2) >= 0.05:
            h_segs.append((lg, wy1, min(wx1, wx2), max(wx1, wx2)))
        elif abs(wx1 - wx2) < 0.05 and abs(wy1 - wy2) >= 0.05:
            v_segs.append((lg, wx1, min(wy1, wy2), max(wy1, wy2)))

    non_junction_crossings = 0
    crossing_samples: list[dict[str, Any]] = []
    for lg_h, hy, hx1, hx2 in h_segs:
        for lg_v, vx, vy1, vy2 in v_segs:
            if lg_h == lg_v:
                continue
            if (hx1 + 1.0 < vx < hx2 - 1.0) and (vy1 + 1.0 < hy < vy2 - 1.0):
                if (round(vx), round(hy)) in sh.junctions:
                    continue
                non_junction_crossings += 1
                if len(crossing_samples) < 30:
                    crossing_samples.append(
                        {
                            "xy": [round(vx, 2), round(hy, 2)],
                            "h_net": sh.wire_net_names.get(lg_h) or lg_h[:12],
                            "v_net": sh.wire_net_names.get(lg_v) or lg_v[:12],
                        }
                    )

    # Pre-merge horizontal and vertical spans per lineGroup for concentric wrap-loop detection
    lg_h_spans: dict[str, dict[float, tuple[float, float]]] = {}
    lg_v_spans: dict[str, dict[float, tuple[float, float]]] = {}
    lg_has_v: dict[str, bool] = {}
    lg_has_h: dict[str, bool] = {}
    for lg, segs in lg_segs.items():
        hs: dict[float, list[tuple[float, float]]] = defaultdict(list)
        vs: dict[float, list[tuple[float, float]]] = defaultdict(list)
        for x1, y1, x2, y2 in segs:
            if abs(y1 - y2) <= 0.1 and abs(x1 - x2) >= 1.0:
                hs[round(0.5 * (y1 + y2), 1)].append((min(x1, x2), max(x1, x2)))
            elif abs(x1 - x2) <= 0.1 and abs(y1 - y2) >= 1.0:
                vs[round(0.5 * (x1 + x2), 1)].append((min(y1, y2), max(y1, y2)))
        lg_h_spans[lg] = {y: (min(a for a, _ in ivs), max(b for _, b in ivs)) for y, ivs in hs.items()}
        lg_v_spans[lg] = {x: (min(a for a, _ in ivs), max(b for _, b in ivs)) for x, ivs in vs.items()}
        lg_has_h[lg] = bool(hs)
        lg_has_v[lg] = bool(vs)

    wrap_loops: list[dict[str, Any]] = []
    parts = [c for c in sh.components if c.kind == "part" and len(c.pins) >= 4]
    for c in parts:
        bx1, by1, bx2, by2 = c.body_bbox or c.bbox
        bw = max(10.0, bx2 - bx1)
        bh = max(10.0, by2 - by1)
        halo = max(160.0, 1.3 * max(bw, bh))

        # Collect lineGroups electrically touching any pin of component `c`
        touched_lgs: set[str] = set()
        for _pn, _nm, px, py in c.pins:
            for lg, segs in lg_segs.items():
                if lg in touched_lgs:
                    continue
                for x1, y1, x2, y2 in segs:
                    if (abs(y1 - y2) <= 0.1 and abs(py - y1) <= 1.0 and min(x1, x2) - 1.0 <= px <= max(x1, x2) + 1.0) or (
                        abs(x1 - x2) <= 0.1 and abs(px - x1) <= 1.0 and min(y1, y2) - 1.0 <= py <= max(y1, y2) + 1.0
                    ):
                        touched_lgs.add(lg)
                        break

        above_layers: list[tuple[float, str]] = []
        below_layers: list[tuple[float, str]] = []
        left_layers: list[tuple[float, str]] = []
        right_layers: list[tuple[float, str]] = []

        for lg in touched_lgs:
            net_name = sh.wire_net_names.get(lg) or lg[:12]
            if _SCH_GND_NET_RE.match(net_name):
                continue
            if lg_has_v.get(lg):
                for hy, (xlo, xhi) in lg_h_spans.get(lg, {}).items():
                    if xlo <= bx1 + 2.0 and xhi >= bx2 - 2.0:
                        if by2 - 2.0 <= hy <= by2 + halo:
                            above_layers.append((hy, net_name))
                        elif by1 - halo <= hy <= by1 + 2.0:
                            below_layers.append((hy, net_name))
            if lg_has_h.get(lg):
                for vx, (ylo, yhi) in lg_v_spans.get(lg, {}).items():
                    if ylo <= by1 + 2.0 and yhi >= by2 - 2.0:
                        if bx1 - halo <= vx <= bx1 + 2.0:
                            left_layers.append((vx, net_name))
                        elif bx2 - 2.0 <= vx <= bx2 + halo:
                            right_layers.append((vx, net_name))

        n_above = len({y for y, _ in above_layers})
        n_below = len({y for y, _ in below_layers})
        n_left = len({x for x, _ in left_layers})
        n_right = len({x for x, _ in right_layers})
        tb_layers = n_above + n_below
        lr_layers = n_left + n_right
        if tb_layers >= min_wrap_layers or lr_layers >= min_wrap_layers:
            wrap_loops.append(
                {
                    "sheet": sh.title,
                    "designator": c.designator,
                    "mpn": c.mpn or c.value,
                    "pin_count": len(c.pins),
                    "bbox": [round(bx1, 1), round(by1, 1), round(bx2, 1), round(by2, 1)],
                    "anchor_xy": [round(0.5 * (bx1 + bx2), 1), round(0.5 * (by1 + by2), 1)],
                    "above_layers": n_above,
                    "below_layers": n_below,
                    "left_layers": n_left,
                    "right_layers": n_right,
                    "tb_layers": tb_layers,
                    "lr_layers": lr_layers,
                    "nets": sorted({n for _, n in (*above_layers, *below_layers, *left_layers, *right_layers)}),
                    "suggestion": "请改用顺引脚排序、符号镜像或左右分侧短线语义网络标签，避免围绕器件画多层大绕环",
                }
            )

    return non_junction_crossings, crossing_samples, wrap_loops


def audit_schematic_canvas(
    project_path: Path,
    *,
    strict_opc: bool = True,
    require_offsheet_panel: bool = False,
    strict_visual: bool = False,
    strict_craftsmanship: bool = False,
    max_wire_crossings_per_sheet: int = 12,
    min_wrap_loop_layers: int = 3,
) -> dict[str, Any]:
    """Run visual, structural & craftsmanship schematic canvas audit on `.eprj3` or `.epro2`.

    When `strict_visual=True` (enforced by default on cloud publish), ANY text overlap,
    wire-through-text hit, power/GND flag collision (`G_SCH9_FLAG_COLLISION`), intra-sheet
    OPC net-label soup (`G_SCH14`), GND/power OPC abuse (`G_SCH15`), generic placeholder
    passive values (`G_SCH16`), or blank/unstandardized bare-RECT symbols (`G_SCH17`)
    escalates to a hard error so an imperfect schematic cannot be delivered.

    Craftsmanship gates (`G_SCH18_WIRE_CROSSES_MODULE_BORDER` and
    `G_SCH19_WIRE_CROSSING_AND_LOOP_CLUTTER`) are always reported structurally under
    `summary.schematic_craftsmanship` and as `warnings` by default; pass
    `strict_craftsmanship=True` (`--strict-craftsmanship`) to escalate them to hard blockers.
    """
    docs = load_project_docs(project_path)
    sym_docs = {d.uuid: d for d in docs if d.doc_type == "SYMBOL"}
    sheets = parse_schematics_from_docs(docs)
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    sheet_reports: list[dict[str, Any]] = []

    opc_net_sheets: dict[str, set[str]] = defaultdict(set)
    for _sh in sheets:
        for _c in _sh.components:
            if _c.kind == "opc":
                _nm = (_c.value or _c.designator or "").strip()
                if _nm:
                    opc_net_sheets[_nm].add(_sh.title)

    for sh in sheets:
        netports = [c for c in sh.components if c.kind == "netport"]
        opcs = [c for c in sh.components if c.kind == "opc"]
        parts = [c for c in sh.components if c.kind == "part"]
        in_sheet_dashed = [
            r for r in sh.rects if r.x2 <= sh.width + 25.0 and r.stroke_style in {"SHORT_DASH", "DOT_DASH", "DOT"}
        ]
        in_sheet_solid = [
            r for r in sh.rects
            if r.x2 <= sh.width + 25.0
            and r.stroke_style == "SOLID"
            and not (r.x1 <= 15.0 and r.x2 >= sh.width - 15.0 and r.y1 <= 15.0 and r.y2 >= sh.height - 15.0)
        ]
        in_sheet_bento = [*in_sheet_dashed, *in_sheet_solid]
        off_sheet_panels = [r for r in sh.rects if r.x1 >= sh.width + 15.0]
        red_callouts = [t for t in sh.texts if t.x >= sh.width + 15.0 and t.color.upper() in {"#D60000", "#CC0000", "#880044"}]

        if netports:
            target_list = errors if strict_opc else warnings
            target_list.append(
                {
                    "gate": "G_SCH1_NETPORT_STYLE",
                    "sheet": sh.title,
                    "msg": f"Sheet '{sh.title}' has {len(netports)} pentagon NetPort(s) ({[c.value for c in netports[:4]]}); standardize to `>>-` Off-Page-Connectors.",
                }
            )

        # G_SCH2: Text-vs-text collisions (free TEXTs + visible component labels from distinct owners)
        all_labels = [*sh.texts, *sh.attr_labels]
        text_collisions = 0
        visual_target = errors if strict_visual else warnings
        for i in range(len(all_labels)):
            la = all_labels[i]
            for j in range(i + 1, len(all_labels)):
                lb = all_labels[j]
                if la.owner_id == lb.owner_id:
                    continue
                ov = rect_overlap(la.bbox, lb.bbox, eps=2.2)
                if ov:
                    text_collisions += 1
                    if text_collisions <= 5:
                        visual_target.append(
                            {
                                "gate": "G_SCH2_TEXT_COLLISION",
                                "sheet": sh.title,
                                "msg": f"Text overlap {ov} on '{sh.title}': {la.owner_desc}='{la.text[:24]}' vs {lb.owner_desc}='{lb.text[:24]}'",
                            }
                        )

        # G_SCH3: Wire-through-label collisions (free TEXTs + visible component/terminal ATTR labels)
        wire_hits = 0
        attr_wire_hits = 0
        for _wid, x1, y1, x2, y2 in sh.wires:
            for lb in sh.texts:
                if seg_crosses_rect(x1, y1, x2, y2, lb.bbox, margin=1.2):
                    wire_hits += 1
                    if wire_hits <= 4:
                        visual_target.append(
                            {
                                "gate": "G_SCH3_WIRE_THROUGH_TEXT",
                                "sheet": sh.title,
                                "msg": f"Wire ({x1:.0f},{y1:.0f})->({x2:.0f},{y2:.0f}) crosses text '{lb.text[:28]}' on '{sh.title}'",
                            }
                        )
            for lb in sh.attr_labels:
                if seg_crosses_rect(x1, y1, x2, y2, lb.bbox, margin=1.0):
                    attr_wire_hits += 1
                    if attr_wire_hits <= 5:
                        warnings.append(
                            {
                                "gate": "G_SCH3B_WIRE_THROUGH_ATTR",
                                "sheet": sh.title,
                                "msg": f"Wire ({x1:.0f},{y1:.0f})->({x2:.0f},{y2:.0f}) crosses label {lb.owner_desc}='{lb.text[:24]}' on '{sh.title}'",
                            }
                        )

        # G_SCH4: Long note text centered alignment drift check (`setState_Content` trap!)
        align_drifts = 0
        for t in sh.texts:
            if len(t.text) >= 22 and "CENTER" in t.align.upper():
                align_drifts += 1
                warnings.append(
                    {
                        "gate": "G_SCH4_TEXT_ALIGN_DRIFT",
                        "sheet": sh.title,
                        "msg": f"Long note '{t.text[:28]}...' uses align='{t.align}'; lock to 'LEFT_TOP' to prevent multi-column centering collisions.",
                    }
                )

        # G_SCH5: Bento frame border crossing check (parts intersecting frame border rather than cleanly inside/outside)
        frame_crossings = 0
        for fr in in_sheet_bento:
            fbox = (fr.x1, fr.y1, fr.x2, fr.y2)
            for pt in parts:
                pb = pt.bbox
                ov = rect_overlap(pb, fbox, eps=1.0)
                strictly_inside = pb[0] >= fr.x1 + 2.0 and pb[1] >= fr.y1 + 2.0 and pb[2] <= fr.x2 - 2.0 and pb[3] <= fr.y2 - 2.0
                if ov and not strictly_inside:
                    frame_crossings += 1
                    errors.append(
                        {
                            "gate": "G_SCH5_BENTO_FRAME_OVERFLOW",
                            "sheet": sh.title,
                            "msg": f"Part '{pt.designator}' bbox={pb} straddles Bento frame ({fr.x1:.0f},{fr.y1:.0f},{fr.x2:.0f},{fr.y2:.0f}) on '{sh.title}'!",
                        }
                    )

        # G_SCH7: Symbol body vs symbol body overlap (HARD ERROR)
        sym_overlaps = 0
        for i in range(len(parts)):
            pa = parts[i]
            for j in range(i + 1, len(parts)):
                pb = parts[j]
                ov = rect_overlap(pa.bbox, pb.bbox, eps=1.5)
                if ov:
                    sym_overlaps += 1
                    if sym_overlaps <= 6:
                        errors.append(
                            {
                                "gate": "G_SCH7_SYMBOL_OVERLAP",
                                "sheet": sh.title,
                                "msg": f"Symbol overlap {ov} on '{sh.title}': {pa.designator} vs {pb.designator}",
                            }
                        )

        # G_SCH8: Off-Page Connector / NetPort label overlapping any IC/component symbol body (HARD ERROR)
        port_ids = {c.comp_id for c in (*opcs, *netports)}
        port_body_hits = 0
        for lb in sh.attr_labels:
            if lb.owner_id not in port_ids:
                continue
            for pt in parts:
                ov = rect_overlap(lb.bbox, pt.bbox, eps=2.0)
                if ov:
                    port_body_hits += 1
                    if port_body_hits <= 6:
                        errors.append(
                            {
                                "gate": "G_SCH8_PORT_BODY_OVERLAP",
                                "sheet": sh.title,
                                "msg": f"OPC label '{lb.text}' overlaps symbol body '{pt.designator}' {ov} on '{sh.title}'",
                            }
                        )

        # G_SCH9: Power/GND flag-vs-flag piling & flag-vs-component body collision check
        pwr_flags = [c for c in sh.components if c.kind == "power"]
        flag_collisions = 0
        for i in range(len(pwr_flags)):
            fa = pwr_flags[i]
            for j in range(i + 1, len(pwr_flags)):
                fb = pwr_flags[j]
                if math.hypot(fa.x - fb.x, fa.y - fb.y) < 15.0:
                    flag_collisions += 1
                    if flag_collisions <= 6:
                        visual_target.append(
                            {
                                "gate": "G_SCH9_FLAG_COLLISION",
                                "sheet": sh.title,
                                "msg": f"Flag overlap on '{sh.title}': {fa.value}@({fa.x:.0f},{fa.y:.0f}) vs {fb.value}@({fb.x:.0f},{fb.y:.0f})",
                            }
                        )
        for fl in pwr_flags:
            fu = fl.value.upper()
            is_gnd_fl = fl.flag_kind == "down" if fl.flag_kind else any(k in fu for k in ("GND", "VSS", "EARTH", "PE"))
            fbox = (fl.x - 10.0, fl.y - 18.0, fl.x + 10.0, fl.y) if is_gnd_fl else (fl.x - 8.0, fl.y, fl.x + 8.0, fl.y + 14.0)
            for pt in parts:
                pb = (pt.bbox[0] + 2.0, pt.bbox[1] + 2.0, pt.bbox[2] - 2.0, pt.bbox[3] - 2.0)
                if pb[0] < pb[2] and pb[1] < pb[3]:
                    ov = rect_overlap(fbox, pb, eps=1.0)
                    if ov:
                        flag_collisions += 1
                        if flag_collisions <= 6:
                            visual_target.append(
                                {
                                    "gate": "G_SCH9_FLAG_COLLISION",
                                    "sheet": sh.title,
                                    "msg": f"Flag '{fl.value}'@({fl.x:.0f},{fl.y:.0f}) overlaps component '{pt.designator}' body {ov} on '{sh.title}'",
                                }
                            )
            # Also catch foreign wires slicing directly through a power/GND flag symbol body!
            for _wid, wx1, wy1, wx2, wy2 in sh.wires:
                if math.hypot(wx1 - fl.x, wy1 - fl.y) <= 1.5 or math.hypot(wx2 - fl.x, wy2 - fl.y) <= 1.5:
                    continue
                if seg_crosses_rect(wx1, wy1, wx2, wy2, fbox, margin=0.5):
                    flag_collisions += 1
                    if flag_collisions <= 6:
                        visual_target.append(
                            {
                                "gate": "G_SCH9_FLAG_COLLISION",
                                "sheet": sh.title,
                                "msg": f"Flag '{fl.value}'@({fl.x:.0f},{fl.y:.0f}) overlaps foreign wire ({wx1:.0f},{wy1:.0f})->({wx2:.0f},{wy2:.0f}) on '{sh.title}'",
                            }
                        )

        # G_SCH10: Orthogonal wire crossing telemetry & hard pin-zone wire crossing check (<=20-pin parts)
        h_segs: list[tuple[str, float, float, float]] = []
        v_segs: list[tuple[str, float, float, float]] = []
        for lg_id, wx1, wy1, wx2, wy2 in sh.wires:
            if abs(wy1 - wy2) < 0.05 and abs(wx1 - wx2) >= 0.05:
                h_segs.append((lg_id, wy1, min(wx1, wx2), max(wx1, wx2)))
            elif abs(wx1 - wx2) < 0.05 and abs(wy1 - wy2) >= 0.05:
                v_segs.append((lg_id, wx1, min(wy1, wy2), max(wy1, wy2)))
        small_parts = [pt for pt in parts if len(pt.pins) <= 20]
        wire_crossings = 0
        pin_zone_wire_crossings = 0
        for lg_h, hy, hx1, hx2 in h_segs:
            for lg_v, vx, vy1, vy2 in v_segs:
                if lg_h == lg_v:
                    continue
                if (hx1 + 1.0 < vx < hx2 - 1.0) and (vy1 + 1.0 < hy < vy2 - 1.0):
                    wire_crossings += 1
                    near_pt = next(
                        (
                            pt for pt in small_parts
                            if (pt.bbox[0] - 45.0 <= vx <= pt.bbox[2] + 45.0)
                            and (pt.bbox[1] - 45.0 <= hy <= pt.bbox[3] + 45.0)
                        ),
                        None,
                    )
                    if near_pt is not None:
                        pin_zone_wire_crossings += 1
                        if pin_zone_wire_crossings <= 6:
                            visual_target.append(
                                {
                                    "gate": "G_SCH10_PIN_ZONE_WIRE_CROSSING",
                                    "sheet": sh.title,
                                    "msg": f"Wire crossing at ({vx:.0f},{hy:.0f}) inside pin zone of '{near_pt.designator}' on '{sh.title}'",
                                }
                            )

        # G_SCH11: Wire slicing through PORT chevron, POWER/GND symbol, or non-endpoint COMPONENT body
        wire_through_symbol_hits = 0
        opc_chevrons: list[tuple[SchComponentItem, tuple[float, float, float, float]]] = []
        for oc in (*opcs, *netports):
            if oc.body_bbox is not None:
                # Exact rotated PART.BBOX of the OPC chevron + its pin stem (1.0..15.5 mil from anchor),
                # leaving only the pin tip at (oc.x, oc.y) open so the owning wire connects cleanly.
                ox0, oy0, ox1, oy1 = oc.body_bbox
                if ox1 <= oc.x + 0.5:
                    cbox = (min(ox0, oc.x - 15.0), min(oy0, oc.y - 4.5), oc.x - 1.0, max(oy1, oc.y + 4.5))
                elif ox0 >= oc.x - 0.5:
                    cbox = (oc.x + 1.0, min(oy0, oc.y - 4.5), max(ox1, oc.x + 15.0), max(oy1, oc.y + 4.5))
                else:
                    cbox = (ox0, oy0, ox1, oy1)
            else:
                rot_o = int(round(oc.rotation)) % 360
                if rot_o == 180:
                    cbox = (oc.x - 15.0, oc.y - 4.5, oc.x - 1.0, oc.y + 4.5)
                else:
                    cbox = (oc.x + 1.0, oc.y - 4.5, oc.x + 15.0, oc.y + 4.5)
            opc_chevrons.append((oc, cbox))

        part_cores: list[tuple[SchComponentItem, tuple[float, float, float, float]]] = []
        for pt in parts:
            if pt.body_bbox is not None:
                bx0, by0, bx1, by1 = pt.body_bbox
                if bx1 - bx0 > 6.0 and by1 - by0 > 6.0:
                    part_cores.append((pt, (bx0 + 2.0, by0 + 2.0, bx1 - 2.0, by1 - 2.0)))
            elif len(pt.pins) == 2:
                (_, _, p1x, p1y), (_, _, p2x, p2y) = pt.pins[0], pt.pins[1]
                mcx, mcy = 0.5 * (p1x + p2x), 0.5 * (p1y + p2y)
                if abs(p1y - p2y) > abs(p1x - p2x) + 1.0:
                    ylo, yhi = min(p1y, p2y) + 4.0, max(p1y, p2y) - 4.0
                    if yhi > ylo + 2.0:
                        part_cores.append((pt, (mcx - 6.0, ylo, mcx + 6.0, yhi)))
                elif abs(p1x - p2x) > 1.0:
                    xlo, xhi = min(p1x, p2x) + 4.0, max(p1x, p2x) - 4.0
                    if xhi > xlo + 2.0:
                        part_cores.append((pt, (xlo, mcy - 6.0, xhi, mcy + 6.0)))

        for _wid, wx1, wy1, wx2, wy2 in sh.wires:
            for oc, cbox in opc_chevrons:
                if seg_crosses_rect(wx1, wy1, wx2, wy2, cbox, margin=0.2):
                    wire_through_symbol_hits += 1
                    if wire_through_symbol_hits <= 8:
                        visual_target.append(
                            {
                                "gate": "G_SCH11_WIRE_THROUGH_SYMBOL",
                                "sheet": sh.title,
                                "msg": f"Wire ({wx1:.0f},{wy1:.0f})->({wx2:.0f},{wy2:.0f}) slices PORT chevron '{oc.value}'@({oc.x:.0f},{oc.y:.0f}) on '{sh.title}'",
                            }
                        )
            for fl in pwr_flags:
                if fl.body_bbox is not None:
                    fx0, fy0, fx1, fy1 = fl.body_bbox
                    if fy1 <= fl.y + 0.5:
                        fcore = (fx0, fy0, fx1, min(fy1, fl.y - 1.5))
                    else:
                        fcore = (fx0, max(fy0, fl.y + 1.5), fx1, fy1)
                else:
                    fu = fl.value.upper()
                    is_gnd_fl = fl.flag_kind == "down" if fl.flag_kind else (fu in {"GND", "VSS", "AGND", "DGND", "PGND", "PE", "EARTH"} or fu.endswith(("_GND", "_VSS")))
                    fcore = (fl.x - 9.0, fl.y - 18.0, fl.x + 9.0, fl.y - 1.5) if is_gnd_fl else (fl.x - 5.0, fl.y + 1.5, fl.x + 5.0, fl.y + 10.5)
                if seg_crosses_rect(wx1, wy1, wx2, wy2, fcore, margin=0.2):
                    wire_through_symbol_hits += 1
                    if wire_through_symbol_hits <= 8:
                        visual_target.append(
                            {
                                "gate": "G_SCH11_WIRE_THROUGH_SYMBOL",
                                "sheet": sh.title,
                                "msg": f"Wire ({wx1:.0f},{wy1:.0f})->({wx2:.0f},{wy2:.0f}) slices flag symbol '{fl.value}'@({fl.x:.0f},{fl.y:.0f}) on '{sh.title}'",
                            }
                        )
            for pt, core in part_cores:
                if seg_crosses_rect(wx1, wy1, wx2, wy2, core, margin=0.2):
                    wire_through_symbol_hits += 1
                    if wire_through_symbol_hits <= 8:
                        visual_target.append(
                            {
                                "gate": "G_SCH11_WIRE_THROUGH_SYMBOL",
                                "sheet": sh.title,
                                "msg": f"Wire ({wx1:.0f},{wy1:.0f})->({wx2:.0f},{wy2:.0f}) cuts through component '{pt.designator}' body on '{sh.title}'",
                            }
                        )

        # G_SCH12: Dashed/Bento partition box border clipping (GND/power labels, block titles, or component labels)
        box_border_clips = 0
        comp_by_id_sh = {c.comp_id: c for c in sh.components}
        for fr in in_sheet_bento:
            fbox = (fr.x1, fr.y1, fr.x2, fr.y2)
            # 1) Block title (`#AA00AA`) must sit strictly BELOW top dashed border (>= 10 mil) and inside left/right
            for t in sh.texts:
                if t.color.upper() != "#AA00AA":
                    continue
                if fr.x1 - 10.0 <= t.x <= fr.x2 + 10.0 and fr.y1 <= t.y <= fr.y2 + 10.0:
                    if t.bbox[3] > fr.y2 - 10.0 or t.bbox[0] < fr.x1 + 6.0 or t.bbox[2] > fr.x2 - 2.0:
                        box_border_clips += 1
                        if box_border_clips <= 8:
                            visual_target.append(
                                {
                                    "gate": "G_SCH12_BOX_BORDER_CLIP",
                                    "sheet": sh.title,
                                    "msg": f"Block title '{t.text}' bbox={t.bbox} clips Bento border ({fr.x1:.0f},{fr.y1:.0f},{fr.x2:.0f},{fr.y2:.0f}) on '{sh.title}'",
                                }
                            )
            # 2) Power/GND flag labels belonging to this box must sit strictly inside border (never cut by dashed line!)
            for lb in sh.attr_labels:
                owner = comp_by_id_sh.get(lb.owner_id)
                if owner is None or owner.kind != "power":
                    continue
                if not (fr.x1 - 2.0 <= owner.x <= fr.x2 + 2.0 and fr.y1 - 2.0 <= owner.y <= fr.y2 + 2.0):
                    continue
                if lb.bbox[0] < fr.x1 + 1.0 or lb.bbox[1] < fr.y1 + 1.0 or lb.bbox[2] > fr.x2 - 1.0 or lb.bbox[3] > fr.y2 - 1.0:
                    box_border_clips += 1
                    if box_border_clips <= 8:
                        visual_target.append(
                            {
                                "gate": "G_SCH12_BOX_BORDER_CLIP",
                                "sheet": sh.title,
                                "msg": f"Flag label '{lb.text}' bbox={lb.bbox} clips Bento border ({fr.x1:.0f},{fr.y1:.0f},{fr.x2:.0f},{fr.y2:.0f}) on '{sh.title}'",
                            }
                        )
            # 3) Component visible labels belonging to parts inside this box must not straddle box border
            for lb in sh.attr_labels:
                owner = comp_by_id_sh.get(lb.owner_id)
                if owner is None or owner.kind != "part":
                    continue
                if not (fr.x1 + 2.0 <= owner.x <= fr.x2 - 2.0 and fr.y1 + 2.0 <= owner.y <= fr.y2 - 2.0):
                    continue
                if rect_overlap(lb.bbox, fbox, eps=0.5) and (
                    lb.bbox[0] < fr.x1 - 0.5 or lb.bbox[1] < fr.y1 - 0.5 or lb.bbox[2] > fr.x2 + 0.5 or lb.bbox[3] > fr.y2 + 0.5
                ):
                    box_border_clips += 1
                    if box_border_clips <= 8:
                        visual_target.append(
                            {
                                "gate": "G_SCH12_BOX_BORDER_CLIP",
                                "sheet": sh.title,
                                "msg": f"Component label {lb.owner_desc}='{lb.text[:24]}' bbox={lb.bbox} clips Bento border ({fr.x1:.0f},{fr.y1:.0f},{fr.x2:.0f},{fr.y2:.0f}) on '{sh.title}'",
                            }
                        )

        # G_SCH13: Drawing frame title-block keepout collision check (hard error on standard A4/A3 & strict_visual; always blocks delivery_ready)
        title_block_overlaps = 0
        if sh.title_block_bbox is not None:
            tb = sh.title_block_bbox
            is_std_a4_a3 = (1100.0 <= sh.width <= 1700.0) and (750.0 <= sh.height <= 1200.0)
            tb_target = errors if (is_std_a4_a3 or strict_visual) else warnings
            for pt in parts:
                pin_inside = any(
                    (tb[0] + 1.0 < px < tb[2] - 1.0 and tb[1] + 1.0 < py < tb[3] - 1.0)
                    for _pnum, _pname, px, py in pt.pins
                )
                ov = rect_overlap(pt.bbox, tb, eps=1.0)
                if ov or pin_inside:
                    title_block_overlaps += 1
                    if title_block_overlaps <= 8:
                        tb_target.append(
                            {
                                "gate": "G_SCH13_TITLE_BLOCK_OVERLAP",
                                "sheet": sh.title,
                                "msg": f"Component '{pt.designator}' overlaps title block keepout {tb} on '{sh.title}'",
                            }
                        )
            for term in (*pwr_flags, *opcs, *netports):
                tbb = term.body_bbox or term.bbox
                if rect_overlap(tbb, tb, eps=1.0):
                    title_block_overlaps += 1
                    if title_block_overlaps <= 8:
                        tb_target.append(
                            {
                                "gate": "G_SCH13_TITLE_BLOCK_OVERLAP",
                                "sheet": sh.title,
                                "msg": f"Terminal '{term.value}'@({term.x:.0f},{term.y:.0f}) overlaps title block keepout {tb} on '{sh.title}'",
                            }
                        )
            for fr in in_sheet_bento:
                if rect_overlap((fr.x1, fr.y1, fr.x2, fr.y2), tb, eps=1.0):
                    title_block_overlaps += 1
                    if title_block_overlaps <= 8:
                        tb_target.append(
                            {
                                "gate": "G_SCH13_TITLE_BLOCK_OVERLAP",
                                "sheet": sh.title,
                                "msg": f"Bento frame ({fr.x1:.0f},{fr.y1:.0f},{fr.x2:.0f},{fr.y2:.0f}) overlaps title block keepout {tb} on '{sh.title}'",
                            }
                        )
            for t in sh.texts:
                if rect_overlap(t.bbox, tb, eps=1.0):
                    title_block_overlaps += 1
                    if title_block_overlaps <= 8:
                        tb_target.append(
                            {
                                "gate": "G_SCH13_TITLE_BLOCK_OVERLAP",
                                "sheet": sh.title,
                                "msg": f"Text '{t.text[:28]}' bbox={t.bbox} overlaps title block keepout {tb} on '{sh.title}'",
                            }
                        )

        # G_SCH14: Intra-sheet OPC "net-label soup" & micro-stub wire anti-cheat check
        direct_part_links, stub_wires = _count_direct_part_wire_links(sh)
        opc_names_list = [((c.value or c.designator or "").strip()) for c in opcs if (c.value or c.designator or "").strip()]
        # Assign each OPC to its smallest enclosing Bento frame so legal cross-box OPC handoffs
        # between distinct Bento modules on a multi-block sheet are never falsely flagged.
        same_box_opc_counts: dict[tuple[int, str], int] = Counter()
        for _oc in opcs:
            _nm = (_oc.value or _oc.designator or "").strip()
            if not _nm:
                continue
            _box_idx = -1
            _best_area = float("inf")
            for _bi, _fr in enumerate(in_sheet_bento):
                if _fr.x1 - 5.0 <= _oc.x <= _fr.x2 + 5.0 and _fr.y1 - 5.0 <= _oc.y <= _fr.y2 + 5.0:
                    _area = max(0.0, (_fr.x2 - _fr.x1) * (_fr.y2 - _fr.y1))
                    if _area < _best_area:
                        _best_area = _area
                        _box_idx = _bi
            same_box_opc_counts[(_box_idx, _nm)] += 1
        intra_box_dup_nets = sorted(
            {
                nm
                for (_bi, nm), cnt in same_box_opc_counts.items()
                if cnt >= 2 and len(opc_net_sheets.get(nm, set())) == 1
            }
        )
        intra_sheet_opc_soup_hits = 0
        soup_target = errors if (strict_opc or strict_visual) else warnings
        if (
            len(parts) >= 4
            and len(opcs) >= 4
            and direct_part_links == 0
            and (len(in_sheet_bento) <= 1 or len(parts) >= 10 or stub_wires > 0)
        ):
            intra_sheet_opc_soup_hits += 1
            soup_target.append(
                {
                    "gate": "G_SCH14_INTRA_SHEET_OPC_SOUP",
                    "sheet": sh.title,
                    "msg": (
                        f"Sheet '{sh.title}' has {len(parts)} parts and {len(opcs)} OPCs but 0 direct "
                        f"part-to-part wire connections (net-label soup); wire same-sheet circuitry with orthogonal wires."
                    ),
                }
            )
        if len(intra_box_dup_nets) >= 3 and (
            (
                len(in_sheet_bento) <= 1
                and (direct_part_links <= len(intra_box_dup_nets) or len(intra_box_dup_nets) >= 6)
            )
            or len(intra_box_dup_nets) >= 8
            or stub_wires > 0
        ):
            intra_sheet_opc_soup_hits += len(intra_box_dup_nets)
            soup_target.append(
                {
                    "gate": "G_SCH14_INTRA_SHEET_OPC_SOUP",
                    "sheet": sh.title,
                    "msg": (
                        f"Sheet '{sh.title}' uses repeated OPC ports inside the same Bento frame on "
                        f"{len(intra_box_dup_nets)} single-sheet-only net(s) ({intra_box_dup_nets[:6]}); "
                        f"wire components inside a module directly instead of net-label soup."
                    ),
                }
            )
        if stub_wires >= 4 and len(sh.wires) > 0 and (stub_wires / len(sh.wires)) >= 0.5:
            intra_sheet_opc_soup_hits += 1
            soup_target.append(
                {
                    "gate": "G_SCH14_INTRA_SHEET_OPC_SOUP",
                    "sheet": sh.title,
                    "msg": (
                        f"Sheet '{sh.title}' has {stub_wires}/{len(sh.wires)} micro-stub wires (<=2.5 sheet units), "
                        f"causing NETOBJECTONGRID warnings and disconnected net-label soup; use grid-aligned >=10-unit orthogonal wires."
                    ),
                }
            )

        # G_SCH15: Ground / power-rail OPC abuse (must use native GND/POWER flag symbols, never OPC chevrons for GND)
        gnd_opc_names = [nm for nm in opc_names_list if _SCH_GND_NET_RE.match(nm)]
        pwr_opc_names = [nm for nm in opc_names_list if _SCH_PWR_RAIL_RE.match(nm)]
        power_rail_opc_abuse_hits = 0
        if gnd_opc_names:
            power_rail_opc_abuse_hits += len(gnd_opc_names)
            soup_target.append(
                {
                    "gate": "G_SCH15_POWER_RAIL_OPC_ABUSE",
                    "sheet": sh.title,
                    "msg": (
                        f"Sheet '{sh.title}' uses {len(gnd_opc_names)} OPC port(s) for ground net(s) "
                        f"({sorted(set(gnd_opc_names))[:4]}); ground nets must use native GND flag symbols (`sch.flags`)."
                    ),
                }
            )
        if len(parts) >= 4 and len(pwr_flags) == 0 and len(pwr_opc_names) >= 3:
            power_rail_opc_abuse_hits += len(pwr_opc_names)
            soup_target.append(
                {
                    "gate": "G_SCH15_POWER_RAIL_OPC_ABUSE",
                    "sheet": sh.title,
                    "msg": (
                        f"Sheet '{sh.title}' has 0 native power/GND flags while placing {len(pwr_opc_names)} "
                        f"power-rail OPC(s) ({sorted(set(pwr_opc_names))[:5]}); use `sch.flags` for power rails."
                    ),
                }
            )

        # G_SCH16: Generic placeholder values ('RES'/'CAP'/'IND'/'DIODE') on passive components
        labels_by_owner: dict[str, list[str]] = defaultdict(list)
        for lb in sh.attr_labels:
            if not lb.owner_desc.endswith(".Designator"):
                txt = lb.text.strip()
                if txt:
                    labels_by_owner[lb.owner_id].append(txt)
        generic_placeholder_refs: list[str] = []
        for pt in parts:
            if not _SCH_PASSIVE_REF_RE.match(pt.designator or ""):
                continue
            vis_vals = labels_by_owner.get(pt.comp_id, [])
            if vis_vals and all(v.upper() in _SCH_GENERIC_PASSIVE_VALS for v in vis_vals):
                generic_placeholder_refs.append(pt.designator)
        generic_placeholder_values = len(generic_placeholder_refs)
        if generic_placeholder_values >= 3:
            val_target = errors if strict_visual else warnings
            val_target.append(
                {
                    "gate": "G_SCH16_GENERIC_PLACEHOLDER_VALUES",
                    "sheet": sh.title,
                    "msg": (
                        f"Sheet '{sh.title}' has {generic_placeholder_values} passive(s) showing only generic "
                        f"class placeholders ({generic_placeholder_refs[:8]}); label real values (e.g. 10k, 100nF, 4.7uH)."
                    ),
                }
            )

        # G_SCH17: Blank unlabeled box or bare-RECT discrete symbol anti-regression gate
        blank_or_unstandardized_symbols = 0
        for pt in parts:
            g17_reason = _inspect_symbol_blank_or_unstandardized(pt, sym_docs.get(pt.symbol_uuid))
            if g17_reason is not None:
                blank_or_unstandardized_symbols += 1
                if blank_or_unstandardized_symbols <= 30:
                    visual_target.append(
                        {
                            "gate": "G_SCH17_BLANK_OR_UNSTANDARDIZED_SYMBOL",
                            "sheet": sh.title,
                            "designator": pt.designator,
                            "reason": g17_reason,
                            "msg": (
                                f"Part '{pt.designator}' ({pt.value or pt.mpn or 'unnamed'}) on '{sh.title}' "
                                f"uses a blank/unstandardized bare-RECT symbol ({g17_reason}); "
                                f"use real SYS_LIB (`ic`+`lcsc`+`--live`), standard discrete preset "
                                f"(FUSE/DIODE/LED/SWITCH/RES/CAP/IND), or visible pin-name/number block."
                            ),
                        }
                    )

        # G_SCH18: Electrical wire piercing black dashed functional module partition box border
        craft_target = errors if strict_craftsmanship else warnings
        module_boxes = _extract_module_boxes(sh)
        border_piercing_details = _audit_wire_module_border_piercing(sh, module_boxes)
        wire_border_crossings = len(border_piercing_details)
        wire_border_crossing_nets = sorted({str(item["net"]) for item in border_piercing_details})
        for idx_bp, bp in enumerate(border_piercing_details):
            if idx_bp >= 20:
                break
            craft_target.append(
                {
                    "gate": "G_SCH18_WIRE_CROSSES_MODULE_BORDER",
                    "sheet": sh.title,
                    "net": bp["net"],
                    "box_title": bp["box_title"],
                    "crossing_xy": bp["crossing_xy"],
                    "edge": bp["edge"],
                    "segment_length": bp["segment_length"],
                    "wire_length": bp["wire_length"],
                    "suggestion": bp["suggestion"],
                    "msg": (
                        f"Wire net '{bp['net']}' (len={bp['wire_length']:.0f}) pierces dashed module box "
                        f"'{bp['box_title']}' {bp['edge']} border at ({bp['crossing_xy'][0]:.0f},{bp['crossing_xy'][1]:.0f}) "
                        f"on '{sh.title}'. {bp['suggestion']}。"
                    ),
                }
            )

        # G_SCH19: Non-junction wire-wire crossings & >=3-layer concentric wrap-around loop balls
        non_junction_wire_crossings, wire_crossing_samples, component_wrap_loops = (
            _audit_wire_crossings_and_wrap_loops(sh, min_wrap_layers=min_wrap_loop_layers)
        )
        wire_crossing_excess = non_junction_wire_crossings > max_wire_crossings_per_sheet
        g_sch19_hits = (1 if wire_crossing_excess else 0) + len(component_wrap_loops)
        if wire_crossing_excess:
            craft_target.append(
                {
                    "gate": "G_SCH19_WIRE_CROSSING_AND_LOOP_CLUTTER",
                    "subkind": "excessive_non_junction_crossings",
                    "sheet": sh.title,
                    "crossing_count": non_junction_wire_crossings,
                    "threshold": max_wire_crossings_per_sheet,
                    "sample_crossings": wire_crossing_samples[:10],
                    "suggestion": "请改用顺引脚排序、符号镜像或同页短线语义网络标签，减少非节点实导线十字交叉",
                    "msg": (
                        f"Sheet '{sh.title}' has {non_junction_wire_crossings} non-junction wire-wire crossings "
                        f"(threshold <= {max_wire_crossings_per_sheet}); reorder pins, mirror symbols, or use short-stub semantic net labels."
                    ),
                }
            )
        for wl in component_wrap_loops:
            craft_target.append(
                {
                    "gate": "G_SCH19_WIRE_CROSSING_AND_LOOP_CLUTTER",
                    "subkind": "component_concentric_wrap_loops",
                    "sheet": sh.title,
                    "designator": wl["designator"],
                    "mpn": wl["mpn"],
                    "anchor_xy": wl["anchor_xy"],
                    "above_layers": wl["above_layers"],
                    "below_layers": wl["below_layers"],
                    "left_layers": wl["left_layers"],
                    "right_layers": wl["right_layers"],
                    "tb_layers": wl["tb_layers"],
                    "lr_layers": wl["lr_layers"],
                    "nets": wl["nets"],
                    "suggestion": wl["suggestion"],
                    "msg": (
                        f"Component '{wl['designator']}' ({wl['mpn']}) on '{sh.title}' is wrapped by concentric wire loops "
                        f"(above={wl['above_layers']}, below={wl['below_layers']}, left={wl['left_layers']}, right={wl['right_layers']}; "
                        f"nets={wl['nets'][:6]}); {wl['suggestion']}。"
                    ),
                }
            )

        # G_SCH6: Right-side off-sheet `#D60000` PCB layout callout panel
        if not off_sheet_panels or not red_callouts:
            target_list = errors if require_offsheet_panel else warnings
            target_list.append(
                {
                    "gate": "G_SCH6_OFFSHEET_LAYOUT_PANEL",
                    "sheet": sh.title,
                    "msg": f"Sheet '{sh.title}' missing right-side off-sheet (x > {sh.width:.0f}) #000000 dashed + #D60000 bold-red PCB layout guidance panel.",
                }
            )

        bento_area = sum(max(0.0, (r.x2 - r.x1) * (r.y2 - r.y1)) for r in in_sheet_bento)
        usable_area = max(1.0, (sh.width - 70.0) * (sh.height - 70.0) - 560.0 * 190.0)
        sheet_reports.append(
            {
                "sheet": sh.title,
                "uuid": sh.uuid,
                "size": f"{sh.size_name} ({sh.width:.0f}x{sh.height:.0f})",
                "parts": len(parts),
                "wires": len(sh.wires),
                "opcs": len(opcs),
                "netports": len(netports),
                "bento_frames": len(in_sheet_bento),
                "bento_solid_frames": len(in_sheet_solid),
                "bento_dashed_frames": len(in_sheet_dashed),
                "module_boxes_count": len(module_boxes),
                "canvas_fill_pct": round(min(100.0, 100.0 * bento_area / usable_area), 1),
                "offsheet_panels": len(off_sheet_panels),
                "red_callouts": len(red_callouts),
                "text_collisions": text_collisions,
                "wire_text_hits": wire_hits,
                "attr_wire_hits": attr_wire_hits,
                "flag_collisions": flag_collisions,
                "wire_crossings": wire_crossings,
                "wire_crossings_count": wire_crossings,
                "non_junction_wire_crossings": non_junction_wire_crossings,
                "non_junction_crossing_threshold": max_wire_crossings_per_sheet,
                "wire_crossing_excess": wire_crossing_excess,
                "wire_crossing_samples": wire_crossing_samples,
                "pin_zone_wire_crossings": pin_zone_wire_crossings,
                "wire_through_symbol_hits": wire_through_symbol_hits,
                "box_border_clips": box_border_clips,
                "title_block_overlaps": title_block_overlaps,
                "direct_part_links": direct_part_links,
                "stub_wires": stub_wires,
                "intra_sheet_opc_soup_hits": intra_sheet_opc_soup_hits,
                "power_rail_opc_abuse_hits": power_rail_opc_abuse_hits,
                "generic_placeholder_values": generic_placeholder_values,
                "blank_or_unstandardized_symbols": blank_or_unstandardized_symbols,
                "wire_border_crossings": wire_border_crossings,
                "wire_border_crossing_nets": wire_border_crossing_nets,
                "wire_border_crossing_details": border_piercing_details,
                "component_wrap_loops": component_wrap_loops,
                "component_wrap_loop_count": len(component_wrap_loops),
                "g_sch18_hits": wire_border_crossings,
                "g_sch19_hits": g_sch19_hits,
                "align_drifts": align_drifts,
                "frame_crossings": frame_crossings,
            }
        )

    total_parts = sum(r["parts"] for r in sheet_reports)
    total_text_collisions = sum(r["text_collisions"] for r in sheet_reports)
    total_wire_text_hits = sum(r["wire_text_hits"] for r in sheet_reports)
    total_flag_collisions = sum(r["flag_collisions"] for r in sheet_reports)
    total_wire_crossings = sum(r["wire_crossings"] for r in sheet_reports)
    total_non_junction_wire_crossings = sum(r["non_junction_wire_crossings"] for r in sheet_reports)
    total_pin_zone_wire_crossings = sum(r["pin_zone_wire_crossings"] for r in sheet_reports)
    total_wire_through_symbol_hits = sum(r["wire_through_symbol_hits"] for r in sheet_reports)
    total_box_border_clips = sum(r["box_border_clips"] for r in sheet_reports)
    total_title_block_overlaps = sum(r["title_block_overlaps"] for r in sheet_reports)
    total_intra_sheet_opc_soup_hits = sum(r["intra_sheet_opc_soup_hits"] for r in sheet_reports)
    total_power_rail_opc_abuse_hits = sum(r["power_rail_opc_abuse_hits"] for r in sheet_reports)
    total_generic_placeholder_values = sum(r["generic_placeholder_values"] for r in sheet_reports)
    total_blank_or_unstandardized_symbols = sum(r["blank_or_unstandardized_symbols"] for r in sheet_reports)
    total_module_boxes = sum(r["module_boxes_count"] for r in sheet_reports)
    total_wire_border_crossings = sum(r["wire_border_crossings"] for r in sheet_reports)
    total_component_wrap_loops = sum(r["component_wrap_loop_count"] for r in sheet_reports)
    g_sch18_affected_sheets = [r["sheet"] for r in sheet_reports if r["wire_border_crossings"] > 0]
    g_sch19_excessive_crossing_sheets = [r["sheet"] for r in sheet_reports if r["wire_crossing_excess"]]
    g_sch19_affected_components = [
        f"{r['sheet']}:{wl['designator']}" for r in sheet_reports for wl in r["component_wrap_loops"]
    ]
    schematic_craftsmanship = {
        "strict_craftsmanship": strict_craftsmanship,
        "crossing_threshold_per_sheet": max_wire_crossings_per_sheet,
        "wrap_loop_layer_threshold": min_wrap_loop_layers,
        "total_module_boxes": total_module_boxes,
        "g_sch18_wire_border_crossings": total_wire_border_crossings,
        "g_sch18_affected_sheets": g_sch18_affected_sheets,
        "g_sch19_non_junction_wire_crossings": total_non_junction_wire_crossings,
        "g_sch19_excessive_crossing_sheets": g_sch19_excessive_crossing_sheets,
        "g_sch19_component_wrap_loops": total_component_wrap_loops,
        "g_sch19_affected_components": g_sch19_affected_components,
        "passed_craftsmanship": (
            total_wire_border_crossings == 0
            and len(g_sch19_excessive_crossing_sheets) == 0
            and total_component_wrap_loops == 0
        ),
        "border_piercing_by_sheet": {
            r["sheet"]: r["wire_border_crossing_details"]
            for r in sheet_reports
            if r["wire_border_crossing_details"]
        },
        "wrap_loops_by_sheet": {
            r["sheet"]: r["component_wrap_loops"]
            for r in sheet_reports
            if r["component_wrap_loops"]
        },
    }
    delivery_blockers: list[str] = []
    if errors:
        delivery_blockers.append(f"canvas_errors={len(errors)}")
    if total_text_collisions > 0:
        delivery_blockers.append(f"text_collisions={total_text_collisions}")
    if total_wire_text_hits > 0:
        delivery_blockers.append(f"wire_text_hits={total_wire_text_hits}")
    if total_flag_collisions > 0:
        delivery_blockers.append(f"flag_collisions={total_flag_collisions}")
    if total_pin_zone_wire_crossings > 0:
        delivery_blockers.append(f"pin_zone_wire_crossings={total_pin_zone_wire_crossings}")
    if total_wire_through_symbol_hits > 0:
        delivery_blockers.append(f"wire_through_symbol_hits={total_wire_through_symbol_hits}")
    if total_box_border_clips > 0:
        delivery_blockers.append(f"box_border_clips={total_box_border_clips}")
    if total_title_block_overlaps > 0:
        delivery_blockers.append(f"title_block_overlaps={total_title_block_overlaps}")
    if total_intra_sheet_opc_soup_hits > 0:
        delivery_blockers.append(f"intra_sheet_opc_soup_hits={total_intra_sheet_opc_soup_hits}")
    if total_power_rail_opc_abuse_hits > 0:
        delivery_blockers.append(f"power_rail_opc_abuse_hits={total_power_rail_opc_abuse_hits}")
    if strict_visual and total_generic_placeholder_values >= 3:
        delivery_blockers.append(f"generic_placeholder_values={total_generic_placeholder_values}")
    if total_blank_or_unstandardized_symbols > 0:
        delivery_blockers.append(f"blank_or_unstandardized_symbols={total_blank_or_unstandardized_symbols}")
    if strict_craftsmanship:
        if total_wire_border_crossings > 0:
            delivery_blockers.append(f"wire_border_crossings={total_wire_border_crossings}")
        if g_sch19_excessive_crossing_sheets:
            delivery_blockers.append(f"excessive_wire_crossing_sheets={len(g_sch19_excessive_crossing_sheets)}")
        if total_component_wrap_loops > 0:
            delivery_blockers.append(f"component_wrap_loops={total_component_wrap_loops}")
    delivery_ready = len(delivery_blockers) == 0
    return {
        "passed": len(errors) == 0,
        "delivery_ready": delivery_ready,
        "delivery_blockers": delivery_blockers,
        "summary": {
            "sheet_count": len(sheets),
            "total_parts": total_parts,
            "avg_parts_per_sheet": round(total_parts / max(1, len(sheets)), 1),
            "sparse_sheets": [r["sheet"] for r in sheet_reports if r["parts"] < 4],
            "total_wires": sum(r["wires"] for r in sheet_reports),
            "total_text_collisions": total_text_collisions,
            "total_wire_text_hits": total_wire_text_hits,
            "total_attr_wire_hits": sum(r["attr_wire_hits"] for r in sheet_reports),
            "total_flag_collisions": total_flag_collisions,
            "total_wire_crossings": total_wire_crossings,
            "wire_crossings_count": total_wire_crossings,
            "total_non_junction_wire_crossings": total_non_junction_wire_crossings,
            "total_pin_zone_wire_crossings": total_pin_zone_wire_crossings,
            "total_wire_through_symbol_hits": total_wire_through_symbol_hits,
            "total_box_border_clips": total_box_border_clips,
            "total_title_block_overlaps": total_title_block_overlaps,
            "total_intra_sheet_opc_soup_hits": total_intra_sheet_opc_soup_hits,
            "total_power_rail_opc_abuse_hits": total_power_rail_opc_abuse_hits,
            "total_generic_placeholder_values": total_generic_placeholder_values,
            "total_blank_or_unstandardized_symbols": total_blank_or_unstandardized_symbols,
            "total_wire_border_crossings": total_wire_border_crossings,
            "total_component_wrap_loops": total_component_wrap_loops,
            "total_excessive_crossing_sheets": len(g_sch19_excessive_crossing_sheets),
            "schematic_craftsmanship": schematic_craftsmanship,
            "error_count": len(errors),
            "warning_count": len(warnings),
        },
        "sheets": sheet_reports,
        "errors": errors,
        "warnings": warnings,
    }


def _detect_project_copper_layers(docs: list[Any], explicit_layers: int | None = None) -> int:
    """Detect PCB copper layer count (2/4/6/8+) from project docs, defaulting to 4 when schematic-only."""
    if explicit_layers is not None and int(explicit_layers) >= 2:
        return int(explicit_layers)
    cu_ids: set[int] = set()
    for d in docs:
        if getattr(d, "doc_type", "") != "PCB":
            continue
        for rec in getattr(d, "records", ()):
            if getattr(rec, "rtype", "") != "LAYER":
                continue
            body = getattr(rec, "body", None)
            if not isinstance(body, dict):
                continue
            lid = body.get("id")
            if isinstance(lid, int) and (lid in {1, 2} or 15 <= lid <= 46):
                cu_ids.add(lid)
    if len(cu_ids) >= 2:
        return len(cu_ids)
    return 4


def _derive_sheet_layout_guidance_items(sh: ParsedSchSheet, *, layer_count: int = 4) -> list[tuple[str, str]]:
    """Generate real-designator-bound `#D60000` PCB layout redlines for a schematic sheet."""
    parts = [c for c in sh.components if c.kind == "part"]
    by_prefix: dict[str, list[SchComponentItem]] = {}
    for p in parts:
        m = re.match(r"^([A-Za-z]+)", p.designator)
        if m:
            by_prefix.setdefault(m.group(1).upper(), []).append(p)

    items: list[tuple[str, str]] = []
    ics = by_prefix.get("U", [])
    inds = by_prefix.get("L", []) + by_prefix.get("FB", [])
    xtals = by_prefix.get("X", [])
    relays = by_prefix.get("RLY", [])
    rf_jps = [c for c in by_prefix.get("JP", []) if any(k in (c.mpn + c.value).upper() for k in ("SMA", "U.FL", "IPEX", "RF"))]
    fuses = by_prefix.get("F", [])
    caps = by_prefix.get("C", [])

    # 1. Power / Buck / LDO guidance
    buck_ics = [u for u in ics if any(k in (u.mpn + u.value).upper() for k in ("TPS54", "MP1584", "MP23", "LM2596", "SY80", "BUCK"))]
    ldo_ics = [u for u in ics if any(k in (u.mpn + u.value).upper() for k in ("ME6217", "1117", "MIC29302", "78M05", "RT9013", "LDO"))]
    if buck_ics or fuses:
        refs = ", ".join(c.designator for c in (fuses + buck_ics + inds)[:5])
        items.append(("H2", f"1. 电源入口浪涌与开关热回路 ({refs})"))
        if fuses:
            f_refs = "/".join(c.designator for c in fuses[:2])
            items.append(("RED", f"• [重点·浪涌直线穿焊盘] 入口端子 -> {f_refs} -> MOV/TVS 焊盘直穿零残桩(Stub=0mil)，主干铜宽 >=60~72mil，TVS 地端紧打 >=3 颗 28/14mil 地孔。"))
        if buck_ics:
            b_refs = "/".join(c.designator for c in buck_ics[:2])
            l_refs = "/".join(c.designator for c in inds[:2]) or "功率电感"
            items.append(("RED", f"• [重点·Buck最小di/dt环] {b_refs} 输入高压瓷片与续流管紧贴芯片(<8mm)；{l_refs} 腹底 L1 顶层禁走敏感线，L2 保持 100% 完整实心 GND 屏蔽涡流！"))
    if ldo_ics:
        l_refs = "/".join(c.designator for c in ldo_ics[:3])
        items.append(("P", f"• LDO ({l_refs}) 输入/输出储能电容紧贴引脚；核对 SOT-223/TO-263 散热大焊盘极性(TLV1117 Tab=VOUT，MIC29302 Tab=GND)防铺铜短路。"))

    # 2. Crystal / Clock guidance
    if xtals:
        x_refs = "/".join(x.designator for x in xtals)
        items.append(("H2", f"2. 时钟基准与 ST AN2867 隔离屏蔽 ({x_refs})"))
        items.append(("RED", f"• [重点·AN2867背靠背夹心] {x_refs} 严格按『主控 -> 外侧GND负载电容 -> 晶振』直线就近摆放(<5mm)，10mil 差分对称走线；晶振区 L1/L3/L4 禁铺铜走线，L2_GND 严禁挖空！"))

    # 3. High-voltage 220VAC Relay / 24V High-side / Optocoupler isolation
    optos = [u for u in ics if any(k in (u.mpn + u.value).upper() for k in ("EL357", "PC817", "TLP"))]
    if relays or optos:
        ro_refs = ", ".join(c.designator for c in (relays + optos)[:5])
        items.append(("H2", f"3. 高低压安规爬电与干湿隔离带 ({ro_refs})"))
        if relays:
            r_refs = "/".join(r.designator for r in relays[:4])
            items.append(("RED", f"• [重点·220VAC开槽红线] {r_refs} 强电触点与 5V 线圈/ULN2003 之间 L1~L4 全四层铜皮净距 >=103mil(2.6mm)，高低压脚间开 1.6mm 物理防爬电铣槽！"))
        if optos:
            o_refs = f"{optos[0].designator}..{optos[-1].designator}" if len(optos) > 1 else optos[0].designator
            items.append(("P", f"• 光耦阵列 ({o_refs}) 一字对齐构成干湿分界线，24V 侧 1206 限流电阻留 >=2.5mm 散热间距。"))

    # 4. Fieldbus / Ethernet / RF 50-ohm CPWG
    eth_ics = [u for u in ics if "8720" in (u.mpn + u.value).upper() or "W5500" in (u.mpn + u.value).upper()]
    rf_ics = [u for u in ics if any(k in (u.mpn + u.value).upper() for k in ("PN532", "EG800", "EC800", "ESP32", "SX12"))]
    bus_ics = [u for u in ics if any(k in (u.mpn + u.value).upper() for k in ("1410", "3485", "HVD230", "1050", "3232", "CH340"))]
    if eth_ics or rf_ics or rf_jps or bus_ics:
        b_all = ", ".join(c.designator for c in (eth_ics + rf_ics + bus_ics + rf_jps)[:5])
        items.append(("H2", f"4. 受控阻抗差分与 50Ω 零残桩射频 ({b_all})"))
        if rf_ics or rf_jps:
            j_refs = "/".join(c.designator for c in (rf_jps or rf_ics)[:3])
            items.append(("RED", f"• [重点·50Ω共线零残桩] {j_refs} 天线馈线与 π 型匹配焊盘中心严格共线(ΔY=0.0mil, Stub=0.0mil)，全程 L1 50Ω CPWG 微带线且 L2 完整参考地。"))
        if eth_ics:
            items.append(("RED", "• [重点·网变全层挖空] RJ45/网变次级与金属外壳下方 L1~L4 全四层 100% 禁铺铜，MDI TX/RX 控 100Ω 差分等长(<=20mil)。"))
        if bus_ics:
            items.append(("P", "• 通信端口信号须按『接插件 -> TVS/ESD 焊盘直穿 -> 退耦/匹配 -> 收发器』顺流布置，严禁接插件与 TVS 之间绕蛇形或打过孔。"))

    # 5. Stackup-aware copper discipline & decoupling fanout rule (2L / 4L / 6L / 8L+)
    c_sample = "/".join(c.designator for c in caps[:3]) or "100nF"
    if layer_count >= 8:
        items.append(("H2", f"5. {layer_count}层高速叠层纪律与去耦贴脚扇出"))
        items.append((
            "RED",
            f"• [重点·{layer_count}层叠层铁律] 高速差分/时钟优先走夹心内信号层（双侧完整 GND 屏蔽），电源岛与地参考面严禁跨缝，每颗高速换层过孔旁紧配回流 GND 过孔！",
        ))
    elif layer_count >= 6:
        items.append(("H2", "5. 六层叠层纪律与去耦贴脚扇出"))
        items.append((
            "RED",
            "• [重点·六层板铁律] L1(信号/RF) / L2(100%完整GND主参考面) / L3(高速时钟与总线河道) / L4(多轨分割电源岛,内缩20mil) / L5(完整GND/AGND) / L6(底层信号)；严禁在 L2/L5 完整地层走信号线！",
        ))
    elif layer_count <= 2:
        items.append(("H2", "5. 双层板地回流纪律与去耦贴脚扇出"))
        items.append((
            "RED",
            "• [重点·双层板铁律] L1 主走线、L2 尽量保持大面积连续 GND 回流铺铜；底层跳线尽量短直且每 3~5 mm 打地缝孔桥接，严禁割断芯片底地回流！",
        ))
    else:
        items.append(("H2", "5. 四层叠层纪律与去耦贴脚扇出"))
        items.append((
            "RED",
            "• [重点·四层板铁律] 锁死 L1(信号) / L2(100%完整GND主基准面) / L3(分割电源岛,内缩20mil) / L4(正交信号)；严禁在 L2/L3 走任何普通信号线！",
        ))
    items.append(("P", f"• 去耦瓷片 ({c_sample} 等) 紧贴芯片电源脚 <2mm，电源须『先过电容焊盘再进芯片引脚』；全板丝印居中或贴框 2mil，严禁压焊盘(silkOverPad=0)。"))
    return items


def build_offsheet_layout_card_primitives(
    x0: float,
    y_top: float,
    width: float,
    title: str,
    items: list[tuple[str, str]],
    *,
    body_sz: float = 9.8,
    line_step: float = 19.5,
    pad_x: float = 15.0,
) -> tuple[dict[str, Any], list[dict[str, Any]], float]:
    """Build `#000000` `SHORT_DASH` frame + `LEFT_TOP` `#D60000` redline texts at `x0 = sheet_w + 60`."""
    texts: list[dict[str, Any]] = []
    tx = round(x0 + pad_x, 1)
    usable_w = width - 2.0 * pad_x - 4.0
    cy = y_top - 12.0

    title_sz = round(body_sz + 3.2, 1)
    for tl in wrap_line(title, usable_w, title_sz, cont_indent="  "):
        texts.append({"x": tx, "y": round(cy, 1), "value": tl, "fontSize": title_sz, "color": "#000000", "bold": True})
        cy -= title_sz + 9.5
    cy -= 2.0

    for kind, content in items:
        if kind == "GAP":
            cy -= float(content)
            continue
        if kind == "H2":
            cy -= 2.5
            h_sz = round(body_sz + 1.2, 1)
            for wl in wrap_line(content, usable_w, h_sz, cont_indent="  "):
                texts.append({"x": tx, "y": round(cy, 1), "value": wl, "fontSize": h_sz, "color": "#000000", "bold": True})
                cy -= line_step + 1.5
        elif kind == "RED":
            for wl in wrap_line(content, usable_w, body_sz, cont_indent="   "):
                texts.append({"x": tx, "y": round(cy, 1), "value": wl, "fontSize": body_sz, "color": "#D60000", "bold": True})
                cy -= line_step
        else:
            for wl in wrap_line(content, usable_w, body_sz, cont_indent="   "):
                texts.append({"x": tx, "y": round(cy, 1), "value": wl, "fontSize": body_sz, "color": "#222222", "bold": False})
                cy -= line_step

    y_bottom = float(_snap5(cy - 8.0))
    rect = {
        "x1": float(_snap5(x0)),
        "y1": y_bottom,
        "x2": float(_snap5(x0 + width)),
        "y2": float(_snap5(y_top)),
        "strokeColor": "#000000",
        "strokeStyle": "SHORT_DASH",
        "strokeWidth": 1.5,
    }
    return rect, texts, y_bottom


def build_textbook_card_primitives(
    x0: float,
    y_top: float,
    width: float,
    title: str,
    items: list[tuple[str, str]],
    *,
    border_color: str = "#0055AA",
    title_color: str = "#003388",
    body_sz: float = 10.2,
    line_step: float = 20.5,
    pad_x: float = 14.0,
) -> tuple[dict[str, Any], list[dict[str, Any]], float]:
    """Build 4-color `SOLID`-border textbook teaching card (`#003388 / #0055AA / #1B6E32 / #880044`)."""
    texts: list[dict[str, Any]] = []
    tx = round(x0 + pad_x, 1)
    usable_w = width - 2.0 * pad_x - 4.0
    cy = y_top - 11.0

    title_sz = round(body_sz + 3.2, 1)
    for tl in wrap_line(title, usable_w, title_sz, cont_indent="  "):
        texts.append({"x": tx, "y": round(cy, 1), "value": tl, "fontSize": title_sz, "color": title_color, "bold": True})
        cy -= title_sz + 9.5
    cy -= 2.0

    for kind, content in items:
        if kind == "H2":
            cy -= 2.5
            h_sz = round(body_sz + 1.4, 1)
            for wl in wrap_line(content, usable_w, h_sz, cont_indent="  "):
                texts.append({"x": tx, "y": round(cy, 1), "value": wl, "fontSize": h_sz, "color": "#1B6E32", "bold": True})
                cy -= line_step + 1.5
        elif kind == "B":
            for wl in wrap_line(content, usable_w, body_sz, cont_indent="   "):
                texts.append({"x": tx, "y": round(cy, 1), "value": wl, "fontSize": body_sz, "color": "#880044", "bold": True})
                cy -= line_step
        else:
            for wl in wrap_line(content, usable_w, body_sz, cont_indent="   "):
                texts.append({"x": tx, "y": round(cy, 1), "value": wl, "fontSize": body_sz, "color": "#222222", "bold": False})
                cy -= line_step

    y_bottom = float(_snap5(cy - 8.0))
    rect = {
        "x1": float(_snap5(x0)),
        "y1": y_bottom,
        "x2": float(_snap5(x0 + width)),
        "y2": float(_snap5(y_top)),
        "strokeColor": border_color,
        "strokeStyle": "SOLID",
        "strokeWidth": 1.5,
    }
    return rect, texts, y_bottom


def equalize_card_row(rects: list[dict[str, Any]]) -> float:
    if not rects:
        return 0.0
    min_y1 = min(r["y1"] for r in rects)
    for r in rects:
        r["y1"] = min_y1
    return min_y1


def verify_zero_card_collisions(
    new_rects: list[dict[str, Any]],
    new_texts: list[dict[str, Any]],
    obstacles: list[tuple[float, float, float, float, str]],
    sheet_bounds: tuple[float, float, float, float] | None = None,
) -> list[str]:
    """Mathematical zero-collision gate (`verify_zero_collisions`) prior to writing `.esch2`."""
    collisions: list[str] = []
    text_boxes: list[tuple[tuple[float, float, float, float], str]] = []

    for r in new_rects:
        rbox = (r["x1"], r["y1"], r["x2"], r["y2"])
        if sheet_bounds:
            sx0, sy0, sx1, sy1 = sheet_bounds
            if rbox[0] < sx0 or rbox[1] < sy0 or rbox[2] > sx1 or rbox[3] > sy1:
                collisions.append(f"Card rect {rbox} exceeds expanded sheet bounds {sheet_bounds}")
        for ox0, oy0, ox1, oy1, oname in obstacles:
            if rect_overlap(rbox, (ox0, oy0, ox1, oy1), eps=1.0):
                collisions.append(f"Card rect {rbox} collides with obstacle '{oname}'")

    for i, r1 in enumerate(new_rects):
        b1 = (r1["x1"], r1["y1"], r1["x2"], r1["y2"])
        for r2 in new_rects[i + 1 :]:
            b2 = (r2["x1"], r2["y1"], r2["x2"], r2["y2"])
            if rect_overlap(b1, b2, eps=1.0):
                collisions.append(f"Adjacent cards overlap: {b1} vs {b2}")

    for t in new_texts:
        tb = est_text_bbox(t["x"], t["y"], t["value"], t["fontSize"], 0.0, "LEFT_TOP")
        if not tb:
            continue
        for prev_b, prev_txt in text_boxes:
            if rect_overlap(tb, prev_b, eps=1.8):
                collisions.append(f"Card text overlap: '{t['value'][:22]}' vs '{prev_txt[:22]}'")
        text_boxes.append((tb, t["value"]))

    return collisions


def _patch_sch_page_container_text(
    container_text: str,
    patches_by_sheet_uuid: dict[str, dict[str, Any]],
) -> str:
    """Patch one or more `SCH_PAGE` blocks inside an `.esch2` or `.epru` container text cleanly."""
    raw_lines = container_text.splitlines()
    blocks: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None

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
                cur = {"doc_type": str(body.get("docType") or ""), "uuid": str(body.get("uuid") or ""), "lines": [ln]}
                blocks.append(cur)
                continue
        if cur is None:
            cur = {"doc_type": "_PREAMBLE", "uuid": "", "lines": [ln]}
            blocks.append(cur)
        else:
            cur["lines"].append(ln)

    for blk in blocks:
        if blk["doc_type"] != "SCH_PAGE" or blk["uuid"] not in patches_by_sheet_uuid:
            continue
        p = patches_by_sheet_uuid[blk["uuid"]]
        max_ticket = 100
        max_z = 50
        frame_cid = p.get("frame_comp_id") or ""
        remove_x_min = p.get("clear_offsheet_from_x")
        upgrade_in_sheet_dashed = bool(p.get("upgrade_bento_dashed", False))
        sheet_resize = p.get("sheet_resize")  # dict: width, height, size, page_no, page_count

        kept_lines: list[str] = [blk["lines"][0]]
        for ln in blk["lines"][1:]:
            if "||" not in ln:
                kept_lines.append(ln)
                continue
            h_str, rest = ln.split("||", 1)
            b_str = rest[:-1] if rest.endswith("|") else rest
            try:
                head = json.loads(h_str)
            except json.JSONDecodeError:
                kept_lines.append(ln)
                continue
            t_num = int(head.get("ticket") or 0)
            if t_num > max_ticket:
                max_ticket = t_num
            if not b_str.strip():
                kept_lines.append(ln)
                continue
            try:
                body = json.loads(b_str)
            except json.JSONDecodeError:
                kept_lines.append(ln)
                continue

            if isinstance(body, dict) and isinstance(body.get("zIndex"), (int, float)):
                max_z = max(max_z, int(body["zIndex"]))

            rtype = str(head.get("type") or "")
            rid = head.get("id")

            # Idempotently clear previous off-sheet panel rects/texts when refreshing `sch-panel`
            if remove_x_min is not None:
                if rtype == "RECT" and min(float(body.get("dotX1") or 0), float(body.get("dotX2") or 0)) >= remove_x_min:
                    continue
                if rtype == "TEXT" and float(body.get("x") or 0) >= remove_x_min:
                    continue

            # Upgrade solid gray/default module frames to `#000000` `SHORT_DASH` Bento style
            if upgrade_in_sheet_dashed and rtype == "RECT":
                x_hi = max(float(body.get("dotX1") or 0), float(body.get("dotX2") or 0))
                if remove_x_min is None or x_hi < remove_x_min:
                    body["strokeColor"] = "#000000"
                    body["strokeStyle"] = "SHORT_DASH"
                    body["strokeWidth"] = 1
                    kept_lines.append(_fmt_rec("RECT", t_num, rid, body))
                    continue

            # Lossless bottom-left `(0,0)` sheet canvas expansion + stray attribute hiding + `@Page No` lock
            if sheet_resize and rtype == "ATTR" and str(body.get("parentId") or "") == frame_cid:
                akey = str(body.get("key") or "")
                if akey == "Width":
                    body["value"] = str(int(sheet_resize["width"]))
                elif akey == "Height":
                    body["value"] = str(int(sheet_resize["height"]))
                elif akey in {"Size", "Page Size"}:
                    body["value"] = str(sheet_resize["size"])
                elif akey == "@Page No":
                    body["value"] = str(sheet_resize["page_no"])
                elif akey == "@Page Count":
                    body["value"] = str(sheet_resize["page_count"])
                elif akey in {"Drawed", "Reviewed", "Part Number"}:
                    body["valueVisible"] = False
                kept_lines.append(_fmt_rec("ATTR", t_num, rid, body))
                continue

            kept_lines.append(ln)

        for r in p.get("add_rects", []):
            max_ticket += 1
            max_z += 1
            kept_lines.append(
                _fmt_rec(
                    "RECT",
                    max_ticket,
                    _rand_id(),
                    {
                        "groupId": "",
                        "locked": False,
                        "zIndex": max_z,
                        "dotX1": r["x1"],
                        "dotY1": r["y1"],
                        "dotX2": r["x2"],
                        "dotY2": r["y2"],
                        "radiusX": 0,
                        "radiusY": 0,
                        "rotation": 0,
                        "yAxisDirection": "up",
                        "strokeColor": r.get("strokeColor", "#000000"),
                        "strokeStyle": r.get("strokeStyle", "SHORT_DASH"),
                        "fillColor": None,
                        "strokeWidth": r.get("strokeWidth", 1.5),
                        "fillStyle": "NONE",
                    },
                )
            )

        for t in p.get("add_texts", []):
            val = str(t.get("value") or "").strip()
            if not val:
                continue
            max_ticket += 1
            max_z += 1
            kept_lines.append(
                _fmt_rec(
                    "TEXT",
                    max_ticket,
                    _rand_id(),
                    {
                        "x": t["x"],
                        "y": t["y"],
                        "rotation": 0,
                        "color": t.get("color", "#222222"),
                        "fontFamily": None,
                        "fontSize": t.get("fontSize", 10.0),
                        "fontWeight": bool(t.get("bold", False)),
                        "italic": False,
                        "underline": False,
                        "strikeout": False,
                        "align": "LEFT_TOP",
                        "value": val,
                        "fillColor": None,
                        "zIndex": max_z,
                        "groupId": "",
                        "locked": False,
                        "yAxisDirection": "up",
                    },
                )
            )

        blk["lines"] = kept_lines

    return "\n".join(ln for b in blocks for ln in b["lines"]) + "\n"


def _write_schematic_patches(
    project_path: Path,
    patches_by_sheet_uuid: dict[str, dict[str, Any]],
    out_path: Path | None = None,
) -> Path:
    src = project_path.resolve()
    if src.is_file() and src.suffix.lower() == ".eprj3":
        src = src.parent
    dst = out_path.resolve() if out_path else src

    if src.is_dir():
        if dst != src:
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(src, dst)
        for esch in sorted(dst.rglob("*.esch2")):
            if ".tmp" in esch.parts:
                continue
            txt = esch.read_text(encoding="utf-8", errors="replace")
            esch.write_text(_patch_sch_page_container_text(txt, patches_by_sheet_uuid), encoding="utf-8")
        return dst

    if src.is_file() and src.suffix.lower() == ".epro2":
        if dst != src:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        tmp_zip = dst.with_suffix(".tmp.epro2")
        with zipfile.ZipFile(dst, "r") as zin, zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                raw = zin.read(item.filename)
                if item.filename.lower().endswith((".esch2", ".epru")):
                    txt = raw.decode("utf-8", errors="replace")
                    patched = _patch_sch_page_container_text(txt, patches_by_sheet_uuid)
                    zout.writestr(item, patched.encode("utf-8"))
                else:
                    zout.writestr(item, raw)
        tmp_zip.replace(dst)
        return dst

    raise ValueError(f"Unsupported project container for schematic patching: {project_path}")


def synthesize_offsheet_layout_panels(
    project_path: Path,
    *,
    out_path: Path | None = None,
    upgrade_bento_dashed: bool = True,
    layer_count: int | None = None,
) -> dict[str, Any]:
    """Synthesize idempotent right-side (`x = sheet_w + 60`) `#000000` dashed + `#D60000` red PCB layout panels."""
    docs = load_project_docs(project_path)
    sheets = parse_schematics_from_docs(docs)
    if not sheets:
        raise ValueError(f"No SCH_PAGE found in {project_path}")
    eff_layers = _detect_project_copper_layers(docs, explicit_layers=layer_count)

    patches: dict[str, dict[str, Any]] = {}
    panel_summaries: list[dict[str, Any]] = []

    for sh in sheets:
        items = _derive_sheet_layout_guidance_items(sh, layer_count=eff_layers)
        x0 = sh.width + 60.0
        y_top = sh.height - 15.0
        panel_w = float(_snap5(max(540.0, min(920.0, sh.width * 0.28))))
        body_sz = round(max(9.5, min(14.5, sh.height / 145.0)), 1)
        line_step = round(body_sz * 1.95, 1)
        title = f"{OFFSHEET_TAG} · {sh.title}]"
        rect, texts, _y_bot = build_offsheet_layout_card_primitives(
            x0,
            y_top,
            panel_w,
            title,
            items,
            body_sz=body_sz,
            line_step=line_step,
        )
        patches[sh.uuid] = {
            "frame_comp_id": sh.frame_comp_id,
            "clear_offsheet_from_x": sh.width + 20.0,
            "upgrade_bento_dashed": upgrade_bento_dashed,
            "add_rects": [rect],
            "add_texts": texts,
        }
        panel_summaries.append(
            {
                "sheet": sh.title,
                "panel_bbox": [rect["x1"], rect["y1"], rect["x2"], rect["y2"]],
                "red_callout_lines": sum(1 for t in texts if t["color"] == "#D60000"),
                "total_text_lines": len(texts),
            }
        )

    written = _write_schematic_patches(project_path, patches, out_path=out_path)
    return {
        "ok": True,
        "output_path": str(written),
        "sheets_updated": len(panel_summaries),
        "panels": panel_summaries,
    }


def _classify_100nf_capacitors(enet: dict[str, Any]) -> tuple[list[dict[str, str]], list[str]]:
    """Split `100nF` capacitors into Class-A (special circuit topology) vs Class-B (routine power-rail decoupling)."""
    rail_set = {"GND", "AGND", "PGND", "VDD3V3", "VCC3V3", "VCC5V", "VDD5V", "VBUS", "VDD24V", "VPP24V", "VCC3V8", "VDDA"}
    class_a: list[dict[str, str]] = []
    class_b: list[str] = []

    for _cid, comp in sorted((enet.get("components") or {}).items()):
        props = comp.get("props") or {}
        des = str(props.get("Designator") or "").strip()
        val = str(props.get("Value") or "").strip().lower()
        if not des.upper().startswith("C") or ("100n" not in val and "0.1u" not in val and "104" not in val):
            continue
        nets = [str(p.get("net") or "").strip() for p in (comp.get("pinInfoMap") or {}).values() if p.get("net")]
        non_gnd = [n for n in nets if n.upper() not in {"GND", "AGND", "PGND"}]
        if len(nets) == 2 and all(n.upper() not in {"GND", "AGND", "PGND"} for n in nets):
            class_a.append({"des": des, "nets": f"{nets[0]} <-> {nets[1]}", "role": "飞跨/自举/隔直耦合电容(两端均非地，承担浮动电荷泵或Buck上管驱动升压)"})
        elif len(non_gnd) == 1 and non_gnd[0].upper() not in rail_set and not any(
            non_gnd[0].upper().startswith(p) for p in ("VDD", "VCC", "VBUS")
        ):
            n0 = non_gnd[0]
            if any(k in n0.upper() for k in ("RST", "EN", "CHIP_PU")):
                role = "RC 硬件复位延时与抗 EFT 毛刺消抖电容(上电维持短暂低电平防误跑飞)"
            elif any(k in n0.upper() for k in ("ADC", "DIV", "AIN")):
                role = "SAR ADC 采样门前抗混叠与瞬态电荷桶电容(低阻喂给内部采样电容防读数跳字)"
            elif "VMID" in n0.upper():
                role = "接收解调器内部模拟中点偏置参考稳压电容"
            else:
                role = "信号节点高频低通滤波/共模交流回地电容"
            class_a.append({"des": des, "nets": f"{n0} -> GND", "role": role})
        else:
            class_b.append(des)
    return class_a, sorted(class_b, key=lambda d: (len(d), d))


def annotate_schematic_project(
    project_path: Path,
    out_dir: Path,
    *,
    obsidian_dir: Path | None = None,
) -> dict[str, Any]:
    """Dual-branch 4-color textbook schematic annotator (`electrical_changes == 0`) + Obsidian Markdown exporter."""
    src = project_path.resolve()
    if src.is_file() and src.suffix.lower() == ".eprj3":
        src = src.parent
    dst = out_dir.resolve()
    if dst == src:
        raise ValueError("SECURITY LOCK: Refusing to write textbook annotations onto production project in-place! Pass an isolated out_dir.")

    pre_enet = extract_enet_from_project(src)
    physics = solve_schematic_physics(pre_enet)
    class_a_100nf, class_b_100nf = _classify_100nf_capacitors(pre_enet)
    docs = load_project_docs(src)
    sheets = parse_schematics_from_docs(docs)
    if not sheets:
        raise ValueError(f"No SCH_PAGE found in {src}")

    # Build net lookup per designator from authoritative netlist (`pin -> net`)
    enet_by_des: dict[str, dict[str, Any]] = {}
    for _cid, comp in (pre_enet.get("components") or {}).items():
        pr = comp.get("props") or {}
        d = str(pr.get("Designator") or "").strip()
        if d:
            enet_by_des[d] = comp

    patches: dict[str, dict[str, Any]] = {}
    sheet_summaries: list[dict[str, Any]] = []
    md_chapters: list[tuple[str, str]] = []

    # Chapter 01: Global Overview & Class-A/B 100nF Split
    rails_str = ", ".join(f"`{k}` ({v}V)" for k, v in physics["propagated_rail_voltages"].items()) or "按网表实测电源轨"
    ch1_lines = [
        "# 01、整板架构、电源树与 100nF 去耦分流总览",
        "",
        f"本文档由 `agent-eda-flow v1.0.0` 基于实测引脚级网表（`pin -> net`）与反向物理求解器同源生成，共覆盖 **{len(sheets)}** 张原理图页、**{len(enet_by_des)}** 颗元器件，生产主分支保持 `electrical_changes == 0`。",
        "",
        "## 一、全局传播电源树与稳压验算",
        "",
        f"- **实测电压轨集合**：{rails_str}",
    ]
    for reg in physics["regulators"]:
        ch1_lines.append(
            f"- **{reg['ic']} (`{reg['mpn']}`)**：反馈分压 `{reg['r_top']}` / `{reg['r_bot']}` -> 实算输出 **`{reg['computed_vout_v']} V`**（目标轨 `{reg['output_rail']}`）。"
        )
    ch1_lines.extend(
        [
            "",
            "## 二、100nF 电容 A/B 两类分流讲解准则",
            "",
            "- **B 类（常规芯片电源脚局部高频去耦，总计 "
            + str(len(class_b_100nf))
            + " 颗）**：充当芯片纳秒级开关跳变的就近低 ESL 电荷水囊，位号汇总："
            + (", ".join(f"`{d}`" for d in class_b_100nf) if class_b_100nf else "无")
            + "。",
            "- **A 类（承担特殊电路拓扑功能的 100nF，总计 " + str(len(class_a_100nf)) + " 颗，严禁漏贴）**：",
        ]
    )
    for ca in class_a_100nf:
        ch1_lines.append(f"  - **`{ca['des']}`**（连接 `{ca['nets']}`）：{ca['role']}。")
    md_chapters.append(("01、整板架构、电源树与100nF去耦前置课.md", "\n".join(ch1_lines) + "\n"))

    total_pages = len(sheets)
    for idx, sh in enumerate(sheets, start=1):
        # Clear any off-sheet layout panel in the annotated clone so L-corridor uses clean A2/A1 canvas
        orig_w, orig_h = sh.width, sh.height
        target_size = "A2" if orig_w <= 1750.0 else "A1"
        exp_w = max(2960.0 if target_size == "A2" else 3680.0, orig_w + 1320.0)
        exp_h = max(1980.0 if target_size == "A2" else 2520.0, orig_h + 620.0)

        # Collect existing circuit obstacles strictly inside `[0..orig_w, 0..orig_h]`
        obstacles: list[tuple[float, float, float, float, str]] = []
        for c in sh.components:
            bb = c.bbox
            if bb[2] <= orig_w + 20.0:
                obstacles.append((bb[0] - 4.0, bb[1] - 4.0, bb[2] + 4.0, bb[3] + 4.0, f"comp:{c.designator or c.value}"))
        for r in sh.rects:
            if r.x2 <= orig_w + 20.0:
                obstacles.append((r.x1 - 4.0, r.y1 - 4.0, r.x2 + 4.0, r.y2 + 4.0, f"frame:{r.rect_id}"))
        # Relocated bottom-right title block obstacle in expanded sheet
        obstacles.append((exp_w - 730.0, 0.0, exp_w, 210.0, "title_block"))

        sh_parts = [c for c in sh.components if c.kind == "part"]
        sh_des_set = {c.designator for c in sh_parts}
        sh_b_100nf = [d for d in class_b_100nf if d in sh_des_set]
        sh_a_100nf = [ca for ca in class_a_100nf if ca["des"] in sh_des_set]

        # 1. Top Corridor `#003388` Navy Overview Banner
        banner_items: list[tuple[str, str]] = [
            ("H2", f"本页核心使命与信号流向（实测 {len(sh_parts)} 颗器件 · {len(sh.wires)} 段连线 · 零电气篡改标注分支）"),
            (
                "P",
                f"• 器件清单与供电域：本页包含 {', '.join(c.designator for c in sh_parts[:14])}{' 等' if len(sh_parts) > 14 else ''}；所有讲解 100% 依据实测引脚网表(pin->net)生成。",
            ),
        ]
        if sh_b_100nf:
            banner_items.append(
                ("P", f"• B类电源高频去耦 100nF 汇总（{len(sh_b_100nf)} 颗）：{', '.join(sh_b_100nf)} 就近并联于各芯片电源脚与 GND 之间提供纳秒级瞬态电流。")
            )
        if sh_a_100nf:
            banner_items.append(
                ("B", "• A类关键拓扑 100nF 点名：" + "；".join(f"{x['des']}({x['nets']}: {x['role']})" for x in sh_a_100nf[:3]))
            )

        banner_rect, banner_texts, _ = build_textbook_card_primitives(
            x0=45.0,
            y_top=exp_h - 45.0,
            width=exp_w - 90.0,
            title=f"第 {idx}/{total_pages} 页总览 · {sh.title}（教材级四色精讲与上电验收版）",
            items=banner_items,
            border_color="#003388",
            title_color="#003388",
        )

        # 2. Right Corridor Two-Column Equal-Height Cards (`#0055AA` Sapphire & `#1B6E32` Forest Green + `#880044` Carmine)
        col_x0 = orig_w + 65.0
        avail_right_w = exp_w - col_x0 - 45.0
        col_gap = 25.0
        col_w = math.floor((avail_right_w - col_gap) / 2.0)
        right_y_top = min(banner_rect["y1"] - 30.0, exp_h - 340.0)

        # Left card in right corridor: Active ICs, Connectors & Protection Breakdown (`#0055AA`)
        card1_items: list[tuple[str, str]] = [("H2", "核心芯片、保护管与接口引脚级拆解")]
        key_parts = [c for c in sh_parts if c.designator not in sh_b_100nf][:8]
        for kp in key_parts:
            en_c = enet_by_des.get(kp.designator) or {}
            pmap = en_c.get("pinInfoMap") or {}
            pin_desc = ", ".join(
                f"P{pno}->{pinfo.get('net') or 'NC'}" for pno, pinfo in list(sorted(pmap.items()))[:4]
            )
            dnp_tag = " [DNP预留不贴]" if not kp.add_into_bom else ""
            card1_items.append(
                ("P", f"• {kp.designator} ({kp.value or kp.mpn}{', ' + kp.lcsc if kp.lcsc else ''}{dnp_tag})：连接 [{pin_desc}]。")
            )

        # Right card in right corridor: Physics Verification, Failure Modes & First-Board Bring-Up (`#1B6E32` / `#880044`)
        card2_items: list[tuple[str, str]] = [("H2", "物理参数验算、漏贴后果与首板上电判据")]
        for reg in physics["regulators"]:
            if reg["ic"] in sh_des_set:
                card2_items.append(
                    ("P", f"• 稳压闭环验算：{reg['ic']} 分压 {reg['r_top']} / {reg['r_bot']} -> 实算 Vout={reg['computed_vout_v']}V (轨 {reg['output_rail']})。")
                )
        for dv in physics["adc_dividers"]:
            card2_items.append(
                ("P", f"• 模拟采样分压：{dv['source_rail']}({dv['vin_v']}V) 经 {dv['r_top']}/{dv['r_bot']} -> {dv['v_sense_v']}V (<=3.3V 安全裕量内)。")
            )
        for xt in physics["crystals"]:
            if xt["crystal"] in sh_des_set:
                if xt.get("kind") == "active_cmos_xo":
                    card2_items.append(("P", f"• 有源晶振 {xt['crystal']} ({xt['freq']})：CMOS 方波直驱，严禁外挂无源负载电容。"))
                else:
                    card2_items.append(
                        ("P", f"• 无源晶振 {xt['crystal']} ({xt['freq']})：配 {xt['caps']} -> CL_eff={xt['computed_cl_pf']}pF, 5x起振跨导需求={xt.get('gm_5x_req_mav')}mA/V。")
                    )
        card2_items.append(("B", "• [烧板与失效警示] 严禁将片内自生 LDO 脚(VCAP/VDDCR/DVDD)外接 3.3V；24V 续流管禁用 40V SS34(防 53.3V TVS 残压抢先击穿)！"))
        card2_items.append(("B", "• [首板上电测量] 先断开负载限流上电，用万用表与示波器核验各轨直流电压纹波 <50mVpp、复位脚高电平稳定后再烧录固件。"))

        c1_rect, c1_texts, _ = build_textbook_card_primitives(
            x0=col_x0,
            y_top=right_y_top,
            width=col_w,
            title="模块一 · 逐颗核心器件与实测网表连接",
            items=card1_items,
            border_color="#0055AA",
            title_color="#003388",
        )
        c2_rect, c2_texts, _ = build_textbook_card_primitives(
            x0=col_x0 + col_w + col_gap,
            y_top=right_y_top,
            width=col_w,
            title="模块二 · 闭环物理核算与首板上电判据",
            items=card2_items,
            border_color="#1B6E32",
            title_color="#1B6E32",
        )
        equalize_card_row([c1_rect, c2_rect])

        # Ensure cards sit above the relocated bottom-right title block (`y1 >= 225`)
        min_card_y1 = min(c1_rect["y1"], c2_rect["y1"])
        if min_card_y1 < 225.0:
            grow_h = _snap5(235.0 - min_card_y1)
            exp_h += grow_h
            for r_shift in (banner_rect, c1_rect, c2_rect):
                r_shift["y1"] += grow_h
                r_shift["y2"] += grow_h
            for t_shift in (*banner_texts, *c1_texts, *c2_texts):
                t_shift["y"] = round(t_shift["y"] + grow_h, 1)
            obstacles[-1] = (exp_w - 730.0, 0.0, exp_w, 210.0, "title_block")

        new_rects = [banner_rect, c1_rect, c2_rect]
        new_texts = [*banner_texts, *c1_texts, *c2_texts]
        collisions = verify_zero_card_collisions(new_rects, new_texts, obstacles, (0.0, 0.0, exp_w, exp_h))
        if collisions:
            raise RuntimeError(f"Zero-collision annotation gate blocked sheet '{sh.title}': {collisions[:3]}")

        patches[sh.uuid] = {
            "frame_comp_id": sh.frame_comp_id,
            "clear_offsheet_from_x": orig_w + 15.0,
            "upgrade_bento_dashed": True,
            "sheet_resize": {
                "width": int(exp_w),
                "height": int(exp_h),
                "size": target_size,
                "page_no": str(idx),
                "page_count": str(total_pages),
            },
            "add_rects": new_rects,
            "add_texts": new_texts,
        }
        sheet_summaries.append(
            {
                "sheet": sh.title,
                "expanded_size": f"{target_size} ({int(exp_w)}x{int(exp_h)})",
                "cards_added": len(new_rects),
                "text_lines_added": len(new_texts),
                "collisions": 0,
            }
        )

        # Companion Obsidian chapter for this sheet
        ch_no = f"{idx + 1:02d}"
        safe_title = re.sub(r'[\\/:*?"<>|\s]+', "_", sh.title).strip("_")
        md_lines = [
            f"# {ch_no}、{sh.title}逐颗器件精讲",
            "",
            f"本页共 **{len(sh_parts)}** 颗器件，已与标注分支第 `{idx}` 页 L 型走廊四色精讲卡同源核对。",
            "",
            "## 一、核心器件网表真值与功能拆解",
            "",
        ]
        for kp in key_parts:
            en_c = enet_by_des.get(kp.designator) or {}
            pmap = en_c.get("pinInfoMap") or {}
            pin_desc = ", ".join(f"`Pin{k}({v.get('name', k)}) -> {v.get('net') or 'NC'}`" for k, v in sorted(pmap.items()))
            md_lines.append(f"- **`{kp.designator}` (`{kp.value or kp.mpn}`{', `' + kp.lcsc + '`' if kp.lcsc else ''})**：引脚连接 {pin_desc}。")
        if sh_b_100nf:
            md_lines.extend(["", "## 二、本页 B 类常规去耦 100nF 汇总", "", f"- 汇总位号：{', '.join(f'`{d}`' for d in sh_b_100nf)}。"])
        md_lines.extend(
            [
                "",
                "## 三、首板上电测试判据与 AI 复核附录",
                "",
                "1. 上电前万用表二极管档测本页主电源轨对 `GND` 无短路（阻抗通常 `> 200 Ω`）；",
                "2. 限流上电后核对本页稳压/分压/时钟脚实测波形与上述物理求解真值一致。",
            ]
        )
        md_chapters.append((f"{ch_no}、{safe_title}逐颗精讲.md", "\n".join(md_lines) + "\n"))

    written_dir = _write_schematic_patches(src, patches, out_path=dst)

    # Mandatory electrical zero-mutation assertion (`electrical_changes == 0`)!
    post_enet = extract_enet_from_project(written_dir)
    pre_sig = {
        (v["props"]["Designator"], tuple(sorted((k, p["net"]) for k, p in v["pinInfoMap"].items())))
        for v in (pre_enet.get("components") or {}).values()
    }
    post_sig = {
        (v["props"]["Designator"], tuple(sorted((k, p["net"]) for k, p in v["pinInfoMap"].items())))
        for v in (post_enet.get("components") or {}).values()
    }
    if pre_sig != post_sig:
        raise RuntimeError("SECURITY VIOLATION: Annotated schematic branch mutated electrical netlist!")

    written_mds: list[str] = []
    if obsidian_dir is not None:
        obs = obsidian_dir.resolve()
        obs.mkdir(parents=True, exist_ok=True)
        for fname, content in md_chapters:
            fp = obs / fname
            fp.write_text(content, encoding="utf-8")
            written_mds.append(str(fp))

    return {
        "ok": True,
        "annotated_project_path": str(written_dir),
        "electrical_changes": 0,
        "sheets_annotated": len(sheet_summaries),
        "sheets": sheet_summaries,
        "class_a_100nf_count": len(class_a_100nf),
        "class_b_100nf_count": len(class_b_100nf),
        "obsidian_markdown_files": written_mds,
    }


# ---------------------------------------------------------------------------
# v6.1 High-Density Schematic Region Detection & Zoom-Crop Self-Inspection
# ---------------------------------------------------------------------------

_DENSE_POWER_USB_RE = re.compile(
    r"(?:USB|TYPE[-_]?C|VBUS|24V|12V|VIN|TPS5|LM25|MP15|MP23|TLV1117|AMS1117|SY8|RK806|"
    r"BUCK|BOOST|LDO|PMIC|SURGE|FUSE|电源|入口|降压|稳压|防护|供电)",
    re.IGNORECASE,
)
_DENSE_ESD_RE = re.compile(
    r"(?:USBLC6|ESD5|TPD\d|SRV05|PRTR|PESD|SMBJ|SMAJ|TVS|ESD|SP05|NUP|保护|静电)",
    re.IGNORECASE,
)
_DENSE_HEADER_RE = re.compile(
    r"(?:PZ254|HDR|HEADER|SWD|JTAG|UART|DEBUG|TEST|TP\d|排针|调试|测试点|接口座|座子)",
    re.IGNORECASE,
)
_DENSE_DECOUP_TITLE_RE = re.compile(r"(?:退耦|去耦|滤波|电容|DECOUP|BYPASS)", re.IGNORECASE)


def _import_pillow_image() -> Any | None:
    """Return `PIL.Image` module if Pillow is installed, else `None` (cleanly patchable in tests)."""
    try:
        from PIL import Image  # type: ignore[import-not-found]

        return Image
    except ImportError:
        return None


def _read_image_dimensions(path: Path) -> tuple[int, int] | None:
    """Read `(width, height)` from a PNG header in pure Python, falling back to Pillow for other formats."""
    try:
        with path.open("rb") as fh:
            hdr = fh.read(24)
        if len(hdr) >= 24 and hdr[:8] == b"\x89PNG\r\n\x1a\n" and hdr[12:16] == b"IHDR":
            w, h = struct.unpack(">II", hdr[16:24])
            if w > 0 and h > 0:
                return int(w), int(h)
    except OSError:
        return None
    pil_image = _import_pillow_image()
    if pil_image is not None:
        try:
            with pil_image.open(path) as im:
                return int(im.width), int(im.height)
        except Exception:
            return None
    return None


def _norm_sheet_key(text: str) -> str:
    return re.sub(r"[^0-9a-zA-Z\u4e00-\u9fff]+", "", str(text or "")).lower()


def _match_sheet_screenshot(
    sh: ParsedSchSheet,
    sheet_idx_1: int,
    img_files: list[Path],
    total_sheets: int,
) -> Path | None:
    if not img_files:
        return None
    title_l = sh.title.strip().lower()
    title_norm = _norm_sheet_key(sh.title)
    for p in img_files:
        if p.stem.strip().lower() == title_l:
            return p
    for p in img_files:
        sn = _norm_sheet_key(p.stem)
        if title_norm and sn and (sn == title_norm or title_norm in sn or sn in title_norm):
            return p
    idx_pats = (f"{sheet_idx_1:02d}", f"sheet{sheet_idx_1}", f"page{sheet_idx_1}", f"p{sheet_idx_1:02d}")
    for p in img_files:
        sl = p.stem.strip().lower()
        if any(sl.startswith(pat) or f"_{pat}" in sl for pat in idx_pats):
            return p
    if len(img_files) == total_sheets:
        return img_files[sheet_idx_1 - 1]
    return None


def _bbox_union(boxes: list[tuple[float, float, float, float]]) -> tuple[float, float, float, float]:
    return (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )


def _bbox_iou(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    inter = (ix2 - ix1) * (iy2 - iy1)
    area_a = max(1e-6, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(1e-6, (b[2] - b[0]) * (b[3] - b[1]))
    return inter / max(1e-6, area_a + area_b - inter)


def _cluster_components_spatial(
    comps: list[SchComponentItem],
    radius_mil: float,
) -> list[list[SchComponentItem]]:
    if not comps:
        return []
    visited = [False] * len(comps)
    clusters: list[list[SchComponentItem]] = []
    for i in range(len(comps)):
        if visited[i]:
            continue
        queue = [i]
        visited[i] = True
        grp: list[SchComponentItem] = []
        while queue:
            cur = queue.pop(0)
            ca = comps[cur]
            grp.append(ca)
            for j in range(len(comps)):
                if visited[j]:
                    continue
                cb = comps[j]
                dx = max(0.0, max(ca.bbox[0] - cb.bbox[2], cb.bbox[0] - ca.bbox[2]))
                dy = max(0.0, max(ca.bbox[1] - cb.bbox[3], cb.bbox[1] - ca.bbox[3]))
                if math.hypot(dx, dy) <= radius_mil:
                    visited[j] = True
                    queue.append(j)
        clusters.append(grp)
    return clusters


def identify_schematic_dense_regions(
    project_dir: Path | str,
    *,
    image_sizes: dict[str, tuple[int, int]] | None = None,
    default_image_size: tuple[int, int] | None = None,
    pad_mil: float = 45.0,
    max_regions_per_sheet: int = 8,
) -> dict[str, Any]:
    """Identify high-density schematic visual inspection regions per sheet from parsed `.eprj3`/`.epro2` docs.

    Detects 5 canonical defect-prone categories from the zero-defect schematic delivery standard:
      1. `multi_pin_ic`: multi-pin active ICs / MCUs / PMICs / op-amps (`>= 6..8` pins) with surrounding ports & flags;
      2. `power_or_usb_entry`: USB-C / 24V / Buck / LDO / surge protection entry stages;
      3. `esd_bridge`: ESD / TVS arrays (USBLC6 / ESD5304 / SMBJ) and adjacent series coupling bridges;
      4. `decoupling_comb`: multi-capacitor decoupling/filtering combs (`>= 3` clustered caps or decoupling Bento box);
      5. `testpoint_header`: 2-pin/multi-pin testpoint & debug headers (SWD/JTAG/PZ254/CN/J/TP).

    Returns both schematic coordinates (`mil`), normalized top-left image coordinates (`[0..1]`),
    and exact `pixel_bbox` coordinates (`[left, top, right, bottom]`).
    """
    proj_path = Path(project_dir)
    docs = load_project_docs(proj_path)
    sheets = parse_schematics_from_docs(docs)
    img_sizes_norm = {_norm_sheet_key(k): v for k, v in (image_sizes or {}).items()}

    sheet_results: list[dict[str, Any]] = []
    total_regions = 0

    for sh_idx, sh in enumerate(sheets, 1):
        sw = max(1.0, float(sh.width))
        sh_h = max(1.0, float(sh.height))
        parts = [c for c in sh.components if c.kind == "part" and c.x <= sw + 10.0]
        terminals = [c for c in sh.components if c.kind in {"power", "opc", "netport"} and c.x <= sw + 10.0]
        bento_boxes = [
            r for r in sh.rects
            if r.x2 <= sw + 25.0
            and not (r.x1 <= 15.0 and r.x2 >= sw - 15.0 and r.y1 <= 15.0 and r.y2 >= sh_h - 15.0)
            and (r.x2 - r.x1) >= 60.0
            and (r.y2 - r.y1) >= 40.0
        ]

        # Associate each Bento box with its purple/header title text
        bento_titles: dict[str, str] = {}
        for fr in bento_boxes:
            cands = [
                t for t in sh.texts
                if fr.x1 - 5.0 <= t.x <= fr.x2 and fr.y1 <= t.y <= fr.y2 + 8.0
            ]
            cands.sort(key=lambda t: (0 if t.color.upper() == "#AA00AA" else 1, -t.y, t.x))
            bento_titles[fr.rect_id] = cands[0].text.strip() if cands else ""

        def _enclosing_bento(
            comp: SchComponentItem,
            _boxes: list[SchRectItem] = bento_boxes,
        ) -> SchRectItem | None:
            hits = [
                fr for fr in _boxes
                if fr.x1 - 2.0 <= comp.x <= fr.x2 + 2.0 and fr.y1 - 2.0 <= comp.y <= fr.y2 + 2.0
            ]
            return min(hits, key=lambda rect: (rect.x2 - rect.x1) * (rect.y2 - rect.y1)) if hits else None

        def _expand_with_halo(
            seed_comps: list[SchComponentItem],
            halo_mil: float = 55.0,
            _terms: list[SchComponentItem] = terminals,
            _attr_labels: list[SchLabelItem] = sh.attr_labels,
        ) -> tuple[float, float, float, float]:
            boxes = [c.bbox for c in seed_comps]
            seed_u = _bbox_union(boxes)
            for tm in _terms:
                if (
                    seed_u[0] - halo_mil <= tm.x <= seed_u[2] + halo_mil
                    and seed_u[1] - halo_mil <= tm.y <= seed_u[3] + halo_mil
                ):
                    boxes.append(tm.bbox)
            seed_ids = {c.comp_id for c in seed_comps}
            for lb in _attr_labels:
                if lb.owner_id in seed_ids:
                    boxes.append(lb.bbox)
            return _bbox_union(boxes)

        raw_candidates: list[dict[str, Any]] = []

        # 1. Multi-pin ICs (`>= 6` pins, prioritizing `>= 8` pins)
        for pt in parts:
            npins = len(pt.pins)
            pref_u = re.match(r"^([A-Za-z]+)", pt.designator or "")
            pref = pref_u.group(1).upper() if pref_u else ""
            if npins >= 8 or (npins >= 6 and pref in {"U", "IC"}):
                bb = _expand_with_halo([pt], halo_mil=65.0)
                raw_candidates.append(
                    {
                        "category": "multi_pin_ic",
                        "label": f"多脚IC {pt.designator} ({pt.value or pt.mpn}, {npins}p)",
                        "components": [pt.designator],
                        "bbox": bb,
                        "priority": 100 + min(60, npins),
                    }
                )

        # 2. ESD / TVS bridge devices + adjacent series coupling parts
        esd_parts = [
            pt for pt in parts
            if _DENSE_ESD_RE.search(f"{pt.value} {pt.mpn}")
            or (re.match(r"^(?:TVS|ESD)", pt.designator or "", re.IGNORECASE) is not None)
        ]
        for cl in _cluster_components_spatial(esd_parts, radius_mil=110.0):
            cl_u = _bbox_union([c.bbox for c in cl])
            nearby_series = [
                pt for pt in parts
                if pt not in cl
                and pt.designator[:1].upper() in {"C", "R", "L"}
                and (cl_u[0] - 95.0 <= pt.x <= cl_u[2] + 95.0)
                and (cl_u[1] - 95.0 <= pt.y <= cl_u[3] + 95.0)
            ]
            grp = [*cl, *nearby_series]
            bb = _expand_with_halo(grp, halo_mil=55.0)
            desigs = sorted({c.designator for c in grp if c.designator})
            raw_candidates.append(
                {
                    "category": "esd_bridge",
                    "label": f"ESD/TVS保护桥接 ({', '.join(desigs[:4])})",
                    "components": desigs,
                    "bbox": bb,
                    "priority": 95,
                }
            )

        # 3. Power / USB-C / Surge entry stages (by Bento box title or part signatures)
        power_boxes_seen: set[str] = set()
        for fr in bento_boxes:
            btitle = bento_titles.get(fr.rect_id, "")
            fr_parts = [
                pt for pt in parts
                if fr.x1 - 2.0 <= pt.x <= fr.x2 + 2.0 and fr.y1 - 2.0 <= pt.y <= fr.y2 + 2.0
            ]
            if not fr_parts:
                continue
            is_pwr_box = bool(_DENSE_POWER_USB_RE.search(btitle)) or any(
                _DENSE_POWER_USB_RE.search(f"{pt.value} {pt.mpn}")
                for pt in fr_parts
            )
            if is_pwr_box and not _DENSE_DECOUP_TITLE_RE.search(btitle):
                power_boxes_seen.add(fr.rect_id)
                desigs = sorted({c.designator for c in fr_parts if c.designator})
                raw_candidates.append(
                    {
                        "category": "power_or_usb_entry",
                        "label": f"电源/USB入口 ({btitle or ', '.join(desigs[:3])})",
                        "components": desigs,
                        "bbox": (fr.x1, fr.y1, fr.x2, fr.y2),
                        "priority": 90 + min(20, len(fr_parts)),
                    }
                )
        # Also detect unboxed power/USB clusters
        unboxed_pwr = [
            pt for pt in parts
            if _DENSE_POWER_USB_RE.search(f"{pt.value} {pt.mpn}")
            and (_enclosing_bento(pt) is None or _enclosing_bento(pt).rect_id not in power_boxes_seen)  # type: ignore[union-attr]
        ]
        for cl in _cluster_components_spatial(unboxed_pwr, radius_mil=130.0):
            bb = _expand_with_halo(cl, halo_mil=60.0)
            desigs = sorted({c.designator for c in cl if c.designator})
            raw_candidates.append(
                {
                    "category": "power_or_usb_entry",
                    "label": f"电源/USB关键区 ({', '.join(desigs[:4])})",
                    "components": desigs,
                    "bbox": bb,
                    "priority": 88,
                }
            )

        # 4. Decoupling capacitor combs (`>= 3` clustered caps or decoupling Bento box)
        decoup_box_parts: set[str] = set()
        for fr in bento_boxes:
            btitle = bento_titles.get(fr.rect_id, "")
            if not _DENSE_DECOUP_TITLE_RE.search(btitle):
                continue
            fr_parts = [
                pt for pt in parts
                if fr.x1 - 2.0 <= pt.x <= fr.x2 + 2.0 and fr.y1 - 2.0 <= pt.y <= fr.y2 + 2.0
            ]
            caps_in = [pt for pt in fr_parts if re.match(r"^C\d+", pt.designator or "", re.IGNORECASE)]
            if len(caps_in) >= 2:
                decoup_box_parts.update(c.comp_id for c in caps_in)
                desigs = sorted({c.designator for c in fr_parts if c.designator})
                raw_candidates.append(
                    {
                        "category": "decoupling_comb",
                        "label": f"退耦电容梳 ({btitle}, {len(caps_in)}C)",
                        "components": desigs,
                        "bbox": (fr.x1, fr.y1, fr.x2, fr.y2),
                        "priority": 85 + min(15, len(caps_in)),
                    }
                )
        rem_caps = [
            pt for pt in parts
            if pt.comp_id not in decoup_box_parts
            and re.match(r"^C\d+", pt.designator or "", re.IGNORECASE)
        ]
        for cl in _cluster_components_spatial(rem_caps, radius_mil=135.0):
            if len(cl) >= 3:
                bb = _expand_with_halo(cl, halo_mil=50.0)
                desigs = sorted({c.designator for c in cl if c.designator})
                raw_candidates.append(
                    {
                        "category": "decoupling_comb",
                        "label": f"多行退耦电容梳 ({', '.join(desigs[:5])})",
                        "components": desigs,
                        "bbox": bb,
                        "priority": 82 + min(15, len(cl)),
                    }
                )

        # 5. Testpoint / Debug / Pin Headers (`CN*`, `J*`, `TP*`, `PZ254`, `SWD`, `HDR`)
        hdr_parts = [
            pt for pt in parts
            if re.match(r"^(?:CN|J|TP|HDR|CON|P)\d+", pt.designator or "", re.IGNORECASE)
            or _DENSE_HEADER_RE.search(f"{pt.value} {pt.mpn}")
        ]
        for cl in _cluster_components_spatial(hdr_parts, radius_mil=110.0):
            bb = _expand_with_halo(cl, halo_mil=55.0)
            desigs = sorted({c.designator for c in cl if c.designator})
            raw_candidates.append(
                {
                    "category": "testpoint_header",
                    "label": f"排针/测试接口 ({', '.join(desigs[:4])})",
                    "components": desigs,
                    "bbox": bb,
                    "priority": 80 + min(15, len(cl)),
                }
            )

        # 6. Fallback dense cluster so every non-empty schematic sheet yields >= 1 inspectable region
        if not raw_candidates and parts:
            if bento_boxes:
                ranked_boxes = sorted(
                    bento_boxes,
                    key=lambda fr: -sum(
                        1 for pt in parts
                        if fr.x1 - 2.0 <= pt.x <= fr.x2 + 2.0 and fr.y1 - 2.0 <= pt.y <= fr.y2 + 2.0
                    ),
                )
                top_fr = ranked_boxes[0]
                fr_parts = [
                    pt for pt in parts
                    if top_fr.x1 - 2.0 <= pt.x <= top_fr.x2 + 2.0 and top_fr.y1 - 2.0 <= pt.y <= top_fr.y2 + 2.0
                ]
                raw_candidates.append(
                    {
                        "category": "dense_circuit_cluster",
                        "label": f"高密模块 ({bento_titles.get(top_fr.rect_id) or sh.title})",
                        "components": sorted({c.designator for c in fr_parts if c.designator}),
                        "bbox": (top_fr.x1, top_fr.y1, top_fr.x2, top_fr.y2),
                        "priority": 60,
                    }
                )
            else:
                bb = _expand_with_halo(parts, halo_mil=50.0)
                raw_candidates.append(
                    {
                        "category": "dense_circuit_cluster",
                        "label": f"核心电路区 ({sh.title})",
                        "components": sorted({c.designator for c in parts if c.designator}),
                        "bbox": bb,
                        "priority": 60,
                    }
                )

        # Normalize, clamp, enforce minimum context span, and deduplicate overlapping boxes
        min_w_mil = max(180.0, sw * 0.14)
        min_h_mil = max(140.0, sh_h * 0.16)
        raw_candidates.sort(key=lambda c: (-int(c["priority"]), c["bbox"][0], -c["bbox"][3]))

        deduped: list[dict[str, Any]] = []
        for cand in raw_candidates:
            bx1, by1, bx2, by2 = cand["bbox"]
            bx1 -= pad_mil
            by1 -= pad_mil
            bx2 += pad_mil
            by2 += pad_mil
            if (bx2 - bx1) < min_w_mil:
                mid_x = 0.5 * (bx1 + bx2)
                bx1, bx2 = mid_x - 0.5 * min_w_mil, mid_x + 0.5 * min_w_mil
            if (by2 - by1) < min_h_mil:
                mid_y = 0.5 * (by1 + by2)
                by1, by2 = mid_y - 0.5 * min_h_mil, mid_y + 0.5 * min_h_mil
            sx1 = max(0.0, min(sw, bx1))
            sy1 = max(0.0, min(sh_h, by1))
            sx2 = max(sx1 + 10.0, min(sw, bx2))
            sy2 = max(sy1 + 10.0, min(sh_h, by2))
            norm_box = (sx1, sy1, sx2, sy2)

            merged = False
            for existing in deduped:
                iou = _bbox_iou(norm_box, existing["bbox"])
                if iou >= 0.72 or (existing["category"] == cand["category"] and iou >= 0.45):
                    existing["components"] = sorted(set(existing["components"]) | set(cand["components"]))
                    merged = True
                    break
            if not merged:
                deduped.append({**cand, "bbox": norm_box})
            if len(deduped) >= max_regions_per_sheet:
                break

        # Resolve target pixel image size for this sheet
        img_sz: tuple[int, int] | None = None
        if image_sizes:
            img_sz = image_sizes.get(sh.title) or img_sizes_norm.get(_norm_sheet_key(sh.title))
        if img_sz is None and default_image_size is not None:
            img_sz = (int(default_image_size[0]), int(default_image_size[1]))
        pixel_src = "image" if img_sz is not None else "reference_2x"
        eff_w, eff_h = img_sz if img_sz is not None else (int(round(sw * 2.0)), int(round(sh_h * 2.0)))

        regions_out: list[dict[str, Any]] = []
        for r_idx, item in enumerate(deduped, 1):
            sx1, sy1, sx2, sy2 = item["bbox"]
            # EasyEDA Y grows UP (`0..sh_h`), image pixel Y grows DOWN (`0..eff_h`)!
            nx1 = round(max(0.0, min(1.0, sx1 / sw)), 6)
            nx2 = round(max(0.0, min(1.0, sx2 / sw)), 6)
            ny1 = round(max(0.0, min(1.0, 1.0 - (sy2 / sh_h))), 6)
            ny2 = round(max(0.0, min(1.0, 1.0 - (sy1 / sh_h))), 6)
            px1 = max(0, min(eff_w - 1, int(math.floor(nx1 * eff_w))))
            py1 = max(0, min(eff_h - 1, int(math.floor(ny1 * eff_h))))
            px2 = max(px1 + 1, min(eff_w, int(math.ceil(nx2 * eff_w))))
            py2 = max(py1 + 1, min(eff_h, int(math.ceil(ny2 * eff_h))))
            regions_out.append(
                {
                    "region_id": f"P{sh_idx:02d}_R{r_idx:02d}_{item['category']}",
                    "category": item["category"],
                    "label": item["label"],
                    "priority": int(item["priority"]),
                    "components": item["components"],
                    "schematic_bbox_mil": [round(sx1, 1), round(sy1, 1), round(sx2, 1), round(sy2, 1)],
                    "normalized_bbox": [nx1, ny1, nx2, ny2],
                    "pixel_bbox": [px1, py1, px2, py2],
                    "pixel_bbox_source": pixel_src,
                }
            )
        total_regions += len(regions_out)
        sheet_results.append(
            {
                "sheet": sh.title,
                "page_no": sh.page_no,
                "uuid": sh.uuid,
                "size_name": sh.size_name,
                "width_mil": round(sw, 1),
                "height_mil": round(sh_h, 1),
                "image_size": [eff_w, eff_h] if img_sz is not None else None,
                "region_count": len(regions_out),
                "regions": regions_out,
            }
        )

    return {
        "ok": True,
        "project_dir": str(proj_path),
        "sheet_count": len(sheet_results),
        "total_regions": total_regions,
        "sheets": sheet_results,
    }


def crop_schematic_dense_regions(
    screenshot_dir: Path | str,
    project_dir: Path | str,
    out_dir: Path | str,
    *,
    scale: float = 2.0,
    min_crop_px: int = 480,
    max_crop_px: int = 2400,
    pad_mil: float = 45.0,
    max_regions_per_sheet: int = 8,
) -> dict[str, Any]:
    """Crop zoomed high-density sub-images from exported schematic PNGs and emit `dense_crops_manifest.json`.

    Uses Pillow (`PIL.Image`) when installed. If Pillow is unavailable in the current Python runtime,
    gracefully degrades without crashing: still computes exact normalized + pixel crop boxes (reading
    PNG dimensions directly from IHDR headers), writes `dense_crops_manifest.json`, and explicitly
    reports `pillow_available=False` and `missing_dependency="Pillow"`.
    """
    ss_dir = Path(screenshot_dir)
    proj_path = Path(project_dir)
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    img_exts = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
    img_files = (
        sorted(p for p in ss_dir.iterdir() if p.is_file() and p.suffix.lower() in img_exts)
        if ss_dir.is_dir()
        else []
    )

    docs = load_project_docs(proj_path)
    sheets_parsed = parse_schematics_from_docs(docs)
    matched_imgs: dict[str, Path] = {}
    image_sizes: dict[str, tuple[int, int]] = {}
    for s_idx, sh in enumerate(sheets_parsed, 1):
        mp = _match_sheet_screenshot(sh, s_idx, img_files, len(sheets_parsed))
        if mp is not None:
            matched_imgs[sh.title] = mp
            dims = _read_image_dimensions(mp)
            if dims is not None:
                image_sizes[sh.title] = dims

    identified = identify_schematic_dense_regions(
        proj_path,
        image_sizes=image_sizes,
        pad_mil=pad_mil,
        max_regions_per_sheet=max_regions_per_sheet,
    )

    pil_image = _import_pillow_image()
    pillow_available = pil_image is not None
    warnings: list[str] = []
    crops_rendered = 0

    if not ss_dir.is_dir() or not img_files:
        warnings.append(f"No schematic screenshot images found under '{ss_dir}'.")

    if not pillow_available:
        warnings.append(
            "Pillow (PIL) is not installed; emitted dense_crops_manifest.json with exact "
            "normalized/pixel crop boxes without raster PNG crops. Install with `pip install Pillow`."
        )

    for s_idx, sh_entry in enumerate(identified["sheets"], 1):
        sh_title = str(sh_entry["sheet"])
        safe_sheet = re.sub(r'[\\/:*?"<>|\s]+', "_", sh_title).strip("_") or f"sheet_{s_idx:02d}"
        src_img_path = matched_imgs.get(sh_title)
        sh_entry["source_screenshot"] = str(src_img_path) if src_img_path is not None else None
        if src_img_path is None:
            warnings.append(f"No matching screenshot image found for sheet '{sh_title}'.")

        im_obj = None
        if pillow_available and src_img_path is not None:
            try:
                im_obj = pil_image.open(src_img_path)
                im_obj.load()
            except Exception as exc:
                warnings.append(f"Failed to open screenshot '{src_img_path}': {exc}")
                im_obj = None

        try:
            for reg in sh_entry["regions"]:
                crop_fname = f"{s_idx:02d}_{safe_sheet}_{reg['region_id']}.png"
                crop_path = out_path / crop_fname
                reg["planned_crop_file"] = str(crop_path)
                reg["crop_file"] = None
                reg["crop_size_px"] = None

                if im_obj is not None:
                    px1, py1, px2, py2 = reg["pixel_bbox"]
                    px1 = max(0, min(im_obj.width - 1, int(px1)))
                    py1 = max(0, min(im_obj.height - 1, int(py1)))
                    px2 = max(px1 + 1, min(im_obj.width, int(px2)))
                    py2 = max(py1 + 1, min(im_obj.height, int(py2)))
                    cropped = im_obj.crop((px1, py1, px2, py2))
                    cw, ch = cropped.size
                    eff_scale = float(scale)
                    if max(cw, ch) * eff_scale < min_crop_px and max(cw, ch) > 0:
                        eff_scale = max(eff_scale, min_crop_px / float(max(cw, ch)))
                    if max(cw, ch) * eff_scale > max_crop_px and max(cw, ch) > 0:
                        eff_scale = min(eff_scale, max_crop_px / float(max(cw, ch)))
                    if eff_scale > 1.01 or eff_scale < 0.99:
                        new_w = max(1, int(round(cw * eff_scale)))
                        new_h = max(1, int(round(ch * eff_scale)))
                        resample = getattr(getattr(pil_image, "Resampling", pil_image), "LANCZOS", 1)
                        cropped = cropped.resize((new_w, new_h), resample=resample)
                    cropped.save(crop_path)
                    reg["crop_file"] = str(crop_path)
                    reg["crop_size_px"] = [int(cropped.width), int(cropped.height)]
                    crops_rendered += 1
        finally:
            if im_obj is not None:
                try:
                    im_obj.close()
                except Exception:
                    pass

    if not pillow_available:
        status = "degraded_missing_pillow"
    elif not img_files:
        status = "degraded_missing_screenshots"
    else:
        status = "ok"

    manifest_path = out_path / "dense_crops_manifest.json"
    manifest: dict[str, Any] = {
        "ok": bool(pillow_available and crops_rendered > 0),
        "status": status,
        "pillow_available": pillow_available,
        "missing_dependency": None if pillow_available else "Pillow",
        "install_hint": None if pillow_available else "pip install Pillow",
        "project_dir": str(proj_path),
        "screenshot_dir": str(ss_dir),
        "out_dir": str(out_path),
        "manifest_path": str(manifest_path),
        "sheet_count": identified["sheet_count"],
        "matched_screenshots": len(matched_imgs),
        "total_regions": identified["total_regions"],
        "crops_rendered": crops_rendered,
        "warnings": warnings,
        "sheets": identified["sheets"],
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


def render_schematic_dense_crops(
    screenshot_dir: Path | str,
    project_dir: Path | str,
    out_dir: Path | str,
    *,
    scale: float = 2.0,
    min_crop_px: int = 480,
    max_crop_px: int = 2400,
    pad_mil: float = 45.0,
    max_regions_per_sheet: int = 8,
) -> dict[str, Any]:
    """Alias for `crop_schematic_dense_regions` supporting automatic zoomed dense-region crop rendering."""
    return crop_schematic_dense_regions(
        screenshot_dir,
        project_dir,
        out_dir,
        scale=scale,
        min_crop_px=min_crop_px,
        max_crop_px=max_crop_px,
        pad_mil=pad_mil,
        max_regions_per_sheet=max_regions_per_sheet,
    )
