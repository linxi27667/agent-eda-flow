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
from .sch_patterns import pattern_block_layout, pattern_block_wires, wire_usblc6_bridge

GND_RE = re.compile(r"^(?:GND|VSS|AGND|DGND|PGND|VSSA|AVSS|DVSS|TVSS|GND_.*|.*_GND)$", re.IGNORECASE)
PWR_RE = re.compile(
    r"^(?:VPP|VDD|VCC|VIN|VOUT|VBUS|VBAT|AVDD|DVDD|PVDD|VDDA|AVCC|DVCC|PVCC|VCCA|RAIL_|24V_|5V_|3V3_|1V8_|1V2_|BUS_24V|PROTECTED_24V|WET_24V|COIL_5V|\+?(?:1V[0-9]|1\.[0-9]V|2V[58]|3V[038]|3\.3V|5V|5\.0V|12V|24V)(?:_|$))",
    re.IGNORECASE,
)
RETURN_RE = re.compile(r"(?:^|_)(?:GND|VSS|COM|RTN|RETURN)(?:_|$|\d)", re.IGNORECASE)

LDO_MPN_RE = re.compile(
    r"(?:TLV1117|AMS1117|LM1117|AP2114|AP2112|ME6217|ME6211|ME6206|ME6209|MIC29302|RT9013|RT9080|XC6206|XC6210|HT7333|SPX3819|TPS7A|TLV700|TLV743|TLV755|SGM2019|LP2985|LP5907|LD1117)",
    re.IGNORECASE,
)
SYNC_BUCK_MPN_RE = re.compile(
    r"(?:SY8089|SY8088|TLV62569|TLV62568|MP1605|MP2155|RY9121|RY9120|RY8310|MT3410|ETA3409|TPS562200|TPS563201|JW5068)",
    re.IGNORECASE,
)
USBC_MPN_RE = re.compile(r"(?:TYPE-?C|USB-?C|USB_C)", re.IGNORECASE)
RF_CONN_MPN_RE = re.compile(r"(?:U\.?FL|IPEX|SMA|RF-SMD|FRF05002)", re.IGNORECASE)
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


_NON_PWR_SIGNAL_SUFFIX_RE = re.compile(
    r"(?:_EN|_FB|_SW|_LX|_PG|_PGOOD|_BST|_BOOT|_SS|_COMP|_SENSE|_ISNS|_CTRL|_MON|_DET|"
    r"_DRV|_GATE|_PWM|_STAT|_FAULT|_GOOD|_OK|_MODE|_SYNC|_RST|_CLK|_DATA|_SDA|_SCL|"
    r"_INT|_IRQ|_CS|_TX|_RX|_DN|_DP|_DM|_LED|_DIV|_ADC|_DAC|_SHDN|_SLEEP|_WAKE)$",
    re.IGNORECASE,
)


def _is_pwr(net: str) -> bool:
    u = str(net or "").strip().upper()
    if not u or _is_gnd(u) or _NON_PWR_SIGNAL_SUFFIX_RE.search(u):
        return False
    return bool(PWR_RE.match(u))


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
    if len(ics) != 1 or len(parts) < 3 or len(parts) > 12:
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

    def _rail_v(net: str) -> float:
        m = re.search(r"(\d+)V(\d*)", net)
        return float(f"{m[1]}.{m[2] or 0}") if m else 0.0

    rail_cands = [n for n in pwr_nets if _between(rows, ("C",), n, gnd)]
    if len(rail_cands) < 2:
        return None
    # Detect optional input ferrite bead / series inductor feeding one of the candidate rails
    l_in: str | None = None
    vin_raw = ""
    bead_fed: set[str] = set()
    for r, rpins in rows.items():
        if r.startswith(("L", "FB")) and not r.startswith("LED"):
            vals = list(rpins.values())
            for cand in rail_cands:
                if cand in vals:
                    other = next((v for v in vals if v != cand), "")
                    if other and not _is_gnd(other):
                        l_in = r
                        vin_raw = other
                        bead_fed.add(cand)
                        break
    # Identify VIN vs VOUT: bead-fed rail or pin-1/higher-voltage rail wins as VIN
    if len(bead_fed) == 1:
        vin = next(iter(bead_fed))
        vout = next(n for n in rail_cands if n != vin)
    else:
        rail_cands.sort(key=lambda n: (-_rail_v(n), 0 if u_pins.get("1") == n else 1, n))
        vin, vout = rail_cands[0], rail_cands[1]

    in_caps = _between(rows, ("C",), vin, gnd)
    out_caps = _between(rows, ("C",), vout, gnd)
    tp_out = [r for r in rows if r.startswith("TP") and vout in rows[r].values() and gnd in rows[r].values()]
    covered = {u_ref, *in_caps, *out_caps, *tp_out, *([l_in] if l_in else [])}
    if covered != set(parts.keys()):
        return None

    placed: dict[str, tuple[float, float, int]] = {u_ref: (0.0, 0.0, 0)}
    for i, c_ref in enumerate(in_caps):
        _put_2p(placed, rows, c_ref, -95.0 - i * 65.0, -40.0, vin)
    if l_in:
        lx = -95.0 - max(1, len(in_caps)) * 65.0 - 25.0
        _put_2p(placed, rows, l_in, lx, 10.0, vin_raw, horizontal=True)
    for i, c_ref in enumerate(out_caps):
        _put_2p(placed, rows, c_ref, 95.0 + i * 65.0, -40.0, vout)
    for i, tp_ref in enumerate(tp_out):
        # Place 2-pin TP headers at rot=0 (pins facing LEFT) so wires never pierce TP body!
        placed[tp_ref] = (95.0 + max(1, len(out_caps)) * 65.0 + 35.0 + i * 75.0, -35.0, 0)

    # Pin columns: VIN/EN/GND on LEFT, VOUT/NC on RIGHT (bottom-to-top)
    left_pins = [k for k, v in u_pins.items() if v in {gnd, vin}]
    right_pins = [k for k, v in u_pins.items() if k not in left_pins]
    left_pins.sort(key=lambda k: (0 if u_pins[k] == gnd else 1, int(k) if k.isdigit() else 99))
    right_pins.sort(key=lambda k: (0 if not _is_conn(u_pins[k]) else 1, int(k) if k.isdigit() else 99))

    topo = {
        "kind": "ldo",
        "ref": u_ref,
        "vin": vin,
        "vin_raw": vin_raw,
        "l_in": l_in,
        "vout": vout,
        "gnd": gnd,
        "in_caps": in_caps,
        "out_caps": out_caps,
        "tp_out": tp_out,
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

    # Left VIN horizontal bus tying optional input bead L_in + all VIN pins + input caps + VIN flag
    vin_pts = [tip(ref, k) for k in vin_pins]
    gnd_left_ys = [tip(ref, k)[1] for k in gnd_pins if tip(ref, k)[0] <= points[ref][k]["cx"]]
    lower_vin_below_gnd = [
        (px, py) for px, py in vin_pts
        if gnd_left_ys and px <= points[ref][vin_pins[0]]["cx"] and py < min(gnd_left_ys) - 0.5
    ]
    upper_vin_pts = [(px, py) for px, py in vin_pts if (px, py) not in lower_vin_below_gnd] or vin_pts
    vin_y = max(y for _, y in upper_vin_pts)
    vin_x_pin = min(x for x, _ in upper_vin_pts)
    if t.get("l_in"):
        l_in = t["l_in"]
        vin_raw = t["vin_raw"]
        llx, lly = term(l_in, vin_raw)
        lrx, lry = term(l_in, vin)
        vin_y = lry
        wires.append((vin, [(lrx, vin_y), (vin_x_pin, vin_y)]))
        wires.append((vin_raw, [(llx, lly), (llx - 20.0, lly), (llx - 20.0, lly + 15.0)]))
        flags.append((vin_raw, (llx - 20.0, lly + 15.0), "up"))
    else:
        in_left_x = min(term(c, vin)[0] for c in t["in_caps"]) - 25.0
        wires.append((vin, [(in_left_x, vin_y), (vin_x_pin, vin_y)]))
        wires.append((vin, [(in_left_x, vin_y), (in_left_x, vin_y + 15.0)]))
        flags.append((vin, (in_left_x, vin_y + 15.0), "up"))
    for px, py in upper_vin_pts:
        if abs(py - vin_y) > 0.1:
            wires.append((vin, [(px, py), (px - 15.0, py), (px - 15.0, vin_y)]))
    if lower_vin_below_gnd:
        cx_u = points[ref][vin_pins[0]]["cx"]
        for px, py_ce in lower_vin_below_gnd:
            ce_y = py_ce - 40.0
            ce_flag_x = cx_u - 5.0
            wires.append((vin, [(px, py_ce), (px - 10.0, py_ce), (px - 10.0, ce_y), (ce_flag_x, ce_y), (ce_flag_x, ce_y + 5.0)]))
            flags.append((vin, (ce_flag_x, ce_y + 5.0), "up"))
    for c in t["in_caps"]:
        cx, cy = term(c, vin)
        wires.append((vin, [(cx, cy), (cx, vin_y)]))

    # Right VOUT horizontal bus tying all VOUT pins + output caps + optional TP + VOUT flag
    vout_pts = [tip(ref, k) for k in vout_pins]
    vout_y = max(y for _, y in vout_pts)
    vout_x_pin = max(x for x, _ in vout_pts)
    out_xs: list[float] = [vout_x_pin + 25.0]
    for px, py in vout_pts:
        if abs(py - vout_y) > 0.1:
            wires.append((vout, [(px, py), (px + 15.0, py), (px + 15.0, vout_y)]))
    for c in t["out_caps"]:
        cx, cy = term(c, vout)
        wires.append((vout, [(cx, cy), (cx, vout_y)]))
        out_xs.append(cx)
    for tp_ref in (t.get("tp_out") or []):
        tpx, tpy = term(tp_ref, vout)
        tgx, tgy = term(tp_ref, gnd)
        if abs(tpx - tgx) < 1.0:
            # Same-side left-facing 2-pin header (rot=0): step cleanly LEFT (-15) then UP to vout_y!
            tx = tpx - 15.0
            wires.append((vout, [(tpx, tpy), (tx, tpy), (tx, vout_y)]))
            out_xs.append(tx)
        else:
            wires.append((vout, [(tpx, tpy), (tpx, vout_y)]))
            out_xs.append(tpx)
    out_right_x = max(out_xs) + 25.0
    wires.append((vout, [(vout_x_pin, vout_y), (out_right_x, vout_y)]))
    wires.append((vout, [(out_right_x, vout_y), (out_right_x, vout_y + 15.0)]))
    flags.append((vout, (out_right_x, vout_y + 15.0), "up"))

    # Shared bottom GND bus tying IC GND + all input/output caps + optional TP cleanly
    cap_gnds = [term(c, gnd) for c in [*t["in_caps"], *t["out_caps"]]]
    tp_gnd_entries: list[tuple[float, float, bool]] = []
    for tp_ref in (t.get("tp_out") or []):
        tpx, _ = term(tp_ref, vout)
        tgx, tgy = term(tp_ref, gnd)
        tp_gnd_entries.append((tgx, tgy, abs(tpx - tgx) < 1.0))
    all_gnd_ys = [y for _, y in cap_gnds] + [y for _, y, _ in tp_gnd_entries]
    gnd_bus_y = min(all_gnd_ys) - (35.0 if lower_vin_below_gnd else 20.0)
    min_gx = min([x for x, _ in cap_gnds] + [x - (20.0 if s else 0.0) for x, _, s in tp_gnd_entries])
    max_gx = max([x for x, _ in cap_gnds] + [x - (20.0 if s else 0.0) for x, _, s in tp_gnd_entries])
    for gx, gy in cap_gnds:
        wires.append((gnd, [(gx, gy), (gx, gnd_bus_y)]))
    for gx, gy, same_side in tp_gnd_entries:
        if same_side:
            tx = gx - 20.0
            wires.append((gnd, [(gx, gy), (tx, gy), (tx, gnd_bus_y)]))
        else:
            wires.append((gnd, [(gx, gy), (gx, gnd_bus_y)]))
    for k in gnd_pins:
        px, py = tip(ref, k)
        side = -1.0 if px <= points[ref][k]["cx"] else 1.0
        drop_x = px + side * (20.0 if lower_vin_below_gnd else (25.0 if len(vin_pins) > 1 and side < 0 else 20.0))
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
    if len(relays) != 1 or len(cns) != 1:
        return None
    if not ((len(drvs) == 1 and len(parts) == 3) or (len(drvs) == 0 and len(parts) == 2)):
        return None
    rly, cn = relays[0], cns[0]
    drv = drvs[0] if drvs else None
    rpins = {str(k): str(v).strip().upper() for k, v in parts[rly]["pins"].items()}
    cpins = {str(k): str(v).strip().upper() for k, v in parts[cn]["pins"].items()}
    if not {"1", "2", "3", "4"} <= set(rpins):
        return None
    coil_5v, coil_n, ac_a, ac_b = rpins["1"], rpins["2"], rpins["3"], rpins["4"]
    if set(cpins.values()) != {ac_a, ac_b}:
        return None
    if drv is not None:
        dpins = {str(k): str(v).strip().upper() for k, v in parts[drv]["pins"].items()}
        if coil_n not in dpins.values():
            return None
        placed: dict[str, tuple[float, float, int]] = {
            drv: (-110.0, 0.0, 0),
            rly: (50.0, 0.0, 0),
            cn: (150.0, 0.0, 0),
        }
    else:
        placed = {
            rly: (-40.0, 0.0, 0),
            cn: (70.0, 0.0, 0),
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

    # Driver non-NC pins (when co-located in 3-part block) OR Off-Page-Connector for shared ULN2003 (2-part block)
    rly_cx = points[rly]["2"]["cx"]
    r2_on_right = tip(rly, "2")[0] > rly_cx
    if drv is not None:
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
    else:
        rx, ry = tip(rly, "2")
        if r2_on_right:
            under_y = ry - 30.0
            left_x = min(tip(rly, "1")[0], tip(rly, "4")[0]) - 25.0
            wires.append((coil_n, [(rx, ry), (rx + 10.0, ry), (rx + 10.0, under_y), (left_x, under_y)]))
            ports.append((coil_n, (left_x, under_y), "IN", -1))
        else:
            tx = rx - 20.0
            wires.append((coil_n, [(rx, ry), (tx, ry)]))
            ports.append((coil_n, (tx, ry), "IN", -1))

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

    placed: dict[str, tuple[float, float, int]] = {u_ref: (-170.0, 0.0, 0)}
    if r_de_pd:
        _put_2p(placed, rows, r_de_pd[0], -220.0, -60.0, de_net)
    if r_a:
        _put_2p(placed, rows, r_a, 10.0, 50.0, ic_a, horizontal=True)
    if r_b:
        _put_2p(placed, rows, r_b, 10.0, -60.0, ic_b, horizontal=True)
    if r_pu:
        _put_2p(placed, rows, r_pu[0], 60.0, 90.0, vcc)
    if r_pd:
        _put_2p(placed, rows, r_pd[0], 60.0, -100.0, bus_b)
    if r_term and jp_ref:
        _put_2p(placed, rows, r_term, 100.0, 20.0, bus_a)
        placed[jp_ref] = (160.0, -20.0, 0)
    elif r_term:
        _put_2p(placed, rows, r_term, 100.0, 0.0, bus_a)
    for i, cv in enumerate(c_vcc):
        _put_2p(placed, rows, cv, -130.0 - i * 40.0, -80.0, vcc)
    if tvs:
        placed[tvs] = (260.0, 0.0, 0)
    placed[cn] = (380.0, 0.0, 0)

    # Order U4 (2=RE#/3=DE at bottom right above R_de_pd, 6=A above 7=B) & TVS / CN / JP pins cleanly for zero crossings
    sym_cols: dict[str, dict[str, Any]] = {
        u_ref: {"L": ("2", "3", "4", "1"), "R": ("5", "7", "6", "8"), "pitch": 20},
    }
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
        jog_a = round((ua_x + ra_lx) / 20.0) * 10.0 - 5.0 if ua_y < ub_y else ra_lx - 20.0
        wires.append((ic_a, [(ua_x, ua_y), (jog_a, ua_y), (jog_a, ra_y), (ra_lx, ra_y)]))
        bus_a_start_x = ra_rx
    else:
        bus_a_start_x = ua_x + 25.0
        wires.append((bus_a, [(ua_x, ua_y), (bus_a_start_x, ua_y), (bus_a_start_x, bus_a_y)]))

    if t["r_b"]:
        rb_lx, rb_y = term(t["r_b"], ic_b)
        rb_rx, _ = term(t["r_b"], bus_b)
        bus_b_y = rb_y
        jog_b = round((ub_x + rb_lx) / 20.0) * 10.0 + 5.0 if ua_y < ub_y else rb_lx - 10.0
        wires.append((ic_b, [(ub_x, ub_y), (jog_b, ub_y), (jog_b, rb_y), (rb_lx, rb_y)]))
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
        wires.append((gnd, [(tg_x, tg_y), (tg_x + tg_side * 10.0, tg_y), (tg_x + tg_side * 10.0, tg_y - 10.0)]))
        flags.append((gnd, (tg_x + tg_side * 10.0, tg_y - 10.0), "down"))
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
# 8b. Carbon Non-Isolated CAN / CAN-FD Renderer (`SN65HVD230` / `TJA1050` / `TCAN1044`)
# ---------------------------------------------------------------------------
def _detect_can_direct(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    xcvrs = [ref for ref, p in parts.items() if p["ref_prefix"] == "U" and CAN_XCVR_MPN_RE.search(p.get("mpn") or "")]
    isos = [ref for ref, p in parts.items() if p["ref_prefix"] == "U" and DIG_ISO_MPN_RE.search(p.get("mpn") or "")]
    if len(xcvrs) != 1 or isos or len(parts) < 3 or len(parts) > 12:
        return None
    u_can = xcvrs[0]
    cpins = {str(k): str(v).strip().upper() for k, v in parts[u_can]["pins"].items()}
    if not {"1", "2", "3", "4", "6", "7"} <= set(cpins):
        return None
    txd_net, gnd_net, vcc_net, rxd_net = cpins["1"], cpins["2"], cpins["3"], cpins["4"]
    canl, canh = cpins["6"], cpins["7"]
    stb_net = cpins.get("8", "")
    if not (_is_gnd(gnd_net) and _is_pwr(vcc_net) and _is_conn(canh) and _is_conn(canl)):
        return None

    rows = _two_pin_rows(parts)
    r_stb = _between(rows, ("R",), stb_net, gnd_net) if _is_conn(stb_net) and not _is_gnd(stb_net) else []
    c_vcc = _between(rows, ("C",), vcc_net, gnd_net)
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
            cs_l = _between(rows, ("C",), mid, gnd_net)
            if r2_l:
                r_sh, r_sl, split_mid = r1, r2_l[0], mid
                c_split = cs_l[0] if cs_l else None
                break

    tvs = next((ref for ref, p in parts.items() if p["ref_prefix"] in {"D", "TVS"}
                and {str(v).strip().upper() for v in p["pins"].values()} >= {canh, canl, gnd_net}), None)
    cn = next((ref for ref, p in parts.items() if p["ref_prefix"] in {"CN", "J", "TB"}
               and {str(v).strip().upper() for v in p["pins"].values()} >= {canh, canl}), None)
    covered = {u_can, *r_stb, *c_vcc, *r_term_direct,
               *([r_sh] if r_sh else []), *([r_sl] if r_sl else []), *([c_split] if c_split else []),
               *([tvs] if tvs else []), *([cn] if cn else [])}
    if covered != set(parts.keys()) or not cn:
        return None

    placed: dict[str, tuple[float, float, int]] = {u_can: (-150.0, 20.0, 0)}
    if r_stb:
        _put_2p(placed, rows, r_stb[0], -85.0, -75.0, stb_net)
    for i, cv in enumerate(c_vcc):
        _put_2p(placed, rows, cv, -210.0 - i * 40.0, -75.0, vcc_net)
    if r_sh and r_sl:
        _put_2p(placed, rows, r_sh, 45.0, 65.0, canh)
        _put_2p(placed, rows, r_sl, 45.0, -15.0, split_mid)
        if c_split:
            _put_2p(placed, rows, c_split, 105.0, 5.0, split_mid)
    elif r_term_direct:
        _put_2p(placed, rows, r_term_direct[0], 45.0, 20.0, canh)
    if tvs:
        placed[tvs] = (205.0, 20.0, 0)
    placed[cn] = (325.0, 20.0, 0)

    sym_cols: dict[str, dict[str, Any]] = {}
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
        "kind": "can_direct",
        "u_can": u_can, "r_stb": r_stb, "c_vcc": c_vcc, "r_term_direct": r_term_direct,
        "r_sh": r_sh, "r_sl": r_sl, "c_split": c_split, "split_mid": split_mid,
        "tvs": tvs, "cn": cn,
        "txd_net": txd_net, "rxd_net": rxd_net, "gnd_net": gnd_net, "vcc_net": vcc_net,
        "canh": canh, "canl": canl, "stb_net": stb_net,
        "symbol_pin_columns": sym_cols,
    }
    return placed, topo


def _wire_can_direct(t: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    wires, flags, ports = [], [], []
    u_can = t["u_can"]
    gnd_net, vcc_net, canh, canl = t["gnd_net"], t["vcc_net"], t["canh"], t["canl"]

    def tip(peer: str, pin: str) -> tuple[float, float]:
        return points[peer][pin]["x"], points[peer][pin]["y"]

    def term(peer: str, net: str) -> tuple[float, float]:
        p = next(k for k, v in points[peer].items() if v["net"].upper() == net.upper())
        return tip(peer, p)

    # 1. Left-side MCU signals & power flags on U_can
    left_xs = [info["x"] for info in points[u_can].values() if info["x"] < info["cx"]]
    port_x = (min(left_xs) if left_xs else points[u_can]["1"]["x"]) - 35.0
    for pin_k, info in points[u_can].items():
        if pin_k in {"6", "7"}:
            continue
        net = info["net"]
        if not _is_conn(net):
            continue
        px, py = info["x"], info["y"]
        side = -1.0 if px < info["cx"] else 1.0
        if pin_k in {"1", "4"}:
            wires.append((net, [(px, py), (port_x, py)]))
            ports.append((net, (port_x, py), "IN" if pin_k == "1" else "OUT", -1))
        elif pin_k == "8" and t["r_stb"]:
            stx, sty = term(t["r_stb"][0], t["stb_net"])
            if side > 0 and py > points[u_can]["7"]["y"]:
                top_y = py + 25.0
                wires.append((net, [(px, py), (px + 15.0, py), (px + 15.0, top_y), (stx, top_y), (stx, sty)]))
            else:
                wires.append((net, [(px, py), (stx, py), (stx, sty)]))
            gx, gy = term(t["r_stb"][0], gnd_net)
            wires.append((gnd_net, [(gx, gy), (gx, gy - 15.0)]))
            flags.append((gnd_net, (gx, gy - 15.0), "down"))
        elif _is_pwr(net):
            off_x = 15.0 if side < 0 else 20.0
            wires.append((net, [(px, py), (px + side * off_x, py), (px + side * off_x, py + 15.0)]))
            flags.append((net, (px + side * off_x, py + 15.0), "up"))
        elif _is_gnd(net):
            off_x = 15.0 if side < 0 else 20.0
            wires.append((net, [(px, py), (px + side * off_x, py), (px + side * off_x, py - 15.0)]))
            flags.append((net, (px + side * off_x, py - 15.0), "down"))

    for cv in t["c_vcc"]:
        vx, vy = term(cv, vcc_net)
        wires.append((vcc_net, [(vx, vy), (vx, vy + 15.0)]))
        flags.append((vcc_net, (vx, vy + 15.0), "up"))
        gx, gy = term(cv, gnd_net)
        wires.append((gnd_net, [(gx, gy), (gx, gy - 15.0)]))
        flags.append((gnd_net, (gx, gy - 15.0), "down"))

    # 2. Parallel CANH (top) and CANL (bottom) rails -> Split Term / 120R -> TVS -> CN
    ch_x, ch_y = tip(u_can, "7")
    cl_x, cl_y = tip(u_can, "6")
    u_cy = points[u_can]["7"]["cy"]
    bus_h_y = u_cy + 65.0
    bus_l_y = u_cy - 80.0
    if t["r_sh"] and t["r_sl"]:
        bus_h_y = max(bus_h_y, term(t["r_sh"], canh)[1] + 15.0)
        bus_l_y = min(bus_l_y, term(t["r_sl"], canl)[1] - 25.0)
    cn_hx, cn_hy = term(t["cn"], canh)
    cn_lx, cn_ly = term(t["cn"], canl)
    stb_max_x = term(t["r_stb"][0], t["stb_net"])[0] if t["r_stb"] else cl_x
    h_rise_x = max(ch_x + 35.0, stb_max_x + 25.0)
    l_drop_x = max(cl_x + 45.0, stb_max_x + 35.0)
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
            gx, gy = term(t["c_split"], gnd_net)
            wires.append((gnd_net, [(gx, gy), (gx, gy - 15.0)]))
            flags.append((gnd_net, (gx, gy - 15.0), "down"))
    elif t["r_term_direct"]:
        rt_hx, rt_hy = term(t["r_term_direct"][0], canh)
        rt_lx, rt_ly = term(t["r_term_direct"][0], canl)
        wires.append((canh, [(rt_hx, rt_hy), (rt_hx, bus_h_y)]))
        wires.append((canl, [(rt_lx, rt_ly), (rt_lx, bus_l_y)]))

    if t["tvs"]:
        th_x, th_y = term(t["tvs"], canh)
        tl_x, tl_y = term(t["tvs"], canl)
        tg_pin = next(k for k, v in points[t["tvs"]].items() if v["net"].upper() == gnd_net.upper())
        tg_x, tg_y = points[t["tvs"]][tg_pin]["x"], points[t["tvs"]][tg_pin]["y"]
        tg_side = 1.0 if tg_x > points[t["tvs"]][tg_pin]["cx"] else -1.0
        wires.append((canh, [(th_x, th_y), (th_x - 10.0, th_y), (th_x - 10.0, bus_h_y)]))
        wires.append((canl, [(tl_x, tl_y), (tl_x - 20.0, tl_y), (tl_x - 20.0, bus_l_y)]))
        wires.append((gnd_net, [(tg_x, tg_y), (tg_x + tg_side * 15.0, tg_y), (tg_x + tg_side * 15.0, tg_y - 25.0)]))
        flags.append((gnd_net, (tg_x + tg_side * 15.0, tg_y - 25.0), "down"))
    if any(v["net"].upper() == gnd_net for v in points[t["cn"]].values()):
        cg_x, cg_y = term(t["cn"], gnd_net)
        wires.append((gnd_net, [(cg_x, cg_y), (cg_x - 35.0, cg_y), (cg_x - 35.0, cg_y - 20.0)]))
        flags.append((gnd_net, (cg_x - 35.0, cg_y - 20.0), "down"))
    return wires, flags, ports


# ---------------------------------------------------------------------------
# 9. Carbon Compact Synchronous Buck Renderer (`SY8089`, `TLV62569`, `MP1605`, ...)
# ---------------------------------------------------------------------------
def _detect_sync_buck(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    ics = [
        ref for ref, p in parts.items()
        if p["ref_prefix"] == "U" and SYNC_BUCK_MPN_RE.search(f"{p.get('mpn') or ''} {p.get('value') or ''}")
    ]
    if len(ics) != 1 or len(parts) < 4 or len(parts) > 18:
        return None
    u_ref = ics[0]
    u_pins = {str(k): str(v).strip().upper() for k, v in (parts[u_ref]["pins"] or {}).items()}
    if not {"1", "2", "3", "4", "5"} <= set(u_pins):
        return None
    rows = _two_pin_rows(parts)
    inds = [r for r in rows if r.startswith("L") and not r.startswith("LED")]
    if len(inds) != 1:
        return None
    l_ref = inds[0]
    l_nets = set(rows[l_ref].values())
    # Identify SW/LX pin (the IC pin touching inductor L)
    sw_pin = next((k for k, v in u_pins.items() if v in l_nets), None)
    if not sw_pin:
        return None
    sw_net = u_pins[sw_pin]
    vout_net = next((n for n in l_nets if n != sw_net), "")
    gnd_pins = [k for k, v in u_pins.items() if _is_gnd(v)]
    if not vout_net or not gnd_pins:
        return None
    gnd = u_pins[gnd_pins[0]]
    # Find VIN (power rail with input cap or Pin 4 on standard SOT-23-5 SY8089/TLV62569)
    vin_pin = "4" if (u_pins.get("4") and not _is_gnd(u_pins["4"]) and u_pins["4"] != sw_net) else next(
        (k for k, v in u_pins.items() if k not in {sw_pin, *gnd_pins} and _is_pwr(v) and v != vout_net),
        None,
    )
    if not vin_pin:
        return None
    vin_net = u_pins[vin_pin]
    # Remaining pins: EN (typically Pin 1) & FB (typically Pin 5)
    rem_pins = [k for k in u_pins if k not in {sw_pin, vin_pin, *gnd_pins}]

    def _has_fb_divider(pin_k: str) -> bool:
        pnet = u_pins[pin_k]
        has_top = any(r.startswith("R") and pnet in rows[r].values() and vout_net in rows[r].values() for r in rows)
        has_bot = any(r.startswith("R") and pnet in rows[r].values() and gnd in rows[r].values() for r in rows)
        return has_top and has_bot

    fb_pin = (
        next((k for k in rem_pins if _has_fb_divider(k)), None)
        or next((k for k in rem_pins if "FB" in u_pins[k] or "ADJ" in u_pins[k]), None)
        or ("5" if "5" in rem_pins else (rem_pins[-1] if rem_pins else None))
    )
    en_pin = next((k for k in rem_pins if k != fb_pin), None)
    fb_net = u_pins[fb_pin] if fb_pin else ""
    en_net = u_pins[en_pin] if en_pin else ""

    in_caps = _between(rows, ("C",), vin_net, gnd)
    out_caps = _between(rows, ("C",), vout_net, gnd)
    r_top = _between(rows, ("R",), vout_net, fb_net) if fb_net else []
    r_bot = _between(rows, ("R",), fb_net, gnd) if fb_net else []
    c_ff = _between(rows, ("C",), vout_net, fb_net) if fb_net else []
    r_en = _between(rows, ("R",), vin_net, en_net) if (en_net and en_net != vin_net) else []
    r_en_rail = vin_net
    if not r_en and en_net and en_net != vin_net:
        # Also allow EN pull-up tied to another valid power rail (e.g., VDD_3V3 self-hold or auxiliary rail)
        for r_cand in rows:
            if not r_cand.startswith("R") or r_cand in {*r_top, *r_bot}:
                continue
            rvals = list(rows[r_cand].values())
            if en_net in rvals:
                other = next((v for v in rvals if v != en_net), "")
                if other and _is_pwr(other):
                    r_en = [r_cand]
                    r_en_rail = other
                    break
    r_en_pd = _between(rows, ("R",), en_net, gnd) if (en_net and en_net != vin_net and not _is_pwr(en_net)) else []
    # Optional power indicator LED (VOUT -> R_led -> mid -> LED -> GND) & output test point (TP across VOUT/GND)
    led_pair: tuple[str, str, str] | None = None
    for lr in rows:
        if lr.startswith(("LED", "D")) and gnd in rows[lr].values():
            mid_n = next((v for v in rows[lr].values() if v != gnd), "")
            if mid_n and mid_n != vout_net:
                r_cands = _between(rows, ("R",), vout_net, mid_n)
                if r_cands and r_cands[0] not in {*r_top, *r_bot, *r_en, *r_en_pd}:
                    led_pair = (r_cands[0], lr, mid_n)
                    break
    tp_out = [r for r in rows if r.startswith("TP") and vout_net in rows[r].values() and gnd in rows[r].values()]
    r_sense = [
        r for r in rows
        if r.startswith("R")
        and r not in {*r_top, *r_bot, *r_en, *r_en_pd, *([led_pair[0]] if led_pair else [])}
        and vout_net in rows[r].values()
        and not any(_is_gnd(v) for v in rows[r].values())
    ]
    covered = {
        u_ref, l_ref, *in_caps, *out_caps, *r_top, *r_bot, *c_ff, *r_en, *r_en_pd, *r_sense, *tp_out,
        *([led_pair[0], led_pair[1]] if led_pair else []),
    }
    if covered != set(parts.keys()):
        return None

    # SOT-23-5 SY8089/TLV62569 SYS_LIB symbols have Pin 4 (IN) on RIGHT and Pin 3 (LX) on LEFT at rot=0 ->
    # rotate 180° so IN faces LEFT (input caps) and LX faces RIGHT (inductor -> output caps & divider)!
    u_rot = 180 if (vin_pin == "4" and sw_pin == "3") else 0
    placed: dict[str, tuple[float, float, int]] = {u_ref: (0.0, 0.0, u_rot)}
    for i, c_ref in enumerate(in_caps):
        _put_2p(placed, rows, c_ref, -90.0 - i * 55.0, -30.0, vin_net)
    if r_en:
        _put_2p(placed, rows, r_en[0], -90.0 - len(in_caps) * 55.0, 25.0, r_en_rail)
    if r_en_pd:
        _put_2p(placed, rows, r_en_pd[0], -90.0 - len(in_caps) * 55.0, -30.0, en_net)

    # Power inductor L immediately RIGHT of LX pin, aligned horizontally with LX (`y = +10` at rot=180)
    l_y = 10.0 if u_rot == 180 else -10.0
    _put_2p(placed, rows, l_ref, 90.0, l_y, sw_net, horizontal=True)

    # Output capacitors vertically in a clean compact comb to the right of L
    for i, c_ref in enumerate(out_caps):
        _put_2p(placed, rows, c_ref, 165.0 + i * 55.0, -30.0, vout_net)

    # Feedback divider column to the right of output capacitors (R_top directly above R_bot!)
    fb_x = 165.0 + max(1, len(out_caps)) * 55.0
    if r_top:
        _put_2p(placed, rows, r_top[0], fb_x, -15.0, vout_net)
    if r_bot:
        _put_2p(placed, rows, r_bot[0], fb_x, -70.0, fb_net)
    right_cursor = fb_x + 55.0
    if c_ff:
        _put_2p(placed, rows, c_ff[0], right_cursor, -15.0, vout_net)
        right_cursor += 55.0
    if led_pair:
        _put_2p(placed, rows, led_pair[0], right_cursor, -15.0, vout_net)
        _put_2p(placed, rows, led_pair[1], right_cursor, -70.0, led_pair[2])
        right_cursor += 55.0
    for tp_ref in tp_out:
        # Place 2-pin TP headers at rot=0 (pins facing LEFT) so wires never pierce TP body!
        placed[tp_ref] = (right_cursor + 25.0, -30.0, 0)
        right_cursor += 70.0
    if r_sense:
        _put_2p(placed, rows, r_sense[0], right_cursor + 15.0, l_y, vout_net, horizontal=True)

    sym_cols: dict[str, dict[str, Any]] = {}
    if u_rot == 180 and len(gnd_pins) == 1 and en_pin and fb_pin:
        # At rot=180, local L rotates to world RIGHT (local bottom->world TOP) and local R to world LEFT:
        # World LEFT (top->bot): VIN, FB; World RIGHT (top->bot): EN, LX/SW (above GND!), GND (straight down)!
        sym_cols[u_ref] = {
            "L": (en_pin, sw_pin, gnd_pins[0]),
            "R": (vin_pin, fb_pin),
            "pitch": 20,
        }

    topo = {
        "kind": "sync_buck",
        "symbol_pin_columns": sym_cols,
        "ref": u_ref,
        "l_ref": l_ref,
        "vin_pin": vin_pin,
        "sw_pin": sw_pin,
        "gnd_pins": gnd_pins,
        "en_pin": en_pin,
        "fb_pin": fb_pin,
        "vin": vin_net,
        "sw": sw_net,
        "vout": vout_net,
        "gnd": gnd,
        "en": en_net,
        "fb": fb_net,
        "in_caps": in_caps,
        "out_caps": out_caps,
        "r_top": r_top,
        "r_bot": r_bot,
        "c_ff": c_ff,
        "r_en": r_en,
        "r_en_rail": r_en_rail,
        "r_en_pd": r_en_pd,
        "r_sense": r_sense,
        "led_pair": led_pair,
        "tp_out": tp_out,
    }
    return placed, topo


def _wire_sync_buck(t: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    wires, flags, ports = [], [], []
    u_ref, l_ref = t["ref"], t["l_ref"]
    vin, sw, vout, gnd = t["vin"], t["sw"], t["vout"], t["gnd"]
    en, fb = t["en"], t["fb"]

    def tip(peer: str, pin: str) -> tuple[float, float]:
        return points[peer][pin]["x"], points[peer][pin]["y"]

    def term(peer: str, net: str) -> tuple[float, float]:
        p = next(k for k, v in points[peer].items() if v["net"].upper() == net.upper())
        return tip(peer, p)

    in_x, in_y = tip(u_ref, t["vin_pin"])
    in_side = 1.0 if in_x >= points[u_ref][t["vin_pin"]]["cx"] else -1.0
    sw_x, sw_y = tip(u_ref, t["sw_pin"])
    sw_side = 1.0 if sw_x >= points[u_ref][t["sw_pin"]]["cx"] else -1.0
    u_all_ys = [v["y"] for v in points[u_ref].values()]
    u_top_y = max(u_all_ys) + 30.0
    l_sw_x, l_sw_y = term(l_ref, sw)
    l_vo_x, l_vo_y = term(l_ref, vout)

    # 1. Left VIN bus tying U.IN + input caps + VIN UP power flag
    vin_y = max(in_y, *(term(c, vin)[1] + 20.0 for c in t["in_caps"])) if t["in_caps"] else in_y
    in_left_x = (min(term(c, vin)[0] for c in t["in_caps"]) - 25.0) if t["in_caps"] else (in_x - 35.0)
    if in_side > 0:
        # Offline synthetic symbol where IN exits on RIGHT: arch cleanly over top of IC to left VIN bus!
        vin_y = max(vin_y, u_top_y + 20.0)
        wires.append((vin, [(in_x, in_y), (in_x + 15.0, in_y), (in_x + 15.0, vin_y), (in_left_x, vin_y)]))
    elif abs(in_y - vin_y) > 0.1:
        wires.append((vin, [(in_x, in_y), (in_x - 15.0, in_y), (in_x - 15.0, vin_y), (in_left_x, vin_y)]))
    else:
        wires.append((vin, [(in_x, in_y), (in_left_x, vin_y)]))
    for c in t["in_caps"]:
        cx, cy = term(c, vin)
        wires.append((vin, [(cx, cy), (cx, vin_y)]))
    wires.append((vin, [(in_left_x, vin_y), (in_left_x, vin_y + 15.0)]))
    flags.append((vin, (in_left_x, vin_y + 15.0), "up"))

    # 2. SW / LX wire from U.LX -> L.SW (steps around IC body cleanly if offline symbol puts LX on LEFT)
    if sw_side < 0:
        sw_under_y = min(u_all_ys) - 20.0
        mx = l_sw_x - 15.0
        wires.append((sw, [(sw_x, sw_y), (sw_x - 15.0, sw_y), (sw_x - 15.0, sw_under_y), (mx, sw_under_y), (mx, l_sw_y), (l_sw_x, l_sw_y)]))
    elif abs(sw_y - l_sw_y) > 0.1:
        mx = round((sw_x + l_sw_x) / 20.0) * 10.0
        wires.append((sw, [(sw_x, sw_y), (mx, sw_y), (mx, l_sw_y), (l_sw_x, l_sw_y)]))
    else:
        wires.append((sw, [(sw_x, sw_y), (l_sw_x, l_sw_y)]))

    # 3. Right VOUT horizontal bus tying L.VOUT -> output caps -> R_top -> VOUT UP power flag
    vout_y = l_vo_y
    right_xs = [l_vo_x + 30.0]
    for c in t["out_caps"]:
        cx, cy = term(c, vout)
        wires.append((vout, [(cx, cy), (cx, vout_y)]))
        right_xs.append(cx)
    if t["r_top"]:
        rtx, rty = term(t["r_top"][0], vout)
        wires.append((vout, [(rtx, rty), (rtx, vout_y)]))
        right_xs.append(rtx)
    if t["c_ff"]:
        cfx, cfy = term(t["c_ff"][0], vout)
        wires.append((vout, [(cfx, cfy), (cfx, vout_y)]))
        right_xs.append(cfx)
    if t.get("led_pair"):
        r_led, led_ref, led_mid = t["led_pair"]
        rlx, rly = term(r_led, vout)
        wires.append((vout, [(rlx, rly), (rlx, vout_y)]))
        right_xs.append(rlx)
        rmx, rmy = term(r_led, led_mid)
        lmx, lmy = term(led_ref, led_mid)
        wires.append((led_mid, [(rmx, rmy), (lmx, lmy)]))
    for tp_ref in (t.get("tp_out") or []):
        tpx, tpy = term(tp_ref, vout)
        tgx, tgy = term(tp_ref, gnd)
        if abs(tpx - tgx) < 1.0:
            tx = tpx - 15.0
            wires.append((vout, [(tpx, tpy), (tx, tpy), (tx, vout_y)]))
            right_xs.append(tx)
        else:
            wires.append((vout, [(tpx, tpy), (tpx, vout_y)]))
            right_xs.append(tpx)
    vout_end_x = max(right_xs) + 25.0
    wires.append((vout, [(l_vo_x, vout_y), (vout_end_x, vout_y)]))
    wires.append((vout, [(vout_end_x, vout_y), (vout_end_x, vout_y + 15.0)]))
    flags.append((vout, (vout_end_x, vout_y + 15.0), "up"))

    # 4. Shared bottom GND bus tying U.GND + all input/output caps + R_bot + optional LED & TP
    gnd_pts = [term(c, gnd) for c in [*t["in_caps"], *t["out_caps"]]]
    if t.get("r_bot"):
        gnd_pts.append(term(t["r_bot"][0], gnd))
    if t.get("r_en_pd"):
        gnd_pts.append(term(t["r_en_pd"][0], gnd))
    if t.get("led_pair"):
        gnd_pts.append(term(t["led_pair"][1], gnd))
    tp_gnds: list[tuple[float, float, bool]] = []
    for tp_ref in (t.get("tp_out") or []):
        tpx, _ = term(tp_ref, vout)
        tgx, tgy = term(tp_ref, gnd)
        tp_gnds.append((tgx, tgy, abs(tpx - tgx) < 1.0))
    all_ys = [y for _, y in gnd_pts] + [y for _, y, _ in tp_gnds]
    en_below_gnd_right = False
    if t["en_pin"] and _is_conn(en):
        _ex, _ey = tip(u_ref, t["en_pin"])
        _eside = 1.0 if _ex >= points[u_ref][t["en_pin"]]["cx"] else -1.0
        _min_gp_y = min((tip(u_ref, gp)[1] for gp in t["gnd_pins"]), default=_ey)
        en_below_gnd_right = (_eside > 0) and (_ey < _min_gp_y - 0.5)
    gnd_bus_y = min(all_ys) - (35.0 if en_below_gnd_right else 20.0)
    if en_below_gnd_right and (t.get("r_en") or t.get("r_en_pd")):
        # Push the GND bus strictly below the IC's 45-unit pin zone (incl. bottom body/attr bbox)
        # so the EN return crossing sits cleanly outside G_SCH10_PIN_ZONE_WIRE_CROSSING bounds.
        gnd_bus_y = min(gnd_bus_y, min(u_all_ys) - 95.0)
    min_gx = min([x for x, _ in gnd_pts] + [x - (20.0 if s else 0.0) for x, _, s in tp_gnds])
    max_gx = max([x for x, _ in gnd_pts] + [x - (20.0 if s else 0.0) for x, _, s in tp_gnds])
    for gx, gy in gnd_pts:
        wires.append((gnd, [(gx, gy), (gx, gnd_bus_y)]))
    for gx, gy, same_side in tp_gnds:
        if same_side:
            tx = gx - 20.0
            wires.append((gnd, [(gx, gy), (tx, gy), (tx, gnd_bus_y)]))
        else:
            wires.append((gnd, [(gx, gy), (gx, gnd_bus_y)]))
    for gp in t["gnd_pins"]:
        px, py = tip(u_ref, gp)
        side = 1.0 if px >= points[u_ref][gp]["cx"] else -1.0
        drop_x = px + side * 20.0
        wires.append((gnd, [(px, py), (drop_x, py), (drop_x, gnd_bus_y)]))
        min_gx = min(min_gx, drop_x)
        max_gx = max(max_gx, drop_x)
    wires.append((gnd, [(min_gx, gnd_bus_y), (max_gx, gnd_bus_y)]))
    if en_below_gnd_right and (t.get("r_en") or t.get("r_en_pd")) and t["out_caps"]:
        gnd_flag_x = term(t["out_caps"][0], gnd)[0]
    elif en_below_gnd_right and (t.get("r_en") or t.get("r_en_pd")):
        gnd_flag_x = max_gx
    else:
        gnd_flag_x = min_gx
    wires.append((gnd, [(gnd_flag_x, gnd_bus_y), (gnd_flag_x, gnd_bus_y - 15.0)]))
    flags.append((gnd, (gnd_flag_x, gnd_bus_y - 15.0), "down"))

    # 5. EN pin (tied cleanly to VIN, pull-up via r_en, OR Off-Page-Connector-In)
    en_routed_below = False
    if t["en_pin"] and _is_conn(en):
        ex, ey = tip(u_ref, t["en_pin"])
        e_side = 1.0 if ex >= points[u_ref][t["en_pin"]]["cx"] else -1.0
        # When rising vertically past right-side GND/LX pins, clear the 45-unit pin zone first —
        # only when another right-side pin of U actually sits above ey and the horizontal exit
        # does not slice across inductor L (which frequently shares y == ey to the right of U).
        u_max_x = max(v["x"] for v in points[u_ref].values())
        has_right_pin_above_en = any(
            (v["x"] >= v["cx"]) and (v["y"] > ey + 0.5)
            for v in points[u_ref].values()
        )
        en_hits_inductor = (l_sw_x > ex - 5.0) and (
            min(l_sw_y, l_vo_y) - 15.0 <= ey <= max(l_sw_y, l_vo_y) + 15.0
        )
        if has_right_pin_above_en and not en_hits_inductor:
            en_right_clear_x = max(ex + 60.0, u_max_x + 60.0)
        else:
            en_right_clear_x = ex + 10.0
        if en == vin:
            if e_side < 0:
                wires.append((vin, [(ex, ey), (ex - 15.0, ey), (ex - 15.0, vin_y)]))
            elif en_below_gnd_right:
                # SY8089AAAC rot=180 puts EN below GND/LX on right: route strictly inside GND's +20 drop, below body!
                en_y = ey - 45.0
                wires.append((vin, [(ex, ey), (ex + 10.0, ey), (ex + 10.0, en_y), (ex - 35.0, en_y), (ex - 35.0, en_y + 5.0)]))
                flags.append((vin, (ex - 35.0, en_y + 5.0), "up"))
            else:
                over_y = max(in_y, sw_y, vin_y) + 35.0
                wires.append((vin, [(ex, ey), (en_right_clear_x, ey), (en_right_clear_x, over_y), (in_x - 15.0, over_y), (in_x - 15.0, vin_y)]))
        elif t.get("r_en"):
            ren_ref = t["r_en"][0]
            en_rail = t.get("r_en_rail") or vin
            ren_vx, ren_vy = term(ren_ref, en_rail)
            ren_ex, ren_ey = term(ren_ref, en)
            wires.append((en_rail, [(ren_vx, ren_vy), (ren_vx, ren_vy + 15.0)]))
            flags.append((en_rail, (ren_vx, ren_vy + 15.0), "up"))
            if e_side < 0:
                wires.append((en, [(ex, ey), (ren_ex, ey), (ren_ex, ren_ey)]))
                if t.get("r_en_pd"):
                    rtx, rty = term(t["r_en_pd"][0], en)
                    wires.append((en, [(rtx, rty), (rtx, ey)]))
            elif en_below_gnd_right:
                # Route EN down below GND bus (never climbing across GND/LX inside U's 45-unit pin zone!)
                # and strictly left of in_caps / r_en_pd / GND bus to reach r_en without crossing GND.
                en_routed_below = True
                en_lane_y = gnd_bus_y - 25.0
                en_drop_x = ex + 10.0
                en_turn_x = min(ren_ex, min_gx) - 25.0
                wires.append((en, [(ex, ey), (en_drop_x, ey), (en_drop_x, en_lane_y), (en_turn_x, en_lane_y), (en_turn_x, ren_ey), (ren_ex, ren_ey)]))
                if t.get("r_en_pd"):
                    rtx, rty = term(t["r_en_pd"][0], en)
                    if abs(rtx - ren_ex) > 0.1:
                        wires.append((en, [(rtx, rty), (rtx, ren_ey), (ren_ex, ren_ey)]))
                    else:
                        wires.append((en, [(rtx, rty), (ren_ex, ren_ey)]))
            else:
                over_y = max(in_y, sw_y, vin_y, ren_vy + 30.0) + 15.0
                en_drop_x = min(ren_ex, in_left_x) - 25.0
                wires.append((en, [(ex, ey), (en_right_clear_x, ey), (en_right_clear_x, over_y), (en_drop_x, over_y), (en_drop_x, ren_ey), (ren_ex, ren_ey)]))
                if t.get("r_en_pd"):
                    rtx, rty = term(t["r_en_pd"][0], en)
                    wires.append((en, [(rtx, rty), (rtx, ren_ey)]))
        else:
            # External control net (e.g. EN_DCDC from ESP32-P4): keep clear of LX/VOUT!
            if e_side < 0:
                px_port = in_left_x - (55.0 if t.get("r_en_pd") else 10.0)
                wires.append((en, [(ex, ey), (px_port, ey)]))
                if t.get("r_en_pd"):
                    rtx, rty = term(t["r_en_pd"][0], en)
                    wires.append((en, [(rtx, rty), (rtx, ey)]))
                ports.append((en, (px_port, ey), "IN", -1))
            elif en_below_gnd_right:
                if not t.get("r_en_pd"):
                    en_y = ey - 45.0
                    wires.append((en, [(ex, ey), (ex + 10.0, ey), (ex + 10.0, en_y), (ex - 15.0, en_y)]))
                    ports.append((en, (ex - 15.0, en_y), "IN", -1))
                else:
                    en_routed_below = True
                    rtx, rty = term(t["r_en_pd"][0], en)
                    en_lane_y = gnd_bus_y - 25.0
                    en_drop_x = ex + 10.0
                    en_turn_x = min(rtx, min_gx) - 25.0
                    px_port = en_turn_x - 20.0
                    wires.append((en, [(ex, ey), (en_drop_x, ey), (en_drop_x, en_lane_y), (en_turn_x, en_lane_y), (en_turn_x, rty), (rtx, rty)]))
                    wires.append((en, [(en_turn_x, rty), (px_port, rty)]))
                    ports.append((en, (px_port, rty), "IN", -1))
            else:
                over_y = max(in_y, sw_y, vin_y) + 50.0
                px_port = in_left_x - (55.0 if t.get("r_en_pd") else 0.0)
                wires.append((en, [(ex, ey), (en_right_clear_x, ey), (en_right_clear_x, over_y), (px_port, over_y)]))
                if t.get("r_en_pd"):
                    rtx, rty = term(t["r_en_pd"][0], en)
                    wires.append((en, [(rtx, rty), (rtx, over_y)]))
                ports.append((en, (px_port, over_y), "IN", -1))

    # 5b. Optional 0Ω VOUT sense tap (e.g. VDD_HP -> R8 -> VDD_HP_SENSE / FB_DCDC)
    if t.get("r_sense"):
        rs = t["r_sense"][0]
        rs_lx, rs_ly = term(rs, vout)
        sense_net = next(v["net"] for v in points[rs].values() if v["net"].upper() != vout.upper())
        rs_rx, rs_ry = term(rs, sense_net)
        wires.append((vout, [(vout_end_x, vout_y), (rs_lx, rs_ly)]))
        wires.append((sense_net, [(rs_rx, rs_ry), (rs_rx + 25.0, rs_ry)]))
        if _is_pwr(sense_net):
            wires.append((sense_net, [(rs_rx + 25.0, rs_ry), (rs_rx + 25.0, rs_ry + 15.0)]))
            flags.append((sense_net, (rs_rx + 25.0, rs_ry + 15.0), "up"))
        else:
            ports.append((sense_net, (rs_rx + 25.0, rs_ry), "OUT", 1))

    # 6. FB divider tap & feedback trace routed cleanly below GND bus to U.FB (plus OPC if cross-sheet like FB_DCDC!)
    if t["fb_pin"] and _is_conn(fb):
        fbx, fby = tip(u_ref, t["fb_pin"])
        fb_side = 1.0 if fbx >= points[u_ref][t["fb_pin"]]["cx"] else -1.0
        if t["r_top"] and t["r_bot"]:
            rt_fx, rt_fy = term(t["r_top"][0], fb)
            rb_fx, rb_fy = term(t["r_bot"][0], fb)
            wires.append((fb, [(rt_fx, rt_fy), (rb_fx, rb_fy)]))
            tap_y = round((rt_fy + rb_fy) / 20.0) * 10.0
            if t["c_ff"]:
                cf_fx, cf_fy = term(t["c_ff"][0], fb)
                wires.append((fb, [(cf_fx, cf_fy), (cf_fx, tap_y), (rt_fx, tap_y)]))
            fb_lane_y = gnd_bus_y - (50.0 if en_routed_below else 45.0)
            fb_drop_x = rt_fx + 20.0
            fb_turn_x = fbx + fb_side * 30.0
            wires.append((fb, [(rt_fx, tap_y), (fb_drop_x, tap_y), (fb_drop_x, fb_lane_y), (fb_turn_x, fb_lane_y), (fb_turn_x, fby), (fbx, fby)]))
            if "DCDC" in fb or "EXT" in fb or "MCU" in fb:
                opc_x = (max(rt_fx, term(t["c_ff"][0], fb)[0]) if t["c_ff"] else rt_fx) + 35.0
                wires.append((fb, [(fb_drop_x, tap_y), (opc_x, tap_y)]))
                ports.append((fb, (opc_x, tap_y), "BI", 1))
        else:
            tx = fbx + fb_side * 25.0
            wires.append((fb, [(fbx, fby), (tx, fby)]))
            ports.append((fb, (tx, fby), "BI", int(fb_side)))

    return wires, flags, ports


# ---------------------------------------------------------------------------
# 10. Carbon 2.4GHz / Sub-GHz RF CLC Pi-Matching + U.FL/SMA Renderer
# ---------------------------------------------------------------------------
def _detect_rf_pi_match(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    if len(parts) < 3 or len(parts) > 6:
        return None
    conns = [
        ref for ref, p in parts.items()
        if RF_CONN_MPN_RE.search(f"{p.get('mpn') or ''} {p.get('value') or ''}")
        and 2 <= len(p.get("pins") or {}) <= 5
    ]
    if len(conns) != 1:
        return None
    conn_ref = conns[0]
    cpins = {str(k): str(v).strip().upper() for k, v in (parts[conn_ref]["pins"] or {}).items()}
    sig_pins = [k for k, v in cpins.items() if _is_conn(v) and not _is_gnd(v)]
    gnd_pins = [k for k, v in cpins.items() if _is_gnd(v)]
    if len(sig_pins) != 1 or not gnd_pins:
        return None
    rf_pin = sig_pins[0]
    ant_net = cpins[rf_pin]
    gnd = cpins[gnd_pins[0]]
    rows = _two_pin_rows(parts)
    # Find series element (L/C/R) connecting RF_IN -> ant_net
    series = [
        r for r in rows
        if r != conn_ref and ant_net in rows[r].values() and not any(_is_gnd(v) for v in rows[r].values())
    ]
    if len(series) != 1:
        return None
    s_ref = series[0]
    rf_in = next(v for v in rows[s_ref].values() if v != ant_net)
    shunt_in = _between(rows, ("C", "L"), rf_in, gnd)
    shunt_out = _between(rows, ("C", "L"), ant_net, gnd)
    covered = {conn_ref, s_ref, *shunt_in, *shunt_out}
    if covered != set(parts.keys()):
        return None

    # Clean textbook horizontal RF spine: RF_IN >>- -> shunt_in(vert) -> series(horiz) -> shunt_out(vert) -> U.FL/SMA!
    placed: dict[str, tuple[float, float, int]] = {}
    _put_2p(placed, rows, s_ref, 0.0, 20.0, rf_in, horizontal=True)
    for i, c1 in enumerate(shunt_in):
        _put_2p(placed, rows, c1, -60.0 - i * 60.0, -35.0, rf_in)
    for i, c2 in enumerate(shunt_out):
        _put_2p(placed, rows, c2, 60.0 + i * 60.0, -35.0, ant_net)
    conn_x = 140.0 + max(0, len(shunt_out) - 1) * 60.0
    # Rotate U.FL 270° if Pin 1 is bottom-exiting (`U.FL-R-SMT-1`) so RF pin faces straight LEFT!
    mpn_u = f"{parts[conn_ref].get('mpn') or ''} {parts[conn_ref].get('value') or ''}".upper()
    conn_rot = 270 if ("U.FL" in mpn_u or "IPEX" in mpn_u) else 0
    placed[conn_ref] = (conn_x, 20.0, conn_rot)

    topo = {
        "kind": "rf_pi_match",
        "conn": conn_ref,
        "rf_pin": rf_pin,
        "gnd_pins": gnd_pins,
        "series": s_ref,
        "shunt_in": shunt_in,
        "shunt_out": shunt_out,
        "rf_in": rf_in,
        "ant_net": ant_net,
        "gnd": gnd,
    }
    return placed, topo


def _wire_rf_pi_match(t: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    wires, flags, ports = [], [], []
    conn, s_ref = t["conn"], t["series"]
    rf_in, ant_net, gnd = t["rf_in"], t["ant_net"], t["gnd"]

    def tip(peer: str, pin: str) -> tuple[float, float]:
        return points[peer][pin]["x"], points[peer][pin]["y"]

    def term(peer: str, net: str) -> tuple[float, float]:
        p = next(k for k, v in points[peer].items() if v["net"].upper() == net.upper())
        return tip(peer, p)

    s_lx, s_ly = term(s_ref, rf_in)
    s_rx, s_ry = term(s_ref, ant_net)
    rf_x, rf_y = tip(conn, t["rf_pin"])
    spine_y = s_ly

    # Left RF_IN spine + shunt_in caps + Off-Page-Connector-In
    in_x = min([s_lx - 30.0, *(term(c, rf_in)[0] - 25.0 for c in t["shunt_in"])])
    wires.append((rf_in, [(in_x, spine_y), (s_lx, spine_y)]))
    for c in t["shunt_in"]:
        cx, cy = term(c, rf_in)
        wires.append((rf_in, [(cx, cy), (cx, spine_y)]))
    ports.append((rf_in, (in_x, spine_y), "IN", -1))

    # Right ANT_NET spine + shunt_out caps -> RF connector signal pin
    if abs(rf_y - spine_y) > 0.1:
        mx = rf_x - 15.0
        wires.append((ant_net, [(s_rx, spine_y), (mx, spine_y), (mx, rf_y), (rf_x, rf_y)]))
    else:
        wires.append((ant_net, [(s_rx, spine_y), (rf_x, rf_y)]))
    for c in t["shunt_out"]:
        cx, cy = term(c, ant_net)
        wires.append((ant_net, [(cx, cy), (cx, spine_y)]))

    # Shared bottom GND bus tying all shunt caps + RF connector shield pins
    gnd_pts = [term(c, gnd) for c in [*t["shunt_in"], *t["shunt_out"]]]
    conn_gnds = [tip(conn, gp) for gp in t["gnd_pins"]]
    gnd_bus_y = min([y for _, y in gnd_pts] + [y for _, y in conn_gnds]) - 20.0
    all_gx = [x for x, _ in gnd_pts]
    for gx, gy in gnd_pts:
        wires.append((gnd, [(gx, gy), (gx, gnd_bus_y)]))
    for idx_g, (gx, gy) in enumerate(conn_gnds):
        if gy > spine_y:
            # Top shield pin (on rot=270 U.FL): step cleanly RIGHT around connector body down to GND bus!
            drop_x = max(x for x, _ in conn_gnds) + 25.0 + idx_g * 10.0
            wires.append((gnd, [(gx, gy), (drop_x, gy), (drop_x, gnd_bus_y)]))
            all_gx.append(drop_x)
        else:
            wires.append((gnd, [(gx, gy), (gx, gnd_bus_y)]))
            all_gx.append(gx)
    min_gx, max_gx = min(all_gx), max(all_gx)
    wires.append((gnd, [(min_gx, gnd_bus_y), (max_gx, gnd_bus_y)]))
    mid_gx = round((min_gx + max_gx) / 20.0) * 10.0
    wires.append((gnd, [(mid_gx, gnd_bus_y), (mid_gx, gnd_bus_y - 15.0)]))
    flags.append((gnd, (mid_gx, gnd_bus_y - 15.0), "down"))
    return wires, flags, ports


# ---------------------------------------------------------------------------
# 11. Carbon USB Type-C Entry + Dual 5.1kΩ CC + PTC + Schottky + USBLC6 ESD
# ---------------------------------------------------------------------------
def _detect_usbc_entry(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    cns = [
        ref for ref, p in parts.items()
        if p["ref_prefix"] in {"CN", "J", "USB"}
        and USBC_MPN_RE.search(f"{p.get('mpn') or ''} {p.get('value') or ''}")
        and len(p.get("pins") or {}) >= 12
    ]
    if len(cns) != 1 or len(parts) < 3 or len(parts) > 16:
        return None
    cn_ref = cns[0]
    cpins = {str(k): str(v).strip().upper() for k, v in (parts[cn_ref]["pins"] or {}).items()}
    gnd_pins = [k for k, v in cpins.items() if _is_gnd(v)]
    if not gnd_pins:
        return None
    gnd = cpins[gnd_pins[0]]
    cc1_pin = next((k for k in cpins if k.upper() == "A5"), None)
    cc2_pin = next((k for k in cpins if k.upper() == "B5"), None)
    vbus_pins = [k for k in cpins if k.upper() in {"A4B9", "B4A9", "A4", "B4", "A9", "B9"}]
    dp_pins = [k for k in cpins if k.upper() in {"A6", "B6"}]
    dm_pins = [k for k in cpins if k.upper() in {"A7", "B7"}]
    if not cc1_pin or not cc2_pin or not vbus_pins:
        return None
    cc1_net, cc2_net = cpins[cc1_pin], cpins[cc2_pin]
    vbus_raw = cpins[vbus_pins[0]]
    dp_raw = cpins[dp_pins[0]] if dp_pins else ""
    dm_raw = cpins[dm_pins[0]] if dm_pins else ""
    rows = _two_pin_rows(parts)

    r_cc1 = _between(rows, ("R",), cc1_net, gnd)
    r_cc2 = _between(rows, ("R",), cc2_net, gnd)
    if len(r_cc1) != 1 or len(r_cc2) != 1:
        return None

    # Optional power chain: vbus_raw -> [F] -> [D] -> vbus_out (+ caps)
    cur_vbus = vbus_raw
    f_ref = next(
        (r for r in rows if r.startswith("F") and cur_vbus in rows[r].values() and not any(_is_gnd(v) for v in rows[r].values())),
        None,
    )
    if f_ref:
        cur_vbus = next(v for v in rows[f_ref].values() if v != cur_vbus)
    d_ref = next(
        (r for r in rows if r.startswith("D") and cur_vbus in rows[r].values() and not any(_is_gnd(v) for v in rows[r].values())),
        None,
    )
    if d_ref:
        cur_vbus = next(v for v in rows[d_ref].values() if v != cur_vbus)
    vbus_out = cur_vbus
    caps_raw = _between(rows, ("C",), vbus_raw, gnd)
    caps_out = _between(rows, ("C",), vbus_out, gnd) if vbus_out != vbus_raw else []
    tvs_out = _between(rows, ("D", "TVS"), vbus_out, gnd) if vbus_out != vbus_raw else []
    # Optional VBUS sense divider (vbus_out -> vbus_sense_net -> gnd)
    vs_div: tuple[str, str, str] | None = None
    for r_top_c in rows:
        if r_top_c.startswith("R") and r_top_c not in {*r_cc1, *r_cc2} and vbus_out in rows[r_top_c].values():
            mid_n = next((v for v in rows[r_top_c].values() if v != vbus_out), "")
            if mid_n and not _is_gnd(mid_n):
                r_bots = [rb for rb in _between(rows, ("R",), mid_n, gnd) if rb not in {*r_cc1, *r_cc2}]
                if r_bots:
                    vs_div = (r_top_c, r_bots[0], mid_n)
                    break
    esd_ics = [
        ref for ref, p in parts.items()
        if p["ref_prefix"] in {"U", "D"} and "USBLC6" in f"{p.get('mpn') or ''} {p.get('value') or ''}".upper()
    ]
    esd_ref: str | None = None
    esd_cc: str | None = None
    for er in esd_ics:
        enets = {str(v).strip().upper() for v in (parts[er]["pins"] or {}).values()}
        if dp_raw and dp_raw in enets:
            esd_ref = er
        elif cc1_net in enets or cc2_net in enets:
            esd_cc = er
        elif esd_ref is None:
            esd_ref = er

    covered = {
        cn_ref, r_cc1[0], r_cc2[0], *caps_raw, *caps_out, *tvs_out,
        *([f_ref] if f_ref else []), *([d_ref] if d_ref else []),
        *([esd_ref] if esd_ref else []), *([esd_cc] if esd_cc else []),
        *([vs_div[0], vs_div[1]] if vs_div else []),
    }
    if covered != set(parts.keys()):
        return None

    # Rotate TYPE-C-31-M-12 by 180° so all 12 signal/power pins face RIGHT directly toward F/D/USBLC6/CC!
    placed: dict[str, tuple[float, float, int]] = {cn_ref: (-150.0, 0.0, 180)}
    # Raise top power corridor cleanly above middle ESD corridor when both live in the same block!
    top_rail_y = 125.0 if esd_ref else 75.0
    top_shunt_y = top_rail_y - 35.0
    # Strictly monotonic left-to-right power chain: CN1 -> caps_raw (vbus_raw) -> [F1] -> [D1] -> tvs_out/caps_out (vbus_out).
    # Placing caps_raw BEFORE F1/D1 ensures vbus_raw never slices across D1 when f_ref is None (no fuse, diode-only)!
    if caps_raw:
        raw_start_x = -40.0
        for i, c_r in enumerate(caps_raw):
            _put_2p(placed, rows, c_r, raw_start_x + i * 55.0, top_shunt_y, vbus_raw)
        px_top = raw_start_x + len(caps_raw) * 55.0 + 30.0
    else:
        px_top = -30.0
    if f_ref:
        _put_2p(placed, rows, f_ref, px_top, top_rail_y, vbus_raw, horizontal=True)
        px_top += 80.0
    if d_ref:
        vbus_mid = next(v for v in rows[d_ref].values() if v != vbus_out)
        _put_2p(placed, rows, d_ref, px_top, top_rail_y, vbus_mid, horizontal=True)
        px_top += 80.0
    shunt_x = px_top + 10.0
    for tvs in tvs_out:
        _put_2p(placed, rows, tvs, shunt_x, top_shunt_y, vbus_out)
        shunt_x += 60.0
    for c_o in caps_out:
        _put_2p(placed, rows, c_o, shunt_x, top_shunt_y, vbus_out)
        shunt_x += 60.0
    if vs_div:
        _put_2p(placed, rows, vs_div[0], shunt_x + 5.0, top_shunt_y + 5.0, vbus_out)
        _put_2p(placed, rows, vs_div[1], shunt_x + 5.0, top_shunt_y - 55.0, vs_div[2])

    # Middle corridor (y = -25): USBLC6-2SC6 flow-through ESD (clear below C_out GND by >40 mil!)
    if esd_ref:
        placed[esd_ref] = (95.0, -25.0, 0)

    # Bottom corridor (y = -115 decoupled, -145 with ESD): Dual 5.1kΩ CC1/CC2 pull-downs (+ optional CC ESD)
    cc_y = -145.0 if (esd_ref or esd_cc) else -115.0
    _put_2p(placed, rows, r_cc1[0], -20.0, cc_y, cc1_net)
    _put_2p(placed, rows, r_cc2[0], 50.0, cc_y, cc2_net)
    if esd_cc:
        placed[esd_cc] = (200.0, cc_y, 0)

    topo = {
        "kind": "usbc_entry",
        "cn": cn_ref,
        "gnd_pins": gnd_pins,
        "vbus_pins": vbus_pins,
        "cc1_pin": cc1_pin,
        "cc2_pin": cc2_pin,
        "dp_pins": dp_pins,
        "dm_pins": dm_pins,
        "r_cc1": r_cc1[0],
        "r_cc2": r_cc2[0],
        "f_ref": f_ref,
        "d_ref": d_ref,
        "esd_ref": esd_ref,
        "esd_cc": esd_cc,
        "tvs_out": tvs_out,
        "vs_div": vs_div,
        "caps_raw": caps_raw,
        "caps_out": caps_out,
        "vbus_raw": vbus_raw,
        "vbus_out": vbus_out,
        "cc1_net": cc1_net,
        "cc2_net": cc2_net,
        "dp_raw": dp_raw,
        "dm_raw": dm_raw,
        "gnd": gnd,
    }
    return placed, topo


def _wire_usbc_entry(t: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    wires, flags, ports = [], [], []
    cn, gnd = t["cn"], t["gnd"]
    vbus_raw, vbus_out = t["vbus_raw"], t["vbus_out"]

    def tip(peer: str, pin: str) -> tuple[float, float]:
        return points[peer][pin]["x"], points[peer][pin]["y"]

    def term(peer: str, net: str) -> tuple[float, float]:
        p = next(k for k, v in points[peer].items() if v["net"].upper() == net.upper())
        return tip(peer, p)

    cn_cx = points[cn][t["vbus_pins"][0]]["cx"]
    # 1. CN GND & Shield pins: split LEFT vs RIGHT sides into crisp vertical GND rails!
    left_gnds = sorted([tip(cn, p) for p in t["gnd_pins"] if tip(cn, p)[0] < cn_cx], key=lambda q: q[1])
    right_gnds = sorted([tip(cn, p) for p in t["gnd_pins"] if tip(cn, p)[0] >= cn_cx], key=lambda q: q[1])
    if left_gnds:
        gx_l = left_gnds[0][0] - 15.0
        for px, py in left_gnds:
            wires.append((gnd, [(px, py), (gx_l, py)]))
        if len(left_gnds) > 1:
            wires.append((gnd, [(gx_l, left_gnds[0][1]), (gx_l, left_gnds[-1][1])]))
        fy_l = left_gnds[0][1] - 15.0
        wires.append((gnd, [(gx_l, left_gnds[0][1]), (gx_l, fy_l)]))
        flags.append((gnd, (gx_l, fy_l), "down"))
    if right_gnds:
        gx_r = right_gnds[0][0] + 15.0
        if len(right_gnds) > 1 and (right_gnds[-1][1] - right_gnds[0][1]) > 35.0:
            # Split top/bottom GND pins separated by intervening signal pins (avoid vertical trunk crossing CC1/CC2/DP/DM!)
            top_rg = [q for q in right_gnds if q[1] >= right_gnds[-1][1] - 35.0]
            bot_rg = [q for q in right_gnds if q[1] < right_gnds[-1][1] - 35.0]
            if bot_rg:
                for px, py in bot_rg:
                    wires.append((gnd, [(px, py), (gx_r, py)]))
                bot_min_y = min(y for _, y in bot_rg)
                non_gnd_below = any(
                    _is_conn(v["net"]) and not _is_gnd(v["net"]) and v["x"] >= cn_cx and v["y"] < bot_min_y - 0.5
                    for v in points[cn].values()
                )
                if non_gnd_below:
                    # Offline TYPE-C-31-M-12 places B1A12 above B4A9/CC2: tuck flag cleanly LEFT-free or above nearest NC gap
                    fy_mid = bot_min_y + 10.0
                    if len(bot_rg) > 1:
                        wires.append((gnd, [(gx_r, bot_rg[0][1]), (gx_r, bot_rg[-1][1])]))
                    wires.append((gnd, [(gx_r, bot_min_y), (gx_r, fy_mid), (gx_r + 10.0, fy_mid), (gx_r + 10.0, fy_mid - 10.0)]))
                    flags.append((gnd, (gx_r + 10.0, fy_mid - 10.0), "down"))
                else:
                    bot_gy = bot_min_y - 35.0
                    if len(bot_rg) > 1:
                        wires.append((gnd, [(gx_r, bot_rg[0][1]), (gx_r, bot_rg[-1][1])]))
                    wires.append((gnd, [(gx_r, bot_rg[0][1]), (gx_r, bot_gy)]))
                    flags.append((gnd, (gx_r, bot_gy), "down"))
            if top_rg:
                for px, py in top_rg:
                    wires.append((gnd, [(px, py), (gx_r, py)]))
                top_gy = max(y for _, y in top_rg) + 45.0
                if len(top_rg) > 1:
                    wires.append((gnd, [(gx_r, top_rg[0][1]), (gx_r, top_rg[-1][1])]))
                # Step cleanly to gx_r-10 well above B1A12 so GND triangle & text never touch B1A12 or VBUS!
                wires.append((gnd, [(gx_r, top_rg[-1][1]), (gx_r, top_gy), (gx_r - 10.0, top_gy), (gx_r - 10.0, top_gy - 10.0)]))
                flags.append((gnd, (gx_r - 10.0, top_gy - 10.0), "down"))
        else:
            for px, py in right_gnds:
                wires.append((gnd, [(px, py), (gx_r, py)]))
            bot_gy = min(y for _, y in right_gnds) - 20.0
            if len(right_gnds) > 1:
                wires.append((gnd, [(gx_r, right_gnds[0][1]), (gx_r, right_gnds[-1][1])]))
            wires.append((gnd, [(gx_r, right_gnds[0][1]), (gx_r, bot_gy)]))
            flags.append((gnd, (gx_r, bot_gy), "down"))

    # 2. Top Corridor: VBUS_RAW (contiguous pins only — split if >35 mil across signal pins!) -> F -> D -> C_out -> VBUS_5V UP
    vbus_pts = sorted([tip(cn, p) for p in t["vbus_pins"]], key=lambda q: q[1])
    vbus_lane_x = vbus_pts[0][0] + 25.0
    caps_raw_top_y = [term(c_r, vbus_raw)[1] for c_r in t["caps_raw"]]
    if len(vbus_pts) > 1 and (vbus_pts[-1][1] - vbus_pts[0][1]) > 35.0:
        top_vp = [q for q in vbus_pts if q[1] >= vbus_pts[-1][1] - 35.0]
        bot_vp = [q for q in vbus_pts if q[1] < vbus_pts[-1][1] - 35.0]
        top_y = (
            term(t["f_ref"], vbus_raw)[1] if t["f_ref"]
            else (term(t["d_ref"], vbus_raw)[1] if t["d_ref"] else max([top_vp[-1][1] + 25.0, *caps_raw_top_y]))
        )
        for px, py in top_vp:
            wires.append((vbus_raw, [(px, py), (vbus_lane_x, py)]))
        wires.append((vbus_raw, [(vbus_lane_x, top_vp[0][1]), (vbus_lane_x, top_y)]))
        if bot_vp:
            bot_vx = bot_vp[0][0] + 25.0
            bot_vy = min(q[1] for q in bot_vp) - 25.0
            for px, py in bot_vp:
                wires.append((vbus_raw, [(px, py), (bot_vx, py)]))
            # Step +10 right (clear of both bot_vx vertical drop and CC1 at x+45!)
            wires.append((vbus_raw, [(bot_vx, bot_vp[-1][1]), (bot_vx, bot_vy), (bot_vx + 10.0, bot_vy), (bot_vx + 10.0, bot_vy + 5.0)]))
            flags.append((vbus_raw, (bot_vx + 10.0, bot_vy + 5.0), "up"))
    else:
        for px, py in vbus_pts:
            wires.append((vbus_raw, [(px, py), (vbus_lane_x, py)]))
        top_y = (
            term(t["f_ref"], vbus_raw)[1] if t["f_ref"]
            else (term(t["d_ref"], vbus_raw)[1] if t["d_ref"] else vbus_pts[-1][1] + 25.0)
        )
        wires.append((vbus_raw, [(vbus_lane_x, vbus_pts[0][1]), (vbus_lane_x, top_y)]))
    cur_x, cur_y = vbus_lane_x, top_y
    for c_r in t["caps_raw"]:
        cx, cy = term(c_r, vbus_raw)
        if cx > cur_x:
            wires.append((vbus_raw, [(cur_x, top_y), (cx, top_y)]))
            cur_x = cx
        wires.append((vbus_raw, [(cx, cy), (cx, top_y)]))
        gx, gy = term(c_r, gnd)
        wires.append((gnd, [(gx, gy), (gx, gy - 15.0)]))
        flags.append((gnd, (gx, gy - 15.0), "down"))
    if t["f_ref"]:
        flx, fly = term(t["f_ref"], vbus_raw)
        wires.append((vbus_raw, [(cur_x, cur_y), (flx, fly)]))
        mid_net = next(v["net"] for v in points[t["f_ref"]].values() if v["net"].upper() != vbus_raw)
        frx, fry = term(t["f_ref"], mid_net)
        cur_x, cur_y = frx, fry
        if t["d_ref"]:
            dlx, dly = term(t["d_ref"], mid_net)
            wires.append((mid_net, [(frx, fry), (dlx, dly)]))
            drx, dry = term(t["d_ref"], vbus_out)
            cur_x, cur_y = drx, dry
    elif t["d_ref"]:
        dlx, dly = term(t["d_ref"], vbus_raw)
        wires.append((vbus_raw, [(cur_x, cur_y), (dlx, dly)]))
        drx, dry = term(t["d_ref"], vbus_out)
        cur_x, cur_y = drx, dry

    out_y = cur_y
    out_end_x = cur_x + 30.0
    for sh_ref in [*(t.get("tvs_out") or []), *t["caps_out"]]:
        cx, cy = term(sh_ref, vbus_out)
        wires.append((vbus_out, [(cx, cy), (cx, out_y)]))
        gx, gy = term(sh_ref, gnd)
        wires.append((gnd, [(gx, gy), (gx, gy - 15.0)]))
        flags.append((gnd, (gx, gy - 15.0), "down"))
        out_end_x = max(out_end_x, cx + 25.0)
    if t.get("vs_div"):
        rt_v, rb_v, vs_net = t["vs_div"]
        rtx, rty = term(rt_v, vbus_out)
        wires.append((vbus_out, [(rtx, rty), (rtx, out_y)]))
        out_end_x = max(out_end_x, rtx + 25.0)
        rmx, rmy = term(rt_v, vs_net)
        bmx, bmy = term(rb_v, vs_net)
        wires.append((vs_net, [(rmx, rmy), (bmx, bmy)]))
        tap_y = round((rmy + bmy) / 20.0) * 10.0
        wires.append((vs_net, [(rmx, tap_y), (rmx + 30.0, tap_y)]))
        ports.append((vs_net, (rmx + 30.0, tap_y), "OUT", 1))
        bgx, bgy = term(rb_v, gnd)
        wires.append((gnd, [(bgx, bgy), (bgx, bgy - 15.0)]))
        flags.append((gnd, (bgx, bgy - 15.0), "down"))
    wires.append((vbus_out, [(cur_x, out_y), (out_end_x, out_y)]))
    wires.append((vbus_out, [(out_end_x, out_y), (out_end_x, out_y + 15.0)]))
    flags.append((vbus_out, (out_end_x, out_y + 15.0), "up"))

    # 3. Middle Corridor: DP / DM -> USBLC6-2SC6 flow-through -> right OPCs
    dp_pts = sorted([tip(cn, p) for p in t["dp_pins"]], key=lambda q: q[1]) if (t["dp_pins"] and _is_conn(t["dp_raw"])) else []
    dm_pts = sorted([tip(cn, p) for p in t["dm_pins"]], key=lambda q: q[1]) if (t["dm_pins"] and _is_conn(t["dm_raw"])) else []
    dp_dm_interleaved = bool(
        dp_pts and dm_pts
        and (min(y for _, y in dp_pts) < max(y for _, y in dm_pts))
        and (min(y for _, y in dm_pts) < max(y for _, y in dp_pts))
    )
    dp_bus_x = (dp_pts[0][0] + 45.0) if dp_pts else 0.0
    dm_bus_x = (dm_pts[0][0] + 55.0) if dm_pts else 0.0
    if dp_dm_interleaved:
        # Interleaved SYS_LIB pin order (e.g. DP2, DN1, DP1, DN2): emit clean zero-crossing horizontal BI stubs!
        for px, py in dp_pts:
            wires.append((t["dp_raw"], [(px, py), (px + 20.0, py)]))
            ports.append((t["dp_raw"], (px + 20.0, py), "BI", 1))
        for px, py in dm_pts:
            wires.append((t["dm_raw"], [(px, py), (px + 20.0, py)]))
            ports.append((t["dm_raw"], (px + 20.0, py), "BI", 1))
    else:
        if dp_pts:
            for px, py in dp_pts:
                wires.append((t["dp_raw"], [(px, py), (dp_bus_x, py)]))
            if len(dp_pts) > 1:
                wires.append((t["dp_raw"], [(dp_bus_x, dp_pts[0][1]), (dp_bus_x, dp_pts[-1][1])]))
        if dm_pts:
            for px, py in dm_pts:
                wires.append((t["dm_raw"], [(px, py), (dm_bus_x, py)]))
            if len(dm_pts) > 1:
                wires.append((t["dm_raw"], [(dm_bus_x, dm_pts[0][1]), (dm_bus_x, dm_pts[-1][1])]))

    if t["esd_ref"]:
        esd = t["esd_ref"]
        esd_info = wire_usblc6_bridge(esd, points, wires, flags, gnd_drop=45.0, pwr_rise=50.0)
        bx_l = float(esd_info["bx_l"])
        bx_r = float(esd_info["bx_r"])
        top_by = esd_info.get("top_bridge_y")
        bot_by = esd_info.get("bot_bridge_y")
        if dp_dm_interleaved:
            # Feed & exit U6 with ONE clean BI Off-Page Connector on the right side per net
            # (wire_usblc6_bridge already bridges Pin 1<->Pin 6 and Pin 3<->Pin 4 into a single island).
            seen_esd_nets: set[str] = set()
            for _pk, pinfo in points[esd].items():
                enet = str(pinfo["net"]).strip()
                eu = enet.upper()
                if eu not in {t["dp_raw"], t["dm_raw"]} or eu in seen_esd_nets:
                    continue
                seen_esd_nets.add(eu)
                py_b = top_by if pinfo["y"] >= pinfo["cy"] else bot_by
                if py_b is None:
                    py_b = pinfo["y"]
                wires.append((enet, [(bx_r, py_b), (bx_r + 25.0, py_b)]))
                ports.append((enet, (bx_r + 25.0, py_b), "BI", 1))
        else:
            seen_esd_right: set[str] = set()
            for _pk, pinfo in points[esd].items():
                enet = str(pinfo["net"]).strip()
                eu = enet.upper()
                if not _is_conn(enet) or _is_gnd(enet) or _is_pwr(enet):
                    continue
                px, py = pinfo["x"], pinfo["y"]
                eside = 1.0 if px >= pinfo["cx"] else -1.0
                py_b = top_by if (py >= pinfo["cy"] and top_by is not None) else (
                    bot_by if (py < pinfo["cy"] and bot_by is not None) else None
                )
                if eu == t["dp_raw"] and dp_pts and eside < 0:
                    if py_b is not None:
                        wires.append((enet, [(dp_bus_x, dp_pts[0][1]), (dp_bus_x, py_b), (bx_l, py_b)]))
                    else:
                        wires.append((enet, [(dp_bus_x, dp_pts[0][1]), (dp_bus_x, py), (px, py)]))
                elif eu == t["dm_raw"] and dm_pts and eside < 0:
                    # Feed via under-bottom bridge when present so DM never slices through the
                    # Pin 2 GND flag emitted by wire_usblc6_bridge at (gx - 25, gy - 10).
                    if py_b is not None:
                        wires.append((enet, [(dm_bus_x, dm_pts[0][1]), (dm_bus_x, py_b), (bx_l, py_b)]))
                    else:
                        wires.append((enet, [(dm_bus_x, dm_pts[0][1]), (dm_bus_x, py), (px, py)]))
                elif eu in {t["dp_raw"], t["dm_raw"]} and eside > 0 and eu not in seen_esd_right:
                    seen_esd_right.add(eu)
                    # Exit from the outer over-top/under-bottom bridge so the OPC stub never crosses
                    # the Pin 5 VBUS power flag emitted by wire_usblc6_bridge at (vx + 25, vy + 10).
                    if py_b is not None:
                        wires.append((enet, [(bx_r, py_b), (bx_r + 25.0, py_b)]))
                        ports.append((enet, (bx_r + 25.0, py_b), "BI", 1))
                    else:
                        tx = px + 45.0
                        wires.append((enet, [(px, py), (tx, py)]))
                        ports.append((enet, (tx, py), "BI", 1))
    elif not dp_dm_interleaved:
        # Decoupled CN1+CC block: exit DP at TOP DP pin (+15) and DM at BOTTOM DM pin (-15) -> 30 mil crisp gap!
        port_x_dp = max(dp_bus_x, dm_bus_x) + 45.0
        if dp_pts:
            dp_exit_y = dp_pts[-1][1]
            wires.append((t["dp_raw"], [(dp_bus_x, dp_exit_y), (port_x_dp, dp_exit_y)]))
            ports.append((t["dp_raw"], (port_x_dp, dp_exit_y), "BI", 1))
        if dm_pts:
            dm_exit_y = dm_pts[0][1]
            wires.append((t["dm_raw"], [(dm_bus_x, dm_exit_y), (port_x_dp, dm_exit_y)]))
            ports.append((t["dm_raw"], (port_x_dp, dm_exit_y), "BI", 1))

    # 4. Bottom Corridor: CC1 -> R_cc1 -> GND; CC2 -> R_cc2 -> GND (independent 5.1kΩ!)
    cc1_x, cc1_y = tip(cn, t["cc1_pin"])
    cc2_x, cc2_y = tip(cn, t["cc2_pin"])
    r1_tx, r1_ty = term(t["r_cc1"], t["cc1_net"])
    r1_bx, r1_by = term(t["r_cc1"], gnd)
    r2_tx, r2_ty = term(t["r_cc2"], t["cc2_net"])
    r2_bx, r2_by = term(t["r_cc2"], gnd)
    all_data_ys = [y for _, y in dp_pts] + [y for _, y in dm_pts]
    cc1_crosses_data = any(min(cc1_y, r1_ty) < dy < max(cc1_y, r1_ty) for dy in all_data_ys)
    cc2_crosses_data = any(min(cc2_y, r2_ty) < dy < max(cc2_y, r2_ty) for dy in all_data_ys)
    # Sort CC1/CC2 drop X dynamically by Y: lower-Y pin takes inner drop, higher-Y pin takes outer drop.
    # Shift past dp_bus_x/dm_bus_x (+45/+55) when USB DP/DM are routed so vertical trunks NEVER overlap!
    cc_lane_base = (max(dp_bus_x, dm_bus_x) + 10.0) if ((dp_pts or dm_pts) and not dp_dm_interleaved) else (cc1_x + 45.0)
    if cc1_y <= cc2_y:
        cc1_drop_x = cc_lane_base
        cc2_drop_x = cc_lane_base + 10.0
    else:
        cc1_drop_x = cc_lane_base + 10.0
        cc2_drop_x = cc_lane_base
    has_esd_cc = t.get("esd_cc") is not None
    r1_tap_y = (r1_ty + 35.0) if has_esd_cc else (r1_ty + 15.0)
    r2_tap_y = r2_ty + 15.0
    if cc1_crosses_data:
        wires.append((t["cc1_net"], [(cc1_x, cc1_y), (cc1_x + 20.0, cc1_y)]))
        ports.append((t["cc1_net"], (cc1_x + 20.0, cc1_y), "BI", 1))
        wires.append((t["cc1_net"], [(r1_tx, r1_ty), (r1_tx, r1_tap_y)]))
    else:
        wires.append((t["cc1_net"], [(cc1_x, cc1_y), (cc1_drop_x, cc1_y), (cc1_drop_x, r1_tap_y), (r1_tx, r1_tap_y), (r1_tx, r1_ty)]))
    if cc2_crosses_data:
        wires.append((t["cc2_net"], [(cc2_x, cc2_y), (cc2_x + 20.0, cc2_y)]))
        ports.append((t["cc2_net"], (cc2_x + 20.0, cc2_y), "BI", 1))
        wires.append((t["cc2_net"], [(r2_tx, r2_ty), (r2_tx, r2_tap_y)]))
    else:
        wires.append((t["cc2_net"], [(cc2_x, cc2_y), (cc2_drop_x, cc2_y), (cc2_drop_x, r2_tap_y), (r2_tx, r2_tap_y), (r2_tx, r2_ty)]))
    cc_gnd_y = min(r1_by, r2_by) - 10.0
    wires.append((gnd, [(r1_bx, r1_by), (r1_bx, cc_gnd_y)]))
    wires.append((gnd, [(r2_bx, r2_by), (r2_bx, cc_gnd_y)]))
    wires.append((gnd, [(r1_bx, cc_gnd_y), (r2_bx, cc_gnd_y)]))
    mid_ccx = round((r1_bx + r2_bx) / 20.0) * 10.0
    wires.append((gnd, [(mid_ccx, cc_gnd_y), (mid_ccx, cc_gnd_y - 10.0)]))
    flags.append((gnd, (mid_ccx, cc_gnd_y - 10.0), "down"))
    if has_esd_cc:
        # Map every esd_cc (USBLC6-2SC6) pin explicitly by electrical function (IO1/IO2/GND/VBUS)
        # and route CC1/CC2 over-top / under-bottom bridges far clear of the VBUS pin and flag
        # so CC1/CC2 can never short onto VBUS (or cross the GND stub).
        ecc = t["esd_cc"]
        ecc_items = list(points[ecc].values())
        ecc_cx = float(ecc_items[0]["cx"])
        ecc_cy = float(ecc_items[0]["cy"])
        ecc_gnd_pins = [p for p in ecc_items if _is_gnd(str(p.get("net") or ""))]
        ecc_vbus_pins = [p for p in ecc_items if _is_pwr(str(p.get("net") or ""))]
        ecc_cc1_pins = [
            p for p in ecc_items
            if not _is_gnd(str(p.get("net") or ""))
            and not _is_pwr(str(p.get("net") or ""))
            and str(p.get("net") or "").strip().upper() == t["cc1_net"]
        ]
        ecc_cc2_pins = [
            p for p in ecc_items
            if not _is_gnd(str(p.get("net") or ""))
            and not _is_pwr(str(p.get("net") or ""))
            and str(p.get("net") or "").strip().upper() == t["cc2_net"]
        ]
        io_all = [*ecc_cc1_pins, *ecc_cc2_pins]
        min_lx_ecc = min((float(p["x"]) for p in io_all), default=ecc_cx - 45.0)
        max_rx_ecc = max((float(p["x"]) for p in io_all), default=ecc_cx + 45.0)
        bx_l_ecc = round((min_lx_ecc - 10.0) / 5.0) * 5.0
        bx_r_ecc = round((max_rx_ecc + 10.0) / 5.0) * 5.0

        def _bridge_y(pins_grp: list[dict[str, Any]], *, prefer_top: bool) -> float:
            if not pins_grp:
                return (ecc_cy + 40.0) if prefer_top else (ecc_cy - 40.0)
            avg_y = sum(float(p["y"]) for p in pins_grp) / len(pins_grp)
            if avg_y > ecc_cy + 0.5 or (abs(avg_y - ecc_cy) <= 0.5 and prefer_top):
                return round((max(float(p["y"]) for p in pins_grp) + 30.0) / 5.0) * 5.0
            return round((min(float(p["y"]) for p in pins_grp) - 30.0) / 5.0) * 5.0

        cc1_by = _bridge_y(ecc_cc1_pins, prefer_top=True)
        cc2_by = _bridge_y(ecc_cc2_pins, prefer_top=False)
        if abs(cc1_by - cc2_by) < 15.0:
            if cc1_by >= ecc_cy:
                cc1_by += 15.0
            else:
                cc2_by -= 15.0

        for net_name, pins_grp, by_val, tap_x, tap_y, feed_x in (
            (t["cc1_net"], ecc_cc1_pins, cc1_by, r1_tx, r1_tap_y, bx_l_ecc - 20.0),
            (t["cc2_net"], ecc_cc2_pins, cc2_by, r2_tx, r2_tap_y, bx_l_ecc - 50.0),
        ):
            if not pins_grp:
                continue
            lefts = sorted([p for p in pins_grp if float(p["x"]) < ecc_cx], key=lambda q: float(q["x"]))
            rights = sorted([p for p in pins_grp if float(p["x"]) >= ecc_cx], key=lambda q: float(q["x"]))
            for lp in lefts:
                wires.append((net_name, [(float(lp["x"]), float(lp["y"])), (bx_l_ecc, float(lp["y"])), (bx_l_ecc, by_val)]))
            for rp in rights:
                wires.append((net_name, [(float(rp["x"]), float(rp["y"])), (bx_r_ecc, float(rp["y"])), (bx_r_ecc, by_val)]))
            wires.append((net_name, [(bx_l_ecc, by_val), (bx_r_ecc, by_val)]))
            wires.append((net_name, [(tap_x, tap_y), (feed_x, tap_y), (feed_x, by_val), (bx_l_ecc, by_val)]))
            wires.append((net_name, [(bx_r_ecc, by_val), (bx_r_ecc + 25.0, by_val)]))
            ports.append((net_name, (bx_r_ecc + 25.0, by_val), "BI", 1))

        for gp in ecc_gnd_pins:
            gx, gy = float(gp["x"]), float(gp["y"])
            g_net = str(gp["net"]).strip()
            gside = -1.0 if gx < ecc_cx else 1.0
            ox = (bx_l_ecc - 20.0) if gside < 0 else (bx_r_ecc + 30.0)
            oy = round((gy - 10.0) / 5.0) * 5.0
            wires.append((g_net, [(gx, gy), (ox, gy), (ox, oy)]))
            flags.append((g_net, (ox, oy), "down"))

        for vp in ecc_vbus_pins:
            vx, vy = float(vp["x"]), float(vp["y"])
            v_net = str(vp["net"]).strip()
            vside = 1.0 if vx >= ecc_cx else -1.0
            ox = (bx_r_ecc + 30.0) if vside > 0 else (bx_l_ecc - 20.0)
            oy = round((vy + 10.0) / 5.0) * 5.0
            wires.append((v_net, [(vx, vy), (ox, vy), (ox, oy)]))
            flags.append((v_net, (ox, oy), "up"))
    else:
        # Place R1's CC1 OPC pointing LEFT and R2's CC2 OPC pointing RIGHT -> zero crossing regardless of net-name length!
        wires.append((t["cc1_net"], [(r1_tx, r1_tap_y), (r1_tx - 20.0, r1_tap_y)]))
        ports.append((t["cc1_net"], (r1_tx - 20.0, r1_tap_y), "BI", -1))
        wires.append((t["cc2_net"], [(r2_tx, r2_tap_y), (r2_tx + 20.0, r2_tap_y)]))
        ports.append((t["cc2_net"], (r2_tx + 20.0, r2_tap_y), "BI", 1))
    return wires, flags, ports


# ---------------------------------------------------------------------------
# Public Dispatcher
# ---------------------------------------------------------------------------
def carbon_block_layout(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    """Detect and lay out any recognized Carbon-standard industrial or atomic subcircuit."""
    for detector in (
        _detect_sync_buck, _detect_ldo, _detect_usbc_entry, _detect_rf_pi_match,
        _detect_surge_entry, _detect_opto_di, _detect_highside_do,
        _detect_relay_out, _detect_ina226, _detect_rs485, _detect_can_isolated, _detect_can_direct,
    ):
        hit = detector(parts)
        if hit is not None:
            return hit
    hit_pat = pattern_block_layout(parts)
    if hit_pat is not None:
        return hit_pat
    return carbon_atomic_layout(parts)


def _dual_esd_has_diagonal_cross(topo: dict[str, Any], points: dict[str, dict[str, Any]]) -> bool:
    """Return True if any ESD in `dual_esd` has opposite-side same-net pins at mismatched Y (would short in over-top bridge)."""
    for esd in topo.get("esds") or []:
        epins = list((points.get(esd) or {}).values())
        if not epins:
            continue
        ecx = float(epins[0]["cx"])
        by_net: dict[str, list[dict[str, Any]]] = {}
        for pv in epins:
            pnet = str(pv.get("net") or "").strip()
            if _is_conn(pnet) and not _is_gnd(pnet) and not _is_pwr(pnet):
                by_net.setdefault(pnet.upper(), []).append(pv)
        for plist in by_net.values():
            lefts = [p for p in plist if float(p["x"]) < ecx]
            rights = [p for p in plist if float(p["x"]) >= ecx]
            if lefts and rights and abs(float(lefts[0]["y"]) - float(rights[-1]["y"])) > 1.0:
                return True
    return False


def _wire_dual_esd_no_cross(topo: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    """Zero-crossing, zero-short horizontal fanout for diagonally-pinned ESD arrays (e.g. SOT-23-6 USBLC6)."""
    wires: list[Any] = []
    flags: list[Any] = []
    ports: list[Any] = []
    for esd in topo.get("esds") or []:
        epins = list((points.get(esd) or {}).values())
        if not epins:
            continue
        ecx = float(epins[0]["cx"])
        left_sigs = [p for p in epins if float(p["x"]) < ecx and _is_conn(str(p.get("net") or "")) and not _is_gnd(str(p.get("net") or "")) and not _is_pwr(str(p.get("net") or ""))]
        right_sigs = [p for p in epins if float(p["x"]) >= ecx and _is_conn(str(p.get("net") or "")) and not _is_gnd(str(p.get("net") or "")) and not _is_pwr(str(p.get("net") or ""))]
        max_l_lbl = max((len(str(p["net"]).strip()) for p in left_sigs), default=8)
        max_r_lbl = max((len(str(p["net"]).strip()) for p in right_sigs), default=8)
        for p in epins:
            pnet = str(p.get("net") or "").strip()
            if not _is_conn(pnet):
                continue
            px, py = float(p["x"]), float(p["y"])
            side = -1.0 if px < ecx else 1.0
            p_dx = -1 if side < 0 else 1
            if _is_gnd(pnet):
                reach = round((25.0 + 26.0 + max_l_lbl * 6.8 + 20.0) / 10.0) * 10.0 if side < 0 else round((25.0 + 26.0 + max_r_lbl * 6.8 + 20.0) / 10.0) * 10.0
                ox = round((px + side * reach) / 10.0) * 10.0
                oy = round((py - 20.0) / 10.0) * 10.0
                wires.append((pnet, [(px, py), (ox, py), (ox, oy)]))
                flags.append((pnet, (ox, oy), "down"))
            elif _is_pwr(pnet):
                reach = round((25.0 + 26.0 + max_r_lbl * 6.8 + 20.0) / 10.0) * 10.0 if side > 0 else round((25.0 + 26.0 + max_l_lbl * 6.8 + 20.0) / 10.0) * 10.0
                ox = round((px + side * reach) / 10.0) * 10.0
                oy = round((py + 20.0) / 10.0) * 10.0
                wires.append((pnet, [(px, py), (ox, py), (ox, oy)]))
                flags.append((pnet, (ox, oy), "up"))
            else:
                tx = round((px + side * 25.0) / 5.0) * 5.0
                wires.append((pnet, [(px, py), (tx, py)]))
                ports.append((pnet, (tx, py), "BI", p_dx))
    return wires, flags, ports


def carbon_block_wires(topo: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    """Emit collision-free direct wires, flags, and Off-Page Connectors for a Carbon subcircuit."""
    kind = topo["kind"]
    if kind == "dual_esd" and _dual_esd_has_diagonal_cross(topo, points):
        return _wire_dual_esd_no_cross(topo, points)
    pat_res = pattern_block_wires(topo, points)
    if pat_res is not None:
        return pat_res
    if kind == "sync_buck":
        return _wire_sync_buck(topo, points)
    if kind == "ldo":
        return _wire_ldo(topo, points)
    if kind == "usbc_entry":
        return _wire_usbc_entry(topo, points)
    if kind == "rf_pi_match":
        return _wire_rf_pi_match(topo, points)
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
    if kind == "can_direct":
        return _wire_can_direct(topo, points)
    return carbon_atomic_wires(topo, points)
    raise ValueError(f"Unknown carbon topology kind: {kind}")
