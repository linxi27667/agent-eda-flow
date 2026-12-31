"""Artwork return-corridor, IPC-2221 branch current budget, and Kelvin sense auditing (`W7.8`).

Clean-room native implementation using Shapely planar geometry and analytical electro-thermal
formulas only. All PCB measurements are mil-native (`1 mil = 0.0254 mm = 25400 nm`), with
automatic nm-to-mil normalization for reference planes produced by `gerber_ir`/`copper_geometry`.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

import shapely as sg
from shapely import affinity
from shapely.geometry import LineString, MultiPolygon, Polygon, box
from shapely.geometry.base import BaseGeometry

from .eprj3_parser import ParsedPcb, active_copper_layers, is_copper_layer_id

MM_PER_MIL = 0.0254
NM_PER_MIL = 25400.0
UM_PER_MIL = 25.4
COPPER_UM_PER_OZ = 34.79
COPPER_RHO_20_OHM_M = 1.724e-8
COPPER_ALPHA_PER_K = 0.00393

_EPS_MIL = 1e-3
_AREA_EPS_MIL2 = 1e-3
_DEFAULT_PER_VIA_ADVISORY_A = 1.0
_DEFAULT_KELVIN_MAX_VIAS = 2
_INVALID_VIA_TYPES = frozenset({"NPTH", "UNPLATED", "SLOT", "MECHANICAL", "BLIND", "BURIED"})


def mm_to_mil(mm: float) -> float:
    """Convert millimeters to mils."""
    return float(mm) / MM_PER_MIL


def mil_to_mm(mil: float) -> float:
    """Convert mils to millimeters."""
    return float(mil) * MM_PER_MIL


def ipc2221_width_mil(
    amps: float,
    rise_c: float = 20.0,
    copper_oz: float = 1.0,
    outer: bool = True,
) -> float:
    """Compute IPC-2221 minimum copper trace width in mils for steady-state current `amps`."""
    i_val = float(amps)
    dt = float(rise_c)
    oz = float(copper_oz)
    if i_val < 0.0:
        raise ValueError(f"amps must be >= 0, got {amps!r}")
    if dt <= 0.0:
        raise ValueError(f"rise_c must be > 0, got {rise_c!r}")
    if oz <= 0.0:
        raise ValueError(f"copper_oz must be > 0, got {copper_oz!r}")
    if i_val == 0.0:
        return 0.0
    k = 0.048 if outer else 0.024
    area_sq_mil = (i_val / (k * (dt ** 0.44))) ** (1.0 / 0.725)
    thickness_mil = (oz * COPPER_UM_PER_OZ) / UM_PER_MIL
    return area_sq_mil / thickness_mil


def trace_resistance_ohm(
    length_mil: float,
    width_mil: float,
    copper_oz: float = 1.0,
    temp_c: float = 45.0,
) -> float:
    """Compute DC trace resistance in ohms using temperature-adjusted copper resistivity."""
    length = float(length_mil)
    width = float(width_mil)
    oz = float(copper_oz)
    temp = float(temp_c)
    if length < 0.0:
        raise ValueError(f"length_mil must be >= 0, got {length_mil!r}")
    if width <= 0.0:
        raise ValueError(f"width_mil must be > 0, got {width_mil!r}")
    if oz <= 0.0:
        raise ValueError(f"copper_oz must be > 0, got {copper_oz!r}")
    if length == 0.0:
        return 0.0
    rho_t = COPPER_RHO_20_OHM_M * (1.0 + COPPER_ALPHA_PER_K * (temp - 20.0))
    length_m = length * MM_PER_MIL * 1e-3
    width_m = width * MM_PER_MIL * 1e-3
    thickness_m = oz * COPPER_UM_PER_OZ * 1e-6
    return rho_t * length_m / (width_m * thickness_m)


def _norm_net(net: str | None) -> str:
    return (net or "").strip().upper()


def _xy_key(x: float, y: float) -> tuple[int, int]:
    """Snap coordinates to 0.01 mil (~0.25 um) for exact via-site deduplication."""
    return (round(float(x) * 100.0), round(float(y) * 100.0))


def _seg_len(tr: Any) -> float:
    return math.hypot(float(tr.x2) - float(tr.x1), float(tr.y2) - float(tr.y1))


def _physical_layer_key(layer_id: int) -> tuple[int, int]:
    if layer_id == 1:
        return (0, 1)
    if layer_id == 2:
        return (2, 2)
    return (1, int(layer_id))


def _ordered_copper_layers(pcb: Any, reference_planes: Mapping[int, Any]) -> list[int]:
    explicit = getattr(pcb, "copper_layers", None)
    if explicit:
        cu = {int(lid) for lid in explicit if is_copper_layer_id(int(lid))}
    else:
        cu = set(active_copper_layers(pcb)) if isinstance(pcb, ParsedPcb) else {
            int(lid) for lid in (getattr(pcb, "layers", None) or {}) if is_copper_layer_id(int(lid))
        }
    for tr in getattr(pcb, "tracks", None) or ():
        lid = int(tr.layer_id)
        if is_copper_layer_id(lid):
            cu.add(lid)
    for lid in reference_planes:
        if is_copper_layer_id(int(lid)):
            cu.add(int(lid))
    return sorted(cu, key=_physical_layer_key)


def _iter_polygons(geom: BaseGeometry) -> Iterable[Polygon]:
    if geom.is_empty:
        return
    if geom.geom_type == "Polygon":
        yield geom  # type: ignore[misc]
    elif hasattr(geom, "geoms"):
        for part in geom.geoms:
            yield from _iter_polygons(part)


def _heal_polygonal(geom: BaseGeometry | None) -> BaseGeometry:
    if geom is None or geom.is_empty:
        return Polygon()
    if geom.geom_type == "Polygon" and geom.is_valid and geom.area > 0.0:
        return geom
    cur = geom
    if not cur.is_valid:
        try:
            cur = sg.make_valid(cur)
        except sg.errors.GEOSException:
            cur = cur.buffer(0)
        if not cur.is_valid:
            cur = cur.buffer(0)
    polys = [p for p in _iter_polygons(cur) if p.area > 0.0]
    if not polys:
        return Polygon()
    if len(polys) == 1:
        return polys[0]
    mp = MultiPolygon(polys)
    if mp.is_valid:
        return mp
    healed = sg.unary_union(polys)
    clean = [p for p in _iter_polygons(healed) if p.area > 0.0]
    if not clean:
        return Polygon()
    return clean[0] if len(clean) == 1 else MultiPolygon(clean)


def _pcb_reference_bbox(pcb: Any) -> tuple[float, float, float, float] | None:
    bb = getattr(pcb, "board_bbox", None)
    if bb and len(bb) == 4:
        x1, y1, x2, y2 = (float(v) for v in bb)
        if x2 > x1 and y2 > y1:
            return (x1, y1, x2, y2)
    xs: list[float] = []
    ys: list[float] = []
    for tr in getattr(pcb, "tracks", None) or ():
        xs.extend([float(tr.x1), float(tr.x2)])
        ys.extend([float(tr.y1), float(tr.y2)])
    for v in getattr(pcb, "vias", None) or ():
        xs.append(float(v.x))
        ys.append(float(v.y))
    comps = getattr(pcb, "components", None) or {}
    for comp in comps.values():
        for pad in getattr(comp, "pads", None) or ():
            xs.append(float(pad.x))
            ys.append(float(pad.y))
    if not xs:
        return None
    return (min(xs), min(ys), max(xs), max(ys))


def _normalize_planes_to_mil(
    pcb: Any,
    reference_planes: Mapping[int, BaseGeometry],
) -> dict[int, BaseGeometry]:
    healed: dict[int, BaseGeometry] = {
        int(lid): _heal_polygonal(geom) for lid, geom in reference_planes.items()
    }
    non_empty = [g for g in healed.values() if not g.is_empty]
    if not non_empty:
        return healed

    min_x = min(g.bounds[0] for g in non_empty)
    min_y = min(g.bounds[1] for g in non_empty)
    max_x = max(g.bounds[2] for g in non_empty)
    max_y = max(g.bounds[3] for g in non_empty)
    plane_span = max(max_x - min_x, max_y - min_y)

    pcb_bb = _pcb_reference_bbox(pcb)
    scale_from_nm = False
    if pcb_bb is not None:
        pcb_span = max(pcb_bb[2] - pcb_bb[0], pcb_bb[3] - pcb_bb[1])
        if pcb_span > 0.0:
            scaled_span = plane_span / NM_PER_MIL
            if (
                plane_span / pcb_span > 500.0
                and min(pcb_span * 0.05, 5.0) <= scaled_span <= max(pcb_span * 10.0, 50.0)
            ):
                scale_from_nm = True
        elif plane_span > 500_000.0:
            scale_from_nm = True
    elif plane_span > 500_000.0:
        scale_from_nm = True

    if scale_from_nm:
        inv = 1.0 / NM_PER_MIL
        healed = {
            lid: affinity.scale(g, xfact=inv, yfact=inv, origin=(0.0, 0.0)) if not g.is_empty else g
            for lid, g in healed.items()
        }
    for g in healed.values():
        if not g.is_empty:
            sg.prepare(g)
    return healed


def _is_valid_pth_via(via: Any) -> bool:
    if getattr(via, "unsupported_reason", None):
        return False
    vtype = str(getattr(via, "via_type", "NORMAL") or "NORMAL").strip().upper()
    if vtype in _INVALID_VIA_TYPES:
        return False
    return float(getattr(via, "hole_d", 0.0) or 0.0) > 0.0


def _collect_all_vias(pcb: Any) -> list[Any]:
    vias = list(getattr(pcb, "vias", None) or ())
    fp_vias = getattr(pcb, "footprint_vias", None) or ()
    if fp_vias:
        vias.extend(fp_vias)
    return vias


def _dedup_vias_by_xy(
    pcb: Any,
) -> tuple[dict[tuple[int, int], list[Any]], list[dict[str, Any]]]:
    """Group vias by physical XY coordinate and isolate conflicting-net or conflicting-drill sites."""
    by_site: dict[tuple[int, int], list[Any]] = defaultdict(list)
    for via in _collect_all_vias(pcb):
        by_site[_xy_key(via.x, via.y)].append(via)

    clean_sites: dict[tuple[int, int], list[Any]] = {}
    conflicting: list[dict[str, Any]] = []
    for site in sorted(by_site):
        group = by_site[site]
        nets = {_norm_net(getattr(v, "net", "")) for v in group}
        drills = {round(float(getattr(v, "hole_d", 0.0) or 0.0), 2) for v in group}
        if len(nets) > 1 or len(drills) > 1:
            conflicting.append(
                {
                    "x_mil": round(float(group[0].x), 3),
                    "y_mil": round(float(group[0].y), 3),
                    "nets": sorted(nets),
                    "hole_d_mils": sorted(drills),
                    "via_ids": [str(getattr(v, "via_id", "")) for v in group],
                    "reason": "conflicting_nets" if len(nets) > 1 else "conflicting_drills",
                }
            )
        else:
            clean_sites[site] = group
    return clean_sites, conflicting


def _via_touching_layers(pcb: Any, via: Any, net_tracks: Sequence[Any], net_pads: Sequence[Any]) -> set[int]:
    vx, vy = float(via.x), float(via.y)
    tol = max(float(getattr(via, "via_d", 0.0) or 0.0) * 0.5, 1.0) + 1.0
    layers: set[int] = set()
    for tr in net_tracks:
        if math.hypot(float(tr.x1) - vx, float(tr.y1) - vy) <= tol or math.hypot(
            float(tr.x2) - vx, float(tr.y2) - vy
        ) <= tol:
            if is_copper_layer_id(int(tr.layer_id)):
                layers.add(int(tr.layer_id))
    for pad in net_pads:
        hw = max(float(getattr(pad, "width", 0.0) or 0.0) * 0.5, 0.5) + tol
        hh = max(float(getattr(pad, "height", 0.0) or 0.0) * 0.5, 0.5) + tol
        if abs(float(pad.x) - vx) <= hw and abs(float(pad.y) - vy) <= hh:
            plid = int(getattr(pad, "layer_id", 0))
            if plid == 12:
                layers.update(_ordered_copper_layers(pcb, {}))
            elif is_copper_layer_id(plid):
                layers.add(plid)
    return layers


def _index_pads_by_net(pcb: Any) -> dict[str, list[Any]]:
    by_net: dict[str, list[Any]] = defaultdict(list)
    comps = getattr(pcb, "components", None) or {}
    for comp in comps.values():
        for pad in getattr(comp, "pads", None) or ():
            net = _norm_net(getattr(pad, "net", ""))
            if net:
                by_net[net].append(pad)
    return by_net


def audit_artwork_return_corridor(
    pcb: Any,
    reference_planes: dict[int, BaseGeometry],
    hs_nets: Iterable[str] | set[str],
    *,
    layer_ref_map: dict[int, list[int]] | None = None,
    ground_net: str = "GND",
    min_edge_overhang_factor: float = 2.0,
    return_via_max_mil: float = 26.0,
) -> dict[str, Any]:
    """Audit high-speed trace return-plane continuity, lateral overhang, and return-via proximity.

    `reference_planes` maps copper layer IDs (e.g., `15` for L2, `18` for L5) to Shapely copper
    polygons in either mils or RS-274X nanometers (auto-converted to mils).
    """
    hs_set = {_norm_net(n) for n in hs_nets if _norm_net(n)}
    gnd_key = _norm_net(ground_net)
    planes = _normalize_planes_to_mil(pcb, reference_planes)
    ordered_cu = _ordered_copper_layers(pcb, planes)
    cu_pos = {lid: idx for idx, lid in enumerate(ordered_cu)}

    def _ref_layers_for(signal_lid: int) -> list[int]:
        if layer_ref_map is not None and signal_lid in layer_ref_map:
            return [int(r) for r in layer_ref_map[signal_lid] if int(r) in planes and int(r) != signal_lid]
        idx = cu_pos.get(signal_lid)
        if idx is None:
            return []
        refs: list[int] = []
        for nb_idx in (idx - 1, idx + 1):
            if 0 <= nb_idx < len(ordered_cu):
                nb_lid = ordered_cu[nb_idx]
                if nb_lid != signal_lid and nb_lid in planes:
                    refs.append(nb_lid)
        return refs

    tracks_by_net: dict[str, list[Any]] = defaultdict(list)
    hs_tracks: list[Any] = []
    for tr in getattr(pcb, "tracks", None) or ():
        nkey = _norm_net(getattr(tr, "net", ""))
        if nkey in hs_set and _seg_len(tr) > 1e-6:
            tracks_by_net[nkey].append(tr)
            hs_tracks.append(tr)

    findings: list[dict[str, Any]] = []
    centreline_void_count = 0
    edge_overhang_count = 0
    missing_return_via_count = 0

    for tr in hs_tracks:
        lid = int(tr.layer_id)
        width_mil = max(0.0, float(tr.width))
        line = LineString([(float(tr.x1), float(tr.y1)), (float(tr.x2), float(tr.y2))])
        assigned_refs = _ref_layers_for(lid)

        if not assigned_refs:
            centreline_void_count += 1
            mid = line.interpolate(0.5, normalized=True)
            findings.append(
                {
                    "code": "centreline_void",
                    "severity": "fail",
                    "net": tr.net,
                    "track_id": tr.track_id,
                    "layer_id": lid,
                    "ref_layers": [],
                    "x_mil": round(float(mid.x), 3),
                    "y_mil": round(float(mid.y), 3),
                    "uncovered_mil": round(float(line.length), 3),
                    "message": f"No adjacent reference plane available for {tr.net} on layer {lid}.",
                }
            )
            continue

        uncovered: BaseGeometry = line
        for rid in assigned_refs:
            plane = planes[rid]
            if uncovered.is_empty:
                break
            if sg.covers(plane, uncovered):
                uncovered = LineString()
                break
            uncovered = uncovered.difference(plane)

        if not uncovered.is_empty and uncovered.length > _EPS_MIL:
            centreline_void_count += 1
            pt = uncovered.interpolate(0.5, normalized=True) if uncovered.geom_type == "LineString" else uncovered.centroid
            findings.append(
                {
                    "code": "centreline_void",
                    "severity": "fail",
                    "net": tr.net,
                    "track_id": tr.track_id,
                    "layer_id": lid,
                    "ref_layers": assigned_refs,
                    "x_mil": round(float(pt.x), 3),
                    "y_mil": round(float(pt.y), 3),
                    "uncovered_mil": round(float(uncovered.length), 3),
                    "message": (
                        f"Trace {tr.net} ({tr.track_id}) on layer {lid} leaves copper on all "
                        f"reference layers {assigned_refs} for {uncovered.length:.2f} mil."
                    ),
                }
            )
            continue

        if width_mil <= 0.0 or min_edge_overhang_factor <= 0.0:
            continue

        required_overhang = float(min_edge_overhang_factor) * width_mil
        required_half_band = 0.5 * width_mil + required_overhang
        corridor = line.buffer(required_half_band, cap_style="flat", join_style="mitre")
        missing: BaseGeometry = corridor
        for rid in assigned_refs:
            plane = planes[rid]
            if missing.is_empty:
                break
            if sg.covers(plane, missing):
                missing = Polygon()
                break
            missing = missing.difference(plane)

        if not missing.is_empty and missing.area > _AREA_EPS_MIL2:
            edge_overhang_count += 1
            dist_center = float(line.distance(missing))
            actual_overhang = dist_center - 0.5 * width_mil
            witness = sg.shortest_line(line, missing).interpolate(1.0, normalized=True)
            findings.append(
                {
                    "code": "edge_overhang_shortfall",
                    "severity": "fail",
                    "net": tr.net,
                    "track_id": tr.track_id,
                    "layer_id": lid,
                    "ref_layers": assigned_refs,
                    "x_mil": round(float(witness.x), 3),
                    "y_mil": round(float(witness.y), 3),
                    "overhang_mil": round(actual_overhang, 3),
                    "required_overhang_mil": round(required_overhang, 3),
                    "message": (
                        f"Trace {tr.net} ({tr.track_id}) overhang {actual_overhang:.2f} mil "
                        f"< required {required_overhang:.2f} mil on reference layers {assigned_refs}."
                    ),
                }
            )

    clean_sites, conflicting_sites = _dedup_vias_by_xy(pcb)
    pads_by_net = _index_pads_by_net(pcb)
    gnd_vias: list[tuple[float, float, str]] = []
    hs_vias: list[tuple[Any, set[int]]] = []
    duplicate_ground_vias_collapsed = 0

    for group in clean_sites.values():
        nkey = _norm_net(getattr(group[0], "net", ""))
        if nkey == gnd_key:
            valid_gnd = [v for v in group if _is_valid_pth_via(v)]
            if valid_gnd:
                gnd_vias.append((float(valid_gnd[0].x), float(valid_gnd[0].y), str(valid_gnd[0].via_id)))
                duplicate_ground_vias_collapsed += len(group) - 1
        elif nkey in hs_set:
            rep = group[0]
            touching = _via_touching_layers(pcb, rep, tracks_by_net.get(nkey, ()), pads_by_net.get(nkey, ()))
            # Isolated vias (0 touching tracks/pads in minimal fixtures) are conservatively audited.
            if len(touching) == 1:
                continue
            hs_vias.append((rep, touching))

    for via, touching in hs_vias:
        vx, vy = float(via.x), float(via.y)
        nearest: float | None = None
        for gx, gy, _gvid in gnd_vias:
            d = math.hypot(vx - gx, vy - gy)
            if nearest is None or d < nearest:
                nearest = d
        if nearest is None or nearest > float(return_via_max_mil) + _EPS_MIL:
            missing_return_via_count += 1
            nearest_str = f"{nearest:.2f} mil" if nearest is not None else "none"
            findings.append(
                {
                    "code": "missing_return_via",
                    "severity": "fail",
                    "net": via.net,
                    "via_id": via.via_id,
                    "x_mil": round(vx, 3),
                    "y_mil": round(vy, 3),
                    "layers": sorted(touching),
                    "nearest_return_via_mil": round(nearest, 3) if nearest is not None else None,
                    "max_allowed_mil": float(return_via_max_mil),
                    "message": (
                        f"High-speed via {via.via_id} ({via.net}) has nearest valid {ground_net} "
                        f"PTH return via at {nearest_str} (limit <= {return_via_max_mil:.2f} mil)."
                    ),
                }
            )

    ok = (
        centreline_void_count == 0
        and edge_overhang_count == 0
        and missing_return_via_count == 0
    )
    return {
        "ok": ok,
        "checked_segments": len(hs_tracks),
        "checked_vias": len(hs_vias),
        "centreline_void_count": centreline_void_count,
        "edge_overhang_count": edge_overhang_count,
        "missing_return_via_count": missing_return_via_count,
        "duplicate_ground_vias_collapsed": duplicate_ground_vias_collapsed,
        "omitted_conflicting_sites": conflicting_sites,
        "findings": findings,
    }


def audit_branch_current_budget(
    pcb: Any,
    branches: Sequence[Mapping[str, Any]],
    *,
    copper_oz_outer: float = 1.0,
    copper_oz_inner: float = 0.5,
    default_rise_c: float = 20.0,
    ambient_c: float = 25.0,
) -> dict[str, Any]:
    """Audit routed power branches against IPC-2221 ampacity, IR drop, and via current budgets."""
    tracks_by_net: dict[str, list[Any]] = defaultdict(list)
    for tr in getattr(pcb, "tracks", None) or ():
        nkey = _norm_net(getattr(tr, "net", ""))
        if nkey and _seg_len(tr) > 1e-6:
            tracks_by_net[nkey].append(tr)

    clean_sites, _conflicting = _dedup_vias_by_xy(pcb)
    via_count_by_net: dict[str, int] = defaultdict(int)
    for group in clean_sites.values():
        if any(_is_valid_pth_via(v) for v in group):
            nkey = _norm_net(getattr(group[0], "net", ""))
            if nkey:
                via_count_by_net[nkey] += 1

    results: list[dict[str, Any]] = []
    fail_count = 0
    review_count = 0

    for br in branches:
        name = str(br["name"])
        net = str(br["net"])
        nkey = _norm_net(net)
        rms_a = float(br["rms_a"])
        peak_a = float(br["peak_a"]) if br.get("peak_a") is not None else None
        rise_c = float(default_rise_c if br.get("rise_c") is None else br["rise_c"])
        max_drop_mv = float(br["max_drop_mv"]) if br.get("max_drop_mv") is not None else None
        via_count_min = int(br["via_count_min"]) if br.get("via_count_min") is not None else None
        max_per_via_a = float(br["max_per_via_a"]) if br.get("max_per_via_a") is not None else None
        temp_c = float(ambient_c) + rise_c

        net_tracks = tracks_by_net.get(nkey, [])
        via_count = via_count_by_net.get(nkey, 0)
        per_via_a = (rms_a / via_count) if via_count > 0 else None

        fail_reasons: list[str] = []
        review_reasons: list[str] = []
        issues: list[str] = []

        if not net_tracks:
            req_w = ipc2221_width_mil(rms_a, rise_c=rise_c, copper_oz=copper_oz_outer, outer=True)
            fail_reasons.append(f"no routed tracks found for net '{net}'")
            issues.append("missing_tracks")
            min_w = 0.0
            total_len = 0.0
            total_r = 0.0
            est_drop_mv = 0.0
            peak_drop_mv = 0.0 if peak_a is not None else None
        else:
            req_w = 0.0
            min_w = float("inf")
            total_len = 0.0
            total_r = 0.0
            width_fail_msg: str | None = None
            invalid_w = False

            for tr in net_tracks:
                seg_len = _seg_len(tr)
                seg_w = float(tr.width)
                is_outer = int(tr.layer_id) in (1, 2)
                cu_oz = float(copper_oz_outer if is_outer else copper_oz_inner)
                seg_req = ipc2221_width_mil(rms_a, rise_c=rise_c, copper_oz=cu_oz, outer=is_outer)
                req_w = max(req_w, seg_req)
                total_len += seg_len
                if seg_w < min_w:
                    min_w = seg_w
                if seg_w <= 0.0:
                    invalid_w = True
                    continue
                total_r += trace_resistance_ohm(seg_len, seg_w, copper_oz=cu_oz, temp_c=temp_c)
                if seg_w + 1e-6 < seg_req and width_fail_msg is None:
                    width_fail_msg = (
                        f"min trace width {seg_w:.2f} mil < IPC-2221 required {seg_req:.2f} mil "
                        f"on layer {tr.layer_id} for {rms_a:.2f} A ({rise_c:.0f}C rise)"
                    )

            if invalid_w:
                issues.append("invalid_trace_width")
                fail_reasons.append(f"net '{net}' contains non-positive trace width")
            elif width_fail_msg is not None:
                issues.append("trace_width_shortfall")
                fail_reasons.append(width_fail_msg)

            est_drop_mv = total_r * rms_a * 1000.0
            peak_drop_mv = (total_r * peak_a * 1000.0) if peak_a is not None else None
            if max_drop_mv is not None:
                drop_checked = max(est_drop_mv, peak_drop_mv) if peak_drop_mv is not None else est_drop_mv
                if drop_checked > max_drop_mv + 1e-6:
                    issues.append("ir_drop_exceeded")
                    label = "peak" if (peak_drop_mv is not None and peak_drop_mv >= est_drop_mv) else "estimated"
                    fail_reasons.append(
                        f"{label} IR drop {drop_checked:.2f} mV > budget {max_drop_mv:.2f} mV"
                    )

        if via_count_min is not None and via_count < via_count_min:
            issues.append("via_count_shortfall")
            fail_reasons.append(f"via count {via_count} < minimum {via_count_min}")

        if per_via_a is not None:
            if max_per_via_a is not None:
                if per_via_a > max_per_via_a + 1e-6:
                    issues.append("via_current_exceeded")
                    fail_reasons.append(
                        f"per-via current {per_via_a:.2f} A/via > limit {max_per_via_a:.2f} A/via"
                    )
            elif per_via_a > _DEFAULT_PER_VIA_ADVISORY_A + 1e-6:
                issues.append("via_current_advisory")
                review_reasons.append(
                    f"per-via current {per_via_a:.2f} A/via exceeds {_DEFAULT_PER_VIA_ADVISORY_A:.1f} A/via advisory"
                )

        if fail_reasons:
            status = "fail"
            fail_count += 1
            reason = "; ".join(fail_reasons + review_reasons)
        elif review_reasons:
            status = "review"
            review_count += 1
            reason = "; ".join(review_reasons)
        else:
            status = "ok"
            reason = "ok"

        results.append(
            {
                "name": name,
                "net": net,
                "rms_a": rms_a,
                "peak_a": peak_a,
                "rise_c": rise_c,
                "required_width_mil": round(req_w, 3),
                "min_measured_width_mil": round(min_w if math.isfinite(min_w) else 0.0, 3),
                "total_length_mil": round(total_len, 3),
                "estimated_resistance_ohm": round(total_r, 6),
                "estimated_drop_mv": round(est_drop_mv, 3),
                "peak_drop_mv": round(peak_drop_mv, 3) if peak_drop_mv is not None else None,
                "via_count": via_count,
                "per_via_a": round(per_via_a, 3) if per_via_a is not None else None,
                "issues": issues,
                "status": status,
                "reason": reason,
            }
        )

    return {
        "ok": fail_count == 0,
        "fail_count": fail_count,
        "review_count": review_count,
        "branches": results,
    }


def _resolve_pad(pcb: Any, ref_hint: str | None, pin_spec: str | None) -> Any | None:
    if not pin_spec:
        return None
    spec = str(pin_spec).strip()
    comps = getattr(pcb, "components", None) or {}
    if "." in spec:
        ref, pnum = spec.split(".", 1)
    elif ref_hint:
        ref, pnum = str(ref_hint).strip(), spec
    else:
        return None
    comp = comps.get(ref)
    if comp is None:
        return None
    for pad in getattr(comp, "pads", None) or ():
        if str(pad.num) == pnum:
            return pad
    return None


def _track_touches_pad(tr: Any, pad: Any, tol_mil: float = 2.0) -> bool:
    plid = int(getattr(pad, "layer_id", 0))
    if plid != 12 and int(tr.layer_id) != plid:
        return False
    px, py = float(pad.x), float(pad.y)
    hw = max(float(getattr(pad, "width", 0.0) or 0.0) * 0.5, 0.5) + tol_mil
    hh = max(float(getattr(pad, "height", 0.0) or 0.0) * 0.5, 0.5) + tol_mil
    for ex, ey in ((float(tr.x1), float(tr.y1)), (float(tr.x2), float(tr.y2))):
        if abs(ex - px) <= hw and abs(ey - py) <= hh:
            return True
    return False


def _pad_exempt_box(pad: Any, margin_mil: float = 1.0) -> Polygon:
    px, py = float(pad.x), float(pad.y)
    hw = max(float(getattr(pad, "width", 0.0) or 0.0) * 0.5, 0.5) + margin_mil
    hh = max(float(getattr(pad, "height", 0.0) or 0.0) * 0.5, 0.5) + margin_mil
    return box(px - hw, py - hh, px + hw, py + hh)


def _track_copper_poly(tr: Any) -> BaseGeometry:
    line = LineString([(float(tr.x1), float(tr.y1)), (float(tr.x2), float(tr.y2))])
    half_w = max(0.05, float(tr.width) * 0.5)
    return line.buffer(half_w, cap_style="round", quad_segs=4)


def audit_kelvin_sense(
    pcb: Any,
    kelvin_pairs: Sequence[Mapping[str, Any]],
    *,
    max_width_mil: float = 10.0,
    max_length_delta_mil: float = 40.0,
    max_ratio_delta: float = 0.20,
    power_net_width_threshold_mil: float = 16.0,
) -> dict[str, Any]:
    """Audit 4-wire Kelvin sense and feedback traces for hijack, pad sourcing, symmetry, and vias."""
    tracks_by_net: dict[str, list[Any]] = defaultdict(list)
    wide_polys_by_layer: dict[int, list[tuple[str, BaseGeometry]]] = defaultdict(list)
    for tr in getattr(pcb, "tracks", None) or ():
        if _seg_len(tr) <= 1e-6:
            continue
        nkey = _norm_net(getattr(tr, "net", ""))
        if nkey:
            tracks_by_net[nkey].append(tr)
        if float(tr.width) >= float(power_net_width_threshold_mil) - 1e-6:
            wide_polys_by_layer[int(tr.layer_id)].append((nkey, _track_copper_poly(tr)))

    clean_sites, _conflicting = _dedup_vias_by_xy(pcb)
    via_count_by_net: dict[str, int] = defaultdict(int)
    for group in clean_sites.values():
        if any(_is_valid_pth_via(v) for v in group):
            nkey = _norm_net(getattr(group[0], "net", ""))
            if nkey:
                via_count_by_net[nkey] += 1

    pair_results: list[dict[str, Any]] = []
    fail_count = 0
    review_count = 0

    for item in kelvin_pairs:
        name = str(item["name"])
        pos_net = str(item["pos_net"])
        neg_net = str(item.get("neg_net") or "")
        shunt_ref = item.get("shunt_ref")
        pos_pin = item.get("pos_pin")
        neg_pin = item.get("neg_pin")

        legs: list[tuple[str, str, str | None]] = [("pos", pos_net, pos_pin)]
        if neg_net.strip():
            legs.append(("neg", neg_net, neg_pin))

        pair_net_keys = {_norm_net(n) for _, n, _ in legs}
        fail_reasons: list[str] = []
        review_reasons: list[str] = []
        issues: list[str] = []

        leg_lengths: dict[str, float] = {"pos": 0.0, "neg": 0.0}
        leg_max_widths: dict[str, float] = {"pos": 0.0, "neg": 0.0}
        leg_vias: dict[str, int] = {"pos": 0, "neg": 0}

        for leg_name, net_name, pin_spec in legs:
            nkey = _norm_net(net_name)
            net_tracks = tracks_by_net.get(nkey, [])
            leg_vias[leg_name] = via_count_by_net.get(nkey, 0)

            if not net_tracks:
                issues.append("missing_tracks")
                fail_reasons.append(f"no routed tracks found for {leg_name} net '{net_name}'")
                continue

            leg_lengths[leg_name] = sum(_seg_len(tr) for tr in net_tracks)
            leg_max_widths[leg_name] = max(float(tr.width) for tr in net_tracks)

            if leg_max_widths[leg_name] > float(max_width_mil) + 1e-6:
                if "wide_trunk_hijack" not in issues:
                    issues.append("wide_trunk_hijack")
                fail_reasons.append(
                    f"{leg_name} net '{net_name}' max width {leg_max_widths[leg_name]:.2f} mil "
                    f"> max_width_mil {max_width_mil:.2f}"
                )

            pad = _resolve_pad(pcb, shunt_ref, pin_spec) if pin_spec else None
            exempt = _pad_exempt_box(pad) if pad is not None else None
            if pin_spec:
                if pad is None:
                    if "missing_pad_connection" not in issues:
                        issues.append("missing_pad_connection")
                    fail_reasons.append(f"{leg_name} sense pad '{pin_spec}' not found on PCB")
                elif not any(_track_touches_pad(tr, pad) for tr in net_tracks):
                    if "missing_pad_connection" not in issues:
                        issues.append("missing_pad_connection")
                    fail_reasons.append(
                        f"{leg_name} net '{net_name}' has no trace originating at sense pad '{pin_spec}'"
                    )

            hijacked_power_net: str | None = None
            for tr in net_tracks:
                lid = int(tr.layer_id)
                candidates = wide_polys_by_layer.get(lid)
                if not candidates:
                    continue
                s_poly = _track_copper_poly(tr)
                sb = s_poly.bounds
                for w_net, w_poly in candidates:
                    if w_net in pair_net_keys:
                        continue
                    wb = w_poly.bounds
                    if sb[2] < wb[0] or wb[2] < sb[0] or sb[3] < wb[1] or wb[3] < sb[1]:
                        continue
                    overlap = s_poly.intersection(w_poly)
                    if overlap.is_empty:
                        continue
                    if exempt is not None:
                        overlap = overlap.difference(exempt)
                    if not overlap.is_empty and overlap.area > _AREA_EPS_MIL2:
                        hijacked_power_net = w_net
                        break
                if hijacked_power_net is not None:
                    break

            if hijacked_power_net is not None:
                if "wide_trunk_hijack" not in issues:
                    issues.append("wide_trunk_hijack")
                fail_reasons.append(
                    f"{leg_name} net '{net_name}' touches wide power trace '{hijacked_power_net}' "
                    f"(>= {power_net_width_threshold_mil:.1f} mil)"
                )

            if leg_vias[leg_name] > _DEFAULT_KELVIN_MAX_VIAS:
                if "excessive_vias" not in issues:
                    issues.append("excessive_vias")
                review_reasons.append(
                    f"{leg_name} net '{net_name}' uses {leg_vias[leg_name]} transition vias "
                    f"(> {_DEFAULT_KELVIN_MAX_VIAS})"
                )

        if neg_net.strip() and leg_lengths["pos"] > 0.0 and leg_lengths["neg"] > 0.0:
            delta_mil = abs(leg_lengths["pos"] - leg_lengths["neg"])
            ratio_delta = delta_mil / max(leg_lengths["pos"], leg_lengths["neg"])
            if delta_mil > float(max_length_delta_mil) + 1e-6 or ratio_delta > float(max_ratio_delta) + 1e-6:
                issues.append("length_asymmetry")
                review_reasons.append(
                    f"length mismatch {delta_mil:.2f} mil ({ratio_delta * 100.0:.1f}%) exceeds "
                    f"limits ({max_length_delta_mil:.1f} mil / {max_ratio_delta * 100.0:.0f}%)"
                )
        else:
            delta_mil = 0.0
            ratio_delta = 0.0

        if fail_reasons:
            status = "fail"
            fail_count += 1
            reason = "; ".join(fail_reasons + review_reasons)
        elif review_reasons:
            status = "review"
            review_count += 1
            reason = "; ".join(review_reasons)
        else:
            status = "ok"
            reason = "ok"

        pair_results.append(
            {
                "name": name,
                "pos_net": pos_net,
                "neg_net": neg_net,
                "shunt_ref": shunt_ref,
                "pos_pin": pos_pin,
                "neg_pin": neg_pin,
                "pos_length_mil": round(leg_lengths["pos"], 3),
                "neg_length_mil": round(leg_lengths["neg"], 3),
                "length_delta_mil": round(delta_mil, 3),
                "length_ratio_delta": round(ratio_delta, 4),
                "pos_max_width_mil": round(leg_max_widths["pos"], 3),
                "neg_max_width_mil": round(leg_max_widths["neg"], 3),
                "pos_via_count": leg_vias["pos"],
                "neg_via_count": leg_vias["neg"],
                "issues": issues,
                "status": status,
                "reason": reason,
            }
        )

    return {
        "ok": fail_count == 0,
        "fail_count": fail_count,
        "review_count": review_count,
        "pairs": pair_results,
    }


__all__ = [
    "MM_PER_MIL",
    "NM_PER_MIL",
    "audit_artwork_return_corridor",
    "audit_branch_current_budget",
    "audit_kelvin_sense",
    "ipc2221_width_mil",
    "mil_to_mm",
    "mm_to_mil",
    "trace_resistance_ohm",
]
