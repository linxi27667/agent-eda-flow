"""Read a bounded neighbourhood of a signal without joining its copper nets."""

from __future__ import annotations

import json
import re
from collections import defaultdict, deque
from difflib import get_close_matches
from pathlib import Path
from typing import Any

from .eprj3_parser import load_project_docs, parse_pcb_from_docs
from .interface_topology import _classify_rail_kind
from .pcb_inspector import _net_pad_connectivity_components
from .sch_engine import parse_schematics_from_docs
from .tapeout_signoff import _extract_pure_schematic_enet

UNKNOWN = "UNKNOWN"
LIMIT = 32


class _Circuit:
    def __init__(self):
        self.parts = {}
        self.pins = defaultdict(dict)
        self.nets = defaultdict(list)
        self.roles = {}
        self.declared = {}
        self.warnings = []
        self.pcb = None
        self.board_names = {}
        self.sheets = []
        self.context = {}

    def add(self, ref, num, net, **details):
        num = str(num)
        if num in self.pins[ref]:
            raise ValueError(f"Ambiguous terminal {ref}.{num}")
        self.pins[ref][num] = {"net": net, **details}
        if net:
            self.nets[net].append((ref, num))

    def role(self, net):
        if net in self.roles:
            return self.roles[net]
        kind = _classify_rail_kind(net, set())
        if re.fullmatch(r"[+-]?\d+(?:[.V]\d+)?V?(?:_.*)?", net.upper()) and "V" in net.upper():
            kind = "PWR"
        return {"GND": "ground", "PWR": "power"}.get(kind, "unknown")

    def endpoint(self, ref, num):
        return {"pin": f"{ref}.{num}", **self.pins[ref][num]}


def _bundle(file: Path) -> _Circuit:
    c = _Circuit()
    topo = json.loads(file.read_text(encoding="utf-8-sig"))
    if not isinstance(topo.get("nets"), list) or not isinstance(topo.get("components"), list):
        raise ValueError("Expected electrical topology with nets[] and components[]")

    def index(filename, table, key):
        source = file.with_name(filename + ".json")
        if not source.is_file():
            c.warnings.append(f"{source.name} missing")
            return {}
        raw = json.loads(source.read_text(encoding="utf-8-sig"))
        for field in ("source_sha256", "benchmark_id"):
            if topo.get(field) and raw.get(field) != topo[field]:
                raise ValueError(f"{source.name}: inconsistent {field}")
        return {row[key]: row for row in raw[table]}

    bom = index("bom_and_variants", "components", "designator")
    symbols = index("symbols_local", "symbols", "symbol_id")
    footprints = index("footprints_local", "footprints", "footprint_id")
    c.context = {
        "source": str(file),
        "source_sha256": topo.get("source_sha256"),
        "coordinates": "footprint local mm only; sheet and board UNMEASURED",
    }
    expected = {}
    for row in topo["nets"]:
        net = row["net_name"]
        c.roles[net] = row.get("net_role", "unknown")
        for p in row.get("pads", []):
            key = p["designator"], str(p["pad_num"])
            if key in expected:
                raise ValueError(f"Repeated terminal {key}")
            expected[key] = net
    for row in topo["components"]:
        ref = row["designator"]
        part = bom.get(ref, {})
        for key in ("assembly_state", "symbol_id", "footprint_id"):
            if row.get(key) and part.get(key) and row[key] != part[key]:
                raise ValueError(f"{ref}: BOM and topology disagree on {key}")
        symbol = symbols.get(row.get("symbol_id"), {})
        fp = footprints.get(row.get("footprint_id"), {})
        c.parts[ref] = {
            "assembly": row.get("assembly_state") or part.get("assembly_state") or UNKNOWN,
            "value": part.get("value"),
            "mpn": part.get("mpn"),
            "lcsc": part.get("lcsc_part"),
            "footprint": fp.get("title") or part.get("footprint_name"),
            "symbol_id": row.get("symbol_id"),
            "footprint_id": row.get("footprint_id"),
            "gaps": part.get("data_gaps", []),
        }
        units, pads = defaultdict(list), defaultdict(list)
        for unit, members in symbol.get("units", {}).items():
            for pin in members:
                units[str(pin["pin_num"])].append(unit)
        for pad in fp.get("pads", []):
            pads[str(pad["num"])].append([pad["local_x_mm"], pad["local_y_mm"]])
        for num, pin in row["pad_connections"].items():
            net = pin.get("net") or ""
            if expected.pop((ref, num), "") != net:
                raise ValueError(f"{ref}.{num}: conflicting net and component lists")
            c.add(
                ref,
                num,
                net,
                name=pin.get("pin_name"),
                symbol_units=units[num],
                pad_centres_local_mm=pads[num],
                physical_pad_count=pin.get("physical_pad_count"),
            )
    if expected:
        raise ValueError(f"Missing terminal {next(iter(expected))}")
    for row in topo.get("series_signal_chains", []):
        ref = row["series_component"]
        for side in (row["side_a"], row["side_b"]):
            if c.pins[ref].get(str(side["pad_num"]), {}).get("net") != side["net_name"]:
                raise ValueError(f"{ref}: series declaration disagrees with pin map")
        c.declared[ref] = row
    return c


def _board_aliases(schematic, board):
    """Match native generated PCB names only by a complete, unique terminal set.

    This is a read-only lookup for the viewer. Explicit name disagreements, singleton
    nets, and duplicated pads that disagree (including NC) stay visible as conflicts.
    """
    physical = defaultdict(set)
    pad_nets = defaultdict(set)
    for ref, part in board.components.items():
        for pad in part.pads:
            key = (ref, str(pad.num))
            pad_nets[key].add(pad.net)
            if pad.net:
                physical[pad.net].add(key)
    signatures = {}
    for name, pins in physical.items():
        if (
            name in schematic
            or not re.fullmatch(r"\$\d+N\d+", name)
            or len(pins) < 2
            or any(len(pad_nets[k]) != 1 for k in pins)
        ):
            continue
        signatures[frozenset(pins)] = name
    result = {}
    for name, terminals in schematic.items():
        if name in physical:
            continue
        alias = signatures.get(frozenset(terminals))
        if alias:
            result[name] = alias
    return result


def _project(path: Path) -> _Circuit:
    c = _Circuit()
    docs = load_project_docs(path)
    boards = [d for d in docs if d.doc_type == "PCB"]
    if len(boards) > 1:
        raise ValueError("Multiple PCBs; supply a single-board project")
    c.sheets = parse_schematics_from_docs(docs)
    sch = _extract_pure_schematic_enet(docs) or {}
    locations = defaultdict(list)
    for sheet in c.sheets:
        for item in sheet.components:
            ref = re.sub(r"\.(?:\d+|P)$", "", item.designator)
            for num, _, x, y in item.pins:
                locations[ref, num].append(
                    {
                        "sheet": sheet.title,
                        "uuid": sheet.uuid,
                        "ref": item.designator,
                        "tip": [x, y],
                    }
                )
    for key in ("net_conflicts", "native_net_opens"):
        if sch.get(key):
            c.warnings.append({key: sch[key][:LIMIT]})
    for part in sch.get("components", {}).values():
        p = part["props"]
        ref = re.sub(r"\.(?:\d+|P)$", "", p["Designator"])
        c.parts[ref] = {
            "value": p["Value"],
            "mpn": p["Manufacturer Part"],
            "lcsc": p["Supplier Part"],
            "footprint": p["FootprintName"],
            "assembly": UNKNOWN if p["Add into BOM"] == "yes" else "EXCLUDED_BOM",
        }
        for num, pin in part["pinInfoMap"].items():
            c.add(ref, num, pin["net"], name=pin["name"], symbols=locations[ref, num])
    if boards:
        c.pcb = parse_pcb_from_docs(docs)
        if not c.warnings:
            c.board_names = _board_aliases(c.nets, c.pcb)
        for ref, comp in c.pcb.components.items():
            from .pcb_metrics import component_local_envelope_info

            env_info = component_local_envelope_info(comp)
            c.parts.setdefault(
                ref,
                {
                    "value": comp.value,
                    "mpn": comp.mpn,
                    "lcsc": comp.lcsc,
                    "footprint": comp.footprint_name,
                    "assembly": UNKNOWN,
                },
            )
            c.parts[ref].update(env_info)
            if not comp.add_into_bom:
                c.parts[ref]["assembly"] = "EXCLUDED_BOM"
            for pad in comp.pads:
                if pad.num not in c.pins[ref]:
                    c.add(ref, pad.num, pad.net, symbols=locations[ref, pad.num], source="PCB only")
                pin = c.pins[ref][pad.num]
                pin.setdefault("pads", []).append(
                    {
                        "id": pad.elem_id,
                        "net": pad.net,
                        "xy_mil": [pad.x, pad.y],
                        "layer": pad.layer_id,
                    }
                )
                if c.board_names.get(pin["net"], pin["net"]) != pad.net:
                    c.warnings.append(
                        f"{ref}.{pad.num}: schematic/board or duplicate pads disagree"
                    )
                    pin["mismatch"] = True
    c.context = {
        "source": str(path),
        "coordinates": "symbol tips in sheet units; board pads in mil",
        "pcb_uuid": c.pcb.uuid if c.pcb else None,
        "roles": "rail names inferred",
    }
    return c


def _copper(pcb, net):
    if pcb is None:
        return "UNMEASURED"
    pads = [(r, p.num) for r, part in pcb.components.items() for p in part.pads if p.net == net]
    tracks = [t for t in pcb.tracks if t.net == net]
    vias = [v for v in pcb.vias if v.net == net]
    if not pads and not tracks and not vias:
        return "UNMEASURED"
    from math import hypot

    result = {
        "line_total_mil": round(sum(hypot(t.x2 - t.x1, t.y2 - t.y1) for t in tracks), 3),
        "layers": sorted({t.layer_id for t in tracks}),
        "tracks": len(tracks),
        "vias": len(vias),
        "track_ids": [t.track_id for t in tracks[:LIMIT]],
        "via_ids": [v.via_id for v in vias[:LIMIT]],
        "estimated_pad_groups": "UNMEASURED",
    }
    if 0 < len(pads) <= LIMIT and len(set(pads)) == len(pads) and len(tracks) + len(vias) <= 500:
        groups = defaultdict(list)
        mapping, _, _ = _net_pad_connectivity_components(pcb, net, tracks, vias)
        for (ref, num), group in mapping.items():
            groups[group].append(f"{ref}.{num}")
        result["estimated_pad_groups"] = list(groups.values())
    return result


def trace_signal(
    path: Path,
    *,
    net: str | None = None,
    pin: str | None = None,
    hops: int = 3,
    limit: int = LIMIT,
    views: Path | None = None,
) -> dict[str, Any]:
    """Return pin and part facts. Candidate series links imply neither direction nor continuity."""
    if bool(net) == bool(pin) or not 0 <= hops <= 8 or not 1 <= limit <= 512:
        raise ValueError("Specify exactly one net or REF.PIN, 0..8 hops, and 1..512 limit")
    file = path / "electrical_topology.json" if path.is_dir() else path
    c = _bundle(file) if file.is_file() and file.suffix.lower() == ".json" else _project(path)
    if pin:
        ref, _, num = pin.rpartition(".")
        net = c.pins.get(ref, {}).get(num, {}).get("net")
        if not net:
            raise ValueError(f"Unknown or unconnected pin: {pin}")
    if not pin and c.board_names:
        net = {pcb: sch for sch, pcb in c.board_names.items()}.get(net, net)
    if net not in c.nets:
        close = get_close_matches(str(net), sorted(c.nets), n=5, cutoff=0.6)
        hint = f"; did you mean {close}" if close else ""
        raise ValueError(f"Unknown net: {net!r} (exact name required{hint})")
    pending = deque([(net, 0)])
    seen = {net}
    rows, links, parts = [], [], {}
    handled = set()
    while pending:
        name, depth = pending.popleft()
        members = c.nets[name]
        selected = members[:limit]
        if pin and name == net and (ref, num) not in selected:
            selected = [(ref, num), *selected[:-1]]
        selected_set = set(selected)
        omitted_members = [m for m in members if m not in selected_set]
        pcb_net = c.board_names.get(name, name)
        row_entry: dict[str, Any] = {
            "net": name,
            "role": c.role(name),
            "terminal_count": len(members),
            "omitted": len(omitted_members),
            "terminals": [c.endpoint(r, n) for r, n in selected],
            "board": _copper(c.pcb, pcb_net),
        }
        if omitted_members:
            row_entry["omitted_refs"] = sorted({r for r, _ in omitted_members})[:LIMIT]
        rows.append(row_entry)
        if name in c.board_names:
            rows[-1].update(pcb_net=pcb_net, pcb_match="inferred_from_exact_terminal_set")
        for r, n in selected:
            parts[r] = c.parts[r]
            if c.role(name) in {"power", "ground"} or r in handled:
                continue
            if len(c.pins[r]) != 2 or not (
                r in c.declared or re.fullmatch(r"(R|L|FB|C|JP|F)\d+", r, re.I)
            ):
                continue
            other = next(k for k in c.pins[r] if k != n)
            target = c.pins[r][other]["net"]
            if not target or target == name:
                continue
            handled.add(r)
            role = c.role(target)
            declared = c.declared.get(r, {})
            state = parts[r]["assembly"]
            kind = "rail_branch" if role in {"power", "ground"} else "series_candidate"
            if declared.get("assembly_state", state) != state or any(
                p.get("mismatch") for p in c.pins[r].values()
            ):
                kind = "conflict"
            elif state not in {"FITTED", UNKNOWN}:
                kind = "not_traversed"
            elif declared and kind == "series_candidate":
                kind = "declared_series"
            if kind in {"series_candidate", "declared_series"} and target not in seen:
                if depth >= hops or len(seen) >= LIMIT:
                    kind = "limit"
                else:
                    seen.add(target)
                    pending.append((target, depth + 1))
            links.append(
                {
                    "ref": r,
                    "kind": kind,
                    "on": f"{r}.{n}",
                    "net": name,
                    "other": c.endpoint(r, other),
                    "other_role": role,
                    "assembly": state,
                    "value": parts[r]["value"],
                }
            )
    if views:
        c.context["views"] = _views(c, rows, views, path)
    return {
        **c.context,
        "start_net": net,
        "links": links,
        "nets": rows,
        "parts": parts,
        "warnings": c.warnings[:LIMIT],
        "scope": "Topology only. Line totals include branches. Estimated groups are geometric, "
        "not native continuity, time of flight or sign-off. Assembly UNKNOWN is a candidate only.",
    }


def _views(c, rows, out, path):
    """Named geometry locators only; native rendering is still required."""
    from html import escape

    from .manual_design import _destination

    colors = ("#00b4cc", "#ed8616", "#bb62ee", "#21b277")
    palette = {row["net"]: colors[i % len(colors)] for i, row in enumerate(rows)}
    tips, pads = defaultdict(list), []
    for row in rows:
        for terminal in row["terminals"]:
            for point in terminal.get("symbols", []):
                tips[point["uuid"]].append((*point["tip"], terminal["pin"], row["net"]))
            pads.extend(
                p["xy_mil"]
                for p in terminal.get("pads", [])
                if p["net"] == row.get("pcb_net", row["net"])
            )
    if not tips and not pads:
        raise ValueError("No placed geometry for this signal; omit --views")
    if pads:
        from .board_views import render_functional_color_view

    dest = _destination(out, path)
    dest.mkdir()
    files = []
    for i, sheet in enumerate(c.sheets, 1):
        if sheet.uuid not in tips:
            continue
        # Positive Y is up in the source. Keep the full page as context around the markers.
        svg = [
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {sheet.width} {sheet.height}">',
            '<rect width="100%" height="100%" fill="white"/>',
            f'<text x="12" y="16" font-size="10">{escape(sheet.title)} | GEOMETRY ONLY</text>',
        ]
        for r in sheet.rects:
            svg.append(
                f'<rect x="{r.x1}" y="{sheet.height - r.y2}" width="{r.x2 - r.x1}" height="{r.y2 - r.y1}" stroke="#475569" stroke-dasharray="4 3" fill="none"/>'
            )
        for _, x, y, u, v in sheet.wires:
            svg.append(
                f'<path stroke="#334155" d="M{x} {sheet.height - y} L{u} {sheet.height - v}"/>'
            )
        for item in sheet.components:
            x, y, u, v = item.body_bbox or item.bbox
            svg.append(
                f'<rect x="{x}" y="{sheet.height - v}" width="{u - x}" height="{v - y}" stroke="#94a3b8" fill="#eff6ff" fill-opacity=".65"/>'
            )
            svg.append(
                f'<text x="{x}" y="{sheet.height - v - 3}" font-size="8">{escape(item.designator or item.value)}</text>'
            )
        for x, y, label, net in tips[sheet.uuid]:
            svg.append(
                f'<circle cx="{x}" cy="{sheet.height - y}" r="3" fill="{palette[net]}"><title>{escape(label)} · {escape(net)}</title></circle>'
            )
        svg.append("</svg>")
        file = dest / f"sheet-{i}.svg"
        file.write_text("\n".join(svg), encoding="utf-8")
        files.append(str(file))
    if pads:
        palette = {r.get("pcb_net", r["net"]): palette[r["net"]] for r in rows}
        points = pads + [
            pt for t in c.pcb.tracks if t.net in palette for pt in [(t.x1, t.y1), (t.x2, t.y2)]
        ]
        points.extend((v.x, v.y) for v in c.pcb.vias if v.net in palette)
        xs, ys = zip(*points, strict=True)
        box = (min(xs) - 100, min(ys) - 100, max(xs) + 100, max(ys) + 100)
        scale = min(100, 1500 / (0.0254 * max(box[2] - box[0], box[3] - box[1])))
        view = render_functional_color_view(
            c.pcb,
            dest / "signal",
            formats=("png",),
            crop_mil=box,
            px_per_mm=scale,
            net_attributes={k: {"specialColor": v, "netType": k} for k, v in palette.items()},
            filter_nets=list(palette),
            title="SIGNAL | ALL COPPER LAYERS",
        )
        files.append(view["files"]["png"])
    return {"files": files, "overlay_only": palette, "native_review": "UNMEASURED"}
