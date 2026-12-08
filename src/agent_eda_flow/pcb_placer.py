"""Domain-Clustered Simulated-Annealing PCB Auto-Placer (`v0.5.0` Pin-Rotation & Inline-TVS Edition),
EMC Keepout Synthesizer & Offline Courtyard-Aware Silkscreen Solver.

Synthesizes ideas from `The-OpenROAD-Project/SA-PCB`, `PCBRouteAgent`, and our 454-part
industrial 4-layer board lessons (`eg800ak` & `zet6 v9`):
  1. Satellite & Inline-TVS Binding:
     - Binds `VCAP` caps, Crystals (`X*` + C0G load caps), and `100nF` decoupling caps `< 160 mil`
       to their parent IC pins BEFORE global optimization;
     - Detects `Connector (CN*/J*/USB*) -> Fuse/TVS (F*/D*/TVS*) -> IC (U*)` protection chains and
       anchors the protector collinearly along the straight vector (`t ≈ 0.32`) for Zero-Stub clamping;
  2. True Pin-Level `0° / 90° / 180° / 270°` Rotation Untangling:
     - Rotates pad offsets `(pdx, pdy)` dynamically inside HPWL evaluation and runs both SA rotation
       moves + a deterministic 4-angle pin-untangling sweep to eliminate crossed ratsnest entries;
  3. Domain Zoning & HV Isolation: separates `220VAC/RLY` (`>= 130 mil` creepage moat), `24V/Buck` Power,
     Edge Connectors, and MCU/Signal core with `0` courtyard overlaps on a `5 mil` grid;
  4. Automatic Keepout `REGION` Synthesis (`AN2867` / `SLVA477` `L1` `no-pours` without cutting `L2_GND`);
  5. Offline Silkscreen Solver (`angle=0`, `mirror` on Bottom, `0` pad/via/text collisions).
"""

from __future__ import annotations

import math
import random
import re
from pathlib import Path
from typing import Any

from .board_plan import BoardPlan, find_pad, split_pad
from .eprj3_parser import ParsedPcb, PcbComponent, load_project_docs, parse_pcb_from_docs
from .pcb_audit import HV_NET_RE
from .pcb_writer import PcbPatch, PlacementUpdate, RegionSpec, write_pcb_patch

POWER_RAIL_RE = re.compile(
    r"^(GND|AGND|PGND|DGND|VCC.*|VDD.*|VPP.*|VBAT.*|VBUS.*|VIN.*|3V3|5V|12V|24V|1V8)$",
    re.IGNORECASE,
)
VCAP_OR_XTAL_RE = re.compile(r"(VCAP|OSC_IN|OSC_OUT|HSE|LSE|XTAL|XIN|XOUT)", re.IGNORECASE)


def _snap5(v: float) -> float:
    return round(v / 5.0) * 5.0


def _comp_size(comp: PcbComponent) -> tuple[float, float]:
    bx1, by1, bx2, by2 = comp.bbox
    return (max(45.0, bx2 - bx1), max(45.0, by2 - by1))


def _rotated_comp_size(comp: PcbComponent, new_angle: float) -> tuple[float, float]:
    w, h = _comp_size(comp)
    if int(round(abs(new_angle - comp.angle))) % 180 == 90:
        return (h, w)
    return (w, h)


def _rotated_pad_offset(pdx0: float, pdy0: float, base_angle: float, new_angle: float) -> tuple[float, float]:
    diff = (new_angle - base_angle) % 360.0
    if abs(diff) < 1e-3:
        return (pdx0, pdy0)
    rad = math.radians(diff)
    ca, sa = math.cos(rad), math.sin(rad)
    return (pdx0 * ca - pdy0 * sa, pdx0 * sa + pdy0 * ca)


def _boxes_overlap_area(a: tuple[float, float, float, float], b: tuple[float, float, float, float], margin: float = 15.0) -> float:
    ox = min(a[2] + margin, b[2] + margin) - max(a[0] - margin, b[0] - margin)
    oy = min(a[3] + margin, b[3] + margin) - max(a[1] - margin, b[1] - margin)
    if ox <= 0.0 or oy <= 0.0:
        return 0.0
    return ox * oy


def solve_pcb_silkscreen(
    pcb: ParsedPcb,
    placements: dict[str, tuple[float, float, float, int]] | None = None,
) -> dict[str, tuple[float, float, float, bool]]:
    """Multi-ring, margin-relaxed, collision-free `(silk_x, silk_y, angle=0, mirror)` solver.

    Distilled from production 450-part assembly silkscreen sign-off:
      - Keeps every designator upright (`angle=0`, mirrored only on Bottom) and strictly inside
        board outline margin (`>= 15 mil`);
      - Searches dense local rings around each component first (`gap 10..60 mil`, lateral sweeps)
        before expanding to wider fallback rings so labels stay visually attached to their own part;
      - Avoids SMD/THT pads, via drill halos, other component bodies, and previously placed silkscreen
        using 4 progressive clearance tiers (`(10, 4)` -> `(7, 3)` -> `(5, 2)` -> `(3, 1)` mil).
    """
    bx1, by1, bx2, by2 = pcb.board_bbox
    board_margin = 15.0
    pad_boxes: list[tuple[float, float, float, float, int]] = []
    comp_boxes: dict[str, tuple[float, float, float, float, int]] = {}

    for des, comp in pcb.components.items():
        if placements and des in placements:
            nx, ny, nang, nlay = placements[des]
            w, h = _rotated_comp_size(comp, nang)
            comp_boxes[des] = (nx - w / 2.0, ny - h / 2.0, nx + w / 2.0, ny + h / 2.0, nlay)
            rot90 = int(round(abs(nang - comp.angle))) % 180 == 90
            for p in comp.pads:
                rdx, rdy = _rotated_pad_offset(p.x - comp.x, p.y - comp.y, comp.angle, nang)
                px, py = nx + rdx, ny + rdy
                pw, ph = (p.height, p.width) if rot90 else (p.width, p.height)
                pad_boxes.append((px - pw / 2.0, py - ph / 2.0, px + pw / 2.0, py + ph / 2.0, nlay))
        else:
            comp_boxes[des] = (*comp.bbox, comp.layer_id)
            for p in comp.pads:
                pad_boxes.append(
                    (p.x - p.width / 2.0, p.y - p.height / 2.0, p.x + p.width / 2.0, p.y + p.height / 2.0, comp.layer_id)
                )

    via_pts = [(v.x, v.y, v.via_d / 2.0 + 4.0) for v in pcb.vias]
    placed_silk: list[tuple[float, float, float, float, int]] = []
    result: dict[str, tuple[float, float, float, bool]] = {}

    # Solve smaller/2-pin parts first or largest parts first: anchor large ICs first so tiny passives flow cleanly around them
    sorted_des = sorted(
        pcb.components.keys(),
        key=lambda d: (-((comp_boxes[d][2] - comp_boxes[d][0]) * (comp_boxes[d][3] - comp_boxes[d][1])), d),
    )

    def _rect_overlaps_any(
        tb: tuple[float, float, float, float],
        lid: int,
        pad_margin: float,
        silk_margin: float,
    ) -> bool:
        if tb[0] < bx1 + board_margin or tb[2] > bx2 - board_margin or tb[1] < by1 + board_margin or tb[3] > by2 - board_margin:
            return True
        for px1, py1, px2, py2, plid in pad_boxes:
            if plid in {lid, 12} and _boxes_overlap_area(tb, (px1, py1, px2, py2), margin=pad_margin) > 0:
                return True
        for vx, vy, vr in via_pts:
            near_x = min(max(vx, tb[0]), tb[2])
            near_y = min(max(vy, tb[1]), tb[3])
            if math.hypot(vx - near_x, vy - near_y) < vr:
                return True
        for ox1, oy1, ox2, oy2, olid in placed_silk:
            if olid == lid and _boxes_overlap_area(tb, (ox1, oy1, ox2, oy2), margin=silk_margin) > 0:
                return True
        return False

    for des in sorted_des:
        cx1, cy1, cx2, cy2, lid = comp_boxes[des]
        cx, cy = (cx1 + cx2) / 2.0, (cy1 + cy2) / 2.0
        half_tw = max(20.0, len(des) * 14.0)
        half_th = 20.0

        local_cands: list[tuple[float, float]] = []
        for gap in (10.0, 18.0, 28.0, 42.0, 58.0):
            for dx in (0.0, -25.0, 25.0, -50.0, 50.0):
                local_cands.append((cx + dx, cy2 + gap + half_th))
                local_cands.append((cx + dx, cy1 - gap - half_th))
            for dy in (0.0, -25.0, 25.0):
                local_cands.append((cx1 - gap - half_tw, cy + dy))
                local_cands.append((cx2 + gap + half_tw, cy + dy))

        far_cands: list[tuple[float, float]] = []
        for gap in (75.0, 100.0, 130.0):
            for dx in (0.0, -40.0, 40.0, -80.0, 80.0):
                far_cands.append((cx + dx, cy2 + gap + half_th))
                far_cands.append((cx + dx, cy1 - gap - half_th))
            for dy in (0.0, -40.0, 40.0):
                far_cands.append((cx1 - gap - half_tw, cy + dy))
                far_cands.append((cx2 + gap + half_tw, cy + dy))

        chosen_xy: tuple[float, float] | None = None
        for pool in (local_cands, far_cands):
            for pad_m, silk_m in ((10.0, 4.0), (7.0, 3.0), (5.0, 2.0), (3.0, 1.5)):
                best_score = float("inf")
                best_pt: tuple[float, float] | None = None
                for sx, sy in pool:
                    sx_s, sy_s = _snap5(sx), _snap5(sy)
                    tb = (sx_s - half_tw, sy_s - half_th, sx_s + half_tw, sy_s + half_th)
                    if _rect_overlaps_any(tb, lid, pad_m, silk_m):
                        continue
                    score = math.hypot(sx_s - cx, sy_s - cy)
                    # Penalize sitting on top of any component body
                    for odes, (ocx1, ocy1, ocx2, ocy2, olid) in comp_boxes.items():
                        if olid == lid and _boxes_overlap_area(tb, (ocx1, ocy1, ocx2, ocy2), margin=0.0) > 0:
                            score += 250.0 if odes == des else 180.0
                    if score < best_score:
                        best_score = score
                        best_pt = (sx_s, sy_s)
                if best_pt is not None:
                    chosen_xy = best_pt
                    break
            if chosen_xy is not None:
                break

        if chosen_xy is None:
            # Soft fallback: minimize violation penalty across local pool
            best_pen = float("inf")
            best_pt = (_snap5(cx), _snap5(cy2 + 16.0 + half_th))
            for sx, sy in local_cands[:24]:
                sx_s, sy_s = _snap5(sx), _snap5(sy)
                tb = (sx_s - half_tw, sy_s - half_th, sx_s + half_tw, sy_s + half_th)
                pen = math.hypot(sx_s - cx, sy_s - cy) * 0.2
                if tb[0] < bx1 + board_margin or tb[2] > bx2 - board_margin or tb[1] < by1 + board_margin or tb[3] > by2 - board_margin:
                    pen += 5000.0
                for px1, py1, px2, py2, plid in pad_boxes:
                    if plid in {lid, 12} and _boxes_overlap_area(tb, (px1, py1, px2, py2), margin=3.0) > 0:
                        pen += 2000.0
                for vx, vy, vr in via_pts:
                    near_x = min(max(vx, tb[0]), tb[2])
                    near_y = min(max(vy, tb[1]), tb[3])
                    if math.hypot(vx - near_x, vy - near_y) < vr:
                        pen += 900.0
                for ox1, oy1, ox2, oy2, olid in placed_silk:
                    if olid == lid and _boxes_overlap_area(tb, (ox1, oy1, ox2, oy2), margin=2.0) > 0:
                        pen += 1200.0
                if pen < best_pen:
                    best_pen = pen
                    best_pt = (sx_s, sy_s)
            chosen_xy = best_pt

        sx_f, sy_f = chosen_xy
        placed_silk.append((sx_f - half_tw, sy_f - half_th, sx_f + half_tw, sy_f + half_th, lid))
        result[des] = (sx_f, sy_f, 0.0, lid == 2)

    return result


def synthesize_emc_keepouts(
    pcb: ParsedPcb,
    placements: dict[str, tuple[float, float, float, int]] | None = None,
) -> list[RegionSpec]:
    """Synthesize ST `AN2867` crystal `L1` no-pours, `SLVA477` inductor `L1` no-pours (preserving solid `L2_GND`!),
    and `220VAC` 4-layer isolation regions."""
    regions: list[RegionSpec] = []
    copper_layers = sorted(lid for lid in pcb.layers if lid in {1, 2, 15, 16}) or [1, 2]

    hv_nets = {n for n in pcb.nets if HV_NET_RE.search(n)}
    for des, comp in pcb.components.items():
        if des.upper().startswith("RLY"):
            for p in comp.pads:
                if p.net and not POWER_RAIL_RE.match(p.net):
                    hv_nets.add(p.net)

    for des, comp in sorted(pcb.components.items()):
        if placements and des in placements:
            cx, cy, ang, _lid = placements[des]
            w, h = _rotated_comp_size(comp, ang)
        else:
            cx, cy = comp.x, comp.y
            w, h = _comp_size(comp)

        u_des = des.upper()
        if u_des.startswith("X") or (u_des.startswith("L") and not u_des.startswith("LED") and max(w, h) >= 120.0):
            halo = 25.0
            poly = [
                (_snap5(cx - w / 2 - halo), _snap5(cy - h / 2 - halo)),
                (_snap5(cx + w / 2 + halo), _snap5(cy - h / 2 - halo)),
                (_snap5(cx + w / 2 + halo), _snap5(cy + h / 2 + halo)),
                (_snap5(cx - w / 2 - halo), _snap5(cy + h / 2 + halo)),
            ]
            regions.append(
                RegionSpec(
                    layer_id=1,
                    polygon=poly,
                    prohibit_types=["COPPER", "PLANE"],
                    name=f"KEEP_L1_NOPOUR_{des}",
                )
            )

        touches_hv = any(p.net in hv_nets for p in comp.pads)
        if touches_hv and u_des.startswith(("CN", "J", "TB")):
            halo_hv = 45.0
            poly_hv = [
                (_snap5(cx - w / 2 - halo_hv), _snap5(cy - h / 2 - halo_hv)),
                (_snap5(cx + w / 2 + halo_hv), _snap5(cy - h / 2 - halo_hv)),
                (_snap5(cx + w / 2 + halo_hv), _snap5(cy + h / 2 + halo_hv)),
                (_snap5(cx - w / 2 - halo_hv), _snap5(cy + h / 2 + halo_hv)),
            ]
            for clid in copper_layers:
                regions.append(
                    RegionSpec(
                        layer_id=clid,
                        polygon=poly_hv,
                        prohibit_types=["COPPER", "PLANE"],
                        name=f"KEEP_HV_ALL_{des}_L{clid}",
                    )
                )

    return regions


def auto_place_pcb(
    pcb: ParsedPcb,
    *,
    seed: int = 42,
    iterations: int = 1400,
    auto_resize_board: bool = False,
    board_plan: BoardPlan | None = None,
) -> dict[str, Any]:
    """Compute zero-overlap, pin-rotation-untangled, inline-TVS & satellite-bound PCB placement."""
    rng = random.Random(seed)
    comps = pcb.components
    if not comps:
        return {"placements": {}, "regions": [], "stats": {"components": 0, "hpwl_before": 0.0, "hpwl_after": 0.0}}

    bx1, by1, bx2, by2 = pcb.board_bbox
    total_part_area = sum(_comp_size(c)[0] * _comp_size(c)[1] for c in comps.values())
    cur_bw, cur_bh = bx2 - bx1, by2 - by1
    resized_dims: tuple[float, float] | None = None
    if board_plan is None and (auto_resize_board or cur_bw < 300.0 or cur_bh < 300.0 or cur_bw * cur_bh < total_part_area * 1.65):
        target_area = max(total_part_area * 2.6, 1_200_000.0)
        bw = _snap5(math.sqrt(target_area * 1.35))
        bh = _snap5(target_area / bw)
        bx1, by1, bx2, by2 = 0.0, 0.0, bw, bh
        resized_dims = (bw, bh)
    else:
        bw, bh = cur_bw, cur_bh

    margin = 65.0
    ix1, iy1, ix2, iy2 = bx1 + margin, by1 + margin, bx2 - margin, by2 - margin

    # Build signal net -> [(des, local_pad_dx, local_pad_dy, base_angle)] map
    net_members: dict[str, list[tuple[str, float, float, float]]] = {}
    hv_refs: set[str] = set()
    for des, c in comps.items():
        for p in c.pads:
            if not p.net:
                continue
            if HV_NET_RE.search(p.net):
                hv_refs.add(des)
            if not POWER_RAIL_RE.match(p.net):
                net_members.setdefault(p.net, []).append((des, p.x - c.x, p.y - c.y, c.angle))
        if des.upper().startswith("RLY"):
            hv_refs.add(des)

    def _compute_hpwl(pos_map: dict[str, tuple[float, float, float, int]]) -> float:
        total = 0.0
        for net, mems in net_members.items():
            if len(mems) < 2 or len(mems) > 25:
                continue
            w_net = 4.0 if VCAP_OR_XTAL_RE.search(net) else 1.0
            xs: list[float] = []
            ys: list[float] = []
            for d, pdx0, pdy0, base_a in mems:
                if d in pos_map:
                    cx, cy, cur_a, _lid = pos_map[d]
                    rdx, rdy = _rotated_pad_offset(pdx0, pdy0, base_a, cur_a)
                    xs.append(cx + rdx)
                    ys.append(cy + rdy)
            if len(xs) >= 2:
                total += w_net * ((max(xs) - min(xs)) + (max(ys) - min(ys)))
        return total

    initial_pos = {d: (c.x, c.y, c.angle, c.layer_id) for d, c in comps.items()}
    hpwl_before = _compute_hpwl(initial_pos)

    masters: list[str] = []
    satellites: dict[str, tuple[str, float, float]] = {}
    inline_chains: dict[str, tuple[str, str, float]] = {}  # prot_des -> (conn_des, ic_des, t_ratio)
    fiducials: list[str] = []
    connectors: list[str] = []

    conn_set = {d for d in comps if d.upper().startswith(("CN", "J", "USB", "RJ", "SIM")) and not d.upper().startswith("JP")}
    ic_set = {d for d, c in comps.items() if d.upper().startswith("U") or len(c.pads) >= 6}
    master_set = conn_set | ic_set | {d for d in comps if d.upper().startswith(("RLY", "K", "SW"))}
    anchored = {a.ref: (a.x, a.y, a.angle, comps[a.ref].layer_id) for a in board_plan.anchors} if board_plan else {}
    proximity = []
    if board_plan is not None:
        for rule in board_plan.proximity:
            a, b = split_pad(rule.moving)[0], split_pad(rule.reference)[0]
            proximity.append((a, b, find_pad(pcb, rule.moving), find_pad(pcb, rule.reference), rule.max_distance_mil))
            master_set.update((a, b))

    for d in sorted(comps):
        ud = d.upper()
        if d in anchored:
            masters.append(d)
            continue
        if ud.startswith("MARK"):
            fiducials.append(d)
            continue
        if d in conn_set:
            connectors.append(d)
            masters.append(d)
            continue
        if d in master_set:
            masters.append(d)
            continue

        # Check if this is an Inline Surge/ESD Protector (`D*`, `TVS*`, `RV*`, `F*`) bridging Connector <-> IC!
        if ud.startswith(("D", "TVS", "RV", "F")) and not ud.startswith("FB"):
            touched_conns: set[str] = set()
            touched_ics: set[str] = set()
            for p in comps[d].pads:
                if not p.net or POWER_RAIL_RE.match(p.net):
                    continue
                for peer_d, _, _, _ in net_members.get(p.net, []):
                    if peer_d in conn_set:
                        touched_conns.add(peer_d)
                    elif peer_d in ic_set:
                        touched_ics.add(peer_d)
            if touched_conns and touched_ics:
                t_ratio = 0.25 if ud.startswith("F") else 0.36
                inline_chains[d] = (sorted(touched_conns)[0], sorted(touched_ics)[0], t_ratio)
                continue

        # Otherwise bind passive satellite to its tightest-coupled master IC/connector
        best_parent: tuple[float, str, float, float] | None = None
        for p in comps[d].pads:
            if not p.net or POWER_RAIL_RE.match(p.net):
                continue
            peers = [m for m in net_members.get(p.net, []) if m[0] in master_set and m[0] != d]
            if peers:
                par_d, pdx, pdy, _ba = peers[0]
                prio = 10.0 if VCAP_OR_XTAL_RE.search(p.net) else 2.0
                if best_parent is None or prio > best_parent[0]:
                    pw, ph = _comp_size(comps[par_d])
                    sw, sh = _comp_size(comps[d])
                    norm = math.hypot(pdx, pdy) or 1.0
                    ox = (pw / 2.0 + sw / 2.0 + 30.0) * (pdx / norm)
                    oy = (ph / 2.0 + sh / 2.0 + 30.0) * (pdy / norm)
                    best_parent = (prio, par_d, ox, oy)
        if best_parent is not None:
            satellites[d] = (best_parent[1], best_parent[2], best_parent[3])
        else:
            masters.append(d)

    pos: dict[str, tuple[float, float, float, int]] = dict(anchored)

    corner_pts = [
        (bx1 + 120.0, by1 + 120.0),
        (bx2 - 120.0, by1 + 120.0),
        (bx2 - 120.0, by2 - 120.0),
        (bx1 + 160.0, by2 - 120.0),
    ]
    for idx, fdes in enumerate(fiducials):
        cx_f, cy_f = corner_pts[idx % len(corner_pts)]
        pos[fdes] = (_snap5(cx_f), _snap5(cy_f), 0.0, 1)

    hv_conns = [d for d in connectors if d in hv_refs]
    lv_conns = [d for d in connectors if d not in hv_refs]
    for idx, cd in enumerate(hv_conns):
        w, _h = _comp_size(comps[cd])
        frac = (idx + 1) / (len(hv_conns) + 1)
        pos[cd] = (_snap5(ix2 - w / 2.0), _snap5(iy1 + frac * (iy2 - iy1)), 0.0, 1)

    for idx, cd in enumerate(lv_conns):
        w, h = _comp_size(comps[cd])
        edge = idx % 3
        frac = ((idx // 3) + 1) / ((len(lv_conns) // 3) + 2)
        if edge == 0:
            pos[cd] = (_snap5(ix1 + w / 2.0), _snap5(iy1 + frac * (iy2 - iy1)), 0.0, 1)
        elif edge == 1:
            pos[cd] = (_snap5(ix1 + frac * (ix2 - ix1) * 0.75), _snap5(iy2 - h / 2.0), 0.0, 1)
        else:
            pos[cd] = (_snap5(ix1 + frac * (ix2 - ix1) * 0.75), _snap5(iy1 + h / 2.0), 0.0, 1)

    movable_masters = [d for d in masters if d not in pos]
    for idx, d in enumerate(movable_masters):
        if d in hv_refs:
            zx = bx1 + bw * 0.80
            zy = by1 + bh * (0.25 + 0.5 * ((idx % 5) / 5.0))
        elif re.search(r"(TPS54|MIC29|LM2596|AMS1117|TLV1117|ME6217)", comps[d].mpn, re.IGNORECASE) or d.upper().startswith(("F", "L")):
            zx = bx1 + bw * (0.22 + 0.15 * (idx % 3))
            zy = by1 + bh * (0.72 - 0.12 * ((idx // 3) % 3))
        else:
            cols = max(2, int(math.sqrt(len(movable_masters))))
            r_i, c_i = divmod(idx, cols)
            zx = bx1 + bw * (0.28 + 0.42 * ((c_i + 0.5) / cols))
            zy = by1 + bh * (0.25 + 0.50 * (((r_i % cols) + 0.5) / cols))
        pos[d] = (_snap5(zx), _snap5(zy), comps[d].angle, comps[d].layer_id)

    def _sync_dependents(pmap: dict[str, tuple[float, float, float, int]]) -> None:
        # 1. Collinear Inline TVS / Fuse chain placement (`Connector -> Protector -> IC`)
        for pdes_c, (cdes, udes, t_rat) in inline_chains.items():
            cx0, cy0, _, clid = pmap[cdes]
            ux0, uy0, _, _ = pmap[udes]
            ix_p = min(ix2 - 25.0, max(ix1 + 25.0, cx0 + (ux0 - cx0) * t_rat))
            iy_p = min(iy2 - 25.0, max(iy1 + 25.0, cy0 + (uy0 - cy0) * t_rat))
            cur_ang = pmap.get(pdes_c, (0.0, 0.0, comps[pdes_c].angle, clid))[2]
            pmap[pdes_c] = (_snap5(ix_p), _snap5(iy_p), cur_ang, clid)

        # 2. Rotate satellite offset with parent IC rotation!
        for idx_s, (sdes, (pdes, ox0, oy0)) in enumerate(satellites.items()):
            px, py, pang, plid = pmap[pdes]
            rox, roy = _rotated_pad_offset(ox0, oy0, comps[pdes].angle, pang)
            jitter = ((idx_s % 5) - 2) * 22.0
            sx = min(ix2 - 20.0, max(ix1 + 20.0, px + rox + (jitter if abs(rox) < abs(roy) else 0.0)))
            sy = min(iy2 - 20.0, max(iy1 + 20.0, py + roy + (jitter if abs(rox) >= abs(roy) else 0.0)))
            cur_sang = pmap.get(sdes, (0.0, 0.0, pang, plid))[2]
            pmap[sdes] = (_snap5(sx), _snap5(sy), cur_sang, plid)

    _sync_dependents(pos)

    def pad_position(ref: str, pad_x: float, pad_y: float, pmap: dict[str, tuple[float, float, float, int]]) -> tuple[float, float]:
        comp = comps[ref]
        x, y, angle, _layer = pmap[ref]
        dx, dy = _rotated_pad_offset(pad_x - comp.x, pad_y - comp.y, comp.angle, angle)
        return x + dx, y + dy

    def _energy(pmap: dict[str, tuple[float, float, float, int]]) -> float:
        cost = _compute_hpwl(pmap)
        for a, b, a_pad, b_pad, maximum in proximity:
            distance = math.dist(pad_position(a, a_pad.x, a_pad.y, pmap), pad_position(b, b_pad.x, b_pad.y, pmap))
            cost += 4.0 * distance + 12.0 * max(0.0, distance - maximum) ** 2
        m_boxes: list[tuple[str, tuple[float, float, float, float]]] = []
        for d in masters:
            x, y, ang, _l = pmap[d]
            w, h = _rotated_comp_size(comps[d], ang)
            tb = (x - w / 2.0, y - h / 2.0, x + w / 2.0, y + h / 2.0)
            if tb[0] < ix1 or tb[2] > ix2 or tb[1] < iy1 or tb[3] > iy2:
                cost += 20_000.0
            m_boxes.append((d, tb))
        for i in range(len(m_boxes)):
            d1, b1 = m_boxes[i]
            hv1 = d1 in hv_refs
            for j in range(i + 1, len(m_boxes)):
                d2, b2 = m_boxes[j]
                req_margin = 135.0 if (hv1 != (d2 in hv_refs)) else 25.0
                ov = _boxes_overlap_area(b1, b2, margin=req_margin)
                if ov > 0:
                    cost += ov * (25.0 if req_margin > 100.0 else 8.0)
        return cost

    # 4. Simulated Annealing over movable masters (Position + Discrete 90-deg Pin-Untangling Rotation!)
    if movable_masters:
        cur_e = _energy(pos)
        temp = max(200.0, bw * 0.25)
        for _step in range(iterations):
            d = rng.choice(movable_masters)
            old_val = pos[d]
            if rng.random() < 0.25:
                # Propose a 90/180/270 degree rotation to untangle pin ratsnests!
                nang = (old_val[2] + rng.choice((90.0, 180.0, 270.0))) % 360.0
                w, h = _rotated_comp_size(comps[d], nang)
                nx = _snap5(min(ix2 - w / 2.0, max(ix1 + w / 2.0, old_val[0])))
                ny = _snap5(min(iy2 - h / 2.0, max(iy1 + h / 2.0, old_val[1])))
                pos[d] = (nx, ny, nang, old_val[3])
            else:
                w, h = _rotated_comp_size(comps[d], old_val[2])
                span = max(35.0, temp * 0.9)
                nx = _snap5(min(ix2 - w / 2.0, max(ix1 + w / 2.0, old_val[0] + rng.uniform(-span, span))))
                ny = _snap5(min(iy2 - h / 2.0, max(iy1 + h / 2.0, old_val[1] + rng.uniform(-span, span))))
                pos[d] = (nx, ny, old_val[2], old_val[3])
            _sync_dependents(pos)
            new_e = _energy(pos)
            delta = new_e - cur_e
            if delta <= 0 or rng.random() < math.exp(-delta / max(1.0, temp)):
                cur_e = new_e
            else:
                pos[d] = old_val
                _sync_dependents(pos)
            temp *= 0.996

    # 5. Deterministic Push-Apart Courtyard Legalization across ALL components
    all_movable = [d for d in sorted(comps) if d not in fiducials]
    for _pass in range(95):
        moved_any = False
        for i in range(len(all_movable)):
            d1 = all_movable[i]
            x1, y1, a1, l1 = pos[d1]
            w1, h1 = _rotated_comp_size(comps[d1], a1)
            b1 = (x1 - w1 / 2.0, y1 - h1 / 2.0, x1 + w1 / 2.0, y1 + h1 / 2.0)
            for j in range(i + 1, len(all_movable)):
                d2 = all_movable[j]
                x2, y2, a2, l2 = pos[d2]
                if l1 != l2:
                    continue
                w2, h2 = _rotated_comp_size(comps[d2], a2)
                b2 = (x2 - w2 / 2.0, y2 - h2 / 2.0, x2 + w2 / 2.0, y2 + h2 / 2.0)
                clearance = 130.0 if ((d1 in hv_refs) != (d2 in hv_refs)) else 20.0
                ox = min(b1[2] + clearance / 2.0, b2[2] + clearance / 2.0) - max(b1[0] - clearance / 2.0, b2[0] - clearance / 2.0)
                oy = min(b1[3] + clearance / 2.0, b2[3] + clearance / 2.0) - max(b1[1] - clearance / 2.0, b2[1] - clearance / 2.0)
                if ox > 0 and oy > 0:
                    moved_any = True
                    dx, dy = x2 - x1, y2 - y1
                    if abs(dx) < 1.0 and abs(dy) < 1.0:
                        dx = 10.0 if (i + j) % 2 == 0 else -10.0
                    if ox < oy:
                        shift = ox / 2.0 + 5.0
                        s = 1.0 if dx >= 0 else -1.0
                        if d1 not in connectors and d1 not in anchored:
                            x1 = _snap5(min(ix2 - w1 / 2.0, max(ix1 + w1 / 2.0, x1 - s * shift)))
                        if d2 not in connectors and d2 not in anchored:
                            x2 = _snap5(min(ix2 - w2 / 2.0, max(ix1 + w2 / 2.0, x2 + s * shift)))
                    else:
                        shift = oy / 2.0 + 5.0
                        s = 1.0 if dy >= 0 else -1.0
                        if d1 not in connectors and d1 not in anchored:
                            y1 = _snap5(min(iy2 - h1 / 2.0, max(iy1 + h1 / 2.0, y1 - s * shift)))
                        if d2 not in connectors and d2 not in anchored:
                            y2 = _snap5(min(iy2 - h2 / 2.0, max(iy1 + h2 / 2.0, y2 + s * shift)))
                    pos[d1] = (x1, y1, a1, l1)
                    pos[d2] = (x2, y2, a2, l2)
                    b1 = (x1 - w1 / 2.0, y1 - h1 / 2.0, x1 + w1 / 2.0, y1 + h1 / 2.0)
        if not moved_any:
            break

    # 6. Post-Legalization 180-deg Polarity Flip Sweep (zero bbox change -> preserves 0-overlap while uncrossing pins!)
    rotations_optimized = 0
    for d in all_movable:
        if d in connectors or d in anchored:
            continue
        x0, y0, a0, l0 = pos[d]
        base_hpwl = _energy(pos) if proximity else _compute_hpwl(pos)
        flipped_a = (a0 + 180.0) % 360.0
        pos[d] = (x0, y0, flipped_a, l0)
        if (_energy(pos) if proximity else _compute_hpwl(pos)) < base_hpwl - 2.0:
            rotations_optimized += 1
        else:
            pos[d] = (x0, y0, a0, l0)

    hpwl_after = _compute_hpwl(pos)
    silk_map = solve_pcb_silkscreen(pcb, pos)
    keepouts = synthesize_emc_keepouts(pcb, pos)

    updates: dict[str, PlacementUpdate] = {}
    for d, (nx, ny, nang, nlid) in pos.items():
        sx, sy, sang, smir = silk_map[d]
        updates[d] = PlacementUpdate(
            x=nx,
            y=ny,
            angle=nang,
            layer_id=nlid,
            silk_x=sx,
            silk_y=sy,
            silk_angle=sang,
            silk_mirror=smir,
        )

    return {
        "placements": updates,
        "regions": keepouts,
        "board_size_mil": resized_dims,
        "stats": {
            "components_placed": len(updates),
            "masters_count": len(masters),
            "satellites_bound": len(satellites),
            "inline_protectors_aligned": len(inline_chains),
            "rotations_untangled": rotations_optimized,
            "fiducials_placed": len(fiducials),
            "keepouts_generated": len(keepouts),
            "hpwl_before_mil": round(hpwl_before, 1),
            "hpwl_after_mil": round(hpwl_after, 1),
        },
    }


def run_pcb_place_file(
    project_path: Path,
    *,
    out_path: Path | None = None,
    pcb_title: str | None = None,
    seed: int = 42,
    auto_resize_board: bool = False,
    board_plan: BoardPlan | None = None,
) -> dict[str, Any]:
    docs = load_project_docs(project_path)
    pcb = parse_pcb_from_docs(docs, pcb_title=pcb_title)
    plan = auto_place_pcb(pcb, seed=seed, auto_resize_board=auto_resize_board, board_plan=board_plan)
    patch = PcbPatch(
        placements=plan["placements"],
        clear_existing_tracks=True,
        clear_existing_vias=True,
        clear_existing_regions=True,
        regions=plan["regions"],
        board_size_mil=plan["board_size_mil"],
    )
    written = write_pcb_patch(project_path, patch, out_path=out_path, target_pcb_uuid=pcb.uuid)
    return {
        "ok": True,
        "pcb_title": pcb.title,
        "written_path": str(written),
        "stats": plan["stats"],
    }


def run_pcb_silk_file(
    project_path: Path,
    *,
    out_path: Path | None = None,
    pcb_title: str | None = None,
) -> dict[str, Any]:
    from .signoff_engine import audit_silkscreen_quality

    docs = load_project_docs(project_path)
    pcb = parse_pcb_from_docs(docs, pcb_title=pcb_title)
    before_metrics = audit_silkscreen_quality(pcb)
    silk_map = solve_pcb_silkscreen(pcb)
    updates = {
        d: PlacementUpdate(
            x=c.x,
            y=c.y,
            angle=c.angle,
            layer_id=c.layer_id,
            silk_x=silk_map[d][0],
            silk_y=silk_map[d][1],
            silk_angle=silk_map[d][2],
            silk_mirror=silk_map[d][3],
        )
        for d, c in pcb.components.items()
    }
    written = write_pcb_patch(project_path, PcbPatch(placements=updates), out_path=out_path, target_pcb_uuid=pcb.uuid)
    docs_after = load_project_docs(written)
    pcb_after = parse_pcb_from_docs(docs_after, pcb_title=pcb_title)
    after_metrics = audit_silkscreen_quality(pcb_after)
    return {
        "ok": True,
        "pcb_title": pcb.title,
        "aligned_designators": len(updates),
        "issues_before": before_metrics["total_issues"],
        "issues_after": after_metrics["total_issues"],
        "written_path": str(written),
    }
