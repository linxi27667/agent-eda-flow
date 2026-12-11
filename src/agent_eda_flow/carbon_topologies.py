"""Carbon-grade schematic circuit topology renderers & functional IC pin-side organizer.

Mirrors the proven pattern of `buck_schematic.py`: recognizes real-world industrial
subcircuits purely from physical pin connectivity & roles, aligns IC symbol pin sides
(inputs LEFT, outputs RIGHT, power TOP, GND BOTTOM), and lays out crisp left-to-right
circuits with 100% direct physical wires and zero cluttered internal net ports.

Supported circuit topologies:
  1. `ldo`: Linear regulator (VIN + input caps LEFT -> LDO -> VOUT + output caps RIGHT)
  2. `surge_entry`: 24V input surge & reverse-polarity chain (CN -> F -> MOV/TVS/C -> D -> C_bulk [+ ext branch])
  3. `opto_di`: 24V optocoupler isolated DI (left input/limit -> shunt/clamp -> upright opto -> pullup/filter -> right MCU_DI)
  4. `highside_do`: 24V high-side PMOS DO (left MCU_DO -> NPN -> gate/Zener -> PMOS -> fuse -> TVS/catch -> right OUT)
  5. `relay_out`: Relay output channel (left driver -> coil + 5V/GND -> upright relay -> right AC terminal)
"""

from __future__ import annotations

import re
from typing import Any

from .carbon_decomposer import carbon_atomic_layout, carbon_atomic_wires

GND_RE = re.compile(r"^(?:GND|VSS|AGND|DGND|PGND|VSSA|GND_.*)$", re.IGNORECASE)
PWR_RE = re.compile(
    r"^(?:VPP|VDD|VCC|VIN|VOUT|VBUS|RAIL_|24V_|5V_|3V3_|BUS_24V|PROTECTED_24V|WET_24V|COIL_5V)",
    re.IGNORECASE,
)
RETURN_RE = re.compile(r"(?:^|_)(?:GND|VSS|COM|RTN|RETURN)(?:_|$|\d)", re.IGNORECASE)

LDO_MPN_RE = re.compile(
    r"(?:TLV1117|AMS1117|LM1117|AP2114|ME6217|MIC29302|RT9013|XC6206|HT7333|SPX3819|TPS7A|LP2985|LD1117)",
    re.IGNORECASE,
)
OPTO_MPN_RE = re.compile(r"(?:EL357|PC817|TLP\d+|LTV-?81|LTV-?35|LTV-?21|MOC\d+|H11)", re.IGNORECASE)
NPN_MPN_RE = re.compile(r"(?:MMBT5551|MMBT3904|S8050|SS8050|2N2222|BC847|BC817|2N3904|DTC)", re.IGNORECASE)
PMOS_MPN_RE = re.compile(r"(?:IRFR5305|AO3401|SI2301|AOD4185|FDS4435|IRF9540|SI2305|AP2301|WPM)", re.IGNORECASE)

_LEFT_PIN_RE = re.compile(
    r"^(?:VIN|IN\d*|IN[+-]|VBUS|EN|CE|SHDN|RST|NRST|RESET|CHIP_PU|SCL|SDA|SCK|MOSI|MISO|CS|NSS|"
    r"DI|RO|DE|RE|RE#|TXD\d*|RXD\d*|CRS|MDIO|MDC|REF_?CLK|XTAL|OSC|BOOT|SWD|ANODE|A_IN|INA|INB|"
    r"VCC1|VDD1|GND1|VDDIO|RBIAS|LED\d|NINT|TXEN|RXER|RXDV|INT|IRQ|ALERT|WP|HOLD|A0|A1|A2|TXD|RXD)$",
    re.IGNORECASE,
)
_RIGHT_PIN_RE = re.compile(
    r"^(?:VOUT|OUT\d*|OUT[+-]|SW|CANH|CANL|TXP|TXN|RXP|RXN|TX1|TX2|RX|RF|ANT|DP|DM|D[+-]|"
    r"COIL|NO\d*|COM\d*|DRAIN|COL|EMIT|VCC2|VDD2|GND2|BUS_A|BUS_B|VO|OUTA|OUTB|STB|VREF|SH\d*|CHS_GND|"
    r"RD[+-]|TD[+-]|1C|2C|3C|4C|5C|6C|7C)$",
    re.IGNORECASE,
)


def _is_gnd(net: str) -> bool:
    return bool(net and GND_RE.match(net.strip()))


def _is_conn(net: str) -> bool:
    u = str(net or "").strip().upper()
    return u not in {"", "NC", "DNC", "N/C"}


def _is_pwr(net: str) -> bool:
    u = str(net or "").strip().upper()
    return bool(u and not _is_gnd(u) and PWR_RE.match(u))


def _pin_side_and_rank(pnum: str, pname: str, net: str, mpn: str) -> tuple[str, int]:
    """Classify an offline IC pin into `(side: 'L'|'R', vertical_rank_bottom_to_top)`."""
    pn = (pname or "").strip().upper()
    nu = (net or "").strip().upper()
    mu = (mpn or "").strip().upper()

    # Ground/EP pins always sit at the BOTTOM (rank 0)
    is_ground = _is_gnd(nu) or pn in {"GND", "VSS", "EP", "EPAD", "AGND", "DGND", "PGND", "GND1", "GND2", "AVSS", "DVSS"}
    is_power = _is_pwr(nu) or pn in {"VCC", "VDD", "VIN", "VOUT", "VBUS", "VDDA", "AVDD", "DVDD", "PVDD", "TVDD", "VBAT", "VS", "VCC1", "VCC2"}

    # Explicit RS-485 A/B/Y/Z bus pins always go RIGHT
    if pn in {"A", "B", "Y", "Z"} and any(k in mu for k in ("1410", "3485", "485", "MAX", "THVD", "ISO14", "SP34")):
        return ("R", 50)
    if pn in {"1B", "2B", "3B", "4B", "5B", "6B", "7B"}:
        return ("L", 50)
    if pn in {"1C", "2C", "3C", "4C", "5C", "6C", "7C"}:
        return ("R", 50)

    # Isolated side-2 pins go RIGHT, side-1 pins go LEFT
    if any(k in nu for k in ("_ISO", "ISO_", "CANH", "CANL", "CAN_H", "CAN_L", "BUS_A", "BUS_B", "ETH_TX", "ETH_RX", "RF_")):
        side = "R"
    elif any(k in nu for k in ("MCU_", "HOST_", "_CMD", "_EN")):
        side = "L"
    elif _RIGHT_PIN_RE.match(pn):
        side = "R"
    elif _LEFT_PIN_RE.match(pn):
        side = "L"
    elif pn in {"VOUT", "OUT"} or "OUT" in nu:
        side = "R"
    elif pn in {"VIN", "IN"} or "IN" in nu:
        side = "L"
    else:
        side = "L" if (int(pnum) if pnum.isdigit() else 999) % 2 == 1 else "R"

    if is_ground:
        vrank = 0
    elif not _is_conn(nu):
        vrank = 10
    elif is_power:
        vrank = 90
    else:
        vrank = 50
    return (side, vrank)


def auto_arrange_ic_symbol_pins(design_entry: dict[str, Any]) -> None:
    """Arrange an offline IC symbol's pins into Carbon-style Left (inputs) / Right (outputs) columns."""
    sym = design_entry.get("symbol")
    if not isinstance(sym, dict) or sym.get("raw") or design_entry.get("units"):
        return
    raw_pins = sym.get("pins")
    if not isinstance(raw_pins, list) or len(raw_pins) < 4:
        return
    # Skip if any pin already carries an explicit side hint (`:L` / `:R`)
    if any(isinstance(row, str) and len(row.split(":")) >= 4 and row.split(":")[3].strip() in {"L", "R"} for row in raw_pins):
        return
    # Never alter connectors (`CN/J/JP/TB`), crystals (`X/Y`), or 2-pin parts
    pref = re.match(r"^([A-Za-z]+)", str(design_entry.get("id") or ""))
    if not pref or pref.group(1).upper() not in {"U", "IC"}:
        return

    pins_map = design_entry.get("pins") or {}
    mpn = str(design_entry.get("name") or "")
    left_rows: list[tuple[int, int, str]] = []
    right_rows: list[tuple[int, int, str]] = []
    for idx, row in enumerate(raw_pins):
        if not isinstance(row, str):
            return
        fields = row.split(":")
        pnum = fields[0].strip()
        pname = fields[1].strip() if len(fields) > 1 and fields[1].strip() else pnum
        pdir = fields[2].strip() if len(fields) > 2 and fields[2].strip() else "B"
        net = str(pins_map.get(pnum, ""))
        side, vrank = _pin_side_and_rank(pnum, pname, net, mpn)
        rec = (vrank, idx, f"{pnum}:{pname}:{pdir}:{side}")
        if side == "L":
            left_rows.append(rec)
        else:
            right_rows.append(rec)

    # Require both sides to be populated so we don't produce lopsided single-column symbols
    if not left_rows or not right_rows:
        return
    left_rows.sort(key=lambda item: (item[0], item[1]))
    right_rows.sort(key=lambda item: (item[0], item[1]))
    sym["pitch"] = 100 if len(raw_pins) >= 5 else 20
    sym["pins"] = [item[2] for item in left_rows] + [item[2] for item in right_rows]


def _two_pin_rows(parts: dict[str, dict[str, Any]]) -> dict[str, dict[str, str]]:
    rows: dict[str, dict[str, str]] = {}
    for ref, part in sorted(parts.items()):
        pins = {str(k): str(v).strip().upper() for k, v in (part.get("pins") or {}).items()}
        if set(pins) == {"1", "2"} and len(set(pins.values())) == 2 and all(_is_conn(v) for v in pins.values()):
            rows[ref] = pins
    return rows


def _between(rows: dict[str, dict[str, str]], prefixes: tuple[str, ...], a: str, b: str) -> list[str]:
    au, bu = a.upper(), b.upper()
    if not au or not bu or au == bu:
        return []
    return [
        ref for ref, ep in rows.items()
        if any(ref.upper().startswith(pr) for pr in prefixes) and set(ep.values()) == {au, bu}
    ]


def _put_2p(placed: dict[str, tuple[float, float, int]], rows: dict[str, dict[str, str]],
            ref: str, x: float, y: float, first_net: str, *, horizontal: bool = False) -> None:
    p1_first = rows[ref]["1"] == first_net.upper()
    rot = (0 if p1_first else 180) if horizontal else (270 if p1_first else 90)
    placed[ref] = (x, y, rot)


# ---------------------------------------------------------------------------
# 1. Carbon LDO Renderer (`TLV1117`, `ME6217`, `AP2114`, `MIC29302`, ...)
# ---------------------------------------------------------------------------
def _detect_ldo(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    ics = [ref for ref, p in parts.items() if p["ref_prefix"] == "U" and LDO_MPN_RE.search(p.get("mpn") or "")]
    if len(ics) != 1 or len(parts) < 3 or len(parts) > 10:
        return None
    u_ref = ics[0]
    u_pins = {str(k): str(v).strip().upper() for k, v in (parts[u_ref]["pins"] or {}).items()}
    gnd_pins = [k for k, v in u_pins.items() if _is_gnd(v)]
    pwr_nets = []
    for _k, v in u_pins.items():
        if _is_conn(v) and not _is_gnd(v) and v not in pwr_nets:
            pwr_nets.append(v)
    if not gnd_pins or len(pwr_nets) < 2:
        return None
    gnd = u_pins[gnd_pins[0]]
    rows = _two_pin_rows(parts)
    # Identify VIN vs VOUT by voltage magnitude or name heuristics
    def _rail_v(net: str) -> float:
        m = re.search(r"(\d+)V(\d*)", net)
        return float(f"{m[1]}.{m[2] or 0}") if m else 0.0

    rail_cands = [n for n in pwr_nets if _between(rows, ("C",), n, gnd)]
    if len(rail_cands) < 2:
        return None
    rail_cands.sort(key=lambda n: (-_rail_v(n), n))
    vin, vout = rail_cands[0], rail_cands[1]
    in_caps = _between(rows, ("C",), vin, gnd)
    out_caps = _between(rows, ("C",), vout, gnd)
    covered = {u_ref, *in_caps, *out_caps}
    if covered != set(parts.keys()):
        return None

    placed: dict[str, tuple[float, float, int]] = {u_ref: (0.0, 0.0, 0)}
    for i, c_ref in enumerate(in_caps):
        _put_2p(placed, rows, c_ref, -100.0 - i * 50.0, -40.0, vin)
    for i, c_ref in enumerate(out_caps):
        _put_2p(placed, rows, c_ref, 100.0 + i * 50.0, -40.0, vout)

    # Pin columns: VIN/EN/GND on LEFT, VOUT/NC on RIGHT (bottom-to-top)
    left_pins = [k for k, v in u_pins.items() if v in {gnd, vin}]
    right_pins = [k for k, v in u_pins.items() if k not in left_pins]
    left_pins.sort(key=lambda k: (0 if u_pins[k] == gnd else 1, int(k) if k.isdigit() else 99))
    right_pins.sort(key=lambda k: (0 if not _is_conn(u_pins[k]) else 1, int(k) if k.isdigit() else 99))

    topo = {
        "kind": "ldo",
        "ref": u_ref,
        "vin": vin,
        "vout": vout,
        "gnd": gnd,
        "in_caps": in_caps,
        "out_caps": out_caps,
        "symbol_pin_columns": {u_ref: {"L": tuple(left_pins), "R": tuple(right_pins), "pitch": 100 if len(u_pins) >= 5 else 20}},
    }
    return placed, topo


def _wire_ldo(t: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    wires, flags, ports = [], [], []
    ref = t["ref"]
    upins = points[ref]
    vin, vout, gnd = t["vin"], t["vout"], t["gnd"]

    def tip(peer: str, pin: str) -> tuple[float, float]:
        return points[peer][pin]["x"], points[peer][pin]["y"]

    def term(peer: str, net: str) -> tuple[float, float]:
        p = next(k for k, v in points[peer].items() if v["net"].upper() == net.upper())
        return tip(peer, p)

    vin_pins = [k for k, v in upins.items() if v["net"].upper() == vin]
    vout_pins = [k for k, v in upins.items() if v["net"].upper() == vout]
    gnd_pins = [k for k, v in upins.items() if v["net"].upper() == gnd]

    # Left VIN horizontal bus tying all VIN pins + input caps + VIN flag
    vin_pts = [tip(ref, k) for k in vin_pins]
    vin_y = max(y for _, y in vin_pts)
    vin_x_pin = min(x for x, _ in vin_pts)
    in_left_x = min(term(c, vin)[0] for c in t["in_caps"]) - 25.0
    wires.append((vin, [(in_left_x, vin_y), (vin_x_pin, vin_y)]))
    for px, py in vin_pts:
        if abs(py - vin_y) > 0.1:
            wires.append((vin, [(px, py), (px - 15.0, py), (px - 15.0, vin_y)]))
    for c in t["in_caps"]:
        cx, cy = term(c, vin)
        wires.append((vin, [(cx, cy), (cx, vin_y)]))
    wires.append((vin, [(in_left_x, vin_y), (in_left_x, vin_y + 15.0)]))
    flags.append((vin, (in_left_x, vin_y + 15.0), "up"))

    # Right VOUT horizontal bus tying all VOUT pins + output caps + VOUT flag
    vout_pts = [tip(ref, k) for k in vout_pins]
    vout_y = max(y for _, y in vout_pts)
    vout_x_pin = max(x for x, _ in vout_pts)
    out_right_x = max(term(c, vout)[0] for c in t["out_caps"]) + 25.0
    wires.append((vout, [(vout_x_pin, vout_y), (out_right_x, vout_y)]))
    for px, py in vout_pts:
        if abs(py - vout_y) > 0.1:
            wires.append((vout, [(px, py), (px + 15.0, py), (px + 15.0, vout_y)]))
    for c in t["out_caps"]:
        cx, cy = term(c, vout)
        wires.append((vout, [(cx, cy), (cx, vout_y)]))
    wires.append((vout, [(out_right_x, vout_y), (out_right_x, vout_y + 15.0)]))
    flags.append((vout, (out_right_x, vout_y + 15.0), "up"))

    # Shared bottom GND bus tying IC GND + all input/output caps cleanly
    cap_gnds = [term(c, gnd) for c in [*t["in_caps"], *t["out_caps"]]]
    gnd_bus_y = min(y for _, y in cap_gnds) - 20.0
    min_gx = min(x for x, _ in cap_gnds)
    max_gx = max(x for x, _ in cap_gnds)
    for gx, gy in cap_gnds:
        wires.append((gnd, [(gx, gy), (gx, gnd_bus_y)]))
    for k in gnd_pins:
        px, py = tip(ref, k)
        side = -1.0 if px <= points[ref][k]["cx"] else 1.0
        drop_x = px + side * 20.0
        wires.append((gnd, [(px, py), (drop_x, py), (drop_x, gnd_bus_y)]))
        min_gx = min(min_gx, drop_x)
        max_gx = max(max_gx, drop_x)
    wires.append((gnd, [(min_gx, gnd_bus_y), (max_gx, gnd_bus_y)]))
    mid_gx = round((min_gx + max_gx) / 20.0) * 10.0
    wires.append((gnd, [(mid_gx, gnd_bus_y), (mid_gx, gnd_bus_y - 15.0)]))
    flags.append((gnd, (mid_gx, gnd_bus_y - 15.0), "down"))
    return wires, flags, ports


# ---------------------------------------------------------------------------
# 2. Carbon 24V Input Surge & Reverse-Polarity Entry Renderer
# ---------------------------------------------------------------------------
def _detect_surge_entry(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    cns = [ref for ref, p in parts.items() if p["ref_prefix"] in {"CN", "J", "TB"} and len(p["pins"]) == 2]
    fuses = [ref for ref, p in parts.items() if p["ref_prefix"] == "F"]
    if len(cns) != 1 or not (1 <= len(fuses) <= 2) or len(parts) < 4 or len(parts) > 12:
        return None
    cn = cns[0]
    cn_pins = {str(k): str(v).strip().upper() for k, v in parts[cn]["pins"].items()}
    gnd_list = [v for v in cn_pins.values() if _is_gnd(v)]
    raw_list = [v for v in cn_pins.values() if _is_conn(v) and not _is_gnd(v)]
    if len(gnd_list) != 1 or len(raw_list) != 1:
        return None
    raw_net, gnd = raw_list[0], gnd_list[0]
    rows = _two_pin_rows(parts)
    f1 = next((f for f in fuses if f in rows and raw_net in rows[f].values()), None)
    if not f1:
        return None
    clamp = next(v for v in rows[f1].values() if v != raw_net)
    clamp_shunts = [ref for ref in rows if ref != f1 and set(rows[ref].values()) == {clamp, gnd}]
    # Reverse-polarity series diode from clamp -> prot
    d_rev = next(
        (ref for ref in rows if ref.startswith("D") and clamp in rows[ref].values() and gnd not in rows[ref].values()),
        None,
    )
    prot = next((v for v in rows[d_rev].values() if v != clamp), None) if d_rev else clamp
    prot_shunts = [ref for ref in rows if ref not in {f1, d_rev, *clamp_shunts} and set(rows[ref].values()) == {prot, gnd}] if d_rev else []
    f2 = next((f for f in fuses if f != f1 and f in rows and prot in rows[f].values()), None)
    ext_net = next((v for v in rows[f2].values() if v != prot), None) if f2 else None
    ext_shunts = [ref for ref in rows if ext_net and ref != f2 and set(rows[ref].values()) == {ext_net, gnd}]

    covered = {cn, f1, *clamp_shunts, *([d_rev] if d_rev else []), *prot_shunts, *([f2] if f2 else []), *ext_shunts}
    if covered != set(parts.keys()):
        return None

    # Connector rotated 180° so its pins exit RIGHT straight into F1!
    placed: dict[str, tuple[float, float, int]] = {cn: (-210.0, -20.0, 180)}
    _put_2p(placed, rows, f1, -90.0, 0.0, raw_net, horizontal=True)
    x_cur = -30.0
    for sh in clamp_shunts:
        _put_2p(placed, rows, sh, x_cur, -60.0, clamp)
        x_cur += 50.0
    if d_rev:
        x_d = x_cur + 25.0
        _put_2p(placed, rows, d_rev, x_d, 0.0, clamp, horizontal=True)
        x_cur = x_d + 60.0
    for sh in prot_shunts:
        _put_2p(placed, rows, sh, x_cur, -55.0, prot)
        x_cur += 50.0
    if f2 and ext_net:
        x_f2 = x_cur + 30.0
        _put_2p(placed, rows, f2, x_f2, 0.0, prot, horizontal=True)
        x_cur = x_f2 + 60.0
        for sh in ext_shunts:
            _put_2p(placed, rows, sh, x_cur, -55.0, ext_net)
            x_cur += 50.0

    topo = {
        "kind": "surge_entry",
        "cn": cn, "f1": f1, "d_rev": d_rev, "f2": f2,
        "raw_net": raw_net, "clamp": clamp, "prot": prot, "ext_net": ext_net, "gnd": gnd,
        "clamp_shunts": clamp_shunts, "prot_shunts": prot_shunts, "ext_shunts": ext_shunts,
    }
    return placed, topo


def _wire_surge_entry(t: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    wires, flags, ports = [], [], []
    raw_net, clamp, prot, ext_net, gnd = t["raw_net"], t["clamp"], t["prot"], t["ext_net"], t["gnd"]

    def term(peer: str, net: str) -> tuple[float, float]:
        p = next(k for k, v in points[peer].items() if v["net"].upper() == net.upper())
        return points[peer][p]["x"], points[peer][p]["y"]

    # CN -> F1
    cnx, cny = term(t["cn"], raw_net)
    f1_lx, f1_y = term(t["f1"], raw_net)
    wires.append((raw_net, [(cnx, cny), (f1_lx - 15.0, cny), (f1_lx - 15.0, f1_y), (f1_lx, f1_y)]))
    # F1 -> clamp shunts -> D_rev
    f1_rx, _ = term(t["f1"], clamp)
    clamp_end_x = term(t["d_rev"], clamp)[0] if t["d_rev"] else (max((term(s, clamp)[0] for s in t["clamp_shunts"]), default=f1_rx) + 35.0)
    wires.append((clamp, [(f1_rx, f1_y), (clamp_end_x, f1_y)]))
    for sh in t["clamp_shunts"]:
        sx, sy = term(sh, clamp)
        wires.append((clamp, [(sx, sy), (sx, f1_y)]))
    # D_rev -> prot shunts -> F2 / PROT flag
    if t["d_rev"]:
        dr_x, _ = term(t["d_rev"], prot)
        prot_end_x = term(t["f2"], prot)[0] if t["f2"] else (max((term(s, prot)[0] for s in t["prot_shunts"]), default=dr_x) + 35.0)
        wires.append((prot, [(dr_x, f1_y), (prot_end_x, f1_y)]))
        for sh in t["prot_shunts"]:
            sx, sy = term(sh, prot)
            wires.append((prot, [(sx, sy), (sx, f1_y)]))
        flag_x = dr_x + 25.0 if t["f2"] else prot_end_x
        wires.append((prot, [(flag_x, f1_y), (flag_x, f1_y + 15.0)]))
        flags.append((prot, (flag_x, f1_y + 15.0), "up"))
    if t["f2"] and ext_net:
        f2_rx, _ = term(t["f2"], ext_net)
        ext_end_x = max((term(s, ext_net)[0] for s in t["ext_shunts"]), default=f2_rx) + 35.0
        wires.append((ext_net, [(f2_rx, f1_y), (ext_end_x, f1_y)]))
        for sh in t["ext_shunts"]:
            sx, sy = term(sh, ext_net)
            wires.append((ext_net, [(sx, sy), (sx, f1_y)]))
        if _is_pwr(ext_net):
            wires.append((ext_net, [(ext_end_x, f1_y), (ext_end_x, f1_y + 15.0)]))
            flags.append((ext_net, (ext_end_x, f1_y + 15.0), "up"))
        else:
            ports.append((ext_net, (ext_end_x, f1_y), "OUT", 1))

    # Shared bottom GND rail across CN + all shunts
    all_shunts = [*t["clamp_shunts"], *t["prot_shunts"], *t["ext_shunts"]]
    gnd_pts = [term(s, gnd) for s in all_shunts]
    cn_gx, cn_gy = term(t["cn"], gnd)
    gnd_y = min([cn_gy, *(y for _, y in gnd_pts)]) - 20.0
    cn_drop_x = cn_gx + 15.0
    wires.append((gnd, [(cn_gx, cn_gy), (cn_drop_x, cn_gy), (cn_drop_x, gnd_y)]))
    for gx, gy in gnd_pts:
        wires.append((gnd, [(gx, gy), (gx, gnd_y)]))
    max_gx = max([cn_drop_x, *(x for x, _ in gnd_pts)])
    wires.append((gnd, [(cn_drop_x, gnd_y), (max_gx, gnd_y)]))
    flag_gx = round((cn_drop_x + max_gx) / 20.0) * 10.0
    wires.append((gnd, [(flag_gx, gnd_y), (flag_gx, gnd_y - 15.0)]))
    flags.append((gnd, (flag_gx, gnd_y - 15.0), "down"))
    return wires, flags, ports


# ---------------------------------------------------------------------------
# 3. Carbon 24V Optocoupler DI Channel Renderer
# ---------------------------------------------------------------------------
def _detect_opto_di(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    optos = [ref for ref, p in parts.items() if p["ref_prefix"] == "U" and OPTO_MPN_RE.search(p.get("mpn") or "")]
    if len(optos) != 1 or len(parts) < 5 or len(parts) > 12:
        return None
    u_ref = optos[0]
    upins = {str(k): str(v).strip().upper() for k, v in parts[u_ref]["pins"].items()}
    if not {"1", "2", "3", "4"} <= set(upins):
        return None
    anode, cathode, emitter, collector = upins["1"], upins["2"], upins["3"], upins["4"]
    if not all(_is_conn(n) for n in (anode, cathode, emitter, collector)):
        return None

    rows = _two_pin_rows(parts)
    # Input side: series current-limit resistor feeding `anode` from WET_24V (or intermediate limit node)
    r_lims = [r for r in rows if r.startswith("R") and anode in rows[r].values() and cathode not in rows[r].values()]
    if len(r_lims) != 1:
        return None
    r_lim = r_lims[0]
    wet_net = next(v for v in rows[r_lim].values() if v != anode)
    # Shunts between anode and cathode (bleed resistor + reverse diode)
    an_cath_shunts = [ref for ref in rows if ref != r_lim and set(rows[ref].values()) == {anode, cathode}]
    # TVS between cathode and emitter/GND
    tvs_list = [ref for ref in rows if ref.startswith(("D", "TVS")) and set(rows[ref].values()) == {cathode, emitter}]
    # Output side: pull-up resistor from VDD3V3 -> collector, series resistor collector -> MCU_DI (or NC if pruned)
    r_pu = next((r for r in rows if r.startswith("R") and collector in rows[r].values()
                 and _is_pwr(next(v for v in rows[r].values() if v != collector))), None)
    r_out = next((r for r in rows if r.startswith("R") and r != r_pu and collector in rows[r].values()
                  and not _is_gnd(next(v for v in rows[r].values() if v != collector))), None)
    r_out_raw = None
    if not r_out:
        for ref, p in parts.items():
            if ref != r_pu and p["ref_prefix"] == "R" and len(p["pins"]) == 2:
                vals = {str(k): str(v).strip().upper() for k, v in p["pins"].items()}
                if collector in vals.values():
                    r_out = ref
                    r_out_raw = vals
                    break
    if not r_pu or not r_out:
        return None
    vdd_net = next(v for v in rows[r_pu].values() if v != collector)
    if r_out_raw is not None:
        rows = {**rows, r_out: r_out_raw}
    mcu_di = next(v for v in rows[r_out].values() if v != collector)
    c_filt = _between(rows, ("C",), mcu_di, emitter) if _is_conn(mcu_di) else []

    covered = {u_ref, r_lim, *an_cath_shunts, *tvs_list, r_pu, r_out, *c_filt}
    if covered != set(parts.keys()):
        return None

    # Exact Carbon Page 3 compact horizontal DI layout (shifted clear of real SYS_LIB EL357N left pins at -50!)
    placed: dict[str, tuple[float, float, int]] = {u_ref: (0.0, 0.0, 0)}
    _put_2p(placed, rows, r_lim, -195.0, 10.0, wet_net, horizontal=True)
    for i, sh in enumerate(an_cath_shunts):
        _put_2p(placed, rows, sh, -140.0 + i * 45.0, -20.0, anode)
    for i, tv in enumerate(tvs_list):
        _put_2p(placed, rows, tv, -195.0 - i * 40.0, -60.0, cathode)
    _put_2p(placed, rows, r_pu, 50.0, 40.0, vdd_net)
    _put_2p(placed, rows, r_out, 110.0, 10.0, collector, horizontal=True)
    for i, cf in enumerate(c_filt):
        _put_2p(placed, rows, cf, 160.0 + i * 40.0, -20.0, mcu_di)

    topo = {
        "kind": "opto_di",
        "ref": u_ref,
        "anode": anode, "cathode": cathode, "emitter": emitter, "collector": collector,
        "wet_net": wet_net, "vdd_net": vdd_net, "mcu_di": mcu_di,
        "r_lim": r_lim, "an_cath_shunts": an_cath_shunts, "tvs_list": tvs_list,
        "r_pu": r_pu, "r_out": r_out, "c_filt": c_filt,
        # Upright optocoupler: 2(K) bottom-left, 1(A) top-left; 3(E) bottom-right, 4(C) top-right
        "symbol_pin_columns": {u_ref: {"L": ("2", "1"), "R": ("3", "4"), "pitch": 20}},
    }
    return placed, topo


def _wire_opto_di(t: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    wires, flags, ports = [], [], []
    u_ref = t["ref"]
    anode, cathode, emitter, collector = t["anode"], t["cathode"], t["emitter"], t["collector"]
    wet_net, vdd_net, mcu_di = t["wet_net"], t["vdd_net"], t["mcu_di"]

    def tip(peer: str, pin: str) -> tuple[float, float]:
        return points[peer][pin]["x"], points[peer][pin]["y"]

    def term(peer: str, net: str) -> tuple[float, float]:
        p = next(k for k, v in points[peer].items() if v["net"].upper() == net.upper())
        return tip(peer, p)

    # Top-left power/wet feed -> R_lim -> opto pin 1 (anode)
    rl_lx, rl_y = term(t["r_lim"], wet_net)
    wet_x = rl_lx - 15.0
    wires.append((wet_net, [(wet_x, rl_y), (rl_lx, rl_y)]))
    if _is_pwr(wet_net):
        wires.append((wet_net, [(wet_x, rl_y), (wet_x, rl_y + 10.0)]))
        flags.append((wet_net, (wet_x, rl_y + 10.0), "up"))
    else:
        ports.append((wet_net, (wet_x, rl_y), "IN", -1))

    an_pin_x, an_pin_y = tip(u_ref, "1")
    rl_rx, rl_ry = term(t["r_lim"], anode)
    if abs(rl_ry - an_pin_y) > 0.1:
        wires.append((anode, [(rl_rx, rl_ry), (rl_rx, an_pin_y), (an_pin_x, an_pin_y)]))
    else:
        wires.append((anode, [(rl_rx, an_pin_y), (an_pin_x, an_pin_y)]))
    for sh in t["an_cath_shunts"]:
        sx, sy = term(sh, anode)
        wires.append((anode, [(sx, sy), (sx, an_pin_y)]))

    # Bottom-left cathode bus -> shunts + TVS + field input port
    ca_pin_x, ca_pin_y = tip(u_ref, "2")
    cath_bus_y = min([ca_pin_y - 30.0, *(term(sh, cathode)[1] - 5.0 for sh in t["an_cath_shunts"])])
    cath_left_x = min([wet_x, *(term(tv, cathode)[0] - 20.0 for tv in t["tvs_list"])])
    wires.append((cathode, [(cath_left_x, cath_bus_y), (ca_pin_x - 10.0, cath_bus_y), (ca_pin_x - 10.0, ca_pin_y), (ca_pin_x, ca_pin_y)]))
    for sh in t["an_cath_shunts"]:
        sx, sy = term(sh, cathode)
        wires.append((cathode, [(sx, sy), (sx, cath_bus_y)]))
    for tv in t["tvs_list"]:
        tx, ty = term(tv, cathode)
        if abs(ty - cath_bus_y) > 0.1:
            wires.append((cathode, [(tx, ty), (tx, cath_bus_y)]))
        gx, gy = term(tv, emitter)
        wires.append((emitter, [(gx, gy), (gx, gy - 10.0)]))
        flags.append((emitter, (gx, gy - 10.0), "down"))
    ports.append((cathode, (cath_left_x, cath_bus_y), "IN", -1))

    # Opto pin 3 (emitter -> GND)
    em_x, em_y = tip(u_ref, "3")
    wires.append((emitter, [(em_x, em_y), (em_x + 10.0, em_y), (em_x + 10.0, em_y - 15.0)]))
    flags.append((emitter, (em_x + 10.0, em_y - 15.0), "down"))

    # Opto pin 4 (collector) -> R_pullup UP + R_out RIGHT -> C_filt DOWN -> MCU_DI port
    col_x, col_y = tip(u_ref, "4")
    ro_lx, ro_ly = term(t["r_out"], collector)
    if abs(ro_ly - col_y) > 0.1:
        wires.append((collector, [(col_x, col_y), (ro_lx - 10.0, col_y), (ro_lx - 10.0, ro_ly), (ro_lx, ro_ly)]))
    else:
        wires.append((collector, [(col_x, col_y), (ro_lx, col_y)]))
    pu_bx, pu_by = term(t["r_pu"], collector)
    wires.append((collector, [(pu_bx, pu_by), (pu_bx, col_y)]))
    pu_tx, pu_ty = term(t["r_pu"], vdd_net)
    wires.append((vdd_net, [(pu_tx, pu_ty), (pu_tx, pu_ty + 10.0)]))
    flags.append((vdd_net, (pu_tx, pu_ty + 10.0), "up"))

    if _is_conn(mcu_di):
        ro_rx, ro_ry = term(t["r_out"], mcu_di)
        out_end_x = max([ro_rx + 25.0, *(term(cf, mcu_di)[0] + 20.0 for cf in t["c_filt"])])
        wires.append((mcu_di, [(ro_rx, ro_ry), (out_end_x, ro_ry)]))
        for cf in t["c_filt"]:
            cx, cy = term(cf, mcu_di)
            wires.append((mcu_di, [(cx, cy), (cx, ro_ry)]))
            gx, gy = term(cf, emitter)
            wires.append((emitter, [(gx, gy), (gx, gy - 10.0)]))
            flags.append((emitter, (gx, gy - 10.0), "down"))
        ports.append((mcu_di, (out_end_x, ro_ry), "OUT", 1))
    return wires, flags, ports


# ---------------------------------------------------------------------------
# 4. Carbon 24V High-Side PMOS DO Channel Renderer (Always Left -> Right!)
# ---------------------------------------------------------------------------
def _detect_highside_do(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    npns = [ref for ref, p in parts.items() if p["ref_prefix"] == "Q" and NPN_MPN_RE.search(p.get("mpn") or "")]
    pmoss = [ref for ref, p in parts.items() if p["ref_prefix"] == "Q" and PMOS_MPN_RE.search(p.get("mpn") or "")]
    if len(npns) != 1 or len(pmoss) != 1 or len(parts) < 8 or len(parts) > 15:
        return None
    q_npn, q_pmos = npns[0], pmoss[0]
    npn_pins = {str(k): str(v).strip().upper() for k, v in parts[q_npn]["pins"].items()}
    pmos_pins = {str(k): str(v).strip().upper() for k, v in parts[q_pmos]["pins"].items()}
    if not {"1", "2", "3"} <= set(npn_pins) or not {"1", "2", "3"} <= set(pmos_pins):
        return None

    # NPN (MMBT5551): 1=B, 2=E(GND), 3=C; PMOS (IRFR5305): 1=G, 2=D(pre-fuse), 3=S(24V)
    npn_b, gnd, npn_c = npn_pins["1"], npn_pins["2"], npn_pins["3"]
    pmos_g, drain, bus24 = pmos_pins["1"], pmos_pins["2"], pmos_pins["3"]
    if not (_is_gnd(gnd) and _is_conn(bus24) and _is_conn(pmos_g) and _is_conn(drain)):
        return None

    rows = _two_pin_rows(parts)
    r_pd = _between(rows, ("R",), npn_b, gnd)
    r_base_list = [r for r in rows if r.startswith("R") and r not in r_pd and npn_b in rows[r].values()]
    r_cg = _between(rows, ("R",), pmos_g, npn_c)
    r_pu = _between(rows, ("R",), bus24, pmos_g)
    d_zen = _between(rows, ("D", "Z"), bus24, pmos_g)
    f_list = [f for f in rows if f.startswith("F") and drain in rows[f].values()]
    if not (r_base_list and r_cg and r_pu and f_list):
        return None
    r_base, r_cg_ref, r_pu_ref, f_ref = r_base_list[0], r_cg[0], r_pu[0], f_list[0]
    mcu_do = next(v for v in rows[r_base].values() if v != npn_b)
    out_net = next(v for v in rows[f_ref].values() if v != drain)
    out_shunts = [ref for ref in rows if ref.startswith(("D", "TVS")) and set(rows[ref].values()) == {out_net, gnd}]

    covered = {q_npn, q_pmos, r_base, *r_pd, r_cg_ref, r_pu_ref, *d_zen, f_ref, *out_shunts}
    if covered != set(parts.keys()):
        return None

    # Exact Carbon Page 4 compact left-to-right High-Side PMOS DO topology (zero overlap, fits 6 DO + 4 RLY on 1 A3 page!)
    placed: dict[str, tuple[float, float, int]] = {}
    _put_2p(placed, rows, r_base, -140.0, -20.0, mcu_do, horizontal=True)
    if r_pd:
        _put_2p(placed, rows, r_pd[0], -90.0, -60.0, npn_b)
    placed[q_npn] = (-40.0, -20.0, 0)
    _put_2p(placed, rows, r_cg_ref, 0.0, -10.0, pmos_g)
    _put_2p(placed, rows, r_pu_ref, 0.0, 60.0, bus24)
    if d_zen:
        _put_2p(placed, rows, d_zen[0], 40.0, 60.0, bus24)
    placed[q_pmos] = (110.0, 30.0, 0)
    _put_2p(placed, rows, f_ref, 170.0, 30.0, drain, horizontal=True)
    for i, sh in enumerate(out_shunts):
        _put_2p(placed, rows, sh, 220.0 + i * 55.0, -20.0, out_net)

    topo = {
        "kind": "highside_do",
        "q_npn": q_npn, "q_pmos": q_pmos,
        "r_base": r_base, "r_pd": r_pd, "r_cg": r_cg_ref, "r_pu": r_pu_ref, "d_zen": d_zen,
        "f_ref": f_ref, "out_shunts": out_shunts,
        "mcu_do": mcu_do, "npn_b": npn_b, "npn_c": npn_c, "pmos_g": pmos_g,
        "bus24": bus24, "drain": drain, "out_net": out_net, "gnd": gnd,
        "symbol_pin_columns": {
            # Q_npn: 1(B) left, 2(E) bottom-right, 3(C) top-right
            q_npn: {"L": ("1",), "R": ("2", "3"), "pitch": 20},
            # Q_pmos: 1(G) bottom-left, 3(S) top-left, 2(D) right
            q_pmos: {"L": ("1", "3"), "R": ("2",), "pitch": 20},
        },
    }
    return placed, topo


def _wire_highside_do(t: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    wires, flags, ports = [], [], []
    mcu_do, npn_b, npn_c, pmos_g = t["mcu_do"], t["npn_b"], t["npn_c"], t["pmos_g"]
    bus24, drain, out_net, gnd = t["bus24"], t["drain"], t["out_net"], t["gnd"]

    def tip(peer: str, pin: str) -> tuple[float, float]:
        return points[peer][pin]["x"], points[peer][pin]["y"]

    def term(peer: str, net: str) -> tuple[float, float]:
        p = next(k for k, v in points[peer].items() if v["net"].upper() == net.upper())
        return tip(peer, p)

    # MCU_DO -> R_base -> Q_npn.1(B) (+ R_pd to GND)
    rb_lx, rb_y = term(t["r_base"], mcu_do)
    in_x = rb_lx - 15.0
    wires.append((mcu_do, [(in_x, rb_y), (rb_lx, rb_y)]))
    ports.append((mcu_do, (in_x, rb_y), "IN", -1))

    rb_rx, _ = term(t["r_base"], npn_b)
    nb_x, nb_y = tip(t["q_npn"], "1")
    wires.append((npn_b, [(rb_rx, nb_y), (nb_x, nb_y)]))
    if t["r_pd"]:
        px, py = term(t["r_pd"][0], npn_b)
        wires.append((npn_b, [(px, py), (px, nb_y)]))
        gx, gy = term(t["r_pd"][0], gnd)
        wires.append((gnd, [(gx, gy), (gx, gy - 10.0)]))
        flags.append((gnd, (gx, gy - 10.0), "down"))

    # Q_npn.2(E) -> GND
    ne_x, ne_y = tip(t["q_npn"], "2")
    wires.append((gnd, [(ne_x, ne_y), (ne_x + 15.0, ne_y), (ne_x + 15.0, ne_y - 20.0)]))
    flags.append((gnd, (ne_x + 15.0, ne_y - 20.0), "down"))

    # Q_npn.3(C) -> R_cg bottom
    nc_x, nc_y = tip(t["q_npn"], "3")
    rcg_bx, rcg_by = term(t["r_cg"], npn_c)
    wires.append((npn_c, [(nc_x, nc_y), (rcg_bx, nc_y), (rcg_bx, rcg_by)]))

    # Gate bus: R_cg top + R_pu bottom + D_zen bottom -> Q_pmos.1(G)
    pg_x, pg_y = tip(t["q_pmos"], "1")
    rcg_tx, rcg_ty = term(t["r_cg"], pmos_g)
    wires.append((pmos_g, [(rcg_tx, rcg_ty), (rcg_tx, pg_y), (pg_x, pg_y)]))
    rpu_bx, rpu_by = term(t["r_pu"], pmos_g)
    wires.append((pmos_g, [(rpu_bx, rpu_by), (rpu_bx, pg_y)]))
    if t["d_zen"]:
        dz_bx, dz_by = term(t["d_zen"][0], pmos_g)
        wires.append((pmos_g, [(dz_bx, dz_by), (dz_bx, pg_y)]))

    # Top 24V bus: R_pu top + D_zen top + Q_pmos.3(S)
    ps_x, ps_y = tip(t["q_pmos"], "3")
    rpu_tx, rpu_ty = term(t["r_pu"], bus24)
    bus_y = rpu_ty + 10.0
    wires.append((bus24, [(rpu_tx, rpu_ty), (rpu_tx, bus_y)]))
    if t["d_zen"]:
        dz_tx, dz_ty = term(t["d_zen"][0], bus24)
        wires.append((bus24, [(dz_tx, dz_ty), (dz_tx, bus_y)]))
        wires.append((bus24, [(rpu_tx, bus_y), (dz_tx, bus_y)]))
    wires.append((bus24, [(rpu_tx, bus_y), (rpu_tx, bus_y + 10.0)]))
    flags.append((bus24, (rpu_tx, bus_y + 10.0), "up"))
    if ps_y < pg_y:
        # Authentic SYS_LIB P-MOSFET (e.g. IRFR5305: S at bottom, D at top, G at left):
        # route S cleanly below/right to its own VDD24V flag clear of MOSFET body & Gate!
        wires.append((bus24, [(ps_x, ps_y), (ps_x, ps_y - 15.0), (ps_x + 35.0, ps_y - 15.0), (ps_x + 35.0, ps_y - 5.0)]))
        flags.append((bus24, (ps_x + 35.0, ps_y - 5.0), "up"))
    else:
        ps_bus_x = ps_x - 15.0
        wires.append((bus24, [(ps_x, ps_y), (ps_bus_x, ps_y), (ps_bus_x, bus_y), (rpu_tx, bus_y)]))

    # Q_pmos.2(D) -> Fuse -> out shunts -> VALVE_OUT port (orthogonal even if D is top-mounted!)
    pd_x, pd_y = tip(t["q_pmos"], "2")
    f_lx, f_y = term(t["f_ref"], drain)
    if abs(pd_y - f_y) > 0.1:
        wires.append((drain, [(pd_x, pd_y), (pd_x, pd_y + 5.0), (f_lx - 10.0, pd_y + 5.0), (f_lx - 10.0, f_y), (f_lx, f_y)]))
    else:
        wires.append((drain, [(pd_x, pd_y), (f_lx, f_y)]))
    f_rx, _ = term(t["f_ref"], out_net)
    out_end_x = max([f_rx + 25.0, *(term(sh, out_net)[0] + 20.0 for sh in t["out_shunts"])])
    wires.append((out_net, [(f_rx, f_y), (out_end_x, f_y)]))
    sh_gnds = []
    for sh in t["out_shunts"]:
        sx, sy = term(sh, out_net)
        wires.append((out_net, [(sx, sy), (sx, f_y)]))
        sh_gnds.append(term(sh, gnd))
    if sh_gnds:
        gy_bus = min(y for _, y in sh_gnds) - 10.0
        for gx, gy in sh_gnds:
            wires.append((gnd, [(gx, gy), (gx, gy_bus)]))
        wires.append((gnd, [(min(x for x, _ in sh_gnds), gy_bus), (max(x for x, _ in sh_gnds), gy_bus)]))
        fgx = sh_gnds[0][0]
        wires.append((gnd, [(fgx, gy_bus), (fgx, gy_bus - 10.0)]))
        flags.append((gnd, (fgx, gy_bus - 10.0), "down"))
    ports.append((out_net, (out_end_x, f_y), "OUT", 1))
    return wires, flags, ports


# ---------------------------------------------------------------------------
# 5. Carbon Relay Output Channel Renderer
# ---------------------------------------------------------------------------
def _detect_relay_out(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    relays = [ref for ref, p in parts.items() if p["ref_prefix"] == "RLY"]
    cns = [ref for ref, p in parts.items() if p["ref_prefix"] in {"CN", "J", "TB"} and len(p["pins"]) == 2]
    drvs = [ref for ref, p in parts.items() if p["ref_prefix"] == "U"]
    if len(relays) != 1 or len(cns) != 1 or len(drvs) != 1 or len(parts) != 3:
        return None
    rly, cn, drv = relays[0], cns[0], drvs[0]
    rpins = {str(k): str(v).strip().upper() for k, v in parts[rly]["pins"].items()}
    cpins = {str(k): str(v).strip().upper() for k, v in parts[cn]["pins"].items()}
    dpins = {str(k): str(v).strip().upper() for k, v in parts[drv]["pins"].items()}
    if not {"1", "2", "3", "4"} <= set(rpins):
        return None
    coil_5v, coil_n, ac_a, ac_b = rpins["1"], rpins["2"], rpins["3"], rpins["4"]
    if set(cpins.values()) != {ac_a, ac_b}:
        return None
    if coil_n not in dpins.values():
        return None

    placed: dict[str, tuple[float, float, int]] = {
        drv: (-110.0, 0.0, 0),
        rly: (50.0, 0.0, 0),
        cn: (150.0, 0.0, 0),
    }
    # Arrange relay cleanly: 2(COIL-) bottom-left, 1(COIL+) top-left; 4(AC_B) bottom-right, 3(AC_A) top-right
    # Arrange CN so matching AC_B is bottom-left and AC_A is top-left -> zero crossing straight horizontal wires!
    cn_a_pin = next(k for k, v in cpins.items() if v == ac_a)
    cn_b_pin = next(k for k, v in cpins.items() if v == ac_b)
    topo = {
        "kind": "relay_out",
        "drv": drv, "rly": rly, "cn": cn,
        "coil_5v": coil_5v, "coil_n": coil_n, "ac_a": ac_a, "ac_b": ac_b,
        "symbol_pin_columns": {
            rly: {"L": ("2", "1"), "R": ("4", "3"), "pitch": 20},
            cn: {"L": (cn_b_pin, cn_a_pin), "R": (), "pitch": 20},
        },
    }
    return placed, topo


def _wire_relay_out(t: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    wires, flags, ports = [], [], []
    drv, rly, cn = t["drv"], t["rly"], t["cn"]
    coil_5v, coil_n, ac_a, ac_b = t["coil_5v"], t["coil_n"], t["ac_a"], t["ac_b"]

    def tip(peer: str, pin: str) -> tuple[float, float]:
        return points[peer][pin]["x"], points[peer][pin]["y"]

    def term(peer: str, net: str) -> tuple[float, float]:
        p = next(k for k, v in points[peer].items() if v["net"].upper() == net.upper())
        return tip(peer, p)

    # Driver non-NC pins: GND down, COIL_5V up, MCU_RLY port left, COIL_N to RLY.2
    rly_cx = points[rly]["2"]["cx"]
    r2_on_right = tip(rly, "2")[0] > rly_cx
    for _pin, info in points[drv].items():
        net = info["net"]
        if not _is_conn(net):
            continue
        px, py = info["x"], info["y"]
        if net.upper() == coil_n:
            rx, ry = tip(rly, "2")
            if r2_on_right:
                # Real SYS_LIB HF32F has pin 2 on bottom-right: route cleanly UNDER relay body!
                # Drop at px + 35 (clear of ULN2003 COM/GND flags at px+15 AND RLY.1 VCC5V at r1x-25).
                under_y = min(py, ry) - 40.0
                mid_x = px + 35.0
                wires.append((net, [(px, py), (mid_x, py), (mid_x, under_y), (rx + 10.0, under_y), (rx + 10.0, ry), (rx, ry)]))
            else:
                mid_x = round((px + rx) / 20.0) * 10.0
                wires.append((net, [(px, py), (mid_x, py), (mid_x, ry), (rx, ry)]))
        elif _is_gnd(net):
            side = -1.0 if px <= info["cx"] else 1.0
            wires.append((net, [(px, py), (px + side * 15.0, py), (px + side * 15.0, py - 15.0)]))
            flags.append((net, (px + side * 15.0, py - 15.0), "down"))
        elif net.upper() == coil_5v or _is_pwr(net):
            side = -1.0 if px <= info["cx"] else 1.0
            wires.append((net, [(px, py), (px + side * 15.0, py), (px + side * 15.0, py + 15.0)]))
            flags.append((net, (px + side * 15.0, py + 15.0), "up"))
        else:
            tx = px - 15.0
            wires.append((net, [(px, py), (tx, py)]))
            ports.append((net, (tx, py), "IN", -1))

    # RLY.1 (COIL_5V) up flag — clear of RLY.4 if RLY.4 is above RLY.1 on left side
    r1x, r1y = tip(rly, "1")
    r4x, r4y = tip(rly, "4")
    r4_on_left = r4x < rly_cx
    if r4_on_left:
        wires.append((coil_5v, [(r1x, r1y), (r1x - 25.0, r1y), (r1x - 25.0, r1y + 10.0)]))
        flags.append((coil_5v, (r1x - 25.0, r1y + 10.0), "up"))
    else:
        wires.append((coil_5v, [(r1x, r1y), (r1x - 15.0, r1y), (r1x - 15.0, r1y + 20.0)]))
        flags.append((coil_5v, (r1x - 15.0, r1y + 20.0), "up"))

    # RLY.3 -> CN(AC_A), RLY.4 -> CN(AC_B): orthogonal (over-top if RLY.4 is on left side!)
    r3x, r3y = tip(rly, "3")
    cna_x, cna_y = term(cn, ac_a)
    cnb_x, cnb_y = term(cn, ac_b)
    if abs(r3y - cna_y) > 0.1:
        mx_a = cna_x - 20.0
        wires.append((ac_a, [(r3x, r3y), (mx_a, r3y), (mx_a, cna_y), (cna_x, cna_y)]))
    else:
        wires.append((ac_a, [(r3x, r3y), (cna_x, cna_y)]))
    if r4_on_left:
        over_y = max(r4y, cnb_y, cna_y) + 35.0
        mx_b = cnb_x - 10.0
        wires.append((ac_b, [(r4x, r4y), (r4x - 10.0, r4y), (r4x - 10.0, over_y), (mx_b, over_y), (mx_b, cnb_y), (cnb_x, cnb_y)]))
    elif abs(r4y - cnb_y) > 0.1:
        mx_b = cnb_x - 10.0
        wires.append((ac_b, [(r4x, r4y), (mx_b, r4y), (mx_b, cnb_y), (cnb_x, cnb_y)]))
    else:
        wires.append((ac_b, [(r4x, r4y), (cnb_x, cnb_y)]))
    return wires, flags, ports


# ---------------------------------------------------------------------------
# 6. Carbon High-Side Current/Power Monitor Renderer (`INA226` / `INA219` / `INA228`)
# ---------------------------------------------------------------------------
INA_MPN_RE = re.compile(r"INA(?:226|219|228|229|238)", re.I)


def _detect_ina226(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    ics = [ref for ref, p in parts.items() if p["ref_prefix"] == "U" and INA_MPN_RE.search(p.get("mpn") or "")]
    if len(ics) != 1 or len(parts) < 4 or len(parts) > 10:
        return None
    u_ref = ics[0]
    upins = {str(k): str(v).strip().upper() for k, v in parts[u_ref]["pins"].items()}
    if not {"6", "7", "8", "9", "10"} <= set(upins):
        return None
    vs_net, gnd, vbus, kelv_n, kelv_p = upins["6"], upins["7"], upins["8"], upins["9"], upins["10"]
    if not (_is_gnd(gnd) and _is_pwr(vs_net) and _is_conn(kelv_p) and _is_conn(kelv_n)):
        return None

    rows = _two_pin_rows(parts)
    r_kp_l = [r for r in rows if r.startswith("R") and kelv_p in rows[r].values() and kelv_n not in rows[r].values()]
    r_kn_l = [r for r in rows if r.startswith("R") and kelv_n in rows[r].values() and kelv_p not in rows[r].values()]
    if len(r_kp_l) != 1 or len(r_kn_l) != 1:
        return None
    r_kp, r_kn = r_kp_l[0], r_kn_l[0]
    rail_in = next(v for v in rows[r_kp].values() if v != kelv_p)
    rail_out = next(v for v in rows[r_kn].values() if v != kelv_n)
    r_shunts = _between(rows, ("R",), rail_in, rail_out)
    if len(r_shunts) != 1:
        return None
    r_shunt = r_shunts[0]
    c_diff = _between(rows, ("C",), kelv_p, kelv_n)
    c_vdd = _between(rows, ("C",), vs_net, gnd)
    alert_net = upins.get("3", "")
    r_alert_pu = _between(rows, ("R",), vs_net, alert_net) if _is_conn(alert_net) else []
    covered = {u_ref, r_shunt, r_kp, r_kn, *c_diff, *c_vdd, *r_alert_pu}
    if covered != set(parts.keys()):
        return None

    # Textbook TI INA226 layout: U left (-50, 0), vertical C_diff + horizontal Kelvin R_kp/R_kn + vertical R_shunt right!
    placed: dict[str, tuple[float, float, int]] = {u_ref: (-50.0, 0.0, 0)}
    if c_diff:
        _put_2p(placed, rows, c_diff[0], 50.0, 50.0, kelv_p)
    _put_2p(placed, rows, r_kp, 110.0, 80.0, kelv_p, horizontal=True)
    _put_2p(placed, rows, r_kn, 110.0, 20.0, kelv_n, horizontal=True)
    _put_2p(placed, rows, r_shunt, 170.0, 50.0, rail_in)
    for i, cv in enumerate(c_vdd):
        _put_2p(placed, rows, cv, 60.0 + i * 40.0, -60.0, vs_net)
    if r_alert_pu:
        _put_2p(placed, rows, r_alert_pu[0], -130.0, -50.0, alert_net)

    topo = {
        "kind": "ina226",
        "ref": u_ref, "r_shunt": r_shunt, "r_kp": r_kp, "r_kn": r_kn,
        "c_diff": c_diff, "c_vdd": c_vdd, "r_alert_pu": r_alert_pu,
        "vs_net": vs_net, "gnd": gnd, "vbus": vbus,
        "kelv_p": kelv_p, "kelv_n": kelv_n, "rail_in": rail_in, "rail_out": rail_out, "alert_net": alert_net,
    }
    return placed, topo


def _wire_ina226(t: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    wires, flags, ports = [], [], []
    u_ref = t["ref"]
    vs_net, gnd, vbus = t["vs_net"], t["gnd"], t["vbus"]
    kelv_p, kelv_n, rail_in, rail_out, alert_net = t["kelv_p"], t["kelv_n"], t["rail_in"], t["rail_out"], t["alert_net"]

    def tip(peer: str, pin: str) -> tuple[float, float]:
        return points[peer][pin]["x"], points[peer][pin]["y"]

    def term(peer: str, net: str) -> tuple[float, float]:
        p = next(k for k, v in points[peer].items() if v["net"].upper() == net.upper())
        return tip(peer, p)

    # Right Kelvin pair + C_diff + vertical R_shunt + VDD24V_IN / VDD24V flags
    vp_x, vp_y = tip(u_ref, "10")
    kp_lx, kp_y = term(t["r_kp"], kelv_p)
    kp_x_turn = vp_x + 15.0
    wires.append((kelv_p, [(vp_x, vp_y), (kp_x_turn, vp_y), (kp_x_turn, kp_y), (kp_lx, kp_y)]))

    vn_x, vn_y = tip(u_ref, "9")
    kn_lx, kn_y = term(t["r_kn"], kelv_n)
    kn_x_turn = vn_x + 25.0
    wires.append((kelv_n, [(vn_x, vn_y), (kn_x_turn, vn_y), (kn_x_turn, kn_y), (kn_lx, kn_y)]))

    if t["c_diff"]:
        cd_tx, cd_ty = term(t["c_diff"][0], kelv_p)
        cd_bx, cd_by = term(t["c_diff"][0], kelv_n)
        if abs(cd_ty - kp_y) > 0.1:
            wires.append((kelv_p, [(cd_tx, cd_ty), (cd_tx, kp_y)]))
        if abs(cd_by - kn_y) > 0.1:
            wires.append((kelv_n, [(cd_bx, cd_by), (cd_bx, kn_y)]))

    kp_rx, _ = term(t["r_kp"], rail_in)
    sh_tx, sh_ty = term(t["r_shunt"], rail_in)
    wires.append((rail_in, [(kp_rx, kp_y), (sh_tx, kp_y)]))
    if abs(sh_ty - kp_y) > 0.1:
        wires.append((rail_in, [(sh_tx, sh_ty), (sh_tx, kp_y)]))
    wires.append((rail_in, [(sh_tx, kp_y), (sh_tx + 20.0, kp_y), (sh_tx + 20.0, kp_y + 15.0)]))
    flags.append((rail_in, (sh_tx + 20.0, kp_y + 15.0), "up"))

    kn_rx, _ = term(t["r_kn"], rail_out)
    sh_bx, sh_by = term(t["r_shunt"], rail_out)
    wires.append((rail_out, [(kn_rx, kn_y), (sh_bx, kn_y)]))
    if abs(sh_by - kn_y) > 0.1:
        wires.append((rail_out, [(sh_bx, sh_by), (sh_bx, kn_y)]))
    wires.append((rail_out, [(sh_bx, kn_y), (sh_bx + 45.0, kn_y), (sh_bx + 45.0, kn_y + 15.0)]))
    flags.append((rail_out, (sh_bx + 45.0, kn_y + 15.0), "up"))

    # VBUS (pin 8) -> directly into rail_out if same net, else up flag
    vb_x, vb_y = tip(u_ref, "8")
    if vbus == rail_out:
        wires.append((vbus, [(vb_x, vb_y), (sh_bx, vb_y), (sh_bx, kn_y)]))
    else:
        wires.append((vbus, [(vb_x, vb_y), (vb_x + 25.0, vb_y), (vb_x + 25.0, vb_y + 10.0)]))
        flags.append((vbus, (vb_x + 25.0, vb_y + 10.0), "up"))

    # GND (pin 7) -> straight down flag (clear of VS+ bus below)
    g7_x, g7_y = tip(u_ref, "7")
    wires.append((gnd, [(g7_x, g7_y), (g7_x + 15.0, g7_y), (g7_x + 15.0, g7_y - 25.0)]))
    flags.append((gnd, (g7_x + 15.0, g7_y - 25.0), "down"))

    # VS (pin 6) -> drop below GND/VBUS to C_vdd rail + VDD3V3 flag (zero overlap!)
    vs_x, vs_y = tip(u_ref, "6")
    if t["c_vdd"]:
        c_top_y = min(term(cv, vs_net)[1] for cv in t["c_vdd"])
        vs_bus_y = min(vs_y, c_top_y)
        vs_end_x = max(term(cv, vs_net)[0] for cv in t["c_vdd"]) + 25.0
        wires.append((vs_net, [(vs_x, vs_y), (vs_x + 30.0, vs_y), (vs_x + 30.0, vs_bus_y), (vs_end_x, vs_bus_y), (vs_end_x, vs_bus_y + 15.0)]))
        flags.append((vs_net, (vs_end_x, vs_bus_y + 15.0), "up"))
        for cv in t["c_vdd"]:
            cx, cy = term(cv, vs_net)
            if abs(cy - vs_bus_y) > 0.1:
                wires.append((vs_net, [(cx, cy), (cx, vs_bus_y)]))
            gx, gy = term(cv, gnd)
            wires.append((gnd, [(gx, gy), (gx, gy - 15.0)]))
            flags.append((gnd, (gx, gy - 15.0), "down"))
    else:
        wires.append((vs_net, [(vs_x, vs_y), (vs_x + 35.0, vs_y), (vs_x + 35.0, vs_y - 10.0)]))
        flags.append((vs_net, (vs_x + 35.0, vs_y - 10.0), "up"))

    # Left pins of U (1..5): GND pins exit UP-LEFT above ALERT/SDA/SCL; signals exit cleanly LEFT!
    left_gnds = []
    for pno in ("1", "2", "3", "4", "5"):
        if pno not in points[u_ref]:
            continue
        info = points[u_ref][pno]
        net = info["net"]
        if not _is_conn(net):
            continue
        px, py = info["x"], info["y"]
        if _is_gnd(net):
            left_gnds.append((px, py, net))
        elif net.upper() == alert_net and t["r_alert_pu"]:
            pu_tx, pu_ty = term(t["r_alert_pu"][0], alert_net)
            port_x = min(px - 25.0, pu_tx - 15.0)
            wires.append((net, [(px, py), (port_x, py)]))
            wires.append((net, [(pu_tx, pu_ty), (pu_tx, py)]))
            ports.append((net, (port_x, py), "OUT", -1))
            pu_bx, pu_by = term(t["r_alert_pu"][0], vs_net)
            wires.append((vs_net, [(pu_bx, pu_by), (pu_bx - 15.0, pu_by), (pu_bx - 15.0, pu_by + 15.0)]))
            flags.append((vs_net, (pu_bx - 15.0, pu_by + 15.0), "up"))
        else:
            port_x = px - 25.0
            wires.append((net, [(px, py), (port_x, py)]))
            ports.append((net, (port_x, py), "BI", -1))

    if left_gnds:
        gx_bus = min(x for x, _, _ in left_gnds) - 15.0
        min_gy = min(y for _, y, _ in left_gnds)
        max_gy = max(y for _, y, _ in left_gnds)
        g_name = left_gnds[0][2]
        for gx, gy, _ in left_gnds:
            wires.append((g_name, [(gx, gy), (gx_bus, gy)]))
        if max_gy > min_gy:
            wires.append((g_name, [(gx_bus, min_gy), (gx_bus, max_gy)]))
        # Route UP-LEFT clear of ALERT (pin 3) and SDA/SCL (pins 4/5) below
        top_y = max_gy + 20.0
        flag_x = gx_bus - 15.0
        wires.append((g_name, [(gx_bus, max_gy), (gx_bus, top_y), (flag_x, top_y), (flag_x, top_y - 5.0)]))
        flags.append((g_name, (flag_x, top_y - 5.0), "down"))
    return wires, flags, ports


# ---------------------------------------------------------------------------
# 7. Carbon RS-485 Transceiver Renderer (`THVD1410` / `MAX3485` / `SP3485` / `MAX485`)
# ---------------------------------------------------------------------------
RS485_MPN_RE = re.compile(r"(?:THVD14\d\d|MAX(?:3?485|13487)|SP3485|SN65HVD\d+|SIT3485|ADM2483)", re.I)


def _detect_rs485(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    ics = [ref for ref, p in parts.items() if p["ref_prefix"] == "U" and RS485_MPN_RE.search(p.get("mpn") or "")]
    if len(ics) != 1 or len(parts) < 5 or len(parts) > 14:
        return None
    u_ref = ics[0]
    upins = {str(k): str(v).strip().upper() for k, v in parts[u_ref]["pins"].items()}
    if not {"1", "2", "3", "4", "5", "6", "7", "8"} <= set(upins):
        return None
    rx_net, re_net, de_net, tx_net = upins["1"], upins["2"], upins["3"], upins["4"]
    gnd, ic_a, ic_b, vcc = upins["5"], upins["6"], upins["7"], upins["8"]
    if not (_is_gnd(gnd) and _is_pwr(vcc) and _is_conn(ic_a) and _is_conn(ic_b)):
        return None

    rows = _two_pin_rows(parts)
    # Optional series resistors on A / B
    r_a = next((r for r in rows if r.startswith("R") and ic_a in rows[r].values()
                and not _is_pwr(next(v for v in rows[r].values() if v != ic_a))
                and not _is_gnd(next(v for v in rows[r].values() if v != ic_a))), None)
    r_b = next((r for r in rows if r.startswith("R") and r != r_a and ic_b in rows[r].values()
                and not _is_pwr(next(v for v in rows[r].values() if v != ic_b))
                and not _is_gnd(next(v for v in rows[r].values() if v != ic_b))), None)
    bus_a = next(v for v in rows[r_a].values() if v != ic_a) if r_a else ic_a
    bus_b = next(v for v in rows[r_b].values() if v != ic_b) if r_b else ic_b

    r_de_pd = _between(rows, ("R",), de_net, gnd)
    r_pu = _between(rows, ("R",), bus_a, vcc)
    r_pd = _between(rows, ("R",), bus_b, gnd)
    c_vcc = _between(rows, ("C",), vcc, gnd)

    # Termination resistor: either direct BUS_A <-> BUS_B, or R_term + 2-pin JP in series
    r_term_direct = _between(rows, ("R",), bus_a, bus_b)
    r_term: str | None = r_term_direct[0] if r_term_direct else None
    jp_ref: str | None = None
    term_mid = ""
    if not r_term:
        for r in rows:
            if not r.startswith("R") or r in {r_a, r_b, *r_de_pd, *r_pu, *r_pd}:
                continue
            vals = set(rows[r].values())
            if bus_a in vals:
                cand_mid = next(v for v in vals if v != bus_a)
                jp_cand = next((j for j, p in parts.items() if p["ref_prefix"] in {"JP", "J", "H"}
                                and len(p["pins"]) == 2 and {str(v).strip().upper() for v in p["pins"].values()} == {cand_mid, bus_b}), None)
                if jp_cand:
                    r_term, jp_ref, term_mid = r, jp_cand, cand_mid
                    break

    tvs = next((ref for ref, p in parts.items() if p["ref_prefix"] in {"D", "TVS"}
                and {str(v).strip().upper() for v in p["pins"].values()} >= {bus_a, bus_b, gnd}), None)
    cn = next((ref for ref, p in parts.items() if p["ref_prefix"] in {"CN", "J", "TB"} and ref != jp_ref
               and {str(v).strip().upper() for v in p["pins"].values()} >= {bus_a, bus_b}), None)

    covered = {u_ref, *([r_a] if r_a else []), *([r_b] if r_b else []), *r_de_pd, *r_pu, *r_pd, *c_vcc,
               *([r_term] if r_term else []), *([jp_ref] if jp_ref else []), *([tvs] if tvs else []), *([cn] if cn else [])}
    if covered != set(parts.keys()) or not cn:
        return None

    placed: dict[str, tuple[float, float, int]] = {u_ref: (-140.0, 0.0, 0)}
    if r_de_pd:
        _put_2p(placed, rows, r_de_pd[0], -190.0, -60.0, de_net)
    if r_a:
        _put_2p(placed, rows, r_a, 0.0, 50.0, ic_a, horizontal=True)
    if r_b:
        _put_2p(placed, rows, r_b, 0.0, -50.0, ic_b, horizontal=True)
    if r_pu:
        _put_2p(placed, rows, r_pu[0], 50.0, 90.0, vcc)
    if r_pd:
        _put_2p(placed, rows, r_pd[0], 50.0, -90.0, bus_b)
    if r_term and jp_ref:
        _put_2p(placed, rows, r_term, 90.0, 20.0, bus_a)
        placed[jp_ref] = (150.0, -20.0, 0)
    elif r_term:
        _put_2p(placed, rows, r_term, 90.0, 0.0, bus_a)
    for i, cv in enumerate(c_vcc):
        _put_2p(placed, rows, cv, -100.0 - i * 40.0, -80.0, vcc)
    if tvs:
        placed[tvs] = (250.0, 0.0, 0)
    placed[cn] = (370.0, 0.0, 0)

    # Order TVS / CN / JP pins top-to-bottom cleanly matching BUS_A (+45), BUS_B (-45), GND (bottom)
    sym_cols: dict[str, dict[str, Any]] = {}
    if jp_ref:
        jp_p = {str(k): str(v).strip().upper() for k, v in parts[jp_ref]["pins"].items()}
        p_mid = next(k for k, v in jp_p.items() if v == term_mid)
        p_b = next(k for k, v in jp_p.items() if v == bus_b)
        sym_cols[jp_ref] = {"L": (p_b, p_mid), "R": (), "pitch": 20}
    for comp in (tvs, cn):
        if not comp:
            continue
        cp = {str(k): str(v).strip().upper() for k, v in parts[comp]["pins"].items()}
        p_a = next((k for k, v in cp.items() if v == bus_a), None)
        p_b = next((k for k, v in cp.items() if v == bus_b), None)
        p_g = next((k for k, v in cp.items() if _is_gnd(v)), None)
        ordered_l = tuple(k for k in (p_g, p_b, p_a) if k is not None)
        if len(ordered_l) == len(cp):
            sym_cols[comp] = {"L": ordered_l, "R": (), "pitch": 20}

    topo = {
        "kind": "rs485",
        "ref": u_ref, "r_a": r_a, "r_b": r_b, "r_de_pd": r_de_pd, "r_pu": r_pu, "r_pd": r_pd,
        "r_term": r_term, "jp_ref": jp_ref, "term_mid": term_mid, "tvs": tvs, "cn": cn, "c_vcc": c_vcc,
        "rx_net": rx_net, "re_net": re_net, "de_net": de_net, "tx_net": tx_net,
        "gnd": gnd, "vcc": vcc, "ic_a": ic_a, "ic_b": ic_b, "bus_a": bus_a, "bus_b": bus_b,
        "symbol_pin_columns": sym_cols,
    }
    return placed, topo


def _wire_rs485(t: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    wires, flags, ports = [], [], []
    u_ref = t["ref"]
    gnd, vcc = t["gnd"], t["vcc"]
    ic_a, ic_b, bus_a, bus_b = t["ic_a"], t["ic_b"], t["bus_a"], t["bus_b"]

    def tip(peer: str, pin: str) -> tuple[float, float]:
        return points[peer][pin]["x"], points[peer][pin]["y"]

    def term(peer: str, net: str) -> tuple[float, float]:
        p = next(k for k, v in points[peer].items() if v["net"].upper() == net.upper())
        return tip(peer, p)

    # Left MCU pins: RX (1), RE#/DE (2/3 tied if same net), TX (4)
    rx_x, rx_y = tip(u_ref, "1")
    re_x, re_y = tip(u_ref, "2")
    de_x, de_y = tip(u_ref, "3")
    tx_x, tx_y = tip(u_ref, "4")
    port_x = min(rx_x, re_x, de_x, tx_x) - 30.0
    wires.append((t["tx_net"], [(tx_x, tx_y), (port_x, tx_y)]))
    ports.append((t["tx_net"], (port_x, tx_y), "IN", -1))
    wires.append((t["rx_net"], [(rx_x, rx_y), (port_x, rx_y)]))
    ports.append((t["rx_net"], (port_x, rx_y), "OUT", -1))
    if t["re_net"] == t["de_net"]:
        tie_x = de_x - 10.0
        wires.append((t["de_net"], [(de_x, de_y), (tie_x, de_y), (tie_x, re_y), (re_x, re_y)]))
        wires.append((t["de_net"], [(tie_x, de_y), (port_x, de_y)]))
        ports.append((t["de_net"], (port_x, de_y), "IN", -1))
        if t["r_de_pd"]:
            pd_tx, pd_ty = term(t["r_de_pd"][0], t["de_net"])
            wires.append((t["de_net"], [(tie_x, re_y), (pd_tx, re_y), (pd_tx, pd_ty)]))
            gx, gy = term(t["r_de_pd"][0], gnd)
            wires.append((gnd, [(gx, gy), (gx, gy - 15.0)]))
            flags.append((gnd, (gx, gy - 15.0), "down"))
    else:
        wires.append((t["de_net"], [(de_x, de_y), (port_x, de_y)]))
        ports.append((t["de_net"], (port_x, de_y), "IN", -1))
        wires.append((t["re_net"], [(re_x, re_y), (port_x, re_y)]))
        ports.append((t["re_net"], (port_x, re_y), "IN", -1))

    # U VCC (8) & GND (5)
    v8_x, v8_y = tip(u_ref, "8")
    wires.append((vcc, [(v8_x, v8_y), (v8_x + 15.0, v8_y), (v8_x + 15.0, v8_y + 15.0)]))
    flags.append((vcc, (v8_x + 15.0, v8_y + 15.0), "up"))
    g5_x, g5_y = tip(u_ref, "5")
    wires.append((gnd, [(g5_x, g5_y), (g5_x + 15.0, g5_y), (g5_x + 15.0, g5_y - 20.0)]))
    flags.append((gnd, (g5_x + 15.0, g5_y - 20.0), "down"))
    for cv in t["c_vcc"]:
        vx, vy = term(cv, vcc)
        wires.append((vcc, [(vx, vy), (vx, vy + 15.0)]))
        flags.append((vcc, (vx, vy + 15.0), "up"))
        gx, gy = term(cv, gnd)
        wires.append((gnd, [(gx, gy), (gx, gy - 15.0)]))
        flags.append((gnd, (gx, gy - 15.0), "down"))

    # U.6 (A) -> R_a -> BUS_A rail; U.7 (B) -> R_b -> BUS_B rail (world coordinates!)
    ua_x, ua_y = tip(u_ref, "6")
    ub_x, ub_y = tip(u_ref, "7")
    u_cy = points[u_ref]["6"]["cy"]
    bus_a_y, bus_b_y = u_cy + 45.0, u_cy - 45.0
    if t["r_a"]:
        ra_lx, ra_y = term(t["r_a"], ic_a)
        ra_rx, _ = term(t["r_a"], bus_a)
        bus_a_y = ra_y
        wires.append((ic_a, [(ua_x, ua_y), (ra_lx - 20.0, ua_y), (ra_lx - 20.0, ra_y), (ra_lx, ra_y)]))
        bus_a_start_x = ra_rx
    else:
        bus_a_start_x = ua_x + 25.0
        wires.append((bus_a, [(ua_x, ua_y), (bus_a_start_x, ua_y), (bus_a_start_x, bus_a_y)]))

    if t["r_b"]:
        rb_lx, rb_y = term(t["r_b"], ic_b)
        rb_rx, _ = term(t["r_b"], bus_b)
        bus_b_y = rb_y
        wires.append((ic_b, [(ub_x, ub_y), (rb_lx - 10.0, ub_y), (rb_lx - 10.0, rb_y), (rb_lx, rb_y)]))
        bus_b_start_x = rb_rx
    else:
        bus_b_start_x = ub_x + 35.0
        wires.append((bus_b, [(ub_x, ub_y), (bus_b_start_x, ub_y), (bus_b_start_x, bus_b_y)]))

    # Parallel BUS_A & BUS_B trunk right to CN
    cn_ax, cn_ay = term(t["cn"], bus_a)
    cn_bx, cn_by = term(t["cn"], bus_b)
    cn_drop_x = cn_ax - 15.0
    wires.append((bus_a, [(bus_a_start_x, bus_a_y), (cn_drop_x, bus_a_y), (cn_drop_x, cn_ay), (cn_ax, cn_ay)]))
    wires.append((bus_b, [(bus_b_start_x, bus_b_y), (cn_drop_x - 10.0, bus_b_y), (cn_drop_x - 10.0, cn_by), (cn_bx, cn_by)]))

    # Bias R_pu (BUS_A -> VCC) and R_pd (BUS_B -> GND)
    if t["r_pu"]:
        px, py = term(t["r_pu"][0], bus_a)
        wires.append((bus_a, [(px, py), (px, bus_a_y)]))
        vx, vy = term(t["r_pu"][0], vcc)
        wires.append((vcc, [(vx, vy), (vx, vy + 15.0)]))
        flags.append((vcc, (vx, vy + 15.0), "up"))
    if t["r_pd"]:
        px, py = term(t["r_pd"][0], bus_b)
        wires.append((bus_b, [(px, py), (px, bus_b_y)]))
        gx, gy = term(t["r_pd"][0], gnd)
        wires.append((gnd, [(gx, gy), (gx, gy - 15.0)]))
        flags.append((gnd, (gx, gy - 15.0), "down"))

    # Termination 120R (+ optional JP)
    if t["r_term"] and t["jp_ref"]:
        rt_ax, rt_ay = term(t["r_term"], bus_a)
        rt_mx, rt_my = term(t["r_term"], t["term_mid"])
        jp_mx, jp_my = term(t["jp_ref"], t["term_mid"])
        jp_bx, jp_by = term(t["jp_ref"], bus_b)
        wires.append((bus_a, [(rt_ax, rt_ay), (rt_ax, bus_a_y)]))
        wires.append((t["term_mid"], [(rt_mx, rt_my), (rt_mx, jp_my), (jp_mx, jp_my)]))
        wires.append((bus_b, [(jp_bx, jp_by), (jp_bx - 10.0, jp_by), (jp_bx - 10.0, bus_b_y)]))
    elif t["r_term"]:
        rt_ax, rt_ay = term(t["r_term"], bus_a)
        rt_bx, rt_by = term(t["r_term"], bus_b)
        wires.append((bus_a, [(rt_ax, rt_ay), (rt_ax, bus_a_y)]))
        wires.append((bus_b, [(rt_bx, rt_by), (rt_bx, bus_b_y)]))

    # TVS & CN taps + GND flags (respect actual outward pin side for SYS_LIB PSM712!)
    if t["tvs"]:
        ta_x, ta_y = term(t["tvs"], bus_a)
        tb_x, tb_y = term(t["tvs"], bus_b)
        tg_pin = next(k for k, v in points[t["tvs"]].items() if v["net"].upper() == gnd.upper())
        tg_x, tg_y = points[t["tvs"]][tg_pin]["x"], points[t["tvs"]][tg_pin]["y"]
        tg_side = 1.0 if tg_x > points[t["tvs"]][tg_pin]["cx"] else -1.0
        wires.append((bus_a, [(ta_x, ta_y), (ta_x - 10.0, ta_y), (ta_x - 10.0, bus_a_y)]))
        wires.append((bus_b, [(tb_x, tb_y), (tb_x - 20.0, tb_y), (tb_x - 20.0, bus_b_y)]))
        wires.append((gnd, [(tg_x, tg_y), (tg_x + tg_side * 10.0, tg_y), (tg_x + tg_side * 10.0, tg_y - 25.0)]))
        flags.append((gnd, (tg_x + tg_side * 10.0, tg_y - 25.0), "down"))
    if any(v["net"].upper() == gnd for v in points[t["cn"]].values()):
        cg_x, cg_y = term(t["cn"], gnd)
        wires.append((gnd, [(cg_x, cg_y), (cg_x - 10.0, cg_y), (cg_x - 10.0, cg_y - 20.0)]))
        flags.append((gnd, (cg_x - 10.0, cg_y - 20.0), "down"))
    return wires, flags, ports


# ---------------------------------------------------------------------------
# 8. Carbon Isolated CAN / CAN-FD Renderer (`ISO7721` + `B0505S` + `TCAN1044/TJA1051`)
# ---------------------------------------------------------------------------
CAN_XCVR_MPN_RE = re.compile(r"(?:TCAN10\d\d|TJA10(?:4\d|5\d)|SN65HVD23\d|SIT10\d\d)", re.I)
DIG_ISO_MPN_RE = re.compile(r"(?:ISO77\d\d|ADUM120\d|CA-IS37\d\d|NSI822\d)", re.I)
ISO_DCDC_MPN_RE = re.compile(r"(?:B0505S|B0305S|F0505S|B1205S)", re.I)


def _detect_can_isolated(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    xcvrs = [ref for ref, p in parts.items() if p["ref_prefix"] == "U" and CAN_XCVR_MPN_RE.search(p.get("mpn") or "")]
    isos = [ref for ref, p in parts.items() if p["ref_prefix"] == "U" and DIG_ISO_MPN_RE.search(p.get("mpn") or "")]
    dcdcs = [ref for ref, p in parts.items() if p["ref_prefix"] == "U" and ISO_DCDC_MPN_RE.search(p.get("mpn") or "")]
    if len(xcvrs) != 1 or len(isos) != 1 or len(dcdcs) > 1 or len(parts) < 6 or len(parts) > 16:
        return None
    u_can, u_iso = xcvrs[0], isos[0]
    u_dc = dcdcs[0] if dcdcs else None
    cpins = {str(k): str(v).strip().upper() for k, v in parts[u_can]["pins"].items()}
    ipins = {str(k): str(v).strip().upper() for k, v in parts[u_iso]["pins"].items()}
    if not {"1", "2", "3", "4", "6", "7"} <= set(cpins) or not {"1", "2", "3", "4", "5", "6", "7", "8"} <= set(ipins):
        return None
    iso_txd, gnd_iso, vcc_iso, iso_rxd = cpins["1"], cpins["2"], cpins["3"], cpins["4"]
    canl, canh = cpins["6"], cpins["7"]
    stb_net = cpins.get("8", "")
    vdd_mcu, gnd_mcu = ipins["1"], ipins["4"]
    if not (_is_gnd(gnd_iso) and _is_pwr(vcc_iso) and _is_conn(canh) and _is_conn(canl)):
        return None

    rows = _two_pin_rows(parts)
    r_stb = _between(rows, ("R",), stb_net, gnd_iso) if _is_conn(stb_net) and not _is_gnd(stb_net) else []
    c_mcu = _between(rows, ("C",), vdd_mcu, gnd_mcu)
    c_iso = _between(rows, ("C",), vcc_iso, gnd_iso)
    # Split termination (`60.4Ω` + `60.4Ω` + `4.7nF`) or single `120Ω` termination
    r_term_direct = _between(rows, ("R",), canh, canl)
    r_sh: str | None = None
    r_sl: str | None = None
    c_split: str | None = None
    split_mid = ""
    if not r_term_direct:
        for r1 in rows:
            if not r1.startswith("R") or canh not in rows[r1].values():
                continue
            mid = next(v for v in rows[r1].values() if v != canh)
            r2_l = _between(rows, ("R",), mid, canl)
            cs_l = _between(rows, ("C",), mid, gnd_iso)
            if r2_l:
                r_sh, r_sl, split_mid = r1, r2_l[0], mid
                c_split = cs_l[0] if cs_l else None
                break

    tvs = next((ref for ref, p in parts.items() if p["ref_prefix"] in {"D", "TVS"}
                and {str(v).strip().upper() for v in p["pins"].values()} >= {canh, canl, gnd_iso}), None)
    cn = next((ref for ref, p in parts.items() if p["ref_prefix"] in {"CN", "J", "TB"}
               and {str(v).strip().upper() for v in p["pins"].values()} >= {canh, canl}), None)
    covered = {u_can, u_iso, *([u_dc] if u_dc else []), *r_stb, *c_mcu, *c_iso, *r_term_direct,
               *([r_sh] if r_sh else []), *([r_sl] if r_sl else []), *([c_split] if c_split else []),
               *([tvs] if tvs else []), *([cn] if cn else [])}
    if covered != set(parts.keys()) or not cn:
        return None

    placed: dict[str, tuple[float, float, int]] = {
        u_iso: (-220.0, 50.0, 0),
        u_can: (10.0, 50.0, 0),
    }
    if u_dc:
        placed[u_dc] = (-220.0, -80.0, 0)
    if r_stb:
        _put_2p(placed, rows, r_stb[0], 85.0, -30.0, stb_net)
    if r_sh and r_sl:
        _put_2p(placed, rows, r_sh, 155.0, 80.0, canh)
        _put_2p(placed, rows, r_sl, 155.0, 10.0, split_mid)
        if c_split:
            _put_2p(placed, rows, c_split, 205.0, -60.0, split_mid)
    elif r_term_direct:
        _put_2p(placed, rows, r_term_direct[0], 155.0, 40.0, canh)
    if tvs:
        tvs_rot = 270 if re.search(r"PESD1CAN|NUP2105", parts[tvs].get("mpn") or "", re.I) else 0
        placed[tvs] = (280.0, 40.0, tvs_rot)
    placed[cn] = (400.0, 40.0, 0)
    for i, cm in enumerate(c_mcu):
        _put_2p(placed, rows, cm, -250.0 - i * 40.0, -215.0, vdd_mcu)
    for i, ci in enumerate(c_iso):
        _put_2p(placed, rows, ci, -110.0 + i * 50.0, -215.0, vcc_iso)

    sym_cols: dict[str, dict[str, Any]] = {
        # ISO7721: GND bottom, signals middle, VCC top -> zero flag/signal collision!
        u_iso: {"L": ("4", "2", "3", "1"), "R": ("5", "7", "6", "8"), "pitch": 20},
    }
    can_right = tuple(k for k in ("9", "8", "6", "7", "5") if k in cpins)
    can_left = tuple(k for k in ("2", "1", "4", "3") if k in cpins)
    if len(can_left) + len(can_right) == len(cpins):
        sym_cols[u_can] = {"L": can_left, "R": can_right, "pitch": 20}
    for comp in (tvs, cn):
        if not comp:
            continue
        cp = {str(k): str(v).strip().upper() for k, v in parts[comp]["pins"].items()}
        p_h = next((k for k, v in cp.items() if v == canh), None)
        p_l = next((k for k, v in cp.items() if v == canl), None)
        p_g = next((k for k, v in cp.items() if _is_gnd(v)), None)
        ordered_l = tuple(k for k in (p_g, p_l, p_h) if k is not None)
        if len(ordered_l) == len(cp):
            sym_cols[comp] = {"L": ordered_l, "R": (), "pitch": 20}

    topo = {
        "kind": "can_isolated",
        "u_can": u_can, "u_iso": u_iso, "u_dc": u_dc, "r_stb": r_stb,
        "c_mcu": c_mcu, "c_iso": c_iso, "r_term_direct": r_term_direct,
        "r_sh": r_sh, "r_sl": r_sl, "c_split": c_split, "split_mid": split_mid,
        "tvs": tvs, "cn": cn,
        "iso_txd": iso_txd, "iso_rxd": iso_rxd, "gnd_iso": gnd_iso, "vcc_iso": vcc_iso,
        "vdd_mcu": vdd_mcu, "gnd_mcu": gnd_mcu, "canh": canh, "canl": canl, "stb_net": stb_net,
        "symbol_pin_columns": sym_cols,
    }
    return placed, topo


def _wire_can_isolated(t: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    wires, flags, ports = [], [], []
    u_can, u_iso, u_dc = t["u_can"], t["u_iso"], t["u_dc"]
    gnd_iso, vcc_iso, vdd_mcu, gnd_mcu = t["gnd_iso"], t["vcc_iso"], t["vdd_mcu"], t["gnd_mcu"]
    canh, canl, iso_txd, iso_rxd = t["canh"], t["canl"], t["iso_txd"], t["iso_rxd"]

    def tip(peer: str, pin: str) -> tuple[float, float]:
        return points[peer][pin]["x"], points[peer][pin]["y"]

    def term(peer: str, net: str) -> tuple[float, float]:
        p = next(k for k, v in points[peer].items() if v["net"].upper() == net.upper())
        return tip(peer, p)

    # 1. U_iso left side (MCU domain) — stagger VCC/GND stubs cleanly so pins at ±15 never touch TX/RX at ±5!
    left_port_x = min(info["x"] for info in points[u_iso].values() if info["x"] < info["cx"]) - 35.0
    for _pin, info in points[u_iso].items():
        net = info["net"]
        if not _is_conn(net):
            continue
        px, py = info["x"], info["y"]
        if px < info["cx"]:
            if _is_pwr(net):
                wires.append((net, [(px, py), (px - 10.0, py), (px - 10.0, py + 5.0)]))
                flags.append((net, (px - 10.0, py + 5.0), "up"))
            elif _is_gnd(net):
                wires.append((net, [(px, py), (px - 20.0, py), (px - 20.0, py - 5.0)]))
                flags.append((net, (px - 20.0, py - 5.0), "down"))
            else:
                wires.append((net, [(px, py), (left_port_x, py)]))
                ports.append((net, (left_port_x, py), "BI", -1))
        else:
            if _is_pwr(net):
                wires.append((net, [(px, py), (px + 15.0, py), (px + 15.0, py + 15.0)]))
                flags.append((net, (px + 15.0, py + 15.0), "up"))
            elif _is_gnd(net):
                wires.append((net, [(px, py), (px + 15.0, py), (px + 15.0, py - 15.0)]))
                flags.append((net, (px + 15.0, py - 15.0), "down"))

    # Direct ISO_TXD & ISO_RXD between U_iso right and U_can left
    ix_t, iy_t = term(u_iso, iso_txd)
    cx_t, cy_t = tip(u_can, "1")
    mid_tx = round((ix_t + cx_t) / 20.0) * 10.0 - 5.0
    wires.append((iso_txd, [(ix_t, iy_t), (mid_tx, iy_t), (mid_tx, cy_t), (cx_t, cy_t)]))

    ix_r, iy_r = term(u_iso, iso_rxd)
    cx_r, cy_r = tip(u_can, "4")
    mid_rx = round((ix_r + cx_r) / 20.0) * 10.0 + 5.0
    wires.append((iso_rxd, [(ix_r, iy_r), (mid_rx, iy_r), (mid_rx, cy_r), (cx_r, cy_r)]))

    # U_can remaining pins (VCC, GND, VIO, EP, STB)
    for pin_k, info in points[u_can].items():
        if pin_k in {"1", "4", "6", "7"}:
            continue
        net = info["net"]
        if not _is_conn(net):
            continue
        px, py = info["x"], info["y"]
        side = -1.0 if px < info["cx"] else 1.0
        if pin_k == "8" and t["r_stb"]:
            stx, sty = term(t["r_stb"][0], t["stb_net"])
            wires.append((net, [(px, py), (stx, py), (stx, sty)]))
            gx, gy = term(t["r_stb"][0], gnd_iso)
            wires.append((gnd_iso, [(gx, gy), (gx, gy - 15.0)]))
            flags.append((gnd_iso, (gx, gy - 15.0), "down"))
        elif _is_pwr(net):
            if side > 0 and py < info["cy"]:
                # Bottom-right VIO/NC power pin (e.g. TCAN1044 pin 5): exit down-left under U_can, clear of R_stb & CANL!
                wires.append((net, [(px, py), (px + 15.0, py), (px + 15.0, py - 40.0), (px - 25.0, py - 40.0), (px - 25.0, py - 30.0)]))
                flags.append((net, (px - 25.0, py - 30.0), "up"))
            else:
                off_x = 15.0 if side < 0 else 20.0
                dy_f = 5.0 if side < 0 else 15.0
                wires.append((net, [(px, py), (px + side * off_x, py), (px + side * off_x, py + dy_f)]))
                flags.append((net, (px + side * off_x, py + dy_f), "up"))
        elif _is_gnd(net):
            if side > 0 and py > info["cy"]:
                # Top-right EP GND pin (e.g. TCAN1044 pin 9): exit UP-RIGHT clear of STB/CANH below!
                wires.append((net, [(px, py), (px + 15.0, py), (px + 15.0, py + 25.0), (px + 30.0, py + 25.0), (px + 30.0, py + 20.0)]))
                flags.append((net, (px + 30.0, py + 20.0), "down"))
            else:
                off_x = 10.0 if side < 0 else 25.0
                dy_f = -5.0 if side < 0 else -15.0
                wires.append((net, [(px, py), (px + side * off_x, py), (px + side * off_x, py + dy_f)]))
                flags.append((net, (px + side * off_x, py + dy_f), "down"))

    # 2. Optional B0505S DC-DC isolator (planar non-crossing routing for BOTH 2-sided and 1-sided SYS_LIB B0505S!)
    if u_dc:
        dc_pins = [(pk, info) for pk, info in sorted(points[u_dc].items(), key=lambda kv: kv[1]["y"]) if _is_conn(info["net"])]
        all_left = dc_pins and all(info["x"] <= info["cx"] for _, info in dc_pins)
        if all_left and len(dc_pins) >= 2:
            # 1-sided SYS_LIB B0505S (bottom-to-top: 4:+VO, 3:0V, 2:VIN, 1:GND):
            # lowest PWR routes cleanly under body to RIGHT; others fan out non-crossing LEFT!
            bot_y = min(info["y"] for _, info in dc_pins) - 15.0
            top_y = max(info["y"] for _, info in dc_pins) + 25.0
            left_x = min(info["x"] for _, info in dc_pins)
            right_clear_x = max(info["cx"] + 55.0, left_x + 75.0)
            for idx_p, (_pk, info) in enumerate(dc_pins):
                net = info["net"]
                px, py = info["x"], info["y"]
                if idx_p == 0 and _is_pwr(net):
                    # Bottom-most isolated +VO: step left 10 -> under body -> right side UP flag
                    wires.append((net, [(px, py), (px - 10.0, py), (px - 10.0, bot_y), (right_clear_x, bot_y), (right_clear_x, bot_y + 15.0)]))
                    flags.append((net, (right_clear_x, bot_y + 15.0), "up"))
                elif _is_gnd(net) and idx_p == len(dc_pins) - 1:
                    # Top-most GND: step left 15 -> up above pins -> left 20 -> down flag (clears VIN below)
                    wires.append((net, [(px, py), (px - 15.0, py), (px - 15.0, top_y), (px - 35.0, top_y), (px - 35.0, top_y - 5.0)]))
                    flags.append((net, (px - 35.0, top_y - 5.0), "down"))
                elif _is_pwr(net):
                    # Middle VIN: step far left past top GND -> UP flag
                    tx = left_x - 65.0 - idx_p * 10.0
                    wires.append((net, [(px, py), (tx, py), (tx, py + 15.0)]))
                    flags.append((net, (tx, py + 15.0), "up"))
                elif _is_gnd(net):
                    # Lower 0V (GND_ISO): step left 35 (clear of bottom +VO at -10) -> DOWN flag
                    tx = left_x - 35.0
                    wires.append((net, [(px, py), (tx, py), (tx, bot_y - 5.0)]))
                    flags.append((net, (tx, bot_y - 5.0), "down"))
        else:
            side_counts = {-1.0: 0, 1.0: 0}
            for _pin, info in dc_pins:
                net = info["net"]
                px, py = info["x"], info["y"]
                side = -1.0 if px <= info["cx"] else 1.0
                off_x = 15.0 + side_counts[side] * 15.0
                side_counts[side] += 1
                if _is_pwr(net):
                    wires.append((net, [(px, py), (px + side * off_x, py), (px + side * off_x, py + 10.0)]))
                    flags.append((net, (px + side * off_x, py + 10.0), "up"))
                elif _is_gnd(net):
                    wires.append((net, [(px, py), (px + side * off_x, py), (px + side * off_x, py - 10.0)]))
                    flags.append((net, (px + side * off_x, py - 10.0), "down"))

    # Decoupling caps (MCU + ISO domains)
    for cap_list, pwr_n, gnd_n in ((t["c_mcu"], vdd_mcu, gnd_mcu), (t["c_iso"], vcc_iso, gnd_iso)):
        if not cap_list:
            continue
        tops = [term(c, pwr_n) for c in cap_list]
        bots = [term(c, gnd_n) for c in cap_list]
        ty = max(y for _, y in tops) + 10.0
        by = min(y for _, y in bots) - 10.0
        for tx, y0 in tops:
            wires.append((pwr_n, [(tx, y0), (tx, ty)]))
        for bx, y0 in bots:
            wires.append((gnd_n, [(bx, y0), (bx, by)]))
        if len(cap_list) > 1:
            wires.append((pwr_n, [(min(x for x, _ in tops), ty), (max(x for x, _ in tops), ty)]))
            wires.append((gnd_n, [(min(x for x, _ in bots), by), (max(x for x, _ in bots), by)]))
        fx = tops[0][0]
        wires.append((pwr_n, [(fx, ty), (fx, ty + 15.0)]))
        flags.append((pwr_n, (fx, ty + 15.0), "up"))
        wires.append((gnd_n, [(fx, by), (fx, by - 15.0)]))
        flags.append((gnd_n, (fx, by - 15.0), "down"))

    # 3. Parallel CANH (top) and CANL (bottom) bus rails in WORLD coordinates -> Split Term -> TVS -> CN
    ch_x, ch_y = tip(u_can, "7")
    cl_x, cl_y = tip(u_can, "6")
    u_cy = points[u_can]["7"]["cy"]
    bus_h_y = u_cy + 55.0
    bus_l_y = u_cy - 65.0
    if t["r_sh"] and t["r_sl"]:
        bus_h_y = max(bus_h_y, term(t["r_sh"], canh)[1] + 10.0)
        bus_l_y = min(bus_l_y, term(t["r_sl"], canl)[1] - 10.0)
    cn_hx, cn_hy = term(t["cn"], canh)
    cn_lx, cn_ly = term(t["cn"], canl)
    h_rise_x = ch_x + 40.0
    l_drop_x = cl_x + 50.0
    cn_drop_x = cn_hx - 15.0
    wires.append((canh, [(ch_x, ch_y), (h_rise_x, ch_y), (h_rise_x, bus_h_y), (cn_drop_x, bus_h_y), (cn_drop_x, cn_hy), (cn_hx, cn_hy)]))
    wires.append((canl, [(cl_x, cl_y), (l_drop_x, cl_y), (l_drop_x, bus_l_y), (cn_drop_x - 10.0, bus_l_y), (cn_drop_x - 10.0, cn_ly), (cn_lx, cn_ly)]))

    if t["r_sh"] and t["r_sl"]:
        sh_tx, sh_ty = term(t["r_sh"], canh)
        sh_mx, sh_my = term(t["r_sh"], t["split_mid"])
        sl_mx, sl_my = term(t["r_sl"], t["split_mid"])
        sl_bx, sl_by = term(t["r_sl"], canl)
        wires.append((canh, [(sh_tx, sh_ty), (sh_tx, bus_h_y)]))
        wires.append((canl, [(sl_bx, sl_by), (sl_bx, bus_l_y)]))
        wires.append((t["split_mid"], [(sh_mx, sh_my), (sl_mx, sl_my)]))
        if t["c_split"]:
            cs_tx, cs_ty = term(t["c_split"], t["split_mid"])
            mid_y = round((sh_my + sl_my) / 10.0) * 5.0
            wires.append((t["split_mid"], [(sh_mx, mid_y), (cs_tx, mid_y), (cs_tx, cs_ty)]))
            gx, gy = term(t["c_split"], gnd_iso)
            wires.append((gnd_iso, [(gx, gy), (gx, gy - 15.0)]))
            flags.append((gnd_iso, (gx, gy - 15.0), "down"))
    elif t["r_term_direct"]:
        rt_hx, rt_hy = term(t["r_term_direct"][0], canh)
        rt_lx, rt_ly = term(t["r_term_direct"][0], canl)
        wires.append((canh, [(rt_hx, rt_hy), (rt_hx, bus_h_y)]))
        wires.append((canl, [(rt_lx, rt_ly), (rt_lx, bus_l_y)]))

    if t["tvs"]:
        th_x, th_y = term(t["tvs"], canh)
        tl_x, tl_y = term(t["tvs"], canl)
        tg_pin = next(k for k, v in points[t["tvs"]].items() if v["net"].upper() == gnd_iso.upper())
        tg_x, tg_y = points[t["tvs"]][tg_pin]["x"], points[t["tvs"]][tg_pin]["y"]
        tg_side = 1.0 if tg_x > points[t["tvs"]][tg_pin]["cx"] else -1.0
        wires.append((canh, [(th_x, th_y), (th_x - 10.0, th_y), (th_x - 10.0, bus_h_y)]))
        wires.append((canl, [(tl_x, tl_y), (tl_x - 20.0, tl_y), (tl_x - 20.0, bus_l_y)]))
        wires.append((gnd_iso, [(tg_x, tg_y), (tg_x + tg_side * 15.0, tg_y), (tg_x + tg_side * 15.0, tg_y - 25.0)]))
        flags.append((gnd_iso, (tg_x + tg_side * 15.0, tg_y - 25.0), "down"))
    if any(v["net"].upper() == gnd_iso for v in points[t["cn"]].values()):
        cg_x, cg_y = term(t["cn"], gnd_iso)
        wires.append((gnd_iso, [(cg_x, cg_y), (cg_x - 35.0, cg_y), (cg_x - 35.0, cg_y - 20.0)]))
        flags.append((gnd_iso, (cg_x - 35.0, cg_y - 20.0), "down"))
    return wires, flags, ports


# ---------------------------------------------------------------------------
# Public Dispatcher
# ---------------------------------------------------------------------------
def carbon_block_layout(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    """Detect and lay out any recognized Carbon-standard industrial or atomic subcircuit."""
    for detector in (
        _detect_ldo, _detect_surge_entry, _detect_opto_di, _detect_highside_do,
        _detect_relay_out, _detect_ina226, _detect_rs485, _detect_can_isolated,
    ):
        hit = detector(parts)
        if hit is not None:
            return hit
    return carbon_atomic_layout(parts)


def carbon_block_wires(topo: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    """Emit collision-free direct wires, flags, and Off-Page Connectors for a Carbon subcircuit."""
    kind = topo["kind"]
    if kind == "ldo":
        return _wire_ldo(topo, points)
    if kind == "surge_entry":
        return _wire_surge_entry(topo, points)
    if kind == "opto_di":
        return _wire_opto_di(topo, points)
    if kind == "highside_do":
        return _wire_highside_do(topo, points)
    if kind == "relay_out":
        return _wire_relay_out(topo, points)
    if kind == "ina226":
        return _wire_ina226(topo, points)
    if kind == "rs485":
        return _wire_rs485(topo, points)
    if kind == "can_isolated":
        return _wire_can_isolated(topo, points)
    return carbon_atomic_wires(topo, points)
    raise ValueError(f"Unknown carbon topology kind: {kind}")
