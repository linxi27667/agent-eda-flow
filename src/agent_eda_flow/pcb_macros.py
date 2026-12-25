"""Carbon-Grade Hierarchical PCB Floorplanner, Multi-Channel Macro Engine & Layout Scorecard (`v3.1`).

Elevates automatic PCB placement from random Simulated Annealing scatter to Principal-Engineer
modular industrial layout — 100% immune to EasyEDA Pro client auto-named local nets (`$1N1`, `$5N27`):
  1. Pure-topology relay coil vs contact classifier (`classify_relay_pads`) guaranteeing `1.60 mm`
     milled HV isolation slots and East-facing HV contacts even when coil nets are `$2N14`;
  2. Graph-propagated functional architecture discovery (`discover_pcb_architecture`) across Power,
     CAN, RS485, Ethernet, NFC/RF, Opto-DI channels, High-Side PMOS DO channels, 220VAC Relay channels,
     Analog/ADC, and MCU + Memory + Debug Core;
  3. Deterministic Carbon 4-Edge Perimeter Docking + Structured Multi-Channel Arrays (ruler-straight
     Opto-DI strips, 2xN PMOS DO matrix + vertical fuse/TVS strip stack, 1:1 Y-aligned Relay+Terminal
     HV island + ULN2003 driver column, left-to-right Power corridor, horizontal CAN/RS485 bridges,
     tight RJ45+LAN8720A+XO Ethernet cluster, tight SMA+Balun+PN532 NFC cluster, MCU halo);
  4. Objective 0-100 PCB Layout Quality Scorecard (`score_pcb_layout`) + automatic `datasheet-v1`
     `BoardPlan` synthesizer (`synthesize_carbon_board_plan`) for lightweight AI models.
"""

from __future__ import annotations

import math
import re
from collections import deque
from typing import Any

from .eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    distance_point_to_polygon_edges,
    point_in_polygon,
    polygon_signed_area,
)
from .pcb_audit import is_hv_net_name

_GLOBAL_POWER_RE = re.compile(
    r"^(GND|AGND|PGND|DGND|VSS|VCC.*|VDD.*|VPP.*|VBAT.*|VBUS.*|VIN.*|\+?3V3|\+?5V|\+?12V|\+?24V|\+?1V8|\+?1V2|\+?2V5|\+?3V8|\+?3\.3V|\+?3V3_.*|\+?5V_.*|\+?1V8_.*|\+?1V2_.*)$",
    re.IGNORECASE,
)
_MODERN_ASYM_CONN_RE = re.compile(
    r"(TYPE[-_]?C|USB[-_]?C|USB_C|MICRO[-_]?USB|TF[-_]?0|KH[-_]?TF|MICROSD|FPC|FFC|AFA07|PH2\.?0|XH2\.?54|JST|U\.?FL|IPEX|FRF05002)",
    re.IGNORECASE,
)
_ISO_RAIL_RE = re.compile(r"(ISO|CAN\d*_ISO|485_ISO|ETH)", re.IGNORECASE)
_DEBUG_NET_RE = re.compile(r"(SWDIO|SWCLK|SWO|JTAG|NRST|BOOT0|UART1|DBG_|DEBUG)", re.IGNORECASE)


def _snap5(v: float) -> float:
    return round(v / 5.0) * 5.0


def _rot_pt(dx: float, dy: float, base_ang: float, new_ang: float) -> tuple[float, float]:
    diff = (new_ang - base_ang) % 360.0
    if abs(diff) < 1e-3:
        return (dx, dy)
    rad = math.radians(diff)
    ca, sa = math.cos(rad), math.sin(rad)
    return (dx * ca - dy * sa, dx * sa + dy * ca)


def _exact_bbox(comp: PcbComponent, x: float, y: float, angle: float) -> tuple[float, float, float, float]:
    b0 = comp.bbox
    corners = (
        (b0[0] - comp.x, b0[1] - comp.y),
        (b0[2] - comp.x, b0[1] - comp.y),
        (b0[2] - comp.x, b0[3] - comp.y),
        (b0[0] - comp.x, b0[3] - comp.y),
    )
    xs: list[float] = []
    ys: list[float] = []
    for lx, ly in corners:
        rx, ry = _rot_pt(lx, ly, comp.angle, angle)
        xs.append(x + rx)
        ys.append(y + ry)
    rot90 = int(round(abs(angle - comp.angle))) % 180 == 90
    for p in comp.pads:
        rx, ry = _rot_pt(p.x - comp.x, p.y - comp.y, comp.angle, angle)
        pw, ph = (p.height, p.width) if rot90 else (p.width, p.height)
        xs.extend((x + rx - pw / 2.0, x + rx + pw / 2.0))
        ys.extend((y + ry - ph / 2.0, y + ry + ph / 2.0))
    return (min(xs), min(ys), max(xs), max(ys))


def _clamp_exact(
    comp: PcbComponent,
    x: float,
    y: float,
    angle: float,
    bx1: float,
    by1: float,
    bx2: float,
    by2: float,
    edge_guard: float = 28.0,
) -> tuple[float, float]:
    b = _exact_bbox(comp, x, y, angle)
    dx = 0.0
    dy = 0.0
    if b[0] < bx1 + edge_guard:
        dx = (bx1 + edge_guard) - b[0]
    elif b[2] > bx2 - edge_guard:
        dx = (bx2 - edge_guard) - b[2]
    if b[1] < by1 + edge_guard:
        dy = (by1 + edge_guard) - b[1]
    elif b[3] > by2 - edge_guard:
        dy = (by2 - edge_guard) - b[3]
    return (_snap5(x + dx), _snap5(y + dy))


def _world_pads(comp: PcbComponent, x: float, y: float, angle: float) -> list[tuple[float, float, float, float, str, str]]:
    rot90 = int(round(abs(angle - comp.angle))) % 180 == 90
    out: list[tuple[float, float, float, float, str, str]] = []
    for p in comp.pads:
        rx, ry = _rot_pt(p.x - comp.x, p.y - comp.y, comp.angle, angle)
        pw, ph = (p.height, p.width) if rot90 else (p.width, p.height)
        out.append((x + rx, y + ry, pw, ph, p.net or "", p.num))
    return out


def _ref_sort_key(ref: str) -> tuple[str, int, str]:
    m = re.match(r"^([A-Za-z_]+)(\d+)(.*)$", ref)
    if m:
        return (m.group(1).upper(), int(m.group(2)), m.group(3))
    return (ref.upper(), 0, "")


_LOCAL_REG_SIG_RE = re.compile(
    r"(?:^|_)(?:SW|LX|FB|EN|COMP|BST|BOOT|PG|SS|VSENSE|SENSE|SHDN|CE|VFB)(?:_|\d|$)",
    re.IGNORECASE,
)


def _is_global_rail(net: str) -> bool:
    if not net:
        return True
    if _ISO_RAIL_RE.search(net):
        return False
    # Regulator switching/feedback/enable nodes (e.g. `VDD_3V3_SW`, `VDD_HP_FB`, `VDD_3V3_EN`) are local subcircuit nets!
    if _LOCAL_REG_SIG_RE.search(net):
        return False
    return bool(_GLOBAL_POWER_RE.match(net))


_EDGE_OVERHANG_META_RE = re.compile(
    r"(TYPE[-_ ]?C|USB[-_ ]?C|USB_C|MICRO[-_ ]?USB|HDMI|RJ45|HR9111|SMA[-_ ]?[KJM]?|SMA[-_ ]?RF|"
    r"U\.?FL|IPEX|TF[-_ ]?0|KH[-_ ]?TF|MICROSD|SD[-_ ]?CARD|AUDIO|PJ[-_ ]?3|3\.5MM|PHONE[-_ ]?JACK|"
    r"DC[-_ ]?00|DC[-_ ]?JACK|BARREL|SIDE[-_ ]?TACT|RIGHT[-_ ]?ANGLE|TS[-_ ]?1|KFC|SKRT|TACT|"
    r"FPC|FFC|AFA07|PH2\.?0|XH2\.?54|JST|XT30|XT60|KF301|WJ2EDG|WJ15EDG|2EDG|SFP|QSFP|"
    r"DISPLAYPORT|VGA|DB9|RS232|BNC|NANO[-_ ]?SIM|SIM[-_ ]?CARD|SIM[-_ ]?SLOT|CONN[-_ ]?TH|HDR[-_ ]?RA)",
    re.IGNORECASE,
)
_NON_OVERHANG_REF_RE = re.compile(
    r"^(U|R|C|L|D|Q|F|X|Y|LED|TVS|RV|RLY|TP|MARK|FID|FB|ZD|MH|M3|HOLE)\d+",
    re.IGNORECASE,
)


def is_edge_overhang_allowed_component(des: str, comp: PcbComponent) -> bool:
    """Return True for right-angle / edge-launch connectors & side switches allowed to overhang <= 180 mil off board edge."""
    ud = (des or "").strip().upper()
    if ud.startswith(("CN", "J", "USB", "HDMI", "RJ", "SMA", "TF", "CON", "TB", "ANT", "RF", "FPC", "JACK", "AUD", "SIM", "SW")):
        # Exclude internal jumpers (`JP*`) only if clearly non-edge? Keep `J*` and `CN*` allowed, exclude `R*`/`C*`/`U*`/`D*`!
        return True
    if _NON_OVERHANG_REF_RE.match(ud):
        return False
    meta = f"{comp.mpn} {comp.value} {comp.footprint_name}".upper()
    return bool(_EDGE_OVERHANG_META_RE.search(meta))


def _seg_to_rect_dist(
    ax: float, ay: float, bx: float, by: float, rx1: float, ry1: float, rx2: float, ry2: float
) -> float:
    """Exact minimum Euclidean distance between segment `(ax,ay)-(bx,by)` and axis-aligned rect `[rx1,ry1,rx2,ry2]`."""
    def _pt_rect(px: float, py: float) -> float:
        dx = max(0.0, rx1 - px, px - rx2)
        dy = max(0.0, ry1 - py, py - ry2)
        return math.hypot(dx, dy)

    # Check if segment intersects rect via Liang-Barsky clipping
    dx, dy = bx - ax, by - ay
    t0, t1 = 0.0, 1.0
    intersects = True
    for p, q in ((-dx, ax - rx1), (dx, rx2 - ax), (-dy, ay - ry1), (dy, ry2 - ay)):
        if abs(p) < 1e-12:
            if q < 0.0:
                intersects = False
                break
        else:
            r = q / p
            if p < 0.0:
                if r > t1:
                    intersects = False
                    break
                t0 = max(t0, r)
            else:
                if r < t0:
                    intersects = False
                    break
                t1 = min(t1, r)
    if intersects and t0 <= t1:
        return 0.0
    best = min(_pt_rect(ax, ay), _pt_rect(bx, by))
    l2 = dx * dx + dy * dy
    for cx, cy in ((rx1, ry1), (rx2, ry1), (rx2, ry2), (rx1, ry2)):
        if l2 > 1e-12:
            t = max(0.0, min(1.0, ((cx - ax) * dx + (cy - ay) * dy) / l2))
            d = math.hypot(cx - (ax + t * dx), cy - (ay + t * dy))
        else:
            d = math.hypot(cx - ax, cy - ay)
        if d < best:
            best = d
    return best


def check_component_board_containment(
    des: str,
    comp: PcbComponent,
    b: tuple[float, float, float, float],
    outline_poly: list[tuple[float, float]],
    board_bbox: tuple[float, float, float, float],
    *,
    edge_overhang_allow: bool = True,
    max_overhang_mil: float = 180.0,
) -> tuple[bool, bool, float]:
    """Check whether component `des` with world bbox `b` lies legally inside `outline_poly` (or validly overhangs edge).

    Returns `(is_onboard, is_edge_overhanging, max_outside_mil)`.
    """
    bx1, by1, bx2, by2 = board_bbox
    poly = outline_poly if len(outline_poly) >= 3 else [(bx1, by1), (bx2, by1), (bx2, by2), (bx1, by2)]
    mx, my = 0.5 * (b[0] + b[2]), 0.5 * (b[1] + b[3])
    sample_pts = (
        (b[0], b[1]),
        (b[2], b[1]),
        (b[2], b[3]),
        (b[0], b[3]),
        (mx, b[1]),
        (mx, b[3]),
        (b[0], my),
        (b[2], my),
        (mx, my),
    )
    max_out = 0.0
    corners_in = 0
    for idx_s, (px, py) in enumerate(sample_pts):
        if point_in_polygon(px, py, poly, eps=1.5):
            if idx_s < 4:
                corners_in += 1
            continue
        d_out = distance_point_to_polygon_edges(px, py, poly)
        if d_out > max_out:
            max_out = d_out
    if max_out <= 1.5:
        return (True, False, 0.0)
    if edge_overhang_allow and is_edge_overhang_allowed_component(des, comp):
        if max_out <= max_overhang_mil + 0.5:
            # Verify component is physically docked to the board (not floating completely detached outside!)
            pads_on = sum(1 for p in comp.pads if point_in_polygon(p.x, p.y, poly, eps=25.0))
            anchored_on_board = (
                corners_in >= 1
                or point_in_polygon(mx, my, poly, eps=35.0)
                or (bool(comp.pads) and pads_on * 2 >= len(comp.pads))
            )
            if anchored_on_board:
                return (True, True, round(max_out, 2))
    return (False, False, round(max_out, 2))


def _bbox_dist_to_outline_edges(
    b: tuple[float, float, float, float],
    outline_poly: list[tuple[float, float]],
    board_bbox: tuple[float, float, float, float],
) -> float:
    bx1, by1, bx2, by2 = board_bbox
    poly = outline_poly if len(outline_poly) >= 3 else [(bx1, by1), (bx2, by1), (bx2, by2), (bx1, by2)]
    n = len(poly)
    best = float("inf")
    for i in range(n):
        ax, ay = poly[i]
        bx, by = poly[(i + 1) % n]
        d = _seg_to_rect_dist(ax, ay, bx, by, b[0], b[1], b[2], b[3])
        if d < best:
            best = d
            if best <= 1e-6:
                return 0.0
    return best


def _nearest_outline_edge_cardinal(
    b: tuple[float, float, float, float],
    outline_poly: list[tuple[float, float]],
    board_bbox: tuple[float, float, float, float],
) -> tuple[float, str]:
    bx1, by1, bx2, by2 = board_bbox
    poly = list(outline_poly) if len(outline_poly) >= 3 else [(bx1, by1), (bx2, by1), (bx2, by2), (bx1, by2)]
    if polygon_signed_area(poly) < 0.0:
        poly.reverse()
    n = len(poly)
    best_d = float("inf")
    best_edge = "WEST"
    for i in range(n):
        ax, ay = poly[i]
        bx, by = poly[(i + 1) % n]
        dx, dy = bx - ax, by - ay
        elen = math.hypot(dx, dy)
        if elen < 1e-3:
            continue
        d = _seg_to_rect_dist(ax, ay, bx, by, b[0], b[1], b[2], b[3])
        if d < best_d:
            best_d = d
            # Outward normal for CCW polygon edge (dx, dy) is (dy/L, -dx/L)
            onx, ony = dy / elen, -dx / elen
            if abs(onx) >= abs(ony):
                best_edge = "EAST" if onx >= 0.0 else "WEST"
            else:
                best_edge = "NORTH" if ony >= 0.0 else "SOUTH"
    return (best_d, best_edge)


def _is_connector_comp(des: str, comp: PcbComponent) -> bool:
    ud = des.upper()
    if ud.startswith(("CN", "J", "TB", "USB", "SMA", "CON", "JP", "ANT", "RF")):
        return True
    # Never misclassify diodes (`SS310SMA` in DO-214AC/SMA), passives, ICs, or relays as connectors!
    if re.match(r"^(R|C|L|D|Q|U|F|X|Y|LED|TVS|RV|RLY|TP|MARK|FB|ZD)\d+", ud):
        return False
    mpn_u = (comp.mpn or comp.footprint_name or "").upper()
    return bool(
        re.search(r"(RJ45|HR9111|TYPE[-_]?C|USB[-_]?|SMA[-_]?[KJ]|SMA[-_]?RF|U\.?FL|WJ2EDG|WJ15EDG|HDR-TH|CONN-TH)", mpn_u)
    )


def _build_signal_graph(pcb: ParsedPcb) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Build net->refs and ref->neighbor_refs over non-global-power nets."""
    net_refs: dict[str, set[str]] = {}
    for des, comp in pcb.components.items():
        for p in comp.pads:
            if p.net:
                net_refs.setdefault(p.net, set()).add(des)
    adj: dict[str, set[str]] = {d: set() for d in pcb.components}
    for net, refs in net_refs.items():
        if _is_global_rail(net) or len(refs) > 12:
            continue
        for r in refs:
            adj[r].update(refs - {r})
    return net_refs, adj


# ---------------------------------------------------------------------------
# 1. Pure-Topology Relay Coil vs Contact Classifier (auto-net immune!)
# ---------------------------------------------------------------------------


def classify_relay_pads(
    pcb: ParsedPcb,
    rdes: str,
    net_refs: dict[str, set[str]] | None = None,
) -> dict[str, Any]:
    """Distinguish relay COIL (LV) pads vs CONTACT (HV 220VAC) pads purely from circuit & pad topology.

    Works 100% identically whether nets are named `RELAY0_COIL` / `RLY0_AC_A` OR EasyEDA Pro client
    auto-nets (`$2N14`, `$2N15`, `$2N16`).
    """
    comp = pcb.components.get(rdes)
    if comp is None or not comp.pads:
        return {
            "coil_pads": [],
            "contact_pads": [],
            "coil_nets": set(),
            "hv_nets": set(),
            "terminal": None,
            "drivers": [],
            "leds": [],
        }
    if net_refs is None:
        net_refs, _ = _build_signal_graph(pcb)

    coil_pads: list[PcbPad] = []
    contact_pads: list[PcbPad] = []
    unknown_pads: list[PcbPad] = []
    drivers: set[str] = set()
    leds: set[str] = set()
    terminals: set[str] = set()

    for p in comp.pads:
        net = p.net or ""
        peers = (net_refs.get(net, set()) - {rdes}) if net else set()
        # Explicit global power rail -> COIL (no driver scan needed on VCC5V/GND)
        if net and _GLOBAL_POWER_RE.match(net):
            coil_pads.append(p)
            continue
        # Connected to ULN2003 / NPN coil driver / status LED / freewheel diode to VCC -> COIL
        is_coil_peer = bool(net and "COIL" in net.upper())
        is_hv_conn_peer = False
        for peer in peers:
            pc = pcb.components[peer]
            pmpn = (pc.mpn or pc.value or "").upper()
            pu = peer.upper()
            if re.search(r"(ULN2003|ULN2803|TPL7407)", pmpn) or pu.startswith(("Q", "LED")):
                is_coil_peer = True
                if pu.startswith("LED"):
                    leds.add(peer)
                else:
                    drivers.add(peer)
            elif pu.startswith("D") and len(pc.pads) == 2:
                if any(_GLOBAL_POWER_RE.match(dp.net or "") for dp in pc.pads):
                    is_coil_peer = True
            elif pu.startswith("R") and len(pc.pads) == 2:
                # Series resistor to an LED on coil side
                other_nets = [dp.net for dp in pc.pads if dp.net and dp.net != net]
                for on in other_nets:
                    for op in net_refs.get(on, set()):
                        if op.upper().startswith("LED"):
                            is_coil_peer = True
                            leds.add(op)
                            leds.add(peer)
            elif _is_connector_comp(peer, pc) and len(pc.pads) <= 6:
                is_hv_conn_peer = True
                terminals.add(peer)

        if is_coil_peer and not is_hv_conn_peer:
            coil_pads.append(p)
        elif is_hv_conn_peer or (net and is_hv_net_name(net)):
            contact_pads.append(p)
        else:
            unknown_pads.append(p)

    # Geometric tie-breaker for any unlabeled / floating NO/NC/coil pad: assign to physically closer side!
    if unknown_pads and (coil_pads or contact_pads):
        for p in unknown_pads:
            d_coil = min((math.hypot(p.x - cp.x, p.y - cp.y) for cp in coil_pads), default=1e9)
            d_cont = min((math.hypot(p.x - cp.x, p.y - cp.y) for cp in contact_pads), default=1e9)
            if d_coil < d_cont:
                coil_pads.append(p)
            else:
                contact_pads.append(p)
    elif unknown_pads:
        # Purely by pad-axis split (minor group vs major group)
        contact_pads.extend(unknown_pads)

    coil_nets = {p.net for p in coil_pads if p.net}
    hv_nets = {p.net for p in contact_pads if p.net and not _GLOBAL_POWER_RE.match(p.net)}
    terminal = sorted(terminals, key=_ref_sort_key)[0] if terminals else None
    return {
        "coil_pads": coil_pads,
        "contact_pads": contact_pads,
        "coil_nets": coil_nets,
        "hv_nets": hv_nets,
        "terminal": terminal,
        "drivers": sorted(drivers, key=_ref_sort_key),
        "leds": sorted(leds, key=_ref_sort_key),
    }


def collect_true_hv_nets_and_refs(pcb: ParsedPcb) -> tuple[set[str], set[str], dict[str, str]]:
    """Collect true 220VAC HV nets, HV component refs (relays + HV terminals ONLY), and relay->terminal map."""
    net_refs, _ = _build_signal_graph(pcb)
    hv_nets: set[str] = {n for n in pcb.nets if is_hv_net_name(n)}
    hv_refs: set[str] = set()
    relay_to_conn: dict[str, str] = {}

    for des in sorted(pcb.components, key=_ref_sort_key):
        if des.upper().startswith("RLY"):
            info = classify_relay_pads(pcb, des, net_refs)
            hv_nets.update(info["hv_nets"])
            hv_refs.add(des)
            if info["terminal"]:
                hv_refs.add(info["terminal"])
                relay_to_conn[des] = info["terminal"]

    for des, comp in pcb.components.items():
        if des in hv_refs:
            continue
        # Only terminals, fuses, varistors, or relays touching true HV contact nets belong to hv_refs
        if _is_connector_comp(des, comp) or des.upper().startswith(("RLY", "F", "RV")):
            if any(p.net in hv_nets for p in comp.pads):
                hv_refs.add(des)
    return hv_nets, hv_refs, relay_to_conn


# ---------------------------------------------------------------------------
# 2. Pure-Topology Functional Architecture Discovery
# ---------------------------------------------------------------------------


def discover_pcb_architecture(pcb: ParsedPcb) -> dict[str, Any]:
    """Discover full industrial board hierarchy & channel groups purely from `.epcb2` topology & MPNs."""
    comps = pcb.components
    net_refs, adj = _build_signal_graph(pcb)
    hv_nets, hv_refs, relay_to_conn = collect_true_hv_nets_and_refs(pcb)

    claimed: set[str] = set()
    ic_refs = [d for d, c in comps.items() if len(c.pads) >= 4 and not _is_connector_comp(d, c) and not d.upper().startswith(("RLY", "X", "Y"))]

    def _mpn(d: str) -> str:
        c = comps[d]
        return f"{c.mpn} {c.value} {c.footprint_name}".upper()

    # 2a. Main MCU
    mcu_cands = [
        d for d in ic_refs
        if re.search(r"(STM32|GD32|RP2040|ATMEGA|LPC\d|NRF5|MK\d{2}|ESP32)", _mpn(d))
        and not re.search(r"(PN532|LAN8720|W5500|EG800|EC800)", _mpn(d))
    ]
    if not mcu_cands:
        mcu_cands = [d for d in ic_refs if len(comps[d].pads) >= 44 and not re.search(r"(PN532|LAN8720|EG800|EC800)", _mpn(d))]
    main_mcu: str | None = max(mcu_cands, key=lambda d: (len(comps[d].pads), -ord(d[0]))) if mcu_cands else None
    if main_mcu:
        claimed.add(main_mcu)

    # 2b. Relay HV Output Channels
    relay_channels: list[dict[str, Any]] = []
    all_relay_drivers: set[str] = set()
    for rdes in sorted([d for d in comps if d.upper().startswith("RLY")], key=_ref_sort_key):
        info = classify_relay_pads(pcb, rdes, net_refs)
        ch_members = {rdes}
        if info["terminal"]:
            ch_members.add(info["terminal"])
        for ld in info["leds"]:
            ch_members.add(ld)
        for drv in info["drivers"]:
            all_relay_drivers.add(drv)
        # Collect freewheel diodes connected to coil sink net
        for cn in info["coil_nets"]:
            if _is_global_rail(cn):
                continue
            for peer in net_refs.get(cn, set()):
                if peer.upper().startswith(("D", "R", "LED")) and len(comps[peer].pads) == 2:
                    ch_members.add(peer)
        relay_channels.append(
            {
                "relay": rdes,
                "terminal": info["terminal"],
                "drivers": info["drivers"],
                "leds": sorted(ch_members - {rdes, info["terminal"] or ""} - set(info["drivers"]), key=_ref_sort_key),
                "coil_nets": info["coil_nets"],
                "hv_nets": info["hv_nets"],
                "members": sorted(ch_members, key=_ref_sort_key),
            }
        )
        claimed.update(ch_members)
    claimed.update(all_relay_drivers)

    # 2c. High-Side PMOS DO Channels (`IRFR5305` / `TO-252` PMOS + `SS8050` NPN + gate passives + `F_ptc` + `SS310`/`TVS`)
    do_channels: list[dict[str, Any]] = []
    pmos_refs = sorted(
        [
            d for d, c in comps.items()
            if d not in claimed
            and d.upper().startswith("Q")
            and (
                re.search(r"(IRFR|AOD|FQP|SI2301|AO3401|PMOS|TO-252)", _mpn(d))
                or any(n in {"VDD24V", "VPP24V"} for n in (p.net for p in c.pads if p.net))
            )
        ],
        key=_ref_sort_key,
    )
    for q_pmos in pmos_refs:
        # Walk 2 hops from PMOS over non-power nets to capture NPN, gate resistors/zener, fuse, and output shunts
        q_nbrs = adj.get(q_pmos, set()) - {main_mcu or ""} - claimed
        fuse_ref = next((n for n in sorted(q_nbrs, key=_ref_sort_key) if n.upper().startswith("F") and len(comps[n].pads) == 2), None)
        gate_passives: set[str] = set()
        npn_ref: str | None = None
        out_shunts: set[str] = set()
        do_term: str | None = None

        for nb in sorted(q_nbrs, key=_ref_sort_key):
            if nb == fuse_ref:
                continue
            if nb.upper().startswith(("R", "D", "Z")) and len(comps[nb].pads) == 2:
                gate_passives.add(nb)
                # Follow R_cg -> Q_npn
                for nb2 in adj.get(nb, set()) - {q_pmos, main_mcu or ""} - claimed:
                    if nb2.upper().startswith("Q") and nb2 not in pmos_refs:
                        npn_ref = nb2
        if npn_ref:
            for nb in adj.get(npn_ref, set()) - {q_pmos, main_mcu or ""} - claimed:
                if nb.upper().startswith("R") and len(comps[nb].pads) == 2:
                    gate_passives.add(nb)

        if fuse_ref:
            # Find output net on the far side of fuse_ref (not shared with q_pmos)
            pmos_nets = {p.net for p in comps[q_pmos].pads if p.net}
            out_nets = [p.net for p in comps[fuse_ref].pads if p.net and p.net not in pmos_nets]
            for on in out_nets:
                for peer in net_refs.get(on, set()) - {fuse_ref, q_pmos, main_mcu or ""}:
                    if peer in claimed:
                        continue
                    if peer.upper().startswith(("D", "TVS")) and len(comps[peer].pads) == 2:
                        out_shunts.add(peer)
                    elif _is_connector_comp(peer, comps[peer]):
                        do_term = peer

        if not (fuse_ref or npn_ref or len(gate_passives) >= 2):
            continue
        members = {q_pmos} | gate_passives | out_shunts
        if npn_ref:
            members.add(npn_ref)
        if fuse_ref:
            members.add(fuse_ref)
        do_channels.append(
            {
                "pmos": q_pmos,
                "npn": npn_ref,
                "gate_passives": sorted(gate_passives, key=_ref_sort_key),
                "fuse": fuse_ref,
                "out_shunts": sorted(out_shunts, key=_ref_sort_key),
                "terminal": do_term,
                "members": sorted(members, key=_ref_sort_key),
            }
        )
        claimed.update(members)
        if do_term:
            claimed.add(do_term)

    # 2d. Optocoupler DI Channels (`EL357N` / `PC817` / `LTV*`)
    di_channels: list[dict[str, Any]] = []
    opto_refs = sorted(
        [d for d in comps if d not in claimed and re.search(r"(EL357|PC817|TLP29|LTV-|OPTO)", _mpn(d))],
        key=_ref_sort_key,
    )
    for opto in opto_refs:
        # Classify opto pads: collector side touches MCU/pull-up to VDD3V3; LED side touches R_in/D_prot/field terminal
        top_passives: set[str] = set()
        bot_passives: set[str] = set()
        di_term: str | None = None
        mcu_nets = {p.net for p in comps[main_mcu].pads if p.net} if main_mcu else set()

        for p in comps[opto].pads:
            net = p.net or ""
            if not net or _is_global_rail(net):
                continue
            peers = net_refs.get(net, set()) - {opto}
            is_mcu_side = (net in mcu_nets) or bool(re.search(r"(MCU_INPUT|MCU_DI)", net, re.IGNORECASE))
            if not is_mcu_side:
                # Check if any 2-pin resistor on this net ties to VDD3V3 (pull-up -> MCU side)
                for peer in peers:
                    if peer.upper().startswith("R") and len(comps[peer].pads) == 2:
                        if any((dp.net or "").upper() in {"VDD3V3", "VCC3V3", "VDD_3V3", "VCC_3V3", "3V3", "+3V3"} for dp in comps[peer].pads):
                            is_mcu_side = True
            for peer in peers:
                if peer in claimed or peer == main_mcu:
                    continue
                if _is_connector_comp(peer, comps[peer]):
                    di_term = peer
                    continue
                if len(comps[peer].pads) == 2 and peer.upper().startswith(("R", "C", "D", "LED", "TVS")):
                    if is_mcu_side:
                        top_passives.add(peer)
                    else:
                        bot_passives.add(peer)
                        # 1 more hop on field side for series input resistor -> terminal / diode
                        for p2 in adj.get(peer, set()) - {opto, main_mcu or ""} - claimed:
                            if _is_connector_comp(p2, comps[p2]):
                                di_term = p2
                            elif len(comps[p2].pads) == 2 and p2.upper().startswith(("R", "D", "TVS", "C")):
                                bot_passives.add(p2)

        members = {opto} | top_passives | bot_passives
        di_channels.append(
            {
                "opto": opto,
                "top_passives": sorted(top_passives, key=_ref_sort_key),
                "bot_passives": sorted(bot_passives, key=_ref_sort_key),
                "terminal": di_term,
                "members": sorted(members, key=_ref_sort_key),
            }
        )
        claimed.update(members)
        if di_term:
            claimed.add(di_term)

    # 2d-pre. Claim MCU Core Memories & Debug Headers BEFORE peripheral BFS so shared I2C/SPI buses
    #         (e.g. MB85RC16 sharing MCU_I2C1 with INA226) NEVER get stolen into the Power island!
    flash_ics = sorted([d for d in comps if d not in claimed and re.search(r"(W25Q|GD25Q|MX25L)", _mpn(d))], key=_ref_sort_key)
    fram_ics = sorted([d for d in comps if d not in claimed and re.search(r"(MB85|FM24|AT24|24C\d)", _mpn(d))], key=_ref_sort_key)
    claimed.update(flash_ics)
    claimed.update(fram_ics)
    debug_headers: list[str] = []
    for d in sorted(comps, key=_ref_sort_key):
        if d in claimed:
            continue
        c = comps[d]
        if _is_connector_comp(d, c) or d.upper().startswith("SW"):
            if any(_DEBUG_NET_RE.search(p.net or "") for p in c.pads):
                debug_headers.append(d)
                claimed.add(d)

    # Helper: BFS local signal neighborhood around a seed set (stops at MCU, shared buses & already-claimed parts)
    _shared_bus_re = re.compile(r"(I2C\d?_|SPI\d?_|UART\d?_|USART\d?_|MCU_)", re.IGNORECASE)

    def _collect_local_cluster(
        seeds: set[str],
        max_hops: int = 2,
        stop_at: set[str] | None = None,
        *,
        exclude_conns: bool = False,
        exclude_switches: bool = False,
    ) -> set[str]:
        block_set = set(claimed) | (stop_at or set())
        if main_mcu:
            block_set.add(main_mcu)
        found = set(seeds)
        q: deque[tuple[str, int]] = deque((s, 0) for s in seeds)
        while q:
            cur, depth = q.popleft()
            if depth >= max_hops:
                continue
            for p in comps[cur].pads:
                net = p.net or ""
                if not net or _is_global_rail(net) or len(net_refs.get(net, set())) > 12:
                    continue
                # Never jump across shared MCU I2C/SPI/UART bus lines into unrelated ICs
                if _shared_bus_re.search(net):
                    continue
                for nb in net_refs.get(net, set()):
                    if nb == cur or nb in found or nb in block_set:
                        continue
                    if exclude_conns and _is_connector_comp(nb, comps[nb]):
                        continue
                    if exclude_switches and nb.upper().startswith("SW"):
                        continue
                    if len(comps[nb].pads) >= 16 and not _is_connector_comp(nb, comps[nb]) and nb not in seeds:
                        continue
                    found.add(nb)
                    q.append((nb, depth + 1))
        return found

    # 2e. Ethernet Cluster (`LAN8720` / `W5500` + `HR9111*` RJ45 + `50MHz` XO + ETH LDO)
    eth_seeds = {
        d for d in comps
        if d not in claimed and re.search(r"(LAN8720|W5500|RTL8201|HR9111|RJ45)", _mpn(d))
    }
    # Add 50MHz XO or LDO powering VDD3V3_ETH
    for d, c in comps.items():
        if d in claimed:
            continue
        if re.search(r"(50\.?0*MHZ|SG-8018)", _mpn(d)) or any("ETH" in (p.net or "").upper() for p in c.pads):
            if d != main_mcu and not (len(c.pads) >= 40 and not _is_connector_comp(d, c)):
                eth_seeds.add(d)
    eth_members = _collect_local_cluster(eth_seeds, max_hops=2) if eth_seeds else set()
    claimed.update(eth_members)

    # 2f. NFC Cluster (`PN532` / `FM17550` + `27.12MHz` X + Balun L/C + Antenna SMA/U.FL)
    nfc_seeds = {
        d for d in comps
        if d not in claimed and re.search(r"(PN532|FM17550|RC522|27\.12)", _mpn(d))
    }
    for d, c in comps.items():
        if d in claimed or d == main_mcu:
            continue
        if any("NFC" in (p.net or "").upper() for p in c.pads):
            nfc_seeds.add(d)
    nfc_members = _collect_local_cluster(nfc_seeds, max_hops=3) if nfc_seeds else set()
    claimed.update(nfc_members)

    # 2g. Isolated CAN Cluster (`TCAN10*` / `SN65HVD` / `ISO77*` / `B0505S` / `PESD1CAN` + `CN_CAN`)
    can_seeds = {
        d for d in comps
        if d not in claimed and re.search(r"(TCAN|SN65HVD|TJA10|PESD1CAN|B0505|ISO77|ADM305)", _mpn(d))
    }
    for d, c in comps.items():
        if d in claimed or d == main_mcu:
            continue
        if any(re.search(r"(CANH|CANL|CAN\d*_ISO|ISO_CAN)", p.net or "", re.IGNORECASE) for p in c.pads):
            can_seeds.add(d)
    can_members = _collect_local_cluster(can_seeds, max_hops=2) if can_seeds else set()
    claimed.update(can_members)

    # 2h. RS485 Cluster (`THVD14*` / `MAX485` / `SP3485` / `PSM712` + `CN_485`)
    rs485_seeds = {
        d for d in comps
        if d not in claimed and re.search(r"(THVD|MAX485|SP3485|PSM712|SM712)", _mpn(d))
    }
    for d, c in comps.items():
        if d in claimed or d == main_mcu:
            continue
        if any(re.search(r"(RS485|485_A|485_B)", p.net or "", re.IGNORECASE) for p in c.pads):
            rs485_seeds.add(d)
    rs485_members = _collect_local_cluster(rs485_seeds, max_hops=2) if rs485_seeds else set()
    claimed.update(rs485_members)

    # 2i. Analog / 24V ADC Op-Amp Cluster (`LM358` / `OPA*`)
    analog_seeds = {
        d for d in comps
        if d not in claimed and re.search(r"(LM358|LM324|OPA\d|TLV237|AD860)", _mpn(d))
    }
    analog_members = _collect_local_cluster(analog_seeds, max_hops=2) if analog_seeds else set()
    claimed.update(analog_members)

    # 2j. Power Corridor (`TPS54360`/`SY8089`/`TLV62569` Buck + `INA226` + `TLV1117`/`MIC29302`/`TLV74318`/`ME6211` LDO + `24V` Surge Entry)
    #     NOTE: On modern multi-SoC / multimedia boards (no industrial relays/DO/DI), discover USB, RF Co-Processor,
    #     Audio, MIPI-CSI, MicroSD, Sync-Buck & HMI clusters FIRST so Type-C/USBLC6/CH343P/ES8311/NS4150/C6 stay
    #     tightly cohesive instead of getting scattered!
    is_industrial_board = bool(relay_channels or do_channels or di_channels or eth_members or can_members or rs485_members)

    usb_clusters: list[dict[str, Any]] = []
    rf_coproc: dict[str, Any] | None = None
    audio_cluster: dict[str, Any] | None = None
    mipi_cluster: dict[str, Any] | None = None
    sd_cluster: dict[str, Any] | None = None
    hmi_cluster: dict[str, Any] | None = None
    buck_stages: list[dict[str, Any]] = []
    ldo_stages: list[dict[str, Any]] = []

    if not is_industrial_board:
        # 2m-1. Secondary Wireless Co-Processor & 2.4GHz RF Chain (e.g. ESP32-C6FH4 + U.FL + CLC + 40MHz X2)
        rf_ic_cands = [
            d for d in ic_refs
            if d not in claimed and d != main_mcu
            and re.search(r"(ESP32-(?:C6|C3|S3|H2)|NRF5\d|CC2530|CC2652|SX126|SX127)", _mpn(d))
        ]
        rf_ant_cands = [
            d for d in sorted(comps, key=_ref_sort_key)
            if d not in claimed and _is_connector_comp(d, comps[d])
            and re.search(r"(U\.?FL|IPEX|SMA|FRF05002|RF-SMD)", _mpn(d))
        ]
        if rf_ic_cands or rf_ant_cands:
            rf_ic = rf_ic_cands[0] if rf_ic_cands else None
            rf_ant = rf_ant_cands[0] if rf_ant_cands else None
            rf_seeds = {x for x in (rf_ic, rf_ant) if x}
            rf_mems = _collect_local_cluster(
                rf_seeds,
                max_hops=3,
                exclude_conns=True,
                exclude_switches=True,
            )
            # Capture SDIO pull-ups/damping & C6 boot/EN pull-ups connected to rf_ic
            if rf_ic:
                c6_nets = {p.net for p in comps[rf_ic].pads if p.net and not _is_global_rail(p.net)}
                for n in c6_nets:
                    for peer in net_refs.get(n, set()):
                        if peer not in claimed and peer != main_mcu and len(comps[peer].pads) <= 4:
                            if peer.upper().startswith(("R", "C", "L", "X", "Y")):
                                rf_mems.add(peer)
                                if peer.upper().startswith(("X", "Y")):
                                    # Also pull in the crystal's two C0G load caps
                                    for xp in comps[peer].pads:
                                        if xp.net and not _is_global_rail(xp.net):
                                            for xnb in net_refs.get(xp.net, set()):
                                                if xnb not in claimed and xnb.upper().startswith("C") and len(comps[xnb].pads) == 2:
                                                    rf_mems.add(xnb)
            # Identify linear RF matching components between rf_ic and rf_ant
            rf_match: list[str] = []
            if rf_ant:
                ant_nets = {p.net for p in comps[rf_ant].pads if p.net and not _is_global_rail(p.net)}
                for _m_hop in range(2):
                    nxt_nets: set[str] = set()
                    for n in ant_nets:
                        for peer in sorted(net_refs.get(n, set()), key=_ref_sort_key):
                            if peer in rf_mems and peer not in {rf_ic, rf_ant} and peer not in rf_match and len(comps[peer].pads) == 2:
                                if peer.upper().startswith(("C", "L", "R")):
                                    rf_match.append(peer)
                                    nxt_nets.update(p.net for p in comps[peer].pads if p.net and not _is_global_rail(p.net))
                    ant_nets = nxt_nets
            rf_xtal = next((d for d in sorted(rf_mems, key=_ref_sort_key) if d.upper().startswith(("X", "Y"))), None)
            rf_xtal_series: list[str] = []
            rf_xtal_caps: list[str] = []
            if rf_xtal:
                xn = {p.net for p in comps[rf_xtal].pads if p.net and not _is_global_rail(p.net)}
                rf_xtal_caps = sorted(
                    [d for d in rf_mems if d.upper().startswith("C") and len(comps[d].pads) == 2 and any(p.net in xn for p in comps[d].pads)],
                    key=_ref_sort_key,
                )
                if rf_ic:
                    c6_sig_nets = {p.net for p in comps[rf_ic].pads if p.net and not _is_global_rail(p.net)}
                    for d in sorted(rf_mems, key=_ref_sort_key):
                        if d.upper().startswith(("L", "R")) and not d.upper().startswith("LED") and len(comps[d].pads) == 2:
                            dnets = {p.net for p in comps[d].pads if p.net and not _is_global_rail(p.net)}
                            if (dnets & xn) and (dnets & c6_sig_nets):
                                rf_xtal_series.append(d)
            # Claim up to 2 dedicated local bypass caps on rf_ic's 3.3V supply rail so C6 VDDA3P3 stays <= 5 mm!
            rf_vdda_caps: list[str] = []
            if rf_ic:
                c6_pwr_rails = {
                    (p.net or "").upper() for p in comps[rf_ic].pads
                    if p.net and re.match(r"^(VDD_?3V3|VCC_?3V3|\+?3V3|VDDA|C6_VDD)", p.net, re.IGNORECASE)
                }
                if c6_pwr_rails:
                    # Prefer small high-frequency bypass caps (100nF/1uF); never steal Buck bulk 22uF/47uF output caps!
                    for allow_bulk in (False, True):
                        for d in sorted(comps, key=_ref_sort_key):
                            if d in claimed or d in rf_mems or not d.upper().startswith("C") or len(comps[d].pads) != 2:
                                continue
                            cval_u = (comps[d].value or "").upper()
                            is_bulk = bool(re.search(r"\b(10|22|47|100|220)\s*UF", cval_u))
                            if is_bulk and not allow_bulk:
                                continue
                            pnets_u = {(p.net or "").upper() for p in comps[d].pads if p.net}
                            if (pnets_u & c6_pwr_rails) and (pnets_u & {"GND", "AGND", "PGND", "DGND"}):
                                rf_mems.add(d)
                                rf_vdda_caps.append(d)
                                if len(rf_vdda_caps) >= 2:
                                    break
                        if len(rf_vdda_caps) >= 2:
                            break
            rf_coproc = {
                "ic": rf_ic,
                "ant_conn": rf_ant,
                "rf_match": rf_match,
                "xtal": rf_xtal,
                "xtal_series": rf_xtal_series,
                "xtal_caps": rf_xtal_caps,
                "vdda_caps": rf_vdda_caps,
                "members": sorted(rf_mems, key=_ref_sort_key),
            }
            claimed.update(rf_mems)

        # 2m-2. USB Type-C / MicroUSB Port Clusters (+ inline USBLC6 ESD + CC resistors + VBUS F/D + CH343P/CP2102 + dual NPN!)
        usb_conns = sorted(
            [
                d for d in comps
                if d not in claimed and _is_connector_comp(d, comps[d])
                and re.search(r"(TYPE[-_]?C|USB[-_]?C|USB_C|MICRO[-_]?USB)", _mpn(d))
            ],
            key=_ref_sort_key,
        )
        _usb_stop_net_re = re.compile(
            r"^(U\d*(TX|RX)D?|UART|I2C|SCL|SDA|CAM_|CSI_|DSI_|SD_|SDIO_|SPI_|I2S_|EXP_|P4_EN|P4_BOOT|MCU_EN|MCU_BOOT|RESET|BOOT|NRST)",
            re.IGNORECASE,
        )
        for ucn in usb_conns:
            u_mems: set[str] = {ucn}
            # Direct 1-hop parts on Type-C connector (ESD, CC pull-downs, VBUS fuse/Schottky) — NEVER absorb other connectors/switches!
            ucn_nets = {p.net for p in comps[ucn].pads if p.net and not _is_global_rail(p.net)}
            cc_res: list[str] = []
            for n in ucn_nets:
                if _usb_stop_net_re.search(n):
                    continue
                for peer in sorted(net_refs.get(n, set()), key=_ref_sort_key):
                    if peer in claimed or peer == main_mcu or peer == ucn:
                        continue
                    if _is_connector_comp(peer, comps[peer]) or peer.upper().startswith(("SW", "LED")):
                        continue
                    u_mems.add(peer)
                    if peer.upper().startswith("R") and len(comps[peer].pads) == 2:
                        pnets = {(p.net or "").upper() for p in comps[peer].pads}
                        if any("CC" in pn for pn in pnets) or ("GND" in pnets and any(pn.startswith("$") or "CC" in pn for pn in pnets)):
                            cc_res.append(peer)

            # Find ESD chip (USBLC6/TPD4E/SRV05) connected via DP/DM
            esd_ic = next(
                (d for d in sorted(u_mems, key=_ref_sort_key) if d != ucn and re.search(r"(USBLC6|TPD4E|SRV05|PRTR5V|ESD)", _mpn(d))),
                None,
            )
            if esd_ic:
                # Hop 1 step beyond ESD strictly along USB DP/DM nets to find USB-UART bridge IC (CH343P / CP2102 / CH340)
                for ep in comps[esd_ic].pads:
                    if ep.net and not _is_global_rail(ep.net) and not _usb_stop_net_re.search(ep.net):
                        for peer in net_refs.get(ep.net, set()):
                            if peer not in claimed and peer != main_mcu and re.search(r"(CH343|CH340|CP210|FT232|CH9102)", _mpn(peer)):
                                u_mems.add(peer)
            bridge_ic = next(
                (d for d in sorted(u_mems, key=_ref_sort_key) if re.search(r"(CH343|CH340|CP210|FT232|CH9102)", _mpn(d))),
                None,
            )
            npns: list[str] = []
            if bridge_ic:
                # Pull ONLY local passives (V3/unnamed) + DTR/RTS base resistors -> Q1/Q2 NPNs (stop AT Q1/Q2, NEVER leak into SW/CN!)
                for bp in comps[bridge_ic].pads:
                    if not bp.net or _is_global_rail(bp.net) or _usb_stop_net_re.search(bp.net):
                        continue
                    is_autodl = bool(re.search(r"(DTR|RTS)", bp.net, re.IGNORECASE))
                    for peer in sorted(net_refs.get(bp.net, set()), key=_ref_sort_key):
                        if peer in claimed or peer == main_mcu or peer == bridge_ic:
                            continue
                        if _is_connector_comp(peer, comps[peer]) or peer.upper().startswith(("SW", "LED")):
                            continue
                        if is_autodl and peer.upper().startswith(("Q", "R")):
                            u_mems.add(peer)
                            if peer.upper().startswith("R"):
                                for rp in comps[peer].pads:
                                    if rp.net and not _is_global_rail(rp.net) and not _usb_stop_net_re.search(rp.net):
                                        for qnb in net_refs.get(rp.net, set()):
                                            if qnb not in claimed and qnb.upper().startswith("Q"):
                                                u_mems.add(qnb)
                        elif len(comps[peer].pads) == 2 and peer.upper().startswith(("C", "R")):
                            u_mems.add(peer)
                npns = sorted([d for d in u_mems if d.upper().startswith("Q")], key=_ref_sort_key)
            # Collect VBUS fuse & Schottky diode directly on this connector's raw VBUS net (or 1-hop after fuse)
            vbus_prot = sorted(
                [d for d in u_mems if d.upper().startswith(("F", "D")) and len(comps[d].pads) == 2],
                key=_ref_sort_key,
            )
            for vp in list(vbus_prot):
                for vpad in comps[vp].pads:
                    if vpad.net and not _is_global_rail(vpad.net) and not _usb_stop_net_re.search(vpad.net):
                        for peer in net_refs.get(vpad.net, set()):
                            if peer not in claimed and peer.upper().startswith(("D", "F")) and len(comps[peer].pads) == 2:
                                u_mems.add(peer)
            vbus_prot = sorted(
                [d for d in u_mems if d.upper().startswith(("F", "D")) and len(comps[d].pads) == 2],
                key=_ref_sort_key,
            )
            cc_res = sorted(set(cc_res), key=_ref_sort_key)
            usb_clusters.append(
                {
                    "conn": ucn,
                    "esd": esd_ic,
                    "bridge_ic": bridge_ic,
                    "npns": npns,
                    "cc_res": cc_res,
                    "vbus_prot": vbus_prot,
                    "is_debug": bool(bridge_ic),
                    "members": sorted(u_mems, key=_ref_sort_key),
                }
            )
            claimed.update(u_mems)

        # 2m-3. Audio Subsystem Cluster (`ES8311` / `WM8978` + `NS4150` / `PAM8403` + Mic + Speaker Jack + Gain R)
        aud_seeds = {
            d for d in comps
            if d not in claimed and d != main_mcu
            and (
                re.search(r"(ES8311|ES8388|WM89\d+|SGTL5000|NS4150|PAM8403|MAX98357|HT6872|LOE6050|ZTS6216|INMP441|MIC[-_]?SMD)", _mpn(d))
                or any(re.search(r"(CODEC_OUT|AMP_IN|SPK_[PN]|MIC_IN|DACVREF|ADCVREF)", p.net or "", re.IGNORECASE) for p in comps[d].pads)
            )
        }
        if aud_seeds:
            aud_mems = _collect_local_cluster(aud_seeds, max_hops=2)
            # Exclude any unrelated connectors/switches accidentally touched via shared I2C/I2S
            aud_mems = {
                d for d in aud_mems
                if not d.upper().startswith(("SW", "LED"))
                and (not _is_connector_comp(d, comps[d]) or any(re.search(r"(SPK|AMP|HP|AUD_OUT)", p.net or "", re.IGNORECASE) for p in comps[d].pads) or len(comps[d].pads) <= 4)
            }
            aud_codec = next((d for d in sorted(aud_mems, key=_ref_sort_key) if re.search(r"(ES8311|ES8388|WM89|SGTL5000)", _mpn(d))), None)
            aud_amp = next((d for d in sorted(aud_mems, key=_ref_sort_key) if re.search(r"(NS4150|PAM8403|MAX98357|HT6872)", _mpn(d))), None)
            aud_mic = next(
                (
                    d for d in sorted(aud_mems, key=_ref_sort_key)
                    if d != aud_codec and d != aud_amp
                    and (
                        re.search(r"(LOE6050|ZTS6216|INMP441|MIC)", _mpn(d))
                        or (any("MIC_IN" in (p.net or "").upper() for p in comps[d].pads) and d.upper().startswith(("U", "MK", "MIC")))
                    )
                ),
                None,
            )
            aud_spk = next((d for d in sorted(aud_mems, key=_ref_sort_key) if _is_connector_comp(d, comps[d])), None)
            aud_gain_r = sorted(
                [
                    d for d in aud_mems
                    if d.upper().startswith("R") and len(comps[d].pads) == 2
                    and any(re.search(r"(AMP_IN|CODEC_OUT)", p.net or "", re.IGNORECASE) for p in comps[d].pads)
                ],
                key=_ref_sort_key,
            )
            audio_cluster = {
                "codec": aud_codec,
                "amp": aud_amp,
                "mic": aud_mic,
                "spk_conn": aud_spk,
                "gain_res": aud_gain_r,
                "members": sorted(aud_mems, key=_ref_sort_key),
            }
            claimed.update(aud_mems)

        # 2m-4. MIPI-CSI / MIPI-DSI Camera/Display FPC Cluster (keep CSI_REXT/DSI_REXT anchored to Main SoC, NOT far FPC!)
        rext_resistors = sorted(
            [
                d for d in comps
                if d not in claimed and d.upper().startswith("R") and len(comps[d].pads) == 2
                and any(re.search(r"(CSI_REXT|DSI_REXT)", p.net or "", re.IGNORECASE) for p in comps[d].pads)
            ],
            key=_ref_sort_key,
        )
        claimed.update(rext_resistors)
        fpc_conns = sorted(
            [
                d for d in comps
                if d not in claimed and _is_connector_comp(d, comps[d])
                and (re.search(r"(FPC|FFC|AFA07)", _mpn(d)) or any(re.search(r"(CSI_|DSI_|CAM_)", p.net or "", re.IGNORECASE) for p in comps[d].pads))
            ],
            key=_ref_sort_key,
        )
        if fpc_conns:
            fpc_ref = fpc_conns[0]
            mipi_mems = {fpc_ref}
            mipi_ldos = [
                d for d in sorted(ic_refs, key=_ref_sort_key)
                if d not in claimed
                and (
                    re.search(r"(TLV743(?:18|25)|ME6211C(?:18|25)|RT9080|AP2112.*(?:1\.8|2\.5)|AMS1117-(?:1\.8|2\.5))", _mpn(d))
                    or any(re.search(r"^(VDD_?(?:1V8|2V5)_?(?:CAM|MIPI|CSI|DSI))", p.net or "", re.IGNORECASE) for p in comps[d].pads)
                )
            ]
            mipi_ldo = mipi_ldos[0] if mipi_ldos else None
            if mipi_ldos:
                mipi_mems.update(mipi_ldos)
                # Pull in 1.8V / 2.5V MIPI/CAM caps (max 8)
                c18 = sorted(
                    [
                        d for d in comps
                        if d not in claimed and d not in mipi_mems and d.upper().startswith("C") and len(comps[d].pads) == 2
                        and any(
                            re.search(r"^(VDD_?(?:1V8|2V5)(?:_?(?:CAM|MIPI|CSI|DSI))?|1V8|2V5|VCC(?:1V8|2V5)|VDD_MIPI)$", p.net or "", re.IGNORECASE)
                            for p in comps[d].pads
                        )
                    ],
                    key=_ref_sort_key,
                )
                mipi_mems.update(c18[:8])
            mipi_cluster = {
                "fpc": fpc_ref,
                "rext": rext_resistors[0] if rext_resistors else None,
                "ldo": mipi_ldo,
                "ldos": mipi_ldos,
                "members": sorted(mipi_mems, key=_ref_sort_key),
            }
            claimed.update(mipi_mems)

        # 2m-5. MicroSD (TF) Storage Cluster
        sd_conns = sorted(
            [
                d for d in comps
                if d not in claimed and _is_connector_comp(d, comps[d])
                and (re.search(r"(TF[-_]?0|KH[-_]?TF|MICROSD|SDCARD)", _mpn(d)) or any(re.search(r"^SD_(CLK|CMD|D0|DAT0)", p.net or "", re.IGNORECASE) for p in comps[d].pads))
            ],
            key=_ref_sort_key,
        )
        if sd_conns:
            sd_ref = sd_conns[0]
            sd_nets = {p.net for p in comps[sd_ref].pads if p.net and not _is_global_rail(p.net)}
            sd_mems = {sd_ref}
            sd_pullups: list[str] = []
            for n in sd_nets:
                for peer in sorted(net_refs.get(n, set()), key=_ref_sort_key):
                    if peer not in claimed and peer != main_mcu and peer.upper().startswith("R") and len(comps[peer].pads) == 2:
                        sd_mems.add(peer)
                        sd_pullups.append(peer)
            sd_cluster = {
                "slot": sd_ref,
                "pullups": sorted(set(sd_pullups), key=_ref_sort_key),
                "members": sorted(sd_mems, key=_ref_sort_key),
            }
            claimed.update(sd_mems)

        # 2m-6. Modern Sync-Buck Power Stages (`SY8089`/`TLV62569`/`MP1605`/`RY9121`/`MT3410`/`TPS562200`)
        sync_buck_ics = sorted(
            [
                d for d in ic_refs
                if d not in claimed
                and re.search(r"(SY8089|SY8088|TLV62569|TLV62568|MP1605|MP2155|RY9121|MT3410|TPS562|TPS54)", _mpn(d))
            ],
            key=_ref_sort_key,
        )
        for bic in sync_buck_ics:
            bmems = _collect_local_cluster({bic}, max_hops=2)
            # Find inductor L touching SW/LX pin
            b_ind = next((d for d in sorted(bmems, key=_ref_sort_key) if d.upper().startswith("L") and not d.upper().startswith("LED")), None)
            vout_rail = ""
            if b_ind:
                bic_nets = {p.net for p in comps[bic].pads if p.net}
                for lp in comps[b_ind].pads:
                    if lp.net and lp.net not in bic_nets and not re.match(r"^(GND|AGND|PGND)$", lp.net, re.IGNORECASE):
                        vout_rail = lp.net
                        break
            # Claim local bulk output caps on vout_rail (e.g. VDD_HP caps go to VDD_HP Buck!)
            out_caps: list[str] = []
            if vout_rail and re.search(r"(VDD_HP|1V2|1V1|CORE)", vout_rail, re.IGNORECASE):
                for d in sorted(comps, key=_ref_sort_key):
                    if d not in claimed and d not in bmems and d.upper().startswith("C") and len(comps[d].pads) == 2:
                        if any((p.net or "").upper() == vout_rail.upper() for p in comps[d].pads):
                            bmems.add(d)
                            out_caps.append(d)
            # Also grab 22uF/10uF bulk caps + 1 high-freq 100nF bypass cap on 3V3/5V for main Buck
            elif vout_rail:
                bulk_added = 0
                hf_added = 0
                for d in sorted(comps, key=_ref_sort_key):
                    if d not in claimed and d not in bmems and d.upper().startswith("C") and len(comps[d].pads) == 2:
                        if not any((p.net or "").upper() == vout_rail.upper() for p in comps[d].pads):
                            continue
                        cval = (comps[d].value or "").upper()
                        if ("22UF" in cval or "10UF" in cval) and bulk_added < 3:
                            bmems.add(d)
                            out_caps.append(d)
                            bulk_added += 1
                        elif ("100NF" in cval or "0.1UF" in cval) and hf_added < 1:
                            bmems.add(d)
                            out_caps.append(d)
                            hf_added += 1
                        if bulk_added >= 3 and hf_added >= 1:
                            break
            is_core_rail = bool(vout_rail and re.search(r"(VDD_HP|1V2|1V1|CORE)", vout_rail, re.IGNORECASE))
            # Claim up to 2 dedicated VIN input bypass caps (CIN) right onto this Buck stage so CIN stays <= 4 mm!
            # Prefer bulk 10uF/22uF/4.7uF capacitors first so identical Bucks never starve for their own local Cin.
            vin_pin = "2" if re.search(r"(TPS54360|TPS54331|MP2315|SY8303)", _mpn(bic)) else "4"
            vin_rail = next((p.net for p in comps[bic].pads if str(p.num) == vin_pin and p.net), "")
            in_caps: list[str] = []
            if vin_rail and not re.match(r"^(GND|AGND|PGND|DGND)$", vin_rail, re.IGNORECASE):
                vin_cands: list[tuple[int, tuple[str, int, str], str]] = []
                for d in sorted(comps, key=_ref_sort_key):
                    if d in claimed or d in bmems or not d.upper().startswith("C") or len(comps[d].pads) != 2:
                        continue
                    pnets_u = {(p.net or "").upper() for p in comps[d].pads if p.net}
                    if vin_rail.upper() in pnets_u and (pnets_u & {"GND", "AGND", "PGND", "DGND"}):
                        cval = (comps[d].value or "").upper()
                        rank = 0 if ("10UF" in cval or "22UF" in cval) else (1 if "4.7UF" in cval else 2)
                        vin_cands.append((rank, _ref_sort_key(d), d))
                for _rank, _rk, d in sorted(vin_cands):
                    bmems.add(d)
                    in_caps.append(d)
                    if len(in_caps) >= 2:
                        break
            buck_stages.append(
                {
                    "ic": bic,
                    "inductor": b_ind,
                    "vin_rail": vin_rail,
                    "vin_pin": vin_pin,
                    "vout_rail": vout_rail,
                    "is_core": is_core_rail,
                    "in_caps": in_caps,
                    "out_caps": out_caps,
                    "members": sorted(bmems, key=_ref_sort_key),
                }
            )
            claimed.update(bmems)

        # 2m-7. Remaining standalone LDO stages
        rem_ldos = sorted(
            [
                d for d in ic_refs
                if d not in claimed and re.search(r"(TLV743|ME6211|ME6217|RT9080|AP2112|AMS1117|TLV1117|MIC29)", _mpn(d))
            ],
            key=_ref_sort_key,
        )
        def _rail_voltage_hint(rail: str) -> float:
            m_v = re.search(r"(\d+)(?:V(\d*)|\.(\d+)V)", rail.upper())
            if not m_v:
                return 0.0
            frac = m_v.group(2) if m_v.group(2) is not None else (m_v.group(3) or "")
            return float(f"{m_v.group(1)}.{frac or '0'}")

        for lic in rem_ldos:
            lmems = _collect_local_cluster({lic}, max_hops=1)
            ldo_rails: list[str] = []
            for lp in comps[lic].pads:
                ln = (lp.net or "").strip()
                if not ln or re.match(r"^(GND|AGND|PGND|DGND|NC|N/C)$", ln, re.IGNORECASE):
                    continue
                if ln not in ldo_rails:
                    ldo_rails.append(ln)
            ldo_rails.sort(key=lambda r: (-_rail_voltage_hint(r), r))
            l_vin = ldo_rails[0] if len(ldo_rails) >= 2 else (ldo_rails[0] if ldo_rails else "")
            l_vout = ldo_rails[-1] if len(ldo_rails) >= 2 else ""
            l_out_caps: list[str] = []
            l_in_caps: list[str] = []
            if l_vout:
                for d in sorted(comps, key=_ref_sort_key):
                    if d in claimed or d in lmems or not d.upper().startswith("C") or len(comps[d].pads) != 2:
                        continue
                    pnets_u = {(p.net or "").upper() for p in comps[d].pads if p.net}
                    if l_vout.upper() in pnets_u and (pnets_u & {"GND", "AGND", "PGND", "DGND"}):
                        lmems.add(d)
                        l_out_caps.append(d)
                        if len(l_out_caps) >= 2:
                            break
            if l_vin and l_vin.upper() != l_vout.upper():
                in_cands: list[tuple[int, tuple[str, int, str], str]] = []
                for d in sorted(comps, key=_ref_sort_key):
                    if d in claimed or d in lmems or not d.upper().startswith("C") or len(comps[d].pads) != 2:
                        continue
                    pnets_u = {(p.net or "").upper() for p in comps[d].pads if p.net}
                    if l_vin.upper() in pnets_u and (pnets_u & {"GND", "AGND", "PGND", "DGND"}):
                        cval = (comps[d].value or "").upper()
                        # Prefer 1uF/4.7uF/100nF LDO input caps over 22uF Buck bulk caps
                        rank = 0 if "1UF" in cval else (1 if "4.7UF" in cval else (2 if "100NF" in cval else 3))
                        in_cands.append((rank, _ref_sort_key(d), d))
                for _rank, _rk, d in sorted(in_cands):
                    lmems.add(d)
                    l_in_caps.append(d)
                    if len(l_in_caps) >= 1:
                        break
            ldo_stages.append(
                {
                    "ic": lic,
                    "vin_rail": l_vin,
                    "vout_rail": l_vout,
                    "in_caps": l_in_caps,
                    "out_caps": l_out_caps,
                    "members": sorted(lmems, key=_ref_sort_key),
                }
            )
            claimed.update(lmems)

        # 2m-8. HMI & Expansion Cluster (2x10 / dual 1x10 GPIO Headers + WS2812B + 74AHCT1G125 + Switches + Status LEDs)
        gpio_hdrs = [
            d for d in sorted(comps, key=_ref_sort_key)
            if d not in claimed and _is_connector_comp(d, comps[d]) and len(comps[d].pads) >= 8
        ]
        gpio_hdr = gpio_hdrs[0] if gpio_hdrs else None
        rgb_led = next((d for d in sorted(comps, key=_ref_sort_key) if d not in claimed and re.search(r"WS2812|SK6812", _mpn(d))), None)
        lvl_shift = next((d for d in sorted(comps, key=_ref_sort_key) if d not in claimed and re.search(r"74AHCT|74LVC1T|TXS01", _mpn(d))), None)
        switches = sorted([d for d in comps if d not in claimed and d.upper().startswith("SW")], key=_ref_sort_key)
        status_leds = sorted([d for d in comps if d not in claimed and d.upper().startswith("LED") and d != rgb_led], key=_ref_sort_key)
        hmi_seeds = {x for x in (*gpio_hdrs, rgb_led, lvl_shift, *switches, *status_leds) if x}
        if hmi_seeds:
            hmi_mems = set(hmi_seeds)
            for hs in list(hmi_seeds):
                if hs in gpio_hdrs:
                    continue
                for hp in comps[hs].pads:
                    if hp.net and not _is_global_rail(hp.net):
                        for peer in net_refs.get(hp.net, set()):
                            if peer not in claimed and peer != main_mcu and len(comps[peer].pads) == 2 and peer.upper().startswith(("R", "C")):
                                hmi_mems.add(peer)
            hmi_cluster = {
                "gpio_hdr": gpio_hdr,
                "gpio_hdrs": gpio_hdrs,
                "rgb_led": rgb_led,
                "level_shifter": lvl_shift,
                "switches": switches,
                "status_leds": status_leds,
                "members": sorted(hmi_mems, key=_ref_sort_key),
            }
            claimed.update(hmi_mems)

    power_seeds = {
        d for d in comps
        if d not in claimed
        and (
            re.search(r"(TPS54|LM2596|MP2315|SY830|SY8089|TLV62569|LMR14|TLV1117|AMS1117|MIC29|ME6217|ME6211|TLV743|INA226|INA219|BSMD|10D390|SMCJ|SMBJ|SS54|SS34|B5819|FXL0630|PA2512|SHUNT)", _mpn(d))
            or d.upper().startswith(("F", "RV"))
            or (d.upper().startswith("R") and any("VDD24V_RAW" in (p.net or "").upper() for p in comps[d].pads))
            or (d.upper().startswith("L") and not d.upper().startswith("LED") and max(comps[d].bbox[2] - comps[d].bbox[0], comps[d].bbox[3] - comps[d].bbox[1]) >= 120.0)
        )
    }
    power_members = _collect_local_cluster(power_seeds, max_hops=3) if power_seeds else set()
    # Also sweep bulk/bypass caps solely on 24V/5V/3V8 power rails into power_members (including VDD24V_RAW / VIN_24V!)
    pwr_cap_rail_re = re.compile(r"^(VDD24|VPP24|VIN_24|VCC5V|VDD5V|VBUS_5V|\+?5V|\+?12V|\+?24V|VCC3V8|24V_)", re.IGNORECASE)
    mcu_cap_rail_re = re.compile(r"^(VDD_?3V3|VCC_?3V3|VDDA_?3V3|\+?3V3|VCAP|VDDCR|VO[1-4]|VDD_?HP|\+?1V8|\+?1V2|VDD_?1V8|VDDPST)", re.IGNORECASE)
    for d, c in comps.items():
        if d in claimed or d in power_members or len(c.pads) != 2:
            continue
        if d.upper().startswith("C"):
            p_nets = {p.net.upper() for p in c.pads if p.net}
            non_gnd = [n for n in p_nets if n not in {"GND", "AGND", "PGND", "DGND"}]
            if len(non_gnd) == 1 and pwr_cap_rail_re.match(non_gnd[0]):
                power_members.add(d)
    claimed.update(power_members)

    # Collect unclaimed 3.3V/VDDA/VCAP/VO1-4 decoupling caps so Zone 8 rings them cleanly around the MCU!
    # Large radial/electrolytic bulk caps (>= 220 mil) on 3.3V belong next to the 3.3V LDO in power_members.
    mcu_decaps: list[str] = []
    for d in sorted(comps, key=_ref_sort_key):
        if d in claimed or len(comps[d].pads) != 2 or not d.upper().startswith("C"):
            continue
        p_nets = {p.net.upper() for p in comps[d].pads if p.net}
        non_gnd = [n for n in p_nets if n not in {"GND", "AGND", "PGND", "DGND"}]
        if len(non_gnd) == 1 and mcu_cap_rail_re.match(non_gnd[0]):
            cb = _exact_bbox(comps[d], comps[d].x, comps[d].y, comps[d].angle)
            if max(cb[2] - cb[0], cb[3] - cb[1]) >= 220.0 and power_members:
                power_members.add(d)
                claimed.add(d)
            else:
                mcu_decaps.append(d)

    # Claim 1 dedicated 100nF bypass cap for each QSPI Flash / FRAM IC so Flash VCC decap stays <= 5 mm!
    flash_decaps: dict[str, list[str]] = {}
    for fref in list(flash_ics) + list(fram_ics):
        f_rails = {
            (p.net or "").upper() for p in comps[fref].pads
            if p.net and re.match(r"^(VDD_?3V3|VCC_?3V3|\+?3V3|\+?1V8|VDD_?1V8|VDD_FLASH)", p.net, re.IGNORECASE)
        }
        if not f_rails:
            continue
        for allow_any in (False, True):
            for d in sorted(comps, key=_ref_sort_key):
                if d in claimed or not d.upper().startswith("C") or len(comps[d].pads) != 2:
                    continue
                cval_u = (comps[d].value or "").upper()
                if not allow_any and "100N" not in cval_u and "0.1U" not in cval_u:
                    continue
                pnets_u = {(p.net or "").upper() for p in comps[d].pads if p.net}
                if (pnets_u & f_rails) and (pnets_u & {"GND", "AGND", "PGND", "DGND"}):
                    flash_decaps.setdefault(fref, []).append(d)
                    claimed.add(d)
                    if d in mcu_decaps:
                        mcu_decaps.remove(d)
                    break
            if flash_decaps.get(fref):
                break

    # Remaining unclaimed connectors (classify by graph / rail / pad count)
    di_terms = sorted({ch["terminal"] for ch in di_channels if ch["terminal"]}, key=_ref_sort_key)
    do_terms = sorted({ch["terminal"] for ch in do_channels if ch["terminal"]}, key=_ref_sort_key)
    claimed.update(di_terms)
    claimed.update(do_terms)

    def _find_conns(members: set[str]) -> list[str]:
        return sorted([d for d in members if _is_connector_comp(d, comps[d])], key=_ref_sort_key)

    return {
        "main_mcu": main_mcu,
        "is_industrial": is_industrial_board,
        "hv_nets": hv_nets,
        "hv_refs": hv_refs,
        "relay_to_conn": relay_to_conn,
        "relay_channels": relay_channels,
        "relay_drivers": sorted(all_relay_drivers, key=_ref_sort_key),
        "do_channels": do_channels,
        "do_terminals": do_terms,
        "di_channels": di_channels,
        "di_terminals": di_terms,
        "power_members": sorted(power_members, key=_ref_sort_key),
        "power_conns": _find_conns(power_members),
        "eth_members": sorted(eth_members, key=_ref_sort_key),
        "eth_conns": _find_conns(eth_members),
        "nfc_members": sorted(nfc_members, key=_ref_sort_key),
        "nfc_conns": _find_conns(nfc_members),
        "can_members": sorted(can_members, key=_ref_sort_key),
        "can_conns": _find_conns(can_members),
        "rs485_members": sorted(rs485_members, key=_ref_sort_key),
        "rs485_conns": _find_conns(rs485_members),
        "analog_members": sorted(analog_members, key=_ref_sort_key),
        "analog_conns": _find_conns(analog_members),
        "usb_clusters": usb_clusters,
        "rf_coproc": rf_coproc,
        "audio_cluster": audio_cluster,
        "mipi_cluster": mipi_cluster,
        "sd_cluster": sd_cluster,
        "hmi_cluster": hmi_cluster,
        "buck_stages": buck_stages,
        "ldo_stages": ldo_stages,
        "flash_ics": flash_ics,
        "flash_decaps": flash_decaps,
        "rext_resistors": locals().get("rext_resistors", []),
        "fram_ics": fram_ics,
        "debug_headers": debug_headers,
        "mcu_decaps": mcu_decaps,
        "net_refs": net_refs,
    }


def estimate_compact_board_size_mil(
    pcb: ParsedPcb,
    *,
    compact: bool = False,
    dual_side: bool = False,
    density_mode: str = "standard",
) -> tuple[float, float]:
    """Estimate compact Carbon-grade or tight commercial board dimensions (mil) from real footprint areas."""
    mode = str(density_mode or ("compact" if compact else "standard")).strip().lower()
    if mode not in {"standard", "compact", "commercial"}:
        mode = "compact" if compact else "standard"
    is_commercial = mode == "commercial"
    is_compact = compact or mode == "compact"

    total_area = 0.0
    passive_area = 0.0
    fine_pitch_escape_area = 0.0
    for c in pcb.components.values():
        b = _exact_bbox(c, c.x, c.y, c.angle)
        w = max(30.0 if is_commercial else (40.0 if is_compact else 55.0), b[2] - b[0])
        h = max(30.0 if is_commercial else (40.0 if is_compact else 55.0), b[3] - b[1])
        pad_gap = 10.0 if is_commercial else (12.0 if is_compact else 25.0)
        a = (w + pad_gap) * (h + pad_gap)
        total_area += a
        if len(c.pads) == 2 and not any(p.layer_id == 12 or p.hole_d > 0.1 for p in c.pads):
            passive_area += a
        # Fine-pitch QFN/QFP/BGA (>= 32 pins) requires a dedicated escape moat + routing fanout apron
        if len(c.pads) >= 32:
            smd_p = [p for p in c.pads if p.layer_id in {1, 2} and not (p.width >= 70.0 and p.height >= 70.0)]
            min_pitch = 999.0
            for i_p in range(min(len(smd_p), 48)):
                pa = smd_p[i_p]
                for j_p in range(i_p + 1, min(len(smd_p), 48)):
                    pb = smd_p[j_p]
                    d_p = math.hypot(pa.x - pb.x, pa.y - pb.y)
                    if 1.0 < d_p < min_pitch:
                        min_pitch = d_p
            if min_pitch <= 22.0:  # <= ~0.55 mm fine-pitch QFP/QFN
                if is_commercial:
                    moat_expand = 140.0 if (min_pitch <= 16.0 or len(c.pads) >= 80) else 95.0
                else:
                    moat_expand = 380.0 if (min_pitch <= 16.0 or len(c.pads) >= 80) else 220.0
                fine_pitch_escape_area += (w + 2.0 * moat_expand) * (h + 2.0 * moat_expand)
    eff_area = total_area - ((0.50 if is_commercial else 0.45) * passive_area if dual_side else 0.0)
    arch = discover_pcb_architecture(pcb)
    n = len(pcb.components)
    if is_commercial:
        fill_mult = (1.25 if dual_side else 1.48) if n >= 60 else (1.38 if dual_side else 1.62)
        escape_floor = fine_pitch_escape_area * (1.25 if dual_side else 1.45)
        target_area = max(eff_area * fill_mult, escape_floor, 220_000.0)
        bx1_c, by1_c, bx2_c, by2_c = pcb.board_bbox
        cur_w_c, cur_h_c = bx2_c - bx1_c, by2_c - by1_c
        if cur_w_c >= 400.0 and cur_h_c >= 400.0 and 0.5 <= (cur_w_c / cur_h_c) <= 2.0:
            aspect = cur_w_c / cur_h_c
        else:
            aspect = 1.35
        snap_step = 50.0
        w = math.ceil(math.sqrt(target_area * aspect) / snap_step) * snap_step
        h = math.ceil((w / aspect) / snap_step) * snap_step
        return (max(500.0, w), max(500.0, h))
    if is_compact:
        fill_mult = (1.40 if dual_side else 1.75) if n >= 80 else (1.55 if dual_side else 1.95)
        escape_floor = fine_pitch_escape_area * (1.85 if dual_side else 2.20) + (
            (1_600_000.0 if dual_side else 2_100_000.0) if fine_pitch_escape_area > 0.0 else 0.0
        )
        target_area = max(eff_area * fill_mult, escape_floor, 400_000.0)
        bx1_c, by1_c, bx2_c, by2_c = pcb.board_bbox
        cur_w_c, cur_h_c = bx2_c - bx1_c, by2_c - by1_c
        if cur_w_c >= 400.0 and cur_h_c >= 400.0 and 0.5 <= (cur_w_c / cur_h_c) <= 2.0:
            aspect = cur_w_c / cur_h_c
        else:
            aspect = 1.35
        snap_step = 50.0 if target_area < 2_400_000.0 else 100.0
        w = math.ceil(math.sqrt(target_area * aspect) / snap_step) * snap_step
        h = math.ceil((w / aspect) / snap_step) * snap_step
        return (max(600.0, w), max(600.0, h))
    if not arch.get("is_industrial") and any(
        arch.get(k) for k in ("usb_clusters", "rf_coproc", "audio_cluster", "mipi_cluster", "sd_cluster", "buck_stages")
    ):
        # Compact modern SMD devboard form factor (~90-100mm x 64-70mm for ~140 bare-chip parts!)
        fill_mult = 2.65 if n >= 100 else 3.1
        target_area = max(eff_area * fill_mult, 9_500_000.0 if n >= 100 else 6_200_000.0)
        aspect = 1.40
        w = math.ceil(math.sqrt(target_area * aspect) / 100.0) * 100.0
        h = math.ceil((w / aspect) / 100.0) * 100.0
        return (max(2400.0, w), max(1800.0, h))
    # Carbon PCB2 is 6300 x 4725 mil (160 x 120 mm, aspect 1.333) for 448 parts.
    fill_mult = 2.25 if n >= 150 else (2.75 if n >= 50 else 3.3)
    min_floor = 24_000_000.0 if (n >= 180 and arch.get("is_industrial")) else (14_000_000.0 if n >= 80 else 7_000_000.0)
    target_area = max(eff_area * fill_mult, min_floor)
    aspect = 4.0 / 3.0
    w = math.ceil(math.sqrt(target_area * aspect) / 100.0) * 100.0
    h = math.ceil((w / aspect) / 100.0) * 100.0
    return (max(2400.0, w), max(1800.0, h))


# ---------------------------------------------------------------------------
# 3. Carbon Hierarchical Macro & 4-Edge Floorplan Engine
# ---------------------------------------------------------------------------


def _edge_connector_angle(comp: PcbComponent, edge: str) -> float:
    """Orient an edge-mounted connector so its plug-in mating face points OUTWARD off `edge`.

    Uses the universal physical geometry of real `SYS_LIB` footprints: the mating hood /
    coaxial barrel (`bbox_center - electrical_pad_center`) protrudes toward the plug-in face, while the
    electrical solder pads sit toward the board interior. Matches Carbon PCB2 AND modern SMD connectors:
      - `WJ2EDGVC`/`WJ15EDGVC`: NORTH=0°, WEST=90°, SOUTH=180°, EAST=270°
      - `KH-SMA-K513-G48`:      WEST=180°, EAST=0°, NORTH=90°, SOUTH=270°
      - `HR911105A` (RJ45):     NORTH=180°
      - `TYPE-C-31-M-12`:       WEST=270°, EAST=90°, SOUTH=0°, NORTH=180° (plug opening strictly outward!)
      - `TF-01A` (MicroSD):     NORTH=180°, SOUTH=0°, WEST=270°, EAST=90° (card slot strictly outward!)
      - `AFA07-S15FCC` / `PH2.0`: SOUTH=0°, NORTH=180°, WEST=270°, EAST=90°
    """
    edge_vec = {
        "WEST": (-1.0, 0.0),
        "EAST": (1.0, 0.0),
        "SOUTH": (0.0, -1.0),
        "NORTH": (0.0, 1.0),
    }.get(edge.upper())
    if edge_vec is None or not comp.pads:
        return comp.angle

    ox, oy = edge_vec
    mpn_u = f"{comp.mpn} {comp.value} {comp.footprint_name}".upper()

    # Check explicit symmetric fallback for generic 2.54mm vertical pin headers (`PZ254V` / `HDR-TH_20P`)
    if re.search(r"(PZ254|HDR-TH_.*2\.54|HDR-F_2\.54|PINHEADER)", mpn_u):
        return 90.0 if edge.upper() in {"WEST", "EAST"} else 0.0

    use_sig_only = bool(_MODERN_ASYM_CONN_RE.search(mpn_u))

    best_ang = comp.angle
    best_score = -1e9
    for ang in (0.0, 90.0, 180.0, 270.0):
        bx = _exact_bbox(comp, 0.0, 0.0, ang)
        wp = _world_pads(comp, 0.0, 0.0, ang)
        if not wp:
            continue
        box_cx = (bx[0] + bx[2]) / 2.0
        box_cy = (bx[1] + bx[3]) / 2.0
        if use_sig_only:
            elec_pads = [p for p in wp if p[4] and p[4].upper() not in {"GND", "AGND", "PGND", "DGND", "NC", "SHIELD"}]
            ref_pads = elec_pads if elec_pads else wp
        else:
            ref_pads = wp
        pad_cx = sum(p[0] for p in ref_pads) / len(ref_pads)
        pad_cy = sum(p[1] for p in ref_pads) / len(ref_pads)
        vx = box_cx - pad_cx
        vy = box_cy - pad_cy
        # Primary score: align mating protrusion vector `(box_center - electrical_pad_center)` with outward edge normal!
        sc = vx * ox + vy * oy
        # Tie-breaker for symmetric footprints (e.g. offline test stubs): put long axis parallel to edge!
        w_ang = bx[2] - bx[0]
        h_ang = bx[3] - bx[1]
        if edge.upper() in {"WEST", "EAST"}:
            sc += 0.01 * (h_ang - w_ang)
        else:
            sc += 0.01 * (w_ang - h_ang)
        if round(sc, 2) > round(best_score, 2):
            best_score = sc
            best_ang = ang
    return best_ang


def _orient_towards(
    comp: PcbComponent,
    target_nets: set[str],
    dir_x: float,
    dir_y: float,
    allowed_angles: tuple[float, ...] = (0.0, 90.0, 180.0, 270.0),
) -> float:
    """Pick discrete rotation placing `target_nets` pads farthest along `(dir_x, dir_y)`."""
    if not target_nets or not comp.pads:
        return comp.angle
    best_a = allowed_angles[0]
    best_s = -1e9
    for ang in allowed_angles:
        wp = _world_pads(comp, 0.0, 0.0, ang)
        t_pts = [(px, py) for px, py, _, _, pn, _ in wp if pn in target_nets]
        o_pts = [(px, py) for px, py, _, _, pn, _ in wp if pn not in target_nets]
        if not t_pts:
            continue
        tx = sum(p[0] for p in t_pts) / len(t_pts)
        ty = sum(p[1] for p in t_pts) / len(t_pts)
        ox = sum(p[0] for p in o_pts) / len(o_pts) if o_pts else 0.0
        oy = sum(p[1] for p in o_pts) / len(o_pts) if o_pts else 0.0
        sc = (tx - ox) * dir_x + (ty - oy) * dir_y
        if sc > best_s:
            best_s = sc
            best_a = ang
    return best_a


def _place_nonoverlap_in_box(
    comps: dict[str, PcbComponent],
    pos: dict[str, tuple[float, float, float, int]],
    ref: str,
    tx: float,
    ty: float,
    ang: float,
    bx1: float,
    by1: float,
    bx2: float,
    by2: float,
    *,
    margin: float = 24.0,
    edge_guard: float = 28.0,
    search_axis: str = "spiral",
    avoid_rect: tuple[float, float, float, float] | None = None,
) -> tuple[float, float, float, int]:
    """Place `ref` as close as possible to `(tx, ty)` with zero collision against already-placed `pos`."""
    c = comps[ref]
    lid = c.layer_id
    cx, cy = _clamp_exact(c, tx, ty, ang, bx1, by1, bx2, by2, edge_guard=edge_guard)

    def _free(px: float, py: float) -> bool:
        bc = _exact_bbox(c, px, py, ang)
        if bc[0] < bx1 + edge_guard or bc[2] > bx2 - edge_guard or bc[1] < by1 + edge_guard or bc[3] > by2 - edge_guard:
            return False
        if avoid_rect is not None and min(bc[2], avoid_rect[2]) > max(bc[0], avoid_rect[0]) and min(bc[3], avoid_rect[3]) > max(bc[1], avoid_rect[1]):
            return False
        for od, (ox, oy, oa, ol) in pos.items():
            if od == ref or ol != lid:
                continue
            bo = _exact_bbox(comps[od], ox, oy, oa)
            if min(bc[2] + margin, bo[2]) > max(bc[0] - margin, bo[0]) and min(bc[3] + margin, bo[3]) > max(bc[1] - margin, bo[1]):
                return False
        return True

    if _free(cx, cy):
        return (cx, cy, ang, lid)

    if search_axis == "y":
        for step in range(1, 50):
            for sgn in (1, -1):
                ny = _snap5(cy + sgn * step * 35.0)
                if _free(cx, ny):
                    return (cx, ny, ang, lid)
    elif search_axis == "x":
        for step in range(1, 50):
            for sgn in (1, -1):
                nx = _snap5(cx + sgn * step * 35.0)
                if _free(nx, cy):
                    return (nx, cy, ang, lid)

    for rad in range(30, 1200, 30):
        for k in range(16):
            th = k * (math.pi / 8.0)
            nx = _snap5(cx + rad * math.cos(th))
            ny = _snap5(cy + rad * math.sin(th))
            if _free(nx, ny):
                return (nx, ny, ang, lid)
    return (cx, cy, ang, lid)


def _pack_strip_horizontal(
    comps: dict[str, PcbComponent],
    pos: dict[str, tuple[float, float, float, int]],
    refs: list[str],
    start_x: float,
    base_y: float,
    max_x: float,
    bx1: float,
    by1: float,
    bx2: float,
    by2: float,
    *,
    gap_x: float = 40.0,
    gap_y: float = 55.0,
    row_dir: float = -1.0,
    margin: float = 22.0,
) -> float:
    """Pack a group of parts cleanly along left-to-right rows starting at `(start_x, base_y)`."""
    cur_x = start_x
    cur_y = base_y
    row_h = 0.0
    for ref in refs:
        if ref in pos or ref not in comps:
            continue
        c = comps[ref]
        ang = 0.0
        b0 = _exact_bbox(c, 0.0, 0.0, ang)
        w, h = b0[2] - b0[0], b0[3] - b0[1]
        if cur_x > start_x and cur_x + w > max_x:
            cur_x = start_x
            cur_y += row_dir * (row_h + gap_y)
            row_h = 0.0
        tx = cur_x + w / 2.0 - (b0[0] + b0[2]) / 2.0
        ty = cur_y
        pos[ref] = _place_nonoverlap_in_box(comps, pos, ref, tx, ty, ang, bx1, by1, bx2, by2, margin=margin)
        placed_b = _exact_bbox(c, pos[ref][0], pos[ref][1], pos[ref][2])
        cur_x = max(cur_x + w + gap_x, placed_b[2] + gap_x)
        row_h = max(row_h, h)
    return cur_y + row_dir * (row_h + gap_y)


def _solve_modern_soc_carbon_layout(
    pcb: ParsedPcb,
    board_bbox: tuple[float, float, float, float],
    arch: dict[str, Any],
    anchored: dict[str, tuple[float, float, float, int]] | None = None,
) -> dict[str, Any]:
    """Carbon-grade 6-Zone Modern Bare-Chip Multi-SoC / RF / Multimedia DevBoard Floorplanner (`v3.3`).

    Places dual/single USB Type-C outward on WEST (+ inline ESD <=6mm + CH343P/NPN + tight Buck loops),
    wireless RF co-processor + linear CLC + U.FL in NORTH-EAST, MicroSD outward on NORTH, MIPI-CSI FPC
    + quiet Audio island (Codec + Mic + Amp + PH2.0 SPK) on SOUTH, GPIO 2x10 header on EAST, HMI buttons
    on SOUTH-WEST perimeter, and main SoC (with 4-angle HPWL-optimal rotation + <=6mm crystal + <=12mm Flash
    + tight decap halo) cleanly in CENTER!
    """
    comps = pcb.components
    bx1, by1, bx2, by2 = board_bbox
    bw, bh = bx2 - bx1, by2 - by1
    pos: dict[str, tuple[float, float, float, int]] = dict(anchored or {})
    locked: set[str] = set(pos.keys())
    net_refs = arch["net_refs"]

    def _dock(
        ref: str,
        tx: float,
        ty: float,
        ang: float,
        axis: str = "spiral",
        margin: float = 22.0,
        edge_guard: float = 26.0,
        lock: bool = True,
        avoid_rect: tuple[float, float, float, float] | None = None,
    ) -> None:
        if ref in pos or ref not in comps:
            return
        pos[ref] = _place_nonoverlap_in_box(
            comps, pos, ref, tx, ty, ang, bx1, by1, bx2, by2,
            margin=margin, edge_guard=edge_guard, search_axis=axis, avoid_rect=avoid_rect,
        )
        if lock:
            locked.add(ref)

    # Zone 0: Corner fiducials / M3 mounting holes
    m3_holes = [
        d for d in sorted(comps, key=_ref_sort_key)
        if d not in pos and len(comps[d].pads) <= 1 and (d.upper() in {"TP1", "TP2", "TP3", "TP4"} or re.match(r"^(M3|MH|HOLE|H)\d*$", d.upper()))
    ]
    for i, mh in enumerate(m3_holes):
        corners = [(bx1 + 160.0, by2 - 160.0), (bx2 - 160.0, by2 - 160.0), (bx1 + 160.0, by1 + 160.0), (bx2 - 160.0, by1 + 160.0)]
        _dock(mh, corners[i % 4][0], corners[i % 4][1], 0.0, edge_guard=20.0)

    # ------------------------------------------------------------------
    # Zone A (WEST Edge -> Inner-West): USB Type-C(s) Outward + Inline ESD + CH343P + Switching Bucks
    # ------------------------------------------------------------------
    usb_list = arch.get("usb_clusters") or []
    # Put Debug USB-UART port on Upper-West and OTG/Main USB port on Mid-Lower-West (zero cross with P4!)
    usb_ordered = sorted(usb_list, key=lambda u: (0 if u.get("is_debug") else 1, _ref_sort_key(u["conn"])))
    n_usb = len(usb_ordered)
    usb_ys = [by1 + bh * 0.77, by1 + bh * 0.43] if n_usb >= 2 else [by1 + bh * 0.56]
    west_inner_x = bx1 + 260.0
    for idx_u, ucl in enumerate(usb_ordered):
        ucn = ucl["conn"]
        uy = _snap5(usb_ys[idx_u] if idx_u < len(usb_ys) else by1 + bh * (0.75 - idx_u * 0.25))
        u_ang = _edge_connector_angle(comps[ucn], "WEST")
        ub0 = _exact_bbox(comps[ucn], 0.0, 0.0, u_ang)
        _dock(ucn, bx1 + 28.0 - ub0[0], uy, u_ang, axis="y", margin=26.0, edge_guard=24.0)
        ub_w = _exact_bbox(comps[ucn], pos[ucn][0], pos[ucn][1], pos[ucn][2])
        cy_u = (ub_w[1] + ub_w[3]) / 2.0
        cur_ux = ub_w[2] + 95.0

        # Inline ESD (`USBLC6`) immediately East of Type-C pins (`<= 6mm`!)
        esd = ucl.get("esd")
        if esd and esd in comps:
            ucn_nets = {p.net for p in comps[ucn].pads if p.net and not _is_global_rail(p.net)}
            e_ang = _orient_towards(comps[esd], ucn_nets, -1.0, 0.0)
            eb0 = _exact_bbox(comps[esd], 0.0, 0.0, e_ang)
            _dock(esd, cur_ux + (eb0[2] - eb0[0]) / 2.0, cy_u, e_ang, margin=22.0)
            eb_w = _exact_bbox(comps[esd], pos[esd][0], pos[esd][1], pos[esd][2])
            cur_ux = eb_w[2] + 90.0

        # Dual 5.1kΩ CC resistors neatly stacked immediately above/below ESD lane
        for ci, rcc in enumerate(ucl.get("cc_res") or []):
            sgn_y = 1.0 if ci == 0 else -1.0
            _dock(rcc, ub_w[2] + 95.0 + (ci // 2) * 85.0, cy_u + sgn_y * 135.0, 0.0, margin=18.0)

        # VBUS PPTC Fuse & Schottky OR-ing diodes tucked beside power entry
        vp_x = ub_w[2] + 225.0
        for vi, vp in enumerate(ucl.get("vbus_prot") or []):
            vb0 = _exact_bbox(comps[vp], 0.0, 0.0, 0.0)
            _dock(vp, vp_x + vi * ((vb0[2] - vb0[0]) + 65.0), cy_u - 195.0, 0.0, margin=22.0)

        # USB-UART Bridge (`CH343P`) + Dual NPN auto-download (`Q1/Q2`) directly East of Debug Type-C + ESD!
        br = ucl.get("bridge_ic")
        if br and br in comps:
            esd_nets = {p.net for p in comps[esd].pads if p.net and not _is_global_rail(p.net)} if esd else set()
            b_ang = _orient_towards(comps[br], esd_nets, -1.0, 0.0) if esd_nets else 0.0
            bb0 = _exact_bbox(comps[br], 0.0, 0.0, b_ang)
            _dock(br, cur_ux + (bb0[2] - bb0[0]) / 2.0 + 25.0, cy_u, b_ang, margin=26.0)
            br_w = _exact_bbox(comps[br], pos[br][0], pos[br][1], pos[br][2])
            cur_ux = br_w[2] + 95.0
            for qi, qref in enumerate(ucl.get("npns") or []):
                _dock(qref, cur_ux + 30.0, cy_u + (85.0 if qi == 0 else -85.0), 0.0, margin=22.0)
            if ucl.get("npns"):
                cur_ux += 170.0

        # Pack any remaining USB cluster passives (R17/R18, C32/C33/C34) right beside their host
        u_rest = [d for d in ucl["members"] if d not in pos]
        if u_rest:
            _pack_strip_horizontal(
                comps, pos, u_rest,
                ub_w[2] + 100.0, cy_u + 210.0, cur_ux + 120.0,
                bx1, by1, bx2, by2, gap_x=30.0, gap_y=45.0, row_dir=+1.0, margin=18.0,
            )
            locked.update(d for d in u_rest if d in pos)
        west_inner_x = max(west_inner_x, cur_ux)

    # Switching Buck Stages (3.3V Buck + 1.1V/1.2V VDD_HP Core Buck): tight hot loops in West-Center corridor!
    bucks = arch.get("buck_stages") or []
    buck_base_x = max(bx1 + 780.0, min(bx1 + bw * 0.28, west_inner_x + 40.0))
    for _bi, bst in enumerate(sorted(bucks, key=lambda s: (1 if s.get("is_core") else 0, _ref_sort_key(s["ic"])))):
        bic = bst["ic"]
        # Vertically stagger Buck stages so large 6x6mm inductors sit immediately beside SW (`<= 5 mm`)!
        if bst.get("is_core"):
            bx_t = buck_base_x + 240.0
            by_t = _snap5(by1 + bh * 0.56)
        else:
            bx_t = buck_base_x + 40.0
            by_t = _snap5(by1 + bh * 0.25)
        _dock(bic, bx_t, by_t, 0.0, margin=24.0)
        bb_w = _exact_bbox(comps[bic], pos[bic][0], pos[bic][1], pos[bic][2])
        # Dock Buck VIN input capacitors (`CIN`) FIRST immediately beside VIN pad (`<= 4 mm` high-di/dt hot loop!)
        for ci_in, cin_ref in enumerate(bst.get("in_caps") or []):
            _dock(cin_ref, bb_w[0] - 58.0 - ci_in * 70.0, pos[bic][1] + (35.0 if ci_in == 0 else -35.0), 90.0, margin=14.0)
        ind = bst.get("inductor")
        if ind and ind in comps:
            lb0 = _exact_bbox(comps[ind], 0.0, 0.0, 0.0)
            _dock(ind, bb_w[2] + 55.0 + (lb0[2] - lb0[0]) / 2.0, pos[bic][1], 0.0, margin=20.0)
            lb_w = _exact_bbox(comps[ind], pos[ind][0], pos[ind][1], pos[ind][2])
            b_right = lb_w[2]
            # Place bulk output caps directly on the VOUT side (+X or +Y) of the inductor!
            for co_i, cout_ref in enumerate(bst.get("out_caps") or []):
                if cout_ref not in pos and cout_ref in comps:
                    _dock(cout_ref, lb_w[2] + 55.0, pos[ind][1] + (55.0 if co_i % 2 == 0 else -55.0) + (co_i // 2) * 75.0, 0.0, margin=14.0)
        else:
            b_right = bb_w[2]
        b_rest = [d for d in bst["members"] if d not in pos]
        if b_rest:
            _pack_strip_horizontal(
                comps, pos, b_rest,
                bb_w[0] - 40.0, bb_w[1] - 95.0, b_right + 140.0,
                bx1, by1, bx2, by2, gap_x=26.0, gap_y=38.0, row_dir=-1.0, margin=16.0,
            )
            locked.update(d for d in b_rest if d in pos)

    # Standalone LDO Stages (e.g. 1.8V PSRAM LDO): tuck neatly in West-North power corridor above core Buck
    ldos = arch.get("ldo_stages") or []
    for li_idx, lst in enumerate(ldos):
        lic = lst["ic"]
        if lic in pos or lic not in comps:
            continue
        lx_t = buck_base_x + 120.0 + li_idx * 320.0
        ly_t = _snap5(by1 + bh * 0.78)
        _dock(lic, lx_t, ly_t, 0.0, margin=24.0)
        lb_w = _exact_bbox(comps[lic], pos[lic][0], pos[lic][1], pos[lic][2])
        for ci_in, cin_ref in enumerate(lst.get("in_caps") or []):
            _dock(cin_ref, lb_w[0] - 58.0 - ci_in * 70.0, pos[lic][1], 90.0, margin=14.0)
        for co_i, cout_ref in enumerate(lst.get("out_caps") or []):
            _dock(cout_ref, lb_w[2] + 58.0 + co_i * 72.0, pos[lic][1] + (28.0 if co_i % 2 == 0 else -28.0), 90.0, margin=14.0)
        l_rest = [d for d in lst["members"] if d not in pos]
        if l_rest:
            _pack_strip_horizontal(
                comps, pos, l_rest,
                lb_w[0] - 40.0, lb_w[1] - 90.0, lb_w[2] + 180.0,
                bx1, by1, bx2, by2, gap_x=26.0, gap_y=38.0, row_dir=-1.0, margin=16.0,
            )
            locked.update(d for d in l_rest if d in pos)

    # Any remaining bulk 5V power caps (`C1/C2/C3`) right next to main Buck / USB power entry
    rem_pwr = [d for d in (arch.get("power_members") or []) if d not in pos]
    if rem_pwr:
        _pack_strip_horizontal(
            comps, pos, rem_pwr,
            bx1 + 520.0, by1 + bh * 0.21, bx1 + bw * 0.36,
            bx1, by1, bx2, by2, gap_x=30.0, gap_y=42.0, row_dir=+1.0, margin=18.0,
        )
        locked.update(d for d in rem_pwr if d in pos)

    # ------------------------------------------------------------------
    # Zone B (NORTH-EAST Corner): Wireless Co-Processor (ESP32-C6) + Linear 2.4GHz RF Chain + U.FL
    # ------------------------------------------------------------------
    rf = arch.get("rf_coproc")
    if rf:
        ant = rf.get("ant_conn")
        c6 = rf.get("ic")
        ant_x = bx2 - 640.0
        ant_y = by2 - 120.0
        if ant and ant in comps:
            a_ang = _edge_connector_angle(comps[ant], "NORTH")
            ab0 = _exact_bbox(comps[ant], 0.0, 0.0, a_ang)
            _dock(ant, ant_x, by2 - 28.0 - ab0[3], a_ang, axis="x", margin=22.0, edge_guard=24.0)
            ab_w = _exact_bbox(comps[ant], pos[ant][0], pos[ant][1], pos[ant][2])
            ant_x = pos[ant][0]
            ant_y = ab_w[1]

        # Straight vertical/linear 2.4GHz CLC matching chain directly SOUTH of U.FL (`<= 9mm` total, zero silk clash!)
        rf_match = list(rf.get("rf_match") or [])
        cur_rf_y = ant_y - 95.0
        # Order: shunt cap near ANT -> series L -> shunt cap near C6
        series_rf = [r for r in rf_match if r.upper().startswith("L")]
        shunt_rf = [r for r in rf_match if r not in series_rf]
        if shunt_rf:
            _dock(shunt_rf[0], ant_x + 75.0, cur_rf_y, 0.0, margin=18.0)
        if series_rf:
            _dock(series_rf[0], ant_x, cur_rf_y - 45.0, 90.0, margin=18.0)
            cur_rf_y -= 125.0
        for s_rem in shunt_rf[1:]:
            # Place C6-side shunt matching cap East of the RF axis (beside U2.1 RF pin) so the 50-ohm RF trace
            # runs straight North without crossing over U2's VDD_3V3 / CHIP_EN pins!
            _dock(s_rem, ant_x + 75.0, cur_rf_y, 0.0, margin=18.0)

        if c6 and c6 in comps:
            # Orient ESP32-C6 so its ANT/LNA pin faces NORTH (+Y toward U.FL/matching!)
            rf_ant_nets = {
                p.net for p in comps[c6].pads
                if p.net and (re.search(r"(RF|ANT|LNA)", p.net, re.IGNORECASE) or any(p.net in {mp.net for mp in comps[m].pads} for m in rf_match))
            }
            c6_ang = _orient_towards(comps[c6], rf_ant_nets, 0.0, +1.0)
            cb0 = _exact_bbox(comps[c6], 0.0, 0.0, c6_ang)
            _dock(c6, ant_x - 45.0, cur_rf_y - 80.0 - (cb0[3] - cb0[1]) / 2.0, c6_ang, margin=26.0)
            c6_w = _exact_bbox(comps[c6], pos[c6][0], pos[c6][1], pos[c6][2])
            c6_wp = _world_pads(comps[c6], pos[c6][0], pos[c6][1], pos[c6][2])

            # Hug C6's 40MHz crystal (`X2`), optional XTAL_P series component, & BOTH load caps (`C35/C36`) directly onto C6's XTAL pins (`<= 6mm`!)
            r_xtal = rf.get("xtal")
            if r_xtal and r_xtal in comps:
                xn = {p.net for p in comps[r_xtal].pads if p.net and not _is_global_rail(p.net)}
                for sr in rf.get("xtal_series") or []:
                    if sr in comps:
                        xn.update(p.net for p in comps[sr].pads if p.net and not _is_global_rail(p.net))
                x_pts = [(px, py) for px, py, _, _, pn, _ in c6_wp if pn in xn]
                if x_pts:
                    xcx, xcy = sum(p[0] for p in x_pts) / len(x_pts), sum(p[1] for p in x_pts) / len(x_pts)
                    dx_x, dy_x = xcx - pos[c6][0], xcy - pos[c6][1]
                    xb0 = _exact_bbox(comps[r_xtal], 0.0, 0.0, 0.0)
                    has_ser = bool(rf.get("xtal_series"))
                    x_off = 150.0 if has_ser else 105.0
                    if abs(dx_x) >= abs(dy_x):
                        tx_x = (c6_w[2] + x_off + (xb0[2] - xb0[0]) / 2.0) if dx_x >= 0 else (c6_w[0] - x_off - (xb0[2] - xb0[0]) / 2.0)
                        ty_x = xcy
                        out_d = (1.0 if dx_x >= 0 else -1.0, 0.0)
                    else:
                        tx_x = xcx
                        ty_x = (c6_w[3] + x_off + (xb0[3] - xb0[1]) / 2.0) if dy_x >= 0 else (c6_w[1] - x_off - (xb0[3] - xb0[1]) / 2.0)
                        out_d = (0.0, 1.0 if dy_x >= 0 else -1.0)
                    for s_idx, sr in enumerate(rf.get("xtal_series") or []):
                        if sr in comps:
                            if out_d[0] != 0.0:
                                _dock(sr, c6_w[2] + 62.0 if out_d[0] > 0 else c6_w[0] - 62.0, xcy + s_idx * 45.0, 0.0, margin=14.0)
                            else:
                                _dock(sr, xcx + s_idx * 45.0, c6_w[3] + 62.0 if out_d[1] > 0 else c6_w[1] - 62.0, 90.0, margin=14.0)
                    _dock(r_xtal, tx_x, ty_x, 0.0, margin=22.0)
                    xb_w = _exact_bbox(comps[r_xtal], pos[r_xtal][0], pos[r_xtal][1], pos[r_xtal][2])
                    for ci, xc in enumerate((rf.get("xtal_caps") or [])[:2]):
                        sgn = -1.0 if ci == 0 else 1.0
                        if out_d[0] != 0.0:
                            _dock(xc, xb_w[2] + 65.0 if out_d[0] > 0 else xb_w[0] - 65.0, pos[r_xtal][1] + sgn * 60.0, 0.0, margin=18.0)
                        else:
                            _dock(xc, pos[r_xtal][0] + sgn * 65.0, xb_w[3] + 65.0 if out_d[1] > 0 else xb_w[1] - 65.0, 90.0, margin=18.0)

            # Dock C6 dedicated VDDA3P3 decoupling caps immediately next to C6!
            for vi, vc in enumerate(rf.get("vdda_caps") or []):
                if vc in comps:
                    _dock(vc, c6_w[0] - 65.0, pos[c6][1] + (45.0 if vi == 0 else -45.0), 0.0, margin=14.0)

            # Pack remaining C6 decoupling & SDIO pull-ups neatly West/South of C6 (between C6 and P4!)
            # Keep >= 64 mil gap between passives so 24.2 mil vias and bus traces pass cleanly between every part!
            rf_rest = [d for d in rf["members"] if d not in pos]
            if rf_rest:
                _pack_strip_horizontal(
                    comps, pos, rf_rest,
                    c6_w[0] - 460.0, c6_w[1] - 115.0, min(bx2 - 140.0, c6_w[2] + 180.0),
                    bx1, by1, bx2, by2, gap_x=64.0, gap_y=68.0, row_dir=-1.0, margin=22.0,
                )
                locked.update(d for d in rf_rest if d in pos)

    # ------------------------------------------------------------------
    # Zone C (NORTH-CENTER-LEFT Edge): MicroSD (TF-01A) Strictly Outward-NORTH (`180°`)
    # ------------------------------------------------------------------
    sd = arch.get("sd_cluster")
    if sd:
        slot = sd["slot"]
        sd_ang = _edge_connector_angle(comps[slot], "NORTH")
        sb0 = _exact_bbox(comps[slot], 0.0, 0.0, sd_ang)
        _dock(slot, bx1 + bw * 0.40, by2 - 28.0 - sb0[3], sd_ang, axis="x", margin=26.0, edge_guard=24.0)
        sb_w = _exact_bbox(comps[slot], pos[slot][0], pos[slot][1], pos[slot][2])
        sd_rest = [d for d in sd["members"] if d not in pos]
        if sd_rest:
            _pack_strip_horizontal(
                comps, pos, sd_rest,
                sb_w[0] - 80.0, sb_w[1] - 85.0, sb_w[2] + 120.0,
                bx1, by1, bx2, by2, gap_x=52.0, gap_y=56.0, row_dir=-1.0, margin=18.0,
            )
            locked.update(d for d in sd_rest if d in pos)

    # ------------------------------------------------------------------
    # Zone D (SOUTH Edge): MIPI-CSI 15P FPC (South-Center) + Quiet Audio Island (South-East)
    # ------------------------------------------------------------------
    mipi = arch.get("mipi_cluster")
    if mipi:
        fpc = mipi["fpc"]
        f_ang = _edge_connector_angle(comps[fpc], "SOUTH")
        fb0 = _exact_bbox(comps[fpc], 0.0, 0.0, f_ang)
        _dock(fpc, bx1 + bw * 0.50, by1 + 28.0 - fb0[1], f_ang, axis="x", margin=26.0, edge_guard=24.0)
        fb_w = _exact_bbox(comps[fpc], pos[fpc][0], pos[fpc][1], pos[fpc][2])
        m_ldos = list(mipi.get("ldos") or ([mipi["ldo"]] if mipi.get("ldo") else []))
        for mli, m_ldo in enumerate(m_ldos):
            if m_ldo and m_ldo in comps:
                # Place MIPI/Camera LDOs (e.g. 2.5V MIPI + 1.8V CAM) cleanly East of FPC connector!
                _dock(m_ldo, fb_w[2] + 150.0 + mli * 175.0, fb_w[1] + 160.0, 0.0, margin=24.0)
        m_rest = [d for d in mipi["members"] if d not in pos]
        if m_rest:
            _pack_strip_horizontal(
                comps, pos, m_rest,
                fb_w[2] + 95.0, fb_w[3] + 85.0, fb_w[2] + 560.0,
                bx1, by1, bx2, by2, gap_x=52.0, gap_y=56.0, row_dir=+1.0, margin=18.0,
            )
            locked.update(d for d in m_rest if d in pos)

    aud = arch.get("audio_cluster")
    if aud:
        spk = aud.get("spk_conn")
        amp = aud.get("amp")
        codec = aud.get("codec")
        mic = aud.get("mic")
        aud_x = bx2 - 620.0
        aud_y = by1 + 260.0
        if spk and spk in comps:
            sp_ang = _edge_connector_angle(comps[spk], "SOUTH")
            spb0 = _exact_bbox(comps[spk], 0.0, 0.0, sp_ang)
            _dock(spk, aud_x, by1 + 28.0 - spb0[1], sp_ang, axis="x", margin=24.0, edge_guard=24.0)
            sp_w = _exact_bbox(comps[spk], pos[spk][0], pos[spk][1], pos[spk][2])
            aud_x = pos[spk][0]
            aud_y = sp_w[3] + 145.0
        if amp and amp in comps:
            spk_nets = {p.net for p in comps[spk].pads if p.net and not _is_global_rail(p.net)} if spk else set()
            a_ang = _orient_towards(comps[amp], spk_nets, 0.0, -1.0) if spk_nets else 0.0
            _dock(amp, aud_x, aud_y, a_ang, margin=22.0)
            amp_w = _exact_bbox(comps[amp], pos[amp][0], pos[amp][1], pos[amp][2])
            aud_y = amp_w[3] + 185.0
        # Gain resistors `R38/R39` inline between Amp and Codec
        for gi, gr in enumerate(aud.get("gain_res") or []):
            _dock(gr, aud_x + (-55.0 if gi == 0 else 55.0), aud_y - 95.0, 90.0, margin=16.0)
        if codec and codec in comps:
            _dock(codec, aud_x, aud_y + 40.0, 0.0, margin=24.0)
            cd_w = _exact_bbox(comps[codec], pos[codec][0], pos[codec][1], pos[codec][2])
            if mic and mic in comps:
                mb0 = _exact_bbox(comps[mic], 0.0, 0.0, 0.0)
                _dock(mic, cd_w[0] - 95.0 - (mb0[2] - mb0[0]) / 2.0, pos[codec][1] - 60.0, 0.0, margin=22.0)
            a_rest = [d for d in aud["members"] if d not in pos]
            if a_rest:
                _pack_strip_horizontal(
                    comps, pos, a_rest,
                    cd_w[0] - 320.0, cd_w[3] + 100.0, min(bx2 - 120.0, cd_w[2] + 240.0),
                    bx1, by1, bx2, by2, gap_x=60.0, gap_y=64.0, row_dir=+1.0, margin=20.0,
                )
                locked.update(d for d in a_rest if d in pos)

    # ------------------------------------------------------------------
    # Zone E (EAST Edge + SOUTH-WEST Perimeter): GPIO 2x10 Header + HMI Buttons & WS2812B
    # ------------------------------------------------------------------
    hmi = arch.get("hmi_cluster")
    if hmi:
        ghdrs = [g for g in (hmi.get("gpio_hdrs") or ([hmi["gpio_hdr"]] if hmi.get("gpio_hdr") else [])) if g in comps]
        wide_dual_hdrs = (
            len(ghdrs) >= 2
            and max(
                max(
                    _exact_bbox(comps[g], 0.0, 0.0, 0.0)[2] - _exact_bbox(comps[g], 0.0, 0.0, 0.0)[0],
                    _exact_bbox(comps[g], 0.0, 0.0, 0.0)[3] - _exact_bbox(comps[g], 0.0, 0.0, 0.0)[1],
                )
                for g in ghdrs[:2]
            )
            >= 600.0
        )
        south_hdr_left_x: float | None = None
        if wide_dual_hdrs:
            free_edges: list[tuple[str, float]] = []
            if not arch.get("mipi_cluster") and not arch.get("audio_cluster"):
                free_edges.append(("SOUTH", bx1 + bw * 0.56))
            if not arch.get("sd_cluster"):
                free_edges.append(("NORTH", bx1 + bw * 0.42))
            free_edges.append(("EAST", by1 + bh * 0.52))
            for g_idx, ghdr in enumerate(ghdrs):
                edge_name, anchor_c = free_edges[g_idx % len(free_edges)]
                g_ang = _edge_connector_angle(comps[ghdr], edge_name)
                gb0 = _exact_bbox(comps[ghdr], 0.0, 0.0, g_ang)
                if edge_name == "SOUTH":
                    _dock(ghdr, anchor_c, by1 + 28.0 - gb0[1], g_ang, axis="x", margin=22.0, edge_guard=28.0)
                    if ghdr in pos:
                        south_hdr_left_x = _exact_bbox(comps[ghdr], pos[ghdr][0], pos[ghdr][1], pos[ghdr][2])[0]
                elif edge_name == "NORTH":
                    # Stay strictly clear west of RF U.FL antenna connector when present
                    max_north_x = bx2 - 1100.0 if arch.get("rf_coproc") else bx2 - 420.0
                    tx_n = min(anchor_c, max_north_x - (gb0[2] - gb0[0]) * 0.5)
                    _dock(ghdr, tx_n, by2 - 28.0 - gb0[3], g_ang, axis="x", margin=22.0, edge_guard=28.0)
                else:
                    y_slot = by1 + bh * (0.34 if g_idx % 2 == 0 else 0.72)
                    _dock(ghdr, bx2 - 28.0 - gb0[2], y_slot, g_ang, axis="y", margin=22.0, edge_guard=28.0)
        else:
            prev_hdr_x: float | None = None
            for g_idx, ghdr in enumerate(ghdrs):
                g_ang = _edge_connector_angle(comps[ghdr], "EAST")
                gb0 = _exact_bbox(comps[ghdr], 0.0, 0.0, g_ang)
                if g_idx == 0:
                    tx_g = bx2 - 36.0 - gb0[2]
                    ty_g = by1 + bh * 0.48
                else:
                    # Pair dual 1xN GPIO headers cleanly side-by-side at 2.54mm+ parallel pitch on EAST edge
                    gh_w = gb0[2] - gb0[0]
                    step_x = max(115.0, gh_w + 35.0)
                    tx_g = (prev_hdr_x if prev_hdr_x is not None else bx2 - 36.0 - gb0[2]) - step_x
                    ty_g = pos[ghdrs[0]][1] if ghdrs[0] in pos else (by1 + bh * 0.48)
                _dock(ghdr, tx_g, ty_g, g_ang, axis="y", margin=22.0, edge_guard=28.0)
                if ghdr in pos:
                    prev_hdr_x = pos[ghdr][0]
        # Tact switches lined up cleanly along accessible SOUTH-WEST edge (clear of any South-docked wide header)!
        sw_x = bx1 + 220.0
        for sw in hmi.get("switches") or []:
            swb0 = _exact_bbox(comps[sw], 0.0, 0.0, 0.0)
            sw_w = swb0[2] - swb0[0]
            if south_hdr_left_x is not None and sw_x + sw_w > south_hdr_left_x - 80.0:
                _dock(sw, bx1 + 190.0, by1 + 260.0 + ((sw_x - (bx1 + 220.0)) // 220.0) * 140.0, 0.0, margin=22.0, edge_guard=26.0)
            else:
                _dock(sw, sw_x, by1 + 95.0, 0.0, axis="x", margin=22.0, edge_guard=26.0)
            sw_x += sw_w + 85.0
        # WS2812B + 74AHCT1G125 level shifter + status LEDs right beside switches on South-West perimeter
        rgb = hmi.get("rgb_led")
        ls = hmi.get("level_shifter")
        if rgb and rgb in comps:
            _dock(rgb, sw_x + 40.0, by1 + 115.0, 0.0, margin=22.0)
            rb_w = _exact_bbox(comps[rgb], pos[rgb][0], pos[rgb][1], pos[rgb][2])
            if ls and ls in comps:
                _dock(ls, pos[rgb][0], rb_w[3] + 115.0, 0.0, margin=20.0)
        for li, ld in enumerate(hmi.get("status_leds") or []):
            _dock(ld, bx1 + 240.0 + li * 160.0, by1 + 250.0, 0.0, margin=18.0)
        h_rest = [d for d in hmi["members"] if d not in pos]
        if h_rest:
            _pack_strip_horizontal(
                comps, pos, h_rest,
                bx1 + 200.0, by1 + 310.0, bx1 + bw * 0.36,
                bx1, by1, bx2, by2, gap_x=26.0, gap_y=38.0, row_dir=+1.0, margin=16.0,
            )
            locked.update(d for d in h_rest if d in pos)

    # ------------------------------------------------------------------
    # Zone F (CENTER CORE): Main SoC (ESP32-P4) 4-Angle HPWL-Optimal + Crystal + Flash + Ruler-Straight Decap Banks
    # ------------------------------------------------------------------
    mcu = arch["main_mcu"]
    if mcu and mcu not in pos:
        mcu_x = _snap5(bx1 + bw * 0.50)
        mcu_y = _snap5(by1 + bh * 0.48)
        best_mcu_ang = comps[mcu].angle
        best_mcu_cost = float("inf")
        for cand_a in (0.0, 90.0, 180.0, 270.0):
            wp = _world_pads(comps[mcu], mcu_x, mcu_y, cand_a)
            cost_a = 0.0
            for px, py, _, _, pn, _ in wp:
                if not pn or _is_global_rail(pn):
                    continue
                # Weight high-speed differential/bus pins higher (CSI/USB/SDIO/SD/I2S)
                w_net = 3.0 if re.search(r"^(CSI_|USB_|SDIO_|SD_|I2S_)", pn, re.IGNORECASE) else 1.0
                for peer in net_refs.get(pn, set()):
                    if peer != mcu and peer in pos:
                        cost_a += w_net * (abs(px - pos[peer][0]) + abs(py - pos[peer][1]))
            if cost_a < best_mcu_cost:
                best_mcu_cost = cost_a
                best_mcu_ang = cand_a

        _dock(mcu, mcu_x, mcu_y, best_mcu_ang, margin=55.0)
    if mcu and mcu in pos:
        mb = _exact_bbox(comps[mcu], pos[mcu][0], pos[mcu][1], pos[mcu][2])
        mcu_wp = _world_pads(comps[mcu], pos[mcu][0], pos[mcu][1], pos[mcu][2])

        # A8-01 Ultra-Fine QFN Escape Moat: when MCU has >= 64 pins at <= 0.40 mm pitch (gap < 7.5 mil,
        # e.g. ESP32-P4 QFN-104), reserve >= 75 mil clear corridor outside pad tips (~125 mil to passive center)
        # so staggered fanout vias & bus breakouts are never walled off by 0603 passives parked 18 mil away!
        mcu_min_gap = 999.0
        if len(comps[mcu].pads) >= 64:
            p_m_smd = [pp for pp in comps[mcu].pads if pp.layer_id in {1, 2} and not (pp.width >= 70.0 and pp.height >= 70.0)]
            for i_m, p1_m in enumerate(p_m_smd):
                for p2_m in p_m_smd[i_m + 1 :]:
                    if p1_m.net and p1_m.net == p2_m.net:
                        continue
                    g_m = math.hypot(
                        max(0.0, (p2_m.x - p2_m.width / 2.0) - (p1_m.x + p1_m.width / 2.0), (p1_m.x - p1_m.width / 2.0) - (p2_m.x + p2_m.width / 2.0)),
                        max(0.0, (p2_m.y - p2_m.height / 2.0) - (p1_m.y + p1_m.height / 2.0), (p1_m.y - p1_m.height / 2.0) - (p2_m.y + p2_m.height / 2.0)),
                    )
                    if g_m > 0.5 and g_m < mcu_min_gap:
                        mcu_min_gap = g_m
        mcu_is_ultra_fine = mcu_min_gap < 7.5
        mcu_pass_off = 195.0 if mcu_is_ultra_fine else 75.0
        mcu_pass_margin = 68.0 if mcu_is_ultra_fine else 14.0
        mcu_moat_inner = (mb[0] - 135.0, mb[1] - 135.0, mb[2] + 135.0, mb[3] + 135.0) if mcu_is_ultra_fine else None

        # 1) Hug VO1..VO4 / VCAP / VDDCR internal LDO caps & CSI_REXT/DSI_REXT resistors near their exact MCU pads
        #    while preserving full QFN fanout escape clearance!
        vcap_re = re.compile(r"^(VCAP|VDDCR|VDD_?CORE|VDD3P3_CPU|VO[1-4]|VDD_?(?:1V8_?)?PSRAM)$", re.IGNORECASE)
        for px, py, _, _, pn, _ in mcu_wp:
            if not pn or not vcap_re.search(pn):
                continue
            for vcap_ref in sorted(net_refs.get(pn, set()), key=_ref_sort_key):
                if vcap_ref == mcu or vcap_ref in pos or not vcap_ref.upper().startswith("C") or len(comps[vcap_ref].pads) != 2:
                    continue
                dx_v, dy_v = px - pos[mcu][0], py - pos[mcu][1]
                if abs(dx_v) >= abs(dy_v):
                    _dock(vcap_ref, mb[2] + mcu_pass_off if dx_v >= 0 else mb[0] - mcu_pass_off, py, 0.0, margin=mcu_pass_margin, avoid_rect=mcu_moat_inner)
                else:
                    _dock(vcap_ref, px, mb[3] + mcu_pass_off if dy_v >= 0 else mb[1] - mcu_pass_off, 90.0, margin=mcu_pass_margin, avoid_rect=mcu_moat_inner)

        for r_rext in arch.get("rext_resistors") or []:
            if r_rext in pos or r_rext not in comps:
                continue
            rnets = {p.net for p in comps[r_rext].pads if p.net and not _is_global_rail(p.net)}
            r_pts = [(px, py) for px, py, _, _, pn, _ in mcu_wp if pn in rnets]
            if r_pts:
                rx0, ry0 = r_pts[0]
                dx_r, dy_r = rx0 - pos[mcu][0], ry0 - pos[mcu][1]
                if abs(dx_r) >= abs(dy_r):
                    _dock(r_rext, mb[2] + mcu_pass_off if dx_r >= 0 else mb[0] - mcu_pass_off, ry0, 0.0, margin=mcu_pass_margin, avoid_rect=mcu_moat_inner)
                else:
                    _dock(r_rext, rx0, mb[3] + mcu_pass_off if dy_r >= 0 else mb[1] - mcu_pass_off, 90.0, margin=mcu_pass_margin, avoid_rect=mcu_moat_inner)

        # 2) Hug Main SoC 40MHz Crystal (`X1`) + BOTH C0G load caps (`C15/C16`) directly on XTAL pins (`<= 6mm`!)
        mcu_sig_nets = {p.net for p in comps[mcu].pads if p.net and not _is_global_rail(p.net)}
        mcu_xtals = [
            d for d in sorted(comps, key=_ref_sort_key)
            if d not in pos and d.upper().startswith(("X", "Y"))
            and any(p.net in mcu_sig_nets for p in comps[d].pads)
        ]
        for xref in mcu_xtals:
            x_nets = {p.net for p in comps[xref].pads if p.net and not _is_global_rail(p.net)}
            x_pts = [(px, py) for px, py, _, _, pn, _ in mcu_wp if pn in x_nets]
            if not x_pts:
                continue
            xcx, xcy = sum(p[0] for p in x_pts) / len(x_pts), sum(p[1] for p in x_pts) / len(x_pts)
            dx_x, dy_x = xcx - pos[mcu][0], xcy - pos[mcu][1]
            xb0 = _exact_bbox(comps[xref], 0.0, 0.0, 0.0)
            if abs(dx_x) >= abs(dy_x):
                tx_x = mb[2] + 115.0 + (xb0[2] - xb0[0]) / 2.0 if dx_x >= 0 else mb[0] - 115.0 - (xb0[2] - xb0[0]) / 2.0
                ty_x = xcy
                out_dir = (1.0 if dx_x >= 0 else -1.0, 0.0)
            else:
                tx_x = xcx
                ty_x = mb[3] + 115.0 + (xb0[3] - xb0[1]) / 2.0 if dy_x >= 0 else mb[1] - 115.0 - (xb0[3] - xb0[1]) / 2.0
                out_dir = (0.0, 1.0 if dy_x >= 0 else -1.0)
            _dock(xref, tx_x, ty_x, 0.0, margin=22.0)
            xb_w = _exact_bbox(comps[xref], pos[xref][0], pos[xref][1], pos[xref][2])
            load_caps = [
                cref for cref in sorted({r for xn in x_nets for r in net_refs.get(xn, set())}, key=_ref_sort_key)
                if cref not in pos and cref != mcu and cref != xref and cref.upper().startswith("C") and len(comps[cref].pads) == 2
            ]
            for ci, cref in enumerate(load_caps[:2]):
                sgn = -1.0 if ci == 0 else 1.0
                if out_dir[0] != 0.0:
                    _dock(cref, xb_w[2] + 65.0 if out_dir[0] > 0 else xb_w[0] - 65.0, pos[xref][1] + sgn * 60.0, 0.0, margin=18.0)
                else:
                    _dock(cref, pos[xref][0] + sgn * 65.0, xb_w[3] + 65.0 if out_dir[1] > 0 else xb_w[1] - 65.0, 90.0, margin=18.0)

        # 3) Hug QSPI Flash (`W25Q128`) + its pull-ups & decoupling right outside MCU's `FLASH_*` pin edge (`<= 12mm`!)
        for href in list(arch["flash_ics"]) + list(arch["fram_ics"]):
            if href not in comps:
                continue
            hnets = {p.net for p in comps[href].pads if p.net and not _is_global_rail(p.net)}
            if href not in pos:
                h_pts = [(px, py) for px, py, _, _, pn, _ in mcu_wp if pn in hnets]
                hb0 = _exact_bbox(comps[href], 0.0, 0.0, 0.0)
                if h_pts:
                    hcx, hcy = sum(p[0] for p in h_pts) / len(h_pts), sum(p[1] for p in h_pts) / len(h_pts)
                    dx_h, dy_h = hcx - pos[mcu][0], hcy - pos[mcu][1]
                    h_ang = _orient_towards(comps[href], hnets, -dx_h, -dy_h)
                    hb_rot = _exact_bbox(comps[href], 0.0, 0.0, h_ang)
                    if abs(dx_h) >= abs(dy_h):
                        sx = mb[2] + (215.0 if mcu_is_ultra_fine else 130.0) + (hb_rot[2] - hb_rot[0]) / 2.0 if dx_h >= 0 else mb[0] - (215.0 if mcu_is_ultra_fine else 130.0) - (hb_rot[2] - hb_rot[0]) / 2.0
                        sy = hcy
                    else:
                        sx = hcx - (65.0 if mcu_is_ultra_fine else 0.0)
                        sy = mb[3] + (215.0 if mcu_is_ultra_fine else 130.0) + (hb_rot[3] - hb_rot[1]) / 2.0 if dy_h >= 0 else mb[1] - (215.0 if mcu_is_ultra_fine else 130.0) - (hb_rot[3] - hb_rot[1]) / 2.0
                    _dock(href, sx, sy, h_ang, margin=24.0)
                else:
                    _dock(href, pos[mcu][0], mb[1] - 160.0 - (hb0[3] - hb0[1]) / 2.0, 0.0, margin=24.0)
            # ALWAYS tuck Flash pull-ups cleanly on Flash's West flank & decap beside Flash VCC (even if Flash is anchored!)
            hw_box = _exact_bbox(comps[href], pos[href][0], pos[href][1], pos[href][2])
            f_pu = sorted(
                {
                    peer for n in hnets for peer in net_refs.get(n, set())
                    if peer not in pos and peer != mcu and peer != href and peer.upper().startswith("R") and len(comps[peer].pads) == 2
                },
                key=_ref_sort_key,
            )
            for fi, fr in enumerate(f_pu):
                if mcu_is_ultra_fine:
                    _dock(fr, hw_box[0] - 68.0 - (fi // 2) * 85.0, pos[href][1] + (fi % 2 - 0.5) * 70.0, 0.0, margin=18.0, avoid_rect=mcu_moat_inner)
                else:
                    _dock(fr, hw_box[0] + fi * 85.0, hw_box[3] + 75.0, 0.0, margin=16.0)
            # Tuck dedicated Flash VCC decoupling cap directly beside Flash VCC pad (`<= 4 mm`!)
            f_wp = _world_pads(comps[href], pos[href][0], pos[href][1], pos[href][2])
            vcc_p = next(
                (p for p in f_wp if p[4] and re.match(r"^(VDD_?3V3|VCC_?3V3|3V3|VDD_?1V8|VDD_FLASH)", p[4], re.IGNORECASE)),
                None,
            )
            for fci, fc in enumerate((arch.get("flash_decaps") or {}).get(href) or []):
                if fc not in pos and fc in comps:
                    if vcc_p is not None:
                        side_s = -1.0 if vcc_p[0] < pos[href][0] else 1.0
                        tx_fc = (hw_box[0] - 58.0) if side_s < 0 else (hw_box[2] + 58.0)
                        _dock(fc, tx_fc, vcc_p[1] + fci * 55.0, 90.0, margin=14.0, avoid_rect=mcu_moat_inner)
                    else:
                        _dock(fc, hw_box[2] + 58.0, pos[href][1] + fci * 55.0, 90.0, margin=14.0, avoid_rect=mcu_moat_inner)

        # 4) Organize ALL remaining MCU & board 3V3 decoupling caps into 3 RULER-STRAIGHT auto-pitched banks
        #    around U1 (South-East between Flash & Mic, East of U1, and North-East strictly clear of X1 keepout!).
        mcu_ring_caps = [c_ref for c_ref in arch.get("mcu_decaps", []) if c_ref not in pos]
        extra_rail_caps = [
            d for d in sorted(comps, key=_ref_sort_key)
            if d not in pos and d not in mcu_ring_caps and d.upper().startswith("C") and len(comps[d].pads) == 2
            and all(not p.net or _is_global_rail(p.net) for p in comps[d].pads)
        ]
        all_mcu_caps = mcu_ring_caps + extra_rail_caps
        if all_mcu_caps:
            # Put small 0603 decoupling caps closer to U1 and larger 0805/1206 bulk caps on outer rails!
            all_mcu_caps.sort(
                key=lambda r: (
                    max(_exact_bbox(comps[r], 0.0, 0.0, 0.0)[2] - _exact_bbox(comps[r], 0.0, 0.0, 0.0)[0],
                        _exact_bbox(comps[r], 0.0, 0.0, 0.0)[3] - _exact_bbox(comps[r], 0.0, 0.0, 0.0)[1]),
                    _ref_sort_key(r),
                )
            )
            n_caps = len(all_mcu_caps)
            n_se = min(10, max(4, n_caps // 3))
            n_e = min(8, max(3, (n_caps - n_se) // 2))
            se_caps = all_mcu_caps[:n_se]
            e_caps = all_mcu_caps[n_se:n_se + n_e]
            ne_caps = all_mcu_caps[n_se + n_e:]

            # Compute right edge of X1 crystal so North-East cap bank never crowds crystal keepout!
            x1_right = pos[mcu][0] + 180.0
            for xr in mcu_xtals:
                if xr in pos:
                    xrb = _exact_bbox(comps[xr], pos[xr][0], pos[xr][1], pos[xr][2])
                    x1_right = max(x1_right, xrb[2] + 150.0)

            # Bank 1 (SOUTH-EAST of U1, neatly filling the clean corridor between Flash U3 and Audio Mic!)
            cap_gx = 72.0 if mcu_is_ultra_fine else 36.0
            cap_gy = 76.0 if mcu_is_ultra_fine else 52.0
            if se_caps:
                _pack_strip_horizontal(
                    comps, pos, se_caps,
                    mb[2] + (225.0 if mcu_is_ultra_fine else 40.0), mb[1] - (115.0 if mcu_is_ultra_fine else 35.0), min(bx2 - 860.0, mb[2] + 1080.0),
                    bx1, by1, bx2, by2, gap_x=cap_gx, gap_y=cap_gy, row_dir=-1.0, margin=24.0,
                )
                locked.update(d for d in se_caps if d in pos)
            # Bank 2 (EAST of U1, aligned cleanly just East of VO1..VO4 caps with breathable 72-mil via highways!)
            if e_caps:
                _pack_strip_horizontal(
                    comps, pos, e_caps,
                    mb[2] + (280.0 if mcu_is_ultra_fine else 180.0), pos[mcu][1] + 150.0, min(bx2 - 720.0, mb[2] + 1150.0),
                    bx1, by1, bx2, by2, gap_x=cap_gx, gap_y=cap_gy, row_dir=-1.0, margin=24.0,
                )
                locked.update(d for d in e_caps if d in pos)
            # Bank 3 (NORTH-EAST of U1, ruler-straight rows strictly clear of X1 keepout & U2 SDIO pull-ups!)
            if ne_caps:
                _pack_strip_horizontal(
                    comps, pos, ne_caps,
                    max(mb[2] + (165.0 if mcu_is_ultra_fine else 20.0), x1_right + (35.0 if mcu_is_ultra_fine else 0.0)),
                    mb[3] + (205.0 if mcu_is_ultra_fine else 165.0), min(bx2 - 880.0, mb[2] + 1120.0),
                    bx1, by1, bx2, by2, gap_x=cap_gx, gap_y=cap_gy, row_dir=+1.0, margin=24.0,
                )
                locked.update(d for d in ne_caps if d in pos)

    # Sweep any remaining unclaimed tiny passives neatly into a crisp row near their connected host
    # (preserving the ultra-fine QFN escape moat around `mcu`!)
    mcu_moat_bb = None
    if mcu and mcu in pos and locals().get("mcu_is_ultra_fine"):
        mb_f = _exact_bbox(comps[mcu], pos[mcu][0], pos[mcu][1], pos[mcu][2])
        mcu_moat_bb = (mb_f[0] - 175.0, mb_f[1] - 175.0, mb_f[2] + 175.0, mb_f[3] + 175.0)
    rem_unclaimed = [d for d in sorted(comps, key=_ref_sort_key) if d not in pos]
    for d in rem_unclaimed:
        peers = [
            p for pad in comps[d].pads if pad.net and not _is_global_rail(pad.net)
            for p in net_refs.get(pad.net, set()) if p != d and p in pos
        ]
        if peers:
            tx = sum(pos[p][0] for p in peers) / len(peers)
            ty = sum(pos[p][1] for p in peers) / len(peers)
            if mcu_moat_bb is not None and mcu_moat_bb[0] < tx < mcu_moat_bb[2] and mcu_moat_bb[1] < ty < mcu_moat_bb[3]:
                # Push outside the ultra-fine MCU escape moat along the nearest perimeter edge!
                dists_m = [
                    (abs(tx - mcu_moat_bb[0]), mcu_moat_bb[0] - 20.0, ty),
                    (abs(mcu_moat_bb[2] - tx), mcu_moat_bb[2] + 20.0, ty),
                    (abs(ty - mcu_moat_bb[1]), tx, mcu_moat_bb[1] - 20.0),
                    (abs(mcu_moat_bb[3] - ty), tx, mcu_moat_bb[3] + 20.0),
                ]
                _, tx, ty = min(dists_m, key=lambda item: item[0])
            _dock(d, tx, ty, 0.0, margin=(42.0 if (mcu in peers and mcu_moat_bb is not None) else 20.0), lock=True, avoid_rect=mcu_moat_bb)
        elif mcu and mcu in pos:
            _dock(d, pos[mcu][0] + 220.0, pos[mcu][1] + 420.0, 0.0, margin=20.0, lock=True, avoid_rect=mcu_moat_bb)

    return {
        "applicable": True,
        "mode": "modern_soc_carbon",
        "placements": pos,
        "locked_refs": locked,
        "arch": arch,
        "macro_counts": {
            "usb_clusters": len(usb_list),
            "rf_coproc": 1 if rf else 0,
            "buck_stages": len(bucks),
            "audio_cluster": 1 if aud else 0,
            "mipi_cluster": 1 if mipi else 0,
            "sd_cluster": 1 if sd else 0,
            "hmi_cluster": 1 if hmi else 0,
        },
    }


def solve_carbon_hierarchical_layout(
    pcb: ParsedPcb,
    board_bbox: tuple[float, float, float, float],
    *,
    anchored: dict[str, tuple[float, float, float, int]] | None = None,
) -> dict[str, Any]:
    """Run Carbon-PCB2-grade deterministic 4-edge + multi-channel macro floorplanning.

    Automatically dispatches between:
      - Industrial PLC / HV / Opto-DI / PMOS-DO / Relay 8-zone floorplanner, and
      - Modern Bare-Chip Multi-SoC / Dual-Type-C / RF / MIPI / Audio 6-zone floorplanner (`v3.3`).
    """
    arch = discover_pcb_architecture(pcb)
    comps = pcb.components
    bx1, by1, bx2, by2 = board_bbox
    bw, bh = bx2 - bx1, by2 - by1

    # Modern Bare-Chip / Multi-SoC / Multimedia DevBoard Dispatch (`v3.3`)
    if not arch.get("is_industrial"):
        modern_domains = sum(
            bool(arch.get(k))
            for k in ("usb_clusters", "rf_coproc", "audio_cluster", "mipi_cluster", "sd_cluster", "buck_stages", "hmi_cluster")
        )
        if len(comps) >= 20 and modern_domains >= 2:
            return _solve_modern_soc_carbon_layout(pcb, board_bbox, arch, anchored=anchored)

    # Activate whenever the board has multi-module industrial structure (>= 25 parts and >= 2 functional blocks)
    domain_count = sum(
        bool(x)
        for x in (
            arch["relay_channels"],
            arch["do_channels"],
            arch["di_channels"],
            arch["power_members"],
            arch["eth_members"],
            arch["nfc_members"],
            arch["can_members"],
            arch["rs485_members"],
        )
    )
    if len(comps) < 25 or domain_count < 2:
        return {"applicable": False, "placements": {}, "locked_refs": set(), "arch": arch, "macro_counts": {}}

    pos: dict[str, tuple[float, float, float, int]] = dict(anchored or {})
    locked: set[str] = set(pos.keys())
    counts: dict[str, int] = {
        "relay_channels": len(arch["relay_channels"]),
        "do_channels": len(arch["do_channels"]),
        "di_channels": len(arch["di_channels"]),
    }

    def _mpn(d: str) -> str:
        c = comps[d]
        return f"{c.mpn} {c.value} {c.footprint_name}".upper()

    def _dock(ref: str, tx: float, ty: float, ang: float, axis: str = "spiral", margin: float = 24.0, edge_guard: float = 30.0) -> None:
        if ref in pos or ref not in comps:
            return
        pos[ref] = _place_nonoverlap_in_box(
            comps, pos, ref, tx, ty, ang, bx1, by1, bx2, by2,
            margin=margin, edge_guard=edge_guard, search_axis=axis,
        )
        locked.add(ref)

    # ------------------------------------------------------------------
    # Zone 0: 4-Corner Mechanicals (M3 holes + MARK optical fiducials)
    # ------------------------------------------------------------------
    m3_holes = [
        d for d in sorted(comps, key=_ref_sort_key)
        if d not in pos and len(comps[d].pads) <= 1 and (d.upper() in {"TP1", "TP2", "TP3", "TP4"} or re.match(r"^(M3|MH|HOLE|H)\d*$", d.upper()))
    ]
    m3_corners = [
        (bx1 + 200.0, by2 - 200.0),
        (bx2 - 200.0, by2 - 200.0),
        (bx1 + 200.0, by1 + 200.0),
        (bx2 - 200.0, by1 + 200.0),
    ]
    for i, mh in enumerate(m3_holes):
        _dock(mh, m3_corners[i % 4][0], m3_corners[i % 4][1], 0.0, edge_guard=20.0)

    fiducials = [d for d in sorted(comps, key=_ref_sort_key) if d not in pos and d.upper().startswith("MARK")]
    fid_corners = [
        (bx1 + 360.0, by2 - 140.0),
        (bx2 - 360.0, by2 - 140.0),
        (bx1 + 360.0, by1 + 140.0),
        (bx2 - (520.0 if arch["relay_channels"] else 360.0), by1 + 140.0),
    ]
    for i, fm in enumerate(fiducials):
        _dock(fm, fid_corners[i % 4][0], fid_corners[i % 4][1], 0.0, edge_guard=20.0)

    # ------------------------------------------------------------------
    # Zone 1 (Lower-Right East Edge): 220VAC Relay HV Island (1:1 Y-aligned!)
    # ------------------------------------------------------------------
    relay_chs = arch["relay_channels"]
    rly_top_y = by1 + bh * 0.12
    rly_left_x = bx2 - 1100.0
    if relay_chs:
        n_rly = len(relay_chs)
        hv_y_lo = by1 + max(280.0, bh * 0.10)
        hv_y_hi = by1 + bh * (0.48 if arch["do_channels"] else 0.72)
        pitch_rly = max(560.0, (hv_y_hi - hv_y_lo) / max(1, n_rly))
        # Ensure all relays fit comfortably vertically
        total_rly_h = (n_rly - 1) * pitch_rly
        if hv_y_lo + total_rly_h > by2 - 350.0:
            pitch_rly = max(460.0, (by2 - 350.0 - hv_y_lo) / max(1, n_rly - 1))

        relay_xs: list[float] = []
        relay_ys: list[float] = []
        for idx, ch in enumerate(relay_chs):
            ty_r = _snap5(hv_y_lo + idx * pitch_rly)
            rdes = ch["relay"]
            tdes = ch["terminal"]
            if tdes and tdes in comps:
                # Dock HV terminal cleanly flush against East edge with plug-in face pointing East!
                t_ang = _edge_connector_angle(comps[tdes], "EAST")
                tb0 = _exact_bbox(comps[tdes], 0.0, 0.0, t_ang)
                tx_t = bx2 - 40.0 - tb0[2]
                _dock(tdes, tx_t, ty_r, t_ang, axis="y", margin=30.0, edge_guard=32.0)
                t_placed = pos[tdes]
                tb_world = _exact_bbox(comps[tdes], t_placed[0], t_placed[1], t_placed[2])
                ty_r = t_placed[1]
            else:
                tb_world = (bx2 - 80.0, ty_r - 120.0, bx2 - 40.0, ty_r + 120.0)

            # Orient relay so CONTACT (HV) pads face East (+X) and COIL (LV) pads face West (-X)
            rcomp = comps[rdes]
            r_ang = _orient_towards(rcomp, ch["hv_nets"], +1.0, 0.0, allowed_angles=(0.0, 180.0, 90.0, 270.0))
            rb0 = _exact_bbox(rcomp, 0.0, 0.0, r_ang)
            rx_r = tb_world[0] - 135.0 - rb0[2]
            _dock(rdes, rx_r, ty_r, r_ang, axis="y", margin=40.0, edge_guard=35.0)
            r_box = _exact_bbox(rcomp, pos[rdes][0], pos[rdes][1], pos[rdes][2])
            relay_xs.append(r_box[0])
            relay_ys.append(pos[rdes][1])
            rly_top_y = max(rly_top_y, r_box[3])

            # Tuck relay LED / coil resistors cleanly just West of the relay coil (past HV moat)
            led_x = r_box[0] - 180.0
            for li, lref in enumerate(ch["leds"]):
                _dock(lref, led_x, ty_r + (li - (len(ch["leds"]) - 1) / 2.0) * 90.0, 0.0, margin=18.0)

        rly_left_x = min(relay_xs) - 240.0 if relay_xs else bx2 - 1200.0
        # Stack ULN2003 coil driver(s) in ONE clean vertical column immediately West of the relay coils!
        rly_drvs = arch["relay_drivers"]
        drv_x = rly_left_x - 160.0
        if rly_drvs:
            cy_mid = sum(relay_ys) / len(relay_ys)
            n_drv = len(rly_drvs)
            drv_pitch = 380.0
            for di, drv in enumerate(rly_drvs):
                dy_drv = cy_mid + (di - (n_drv - 1) / 2.0) * drv_pitch
                # Orient driver vertically using canonical unrotated angle=0 bbox (100% idempotent across re-runs!)
                b_drv0 = _exact_bbox(comps[drv], 0.0, 0.0, 0.0)
                drv_ang = 90.0 if (b_drv0[2] - b_drv0[0]) > (b_drv0[3] - b_drv0[1]) else 0.0
                _dock(drv, drv_x, dy_drv, drv_ang, axis="y", margin=35.0)
            rly_left_x = min(
                _exact_bbox(comps[d], pos[d][0], pos[d][1], pos[d][2])[0]
                for d in rly_drvs if d in pos
            ) - 120.0

    # ------------------------------------------------------------------
    # Zone 2 (Mid/Upper-Right): High-Side PMOS DO Matrix + Vertical Fuse/TVS Column
    # ------------------------------------------------------------------
    do_chs = arch["do_channels"]
    do_left_x = bx2 - 1600.0
    do_top_y = by2 - 550.0
    if do_chs:
        # Leave >= 260 mil HV safety gap above relays so horizontal 1.60mm milled slot fits cleanly!
        n_do = len(do_chs)
        do_y_bot = max(rly_top_y + 260.0, by1 + bh * 0.48) if relay_chs else by1 + bh * 0.25
        top_reserve = 1000.0 if arch["eth_members"] else (720.0 if n_do <= 2 and arch["power_members"] else 320.0)
        do_y_top = by2 - top_reserve
        if do_y_top < do_y_bot + 540.0:
            do_y_top = min(by2 - 240.0, do_y_bot + 720.0)

        # Dock any DO terminals on East edge above HV zone with plug-in face pointing East!
        for idx, tdes in enumerate(arch["do_terminals"]):
            ty_dt = do_y_bot + (idx + 0.5) * ((do_y_top - do_y_bot) / max(1, len(arch["do_terminals"])))
            t_ang = _edge_connector_angle(comps[tdes], "EAST")
            tb0 = _exact_bbox(comps[tdes], 0.0, 0.0, t_ang)
            _dock(tdes, bx2 - 40.0 - tb0[2], ty_dt, t_ang, axis="y", margin=30.0)

        # Right-hand vertical stack of N identical protection strips: Fuse -> TVS -> Schottky
        # Guarantee bottommost strip stays strictly >= do_y_bot + 30 mil (zero intrusion into HV barrier!)
        strip_x_right = bx2 - (500.0 if arch["do_terminals"] else 160.0)
        usable_strip_h = max(180.0, (do_y_top - 40.0) - (do_y_bot + 35.0))
        strip_pitch = min(215.0, usable_strip_h / max(1, n_do - 1)) if n_do > 1 else 0.0
        strip_left_x = strip_x_right - 460.0
        for idx, ch in enumerate(do_chs):
            sy = _snap5((do_y_top - 40.0) - idx * strip_pitch)
            sx = strip_x_right
            # Order right-to-left: out_shunts (closest to terminal) <- fuse
            ordered_prot = list(ch["out_shunts"]) + ([ch["fuse"]] if ch["fuse"] else [])
            for pref in ordered_prot:
                if pref not in comps:
                    continue
                pb0 = _exact_bbox(comps[pref], 0.0, 0.0, 0.0)
                pw = pb0[2] - pb0[0]
                _dock(pref, sx - pw / 2.0, sy, 0.0, margin=26.0)
                p_box = _exact_bbox(comps[pref], pos[pref][0], pos[pref][1], pos[pref][2])
                sx = p_box[0] - 36.0
                strip_left_x = min(strip_left_x, p_box[0])

        # Left-hand Carbon 2xN PMOS Matrix (`Q_pmos` in crisp rows/cols + `Q_npn` + gate passives tucked below!)
        cols_do = min(3, max(1, math.ceil(n_do / 2)))
        rows_do = max(1, math.ceil(n_do / cols_do))
        cell_w = 450.0
        cell_h = 560.0
        mat_x_right = strip_left_x - 130.0
        mat_x_left = max(bx1 + bw * (0.58 if n_do <= 2 else 0.48), mat_x_right - cols_do * cell_w)
        mat_y_top = max(do_y_top, do_y_bot + rows_do * cell_h)
        if mat_y_top > by2 - (640.0 if (n_do <= 2 and not arch["eth_members"] and arch["power_members"]) else 260.0):
            mat_y_top = by2 - (640.0 if (n_do <= 2 and not arch["eth_members"] and arch["power_members"]) else 260.0)
            cell_h = max(440.0, (mat_y_top - do_y_bot) / max(1, rows_do))

        for idx, ch in enumerate(do_chs):
            r_i, c_i = divmod(idx, cols_do)
            cx_cell = _snap5(mat_x_left + (c_i + 0.5) * cell_w)
            cy_cell = _snap5(mat_y_top - (r_i + 0.35) * cell_h)
            q_pmos = ch["pmos"]
            _dock(q_pmos, cx_cell, cy_cell, 0.0, margin=28.0)
            qb = _exact_bbox(comps[q_pmos], pos[q_pmos][0], pos[q_pmos][1], pos[q_pmos][2])
            do_left_x = min(do_left_x, qb[0])
            do_top_y = max(do_top_y, qb[3])

            # Tuck NPN driver + gate resistors/zener right below PMOS inside the cell with 1-via routing alleys!
            sub_y = qb[1] - 95.0
            if ch["npn"]:
                _dock(ch["npn"], cx_cell - 85.0, sub_y, 0.0, margin=26.0)
            gp_refs = ch["gate_passives"]
            for gi, gref in enumerate(gp_refs):
                gx = cx_cell - 135.0 + (gi % 3) * 135.0
                gy = sub_y - (0.0 if (gi < 2 and not ch["npn"]) else (0.0 if gi == 0 else (115.0 if gi >= 2 else 0.0)))
                if ch["npn"] and gi == 0:
                    gx = cx_cell + 85.0
                _dock(gref, gx, gy, 0.0, margin=26.0)

    # ------------------------------------------------------------------
    # Zone 3 (Top-Right North Edge): Ethernet Cluster (RJ45 + LAN8720A + 50MHz XO + ETH LDO)
    # ------------------------------------------------------------------
    eth_mems = arch["eth_members"]
    if eth_mems:
        rj45 = next((d for d in arch["eth_conns"] if re.search(r"(HR9111|RJ45)", _mpn(d))), arch["eth_conns"][0] if arch["eth_conns"] else None)
        eth_x_anchor = bx2 - 750.0
        eth_y_anchor = by2 - 580.0
        if rj45:
            # Dock RJ45 flush against Top-Right North Edge with magnetics facing South toward PHY!
            rj_ang = _orient_towards(comps[rj45], {p.net for p in comps[rj45].pads if p.net and "SHIELD" not in p.net.upper()}, 0.0, -1.0)
            rb0 = _exact_bbox(comps[rj45], 0.0, 0.0, rj_ang)
            tx_rj = bx2 - max(420.0, (rb0[2] - rb0[0]) / 2.0 + 360.0)
            ty_rj = by2 - 35.0 - rb0[3]
            _dock(rj45, tx_rj, ty_rj, rj_ang, axis="x", margin=30.0, edge_guard=32.0)
            rj_box = _exact_bbox(comps[rj45], pos[rj45][0], pos[rj45][1], pos[rj45][2])
            eth_x_anchor = rj_box[0] - 320.0
            eth_y_anchor = (rj_box[1] + rj_box[3]) / 2.0

        phy = next((d for d in eth_mems if re.search(r"(LAN8720|W5500|RTL8201)", _mpn(d))), None)
        if phy:
            # Place PHY directly West of RJ45 (Carbon PCB2 U22 <-> CN21!)
            phy_nets_rj = {p.net for p in comps[rj45].pads if p.net and not _is_global_rail(p.net)} if rj45 else set()
            phy_ang = _orient_towards(comps[phy], phy_nets_rj, +1.0, 0.0)
            _dock(phy, eth_x_anchor, eth_y_anchor, phy_ang, margin=30.0)
            phy_box = _exact_bbox(comps[phy], pos[phy][0], pos[phy][1], pos[phy][2])
        else:
            phy_box = (eth_x_anchor - 120.0, eth_y_anchor - 120.0, eth_x_anchor + 120.0, eth_y_anchor + 120.0)

        xo_eth = next((d for d in eth_mems if d.upper().startswith(("X", "Y")) or re.search(r"(50\.?0*MHZ|SG-8018)", _mpn(d))), None)
        if xo_eth:
            _dock(xo_eth, pos[phy][0] if phy else eth_x_anchor, phy_box[3] + 150.0, 0.0, margin=24.0)

        eth_ldo = next((d for d in eth_mems if d not in pos and re.search(r"(ME6217|AMS1117|TLV1117)", _mpn(d))), None)
        if eth_ldo:
            _dock(eth_ldo, phy_box[0] - 220.0, (phy_box[1] + phy_box[3]) / 2.0, 0.0, margin=24.0)

        eth_passives = [d for d in eth_mems if d not in pos]
        _pack_strip_horizontal(
            comps, pos, eth_passives,
            phy_box[0] - 280.0, phy_box[1] - 110.0, bx2 - 120.0,
            bx1, by1, bx2, by2, gap_x=32.0, gap_y=45.0, row_dir=-1.0, margin=18.0,
        )
        locked.update(d for d in eth_mems if d in pos)

    # ------------------------------------------------------------------
    # Zone 4 (Top-Left West Edge -> Right): Carbon 24V Power Corridor
    # ------------------------------------------------------------------
    pwr_mems = arch["power_members"]
    if pwr_mems:
        pwr_y = by2 - 520.0
        cn24 = next((d for d in arch["power_conns"] if d not in pos), None)
        cur_x = bx1 + 220.0
        if cn24:
            cn_ang = _edge_connector_angle(comps[cn24], "WEST")
            cb0 = _exact_bbox(comps[cn24], 0.0, 0.0, cn_ang)
            _dock(cn24, bx1 + 40.0 - cb0[0], by2 - 600.0, cn_ang, axis="y", margin=30.0, edge_guard=32.0)
            c_box = _exact_bbox(comps[cn24], pos[cn24][0], pos[cn24][1], pos[cn24][2])
            cur_x = c_box[2] + 120.0
            pwr_y = (c_box[1] + c_box[3]) / 2.0

        # Order left-to-right: Fuse -> MOV/TVS/RevDiode -> INA226+Shunt -> Buck IC + L_buck + D_catch -> LDO -> passives
        fuses = [d for d in pwr_mems if d not in pos and d.upper().startswith("F")]
        surges = [d for d in pwr_mems if d not in pos and (d.upper().startswith(("RV", "D", "TVS")) or re.search(r"(SMCJ|SMBJ|10D390|SS54|SS34)", _mpn(d)))]
        ina_ic = next((d for d in pwr_mems if d not in pos and re.search(r"(INA226|INA219)", _mpn(d))), None)
        buck_ic = next((d for d in pwr_mems if d not in pos and re.search(r"(TPS54|LM2596|MP2315|SY830|LMR14)", _mpn(d))), None)
        buck_nets_early = {p.net for p in comps[buck_ic].pads if p.net and not _is_global_rail(p.net)} if buck_ic else set()
        buck_ind = next(
            (
                d for d in pwr_mems
                if d not in pos and d.upper().startswith("L") and not d.upper().startswith("LED")
                and any(p.net in buck_nets_early for p in comps[d].pads)
            ),
            None,
        ) or next((d for d in pwr_mems if d not in pos and d.upper().startswith("L") and not d.upper().startswith("LED")), None)
        ldo_ics = [d for d in pwr_mems if d not in pos and re.search(r"(TLV1117|AMS1117|MIC29|ME6217)", _mpn(d))]

        # Place Fuse + Surge Protection chain immediately right of CN24
        for ref in fuses:
            fb0 = _exact_bbox(comps[ref], 0.0, 0.0, 0.0)
            _dock(ref, cur_x + (fb0[2] - fb0[0]) / 2.0, pwr_y + 120.0, 0.0, margin=22.0)
            cur_x = _exact_bbox(comps[ref], pos[ref][0], pos[ref][1], pos[ref][2])[2] + 60.0

        # Separate Buck catch diode from input surge diodes
        buck_nets = {p.net for p in comps[buck_ic].pads if p.net and not _is_global_rail(p.net)} if buck_ic else set()
        buck_catch = next((d for d in surges if any(p.net in buck_nets for p in comps[d].pads)), None)
        entry_surges = [d for d in surges if d != buck_catch]
        for si, sref in enumerate(entry_surges):
            sb0 = _exact_bbox(comps[sref], 0.0, 0.0, 0.0)
            _dock(sref, cur_x + (sb0[2] - sb0[0]) / 2.0, pwr_y + 120.0 - (si % 2) * 200.0, 0.0, margin=22.0)
            if si % 2 == 1 or si == len(entry_surges) - 1:
                cur_x = max(cur_x, _exact_bbox(comps[sref], pos[sref][0], pos[sref][1], pos[sref][2])[2] + 65.0)

        # INA226 + Kelvin Shunt
        if ina_ic:
            ina_nets = {p.net for p in comps[ina_ic].pads if p.net and not _is_global_rail(p.net)}
            shunt_r = next((d for d in pwr_mems if d not in pos and d.upper().startswith("R") and any(p.net in ina_nets for p in comps[d].pads)), None)
            if shunt_r:
                rb0 = _exact_bbox(comps[shunt_r], 0.0, 0.0, 0.0)
                _dock(shunt_r, cur_x + (rb0[2] - rb0[0]) / 2.0, pwr_y + 120.0, 0.0, margin=22.0)
                sh_box = _exact_bbox(comps[shunt_r], pos[shunt_r][0], pos[shunt_r][1], pos[shunt_r][2])
                _dock(ina_ic, (sh_box[0] + sh_box[2]) / 2.0, sh_box[1] - 140.0, 0.0, margin=22.0)
                cur_x = sh_box[2] + 85.0
            else:
                _dock(ina_ic, cur_x + 120.0, pwr_y, 0.0, margin=24.0)
                cur_x = _exact_bbox(comps[ina_ic], pos[ina_ic][0], pos[ina_ic][1], pos[ina_ic][2])[2] + 85.0

        # Buck TPS54360 + Shielded Inductor L1 + Catch Diode (tight power loop!)
        if buck_ic:
            bb0 = _exact_bbox(comps[buck_ic], 0.0, 0.0, 0.0)
            _dock(buck_ic, cur_x + (bb0[2] - bb0[0]) / 2.0 + 40.0, pwr_y + 40.0, 0.0, margin=26.0)
            b_box = _exact_bbox(comps[buck_ic], pos[buck_ic][0], pos[buck_ic][1], pos[buck_ic][2])
            if buck_ind:
                lb0 = _exact_bbox(comps[buck_ind], 0.0, 0.0, 0.0)
                _dock(buck_ind, b_box[2] + 85.0 + (lb0[2] - lb0[0]) / 2.0, pos[buck_ic][1] + 40.0, 0.0, margin=26.0)
                l_box = _exact_bbox(comps[buck_ind], pos[buck_ind][0], pos[buck_ind][1], pos[buck_ind][2])
                if buck_catch:
                    _dock(buck_catch, (b_box[2] + l_box[0]) / 2.0 + 40.0, l_box[1] - 135.0, 0.0, margin=22.0)
                cur_x = l_box[2] + 95.0
            else:
                cur_x = b_box[2] + 95.0

        # LDOs right after Buck output
        for ldo in ldo_ics:
            lb0 = _exact_bbox(comps[ldo], 0.0, 0.0, 0.0)
            _dock(ldo, cur_x + (lb0[2] - lb0[0]) / 2.0 + 30.0, pwr_y + 40.0, 0.0, margin=26.0)
            cur_x = _exact_bbox(comps[ldo], pos[ldo][0], pos[ldo][1], pos[ldo][2])[2] + 85.0

        # Pack remaining power passives locally beneath THEIR OWN parent stage (Entry / INA226 / Buck / LDO)
        # so Buck RT/FB/BOOT/COMP/output caps NEVER scatter 2000mil away across the board!
        pwr_rest = [d for d in pwr_mems if d not in pos]
        stage_anchors: list[tuple[str, set[str], float, float, float]] = []
        if buck_ic and buck_ic in pos:
            b_nets = {p.net for p in comps[buck_ic].pads if p.net and not _is_global_rail(p.net)}
            if buck_ind and buck_ind in pos:
                b_nets.update(p.net for p in comps[buck_ind].pads if p.net and not _is_global_rail(p.net))
            b_x0 = pos[buck_ic][0] - 200.0
            b_x1 = (pos[buck_ind][0] + 240.0) if (buck_ind and buck_ind in pos) else (pos[buck_ic][0] + 360.0)
            stage_anchors.append(("buck", b_nets, b_x0, pos[buck_ic][1] - 240.0, b_x1))
        if ina_ic and ina_ic in pos:
            i_nets = {p.net for p in comps[ina_ic].pads if p.net and not _is_global_rail(p.net)}
            stage_anchors.append(("ina", i_nets, pos[ina_ic][0] - 180.0, pos[ina_ic][1] - 210.0, pos[ina_ic][0] + 220.0))
        for ldo in ldo_ics:
            if ldo in pos:
                l_nets = {p.net for p in comps[ldo].pads if p.net}
                stage_anchors.append((f"ldo_{ldo}", l_nets, pos[ldo][0] - 180.0, pos[ldo][1] - 220.0, pos[ldo][0] + 240.0))

        buckets: dict[str, list[str]] = {name: [] for name, *_ in stage_anchors}
        buckets["entry"] = []
        for pref in pwr_rest:
            pnets = {p.net for p in comps[pref].pads if p.net}
            matched_stage: str | None = None
            # 1. Exact non-global net match to Buck or INA226 first (RT_CLK, COMP, FB, BOOT, SW, KELVIN)
            for sname, snets, *_ in stage_anchors:
                if sname.startswith("ldo_"):
                    continue
                if pnets & snets:
                    matched_stage = sname
                    break
            # 2. Rail match: 5V caps -> Buck output; 3.3V/3.8V caps -> LDO; 24V bulk caps -> Buck/Entry
            if matched_stage is None:
                if any(re.search(r"(VCC5V|5V)", n, re.IGNORECASE) for n in pnets) and "buck" in buckets:
                    matched_stage = "buck"
                elif any(re.search(r"(3V3|3V8|VDD3)", n, re.IGNORECASE) for n in pnets):
                    ldo_key = next((sname for sname, *_ in stage_anchors if sname.startswith("ldo_")), None)
                    matched_stage = ldo_key or "entry"
                else:
                    matched_stage = "entry"
            buckets[matched_stage].append(pref)

        for sname, _snets, sx0, sy0, sx1 in stage_anchors:
            if buckets[sname]:
                _pack_strip_horizontal(
                    comps, pos, buckets[sname],
                    max(bx1 + 140.0, sx0), sy0, min(bx2 - 140.0, sx1),
                    bx1, by1, bx2, by2, gap_x=42.0, gap_y=55.0, row_dir=-1.0, margin=26.0,
                )
        if buckets["entry"]:
            _pack_strip_horizontal(
                comps, pos, buckets["entry"],
                bx1 + 380.0, pwr_y - 250.0, min(bx1 + bw * 0.45, cur_x + 120.0),
                bx1, by1, bx2, by2, gap_x=42.0, gap_y=55.0, row_dir=-1.0, margin=26.0,
            )
        # Lock structural power parts (connectors, ICs, inductors, fuses, diodes) while leaving 2-pin Buck/INA
        # local passives softly placed so Step 5d datasheet proximity checks can still pin-hug if needed!
        buck_ina_soft = set(buckets.get("buck", [])) | set(buckets.get("ina", []))
        locked.update(d for d in pwr_mems if d in pos and d not in buck_ina_soft)

    # ------------------------------------------------------------------
    # Zone 5 (Mid-Left West Edge): CAN & RS485 Horizontal Field-Bus Bridges
    # ------------------------------------------------------------------
    west_y_slots = [by1 + bh * 0.56, by1 + bh * 0.38]
    for b_idx, (b_mems, b_conns, _b_kind) in enumerate((
        (arch["can_members"], arch["can_conns"], "can"),
        (arch["rs485_members"], arch["rs485_conns"], "rs485"),
    )):
        if not b_mems:
            continue
        by_bus = west_y_slots[b_idx]
        bx_cur = bx1 + 220.0
        cn_bus = b_conns[0] if b_conns else None
        if cn_bus:
            bus_ang = _edge_connector_angle(comps[cn_bus], "WEST")
            cb0 = _exact_bbox(comps[cn_bus], 0.0, 0.0, bus_ang)
            _dock(cn_bus, bx1 + 40.0 - cb0[0], by_bus, bus_ang, axis="y", margin=30.0, edge_guard=32.0)
            c_box = _exact_bbox(comps[cn_bus], pos[cn_bus][0], pos[cn_bus][1], pos[cn_bus][2])
            bx_cur = c_box[2] + 95.0
            by_bus = (c_box[1] + c_box[3]) / 2.0

        # Horizontal bridge: ESD/TVS -> Transceiver -> Isolator / B0505S (towards center MCU!)
        esds = [d for d in b_mems if d not in pos and (d.upper().startswith(("D", "TVS")) or re.search(r"(PSM712|PESD1CAN)", _mpn(d)))]
        xcvr = next((d for d in b_mems if d not in pos and re.search(r"(THVD|MAX485|SP3485|TCAN|SN65HVD|TJA10)", _mpn(d))), None)
        iso_ic = next((d for d in b_mems if d not in pos and re.search(r"(ISO77|ADUM|CA-IS)", _mpn(d))), None)
        dcdc = next((d for d in b_mems if d not in pos and re.search(r"(B0505|B0503|MORNSUN)", _mpn(d))), None)

        for eref in esds:
            eb0 = _exact_bbox(comps[eref], 0.0, 0.0, 0.0)
            _dock(eref, bx_cur + (eb0[2] - eb0[0]) / 2.0, by_bus, 0.0, margin=26.0)
            bx_cur = _exact_bbox(comps[eref], pos[eref][0], pos[eref][1], pos[eref][2])[2] + 85.0
        if xcvr:
            xb0 = _exact_bbox(comps[xcvr], 0.0, 0.0, 0.0)
            _dock(xcvr, bx_cur + (xb0[2] - xb0[0]) / 2.0, by_bus, 0.0, margin=28.0)
            bx_cur = _exact_bbox(comps[xcvr], pos[xcvr][0], pos[xcvr][1], pos[xcvr][2])[2] + 145.0
        if iso_ic:
            ib0 = _exact_bbox(comps[iso_ic], 0.0, 0.0, 0.0)
            _dock(iso_ic, bx_cur + (ib0[2] - ib0[0]) / 2.0, by_bus + 40.0, 0.0, margin=28.0)
            iso_box = _exact_bbox(comps[iso_ic], pos[iso_ic][0], pos[iso_ic][1], pos[iso_ic][2])
            if dcdc:
                db0 = _exact_bbox(comps[dcdc], 0.0, 0.0, 0.0)
                _dock(dcdc, (iso_box[0] + iso_box[2]) / 2.0, iso_box[1] - 125.0 - (db0[3] - db0[1]) / 2.0, 0.0, margin=28.0)
            bx_cur = iso_box[2] + 85.0
        elif dcdc:
            db0 = _exact_bbox(comps[dcdc], 0.0, 0.0, 0.0)
            _dock(dcdc, bx_cur + (db0[2] - db0[0]) / 2.0, by_bus, 0.0, margin=28.0)

        b_rest = [d for d in b_mems if d not in pos]
        b_rest_x0 = max(bx1 + 260.0, (pos[cn_bus][0] + 180.0) if cn_bus and cn_bus in pos else bx1 + 260.0)
        _pack_strip_horizontal(
            comps, pos, b_rest,
            b_rest_x0, by_bus - 230.0, bx1 + bw * 0.36,
            bx1, by1, bx2, by2, gap_x=44.0, gap_y=55.0, row_dir=-1.0, margin=28.0,
        )
        locked.update(d for d in b_mems if d in pos)

    # ------------------------------------------------------------------
    # Zone 6 (Lower-Left West Edge): NFC Cluster (SMA/U.FL -> Balun -> PN532 + X27M) & Analog LM358
    # ------------------------------------------------------------------
    nfc_mems = arch["nfc_members"]
    if nfc_mems:
        nfc_y = by1 + bh * 0.20
        nfc_x = bx1 + 260.0
        sma_ref = next((d for d in arch["nfc_conns"] if re.search(r"(SMA)", _mpn(d))), arch["nfc_conns"][0] if arch["nfc_conns"] else None)
        if sma_ref:
            sma_ang = _edge_connector_angle(comps[sma_ref], "WEST")
            sb0 = _exact_bbox(comps[sma_ref], 0.0, 0.0, sma_ang)
            _dock(sma_ref, bx1 + 40.0 - sb0[0], nfc_y, sma_ang, axis="y", margin=26.0, edge_guard=32.0)
            s_box = _exact_bbox(comps[sma_ref], pos[sma_ref][0], pos[sma_ref][1], pos[sma_ref][2])
            nfc_x = s_box[2] + 100.0
            nfc_y = (s_box[1] + s_box[3]) / 2.0

        # Place secondary U.FL right beside SMA if both exist
        for oc in arch["nfc_conns"]:
            if oc not in pos:
                ob0 = _exact_bbox(comps[oc], 0.0, 0.0, 0.0)
                _dock(oc, nfc_x + (ob0[2] - ob0[0]) / 2.0, nfc_y, 0.0, margin=22.0)
                nfc_x = _exact_bbox(comps[oc], pos[oc][0], pos[oc][1], pos[oc][2])[2] + 65.0

        # Balun inductors horizontally between SMA and PN532
        balun_ls = [d for d in nfc_mems if d not in pos and d.upper().startswith("L") and not d.upper().startswith("LED")]
        for bi, lref in enumerate(balun_ls):
            _dock(lref, nfc_x + (bi // 2) * 140.0 + 50.0, nfc_y + (55.0 if bi % 2 == 0 else -55.0), 0.0, margin=18.0)
        if balun_ls:
            nfc_x += max(1, (len(balun_ls) + 1) // 2) * 150.0 + 70.0

        pn532 = next((d for d in nfc_mems if d not in pos and re.search(r"(PN532|FM17550|RC522)", _mpn(d))), None)
        if pn532:
            _dock(pn532, nfc_x + 150.0, nfc_y, 0.0, margin=30.0)
            pn_box = _exact_bbox(comps[pn532], pos[pn532][0], pos[pn532][1], pos[pn532][2])
        else:
            pn_box = (nfc_x, nfc_y - 120.0, nfc_x + 240.0, nfc_y + 120.0)

        # Keep crystal & PN532_DVDD critical cap unlocked so AN2867 & Step 5d proximity tether place them directly on pins!
        nfc_crit_re = re.compile(r"(PN532_DVDD|VCAP|VDDCR)", re.IGNORECASE)
        nfc_passives = [
            d for d in nfc_mems
            if d not in pos and not d.upper().startswith(("X", "Y"))
            and not any(nfc_crit_re.search(p.net or "") for p in comps[d].pads)
        ]
        _pack_strip_horizontal(
            comps, pos, nfc_passives,
            bx1 + 360.0, pn_box[1] - 110.0, pn_box[2] + 240.0,
            bx1, by1, bx2, by2, gap_x=28.0, gap_y=40.0, row_dir=-1.0, margin=18.0,
        )
        locked.update(d for d in nfc_mems if d in pos and not any(nfc_crit_re.search(p.net or "") for p in comps[d].pads))

    if arch["analog_members"]:
        amems = arch["analog_members"]
        ax0 = bx1 + bw * 0.14
        ay0 = by1 + 260.0
        if arch["analog_conns"]:
            acn = arch["analog_conns"][0]
            acn_ang = _edge_connector_angle(comps[acn], "SOUTH")
            ab0 = _exact_bbox(comps[acn], 0.0, 0.0, acn_ang)
            _dock(acn, ax0, by1 + 40.0 - ab0[1], acn_ang, axis="x", margin=26.0, edge_guard=32.0)
            ay0 = _exact_bbox(comps[acn], pos[acn][0], pos[acn][1], pos[acn][2])[3] + 150.0
        amp = next((d for d in amems if d not in pos and len(comps[d].pads) >= 4), None)
        if amp:
            _dock(amp, ax0, ay0, 0.0, margin=24.0)
        arest = [d for d in amems if d not in pos]
        _pack_strip_horizontal(
            comps, pos, arest,
            ax0 - 140.0, ay0 + 130.0, ax0 + 420.0,
            bx1, by1, bx2, by2, gap_x=28.0, gap_y=40.0, row_dir=+1.0, margin=18.0,
        )
        locked.update(d for d in amems if d in pos)

    # ------------------------------------------------------------------
    # Zone 7 (Bottom-Center South Edge): Carbon Opto-DI Channel Array!
    # ------------------------------------------------------------------
    di_chs = arch["di_channels"]
    di_top_y = by1 + bh * 0.25
    if di_chs:
        n_di = len(di_chs)
        di_x_lo = bx1 + (bw * 0.30 if arch["nfc_members"] else (bw * 0.24 if arch["analog_members"] else bw * 0.14))
        di_x_hi = min(rly_left_x - 160.0, bx1 + bw * 0.68)
        if di_x_hi - di_x_lo < n_di * 215.0:
            di_x_lo = max(bx1 + 360.0, di_x_hi - n_di * 235.0)
        pitch_di = max(210.0, min(275.0, (di_x_hi - di_x_lo) / max(1, n_di)))
        start_di_x = _snap5(di_x_lo + 110.0)

        # Dock DI terminals flush on South Edge directly below the opto array
        di_base_y = by1 + 690.0
        if arch["di_terminals"]:
            nt = len(arch["di_terminals"])
            span_t = max(400.0, (n_di - 1) * pitch_di)
            for ti, tdes in enumerate(arch["di_terminals"]):
                tx_t = start_di_x + (ti + 0.5) * (span_t / nt)
                td_ang = _edge_connector_angle(comps[tdes], "SOUTH")
                tb0 = _exact_bbox(comps[tdes], 0.0, 0.0, td_ang)
                _dock(tdes, tx_t, by1 + 40.0 - tb0[1], td_ang, axis="x", margin=30.0, edge_guard=32.0)
                di_base_y = max(di_base_y, _exact_bbox(comps[tdes], pos[tdes][0], pos[tdes][1], pos[tdes][2])[3] + 500.0)

        # Pass 1: Place ALL EL357N optos FIRST on ONE ruler-straight horizontal baseline (`y_spread == 0.0 mil`!)
        mcu_nets = {p.net for p in comps[arch["main_mcu"]].pads if p.net} if arch["main_mcu"] else set()
        opto_boxes: dict[str, tuple[float, float, float, float]] = {}
        for idx, ch in enumerate(di_chs):
            opto = ch["opto"]
            ox = _snap5(start_di_x + idx * pitch_di)
            o_top_nets = {
                p.net for p in comps[opto].pads
                if p.net and (p.net in mcu_nets or any(p.net in {dp.net for dp in comps[tp].pads} for tp in ch["top_passives"]))
            }
            o_ang = _orient_towards(comps[opto], o_top_nets, 0.0, +1.0, allowed_angles=(0.0, 90.0, 180.0, 270.0))
            _dock(opto, ox, di_base_y, o_ang, axis="x", margin=18.0)
            ob = _exact_bbox(comps[opto], pos[opto][0], pos[opto][1], pos[opto][2])
            opto_boxes[opto] = ob
            di_top_y = max(di_top_y, ob[3] + 200.0)

        # Pass 2: Stack each channel's top & bottom passives vertically (`90°`) strictly inside its narrow column!
        for ch in di_chs:
            opto = ch["opto"]
            if opto not in opto_boxes:
                continue
            ox = pos[opto][0]
            ob = opto_boxes[opto]
            for ti, tref in enumerate(ch["top_passives"]):
                tx_p = ox + (ti - (len(ch["top_passives"]) - 1) / 2.0) * 78.0
                _dock(tref, tx_p, ob[3] + 95.0, 90.0, margin=14.0)

            bot_y = ob[1] - 95.0
            for bref in ch["bot_passives"]:
                # Rotate 90° vertical so 1206 resistors & SOD/SMA diodes form Carbon's iconic slim column strip!
                bb0 = _exact_bbox(comps[bref], 0.0, 0.0, 90.0)
                bh_p = bb0[3] - bb0[1]
                _dock(bref, ox, bot_y - bh_p / 2.0 + 45.0, 90.0, margin=16.0)
                pb_w = _exact_bbox(comps[bref], pos[bref][0], pos[bref][1], pos[bref][2])
                bot_y = pb_w[1] - 60.0

    # ------------------------------------------------------------------
    # Zone 8 (Center Core): Main MCU + Flash/FRAM + Debug Headers + Decap Halo
    # ------------------------------------------------------------------
    mcu = arch["main_mcu"]
    if mcu and mcu not in pos:
        mcu_x = _snap5(bx1 + bw * 0.43)
        mcu_y = _snap5(max(di_top_y + 420.0, by1 + bh * 0.53))
        if mcu_y > by2 - 950.0:
            mcu_y = _snap5(by1 + bh * 0.50)

        # Pick MCU rotation (0/90/180/270) minimizing total Manhattan HPWL to all already-docked peripheral islands!
        best_mcu_ang = comps[mcu].angle
        best_mcu_cost = float("inf")
        net_refs = arch["net_refs"]
        for cand_a in (0.0, 90.0, 180.0, 270.0):
            wp = _world_pads(comps[mcu], mcu_x, mcu_y, cand_a)
            cost_a = 0.0
            for px, py, _, _, pn, _ in wp:
                if not pn or _is_global_rail(pn):
                    continue
                for peer in net_refs.get(pn, set()):
                    if peer != mcu and peer in pos:
                        cost_a += abs(px - pos[peer][0]) + abs(py - pos[peer][1])
            if cost_a < best_mcu_cost:
                best_mcu_cost = cost_a
                best_mcu_ang = cand_a

        _dock(mcu, mcu_x, mcu_y, best_mcu_ang, margin=60.0)
        mb = _exact_bbox(comps[mcu], pos[mcu][0], pos[mcu][1], pos[mcu][2])
        mcu_wp = _world_pads(comps[mcu], pos[mcu][0], pos[mcu][1], pos[mcu][2])

        # Priority 1 around MCU: hug VCAP / VDDCR core regulator caps directly onto their exact MCU pins FIRST!
        vcap_re = re.compile(r"(VCAP|VDDCR|VDD_?CORE|VDD3P3_CPU)", re.IGNORECASE)
        for px, py, _, _, pn, _ in mcu_wp:
            if not pn or not vcap_re.search(pn):
                continue
            for vcap_ref in sorted(arch["net_refs"].get(pn, set()), key=_ref_sort_key):
                if vcap_ref == mcu or vcap_ref in pos or not vcap_ref.upper().startswith("C") or len(comps[vcap_ref].pads) != 2:
                    continue
                dx_v, dy_v = px - pos[mcu][0], py - pos[mcu][1]
                if abs(dx_v) >= abs(dy_v):
                    vx = mb[2] + 95.0 if dx_v >= 0 else mb[0] - 95.0
                    vy = py
                    vang = 0.0
                else:
                    vx = px
                    vy = mb[3] + 95.0 if dy_v >= 0 else mb[1] - 95.0
                    vang = 90.0
                _dock(vcap_ref, vx, vy, vang, margin=14.0)

        # Priority 2 around MCU: place MCU crystal(s) + BOTH C0G load caps directly beside OSC_IN/OSC_OUT pins
        # BEFORE Flash/FRAM/Debug/Ring caps so load caps NEVER get pushed > 250 mil away!
        mcu_sig_nets = {p.net for p in comps[mcu].pads if p.net and not _is_global_rail(p.net)}
        mcu_xtals = [
            d for d in sorted(comps, key=_ref_sort_key)
            if d not in pos and d.upper().startswith(("X", "Y"))
            and any(p.net in mcu_sig_nets for p in comps[d].pads)
        ]
        for xref in mcu_xtals:
            x_nets = {p.net for p in comps[xref].pads if p.net and not _is_global_rail(p.net)}
            x_pts = [(px, py) for px, py, _, _, pn, _ in mcu_wp if pn in x_nets]
            if not x_pts:
                continue
            xcx = sum(p[0] for p in x_pts) / len(x_pts)
            xcy = sum(p[1] for p in x_pts) / len(x_pts)
            dx_x, dy_x = xcx - pos[mcu][0], xcy - pos[mcu][1]
            xb0 = _exact_bbox(comps[xref], 0.0, 0.0, 0.0)
            xw, xh = xb0[2] - xb0[0], xb0[3] - xb0[1]
            if abs(dx_x) >= abs(dy_x):
                tx_x = mb[2] + 155.0 + xw / 2.0 if dx_x >= 0 else mb[0] - 155.0 - xw / 2.0
                ty_x = xcy
                out_dir = (1.0 if dx_x >= 0 else -1.0, 0.0)
            else:
                tx_x = xcx
                ty_x = mb[3] + 155.0 + xh / 2.0 if dy_x >= 0 else mb[1] - 155.0 - xh / 2.0
                out_dir = (0.0, 1.0 if dy_x >= 0 else -1.0)
            pos[xref] = _place_nonoverlap_in_box(comps, pos, xref, tx_x, ty_x, 0.0, bx1, by1, bx2, by2, margin=26.0)
            locked.add(xref)
            xb_w = _exact_bbox(comps[xref], pos[xref][0], pos[xref][1], pos[xref][2])
            # Place load capacitors right beside crystal on the outer side (within <= 160 mil!)
            load_caps = [
                cref for cref in sorted(
                    {r for xn in x_nets for r in arch["net_refs"].get(xn, set())},
                    key=_ref_sort_key,
                )
                if cref not in pos and cref != mcu and cref != xref and cref.upper().startswith("C") and len(comps[cref].pads) == 2
            ]
            for ci, cref in enumerate(load_caps[:2]):
                sgn = -1.0 if ci == 0 else 1.0
                if out_dir[0] != 0.0:
                    cx_c = xb_w[2] + 75.0 if out_dir[0] > 0 else xb_w[0] - 75.0
                    cy_c = pos[xref][1] + sgn * 65.0
                    c_ang = 0.0
                else:
                    cx_c = pos[xref][0] + sgn * 75.0
                    cy_c = xb_w[3] + 75.0 if out_dir[1] > 0 else xb_w[1] - 75.0
                    c_ang = 90.0
                pos[cref] = _place_nonoverlap_in_box(comps, pos, cref, cx_c, cy_c, c_ang, bx1, by1, bx2, by2, margin=22.0)
                locked.add(cref)

        def _pin_centroid_for_peer(peer_ref: str) -> tuple[float, float] | None:
            pnets = {p.net for p in comps[peer_ref].pads if p.net and not _is_global_rail(p.net)}
            pts = [(px, py) for px, py, _, _, pn, _ in mcu_wp if pn in pnets]
            if not pts:
                return None
            return (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))

        # Place W25Q Flash, MB85RC FRAM, and SWD/UART Debug Headers right beside their exact MCU pin edges!
        halo_peers = list(arch["flash_ics"]) + list(arch["fram_ics"]) + list(arch["debug_headers"])
        for href in halo_peers:
            if href in pos or href not in comps:
                continue
            pc = _pin_centroid_for_peer(href)
            hb0 = _exact_bbox(comps[href], 0.0, 0.0, 0.0)
            hw, hh = hb0[2] - hb0[0], hb0[3] - hb0[1]
            if pc:
                dx_h, dy_h = pc[0] - pos[mcu][0], pc[1] - pos[mcu][1]
                if abs(dx_h) >= abs(dy_h):
                    sx = mb[2] + 150.0 + hw / 2.0 if dx_h >= 0 else mb[0] - 150.0 - hw / 2.0
                    sy = pc[1]
                else:
                    sx = pc[0]
                    sy = mb[3] + 150.0 + hh / 2.0 if dy_h >= 0 else mb[1] - 150.0 - hh / 2.0
            else:
                sx, sy = pos[mcu][0], mb[1] - 180.0 - hh / 2.0
            _dock(href, sx, sy, 0.0, margin=26.0)

        # Ring all unclaimed MCU 3.3V/VDDA/VCAP decoupling caps cleanly around the 4 sides of the MCU!
        # (Skip any cap whose net matches VCAP so Step 5c/5d can pin-tether it directly to its exact VCAP pin.)
        mcu_ring_caps = [
            c_ref for c_ref in arch.get("mcu_decaps", [])
            if c_ref not in pos and not any(re.search(r"(VCAP|VDDCR)", p.net or "", re.IGNORECASE) for p in comps[c_ref].pads)
        ]
        if mcu_ring_caps:
            moat = 175.0
            ring_slots: list[tuple[float, float, float]] = []
            # Top & Bottom horizontal rails, then Right & Left vertical rails (kept soft-seeded, NOT hard-locked,
            # so Step 5d VCAP/crystal proximity rules can claim prime adjacent pin slots!)
            for k in range(-2, 3):
                ring_slots.append((pos[mcu][0] + k * 155.0, mb[3] + moat, 0.0))
                ring_slots.append((pos[mcu][0] + k * 155.0, mb[1] - moat, 0.0))
            for k in range(-2, 3):
                ring_slots.append((mb[2] + moat, pos[mcu][1] + k * 155.0, 90.0))
                ring_slots.append((mb[0] - moat, pos[mcu][1] + k * 155.0, 90.0))
            for ci, cref in enumerate(mcu_ring_caps):
                sx_c, sy_c, sang_c = ring_slots[ci % len(ring_slots)]
                pos[cref] = _place_nonoverlap_in_box(
                    comps, pos, cref, sx_c, sy_c, sang_c, bx1, by1, bx2, by2,
                    margin=26.0, edge_guard=30.0,
                )

    return {
        "applicable": True,
        "placements": pos,
        "locked_refs": locked,
        "arch": arch,
        "macro_counts": counts,
    }


# ---------------------------------------------------------------------------
# 4. Carbon PCB Layout Quality Scorecard (0-100) for Weak Models & CI
# ---------------------------------------------------------------------------


def score_pcb_layout(
    pcb: ParsedPcb,
    *,
    edge_overhang_allow: bool = True,
    max_overhang_mil: float = 180.0,
) -> dict[str, Any]:
    """Compute an objective 0-100 commercial & Carbon-grade PCB Layout Quality Score with actionable findings.

    Supports arbitrary non-rectangular polygon outlines (L/T/notched/filleted/circular via `point_in_polygon`),
    allows valid flush / edge-launch connector overhangs (`<= 180 mil` / `4.5 mm`) without false `L_OFFBOARD`,
    and evaluates decoupling & subsystem proximity to nearest same-net pins (not BGA center!).
    """
    arch = discover_pcb_architecture(pcb)
    comps = pcb.components
    bx1, by1, bx2, by2 = pcb.board_bbox
    bw, bh = max(1.0, bx2 - bx1), max(1.0, by2 - by1)
    outline_poly = (
        list(pcb.board_outline)
        if len(pcb.board_outline) >= 3
        else [(bx1, by1), (bx2, by1), (bx2, by2), (bx1, by2)]
    )
    findings: list[dict[str, Any]] = []
    penalties = 0

    # 1. Zero footprint overlap & polygon-aware off-board check (allowing valid <=180 mil flush edge connectors!)
    boxes = {d: _exact_bbox(c, c.x, c.y, c.angle) for d, c in comps.items()}
    offboard: list[str] = []
    flush_overhang_refs: list[str] = []
    for d, b in boxes.items():
        on_ok, is_flush, _out_d = check_component_board_containment(
            d,
            comps[d],
            b,
            outline_poly,
            pcb.board_bbox,
            edge_overhang_allow=edge_overhang_allow,
            max_overhang_mil=max_overhang_mil,
        )
        if not on_ok:
            offboard.append(d)
        elif is_flush:
            flush_overhang_refs.append(d)
    if offboard:
        penalties += min(30, 10 * len(offboard))
        findings.append({"code": "L_OFFBOARD", "severity": "error", "count": len(offboard), "items": offboard[:8]})

    # Exact physical THT-pad & footprint-embedded-via opposite-side clearance (`v3.17.2`):
    # Same-side components check full body overlap; opposite-side checks actual THT drill/pads (+16 mil)
    # AND footprint-embedded thermal vias (e.g. QFP/QFN EP vias) so opposite-side SMD pads never short to them!
    tht_pad_rects: dict[str, list[tuple[float, float, float, float]]] = {}
    for d, c in comps.items():
        t_list: list[tuple[float, float, float, float]] = []
        for p in c.pads:
            if p.layer_id == 12 or p.hole_d > 0.1:
                hw = max(p.width, p.hole_d) * 0.5 + 16.0
                hh = max(p.height, p.hole_d) * 0.5 + 16.0
                t_list.append((p.x - hw, p.y - hh, p.x + hw, p.y + hh))
        bx_c = boxes[d]
        for fv in pcb.footprint_vias:
            if bx_c[0] <= fv.x <= bx_c[2] and bx_c[1] <= fv.y <= bx_c[3]:
                vr_f = max(fv.via_d, fv.hole_d) * 0.5 + 8.0
                t_list.append((fv.x - vr_f, fv.y - vr_f, fv.x + vr_f, fv.y + vr_f))
        tht_pad_rects[d] = t_list
    overlaps = 0
    refs = sorted(comps)
    for i in range(len(refs)):
        d1 = refs[i]
        b1 = boxes[d1]
        l1 = comps[d1].layer_id
        t1 = tht_pad_rects[d1]
        for j in range(i + 1, len(refs)):
            d2 = refs[j]
            b2 = boxes[d2]
            if comps[d2].layer_id != l1:
                t2 = tht_pad_rects[d2]
                if not t1 and not t2:
                    continue
                hit = any(
                    min(tr[2], b2[2]) - max(tr[0], b2[0]) > 2.0 and min(tr[3], b2[3]) - max(tr[1], b2[1]) > 2.0
                    for tr in t1
                ) or any(
                    min(tr[2], b1[2]) - max(tr[0], b1[0]) > 2.0 and min(tr[3], b1[3]) - max(tr[1], b1[1]) > 2.0
                    for tr in t2
                )
                if hit:
                    overlaps += 1
                continue
            if min(b1[2], b2[2]) - max(b1[0], b2[0]) > 2.0 and min(b1[3], b2[3]) - max(b1[1], b2[1]) > 2.0:
                overlaps += 1
    if overlaps:
        penalties += min(35, 8 * overlaps)
        findings.append({"code": "L_OVERLAP", "severity": "error", "count": overlaps})

    # 2. Edge connector docking (external terminals within 180 mil of real polygon perimeter, including inner steps!)
    debug_set = set(arch["debug_headers"])
    ext_conns = [
        d for d, c in comps.items()
        if _is_connector_comp(d, c) and d not in debug_set and not d.upper().startswith("JP")
    ]
    undocked = []
    for cd in ext_conns:
        b = boxes[cd]
        edge_dist = 0.0 if cd in flush_overhang_refs else _bbox_dist_to_outline_edges(b, outline_poly, pcb.board_bbox)
        if edge_dist > 180.0:
            undocked.append({"ref": cd, "edge_dist_mil": round(edge_dist, 1)})
    if undocked:
        penalties += min(18, 6 * len(undocked))
        findings.append({"code": "L_CONN_NOT_ON_EDGE", "severity": "warning", "items": undocked})

    # 2b. Edge connector outward mating orientation check (prevents unpluggable backward/sideways Type-C / TF / FPC!)
    backward_conns = []
    for cd in ext_conns:
        c = comps[cd]
        mpn_u = f"{c.mpn} {c.value} {c.footprint_name}".upper()
        if not _MODERN_ASYM_CONN_RE.search(mpn_u):
            continue
        b = boxes[cd]
        min_d, near_edge = _nearest_outline_edge_cardinal(b, outline_poly, pcb.board_bbox)
        if min_d > 220.0:
            continue
        expected_ang = _edge_connector_angle(c, near_edge)
        if int(round(c.angle)) % 360 != int(round(expected_ang)) % 360:
            backward_conns.append(
                {
                    "ref": cd,
                    "edge": near_edge,
                    "actual_angle": int(round(c.angle)) % 360,
                    "expected_outward_angle": int(round(expected_ang)) % 360,
                }
            )
    if backward_conns:
        penalties += min(24, 8 * len(backward_conns))
        findings.append({"code": "L_CONN_BACKWARD", "severity": "error", "items": backward_conns})

    # 3. Critical Connector <-> Anchor IC Proximity (industrial + modern SoC/RF/USB/Audio/Flash/Buck!)
    pair_checks: list[tuple[str, str, str, float]] = []
    if arch["power_conns"]:
        buck = next((d for d in arch["power_members"] if re.search(r"(TPS54|LM2596|MP2315|SY830)", (comps[d].mpn or "").upper())), None)
        if buck:
            pair_checks.append(("24V_IN->Buck", arch["power_conns"][0], buck, 2400.0))
    if arch["eth_conns"]:
        phy = next((d for d in arch["eth_members"] if re.search(r"(LAN8720|W5500|RTL8201)", (comps[d].mpn or "").upper())), None)
        if phy:
            pair_checks.append(("RJ45->PHY", arch["eth_conns"][0], phy, 1600.0))
    if arch["can_conns"]:
        can_ic = next((d for d in arch["can_members"] if re.search(r"(TCAN|SN65HVD|TJA10)", (comps[d].mpn or "").upper())), None)
        if can_ic:
            pair_checks.append(("CN_CAN->Transceiver", arch["can_conns"][0], can_ic, 1400.0))
    if arch["rs485_conns"]:
        r_ic = next((d for d in arch["rs485_members"] if re.search(r"(THVD|MAX485|SP3485)", (comps[d].mpn or "").upper())), None)
        if r_ic:
            pair_checks.append(("CN_485->Transceiver", arch["rs485_conns"][0], r_ic, 1400.0))
    if arch["nfc_conns"]:
        nfc_ic = next((d for d in arch["nfc_members"] if re.search(r"(PN532|FM17550)", (comps[d].mpn or "").upper())), None)
        if nfc_ic:
            pair_checks.append(("ANT->NFC", arch["nfc_conns"][0], nfc_ic, 1500.0))
    for ch in arch["relay_channels"]:
        if ch["terminal"]:
            pair_checks.append((f"{ch['relay']}->{ch['terminal']}", ch["relay"], ch["terminal"], 1100.0))
    # Modern SoC / RF / USB / Audio / Flash / Buck tight-loop checks (`v3.3`)
    for ucl in arch.get("usb_clusters") or []:
        if ucl.get("esd"):
            pair_checks.append((f"{ucl['conn']}->ESD({ucl['esd']})", ucl["conn"], ucl["esd"], 630.0))  # <= 16 mm!
        if ucl.get("bridge_ic"):
            pair_checks.append((f"{ucl['conn']}->UART({ucl['bridge_ic']})", ucl["conn"], ucl["bridge_ic"], 1100.0))
    rf = arch.get("rf_coproc")
    if rf and rf.get("ic") and rf.get("ant_conn"):
        pair_checks.append((f"RF({rf['ic']})->ANT({rf['ant_conn']})", rf["ic"], rf["ant_conn"], 750.0))  # <= 19 mm!
    if rf and rf.get("ic") and rf.get("xtal"):
        pair_checks.append((f"RF({rf['ic']})->XTAL({rf['xtal']})", rf["ic"], rf["xtal"], 520.0))  # <= 13 mm!
    aud = arch.get("audio_cluster")
    if aud:
        if aud.get("codec") and aud.get("amp"):
            pair_checks.append((f"AudioCodec({aud['codec']})->Amp({aud['amp']})", aud["codec"], aud["amp"], 980.0))  # <= 25 mm!
        if aud.get("codec") and aud.get("mic"):
            pair_checks.append((f"AudioCodec({aud['codec']})->Mic({aud['mic']})", aud["codec"], aud["mic"], 980.0))
        if aud.get("amp") and aud.get("spk_conn"):
            pair_checks.append((f"AudioAmp({aud['amp']})->SPK({aud['spk_conn']})", aud["amp"], aud["spk_conn"], 650.0))
    for bst in arch.get("buck_stages") or []:
        if bst.get("inductor"):
            pair_checks.append((f"Buck({bst['ic']})->L({bst['inductor']})", bst["ic"], bst["inductor"], 480.0))  # <= 12 mm!
    if arch.get("main_mcu"):
        for fl in arch.get("flash_ics") or []:
            pair_checks.append((f"MCU->Flash({fl})", arch["main_mcu"], fl, 900.0))  # <= 23 mm!
        # Main MCU crystal proximity check: scale by actual IC half-body so large LQFP-144/176/BGA MCUs
        # with tight <= 6.6 mm edge-to-edge crystal loops aren't falsely penalized (`v3.16`)!
        mcu_ref = arch["main_mcu"]
        mcu_b = boxes[mcu_ref]
        mcu_half = 0.5 * max(mcu_b[2] - mcu_b[0], mcu_b[3] - mcu_b[1])
        mcu_sn = {p.net for p in comps[mcu_ref].pads if p.net and not _is_global_rail(p.net)}
        for xd in sorted(comps, key=_ref_sort_key):
            if xd.upper().startswith(("X", "Y")) and any(p.net in mcu_sn for p in comps[xd].pads):
                xb = boxes[xd]
                x_half = 0.5 * max(xb[2] - xb[0], xb[3] - xb[1])
                xtal_lim = round(max(520.0, mcu_half + x_half + 260.0), 1)
                pair_checks.append((f"MCU->XTAL({xd})", mcu_ref, xd, xtal_lim))

    split_pairs = []
    for label, a, b, limit in pair_checks:
        dist = math.hypot(comps[a].x - comps[b].x, comps[a].y - comps[b].y)
        # On large BGAs/SoCs (>= 400 mil), measure nearest shared-net pin distance so large package half-width
        # never falsely penalizes tightly-docked Flash/XTAL/PHY/peripherals!
        ba, bb = boxes[a], boxes[b]
        if dist > limit and max(ba[2] - ba[0], ba[3] - ba[1], bb[2] - bb[0], bb[3] - bb[1]) >= 400.0:
            shared_sig = (
                {p.net for p in comps[a].pads if p.net and not _is_global_rail(p.net)}
                & {p.net for p in comps[b].pads if p.net and not _is_global_rail(p.net)}
            )
            if shared_sig:
                pa_s = [p for p in comps[a].pads if p.net in shared_sig]
                pb_s = [p for p in comps[b].pads if p.net in shared_sig]
                if pa_s and pb_s:
                    dist = min(dist, min(math.hypot(pa.x - pb.x, pa.y - pb.y) for pa in pa_s for pb in pb_s))
        if dist > limit:
            split_pairs.append({"pair": label, "a": a, "b": b, "dist_mil": round(dist, 1), "limit_mil": limit})
    if split_pairs:
        penalties += min(24, 6 * len(split_pairs))
        findings.append({"code": "L_SPLIT_ISLAND", "severity": "warning", "items": split_pairs})

    # 4. Multi-channel array regularity (Opto-DI row alignment & Relay 1:1 Y alignment)
    if len(arch["di_channels"]) >= 3:
        di_ys = [comps[ch["opto"]].y for ch in arch["di_channels"]]
        di_span = max(di_ys) - min(di_ys)
        if di_span > 120.0:
            penalties += 8
            findings.append({"code": "L_DI_ARRAY_SCATTERED", "severity": "warning", "y_spread_mil": round(di_span, 1)})
    if len(arch["relay_channels"]) >= 2:
        max_dy_rly = max(
            (abs(comps[ch["relay"]].y - comps[ch["terminal"]].y) for ch in arch["relay_channels"] if ch["terminal"]),
            default=0.0,
        )
        if max_dy_rly > 80.0:
            penalties += 8
            findings.append({"code": "L_RELAY_TERMINAL_MISALIGNED", "severity": "warning", "max_dy_mil": round(max_dy_rly, 1)})

    # 5. HV 220VAC milled slots check
    if arch["relay_channels"] and not pcb.cutouts:
        penalties += 10
        findings.append({"code": "L_MISSING_HV_SLOTS", "severity": "warning", "relays": len(arch["relay_channels"])})

    # 6. Keepout presence + duplicate keepouts check (A8 anti-gaming hard gate)
    from .pcb_placer import discover_crystal_clusters, synthesize_emc_keepouts_and_slots

    expected_regs, _expected_slots = synthesize_emc_keepouts_and_slots(pcb)
    if expected_regs and len(pcb.regions) < len(expected_regs):
        penalties += 25
        findings.append(
            {
                "code": "L_MISSING_KEEPOUTS",
                "severity": "error",
                "actual_regions": len(pcb.regions),
                "required_regions": len(expected_regs),
            }
        )
    non_pruned_regions = [
        r for r in pcb.regions if not str(getattr(r, "name", "") or "").upper().startswith("PRUNED_NO_POUR")
    ]
    if len(non_pruned_regions) > max(60, len(comps) // 3):
        penalties += 5
        findings.append({"code": "L_EXCESS_KEEPOUTS", "severity": "warning", "regions": len(non_pruned_regions)})

    # 7. A8 Pad-to-Pad Physical Hard Checks (Crystal loop, Buck CIN, REXT — zero gaming!)
    def _min_pad_dist_mil(ref_a: str, ref_b: str, shared_nets: set[str] | None = None) -> float:
        pa_list = [p for p in comps[ref_a].pads if (not shared_nets or p.net in shared_nets)]
        pb_list = [p for p in comps[ref_b].pads if (not shared_nets or p.net in shared_nets)]
        if not pa_list or not pb_list:
            return math.hypot(comps[ref_a].x - comps[ref_b].x, comps[ref_a].y - comps[ref_b].y)
        return min(math.hypot(a.x - b.x, a.y - b.y) for a in pa_list for b in pb_list)

    remote_clocks: list[dict[str, Any]] = []
    for cl in discover_crystal_clusters(pcb):
        if cl.get("kind") != "passive_pi_sandwich":
            continue
        xdes, pic = cl.get("xtal"), cl.get("parent_ic")
        if not xdes or not pic or xdes not in comps or pic not in comps:
            continue
        x_nets = {cl.get("net_a", ""), cl.get("net_b", "")}
        ic_nets = {cl.get("ic_net_a") or cl.get("net_a", ""), cl.get("ic_net_b") or cl.get("net_b", "")}
        ic_osc_pads = [p for p in comps[pic].pads if p.net in ic_nets]
        x_osc_pads = [p for p in comps[xdes].pads if p.net in x_nets]
        if ic_osc_pads and x_osc_pads:
            d_mil = min(math.hypot(a.x - b.x, a.y - b.y) for a in ic_osc_pads for b in x_osc_pads)
        else:
            d_mil = math.hypot(comps[pic].x - comps[xdes].x, comps[pic].y - comps[xdes].y)
        if d_mil > 520.0:
            remote_clocks.append({"xtal": xdes, "ic": pic, "pad_dist_mil": round(d_mil, 1), "limit_mil": 520.0})
    if remote_clocks:
        penalties += min(35, 25 * len(remote_clocks))
        findings.append({"code": "L_CLOCK_LOOP_REMOTE", "severity": "error", "items": remote_clocks})

    remote_cins: list[dict[str, Any]] = []
    for bst in arch.get("buck_stages") or []:
        bic = bst["ic"]
        vin_pin = str(bst.get("vin_pin") or "4")
        vin_pad = next((p for p in comps[bic].pads if str(p.num) == vin_pin and p.net), None)
        if vin_pad is None:
            continue
        vin_caps = [
            d for d, c in comps.items()
            if d.upper().startswith("C") and len(c.pads) == 2
            and any((cp.net or "").upper() == vin_pad.net.upper() for cp in c.pads)
        ]
        if not vin_caps:
            continue
        best_c = min(
            (
                (min(math.hypot(vin_pad.x - cp.x, vin_pad.y - cp.y) for cp in comps[cd].pads if (cp.net or "").upper() == vin_pad.net.upper()), cd)
                for cd in vin_caps
            ),
            key=lambda kv: kv[0],
        )
        if best_c[0] > 480.0:
            remote_cins.append({"buck": bic, "vin_net": vin_pad.net, "nearest_cap": best_c[1], "pad_dist_mil": round(best_c[0], 1), "limit_mil": 480.0})
    if remote_cins:
        penalties += min(30, 20 * len(remote_cins))
        findings.append({"code": "L_CIN_REMOTE", "severity": "error", "items": remote_cins})

    # Hard check: Buck switching node (SW -> power inductor L) must stay compact (`<= 360 mil` / `9.1 mm` pad-to-pad)
    remote_sw_inds: list[dict[str, Any]] = []
    for bst in arch.get("buck_stages") or []:
        bic = bst.get("ic")
        bind = bst.get("inductor")
        if not bic or not bind or bic not in comps or bind not in comps:
            continue
        sw_nets = {p.net for p in comps[bic].pads if p.net} & {p.net for p in comps[bind].pads if p.net}
        sw_nets = {n for n in sw_nets if not re.match(r"^(GND|AGND|PGND|DGND)$", n, re.IGNORECASE)}
        if sw_nets:
            d_sw = _min_pad_dist_mil(bic, bind, sw_nets)
            if d_sw > 360.0:
                remote_sw_inds.append({"buck": bic, "inductor": bind, "pad_dist_mil": round(d_sw, 1), "limit_mil": 360.0})
    if remote_sw_inds:
        penalties += min(35, 25 * len(remote_sw_inds))
        findings.append({"code": "L_SW_NODE_REMOTE", "severity": "error", "items": remote_sw_inds})

    remote_rexts: list[dict[str, Any]] = []
    if arch.get("main_mcu") and arch["main_mcu"] in comps:
        mcu_r = arch["main_mcu"]
        for r_rext in arch.get("rext_resistors") or []:
            if r_rext not in comps:
                continue
            rnets = {p.net for p in comps[r_rext].pads if p.net and not _is_global_rail(p.net)}
            d_r = _min_pad_dist_mil(mcu_r, r_rext, rnets)
            if d_r > 400.0:
                remote_rexts.append({"rext": r_rext, "ic": mcu_r, "pad_dist_mil": round(d_r, 1), "limit_mil": 400.0})
    if remote_rexts:
        penalties += min(30, 20 * len(remote_rexts))
        findings.append({"code": "L_REXT_REMOTE", "severity": "error", "items": remote_rexts})

    # 8. Quantitative Visual Aesthetics & Industrial Regularity Telemetry (`v3.16`, non-blocking advisory)
    from .signoff_engine import audit_silkscreen_quality

    small_passives = [
        c for d, c in comps.items()
        if len(c.pads) == 2 and d[:1].upper() in {"R", "C"} and not tht_pad_rects[d]
        and max(boxes[d][2] - boxes[d][0], boxes[d][3] - boxes[d][1]) <= 135.0
    ]
    aligned_passives = 0
    if len(small_passives) >= 2:
        by_side: dict[int, list[PcbComponent]] = {}
        for pc in small_passives:
            by_side.setdefault(pc.layer_id, []).append(pc)
        for _lid, grp in by_side.items():
            for idx_p, p1 in enumerate(grp):
                if any(
                    idx_p != idx_q and (abs(p1.x - p2.x) <= 8.0 or abs(p1.y - p2.y) <= 8.0)
                    for idx_q, p2 in enumerate(grp)
                ):
                    aligned_passives += 1
        passive_grid_pct = round(100.0 * aligned_passives / len(small_passives), 1)
        orth_orient = [int(round(pc.angle)) % 180 for pc in small_passives]
        dom_cnt = max((orth_orient.count(a) for a in set(orth_orient)), default=len(small_passives))
        passive_angle_uniformity_pct = round(100.0 * dom_cnt / len(small_passives), 1)
    else:
        passive_grid_pct = 100.0
        passive_angle_uniformity_pct = 100.0

    mid_x = 0.5 * (bx1 + bx2)
    mid_y = 0.5 * (by1 + by2)
    quad_counts = [0, 0, 0, 0]
    for c in comps.values():
        qi = (0 if c.x < mid_x else 1) + (0 if c.y < mid_y else 2)
        quad_counts[qi] += 1
    avg_q = max(1.0, sum(quad_counts) / 4.0)
    quad_balance_pct = round(max(0.0, 100.0 * (1.0 - (max(quad_counts) - min(quad_counts)) / (4.0 * avg_q))), 1)
    silk_metrics = audit_silkscreen_quality(pcb)

    # 8b. Commercial High-Density & Nearest-Pin Decoupling Telemetry (measured to nearest same-net IC pin, NOT BGA center!)
    poly_area_mil2 = abs(polygon_signed_area(outline_poly)) if len(outline_poly) >= 3 else (bw * bh)
    board_area_cm2 = round(max(0.01, poly_area_mil2 * (0.00254 * 0.00254)), 2)
    density_comps_per_cm2 = round(len(comps) / board_area_cm2, 2)
    bottom_count = sum(1 for c in comps.values() if c.layer_id == 2)
    bottom_pct = round(100.0 * bottom_count / max(1, len(comps)), 1)

    ic_pwr_pads_by_net: dict[str, list[tuple[float, float]]] = {}
    for d_ic, c_ic in comps.items():
        if len(c_ic.pads) < 4 or _is_connector_comp(d_ic, c_ic):
            continue
        for p_ic in c_ic.pads:
            if p_ic.net and not re.match(r"^(GND|AGND|PGND|DGND|VSS)$", p_ic.net, re.IGNORECASE):
                ic_pwr_pads_by_net.setdefault(p_ic.net, []).append((p_ic.x, p_ic.y))
    decap_pin_dists: list[float] = []
    for d_c, c_c in comps.items():
        if not d_c.upper().startswith("C") or len(c_c.pads) != 2:
            continue
        has_gnd = any(re.match(r"^(GND|AGND|PGND|DGND|VSS)$", p.net or "", re.IGNORECASE) for p in c_c.pads)
        if not has_gnd:
            continue
        pwr_pads_c = [p for p in c_c.pads if p.net and not re.match(r"^(GND|AGND|PGND|DGND|VSS)$", p.net, re.IGNORECASE)]
        for pp_c in pwr_pads_c:
            ic_pts = ic_pwr_pads_by_net.get(pp_c.net)
            if ic_pts:
                decap_pin_dists.append(min(math.hypot(pp_c.x - ix, pp_c.y - iy) for ix, iy in ic_pts))
                break
    decap_pin_dists.sort()
    decap_med = round(decap_pin_dists[len(decap_pin_dists) // 2], 1) if decap_pin_dists else 0.0
    decap_max = round(max(decap_pin_dists), 1) if decap_pin_dists else 0.0
    decap_close_pct = (
        round(100.0 * sum(1 for d_v in decap_pin_dists if d_v <= 300.0) / len(decap_pin_dists), 1)
        if decap_pin_dists
        else 100.0
    )

    has_hard_error = any(f.get("severity") == "error" for f in findings)
    score = max(0, 100 - penalties)
    if has_hard_error:
        grade = "NEEDS_WORK" if score >= 60 else "FAIL"
    else:
        grade = "CARBON" if score >= 92 and not offboard and overlaps == 0 else ("GOOD" if score >= 80 else ("NEEDS_WORK" if score >= 60 else "FAIL"))
    return {
        "score": score,
        "grade": grade,
        "hard_blocked": has_hard_error,
        "board_mm": [round(bw * 0.0254, 1), round(bh * 0.0254, 1)],
        "aesthetics": {
            "passive_grid_alignment_pct": passive_grid_pct,
            "passive_angle_uniformity_pct": passive_angle_uniformity_pct,
            "quadrant_balance_pct": quad_balance_pct,
            "visible_silk_count": silk_metrics["checked_designators"],
            "silk_issues": silk_metrics["total_issues"],
        },
        "commercial_metrics": {
            "board_area_cm2": board_area_cm2,
            "density_comps_per_cm2": density_comps_per_cm2,
            "bottom_pct": bottom_pct,
            "edge_flush_overhang_connectors": len(flush_overhang_refs),
            "edge_flush_overhang_refs": sorted(flush_overhang_refs),
            "decap_checked": len(decap_pin_dists),
            "decap_nearest_pin_median_mil": decap_med,
            "decap_nearest_pin_max_mil": decap_max,
            "decap_within_300mil_pct": decap_close_pct,
        },
        "overlaps": overlaps,
        "offboard": len(offboard),
        "external_connectors": len(ext_conns),
        "docked_connectors": len(ext_conns) - len(undocked),
        "hv_slots": len(pcb.cutouts),
        "keepouts": len(pcb.regions),
        "findings": findings,
    }


# ---------------------------------------------------------------------------
# 5. Automatic `datasheet-v1` BoardPlan Synthesizer for Weak Models
# ---------------------------------------------------------------------------


def synthesize_carbon_board_plan(
    pcb: ParsedPcb,
    *,
    stackup: str | None = None,
    target_bbox: tuple[float, float, float, float] | None = None,
) -> dict[str, Any]:
    """Synthesize a complete, auditable, `datasheet-v1`-compliant `BoardPlan` dict directly from `.epcb2`.

    Allows lightweight AI models (e.g. `DeepSeek-V4.1-Flash` / `Hydrogen`) to invoke Carbon-grade PCB
    layout without manually calculating `(x, y)` anchor coordinates or pin-to-pin proximity rules.
    """
    copper = {lid for lid in pcb.layers if lid in {1, 2} or 15 <= lid <= 46}
    is_6l = len(copper) >= 6
    is_4l = len(copper) >= 4
    chosen_stackup = stackup or ("JLC06161H-3313" if is_6l else ("JLC04161H-7628" if is_4l else "JLC-2L-1.6MM"))

    # Detect ultra-fine-pitch ICs (<= 0.40 mm pitch, e.g. ESP32-P4 0.35 mm QFN-104) where JLCPCB 4-layer
    # standard free capability (3.5/3.5 mil floor) cleanly supports 5.0 mil trace / 4.6 mil trace-to-trace!
    min_ic_pad_gap = 999.0
    for c_fp in pcb.components.values():
        if len(c_fp.pads) < 12:
            continue
        p_smd = [pp for pp in c_fp.pads if pp.layer_id in {1, 2} and not (pp.width >= 70.0 and pp.height >= 70.0)]
        for i_p, p1 in enumerate(p_smd):
            x1a, y1a, x1b, y1b = p1.x - p1.width / 2.0, p1.y - p1.height / 2.0, p1.x + p1.width / 2.0, p1.y + p1.height / 2.0
            for p2 in p_smd[i_p + 1 :]:
                if p1.net and p1.net == p2.net:
                    continue
                x2a, y2a, x2b, y2b = p2.x - p2.width / 2.0, p2.y - p2.height / 2.0, p2.x + p2.width / 2.0, p2.y + p2.height / 2.0
                g_e = math.hypot(max(0.0, x2a - x1b, x1a - x2b), max(0.0, y2a - y1b, y1a - y2b))
                if g_e > 0.5 and g_e < min_ic_pad_gap:
                    min_ic_pad_gap = g_e

    is_ultra_fine_4l = is_4l and min_ic_pad_gap < 7.5
    fab_source = {
        "url": "https://jlcpcb.com/capabilities/pcb-capabilities",
        "section": (
            "Standard 6-Layer 1oz Copper Capabilities"
            if is_6l
            else ("Standard 4-Layer 1oz Copper Capabilities" if is_4l else "Standard 2-Layer 1oz Copper Capabilities")
        ),
        "basis": (
            "JLCPCB 6-layer free standard capability (3.5/3.5 mil trace/space, 0.20mm/0.35mm free through-via = 8/14 mil) with 4.5 mil high-density routing margin"
            if is_6l
            else (
                "JLCPCB 4-layer 1oz free capability (3.5/3.5 mil floor) with 5.0 mil track / 4.6 mil spacing for <=0.40 mm QFN escape"
                if is_ultra_fine_4l
                else "JLCPCB 1oz manufacturing rules with 6 mil track/clearance margin"
            )
        ),
    }
    fab = {
        "min_track_mil": 4.5 if is_6l else (5.0 if is_ultra_fine_4l else (6.0 if is_4l else 8.0)),
        "copper_clearance_mil": 4.5 if is_6l else (4.6 if is_ultra_fine_4l else (6.0 if is_4l else 8.0)),
        "edge_clearance_mil": 15.0,
        "min_drill_mil": 8.0 if is_6l else 12.0,
        "min_hole_gap_mil": 10.0 if is_6l else 12.0,
        "min_annular_ring_mil": 3.0 if is_6l else 5.0,
        "source": fab_source,
    }

    plan_bbox = target_bbox if target_bbox is not None else pcb.board_bbox
    sol = solve_carbon_hierarchical_layout(pcb, plan_bbox)
    arch = sol["arch"]
    pos = sol["placements"]
    comps = pcb.components

    # Anchor key perimeter connectors, MCU, and HV relays (strictly inside board bbox with 0/90/180/270 angle!)
    bx1, by1, bx2, by2 = plan_bbox
    anchor_refs: list[str] = []
    if arch["main_mcu"] and arch["main_mcu"] in pos:
        anchor_refs.append(arch["main_mcu"])
    for key in ("power_conns", "eth_conns", "can_conns", "rs485_conns", "nfc_conns", "di_terminals", "do_terminals"):
        for r in arch.get(key) or []:
            if r in pos and r not in anchor_refs:
                anchor_refs.append(r)
    for ucl in arch.get("usb_clusters") or []:
        for r in (ucl.get("conn"), ucl.get("esd"), ucl.get("bridge_ic")):
            if r and r in pos and r not in anchor_refs:
                anchor_refs.append(r)
    if arch.get("rf_coproc"):
        for r in (arch["rf_coproc"].get("ic"), arch["rf_coproc"].get("ant_conn")):
            if r and r in pos and r not in anchor_refs:
                anchor_refs.append(r)
    if arch.get("sd_cluster") and arch["sd_cluster"].get("slot") in pos:
        anchor_refs.append(arch["sd_cluster"]["slot"])
    if arch.get("mipi_cluster") and arch["mipi_cluster"].get("fpc") in pos:
        anchor_refs.append(arch["mipi_cluster"]["fpc"])
    if arch.get("audio_cluster"):
        for r in (arch["audio_cluster"].get("spk_conn"), arch["audio_cluster"].get("amp"), arch["audio_cluster"].get("codec"), arch["audio_cluster"].get("mic")):
            if r and r in pos and r not in anchor_refs:
                anchor_refs.append(r)
    if arch.get("hmi_cluster"):
        for gh in arch["hmi_cluster"].get("gpio_hdrs") or ([arch["hmi_cluster"]["gpio_hdr"]] if arch["hmi_cluster"].get("gpio_hdr") else []):
            if gh in pos:
                anchor_refs.append(gh)
    for fl in arch.get("flash_ics") or []:
        if fl in pos and fl not in anchor_refs:
            anchor_refs.append(fl)
    for ch in arch["relay_channels"]:
        for r in (ch["terminal"], ch["relay"]):
            if r and r in pos and r not in anchor_refs:
                anchor_refs.append(r)

    anchors = []
    for ref in anchor_refs:
        x, y, ang, _ = pos[ref]
        card_ang = int(round((ang % 360.0) / 90.0) * 90) % 360
        b = _exact_bbox(comps[ref], x, y, float(card_ang))
        if b[0] >= bx1 + 10.0 and b[1] >= by1 + 10.0 and b[2] <= bx2 - 10.0 and b[3] <= by2 - 10.0:
            anchors.append({"ref": ref, "x": round(x, 2), "y": round(y, 2), "angle": card_ang})

    # Auto-derive datasheet-backed pad-to-pad proximity rules (Buck SW, Crystal, VCAP, INA226, PHY)
    proximity: list[dict[str, Any]] = []
    net_refs = arch["net_refs"]
    seen_pairs: set[tuple[str, str]] = set()

    def _add_prox(moving: str, mp: str, ref: str, rp: str, dist: float, url: str, sec: str, basis: str) -> None:
        if moving == ref or (moving, ref) in seen_pairs:
            return
        seen_pairs.add((moving, ref))
        proximity.append(
            {
                "moving": f"{moving}.{mp}",
                "reference": f"{ref}.{rp}",
                "max_distance_mil": dist,
                "source": {"url": url, "section": sec, "basis": basis},
            }
        )

    for des, comp in sorted(comps.items(), key=lambda kv: _ref_sort_key(kv[0])):
        mpn_u = (comp.mpn or "").upper()
        # 1) Buck TPS54360 / SY8089 / TLV62569 -> Inductor + VIN input cap (exact regulator source!)
        if re.search(r"(TPS54|LM2596|MP2315|SY830|SY8089|TLV62569|RY9121|MT3410)", mpn_u):
            if "TLV62569" in mpn_u:
                reg_url = "https://www.ti.com/lit/ds/symlink/tlv62569.pdf"
                reg_sec = "Section 11.1 Layout Guidelines"
            elif "SY8089" in mpn_u or "SY8088" in mpn_u:
                reg_url = "https://www.silergy.com/productsview/SY8089AAAC"
                reg_sec = "PCB Layout Guide"
            else:
                reg_url = "https://www.ti.com/lit/ds/symlink/tps54360.pdf"
                reg_sec = "Section 10.1 Layout Guidelines"
            for p in comp.pads:
                if not p.net or _is_global_rail(p.net):
                    continue
                for peer in sorted(net_refs.get(p.net, set()) - {des}):
                    if peer.upper().startswith("L") and not peer.upper().startswith("LED"):
                        pp = next((x.num for x in comps[peer].pads if x.net == p.net), None)
                        if pp:
                            _add_prox(
                                peer, pp, des, p.num, 450.0,
                                reg_url,
                                reg_sec,
                                "Keep SW node trace between Buck IC and shielded power inductor short to minimize EMI loop.",
                            )
            # Also bind nearest Buck VIN input cap (`CIN`) directly to VIN pin
            bst_match = next((b for b in (arch.get("buck_stages") or []) if b["ic"] == des), None)
            if bst_match and bst_match.get("in_caps") and bst_match.get("vin_rail"):
                cin0 = bst_match["in_caps"][0]
                vpin = str(bst_match.get("vin_pin") or "4")
                vrail = str(bst_match["vin_rail"])
                cp = next((x.num for x in comps[cin0].pads if (x.net or "").upper() == vrail.upper()), None)
                if cp:
                    _add_prox(
                        cin0, cp, des, vpin, 420.0,
                        reg_url,
                        reg_sec,
                        "Place high-frequency Buck input capacitor (CIN) immediately adjacent to VIN/GND pins.",
                    )
        # 2) MCU VCAP / HSE Crystal
        if des == arch["main_mcu"]:
            for p in comp.pads:
                if not p.net or _is_global_rail(p.net):
                    continue
                if re.search(r"(VCAP|VDDCR)", p.net, re.IGNORECASE):
                    for peer in sorted(net_refs.get(p.net, set()) - {des}):
                        if peer.upper().startswith("C"):
                            pp = next((x.num for x in comps[peer].pads if x.net == p.net), None)
                            if pp:
                                _add_prox(
                                    peer, pp, des, p.num, 350.0,
                                    "https://www.st.com/resource/en/application_note/an4488-getting-started-with-stm32f4xxxx-mcu-hardware-development-stmicroelectronics.pdf",
                                    "Section 2 Power Supply Decoupling",
                                    "Place VCAP core regulator capacitor immediately adjacent to MCU VCAP pin.",
                                )
                elif re.search(r"(HSE_IN|OSC_IN)", p.net, re.IGNORECASE):
                    for peer in sorted(net_refs.get(p.net, set()) - {des}):
                        if peer.upper().startswith(("X", "Y")):
                            pp = next((x.num for x in comps[peer].pads if x.net == p.net), None)
                            if pp:
                                _add_prox(
                                    peer, pp, des, p.num, 450.0,
                                    "https://www.st.com/resource/en/application_note/an2867-oscillator-design-guide-for-stm8afals-stm32-mcus-and-mpus-stmicroelectronics.pdf",
                                    "Section 7.2 PCB Layout Guidelines",
                                    "Keep high-speed crystal loop compact directly next to MCU OSC pins.",
                                )
        # 3) INA226 -> Shunt resistor
        if re.search(r"(INA226|INA219)", mpn_u):
            for p in comp.pads:
                if not p.net or _is_global_rail(p.net):
                    continue
                for peer in sorted(net_refs.get(p.net, set()) - {des}):
                    if peer.upper().startswith("R") and len(comps[peer].pads) == 2:
                        pp = next((x.num for x in comps[peer].pads if x.net == p.net), None)
                        if pp:
                            _add_prox(
                                peer, pp, des, p.num, 400.0,
                                "https://www.ti.com/lit/ds/symlink/ina226.pdf",
                                "Section 10.1 Kelvin Shunt Layout",
                                "Place current-sense shunt resistor adjacent to INA226 IN+/IN- Kelvin pins.",
                            )
                            break

    # Fallback: if no specialized IC matched, pick first signal-coupled 2-pin passive -> IC pair
    if not proximity:
        for des, comp in sorted(comps.items()):
            if len(comp.pads) == 2:
                for p in comp.pads:
                    if p.net and not _is_global_rail(p.net):
                        for peer in sorted(net_refs.get(p.net, set()) - {des}):
                            if len(comps[peer].pads) >= 4:
                                pp = next((x.num for x in comps[peer].pads if x.net == p.net), None)
                                if pp:
                                    _add_prox(
                                        des, p.num, peer, pp, 450.0,
                                        "https://jlcpcb.com/capabilities/pcb-capabilities",
                                        "General Critical Component Proximity",
                                        "Keep passive tightly coupled to its host IC pin.",
                                    )
                                    break
                    if proximity:
                        break
            if proximity:
                break

    # A5-01: Auto-populate auditable, launch-feasible `nets` rules (RF, crystals, high-current outer trunks,
    # differential pairs & SDIO buses) instead of leaving `nets: []` empty.
    from .pcb_audit import RF_NET_RE
    from .pcb_placer import discover_crystal_clusters
    from .si_pi_engine import build_stackup_design_profile
    from .specctra_dsn import GND_PLANE_SET, select_primary_4l_power_net

    all_pads_plan = [p for c in comps.values() for p in c.pads]
    primary_4l_pwr = select_primary_4l_power_net(all_pads_plan) if is_4l else None
    plane_excl_upper = set(GND_PLANE_SET)
    if primary_4l_pwr:
        plane_excl_upper.add(primary_4l_pwr.upper())

    pads_by_net_plan: dict[str, list[tuple[str, Any]]] = {}
    for des_p, comp_p in comps.items():
        for p_item in comp_p.pads:
            if p_item.net:
                pads_by_net_plan.setdefault(p_item.net, []).append((des_p, p_item))

    # Precompute physically achievable centered-launch max width for any net on this PCB
    fab_min_w = float(fab["min_track_mil"])
    fab_clr = float(fab["copper_clearance_mil"])

    def _max_launch_width(net_name: str) -> float:
        best = 999.0
        for des_m, p_m in pads_by_net_plan.get(net_name, []):
            cm = comps[des_m]
            for peer_m in cm.pads:
                if peer_m is p_m or peer_m.net == p_m.net:
                    continue
                if p_m.layer_id != peer_m.layer_id and 12 not in {p_m.layer_id, peer_m.layer_id}:
                    continue
                dx_m = max(0.0, (peer_m.x - peer_m.width / 2.0) - p_m.x, p_m.x - (peer_m.x + peer_m.width / 2.0))
                dy_m = max(0.0, (peer_m.y - peer_m.height / 2.0) - p_m.y, p_m.y - (peer_m.y + peer_m.height / 2.0))
                d_m = math.hypot(dx_m, dy_m)
                avail_m = max(0.0, 2.0 * (d_m - fab_clr))
                if avail_m < best:
                    best = avail_m
        return best

    stackup_prof = build_stackup_design_profile(chosen_stackup) if chosen_stackup else None
    rf_50_w = float((stackup_prof or {}).get("rf_50ohm_cpwg_12mil_gap", {}).get("solved_width_mil", 13.3))

    xtal_net_set: set[str] = set()
    for cl_x in discover_crystal_clusters(pcb):
        for k_xn in ("net_a", "net_b", "ic_net_a", "ic_net_b"):
            xn = cl_x.get(k_xn)
            if xn:
                xtal_net_set.add(str(xn))

    nets_rules: list[dict[str, Any]] = []
    seen_net_rules: set[str] = set()

    def _add_net_rule(
        n_name: str,
        target_w: float,
        priority: bool,
        layers: list[int],
        url: str,
        sec: str,
        basis: str,
    ) -> None:
        if n_name in seen_net_rules or n_name.upper() in plane_excl_upper:
            return
        entries = pads_by_net_plan.get(n_name, [])
        if len(entries) < 2:
            return
        if any(pm.layer_id not in {12, *layers} for _d, pm in entries):
            return
        max_w = _max_launch_width(n_name)
        if max_w < fab_min_w + 0.05:
            return
        safe_w = round(max(fab_min_w, min(target_w, math.floor((max_w - 0.5) * 2.0) / 2.0)), 2)
        if safe_w > max_w - 0.05:
            safe_w = fab_min_w
        seen_net_rules.add(n_name)
        nets_rules.append(
            {
                "name": n_name,
                "min_width_mil": safe_w,
                "priority": priority,
                "layers": layers,
                "source": {"url": url, "section": sec, "basis": basis},
            }
        )

    for net_k in sorted(pads_by_net_plan):
        nu_k = net_k.upper()
        if nu_k in plane_excl_upper:
            continue
        if RF_NET_RE.search(net_k):
            _add_net_rule(
                net_k,
                rf_50_w,
                True,
                [1],
                "https://docs.espressif.com/projects/esp-hardware-design-guidelines/en/latest/esp32c6/pcb-layout-design.html",
                "RF Layout Guidelines",
                f"50-ohm outer microstrip on {chosen_stackup} with zero signal vias and continuous L2_GND reference.",
            )
        elif net_k in xtal_net_set:
            _add_net_rule(
                net_k,
                min(6.5, fab_min_w + 1.0) if is_ultra_fine_4l else 6.0,
                True,
                [1],
                "https://www.st.com/resource/en/application_note/an2867-oscillator-design-guide-for-stm8afals-stm32-mcus-and-mpus-stmicroelectronics.pdf",
                "Section 7.2 Crystal PCB Layout",
                "Same-layer L1 crystal oscillation path with zero signal vias and pitch-safe clearance.",
            )
        elif re.match(r"^(VBUS_5V|TYPEC\d+_VBUS|VDD_3V3_SW|VDD_HP_SW|VDD24V|VPP24V|VCC5V|VDD5V|VCC3V8)$", nu_k):
            _add_net_rule(
                net_k,
                14.0,
                True,
                [1, 2],
                "https://jlcpcb.com/capabilities/pcb-capabilities",
                "1oz Copper Power Trunk Sizing",
                "High-current power trunk / Buck switching node sized above signal minimum width.",
            )
        elif re.search(r"^(USB\d*_D[PNM]|TYPEC\d+_D[PNM])$", nu_k):
            _add_net_rule(
                net_k,
                fab_min_w,
                True,
                [1, 2],
                "https://docs.espressif.com/projects/esp-hardware-design-guidelines/en/latest/esp32p4/pcb-layout-design-esp32p4.html",
                "USB High-Speed Differential Pair Layout",
                "90-ohm differential pair priority routing with continuous L2_GND return path.",
            )
        elif re.search(r"^(CSI|MIPI)_(CLK|DATA)[PN]\d*$", nu_k):
            _add_net_rule(
                net_k,
                fab_min_w,
                True,
                [1, 2],
                "https://docs.espressif.com/projects/esp-hardware-design-guidelines/en/latest/esp32p4/pcb-layout-design-esp32p4.html",
                "MIPI-CSI Differential Pair Layout",
                "100-ohm MIPI-CSI differential lane priority routing (intra-pair skew <= 10 mil target).",
            )
        elif re.search(r"^SDIO_(CLK|CMD|D[0-3])", nu_k):
            _add_net_rule(
                net_k,
                fab_min_w,
                True,
                [1, 2],
                "https://docs.espressif.com/projects/esp-hardware-design-guidelines/en/latest/esp32p4/pcb-layout-design-esp32p4.html",
                "SDIO Bus Layout Guidelines",
                "50-ohm SDIO single-ended bus priority routing over continuous L2_GND reference.",
            )

    return {
        "schema": "agent-eda-flow/board-plan/v1",
        "stackup": chosen_stackup,
        "outer_layer_gnd_pour": ("none" if is_6l else "both"),
        "fabrication": fab,
        "anchors": anchors,
        "proximity": proximity,
        "nets": nets_rules,
        "channel_arrays": [],
    }
