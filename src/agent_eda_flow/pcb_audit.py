"""Industrial 4-Layer PCB Deep Auditor & Red-Circle Visual Callout Renderer.

Designed for the "Human-Draws, Agent-Audits" workflow on `.eprj3` and `.epro2` projects:
catches real-world safety creepage, EMC return-plane breaches, JLCPCB paid microvia traps,
reflow solder-thieving tombstoning, misplaced VCAP/crystal capacitors, RF/diff-pair mismatches,
and missing thermal/fiducial features — then renders a standalone annotated SVG map.
"""

from __future__ import annotations

import html
import math
import re
from pathlib import Path
from typing import Any

from .eprj3_parser import ParsedPcb, PcbPad, PcbTrack, load_project_docs, parse_pcb_from_docs

HV_NET_RE = re.compile(r"(220V|AC_[LNAB]|_AC_[ABLN]|AC_COM|AC_NO|AC_NC|AC_LOAD|VAC|MAINS|HV_|RELAY_AC|RLY\d+_AC|L_IN|N_IN)", re.IGNORECASE)
LV_RELAY_SAFE_RE = re.compile(r"^(GND|AGND|PGND|DGND|VCC5V|VDD5V|VCC3V3|VDD3V3|VDD24V|VPP24V|ULN_|MCU_|RLY_DRV)", re.IGNORECASE)
LV_COIL_OR_CONTROL_RE = re.compile(r"(_COIL\b|COIL_N\d*|FREEWHEEL|FLYBACK|RLY_DRV|RELAY\d*_EN)", re.IGNORECASE)


def is_hv_net_name(net: str) -> bool:
    """Return True when a net name denotes real AC/HV copper rather than low-voltage relay coil/driver nets."""
    if not net or LV_RELAY_SAFE_RE.search(net) or LV_COIL_OR_CONTROL_RE.search(net):
        return False
    stripped = re.sub(r"^_?(?:RELAY|RLY)_[A-Z0-9_]*?ULN\d+_\d+_", "", net, flags=re.IGNORECASE)
    return bool(HV_NET_RE.search(stripped))
VCAP_NET_RE = re.compile(r"(VCAP|VDDCR|PN532_DVDD)", re.IGNORECASE)
XTAL_NET_RE = re.compile(r"(HSE|LSE|XTAL|OSC_IN|OSC_OUT|XI|XO)", re.IGNORECASE)
RF_NET_RE = re.compile(r"(?:^(?:ANT_|RF_|NFC_ANT|GNSS_ANT|4G_ANT)|(?:_ANT|_RF_OUT|_RF_FEED|_RF_IN)$)", re.IGNORECASE)

DIFF_SUFFIX_PAIRS = [
    ("_P", "_N"),
    ("P0", "N0"),
    ("P1", "N1"),
    ("P2", "N2"),
    ("P3", "N3"),
    ("P", "N"),
    ("_DP", "_DN"),
    ("DP", "DN"),
    ("_DP", "_DM"),
    ("DP", "DM"),
    ("CANH", "CANL"),
    ("CAN_H", "CAN_L"),
    ("485_A", "485_B"),
    ("RS485_A", "RS485_B"),
]


def _seg_point_dist(x1: float, y1: float, x2: float, y2: float, px: float, py: float) -> float:
    dx, dy = x2 - x1, y2 - y1
    len_sq = dx * dx + dy * dy
    if len_sq <= 1e-9:
        return math.hypot(px - x1, py - y1)
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / len_sq))
    proj_x, proj_y = x1 + t * dx, y1 + t * dy
    return math.hypot(px - proj_x, py - proj_y)


def _rect_point_gap(rx1: float, ry1: float, rx2: float, ry2: float, px: float, py: float) -> float:
    dx = max(rx1 - px, 0.0, px - rx2)
    dy = max(ry1 - py, 0.0, py - ry2)
    return math.hypot(dx, dy)


def _bboxes_overlap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
    return not (a[2] < b[0] or b[2] < a[0] or a[3] < b[1] or b[3] < a[1])


def detect_hv_nets(pcb: ParsedPcb) -> set[str]:
    hv: set[str] = {n for n in pcb.nets if is_hv_net_name(n)}
    net_comp_prefixes: dict[str, set[str]] = {}
    for des, comp in pcb.components.items():
        m = re.match(r"^([A-Za-z]+)", des)
        pref = m.group(1).upper() if m else des.upper()
        for pad in comp.pads:
            if pad.net:
                net_comp_prefixes.setdefault(pad.net, set()).add(pref)

    for des, comp in pcb.components.items():
        if des.upper().startswith("RLY"):
            for pad in comp.pads:
                if not pad.net or LV_RELAY_SAFE_RE.search(pad.net) or LV_COIL_OR_CONTROL_RE.search(pad.net):
                    continue
                prefs = net_comp_prefixes.get(pad.net, set())
                # Contact nets only touch RLY + terminal block (CN/J/P/F/RV), never MCU/driver IC/transistor (U/Q)
                if not (prefs & {"U", "Q", "D", "LED", "R"}) and (prefs & {"CN", "J", "P", "TB"}):
                    hv.add(pad.net)
                elif any(k in pad.net.upper() for k in ("COM", "_AC_", "AC_COM", "AC_NO", "AC_NC", "LOAD", "OUT_AC", "CN21")):
                    hv.add(pad.net)
    return hv


def compute_unrouted_nets(pcb: ParsedPcb) -> dict[str, Any]:
    """Compute true physical copper connectivity per multi-pad net (`v2.0.0`, zero fake green lights).

    A multi-pad non-NC net is counted as unrouted if:
      - it has 0 tracks AND 0 matching pours (`zero_track_nets`), OR
      - its pads split into >=2 disconnected copper islands across tracks + vias + footprint_vias + pours.
    """
    nc_re = re.compile(r"^(?:NC|N/C|NO_CONNECT|DNC\d*)$", re.IGNORECASE)
    pads_by_net: dict[str, list[PcbPad]] = {}
    for comp in pcb.components.values():
        for pad in comp.pads:
            net = (pad.net or "").strip()
            if net and not nc_re.match(net):
                pads_by_net.setdefault(net, []).append(pad)

    tracks_by_net: dict[str, list[PcbTrack]] = {}
    for t in pcb.tracks:
        net = (t.net or "").strip()
        if net:
            tracks_by_net.setdefault(net, []).append(t)

    vias_by_net: dict[str, list[tuple[float, float, float]]] = {}
    for v in pcb.vias:
        net = (v.net or "").strip()
        if net:
            vias_by_net.setdefault(net, []).append((v.x, v.y, max(v.via_d, v.hole_d) / 2.0))
    for fv in pcb.footprint_vias:
        net = (fv.net or "").strip()
        if net:
            vias_by_net.setdefault(net, []).append((fv.x, fv.y, max(fv.via_d, fv.hole_d) / 2.0))

    pours_by_net: dict[str, list[Any]] = {}
    for pr in pcb.pours:
        net = (pr.net or "").strip()
        if net:
            pours_by_net.setdefault(net, []).append(pr)

    zero_track_nets: list[str] = []
    unrouted_nets: list[str] = []
    unrouted_details: list[dict[str, Any]] = []
    multi_pad_nets = 0

    for net, pads in sorted(pads_by_net.items()):
        if len(pads) < 2:
            continue
        multi_pad_nets += 1
        tlist = tracks_by_net.get(net, [])
        vlist = vias_by_net.get(net, [])
        prlist = pours_by_net.get(net, [])

        if not tlist and not prlist:
            zero_track_nets.append(net)
            unrouted_nets.append(net)
            unrouted_details.append(
                {
                    "net": net,
                    "pad_count": len(pads),
                    "islands": len(pads),
                    "tracks": 0,
                    "pours": 0,
                    "x": round(pads[0].x, 1),
                    "y": round(pads[0].y, 1),
                }
            )
            continue

        # Fast union-find across pads, tracks, vias, and pour zones for this net
        n_pads = len(pads)
        n_trks = len(tlist)
        n_vias = len(vlist)
        n_pours = len(prlist)
        total_nodes = n_pads + n_trks + n_vias + n_pours
        parent = list(range(total_nodes))

        def _find(a: int, _p: list[int] = parent) -> int:
            while _p[a] != a:
                _p[a] = _p[_p[a]]
                a = _p[a]
            return a

        def _union(a: int, b: int, _p: list[int] = parent) -> None:
            ra, rb = _find(a, _p), _find(b, _p)
            if ra != rb:
                _p[rb] = ra

        trk_off = n_pads
        via_off = n_pads + n_trks
        pour_off = n_pads + n_trks + n_vias

        # 1. Pour connectivity (pad/via/track inside pour bbox on matching layer)
        if prlist:
            for pi, pr in enumerate(prlist):
                pnode = pour_off + pi
                bx1, by1, bx2, by2 = pr.bbox
                plid = pr.layer_id
                for i, p in enumerate(pads):
                    if (p.layer_id == plid or p.layer_id == 12) and (bx1 - 5.0 <= p.x <= bx2 + 5.0 and by1 - 5.0 <= p.y <= by2 + 5.0):
                        _union(i, pnode)
                for vi, (vx, vy, _vr) in enumerate(vlist):
                    if bx1 - 5.0 <= vx <= bx2 + 5.0 and by1 - 5.0 <= vy <= by2 + 5.0:
                        _union(via_off + vi, pnode)
                for ti, t in enumerate(tlist):
                    if t.layer_id == plid and (
                        (bx1 - 5.0 <= t.x1 <= bx2 + 5.0 and by1 - 5.0 <= t.y1 <= by2 + 5.0)
                        or (bx1 - 5.0 <= t.x2 <= bx2 + 5.0 and by1 - 5.0 <= t.y2 <= by2 + 5.0)
                    ):
                        _union(trk_off + ti, pnode)

        # 2. Pad <-> Pad direct overlap (same-net adjacent/overlapping pads on same layer)
        for i in range(n_pads):
            pa = pads[i]
            for j in range(i + 1, n_pads):
                pb = pads[j]
                if pa.layer_id != 12 and pb.layer_id != 12 and pa.layer_id != pb.layer_id:
                    continue
                if (
                    abs(pa.x - pb.x) <= (pa.width + pb.width) / 2.0 + 2.0
                    and abs(pa.y - pb.y) <= (pa.height + pb.height) / 2.0 + 2.0
                ):
                    _union(i, j)

        # 3. Pad <-> Track & Via <-> Track & Pad <-> Via
        for ti, t in enumerate(tlist):
            tnode = trk_off + ti
            hw = t.width / 2.0 + 3.0
            tx_lo, tx_hi = min(t.x1, t.x2) - hw, max(t.x1, t.x2) + hw
            ty_lo, ty_hi = min(t.y1, t.y2) - hw, max(t.y1, t.y2) + hw
            for i, p in enumerate(pads):
                if p.layer_id != 12 and p.layer_id != t.layer_id:
                    continue
                rx1, ry1 = p.x - p.width / 2.0, p.y - p.height / 2.0
                rx2, ry2 = p.x + p.width / 2.0, p.y + p.height / 2.0
                if tx_hi < rx1 or tx_lo > rx2 or ty_hi < ry1 or ty_lo > ry2:
                    continue
                if (
                    _rect_point_gap(rx1, ry1, rx2, ry2, t.x1, t.y1) <= hw
                    or _rect_point_gap(rx1, ry1, rx2, ry2, t.x2, t.y2) <= hw
                    or _seg_point_dist(t.x1, t.y1, t.x2, t.y2, p.x, p.y) <= max(p.width, p.height) / 2.0 + hw
                ):
                    _union(i, tnode)
            for vi, (vx, vy, vr) in enumerate(vlist):
                if tx_hi < vx - vr or tx_lo > vx + vr or ty_hi < vy - vr or ty_lo > vy + vr:
                    continue
                if _seg_point_dist(t.x1, t.y1, t.x2, t.y2, vx, vy) <= vr + hw:
                    _union(via_off + vi, tnode)

        for vi, (vx, vy, vr) in enumerate(vlist):
            vnode = via_off + vi
            for i, p in enumerate(pads):
                if _rect_point_gap(
                    p.x - p.width / 2.0,
                    p.y - p.height / 2.0,
                    p.x + p.width / 2.0,
                    p.y + p.height / 2.0,
                    vx,
                    vy,
                ) <= vr + 3.0:
                    _union(i, vnode)

        # 4. Track <-> Track same-layer endpoint / T-junction connectivity (grid-accelerated)
        if n_trks > 1:
            cell_sz = 20.0
            by_layer_cell: dict[tuple[int, int, int], list[int]] = {}
            for ti, t in enumerate(tlist):
                for px_e, py_e in ((t.x1, t.y1), (t.x2, t.y2)):
                    cx_g = int(math.floor(px_e / cell_sz))
                    cy_g = int(math.floor(py_e / cell_sz))
                    for dx_g in (-1, 0, 1):
                        for dy_g in (-1, 0, 1):
                            for tj in by_layer_cell.get((t.layer_id, cx_g + dx_g, cy_g + dy_g), ()):
                                if _find(trk_off + ti) == _find(trk_off + tj):
                                    continue
                                ot = tlist[tj]
                                tol = (t.width + ot.width) / 2.0 + 2.0
                                if _seg_point_dist(ot.x1, ot.y1, ot.x2, ot.y2, px_e, py_e) <= tol:
                                    _union(trk_off + ti, trk_off + tj)
                    by_layer_cell.setdefault((t.layer_id, cx_g, cy_g), []).append(ti)
            # Also check mid-segment T-taps when net still has >1 pad islands
            if len({_find(i) for i in range(n_pads)}) > 1 and n_trks <= 400:
                for ti in range(n_trks):
                    ta = tlist[ti]
                    for tj in range(ti + 1, n_trks):
                        tb = tlist[tj]
                        if ta.layer_id != tb.layer_id or _find(trk_off + ti) == _find(trk_off + tj):
                            continue
                        tol = (ta.width + tb.width) / 2.0 + 2.0
                        if (
                            _seg_point_dist(ta.x1, ta.y1, ta.x2, ta.y2, tb.x1, tb.y1) <= tol
                            or _seg_point_dist(ta.x1, ta.y1, ta.x2, ta.y2, tb.x2, tb.y2) <= tol
                            or _seg_point_dist(tb.x1, tb.y1, tb.x2, tb.y2, ta.x1, ta.y1) <= tol
                            or _seg_point_dist(tb.x1, tb.y1, tb.x2, tb.y2, ta.x2, ta.y2) <= tol
                        ):
                            _union(trk_off + ti, trk_off + tj)

        islands = {_find(i) for i in range(n_pads)}
        if len(islands) > 1:
            unrouted_nets.append(net)
            unrouted_details.append(
                {
                    "net": net,
                    "pad_count": len(pads),
                    "islands": len(islands),
                    "tracks": n_trks,
                    "pours": n_pours,
                    "x": round(pads[0].x, 1),
                    "y": round(pads[0].y, 1),
                }
            )

    return {
        "multi_pad_nets": multi_pad_nets,
        "routed_nets": multi_pad_nets - len(unrouted_nets),
        "unrouted_net_count": len(unrouted_nets),
        "unrouted_nets": unrouted_nets,
        "zero_track_nets": zero_track_nets,
        "details": unrouted_details,
    }


def audit_pcb_geometry(
    pcb: ParsedPcb,
    *,
    hv_clearance_mil: float = 100.0,
    min_free_via_drill_mil: float = 11.8,
    min_free_via_diam_mil: float = 23.6,
    min_smd_via_dam_mil: float = 5.5,
) -> dict[str, Any]:
    """Run the 8 deterministic industrial/EMC/JLCPCB-SMT checks on a `ParsedPcb`."""
    findings: list[dict[str, Any]] = []

    def add_finding(
        gate: str,
        severity: str,
        item: str,
        x: float,
        y: float,
        msg: str,
        fix: str,
    ) -> None:
        findings.append(
            {
                "gate": gate,
                "severity": severity,
                "item": item,
                "x": round(x, 1),
                "y": round(y, 1),
                "msg": msg,
                "fix": fix,
            }
        )

    copper_layers = {lid for lid in pcb.layers if lid in {1, 2} or 15 <= lid <= 46}
    is_four_plus_layer = len(copper_layers) >= 4 or any(15 <= lid <= 46 for lid in pcb.layers)
    is_six_plus_layer = len(copper_layers) >= 6 or any(17 <= lid <= 46 for lid in pcb.layers)

    # --- Gate P1: 220VAC High-Voltage Creepage & Clearance (>= 100 mil / 2.54 mm across all layers) ---
    hv_nets = detect_hv_nets(pcb)
    if hv_nets:
        hv_features: list[tuple[str, set[int], float, float, float]] = []
        lv_features: list[tuple[str, set[int], float, float, float]] = []
        all_cu = copper_layers or {1, 2, 15, 16}

        for comp in pcb.components.values():
            for pad in comp.pads:
                if not pad.net:
                    continue
                p_layers = all_cu if pad.layer_id == 12 else {pad.layer_id}
                rad = max(pad.width, pad.height) / 2.0
                entry = (f"{comp.designator}.{pad.num}({pad.net})", p_layers, pad.x, pad.y, rad)
                if pad.net in hv_nets:
                    hv_features.append(entry)
                else:
                    lv_features.append(entry)

        for v in pcb.vias:
            if not v.net:
                continue
            entry = (f"VIA({v.net})", all_cu, v.x, v.y, v.via_d / 2.0)
            if v.net in hv_nets:
                hv_features.append(entry)
            else:
                lv_features.append(entry)

        hv_tracks = [t for t in pcb.tracks if t.net in hv_nets]
        lv_tracks = [t for t in pcb.tracks if t.net and t.net not in hv_nets]

        worst_gap = 999999.0
        worst_pair: tuple[str, str, float, float] | None = None

        for h_lbl, h_layers, hx, hy, hr in hv_features:
            for l_lbl, l_layers, lx, ly, lr in lv_features:
                if not (h_layers & l_layers):
                    continue
                gap = math.hypot(hx - lx, hy - ly) - hr - lr
                if gap < worst_gap:
                    worst_gap = gap
                    worst_pair = (h_lbl, l_lbl, (hx + lx) / 2.0, (hy + ly) / 2.0)
            for lt in lv_tracks:
                if lt.layer_id not in h_layers:
                    continue
                gap = _seg_point_dist(lt.x1, lt.y1, lt.x2, lt.y2, hx, hy) - hr - lt.width / 2.0
                if gap < worst_gap:
                    worst_gap = gap
                    worst_pair = (h_lbl, f"Track({lt.net},L{lt.layer_id})", hx, hy)

        for ht in hv_tracks:
            mx, my = (ht.x1 + ht.x2) / 2.0, (ht.y1 + ht.y2) / 2.0
            for l_lbl, l_layers, lx, ly, lr in lv_features:
                if ht.layer_id not in l_layers:
                    continue
                gap = min(
                    _seg_point_dist(ht.x1, ht.y1, ht.x2, ht.y2, lx, ly) - ht.width / 2.0 - lr,
                    worst_gap,
                )
                if gap < worst_gap:
                    worst_gap = gap
                    worst_pair = (f"Track({ht.net},L{ht.layer_id})", l_lbl, (mx + lx) / 2.0, (my + ly) / 2.0)

        if worst_pair is not None and worst_gap < hv_clearance_mil:
            add_finding(
                "P1_HV_CREEPAGE",
                "error",
                f"{worst_pair[0]} <-> {worst_pair[1]}",
                worst_pair[2],
                worst_pair[3],
                f"High-voltage creepage violation: {worst_gap:.1f} mil (< {hv_clearance_mil:.0f} mil / 2.54 mm IEC 60664-1)",
                "Pull back all L1..L4 low-voltage copper/vias >= 100 mil from HV nets and add a 1.6 mm BOARD_CUTOUT slot.",
            )

    # --- Gate P2: Multi-Layer Inner Reference Plane Integrity ---
    # 4-layer (L1/L2_GND/L3_PWR/L4): 0 signal tracks on inner planes 15 & 16.
    # 6+ layer (e.g. L1/L2_GND/L3_SIG/L4_SIG_or_PWR/L5_GND/L6): allow intentional inner signal routing
    # on non-GND inner layers while protecting primary L2_GND (15) and every GND-poured inner reference plane.
    if is_four_plus_layer:
        if is_six_plus_layer:
            gnd_inner_planes = {
                pr.layer_id
                for pr in pcb.pours
                if 15 <= pr.layer_id <= 46 and (pr.net or "").strip().upper() in {"GND", "AGND", "PGND", "DGND", "VSS"}
            }
            protected_plane_layers = {15} | gnd_inner_planes
        else:
            protected_plane_layers = {15, 16}
        inner_tracks = [t for t in pcb.tracks if t.layer_id in protected_plane_layers]
        if inner_tracks:
            t0 = inner_tracks[0]
            prot_lbl = "/".join(str(x) for x in sorted(protected_plane_layers))
            add_finding(
                "P2_INNER_PLANE_SIGNAL",
                "error",
                f"Layer {t0.layer_id} ({len(inner_tracks)} tracks)",
                (t0.x1 + t0.x2) / 2.0,
                (t0.y1 + t0.y2) / 2.0,
                f"Found {len(inner_tracks)} signal track segment(s) routed on protected inner reference plane layer(s) {prot_lbl} (e.g. '{t0.net}').",
                "Keep solid reference plane layers uncut; route signals on outer layers (or dedicated non-GND inner signal layers on 6+ layer boards).",
            )

        hv_boxes: list[tuple[float, float, float, float]] = []
        for comp in pcb.components.values():
            if any(p.net in hv_nets for p in comp.pads):
                hv_boxes.append((comp.bbox[0] - 80, comp.bbox[1] - 80, comp.bbox[2] + 80, comp.bbox[3] + 80))

        for reg in pcb.regions:
            if reg.layer_id == 15 and any(k in reg.prohibit_types for k in ("COPPER", "PLANE", "POUR")):
                if any(_bboxes_overlap(reg.bbox, hb) for hb in hv_boxes):
                    continue
                for des, comp in pcb.components.items():
                    if des.upper().startswith(("X", "L")) and _bboxes_overlap(reg.bbox, comp.bbox):
                        add_finding(
                            "P2_L2_GND_SHIELD_CUT",
                            "error",
                            des,
                            comp.x,
                            comp.y,
                            f"L2_GND (layer 15) keepout cuts reference ground directly under '{des}' (violates ST AN2867 §7.2 / TI SLVA477).",
                            "Keep L1 no-pour if desired, but restore 100% solid L2_GND under crystals and shielded inductors for Faraday shielding.",
                        )
                        break

    # --- Gate P3: JLCPCB Paid Microvia / Small-Drill Trap (< 24/12 mil) ---
    small_vias = [
        v for v in pcb.vias if v.hole_d > 0 and (v.hole_d < min_free_via_drill_mil or v.via_d < min_free_via_diam_mil)
    ]
    if small_vias:
        v0 = small_vias[0]
        add_finding(
            "P3_JLCPCB_PAID_MICROVIA",
            "warning",
            f"{len(small_vias)} via(s), first={v0.via_id}",
            v0.x,
            v0.y,
            f"Found {len(small_vias)} via(s) smaller than JLCPCB 4-layer free floor (>=24/12 mil): e.g. {v0.via_d:.1f}/{v0.hole_d:.1f} mil on '{v0.net}'.",
            "Upgrade all vias to >= 24.0 mil outer / >= 12.0 mil drill (0.61/0.305 mm) to avoid microvia fabrication surcharges.",
        )

    # --- Gate P4: Reflow Solder-Thieving / Tombstoning & Rotated Small-SMD Via-in-Pad (`v3.9`) ---
    vias_by_net: dict[str, list[Any]] = {}
    for v in pcb.vias:
        if v.net:
            vias_by_net.setdefault(v.net, []).append(v)

    tombstone_hits = 0
    small_smd_vip_hits = 0
    for des, comp in pcb.components.items():
        is_two_pin_passive = bool(re.match(r"^(R|C|LED|D)\d+$", des, re.IGNORECASE)) and len(comp.pads) == 2
        for pad in comp.pads:
            if pad.hole_d > 0 or not pad.net:
                continue
            # Large thermal EPADs (min(w,h) >= 75 mil) are intentionally allowed thermal vias
            if min(pad.width, pad.height) >= 75.0 or max(pad.width, pad.height) > 95.0:
                continue
            rx1, ry1 = pad.x - pad.width / 2.0, pad.y - pad.height / 2.0
            rx2, ry2 = pad.x + pad.width / 2.0, pad.y + pad.height / 2.0
            for v in vias_by_net.get(pad.net, ()):
                if abs(v.x - pad.x) > 80.0 or abs(v.y - pad.y) > 80.0:
                    continue
                edge_dist = _rect_point_gap(rx1, ry1, rx2, ry2, v.x, v.y)
                dam = edge_dist - v.via_d / 2.0
                drill_gap = edge_dist - v.hole_d / 2.0
                if is_two_pin_passive and dam < min_smd_via_dam_mil:
                    tombstone_hits += 1
                    if tombstone_hits <= 5:
                        add_finding(
                            "P4_SMD_TOMBSTONE_DAM",
                            "warning",
                            f"{des}.{pad.num}",
                            pad.x,
                            pad.y,
                            f"Via on '{pad.net}' sits {dam:.1f} mil from 2-pin SMD pad '{des}.{pad.num}' (< {min_smd_via_dam_mil:.1f} mil solder-mask dam).",
                            "Pull fanout via away so copper-edge to via-ring >= 7.5 mil, preventing solder wicking and 0402/0603 tombstoning.",
                        )
                    break
                if (not is_two_pin_passive) and dam < 0.0:
                    small_smd_vip_hits += 1
                    if small_smd_vip_hits <= 8:
                        sev_kind = "drill inside pad" if drill_gap < 0.0 else "annular ring overlaps pad"
                        add_finding(
                            "P4_SMALL_SMD_VIA_IN_PAD",
                            "warning",
                            f"{des}.{pad.num}",
                            pad.x,
                            pad.y,
                            (
                                f"Via on '{pad.net}' encroaches small SMD pad '{des}.{pad.num}' "
                                f"({pad.width:.1f}x{pad.height:.1f} mil, {sev_kind}, ring gap={dam:.1f} mil, drill gap={drill_gap:.1f} mil)."
                            ),
                            "Relocate via outside the rotated pad footprint with >= 4 mil solder-mask dam (do not use open via-in-pad on non-EPAD IC/MOS/SW pins).",
                        )
                    break

    # --- Gate P5: Critical Internal-LDO (VCAP) & Crystal Capacitor Placement Distance ---
    pads_by_net: dict[str, list[tuple[str, PcbPad]]] = {}
    for des, comp in pcb.components.items():
        for pad in comp.pads:
            if pad.net:
                pads_by_net.setdefault(pad.net, []).append((des, pad))

    for net, plist in pads_by_net.items():
        if VCAP_NET_RE.search(net):
            u_pads = [(d, p) for d, p in plist if d.upper().startswith("U")]
            c_pads = [(d, p) for d, p in plist if d.upper().startswith("C")]
            for u_des, up in u_pads:
                if not c_pads:
                    add_finding(
                        "P5_CRITICAL_CAP_DISTANCE",
                        "error",
                        f"{u_des}.{up.num}({net})",
                        up.x,
                        up.y,
                        f"Internal regulator pin '{u_des}.{up.num}' ('{net}') has no bypass capacitor pad on PCB.",
                        "Place the required low-ESR MLCC right next to the IC regulator pin.",
                    )
                    continue
                best_c, best_cp = min(c_pads, key=lambda item: math.hypot(item[1].x - up.x, item[1].y - up.y))
                dist = math.hypot(best_cp.x - up.x, best_cp.y - up.y)
                if dist > 400.0:
                    add_finding(
                        "P5_CRITICAL_CAP_DISTANCE",
                        "error",
                        f"{best_c} <-> {u_des}.{up.num}",
                        (best_cp.x + up.x) / 2.0,
                        (best_cp.y + up.y) / 2.0,
                        f"VCAP/internal-LDO capacitor '{best_c}' is {dist:.0f} mil ({dist * 0.0254:.1f} mm) away from '{u_des}.{up.num}' (likely swapped VCAP_1/2!).",
                        "Move VCAP capacitor directly adjacent to its exact MCU/PHY pin (< 350 mil / 9 mm).",
                    )
        elif XTAL_NET_RE.search(net):
            x_pads = [(d, p) for d, p in plist if d.upper().startswith("X")]
            c_pads = [(d, p) for d, p in plist if d.upper().startswith("C")]
            for x_des, xp in x_pads:
                if c_pads:
                    best_c, best_cp = min(c_pads, key=lambda item: math.hypot(item[1].x - xp.x, item[1].y - xp.y))
                    dist = math.hypot(best_cp.x - xp.x, best_cp.y - xp.y)
                    if dist > 300.0:
                        add_finding(
                            "P5_CRITICAL_CAP_DISTANCE",
                            "warning",
                            f"{best_c} <-> {x_des}",
                            (best_cp.x + xp.x) / 2.0,
                            (best_cp.y + xp.y) / 2.0,
                            f"Crystal load cap '{best_c}' is {dist:.0f} mil ({dist * 0.0254:.1f} mm) from '{x_des}' (> 300 mil).",
                            "Tuck C0G load capacitors within <= 200..280 mil (5..7 mm) of the crystal pads.",
                        )

    # --- Gate P6: 50-Ohm RF Width & Differential Pair Length Skew ---
    tracks_by_net: dict[str, list[PcbTrack]] = {}
    for t in pcb.tracks:
        if t.net:
            tracks_by_net.setdefault(t.net, []).append(t)

    if is_four_plus_layer:
        for net, tlist in tracks_by_net.items():
            if RF_NET_RE.search(net):
                bad_w = [t for t in tlist if math.hypot(t.x2 - t.x1, t.y2 - t.y1) > 25.0 and not (11.0 <= t.width <= 16.5)]
                if bad_w:
                    t0 = bad_w[0]
                    add_finding(
                        "P6_RF_IMPEDANCE_WIDTH",
                        "warning",
                        f"{net} ({t0.width:.1f} mil)",
                        (t0.x1 + t0.x2) / 2.0,
                        (t0.y1 + t0.y2) / 2.0,
                        f"RF net '{net}' uses width {t0.width:.1f} mil (JLC 7628 4-layer 50-Ohm CPWG target is ~13.5 mil).",
                        "Lock RF feedline width to 13.5 mil (12 mil coplanar GND gap) with zero-stub tangential DNP pads.",
                    )

    checked_pairs: set[tuple[str, str]] = set()
    for net in list(tracks_by_net.keys()):
        for s_pos, s_neg in DIFF_SUFFIX_PAIRS:
            if net.upper().endswith(s_pos):
                prefix = net[: len(net) - len(s_pos)]
                partner_candidates = [n for n in tracks_by_net if n.upper() == (prefix + s_neg).upper()]
                for partner in partner_candidates:
                    pair_key = tuple(sorted((net, partner)))
                    if pair_key in checked_pairs:
                        continue
                    checked_pairs.add(pair_key)
                    len_a = sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in tracks_by_net[net])
                    len_b = sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in tracks_by_net[partner])
                    if min(len_a, len_b) > 80.0 and abs(len_a - len_b) > 45.0:
                        t0 = tracks_by_net[net][0]
                        add_finding(
                            "P6_DIFF_PAIR_SKEW",
                            "warning",
                            f"{net}/{partner}",
                            t0.x1,
                            t0.y1,
                            f"Differential pair '{net}' ({len_a:.0f} mil) vs '{partner}' ({len_b:.0f} mil) length skew = {abs(len_a - len_b):.1f} mil (> 45 mil).",
                            "Add symmetric 135-degree trombone tuning near the IC receiver side to bring skew <= 10..25 mil.",
                        )

    # --- Gate P7: SMT Optical Fiducials (MARK) & Bottom Silkscreen Mirror ---
    ic_count = sum(1 for d in pcb.components if d.upper().startswith("U"))
    if len(pcb.components) >= 15 and ic_count >= 1:
        marks = [d for d in pcb.components if d.upper().startswith("MARK") or "MARK" in pcb.components[d].footprint_name.upper()]
        if len(marks) < 3:
            bx1, by1, bx2, by2 = pcb.board_bbox
            add_finding(
                "P7_MISSING_FIDUCIALS",
                "warning",
                f"MARK count={len(marks)}",
                bx1 + 80.0,
                by2 - 80.0,
                f"Board has {len(pcb.components)} parts ({ic_count} ICs) but only {len(marks)} optical fiducial(s) (< 3 MARK points).",
                "Add 3..4 non-symmetric 'Mark-Point-1mm' fiducials on schematic (AddIntoBom=false, NC) and sync to PCB corners.",
            )

    unmirrored_bot = [s for s in pcb.silk_texts if s.layer_id == 4 and not s.mirror and s.text.strip()]
    if unmirrored_bot:
        s0 = unmirrored_bot[0]
        add_finding(
            "P7_BOTTOM_SILK_UNMIRRORED",
            "warning",
            f"STRING '{s0.text[:16]}'",
            s0.x,
            s0.y,
            f"Found {len(unmirrored_bot)} bottom-layer silkscreen string(s) with mirror=false (will print backwards!).",
            "Set mirror=true on all Bottom Silkscreen (layerId=4) text primitives.",
        )

    # --- Gate P8: Exposed Thermal Pad (EP) Missing GND Thermal Vias ---
    gnd_vias = [v for v in (*pcb.vias, *pcb.footprint_vias) if v.net.upper() in {"GND", "PGND", "AGND"}]
    for des, comp in pcb.components.items():
        if not des.upper().startswith("U"):
            continue
        for pad in comp.pads:
            if pad.hole_d == 0 and pad.net.upper() in {"GND", "PGND"} and pad.width >= 75.0 and pad.height >= 75.0:
                halo = 75.0 if max(pad.width, pad.height) >= 250.0 else 25.0
                rx1, ry1 = pad.x - pad.width / 2.0 - halo, pad.y - pad.height / 2.0 - halo
                rx2, ry2 = pad.x + pad.width / 2.0 + halo, pad.y + pad.height / 2.0 + halo
                ep_vias = [v for v in gnd_vias if rx1 <= v.x <= rx2 and ry1 <= v.y <= ry2]
                if not ep_vias:
                    add_finding(
                        "P8_MISSING_EP_THERMAL_VIAS",
                        "warning",
                        f"{des}.EP({pad.num})",
                        pad.x,
                        pad.y,
                        f"Power/QFN IC '{des}' exposed ground pad ({pad.width:.0f}x{pad.height:.0f} mil) has 0 thermal vias.",
                        "Add a 2x2 array of 24/12 mil GND thermal vias inside/adjacent to the exposed thermal pad.",
                    )

    # --- Gate P9: High-Speed Layer-Transition Return Via & Orphan Via Stub Check ---
    hs_re = re.compile(r"(CLK|HSE|RMII|ETH_TX|ETH_RX|SPI|USB_D|4G_D|MDIO|MDC)", re.IGNORECASE)
    if is_four_plus_layer and gnd_vias:
        unpaired_hs = 0
        for v in pcb.vias:
            if not v.net or v.net.upper() in {"GND", "PGND", "AGND"} or not hs_re.search(v.net):
                continue
            # Check if this via actually transitions between L1 (1) and L4 (2)
            touches_l1 = any(
                t.layer_id == 1 and (math.hypot(t.x1 - v.x, t.y1 - v.y) < 8.0 or math.hypot(t.x2 - v.x, t.y2 - v.y) < 8.0)
                for t in tracks_by_net.get(v.net, ())
            )
            touches_l4 = any(
                t.layer_id == 2 and (math.hypot(t.x1 - v.x, t.y1 - v.y) < 8.0 or math.hypot(t.x2 - v.x, t.y2 - v.y) < 8.0)
                for t in tracks_by_net.get(v.net, ())
            )
            if touches_l1 and touches_l4:
                min_gnd_d = min(math.hypot(gv.x - v.x, gv.y - v.y) for gv in gnd_vias)
                if min_gnd_d > 220.0:
                    unpaired_hs += 1
                    if unpaired_hs <= 3:
                        add_finding(
                            "P9_MISSING_RETURN_VIA",
                            "warning",
                            f"VIA({v.net})",
                            v.x,
                            v.y,
                            f"High-speed signal via on '{v.net}' transitions L1<->L4 with nearest GND return via {min_gnd_d:.0f} mil away (> 220 mil).",
                            "Place a companion 24/12 mil GND stitch via within <= 100..150 mil so return current bridges L2_GND <-> L4_GND cleanly.",
                        )

    # --- Gate P10: Unrebuilt Copper Pours & Narrow High-Current Power Trunk Check ---
    if pcb.pours and pcb.poured_count == 0 and len(pcb.tracks) > 10:
        p0 = pcb.pours[0]
        add_finding(
            "P10_UNPOURED_COPPER_ZONES",
            "warning",
            f"{len(pcb.pours)} pour(s)",
            (p0.bbox[0] + p0.bbox[2]) / 2.0,
            (p0.bbox[1] + p0.bbox[3]) / 2.0,
            f"PCB defines {len(pcb.pours)} POUR region(s) but has 0 POURED copper polygons (zones not rebuilt yet).",
            "Open project in EasyEDA Pro (or run headless `eda.js pour`) and rebuild all copper regions (`Shift+B`) before Gerber export.",
        )

    hc_rail_re = re.compile(r"^(VPP24V|VDD24V|VIN_24V|VCC3V8)$", re.IGNORECASE)
    for net, tlist in tracks_by_net.items():
        if hc_rail_re.match(net):
            thin_trunks = [t for t in tlist if math.hypot(t.x2 - t.x1, t.y2 - t.y1) > 120.0 and t.width < 15.0]
            if thin_trunks:
                t0 = thin_trunks[0]
                add_finding(
                    "P10_THIN_POWER_TRUNK",
                    "warning",
                    f"{net} ({t0.width:.1f} mil)",
                    (t0.x1 + t0.x2) / 2.0,
                    (t0.y1 + t0.y2) / 2.0,
                    f"High-current rail '{net}' has long trunk segment ({math.hypot(t0.x2 - t0.x1, t0.y2 - t0.y1):.0f} mil) routed at {t0.width:.1f} mil (< 15 mil).",
                    "Widen 24V / 3.8V 2A+ power trunks to >= 24..40 mil (or pour dedicated copper polygon).",
                )

    # --- Gate P11: Via Drill-Wall & Inner-Plane Anti-Pad 'Swiss-Cheese' Slot Check (`v3.9`) ---
    from .signoff_engine import audit_via_wall_antipad_slots

    via_wall_rep = audit_via_wall_antipad_slots(pcb)
    for dwe in via_wall_rep["drill_wall_errors"][:5]:
        add_finding(
            "P11_VIA_DRILL_WALL",
            "error",
            f"VIAs {' / '.join(dwe['nets'])} ({dwe['wall_mm']:.3f}mm)",
            float(dwe["x"]),
            float(dwe["y"]),
            (
                f"Different-net vias ({dwe['nets'][0]} <-> {dwe['nets'][1]}) have hole-to-hole drill wall "
                f"{dwe['wall_mil']:.1f} mil ({dwe['wall_mm']:.3f} mm < 0.254 mm JLCPCB floor)."
            ),
            "Spread adjacent different-net vias so hole-to-hole wall >= 10 mil (0.254 mm), ideally >= 16 mil.",
        )
    for sw in via_wall_rep["antipad_slot_warnings"][:4]:
        add_finding(
            "P11_VIA_WALL_ANTIPAD_SLOT",
            "warning",
            f"{sw['via_count']} vias ({sw['span_mm']:.2f}mm slot)",
            float(sw["x"]),
            float(sw["y"]),
            (
                f"{sw['via_count']} closely spaced signal vias ({', '.join(sw['nets'][:4])}) merge inner-plane "
                f"anti-pads into a {sw['span_mil']:.0f} mil ({sw['span_mm']:.2f} mm) continuous slot."
            ),
            "Stagger dense parallel via rows into 2 zig-zag ranks (center-to-center >= 45 mil) so inner copper bridges cleanly.",
        )

    # --- Gate P0: Unrouted Net / Open Airwire Hard Gate (`v2.0.0`) ---
    unrouted_info = compute_unrouted_nets(pcb)
    # Enforce on routed boards (where tracks/pours exist beyond minor pre-route crystal stubs)
    routed_board_signal = len(pcb.tracks) > 20 or len(pcb.pours) > 0
    if routed_board_signal and unrouted_info["unrouted_net_count"] > 0:
        for udet in unrouted_info["details"][:15]:
            add_finding(
                "P0_UNROUTED_NET",
                "error",
                udet["net"],
                float(udet["x"]),
                float(udet["y"]),
                (
                    f"Net '{udet['net']}' ({udet['pad_count']} pads) has {udet['islands']} disconnected copper island(s) "
                    f"(tracks={udet['tracks']}, pours={udet['pours']}) — real unrouted airwire!"
                ),
                "Run `agent-eda pcb-route --engine hybrid` (or fix congested placement) until unrouted_nets == 0.",
            )

    errors = [f for f in findings if f["severity"] == "error"]
    warnings = [f for f in findings if f["severity"] == "warning"]
    bx1, by1, bx2, by2 = pcb.board_bbox

    from .pcb_macros import score_pcb_layout

    return {
        "passed": len(errors) == 0,
        "pcb_title": pcb.title,
        "layout_score": score_pcb_layout(pcb),
        "summary": {
            "board_size_mil": [round(bx2 - bx1, 1), round(by2 - by1, 1)],
            "board_size_mm": [round((bx2 - bx1) * 0.0254, 2), round((by2 - by1) * 0.0254, 2)],
            "copper_layers": sorted(copper_layers),
            "components": len(pcb.components),
            "nets": len(pcb.nets),
            "multi_pad_nets": unrouted_info["multi_pad_nets"],
            "unrouted_nets": unrouted_info["unrouted_net_count"],
            "unrouted_net_names": unrouted_info["unrouted_nets"][:50],
            "zero_track_nets": unrouted_info["zero_track_nets"][:50],
            "tracks": len(pcb.tracks),
            "vias": len(pcb.vias),
            "pours": len(pcb.pours),
            "poured_polygons": pcb.poured_count,
            "hv_nets_detected": sorted(hv_nets),
            "error_count": len(errors),
            "warning_count": len(warnings),
        },
        "findings": findings,
    }


def render_pcb_audit_svg(pcb: ParsedPcb, report: dict[str, Any]) -> str:
    """Render a standalone high-contrast PCB SVG with numbered Red-Circle callouts & fix legend."""
    bx1, by1, bx2, by2 = pcb.board_bbox
    bw = max(bx2 - bx1, 400.0)
    bh = max(by2 - by1, 300.0)
    pad_margin = max(bw, bh) * 0.06
    vx1, vy1 = bx1 - pad_margin, by1 - pad_margin
    vw, vh = bw + 2 * pad_margin, bh + 2 * pad_margin

    canvas_w = 1280
    board_h_px = int(canvas_w * (vh / vw))
    board_h_px = max(480, min(980, board_h_px))
    scale = min((canvas_w - 80) / vw, (board_h_px - 80) / vh)
    ox = (canvas_w - vw * scale) / 2.0
    oy = (board_h_px - vh * scale) / 2.0

    def tx(x: float) -> float:
        return ox + (x - vx1) * scale

    def ty(y: float) -> float:
        # EasyEDA PCB Y grows upward; SVG Y grows downward
        return oy + (vy1 + vh - y) * scale

    findings: list[dict[str, Any]] = report.get("findings") or []
    legend_row_h = 28
    header_h = 64
    legend_h = max(90, 56 + len(findings) * legend_row_h)
    total_h = header_h + board_h_px + legend_h

    svg: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{canvas_w}" height="{total_h}" viewBox="0 0 {canvas_w} {total_h}">',
        '<rect width="100%" height="100%" fill="#0B1319"/>',
    ]

    # Top Title Bar
    status_color = "#10B981" if report["passed"] else "#EF4444"
    status_txt = "PASS (0 ERRORS)" if report["passed"] else f"ACTION REQUIRED ({report['summary']['error_count']}E / {report['summary']['warning_count']}W)"
    sm = report["summary"]
    svg.append(f'<rect x="0" y="0" width="{canvas_w}" height="{header_h}" fill="#111D27"/>')
    svg.append(
        f'<text x="24" y="28" fill="#F8FAFC" font-family="Segoe UI, sans-serif" font-size="18" font-weight="bold">'
        f'agent-eda-flow PCB Audit Map — {html.escape(pcb.title)} ({sm["board_size_mm"][0]}×{sm["board_size_mm"][1]} mm)</text>'
    )
    svg.append(
        f'<text x="24" y="50" fill="#94A3B8" font-family="Consolas, monospace" font-size="13">'
        f'Components: {sm["components"]} | Nets: {sm["nets"]} | Tracks: {sm["tracks"]} | Vias: {sm["vias"]} | Layers: {sm["copper_layers"]}</text>'
    )
    svg.append(
        f'<rect x="{canvas_w - 280}" y="14" width="256" height="34" rx="6" fill="{status_color}" fill-opacity="0.18" stroke="{status_color}" stroke-width="1.5"/>'
    )
    svg.append(
        f'<text x="{canvas_w - 152}" y="36" text-anchor="middle" fill="{status_color}" font-family="Consolas, monospace" font-size="14" font-weight="bold">{status_txt}</text>'
    )

    svg.append(f'<g transform="translate(0, {header_h})">')
    # Board substrate
    if len(pcb.board_outline) >= 3:
        pts_str = " ".join(f"{tx(px):.1f},{ty(py):.1f}" for px, py in pcb.board_outline)
        svg.append(f'<polygon points="{pts_str}" fill="#122B22" stroke="#34D399" stroke-width="2"/>')
    else:
        svg.append(
            f'<rect x="{tx(bx1):.1f}" y="{ty(by2):.1f}" width="{bw * scale:.1f}" height="{bh * scale:.1f}" fill="#122B22" stroke="#34D399" stroke-width="2"/>'
        )

    # Cutouts / Slots
    for cx1, cy1, cx2, cy2 in pcb.cutouts:
        svg.append(
            f'<rect x="{tx(cx1):.1f}" y="{ty(cy2):.1f}" width="{max(2.0, (cx2 - cx1) * scale):.1f}" height="{max(2.0, (cy2 - cy1) * scale):.1f}" fill="#0B1319" stroke="#F59E0B" stroke-width="1" stroke-dasharray="3,2"/>'
        )

    # Tracks (cap visual stroke width for clean readability)
    for t in pcb.tracks:
        col = "#991B1B" if t.layer_id == 1 else ("#1E40AF" if t.layer_id == 2 else "#A855F7")
        sw = max(0.8, min(4.5, t.width * scale))
        svg.append(
            f'<line x1="{tx(t.x1):.1f}" y1="{ty(t.y1):.1f}" x2="{tx(t.x2):.1f}" y2="{ty(t.y2):.1f}" stroke="{col}" stroke-width="{sw:.1f}" stroke-linecap="round" stroke-opacity="0.72"/>'
        )

    # Component courtyards + pads
    for des, comp in pcb.components.items():
        cx1, cy1, cx2, cy2 = comp.bbox
        svg.append(
            f'<rect x="{tx(cx1):.1f}" y="{ty(cy2):.1f}" width="{max(2.0, (cx2 - cx1) * scale):.1f}" height="{max(2.0, (cy2 - cy1) * scale):.1f}" fill="none" stroke="#475569" stroke-width="0.8" stroke-opacity="0.65"/>'
        )
        for pad in comp.pads:
            pw = max(1.5, pad.width * scale)
            ph = max(1.5, pad.height * scale)
            pcol = "#D97706" if pad.layer_id == 12 else ("#DC2626" if pad.layer_id == 1 else "#2563EB")
            svg.append(
                f'<rect x="{tx(pad.x) - pw / 2:.1f}" y="{ty(pad.y) - ph / 2:.1f}" width="{pw:.1f}" height="{ph:.1f}" fill="{pcol}" fill-opacity="0.82"/>'
            )
        if max(cx2 - cx1, cy2 - cy1) * scale >= 18.0:
            svg.append(
                f'<text x="{tx(comp.x):.1f}" y="{ty(comp.y) + 3:.1f}" text-anchor="middle" fill="#CBD5E1" font-family="Consolas, monospace" font-size="9">{html.escape(des)}</text>'
            )

    # Vias
    for v in pcb.vias:
        vr = max(1.2, (v.via_d / 2.0) * scale)
        svg.append(f'<circle cx="{tx(v.x):.1f}" cy="{ty(v.y):.1f}" r="{vr:.1f}" fill="#CA8A04" fill-opacity="0.8"/>')

    # Numbered Red/Amber Callout Circles!
    for idx, f in enumerate(findings, start=1):
        fx, fy = tx(float(f["x"])), ty(float(f["y"]))
        col = "#FF2E2E" if f["severity"] == "error" else "#F59E0B"
        svg.append(f'<circle cx="{fx:.1f}" cy="{fy:.1f}" r="22" fill="{col}" fill-opacity="0.18" stroke="{col}" stroke-width="2.5"/>')
        svg.append(f'<circle cx="{fx:.1f}" cy="{fy:.1f}" r="9" fill="none" stroke="{col}" stroke-width="1.5" stroke-dasharray="3,2"/>')
        bx = min(canvas_w - 24.0, max(24.0, fx + 20.0))
        by = max(22.0, fy - 20.0)
        svg.append(f'<line x1="{fx + 14:.1f}" y1="{fy - 14:.1f}" x2="{bx:.1f}" y2="{by:.1f}" stroke="{col}" stroke-width="2"/>')
        svg.append(f'<circle cx="{bx:.1f}" cy="{by:.1f}" r="11" fill="{col}" stroke="#FFFFFF" stroke-width="1.5"/>')
        svg.append(
            f'<text x="{bx:.1f}" y="{by + 4:.1f}" text-anchor="middle" fill="#FFFFFF" font-family="Consolas, monospace" font-size="11" font-weight="bold">{idx}</text>'
        )

    svg.append("</g>")

    # Bottom Diagnostic Legend Table
    ly0 = header_h + board_h_px
    svg.append(f'<rect x="0" y="{ly0}" width="{canvas_w}" height="{legend_h}" fill="#0F172A"/>')
    svg.append(
        f'<text x="24" y="{ly0 + 26}" fill="#E2E8F0" font-family="Segoe UI, sans-serif" font-size="14" font-weight="bold">'
        f'Diagnostic Callout Findings ({len(findings)} item(s))</text>'
    )
    if not findings:
        svg.append(
            f'<text x="24" y="{ly0 + 54}" fill="#34D399" font-family="Consolas, monospace" font-size="13">'
            f'All 10 industrial EMC, 220VAC creepage, JLCPCB free-via &amp; SMT solder-dam gates passed cleanly.</text>'
        )
    else:
        for idx, f in enumerate(findings, start=1):
            ry = ly0 + 50 + (idx - 1) * legend_row_h
            col = "#FF4D4D" if f["severity"] == "error" else "#FBBF24"
            line_txt = f"[{idx}] [{f['severity'].upper()}] {f['gate']} @ ({f['x']}, {f['y']}) mil | {f['item']}: {f['msg']}"
            svg.append(
                f'<text x="24" y="{ry}" fill="{col}" font-family="Consolas, monospace" font-size="12">{html.escape(line_txt[:158])}</text>'
            )

    svg.append("</svg>")
    return "\n".join(svg)


def audit_pcb_file(project_path: Path, pcb_title: str | None = None, svg_out: Path | None = None) -> dict[str, Any]:
    """High-level entry point: load `.eprj3` / `.epro2` / `.epcb2`, run PCB audit, and optionally emit annotated SVG."""
    docs = load_project_docs(project_path)
    pcb = parse_pcb_from_docs(docs, pcb_title=pcb_title)
    report = audit_pcb_geometry(pcb)
    if svg_out is not None:
        svg_out.parent.mkdir(parents=True, exist_ok=True)
        svg_out.write_text(render_pcb_audit_svg(pcb, report), encoding="utf-8")
        report["annotated_svg"] = str(svg_out.resolve())
    return report
