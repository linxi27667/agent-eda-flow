"""Compare declared board intent to the independently reconstructed copper, in nm."""

from __future__ import annotations

import math
from collections import defaultdict

import shapely as sg
from shapely import LineString, Point, Polygon

from .gerber_ir import MM
from .signoff_engine import run_production_signoff

SCHEMA = "agent-eda-flow/planes/v1"
MIL = 25400
DESIGN_GATES = {
    "S5_HS_VIA_NO_RETURN_STITCH",
    "S6_RETURN_PATH_SPLIT_CROSSING",
    "S6_REF_PLANE_VOID",
    "S6_VIA_WALL_ANTIPAD_SLOT",
}


def _point(pair):
    if (
        not isinstance(pair, list)
        or len(pair) != 2
        or any(type(n) not in (int, float) or not math.isfinite(n) or abs(n) > 100000 for n in pair)
    ):
        raise ValueError("Coordinates must be finite x/y pairs in mm.")
    return tuple(round(n * MM) for n in pair)


def _mm(point):
    return [round(x / MM, 6) for x in point]


def _window(points):
    poly = Polygon([_point(p) for p in points])
    if not poly.is_valid or not poly.area:
        raise ValueError("Invalid allowed opening.")
    return poly


def _names(copper, terminals):
    nets = defaultdict(set)
    for row in terminals:
        for key in row["components"]:
            nets[key].add(row["net"])
    return nets


def _loc(copper, lid, xy):
    x, y = _mm(xy)
    image = copper.images[lid]
    hits = sorted(map(int, image.tree.query(Point(xy), predicate="intersects")), reverse=True)
    return {
        "layer": lid,
        "x_mm": x,
        "y_mm": y,
        "bbox_mm": [x - 1, y - 1, x + 1, y + 1],
        "objects": [image.layer.operations[i].location(image.layer) for i in hits[:8]],
        "evidence": [image.layer.filename],
    }


def _features(part):
    """Look across the copper along edge normals. These are samples, never a process limit."""
    part = sg.orient_polygons(part)
    rings = [ring.coords[:] for ring in (part.exterior, *part.interiors)]
    if sum(map(len, rings)) > 6000:
        return {"coverage": "vertex_budget", "minimum_sample": None, "tips": []}
    tips = []
    segments = []
    for ring in rings:
        for i, (a, b) in enumerate(zip(ring, ring[1:], strict=False)):
            if a == b:
                continue
            prev = ring[i - 1] if i else ring[-2]
            u = (prev[0] - a[0], prev[1] - a[1])
            v = (b[0] - a[0], b[1] - a[1])
            angle = math.degrees(math.atan2(v[0] * u[1] - v[1] * u[0], u[0] * v[0] + u[1] * v[1]))
            if 0 < angle < 90:
                tips.append({"at_mm": _mm(a), "angle_deg": round(angle, 3)})
            segments.append(LineString((a, b)))
    tree = sg.STRtree(segments)
    best = None
    for edge in segments:
        (x, y), (u, v) = edge.coords
        center = ((x + u) / 2, (y + v) / 2)
        # For oriented boundaries the material is on the left.
        length = (
            best[0]
            if best
            else math.hypot(part.bounds[2] - part.bounds[0], part.bounds[3] - part.bounds[1])
        )
        axis = LineString(
            (
                center,
                (
                    center[0] + (y - v) * length / edge.length,
                    center[1] + (u - x) * length / edge.length,
                ),
            )
        )
        for k in tree.query(axis, predicate="intersects"):
            other = segments[k]
            (p, q), (r, s) = other.coords
            if (u - x) * (r - p) + (v - y) * (s - q) > -0.95 * edge.length * other.length:
                continue
            hit = other.intersection(axis)
            if hit.geom_type != "Point" or hit.is_empty:
                continue
            width = math.dist(center, hit.coords[0])
            if width > 1 and (best is None or width < best[0]):
                span = LineString([center, hit.coords[0]])
                if part.buffer(1).covers(span):
                    best = (width, _mm(span.centroid.coords[0]))
    return {
        "coverage": "edge_midpoint_normals",
        "minimum_sample": {"width_mm": round(best[0] / MM, 6), "at_mm": best[1]} if best else None,
        "tips": sorted(tips, key=lambda t: t["angle_deg"])[:8],
    }


def _correlate(pcb, copper, nets):
    design = run_production_signoff(pcb)
    result = []
    for f in design["findings"]:
        if f["gate"] not in DESIGN_GATES:
            continue
        at = Point(f["x"] * MIL, f["y"] * MIL)
        layers = {}
        for lid, tree in copper.trees.items():
            k = tree.nearest(at)
            if k is not None:
                component = copper.ids[lid, int(k)]
                layers[lid] = {
                    "component": component,
                    "nets": sorted(nets[component]),
                    "distance_mm": round(at.distance(copper.parts[lid][k]) / MM, 6),
                }
        result.append(
            {
                "gate": f["gate"],
                "item": f["item"],
                "at_mm": _mm(at.coords[0]),
                "nearest_copper": layers,
            }
        )
    return result


def evaluate(pcb, copper, terminals, plan):
    nets = _names(copper, terminals)
    output = {
        "planes": [],
        "intent": "not_declared",
        "unassigned_components": sorted(set(copper.ids.values()) - set(nets)),
    }
    errors = []
    if plan is None:
        return output, errors
    if (
        not isinstance(plan, dict)
        or plan.get("schema") != SCHEMA
        or not isinstance(plan.get("source"), str)
        or not plan["source"].strip()
        or plan.get("layers") != len(copper.layers)
        or not isinstance(plan.get("planes"), list)
        or not plan["planes"]
    ):
        raise ValueError("Specify source, actual layer count and nonempty planes.")
    output.update(
        intent="declared", source=plan["source"], design_crosscheck=_correlate(pcb, copper, nets)
    )
    holes = sg.STRtree(next(iter(copper.images.values())).holes)
    declared = set()
    for row in plan["planes"]:
        lid, net = row["layer"], row["net"]
        if (
            type(lid) is not int
            or lid not in copper.images
            or not isinstance(net, str)
            or not net
            or (lid, net) in declared
        ):
            raise ValueError("Missing or duplicate layer/net.")
        declared.add((lid, net))
        anchors = [_point(xy) for xy in row["anchors_mm"]]
        if len(set(anchors)) < 2:
            raise ValueError("Declare at least two different plated reference anchors.")
        if not isinstance(row["paths"], list) or not isinstance(row["allowed_voids_mm"], list):
            raise ValueError("Use lists for paths and permitted openings.")
        voids = sg.union_all([_window(poly) for poly in row["allowed_voids_mm"]])

        def fail(code, at, message, signals=(), net=net, lid=lid):
            errors.append(
                {
                    "code": code,
                    "severity": "error",
                    "ref": net,
                    "message": message,
                    "msg": message,
                    "nets": [net, *signals],
                    "review": "Inspect the reference island, via walls and declared openings.",
                    **_loc(copper, lid, at),
                }
            )

        landing = []
        for at in anchors:
            ids = {
                k
                for i in holes.query(Point(at), predicate="within")
                for n, k in copper.hits[i]
                if n == lid and net in nets[copper.ids[n, k]]
            }
            landing.append(ids)
        common = set.intersection(*landing)
        info = {
            "net": net,
            "layer": lid,
            "anchors_mm": row["anchors_mm"],
            "paths": [],
            "common_island": len(common) == 1,
            "anchor_islands": [sorted(s) for s in landing],
            "allowed_openings": len(row["allowed_voids_mm"]),
        }
        output["planes"].append(info)
        if len(common) != 1:
            at = next((xy for xy, s in zip(anchors, landing, strict=True) if not s), anchors[-1])
            fail(
                "FAB_REFERENCE_SPLIT",
                at,
                "Declared plated anchors do not share one finished reference island.",
            )
            continue
        index = next(iter(common))
        island = copper.parts[lid][index]
        info.update(component=copper.ids[lid, index], features=_features(island))
        # Report physical contact of proposed stitching holes and the nearest grounded return for signal vias.
        returns = [i for i, hits in enumerate(copper.hits) if (lid, index) in hits]
        info["stitch_holes"] = returns
        info["signal_vias"] = []
        for i, hits in enumerate(copper.hits):
            if not hits or i in returns:
                continue
            drill = copper.drills[i]
            at = (drill.x_mm, drill.y_mm)
            distance = min(
                math.dist(at, (copper.drills[k].x_mm, copper.drills[k].y_mm)) for k in returns
            )
            info["signal_vias"].append(
                {
                    "hole": i,
                    "at_mm": at,
                    "nets": sorted(nets[copper.ids[hits[0]]]),
                    "nearest_return_mm": round(distance, 6),
                    "plane_gap_mm": round(Point(_point(list(at))).distance(island) / MM, 6),
                }
            )
        for route in row["paths"]:
            signal = route["net"]
            sid = route["signal_layer"]
            if sid == lid or sid not in copper.layers or signal == net:
                raise ValueError("Invalid signal layer or net.")
            path = LineString([_point(pt) for pt in route["points_mm"]])
            if not path.is_simple or path.length <= 0:
                raise ValueError("Invalid return path.")
            tracks = [
                part
                for k, part in enumerate(copper.parts[sid])
                if signal in nets[copper.ids[sid, k]]
            ]
            if not sg.union_all(tracks).covers(path):
                fail(
                    "FAB_SIGNAL_PATH_MISSING",
                    path.centroid.coords[0],
                    "Declared path does not follow finished signal copper.",
                    [signal],
                )
                continue
            required = path.difference(voids)
            if required.length <= 0:
                raise ValueError("Allowed openings exclude the entire return path.")
            gap = required.difference(island)
            info["paths"].append(
                {
                    "net": signal,
                    "layer": sid,
                    "required_mm": round(required.length / MM, 6),
                    "excluded_mm": round((path.length - required.length) / MM, 6),
                    "uncovered_mm": round(gap.length / MM, 6),
                }
            )
            if gap.length > 0:
                fail(
                    "FAB_RETURN_PATH_GAP",
                    gap.interpolate(0.5, normalized=True).coords[0],
                    f"Return path below {signal} is missing {gap.length / MM:.6f} mm of {net}.",
                    [signal],
                )
    required = {
        (pour.layer_id, pour.net) for pour in pcb.pours if "SOLID" in pour.name.upper().split("_")
    }
    if required - declared:
        raise ValueError("Declare all SOLID reference layers.")
    return output, errors
