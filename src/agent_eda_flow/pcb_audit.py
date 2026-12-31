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

from .eprj3_parser import (
    ParsedPcb,
    PcbPad,
    PcbTrack,
    load_project_docs,
    parse_pcb_from_docs,
    point_in_polygon,
)

HV_NET_RE = re.compile(
    r"(220V|AC_[LNAB]|_AC_[ABLN]|AC_COM|AC_NO|AC_NC|AC_LOAD|VAC|MAINS|HV_|RELAY_AC|RLY\d+_AC|"
    r"(?:^|(?:AC|MAINS|220V|HV|PWR)_)L_IN(?:$|_)|(?:^|(?:AC|MAINS|220V|HV|PWR)_)N_IN(?:$|_))",
    re.IGNORECASE,
)
LV_RELAY_SAFE_RE = re.compile(
    r"^(GND|AGND|PGND|DGND|VCC5V|VDD5V|VCC3V3|VDD3V3|VDD24V|VPP24V|ULN_|MCU_|RLY_DRV|"
    r"AUD_|AUDIO_|LINE_|AUX_|MIC_|HP_|SPK_|DAC_|ADC_|CODEC_|AIN_|AOUT_|LOUT|ROUT|INL|INR|OUTL|OUTR|I2S_|SAI\d*_)",
    re.IGNORECASE,
)
LV_COIL_OR_CONTROL_RE = re.compile(r"(_COIL\b|COIL_N\d*|FREEWHEEL|FLYBACK|RLY_DRV|RELAY\d*_EN)", re.IGNORECASE)


def is_hv_net_name(net: str) -> bool:
    """Return True when a net name denotes real AC/HV copper rather than low-voltage relay coil/driver nets."""
    if not net or LV_RELAY_SAFE_RE.search(net) or LV_COIL_OR_CONTROL_RE.search(net):
        return False
    stripped = re.sub(r"^_?(?:RELAY|RLY)_[A-Z0-9_]*?ULN\d+_\d+_", "", net, flags=re.IGNORECASE)
    return bool(HV_NET_RE.search(stripped))


# Galvanically isolated domain nets (e.g. GND_ISO_CAN, ISO_5V_485, GNDI1, CAN_H_ISO, VISO_5V)
# Explicitly uses delimiter boundaries so SPI_MISO / ISO1042_TXD are never falsely flagged.
ISO_DOMAIN_NET_RE = re.compile(
    r"(?:^|_)(?:GNDI\d*|GND_?ISO(?:\w*)?|V_?ISO(?:\w*)?|VCC_?ISO(?:\w*)?|VDD_?ISO(?:\w*)?|ISO(?:\d{1,2})?(?:_|$))",
    re.IGNORECASE,
)
_ISO_BUS_TAG_RE = re.compile(
    r"(?:^|_)(CANFD|CAN\d*|RS485|485\d*|RS232|232\d*|ETH\d*|POE|SPI\d*|UART\d*|I2C\d*|ADC\d*|DAC\d*|CH\d+)(?:_|$)",
    re.IGNORECASE,
)
_ISO_NUM_TAG_RE = re.compile(r"(?:^|_)(?:ISO|GNDI)(\d{1,2})(?:_|$)", re.IGNORECASE)
_ISO_GENERIC_TOKENS = frozenset(
    {
        "GND", "GNDI", "ISO", "VCC", "VDD", "VISO", "V", "PWR", "POWER",
        "5V", "5V0", "3V3", "3P3", "12V", "24V", "1V8", "2V5", "1V2",
        "H", "L", "A", "B", "P", "N", "TX", "RX", "TXD", "RXD", "DE", "RE",
        "BUS", "OUT", "IN", "POS", "NEG", "PLUS", "MINUS",
    }
)
_PRIMARY_GND_NETS = frozenset({"GND", "DGND", "PGND", "VSS", "DVSS"})
_ANALOG_GND_NETS = frozenset({"AGND", "GNDA", "VSSA", "AVSS"})


def classify_isolated_domain(net: str) -> str | None:
    """Return canonical isolated domain label (e.g. `ISO_CAN`, `ISO_485`, `ISO1`, `ISO`) or None."""
    n = (net or "").strip()
    if not n or not ISO_DOMAIN_NET_RE.search(n):
        return None
    u = n.upper()
    m_bus = _ISO_BUS_TAG_RE.search(u)
    if m_bus:
        tag = m_bus.group(1)
        if tag.startswith("RS485"):
            tag = "485"
        elif tag.startswith("RS232"):
            tag = "232"
        elif tag.startswith("CANFD"):
            tag = "CAN"
        return f"ISO_{tag}"
    m_num = _ISO_NUM_TAG_RE.search(u)
    if m_num:
        return f"ISO{m_num.group(1)}"
    for tok in re.split(r"[_\-\s]+", u):
        if tok and tok not in _ISO_GENERIC_TOKENS and not re.fullmatch(r"\d+(?:V\d*)?", tok):
            if tok.startswith("GNDI") and len(tok) > 4:
                return f"ISO_{tok[4:]}"
            return f"ISO_{tok}"
    return "ISO"


def detect_isolated_domains(pcb: ParsedPcb) -> dict[str, set[str]]:
    """Group all detected galvanically isolated nets by canonical isolation domain."""
    all_nets: set[str] = set(pcb.nets)
    for comp in pcb.components.values():
        for p in comp.pads:
            if p.net:
                all_nets.add(p.net)
    for t in pcb.tracks:
        if t.net:
            all_nets.add(t.net)
    for v in (*pcb.vias, *pcb.footprint_vias):
        if v.net:
            all_nets.add(v.net)
    for pr in (*pcb.pours, *getattr(pcb, "fills", ())):
        if pr.net:
            all_nets.add(pr.net)

    domains: dict[str, set[str]] = {}
    for net in all_nets:
        dom = classify_isolated_domain(net)
        if dom is not None:
            domains.setdefault(dom, set()).add(net)

    # Secondary propagation 1: merge isolated sub-domains that share a pure non-barrier
    # isolated component (e.g., an isolated RS-485/CAN transceiver powered by `5V_ISO`/`GND_ISO`
    # while driving `RS485_*_ISO`/`CAN_*_ISO` — all share the same galvanic island, whereas truly
    # separate islands with independent `GND_ISO_CAN` vs `GND_ISO_485` have no shared non-barrier IC).
    # Then propagate unlabeled field-side bus nets on single-domain pure-isolated components.
    if domains:
        iso_net_map: dict[str, str] = {n.upper(): dom for dom, ns in domains.items() for n in ns}
        _primary_seed_re = re.compile(
            r"^(?:GND|DGND|PGND|VSS|DVSS|AGND|GNDA|VSSA|AVSS|V(?:CC|DD|BUS|BAT|IN|PP|OUT)\w*|MCU_\w*|"
            r"\+?\d+V\d*(?:_(?:SYS|MAIN|PRI|IN|OUT|BUCK|LDO|REG|MCU|DIG|ANA))?)$",
            re.IGNORECASE,
        )
        _barrier_part_re = re.compile(
            r"(?:ISO77|ISO1042|ISO67|ADUM|SI86|CA-?IS|NSI8|EL357|PC817|TLP\d|B0505|B1205|SN6501|OPTO|XFMR)",
            re.IGNORECASE,
        )

        # Union-Find merge for isolated tags sharing a non-barrier, zero-primary-seed component
        dom_parent: dict[str, str] = {d: d for d in domains}

        def _uf_find(d: str) -> str:
            while dom_parent[d] != d:
                dom_parent[d] = dom_parent[dom_parent[d]]
                d = dom_parent[d]
            return d

        def _uf_union(a: str, b: str) -> None:
            ra, rb = _uf_find(a), _uf_find(b)
            if ra == rb:
                return
            if ra == "ISO":
                dom_parent[rb] = ra
            elif rb == "ISO":
                dom_parent[ra] = rb
            elif ra < rb:
                dom_parent[rb] = ra
            else:
                dom_parent[ra] = rb

        for comp in pcb.components.values():
            comp_nets = [p.net for p in comp.pads if p.net]
            if not comp_nets:
                continue
            touched_iso = sorted({iso_net_map[n.upper()] for n in comp_nets if n.upper() in iso_net_map})
            if len(touched_iso) < 2:
                continue
            has_primary_seed = any(
                n.upper() not in iso_net_map and bool(_primary_seed_re.match(n.strip()))
                for n in comp_nets
            )
            if has_primary_seed:
                continue
            part_hint = " ".join(
                str(getattr(comp, k, "") or "") for k in ("mpn", "value", "footprint_name", "designator")
            )
            if _barrier_part_re.search(part_hint):
                continue
            base_d = touched_iso[0]
            for other_d in touched_iso[1:]:
                _uf_union(base_d, other_d)

        merged_domains: dict[str, set[str]] = {}
        for dom, ns in domains.items():
            merged_domains.setdefault(_uf_find(dom), set()).update(ns)
        domains = merged_domains
        iso_net_map = {n.upper(): dom for dom, ns in domains.items() for n in ns}

        changed_dom = True
        while changed_dom:
            changed_dom = False
            for comp in pcb.components.values():
                comp_nets = [p.net for p in comp.pads if p.net]
                if not comp_nets:
                    continue
                touched_iso = {iso_net_map[n.upper()] for n in comp_nets if n.upper() in iso_net_map}
                if len(touched_iso) != 1:
                    continue
                dom = next(iter(touched_iso))
                has_primary_seed = any(
                    n.upper() not in iso_net_map and bool(_primary_seed_re.match(n.strip()))
                    for n in comp_nets
                )
                if has_primary_seed:
                    continue
                for n in comp_nets:
                    nu = n.upper()
                    if nu not in iso_net_map:
                        domains[dom].add(n)
                        iso_net_map[nu] = dom
                        changed_dom = True

    # Secondary propagation 2: a field-side signal net (e.g. `RS485_A_BUS` or anonymous `$1N24`
    # on isolated terminal blocks/TVS/chokes) whose pads ALL sit strictly inside a single
    # isolated domain's pour polygon(s) physically belongs to that isolated domain, not PRIMARY.
    if domains:
        iso_net_lookup: dict[str, str] = {n.upper(): dom for dom, ns in domains.items() for n in ns}
        iso_pours_by_dom: dict[str, list[list[tuple[float, float]]]] = {}
        for pr in (*pcb.pours, *getattr(pcb, "fills", ())):
            dom = iso_net_lookup.get((pr.net or "").strip().upper()) or classify_isolated_domain(pr.net)
            if dom is not None and dom in domains:
                ppoly = _pour_polygon_or_rect(pr)
                if ppoly:
                    iso_pours_by_dom.setdefault(dom, []).append(ppoly)
        if iso_pours_by_dom:
            pads_by_net_iso: dict[str, list[tuple[float, float]]] = {}
            for comp in pcb.components.values():
                for p in comp.pads:
                    if p.net:
                        pads_by_net_iso.setdefault(p.net, []).append((p.x, p.y))
            already_assigned = {n.upper() for ns in domains.values() for n in ns}
            for net, pts in pads_by_net_iso.items():
                nu = net.upper()
                if nu in already_assigned or nu in _PRIMARY_GND_NETS or nu in _ANALOG_GND_NETS:
                    continue
                if not pts:
                    continue
                matched_dom: str | None = None
                for dom, polys in iso_pours_by_dom.items():
                    if all(any(point_in_polygon(px, py, poly) for poly in polys) for px, py in pts):
                        matched_dom = dom
                        break
                if matched_dom is not None:
                    domains[matched_dom].add(net)
                    already_assigned.add(nu)
    return domains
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


def _bbox_gap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    dx = max(a[0] - b[2], b[0] - a[2], 0.0)
    dy = max(a[1] - b[3], b[1] - a[3], 0.0)
    return math.hypot(dx, dy)


def _orient2d(ax: float, ay: float, bx: float, by: float, cx: float, cy: float) -> float:
    return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)


def _segs_intersect(
    ax: float, ay: float, bx: float, by: float, cx: float, cy: float, dx: float, dy: float
) -> bool:
    if max(ax, bx) < min(cx, dx) or max(cx, dx) < min(ax, bx) or max(ay, by) < min(cy, dy) or max(cy, dy) < min(ay, by):
        return False
    o1 = _orient2d(ax, ay, bx, by, cx, cy)
    o2 = _orient2d(ax, ay, bx, by, dx, dy)
    o3 = _orient2d(cx, cy, dx, dy, ax, ay)
    o4 = _orient2d(cx, cy, dx, dy, bx, by)
    if (o1 > 0.0 and o2 < 0.0 or o1 < 0.0 and o2 > 0.0) and (o3 > 0.0 and o4 < 0.0 or o3 < 0.0 and o4 > 0.0):
        return True
    return (
        _seg_point_dist(ax, ay, bx, by, cx, cy) <= 1e-6
        or _seg_point_dist(ax, ay, bx, by, dx, dy) <= 1e-6
        or _seg_point_dist(cx, cy, dx, dy, ax, ay) <= 1e-6
        or _seg_point_dist(cx, cy, dx, dy, bx, by) <= 1e-6
    )


def _seg_seg_dist(
    ax: float, ay: float, bx: float, by: float, cx: float, cy: float, dx: float, dy: float
) -> float:
    if _segs_intersect(ax, ay, bx, by, cx, cy, dx, dy):
        return 0.0
    return min(
        _seg_point_dist(ax, ay, bx, by, cx, cy),
        _seg_point_dist(ax, ay, bx, by, dx, dy),
        _seg_point_dist(cx, cy, dx, dy, ax, ay),
        _seg_point_dist(cx, cy, dx, dy, bx, by),
    )


def _poly_edges(poly: list[tuple[float, float]]) -> list[tuple[float, float, float, float]]:
    n = len(poly)
    if n < 3:
        return []
    return [(poly[i][0], poly[i][1], poly[(i + 1) % n][0], poly[(i + 1) % n][1]) for i in range(n)]


def _poly_point_dist(poly: list[tuple[float, float]], px: float, py: float) -> float:
    if len(poly) < 3:
        return 999999.0
    if point_in_polygon(px, py, poly):
        return 0.0
    return min(_seg_point_dist(ax, ay, bx, by, px, py) for ax, ay, bx, by in _poly_edges(poly))


def _poly_seg_dist(poly: list[tuple[float, float]], x1: float, y1: float, x2: float, y2: float) -> float:
    if len(poly) < 3:
        return 999999.0
    if point_in_polygon(x1, y1, poly) or point_in_polygon(x2, y2, poly):
        return 0.0
    return min(_seg_seg_dist(ax, ay, bx, by, x1, y1, x2, y2) for ax, ay, bx, by in _poly_edges(poly))


def _poly_poly_dist(poly_a: list[tuple[float, float]], poly_b: list[tuple[float, float]]) -> float:
    if len(poly_a) < 3 or len(poly_b) < 3:
        return 999999.0
    if point_in_polygon(poly_a[0][0], poly_a[0][1], poly_b) or point_in_polygon(poly_b[0][0], poly_b[0][1], poly_a):
        return 0.0
    ea = _poly_edges(poly_a)
    eb = _poly_edges(poly_b)
    best = 999999.0
    for ax, ay, bx, by in ea:
        for cx, cy, dx, dy in eb:
            d = _seg_seg_dist(ax, ay, bx, by, cx, cy, dx, dy)
            if d < best:
                best = d
                if best <= 1e-6:
                    return 0.0
    return best


def _pour_polygon_or_rect(pr: Any) -> list[tuple[float, float]]:
    poly = getattr(pr, "polygon", None)
    if poly and len(poly) >= 3:
        return list(poly)
    bx1, by1, bx2, by2 = pr.bbox
    if bx2 > bx1 and by2 > by1:
        return [(bx1, by1), (bx2, by1), (bx2, by2), (bx1, by2)]
    return []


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
    # EasyEDA Pro treats PCB net names case-insensitively (e.g. `VCC_3V3_mipi0` == `VCC_3V3_MIPI0`).
    pads_by_key: dict[str, list[PcbPad]] = {}
    display_name_by_key: dict[str, str] = {}
    for comp in pcb.components.values():
        for pad in comp.pads:
            net = (pad.net or "").strip()
            if net and not nc_re.match(net):
                key = net.upper()
                pads_by_key.setdefault(key, []).append(pad)
                display_name_by_key.setdefault(key, net)

    tracks_by_net: dict[str, list[PcbTrack]] = {}
    for t in pcb.tracks:
        net = (t.net or "").strip()
        if net:
            tracks_by_net.setdefault(net.upper(), []).append(t)

    vias_by_net: dict[str, list[tuple[float, float, float]]] = {}
    for v in pcb.vias:
        net = (v.net or "").strip()
        if net:
            vias_by_net.setdefault(net.upper(), []).append((v.x, v.y, max(v.via_d, v.hole_d) / 2.0))
    for fv in pcb.footprint_vias:
        net = (fv.net or "").strip()
        if net:
            vias_by_net.setdefault(net.upper(), []).append((fv.x, fv.y, max(fv.via_d, fv.hole_d) / 2.0))

    pours_by_net: dict[str, list[Any]] = {}
    all_pours_by_layer: dict[int, list[Any]] = {}
    for pr in pcb.pours:
        net = (pr.net or "").strip()
        if net:
            pours_by_net.setdefault(net.upper(), []).append(pr)
            all_pours_by_layer.setdefault(pr.layer_id, []).append(pr)
    for fl in getattr(pcb, "fills", ()):
        net = (fl.net or "").strip()
        if net:
            pours_by_net.setdefault(net.upper(), []).append(fl)
            all_pours_by_layer.setdefault(fl.layer_id, []).append(fl)

    def _pt_in_pour_effective(px: float, py: float, pr_obj: Any, net_key_u: str) -> bool:
        bx1, by1, bx2, by2 = pr_obj.bbox
        if not (bx1 - 5.0 <= px <= bx2 + 5.0 and by1 - 5.0 <= py <= by2 + 5.0):
            return False
        poly = getattr(pr_obj, "polygon", None)
        if poly and len(poly) >= 3 and not point_in_polygon(px, py, poly, eps=5.0):
            return False
        # Respect same-layer multi-rail split-plane pour priority (`other.order < pr.order` carves out `pr`)
        pr_ord = int(getattr(pr_obj, "order", 0))
        for other in all_pours_by_layer.get(pr_obj.layer_id, ()):
            if other is pr_obj or (other.net or "").strip().upper() == net_key_u:
                continue
            if int(getattr(other, "order", 0)) < pr_ord:
                obx1, oby1, obx2, oby2 = other.bbox
                if obx1 <= px <= obx2 and oby1 <= py <= oby2:
                    opoly = getattr(other, "polygon", None)
                    if not opoly or len(opoly) < 3 or point_in_polygon(px, py, opoly, eps=-1.0):
                        return False
        return True

    zero_track_nets: list[str] = []
    unrouted_nets: list[str] = []
    unrouted_details: list[dict[str, Any]] = []
    multi_pad_nets = 0

    for net_key, pads in sorted(pads_by_key.items()):
        net = display_name_by_key[net_key]
        if len(pads) < 2:
            continue
        multi_pad_nets += 1
        tlist = tracks_by_net.get(net_key, [])
        vlist = vias_by_net.get(net_key, [])
        prlist = pours_by_net.get(net_key, [])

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

        # 1. Pour connectivity (exact polygon + same-layer priority-order carve-out on matching layer)
        if prlist:
            for pi, pr in enumerate(prlist):
                pnode = pour_off + pi
                plid = pr.layer_id
                for i, p in enumerate(pads):
                    if (p.layer_id == plid or p.layer_id == 12) and _pt_in_pour_effective(p.x, p.y, pr, net_key):
                        _union(i, pnode)
                for vi, (vx, vy, _vr) in enumerate(vlist):
                    if _pt_in_pour_effective(vx, vy, pr, net_key):
                        _union(via_off + vi, pnode)
                for ti, t in enumerate(tlist):
                    if t.layer_id == plid and (
                        _pt_in_pour_effective(t.x1, t.y1, pr, net_key)
                        or _pt_in_pour_effective(t.x2, t.y2, pr, net_key)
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


_P17_MICRO_DOT_AREA_SQ_MIL = 30.0
_D003_PAD_MSG_RE = re.compile(r"^pad\s+([A-Za-z0-9_]+)\.([A-Za-z0-9_+-]+)\b", re.IGNORECASE)
_MECH_OR_GND_NET_RE = re.compile(
    r"^(?:|NC|N/C|GND|AGND|PGND|DGND|VSS|VSSA|AVSS|DVSS|CHASSIS_GND|EARTH|SHIELD|FG|PE)$",
    re.IGNORECASE,
)


def _classify_p17_poured_islands(
    pcb: ParsedPcb,
    *,
    micro_dot_area_sq_mil: float = _P17_MICRO_DOT_AREA_SQ_MIL,
) -> dict[str, Any]:
    """Classify rebuilt `POURED` islands for Gate P17, separating `< 30 mil^2` boolean micro-dots from real islands."""
    thresh = max(0.0, float(micro_dot_area_sq_mil))
    all_vias = [*pcb.vias, *pcb.footprint_vias]
    all_pads = [p for c in pcb.components.values() for p in c.pads]

    by_layer: dict[str, dict[str, Any]] = {}
    unstitched_samples: list[dict[str, Any]] = []
    filled_total = 0
    dead_total = 0
    unstitched_total = 0
    tiny_slivers_total = 0
    micro_dots_ignored = 0

    for isl in getattr(pcb, "poured_islands", ()):
        lid = int(isl.layer_id)
        net_u = (isl.net or "").strip().upper()
        key = f"L{lid}_{isl.pour_name}"
        rec = by_layer.setdefault(
            key,
            {
                "layer_id": lid,
                "pour_name": isl.pour_name,
                "net": isl.net,
                "filled_islands": 0,
                "dead_islands": 0,
                "unstitched_zero_via": 0,
                "tiny_slivers": 0,
                "micro_dots_ignored": 0,
            },
        )
        area_sq = float(isl.area_sq_mil)
        if area_sq < thresh:
            rec["micro_dots_ignored"] += 1
            micro_dots_ignored += 1
            continue

        rec["filled_islands"] += 1
        filled_total += 1
        ix1, iy1, ix2, iy2 = isl.bbox
        w_mil, h_mil = float(isl.width_mil), float(isl.height_mil)
        if min(w_mil, h_mil) < 20.0 or max(w_mil, h_mil) < 80.0:
            rec["tiny_slivers"] += 1
            tiny_slivers_total += 1

        v_in = 0
        for v in all_vias:
            if (v.net or "").strip().upper() != net_u:
                continue
            if ix1 - 12.0 <= v.x <= ix2 + 12.0 and iy1 - 12.0 <= v.y <= iy2 + 12.0:
                if len(isl.polygon) < 3 or point_in_polygon(v.x, v.y, isl.polygon, eps=12.0):
                    v_in += 1

        p_in = 0
        tht_in = 0
        for p in all_pads:
            if (p.net or "").strip().upper() != net_u or p.layer_id not in {lid, 12}:
                continue
            hw_p = 0.5 * float(getattr(p, "width", 0.0) or 0.0)
            hh_p = 0.5 * float(getattr(p, "height", 0.0) or 0.0)
            if (
                p.x + hw_p >= ix1 - 12.0
                and p.x - hw_p <= ix2 + 12.0
                and p.y + hh_p >= iy1 - 12.0
                and p.y - hh_p <= iy2 + 12.0
            ):
                p_in += 1
                if p.layer_id == 12:
                    tht_in += 1

        t_in = 0
        for tr in pcb.tracks:
            if tr.layer_id != lid or (tr.net or "").strip().upper() != net_u:
                continue
            if (ix1 - 12.0 <= tr.x1 <= ix2 + 12.0 and iy1 - 12.0 <= tr.y1 <= iy2 + 12.0) or (
                ix1 - 12.0 <= tr.x2 <= ix2 + 12.0 and iy1 - 12.0 <= tr.y2 <= iy2 + 12.0
            ):
                t_in += 1

        # Outer-layer non-GND local high-current SMD/THT power bridge pours (e.g. Buck SW node,
        # fused 24V entry) anchored directly to >= 2 same-net pads on that outer layer are intentionally
        # local copper bridges (adding a dangling via on a Buck SW node would degrade EMI).
        is_gnd_island = net_u in {"GND", "AGND", "PGND", "DGND", "VSS", "VSSA", "AVSS", "DVSS", "GND_ISO", "GNDA", "GNDD"}
        is_outer_local_power_bridge = lid in {1, 2} and (not is_gnd_island) and p_in >= 2
        if v_in == 0 and tht_in == 0 and not is_outer_local_power_bridge:
            rec["unstitched_zero_via"] += 1
            unstitched_total += 1
            is_dead = p_in == 0 and t_in == 0
            if is_dead:
                rec["dead_islands"] += 1
                dead_total += 1
            if len(unstitched_samples) < 25:
                unstitched_samples.append(
                    {
                        "layer_id": lid,
                        "net": isl.net,
                        "pour_name": isl.pour_name,
                        "x": round(0.5 * (ix1 + ix2), 1),
                        "y": round(0.5 * (iy1 + iy2), 1),
                        "w_mil": w_mil,
                        "h_mil": h_mil,
                        "area_sq_mil": area_sq,
                        "dead": is_dead,
                    }
                )

    unstitched_samples.sort(key=lambda item: (-int(item["dead"]), -float(item["area_sq_mil"])))

    gnd_names_p17 = {"GND", "AGND", "PGND", "DGND", "VSS"}
    inner_cu_p17 = (
        {int(lid) for lid in pcb.layers if 15 <= int(lid) <= 46}
        | {int(pr.layer_id) for pr in pcb.pours if 15 <= int(pr.layer_id) <= 46}
        | {int(isl.layer_id) for isl in getattr(pcb, "poured_islands", ()) if 15 <= int(isl.layer_id) <= 46}
    )
    inner_sig_track_layers_p17 = {
        int(t.layer_id)
        for t in pcb.tracks
        if 15 <= int(t.layer_id) <= 46 and (t.net or "").strip().upper() not in gnd_names_p17
    }

    findings_out: list[tuple[str, float, float, str, str]] = []
    advisories_out: list[tuple[str, float, float, str, str]] = []
    if filled_total > 0:
        for _lkey, lrec in sorted(by_layer.items()):
            n_isl = int(lrec["filled_islands"])
            if n_isl <= 0:
                continue
            lid_p17 = int(lrec["layer_id"])
            pname_p17 = str(lrec["pour_name"])
            net_p17 = str(lrec["net"])
            n_dead = int(lrec["dead_islands"])
            n_unst = int(lrec["unstitched_zero_via"])
            n_sliv = int(lrec["tiny_slivers"])

            sample_isl = next(
                (s for s in unstitched_samples if s["layer_id"] == lid_p17 and s["pour_name"] == pname_p17),
                None,
            )
            if sample_isl is not None:
                fx_i, fy_i = float(sample_isl["x"]), float(sample_isl["y"])
            else:
                first_match = next(
                    (
                        isl
                        for isl in pcb.poured_islands
                        if isl.layer_id == lid_p17 and isl.pour_name == pname_p17 and float(isl.area_sq_mil) >= thresh
                    ),
                    None,
                )
                if first_match is not None:
                    fx_i = 0.5 * (first_match.bbox[0] + first_match.bbox[2])
                    fy_i = 0.5 * (first_match.bbox[1] + first_match.bbox[3])
                else:
                    fx_i = 0.5 * (pcb.board_bbox[0] + pcb.board_bbox[2])
                    fy_i = 0.5 * (pcb.board_bbox[1] + pcb.board_bbox[3])

            reasons_p17: list[str] = []
            adv_reasons_p17: list[str] = []
            if n_dead > 0:
                reasons_p17.append(f"{n_dead} unanchored dead copper island(s)")
            if lid_p17 in {1, 2}:
                # Calibrated on 9/9 commercial boards (CAL-10): stitched outer-layer copper pours naturally
                # split around signal traces into dozens of firmly grounded islands. Only truly unanchored
                # dead islands (0 vias, 0 pads, 0 tracks) are hard P17 errors; pad/track-anchored 0-via islands
                # and thin slivers are surfaced as precise non-blocking advisories.
                if n_unst > 0 and n_dead == 0:
                    adv_reasons_p17.append(f"{n_unst} 0-via outer island(s) anchored only by pad/track")
                if n_sliv > 2 and n_dead == 0 and n_unst > 0:
                    adv_reasons_p17.append(f"{n_sliv} tiny sliver island(s)")
            else:
                if n_unst > 0 and n_dead == 0:
                    reasons_p17.append(f"{n_unst} unstitched 0-via inner island(s)")
                lname_p17 = str((pcb.layers.get(lid_p17) or {}).get("layerName") or "").strip().upper()
                is_explicit_solid_p17 = "SOLID" in pname_p17.upper().split("_") or bool(
                    re.search(r"(?:^|[^A-Z])GND|GROUND", lname_p17)
                )
                is_inner_sig_p17 = (not is_explicit_solid_p17) and (
                    bool(re.search(r"(?:^|[^A-Z])(?:S\d+|SIG|SIGNAL)", lname_p17))
                    or lid_p17 in inner_sig_track_layers_p17
                )
                if lid_p17 in inner_cu_p17 and not is_inner_sig_p17 and net_p17.upper() in gnd_names_p17 and n_isl > 2:
                    reasons_p17.append(f"solid GND plane fragmented into {n_isl} islands (> 2)")

            if reasons_p17:
                fix_hint_p17 = (
                    "Eliminate unanchored dead copper with `keepIsland: false`, slightly wider pour clearance (5-6 mil), "
                    "stitching vias, or surgical PROHIBIT COPPER micro-slits cutting sliver necks."
                    if lid_p17 in {1, 2}
                    else "Stitch legal via(s) into each isolated inner island or reshape the pour polygon to eliminate dead copper."
                )
                findings_out.append(
                    (
                        f"L{lid_p17}:{pname_p17} ({n_isl} islands)",
                        fx_i,
                        fy_i,
                        f"Copper pour '{pname_p17}' ({net_p17} on L{lid_p17}) has {', '.join(reasons_p17)}.",
                        fix_hint_p17,
                    )
                )
            elif adv_reasons_p17:
                advisories_out.append(
                    (
                        f"L{lid_p17}:{pname_p17} ({n_isl} islands)",
                        fx_i,
                        fy_i,
                        f"Outer pour '{pname_p17}' ({net_p17} on L{lid_p17}) advisory: {', '.join(adv_reasons_p17)}.",
                        "Optionally add stitching via(s) or surgical micro-slit PROHIBIT COPPER barriers to trim un-stitched tips.",
                    )
                )

    return {
        "raw_islands_total": len(getattr(pcb, "poured_islands", ())),
        "filled_islands_total": filled_total,
        "dead_islands_total": dead_total,
        "unstitched_islands_total": unstitched_total,
        "tiny_slivers_total": tiny_slivers_total,
        "micro_dots_ignored_total": micro_dots_ignored,
        "micro_dot_area_threshold_sq_mil": thresh,
        "by_layer": by_layer,
        "unstitched_island_samples": unstitched_samples[:12],
        "p17_error_count": len(findings_out),
        "p17_advisory_count": len(advisories_out),
        "findings": findings_out,
        "advisories": advisories_out,
    }


def calibrate_eprj3_drc_edge_overhang(
    pcb: ParsedPcb,
    eprj3_gates: dict[str, Any],
    *,
    edge_overhang_allow: bool = True,
) -> dict[str, Any]:
    """Downgrade offline `drc.js` `D003` errors strictly on mechanical/GND-shell pads of edge-overhang connectors.

    Signal pads, power-rail pads, tracks, and vias near/across the board edge remain hard `error` findings.
    """
    if not edge_overhang_allow or not isinstance(eprj3_gates, dict):
        return eprj3_gates
    drc_block = eprj3_gates.get("drc")
    if not isinstance(drc_block, dict) or not isinstance(drc_block.get("findings"), list):
        return eprj3_gates

    from .pcb_macros import is_edge_overhang_allowed_component

    exempted = 0
    new_findings: list[dict[str, Any]] = []
    for f in drc_block["findings"]:
        if not isinstance(f, dict):
            new_findings.append(f)
            continue
        f_copy = dict(f)
        if f_copy.get("code") == "D003" and f_copy.get("level") == "error":
            m_pad = _D003_PAD_MSG_RE.match(str(f_copy.get("msg") or "").strip())
            if m_pad:
                ref_d, pin_d = m_pad.group(1), m_pad.group(2)
                comp_d = pcb.components.get(ref_d)
                if comp_d is not None and is_edge_overhang_allowed_component(ref_d, comp_d):
                    pad_net = str(f_copy.get("net") or "").strip()
                    if not pad_net:
                        matched_pad = next((p for p in comp_d.pads if str(p.num) == pin_d), None)
                        pad_net = str(matched_pad.net or "").strip() if matched_pad is not None else ""
                    if _MECH_OR_GND_NET_RE.match(pad_net):
                        f_copy["level"] = "info"
                        f_copy["exempt"] = True
                        f_copy["exempt_reason"] = "edge_overhang_allow_mechanical_or_gnd_shell_pad"
                        exempted += 1
        new_findings.append(f_copy)

    if exempted == 0:
        return eprj3_gates

    out = dict(eprj3_gates)
    new_drc = dict(drc_block)
    new_drc["findings"] = new_findings
    rem_errors = sum(1 for f in new_findings if isinstance(f, dict) and f.get("level") == "error")
    rem_warns = sum(1 for f in new_findings if isinstance(f, dict) and f.get("level") == "warn")
    new_drc["errors"] = rem_errors
    new_drc["warnings"] = rem_warns
    new_drc["exempted_edge_overhang_d003"] = exempted
    out["drc"] = new_drc
    if rem_errors == 0 and rem_warns == 0:
        val_ok = not isinstance(out.get("validate"), dict) or out["validate"].get("errors", 0) == 0
        erc_ok = not isinstance(out.get("erc"), dict) or out["erc"].get("errors", 0) == 0
        lint_ok = not isinstance(out.get("lint_layout"), dict) or out["lint_layout"].get("errors", 0) == 0
        if val_ok and erc_ok and lint_ok:
            out["passed"] = True
    return out


def _normalize_layer_role(raw_role: Any) -> str | None:
    s = str(raw_role or "").strip().upper()
    if not s:
        return None
    if s in {"GND", "GND_PLANE", "GROUND", "GROUND_PLANE"}:
        return "GND_PLANE"
    if s in {"PWR", "POWER", "PWR_PLANE", "POWER_PLANE"}:
        return "PWR_PLANE"
    if s == "PLANE":
        return "PLANE"
    if s in {"SIG", "SIGNAL"}:
        return "SIGNAL"
    if s == "MIXED":
        return "MIXED"
    return None


def resolve_pcb_layer_roles(
    pcb: ParsedPcb,
    *,
    stackup_roles: dict[int | str, str] | None = None,
    board_plan: Any | None = None,
) -> dict[int, str]:
    """Resolve physical copper layer roles (`SIGNAL`, `GND_PLANE`, `PWR_PLANE`, `PLANE`, `MIXED`) for 2..12L boards.

    Precedence:
      1. Explicit `stackup_roles` argument passed by caller;
      2. Persisted `LAYER.layerRole` metadata stored in `.epcb2` (written by `draw-pcb` `stackup.layer_roles`);
      3. `board_plan` (`resolved_stackup` / `plane_layers` / `routing_layers`);
      4. `LAYER.layerName` naming patterns (`GND*`, `PWR*`, `S03/S04/S08/S10/SIG*`).
    """
    raw_layers = pcb.layers if isinstance(pcb.layers, dict) else {}
    copper_layers = sorted(
        int(lid)
        for lid in (raw_layers.keys() if raw_layers else (pcb.layers or ()))
        if isinstance(lid, int) and (lid in {1, 2} or 15 <= lid <= 46)
    )
    roles: dict[int, str] = {}

    # 4. Layer names from .epcb2
    for lid in copper_layers:
        if lid in {1, 2}:
            roles[lid] = "SIGNAL"
            continue
        lmeta = raw_layers.get(lid)
        lname = str(lmeta.get("layerName") if isinstance(lmeta, dict) else (lmeta or "")).strip().upper()
        if re.search(r"(?:^|[^A-Z])(?:GND|GROUND)", lname):
            roles[lid] = "GND_PLANE"
        elif re.search(r"(?:^|[^A-Z])(?:PWR|POWER|VCC|VDD)", lname):
            roles[lid] = "PWR_PLANE"
        elif re.search(r"(?:^|[^A-Z])(?:S\d+|SIG|SIGNAL)", lname):
            roles[lid] = "SIGNAL"

    # 3. board_plan overrides (if present)
    if board_plan is not None:
        rs_obj = getattr(board_plan, "resolved_stackup", None)
        if rs_obj is None and hasattr(board_plan, "resolve_stackup"):
            try:
                rs_obj = board_plan.resolve_stackup()
            except Exception:
                rs_obj = None
        has_explicit_bp = bool(getattr(board_plan, "has_explicit_layer_roles", False))
        bp_planes = tuple(int(x) for x in (getattr(board_plan, "plane_layers", ()) or ()))
        bp_sigs = tuple(
            int(x)
            for x in (
                getattr(board_plan, "eligible_routing_layers", ())
                or getattr(board_plan, "routing_layers", ())
                or ()
            )
        )
        rs_planes = tuple(int(x) for x in (getattr(rs_obj, "plane_layer_ids", ()) or ())) if rs_obj is not None else ()
        rs_sigs = tuple(int(x) for x in (getattr(rs_obj, "signal_layer_ids", ()) or ())) if rs_obj is not None else ()
        if has_explicit_bp or bp_planes or rs_planes:
            chosen_planes = bp_planes if (has_explicit_bp and bp_planes) else (rs_planes or bp_planes)
            chosen_sigs = bp_sigs if (has_explicit_bp and bp_sigs) else (rs_sigs or bp_sigs)
            for lid in chosen_planes:
                if 15 <= lid <= 46:
                    roles[lid] = roles.get(lid) if roles.get(lid) in {"GND_PLANE", "PWR_PLANE"} else "PLANE"
            for lid in chosen_sigs:
                if 15 <= lid <= 46:
                    roles[lid] = "SIGNAL"

    # 2. Persisted .epcb2 LAYER.layerRole (explicitly written by `draw-pcb` stackup)
    for lid in copper_layers:
        lmeta = raw_layers.get(lid)
        persisted = _normalize_layer_role(lmeta.get("layerRole") if isinstance(lmeta, dict) else None)
        if persisted is not None:
            roles[lid] = persisted

    # 1. Explicit caller stackup_roles (highest priority)
    if stackup_roles:
        for raw_k, raw_v in stackup_roles.items():
            try:
                lid = int(raw_k)
            except (TypeError, ValueError):
                continue
            norm = _normalize_layer_role(raw_v)
            if norm is not None:
                roles[lid] = norm

    return roles


def compute_diff_pair_body_coupling(
    tracks_pos: list[PcbTrack],
    tracks_neg: list[PcbTrack],
    pads_pos: list[PcbPad],
    pads_neg: list[PcbPad],
    *,
    width_mil: float = 6.5,
    gap_mil: float = 8.0,
    fanout_exempt_mil: float = 45.0,
) -> dict[str, Any]:
    """Compute differential-pair body coupling ratio and max separation, exempting short pad fanout stubs."""
    nominal_pitch = max(8.0, float(width_mil) + float(gap_mil))
    max_coupled_center = nominal_pitch * 1.65 + 6.0
    pad_pts = [(p.x, p.y) for p in (*pads_pos, *pads_neg)]

    def _side_stats(src_tracks: list[PcbTrack], mate_tracks: list[PcbTrack]) -> tuple[float, float, list[float]]:
        mate_by_layer: dict[int, list[tuple[PcbTrack, float, float]]] = {}
        for mt in mate_tracks:
            ml = math.hypot(mt.x2 - mt.x1, mt.y2 - mt.y1)
            if ml >= 0.2:
                mate_by_layer.setdefault(mt.layer_id, []).append((mt, (mt.x2 - mt.x1) / ml, (mt.y2 - mt.y1) / ml))
        coupled_l = 0.0
        total_l = 0.0
        seps: list[float] = []
        for st in src_tracks:
            sl = math.hypot(st.x2 - st.x1, st.y2 - st.y1)
            if sl < 0.2:
                continue
            sux, suy = (st.x2 - st.x1) / sl, (st.y2 - st.y1) / sl
            mates = mate_by_layer.get(st.layer_id, ())
            n_samp = max(1, int(math.ceil(sl / 8.0)))
            seg_step = sl / n_samp
            for k in range(n_samp):
                f = (k + 0.5) / n_samp
                px = st.x1 + (st.x2 - st.x1) * f
                py = st.y1 + (st.y2 - st.y1) * f
                # Exempt short pad-fanout stub neighborhood so wide connector fanouts don't cause false positives
                if fanout_exempt_mil > 0.0 and pad_pts and any(
                    math.hypot(px - ax, py - ay) <= fanout_exempt_mil for ax, ay in pad_pts
                ):
                    continue
                total_l += seg_step
                best_d = math.inf
                best_any_d = math.inf
                for mt, mux, muy in mates:
                    d = _seg_point_dist(mt.x1, mt.y1, mt.x2, mt.y2, px, py)
                    if d < best_any_d:
                        best_any_d = d
                    if abs(sux * mux + suy * muy) >= 0.85 and d < best_d:
                        best_d = d
                if math.isfinite(best_any_d):
                    seps.append(best_any_d)
                elif mate_tracks:
                    # Mate routed on another layer at this location -> measure 2D horizontal separation
                    seps.append(
                        min(_seg_point_dist(mt.x1, mt.y1, mt.x2, mt.y2, px, py) for mt in mate_tracks)
                    )
                if best_d <= max_coupled_center:
                    coupled_l += seg_step
        return coupled_l, total_l, seps

    ca, ta, sa = _side_stats(tracks_pos, tracks_neg)
    cb, tb, sb = _side_stats(tracks_neg, tracks_pos)
    all_seps = sorted([*sa, *sb])
    tot_body = ta + tb
    body_pct = round(100.0 * (ca + cb) / max(1e-3, tot_body), 1) if tot_body > 0.5 else 100.0
    max_sep = round(all_seps[-1], 2) if all_seps else 0.0
    med_sep = round(all_seps[len(all_seps) // 2], 2) if all_seps else 0.0
    return {
        "body_coupled_ratio_pct": body_pct,
        "body_length_mil": round(0.5 * tot_body, 1),
        "max_separation_mil": max_sep,
        "median_separation_mil": med_sep,
        "nominal_pitch_mil": round(nominal_pitch, 2),
    }


def audit_timing_groups(
    pcb: ParsedPcb,
    timing_groups: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None,
) -> dict[str, Any]:
    """Audit optional high-speed intra-group and inter-group trace length matching constraints."""
    if not timing_groups:
        return {"groups_checked": 0, "error_count": 0, "groups": [], "findings": []}

    len_by_net: dict[str, float] = {}
    mid_by_net: dict[str, tuple[float, float]] = {}
    for t in pcb.tracks:
        if not t.net:
            continue
        len_by_net[t.net] = len_by_net.get(t.net, 0.0) + math.hypot(t.x2 - t.x1, t.y2 - t.y1)
        mid_by_net.setdefault(t.net, (0.5 * (t.x1 + t.x2), 0.5 * (t.y1 + t.y2)))

    bx1, by1, bx2, by2 = pcb.board_bbox
    default_xy = (0.5 * (bx1 + bx2), 0.5 * (by1 + by2))
    groups_out: list[dict[str, Any]] = []
    findings_out: list[tuple[str, str, str, float, float, str, str]] = []

    for idx_g, grp in enumerate(timing_groups):
        if not isinstance(grp, dict):
            continue
        gname = str(grp.get("name") or f"TIMING_GROUP_{idx_g + 1}").strip()
        gnets = [str(n).strip() for n in (grp.get("nets") or ()) if str(n).strip()]
        subgroups = grp.get("subgroups") or []
        max_skew = float(grp["max_skew_mil"]) if grp.get("max_skew_mil") is not None else None
        max_inter = float(grp["max_inter_group_skew_mil"]) if grp.get("max_inter_group_skew_mil") is not None else None
        ref_net = str(grp.get("reference_net") or "").strip() or None
        max_ref_delta = float(grp["max_ref_delta_mil"]) if grp.get("max_ref_delta_mil") is not None else max_skew
        min_len_lim = float(grp["min_length_mil"]) if grp.get("min_length_mil") is not None else None
        max_len_lim = float(grp["max_length_mil"]) if grp.get("max_length_mil") is not None else None
        max_intra_pair = float(grp["max_intra_pair_skew_mil"]) if grp.get("max_intra_pair_skew_mil") is not None else 5.0

        # Collect per-net lengths
        net_lens: dict[str, float] = {n: round(len_by_net.get(n, 0.0), 2) for n in gnets}
        routed_lens = [v for v in net_lens.values() if v > 0.0]
        spread_mil = round(max(routed_lens) - min(routed_lens), 2) if len(routed_lens) >= 2 else 0.0
        g_errors: list[str] = []
        fx, fy = next((mid_by_net[n] for n in gnets if n in mid_by_net), default_xy)

        if max_skew is not None and len(routed_lens) >= 2 and spread_mil > max_skew + 0.05:
            msg = f"Timing group '{gname}' intra-group length spread is {spread_mil:.1f} mil (> {max_skew:.1f} mil limit)."
            g_errors.append(msg)
            findings_out.append(
                (
                    "P19_TIMING_GROUP_SKEW",
                    "error",
                    f"{gname} (spread={spread_mil:.1f}mil)",
                    fx,
                    fy,
                    msg,
                    "Add 135-degree meanders on shorter nets in the timing group to meet max_skew_mil.",
                )
            )

        if ref_net and ref_net in len_by_net and max_ref_delta is not None:
            ref_l = len_by_net[ref_net]
            for n, nl in net_lens.items():
                if n == ref_net or nl <= 0.0:
                    continue
                delta_r = abs(nl - ref_l)
                if delta_r > max_ref_delta + 0.05:
                    msg = (
                        f"Timing group '{gname}': net '{n}' ({nl:.1f} mil) deviates from reference '{ref_net}' "
                        f"({ref_l:.1f} mil) by {delta_r:.1f} mil (> {max_ref_delta:.1f} mil)."
                    )
                    g_errors.append(msg)
                    mx, my = mid_by_net.get(n, (fx, fy))
                    findings_out.append(
                        (
                            "P19_TIMING_GROUP_SKEW",
                            "error",
                            f"{gname}:{n} vs {ref_net}",
                            mx,
                            my,
                            msg,
                            f"Length-match '{n}' to reference '{ref_net}' within ±{max_ref_delta:.1f} mil.",
                        )
                    )

        for n, nl in net_lens.items():
            if nl <= 0.0:
                continue
            if min_len_lim is not None and nl < min_len_lim - 0.05:
                msg = f"Timing group '{gname}': net '{n}' length {nl:.1f} mil < min_length_mil {min_len_lim:.1f} mil."
                g_errors.append(msg)
                mx, my = mid_by_net.get(n, (fx, fy))
                findings_out.append(
                    ("P19_TIMING_GROUP_SKEW", "error", f"{gname}:{n}", mx, my, msg, "Extend trace via 135-degree meander.")
                )
            if max_len_lim is not None and nl > max_len_lim + 0.05:
                msg = f"Timing group '{gname}': net '{n}' length {nl:.1f} mil > max_length_mil {max_len_lim:.1f} mil."
                g_errors.append(msg)
                mx, my = mid_by_net.get(n, (fx, fy))
                findings_out.append(
                    ("P19_TIMING_GROUP_SKEW", "error", f"{gname}:{n}", mx, my, msg, "Shorten trace path to stay within max_length_mil.")
                )

        # Intra-pair checks inside timing group
        for dp in grp.get("diff_pairs") or ():
            if isinstance(dp, (list, tuple)) and len(dp) >= 2:
                pn, nn = str(dp[0]).strip(), str(dp[1]).strip()
            elif isinstance(dp, dict):
                pn = str(dp.get("p_net") or dp.get("pos") or "").strip()
                nn = str(dp.get("n_net") or dp.get("neg") or "").strip()
            else:
                continue
            if pn in len_by_net and nn in len_by_net:
                ps = abs(len_by_net[pn] - len_by_net[nn])
                if ps > max_intra_pair + 0.05:
                    msg = f"Timing group '{gname}' diff pair {pn}/{nn} intra-pair skew {ps:.1f} mil (> {max_intra_pair:.1f} mil)."
                    g_errors.append(msg)
                    mx, my = mid_by_net.get(pn, (fx, fy))
                    findings_out.append(
                        (
                            "P19_TIMING_GROUP_SKEW",
                            "error",
                            f"{gname}:{pn}/{nn}",
                            mx,
                            my,
                            msg,
                            "Use `pcb-ruler diff_pair` phase compensation to match P/N within max_intra_pair_skew_mil.",
                        )
                    )

        # Inter-group matching across subgroups (e.g. LPDDR5 byte lanes / PCIe lanes / HDMI channels)
        subgroup_avgs: dict[str, float] = {}
        inter_spread_mil: float | None = None
        if isinstance(subgroups, list) and len(subgroups) >= 2:
            for sidx, sg in enumerate(subgroups):
                if not isinstance(sg, dict):
                    continue
                sg_name = str(sg.get("name") or f"sub_{sidx + 1}").strip()
                sg_nets = [str(n).strip() for n in (sg.get("nets") or ()) if str(n).strip()]
                sg_lens = [len_by_net[n] for n in sg_nets if n in len_by_net and len_by_net[n] > 0.0]
                if sg_lens:
                    subgroup_avgs[sg_name] = round(sum(sg_lens) / len(sg_lens), 2)
                    if fx == default_xy[0] and fy == default_xy[1]:
                        fx, fy = next((mid_by_net[n] for n in sg_nets if n in mid_by_net), default_xy)
            if len(subgroup_avgs) >= 2:
                inter_spread_mil = round(max(subgroup_avgs.values()) - min(subgroup_avgs.values()), 2)
                lim_inter = max_inter if max_inter is not None else max_skew
                if lim_inter is not None and inter_spread_mil > lim_inter + 0.05:
                    msg = (
                        f"Timing group '{gname}' inter-group spread across {list(subgroup_avgs)} is "
                        f"{inter_spread_mil:.1f} mil (> {lim_inter:.1f} mil limit)."
                    )
                    g_errors.append(msg)
                    findings_out.append(
                        (
                            "P19_TIMING_GROUP_SKEW",
                            "error",
                            f"{gname} (inter={inter_spread_mil:.1f}mil)",
                            fx,
                            fy,
                            msg,
                            "Match shorter lane/byte subgroup via `pcb-ruler diff_pair --target_length_mil` or 135-deg serpentine.",
                        )
                    )

        groups_out.append(
            {
                "name": gname,
                "net_lengths_mil": net_lens,
                "spread_mil": spread_mil,
                "max_skew_mil": max_skew,
                "subgroup_avg_mil": subgroup_avgs,
                "inter_group_spread_mil": inter_spread_mil,
                "passed": len(g_errors) == 0,
                "errors": g_errors,
            }
        )

    return {
        "groups_checked": len(groups_out),
        "error_count": len(findings_out),
        "groups": groups_out,
        "findings": findings_out,
    }


def audit_pcb_geometry(
    pcb: ParsedPcb,
    *,
    hv_clearance_mil: float = 100.0,
    iso_clearance_mil: float = 80.0,
    inter_iso_clearance_mil: float = 40.0,
    min_free_via_drill_mil: float | None = None,
    min_free_via_diam_mil: float | None = None,
    min_smd_via_dam_mil: float = 5.5,
    bga_vippo: bool | None = None,
    board_plan: Any | None = None,
    stackup_roles: dict[int | str, str] | None = None,
    diff_pairs: list[Any] | None = None,
    timing_groups: list[dict[str, Any]] | None = None,
    auto_detect_diff_pairs: bool = False,
    strict_3d: bool = False,
) -> dict[str, Any]:
    """Run deterministic industrial/EMC/JLCPCB-SMT & high-speed SoC checks on a `ParsedPcb`."""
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

    # --- Gate P1-ISO: Galvanic Isolation Fieldbus Clearance & Cross-Domain Via Leak Audit (`v5.2`) ---
    iso_domains = detect_isolated_domains(pcb)
    iso_net_to_domain: dict[str, str] = {}
    for dom_k, dom_nets in iso_domains.items():
        for dn in dom_nets:
            iso_net_to_domain[dn.upper()] = dom_k

    # P1_DOMAIN_VIA_LEAK: Flag any primary GND via intruding inside AGND or *ISO* pour polygons
    # (and any AGND / isolated via leaking into an incompatible ground/isolated pour polygon).
    all_pours_and_fills = [*pcb.pours, *getattr(pcb, "fills", ())]
    pours_by_layer_iso: dict[int, list[Any]] = {}
    for pr in all_pours_and_fills:
        pours_by_layer_iso.setdefault(int(pr.layer_id), []).append(pr)

    def _pour_domain_tag(net_name: str) -> str | None:
        u = (net_name or "").strip().upper()
        if not u:
            return None
        iso_d = iso_net_to_domain.get(u) or classify_isolated_domain(u)
        if iso_d is not None:
            return iso_d
        if u in _ANALOG_GND_NETS:
            return "AGND"
        if u in _PRIMARY_GND_NETS:
            return "PRIMARY_GND"
        return None

    iso_domains_with_pours = {
        tag for pr in all_pours_and_fills if (tag := _pour_domain_tag(pr.net)) and tag.startswith("ISO")
    }

    domain_via_leak_count = 0
    seen_via_leaks: set[tuple[str, str, int]] = set()
    for v_lk in (*pcb.vias, *pcb.footprint_vias):
        vnet = (v_lk.net or "").strip()
        if not vnet:
            continue
        v_tag = _pour_domain_tag(vnet)
        if v_tag is None:
            continue
        vr = max(0.0, float(v_lk.via_d) * 0.5)
        for pr in all_pours_and_fills:
            pnet = (pr.net or "").strip()
            p_tag = _pour_domain_tag(pnet)
            if p_tag is None or p_tag == v_tag:
                continue
            # Always check primary GND -> AGND/*ISO*, AGND -> *ISO*, and *ISO_A* -> PRIMARY_GND/AGND/*ISO_B*
            if v_tag == "PRIMARY_GND" and p_tag not in {"AGND"} and not p_tag.startswith("ISO"):
                continue
            if v_tag == "AGND" and not p_tag.startswith("ISO"):
                continue
            pbx1, pby1, pbx2, pby2 = pr.bbox
            if not (pbx1 - vr <= v_lk.x <= pbx2 + vr and pby1 - vr <= v_lk.y <= pby2 + vr):
                continue
            ppoly = _pour_polygon_or_rect(pr)
            if not ppoly:
                continue
            if not (point_in_polygon(v_lk.x, v_lk.y, ppoly) or _poly_point_dist(ppoly, v_lk.x, v_lk.y) < vr):
                continue
            # Check if a higher-priority same-layer pour of v's own domain carves out this exact spot
            pr_ord = int(getattr(pr, "order", 0))
            carved_by_own = False
            for other_pr in pours_by_layer_iso.get(int(pr.layer_id), ()):
                if other_pr is pr or int(getattr(other_pr, "order", 0)) >= pr_ord:
                    continue
                if _pour_domain_tag(other_pr.net) == v_tag:
                    opoly = _pour_polygon_or_rect(other_pr)
                    if opoly and point_in_polygon(v_lk.x, v_lk.y, opoly):
                        carved_by_own = True
                        break
            if carved_by_own:
                continue
            lkey = (v_lk.via_id or f"{v_lk.x:.1f},{v_lk.y:.1f}", p_tag, int(pr.layer_id))
            if lkey in seen_via_leaks:
                continue
            seen_via_leaks.add(lkey)
            # Hard error whenever a primary/AGND via intrudes into an explicit AGND/*ISO* island OR an isolated domain
            # with its own dedicated split pour leaks into another domain; warning only when no isolated plane exists.
            leak_sev = (
                "warning"
                if (v_tag.startswith("ISO") and p_tag == "PRIMARY_GND" and v_tag not in iso_domains_with_pours)
                else "error"
            )
            domain_via_leak_count += 1
            if domain_via_leak_count <= 20:
                add_finding(
                    "P1_DOMAIN_VIA_LEAK",
                    leak_sev,
                    f"VIA({vnet}) in {pr.name}({pnet}@L{pr.layer_id})",
                    v_lk.x,
                    v_lk.y,
                    (
                        f"Cross-domain via leak: '{vnet}' via ({v_tag}) intrudes inside '{pnet}' ({p_tag}) "
                        f"pour '{pr.name}' on L{pr.layer_id} at ({v_lk.x:.1f}, {v_lk.y:.1f}) mil."
                    ),
                    "Restrict ground-stitching and companion return vias strictly to their own domain pour polygon minus all AGND/*ISO* islands.",
                )

    # All-layer primary <-> isolated and inter-isolated Cu-to-Cu minimum clearance calculation
    primary_to_iso_min: dict[str, float] = {}
    inter_iso_min: dict[str, float] = {}
    iso_min_by_layer: dict[int, float] = {}
    if iso_domains:
        all_cu_iso = copper_layers or {1, 2, 15, 16}
        # Represent each copper primitive per layer & domain as:
        #   ("pt", label, bbox, (x, y, r), comp_ref) | ("seg", label, bbox, (x1, y1, x2, y2, hw), None) | ("poly", label, bbox, poly, None)
        dom_prims: dict[tuple[int, str], list[tuple[str, str, tuple[float, float, float, float], Any, str | None]]] = {}

        def _dom_for_net(net_s: str) -> str:
            return iso_net_to_domain.get((net_s or "").strip().upper(), "PRIMARY")

        # Identify galvanic bridge components (touching >= 2 domains, e.g. B0505S / ISO7721 / EL357N)
        # so tracks launching out of a bridge pad away from the barrier are clipped at the pad circle
        # rather than falsely measured from the pad center against a sibling pad on the same package.
        bridge_pads_by_layer_net: dict[tuple[int, str], list[tuple[float, float, float]]] = {}
        for comp in pcb.components.values():
            comp_doms = {_dom_for_net(pad.net) for pad in comp.pads if pad.net}
            is_bridge = len(comp_doms) >= 2
            for pad in comp.pads:
                if not pad.net:
                    continue
                dom = _dom_for_net(pad.net)
                rad = max(pad.width, pad.height) * 0.5
                bb = (pad.x - rad, pad.y - rad, pad.x + rad, pad.y + rad)
                lbl = f"{comp.designator}.{pad.num}({pad.net})"
                for lid_p in (all_cu_iso if pad.layer_id == 12 else {pad.layer_id}):
                    dom_prims.setdefault((int(lid_p), dom), []).append(("pt", lbl, bb, (pad.x, pad.y, rad), comp.designator))
                    if is_bridge:
                        bridge_pads_by_layer_net.setdefault((int(lid_p), pad.net), []).append((pad.x, pad.y, rad))

        def _clip_seg_at_bridge_pad(
            x1: float, y1: float, x2: float, y2: float, px: float, py: float, r: float
        ) -> tuple[float, float, float, float] | None:
            d1 = math.hypot(x1 - px, y1 - py)
            d2 = math.hypot(x2 - px, y2 - py)
            if d1 <= r and d2 <= r:
                return None
            if d1 >= r and d2 >= r:
                return (x1, y1, x2, y2)
            dx, dy = x2 - x1, y2 - y1
            a_q = dx * dx + dy * dy
            if a_q <= 1e-9:
                return None
            fx, fy = x1 - px, y1 - py
            b_q = 2.0 * (fx * dx + fy * dy)
            c_q = fx * fx + fy * fy - r * r
            disc = max(0.0, b_q * b_q - 4.0 * a_q * c_q)
            sd = math.sqrt(disc)
            if d1 < r:
                t = (-b_q + sd) / (2.0 * a_q)
                t = max(0.0, min(1.0, t))
                return (x1 + t * dx, y1 + t * dy, x2, y2)
            t = (-b_q - sd) / (2.0 * a_q)
            t = max(0.0, min(1.0, t))
            return (x1, y1, x1 + t * dx, y1 + t * dy)

        for v_i in (*pcb.vias, *pcb.footprint_vias):
            if not v_i.net:
                continue
            dom = _dom_for_net(v_i.net)
            rad = v_i.via_d * 0.5
            bb = (v_i.x - rad, v_i.y - rad, v_i.x + rad, v_i.y + rad)
            lbl = f"VIA({v_i.net})"
            for lid_p in all_cu_iso:
                dom_prims.setdefault((int(lid_p), dom), []).append(("pt", lbl, bb, (v_i.x, v_i.y, rad), None))

        for tr in pcb.tracks:
            if not tr.net:
                continue
            dom = _dom_for_net(tr.net)
            hw = tr.width * 0.5
            sx1, sy1, sx2, sy2 = tr.x1, tr.y1, tr.x2, tr.y2
            clipped_away = False
            for bpx, bpy, bpr in bridge_pads_by_layer_net.get((int(tr.layer_id), tr.net), ()):
                clipped = _clip_seg_at_bridge_pad(sx1, sy1, sx2, sy2, bpx, bpy, bpr)
                if clipped is None:
                    clipped_away = True
                    break
                sx1, sy1, sx2, sy2 = clipped
            if clipped_away:
                continue
            bb = (min(sx1, sx2) - hw, min(sy1, sy2) - hw, max(sx1, sx2) + hw, max(sy1, sy2) + hw)
            lbl = f"Track({tr.net},L{tr.layer_id})"
            dom_prims.setdefault((int(tr.layer_id), dom), []).append(("seg", lbl, bb, (sx1, sy1, sx2, sy2, hw), None))

        for pr in all_pours_and_fills:
            if not pr.net:
                continue
            ppoly = _pour_polygon_or_rect(pr)
            if not ppoly:
                continue
            dom = _dom_for_net(pr.net)
            lbl = f"Pour({pr.name}:{pr.net},L{pr.layer_id})"
            dom_prims.setdefault((int(pr.layer_id), dom), []).append(("poly", lbl, pr.bbox, ppoly, None))

        def _prim_dist(a: tuple[str, str, tuple[float, float, float, float], Any, str | None], b: tuple[str, str, tuple[float, float, float, float], Any, str | None]) -> tuple[float, float, float]:
            ka, _, ba, da, _ = a
            kb, _, bb, db, _ = b
            mx = 0.25 * (ba[0] + ba[2] + bb[0] + bb[2])
            my = 0.25 * (ba[1] + ba[3] + bb[1] + bb[3])
            if ka == "pt" and kb == "pt":
                return (math.hypot(da[0] - db[0], da[1] - db[1]) - da[2] - db[2], 0.5 * (da[0] + db[0]), 0.5 * (da[1] + db[1]))
            if ka == "pt" and kb == "seg":
                return (_seg_point_dist(db[0], db[1], db[2], db[3], da[0], da[1]) - da[2] - db[4], da[0], da[1])
            if ka == "seg" and kb == "pt":
                return (_seg_point_dist(da[0], da[1], da[2], da[3], db[0], db[1]) - db[2] - da[4], db[0], db[1])
            if ka == "seg" and kb == "seg":
                return (_seg_seg_dist(da[0], da[1], da[2], da[3], db[0], db[1], db[2], db[3]) - da[4] - db[4], mx, my)
            if ka == "poly" and kb == "pt":
                return (_poly_point_dist(da, db[0], db[1]) - db[2], db[0], db[1])
            if ka == "pt" and kb == "poly":
                return (_poly_point_dist(db, da[0], da[1]) - da[2], da[0], da[1])
            if ka == "poly" and kb == "seg":
                return (_poly_seg_dist(da, db[0], db[1], db[2], db[3]) - db[4], 0.5 * (db[0] + db[2]), 0.5 * (db[1] + db[3]))
            if ka == "seg" and kb == "poly":
                return (_poly_seg_dist(db, da[0], da[1], da[2], da[3]) - da[4], 0.5 * (da[0] + da[2]), 0.5 * (da[1] + da[3]))
            return (_poly_poly_dist(da, db), mx, my)

        def _min_clearance_between_domains(dom_a: str, dom_b: str) -> tuple[float | None, tuple[str, str, int, float, float] | None]:
            best_gap = 999999.0
            best_info: tuple[str, str, int, float, float] | None = None
            for lid_c in sorted(all_cu_iso):
                la = dom_prims.get((lid_c, dom_a))
                lb = dom_prims.get((lid_c, dom_b))
                if not la or not lb:
                    continue
                layer_best = 999999.0
                lb_bbox = (
                    min(p[2][0] for p in lb),
                    min(p[2][1] for p in lb),
                    max(p[2][2] for p in lb),
                    max(p[2][3] for p in lb),
                )
                for pa in la:
                    ba = pa[2]
                    if _bbox_gap(ba, lb_bbox) >= best_gap and _bbox_gap(ba, lb_bbox) >= layer_best:
                        continue
                    for pb in lb:
                        # Exempt intra-component barrier pads (e.g. B0505S SIP-4 Pin 2 vs Pin 3 fixed by vendor footprint)
                        if pa[4] is not None and pa[4] == pb[4]:
                            continue
                        if _bbox_gap(ba, pb[2]) >= best_gap and _bbox_gap(ba, pb[2]) >= layer_best:
                            continue
                        g, gx, gy = _prim_dist(pa, pb)
                        if g < layer_best:
                            layer_best = g
                        if g < best_gap:
                            best_gap = g
                            best_info = (pa[1], pb[1], lid_c, gx, gy)
                if layer_best < 999998.0:
                    prev_l = iso_min_by_layer.get(lid_c)
                    if prev_l is None or layer_best < prev_l:
                        iso_min_by_layer[lid_c] = round(layer_best, 2)
            return (round(best_gap, 2), best_info) if best_info is not None else (None, None)

        sorted_iso_doms = sorted(iso_domains.keys())
        for dom_k in sorted_iso_doms:
            gap_p, info_p = _min_clearance_between_domains("PRIMARY", dom_k)
            if gap_p is not None and info_p is not None:
                primary_to_iso_min[dom_k] = gap_p
                if gap_p < iso_clearance_mil:
                    sev_iso = "error" if dom_k in iso_domains_with_pours else "warning"
                    add_finding(
                        "P1_ISOLATION_CLEARANCE",
                        sev_iso,
                        f"PRIMARY <-> {dom_k} (L{info_p[2]}: {info_p[0]} / {info_p[1]})",
                        info_p[3],
                        info_p[4],
                        (
                            f"Galvanic isolation clearance violation between PRIMARY and {dom_k} on L{info_p[2]}: "
                            f"{gap_p:.1f} mil ({gap_p * 0.0254:.2f} mm < {iso_clearance_mil:.0f} mil limit)."
                        ),
                        "Pull back primary/isolated copper on all layers to meet IEC 60664-1 isolation creepage/clearance and add milled isolation slots where needed.",
                    )

        for idx_a in range(len(sorted_iso_doms)):
            for idx_b in range(idx_a + 1, len(sorted_iso_doms)):
                da_k, db_k = sorted_iso_doms[idx_a], sorted_iso_doms[idx_b]
                gap_i, info_i = _min_clearance_between_domains(da_k, db_k)
                if gap_i is not None and info_i is not None:
                    pair_lbl = f"{da_k}<->{db_k}"
                    inter_iso_min[pair_lbl] = gap_i
                    if gap_i < inter_iso_clearance_mil:
                        add_finding(
                            "P1_ISOLATION_CLEARANCE",
                            "error",
                            f"{pair_lbl} (L{info_i[2]}: {info_i[0]} / {info_i[1]})",
                            info_i[3],
                            info_i[4],
                            (
                                f"Inter-isolated domain clearance violation between {da_k} and {db_k} on L{info_i[2]}: "
                                f"{gap_i:.1f} mil ({gap_i * 0.0254:.2f} mm < {inter_iso_clearance_mil:.0f} mil limit)."
                            ),
                            "Maintain clean channel-to-channel isolation gap between independent isolated fieldbus domains across all copper layers.",
                        )

    # --- Gate P2: Multi-Layer Inner Reference Plane Integrity ---
    # 4-layer (L1/L2_GND/L3_PWR/L4): 0 signal tracks on inner planes 15 & 16.
    # 6+ layer (e.g. 6L/8L/10L/12L): allow intentional inner signal routing on dedicated signal layers
    # (S03/S04/S08/S10 etc.) while protecting explicit stackup/plan/persisted plane layers (e.g. GND02/GND07/GND09/GND11).
    resolved_layer_roles = resolve_pcb_layer_roles(pcb, stackup_roles=stackup_roles, board_plan=board_plan)
    if is_four_plus_layer:
        gnd_net_names = {"GND", "AGND", "PGND", "DGND", "VSS", "VSSA", "AVSS", "DVSS"}
        explicit_plan_planes: set[int] | None = None
        explicit_plan_signals: set[int] = set()
        top_shield_plane_layers: set[int] = {15}
        raw_layers_map = pcb.layers if isinstance(pcb.layers, dict) else {}
        has_explicit_stackup_roles = bool(stackup_roles) or any(
            15 <= lid <= 46
            and isinstance(raw_layers_map.get(lid), dict)
            and _normalize_layer_role(raw_layers_map[lid].get("layerRole")) is not None
            for lid in copper_layers
        )
        if has_explicit_stackup_roles:
            explicit_plan_planes = {
                lid
                for lid, role in resolved_layer_roles.items()
                if 15 <= lid <= 46 and role in {"PLANE", "GND_PLANE", "PWR_PLANE"}
            }
            explicit_plan_signals = {
                lid
                for lid, role in resolved_layer_roles.items()
                if 15 <= lid <= 46 and role in {"SIGNAL", "MIXED"}
            }
            explicit_plan_planes -= explicit_plan_signals
            gnd_explicit = {
                lid
                for lid, role in resolved_layer_roles.items()
                if 15 <= lid <= 46 and role == "GND_PLANE"
            }
            top_shield_plane_layers = (
                {min(gnd_explicit)}
                if gnd_explicit
                else ({min(explicit_plan_planes)} if explicit_plan_planes else set())
            )
        elif board_plan is not None:
            rs_obj = getattr(board_plan, "resolved_stackup", None)
            if rs_obj is None and hasattr(board_plan, "resolve_stackup"):
                try:
                    rs_obj = board_plan.resolve_stackup()
                except Exception:
                    rs_obj = None
            has_explicit_roles = bool(getattr(board_plan, "has_explicit_layer_roles", False))
            bp_planes = tuple(int(x) for x in (getattr(board_plan, "plane_layers", ()) or ()))
            bp_sigs = tuple(
                int(x)
                for x in (
                    getattr(board_plan, "eligible_routing_layers", ())
                    or getattr(board_plan, "routing_layers", ())
                    or ()
                )
            )
            rs_planes = tuple(int(x) for x in (getattr(rs_obj, "plane_layer_ids", ()) or ())) if rs_obj is not None else ()
            rs_sigs = tuple(int(x) for x in (getattr(rs_obj, "signal_layer_ids", ()) or ())) if rs_obj is not None else ()
            if has_explicit_roles or bp_planes or rs_planes:
                chosen_planes = bp_planes if (has_explicit_roles and bp_planes) else (rs_planes or bp_planes)
                chosen_sigs = bp_sigs if (has_explicit_roles and bp_sigs) else (rs_sigs or bp_sigs)
                explicit_plan_planes = {lid for lid in chosen_planes if 15 <= lid <= 46}
                explicit_plan_signals = {lid for lid in chosen_sigs if 15 <= lid <= 46}
                explicit_plan_planes -= explicit_plan_signals
                if explicit_plan_planes:
                    # Top-adjacent inner reference plane for Faraday crystal/inductor shield check
                    top_shield_plane_layers = {min(explicit_plan_planes)}
                else:
                    top_shield_plane_layers = set()

        if explicit_plan_planes is not None:
            protected_plane_layers = set(explicit_plan_planes)
        elif is_six_plus_layer:
            bx1_p, by1_p, bx2_p, by2_p = pcb.board_bbox
            board_area = max(1.0, (bx2_p - bx1_p) * (by2_p - by1_p))
            pours_per_inner: dict[int, list[Any]] = {}
            for pr in pcb.pours:
                if 15 <= pr.layer_id <= 46:
                    pours_per_inner.setdefault(pr.layer_id, []).append(pr)
            l15_name = str((pcb.layers.get(15) or {}).get("layerName") or "").strip().upper()
            protected_plane_layers = (
                set() if re.search(r"(?:^|[^A-Z])(?:S\d+|SIG|SIGNAL)", l15_name) else {15}
            )
            inner_cu_layers = sorted(lid for lid in copper_layers if 15 <= lid <= 46)
            l18_is_gnd_plane = False
            if 18 in inner_cu_layers:
                l18_name = str((pcb.layers.get(18) or {}).get("layerName") or "").strip().upper()
                if re.search(r"(?:^|[^A-Z])GND|GROUND", l18_name):
                    l18_is_gnd_plane = True
                elif not re.search(r"(?:^|[^A-Z])(?:S\d+|SIG|SIGNAL|PWR|POWER)", l18_name):
                    l18_plist = pours_per_inner.get(18, [])
                    l18_gnd = [p for p in l18_plist if (p.net or "").strip().upper() in gnd_net_names]
                    l18_non_gnd = [p for p in l18_plist if (p.net or "").strip().upper() not in gnd_net_names]
                    l18_ratio = max(
                        (((p.bbox[2] - p.bbox[0]) * (p.bbox[3] - p.bbox[1])) / board_area for p in l18_gnd),
                        default=0.0,
                    )
                    l18_is_gnd_plane = bool(l18_gnd and l18_ratio >= 0.50 and len(l18_non_gnd) <= 2)
            is_canonical_6l_inner = len(copper_layers) == 6 and inner_cu_layers == [15, 16, 17, 18]
            for lid in inner_cu_layers:
                lname = str((pcb.layers.get(lid) or {}).get("layerName") or "").strip().upper()
                if re.search(r"(?:^|[^A-Z])GND|GROUND", lname):
                    protected_plane_layers.add(lid)
                    continue
                if re.search(r"(?:^|[^A-Z])(?:S\d+|SIG|SIGNAL|PWR|POWER)", lname):
                    continue
                # On canonical 6L stackup (L1 / L2_GND(15) / L3_Sig1(16) / L4_PWR(17) / L5_GND(18) / L6),
                # a generically named Inner2 (16) with coplanar GND pour (`pour_l3_gnd`) is a signal layer
                # whenever L5(18) already serves as the bottom-adjacent GND reference plane.
                if is_canonical_6l_inner and lid == 16 and l18_is_gnd_plane:
                    continue
                plist = pours_per_inner.get(lid, [])
                gnd_pours = [p for p in plist if (p.net or "").strip().upper() in gnd_net_names]
                non_gnd_pours = [p for p in plist if (p.net or "").strip().upper() not in gnd_net_names]
                max_gnd_ratio = max(
                    (((p.bbox[2] - p.bbox[0]) * (p.bbox[3] - p.bbox[1])) / board_area for p in gnd_pours),
                    default=0.0,
                )
                if gnd_pours and max_gnd_ratio >= 0.50 and len(non_gnd_pours) <= 2:
                    protected_plane_layers.add(lid)
            if protected_plane_layers:
                top_shield_plane_layers = {min(protected_plane_layers)}
        else:
            protected_plane_layers = {15, 16}
            top_shield_plane_layers = {15}
        inner_tracks = [
            t
            for t in pcb.tracks
            if t.layer_id in protected_plane_layers
            and not (is_six_plus_layer and (t.net or "").strip().upper() in gnd_net_names)
        ]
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
            if reg.layer_id in top_shield_plane_layers and any(k in reg.prohibit_types for k in ("COPPER", "PLANE", "POUR")):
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
                            f"Reference ground plane (layer {reg.layer_id}) keepout cuts reference ground directly under '{des}' (violates ST AN2867 §7.2 / TI SLVA477).",
                            "Keep L1 no-pour if desired, but restore 100% solid reference ground plane under crystals and shielded inductors for Faraday shielding.",
                        )
                        break

    # --- Gate P3: JLCPCB Paid Microvia / Small-Drill Trap ---
    # JLCPCB process tiers: 2-4L free floor = 23.6/11.8 mil (0.60/0.30 mm); 6-20L standard floor = 13.5/7.8 mil (0.35/0.20 mm).
    eff_via_drill = min_free_via_drill_mil if min_free_via_drill_mil is not None else (7.8 if is_six_plus_layer else 11.8)
    eff_via_diam = min_free_via_diam_mil if min_free_via_diam_mil is not None else (13.5 if is_six_plus_layer else 23.6)
    small_vias = [
        v for v in pcb.vias if v.hole_d > 0 and (v.hole_d < eff_via_drill or v.via_d < eff_via_diam)
    ]
    if small_vias:
        v0 = small_vias[0]
        tier_lbl = f"{len(copper_layers) or 6}-layer standard floor (>={eff_via_diam:.1f}/{eff_via_drill:.1f} mil)" if is_six_plus_layer else "4-layer free floor (>=24/12 mil)"
        add_finding(
            "P3_JLCPCB_PAID_MICROVIA",
            "warning",
            f"{len(small_vias)} via(s), first={v0.via_id}",
            v0.x,
            v0.y,
            f"Found {len(small_vias)} via(s) smaller than JLCPCB {tier_lbl}: e.g. {v0.via_d:.1f}/{v0.hole_d:.1f} mil on '{v0.net}'.",
            "Upgrade vias to >= 14.0/8.0 mil (6-20L) or >= 24.0/12.0 mil (2-4L) to avoid laser-microvia fabrication surcharges.",
        )

    # --- Gate P3b: Footprint Thermal Via Min-OD Audit (`v5.2`, catches SYS_LIB 11.81 mil WSON-10 vias) ---
    fp_min_via_od = 13.4 if is_six_plus_layer else 20.0
    small_fp_vias = [
        fv for fv in pcb.footprint_vias if fv.via_d > 0.0 and fv.via_d < fp_min_via_od
    ]
    if small_fp_vias:
        fv0 = small_fp_vias[0]
        fp_tier = f"{len(copper_layers) or 6}L+ stackup min OD (>={fp_min_via_od:.1f} mil)" if is_six_plus_layer else f"4L stackup min OD (>={fp_min_via_od:.1f} mil)"
        add_finding(
            "P3_FOOTPRINT_VIA_MIN_OD",
            "warning",
            f"{len(small_fp_vias)} footprint via(s), first={fv0.via_id}",
            fv0.x,
            fv0.y,
            (
                f"Found {len(small_fp_vias)} embedded footprint thermal via(s) below {fp_tier}: "
                f"e.g. {fv0.via_d:.2f}/{fv0.hole_d:.2f} mil on '{fv0.net or 'UNNET'}' (will fail EasyEDA Pro DRC)."
            ),
            "Widen embedded footprint thermal vias to >= 14.0/8.0 mil (6L+) or >= 20.0/10.0 mil (4L) before native DRC.",
        )

    # --- Gate P4: Reflow Solder-Thieving / Tombstoning & Rotated Small-SMD Via-in-Pad (`v3.9` + `v4.4` 6L+ BGA VIPPO) ---
    from .pcb_metrics import detect_bga_arrays, is_exempt_bga_vippo_pad

    eff_bga_vippo = bga_vippo if bga_vippo is not None else getattr(board_plan, "bga_vippo", None)
    bga_arrays_p4 = detect_bga_arrays(pcb) if is_six_plus_layer else []
    n_cu_p4 = len(copper_layers) or (6 if is_six_plus_layer else 4)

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
            # Large thermal EPADs (min(w,h) >= 75 mil) or compact QFN/DFN center GND/AGND exposed thermal pads
            # (e.g. 2x2mm DFN 31.5x63 mil, 3x3mm QFN 66.9x66.9 mil centered under IC) intentionally require thermal stitching vias.
            fp_u = (comp.footprint_name or "").upper()
            is_qfn_dfn_center_epad = (
                des.upper().startswith("U")
                and (
                    pad.net.upper() in {"GND", "AGND", "PGND", "DGND", "VSS", "VSSA", "AVSS", "DVSS"}
                    or bool(re.match(r"^(?:GND(?:I\d*|[_-]?ISO\w*)?|ISO\w*[_-]?GND)$", pad.net.strip(), re.IGNORECASE))
                )
                and min(pad.width, pad.height) >= 30.0
                and max(pad.width, pad.height) >= 55.0
                and math.hypot(pad.x - comp.x, pad.y - comp.y) <= 15.0
                and (
                    pad.num.upper() in {"EP", "EPAD", "PAD", "THERMAL"}
                    or bool(re.search(r"(?:QFN|DFN|SON|WSON|MLF|[-_]EP\b|[-_]EP\d)", fp_u))
                )
            )
            if min(pad.width, pad.height) >= 75.0 or max(pad.width, pad.height) > 95.0 or is_qfn_dfn_center_epad:
                continue
            # Strict 6L+ 2D BGA VIPPO exemption: NEVER applies to 2-pin passives (0402/0603), QFP, or QFN!
            is_bga_vippo_ok = (not is_two_pin_passive) and is_exempt_bga_vippo_pad(
                bga_arrays_p4, des, pad, n_cu_p4, bga_vippo=eff_bga_vippo
            )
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
                    if is_bga_vippo_ok and math.hypot(v.x - pad.x, v.y - pad.y) <= max(pad.width, pad.height) * 0.55 + 2.0:
                        continue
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
        # Outer 50-Ohm microstrip/CPWG width depends on L1-L2 dielectric thickness:
        # 4L JLC04161H-7628 (H~8.3 mil) -> ~13.5 mil [11.0..16.5]; 6+L / 3313 thin prepreg (H~3.9 mil) -> ~5.9..7.5 mil [4.0..10.5].
        l1_dielectric_mil = None
        for lp in (getattr(pcb, "layer_phys", None) or {}).values():
            mat_u = str(lp.get("material") or "").upper()
            thk = float(lp.get("thickness") or 0.0)
            if thk > 0.0 and ("3313" in mat_u or "1080" in mat_u or "2116" in mat_u):
                l1_dielectric_mil = thk
                break
        thin_rf_prepreg = is_six_plus_layer or (l1_dielectric_mil is not None and l1_dielectric_mil < 5.5)
        rf_w_lo, rf_w_hi = (4.0, 10.5) if thin_rf_prepreg else (11.0, 16.5)
        rf_target_lbl = "6+L/3313 thin-prepreg 50-Ohm target ~5.9..7.5 mil" if thin_rf_prepreg else "JLC 7628 4-layer 50-Ohm CPWG target ~13.5 mil"
        for net, tlist in tracks_by_net.items():
            if RF_NET_RE.search(net):
                bad_w = [t for t in tlist if math.hypot(t.x2 - t.x1, t.y2 - t.y1) > 25.0 and not (rf_w_lo <= t.width <= rf_w_hi)]
                if bad_w:
                    t0 = bad_w[0]
                    add_finding(
                        "P6_RF_IMPEDANCE_WIDTH",
                        "warning",
                        f"{net} ({t0.width:.1f} mil)",
                        (t0.x1 + t0.x2) / 2.0,
                        (t0.y1 + t0.y2) / 2.0,
                        f"RF net '{net}' uses width {t0.width:.1f} mil ({rf_target_lbl}).",
                        "Match RF feedline width to stackup 50-Ohm microstrip/CPWG impedance with zero-stub tangential DNP pads.",
                    )

    non_hs_diff_re = re.compile(r"(?:^|_)(?:XTAL|OSC|XIN|XOUT|CLK32K|MIC\d*|SPK\d*|LOUT|ROUT|AOUT)(?:$|_|[PN\d])", re.IGNORECASE)
    checked_pairs: set[tuple[str, str]] = set()
    for net in list(tracks_by_net.keys()):
        if non_hs_diff_re.search(net):
            continue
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

    # --- Gate P9: High-Speed Layer-Transition Return Via & Multi-Layer Reference Stitching Check ---
    hs_re = re.compile(
        r"(?:CLK|HSE|RMII|RGMII|GMAC|ETH_TX|ETH_RX|MDI|SPI|USB_D|USB3|TYPEC\d?_(?:TX|RX)|4G_D|MDIO|MDC|PCIE|HDMI|MIPI|CSI|DSI|EDP|DP\d?_TX|LPDDR|DDR)",
        re.IGNORECASE,
    )
    hs_pwr_skip_re = re.compile(r"^(?:GND|PGND|AGND|DGND|VCC|VDD|VCCA|VDDA|VBUS|\+?3V3|\+?1V8|\+?1V2|3V3_|1V8_|1V05_)", re.IGNORECASE)
    if is_four_plus_layer and gnd_vias:
        # Spatial index on GND vias for O(1) nearest-neighbor lookup on 3,000+ via SoC boards
        gv_cell = 120.0
        gv_grid: dict[tuple[int, int], list[tuple[float, float]]] = {}
        for gv in gnd_vias:
            gv_grid.setdefault((int(math.floor(gv.x / gv_cell)), int(math.floor(gv.y / gv_cell))), []).append((gv.x, gv.y))

        def _nearest_gnd_via_dist(vx: float, vy: float) -> float:
            cx_g, cy_g = int(math.floor(vx / gv_cell)), int(math.floor(vy / gv_cell))
            best = 1e9
            for r_step in (1, 2):
                for dx in range(-r_step, r_step + 1):
                    for dy in range(-r_step, r_step + 1):
                        for gx, gy in gv_grid.get((cx_g + dx, cy_g + dy), ()):
                            d = math.hypot(gx - vx, gy - vy)
                            if d < best:
                                best = d
                if best < 1e8:
                    return best
            return min(math.hypot(gv.x - vx, gv.y - vy) for gv in gnd_vias)

        unpaired_hs = 0
        ret_limit_mil = 160.0 if is_six_plus_layer else 220.0
        for v in pcb.vias:
            if not v.net or hs_pwr_skip_re.match(v.net) or not hs_re.search(v.net):
                continue
            touched_layers: set[int] = set()
            for t in tracks_by_net.get(v.net, ()):
                if math.hypot(t.x1 - v.x, t.y1 - v.y) < 8.0 or math.hypot(t.x2 - v.x, t.y2 - v.y) < 8.0:
                    touched_layers.add(t.layer_id)
            if len(touched_layers) >= 2:
                min_gnd_d = _nearest_gnd_via_dist(v.x, v.y)
                if min_gnd_d > ret_limit_mil:
                    unpaired_hs += 1
                    if unpaired_hs <= 5:
                        lyrs = "/".join(f"L{x}" for x in sorted(touched_layers))
                        add_finding(
                            "P9_MISSING_RETURN_VIA",
                            "warning",
                            f"VIA({v.net})",
                            v.x,
                            v.y,
                            f"High-speed signal via on '{v.net}' transitions {lyrs} with nearest GND return via {min_gnd_d:.0f} mil away (> {ret_limit_mil:.0f} mil).",
                            "Place a companion GND return stitch via within <= 60..120 mil of the layer-transition via so high-speed return current bridges reference planes cleanly.",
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

    # --- Gate P12: High-Speed Series AC Coupling Capacitor Symmetry & Reference-Plane Cutout Audit ---
    hs_ac_net_re = re.compile(r"(?:PCIE\d*.*_(?:TX|RX)|HDMI\d*_TX|EDP.*TX|DP\d*_TX|TYPEC\d*_(?:TX|RX)|USB3.*_(?:TX|RX)|SATA.*(?:TX|RX))", re.IGNORECASE)
    non_sig_cap_re = re.compile(r"^(?:GND|AGND|PGND|DGND|VCC|VDD|VCCA|VDDA|VBUS)", re.IGNORECASE)
    hs_ac_by_net: dict[str, tuple[str, Any, str]] = {}
    hs_ac_caps_total = 0
    hs_ac_caps_with_cutout = 0
    copper_cutout_regions = [
        reg for reg in pcb.regions if any(k in reg.prohibit_types for k in ("COPPER", "PLANE", "POUR"))
    ]
    for des, comp in sorted(pcb.components.items()):
        if not re.match(r"^C\d+$", des, re.IGNORECASE) or len(comp.pads) != 2:
            continue
        cnets = [p.net.strip() for p in comp.pads if p.net and p.net.strip()]
        if len(cnets) != 2 or any(non_sig_cap_re.match(cn) for cn in cnets):
            continue
        hs_sides = [cn for cn in cnets if hs_ac_net_re.search(cn)]
        if not hs_sides:
            continue
        hs_ac_caps_total += 1
        has_cutout = any(
            reg.bbox[0] - 25.0 <= comp.x <= reg.bbox[2] + 25.0 and reg.bbox[1] - 25.0 <= comp.y <= reg.bbox[3] + 25.0
            for reg in copper_cutout_regions
        )
        if has_cutout:
            hs_ac_caps_with_cutout += 1
        val_norm = (comp.value or comp.mpn or "").strip().upper().replace(" ", "")
        for sn in hs_sides:
            hs_ac_by_net[sn] = (des, comp, val_norm)
        # On 6+L boards, warn if >=0402 high-speed AC coupling cap lacks an adjacent reference-plane anti-pad cutout
        if is_six_plus_layer and not has_cutout and re.search(r"(?:0402|0603|0805)", comp.footprint_name or ""):
            add_finding(
                "P12_HS_AC_CAP_NO_CUTOUT",
                "warning",
                f"{des} ({hs_sides[0]})",
                comp.x,
                comp.y,
                f"High-speed AC coupling capacitor '{des}' ({comp.footprint_name}) on '{hs_sides[0]}' lacks an adjacent-layer reference cutout REGION to compensate pad capacitance.",
                "Add a copper-prohibit cutout on the immediate reference layer beneath 0402+ AC coupling pads (or use 0201) to keep 85/100-Ohm continuity.",
            )

    # Check differential-pair symmetry of AC coupling capacitors (`_P` / `_N` must both carry matched-value series caps)
    seen_ac_bases: set[str] = set()
    for net_a, (des_a, comp_a, val_a) in sorted(hs_ac_by_net.items()):
        m_dp = re.match(r"^(.*?)(_P|_N|P|N)$", net_a)
        if not m_dp:
            continue
        base, suf = m_dp.group(1), m_dp.group(2)
        mate_suf = {"_P": "_N", "_N": "_P", "P": "N", "N": "P"}[suf]
        mate = base + mate_suf
        if base in seen_ac_bases or mate not in pcb.nets:
            continue
        seen_ac_bases.add(base)
        if mate not in hs_ac_by_net:
            add_finding(
                "P12_HS_AC_COUPLING_ASYMMETRIC",
                "error",
                f"{net_a} / {mate}",
                comp_a.x,
                comp_a.y,
                f"High-speed diff pair '{net_a}' has series AC coupling cap '{des_a}', but mate '{mate}' is missing its symmetric AC coupling cap!",
                "Place identical-package, identical-capacitance (e.g. 100nF/220nF 0201) AC coupling capacitors symmetrically on both P and N legs.",
            )
        else:
            des_b, _comp_b, val_b = hs_ac_by_net[mate]
            if val_a and val_b and val_a != val_b:
                add_finding(
                    "P12_HS_AC_COUPLING_MISMATCH",
                    "error",
                    f"{des_a}({val_a}) vs {des_b}({val_b})",
                    comp_a.x,
                    comp_a.y,
                    f"High-speed diff pair '{net_a}/{mate}' has mismatched AC coupling caps: {des_a}={val_a} vs {des_b}={val_b}.",
                    "Use identical capacitance and package size on both legs of every AC-coupled differential lane.",
                )

    # --- Gate P13: Onboard Ceramic / PCB Antenna Copper Keepout Audit (`v3.11`) ---
    # Ceramic chip antennas (e.g. ANT3216LL00R2400A) and PCB trace antennas require an all-layer (L12) or
    # adjacent-plane copper PROHIBIT keepout region under/around the radiator; solid ground underneath detunes RF.
    ant_cu_layers = {1, 2} | copper_layers
    ant_keepout_regions = [
        r for r in pcb.regions
        if r.layer_id in ({12} | ant_cu_layers)
        and any(k in r.prohibit_types for k in ("COPPER", "PLANE", "POUR"))
    ]
    antennas_detected = 0
    antennas_with_keepout = 0
    chip_ant_re = re.compile(r"(?:ANT[-_]?SMD|ANT3216|ANT2450|2400A|PCB[-_]?ANT|CHIP[-_]?ANT|2\.4G[-_]?ANT)", re.IGNORECASE)
    for des, comp in pcb.components.items():
        ident = f"{comp.mpn} {comp.footprint_name} {comp.value}"
        if not (chip_ant_re.search(ident) or (des.upper().startswith("ANT") and "IPEX" not in ident.upper() and "SMA" not in ident.upper())):
            continue
        antennas_detected += 1
        ab = (comp.bbox[0] - 25.0, comp.bbox[1] - 25.0, comp.bbox[2] + 25.0, comp.bbox[3] + 25.0)
        has_ko = any(
            (r.layer_id == 12 or r.layer_id == 15 or r.layer_id == comp.layer_id)
            and _bboxes_overlap(ab, r.bbox)
            for r in ant_keepout_regions
        )
        if has_ko:
            antennas_with_keepout += 1
        else:
            has_underlying_pour = any(
                p.layer_id in ant_cu_layers and _bboxes_overlap(comp.bbox, p.bbox)
                for p in (*pcb.pours, *getattr(pcb, "fills", ()))
            )
            if has_underlying_pour:
                add_finding(
                    "P13_RF_ANTENNA_NO_KEEPOUT",
                    "error",
                    f"{des} ({comp.mpn or comp.footprint_name})",
                    comp.x,
                    comp.y,
                    f"Onboard RF antenna '{des}' ({comp.mpn or comp.footprint_name}) sits over copper pour with NO all-layer/GND copper PROHIBIT keepout region!",
                    "Add a Multi-Layer (layerId=12) COPPER PROHIBIT region covering the antenna clearance zone per antenna datasheet.",
                )

    # --- Gate P14: Decoupling Capacitor Placement & GND Return Via Audit (`v4.0`) ---
    decap_pwr_re = re.compile(
        r"^(?:VCC|VDD|AVDD|DVDD|PVDD|VBAT|VBUS|\+?3V3|\+?5V|\+?1V8|\+?1V2|\+?2V5)",
        re.IGNORECASE,
    )
    decap_gnd_re = re.compile(r"^(?:GND|DGND|AGND|PGND|VSS)", re.IGNORECASE)
    ic_power_pads: dict[str, list[tuple[float, float]]] = {}
    inductor_power_pads: dict[str, list[tuple[float, float, float, float]]] = {}
    for des, comp in pcb.components.items():
        des_u = des.strip().upper()
        if re.match(r"^U\d+", des, re.IGNORECASE) and len(comp.pads) >= 4:
            for pad in comp.pads:
                pnet = (pad.net or "").strip()
                if pnet and decap_pwr_re.match(pnet) and not decap_gnd_re.match(pnet):
                    ic_power_pads.setdefault(pnet.upper(), []).append((pad.x, pad.y))
        elif des_u.startswith("L") and not des_u.startswith(("LED", "LCD", "LOGO")):
            for pad in comp.pads:
                pnet = (pad.net or "").strip()
                if pnet and decap_pwr_re.match(pnet) and not decap_gnd_re.match(pnet):
                    inductor_power_pads.setdefault(pnet.upper(), []).append(
                        (pad.x - pad.width * 0.5, pad.y - pad.height * 0.5, pad.x + pad.width * 0.5, pad.y + pad.height * 0.5)
                    )

    gnd_via_pts: list[tuple[float, float]] = [
        (v.x, v.y) for v in pcb.vias if v.net and decap_gnd_re.match(v.net.strip())
    ]
    for comp in pcb.components.values():
        for pad in comp.pads:
            if pad.net and decap_gnd_re.match(pad.net.strip()) and (pad.layer_id == 12 or pad.hole_d > 0.0):
                gnd_via_pts.append((pad.x, pad.y))

    decap_checked = 0
    decap_far_ic = 0
    decap_far_via = 0
    decap_smps_exempt = 0
    for des, comp in pcb.components.items():
        if not re.match(r"^C\d+", des, re.IGNORECASE) or len(comp.pads) != 2:
            continue
        p0, p1 = comp.pads[0], comp.pads[1]
        n0, n1 = (p0.net or "").strip(), (p1.net or "").strip()
        if decap_gnd_re.match(n0) and decap_pwr_re.match(n1) and not decap_gnd_re.match(n1):
            gnd_pad, pwr_pad = p0, p1
        elif decap_gnd_re.match(n1) and decap_pwr_re.match(n0) and not decap_gnd_re.match(n0):
            gnd_pad, pwr_pad = p1, p0
        else:
            continue
        decap_checked += 1
        pwr_key = pwr_pad.net.strip().upper()
        ind_boxes = inductor_power_pads.get(pwr_key)
        pwr_box = (
            pwr_pad.x - pwr_pad.width * 0.5,
            pwr_pad.y - pwr_pad.height * 0.5,
            pwr_pad.x + pwr_pad.width * 0.5,
            pwr_pad.y + pwr_pad.height * 0.5,
        )
        is_smps_output_cap = bool(
            ind_boxes and min(_bbox_gap(pwr_box, lbox) for lbox in ind_boxes) <= 220.0
        )
        if is_smps_output_cap:
            decap_smps_exempt += 1
        ic_pts = ic_power_pads.get(pwr_key)
        if ic_pts and not is_smps_output_cap:
            min_d = min(math.hypot(pwr_pad.x - ix, pwr_pad.y - iy) for ix, iy in ic_pts)
            if min_d > 320.0:
                decap_far_ic += 1
                if decap_far_ic <= 12:
                    add_finding(
                        "P14_DECAP_TOO_FAR",
                        "warning",
                        f"{des} ({pwr_pad.net})",
                        comp.x,
                        comp.y,
                        f"Decoupling cap '{des}' on '{pwr_pad.net}' is {min_d:.1f} mil ({min_d * 0.0254:.2f} mm) from nearest IC power pin (> 320 mil).",
                        "Move decoupling capacitor closer to the target IC VDD/VCC pin (ideally <= 120 mil) to minimize loop inductance.",
                    )
        if len(copper_layers) >= 4 and len(pcb.tracks) > 20 and gnd_pad.layer_id in {1, 2} and gnd_pad.hole_d <= 0.0:
            if not gnd_via_pts:
                decap_far_via += 1
                if decap_far_via <= 12:
                    add_finding(
                        "P14_DECAP_GND_VIA_FAR",
                        "warning",
                        f"{des}.{gnd_pad.num} ({gnd_pad.net})",
                        gnd_pad.x,
                        gnd_pad.y,
                        f"SMD decoupling cap '{des}' GND pad has no GND via or through-hole return on this 4L+ board.",
                        "Drop a dedicated GND stitching via within 50-100 mil of the capacitor GND pad directly to the reference plane.",
                    )
            else:
                min_vd = min(math.hypot(gnd_pad.x - vx, gnd_pad.y - vy) for vx, vy in gnd_via_pts)
                if min_vd > 180.0:
                    decap_far_via += 1
                    if decap_far_via <= 12:
                        add_finding(
                            "P14_DECAP_GND_VIA_FAR",
                            "warning",
                            f"{des}.{gnd_pad.num} ({gnd_pad.net})",
                            gnd_pad.x,
                            gnd_pad.y,
                            f"Decoupling cap '{des}' GND pad is {min_vd:.1f} mil ({min_vd * 0.0254:.2f} mm) from nearest GND via (> 180 mil).",
                            "Place a GND via close to the capacitor ground pad to keep the high-frequency return loop tight.",
                        )

    # --- Gate P15: Acute Acid-Trap (< 85 deg) & High-Speed 90 deg Corner Audit (`v4.0`) ---
    hs_corner_re = re.compile(
        r"(?:USB_(?!VBUS\b|5V\b|5V_|CC\d?\b|ID\b|PWR|EN\b|FLT\b)|USB\d+_D|ETH|MIPI|CLK|OSC|XTAL|RF|ANT|SDMMC|QSPI|DDR|HDMI|PCIE|_P$|_N$|DP$|DM$)",
        re.IGNORECASE,
    )
    anchor_pts: set[tuple[int, int]] = set()
    for comp in pcb.components.values():
        for pad in comp.pads:
            anchor_pts.add((round(pad.x * 2.0), round(pad.y * 2.0)))
    for via in pcb.vias:
        anchor_pts.add((round(via.x * 2.0), round(via.y * 2.0)))

    adj_by_layer_net: dict[tuple[int, str], dict[tuple[int, int], list[tuple[float, float, float, float]]]] = {}
    for tr in pcb.tracks:
        seg_len = math.hypot(tr.x2 - tr.x1, tr.y2 - tr.y1)
        if seg_len < 6.0:
            continue
        k1 = (round(tr.x1 * 2.0), round(tr.y1 * 2.0))
        k2 = (round(tr.x2 * 2.0), round(tr.y2 * 2.0))
        if k1 == k2:
            continue
        bucket = adj_by_layer_net.setdefault((tr.layer_id, tr.net or ""), {})
        bucket.setdefault(k1, []).append((tr.x1, tr.y1, tr.x2, tr.y2))
        bucket.setdefault(k2, []).append((tr.x2, tr.y2, tr.x1, tr.y1))

    acute_count = 0
    hs_right_count = 0
    for (lid, tnet), verts in adj_by_layer_net.items():
        for vkey, segs in verts.items():
            if len(segs) != 2 or vkey in anchor_pts:
                continue
            vx, vy = segs[0][0], segs[0][1]
            dx1, dy1 = segs[0][2] - vx, segs[0][3] - vy
            dx2, dy2 = segs[1][2] - vx, segs[1][3] - vy
            l1, l2 = math.hypot(dx1, dy1), math.hypot(dx2, dy2)
            if l1 < 1e-6 or l2 < 1e-6:
                continue
            cos_a = max(-1.0, min(1.0, (dx1 * dx2 + dy1 * dy2) / (l1 * l2)))
            angle_deg = math.degrees(math.acos(cos_a))
            if angle_deg < 85.0:
                acute_count += 1
                if acute_count <= 12:
                    add_finding(
                        "P15_ACUTE_TRACE_CORNER",
                        "warning",
                        f"{tnet or 'UNNET'}@L{lid}",
                        vx,
                        vy,
                        f"Acute trace corner {angle_deg:.1f}° on net '{tnet or 'UNNET'}' (L{lid}) may create an acid trap / impedance discontinuity.",
                        "Reroute with two 45° chamfered bends instead of an acute angle.",
                    )
            elif 85.0 <= angle_deg <= 95.0 and tnet and hs_corner_re.search(tnet):
                hs_right_count += 1
                if hs_right_count <= 12:
                    add_finding(
                        "P15_HS_RIGHT_ANGLE_CORNER",
                        "warning",
                        f"{tnet}@L{lid}",
                        vx,
                        vy,
                        f"High-speed net '{tnet}' (L{lid}) has a {angle_deg:.1f}° right-angle bend.",
                        "Replace the 90° bend on high-speed/RF/clock nets with a 45° mitered corner or smooth arc.",
                    )

    # --- Gate P16: ST AN2867 Passive Crystal Inline Sandwich & Zero-Via Topology Hard Gate (`v4.3`) ---
    from .pcb_metrics import discover_crystal_clusters

    xtal_clusters_checked = 0
    xtal_topology_violations = 0
    gnd_pad_re_p16 = re.compile(r"^(?:GND|AGND|PGND|DGND|VSS|VSSA|AVSS|DVSS)$", re.IGNORECASE)
    for cl_x in discover_crystal_clusters(pcb):
        if cl_x.get("kind") != "passive_pi_sandwich":
            continue
        x_des = str(cl_x.get("xtal") or "")
        pic_des = str(cl_x.get("parent_ic") or "")
        cap_a = cl_x.get("cap_a")
        cap_b = cl_x.get("cap_b")
        if x_des not in pcb.components or pic_des not in pcb.components:
            continue
        xtal_clusters_checked += 1
        x_comp = pcb.components[x_des]
        ic_comp = pcb.components[pic_des]
        ic_net_a = str(cl_x.get("ic_net_a") or cl_x.get("net_a") or "")
        ic_net_b = str(cl_x.get("ic_net_b") or cl_x.get("net_b") or "")
        net_a = str(cl_x.get("net_a") or "")
        net_b = str(cl_x.get("net_b") or "")
        pa_ic = next((p for p in ic_comp.pads if p.net == ic_net_a), None)
        pb_ic = next((p for p in ic_comp.pads if p.net == ic_net_b), None)
        mx_ic = 0.5 * (pa_ic.x + pb_ic.x) if (pa_ic and pb_ic) else ic_comp.x
        my_ic = 0.5 * (pa_ic.y + pb_ic.y) if (pa_ic and pb_ic) else ic_comp.y

        vx_ic = x_comp.x - mx_ic
        vy_ic = x_comp.y - my_ic
        dist_x = math.hypot(vx_ic, vy_ic)
        cap_refs = [c for c in (cap_a, cap_b) if c and c in pcb.components]

        # 1) Same-side mounting & IC -> C_L -> X axial sandwich order (reject sideways C_L1—X—C_L2 or reverse IC -> X -> C_L)
        if dist_x > 1.0:
            ux_ic, uy_ic = vx_ic / dist_x, vy_ic / dist_x
            for c_ref in cap_refs:
                c_comp = pcb.components[c_ref]
                if c_comp.layer_id != x_comp.layer_id:
                    xtal_topology_violations += 1
                    add_finding(
                        "P16_XTAL_TOPOLOGY_VIOLATION",
                        "error",
                        f"{x_des}/{c_ref}",
                        c_comp.x,
                        c_comp.y,
                        f"Crystal load cap '{c_ref}' is on L{c_comp.layer_id} opposite crystal '{x_des}' (L{x_comp.layer_id}).",
                        "Keep crystal and both C0G load capacitors on the same outer layer with zero vias.",
                    )
                proj_c = (c_comp.x - mx_ic) * ux_ic + (c_comp.y - my_ic) * uy_ic
                if proj_c <= 0.0 or proj_c >= dist_x - 20.0:
                    xtal_topology_violations += 1
                    add_finding(
                        "P16_XTAL_TOPOLOGY_VIOLATION",
                        "error",
                        f"{x_des}/{c_ref}",
                        c_comp.x,
                        c_comp.y,
                        (
                            f"Passive crystal '{x_des}' violates ST AN2867 inline sandwich order (IC -> C_L -> X): "
                            f"load cap '{c_ref}' projects to {proj_c:.1f} mil vs crystal {dist_x:.1f} mil along IC->X axis "
                            "(sideways flanking or open-stub tail)."
                        ),
                        "Place C_L1/C_L2 strictly between IC OSC pins and crystal X (`IC -> C_L -> X`, zero open stub).",
                    )

        # 2) Back-to-back 'inner-signal, outer-GND' load capacitor polarity check
        if cap_a and cap_b and cap_a in pcb.components and cap_b in pcb.components:
            ca_comp, cb_comp = pcb.components[cap_a], pcb.components[cap_b]
            cm_x = 0.5 * (ca_comp.x + cb_comp.x)
            cm_y = 0.5 * (ca_comp.y + cb_comp.y)
            if math.hypot(ca_comp.x - cb_comp.x, ca_comp.y - cb_comp.y) >= 20.0:
                for c_ref, osc_net in ((cap_a, net_a), (cap_b, net_b)):
                    c_comp = pcb.components[c_ref]
                    p_sig = next((p for p in c_comp.pads if p.net == osc_net), None)
                    p_gnd = next((p for p in c_comp.pads if gnd_pad_re_p16.match(p.net or "")), None)
                    if p_sig is not None and p_gnd is not None:
                        d_sig = math.hypot(p_sig.x - cm_x, p_sig.y - cm_y)
                        d_gnd = math.hypot(p_gnd.x - cm_x, p_gnd.y - cm_y)
                        if d_sig >= d_gnd - 1.0:
                            xtal_topology_violations += 1
                            add_finding(
                                "P16_XTAL_TOPOLOGY_VIOLATION",
                                "error",
                                f"{x_des}/{c_ref}",
                                c_comp.x,
                                c_comp.y,
                                (
                                    f"Crystal load cap '{c_ref}' violates ST AN2867 back-to-back 'inner-signal, outer-GND' "
                                    f"polarity (signal pad {d_sig:.1f} mil from centerline >= GND pad {d_gnd:.1f} mil)."
                                ),
                                "Rotate C_L1 & C_L2 180° back-to-back so both oscillation pads face inward and both GND pads face outward.",
                            )

        # 3) Zero layer-changing vias & same-layer direct routing on passive crystal oscillation nets
        osc_nets = {n for n in (net_a, net_b, ic_net_a, ic_net_b) if n}
        for v_x in pcb.vias:
            if v_x.net in osc_nets:
                xtal_topology_violations += 1
                add_finding(
                    "P16_XTAL_TOPOLOGY_VIOLATION",
                    "error",
                    f"VIA({v_x.net})",
                    v_x.x,
                    v_x.y,
                    f"Passive crystal net '{v_x.net}' ({x_des}) uses a layer-transition via at ({v_x.x:.1f}, {v_x.y:.1f}).",
                    "Route passive crystal oscillation nets 100% on the crystal's outer layer with 0 vias.",
                )
        for onet in sorted(osc_nets):
            otrks = tracks_by_net.get(onet, [])
            if not otrks:
                continue
            wrong_lyrs = sorted({t.layer_id for t in otrks if t.layer_id != x_comp.layer_id})
            if wrong_lyrs:
                t0_x = next(t for t in otrks if t.layer_id != x_comp.layer_id)
                xtal_topology_violations += 1
                add_finding(
                    "P16_XTAL_TOPOLOGY_VIOLATION",
                    "error",
                    f"{x_des}:{onet}",
                    0.5 * (t0_x.x1 + t0_x.x2),
                    0.5 * (t0_x.y1 + t0_x.y2),
                    f"Passive crystal net '{onet}' ({x_des}) routes on layer(s) {wrong_lyrs} instead of L{x_comp.layer_id}.",
                    "Keep passive crystal oscillation traces strictly on the crystal mounting layer.",
                )
            tot_len_x = sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in otrks)
            max_allowed_x = max(550.0, 3.8 * dist_x + 180.0)
            if dist_x > 1.0 and tot_len_x > max_allowed_x:
                xtal_topology_violations += 1
                add_finding(
                    "P16_XTAL_TOPOLOGY_VIOLATION",
                    "error",
                    f"{x_des}:{onet}",
                    x_comp.x,
                    x_comp.y,
                    f"Passive crystal net '{onet}' ({x_des}) has excessive detour length {tot_len_x:.0f} mil (> {max_allowed_x:.0f} mil limit).",
                    "Route direct 45° zero-stub tracks IC -> C_L -> X through the crystal central corridor.",
                )

    # --- Gate P17: Rebuilt POURED Copper Island & Dead-Copper Fragmentation Hard Gate (`v5.3` micro-dot calibrated) ---
    island_rep = _classify_p17_poured_islands(pcb, micro_dot_area_sq_mil=_P17_MICRO_DOT_AREA_SQ_MIL)
    p17_island_errors = int(island_rep["p17_error_count"])
    for item_i, fx_i, fy_i, msg_i, fix_hint_p17 in island_rep["findings"]:
        add_finding(
            "P17_POUR_COPPER_ISLANDS",
            "error",
            item_i,
            fx_i,
            fy_i,
            msg_i,
            fix_hint_p17,
        )
    for item_a, fx_a, fy_a, msg_a, fix_hint_a in island_rep.get("advisories", ()):
        add_finding(
            "P17_OUTER_POUR_ADVISORY",
            "warning",
            item_a,
            fx_a,
            fy_a,
            msg_a,
            fix_hint_a,
        )

    # --- Gate P17b: Pre-Client Inner Split-Pour Boundary Outside-Via/THT Pinch Check (`v5.2`/`v5.3`) ---
    # EasyEDA Pro V4 carves antipads for foreign vias/THT pads INSIDE a pour outline, but does NOT notch
    # the exterior boundary for foreign vias/THT pads sitting strictly OUTSIDE in `[0, radius + clearance)`.
    fab_plan = getattr(board_plan, "fabrication", None) if board_plan is not None else None
    eff_pour_clr = (
        float(fab_plan.copper_clearance_mil)
        if fab_plan is not None and getattr(fab_plan, "copper_clearance_mil", None)
        else (4.5 if is_six_plus_layer else 6.0)
    )
    bx1_b, by1_b, bx2_b, by2_b = pcb.board_bbox
    tht_pads_p17 = [
        (des, p)
        for des, comp in pcb.components.items()
        for p in comp.pads
        if p.layer_id == 12
    ]
    pour_pinch_samples: list[dict[str, Any]] = []
    for pr_b in pcb.pours:
        if not (15 <= int(pr_b.layer_id) <= 46):
            continue
        pts_b = list(pr_b.polygon)
        if len(pts_b) < 3:
            continue
        edges_b = _poly_edges(pts_b)
        interior_edges = [
            (ax, ay, bx, by)
            for ax, ay, bx, by in edges_b
            if not (
                (abs(ax - bx1_b) <= 35.0 and abs(bx - bx1_b) <= 35.0)
                or (abs(ax - bx2_b) <= 35.0 and abs(bx - bx2_b) <= 35.0)
                or (abs(ay - by1_b) <= 35.0 and abs(by - by1_b) <= 35.0)
                or (abs(ay - by2_b) <= 35.0 and abs(by - by2_b) <= 35.0)
            )
        ]
        if not interior_edges:
            continue
        pnet_u = (pr_b.net or "").strip().upper()
        pbx1, pby1, pbx2, pby2 = pr_b.bbox
        for v_p in (*pcb.vias, *pcb.footprint_vias):
            vnet_u = (v_p.net or "").strip().upper()
            if not vnet_u or vnet_u == pnet_u:
                continue
            vr_p = v_p.via_d * 0.5
            limit_p = vr_p + eff_pour_clr
            if not (pbx1 - limit_p <= v_p.x <= pbx2 + limit_p and pby1 - limit_p <= v_p.y <= pby2 + limit_p):
                continue
            if point_in_polygon(v_p.x, v_p.y, pts_b):
                continue
            md_p = min(_seg_point_dist(ax, ay, bx, by, v_p.x, v_p.y) for ax, ay, bx, by in interior_edges)
            if md_p < limit_p:
                gap_cu = md_p - vr_p
                sample = {
                    "pour_name": pr_b.name,
                    "pour_net": pr_b.net,
                    "layer_id": int(pr_b.layer_id),
                    "via_id": v_p.via_id,
                    "via_net": v_p.net,
                    "x": round(v_p.x, 1),
                    "y": round(v_p.y, 1),
                    "edge_dist_mil": round(md_p, 2),
                    "copper_gap_mil": round(gap_cu, 2),
                }
                pour_pinch_samples.append(sample)
                if len(pour_pinch_samples) <= 15:
                    add_finding(
                        "P17_POUR_BOUNDARY_VIA_PINCH",
                        "warning",
                        f"L{pr_b.layer_id}:{pr_b.name} vs VIA({v_p.net})",
                        v_p.x,
                        v_p.y,
                        (
                            f"Foreign via '{v_p.net}' sits outside inner split pour '{pr_b.name}' ({pr_b.net} on L{pr_b.layer_id}) "
                            f"at edge_dist={md_p:.2f} mil (copper gap={gap_cu:.2f} mil < {eff_pour_clr:.1f} mil); "
                            "EasyEDA Pro will not notch the exterior pour edge."
                        ),
                        "Run `pcb-pour --depinch-pours` (or `depinch_split_pour_polygons`) to relief-carve or enclose the foreign via cleanly.",
                    )
        for des_t, p_t in tht_pads_p17:
            tnet_u = (p_t.net or "").strip().upper()
            if not tnet_u or tnet_u == pnet_u:
                continue
            tr_p = max(p_t.width, p_t.height) * 0.5
            limit_t = tr_p + eff_pour_clr
            if not (pbx1 - limit_t <= p_t.x <= pbx2 + limit_t and pby1 - limit_t <= p_t.y <= pby2 + limit_t):
                continue
            if point_in_polygon(p_t.x, p_t.y, pts_b):
                continue
            md_t = min(_seg_point_dist(ax, ay, bx, by, p_t.x, p_t.y) for ax, ay, bx, by in interior_edges)
            if md_t < limit_t:
                gap_cu_t = md_t - tr_p
                sample_t = {
                    "pour_name": pr_b.name,
                    "pour_net": pr_b.net,
                    "layer_id": int(pr_b.layer_id),
                    "via_id": f"tht:{des_t}.{p_t.num}",
                    "via_net": p_t.net,
                    "x": round(p_t.x, 1),
                    "y": round(p_t.y, 1),
                    "edge_dist_mil": round(md_t, 2),
                    "copper_gap_mil": round(gap_cu_t, 2),
                }
                pour_pinch_samples.append(sample_t)
                if len(pour_pinch_samples) <= 15:
                    add_finding(
                        "P17_POUR_BOUNDARY_VIA_PINCH",
                        "warning",
                        f"L{pr_b.layer_id}:{pr_b.name} vs THT({des_t}.{p_t.num}:{p_t.net})",
                        p_t.x,
                        p_t.y,
                        (
                            f"Foreign THT pad '{des_t}.{p_t.num}' ({p_t.net}) sits outside inner split pour '{pr_b.name}' ({pr_b.net} on L{pr_b.layer_id}) "
                            f"at edge_dist={md_t:.2f} mil (copper gap={gap_cu_t:.2f} mil < {eff_pour_clr:.1f} mil); "
                            "EasyEDA Pro will not notch the exterior pour edge."
                        ),
                        "Run `pcb-pour --depinch-pours` (or `depinch_split_pour_polygons`) to relief-carve or enclose the foreign THT pad cleanly.",
                    )

    # --- Gate P18: High-Speed Coupled Differential-Pair Coupling & Serpentine Hygiene (`v4.6` + Wave 7 body-coupling) ---
    p18_pairs: list[dict[str, Any]] = []
    p18_errors = 0
    p18_warnings = 0
    declared_dps: list[Any] = list(getattr(board_plan, "diff_pairs", ()) or ()) if board_plan is not None else []
    if diff_pairs:
        declared_dps.extend(diff_pairs)
    if auto_detect_diff_pairs and not declared_dps:
        seen_auto_dp: set[tuple[str, str]] = set()
        for net_a in sorted(tracks_by_net):
            if non_hs_diff_re.search(net_a):
                continue
            for sp_a, sn_a in DIFF_SUFFIX_PAIRS:
                if net_a.upper().endswith(sp_a):
                    pref_a = net_a[: len(net_a) - len(sp_a)]
                    mate_a = next((m for m in tracks_by_net if m.upper() == (pref_a + sn_a).upper() and m != net_a), None)
                    if mate_a:
                        pk_a = (min(net_a, mate_a), max(net_a, mate_a))
                        if pk_a not in seen_auto_dp:
                            seen_auto_dp.add(pk_a)
                            avg_w_a = sum(t.width for t in tracks_by_net[net_a]) / max(1, len(tracks_by_net[net_a]))
                            declared_dps.append({"pos": net_a, "neg": mate_a, "width_mil": avg_w_a, "gap_mil": max(6.0, avg_w_a), "max_skew_mil": 25.0})
                    break
    if declared_dps and len(pcb.tracks) > 0:
        from .pcb_metrics import compute_diff_pair_coupling_metrics

        all_pcb_pads = [p for c in pcb.components.values() for p in c.pads]
        for dp_p in declared_dps:
            if isinstance(dp_p, dict):
                pos_n = str(dp_p.get("pos") or dp_p.get("pos_net") or dp_p.get("p_net") or "").strip()
                neg_n = str(dp_p.get("neg") or dp_p.get("neg_net") or dp_p.get("n_net") or "").strip()
                w_p18 = float(dp_p.get("width_mil", 6.5) or 6.5)
                g_p18 = float(dp_p.get("gap_mil", 8.0) or 8.0)
                ms_p18 = float(dp_p.get("max_skew_mil", 25.0) or 25.0)
            elif isinstance(dp_p, (list, tuple)) and len(dp_p) >= 2:
                pos_n, neg_n = str(dp_p[0]).strip(), str(dp_p[1]).strip()
                w_p18, g_p18, ms_p18 = 6.5, 8.0, 25.0
            else:
                pos_n = getattr(dp_p, "pos", None) or getattr(dp_p, "pos_net", "")
                neg_n = getattr(dp_p, "neg", None) or getattr(dp_p, "neg_net", "")
                w_p18 = float(getattr(dp_p, "width_mil", 6.5) or 6.5)
                g_p18 = float(getattr(dp_p, "gap_mil", 8.0) or 8.0)
                ms_p18 = float(getattr(dp_p, "max_skew_mil", 25.0) or 25.0)
            if not pos_n or not neg_n:
                continue
            tp_p18 = [t for t in pcb.tracks if t.net == pos_n]
            tn_p18 = [t for t in pcb.tracks if t.net == neg_n]
            if not tp_p18 and not tn_p18:
                continue
            vp_p18 = [v for v in pcb.vias if v.net == pos_n]
            vn_p18 = [v for v in pcb.vias if v.net == neg_n]
            pp_p18 = [p for p in all_pcb_pads if p.net == pos_n]
            pn_p18 = [p for p in all_pcb_pads if p.net == neg_n]
            m18 = compute_diff_pair_coupling_metrics(
                tp_p18, tn_p18, vp_p18, vn_p18, pp_p18, pn_p18,
                width_mil=w_p18, gap_mil=g_p18, max_skew_mil=ms_p18,
            )
            body18 = compute_diff_pair_body_coupling(
                tp_p18, tn_p18, pp_p18, pn_p18, width_mil=w_p18, gap_mil=g_p18
            )
            cpct = float(m18["coupling_pct"])
            body_cpct = float(body18["body_coupled_ratio_pct"])
            eff_cpct = max(cpct, body_cpct) if body18["body_length_mil"] >= 60.0 else cpct
            max_sep18 = float(body18["max_separation_mil"])
            skew_m = float(m18["skew_mil"])
            saw_m = int(m18["sawtooth_micro_segs"])
            # Representative callout location (midpoint of first track or first pad)
            ref_trks = tp_p18 or tn_p18
            fx_18 = 0.5 * (ref_trks[0].x1 + ref_trks[0].x2) if ref_trks else 0.5 * (pcb.board_bbox[0] + pcb.board_bbox[2])
            fy_18 = 0.5 * (ref_trks[0].y1 + ref_trks[0].y2) if ref_trks else 0.5 * (pcb.board_bbox[1] + pcb.board_bbox[3])

            p18_status = "pass"
            if eff_cpct < 35.0 or saw_m >= 28:
                p18_status = "error"
                p18_errors += 1
                reasons_18 = []
                if eff_cpct < 35.0:
                    reasons_18.append(
                        f"parallel coupling {cpct:.1f}% (body={body_cpct:.1f}%, max_sep={max_sep18:.1f} mil) < 35.0% "
                        "(degraded to uncoupled single-ended routing)"
                    )
                if saw_m >= 28:
                    reasons_18.append(f"{saw_m} sawtooth micro-segments (>= 28 caterpillar meander threshold)")
                add_finding(
                    "P18_DIFF_PAIR_COUPLING",
                    "error",
                    f"{pos_n}/{neg_n}",
                    fx_18,
                    fy_18,
                    f"Declared diff pair {pos_n}/{neg_n} failed high-speed coupling gate: {'; '.join(reasons_18)} (skew={skew_m:.1f} mil).",
                    "Route with `pcb-ruler diff_pair` using tight parallel centerline offset + 135-deg phase compensation.",
                )
            elif eff_cpct < 60.0 or skew_m > max(ms_p18 * 1.5, 45.0) or saw_m >= 16:
                p18_status = "warning"
                p18_warnings += 1
                reasons_18 = []
                if eff_cpct < 60.0:
                    reasons_18.append(f"parallel coupling {cpct:.1f}% (body={body_cpct:.1f}%, max_sep={max_sep18:.1f} mil) < 60.0% target")
                if skew_m > max(ms_p18 * 1.5, 45.0):
                    reasons_18.append(f"intra-pair skew {skew_m:.1f} mil > {max(ms_p18 * 1.5, 45.0):.1f} mil")
                if saw_m >= 16:
                    reasons_18.append(f"{saw_m} short micro-segments (>= 16)")
                add_finding(
                    "P18_DIFF_PAIR_COUPLING",
                    "warning",
                    f"{pos_n}/{neg_n}",
                    fx_18,
                    fy_18,
                    f"Declared diff pair {pos_n}/{neg_n} coupling/hygiene warning: {'; '.join(reasons_18)}.",
                    "Inspect pair launch/landing stubs and tighten parallel coupling via `pcb-ruler diff_pair`.",
                )
            p18_pairs.append(
                {
                    "pair": f"{pos_n}/{neg_n}",
                    "coupling_pct": cpct,
                    "coupled_ratio_pct": cpct,
                    "body_coupled_ratio_pct": body_cpct,
                    "max_separation_mil": max_sep18,
                    "median_separation_mil": float(body18["median_separation_mil"]),
                    "skew_mil": skew_m,
                    "max_skew_mil": round(ms_p18, 1),
                    "sawtooth_micro_segs": saw_m,
                    "vias_pos": int(m18["vias_pos"]),
                    "vias_neg": int(m18["vias_neg"]),
                    "status": p18_status,
                }
            )

    p18_summary: dict[str, Any] = {
        "pairs_checked": len(p18_pairs),
        "avg_coupling_pct": round(sum(r["coupling_pct"] for r in p18_pairs) / len(p18_pairs), 1) if p18_pairs else None,
        "min_coupling_pct": round(min(r["coupling_pct"] for r in p18_pairs), 1) if p18_pairs else None,
        "p18_error_count": p18_errors,
        "p18_warning_count": p18_warnings,
        "pairs": p18_pairs,
    }

    # --- Gate P19: Optional High-Speed Intra-Group & Inter-Group Length-Matching Audit (Wave 7) ---
    eff_timing_groups = list(timing_groups or ())
    if not eff_timing_groups and board_plan is not None:
        bp_tg = getattr(board_plan, "timing_groups", None)
        if isinstance(bp_tg, (list, tuple)):
            eff_timing_groups = list(bp_tg)
    timing_group_rep = audit_timing_groups(pcb, eff_timing_groups)
    for g_gate, g_sev, g_item, gx, gy, g_msg, g_fix in timing_group_rep["findings"]:
        add_finding(g_gate, g_sev, g_item, gx, gy, g_msg, g_fix)

    # --- Gate P20: Pure Deterministic Routing Craftsmanship & Native 11.8 mil Slot Audit (Wave 7.2) ---
    # Non-blocking quantitative quality metrics + warnings (never blocks 0-error signoff gate).
    p20_rep = audit_routing_craftsmanship_p20(pcb, timing_groups=eff_timing_groups)
    for p20_item, p20_x, p20_y, p20_msg, p20_fix in p20_rep["findings"]:
        add_finding("P20_ROUTING_CRAFTSMANSHIP", "warning", p20_item, p20_x, p20_y, p20_msg, p20_fix)

    # --- Gate P21: IPC-7351 3-Layer Placement DFM, Mounting-Hole Keepout, Silk Collision & Passive Channel Audit (Wave 7.5) ---
    p21_rep = audit_placement_dfm_p21(pcb)
    for p21_sev, p21_item, p21_x, p21_y, p21_msg, p21_fix in p21_rep["findings"]:
        add_finding("P21_PLACEMENT_DFM_CRAFTSMANSHIP", p21_sev, p21_item, p21_x, p21_y, p21_msg, p21_fix)

    # --- Gate P22: Rounded Board-Outline Overhang & Edge-Connector Hard Gate (Wave 7.5) ---
    p22_rep = audit_board_edge_overhang(pcb, board_plan=board_plan)
    for p22_sev, p22_item, p22_x, p22_y, p22_msg, p22_fix in p22_rep["findings"]:
        add_finding("P22_BOARD_EDGE_AND_OVERHANG", p22_sev, p22_item, p22_x, p22_y, p22_msg, p22_fix)

    # --- Gate P23: Via-over-Foreign-Body / Via-to-Foreign-Pad DFM Gate (Wave 7.5) ---
    p23_rep = audit_via_body_and_pad_dfm(pcb, bga_vippo=bga_vippo)
    for p23_sev, p23_item, p23_x, p23_y, p23_msg, p23_fix in p23_rep["findings"]:
        add_finding("P23_VIA_BODY_AND_PAD_DFM", p23_sev, p23_item, p23_x, p23_y, p23_msg, p23_fix)

    # --- Gates P24/P25 & System Advisories (Buck loop, Power-tier widths, RF antenna, Mounting holes — Wave 7.5) ---
    p24_rep = audit_power_and_system_advisories(pcb, board_plan=board_plan)
    for p24_gate, p24_sev, p24_item, p24_x, p24_y, p24_msg, p24_fix in p24_rep["findings"]:
        add_finding(p24_gate, p24_sev, p24_item, p24_x, p24_y, p24_msg, p24_fix)

    # --- Gate P26: 100% Part 3D Standardization, Passive Package Fragmentation & Anonymous Power Nets (Wave 7.7) ---
    p26_rep = audit_part_standardization_p26(pcb, strict_3d=strict_3d)
    for p26_sev, p26_item, p26_x, p26_y, p26_msg, p26_fix in p26_rep["findings"]:
        add_finding("P26_PART_STANDARDIZATION_AND_3D", p26_sev, p26_item, p26_x, p26_y, p26_msg, p26_fix)

    # --- Wave 7.8 Native Clearance Parity, Acute Tangent Angles & Round-Tune Advisory Telemetry ---
    from .fanout_channel_gate import audit_native_clearance_parity
    from .hs_diff_geometry import audit_acute_tangent_angles, audit_round_tune

    w78_clearance = audit_native_clearance_parity(pcb)
    w78_acute = audit_acute_tangent_angles(pcb)
    w78_round_tune = audit_round_tune(pcb)
    for po in w78_clearance["prohibit_overlaps"][:12]:
        add_finding(
            "P22_BOARD_EDGE_AND_OVERHANG",
            "warning",
            f"W78_PROHIBIT:{po.get('net') or po.get('kind')}",
            float(po.get("x", 0.0) or 0.0),
            float(po.get("y", 0.0) or 0.0),
            f"Wave 7.8 parity: {po.get('message') or 'track/via overlaps PROHIBIT region'}",
            "Reroute track/via outside PROHIBIT keepout polygon or add explicit feedline gap.",
        )
    for oe in w78_clearance["outline_errors"][:12]:
        add_finding(
            "P22_BOARD_EDGE_AND_OVERHANG",
            "warning",
            f"W78_OUTLINE:{oe.get('item') or oe.get('kind')}",
            float(oe.get("x", 0.0) or 0.0),
            float(oe.get("y", 0.0) or 0.0),
            f"Wave 7.8 parity: {oe.get('message') or 'copper/via < 11.8 mil from board outline'}",
            "Move pad/mounting-hole/via inward to maintain >= 11.8 mil clearance from board outline.",
        )

    from .pcb_metrics import compute_layout_health_profile

    layout_health_profile = compute_layout_health_profile(pcb)

    # --- Guarded Outer-Layer GND Pour Verification (Wave 7.6) ---
    outer_gnd_re = re.compile(
        r"^(?:GND|AGND|PGND|DGND|VSS|VSSA|AVSS|DVSS|GND(?:I\d*|[_-]?ISO\w*)?|ISO\w*[_-]?GND)$",
        re.IGNORECASE,
    )
    outer_gnd_pours = [
        pr
        for pr in pcb.pours
        if int(pr.layer_id) in {1, 2} and outer_gnd_re.match((pr.net or "").strip())
    ]
    outer_gnd_layers = sorted({int(pr.layer_id) for pr in outer_gnd_pours})
    outer_keep_island_layers = sorted(
        {int(pr.layer_id) for pr in outer_gnd_pours if bool(getattr(pr, "keep_island", False))}
    )
    guarded_mode_detected = any("GUARDED" in (pr.name or "").upper() for pr in outer_gnd_pours)
    outer_pour_guard_regions_by_layer: dict[int, list[Any]] = {1: [], 2: []}
    for rg_o in pcb.regions:
        # EasyEDA Pro V4.1.128 requires "COPPER" (e.g. ["COPPER", "POUR"]) to carve outer-layer pours
        if int(rg_o.layer_id) in {1, 2} and ({pt.upper() for pt in rg_o.prohibit_types} & {"COPPER", "ALL"}):
            outer_pour_guard_regions_by_layer[int(rg_o.layer_id)].append(rg_o)

    def _pt_in_guard_region(lid_g: int, x_g: float, y_g: float) -> bool:
        for rg_g in outer_pour_guard_regions_by_layer.get(lid_g, ()):
            rx1, ry1, rx2, ry2 = rg_g.bbox
            if rx1 <= x_g <= rx2 and ry1 <= y_g <= ry2:
                pts_rg = getattr(rg_g, "polygon", ()) or ()
                if len(pts_rg) < 3 or point_in_polygon(x_g, y_g, pts_rg, eps=1.0):
                    return True
        return False

    hs_diff_nets_outer_u: set[str] = {
        n.upper()
        for pair in checked_pairs
        for n in pair
    }
    for nk_a, av_a in (getattr(pcb, "net_attrs", None) or {}).items():
        if isinstance(av_a, dict) and str(av_a.get("differentialName") or "").strip():
            hs_diff_nets_outer_u.add(str(nk_a).upper())
    xtal_nets_outer_u: set[str] = set()
    for cl_xo in discover_crystal_clusters(pcb):
        for k_xo in ("net_a", "net_b", "ic_net_a", "ic_net_b"):
            v_xo = str(cl_xo.get(k_xo) or "").strip()
            if v_xo:
                xtal_nets_outer_u.add(v_xo.upper())

    hs_outer_total = 0
    hs_outer_guarded = 0
    xtal_outer_total = 0
    xtal_outer_guarded = 0
    for tr_o in pcb.tracks:
        if int(tr_o.layer_id) not in outer_gnd_layers or not tr_o.net:
            continue
        mx_o, my_o = 0.5 * (tr_o.x1 + tr_o.x2), 0.5 * (tr_o.y1 + tr_o.y2)
        tnet_u = tr_o.net.strip().upper()
        if tnet_u in hs_diff_nets_outer_u:
            hs_outer_total += 1
            if _pt_in_guard_region(int(tr_o.layer_id), mx_o, my_o):
                hs_outer_guarded += 1
        elif tnet_u in xtal_nets_outer_u:
            xtal_outer_total += 1
            if _pt_in_guard_region(int(tr_o.layer_id), mx_o, my_o):
                xtal_outer_guarded += 1

    bx1_g, by1_g, bx2_g, by2_g = pcb.board_bbox
    board_area_cm2 = max(0.01, ((bx2_g - bx1_g) * 0.0254 / 10.0) * ((by2_g - by1_g) * 0.0254 / 10.0))
    gnd_via_count_outer = sum(
        1 for v_g in (*pcb.vias, *pcb.footprint_vias) if outer_gnd_re.match((v_g.net or "").strip())
    )
    gnd_via_density_cm2 = round(gnd_via_count_outer / board_area_cm2, 2)
    dead_islands_outer = sum(
        int(rec_l.get("dead_islands", 0))
        for rec_l in island_rep.get("by_layer", {}).values()
        if int(rec_l.get("layer_id", 0)) in {1, 2}
    )

    if outer_keep_island_layers:
        add_finding(
            "P17_OUTER_POUR_KEEP_ISLAND",
            "warning",
            f"L{outer_keep_island_layers}:GND_POUR",
            round(0.5 * (bx1_g + bx2_g), 1),
            round(0.5 * (by1_g + by2_g), 1),
            f"Outer-layer GND pour on layer(s) {outer_keep_island_layers} has keep_island=True, risking unanchored dead copper.",
            "Set keep_island=False (or outer_layer_gnd_pour='guarded') to remove dead outer copper islands cleanly.",
        )
    if guarded_mode_detected and (
        (hs_outer_total > 0 and hs_outer_guarded < hs_outer_total)
        or (xtal_outer_total > 0 and xtal_outer_guarded < xtal_outer_total)
    ):
        add_finding(
            "P17_GUARDED_OUTER_POUR_GAP",
            "warning",
            f"L{outer_gnd_layers}:GUARDED_POUR",
            round(0.5 * (bx1_g + bx2_g), 1),
            round(0.5 * (by1_g + by2_g), 1),
            (
                f"Guarded outer GND pour has unguarded outer segments "
                f"(HS diff guarded {hs_outer_guarded}/{hs_outer_total}, crystal guarded {xtal_outer_guarded}/{xtal_outer_total})."
            ),
            "Regenerate guarded outer GND pour regions after adding new outer-layer differential or crystal tracks.",
        )

    outer_layer_gnd_pour_summary = {
        "outer_gnd_pour_layers": outer_gnd_layers,
        "guarded_mode_detected": guarded_mode_detected,
        "keep_island_enabled_layers": outer_keep_island_layers,
        "hs_diff_tracks_outer": hs_outer_total,
        "hs_diff_tracks_guarded": hs_outer_guarded,
        "crystal_tracks_outer": xtal_outer_total,
        "crystal_tracks_guarded": xtal_outer_guarded,
        "gnd_vias_total": gnd_via_count_outer,
        "gnd_via_density_per_cm2": gnd_via_density_cm2,
        "dead_islands_outer": dead_islands_outer,
    }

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
                "Run `agent-eda pcb-route --engine builtin` (or fix congested placement) until unrouted_nets == 0.",
            )

    errors = [f for f in findings if f["severity"] == "error"]
    warnings = [f for f in findings if f["severity"] == "warning"]
    bx1, by1, bx2, by2 = pcb.board_bbox

    from .pcb_macros import score_pcb_layout

    eff_edge_overhang = (
        bool(getattr(board_plan, "edge_overhang_allow", True))
        if board_plan is not None
        else True
    )
    layout_score_out = dict(score_pcb_layout(pcb, edge_overhang_allow=eff_edge_overhang))
    if errors:
        # Never report a misleading 100 / CARBON / GOOD score when hard physical audit errors exist!
        from .pcb_metrics import normalize_layout_score_grade

        penalty = min(65, 15 * len(errors))
        layout_score_out["score"] = max(0, min(int(layout_score_out.get("score", 100)) - penalty, 79))
        layout_score_out["hard_blocked"] = True
        layout_score_out = normalize_layout_score_grade(layout_score_out)

    return {
        "passed": len(errors) == 0,
        "pcb_title": pcb.title,
        "layout_score": layout_score_out,
        "summary": {
            "board_size_mil": [round(bx2 - bx1, 1), round(by2 - by1, 1)],
            "board_size_mm": [round((bx2 - bx1) * 0.0254, 2), round((by2 - by1) * 0.0254, 2)],
            "edge_overhang_allow": eff_edge_overhang,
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
            "fills": len(getattr(pcb, "fills", ())),
            "poured_polygons": pcb.poured_count,
            "poured_islands_audit": {
                "raw_islands_total": island_rep["raw_islands_total"],
                "filled_islands_total": island_rep["filled_islands_total"],
                "dead_islands_total": island_rep["dead_islands_total"],
                "unstitched_islands_total": island_rep["unstitched_islands_total"],
                "tiny_slivers_total": island_rep["tiny_slivers_total"],
                "micro_dots_ignored_total": island_rep["micro_dots_ignored_total"],
                "micro_dot_area_threshold_sq_mil": island_rep["micro_dot_area_threshold_sq_mil"],
                "p17_error_count": p17_island_errors,
                "p17_advisory_count": int(island_rep.get("p17_advisory_count", 0)),
            },
            "pour_boundary_pinch_audit": {
                "count": len(pour_pinch_samples),
                "clearance_mil": eff_pour_clr,
                "samples": pour_pinch_samples[:15],
            },
            "footprint_via_audit": {
                "checked": len(pcb.footprint_vias),
                "min_od_limit_mil": fp_min_via_od,
                "violations": len(small_fp_vias),
            },
            "isolation_audit": {
                "domains_detected": {d: sorted(ns) for d, ns in sorted(iso_domains.items())},
                "primary_to_isolated_min_mil": primary_to_iso_min,
                "inter_isolated_min_mil": inter_iso_min,
                "min_clearance_by_layer_mil": iso_min_by_layer,
                "domain_via_leaks": domain_via_leak_count,
                "iso_clearance_limit_mil": iso_clearance_mil,
                "inter_iso_clearance_limit_mil": inter_iso_clearance_mil,
            },
            "xtal_topology_audit": {
                "passive_clusters_checked": xtal_clusters_checked,
                "p16_violation_count": xtal_topology_violations,
            },
            "diff_pair_coupling_summary": p18_summary,
            "timing_group_summary": {
                "groups_checked": timing_group_rep["groups_checked"],
                "error_count": timing_group_rep["error_count"],
                "groups": timing_group_rep["groups"],
            },
            "resolved_layer_roles": {str(k): v for k, v in sorted(resolved_layer_roles.items())},
            "hs_ac_coupling": {
                "series_caps_detected": hs_ac_caps_total,
                "caps_with_reference_cutout": hs_ac_caps_with_cutout,
            },
            "rf_antenna_keepout": {
                "antennas_detected": antennas_detected,
                "antennas_with_keepout": antennas_with_keepout,
            },
            "decoupling_audit": {
                "caps_checked": decap_checked,
                "far_from_ic_count": decap_far_ic,
                "far_gnd_via_count": decap_far_via,
                "smps_output_caps_exempted": decap_smps_exempt,
            },
            "corner_audit": {
                "acute_count": acute_count,
                "hs_right_angle_count": hs_right_count,
            },
            "routing_craftsmanship_p20": p20_rep["summary"],
            "placement_dfm_p21": p21_rep["summary"],
            "board_edge_overhang_p22": p22_rep["summary"],
            "via_body_pad_dfm_p23": p23_rep["summary"],
            "power_and_advisories": p24_rep["summary"],
            "part_standardization_p26": p26_rep["summary"],
            "native_clearance_parity_w78": {
                "ok": w78_clearance["ok"],
                "error_count": w78_clearance["error_count"],
                "warning_count": w78_clearance["warning_count"],
                "outline_error_count": len(w78_clearance["outline_errors"]),
                "outline_advisory_count": len(w78_clearance["outline_advisories"]),
                "prohibit_overlap_count": len(w78_clearance["prohibit_overlaps"]),
                "track_via_error_count": len(w78_clearance["track_via_errors"]),
                "hole_copper_error_count": len(w78_clearance["hole_copper_errors"]),
            },
            "acute_tangent_angles_w78": {
                "ok": w78_acute["ok"],
                "acute_count": w78_acute["acute_count"],
            },
            "round_tune_w78": {
                "ok": w78_round_tune["ok"],
                "flat_top_count": w78_round_tune["flat_top_count"],
            },
            "layout_health_profile": layout_health_profile,
            "outer_layer_gnd_pour": outer_layer_gnd_pour_summary,
            "hv_nets_detected": sorted(hv_nets),
            "error_count": len(errors),
            "warning_count": len(warnings),
        },
        "findings": findings,
    }


def _manhattan_mst_mil(pts: list[tuple[float, float]]) -> float:
    """Exact Manhattan Minimum Spanning Tree lower bound for multi-drop signal nets."""
    n = len(pts)
    if n < 2:
        return 0.0
    if n == 2:
        return abs(pts[0][0] - pts[1][0]) + abs(pts[0][1] - pts[1][1])
    in_tree = [False] * n
    dist = [float("inf")] * n
    dist[0] = 0.0
    total = 0.0
    for _ in range(n):
        u = min((i for i in range(n) if not in_tree[i]), key=lambda i: dist[i])
        in_tree[u] = True
        total += dist[u]
        ux, uy = pts[u]
        for v in range(n):
            if not in_tree[v]:
                d = abs(ux - pts[v][0]) + abs(uy - pts[v][1])
                if d < dist[v]:
                    dist[v] = d
    return total


def audit_routing_craftsmanship_p20(
    pcb: ParsedPcb,
    *,
    timing_groups: list[dict[str, Any]] | None = None,
    slot_clearance_mil: float = 11.8,
) -> dict[str, Any]:
    """Gate P20: Pure deterministic routing craftsmanship & native 11.8 mil slot clearance audit (Wave 7.2).

    Measures 4 objective, zero-black-box metrics:
      1. `off_45_segments`: tracks > 12 mil deviating > 2.0 deg from 0/45/90/135 deg (exempts short BGA dogbones).
      2. `staircase_clusters`: >= 3 consecutive short (< 15 mil) alternating zigzag segments on a net chain.
      3. `excessive_detour_nets`: non-length-matched signal nets with copper length > 2.4x Manhattan span AND > 600 mil excess.
      4. `slot_clearance_violations`: tracks/vias/foreign pads within < 11.8 mil of cutouts or footprint_holes.
    """
    from .pcb_metrics import (
        GND_NET_RE,
        NATIVE_SLOT_CLEARANCE_MIL,
        NC_NET_RE,
        PWR_NET_RE,
        audit_slot_clearances,
    )

    eff_slot_clr = float(slot_clearance_mil if slot_clearance_mil > 0 else NATIVE_SLOT_CLEARANCE_MIL)

    # Index fine-pitch BGA / small pads and vias for exact short dogbone exemption
    fine_pads_by_net: dict[str, list[PcbPad]] = {}
    all_pads_by_net: dict[str, list[PcbPad]] = {}
    for comp in pcb.components.values():
        for p in comp.pads:
            nu = (p.net or "").strip().upper()
            if not nu or NC_NET_RE.match(nu):
                continue
            all_pads_by_net.setdefault(nu, []).append(p)
            pshape = str(getattr(p, "pad_shape", "RECT") or "RECT").upper()
            if max(p.width, p.height) <= 18.0 or pshape in {"CIRCLE", "ELLIPSE"}:
                fine_pads_by_net.setdefault(nu, []).append(p)

    vias_by_net: dict[str, list[tuple[float, float, float]]] = {}
    for v in (*pcb.vias, *pcb.footprint_vias):
        nu = (v.net or "").strip().upper()
        if nu:
            vias_by_net.setdefault(nu, []).append((v.x, v.y, 0.5 * v.via_d))

    def _near_pad(px: float, py: float, plist: list[PcbPad], lid: int) -> bool:
        for p in plist:
            if p.layer_id in {lid, 12} and abs(px - p.x) <= 0.5 * p.width + 2.5 and abs(py - p.y) <= 0.5 * p.height + 2.5:
                return True
        return False

    def _near_via(px: float, py: float, vlist: list[tuple[float, float, float]]) -> bool:
        return any(math.hypot(px - vx, py - vy) <= vr + 2.5 for vx, vy, vr in vlist)

    # 1. `off_45_segments`
    off_45_segments: list[dict[str, Any]] = []
    for tr in pcb.tracks:
        dx, dy = tr.x2 - tr.x1, tr.y2 - tr.y1
        seg_len = math.hypot(dx, dy)
        if seg_len <= 12.0:
            continue
        ang = math.degrees(math.atan2(dy, dx)) % 180.0
        rem = ang % 45.0
        dev = min(rem, 45.0 - rem)
        if dev <= 2.0:
            continue
        nu = (tr.net or "").strip().upper()
        # Exempt legitimate short BGA dogbones (e.g. anisotropic 0.80x0.50mm 32-deg centroid fanout) & short pad-to-via stubs
        if seg_len <= 34.0:
            fp_n = fine_pads_by_net.get(nu, [])
            v_n = vias_by_net.get(nu, [])
            p1_fp = _near_pad(tr.x1, tr.y1, fp_n, tr.layer_id)
            p2_fp = _near_pad(tr.x2, tr.y2, fp_n, tr.layer_id)
            p1_v = _near_via(tr.x1, tr.y1, v_n)
            p2_v = _near_via(tr.x2, tr.y2, v_n)
            if (p1_fp and p2_v) or (p2_fp and p1_v):
                continue
        if seg_len <= 24.0:
            ap_n = all_pads_by_net.get(nu, [])
            v_n = vias_by_net.get(nu, [])
            e1_anc = _near_pad(tr.x1, tr.y1, ap_n, tr.layer_id) or _near_via(tr.x1, tr.y1, v_n)
            e2_anc = _near_pad(tr.x2, tr.y2, ap_n, tr.layer_id) or _near_via(tr.x2, tr.y2, v_n)
            if e1_anc and e2_anc:
                continue
        off_45_segments.append(
            {
                "net": tr.net,
                "layer_id": int(tr.layer_id),
                "track_id": tr.track_id,
                "length_mil": round(seg_len, 2),
                "angle_deg": round(ang, 2),
                "deviation_deg": round(dev, 2),
                "x": round(0.5 * (tr.x1 + tr.x2), 2),
                "y": round(0.5 * (tr.y1 + tr.y2), 2),
            }
        )

    # 2. `staircase_clusters`: >= 3 consecutive short (< 15 mil) alternating zigzag segments
    def _vk(x: float, y: float) -> tuple[int, int]:
        return (int(round(x * 10.0)), int(round(y * 10.0)))

    trks_by_nl: dict[tuple[str, int], list[PcbTrack]] = {}
    disp_net: dict[str, str] = {}
    for tr in pcb.tracks:
        nu = (tr.net or "").strip().upper()
        trks_by_nl.setdefault((nu, int(tr.layer_id)), []).append(tr)
        disp_net.setdefault(nu, tr.net)

    staircase_clusters: list[dict[str, Any]] = []
    for (nu, lid), tlist in sorted(trks_by_nl.items()):
        if len(tlist) < 3:
            continue
        adj: dict[tuple[int, int], list[int]] = {}
        vcoords: dict[tuple[int, int], tuple[float, float]] = {}
        for ti, tr in enumerate(tlist):
            k1, k2 = _vk(tr.x1, tr.y1), _vk(tr.x2, tr.y2)
            if k1 == k2:
                continue
            vcoords[k1] = (tr.x1, tr.y1)
            vcoords[k2] = (tr.x2, tr.y2)
            adj.setdefault(k1, []).append(ti)
            adj.setdefault(k2, []).append(ti)

        pinned = {vk for vk, inc in adj.items() if len(inc) != 2}
        visited_t: set[int] = set()
        chains_pts: list[list[tuple[float, float]]] = []
        for svk in list(pinned) + [vk for vk in adj if vk not in pinned]:
            for first_ti in adj[svk]:
                if first_ti in visited_t:
                    continue
                pts_c = [vcoords[svk]]
                cur_vk = svk
                cur_ti = first_ti
                while True:
                    visited_t.add(cur_ti)
                    tr = tlist[cur_ti]
                    k1, k2 = _vk(tr.x1, tr.y1), _vk(tr.x2, tr.y2)
                    nxt_vk = k2 if cur_vk == k1 else k1
                    pts_c.append(vcoords[nxt_vk])
                    if nxt_vk in pinned or nxt_vk == svk:
                        break
                    nxt = [ti for ti in adj[nxt_vk] if ti not in visited_t]
                    if not nxt:
                        break
                    cur_vk = nxt_vk
                    cur_ti = nxt[0]
                if len(pts_c) >= 4:
                    chains_pts.append(pts_c)

        for pts_c in chains_pts:
            m_seg = len(pts_c) - 1
            lens_c = [math.hypot(pts_c[i + 1][0] - pts_c[i][0], pts_c[i + 1][1] - pts_c[i][1]) for i in range(m_seg)]
            i = 0
            while i < m_seg:
                if lens_c[i] >= 15.0:
                    i += 1
                    continue
                j = i
                while j < m_seg and lens_c[j] < 15.0:
                    j += 1
                run_len = j - i
                if run_len >= 3:
                    # Check consecutive turns inside run [i .. j-1]
                    turn_signs: list[int] = []
                    turn_dots: list[float] = []
                    for k in range(i, j - 1):
                        a, b, c = pts_c[k], pts_c[k + 1], pts_c[k + 2]
                        u1x, u1y = b[0] - a[0], b[1] - a[1]
                        u2x, u2y = c[0] - b[0], c[1] - b[1]
                        l1, l2 = math.hypot(u1x, u1y), math.hypot(u2x, u2y)
                        if l1 < 1e-6 or l2 < 1e-6:
                            continue
                        dot = (u1x * u2x + u1y * u2y) / (l1 * l2)
                        cross = (u1x * u2y - u1y * u2x) / (l1 * l2)
                        if dot < 0.98 and abs(cross) > 0.15:
                            turn_signs.append(1 if cross > 0.0 else -1)
                            turn_dots.append(dot)
                    has_alternating = any(
                        turn_signs[t] * turn_signs[t + 1] < 0 for t in range(len(turn_signs) - 1)
                    )
                    # Exempt legitimate 135-deg chamfered length-matching / phase-comp serpentines:
                    # collinear entry & exit trunk returning to exact same rail with all obtuse (>=135 deg) bends.
                    is_collinear_135_serpentine = False
                    if has_alternating and i > 0 and j < m_seg and turn_dots and all(d > 0.5 for d in turn_dots):
                        inx, iny = pts_c[i][0] - pts_c[i - 1][0], pts_c[i][1] - pts_c[i - 1][1]
                        oux, ouy = pts_c[j + 1][0] - pts_c[j][0], pts_c[j + 1][1] - pts_c[j][1]
                        chx, chy = pts_c[j][0] - pts_c[i][0], pts_c[j][1] - pts_c[i][1]
                        lin = math.hypot(inx, iny)
                        lou = math.hypot(oux, ouy)
                        lch = math.hypot(chx, chy)
                        if lin > 1e-6 and lou > 1e-6 and lch > 1e-6:
                            d_io = (inx * oux + iny * ouy) / (lin * lou)
                            perp_ch = abs(chx * iny - chy * inx) / lin
                            if d_io > 0.98 and perp_ch <= 1.5:
                                is_collinear_135_serpentine = True
                    if has_alternating and len(turn_signs) >= 2 and not is_collinear_135_serpentine:
                        mid_pt = pts_c[(i + j) // 2]
                        staircase_clusters.append(
                            {
                                "net": disp_net[nu],
                                "layer_id": lid,
                                "segment_count": run_len,
                                "alternating_bends": len(turn_signs),
                                "total_len_mil": round(sum(lens_c[i:j]), 2),
                                "start_mil": [round(pts_c[i][0], 2), round(pts_c[i][1], 2)],
                                "end_mil": [round(pts_c[j][0], 2), round(pts_c[j][1], 2)],
                                "x": round(mid_pt[0], 2),
                                "y": round(mid_pt[1], 2),
                            }
                        )
                i = j

    # 3. `excessive_detour_nets`: non-length-matched signal net copper > 2.4x Manhattan span AND excess > 600 mil
    poured_nets_u = {(pr.net or "").strip().upper() for pr in pcb.pours if pr.net}
    timed_nets_u: set[str] = set()
    for tg in timing_groups or ():
        if isinstance(tg, dict):
            for n in tg.get("nets") or ():
                timed_nets_u.add(str(n).strip().upper())
            for dp in tg.get("diff_pairs") or ():
                if isinstance(dp, (list, tuple)) and len(dp) == 2:
                    timed_nets_u.add(str(dp[0]).strip().upper())
                    timed_nets_u.add(str(dp[1]).strip().upper())

    len_by_net_u: dict[str, float] = {}
    name_by_net_u: dict[str, str] = {}
    for tr in pcb.tracks:
        nu = (tr.net or "").strip().upper()
        if not nu:
            continue
        len_by_net_u[nu] = len_by_net_u.get(nu, 0.0) + math.hypot(tr.x2 - tr.x1, tr.y2 - tr.y1)
        name_by_net_u.setdefault(nu, tr.net)

    excessive_detour_nets: list[dict[str, Any]] = []
    for nu, act_len in sorted(len_by_net_u.items()):
        if nu in poured_nets_u or nu in timed_nets_u:
            continue
        if GND_NET_RE.match(nu) or PWR_NET_RE.match(nu) or NC_NET_RE.match(nu):
            continue
        pl = all_pads_by_net.get(nu, [])
        if len(pl) < 2:
            continue
        xs = [p.x for p in pl]
        ys = [p.y for p in pl]
        bbox_manh = (max(xs) - min(xs)) + (max(ys) - min(ys))
        ref_span = bbox_manh
        if 3 <= len(pl) <= 24:
            ref_span = max(bbox_manh, _manhattan_mst_mil([(p.x, p.y) for p in pl]))
        elif len(pl) > 24:
            # High-fanout broadcast / bus net: skip simple bbox detour heuristic
            continue
        excess = act_len - ref_span
        if ref_span > 1.0 and act_len > 2.4 * ref_span and excess > 600.0:
            excessive_detour_nets.append(
                {
                    "net": name_by_net_u[nu],
                    "pad_count": len(pl),
                    "actual_len_mil": round(act_len, 2),
                    "manhattan_span_mil": round(ref_span, 2),
                    "detour_ratio": round(act_len / ref_span, 2),
                    "excess_mil": round(excess, 2),
                    "x": round(0.5 * (min(xs) + max(xs)), 2),
                    "y": round(0.5 * (min(ys) + max(ys)), 2),
                }
            )
    excessive_detour_nets.sort(key=lambda r: (-r["excess_mil"], -r["detour_ratio"]))

    # 4. `slot_clearance_violations` (< 11.8 mil EasyEDA Pro V4.1.128 native Slot Region rule)
    slot_violations = audit_slot_clearances(pcb, min_clearance_mil=eff_slot_clr)

    # Assemble non-blocking P20 warning findings (0 findings when board is master-grade clean!)
    p20_findings: list[tuple[str, float, float, str, str]] = []
    if off_45_segments:
        s0 = off_45_segments[0]
        p20_findings.append(
            (
                f"P20:off_45({len(off_45_segments)})",
                float(s0["x"]),
                float(s0["y"]),
                (
                    f"P20 Craftsmanship: {len(off_45_segments)} track segment(s) > 12 mil deviate > 2.0 deg from "
                    f"0/45/90/135 deg (e.g. '{s0['net']}' L{s0['layer_id']} angle={s0['angle_deg']} deg, dev={s0['deviation_deg']} deg)."
                ),
                "Draft trunks with `pcb-ruler bus_river` / `diff_bundle` or smooth existing traces with `pcb-ruler gloss`.",
            )
        )
    if staircase_clusters:
        sc0 = staircase_clusters[0]
        p20_findings.append(
            (
                f"P20:staircase({len(staircase_clusters)})",
                float(sc0["x"]),
                float(sc0["y"]),
                (
                    f"P20 Craftsmanship: {len(staircase_clusters)} grid staircase cluster(s) (>= 3 alternating < 15 mil steps; "
                    f"e.g. '{sc0['net']}' L{sc0['layer_id']} {sc0['segment_count']} segs @ ({sc0['x']}, {sc0['y']}) mil)."
                ),
                "Never use grid A* routers; run `pcb-ruler gloss` to straighten staircases or redraw with `bus_river`/`diff_bundle`.",
            )
        )
    if excessive_detour_nets:
        d0 = excessive_detour_nets[0]
        p20_findings.append(
            (
                f"P20:detour({len(excessive_detour_nets)})",
                float(d0["x"]),
                float(d0["y"]),
                (
                    f"P20 Craftsmanship: {len(excessive_detour_nets)} non-matched signal net(s) exhibit excessive detour "
                    f"(> 2.4x Manhattan & > 600 mil excess; worst '{d0['net']}': {d0['actual_len_mil']:.0f} vs "
                    f"{d0['manhattan_span_mil']:.0f} mil, {d0['detour_ratio']}x)."
                ),
                "Inspect corridor via `pcb-ruler bundle_inspect` and re-author direct 45-deg trunk waypoints.",
            )
        )
    if slot_violations:
        sv0 = slot_violations[0]
        p20_findings.append(
            (
                f"P20:slot_clearance({len(slot_violations)})",
                float(sv0["x"]),
                float(sv0["y"]),
                (
                    f"P20 Craftsmanship / Native Slot Rule: {len(slot_violations)} copper/pad violation(s) < {eff_slot_clr:.1f} mil "
                    f"to cutout/footprint_hole (e.g. {sv0['kind']} '{sv0['item']}' {sv0['gap_mil']:.2f} mil from {sv0['hole_id']})."
                ),
                f"Maintain >= {eff_slot_clr:.1f} mil clearance to all cutouts and footprint Slot Regions.",
            )
        )

    total_issues = (
        len(off_45_segments) + len(staircase_clusters) + len(excessive_detour_nets) + len(slot_violations)
    )
    return {
        "summary": {
            "off_45_segments_count": len(off_45_segments),
            "off_45_segments": off_45_segments[:25],
            "staircase_clusters_count": len(staircase_clusters),
            "staircase_clusters": staircase_clusters[:25],
            "excessive_detour_nets_count": len(excessive_detour_nets),
            "excessive_detour_nets": excessive_detour_nets[:25],
            "slot_clearance_violations_count": len(slot_violations),
            "slot_clearance_violations": slot_violations[:25],
            "slot_clearance_limit_mil": round(eff_slot_clr, 2),
            "total_issues": total_issues,
        },
        "findings": p20_findings,
    }


def _rect_signed_gap(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
) -> float:
    """Signed edge-to-edge gap between two axis-aligned boxes (negative = overlap depth)."""
    dx = max(0.0, a[0] - b[2], b[0] - a[2])
    dy = max(0.0, a[1] - b[3], b[1] - a[3])
    if dx == 0.0 and dy == 0.0:
        ox = min(a[2], b[2]) - max(a[0], b[0])
        oy = min(a[3], b[3]) - max(a[1], b[1])
        return -min(ox, oy)
    if dx > 0.0 and dy > 0.0:
        return math.hypot(dx, dy)
    return max(dx, dy)


def audit_placement_dfm_p21(
    pcb: ParsedPcb,
    *,
    courtyard_error_mil: float = 8.0,
    courtyard_warn_mil: float = 12.0,
    mounting_hole_keepout_mil: float = 50.0,
    min_mounting_hole_diam_mil: float = 75.0,
    passive_channel_min_mil: float = 24.0,
    silk_overlap_gap_mil: float = 2.0,
    silk_courtyard_warn_mil: float = 2.0,
    silk_courtyard_error_mil: float = 10.0,
    silk_sticking_gap_mil: float = 2.0,
) -> dict[str, Any]:
    """Gate P21: Deterministic 3-Layer IPC-7351 Placement DFM, Mounting-Hole Keepout, Silk Collision & Passive Channel Audit (Wave 7.5).

    Pure read-only spatial checks using separated `pad_bbox`, `body_bbox` (L48 POLY+FILL / L50 fallback),
    and `silk_bbox` (L3/L4 courtyard — NEVER artificially inflated by +12 mil!):
      1. `body_collision` / `body_over_pad`: L48 `body_bbox` overlapping foreign `body_bbox` or foreign `pad_bbox` => HARD `error`;
      2. `silk_courtyard_overlap`: L3/L4 `silk_bbox` overlap `> 2.0 mil` (`> 10.0 mil` error, `2.0..10.0 mil` warning);
      3. `courtyard_body_clearance`: pad-to-pad net clearance tiered by package pair (`0201/0402` compact vs standard);
      4. `mounting_hole_keepout`: M2/M2.5/M3/M4+ mounting holes require `>= 50.0 mil` outside outer ring on BOTH faces;
      5. `silk_collision`: mirror/angle/origin-aware visible designator text vs same-layer text & neighbor body/pad/silk;
      6. `passive_via_channel_pitch`: 2D-padlocked SMD passive clusters lacking a `>= 24.0 mil` via street.
    """
    from .pcb_metrics import (
        component_body_bbox,
        component_obb_corners,
        component_pad_bbox,
        component_silk_bbox,
        convex_poly_signed_distance,
        detect_pcb_mounting_holes,
        estimate_silk_text_bbox,
        is_exempt_structural_component,
        is_hollow_cavity_connector,
        is_smd_two_pin_passive,
        pad_obb_corners,
        tiered_pad_clearance_limits,
    )

    err_lim = float(courtyard_error_mil)
    warn_lim = max(err_lim, float(courtyard_warn_mil))
    mh_keepout = float(mounting_hole_keepout_mil)
    mh_min_d = float(min_mounting_hole_diam_mil)
    chan_lim = float(passive_channel_min_mil)
    silk_gap_lim = float(silk_overlap_gap_mil)
    silk_cy_warn = float(silk_courtyard_warn_mil)
    silk_cy_err = max(silk_cy_warn, float(silk_courtyard_error_mil))
    silk_stick_lim = float(silk_sticking_gap_mil)

    # Precompute pad/body/silk bboxes, rotated OBB corners, and structural/hollow-connector exemptions once
    comp_items_by_side: dict[int, list[tuple[str, Any, tuple[float, float, float, float]]]] = {1: [], 2: []}
    pad_bboxes: dict[str, tuple[float, float, float, float]] = {}
    body_bboxes: dict[str, tuple[float, float, float, float]] = {}
    silk_bboxes: dict[str, tuple[float, float, float, float]] = {}
    body_obbs: dict[str, list[tuple[float, float]]] = {}
    silk_obbs: dict[str, list[tuple[float, float]]] = {}
    pad_obbs_by_ref: dict[str, list[list[tuple[float, float]]]] = {}
    hollow_conn_refs: set[str] = set()
    exempt_refs: set[str] = set()
    for des, comp in sorted(pcb.components.items()):
        pb = component_pad_bbox(comp)
        bb = component_body_bbox(comp)
        sb = component_silk_bbox(comp)
        pad_bboxes[des] = pb
        body_bboxes[des] = bb
        silk_bboxes[des] = sb
        body_obbs[des] = component_obb_corners(comp, "body")
        silk_obbs[des] = component_obb_corners(comp, "silk")
        pad_obbs_by_ref[des] = [pad_obb_corners(p) for p in comp.pads if p.layer_id in {1, 2, 12}]
        if is_exempt_structural_component(comp):
            exempt_refs.add(des)
            continue
        if is_hollow_cavity_connector(comp):
            hollow_conn_refs.add(des)
        if comp.layer_id in {1, 2}:
            comp_items_by_side[comp.layer_id].append((des, comp, pb))

    def _is_ortho(comp_a: Any, comp_b: Any) -> bool:
        return (abs(float(comp_a.angle) % 90.0) < 0.5 or abs(90.0 - (float(comp_a.angle) % 90.0)) < 0.5) and (
            abs(float(comp_b.angle) % 90.0) < 0.5 or abs(90.0 - (float(comp_b.angle) % 90.0)) < 0.5
        )

    def _min_pad_pair_gap(d_a: str, d_b: str, b_a: tuple[float, float, float, float], b_b: tuple[float, float, float, float], use_obb: bool) -> float:
        if not use_obb:
            return _rect_signed_gap(b_a, b_b)
        pa_list = pad_obbs_by_ref.get(d_a) or []
        pb_list = pad_obbs_by_ref.get(d_b) or []
        if not pa_list or not pb_list:
            return _rect_signed_gap(b_a, b_b)
        best = float("inf")
        for pa in pa_list:
            for pb in pb_list:
                g = convex_poly_signed_distance(pa, pb)
                if g < best:
                    best = g
        return best if math.isfinite(best) else _rect_signed_gap(b_a, b_b)

    def _body_vs_foreign_pads_gap(bd_obb: list[tuple[float, float]], d_pad: str, b_pad: tuple[float, float, float, float], bd_aabb: tuple[float, float, float, float], use_obb: bool) -> float:
        if not use_obb:
            return _rect_signed_gap(bd_aabb, b_pad)
        plist = pad_obbs_by_ref.get(d_pad) or []
        if not plist:
            return convex_poly_signed_distance(bd_obb, [(b_pad[0], b_pad[1]), (b_pad[2], b_pad[1]), (b_pad[2], b_pad[3]), (b_pad[0], b_pad[3])])
        best = float("inf")
        for p_poly in plist:
            g = convex_poly_signed_distance(bd_obb, p_poly)
            if g < best:
                best = g
        return best if math.isfinite(best) else _rect_signed_gap(bd_aabb, b_pad)

    def _is_small_passive_for_cavity(comp: Any) -> bool:
        ref_u = (getattr(comp, "designator", "") or "").upper()
        fp_u = (getattr(comp, "footprint_name", "") or "").upper()
        if not ref_u.startswith(("R", "C", "L", "D", "FB", "ESD", "TVS", "LED", "Y", "X")):
            return False
        return not any(
            tok in fp_u
            for tok in (
                "LQFP",
                "QFP",
                "QFN-4",
                "QFN-5",
                "QFN-6",
                "QFN-8",
                "BGA",
                "SOIC",
                "SOP-8",
                "SOP-1",
                "RJ45",
                "USB",
                "TYPE-C",
                "FPC",
                "FFC",
                "TF",
                "SD",
                "HDR",
                "CONN",
            )
        )

    def _is_tucked_inside_cavity(conn_ref: str, other_ref: str) -> bool:
        """True ONLY when `other_ref` is a small SMD passive centered strictly inside `conn_ref`'s L48 body bbox.

        Used to distinguish interior cavity passives from exterior neighbors when reporting
        `tall_connector_solder_shadow` warnings.
        """
        c_other = pcb.components.get(other_ref)
        if c_other is None or not _is_small_passive_for_cavity(c_other):
            return False
        cb = body_bboxes.get(conn_ref)
        if not cb:
            return False
        return (cb[0] <= c_other.x <= cb[2]) and (cb[1] <= c_other.y <= cb[3])

    def _is_shared_rf_switch_resistor_pair(d_a: str, d_b: str, p_net: str) -> bool:
        """Allow intentional mutually-exclusive DNP 2-pin 0201/0402 RF Y-switch shared center pads (e.g. Candis R1/R2)."""
        if not p_net:
            return False
        c_a = pcb.components.get(d_a)
        c_b = pcb.components.get(d_b)
        if c_a is None or c_b is None:
            return False
        if not (d_a.upper().startswith("R") and d_b.upper().startswith("R")):
            return False
        if len(c_a.pads) != 2 or len(c_b.pads) != 2:
            return False
        fp_a = (c_a.footprint_name or "").upper()
        fp_b = (c_b.footprint_name or "").upper()
        if not (("0201" in fp_a or "0402" in fp_a) and ("0201" in fp_b or "0402" in fp_b)):
            return False
        other_a = {p.net for p in c_a.pads if p.net != p_net}
        other_b = {p.net for p in c_b.pads if p.net != p_net}
        return bool(other_a and other_b and other_a.isdisjoint(other_b))

    # 1. 3-Layer envelope checks (OBB body-body, body-pad, silk-courtyard, tiered pad-pad) + strict cavity exemption
    body_collisions: list[dict[str, Any]] = []
    body_over_pad: list[dict[str, Any]] = []
    silk_courtyard_errors: list[dict[str, Any]] = []
    silk_courtyard_warnings: list[dict[str, Any]] = []
    silk_whitebox_touch_overlaps: list[dict[str, Any]] = []
    silk_whitebox_sticking: list[dict[str, Any]] = []
    courtyard_errors: list[dict[str, Any]] = []
    courtyard_warnings: list[dict[str, Any]] = []
    tall_connector_solder_shadows: list[dict[str, Any]] = []
    cavity_exempt_pairs = 0
    cell_cy = 150.0
    for side_id in (1, 2):
        items = comp_items_by_side[side_id]
        grid: dict[tuple[int, int], list[int]] = {}
        for idx, (des, _comp, pb) in enumerate(items):
            bb = body_bboxes[des]
            sb = silk_bboxes[des]
            ux1 = min(pb[0], bb[0], sb[0]) - warn_lim
            uy1 = min(pb[1], bb[1], sb[1]) - warn_lim
            ux2 = max(pb[2], bb[2], sb[2]) + warn_lim
            uy2 = max(pb[3], bb[3], sb[3]) + warn_lim
            for gx in range(int(math.floor(ux1 / cell_cy)), int(math.floor(ux2 / cell_cy)) + 1):
                for gy in range(int(math.floor(uy1 / cell_cy)), int(math.floor(uy2 / cell_cy)) + 1):
                    grid.setdefault((gx, gy), []).append(idx)

        seen_pairs: set[tuple[int, int]] = set()
        for bucket in grid.values():
            blen = len(bucket)
            if blen < 2:
                continue
            for bi in range(blen):
                i = bucket[bi]
                d1, c1, b1 = items[i]
                bd1, sk1 = body_bboxes[d1], silk_bboxes[d1]
                bd1_obb, sk1_obb = body_obbs[d1], silk_obbs[d1]
                for bj in range(bi + 1, blen):
                    j = bucket[bj]
                    pair_k = (i, j) if i < j else (j, i)
                    if pair_k in seen_pairs:
                        continue
                    seen_pairs.add(pair_k)
                    d2, c2, b2 = items[j]
                    bd2, sk2 = body_bboxes[d2], silk_bboxes[d2]
                    bd2_obb, sk2_obb = body_obbs[d2], silk_obbs[d2]
                    is_cavity_pair = (d1 in hollow_conn_refs) or (d2 in hollow_conn_refs)
                    ortho = _is_ortho(c1, c2)

                    # 1e. Exterior tall/hollow connector L48 body -> neighbor SMD pad solder-shadow warning (< 8.0 mil)
                    if (d1 in hollow_conn_refs) ^ (d2 in hollow_conn_refs):
                        hc_ref, nb_ref = (d1, d2) if d1 in hollow_conn_refs else (d2, d1)
                        if not _is_tucked_inside_cavity(hc_ref, nb_ref):
                            hc_bb, hc_obb = body_bboxes[hc_ref], body_obbs[hc_ref]
                            nb_pb = pad_bboxes[nb_ref]
                            if _rect_signed_gap(hc_bb, nb_pb) < 8.0:
                                g_shadow = _body_vs_foreign_pads_gap(hc_obb, nb_ref, nb_pb, hc_bb, True)
                                if 0.0 <= g_shadow < 8.0:
                                    mx = 0.5 * (max(hc_bb[0], nb_pb[0]) + min(hc_bb[2], nb_pb[2]))
                                    my = 0.5 * (max(hc_bb[1], nb_pb[1]) + min(hc_bb[3], nb_pb[3]))
                                    tall_connector_solder_shadows.append(
                                        {
                                            "connector_ref": hc_ref,
                                            "neighbor_ref": nb_ref,
                                            "refs": [hc_ref, nb_ref],
                                            "layer_id": side_id,
                                            "gap_mil": round(g_shadow, 2),
                                            "gap_mm": round(g_shadow * 0.0254, 3),
                                            "connector_fp": pcb.components[hc_ref].footprint_name,
                                            "neighbor_fp": pcb.components[nb_ref].footprint_name,
                                            "x": round(mx, 2),
                                            "y": round(my, 2),
                                        }
                                    )

                    if not is_cavity_pair:
                        # 1a. Physical L48 OBB body <-> body collision (HARD error)
                        if _rect_signed_gap(bd1, bd2) < -0.05:
                            g_bb = _rect_signed_gap(bd1, bd2) if ortho else convex_poly_signed_distance(bd1_obb, bd2_obb)
                            if g_bb < -0.05:
                                mx = 0.5 * (max(bd1[0], bd2[0]) + min(bd1[2], bd2[2]))
                                my = 0.5 * (max(bd1[1], bd2[1]) + min(bd1[3], bd2[3]))
                                body_collisions.append(
                                    {
                                        "refs": [d1, d2],
                                        "layer_id": side_id,
                                        "overlap_mil": round(-g_bb, 2),
                                        "gap_mil": round(g_bb, 2),
                                        "footprints": [c1.footprint_name, c2.footprint_name],
                                        "x": round(mx, 2),
                                        "y": round(my, 2),
                                    }
                                )

                        # 1b. Physical L48 OBB body <-> foreign copper pad collision (HARD error)
                        g_bp12_aabb = _rect_signed_gap(bd1, b2)
                        g_bp21_aabb = _rect_signed_gap(bd2, b1)
                        if min(g_bp12_aabb, g_bp21_aabb) < -0.05:
                            g_bp12 = (
                                g_bp12_aabb
                                if (g_bp12_aabb >= -0.05 or (ortho and len(c2.pads) <= 2))
                                else _body_vs_foreign_pads_gap(bd1_obb, d2, b2, bd1, True)
                            )
                            g_bp21 = (
                                g_bp21_aabb
                                if (g_bp21_aabb >= -0.05 or (ortho and len(c1.pads) <= 2))
                                else _body_vs_foreign_pads_gap(bd2_obb, d1, b1, bd2, True)
                            )
                            if min(g_bp12, g_bp21) < -0.05:
                                if g_bp12 <= g_bp21:
                                    ov_b, ov_p, b_ref, p_ref, g_bp = bd1, b2, d1, d2, g_bp12
                                else:
                                    ov_b, ov_p, b_ref, p_ref, g_bp = bd2, b1, d2, d1, g_bp21
                                mx = 0.5 * (max(ov_b[0], ov_p[0]) + min(ov_b[2], ov_p[2]))
                                my = 0.5 * (max(ov_b[1], ov_p[1]) + min(ov_b[3], ov_p[3]))
                                body_over_pad.append(
                                    {
                                        "body_ref": b_ref,
                                        "pad_ref": p_ref,
                                        "refs": [d1, d2],
                                        "layer_id": side_id,
                                        "overlap_mil": round(-g_bp, 2),
                                        "gap_mil": round(g_bp, 2),
                                        "x": round(mx, 2),
                                        "y": round(my, 2),
                                    }
                                )

                        # 1c. L3/L4 OBB silkscreen white-box anti-collision & anti-sticking check (NEVER add +12 mil!)
                        g_sk_aabb = _rect_signed_gap(sk1, sk2)
                        if g_sk_aabb < silk_stick_lim - 0.05:
                            g_sk_cy = g_sk_aabb if ortho else convex_poly_signed_distance(sk1_obb, sk2_obb)
                            if g_sk_cy < silk_stick_lim - 0.05:
                                mx = 0.5 * (max(sk1[0], sk2[0]) + min(sk1[2], sk2[2]))
                                my = 0.5 * (max(sk1[1], sk2[1]) + min(sk1[3], sk2[3]))
                                rec_sk = {
                                    "refs": [d1, d2],
                                    "layer_id": side_id,
                                    "overlap_mil": round(max(0.0, -g_sk_cy), 2),
                                    "gap_mil": round(g_sk_cy, 2),
                                    "footprints": [c1.footprint_name, c2.footprint_name],
                                    "x": round(mx, 2),
                                    "y": round(my, 2),
                                }
                                if g_sk_cy < -silk_cy_err - 0.05:
                                    silk_courtyard_errors.append(rec_sk)
                                elif g_sk_cy < -silk_cy_warn - 0.05:
                                    silk_courtyard_warnings.append(rec_sk)
                                elif g_sk_cy < -0.05:
                                    silk_whitebox_touch_overlaps.append(rec_sk)
                                else:
                                    silk_whitebox_sticking.append(rec_sk)
                    else:
                        cavity_exempt_pairs += 1

                    # 1d. Tiered pad-to-pad electrical clearance (always checked strictly, using rotated pad OBBs
                    #     when rotated or paired with a hollow connector shell cavity!)
                    t_err, t_warn = tiered_pad_clearance_limits(c1, c2)
                    eff_err = min(err_lim, t_err)
                    eff_warn = min(warn_lim, t_warn)
                    if (
                        b1[2] + eff_warn < b2[0]
                        or b2[2] + eff_warn < b1[0]
                        or b1[3] + eff_warn < b2[1]
                        or b2[3] + eff_warn < b1[1]
                    ):
                        continue
                    gap_aabb = _rect_signed_gap(b1, b2)
                    if gap_aabb >= eff_warn - 0.05:
                        continue
                    use_exact_pads = (not ortho) or is_cavity_pair
                    gap = _min_pad_pair_gap(d1, d2, b1, b2, use_exact_pads)
                    if gap < eff_err - 0.05:
                        mx = 0.5 * (max(b1[0], b2[0]) + min(b1[2], b2[2]))
                        my = 0.5 * (max(b1[1], b2[1]) + min(b1[3], b2[3]))
                        courtyard_errors.append(
                            {
                                "refs": [d1, d2],
                                "layer_id": side_id,
                                "gap_mil": round(gap, 2),
                                "gap_mm": round(gap * 0.0254, 3),
                                "required_mil": round(eff_err, 2),
                                "footprints": [c1.footprint_name, c2.footprint_name],
                                "x": round(mx, 2),
                                "y": round(my, 2),
                            }
                        )
                    elif gap < eff_warn - 0.05:
                        mx = 0.5 * (max(b1[0], b2[0]) + min(b1[2], b2[2]))
                        my = 0.5 * (max(b1[1], b2[1]) + min(b1[3], b2[3]))
                        courtyard_warnings.append(
                            {
                                "refs": [d1, d2],
                                "layer_id": side_id,
                                "gap_mil": round(gap, 2),
                                "gap_mm": round(gap * 0.0254, 3),
                                "recommended_mil": round(eff_warn, 2),
                                "footprints": [c1.footprint_name, c2.footprint_name],
                                "x": round(mx, 2),
                                "y": round(my, 2),
                            }
                        )
    body_collisions.sort(key=lambda r: (r["gap_mil"], r["refs"][0], r["refs"][1]))
    body_over_pad.sort(key=lambda r: (r["gap_mil"], r["refs"][0], r["refs"][1]))
    silk_courtyard_errors.sort(key=lambda r: (r["gap_mil"], r["refs"][0], r["refs"][1]))
    silk_courtyard_warnings.sort(key=lambda r: (r["gap_mil"], r["refs"][0], r["refs"][1]))
    silk_whitebox_touch_overlaps.sort(key=lambda r: (r["gap_mil"], r["refs"][0], r["refs"][1]))
    silk_whitebox_sticking.sort(key=lambda r: (r["gap_mil"], r["refs"][0], r["refs"][1]))
    courtyard_errors.sort(key=lambda r: (r["gap_mil"], r["refs"][0], r["refs"][1]))
    courtyard_warnings.sort(key=lambda r: (r["gap_mil"], r["refs"][0], r["refs"][1]))
    tall_connector_solder_shadows.sort(key=lambda r: (r["gap_mil"], r["refs"][0], r["refs"][1]))

    # 1f. Solderability & Cross-Side TH-Pad vs Opposite-Side SMD-Pad Hard Gate (faces 1 & 2)
    #     - Physical different-net pad overlap (<= 0.05 mil) => HARD ERROR
    #     - Different-net solder-bridge risk (< 3.5 mil / 0.089 mm, below JLC 0.10mm mask dam) => HARD ERROR
    #     - Different-net tight pad-to-pad [3.5, 6.0) mil => WARNING
    #     - Cross-side TH pad (layer_id==12) vs opposite-side SMD pad (< 6.0 mil) => HARD ERROR
    #     - Same-net pad overlap (<= 0.05 mil) => WARNING (exempts intentional 0201/0402 RF Y-switch shared pads)
    solder_pad_errors: list[dict[str, Any]] = []
    solder_pad_warnings: list[dict[str, Any]] = []
    solder_seen_pairs: set[tuple[str, str, str, str, int]] = set()
    face_cell = 80.0
    for face_id in (1, 2):
        face_pads: list[tuple[str, int, str, str, bool, list[tuple[float, float]], tuple[float, float, float, float]]] = []
        for des, comp in sorted(pcb.components.items()):
            if des in exempt_refs:
                continue
            for pad in comp.pads:
                if pad.layer_id != face_id and pad.layer_id != 12:
                    continue
                po = pad_obb_corners(pad)
                xs = [pt[0] for pt in po]
                ys = [pt[1] for pt in po]
                face_pads.append((des, int(comp.layer_id), str(pad.num), str(pad.net or ""), pad.layer_id == 12, po, (min(xs), min(ys), max(xs), max(ys))))
        pgrid: dict[tuple[int, int], list[int]] = {}
        for idx, item in enumerate(face_pads):
            bx1, by1, bx2, by2 = item[6]
            for gx in range(int(math.floor((bx1 - 6.5) / face_cell)), int(math.floor((bx2 + 6.5) / face_cell)) + 1):
                for gy in range(int(math.floor((by1 - 6.5) / face_cell)), int(math.floor((by2 + 6.5) / face_cell)) + 1):
                    pgrid.setdefault((gx, gy), []).append(idx)
        for bucket in pgrid.values():
            blen = len(bucket)
            if blen < 2:
                continue
            for bi in range(blen):
                ia = bucket[bi]
                d1, cl1, pn1, net1, th1, po1, bb1 = face_pads[ia]
                for bj in range(bi + 1, blen):
                    ib = bucket[bj]
                    d2, cl2, pn2, net2, th2, po2, bb2 = face_pads[ib]
                    if d1 == d2:
                        continue
                    pk = (d1, pn1, d2, pn2, face_id) if (d1, pn1) < (d2, pn2) else (d2, pn2, d1, pn1, face_id)
                    if pk in solder_seen_pairs:
                        continue
                    if _rect_signed_gap(bb1, bb2) >= 6.0:
                        continue
                    solder_seen_pairs.add(pk)
                    g = convex_poly_signed_distance(po1, po2)
                    if g >= 6.0:
                        continue
                    same_net = bool(net1 and net1 == net2)
                    cross_side_th = (cl1 != cl2) and (th1 or th2)
                    mx = 0.5 * (max(bb1[0], bb2[0]) + min(bb1[2], bb2[2]))
                    my = 0.5 * (max(bb1[1], bb2[1]) + min(bb1[3], bb2[3]))
                    base_rec = {
                        "refs": [d1, d2],
                        "pads": [f"{d1}.{pn1}", f"{d2}.{pn2}"],
                        "nets": [net1, net2],
                        "face_layer_id": face_id,
                        "comp_layers": [cl1, cl2],
                        "same_net": same_net,
                        "cross_side_th": cross_side_th,
                        "gap_mil": round(g, 2),
                        "gap_mm": round(g * 0.0254, 3),
                        "x": round(mx, 2),
                        "y": round(my, 2),
                    }
                    if cross_side_th:
                        solder_pad_errors.append({**base_rec, "kind": "th_opposite_smd_conflict"})
                    elif g <= 0.05:
                        if same_net:
                            if not _is_shared_rf_switch_resistor_pair(d1, d2, net1):
                                solder_pad_warnings.append({**base_rec, "kind": "same_net_pad_overlap"})
                        else:
                            solder_pad_errors.append({**base_rec, "kind": "pad_overlap"})
                    elif not same_net and g < 3.5:
                        solder_pad_errors.append({**base_rec, "kind": "solder_bridge_risk"})
                    elif not same_net:
                        solder_pad_warnings.append({**base_rec, "kind": "tight_diff_net_pad_gap"})
    solder_pad_errors.sort(key=lambda r: (r["gap_mil"], r["pads"][0], r["pads"][1]))
    solder_pad_warnings.sort(key=lambda r: (r["gap_mil"], r["pads"][0], r["pads"][1]))

    # 2. `mounting_hole_keepout`: M2/M2.5/M3/M4+ holes require >= 50.0 mil outside outer ring on BOTH faces
    mounting_holes = detect_pcb_mounting_holes(pcb, min_hole_diam_mil=mh_min_d)
    mh_violations: list[dict[str, Any]] = []
    if mounting_holes:
        # Check all non-exempt SMD components on BOTH top & bottom sides
        smd_targets: list[tuple[str, Any, tuple[float, float, float, float]]] = []
        for des, comp in sorted(pcb.components.items()):
            if des in exempt_refs or not comp.pads:
                continue
            if all(p.hole_d <= 0.1 and p.layer_id in {1, 2} for p in comp.pads):
                smd_targets.append((des, comp, pad_bboxes[des]))
        for mh in mounting_holes:
            reach = mh.outer_ring_r_mil + mh_keepout
            for des, comp, pb in smd_targets:
                if mh.owner and des == mh.owner:
                    continue
                if pb[2] + reach < mh.cx or pb[0] - reach > mh.cx or pb[3] + reach < mh.cy or pb[1] - reach > mh.cy:
                    continue
                d_center = _rect_point_gap(pb[0], pb[1], pb[2], pb[3], mh.cx, mh.cy)
                gap_ring = d_center - mh.outer_ring_r_mil
                if gap_ring < mh_keepout - 0.05:
                    mh_violations.append(
                        {
                            "hole_id": mh.hole_id,
                            "hole_owner": mh.owner,
                            "hole_source": mh.source,
                            "hole_d_mil": mh.hole_d_mil,
                            "outer_ring_r_mil": mh.outer_ring_r_mil,
                            "ref": des,
                            "layer_id": int(comp.layer_id),
                            "footprint": comp.footprint_name,
                            "gap_to_ring_mil": round(gap_ring, 2),
                            "gap_to_ring_mm": round(gap_ring * 0.0254, 3),
                            "required_mil": round(mh_keepout, 2),
                            "x": round(comp.x, 2),
                            "y": round(comp.y, 2),
                            "hole_xy": [round(mh.cx, 2), round(mh.cy, 2)],
                        }
                    )
    mh_violations.sort(key=lambda r: (r["gap_to_ring_mil"], r["hole_id"], r["ref"]))

    # 3. `silk_over_silk` / `silk_over_body` for designators + Wave 7.7 standalone `STRING` functional silkscreen audit
    fab_placeholder_re = re.compile(r"^JLC(?:JLC)+$", re.IGNORECASE)
    bx1_sk_b, by1_sk_b, bx2_sk_b, by2_sk_b = pcb.board_bbox
    silk_boxes_by_layer: dict[int, list[tuple[str, tuple[float, float, float, float]]]] = {3: [], 4: []}
    string_boxes_by_layer: dict[int, list[tuple[str, tuple[float, float, float, float]]]] = {3: [], 4: []}
    outside_board_legends = 0
    for s in pcb.silk_texts:
        txt_s = s.text.strip()
        if not txt_s or s.layer_id not in {3, 4}:
            continue
        tb = estimate_silk_text_bbox(
            s.x,
            s.y,
            txt_s,
            float(s.font_size or 40.0),
            float(s.angle),
            str(getattr(s, "origin", "CENTER_MIDDLE") or "CENTER_MIDDLE"),
            mirror=bool(s.mirror),
        )
        if txt_s in pcb.components:
            silk_boxes_by_layer[int(s.layer_id)].append((txt_s, tb))
            continue
        if fab_placeholder_re.match(txt_s):
            continue
        tcx, tcy = 0.5 * (tb[0] + tb[2]), 0.5 * (tb[1] + tb[3])
        if not (bx1_sk_b <= tcx <= bx2_sk_b and by1_sk_b <= tcy <= by2_sk_b):
            outside_board_legends += 1
            continue
        string_boxes_by_layer[int(s.layer_id)].append((txt_s, tb))

    silk_text_overlap: list[dict[str, Any]] = []
    silk_text_over_other_body: list[dict[str, Any]] = []
    string_over_pad: list[dict[str, Any]] = []
    string_over_via: list[dict[str, Any]] = []
    string_over_silk: list[dict[str, Any]] = []
    string_over_body: list[dict[str, Any]] = []
    cell_sk = 120.0
    vias_sk_all = [(v.x, v.y, 0.5 * v.via_d + 1.0) for v in (*pcb.vias, *pcb.footprint_vias)]
    vgrid_sk: dict[tuple[int, int], list[tuple[float, float, float]]] = {}
    for vx_s, vy_s, vr_s in vias_sk_all:
        for gx in range(int(math.floor((vx_s - vr_s) / cell_sk)), int(math.floor((vx_s + vr_s) / cell_sk)) + 1):
            for gy in range(int(math.floor((vy_s - vr_s) / cell_sk)), int(math.floor((vy_s + vr_s) / cell_sk)) + 1):
                vgrid_sk.setdefault((gx, gy), []).append((vx_s, vy_s, vr_s))

    for slid in (3, 4):
        sitems = silk_boxes_by_layer[slid]
        str_items = string_boxes_by_layer[slid]
        copper_lid = 1 if slid == 3 else 2
        # 3a. Same-layer designator silk-vs-silk text overlap (spatial grid)
        sgrid: dict[tuple[int, int], list[int]] = {}
        for idx, (_des, tb) in enumerate(sitems):
            for gx in range(int(math.floor((tb[0] - silk_gap_lim) / cell_sk)), int(math.floor((tb[2] + silk_gap_lim) / cell_sk)) + 1):
                for gy in range(int(math.floor((tb[1] - silk_gap_lim) / cell_sk)), int(math.floor((tb[3] + silk_gap_lim) / cell_sk)) + 1):
                    sgrid.setdefault((gx, gy), []).append(idx)
        seen_sp: set[tuple[int, int]] = set()
        for bucket in sgrid.values():
            if len(bucket) < 2:
                continue
            for bi in range(len(bucket)):
                i = bucket[bi]
                d1, tb1 = sitems[i]
                for bj in range(bi + 1, len(bucket)):
                    j = bucket[bj]
                    pk = (i, j) if i < j else (j, i)
                    if pk in seen_sp:
                        continue
                    seen_sp.add(pk)
                    d2, tb2 = sitems[j]
                    if d1 == d2:
                        continue
                    g_sk = _rect_signed_gap(tb1, tb2)
                    if g_sk < silk_gap_lim - 0.05:
                        silk_text_overlap.append(
                            {
                                "pair": [d1, d2],
                                "silk_layer_id": slid,
                                "gap_mil": round(g_sk, 2),
                                "x": round(0.5 * (tb1[0] + tb1[2]), 2),
                                "y": round(0.5 * (tb1[1] + tb1[3]), 2),
                            }
                        )

        # 3b. Designator silk text overlapping another non-exempt component's body / pad / silk envelope
        c_items = comp_items_by_side[copper_lid]
        cgrid: dict[tuple[int, int], list[int]] = {}
        for ci, (odes, _oc, opb) in enumerate(c_items):
            obd, osk = body_bboxes[odes], silk_bboxes[odes]
            ox1, oy1 = min(opb[0], obd[0], osk[0]), min(opb[1], obd[1], osk[1])
            ox2, oy2 = max(opb[2], obd[2], osk[2]), max(opb[3], obd[3], osk[3])
            for gx in range(int(math.floor(ox1 / cell_sk)), int(math.floor(ox2 / cell_sk)) + 1):
                for gy in range(int(math.floor(oy1 / cell_sk)), int(math.floor(oy2 / cell_sk)) + 1):
                    cgrid.setdefault((gx, gy), []).append(ci)
        for des, tb in sitems:
            hit_other: tuple[str, float] | None = None
            checked_ci: set[int] = set()
            for gx in range(int(math.floor(tb[0] / cell_sk)), int(math.floor(tb[2] / cell_sk)) + 1):
                for gy in range(int(math.floor(tb[1] / cell_sk)), int(math.floor(tb[3] / cell_sk)) + 1):
                    for ci in cgrid.get((gx, gy), ()):
                        if ci in checked_ci:
                            continue
                        checked_ci.add(ci)
                        odes, _oc, opb = c_items[ci]
                        if odes == des:
                            continue
                        obd, osk = body_bboxes[odes], silk_bboxes[odes]
                        ub = (
                            min(opb[0], obd[0], osk[0]),
                            min(opb[1], obd[1], osk[1]),
                            max(opb[2], obd[2], osk[2]),
                            max(opb[3], obd[3], osk[3]),
                        )
                        g_ob = _rect_signed_gap(tb, ub)
                        if g_ob < -0.05:
                            if hit_other is None or g_ob < hit_other[1]:
                                hit_other = (odes, g_ob)
            if hit_other is not None:
                silk_text_over_other_body.append(
                    {
                        "designator": des,
                        "hit_component": hit_other[0],
                        "silk_layer_id": slid,
                        "overlap_mil": round(-hit_other[1], 2),
                        "x": round(0.5 * (tb[0] + tb[2]), 2),
                        "y": round(0.5 * (tb[1] + tb[3]), 2),
                    }
                )

        # 3c. Standalone functional `STRING` silkscreen checks (over pad / via / body / silk_bbox / text)
        if str_items:
            pad_grid_s: dict[tuple[int, int], list[tuple[str, str, tuple[float, float, float, float]]]] = {}
            for odes_p, ocomp_p in pcb.components.items():
                if odes_p in exempt_refs:
                    continue
                for pd in ocomp_p.pads:
                    if pd.layer_id not in {copper_lid, 12}:
                        continue
                    pbb_s = (
                        pd.x - pd.width * 0.5,
                        pd.y - pd.height * 0.5,
                        pd.x + pd.width * 0.5,
                        pd.y + pd.height * 0.5,
                    )
                    for gx in range(int(math.floor(pbb_s[0] / cell_sk)), int(math.floor(pbb_s[2] / cell_sk)) + 1):
                        for gy in range(int(math.floor(pbb_s[1] / cell_sk)), int(math.floor(pbb_s[3] / cell_sk)) + 1):
                            pad_grid_s.setdefault((gx, gy), []).append((odes_p, str(pd.num), pbb_s))

            combined_texts = [(t, b, "string") for t, b in str_items] + [(d, b, "designator") for d, b in sitems]
            for s_idx, (stxt, stb) in enumerate(str_items):
                scx, scy = 0.5 * (stb[0] + stb[2]), 0.5 * (stb[1] + stb[3])
                # pad overlap
                hit_pad: tuple[str, str, float] | None = None
                for gx in range(int(math.floor(stb[0] / cell_sk)), int(math.floor(stb[2] / cell_sk)) + 1):
                    for gy in range(int(math.floor(stb[1] / cell_sk)), int(math.floor(stb[3] / cell_sk)) + 1):
                        for odes_p, pnum_p, pbb_s in pad_grid_s.get((gx, gy), ()):
                            gp_s = _rect_signed_gap(stb, pbb_s)
                            if gp_s < -0.05 and (hit_pad is None or gp_s < hit_pad[2]):
                                hit_pad = (odes_p, pnum_p, gp_s)
                if hit_pad is not None:
                    string_over_pad.append(
                        {
                            "text": stxt,
                            "hit_component": hit_pad[0],
                            "hit_pad": f"{hit_pad[0]}.{hit_pad[1]}",
                            "silk_layer_id": slid,
                            "overlap_mil": round(-hit_pad[2], 2),
                            "x": round(scx, 2),
                            "y": round(scy, 2),
                        }
                    )
                # via overlap
                hit_via: tuple[float, float] | None = None
                for gx in range(int(math.floor(stb[0] / cell_sk)), int(math.floor(stb[2] / cell_sk)) + 1):
                    for gy in range(int(math.floor(stb[1] / cell_sk)), int(math.floor(stb[3] / cell_sk)) + 1):
                        for vx_s, vy_s, vr_s in vgrid_sk.get((gx, gy), ()):
                            nx_s = min(max(vx_s, stb[0]), stb[2])
                            ny_s = min(max(vy_s, stb[1]), stb[3])
                            if math.hypot(vx_s - nx_s, vy_s - ny_s) < vr_s:
                                hit_via = (round(vx_s, 1), round(vy_s, 1))
                                break
                        if hit_via is not None:
                            break
                    if hit_via is not None:
                        break
                if hit_via is not None:
                    string_over_via.append(
                        {
                            "text": stxt,
                            "via_xy": [hit_via[0], hit_via[1]],
                            "silk_layer_id": slid,
                            "x": round(scx, 2),
                            "y": round(scy, 2),
                        }
                    )
                # component body / silk_bbox overlap
                hit_b_s: tuple[str, str, float] | None = None
                checked_ci_s: set[int] = set()
                for gx in range(int(math.floor(stb[0] / cell_sk)), int(math.floor(stb[2] / cell_sk)) + 1):
                    for gy in range(int(math.floor(stb[1] / cell_sk)), int(math.floor(stb[3] / cell_sk)) + 1):
                        for ci in cgrid.get((gx, gy), ()):
                            if ci in checked_ci_s:
                                continue
                            checked_ci_s.add(ci)
                            odes_b = c_items[ci][0]
                            g_body_s = _rect_signed_gap(stb, body_bboxes[odes_b])
                            if g_body_s < -0.05 and (hit_b_s is None or g_body_s < hit_b_s[2]):
                                hit_b_s = (odes_b, "body", g_body_s)
                            else:
                                g_sbox_s = _rect_signed_gap(stb, silk_bboxes[odes_b])
                                if g_sbox_s < -0.05 and (hit_b_s is None or g_sbox_s < hit_b_s[2]):
                                    hit_b_s = (odes_b, "silk_bbox", g_sbox_s)
                if hit_b_s is not None:
                    string_over_body.append(
                        {
                            "text": stxt,
                            "hit_component": hit_b_s[0],
                            "hit_target": hit_b_s[1],
                            "silk_layer_id": slid,
                            "overlap_mil": round(-hit_b_s[2], 2),
                            "x": round(scx, 2),
                            "y": round(scy, 2),
                        }
                    )
                # text-vs-text (string-vs-string & string-vs-designator)
                for o_idx in range(s_idx + 1, len(combined_texts)):
                    otxt, otb, okind = combined_texts[o_idx]
                    g_st = _rect_signed_gap(stb, otb)
                    if g_st < -0.05:
                        string_over_silk.append(
                            {
                                "pair": [stxt, otxt],
                                "other_kind": okind,
                                "silk_layer_id": slid,
                                "overlap_mil": round(-g_st, 2),
                                "x": round(scx, 2),
                                "y": round(scy, 2),
                            }
                        )

    silk_text_overlap.sort(key=lambda r: (r["gap_mil"], r["pair"][0], r["pair"][1]))
    silk_text_over_other_body.sort(key=lambda r: (-r["overlap_mil"], r["designator"]))
    string_over_pad.sort(key=lambda r: (-r["overlap_mil"], r["text"]))
    string_over_silk.sort(key=lambda r: (-r["overlap_mil"], r["pair"][0], r["pair"][1]))
    string_over_body.sort(key=lambda r: (-r["overlap_mil"], r["text"]))

    # 4. `passive_via_channel_pitch` (CAL-05): advisory only — warns only when 4-sided boxed-in with zero >=20 mil escape ray
    raw_tight_pairs: list[dict[str, Any]] = []
    cluster_pairs: list[dict[str, Any]] = []
    padlocked_passives: list[str] = []
    boxed_in_4sides: list[str] = []
    cell_pv = 120.0
    for side_id in (1, 2):
        passives = [
            (des, comp, pb)
            for des, comp, pb in comp_items_by_side[side_id]
            if is_smd_two_pin_passive(comp)
        ]
        if len(passives) < 2:
            continue
        pgrid: dict[tuple[int, int], list[int]] = {}
        for idx, (_des, _comp, pb) in enumerate(passives):
            for gx in range(int(math.floor((pb[0] - chan_lim) / cell_pv)), int(math.floor((pb[2] + chan_lim) / cell_pv)) + 1):
                for gy in range(int(math.floor((pb[1] - chan_lim) / cell_pv)), int(math.floor((pb[3] + chan_lim) / cell_pv)) + 1):
                    pgrid.setdefault((gx, gy), []).append(idx)
        sides_blk: dict[str, set[str]] = {d: set() for d, _, _ in passives}
        bx_blk: dict[str, bool] = {d: False for d, _, _ in passives}
        by_blk: dict[str, bool] = {d: False for d, _, _ in passives}
        side_tight: list[dict[str, Any]] = []
        seen_pp: set[tuple[int, int]] = set()
        for bucket in pgrid.values():
            if len(bucket) < 2:
                continue
            for bi in range(len(bucket)):
                i = bucket[bi]
                d1, _c1, b1 = passives[i]
                c1x, c1y = 0.5 * (b1[0] + b1[2]), 0.5 * (b1[1] + b1[3])
                for bj in range(bi + 1, len(bucket)):
                    j = bucket[bj]
                    pk = (i, j) if i < j else (j, i)
                    if pk in seen_pp:
                        continue
                    seen_pp.add(pk)
                    d2, _c2, b2 = passives[j]
                    c2x, c2y = 0.5 * (b2[0] + b2[2]), 0.5 * (b2[1] + b2[3])
                    dx = max(0.0, b1[0] - b2[2], b2[0] - b1[2])
                    dy = max(0.0, b1[1] - b2[3], b2[1] - b1[3])
                    g_p = math.hypot(dx, dy) if (dx > 0.0 and dy > 0.0) else max(dx, dy)
                    if g_p < chan_lim - 0.05:
                        if dx >= dy:
                            bx_blk[d1] = True
                            bx_blk[d2] = True
                            if g_p < 20.0:
                                sides_blk[d1].add("E" if c2x >= c1x else "W")
                                sides_blk[d2].add("W" if c2x >= c1x else "E")
                        if dy >= dx:
                            by_blk[d1] = True
                            by_blk[d2] = True
                            if g_p < 20.0:
                                sides_blk[d1].add("N" if c2y >= c1y else "S")
                                sides_blk[d2].add("S" if c2y >= c1y else "N")
                        rec = {
                            "refs": [d1, d2],
                            "layer_id": side_id,
                            "gap_mil": round(g_p, 2),
                            "required_channel_mil": round(chan_lim, 2),
                            "x": round(0.25 * (b1[0] + b1[2] + b2[0] + b2[2]), 2),
                            "y": round(0.25 * (b1[1] + b1[3] + b2[1] + b2[3]), 2),
                        }
                        side_tight.append(rec)
                        raw_tight_pairs.append(rec)
        locked_set = {d for d in bx_blk if bx_blk[d] and by_blk[d]}
        boxed_set = {d for d, s in sides_blk.items() if len(s) == 4}
        padlocked_passives.extend(sorted(locked_set))
        boxed_in_4sides.extend(sorted(boxed_set))
        for rec in side_tight:
            if rec["refs"][0] in boxed_set or rec["refs"][1] in boxed_set:
                cluster_pairs.append(rec)

    cluster_pairs.sort(key=lambda r: (r["gap_mil"], r["refs"][0], r["refs"][1]))

    visible_designators_count = sum(len(v) for v in silk_boxes_by_layer.values())
    standalone_strings_count = sum(
        1
        for s in pcb.silk_texts
        if s.layer_id in {3, 4} and s.text.strip() and s.text.strip() not in pcb.components
    )

    # Assemble P21 findings (severity, item, x, y, msg, fix)
    p21_findings: list[tuple[str, str, float, float, str, str]] = []
    if body_collisions:
        bc0 = body_collisions[0]
        p21_findings.append(
            (
                "error",
                f"P21:body_collision({len(body_collisions)})",
                float(bc0["x"]),
                float(bc0["y"]),
                (
                    f"P21 3D Body Collision: {len(body_collisions)} same-side component pair(s) have overlapping L48 body_bbox "
                    f"(worst: {bc0['refs'][0]} <-> {bc0['refs'][1]} on L{bc0['layer_id']} overlap={bc0['overlap_mil']:.2f} mil)."
                ),
                "Separate colliding components so L48 body_bbox envelopes never intersect.",
            )
        )
    if body_over_pad:
        bp0 = body_over_pad[0]
        p21_findings.append(
            (
                "error",
                f"P21:body_over_pad({len(body_over_pad)})",
                float(bp0["x"]),
                float(bp0["y"]),
                (
                    f"P21 Body-Over-Foreign-Pad Error: {len(body_over_pad)} component pair(s) have L48 body_bbox intruding "
                    f"onto foreign copper pads (worst: {bp0['body_ref']} body covers {bp0['pad_ref']} pad by {bp0['overlap_mil']:.2f} mil)."
                ),
                "Move components apart so no body envelope covers another component's solder pad.",
            )
        )
    if silk_courtyard_errors:
        sce0 = silk_courtyard_errors[0]
        pairs_preview = ", ".join(f"{r['refs'][0]}<->{r['refs'][1]}({r['overlap_mil']:.1f})" for r in silk_courtyard_errors[:5])
        p21_findings.append(
            (
                "error",
                f"P21:silk_courtyard_collision({len(silk_courtyard_errors)})",
                float(sce0["x"]),
                float(sce0["y"]),
                (
                    f"P21 Silk Courtyard Collision: {len(silk_courtyard_errors)} same-side pair(s) overlap L3/L4 silk_bbox "
                    f"by > {silk_cy_err:.1f} mil ({pairs_preview})."
                ),
                "Separate components until L3/L4 silkscreen courtyard frames have >= 0-2 mil gap (never stack white boxes).",
            )
        )
    if silk_courtyard_warnings:
        scw0 = silk_courtyard_warnings[0]
        pairs_preview = ", ".join(f"{r['refs'][0]}<->{r['refs'][1]}({r['overlap_mil']:.1f})" for r in silk_courtyard_warnings[:5])
        p21_findings.append(
            (
                "warning",
                f"P21:silk_courtyard_overlap({len(silk_courtyard_warnings)})",
                float(scw0["x"]),
                float(scw0["y"]),
                (
                    f"P21 Silk Courtyard Overlap: {len(silk_courtyard_warnings)} same-side pair(s) overlap L3/L4 silk_bbox "
                    f"by ({silk_cy_warn:.1f}, {silk_cy_err:.1f}] mil ({pairs_preview})."
                ),
                "Adjust placement slightly so silkscreen courtyard boxes clear each other cleanly (>= 2.0 mil).",
            )
        )
    if silk_whitebox_touch_overlaps:
        swt0 = silk_whitebox_touch_overlaps[0]
        pairs_preview = ", ".join(f"{r['refs'][0]}<->{r['refs'][1]}({r['overlap_mil']:.2f})" for r in silk_whitebox_touch_overlaps[:5])
        p21_findings.append(
            (
                "warning",
                f"P21:silk_whitebox_overlap({len(silk_whitebox_touch_overlaps)})",
                float(swt0["x"]),
                float(swt0["y"]),
                (
                    f"P21 Silk White-Box Overlap: {len(silk_whitebox_touch_overlaps)} same-side pair(s) cross L3/L4 silk_bbox "
                    f"by <= {silk_cy_warn:.1f} mil ({pairs_preview})."
                ),
                "Separate adjacent passives/connectors until L3/L4 white silkscreen frames do not cross (target >= 2.0 mil gap).",
            )
        )
    if silk_whitebox_sticking:
        sws0 = silk_whitebox_sticking[0]
        pairs_preview = ", ".join(f"{r['refs'][0]}<->{r['refs'][1]}({r['gap_mil']:.2f})" for r in silk_whitebox_sticking[:5])
        p21_findings.append(
            (
                "warning",
                f"P21:silk_whitebox_sticking({len(silk_whitebox_sticking)})",
                float(sws0["x"]),
                float(sws0["y"]),
                (
                    f"P21 Silk White-Box Sticking: {len(silk_whitebox_sticking)} same-side pair(s) have L3/L4 silk_bbox "
                    f"gap in [0.0, {silk_stick_lim:.1f}) mil ({pairs_preview})."
                ),
                "Open >= 2.0 mil spacing between white silkscreen boxes so dense 0402/0603 arrays never fuse into one white blob.",
            )
        )
    if courtyard_errors:
        ce0 = courtyard_errors[0]
        p21_findings.append(
            (
                "error",
                f"P21:courtyard_error({len(courtyard_errors)})",
                float(ce0["x"]),
                float(ce0["y"]),
                (
                    f"P21 IPC-7351 Courtyard Error: {len(courtyard_errors)} same-side component pair(s) have "
                    f"pad/body gap < {err_lim:.1f} mil (worst: {ce0['refs'][0]} <-> {ce0['refs'][1]} on L{ce0['layer_id']} "
                    f"gap={ce0['gap_mil']:.2f} mil — brick-wall solder-bridge / rework risk)."
                ),
                "Space same-side SMD components >= 12.0 mil apart (use `pcb-ruler place_array` with body_gap_mil >= 14, row_gap_mil >= 28).",
            )
        )
    if courtyard_warnings:
        cw0 = courtyard_warnings[0]
        p21_findings.append(
            (
                "warning",
                f"P21:courtyard_warn({len(courtyard_warnings)})",
                float(cw0["x"]),
                float(cw0["y"]),
                (
                    f"P21 IPC-7351 Courtyard Warning: {len(courtyard_warnings)} same-side component pair(s) have "
                    f"gap in [{err_lim:.1f}, {warn_lim:.1f}) mil (tightest: {cw0['refs'][0]} <-> {cw0['refs'][1]} "
                    f"L{cw0['layer_id']} gap={cw0['gap_mil']:.2f} mil; standard SMT >= {warn_lim:.1f} mil)."
                ),
                "Maintain >= 12.0 mil IPC-7351 nominal courtyard clearance for clean SMT inspection and rework.",
            )
        )
    if mh_violations:
        mh0 = mh_violations[0]
        sample_refs = ", ".join(dict.fromkeys(v["ref"] for v in mh_violations[:6]))
        p21_findings.append(
            (
                "error",
                f"P21:mounting_hole_keepout({len(mh_violations)})",
                float(mh0["x"]),
                float(mh0["y"]),
                (
                    f"P21 Mechanical Keepout Error: {len(mh_violations)} SMD component(s) encroach within "
                    f"< {mh_keepout:.1f} mil ({mh_keepout * 0.0254:.2f} mm) of mounting hole outer ring "
                    f"(worst: {mh0['ref']} L{mh0['layer_id']} gap={mh0['gap_to_ring_mil']:.2f} mil from {mh0['hole_id']}; "
                    f"affected: {sample_refs})."
                ),
                f"Keep all top/bottom SMD parts >= {mh_keepout:.0f} mil (recommended >= 55 mil) outside M2/M2.5/M3/M4 mounting hole outer rings.",
            )
        )
    if silk_text_overlap:
        so0 = silk_text_overlap[0]
        p21_findings.append(
            (
                "warning",
                f"P21:silk_over_silk({len(silk_text_overlap)})",
                float(so0["x"]),
                float(so0["y"]),
                (
                    f"P21 Silkscreen Collision: {len(silk_text_overlap)} same-layer designator text pair(s) collide "
                    f"(e.g. {so0['pair'][0]} / {so0['pair'][1]} L{so0['silk_layer_id']} gap={so0['gap_mil']:.2f} mil)."
                ),
                "Relocate overlapping designators cleanly using `pcb-ruler place_array` or explicit `draw-pcb` silk coordinates.",
            )
        )
    if silk_text_over_other_body:
        sb0 = silk_text_over_other_body[0]
        p21_findings.append(
            (
                "warning",
                f"P21:silk_over_body({len(silk_text_over_other_body)})",
                float(sb0["x"]),
                float(sb0["y"]),
                (
                    f"P21 Silkscreen Over Neighbor Body: {len(silk_text_over_other_body)} designator label(s) land "
                    f"on another component's body/pad area (e.g. '{sb0['designator']}' over {sb0['hit_component']})."
                ),
                "Place each designator strictly outside neighbor component bodies and pads (e.g. in >= 28 mil via streets).",
            )
        )
    if string_over_pad:
        sp0 = string_over_pad[0]
        preview = ", ".join(f"'{r['text']}'@{r['hit_pad']}" for r in string_over_pad[:5])
        p21_findings.append(
            (
                "error",
                f"P21:silk_string_over_pad({len(string_over_pad)})",
                float(sp0["x"]),
                float(sp0["y"]),
                (
                    f"P21 Functional STRING Over Pad: {len(string_over_pad)} standalone silkscreen STRING(s) overlap "
                    f"exposed pads ({preview})."
                ),
                "Move functional silkscreen labels into open soldermask space (Stage C after routing & pour).",
            )
        )
    if string_over_via:
        sv0 = string_over_via[0]
        p21_findings.append(
            (
                "warning",
                f"P21:silk_string_over_via({len(string_over_via)})",
                float(sv0["x"]),
                float(sv0["y"]),
                (
                    f"P21 Functional STRING Over Via: {len(string_over_via)} standalone silkscreen STRING(s) cross "
                    f"via rings (e.g. '{sv0['text']}' near {sv0['via_xy']})."
                ),
                "Nudge functional silkscreen labels clear of via rings for crisp legend legibility.",
            )
        )
    if string_over_silk:
        ss0 = string_over_silk[0]
        p21_findings.append(
            (
                "warning",
                f"P21:silk_string_over_silk({len(string_over_silk)})",
                float(ss0["x"]),
                float(ss0["y"]),
                (
                    f"P21 Functional STRING Collision: {len(string_over_silk)} standalone silkscreen STRING pair(s) "
                    f"collide with text (e.g. '{ss0['pair'][0]}' / '{ss0['pair'][1]}' L{ss0['silk_layer_id']})."
                ),
                "Separate overlapping functional silkscreen labels and designators.",
            )
        )
    if string_over_body:
        sbd0 = string_over_body[0]
        preview = ", ".join(f"'{r['text']}'@{r['hit_component']}({r['hit_target']})" for r in string_over_body[:5])
        p21_findings.append(
            (
                "warning",
                f"P21:silk_string_over_body({len(string_over_body)})",
                float(sbd0["x"]),
                float(sbd0["y"]),
                (
                    f"P21 Functional STRING Over Body/Silkbox: {len(string_over_body)} standalone silkscreen STRING(s) "
                    f"intrude onto component bodies or white frames ({preview})."
                ),
                "Place functional labels in clear soldermask corridors outside component bodies and white frames.",
            )
        )
    if cluster_pairs:
        cp0 = cluster_pairs[0]
        p21_findings.append(
            (
                "warning",
                f"P21:passive_via_channel({len(cluster_pairs)})",
                float(cp0["x"]),
                float(cp0["y"]),
                (
                    f"P21 Passive 4-Sided Box-In: {len(boxed_in_4sides)} SMD passive(s) across "
                    f"{len(cluster_pairs)} pair(s) are surrounded on all 4 sides at < 20.0 mil "
                    f"(e.g. {cp0['refs'][0]}/{cp0['refs'][1]} L{cp0['layer_id']} gap={cp0['gap_mil']:.2f} mil)."
                ),
                "Open at least one >= 20 mil escape corridor (or use >= 28 mil row streets for easy via fanout).",
            )
        )
    if len(pcb.components) >= 40 and visible_designators_count >= int(0.8 * len(pcb.components)) and standalone_strings_count == 0:
        bx1_sk, by1_sk, bx2_sk, by2_sk = pcb.board_bbox
        p21_findings.append(
            (
                "info",
                "P21:silk_hierarchy_advisory",
                0.5 * (bx1_sk + bx2_sk),
                0.5 * (by1_sk + by2_sk),
                (
                    f"CAL-08 Silkscreen Advisory: {visible_designators_count}/{len(pcb.components)} component designators visible "
                    "with 0 standalone functional labels; 7/9 commercial boards hide dense passive designators and add bold port/button labels."
                ),
                "Consider hiding dense 0201/0402 designators (`hide_designators`) and adding bold `silk_texts` labels on USB/keys/headers.",
            )
        )

    if solder_pad_errors:
        se0 = solder_pad_errors[0]
        p21_findings.append(
            (
                "error",
                f"P21:solderability_pad_error({len(solder_pad_errors)})",
                float(se0["x"]),
                float(se0["y"]),
                (
                    f"P21 Solderability / Pad Overlap Error: {len(solder_pad_errors)} pad pair(s) violate "
                    f"pad-to-pad or cross-side TH/SMD clearance (worst [{se0['kind']}]: {se0['pads'][0]}({se0['nets'][0]}) "
                    f"<-> {se0['pads'][1]}({se0['nets'][1]}) on L{se0['face_layer_id']} gap={se0['gap_mil']:.2f} mil)."
                ),
                "Separate overlapping pads, keep different-net SMD pads >= 4.5 mil, and keep opposite-side SMD pads >= 6.0 mil from TH pads.",
            )
        )
    if solder_pad_warnings:
        sw0 = solder_pad_warnings[0]
        p21_findings.append(
            (
                "warning",
                f"P21:solderability_pad_warning({len(solder_pad_warnings)})",
                float(sw0["x"]),
                float(sw0["y"]),
                (
                    f"P21 Solderability Pad Warning: {len(solder_pad_warnings)} pad pair(s) are tight or share copper "
                    f"(worst [{sw0['kind']}]: {sw0['pads'][0]} <-> {sw0['pads'][1]} L{sw0['face_layer_id']} gap={sw0['gap_mil']:.2f} mil)."
                ),
                "Increase spacing to >= 6.0 mil where feasible to prevent solder bridging during reflow or rework.",
            )
        )
    if tall_connector_solder_shadows:
        ts0 = tall_connector_solder_shadows[0]
        p21_findings.append(
            (
                "warning",
                f"P21:tall_connector_solder_shadow({len(tall_connector_solder_shadows)})",
                float(ts0["x"]),
                float(ts0["y"]),
                (
                    f"P21 Tall Connector Solder-Shadow Warning: {len(tall_connector_solder_shadows)} exterior SMD pad(s) "
                    f"sit < 8.0 mil (0.20 mm) from a tall/TH connector body (worst: {ts0['connector_ref']} -> {ts0['neighbor_ref']} "
                    f"gap={ts0['gap_mil']:.2f} mil / {ts0['gap_mm']:.3f} mm — rework / insertion scrape risk)."
                ),
                "Pull exterior SMD parts >= 10-20 mil clear of tall connector metal shells (e.g. RJ45/USB-C/XT60) for rework access.",
            )
        )
    p21_error_count = (
        len(body_collisions)
        + len(body_over_pad)
        + len(silk_courtyard_errors)
        + len(courtyard_errors)
        + len(mh_violations)
        + len(solder_pad_errors)
        + len(string_over_pad)
    )
    p21_warning_count = (
        len(silk_courtyard_warnings)
        + len(silk_whitebox_touch_overlaps)
        + len(silk_whitebox_sticking)
        + len(courtyard_warnings)
        + len(silk_text_overlap)
        + len(silk_text_over_other_body)
        + len(string_over_via)
        + len(string_over_silk)
        + len(string_over_body)
        + len(cluster_pairs)
        + len(solder_pad_warnings)
        + len(tall_connector_solder_shadows)
    )
    return {
        "summary": {
            "body_collisions": {
                "count": len(body_collisions),
                "items": body_collisions[:30],
            },
            "body_over_pad": {
                "count": len(body_over_pad),
                "items": body_over_pad[:30],
            },
            "silk_courtyard_overlap": {
                "warn_overlap_mil": round(silk_cy_warn, 2),
                "error_overlap_mil": round(silk_cy_err, 2),
                "sticking_gap_mil": round(silk_stick_lim, 2),
                "error_count": len(silk_courtyard_errors),
                "warning_count": len(silk_courtyard_warnings),
                "touch_overlap_count": len(silk_whitebox_touch_overlaps),
                "sticking_count": len(silk_whitebox_sticking),
                "errors": silk_courtyard_errors[:30],
                "warnings": silk_courtyard_warnings[:30],
                "touch_overlaps": silk_whitebox_touch_overlaps[:30],
                "sticking_pairs": silk_whitebox_sticking[:30],
            },
            "courtyard_body_clearance": {
                "error_limit_mil": round(err_lim, 2),
                "warning_limit_mil": round(warn_lim, 2),
                "error_count": len(courtyard_errors),
                "warning_count": len(courtyard_warnings),
                "errors": courtyard_errors[:30],
                "warnings": courtyard_warnings[:30],
            },
            "mounting_hole_keepout": {
                "keepout_margin_mil": round(mh_keepout, 2),
                "min_hole_diam_mil": round(mh_min_d, 2),
                "mounting_holes_detected": len(mounting_holes),
                "mounting_holes": [
                    {
                        "hole_id": mh.hole_id,
                        "owner": mh.owner,
                        "source": mh.source,
                        "x": mh.cx,
                        "y": mh.cy,
                        "hole_d_mil": mh.hole_d_mil,
                        "outer_ring_r_mil": mh.outer_ring_r_mil,
                        "keepout_r_mil": round(mh.outer_ring_r_mil + mh_keepout, 2),
                    }
                    for mh in mounting_holes
                ],
                "violation_count": len(mh_violations),
                "violated_refs": sorted({v["ref"] for v in mh_violations}),
                "violations": mh_violations[:100],
            },
            "silk_collision": {
                "silk_text_overlap_count": len(silk_text_overlap),
                "silk_text_over_other_body_count": len(silk_text_over_other_body),
                "checked_strings": sum(len(v) for v in string_boxes_by_layer.values()),
                "outside_board_legends": outside_board_legends,
                "string_over_pad_count": len(string_over_pad),
                "string_over_via_count": len(string_over_via),
                "string_over_silk_count": len(string_over_silk),
                "string_over_body_count": len(string_over_body),
                "silk_text_overlap": silk_text_overlap[:30],
                "silk_text_over_other_body": silk_text_over_other_body[:30],
                "string_over_pad": string_over_pad[:30],
                "string_over_via": string_over_via[:30],
                "string_over_silk": string_over_silk[:30],
                "string_over_body": string_over_body[:30],
            },
            "passive_via_channel_pitch": {
                "min_channel_mil": round(chan_lim, 2),
                "padlocked_passives_count": len(padlocked_passives),
                "boxed_in_4sides_count": len(boxed_in_4sides),
                "cluster_pair_count": len(cluster_pairs),
                "raw_tight_pair_count": len(raw_tight_pairs),
                "advisory_only": True,
                "cluster_pairs": cluster_pairs[:30],
            },
            "solderability_pad_clearance": {
                "diff_net_error_mil": 3.5,
                "diff_net_warn_mil": 6.0,
                "cross_side_th_error_mil": 6.0,
                "error_count": len(solder_pad_errors),
                "warning_count": len(solder_pad_warnings),
                "errors": solder_pad_errors[:30],
                "warnings": solder_pad_warnings[:30],
            },
            "tall_connector_solder_shadow": {
                "warn_limit_mil": 8.0,
                "count": len(tall_connector_solder_shadows),
                "items": tall_connector_solder_shadows[:30],
            },
            "hollow_cavity_exempt_pairs": cavity_exempt_pairs,
            "silk_hierarchy": {
                "visible_designators": visible_designators_count,
                "total_components": len(pcb.components),
                "standalone_strings": standalone_strings_count,
            },
            "error_count": p21_error_count,
            "warning_count": p21_warning_count,
            "total_issues": p21_error_count + p21_warning_count,
        },
        "findings": p21_findings,
    }


_EDGE_CONN_REF_RE = re.compile(
    r"^(?:J|CN|SW|CON|P|USB|HDMI|RJ|TF|SIM|JACK|KEY|BTN|CARD|TYPEC|FPC)\d*[A-Za-z0-9_]*$",
    re.IGNORECASE,
)
_NON_CONN_REF_RE = re.compile(r"^(?:U|R|C|L|D|Q|F|X|Y|FB|LED|TVS|RV|RLY|TP|MH|MARK|FID|ZD|MK)\d", re.IGNORECASE)
_MECH_PAD_NET_OK_RE = re.compile(
    r"^(?:|NC|DNC\d*|N/C|GND\w*|AGND\w*|DGND\w*|PGND\w*|FGND\w*|SGND\w*|CGND\w*|CHASSIS\w*|SHIELD\w*|EARTH\w*|PE|VSS\w*|SHELL\w*|MOUNT\w*|MECH\w*)$",
    re.IGNORECASE,
)


def _board_straight_edge_spans(
    outline_pts: list[tuple[float, float]],
    *,
    tol: float = 0.75,
) -> tuple[tuple[float, float, float, float], dict[str, tuple[float, float] | None]]:
    bb = (
        min(p[0] for p in outline_pts),
        min(p[1] for p in outline_pts),
        max(p[0] for p in outline_pts),
        max(p[1] for p in outline_pts),
    )
    spans: dict[str, tuple[float, float] | None] = {"left": None, "right": None, "bottom": None, "top": None}

    def _upd(key: str, lo: float, hi: float) -> None:
        cur = spans[key]
        if cur is None or (hi - lo) > (cur[1] - cur[0]):
            spans[key] = (lo, hi)

    n = len(outline_pts)
    for i in range(n):
        a = outline_pts[i]
        b = outline_pts[(i + 1) % n]
        if abs(a[0] - bb[0]) <= tol and abs(b[0] - bb[0]) <= tol:
            _upd("left", min(a[1], b[1]), max(a[1], b[1]))
        if abs(a[0] - bb[2]) <= tol and abs(b[0] - bb[2]) <= tol:
            _upd("right", min(a[1], b[1]), max(a[1], b[1]))
        if abs(a[1] - bb[1]) <= tol and abs(b[1] - bb[1]) <= tol:
            _upd("bottom", min(a[0], b[0]), max(a[0], b[0]))
        if abs(a[1] - bb[3]) <= tol and abs(b[1] - bb[3]) <= tol:
            _upd("top", min(a[0], b[0]), max(a[0], b[0]))
    return bb, spans


def _corner_arc_recess_mil(
    poly: list[tuple[float, float]],
    obb: tuple[float, float, float, float],
    side_name: str,
    perp_lo: float,
    perp_hi: float,
) -> float:
    """Return max distance the rounded outline recesses inward from the flat edge tangent across `[perp_lo, perp_hi]`."""
    n = len(poly)
    if n < 3:
        return 0.0
    worst = 0.0
    for q in (perp_lo, perp_hi):
        hits: list[float] = []
        for i in range(n):
            ax, ay = poly[i]
            bx, by = poly[(i + 1) % n]
            if side_name in {"left", "right"}:
                if (ay <= q <= by) or (by <= q <= ay):
                    if abs(by - ay) < 1e-6:
                        hits.extend([ax, bx])
                    else:
                        t = (q - ay) / (by - ay)
                        hits.append(ax + t * (bx - ax))
            else:
                if (ax <= q <= bx) or (bx <= q <= ax):
                    if abs(bx - ax) < 1e-6:
                        hits.extend([ay, by])
                    else:
                        t = (q - ax) / (bx - ax)
                        hits.append(ay + t * (by - ay))
        if not hits:
            continue
        if side_name == "left":
            worst = max(worst, min(hits) - obb[0])
        elif side_name == "right":
            worst = max(worst, obb[2] - max(hits))
        elif side_name == "bottom":
            worst = max(worst, min(hits) - obb[1])
        else:
            worst = max(worst, obb[3] - max(hits))
    return max(0.0, worst)


def audit_board_edge_overhang(
    pcb: ParsedPcb,
    *,
    board_plan: Any | None = None,
    edge_margin_mil: float = 0.0,
    max_overhang_ratio: float = 0.50,
    warn_overhang_ratio: float = 0.35,
    max_straight_shell_overhang_mil: float = 65.0,
    max_flange_arc_recess_mil: float = 15.0,
) -> dict[str, Any]:
    """Gate P22: Rounded-polygon component containment & edge-connector overhang hard gate (Wave 7.5.1 calibrated)."""
    from .pcb_metrics import (
        component_body_bbox,
        is_exempt_structural_component,
        is_hollow_cavity_connector,
    )

    poly = list(pcb.board_outline or ())
    findings: list[tuple[str, str, float, float, str, str]] = []
    violations: list[dict[str, Any]] = []
    warnings_list: list[dict[str, Any]] = []
    exempt_connectors: list[dict[str, Any]] = []

    if len(poly) < 3:
        return {
            "summary": {
                "status": "UNMEASURED_MISSING_OUTLINE",
                "error_count": 0,
                "warning_count": 0,
                "violations": [],
                "warnings": [],
                "exempt_connectors": [],
            },
            "findings": [],
        }

    comps_all = [c for c in pcb.components.values() if c.pads]
    if comps_all:
        inside_centers = sum(1 for c in comps_all if point_in_polygon(c.x, c.y, poly, eps=2.0))
        if inside_centers < max(1, int(0.5 * len(comps_all))):
            return {
                "summary": {
                    "status": "UNMEASURED_OPEN_OUTLINE",
                    "centers_inside": inside_centers,
                    "components_total": len(comps_all),
                    "error_count": 0,
                    "warning_count": 0,
                    "violations": [],
                    "warnings": [],
                    "exempt_connectors": [],
                },
                "findings": [],
            }

    obb, flat_spans = _board_straight_edge_spans(poly)
    edge_decls = dict(getattr(board_plan, "edge_connectors", None) or {}) if board_plan is not None else {}
    eps = 0.5
    margin = max(0.0, float(edge_margin_mil))

    for des, comp in sorted(pcb.components.items()):
        if not comp.pads or is_exempt_structural_component(comp):
            continue
        bb = component_body_bbox(comp)
        sample_pts = (
            (bb[0], bb[1]),
            (bb[2], bb[1]),
            (bb[2], bb[3]),
            (bb[0], bb[3]),
            (0.5 * (bb[0] + bb[2]), bb[1]),
            (0.5 * (bb[0] + bb[2]), bb[3]),
            (bb[0], 0.5 * (bb[1] + bb[3])),
            (bb[2], 0.5 * (bb[1] + bb[3])),
        )
        outside = [pt for pt in sample_pts if not point_in_polygon(pt[0], pt[1], poly, eps=0.5)]
        if not outside:
            if margin > 0.0:
                gap_e = min(_poly_point_dist(poly, px, py) for px, py in sample_pts[:4])
                if gap_e < margin - 0.1:
                    warnings_list.append(
                        {"ref": des, "reason": "tight_board_edge_margin", "gap_mil": round(gap_e, 2), "x": round(comp.x, 1), "y": round(comp.y, 1)}
                    )
            continue

        decl = edge_decls.get(des)
        is_conn = (
            bool(decl)
            or is_hollow_cavity_connector(comp)
            or (not _NON_CONN_REF_RE.match(des) and bool(_EDGE_CONN_REF_RE.match(des)))
        )
        cx_c, cy_c = 0.5 * (bb[0] + bb[2]), 0.5 * (bb[1] + bb[3])
        if not is_conn:
            rec_v = {
                "ref": des,
                "reason": "non_connector_off_board",
                "body_bbox_mil": [round(v, 2) for v in bb],
                "x": round(cx_c, 1),
                "y": round(cy_c, 1),
            }
            violations.append(rec_v)
            findings.append(
                (
                    "error",
                    f"P22:{des}(off_board)",
                    cx_c,
                    cy_c,
                    f"Component {des} body_bbox {[round(v, 1) for v in bb]} extends outside the rounded board outline.",
                    f"Move {des} fully inside the rounded board outline polygon.",
                )
            )
            continue

        over_sides: list[tuple[str, float, float]] = []
        if obb[0] - bb[0] > eps:
            over_sides.append(("left", obb[0] - bb[0], max(1.0, bb[2] - bb[0])))
        if bb[2] - obb[2] > eps:
            over_sides.append(("right", bb[2] - obb[2], max(1.0, bb[2] - bb[0])))
        if obb[1] - bb[1] > eps:
            over_sides.append(("bottom", obb[1] - bb[1], max(1.0, bb[3] - bb[1])))
        if bb[3] - obb[3] > eps:
            over_sides.append(("top", bb[3] - obb[3], max(1.0, bb[3] - bb[1])))

        elec_out = [
            f"{des}.{p.num}"
            for p in comp.pads
            if not _MECH_PAD_NET_OK_RE.match(str(p.net or "").strip())
            and not point_in_polygon(p.x, p.y, poly, eps=0.5)
        ]
        err_reason = ""
        side_name = over_sides[0][0] if len(over_sides) == 1 else ""
        over_mil = over_sides[0][1] if len(over_sides) == 1 else 0.0
        over_ratio = (over_sides[0][1] / over_sides[0][2]) if len(over_sides) == 1 else 1.0

        if len(over_sides) > 1:
            err_reason = "multi_side_overhang"
        elif len(over_sides) == 0:
            err_reason = "corner_arc_protrusion"
        else:
            flat = flat_spans.get(side_name)
            perp_lo, perp_hi = (bb[1], bb[3]) if side_name in {"left", "right"} else (bb[0], bb[2])
            if flat is None:
                err_reason = "corner_arc_protrusion"
            elif perp_lo < flat[0] - eps or perp_hi > flat[1] + eps:
                # CAL-07: Allow legitimate commercial side connectors/switches (e.g. Candis USB2/SW2) whose
                # SMT pads remain fully inside the board and shell overhang stays <= 65 mil with minor corner
                # flange overlap (arc recess <= 15 mil), while still catching deep corner-arc intrusions
                # (e.g. PocketEdge J2 at 71.5 mil or test J2 with 30.6 mil arc recess).
                arc_recess = _corner_arc_recess_mil(poly, obb, side_name, perp_lo, perp_hi)
                if not (
                    not elec_out
                    and over_mil <= max_straight_shell_overhang_mil
                    and arc_recess <= max_flange_arc_recess_mil
                ):
                    err_reason = "corner_arc_protrusion"
            if not err_reason and isinstance(decl, dict):
                decl_side = str(decl.get("socket_side") or decl.get("side") or "").strip().lower()
                decl_max = decl.get("max_overhang_mil", decl.get("overhang_mil"))
                if decl_side and decl_side != side_name:
                    err_reason = "non_socket_side_overhang"
                elif decl_max is not None and over_mil > float(decl_max) + 0.5:
                    err_reason = "exceeds_declared_overhang"
            if not err_reason and over_ratio >= max_overhang_ratio:
                err_reason = "overhang_exceeds_half_body"
            if not err_reason and elec_out:
                err_reason = "electrical_pad_off_board"

        if err_reason:
            rec_v = {
                "ref": des,
                "reason": err_reason,
                "side": side_name or None,
                "overhang_mil": round(over_mil, 2),
                "overhang_ratio": round(over_ratio, 3),
                "electrical_pads_outside": elec_out[:8],
                "body_bbox_mil": [round(v, 2) for v in bb],
                "x": round(cx_c, 1),
                "y": round(cy_c, 1),
            }
            violations.append(rec_v)
            findings.append(
                (
                    "error",
                    f"P22:{des}({err_reason})",
                    cx_c,
                    cy_c,
                    (
                        f"Edge connector {des} violates rounded board-edge containment ({err_reason}): "
                        f"side={side_name or 'corner'}, overhang={over_mil:.1f} mil ({over_ratio * 100:.0f}% of body), "
                        f"elec_out={elec_out[:4]}."
                    ),
                    f"Align {des} so only its declared socket side sits on a flat straight edge clear of corner arcs and < 50% overhang.",
                )
            )
        else:
            info_c = {
                "ref": des,
                "side": side_name,
                "overhang_mil": round(over_mil, 2),
                "overhang_ratio": round(over_ratio, 3),
                "x": round(cx_c, 1),
                "y": round(cy_c, 1),
            }
            exempt_connectors.append(info_c)
            if over_ratio >= warn_overhang_ratio:
                warnings_list.append({**info_c, "reason": "deep_connector_overhang_verify_3d"})
                findings.append(
                    (
                        "warning",
                        f"P22:{des}(deep_overhang)",
                        cx_c,
                        cy_c,
                        (
                            f"Edge connector {des} overhangs {side_name} edge by {over_mil:.1f} mil "
                            f"({over_ratio * 100:.0f}% of 2D L48 body); verify 3D metal/plastic shell clearance."
                        ),
                        "Check 3D top/bottom/iso render to confirm real 3D housing is mechanically supported.",
                    )
                )

    return {
        "summary": {
            "status": "CHECKED",
            "error_count": len(violations),
            "warning_count": len(warnings_list),
            "violations": violations[:40],
            "warnings": warnings_list[:40],
            "exempt_connectors": exempt_connectors[:40],
        },
        "findings": findings,
    }


def audit_via_body_and_pad_dfm(
    pcb: ParsedPcb,
    *,
    min_foreign_pad_gap_mil: float = 2.0,
    bga_vippo: bool | None = None,
) -> dict[str, Any]:
    """Gate P23: Through-via encroachment into foreign SMD pads (HARD error) & foreign compact bodies (warning)."""
    from .eprj3_parser import active_copper_layers
    from .pcb_metrics import (
        component_body_bbox,
        detect_bga_arrays,
        is_exempt_bga_vippo_pad,
        is_exempt_structural_component,
    )

    pad_errors: list[dict[str, Any]] = []
    body_warnings: list[dict[str, Any]] = []
    findings: list[tuple[str, str, float, float, str, str]] = []
    layer_cnt = len(active_copper_layers(pcb))
    bga_enabled = bool(bga_vippo) if bga_vippo is not None else (layer_cnt >= 6)
    bga_arrays = detect_bga_arrays(pcb) if bga_enabled else []
    passive_or_small_re = re.compile(r"^(?:R|C|L|FB|D|LED|TVS|Q|U)\d+$", re.IGNORECASE)

    comps_list = [
        (des, comp, component_body_bbox(comp))
        for des, comp in sorted(pcb.components.items())
        if comp.pads and not is_exempt_structural_component(comp)
    ]

    for v in pcb.vias:
        vr = 0.5 * float(v.via_d)
        vnet_u = (v.net or "").strip().upper()
        for des, comp, bb in comps_list:
            pb = comp.pad_bbox
            if v.x + vr + min_foreign_pad_gap_mil < min(bb[0], pb[0]) - 30.0:
                continue
            if v.x - vr - min_foreign_pad_gap_mil > max(bb[2], pb[2]) + 30.0:
                continue
            if v.y + vr + min_foreign_pad_gap_mil < min(bb[1], pb[1]) - 30.0:
                continue
            if v.y - vr - min_foreign_pad_gap_mil > max(bb[3], pb[3]) + 30.0:
                continue

            owns_via = any(
                (
                    (p.net or "").strip().upper() == vnet_u
                    or (bga_enabled and is_exempt_bga_vippo_pad(bga_arrays, des, p, layer_cnt, bga_vippo=bga_vippo))
                )
                and (p.x - 0.5 * p.width - 2.0) <= v.x <= (p.x + 0.5 * p.width + 2.0)
                and (p.y - 0.5 * p.height - 2.0) <= v.y <= (p.y + 0.5 * p.height + 2.0)
                for p in comp.pads
            )
            if owns_via:
                continue

            for p in comp.pads:
                if p.layer_id not in {1, 2, 12}:
                    continue
                if (p.net or "").strip().upper() == vnet_u:
                    continue
                if str(getattr(p, "pad_shape", "") or "").upper() in {"ELLIPSE", "CIRCLE"} and abs(p.width - p.height) <= 0.1:
                    gap = math.hypot(v.x - p.x, v.y - p.y) - 0.5 * p.width - vr
                else:
                    gap = _rect_point_gap(
                        p.x - 0.5 * p.width,
                        p.y - 0.5 * p.height,
                        p.x + 0.5 * p.width,
                        p.y + 0.5 * p.height,
                        v.x,
                        v.y,
                    ) - vr
                if gap < min_foreign_pad_gap_mil - 0.05:
                    pad_errors.append(
                        {
                            "via_id": v.via_id,
                            "via_net": v.net,
                            "hit_pad": f"{des}.{p.num}",
                            "pad_net": p.net,
                            "gap_mil": round(gap, 2),
                            "x": round(v.x, 1),
                            "y": round(v.y, 1),
                        }
                    )
                    break

            if (
                passive_or_small_re.match(des)
                and len(comp.pads) < 40
                and not any((p.net or "").strip().upper() == vnet_u for p in comp.pads)
                and (bb[0] + 1.0) <= v.x <= (bb[2] - 1.0)
                and (bb[1] + 1.0) <= v.y <= (bb[3] - 1.0)
            ):
                body_warnings.append(
                    {
                        "via_id": v.via_id,
                        "via_net": v.net,
                        "component": des,
                        "comp_layer_id": comp.layer_id,
                        "footprint": comp.footprint_name,
                        "x": round(v.x, 1),
                        "y": round(v.y, 1),
                    }
                )

    if pad_errors:
        pe0 = pad_errors[0]
        findings.append(
            (
                "error",
                f"P23:via_foreign_pad({len(pad_errors)})",
                float(pe0["x"]),
                float(pe0["y"]),
                (
                    f"P23 Via-to-Foreign-Pad Error: {len(pad_errors)} via(s) encroach within < {min_foreign_pad_gap_mil:.1f} mil "
                    f"of foreign SMD pads (worst: VIA({pe0['via_net']}) <-> {pe0['hit_pad']}({pe0['pad_net']}) gap={pe0['gap_mil']:.2f} mil)."
                ),
                "Move the via clear of foreign SMD pads by >= 4.0-5.5 mil solder-mask web clearance.",
            )
        )
    if body_warnings:
        bw0 = body_warnings[0]
        sample = ", ".join(dict.fromkeys(f"{r['via_net']}@{r['component']}" for r in body_warnings[:6]))
        findings.append(
            (
                "warning",
                f"P23:via_in_foreign_body({len(body_warnings)})",
                float(bw0["x"]),
                float(bw0["y"]),
                (
                    f"P23 Via Under Foreign Body Warning: {len(body_warnings)} via(s) land inside foreign compact component/inductor bodies "
                    f"({sample})."
                ),
                "Keep foreign signal/ground vias outside SMD passive, power-inductor, and small-IC bodies when routing space allows.",
            )
        )

    return {
        "summary": {
            "foreign_pad_errors": len(pad_errors),
            "foreign_body_warnings": len(body_warnings),
            "pad_errors": pad_errors[:30],
            "body_warnings": body_warnings[:30],
        },
        "findings": findings,
    }


def audit_power_and_system_advisories(
    pcb: ParsedPcb,
    *,
    board_plan: Any | None = None,
    buck_min_copper_width_mil: float = 10.0,
    power_min_width_mil: float = 8.0,
) -> dict[str, Any]:
    """Gates P24/P25 & non-blocking system-level advisories (Wave 7.5)."""
    from .pcb_metrics import GND_NET_RE, POWER_RAIL_RE, detect_pcb_mounting_holes

    exemptions = (
        {str(x).strip().upper() for x in (getattr(board_plan, "exemptions", None) or ())}
        if board_plan is not None
        else set()
    )
    findings: list[tuple[str, str, str, float, float, str, str]] = []

    pours_by_net_u: dict[str, list[Any]] = {}
    for pr in (*pcb.pours, *getattr(pcb, "fills", ())):
        if pr.net:
            pours_by_net_u.setdefault(pr.net.strip().upper(), []).append(pr)

    tracks_by_net: dict[str, list[PcbTrack]] = {}
    for t in pcb.tracks:
        if t.net:
            tracks_by_net.setdefault(t.net, []).append(t)

    sw_ind_re = re.compile(r"(?:^|_)(?:SW|LX|PH)(?:$|_|\d)|BUCK.*SW|SW_?\d*$", re.IGNORECASE)
    rf_net_re = re.compile(r"(?:^|_)(?:RF|ANT|WIFI|BLE|BT|2G4)(?:$|_|\d)", re.IGNORECASE)
    buck_thin: list[dict[str, Any]] = []
    for des, comp in sorted(pcb.components.items()):
        if not re.match(r"^L\d+$", des, re.IGNORECASE) or len(comp.pads) != 2:
            continue
        p0, p1 = comp.pads[0], comp.pads[1]
        n0, n1 = (p0.net or "").strip(), (p1.net or "").strip()
        if rf_net_re.search(n0) or rf_net_re.search(n1):
            continue
        val_s = f"{comp.value} {comp.mpn}".upper()
        if re.search(r"\b\d+(?:\.\d+)?\s*NH\b", val_s):
            continue
        sw_net = n0 if sw_ind_re.search(n0) else (n1 if sw_ind_re.search(n1) else "")
        out_net = n1 if sw_net == n0 else n0
        if not sw_net or not out_net:
            continue
        has_ic = any(
            re.match(r"^U\d+$", ud, re.IGNORECASE) and any(up.net == sw_net for up in uc.pads)
            for ud, uc in pcb.components.items()
        )
        if not has_ic:
            continue
        for rail_n in (sw_net, out_net):
            has_pour = bool(pours_by_net_u.get(rail_n.upper()))
            r_trks = tracks_by_net.get(rail_n, [])
            if has_pour or not r_trks:
                continue
            max_w = max(float(t.width) for t in r_trks)
            if max_w < buck_min_copper_width_mil - 0.1:
                buck_thin.append(
                    {
                        "inductor": des,
                        "net": rail_n,
                        "max_width_mil": round(max_w, 2),
                        "track_count": len(r_trks),
                        "x": round(comp.x, 1),
                        "y": round(comp.y, 1),
                    }
                )
    if buck_thin and "P24_BUCK_POWER_LOOP_THIN" not in exemptions:
        bt0 = buck_thin[0]
        findings.append(
            (
                "P24_BUCK_POWER_LOOP_THIN",
                "warning",
                f"P24:{bt0['inductor']}/{bt0['net']}",
                float(bt0["x"]),
                float(bt0["y"]),
                (
                    f"Buck switching loop has {len(buck_thin)} thin rail(s) without copper pour/fill backing "
                    f"(e.g. {bt0['inductor']} net '{bt0['net']}' max_width={bt0['max_width_mil']:.1f} mil < {buck_min_copper_width_mil:.1f} mil)."
                ),
                "Widen SW/VIN/VOUT switching loop copper or add a compact local copper fill/pour to minimize parasitic inductance and IR drop.",
            )
        )

    pwr_ctrl_re = re.compile(r"(?:_EN|_PG|_PGOOD|_SNS|_SENSE|_FB|_ADC|_MON|_DET|_SEL|_RST|_ALERT|_FAULT|_SHDN)$", re.IGNORECASE)
    thin_pwr_rails: list[dict[str, Any]] = []
    for net_n, r_trks in sorted(tracks_by_net.items()):
        nu = net_n.strip().upper()
        if not nu or GND_NET_RE.match(nu) or pwr_ctrl_re.search(nu):
            continue
        if not POWER_RAIL_RE.match(nu):
            continue
        if pours_by_net_u.get(nu):
            continue
        widths = sorted(float(t.width) for t in r_trks)
        max_w = widths[-1]
        if max_w < power_min_width_mil - 0.1 and len(r_trks) >= 2:
            t0 = r_trks[0]
            thin_pwr_rails.append(
                {
                    "net": net_n,
                    "track_count": len(r_trks),
                    "min_width_mil": round(widths[0], 2),
                    "median_width_mil": round(widths[len(widths) // 2], 2),
                    "max_width_mil": round(max_w, 2),
                    "x": round(0.5 * (t0.x1 + t0.x2), 1),
                    "y": round(0.5 * (t0.y1 + t0.y2), 1),
                }
            )
    if thin_pwr_rails and "P25_POWER_RAIL_THIN_TRACE" not in exemptions:
        tp0 = thin_pwr_rails[0]
        names = ", ".join(f"{r['net']}({r['max_width_mil']:.1f}mil)" for r in thin_pwr_rails[:5])
        findings.append(
            (
                "P25_POWER_RAIL_THIN_TRACE",
                "warning",
                f"P25:{len(thin_pwr_rails)} rail(s)",
                float(tp0["x"]),
                float(tp0["y"]),
                (
                    f"Power-tier trace width advisory: {len(thin_pwr_rails)} power rail(s) have no pour/fill backing and "
                    f"max track width < {power_min_width_mil:.1f} mil ({names})."
                ),
                "Use tiered widths (e.g. >= 12-20 mil or power plane/pour) for main supply rails according to actual load current.",
            )
        )

    bare_rf_re = re.compile(r"(?:ESP32[-_ ]?(?:S3|C3|C6|C2|H2|S2)|NRF5[234]\d*|STM32WB\d*)", re.IGNORECASE)
    module_re = re.compile(r"(?:WROOM|WROVER|MINI|MOD(?:ULE)?|U\.FL|STAMP|SOLDER_MODULE)", re.IGNORECASE)
    ant_re = re.compile(r"(?:^ANT\d*$|^AE\d*$|U\.?FL|IPEX|SMA|2450AT|CERAMIC.?ANT|PCB.?ANT|ANTENNA)", re.IGNORECASE)
    has_antenna = any(
        ant_re.search(f"{des} {c.mpn} {c.value} {c.footprint_name}")
        for des, c in pcb.components.items()
    ) or any(
        re.search(r"(?:^|_)(?:ANT|RF_OUT|RF_ANT|WIFI_ANT|BLE_ANT)(?:$|_)", p.net or "", re.IGNORECASE)
        for c in pcb.components.values()
        for p in c.pads
    )
    bare_rf_chips = [
        (des, c)
        for des, c in sorted(pcb.components.items())
        if re.match(r"^U\d+$", des, re.IGNORECASE)
        and bare_rf_re.search(f"{c.mpn} {c.value}")
        and not module_re.search(f"{c.mpn} {c.value} {c.footprint_name}")
    ]
    rf_advisory = False
    if bare_rf_chips and not has_antenna and "ADVISORY_RF_ANTENNA_MISSING" not in exemptions:
        rf_advisory = True
        rd, rc = bare_rf_chips[0]
        findings.append(
            (
                "ADVISORY_RF_ANTENNA_MISSING",
                "warning",
                f"RF:{rd}",
                round(rc.x, 1),
                round(rc.y, 1),
                (
                    f"Bare wireless chip {rd} ({rc.mpn or rc.value}) detected with no antenna connector/ceramic antenna "
                    f"or RF matching network on the board."
                ),
                "Add a 50-ohm pi-match + antenna (IPEX/ceramic/PCB) or declare exemption if RF is intentionally unused.",
            )
        )

    mh_count = len(detect_pcb_mounting_holes(pcb))
    mh_advisory = False
    if mh_count == 0 and "ADVISORY_NO_MOUNTING_HOLES" not in exemptions:
        mh_advisory = True
        bx1, by1, bx2, by2 = pcb.board_bbox
        findings.append(
            (
                "ADVISORY_NO_MOUNTING_HOLES",
                "warning",
                "MECH:mounting_holes(0)",
                round(0.5 * (bx1 + bx2), 1),
                round(0.5 * (by1 + by2), 1),
                "Board has 0 detected mounting holes (M2/M2.5/M3/M4+); confirm mechanical enclosure mounting plan.",
                "Add corner mounting holes or explicitly exempt if this board is press-fit / adhesive / plug-in mounted.",
            )
        )

    return {
        "summary": {
            "buck_thin_rails": buck_thin,
            "thin_power_rails": thin_pwr_rails,
            "bare_rf_missing_antenna": rf_advisory,
            "mounting_holes_detected": mh_count,
            "missing_mounting_holes_advisory": mh_advisory,
            "exemptions_active": sorted(exemptions),
        },
        "findings": findings,
    }


_P26_EXEMPT_REF_RE = re.compile(r"^(?:TP|MP|MH|H|M|MK|FID|LOGO|SLOT|HOLE)\d*$", re.IGNORECASE)
_P26_EXEMPT_META_RE = re.compile(
    r"(?:TEST[-_ ]?POINT|FIDUCIAL|MOUNT(?:ING)?[-_ ]?HOLE|HEATSINK|MARK\b|MOUSE[-_ ]?BITE|LOGO|GRAPHIC|PANEL|SLOT[-_ ]?HOLE)",
    re.IGNORECASE,
)
_P26_SMD_SIZE_RE = re.compile(r"(?:^|[^0-9])(0201|0402|0603|0805|1206|1210|2010|2512)(?:$|[^0-9])")
_P26_ANON_NET_RE = re.compile(r"^\$\d+N\d+$")
_P26_COMMON_VALUES: dict[str, str] = {
    "100NF": "100nF",
    "0.1UF": "100nF",
    "100N": "100nF",
    "104": "100nF",
    "10NF": "10nF",
    "10N": "10nF",
    "103": "10nF",
    "1NF": "1nF",
    "1N": "1nF",
    "102": "1nF",
    "1UF": "1uF",
    "1U": "1uF",
    "10UF": "10uF",
    "10U": "10uF",
    "22UF": "22uF",
    "22U": "22uF",
    "22PF": "22pF",
    "22P": "22pF",
    "10K": "10k",
    "10KOHM": "10k",
    "10KΩ": "10k",
    "4.7K": "4.7k",
    "4K7": "4.7k",
    "5.1K": "5.1k",
    "5K1": "5.1k",
    "1K": "1k",
    "1KOHM": "1k",
    "2.2K": "2.2k",
    "2K2": "2.2k",
    "47K": "47k",
    "100K": "100k",
    "100R": "100R",
    "100OHM": "100R",
    "100Ω": "100R",
    "0R": "0R",
    "0OHM": "0R",
    "0Ω": "0R",
    "22R": "22R",
    "33R": "33R",
}


def _normalize_p26_value(raw: str) -> str | None:
    s = re.sub(r"\s+", "", (raw or "").upper())
    s = s.split("/")[0].split(",")[0]
    s = re.sub(r"(?:±?\d+%|[XCN][57O][RGP]|\d+V)$", "", s)
    return _P26_COMMON_VALUES.get(s)


def audit_part_standardization_p26(
    pcb: ParsedPcb,
    *,
    strict_3d: bool = False,
) -> dict[str, Any]:
    """Gate P26: 100% 3D model coverage, passive BOM package fragmentation & anonymous power/switch net audit (Wave 7.7)."""
    from .pcb_metrics import is_exempt_structural_component

    total_fitted = 0
    with_3d_count = 0
    exempt_count = 0
    missing_3d_items: list[dict[str, Any]] = []
    pkg_by_cat: dict[str, dict[str, int]] = {"R": {}, "C": {}}
    val_pkgs: dict[tuple[str, str], dict[str, list[str]]] = {}

    for des, comp in sorted(pcb.components.items()):
        meta_s = f"{comp.footprint_name} {comp.value} {comp.mpn}"
        is_exempt = (
            is_exempt_structural_component(comp)
            or bool(_P26_EXEMPT_REF_RE.match(des.strip()))
            or bool(_P26_EXEMPT_META_RE.search(meta_s))
            or (len(comp.pads) <= 1 and not comp.footprint_name.strip())
        )
        if is_exempt:
            exempt_count += 1
            continue
        if not comp.add_into_bom:
            exempt_count += 1
            continue
        total_fitted += 1
        m3 = str(getattr(comp, "model_3d", "") or "").strip()
        if m3:
            with_3d_count += 1
        else:
            missing_3d_items.append(
                {
                    "ref": des,
                    "footprint": comp.footprint_name,
                    "lcsc": comp.lcsc,
                    "value": comp.value,
                    "x": round(comp.x, 2),
                    "y": round(comp.y, 2),
                }
            )
        # Passive package fragmentation (2-pin R/C SMD)
        cat = "R" if re.match(r"^R\d+", des, re.IGNORECASE) else ("C" if re.match(r"^C\d+", des, re.IGNORECASE) else "")
        if cat and len(comp.pads) == 2 and all(p.hole_d <= 0.1 for p in comp.pads):
            m_sz = _P26_SMD_SIZE_RE.search((comp.footprint_name or "").upper())
            if m_sz:
                sz = m_sz.group(1)
                pkg_by_cat[cat][sz] = pkg_by_cat[cat].get(sz, 0) + 1
                norm_v = _normalize_p26_value(comp.value or "")
                if norm_v:
                    val_pkgs.setdefault((cat, norm_v), {}).setdefault(sz, []).append(des)

    missing_3d_count = len(missing_3d_items)
    coverage_pct = round(100.0 * with_3d_count / total_fitted, 2) if total_fitted > 0 else 100.0

    fragmented_categories: dict[str, dict[str, int]] = {
        cat: dict(sorted(counts.items()))
        for cat, counts in pkg_by_cat.items()
        if len(counts) >= 4
    }
    split_common_values: list[dict[str, Any]] = []
    for (cat, norm_v), by_sz in sorted(val_pkgs.items()):
        if len(by_sz) >= 2:
            split_common_values.append(
                {
                    "category": cat,
                    "value": norm_v,
                    "packages": {sz: sorted(refs) for sz, refs in sorted(by_sz.items())},
                }
            )

    # Anonymous `$1N*` / `$2N*` power/switch net audit
    anon_nets = sorted(n for n in pcb.nets if _P26_ANON_NET_RE.match((n or "").strip()))
    max_width_by_net: dict[str, float] = {}
    for tr in pcb.tracks:
        if tr.net in anon_nets:
            w = float(tr.width)
            if w > max_width_by_net.get(tr.net, 0.0):
                max_width_by_net[tr.net] = w
    ind_nets: set[str] = set()
    pwr_comp_hits: dict[str, int] = {}
    for des, comp in pcb.components.items():
        du = des.upper()
        is_ind = bool(re.match(r"^L\d+$", du)) and len(comp.pads) == 2 and "NH" not in f"{comp.value} {comp.mpn}".upper()
        is_pwr_dev = bool(re.match(r"^(?:U|Q|D|F|FB)\d+$", du))
        for pd in comp.pads:
            if pd.net not in anon_nets:
                continue
            if is_ind:
                ind_nets.add(pd.net)
            if is_pwr_dev:
                pwr_comp_hits[pd.net] = pwr_comp_hits.get(pd.net, 0) + 1
    anon_power_or_switch_nets: list[dict[str, Any]] = []
    for an in anon_nets:
        mw = round(max_width_by_net.get(an, 0.0), 2)
        is_ind_hit = an in ind_nets
        if is_ind_hit or mw >= 15.0:
            anon_power_or_switch_nets.append(
                {
                    "net": an,
                    "reason": "inductor_or_switch_node" if is_ind_hit else f"wide_track_{mw}mil",
                    "max_track_width_mil": mw,
                    "power_dev_pins": pwr_comp_hits.get(an, 0),
                }
            )

    p26_findings: list[tuple[str, str, float, float, str, str]] = []
    bx1, by1, bx2, by2 = pcb.board_bbox
    cx_b, cy_b = 0.5 * (bx1 + bx2), 0.5 * (by1 + by2)
    if missing_3d_count > 0:
        sev_3d = "error" if strict_3d else "warning"
        sample_m = ", ".join(f"{it['ref']}({it['footprint'] or 'no-fp'}/{it['lcsc'] or 'no-lcsc'})" for it in missing_3d_items[:6])
        p26_findings.append(
            (
                sev_3d,
                f"P26:missing_3d({missing_3d_count})",
                float(missing_3d_items[0]["x"]),
                float(missing_3d_items[0]["y"]),
                (
                    f"P26 Missing 3D Models: {missing_3d_count}/{total_fitted} fitted part(s) lack a 3D Model binding "
                    f"(coverage={coverage_pct:.1f}%; e.g. {sample_m})."
                ),
                "Hydrate LCSC parts via `--live` / `SYS_LIB` or bind official passive 3D models (`passive-3d.js`) until 3d_coverage_pct == 100%.",
            )
        )
    if fragmented_categories or split_common_values:
        parts_msg = []
        if fragmented_categories:
            parts_msg.append(
                "fragmented="
                + "; ".join(f"{k}:{list(v.keys())}" for k, v in fragmented_categories.items())
            )
        if split_common_values:
            parts_msg.append(
                "split_values="
                + ", ".join(f"{it['category']}:{it['value']}({list(it['packages'].keys())})" for it in split_common_values[:4])
            )
        p26_findings.append(
            (
                "warning",
                f"P26:bom_fragmentation({len(fragmented_categories) + len(split_common_values)})",
                cx_b,
                cy_b,
                f"P26 Passive Package Fragmentation: {'; '.join(parts_msg)}.",
                "Standardize common R/C values (e.g. 100nF, 10k) onto a single primary SMD size unless power/voltage derating requires a larger body.",
            )
        )
    if anon_power_or_switch_nets:
        sample_an = ", ".join(r["net"] for r in anon_power_or_switch_nets[:6])
        p26_findings.append(
            (
                "warning",
                f"P26:anonymous_power_net({len(anon_power_or_switch_nets)})",
                cx_b,
                cy_b,
                (
                    f"P26 Anonymous Power/Switch Nets: {len(anon_power_or_switch_nets)} unnamed net(s) "
                    f"({sample_an}) carry inductor/switch or wide (>=15 mil) power copper."
                ),
                "Assign explicit electrical net names (e.g. BUCK_SW, VBUS_PROT, VDD_3V3) in schematic before PCB signoff.",
            )
        )

    p26_errors = sum(1 for sev, *_ in p26_findings if sev == "error")
    p26_warnings = sum(1 for sev, *_ in p26_findings if sev == "warning")
    return {
        "summary": {
            "strict_3d": bool(strict_3d),
            "total_fitted": total_fitted,
            "exempt_count": exempt_count,
            "with_3d_count": with_3d_count,
            "missing_3d_count": missing_3d_count,
            "3d_coverage_pct": coverage_pct,
            "missing_3d_items": missing_3d_items[:100],
            "passive_packages": pkg_by_cat,
            "fragmented_categories": fragmented_categories,
            "split_common_values": split_common_values[:30],
            "anonymous_nets_total": len(anon_nets),
            "anonymous_power_or_switch_nets": anon_power_or_switch_nets[:50],
            "error_count": p26_errors,
            "warning_count": p26_warnings,
        },
        "findings": p26_findings,
    }


def format_pcb_audit_text(report: dict[str, Any]) -> str:
    """Format a concise human-readable PCB audit text report with prominent P20 & P21 craftsmanship metrics."""
    sm = report.get("summary") or {}
    p20 = sm.get("routing_craftsmanship_p20") or {}
    p21 = sm.get("placement_dfm_p21") or {}
    p21_cy = p21.get("courtyard_body_clearance") or {}
    p21_mh = p21.get("mounting_hole_keepout") or {}
    p21_sk = p21.get("silk_collision") or {}
    p21_pv = p21.get("passive_via_channel_pitch") or {}
    p21_bc = p21.get("body_collisions") or {}
    p21_bp = p21.get("body_over_pad") or {}
    p21_sc = p21.get("silk_courtyard_overlap") or {}
    p22 = sm.get("board_edge_overhang_p22") or {}
    p23 = sm.get("via_body_pad_dfm_p23") or {}
    p26 = sm.get("part_standardization_p26") or {}
    hlth = sm.get("layout_health_profile") or {}
    cov = hlth.get("body_area_coverage_pct") or {}
    status = "PASS" if report.get("passed") else "FAIL"
    lines = [
        f"=== AgentEDA-Flow PCB Audit: {report.get('pcb_title', 'PCB')} [{status}] ===",
        (
            f"Board: {sm.get('board_size_mm', [0, 0])[0]}x{sm.get('board_size_mm', [0, 0])[1]} mm | "
            f"Layers: {sm.get('copper_layers')} | Components: {sm.get('components')} | "
            f"Tracks: {sm.get('tracks')} | Vias: {sm.get('vias')} | Pours: {sm.get('pours')}"
        ),
        (
            f"Gates: errors={sm.get('error_count', 0)}, warnings={sm.get('warning_count', 0)}, "
            f"unrouted_nets={sm.get('unrouted_nets', 0)}/{sm.get('multi_pad_nets', 0)}"
        ),
        "--- P20 Routing Craftsmanship & Native 11.8 mil Slot Audit ---",
        (
            f"  off_45_segments          : {p20.get('off_45_segments_count', 0)}\n"
            f"  staircase_clusters       : {p20.get('staircase_clusters_count', 0)}\n"
            f"  excessive_detour_nets    : {p20.get('excessive_detour_nets_count', 0)}\n"
            f"  slot_clearance_violations: {p20.get('slot_clearance_violations_count', 0)} "
            f"(limit={p20.get('slot_clearance_limit_mil', 11.8)} mil)"
        ),
        "--- P21 IPC-7351 Placement DFM & Craftsmanship Audit ---",
        (
            f"  body_collision           : {p21_bc.get('count', 0)} | body_over_pad={p21_bp.get('count', 0)}\n"
            f"  silk_courtyard_overlap   : errors={p21_sc.get('error_count', 0)} (>{p21_sc.get('error_overlap_mil', 10.0)} mil), "
            f"warnings={p21_sc.get('warning_count', 0)} (>{p21_sc.get('warn_overlap_mil', 2.0)} mil)\n"
            f"  courtyard_body_clearance : errors={p21_cy.get('error_count', 0)}, "
            f"warnings={p21_cy.get('warning_count', 0)} (tiered by package)\n"
            f"  mounting_hole_keepout    : violations={p21_mh.get('violation_count', 0)} "
            f"(holes={p21_mh.get('mounting_holes_detected', 0)}, keepout={p21_mh.get('keepout_margin_mil', 50.0)} mil)\n"
            f"  silk_collision           : silk_over_silk={p21_sk.get('silk_text_overlap_count', 0)}, "
            f"silk_over_body={p21_sk.get('silk_text_over_other_body_count', 0)}, "
            f"str_pad={p21_sk.get('string_over_pad_count', 0)}, str_body={p21_sk.get('string_over_body_count', 0)}, "
            f"str_silk={p21_sk.get('string_over_silk_count', 0)}, str_via={p21_sk.get('string_over_via_count', 0)}\n"
            f"  passive_via_channel_pitch: cluster_pairs={p21_pv.get('cluster_pair_count', 0)} "
            f"(padlocked={p21_pv.get('padlocked_passives_count', 0)}, raw<24mil={p21_pv.get('raw_tight_pair_count', 0)})"
        ),
        "--- P26 Part Standardization & 3D Model Coverage (Wave 7.7) ---",
        (
            f"  3D coverage              : {p26.get('with_3d_count', 0)}/{p26.get('total_fitted', 0)} "
            f"({p26.get('3d_coverage_pct', 100.0)}%), missing={p26.get('missing_3d_count', 0)}, "
            f"strict_3d={p26.get('strict_3d', False)}\n"
            f"  BOM / anonymous nets     : frag_cats={list((p26.get('fragmented_categories') or {}).keys())}, "
            f"split_vals={len(p26.get('split_common_values') or ())}, "
            f"anon_pwr_sw={len(p26.get('anonymous_power_or_switch_nets') or ())}"
        ),
        "--- P22 Edge Overhang / P23 Via-Body / Diagnostic Health (Non-Blocking) ---",
        (
            f"  P22 edge/overhang        : status={p22.get('status', 'UNMEASURED')}, errors={p22.get('error_count', 0)}, "
            f"warnings={p22.get('warning_count', 0)}, exempt_conn={len(p22.get('exempt_connectors') or ())}\n"
            f"  P23 via foreign pad/body : pad_errors={p23.get('foreign_pad_errors', 0)}, "
            f"body_warnings={p23.get('foreign_body_warnings', 0)}\n"
            f"  health (diag only)       : body_cov_total={cov.get('total_pct', 0)}% "
            f"(T={cov.get('top_pct', 0)}%/B={cov.get('bottom_pct', 0)}%), "
            f"max_empty={hlth.get('largest_contiguous_empty_pct', 0)}%, "
            f"iso_long={hlth.get('long_isolated_track_pct', 'N/A')}"
        ),
    ]
    findings = report.get("findings") or []
    if findings:
        lines.append(f"--- Findings ({len(findings)}) ---")
        for idx, f in enumerate(findings[:20], start=1):
            lines.append(f"  [{idx}] [{str(f['severity']).upper()}] {f['gate']} | {f['item']}: {f['msg']}")
        if len(findings) > 20:
            lines.append(f"  ... ({len(findings) - 20} more findings omitted; use --json for full list)")
    return "\n".join(lines)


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
    p20_s = sm.get("routing_craftsmanship_p20") or {}
    p21_s = sm.get("placement_dfm_p21") or {}
    svg.append(
        f'<text x="24" y="50" fill="#94A3B8" font-family="Consolas, monospace" font-size="12">'
        f'Components: {sm["components"]} | Nets: {sm["nets"]} | Tracks: {sm["tracks"]} | Vias: {sm["vias"]} | '
        f'P20[off45={p20_s.get("off_45_segments_count", 0)}, stair={p20_s.get("staircase_clusters_count", 0)}, '
        f'detour={p20_s.get("excessive_detour_nets_count", 0)}, slot11.8={p20_s.get("slot_clearance_violations_count", 0)}] | '
        f'P21[err={p21_s.get("error_count", 0)}, warn={p21_s.get("warning_count", 0)}]</text>'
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

    # 3-Layer Component Envelopes: L48 Body (translucent) + L3/L4 Silk Courtyard White Frames + Pads
    from .pcb_metrics import component_body_bbox, component_silk_bbox, estimate_silk_text_bbox

    for des, comp in pcb.components.items():
        bd = component_body_bbox(comp)
        sk = component_silk_bbox(comp)
        b_fill = "#F59E0B" if comp.layer_id == 1 else "#38BDF8"
        # Semi-transparent L48 body envelope
        svg.append(
            f'<rect x="{tx(bd[0]):.1f}" y="{ty(bd[3]):.1f}" width="{max(2.0, (bd[2] - bd[0]) * scale):.1f}" '
            f'height="{max(2.0, (bd[3] - bd[1]) * scale):.1f}" fill="{b_fill}" fill-opacity="0.18" '
            f'stroke="{b_fill}" stroke-width="0.9" stroke-opacity="0.6"/>'
        )
        # L3/L4 silk courtyard box (white dashed)
        svg.append(
            f'<rect x="{tx(sk[0]):.1f}" y="{ty(sk[3]):.1f}" width="{max(2.0, (sk[2] - sk[0]) * scale):.1f}" '
            f'height="{max(2.0, (sk[3] - sk[1]) * scale):.1f}" fill="none" stroke="#E2E8F0" '
            f'stroke-width="0.8" stroke-opacity="0.72" stroke-dasharray="2,1.5"/>'
        )
        for pad in comp.pads:
            pw = max(1.5, pad.width * scale)
            ph = max(1.5, pad.height * scale)
            pcol = "#D97706" if pad.layer_id == 12 else ("#DC2626" if pad.layer_id == 1 else "#2563EB")
            svg.append(
                f'<rect x="{tx(pad.x) - pw / 2:.1f}" y="{ty(pad.y) - ph / 2:.1f}" width="{pw:.1f}" height="{ph:.1f}" fill="{pcol}" fill-opacity="0.82"/>'
            )
        if max(sk[2] - sk[0], sk[3] - sk[1]) * scale >= 16.0:
            svg.append(
                f'<text x="{tx(comp.x):.1f}" y="{ty(comp.y) + 3:.1f}" text-anchor="middle" fill="#CBD5E1" font-family="Consolas, monospace" font-size="8.5">{html.escape(des)}</text>'
            )

    # Real Designator silkscreen text bounding boxes
    for st in pcb.silk_texts:
        txt_s = st.text.strip()
        if txt_s not in pcb.components or st.layer_id not in {3, 4}:
            continue
        tb = estimate_silk_text_bbox(st.x, st.y, txt_s, float(st.font_size or 40.0), float(st.angle), str(getattr(st, "origin", "CENTER_MIDDLE") or "CENTER_MIDDLE"), mirror=bool(st.mirror))
        tcol = "#FDE047" if st.layer_id == 3 else "#67E8F9"
        svg.append(
            f'<rect x="{tx(tb[0]):.1f}" y="{ty(tb[3]):.1f}" width="{max(1.5, (tb[2] - tb[0]) * scale):.1f}" '
            f'height="{max(1.5, (tb[3] - tb[1]) * scale):.1f}" fill="none" stroke="{tcol}" stroke-width="0.6" stroke-opacity="0.7"/>'
        )

    # Red highlight overlays on collisions, overhangs & via-in-body findings
    p21_s = sm.get("placement_dfm_p21") or {}
    p22_s = sm.get("board_edge_overhang_p22") or {}
    p23_s = sm.get("via_body_pad_dfm_p23") or {}
    for hit_item in (
        *(p21_s.get("body_collisions") or {}).get("items", ()),
        *(p21_s.get("body_over_pad") or {}).get("items", ()),
        *(p21_s.get("silk_courtyard_overlap") or {}).get("errors", ()),
    ):
        for hr in hit_item.get("refs", ()):
            hc = pcb.components.get(hr)
            if hc is None:
                continue
            hs = component_silk_bbox(hc)
            svg.append(
                f'<rect x="{tx(hs[0]) - 2:.1f}" y="{ty(hs[3]) - 2:.1f}" width="{max(4.0, (hs[2] - hs[0]) * scale + 4):.1f}" '
                f'height="{max(4.0, (hs[3] - hs[1]) * scale + 4):.1f}" fill="#EF4444" fill-opacity="0.22" stroke="#FF2E2E" stroke-width="2"/>'
            )
    for ov in p22_s.get("violations", ()):
        bb_ov = ov.get("body_bbox_mil")
        if bb_ov and len(bb_ov) == 4:
            svg.append(
                f'<rect x="{tx(bb_ov[0]) - 2:.1f}" y="{ty(bb_ov[3]) - 2:.1f}" width="{max(4.0, (bb_ov[2] - bb_ov[0]) * scale + 4):.1f}" '
                f'height="{max(4.0, (bb_ov[3] - bb_ov[1]) * scale + 4):.1f}" fill="#EF4444" fill-opacity="0.18" stroke="#FF2E2E" stroke-width="2.4" stroke-dasharray="5,3"/>'
            )
    for vb in p23_s.get("body_warnings", ()):
        vx_m, vy_m = float(vb["x"]), float(vb["y"])
        svg.append(
            f'<circle cx="{tx(vx_m):.1f}" cy="{ty(vy_m):.1f}" r="10" fill="none" stroke="#FF2E2E" stroke-width="2"/>'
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


def audit_pcb_file(
    project_path: Path,
    pcb_title: str | None = None,
    svg_out: Path | None = None,
    *,
    bga_vippo: bool | None = None,
    board_plan: Any | None = None,
    board_plan_path: Path | None = None,
    stackup_roles: dict[int | str, str] | None = None,
    diff_pairs: list[Any] | None = None,
    timing_groups: list[dict[str, Any]] | None = None,
    auto_detect_diff_pairs: bool = False,
    strict_3d: bool = False,
) -> dict[str, Any]:
    """High-level entry point: load `.eprj3` / `.epro2` / `.epcb2`, run PCB audit, and optionally emit annotated SVG."""
    docs = load_project_docs(project_path)
    pcb = parse_pcb_from_docs(docs, pcb_title=pcb_title)
    plan_obj = board_plan
    if plan_obj is None and board_plan_path is not None and Path(board_plan_path).exists():
        from .board_plan import load_board_plan

        plan_obj = load_board_plan(Path(board_plan_path))
    eff_bga_vippo = bga_vippo if bga_vippo is not None else getattr(plan_obj, "bga_vippo", None)
    report = audit_pcb_geometry(
        pcb,
        bga_vippo=eff_bga_vippo,
        board_plan=plan_obj,
        stackup_roles=stackup_roles,
        diff_pairs=diff_pairs,
        timing_groups=timing_groups,
        auto_detect_diff_pairs=auto_detect_diff_pairs,
        strict_3d=strict_3d,
    )
    if svg_out is not None:
        svg_out.parent.mkdir(parents=True, exist_ok=True)
        svg_out.write_text(render_pcb_audit_svg(pcb, report), encoding="utf-8")
        report["annotated_svg"] = str(svg_out.resolve())
    return report
