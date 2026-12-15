"""Gerber image evaluation. No PCB source, net labels or pad expectations enter this module."""

from __future__ import annotations

import math
from dataclasses import dataclass
from itertools import groupby

import shapely as sg
from shapely.geometry import LineString, Point, Polygon, box

from .evidence import digest, sha
from .gerber_ir import MAX_VERTICES, MM, parse_rs274x_gerber

if tuple(map(int, sg.__version__.split(".")[:2])) < (2, 1) or sg.geos_version < (3, 10):
    raise ImportError("Shapely 2.1+ and GEOS 3.10+ required")

GRID_NM = 1
PASSES = (250, 25)


class GeometryGap(Exception):
    def __init__(self, code, location=None, *, hard=False):
        self.code = code
        self.location = location or {}
        self.hard = hard
        super().__init__(code)


def polygons(geometry):
    if geometry.geom_type == "Polygon":
        if not geometry.is_empty:
            yield geometry
    elif hasattr(geometry, "geoms"):
        for part in geometry.geoms:
            yield from polygons(part)


def buffer(geometry, radius, sag):
    n = max(4, math.ceil(math.pi / 2 * math.sqrt(abs(radius) / (8 * sag))))
    if n > 4096:
        raise GeometryGap("FAB_GEOMETRY_LIMIT")
    return sg.buffer(geometry, radius, quad_segs=n)


def _cut_in(path):
    """Accept only exact out-and-back cuts linking an outer contour to simple holes."""
    edges = set()
    for a, b in zip(path, path[1:], strict=False):
        if a == b:
            continue
        if (a, b) in edges:
            raise GeometryGap("FAB_UNSUPPORTED_CONTOUR")
        edges.add((a, b))
    cuts = {(a, b) for a, b in edges if (b, a) in edges}
    outline = edges - cuts
    links = dict(outline)
    if not cuts or len(links) != len(outline) or set(links) != set(links.values()):
        raise GeometryGap("FAB_UNSUPPORTED_CONTOUR")
    rings = []
    while links:
        pt = next(iter(links))
        coords = [pt]
        while pt in links:
            pt = links.pop(pt)
            coords.append(pt)
        if len(coords) < 4 or coords[-1] != coords[0]:
            raise GeometryGap("FAB_UNSUPPORTED_CONTOUR")
        ring = Polygon(coords)
        if not ring.is_valid or ring.area <= 0:
            raise GeometryGap("FAB_UNSUPPORTED_CONTOUR")
        rings.append(ring)
    if len(rings) < 2:
        raise GeometryGap("FAB_UNSUPPORTED_CONTOUR")
    shell, *holes = sorted(rings, key=lambda p: -p.area)
    if any(h.exterior.is_ccw == shell.exterior.is_ccw for h in holes):
        raise GeometryGap("FAB_UNSUPPORTED_CONTOUR")
    result = Polygon(shell.exterior, [h.exterior for h in holes])
    segments = sg.MultiLineString([(a, b) for a, b in cuts if a < b])
    if not result.is_valid or not segments.is_simple or not result.covers(segments):
        raise GeometryGap("FAB_UNSUPPORTED_CONTOUR")
    return result


def _shape(op, sag):
    if op.kind == "region":
        parts = []
        for path in op.paths:
            ring = Polygon(path)
            if not ring.is_valid:
                ring = _cut_in(path)
            parts.append(ring)
        return sg.union_all(parts, grid_size=GRID_NM)
    ap = op.aperture
    path = op.paths[0]
    w, h = ap.width / 2, ap.height / 2
    x, y = path[0]
    if ap.shape == "R":
        rects = [box(a - w, b - h, a + w, b + h) for a, b in path]
        shape = rects[0] if len(rects) == 1 else sg.convex_hull(sg.GeometryCollection(rects))
    elif ap.shape == "O" and w != h:
        a, b = max(w - h, 0), max(h - w, 0)
        shape = buffer(LineString([(x - a, y - b), (x + a, y + b)]), min(w, h), sag)
    else:
        center = Point(x, y) if len(path) == 1 or len(set(path)) == 1 else LineString(path)
        shape = buffer(center, w, sag)
    if ap.hole:
        shape = sg.difference(shape, buffer(Point(x, y), ap.hole / 2, sag), grid_size=GRID_NM)
    return shape


def _expanded(shape, amount, sag):
    if not amount:
        return shape
    # Round joins are inscribed. Account for their chord deficit as well.
    return buffer(
        shape, math.copysign(math.ceil(abs(amount) * 1.025) + 1, amount), max(1, sag // 8)
    )


@dataclass
class Image:
    layer: object
    shapes: list
    tree: object
    groups: list
    uncertainty: int
    holes: list
    hole_errors: list

    def compose(self, direction):
        copper = Polygon()
        for dark, merged in self.groups:
            delta = direction * self.uncertainty * (1 if dark else -1)
            operand = _expanded(merged, delta, 25)
            copper = (sg.union if dark else sg.difference)(copper, operand, grid_size=GRID_NM)
        walls = [
            _expanded(h, -direction * e, 25)
            for h, e in zip(self.holes, self.hole_errors, strict=True)
        ]
        if walls:
            copper = sg.difference(
                copper, sg.union_all(walls, grid_size=GRID_NM), grid_size=GRID_NM
            )
        if not copper.is_valid:
            raise GeometryGap("FAB_INVALID_BOOLEAN_RESULT", {"layer": self.layer.layer_id})
        return copper, walls


def prepare(layers, drills, sag):
    """Return ordered positive/negative mask runs at a particular chord tolerance."""
    holes = []
    errors = []
    used = 0
    for drill in drills:
        where = {"file": drill.source_file, "line": drill.line}
        if (
            not drill.through
            or drill.plated is None
            or (drill.span and drill.span != (1, len(layers)))
        ):
            raise GeometryGap("FAB_UNSUPPORTED_SPAN", where)
        pt = round(drill.x_mm * MM), round(drill.y_mm * MM)
        path = (
            LineString([pt, tuple(round(t * MM) for t in drill.end_mm)])
            if drill.end_mm
            else Point(pt)
        )
        holes.append(buffer(path, drill.diam_mm * MM / 2, sag))
        errors.append(math.ceil(drill.quantum_nm / math.sqrt(2)) + sag + 2)
        used += int(sg.get_num_coordinates(holes[-1])) * max(1, len(layers))
        if used > MAX_VERTICES * 4:
            raise GeometryGap("FAB_GEOMETRY_LIMIT", where)
    images = {}
    for lid, layer in sorted(layers.items()):
        if layer.declared_layer:
            position, role, line = layer.declared_layer
            expected = {1: (1, "Top"), 2: (len(layers), "Bot")}.get(lid, (lid - 13, "Inr"))
            if (position, role) != expected:
                raise GeometryGap(
                    "FAB_LAYER_CONFLICT", {"file": layer.filename, "line": line, "layer": lid}
                )
        if sag != PASSES[0] and layer.arc_error_nm:
            layer = parse_rs274x_gerber(layer.original, lid, layer.filename, sag_nm=sag)
        if (
            layer.gaps
            or layer.errors
            or (not layer.operations and (layer.segments or layer.flashes or layer.regions))
        ):
            raise GeometryGap("FAB_INCOMPLETE_IR", {"file": layer.filename, "layer": lid})
        shapes = []
        for op in layer.operations:
            try:
                shape = _shape(op, sag)
                used += int(sg.get_num_coordinates(shape))
                if used > MAX_VERTICES * 4:
                    raise GeometryGap("FAB_GEOMETRY_LIMIT")
                if shape.is_empty or shape.area <= 0:
                    raise GeometryGap("FAB_GRID_UNRESOLVED")
                shapes.append(shape)
            except GeometryGap as exc:
                exc.location = op.location(layer)
                raise
        runs = []
        for dark, items in groupby(enumerate(layer.operations), key=lambda pair: pair[1].dark):
            operand = sg.union_all([shapes[i] for i, _ in items], grid_size=GRID_NM)
            # (A \ B) union C = A union C when B is covered by C.
            if dark and runs and not runs[-1][0] and sg.covers(operand, runs[-1][1]):
                runs.pop()
            runs.append((dark, operand))
        error = math.ceil(layer.quantum_nm / math.sqrt(2)) + layer.arc_error_nm + sag + 2
        images[lid] = Image(layer, shapes, sg.STRtree(shapes), runs, error, holes, errors)
    return images


@dataclass
class Copper:
    images: dict
    layers: dict
    parts: dict
    trees: dict
    ids: dict
    contacts: list
    component_count: int
    hits: list
    drills: list

    def signature(self):
        """Topology only. Areas shrink and grow by construction."""
        by_island = {}
        for index, row in enumerate(self.hits):
            for key in row:
                by_island.setdefault(key, []).append(index)
        groups = {}
        for key, row in by_island.items():
            groups.setdefault(self.ids[key], []).append((key[0], row))
        return (
            self.component_count,
            tuple((lid, len(parts)) for lid, parts in self.parts.items()),
            sorted(sorted(g) for g in groups.values()),
        )

    def summary(self):
        layers = {}
        for lid, items in self.parts.items():
            layers[lid] = [
                {
                    "component": self.ids[lid, i],
                    "bbox_mm": [v / MM for v in p.bounds],
                    "area_mm2": round(p.area / MM**2, 10),
                    "shape": sha(sg.to_wkb(sg.normalize(p), byte_order=1)),
                }
                for i, p in enumerate(items)
            ]
        return {
            "component_count": self.component_count,
            "layers": layers,
            "drill_contacts": self.contacts,
            "geometry_sha256": digest([layers, self.contacts]),
        }


def reconstruct(images, drills, direction=0):
    """Connectivity is created by polygon unions and nonzero plated wall contacts only."""
    parts, trees, layers, parent = {}, {}, {}, {}
    hits = [[] for _ in drills]
    for lid, image in images.items():
        copper, walls = image.compose(direction)
        layers[lid] = copper
        items = sorted(polygons(copper), key=lambda p: (p.bounds, p.area))
        parts[lid] = items
        trees[lid] = sg.STRtree(items)
        for i in range(len(items)):
            parent[lid, i] = (lid, i)
        for j, wall in enumerate(walls):
            if not drills[j].plated:
                continue
            boundary = sg.set_precision(wall, GRID_NM).boundary
            for i in sorted(map(int, trees[lid].query(boundary))):
                # Center points are voids. Landing on the clearance rim outside the wall is not contact.
                common = sg.intersection(items[i].boundary, boundary, grid_size=GRID_NM)
                if common.length > GRID_NM:
                    hits[j].append((lid, i))

    def root(node):
        while node != parent[node]:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    for nodes in hits:
        for a, b in zip(nodes, nodes[1:], strict=False):
            u, v = root(a), root(b)
            parent[max(u, v)] = min(u, v)
    roots = {r: i for i, r in enumerate(sorted({root(k) for k in parent}), 1)}
    ids = {k: roots[root(k)] for k in parent}
    contacts = [{"hole": i, "layers": sorted(lid for lid, _ in row)} for i, row in enumerate(hits)]
    return Copper(images, layers, parts, trees, ids, contacts, len(roots), hits, drills)
