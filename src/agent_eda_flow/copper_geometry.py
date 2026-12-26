"""Gerber image evaluation. No PCB source, net labels or pad expectations enter this module."""

from __future__ import annotations

import collections
import math
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from itertools import groupby

import numpy as np
import shapely as sg
from shapely.geometry import LineString, MultiLineString, Point, Polygon, box

from .evidence import digest, sha
from .gerber_ir import MAX_VERTICES, MM, parse_rs274x_gerber

if tuple(map(int, sg.__version__.split(".")[:2])) < (2, 1) or sg.geos_version < (3, 10):
    raise ImportError("Shapely 2.1+ and GEOS 3.10+ required")

GRID_NM = 1
PASSES = (250, 25)
_MAX_LAYER_WORKERS = min(12, max(1, os.cpu_count() or 1))
_HUGE_COORD_THRESHOLD = 1500


class GeometryGap(Exception):
    def __init__(self, code, location=None, *, hard=False):
        self.code = code
        self.location = location or {}
        self.hard = hard
        super().__init__(code)


def polygons(geometry):
    if geometry is None or geometry.is_empty:
        return
    if geometry.geom_type == "Polygon":
        yield geometry
    elif hasattr(geometry, "geoms"):
        for part in geometry.geoms:
            yield from polygons(part)


def _heal_polygonal(geometry):
    """Repair invalid GEOS geometry and strip stray 0D/1D slivers so overlays stay purely 2D."""
    if geometry is None or geometry.is_empty:
        return Polygon()
    if geometry.geom_type == "Polygon" and geometry.is_valid and geometry.area > 0:
        return geometry
    cur = geometry
    if not cur.is_valid:
        try:
            cur = sg.make_valid(cur)
        except sg.errors.GEOSException:
            cur = cur.buffer(0)
        if not cur.is_valid:
            cur = cur.buffer(0)
    polys = [p for p in polygons(cur) if p.area > 0]
    if not polys:
        return Polygon()
    if len(polys) == 1:
        return polys[0]
    mp = sg.MultiPolygon(polys)
    if mp.is_valid:
        return mp
    try:
        unioned = sg.unary_union(polys)
    except sg.errors.GEOSException:
        unioned = sg.unary_union([p.buffer(0) for p in polys])
    clean = [p for p in polygons(unioned) if p.area > 0]
    if not clean:
        return Polygon()
    return clean[0] if len(clean) == 1 else sg.MultiPolygon(clean)


def _union_all_direct(items, *, grid_size=GRID_NM):
    """Direct GEOS union_all with snap-rounding fallback and polygonal healing."""
    if not items:
        return Polygon()
    if len(items) == 1:
        res = sg.set_precision(items[0], grid_size) if grid_size else items[0]
        return _heal_polygonal(res)
    try:
        res = sg.union_all(items, grid_size=grid_size)
    except sg.errors.GEOSException:
        try:
            res = sg.union_all([g.buffer(0) for g in items])
        except sg.errors.GEOSException:
            res = sg.unary_union([sg.make_valid(g) for g in items])
    return _heal_polygonal(res)


def _cluster_union_polygons(items, *, grid_size=GRID_NM):
    """Union small/medium polygons by STRtree connected components, skipping disjoint singletons."""
    n = len(items)
    if n == 0:
        return []
    if n == 1:
        g = sg.set_precision(items[0], grid_size) if grid_size else items[0]
        return [p for p in polygons(_heal_polygonal(g)) if p.area > 0]
    if n <= 24:
        return [p for p in polygons(_union_all_direct(items, grid_size=grid_size)) if p.area > 0]

    tree = sg.STRtree(items)
    pad = max(2, 2 * int(grid_size or 1))
    left, right = tree.query(items, predicate="dwithin", distance=pad)
    parent = list(range(n))

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b in zip(left.tolist(), right.tolist(), strict=True):
        if a < b:
            ra, rb = _find(a), _find(b)
            if ra != rb:
                parent[rb] = ra

    comps: dict[int, list] = {}
    for idx in range(n):
        comps.setdefault(_find(idx), []).append(items[idx])

    singles = []
    out_polys = []
    for grp in comps.values():
        if len(grp) == 1:
            singles.append(grp[0])
        else:
            merged = _union_all_direct(grp, grid_size=grid_size)
            for p in polygons(merged):
                if p.area > 0:
                    out_polys.append(p)

    if singles:
        if grid_size:
            snapped = sg.set_precision(np.array(singles, dtype=object), grid_size)
            for g in snapped:
                if g is not None and not g.is_empty:
                    if g.geom_type == "Polygon" and g.is_valid and g.area > 0:
                        out_polys.append(g)
                    else:
                        for p in polygons(_heal_polygonal(g)):
                            if p.area > 0:
                                out_polys.append(p)
        else:
            for g in singles:
                for p in polygons(g):
                    if p.area > 0:
                        out_polys.append(p)
    return out_polys


def _safe_union_all(geoms, *, grid_size=GRID_NM, already_healed=False):
    """Fast exact polygonal union using STRtree connected components & prepared huge-plane filtering."""
    if already_healed:
        items = [g for g in geoms if g is not None and not g.is_empty]
    else:
        items = [_heal_polygonal(g) for g in geoms]
        items = [g for g in items if not g.is_empty]
    if not items:
        return Polygon()
    if len(items) == 1:
        res = sg.set_precision(items[0], grid_size) if grid_size else items[0]
        return _heal_polygonal(res)
    if len(items) <= 32:
        return _union_all_direct(items, grid_size=grid_size)

    # Separate giant plane polygons from small primitives (pads/flashes/tracks) so
    # thousands of disjoint antipad via flashes never enter monolithic plane overlays.
    coords_cnt = sg.get_num_coordinates(np.array(items, dtype=object))
    huge_mask = coords_cnt >= _HUGE_COORD_THRESHOLD
    if not np.any(huge_mask):
        polys = _cluster_union_polygons(items, grid_size=grid_size)
        if not polys:
            return Polygon()
        if len(polys) == 1:
            return polys[0]
        mp = sg.MultiPolygon(polys)
        return mp if mp.is_valid else _union_all_direct(polys, grid_size=grid_size)

    huge_items = [items[i] for i in np.where(huge_mask)[0]]
    small_items = [items[i] for i in np.where(~huge_mask)[0]]
    huge_u = _union_all_direct(huge_items, grid_size=grid_size)
    if not small_items:
        return huge_u

    sg.prepare(huge_u)
    sm_arr = np.array(small_items, dtype=object)
    margin = max(4, 4 * int(grid_size or 1))
    inter = sg.dwithin(huge_u, sm_arr, margin)
    disjoint_small = [small_items[i] for i in np.where(~inter)[0]]
    touch_small = [small_items[i] for i in np.where(inter)[0]]

    need_union = []
    if touch_small:
        t_arr = np.array(touch_small, dtype=object)
        # Drop shapes strictly inside `huge_u` by >= `margin` nm (zero boundary snap impact).
        t_exp = sg.buffer(t_arr, margin, quad_segs=1)
        subsumed = sg.contains_properly(huge_u, t_exp)
        need_union = [touch_small[i] for i in np.where(~subsumed)[0]]

    if need_union:
        need_clustered = _cluster_union_polygons(need_union, grid_size=grid_size)
        if need_clustered:
            huge_u = _union_all_direct([huge_u, *need_clustered], grid_size=grid_size)

    disjoint_polys = _cluster_union_polygons(disjoint_small, grid_size=grid_size) if disjoint_small else []
    all_polys = [p for p in polygons(huge_u) if p.area > 0]
    all_polys.extend(disjoint_polys)
    if not all_polys:
        return Polygon()
    if len(all_polys) == 1:
        return all_polys[0]
    mp = sg.MultiPolygon(all_polys)
    return mp if mp.is_valid else _union_all_direct(all_polys, grid_size=grid_size)


def _safe_binary_overlay(op_fn, a, b, *, grid_size=GRID_NM, healed=False):
    ha = a if healed else _heal_polygonal(a)
    hb = b if healed else _heal_polygonal(b)
    if hb.is_empty:
        return Polygon() if op_fn is sg.intersection else ha
    if ha.is_empty:
        return hb if op_fn is sg.union else Polygon()
    try:
        res = op_fn(ha, hb, grid_size=grid_size)
    except sg.errors.GEOSException:
        try:
            res = op_fn(ha.buffer(0), hb.buffer(0), grid_size=grid_size)
        except sg.errors.GEOSException:
            res = op_fn(sg.make_valid(ha), sg.make_valid(hb))
    return _heal_polygonal(res)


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
                try:
                    ring = _cut_in(path)
                except GeometryGap:
                    ring = _heal_polygonal(ring)
            else:
                ring = _heal_polygonal(ring)
            if not ring.is_empty:
                parts.append(ring)
        return _safe_union_all(parts, grid_size=GRID_NM, already_healed=True)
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
        shape = _safe_binary_overlay(
            sg.difference, shape, buffer(Point(x, y), ap.hole / 2, sag), grid_size=GRID_NM
        )
    return _heal_polygonal(shape)


_DEFAULT_SHAPE = _shape


def _expanded(shape, amount, sag):
    if not amount or shape is None or shape.is_empty:
        return shape
    # Round joins are inscribed. Account for their chord deficit as well.
    radius = math.copysign(math.ceil(abs(amount) * 1.025) + 1, amount)
    eff_sag = max(1, sag // 8)
    n = max(4, math.ceil(math.pi / 2 * math.sqrt(abs(radius) / (8 * eff_sag))))
    if n > 4096:
        raise GeometryGap("FAB_GEOMETRY_LIMIT")

    if shape.geom_type == "MultiPolygon" and len(shape.geoms) > 8:
        parts_arr = np.array(list(shape.geoms), dtype=object)
        buf_arr = sg.buffer(parts_arr, radius, quad_segs=n)
        non_empty = [g for g in buf_arr if g is not None and not g.is_empty and g.area > 0]
        if not non_empty:
            return Polygon()
        if radius < 0:
            # Shrinking disjoint polygons preserves disjointness; skip monolithic dissolve.
            polys = []
            for g in non_empty:
                if g.geom_type == "Polygon" and g.is_valid:
                    polys.append(g)
                else:
                    polys.extend(p for p in polygons(_heal_polygonal(g)) if p.area > 0)
            if not polys:
                return Polygon()
            if len(polys) == 1:
                return polys[0]
            mp = sg.MultiPolygon(polys)
            return mp if mp.is_valid else _safe_union_all(polys, grid_size=GRID_NM, already_healed=True)
        return _safe_union_all(non_empty, grid_size=GRID_NM)
    return sg.buffer(shape, radius, quad_segs=n)


def _subtract_walls(copper, walls, wall_tree, wall_isolated=None):
    """Subtract drill walls per copper polygon via STRtree & exact interior hole punching."""
    if copper is None or copper.is_empty or not walls:
        return copper
    parts = [p for p in polygons(copper) if p.area > 0]
    if not parts:
        return Polygon()

    margin = max(4, 4 * GRID_NM)
    out_polys = []
    for p in parts:
        hit_idxs = wall_tree.query(p, predicate="intersects")
        if len(hit_idxs) == 0:
            out_polys.append(p)
            continue
        idxs = [int(idx) for idx in hit_idxs]
        # Fast exact interior hole punching: any pairwise-disjoint simple drill circle
        # strictly inside `p` by >= `margin` nm can be added directly as a Polygon interior
        # ring with zero GEOS OverlayNG cost (mathematically identical to `p \ w`).
        interior_holes = []
        boundary_walls = []
        if wall_isolated is not None:
            cand_iso = [idx for idx in idxs if wall_isolated[idx]]
            for idx in idxs:
                if not wall_isolated[idx]:
                    boundary_walls.append(walls[idx])
            if cand_iso:
                sg.prepare(p)
                w_arr = np.array([walls[idx] for idx in cand_iso], dtype=object)
                w_exp = sg.buffer(w_arr, margin, quad_segs=1)
                strict_in = sg.contains_properly(p, w_exp)
                for idx, is_in in zip(cand_iso, strict_in.tolist(), strict=True):
                    if is_in:
                        interior_holes.append(walls[idx].exterior)
                    else:
                        boundary_walls.append(walls[idx])
        else:
            boundary_walls = [walls[idx] for idx in idxs]

        cur_p = p
        if interior_holes:
            cur_p = Polygon(cur_p.exterior, [*cur_p.interiors, *interior_holes])

        if not boundary_walls:
            if cur_p.area > 0:
                out_polys.append(cur_p)
            continue
        if len(boundary_walls) == 1:
            diff = _safe_binary_overlay(
                sg.difference, cur_p, boundary_walls[0], grid_size=GRID_NM, healed=True
            )
        else:
            merged_w = _safe_union_all(boundary_walls, grid_size=GRID_NM, already_healed=True)
            diff = _safe_binary_overlay(sg.difference, cur_p, merged_w, grid_size=GRID_NM, healed=True)
        for dp in polygons(diff):
            if dp.area > 0:
                out_polys.append(dp)

    if not out_polys:
        return Polygon()
    if len(out_polys) == 1:
        return out_polys[0]
    mp = sg.MultiPolygon(out_polys)
    return mp if mp.is_valid else _union_all_direct(out_polys, grid_size=GRID_NM)


def _union_run_ops(item_list, shapes, sag):
    """Combine a contiguous same-polarity run using Minkowski line-merge for circular strokes."""
    if _shape is not _DEFAULT_SHAPE or len(item_list) < 32:
        return _safe_union_all([shapes[i] for i, _ in item_list], grid_size=GRID_NM, already_healed=True)

    # Minkowski identity: union_i(buffer(L_i, r)) == buffer(line_merge(MultiLineString(L_i)), r).
    # Collapses thousands of plane-perimeter G02/G03 arcs into a single GEOS buffer call.
    by_circ_width: dict[int, list[tuple[int, LineString]]] = collections.defaultdict(list)
    region_shapes = []
    other_shapes = []
    for idx, op in item_list:
        if (
            op.kind in ("draw", "arc")
            and op.aperture is not None
            and op.aperture.shape == "C"
            and not op.aperture.hole
        ):
            path = op.paths[0]
            if len(path) >= 2 and len(set(path)) > 1:
                by_circ_width[op.aperture.width].append((idx, LineString(path)))
                continue
        if op.kind == "region":
            region_shapes.append(shapes[idx])
        else:
            other_shapes.append(shapes[idx])

    merged_strokes = []
    for width, entries in by_circ_width.items():
        if len(entries) >= 8:
            mls = sg.line_merge(MultiLineString([ln for _, ln in entries]))
            merged_strokes.append(_heal_polygonal(buffer(mls, width / 2, sag)))
        else:
            for idx, _ in entries:
                other_shapes.append(shapes[idx])

    base_items = [*region_shapes, *merged_strokes]
    if base_items and other_shapes:
        base_u = (
            _union_all_direct(base_items, grid_size=GRID_NM)
            if len(base_items) > 1
            else base_items[0]
        )
        return _safe_union_all([base_u, *other_shapes], grid_size=GRID_NM, already_healed=True)
    return _safe_union_all([*base_items, *other_shapes], grid_size=GRID_NM, already_healed=True)


def _build_walls(holes, hole_errors, direction):
    if not holes:
        return [], None, []
    if direction == 0:
        raw_walls = list(holes)
    else:
        raw_walls = [
            _expanded(h, -direction * e, 25)
            for h, e in zip(holes, hole_errors, strict=True)
        ]
    # Snap drill walls to GRID_NM once so interior hole rings match wall boundaries bit-for-bit.
    snapped = sg.set_precision(np.array(raw_walls, dtype=object), GRID_NM)
    walls = [
        w if (w is not None and w.geom_type == "Polygon" and w.is_valid and w.area > 0) else _heal_polygonal(rw)
        for w, rw in zip(snapped, raw_walls, strict=True)
    ]
    wtree = sg.STRtree(walls)
    margin = max(4, 4 * GRID_NM)
    left, right = wtree.query(walls, predicate="dwithin", distance=margin)
    overlapping = set()
    for a, b in zip(left.tolist(), right.tolist(), strict=True):
        if a != b:
            overlapping.add(a)
            overlapping.add(b)
    wall_isolated = [
        (idx not in overlapping) and w.geom_type == "Polygon" and len(w.interiors) == 0 and w.area > 0
        for idx, w in enumerate(walls)
    ]
    return walls, wtree, wall_isolated


@dataclass
class Image:
    layer: object
    shapes: list
    tree: object
    groups: list
    uncertainty: int
    holes: list
    hole_errors: list

    def compose(self, direction, *, precomputed_walls=None, wall_tree=None, wall_isolated=None):
        try:
            copper = Polygon()
            for dark, merged in self.groups:
                delta = direction * self.uncertainty * (1 if dark else -1)
                operand = _expanded(merged, delta, 25)
                if copper.is_empty and dark:
                    copper = operand if delta == 0 else _heal_polygonal(operand)
                else:
                    copper = _safe_binary_overlay(
                        sg.union if dark else sg.difference,
                        copper,
                        operand,
                        grid_size=GRID_NM,
                        healed=(delta == 0),
                    )
            if precomputed_walls is not None:
                walls = precomputed_walls
                wtree = wall_tree if wall_tree is not None else (sg.STRtree(walls) if walls else None)
                wiso = wall_isolated
            else:
                walls, wtree, wiso = _build_walls(self.holes, self.hole_errors, direction)
            if walls and wtree is not None:
                copper = _subtract_walls(copper, walls, wtree, wiso)
            if not copper.is_empty and not copper.is_valid:
                copper = _heal_polygonal(copper)
            if not copper.is_valid:
                raise GeometryGap(
                    "FAB_INVALID_BOOLEAN_RESULT",
                    {"file": self.layer.filename, "layer": self.layer.layer_id},
                )
            return copper, walls
        except sg.errors.GEOSException as exc:
            raise GeometryGap(
                "FAB_GEOMETRY_ERROR",
                {
                    "file": self.layer.filename,
                    "layer": self.layer.layer_id,
                    "reason": f"{type(exc).__name__}: {exc}",
                },
            ) from exc


def _cumulative_vertex_limit(copper_layer_count: int) -> int:
    """Scale the multi-layer cumulative vertex guard cleanly by copper layer count.

    Keeps the `4 * MAX_VERTICES` baseline for 1L-4L boards and preserves
    monkeypatched `MAX_VERTICES` fail-closed tests while scaling at
    `0.75 * MAX_VERTICES` per layer (`1,500,000 * copper_layer_count` at the
    default `MAX_VERTICES = 2,000,000`) so dense 10L/12L/16L full-pour boards
    never hit a false geometry limit.
    """
    layers = max(1, int(copper_layer_count))
    per_layer = max(1, (MAX_VERTICES * 3) // 4) if MAX_VERTICES > 0 else 0
    return max(MAX_VERTICES * 4, per_layer * layers)


def _prepare_single_layer(lid, layer, n_layers, sag, holes, errors, base_used):
    if layer.declared_layer:
        position, role, line = layer.declared_layer
        expected = {1: (1, "Top"), 2: (n_layers, "Bot")}.get(lid, (lid - 13, "Inr"))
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
    layer_used = 0
    per_layer_limit = MAX_VERTICES * 4
    total_limit = _cumulative_vertex_limit(n_layers)
    for op_idx, op in enumerate(layer.operations):
        try:
            shape = _shape(op, sag)
            layer_used += int(sg.get_num_coordinates(shape))
            if layer_used > per_layer_limit or base_used + layer_used > total_limit:
                raise GeometryGap("FAB_GEOMETRY_LIMIT")
            if shape.is_empty or shape.area <= 0:
                raise GeometryGap("FAB_GRID_UNRESOLVED")
            shapes.append(shape)
        except GeometryGap as exc:
            loc = dict(op.location(layer))
            loc["primitive_index"] = op_idx
            exc.location = loc
            raise
        except sg.errors.GEOSException as exc:
            loc = dict(op.location(layer))
            loc["primitive_index"] = op_idx
            loc["reason"] = f"{type(exc).__name__}: {exc}"
            raise GeometryGap("FAB_GEOMETRY_ERROR", loc) from exc

    runs = []
    for dark, items in groupby(enumerate(layer.operations), key=lambda pair: pair[1].dark):
        item_list = list(items)
        try:
            operand = _union_run_ops(item_list, shapes, sag)
        except sg.errors.GEOSException as exc:
            first_idx, first_op = item_list[0]
            loc = dict(first_op.location(layer))
            loc["primitive_index"] = first_idx
            loc["reason"] = f"{type(exc).__name__}: {exc}"
            raise GeometryGap("FAB_GEOMETRY_ERROR", loc) from exc
        # (A \ B) union C = A union C when B is covered by C.
        if dark and runs and not runs[-1][0] and sg.covers(operand, runs[-1][1]):
            runs.pop()
        runs.append((dark, operand))

    error = math.ceil(layer.quantum_nm / math.sqrt(2)) + layer.arc_error_nm + sag + 2
    img = Image(layer, shapes, sg.STRtree(shapes), runs, error, holes, errors)
    return lid, img, layer_used


def prepare(layers, drills, sag):
    """Return ordered positive/negative mask runs at a particular chord tolerance."""
    holes = []
    errors = []
    used = 0
    n_layers = len(layers)
    total_limit = _cumulative_vertex_limit(n_layers)
    for drill in drills:
        where = {"file": drill.source_file, "line": drill.line}
        if (
            not drill.through
            or drill.plated is None
            or (drill.span and drill.span != (1, n_layers))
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
        used += int(sg.get_num_coordinates(holes[-1])) * max(1, n_layers)
        if used > total_limit:
            raise GeometryGap("FAB_GEOMETRY_LIMIT", where)

    sorted_layers = sorted(layers.items())
    total_ops = sum(len(lyr.operations) for _, lyr in sorted_layers)
    use_threads = len(sorted_layers) > 1 and total_ops >= 64 and _MAX_LAYER_WORKERS > 1

    images = {}
    if use_threads:
        workers = min(len(sorted_layers), _MAX_LAYER_WORKERS)
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [
                ex.submit(_prepare_single_layer, lid, lyr, n_layers, sag, holes, errors, used)
                for lid, lyr in sorted_layers
            ]
            # Collect in deterministic sorted lid order and enforce exact cumulative vertex guard
            for fut in futs:
                lid, img, layer_used = fut.result()
                used += layer_used
                if used > total_limit:
                    raise GeometryGap("FAB_GEOMETRY_LIMIT", {"file": img.layer.filename, "layer": lid})
                images[lid] = img
    else:
        for lid, lyr in sorted_layers:
            lid_out, img, layer_used = _prepare_single_layer(
                lid, lyr, n_layers, sag, holes, errors, used
            )
            used += layer_used
            if used > total_limit:
                raise GeometryGap("FAB_GEOMETRY_LIMIT", {"file": img.layer.filename, "layer": lid_out})
            images[lid_out] = img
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
        def _summarize_layer(lid, items):
            return lid, [
                {
                    "component": self.ids[lid, i],
                    "bbox_mm": [v / MM for v in p.bounds],
                    "area_mm2": round(p.area / MM**2, 10),
                    "shape": sha(sg.to_wkb(sg.normalize(p), byte_order=1)),
                }
                for i, p in enumerate(items)
            ]

        layer_items = list(self.parts.items())
        total_parts = sum(len(items) for _, items in layer_items)
        if len(layer_items) > 1 and total_parts >= 128 and _MAX_LAYER_WORKERS > 1:
            with ThreadPoolExecutor(max_workers=min(len(layer_items), _MAX_LAYER_WORKERS)) as ex:
                layers = dict(ex.map(lambda kv: _summarize_layer(kv[0], kv[1]), layer_items))
        else:
            layers = dict(_summarize_layer(lid, items) for lid, items in layer_items)
        return {
            "component_count": self.component_count,
            "layers": layers,
            "drill_contacts": self.contacts,
            "geometry_sha256": digest([layers, self.contacts]),
        }


def _reconstruct_single_layer(
    lid, image, drills, direction, shared_walls, wall_tree, wall_isolated, wall_boundaries
):
    copper, _ = image.compose(
        direction,
        precomputed_walls=shared_walls,
        wall_tree=wall_tree,
        wall_isolated=wall_isolated,
    )
    items = sorted(polygons(copper), key=lambda p: (p.bounds, p.area))
    tree = sg.STRtree(items)

    # Index individual exterior/interior rings of multi-hole plane polygons so plated drill
    # wall contact checks intersect O(1) rings (~32 verts) instead of a 350k-vert MultiLineString.
    ring_index = {}
    for idx, poly in enumerate(items):
        if len(poly.interiors) >= 8:
            rings = [poly.exterior, *poly.interiors]
            ring_index[idx] = (rings, sg.STRtree(rings))

    layer_hits = []
    d_tol = max(2, 2 * GRID_NM)
    plated_js = [j for j, b in enumerate(wall_boundaries) if b is not None]
    if plated_js and items:
        b_arr = np.array([wall_boundaries[j] for j in plated_js], dtype=object)
        # Pure C R-tree bbox query expanded by `d_tol` avoids unindexed GEOSDistanceWithin
        # against 350k-vertex plane polygons; exact ring intersections filter candidates below.
        bb = sg.bounds(b_arr)
        b_boxes = sg.box(bb[:, 0] - d_tol, bb[:, 1] - d_tol, bb[:, 2] + d_tol, bb[:, 3] + d_tol)
        q_left, q_right = tree.query(b_boxes)
        cand_by_pos: dict[int, list[int]] = {}
        for pos, poly_i in zip(q_left.tolist(), q_right.tolist(), strict=True):
            cand_by_pos.setdefault(pos, []).append(poly_i)
        for pos, poly_idxs in cand_by_pos.items():
            j = plated_js[pos]
            boundary = wall_boundaries[j]
            bbox_j = b_boxes[pos]
            for i in sorted(poly_idxs):
                # Center points are voids. Landing on the clearance rim outside the wall is not contact.
                if i in ring_index:
                    rings, rtree = ring_index[i]
                    rcands = rtree.query(bbox_j)
                    if len(rcands) == 0:
                        continue
                    tot_len = 0.0
                    for ri in rcands:
                        ring_g = rings[int(ri)]
                        if sg.dwithin(ring_g, boundary, d_tol):
                            tot_len += sg.intersection(ring_g, boundary, grid_size=GRID_NM).length
                            if tot_len > GRID_NM:
                                break
                    if tot_len > GRID_NM:
                        layer_hits.append((j, i))
                else:
                    if sg.dwithin(items[i], boundary, d_tol):
                        common = sg.intersection(items[i].boundary, boundary, grid_size=GRID_NM)
                        if common.length > GRID_NM:
                            layer_hits.append((j, i))
    return lid, copper, items, tree, layer_hits


def reconstruct(images, drills, direction=0):
    """Connectivity is created by polygon unions and nonzero plated wall contacts only."""
    parts, trees, layers, parent = {}, {}, {}, {}
    hits = [[] for _ in drills]
    if not images:
        return Copper(images, layers, parts, trees, {}, [], 0, hits, drills)

    # Compute drill walls and plated boundaries ONCE for this direction and share across all layers.
    first_img = next(iter(images.values()))
    shared_walls, wall_tree, wall_isolated = _build_walls(
        first_img.holes, first_img.hole_errors, direction
    )
    wall_boundaries = [
        w.boundary if drills[j].plated else None
        for j, w in enumerate(shared_walls)
    ]

    image_items = list(images.items())
    total_groups = sum(len(img.shapes) for _, img in image_items)
    use_threads = len(image_items) > 1 and total_groups >= 64 and _MAX_LAYER_WORKERS > 1

    if use_threads:
        workers = min(len(image_items), _MAX_LAYER_WORKERS)
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [
                ex.submit(
                    _reconstruct_single_layer,
                    lid,
                    img,
                    drills,
                    direction,
                    shared_walls,
                    wall_tree,
                    wall_isolated,
                    wall_boundaries,
                )
                for lid, img in image_items
            ]
            layer_results = [fut.result() for fut in futs]
    else:
        layer_results = [
            _reconstruct_single_layer(
                lid, img, drills, direction, shared_walls, wall_tree, wall_isolated, wall_boundaries
            )
            for lid, img in image_items
        ]

    for lid, copper, items, tree, layer_hits in layer_results:
        layers[lid] = copper
        parts[lid] = items
        trees[lid] = tree
        for i in range(len(items)):
            parent[lid, i] = (lid, i)
        for j, i in layer_hits:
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
