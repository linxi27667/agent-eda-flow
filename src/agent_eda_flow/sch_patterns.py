"""Industrial-grade structured schematic circuit patterns (v3.13–v3.14).

Provides deterministic, zero-crossing, textbook-grade placement and orthogonal wiring
for common hardware engineering patterns that generic force/spine routers otherwise
tangle into spaghetti:
  1. `switch_matrix`: M x N tactile switch + anti-ghosting diode matrix with continuous
     horizontal ROW rails, left-column pull-ups, and vertical COL rails.
  2. `pot_fader_array`: Multi-channel potentiometer / slide-fader + RC filter array
     arranged in cloned industrial cells with shared top power & bottom GND rails.
  3. `key_strip`: Multi-button pull-up tactile key bar (e.g. PLAY/REC/STOP/SHIFT).
  4. `encoder_array`: Rotary encoder (EC11) + pull-up + RC debounce cloned channels.
  5. `led_array`: Addressable RGB LED (WS2812B/SK6812) 4-per-row daisy-chain matrix
     with shared power/GND rails and inline decoupling comb.
"""

from __future__ import annotations

import math
import re
from typing import Any


def _is_gnd(net: str) -> bool:
    u = str(net or "").strip().upper()
    return bool(u) and (
        u in {"GND", "AGND", "DGND", "PGND", "VSS", "GND_ISO", "GNDA", "GNDD", "SGND", "CHASSIS_GND", "EARTH", "PE"}
        or u.startswith(("GND_", "AGND_", "DGND_", "PGND_", "VSS_"))
        or u.endswith(("_GND", "_AGND", "_DGND", "_PGND"))
    )


def _is_conn(net: str) -> bool:
    u = str(net or "").strip().upper()
    return bool(u) and u not in {"NC", "N/C", "UNCONNECTED", "NO_CONNECT", "NONE", "-"}


def _is_pwr(net: str) -> bool:
    u = str(net or "").strip().upper()
    if not _is_conn(u) or _is_gnd(u):
        return False
    if re.search(r"(?:^|_)(?:SW|FB|BST|BOOT|EN|PG|STAT|CS|SCK|MOSI|MISO|TX|RX|DP|DM|DN|CC\d?|IRQ|RST|NRST|DET|MON|SENSE|ADC|DAC|PWM|IN|OUT|CLK|DATA)(?:_|$)", u):
        return False
    return bool(
        re.match(
            r"^(?:\+?\d+(?:V\d*|\.\d+V)|V(?:CC|DD|DDA|DDQ|BUS|BAT|IN|OUT|SYS|REG|REF|PP|USB|CORE|IO|AUX|MEM|ANA|DIG)|AVCC|AVDD|DVDD|PVDD|HPVDD|P\d+V\d+)",
            u,
        )
    )


def _nat_key(s: str) -> tuple[Any, ...]:
    return tuple(int(tok) if tok.isdigit() else tok.upper() for tok in re.split(r"(\d+)", str(s)))


def _snap5(v: float) -> float:
    return round(float(v) / 5.0) * 5.0


def _snap10(v: float) -> float:
    return round(float(v) / 10.0) * 10.0


def _two_pin_rows(parts: dict[str, dict[str, Any]]) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for ref, p in parts.items():
        pins = {str(k): str(v).strip() for k, v in (p.get("pins") or {}).items() if _is_conn(str(v))}
        if len(pins) == 2:
            out[ref] = pins
    return out


def _put_2p(
    placed: dict[str, tuple[float, float, int]],
    rows: dict[str, dict[str, str]],
    ref: str,
    x: float,
    y: float,
    first_net: str,
    *,
    horizontal: bool = False,
) -> None:
    """Orient a 2-pin symbol so `first_net` sits at TOP (vertical) or LEFT (horizontal)."""
    p = rows[ref]
    keys = sorted(p.keys(), key=_nat_key)
    p1_net = p[keys[0]].upper()
    f_up = first_net.upper()
    if horizontal:
        rot = 0 if p1_net == f_up else 180
    else:
        rot = 270 if p1_net == f_up else 90
    placed[ref] = (_snap10(x), _snap10(y), rot)


def _tip(points: dict[str, dict[str, Any]], ref: str, pin: str) -> tuple[float, float]:
    return float(points[ref][pin]["x"]), float(points[ref][pin]["y"])


def _term(points: dict[str, dict[str, Any]], ref: str, net: str) -> tuple[float, float]:
    nu = net.upper()
    k = next(pk for pk, pv in points[ref].items() if str(pv["net"]).upper() == nu)
    return float(points[ref][k]["x"]), float(points[ref][k]["y"])


def _terms(points: dict[str, dict[str, Any]], ref: str, net: str) -> list[tuple[float, float]]:
    nu = net.upper()
    return [(float(pv["x"]), float(pv["y"])) for pv in points[ref].values() if str(pv["net"]).upper() == nu]


def wire_usblc6_bridge(
    esd: str,
    points: dict[str, dict[str, Any]],
    wires: list[Any],
    flags: list[Any],
    *,
    gnd_drop: float = 45.0,
    pwr_rise: float = 50.0,
    gnd_bus_y: float | None = None,
) -> dict[str, float]:
    """Wire a flow-through 6-pin ESD array (USBLC6-2SC6) with clean over-top / under-bottom bridges.

    Bridging paired left/right signal pins (Pin 1 <-> Pin 6 over top, Pin 3 <-> Pin 4 under bottom)
    keeps every protected signal in ONE continuous electrical island so `link_all_islands=True`
    never emits redundant duplicate `<->` ports on both sides of the ESD IC, while exiting Pin 2
    (GND) cleanly LEFT-DOWN and Pin 5 (VBUS/VDD) cleanly RIGHT-UP with zero crossings inside the cell.
    """
    epins = list(points[esd].values())
    ecx = float(epins[0]["cx"])
    ecy = float(epins[0]["cy"])

    by_net: dict[str, list[dict[str, Any]]] = {}
    for pv in epins:
        pnet = str(pv["net"]).strip()
        if not _is_conn(pnet):
            continue
        by_net.setdefault(pnet.upper(), []).append(pv)

    # 1. Bridge any signal net that appears on BOTH left (x < ecx) and right (x > ecx) sides
    top_bridge_y: float | None = None
    bot_bridge_y: float | None = None
    bx_l_out = ecx - 55.0
    bx_r_out = ecx + 55.0
    for _nu, plist in by_net.items():
        if len(plist) < 2:
            continue
        pnet = str(plist[0]["net"]).strip()
        if _is_gnd(pnet) or _is_pwr(pnet):
            continue
        lefts = sorted([p for p in plist if float(p["x"]) < ecx], key=lambda q: float(q["x"]))
        rights = sorted([p for p in plist if float(p["x"]) >= ecx], key=lambda q: float(q["x"]))
        if not lefts or not rights:
            continue
        lx, ly = float(lefts[0]["x"]), float(lefts[0]["y"])
        rx, ry = float(rights[-1]["x"]), float(rights[-1]["y"])
        if 0.5 * (ly + ry) >= ecy:
            by = _snap5(max(ly, ry) + 30.0)
            top_bridge_y = by
        else:
            by = _snap5(min(ly, ry) - 30.0)
            bot_bridge_y = by
        bx_l = _snap5(lx - 5.0)
        bx_r = _snap5(rx + 5.0)
        bx_l_out = min(bx_l_out, bx_l)
        bx_r_out = max(bx_r_out, bx_r)
        wires.append((pnet, [(lx, ly), (bx_l, ly), (bx_l, by), (bx_r, by), (bx_r, ry), (rx, ry)]))

    # 2. GND pin (Pin 2): exit cleanly LEFT into open middle pocket (above bottom bridge at gy-40)
    gnd_x_out = ecx - 65.0
    for pv in epins:
        pnet = str(pv["net"]).strip()
        if _is_gnd(pnet):
            gx, gy = float(pv["x"]), float(pv["y"])
            gside = -1.0 if gx < ecx else 1.0
            if gnd_bus_y is None:
                ox = _snap5(gx + gside * 25.0)
                oy = _snap5(gy - 10.0)
                wires.append((pnet, [(gx, gy), (ox, gy), (ox, oy)]))
                flags.append((pnet, (ox, oy), "down"))
            else:
                ox = _snap5(gx + gside * 20.0)
                oy = float(gnd_bus_y)
                wires.append((pnet, [(gx, gy), (ox, gy), (ox, oy)]))
            gnd_x_out = ox
            break

    # 3. Power pin (Pin 5): exit cleanly RIGHT into open middle pocket (below top bridge at vy+40)
    pwr_x_out = ecx + 65.0
    for pv in epins:
        pnet = str(pv["net"]).strip()
        if _is_pwr(pnet):
            vx, vy = float(pv["x"]), float(pv["y"])
            vside = 1.0 if vx >= ecx else -1.0
            ox = _snap5(vx + vside * 25.0)
            oy = _snap5(vy + 10.0)
            wires.append((pnet, [(vx, vy), (ox, vy), (ox, oy)]))
            flags.append((pnet, (ox, oy), "up"))
            pwr_x_out = ox
            break

    return {
        "gnd_x": gnd_x_out,
        "pwr_x": pwr_x_out,
        "cx": ecx,
        "cy": ecy,
        "top_bridge_y": top_bridge_y,
        "bot_bridge_y": bot_bridge_y,
        "bx_l": bx_l_out,
        "bx_r": bx_r_out,
    }


# =============================================================================
# Pattern 1: M x N Tactile Switch Matrix (+ Optional Anti-Ghosting Diodes & Row Pullups)
# =============================================================================
def detect_switch_matrix(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    sw_refs = sorted([r for r, p in parts.items() if p["ref_prefix"] == "SW"], key=_nat_key)
    if len(sw_refs) < 4:
        return None
    rows_2p = _two_pin_rows(parts)
    if not all(r in rows_2p for r in sw_refs):
        return None
    d_refs = sorted([r for r, p in parts.items() if p["ref_prefix"] == "D"], key=_nat_key)
    r_refs = sorted([r for r, p in parts.items() if p["ref_prefix"] == "R"], key=_nat_key)
    if set(parts.keys()) != set(sw_refs) | set(d_refs) | set(r_refs):
        return None

    # Map every SW (+ optional paired series diode) to (row_net, col_net, mid_net, diode_ref)
    d_by_net: dict[str, list[str]] = {}
    for dr in d_refs:
        if dr not in rows_2p:
            return None
        for n in rows_2p[dr].values():
            d_by_net.setdefault(n.upper(), []).append(dr)

    net_sw_deg: dict[str, int] = {}
    for sr in sw_refs:
        for n in rows_2p[sr].values():
            net_sw_deg[n.upper()] = net_sw_deg.get(n.upper(), 0) + 1

    cells_raw: list[dict[str, Any]] = []
    used_diodes: set[str] = set()
    for sr in sw_refs:
        nets = list(rows_2p[sr].values())
        na, nb = nets[0], nets[1]
        if _is_gnd(na) or _is_gnd(nb) or _is_pwr(na) or _is_pwr(nb):
            return None
        # Check if one end connects exclusively to a series diode
        paired_d = None
        row_net = ""
        mid_net = ""
        col_net = ""
        for cand_mid, cand_row in ((nb, na), (na, nb)):
            ds = [d for d in d_by_net.get(cand_mid.upper(), []) if d not in used_diodes]
            if len(ds) == 1 and net_sw_deg.get(cand_mid.upper(), 0) == 1:
                paired_d = ds[0]
                mid_net = cand_mid
                row_net = cand_row
                d_nets = list(rows_2p[paired_d].values())
                col_net = d_nets[0] if d_nets[1].upper() == mid_net.upper() else d_nets[1]
                used_diodes.add(paired_d)
                break
        if paired_d is None:
            if d_refs:
                return None  # Mixed diode/non-diode matrix not handled here
            # Bare switch matrix: assign higher-freq/ROW-named net as row_net
            if "COL" in na.upper() and "ROW" in nb.upper():
                row_net, col_net = nb, na
            else:
                row_net, col_net = na, nb
        cells_raw.append({"sw": sr, "diode": paired_d, "row": row_net, "mid": mid_net, "col": col_net})

    if used_diodes != set(d_refs):
        return None

    row_nets = sorted({c["row"] for c in cells_raw}, key=_nat_key)
    col_nets = sorted({c["col"] for c in cells_raw}, key=_nat_key)
    if len(row_nets) < 2 or len(col_nets) < 2:
        return None
    # Ensure every (row, col) cell is unique
    cell_grid: dict[tuple[str, str], dict[str, Any]] = {}
    for c in cells_raw:
        key = (c["row"].upper(), c["col"].upper())
        if key in cell_grid:
            return None
        cell_grid[key] = c

    # Match optional pull-up resistors on row_nets (or col_nets)
    row_pullups: dict[str, tuple[str, str]] = {}
    for rr in r_refs:
        if rr not in rows_2p:
            return None
        rvals = list(rows_2p[rr].values())
        pwrs = [n for n in rvals if _is_pwr(n)]
        sigs = [n for n in rvals if not _is_pwr(n) and not _is_gnd(n)]
        if len(pwrs) != 1 or len(sigs) != 1:
            return None
        sig_u = sigs[0].upper()
        if sig_u not in {rn.upper() for rn in row_nets}:
            return None
        row_pullups[sig_u] = (rr, pwrs[0])

    # Crisp textbook matrix placement:
    #   dx_col = 160 mil (if paired diode) else 120 mil
    #   dy_row = 100 mil
    #   Row pull-ups cleanly placed vertically on the left column (x = -100)
    has_diodes = bool(d_refs)
    dx_col = 160.0 if has_diodes else 120.0
    dy_row = 105.0
    placed: dict[str, tuple[float, float, int]] = {}

    for r_idx, rnet in enumerate(row_nets):
        ry = -r_idx * dy_row
        pu_info = row_pullups.get(rnet.upper())
        if pu_info is not None:
            rr_ref, pwr_net = pu_info
            _put_2p(placed, rows_2p, rr_ref, -100.0, ry + 50.0, pwr_net, horizontal=False)
        for c_idx, cnet in enumerate(col_nets):
            cell = cell_grid.get((rnet.upper(), cnet.upper()))
            if cell is None:
                continue
            cx = c_idx * dx_col
            if has_diodes and cell["diode"]:
                _put_2p(placed, rows_2p, cell["sw"], cx, ry, cell["row"], horizontal=True)
                _put_2p(placed, rows_2p, cell["diode"], cx + 65.0, ry, cell["mid"], horizontal=True)
            else:
                _put_2p(placed, rows_2p, cell["sw"], cx, ry, cell["row"], horizontal=True)

    topo = {
        "kind": "switch_matrix",
        "row_nets": row_nets,
        "col_nets": col_nets,
        "cells": cells_raw,
        "row_pullups": row_pullups,
        "has_diodes": has_diodes,
    }
    return placed, topo


def wire_switch_matrix(t: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    wires, flags, ports = [], [], []
    row_nets: list[str] = t["row_nets"]
    col_nets: list[str] = t["col_nets"]
    cells: list[dict[str, Any]] = t["cells"]
    row_pullups: dict[str, tuple[str, str]] = t["row_pullups"]

    by_rc = {(c["row"].upper(), c["col"].upper()): c for c in cells}

    # Compute column X bus coordinates (strictly to the RIGHT of every diode/switch in that column!)
    col_bus_x: dict[str, float] = {}
    all_cell_ys: list[float] = []
    for cnet in col_nets:
        cu = cnet.upper()
        xs_c = []
        for rnet in row_nets:
            cell = by_rc.get((rnet.upper(), cu))
            if not cell:
                continue
            end_ref = cell["diode"] or cell["sw"]
            ex, ey = _term(points, end_ref, cnet)
            xs_c.append(ex)
            all_cell_ys.append(ey)
        col_bus_x[cu] = _snap5(max(xs_c) + 20.0) if xs_c else 0.0

    min_cell_y = min(all_cell_ys) if all_cell_ys else 0.0
    col_bot_y = _snap5(min_cell_y - 45.0)

    # 1. Horizontal ROW rails (one straight rail per row + left pullup + left << ROW OPC!)
    left_opc_x = min(
        [
            _term(points, c["sw"], c["row"])[0] - 40.0
            for c in cells
        ]
        + [
            _term(points, rr, rnet)[0] - 45.0
            for rnet_u, (rr, _pw) in row_pullups.items()
            for rnet in row_nets
            if rnet.upper() == rnet_u
        ]
    )
    left_opc_x = _snap5(left_opc_x)

    for rnet in row_nets:
        ru = rnet.upper()
        row_taps: list[tuple[float, float]] = []
        for cnet in col_nets:
            cell = by_rc.get((ru, cnet.upper()))
            if not cell:
                continue
            sx, sy = _term(points, cell["sw"], rnet)
            row_taps.append((sx, sy))
            # Direct short horizontal link SW -> Diode
            if cell["diode"]:
                smx, smy = _term(points, cell["sw"], cell["mid"])
                dmx, dmy = _term(points, cell["diode"], cell["mid"])
                wires.append((cell["mid"], [(smx, smy), (dmx, dmy)]))
        if not row_taps:
            continue
        rail_y = _snap5(row_taps[0][1] + 25.0)
        xs_rail = [left_opc_x, *(tx for tx, _ in row_taps)]
        pu_info = row_pullups.get(ru)
        if pu_info is not None:
            rr, pwr_net = pu_info
            r_tx, r_ty = _term(points, rr, pwr_net)
            r_bx, r_by = _term(points, rr, rnet)
            xs_rail.append(r_bx)
            wires.append((rnet, [(r_bx, r_by), (r_bx, rail_y)]))
            wires.append((pwr_net, [(r_tx, r_ty), (r_tx, r_ty + 15.0)]))
            flags.append((pwr_net, (r_tx, r_ty + 15.0), "up"))
        # Continuous straight horizontal row rail
        rail_x0, rail_x1 = min(xs_rail), max(xs_rail)
        wires.append((rnet, [(rail_x0, rail_y), (rail_x1, rail_y)]))
        ports.append((rnet, (left_opc_x, rail_y), "BI", -1))
        for tx, ty in row_taps:
            wires.append((rnet, [(tx, ty), (tx, rail_y)]))

    # 2. Vertical COL rails (one straight rail per column + bottom aligned COL >> OPC!)
    for c_idx, cnet in enumerate(col_nets):
        cu = cnet.upper()
        bx = col_bus_x[cu]
        col_taps: list[tuple[float, float]] = []
        for rnet in row_nets:
            cell = by_rc.get((rnet.upper(), cu))
            if not cell:
                continue
            end_ref = cell["diode"] or cell["sw"]
            ex, ey = _term(points, end_ref, cnet)
            col_taps.append((ex, ey))
            wires.append((cnet, [(ex, ey), (bx, ey)]))
        if not col_taps:
            continue
        top_y = max(ey for _, ey in col_taps)
        # Stagger bottom OPC vertically slightly only if narrow; at 160-mil pitch all sit cleanly on ONE straight bottom line!
        port_y = _snap5(col_bot_y - (c_idx % 2) * 20.0) if (len(col_nets) >= 3 and not t["has_diodes"]) else col_bot_y
        wires.append((cnet, [(bx, top_y), (bx, port_y)]))
        wires.append((cnet, [(bx, port_y), (bx + 15.0, port_y)]))
        ports.append((cnet, (bx + 15.0, port_y), "BI", 1))

    return wires, flags, ports


# =============================================================================
# Pattern 2: Multi-Channel Potentiometer / Fader + Filter Cap Cloned Array
# =============================================================================
def detect_pot_fader_array(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    pots = []
    for ref, p in sorted(parts.items(), key=lambda kv: _nat_key(kv[0])):
        pins = {str(k): str(v).strip() for k, v in (p.get("pins") or {}).items() if _is_conn(str(v))}
        if len(pins) < 3 or len(pins) > 6 or p["ref_prefix"] not in {"R", "VR", "POT", "RV"}:
            continue
        pwrs = [n for n in pins.values() if _is_pwr(n)]
        gnds = [n for n in pins.values() if _is_gnd(n)]
        sigs = [n for n in pins.values() if not _is_pwr(n) and not _is_gnd(n)]
        if len(pwrs) == 1 and len(gnds) >= 1 and len(sigs) == 1:
            pots.append((ref, pwrs[0], gnds[0], sigs[0]))
    if len(pots) < 3:
        return None
    rows_2p = _two_pin_rows(parts)
    cap_by_sig: dict[str, str] = {}
    used_caps: set[str] = set()
    for _pref, _pw, _gn, snet in pots:
        su = snet.upper()
        cs = [
            c for c in rows_2p
            if c.startswith("C") and c not in used_caps
            and any(v.upper() == su for v in rows_2p[c].values())
            and any(_is_gnd(v) for v in rows_2p[c].values())
        ]
        if len(cs) == 1:
            cap_by_sig[su] = cs[0]
            used_caps.add(cs[0])
    if set(parts.keys()) != {p[0] for p in pots} | used_caps:
        return None

    # Arrange in clean 4-column industrial grid (e.g. 4 x 2 for 8 faders!)
    cols = 4 if len(pots) >= 4 else len(pots)
    dx_cell = 185.0
    dy_row = 155.0
    placed: dict[str, tuple[float, float, int]] = {}
    for idx, (pref, _pw, _gn, snet) in enumerate(pots):
        r_i, c_i = divmod(idx, cols)
        cx = c_i * dx_cell
        cy = -r_i * dy_row
        placed[pref] = (_snap10(cx), _snap10(cy), 0)
        cap_ref = cap_by_sig.get(snet.upper())
        if cap_ref:
            _put_2p(placed, rows_2p, cap_ref, cx + 65.0, cy, snet, horizontal=False)

    topo = {
        "kind": "pot_fader_array",
        "pots": [{"ref": r, "pwr": pw, "gnd": gn, "sig": sn, "cap": cap_by_sig.get(sn.upper())} for r, pw, gn, sn in pots],
        "cols": cols,
    }
    return placed, topo


def wire_pot_fader_array(t: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    wires, flags, ports = [], [], []
    pots: list[dict[str, Any]] = t["pots"]
    cols: int = t["cols"]

    for row_start in range(0, len(pots), cols):
        row_items = pots[row_start : row_start + cols]
        pwr_net = row_items[0]["pwr"]
        gnd_net = row_items[0]["gnd"]
        # Determine clean row power rail Y (above wipers/caps) and GND rail Y (below pot/caps)
        all_ys = [
            float(pv["y"])
            for it in row_items
            for ref in ([it["ref"], it["cap"]] if it["cap"] else [it["ref"]])
            for pv in points[ref].values()
        ]
        pwr_rail_y = _snap5(max(all_ys) + 40.0)
        gnd_rail_y = _snap5(min(all_ys) - 25.0)
        pwr_xs: list[float] = []
        gnd_xs: list[float] = []

        for it in row_items:
            pref, snet, cap = it["ref"], it["sig"], it["cap"]
            # 1. Power pin -> short left elbow -> straight UP to shared row power rail
            px, py = _term(points, pref, pwr_net)
            tap_px = _snap5(px - 20.0)
            wires.append((pwr_net, [(px, py), (tap_px, py), (tap_px, pwr_rail_y)]))
            pwr_xs.append(tap_px)

            # 2. All GND pins on pot -> clean drop to shared row GND rail
            g_pts = _terms(points, pref, gnd_net)
            pcx = float(next(iter(points[pref].values()))["cx"])
            for gx, gy in g_pts:
                if gx < pcx:
                    # Left-side mounting/gnd pin: step left 10 (inside power tap at -20!) then drop
                    tx = _snap5(gx - 10.0)
                else:
                    tx = _snap5(gx + 15.0)
                wires.append((gnd_net, [(gx, gy), (tx, gy), (tx, gnd_rail_y)]))
                gnd_xs.append(tx)

            # 3. Wiper signal -> horizontal bus -> optional shunt cap top -> right >> OPC
            wx, wy = _term(points, pref, snet)
            sig_y = _snap5(wy + 15.0)
            if cap:
                ctx, cty = _term(points, cap, snet)
                cbx, cby = _term(points, cap, gnd_net)
                sig_y = _snap5(max(wy + 15.0, cty + 10.0))
                port_x = _snap5(ctx + 20.0)
                wires.append((snet, [(wx, wy), (wx, sig_y), (port_x, sig_y)]))
                wires.append((snet, [(ctx, cty), (ctx, sig_y)]))
                ports.append((snet, (port_x, sig_y), "OUT", 1))
                wires.append((gnd_net, [(cbx, cby), (cbx, gnd_rail_y)]))
                gnd_xs.append(cbx)
            else:
                port_x = _snap5(wx + 35.0)
                wires.append((snet, [(wx, wy), (wx, sig_y), (port_x, sig_y)]))
                ports.append((snet, (port_x, sig_y), "OUT", 1))

        # Shared horizontal row power bus + single UP power flag
        if pwr_xs:
            px0, px1 = min(pwr_xs), max(pwr_xs)
            if px1 - px0 > 0.1:
                wires.append((pwr_net, [(px0, pwr_rail_y), (px1, pwr_rail_y)]))
            wires.append((pwr_net, [(px0, pwr_rail_y), (px0, pwr_rail_y + 15.0)]))
            flags.append((pwr_net, (px0, pwr_rail_y + 15.0), "up"))
        # Shared horizontal row GND bus + single DOWN GND flag
        if gnd_xs:
            gx0, gx1 = min(gnd_xs), max(gnd_xs)
            if gx1 - gx0 > 0.1:
                wires.append((gnd_net, [(gx0, gnd_rail_y), (gx1, gnd_rail_y)]))
            wires.append((gnd_net, [(gx0, gnd_rail_y), (gx0, gnd_rail_y - 15.0)]))
            flags.append((gnd_net, (gx0, gnd_rail_y - 15.0), "down"))

    return wires, flags, ports


# =============================================================================
# Pattern 3: Pull-Up Tactile Button Strip (e.g. PLAY / REC / STOP / SHIFT)
# =============================================================================
def detect_key_strip(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    sw_refs = sorted([r for r, p in parts.items() if p["ref_prefix"] == "SW"], key=_nat_key)
    r_refs = sorted([r for r, p in parts.items() if p["ref_prefix"] == "R"], key=_nat_key)
    if len(sw_refs) < 2 or len(sw_refs) != len(r_refs) or set(parts.keys()) != set(sw_refs) | set(r_refs):
        return None
    rows_2p = _two_pin_rows(parts)
    if not all(r in rows_2p for r in parts):
        return None
    items: list[dict[str, str]] = []
    used_r: set[str] = set()
    for sr in sw_refs:
        snets = list(rows_2p[sr].values())
        gnds = [n for n in snets if _is_gnd(n)]
        sigs = [n for n in snets if not _is_gnd(n) and not _is_pwr(n)]
        if len(gnds) != 1 or len(sigs) != 1:
            return None
        su = sigs[0].upper()
        mr = [
            rr for rr in r_refs
            if rr not in used_r
            and any(v.upper() == su for v in rows_2p[rr].values())
            and any(_is_pwr(v) for v in rows_2p[rr].values())
        ]
        if len(mr) != 1:
            return None
        used_r.add(mr[0])
        pwr = next(v for v in rows_2p[mr[0]].values() if _is_pwr(v))
        items.append({"sw": sr, "r": mr[0], "sig": sigs[0], "pwr": pwr, "gnd": gnds[0]})

    placed: dict[str, tuple[float, float, int]] = {}
    dx = 175.0
    for idx, it in enumerate(items):
        cx = idx * dx
        _put_2p(placed, rows_2p, it["r"], cx, 55.0, it["pwr"], horizontal=False)
        _put_2p(placed, rows_2p, it["sw"], cx + 25.0, -35.0, it["sig"], horizontal=True)
    return placed, {"kind": "key_strip", "items": items}


def wire_key_strip(t: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    wires, flags, ports = [], [], []
    items: list[dict[str, str]] = t["items"]
    pwr_net = items[0]["pwr"]
    gnd_net = items[0]["gnd"]
    pwr_y = _snap5(max(_term(points, it["r"], pwr_net)[1] for it in items) + 20.0)
    gnd_y = _snap5(min(_term(points, it["sw"], gnd_net)[1] for it in items) - 25.0)
    pwr_xs: list[float] = []
    gnd_xs: list[float] = []

    for it in items:
        r_tx, r_ty = _term(points, it["r"], pwr_net)
        r_bx, r_by = _term(points, it["r"], it["sig"])
        sw_sx, sw_sy = _term(points, it["sw"], it["sig"])
        sw_gx, sw_gy = _term(points, it["sw"], gnd_net)
        # Power riser
        wires.append((pwr_net, [(r_tx, r_ty), (r_tx, pwr_y)]))
        pwr_xs.append(r_tx)
        # Signal junction & clean right OPC
        mid_y = _snap5(0.5 * (r_by + sw_sy))
        wires.append((it["sig"], [(r_bx, r_by), (r_bx, mid_y), (sw_sx, mid_y), (sw_sx, sw_sy)]))
        wires.append((it["sig"], [(r_bx, mid_y), (r_bx + 30.0, mid_y)]))
        ports.append((it["sig"], (r_bx + 30.0, mid_y), "OUT", 1))
        # GND drop
        gx_out = _snap5(sw_gx + 15.0)
        wires.append((gnd_net, [(sw_gx, sw_gy), (gx_out, sw_gy), (gx_out, gnd_y)]))
        gnd_xs.append(gx_out)

    if len(pwr_xs) >= 2:
        wires.append((pwr_net, [(min(pwr_xs), pwr_y), (max(pwr_xs), pwr_y)]))
    wires.append((pwr_net, [(min(pwr_xs), pwr_y), (min(pwr_xs), pwr_y + 15.0)]))
    flags.append((pwr_net, (min(pwr_xs), pwr_y + 15.0), "up"))
    if len(gnd_xs) >= 2:
        wires.append((gnd_net, [(min(gnd_xs), gnd_y), (max(gnd_xs), gnd_y)]))
    wires.append((gnd_net, [(min(gnd_xs), gnd_y), (min(gnd_xs), gnd_y - 15.0)]))
    flags.append((gnd_net, (min(gnd_xs), gnd_y - 15.0), "down"))
    return wires, flags, ports


# =============================================================================
# Pattern 4: Rotary Encoder (EC11) + Pullup + RC Debounce Cloned Channels
# =============================================================================
def detect_encoder_array(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    encs = [
        r for r, p in sorted(parts.items(), key=lambda kv: _nat_key(kv[0]))
        if p["ref_prefix"] == "SW" and len(p.get("pins") or {}) >= 5
    ]
    if not encs:
        return None
    rows_2p = _two_pin_rows(parts)
    channels: list[dict[str, Any]] = []
    covered: set[str] = set(encs)
    for enc in encs:
        epins = {str(k): str(v).strip() for k, v in (parts[enc]["pins"] or {}).items() if _is_conn(str(v))}
        sigs = [n for n in epins.values() if not _is_gnd(n) and not _is_pwr(n)]
        gnds = [n for n in epins.values() if _is_gnd(n)]
        if len(sigs) < 2 or not gnds:
            return None
        ch_lines: list[dict[str, Any]] = []
        for snet in sorted(set(sigs), key=_nat_key):
            su = snet.upper()
            pu = next(
                (r for r in rows_2p if r.startswith("R") and r not in covered
                 and any(v.upper() == su for v in rows_2p[r].values())
                 and any(_is_pwr(v) for v in rows_2p[r].values())),
                None,
            )
            r_ser = next(
                (r for r in rows_2p if r.startswith("R") and r not in covered and r != pu
                 and any(v.upper() == su for v in rows_2p[r].values())
                 and not any(_is_pwr(v) or _is_gnd(v) for v in rows_2p[r].values())),
                None,
            )
            out_net = snet
            c_filt = None
            if r_ser:
                rvals = list(rows_2p[r_ser].values())
                out_net = rvals[0] if rvals[1].upper() == su else rvals[1]
                ou = out_net.upper()
                c_filt = next(
                    (c for c in rows_2p if c.startswith("C") and c not in covered
                     and any(v.upper() == ou for v in rows_2p[c].values())
                     and any(_is_gnd(v) for v in rows_2p[c].values())),
                    None,
                )
            for item_r in (pu, r_ser, c_filt):
                if item_r:
                    covered.add(item_r)
            pwr = next((v for v in rows_2p[pu].values() if _is_pwr(v)), "") if pu else ""
            ch_lines.append({"raw": snet, "out": out_net, "pu": pu, "pwr": pwr, "r_ser": r_ser, "c_filt": c_filt})
        # Put push-button line (no r_ser) first (TOP), then A, then B
        ch_lines.sort(key=lambda ln: (1 if ln["r_ser"] else 0, _nat_key(ln["raw"])))
        channels.append({"enc": enc, "gnd": gnds[0], "lines": ch_lines})

    if covered != set(parts.keys()):
        return None

    # Stack encoders cleanly vertically (cloned multi-channel industrial style!)
    placed: dict[str, tuple[float, float, int]] = {}
    dy_ch = 310.0
    for c_idx, ch in enumerate(channels):
        cy0 = -c_idx * dy_ch
        placed[ch["enc"]] = (0.0, _snap10(cy0), 0)
        # Place each signal lane horizontally from left to right with generous 110-mil vertical clearance
        # (row 0 = top SW, row 1 = A, row 2 = B) so pullup VDD flags never touch the lane above!
        lane_ys = [cy0 + 85.0, cy0 - 25.0, cy0 - 135.0]
        for l_idx, ln in enumerate(ch["lines"][:3]):
            ly = lane_ys[l_idx]
            if ln["pu"]:
                _put_2p(placed, rows_2p, ln["pu"], 130.0, ly + 40.0, ln["pwr"], horizontal=False)
            if ln["r_ser"]:
                _put_2p(placed, rows_2p, ln["r_ser"], 200.0, ly, ln["raw"], horizontal=True)
            if ln["c_filt"]:
                _put_2p(placed, rows_2p, ln["c_filt"], 270.0, ly - 35.0, ln["out"], horizontal=False)

    return placed, {"kind": "encoder_array", "channels": channels}


def wire_encoder_array(t: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    wires, flags, ports = [], [], []
    for ch in t["channels"]:
        enc = ch["enc"]
        gnd = ch["gnd"]
        ecx = float(next(iter(points[enc].values()))["cx"])
        ecy = float(next(iter(points[enc].values()))["cy"])

        # Wire all encoder GND pins cleanly outward with short independent stubs
        for gx, gy in _terms(points, enc, gnd):
            if abs(gx - ecx) > abs(gy - ecy):
                side = 1.0 if gx > ecx else -1.0
                ox = _snap5(gx + side * 15.0)
                wires.append((gnd, [(gx, gy), (ox, gy), (ox, gy - 15.0)]))
                flags.append((gnd, (ox, gy - 15.0), "down"))
            elif gy > ecy:
                ox = _snap5(gx + 35.0)
                wires.append((gnd, [(gx, gy), (gx, gy + 15.0), (ox, gy + 15.0), (ox, gy + 5.0)]))
                flags.append((gnd, (ox, gy + 5.0), "down"))
            else:
                wires.append((gnd, [(gx, gy), (gx, gy - 20.0)]))
                flags.append((gnd, (gx, gy - 20.0), "down"))

        # Wire each signal lane strictly Left -> Right
        for l_idx, ln in enumerate(ch["lines"]):
            sx, sy = _term(points, enc, ln["raw"])
            if ln["r_ser"]:
                rs_lx, rs_ly = _term(points, ln["r_ser"], ln["raw"])
                rs_rx, rs_ry = _term(points, ln["r_ser"], ln["out"])
                lane_y = rs_ly
                # Step cleanly out from encoder pin to lane_y (staggered X clear of Pin 6 right-side GND stub!)
                step_x = _snap5(ecx + 65.0 + l_idx * 15.0)
                if sy < ecy:
                    drop_y = _snap5(min(sy - 15.0 - l_idx * 10.0, lane_y))
                    wires.append((ln["raw"], [(sx, sy), (sx, drop_y), (step_x, drop_y), (step_x, lane_y), (rs_lx, lane_y)]))
                else:
                    wires.append((ln["raw"], [(sx, sy), (sx, lane_y), (rs_lx, lane_y)]))
                if ln["pu"]:
                    ptx, pty = _term(points, ln["pu"], ln["pwr"])
                    pbx, pby = _term(points, ln["pu"], ln["raw"])
                    wires.append((ln["raw"], [(pbx, pby), (pbx, lane_y)]))
                    wires.append((ln["pwr"], [(ptx, pty), (ptx, pty + 15.0)]))
                    flags.append((ln["pwr"], (ptx, pty + 15.0), "up"))
                if ln["c_filt"]:
                    ctx, cty = _term(points, ln["c_filt"], ln["out"])
                    cbx, cby = _term(points, ln["c_filt"], gnd)
                    port_x = _snap5(ctx + 30.0)
                    wires.append((ln["out"], [(rs_rx, rs_ry), (port_x, rs_ry)]))
                    wires.append((ln["out"], [(ctx, cty), (ctx, rs_ry)]))
                    ports.append((ln["out"], (port_x, rs_ry), "OUT", 1))
                    wires.append((gnd, [(cbx, cby), (cbx, cby - 15.0)]))
                    flags.append((gnd, (cbx, cby - 15.0), "down"))
                else:
                    port_x = _snap5(rs_rx + 30.0)
                    wires.append((ln["out"], [(rs_rx, rs_ry), (port_x, rs_ry)]))
                    ports.append((ln["out"], (port_x, rs_ry), "OUT", 1))
            else:
                # Push-button lane (SW): straight UP/RIGHT -> pullup -> right >> OPC
                if ln["pu"]:
                    ptx, pty = _term(points, ln["pu"], ln["pwr"])
                    pbx, pby = _term(points, ln["pu"], ln["raw"])
                    lane_y = _snap5(pby - 10.0)
                    port_x = _snap5(pbx + 40.0)
                    wires.append((ln["raw"], [(sx, sy), (sx, lane_y), (port_x, lane_y)]))
                    wires.append((ln["raw"], [(pbx, pby), (pbx, lane_y)]))
                    ports.append((ln["raw"], (port_x, lane_y), "OUT", 1))
                    wires.append((ln["pwr"], [(ptx, pty), (ptx, pty + 15.0)]))
                    flags.append((ln["pwr"], (ptx, pty + 15.0), "up"))
                else:
                    port_x = _snap5(sx + 40.0)
                    wires.append((ln["raw"], [(sx, sy), (sx, sy + 20.0), (port_x, sy + 20.0)]))
                    ports.append((ln["raw"], (port_x, sy + 20.0), "OUT", 1))
    return wires, flags, ports


# =============================================================================
# Pattern 5: Addressable RGB LED Matrix (4-per-row WS2812B/SK6812 + Shared Caps)
# =============================================================================
def detect_led_array(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    leds = [
        r for r, p in sorted(parts.items(), key=lambda kv: _nat_key(kv[0]))
        if re.search(r"WS2812|SK6812", f"{p.get('name') or ''} {p.get('value') or ''} {p.get('mpn') or ''}", re.I)
    ]
    if len(leds) < 3:
        return None
    rows_2p = _two_pin_rows(parts)
    caps = sorted([r for r in rows_2p if r.startswith("C")], key=_nat_key)
    if set(parts.keys()) != set(leds) | set(caps):
        return None
    # Verify all LEDs share same power & GND rail and form a daisy chain
    pwr_net = ""
    gnd_net = ""
    led_info: list[dict[str, str]] = []
    for lr in leds:
        lpins = {str(k): str(v).strip() for k, v in (parts[lr]["pins"] or {}).items() if _is_conn(str(v))}
        pwrs = [n for n in lpins.values() if _is_pwr(n)]
        gnds = [n for n in lpins.values() if _is_gnd(n)]
        if len(pwrs) != 1 or len(gnds) != 1:
            return None
        pwr_net = pwr_net or pwrs[0]
        gnd_net = gnd_net or gnds[0]
        # Identify DIN vs DOUT by chain connectivity (pin 4 = DIN, pin 2 = DOUT on WS2812B-V5)
        din_net = lpins.get("4", "")
        dout_net = lpins.get("2", "")
        sigs = [n for n in lpins.values() if not _is_pwr(n) and not _is_gnd(n)]
        if not din_net and sigs:
            din_net = sigs[0]
        if not dout_net and len(sigs) >= 2:
            dout_net = sigs[1]
        led_info.append({"ref": lr, "din": din_net, "dout": dout_net})

    # Compact 4-per-row landscape matrix (e.g. 4x2 for 8 LEDs, 4x4 for 16 LEDs!)
    # WS2812B-V5 SYS_LIB symbols have DIN on pin 4 (RIGHT) and DOUT on pin 2 (LEFT), so laying each
    # row Right-to-Left (LED1 rightmost -> LED4 leftmost) makes every DOUT directly face the next DIN
    # across an unobstructed gap with ZERO wire-over-body crossings and 100% upright text!
    din_on_right = all(
        str(parts[li["ref"]]["pins"].get("4", "")).strip().upper() == li["din"].upper()
        and bool(li["din"])
        for li in led_info
    )
    cols = 4
    dx_led = 145.0
    dy_led = 105.0
    placed: dict[str, tuple[float, float, int]] = {}
    for idx, li in enumerate(led_info):
        r_i, c_i = divmod(idx, cols)
        row_len = min(cols, len(led_info) - r_i * cols)
        vis_c = (row_len - 1 - c_i) if din_on_right else c_i
        placed[li["ref"]] = (_snap10(vis_c * dx_led), _snap10(-r_i * dy_led), 0)

    # Place decoupling capacitors in a neat horizontal comb row right underneath the LED rows!
    n_led_rows = math.ceil(len(led_info) / cols)
    cap_base_y = -(n_led_rows * dy_led) - 25.0
    cap_per_row = min(8, max(4, len(caps)))
    for idx_c, cr in enumerate(caps):
        cr_i, cc_i = divmod(idx_c, cap_per_row)
        _put_2p(placed, rows_2p, cr, cc_i * 80.0, cap_base_y - cr_i * 110.0, pwr_net, horizontal=False)

    topo = {
        "kind": "led_array",
        "leds": led_info,
        "caps": caps,
        "pwr": pwr_net,
        "gnd": gnd_net,
        "cols": cols,
    }
    return placed, topo


def wire_led_array(t: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    wires, flags, ports = [], [], []
    leds: list[dict[str, str]] = t["leds"]
    caps: list[str] = t["caps"]
    pwr: str = t["pwr"]
    gnd: str = t["gnd"]
    cols: int = t["cols"]

    for row_start in range(0, len(leds), cols):
        row_items = leds[row_start : row_start + cols]
        all_ys = [float(pv["y"]) for li in row_items for pv in points[li["ref"]].values()]
        pwr_rail_y = _snap5(max(all_ys) + 25.0)
        gnd_rail_y = _snap5(min(all_ys) - 25.0)
        pwr_xs: list[float] = []
        gnd_xs: list[float] = []

        for idx_in_row, li in enumerate(row_items):
            lr = li["ref"]
            lcx = float(next(iter(points[lr].values()))["cx"])
            # Power pin -> short horizontal stub -> UP to shared row power bus
            px, py = _term(points, lr, pwr)
            p_side = -1.0 if px < lcx else 1.0
            tap_px = _snap5(px + p_side * 15.0)
            wires.append((pwr, [(px, py), (tap_px, py), (tap_px, pwr_rail_y)]))
            pwr_xs.append(tap_px)

            # GND pin -> short horizontal stub -> DOWN to shared row GND bus
            gx, gy = _term(points, lr, gnd)
            g_side = -1.0 if gx < lcx else 1.0
            tap_gx = _snap5(gx + g_side * 15.0)
            wires.append((gnd, [(gx, gy), (tap_gx, gy), (tap_gx, gnd_rail_y)]))
            gnd_xs.append(tap_gx)

            # Row-entry DIN -> clean OPC stub directly outward from DIN pin
            if li["din"] and (idx_in_row == 0 or row_items[idx_in_row - 1]["dout"].upper() != li["din"].upper()):
                dx_i, dy_i = _term(points, lr, li["din"])
                d_side = 1 if dx_i > lcx else -1
                port_x = _snap5(dx_i + d_side * 30.0)
                wires.append((li["din"], [(dx_i, dy_i), (port_x, dy_i)]))
                ports.append((li["din"], (port_x, dy_i), "IN", d_side))

            # DOUT -> direct 3-segment Z-link across unobstructed gap to next LED's facing DIN, or clean row-exit OPC!
            if li["dout"]:
                ox, oy = _term(points, lr, li["dout"])
                o_side = 1 if ox > lcx else -1
                if idx_in_row + 1 < len(row_items) and row_items[idx_in_row + 1]["din"].upper() == li["dout"].upper():
                    nxt_lr = row_items[idx_in_row + 1]["ref"]
                    nx, ny = _term(points, nxt_lr, li["dout"])
                    mid_x = _snap5(0.5 * (ox + nx))
                    if abs(oy - ny) < 0.5:
                        wires.append((li["dout"], [(ox, oy), (nx, ny)]))
                    else:
                        wires.append((li["dout"], [(ox, oy), (mid_x, oy), (mid_x, ny), (nx, ny)]))
                else:
                    port_x = _snap5(ox + o_side * 30.0)
                    wires.append((li["dout"], [(ox, oy), (port_x, oy)]))
                    ports.append((li["dout"], (port_x, oy), "OUT", o_side))

        if pwr_xs:
            px0, px1 = min(pwr_xs), max(pwr_xs)
            if px1 - px0 > 0.1:
                wires.append((pwr, [(px0, pwr_rail_y), (px1, pwr_rail_y)]))
            wires.append((pwr, [(px0, pwr_rail_y), (px0, pwr_rail_y + 15.0)]))
            flags.append((pwr, (px0, pwr_rail_y + 15.0), "up"))
        if gnd_xs:
            gx0, gx1 = min(gnd_xs), max(gnd_xs)
            if gx1 - gx0 > 0.1:
                wires.append((gnd, [(gx0, gnd_rail_y), (gx1, gnd_rail_y)]))
            wires.append((gnd, [(gx0, gnd_rail_y), (gx0, gnd_rail_y - 15.0)]))
            flags.append((gnd, (gx0, gnd_rail_y - 15.0), "down"))

    # Unified horizontal decoupling comb(s) beneath LEDs (zero 1-cap orphan boxes!)
    if caps:
        cap_rows: dict[float, list[str]] = {}
        for cr in caps:
            cy = round(_term(points, cr, pwr)[1], 1)
            cap_rows.setdefault(cy, []).append(cr)
        for _cy, crow in sorted(cap_rows.items(), reverse=True):
            crow.sort(key=lambda r: _term(points, r, pwr)[0])
            top_y = _snap5(max(_term(points, r, pwr)[1] for r in crow) + 15.0)
            bot_y = _snap5(min(_term(points, r, gnd)[1] for r in crow) - 15.0)
            txs = []
            bxs = []
            for cr in crow:
                tx, ty = _term(points, cr, pwr)
                bx, by = _term(points, cr, gnd)
                wires.append((pwr, [(tx, ty), (tx, top_y)]))
                wires.append((gnd, [(bx, by), (bx, bot_y)]))
                txs.append(tx)
                bxs.append(bx)
            if len(txs) >= 2:
                wires.append((pwr, [(min(txs), top_y), (max(txs), top_y)]))
                wires.append((gnd, [(min(bxs), bot_y), (max(bxs), bot_y)]))
            wires.append((pwr, [(min(txs), top_y), (min(txs), top_y + 15.0)]))
            flags.append((pwr, (min(txs), top_y + 15.0), "up"))
            wires.append((gnd, [(min(bxs), bot_y), (min(bxs), bot_y - 15.0)]))
            flags.append((gnd, (min(bxs), bot_y - 15.0), "down"))

    return wires, flags, ports


# =============================================================================
# Pattern 6: Horizontal LC / Ferrite Bead Power Filter (+ Star-GND 0Ω Bridge)
# =============================================================================
def detect_lc_pi_filter(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    rows = _two_pin_rows(parts)
    if len(rows) != len(parts) or len(parts) < 2 or len(parts) > 10:
        return None
    inds = [r for r in rows if r.startswith(("L", "FB")) and not r.startswith("LED") and not any(_is_gnd(v) for v in rows[r].values())]
    if len(inds) != 1:
        return None
    l_ref = inds[0]
    l_vals = list(rows[l_ref].values())
    # Identify output rail (the side with shunt caps to GND)
    vout = ""
    vin = ""
    gnd = ""
    caps: list[str] = []
    for cand in l_vals:
        cand_caps = [c for c in rows if c.startswith("C") and cand in rows[c].values() and any(_is_gnd(v) for v in rows[c].values())]
        if cand_caps:
            vout = cand
            vin = next(v for v in l_vals if v != cand)
            caps = sorted(cand_caps, key=_nat_key)
            gnd = next(v for v in rows[caps[0]].values() if _is_gnd(v))
            break
    if not vout or not caps:
        return None
    star_res = [
        r for r in rows
        if r.startswith("R") and gnd in rows[r].values() and all(_is_gnd(v) for v in rows[r].values())
    ]
    tps = [
        r for r in rows
        if r.startswith("TP") and all(v in {vout, gnd} or _is_gnd(v) for v in rows[r].values())
    ]
    covered = {l_ref, *caps, *star_res, *tps}
    if covered != set(parts.keys()):
        return None

    placed: dict[str, tuple[float, float, int]] = {}
    _put_2p(placed, rows, l_ref, 0.0, 35.0, vin, horizontal=True)
    for i, c_ref in enumerate(caps):
        _put_2p(placed, rows, c_ref, 85.0 + i * 65.0, -15.0, vout)
    rx = 85.0 + len(caps) * 65.0 + 15.0
    for sr in star_res:
        _put_2p(placed, rows, sr, rx + 25.0, -45.0, gnd, horizontal=True)
        rx += 95.0
    for tp in tps:
        # Always orient 2-pin TP headers at rot=0 (pins facing LEFT, body on RIGHT) so wires never pierce body!
        placed[tp] = (_snap10(rx + 45.0), 0.0, 0)
        rx += 75.0
    return placed, {
        "kind": "lc_pi_filter",
        "l_ref": l_ref,
        "vin": vin,
        "vout": vout,
        "gnd": gnd,
        "caps": caps,
        "star_res": star_res,
        "tps": tps,
    }


def wire_lc_pi_filter(t: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    wires, flags, ports = [], [], []
    vin, vout, gnd = t["vin"], t["vout"], t["gnd"]
    llx, lly = _term(points, t["l_ref"], vin)
    lrx, lry = _term(points, t["l_ref"], vout)
    wires.append((vin, [(llx, lly), (llx - 20.0, lly), (llx - 20.0, lly + 15.0)]))
    flags.append((vin, (llx - 20.0, lly + 15.0), "up"))

    bus_y = lry
    end_x = lrx + 25.0
    gnd_pts: list[tuple[float, float]] = []
    for c_ref in t["caps"]:
        cx, cy = _term(points, c_ref, vout)
        wires.append((vout, [(cx, cy), (cx, bus_y)]))
        end_x = max(end_x, cx + 25.0)
        gnd_pts.append(_term(points, c_ref, gnd))
    wires.append((vout, [(lrx, bus_y), (end_x, bus_y)]))
    wires.append((vout, [(end_x, bus_y), (end_x, bus_y + 15.0)]))
    flags.append((vout, (end_x, bus_y + 15.0), "up"))

    gnd_bus_y = _snap5(min(y for _, y in gnd_pts) - 20.0)
    min_gx = min(x for x, _ in gnd_pts)
    max_gx = max(x for x, _ in gnd_pts)
    for gx, gy in gnd_pts:
        wires.append((gnd, [(gx, gy), (gx, gnd_bus_y)]))
    for sr in t["star_res"]:
        slx, sly = _term(points, sr, gnd)
        other_gnd = next(v["net"] for v in points[sr].values() if v["net"].upper() != gnd.upper())
        srx, sry = _term(points, sr, other_gnd)
        wires.append((gnd, [(slx, sly), (slx, gnd_bus_y)]))
        max_gx = max(max_gx, slx)
        wires.append((other_gnd, [(srx, sry), (srx + 15.0, sry), (srx + 15.0, sry - 15.0)]))
        flags.append((other_gnd, (srx + 15.0, sry - 15.0), "down"))
    for tp in t["tps"]:
        tp_pins = sorted(points[tp].values(), key=lambda q: -float(q["y"]))
        tp_nets = {str(pv["net"]).upper() for pv in tp_pins}
        if len(tp_nets) == 1 and tp_pins:
            # Dual-pin common ground-clip header (e.g. TP18 AGND/AGND): tie both left pins onto ONE clean flag!
            pnet = str(tp_pins[0]["net"])
            tx = _snap5(min(float(pv["x"]) for pv in tp_pins) - 15.0)
            y_hi = max(float(pv["y"]) for pv in tp_pins)
            y_lo = min(float(pv["y"]) for pv in tp_pins)
            for pv in tp_pins:
                wires.append((pnet, [(float(pv["x"]), float(pv["y"])), (tx, float(pv["y"]))]))
            if abs(y_hi - y_lo) > 0.1:
                wires.append((pnet, [(tx, y_hi), (tx, y_lo)]))
            fy = _snap5(y_lo - 25.0)
            wires.append((pnet, [(tx, y_lo), (tx, fy)]))
            flags.append((pnet, (tx, fy), "down"))
        else:
            for pv in tp_pins:
                pnet = str(pv["net"])
                px, py = float(pv["x"]), float(pv["y"])
                if pnet.upper() == vout.upper():
                    tx = _snap5(px - 15.0)
                    wires.append((vout, [(px, py), (tx, py), (tx, bus_y), (end_x, bus_y)]))
                else:
                    tx = _snap5(px - 20.0)
                    fy = _snap5(py - 25.0)
                    wires.append((pnet, [(px, py), (tx, py), (tx, fy)]))
                    flags.append((pnet, (tx, fy), "down"))
    wires.append((gnd, [(min_gx, gnd_bus_y), (max_gx, gnd_bus_y)]))
    wires.append((gnd, [(min_gx, gnd_bus_y), (min_gx, gnd_bus_y - 15.0)]))
    flags.append((gnd, (min_gx, gnd_bus_y - 15.0), "down"))
    return wires, flags, ports


# =============================================================================
# Pattern 7: Stereo TRS Audio Jack + USBLC6 ESD + Optional Test Points
# =============================================================================
def detect_trs_esd(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    jacks = [
        r for r, p in parts.items()
        if re.match(r"^(CN|J)\d+$", r, re.I)
        and re.search(r"PJ-327|TRS|JACK|PHONE|3\.5", f"{p.get('mpn') or ''} {p.get('value') or ''}", re.I)
    ]
    esds = [
        r for r, p in parts.items()
        if "USBLC6" in f"{p.get('mpn') or ''} {p.get('value') or ''}".upper()
    ]
    if len(jacks) != 1 or len(esds) != 1 or len(parts) > 6:
        return None
    cn = jacks[0]
    esd = esds[0]
    cn_pins = {str(k): str(v).strip() for k, v in (parts[cn]["pins"] or {}).items() if _is_conn(str(v))}
    gnds = [v for v in cn_pins.values() if _is_gnd(v)]
    sigs = sorted({v for v in cn_pins.values() if not _is_gnd(v)}, key=_nat_key)
    if not gnds or len(sigs) != 2:
        return None
    gnd = gnds[0]
    rows = _two_pin_rows(parts)
    tps = sorted([r for r in rows if r.startswith("TP")], key=_nat_key)
    if {cn, esd, *tps} != set(parts.keys()):
        return None
    is_out = any("OUT" in s.upper() for s in sigs)
    sig_l, sig_r = sigs[0], sigs[1]
    placed: dict[str, tuple[float, float, int]] = {}
    if is_out:
        # Left -> Right output flow: Signals -> bridged ESD -> TRS Jack (tucks cleanly into A4 beside title block!)
        placed[esd] = (-15.0, 0.0, 0)
        placed[cn] = (120.0, 0.0, 180)
        for _i, tp in enumerate(tps):
            tp_sig = next((v for v in rows[tp].values() if not _is_gnd(v)), sig_l)
            ty = 65.0 if tp_sig.upper() == sig_l.upper() else -65.0
            placed[tp] = (-115.0, ty, 0)
    else:
        # Left -> Right input flow: TRS Jack -> bridged ESD -> Signals (tucks cleanly into A4 beside title block!)
        placed[cn] = (-115.0, 0.0, 0)
        placed[esd] = (15.0, 0.0, 0)
        for _i, tp in enumerate(tps):
            tp_sig = next((v for v in rows[tp].values() if not _is_gnd(v)), sig_l)
            ty = 65.0 if tp_sig.upper() == sig_l.upper() else -65.0
            placed[tp] = (140.0, ty, 0)
    return placed, {
        "kind": "trs_esd",
        "cn": cn,
        "esd": esd,
        "tps": tps,
        "sig_l": sig_l,
        "sig_r": sig_r,
        "gnd": gnd,
        "is_out": is_out,
    }


def wire_trs_esd(t: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    wires, flags, ports = [], [], []
    cn, esd, gnd = t["cn"], t["esd"], t["gnd"]
    sig_l, sig_r = t["sig_l"], t["sig_r"]
    is_out = bool(t["is_out"])

    # Helper to find left/right pin of USBLC6 by side
    def _esd_pin(net: str, right: bool) -> tuple[float, float]:
        cands = [pv for pv in points[esd].values() if pv["net"].upper() == net.upper()]
        cands.sort(key=lambda pv: pv["x"])
        pv = cands[-1] if right else cands[0]
        return pv["x"], pv["y"]

    # CN GND
    cgx, cgy = _term(points, cn, gnd)
    c_side = -1.0 if is_out else 1.0
    wires.append((gnd, [(cgx, cgy), (cgx + c_side * 15.0, cgy), (cgx + c_side * 15.0, cgy - 15.0)]))
    flags.append((gnd, wires[-1][1][-1], "down"))

    # ESD continuous over-top/under-bottom bridge + GND (left-down) & PWR (right-up) -> 0 duplicate `<->` ports!
    wire_usblc6_bridge(esd, points, wires, flags, gnd_drop=45.0, pwr_rise=45.0)

    # Connect CN <-> ESD + external ports (clear of ±20 mil ESD GND/PWR stubs!)
    for sig, y_off in ((sig_l, 20.0), (sig_r, -20.0)):
        cnx, cny = _term(points, cn, sig)
        elx, ely = _esd_pin(sig, right=False)
        erx, ery = _esd_pin(sig, right=True)
        if is_out:
            # Separate VDD (+20), sig_r (+35), sig_l (+45) so zero corners touch while fitting Pure A4!
            mid_x = _snap5(erx + (45.0 if y_off > 0 else 35.0))
            wires.append((sig, [(erx, ery), (mid_x, ery), (mid_x, cny), (cnx, cny)]))
            tap_y = ely + (15.0 if y_off > 0 else -15.0)
            port_x = _snap5(elx - 95.0)
            step_x = elx - (30.0 if y_off > 0 else 40.0)
            wires.append((sig, [(elx, ely), (step_x, ely), (step_x, tap_y), (port_x, tap_y)]))
            ports.append((sig, (port_x, tap_y), "IN", -1))
        else:
            mid_x = _snap5(0.5 * (cnx + elx - 20.0) + (-10.0 if y_off > 0 else 10.0))
            wires.append((sig, [(cnx, cny), (mid_x, cny), (mid_x, ely), (elx, ely)]))
            tap_y = ely + (15.0 if y_off > 0 else -15.0)
            port_x = _snap5(erx + 95.0)
            step_x = erx + (30.0 if y_off > 0 else 40.0)
            wires.append((sig, [(erx, ery), (step_x, ery), (step_x, tap_y), (port_x, tap_y)]))
            ports.append((sig, (port_x, tap_y), "OUT", 1))
        for tp in t["tps"]:
            tp_nets = {pv["net"].upper() for pv in points[tp].values()}
            if sig.upper() in tp_nets:
                tsx, tsy = _term(points, tp, sig)
                tgx, tgy = _term(points, tp, gnd)
                wires.append((sig, [(tsx, tsy), (tsx - 10.0, tsy), (tsx - 10.0, tap_y)]))
                wires.append((gnd, [(tgx, tgy), (tgx - 25.0, tgy), (tgx - 25.0, tgy - 20.0)]))
                flags.append((gnd, (tgx - 25.0, tgy - 20.0), "down"))
    return wires, flags, ports


# =============================================================================
# Pattern 8: Dual Op-Amp Audio Stage (Unity Buffer / Diff-to-SE Reconstruction)
# =============================================================================
def detect_dual_opamp_stage(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    opamps = [
        r for r, p in parts.items()
        if re.match(r"^U\d+$", r, re.I)
        and re.search(r"OPA1678|OPA2134|OPA2156|OPA2376|NE5532|TL072|LM358|MCP6002|AD8066", f"{p.get('mpn') or ''} {p.get('value') or ''}", re.I)
        and len(p.get("pins") or {}) == 8
    ]
    if len(opamps) != 1 or len(parts) < 8 or len(parts) > 26:
        return None
    u_ref = opamps[0]
    up = {str(k): str(v).strip() for k, v in (parts[u_ref]["pins"] or {}).items()}
    if not {"1", "2", "3", "4", "5", "6", "7", "8"} <= set(up):
        return None
    gnd = up["4"]
    vcc = up["8"]
    if not _is_gnd(gnd) or not _is_pwr(vcc):
        return None
    rows = _two_pin_rows(parts)
    pwr_caps = sorted([r for r in rows if r.startswith("C") and vcc in rows[r].values() and gnd in rows[r].values()], key=_nat_key)

    def _find_between(prefix: str, a: str, b: str, used: set[str]) -> str | None:
        return next(
            (r for r in sorted(rows, key=_nat_key)
             if r not in used and r.startswith(prefix)
             and {v.upper() for v in rows[r].values()} == {a.upper(), b.upper()}),
            None,
        )

    def _find_on(prefix: str, a: str, used: set[str], *, exclude_gnd: bool = True) -> tuple[str, str] | None:
        for r in sorted(rows, key=_nat_key):
            if r in used or not r.startswith(prefix):
                continue
            vals = list(rows[r].values())
            if a.upper() in {v.upper() for v in vals}:
                other = next((v for v in vals if v.upper() != a.upper()), "")
                if other and (not exclude_gnd or not _is_gnd(other)):
                    return r, other
        return None

    used: set[str] = {u_ref, *pwr_caps}
    # Check Mode A: Unity-Gain Buffer (Pin 1 == Pin 2 and Pin 7 == Pin 6)
    if up["1"].upper() == up["2"].upper() and up["7"].upper() == up["6"].upper():
        channels: list[dict[str, Any]] = []
        for side, p_out, p_inm, p_inp in ((-1, "1", "2", "3"), (1, "7", "6", "5")):
            out_n = up[p_out]
            inp_n = up[p_inp]
            c_bias = _find_between("C", inp_n, gnd, used)
            if c_bias:
                used.add(c_bias)
            c_ac_hit = _find_on("C", inp_n, used)
            if not c_ac_hit:
                return None
            c_ac, ac_mid = c_ac_hit
            used.add(c_ac)
            r_in_hit = _find_on("R", ac_mid, used)
            if not r_in_hit:
                return None
            r_in, ext_in = r_in_hit
            used.add(r_in)
            r_bias_hit = _find_on("R", inp_n, used)
            r_bias, vref = r_bias_hit if r_bias_hit else (None, "")
            if r_bias:
                used.add(r_bias)
            r_out_hit = _find_on("R", out_n, used)
            if not r_out_hit:
                return None
            r_out, adc_p = r_out_hit
            used.add(r_out)
            c_out = _find_between("C", adc_p, gnd, used)
            if c_out:
                used.add(c_out)
            # Optional matched reference RC: vref -> r_ref -> adc_n -> c_ref -> gnd
            r_ref = c_ref = adc_n = None
            if vref:
                r_ref_hit = _find_on("R", vref, used)
                if r_ref_hit:
                    r_ref, adc_n = r_ref_hit
                    used.add(r_ref)
                    c_ref = _find_between("C", adc_n, gnd, used)
                    if c_ref:
                        used.add(c_ref)
            channels.append({
                "side": side, "p_out": p_out, "p_inm": p_inm, "p_inp": p_inp,
                "out_n": out_n, "inp_n": inp_n, "ac_mid": ac_mid, "ext_in": ext_in,
                "vref": vref, "adc_p": adc_p, "adc_n": adc_n,
                "r_in": r_in, "c_ac": c_ac, "r_bias": r_bias, "c_bias": c_bias,
                "r_out": r_out, "c_out": c_out, "r_ref": r_ref, "c_ref": c_ref,
            })
        if used != set(parts.keys()):
            return None
        placed: dict[str, tuple[float, float, int]] = {u_ref: (0.0, 0.0, 0)}
        for i, cp in enumerate(pwr_caps):
            _put_2p(placed, rows, cp, -30.0 + i * 65.0, 120.0, vcc)
        for ch in channels:
            s = float(ch["side"])
            # Upper lane (y=+70): Output RC filter (R_out + shunt C_out)
            _put_2p(placed, rows, ch["r_out"], s * 170.0, 70.0, ch["out_n"] if s > 0 else ch["adc_p"], horizontal=True)
            if ch["c_out"]:
                _put_2p(placed, rows, ch["c_out"], s * 255.0, 25.0, ch["adc_p"])
            # Middle lane (y=-40): Input AC coupling (R_in -> C_ac -> inp) + Bias/Filter below
            _put_2p(placed, rows, ch["r_in"], s * 335.0, -40.0, ch["ac_mid"] if s > 0 else ch["ext_in"], horizontal=True)
            _put_2p(placed, rows, ch["c_ac"], s * 245.0, -40.0, ch["inp_n"] if s > 0 else ch["ac_mid"], horizontal=True)
            if ch["r_bias"]:
                _put_2p(placed, rows, ch["r_bias"], s * 135.0, -85.0, ch["inp_n"])
            if ch["c_bias"]:
                _put_2p(placed, rows, ch["c_bias"], s * 195.0, -85.0, ch["inp_n"])
            # Bottom lane (y=-135): Reference RC (VCOM -> R_ref -> C_ref -> ADC_N)
            if ch["r_ref"] and ch["adc_n"]:
                _put_2p(placed, rows, ch["r_ref"], s * 170.0, -135.0, ch["vref"] if s > 0 else ch["adc_n"], horizontal=True)
                if ch["c_ref"]:
                    _put_2p(placed, rows, ch["c_ref"], s * 255.0, -175.0, ch["adc_n"])
        return placed, {"kind": "dual_opamp_buffer", "u_ref": u_ref, "vcc": vcc, "gnd": gnd, "pwr_caps": pwr_caps, "channels": channels}

    # Check Mode B: Differential-to-SE Reconstruction Filter (R_fb // C_fb between OUT and IN-)
    channels_b: list[dict[str, Any]] = []
    for side, p_out, p_inm, p_inp in ((-1, "1", "2", "3"), (1, "7", "6", "5")):
        out_n, inm_n, inp_n = up[p_out], up[p_inm], up[p_inp]
        r_fb = _find_between("R", inm_n, out_n, used)
        c_fb = _find_between("C", inm_n, out_n, used)
        if not r_fb:
            return None
        used.add(r_fb)
        if c_fb:
            used.add(c_fb)
        r_in_m_hit = _find_on("R", inm_n, used)
        if not r_in_m_hit:
            return None
        r_in_m, dac_n = r_in_m_hit
        used.add(r_in_m)
        c_opp = _find_between("C", inp_n, gnd, used)
        if c_opp:
            used.add(c_opp)
        # Two resistors on inp_n: one to DAC_P, one to VCOM/VREF
        opp_rs: list[tuple[str, str]] = []
        for _ in range(2):
            hit = _find_on("R", inp_n, used)
            if hit:
                used.add(hit[0])
                opp_rs.append(hit)
        if len(opp_rs) < 1:
            return None
        r_vref_pair = next((x for x in opp_rs if "VCOM" in x[1].upper() or "VREF" in x[1].upper()), opp_rs[-1] if len(opp_rs) == 2 else (None, ""))
        r_inp_pair = next((x for x in opp_rs if x != r_vref_pair), opp_rs[0])
        r_in_p, dac_p = r_inp_pair
        r_vref, vref = r_vref_pair
        # Output AC cap -> series R -> shunt pulldown R
        c_out_ac_hit = _find_on("C", out_n, used)
        if not c_out_ac_hit:
            return None
        c_out_ac, out_ac = c_out_ac_hit
        used.add(c_out_ac)
        r_out_ser_hit = _find_on("R", out_ac, used)
        if not r_out_ser_hit:
            return None
        r_out_ser, main_out = r_out_ser_hit
        used.add(r_out_ser)
        r_out_pd = _find_between("R", main_out, gnd, used)
        if r_out_pd:
            used.add(r_out_pd)
        channels_b.append({
            "side": side, "p_out": p_out, "p_inm": p_inm, "p_inp": p_inp,
            "out_n": out_n, "inm_n": inm_n, "inp_n": inp_n,
            "dac_p": dac_p, "dac_n": dac_n, "vref": vref, "out_ac": out_ac, "main_out": main_out,
            "r_fb": r_fb, "c_fb": c_fb, "r_in_m": r_in_m, "r_in_p": r_in_p,
            "r_vref": r_vref, "c_opp": c_opp, "c_out_ac": c_out_ac, "r_out_ser": r_out_ser, "r_out_pd": r_out_pd,
        })
    if used != set(parts.keys()):
        return None
    placed_b: dict[str, tuple[float, float, int]] = {u_ref: (0.0, 0.0, 0)}
    for i, cp in enumerate(pwr_caps):
        _put_2p(placed_b, rows, cp, -30.0 + i * 65.0, 120.0, vcc)
    for ch in channels_b:
        s = float(ch["side"])
        y_inm = 5.0 if s < 0 else -5.0
        # Feedback R_fb // C_fb neatly stacked above IN-/OUT
        _put_2p(placed_b, rows, ch["r_fb"], s * 155.0, 60.0, ch["out_n"] if s > 0 else ch["inm_n"], horizontal=True)
        if ch["c_fb"]:
            _put_2p(placed_b, rows, ch["c_fb"], s * 155.0, 105.0, ch["out_n"] if s > 0 else ch["inm_n"], horizontal=True)
        # Top output AC-coupling & series R (y=+165)
        _put_2p(placed_b, rows, ch["c_out_ac"], s * 215.0, 165.0, ch["out_n"] if s > 0 else ch["out_ac"], horizontal=True)
        _put_2p(placed_b, rows, ch["r_out_ser"], s * 305.0, 165.0, ch["out_ac"] if s > 0 else ch["main_out"], horizontal=True)
        if ch["r_out_pd"]:
            _put_2p(placed_b, rows, ch["r_out_pd"], s * 365.0, 120.0, ch["main_out"])
        # Middle inverting input R_in_m
        _put_2p(placed_b, rows, ch["r_in_m"], s * 270.0, y_inm, ch["inm_n"] if s > 0 else ch["dac_n"], horizontal=True)
        # Bottom non-inverting input R_in_p + VREF + C_opp
        _put_2p(placed_b, rows, ch["r_in_p"], s * 270.0, -65.0, ch["inp_n"] if s > 0 else ch["dac_p"], horizontal=True)
        if ch["r_vref"]:
            _put_2p(placed_b, rows, ch["r_vref"], s * 140.0, -110.0, ch["inp_n"])
        if ch["c_opp"]:
            _put_2p(placed_b, rows, ch["c_opp"], s * 200.0, -110.0, ch["inp_n"])
    return placed_b, {"kind": "dual_opamp_diff", "u_ref": u_ref, "vcc": vcc, "gnd": gnd, "pwr_caps": pwr_caps, "channels": channels_b}


def _wire_opamp_supply(t: dict[str, Any], points: dict[str, dict[str, Any]], wires: list, flags: list) -> None:
    u_ref, vcc, gnd = t["u_ref"], t["vcc"], t["gnd"]
    # Pin 4 (V- = AGND) short drop on left
    gx, gy = points[u_ref]["4"]["x"], points[u_ref]["4"]["y"]
    wires.append((gnd, [(gx, gy), (gx - 15.0, gy), (gx - 15.0, gy - 35.0)]))
    flags.append((gnd, (gx - 15.0, gy - 35.0), "down"))
    # Pin 8 (V+ = AVCC) rises cleanly to supply decoupling comb directly above U
    vx, vy = points[u_ref]["8"]["x"], points[u_ref]["8"]["y"]
    caps = t["pwr_caps"]
    if caps:
        top_y = _snap5(max(_term(points, c, vcc)[1] for c in caps) + 15.0)
        bot_y = _snap5(min(_term(points, c, gnd)[1] for c in caps) - 15.0)
        rise_x = _snap5(vx + 20.0)
        wires.append((vcc, [(vx, vy), (rise_x, vy), (rise_x, top_y)]))
        txs = [rise_x]
        bxs = []
        for c in caps:
            cx, cy = _term(points, c, vcc)
            bgx, bgy = _term(points, c, gnd)
            wires.append((vcc, [(cx, cy), (cx, top_y)]))
            wires.append((gnd, [(bgx, bgy), (bgx, bot_y)]))
            txs.append(cx)
            bxs.append(bgx)
        wires.append((vcc, [(min(txs), top_y), (max(txs), top_y)]))
        wires.append((vcc, [(min(txs), top_y), (min(txs), top_y + 15.0)]))
        flags.append((vcc, (min(txs), top_y + 15.0), "up"))
        if len(bxs) >= 2:
            wires.append((gnd, [(min(bxs), bot_y), (max(bxs), bot_y)]))
        wires.append((gnd, [(min(bxs), bot_y), (min(bxs), bot_y - 15.0)]))
        flags.append((gnd, (min(bxs), bot_y - 15.0), "down"))
    else:
        wires.append((vcc, [(vx, vy), (vx + 15.0, vy), (vx + 15.0, vy + 20.0)]))
        flags.append((vcc, (vx + 15.0, vy + 20.0), "up"))


def wire_dual_opamp_buffer(t: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    wires, flags, ports = [], [], []
    u_ref, gnd = t["u_ref"], t["gnd"]
    ucx = float(next(iter(points[u_ref].values()))["cx"])
    _wire_opamp_supply(t, points, wires, flags)
    for ch in t["channels"]:
        s = float(ch["side"])
        ox, oy = points[u_ref][ch["p_out"]]["x"], points[u_ref][ch["p_out"]]["y"]
        mx, my = points[u_ref][ch["p_inm"]]["x"], points[u_ref][ch["p_inm"]]["y"]
        px, py = points[u_ref][ch["p_inp"]]["x"], points[u_ref][ch["p_inp"]]["y"]
        # Unity feedback loop OUT <-> IN- -> rise at x = ucx + s * 105 (clear of Pin 8 at ucx + 80!) -> R_out
        loop_x = _snap5(ox + s * 20.0)
        rise_x = _snap5(ucx + s * 105.0)
        ro_in_x, ro_in_y = _term(points, ch["r_out"], ch["out_n"])
        ro_out_x, ro_out_y = _term(points, ch["r_out"], ch["adc_p"])
        wires.append((ch["out_n"], [(mx, my), (loop_x, my), (loop_x, oy), (ox, oy)]))
        wires.append((ch["out_n"], [(loop_x, oy), (rise_x, oy), (rise_x, ro_in_y), (ro_in_x, ro_in_y)]))
        port_p_x = _snap5(ro_out_x + s * 95.0)
        wires.append((ch["adc_p"], [(ro_out_x, ro_out_y), (port_p_x, ro_out_y)]))
        ports.append((ch["adc_p"], (port_p_x, ro_out_y), "OUT", int(s)))
        if ch["c_out"]:
            ctx, cty = _term(points, ch["c_out"], ch["adc_p"])
            cbx, cby = _term(points, ch["c_out"], gnd)
            wires.append((ch["adc_p"], [(ctx, cty), (ctx, ro_out_y)]))
            wires.append((gnd, [(cbx, cby), (cbx, cby - 15.0)]))
            flags.append((gnd, (cbx, cby - 15.0), "down"))

        # Input AC coupling: ext_in -> R_in -> C_ac -> inp -> U.IN+
        ri_ext_x, ri_ext_y = _term(points, ch["r_in"], ch["ext_in"])
        ri_mid_x, ri_mid_y = _term(points, ch["r_in"], ch["ac_mid"])
        ca_mid_x, ca_mid_y = _term(points, ch["c_ac"], ch["ac_mid"])
        ca_inp_x, ca_inp_y = _term(points, ch["c_ac"], ch["inp_n"])
        in_port_x = _snap5(ri_ext_x + s * 35.0)
        wires.append((ch["ext_in"], [(in_port_x, ri_ext_y), (ri_ext_x, ri_ext_y)]))
        ports.append((ch["ext_in"], (in_port_x, ri_ext_y), "IN", int(s)))
        if abs(ri_mid_y - ca_mid_y) > 0.1:
            mx_mid = _snap5(0.5 * (ri_mid_x + ca_mid_x))
            wires.append((ch["ac_mid"], [(ri_mid_x, ri_mid_y), (mx_mid, ri_mid_y), (mx_mid, ca_mid_y), (ca_mid_x, ca_mid_y)]))
        else:
            wires.append((ch["ac_mid"], [(ri_mid_x, ri_mid_y), (ca_mid_x, ca_mid_y)]))
        inp_turn_x = _snap5(ucx + s * 95.0)
        wires.append((ch["inp_n"], [(ca_inp_x, ca_inp_y), (inp_turn_x, ca_inp_y), (inp_turn_x, py), (px, py)]))
        if ch["r_bias"]:
            rbt_x, rbt_y = _term(points, ch["r_bias"], ch["inp_n"])
            rbb_x, rbb_y = _term(points, ch["r_bias"], ch["vref"])
            wires.append((ch["inp_n"], [(rbt_x, rbt_y), (rbt_x, ca_inp_y)]))
            wires.append((ch["vref"], [(rbb_x, rbb_y), (rbb_x, rbb_y - 15.0)]))
            ports.append((ch["vref"], (rbb_x, rbb_y - 15.0), "IN", -1 if s < 0 else 1))
        if ch["c_bias"]:
            cbt_x, cbt_y = _term(points, ch["c_bias"], ch["inp_n"])
            cbb_x, cbb_y = _term(points, ch["c_bias"], gnd)
            wires.append((ch["inp_n"], [(cbt_x, cbt_y), (cbt_x, ca_inp_y)]))
            wires.append((gnd, [(cbb_x, cbb_y), (cbb_x, cbb_y - 15.0)]))
            flags.append((gnd, (cbb_x, cbb_y - 15.0), "down"))

        # Bottom Reference RC lane: VCOM -> R_ref -> C_ref -> ADC_N
        if ch["r_ref"] and ch["adc_n"]:
            rr_v_x, rr_v_y = _term(points, ch["r_ref"], ch["vref"])
            rr_o_x, rr_o_y = _term(points, ch["r_ref"], ch["adc_n"])
            vref_port_x = _snap5(rr_v_x - s * 30.0)
            wires.append((ch["vref"], [(vref_port_x, rr_v_y), (rr_v_x, rr_v_y)]))
            ports.append((ch["vref"], (vref_port_x, rr_v_y), "IN", -int(s)))
            port_n_x = _snap5(rr_o_x + s * 95.0)
            wires.append((ch["adc_n"], [(rr_o_x, rr_o_y), (port_n_x, rr_o_y)]))
            ports.append((ch["adc_n"], (port_n_x, rr_o_y), "OUT", int(s)))
            if ch["c_ref"]:
                crt_x, crt_y = _term(points, ch["c_ref"], ch["adc_n"])
                crb_x, crb_y = _term(points, ch["c_ref"], gnd)
                wires.append((ch["adc_n"], [(crt_x, crt_y), (crt_x, rr_o_y)]))
                wires.append((gnd, [(crb_x, crb_y), (crb_x, crb_y - 15.0)]))
                flags.append((gnd, (crb_x, crb_y - 15.0), "down"))
    return wires, flags, ports


def wire_dual_opamp_diff(t: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    wires, flags, ports = [], [], []
    u_ref, gnd = t["u_ref"], t["gnd"]
    ucx = float(next(iter(points[u_ref].values()))["cx"])
    _wire_opamp_supply(t, points, wires, flags)
    for ch in t["channels"]:
        s = float(ch["side"])
        ox, oy = points[u_ref][ch["p_out"]]["x"], points[u_ref][ch["p_out"]]["y"]
        mx, my = points[u_ref][ch["p_inm"]]["x"], points[u_ref][ch["p_inm"]]["y"]
        px, py = points[u_ref][ch["p_inp"]]["x"], points[u_ref][ch["p_inp"]]["y"]

        # Output bar (x = ucx + s * 105): U.OUT -> R_fb -> C_fb -> top output AC cap C_out_ac -> R_out_ser -> R_out_pd -> OUT port
        out_bar_x = _snap5(ucx + s * 105.0)
        rfb_o_x, rfb_o_y = _term(points, ch["r_fb"], ch["out_n"])
        rfb_m_x, rfb_m_y = _term(points, ch["r_fb"], ch["inm_n"])
        cac_in_x, cac_in_y = _term(points, ch["c_out_ac"], ch["out_n"])
        cac_out_x, cac_out_y = _term(points, ch["c_out_ac"], ch["out_ac"])
        rser_in_x, rser_in_y = _term(points, ch["r_out_ser"], ch["out_ac"])
        rser_out_x, rser_out_y = _term(points, ch["r_out_ser"], ch["main_out"])
        out_ys = [oy, rfb_o_y, cac_in_y]
        wires.append((ch["out_n"], [(ox, oy), (out_bar_x, oy)]))
        wires.append((ch["out_n"], [(cac_in_x, cac_in_y), (out_bar_x, cac_in_y)]))
        wires.append((ch["out_n"], [(rfb_o_x, rfb_o_y), (out_bar_x, rfb_o_y)]))
        if ch["c_fb"]:
            cfb_o_x, cfb_o_y = _term(points, ch["c_fb"], ch["out_n"])
            out_ys.append(cfb_o_y)
            wires.append((ch["out_n"], [(cfb_o_x, cfb_o_y), (out_bar_x, cfb_o_y)]))
        wires.append((ch["out_n"], [(out_bar_x, min(out_ys)), (out_bar_x, max(out_ys))]))
        if abs(cac_out_y - rser_in_y) > 0.1:
            mx_ac = _snap5(0.5 * (cac_out_x + rser_in_x))
            wires.append((ch["out_ac"], [(cac_out_x, cac_out_y), (mx_ac, cac_out_y), (mx_ac, rser_in_y), (rser_in_x, rser_in_y)]))
        else:
            wires.append((ch["out_ac"], [(cac_out_x, cac_out_y), (rser_in_x, rser_in_y)]))
        out_port_x = _snap5(rser_out_x + s * 75.0)
        wires.append((ch["main_out"], [(rser_out_x, rser_out_y), (out_port_x, rser_out_y)]))
        ports.append((ch["main_out"], (out_port_x, rser_out_y), "OUT", int(s)))
        if ch["r_out_pd"]:
            pdt_x, pdt_y = _term(points, ch["r_out_pd"], ch["main_out"])
            pdb_x, pdb_y = _term(points, ch["r_out_pd"], gnd)
            wires.append((ch["main_out"], [(pdt_x, pdt_y), (pdt_x, rser_out_y)]))
            wires.append((gnd, [(pdb_x, pdb_y), (pdb_x, pdb_y - 15.0)]))
            flags.append((gnd, (pdb_x, pdb_y - 15.0), "down"))

        # Feedback bridge & inverting bar (x = s * 205): connect actual pin Ys orthogonally regardless of symbol origin!
        inm_bar_x = _snap5(ucx + s * 205.0)
        rm_in_x, rm_in_y = _term(points, ch["r_in_m"], ch["dac_n"])
        rm_op_x, rm_op_y = _term(points, ch["r_in_m"], ch["inm_n"])
        inm_ys = [my, rm_op_y, rfb_m_y]
        if ch["c_fb"]:
            cfb_m_x, cfb_m_y = _term(points, ch["c_fb"], ch["inm_n"])
            inm_ys.append(cfb_m_y)
            wires.append((ch["inm_n"], [(cfb_m_x, cfb_m_y), (inm_bar_x, cfb_m_y)]))
        wires.append((ch["inm_n"], [(mx, my), (inm_bar_x, my)]))
        wires.append((ch["inm_n"], [(rm_op_x, rm_op_y), (inm_bar_x, rm_op_y)]))
        wires.append((ch["inm_n"], [(rfb_m_x, rfb_m_y), (inm_bar_x, rfb_m_y)]))
        wires.append((ch["inm_n"], [(inm_bar_x, min(inm_ys)), (inm_bar_x, max(inm_ys))]))
        dn_port_x = _snap5(rm_in_x + s * 35.0)
        wires.append((ch["dac_n"], [(dn_port_x, rm_in_y), (rm_in_x, rm_in_y)]))
        ports.append((ch["dac_n"], (dn_port_x, rm_in_y), "IN", int(s)))

        # Non-inverting lane (y = -65): DAC_P -> R_in_p -> opp (R_vref + C_opp) -> U.IN+
        rp_in_x, rp_in_y = _term(points, ch["r_in_p"], ch["dac_p"])
        rp_op_x, rp_op_y = _term(points, ch["r_in_p"], ch["inp_n"])
        dp_port_x = _snap5(rp_in_x + s * 35.0)
        wires.append((ch["dac_p"], [(dp_port_x, rp_in_y), (rp_in_x, rp_in_y)]))
        ports.append((ch["dac_p"], (dp_port_x, rp_in_y), "IN", int(s)))
        opp_turn_x = _snap5(ucx + s * 90.0)
        wires.append((ch["inp_n"], [(rp_op_x, rp_op_y), (opp_turn_x, rp_op_y), (opp_turn_x, py), (px, py)]))
        if ch["r_vref"]:
            rvt_x, rvt_y = _term(points, ch["r_vref"], ch["inp_n"])
            rvb_x, rvb_y = _term(points, ch["r_vref"], ch["vref"])
            wires.append((ch["inp_n"], [(rvt_x, rvt_y), (rvt_x, rp_op_y)]))
            wires.append((ch["vref"], [(rvb_x, rvb_y), (rvb_x, rvb_y - 15.0)]))
            ports.append((ch["vref"], (rvb_x, rvb_y - 15.0), "IN", -1 if s < 0 else 1))
        if ch["c_opp"]:
            cot_x, cot_y = _term(points, ch["c_opp"], ch["inp_n"])
            cob_x, cob_y = _term(points, ch["c_opp"], gnd)
            wires.append((ch["inp_n"], [(cot_x, cot_y), (cot_x, rp_op_y)]))
            wires.append((gnd, [(cob_x, cob_y), (cob_x, cob_y - 15.0)]))
            flags.append((gnd, (cob_x, cob_y - 15.0), "down"))
    return wires, flags, ports


# =============================================================================
# Pattern 9: Stereo Headphone Amp (TPA6132A2 + AC Caps + Charge Pump + ESD + TRS)
# =============================================================================
def detect_headphone_amp(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    amps = [
        r for r, p in parts.items()
        if re.match(r"^U\d+$", r, re.I)
        and re.search(r"TPA6132|MAX97220", f"{p.get('mpn') or ''} {p.get('value') or ''}", re.I)
    ]
    if len(amps) != 1 or len(parts) < 10 or len(parts) > 20:
        return None
    u_ref = amps[0]
    up = {str(k): str(v).strip() for k, v in (parts[u_ref]["pins"] or {}).items()}
    if not {"1", "2", "3", "4", "5", "8", "9", "11", "13", "14", "16"} <= set(up):
        return None
    gnd = next((v for v in up.values() if _is_gnd(v)), "")
    vdd = up["14"]
    if not gnd or not _is_pwr(vdd):
        return None
    rows = _two_pin_rows(parts)
    in_caps: dict[str, tuple[str, str]] = {}
    for pk in ("1", "2", "3", "4"):
        pnet = up[pk]
        c_hit = next((r for r in rows if r.startswith("C") and pnet in rows[r].values()), None)
        if not c_hit:
            return None
        ext = next(v for v in rows[c_hit].values() if v != pnet)
        in_caps[pk] = (c_hit, ext)
    c_fly = next((r for r in rows if r.startswith("C") and {up["9"], up["11"]} == set(rows[r].values())), None)
    c_neg = next((r for r in rows if r.startswith("C") and {up["8"], gnd} == set(rows[r].values())), None)
    vdd_caps = sorted([r for r in rows if r.startswith("C") and {vdd, gnd} == set(rows[r].values())], key=_nat_key)
    r_en = next((r for r in rows if r.startswith("R") and {up["13"], gnd} == set(rows[r].values())), None)
    r_out_l = next((r for r in rows if r.startswith("R") and up["16"] in rows[r].values()), None)
    r_out_r = next((r for r in rows if r.startswith("R") and up["5"] in rows[r].values()), None)
    if not (c_fly and c_neg and r_out_l and r_out_r):
        return None
    hp_l = next(v for v in rows[r_out_l].values() if v != up["16"])
    hp_r = next(v for v in rows[r_out_r].values() if v != up["5"])
    esds = [r for r, p in parts.items() if "USBLC6" in f"{p.get('mpn') or ''} {p.get('value') or ''}".upper()]
    jacks = [r for r, p in parts.items() if re.match(r"^(CN|J)\d+$", r, re.I)]
    esd = esds[0] if len(esds) == 1 else None
    cn = jacks[0] if len(jacks) == 1 else None
    covered = {
        u_ref, c_fly, c_neg, *vdd_caps, r_out_l, r_out_r,
        *(c for c, _ in in_caps.values()),
        *([r_en] if r_en else []), *([esd] if esd else []), *([cn] if cn else []),
    }
    if covered != set(parts.keys()):
        return None

    placed: dict[str, tuple[float, float, int]] = {u_ref: (0.0, 0.0, 0)}
    # 4 Input AC coupling caps cleanly stacked Left of U9 (50 mil pitch -> zero C81/1uF label overlap!)
    for pk, cy in (("1", 110.0), ("2", 60.0), ("3", 10.0), ("4", -40.0)):
        c_ref, ext_n = in_caps[pk]
        _put_2p(placed, rows, c_ref, -190.0, cy, ext_n, horizontal=True)
    # VDD caps generously above U9 (y=+170 -> bottom AGND bus clears U9 top + designator by >65 mil!)
    for i, vc in enumerate(vdd_caps):
        _put_2p(placed, rows, vc, -20.0 + i * 65.0, 170.0, vdd)
    # Charge-pump caps & EN pulldown neatly below U9
    _put_2p(placed, rows, c_neg, -25.0, -115.0, up["8"])
    _put_2p(placed, rows, c_fly, 125.0, -115.0, up["11"])
    if r_en:
        _put_2p(placed, rows, r_en, 200.0, -115.0, up["13"])
    # Output series resistors -> bridged USBLC6 ESD -> TRS Jack strictly Left -> Right
    _put_2p(placed, rows, r_out_l, 200.0, 30.0, up["16"], horizontal=True)
    _put_2p(placed, rows, r_out_r, 200.0, -20.0, up["5"], horizontal=True)
    if esd:
        placed[esd] = (330.0, 10.0, 0)
    if cn:
        placed[cn] = (500.0, 10.0, 180)
    return placed, {
        "kind": "headphone_amp", "u_ref": u_ref, "vdd": vdd, "gnd": gnd, "up": up,
        "in_caps": in_caps, "c_fly": c_fly, "c_neg": c_neg, "vdd_caps": vdd_caps,
        "r_en": r_en, "r_out_l": r_out_l, "r_out_r": r_out_r, "hp_l": hp_l, "hp_r": hp_r,
        "esd": esd, "cn": cn,
    }


def wire_headphone_amp(t: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    wires, flags, ports = [], [], []
    u_ref, vdd, gnd, up = t["u_ref"], t["vdd"], t["gnd"], t["up"]
    ucx = float(next(iter(points[u_ref].values()))["cx"])
    u_top_y = max(float(pv["y"]) for pv in points[u_ref].values())
    u_bot_y = min(float(pv["y"]) for pv in points[u_ref].values())

    # 1. Left input AC caps -> Pins 1..4 (monotonically descending, C84 turns at px-80 clear of OUTR/G0!)
    step_offs = {"1": 20.0, "2": 35.0, "3": 0.0, "4": 80.0}
    for pk in ("1", "2", "3", "4"):
        c_ref, ext_n = t["in_caps"][pk]
        pnet = up[pk]
        clx, cly = _term(points, c_ref, ext_n)
        crx, cry = _term(points, c_ref, pnet)
        px, py = float(points[u_ref][pk]["x"]), float(points[u_ref][pk]["y"])
        port_x = _snap5(clx - 35.0)
        wires.append((ext_n, [(port_x, cly), (clx, cly)]))
        ports.append((ext_n, (port_x, cly), "IN", -1))
        if abs(cry - py) < 0.5:
            wires.append((pnet, [(crx, cry), (px, py)]))
        else:
            step_x = _snap5(px - step_offs[pk])
            wires.append((pnet, [(crx, cry), (step_x, cry), (step_x, py), (px, py)]))

    # 2. VDD decoupling comb generously above U9 (bottom AGND bus also collects Pin 17 EP!)
    comb_gnd_y: float | None = None
    comb_gnd_max_x: float | None = None
    if t["vdd_caps"]:
        top_y = _snap5(max(_term(points, c, vdd)[1] for c in t["vdd_caps"]) + 15.0)
        bot_y = _snap5(min(_term(points, c, gnd)[1] for c in t["vdd_caps"]) - 15.0)
        comb_gnd_y = bot_y
        txs, bxs = [], []
        for c in t["vdd_caps"]:
            tx, ty = _term(points, c, vdd)
            bx, by = _term(points, c, gnd)
            wires.append((vdd, [(tx, ty), (tx, top_y)]))
            wires.append((gnd, [(bx, by), (bx, bot_y)]))
            txs.append(tx)
            bxs.append(bx)
        comb_gnd_max_x = max(bxs)
        if len(txs) >= 2:
            wires.append((vdd, [(min(txs), top_y), (max(txs), top_y)]))
            wires.append((gnd, [(min(bxs), bot_y), (max(bxs), bot_y)]))
        wires.append((vdd, [(min(txs), top_y), (min(txs), top_y + 15.0)]))
        flags.append((vdd, (min(txs), top_y + 15.0), "up"))
        wires.append((gnd, [(min(bxs), bot_y), (min(bxs), bot_y - 15.0)]))
        flags.append((gnd, (min(bxs), bot_y - 15.0), "down"))

    # 3. Charge-pump caps (C_neg on Pin 8 HPVSS, C_fly on Pin 11/9 CPP/CPN) + EN pulldown R_en
    p8x, p8y = float(points[u_ref]["8"]["x"]), float(points[u_ref]["8"]["y"])
    cntx, cnty = _term(points, t["c_neg"], up["8"])
    cnbx, cnby = _term(points, t["c_neg"], gnd)
    cneg_gnd_y = _snap5(cnby - 15.0)
    wires.append((up["8"], [(p8x, p8y), (p8x - 10.0, p8y), (p8x - 10.0, cnty + 15.0), (cntx, cnty + 15.0), (cntx, cnty)]))
    wires.append((gnd, [(cnbx, cnby), (cnbx, cneg_gnd_y)]))
    flags.append((gnd, (cnbx, cneg_gnd_y), "down"))

    p11x, p11y = float(points[u_ref]["11"]["x"]), float(points[u_ref]["11"]["y"])
    p9x, p9y = float(points[u_ref]["9"]["x"]), float(points[u_ref]["9"]["y"])
    cftx, cfty = _term(points, t["c_fly"], up["11"])
    cfbx, cfby = _term(points, t["c_fly"], up["9"])
    wires.append((up["11"], [(p11x, p11y), (cftx, p11y), (cftx, cfty)]))
    wires.append((up["9"], [(p9x, p9y), (p9x + 35.0, p9y), (p9x + 35.0, cfby - 15.0), (cfbx, cfby - 15.0), (cfbx, cfby)]))

    p13x, p13y = float(points[u_ref]["13"]["x"]), float(points[u_ref]["13"]["y"])
    if t["r_en"]:
        entx, enty = _term(points, t["r_en"], up["13"])
        enbx, enby = _term(points, t["r_en"], gnd)
        en_y = _snap5(enty + 20.0)
        wires.append((up["13"], [(p13x, p13y), (p13x + 55.0, p13y), (p13x + 55.0, en_y), (entx + 30.0, en_y)]))
        wires.append((up["13"], [(entx, enty), (entx, en_y)]))
        ports.append((up["13"], (entx + 30.0, en_y), "IN", 1))
        wires.append((gnd, [(enbx, enby), (enbx, enby - 15.0)]))
        flags.append((gnd, (enbx, enby - 15.0), "down"))

    # 4. Zero-overlap trunked Power & GND routing on U9 (ZERO stacked flags on 10-mil pin bank!)
    right_gnd_pins: list[tuple[str, float, float]] = []
    right_vdd_pins: list[tuple[str, float, float]] = []
    for pk, pv in points[u_ref].items():
        pnet = str(pv["net"]).strip()
        if not _is_conn(pnet):
            continue
        px, py = float(pv["x"]), float(pv["y"])
        if px >= ucx:
            if _is_gnd(pnet):
                if pk == "17" and comb_gnd_y is not None and comb_gnd_max_x is not None:
                    # Tie top-most Pin 17 (EP) cleanly UP directly into C87/C88 bottom AGND bus!
                    ep_x = _snap5(px + 20.0)
                    wires.append((pnet, [(px, py), (ep_x, py), (ep_x, comb_gnd_y), (comb_gnd_max_x, comb_gnd_y)]))
                else:
                    right_gnd_pins.append((pnet, px, py))
            elif pnet.upper() == vdd.upper():
                right_vdd_pins.append((pnet, px, py))
        else:
            if _is_gnd(pnet):
                # Left GND pin (e.g. Pin 7 G1=AGND): drop cleanly at px-25 straight into C_neg bottom AGND bus!
                gx_drop = _snap5(px - 25.0)
                wires.append((pnet, [(px, py), (gx_drop, py), (gx_drop, cneg_gnd_y), (cnbx, cneg_gnd_y)]))
            elif pnet.upper() == vdd.upper():
                # Left VDD pin (e.g. Pin 6 G0=VDDA): route to open pocket below C84 (zero overlap!)
                vx_drop = _snap5(px - 60.0)
                vy_low = _snap5(u_bot_y - 50.0)
                vx_flag = _snap5(vx_drop - 20.0)
                wires.append((pnet, [(px, py), (vx_drop, py), (vx_drop, vy_low), (vx_flag, vy_low), (vx_flag, vy_low + 15.0)]))
                flags.append((pnet, (vx_flag, vy_low + 15.0), "up"))

    if right_gnd_pins:
        g_trunk_x = _snap5(max(px for _, px, _ in right_gnd_pins) + 15.0)
        g_top_y = max(py for _, _, py in right_gnd_pins)
        g_flag_y = _snap5(u_bot_y - 40.0)
        for pnet, px, py in right_gnd_pins:
            wires.append((pnet, [(px, py), (g_trunk_x, py)]))
        wires.append((right_gnd_pins[0][0], [(g_trunk_x, g_top_y), (g_trunk_x, g_flag_y)]))
        flags.append((right_gnd_pins[0][0], (g_trunk_x, g_flag_y), "down"))

    if right_vdd_pins:
        v_trunk_x = _snap5(max(px for _, px, _ in right_vdd_pins) + 35.0)
        v_bot_y = min(py for _, _, py in right_vdd_pins)
        v_flag_y = _snap5(u_top_y + 45.0)
        for pnet, px, py in right_vdd_pins:
            wires.append((pnet, [(px, py), (v_trunk_x, py)]))
        wires.append((right_vdd_pins[0][0], [(v_trunk_x, v_bot_y), (v_trunk_x, v_flag_y)]))
        flags.append((right_vdd_pins[0][0], (v_trunk_x, v_flag_y), "up"))

    # 5. Outputs OUTL (Pin 16) -> R_out_l & OUTR (Pin 5) -> R_out_r -> bridged ESD -> TRS Jack
    p16x, p16y = float(points[u_ref]["16"]["x"]), float(points[u_ref]["16"]["y"])
    rllx, rlly = _term(points, t["r_out_l"], up["16"])
    rlrx, rlry = _term(points, t["r_out_l"], t["hp_l"])
    if abs(p16y - rlly) < 0.5:
        wires.append((up["16"], [(p16x, p16y), (rllx, rlly)]))
    else:
        wires.append((up["16"], [(p16x, p16y), (p16x + 65.0, p16y), (p16x + 65.0, rlly), (rllx, rlly)]))

    p5x, p5y = float(points[u_ref]["5"]["x"]), float(points[u_ref]["5"]["y"])
    rrlx, rrly = _term(points, t["r_out_r"], up["5"])
    rrrx, rrry = _term(points, t["r_out_r"], t["hp_r"])
    under_y = _snap5(min(cnby, cfby) - 40.0)
    wires.append((up["5"], [(p5x, p5y), (p5x - 40.0, p5y), (p5x - 40.0, under_y), (rrlx - 15.0, under_y), (rrlx - 15.0, rrly), (rrlx, rrly)]))

    if t["esd"]:
        esd = t["esd"]
        def _ep(net: str, right: bool) -> tuple[float, float]:
            cs = sorted([pv for pv in points[esd].values() if pv["net"].upper() == net.upper()], key=lambda q: q["x"])
            pv = cs[-1] if right else cs[0]
            return float(pv["x"]), float(pv["y"])
        elx, ely = _ep(t["hp_l"], False)
        erx, ery = _ep(t["hp_l"], True)
        flx, fly = _ep(t["hp_r"], False)
        frx, fry = _ep(t["hp_r"], True)
        # Continuous bridge on USBLC6 -> ZERO duplicate `<->` ports on AUD_HP_OUT_L / AUD_HP_OUT_R!
        wire_usblc6_bridge(esd, points, wires, flags, gnd_drop=45.0, pwr_rise=55.0)
        wires.append((t["hp_l"], [(rlrx, rlry), (elx - 35.0, rlry), (elx - 35.0, ely), (elx, ely)]))
        wires.append((t["hp_r"], [(rrrx, rrry), (flx - 45.0, rrry), (flx - 45.0, fly), (flx, fly)]))
        if t["cn"]:
            clx, cly = _term(points, t["cn"], t["hp_l"])
            crx, cry = _term(points, t["cn"], t["hp_r"])
            cgx, cgy = _term(points, t["cn"], gnd)
            # Separate VDD (+20), hp_r (+45), hp_l (+60) by >=15 mil so zero corners or labels ever collide!
            wires.append((t["hp_l"], [(erx, ery), (erx + 60.0, ery), (erx + 60.0, cly), (clx, cly)]))
            wires.append((t["hp_r"], [(frx, fry), (frx + 45.0, fry), (frx + 45.0, cry), (crx, cry)]))
            wires.append((gnd, [(cgx, cgy), (cgx - 15.0, cgy), (cgx - 15.0, cgy - 25.0)]))
            flags.append((gnd, (cgx - 15.0, cgy - 25.0), "down"))
    return wires, flags, ports


# =============================================================================
# Pattern 10: Opto-Isolated MIDI IN/OUT (Strict 2-Lane Left->Right)
# =============================================================================
def detect_midi_opto(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    optos = [
        r for r, p in parts.items()
        if re.match(r"^U\d+$", r, re.I)
        and re.search(r"6N137|H11L1|PC900|TLP2361", f"{p.get('mpn') or ''} {p.get('value') or ''}", re.I)
    ]
    if len(optos) != 1 or len(parts) < 6 or len(parts) > 16:
        return None
    u_ref = optos[0]
    up = {str(k): str(v).strip() for k, v in (parts[u_ref]["pins"] or {}).items()}
    if not {"2", "3", "5", "6", "8"} <= set(up):
        return None
    anode, cathode, gnd, rx_net, vdd = up["2"], up["3"], up["5"], up["6"], up["8"]
    if not _is_gnd(gnd) or not _is_pwr(vdd):
        return None
    rows = _two_pin_rows(parts)
    r_in = next((r for r in rows if r.startswith("R") and anode in rows[r].values() and not _is_gnd(next(v for v in rows[r].values() if v != anode))), None)
    d_prot = next((r for r in rows if r.startswith("D") and {anode, cathode} == set(rows[r].values())), None)
    r_pu = next((r for r in rows if r.startswith("R") and {vdd, rx_net} == set(rows[r].values())), None)
    c_vdd = next((r for r in rows if r.startswith("C") and {vdd, gnd} == set(rows[r].values())), None)
    if not (r_in and r_pu):
        return None
    ring_in = next(v for v in rows[r_in].values() if v != anode)
    jacks = [r for r in parts if re.match(r"^(CN|J)\d+$", r, re.I)]
    cn_in = next((j for j in jacks if ring_in in (parts[j]["pins"] or {}).values()), None)
    cn_out = next((j for j in jacks if j != cn_in), None)
    esds = [r for r, p in parts.items() if "USBLC6" in f"{p.get('mpn') or ''} {p.get('value') or ''}".upper()]
    esd_in = next((e for e in esds if ring_in in (parts[e]["pins"] or {}).values()), None)
    esd_out = next((e for e in esds if e != esd_in), None)
    # MIDI OUT resistors
    out_r_vdd = out_r_tx = out_ring = out_tip = tx_net = None
    if cn_out:
        co_nets = {str(v).strip() for v in (parts[cn_out]["pins"] or {}).values() if _is_conn(str(v)) and not _is_gnd(str(v))}
        for r in rows:
            if not r.startswith("R") or r in {r_in, r_pu}:
                continue
            vals = set(rows[r].values())
            hit = vals & co_nets
            if hit:
                n_jack = next(iter(hit))
                n_other = next(v for v in vals if v != n_jack)
                if n_other.upper() == vdd.upper():
                    out_r_vdd, out_ring = r, n_jack
                else:
                    out_r_tx, out_tip, tx_net = r, n_jack, n_other
    covered = {
        u_ref, r_in, r_pu,
        *([d_prot] if d_prot else []), *([c_vdd] if c_vdd else []),
        *([cn_in] if cn_in else []), *([esd_in] if esd_in else []),
        *([cn_out] if cn_out else []), *([esd_out] if esd_out else []),
        *([out_r_vdd] if out_r_vdd else []), *([out_r_tx] if out_r_tx else []),
    }
    if covered != set(parts.keys()):
        return None

    placed: dict[str, tuple[float, float, int]] = {}
    # Top Lane (y = +75): MIDI IN (CN_in -> bridged ESD_in -> R_in + D_prot -> U12 6N137 -> R_pu + C_vdd -> USART_RX)
    if cn_in:
        placed[cn_in] = (-280.0, 75.0, 0)
    if esd_in:
        placed[esd_in] = (-145.0, 75.0, 0)
    _put_2p(placed, rows, r_in, -10.0, 85.0, ring_in, horizontal=True)
    if d_prot:
        _put_2p(placed, rows, d_prot, 55.0, 75.0, anode)
    placed[u_ref] = (155.0, 75.0, 0)
    _put_2p(placed, rows, r_pu, 240.0, 105.0, vdd)
    if c_vdd:
        _put_2p(placed, rows, c_vdd, 290.0, 105.0, vdd)

    # Bottom Lane (y = -95): MIDI OUT (TIP top aligned with D6.1; RING bottom aligned with D6.3 -> 0 crossings!)
    if out_r_tx and tx_net:
        _put_2p(placed, rows, out_r_tx, -130.0, -75.0, tx_net, horizontal=True)
    if out_r_vdd and out_ring:
        _put_2p(placed, rows, out_r_vdd, -130.0, -120.0, vdd, horizontal=True)
    if esd_out:
        placed[esd_out] = (15.0, -95.0, 0)
    if cn_out:
        placed[cn_out] = (195.0, -95.0, 180)

    return placed, {
        "kind": "midi_opto", "u_ref": u_ref, "anode": anode, "cathode": cathode,
        "ring_in": ring_in, "gnd": gnd, "vdd": vdd, "rx_net": rx_net,
        "r_in": r_in, "d_prot": d_prot, "r_pu": r_pu, "c_vdd": c_vdd,
        "cn_in": cn_in, "esd_in": esd_in, "cn_out": cn_out, "esd_out": esd_out,
        "out_r_vdd": out_r_vdd, "out_r_tx": out_r_tx, "out_ring": out_ring, "out_tip": out_tip, "tx_net": tx_net,
    }


def wire_midi_opto(t: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    wires, flags, ports = [], [], []
    u_ref, gnd, vdd = t["u_ref"], t["gnd"], t["vdd"]

    def _ep(esd: str, net: str, right: bool) -> tuple[float, float]:
        cs = sorted([pv for pv in points[esd].values() if pv["net"].upper() == net.upper()], key=lambda q: q["x"])
        pv = cs[-1] if right else cs[0]
        return pv["x"], pv["y"]

    # Top Lane: MIDI IN
    ring_in, cathode, anode = t["ring_in"], t["cathode"], t["anode"]
    rilx, rily = _term(points, t["r_in"], ring_in)
    rirx, riry = _term(points, t["r_in"], anode)
    p2x, p2y = points[u_ref]["2"]["x"], points[u_ref]["2"]["y"]
    p3x, p3y = points[u_ref]["3"]["x"], points[u_ref]["3"]["y"]
    if t["cn_in"] and t["esd_in"]:
        cn, esd = t["cn_in"], t["esd_in"]
        crx, cry = _term(points, cn, ring_in)
        ctx, cty = _term(points, cn, cathode)
        cgx, cgy = _term(points, cn, gnd)
        wires.append((gnd, [(cgx, cgy), (cgx + 15.0, cgy), (cgx + 15.0, cgy - 15.0)]))
        flags.append((gnd, (cgx + 15.0, cgy - 15.0), "down"))
        er_lx, er_ly = _ep(esd, ring_in, False)
        er_rx, er_ry = _ep(esd, ring_in, True)
        ec_lx, ec_ly = _ep(esd, cathode, False)
        ec_rx, ec_ry = _ep(esd, cathode, True)
        mx = _snap5(0.5 * (crx + er_lx - 20.0))
        wires.append((ring_in, [(crx, cry), (mx, cry), (mx, er_ly), (er_lx, er_ly)]))
        wires.append((cathode, [(ctx, cty), (mx - 10.0, cty), (mx - 10.0, ec_ly), (ec_lx, ec_ly)]))
        wire_usblc6_bridge(esd, points, wires, flags, gnd_drop=45.0, pwr_rise=50.0)
        wires.append((ring_in, [(er_rx, er_ry), (rilx - 15.0, er_ry), (rilx - 15.0, rily), (rilx, rily)]))
        # Cathode passes cleanly underneath R_in (turn at ec_rx+35, 15 mil clear of VDD at evx+20!) -> D_prot & U12.3
        cath_y = _snap5(min(ec_ry, p3y) - 10.0)
        wires.append((cathode, [(ec_rx, ec_ry), (ec_rx + 35.0, ec_ry), (ec_rx + 35.0, cath_y), (p3x - 15.0, cath_y), (p3x - 15.0, p3y), (p3x, p3y)]))
    else:
        wires.append((cathode, [(p3x - 35.0, p3y), (p3x, p3y)]))
        cath_y = p3y

    wires.append((anode, [(rirx, riry), (p2x, riry), (p2x, p2y)]))
    if t["d_prot"]:
        dtx, dty = _term(points, t["d_prot"], anode)
        dbx, dby = _term(points, t["d_prot"], cathode)
        wires.append((anode, [(dtx, dty), (dtx, riry)]))
        wires.append((cathode, [(dbx, dby), (dbx, cath_y)]))

    # U12 right side: Pin 8/7 (VDD), Pin 6 (USART_RX + R_pu), Pin 5 (GND)
    p8x, p8y = points[u_ref]["8"]["x"], points[u_ref]["8"]["y"]
    p6x, p6y = points[u_ref]["6"]["x"], points[u_ref]["6"]["y"]
    p5x, p5y = points[u_ref]["5"]["x"], points[u_ref]["5"]["y"]
    rputx, rputy = _term(points, t["r_pu"], vdd)
    rpubx, rpuby = _term(points, t["r_pu"], t["rx_net"])
    vdd_top_y = _snap5(max(p8y, rputy) + 15.0)
    wires.append((vdd, [(p8x, p8y), (p8x + 15.0, p8y), (p8x + 15.0, vdd_top_y), (rputx, vdd_top_y)]))
    if "7" in points[u_ref] and points[u_ref]["7"]["net"].upper() == vdd.upper():
        p7x, p7y = points[u_ref]["7"]["x"], points[u_ref]["7"]["y"]
        wires.append((vdd, [(p7x, p7y), (p8x + 15.0, p7y), (p8x + 15.0, p8y)]))
    wires.append((vdd, [(rputx, rputy), (rputx, vdd_top_y)]))
    if t["c_vdd"]:
        cvtx, cvty = _term(points, t["c_vdd"], vdd)
        cvbx, cvby = _term(points, t["c_vdd"], gnd)
        wires.append((vdd, [(rputx, vdd_top_y), (cvtx, vdd_top_y)]))
        wires.append((vdd, [(cvtx, cvty), (cvtx, vdd_top_y)]))
        wires.append((gnd, [(cvbx, cvby), (cvbx, cvby - 15.0)]))
        flags.append((gnd, (cvbx, cvby - 15.0), "down"))
    wires.append((vdd, [(rputx, vdd_top_y), (rputx, vdd_top_y + 15.0)]))
    flags.append((vdd, (rputx, vdd_top_y + 15.0), "up"))
    wires.append((t["rx_net"], [(p6x, p6y), (rpubx, p6y), (rpubx, rpuby)]))
    wires.append((t["rx_net"], [(rpubx, p6y), (rpubx + 35.0, p6y)]))
    ports.append((t["rx_net"], (rpubx + 35.0, p6y), "OUT", 1))
    wires.append((gnd, [(p5x, p5y), (p5x + 15.0, p5y), (p5x + 15.0, p5y - 15.0)]))
    flags.append((gnd, (p5x + 15.0, p5y - 15.0), "down"))

    # Bottom Lane: MIDI OUT
    if t["out_r_tx"] and t["out_r_vdd"] and t["esd_out"] and t["cn_out"]:
        tx_net, out_tip, out_ring = t["tx_net"], t["out_tip"], t["out_ring"]
        esd, cn = t["esd_out"], t["cn_out"]
        rtlx, rtly = _term(points, t["out_r_tx"], tx_net)
        rtrx, rtry = _term(points, t["out_r_tx"], out_tip)
        wires.append((tx_net, [(rtlx - 35.0, rtly), (rtlx, rtly)]))
        ports.append((tx_net, (rtlx - 35.0, rtly), "IN", -1))
        rvlx, rvly = _term(points, t["out_r_vdd"], vdd)
        rvrx, rvry = _term(points, t["out_r_vdd"], out_ring)
        wires.append((vdd, [(rvlx, rvly), (rvlx - 15.0, rvly), (rvlx - 15.0, rvly + 15.0)]))
        flags.append((vdd, (rvlx - 15.0, rvly + 15.0), "up"))
        et_lx, et_ly = _ep(esd, out_tip, False)
        et_rx, et_ry = _ep(esd, out_tip, True)
        er_lx, er_ly = _ep(esd, out_ring, False)
        er_rx, er_ry = _ep(esd, out_ring, True)
        wires.append((out_tip, [(rtrx, rtry), (et_lx - 35.0, rtry), (et_lx - 35.0, et_ly), (et_lx, et_ly)]))
        wires.append((out_ring, [(rvrx, rvry), (er_lx - 45.0, rvry), (er_lx - 45.0, er_ly), (er_lx, er_ly)]))
        wire_usblc6_bridge(esd, points, wires, flags, gnd_drop=45.0, pwr_rise=50.0)
        ctx, cty = _term(points, cn, out_tip)
        crx, cry = _term(points, cn, out_ring)
        cgx, cgy = _term(points, cn, gnd)
        # Separate VDD (+20), out_ring (+45), out_tip (+60) by >=15 mil so zero corners ever touch!
        wires.append((out_tip, [(et_rx, et_ry), (et_rx + 60.0, et_ry), (et_rx + 60.0, cty), (ctx, cty)]))
        wires.append((out_ring, [(er_rx, er_ry), (er_rx + 45.0, er_ry), (er_rx + 45.0, cry), (crx, cry)]))
        wires.append((gnd, [(cgx, cgy), (cgx - 15.0, cgy), (cgx - 15.0, cgy - 20.0)]))
        flags.append((gnd, (cgx - 15.0, cgy - 20.0), "down"))
    return wires, flags, ports


# =============================================================================
# Pattern 11: Compact Analog Multiplexer (CD74HC4051M + Decap + Output RC)
# =============================================================================
def detect_analog_mux(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    muxes = [
        r for r, p in parts.items()
        if re.match(r"^U\d+$", r, re.I)
        and re.search(r"74HC4051|CD4051", f"{p.get('mpn') or ''} {p.get('value') or ''}", re.I)
    ]
    if len(muxes) != 1 or len(parts) < 2 or len(parts) > 8:
        return None
    u_ref = muxes[0]
    up = {str(k): str(v).strip() for k, v in (parts[u_ref]["pins"] or {}).items()}
    if not {"3", "6", "8", "16"} <= set(up):
        return None
    com_net, en_net, gnd, vcc = up["3"], up["6"], up["8"], up["16"]
    if not _is_gnd(gnd) or not _is_pwr(vcc):
        return None
    rows = _two_pin_rows(parts)
    c_vcc = next((r for r in rows if r.startswith("C") and {vcc, gnd} == set(rows[r].values())), None)
    r_en = next((r for r in rows if r.startswith("R") and en_net in rows[r].values() and any(_is_pwr(v) or _is_gnd(v) for v in rows[r].values())), None)
    r_out = next((r for r in rows if r.startswith("R") and com_net in rows[r].values() and not any(_is_gnd(v) for v in rows[r].values())), None)
    out_net = next((v for v in rows[r_out].values() if v != com_net), "") if r_out else ""
    c_out = next((r for r in rows if r.startswith("C") and out_net and {out_net, gnd} == set(rows[r].values())), None)
    covered = {u_ref, *([c_vcc] if c_vcc else []), *([r_en] if r_en else []), *([r_out] if r_out else []), *([c_out] if c_out else [])}
    if covered != set(parts.keys()):
        return None
    placed: dict[str, tuple[float, float, int]] = {u_ref: (0.0, 0.0, 0)}
    if c_vcc:
        # Raised to y=+135, x=+85 so bottom AGND flag clears U11 Pin 16 VDDA flag by >25 mil!
        _put_2p(placed, rows, c_vcc, 85.0, 135.0, vcc)
    if r_en:
        r_en_rail = next(v for v in rows[r_en].values() if v != en_net)
        _put_2p(placed, rows, r_en, -75.0, 135.0, r_en_rail if _is_pwr(r_en_rail) else en_net)
    if r_out:
        _put_2p(placed, rows, r_out, -40.0, -95.0, com_net, horizontal=True)
    if c_out:
        _put_2p(placed, rows, c_out, 35.0, -130.0, out_net)
    return placed, {
        "kind": "analog_mux", "u_ref": u_ref, "com_net": com_net, "en_net": en_net,
        "gnd": gnd, "vcc": vcc, "c_vcc": c_vcc, "r_en": r_en,
        "r_out": r_out, "out_net": out_net, "c_out": c_out,
    }


def wire_analog_mux(t: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    wires, flags, ports = [], [], []
    u_ref, gnd, vcc = t["u_ref"], t["gnd"], t["vcc"]
    ucx = float(next(iter(points[u_ref].values()))["cx"])
    gnd_by_side: dict[int, list[tuple[str, float, float]]] = {-1: [], 1: []}
    for pk, pv in points[u_ref].items():
        pnet = str(pv["net"]).strip()
        if not _is_conn(pnet):
            continue
        px, py = float(pv["x"]), float(pv["y"])
        side = 1 if px >= ucx else -1
        if _is_gnd(pnet):
            gnd_by_side[side].append((pnet, px, py))
        elif pnet.upper() == vcc.upper():
            ox = _snap5(px + side * 15.0)
            wires.append((pnet, [(px, py), (ox, py), (ox, py + 20.0)]))
            flags.append((pnet, (ox, py + 20.0), "up"))
        elif pk == "3" and t["r_out"]:
            rlx, rly = _term(points, t["r_out"], t["com_net"])
            rrx, rry = _term(points, t["r_out"], t["out_net"])
            wires.append((pnet, [(px, py), (px - 50.0, py), (px - 50.0, rly), (rlx, rly)]))
            port_x = _snap5(rrx + 80.0)
            wires.append((t["out_net"], [(rrx, rry), (port_x, rry)]))
            ports.append((t["out_net"], (port_x, rry), "OUT", 1))
            if t["c_out"]:
                ctx, cty = _term(points, t["c_out"], t["out_net"])
                cbx, cby = _term(points, t["c_out"], gnd)
                wires.append((t["out_net"], [(ctx, cty), (ctx, rry)]))
                wires.append((gnd, [(cbx, cby), (cbx, cby - 15.0)]))
                flags.append((gnd, (cbx, cby - 15.0), "down"))
        elif pk == "6" and t["r_en"]:
            retx, rety = _term(points, t["r_en"], t["en_net"])
            r_rail = next(v["net"] for v in points[t["r_en"]].values() if v["net"].upper() != t["en_net"].upper())
            rtx, rty = _term(points, t["r_en"], r_rail)
            wires.append((pnet, [(px, py), (px - 35.0, py), (px - 35.0, rety - 10.0), (retx, rety - 10.0), (retx, rety)]))
            wires.append((pnet, [(retx, rety - 10.0), (retx + 30.0, rety - 10.0)]))
            ports.append((pnet, (retx + 30.0, rety - 10.0), "IN", 1))
            wires.append((r_rail, [(rtx, rty), (rtx, rty + (15.0 if _is_pwr(r_rail) else -15.0))]))
            flags.append((r_rail, (rtx, rty + (15.0 if _is_pwr(r_rail) else -15.0)), "up" if _is_pwr(r_rail) else "down"))
        else:
            tx = _snap5(px + side * 25.0)
            wires.append((pnet, [(px, py), (tx, py)]))
            ports.append((pnet, (tx, py), "IN" if side < 0 else "BI", side))
    # Merge adjacent same-side GND/VEE pins (e.g. Pin 7 VEE & Pin 8 GND) onto ONE clean GND flag!
    for side, plist in gnd_by_side.items():
        if not plist:
            continue
        ox = _snap5(plist[0][1] + side * 15.0)
        y_hi = max(py for _, _, py in plist)
        y_lo = min(py for _, _, py in plist)
        for pnet, px, py in plist:
            wires.append((pnet, [(px, py), (ox, py)]))
        if abs(y_hi - y_lo) > 0.1:
            wires.append((plist[0][0], [(ox, y_hi), (ox, y_lo)]))
        fy = _snap5(y_lo - 20.0)
        wires.append((plist[0][0], [(ox, y_lo), (ox, fy)]))
        flags.append((plist[0][0], (ox, fy), "down"))
    if t["c_vcc"]:
        ctx, cty = _term(points, t["c_vcc"], vcc)
        cbx, cby = _term(points, t["c_vcc"], gnd)
        wires.append((vcc, [(ctx, cty), (ctx, cty + 15.0)]))
        flags.append((vcc, (ctx, cty + 15.0), "up"))
        wires.append((gnd, [(cbx, cby), (cbx, cby - 15.0)]))
        flags.append((gnd, (cbx, cby - 15.0), "down"))
    return wires, flags, ports


# =============================================================================
# Pattern 12: Decoupled VBUS / Power Protection, Filter & Sense Divider
# =============================================================================
def detect_vbus_protection(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    """Detect a clean single-row series protection (Fuse/Diode) + shunt TVS/Caps + optional sense divider."""
    if not (3 <= len(parts) <= 10):
        return None
    rows = _two_pin_rows(parts)
    if set(rows.keys()) != set(parts.keys()):
        return None
    fuses = sorted(
        [r for r in rows if r.startswith("F") and not any(_is_gnd(v) for v in rows[r].values())],
        key=_nat_key,
    )
    if len(fuses) != 1:
        return None
    f_ref = fuses[0]
    f_nets = list(rows[f_ref].values())
    if len(f_nets) != 2:
        return None
    # Pick vin vs vout: whichever side has more downstream shunts (TVS/caps/resistors) is vout
    gnd_cands = [v for r in rows for v in rows[r].values() if _is_gnd(v)]
    if not gnd_cands:
        return None
    gnd = gnd_cands[0]

    def _shunt_score(net: str) -> int:
        nu = net.upper()
        return sum(1 for r, ep in rows.items() if r != f_ref and nu in {v.upper() for v in ep.values()})

    a_net, b_net = f_nets[0], f_nets[1]
    if _shunt_score(a_net) > _shunt_score(b_net):
        vout, vin = a_net, b_net
    else:
        vin, vout = a_net, b_net

    caps_in = sorted([r for r in rows if r.startswith("C") and {v.upper() for v in rows[r].values()} == {vin.upper(), gnd.upper()}], key=_nat_key)
    tvs_out = sorted([r for r in rows if r.startswith(("D", "TVS")) and {v.upper() for v in rows[r].values()} == {vout.upper(), gnd.upper()}], key=_nat_key)
    caps_out = sorted([r for r in rows if r.startswith("C") and {v.upper() for v in rows[r].values()} == {vout.upper(), gnd.upper()}], key=_nat_key)

    vs_div: tuple[str, str, str] | None = None
    for r_top in sorted(rows, key=_nat_key):
        if not r_top.startswith("R"):
            continue
        vals = list(rows[r_top].values())
        if vout.upper() in {v.upper() for v in vals}:
            mid_n = next((v for v in vals if v.upper() != vout.upper()), "")
            if mid_n and not _is_gnd(mid_n):
                r_bot = next(
                    (rb for rb in sorted(rows, key=_nat_key)
                     if rb.startswith("R") and rb != r_top and {v.upper() for v in rows[rb].values()} == {mid_n.upper(), gnd.upper()}),
                    None,
                )
                if r_bot:
                    vs_div = (r_top, r_bot, mid_n)
                    break

    covered = {f_ref, *caps_in, *tvs_out, *caps_out, *([vs_div[0], vs_div[1]] if vs_div else [])}
    if covered != set(parts.keys()):
        return None

    placed: dict[str, tuple[float, float, int]] = {}
    cur_x = 0.0
    for ci in caps_in:
        _put_2p(placed, rows, ci, cur_x, -10.0, vin)
        cur_x += 65.0
    _put_2p(placed, rows, f_ref, cur_x + 25.0, 45.0, vin, horizontal=True)
    shunt_x = cur_x + 110.0
    for tv in tvs_out:
        _put_2p(placed, rows, tv, shunt_x, -10.0, vout)
        shunt_x += 65.0
    for co in caps_out:
        _put_2p(placed, rows, co, shunt_x, -10.0, vout)
        shunt_x += 65.0
    if vs_div:
        _put_2p(placed, rows, vs_div[0], shunt_x + 10.0, 5.0, vout)
        _put_2p(placed, rows, vs_div[1], shunt_x + 10.0, -60.0, vs_div[2])
    return placed, {
        "kind": "vbus_protection",
        "f_ref": f_ref,
        "vin": vin,
        "vout": vout,
        "gnd": gnd,
        "caps_in": caps_in,
        "tvs_out": tvs_out,
        "caps_out": caps_out,
        "vs_div": vs_div,
    }


def wire_vbus_protection(t: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    wires, flags, ports = [], [], []
    vin, vout, gnd = t["vin"], t["vout"], t["gnd"]
    flx, fly = _term(points, t["f_ref"], vin)
    frx, fry = _term(points, t["f_ref"], vout)
    rail_y = fry

    in_left_x = flx - 25.0
    gnd_pts: list[tuple[float, float]] = []
    for ci in t["caps_in"]:
        cx, cy = _term(points, ci, vin)
        wires.append((vin, [(cx, cy), (cx, rail_y)]))
        in_left_x = min(in_left_x, cx - 20.0)
        gnd_pts.append(_term(points, ci, gnd))
    wires.append((vin, [(in_left_x, rail_y), (flx, rail_y)]))
    wires.append((vin, [(in_left_x, rail_y), (in_left_x, rail_y + 15.0)]))
    flags.append((vin, (in_left_x, rail_y + 15.0), "up"))

    out_end_x = frx + 30.0
    for sh in [*t["tvs_out"], *t["caps_out"]]:
        cx, cy = _term(points, sh, vout)
        wires.append((vout, [(cx, cy), (cx, rail_y)]))
        out_end_x = max(out_end_x, cx + 25.0)
        gnd_pts.append(_term(points, sh, gnd))

    if t["vs_div"]:
        r_top, r_bot, vs_net = t["vs_div"]
        rtx, rty = _term(points, r_top, vout)
        wires.append((vout, [(rtx, rty), (rtx, rail_y)]))
        out_end_x = max(out_end_x, rtx + 25.0)
        rmx, rmy = _term(points, r_top, vs_net)
        bmx, bmy = _term(points, r_bot, vs_net)
        wires.append((vs_net, [(rmx, rmy), (bmx, bmy)]))
        tap_y = _snap5(0.5 * (rmy + bmy))
        wires.append((vs_net, [(rmx, tap_y), (rmx + 35.0, tap_y)]))
        ports.append((vs_net, (rmx + 35.0, tap_y), "OUT", 1))
        gnd_pts.append(_term(points, r_bot, gnd))

    wires.append((vout, [(frx, rail_y), (out_end_x, rail_y)]))
    wires.append((vout, [(out_end_x, rail_y), (out_end_x, rail_y + 15.0)]))
    flags.append((vout, (out_end_x, rail_y + 15.0), "up"))

    if gnd_pts:
        gnd_bus_y = _snap5(min(y for _, y in gnd_pts) - 20.0)
        min_gx = min(x for x, _ in gnd_pts)
        max_gx = max(x for x, _ in gnd_pts)
        for gx, gy in gnd_pts:
            wires.append((gnd, [(gx, gy), (gx, gnd_bus_y)]))
        if max_gx > min_gx + 0.1:
            wires.append((gnd, [(min_gx, gnd_bus_y), (max_gx, gnd_bus_y)]))
        mid_gx = _snap10(0.5 * (min_gx + max_gx))
        wires.append((gnd, [(mid_gx, gnd_bus_y), (mid_gx, gnd_bus_y - 15.0)]))
        flags.append((gnd, (mid_gx, gnd_bus_y - 15.0), "down"))
    return wires, flags, ports


# =============================================================================
# Pattern 13: Standalone Bridged USBLC6 ESD Protection Array (1-2 Chips)
# =============================================================================
def detect_dual_esd(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    """Detect a dedicated 1-2 chip USBLC6-2SC6 ESD array block with bridged signals & crisp BI ports."""
    if not (1 <= len(parts) <= 2):
        return None
    esds = sorted(
        [
            r for r, p in parts.items()
            if "USBLC6" in f"{p.get('mpn') or ''} {p.get('value') or ''}".upper()
        ],
        key=_nat_key,
    )
    if len(esds) != len(parts):
        return None
    placed: dict[str, tuple[float, float, int]] = {}
    if len(esds) == 1:
        placed[esds[0]] = (0.0, 0.0, 0)
    else:
        # 155 mil vertical spacing guarantees >40 mil crisp white gap between upper GND & lower VBUS!
        placed[esds[0]] = (0.0, 80.0, 0)
        placed[esds[1]] = (0.0, -80.0, 0)
    return placed, {"kind": "dual_esd", "esds": esds}


def wire_dual_esd(t: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    wires, flags, ports = [], [], []
    for esd in t["esds"]:
        esd_info = wire_usblc6_bridge(esd, points, wires, flags, gnd_drop=45.0, pwr_rise=50.0)
        epins = list(points[esd].values())
        ecx = float(epins[0]["cx"])
        ecy = float(epins[0]["cy"])
        bx_r = float(esd_info["bx_r"])
        bx_l = float(esd_info["bx_l"])
        top_by = esd_info.get("top_bridge_y")
        bot_by = esd_info.get("bot_bridge_y")
        bridged = (top_by is not None) or (bot_by is not None)
        pwr_ys = [float(pv["y"]) for pv in epins if _is_pwr(str(pv["net"]))]
        vy = pwr_ys[0] if pwr_ys else ecy
        gnd_ys = [float(pv["y"]) for pv in epins if _is_gnd(str(pv["net"]))]
        gy = gnd_ys[0] if gnd_ys else ecy

        # Right-side protected signal pins: stay strictly clear of Pin 5 VBUS/VDD stub & UP flag.
        seen_sigs: set[str] = set()
        right_sigs = sorted(
            [pv for pv in epins if float(pv["x"]) >= ecx and _is_conn(str(pv["net"])) and not _is_gnd(str(pv["net"])) and not _is_pwr(str(pv["net"]))],
            key=lambda q: -float(q["y"]),
        )
        for pv in right_sigs:
            snet = str(pv["net"]).strip()
            if snet.upper() in seen_sigs:
                continue
            seen_sigs.add(snet.upper())
            px, py = float(pv["x"]), float(pv["y"])
            if bridged:
                py_b = top_by if py >= ecy else bot_by
                if py_b is None:
                    py_b = py
                tx = _snap5(bx_r + 25.0)
                wires.append((snet, [(bx_r, py_b), (tx, py_b)]))
                ports.append((snet, (tx, py_b), "BI", 1))
            else:
                step_x = _snap5(px + 10.0)
                if py > vy or (abs(py - vy) < 0.1 and py >= ecy):
                    tap_y = _snap5(max(py + 30.0, vy + 45.0))
                else:
                    tap_y = _snap5(min(py - 25.0, vy - 35.0))
                tx = _snap5(px + 55.0)
                wires.append((snet, [(px, py), (step_x, py), (step_x, tap_y), (tx, tap_y)]))
                ports.append((snet, (tx, tap_y), "BI", 1))

        # Left-side unbridged signal pins (e.g. DM_RAW/DP_RAW distinct from USB_DM/USB_DP):
        # mirror cleanly clear of Pin 2 GND stub & DOWN flag.
        left_sigs = sorted(
            [pv for pv in epins if float(pv["x"]) < ecx and _is_conn(str(pv["net"])) and not _is_gnd(str(pv["net"])) and not _is_pwr(str(pv["net"]))],
            key=lambda q: -float(q["y"]),
        )
        for pv in left_sigs:
            snet = str(pv["net"]).strip()
            if snet.upper() in seen_sigs:
                continue
            seen_sigs.add(snet.upper())
            px, py = float(pv["x"]), float(pv["y"])
            step_x = _snap5(min(px - 10.0, bx_l) if bridged else (px - 10.0))
            if py >= gy:
                tap_y = _snap5(max(py + 25.0, gy + 35.0))
            else:
                tap_y = _snap5(min(py - 30.0, gy - 45.0))
            tx = _snap5(px - 55.0)
            wires.append((snet, [(px, py), (step_x, py), (step_x, tap_y), (tx, tap_y)]))
            ports.append((snet, (tx, tap_y), "BI", -1))
    return wires, flags, ports


# =============================================================================
# Public Dispatcher
# =============================================================================
def pattern_block_layout(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    """Detect and lay out industrial-grade structured array/matrix/channel schematic patterns."""
    for detector in (
        detect_switch_matrix,
        detect_pot_fader_array,
        detect_key_strip,
        detect_encoder_array,
        detect_led_array,
        detect_lc_pi_filter,
        detect_vbus_protection,
        detect_dual_esd,
        detect_trs_esd,
        detect_dual_opamp_stage,
        detect_headphone_amp,
        detect_midi_opto,
        detect_analog_mux,
    ):
        hit = detector(parts)
        if hit is not None:
            return hit
    return None


def pattern_block_wires(topo: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list] | None:
    """Emit collision-free textbook wiring for a `pattern_block_layout` topology."""
    kind = topo.get("kind")
    if kind == "switch_matrix":
        return wire_switch_matrix(topo, points)
    if kind == "pot_fader_array":
        return wire_pot_fader_array(topo, points)
    if kind == "key_strip":
        return wire_key_strip(topo, points)
    if kind == "encoder_array":
        return wire_encoder_array(topo, points)
    if kind == "led_array":
        return wire_led_array(topo, points)
    if kind == "lc_pi_filter":
        return wire_lc_pi_filter(topo, points)
    if kind == "vbus_protection":
        return wire_vbus_protection(topo, points)
    if kind == "dual_esd":
        return wire_dual_esd(topo, points)
    if kind == "trs_esd":
        return wire_trs_esd(topo, points)
    if kind == "dual_opamp_buffer":
        return wire_dual_opamp_buffer(topo, points)
    if kind == "dual_opamp_diff":
        return wire_dual_opamp_diff(topo, points)
    if kind == "headphone_amp":
        return wire_headphone_amp(topo, points)
    if kind == "midi_opto":
        return wire_midi_opto(topo, points)
    if kind == "analog_mux":
        return wire_analog_mux(topo, points)
    return None
