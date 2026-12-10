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

TWO_PIN_SYMBOLS = {"RES", "CAP", "IND", "DIODE", "LED", "FUSE"}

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


def auto_split_multi_unit_parts(
    design_parts: list[dict[str, Any]],
    norm_blocks: list[dict[str, Any]],
    *,
    min_pins_to_split: int = 48,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, list[str]]]:
    """Automatically split `>= 48`-pin non-client-lib ICs into clean datasheet Multi-Units (`.1`, `.2`, `.P`).

    Returns `(updated_design_parts, updated_blocks, multi_unit_map)` where `multi_unit_map[base_id] = [unit_ids]`.
    """
    multi_unit_map: dict[str, list[str]] = {}
    out_parts: list[dict[str, Any]] = []

    for dp in design_parts:
        # Never split client-lib `ic` parts or parts already split or parts without inline `symbol.pins`
        sym = dp.get("symbol")
        if (
            dp.get("ic")
            or dp.get("units")
            or not isinstance(sym, dict)
            or not isinstance(sym.get("pins"), list)
            or len(sym["pins"]) < min_pins_to_split
        ):
            out_parts.append(dp)
            continue

        base_id = str(dp["id"])
        raw_pins_map: dict[str, str] = {str(k): str(v) for k, v in (dp.get("pins") or {}).items()}
        parsed_pins: list[tuple[str, str]] = []
        for spec_item in sym["pins"]:
            if isinstance(spec_item, str):
                toks = spec_item.split(":")
                pnum = toks[0].strip()
                pname = toks[1].strip() if len(toks) > 1 and toks[1].strip() else pnum
                parsed_pins.append((pnum, pname))
            elif isinstance(spec_item, dict):
                pnum = str(spec_item.get("num") or "").strip()
                pname = str(spec_item.get("name") or pnum).strip()
                if pnum:
                    parsed_pins.append((pnum, pname))

        pwr_pins: list[tuple[str, str]] = []
        sig_pins: list[tuple[str, str]] = []
        for pnum, pname in parsed_pins:
            net = raw_pins_map.get(pnum, "NC")
            if POWER_PIN_NAME_RE.match(pname) or (
                net and net.upper() != "NC" and POWER_PIN_NAME_RE.match(net)
            ):
                pwr_pins.append((pnum, pname))
            else:
                sig_pins.append((pnum, pname))

        if not sig_pins or not pwr_pins:
            out_parts.append(dp)
            continue

        sig_pins.sort(key=lambda item: _pin_sort_key(item[0], item[1]))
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

        # Partition signal pins into compact <= 36-pin units (<= 18 pins per side -> clean landscape height!)
        max_per_sig_unit = 36
        n_sig_units = max(1, math.ceil(len(sig_pins) / max_per_sig_unit))
        chunk_sz = math.ceil(len(sig_pins) / n_sig_units)

        units_spec: list[dict[str, Any]] = []
        unit_ids: list[str] = []
        for u_i in range(n_sig_units):
            sub = sig_pins[u_i * chunk_sz : (u_i + 1) * chunk_sz]
            if not sub:
                continue
            uid_suffix = f".{u_i + 1}"
            unit_ids.append(f"{base_id}{uid_suffix}")
            u_pins = {pnum: raw_pins_map.get(pnum, "NC") for pnum, _ in sub}
            u_names = {pnum: pname for pnum, pname in sub}
            units_spec.append(
                {
                    "id": uid_suffix,
                    "name": f"CORE_IO_{u_i + 1}" if n_sig_units > 1 else "CORE_IO",
                    "pins": u_pins,
                    "pinNames": u_names,
                }
            )

        # Final Power & Ground Domain Unit (`.P` -> numbered `.{len+1}` matching EasyEDA `U3.3` convention!)
        # Use explicit `groups` so JS Object key ordering NEVER interleaves VDD / VCAP / GND pins!
        pwr_suffix = f".{len(units_spec) + 1}"
        unit_ids.append(f"{base_id}{pwr_suffix}")
        pwr_groups_map: dict[str, dict[str, str]] = {}
        for pnum, pname in pwr_sorted:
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
                "name": "POWER_GND",
                "pins": {pnum: raw_pins_map.get(pnum, "NC") for pnum, _ in pwr_sorted},
                "pinNames": {pnum: pname for pnum, pname in pwr_sorted},
                "groups": pwr_groups_list,
            }
        )

        mu_part: dict[str, Any] = {
            "id": base_id,
            "name": dp.get("name") or base_id,
            "value": dp.get("value") or dp.get("name") or base_id,
            "designator": sym.get("designator") or "U",
            "symbolName": sym.get("name") or f"SYM_{base_id}",
            "pitch": 200,
            "halfW": 650,
            "footprint": dp["footprint"],
            "pinoutSource": dp.get("pinoutSource") or "Verified Multi-Unit Datasheet Symbol",
            "units": units_spec,
        }
        out_parts.append(mu_part)
        multi_unit_map[base_id] = unit_ids

    if not multi_unit_map:
        return design_parts, norm_blocks, {}

    updated_blocks: list[dict[str, Any]] = []
    for blk in norm_blocks:
        new_pids: list[str] = []
        for pid in blk["parts"]:
            if pid in multi_unit_map:
                new_pids.extend(multi_unit_map[pid])
            else:
                new_pids.append(pid)
        updated_blocks.append({**blk, "parts": new_pids})

    return out_parts, updated_blocks, multi_unit_map


def _expand_flat_parts(design_parts: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Return a flat `{sch_part_id: {id, base_id, symbol, pins, pin_count, is_two_pin, ref_prefix}}` map."""
    out: dict[str, dict[str, Any]] = {}
    for dp in design_parts:
        if dp.get("units"):
            base = str(dp["id"])
            for u in dp["units"]:
                uid = f"{base}{u['id']}"
                pmap = {str(k): str(v) for k, v in (u.get("pins") or {}).items()}
                out[uid] = {
                    "id": uid,
                    "base_id": base,
                    "symbol": None,
                    "pins": pmap,
                    "pin_count": len(pmap),
                    "is_two_pin": False,
                    "is_power_unit": str(u.get("name") or "").upper() == "POWER_GND",
                    "ref_prefix": re.match(r"^([A-Za-z]+)", base).group(1).upper() if re.match(r"^([A-Za-z]+)", base) else "U",
                    "value": str(dp.get("value") or dp.get("name") or ""),
                    "mpn": str(dp.get("name") or dp.get("ic") or ""),
                }
        else:
            pid = str(dp["id"])
            sym = dp.get("symbol")
            pmap = {str(k): str(v) for k, v in (dp.get("pins") or {}).items()}
            is_2p = isinstance(sym, str) and sym.upper() in TWO_PIN_SYMBOLS and len(pmap) == 2
            pref_m = re.match(r"^([A-Za-z]+)", pid)
            out[pid] = {
                "id": pid,
                "base_id": pid,
                "symbol": sym if isinstance(sym, str) else None,
                "pins": pmap,
                "pin_count": len(pmap),
                "is_two_pin": is_2p,
                "is_power_unit": False,
                "ref_prefix": pref_m.group(1).upper() if pref_m else "U",
                "value": str(dp.get("value") or dp.get("name") or ""),
                "mpn": str(dp.get("name") or dp.get("ic") or ""),
            }
    return out


def _estimate_part_size(pinfo: dict[str, Any], rot: int) -> tuple[float, float]:
    """Conservative schematic symbol size `(w, h)` including pin tips and labels."""
    if pinfo["is_two_pin"]:
        if rot in (90, 270):
            return (60.0, 80.0)
        return (80.0, 50.0)
    pcnt = max(2, pinfo["pin_count"])
    per_side = math.ceil(pcnt / 2.0)
    if pinfo.get("is_power_unit") or pinfo["base_id"] != pinfo["id"]:
        # Multi-unit symbol (`halfW=650 mil -> 65u`, `pitch=200 mil -> 20u`)
        w = 240.0
        h = max(160.0, per_side * 22.0 + 90.0)
    else:
        w = 170.0 if pcnt >= 8 else 115.0
        h = max(110.0, per_side * 30.0 + 70.0)
    return (w, h)


def plan_landscape_bento_placements(
    design_parts: list[dict[str, Any]],
    norm_blocks: list[dict[str, Any]],
    *,
    is_power_up_fn: Any,
    is_gnd_down_fn: Any,
) -> tuple[dict[str, list[float]], dict[str, Any]]:
    """Pass 1: Datasheet-grade role orientation, intra-block topological sub-layout & landscape Bento packing.

    Returns `(sch_place, plan_meta)` where `sch_place[pid] = [x, y, rot]` on a clean `10 mil` grid.
    """
    flat = _expand_flat_parts(design_parts)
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
            p1_gnd = is_gnd_down_fn(p1)
            p2_gnd = is_gnd_down_fn(p2)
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
            elif (p1_pwr != p2_pwr) and pref not in {"F", "L", "FB"}:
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
                _iw, ih = _estimate_part_size(flat[k_id], irot)
                ys_min.append(iy - ih / 2.0)
                ys_max.append(iy + ih / 2.0)
            lane_h = max(ys_max) - min(ys_min)
            shift_y = cur_lane_top - max(ys_max)
            for k_id, (ix, iy, irot) in items.items():
                _placed[k_id] = (_snap10(ix), _snap10(iy + shift_y), irot)
                _assigned.add(k_id)
            cur_lane_top -= lane_h + gap_below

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
                lane: dict[str, tuple[float, float, int]] = {
                    pid: (160.0, 90.0, 0),
                    load_caps[0]: (90.0, -20.0, rot_of[load_caps[0]]),
                    load_caps[1]: (230.0, -20.0, rot_of[load_caps[1]]),
                }
                _commit_lane(lane, gap_below=100.0)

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
            def _is_input_anchor(p: str) -> bool:
                pref = flat[p]["ref_prefix"]
                if pref in {"CN", "J", "TB", "USB", "RJ", "SIM"}:
                    # Input connectors carry 24V/VBUS/INPUT/SWD; output connectors carry OUT/RELAY/ANT
                    nets_u = " ".join(flat[p]["pins"].values()).upper()
                    return not any(k in nets_u for k in ("OUT", "RELAY", "AC_", "ANT", "COIL", "LOAD"))
                return pref == "F"

            def _is_output_anchor(p: str) -> bool:
                pref = flat[p]["ref_prefix"]
                if pref in {"CN", "J", "TB", "RJ"}:
                    nets_u = " ".join(flat[p]["pins"].values()).upper()
                    return any(k in nets_u for k in ("OUT", "RELAY", "AC_", "ANT", "LOAD", "CANH", "485_A", "ETH_T"))
                return pref == "RLY"

            # Build block-internal adjacency among spine parts
            adj: dict[str, set[str]] = {p: set() for p in rem_spine}
            for net, plist in blk_net_parts.items():
                if is_gnd_down_fn(net) or is_power_up_fn(net):
                    continue
                sp_in = [x for x in plist if x in adj]
                for a in sp_in:
                    for b in sp_in:
                        if a != b:
                            adj[a].add(b)

            # BFS layering from input anchors (or leftmost/first anchor)
            rank: dict[str, int] = {}
            seeds = [p for p in rem_spine if _is_input_anchor(p)]
            if not seeds:
                # Prefer power input passives or smallest-refdes active part
                seeds = [p for p in rem_spine if flat[p]["ref_prefix"] in {"F", "L", "D"}][:1] or [rem_spine[0]]
            queue = list(seeds)
            for s in seeds:
                rank[s] = 0
            while queue:
                cur = queue.pop(0)
                for nxt in sorted(adj.get(cur, ())):
                    if nxt not in rank:
                        rank[nxt] = rank[cur] + 1
                        queue.append(nxt)
            # Assign disconnected spine components cleanly in subsequent columns
            max_r = max(rank.values(), default=0)
            for p in rem_spine:
                if p not in rank:
                    if flat[p].get("is_power_unit"):
                        rank[p] = max_r + 1
                    else:
                        rank[p] = 1 if flat[p]["ref_prefix"] in {"U", "Q"} else 0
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
                if role_of.get(p) == "series":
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

            # Lay out columns left-to-right; attach inline pull-ups ABOVE and shunt-GNDs BELOW each spine part!
            cur_x = 120.0
            spine_lane: dict[str, tuple[float, float, int]] = {}
            for r_key in sorted(cols_map):
                col_parts = cols_map[r_key]
                col_w = 0.0
                for p in col_parts:
                    pw, _ph = _estimate_part_size(flat[p], rot_of[p])
                    col_w = max(col_w, pw)
                # Give multi-pin ICs generous horizontal port clearance
                has_large_ic = any(flat[p]["pin_count"] >= 8 for p in col_parts)
                pad_x = 260.0 if has_large_ic else 130.0
                col_cx = cur_x + col_w / 2.0

                col_y = 0.0
                for p in col_parts:
                    pw, ph = _estimate_part_size(flat[p], rot_of[p])
                    # Find pull-ups and shunts uniquely touching this part's local signal nets
                    p_sig_nets = [
                        n for n in flat[p]["pins"].values()
                        if n and n.upper() != "NC" and not is_gnd_down_fn(n) and not is_power_up_fn(n)
                    ]
                    local_pullups: list[str] = []
                    local_shunts: list[str] = []
                    for sn in p_sig_nets:
                        for pu in pullup_by_net.get(sn, []):
                            if pu not in assigned and pu not in spine_lane:
                                local_pullups.append(pu)
                        for sh in shunt_gnd_by_net.get(sn, []):
                            if sh not in assigned and sh not in spine_lane:
                                local_shunts.append(sh)

                    # Reserve top space if pull-ups sit above
                    if local_pullups:
                        col_y -= 90.0
                    p_cy = col_y - ph / 2.0
                    spine_lane[p] = (col_cx, p_cy, rot_of[p])

                    # Place attached pull-ups neatly ABOVE `p`
                    for k_u, pu in enumerate(local_pullups[:4]):
                        ox = (k_u - (min(len(local_pullups), 4) - 1) / 2.0) * 80.0
                        spine_lane[pu] = (col_cx + ox, p_cy + ph / 2.0 + 75.0, rot_of[pu])

                    # Place attached shunt-to-GND passives neatly BELOW `p`
                    shunt_extra_h = 0.0
                    for k_s, sh in enumerate(local_shunts[:5]):
                        ox = (k_s - (min(len(local_shunts), 5) - 1) / 2.0) * 80.0
                        spine_lane[sh] = (col_cx + ox, p_cy - ph / 2.0 - 75.0, rot_of[sh])
                        shunt_extra_h = 115.0

                    col_y = p_cy - ph / 2.0 - shunt_extra_h - (110.0 if flat[p]["pin_count"] >= 8 else 80.0)

                cur_x += col_w + pad_x

            _commit_lane(spine_lane, gap_below=95.0)

        # 4. Pattern C: Power-Rail Decoupling Combs (crisp horizontal capacitor rows, matching PDF Pages 1/2/6/7!)
        for _rail, cap_list in sorted(decoupling_by_rail.items()):
            rem_caps = [c for c in cap_list if c not in assigned]
            if not rem_caps:
                continue
            decoupling_combs_total += 1
            comb_lane: dict[str, tuple[float, float, int]] = {}
            max_per_row = 8
            for idx_c, cid in enumerate(rem_caps):
                row_i, col_i = divmod(idx_c, max_per_row)
                comb_lane[cid] = (120.0 + col_i * 80.0, -row_i * 150.0, rot_of[cid])
            _commit_lane(comb_lane, gap_below=90.0)

        # 5. Pattern D: Any remaining standalone pull-ups / dividers / shunts (stacked neatly!)
        rem_pullups = [p for lst in pullup_by_net.values() for p in lst if p not in assigned]
        rem_shunts = [p for lst in shunt_gnd_by_net.values() for p in lst if p not in assigned]
        if rem_pullups or rem_shunts:
            # First detect vertical voltage dividers (`R_top` sharing net with `R_bot/C_bot`)
            div_lane: dict[str, tuple[float, float, int]] = {}
            dx_cur = 120.0
            shunt_set = set(rem_shunts)
            for pu in list(rem_pullups):
                if pu in assigned or pu in div_lane:
                    continue
                pu_sig = next(
                    (n for n in flat[pu]["pins"].values() if n and not is_power_up_fn(n) and not is_gnd_down_fn(n)),
                    None,
                )
                mate = next(
                    (sh for sh in shunt_gnd_by_net.get(pu_sig or "", []) if sh in shunt_set and sh not in div_lane),
                    None,
                )
                if mate:
                    div_lane[pu] = (dx_cur, 60.0, rot_of[pu])
                    div_lane[mate] = (dx_cur, -50.0, rot_of[mate])
                    dx_cur += 120.0
                else:
                    div_lane[pu] = (dx_cur, 0.0, rot_of[pu])
                    dx_cur += 100.0
            for sh in rem_shunts:
                if sh not in assigned and sh not in div_lane:
                    div_lane[sh] = (dx_cur, 0.0, rot_of[sh])
                    dx_cur += 100.0
            _commit_lane(div_lane, gap_below=80.0)

        # Normalize local coordinates so block origin starts cleanly at `(0, 0)` -> `(bw, bh)`
        if placed_local:
            xs0, ys0, xs1, ys1 = [], [], [], []
            for k_id, (lx, ly, lrot) in placed_local.items():
                kw, kh = _estimate_part_size(flat[k_id], lrot)
                extra_x = 120.0 if flat[k_id]["pin_count"] >= 4 else 45.0
                xs0.append(lx - kw / 2.0 - extra_x)
                xs1.append(lx + kw / 2.0 + extra_x)
                ys0.append(ly - kh / 2.0 - 55.0)
                ys1.append(ly + kh / 2.0 + 65.0)
            min_lx, min_ly = min(xs0), min(ys0)
            max_lx, max_ly = max(xs1), max(ys1)
            norm_local = {
                k_id: (_snap10(lx - min_lx), _snap10(ly - min_ly), lrot)
                for k_id, (lx, ly, lrot) in placed_local.items()
            }
            local_layouts[b_idx] = norm_local
            block_boxes[b_idx] = (_snap10(max(260.0, max_lx - min_lx)), _snap10(max(200.0, max_ly - min_ly)))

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
        for cw in cand_ws:
            if cw < max_bw - 1.0:
                continue
            rows_c, mw, mh = _pack_rows_for_width(b_indices, cw)
            ar = mw / max(1.0, mh)
            # Strongly penalize portrait layouts (ar < 1.25) and excessive strip widths (ar > 2.2)
            pen = abs(ar - 1.45) + (3.0 * (1.30 - ar) if ar < 1.30 else 0.0) + (1.2 * (ar - 1.95) if ar > 1.95 else 0.0)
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
        "sheet_planned_dims": {
            f"P{s}": {"w": w, "h": h, "aspect_ratio": round(w / max(1.0, h), 2)}
            for s, (w, h) in sorted(sheet_dims.items())
        },
    }
    return sch_place, meta


def route_datasheet_schematic_wires(
    geom_parts: list[dict[str, Any]],
    norm_blocks: list[dict[str, Any]],
    powers_dict: dict[str, str],
    *,
    is_power_up_fn: Any,
    is_gnd_down_fn: Any,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, list[float]], dict[str, Any]]:
    """Pass 2: Generate true collision-free orthogonal point-to-point wires, shared rail combs, flags, ports & frames.

    Strictly obeys every `authored-layout.js` invariant:
      - All wire segments are strictly orthogonal and non-zero length;
      - Every pin tip, T-junction, power flag, and net port lands on an exact wire segment endpoint;
      - Zero wire touches or crosses a foreign-net pin/terminal or foreign-net wire endpoint.
    """
    part_to_block = {pid: b_idx for b_idx, blk in enumerate(norm_blocks) for pid in blk["parts"]}

    # Collect per-sheet geometry obstacles & pin records
    sheet_body_rects: dict[int, list[tuple[str, tuple[float, float, float, float]]]] = {}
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
        if len(pin_xs) >= 3:
            wxs.extend([min(pin_xs) + 2.0, max(pin_xs) - 2.0])
            wys.extend([min(pin_ys) + 2.0, max(pin_ys) - 2.0])
        body_rect = (min(wxs), min(wys), max(wxs), max(wys))
        sheet_body_rects.setdefault(s_no, []).append((ref, body_rect))

        pts_acc = block_extents.setdefault(b_idx, [])
        pts_acc.extend([(body_rect[0] - 25.0, body_rect[1] - 25.0), (body_rect[2] + 35.0, body_rect[3] + 35.0)])

        pins_list = gp.get("pins") or []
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
    flags_out: list[dict[str, Any]] = []
    ports_out: list[dict[str, Any]] = []

    def _seg_is_safe(
        s_no: int,
        net: str,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        allowed_refs: set[str] | None = None,
        protect_pin_runways: bool = False,
    ) -> bool:
        if _pt_eq((x1, y1), (x2, y2)):
            return False
        if abs(x1 - x2) >= 0.05 and abs(y1 - y2) >= 0.05:
            return False
        # 1. Must not touch ANY foreign pin tip (and optionally keep a 25-mil runway clear in front of foreign pins)
        for p in sheet_pins.get(s_no, []):
            if p["net"] == net and not p["is_nc"]:
                continue
            if _point_to_seg_dist(p["x"], p["y"], x1, y1, x2, y2) < 4.5:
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
        for bref, brect in sheet_body_rects.get(s_no, []):
            if bref in allow:
                # Sample interior fractions (10%..90%): none may land inside own body box!
                b_in = (brect[0] - 0.5, brect[1] - 0.5, brect[2] + 0.5, brect[3] + 0.5)
                for frac in (0.15, 0.35, 0.50, 0.65, 0.85):
                    sx = x1 + (x2 - x1) * frac
                    sy = y1 + (y2 - y1) * frac
                    if b_in[0] < sx < b_in[2] and b_in[1] < sy < b_in[3]:
                        return False
                # Also reject any segment crossing completely across own body
                if abs(x1 - x2) < 0.05 and brect[0] - 1.0 <= x1 <= brect[2] + 1.0:
                    if min(y1, y2) < brect[1] and max(y1, y2) > brect[3]:
                        return False
                if abs(y1 - y2) < 0.05 and brect[1] - 1.0 <= y1 <= brect[3] + 1.0:
                    if min(x1, x2) < brect[0] and max(x1, x2) > brect[2]:
                        return False
                continue
            if _seg_intersects_rect(x1, y1, x2, y2, brect, margin=6.0):
                return False
        # 4. Must not contact foreign-net wire endpoints or overlap foreign-net wire collinearly
        for ex in segs_by_sheet.get(s_no, []):
            if ex["net"] == net:
                continue
            if _segs_collinear_overlap((x1, y1), (x2, y2), (ex["x1"], ex["y1"]), (ex["x2"], ex["y2"]), eps=3.0):
                return False
            for pt in ((x1, y1), (x2, y2)):
                if _point_to_seg_dist(pt[0], pt[1], ex["x1"], ex["y1"], ex["x2"], ex["y2"]) < 3.0:
                    return False
            for pt in ((ex["x1"], ex["y1"]), (ex["x2"], ex["y2"])):
                if _point_to_seg_dist(pt[0], pt[1], x1, y1, x2, y2) < 3.0:
                    return False
        return True

    def _terminal_pos_is_safe(s_no: int, net: str, tx: float, ty: float, protect_runways: bool = False) -> bool:
        for p in sheet_pins.get(s_no, []):
            if _pt_eq((p["x"], p["y"]), (tx, ty), eps=3.0) and p["net"] != net:
                return False
            if protect_runways and not p["is_nc"] and p["net"] != net:
                rx, ry = p["x"] + p["dir"][0] * 30.0, p["y"] + p["dir"][1] * 30.0
                if _point_to_seg_dist(tx, ty, p["x"], p["y"], rx, ry) < 4.5:
                    return False
        for ox, oy, onet in terminals_by_sheet.get(s_no, []):
            if _pt_eq((ox, oy), (tx, ty), eps=3.0) and onet != net:
                return False
        for ex in segs_by_sheet.get(s_no, []):
            if ex["net"] != net and _point_to_seg_dist(tx, ty, ex["x1"], ex["y1"], ex["x2"], ex["y2"]) < 3.5:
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

    def _try_commit_poly(
        s_no: int,
        net: str,
        pts: list[tuple[float, float]],
        allowed_refs: set[str],
        label: bool = False,
    ) -> bool:
        # 1. Remove consecutive duplicates
        dedup: list[tuple[float, float]] = [pts[0]]
        for pt in pts[1:]:
            if not _pt_eq(pt, dedup[-1]):
                dedup.append(pt)
        if len(dedup) < 2:
            return False

        # 2. Reject any 180-degree backtracking fold (prevents dangling L010 tips & body-slice L004!)
        for i_k in range(1, len(dedup) - 1):
            v1x, v1y = dedup[i_k][0] - dedup[i_k - 1][0], dedup[i_k][1] - dedup[i_k - 1][1]
            v2x, v2y = dedup[i_k + 1][0] - dedup[i_k][0], dedup[i_k + 1][1] - dedup[i_k][1]
            if v1x * v2x + v1y * v2y < -0.01:
                return False

        # 3. Merge collinear consecutive segments so no redundant mid-nodes occur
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

        # 4. Reject self-intersecting / revisited coordinates
        for i_s in range(len(clean) - 1):
            a_p, b_p = clean[i_s], clean[i_s + 1]
            if not _seg_is_safe(
                s_no,
                net,
                a_p[0],
                a_p[1],
                b_p[0],
                b_p[1],
                allowed_refs=allowed_refs,
                protect_pin_runways=True,
            ):
                return False
            # Ensure segment does not fold back onto an earlier segment in the same candidate polyline
            for j_s in range(i_s - 1):
                if _segs_collinear_overlap(a_p, b_p, clean[j_s], clean[j_s + 1], eps=0.5):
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
        eax, eay = ax + pa["dir"][0] * 15.0, ay + pa["dir"][1] * 15.0
        ebx, eby = bx + pb["dir"][0] * 15.0, by + pb["dir"][1] * 15.0
        allow = {pa["ref"], pb["ref"]}
        candidates: list[list[tuple[float, float]]] = []

        # 1. Direct collinear connection (when pins face each other cleanly)
        if abs(ax - bx) < 0.05 or abs(ay - by) < 0.05:
            candidates.append([(ax, ay), (bx, by)])

        # 2. Direct L-routes (respecting natural pin exit direction)
        candidates.append([(ax, ay), (bx, ay), (bx, by)])
        candidates.append([(ax, ay), (ax, by), (bx, by)])

        # 3. Outward-exit L & Z routes between `(eax, eay)` and `(ebx, eby)`
        candidates.append([(ax, ay), (eax, eay), (ebx, eby), (bx, by)])
        candidates.append([(ax, ay), (eax, eay), (ebx, eay), (ebx, eby), (bx, by)])
        candidates.append([(ax, ay), (eax, eay), (eax, eby), (ebx, eby), (bx, by)])
        mid_x = _snap10(0.5 * (eax + ebx))
        mid_y = _snap10(0.5 * (eay + eby))
        candidates.append([(ax, ay), (eax, eay), (mid_x, eay), (mid_x, eby), (ebx, eby), (bx, by)])
        candidates.append([(ax, ay), (eax, eay), (eax, mid_y), (ebx, mid_y), (ebx, eby), (bx, by)])

        # 4. Clean detour channels outside component bodies (above/below/left/right)
        for off in (35.0, -35.0, 60.0, -60.0, 90.0, -90.0, 130.0, -130.0):
            candidates.append([(ax, ay), (eax, eay), (eax, eay + off), (ebx, eay + off), (ebx, eby), (bx, by)])
            candidates.append([(ax, ay), (eax, eay), (eax + off, eay), (eax + off, eby), (ebx, eby), (bx, by)])

        for cand in candidates:
            if _try_commit_poly(s_no, net, cand, allowed_refs=allow, label=False):
                return True
        return False

    wired_pins: set[tuple[int, str, str]] = set()
    direct_wired_nets = 0
    total_intra_block_signal_nets = 0
    shared_comb_buses = 0

    # --- Phase A: Shared Horizontal Power / GND Comb Buses (Decoupling Banks & Aligned Vertical Shunts!) ---
    for s_no, pins_on_sheet in sorted(sheet_pins.items()):
        # Group aligned vertical power/GND pins by `(block, net, round(y, 1))`
        rail_rows: dict[tuple[int, str, float, str], list[dict[str, Any]]] = {}
        for p in pins_on_sheet:
            if p["is_nc"]:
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
                bus_y = row_y + (15.0 if kind == "up" else -15.0)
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
                flag_x = cl[0]["x"]
                flag_y = bus_y + (15.0 if kind == "up" else -15.0)
                if all_ok and _seg_is_safe(s_no, net, flag_x, bus_y, flag_x, flag_y, allowed_refs=allow_refs) and _terminal_pos_is_safe(s_no, net, flag_x, flag_y):
                    for p in cl:
                        _add_segment_with_t_splits(s_no, net, p["x"], p["y"], p["x"], bus_y, label=False)
                        wired_pins.add((s_no, p["ref"], p["pin"]))
                    for i_c in range(len(cl) - 1):
                        _add_segment_with_t_splits(s_no, net, cl[i_c]["x"], bus_y, cl[i_c + 1]["x"], bus_y, label=False)
                    _add_segment_with_t_splits(s_no, net, flag_x, bus_y, flag_x, flag_y, label=False)
                    flags_out.append({"net": net, "sheet": s_no, "at": [flag_x, flag_y], "kind": kind})
                    terminals_by_sheet.setdefault(s_no, []).append((flag_x, flag_y, net))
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
            for cl in vclusters:
                if len(cl) < 2:
                    continue
                allow_refs = {p["ref"] for p in cl}
                for bus_off in (25.0, 40.0, 55.0, 70.0):
                    bus_x = col_x + dx_p * bus_off
                    all_ok = True
                    for p in cl:
                        if not _seg_is_safe(s_no, net, p["x"], p["y"], bus_x, p["y"], allowed_refs=allow_refs):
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
                            ):
                                all_ok = False
                                break
                    if not all_ok:
                        continue
                    end_y = cl[-1]["y"] if kind == "up" else cl[0]["y"]
                    flag_y = end_y + (10.0 if kind == "up" else -10.0)
                    if (
                        _seg_is_safe(s_no, net, bus_x, end_y, bus_x, flag_y, allowed_refs=allow_refs, protect_pin_runways=True)
                        and _terminal_pos_is_safe(s_no, net, bus_x, flag_y, protect_runways=True)
                    ):
                        for p in cl:
                            _add_segment_with_t_splits(s_no, net, p["x"], p["y"], bus_x, p["y"], label=False)
                            wired_pins.add((s_no, p["ref"], p["pin"]))
                        for i_c in range(len(cl) - 1):
                            _add_segment_with_t_splits(s_no, net, bus_x, cl[i_c]["y"], bus_x, cl[i_c + 1]["y"], label=False)
                        _add_segment_with_t_splits(s_no, net, bus_x, end_y, bus_x, flag_y, label=False)
                        flags_out.append({"net": net, "sheet": s_no, "at": [bus_x, flag_y], "kind": kind})
                        terminals_by_sheet.setdefault(s_no, []).append((bus_x, flag_y, net))
                        block_extents.setdefault(b_idx, []).append((bus_x + dx_p * 25.0, flag_y + (25.0 if kind == "up" else -25.0)))
                        shared_comb_buses += 1
                        break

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

            routed_edges = 0
            for e_i, (pa, pb) in enumerate(mst_edges):
                # Only direct-route within reasonable local distance (`<= 700 mil`) to avoid long spaghetti lines
                if math.hypot(pa["x"] - pb["x"], pa["y"] - pb["y"]) > 700.0:
                    continue
                if _try_route_pair(s_no, net, pa, pb, label=(e_i == 0)):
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
                    # Pick an outer routed pin with clear horizontal/vertical stub exit
                    port_attached = False
                    for cand_p in sorted(plist, key=lambda q: q["x"], reverse=True):
                        if (s_no, cand_p["ref"], cand_p["pin"]) not in wired_pins:
                            continue
                        px, py = cand_p["x"], cand_p["y"]
                        sx = cand_p["dir"][0] if abs(cand_p["dir"][0]) > 0.5 else 1.0
                        for slen in (35.0, -35.0, 50.0, -50.0):
                            tx = px + sx * slen
                            if _seg_is_safe(s_no, net, px, py, tx, py, allowed_refs={cand_p["ref"]}) and _terminal_pos_is_safe(s_no, net, tx, py):
                                _add_segment_with_t_splits(s_no, net, px, py, tx, py, label=False)
                                ports_out.append({"net": net, "sheet": s_no, "at": [tx, py], "kind": "BI"})
                                terminals_by_sheet.setdefault(s_no, []).append((tx, py, net))
                                block_extents.setdefault(b_idx, []).append((tx + (110.0 if tx >= px else -110.0), py))
                                port_attached = True
                                break
                        if port_attached:
                            break
                    if not port_attached:
                        # Place port at a vertical stub off first routed pin
                        for cand_p in plist:
                            if (s_no, cand_p["ref"], cand_p["pin"]) not in wired_pins:
                                continue
                            px, py = cand_p["x"], cand_p["y"]
                            for dy_s in (30.0, -30.0, 45.0, -45.0):
                                ty = py + dy_s
                                if _seg_is_safe(s_no, net, px, py, px, ty, allowed_refs={cand_p["ref"]}) and _terminal_pos_is_safe(s_no, net, px, ty):
                                    _add_segment_with_t_splits(s_no, net, px, py, px, ty, label=False)
                                    ports_out.append({"net": net, "sheet": s_no, "at": [px, ty], "kind": "BI"})
                                    terminals_by_sheet.setdefault(s_no, []).append((px, ty, net))
                                    block_extents.setdefault(b_idx, []).append((px + 90.0, ty))
                                    break
                            break

    # --- Phase C: Clean Directional Flags & Net Ports for All Remaining Unwired Pins ---
    for s_no, pins_on_sheet in sorted(sheet_pins.items()):
        for p in pins_on_sheet:
            if p["is_nc"] or (s_no, p["ref"], p["pin"]) in wired_pins:
                continue
            net = p["net"]
            px, py = p["x"], p["y"]
            dx_p, dy_p = p["dir"]
            b_idx = p["block"]
            pts_acc = block_extents.setdefault(b_idx, [])
            allow_r = {p["ref"]}

            if is_gnd_down_fn(net):
                if abs(dy_p) > 0.5:
                    # Vertical GND pin: drop straight DOWN
                    placed = False
                    for drop in (20.0, 30.0, 15.0, 40.0):
                        fy = py - drop if dy_p < 0 else py + drop
                        if _seg_is_safe(s_no, net, px, py, px, fy, allowed_refs=allow_r) and _terminal_pos_is_safe(s_no, net, px, fy):
                            _add_segment_with_t_splits(s_no, net, px, py, px, fy, label=False)
                            flags_out.append({"net": net, "sheet": s_no, "at": [px, fy], "kind": "down"})
                            terminals_by_sheet.setdefault(s_no, []).append((px, fy, net))
                            pts_acc.append((px, fy - 24.0))
                            placed = True
                            break
                    if not placed:
                        fy = py - 20.0
                        _add_segment_with_t_splits(s_no, net, px, py, px, fy, label=False)
                        flags_out.append({"net": net, "sheet": s_no, "at": [px, fy], "kind": "down"})
                        terminals_by_sheet.setdefault(s_no, []).append((px, fy, net))
                else:
                    side = dx_p if abs(dx_p) > 0.5 else -1.0
                    placed = False
                    for stub_l in (20.0, 35.0, 50.0, 65.0, 80.0, 95.0, 110.0, 125.0):
                        for dy_f in (-5.0, -10.0, -15.0):
                            sx = px + side * stub_l
                            fy = py + dy_f
                            if (
                                _seg_is_safe(s_no, net, px, py, sx, py, allowed_refs=allow_r)
                                and _seg_is_safe(s_no, net, sx, py, sx, fy, allowed_refs=allow_r)
                                and _terminal_pos_is_safe(s_no, net, sx, fy)
                            ):
                                _add_segment_with_t_splits(s_no, net, px, py, sx, py, label=False)
                                _add_segment_with_t_splits(s_no, net, sx, py, sx, fy, label=False)
                                flags_out.append({"net": net, "sheet": s_no, "at": [sx, fy], "kind": "down"})
                                terminals_by_sheet.setdefault(s_no, []).append((sx, fy, net))
                                pts_acc.append((sx + side * 20.0, fy - 25.0))
                                placed = True
                                break
                        if placed:
                            break
                    if not placed:
                        sx, fy = px + side * 140.0, py - 5.0
                        _add_segment_with_t_splits(s_no, net, px, py, sx, py, label=False)
                        _add_segment_with_t_splits(s_no, net, sx, py, sx, fy, label=False)
                        flags_out.append({"net": net, "sheet": s_no, "at": [sx, fy], "kind": "down"})
                        terminals_by_sheet.setdefault(s_no, []).append((sx, fy, net))
            elif powers_dict.get(net) == "up" or is_power_up_fn(net):
                if abs(dy_p) > 0.5:
                    placed = False
                    for rise in (20.0, 30.0, 15.0, 40.0, 10.0, 50.0):
                        fy = py + rise if dy_p > 0 else py - rise
                        if _seg_is_safe(s_no, net, px, py, px, fy, allowed_refs=allow_r) and _terminal_pos_is_safe(s_no, net, px, fy):
                            _add_segment_with_t_splits(s_no, net, px, py, px, fy, label=False)
                            flags_out.append({"net": net, "sheet": s_no, "at": [px, fy], "kind": "up"})
                            terminals_by_sheet.setdefault(s_no, []).append((px, fy, net))
                            pts_acc.append((px, fy + 24.0))
                            placed = True
                            break
                    if not placed:
                        fy = py + 15.0
                        _add_segment_with_t_splits(s_no, net, px, py, px, fy, label=False)
                        flags_out.append({"net": net, "sheet": s_no, "at": [px, fy], "kind": "up"})
                        terminals_by_sheet.setdefault(s_no, []).append((px, fy, net))
                else:
                    side = dx_p if abs(dx_p) > 0.5 else 1.0
                    placed = False
                    for stub_l in (25.0, 40.0, 55.0, 70.0, 85.0, 100.0, 115.0, 130.0):
                        for dy_f in (5.0, 10.0, 15.0):
                            sx = px + side * stub_l
                            fy = py + dy_f
                            if (
                                _seg_is_safe(s_no, net, px, py, sx, py, allowed_refs=allow_r)
                                and _seg_is_safe(s_no, net, sx, py, sx, fy, allowed_refs=allow_r)
                                and _terminal_pos_is_safe(s_no, net, sx, fy)
                            ):
                                _add_segment_with_t_splits(s_no, net, px, py, sx, py, label=False)
                                _add_segment_with_t_splits(s_no, net, sx, py, sx, fy, label=False)
                                flags_out.append({"net": net, "sheet": s_no, "at": [sx, fy], "kind": "up"})
                                terminals_by_sheet.setdefault(s_no, []).append((sx, fy, net))
                                pts_acc.append((sx + side * 30.0, fy + 25.0))
                                placed = True
                                break
                        if placed:
                            break
                    if not placed:
                        sx, fy = px + side * 145.0, py + 5.0
                        _add_segment_with_t_splits(s_no, net, px, py, sx, py, label=False)
                        _add_segment_with_t_splits(s_no, net, sx, py, sx, fy, label=False)
                        flags_out.append({"net": net, "sheet": s_no, "at": [sx, fy], "kind": "up"})
                        terminals_by_sheet.setdefault(s_no, []).append((sx, fy, net))
            else:
                # Signal pin: crisp horizontal stub + Net Port (`IN`/`OUT`/`BI`)
                side = dx_p if abs(dx_p) > 0.5 else (-1.0 if p["x"] <= p["cx"] else 1.0)
                placed = False
                if abs(dy_p) > 0.5:
                    # Vertical signal pin on shunt/pullup: short vertical exit then horizontal port
                    for vy_off in (15.0, 25.0, 10.0, 35.0):
                        ny = py + dy_p * vy_off
                        for slen in (30.0, 45.0, -30.0, 60.0, -45.0):
                            tx = px + slen
                            if (
                                _seg_is_safe(s_no, net, px, py, px, ny, allowed_refs=allow_r)
                                and _seg_is_safe(s_no, net, px, ny, tx, ny, allowed_refs=allow_r)
                                and _terminal_pos_is_safe(s_no, net, tx, ny)
                            ):
                                _add_segment_with_t_splits(s_no, net, px, py, px, ny, label=False)
                                _add_segment_with_t_splits(s_no, net, px, ny, tx, ny, label=False)
                                ports_out.append({"net": net, "sheet": s_no, "at": [tx, ny], "kind": "BI"})
                                terminals_by_sheet.setdefault(s_no, []).append((tx, ny, net))
                                pts_acc.append((tx + (110.0 if slen > 0 else -110.0), ny))
                                placed = True
                                break
                        if placed:
                            break
                else:
                    for slen in (40.0, 55.0, 30.0, 70.0, 20.0, 85.0, 15.0):
                        tx = px + side * slen
                        if _seg_is_safe(s_no, net, px, py, tx, py, allowed_refs=allow_r) and _terminal_pos_is_safe(s_no, net, tx, py):
                            _add_segment_with_t_splits(s_no, net, px, py, tx, py, label=False)
                            ports_out.append({"net": net, "sheet": s_no, "at": [tx, py], "kind": "BI"})
                            terminals_by_sheet.setdefault(s_no, []).append((tx, py, net))
                            pts_acc.append((tx + side * 125.0, py))
                            placed = True
                            break
                if not placed:
                    tx = px + side * 20.0
                    _add_segment_with_t_splits(s_no, net, px, py, tx, py, label=False)
                    ports_out.append({"net": net, "sheet": s_no, "at": [tx, py], "kind": "BI"})
                    terminals_by_sheet.setdefault(s_no, []).append((tx, py, net))
                    pts_acc.append((tx + side * 125.0, py))

            wired_pins.add((s_no, p["ref"], p["pin"]))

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
            if not _pt_in_any_extent(s_no, a_lbl[0], a_lbl[1]):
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
                            mx = round(p1[0] + (p2[0] - p1[0]) * frac, 3)
                            my = round(p1[1] + (p2[1] - p1[1]) * frac, 3)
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

    # Compute crisp non-overlapping Bento frames wrapping each block (and resolve any tight edge overlap for L005=0!)
    frames_out: dict[str, list[float]] = {}
    block_sheet_map = {b_idx: int(norm_blocks[b_idx]["sheet"]) for b_idx in range(len(norm_blocks))}
    for b_idx, pts in block_extents.items():
        if not pts:
            continue
        xs = [pt[0] for pt in pts]
        ys = [pt[1] for pt in pts]
        frames_out[str(b_idx + 1)] = [
            float(math.floor((min(xs) - 25.0) / 10.0) * 10),
            float(math.floor((min(ys) - 20.0) / 10.0) * 10),
            float(math.ceil((max(xs) + 25.0) / 10.0) * 10),
            float(math.ceil((max(ys) + 50.0) / 10.0) * 10),
        ]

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
        "intra_block_signal_nets": total_intra_block_signal_nets,
        "direct_wired_intra_block_nets": direct_wired_nets,
        "direct_wired_ratio_pct": round(100.0 * direct_wired_nets / max(1, total_intra_block_signal_nets), 1),
        "shared_rail_comb_buses": shared_comb_buses,
        "wire_segments_emitted": len(wires_out),
        "power_flags_emitted": len(flags_out),
        "net_ports_emitted": len(ports_out),
    }
    return wires_out, flags_out, ports_out, frames_out, wire_metrics
