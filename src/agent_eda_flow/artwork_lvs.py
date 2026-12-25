"""Compare expected terminals to independently reconstructed copper. Never union by net."""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass

import shapely as sg
from shapely import Point, box

from .copper_geometry import (
    GRID_NM,
    PASSES,
    GeometryGap,
    _heal_polygonal,
    _safe_binary_overlay,
    _safe_union_all,
    prepare,
    reconstruct,
)
from .gerber_ir import MM

MIL = 25400
PAD_OFFSET_TOL_NM = 140000


def _dark_region_coverage_in_mask(img, mask):
    """Return `(net_region_poly, max_source_region_area)` for dark G36/G37 regions inside `mask` after ordered `%LPC*%` clears."""
    hits = sorted(map(int, img.tree.query(mask)))
    reg_idxs = [
        i
        for i in hits
        if img.layer.operations[i].kind == "region" and img.layer.operations[i].dark
    ]
    if not reg_idxs:
        return sg.Polygon(), 0.0
    max_src_area = max(img.shapes[i].area for i in reg_idxs)
    net_reg = sg.Polygon()
    for i in hits:
        op = img.layer.operations[i]
        if op.dark:
            if op.kind == "region":
                piece = _safe_binary_overlay(
                    sg.intersection, mask, img.shapes[i], grid_size=GRID_NM
                )
                if not piece.is_empty:
                    net_reg = _safe_binary_overlay(sg.union, net_reg, piece, grid_size=GRID_NM)
        elif not net_reg.is_empty:
            net_reg = _safe_binary_overlay(
                sg.difference, net_reg, img.shapes[i], grid_size=GRID_NM
            )
    return net_reg, max_src_area


def _is_shifted_matching_pad_flash(nearby, img, width, height, max_reg_area, mask_area):
    """Distinguish a genuinely shifted single standard pad flash inside a board pour from multi-via/POLY thermal pads."""
    if len(nearby) != 1 or max_reg_area <= 4.0 * mask_area:
        return False
    ap = img.layer.operations[nearby[0][1]].aperture
    if ap is None:
        return False
    direct = (0.85 * width <= ap.width <= 1.15 * width) and (
        0.85 * height <= ap.height <= 1.15 * height
    )
    rotated = (0.85 * width <= ap.height <= 1.15 * width) and (
        0.85 * height <= ap.width <= 1.15 * height
    )
    return direct or rotated


@dataclass
class Terminal:
    name: str
    net: str
    x: int
    y: int
    lands: dict
    offset: float | None


def terminals(pcb, images):
    """Match actual dark flash profiles to the pad envelope. Regions may form pads too."""
    result = []
    for ref, c in sorted(pcb.components.items()):
        for pad in c.pads:
            net = (pad.net or "").strip()
            if not net or net.upper() in ("NC", "N/C", "NO_CONNECT"):
                continue
            x, y = round(pad.x * MIL), round(pad.y * MIL)
            width, height = round(pad.width * MIL), round(pad.height * MIL)
            if min(width, height) <= 0:
                raise GeometryGap("FAB_UNKNOWN_PAD_SHAPE", {"ref": ref})
            mask = box(x - width / 2, y - height / 2, x + width / 2, y + height / 2)
            center_pt = Point(x, y)
            lands = {}
            offset = None
            for lid, img in images.items():
                if pad.layer_id not in (lid, 12):
                    continue
                nearby = []
                for i in img.tree.query(mask):
                    op = img.layer.operations[i]
                    if op.kind == "flash" and op.dark:
                        dist = math.dist(op.paths[0][0], (x, y))
                        if dist <= max(0.3 * MM, 0.6 * min(width, height)):
                            nearby.append((dist, int(i)))
                if nearby and min(nearby)[0] <= PAD_OFFSET_TOL_NM:
                    d = min(nearby)[0]
                    offset = min(offset, d) if offset is not None else d
                    land = _safe_union_all(
                        [img.shapes[i] for distance, i in nearby if distance == d],
                        grid_size=GRID_NM,
                    )
                    lands[lid] = _safe_binary_overlay(
                        sg.intersection, mask, land, grid_size=GRID_NM
                    )
                    continue

                # No in-tolerance D03 flash: accept dark G36/G37 region coverage for POLY SMD,
                # polygon EPAD, and multi-via mounting pads (while still flagging shifted standard flashes).
                net_reg, max_reg_area = _dark_region_coverage_in_mask(img, mask)
                reg_covers_center = (not net_reg.is_empty) and (
                    net_reg.distance(center_pt) <= 1000
                )
                reg_covers_envelope = (
                    (not net_reg.is_empty)
                    and (net_reg.area >= 0.15 * mask.area)
                    and (
                        math.dist((net_reg.centroid.x, net_reg.centroid.y), (x, y))
                        <= max(PAD_OFFSET_TOL_NM, 0.30 * max(width, height))
                    )
                )
                if (
                    reg_covers_center or reg_covers_envelope
                ) and not _is_shifted_matching_pad_flash(
                    nearby, img, width, height, max_reg_area, mask.area
                ):
                    offset = 0.0
                    lands[lid] = net_reg
                elif nearby:
                    d = min(nearby)[0]
                    offset = min(offset, d) if offset is not None else d
                    land = _safe_union_all(
                        [img.shapes[i] for distance, i in nearby if distance == d],
                        grid_size=GRID_NM,
                    )
                    lands[lid] = _safe_binary_overlay(
                        sg.intersection, mask, land, grid_size=GRID_NM
                    )
                else:
                    lands[lid] = mask
            result.append(Terminal(f"{ref}.{pad.num}", net, x, y, lands, offset))
    return result


def map_contacts(copper, pads):
    pins = []
    for pad in pads:
        touched = []
        for lid, land in pad.lands.items():
            for k in sorted(map(int, copper.trees[lid].query(land))):
                hit = _safe_binary_overlay(
                    sg.intersection, copper.parts[lid][k], _heal_polygonal(land), grid_size=GRID_NM
                )
                if hit.area > 0:
                    touched.append((lid, k))
        pins.append(touched)
    return pins


def relation(copper, contacts):
    """Compare equivalence classes, independent of GEOS polygon ordering."""
    memberships = defaultdict(list)
    for idx, row in enumerate(contacts):
        for lid, k in row:
            memberships[copper.ids[lid, k]].append((idx, lid))
    return copper.signature(), sorted(sorted(group) for group in memberships.values())


def resolve(pcb, fab):
    for sag in PASSES:
        images = prepare(fab.copper_layers, fab.drills, sag)
        pads = terminals(pcb, images)
        nominal = reconstruct(images, fab.drills)
        contacts = map_contacts(nominal, pads)
        expected = relation(nominal, contacts)
        bounds = []
        for direction in (-1, 1):
            candidate = reconstruct(images, fab.drills, direction)
            bounds.append(relation(candidate, map_contacts(candidate, pads)))
        if all(bound == expected for bound in bounds):
            return nominal, pads, contacts, sag
    # Inspect the actual separating distance on the nominal image for a useful risk location.
    for lid, parts in nominal.parts.items():
        gap = 2 * images[lid].uncertainty + 4
        for i, p in enumerate(parts):
            for j in nominal.trees[lid].query(p, predicate="dwithin", distance=gap):
                if j > i and p.distance(parts[j]) <= gap:
                    segment = sg.shortest_line(p, parts[j])
                    point = segment.centroid
                    raise GeometryGap(
                        "FAB_GRID_UNRESOLVED",
                        {
                            "layer": lid,
                            "file": images[lid].layer.filename,
                            "gap_nm": round(segment.length),
                            "risk": "zero_width_contact"
                            if segment.length <= 1
                            else "sub_resolution_gap",
                            "x_mm": point.x / MM,
                            "y_mm": point.y / MM,
                        },
                    )
    raise GeometryGap("FAB_GRID_UNRESOLVED", {"risk": "connectivity_changes_with_tolerance"})


def _barrel_witness(copper, pins):
    """Find a common inner island reached from two different outer nets via plated holes."""
    declared = defaultdict(set)
    for pad, row in zip(pins, map_contacts(copper, pins), strict=True):
        for key in row:
            declared[key].add(pad.net)
    landings = defaultdict(dict)
    for h, row in enumerate(copper.hits):
        nets = set().union(*(declared[key] for key in row))
        if len(nets) == 1:
            for key in row:
                landings[key][h] = next(iter(nets))
    for (lid, index), labels in landings.items():
        if len(set(labels.values())) > 1:
            image = copper.images[lid]
            island = copper.parts[lid][index]
            for i in reversed(range(len(image.layer.operations))):
                op = image.layer.operations[i]
                shape = image.shapes[i]
                if op.dark and shape.intersection(island).area > 0:
                    return lid, op, shape
    return None


def _witness(copper, pins, ids, kind):
    """Localize a suspect edit. Only attribute a clear operation if it spans both sides."""
    choices = []
    for lid, img in copper.images.items():
        source = img.layer
        for idx, op in enumerate(source.operations):
            shape = img.shapes[idx]
            if kind == "ARTWORK_OPEN" and not op.dark:
                touched = {
                    copper.ids[lid, int(k)]
                    for k in copper.trees[lid].query(shape.buffer(2), predicate="intersects")
                }
                if len(touched & ids) > 1:
                    return lid, op, shape
            if kind == "ARTWORK_SHORT" and op.dark:
                nets = set()
                for pad in pins:
                    if lid in pad.lands and shape.intersects(pad.lands[lid]):
                        nets.add(pad.net)
                if len(nets) > 1:
                    return lid, op, shape
            if (
                kind == "ARTWORK_PAD_NO_COPPER"
                and not op.dark
                and shape.intersects(Point(pins[0].x, pins[0].y))
            ):
                return lid, op, shape
            if lid in pins[0].lands and shape.intersects(pins[0].lands[lid]):
                choices.append((lid, op, shape))
    if kind == "ARTWORK_SHORT":
        barrel = _barrel_witness(copper, pins)
        if barrel:
            return barrel
    if kind == "ARTWORK_OPEN":
        for lid, img in copper.images.items():
            for h, hole in enumerate(img.holes):
                nodes = {
                    copper.ids[lid, int(k)]
                    for k in copper.trees[lid].query(hole.buffer(2), predicate="intersects")
                }
                if len(nodes & ids) > 1:
                    return lid, copper.drills[h], hole
    if choices:
        return choices[0]
    return next(iter(pins[0].lands), None), None, None


def _finding(copper, code, pins, ids, ref, message):
    lid, op, shape = _witness(copper, pins, ids, code)
    direct = [
        p
        for p in pins
        if shape is not None and lid in p.lands and shape.intersection(p.lands[lid]).area > 0
    ]
    first = direct[0] if direct else pins[0]
    if code == "ARTWORK_SHORT":
        ref = first.name
    x, y = first.x / MM, first.y / MM
    if op is not None and (not getattr(op, "dark", False) or not direct):
        x, y = shape.centroid.x / MM, shape.centroid.y / MM
    sources = []
    if op is not None:
        if hasattr(op, "source_file"):
            sources.append(
                {
                    "file": op.source_file,
                    "line": op.line,
                    "layer": lid,
                    "kind": "slot" if op.end_mm else "drill",
                }
            )
        else:
            sources.append(op.location(copper.images[lid].layer))
    for pad in pins:
        for n, land in pad.lands.items():
            img = copper.images[n]
            for i in sorted(map(int, img.tree.query(land, predicate="intersects"))):
                loc = img.layer.operations[i].location(img.layer)
                if loc not in sources:
                    sources.append(loc)
    bbox = [x - 0.5, y - 0.5, x + 0.5, y + 0.5]
    if shape is not None:
        bbox = [round(v / MM, 6) for v in shape.bounds]
    return {
        "code": code,
        "severity": "blocker" if code == "ARTWORK_SHORT" else "error",
        "ref": ref,
        "item": ref,
        "message": message,
        "msg": message,
        "layer": lid,
        "x_mm": round(x, 6),
        "y_mm": round(y, 6),
        "bbox_mm": bbox,
        "nets": sorted({p.net for p in pins}),
        "pins": sorted({p.name for p in pins}),
        "direct_pins": sorted({p.name for p in direct}),
        "components": sorted(ids),
        "objects": sources,
        "evidence": sorted({s["file"] for s in sources}),
        "review": "Inspect copper and clear operations near the marked terminals and plated walls.",
    }


def compare(copper, pads, contacts, bridges=()):
    """A documented bridge exempts only an exact endpoint set. Never modify the graph."""
    groups = defaultdict(list)
    nets = defaultdict(list)
    diagnostics = []
    mapping = []
    honoured = []
    for pad, touches in zip(pads, contacts, strict=True):
        ids = {copper.ids[key] for key in touches}
        mapping.append(
            {
                "pin": pad.name,
                "net": pad.net,
                "components": sorted(ids),
                "layers": sorted({lid for lid, _ in touches}),
            }
        )
        if not ids:
            diagnostics.append(
                _finding(
                    copper,
                    "ARTWORK_PAD_NO_COPPER",
                    [pad],
                    ids,
                    pad.name,
                    f"No finished copper at {pad.name} ({pad.net}).",
                )
            )
            continue
        if pad.offset is not None and pad.offset > PAD_OFFSET_TOL_NM:
            diagnostics.append(
                _finding(
                    copper,
                    "ARTWORK_PAD_OFFSET",
                    [pad],
                    ids,
                    pad.name,
                    f"Matched flash offset {pad.offset / MM:.4f} mm exceeds 0.14 mm.",
                )
            )
        for island in sorted(ids):
            groups[island].append(pad)
        nets[pad.net].append((pad, ids))
    for island, pins in sorted(groups.items()):
        names = {p.net for p in pins}
        if len(names) <= 1:
            continue
        bridge = next(
            (
                b
                for b in bridges
                if isinstance(b, dict)
                and isinstance(b.get("source"), str)
                and b["source"].strip()
                and isinstance(b.get("pins"), (list, tuple))
                and isinstance(b.get("nets"), (list, tuple))
                and set(b["pins"]) == {p.name for p in pins}
                and set(b["nets"]) == names
            ),
            None,
        )
        if bridge:
            honoured.append({**bridge, "component": island})
            continue
        diagnostics.append(
            _finding(
                copper,
                "ARTWORK_SHORT",
                pins,
                {island},
                pins[0].name,
                f"Copper component {island} joins {' + '.join(sorted(names))}.",
            )
        )
    for name, rows in sorted(nets.items()):
        ids = set().union(*(ids for _, ids in rows))
        # A single terminal has no other mandatory endpoint. Never use it to bridge a split.
        if len(rows) > 1 and len(ids) > 1:
            diagnostics.append(
                _finding(
                    copper,
                    "ARTWORK_OPEN",
                    [p for p, _ in rows],
                    ids,
                    name,
                    f"Net {name} touches {len(ids)} disconnected copper components.",
                )
            )
    return diagnostics, mapping, honoured


def check_planes(pcb, copper):
    """For declared SOLID planes require plated via landings to share a layer island or 3D stitched copper component."""
    findings = []
    holes = sg.STRtree(next(iter(copper.images.values())).holes)
    for pour in pcb.pours:
        lid = pour.layer_id
        if lid not in copper.images or "SOLID" not in pour.name.upper().split("_"):
            continue
        pts = [(round(v.x * MIL), round(v.y * MIL)) for v in pcb.vias if v.net == pour.net]
        img = copper.images[lid]
        candidates = []
        hole_hits_per_via = []
        for x, y in pts:
            nodes = set()
            via_hits = []
            for index in holes.query(Point(x, y), predicate="within"):
                hits_at_hole = copper.hits[index]
                via_hits.extend(hits_at_hole)
                nodes.update(k for n, k in hits_at_hole if n == lid)
            candidates.append(nodes)
            hole_hits_per_via.append(via_hits)
        connected = (
            set.intersection(*candidates) if candidates else set(range(len(copper.parts[lid])))
        )
        # Multi-layer split-ground continuity: when layer `lid` actually carries plane copper
        # (regions or segments, not an empty/flash-only layer), accept split plane islands
        # if plated vias stitch all islands and vias of `pour.net` into the same 3D copper component.
        has_plane_copper = bool(img.layer.regions or img.layer.segments)
        if not connected and has_plane_copper and pts:
            comp_sets_3d = []
            lid_comp_ids = set()
            for via_hits in hole_hits_per_via:
                c3d = set()
                for n, k in via_hits:
                    cid = copper.ids[n, k]
                    c3d.add(cid)
                    if n == lid:
                        lid_comp_ids.add(cid)
                comp_sets_3d.append(c3d)
            common_3d = set.intersection(*comp_sets_3d) if comp_sets_3d else set()
            if len(common_3d) == 1 and lid_comp_ids == common_3d:
                connected = common_3d
        if not connected:
            name = img.layer.filename
            msg = f"{pour.name} has no common copper island on layer {lid} at the required via landings."
            if pts:
                x, y = next((p for p, row in zip(pts, candidates, strict=True) if not row), pts[0])
                near = sorted(map(int, img.tree.query(Point(x, y), predicate="intersects")))
                objects = [img.layer.operations[i].location(img.layer) for i in near]
                loc = {
                    "bbox_mm": [x / MM - 1, y / MM - 1, x / MM + 1, y / MM + 1],
                    "x_mm": x / MM,
                    "y_mm": y / MM,
                    "objects": objects,
                }
            else:
                loc = {"x_mm": None, "y_mm": None}
            findings.append(
                {
                    "code": "FAB_PLANE_DISCONNECTED",
                    "severity": "error",
                    "ref": name,
                    "item": name,
                    "message": msg,
                    "msg": msg,
                    "layer": lid,
                    "nets": [pour.net],
                    "evidence": [name],
                    "review": "Check the copper at each required plated via on this layer.",
                    **loc,
                }
            )
    return findings


def inspect(pcb, fab, bridges=()):
    try:
        copper, pads, contacts, sag = resolve(pcb, fab)
        findings, mapping, honoured = compare(copper, pads, contacts, bridges)
        findings += check_planes(pcb, copper)
        result = copper.summary()
        result.update(
            terminals=mapping,
            exemptions=honoured,
            precision={
                "unit": "nm",
                "grid": GRID_NM,
                "chord_sag": sag,
                "bounds_agree": True,
                "layers": {
                    lid: {
                        "coordinate_step": img.layer.quantum_nm,
                        "arc_error": img.layer.arc_error_nm,
                        "envelope": img.uncertainty,
                    }
                    for lid, img in copper.images.items()
                },
            },
            engine=f"Shapely {sg.__version__} / GEOS {sg.geos_version_string}",
        )
        return result, findings, copper
    except GeometryGap as exc:
        return {"gap": exc.code, "location": exc.location, "hard": exc.hard}, [], None
    except (sg.errors.GEOSException, MemoryError, OverflowError) as exc:
        return (
            {
                "gap": "FAB_GEOMETRY_LIMIT"
                if isinstance(exc, (MemoryError, OverflowError))
                else "FAB_GEOMETRY_ERROR",
                "location": {"reason": f"{type(exc).__name__}: {exc}"},
            },
            [],
            None,
        )
