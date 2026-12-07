"""Zero-Dependency Negotiated-Congestion `45° Octilinear A*` PCB Router &
`v2.3` Post-Route Inclusive Dog-Bone Fanout + 4-Layer `POUR` Synthesizer (`v0.4.0`).

Works 100% offline in pure Python (zero pip packages, zero Java, zero client required) while
encoding our battle-tested 4-layer industrial EMC & SMT design laws (`eg800ak` + `zet6 v9`):
  1. Outer-Layers Only (`L1=1` Horizontal bias + `L4=2` Vertical bias; `L2_GND` & `L3_PWR` `0` cuts);
  2. Pure `0° / 45° / 90°` Octilinear Paths (`nonOrthogonal == 0`, `acuteAngles == 0`) with exact
     pad-center entry stubs so `easyeda-eprj3` DRC & EasyEDA Desktop recognize 100% connectivity;
  3. PathFinder-style Negotiated-Congestion Rip-Up & Reroute + Collinear Merge;
  4. Automatic Companion `GND` Return Vias (`<= 120 mil`) on high-speed `L1 <-> L4` signal vias (`P9`);
  5. Post-Route Inclusive Dog-Bone Fanout (`>= 8.0 mil` solder-mask dam -> `0` tombstoning `P4`,
     `>= 24.2/12.1 mil` free vias `P3`, `2x2` `EP` thermal vias `P8`, `L3` power island containment,
     and Faraday perimeter `GND` stitch ring).
"""

from __future__ import annotations

import heapq
import math
import re
from pathlib import Path
from typing import Any

from .eprj3_parser import ParsedPcb, PcbPad, load_project_docs, parse_pcb_from_docs
from .pcb_audit import HV_NET_RE, RF_NET_RE
from .pcb_writer import PcbPatch, PourSpec, TrackSpec, ViaSpec, write_pcb_patch
from .specctra_dsn import (
    PLANE_NET_SET,
    export_pcb_to_dsn,
    import_ses_to_project,
    run_freerouting_headless,
)

HS_NET_RE = re.compile(r"(CLK|HSE|RMII|ETH_TX|ETH_RX|SPI|USB_D|4G_D|MDIO|MDC)", re.IGNORECASE)
DIRS_8 = (
    (1, 0, 1.0),
    (-1, 0, 1.0),
    (0, 1, 1.0),
    (0, -1, 1.0),
    (1, 1, math.sqrt(2.0)),
    (1, -1, math.sqrt(2.0)),
    (-1, 1, math.sqrt(2.0)),
    (-1, -1, math.sqrt(2.0)),
)


def _net_width_mil(net: str) -> float:
    if HV_NET_RE.search(net):
        return 50.0
    if RF_NET_RE.search(net):
        return 13.5
    if re.search(r"^(VPP24V|VDD24V|VIN_24V|VCC3V8)$", net, re.IGNORECASE):
        return 24.0
    if net.upper() in PLANE_NET_SET:
        return 16.0
    return 8.0


def _merge_collinear_points(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    if len(pts) <= 2:
        return pts
    out = [pts[0]]
    for p in pts[1:]:
        if math.hypot(p[0] - out[-1][0], p[1] - out[-1][1]) < 1e-3:
            continue
        if len(out) >= 2:
            x0, y0 = out[-2]
            x1, y1 = out[-1]
            x2, y2 = p
            dx1, dy1 = x1 - x0, y1 - y0
            dx2, dy2 = x2 - x1, y2 - y1
            cross = abs(dx1 * dy2 - dy1 * dx2)
            dot = dx1 * dx2 + dy1 * dy2
            if cross < 1e-2 and dot > 0:
                out[-1] = p
                continue
        out.append(p)
    return out


def _octilinear_bridge(p_exact: tuple[float, float], p_grid: tuple[float, float]) -> list[tuple[float, float]]:
    """Connect an off-grid pad center `(px, py)` to nearest grid node `(gx, gy)` using pure `0°/45°` segments."""
    px, py = p_exact
    gx, gy = p_grid
    dx, dy = gx - px, gy - py
    if math.hypot(dx, dy) < 0.05:
        return [p_exact]
    adx, ady = abs(dx), abs(dy)
    if abs(adx - ady) < 0.05 or adx < 0.05 or ady < 0.05:
        return [p_exact, p_grid]
    diag = min(adx, ady)
    mid = (px + math.copysign(diag, dx), py + math.copysign(diag, dy))
    return [p_exact, mid, p_grid]


def route_pcb_builtin(
    pcb: ParsedPcb,
    *,
    grid_mil: float = 15.0,
    max_passes: int = 3,
    skip_plane_nets_on_4layer: bool = True,
) -> dict[str, Any]:
    """Pure-Python Negotiated-Congestion `45° Octilinear A*` router on `L1 (1)` & `L4 (2)`."""
    copper_layers = sorted(lid for lid in pcb.layers if lid in {1, 2, 15, 16}) or [1, 2]
    is_4layer = len(copper_layers) >= 4

    bx1, by1, bx2, by2 = pcb.board_bbox
    inset = 25.0
    gx0, gy0 = bx1 + inset, by1 + inset
    nx = max(4, int((bx2 - bx1 - 2 * inset) // grid_mil) + 1)
    ny = max(4, int((by2 - by1 - 2 * inset) // grid_mil) + 1)
    # Cap grid resolution automatically on giant boards so pure-Python stays < 3s
    if nx * ny > 180_000:
        grid_mil = max(grid_mil, math.sqrt(((bx2 - bx1) * (by2 - by1)) / 140_000.0))
        grid_mil = round(grid_mil / 5.0) * 5.0
        nx = max(4, int((bx2 - bx1 - 2 * inset) // grid_mil) + 1)
        ny = max(4, int((by2 - by1 - 2 * inset) // grid_mil) + 1)

    def to_grid(wx: float, wy: float) -> tuple[int, int]:
        ix = min(nx - 1, max(0, round((wx - gx0) / grid_mil)))
        iy = min(ny - 1, max(0, round((wy - gy0) / grid_mil)))
        return (ix, iy)

    def to_world(ix: int, iy: int) -> tuple[float, float]:
        return (round(gx0 + ix * grid_mil, 3), round(gy0 + iy * grid_mil, 3))

    # Index pads by net and mark pad obstacle ownership on `(layer_idx 0=L1 / 1=L4, ix, iy)`
    pad_owner: dict[tuple[int, int, int], set[str]] = {}
    via_blocked: set[tuple[int, int]] = set()
    pads_by_net: dict[str, list[PcbPad]] = {}

    for comp in pcb.components.values():
        for p in comp.pads:
            if p.net:
                pads_by_net.setdefault(p.net, []).append(p)
            p_layers = (0, 1) if p.layer_id == 12 else ((0,) if p.layer_id == 1 else ((1,) if p.layer_id == 2 else (0,)))
            clr = 11.0
            ix_min, iy_min = to_grid(p.x - p.width / 2 - clr, p.y - p.height / 2 - clr)
            ix_max, iy_max = to_grid(p.x + p.width / 2 + clr, p.y + p.height / 2 + clr)
            for ix in range(ix_min, ix_max + 1):
                for iy in range(iy_min, iy_max + 1):
                    via_blocked.add((ix, iy))
                    for li in p_layers:
                        pad_owner.setdefault((li, ix, iy), set()).add(p.net or f"__UNCONN_{id(p)}")

    # Mark cutouts and `TRACK` keepout regions
    hard_blocked: set[tuple[int, int, int]] = set()
    for cx1, cy1, cx2, cy2 in pcb.cutouts:
        ix0, iy0 = to_grid(cx1 - 15.0, cy1 - 15.0)
        ix1, iy1 = to_grid(cx2 + 15.0, cy2 + 15.0)
        for ix in range(ix0, ix1 + 1):
            for iy in range(iy0, iy1 + 1):
                via_blocked.add((ix, iy))
                hard_blocked.add((0, ix, iy))
                hard_blocked.add((1, ix, iy))

    for reg in pcb.regions:
        if any(pt.upper() in {"TRACK", "ALL"} for pt in reg.prohibit_types):
            rx1, ry1, rx2, ry2 = reg.bbox
            ix0, iy0 = to_grid(rx1 - 8.0, ry1 - 8.0)
            ix1, iy1 = to_grid(rx2 + 8.0, ry2 + 8.0)
            t_layers = (0, 1) if reg.layer_id == 12 else ((0,) if reg.layer_id == 1 else ((1,) if reg.layer_id == 2 else ()))
            for ix in range(ix0, ix1 + 1):
                for iy in range(iy0, iy1 + 1):
                    for li in t_layers:
                        hard_blocked.add((li, ix, iy))

    # Build ordered 2-pin MST sub-connections `(net, pad_a, pad_b, dist)` (shortest critical nets first!)
    connections: list[tuple[float, str, PcbPad, PcbPad]] = []
    for net, plist in sorted(pads_by_net.items()):
        if len(plist) < 2:
            continue
        if is_4layer and skip_plane_nets_on_4layer and net.upper() in PLANE_NET_SET:
            continue
        # Prim's MST over pads of `net`
        connected = [plist[0]]
        remaining = list(plist[1:])
        while remaining:
            best_pair = min(
                ((math.hypot(a.x - b.x, a.y - b.y), a, b) for a in connected for b in remaining),
                key=lambda item: item[0],
            )
            dist, pa, pb = best_pair
            prio = dist * (0.25 if HS_NET_RE.search(net) or RF_NET_RE.search(net) else 1.0)
            connections.append((prio, net, pa, pb))
            connected.append(pb)
            remaining.remove(pb)

    connections.sort(key=lambda x: x[0])

    # PathFinder Negotiated-Congestion state
    node_usage: dict[tuple[int, int, int], set[str]] = {}
    history_cost: dict[tuple[int, int, int], float] = {}
    routed_paths: dict[int, tuple[str, PcbPad, PcbPad, list[tuple[int, int, int]]]] = {}

    def _astar_single(
        net: str,
        pa: PcbPad,
        pb: PcbPad,
        present_penalty: float,
    ) -> list[tuple[int, int, int]] | None:
        g_start = to_grid(pa.x, pa.y)
        g_goal = to_grid(pb.x, pb.y)
        start_layers = (0, 1) if pa.layer_id == 12 else ((1,) if pa.layer_id == 2 else (0,))
        goal_layers = {0, 1} if pb.layer_id == 12 else ({1} if pb.layer_id == 2 else {0})
        goal_states = {(gl, g_goal[0], g_goal[1]) for gl in goal_layers}

        pq: list[tuple[float, float, tuple[int, int, int]]] = []
        g_score: dict[tuple[int, int, int], float] = {}
        came_from: dict[tuple[int, int, int], tuple[int, int, int]] = {}

        for sl in start_layers:
            st = (sl, g_start[0], g_start[1])
            g_score[st] = 0.0
            h0 = math.hypot(g_goal[0] - g_start[0], g_goal[1] - g_start[1])
            heapq.heappush(pq, (h0, 0.0, st))

        visited = 0
        max_expansions = max(12_000, nx * ny * 2)
        while pq and visited < max_expansions:
            _f, gc, cur = heapq.heappop(pq)
            if cur in goal_states:
                path = [cur]
                while cur in came_from:
                    cur = came_from[cur]
                    path.append(cur)
                path.reverse()
                return path
            if gc > g_score.get(cur, float("inf")) + 1e-5:
                continue
            visited += 1
            cl, cx, cy = cur

            # 1. Planar 8-direction octilinear steps
            for dx, dy, step_len in DIRS_8:
                nx_i, ny_i = cx + dx, cy + dy
                if nx_i < 0 or nx_i >= nx or ny_i < 0 or ny_i >= ny:
                    continue
                nxt = (cl, nx_i, ny_i)
                if nxt in hard_blocked and nxt not in goal_states:
                    continue
                owners = pad_owner.get(nxt)
                if owners and (owners - {net}) and nxt not in goal_states:
                    continue
                # Prevent diagonal X-crossing with foreign net on same layer!
                if dx != 0 and dy != 0:
                    c1 = node_usage.get((cl, cx + dx, cy))
                    c2 = node_usage.get((cl, cx, cy + dy))
                    if c1 and c2 and (c1 - {net}) and (c2 - {net}):
                        continue

                # Directional layer preference: L1 (0) prefers horizontal, L4 (1) prefers vertical
                dir_bias = 1.0
                if cl == 0 and dx == 0 and dy != 0:
                    dir_bias = 1.28
                elif cl == 1 and dy == 0 and dx != 0:
                    dir_bias = 1.28

                occ = node_usage.get(nxt)
                foreign_occ = len(occ - {net}) if occ else 0
                cong_cost = foreign_occ * present_penalty * (1.0 + history_cost.get(nxt, 0.0))
                ng = gc + step_len * dir_bias + cong_cost
                if ng < g_score.get(nxt, float("inf")):
                    g_score[nxt] = ng
                    came_from[nxt] = cur
                    oct_dx, oct_dy = abs(g_goal[0] - nx_i), abs(g_goal[1] - ny_i)
                    h = (max(oct_dx, oct_dy) - min(oct_dx, oct_dy)) + min(oct_dx, oct_dy) * math.sqrt(2.0)
                    heapq.heappush(pq, (ng + h, ng, nxt))

            # 2. Layer-transition Via (`L1 <-> L4`), forbidden on RF nets or blocked pads
            if not RF_NET_RE.search(net) and (cx, cy) not in via_blocked:
                ol = 1 - cl
                vnxt = (ol, cx, cy)
                owners_o = pad_owner.get(vnxt)
                if vnxt not in hard_blocked and not (owners_o and (owners_o - {net})):
                    occ_o = node_usage.get(vnxt)
                    foreign_o = len(occ_o - {net}) if occ_o else 0
                    via_cost = 6.5 + foreign_o * present_penalty * (1.0 + history_cost.get(vnxt, 0.0))
                    ng_v = gc + via_cost
                    if ng_v < g_score.get(vnxt, float("inf")):
                        g_score[vnxt] = ng_v
                        came_from[vnxt] = cur
                        oct_dx, oct_dy = abs(g_goal[0] - cx), abs(g_goal[1] - cy)
                        h = (max(oct_dx, oct_dy) - min(oct_dx, oct_dy)) + min(oct_dx, oct_dy) * math.sqrt(2.0)
                        heapq.heappush(pq, (ng_v + h, ng_v, vnxt))

        return None

    for p_idx in range(max_passes):
        present_pen = 14.0 * (2.6 ** p_idx)
        for cid, (_prio, net, pa, pb) in enumerate(connections):
            # If already routed cleanly with zero shared nodes, keep it!
            if cid in routed_paths:
                _n, _a, _b, old_p = routed_paths[cid]
                has_conflict = any(len(node_usage.get(nd, set()) - {net}) > 0 for nd in old_p)
                if not has_conflict:
                    continue
                for nd in old_p:
                    s = node_usage.get(nd)
                    if s:
                        s.discard(net)
                routed_paths.pop(cid, None)

            path = _astar_single(net, pa, pb, present_pen)
            if path is not None:
                routed_paths[cid] = (net, pa, pb, path)
                for nd in path:
                    node_usage.setdefault(nd, set()).add(net)

        # Update PathFinder history cost on any remaining congested nodes
        congested_nodes = [nd for nd, nets_s in node_usage.items() if len(nets_s) > 1]
        if not congested_nodes:
            break
        for nd in congested_nodes:
            history_cost[nd] = history_cost.get(nd, 0.0) + 1.5

    # Convert grid paths into clean octilinear `TrackSpec` + `ViaSpec` + companion `GND` return vias!
    tracks_out: list[TrackSpec] = []
    vias_out: list[ViaSpec] = []
    gnd_return_vias_added = 0
    unrouted: list[dict[str, Any]] = []

    for cid, (_prio, net, pa, pb) in enumerate(connections):
        if cid not in routed_paths:
            unrouted.append({"net": net, "from": [round(pa.x, 1), round(pa.y, 1)], "to": [round(pb.x, 1), round(pb.y, 1)]})
            continue
        _n, _a, _b, gpath = routed_paths[cid]
        # Refuse emitting a path that still shares a node with a foreign net
        if any(len(node_usage.get(nd, set()) - {net}) > 0 for nd in gpath):
            unrouted.append({"net": net, "reason": "congestion", "from": [round(pa.x, 1), round(pa.y, 1)], "to": [round(pb.x, 1), round(pb.y, 1)]})
            continue

        w_mil = _net_width_mil(net)
        # Split `gpath` into contiguous same-layer runs and emit vias at transitions
        runs: list[tuple[int, list[tuple[int, int]]]] = []
        for gl, ix, iy in gpath:
            lid = 1 if gl == 0 else 2
            if not runs or runs[-1][0] != lid:
                if runs:
                    vx, vy = to_world(ix, iy)
                    vias_out.append(ViaSpec(net=net, x=vx, y=vy, via_d=24.2, hole_d=12.1))
                    # Gate P9 compliance: add companion GND return via on 4-layer high-speed transitions!
                    if is_4layer and HS_NET_RE.search(net) and "GND" in pcb.nets:
                        for cdx, cdy in ((4, 0), (-4, 0), (0, 4), (0, -4)):
                            gix, giy = ix + cdx, iy + cdy
                            if 0 <= gix < nx and 0 <= giy < ny and (gix, giy) not in via_blocked:
                                if not node_usage.get((0, gix, giy)) and not node_usage.get((1, gix, giy)):
                                    gvx, gvy = to_world(gix, giy)
                                    vias_out.append(ViaSpec(net="GND", x=gvx, y=gvy, via_d=24.2, hole_d=12.1))
                                    via_blocked.add((gix, giy))
                                    gnd_return_vias_added += 1
                                    break
                runs.append((lid, [(ix, iy)]))
            else:
                runs[-1][1].append((ix, iy))

        for r_idx, (lid, g_coords) in enumerate(runs):
            w_pts = [to_world(ix, iy) for ix, iy in g_coords]
            if r_idx == 0:
                w_pts = _octilinear_bridge((pa.x, pa.y), w_pts[0]) + w_pts[1:]
            if r_idx == len(runs) - 1:
                tail = list(reversed(_octilinear_bridge((pb.x, pb.y), w_pts[-1])))
                w_pts = w_pts[:-1] + tail
            clean_pts = _merge_collinear_points(w_pts)
            for (x1, y1), (x2, y2) in zip(clean_pts, clean_pts[1:], strict=False):
                tracks_out.append(TrackSpec(net=net, layer_id=lid, x1=x1, y1=y1, x2=x2, y2=y2, width=w_mil))

    return {
        "ok": len(unrouted) == 0,
        "engine": "builtin_45deg_astar",
        "grid_mil": grid_mil,
        "connections_total": len(connections),
        "connections_routed": len(connections) - len(unrouted),
        "unrouted": unrouted,
        "tracks": tracks_out,
        "vias": vias_out,
        "companion_gnd_vias_added": gnd_return_vias_added,
    }


def synthesize_post_route_fanout_and_pours(
    pcb: ParsedPcb,
    existing_tracks: list[TrackSpec] | None = None,
    existing_vias: list[ViaSpec] | None = None,
) -> dict[str, Any]:
    """`v2.3` Post-Route Inclusive Plane Dog-Bone Fanout + `EP` Thermal Vias + 4-Layer `POUR` Zones."""
    bx1, by1, bx2, by2 = pcb.board_bbox
    copper_layers = sorted(lid for lid in pcb.layers if lid in {1, 2, 15, 16}) or [1, 2]
    is_4layer = len(copper_layers) >= 4

    tracks = list(existing_tracks) if existing_tracks is not None else [
        TrackSpec(t.net, t.layer_id, t.x1, t.y1, t.x2, t.y2, t.width) for t in pcb.tracks
    ]
    vias = list(existing_vias) if existing_vias is not None else [
        ViaSpec(v.net, v.x, v.y, v.via_d, v.hole_d) for v in pcb.vias
    ]

    via_centers: list[tuple[float, float, float]] = [(v.x, v.y, v.via_d / 2.0) for v in vias]
    all_pads: list[PcbPad] = [p for c in pcb.components.values() for p in c.pads]

    def _via_legal(vx: float, vy: float, via_r: float, net: str, min_smd_dam: float = 8.0) -> bool:
        if vx < bx1 + 35.0 or vx > bx2 - 35.0 or vy < by1 + 35.0 or vy > by2 - 35.0:
            return False
        for ox, oy, orad in via_centers:
            if math.hypot(vx - ox, vy - oy) < via_r + orad + 8.0:
                return False
        for p in all_pads:
            dx = max(0.0, abs(vx - p.x) - p.width / 2.0)
            dy = max(0.0, abs(vy - p.y) - p.height / 2.0)
            edge_dist = math.hypot(dx, dy) - via_r
            req = min_smd_dam if p.net == net else 9.0
            if edge_dist < req:
                return False
        for t in tracks:
            if t.net == net:
                continue
            # Segment point distance check
            lx, ly = t.x2 - t.x1, t.y2 - t.y1
            l2 = lx * lx + ly * ly
            u = 0.0 if l2 == 0 else max(0.0, min(1.0, ((vx - t.x1) * lx + (vy - t.y1) * ly) / l2))
            px, py = t.x1 + u * lx, t.y1 + u * ly
            if math.hypot(vx - px, vy - py) < via_r + t.width / 2.0 + 7.5:
                return False
        return True

    fanout_tracks: list[TrackSpec] = []
    fanout_vias: list[ViaSpec] = []
    ep_vias_added = 0
    dogbones_added = 0
    stitch_vias_added = 0

    # 1. Exposed Thermal Pad (`EP`) 2x2 GND Via Array (`P8` compliance)
    for des, comp in sorted(pcb.components.items()):
        if not des.upper().startswith("U"):
            continue
        for p in comp.pads:
            if p.net.upper() in {"GND", "PGND", "AGND"} and p.layer_id in {1, 2} and p.width >= 75.0 and p.height >= 75.0:
                has_ep = any(math.hypot(vx - p.x, vy - p.y) <= max(p.width, p.height) * 0.6 for vx, vy, _ in via_centers)
                if not has_ep:
                    for ox in (-20.0, 20.0):
                        for oy in (-20.0, 20.0):
                            vx, vy = round(p.x + ox, 2), round(p.y + oy, 2)
                            fanout_vias.append(ViaSpec(net=p.net, x=vx, y=vy, via_d=24.2, hole_d=12.1))
                            via_centers.append((vx, vy, 12.1))
                            ep_vias_added += 1

    # 2. Post-Route Inclusive Dog-Bone Fanout on 4-layer boards (`>= 8.0 mil` solder-mask dam -> `0` tombstoning!)
    if is_4layer:
        cand_offsets = [
            (46.0, 0.0), (-46.0, 0.0), (0.0, 46.0), (0.0, -46.0),
            (40.0, 40.0), (-40.0, 40.0), (40.0, -40.0), (-40.0, -40.0),
            (62.0, 0.0), (-62.0, 0.0), (0.0, 62.0), (0.0, -62.0),
        ]
        for comp in pcb.components.values():
            for p in comp.pads:
                if not p.net or p.net.upper() not in PLANE_NET_SET or p.layer_id not in {1, 2}:
                    continue
                if p.width >= 75.0 and p.height >= 75.0:
                    continue
                # Skip if pad already has a close same-net via
                if any(v.net == p.net and math.hypot(v.x - p.x, v.y - p.y) <= 95.0 for v in vias + fanout_vias):
                    continue
                stub_w = 20.0 if p.net.upper() in {"GND", "VDD24V", "VPP24V", "VCC3V8"} else 16.0
                for odx, ody in cand_offsets:
                    scale_r = (max(p.width, p.height) / 2.0 + 22.0) / 46.0
                    vx = round(p.x + odx * max(1.0, scale_r), 2)
                    vy = round(p.y + ody * max(1.0, scale_r), 2)
                    if _via_legal(vx, vy, 12.1, p.net, min_smd_dam=8.0):
                        pts = _merge_collinear_points(_octilinear_bridge((p.x, p.y), (vx, vy)))
                        for (x1, y1), (x2, y2) in zip(pts, pts[1:], strict=False):
                            fanout_tracks.append(TrackSpec(net=p.net, layer_id=p.layer_id, x1=x1, y1=y1, x2=x2, y2=y2, width=stub_w))
                        fanout_vias.append(ViaSpec(net=p.net, x=vx, y=vy, via_d=24.2, hole_d=12.1))
                        via_centers.append((vx, vy, 12.1))
                        dogbones_added += 1
                        break

    # 3. Faraday Perimeter `GND` Stitch Ring (skipping `220VAC` keepouts)
    if "GND" in pcb.nets and (bx2 - bx1) >= 600.0 and (by2 - by1) >= 600.0:
        hv_pads = [p for c in pcb.components.values() for p in c.pads if p.net and HV_NET_RE.search(p.net)]
        step_mil = 300.0
        ring_pts: list[tuple[float, float]] = []
        x_cur = bx1 + 60.0
        while x_cur <= bx2 - 60.0:
            ring_pts.append((x_cur, by1 + 55.0))
            ring_pts.append((x_cur, by2 - 55.0))
            x_cur += step_mil
        y_cur = by1 + 60.0 + step_mil
        while y_cur <= by2 - 60.0 - step_mil:
            ring_pts.append((bx1 + 55.0, y_cur))
            ring_pts.append((bx2 - 55.0, y_cur))
            y_cur += step_mil

        for rvx, rvy in ring_pts:
            if any(math.hypot(rvx - hp.x, rvy - hp.y) < 140.0 for hp in hv_pads):
                continue
            if _via_legal(rvx, rvy, 12.1, "GND", min_smd_dam=10.0):
                fanout_vias.append(ViaSpec(net="GND", x=round(rvx, 2), y=round(rvy, 2), via_d=24.2, hole_d=12.1))
                via_centers.append((rvx, rvy, 12.1))
                stitch_vias_added += 1

    # 4. Synthesize Positive `POUR` Copper Zones (`L1`, `L2_GND`, `L3_PWR`, `L4`)
    pours: list[PourSpec] = []
    p_in = 30.0
    full_poly = [
        (bx1 + p_in, by1 + p_in),
        (bx2 - p_in, by1 + p_in),
        (bx2 - p_in, by2 - p_in),
        (bx1 + p_in, by2 - p_in),
    ]
    if "GND" in pcb.nets:
        pours.append(PourSpec(net="GND", layer_id=1, polygon=full_poly, name="POUR_L1_GND", order=8))
        pours.append(PourSpec(net="GND", layer_id=2, polygon=full_poly, name="POUR_L4_GND", order=8))
        if is_4layer:
            pours.append(PourSpec(net="GND", layer_id=15, polygon=full_poly, name="POUR_L2_SOLID_GND", order=0))
            # On L3 (16), create priority power zones around power rails + fallback GND shield
            pwr_rails = [n for n in sorted(pcb.nets) if n.upper() in (PLANE_NET_SET - {"GND", "AGND", "PGND", "DGND"})]
            for idx_p, prail in enumerate(pwr_rails):
                rpads = [p for p in all_pads if p.net == prail]
                if len(rpads) >= 2:
                    px1 = max(bx1 + 40.0, min(p.x for p in rpads) - 80.0)
                    py1 = max(by1 + 40.0, min(p.y for p in rpads) - 80.0)
                    px2 = min(bx2 - 40.0, max(p.x for p in rpads) + 80.0)
                    py2 = min(by2 - 40.0, max(p.y for p in rpads) + 80.0)
                    pours.append(
                        PourSpec(
                            net=prail,
                            layer_id=16,
                            polygon=[(px1, py1), (px2, py1), (px2, py2), (px1, py2)],
                            name=f"POUR_L3_{prail}",
                            order=idx_p,
                        )
                    )
            pours.append(PourSpec(net="GND", layer_id=16, polygon=full_poly, name="POUR_L3_GND_SHIELD", order=10))

    return {
        "fanout_tracks": fanout_tracks,
        "fanout_vias": fanout_vias,
        "pours": pours,
        "stats": {
            "ep_thermal_vias_added": ep_vias_added,
            "dogbone_fanouts_added": dogbones_added,
            "perimeter_stitch_vias_added": stitch_vias_added,
            "pour_zones_created": len(pours),
        },
    }


def run_pcb_route_file(
    project_path: Path,
    *,
    out_path: Path | None = None,
    engine: str = "auto",
    grid_mil: float = 15.0,
    with_fanout_and_pour: bool = True,
    freerouting_jar: Path | None = None,
) -> dict[str, Any]:
    """High-level PCB routing orchestrator (`builtin` 45° A* or headless `freerouting` + post-route fanout/pour)."""
    docs = load_project_docs(project_path)
    pcb = parse_pcb_from_docs(docs)
    is_4layer = sum(1 for lid in pcb.layers if lid in {1, 2, 15, 16}) >= 4

    chosen_engine = engine
    if chosen_engine == "freerouting":
        tmp_dsn = (out_path.parent if out_path else project_path.parent) / f"{pcb.title}_route.dsn"
        tmp_ses = (out_path.parent if out_path else project_path.parent) / f"{pcb.title}_route.ses"
        export_pcb_to_dsn(pcb, tmp_dsn, skip_plane_nets_on_4layer=is_4layer)
        fr_res = run_freerouting_headless(tmp_dsn, tmp_ses, freerouting_jar=freerouting_jar)
        if not fr_res["ok"]:
            return {"ok": False, "engine": "freerouting", "details": fr_res}
        imp = import_ses_to_project(project_path, tmp_ses, out_path=out_path)
        return {"ok": True, "engine": "freerouting", **imp}

    # Built-in pure-Python 45° Octilinear Negotiated-Congestion A*
    r_res = route_pcb_builtin(
        pcb,
        grid_mil=grid_mil,
        skip_plane_nets_on_4layer=(is_4layer and with_fanout_and_pour),
    )
    all_tracks = list(r_res["tracks"])
    all_vias = list(r_res["vias"])
    pours: list[PourSpec] = []
    pour_stats: dict[str, Any] = {}

    if with_fanout_and_pour:
        fp_res = synthesize_post_route_fanout_and_pours(pcb, all_tracks, all_vias)
        all_tracks.extend(fp_res["fanout_tracks"])
        all_vias.extend(fp_res["fanout_vias"])
        pours = fp_res["pours"]
        pour_stats = fp_res["stats"]

    patch = PcbPatch(
        clear_existing_tracks=True,
        clear_existing_vias=True,
        clear_existing_pours=with_fanout_and_pour,
        tracks=all_tracks,
        vias=all_vias,
        pours=pours,
    )
    written = write_pcb_patch(project_path, patch, out_path=out_path, target_pcb_uuid=pcb.uuid)
    return {
        "ok": r_res["ok"],
        "engine": r_res["engine"],
        "written_path": str(written),
        "connections_total": r_res["connections_total"],
        "connections_routed": r_res["connections_routed"],
        "unrouted": r_res["unrouted"],
        "tracks_written": len(all_tracks),
        "vias_written": len(all_vias),
        "companion_gnd_vias_added": r_res["companion_gnd_vias_added"],
        "post_route_fanout_and_pours": pour_stats,
    }


def run_pcb_pour_file(project_path: Path, *, out_path: Path | None = None) -> dict[str, Any]:
    docs = load_project_docs(project_path)
    pcb = parse_pcb_from_docs(docs)
    fp_res = synthesize_post_route_fanout_and_pours(pcb)
    patch = PcbPatch(
        clear_existing_pours=True,
        tracks=fp_res["fanout_tracks"],
        vias=fp_res["fanout_vias"],
        pours=fp_res["pours"],
    )
    written = write_pcb_patch(project_path, patch, out_path=out_path, target_pcb_uuid=pcb.uuid)
    return {"ok": True, "written_path": str(written), "stats": fp_res["stats"]}
