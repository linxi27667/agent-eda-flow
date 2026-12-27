"""Datasheet-Grade Landscape Bento Schematic Topology, Multi-Unit IC & Orthogonal Wiring Engine (`v2.0.0`).

Upgrades `sch_builder.py` from disconnected vertical stub-soup to senior-hardware-engineer schematics:
  1. **Automatic Multi-Unit IC Splitting (`>= 48` pins)**: splits large MCUs/modules (`STM32`, `ESP32`, `4G`)
     into clean functional units (`.1` Core/Peripherals, `.2` Extended IO/Clock, `.P` Power/VSS/VDDA) sharing
     ONE physical PCB footprint via native `easyeda-eprj3` `multiUnits`.
  2. **Datasheet Passive Orientation (`0 / 90 / 180 / 270°`)**: series passives stay horizontal left-to-right;
     shunt caps, TVS, dividers, and pull-ups rotate vertically with power UP (`+Y`) and GND DOWN (`-Y`).
  3. **Datasheet Pattern Sub-Layouts**: power-rail decoupling combs (shared horizontal power + GND buses),
     crystal + paired load-cap sandwiches, stacked vertical voltage dividers, and left-to-right signal spines.
  4. **Landscape Standard Paper Packing (`A3 / A2 / A1`, ~1.45:1 aspect ratio)** with EasyEDA Pro title block.
  5. **Collision-Free Exact-Geometry Orthogonal Point-to-Point Wiring**: routes real Manhattan wires inside
     each Bento module (splitting T-junctions cleanly for 100% `authored-layout.js` compliance), using Net Ports
     only for inter-module / cross-sheet signals.
"""

from __future__ import annotations

import math
import re
from typing import Any

from .buck_schematic import buck_block_layout, buck_block_wires
from .carbon_topologies import carbon_block_layout, carbon_block_wires

TWO_PIN_SYMBOLS = {"RES", "CAP", "IND", "DIODE", "LED", "FUSE"}
TWO_PIN_PASSIVE_PREFIXES = {"R", "C", "L", "FB", "D", "TVS", "ESD", "LED", "F", "RV", "Z"}
RETURN_COMMON_NET_RE = re.compile(r"(?:^|_)(?:GND|VSS|COM|RTN|RETURN)(?:_|$|\d)", re.IGNORECASE)

POWER_PIN_NAME_RE = re.compile(
    r"^(?:VDD|VCC|VBAT|VBUS|VDDA|VREF|VCAP|VSS|VSSA|GND|AGND|DGND|PGND|EP|GND_.*|PVDD|AVDD|DVDD|TVDD|SVDD|VDDIO|VDDCR|VDD_.*|VSS_.*|AVSS|DVSS|TVSS\d*)$",
    re.IGNORECASE,
)
GND_PIN_NAME_RE = re.compile(
    r"^(?:VSS|VSSA|VSS_.*|GND|AGND|DGND|PGND|EP|AVSS|DVSS|TVSS\d*|GND_.*)$",
    re.IGNORECASE,
)


def _snap10(v: float) -> float:
    return float(round(float(v) / 10.0) * 10.0)


def _snap5(v: float) -> float:
    return float(round(float(v) / 5.0) * 5.0)


def _is_on_grid5(v: float, eps: float = 0.05) -> bool:
    return abs(float(v) - _snap5(v)) <= eps


def _outward_grid5(v: float, d: float, min_step: float = 5.0) -> float:
    """Return the nearest 5-unit grid coordinate strictly outward from `v` along `d` (clearing body margins)."""
    if d >= 0.0:
        return float(math.ceil((float(v) + min_step - 1e-6) / 5.0) * 5.0)
    return float(math.floor((float(v) - min_step + 1e-6) / 5.0) * 5.0)


def _pin_grid5_escape(px: float, py: float, dx: float, dy: float) -> tuple[list[tuple[float, float]], float, float]:
    """Build a minimal orthogonal escape prefix from a possibly half-grid `SYS_LIB` pin tip onto a 5-unit grid point.

    Returns `(prefix_points, gx, gy)` where `prefix_points[0] == (px, py)` (exact pin contact)
    and `(gx, gy)` is guaranteed on the 5-unit grid (`x % 5 == 0` and `y % 5 == 0`).
    """
    if _is_on_grid5(px) and _is_on_grid5(py):
        return ([(px, py)], px, py)
    if abs(dx) >= abs(dy):
        sdx = 1.0 if dx >= 0.0 else -1.0
        gx = _outward_grid5(px, sdx)
        if _is_on_grid5(py):
            gy = _snap5(py)
            return ([(px, py), (gx, gy)], gx, gy)
        gy = _snap5(py)
        return ([(px, py), (gx, py), (gx, gy)], gx, gy)
    sdy = 1.0 if dy >= 0.0 else -1.0
    gy = _outward_grid5(py, sdy)
    if _is_on_grid5(px):
        gx = _snap5(px)
        return ([(px, py), (gx, gy)], gx, gy)
    gx = _snap5(px)
    return ([(px, py), (px, gy), (gx, gy)], gx, gy)


def _pt_eq(a: tuple[float, float], b: tuple[float, float], eps: float = 0.05) -> bool:
    return abs(a[0] - b[0]) < eps and abs(a[1] - b[1]) < eps


def _point_to_seg_dist(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    dx, dy = x2 - x1, y2 - y1
    l2 = dx * dx + dy * dy
    if l2 <= 1e-9:
        return math.hypot(px - x1, py - y1)
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / l2))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def _seg_intersects_rect(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    rect: tuple[float, float, float, float],
    margin: float = 2.0,
) -> bool:
    rx1, ry1, rx2, ry2 = rect[0] - margin, rect[1] - margin, rect[2] + margin, rect[3] + margin
    if abs(x1 - x2) < 0.05:
        if rx1 <= x1 <= rx2:
            ylo, yhi = min(y1, y2), max(y1, y2)
            return min(yhi, ry2) >= max(ylo, ry1)
        return False
    if abs(y1 - y2) < 0.05:
        if ry1 <= y1 <= ry2:
            xlo, xhi = min(x1, x2), max(x1, x2)
            return min(xhi, rx2) >= max(xlo, rx1)
        return False
    return True


def _segs_collinear_overlap(
    a1: tuple[float, float],
    a2: tuple[float, float],
    b1: tuple[float, float],
    b2: tuple[float, float],
    eps: float = 0.5,
) -> bool:
    a_vert = abs(a1[0] - a2[0]) < eps
    b_vert = abs(b1[0] - b2[0]) < eps
    if a_vert and b_vert and abs(a1[0] - b1[0]) < eps:
        lo = max(min(a1[1], a2[1]), min(b1[1], b2[1]))
        hi = min(max(a1[1], a2[1]), max(b1[1], b2[1]))
        return hi >= lo - eps
    if (not a_vert) and (not b_vert) and abs(a1[1] - b1[1]) < eps:
        lo = max(min(a1[0], a2[0]), min(b1[0], b2[0]))
        hi = min(max(a1[0], a2[0]), max(b1[0], b2[0]))
        return hi >= lo - eps
    return False


def _segs_properly_cross(
    a1: tuple[float, float],
    a2: tuple[float, float],
    b1: tuple[float, float],
    b2: tuple[float, float],
    eps: float = 0.5,
) -> bool:
    """Return True iff one segment is strictly horizontal, the other vertical, and they cross internally."""
    a_h = abs(a1[1] - a2[1]) < 0.05 and abs(a1[0] - a2[0]) >= 0.05
    a_v = abs(a1[0] - a2[0]) < 0.05 and abs(a1[1] - a2[1]) >= 0.05
    b_h = abs(b1[1] - b2[1]) < 0.05 and abs(b1[0] - b2[0]) >= 0.05
    b_v = abs(b1[0] - b2[0]) < 0.05 and abs(b1[1] - b2[1]) >= 0.05
    if a_h and b_v:
        hy, hx1, hx2 = a1[1], min(a1[0], a2[0]), max(a1[0], a2[0])
        vx, vy1, vy2 = b1[0], min(b1[1], b2[1]), max(b1[1], b2[1])
    elif a_v and b_h:
        hy, hx1, hx2 = b1[1], min(b1[0], b2[0]), max(b1[0], b2[0])
        vx, vy1, vy2 = a1[0], min(a1[1], a2[1]), max(a1[1], a2[1])
    else:
        return False
    return (hx1 + eps < vx < hx2 - eps) and (vy1 + eps < hy < vy2 - eps)


_GPIO_TOKEN_RE = re.compile(r"^(?:GPIO\d+_[A-D]\d+(?:_[ud])?|P[A-K]\d+|IO\d+)$", re.IGNORECASE)
_JS_ARRAY_INDEX_RE = re.compile(r"^(?:0|[1-9]\d{0,9})$")


def truncate_mux_pin_name(pin_name: str, *, max_len: int = 28) -> str:
    """Truncate ultra-long SYS_LIB mux pin strings (e.g. 105-char RK3588 GPIO muxes) to <= `max_len` chars.

    Keeps the primary signal function (and trailing GPIO/port alias if it fits cleanly) so multi-unit
    symbol bodies never blow past A3/A4 sheet widths while physical ball/pin numbers remain verbatim.
    """
    s = str(pin_name or "").strip()
    if len(s) <= max_len:
        return s
    tokens = [tok.strip() for tok in re.split(r"[/,|]+", s) if tok.strip()]
    if not tokens:
        return s[:max_len].rstrip("_/-") or s[:max_len]
    primary = tokens[0]
    gpio_tok = next((t for t in reversed(tokens[1:]) if _GPIO_TOKEN_RE.match(t)), "")
    if gpio_tok:
        cand = f"{primary}/{gpio_tok}"
        if len(cand) <= max_len:
            return cand
        gpio_short = re.sub(r"_[ud]$", "", gpio_tok)
        cand2 = f"{primary}/{gpio_short}"
        if len(cand2) <= max_len:
            return cand2
        avail = max_len - len(gpio_short) - 1
        if avail >= 8:
            return f"{primary[:avail].rstrip('_/-')}/{gpio_short}"
    if len(primary) <= max_len:
        return primary
    return primary[:max_len].rstrip("_/-") or primary[:max_len]


def _is_js_array_index_key(key: str) -> bool:
    return bool(_JS_ARRAY_INDEX_RE.match(key)) and int(key) < 4294967295


def _js_object_key_order(keys: list[str]) -> list[str]:
    """Return the exact ES2015 `Object.keys` enumeration order Node.js applies after `JSON.parse`."""
    idx_keys = sorted((k for k in keys if _is_js_array_index_key(k)), key=int)
    str_keys = [k for k in keys if not _is_js_array_index_key(k)]
    return idx_keys + str_keys


def _split_js_monotonic_pin_runs(pins: list[str]) -> list[list[str]]:
    """Split `pins` into minimal runs whose JS `Object.entries` order equals the exact caller order."""
    if not pins:
        return []
    runs: list[list[str]] = [[pins[0]]]
    for p in pins[1:]:
        trial = [*runs[-1], p]
        if _js_object_key_order(trial) == trial:
            runs[-1] = trial
        else:
            runs.append([p])
    return runs


def _estimate_title_text_width(title: str, *, compact: bool = False) -> float:
    """Estimate rendered width in mil for a Bento block title string (ASCII + CJK aware)."""
    t = str(title or "").strip()
    if not t:
        return 0.0
    font_sz = 11.5 if compact else 13.0
    total = 0.0
    for ch in t:
        if ord(ch) > 127:
            total += font_sz * 1.0
        elif ch in " ilI1.,:;!'|":
            total += font_sz * 0.38
        elif ch.isupper() or ch in "MW@#%&":
            total += font_sz * 0.68
        else:
            total += font_sz * 0.58
    return round(total, 1)


def _pin_sort_key(pnum: str, pname: str) -> tuple[int, str, int, str]:
    up = (pname or "").upper()
    m_port = re.match(r"^P([A-K])(\d+)", up)
    if m_port:
        return (0, m_port.group(1), int(m_port.group(2)), pnum)
    m_io = re.match(r"^(?:GP)?IO(\d+)", up)
    if m_io:
        return (1, "IO", int(m_io.group(1)), pnum)
    if any(k in up for k in ("OSC", "XTAL", "CLK", "NRST", "RST", "EN", "BOOT", "SWD", "JTAG")):
        return (2, up, int(pnum) if pnum.isdigit() else 9999, pnum)
    return (3, up[:6], int(pnum) if pnum.isdigit() else 9999, pnum)


_CTRL_CLK_PIN_RE = re.compile(
    r"(?:^|_)(?:CLK|XTAL|OSC|XI|XO|RST|NRST|RESET|EN|BOOT|STRAP|CFG|CONF|MODE|LED|INT|IRQ|"
    r"MDIO|MDC|I2C|SDA|SCL|JTAG|SWD|TCK|TMS|TDI|TDO|DEBUG|WAKE|PWRDN|PHYRST|CLKOUT)(?:$|_|\d)",
    re.IGNORECASE,
)


def auto_split_multi_unit_parts(
    design_parts: list[dict[str, Any]],
    norm_blocks: list[dict[str, Any]],
    *,
    min_pins_to_split: int = 33,
    unit_groups: dict[str, list[dict[str, Any]]] | None = None,
    split_extra_units_to_blocks: bool = False,
    preserve_pin_order: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, list[str]]]:
    """Automatically split `> 32`-pin single-unit ICs into clean datasheet Multi-Units (`.1`, `.2`, `.P`).

    Returns `(updated_design_parts, updated_blocks, multi_unit_map)` where `multi_unit_map[base_id] = [unit_ids]`.
    """
    multi_unit_map: dict[str, list[str]] = {}
    out_parts: list[dict[str, Any]] = []
    unit_groups = unit_groups or {}
    unit_destinations: dict[str, tuple[int, str]] = {}
    missing = unit_groups.keys() - {part["id"] for part in design_parts}
    if missing:
        raise ValueError(f"schematic_units targets unknown parts: {sorted(missing)}")

    for dp in design_parts:
        # Never split client-lib `ic` parts or parts already split or parts without inline `symbol.pins`
        sym = dp.get("symbol")
        declared = unit_groups.get(dp["id"])
        base_id_chk = str(dp["id"])
        ref_pref_m = re.match(r"^([A-Za-z]+)", base_id_chk)
        ref_pref = ref_pref_m.group(1).upper() if ref_pref_m else ""
        sym_des = str(sym.get("designator") or "").strip().rstrip("?").upper() if isinstance(sym, dict) else ""
        is_ic_auto_candidate = (ref_pref in {"U", "IC"}) or (sym_des in {"U", "IC"})
        if (
            dp.get("ic")
            or dp.get("units")
            or not isinstance(sym, dict)
            or not isinstance(sym.get("pins"), list)
            or (declared is None and (len(sym["pins"]) < min_pins_to_split or not is_ic_auto_candidate))
        ):
            if declared is not None:
                raise ValueError(f"{dp['id']}: schematic_units requires an offline symbol with physical pins")
            out_parts.append(dp)
            continue

        base_id = str(dp["id"])
        raw_pins_map: dict[str, str] = {str(k): str(v) for k, v in (dp.get("pins") or {}).items()}
        parsed_pins: list[tuple[str, str]] = []
        for spec_item in sym["pins"]:
            if isinstance(spec_item, str):
                toks = spec_item.split(":")
                pnum = toks[0].strip()
                raw_pname = toks[1].strip() if len(toks) > 1 and toks[1].strip() else pnum
                parsed_pins.append((pnum, truncate_mux_pin_name(raw_pname)))
            elif isinstance(spec_item, dict):
                pnum = str(spec_item.get("num") or "").strip()
                raw_pname = str(spec_item.get("name") or pnum).strip()
                if pnum:
                    parsed_pins.append((pnum, truncate_mux_pin_name(raw_pname)))

        if declared is not None:
            names = dict(parsed_pins)
            placed: set[str] = set()
            seen_suffixes: set[str] = set()
            units = []
            for i, row in enumerate(declared, 1):
                pins = [str(pin) for pin in row["pins"]]
                destination = (int(row["sheet"]), str(row["block"]).strip())
                if (not 0 < len(pins) <= 96 or set(pins) - names.keys() or set(pins) & placed
                        or len(pins) != len(set(pins)) or destination[0] < 1 or not destination[1]):
                    raise ValueError(f"{base_id}: invalid or duplicate physical pins/block in schematic unit {i}")
                placed.update(pins)
                raw_uid = str(row.get("id") or "").strip()
                suffix = f".{raw_uid.lstrip('.')}" if raw_uid else f".{i}"
                if suffix in seen_suffixes:
                    raise ValueError(f"{base_id}: duplicate schematic unit id '{suffix}'")
                seen_suffixes.add(suffix)
                unit_destinations[f"{base_id}{suffix}"] = destination
                row_preserve = bool(row.get("preserve_pin_order", preserve_pin_order))
                unit: dict[str, Any] = {
                    "id": suffix,
                    "name": str(row["name"]),
                    "pins": {pin: raw_pins_map.get(pin, "NC") for pin in pins},
                    "pinNames": {pin: truncate_mux_pin_name(names[pin]) for pin in pins},
                }
                if row_preserve:
                    unit["preservePinOrder"] = True
                    unit["pinOrder"] = list(pins)
                    if _js_object_key_order(pins) != pins:
                        runs = _split_js_monotonic_pin_runs(pins)
                        unit["groups"] = [
                            {"name": "", "pins": {pin: raw_pins_map.get(pin, "NC") for pin in run}}
                            for run in runs
                        ]
                elif row.get("power"):
                    unit["name"] = "POWER_GND"
                    groups: dict[str, dict[str, str]] = {}
                    for pin, net in unit["pins"].items():
                        group = "GND" if GND_PIN_NAME_RE.match(names[pin]) else ("VCAP" if "VCAP" in names[pin] else "POWER")
                        groups.setdefault(group, {})[pin] = net
                    unit["groups"] = [{"name": group, "pins": nets} for group, nets in groups.items()]
                units.append(unit)
            if placed != names.keys():
                raise ValueError(f"{base_id}: schematic units omit physical pins {sorted(names.keys() - placed)}")
            mu_entry: dict[str, Any] = {
                "id": base_id, "name": dp["name"], "value": dp["value"],
                "designator": sym.get("designator", "U"), "symbolName": sym.get("name", base_id),
                "pitch": 100, "halfW": 450, "footprint": dp["footprint"], "units": units,
            }
            for meta_k in (
                "lcsc", "supplier", "mpn", "deviceUuid", "libraryUuid", "deviceSource",
                "manufacturer", "description", "supplierFootprint", "footprintName",
                "pinoutSource", "liveSplitFromSysLib",
            ):
                if dp.get(meta_k) is not None:
                    mu_entry[meta_k] = dp[meta_k]
            out_parts.append(mu_entry)
            multi_unit_map[base_id] = [f"{base_id}{unit['id']}" for unit in units]
            continue

        pwr_pins: list[tuple[str, str]] = []
        ctrl_pins: list[tuple[str, str]] = []
        io_pins: list[tuple[str, str]] = []
        for pnum, pname in parsed_pins:
            net = raw_pins_map.get(pnum, "NC")
            if POWER_PIN_NAME_RE.match(pname) or (
                net and net.upper() != "NC" and POWER_PIN_NAME_RE.match(net)
            ):
                pwr_pins.append((pnum, pname))
            elif _CTRL_CLK_PIN_RE.search(pname):
                ctrl_pins.append((pnum, pname))
            else:
                io_pins.append((pnum, pname))

        sig_pins = sorted(io_pins, key=lambda item: _pin_sort_key(item[0], item[1])) + sorted(
            ctrl_pins, key=lambda item: _pin_sort_key(item[0], item[1])
        )
        if not sig_pins and not pwr_pins:
            out_parts.append(dp)
            continue

        # Sort power pins cleanly by net first so identical rails (`VDD3V3`, `VDDA`, `VCAP`, `GND`) sit in contiguous runs!
        pwr_pos = [x for x in pwr_pins if not GND_PIN_NAME_RE.match(x[1])]
        pwr_gnd = [x for x in pwr_pins if GND_PIN_NAME_RE.match(x[1])]
        pwr_sorted = sorted(
            pwr_pos,
            key=lambda x: (raw_pins_map.get(x[0], "ZZZ"), x[1], int(x[0]) if x[0].isdigit() else 9999),
        ) + sorted(
            pwr_gnd,
            key=lambda x: (raw_pins_map.get(x[0], "ZZZ"), x[1], int(x[0]) if x[0].isdigit() else 9999),
        )

        # Partition signal and power pins into compact <= 24-pin units (<= 12 pins/side -> clean landscape height
        # and ample power-flag / OPC escape clearance even on dense 41-pin QFNs like RTL8211FI!)
        max_per_unit = 24
        units_spec: list[dict[str, Any]] = []
        unit_ids: list[str] = []
        n_sig_units = 0
        if sig_pins:
            # When control/clock pins and high-speed/IO pins naturally form clean <=24-pin domains, keep them grouped.
            if ctrl_pins and io_pins and len(sig_pins) > max_per_unit and len(ctrl_pins) <= max_per_unit and len(io_pins) <= max_per_unit:
                sig_chunks: list[tuple[str, list[tuple[str, str]]]] = [
                    ("HS_COMM_IO", sorted(io_pins, key=lambda item: _pin_sort_key(item[0], item[1]))),
                    ("CLK_CFG_CTRL", sorted(ctrl_pins, key=lambda item: _pin_sort_key(item[0], item[1]))),
                ]
            else:
                n_s = max(1, math.ceil(len(sig_pins) / max_per_unit))
                chunk_sz = math.ceil(len(sig_pins) / n_s)
                sig_chunks = [
                    (
                        f"CORE_IO_{u_i + 1}" if n_s > 1 else "CORE_IO",
                        sig_pins[u_i * chunk_sz : (u_i + 1) * chunk_sz],
                    )
                    for u_i in range(n_s)
                    if sig_pins[u_i * chunk_sz : (u_i + 1) * chunk_sz]
                ]
            n_sig_units = len(sig_chunks)
            for u_name, sub in sig_chunks:
                uid_suffix = f".{len(units_spec) + 1}"
                unit_ids.append(f"{base_id}{uid_suffix}")
                units_spec.append(
                    {
                        "id": uid_suffix,
                        "name": u_name,
                        "pins": {pnum: raw_pins_map.get(pnum, "NC") for pnum, _ in sub},
                        "pinNames": {pnum: pname for pnum, pname in sub},
                    }
                )

        # Power & Ground Domain Unit(s) (<= 24 pins/unit, explicit `groups` so JS key order never interleaves rails!)
        if pwr_sorted:
            n_pwr_units = max(1, math.ceil(len(pwr_sorted) / max_per_unit))
            pwr_chunk_sz = math.ceil(len(pwr_sorted) / n_pwr_units)
            for p_i in range(n_pwr_units):
                p_sub = pwr_sorted[p_i * pwr_chunk_sz : (p_i + 1) * pwr_chunk_sz]
                if not p_sub:
                    continue
                pwr_suffix = f".{len(units_spec) + 1}"
                unit_ids.append(f"{base_id}{pwr_suffix}")
                pwr_groups_map: dict[str, dict[str, str]] = {}
                for pnum, pname in p_sub:
                    net_v = raw_pins_map.get(pnum, "NC")
                    if GND_PIN_NAME_RE.match(pname) or (net_v and GND_PIN_NAME_RE.match(net_v)):
                        gname = "GND"
                    elif "VCAP" in pname.upper() or "VDDCR" in pname.upper() or "VCAP" in net_v.upper():
                        gname = "VCAP"
                    elif "VDDA" in pname.upper() or "VREF" in pname.upper() or "VDDA" in net_v.upper():
                        gname = "ANALOG_PWR"
                    else:
                        gname = "POWER"
                    pwr_groups_map.setdefault(gname, {})[pnum] = net_v
                pwr_groups_list = [
                    {"name": gn, "pins": pwr_groups_map[gn]}
                    for gn in ("POWER", "ANALOG_PWR", "VCAP", "GND")
                    if gn in pwr_groups_map
                ]
                units_spec.append(
                    {
                        "id": pwr_suffix,
                        "name": "POWER_GND" if n_pwr_units == 1 else f"POWER_GND_{p_i + 1}",
                        "pins": {pnum: raw_pins_map.get(pnum, "NC") for pnum, _ in p_sub},
                        "pinNames": {pnum: pname for pnum, pname in p_sub},
                        "groups": pwr_groups_list,
                    }
                )

        mu_part: dict[str, Any] = {
            "id": base_id,
            "name": dp.get("name") or base_id,
            "value": dp.get("value") or dp.get("name") or base_id,
            "designator": sym.get("designator") or "U",
            "symbolName": sym.get("name") or f"SYM_{base_id}",
            "pitch": 100,
            "halfW": 500,
            "footprint": dp["footprint"],
            "pinoutSource": dp.get("pinoutSource") or "Verified Multi-Unit Datasheet Symbol",
            "units": units_spec,
        }
        for meta_k in (
            "lcsc", "supplier", "mpn", "deviceUuid", "libraryUuid", "deviceSource",
            "manufacturer", "description", "supplierFootprint", "footprintName",
            "liveSplitFromSysLib",
        ):
            if dp.get(meta_k) is not None:
                mu_part[meta_k] = dp[meta_k]
        out_parts.append(mu_part)
        multi_unit_map[base_id] = unit_ids
        # In Carbon A3 mode, give secondary signal units (`.2`, `.3`, ...) of >=3-unit auto-split MCUs
        # their own dedicated Carbon Bento sub-blocks on the same sheet so adjacent unit ports NEVER overlap!
        if split_extra_units_to_blocks and n_sig_units >= 2:
            owner_blk = next((b for b in norm_blocks if base_id in b["parts"]), None)
            if owner_blk is not None:
                o_sheet = int(owner_blk["sheet"])
                o_title = str(owner_blk["title"]).strip()
                for extra_uid in unit_ids[1:]:
                    unit_destinations[extra_uid] = (o_sheet, f"{o_title} ({extra_uid})")

    if not multi_unit_map:
        return design_parts, norm_blocks, {}

    updated_blocks: list[dict[str, Any]] = []
    for blk in norm_blocks:
        new_pids: list[str] = []
        for pid in blk["parts"]:
            if pid in multi_unit_map:
                new_pids.extend(uid for uid in multi_unit_map[pid] if uid not in unit_destinations)
            else:
                new_pids.append(pid)
        updated_blocks.append({**blk, "parts": new_pids})

    by_title = {(blk["sheet"], blk["title"]): blk for blk in updated_blocks}
    for uid, (sheet, title) in unit_destinations.items():
        block = by_title.get((sheet, title))
        if block is None:
            block = {"sheet": sheet, "title": title, "parts": []}
            by_title[sheet, title] = block
            updated_blocks.append(block)
        block["parts"].insert(0, uid)

    return out_parts, [block for block in updated_blocks if block["parts"]], multi_unit_map


def _expand_flat_parts(design_parts: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Return a flat `{sch_part_id: {id, base_id, symbol, pins, pin_count, is_two_pin, ref_prefix, max_pin_name_len}}` map."""
    out: dict[str, dict[str, Any]] = {}
    for dp in design_parts:
        if dp.get("units"):
            base = str(dp["id"])
            for u in dp["units"]:
                uid = f"{base}{u['id']}"
                pmap = {str(k): str(v) for k, v in (u.get("pins") or {}).items()}
                pnames = u.get("pinNames") or {}
                max_plen = max((len(truncate_mux_pin_name(str(v))) for v in pnames.values()), default=4)
                out[uid] = {
                    "id": uid,
                    "base_id": base,
                    "symbol": None,
                    "pins": pmap,
                    "pin_count": len(pmap),
                    "max_pin_name_len": max_plen,
                    "is_two_pin": False,
                    "is_power_unit": str(u.get("name") or "").upper() == "POWER_GND",
                    "preserve_pin_order": bool(u.get("preservePinOrder")),
                    "ref_prefix": re.match(r"^([A-Za-z]+)", base).group(1).upper() if re.match(r"^([A-Za-z]+)", base) else "U",
                    "value": str(dp.get("value") or dp.get("name") or ""),
                    "mpn": str(dp.get("name") or dp.get("ic") or ""),
                }
        else:
            pid = str(dp["id"])
            sym = dp.get("symbol")
            pmap = {str(k): str(v) for k, v in (dp.get("pins") or {}).items()}
            pref_m = re.match(r"^([A-Za-z]+)", pid)
            pref = pref_m.group(1).upper() if pref_m else "U"
            max_plen = 4
            if isinstance(sym, dict) and isinstance(sym.get("pins"), list):
                for sp in sym["pins"]:
                    if isinstance(sp, str) and ":" in sp:
                        max_plen = max(max_plen, len(truncate_mux_pin_name(sp.split(":")[1].strip())))
                    elif isinstance(sp, dict):
                        max_plen = max(max_plen, len(truncate_mux_pin_name(str(sp.get("name") or ""))))
            is_2p_str = isinstance(sym, str) and sym.upper() in TWO_PIN_SYMBOLS and len(pmap) == 2
            is_2p_dict = (
                isinstance(sym, dict)
                and not sym.get("raw")
                and len(pmap) == 2
                and pref in TWO_PIN_PASSIVE_PREFIXES
                and set(pmap.keys()) == {"1", "2"}
            )
            is_2p_client = (
                sym is None
                and bool(dp.get("ic") or dp.get("lcsc"))
                and len(pmap) == 2
                and pref in TWO_PIN_PASSIVE_PREFIXES
                and set(pmap.keys()) == {"1", "2"}
            )
            is_2p = is_2p_str or is_2p_dict or is_2p_client
            out[pid] = {
                "id": pid,
                "base_id": pid,
                "symbol": sym if isinstance(sym, str) else None,
                "pins": pmap,
                "pin_count": len(pmap),
                "max_pin_name_len": max_plen,
                "is_two_pin": is_2p,
                "is_power_unit": False,
                "ref_prefix": pref,
                "value": str(dp.get("value") or dp.get("name") or ""),
                "mpn": str(dp.get("name") or dp.get("ic") or ""),
            }
    return out


def _estimate_part_size(pinfo: dict[str, Any], rot: int, *, compact: bool = False) -> tuple[float, float]:
    """Conservative schematic symbol size `(w, h)` including pin tips and labels."""
    if pinfo["is_two_pin"]:
        if compact:
            return (38.0, 56.0) if rot in (90, 270) else (56.0, 36.0)
        if rot in (90, 270):
            return (60.0, 80.0)
        return (80.0, 50.0)
    pcnt = max(2, pinfo["pin_count"])
    per_side = math.ceil(pcnt / 2.0)
    plen = int(pinfo.get("max_pin_name_len") or 4)
    # Mirror `parts.js` `halfW = max(halfW, textW(pinName))` so long pin labels never crowd neighbors!
    dyn_w = round(2.0 * (max(45.0, plen * 5.6 + 10.0) + 22.0), 1)
    if pinfo.get("is_power_unit") or pinfo["base_id"] != pinfo["id"]:
        if compact:
            return (max(170.0, dyn_w), max(95.0, per_side * 12.0 + 48.0))
        w = max(200.0, dyn_w)
        h = max(120.0, per_side * 14.0 + 60.0)
    else:
        if compact:
            w = max(145.0, dyn_w) if pcnt >= 8 else (68.0 if pcnt <= 4 else max(86.0, dyn_w * 0.85))
            h = max(86.0, per_side * (13.0 if pcnt >= 8 else 22.0) + 42.0)
        else:
            w = max(170.0, dyn_w) if pcnt >= 8 else 115.0
            h = max(110.0, per_side * 30.0 + 70.0)
    return (w, h)


def _compact_block_on_paper(
    local: dict[str, tuple[float, float, int]], flat: dict[str, dict[str, Any]], paper: tuple[int, int],
    *, compact: bool = False,
) -> dict[str, tuple[float, float, int]]:
    """Fit an oversized block using balanced rows while preserving generous label spacing."""
    work_width = min(paper[0] - (220 if compact else 300), 820 if compact else paper[0] - 300)
    work_height = paper[1] - (220 if compact else 275)
    ids = sorted(local, key=lambda ref: (round(-local[ref][1] / 120), local[ref][0], ref))
    sizes = {ref: _estimate_part_size(flat[ref], local[ref][2], compact=compact) for ref in ids}
    h_gap = 75 if compact else 85
    v_gap = 55 if compact else 65
    for width in (work_width, work_width - 120, work_width - 240):
        rows: list[list[str]] = [[]]
        used = 0.0
        for ref in ids:
            take = sizes[ref][0] + h_gap
            if rows[-1] and used + take > width:
                rows.append([])
                used = 0.0
            rows[-1].append(ref)
            used += take
        heights = [max(sizes[ref][1] for ref in row) + v_gap for row in rows]
        if sum(heights) > work_height:
            continue
        out: dict[str, tuple[float, float, int]] = {}
        y = 0.0
        for row, height in zip(rows, heights, strict=True):
            x = 0.0
            for ref in row:
                w, _ = sizes[ref]
                out[ref] = (_snap10(x + w / 2), _snap10(y - height / 2), local[ref][2])
                x += w + h_gap
            y -= height
        return out
    return local


def plan_landscape_bento_placements(
    design_parts: list[dict[str, Any]],
    norm_blocks: list[dict[str, Any]],
    *,
    is_power_up_fn: Any,
    is_gnd_down_fn: Any,
    buck_blocks: dict[int, tuple[dict, dict]] | None = None,
    carbon_blocks: dict[int, tuple[dict, dict]] | None = None,
    paper_limit: tuple[int, int] | None = None,
    forced_rotations: dict[str, int] | None = None,
    block_placements: dict[str, list[int]] | None = None,
    compact_sections: bool = False,
) -> tuple[dict[str, list[float]], dict[str, Any]]:
    """Pass 1: Datasheet-grade role orientation, intra-block topological sub-layout & landscape Bento packing.

    Returns `(sch_place, plan_meta)` where `sch_place[pid] = [x, y, rot]` on a clean `10 mil` grid.
    """
    flat = _expand_flat_parts(design_parts)
    forced = forced_rotations or {}
    if forced.keys() - flat.keys() or any(type(value) is not int or value not in (0, 90, 180, 270) for value in forced.values()):
        raise ValueError("schematic_rotations requires known schematic references and cardinal angles")
    part_to_block: dict[str, int] = {}
    for b_idx, blk in enumerate(norm_blocks):
        for pid in blk["parts"]:
            part_to_block[pid] = b_idx

    # Identify global net membership across sheets/blocks
    net_blocks: dict[str, set[int]] = {}
    for pid, pinfo in flat.items():
        bi = part_to_block.get(pid, -1)
        for net in pinfo["pins"].values():
            if net and net.upper() != "NC":
                net_blocks.setdefault(net, set()).add(bi)

    # First lay out each block in local coordinates `(lx, ly, rot)`, then pack blocks into landscape sheets!
    local_layouts: dict[int, dict[str, tuple[float, float, int]]] = {}
    block_boxes: dict[int, tuple[float, float]] = {}  # (w, h)
    vertical_shunts_total = 0
    decoupling_combs_total = 0
    crystal_groups_total = 0

    for b_idx, blk in enumerate(norm_blocks):
        pids = [pid for pid in blk["parts"] if pid in flat]
        if not pids:
            local_layouts[b_idx] = {}
            block_boxes[b_idx] = (240.0, 180.0)
            continue

        # Block-local net -> list of part IDs
        blk_net_parts: dict[str, list[str]] = {}
        for pid in pids:
            for net in flat[pid]["pins"].values():
                if net and net.upper() != "NC":
                    blk_net_parts.setdefault(net, []).append(pid)

        # 1. Classify 2-pin passives by datasheet electrical role
        role_of: dict[str, str] = {}
        rot_of: dict[str, int] = {}
        decoupling_by_rail: dict[str, list[str]] = {}
        shunt_gnd_by_net: dict[str, list[str]] = {}
        pullup_by_net: dict[str, list[str]] = {}
        series_passives: list[str] = []
        anchors: list[str] = []

        for pid in pids:
            pinfo = flat[pid]
            if not pinfo["is_two_pin"]:
                role_of[pid] = "anchor"
                rot_of[pid] = 0
                anchors.append(pid)
                continue

            p1 = pinfo["pins"].get("1", "NC")
            p2 = pinfo["pins"].get("2", "NC")
            p1_gnd = is_gnd_down_fn(p1) or bool(RETURN_COMMON_NET_RE.search(p1))
            p2_gnd = is_gnd_down_fn(p2) or bool(RETURN_COMMON_NET_RE.search(p2))
            p1_pwr = is_power_up_fn(p1)
            p2_pwr = is_power_up_fn(p2)
            pref = pinfo["ref_prefix"]

            if p1_gnd != p2_gnd:
                other = p2 if p1_gnd else p1
                # Pin pointing to GND goes DOWN (-Y): rot=270 puts pin1 UP / pin2 DOWN; rot=90 puts pin2 UP / pin1 DOWN
                rot_v = 270 if p2_gnd else 90
                rot_of[pid] = rot_v
                vertical_shunts_total += 1
                if is_power_up_fn(other) and pref in {"C", "D", "RV", "TVS"}:
                    role_of[pid] = "decoupling"
                    decoupling_by_rail.setdefault(other, []).append(pid)
                else:
                    role_of[pid] = "shunt_gnd"
                    shunt_gnd_by_net.setdefault(other, []).append(pid)
            elif (p1_pwr != p2_pwr) and pref not in {"F", "L", "FB", "D"}:
                other = p2 if p1_pwr else p1
                # Power pin UP (+Y), signal pin DOWN (-Y)
                rot_v = 270 if p1_pwr else 90
                rot_of[pid] = rot_v
                vertical_shunts_total += 1
                role_of[pid] = "pullup_pwr"
                pullup_by_net.setdefault(other, []).append(pid)
            else:
                role_of[pid] = "series"
                rot_of[pid] = 0
                series_passives.append(pid)

        rot_of.update({ref: forced[ref] for ref in pids if ref in forced})
        placed_local: dict[str, tuple[float, float, int]] = {}
        assigned: set[str] = set()

        # We build neat horizontal "lanes" stacked vertically (lane_y grows downward from 0, normalized at end)
        cur_lane_top = 0.0

        def _commit_lane(
            items: dict[str, tuple[float, float, int]],
            gap_below: float = 90.0,
            _placed: dict[str, tuple[float, float, int]] = placed_local,
            _assigned: set[str] = assigned,
        ) -> None:
            nonlocal cur_lane_top
            if not items:
                return
            ys_min = []
            ys_max = []
            for k_id, (_ix, iy, irot) in items.items():
                _iw, ih = _estimate_part_size(flat[k_id], irot, compact=compact_sections)
                ys_min.append(iy - ih / 2.0)
                ys_max.append(iy + ih / 2.0)
            lane_h = max(ys_max) - min(ys_min)
            shift_y = cur_lane_top - max(ys_max)
            for k_id, (ix, iy, irot) in items.items():
                _placed[k_id] = (_snap10(ix), _snap10(iy + shift_y), irot)
                _assigned.add(k_id)
            cur_lane_top -= lane_h + (max(45.0, gap_below * 0.52) if compact_sections else gap_below)

        # 2. Pattern A: Crystal + Paired Load Capacitor Sandwiches (matches PDF Page 2 & Page 6!)
        for pid in list(anchors):
            if pid in assigned or not flat[pid]["ref_prefix"].startswith(("X", "Y")):
                continue
            x_nets = [
                n for n in flat[pid]["pins"].values()
                if n and n.upper() != "NC" and not is_gnd_down_fn(n) and not is_power_up_fn(n)
            ]
            load_caps: list[str] = []
            for xn in x_nets:
                for c_id in shunt_gnd_by_net.get(xn, []):
                    if c_id not in assigned and flat[c_id]["ref_prefix"] == "C":
                        load_caps.append(c_id)
            if len(load_caps) >= 2:
                crystal_groups_total += 1
                cy_x = 65.0 if compact_sections else 90.0
                lane: dict[str, tuple[float, float, int]] = {
                    pid: (160.0, cy_x, rot_of[pid]),
                    load_caps[0]: (90.0, -20.0, rot_of[load_caps[0]]),
                    load_caps[1]: (230.0, -20.0, rot_of[load_caps[1]]),
                }
                _commit_lane(lane, gap_below=75.0 if compact_sections else 100.0)

        # 2b. Pattern A2: 1-pin / zero-signal mechanical parts (`TP*`, `MARK*`, `MH*`) in a compact horizontal row
        #     (matches `M3机械安装定位孔` horizontal row on Page 1 of golden schematic!)
        mech_1pin = [
            p for p in anchors
            if p not in assigned
            and (
                flat[p]["pin_count"] <= 1
                or flat[p]["ref_prefix"] in {"TP", "MARK", "MH", "HOLE", "FID"}
            )
        ]
        if len(mech_1pin) >= 2:
            mech_lane: dict[str, tuple[float, float, int]] = {}
            max_m_cols = 6
            for idx_m, m_id in enumerate(mech_1pin):
                rm, cm = divmod(idx_m, max_m_cols)
                mech_lane[m_id] = (120.0 + cm * 140.0, -rm * 130.0, 0)
            _commit_lane(mech_lane, gap_below=85.0)

        # 3. Pattern B: Main Signal-Flow Spine (Topological Left -> Center -> Right Columns!)
        rem_spine = [p for p in (anchors + series_passives) if p not in assigned]
        if rem_spine:
            # Determine topological rank of each spine part inside this block
            def _is_output_anchor(p: str) -> bool:
                pref = flat[p]["ref_prefix"]
                nets_u = " ".join(flat[p]["pins"].values()).upper()
                if pref in {"CN", "J", "TB", "RJ"}:
                    return any(k in nets_u for k in (
                        "OUT", "RELAY", "AC_", "ANT", "LOAD", "CANH", "CANL", "CAN_H", "CAN_L",
                        "485_A", "485_B", "BUS_A", "BUS_B", "ETH_T", "DO_", "VALVE",
                        "SPK", "SPEAKER", "BUZZ", "MOTOR", "FAN",
                    ))
                if pref == "F":
                    return any(k in nets_u for k in ("OUT", "VALVE", "DO_", "PRE_FUSE", "LOAD"))
                return pref == "RLY"

            def _is_input_anchor(p: str, _spine: list[str] = rem_spine) -> bool:
                if _is_output_anchor(p):
                    return False
                pref = flat[p]["ref_prefix"]
                nets_u = " ".join(flat[p]["pins"].values()).upper()
                if pref in {"CN", "J", "TB", "USB", "RJ", "SIM"}:
                    return True
                if pref == "F":
                    return any(k in nets_u for k in ("RAW", "IN", "24V_IN", "VBUS")) and "DO_" not in nets_u
                if any(k in nets_u for k in ("_CMD", "_EN", "MCU_OUTPUT", "MCU_DO", "MCU_RLY", "MCU_RELAY", "MCU_CAN", "MCU_RS485", "MCU_TX")):
                    return pref in {"R", "U", "Q"} and any(_is_output_anchor(q) for q in _spine)
                return False

            # Build block-internal adjacency among spine parts (exclude power, GND, and isolated common/return rails!)
            adj: dict[str, set[str]] = {p: set() for p in rem_spine}
            for net, plist in blk_net_parts.items():
                if is_gnd_down_fn(net) or is_power_up_fn(net) or RETURN_COMMON_NET_RE.search(net):
                    continue
                sp_in = [x for x in plist if x in adj]
                for a in sp_in:
                    for b in sp_in:
                        if a != b:
                            adj[a].add(b)

            # Connected-component BFS layering so independent subcircuits inside one block (e.g., multiple
            # ESD chips + their own AC-coupling caps) each orient left->right inline instead of piling into column 0!
            rank: dict[str, int] = {}
            visited_cc: set[str] = set()
            comp_groups: list[list[str]] = []
            for p_start in rem_spine:
                if p_start in visited_cc:
                    continue
                q_cc = [p_start]
                visited_cc.add(p_start)
                grp_cc: list[str] = []
                while q_cc:
                    cur_c = q_cc.pop(0)
                    grp_cc.append(cur_c)
                    for nxt_c in sorted(adj.get(cur_c, ())):
                        if nxt_c not in visited_cc:
                            visited_cc.add(nxt_c)
                            q_cc.append(nxt_c)
                comp_groups.append([x for x in rem_spine if x in grp_cc])

            for grp_cc in comp_groups:
                cc_seeds = [p for p in grp_cc if _is_input_anchor(p)]
                if not cc_seeds:
                    non_out_cc = [p for p in grp_cc if not _is_output_anchor(p)] or grp_cc
                    # Prefer series passives (AC-coupling caps / series resistors) before ESD/IC anchors so
                    # signal flows cleanly left-to-right (`C190/C191 -> D12`)!
                    series_in_cc = [p for p in non_out_cc if role_of.get(p) == "series"]
                    if series_in_cc and any(flat[p]["ref_prefix"] in {"D", "U", "Q"} for p in non_out_cc):
                        cc_seeds = series_in_cc
                    else:
                        cc_seeds = [p for p in non_out_cc if flat[p]["ref_prefix"] in {"U", "F", "L", "D"}][:1] or [non_out_cc[0]]
                q_bfs = list(cc_seeds)
                for s in cc_seeds:
                    rank[s] = 0
                while q_bfs:
                    cur = q_bfs.pop(0)
                    for nxt in sorted(adj.get(cur, ())):
                        if nxt not in rank:
                            rank[nxt] = rank[cur] + 1
                            q_bfs.append(nxt)
            max_r = max(rank.values(), default=0)
            for p in rem_spine:
                if p not in rank:
                    rank[p] = (max_r + 1) if flat[p].get("is_power_unit") else (1 if flat[p]["ref_prefix"] in {"U", "Q"} else 0)
            # Spread Multi-Unit siblings (`U8.1`, `U8.2`, `U8.3`, `U8.4`) horizontally side-by-side
            # (matching `U3.1/U3.2/U3.3` on Page 2 & `U17.1~U17.4` on Page 5 of golden schematic!)
            mu_groups: dict[str, list[str]] = {}
            for p in rem_spine:
                if flat[p]["base_id"] != p:
                    mu_groups.setdefault(flat[p]["base_id"], []).append(p)
            for _base, units_in_blk in mu_groups.items():
                if len(units_in_blk) >= 2:
                    units_in_blk.sort(key=lambda u: (flat[u].get("is_power_unit", False), u))
                    base_r = min(rank[u] for u in units_in_blk)
                    for u_idx, u_id in enumerate(units_in_blk):
                        rank[u_id] = base_r + u_idx

            # Push explicit output connectors/relays to the rightmost column
            max_r = max(rank.values(), default=0)
            for p in rem_spine:
                if _is_output_anchor(p) and len(rem_spine) > 1:
                    rank[p] = max(rank[p], max_r + (0 if rank[p] == max_r else 1))

            # Orient horizontal series passives so lower-rank net sits on pin 1 (LEFT) and higher-rank on pin 2 (RIGHT)
            for p in rem_spine:
                if role_of.get(p) == "series" and p not in forced:
                    n1 = flat[p]["pins"].get("1", "")
                    n2 = flat[p]["pins"].get("2", "")
                    r1_peers = [rank[q] for q in blk_net_parts.get(n1, []) if q in rank and q != p]
                    r2_peers = [rank[q] for q in blk_net_parts.get(n2, []) if q in rank and q != p]
                    if r1_peers and r2_peers and min(r1_peers) > min(r2_peers):
                        rot_of[p] = 180

            # Group spine parts by rank column
            cols_map: dict[int, list[str]] = {}
            for p in rem_spine:
                cols_map.setdefault(rank[p], []).append(p)

            # Lay out columns left-to-right; attach inline pull-ups ABOVE and shunt-GNDs BELOW each spine part,
            # tracking orientation-aware occupied boxes so mixed 0/90/180/270 passives never overlap (`C214/C215`)!
            cur_x = 120.0
            spine_lane: dict[str, tuple[float, float, int]] = {}
            occupied_spine: list[tuple[float, float, float, float]] = []

            def _box_for_slot(
                sx: float,
                sy: float,
                part_id: str,
                part_rot: int,
                *,
                pad_x: float = 8.0,
                pad_y: float = 8.0,
            ) -> tuple[float, float, float, float]:
                sw, sh = _estimate_part_size(flat[part_id], part_rot, compact=compact_sections)
                return (sx - sw / 2.0 - pad_x, sy - sh / 2.0 - pad_y, sx + sw / 2.0 + pad_x, sy + sh / 2.0 + pad_y)

            def _boxes_overlap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
                return min(a[2], b[2]) > max(a[0], b[0]) + 0.5 and min(a[3], b[3]) > max(a[1], b[1]) + 0.5

            def _claim_spine_slot(
                base_x: float,
                base_y: float,
                part_id: str,
                part_rot: int,
                *,
                step_x: float,
                step_y: float,
                y_dir: float,
                occ_list: list[tuple[float, float, float, float]] = occupied_spine,
            ) -> tuple[float, float]:
                bx0 = _snap10(base_x)
                by0 = _snap10(base_y)
                for row_try in range(6):
                    cy_try = _snap10(by0 + y_dir * row_try * step_y)
                    for dx_mult in (0, 1, -1, 2, -2, 3, -3, 4, -4, 5, -5):
                        cx_try = _snap10(bx0 + dx_mult * step_x)
                        cand = _box_for_slot(cx_try, cy_try, part_id, part_rot)
                        if not any(_boxes_overlap(cand, occ) for occ in occ_list):
                            occ_list.append(cand)
                            return (cx_try, cy_try)
                cand_fb = _box_for_slot(bx0, by0, part_id, part_rot)
                occ_list.append(cand_fb)
                return (bx0, by0)

            sorted_r_keys = sorted(cols_map)
            for col_i, r_key in enumerate(sorted_r_keys):
                col_parts = list(cols_map[r_key])
                col_w = 0.0
                for p in col_parts:
                    pw, _ph = _estimate_part_size(flat[p], rot_of[p], compact=compact_sections)
                    col_w = max(col_w, pw)
                # Give multi-pin ICs clean horizontal port clearance; widen between adjacent ICs or multi-unit siblings
                has_large_ic = any(flat[p]["pin_count"] >= 8 for p in col_parts)
                next_col_parts = cols_map[sorted_r_keys[col_i + 1]] if col_i + 1 < len(sorted_r_keys) else []
                next_has_ic = any(flat[p]["pin_count"] >= 6 for p in next_col_parts)
                # Order 2-pin series passives (e.g. C190/C191 before ESD5304D D12) to match the vertical pin order
                # (descending numeric pin index on left edge = top-to-bottom in EasyEDA parts.js!) of the next IC
                # so parallel differential/series pairs run straight horizontally with ZERO X-crossings!
                next_ics = [np for np in next_col_parts if flat[np]["pin_count"] >= 5]
                if len(col_parts) >= 2 and len(next_ics) == 1 and all(flat[p]["pin_count"] == 2 for p in col_parts):
                    ic_pins_map = flat[next_ics[0]]["pins"] or {}
                    net_to_pin_idx: dict[str, int] = {}
                    for pk_ic, pn_ic in ic_pins_map.items():
                        pnu = str(pn_ic or "").strip().upper()
                        if pnu and pnu != "NC" and not is_gnd_down_fn(pnu) and not is_power_up_fn(pnu):
                            pk_num = int(pk_ic) if str(pk_ic).isdigit() else 0
                            net_to_pin_idx[pnu] = max(net_to_pin_idx.get(pnu, 0), pk_num)

                    def _passive_ic_y_rank(pref: str, _n2p: dict[str, int] = net_to_pin_idx) -> tuple[int, str]:
                        matched = [_n2p[str(v).strip().upper()] for v in (flat[pref]["pins"] or {}).values() if str(v).strip().upper() in _n2p]
                        return (-max(matched) if matched else 0, pref)

                    if any(_passive_ic_y_rank(p)[0] != 0 for p in col_parts):
                        col_parts.sort(key=_passive_ic_y_rank)
                mu_sibling_pair = bool(
                    {flat[p]["base_id"] for p in col_parts if flat[p]["base_id"] != p}
                    & {flat[p]["base_id"] for p in next_col_parts if flat[p]["base_id"] != p}
                )
                pad_x = 260.0 if has_large_ic else 130.0
                if compact_sections:
                    if mu_sibling_pair:
                        pad_x = 240.0
                    elif has_large_ic and next_has_ic:
                        pad_x = 165.0
                    elif has_large_ic or next_has_ic:
                        pad_x = 140.0
                    else:
                        pad_x = 48.0 if col_w <= 70.0 else 54.0
                col_cx = cur_x + col_w / 2.0

                col_y = 0.0
                for p_idx_col, p in enumerate(col_parts):
                    pw, ph = _estimate_part_size(flat[p], rot_of[p], compact=compact_sections)
                    # Find pull-ups and shunts uniquely touching this part's local signal nets
                    p_sig_nets = [
                        n for n in flat[p]["pins"].values()
                        if n and n.upper() != "NC" and not is_gnd_down_fn(n) and not is_power_up_fn(n)
                        and not RETURN_COMMON_NET_RE.search(n)
                    ]
                    local_pullups: list[str] = []
                    local_shunts: list[str] = []
                    for sn in p_sig_nets:
                        for pu in pullup_by_net.get(sn, []):
                            if pu not in assigned and pu not in spine_lane and pu not in local_pullups:
                                local_pullups.append(pu)
                        for sh in shunt_gnd_by_net.get(sn, []):
                            if sh not in assigned and sh not in spine_lane and sh not in local_shunts:
                                local_shunts.append(sh)

                    # In compact Carbon mode keep the primary row-0 spine on a straight horizontal centerline (y=0)
                    # so pull-ups hang UP cleanly without stair-stepping the main signal line downward!
                    if compact_sections and p_idx_col == 0:
                        p_cy = 0.0
                    else:
                        if local_pullups:
                            col_y -= 90.0
                        p_cy = col_y - ph / 2.0
                    spine_lane[p] = (col_cx, p_cy, rot_of[p])
                    occupied_spine.append(_box_for_slot(col_cx, p_cy, p, rot_of[p], pad_x=6.0, pad_y=6.0))

                    pu_step = 95.0 if compact_sections else 110.0
                    pu_off_y = 65.0 if compact_sections else 85.0
                    # Place attached pull-ups neatly ABOVE `p` without overlapping adjacent columns or mixed orientations
                    for k_u, pu in enumerate(local_pullups[:6]):
                        ox = (k_u - (min(len(local_pullups), 6) - 1) / 2.0) * pu_step
                        pu_w, pu_h = _estimate_part_size(flat[pu], rot_of[pu], compact=compact_sections)
                        sx_u, sy_u = _claim_spine_slot(
                            col_cx + ox,
                            p_cy + ph / 2.0 + max(pu_off_y, pu_h / 2.0 + 30.0),
                            pu,
                            rot_of[pu],
                            step_x=max(70.0, _snap10(pu_w + 25.0)),
                            step_y=max(70.0, _snap10(pu_h + 25.0)),
                            y_dir=1.0,
                        )
                        spine_lane[pu] = (sx_u, sy_u, rot_of[pu])

                    # Place attached shunt-to-GND passives neatly BELOW `p` without overlapping adjacent columns or mixed orientations
                    shunt_extra_h = 0.0
                    for k_s, sh in enumerate(local_shunts[:6]):
                        ox = (k_s - (min(len(local_shunts), 6) - 1) / 2.0) * pu_step
                        sh_w, sh_h = _estimate_part_size(flat[sh], rot_of[sh], compact=compact_sections)
                        sx_s, sy_s = _claim_spine_slot(
                            col_cx + ox,
                            p_cy - ph / 2.0 - max(pu_off_y, sh_h / 2.0 + 30.0),
                            sh,
                            rot_of[sh],
                            step_x=max(70.0, _snap10(sh_w + 25.0)),
                            step_y=max(70.0, _snap10(sh_h + 25.0)),
                            y_dir=-1.0,
                        )
                        spine_lane[sh] = (sx_s, sy_s, rot_of[sh])
                        shunt_extra_h = max(shunt_extra_h, (p_cy - ph / 2.0) - (sy_s - sh_h / 2.0) + 25.0)

                    pad_y = 110.0 if flat[p]["pin_count"] >= 8 else 80.0
                    col_y = p_cy - ph / 2.0 - shunt_extra_h - (pad_y * 0.55 if compact_sections else pad_y)

                cur_x += col_w + pad_x

            _commit_lane(spine_lane, gap_below=95.0)

        # 4. Pattern C: Power-Rail Decoupling Combs (crisp horizontal capacitor rows, matching PDF Pages 1/2/6/7!)
        if compact_sections:
            # Pack multi-rail decoupling banks side-by-side on horizontal rows with clean inter-rail gap
            # so LDOs, isolators, and transceivers stay landscape instead of tall skinny vertical strips.
            comb_lane: dict[str, tuple[float, float, int]] = {}
            cur_cx = 120.0
            cur_ry = 0.0
            caps_in_row = 0
            max_per_row = 6
            multi_rail = len([lst for lst in decoupling_by_rail.values() if any(c not in assigned for c in lst)]) >= 2
            comb_dx = 60.0
            rail_gap = 75.0
            comb_dy = 135.0
            for _rail, cap_list in sorted(decoupling_by_rail.items()):
                rem_caps = [c for c in cap_list if c not in assigned]
                if not rem_caps:
                    continue
                decoupling_combs_total += 1
                if caps_in_row > 0 and (multi_rail or caps_in_row + len(rem_caps) > max_per_row):
                    cur_cx = 120.0
                    cur_ry -= comb_dy
                    caps_in_row = 0
                elif caps_in_row > 0:
                    cur_cx += rail_gap - comb_dx
                for cid in rem_caps:
                    if caps_in_row >= max_per_row:
                        cur_cx = 120.0
                        cur_ry -= comb_dy
                        caps_in_row = 0
                    comb_lane[cid] = (cur_cx, cur_ry, rot_of[cid])
                    cur_cx += comb_dx
                    caps_in_row += 1
            if comb_lane:
                _commit_lane(comb_lane, gap_below=90.0)
        else:
            for _rail, cap_list in sorted(decoupling_by_rail.items()):
                rem_caps = [c for c in cap_list if c not in assigned]
                if not rem_caps:
                    continue
                decoupling_combs_total += 1
                comb_lane = {}
                max_per_row = 8
                for idx_c, cid in enumerate(rem_caps):
                    row_i, col_i = divmod(idx_c, max_per_row)
                    comb_lane[cid] = (120.0 + col_i * 80.0, -row_i * 150.0, rot_of[cid])
                _commit_lane(comb_lane, gap_below=90.0)

        # 5. Pattern D: Any remaining standalone pull-ups / dividers / shunts (wrapped cleanly with net-width pitch!)
        rem_pullups = [p for lst in pullup_by_net.values() for p in lst if p not in assigned]
        rem_shunts = [p for lst in shunt_gnd_by_net.values() for p in lst if p not in assigned]
        if rem_pullups or rem_shunts:
            # First detect vertical voltage dividers (`R_top` sharing net with `R_bot/C_bot`)
            div_lane: dict[str, tuple[float, float, int]] = {}
            shunt_set = set(rem_shunts)
            div_top_y = 45.0 if compact_sections else 60.0
            div_bot_y = -40.0 if compact_sections else -50.0
            cols_items: list[tuple[str, str | None, str]] = []
            seen_d: set[str] = set()
            for pu in list(rem_pullups):
                if pu in assigned or pu in seen_d:
                    continue
                pu_sig = next(
                    (n for n in flat[pu]["pins"].values() if n and not is_power_up_fn(n) and not is_gnd_down_fn(n)),
                    "",
                )
                mate = next(
                    (sh for sh in shunt_gnd_by_net.get(pu_sig or "", []) if sh in shunt_set and sh not in seen_d),
                    None,
                )
                seen_d.add(pu)
                if mate:
                    seen_d.add(mate)
                cols_items.append((pu, mate, str(pu_sig or "")))
            for sh in rem_shunts:
                if sh not in assigned and sh not in seen_d:
                    sh_sig = next(
                        (n for n in flat[sh]["pins"].values() if n and not is_power_up_fn(n) and not is_gnd_down_fn(n)),
                        "",
                    )
                    seen_d.add(sh)
                    cols_items.append((sh, None, str(sh_sig or "")))

            max_sig_len = max((len(sig) for _, _, sig in cols_items), default=8)
            col_step = (
                max(105.0, min(160.0, round((max_sig_len * 6.8 + 45.0) / 10.0) * 10.0))
                if compact_sections
                else max(110.0, min(165.0, round((max_sig_len * 6.8 + 50.0) / 10.0) * 10.0))
            )
            max_per_row = 4 if (compact_sections and len(cols_items) >= 5) else 5
            has_divider_pair = any(m is not None for _, m, _ in cols_items)
            row_step = 185.0 if has_divider_pair else 135.0
            for idx_it, (first_p, mate_p, _sig) in enumerate(cols_items):
                row_i, col_i = divmod(idx_it, max_per_row)
                cx_i = 120.0 + col_i * col_step
                cy_base = -row_i * row_step
                if mate_p:
                    div_lane[first_p] = (cx_i, cy_base + div_top_y, rot_of[first_p])
                    div_lane[mate_p] = (cx_i, cy_base + div_bot_y, rot_of[mate_p])
                else:
                    div_lane[first_p] = (cx_i, cy_base, rot_of[first_p])
            _commit_lane(div_lane, gap_below=85.0)

        blk_custom_layout = blk.get("layout") or blk.get("local_layout")
        if isinstance(blk_custom_layout, dict) and blk_custom_layout:
            missing_custom = [pid for pid in pids if pid not in blk_custom_layout]
            if missing_custom:
                raise ValueError(
                    f"Block '{blk['title']}' custom `layout` must specify [x, y, rot] for all parts (missing: {missing_custom})"
                )
            placed_local = {}
            for pid in pids:
                pos_c = blk_custom_layout[pid]
                if not isinstance(pos_c, (list, tuple)) or len(pos_c) != 3:
                    raise ValueError(f"Block '{blk['title']}' layout['{pid}'] must be [x, y, rotation]")
                rot_c = int(pos_c[2]) % 360
                if rot_c not in (0, 90, 180, 270):
                    raise ValueError(f"Block '{blk['title']}' layout['{pid}'] rotation must be 0/90/180/270")
                placed_local[pid] = (_snap10(float(pos_c[0])), _snap10(float(pos_c[1])), rot_c)
        elif block_placements and any(pid in block_placements for pid in pids):
            if not all(pid in block_placements for pid in pids):
                raise ValueError(f"Manual placement must cover all symbols in {blk['title']}")
            placed_local = {pid: tuple(block_placements[pid]) for pid in pids}
        elif buck_blocks is not None and not any(pid in forced for pid in pids) and (buck := buck_block_layout({pid: flat[pid] for pid in pids})):
            placed_local, _ = buck
            buck_blocks[b_idx] = buck
        elif carbon_blocks is not None and not any(pid in forced for pid in pids) and (carbon := carbon_block_layout({pid: flat[pid] for pid in pids})):
            placed_local, _ = carbon
            carbon_blocks[b_idx] = carbon
        elif paper_limit and len(placed_local) > 2:
            checks = [(lx, ly, *_estimate_part_size(flat[pid], rot, compact=compact_sections)) for pid, (lx, ly, rot) in placed_local.items()]
            width = max(x + w / 2 for x, _, w, _ in checks) - min(x - w / 2 for x, _, w, _ in checks)
            height = max(y + h / 2 for _, y, _, h in checks) - min(y - h / 2 for _, y, _, h in checks)
            if width > paper_limit[0] - 280 or height > paper_limit[1] - 320:
                placed_local = _compact_block_on_paper(placed_local, flat, paper_limit, compact=compact_sections)

        # Orientation-aware de-overlap guard for auto-laid-out blocks (prevents mixed-orientation passive collisions)
        is_fixed_layout = bool(
            (isinstance(blk_custom_layout, dict) and blk_custom_layout)
            or (block_placements and any(pid in block_placements for pid in pids))
            or (buck_blocks is not None and b_idx in buck_blocks)
            or (carbon_blocks is not None and b_idx in carbon_blocks)
        )
        if not is_fixed_layout and len(placed_local) >= 2:
            settled_boxes: list[tuple[float, float, float, float]] = []
            # Keep multi-pin anchors settled first so passives shift cleanly around them
            ordered_ids = sorted(
                placed_local.keys(),
                key=lambda rid: (flat[rid]["is_two_pin"], -placed_local[rid][1], placed_local[rid][0], rid),
            )
            for rid in ordered_ids:
                rx, ry, rrot = placed_local[rid]
                rw, rh = _estimate_part_size(flat[rid], rrot, compact=compact_sections)
                pad_m = 6.0 if compact_sections else 10.0

                def _rbox(cx_v: float, cy_v: float, _w: float = rw, _h: float = rh, _p: float = pad_m) -> tuple[float, float, float, float]:
                    return (cx_v - _w / 2.0 - _p, cy_v - _h / 2.0 - _p, cx_v + _w / 2.0 + _p, cy_v + _h / 2.0 + _p)

                cur_box = _rbox(rx, ry)
                if any(min(cur_box[2], ob[2]) > max(cur_box[0], ob[0]) + 0.5 and min(cur_box[3], ob[3]) > max(cur_box[1], ob[1]) + 0.5 for ob in settled_boxes):
                    step_x_d = max(50.0, _snap10(rw + 20.0))
                    step_y_d = max(50.0, _snap10(rh + 20.0))
                    found_free = False
                    for ring in range(1, 8):
                        for dym in (0, -ring, ring):
                            for dxm in (ring, -ring, 0, ring + 1, -(ring + 1)):
                                if dxm == 0 and dym == 0:
                                    continue
                                nx = _snap10(rx + dxm * step_x_d)
                                ny = _snap10(ry + dym * step_y_d)
                                nb = _rbox(nx, ny)
                                if not any(min(nb[2], ob[2]) > max(nb[0], ob[0]) + 0.5 and min(nb[3], ob[3]) > max(nb[1], ob[1]) + 0.5 for ob in settled_boxes):
                                    placed_local[rid] = (nx, ny, rrot)
                                    cur_box = nb
                                    found_free = True
                                    break
                            if found_free:
                                break
                        if found_free:
                            break
                settled_boxes.append(cur_box)

        # Normalize local coordinates so block origin starts cleanly at `(0, 0)` -> `(bw, bh)`
        if placed_local:
            xs0, ys0, xs1, ys1 = [], [], [], []
            for k_id, (lx, ly, lrot) in placed_local.items():
                kw, kh = _estimate_part_size(flat[k_id], lrot, compact=compact_sections)
                if compact_sections:
                    extra_x = 55.0 if flat[k_id]["pin_count"] >= 4 else 24.0
                    extra_y_lo, extra_y_hi = 30.0, 38.0
                else:
                    extra_x = 120.0 if flat[k_id]["pin_count"] >= 4 else 45.0
                    extra_y_lo, extra_y_hi = 55.0, 65.0
                xs0.append(lx - kw / 2.0 - extra_x)
                xs1.append(lx + kw / 2.0 + extra_x)
                ys0.append(ly - kh / 2.0 - extra_y_lo)
                ys1.append(ly + kh / 2.0 + extra_y_hi)
            min_lx, min_ly = min(xs0), min(ys0)
            max_lx, max_ly = max(xs1), max(ys1)
            norm_local = {
                k_id: (_snap10(lx - min_lx), _snap10(ly - min_ly), lrot)
                for k_id, (lx, ly, lrot) in placed_local.items()
            }
            local_layouts[b_idx] = norm_local
            title_min_w = _snap10(_estimate_title_text_width(str(blk.get("title") or ""), compact=compact_sections) + 30.0)
            min_bw = max(180.0 if compact_sections else 260.0, title_min_w)
            min_bh = 130.0 if compact_sections else 200.0
            block_boxes[b_idx] = (_snap10(max(min_bw, max_lx - min_lx)), _snap10(max(min_bh, max_ly - min_ly)))

    # 6. Landscape 2D Bento Shelf Packer per Sheet (strictly landscape ~1.45:1 A3/A2/A1 ratio!)
    blocks_per_sheet: dict[int, list[int]] = {}
    for b_idx, blk in enumerate(norm_blocks):
        blocks_per_sheet.setdefault(int(blk["sheet"]), []).append(b_idx)

    sch_place: dict[str, list[float]] = {}
    sheet_dims: dict[int, tuple[float, float]] = {}

    gap_x = 200.0
    gap_y = 170.0
    margin_x = 120.0
    margin_bot = 190.0

    def _pack_rows_for_width(b_indices: list[int], max_row_w: float) -> tuple[list[list[int]], float, float]:
        rows_c: list[list[int]] = []
        cur_r: list[int] = []
        cur_w = 0.0
        for bi in b_indices:
            bw, _bh = block_boxes[bi]
            if cur_r and (cur_w + gap_x + bw > max_row_w):
                rows_c.append(cur_r)
                cur_r = [bi]
                cur_w = bw
            else:
                cur_w = (cur_w + gap_x + bw) if cur_r else bw
                cur_r.append(bi)
        if cur_r:
            rows_c.append(cur_r)
        max_w_actual = max(
            sum(block_boxes[bi][0] for bi in r) + gap_x * max(0, len(r) - 1)
            for r in rows_c
        ) + 2.0 * margin_x
        total_h_actual = sum(max(block_boxes[bi][1] for bi in r) for r in rows_c) + gap_y * max(0, len(rows_c) - 1) + margin_bot + 130.0
        return rows_c, max_w_actual, total_h_actual

    sheet_sources: dict[int, int] = {}
    if paper_limit and blocks_per_sheet:
        # Only split between complete functional blocks. The authored-block
        # wiring is generated after these assignments, so page ports follow
        # the actual destination. A single oversized block is diagnosed by
        # the exact-geometry paper check rather than clipped or scaled.
        max_w, max_h = paper_limit
        row_limit = max_w - 2 * margin_x
        paged: dict[int, list[int]] = {}
        next_page = 1
        for old_sheet in range(1, max(blocks_per_sheet) + 1):
            page = []
            for bi in blocks_per_sheet.get(old_sheet, []):
                _, _, trial_h = _pack_rows_for_width([*page, bi], row_limit)
                if page and trial_h > max_h:
                    paged[next_page] = page
                    sheet_sources[next_page] = old_sheet
                    next_page += 1
                    page = []
                page.append(bi)
            if page:
                paged[next_page] = page
            sheet_sources[next_page] = old_sheet
            next_page += 1
        for page, block_ids in paged.items():
            for bi in block_ids:
                norm_blocks[bi]["sheet"] = page
        blocks_per_sheet = paged

    for s_no, b_indices in sorted(blocks_per_sheet.items()):
        max_bw = max((block_boxes[bi][0] for bi in b_indices), default=400.0)
        sum_bw = sum(block_boxes[bi][0] for bi in b_indices) + gap_x * max(0, len(b_indices) - 1)
        # Sweep candidate shelf widths to achieve crisp landscape A3/A2/A1 aspect ratio (~1.42..1.65)
        cand_ws = sorted(
            {
                max_bw,
                sum_bw,
                1480.0,
                2160.0,
                3120.0,
                4480.0,
                *(max_bw + (sum_bw - max_bw) * (k / 16.0) for k in range(1, 16)),
            }
        )
        best_pack: tuple[float, list[list[int]], float, float] | None = None
        if paper_limit:
            cand_ws = [max(max_bw, min(cw, paper_limit[0] - 2 * margin_x)) for cw in cand_ws]
        for cw in cand_ws:
            if cw < max_bw - 1.0:
                continue
            rows_c, mw, mh = _pack_rows_for_width(b_indices, cw)
            ar = mw / max(1.0, mh)
            # Strongly penalize portrait layouts (ar < 1.25) and excessive strip widths (ar > 2.2)
            pen = abs(ar - 1.45) + (3.0 * (1.30 - ar) if ar < 1.30 else 0.0) + (1.2 * (ar - 1.95) if ar > 1.95 else 0.0)
            if paper_limit:
                pen += max(0.0, mw - paper_limit[0]) + max(0.0, mh - paper_limit[1])
            if best_pack is None or pen < best_pack[0]:
                best_pack = (pen, rows_c, mw, mh)

        assert best_pack is not None
        _pen, rows, _mw, _mh = best_pack

        # Compute total height so row 0 sits cleanly at the TOP of the landscape sheet (EasyEDA Y grows UP!),
        # leaving bottom margin >= 190 mil above title block!
        row_heights = [max(block_boxes[bi][1] for bi in r) for r in rows]
        total_h = sum(row_heights) + gap_y * max(0, len(rows) - 1)
        cur_row_top = margin_bot + total_h

        sheet_max_x = margin_x
        for r_idx, row_blks in enumerate(rows):
            rh = row_heights[r_idx]
            cur_x = margin_x
            for bi in row_blks:
                bw, bh = block_boxes[bi]
                # Align blocks in the same shelf along their TOP edge (just like Bento grids in PDF!)
                bx0 = cur_x
                by0 = cur_row_top - bh
                for pid, (lx, ly, lrot) in local_layouts[bi].items():
                    sch_place[pid] = [_snap10(bx0 + lx), _snap10(by0 + ly), int(lrot)]
                cur_x += bw + gap_x
            sheet_max_x = max(sheet_max_x, cur_x - gap_x + margin_x)
            cur_row_top -= rh + gap_y

        sheet_dims[s_no] = (round(sheet_max_x, 1), round(margin_bot + total_h + 130.0, 1))

    meta = {
        "vertical_shunt_passives": vertical_shunts_total,
        "decoupling_combs": decoupling_combs_total,
        "crystal_groups": crystal_groups_total,
        "sheet_sources": sheet_sources,
        "sheet_planned_dims": {
            f"P{s}": {"w": w, "h": h, "aspect_ratio": round(w / max(1.0, h), 2)}
            for s, (w, h) in sorted(sheet_dims.items())
        },
    }
    return sch_place, meta


def pack_printed_sheets(
    sch: dict, blocks: list[dict], source_sheets: list[int], sheet_names: list[str],
    groups: list[dict] | None, paper: tuple[int, int], *, paper_mode: str = "A3",
    tight_grid: bool = False,
    frame_gutter: int | None = None,
    preserve_block_order: bool = False,
    sheet_papers: dict[str, tuple[int, int]] | None = None,
    paper_decisions_out: dict[str, dict[str, Any]] | None = None,
) -> list[str]:
    """Compose finished functional blocks onto A4/A3 sheets without scaling content or changing wires.

    Supports both explicit `frame.sheetGroups`, automatic per-sheet grouping (`groups=None`),
    and per-sheet adaptive A4->A3 sizing when `paper_mode == "A4-A3"` (uses compact A4 whenever
    all blocks of a topic fit cleanly on 1 A4 page, upgrading to A3 only when needed).
    """
    # Reset any stale `skipFrame` markers from a prior packing pass so repeated calls are idempotent.
    for _blk_reset in blocks:
        _blk_reset.pop("skipFrame", None)
    group_names: dict[int, str] = {}
    ordered_topics: set[str] = set()
    for group in (groups or []):
        title = group["title"]
        if group.get("keepOrder"):
            ordered_topics.add(title)
        for sheet in group["sheets"]:
            if type(sheet) is not int or not 1 <= sheet <= len(sheet_names) or sheet in group_names:
                raise ValueError(f"Invalid or repeated source sheet in frame.sheetGroups: {sheet}")
            group_names[sheet] = title

    indices_by_topic: dict[str, list[int]] = {}
    for index, sheet in enumerate(source_sheets):
        title = group_names.get(sheet, sheet_names[sheet - 1])
        indices_by_topic.setdefault(title, []).append(index)

    primitives: dict[int, list[tuple[dict, str]]] = {}
    for key, coordinate in (("wires", "points"), ("flags", "at"), ("ports", "at")):
        for item in sch[key]:
            primitives.setdefault(item["sheet"], []).append((item, coordinate))

    margin = 20 if tight_grid else 40
    bottom = 20 if tight_grid else 40
    gutter = int(frame_gutter) if frame_gutter is not None else (0 if tight_grid else 10)
    bounds: dict[int, tuple[int, int, int, int]] = {}
    for index, block in enumerate(blocks):
        frame = sch["frames"][str(index + 1)]
        items = primitives.get(block["sheet"], [])
        points = [pt for item, key in items for pt in (item[key] if key == "points" else [item[key]])]
        x1 = math.floor(min([frame[0], *(x - 10 for x, _ in points)]) / 10) * 10
        y1 = math.floor(min([frame[1], *(y - 10 for _, y in points)]) / 10) * 10
        x2 = math.ceil(max([frame[2], *(x + 10 for x, _ in points)]) / 10) * 10
        y2 = math.ceil(max([frame[3], *(y + 10 for _, y in points)]) / 10) * 10
        bounds[index] = (x1, y1, x2 - x1, y2 - y1)

    def _paper_geom(dim: tuple[int, int], eff_gutter: int = gutter) -> tuple[int, int, int, tuple[int, int, int, int]]:
        p_top = math.floor((dim[1] - (20 if tight_grid else 35)) / 10) * 10
        p_right = math.floor((dim[0] - (20 if tight_grid else 35)) / 10) * 10
        p_usable_h = p_top - bottom
        # Native EasyEDA A4/A3 title table is 700 x 180 mil anchored at lower-right (x = width - 710, y = 13..193).
        # Keep >= 17..20 mil crisp white breathing room around the title table (exact 440/590 boundary for both gutter=0 & 10).
        tb_w = (710 - min(eff_gutter, 10)) if tight_grid else 690
        tb_h = (190 - min(eff_gutter, 10)) if tight_grid else 205
        p_title = (p_right - tb_w, p_usable_h - tb_h, p_right, p_usable_h)
        return p_top, p_right, p_usable_h, p_title

    def _simulate_pack(
        order: list[int], *, ordered: bool, col_first: bool, dim: tuple[int, int], allow_fail: bool = False,
        eff_gutter: int = gutter,
    ) -> list[list[tuple[int, int, int, int, int]]] | None:
        """Return list of pages, each containing `(block_index, dest_x, y_down, width, height)`."""
        _p_top, p_right, p_usable_h, p_title = _paper_geom(dim, eff_gutter)
        p_title_occ = (p_title[0] - eff_gutter, p_title[1] - eff_gutter, p_title[2], p_title[3]) if (tight_grid and eff_gutter > 0) else p_title
        pages_occ: list[list[tuple[int, int, int, int]]] = [[]]
        pages_res: list[list[tuple[int, int, int, int, int]]] = [[]]
        for index in order:
            _x1, _y1, width, height = bounds[index]
            placed_loc = None
            placed_pg = -1
            for page_no in range(len(pages_occ) + 1):
                if ordered and page_no < len(pages_occ) - 1:
                    continue
                page = pages_occ[page_no] if page_no < len(pages_occ) else []
                obstacles = [p_title_occ, *page]
                cand_x_set = {margin, *(rx2 for _, _, rx2, _ in page)}
                if p_title_occ[0] > margin:
                    cand_x_set.add(p_title_occ[0])
                candidates_x = sorted(cand_x_set)
                candidates_y = sorted({0, *(ry2 for _, _, _, ry2 in page)})
                if col_first:
                    grid = ((x, y) for x in candidates_x for y in candidates_y)
                else:
                    grid = ((x, y) for y in candidates_y for x in candidates_x)
                loc = next(
                    (
                        (x, y)
                        for x, y in grid
                        if x + width <= p_right
                        and y + height <= p_usable_h
                        and all(x + width <= left_b or y + height <= top_b or x >= right_b or y >= bot_b for left_b, top_b, right_b, bot_b in obstacles)
                    ),
                    None,
                )
                if loc is not None:
                    if page_no == len(pages_occ):
                        pages_occ.append([])
                        pages_res.append([])
                    placed_loc = loc
                    placed_pg = page_no
                    break
            if placed_loc is None:
                if allow_fail:
                    return None
                raise ValueError(f"{paper_mode} functional section {blocks[index]['title']} needs {width} × {height}")
            dx_p, dy_p = placed_loc
            pages_occ[placed_pg].append((dx_p - eff_gutter, dy_p - eff_gutter, dx_p + width + eff_gutter, dy_p + height + eff_gutter))
            pages_res[placed_pg].append((index, dx_p, dy_p, width, height))
        return pages_res

    def _stem_num(t_str: str) -> tuple[str, int] | None:
        m = re.match(r"^(.*?)[\s#_-]*(\d+)$", t_str.strip())
        return (m.group(1).strip(), int(m.group(2))) if m and m.group(1).strip() else None

    def _consecutive_col_bonus(pages: list[list[tuple[int, int, int, int, int]]]) -> int:
        """Count vertically consecutive same-stem channel pairs `(CHk, CHk+1)` in the same column."""
        bonus = 0
        for pg in pages:
            by_x: dict[int, list[tuple[int, int, int, int, int]]] = {}
            for item in pg:
                by_x.setdefault(item[1], []).append(item)
            for col in by_x.values():
                col.sort(key=lambda it: it[2])
                for a, b in zip(col, col[1:], strict=False):
                    sa, sb = _stem_num(blocks[a[0]]["title"]), _stem_num(blocks[b[0]]["title"])
                    if sa and sb and sa[0] == sb[0] and sb[1] == sa[1] + 1:
                        bonus += 1
        return bonus

    def _best_pack_for_dim(
        indices: list[int], *, ordered: bool, dim: tuple[int, int], allow_fail: bool = False,
        eff_gutter: int = gutter,
    ) -> list[list[tuple[int, int, int, int, int]]] | None:
        if ordered:
            plan_col = _simulate_pack(indices, ordered=True, col_first=True, dim=dim, allow_fail=allow_fail, eff_gutter=eff_gutter)
            plan_row = _simulate_pack(indices, ordered=True, col_first=False, dim=dim, allow_fail=allow_fail, eff_gutter=eff_gutter)
            if plan_col is None:
                return plan_row
            if plan_row is None:
                return plan_col
            return plan_col if len(plan_col) <= len(plan_row) else plan_row
        _p_top, _p_right, _p_uh, p_title_dim = _paper_geom(dim, eff_gutter)
        left_col_w = p_title_dim[0] - margin
        orderings = [
            list(indices),
            sorted(indices, key=lambda idx: (-bounds[idx][2] * bounds[idx][3], idx)),
            sorted(indices, key=lambda idx: (-bounds[idx][3], -bounds[idx][2], idx)),
            sorted(indices, key=lambda idx: (-bounds[idx][2], -bounds[idx][3], idx)),
            sorted(indices, key=lambda idx: (-max(bounds[idx][2], bounds[idx][3]), -bounds[idx][2] * bounds[idx][3], idx)),
            sorted(indices, key=lambda idx: (bounds[idx][2] > left_col_w, -bounds[idx][3], -bounds[idx][2], idx)),
        ]
        best_plan = None
        best_score = None
        for ord_idx in orderings:
            for cf in (True, False):
                cand = _simulate_pack(ord_idx, ordered=False, col_first=cf, dim=dim, allow_fail=allow_fail, eff_gutter=eff_gutter)
                if cand is None:
                    continue
                last_area = sum(w * h for _, _, _, w, h in cand[-1])
                max_y_used = max((y + h for pg in cand for _, _, y, _, h in pg), default=0)
                max_x_used = max((x + w for pg in cand for _, x, _, w, _ in pg), default=0)
                consec = _consecutive_col_bonus(cand)
                bbox_area = max_x_used * max_y_used
                score = (len(cand), -consec, -last_area if len(cand) > 1 else bbox_area, max_y_used)
                if best_score is None or score < best_score:
                    best_score = score
                    best_plan = cand
        return best_plan

    output_names: list[str] = []
    sheet_papers_map = sheet_papers or {}
    for title, indices in indices_by_topic.items():
        first_page = len(output_names)
        # Auto-detect repeated homogeneous channel stacks (>=3 blocks with similar width/height)
        is_uniform_channels = (
            len(indices) >= 3
            and max(bounds[i][2] for i in indices) - min(bounds[i][2] for i in indices) <= 120
            and max(bounds[i][3] for i in indices) - min(bounds[i][3] for i in indices) <= 80
        )
        ordered = preserve_block_order or (title in ordered_topics) or is_uniform_channels

        # Per-sheet explicit paper override (`frame.sheetPapers`), else adaptive A4->A3 sizing
        override_dim = sheet_papers_map.get(title)
        if override_dim is None:
            for idx_src in indices:
                s_key = str(source_sheets[idx_src])
                if s_key in sheet_papers_map:
                    override_dim = sheet_papers_map[s_key]
                    break
        chosen_dim = override_dim if override_dim is not None else paper
        chosen_pages: list[list[tuple[int, int, int, int, int]]] | None = None
        topic_gutter = gutter
        paper_escalation_reason: str | None = None
        gutter_steps = list(
            dict.fromkeys(
                [gutter, max(40, gutter - 10), max(30, gutter - 20), max(20, gutter - 30), 10]
                if gutter > 10
                else [gutter]
            )
        )
        if override_dim is None and paper_mode == "A4-A3":
            a4_dim = (1170, 825)
            a4_best_pages: list[list[tuple[int, int, int, int, int]]] | None = None
            for cand_g in gutter_steps:
                a4_cand = _best_pack_for_dim(indices, ordered=ordered, dim=a4_dim, allow_fail=True, eff_gutter=cand_g)
                if a4_cand is not None:
                    if a4_best_pages is None or len(a4_cand) < len(a4_best_pages):
                        a4_best_pages = a4_cand
                    if len(a4_cand) == 1:
                        chosen_dim = a4_dim
                        chosen_pages = a4_cand
                        topic_gutter = cand_g
                        break
            if chosen_pages is None:
                # Diagnose exact physical cause for A4 -> A3 escalation
                _a4_top, a4_right, a4_usable_h, _a4_title = _paper_geom(a4_dim, 10)
                a4_usable_w = a4_right - margin
                oversized = [
                    (blocks[idx_b]["title"], bounds[idx_b][2], bounds[idx_b][3])
                    for idx_b in indices
                    if bounds[idx_b][2] > a4_usable_w or bounds[idx_b][3] > a4_usable_h
                ]
                total_blk_area = sum(bounds[idx_b][2] * bounds[idx_b][3] for idx_b in indices)
                if oversized:
                    culprit_title, cw_o, ch_o = max(oversized, key=lambda it: it[1] * it[2])
                    paper_escalation_reason = (
                        f"oversized_block_for_a4: block '{culprit_title}' ({cw_o}x{ch_o} mil) "
                        f"exceeds A4 usable canvas ({a4_usable_w}x{a4_usable_h} mil)"
                    )
                else:
                    a4_pgs = len(a4_best_pages) if a4_best_pages is not None else 2
                    paper_escalation_reason = (
                        f"multi_block_overflow_a4: {len(indices)} blocks "
                        f"(total_area={total_blk_area} mil^2) require {a4_pgs} A4 pages -> escalated to A3 (1680x1170)"
                    )
        if chosen_pages is None:
            # Prefer full breathable gutter (e.g. 50 mil) whenever it achieves minimum page count;
            # step down gutter smoothly ONLY if a tighter gutter strictly reduces page count or prevents block overflow!
            best_cand: tuple[int, int, list[list[tuple[int, int, int, int, int]]]] | None = None
            for cand_g in gutter_steps:
                cand_p = _best_pack_for_dim(indices, ordered=ordered, dim=chosen_dim, allow_fail=(cand_g > 10), eff_gutter=cand_g)
                if cand_p is None:
                    continue
                if best_cand is None or len(cand_p) < best_cand[0]:
                    best_cand = (len(cand_p), cand_g, cand_p)
                if len(cand_p) == 1:
                    break
            assert best_cand is not None
            _min_pgs, topic_gutter, chosen_pages = best_cand

        dim_to_name = {
            (1170, 825): "A4",
            (1680, 1170): "A3",
            (2360, 1656): "A2",
            (3350, 2360): "A1",
        }
        chosen_paper_name = dim_to_name.get(chosen_dim, f"{chosen_dim[0]}x{chosen_dim[1]}")
        top, p_right, usable_h, title_table = _paper_geom(chosen_dim, topic_gutter)
        eff_g = topic_gutter

        for page_no, placements in enumerate(chosen_pages):
            page_name = title if page_no == 0 else f"{title} {page_no + 1}"
            output_names.append(page_name)
            if paper_decisions_out is not None:
                paper_decisions_out[page_name] = {
                    "paper": chosen_paper_name,
                    "requested_mode": paper_mode,
                    "dim": [int(chosen_dim[0]), int(chosen_dim[1])],
                    "gutter": int(topic_gutter),
                    "block_count": len(placements),
                    "escalated_from_a4": bool(paper_escalation_reason is not None),
                    "paper_escalation_reason": paper_escalation_reason,
                }
            # Industrial-grade Full-Canvas Bento Grid Tiling (v3.13–v3.14):
            # 1) Expand each horizontal shelf proportionally to fill usable sheet width (margin..p_right,
            #    stopping left of title_table on the bottom band);
            # 2) Expand vertical shelves proportionally to fill usable sheet height (0..usable_h,
            #    stopping above title_table on the right band);
            # 3) Snap every Bento cell right/bottom edge cleanly against its neighbor or border (zero dead deserts!);
            # 4) Rigid-body center each block's intact circuit inside its expanded Bento cell (5-mil grid, 0 electrical drift).
            cells: dict[int, list[int]] = {
                idx: [px, py, px + pw, py + ph] for idx, px, py, pw, ph in placements
            }
            t_x0, t_y0, t_x1, t_y1 = title_table

            def _box_clear(
                cand: tuple[int, int, int, int],
                skip_idxs: set[int],
                *,
                _p_right: int = p_right,
                _usable_h: int = usable_h,
                _t_box: tuple[int, int, int, int] = title_table,
                _cells: dict[int, list[int]] = cells,
                _eff_g: int = eff_g,
            ) -> bool:
                cx0, cy0, cx1, cy1 = cand
                tx0, ty0, tx1, ty1 = _t_box
                if cx0 < margin or cy0 < 0 or cx1 > _p_right or cy1 > _usable_h:
                    return False
                # Check against title block
                if not (cx1 + _eff_g <= tx0 or cy1 + _eff_g <= ty0 or cx0 >= tx1 + _eff_g or cy0 >= ty1 + _eff_g):
                    return False
                for oidx, oc in _cells.items():
                    if oidx in skip_idxs:
                        continue
                    if not (cx1 + _eff_g <= oc[0] or cy1 + _eff_g <= oc[1] or cx0 >= oc[2] + _eff_g or cy0 >= oc[3] + _eff_g):
                        return False
                return True

            # Pass 1: Proportional horizontal expansion per clean shelf (aligned to 10-mil EasyEDA grid!)
            shelves_y: dict[int, list[int]] = {}
            for idx, _px, py, _pw, _ph in placements:
                shelves_y.setdefault(py, []).append(idx)
            for sy in sorted(shelves_y.keys()):
                s_idxs = sorted(shelves_y[sy], key=lambda i: cells[i][0])
                s_set = set(s_idxs)
                s_y0 = min(cells[i][1] for i in s_idxs)
                s_y1 = max(cells[i][3] for i in s_idxs)
                # Verify no non-shelf cell sits inside this vertical band
                if any(
                    oidx not in s_set and min(s_y1, oc[3]) > max(s_y0, oc[1])
                    for oidx, oc in cells.items()
                ):
                    continue
                row_rlim = (t_x0 - eff_g) if (s_y1 > t_y0 - eff_g) else p_right
                slack_x = row_rlim - cells[s_idxs[-1]][2]
                if slack_x >= 20:
                    k_n = len(s_idxs)
                    base_add = (slack_x // k_n // 10) * 10
                    rem = ((slack_x - base_add * k_n) // 10) * 10
                    trial: dict[int, list[int]] = {}
                    shift = 0
                    ok_shelf = True
                    for pos_i, cid in enumerate(s_idxs):
                        add_w = base_add + (rem if pos_i == k_n - 1 else 0)
                        nc = [cells[cid][0] + shift, cells[cid][1], cells[cid][2] + shift + add_w, cells[cid][3]]
                        if not _box_clear((nc[0], nc[1], nc[2], nc[3]), s_set):
                            ok_shelf = False
                            break
                        trial[cid] = nc
                        shift += add_w
                    if ok_shelf:
                        cells.update(trial)

            # Pass 2: Proportional vertical expansion across non-overlapping horizontal bands (10-mil grid!)
            sorted_all = sorted(cells.keys(), key=lambda i: (cells[i][1], cells[i][0]))
            bands: list[list[int]] = []
            for cid in sorted_all:
                if not bands:
                    bands.append([cid])
                else:
                    prev_max_y = max(cells[j][3] for j in bands[-1])
                    if cells[cid][1] < prev_max_y:
                        bands[-1].append(cid)
                    else:
                        bands.append([cid])
            if bands:
                last_band = bands[-1]
                last_hits_title_x = any(cells[j][2] > t_x0 - eff_g for j in last_band)
                v_limit = (t_y0 - eff_g) if last_hits_title_x else usable_h
                max_y_end = max(cells[j][3] for j in last_band)
                slack_y = v_limit - max_y_end
                if slack_y >= 20:
                    nb = len(bands)
                    base_h = (slack_y // nb // 10) * 10
                    rem_h = ((slack_y - base_h * nb) // 10) * 10
                    trial_v: dict[int, list[int]] = {}
                    y_shift = 0
                    ok_v = True
                    for b_pos, b_ids in enumerate(bands):
                        add_h = base_h + (rem_h if b_pos == nb - 1 else 0)
                        b_max_y = max(cells[j][3] for j in b_ids)
                        for cid in b_ids:
                            # Only expand height of cells reaching the bottom of this band; upper sub-cells inside
                            # a tall-left / stacked-right band keep their own height so they never collide with lower sub-cells!
                            my_add_h = add_h if (cells[cid][3] >= b_max_y - eff_g) else 0
                            nc = [cells[cid][0], cells[cid][1] + y_shift, cells[cid][2], cells[cid][3] + y_shift + my_add_h]
                            if nc[3] > usable_h or (
                                not (nc[2] + eff_g <= t_x0 or nc[3] + eff_g <= t_y0 or nc[0] >= t_x1 + eff_g or nc[1] >= t_y1 + eff_g)
                            ):
                                ok_v = False
                                break
                            trial_v[cid] = nc
                        if not ok_v:
                            break
                        y_shift += add_h
                    # Double-check strict pairwise disjointness across ALL cells in trial_v before committing!
                    if ok_v:
                        t_items = list(trial_v.items())
                        for ia in range(len(t_items)):
                            _, ca = t_items[ia]
                            for ib in range(ia + 1, len(t_items)):
                                _, cb = t_items[ib]
                                if not (ca[2] + eff_g <= cb[0] or ca[3] + eff_g <= cb[1] or ca[0] >= cb[2] + eff_g or ca[1] >= cb[3] + eff_g):
                                    ok_v = False
                                    break
                            if not ok_v:
                                break
                    if ok_v:
                        cells.update(trial_v)

            # Pass 3: Snap right & bottom edges flush to neighbor/border (zero jagged stair-step gaps!)
            for cid in sorted(cells.keys(), key=lambda i: (cells[i][1], cells[i][0])):
                x0, y0, x1_c, y1_c = cells[cid]
                # Right frontier
                r_lim = p_right
                if not (y1_c + eff_g <= t_y0 or y0 >= t_y1 + eff_g) and t_x0 >= x1_c:
                    r_lim = min(r_lim, t_x0 - eff_g)
                for oidx, oc in cells.items():
                    if oidx == cid:
                        continue
                    if not (y1_c + eff_g <= oc[1] or y0 >= oc[3] + eff_g) and oc[0] >= x1_c:
                        r_lim = min(r_lim, oc[0] - eff_g)
                r_lim = (r_lim // 10) * 10
                if r_lim > x1_c and _box_clear((x0, y0, r_lim, y1_c), {cid}):
                    cells[cid][2] = r_lim
                    x1_c = r_lim
                # Bottom frontier
                b_lim = usable_h
                if not (x1_c + eff_g <= t_x0 or x0 >= t_x1 + eff_g) and t_y0 >= y1_c:
                    b_lim = min(b_lim, t_y0 - eff_g)
                for oidx, oc in cells.items():
                    if oidx == cid:
                        continue
                    if not (x1_c + eff_g <= oc[0] or x0 >= oc[2] + eff_g) and oc[1] >= y1_c:
                        b_lim = min(b_lim, oc[1] - eff_g)
                b_lim = (b_lim // 10) * 10
                if b_lim > y1_c and _box_clear((x0, y0, x1_c, b_lim), {cid}):
                    cells[cid][3] = b_lim

            # Translate each block rigidly to dead-center inside its expanded Full-Canvas Bento cell (10-mil grid!)
            updated_placements: list[tuple[int, int, int, int, int]] = []
            for index, _orig_x, _orig_y, width, height in placements:
                block = blocks[index]
                x1, y1, _bw, _bh = bounds[index]
                cx0, cy0, cx1, cy1 = cells[index]
                cell_w = cx1 - cx0
                cell_h = cy1 - cy0
                pad_x = int(round(max(0.0, (cell_w - width) / 2.0) / 10.0) * 10)
                pad_y_down = int(round(max(0.0, min(cell_h - height, (cell_h - height + 10.0) / 2.0)) / 10.0) * 10)
                dest_x = cx0 + pad_x
                dest_y = top - (cy0 + pad_y_down) - height
                dx, dy = dest_x - x1, dest_y - y1
                items = primitives.get(block["sheet"], [])
                block["sheet"] = first_page + page_no + 1
                sch["frames"][str(index + 1)] = [cx0, top - cy1, cx1, top - cy0]
                updated_placements.append((index, cx0, cy0, cell_w, cell_h))
                for ref in block["parts"]:
                    x, y, rot = sch["place"][ref]
                    sch["place"][ref] = [x + dx, y + dy, rot]
                for item, key in items:
                    item["sheet"] = block["sheet"]
                    if key == "points":
                        item[key] = [[x + dx, y + dy] for x, y in item[key]]
                    else:
                        x, y = item[key]
                        item[key] = [x + dx, y + dy]

            # Carbon multi-channel frame merging: when >=2 strictly consecutive homogeneous channels
            # stack vertically in a column on the same A3 sheet, merge them into one clean Carbon group frame!
            by_col_x: dict[int, list[tuple[int, int, int, int, int]]] = {}
            for pl_item in updated_placements:
                by_col_x.setdefault(pl_item[1], []).append(pl_item)
            for _col_x, col_items in by_col_x.items():
                if len(col_items) < 2:
                    continue
                col_items.sort(key=lambda it: it[2])  # top-to-bottom
                run: list[tuple[int, int, int, int, int]] = []

                def _flush_run(r_items: list[tuple[int, int, int, int, int]]) -> None:
                    if len(r_items) < 2:
                        return
                    infos = [_stem_num(blocks[it[0]]["title"]) for it in r_items]
                    if any(inf is None for inf in infos):
                        return
                    nums = [inf[1] for inf in infos if inf is not None]
                    if nums != list(range(nums[0], nums[0] + len(nums))):
                        return
                    stem = infos[0][0]  # type: ignore[index]
                    # Merge frame into top channel and skip inner frames on followers
                    top_idx = r_items[0][0]
                    x_min = min(sch["frames"][str(it[0] + 1)][0] for it in r_items)
                    y_min = min(sch["frames"][str(it[0] + 1)][1] for it in r_items)
                    x_max = max(sch["frames"][str(it[0] + 1)][2] for it in r_items)
                    y_max = max(sch["frames"][str(it[0] + 1)][3] for it in r_items)
                    sch["frames"][str(top_idx + 1)] = [x_min, y_min, x_max, y_max]
                    blocks[top_idx]["title"] = f"{stem} (CH{nums[0]}–CH{nums[-1]})"
                    for it in r_items[1:]:
                        blocks[it[0]]["skipFrame"] = True

                prev_sn: tuple[str, int] | None = None
                for it in col_items:
                    sn = _stem_num(blocks[it[0]]["title"])
                    same_w = bool(run) and abs(it[3] - run[-1][3]) <= 40
                    if sn and prev_sn and sn[0] == prev_sn[0] and sn[1] == prev_sn[1] + 1 and same_w:
                        run.append(it)
                        prev_sn = sn
                    else:
                        if len(run) >= 2:
                            _flush_run(run)
                        run = [it] if sn else []
                        prev_sn = sn
                if len(run) >= 2:
                    _flush_run(run)
    return output_names


def align_to_paper_margin(sch: dict, blocks: list[dict], bottom_margin: int) -> None:
    """Align intact block frames and electrical geometry inside the printed page."""
    sheet_frames: dict[int, list[list[float]]] = {}
    for i, block in enumerate(blocks, 1):
        if str(i) in sch["frames"]:
            sheet_frames.setdefault(block["sheet"], []).append(sch["frames"][str(i)])
    wire_points: dict[int, list[list[float]]] = {}
    for wire in sch["wires"]:
        wire_points.setdefault(wire["sheet"], []).extend(wire["points"])
    for terminal in [*sch["flags"], *sch["ports"]]:
        wire_points.setdefault(terminal["sheet"], []).append(terminal["at"])
    offsets = {
        sheet: (
            math.ceil((35 - min(item[0] for item in [*frames, *wire_points.get(sheet, [])])) / 10) * 10,
            math.ceil((bottom_margin - min(item[1] for item in [*frames, *wire_points.get(sheet, [])])) / 10) * 10,
        ) for sheet, frames in sheet_frames.items()
    }
    for block in blocks:
        dx, dy = offsets.get(block["sheet"], (0, 0))
        for ref in block["parts"]:
            x, y, rotation = sch["place"][ref]
            sch["place"][ref] = [x + dx, y + dy, rotation]
    for sheet, frames in sheet_frames.items():
        dx, dy = offsets[sheet]
        for frame in frames:
            x1, y1, x2, y2 = frame
            frame[:] = [x1 + dx, y1 + dy, x2 + dx, y2 + dy]
    for wire in sch["wires"]:
        dx, dy = offsets.get(wire["sheet"], (0, 0))
        wire["points"] = [[x + dx, y + dy] for x, y in wire["points"]]
    for terminal in [*sch["flags"], *sch["ports"]]:
        dx, dy = offsets.get(terminal["sheet"], (0, 0))
        x, y = terminal["at"]
        terminal["at"] = [x + dx, y + dy]


def group_schematic_conductors(
    wires: list[dict],
    *,
    labeled_nets: set[str] | None = None,
    labeled_nets_by_sheet: dict[int, set[str]] | None = None,
) -> list[dict]:
    """Represent each connected sheet-local wire island as one native wire.

    When `labeled_nets` or `labeled_nets_by_sheet` includes an island's `net`, sets `label=True`
    (emitting a native EasyEDA `ATTR key="NET"` so intra-block named power/bus/diff/RF nets are
    never collapsed to anonymous `$1Nxx` on PCB) and positions the open middle segment last so the
    rendered `NET` anchor clears component pins (`L009=0`).
    """
    by_net: dict[tuple[int, str], list[tuple[tuple[float, float], tuple[float, float]]]] = {}
    for wire in wires:
        points = [tuple(point) for point in wire["points"]]
        by_net.setdefault((wire["sheet"], wire["net"]), []).extend(zip(points, points[1:], strict=False))
    grouped = []
    for (sheet, net), rows in by_net.items():
        edge_at: dict[tuple[float, float], list[int]] = {}
        for i, (a, b) in enumerate(rows):
            edge_at.setdefault(a, []).append(i)
            edge_at.setdefault(b, []).append(i)
        used: set[int] = set()
        sheet_lbl = labeled_nets_by_sheet.get(sheet, set()) if labeled_nets_by_sheet is not None else set()
        want_label = bool(
            (labeled_nets is not None and net in labeled_nets)
            or (net in sheet_lbl)
        )
        for first in range(len(rows)):
            if first in used:
                continue
            pending = [first]
            used.add(first)
            island: list[list[tuple[float, float]]] = []
            for edge in pending:
                a, b = rows[edge]
                island.append([a, b])
                for endpoint in (a, b):
                    for neighbor in edge_at[endpoint]:
                        if neighbor not in used:
                            used.add(neighbor)
                            pending.append(neighbor)
            if want_label and island:
                if len(island) == 1:
                    a0, b0 = island[0]
                    seg_l = math.hypot(b0[0] - a0[0], b0[1] - a0[1])
                    if seg_l >= 15.0:
                        # Snap split vertices onto the 5-unit schematic grid so EasyEDA Pro never raises NETOBJECTONGRID!
                        if abs(a0[1] - b0[1]) < 0.05:
                            m1 = (_snap5(a0[0] + (b0[0] - a0[0]) * 0.3), a0[1])
                            m2 = (_snap5(a0[0] + (b0[0] - a0[0]) * 0.7), a0[1])
                        else:
                            m1 = (a0[0], _snap5(a0[1] + (b0[1] - a0[1]) * 0.3))
                            m2 = (a0[0], _snap5(a0[1] + (b0[1] - a0[1]) * 0.7))
                        if not _pt_eq(a0, m1) and not _pt_eq(m1, m2) and not _pt_eq(m2, b0):
                            island = [[a0, m1], [m2, b0], [m1, m2]]
                else:
                    longest_idx = max(
                        range(len(island)),
                        key=lambda idx_e: math.hypot(
                            island[idx_e][1][0] - island[idx_e][0][0],
                            island[idx_e][1][1] - island[idx_e][0][1],
                        ),
                    )
                    if longest_idx != len(island) - 1:
                        island.append(island.pop(longest_idx))
            grouped.append({"sheet": sheet, "net": net, "label": want_label, "segments": island})
    return grouped


def route_datasheet_schematic_wires(
    geom_parts: list[dict[str, Any]],
    norm_blocks: list[dict[str, Any]],
    powers_dict: dict[str, str],
    *,
    is_power_up_fn: Any,
    is_gnd_down_fn: Any,
    required_direct_links: list[list[str]] | None = None,
    buck_blocks: dict[int, tuple[dict, dict]] | None = None,
    carbon_blocks: dict[int, tuple[dict, dict]] | None = None,
    link_all_islands: bool = False,
    compact_frames: bool = False,
    tight_frames: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, list[float]], dict[str, Any]]:
    """Pass 2: Generate true collision-free orthogonal point-to-point wires, shared rail combs, flags, ports & frames.

    Strictly obeys every `authored-layout.js` invariant:
      - All wire segments are strictly orthogonal and non-zero length;
      - Every pin tip, T-junction, power flag, and net port lands on an exact wire segment endpoint;
      - Zero wire touches or crosses a foreign-net pin/terminal or foreign-net wire endpoint.
    """
    part_to_block = {pid: b_idx for b_idx, blk in enumerate(norm_blocks) for pid in blk["parts"]}
    requested_links = {frozenset(str(endpoint).upper() for endpoint in link) for link in required_direct_links or []}

    def _port_reach(net_name: str, default_len: float = 105.0) -> float:
        if not compact_frames:
            return default_len
        # Official EasyEDA docType 25 Off-Page-Connector body ends at ±15.5 and fontSize 8-9 text is ~4.4 mil/char.
        return max(36.0, 18.0 + len(str(net_name)) * 4.4)

    def _infer_opc_kind(net_name: str, pin_name: str = "") -> str:
        """Infer Carbon Off-Page-Connector direction (`IN` >>-, `OUT` ->>, `BI` <->) cleanly."""
        nu = str(net_name or "").upper()
        pu = str(pin_name or "").upper()
        if any(k in nu or k in pu for k in ("SDA", "MDIO", "SWDIO", "IO0", "IO1", "IO2", "IO3", "USB_D", "CANH", "CANL", "BUS_A", "BUS_B", "RF_")):
            return "BI"
        if any(k in pu for k in ("NRST", "RST", "BOOT", "CLKIN", "OSCIN", "OSC_IN", "RXD", "MISO", "CS#", "NSS", "EN")):
            return "IN"
        if any(k in pu for k in ("TXD", "MOSI", "OSCOUT", "OSC_OUT", "IRQ", "ALERT", "OUTPUT", "REFCLKO")):
            return "OUT"
        if any(k in nu for k in ("_INPUT", "_RX", "_IN", "ADC", "IRQ", "ALERT", "NRST", "MISO", "CRS_DV")):
            return "IN"
        if any(k in nu for k in ("_OUTPUT", "_OUT", "_TX", "_EN", "_DE", "_CS", "_SCK", "_MDC", "_RST", "LED_")):
            return "OUT"
        return "BI"

    def physical_endpoint(pin: dict[str, Any]) -> str:
        ref = re.sub(r"\.(?:\d+|P)$", "", pin["ref"].upper())
        return f"{ref}.{pin['pin']}".upper()

    # Collect per-sheet geometry obstacles & pin records
    sheet_body_rects: dict[int, list[tuple[str, tuple[float, float, float, float]]]] = {}
    sheet_own_body_rects: dict[int, dict[str, tuple[float, float, float, float]]] = {}
    sheet_full_part_bboxes: dict[int, list[tuple[str, tuple[float, float, float, float]]]] = {}
    sheet_small_pin_zones: dict[int, list[tuple[float, float, float, float]]] = {}
    sheet_pins: dict[int, list[dict[str, Any]]] = {}
    net_all_sheets: dict[str, set[int]] = {}
    net_all_blocks: dict[str, set[int]] = {}
    block_extents: dict[int, list[tuple[float, float]]] = {}

    for gp in geom_parts:
        ref = str(gp["ref"])
        s_no = int(gp["sheet"])
        cx, cy, rot = float(gp["place"][0]), float(gp["place"][1]), int(gp["place"][2]) % 360
        b_idx = part_to_block.get(ref, 0)
        bb = gp.get("bbox") or {"x1": -20, "y1": -20, "x2": 20, "y2": 20}
        # Rotate local bbox into world coordinates
        corners = [(bb["x1"], bb["y1"]), (bb["x2"], bb["y1"]), (bb["x2"], bb["y2"]), (bb["x1"], bb["y2"])]
        rad = math.radians(rot)
        ca, sa = math.cos(rad), math.sin(rad)
        wxs = [cx + x * ca - y * sa for x, y in corners]
        wys = [cy + x * sa + y * ca for x, y in corners]
        # Include full pin-tip span (matching EasyEDA `PART.BBOX` in `lib/lint.js` so wires never skirt multi-pin edges!)
        pin_xs = [round(float(pin["sheetAt"][0]), 3) for pin in (gp.get("pins") or [])]
        pin_ys = [round(float(pin["sheetAt"][1]), 3) for pin in (gp.get("pins") or [])]
        full_xs = [*wxs, *pin_xs] if pin_xs else list(wxs)
        full_ys = [*wys, *pin_ys] if pin_ys else list(wys)
        full_bb = (min(full_xs), min(full_ys), max(full_xs), max(full_ys))
        sheet_full_part_bboxes.setdefault(s_no, []).append((ref, full_bb))
        if len(pin_xs) <= 20:
            sheet_small_pin_zones.setdefault(s_no, []).append(
                (full_bb[0] - 45.0, full_bb[1] - 45.0, full_bb[2] + 45.0, full_bb[3] + 45.0)
            )
        raw_body_rect = (min(wxs), min(wys), max(wxs), max(wys))
        sheet_own_body_rects.setdefault(s_no, {})[ref] = raw_body_rect
        if len(pin_xs) >= 3:
            wxs.extend([min(pin_xs) + 2.0, max(pin_xs) - 2.0])
            wys.extend([min(pin_ys) + 2.0, max(pin_ys) - 2.0])
        body_rect = (min(wxs), min(wys), max(wxs), max(wys))
        sheet_body_rects.setdefault(s_no, []).append((ref, body_rect))

        pts_acc = block_extents.setdefault(b_idx, [])
        pins_list = gp.get("pins") or []
        is_multi_part = len(pins_list) >= 4
        if tight_frames:
            bx_lo, bx_hi = 12.0, (16.0 if is_multi_part else 24.0)
            by_lo, by_hi = (18.0 if is_multi_part else 14.0), (20.0 if is_multi_part else 18.0)
        elif compact_frames:
            # Accurate visible label envelope around symbol body without double-counting frame margins:
            # multi-pin ICs carry Designator (+18..20 above) & Value (-16..18 below); 2-pin passives carry side text.
            bx_lo = 14.0 if is_multi_part else 16.0
            bx_hi = 16.0 if is_multi_part else 32.0
            by_lo = 20.0 if is_multi_part else 16.0
            by_hi = 22.0 if is_multi_part else 20.0
        else:
            bx_lo, bx_hi, by_lo, by_hi = 42.0, 45.0, 42.0, 45.0
        pts_acc.extend([(body_rect[0] - bx_lo, body_rect[1] - by_lo), (body_rect[2] + bx_hi, body_rect[3] + by_hi)])
        min_px = min(pin_xs) if pin_xs else cx
        max_px = max(pin_xs) if pin_xs else cx
        for idx_p, pin in enumerate(pins_list):
            net = str(pin.get("net") or "").strip()
            px, py = round(float(pin["sheetAt"][0]), 3), round(float(pin["sheetAt"][1]), 3)
            # Determine outward pin direction vector (dx, dy):
            # For >=3-pin ICs (whose bodies can be tall, |ddy| > |ddx|), pins on the left/right edges
            # are ALWAYS horizontal (-1,0) / (+1,0) — never confuse top/bottom side-pins with vertical pins!
            ddx, ddy = px - cx, py - cy
            if len(pins_list) >= 3 and (max_px - min_px) > 10.0:
                if abs(px - min_px) <= 2.0:
                    pdir = (-1.0, 0.0)
                elif abs(px - max_px) <= 2.0:
                    pdir = (1.0, 0.0)
                else:
                    pdir = (0.0, 1.0 if ddy >= 0 else -1.0)
            elif abs(ddx) >= abs(ddy) and abs(ddx) > 1.0:
                pdir = (1.0 if ddx > 0 else -1.0, 0.0)
            elif abs(ddy) > 1.0:
                pdir = (0.0, 1.0 if ddy > 0 else -1.0)
            else:
                pdir = (-1.0 if idx_p == 0 else 1.0, 0.0)
            if isinstance(pin.get("rotation"), (int, float)):
                inward = (pin["rotation"] + rot) % 360
                cand = {0: (-1.0, 0.0), 90: (0.0, -1.0), 180: (1.0, 0.0), 270: (0.0, 1.0)}.get(inward)
                if cand is not None:
                    # Offline .esch2 PIN.rotation points inward while live SYS_LIB getGeometry
                    # reports outward rotation on many symbols. Ensure pdir ALWAYS points AWAY
                    # from the symbol body center (never straight into body_rect!).
                    bcx = (body_rect[0] + body_rect[2]) / 2.0
                    bcy = (body_rect[1] + body_rect[3]) / 2.0
                    dot = cand[0] * (px - bcx) + cand[1] * (py - bcy)
                    if dot < -0.5:
                        cand = (-cand[0], -cand[1])
                    pdir = cand

            p_rec = {
                "ref": ref,
                "pin": str(pin.get("num") or idx_p),
                "net": net,
                "sheet": s_no,
                "block": b_idx,
                "x": px,
                "y": py,
                "cx": cx,
                "cy": cy,
                "dir": pdir,
                "is_nc": (not net) or (net.upper() == "NC"),
            }
            sheet_pins.setdefault(s_no, []).append(p_rec)
            pts_acc.append((px, py))
            if not p_rec["is_nc"]:
                net_all_sheets.setdefault(net, set()).add(s_no)
                net_all_blocks.setdefault(net, set()).add(b_idx)

    # Canonical segment storage per sheet: `segs_by_sheet[s]` = list of `{net, x1, y1, x2, y2, label}`
    segs_by_sheet: dict[int, list[dict[str, Any]]] = {}
    terminals_by_sheet: dict[int, list[tuple[float, float, str]]] = {}  # (x, y, net) for flags & ports
    terminal_bboxes_by_sheet: dict[int, list[tuple[float, float, float, float, str]]] = {}  # visual text/symbol boxes
    flag_bboxes_by_sheet: dict[int, list[tuple[float, float, float, float, str, float, float]]] = {}  # (x1,y1,x2,y2,net,fx,fy)
    flag_positions_by_sheet: dict[int, list[tuple[float, float, str]]] = {}  # (fx, fy, net) for G_SCH9 >=15-mil spacing
    port_chevron_bboxes_by_sheet: dict[int, list[tuple[float, float, float, float, str, float, float]]] = {}  # (x1,y1,x2,y2,net,tx,ty)
    terminal_owner_block: dict[tuple[int, float, float, str], int] = {}
    flags_out: list[dict[str, Any]] = []
    ports_out: list[dict[str, Any]] = []

    def _calc_terminal_bbox(
        tx: float, ty: float, net: str, *, port_dx: int = 0, flag_kind: str = ""
    ) -> tuple[float, float, float, float]:
        if port_dx != 0:
            reach = max(_port_reach(net, 95.0), 22.0 + len(str(net)) * 6.4)
            # Keep half-height strictly < 5.0 mil so adjacent 10-mil IC pins never block each other!
            return (tx, ty - 4.4, tx + reach, ty + 4.4) if port_dx > 0 else (tx - reach, ty - 4.4, tx, ty + 4.4)
        if flag_kind == "up":
            hw = max(18.0, len(net) * 3.0)
            return (tx - hw, ty, tx + hw, ty + 20.0)
        if flag_kind == "down":
            hw = max(18.0, len(net) * 3.0)
            return (tx - hw, ty - 20.0, tx + hw, ty)
        return (tx - 6.0, ty - 6.0, tx + 6.0, ty + 6.0)

    def _physical_flag_box(tx: float, ty: float, flag_kind: str) -> tuple[float, float, float, float]:
        # Mirrors `sch_engine.py` G_SCH9/G_SCH11 flag body box with safety margin so wires/components never collide.
        if flag_kind == "down":
            return (tx - 11.0, ty - 19.0, tx + 11.0, ty + 0.5)
        return (tx - 9.0, ty - 0.5, tx + 9.0, ty + 15.0)

    def _physical_port_chevron_box(tx: float, ty: float, port_dx: int) -> tuple[float, float, float, float]:
        # Exact physical Off-Page-Connector chevron + pin stem span (1.0..16.5 mil outward, ±4.8 mil vertically).
        if port_dx > 0:
            return (tx + 0.8, ty - 4.8, tx + 16.5, ty + 4.8)
        return (tx - 16.5, ty - 4.8, tx - 0.8, ty + 4.8)

    def _record_terminal(
        s_no: int,
        tx: float,
        ty: float,
        net: str,
        *,
        port_dx: int = 0,
        flag_kind: str = "",
        block_idx: int | None = None,
    ) -> None:
        terminals_by_sheet.setdefault(s_no, []).append((tx, ty, net))
        bx1, by1, bx2, by2 = _calc_terminal_bbox(tx, ty, net, port_dx=port_dx, flag_kind=flag_kind)
        terminal_bboxes_by_sheet.setdefault(s_no, []).append((bx1, by1, bx2, by2, net))
        if flag_kind in {"up", "down"}:
            fb = _physical_flag_box(tx, ty, flag_kind)
            flag_bboxes_by_sheet.setdefault(s_no, []).append((fb[0], fb[1], fb[2], fb[3], net, tx, ty))
            flag_positions_by_sheet.setdefault(s_no, []).append((tx, ty, net))
        if port_dx != 0:
            cb = _physical_port_chevron_box(tx, ty, port_dx)
            port_chevron_bboxes_by_sheet.setdefault(s_no, []).append((cb[0], cb[1], cb[2], cb[3], net, tx, ty))
        if block_idx is not None:
            terminal_owner_block[(s_no, round(tx, 1), round(ty, 1), net)] = block_idx

    def _crossing_point_of(
        a1: tuple[float, float], a2: tuple[float, float], b1: tuple[float, float], b2: tuple[float, float], eps: float = 0.5
    ) -> tuple[float, float] | None:
        a_h = abs(a1[1] - a2[1]) < 0.05 and abs(a1[0] - a2[0]) >= 0.05
        a_v = abs(a1[0] - a2[0]) < 0.05 and abs(a1[1] - a2[1]) >= 0.05
        b_h = abs(b1[1] - b2[1]) < 0.05 and abs(b1[0] - b2[0]) >= 0.05
        b_v = abs(b1[0] - b2[0]) < 0.05 and abs(b1[1] - b2[1]) >= 0.05
        if a_h and b_v:
            hy, hx1, hx2 = a1[1], min(a1[0], a2[0]), max(a1[0], a2[0])
            vx, vy1, vy2 = b1[0], min(b1[1], b2[1]), max(b1[1], b2[1])
        elif a_v and b_h:
            hy, hx1, hx2 = b1[1], min(b1[0], b2[0]), max(b1[0], b2[0])
            vx, vy1, vy2 = a1[0], min(a1[1], a2[1]), max(a1[1], a2[1])
        else:
            return None
        if (hx1 + eps < vx < hx2 - eps) and (vy1 + eps < hy < vy2 - eps):
            return (vx, hy)
        return None

    def _seg_is_safe(
        s_no: int,
        net: str,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        allowed_refs: set[str] | None = None,
        protect_pin_runways: bool = False,
        forbid_crossings: bool = False,
        forbid_pin_zone_crossings: bool = False,
        min_parallel_gap: float = 0.0,
    ) -> bool:
        if _pt_eq((x1, y1), (x2, y2)):
            return False
        if abs(x1 - x2) >= 0.05 and abs(y1 - y2) >= 0.05:
            return False
        # 1. Must not touch ANY foreign pin tip (and always protect immediate 10-mil exit of unwired foreign pins)
        for p in sheet_pins.get(s_no, []):
            if p["net"] == net and not p["is_nc"]:
                continue
            if _point_to_seg_dist(p["x"], p["y"], x1, y1, x2, y2) < 4.5:
                return False
            if not p["is_nc"] and (s_no, p["ref"], p["pin"]) not in wired_pins:
                ex_x, ex_y = p["x"] + p["dir"][0] * 15.0, p["y"] + p["dir"][1] * 15.0
                if _point_to_seg_dist(ex_x, ex_y, x1, y1, x2, y2) < 5.5:
                    return False
            if protect_pin_runways and not p["is_nc"]:
                rx, ry = p["x"] + p["dir"][0] * 25.0, p["y"] + p["dir"][1] * 25.0
                if _point_to_seg_dist(rx, ry, x1, y1, x2, y2) < 6.0:
                    return False
        # 2. Must not touch ANY foreign flag/port
        for tx, ty, tnet in terminals_by_sheet.get(s_no, []):
            if tnet == net:
                continue
            if _point_to_seg_dist(tx, ty, x1, y1, x2, y2) < 4.5:
                return False
        # 3. Must NEVER enter or cross ANY component body interior (exact mirror of lib/lint.js L004!)
        allow = allowed_refs or set()
        own_map = sheet_own_body_rects.get(s_no, {})
        for bref, brect in sheet_body_rects.get(s_no, []):
            if bref in allow:
                # Only relax from `brect` (full pin-tip BBOX, matching lint.js L004) to `own_body_rect`
                # for a straight outward pin-exit stub starting directly on one of `bref`'s own pins
                # whose far endpoint exits strictly outside `brect`!
                # Vertical trunks and short stubs stopping inside `brect` stay blocked so L004 == 0.
                is_own_pin_exit = any(
                    p["ref"] == bref
                    and (
                        (
                            _pt_eq((p["x"], p["y"]), (x1, y1), eps=0.5)
                            and (x2 - x1) * p["dir"][0] + (y2 - y1) * p["dir"][1] > 0.5
                            and not (brect[0] - 0.5 < x2 < brect[2] + 0.5 and brect[1] - 0.5 < y2 < brect[3] + 0.5)
                        )
                        or (
                            _pt_eq((p["x"], p["y"]), (x2, y2), eps=0.5)
                            and (x1 - x2) * p["dir"][0] + (y1 - y2) * p["dir"][1] > 0.5
                            and not (brect[0] - 0.5 < x1 < brect[2] + 0.5 and brect[1] - 0.5 < y1 < brect[3] + 0.5)
                        )
                    )
                    for p in sheet_pins.get(s_no, [])
                )
                ob = own_map.get(bref, brect) if is_own_pin_exit else brect
                # Sample interior fractions (15%..85%): none may land inside body box!
                b_in = (ob[0] - 0.5, ob[1] - 0.5, ob[2] + 0.5, ob[3] + 0.5)
                for frac in (0.15, 0.35, 0.50, 0.65, 0.85):
                    sx = x1 + (x2 - x1) * frac
                    sy = y1 + (y2 - y1) * frac
                    if b_in[0] < sx < b_in[2] and b_in[1] < sy < b_in[3]:
                        return False
                # Also reject any segment crossing completely across own body
                if abs(x1 - x2) < 0.05 and ob[0] - 1.0 <= x1 <= ob[2] + 1.0:
                    if min(y1, y2) < ob[1] and max(y1, y2) > ob[3]:
                        return False
                if abs(y1 - y2) < 0.05 and ob[1] - 1.0 <= y1 <= ob[3] + 1.0:
                    if min(x1, x2) < ob[0] and max(x1, x2) > ob[2]:
                        return False
                continue
            if _seg_intersects_rect(x1, y1, x2, y2, brect, margin=6.0):
                return False
        # 4. Must not contact foreign-net wire endpoints or overlap foreign-net wire collinearly
        pin_zones = sheet_small_pin_zones.get(s_no, []) if forbid_pin_zone_crossings else []
        seg_is_v = abs(x1 - x2) < 0.05
        seg_is_h = abs(y1 - y2) < 0.05
        for ex in segs_by_sheet.get(s_no, []):
            if ex["net"] == net:
                continue
            if _segs_collinear_overlap((x1, y1), (x2, y2), (ex["x1"], ex["y1"]), (ex["x2"], ex["y2"]), eps=3.0):
                return False
            if min_parallel_gap > 0.5:
                ex_is_v = abs(ex["x1"] - ex["x2"]) < 0.05
                ex_is_h = abs(ex["y1"] - ex["y2"]) < 0.05
                if seg_is_v and ex_is_v and 0.5 < abs(x1 - ex["x1"]) < min_parallel_gap:
                    if min(max(y1, y2), max(ex["y1"], ex["y2"])) > max(min(y1, y2), min(ex["y1"], ex["y2"])) + 2.0:
                        return False
                elif seg_is_h and ex_is_h and 0.5 < abs(y1 - ex["y1"]) < min_parallel_gap:
                    if min(max(x1, x2), max(ex["x1"], ex["x2"])) > max(min(x1, x2), min(ex["x1"], ex["x2"])) + 2.0:
                        return False
            for pt in ((x1, y1), (x2, y2)):
                if _point_to_seg_dist(pt[0], pt[1], ex["x1"], ex["y1"], ex["x2"], ex["y2"]) < 3.0:
                    return False
            for pt in ((ex["x1"], ex["y1"]), (ex["x2"], ex["y2"])):
                if _point_to_seg_dist(pt[0], pt[1], x1, y1, x2, y2) < 3.0:
                    return False
            if forbid_crossings and _segs_properly_cross((x1, y1), (x2, y2), (ex["x1"], ex["y1"]), (ex["x2"], ex["y2"])):
                return False
            if pin_zones:
                cp = _crossing_point_of((x1, y1), (x2, y2), (ex["x1"], ex["y1"]), (ex["x2"], ex["y2"]))
                if cp is not None:
                    cx_p, cy_p = cp
                    if any(pz[0] <= cx_p <= pz[2] and pz[1] <= cy_p <= pz[3] for pz in pin_zones):
                        return False
        small_pzs = sheet_small_pin_zones.get(s_no, [])
        if pin_zones or (protect_pin_runways and small_pzs):
            # Also reject crossing the straight exit runway of ANY unwired foreign pin of a <=20-pin part
            # so early wires / power flags / OPCs cannot drop vertical trunks at 20..55 mil that trap
            # later horizontal stubs or force crossings (`G_SCH10_PIN_ZONE_WIRE_CROSSING`).
            runway_len = 60.0 if protect_pin_runways else 48.0
            for p_unw in sheet_pins.get(s_no, []):
                if p_unw["is_nc"] or p_unw["net"] == net or (s_no, p_unw["ref"], p_unw["pin"]) in wired_pins:
                    continue
                rx2 = p_unw["x"] + p_unw["dir"][0] * runway_len
                ry2 = p_unw["y"] + p_unw["dir"][1] * runway_len
                cp_u = _crossing_point_of((x1, y1), (x2, y2), (p_unw["x"], p_unw["y"]), (rx2, ry2))
                if cp_u is not None:
                    cx_u, cy_u = cp_u
                    if protect_pin_runways and any(
                        pz[0] <= p_unw["x"] <= pz[2] and pz[1] <= p_unw["y"] <= pz[3] for pz in small_pzs
                    ):
                        return False
                    if pin_zones and any(pz[0] <= cx_u <= pz[2] and pz[1] <= cy_u <= pz[3] for pz in pin_zones):
                        return False
        # 4b. NEVER slice through any already-placed power/GND flag symbol body (mirrors `sch_engine.py` G_SCH9/G_SCH11)!
        for fx1, fy1, fx2, fy2, _fnet, fl_x, fl_y in flag_bboxes_by_sheet.get(s_no, []):
            if math.hypot(x1 - fl_x, y1 - fl_y) <= 1.5 or math.hypot(x2 - fl_x, y2 - fl_y) <= 1.5:
                continue
            if _seg_intersects_rect(x1, y1, x2, y2, (fx1, fy1, fx2, fy2), margin=0.5):
                return False
        # 4c. NEVER slice through any already-placed PORT chevron symbol body (unconditional hard obstacle, G_SCH11)!
        for cx1, cy1, cx2, cy2, _pnet, _ptx, _pty in port_chevron_bboxes_by_sheet.get(s_no, []):
            if _seg_intersects_rect(x1, y1, x2, y2, (cx1, cy1, cx2, cy2), margin=0.2):
                return False
        # 5. In strict-runway passes, avoid slicing across already-placed foreign terminal text boxes
        if protect_pin_runways:
            for tx1, ty1, tx2, ty2, tnet in terminal_bboxes_by_sheet.get(s_no, []):
                if tnet == net:
                    continue
                if _seg_intersects_rect(x1, y1, x2, y2, (tx1, ty1, tx2, ty2), margin=0.0):
                    return False
        return True

    def _terminal_pos_is_safe(
        s_no: int,
        net: str,
        tx: float,
        ty: float,
        protect_runways: bool = False,
        port_dx: int = 0,
        flag_kind: str = "",
        physical_flag_kind: str = "",
        check_terminal_overlaps: bool = True,
        ignore_flag_pos: tuple[float, float] | None = None,
    ) -> bool:
        eff_phys_flag = physical_flag_kind or (flag_kind if flag_kind in {"up", "down"} else "")
        for p in sheet_pins.get(s_no, []):
            if _pt_eq((p["x"], p["y"]), (tx, ty), eps=3.0) and p["net"] != net:
                return False
            if not p["is_nc"] and p["net"] != net:
                # ALWAYS protect the immediate 22-mil escape pocket of unwired foreign pins so a neighbor's
                # fallback port/flag can NEVER wall off a sibling pin on the same IC edge!
                if (s_no, p["ref"], p["pin"]) not in wired_pins:
                    ex_rx, ex_ry = p["x"] + p["dir"][0] * 22.0, p["y"] + p["dir"][1] * 22.0
                    if _point_to_seg_dist(tx, ty, p["x"], p["y"], ex_rx, ex_ry) < 4.5:
                        return False
                if protect_runways:
                    rx, ry = p["x"] + p["dir"][0] * 30.0, p["y"] + p["dir"][1] * 30.0
                    if _point_to_seg_dist(tx, ty, p["x"], p["y"], rx, ry) < 4.5:
                        return False
        for ox, oy, onet in terminals_by_sheet.get(s_no, []):
            if ignore_flag_pos is not None and _pt_eq((ox, oy), ignore_flag_pos, eps=0.5):
                continue
            if _pt_eq((ox, oy), (tx, ty), eps=3.0) and onet != net:
                return False
        for ex in segs_by_sheet.get(s_no, []):
            if ex["net"] != net and _point_to_seg_dist(tx, ty, ex["x1"], ex["y1"], ex["x2"], ex["y2"]) < 3.5:
                return False
        if eff_phys_flag in {"up", "down"}:
            # Hard G_SCH9 invariant (never disabled even in relaxed text fallback!):
            # 1) >= 16 mil separation from every other power/GND flag anchor;
            for fx_e, fy_e, _fnet_e in flag_positions_by_sheet.get(s_no, []):
                if ignore_flag_pos is not None and _pt_eq((fx_e, fy_e), ignore_flag_pos, eps=0.5):
                    continue
                if math.hypot(fx_e - tx, fy_e - ty) < 16.0:
                    return False
            fbox = _physical_flag_box(tx, ty, eff_phys_flag)
            # 2) Physical VCC/GND symbol must NEVER overlap any component body;
            for _ref, brect in sheet_body_rects.get(s_no, []):
                if (
                    min(fbox[2], brect[2] + 1.0) - max(fbox[0], brect[0] - 1.0) > 0.5
                    and min(fbox[3], brect[3] + 1.0) - max(fbox[1], brect[1] - 1.0) > 0.5
                ):
                    return False
            # 2b) Mirror `sch_engine.py` G_SCH9 full-part bbox check (inset 1.5 mil; catches rotated 2-pin symbols)
            for _ref, full_b in sheet_full_part_bboxes.get(s_no, []):
                pb = (full_b[0] + 1.5, full_b[1] + 1.5, full_b[2] - 1.5, full_b[3] - 1.5)
                if pb[0] < pb[2] and pb[1] < pb[3]:
                    if (
                        min(fbox[2], pb[2]) - max(fbox[0], pb[0]) > 0.5
                        and min(fbox[3], pb[3]) - max(fbox[1], pb[1]) > 0.5
                    ):
                        return False
            # 3) Physical VCC/GND symbol must NEVER sit over any non-incident wire!
            for ex in segs_by_sheet.get(s_no, []):
                if math.hypot(ex["x1"] - tx, ex["y1"] - ty) <= 1.5 or math.hypot(ex["x2"] - tx, ex["y2"] - ty) <= 1.5:
                    continue
                if _seg_intersects_rect(ex["x1"], ex["y1"], ex["x2"], ex["y2"], fbox, margin=0.5):
                    return False
            # 4) Avoid landing directly in front of unwired sibling horizontal pin exit runways
            if protect_runways:
                for p in sheet_pins.get(s_no, []):
                    if p["is_nc"] or p["net"] == net or abs(p["dir"][0]) < 0.5:
                        continue
                    rx2 = p["x"] + p["dir"][0] * 35.0
                    if _seg_intersects_rect(p["x"], p["y"], rx2, p["y"], fbox, margin=0.0):
                        return False
        if port_dx != 0:
            # Hard G_SCH11 invariant (never disabled even in relaxed fallback passes!):
            # Physical PORT chevron symbol must NEVER sit over any non-incident wire!
            cbox = _physical_port_chevron_box(tx, ty, port_dx)
            for ex in segs_by_sheet.get(s_no, []):
                if math.hypot(ex["x1"] - tx, ex["y1"] - ty) <= 1.5 or math.hypot(ex["x2"] - tx, ex["y2"] - ty) <= 1.5:
                    continue
                if _seg_intersects_rect(ex["x1"], ex["y1"], ex["x2"], ex["y2"], cbox, margin=0.2):
                    return False
        if port_dx != 0 or flag_kind:
            px1, py1, px2, py2 = _calc_terminal_bbox(tx, ty, net, port_dx=port_dx, flag_kind=flag_kind)
            body_pad_x = 2.0
            body_pad_y = 3.0 if port_dx != 0 else 2.0
            # For OPC ports, check the actual text+chevron span against ALL part full bboxes (incl. 2-pin passives!)
            if port_dx != 0:
                tx1, tx2 = (tx + 12.0, px2) if port_dx > 0 else (px1, tx - 12.0)
                for _ref, brect in sheet_full_part_bboxes.get(s_no, []):
                    if (
                        min(tx2, brect[2] + body_pad_x) - max(tx1, brect[0] - body_pad_x) > 0.5
                        and min(py2 + body_pad_y, brect[3] + body_pad_y) - max(py1 - body_pad_y, brect[1] - body_pad_y) > 0.5
                    ):
                        return False
            else:
                for _ref, brect in sheet_body_rects.get(s_no, []):
                    if (
                        min(px2, brect[2] + body_pad_x) - max(px1, brect[0] - body_pad_x) > 0.5
                        and min(py2, brect[3] + body_pad_y) - max(py1, brect[1] - body_pad_y) > 0.5
                    ):
                        return False
            if check_terminal_overlaps:
                for ox1, oy1, ox2, oy2, _onet in terminal_bboxes_by_sheet.get(s_no, []):
                    if min(px2, ox2) - max(px1, ox1) > 1.5 and min(py2, oy2) - max(py1, oy1) > 1.5:
                        return False
                # Also prevent OPC/flag text from landing directly across existing wires (e.g. vertical trunks!)
                text_rect = (
                    (tx + 4.0, py1, px2, py2)
                    if port_dx > 0
                    else (
                        (px1, py1, tx - 4.0, py2)
                        if port_dx < 0
                        else ((px1, py1 + 2.0, px2, py2) if flag_kind == "up" else (px1, py1, px2, py2 - 2.0))
                    )
                )
                for ex in segs_by_sheet.get(s_no, []):
                    if ex["net"] == net and (
                        _pt_eq((ex["x1"], ex["y1"]), (tx, ty), eps=1.0)
                        or _pt_eq((ex["x2"], ex["y2"]), (tx, ty), eps=1.0)
                    ):
                        continue
                    if _seg_intersects_rect(ex["x1"], ex["y1"], ex["x2"], ex["y2"], text_rect, margin=0.0):
                        return False
        return True

    def _add_segment_with_t_splits(s_no: int, net: str, x1: float, y1: float, x2: float, y2: float, label: bool = False) -> None:
        if _pt_eq((x1, y1), (x2, y2)):
            return
        segs = segs_by_sheet.setdefault(s_no, [])
        # Split any existing same-net segment if our new endpoints land in its interior
        new_segs_list: list[dict[str, Any]] = []
        for ex in segs:
            if ex["net"] != net:
                new_segs_list.append(ex)
                continue
            splits: list[tuple[float, float]] = []
            for pt in ((x1, y1), (x2, y2)):
                if (
                    not _pt_eq(pt, (ex["x1"], ex["y1"]))
                    and not _pt_eq(pt, (ex["x2"], ex["y2"]))
                    and _point_to_seg_dist(pt[0], pt[1], ex["x1"], ex["y1"], ex["x2"], ex["y2"]) < 0.05
                ):
                    splits.append(pt)
            if not splits:
                new_segs_list.append(ex)
            else:
                pts_chain = [(ex["x1"], ex["y1"]), *splits, (ex["x2"], ex["y2"])]
                pts_chain.sort(key=lambda q: math.hypot(q[0] - ex["x1"], q[1] - ex["y1"]))
                for k_i in range(len(pts_chain) - 1):
                    pa_s, pb_s = pts_chain[k_i], pts_chain[k_i + 1]
                    if not _pt_eq(pa_s, pb_s):
                        new_segs_list.append(
                            {
                                "net": net,
                                "x1": pa_s[0],
                                "y1": pa_s[1],
                                "x2": pb_s[0],
                                "y2": pb_s[1],
                                "label": ex["label"] if k_i == 0 else False,
                            }
                        )
        segs_by_sheet[s_no] = new_segs_list

        # Also split our NEW segment at any existing same-net endpoint or same-net pin tip lying in its interior
        interior_pts: list[tuple[float, float]] = []
        for ex in segs_by_sheet[s_no]:
            if ex["net"] != net:
                continue
            for pt in ((ex["x1"], ex["y1"]), (ex["x2"], ex["y2"])):
                if (
                    not _pt_eq(pt, (x1, y1))
                    and not _pt_eq(pt, (x2, y2))
                    and _point_to_seg_dist(pt[0], pt[1], x1, y1, x2, y2) < 0.05
                ):
                    if not any(_pt_eq(pt, q) for q in interior_pts):
                        interior_pts.append(pt)
        for p in sheet_pins.get(s_no, []):
            if p["net"] == net and not p["is_nc"]:
                pt = (p["x"], p["y"])
                if (
                    not _pt_eq(pt, (x1, y1))
                    and not _pt_eq(pt, (x2, y2))
                    and _point_to_seg_dist(pt[0], pt[1], x1, y1, x2, y2) < 0.05
                ):
                    if not any(_pt_eq(pt, q) for q in interior_pts):
                        interior_pts.append(pt)

        chain = [(x1, y1), *interior_pts, (x2, y2)]
        chain.sort(key=lambda q: math.hypot(q[0] - x1, q[1] - y1))
        for k_i in range(len(chain) - 1):
            pa_s, pb_s = chain[k_i], chain[k_i + 1]
            if not _pt_eq(pa_s, pb_s):
                # Avoid duplicate exact segment
                dup = any(
                    ex["net"] == net
                    and (
                        (_pt_eq((ex["x1"], ex["y1"]), pa_s) and _pt_eq((ex["x2"], ex["y2"]), pb_s))
                        or (_pt_eq((ex["x1"], ex["y1"]), pb_s) and _pt_eq((ex["x2"], ex["y2"]), pa_s))
                    )
                    for ex in segs_by_sheet[s_no]
                )
                if not dup:
                    segs_by_sheet[s_no].append(
                        {
                            "net": net,
                            "x1": pa_s[0],
                            "y1": pa_s[1],
                            "x2": pb_s[0],
                            "y2": pb_s[1],
                            "label": label if k_i == 0 else False,
                        }
                    )

    def _clean_candidate_poly(pts: list[tuple[float, float]]) -> list[tuple[float, float]] | None:
        dedup: list[tuple[float, float]] = [pts[0]]
        for pt in pts[1:]:
            if not _pt_eq(pt, dedup[-1]):
                dedup.append(pt)
        if len(dedup) < 2:
            return None
        for i_k in range(1, len(dedup) - 1):
            v1x, v1y = dedup[i_k][0] - dedup[i_k - 1][0], dedup[i_k][1] - dedup[i_k - 1][1]
            v2x, v2y = dedup[i_k + 1][0] - dedup[i_k][0], dedup[i_k + 1][1] - dedup[i_k][1]
            if v1x * v2x + v1y * v2y < -0.01:
                return None
        clean: list[tuple[float, float]] = [dedup[0]]
        for pt in dedup[1:]:
            if len(clean) >= 2:
                p0, p1 = clean[-2], clean[-1]
                same_x = abs(p0[0] - p1[0]) < 0.05 and abs(p1[0] - pt[0]) < 0.05
                same_y = abs(p0[1] - p1[1]) < 0.05 and abs(p1[1] - pt[1]) < 0.05
                if same_x or same_y:
                    clean[-1] = pt
                    continue
            clean.append(pt)
        for i_s in range(len(clean) - 1):
            for j_s in range(i_s - 1):
                if _segs_collinear_overlap(clean[i_s], clean[i_s + 1], clean[j_s], clean[j_s + 1], eps=0.5):
                    return None
        return clean

    def _score_candidate_poly(
        s_no: int,
        net: str,
        clean: list[tuple[float, float]],
    ) -> float:
        """Score a valid candidate polyline heavily penalizing wire crossings & tight parallel tracks."""
        pin_zones = sheet_small_pin_zones.get(s_no, [])
        existing = segs_by_sheet.get(s_no, [])
        cross_cost = 0.0
        par_cost = 0.0
        total_len = 0.0
        bends = max(0, len(clean) - 2)
        for i_s in range(len(clean) - 1):
            a_p, b_p = clean[i_s], clean[i_s + 1]
            total_len += math.hypot(b_p[0] - a_p[0], b_p[1] - a_p[1])
            is_int = 0 < i_s < len(clean) - 2
            a_v = abs(a_p[0] - b_p[0]) < 0.05
            a_h = abs(a_p[1] - b_p[1]) < 0.05
            for ex in existing:
                if ex["net"] == net:
                    continue
                cp = _crossing_point_of(a_p, b_p, (ex["x1"], ex["y1"]), (ex["x2"], ex["y2"]))
                if cp is not None:
                    in_pz = any(pz[0] <= cp[0] <= pz[2] and pz[1] <= cp[1] <= pz[3] for pz in pin_zones)
                    cross_cost += 6000.0 if in_pz else 1200.0
                elif is_int:
                    ex_v = abs(ex["x1"] - ex["x2"]) < 0.05
                    ex_h = abs(ex["y1"] - ex["y2"]) < 0.05
                    if a_v and ex_v and 0.5 < abs(a_p[0] - ex["x1"]) < 20.0:
                        if min(max(a_p[1], b_p[1]), max(ex["y1"], ex["y2"])) > max(min(a_p[1], b_p[1]), min(ex["y1"], ex["y2"])) + 2.0:
                            par_cost += 250.0
                    elif a_h and ex_h and 0.5 < abs(a_p[1] - ex["y1"]) < 20.0:
                        if min(max(a_p[0], b_p[0]), max(ex["x1"], ex["x2"])) > max(min(a_p[0], b_p[0]), min(ex["x1"], ex["x2"])) + 2.0:
                            par_cost += 250.0
        return cross_cost + par_cost + bends * 18.0 + total_len

    def _try_commit_poly(
        s_no: int,
        net: str,
        pts: list[tuple[float, float]],
        allowed_refs: set[str],
        label: bool = False,
        protect_runways: bool = True,
        forbid_crossings: bool = False,
        forbid_pin_zone_crossings: bool = False,
        min_parallel_gap: float = 0.0,
    ) -> bool:
        clean = _clean_candidate_poly(pts)
        if clean is None:
            return False

        for i_s in range(len(clean) - 1):
            a_p, b_p = clean[i_s], clean[i_s + 1]
            # Apply parallel-channel pitch (`>= 20 mil`) on interior channel segments, not pin-touching stubs
            eff_gap = min_parallel_gap if (0 < i_s < len(clean) - 2) else 0.0
            if not _seg_is_safe(
                s_no,
                net,
                a_p[0],
                a_p[1],
                b_p[0],
                b_p[1],
                allowed_refs=allowed_refs,
                protect_pin_runways=protect_runways,
                forbid_crossings=forbid_crossings,
                forbid_pin_zone_crossings=forbid_pin_zone_crossings,
                min_parallel_gap=eff_gap,
            ):
                return False

        for i_s in range(len(clean) - 1):
            a_p, b_p = clean[i_s], clean[i_s + 1]
            _add_segment_with_t_splits(s_no, net, a_p[0], a_p[1], b_p[0], b_p[1], label=(label and i_s == 0))
        return True

    def _try_route_pair(
        s_no: int,
        net: str,
        pa: dict[str, Any],
        pb: dict[str, Any],
        label: bool = False,
    ) -> bool:
        ax, ay = pa["x"], pa["y"]
        bx, by = pb["x"], pb["y"]
        pre_a, gax, gay = _pin_grid5_escape(ax, ay, pa["dir"][0], pa["dir"][1])
        pre_b, gbx, gby = _pin_grid5_escape(bx, by, pb["dir"][0], pb["dir"][1])
        suf_b = list(reversed(pre_b))
        eax = _snap5(gax + pa["dir"][0] * 20.0)
        eay = _snap5(gay + pa["dir"][1] * 20.0)
        ebx = _snap5(gbx + pb["dir"][0] * 20.0)
        eby = _snap5(gby + pb["dir"][1] * 20.0)
        allow = {pa["ref"], pb["ref"]}
        candidates: list[list[tuple[float, float]]] = []

        # 1. Direct collinear connection (when pins face each other cleanly)
        if abs(ax - bx) < 0.05 or abs(ay - by) < 0.05:
            candidates.append([(ax, ay), (bx, by)])

        # 2. Direct L-routes (respecting natural pin exit direction; step onto 5-grid if half-grid pins)
        if _is_on_grid5(ax) and _is_on_grid5(ay) and _is_on_grid5(bx) and _is_on_grid5(by):
            candidates.append([(ax, ay), (bx, ay), (bx, by)])
            candidates.append([(ax, ay), (ax, by), (bx, by)])
        else:
            candidates.append([*pre_a, (gbx, gay), *suf_b])
            candidates.append([*pre_a, (gax, gby), *suf_b])
            candidates.append([(ax, ay), (bx, ay), (bx, by)])
            candidates.append([(ax, ay), (ax, by), (bx, by)])

        # 3. Outward-exit L & Z routes between 5-grid `(eax, eay)` and `(ebx, eby)`
        candidates.append([*pre_a, (eax, eay), (ebx, eby), *suf_b])
        candidates.append([*pre_a, (eax, eay), (ebx, eay), (ebx, eby), *suf_b])
        candidates.append([*pre_a, (eax, eay), (eax, eby), (ebx, eby), *suf_b])
        mid_x = _snap10(0.5 * (eax + ebx))
        mid_y = _snap10(0.5 * (eay + eby))
        candidates.append([*pre_a, (eax, eay), (mid_x, eay), (mid_x, eby), (ebx, eby), *suf_b])
        candidates.append([*pre_a, (eax, eay), (eax, mid_y), (ebx, mid_y), (ebx, eby), *suf_b])

        # 4. Clean detour channels spaced at >= 20 mil pitch outside bodies & pin zones
        eax_out = _snap5(gax + pa["dir"][0] * 55.0)
        eay_out = _snap5(gay + pa["dir"][1] * 55.0)
        ebx_out = _snap5(gbx + pb["dir"][0] * 55.0)
        eby_out = _snap5(gby + pb["dir"][1] * 55.0)
        candidates.append([*pre_a, (eax_out, eay_out), (ebx_out, eay_out), (ebx_out, eby_out), *suf_b])
        candidates.append([*pre_a, (eax_out, eay_out), (eax_out, eby_out), (ebx_out, eby_out), *suf_b])
        for off in (40.0, -40.0, 60.0, -60.0, 80.0, -80.0, 100.0, -100.0, 120.0, -120.0, 150.0, -150.0, 180.0, -180.0):
            oy = _snap5(eay + off)
            ox = _snap5(eax + off)
            candidates.append([*pre_a, (eax, eay), (eax, oy), (ebx, oy), (ebx, eby), *suf_b])
            candidates.append([*pre_a, (eax, eay), (ox, eay), (ox, eby), (ebx, eby), *suf_b])
            candidates.append([*pre_a, (eax_out, eay_out), (eax_out, oy), (ebx_out, oy), (ebx_out, eby_out), *suf_b])
            candidates.append([*pre_a, (eax_out, eay_out), (ox, eay_out), (ox, eby_out), (ebx_out, eby_out), *suf_b])

        def _pick_best_candidate(
            cands: list[list[tuple[float, float]]],
            *,
            protect_runways: bool,
            forbid_crossings: bool,
            forbid_pin_zone_crossings: bool,
            min_parallel_gap: float,
        ) -> list[tuple[float, float]] | None:
            best_poly: list[tuple[float, float]] | None = None
            best_sc = float("inf")
            for cand in cands:
                clean = _clean_candidate_poly(cand)
                if clean is None:
                    continue
                ok = True
                for i_s in range(len(clean) - 1):
                    a_p, b_p = clean[i_s], clean[i_s + 1]
                    eff_gap = min_parallel_gap if (0 < i_s < len(clean) - 2) else 0.0
                    if not _seg_is_safe(
                        s_no, net, a_p[0], a_p[1], b_p[0], b_p[1],
                        allowed_refs=allow,
                        protect_pin_runways=protect_runways,
                        forbid_crossings=forbid_crossings,
                        forbid_pin_zone_crossings=forbid_pin_zone_crossings,
                        min_parallel_gap=eff_gap,
                    ):
                        ok = False
                        break
                if not ok:
                    continue
                sc = _score_candidate_poly(s_no, net, clean)
                if sc < best_sc:
                    best_sc = sc
                    best_poly = clean
                    if sc <= 120.0:
                        break
            return best_poly

        # Prefer: (1) zero crossings + >=20mil pitch -> (2) zero crossings -> (3) zero pin-zone crossings + >=20mil pitch -> (4) zero pin-zone crossings!
        for fc, fpz, pgap in (
            (True, True, 20.0),
            (True, True, 0.0),
            (False, True, 20.0),
            (False, True, 0.0),
            (False, False, 0.0),
        ):
            chosen = _pick_best_candidate(
                candidates, protect_runways=True, forbid_crossings=fc, forbid_pin_zone_crossings=fpz, min_parallel_gap=pgap
            )
            if chosen is not None:
                for i_s in range(len(chosen) - 1):
                    a_p, b_p = chosen[i_s], chosen[i_s + 1]
                    _add_segment_with_t_splits(s_no, net, a_p[0], a_p[1], b_p[0], b_p[1], label=False)
                return True
        if frozenset((physical_endpoint(pa), physical_endpoint(pb))) in requested_links:
            for fc, fpz in ((True, True), (False, True), (False, False)):
                chosen = _pick_best_candidate(
                    candidates, protect_runways=False, forbid_crossings=fc, forbid_pin_zone_crossings=fpz, min_parallel_gap=0.0
                )
                if chosen is not None:
                    for i_s in range(len(chosen) - 1):
                        a_p, b_p = chosen[i_s], chosen[i_s + 1]
                        _add_segment_with_t_splits(s_no, net, a_p[0], a_p[1], b_p[0], b_p[1], label=False)
                    return True
            for reach in (5.0, 10.0, 25.0, 45.0, 60.0):
                start = (_snap5(gax + pa["dir"][0] * reach), _snap5(gay + pa["dir"][1] * reach))
                finish = (_snap5(gbx + pb["dir"][0] * reach), _snap5(gby + pb["dir"][1] * reach))
                for offset in (25.0, -25.0, 45.0, -45.0, 65.0, -65.0, 100.0, -100.0):
                    lane = _snap5(mid_y + offset)
                    detour = [*pre_a, start, (start[0], lane), (finish[0], lane), finish, *suf_b]
                    if _try_commit_poly(s_no, net, detour, allowed_refs=allow, protect_runways=False, forbid_pin_zone_crossings=True):
                        return True
                for offset in (25.0, -25.0, 45.0, -45.0, 65.0, -65.0, 100.0, -100.0):
                    lane = _snap5(mid_y + offset)
                    detour = [*pre_a, start, (start[0], lane), (finish[0], lane), finish, *suf_b]
                    if _try_commit_poly(s_no, net, detour, allowed_refs=allow, protect_runways=False):
                        return True
        return False

    wired_pins: set[tuple[int, str, str]] = set()
    dense_ic_opc_min_stub: dict[tuple[int, str, int], float] = {}
    direct_wired_nets = 0
    total_intra_block_signal_nets = 0
    shared_comb_buses = 0

    for b_idx, (placement, buck) in (buck_blocks or {}).items():
        s_no = int(norm_blocks[b_idx]["sheet"])
        points: dict[str, dict[str, Any]] = {ref: {} for ref in placement}
        for p in sheet_pins[s_no]:
            if p["ref"] in points:
                points[p["ref"]][p["pin"]] = p
                wired_pins.add((s_no, p["ref"], p["pin"]))
        wires, flags, ports = buck_block_wires(buck, points)
        for net, vertices in wires:
            for a, b in zip(vertices, vertices[1:], strict=False):
                _add_segment_with_t_splits(s_no, net, *a, *b)
            block_extents[b_idx].extend(vertices)
        for net, (x, y) in flags:
            flags_out.append({"net": net, "sheet": s_no, "at": [x, y], "kind": "down"})
            _record_terminal(s_no, x, y, net, flag_kind="down")
            block_extents[b_idx].append((x, y - 24))
        for net, (x, y), kind, dx in ports:
            ports_out.append({"net": net, "sheet": s_no, "at": [x, y], "kind": kind, "direction": [dx, 0]})
            _record_terminal(s_no, x, y, net, port_dx=dx)
            block_extents[b_idx].append((x + dx * _port_reach(net, 125.0), y))
        local_nets = {net for net, _ in wires if not is_gnd_down_fn(net)}
        direct_wired_nets += len(local_nets)
        total_intra_block_signal_nets += len(local_nets)

    for b_idx, (placement, ctopo) in (carbon_blocks or {}).items():
        s_no = int(norm_blocks[b_idx]["sheet"])
        points = {ref: {} for ref in placement}
        cand_wired: list[tuple[int, str, str]] = []
        for p in sheet_pins[s_no]:
            if p["ref"] in points:
                points[p["ref"]][p["pin"]] = p
                cand_wired.append((s_no, p["ref"], p["pin"]))
        cwires, cflags, cports = carbon_block_wires(ctopo, points)

        # General safety guard: verify template wires never touch a foreign-net pin or cut across a symbol body
        # (e.g., when a custom or live SYS_LIB symbol places pins on different sides than the template assumed).
        # If any segment collides, reject the template wiring cleanly so Phases A-D route this block collision-free!
        template_safe = True
        own_rects_s = sheet_own_body_rects.get(s_no, {})
        pins_s = sheet_pins.get(s_no, [])
        for net, vertices in cwires:
            segs_chk: list[tuple[tuple[float, float], tuple[float, float]]] = []
            for a, b in zip(vertices, vertices[1:], strict=False):
                if abs(a[0] - b[0]) >= 0.05 and abs(a[1] - b[1]) >= 0.05:
                    mid = (b[0], a[1])
                    segs_chk.append((a, mid))
                    segs_chk.append((mid, b))
                elif not _pt_eq(a, b):
                    segs_chk.append((a, b))
            for a, b in segs_chk:
                for p_chk in pins_s:
                    if p_chk["net"] == net and not p_chk["is_nc"]:
                        continue
                    if _point_to_seg_dist(p_chk["x"], p_chk["y"], a[0], a[1], b[0], b[1]) < 4.0:
                        template_safe = False
                        break
                if not template_safe:
                    break
                for _bref, ob in own_rects_s.items():
                    if ob[2] - ob[0] <= 6.0 or ob[3] - ob[1] <= 6.0:
                        continue
                    if abs(a[0] - b[0]) < 0.05 and (ob[0] + 1.5 < a[0] < ob[2] - 1.5):
                        if min(a[1], b[1]) < ob[3] - 1.5 and max(a[1], b[1]) > ob[1] + 1.5:
                            template_safe = False
                            break
                    elif abs(a[1] - b[1]) < 0.05 and (ob[1] + 1.5 < a[1] < ob[3] - 1.5):
                        if min(a[0], b[0]) < ob[2] - 1.5 and max(a[0], b[0]) > ob[0] + 1.5:
                            template_safe = False
                            break
                if not template_safe:
                    break
            if not template_safe:
                break

        if template_safe and cflags:
            # Also validate template flags against each other, existing flags, and component bodies (G_SCH9).
            all_c_segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
            for _net_w, vertices in cwires:
                for a, b in zip(vertices, vertices[1:], strict=False):
                    if abs(a[0] - b[0]) >= 0.05 and abs(a[1] - b[1]) >= 0.05:
                        mid = (b[0], a[1])
                        all_c_segs.append((a, mid))
                        all_c_segs.append((mid, b))
                    elif not _pt_eq(a, b):
                        all_c_segs.append((a, b))
            for idx_fa, (_fna, (fax, fay), fka) in enumerate(cflags):
                if not template_safe:
                    break
                for _fnb, (fbx, fby), _fkb in cflags[idx_fa + 1 :]:
                    if math.hypot(fax - fbx, fay - fby) < 16.0:
                        template_safe = False
                        break
                if not template_safe:
                    break
                for ex_fx, ex_fy, _ex_fn in flag_positions_by_sheet.get(s_no, []):
                    if math.hypot(fax - ex_fx, fay - ex_fy) < 16.0:
                        template_safe = False
                        break
                if not template_safe:
                    break
                fbox_c = _physical_flag_box(fax, fay, fka)
                for _ref_fb, full_b in sheet_full_part_bboxes.get(s_no, []):
                    pb = (full_b[0] + 1.5, full_b[1] + 1.5, full_b[2] - 1.5, full_b[3] - 1.5)
                    if pb[0] < pb[2] and pb[1] < pb[3]:
                        if (
                            min(fbox_c[2], pb[2]) - max(fbox_c[0], pb[0]) > 0.5
                            and min(fbox_c[3], pb[3]) - max(fbox_c[1], pb[1]) > 0.5
                        ):
                            template_safe = False
                            break
                if not template_safe:
                    break
                for sa_p, sb_p in all_c_segs:
                    if math.hypot(sa_p[0] - fax, sa_p[1] - fay) <= 1.5 or math.hypot(sb_p[0] - fax, sb_p[1] - fay) <= 1.5:
                        continue
                    if _seg_intersects_rect(sa_p[0], sa_p[1], sb_p[0], sb_p[1], fbox_c, margin=0.5):
                        template_safe = False
                        break

        if not template_safe:
            continue

        wired_pins.update(cand_wired)
        for net, vertices in cwires:
            for a, b in zip(vertices, vertices[1:], strict=False):
                if abs(a[0] - b[0]) >= 0.05 and abs(a[1] - b[1]) >= 0.05:
                    mid = (b[0], a[1])
                    _add_segment_with_t_splits(s_no, net, *a, *mid)
                    _add_segment_with_t_splits(s_no, net, *mid, *b)
                    block_extents[b_idx].append(mid)
                else:
                    _add_segment_with_t_splits(s_no, net, *a, *b)
            block_extents[b_idx].extend(vertices)
        for net, (x, y), kind in cflags:
            flags_out.append({"net": net, "sheet": s_no, "at": [x, y], "kind": kind})
            _record_terminal(s_no, x, y, net, flag_kind=kind)
            block_extents[b_idx].append((x, y + (24 if kind == "up" else -24)))
        for net, (x, y), kind, dx in cports:
            ports_out.append({"net": net, "sheet": s_no, "at": [x, y], "kind": kind, "direction": [dx, 0]})
            _record_terminal(s_no, x, y, net, port_dx=dx)
            block_extents[b_idx].append((x + dx * _port_reach(net, 95.0), y))
        local_nets = {net for net, _ in cwires if not is_gnd_down_fn(net)}
        direct_wired_nets += len(local_nets)
        total_intra_block_signal_nets += len(local_nets)

    # --- Phase A: Shared Horizontal Power / GND Comb Buses (Decoupling Banks & Aligned Vertical Shunts!) ---
    for s_no, pins_on_sheet in sorted(sheet_pins.items()):
        # Group aligned vertical power/GND pins by `(block, net, round(y, 1))`
        rail_rows: dict[tuple[int, str, float, str], list[dict[str, Any]]] = {}
        for p in pins_on_sheet:
            if p["is_nc"] or (s_no, p["ref"], p["pin"]) in wired_pins:
                continue
            net = p["net"]
            dx_p, dy_p = p["dir"]
            if abs(dy_p) < 0.5:
                continue
            if is_gnd_down_fn(net) and dy_p < -0.5:
                rail_rows.setdefault((p["block"], net, round(p["y"], 1), "down"), []).append(p)
            elif (powers_dict.get(net) == "up" or is_power_up_fn(net)) and dy_p > 0.5:
                rail_rows.setdefault((p["block"], net, round(p["y"], 1), "up"), []).append(p)

        for (b_idx, net, row_y, kind), rpins in sorted(rail_rows.items()):
            if len(rpins) < 2:
                continue
            rpins.sort(key=lambda item: item["x"])
            # Split into contiguous clusters within `dx <= 180 mil`
            clusters: list[list[dict[str, Any]]] = [[rpins[0]]]
            for p_it in rpins[1:]:
                if p_it["x"] - clusters[-1][-1]["x"] <= 180.0:
                    clusters[-1].append(p_it)
                else:
                    clusters.append([p_it])

            for cl in clusters:
                if len(cl) < 2:
                    continue
                # Leave single-component dense vertical IC edges with intervening foreign pins (e.g., 10-mil pitch
                # 4-sided LQFP/QFN top/bottom edges) to Phase B.9, which routes comb flags strictly outside pin columns!
                if len({p["ref"] for p in cl}) == 1:
                    ic_only_ref = cl[0]["ref"]
                    has_dense_foreign_on_edge = any(
                        fp["ref"] == ic_only_ref
                        and not fp["is_nc"]
                        and fp["net"] != net
                        and abs(fp["y"] - row_y) <= 2.0
                        and any(abs(fp["x"] - cp["x"]) <= 25.0 for cp in cl)
                        for fp in pins_on_sheet
                    )
                    if has_dense_foreign_on_edge:
                        continue
                bus_y = _snap10(row_y + (20.0 if kind == "up" else -20.0))
                allow_refs = {p["ref"] for p in cl}
                # Check all vertical drops + horizontal bus segments are collision-free
                all_ok = True
                for p in cl:
                    if not _seg_is_safe(s_no, net, p["x"], p["y"], p["x"], bus_y, allowed_refs=allow_refs):
                        all_ok = False
                        break
                if all_ok:
                    for i_c in range(len(cl) - 1):
                        if not _seg_is_safe(s_no, net, cl[i_c]["x"], bus_y, cl[i_c + 1]["x"], bus_y, allowed_refs=allow_refs):
                            all_ok = False
                            break
                flag_x = _snap5(cl[0]["x"])
                flag_y = _snap10(bus_y + (10.0 if kind == "up" else -10.0))
                need_hx = abs(flag_x - cl[0]["x"]) > 0.05
                if (
                    all_ok
                    and (not need_hx or _seg_is_safe(s_no, net, cl[0]["x"], bus_y, flag_x, bus_y, allowed_refs=allow_refs))
                    and _seg_is_safe(s_no, net, flag_x, bus_y, flag_x, flag_y, allowed_refs=allow_refs)
                    and _terminal_pos_is_safe(s_no, net, flag_x, flag_y, flag_kind=kind)
                ):
                    for p in cl:
                        _add_segment_with_t_splits(s_no, net, p["x"], p["y"], p["x"], bus_y, label=False)
                        wired_pins.add((s_no, p["ref"], p["pin"]))
                    for i_c in range(len(cl) - 1):
                        _add_segment_with_t_splits(s_no, net, cl[i_c]["x"], bus_y, cl[i_c + 1]["x"], bus_y, label=False)
                    if need_hx:
                        _add_segment_with_t_splits(s_no, net, cl[0]["x"], bus_y, flag_x, bus_y, label=False)
                    _add_segment_with_t_splits(s_no, net, flag_x, bus_y, flag_x, flag_y, label=False)
                    flags_out.append({"net": net, "sheet": s_no, "at": [flag_x, flag_y], "kind": kind})
                    _record_terminal(s_no, flag_x, flag_y, net, flag_kind=kind)
                    block_extents.setdefault(b_idx, []).append((flag_x, flag_y + (25.0 if kind == "up" else -25.0)))
                    shared_comb_buses += 1

        # Phase A2: Vertical Shared Rail Comb Buses on IC power/GND pin columns (e.g., `U3.3` VDD/VSS stacks!)
        vert_rail_cols: dict[tuple[int, str, float, float, str], list[dict[str, Any]]] = {}
        for p in pins_on_sheet:
            if p["is_nc"] or (s_no, p["ref"], p["pin"]) in wired_pins:
                continue
            net = p["net"]
            dx_p, dy_p = p["dir"]
            if abs(dx_p) < 0.5:
                continue
            if is_gnd_down_fn(net):
                vert_rail_cols.setdefault((p["block"], net, round(p["x"], 1), dx_p, "down"), []).append(p)
            elif powers_dict.get(net) == "up" or is_power_up_fn(net):
                vert_rail_cols.setdefault((p["block"], net, round(p["x"], 1), dx_p, "up"), []).append(p)

        for (b_idx, net, col_x, dx_p, kind), cpins in sorted(vert_rail_cols.items()):
            if len(cpins) < 2:
                continue
            cpins.sort(key=lambda item: item["y"])
            # Split into contiguous vertical runs (adjacent pins within <= 120 mil and NO foreign-net pin in between)
            vclusters: list[list[dict[str, Any]]] = [[cpins[0]]]
            for p_it in cpins[1:]:
                prev_y = vclusters[-1][-1]["y"]
                has_foreign_between = any(
                    not fp["is_nc"]
                    and fp["net"] != net
                    and abs(fp["x"] - col_x) < 2.0
                    and prev_y < fp["y"] < p_it["y"]
                    for fp in pins_on_sheet
                )
                if (p_it["y"] - prev_y <= 120.0) and not has_foreign_between:
                    vclusters[-1].append(p_it)
                else:
                    vclusters.append([p_it])
            # Count distinct positive power rails sharing this `(block, col_x, dx_p)` edge so
            # multi-rail `power: true` units receive distinct horizontal spacing columns per rail
            # and never trigger `G_SCH9_FLAG_COLLISION`.
            col_pos_rails = sorted({
                k_net for (k_b, k_net, k_x, k_dx, k_kind), k_pins in vert_rail_cols.items()
                if k_b == b_idx and k_x == col_x and k_dx == dx_p and k_kind == "up" and len(k_pins) >= 2
            })
            multi_pos_col = (kind == "up" and len(col_pos_rails) >= 2)
            pos_col_step = (
                _snap10(min(95.0, max(60.0, max(len(rn) for rn in col_pos_rails) * 5.2 + 16.0)))
                if multi_pos_col
                else 15.0
            )
            pos_rail_order = sorted(
                col_pos_rails,
                key=lambda rn: -max(p["y"] for p in vert_rail_cols[(b_idx, rn, col_x, dx_p, "up")]),
            ) if multi_pos_col else []
            pos_slot = pos_rail_order.index(net) if multi_pos_col else 0
            # Keep vertical comb trunk tightly close to the IC pin edge (`+25..55 mil`) so multi-rail
            # high-pin-count power units (e.g. 315-ball LPDDR5) NEVER emit 40+ ultra-long horizontal
            # comb wires; stagger only a SINGLE top horizontal tap wire to each rail's power flag!
            col_bus_cands = (25.0, 35.0, 45.0, 55.0) if multi_pos_col else (25.0, 40.0, 55.0, 70.0)
            for cl in vclusters:
                if len(cl) < 2:
                    continue
                # Never park an inline comb T-flag/GND-flag right in front of signal/opposite-rail pins
                # sitting ahead on the same `(col_x, dx_p)` edge, OR on a dense >=4-rail power bank edge
                # (where Phase C routes all rails as parallel zero-crossing horizontal ports; tying 2+ pins
                # locally with a horizontal port keeps the corridor 100% clear!).
                col_all_pos_rails = {
                    fp["net"]
                    for fp in pins_on_sheet
                    if not fp["is_nc"]
                    and abs(fp["x"] - col_x) < 2.0
                    and (fp["dir"][0] * dx_p > 0.5)
                    and not is_gnd_down_fn(fp["net"])
                    and (powers_dict.get(fp["net"]) == "up" or is_power_up_fn(fp["net"]))
                }
                if kind == "up" and len(col_all_pos_rails) >= 4:
                    allow_refs_mr = {p["ref"] for p in cl}
                    tie_x_mr = _snap5(col_x + dx_p * 20.0)
                    anchor_y_mr = cl[-1]["y"]
                    p_dx_mr = 1 if dx_p > 0 else -1
                    for port_ext_mr in (25.0, 35.0, 45.0, 60.0, 85.0):
                        tx_mr = _snap5(tie_x_mr + dx_p * port_ext_mr)
                        ok_mr = (
                            all(
                                _seg_is_safe(s_no, net, p["x"], p["y"], tie_x_mr, p["y"], allowed_refs=allow_refs_mr, protect_pin_runways=False, forbid_crossings=True)
                                for p in cl
                            )
                            and _seg_is_safe(s_no, net, tie_x_mr, cl[0]["y"], tie_x_mr, cl[-1]["y"], allowed_refs=allow_refs_mr, protect_pin_runways=False, forbid_crossings=True)
                            and _seg_is_safe(s_no, net, tie_x_mr, anchor_y_mr, tx_mr, anchor_y_mr, allowed_refs=allow_refs_mr, protect_pin_runways=False, forbid_crossings=True)
                            and _terminal_pos_is_safe(s_no, net, tx_mr, anchor_y_mr, port_dx=p_dx_mr)
                        )
                        if not ok_mr:
                            continue
                        for p in cl:
                            _add_segment_with_t_splits(s_no, net, p["x"], p["y"], tie_x_mr, p["y"], label=False)
                            wired_pins.add((s_no, p["ref"], p["pin"]))
                        _add_segment_with_t_splits(s_no, net, tie_x_mr, cl[0]["y"], tie_x_mr, cl[-1]["y"], label=False)
                        _add_segment_with_t_splits(s_no, net, tie_x_mr, anchor_y_mr, tx_mr, anchor_y_mr, label=False)
                        ports_out.append({"net": net, "sheet": s_no, "at": [tx_mr, anchor_y_mr], "kind": "BI", "direction": [p_dx_mr, 0]})
                        _record_terminal(s_no, tx_mr, anchor_y_mr, net, port_dx=p_dx_mr)
                        block_extents.setdefault(b_idx, []).append((tx_mr + p_dx_mr * _port_reach(net, 105.0), anchor_y_mr))
                        shared_comb_buses += 1
                        break
                    continue
                has_blocker_ahead = any(
                    not fp["is_nc"]
                    and fp["net"] != net
                    and abs(fp["x"] - col_x) < 2.0
                    and (fp["dir"][0] * dx_p > 0.5)
                    and (
                        (kind == "up" and fp["y"] >= cl[-1]["y"] - 0.5 and not (powers_dict.get(fp["net"]) == "up" or is_power_up_fn(fp["net"])))
                        or (kind == "down" and fp["y"] <= cl[0]["y"] + 0.5 and not is_gnd_down_fn(fp["net"]))
                    )
                    for fp in pins_on_sheet
                )
                if has_blocker_ahead:
                    continue
                allow_refs = {p["ref"] for p in cl}
                placed_vcomb = False
                for bus_off in col_bus_cands:
                    bus_x = _snap5(col_x + dx_p * bus_off)
                    all_ok = True
                    for p in cl:
                        if not _seg_is_safe(s_no, net, p["x"], p["y"], bus_x, p["y"], allowed_refs=allow_refs, forbid_pin_zone_crossings=True):
                            all_ok = False
                            break
                    if all_ok:
                        for i_c in range(len(cl) - 1):
                            if not _seg_is_safe(
                                s_no,
                                net,
                                bus_x,
                                cl[i_c]["y"],
                                bus_x,
                                cl[i_c + 1]["y"],
                                allowed_refs=allow_refs,
                                protect_pin_runways=True,
                                forbid_pin_zone_crossings=True,
                            ):
                                all_ok = False
                                break
                    if not all_ok:
                        continue
                    end_y = cl[-1]["y"] if kind == "up" else cl[0]["y"]
                    flag_y = _snap5(end_y + (10.0 if kind == "up" else -10.0))
                    tap_offsets = (
                        tuple((pos_slot + extra_i) * pos_col_step for extra_i in range(4))
                        if multi_pos_col
                        else (0.0, 25.0, 45.0)
                    )
                    for tap_off in tap_offsets:
                        flag_x = _snap5(bus_x + dx_p * tap_off)
                        tap_ok = True
                        if abs(flag_x - bus_x) > 0.1:
                            tap_ok = _seg_is_safe(
                                s_no,
                                net,
                                bus_x,
                                end_y,
                                flag_x,
                                end_y,
                                allowed_refs=allow_refs,
                                protect_pin_runways=True,
                                forbid_pin_zone_crossings=True,
                            )
                        if (
                            tap_ok
                            and _seg_is_safe(s_no, net, flag_x, end_y, flag_x, flag_y, allowed_refs=allow_refs, protect_pin_runways=True)
                            and _terminal_pos_is_safe(s_no, net, flag_x, flag_y, protect_runways=True, flag_kind=kind)
                        ):
                            for p in cl:
                                _add_segment_with_t_splits(s_no, net, p["x"], p["y"], bus_x, p["y"], label=False)
                                wired_pins.add((s_no, p["ref"], p["pin"]))
                            for i_c in range(len(cl) - 1):
                                _add_segment_with_t_splits(s_no, net, bus_x, cl[i_c]["y"], bus_x, cl[i_c + 1]["y"], label=False)
                            if abs(flag_x - bus_x) > 0.1:
                                _add_segment_with_t_splits(s_no, net, bus_x, end_y, flag_x, end_y, label=False)
                            _add_segment_with_t_splits(s_no, net, flag_x, end_y, flag_x, flag_y, label=False)
                            flags_out.append({"net": net, "sheet": s_no, "at": [flag_x, flag_y], "kind": kind})
                            _record_terminal(s_no, flag_x, flag_y, net, flag_kind=kind)
                            flag_hw = max(25.0, len(net) * 3.4)
                            block_extents.setdefault(b_idx, []).append((flag_x + dx_p * flag_hw, flag_y + (25.0 if kind == "up" else -25.0)))
                            shared_comb_buses += 1
                            placed_vcomb = True
                            break
                    if placed_vcomb:
                        break

        # Phase A2b: Dense Multi-Pin IC Clean Outer Vertical Power/GND Rail Trunks
        # Collects interspersed same-side power/GND pins on dense ICs (e.g. 105-pin ESP32-P4, 33-pin ESP32-C6,
        # 21-pin ES8311, 17-pin CH343P/FPC) onto dedicated inner vertical trunks rising ABOVE / dropping BELOW
        # the IC body, so zero VDD/GND flags ever collide with adjacent 10-mil signal wires/OPCs!
        ic_side_all_pins: dict[tuple[int, str, int], list[dict[str, Any]]] = {}
        for p in pins_on_sheet:
            dx_p, _dy_p = p["dir"]
            if abs(dx_p) >= 0.5:
                ic_side_all_pins.setdefault((p["block"], p["ref"], 1 if dx_p > 0 else -1), []).append(p)
        for (b_idx, ic_ref, dx_sign), side_pins in sorted(ic_side_all_pins.items()):
            if len(side_pins) < 6:
                continue
            dx_p = float(dx_sign)
            col_x = max(p["x"] for p in side_pins) if dx_sign > 0 else min(p["x"] for p in side_pins)
            unwired_pwr_groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
            for p in side_pins:
                if p["is_nc"] or (s_no, p["ref"], p["pin"]) in wired_pins:
                    continue
                net = p["net"]
                if is_gnd_down_fn(net):
                    unwired_pwr_groups.setdefault((net, "down"), []).append(p)
                elif powers_dict.get(net) == "up" or is_power_up_fn(net):
                    unwired_pwr_groups.setdefault((net, "up"), []).append(p)
            if not unwired_pwr_groups:
                continue
            min_side_y = min(p["y"] for p in side_pins)
            max_side_y = max(p["y"] for p in side_pins)
            # Split same-net power/GND pins on ANY horizontal IC/connector edge into STRICTLY contiguous runs
            # (ZERO foreign signal pins in between!). Never build a vertical power/GND trunk that slices across
            # interleaved signal stubs (eliminates 200+ crossings on MIPI/HDMI/M.2/eMMC connectors!).
            rails_to_trunk: list[tuple[str, str, list[dict[str, Any]]]] = []
            for (rnet, rkind), rpins in sorted(unwired_pwr_groups.items(), key=lambda kv: (-len(kv[1]), kv[0][1], kv[0][0])):
                rpins_sorted = sorted(rpins, key=lambda it: it["y"])
                clusters: list[list[dict[str, Any]]] = [[rpins_sorted[0]]]
                for rp in rpins_sorted[1:]:
                    prev_rp = clusters[-1][-1]
                    has_foreign_between = any(
                        not fp["is_nc"] and fp["net"] != rnet and prev_rp["y"] < fp["y"] < rp["y"]
                        for fp in side_pins
                    )
                    if has_foreign_between:
                        clusters.append([rp])
                    else:
                        clusters[-1].append(rp)
                for cl in clusters:
                    if len(cl) >= 2:
                        rails_to_trunk.append((rnet, rkind, cl))
            if not rails_to_trunk:
                continue
            allow_refs = {ic_ref}
            used_offs: set[float] = set()
            up_idx = 0
            dn_idx = 0
            max_used_off = 0.0
            has_vert_top = any(
                abs(p["dir"][1]) > 0.5 and p["dir"][1] > 0.0 and p["ref"] == ic_ref
                for p in pins_on_sheet
            )
            has_vert_bot = any(
                abs(p["dir"][1]) > 0.5 and p["dir"][1] < 0.0 and p["ref"] == ic_ref
                for p in pins_on_sheet
            )
            top_edge_y = max((p["y"] for p in pins_on_sheet if p["ref"] == ic_ref), default=max_side_y)
            bot_edge_y = min((p["y"] for p in pins_on_sheet if p["ref"] == ic_ref), default=min_side_y)
            side_ys_sorted = sorted(p["y"] for p in side_pins)
            min_side_pitch = min(
                (side_ys_sorted[i + 1] - side_ys_sorted[i] for i in range(len(side_ys_sorted) - 1)),
                default=999.0,
            )
            is_dense_pin_side = len(side_pins) >= 6 or min_side_pitch <= 15.0
            bus_off_cands = (
                (50.0, 60.0, 70.0, 90.0, 100.0)
                if is_dense_pin_side
                else (20.0, 30.0, 40.0, 50.0, 60.0)
            )
            up_rail_step = _snap10(
                min(
                    120.0,
                    max(60.0, max((len(rn) for rn, rk, _ in rails_to_trunk if rk == "up"), default=6) * 6.5 + 18.0),
                )
            )
            for rnet, rkind, rpins in rails_to_trunk:
                # If dragging a vertical trunk UP/DOWN would slice across foreign signal pins on this same edge
                # (e.g. eMMC GND pairs between EMMC_D0..D7 and EMMC_CMD, or PHY VDD1V0 below RGMII pins),
                # NEVER cross those signals! Instead, tie the contiguous run locally at a tight inner vertical bar
                # (spanning ONLY `rpins[0].y .. rpins[-1].y`) and exit straight horizontally to a clean `PORT`!
                has_sig_in_escape = any(
                    not fp["is_nc"]
                    and fp["net"] != rnet
                    and not is_gnd_down_fn(fp["net"])
                    and not (powers_dict.get(fp["net"]) == "up" or is_power_up_fn(fp["net"]))
                    and (
                        (rkind == "up" and fp["y"] > rpins[-1]["y"] + 0.5)
                        or (rkind == "down" and fp["y"] < rpins[0]["y"] - 0.5)
                    )
                    for fp in side_pins
                )
                if has_sig_in_escape:
                    tie_x = _snap10(col_x + dx_p * 20.0)
                    anchor_y = rpins[0]["y"]
                    p_dx_t = 1 if dx_p > 0 else -1
                    placed_horiz_tie = False
                    if rkind == "down" or is_gnd_down_fn(rnet):
                        # G_SCH15: GND trunks MUST terminate in a native GND flag symbol, never an OPC chevron!
                        for port_ext in (40.0, 60.0, 80.0, 100.0, 120.0, 140.0, 20.0):
                            tx_t = _snap10(tie_x + dx_p * port_ext)
                            for dy_f in (-10.0, -20.0, 0.0):
                                fy_t = _snap10(anchor_y + dy_f)
                                ok_t = (
                                    all(
                                        _seg_is_safe(s_no, rnet, p["x"], p["y"], tie_x, p["y"], allowed_refs=allow_refs, protect_pin_runways=False, forbid_crossings=True)
                                        for p in rpins
                                    )
                                    and _seg_is_safe(s_no, rnet, tie_x, rpins[0]["y"], tie_x, rpins[-1]["y"], allowed_refs=allow_refs, protect_pin_runways=False, forbid_crossings=True)
                                    and _seg_is_safe(s_no, rnet, tie_x, anchor_y, tx_t, anchor_y, allowed_refs=allow_refs, protect_pin_runways=False, forbid_crossings=True)
                                    and (
                                        abs(fy_t - anchor_y) < 1e-4
                                        or _seg_is_safe(s_no, rnet, tx_t, anchor_y, tx_t, fy_t, allowed_refs=allow_refs, protect_pin_runways=False, forbid_crossings=True)
                                    )
                                    and _terminal_pos_is_safe(s_no, rnet, tx_t, fy_t, protect_runways=False, flag_kind="down")
                                )
                                if not ok_t:
                                    continue
                                for p in rpins:
                                    _add_segment_with_t_splits(s_no, rnet, p["x"], p["y"], tie_x, p["y"], label=False)
                                    wired_pins.add((s_no, p["ref"], p["pin"]))
                                _add_segment_with_t_splits(s_no, rnet, tie_x, rpins[0]["y"], tie_x, rpins[-1]["y"], label=False)
                                _add_segment_with_t_splits(s_no, rnet, tie_x, anchor_y, tx_t, anchor_y, label=False)
                                if abs(fy_t - anchor_y) >= 1e-4:
                                    _add_segment_with_t_splits(s_no, rnet, tx_t, anchor_y, tx_t, fy_t, label=False)
                                flags_out.append({"net": rnet, "sheet": s_no, "at": [tx_t, fy_t], "kind": "down"})
                                _record_terminal(s_no, tx_t, fy_t, rnet, flag_kind="down")
                                block_extents.setdefault(b_idx, []).append((tx_t + p_dx_t * 24.0, fy_t - 42.0))
                                shared_comb_buses += 1
                                placed_horiz_tie = True
                                break
                            if placed_horiz_tie:
                                break
                    else:
                        for port_ext in (25.0, 35.0, 45.0, 60.0, 80.0):
                            tx_t = _snap5(tie_x + dx_p * port_ext)
                            ok_t = (
                                all(
                                    _seg_is_safe(s_no, rnet, p["x"], p["y"], tie_x, p["y"], allowed_refs=allow_refs, protect_pin_runways=False, forbid_crossings=True)
                                    for p in rpins
                                )
                                and _seg_is_safe(s_no, rnet, tie_x, rpins[0]["y"], tie_x, rpins[-1]["y"], allowed_refs=allow_refs, protect_pin_runways=False, forbid_crossings=True)
                                and _seg_is_safe(s_no, rnet, tie_x, anchor_y, tx_t, anchor_y, allowed_refs=allow_refs, protect_pin_runways=False, forbid_crossings=True)
                                and _terminal_pos_is_safe(s_no, rnet, tx_t, anchor_y, port_dx=p_dx_t)
                            )
                            if not ok_t:
                                continue
                            for p in rpins:
                                _add_segment_with_t_splits(s_no, rnet, p["x"], p["y"], tie_x, p["y"], label=False)
                                wired_pins.add((s_no, p["ref"], p["pin"]))
                            _add_segment_with_t_splits(s_no, rnet, tie_x, rpins[0]["y"], tie_x, rpins[-1]["y"], label=False)
                            _add_segment_with_t_splits(s_no, rnet, tie_x, anchor_y, tx_t, anchor_y, label=False)
                            ports_out.append({"net": rnet, "sheet": s_no, "at": [tx_t, anchor_y], "kind": "BI", "direction": [p_dx_t, 0]})
                            _record_terminal(s_no, tx_t, anchor_y, rnet, port_dx=p_dx_t)
                            block_extents.setdefault(b_idx, []).append((tx_t + p_dx_t * _port_reach(rnet, 105.0), anchor_y))
                            shared_comb_buses += 1
                            placed_horiz_tie = True
                            break
                    if placed_horiz_tie:
                        continue
                    # Even if horizontal tie didn't fit cleanly right here, do NOT slice across signals — let Phase C place cleanly!
                    continue
                for bus_off in bus_off_cands:
                    if bus_off in used_offs:
                        continue
                    bus_x = _snap10(col_x + dx_p * bus_off)
                    if rkind == "up":
                        trunk_y0 = rpins[0]["y"]
                        if has_vert_top and (top_edge_y - max_side_y) >= 35.0:
                            # Keep left/right power comb flags strictly below the top vertical-pin staircase!
                            trunk_y1 = _snap10(min(top_edge_y - 30.0, max(rpins[-1]["y"] + 10.0, max_side_y + 10.0)))
                            flag_x = _snap10(bus_x + dx_p * (30.0 + up_idx * up_rail_step))
                            flag_y = _snap10(trunk_y1 + 10.0)
                        else:
                            trunk_y1 = _snap10(max(rpins[-1]["y"] + 20.0, max_side_y + 20.0 + up_idx * 30.0))
                            flag_x = _snap10(bus_x + dx_p * (up_idx * up_rail_step))
                            flag_y = _snap10(trunk_y1 + 10.0)
                        extra_segs = [(bus_x, trunk_y1, flag_x, trunk_y1), (flag_x, trunk_y1, flag_x, flag_y)] if abs(flag_x - bus_x) > 0.1 else [(bus_x, trunk_y1, bus_x, flag_y)]
                    else:
                        trunk_y1 = rpins[-1]["y"]
                        if has_vert_bot and (min_side_y - bot_edge_y) >= 35.0:
                            # Keep left/right GND comb flags strictly above the bottom vertical-pin staircase!
                            trunk_y0 = _snap10(max(bot_edge_y + 30.0, min(rpins[0]["y"] - 10.0, min_side_y - 10.0)))
                            flag_x = _snap10(bus_x + dx_p * (30.0 + dn_idx * 60.0))
                            flag_y = _snap10(trunk_y0 - 10.0)
                        else:
                            trunk_y0 = _snap10(min(rpins[0]["y"] - 20.0, min_side_y - 20.0 - dn_idx * 30.0))
                            flag_x = _snap10(bus_x + dx_p * (dn_idx * 50.0))
                            flag_y = _snap10(trunk_y0 - 10.0)
                        extra_segs = [(bus_x, trunk_y0, flag_x, trunk_y0), (flag_x, trunk_y0, flag_x, flag_y)] if abs(flag_x - bus_x) > 0.1 else [(bus_x, trunk_y0, bus_x, flag_y)]

                    ok = all(
                        _seg_is_safe(s_no, rnet, p["x"], p["y"], bus_x, p["y"], allowed_refs=allow_refs, protect_pin_runways=False)
                        for p in rpins
                    )
                    if ok and abs(trunk_y1 - trunk_y0) > 0.1:
                        ok = _seg_is_safe(s_no, rnet, bus_x, trunk_y0, bus_x, trunk_y1, allowed_refs=allow_refs, protect_pin_runways=False)
                    if ok:
                        ok = all(
                            _seg_is_safe(s_no, rnet, sx1, sy1, sx2, sy2, allowed_refs=allow_refs, protect_pin_runways=False)
                            for sx1, sy1, sx2, sy2 in extra_segs
                        ) and _terminal_pos_is_safe(s_no, rnet, flag_x, flag_y, flag_kind=rkind)
                    if not ok:
                        continue
                    for p in rpins:
                        _add_segment_with_t_splits(s_no, rnet, p["x"], p["y"], bus_x, p["y"], label=False)
                        wired_pins.add((s_no, p["ref"], p["pin"]))
                    if abs(trunk_y1 - trunk_y0) > 0.1:
                        _add_segment_with_t_splits(s_no, rnet, bus_x, trunk_y0, bus_x, trunk_y1, label=False)
                    for sx1, sy1, sx2, sy2 in extra_segs:
                        _add_segment_with_t_splits(s_no, rnet, sx1, sy1, sx2, sy2, label=False)
                    flags_out.append({"net": rnet, "sheet": s_no, "at": [flag_x, flag_y], "kind": rkind})
                    _record_terminal(s_no, flag_x, flag_y, rnet, flag_kind=rkind)
                    block_extents.setdefault(b_idx, []).append((flag_x + dx_p * 25.0, flag_y + (25.0 if rkind == "up" else -25.0)))
                    used_offs.add(bus_off)
                    max_used_off = max(max_used_off, bus_off)
                    if rkind == "up":
                        up_idx += 1
                    else:
                        dn_idx += 1
                    shared_comb_buses += 1
                    break
            if max_used_off > 0.0:
                dense_ic_opc_min_stub[(s_no, ic_ref, 1 if dx_p > 0 else -1)] = max_used_off + 35.0

    # --- Phase B: Direct Point-to-Point Orthogonal Intra-Block Signal Routing ---
    for s_no, pins_on_sheet in sorted(sheet_pins.items()):
        # Group non-power, non-GND pins by `(block, net)`
        blk_sig_pins: dict[tuple[int, str], list[dict[str, Any]]] = {}
        for p in pins_on_sheet:
            if p["is_nc"] or (s_no, p["ref"], p["pin"]) in wired_pins:
                continue
            net = p["net"]
            if is_gnd_down_fn(net) or powers_dict.get(net) == "up" or is_power_up_fn(net):
                continue
            blk_sig_pins.setdefault((p["block"], net), []).append(p)

        # Route shorter local nets first so tight pairs (crystal, divider, RC) get pristine direct lines!
        ordered_groups = sorted(
            blk_sig_pins.items(),
            key=lambda kv: (
                len(kv[1]),
                max(
                    (math.hypot(a["x"] - b["x"], a["y"] - b["y"]) for i, a in enumerate(kv[1]) for b in kv[1][i + 1 :]),
                    default=0.0,
                ),
                kv[0][1],
            ),
        )
        for (b_idx, net), plist in ordered_groups:
            if len(plist) < 2:
                continue
            total_intra_block_signal_nets += 1
            # Build Prim MST of pins inside this block
            connected = [plist[0]]
            remaining = list(plist[1:])
            mst_edges: list[tuple[dict[str, Any], dict[str, Any]]] = []
            while remaining:
                _d, pa, pb = min(
                    ((math.hypot(a["x"] - b["x"], a["y"] - b["y"]), a, b) for a in connected for b in remaining),
                    key=lambda it: it[0],
                )
                mst_edges.append((pa, pb))
                connected.append(pb)
                remaining.remove(pb)

            # Route explicit reference-circuit wires before convenience MST links.
            priority_edges = [
                (a, b) for i, a in enumerate(plist) for b in plist[i + 1:]
                if frozenset((physical_endpoint(a), physical_endpoint(b))) in requested_links
            ]
            edges = priority_edges + [
                (a, b) for a, b in mst_edges
                if frozenset((physical_endpoint(a), physical_endpoint(b))) not in requested_links
            ]
            routed_edges = 0
            part_pin_counts_sh: dict[str, int] = {}
            for _sp in pins_on_sheet:
                part_pin_counts_sh[_sp["ref"]] = part_pin_counts_sh.get(_sp["ref"], 0) + 1
            for pa, pb in edges:
                is_req_link = frozenset((physical_endpoint(pa), physical_endpoint(pb))) in requested_links
                # Never wrap a long U-wire around opposite sides of the same >=8-pin connector/IC
                # (e.g. USB-C A6<->B6 DP/DM): clean parallel horizontal OPC ports avoid flag collisions & crossings!
                if (
                    not is_req_link
                    and pa["ref"] == pb["ref"]
                    and part_pin_counts_sh.get(pa["ref"], 0) >= 8
                    and (pa["dir"][0] * pb["dir"][0] < -0.5)
                ):
                    continue
                # Only direct-route within reasonable local distance (`<= 480 mil`) to avoid long cross-block spaghetti!
                if math.hypot(pa["x"] - pb["x"], pa["y"] - pb["y"]) > 480.0 and not is_req_link:
                    continue
                if _try_route_pair(s_no, net, pa, pb, label=False):
                    wired_pins.add((s_no, pa["ref"], pa["pin"]))
                    wired_pins.add((s_no, pb["ref"], pb["pin"]))
                    routed_edges += 1

            if routed_edges > 0:
                direct_wired_nets += 1
                # If this net ALSO crosses to another sheet or another block (or had an unrouted sibling pin),
                # attach ONE clean Net Port on a short stub from one routed pin so cross-sheet/cross-block stays 100% connected!
                needs_port = (
                    len(net_all_sheets.get(net, set())) > 1
                    or len(net_all_blocks.get(net, set())) > 1
                    or routed_edges < len(mst_edges)
                )
                if needs_port:
                    # Pick an outer routed pin with clear horizontal/vertical stub exit (STRICT body & label collision check!)
                    port_attached = False
                    opc_k = _infer_opc_kind(net, "")
                    for cand_p in sorted(plist, key=lambda q: q["x"], reverse=True):
                        if (s_no, cand_p["ref"], cand_p["pin"]) not in wired_pins:
                            continue
                        px, py = cand_p["x"], cand_p["y"]
                        sx = cand_p["dir"][0] if abs(cand_p["dir"][0]) > 0.5 else 1.0
                        for slen in (35.0, -35.0, 50.0, -50.0, 70.0, -70.0):
                            tx = px + sx * slen
                            p_dx = 1 if tx >= px else -1
                            if (
                                _seg_is_safe(s_no, net, px, py, tx, py, allowed_refs={cand_p["ref"]})
                                and _terminal_pos_is_safe(s_no, net, tx, py, port_dx=p_dx)
                            ):
                                _add_segment_with_t_splits(s_no, net, px, py, tx, py, label=False)
                                ports_out.append({"net": net, "sheet": s_no, "at": [tx, py], "kind": opc_k, "direction": [p_dx, 0]})
                                _record_terminal(s_no, tx, py, net, port_dx=p_dx)
                                block_extents.setdefault(b_idx, []).append((tx + p_dx * _port_reach(net, 110.0), py))
                                port_attached = True
                                break
                        if port_attached:
                            break
                    if not port_attached:
                        # Clean L-stub: vertical clear step + horizontal OPC pointing outward (0 body overlap!)
                        for cand_p in sorted(plist, key=lambda q: (-q["x"], -q["y"])):
                            if (s_no, cand_p["ref"], cand_p["pin"]) not in wired_pins:
                                continue
                            px, py = cand_p["x"], cand_p["y"]
                            for dy_s in (25.0, -25.0, 40.0, -40.0, 60.0, -60.0):
                                ty = py + dy_s
                                for sdx in (25.0, -25.0, 45.0, -45.0):
                                    tx2 = px + sdx
                                    p_dx = 1 if sdx > 0 else -1
                                    if (
                                        _seg_is_safe(s_no, net, px, py, px, ty, allowed_refs={cand_p["ref"]})
                                        and _seg_is_safe(s_no, net, px, ty, tx2, ty, allowed_refs={cand_p["ref"]})
                                        and _terminal_pos_is_safe(s_no, net, tx2, ty, port_dx=p_dx)
                                    ):
                                        _add_segment_with_t_splits(s_no, net, px, py, px, ty, label=False)
                                        _add_segment_with_t_splits(s_no, net, px, ty, tx2, ty, label=False)
                                        ports_out.append({"net": net, "sheet": s_no, "at": [tx2, ty], "kind": opc_k, "direction": [p_dx, 0]})
                                        _record_terminal(s_no, tx2, ty, net, port_dx=p_dx)
                                        block_extents.setdefault(b_idx, []).append((tx2 + p_dx * _port_reach(net, 110.0), ty))
                                        port_attached = True
                                        break
                                if port_attached:
                                    break
                            if port_attached:
                                break

    def _place_safe_flag_fallback(
        s_no: int,
        net: str,
        kind: str,
        px: float,
        py: float,
        dx_p: float,
        dy_p: float,
        allow_r: set[str],
        pts_acc: list[tuple[float, float]],
    ) -> bool:
        """Collision-checked fallback for power (`up`) and GND (`down`) flags.

        Tries progressively wider collision-checked L/Z elbows and staggered tiers while
        STRICTLY preserving physical `G_SCH9` flag clearance (flag-vs-flag >= 16 mil,
        flag-vs-component, and flag-vs-wire) across every pass, and preferring zero
        pin-zone wire crossings (`G_SCH10`) before relaxing crossings.
        """
        v_dir = 1.0 if kind == "up" else -1.0
        h_pref = dx_p if abs(dx_p) > 0.5 else (1.0 if kind == "up" else -1.0)
        pre_pts, gpx, gpy = _pin_grid5_escape(px, py, dx_p, dy_p)

        def _with_pin_prefix(tail: list[tuple[float, float]]) -> list[tuple[float, float]]:
            return [*pre_pts, *tail]

        for strict_visual, forbid_cross, forbid_pz in (
            (True, True, True),
            (True, False, True),
            (True, False, False),
            (False, False, True),
            (False, False, False),
        ):
            fk = kind if strict_visual else ""
            # 1. Straight vertical rise/drop if pin already exits along flag direction
            if (dy_p > 0.5 and kind == "up") or (dy_p < -0.5 and kind == "down"):
                for step in (10.0, 20.0, 30.0, 40.0, 60.0, 80.0, 100.0, 130.0, 160.0, 210.0, 270.0, 340.0, 420.0):
                    fy = _snap10(gpy + v_dir * step)
                    if abs(fy - gpy) < 0.1:
                        continue
                    if _terminal_pos_is_safe(s_no, net, gpx, fy, flag_kind=fk, physical_flag_kind=kind) and _try_commit_poly(
                        s_no, net, _with_pin_prefix([(gpx, fy)]), allow_r, protect_runways=False, forbid_crossings=forbid_cross, forbid_pin_zone_crossings=forbid_pz
                    ):
                        flags_out.append({"net": net, "sheet": s_no, "at": [gpx, fy], "kind": kind})
                        _record_terminal(s_no, gpx, fy, net, flag_kind=kind)
                        pts_acc.append((gpx, fy + v_dir * 24.0))
                        return True
            # 2. Vertical stub -> horizontal -> vertical flag tip (with wider staggered escape tiers)
            if abs(dy_p) > 0.5:
                v_steps = (50.0, 60.0, 80.0, 100.0, 140.0, 190.0, 250.0, 320.0, 400.0, 10.0, 20.0, 30.0, 40.0) if forbid_pz else (10.0, 20.0, 30.0, 40.0, 50.0, 70.0, 100.0, 140.0, 190.0, 250.0, 320.0, 400.0)
                for step in v_steps:
                    my = _snap10(gpy + dy_p * step)
                    for sdx in (20.0, -20.0, 40.0, -40.0, 60.0, -60.0, 80.0, -80.0, 110.0, -110.0, 150.0, -150.0, 200.0, -200.0, 260.0, -260.0, 340.0, -340.0, 440.0, -440.0, 540.0, -540.0):
                        sx = _snap10(gpx + sdx)
                        for tip_dy in (10.0, 20.0, 30.0):
                            fy = _snap10(my + v_dir * tip_dy)
                            if _terminal_pos_is_safe(s_no, net, sx, fy, flag_kind=fk, physical_flag_kind=kind) and _try_commit_poly(
                                s_no, net, _with_pin_prefix([(gpx, my), (sx, my), (sx, fy)]), allow_r, protect_runways=False, forbid_crossings=forbid_cross, forbid_pin_zone_crossings=forbid_pz
                            ):
                                flags_out.append({"net": net, "sheet": s_no, "at": [sx, fy], "kind": kind})
                                _record_terminal(s_no, sx, fy, net, flag_kind=kind)
                                pts_acc.append((sx + (20.0 if sdx > 0 else -20.0), fy + v_dir * 20.0))
                                return True
            else:
                # Local horizontal-first search: try short vertical drop/rise (`10..40 mil`) across wider
                # horizontal offsets BEFORE diving deep vertically (`>= 80 mil`) so ESD/IC flags stay strictly
                # local beside their own pin instead of teleporting across unrelated neighbor circuits!
                h_stubs = (
                    (50.0, 60.0, 80.0, 100.0, 120.0, 150.0, 190.0, 230.0, 270.0, 320.0, 380.0, 450.0, 520.0, 600.0, 25.0, 30.0, 40.0, 20.0, 10.0)
                    if forbid_pz
                    else (25.0, 30.0, 40.0, 60.0, 80.0, 100.0, 120.0, 150.0, 190.0, 230.0, 270.0, 320.0, 380.0, 450.0, 520.0, 600.0, 20.0, 10.0)
                )
                for dy_band in (
                    (10.0, 15.0, 20.0, 30.0, 40.0),
                    (50.0, 60.0, -20.0, -30.0, -40.0),
                    (80.0, 110.0, 150.0, 200.0, 250.0, 320.0, 390.0, -50.0, -80.0, -120.0, -180.0, -260.0),
                ):
                    for stub_l in h_stubs:
                        sx = _snap10(gpx + h_pref * stub_l)
                        for dy_f in dy_band:
                            my = _snap10(gpy + v_dir * dy_f)
                            fy = _snap10(my + v_dir * 10.0) if dy_f < 0 else my
                            tail = [(sx, gpy), (sx, my), (_snap10(sx + h_pref * 20.0), my), (_snap10(sx + h_pref * 20.0), fy)] if dy_f < 0 else [(sx, gpy), (sx, fy)]
                            poly = _with_pin_prefix(tail)
                            tx, ty = poly[-1]
                            if _terminal_pos_is_safe(s_no, net, tx, ty, flag_kind=fk, physical_flag_kind=kind) and _try_commit_poly(
                                s_no, net, poly, allow_r, protect_runways=False, forbid_crossings=forbid_cross, forbid_pin_zone_crossings=forbid_pz
                            ):
                                flags_out.append({"net": net, "sheet": s_no, "at": [tx, ty], "kind": kind})
                                _record_terminal(s_no, tx, ty, net, flag_kind=kind)
                                pts_acc.append((tx + h_pref * 25.0, ty + v_dir * 40.0))
                                return True
        return False

    # --- Phase B.9: Symmetric Non-Crossing Staircase Fanout for Dense Vertical Pin Edges ---
    # Live EasyEDA SYS_LIB QFP/QFN/connector symbols (with 2..36 vertical pins on Top/Bottom at tight pitch)
    # tie same-net power/GND pins onto compact horizontal rail combs first, then fan all remaining pins
    # outward-to-inward in strictly monotonic symmetric left/right staircases with zero wire crossings!
    for s_no, pins_on_sheet in sorted(sheet_pins.items()):
        vert_edges: dict[tuple[str, int], list[dict[str, Any]]] = {}
        for p in pins_on_sheet:
            if p["is_nc"] or (s_no, p["ref"], p["pin"]) in wired_pins:
                continue
            if abs(p["dir"][1]) > 0.5:
                dy_s = 1 if p["dir"][1] > 0 else -1
                vert_edges.setdefault((p["ref"], dy_s), []).append(p)

        body_by_ref = {ref_b: rect_b for ref_b, rect_b in sheet_body_rects.get(s_no, [])}
        full_by_ref = {ref_b: rect_b for ref_b, rect_b in sheet_full_part_bboxes.get(s_no, [])}

        for (ic_ref, dy_sign), edge_pins in sorted(vert_edges.items()):
            if len(edge_pins) < 2:
                continue
            allow_r = {ic_ref}
            b_idx_ic = edge_pins[0]["block"]
            pts_acc_ic = block_extents.setdefault(b_idx_ic, [])
            ic_rect = full_by_ref.get(ic_ref) or body_by_ref.get(ic_ref)
            if ic_rect is not None:
                min_ic_x, max_ic_x = ic_rect[0], ic_rect[2]
            else:
                min_ic_x = min(p["x"] for p in edge_pins)
                max_ic_x = max(p["x"] for p in edge_pins)
            edge_y = edge_pins[0]["y"]
            left_pad = max(35.0, dense_ic_opc_min_stub.get((s_no, ic_ref, -1), 25.0))
            right_pad = max(35.0, dense_ic_opc_min_stub.get((s_no, ic_ref, 1), 25.0))
            left_col_x = _snap5(min_ic_x - left_pad)
            right_col_x = _snap5(max_ic_x + right_pad)

            # 1) Tie power/GND pins on this vertical edge onto compact horizontal rail combs first
            vert_pwr_groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
            for p in edge_pins:
                net = p["net"]
                if is_gnd_down_fn(net):
                    vert_pwr_groups.setdefault((net, "down"), []).append(p)
                elif powers_dict.get(net) == "up" or is_power_up_fn(net):
                    vert_pwr_groups.setdefault((net, "up"), []).append(p)

            max_bus_off = 0.0
            pwr_out_idx = {(-1, "up"): 0, (-1, "down"): 0, (1, "up"): 0, (1, "down"): 0}
            used_bus_offs: set[float] = set()
            for (rnet, rkind), rpins in sorted(
                vert_pwr_groups.items(),
                key=lambda kv: (-len(kv[1]), kv[0][1], kv[0][0]),
            ):
                rpins_s = sorted(rpins, key=lambda it: it["x"])
                # Place top/bottom comb flags cleanly OUTSIDE the staircase port columns (away from IC Designator text!)
                side_dir = 1 if rkind == "up" else -1
                col_x_target = right_col_x if side_dir > 0 else left_col_x
                hw_flag = max(18.0, len(rnet) * 3.0)
                idx_slot = pwr_out_idx[(side_dir, rkind)]
                for bus_off in (20.0, 30.0, 40.0, 50.0, 60.0, 70.0):
                    if bus_off in used_bus_offs:
                        continue
                    bus_y = _snap10(edge_y + dy_sign * bus_off)
                    flag_x = _snap10(col_x_target + side_dir * (max(30.0, hw_flag + 20.0) + idx_slot * 70.0))
                    flag_y = _snap10(bus_y + (10.0 if rkind == "up" else -10.0))
                    trunk_x0 = min(rpins_s[0]["x"], flag_x) if side_dir < 0 else rpins_s[0]["x"]
                    trunk_x1 = max(rpins_s[-1]["x"], flag_x) if side_dir > 0 else rpins_s[-1]["x"]
                    ok_v = all(
                        _seg_is_safe(s_no, rnet, p["x"], p["y"], p["x"], bus_y, allowed_refs=allow_r, protect_pin_runways=False)
                        for p in rpins_s
                    )
                    if ok_v and abs(trunk_x1 - trunk_x0) > 0.1:
                        ok_v = _seg_is_safe(s_no, rnet, trunk_x0, bus_y, trunk_x1, bus_y, allowed_refs=allow_r, protect_pin_runways=False)
                    if ok_v:
                        ok_v = _seg_is_safe(s_no, rnet, flag_x, bus_y, flag_x, flag_y, allowed_refs=allow_r, protect_pin_runways=False) and _terminal_pos_is_safe(
                            s_no, rnet, flag_x, flag_y, flag_kind=rkind
                        )
                    if not ok_v:
                        continue
                    for p in rpins_s:
                        _add_segment_with_t_splits(s_no, rnet, p["x"], p["y"], p["x"], bus_y, label=False)
                        wired_pins.add((s_no, p["ref"], p["pin"]))
                    if abs(trunk_x1 - trunk_x0) > 0.1:
                        _add_segment_with_t_splits(s_no, rnet, trunk_x0, bus_y, trunk_x1, bus_y, label=False)
                    _add_segment_with_t_splits(s_no, rnet, flag_x, bus_y, flag_x, flag_y, label=False)
                    flags_out.append({"net": rnet, "sheet": s_no, "at": [flag_x, flag_y], "kind": rkind})
                    _record_terminal(s_no, flag_x, flag_y, rnet, flag_kind=rkind)
                    pts_acc_ic.append((flag_x + side_dir * (hw_flag + 10.0), flag_y + (24.0 if rkind == "up" else -24.0)))
                    used_bus_offs.add(bus_off)
                    max_bus_off = max(max_bus_off, bus_off)
                    pwr_out_idx[(side_dir, rkind)] = idx_slot + 1
                    shared_comb_buses += 1
                    break

            # 2) Symmetric outward-to-inward staircase for all remaining vertical pins on this edge
            rem_edge = sorted(
                [p for p in edge_pins if (s_no, p["ref"], p["pin"]) not in wired_pins],
                key=lambda it: it["x"],
            )
            if not rem_edge:
                continue
            mid_idx = len(rem_edge) // 2
            left_half = rem_edge[:mid_idx]
            right_half = list(reversed(rem_edge[mid_idx:]))
            base_start_off = _snap5((max_bus_off + 25.0) if max_bus_off > 0.0 else 25.0)

            for half_pins, p_dx, col_x in ((left_half, -1, left_col_x), (right_half, 1, right_col_x)):
                cur_off = base_start_off
                for p in half_pins:
                    net = p["net"]
                    px, py = p["x"], p["y"]
                    pts_acc_p = block_extents.setdefault(p["block"], [])
                    is_gnd_p = is_gnd_down_fn(net)
                    is_pwr_p = (not is_gnd_p) and (powers_dict.get(net) == "up" or is_power_up_fn(net))
                    placed_stair = False

                    if is_gnd_p or is_pwr_p:
                        fkind = "down" if is_gnd_p else "up"
                        hw_f = max(18.0, len(net) * 3.0)
                        if (dy_sign > 0 and fkind == "down") or (dy_sign < 0 and fkind == "up"):
                            cur_off += 20.0
                        for fc_s, fpz_s in ((True, True), (False, True), (False, False)):
                            for step_try in range(24):
                                ny = _snap10(py + dy_sign * (cur_off + step_try * 10.0))
                                for x_ext in (0.0, 30.0, 60.0, 90.0):
                                    tx_f = _snap10(col_x + p_dx * (hw_f + 20.0 + x_ext))
                                    fy_f = _snap10(ny + (10.0 if fkind == "up" else -10.0))
                                    if (
                                        _seg_is_safe(s_no, net, px, py, px, ny, allowed_refs=allow_r, forbid_crossings=fc_s, forbid_pin_zone_crossings=fpz_s)
                                        and _seg_is_safe(s_no, net, px, ny, tx_f, ny, allowed_refs=allow_r, forbid_crossings=fc_s, forbid_pin_zone_crossings=fpz_s)
                                        and _seg_is_safe(s_no, net, tx_f, ny, tx_f, fy_f, allowed_refs=allow_r, forbid_crossings=fc_s, forbid_pin_zone_crossings=fpz_s)
                                        and _terminal_pos_is_safe(s_no, net, tx_f, fy_f, flag_kind=fkind)
                                    ):
                                        _add_segment_with_t_splits(s_no, net, px, py, px, ny, label=False)
                                        _add_segment_with_t_splits(s_no, net, px, ny, tx_f, ny, label=False)
                                        _add_segment_with_t_splits(s_no, net, tx_f, ny, tx_f, fy_f, label=False)
                                        flags_out.append({"net": net, "sheet": s_no, "at": [tx_f, fy_f], "kind": fkind})
                                        _record_terminal(s_no, tx_f, fy_f, net, flag_kind=fkind)
                                        pts_acc_p.append((tx_f + p_dx * (hw_f + 10.0), fy_f + (24.0 if fkind == "up" else -24.0)))
                                        wired_pins.add((s_no, p["ref"], p["pin"]))
                                        cur_off = abs(ny - py) + (25.0 if ((dy_sign > 0 and fkind == "up") or (dy_sign < 0 and fkind == "down")) else 10.0)
                                        placed_stair = True
                                        break
                                if placed_stair:
                                    break
                            if placed_stair:
                                break
                    else:
                        opc_kind = _infer_opc_kind(net, p.get("name", ""))
                        for fc_s, fpz_s in ((True, True), (False, True), (False, False)):
                            for step_try in range(32):
                                ny = _snap5(py + dy_sign * (cur_off + step_try * 10.0))
                                for x_ext in (0.0, 20.0, 45.0, 75.0, 110.0):
                                    tx_c = _snap5(col_x + p_dx * x_ext)
                                    if (
                                        _seg_is_safe(s_no, net, px, py, px, ny, allowed_refs=allow_r, forbid_crossings=fc_s, forbid_pin_zone_crossings=fpz_s)
                                        and _seg_is_safe(s_no, net, px, ny, tx_c, ny, allowed_refs=allow_r, forbid_crossings=fc_s, forbid_pin_zone_crossings=fpz_s)
                                        and _terminal_pos_is_safe(s_no, net, tx_c, ny, port_dx=p_dx)
                                    ):
                                        _add_segment_with_t_splits(s_no, net, px, py, px, ny, label=False)
                                        _add_segment_with_t_splits(s_no, net, px, ny, tx_c, ny, label=False)
                                        ports_out.append({"net": net, "sheet": s_no, "at": [tx_c, ny], "kind": opc_kind, "direction": [p_dx, 0]})
                                        _record_terminal(s_no, tx_c, ny, net, port_dx=p_dx)
                                        pts_acc_p.append((tx_c + p_dx * _port_reach(net, 105.0), ny))
                                        wired_pins.add((s_no, p["ref"], p["pin"]))
                                        cur_off = abs(ny - py) + 10.0
                                        placed_stair = True
                                        break
                                if placed_stair:
                                    break
                            if placed_stair:
                                break

    # --- Phase C: Clean Directional Flags & Net Ports for All Remaining Unwired Pins ---
    # Sort pins so horizontal signal OPCs claim clear straight exits FIRST, then upper power pins
    # claim short stubs before lower power pins (top-to-bottom), then bottom GND pins drop first
    # (bottom-to-top) so pins on the same IC/connector edge NEVER cross each other!
    def _phase_c_sort_key(p: dict[str, Any]) -> tuple[int, float, str, str]:
        net_s = p["net"]
        dx_s, dy_s = p["dir"]
        is_horiz = abs(dx_s) > 0.5 and abs(dy_s) <= 0.5
        if not is_gnd_down_fn(net_s) and not (powers_dict.get(net_s) == "up" or is_power_up_fn(net_s)):
            return (0 if is_horiz else 1, -p["y"], p["ref"], p["pin"])
        if is_gnd_down_fn(net_s) and is_horiz:
            # Bottom GND pins with no non-GND sibling below claim tight inner downward drops FIRST
            # so lower power pins (e.g. TYPE-C B4A9 VBUS above B1A12) step cleanly outside with 0 crossings!
            side_s = 1.0 if dx_s > 0 else -1.0
            has_non_gnd_below_s = any(
                q["ref"] == p["ref"]
                and not q["is_nc"]
                and (q["dir"][0] * side_s > 0.5)
                and q["y"] < p["y"] - 0.5
                and not is_gnd_down_fn(q["net"])
                for q in sheet_pins.get(p["sheet"], [])
            )
            if not has_non_gnd_below_s:
                return (2, p["y"], p["ref"], p["pin"])
        if not is_gnd_down_fn(net_s) and (powers_dict.get(net_s) == "up" or is_power_up_fn(net_s)):
            return (3, -p["y"], p["ref"], p["pin"])
        return (4, p["y"], p["ref"], p["pin"])

    for s_no, pins_on_sheet in sorted(sheet_pins.items()):
        # Pre-classify horizontal IC/sub-unit/connector edges for ZERO-CROSSING multi-rail & interleaved fanout:
        # 1) `multi_rail_port_edges`: edges with >= 3 distinct positive power rails (e.g. RK806 LDO banks) ->
        #    clean straight parallel horizontal stubs (45–50 mil) into aligned horizontal Off-Page Ports!
        # 2) `interleaved_port_edges`: edges with >= 3 non-contiguous interleaved power/GND pin islands
        #    (e.g. 24-pin MIPI CSI/DSI, HDMI, M.2 connectors with GND every 3rd pin) -> crisp horizontal ports!
        multi_rail_port_edges: set[tuple[str, int]] = set()
        interleaved_port_edges: set[tuple[str, int]] = set()
        part_pin_counts_c: dict[str, int] = {}
        side_groups_c: dict[tuple[str, int], list[dict[str, Any]]] = {}
        for _p_c in pins_on_sheet:
            part_pin_counts_c[_p_c["ref"]] = part_pin_counts_c.get(_p_c["ref"], 0) + 1
            if not _p_c["is_nc"] and abs(_p_c["dir"][0]) > 0.5 and abs(_p_c["dir"][1]) <= 0.5:
                side_groups_c.setdefault((_p_c["ref"], 1 if _p_c["dir"][0] > 0 else -1), []).append(_p_c)
        for (ref_e, sgn_e), epins in side_groups_c.items():
            pos_rails_e = {
                q["net"] for q in epins
                if not is_gnd_down_fn(q["net"]) and (powers_dict.get(q["net"]) == "up" or is_power_up_fn(q["net"]))
            }
            if len(pos_rails_e) >= 4:
                multi_rail_port_edges.add((ref_e, sgn_e))
            epins_y = sorted(epins, key=lambda q: q["y"])
            # Count distinct contiguous rail/GND runs interleaved with non-matching pins
            rail_runs = 0
            prev_is_rail = False
            prev_rnet = ""
            has_sig_on_edge = False
            for q in epins_y:
                q_is_gnd = is_gnd_down_fn(q["net"])
                q_is_pwr = (not q_is_gnd) and (powers_dict.get(q["net"]) == "up" or is_power_up_fn(q["net"]))
                if q_is_gnd or q_is_pwr:
                    if not prev_is_rail or q["net"] != prev_rnet:
                        rail_runs += 1
                    prev_is_rail = True
                    prev_rnet = q["net"]
                else:
                    has_sig_on_edge = True
                    prev_is_rail = False
                    prev_rnet = ""
            if has_sig_on_edge and len(epins) >= 10 and rail_runs >= 4:
                interleaved_port_edges.add((ref_e, sgn_e))

        # Track strictly monotonic outward stub distance for 1-2 rail vertical T-bar / GND fanouts per edge
        monotonic_up_reach: dict[tuple[str, int], float] = {}
        monotonic_dn_reach: dict[tuple[str, int], float] = {}

        def _place_horiz_rail_port(
            p_item: dict[str, Any],
            side_v: float,
            pre_pts_v: list[tuple[float, float]],
            gpx_v: float,
            gpy_v: float,
            allow_refs_v: set[str],
            pts_acc_v: list[tuple[float, float]],
            *,
            stub_cands: tuple[float, ...] = (50.0, 45.0, 55.0, 60.0, 40.0, 75.0, 95.0, 120.0, 150.0, 185.0),
            _s_no: int = s_no,
        ) -> bool:
            p_dx_v = 1 if side_v > 0 else -1
            net_v = p_item["net"]
            min_st = dense_ic_opc_min_stub.get((_s_no, p_item["ref"], p_dx_v), 45.0)
            cands_v = tuple(dict.fromkeys((*(s for s in stub_cands if s >= min_st), min_st, min_st + 15.0, min_st + 35.0, min_st + 60.0, min_st + 90.0)))
            for fc_p, fpz_p in ((True, True), (False, True), (False, False)):
                for slen_v in cands_v:
                    tx_v = _snap5(gpx_v + side_v * slen_v)
                    if _terminal_pos_is_safe(_s_no, net_v, tx_v, gpy_v, port_dx=p_dx_v) and _try_commit_poly(
                        _s_no, net_v, [*pre_pts_v, (tx_v, gpy_v)], allow_refs_v,
                        protect_runways=False, forbid_crossings=fc_p, forbid_pin_zone_crossings=fpz_p,
                    ):
                        ports_out.append({"net": net_v, "sheet": _s_no, "at": [tx_v, gpy_v], "kind": "BI", "direction": [p_dx_v, 0]})
                        _record_terminal(_s_no, tx_v, gpy_v, net_v, port_dx=p_dx_v)
                        pts_acc_v.append((tx_v + p_dx_v * _port_reach(net_v, 110.0), gpy_v))
                        return True
            return False

        for p in sorted(pins_on_sheet, key=_phase_c_sort_key):
            if p["is_nc"] or (s_no, p["ref"], p["pin"]) in wired_pins:
                continue
            net = p["net"]
            px, py = p["x"], p["y"]
            dx_p, dy_p = p["dir"]
            b_idx = p["block"]
            pts_acc = block_extents.setdefault(b_idx, [])
            allow_r = {p["ref"]}
            is_two_pin_part = part_pin_counts_c.get(p["ref"], 0) == 2

            if is_gnd_down_fn(net):
                if abs(dy_p) > 0.5:
                    placed = False
                    pre_p, gpx, gpy = _pin_grid5_escape(px, py, dx_p, dy_p)
                    if dy_p < 0:
                        # Downward-exiting GND pin: enforce >= 25-30 mil outward stub on 2-pin passives!
                        drop_cands = (30.0, 25.0, 40.0, 20.0) if is_two_pin_part else (25.0, 30.0, 20.0, 40.0)
                        for drop in drop_cands:
                            fy = _snap5(gpy - drop)
                            if _terminal_pos_is_safe(s_no, net, gpx, fy, flag_kind="down") and _try_commit_poly(
                                s_no, net, [*pre_p, (gpx, fy)], allow_r, protect_runways=False, forbid_pin_zone_crossings=True
                            ):
                                flags_out.append({"net": net, "sheet": s_no, "at": [gpx, fy], "kind": "down"})
                                _record_terminal(s_no, gpx, fy, net, flag_kind="down")
                                pts_acc.append((gpx, fy - 42.0))
                                placed = True
                                break
                    else:
                        # Top-exiting GND/EP pin (e.g. ESP32-C6 Pin 33 EP or vertical dual-GND): strictly UP >= 25-30 mil first!
                        rise_cands = (30.0, 35.0, 45.0, 25.0) if is_two_pin_part else (25.0, 35.0, 45.0, 55.0)
                        for rise in rise_cands:
                            my = _snap5(gpy + rise)
                            for sdx in (35.0, -35.0, 45.0, -45.0, 60.0, -60.0):
                                sx = _snap5(gpx + sdx)
                                fy = _snap5(my - 15.0)
                                if _terminal_pos_is_safe(s_no, net, sx, fy, flag_kind="down") and _try_commit_poly(
                                    s_no, net, [*pre_p, (gpx, my), (sx, my), (sx, fy)], allow_r, protect_runways=False, forbid_pin_zone_crossings=True
                                ):
                                    flags_out.append({"net": net, "sheet": s_no, "at": [sx, fy], "kind": "down"})
                                    _record_terminal(s_no, sx, fy, net, flag_kind="down")
                                    pts_acc.append((sx + (24.0 if sdx > 0 else -24.0), my + 10.0))
                                    placed = True
                                    break
                            if placed:
                                break
                    if not placed:
                        if not _place_safe_flag_fallback(s_no, net, "down", px, py, dx_p, dy_p, allow_r, pts_acc):
                            raise ValueError(f"Sheet {s_no}: no collision-free GND flag for {p['ref']}.{p['pin']} ({net})")
                else:
                    side = dx_p if abs(dx_p) > 0.5 else -1.0
                    side_sgn = 1 if side > 0 else -1
                    pre_p, gpx, gpy = _pin_grid5_escape(px, py, side, 0.0)
                    placed = False
                    same_side_pins = [
                        q for q in pins_on_sheet
                        if q["ref"] == p["ref"] and not q["is_nc"] and (q["dir"][0] * side > 0.5)
                    ]
                    has_non_gnd_below = any(
                        q["y"] < py - 0.5 and not is_gnd_down_fn(q["net"])
                        for q in same_side_pins
                    )
                    has_non_gnd_above = any(
                        q["y"] > py + 0.5 and not is_gnd_down_fn(q["net"])
                        for q in same_side_pins
                    )
                    # Rule B (G_SCH15-compliant): Sandwiched or interleaved GND pin ->
                    # extend STRAIGHT HORIZONTALLY along y = gpy past neighbor OPC labels into an open pocket,
                    # then drop straight down to a native GND flag symbol (ZERO crossings, ZERO GND OPCs!).
                    if not placed and (has_non_gnd_below or (p["ref"], side_sgn) in interleaved_port_edges):
                        neighbor_reaches = [
                            abs((bx2 if side > 0 else bx1) - gpx)
                            for bx1, by1, bx2, by2, _tn in terminal_bboxes_by_sheet.get(s_no, [])
                            if by1 <= gpy + 40.0 and by2 >= gpy - 40.0 and ((side > 0 and bx2 > gpx) or (side < 0 and bx1 < gpx))
                        ]
                        clear_base = _snap10(max(neighbor_reaches, default=40.0) + 20.0)
                        for extra_x in (0.0, 10.0, 20.0, 35.0, 50.0, 70.0, 90.0, 110.0, 130.0):
                            sx = _snap10(gpx + side * (clear_base + extra_x))
                            for dy_f in (-15.0, -20.0, -25.0, -30.0, 0.0):
                                fy = _snap10(gpy + dy_f)
                                poly = [*pre_p, (sx, gpy)] if abs(fy - gpy) < 1e-4 else [*pre_p, (sx, gpy), (sx, fy)]
                                if _terminal_pos_is_safe(s_no, net, sx, fy, protect_runways=False, flag_kind="down") and _try_commit_poly(
                                    s_no,
                                    net,
                                    poly,
                                    allow_r,
                                    protect_runways=False,
                                    forbid_crossings=True,
                                    forbid_pin_zone_crossings=True,
                                ):
                                    flags_out.append({"net": net, "sheet": s_no, "at": [sx, fy], "kind": "down"})
                                    _record_terminal(s_no, sx, fy, net, flag_kind="down")
                                    pts_acc.append((sx + side * 24.0, fy - 42.0))
                                    placed = True
                                    break
                            if placed:
                                break
                    if not placed and has_non_gnd_below and has_non_gnd_above:
                        # Last-resort sandwiched GND pin: extend straight horizontally into a clear native GND flag
                        # (never emit a GND OPC chevron — violates G_SCH15!).
                        for slen_g in (25.0, 35.0, 45.0, 60.0, 80.0, 100.0):
                            tx_g = _snap10(gpx + side * slen_g)
                            if _terminal_pos_is_safe(s_no, net, tx_g, gpy, protect_runways=False, flag_kind="down") and _try_commit_poly(
                                s_no,
                                net,
                                [*pre_p, (tx_g, gpy)],
                                allow_r,
                                protect_runways=False,
                                forbid_crossings=True,
                                forbid_pin_zone_crossings=True,
                            ):
                                flags_out.append({"net": net, "sheet": s_no, "at": [tx_g, gpy], "kind": "down"})
                                _record_terminal(s_no, tx_g, gpy, net, flag_kind="down")
                                pts_acc.append((tx_g + side * 24.0, gpy - 42.0))
                                placed = True
                                break
                    if not placed and has_non_gnd_below and not has_non_gnd_above:
                        # Top-of-edge GND pin (e.g. TYPE-C A1B12): arch cleanly OVER the top of this side edge!
                        max_y_side = max((q["y"] for q in same_side_pins), default=py)
                        for step_x in (50.0, 60.0, 25.0, 35.0):
                            sx1 = _snap5(gpx + side * step_x)
                            for dy_over in (35.0, 45.0, 55.0):
                                ty_top = _snap5(max_y_side + dy_over)
                                for out_x in (95.0, 115.0, 135.0, 155.0):
                                    sx2 = _snap10(gpx + side * out_x)
                                    fy = _snap10(ty_top - 10.0)
                                    if _terminal_pos_is_safe(s_no, net, sx2, fy, protect_runways=True, flag_kind="down") and _try_commit_poly(
                                        s_no,
                                        net,
                                        [*pre_p, (sx1, gpy), (sx1, ty_top), (sx2, ty_top), (sx2, fy)],
                                        allow_r,
                                        protect_runways=True,
                                        forbid_crossings=True,
                                        forbid_pin_zone_crossings=True,
                                    ):
                                        flags_out.append({"net": net, "sheet": s_no, "at": [sx2, fy], "kind": "down"})
                                        _record_terminal(s_no, sx2, fy, net, flag_kind="down")
                                        pts_acc.append((sx2 + side * 24.0, ty_top + 10.0))
                                        placed = True
                                        break
                                if placed:
                                    break
                            if placed:
                                break
                    if not placed:
                        # Strictly monotonic bottom-to-top downward drops (and >=30 mil outward stub on 2-pin passives!)
                        prev_dn = monotonic_dn_reach.get((p["ref"], side_sgn), 0.0)
                        min_dn_stub = max(30.0 if is_two_pin_part else 25.0, (prev_dn + 35.0) if prev_dn > 0.0 else 0.0)
                        gnd_stubs = tuple(
                            _snap10(min_dn_stub + step_d)
                            for step_d in (0.0, 15.0, 30.0, 45.0, 65.0, 85.0, 110.0, 140.0)
                        )
                        for stub_l in gnd_stubs:
                            for dy_f in (-20.0, -15.0, -30.0):
                                sx = _snap10(gpx + side * stub_l)
                                fy = _snap10(gpy + dy_f)
                                if abs(sx - gpx) < 0.1 or abs(fy - gpy) < 0.1:
                                    continue
                                if _terminal_pos_is_safe(s_no, net, sx, fy, protect_runways=True, flag_kind="down") and _try_commit_poly(
                                    s_no,
                                    net,
                                    [*pre_p, (sx, gpy), (sx, fy)],
                                    allow_r,
                                    protect_runways=True,
                                    forbid_crossings=True,
                                    forbid_pin_zone_crossings=True,
                                ):
                                    flags_out.append({"net": net, "sheet": s_no, "at": [sx, fy], "kind": "down"})
                                    _record_terminal(s_no, sx, fy, net, flag_kind="down")
                                    pts_acc.append((sx + side * 24.0, fy - 42.0))
                                    monotonic_dn_reach[(p["ref"], side_sgn)] = max(prev_dn, abs(sx - gpx))
                                    placed = True
                                    break
                            if placed:
                                break
                    if not placed:
                        if not _place_safe_flag_fallback(s_no, net, "down", px, py, side, 0.0, allow_r, pts_acc):
                            raise ValueError(f"Sheet {s_no}: no collision-free GND flag for {p['ref']}.{p['pin']} ({net})")
            elif powers_dict.get(net) == "up" or is_power_up_fn(net):
                if abs(dy_p) > 0.5:
                    placed = False
                    pre_p, gpx, gpy = _pin_grid5_escape(px, py, dx_p, dy_p)
                    if dy_p > 0:
                        rise_cands = (30.0, 25.0, 40.0, 20.0, 50.0) if is_two_pin_part else (25.0, 30.0, 20.0, 40.0, 50.0)
                        for rise in rise_cands:
                            fy = _snap5(gpy + rise)
                            if _terminal_pos_is_safe(s_no, net, gpx, fy, flag_kind="up") and _try_commit_poly(
                                s_no, net, [*pre_p, (gpx, fy)], allow_r, protect_runways=False, forbid_pin_zone_crossings=True
                            ):
                                flags_out.append({"net": net, "sheet": s_no, "at": [gpx, fy], "kind": "up"})
                                _record_terminal(s_no, gpx, fy, net, flag_kind="up")
                                pts_acc.append((gpx, fy + 38.0))
                                placed = True
                                break
                    else:
                        # Bottom-exiting power pin: strictly DOWN >= 25-30 mil first, then SIDE -> UP (never stab body!)
                        drop_cands = (30.0, 35.0, 45.0, 25.0) if is_two_pin_part else (25.0, 35.0, 45.0, 55.0)
                        for drop in drop_cands:
                            my = _snap5(gpy - drop)
                            for sdx in (35.0, -35.0, 45.0, -45.0, 60.0, -60.0):
                                sx = _snap5(gpx + sdx)
                                fy = _snap5(my + 15.0)
                                if _terminal_pos_is_safe(s_no, net, sx, fy, flag_kind="up") and _try_commit_poly(
                                    s_no, net, [*pre_p, (gpx, my), (sx, my), (sx, fy)], allow_r, protect_runways=False, forbid_pin_zone_crossings=True
                                ):
                                    flags_out.append({"net": net, "sheet": s_no, "at": [sx, fy], "kind": "up"})
                                    _record_terminal(s_no, sx, fy, net, flag_kind="up")
                                    pts_acc.append((sx + (24.0 if sdx > 0 else -24.0), my - 10.0))
                                    placed = True
                                    break
                            if placed:
                                break
                    if not placed:
                        if not _place_safe_flag_fallback(s_no, net, "up", px, py, dx_p, dy_p, allow_r, pts_acc):
                            raise ValueError(f"Sheet {s_no}: no collision-free power flag for {p['ref']}.{p['pin']} ({net})")
                else:
                    side = dx_p if abs(dx_p) > 0.5 else 1.0
                    side_sgn = 1 if side > 0 else -1
                    pre_p, gpx, gpy = _pin_grid5_escape(px, py, side, 0.0)
                    placed = False
                    same_side_pins = [
                        q for q in pins_on_sheet
                        if q["ref"] == p["ref"] and not q["is_nc"] and (q["dir"][0] * side > 0.5)
                    ]
                    has_sig_above = any(
                        q["y"] > py + 0.5
                        and not is_gnd_down_fn(q["net"])
                        and not (powers_dict.get(q["net"]) == "up" or is_power_up_fn(q["net"]))
                        for q in same_side_pins
                    )
                    # Rule 0: If a straight horizontal stub (<=90 mil) cleanly T-junctions directly into an
                    # existing same-net vertical comb/rail on this sheet (e.g. L18 -> U16.3 VDD_1V0_PHY1 comb),
                    # tie directly into that rail instead of spawning a redundant U-hook power flag!
                    if not placed:
                        same_v_hits: list[float] = []
                        for ex_s in segs_by_sheet.get(s_no, []):
                            if ex_s["net"] == net and abs(ex_s["x1"] - ex_s["x2"]) < 0.05:
                                vx_s = ex_s["x1"]
                                if min(ex_s["y1"], ex_s["y2"]) - 0.1 <= gpy <= max(ex_s["y1"], ex_s["y2"]) + 0.1:
                                    dist_x = (vx_s - gpx) * side
                                    if 10.0 <= dist_x <= 90.0:
                                        same_v_hits.append(vx_s)
                        for hit_x in sorted(same_v_hits, key=lambda xv: abs(xv - gpx)):
                            if _try_commit_poly(
                                s_no,
                                net,
                                [*pre_p, (hit_x, gpy)],
                                allow_r,
                                protect_runways=False,
                                forbid_crossings=True,
                                forbid_pin_zone_crossings=True,
                            ):
                                placed = True
                                break
                    # Rule A: Multi-Rail IC/PMIC Edge (>=3 distinct power rails, e.g. RK806_1_LDO轨 U5.4) OR
                    # heavily interleaved connector edge (>=3 interleaved rail islands) ->
                    # straight parallel horizontal stubs (45–50 mil) into clean aligned Off-Page Ports (ZERO crossings!).
                    if (p["ref"], side_sgn) in multi_rail_port_edges or (p["ref"], side_sgn) in interleaved_port_edges:
                        placed = _place_horiz_rail_port(p, side, pre_p, gpx, gpy, allow_r, pts_acc)
                    # Rule B: Power pin trapped directly below a horizontal signal wire (e.g. U16.3 pin 8 AVDD10
                    # under REG_OUT->L18, or USBLC6 Pin 5 VBUS between I/O1 & I/O2) ->
                    # 1) Try clean straight horizontal corridor past neighbor signal OPCs to local UP T-flag if clear,
                    # 2) Else try a clean L-drop horizontal PORT (ZERO awkward U-hook & ZERO blank T-flag!),
                    # 3) Else deep-clearance drop (>= 50 mil below signal wire) before turning UP.
                    if not placed and has_sig_above:
                        # 1) Direct horizontal PORT (cleanest when no inductor/component directly blocks y=gpy)
                        placed = _place_horiz_rail_port(
                            p, side, pre_p, gpx, gpy, allow_r, pts_acc, stub_cands=(35.0, 45.0, 55.0, 25.0)
                        )
                    if not placed and has_sig_above:
                        # 2) Clean short L-drop below blocking component/wire -> horizontal PORT (no U-turn!)
                        min_y_side = min((q["y"] for q in same_side_pins), default=py)
                        p_dx_u = 1 if side > 0 else -1
                        for step_x in (20.0, 30.0, 45.0):
                            sx1 = _snap5(gpx + side * step_x)
                            for dy_drop in (25.0, 35.0, 45.0, 55.0):
                                ty_p = _snap5(min_y_side - dy_drop)
                                for out_x in (20.0, 35.0, 50.0):
                                    tx_p = _snap5(sx1 + side * out_x)
                                    if _terminal_pos_is_safe(s_no, net, tx_p, ty_p, port_dx=p_dx_u) and _try_commit_poly(
                                        s_no,
                                        net,
                                        [*pre_p, (sx1, gpy), (sx1, ty_p), (tx_p, ty_p)],
                                        allow_r,
                                        protect_runways=True,
                                        forbid_crossings=True,
                                        forbid_pin_zone_crossings=True,
                                    ):
                                        ports_out.append({"net": net, "sheet": s_no, "at": [tx_p, ty_p], "kind": "BI", "direction": [p_dx_u, 0]})
                                        _record_terminal(s_no, tx_p, ty_p, net, port_dx=p_dx_u)
                                        pts_acc.append((tx_p + p_dx_u * _port_reach(net, 110.0), ty_p))
                                        placed = True
                                        break
                                if placed:
                                    break
                            if placed:
                                break
                    if not placed and has_sig_above:
                        # 3) Deep-clearance drop (>= 55 mil below signal wire) -> UP T-bar so label never hits wire above!
                        min_y_side = min((q["y"] for q in same_side_pins), default=py)
                        for step_x in (50.0, 60.0, 25.0, 35.0, 45.0):
                            sx1 = _snap5(gpx + side * step_x)
                            for dy_under in (55.0, 65.0, 75.0, 45.0):
                                ty_bot = _snap5(min_y_side - dy_under)
                                for out_x in (65.0, 85.0, 110.0, 135.0):
                                    sx2 = _snap10(gpx + side * out_x)
                                    fy = _snap10(ty_bot + 10.0)
                                    if (
                                        fy <= gpy - 40.0
                                        and _terminal_pos_is_safe(s_no, net, sx2, fy, protect_runways=True, flag_kind="up")
                                        and _try_commit_poly(
                                            s_no,
                                            net,
                                            [*pre_p, (sx1, gpy), (sx1, ty_bot), (sx2, ty_bot), (sx2, fy)],
                                            allow_r,
                                            protect_runways=True,
                                            forbid_crossings=True,
                                            forbid_pin_zone_crossings=True,
                                        )
                                    ):
                                        flags_out.append({"net": net, "sheet": s_no, "at": [sx2, fy], "kind": "up"})
                                        _record_terminal(s_no, sx2, fy, net, flag_kind="up")
                                        pts_acc.append((sx2 + side * 30.0, ty_bot - 15.0))
                                        placed = True
                                        break
                                if placed:
                                    break
                            if placed:
                                break
                    if not placed:
                        # Strictly monotonic top-to-bottom upward T-bar fanout (1-2 rails on an edge):
                        # topmost pin turns UP closest to the IC; lower pin MUST extend strictly past the upper
                        # pin's riser + label width + 30 mil BEFORE turning UP -> mathematically 0 crossings!
                        prev_up = monotonic_up_reach.get((p["ref"], side_sgn), 0.0)
                        lbl_clear_w = _snap10(max(45.0, len(net) * 6.4 + 30.0))
                        base_stub = max(30.0 if is_two_pin_part else 25.0, (prev_up + lbl_clear_w) if prev_up > 0.0 else 0.0)
                        pwr_stubs = tuple(
                            _snap10(base_stub + extra_p)
                            for extra_p in (0.0, 20.0, 40.0, 65.0, 95.0, 130.0)
                        )
                        for stub_l in pwr_stubs:
                            for dy_f in (15.0, 20.0, 30.0):
                                sx = _snap10(gpx + side * stub_l)
                                fy = _snap10(gpy + dy_f)
                                if abs(sx - gpx) < 0.1 or abs(fy - gpy) < 0.1:
                                    continue
                                if _terminal_pos_is_safe(s_no, net, sx, fy, protect_runways=True, flag_kind="up") and _try_commit_poly(
                                    s_no,
                                    net,
                                    [*pre_p, (sx, gpy), (sx, fy)],
                                    allow_r,
                                    protect_runways=True,
                                    forbid_crossings=True,
                                    forbid_pin_zone_crossings=True,
                                ):
                                    flags_out.append({"net": net, "sheet": s_no, "at": [sx, fy], "kind": "up"})
                                    _record_terminal(s_no, sx, fy, net, flag_kind="up")
                                    pts_acc.append((sx + side * 30.0, fy + 38.0))
                                    monotonic_up_reach[(p["ref"], side_sgn)] = max(prev_up, abs(sx - gpx))
                                    placed = True
                                    break
                            if placed:
                                break
                    if not placed:
                        if not _place_safe_flag_fallback(s_no, net, "up", px, py, side, 0.0, allow_r, pts_acc):
                            raise ValueError(f"Sheet {s_no}: no collision-free power flag for {p['ref']}.{p['pin']} ({net})")
            else:
                # Signal pin: crisp horizontal stub + Net Port (`IN`/`OUT`/`BI`) snapped onto 5-unit grid
                side = dx_p if abs(dx_p) > 0.5 else (-1.0 if p["x"] <= p["cx"] else 1.0)
                pre_p, gpx, gpy = _pin_grid5_escape(px, py, dx_p if abs(dx_p) > 0.5 else (0.0 if abs(dy_p) > 0.5 else side), dy_p)
                placed = False
                if abs(dy_p) > 0.5:
                    # Vertical signal pin on shunt/pullup or edge: staggered vertical exit then horizontal port (5-grid!)
                    for fc_v, fpz_v in ((True, True), (False, True), (False, False)):
                        for vy_off in (15.0, 25.0, 35.0, 45.0, 55.0, 70.0, 85.0, 100.0, 120.0, 145.0, 175.0, 210.0, 250.0, 290.0):
                            ny = _snap5(gpy + dy_p * vy_off)
                            for slen in (-25.0, 25.0, -40.0, 40.0, -60.0, 60.0, -85.0, 85.0, -110.0, 110.0, -150.0, 150.0, -200.0, 200.0, -260.0, 260.0):
                                tx = _snap5(gpx + slen)
                                p_dx = 1 if slen > 0 else -1
                                if _terminal_pos_is_safe(s_no, net, tx, ny, port_dx=p_dx) and _try_commit_poly(
                                    s_no, net, [*pre_p, (gpx, ny), (tx, ny)], allow_r,
                                    protect_runways=False, forbid_crossings=fc_v, forbid_pin_zone_crossings=fpz_v,
                                ):
                                    ports_out.append({"net": net, "sheet": s_no, "at": [tx, ny], "kind": "BI", "direction": [p_dx, 0]})
                                    _record_terminal(s_no, tx, ny, net, port_dx=p_dx)
                                    pts_acc.append((tx + p_dx * _port_reach(net, 110.0), ny))
                                    placed = True
                                    break
                            if placed:
                                break
                        if placed:
                            break
                else:
                    p_dx = 1 if side > 0 else -1
                    opc_kind = _infer_opc_kind(net, p.get("name", ""))
                    min_stub = dense_ic_opc_min_stub.get((s_no, p["ref"], p_dx), 25.0)
                    # Scale OPC stagger step dynamically by actual label character width (prevents 8+ char labels
                    # like I2S_BCLK / I2S_LRCK from colliding at fixed 15-mil steps!)
                    lbl_step = max(15.0, round(max(len(net) * 5.5, 20.0) / 5.0) * 5.0)
                    cand_slens = (
                        (
                            min_stub,
                            min_stub + lbl_step,
                            min_stub + 2.0 * lbl_step,
                            min_stub + 3.0 * lbl_step,
                            min_stub + 4.0 * lbl_step,
                        )
                        if min_stub > 25.0
                        else tuple(
                            dict.fromkeys(
                                (
                                    25.0,
                                    25.0 + lbl_step,
                                    25.0 + 2.0 * lbl_step,
                                    20.0,
                                    25.0 + 3.0 * lbl_step,
                                    25.0 + 4.0 * lbl_step,
                                    15.0,
                                )
                            )
                        )
                    )
                    for fc_h, fpz_h in ((True, True), (False, True), (False, False)):
                        for slen in cand_slens:
                            tx = _snap5(gpx + side * slen)
                            if _terminal_pos_is_safe(s_no, net, tx, gpy, port_dx=p_dx) and _try_commit_poly(
                                s_no, net, [*pre_p, (tx, gpy)], allow_r,
                                protect_runways=False, forbid_crossings=fc_h, forbid_pin_zone_crossings=fpz_h,
                            ):
                                ports_out.append({"net": net, "sheet": s_no, "at": [tx, gpy], "kind": opc_kind, "direction": [p_dx, 0]})
                                _record_terminal(s_no, tx, gpy, net, port_dx=p_dx)
                                pts_acc.append((tx + p_dx * _port_reach(net, 105.0), gpy))
                                placed = True
                                break
                        if placed:
                            break
                if not placed:
                    # Ordered clean-first fallback: protect pin runways & zero crossings with >=20-mil elbows FIRST
                    # so a blocked signal pin NEVER drops a 5-mil vertical wall across unwired sibling pins!
                    fb_passes = (
                        ("full", True, True, True, (50.0, 60.0, 75.0, 95.0, 125.0, 160.0, 200.0, 250.0, 310.0, 25.0, 35.0, 20.0)),
                        ("full", True, False, True, (50.0, 60.0, 75.0, 95.0, 125.0, 160.0, 200.0, 250.0, 310.0, 25.0, 35.0, 20.0)),
                        ("full", False, False, True, (50.0, 60.0, 75.0, 95.0, 125.0, 160.0, 200.0, 250.0, 310.0, 25.0, 35.0, 20.0, 15.0)),
                        ("body_only", False, False, True, (50.0, 60.0, 75.0, 95.0, 125.0, 160.0, 200.0, 250.0, 310.0, 25.0, 35.0)),
                        ("body_only", False, False, False, (55.0, 75.0, 95.0, 125.0, 160.0, 200.0, 250.0, 310.0, 20.0, 35.0, 15.0, 10.0)),
                        ("none", False, False, False, (55.0, 75.0, 95.0, 125.0, 160.0, 200.0, 250.0, 310.0, 20.0, 35.0, 15.0, 10.0)),
                    )
                    for vis_mode, pr_rw, fc_fb, fpz_fb, dist_list in fb_passes:
                        for distance in dist_list:
                            elbow = (_snap5(gpx + dx_p * distance), _snap5(gpy + dy_p * distance))
                            for offset in (0.0, 10.0, -10.0, 20.0, -20.0, 35.0, -35.0, 50.0, -50.0, 70.0, -70.0, 100.0, -100.0, 140.0, -140.0, 190.0, -190.0, 250.0, -250.0, 320.0, -320.0):
                                at = (_snap5(elbow[0] + abs(dy_p) * offset), _snap5(elbow[1] + abs(dx_p) * offset))
                                fb_dx = 1 if at[0] > elbow[0] else (-1 if at[0] < elbow[0] else (1 if side > 0 else -1))
                                chk_dx = 0 if vis_mode == "none" else fb_dx
                                chk_term = vis_mode == "full"
                                if (
                                    _terminal_pos_is_safe(s_no, net, *at, protect_runways=pr_rw, port_dx=chk_dx, check_terminal_overlaps=chk_term)
                                    and _try_commit_poly(
                                        s_no,
                                        net,
                                        [*pre_p, elbow, at],
                                        allow_r,
                                        protect_runways=pr_rw,
                                        forbid_crossings=fc_fb,
                                        forbid_pin_zone_crossings=fpz_fb,
                                    )
                                ):
                                    ports_out.append({"net": net, "sheet": s_no, "at": list(at), "kind": "BI", "direction": [fb_dx, 0]})
                                    _record_terminal(s_no, at[0], at[1], net, port_dx=fb_dx)
                                    pts_acc.append((at[0] + fb_dx * _port_reach(net, 125.0), at[1]))
                                    placed = True
                                    break
                            if placed:
                                break
                        if placed:
                            break
                    if not placed:
                        raise ValueError(f"Sheet {s_no}: no collision-free port for {p['ref']}.{p['pin']} ({net})")

            wired_pins.add((s_no, p["ref"], p["pin"]))

    if link_all_islands:
        islands = group_schematic_conductors([
            {"sheet": sheet, "net": edge["net"], "points": [(edge["x1"], edge["y1"]), (edge["x2"], edge["y2"])]}
            for sheet, edges in segs_by_sheet.items() for edge in edges
        ])
        net_counts: dict[str, int] = {}
        for island in islands:
            net_counts[island["net"]] = net_counts.get(island["net"], 0) + 1
        for island in islands:
            sheet, net, edges = island["sheet"], island["net"], island["segments"]
            if net_counts[net] == 1:
                continue
            endpoints = {point for edge in edges for point in edge}
            if any((x, y) in endpoints and name == net for x, y, name in terminals_by_sheet.get(sheet, [])):
                continue
            owners = {p["block"] for p in sheet_pins[sheet] if p["net"] == net and (p["x"], p["y"]) in endpoints}
            if not owners:
                continue
            island_refs = {p["ref"] for p in sheet_pins[sheet] if p["net"] == net and (p["x"], p["y"]) in endpoints}
            is_pwr_isl = is_power_up_fn(net)
            is_gnd_isl = is_gnd_down_fn(net)
            found = False

            def _emit_island_terminal(
                tx: float,
                ty: float,
                p_dx: int,
                *,
                s_no_i: int = sheet,
                n_i: str = net,
                own_i: set[int] = owners,
                pwr_i: bool = is_pwr_isl,
                gnd_i: bool = is_gnd_isl,
            ) -> None:
                if pwr_i:
                    flags_out.append({"net": n_i, "sheet": s_no_i, "at": [tx, ty], "kind": "up"})
                    _record_terminal(s_no_i, tx, ty, n_i, flag_kind="up")
                    block_extents[min(own_i)].append((tx, ty + 25.0))
                elif gnd_i:
                    flags_out.append({"net": n_i, "sheet": s_no_i, "at": [tx, ty], "kind": "down"})
                    _record_terminal(s_no_i, tx, ty, n_i, flag_kind="down")
                    block_extents[min(own_i)].append((tx, ty - 25.0))
                else:
                    ports_out.append({"net": n_i, "sheet": s_no_i, "at": [tx, ty], "kind": "BI", "direction": [p_dx, 0]})
                    _record_terminal(s_no_i, tx, ty, n_i, port_dx=p_dx)
                    block_extents[min(own_i)].append((tx + p_dx * _port_reach(n_i, 100.0), ty))

            for strict_vis in (True, False):
                # 1. Direct orthogonal tap from longest island segment midpoint
                for (x1, y1), (x2, y2) in sorted(edges, key=lambda edge: -math.dist(*edge)):
                    tap = (x1, round((y1 + y2) / 10) * 5) if x1 == x2 else (round((x1 + x2) / 10) * 5, y1)
                    x, y = tap
                    if tap in endpoints or math.dist((x1, y1), (x2, y2)) < 15:
                        continue
                    if is_pwr_isl:
                        cand_offs = (15, 25, 35, 50) if y1 == y2 else (20, -20, 35, -35)
                    elif is_gnd_isl:
                        cand_offs = (-15, -25, -35, -50) if y1 == y2 else (20, -20, 35, -35)
                    else:
                        cand_offs = (20, -20, 30, -30, 45, -45, 60, -60, 80, -80)
                    for offset in cand_offs:
                        tx, ty = (x + offset, y) if x1 == x2 else (x, y + offset)
                        p_dx = 1 if tx >= x else -1
                        chk_pdx = 0 if (is_pwr_isl or is_gnd_isl or not strict_vis) else p_dx
                        chk_fk = ("up" if is_pwr_isl else ("down" if is_gnd_isl else "")) if strict_vis else ""
                        if (_terminal_pos_is_safe(sheet, net, tx, ty, port_dx=chk_pdx, flag_kind=chk_fk)
                                and _seg_is_safe(sheet, net, x, y, tx, ty, allowed_refs=island_refs)):
                            _add_segment_with_t_splits(sheet, net, x, y, tx, ty)
                            _emit_island_terminal(tx, ty, p_dx)
                            found = True
                            break
                    if found:
                        break
                if found:
                    break
                # 2. Fallback: 2-segment L-shaped stub from any island endpoint (with allowed_refs!)
                for (ex, ey) in sorted(endpoints):
                    d1_cands = (
                        ((0, 15), (0, 25), (0, 40), (20, 0), (-20, 0), (35, 0), (-35, 0), (0, -20))
                        if is_pwr_isl
                        else (
                            ((0, -15), (0, -25), (0, -40), (20, 0), (-20, 0), (35, 0), (-35, 0), (0, 20))
                            if is_gnd_isl
                            else ((0, 20), (0, -20), (0, 35), (0, -35), (20, 0), (-20, 0), (0, 50), (0, -50), (35, 0), (-35, 0))
                        )
                    )
                    for d1x, d1y in d1_cands:
                        mx, my = ex + d1x, ey + d1y
                        if not _seg_is_safe(sheet, net, ex, ey, mx, my, allowed_refs=island_refs):
                            continue
                        if is_pwr_isl or is_gnd_isl:
                            chk_fk = ("up" if is_pwr_isl else "down") if strict_vis else ""
                            if (d1y > 0 and is_pwr_isl) or (d1y < 0 and is_gnd_isl):
                                if _terminal_pos_is_safe(sheet, net, mx, my, flag_kind=chk_fk):
                                    _add_segment_with_t_splits(sheet, net, ex, ey, mx, my)
                                    _emit_island_terminal(mx, my, 1)
                                    found = True
                                    break
                            for d2y in ((15, 25, 40) if is_pwr_isl else (-15, -25, -40)):
                                tx, ty = mx, my + d2y
                                if (
                                    _terminal_pos_is_safe(sheet, net, tx, ty, flag_kind=chk_fk)
                                    and _seg_is_safe(sheet, net, mx, my, tx, ty, allowed_refs=island_refs)
                                ):
                                    _add_segment_with_t_splits(sheet, net, ex, ey, mx, my)
                                    _add_segment_with_t_splits(sheet, net, mx, my, tx, ty)
                                    _emit_island_terminal(tx, ty, 1)
                                    found = True
                                    break
                        else:
                            for d2x in (25, -25, 40, -40, 60, -60, 85, -85):
                                tx, ty = mx + d2x, my
                                p_dx = 1 if d2x > 0 else -1
                                chk_pdx = p_dx if strict_vis else 0
                                if (
                                    _terminal_pos_is_safe(sheet, net, tx, ty, port_dx=chk_pdx)
                                    and _seg_is_safe(sheet, net, mx, my, tx, ty, allowed_refs=island_refs)
                                ):
                                    _add_segment_with_t_splits(sheet, net, ex, ey, mx, my)
                                    _add_segment_with_t_splits(sheet, net, mx, my, tx, ty)
                                    _emit_island_terminal(tx, ty, p_dx)
                                    found = True
                                    break
                        if found:
                            break
                    if found:
                        break
                if found:
                    break
            if not found:
                raise ValueError(f"Sheet {sheet}: no collision-free native connector for isolated {net} conductor")

    # Post-pass: snap ALL off-10-grid power/GND flags (e.g. from half-grid symbol pins or compact topologies)
    # onto exact 10-unit schematic grid points to eliminate EasyEDA `NETOBJECTONGRID` half-grid warnings!
    def _is_on_grid10(x_v: float, y_v: float, eps: float = 0.05) -> bool:
        return abs(x_v - _snap10(x_v)) <= eps and abs(y_v - _snap10(y_v)) <= eps

    def _prune_dangling_moved_anchor(s_no: int, net_nm: str, old_xy: tuple[float, float]) -> None:
        """Trim dead degree-1 backtrack stubs left when snapping a flag/port back along its incoming wire."""
        cur = old_xy
        for _ in range(4):
            if any(_pt_eq((p["x"], p["y"]), cur, eps=0.5) for p in sheet_pins.get(s_no, [])):
                return
            if any(
                int(f["sheet"]) == s_no and _pt_eq((float(f["at"][0]), float(f["at"][1])), cur, eps=0.5)
                for f in flags_out
            ):
                return
            if any(
                int(po["sheet"]) == s_no and _pt_eq((float(po["at"][0]), float(po["at"][1])), cur, eps=0.5)
                for po in ports_out
            ):
                return
            segs_s = segs_by_sheet.get(s_no, [])
            inc = [
                (idx_s, seg_s)
                for idx_s, seg_s in enumerate(segs_s)
                if seg_s["net"] == net_nm
                and (
                    _pt_eq((seg_s["x1"], seg_s["y1"]), cur, eps=0.5)
                    or _pt_eq((seg_s["x2"], seg_s["y2"]), cur, eps=0.5)
                )
            ]
            if len(inc) != 1:
                return
            idx_rm, seg_rm = inc[0]
            other = (
                (seg_rm["x2"], seg_rm["y2"])
                if _pt_eq((seg_rm["x1"], seg_rm["y1"]), cur, eps=0.5)
                else (seg_rm["x1"], seg_rm["y1"])
            )
            segs_s.pop(idx_rm)
            cur = other

    for fl in flags_out:
        fx, fy = float(fl["at"][0]), float(fl["at"][1])
        if _is_on_grid10(fx, fy):
            fl["at"] = [_snap10(fx), _snap10(fy)]
            continue
        s_fl = int(fl["sheet"])
        net_fl = str(fl["net"])
        kind_fl = str(fl.get("kind") or "up")
        v_dir_fl = 1.0 if kind_fl == "up" else -1.0
        gx_cands: list[float] = []
        if abs(fx - _snap10(fx)) <= 0.05:
            gx_cands.append(_snap10(fx))
        else:
            gx_cands.extend([float(math.floor(fx / 10.0) * 10), float(math.ceil(fx / 10.0) * 10)])
        gx_cands.extend([_snap10(fx) + 10.0, _snap10(fx) - 10.0, _snap10(fx) + 20.0, _snap10(fx) - 20.0])
        gy_base = float(math.ceil(fy / 10.0) * 10) if kind_fl == "up" else float(math.floor(fy / 10.0) * 10)
        gy_cands = [gy_base, gy_base + v_dir_fl * 10.0, gy_base + v_dir_fl * 20.0, gy_base - v_dir_fl * 10.0]

        snapped_fl = False
        for strict_vis in (True, False):
            fk_chk = kind_fl if strict_vis else ""
            for gy in gy_cands:
                for gx in dict.fromkeys(gx_cands):
                    if _pt_eq((fx, fy), (gx, gy)):
                        continue
                    polys: list[list[tuple[float, float]]] = []
                    if abs(fx - gx) < 0.05 or abs(fy - gy) < 0.05:
                        polys.append([(fx, fy), (gx, gy)])
                    else:
                        polys.append([(fx, fy), (fx, gy), (gx, gy)])
                        polys.append([(fx, fy), (gx, fy), (gx, gy)])
                    for poly in polys:
                        if _terminal_pos_is_safe(
                            s_fl, net_fl, gx, gy, flag_kind=fk_chk, physical_flag_kind=kind_fl, ignore_flag_pos=(fx, fy)
                        ) and _try_commit_poly(
                            s_fl, net_fl, poly, set(), protect_runways=False, forbid_pin_zone_crossings=True
                        ):
                            fl["at"] = [gx, gy]
                            _prune_dangling_moved_anchor(s_fl, net_fl, (fx, fy))
                            # Replace old flag anchor/box with the snapped grid10 location
                            if s_fl in terminals_by_sheet:
                                terminals_by_sheet[s_fl] = [
                                    it for it in terminals_by_sheet[s_fl] if not (_pt_eq((it[0], it[1]), (fx, fy), eps=0.5) and it[2] == net_fl)
                                ]
                            if s_fl in flag_positions_by_sheet:
                                flag_positions_by_sheet[s_fl] = [
                                    it for it in flag_positions_by_sheet[s_fl] if not _pt_eq((it[0], it[1]), (fx, fy), eps=0.5)
                                ]
                            if s_fl in flag_bboxes_by_sheet:
                                flag_bboxes_by_sheet[s_fl] = [
                                    it for it in flag_bboxes_by_sheet[s_fl] if not _pt_eq((it[5], it[6]), (fx, fy), eps=0.5)
                                ]
                            _record_terminal(s_fl, gx, gy, net_fl, flag_kind=kind_fl)
                            for _b_k, pts_b in block_extents.items():
                                if any(abs(pt[0] - fx) < 40.0 and abs(pt[1] - fy) < 40.0 for pt in pts_b):
                                    pts_b.append((gx, gy + v_dir_fl * 24.0))
                                    break
                            snapped_fl = True
                            break
                    if snapped_fl:
                        break
                if snapped_fl:
                    break
            if snapped_fl:
                break

    # Also snap off-10-grid / off-5-grid net ports cleanly onto exact 5/10-unit grid points when collision-free
    for pt_o in ports_out:
        px_o, py_o = float(pt_o["at"][0]), float(pt_o["at"][1])
        if _is_on_grid10(px_o, py_o):
            pt_o["at"] = [_snap10(px_o), _snap10(py_o)]
            continue
        s_po = int(pt_o["sheet"])
        net_po = str(pt_o["net"])
        dir_po = pt_o.get("direction") or [1, 0]
        p_dx_o = 1 if float(dir_po[0]) >= 0 else -1
        gx_p = float(math.ceil(px_o / 10.0) * 10) if p_dx_o > 0 else float(math.floor(px_o / 10.0) * 10)
        gy_p = _snap10(py_o) if abs(py_o - _snap10(py_o)) <= 0.05 else _snap5(py_o)
        if abs(py_o - gy_p) <= 0.05 and abs(px_o - gx_p) > 0.05:
            if _terminal_pos_is_safe(s_po, net_po, gx_p, gy_p, port_dx=p_dx_o) and _try_commit_poly(
                s_po, net_po, [(px_o, py_o), (gx_p, gy_p)], set(), protect_runways=False
            ):
                pt_o["at"] = [gx_p, gy_p]
                _prune_dangling_moved_anchor(s_po, net_po, (px_o, py_o))
                _record_terminal(s_po, gx_p, gy_p, net_po, port_dx=p_dx_o)
        elif not _is_on_grid5(px_o) or not _is_on_grid5(py_o):
            gx_5 = _outward_grid5(px_o, float(p_dx_o))
            gy_5 = _snap5(py_o)
            poly_5 = [(px_o, py_o), (gx_5, py_o), (gx_5, gy_5)] if abs(py_o - gy_5) > 0.05 else [(px_o, py_o), (gx_5, gy_5)]
            if _terminal_pos_is_safe(s_po, net_po, gx_5, gy_5, port_dx=p_dx_o) and _try_commit_poly(
                s_po, net_po, poly_5, set(), protect_runways=False
            ):
                pt_o["at"] = [gx_5, gy_5]
                _prune_dangling_moved_anchor(s_po, net_po, (px_o, py_o))
                _record_terminal(s_po, gx_5, gy_5, net_po, port_dx=p_dx_o)

    # Build per-sheet component extent boxes (mirroring `design.js:partExtent` for clean label-free midpoint placement!)
    sheet_part_extents: dict[int, list[tuple[float, float, float, float]]] = {}
    for gp in geom_parts:
        s_no = int(gp["sheet"])
        cx, cy, rot = float(gp["place"][0]), float(gp["place"][1]), int(gp["place"][2]) % 360
        bb = gp.get("bbox") or {"x1": -20, "y1": -20, "x2": 20, "y2": 20}
        corners = [(bb["x1"], bb["y1"]), (bb["x2"], bb["y1"]), (bb["x2"], bb["y2"]), (bb["x1"], bb["y2"])]
        rad = math.radians(rot)
        ca, sa = math.cos(rad), math.sin(rad)
        ex_xs = [cx + x * ca - y * sa for x, y in corners] + [cx - 10.0, cx + 36.0]
        ex_ys = [cy + x * sa + y * ca for x, y in corners] + [cy + 16.0, cy + 34.0]
        for pin in gp.get("pins") or []:
            ex_xs.append(float(pin["sheetAt"][0]))
            ex_ys.append(float(pin["sheetAt"][1]))
        sheet_part_extents.setdefault(s_no, []).append((min(ex_xs) + 10.0, min(ex_ys) + 10.0, max(ex_xs) - 10.0, max(ex_ys) - 10.0))

    def _pt_in_any_extent(s_no: int, px_t: float, py_t: float) -> bool:
        for ex1, ey1, ex2, ey2 in sheet_part_extents.get(s_no, []):
            if ex1 < ex2 and ey1 < ey2 and ex1 <= px_t <= ex2 and ey1 <= py_t <= ey2:
                return True
        return False

    def _label_anchor_of_single(a_pt: tuple[float, float], b_pt: tuple[float, float]) -> tuple[float, float]:
        if abs(a_pt[0] - b_pt[0]) < 0.05:
            return (_snap5(b_pt[0] + 5.0), _snap5(b_pt[1]))
        leftward = b_pt[0] < a_pt[0]
        return (_snap5(b_pt[0] + (-3.0 if leftward else 3.0)), _snap5(b_pt[1]))

    # Serialize canonical segments into `sch.wires` with clean non-overlapping label anchor placement (`L009=0`)!
    wires_out: list[dict[str, Any]] = []
    for s_no, slist in sorted(segs_by_sheet.items()):
        for sg in slist:
            p1 = (round(sg["x1"], 3), round(sg["y1"], 3))
            p2 = (round(sg["x2"], 3), round(sg["y2"], 3))
            a_lbl = _label_anchor_of_single(p1, p2)
            if link_all_islands or not _pt_in_any_extent(s_no, a_lbl[0], a_lbl[1]):
                pts_emit = [[p1[0], p1[1]], [p2[0], p2[1]]]
            else:
                # Try reversing segment direction so free end is p2
                r_lbl = _label_anchor_of_single(p2, p1)
                if not _pt_in_any_extent(s_no, r_lbl[0], r_lbl[1]):
                    pts_emit = [[p2[0], p2[1]], [p1[0], p1[1]]]
                else:
                    # Direct pin-to-pin segment: split into 2 collinear sub-segments so `eprj3.js` places the NET
                    # anchor in the open middle between components instead of on top of `p2`!
                    seg_len = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
                    if seg_len >= 12.0:
                        best_pts = [[p1[0], p1[1]], [p2[0], p2[1]]]
                        for frac in (0.15, 0.85, 0.25, 0.75, 0.50):
                            mx = _snap5(p1[0] + (p2[0] - p1[0]) * frac) if abs(p1[1] - p2[1]) < 0.05 else p1[0]
                            my = _snap5(p1[1] + (p2[1] - p1[1]) * frac) if abs(p1[0] - p2[0]) < 0.05 else p1[1]
                            if _pt_eq((mx, my), p1) or _pt_eq((mx, my), p2):
                                continue
                            # For 2-seg wire [p1, m, p2], eprj3.js puts NET at midpoint of [m -> p2] (+5 if vertical)
                            lx = _snap5(0.5 * (mx + p2[0]) + (5.0 if abs(p1[0] - p2[0]) < 0.05 else 0.0))
                            ly = _snap5(0.5 * (my + p2[1]))
                            if not _pt_in_any_extent(s_no, lx, ly):
                                best_pts = [[p1[0], p1[1]], [mx, my], [p2[0], p2[1]]]
                                break
                        pts_emit = best_pts
                    else:
                        pts_emit = [[p1[0], p1[1]], [p2[0], p2[1]]]
            wires_out.append(
                {
                    "net": sg["net"],
                    "sheet": s_no,
                    "label": bool(sg["label"]),
                    "points": pts_emit,
                }
            )

    # Sweep ALL final flags, ports, and wire endpoints into `block_extents` using TRUE rendered text extents
    # (GND: y - 42 mil covering triangle + `GND` text + breathing room; UP power: y + 38 mil covering bar + label;
    # PORT: chevron + full label width + 20 mil) so NO element or label can EVER clip its dashed Bento border!
    block_sheet_map = {b_idx: int(norm_blocks[b_idx]["sheet"]) for b_idx in range(len(norm_blocks))}
    sheet_to_blocks: dict[int, list[int]] = {}
    for b_i, s_i in block_sheet_map.items():
        sheet_to_blocks.setdefault(s_i, []).append(b_i)

    def _owner_block_for_pt(s_i: int, px_q: float, py_q: float) -> int | None:
        cands = sheet_to_blocks.get(s_i) or []
        if len(cands) == 1:
            return cands[0]
        if not cands:
            return None
        best_b = cands[0]
        best_d = float("inf")
        for b_i in cands:
            pts_b = block_extents.get(b_i) or []
            if not pts_b:
                continue
            bx0, bx1 = min(pt[0] for pt in pts_b), max(pt[0] for pt in pts_b)
            by0, by1 = min(pt[1] for pt in pts_b), max(pt[1] for pt in pts_b)
            dx_d = max(bx0 - px_q, 0.0, px_q - bx1)
            dy_d = max(by0 - py_q, 0.0, py_q - by1)
            d = math.hypot(dx_d, dy_d)
            if d < best_d:
                best_d = d
                best_b = b_i
        return best_b

    for fl in flags_out:
        s_fl = int(fl["sheet"])
        fx, fy = float(fl["at"][0]), float(fl["at"][1])
        net_fl = str(fl["net"])
        b_own = _owner_block_for_pt(s_fl, fx, fy)
        if b_own is None:
            continue
        hw_fl = max(18.0, len(net_fl) * 3.3) + 6.0
        if str(fl.get("kind") or "up") == "down":
            down_ext = 36.0 if (tight_frames or compact_frames) else 42.0
            block_extents.setdefault(b_own, []).extend([(fx - hw_fl, fy - down_ext), (fx + hw_fl, fy + 4.0)])
        else:
            up_ext = 30.0 if (tight_frames or compact_frames) else 38.0
            block_extents.setdefault(b_own, []).extend([(fx - hw_fl, fy - 4.0), (fx + hw_fl, fy + up_ext)])

    for po in ports_out:
        s_po = int(po["sheet"])
        px_o, py_o = float(po["at"][0]), float(po["at"][1])
        net_po = str(po["net"])
        dir_po = po.get("direction") or [1, 0]
        p_dx_o = 1 if float(dir_po[0]) >= 0 else -1
        b_own = _owner_block_for_pt(s_po, px_o, py_o)
        if b_own is None:
            continue
        reach_o = max(44.0, 22.0 + len(net_po) * (5.8 if (tight_frames or compact_frames) else 6.2) + (8.0 if (tight_frames or compact_frames) else 14.0))
        block_extents.setdefault(b_own, []).extend([
            (px_o + p_dx_o * reach_o, py_o - 10.0),
            (px_o + p_dx_o * reach_o, py_o + 10.0),
        ])

    # Compute crisp non-overlapping Bento frames wrapping each block (with full title + bottom label breathing room!)
    frames_out: dict[str, list[float]] = {}
    f_pad_x = 12.0 if tight_frames else (14.0 if compact_frames else 25.0)
    f_pad_bot = 8.0 if tight_frames else (10.0 if compact_frames else 22.0)
    f_pad_top = 34.0 if tight_frames else (38.0 if compact_frames else 58.0)
    for b_idx, pts in block_extents.items():
        if not pts:
            continue
        xs = [pt[0] for pt in pts]
        ys = [pt[1] for pt in pts]
        fx1 = float(math.floor((min(xs) - f_pad_x) / 10.0) * 10)
        fy1 = float(math.floor((min(ys) - f_pad_bot) / 10.0) * 10)
        fx2 = float(math.ceil((max(xs) + f_pad_x) / 10.0) * 10)
        fy2 = float(math.ceil((max(ys) + f_pad_top) / 10.0) * 10)
        # Enforce minimum dashed-box width >= title_text_width + 36 so narrow decoupling frames never clip titles!
        blk_title = str(norm_blocks[b_idx].get("title") or "") if b_idx < len(norm_blocks) else ""
        min_title_w = float(math.ceil((_estimate_title_text_width(blk_title, compact=compact_frames) + 36.0) / 10.0) * 10)
        if (fx2 - fx1) < min_title_w:
            fx2 = fx1 + min_title_w
        frames_out[str(b_idx + 1)] = [fx1, fy1, fx2, fy2]

    # Clamp any marginally overlapping adjacent frames cleanly at their midpoint (`>= 10 mil` gutter, L005=0!)
    fkeys = sorted(frames_out.keys(), key=int)
    for i_f in range(len(fkeys)):
        ka = fkeys[i_f]
        sa = block_sheet_map.get(int(ka) - 1, 1)
        for j_f in range(i_f + 1, len(fkeys)):
            kb = fkeys[j_f]
            if block_sheet_map.get(int(kb) - 1, 1) != sa:
                continue
            fa, fb = frames_out[ka], frames_out[kb]
            ox = min(fa[2], fb[2]) - max(fa[0], fb[0])
            oy = min(fa[3], fb[3]) - max(fa[1], fb[1])
            if ox > -5.0 and oy > -5.0:
                if ox <= oy:
                    if fa[0] <= fb[0]:
                        mid = _snap10(0.5 * (fa[2] + fb[0]))
                        fa[2] = min(fa[2], mid - 5.0)
                        fb[0] = max(fb[0], mid + 5.0)
                    else:
                        mid = _snap10(0.5 * (fb[2] + fa[0]))
                        fb[2] = min(fb[2], mid - 5.0)
                        fa[0] = max(fa[0], mid + 5.0)
                else:
                    if fa[1] <= fb[1]:
                        mid = _snap10(0.5 * (fa[3] + fb[1]))
                        fa[3] = min(fa[3], mid - 5.0)
                        fb[1] = max(fb[1], mid + 5.0)
                    else:
                        mid = _snap10(0.5 * (fb[3] + fa[1]))
                        fb[3] = min(fb[3], mid - 5.0)
                        fa[1] = max(fa[1], mid + 5.0)

    wire_metrics = {
        "reference_buck_blocks": len(buck_blocks or {}),
        "carbon_topology_blocks": len(carbon_blocks or {}),
        "intra_block_signal_nets": total_intra_block_signal_nets,
        "direct_wired_intra_block_nets": direct_wired_nets,
        "direct_wired_ratio_pct": round(100.0 * direct_wired_nets / max(1, total_intra_block_signal_nets), 1),
        "shared_rail_comb_buses": shared_comb_buses,
        "wire_segments_emitted": len(wires_out),
        "power_flags_emitted": len(flags_out),
        "net_ports_emitted": len(ports_out),
    }
    return wires_out, flags_out, ports_out, frames_out, wire_metrics
