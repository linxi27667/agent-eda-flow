"""Four-Source Tapeout Physical Sign-Off & 24-Mutant Fault-Injection Benchmark (`v0.8.0`).

Answers the ultimate pre-fabrication question that internal EDA DRC cannot:
  "Will the physical board manufactured from this Gerber + Drill + BOM + CPL package
   actually match the schematic electrical topology and assembly variant intent?"

Internal model uses the standard library. Disk artwork verification needs the geometry extra:
  1. S1 (Pure Schematic `.esch2` / `.enet`) <-> S2 (PCB `.epcb2` Pad Netlist):
     Name-agnostic endpoint topological equivalence with 2-pin non-polar passive disambiguation;
  2. S3 (RS-274X Gerber + Excellon Drill -> Physical Copper Artwork Netlist):
     Composes ordered positive/clear images in nm, subtracts drills and maps actual plated wall contacts,
     flags duplicate drill hits across/within `.drl` files, and cross-checks physical copper
     islands against S1/S2 (`ARTWORK_SHORT`, `ARTWORK_OPEN`, `ARTWORK_PAD_NO_COPPER`, `ARTWORK_PAD_OFFSET`);
  3. S4 (Assembly Variant `.evar` x BOM CSV x UTF-8/UTF-16LE Pick-and-Place CPL):
     Catches DNP leakage into CPL, missing BOM/CPL parts, Top/Bottom side flips, rotation errors,
     and pick-and-place centroid drift;
  4. Honest Tri-State Verdict (`PASS` = exit 0, `FAIL` = exit 1, `UNMEASURED` = exit 2) +
     24-mutant surgical fault-injection benchmark (`100%` recall, `0` clean-board false positives).
"""

from __future__ import annotations

import copy
import csv
import io
import json
import math
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .drill_ir import DrillHit, UnknownDrill, parse_excellon_drill
from .eprj3_parser import (
    ParsedPcb,
    RawDoc,
    _build_device_lookup,
    _build_footprint_lookup,
    _build_symbol_pins,
    _filter_symbol_pins_for_part,
    active_copper_layers,
    extract_enet_from_project,
    load_project_docs,
    parse_pcb_from_docs,
)
from .evidence import digest, project_files, sha, write_report
from .gerber_ir import GerberFlash, GerberLayerData, GerberSegment, parse_rs274x_gerber
from .verdict import FAB_GATE_PREFIXES, STACK_CHECKS, check, decide

MIL_TO_MM = 0.0254
NON_POLAR_2PIN_RE = re.compile(r"^(R|C|L|FB|F|RV)\d+$", re.IGNORECASE)
POLARIZED_MPN_RE = re.compile(r"(TAJ|TANT|ELEC|ALUM|DIODE|LED|SS\d+|1N\d+|SMBJ|SMAJ)", re.IGNORECASE)
IGNORED_MECH_RE = re.compile(r"^(TP|MARK|MH|H|FID|LOGO)\d*$", re.IGNORECASE)


@dataclass
class GerberAperture:
    code: int
    shape: str  # "C" | "R" | "O"
    w_mm: float
    h_mm: float


@dataclass
class FabPackage:
    copper_layers: dict[int, GerberLayerData] = field(default_factory=dict)
    drills: list[DrillHit] = field(default_factory=list)
    bom_rows: list[dict[str, Any]] | None = None
    cpl_rows: list[dict[str, Any]] | None = None
    source_kind: str = "external_unbound"
    hashes: dict[str, str] = field(default_factory=dict)
    files: list[tuple[str, str]] = field(default_factory=list)
    issues: list[tuple[str, str, str]] = field(default_factory=list)


def _decode_text_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16", "utf-16-le", "gb18030", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _extract_pure_schematic_enet(docs: list[RawDoc]) -> dict[str, Any] | None:
    """Reconstruct S1 netlist strictly from `SCH_PAGE` documents (independent of PCB `PAD_NET`)."""
    sch_pages = [d for d in docs if d.doc_type == "SCH_PAGE"]
    if not sch_pages:
        return None
    non_pcb_docs = [d for d in docs if d.doc_type != "PCB"]
    dev_lookup = _build_device_lookup(non_pcb_docs)
    sym_pins = _build_symbol_pins(non_pcb_docs)
    fp_lookup = _build_footprint_lookup(non_pcb_docs)

    parent: dict[tuple[str, int, int], tuple[str, int, int]] = {}
    pt_net: dict[tuple[str, int, int], str] = {}

    def find(pt: tuple[str, int, int]) -> tuple[str, int, int]:
        parent.setdefault(pt, pt)
        while parent[pt] != pt:
            parent[pt] = parent[parent[pt]]
            pt = parent[pt]
        return pt

    def union(a: tuple[str, int, int], b: tuple[str, int, int]) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra
            if rb in pt_net and ra not in pt_net:
                pt_net[ra] = pt_net[rb]

    components_sch: dict[str, Any] = {}
    unit_key_by_id: dict[str, tuple[str, str, str]] = {}
    pending_pins: list[tuple[str, str, tuple[str, int, int]]] = []
    net_labels: list[tuple[tuple[str, int, int], str]] = []
    native_labels: list[tuple[tuple[str, int, int], str]] = []

    for sdoc in sch_pages:
        suid = sdoc.uuid
        wire_nets: dict[str, str] = {}
        c_attrs: dict[str, dict[str, str]] = {}
        comps: dict[str, dict[str, Any]] = {}
        lines: list[dict[str, Any]] = []

        for rid, (_t, rtype, body) in sdoc.records.items():
            if rtype == "COMPONENT":
                comps[rid] = body
            elif rtype == "LINE":
                lines.append(body)
            elif rtype == "ATTR":
                pid = str(body.get("parentId") or "")
                k = str(body.get("key") or "")
                v = "" if body.get("value") is None else str(body.get("value"))
                if pid and k:
                    c_attrs.setdefault(pid, {})[k] = v
                    if k in {"NET", "AgentEDA Net"} and v:
                        wire_nets[pid] = v

        for lb in lines:
            p1 = (suid, round(float(lb.get("startX") or 0) * 10), round(float(lb.get("startY") or 0) * 10))
            p2 = (suid, round(float(lb.get("endX") or 0) * 10), round(float(lb.get("endY") or 0) * 10))
            union(p1, p2)
            lg = str(lb.get("lineGroup") or "")
            if lg in wire_nets:
                pt_net[find(p1)] = wire_nets[lg]
                net_labels.append((p1, wire_nets[lg]))
                if c_attrs.get(lg, {}).get("NET"):
                    native_labels.append((p1, wire_nets[lg]))

        for cid, cbody in comps.items():
            ca = c_attrs.get(cid, {})
            raw_attrs = cbody.get("attrs") or {}
            dev_name_json = raw_attrs.get("DeviceName")
            if dev_name_json and "Drawing-Symbol" in str(dev_name_json):
                continue
            cx = float(cbody.get("x") or 0.0)
            cy = float(cbody.get("y") or 0.0)
            rot = float(cbody.get("rotation") or 0.0)
            gnn = ca.get("Global Net Name") or ""
            if dev_name_json is None and gnn:
                pt = (suid, round(cx * 10), round(cy * 10))
                find(pt)
                pt_net[find(pt)] = gnn
                net_labels.append((pt, gnn))
                native_labels.append((pt, gnn))
                continue

            des = ca.get("Designator", "").strip()
            if not des:
                continue
            sym_uuid = ca.get("Symbol", "")
            dev_uuid = ca.get("Device", "")
            fp_uuid = ca.get("Footprint", "")
            dm = dev_lookup.get(dev_uuid, {})
            if not sym_uuid:
                sym_uuid = dm.get("Symbol", "")
            fp_title = fp_lookup.get(fp_uuid, {}).get("title", "") or dm.get("Footprint", "")
            sp_map = _filter_symbol_pins_for_part(sym_pins.get(sym_uuid, {}), str(cbody.get("partId") or ""))

            rad = math.radians(rot)
            cos_a, sin_a = math.cos(rad), math.sin(rad)
            mirrored = bool(cbody.get("isMirror"))
            pin_info_map: dict[str, dict[str, str]] = {}
            for pnum, pinfo in sp_map.items():
                px, py = float(pinfo["x"]), float(pinfo["y"])
                if mirrored:
                    px = -px
                wx = cx + px * cos_a - py * sin_a
                wy = cy + px * sin_a + py * cos_a
                pt = (suid, round(wx * 10), round(wy * 10))
                find(pt)
                pin_info_map[pnum] = {"name": pinfo["name"], "net": ""}
                pending_pins.append((cid, pnum, pt))

            bom_raw = (ca.get("Add into BOM") or dm.get("Add into BOM") or "yes").strip().lower()
            components_sch[cid] = {
                "props": {
                    "Designator": des,
                    "Value": ca.get("Value") or ca.get("Name") or dm.get("Value") or "",
                    "Manufacturer Part": ca.get("Manufacturer Part") or dm.get("Manufacturer Part") or dm.get("_title", ""),
                    "Supplier Part": ca.get("Supplier Part") or dm.get("Supplier Part") or "",
                    "FootprintName": fp_title,
                    "Add into BOM": "no" if bom_raw in {"no", "false", "0"} else "yes",
                },
                "pinInfoMap": pin_info_map,
            }
            if dev_uuid and sym_uuid:
                unit_key_by_id[cid] = (des, dev_uuid, sym_uuid)

        # T-junction colinearity union: connect any pin / netflag / endpoint touching a wire interior
        page_pts = [pt for pt in list(parent) if pt[0] == suid]
        for lb in lines:
            x1 = round(float(lb.get("startX") or 0) * 10)
            y1 = round(float(lb.get("startY") or 0) * 10)
            x2 = round(float(lb.get("endX") or 0) * 10)
            y2 = round(float(lb.get("endY") or 0) * 10)
            seg_p1 = (suid, x1, y1)
            if x1 == x2 and y1 != y2:
                lo, hi = min(y1, y2), max(y1, y2)
                for pt in page_pts:
                    if pt[1] == x1 and lo <= pt[2] <= hi:
                        union(seg_p1, pt)
            elif y1 == y2 and x1 != x2:
                lo, hi = min(x1, x2), max(x1, x2)
                for pt in page_pts:
                    if pt[2] == y1 and lo <= pt[1] <= hi:
                        union(seg_p1, pt)

    if not components_sch:
        return None

    auto_idx = 1
    root_names: dict[tuple[str, int, int], str] = {}
    for root_k, nname in pt_net.items():
        root_names[find(root_k)] = nname

    root_pin_counts: dict[tuple[str, int, int], int] = {}
    islands_by_name: dict[str, set[tuple[str, int, int]]] = {}
    for _cid, _pnum, pt in pending_pins:
        r = find(pt)
        root_pin_counts[r] = root_pin_counts.get(r, 0) + 1

    for cid, pnum, pt in pending_pins:
        r = find(pt)
        nname = root_names.get(r, "")
        if not nname and root_pin_counts.get(r, 0) >= 2:
            nname = f"$AUTO_NET_{auto_idx}"
            auto_idx += 1
            root_names[r] = nname
        components_sch[cid]["pinInfoMap"][pnum]["net"] = nname
        components_sch[cid]["pinInfoMap"][pnum]["wire_island"] = r
        if nname:
            islands_by_name.setdefault(nname.upper(), set()).add(r)

    # Only trust pure schematic extraction if at least one multi-pin net was wired on SCH_PAGE
    has_real_nets = any(
        bool(pinfo.get("net"))
        for comp in components_sch.values()
        for pinfo in (comp.get("pinInfoMap") or {}).values()
    )
    labels_by_root: dict[tuple[str, int, int], set[str]] = {}
    for point, label in net_labels:
        labels_by_root.setdefault(find(point), set()).add(label.upper())
    conflicts = [
        {"page": root[0], "nets": sorted(labels)}
        for root, labels in labels_by_root.items() if len(labels) > 1
    ]
    native_islands = {(name.upper(), find(point)) for point, name in native_labels}
    native_opens = [
        {"net": name, "pages": sorted({root[0] for root in roots if (name, root) not in native_islands})}
        for name, roots in sorted(islands_by_name.items())
        if len(roots) > 1 and any((name, root) not in native_islands for root in roots)
    ]
    physical_units: dict[tuple[str, str, str], str] = {}
    for cid, key in unit_key_by_id.items():
        first = physical_units.setdefault(key, cid)
        if first == cid:
            continue
        physical = components_sch[first]["pinInfoMap"]
        unit = components_sch[cid]["pinInfoMap"]
        if unit and not physical.keys() & unit.keys():
            physical.update(unit)
            del components_sch[cid]
    return {"components": components_sch, "net_conflicts": conflicts, "native_net_opens": native_opens} if has_real_nets else None


def _variant_exists(project_path: Path, name: str) -> bool:
    folder = project_path.parent if project_path.is_file() else project_path
    for path in folder.rglob("*.evar"):
        text = path.read_text(encoding="utf-8", errors="replace")
        try:
            obj = json.loads(text)
            if isinstance(obj, dict) and name in (obj.get("variants") or {}):
                return True
        except json.JSONDecodeError:
            for line in text.splitlines():
                if "||" in line:
                    try:
                        item = json.loads(line.split("||", 1)[1].removesuffix("|"))
                    except json.JSONDecodeError:
                        continue
                    if isinstance(item, dict) and name in (item.get("name"), item.get("variant")):
                        return True
    return False


def _load_variant_dnp_set(project_path: Path, variant_name: str | None = None) -> set[str]:
    """Extract DNP designators from `.evar` files or JSON variant specs if present."""
    dnp: set[str] = set()
    p = project_path.parent if project_path.is_file() else project_path
    if not p.is_dir():
        return dnp
    for ev in sorted(p.rglob("*.evar")):
        txt = ev.read_text(encoding="utf-8", errors="replace").strip()
        if not txt:
            continue
        try:
            obj = json.loads(txt)
            if isinstance(obj, dict):
                variants = obj.get("variants") or {}
                if variant_name and variant_name in variants:
                    vbody = variants[variant_name]
                    if isinstance(vbody, dict):
                        dnp.update(str(x).strip() for x in (vbody.get("dnp") or []))
                elif isinstance(obj.get("dnp"), list):
                    dnp.update(str(x).strip() for x in obj["dnp"])
        except json.JSONDecodeError:
            for line in txt.splitlines():
                if "||" not in line:
                    continue
                _h, rest = line.split("||", 1)
                b_str = rest[:-1] if rest.endswith("|") else rest
                try:
                    b = json.loads(b_str)
                except json.JSONDecodeError:
                    continue
                if isinstance(b, dict):
                    vname = str(b.get("name") or b.get("variant") or "")
                    if variant_name and vname and vname != variant_name:
                        continue
                    if b.get("fitted") is False or b.get("addIntoBom") is False:
                        des = str(b.get("designator") or b.get("Designator") or "").strip()
                        if des:
                            dnp.add(des)
    return dnp


def _copper_layer_gerber_filename(lid: int) -> str:
    if lid == 1:
        return "Gerber_TopLayer.GTL"
    if lid == 2:
        return "Gerber_BottomLayer.GBL"
    if 15 <= lid <= 46:
        idx = lid - 14
        return f"Gerber_InnerLayer{idx}.G{idx}"
    return f"Gerber_Layer{lid}.GBR"


def _classify_gerber_copper_layer(filename: str) -> int | None:
    name = Path(filename).name.lower()
    ext = Path(filename).suffix.lower()
    if any(k in name for k in ("mask", "silk", "paste", "outline", "gko", "gm1", "gts", "gbs", "gto", "gbo", "gtp", "gbp", "drl")):
        return None
    if ext == ".gtl" or "toplayer" in name or "top_layer" in name or name.endswith("_top.gbr"):
        return 1
    if ext == ".gbl" or "bottomlayer" in name or "bottom_layer" in name or name.endswith("_bot.gbr"):
        return 2
    m_ext_g = re.fullmatch(r"\.g(\d{1,2})", ext)
    if m_ext_g:
        idx = int(m_ext_g.group(1))
        if 1 <= idx <= 32:
            return 14 + idx
    m_ext_gp = re.fullmatch(r"\.gp(\d{1,2})", ext)
    if m_ext_gp:
        idx = int(m_ext_gp.group(1))
        if 1 <= idx <= 32:
            return 14 + idx
    m_ext_gl = re.fullmatch(r"\.gl(\d{1,2})", ext)
    if m_ext_gl:
        idx = int(m_ext_gl.group(1)) - 1
        if 1 <= idx <= 32:
            return 14 + idx
    m_inner = re.search(r"inner(?:_?layer)?_?(\d{1,2})(?!\d)", name)
    if m_inner:
        idx = int(m_inner.group(1))
        if 1 <= idx <= 32:
            return 14 + idx
    return None


def _parse_tabular_text(text: str) -> list[dict[str, str]]:
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return []
    delim = "\t" if "\t" in lines[0] else ","
    reader = csv.DictReader(io.StringIO("\n".join(lines)), delimiter=delim)
    out: list[dict[str, str]] = []
    for row in reader:
        clean = {str(k or "").strip().lstrip("\ufeff"): str(v or "").strip() for k, v in row.items() if k is not None}
        if any(clean.values()):
            out.append(clean)
    return out


def parse_bom_text(text: str) -> list[dict[str, Any]]:
    rows = _parse_tabular_text(text)
    parsed: list[dict[str, Any]] = []
    for r in rows:
        des_raw = (
            r.get("Designator")
            or r.get("位号")
            or r.get("RefDes")
            or r.get("Reference")
            or ""
        )
        refs = [x.strip() for x in re.split(r"[,;\s]+", des_raw) if x.strip()]
        if not refs:
            continue
        parsed.append(
            {
                "designators": refs,
                "mpn": r.get("Manufacturer Part") or r.get("型号") or r.get("Comment") or "",
                "lcsc": r.get("LCSC Part Name") or r.get("Supplier Part") or r.get("立创商城编号") or r.get("LCSC") or "",
                "value": r.get("Value") or r.get("值") or r.get("Comment") or "",
            }
        )
    return parsed


def parse_cpl_text(text: str) -> list[dict[str, Any]]:
    rows = _parse_tabular_text(text)
    parsed: list[dict[str, Any]] = []
    for r in rows:
        des = r.get("Designator") or r.get("位号") or r.get("Ref") or ""
        if not des:
            continue
        rx = r.get("Mid X") or r.get("Center-X(mm)") or r.get("X") or r.get("X坐标") or "0"
        ry = r.get("Mid Y") or r.get("Center-Y(mm)") or r.get("Y") or r.get("Y坐标") or "0"
        layer_s = (r.get("Layer") or r.get("层") or r.get("Side") or "Top").strip()
        rot_s = r.get("Rotation") or r.get("角度") or r.get("Angle") or "0"

        def _num_mm(val_s: str) -> float:
            s = val_s.strip().lower()
            is_mil = "mil" in s
            m = re.search(r"[+-]?\d+(?:\.\d+)?", s)
            v = float(m.group(0)) if m else 0.0
            return v * MIL_TO_MM if is_mil else v

        m_rot = re.search(r"[+-]?\d+(?:\.\d+)?", rot_s)
        rot_deg = float(m_rot.group(0)) % 360.0 if m_rot else 0.0
        side = 2 if layer_s.upper().startswith(("B", "底")) else 1
        parsed.append(
            {
                "designator": des.strip(),
                "x_mm": _num_mm(rx),
                "y_mm": _num_mm(ry),
                "layer_id": side,
                "rotation_deg": rot_deg,
            }
        )
    return parsed


def load_fab_package(
    *,
    gerber_path: Path | None = None,
    bom_path: Path | None = None,
    cpl_path: Path | None = None,
) -> FabPackage:
    pkg = FabPackage()
    if gerber_path is not None:
        files_raw: list[tuple[str, bytes]] = []
        if gerber_path.is_file() and gerber_path.suffix.lower() == ".zip":
            raw_zip = gerber_path.read_bytes()
            pkg.hashes["gerber_zip"] = sha(raw_zip)
            try:
                with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
                    if zf.comment == b"agent-eda-flow/fixture":
                        pkg.source_kind = "fixture_export"
                    for member in zf.infolist():
                        if not member.is_dir():
                            files_raw.append((member.filename, zf.read(member)))
            except (zipfile.BadZipFile, RuntimeError, NotImplementedError):
                pkg.issues.append(("FAB_INVALID_ARCHIVE", "error", gerber_path.name))
        elif gerber_path.is_dir():
            for sub in sorted(gerber_path.rglob("*")):
                if sub.is_file():
                    files_raw.append((sub.relative_to(gerber_path).as_posix(), sub.read_bytes()))
        pkg.files = sorted((name, sha(raw)) for name, raw in files_raw)
        pkg.hashes["fab"] = digest(pkg.files)
        if not files_raw:
            pkg.issues.append(("FAB_NO_FILES", "warning", gerber_path.name))
        drill_groups: list[tuple[str, list[DrillHit]]] = []
        for fname, raw in sorted(files_raw):
            ext = Path(fname).suffix.lower()
            low = Path(fname).name.lower()
            if ext in {".drl", ".xln"} or low.startswith("drill_"):
                txt = _decode_text_bytes(raw)
                try:
                    drill_groups.append((Path(fname).name, parse_excellon_drill(txt, fname)))
                except UnknownDrill as exc:
                    pkg.issues.append((exc.code, "warning", f"{fname}:{exc.line}"))
                except (ValueError, OverflowError):
                    pkg.issues.append(("FAB_INVALID_DRILL", "error", fname))
                continue
            lid = _classify_gerber_copper_layer(fname)
            if lid is not None:
                txt = _decode_text_bytes(raw)
                if lid in pkg.copper_layers:
                    pkg.copper_layers[lid].errors.add("FAB_DUPLICATE_COPPER_LAYER")
                    continue
                try:
                    pkg.copper_layers[lid] = parse_rs274x_gerber(txt, lid, fname)
                except (ValueError, OverflowError):
                    pkg.issues.append(("FAB_INVALID_GERBER", "error", fname))
            elif ext in {".gbr", ".ger", ".pho"} and "FileFunction,Copper" in _decode_text_bytes(raw):
                pkg.issues.append(("FAB_UNKNOWN_COPPER_LAYER", "warning", fname))
        if files_raw and not pkg.copper_layers:
            pkg.issues.append(("FAB_NO_COPPER", "warning", gerber_path.name))

        # EasyEDA Pro v4.1 bundles both combined `Drill_PTH_Through.DRL` and an identical
        # via-only mirror `Drill_PTH_Through_Via.DRL` whose hits are 100% contained in the
        # combined PTH file; drop only pure subset via-mirror files.
        group_sets = [
            (gname, ghits, {h.key() for h in ghits})
            for gname, ghits in drill_groups
        ]
        for idx_g, (gname, ghits, gset) in enumerate(group_sets):
            if (
                "via" in gname.lower()
                and len(gset) == len(ghits) >= 1
                and all(h.plated for h in ghits)
                and any(
                    idx_o != idx_g
                    and "via" not in oname.lower()
                    and len(oset) >= len(gset)
                    and gset.issubset(oset)
                    for idx_o, (oname, _oh, oset) in enumerate(group_sets)
                )
            ):
                continue
            pkg.drills.extend(ghits)

    if bom_path is not None and bom_path.is_file():
        raw = bom_path.read_bytes()
        pkg.hashes["bom"] = sha(raw)
        pkg.bom_rows = parse_bom_text(_decode_text_bytes(raw))
    elif bom_path is not None:
        pkg.issues.append(("FAB_MISSING_BOM", "warning", bom_path.name))
    if cpl_path is not None and cpl_path.is_file():
        raw = cpl_path.read_bytes()
        pkg.hashes["cpl"] = sha(raw)
        pkg.cpl_rows = parse_cpl_text(_decode_text_bytes(raw))
    elif cpl_path is not None:
        pkg.issues.append(("FAB_MISSING_CPL", "warning", cpl_path.name))
    return pkg


def synthesize_golden_fab_package(pcb: ParsedPcb, enet: dict[str, Any] | None = None, dnp_set: set[str] | None = None) -> FabPackage:
    """Synthesize an exact in-memory `FabPackage` (RS-274X copper + Excellon drills + BOM + CPL) from `ParsedPcb`."""
    dnp = dnp_set or set()
    pkg = FabPackage(bom_rows=[], cpl_rows=[], source_kind="fixture")

    active_lids = active_copper_layers(pcb)
    for lid in active_lids:
        pkg.copper_layers[lid] = GerberLayerData(layer_id=lid, filename=_copper_layer_gerber_filename(lid))

    for des, comp in sorted(pcb.components.items()):
        is_mech = bool(IGNORED_MECH_RE.match(des))
        fitted = comp.add_into_bom and (des not in dnp) and not is_mech
        if fitted:
            assert pkg.bom_rows is not None and pkg.cpl_rows is not None
            pkg.bom_rows.append(
                {
                    "designators": [des],
                    "mpn": comp.mpn,
                    "lcsc": comp.lcsc,
                    "value": comp.value,
                }
            )
            has_smd = any(p.hole_d <= 0.1 for p in comp.pads)
            if has_smd or comp.pads:
                pkg.cpl_rows.append(
                    {
                        "designator": des,
                        "x_mm": comp.x * MIL_TO_MM,
                        "y_mm": comp.y * MIL_TO_MM,
                        "layer_id": comp.layer_id,
                        "rotation_deg": comp.angle % 360.0,
                    }
                )
        for p in comp.pads:
            target_lids = active_lids if p.layer_id == 12 else ([p.layer_id] if p.layer_id in pkg.copper_layers else [])
            for tlid in target_lids:
                pkg.copper_layers[tlid].flashes.append(
                    GerberFlash(
                        x_mm=p.x * MIL_TO_MM,
                        y_mm=p.y * MIL_TO_MM,
                        w_mm=max(0.15, p.width * MIL_TO_MM),
                        h_mm=max(0.15, p.height * MIL_TO_MM),
                        shape="R",
                    )
                )
            if p.layer_id == 12 or p.hole_d > 0.1:
                hd = max(0.3, p.hole_d * MIL_TO_MM)
                pkg.drills.append(DrillHit(p.x * MIL_TO_MM, p.y * MIL_TO_MM, hd, True, "Drill_PTH_Through.DRL"))

    for t in pcb.tracks:
        if t.layer_id in pkg.copper_layers:
            pkg.copper_layers[t.layer_id].segments.append(
                GerberSegment(
                    t.x1 * MIL_TO_MM,
                    t.y1 * MIL_TO_MM,
                    t.x2 * MIL_TO_MM,
                    t.y2 * MIL_TO_MM,
                    max(0.10, t.width * MIL_TO_MM),
                )
            )

    for v in pcb.vias:
        for lid in active_lids:
            pkg.copper_layers[lid].flashes.append(
                GerberFlash(v.x * MIL_TO_MM, v.y * MIL_TO_MM, max(0.3, v.via_d * MIL_TO_MM), max(0.3, v.via_d * MIL_TO_MM), "C")
            )
        pkg.drills.append(
            DrillHit(v.x * MIL_TO_MM, v.y * MIL_TO_MM, max(0.2, v.hole_d * MIL_TO_MM), True, "Drill_PTH_Through_Via.DRL")
        )

    _ = enet
    return pkg


def export_golden_fab_bundle(project_path: Path, out_dir: Path) -> dict[str, Any]:
    """Export a deterministic offline RS-274X Gerber ZIP + BOM CSV + UTF-16LE CPL fixture from `.eprj3`."""
    docs = load_project_docs(project_path)
    pcb = parse_pcb_from_docs(docs)
    enet = extract_enet_from_project(project_path)
    dnp = _load_variant_dnp_set(project_path)
    pkg = synthesize_golden_fab_package(pcb, enet, dnp)

    out_dir.mkdir(parents=True, exist_ok=True)
    gerber_zip = out_dir / "Gerber_Bundle.zip"

    with zipfile.ZipFile(gerber_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.comment = b"agent-eda-flow/fixture"
        bx1, by1, bx2, by2 = [v * MIL_TO_MM for v in pcb.board_bbox]
        gko = "\n".join(
            [
                "%MOMM*%",
                "%FSLAX44Y44*%",
                "%ADD10C,0.2000*%",
                "D10*",
                f"X{int(round(bx1 * 10000))}Y{int(round(by1 * 10000))}D02*",
                f"X{int(round(bx2 * 10000))}Y{int(round(by1 * 10000))}D01*",
                f"X{int(round(bx2 * 10000))}Y{int(round(by2 * 10000))}D01*",
                f"X{int(round(bx1 * 10000))}Y{int(round(by2 * 10000))}D01*",
                f"X{int(round(bx1 * 10000))}Y{int(round(by1 * 10000))}D01*",
                "M02*",
            ]
        )
        zf.writestr("Gerber_BoardOutlineLayer.GKO", gko)

        for lid, ldata in sorted(pkg.copper_layers.items()):
            lines = ["%MOMM*%", "%FSLAX44Y44*%"]
            ap_map: dict[tuple[str, int, int], int] = {}
            next_code = 10

            def _get_ap(
                shape: str,
                w: float,
                h: float,
                _ap: dict[tuple[str, int, int], int] = ap_map,
                _ln: list[str] = lines,
            ) -> int:
                nonlocal next_code
                key = (shape, int(round(w * 1000)), int(round(h * 1000)))
                if key not in _ap:
                    _ap[key] = next_code
                    if shape == "C":
                        _ln.append(f"%ADD{next_code}C,{w:.4f}*%")
                    else:
                        _ln.append(f"%ADD{next_code}R,{w:.4f}X{h:.4f}*%")
                    next_code += 1
                return _ap[key]

            body_cmds: list[str] = []
            for fl in ldata.flashes:
                c = _get_ap(fl.shape if fl.shape in {"C", "R"} else "R", fl.w_mm, fl.h_mm)
                body_cmds.append(f"D{c}*")
                body_cmds.append(f"X{int(round(fl.x_mm * 10000))}Y{int(round(fl.y_mm * 10000))}D03*")
            for seg in ldata.segments:
                c = _get_ap("C", seg.width_mm, seg.width_mm)
                body_cmds.append(f"D{c}*")
                body_cmds.append(f"X{int(round(seg.x1_mm * 10000))}Y{int(round(seg.y1_mm * 10000))}D02*")
                body_cmds.append(f"X{int(round(seg.x2_mm * 10000))}Y{int(round(seg.y2_mm * 10000))}D01*")
            body_cmds.append("M02*")
            zf.writestr(_copper_layer_gerber_filename(lid), "\n".join([*lines, *body_cmds]))

        drl_lines = ["M48", "METRIC,TZ", "T01C0.307", "%", "T01"]
        for d in pkg.drills:
            if d.plated:
                drl_lines.append(f"X{d.x_mm:.3f}Y{d.y_mm:.3f}")
        drl_lines.append("M30")
        zf.writestr("Drill_PTH_Through.DRL", "\n".join(drl_lines))

    bom_csv = out_dir / "BOM.csv"
    with bom_csv.open("w", encoding="utf-8-sig", newline="") as bf:
        w = csv.writer(bf)
        w.writerow(["Comment", "Designator", "Footprint", "LCSC Part Name"])
        for r in pkg.bom_rows or []:
            w.writerow([r["value"] or r["mpn"], ",".join(r["designators"]), "", r["lcsc"]])

    cpl_csv = out_dir / "CPL_UTF16LE.csv"
    cpl_lines = ["Designator\tMid X\tMid Y\tLayer\tRotation"]
    for r in pkg.cpl_rows or []:
        side_str = "Bottom" if r["layer_id"] == 2 else "Top"
        cpl_lines.append(f"{r['designator']}\t{r['x_mm']:.4f}mm\t{r['y_mm']:.4f}mm\t{side_str}\t{r['rotation_deg']:.1f}")
    cpl_csv.write_bytes(("\ufeff" + "\r\n".join(cpl_lines) + "\r\n").encode("utf-16-le"))

    return {
        "gerber_zip": str(gerber_zip.resolve()),
        "bom_csv": str(bom_csv.resolve()),
        "cpl_csv": str(cpl_csv.resolve()),
    }


def _is_non_polar_2pin(des: str, mpn: str, val: str, pin_count: int) -> bool:
    if pin_count != 2 or not NON_POLAR_2PIN_RE.match(des):
        return False
    if POLARIZED_MPN_RE.search(mpn or "") or POLARIZED_MPN_RE.search(val or ""):
        return False
    return True


def _endpoint_token(des: str, pin: str, non_polar_set: set[str]) -> str:
    if des in non_polar_set:
        return f"{des}.*"
    return f"{des}.{pin}"


def _build_net_groups_from_enet(enet: dict[str, Any], non_polar_set: set[str]) -> dict[str, list[str]]:
    nets: dict[str, set[tuple[str, str]]] = {}
    for _cid, comp in (enet.get("components") or {}).items():
        props = comp.get("props") or {}
        des = str(props.get("Designator") or "").strip()
        if not des or IGNORED_MECH_RE.match(des):
            continue
        for pnum, pinfo in (comp.get("pinInfoMap") or {}).items():
            net = str((pinfo or {}).get("net") or "").strip()
            if not net or net.upper() in {"NC", "N/C", "NO_CONNECT"}:
                continue
            nets.setdefault(net, set()).add((des, str(pnum).strip()))
    return {
        k: sorted(_endpoint_token(des, pin, non_polar_set) for des, pin in pairs)
        for k, pairs in nets.items()
        if len(pairs) >= 2
    }


def _build_net_groups_from_pcb(pcb: ParsedPcb, non_polar_set: set[str]) -> dict[str, list[str]]:
    nets: dict[str, set[tuple[str, str]]] = {}
    for des, comp in pcb.components.items():
        if IGNORED_MECH_RE.match(des):
            continue
        for p in comp.pads:
            net = (p.net or "").strip()
            if not net or net.upper() in {"NC", "N/C", "NO_CONNECT"}:
                continue
            nets.setdefault(net, set()).add((des, str(p.num).strip()))
    return {
        k: sorted(_endpoint_token(des, pin, non_polar_set) for des, pin in pairs)
        for k, pairs in nets.items()
        if len(pairs) >= 2
    }


def _decide_signoff(report: dict, *, strict: bool, full_stack: bool = False) -> dict:
    """Materialize gate coverage before any compact CLI or MCP projection."""
    summary = report["summary"]
    flags = set(report["unmeasured_gates"])
    gates = dict(FAB_GATE_PREFIXES)
    if summary.get("internal_pcb_lvs_verified"):
        gates["S2_5_INTERNAL_LVS"] = gates.pop("S3_GERBER_ARTWORK_CONNECTIVITY")
    optional = set() if strict else {"S3_EXTERNAL_GERBER_FILES", "S4_BOM_RECONCILIATION",
                                     "S4_CPL_POSE_AND_VARIANT"}
    required = (set(gates) | flags) - optional
    rows = []
    errors = [f for f in report["findings"] if f["severity"] in {"error", "blocker"}]
    for f in errors:
        key = f.get("code") or f.get("rule", "SIGNOFF_ERROR")
        required.add(key)
        rows.append(check(key, False, **{k: f[k] for k in
                          ("ref", "layer", "nets", "pins", "x_mm", "y_mm", "bbox_mm", "evidence", "objects", "line", "command", "review") if k in f}))
    if report.get("native_batch"):
        required.add("NATIVE_EVIDENCE")
        rows.append(check("NATIVE_EVIDENCE", True, batch=report["native_batch"]["id"]))
    if report.get("release_review",{}).get("approval_matches"):
        required.add("RELEASE_APPROVAL")
        rows.append(check("RELEASE_APPROVAL",True))
    if report.get("artwork",{}).get("plane_verification",{}).get("intent")=="declared":
        required.add("REFERENCE_PLAN")
        rows.append(check("REFERENCE_PLAN",not any(f.get("code") in {"FAB_REFERENCE_SPLIT","FAB_SIGNAL_PATH_MISSING","FAB_RETURN_PATH_GAP"} for f in errors)))
    for key in sorted(set(gates) | flags):
        if key in flags:
            rows.append(check(key, None, reason="missing or unsupported evidence"))
            continue
        prefix = gates[key]
        rows.append(check(key, not any(str(e.get("code", "")).startswith(prefix) for e in errors)))
    if "double_reload_idempotent" in summary:
        required.add("DISK_PARITY")
        rows.append(check("DISK_PARITY", summary["double_reload_idempotent"]))
    if full_stack:
        for key in STACK_CHECKS:
            required.add(key)
            value = summary.get(key)
            rows.append(check(key, None if value is None else (value == 0 if key.endswith("_errors") else value)))
    report.update(decide(report["scope"], report["source_kind"], required, rows, report["input_hashes"]))
    summary.update(blocker_count=sum(f["severity"] == "blocker" for f in errors),
                   error_count=sum(f["severity"] == "error" for f in errors),
                   warning_count=sum(f["severity"] == "warning" for f in report["findings"]),
                   all_gates_passed=report["passed"], missing_count=len(report["missing"]))
    return report


def verify_tapeout_package(
    pcb: ParsedPcb,
    s1_enet: dict[str, Any] | None,
    fab: FabPackage | None = None,
    *,
    dnp_set: set[str] | None = None,
    require_full_fab: bool = False,
    grid_res_mm: float = 0.05,
    bridge_rules: tuple[dict, ...] = (),
    detail_path: Path | None = None,
    reference: FabPackage | None = None,
    plane_plan: dict | None = None,
) -> dict[str, Any]:
    """Run deterministic 4-source tapeout sign-off across S1 (SCH), S2 (PCB), S3 (Gerber/Drill), and S4 (BOM/CPL)."""
    dnp = set(dnp_set or set())
    findings: list[dict[str, Any]] = []
    unmeasured_gates: list[str] = []

    def add(code: str, severity: str, item: str, x_mm: float, y_mm: float, msg: str) -> None:
        # File and layer coverage issues have no measured contact point.
        rx = None if code.startswith("FAB_") else round(x_mm, 3)
        ry = None if code.startswith("FAB_") else round(y_mm, 3)
        findings.append(
            {
                "code": code,
                "severity": severity,
                "item": item,
                "ref": item,
                "x_mm": rx,
                "y_mm": ry,
                "msg": msg,
                "message": msg,
            }
        )

    if fab:
        for code, severity, name in fab.issues:
            add(code, severity, name, 0, 0, f"{code} in {name}")
            if severity == "warning":
                unmeasured_gates.append(code)
                if code not in {"FAB_MISSING_BOM", "FAB_MISSING_CPL"}:
                    unmeasured_gates.append("S3_GERBER_ARTWORK_CONNECTIVITY")
        for lid, layer in sorted(fab.copper_layers.items()):
            gaps = set(layer.gaps)

            for code in sorted(layer.errors | gaps):
                add(code, "error" if code in layer.errors else "warning", layer.filename, 0, 0,
                    f"{code} in layer {lid} ({layer.filename})")
                findings[-1].update(layer=lid, evidence=[layer.filename],
                                    **layer.diagnostics.get(code, {}),
                                    review="Review this command in the original manufacturing layer.")
                if code in gaps:
                    unmeasured_gates.append(code)
            if gaps or layer.errors:
                unmeasured_gates.append("S3_GERBER_ARTWORK_CONNECTIVITY")
                continue
            # Explicit design declarations only. Presence of a stroke is not proof of plane coverage.
            for pour in pcb.pours:
                if (fab.source_kind != "fixture" and pour.layer_id == lid and
                        "SOLID" in pour.name.upper().split("_") and not layer.segments and not layer.regions):
                    add("FAB_REQUIRED_PLANE_EMPTY", "error", layer.filename, 0, 0,
                        f"{pour.name} requires connected copper on layer {lid}, found only flashes or no copper.")
                    findings[-1].update(layer=lid, nets=[pour.net], evidence=[layer.filename])
        if fab.copper_layers and (pcb.vias or any(p.hole_d for c in pcb.components.values() for p in c.pads)) and not fab.drills:
            unmeasured_gates.extend(["FAB_DRILLS", "S3_GERBER_ARTWORK_CONNECTIVITY"])
    if not pcb.components or not any(p.net for c in pcb.components.values() for p in c.pads):
        unmeasured_gates.append("S2_PCB_COMPONENTS")
    non_polar: set[str] = set()
    for des, comp in pcb.components.items():
        if _is_non_polar_2pin(des, comp.mpn, comp.value, len(comp.pads)):
            non_polar.add(des)

    # --- 1. S1 (Pure Schematic) <-> S2 (PCB Pad Netlist) Topological Equivalence ---
    s2_groups = _build_net_groups_from_pcb(pcb, non_polar)
    if s1_enet and s1_enet.get("components"):
        s1_groups = _build_net_groups_from_enet(s1_enet, non_polar)
        s1_partitions = {tuple(v): k for k, v in s1_groups.items()}
        s2_partitions = {tuple(v): k for k, v in s2_groups.items()}
        for part, net_name in sorted(s1_partitions.items()):
            if part not in s2_partitions:
                c_des = part[0].split(".")[0]
                comp_ref = pcb.components.get(c_des)
                cx = (comp_ref.x * MIL_TO_MM) if comp_ref else 0.0
                cy = (comp_ref.y * MIL_TO_MM) if comp_ref else 0.0
                add(
                    "S1_S2_TOPOLOGY_MISMATCH",
                    "error",
                    net_name,
                    cx,
                    cy,
                    f"Schematic net '{net_name}' endpoints {list(part)[:6]} do not match PCB pad topology.",
                )
        for part, net_name in sorted(s2_partitions.items()):
            if part not in s1_partitions and net_name not in s1_groups:
                c_des = part[0].split(".")[0]
                comp_ref = pcb.components.get(c_des)
                cx = (comp_ref.x * MIL_TO_MM) if comp_ref else 0.0
                cy = (comp_ref.y * MIL_TO_MM) if comp_ref else 0.0
                add(
                    "S1_S2_EXTRA_PCB_NET",
                    "error",
                    net_name,
                    cx,
                    cy,
                    f"PCB net '{net_name}' connects {list(part)[:6]} which are not connected in schematic.",
                )
    else:
        unmeasured_gates.append("S1_PURE_SCHEMATIC_TOPOLOGY")

    # --- 2. S3: Gerber & Excellon Physical Copper Artwork Reconstruction ---
    # v1.2.0: Never grant a false PASS to an unrouted or shorted PCB when external Gerber files are omitted!
    # When `fab is None` and `not require_full_fab`, synthesize in-memory physical copper layers directly from
    # `.eprj3` tracks/vias/pours/pads (`S2.5` Internal PCB 3D Copper LVS) so every unrouted airwire (`ARTWORK_OPEN`)
    # or physical short (`ARTWORK_SHORT`) fails sign-off deterministically.
    artwork = {}
    internal_lvs_used = False
    lvs_fab = fab
    if lvs_fab is None or not lvs_fab.copper_layers:
        if require_full_fab or (fab and "S3_GERBER_ARTWORK_CONNECTIVITY" in unmeasured_gates):
            unmeasured_gates.append("S3_GERBER_ARTWORK_CONNECTIVITY")
        else:
            unmeasured_gates.append("S3_EXTERNAL_GERBER_FILES")
            lvs_fab = synthesize_golden_fab_package(pcb, s1_enet, dnp)
            internal_lvs_used = True

    if lvs_fab is not None and lvs_fab.copper_layers:
        # 2.0 Copper stackup completeness check for external Gerber packages (catches missing G1/G2/G3/G4 inner layers!)
        if not internal_lvs_used:
            expected_cu = set(active_copper_layers(pcb))
            present_cu = set(lvs_fab.copper_layers.keys())
            # Unexpected layers make the ordering ambiguous. A missing layer is a
            # hard failure, but remaining sheets still reveal opens in the supplied package.
            if present_cu - expected_cu:
                unmeasured_gates.append("S3_GERBER_ARTWORK_CONNECTIVITY")
            for extra in sorted(present_cu - expected_cu):
                layer = lvs_fab.copper_layers[extra]
                add("FAB_UNEXPECTED_COPPER_LAYER", "warning", layer.filename, 0, 0,
                    f"Check stack order before using unexpected layer {extra}.")
                findings[-1].update(layer=extra, evidence=[layer.filename])
            for mlid in sorted(expected_cu - present_cu):
                add(
                    "FAB_MISSING_COPPER_LAYER",
                    "error",
                    _copper_layer_gerber_filename(mlid),
                    0.0,
                    0.0,
                    f"Expected PCB copper layer {mlid} ({_copper_layer_gerber_filename(mlid)}) is missing from Gerber fab package "
                    f"(expected {sorted(expected_cu)}, found {sorted(present_cu)}).",
                )
                findings[-1].update(layer=mlid, review="Restore this layer and repeat the full connectivity check.")

        # 2a. Duplicate drill check (within & across Excellon files)
        seen_drills: dict[tuple[int, int], DrillHit] = {}
        dup_drills = 0
        for dh in lvs_fab.drills:
            dkey = (int(round(dh.x_mm / 0.015)), int(round(dh.y_mm / 0.015)))
            if dkey in seen_drills:
                dup_drills += 1
                if dup_drills <= 10:
                    prev = seen_drills[dkey]
                    add(
                        "DRILL_DUPLICATE_HIT",
                        "error",
                        f"{dh.source_file} vs {prev.source_file}",
                        dh.x_mm,
                        dh.y_mm,
                        f"Duplicate drill coordinate ({dh.x_mm:.3f}, {dh.y_mm:.3f}) mm across '{prev.source_file}' and '{dh.source_file}'.",
                    )
            else:
                seen_drills[dkey] = dh

        # A disk package never uses expected nets to connect copper, including fixture exports.
        if lvs_fab.source_kind != "fixture":
            if "S3_GERBER_ARTWORK_CONNECTIVITY" not in unmeasured_gates:
                try:
                    from .artwork_lvs import inspect
                except (ImportError, OSError):
                    artwork = {
                        "gap": "FAB_GEOMETRY_BACKEND_MISSING",
                        "location": {
                            "reason": (
                                "Install the geometry extra (Shapely 2.1+) for offline Gerber polygon LVS: "
                                "`uv sync --extra geometry` or `pip install \"agent-eda-flow[geometry]\"`."
                            ),
                            "install_cmd": "uv sync --extra geometry",
                        },
                    }
                else:
                    artwork, conflicts, copper = inspect(pcb, lvs_fab, bridge_rules)
                    if expected_cu - present_cu:
                        artwork["missing_layers"] = sorted(expected_cu - present_cu)
                        for issue in conflicts:
                            issue["review"] = "Incomplete stack. Recheck the supplied layers after restoring missing files."
                    if copper is not None:
                        from shapely.errors import GEOSException

                        from .plane_verification import evaluate
                        try:
                            planes, plane_errors = evaluate(pcb,copper,artwork["terminals"],plane_plan)
                            artwork["plane_verification"] = planes
                            conflicts.extend(plane_errors)
                        except (ValueError,KeyError,TypeError,IndexError,AttributeError,OverflowError,GEOSException) as exc:
                            unmeasured_gates.append("FAB_PLANE_PLAN_UNRESOLVED")
                            add("FAB_PLANE_PLAN_UNRESOLVED","warning","plane plan",0,0,str(exc))
                        try:
                            from .corridor_power_audit import audit_artwork_return_corridor

                            hs_nets_rc = sorted({
                                str(tr.net).strip()
                                for tr in pcb.tracks
                                if tr.net and any(k in str(tr.net).upper() for k in ("USB", "ETH", "TX", "RX", "MIPI", "HDMI", "PCIE", "SDIO", "DQS", "CLK", "DIFF"))
                            })
                            ref_planes_rc = {
                                int(lid): geom
                                for lid, geom in copper.items()
                                if int(lid) != 1 and int(lid) != 2 and geom is not None
                            }
                            if hs_nets_rc and ref_planes_rc:
                                artwork["return_corridor_w78"] = audit_artwork_return_corridor(
                                    pcb, ref_planes_rc, hs_nets_rc
                                )
                        except (ImportError, ValueError, KeyError, TypeError, AttributeError, GEOSException):
                            pass
                    if copper is not None and detail_path and conflicts:
                        from .diff_engine import write_artwork_details
                        artwork["details"] = write_artwork_details(detail_path, pcb, copper, conflicts, reference)
                    findings.extend(conflicts)
                if "gap" in artwork:
                    code = artwork["gap"]
                    where = artwork.get("location", {})
                    hard = artwork.get("hard", False)
                    add(code, "error" if hard else "warning", where.get("file", "artwork"), 0, 0,
                        where.get("reason", f"{code}: inspect the original files before signing off."))
                    findings[-1].update(where)
                    unmeasured_gates.extend([code, "S3_GERBER_ARTWORK_CONNECTIVITY"])
        else:
            # 2b. Rasterize copper onto a 2D union-find grid per layer + plated drill interlayer union
            bx1, by1, bx2, by2 = [v * MIL_TO_MM for v in pcb.board_bbox]
            min_x = bx1 - 2.0
            min_y = by1 - 2.0
            max_x = bx2 + 2.0
            max_y = by2 + 2.0
            span_x = max(5.0, max_x - min_x)
            span_y = max(5.0, max_y - min_y)
            res = max(grid_res_mm, math.sqrt((span_x * span_y) / 3_600_000.0))
            gw = int(math.ceil(span_x / res)) + 2
            gh = int(math.ceil(span_y / res)) + 2

            def _gx(x_mm: float) -> int:
                return max(0, min(gw - 1, int(round((x_mm - min_x) / res))))

            def _gy(y_mm: float) -> int:
                return max(0, min(gh - 1, int(round((y_mm - min_y) / res))))

            uf_parent: dict[tuple[int, int, int], tuple[int, int, int]] = {}

            def _uf_make(node: tuple[int, int, int]) -> None:
                if node not in uf_parent:
                    uf_parent[node] = node

            def _uf_find(node: tuple[int, int, int]) -> tuple[int, int, int]:
                root = node
                while uf_parent[root] != root:
                    root = uf_parent[root]
                cur = node
                while cur != root:
                    nxt = uf_parent[cur]
                    uf_parent[cur] = root
                    cur = nxt
                return root

            def _uf_union(a: tuple[int, int, int], b: tuple[int, int, int]) -> None:
                ra, rb = _uf_find(a), _uf_find(b)
                if ra != rb:
                    uf_parent[rb] = ra

            def _paint_disc(lid: int, cx_mm: float, cy_mm: float, rx_mm: float, ry_mm: float, is_rect: bool) -> None:
                ix0, ix1 = _gx(cx_mm - rx_mm), _gx(cx_mm + rx_mm)
                iy0, iy1 = _gy(cy_mm - ry_mm), _gy(cy_mm + ry_mm)
                anchor: tuple[int, int, int] | None = None
                rr_sq = max(res * 0.75, max(rx_mm, ry_mm)) ** 2
                for iy in range(iy0, iy1 + 1):
                    py = min_y + iy * res
                    for ix in range(ix0, ix1 + 1):
                        px = min_x + ix * res
                        if is_rect:
                            if abs(px - cx_mm) > max(res * 0.55, rx_mm) or abs(py - cy_mm) > max(res * 0.55, ry_mm):
                                continue
                        elif ((px - cx_mm) ** 2 + (py - cy_mm) ** 2) > rr_sq:
                            continue
                        nd = (lid, ix, iy)
                        _uf_make(nd)
                        if anchor is None:
                            anchor = nd
                        else:
                            _uf_union(anchor, nd)

            # Connect neighboring painted cells on each layer
            for lid, ldata in lvs_fab.copper_layers.items():
                for fl in ldata.flashes:
                    _paint_disc(lid, fl.x_mm, fl.y_mm, max(res, fl.w_mm / 2.0), max(res, fl.h_mm / 2.0), fl.shape != "C")
                for seg in ldata.segments:
                    slen = math.hypot(seg.x2_mm - seg.x1_mm, seg.y2_mm - seg.y1_mm)
                    steps = max(1, int(math.ceil(slen / (res * 0.75))))
                    hw = max(res * 0.75, seg.width_mm / 2.0)
                    for k in range(steps + 1):
                        t = k / steps
                        sx = seg.x1_mm + t * (seg.x2_mm - seg.x1_mm)
                        sy = seg.y1_mm + t * (seg.y2_mm - seg.y1_mm)
                        _paint_disc(lid, sx, sy, hw, hw, False)

            # Merge 4-connected painted neighbors on the same layer
            for lid, ix, iy in list(uf_parent.keys()):
                for dx, dy in ((1, 0), (0, 1)):
                    nb = (lid, ix + dx, iy + dy)
                    if nb in uf_parent:
                        _uf_union((lid, ix, iy), nb)

            # The approximate source-pour model is confined to internal checks and synthetic tests.
            pour_virtual_idx = 0
            for pr in (pcb.pours if lvs_fab.source_kind == "fixture" else ()):
                if pr.layer_id not in lvs_fab.copper_layers or not pr.net:
                    continue
                pour_virtual_idx += 1
                vnode = (-pour_virtual_idx, 0, 0)
                _uf_make(vnode)
                px1, py1, px2, py2 = [v * MIL_TO_MM for v in pr.bbox]
                for comp in pcb.components.values():
                    for p in comp.pads:
                        if p.net == pr.net and p.layer_id in {pr.layer_id, 12}:
                            pmx, pmy = p.x * MIL_TO_MM, p.y * MIL_TO_MM
                            if px1 <= pmx <= px2 and py1 <= pmy <= py2:
                                cnode = (pr.layer_id, _gx(pmx), _gy(pmy))
                                if cnode in uf_parent:
                                    _uf_union(vnode, cnode)
                for dh in lvs_fab.drills:
                    if dh.plated and px1 <= dh.x_mm <= px2 and py1 <= dh.y_mm <= py2:
                        # Only bridge drill to pour if a matching-net via/pad sits at this drill coordinate
                        near_same_net = any(
                            v.net == pr.net and math.hypot(v.x * MIL_TO_MM - dh.x_mm, v.y * MIL_TO_MM - dh.y_mm) <= 0.12
                            for v in pcb.vias
                        )
                        if near_same_net:
                            cnode = (pr.layer_id, _gx(dh.x_mm), _gy(dh.y_mm))
                            if cnode in uf_parent:
                                _uf_union(vnode, cnode)

            # Merge across copper layers at plated drill hits
            copper_lids = sorted(lvs_fab.copper_layers)
            for dh in lvs_fab.drills:
                if not dh.plated:
                    continue
                ix, iy = _gx(dh.x_mm), _gy(dh.y_mm)
                hit_nodes: list[tuple[int, int, int]] = []
                for lid in copper_lids:
                    for ox, oy in ((0, 0), (1, 0), (-1, 0), (0, 1), (0, -1)):
                        cand = (lid, ix + ox, iy + oy)
                        if cand in uf_parent:
                            hit_nodes.append(cand)
                            break
                for k in range(1, len(hit_nodes)):
                    _uf_union(hit_nodes[0], hit_nodes[k])

            # Sample each PCB pad against physical copper flash & island ID
            pad_islands: dict[tuple[str, str], tuple[int, int, int]] = {}
            island_to_nets: dict[tuple[int, int, int], set[str]] = {}
            net_to_islands: dict[str, set[tuple[int, int, int]]] = {}

            for des, comp in sorted(pcb.components.items()):
                if IGNORED_MECH_RE.match(des):
                    continue
                for p in comp.pads:
                    px_mm, py_mm = p.x * MIL_TO_MM, p.y * MIL_TO_MM
                    check_lids = copper_lids if p.layer_id == 12 else ([p.layer_id] if p.layer_id in lvs_fab.copper_layers else [])
                    if not check_lids:
                        continue

                    # Check nearest flash offset
                    min_flash_d = 999.0
                    for lid in check_lids:
                        for fl in lvs_fab.copper_layers[lid].flashes:
                            d = math.hypot(fl.x_mm - px_mm, fl.y_mm - py_mm)
                            if d < min_flash_d:
                                min_flash_d = d
                    search_r = max(0.30, 0.6 * min(p.width, p.height) * MIL_TO_MM)
                    if min_flash_d > search_r:
                        add(
                            "ARTWORK_PAD_NO_COPPER",
                            "error",
                            f"{des}.{p.num}",
                            px_mm,
                            py_mm,
                            f"Pad {des}.{p.num} has no Gerber flash within {search_r:.2f} mm (nearest={min_flash_d:.2f} mm).",
                        )
                        continue
                    if min_flash_d > 0.14:
                        add(
                            "ARTWORK_PAD_OFFSET",
                            "error",
                            f"{des}.{p.num}",
                            px_mm,
                            py_mm,
                            f"Pad {des}.{p.num} Gerber flash is shifted by {min_flash_d:.3f} mm (> 0.140 mm tolerance).",
                        )

                    # Sample copper island at pad center
                    sampled_root: tuple[int, int, int] | None = None
                    ix, iy = _gx(px_mm), _gy(py_mm)
                    for lid in check_lids:
                        for ox, oy in ((0, 0), (1, 0), (-1, 0), (0, 1), (0, -1)):
                            cand = (lid, ix + ox, iy + oy)
                            if cand in uf_parent:
                                sampled_root = _uf_find(cand)
                                break
                        if sampled_root is not None:
                            break
                    if sampled_root is None:
                        add(
                            "ARTWORK_PAD_NO_COPPER",
                            "error",
                            f"{des}.{p.num}",
                            px_mm,
                            py_mm,
                            f"Pad {des}.{p.num} center sampled 0 copper pixels in Gerber artwork.",
                        )
                        continue

                    pad_islands[(des, str(p.num))] = sampled_root
                    net = (p.net or "").strip()
                    if net and net.upper() not in {"NC", "N/C", "NO_CONNECT"}:
                        island_to_nets.setdefault(sampled_root, set()).add(net)
                        net_to_islands.setdefault(net, set()).add(sampled_root)

            # Detect physical bridges (ARTWORK_SHORT: 1 copper island touches >=2 distinct nets)
            for isl, nset in island_to_nets.items():
                if len(nset) >= 2:
                    joined = " + ".join(sorted(nset))
                    sample_pad = next(
                        (
                            (des, p)
                            for des, c in pcb.components.items()
                            for p in c.pads
                            if pad_islands.get((des, str(p.num))) == isl
                        ),
                        None,
                    )
                    sx = sample_pad[1].x * MIL_TO_MM if sample_pad else 0.0
                    sy = sample_pad[1].y * MIL_TO_MM if sample_pad else 0.0
                    item_lbl = f"{sample_pad[0]}.{sample_pad[1].num}" if sample_pad else joined
                    add(
                        "ARTWORK_SHORT",
                        "blocker",
                        item_lbl,
                        sx,
                        sy,
                        f"Physical Gerber copper bridge shorts {len(nset)} distinct nets together: {joined}.",
                    )

                    pads = [(des, p) for des, c in pcb.components.items() for p in c.pads
                            if pad_islands.get((des, str(p.num))) == isl]
                    findings[-1].update(nets=sorted(nset), pins=sorted(f"{d}.{p.num}" for d, p in pads),
                                        layer=sample_pad[1].layer_id if sample_pad else None,
                                        evidence=sorted({lvs_fab.copper_layers[p.layer_id].filename
                                                         for _, p in pads if p.layer_id in lvs_fab.copper_layers}))

            # Detect physical opens (ARTWORK_OPEN: 1 multi-pad net split across >=2 disconnected copper islands)
            for net, isls in sorted(net_to_islands.items()):
                pad_count = sum(
                    1 for c in pcb.components.values() for p in c.pads if (p.net or "").strip() == net
                )
                if pad_count >= 2 and len(isls) >= 2:
                    sample_pad = next(
                        ((des, p) for des, c in pcb.components.items() for p in c.pads if (p.net or "").strip() == net),
                        None,
                    )
                    sx = sample_pad[1].x * MIL_TO_MM if sample_pad else 0.0
                    sy = sample_pad[1].y * MIL_TO_MM if sample_pad else 0.0
                    add(
                        "ARTWORK_OPEN",
                        "error",
                        net,
                        sx,
                        sy,
                        f"Net '{net}' ({pad_count} pads) is split across {len(isls)} disconnected physical copper islands in Gerber/Drill.",
                    )

    # --- 3. S4: Variant (.evar) x BOM x CPL Assembly Cross-Check ---
    expected_fitted: dict[str, Any] = {}
    expected_dnp: set[str] = set()
    for des, comp in sorted(pcb.components.items()):
        if IGNORED_MECH_RE.match(des):
            continue
        if comp.add_into_bom and des not in dnp:
            expected_fitted[des] = comp
        else:
            expected_dnp.add(des)

    if fab is None or fab.bom_rows is None:
        unmeasured_gates.append("S4_BOM_RECONCILIATION")
    else:
        bom_refs: set[str] = set()
        for r in fab.bom_rows:
            bom_refs.update(r["designators"])
        for des, comp in expected_fitted.items():
            if des not in bom_refs:
                add(
                    "BOM_COMPONENT_MISSING",
                    "error",
                    des,
                    comp.x * MIL_TO_MM,
                    comp.y * MIL_TO_MM,
                    f"Fitted PCB component '{des}' ({comp.mpn or comp.value}) is missing from production BOM.",
                )
        for des in sorted(bom_refs & expected_dnp):
            comp = pcb.components.get(des)
            add(
                "BOM_DNP_LEAK",
                "error",
                des,
                (comp.x * MIL_TO_MM) if comp else 0.0,
                (comp.y * MIL_TO_MM) if comp else 0.0,
                f"DNP / excluded component '{des}' leaked into production BOM.",
            )

    if fab is None or fab.cpl_rows is None:
        unmeasured_gates.append("S4_CPL_POSE_AND_VARIANT")
    else:
        cpl_by_des = {r["designator"]: r for r in fab.cpl_rows}
        for des in sorted(set(cpl_by_des) & expected_dnp):
            r = cpl_by_des[des]
            add(
                "CPL_DNP_LEAK",
                "error",
                des,
                r["x_mm"],
                r["y_mm"],
                f"DNP variant component '{des}' leaked into pick-and-place CPL (causes unintended SMT placement).",
            )
        for des, comp in expected_fitted.items():
            has_smd = any(p.hole_d <= 0.1 for p in comp.pads)
            if has_smd and des not in cpl_by_des:
                add(
                    "CPL_COMPONENT_MISSING",
                    "error",
                    des,
                    comp.x * MIL_TO_MM,
                    comp.y * MIL_TO_MM,
                    f"Fitted SMD component '{des}' is missing from pick-and-place CPL.",
                )
                continue
            if des in cpl_by_des:
                r = cpl_by_des[des]
                if r["layer_id"] != comp.layer_id:
                    add(
                        "CPL_SIDE_MISMATCH",
                        "error",
                        des,
                        r["x_mm"],
                        r["y_mm"],
                        f"Component '{des}' side mismatch: PCB layer={comp.layer_id} vs CPL layer={r['layer_id']}.",
                    )
                ang_diff = abs((r["rotation_deg"] - (comp.angle % 360.0) + 180.0) % 360.0 - 180.0)
                if ang_diff > 1.5:
                    add(
                        "CPL_ROTATION_MISMATCH",
                        "error",
                        des,
                        r["x_mm"],
                        r["y_mm"],
                        f"Component '{des}' rotation mismatch: PCB={comp.angle % 360.0:.1f} deg vs CPL={r['rotation_deg']:.1f} deg (diff={ang_diff:.1f} deg).",
                    )
                pos_err = math.hypot(r["x_mm"] - comp.x * MIL_TO_MM, r["y_mm"] - comp.y * MIL_TO_MM)
                if pos_err > 0.25:
                    add(
                        "CPL_POSITION_MISMATCH",
                        "error",
                        des,
                        r["x_mm"],
                        r["y_mm"],
                        f"Component '{des}' centroid offset {pos_err:.3f} mm between PCB and CPL (> 0.250 mm).",
                    )

    unmeasured_gates = sorted(set(unmeasured_gates))
    hashes = {"geometry": digest(pcb), "schematic": digest(s1_enet), "dnp": digest(dnp),
              "grid": digest(grid_res_mm)}
    if plane_plan is not None and "plane_verification" not in artwork:
        unmeasured_gates=sorted(set(unmeasured_gates)|{"FAB_PLANE_PLAN_UNRESOLVED"})
    if fab:
        hashes.update(fab.hashes)
        hashes["artwork"] = digest({
            lid: layer.semantic() if layer.operations else (layer.flashes, layer.segments, layer.regions)
            for lid, layer in fab.copper_layers.items()
        })
        hashes["drill"] = digest([h.key() for h in fab.drills])
        hashes["bridge_rules"] = digest(bridge_rules)
        if artwork.get("geometry_sha256"):
            hashes["finished_copper"] = artwork["geometry_sha256"]
        hashes["assembly"] = digest([fab.bom_rows, fab.cpl_rows])
    return _decide_signoff({
        "scope": "fabrication" if require_full_fab or (fab and fab.copper_layers) else "design",
        "source_kind": fab.source_kind if fab else ("internal" if internal_lvs_used else "missing"),
        "method": "source_approximation" if internal_lvs_used or (fab and fab.source_kind == "fixture")
                  else ("ordered_artwork_lvs" if fab and fab.copper_layers else "no_artwork"),
        "artwork": artwork,
        "input_hashes": hashes,
        "files": fab.files if fab else [],
        "pcb_title": pcb.title,
        "completeness": "full" if not unmeasured_gates else ("partial_lvs_verified" if internal_lvs_used else "partial"),
        "unmeasured_gates": unmeasured_gates,
        "summary": {
            "pcb_components": len(pcb.components),
            "expected_fitted_count": len(expected_fitted),
            "expected_dnp_count": len(expected_dnp),
            "internal_pcb_lvs_verified": internal_lvs_used,
            "copper_layers_present": sorted(lvs_fab.copper_layers) if lvs_fab else [],
            "copper_layers_verified": sorted(lid for lid, layer in lvs_fab.copper_layers.items()
                                             if not layer.errors and not layer.gaps
                                             and "S3_GERBER_ARTWORK_CONNECTIVITY" not in unmeasured_gates
                                             and not any(f.get("layer") == lid and f["code"].startswith("FAB_")
                                                         for f in findings)) if lvs_fab else [],
            "drill_hits_verified": len(lvs_fab.drills) if lvs_fab else 0,
        },
        "findings": findings,
    }, strict=require_full_fab)


def run_tapeout_signoff_file(
    project_path: Path,
    *,
    gerber_path: Path | None = None,
    bom_path: Path | None = None,
    cpl_path: Path | None = None,
    variant_name: str | None = None,
    self_test_golden: bool = False,
    require_full_fab: bool = False,
    lvs_only: bool = False,
    strict_freshness: bool = True,
    report_md_out: Path | None = None,
    board_plan_path: Path | None = None,
    reference_gerber: Path | None = None,
    native_batch: Path | None = None,
    plane_plan_path: Path | None = None,
    revision: str | None = None,
    release_check: bool = False,
) -> dict[str, Any]:
    """Run full-stack tapeout sign-off (4-source LVS + double-reload parity + ERC/LINT/DRC/Netcheck + PCB 10-gate + provenance)."""
    from .board_plan import load_board_plan
    from .eprj3_bridge import run_eprj3_script, run_full_eprj3_gates
    from .pcb_audit import audit_pcb_file
    from .provenance import (
        MANIFEST_FILENAME,
        check_artifact_freshness,
    )
    from .si_pi_engine import audit_pcb_power_integrity

    proj_p = Path(project_path)
    require_full_fab = require_full_fab or release_check or native_batch is not None
    provenance = check_artifact_freshness(proj_p)

    from .quality_gate import audit_project_quality, runtime_identity

    runtime = runtime_identity()
    sources = project_files(proj_p)
    hashes = {"board": digest(sources), "rules": runtime["implementation_sha256"],
              "dependencies": runtime["dependencies_sha256"], "variant": digest(variant_name)}
    if board_plan_path is not None:
        hashes["board_plan"] = sha(Path(board_plan_path).read_bytes())
    scope = "fabrication" if require_full_fab or gerber_path or self_test_golden else "design"
    design_quality = audit_project_quality(proj_p)
    if design_quality is not None and not design_quality["ok"]:
        return write_report({
            **decide(scope, "internal", {"DESIGN_QUALITY", "LVS"}, [check("DESIGN_QUALITY", False)], hashes),
            "ok": False, "stage": "design-quality", "runtime": runtime, "provenance": provenance,
            "design_quality": design_quality, "summary": {"design_quality_passed": False},
            "findings": [
                {"rule": f"DESIGN_QUALITY_{f['code']}", "severity": "blocker",
                 "ref": f.get("ref", ""), "message": f["message"]}
                for f in design_quality["findings"]
            ],
        }, report_md_out)

    docs_r1 = load_project_docs(proj_p)
    pcb_r1 = parse_pcb_from_docs(docs_r1)
    # Double-reload parity verification: confirm serialized project geometry matches cleanly across independent reads
    docs_r2 = load_project_docs(proj_p)
    pcb_r2 = parse_pcb_from_docs(docs_r2)
    double_reload_idempotent = digest(pcb_r1) == digest(pcb_r2) and sources == project_files(proj_p)
    docs = docs_r2
    pcb = pcb_r2
    s1_enet = _extract_pure_schematic_enet(docs)
    if s1_enet is None:
        s1_enet = extract_enet_from_project(proj_p)
    dnp = _load_variant_dnp_set(proj_p, variant_name=variant_name)

    if self_test_golden and gerber_path is None and bom_path is None and cpl_path is None:
        fab = synthesize_golden_fab_package(pcb, s1_enet, dnp)
    elif gerber_path is not None or bom_path is not None or cpl_path is not None:
        fab = load_fab_package(gerber_path=gerber_path, bom_path=bom_path, cpl_path=cpl_path)
    else:
        fab = None

    plane_plan = None
    if plane_plan_path is not None:
        try:
            raw_plan = Path(plane_plan_path).read_bytes()
            hashes["plane_plan"] = sha(raw_plan)
            plane_plan = json.loads(raw_plan.decode("utf-8-sig")) or {}
        except (OSError,ValueError):
            plane_plan = {}
    report = verify_tapeout_package(
        pcb,
        s1_enet,
        fab,
        plane_plan=plane_plan,
        dnp_set=dnp,
        require_full_fab=require_full_fab,
        detail_path=report_md_out,
        reference=load_fab_package(gerber_path=reference_gerber) if reference_gerber and report_md_out else None,
    )
    report["input_hashes"].update(hashes)
    report.update(runtime=runtime, project_files=sources, variant_name=variant_name,
                  strict_freshness=strict_freshness, lvs_only=lvs_only, require_full_fab=require_full_fab)
    findings = list(report.get("findings") or [])
    summary = dict(report.get("summary") or {})
    lvs_error_count = int(summary.get("blocker_count", 0)) + int(summary.get("error_count", 0))
    summary["lvs_error_count"] = lvs_error_count
    if variant_name and not _variant_exists(proj_p, variant_name):
        report["unmeasured_gates"].append("S4_UNKNOWN_VARIANT")
        report["completeness"] = "partial"
    summary["double_reload_idempotent"] = double_reload_idempotent

    if not double_reload_idempotent:
        findings.append(
            {
                "code": "DOUBLE_RELOAD_MISMATCH",
                "severity": "blocker",
                "ref": pcb.title,
                "x_mm": None,
                "y_mm": None,
                "message": "Double-reload disk parity failed across independent parses of project geometry.",
            }
        )

    if strict_freshness and (provenance.get("stale") or provenance.get("spec_drift")):
        findings.append(
            {
                "code": "STALE_ARTIFACT",
                "severity": "error",
                "ref": proj_p.name,
                "x_mm": None,
                "y_mm": None,
                "message": " | ".join(provenance.get("warnings") or ["Artifact provenance is stale."]),
            }
        )

    sch_gate_failures = 0
    pcb_gate_failures = 0
    is_eprj3_dir = proj_p.is_dir() and any(proj_p.glob("*.eprj3"))

    if (not lvs_only) and is_eprj3_dir:
        drc_options: list[str] | None = None
        fab_cfg: dict[str, Any] | None = None
        bp: Any | None = None
        if board_plan_path is not None:
            bp = load_board_plan(Path(board_plan_path))
            fab_cfg = {
                "min_track_mil": bp.fabrication.min_track_mil,
                "copper_clearance_mil": bp.fabrication.copper_clearance_mil,
                "edge_clearance_mil": bp.fabrication.edge_clearance_mil,
            }
        else:
            m_path = proj_p / MANIFEST_FILENAME
            if m_path.is_file():
                try:
                    m_data = json.loads(m_path.read_text(encoding="utf-8"))
                    if isinstance(m_data, dict):
                        cand_fab = (m_data.get("metadata") or {}).get("fabrication") or m_data.get("fabrication")
                        if isinstance(cand_fab, dict):
                            fab_cfg = cand_fab
                except (OSError, ValueError):
                    fab_cfg = None
        if fab_cfg and all(k in fab_cfg for k in ("min_track_mil", "copper_clearance_mil", "edge_clearance_mil")):
            drc_options = [
                "--routed",
                "--strict",
                "--min-track",
                str(fab_cfg["min_track_mil"]),
                "--clearance",
                str(fab_cfg["copper_clearance_mil"]),
                "--edge",
                str(fab_cfg["edge_clearance_mil"]),
            ]

        eprj3_gates = {}
        netcheck_res = {}
        try:
            eprj3_gates = run_full_eprj3_gates(proj_p, drc_options=drc_options)
            netcheck_res = run_eprj3_script("netcheck", ["--dir", str(proj_p.resolve()), "--json"])
        except (OSError, RuntimeError) as exc:
            report["unmeasured_gates"].append("EPRJ3_TOOL")
            findings.append({"code": "EPRJ3_TOOL", "severity": "warning", "ref": proj_p.name,
                             "message": f"Offline checks unavailable ({type(exc).__name__})"})
        eprj3_gates["netcheck"] = netcheck_res.get("data") or netcheck_res.get("stderr")
        missing_results = [name for name in ("validate", "erc", "lint_layout", "drc")
                           if not isinstance(eprj3_gates.get(name), dict) or not eprj3_gates[name]]
        if netcheck_res.get("ok") is None:
            missing_results.append("netcheck")
        if missing_results:
            report["completeness"] = "partial"
            report["unmeasured_gates"].extend(f"EPRJ3_{key.upper()}" for key in missing_results)
        eprj3_gates["passed"] = bool(eprj3_gates.get("passed")) and bool(netcheck_res.get("ok"))

        pcb_audit_res = audit_pcb_file(proj_p, board_plan=bp)
        pi_res = audit_pcb_power_integrity(pcb)

        val_data = eprj3_gates.get("validate")
        val_errors = len(val_data.get("errors", [])) if isinstance(val_data, dict) else 0

        erc_data = eprj3_gates.get("erc")
        erc_err_list = list(erc_data.get("errors", [])) if isinstance(erc_data, dict) else []
        erc_warn_list = list(erc_data.get("warnings", [])) if isinstance(erc_data, dict) else []
        erc_errors = len(erc_err_list)
        erc_warnings = len(erc_warn_list)

        lint_data = eprj3_gates.get("lint_layout")
        lint_errors = int(lint_data.get("errors", 0)) if isinstance(lint_data, dict) else 0
        lint_warnings = int(lint_data.get("warnings", 0)) if isinstance(lint_data, dict) else 0
        lint_score = int(lint_data.get("score", 0)) if isinstance(lint_data, dict) else 0

        drc_data = eprj3_gates.get("drc")
        drc_errors = int(drc_data.get("errors", 0)) if isinstance(drc_data, dict) else 0
        drc_warnings = int(drc_data.get("warnings", 0)) if isinstance(drc_data, dict) else 0
        drc_score = int(drc_data.get("score", 0)) if isinstance(drc_data, dict) else 0

        netcheck_ok = netcheck_res.get("ok")
        pcb_10gate_passed = bool(pcb_audit_res.get("passed"))
        pcb_10gate_errors = int(pcb_audit_res.get("summary", {}).get("error_count", 0))
        pcb_10gate_warnings = int(pcb_audit_res.get("summary", {}).get("warning_count", 0))

        if val_errors > 0:
            sch_gate_failures += val_errors
            findings.append(
                {
                    "code": "EPRJ3_VALIDATE_ERROR",
                    "severity": "error",
                    "ref": proj_p.name,
                    "x_mm": None,
                    "y_mm": None,
                    "message": f"eprj3 format validate reported {val_errors} error(s).",
                }
            )
        if erc_errors > 0:
            sch_gate_failures += erc_errors
            sample = "; ".join(str(e) for e in erc_err_list[:3])
            findings.append(
                {
                    "code": "EPRJ3_ERC_ERROR",
                    "severity": "error",
                    "ref": proj_p.name,
                    "x_mm": None,
                    "y_mm": None,
                    "message": f"Schematic ERC failed with {erc_errors} error(s): {sample}",
                }
            )
        if "lint_layout" not in missing_results and (lint_errors > 0 or lint_score < 100):
            sch_gate_failures += max(1, lint_errors)
            findings.append(
                {
                    "code": "EPRJ3_LINT_FAIL",
                    "severity": "error",
                    "ref": proj_p.name,
                    "x_mm": None,
                    "y_mm": None,
                    "message": (
                        f"Schematic lint-layout below 100/100 (score={lint_score}, "
                        f"errors={lint_errors}, warnings={lint_warnings})."
                    ),
                }
            )
        if drc_errors > 0:
            pcb_gate_failures += drc_errors
            findings.append(
                {
                    "code": "EPRJ3_DRC_ERROR",
                    "severity": "error",
                    "ref": pcb.title,
                    "x_mm": None,
                    "y_mm": None,
                    "message": f"PCB DRC failed with {drc_errors} error(s) (score={drc_score}/100).",
                }
            )
        if netcheck_ok is False:
            pcb_gate_failures += 1
            findings.append(
                {
                    "code": "EPRJ3_NETCHECK_MISMATCH",
                    "severity": "error",
                    "ref": pcb.title,
                    "x_mm": None,
                    "y_mm": None,
                    "message": "Schematic <-> PCB netcheck reported mismatches.",
                }
            )
        if not pcb_10gate_passed:
            pcb_gate_failures += max(1, pcb_10gate_errors)
            err_codes = sorted(
                {
                    str(f.get("gate") or f.get("code"))
                    for f in (pcb_audit_res.get("findings") or [])
                    if str(f.get("severity", "")).lower() == "error"
                }
            )
            findings.append(
                {
                    "code": "PCB_10GATE_ERROR",
                    "severity": "error",
                    "ref": pcb.title,
                    "x_mm": None,
                    "y_mm": None,
                    "message": (
                        f"PCB 10-gate EMC/DFM audit failed with {pcb_10gate_errors} error(s): "
                        f"{', '.join(err_codes) or 'see pcb_10gate.findings'}."
                    ),
                }
            )

        summary.update(
            {
                "erc_errors": erc_errors,
                "erc_warnings": erc_warnings,
                "lint_score": lint_score,
                "lint_errors": lint_errors,
                "lint_warnings": lint_warnings,
                "drc_errors": drc_errors,
                "drc_warnings": drc_warnings,
                "drc_score": drc_score,
                "netcheck_ok": netcheck_ok,
                "pcb_10gate_passed": pcb_10gate_passed,
                "pcb_10gate_errors": pcb_10gate_errors,
                "pcb_10gate_warnings": pcb_10gate_warnings,
                "sch_gate_failures": sch_gate_failures,
                "pcb_gate_failures": pcb_gate_failures,
                "full_stack_gates_checked": True,
            }
        )
        for key, fields in {"erc": ("erc_errors", "erc_warnings"), "drc": ("drc_errors", "drc_score"),
                            "lint_layout": ("lint_errors", "lint_score")}.items():
            if key in missing_results:
                for field_name in fields:
                    summary[field_name] = None
        if not missing_results and not eprj3_gates["passed"] and not (sch_gate_failures or pcb_gate_failures):
            findings.append({"code": "EPRJ3_GATE_FAILED", "severity": "error", "ref": proj_p.name,
                             "message": "A required offline gate returned failure."})
        report["eprj3_gates"] = eprj3_gates
        report["pcb_10gate"] = {
            "passed": pcb_10gate_passed,
            "summary": pcb_audit_res["summary"],
            "findings": pcb_audit_res["findings"],
        }
        report["power_integrity"] = pi_res
    else:
        summary.update(
            {
                "sch_gate_failures": 0,
                "pcb_gate_failures": 0,
                "full_stack_gates_checked": False,
            }
        )

    if not lvs_only and not is_eprj3_dir:
        report["unmeasured_gates"].append("EPRJ3_FULL_STACK")
        report["completeness"] = "partial"
    report.update(summary=summary, findings=findings, provenance=provenance)
    # Explicit 3D physical review status (honest 3D_UNVERIFIED unless real top+bottom 3D views exist)
    review_3d_status = "3D_UNVERIFIED"
    review_3d_reason = "No verified real 3D top/bottom preview screenshots attached."
    cv_report_cand = proj_p.parent / "client_verify_report.json" if proj_p.is_dir() else None
    if cv_report_cand and cv_report_cand.is_file():
        try:
            cv_data = json.loads(cv_report_cand.read_text(encoding="utf-8-sig"))
            r3 = cv_data.get("review_3d") if isinstance(cv_data, dict) else None
            if isinstance(r3, dict) and r3.get("status") == "VERIFIED":
                review_3d_status = "VERIFIED"
                review_3d_reason = ""
            elif isinstance(r3, dict) and r3.get("reason"):
                review_3d_reason = str(r3["reason"])
        except (OSError, ValueError):
            pass
    report["review_3d"] = {
        "status": review_3d_status,
        "reason": review_3d_reason or None,
    }
    summary["review_3d_status"] = review_3d_status
    # Optional lossless JLCPCB free-prototyping & SMT cost-saving enhancement (never mutates verdict/findings)
    try:
        from .fab_cost_audit import audit_fab_cost_from_parsed

        fc_report = audit_fab_cost_from_parsed(
            pcb,
            s1_enet,
            fab_pkg=fab,
            board_title=pcb.title or proj_p.name,
            sources=[f"project:{proj_p.name}"],
        )
        fc_sum = fc_report["summary"]
        report["fab_cost"] = {
            "free_coupon_eligible": fc_sum["free_coupon_eligible"],
            "free_coupon_verdict": fc_sum["free_coupon_verdict"],
            "free_coupon_tier": fc_sum["free_coupon_tier"],
            "board_size_mm": fc_sum["board_size_mm"],
            "layer_count": fc_sum["layer_count"],
            "smt_sides": fc_sum["smt_sides"],
            "basic_lines": fc_sum["basic_lines"],
            "extended_lines": fc_sum["extended_lines"],
            "hand_solder_lines": fc_sum["hand_solder_lines"],
            "extended_feeder_fee_cny": fc_sum["extended_feeder_fee_cny"],
            "basic_swap_count": fc_sum["basic_swap_count"],
            "defragmentation_groups": fc_sum["defragmentation_groups"],
            "savings_actions_count": fc_sum["savings_actions_count"],
            "order_current_cny_range": fc_sum["order_current_cny_range"],
            "order_potential_savings_cny_range": fc_sum["order_potential_savings_cny_range"],
            "per_board_current_cny_range": fc_sum["per_board_current_cny_range"],
            "per_board_optimized_cny_range": fc_sum["per_board_optimized_cny_range"],
        }
        summary["fab_cost_free_coupon"] = fc_sum["free_coupon_verdict"]
        summary["fab_cost_potential_savings_cny_range"] = fc_sum["order_potential_savings_cny_range"]
    except Exception:
        pass
    if native_batch or release_check:
        from .native_batch import bind_evidence
        bind_evidence(report,proj_p,fab,native_batch,revision,release_check,self_test_golden)
        report["unmeasured_gates"] = sorted(set(report["unmeasured_gates"]))
        if report["unmeasured_gates"]:
            report["completeness"] = "partial"
    _decide_signoff(report, strict=require_full_fab, full_stack=not lvs_only)
    verdict = report["verdict"]
    report["eligible_for_release"] = bool(release_check and verdict=="PASS"
                                           and report.get("release_review",{}).get("approval_matches"))
    summary["artifact_version"] = provenance.get("artifact_version")
    summary["current_version"] = provenance.get("current_version")
    summary["artifact_fresh"] = provenance.get("fresh")
    summary["artifact_stale"] = provenance.get("stale")
    summary["spec_drift"] = provenance.get("spec_drift")
    summary["stale_warnings"] = provenance.get("warnings") or []

    if summary.get("full_stack_gates_checked"):
        net_status = {True: "OK", False: "FAIL", None: "UNMEASURED"}[summary["netcheck_ok"]]
        summary["gate_summary"] = (
            f"{verdict} | lvs={lvs_error_count} err | "
            f"pcb10={'PASS' if summary['pcb_10gate_passed'] else 'FAIL'} ({summary['pcb_10gate_errors']} err, {summary['pcb_10gate_warnings']} warn) | "
            f"erc={summary['erc_errors']} | lint={summary['lint_score']} | "
            f"drc={summary['drc_score']} ({summary['drc_errors']} err, {summary['drc_warnings']} warn) | "
            f"netcheck={net_status} | "
            f"reload={'OK' if double_reload_idempotent else 'FAIL'} | "
            f"fresh={provenance.get('fresh')}"
        )
    else:
        summary["gate_summary"] = (
            f"{verdict} | lvs={lvs_error_count} err | reload={'OK' if double_reload_idempotent else 'FAIL'} | "
            f"lvs_only={bool(lvs_only)}"
        )

    return write_report(report, report_md_out)


def run_tapeout_mutation_benchmark(project_path: Path) -> dict[str, Any]:
    """Execute a 24-mutant surgical fault-injection benchmark proving 100% recall and 0 clean false positives."""
    docs = load_project_docs(project_path)
    pcb = parse_pcb_from_docs(docs)
    s1_enet = _extract_pure_schematic_enet(docs) or extract_enet_from_project(project_path)
    dnp_base = _load_variant_dnp_set(project_path)
    golden_fab = synthesize_golden_fab_package(pcb, s1_enet, dnp_base)

    baseline = verify_tapeout_package(pcb, s1_enet, golden_fab, dnp_set=dnp_base, require_full_fab=True)

    # Pick deterministic target components, pads, tracks, and drills from the board
    comp_list = [c for d, c in sorted(pcb.components.items()) if c.pads and not IGNORED_MECH_RE.match(d)]
    distinct_net_pads: list[tuple[str, Any, str, Any]] = []
    all_pads_flat = [(d, p) for d, c in sorted(pcb.components.items()) for p in c.pads if p.net]
    for i in range(len(all_pads_flat)):
        for j in range(i + 1, len(all_pads_flat)):
            if all_pads_flat[i][1].net != all_pads_flat[j][1].net and all_pads_flat[i][1].layer_id == all_pads_flat[j][1].layer_id:
                distinct_net_pads.append((all_pads_flat[i][0], all_pads_flat[i][1], all_pads_flat[j][0], all_pads_flat[j][1]))
                if len(distinct_net_pads) >= 4:
                    break
        if len(distinct_net_pads) >= 4:
            break

    mutants: list[tuple[str, str, set[str], Any]] = []

    # Family 1: Physical copper bridges (ARTWORK_SHORT) x 3
    for idx in range(min(3, len(distinct_net_pads))):
        d1, p1, d2, p2 = distinct_net_pads[idx]

        def _mut_bridge(f: FabPackage, _p1: Any = p1, _p2: Any = p2) -> None:
            lid = 1 if _p1.layer_id in {1, 12} else _p1.layer_id
            f.copper_layers[lid].segments.append(
                GerberSegment(_p1.x * MIL_TO_MM, _p1.y * MIL_TO_MM, _p2.x * MIL_TO_MM, _p2.y * MIL_TO_MM, 0.25)
            )

        mutants.append((f"M{len(mutants)+1:02d}_copper_bridge_{d1}_{d2}", "short_bridge", {"ARTWORK_SHORT"}, _mut_bridge))

    # Family 2: Missing copper traces / broken nets (ARTWORK_OPEN) x 3
    routed_nets = sorted(
        {
            t.net
            for t in pcb.tracks
            if t.net and sum(1 for c in pcb.components.values() for p in c.pads if p.net == t.net) >= 2
        }
    )
    for idx in range(min(3, len(routed_nets))):
        target_net = routed_nets[idx]

        def _mut_open(f: FabPackage, _net: str = target_net) -> None:
            net_segs = {
                (round(t.x1 * MIL_TO_MM, 3), round(t.y1 * MIL_TO_MM, 3), round(t.x2 * MIL_TO_MM, 3), round(t.y2 * MIL_TO_MM, 3))
                for t in pcb.tracks
                if t.net == _net
            }
            for ldata in f.copper_layers.values():
                ldata.segments = [
                    s
                    for s in ldata.segments
                    if (round(s.x1_mm, 3), round(s.y1_mm, 3), round(s.x2_mm, 3), round(s.y2_mm, 3)) not in net_segs
                ]

        mutants.append((f"M{len(mutants)+1:02d}_open_trace_{target_net}", "artwork_open", {"ARTWORK_OPEN"}, _mut_open))

    # Family 3: Whole-layer CAM shift 0.22 mm & 0.45 mm (ARTWORK_PAD_OFFSET / ARTWORK_PAD_NO_COPPER) x 3
    for shift_mm in (0.20, 0.38, -0.24):
        def _mut_shift(f: FabPackage, _dx: float = shift_mm) -> None:
            top = f.copper_layers[1]
            for fl in top.flashes:
                fl.x_mm += _dx
            for s in top.segments:
                s.x1_mm += _dx
                s.x2_mm += _dx

        mutants.append(
            (
                f"M{len(mutants)+1:02d}_top_layer_shift_{shift_mm:+.2f}mm",
                "layer_shift",
                {"ARTWORK_PAD_OFFSET", "ARTWORK_PAD_NO_COPPER"},
                _mut_shift,
            )
        )

    # Family 4: Missing Gerber pad flash D03 x 3
    for idx in range(min(3, len(all_pads_flat))):
        des_t, pad_t = all_pads_flat[idx]

        def _mut_no_flash(f: FabPackage, _p: Any = pad_t) -> None:
            px, py = _p.x * MIL_TO_MM, _p.y * MIL_TO_MM
            for ldata in f.copper_layers.values():
                ldata.flashes = [fl for fl in ldata.flashes if math.hypot(fl.x_mm - px, fl.y_mm - py) > 0.05]
                ldata.segments = [
                    s
                    for s in ldata.segments
                    if min(math.hypot(s.x1_mm - px, s.y1_mm - py), math.hypot(s.x2_mm - px, s.y2_mm - py)) > 0.15
                ]

        mutants.append(
            (f"M{len(mutants)+1:02d}_missing_pad_flash_{des_t}_{pad_t.num}", "pad_missing", {"ARTWORK_PAD_NO_COPPER"}, _mut_no_flash)
        )

    # Family 5: Duplicate drill hits across & within Excellon files x 2
    for idx, fname in enumerate(("Drill_PTH_Through_2.DRL", "Drill_PTH_Through.DRL")):
        def _mut_dup_drill(f: FabPackage, _fn: str = fname, _i: int = idx) -> None:
            if f.drills:
                d0 = f.drills[_i % len(f.drills)]
                f.drills.append(DrillHit(d0.x_mm, d0.y_mm, d0.diam_mm, True, _fn))
            else:
                f.drills.append(DrillHit(5.0, 5.0, 0.3, True, "A.DRL"))
                f.drills.append(DrillHit(5.0, 5.0, 0.3, True, _fn))

        mutants.append((f"M{len(mutants)+1:02d}_duplicate_drill_{idx+1}", "drill_duplicate", {"DRILL_DUPLICATE_HIT"}, _mut_dup_drill))

    # Family 6: CPL rotation errors (+90, +180, -45 deg) x 3
    for idx, delta_rot in enumerate((90.0, 180.0, 45.0)):
        c_ref = comp_list[idx % len(comp_list)]

        def _mut_rot(f: FabPackage, _des: str = c_ref.designator, _dr: float = delta_rot) -> None:
            for r in f.cpl_rows or []:
                if r["designator"] == _des:
                    r["rotation_deg"] = (r["rotation_deg"] + _dr) % 360.0

        mutants.append(
            (f"M{len(mutants)+1:02d}_cpl_rotation_{c_ref.designator}_{int(delta_rot)}deg", "cpl_rotation", {"CPL_ROTATION_MISMATCH"}, _mut_rot)
        )

    # Family 7: CPL Top/Bottom side flip x 2
    for idx in range(min(2, len(comp_list))):
        c_ref = comp_list[idx]

        def _mut_flip(f: FabPackage, _des: str = c_ref.designator) -> None:
            for r in f.cpl_rows or []:
                if r["designator"] == _des:
                    r["layer_id"] = 2 if r["layer_id"] == 1 else 1

        mutants.append((f"M{len(mutants)+1:02d}_cpl_side_flip_{c_ref.designator}", "cpl_side_flip", {"CPL_SIDE_MISMATCH"}, _mut_flip))

    # Family 8: CPL centroid drift (+0.85 mm) & missing CPL row x 2
    c0 = comp_list[0]

    def _mut_cpl_pos(f: FabPackage, _des: str = c0.designator) -> None:
        for r in f.cpl_rows or []:
            if r["designator"] == _des:
                r["x_mm"] += 0.85

    mutants.append((f"M{len(mutants)+1:02d}_cpl_centroid_offset_{c0.designator}", "cpl_offset", {"CPL_POSITION_MISMATCH"}, _mut_cpl_pos))

    c1 = comp_list[min(1, len(comp_list) - 1)]

    def _mut_cpl_miss(f: FabPackage, _des: str = c1.designator) -> None:
        if f.cpl_rows is not None:
            f.cpl_rows = [r for r in f.cpl_rows if r["designator"] != _des]

    mutants.append((f"M{len(mutants)+1:02d}_cpl_missing_{c1.designator}", "cpl_missing", {"CPL_COMPONENT_MISSING"}, _mut_cpl_miss))

    # Family 9: DNP variant leaked into CPL & BOM missing fitted part x 2
    c_dnp = comp_list[-1]
    mutants.append(
        (
            f"M{len(mutants)+1:02d}_variant_dnp_leak_{c_dnp.designator}",
            "variant_dnp_leak",
            {"CPL_DNP_LEAK", "BOM_DNP_LEAK"},
            ("DNP_OVERRIDE", c_dnp.designator),
        )
    )

    def _mut_bom_miss(f: FabPackage, _des: str = c0.designator) -> None:
        if f.bom_rows is not None:
            f.bom_rows = [r for r in f.bom_rows if _des not in r["designators"]]

    mutants.append((f"M{len(mutants)+1:02d}_bom_missing_{c0.designator}", "bom_missing", {"BOM_COMPONENT_MISSING"}, _mut_bom_miss))

    # Family 10: Schematic S1 <-> PCB S2 topology mismatch
    mutants.append(
        (
            f"M{len(mutants)+1:02d}_s1_s2_schematic_drift",
            "schematic_drift",
            {"S1_S2_TOPOLOGY_MISMATCH", "S1_S2_EXTRA_PCB_NET"},
            ("S1_DRIFT", None),
        )
    )

    results: list[dict[str, Any]] = []
    detected_count = 0
    for mid, family, expected_codes, mutator in mutants:
        fab_copy = copy.deepcopy(golden_fab)
        s1_copy = copy.deepcopy(s1_enet)
        dnp_mut = set(dnp_base)

        if isinstance(mutator, tuple) and mutator[0] == "DNP_OVERRIDE":
            dnp_mut.add(mutator[1])
        elif isinstance(mutator, tuple) and mutator[0] == "S1_DRIFT":
            # Sever one connected pin in schematic S1 copy
            for comp in (s1_copy.get("components") or {}).values():
                pmap = comp.get("pinInfoMap") or {}
                broke = False
                for pinfo in pmap.values():
                    if pinfo.get("net"):
                        pinfo["net"] = "DRIFTED_ORPHAN_NET_X"
                        broke = True
                        break
                if broke:
                    break
        else:
            mutator(fab_copy)

        rep = verify_tapeout_package(pcb, s1_copy, fab_copy, dnp_set=dnp_mut, require_full_fab=True)
        hit_codes = {f["code"] for f in rep["findings"]}
        hit = bool(hit_codes & expected_codes) and rep["verdict"] == "FAIL"
        if hit:
            detected_count += 1
        results.append(
            {
                "mutant_id": mid,
                "family": family,
                "expected_codes": sorted(expected_codes),
                "observed_codes": sorted(hit_codes),
                "detected": hit,
            }
        )

    total_m = len(mutants)
    clean_fp = baseline["summary"]["blocker_count"] + baseline["summary"]["error_count"]
    return {
        "ok": baseline["passed"] and clean_fp == 0 and detected_count == total_m,
        "scope": "bench", "source_kind": "fixture", "eligible_for_release": False,
        "baseline_verdict": baseline["verdict"],
        "pcb_title": pcb.title,
        "clean_baseline_verdict": baseline["verdict"],
        "clean_false_positives": clean_fp,
        "mutants_total": total_m,
        "mutants_detected": detected_count,
        "recall_pct": round((detected_count / max(1, total_m)) * 100.0, 2),
        "mutants": results,
    }
