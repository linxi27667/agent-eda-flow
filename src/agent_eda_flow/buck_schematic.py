"""Topology of the reviewed TI TPS54360 asynchronous buck application."""

from __future__ import annotations

import re
from typing import Any

TPS54360_SOURCE = "TI SLVSBB4G Rev G, §5, §7.3.4 and §8.2 Figure 34"


def is_tps54360(mpn: Any) -> bool:
    return re.fullmatch(r"TPS54360(?:DDA(?:R|T)?)?", str(mpn).strip(), re.I) is not None


def capacitance_uf(value: Any) -> float:
    match = re.match(r"^\s*(\d+(?:\.\d+)?)\s*([unp])[fF]\b", str(value).replace("µ", "u").replace("μ", "u"), re.I)
    if not match:
        return 0.0
    return float(match[1]) * {"u": 1, "n": 1e-3, "p": 1e-6}[match[2].lower()]


def buck_topology(ref: str, parts: dict, pins: dict) -> dict[str, Any]:
    """Recognize actual populated two-terminal branches from physical pin nets."""
    regulator = pins.get(ref, {})
    boot, vin, en, rt, fb, comp, gnd, sw, ep = [str(regulator.get(str(i), "")).upper() for i in range(1, 10)]
    rows: dict[str, dict[str, str]] = {}
    for peer, part in sorted(parts.items()):
        endpoints = {pin: str(net).upper() for pin, net in pins.get(peer, {}).items()}
        if not part.get("dnp") and set(endpoints) == {"1", "2"} and len(set(endpoints.values())) == 2:
            rows[peer] = endpoints

    def between(prefix: str, a: str, b: str) -> list[str]:
        if not a or not b or a == b or {a, b} & {"NC", "DNC", "N/C"}:
            return []
        return [peer for peer, row in rows.items() if peer.upper().startswith(prefix) and set(row.values()) == {a, b}]

    def next_net(peer: str, net: str) -> str:
        return next(iter(set(rows[peer].values()) - {net}))

    inductors = [peer for peer, row in rows.items()
                 if peer.upper().startswith("L") and sw and sw in row.values()
                 and next_net(peer, sw) not in {"", "NC", "DNC", "N/C", vin, gnd, boot, en, rt, fb, comp}]
    inductor = next((peer for peer in inductors if between("R", next_net(peer, sw), fb)), None)
    if not inductor and len(inductors) == 1:
        inductor = inductors[0]
    out = next_net(inductor, sw) if inductor else ""
    comp_rc = [(r, c) for r, row in rows.items() if r.upper().startswith("R") and comp and comp in row.values()
               for c in between("C", next_net(r, comp), gnd) if next_net(r, comp) not in {vin, out, sw, fb, en, rt, boot}]

    return {
        "ref": ref, "rows": rows, "ground": gnd, "ep": ep, "vin": vin, "sw": sw, "out": out,
        "input_caps": between("C", vin, gnd), "bootstrap": between("C", boot, sw),
        "inductor": inductor, "diodes": [d for d in between("D", sw, gnd) if rows[d]["1"] == sw],
        "output_caps": between("C", out, gnd), "fb_top": between("R", out, fb), "fb_bottom": between("R", fb, gnd),
        "en_top": between("R", vin, en), "en_bottom": between("R", en, gnd), "rt_res": between("R", rt, gnd),
        "comp_rc": comp_rc, "comp_shunt": between("C", comp, gnd),
    }


def buck_block_layout(parts: dict[str, dict[str, Any]]) -> tuple[dict, dict] | None:
    """Lay out the conventional UVLO, Type-II and ceramic-output reference circuit."""
    regulators = [ref for ref, part in parts.items() if is_tps54360(part["mpn"])]
    if len(regulators) != 1:
        return None
    ref = regulators[0]
    pins = {peer: part["pins"] for peer, part in parts.items()}
    topology = buck_topology(ref, parts, pins)
    if not topology["inductor"] or any(not topology[key] for key in (
        "input_caps", "bootstrap", "diodes", "fb_top", "fb_bottom", "en_top", "en_bottom", "rt_res", "comp_rc",
    )):
        return None

    rows = topology["rows"]
    ic = pins[ref]
    placed = {ref: (0.0, 0.0, 0)}

    def put(peer: str, x: float, y: float, first_net: str, *, horizontal: bool = False) -> None:
        pin_one_first = rows[peer]["1"] == first_net.upper()
        rotation = (0 if pin_one_first else 180) if horizontal else (270 if pin_one_first else 90)
        placed[peer] = (x, y, rotation)

    for i, peer in enumerate(topology["input_caps"]):
        put(peer, -200.0 - i * 60.0, -50.0, ic["2"])
    put(topology["en_top"][0], -140.0, -50.0, ic["2"])
    put(topology["en_bottom"][0], -140.0, -140.0, ic["3"])
    put(topology["rt_res"][0], -80.0, -140.0, ic["4"])
    put(topology["bootstrap"][0], 120.0, 70.0, ic["1"], horizontal=True)
    put(topology["diodes"][0], 190.0, -40.0, ic["8"])
    put(topology["inductor"], 270.0, 20.0, ic["8"], horizontal=True)
    for i, peer in enumerate(topology["output_caps"]):
        put(peer, 340.0 + i * 60.0, -40.0, topology["out"])
    divider_x = 340.0 + len(topology["output_caps"]) * 60.0
    put(topology["fb_top"][0], divider_x, -50.0, topology["out"])
    put(topology["fb_bottom"][0], divider_x, -140.0, ic["5"])
    comp_r, comp_c = topology["comp_rc"][0]
    put(comp_r, 140.0, -110.0, ic["6"])
    comp_mid = next(net for net in rows[comp_r].values() if net != ic["6"].upper())
    put(comp_c, 140.0, -175.0, comp_mid)
    if topology["comp_shunt"]:
        put(topology["comp_shunt"][0], 210.0, -115.0, ic["6"])
    return (placed, topology) if set(placed) == set(parts) else None


def buck_block_wires(t: dict, points: dict) -> tuple[list, list, list]:
    """Connect the reference layout using the queried sheet-side symbol pin tips."""
    wires, flags, ports = [], [], []
    ref = t["ref"]
    pins = points[ref]
    origin_x, origin_y = points[ref]["1"]["cx"], points[ref]["1"]["cy"]
    ground = pins["7"]["net"]

    def tip(peer, pin):
        match = points[peer][pin]
        return match["x"], match["y"]

    def terminal(peer, net):
        pin = next(n for n, p in points[peer].items() if p["net"].upper() == net.upper())
        return tip(peer, pin)

    def branch(net, *vertices):
        wires.append((net, vertices))

    def to_bus(peer, net, y):
        x, end_y = terminal(peer, net)
        branch(net, (x, end_y), (x, y))

    def to_ground(peer):
        x, y = terminal(peer, ground)
        end = x, y - 25
        branch(ground, (x, y), end)
        flags.append((ground, end))

    def ground_bank(peers):
        if not peers:
            return
        if len(peers) == 1:
            to_ground(peers[0])
            return
        ends = sorted(terminal(peer, ground) for peer in peers)
        y = min(p[1] for p in ends) - 20
        branch(ground, (ends[0][0], y), (ends[-1][0], y))
        for peer in peers:
            to_bus(peer, ground, y)
        x = ends[0][0]
        branch(ground, (x, y), (x, y - 15))
        flags.append((ground, (x, y - 15)))

    vin, boot, sw, en, rt, fb, comp = [pins[pin]["net"] for pin in ("2", "1", "8", "3", "4", "5", "6")]
    inductor = t["inductor"]
    out = next(p["net"] for p in points[inductor].values() if p["net"].upper() == t["out"])
    top, bottom, rt_res = (t[key][0] for key in ("en_top", "en_bottom", "rt_res"))
    vin_y = tip(ref, "2")[1]
    in_left = terminal(t["input_caps"][-1], vin)[0] - 45
    branch(vin, (in_left, vin_y), tip(ref, "2"))
    for peer in [*t["input_caps"], top]:
        to_bus(peer, vin, vin_y)
    ports.append((vin, (in_left, vin_y), "IN", -1))
    ground_bank(t["input_caps"])

    en_y = origin_y - 95
    en_x = origin_x - 105
    branch(en, tip(ref, "3"), (en_x, tip(ref, "3")[1]), (en_x, en_y), (terminal(top, en)[0], en_y))
    for peer in (top, bottom):
        to_bus(peer, en, en_y)
    rtx, rty = terminal(rt_res, rt)
    branch(rt, tip(ref, "4"), (rtx, tip(ref, "4")[1]), (rtx, rty))
    ground_bank([bottom, rt_res])

    boot_cap, diode = (t[key][0] for key in ("bootstrap", "diodes"))
    bx, by = terminal(boot_cap, boot)
    p1x, p1y = tip(ref, "1")
    if p1x < origin_x:
        # Official EasyEDA SYS_LIB TPS54360DDAR has pin 1 (BOOT) on TOP-LEFT: route up around IC cleanly!
        boot_x = p1x - 15.0
        branch(boot, (p1x, p1y), (boot_x, p1y), (boot_x, by), (bx, by))
    else:
        boot_x = origin_x + 75
        branch(boot, (p1x, p1y), (boot_x, p1y), (boot_x, by), (bx, by))
    sx, sy = tip(ref, "8")
    lx, ly = terminal(inductor, sw)
    branch(sw, (sx, sy), (lx - 20, sy), (lx - 20, ly), (lx, ly))
    cap_x, cap_y = terminal(boot_cap, sw)
    boot_return_x = origin_x + 155
    branch(sw, (cap_x, cap_y), (boot_return_x, cap_y), (boot_return_x, sy))
    to_bus(diode, sw, sy)
    to_ground(diode)
    return_x = origin_x + 95
    for pin in ("7", "9"):
        p = tip(ref, pin)
        branch(ground, p, (return_x, p[1]), (return_x, origin_y + 5))
    end = origin_x + 145, origin_y - 5
    branch(ground, (return_x, origin_y + 5), (end[0], origin_y + 5), end)
    flags.append((ground, end))

    out_start = terminal(inductor, out)
    out_y = out_start[1]
    fb_top, fb_bottom = t["fb_top"][0], t["fb_bottom"][0]
    out_right = terminal(fb_top, out)[0] + 45
    branch(out, out_start, (out_right, out_y))
    for peer in [*t["output_caps"], fb_top]:
        to_bus(peer, out, out_y)
    ports.append((out, (out_right, out_y), "OUT", 1))
    ground_bank(t["output_caps"])

    start_fb = tip(ref, "5")
    fb_x, fb_low = origin_x + 85, origin_y - 235
    fb_mid_y = origin_y - 95
    divider_x, divider_y = terminal(fb_top, fb)
    branch(fb, start_fb, (fb_x, start_fb[1]), (fb_x, fb_low), (divider_x + 35, fb_low),
           (divider_x + 35, fb_mid_y), (divider_x, fb_mid_y), (divider_x, divider_y))
    to_bus(fb_bottom, fb, fb_mid_y)
    to_ground(fb_bottom)

    comp_r, comp_c = t["comp_rc"][0]
    comp_x, comp_y = terminal(comp_r, comp)
    comp_pin = tip(ref, "6")
    comp_drop_x = origin_x + 110
    comp_bus_y = origin_y - 75
    branch(comp, comp_pin, (comp_drop_x, comp_pin[1]), (comp_drop_x, comp_bus_y), (comp_x, comp_bus_y), (comp_x, comp_y))
    if t["comp_shunt"]:
        parallel = t["comp_shunt"][0]
        parallel_x, parallel_y = terminal(parallel, comp)
        branch(comp, (comp_x, comp_bus_y), (parallel_x, comp_bus_y), (parallel_x, parallel_y))
        to_ground(parallel)
    mid = next(p["net"] for p in points[comp_r].values() if p["net"] != comp)
    branch(mid, terminal(comp_r, mid), terminal(comp_c, mid))
    to_ground(comp_c)
    return wires, flags, ports
