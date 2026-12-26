"""Carbon-standard atomic sub-block decomposition & textbook circuit renderers (v2.3.0).

Implements the exact architectural reason Carbon schematics read like senior-engineer hand-drawn
A3 pages regardless of AI model size:
  1. `decompose_carbon_subblocks`: Automatically peels atomic peripheral circuits (Crystals,
     Active Clocks, Secondary Peripheral ICs like W25Q64/FRAM, Connectors like SWD/RJ45,
     RF Antenna/Matching chains, Ferrite+Decoupling combs, and Reset/Strap/Series banks)
     off monolithic >=16-pin Hero IC blocks into crisp Carbon Bento sub-blocks on the same sheet,
     leaving the Hero IC itself 100% uncluttered with tiny `Off-Page-Connector` (`>>-`/`->>`/`<->`) arrows.
  2. Atomic Carbon circuit renderers (`crystal`, `decoupling_bank`, `passive_bank`, `opamp_divider`)
     emitting exact 5-mil-grid, zero-overlap, direct-wired Carbon topologies.
"""

from __future__ import annotations

import copy
import re
from typing import Any

from .buck_schematic import is_tps54360

GND_RE = re.compile(r"^(?:GND|AGND|DGND|PGND|VSS|VSSA|AVSS|DVSS|TVSS|GND_.*|.*_GND)$", re.I)
PWR_RE = re.compile(
    r"^(?:VDD|VCC|AVDD|DVDD|PVDD|VDDA|AVCC|DVCC|PVCC|VCCA|VPP|VBUS|VBAT|VIN_|VREF|3V3|5V|12V|24V|1V8|3V8|24V_EXT|\+?\d+(?:\.\d+)?V\d*).*$",
    re.I,
)
IC_LOCAL_RAIL_RE = re.compile(r"(?:VCAP|VDDCR|VMID|AVDD|DVDD|TVDD|SVDD|VDDA|VREF)", re.I)
OPAMP_MPN_RE = re.compile(r"(?:LM358|LM2904|OPA2\d+|TLV2\d+|MCP60\d+|TP2\d+)", re.I)
RF_CONN_MPN_RE = re.compile(r"(?:SMA|U\.FL|IPEX|IPX|ANT)", re.I)
RJ45_MPN_RE = re.compile(r"(?:HR9111|RJ45|HANRUN|MAGJACK)", re.I)


_NON_PWR_SIGNAL_SUFFIX_RE = re.compile(
    r"(?:_EN|_FB|_SW|_LX|_PG|_PGOOD|_BST|_BOOT|_SS|_COMP|_SENSE|_ISNS|_CTRL|_MON|_DET|"
    r"_DRV|_GATE|_PWM|_STAT|_FAULT|_GOOD|_OK|_MODE|_SYNC|_RST|_CLK|_DATA|_SDA|_SCL|"
    r"_INT|_IRQ|_CS|_TX|_RX|_DN|_DP|_DM|_LED|_DIV|_ADC|_DAC|_SHDN|_SLEEP|_WAKE)$",
    re.I,
)
_REGULATOR_IC_RE = re.compile(
    r"(?:TLV62569|TLV62568|SY8089|SY8088|MP1605|MP2155|RY9121|RY9120|RY8310|MT3410|ETA3409|"
    r"TPS562200|TPS563201|TPS54360|JW5068|TLV743|TLV755|TLV700|TLV1117|AMS1117|LM1117|"
    r"AP2114|AP2112|ME6217|ME6211|ME6206|ME6209|MIC29302|RT9013|RT9080|XC6206|XC6210|HT7333|"
    r"SPX3819|TPS7A|SGM2019|LP2985|LP5907|LD1117)",
    re.I,
)


def _is_gnd(net: str) -> bool:
    return bool(net and GND_RE.match(net.strip()))


def _is_pwr(net: str) -> bool:
    u = net.strip().upper()
    if not u or _is_gnd(u) or _NON_PWR_SIGNAL_SUFFIX_RE.search(u):
        return False
    return bool(PWR_RE.match(u))


def _is_conn(net: str) -> bool:
    u = (net or "").strip().upper()
    return bool(u and u not in {"NC", "DNC", "N/C", "UNCONNECTED"})


def _ref_prefix(ref: str) -> str:
    m = re.match(r"^([A-Za-z]+)", str(ref))
    return m.group(1).upper() if m else "X"


def _part_pin_count(dp: dict[str, Any]) -> int:
    sym = dp.get("symbol")
    if isinstance(sym, dict) and isinstance(sym.get("pins"), list):
        return len(sym["pins"])
    return len(dp.get("pins") or {})


def _two_pin_nets(dp: dict[str, Any]) -> tuple[str, str] | None:
    pins = {str(k): str(v).strip().upper() for k, v in (dp.get("pins") or {}).items()}
    if set(pins.keys()) == {"1", "2"}:
        return pins["1"], pins["2"]
    return None


def _short_block_prefix(title: str, hero_mpn: str) -> str:
    t = str(title or "").strip()
    for kw in ("STM32H750", "STM32F407", "STM32F103", "ESP32-P4", "ESP32-C6", "ESP32-S3", "ESP32", "LAN8720A", "LAN8720", "PN532", "EG800AK", "CH343P", "ES8311"):
        if kw.lower() in t.lower() or kw.lower() in hero_mpn.lower():
            return kw
    m = re.match(r"^([A-Za-z0-9_-]{3,12})", hero_mpn.strip())
    return m.group(1) if m else t[:8]


def _already_whole_block_carbon(blk_parts: list[dict[str, Any]]) -> bool:
    """Return True if this block is already a dedicated whole-block Carbon topology (do NOT split)."""
    # Multi-regulator power trees (e.g. 2x Buck + 2x LDO in one monolithic block) MUST be decomposed!
    reg_ics = [
        p for p in blk_parts
        if _ref_prefix(p["id"]) == "U"
        and _REGULATOR_IC_RE.search(f"{p.get('name') or ''} {p.get('value') or ''}")
    ]
    if len(reg_ics) >= 2:
        return False
    mpns = " ".join(str(p.get("name") or p.get("value") or "") for p in blk_parts)
    if any(is_tps54360(p.get("name") or "") for p in blk_parts):
        return True
    if re.search(
        r"(?:TLV1117|AMS1117|AP2114|ME6217|ME6211|ME6206|RT9080|RT9013|XC6206|TLV700|TLV743|TLV755|MIC29302|"
        r"SY8089|TLV62569|MP1605|RY9121|MT3410|TPS5622|TPS5632|ETA3409|"
        r"EL357|PC817|6N137|IRFR5305|ULN2003|TBD62003|"
        r"INA226|INA219|THVD14\d\d|MAX3?485|TCAN10\d\d|TJA10\d\d|TYPE-C|USB-C|"
        r"U\.FL|IPEX|LM358|OPA1678|OPA2134|NE5532|TL072|TPA6132|CD74HC4051|EC11|"
        r"MB85RC|FM24CL|AT24C|W25Q)",
        mpns,
        re.I,
    ):
        # Note: STM32 block contains W25Q64 as a secondary IC -> only treat as standalone if NO >=20-pin Hero IC!
        has_hero = any(_ref_prefix(p["id"]) == "U" and _part_pin_count(p) >= 20 for p in blk_parts)
        if not has_hero:
            return True
    # Cohesive key/pad matrix (>=4 SW*), pot/fader array (>=3 multi-pin pots), or pure RGB LED strip (>=3 WS2812/SK6812)
    sw_cnt = sum(1 for p in blk_parts if _ref_prefix(p["id"]) == "SW")
    led_addr_cnt = sum(1 for p in blk_parts if re.search(r"WS2812|SK6812", f"{p.get('name') or ''} {p.get('value') or ''}", re.I))
    has_hero = any(_ref_prefix(p["id"]) == "U" and _part_pin_count(p) >= 20 for p in blk_parts)
    if not has_hero and (sw_cnt >= 3 or led_addr_cnt >= 3):
        return True
    return False


def _ref_num(ref: str) -> int:
    m = re.search(r"(\d+)", str(ref))
    return int(m.group(1)) if m else 9999


def _rail_voltage(net: str) -> float:
    m = re.search(r"(\d+)V(\d*)", str(net or "").upper())
    return float(f"{m[1]}.{m[2] or 0}") if m else 0.0


def _decompose_multi_regulator_tree(
    sheet: int,
    pids: list[str],
    dp_by_id: dict[str, dict[str, Any]],
    locked_pairs: set[frozenset[str]],
) -> list[dict[str, Any]] | None:
    """Split a monolithic power-tree sheet (>=2 Buck/LDO ICs) into atomic Carbon regulator Bento sub-blocks."""
    reg_ics = [
        r for r in pids
        if _ref_prefix(r) == "U"
        and _REGULATOR_IC_RE.search(f"{dp_by_id[r].get('name') or ''} {dp_by_id[r].get('value') or ''}")
    ]
    if len(reg_ics) < 2:
        return None
    if any(frozenset((a.upper(), b.upper())) in locked_pairs for a in reg_ics for b in reg_ics if a != b):
        return None

    part_nets: dict[str, set[str]] = {
        r: {str(v).strip().upper() for v in (dp_by_id[r].get("pins") or {}).values() if _is_conn(str(v))}
        for r in pids
    }
    two_pin: dict[str, tuple[str, str]] = {}
    for r in pids:
        tn = _two_pin_nets(dp_by_id[r])
        if tn and tn[0] != tn[1]:
            two_pin[r] = tn

    assigned: set[str] = set()
    reg_records: list[dict[str, Any]] = []
    # Pass 1: Identify each regulator's VIN, VOUT, and exclusive signal nets (SW, FB, EN)
    for u in reg_ics:
        u_nets = part_nets[u]
        u_sigs = {n for n in u_nets if not _is_gnd(n) and not _is_pwr(n)}
        u_pwrs = [n for n in sorted(u_nets) if _is_pwr(n)]
        # Look for an inductor touching a signal pin of u (Buck converter!)
        ind_ref = None
        vout_net = ""
        for r, (na, nb) in two_pin.items():
            if r in assigned or _ref_prefix(r) != "L":
                continue
            if na in u_sigs and not _is_gnd(nb):
                ind_ref, vout_net = r, nb
                break
            if nb in u_sigs and not _is_gnd(na):
                ind_ref, vout_net = r, na
                break
        if ind_ref:
            vin_net = next((n for n in u_pwrs if n != vout_net), u_pwrs[0] if u_pwrs else "")
            kind = "buck"
        else:
            # LDO: highest voltage rail is VIN, lower voltage rail is VOUT
            u_pwrs_sorted = sorted(u_pwrs, key=lambda n: (-_rail_voltage(n), n))
            vin_net = u_pwrs_sorted[0] if len(u_pwrs_sorted) >= 1 else ""
            vout_net = u_pwrs_sorted[1] if len(u_pwrs_sorted) >= 2 else ""
            kind = "ldo"
        grp = [u]
        assigned.add(u)
        if ind_ref:
            grp.append(ind_ref)
            assigned.add(ind_ref)
        # Claim all resistors/caps touching this regulator's exclusive local signals (FB, EN, C_ff, etc.)
        for r, (na, nb) in two_pin.items():
            if r in assigned or _ref_prefix(r) not in {"R", "C"}:
                continue
            if (na in u_sigs) or (nb in u_sigs):
                grp.append(r)
                assigned.add(r)
        reg_records.append({
            "u": u, "kind": kind, "vin": vin_net, "vout": vout_net, "parts": grp,
        })

    # Pass 2: Distribute input & output decoupling capacitors fairly across regulators so each hits Carbon Buck/LDO!
    # Count how many regulators need each rail as input vs output
    in_needers: dict[str, list[dict[str, Any]]] = {}
    out_needers: dict[str, list[dict[str, Any]]] = {}
    for rec in reg_records:
        if rec["vin"]:
            in_needers.setdefault(rec["vin"], []).append(rec)
        if rec["vout"]:
            out_needers.setdefault(rec["vout"], []).append(rec)

    caps_by_rail: dict[str, list[str]] = {}
    for r, (na, nb) in sorted(two_pin.items(), key=lambda kv: _ref_num(kv[0])):
        if r in assigned or _ref_prefix(r) != "C":
            continue
        if _is_gnd(na) and _is_pwr(nb):
            caps_by_rail.setdefault(nb, []).append(r)
        elif _is_gnd(nb) and _is_pwr(na):
            caps_by_rail.setdefault(na, []).append(r)

    # First allocate output caps (each regulator gets up to 3 caps on its VOUT; keep at least 1 if shared as another's VIN)
    for rec in reg_records:
        vout = rec["vout"]
        if not vout or vout not in caps_by_rail:
            continue
        pool = [c for c in caps_by_rail[vout] if c not in assigned]
        downstream_need = len(in_needers.get(vout, []))
        # Reserve 1 input cap per downstream LDO/Buck sharing this rail when enough caps exist
        reserve = min(downstream_need, max(0, len(pool) - 2)) if len(pool) >= 3 else 0
        take_n = min(3 if rec["kind"] == "ldo" else 2, max(1, len(pool) - reserve))
        for c in pool[:take_n]:
            rec["parts"].append(c)
            assigned.add(c)

    # Next allocate input caps (up to 2 caps per regulator sharing VIN, e.g. 10uF + 100nF pairs)
    for vin, recs in in_needers.items():
        pool = [c for c in caps_by_rail.get(vin, []) if c not in assigned]
        if not pool:
            continue
        per_reg = max(1, min(2, len(pool) // max(1, len(recs))))
        cursor = 0
        for rec in recs:
            for c in pool[cursor : cursor + per_reg]:
                rec["parts"].append(c)
                assigned.add(c)
            cursor += per_reg

    sub_blocks: list[dict[str, Any]] = []
    for rec in reg_records:
        u = rec["u"]
        vout = rec["vout"] or u
        lbl = f"{vout} 降压 ({u})" if rec["kind"] == "buck" else f"{vout} 稳压 ({u})"
        sub_blocks.append({"sheet": sheet, "title": lbl, "parts": rec["parts"]})

    # Pass 3: Group remaining parts (LED indicator pairs + extra decoupling caps) cleanly
    rem = [r for r in pids if r not in assigned]
    if rem:
        led_grp: list[str] = []
        extra_caps: list[str] = []
        other_rem: list[str] = []
        for r in rem:
            if _ref_prefix(r) == "LED":
                led_grp.append(r)
                lnets = {n for n in part_nets[r] if not _is_gnd(n) and not _is_pwr(n)}
                for peer in rem:
                    if peer != r and peer not in led_grp and _ref_prefix(peer) == "R" and (part_nets[peer] & lnets):
                        led_grp.append(peer)
        for r in rem:
            if r in led_grp:
                continue
            if _ref_prefix(r) == "C" and r in two_pin and any(_is_gnd(n) for n in two_pin[r]):
                extra_caps.append(r)
            else:
                other_rem.append(r)
        if led_grp:
            sub_blocks.append({"sheet": sheet, "title": "电源指示灯", "parts": led_grp})
        if extra_caps:
            sub_blocks.append({"sheet": sheet, "title": "电源辅助退耦", "parts": extra_caps})
        if other_rem:
            sub_blocks.append({"sheet": sheet, "title": "电源辅助配置", "parts": other_rem})
    return sub_blocks


def _decompose_mixed_peripherals(
    sheet: int,
    pids: list[str],
    dp_by_id: dict[str, dict[str, Any]],
    locked_pairs: set[frozenset[str]],
) -> list[dict[str, Any]] | None:
    """Split a small/medium multi-peripheral sheet (e.g. TF card + WS2812B + Key) by signal connected components."""
    if len(pids) < 4:
        return None
    part_sigs: dict[str, set[str]] = {
        r: {
            str(v).strip().upper()
            for v in (dp_by_id[r].get("pins") or {}).values()
            if _is_conn(str(v)) and not _is_gnd(str(v)) and not _is_pwr(str(v))
        }
        for r in pids
    }
    adj: dict[str, set[str]] = {r: set() for r in pids}
    for i, a in enumerate(pids):
        for b in pids[i + 1 :]:
            if (part_sigs[a] & part_sigs[b]) or frozenset((a.upper(), b.upper())) in locked_pairs:
                adj[a].add(b)
                adj[b].add(a)
    seen: set[str] = set()
    comps: list[list[str]] = []
    for r in pids:
        if r in seen:
            continue
        stack = [r]
        comp: list[str] = []
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            comp.append(cur)
            for nxt in adj[cur]:
                if nxt not in seen:
                    stack.append(nxt)
        comps.append([x for x in pids if x in comp])
    if len(comps) < 2:
        return None
    # Group standalone 2-pin decoupling capacitors sharing the same (power, gnd) rail pair into unified
    # horizontal comb banks instead of emitting dozens of individual 1-cap "Cxx外设模块" boxes!
    shunt_cap_groups: dict[tuple[str, str], list[str]] = {}
    tiny_orphans: list[str] = []
    non_shunt_comps: list[list[str]] = []
    for comp in comps:
        if len(comp) == 1 and _ref_prefix(comp[0]) == "C":
            pvals = [str(v).strip() for v in (dp_by_id[comp[0]].get("pins") or {}).values() if _is_conn(str(v))]
            pwrs = [n for n in pvals if _is_pwr(n)]
            gnds = [n for n in pvals if _is_gnd(n)]
            if len(pvals) == 2 and len(pwrs) == 1 and len(gnds) == 1:
                shunt_cap_groups.setdefault((pwrs[0], gnds[0]), []).append(comp[0])
                continue
        if len(comp) == 1 and _part_pin_count(dp_by_id[comp[0]]) <= 2 and _ref_prefix(comp[0]) in {"R", "C", "L", "FB", "TP", "D"}:
            tiny_orphans.append(comp[0])
            continue
        non_shunt_comps.append(comp)
    tiny_orphan_chunks: list[list[str]] = []
    if tiny_orphans:
        if len(non_shunt_comps) == 1 and not shunt_cap_groups and len(tiny_orphans) <= 6:
            return None  # Keep single real subcircuit together with its companion passive/TP!
        # Auto-chunk tiny_orphans so each row stays <= 1200 mil wide and never overflows A4/A3 in pack_printed_sheets!
        max_orphan_net_len = max(
            (
                len(str(v).strip())
                for r in tiny_orphans
                for v in (dp_by_id[r].get("pins") or {}).values()
                if _is_conn(str(v))
            ),
            default=8,
        )
        est_slot_w = max(130.0, min(200.0, max_orphan_net_len * 6.8 + 70.0))
        max_per_row_chunk = max(3, min(8, int(1200.0 // est_slot_w)))
        for ch_i in range(0, len(tiny_orphans), max_per_row_chunk):
            chunk = tiny_orphans[ch_i : ch_i + max_per_row_chunk]
            tiny_orphan_chunks.append(chunk)
            non_shunt_comps.append(chunk)
    if not non_shunt_comps and len(shunt_cap_groups) == 1:
        only_caps = next(iter(shunt_cap_groups.values()))
        if len(only_caps) <= 8:
            return None

    out: list[dict[str, Any]] = []
    orphan_chunk_ids = {id(ch): idx_o + 1 for idx_o, ch in enumerate(tiny_orphan_chunks)}
    for comp in non_shunt_comps:
        mpns = " ".join(str(dp_by_id[r].get("name") or dp_by_id[r].get("value") or "") for r in comp)
        all_nets = " ".join(n for r in comp for n in part_sigs[r])
        if id(comp) in orphan_chunk_ids:
            o_no = orphan_chunk_ids[id(comp)]
            title = "辅助端接与测试点" if len(tiny_orphan_chunks) == 1 else f"辅助端接与测试点 #{o_no}"
        elif re.search(r"TF-|MICROSD|SDCARD", mpns, re.I) or "SD1_CLK" in all_nets or "SD_CLK" in all_nets:
            title = "MicroSD卡槽"
        elif re.search(r"WS2812|SK6812", mpns, re.I) or "WS2812" in all_nets:
            title = "RGB状态灯与驱动"
        elif any(_ref_prefix(r) == "SW" for r in comp) or "KEY" in all_nets:
            title = "用户按键"
        elif re.search(r"ESD5304|USBLC6|SRV05|TPD4E|PESD", mpns, re.I):
            d_ref = next((r for r in comp if _ref_prefix(r) == "D"), comp[0])
            has_cap = any(_ref_prefix(r) == "C" for r in comp)
            title = f"{d_ref}高速耦合与ESD" if has_cap else f"{d_ref}ESD保护"
        elif any(_ref_prefix(r) in {"CN", "J", "TB"} for r in comp):
            cn = next(r for r in comp if _ref_prefix(r) in {"CN", "J", "TB"})
            title = f"{cn}接口"
        else:
            title = f"{comp[0]}外设模块"
        out.append({"sheet": sheet, "title": title, "parts": comp})
    for (pnet, _gnet), cap_refs in shunt_cap_groups.items():
        for chunk_idx in range(0, len(cap_refs), 8):
            chunk = cap_refs[chunk_idx : chunk_idx + 8]
            out.append({"sheet": sheet, "title": f"{pnet}供电滤波与退耦", "parts": chunk})
    return out


def decompose_carbon_subblocks(
    design_parts: list[dict[str, Any]],
    norm_blocks: list[dict[str, Any]],
    *,
    required_direct_links: list[tuple[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Decompose monolithic >=16-pin Hero IC blocks into Carbon-style atomic Bento sub-blocks.

    All generated sub-blocks remain on the original block's `sheet` so `pack_printed_sheets`
    arranges them into a tight, zero-overlap Carbon Bento grid on that A3 page.
    """
    dp_by_id = {str(p["id"]): p for p in design_parts}
    # Never split two parts linked by an explicit required direct wire contract
    locked_pairs: set[frozenset[str]] = set()
    for a, b in required_direct_links or []:
        ra = re.sub(r"\.\d+$", "", str(a).split(".")[0]).upper()
        rb = re.sub(r"\.\d+$", "", str(b).split(".")[0]).upper()
        if ra and rb and ra != rb:
            locked_pairs.add(frozenset((ra, rb)))

    def _is_locked_with_any(ref: str, group: set[str]) -> bool:
        ru = ref.upper()
        return any(frozenset((ru, g.upper())) in locked_pairs for g in group)

    out_blocks: list[dict[str, Any]] = []
    for blk in norm_blocks:
        # Respect explicit author/Agent modular boundaries (`decompose: false` / `keep_intact: true` / explicit `pattern`)
        if blk.get("decompose") is False or blk.get("keep_intact") is True or blk.get("pattern"):
            out_blocks.append(copy.deepcopy(blk))
            continue
        pids = [str(r) for r in blk.get("parts") or [] if str(r) in dp_by_id]
        blk_dps = [dp_by_id[r] for r in pids]
        # Split standalone mixed blocks combining a passive crystal (`X*` + 2 load caps) with unrelated reset/pullup parts
        # so the crystal hits Carbon `_detect_crystal` cleanly and reset/strap hits `_detect_passive_bank`!
        xtal_refs = [r for r in pids if _ref_prefix(r) in {"X", "Y"}]
        has_hero_in_blk = any(_ref_prefix(r) == "U" and _part_pin_count(dp_by_id[r]) >= 20 for r in pids)
        if len(xtal_refs) == 1 and not has_hero_in_blk and len(pids) >= 4 and not _already_whole_block_carbon(blk_dps):
            xr = xtal_refs[0]
            xn = {str(v).strip().upper() for v in (dp_by_id[xr].get("pins") or {}).values() if _is_conn(str(v))}
            x_sig = {n for n in xn if not _is_gnd(n) and not _is_pwr(n)}
            if len(x_sig) == 2 and not any(_is_pwr(n) for n in xn):
                x_grp = [xr]
                for peer in pids:
                    if peer == xr:
                        continue
                    pnets = {str(v).strip().upper() for v in (dp_by_id[peer].get("pins") or {}).values() if _is_conn(str(v))}
                    if _ref_prefix(peer) in {"C", "R"} and (pnets & x_sig) and not _is_locked_with_any(peer, set(pids) - {xr, peer}):
                        x_grp.append(peer)
                other_grp = [r for r in pids if r not in x_grp]
                if len(x_grp) >= 3 and other_grp:
                    base_t = str(blk.get("title") or "晶振").strip()
                    out_blocks.append({"sheet": int(blk["sheet"]), "title": f"{base_t.split('与')[0].strip()} 晶振" if "晶振" not in base_t.split("与")[0] else base_t.split("与")[0].strip(), "parts": x_grp})
                    out_blocks.append({"sheet": int(blk["sheet"]), "title": f"{base_t.split('与')[-1].strip()}" if "与" in base_t else f"{base_t} 复位配置", "parts": other_grp})
                    continue

        # Multi-regulator power tree (e.g. 2x Buck + 2x LDO in one monolithic Sheet1_Module) -> split per rail!
        if not has_hero_in_blk and not _already_whole_block_carbon(blk_dps):
            reg_subs = _decompose_multi_regulator_tree(int(blk["sheet"]), pids, dp_by_id, locked_pairs)
            if reg_subs:
                out_blocks.extend(reg_subs)
                continue

        if _already_whole_block_carbon(blk_dps):
            out_blocks.append(copy.deepcopy(blk))
            continue

        if len(pids) <= 6:
            if not has_hero_in_blk:
                mixed_subs = _decompose_mixed_peripherals(int(blk["sheet"]), pids, dp_by_id, locked_pairs)
                if mixed_subs:
                    out_blocks.extend(mixed_subs)
                    continue
            out_blocks.append(copy.deepcopy(blk))
            continue

        # Identify Hero ICs (`U*` with >=20 pins; keep 16-pin amps/muxes cohesive with their peripherals!)
        hero_ics = [
            r for r in pids
            if _ref_prefix(r) == "U" and _part_pin_count(dp_by_id[r]) >= 20
        ]
        if len(hero_ics) != 1:
            if not hero_ics:
                mixed_subs = _decompose_mixed_peripherals(int(blk["sheet"]), pids, dp_by_id, locked_pairs)
                if mixed_subs:
                    out_blocks.extend(mixed_subs)
                    continue
            out_blocks.append(copy.deepcopy(blk))
            continue

        hero = hero_ics[0]
        hero_mpn = str(dp_by_id[hero].get("name") or dp_by_id[hero].get("value") or "")
        tag = _short_block_prefix(str(blk.get("title") or ""), hero_mpn)
        sheet = int(blk["sheet"])
        remaining = [r for r in pids if r != hero]
        assigned: set[str] = {hero}
        sub_blocks: list[dict[str, Any]] = []

        # Helper: nets per part inside this block
        part_nets: dict[str, set[str]] = {
            r: {str(v).strip().upper() for v in (dp_by_id[r].get("pins") or {}).values() if _is_conn(str(v))}
            for r in pids
        }

        def _claim(
            title: str,
            refs: list[str],
            *,
            _assigned: set[str] = assigned,
            _hero: str = hero,
            _sheet: int = sheet,
            _sub_blocks: list[dict[str, Any]] = sub_blocks,
        ) -> None:
            clean = [r for r in refs if r not in _assigned and not _is_locked_with_any(r, {_hero})]
            if not clean:
                return
            _assigned.update(clean)
            _sub_blocks.append({"sheet": _sheet, "title": title, "parts": clean})

        # 1. Crystals & Active Oscillators (`X*`, `Y*`)
        for r in list(remaining):
            if r in assigned or _ref_prefix(r) not in {"X", "Y"}:
                continue
            xn = part_nets[r]
            is_active = any(_is_pwr(n) for n in xn)
            sig_nets = {n for n in xn if not _is_gnd(n) and not _is_pwr(n)}
            group = [r]
            for peer in remaining:
                if peer in assigned or peer == r:
                    continue
                pref = _ref_prefix(peer)
                pn = part_nets[peer]
                if pref == "C" and (pn & sig_nets) and any(_is_gnd(n) for n in pn):
                    group.append(peer)
                elif pref == "R" and (pn & sig_nets):
                    # Pull-up on OE/EN or series damping resistor on CLK/XTAL
                    group.append(peer)
            val = str(dp_by_id[r].get("value") or "").strip()
            m_mhz = re.search(r"(\d+(?:\.\d+)?\s*[Mk]Hz)", val + " " + str(dp_by_id[r].get("name") or ""), re.I)
            freq_lbl = m_mhz.group(1) if m_mhz else ""
            if is_active:
                _claim(f"{freq_lbl or tag}有源晶振与时钟", group)
            else:
                _claim(f"{freq_lbl or tag}高速晶振", group)

        # 2. Secondary Peripheral ICs (`U*`, <16 pins, e.g. W25Q64 / FM24CL64)
        for r in list(remaining):
            if r in assigned or _ref_prefix(r) != "U":
                continue
            un = part_nets[r]
            u_sigs = {n for n in un if not _is_gnd(n) and not _is_pwr(n)}
            group = [r]
            # Claim local pull-ups/pull-downs exclusive to this peripheral IC (not touching hero)
            for peer in remaining:
                if peer in assigned or peer == r:
                    continue
                if _ref_prefix(peer) == "R":
                    pn = part_nets[peer]
                    if (pn & u_sigs) and any(_is_pwr(n) or _is_gnd(n) for n in pn) and not (pn & part_nets[hero]):
                        group.append(peer)
            u_mpn = str(dp_by_id[r].get("name") or dp_by_id[r].get("value") or r)
            m_short = re.match(r"^([A-Za-z0-9]+)", u_mpn)
            short_u = m_short.group(1) if m_short else r
            lbl = f"{short_u}存储" if re.search(r"W25Q|FM24|MB85|AT24|GD25|MX25", u_mpn, re.I) else f"{short_u}外设"
            _claim(lbl, group)

        # 3. RF Antenna / Matching Chain (`JP*` SMA / U.FL / IPEX + connected LC/EMC/Pi-match network)
        rf_seeds = [
            r for r in remaining
            if r not in assigned and (
                _ref_prefix(r) == "JP"
                or RF_CONN_MPN_RE.search(str(dp_by_id[r].get("name") or "") + " " + str(dp_by_id[r].get("value") or ""))
            )
        ]
        if rf_seeds:
            rf_set = set(rf_seeds)
            frontier = list(rf_seeds)
            while frontier:
                cur = frontier.pop(0)
                cur_sigs = {n for n in part_nets[cur] if not _is_gnd(n) and not _is_pwr(n)}
                for peer in remaining:
                    if peer in assigned or peer in rf_set:
                        continue
                    pref = _ref_prefix(peer)
                    if pref not in {"L", "C", "R", "D", "JP"}:
                        continue
                    # Do not pull power-rail ferrite beads (`VDD -> TVDD`) into RF chain
                    if pref == "L" and all(_is_pwr(n) or IC_LOCAL_RAIL_RE.search(n) for n in part_nets[peer]):
                        continue
                    if part_nets[peer] & cur_sigs:
                        rf_set.add(peer)
                        frontier.append(peer)
            rf_ordered = [r for r in remaining if r in rf_set]
            _claim(f"{tag}射频匹配与天线", rf_ordered)

        # 4. Standalone Connectors (`CN*`, `J*`, `TB*`, e.g., SWD 4P, RJ45 HR911105A)
        for r in list(remaining):
            if r in assigned or _ref_prefix(r) not in {"CN", "J", "TB"}:
                continue
            cn_nets = part_nets[r]
            cn_sigs = {n for n in cn_nets if not _is_gnd(n) and not _is_pwr(n)}
            group = [r]
            # Claim chassis/shield RC (`1MΩ`, `1nF`) attached exclusively to connector shield/non-hero pins
            for peer in remaining:
                if peer in assigned or peer == r:
                    continue
                if _ref_prefix(peer) in {"R", "C"}:
                    pn = part_nets[peer]
                    if (pn & cn_sigs) and any(_is_gnd(n) for n in pn) and not (pn & part_nets[hero]):
                        group.append(peer)
            cn_mpn = str(dp_by_id[r].get("name") or "") + " " + str(dp_by_id[r].get("value") or "")
            joined_nets = " ".join(cn_nets)
            if "SWDIO" in joined_nets or "SWCLK" in joined_nets:
                cn_title = "SWD调试口"
            elif RJ45_MPN_RE.search(cn_mpn) or "ETH_SHIELD" in joined_nets or "CHS_GND" in joined_nets:
                cn_title = "网络变压器与RJ45接口"
            elif "UART" in joined_nets or "TXD" in joined_nets:
                cn_title = "调试串口"
            else:
                cn_title = f"{r}接口"
            _claim(cn_title, group)

        # 5. Power Filtering & Decoupling Bank (ferrite beads on power rails + decoupling/VCAP/VDDCR/VMID caps)
        # First detect RC-reset caps (`C` sharing a non-power/non-IC-rail signal net with a pull-up `R`) so they stay in Reset!
        reset_rc_caps: set[str] = set()
        for r_cand in remaining:
            if r_cand in assigned or _ref_prefix(r_cand) != "R":
                continue
            tn = _two_pin_nets(dp_by_id[r_cand])
            if not tn:
                continue
            a, b = tn
            if (_is_pwr(a) and not _is_gnd(b)) or (_is_pwr(b) and not _is_gnd(a)):
                sig = b if _is_pwr(a) else a
                if not IC_LOCAL_RAIL_RE.search(sig):
                    for c_cand in remaining:
                        if c_cand in assigned or _ref_prefix(c_cand) != "C":
                            continue
                        cn2 = _two_pin_nets(dp_by_id[c_cand])
                        if cn2 and set(cn2) == {sig, next((x for x in cn2 if _is_gnd(x)), "")}:
                            reset_rc_caps.add(c_cand)

        decoup_group: list[str] = []
        for r in remaining:
            if r in assigned:
                continue
            pref = _ref_prefix(r)
            tn = _two_pin_nets(dp_by_id[r])
            if not tn:
                continue
            a, b = tn
            if pref == "L" and (_is_pwr(a) or IC_LOCAL_RAIL_RE.search(a)) and (_is_pwr(b) or IC_LOCAL_RAIL_RE.search(b)):
                decoup_group.append(r)
            elif pref == "C" and r not in reset_rc_caps:
                if (_is_gnd(a) and (_is_pwr(b) or IC_LOCAL_RAIL_RE.search(b))) or (
                    _is_gnd(b) and (_is_pwr(a) or IC_LOCAL_RAIL_RE.search(a))
                ):
                    decoup_group.append(r)
        if decoup_group:
            _claim(f"{tag}供电滤波与退耦", decoup_group)

        # 6. Remaining Reset / Boot / Mode Straps & Series Resistors
        rem_passives = [r for r in remaining if r not in assigned]
        if rem_passives:
            # When a Hero IC sheet mixes switches/LEDs/transistors (Reset/Boot/Auto-Download) with
            # >=5 standalone 2-pin R/C straps/terminations, peel them into two crisp Bento sub-blocks
            # so neither overflows A3 width and the pure R/C straps hit Carbon `_detect_passive_bank`!
            hmi_seeds = [r for r in rem_passives if _ref_prefix(r) in {"SW", "LED", "Q", "D", "F"}]
            if hmi_seeds and len(rem_passives) >= 10:
                hmi_set = set(hmi_seeds)
                frontier_h = list(hmi_seeds)
                while frontier_h:
                    cur_h = frontier_h.pop(0)
                    cur_sigs = {n for n in part_nets[cur_h] if not _is_gnd(n) and not _is_pwr(n)}
                    for peer in rem_passives:
                        if peer in hmi_set:
                            continue
                        if part_nets[peer] & cur_sigs:
                            hmi_set.add(peer)
                            frontier_h.append(peer)
                hmi_grp = [r for r in rem_passives if r in hmi_set]
                strap_grp = [r for r in rem_passives if r not in hmi_set]
                if len(hmi_grp) >= 2 and len(strap_grp) >= 4:
                    _claim(f"{tag}复位与指示", hmi_grp)
                    _claim(f"{tag}配置与端接", strap_grp)
                else:
                    has_reset = bool(reset_rc_caps & set(rem_passives))
                    _claim(f"{tag}复位与配置" if has_reset else f"{tag}配置与端接", rem_passives)
            else:
                has_reset = bool(reset_rc_caps & set(rem_passives))
                p_title = f"{tag}复位与配置" if has_reset else f"{tag}配置与端接"
                _claim(p_title, rem_passives)

        # 7. Emit clean sub-blocks + Pure Hero IC Core!
        # Put compact peripheral sub-blocks cleanly alongside the Hero IC on the same source sheet.
        hero_leftovers = [r for r in pids if r not in assigned or r == hero]
        core_title = f"{tag}核心控制器" if len(sub_blocks) >= 2 else str(blk.get("title") or f"{tag}核心")
        out_blocks.append({"sheet": sheet, "title": core_title, "parts": hero_leftovers})
        out_blocks.extend(sub_blocks)

    return out_blocks


# ---------------------------------------------------------------------------
# Carbon Atomic Circuit Renderers (#9 Crystal, #10 Decoupling Bank, #11 Passive Bank, #12 OpAmp Divider)
# ---------------------------------------------------------------------------
def _two_pin_rows(parts: dict[str, dict[str, Any]]) -> dict[str, dict[str, str]]:
    rows: dict[str, dict[str, str]] = {}
    for ref, p in sorted(parts.items()):
        pins = {str(k): str(v).strip().upper() for k, v in (p.get("pins") or {}).items()}
        if set(pins) == {"1", "2"} and len(set(pins.values())) == 2:
            rows[ref] = pins
    return rows


def _put_2p(placed: dict, rows: dict, ref: str, x: float, y: float, first_net: str, *, horizontal: bool = False) -> None:
    p1_first = rows[ref]["1"] == first_net.upper()
    rot = (0 if p1_first else 180) if horizontal else (270 if p1_first else 90)
    placed[ref] = (x, y, rot)


# --- #9 Carbon Crystal Renderer (exact Carbon Page 2 `8MHz高速晶振` & Page 7 `27.12MHz基准晶振电路`) ---
def _detect_crystal(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    xtals = [ref for ref, p in parts.items() if p["ref_prefix"] in {"X", "Y"}]
    if len(xtals) != 1 or len(parts) < 3 or len(parts) > 5:
        return None
    x_ref = xtals[0]
    xpins = {str(k): str(v).strip().upper() for k, v in (parts[x_ref]["pins"] or {}).items()}
    if any(_is_pwr(v) for v in xpins.values()):
        return None  # Active oscillator -> let generic/osc renderer handle
    sig_items = [(k, v) for k, v in sorted(xpins.items()) if _is_conn(v) and not _is_gnd(v)]
    if len(sig_items) != 2:
        return None
    (p1, n1), (p2, n2) = sig_items
    rows = _two_pin_rows(parts)
    c1 = [r for r in rows if r.startswith("C") and n1 in rows[r].values() and any(_is_gnd(v) for v in rows[r].values())]
    c2 = [r for r in rows if r.startswith("C") and r not in c1 and n2 in rows[r].values() and any(_is_gnd(v) for v in rows[r].values())]
    if len(c1) != 1 or len(c2) != 1:
        return None
    r_damp = [r for r in rows if r.startswith("R") and (n1 in rows[r].values() or n2 in rows[r].values())]
    covered = {x_ref, c1[0], c2[0], *r_damp}
    if covered != set(parts.keys()) or len(r_damp) > 1:
        return None

    placed: dict[str, tuple[float, float, int]] = {x_ref: (0.0, 45.0, 0)}
    _put_2p(placed, rows, c1[0], -75.0, -30.0, n1)
    _put_2p(placed, rows, c2[0], 75.0, -30.0, n2)
    if r_damp:
        rd = r_damp[0]
        on_n2 = n2 in rows[rd].values()
        _put_2p(placed, rows, rd, 110.0 if on_n2 else -110.0, 45.0, n2 if on_n2 else n1, horizontal=True)

    topo = {
        "kind": "crystal",
        "x_ref": x_ref, "p1": p1, "n1": n1, "p2": p2, "n2": n2,
        "c1": c1[0], "c2": c2[0], "r_damp": r_damp[0] if r_damp else None,
        "gnd": next(v for v in rows[c1[0]].values() if _is_gnd(v)),
    }
    return placed, topo


def _wire_crystal(t: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    wires, flags, ports = [], [], []
    x_ref, gnd = t["x_ref"], t["gnd"]

    def tip(peer: str, pin: str) -> tuple[float, float]:
        return points[peer][pin]["x"], points[peer][pin]["y"]

    def term(peer: str, net: str) -> tuple[float, float]:
        p = next(k for k, v in points[peer].items() if v["net"].upper() == net.upper())
        return tip(peer, p)

    # Sort signal pins by actual world X so left pin goes to left cap and right pin goes to right cap!
    (p1, n1, c1), (p2, n2, c2) = (t["p1"], t["n1"], t["c1"]), (t["p2"], t["n2"], t["c2"])
    x1, y1 = tip(x_ref, p1)
    x2, y2 = tip(x_ref, p2)
    if x1 > x2:
        (p1, n1, c1, x1, y1), (p2, n2, c2, x2, y2) = (p2, n2, c2, x2, y2), (p1, n1, c1, x1, y1)

    # GND pins on 4-pin crystal (sch-02 diagonal anti-symmetric independent GND flags, zero bottom loop!):
    for pk, info in points[x_ref].items():
        if pk in {p1, p2} or not _is_gnd(info["net"]):
            continue
        gx, gy = info["x"], info["y"]
        side = -1.0 if gx < info["cx"] else 1.0
        if gy > info["cy"]:
            # Top-row metal-case GND pin: elbow outward 15 -> UP 20 -> short outward 15 -> down GND cleanly ABOVE signal line
            out_x = gx + side * 15.0
            top_y = gy + 25.0
            flg_x = gx + side * 30.0
            wires.append((info["net"], [(gx, gy), (out_x, gy), (out_x, top_y), (flg_x, top_y), (flg_x, top_y - 10.0)]))
            flags.append((info["net"], (flg_x, top_y - 10.0), "down"))
        else:
            # Bottom-row metal-case GND pin: stay strictly INSIDE load-cap X (`±75`), drop straight DOWN to independent GND
            out_x = gx + side * 15.0
            wires.append((info["net"], [(gx, gy), (out_x, gy), (out_x, gy - 20.0)]))
            flags.append((info["net"], (out_x, gy - 20.0), "down"))

    # Left branch: X.p1 -> C1 top -> OPC LEFT
    c1_tx, c1_ty = term(c1, n1)
    c1_bx, c1_by = term(c1, gnd)
    left_bus_x = min(x1 - 15.0, c1_tx)
    left_port_x = left_bus_x - 25.0
    wires.append((n1, [(x1, y1), (left_port_x, y1)]))
    wires.append((n1, [(c1_tx, c1_ty), (c1_tx, y1)]))
    ports.append((n1, (left_port_x, y1), "BI", -1))
    wires.append((gnd, [(c1_bx, c1_by), (c1_bx, c1_by - 15.0)]))
    flags.append((gnd, (c1_bx, c1_by - 15.0), "down"))

    # Right branch: X.p2 -> C2 top -> (optional R_damp) -> OPC RIGHT
    c2_tx, c2_ty = term(c2, n2)
    c2_bx, c2_by = term(c2, gnd)
    right_bus_x = max(x2 + 15.0, c2_tx)
    right_port_x = right_bus_x + 25.0
    if t["r_damp"] and any(v["net"].upper() == n2 for v in points[t["r_damp"]].values()):
        rd = t["r_damp"]
        rd_lx, rd_ly = term(rd, n2)
        out_net = next(v["net"] for v in points[rd].values() if v["net"].upper() != n2)
        rd_rx, rd_ry = term(rd, out_net)
        wires.append((n2, [(x2, y2), (rd_lx, y2)]))
        if abs(rd_ly - y2) > 0.1:
            wires.append((n2, [(rd_lx, y2), (rd_lx, rd_ly)]))
        wires.append((n2, [(c2_tx, c2_ty), (c2_tx, y2)]))
        wires.append((out_net, [(rd_rx, rd_ry), (rd_rx + 25.0, rd_ry)]))
        ports.append((out_net, (rd_rx + 25.0, rd_ry), "BI", 1))
    else:
        wires.append((n2, [(x2, y2), (right_port_x, y2)]))
        wires.append((n2, [(c2_tx, c2_ty), (c2_tx, y2)]))
        ports.append((n2, (right_port_x, y2), "BI", 1))
    wires.append((gnd, [(c2_bx, c2_by), (c2_bx, c2_by - 15.0)]))
    flags.append((gnd, (c2_bx, c2_by - 15.0), "down"))
    return wires, flags, ports


# --- #10 Carbon Decoupling & Ferrite Bead Filter Bank (exact Carbon Page 2/5/7 combs!) ---
def _detect_decoupling_bank(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    if len(parts) < 2 or len(parts) > 16:
        return None
    rows = _two_pin_rows(parts)
    if len(rows) != len(parts):
        return None
    if not all(parts[r]["ref_prefix"] in {"C", "L"} for r in parts):
        return None

    beads: list[tuple[str, str, str]] = []  # (ref, rail_in, rail_out)
    caps_by_rail: dict[tuple[str, str], list[str]] = {}  # (rail, gnd) -> [c_refs]
    for r, pm in sorted(rows.items()):
        pref = parts[r]["ref_prefix"]
        a, b = pm["1"], pm["2"]
        if pref == "L":
            if _is_gnd(a) or _is_gnd(b):
                return None
            # Prefer VDD3V3 / main power on left (`rail_in`)
            if _is_pwr(b) and not _is_pwr(a):
                a, b = b, a
            elif IC_LOCAL_RAIL_RE.search(a) and not IC_LOCAL_RAIL_RE.search(b):
                a, b = b, a
            beads.append((r, a, b))
        else:
            if _is_gnd(a) and not _is_gnd(b):
                rail, gnd = b, a
            elif _is_gnd(b) and not _is_gnd(a):
                rail, gnd = a, b
            else:
                return None
            caps_by_rail.setdefault((rail, gnd), []).append(r)

    if not caps_by_rail:
        return None

    # Sort rail groups: bead-fed rails first, then main power rails, then local IC rails (VCAP/VDDCR/VMID)
    bead_by_out = {bout: (bref, bin_n) for bref, bin_n, bout in beads}
    groups = sorted(
        caps_by_rail.items(),
        key=lambda kv: (0 if kv[0][0] in bead_by_out else (1 if _is_pwr(kv[0][0]) else 2), -len(kv[1]), kv[0][0]),
    )

    placed: dict[str, tuple[float, float, int]] = {}
    group_specs: list[dict[str, Any]] = []
    cap_pitch = 60.0
    max_row_caps = 6
    cur_x = 0.0
    cur_y = -10.0
    caps_on_row = 0
    for (rail, gnd), clist in groups:
        binfo = bead_by_out.get(rail)
        # Split oversized single-rail banks (>6 caps) into balanced rows of <=6 so Bento blocks stay compact!
        chunks = [clist[i : i + max_row_caps] for i in range(0, len(clist), max_row_caps)]
        for ch_idx, chunk in enumerate(chunks):
            use_bead = binfo if ch_idx == 0 else None
            need_slots = len(chunk) + (1 if use_bead else 0)
            if caps_on_row > 0 and caps_on_row + need_slots > max_row_caps:
                cur_x = 0.0
                cur_y -= 110.0
                caps_on_row = 0
            if use_bead:
                bref, bin_n = use_bead
                _put_2p(placed, rows, bref, cur_x + 25.0, cur_y + 45.0, bin_n, horizontal=True)
                cap_start_x = cur_x + 80.0
            else:
                cap_start_x = cur_x + (35.0 if not _is_pwr(rail) else 20.0)
            for i, c_ref in enumerate(chunk):
                _put_2p(placed, rows, c_ref, cap_start_x + i * cap_pitch, cur_y, rail)
            group_specs.append({
                "rail": rail, "gnd": gnd, "caps": chunk,
                "bead": use_bead[0] if use_bead else None, "bead_in": use_bead[1] if use_bead else None,
            })
            cur_x = cap_start_x + max(1, len(chunk)) * cap_pitch + 45.0
            caps_on_row += need_slots

    # Any standalone bead without output caps
    used_beads = {g["bead"] for g in group_specs if g["bead"]}
    for bref, bin_n, bout in beads:
        if bref not in used_beads:
            _put_2p(placed, rows, bref, cur_x + 25.0, 35.0, bin_n, horizontal=True)
            group_specs.append({"rail": bout, "gnd": "", "caps": [], "bead": bref, "bead_in": bin_n})
            cur_x += 95.0

    return placed, {"kind": "decoupling_bank", "groups": group_specs}


def _wire_decoupling_bank(t: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    wires, flags, ports = [], [], []

    def term(peer: str, net: str) -> tuple[float, float]:
        p = next(k for k, v in points[peer].items() if v["net"].upper() == net.upper())
        return points[peer][p]["x"], points[peer][p]["y"]

    for g in t["groups"]:
        rail, gnd, caps, bead, bead_in = g["rail"], g["gnd"], g["caps"], g["bead"], g["bead_in"]
        if bead and bead_in:
            bl_x, bl_y = term(bead, bead_in)
            br_x, br_y = term(bead, rail)
            in_x = bl_x - 20.0
            wires.append((bead_in, [(in_x, bl_y), (bl_x, bl_y)]))
            if _is_pwr(bead_in):
                wires.append((bead_in, [(in_x, bl_y), (in_x, bl_y + 15.0)]))
                flags.append((bead_in, (in_x, bl_y + 15.0), "up"))
            else:
                ports.append((bead_in, (in_x, bl_y), "IN", -1))
            bus_y = br_y
            if caps:
                c_tops = [term(c, rail) for c in caps]
                c_bots = [term(c, gnd) for c in caps]
                end_x = max(x for x, _ in c_tops) + 15.0
                wires.append((rail, [(br_x, bus_y), (end_x, bus_y)]))
                for cx, cy in c_tops:
                    wires.append((rail, [(cx, cy), (cx, bus_y)]))
                if _is_pwr(rail):
                    wires.append((rail, [(end_x, bus_y), (end_x, bus_y + 15.0)]))
                    flags.append((rail, (end_x, bus_y + 15.0), "up"))
                else:
                    ports.append((rail, (end_x, bus_y), "OUT", 1))
                gy = min(y for _, y in c_bots) - 15.0
                for cx, cy in c_bots:
                    wires.append((gnd, [(cx, cy), (cx, gy)]))
                if len(c_bots) > 1:
                    wires.append((gnd, [(min(x for x, _ in c_bots), gy), (max(x for x, _ in c_bots), gy)]))
                fx = round((min(x for x, _ in c_bots) + max(x for x, _ in c_bots)) / 10.0) * 5.0
                wires.append((gnd, [(fx, gy), (fx, gy - 15.0)]))
                flags.append((gnd, (fx, gy - 15.0), "down"))
            else:
                out_x = br_x + 20.0
                wires.append((rail, [(br_x, bus_y), (out_x, bus_y)]))
                if _is_pwr(rail):
                    wires.append((rail, [(out_x, bus_y), (out_x, bus_y + 15.0)]))
                    flags.append((rail, (out_x, bus_y + 15.0), "up"))
                else:
                    ports.append((rail, (out_x, bus_y), "OUT", 1))
        else:
            c_tops = [term(c, rail) for c in caps]
            c_bots = [term(c, gnd) for c in caps]
            ty = max(y for _, y in c_tops) + 15.0
            gy = min(y for _, y in c_bots) - 15.0
            for cx, cy in c_tops:
                wires.append((rail, [(cx, cy), (cx, ty)]))
            for cx, cy in c_bots:
                wires.append((gnd, [(cx, cy), (cx, gy)]))
            min_x, max_x = min(x for x, _ in c_tops), max(x for x, _ in c_tops)
            if len(c_tops) > 1:
                wires.append((rail, [(min_x, ty), (max_x, ty)]))
                wires.append((gnd, [(min_x, gy), (max_x, gy)]))
            fx_top = min_x if len(c_tops) >= 2 else round((min_x + max_x) / 10.0) * 5.0
            fx_bot = max_x if len(c_tops) >= 2 else round((min_x + max_x) / 10.0) * 5.0
            if _is_pwr(rail):
                wires.append((rail, [(fx_top, ty), (fx_top, ty + 15.0)]))
                flags.append((rail, (fx_top, ty + 15.0), "up"))
            else:
                wires.append((rail, [(min_x, ty), (min_x - 20.0, ty)]))
                ports.append((rail, (min_x - 20.0, ty), "BI", -1))
            wires.append((gnd, [(fx_bot, gy), (fx_bot, gy - 15.0)]))
            flags.append((gnd, (fx_bot, gy - 15.0), "down"))
    return wires, flags, ports


# --- #11 Carbon Passive Bank (RC Reset, Pull-Up/Down Straps, Series Resistor Arrays, LED Indicators) ---
def _detect_passive_bank(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    if len(parts) < 1 or len(parts) > 20:
        return None
    rows = _two_pin_rows(parts)
    if len(rows) != len(parts):
        return None
    if not all(parts[r]["ref_prefix"] in {"R", "C", "D", "LED", "FB"} for r in parts):
        return None

    used: set[str] = set()
    rc_pairs: list[tuple[str, str, str, str, str]] = []  # (r_ref, c_ref, pwr, sig, gnd)
    led_pairs: list[tuple[str, str, str, str, str]] = []  # (r_ref, led_ref, src, mid, gnd)
    straps: list[tuple[str, str, str, bool]] = []  # (ref, rail, sig, is_up)
    series_list: list[tuple[str, str, str]] = []  # (ref, net_a, net_b)
    bridge_list: list[tuple[str, str, str, str]] = []  # (ref, left_net, right_net, "dual_gnd"|"dual_pwr")

    # 1. Detect RC Reset / RC pull-up + cap to GND pairs
    for r in sorted(rows):
        if r in used or parts[r]["ref_prefix"] != "R":
            continue
        a, b = rows[r]["1"], rows[r]["2"]
        if (_is_pwr(a) and not _is_gnd(b)) or (_is_pwr(b) and not _is_gnd(a)):
            pwr, sig = (a, b) if _is_pwr(a) else (b, a)
            c_match = next(
                (c for c in sorted(rows) if c not in used and parts[c]["ref_prefix"] == "C"
                 and sig in rows[c].values() and any(_is_gnd(v) for v in rows[c].values())),
                None,
            )
            if c_match:
                gnd = next(v for v in rows[c_match].values() if _is_gnd(v))
                rc_pairs.append((r, c_match, pwr, sig, gnd))
                used.update({r, c_match})

    # 2. Detect LED + Series R indicators (`src -> R -> mid -> LED -> GND` OR `PWR -> LED -> mid -> R -> sink`)
    for led in sorted(rows):
        if led in used or parts[led]["ref_prefix"] != "LED":
            continue
        a, b = rows[led]["1"], rows[led]["2"]
        if _is_gnd(a) or _is_gnd(b):
            gnd, mid = (a, b) if _is_gnd(a) else (b, a)
            r_match = next(
                (r for r in sorted(rows) if r not in used and parts[r]["ref_prefix"] == "R" and mid in rows[r].values()),
                None,
            )
            if r_match:
                src = next(v for v in rows[r_match].values() if v != mid)
                led_pairs.append((r_match, led, src, mid, gnd))
                used.update({r_match, led})
        elif _is_pwr(a) or _is_pwr(b):
            pwr, mid = (a, b) if _is_pwr(a) else (b, a)
            r_match = next(
                (r for r in sorted(rows) if r not in used and parts[r]["ref_prefix"] == "R" and mid in rows[r].values()),
                None,
            )
            if r_match:
                sink = next(v for v in rows[r_match].values() if v != mid)
                led_pairs.append((led, r_match, pwr, mid, sink))
                used.update({r_match, led})

    # 3. Remaining dual-ground/dual-power bridges, vertical straps (pull-up/pull-down) & horizontal series resistors
    for r in sorted(rows):
        if r in used:
            continue
        a, b = rows[r]["1"], rows[r]["2"]
        if _is_gnd(a) and _is_gnd(b):
            # Dual-ground EMI Y-cap / 0R isolation bridge (e.g. ETH2_CHS_GND <-> GND): keep horizontal with
            # chassis/isolated ground on LEFT and main GND on RIGHT so outward stubs never stab the body!
            left_n, right_n = (b, a) if a.upper() == "GND" else (a, b)
            bridge_list.append((r, left_n, right_n, "dual_gnd"))
        elif _is_pwr(a) and _is_pwr(b):
            # Dual-power bridge (e.g. VCC12V_DCIN <-> VCC12V_RAW or VDD3V3 <-> VDDA_3V3): keep horizontal!
            bridge_list.append((r, a, b, "dual_pwr"))
        elif _is_pwr(a) and not _is_gnd(b):
            straps.append((r, a, b, True))
        elif _is_pwr(b) and not _is_gnd(a):
            straps.append((r, b, a, True))
        elif _is_gnd(a) and not _is_pwr(b):
            straps.append((r, a, b, False))
        elif _is_gnd(b) and not _is_pwr(a):
            straps.append((r, b, a, False))
        elif not _is_gnd(a) and not _is_gnd(b):
            series_list.append((r, a, b))
        else:
            return None
        used.add(r)

    placed: dict[str, tuple[float, float, int]] = {}
    cur_x = 0.0
    # Place RC pairs (vertical column: R top, C bottom)
    for r_ref, c_ref, pwr, sig, _gnd in rc_pairs:
        _put_2p(placed, rows, r_ref, cur_x, 40.0, pwr)
        _put_2p(placed, rows, c_ref, cur_x, -40.0, sig)
        cur_x += 95.0

    # Place vertical straps cleanly in rows (pull-ups grouped before pull-downs) with net-name-width-aware
    # column pitch capped cleanly so total row width stays <= 1200 mil on A4/A3 sheets!
    straps.sort(key=lambda item: (0 if item[3] else 1, item[0]))
    max_sig_len = max((len(str(item[2])) for item in straps), default=8)
    strap_col_pitch = max(115.0, min(160.0, round((max_sig_len * 6.4 + 45.0) / 10.0) * 10.0))
    max_cols_by_width = max(2, int(max(300.0, 1050.0 - cur_x) // strap_col_pitch))
    strap_cols = min(max_cols_by_width, 3 if (strap_col_pitch >= 145.0 or len(straps) in {5, 6, 9}) else 4)
    strap_row_pitch = 130.0
    for idx_s, (ref, rail, sig, is_up) in enumerate(straps):
        sx = cur_x + (idx_s % strap_cols) * strap_col_pitch
        sy = 40.0 - (idx_s // strap_cols) * strap_row_pitch
        _put_2p(placed, rows, ref, sx, sy, rail if is_up else sig)
    if straps:
        cur_x += min(len(straps), strap_cols) * strap_col_pitch + 30.0

    # Place horizontal series resistors stacked cleanly vertically (carbon RMII 33Ω / MDI 49.9Ω style!)
    for idx_sr, (ref, na, _nb) in enumerate(series_list):
        _put_2p(placed, rows, ref, cur_x + 40.0, 45.0 - idx_sr * 40.0, na, horizontal=True)
    if series_list:
        cur_x += 130.0

    # Place horizontal dual-ground / dual-power bridges stacked cleanly with generous label clearance
    for idx_br, (ref, left_n, _right_n, _bkind) in enumerate(bridge_list):
        _put_2p(placed, rows, ref, cur_x + 70.0, 45.0 - idx_br * 85.0, left_n, horizontal=True)
    if bridge_list:
        cur_x += 200.0

    # Place horizontal LED indicators stacked vertically
    for idx_l, (r_ref, led_ref, src, mid, _gnd) in enumerate(led_pairs):
        ly = 35.0 - idx_l * 55.0
        _put_2p(placed, rows, r_ref, cur_x + 20.0, ly, src, horizontal=True)
        _put_2p(placed, rows, led_ref, cur_x + 85.0, ly, mid, horizontal=True)

    topo = {
        "kind": "passive_bank",
        "rc_pairs": rc_pairs,
        "led_pairs": led_pairs,
        "straps": straps,
        "series_list": series_list,
        "bridge_list": bridge_list,
    }
    return placed, topo


def _wire_passive_bank(t: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    wires, flags, ports = [], [], []

    def term(peer: str, net: str) -> tuple[float, float]:
        p = next(k for k, v in points[peer].items() if v["net"].upper() == net.upper())
        return points[peer][p]["x"], points[peer][p]["y"]

    for r_ref, c_ref, pwr, sig, gnd in t["rc_pairs"]:
        rt_x, rt_y = term(r_ref, pwr)
        rb_x, rb_y = term(r_ref, sig)
        ct_x, ct_y = term(c_ref, sig)
        cb_x, cb_y = term(c_ref, gnd)
        mid_y = round((rb_y + ct_y) / 10.0) * 5.0
        r_out = 1.0 if rt_y >= rb_y else -1.0
        c_out = -1.0 if cb_y <= ct_y else 1.0
        if r_out > 0:
            wires.append((pwr, [(rt_x, rt_y), (rt_x, rt_y + 25.0)]))
            flags.append((pwr, (rt_x, rt_y + 25.0), "up"))
        else:
            wires.append((pwr, [(rt_x, rt_y), (rt_x, rt_y - 25.0), (rt_x + 35.0, rt_y - 25.0), (rt_x + 35.0, rt_y - 10.0)]))
            flags.append((pwr, (rt_x + 35.0, rt_y - 10.0), "up"))
        wires.append((sig, [(rb_x, rb_y), (ct_x, ct_y)]))
        wires.append((sig, [(rb_x, mid_y), (rb_x - 25.0, mid_y)]))
        ports.append((sig, (rb_x - 25.0, mid_y), "BI", -1))
        if c_out < 0:
            wires.append((gnd, [(cb_x, cb_y), (cb_x, cb_y - 25.0)]))
            flags.append((gnd, (cb_x, cb_y - 25.0), "down"))
        else:
            wires.append((gnd, [(cb_x, cb_y), (cb_x, cb_y + 25.0), (cb_x - 35.0, cb_y + 25.0), (cb_x - 35.0, cb_y + 10.0)]))
            flags.append((gnd, (cb_x - 35.0, cb_y + 10.0), "down"))

    for ref, rail, sig, is_up in t["straps"]:
        rx, ry = term(ref, rail)
        sx, sy = term(ref, sig)
        # Always extend strictly outward along each pin's true world axis by >=25 mil (zero body stabs!).
        if abs(ry - sy) >= abs(rx - sx):
            r_dir = 1.0 if ry >= sy else -1.0
            s_dir = -r_dir
            if is_up:
                if r_dir > 0:
                    wires.append((rail, [(rx, ry), (rx, ry + 25.0)]))
                    flags.append((rail, (rx, ry + 25.0), "up"))
                else:
                    wires.append((rail, [(rx, ry), (rx, ry - 25.0), (rx + 35.0, ry - 25.0), (rx + 35.0, ry - 10.0)]))
                    flags.append((rail, (rx + 35.0, ry - 10.0), "up"))
            else:
                if r_dir < 0:
                    wires.append((rail, [(rx, ry), (rx, ry - 25.0)]))
                    flags.append((rail, (rx, ry - 25.0), "down"))
                else:
                    wires.append((rail, [(rx, ry), (rx, ry + 25.0), (rx - 35.0, ry + 25.0), (rx - 35.0, ry + 10.0)]))
                    flags.append((rail, (rx - 35.0, ry + 10.0), "down"))
            sig_ext_y = sy + s_dir * 25.0
            wires.append((sig, [(sx, sy), (sx, sig_ext_y), (sx - 25.0, sig_ext_y)]))
            ports.append((sig, (sx - 25.0, sig_ext_y), "BI", -1))
        else:
            r_dir_x = -1.0 if rx <= sx else 1.0
            s_dir_x = -r_dir_x
            r_out_x = rx + r_dir_x * 30.0
            f_y = ry + (20.0 if is_up else -20.0)
            wires.append((rail, [(rx, ry), (r_out_x, ry), (r_out_x, f_y)]))
            flags.append((rail, (r_out_x, f_y), "up" if is_up else "down"))
            s_out_x = sx + s_dir_x * 30.0
            wires.append((sig, [(sx, sy), (s_out_x, sy)]))
            ports.append((sig, (s_out_x, sy), "BI", 1 if s_dir_x > 0 else -1))

    for ref, na, nb in t["series_list"]:
        lx, ly = term(ref, na)
        rx, ry = term(ref, nb)
        if abs(rx - lx) >= abs(ry - ly):
            if lx > rx:
                lx, ly, rx, ry, na, nb = rx, ry, lx, ly, nb, na
            wires.append((na, [(lx - 25.0, ly), (lx, ly)]))
            ports.append((na, (lx - 25.0, ly), "IN", -1))
            wires.append((nb, [(rx, ry), (rx + 25.0, ry)]))
            ports.append((nb, (rx + 25.0, ry), "OUT", 1))
        else:
            # Unexpectedly vertical series passive: extend outward UP and DOWN >= 25 mil first!
            if ly < ry:
                lx, ly, rx, ry, na, nb = rx, ry, lx, ly, nb, na
            wires.append((na, [(lx, ly), (lx, ly + 25.0), (lx - 25.0, ly + 25.0)]))
            ports.append((na, (lx - 25.0, ly + 25.0), "IN", -1))
            wires.append((nb, [(rx, ry), (rx, ry - 25.0), (rx + 25.0, ry - 25.0)]))
            ports.append((nb, (rx + 25.0, ry - 25.0), "OUT", 1))

    for ref, left_n, right_n, bkind in t.get("bridge_list") or []:
        lx, ly = term(ref, left_n)
        rx, ry = term(ref, right_n)
        fkind = "down" if bkind == "dual_gnd" else "up"
        v_step = -20.0 if fkind == "down" else 20.0
        if abs(rx - lx) >= abs(ry - ly):
            if lx > rx:
                lx, ly, rx, ry, left_n, right_n = rx, ry, lx, ly, right_n, left_n
            # Outward stub >= 35 mil left/right along pin axis, then crisp drop/rise to GND/PWR flags!
            l_out = lx - 35.0
            r_out = rx + 35.0
            wires.append((left_n, [(lx, ly), (l_out, ly), (l_out, ly + v_step)]))
            flags.append((left_n, (l_out, ly + v_step), fkind))
            wires.append((right_n, [(rx, ry), (r_out, ry), (r_out, ry + v_step)]))
            flags.append((right_n, (r_out, ry + v_step), fkind))
        else:
            # Vertical dual-GND/dual-PWR fallback: strictly outward UP >= 30 mil and DOWN >= 30 mil (never stab body!)
            if ly < ry:
                lx, ly, rx, ry, left_n, right_n = rx, ry, lx, ly, right_n, left_n
            if fkind == "down":
                wires.append((left_n, [(lx, ly), (lx, ly + 30.0), (lx - 40.0, ly + 30.0), (lx - 40.0, ly + 15.0)]))
                flags.append((left_n, (lx - 40.0, ly + 15.0), "down"))
                wires.append((right_n, [(rx, ry), (rx, ry - 30.0)]))
                flags.append((right_n, (rx, ry - 30.0), "down"))
            else:
                wires.append((left_n, [(lx, ly), (lx, ly + 30.0)]))
                flags.append((left_n, (lx, ly + 30.0), "up"))
                wires.append((right_n, [(rx, ry), (rx, ry - 30.0), (rx + 40.0, ry - 30.0), (rx + 40.0, ry - 15.0)]))
                flags.append((right_n, (rx + 40.0, ry - 15.0), "up"))

    for first_ref, second_ref, src, mid, sink in t["led_pairs"]:
        rl_x, rl_y = term(first_ref, src)
        rr_x, rr_y = term(first_ref, mid)
        ll_x, ll_y = term(second_ref, mid)
        lr_x, lr_y = term(second_ref, sink)
        # Source side of first_ref (stay clear of first_ref body regardless of SYS_LIB pin1/pin2 native order!)
        if rl_x <= rr_x:
            src_x = rl_x - 20.0
            wires.append((src, [(src_x, rl_y), (rl_x, rl_y)]))
            if _is_pwr(src):
                wires.append((src, [(src_x, rl_y), (src_x, rl_y + 15.0)]))
                flags.append((src, (src_x, rl_y + 15.0), "up"))
            else:
                ports.append((src, (src_x, rl_y), "IN", -1))
        else:
            # Native SYS_LIB symbol has src pin on RIGHT and mid pin on LEFT
            if _is_pwr(src):
                wires.append((src, [(rl_x, rl_y), (rl_x + 15.0, rl_y), (rl_x + 15.0, rl_y + 20.0)]))
                flags.append((src, (rl_x + 15.0, rl_y + 20.0), "up"))
            else:
                over_y = rl_y + 25.0
                src_x = rr_x - 20.0
                wires.append((src, [(rl_x, rl_y), (rl_x + 10.0, rl_y), (rl_x + 10.0, over_y), (src_x, over_y)]))
                ports.append((src, (src_x, over_y), "IN", -1))
        # Mid connection between first_ref and second_ref
        if rr_x >= rl_x and ll_x <= lr_x:
            wires.append((mid, [(rr_x, rr_y), (ll_x, ll_y)]))
        else:
            under_y = min(rr_y, ll_y) - 25.0
            m_lx = rr_x - 10.0 if rr_x < rl_x else rr_x + 10.0
            m_rx = ll_x + 10.0 if ll_x > lr_x else ll_x - 10.0
            wires.append((mid, [(rr_x, rr_y), (m_lx, rr_y), (m_lx, under_y), (m_rx, under_y), (m_rx, ll_y), (ll_x, ll_y)]))
        # Sink side of second_ref
        s_dir = 1.0 if lr_x >= ll_x else -1.0
        if _is_gnd(sink):
            wires.append((sink, [(lr_x, lr_y), (lr_x + s_dir * 15.0, lr_y), (lr_x + s_dir * 15.0, lr_y - 15.0)]))
            flags.append((sink, (lr_x + s_dir * 15.0, lr_y - 15.0), "down"))
        else:
            if s_dir > 0:
                wires.append((sink, [(lr_x, lr_y), (lr_x + 25.0, lr_y)]))
                ports.append((sink, (lr_x + 25.0, lr_y), "IN", 1))
            else:
                over_y = lr_y + 25.0
                sink_x = ll_x + 25.0
                wires.append((sink, [(lr_x, lr_y), (lr_x - 10.0, lr_y), (lr_x - 10.0, over_y), (sink_x, over_y)]))
                ports.append((sink, (sink_x, over_y), "IN", 1))
    return wires, flags, ports


# --- #12 Carbon OpAmp Voltage Divider Follower (`LM358` 24V采样与运放跟随, exact Carbon Page 2!) ---
def _detect_opamp_divider(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    # Support BOTH single-unit offline LM358 (`U7`) AND authentic 2-unit SYS_LIB LM358 (`U7.1` + `U7.2`)!
    ics = [ref for ref, p in parts.items() if p["ref_prefix"] == "U" and OPAMP_MPN_RE.search(p.get("mpn") or "")]
    if not (1 <= len(ics) <= 2) or len(parts) < 4 or len(parts) > 10:
        return None
    u_ref = next((r for r in ics if {"1", "2", "3", "4", "8"} <= {str(k) for k in (parts[r]["pins"] or {})}), None)
    if not u_ref:
        return None
    u_sec = next((r for r in ics if r != u_ref), None)
    upins = {str(k): str(v).strip().upper() for k, v in (parts[u_ref]["pins"] or {}).items()}
    out1, in1n, in1p, gnd, vcc = upins["1"], upins["2"], upins["3"], upins["4"], upins["8"]
    if not (_is_gnd(gnd) and _is_pwr(vcc) and _is_conn(in1p) and _is_conn(out1)):
        return None

    rows = _two_pin_rows(parts)
    r_top = next((r for r in rows if r.startswith("R") and in1p in rows[r].values()
                  and _is_pwr(next(v for v in rows[r].values() if v != in1p))), None)
    r_bot = next((r for r in rows if r.startswith("R") and in1p in rows[r].values()
                  and _is_gnd(next(v for v in rows[r].values() if v != in1p))), None)
    if not r_top or not r_bot:
        return None
    vin_rail = next(v for v in rows[r_top].values() if v != in1p)
    c_in = [c for c in rows if c.startswith("C") and set(rows[c].values()) == {in1p, gnd}]
    r_out = next((r for r in rows if r.startswith("R") and out1 in rows[r].values()
                  and not _is_gnd(next(v for v in rows[r].values() if v != out1))), None)
    adc_net = next(v for v in rows[r_out].values() if v != out1) if r_out else out1
    c_out = [c for c in rows if c.startswith("C") and set(rows[c].values()) == {adc_net, gnd}]
    c_vcc = [c for c in rows if c.startswith("C") and set(rows[c].values()) == {vcc, gnd}]
    covered = {u_ref, *([u_sec] if u_sec else []), r_top, r_bot, *c_in, *([r_out] if r_out else []), *c_out, *c_vcc}
    if covered != set(parts.keys()):
        return None

    placed: dict[str, tuple[float, float, int]] = {u_ref: (0.0, 0.0, 0)}
    if u_sec:
        # Exact Carbon Page 2: unused op-amp unit 2 (U7.2) cleanly stacked directly under U7.1!
        placed[u_sec] = (0.0, -100.0, 0)
    _put_2p(placed, rows, r_top, -115.0, 50.0, vin_rail)
    _put_2p(placed, rows, r_bot, -115.0, -35.0, in1p)
    for i, ci in enumerate(c_in):
        _put_2p(placed, rows, ci, -75.0 + i * 35.0, -35.0, in1p)
    if r_out:
        _put_2p(placed, rows, r_out, 105.0, 0.0, out1, horizontal=True)
    for i, co in enumerate(c_out):
        _put_2p(placed, rows, co, 160.0 + i * 35.0, -40.0, adc_net)
    for i, cv in enumerate(c_vcc):
        _put_2p(placed, rows, cv, 105.0 + i * 35.0, 65.0, vcc)

    topo = {
        "kind": "opamp_divider",
        "ref": u_ref, "sec_ref": u_sec, "r_top": r_top, "r_bot": r_bot, "c_in": c_in,
        "r_out": r_out, "c_out": c_out, "c_vcc": c_vcc,
        "vin_rail": vin_rail, "in1p": in1p, "in1n": in1n, "out1": out1,
        "adc_net": adc_net, "gnd": gnd, "vcc": vcc,
    }
    return placed, topo


def _wire_opamp_divider(t: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    wires, flags, ports = [], [], []
    u_ref = t["ref"]
    u_sec = t.get("sec_ref")
    vin_rail, in1p, out1, adc_net, gnd, vcc = (
        t["vin_rail"], t["in1p"], t["out1"], t["adc_net"], t["gnd"], t["vcc"]
    )

    def tip(peer: str, pin: str) -> tuple[float, float]:
        return points[peer][pin]["x"], points[peer][pin]["y"]

    def term(peer: str, net: str) -> tuple[float, float]:
        p = next(k for k, v in points[peer].items() if v["net"].upper() == net.upper())
        return tip(peer, p)

    # Divider R_top / R_bot / C_in -> U.3 (1IN+)
    rt_tx, rt_ty = term(t["r_top"], vin_rail)
    rt_bx, rt_by = term(t["r_top"], in1p)
    rb_tx, rb_ty = term(t["r_bot"], in1p)
    rb_bx, rb_by = term(t["r_bot"], gnd)
    p3_x, p3_y = tip(u_ref, "3")
    wires.append((vin_rail, [(rt_tx, rt_ty), (rt_tx, rt_ty + 15.0)]))
    flags.append((vin_rail, (rt_tx, rt_ty + 15.0), "up"))
    wires.append((in1p, [(rt_bx, rt_by), (rb_tx, rb_ty)]))
    wires.append((in1p, [(rt_bx, p3_y), (p3_x, p3_y)]))
    for ci in t["c_in"]:
        cx, cy = term(ci, in1p)
        wires.append((in1p, [(cx, cy), (cx, p3_y)]))
        gx, gy = term(ci, gnd)
        wires.append((gnd, [(gx, gy), (gx, gy - 15.0)]))
        flags.append((gnd, (gx, gy - 15.0), "down"))
    wires.append((gnd, [(rb_bx, rb_by), (rb_bx, rb_by - 15.0)]))
    flags.append((gnd, (rb_bx, rb_by - 15.0), "down"))

    # U.4 (GND) & U.8 (VCC) + C_vcc
    p4_x, p4_y = tip(u_ref, "4")
    p8_x, p8_y = tip(u_ref, "8")
    p1_x, p1_y = tip(u_ref, "1")
    p2_x, p2_y = tip(u_ref, "2")
    is_triangle = p1_x > p2_x + 20.0
    if is_triangle:
        # Real SYS_LIB triangle op-amp: pin 4 at bottom (0,-40), pin 8 at top (0,+40)
        wires.append((gnd, [(p4_x, p4_y), (p4_x, p4_y - 10.0)]))
        flags.append((gnd, (p4_x, p4_y - 10.0), "down"))
        wires.append((vcc, [(p8_x, p8_y), (p8_x, p8_y + 10.0)]))
        flags.append((vcc, (p8_x, p8_y + 10.0), "up"))
    else:
        wires.append((gnd, [(p4_x, p4_y), (p4_x - 15.0, p4_y), (p4_x - 15.0, p4_y - 15.0)]))
        flags.append((gnd, (p4_x - 15.0, p4_y - 15.0), "down"))
        wires.append((vcc, [(p8_x, p8_y), (p8_x + 15.0, p8_y), (p8_x + 15.0, p8_y + 15.0)]))
        flags.append((vcc, (p8_x + 15.0, p8_y + 15.0), "up"))
    for cv in t["c_vcc"]:
        vx, vy = term(cv, vcc)
        wires.append((vcc, [(vx, vy), (vx, vy + 15.0)]))
        flags.append((vcc, (vx, vy + 15.0), "up"))
        gx, gy = term(cv, gnd)
        wires.append((gnd, [(gx, gy), (gx, gy - 15.0)]))
        flags.append((gnd, (gx, gy - 15.0), "down"))

    # Unity-gain follower: U.1 (1OUT) tied to U.2 (1IN-) -> R_out -> C_out -> ADC OPC
    if is_triangle:
        # Loop feedback cleanly OVER VCC flag (y = p8_y + 45) so zero pin/flag crossings!
        fb_top = p8_y + 45.0
        fb_lx = p2_x - 10.0
        fb_rx = p1_x + 15.0
        wires.append((out1, [(p2_x, p2_y), (fb_lx, p2_y), (fb_lx, fb_top), (fb_rx, fb_top), (fb_rx, p1_y), (p1_x, p1_y)]))
        if t["r_out"]:
            ro_lx, ro_y = term(t["r_out"], out1)
            ro_rx, _ = term(t["r_out"], adc_net)
            wires.append((out1, [(fb_rx, p1_y), (ro_lx, ro_y)]))
            end_x = max([ro_rx + 25.0, *(term(co, adc_net)[0] + 20.0 for co in t["c_out"])])
            wires.append((adc_net, [(ro_rx, ro_y), (end_x, ro_y)]))
            for co in t["c_out"]:
                cx, cy = term(co, adc_net)
                wires.append((adc_net, [(cx, cy), (cx, ro_y)]))
                gx, gy = term(co, gnd)
                wires.append((gnd, [(gx, gy), (gx, gy - 15.0)]))
                flags.append((gnd, (gx, gy - 15.0), "down"))
            ports.append((adc_net, (end_x, ro_y), "OUT", 1))
        else:
            wires.append((out1, [(fb_rx, p1_y), (fb_rx + 35.0, p1_y)]))
            ports.append((out1, (fb_rx + 35.0, p1_y), "OUT", 1))
    else:
        tie_x = min(p1_x, p2_x) - 10.0
        wires.append((out1, [(p2_x, p2_y), (tie_x, p2_y), (tie_x, p1_y), (p1_x, p1_y)]))
        bot_y = min(p1_y, p4_y) - 35.0
        if t["r_out"]:
            ro_lx, ro_y = term(t["r_out"], out1)
            ro_rx, _ = term(t["r_out"], adc_net)
            wires.append((out1, [(tie_x, p1_y), (tie_x, bot_y), (ro_lx - 15.0, bot_y), (ro_lx - 15.0, ro_y), (ro_lx, ro_y)]))
            end_x = max([ro_rx + 25.0, *(term(co, adc_net)[0] + 20.0 for co in t["c_out"])])
            wires.append((adc_net, [(ro_rx, ro_y), (end_x, ro_y)]))
            for co in t["c_out"]:
                cx, cy = term(co, adc_net)
                wires.append((adc_net, [(cx, cy), (cx, ro_y)]))
                gx, gy = term(co, gnd)
                wires.append((gnd, [(gx, gy), (gx, gy - 15.0)]))
                flags.append((gnd, (gx, gy - 15.0), "down"))
            ports.append((adc_net, (end_x, ro_y), "OUT", 1))
        else:
            wires.append((out1, [(tie_x, p1_y), (tie_x, bot_y), (tie_x + 90.0, bot_y)]))
            ports.append((out1, (tie_x + 90.0, bot_y), "OUT", 1))

    # Unused channel 2 (pins 5, 6, 7) on either u_sec (2-unit SYS_LIB) or u_ref (1-unit offline)
    ch2_ref = u_sec if u_sec else u_ref
    if ch2_ref in points:
        if "5" in points[ch2_ref] and _is_gnd(points[ch2_ref]["5"]["net"]):
            p5_x, p5_y = tip(ch2_ref, "5")
            side5 = -1.0 if p5_x < points[ch2_ref]["5"]["cx"] else 1.0
            wires.append((gnd, [(p5_x, p5_y), (p5_x + side5 * 15.0, p5_y), (p5_x + side5 * 15.0, p5_y - 15.0)]))
            flags.append((gnd, (p5_x + side5 * 15.0, p5_y - 15.0), "down"))
        if "6" in points[ch2_ref] and "7" in points[ch2_ref]:
            n6, n7 = points[ch2_ref]["6"]["net"], points[ch2_ref]["7"]["net"]
            if _is_conn(n6) and n6 == n7:
                p6_x, p6_y = tip(ch2_ref, "6")
                p7_x, p7_y = tip(ch2_ref, "7")
                if p7_x > p6_x + 20.0:
                    # Triangle unit 2: loop 6 (IN2-) cleanly OVER body to 7 (OUT2)!
                    over_y = max(p6_y, p7_y) + 25.0
                    wires.append((n6, [(p6_x, p6_y), (p6_x - 10.0, p6_y), (p6_x - 10.0, over_y), (p7_x + 10.0, over_y), (p7_x + 10.0, p7_y), (p7_x, p7_y)]))
                else:
                    wires.append((n6, [(p6_x, p6_y), (p6_x + 10.0, p6_y), (p6_x + 10.0, p7_y), (p7_x, p7_y)]))
    return wires, flags, ports


# ---------------------------------------------------------------------------
# Atomic Renderer #13: I2C FRAM / EEPROM (`FM24CL64B` / `MB85RC16` / `AT24Cxx`)
# Exact Carbon Page 2 `FRAM存储(FM24CL64B)` layout!
# ---------------------------------------------------------------------------
I2C_MEM_MPN_RE = re.compile(r"(?:FM24|MB85RC|AT24C|24LC|24AA|BL24C|CAT24C|M24C)", re.I)


def _between(rows: dict[str, dict[str, str]], prefixes: tuple[str, ...], net_a: str, net_b: str) -> list[str]:
    target = {net_a.upper(), net_b.upper()}
    return [r for r, p in rows.items() if _ref_prefix(r) in prefixes and set(p.values()) == target]


def _detect_i2c_memory(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    ics = [ref for ref, p in parts.items() if p["ref_prefix"] == "U" and I2C_MEM_MPN_RE.search(p.get("mpn") or "")]
    if len(ics) != 1 or len(parts) > 8:
        return None
    u_ref = ics[0]
    upins = {str(k): str(v).strip().upper() for k, v in parts[u_ref]["pins"].items()}
    if not {"1", "2", "3", "4", "5", "6", "7", "8"} <= set(upins):
        return None
    sda, scl, wp, vdd, vss = upins["5"], upins["6"], upins["7"], upins["8"], upins["4"]
    if not (_is_pwr(vdd) and _is_gnd(vss) and _is_conn(sda) and _is_conn(scl)):
        return None

    rows = _two_pin_rows(parts)
    c_vdd = _between(rows, ("C",), vdd, vss)
    r_scl = _between(rows, ("R",), vdd, scl)
    r_sda = _between(rows, ("R",), vdd, sda)
    r_wp = [r for r in rows if r.startswith("R") and _is_conn(wp) and not _is_gnd(wp) and not _is_pwr(wp) and wp in rows[r].values()]
    covered = {u_ref, *c_vdd, *r_scl, *r_sda, *r_wp}
    if covered != set(parts.keys()):
        return None

    placed: dict[str, tuple[float, float, int]] = {u_ref: (-60.0, 0.0, 0)}
    for i, cv in enumerate(c_vdd):
        _put_2p(placed, rows, cv, 30.0 + i * 40.0, 80.0, vdd)
    if r_wp:
        _put_2p(placed, rows, r_wp[0], 30.0, -70.0, wp)
    if r_scl:
        _put_2p(placed, rows, r_scl[0], 100.0, 60.0, vdd)
    if r_sda:
        _put_2p(placed, rows, r_sda[0], 150.0, 60.0, vdd)

    topo = {
        "kind": "i2c_memory",
        "ref": u_ref,
        "sda": sda, "scl": scl, "wp": wp, "vdd": vdd, "vss": vss,
        "c_vdd": c_vdd, "r_scl": r_scl, "r_sda": r_sda, "r_wp": r_wp,
        # Clean non-crossing pin ordering: Left=(VSS, A2, A1, A0), Right=(WP, SDA, SCL, VDD)
        "symbol_pin_columns": {u_ref: {"L": ("4", "3", "2", "1"), "R": ("7", "5", "6", "8"), "pitch": 20}},
    }
    return placed, topo


def _wire_i2c_memory(t: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    wires, flags, ports = [], [], []
    u_ref = t["ref"]
    sda, scl, wp, vdd, vss = t["sda"], t["scl"], t["wp"], t["vdd"], t["vss"]

    def tip(peer: str, pin: str) -> tuple[float, float]:
        return points[peer][pin]["x"], points[peer][pin]["y"]

    def term(peer: str, net: str) -> tuple[float, float]:
        p = next(k for k, v in points[peer].items() if v["net"].upper() == net.upper())
        return tip(peer, p)

    # Left side: A0/A1/A2/VSS (pins 1..4) — tie all GND pins to shared vertical rail -> GND flag
    left_gnds = []
    for pno in ("1", "2", "3", "4"):
        info = points[u_ref][pno]
        net = info["net"]
        px, py = info["x"], info["y"]
        if _is_gnd(net):
            left_gnds.append((px, py))
        elif _is_pwr(net):
            wires.append((net, [(px, py), (px - 15.0, py), (px - 15.0, py + 15.0)]))
            flags.append((net, (px - 15.0, py + 15.0), "up"))
        elif _is_conn(net):
            wires.append((net, [(px, py), (px - 20.0, py)]))
            ports.append((net, (px - 20.0, py), "IN", -1))
    if left_gnds:
        gx_bus = min(x for x, _ in left_gnds) - 15.0
        min_gy = min(y for _, y in left_gnds)
        max_gy = max(y for _, y in left_gnds)
        for px, py in left_gnds:
            wires.append((vss, [(px, py), (gx_bus, py)]))
        if max_gy > min_gy:
            wires.append((vss, [(gx_bus, min_gy), (gx_bus, max_gy)]))
        wires.append((vss, [(gx_bus, min_gy), (gx_bus, min_gy - 20.0)]))
        flags.append((vss, (gx_bus, min_gy - 20.0), "down"))

    # Pin 8 (VDD) -> UP + decoupling caps
    p8_x, p8_y = tip(u_ref, "8")
    if t["c_vdd"]:
        c0_tx, c0_ty = term(t["c_vdd"][0], vdd)
        wires.append((vdd, [(p8_x, p8_y), (p8_x + 15.0, p8_y), (p8_x + 15.0, c0_ty), (c0_tx, c0_ty)]))
        for cv in t["c_vdd"]:
            vx, vy = term(cv, vdd)
            wires.append((vdd, [(vx, vy), (vx, vy + 15.0)]))
            flags.append((vdd, (vx, vy + 15.0), "up"))
            gx, gy = term(cv, vss)
            wires.append((vss, [(gx, gy), (gx, gy - 15.0)]))
            flags.append((vss, (gx, gy - 15.0), "down"))
    else:
        wires.append((vdd, [(p8_x, p8_y), (p8_x + 15.0, p8_y), (p8_x + 15.0, p8_y + 15.0)]))
        flags.append((vdd, (p8_x + 15.0, p8_y + 15.0), "up"))

    # Pin 7 (WP) -> pull-down/up resistor or direct GND/VDD
    p7_x, p7_y = tip(u_ref, "7")
    if t["r_wp"]:
        rw = t["r_wp"][0]
        r_tx, r_ty = term(rw, wp)
        other = next(v["net"] for v in points[rw].values() if v["net"].upper() != wp)
        r_bx, r_by = term(rw, other)
        wires.append((wp, [(p7_x, p7_y), (r_tx, p7_y), (r_tx, r_ty)]))
        if _is_gnd(other):
            wires.append((other, [(r_bx, r_by), (r_bx, r_by - 15.0)]))
            flags.append((other, (r_bx, r_by - 15.0), "down"))
        elif _is_pwr(other):
            wires.append((other, [(r_bx, r_by), (r_bx, r_by + 15.0)]))
            flags.append((other, (r_bx, r_by + 15.0), "up"))
    elif _is_gnd(wp):
        p6_y_chk = tip(u_ref, "6")[1]
        p5_y_chk = tip(u_ref, "5")[1]
        if p7_y > max(p5_y_chk, p6_y_chk) and t["c_vdd"]:
            # Real SOIC-8 (MB85RC16): pin 7 (WP) sits ABOVE SCL/SDA -> tie straight into C_vdd's GND!
            cg_x, cg_y = term(t["c_vdd"][0], vss)
            wires.append((wp, [(p7_x, p7_y), (cg_x, p7_y), (cg_x, cg_y)]))
        elif p7_y > max(p5_y_chk, p6_y_chk):
            wires.append((wp, [(p7_x, p7_y), (p7_x + 30.0, p7_y), (p7_x + 30.0, p7_y + 25.0), (p7_x + 45.0, p7_y + 25.0), (p7_x + 45.0, p7_y + 20.0)]))
            flags.append((wp, (p7_x + 45.0, p7_y + 20.0), "down"))
        else:
            wires.append((wp, [(p7_x, p7_y), (p7_x + 15.0, p7_y), (p7_x + 15.0, p7_y - 15.0)]))
            flags.append((wp, (p7_x + 15.0, p7_y - 15.0), "down"))
    elif _is_pwr(wp):
        wires.append((wp, [(p7_x, p7_y), (p7_x + 15.0, p7_y), (p7_x + 15.0, p7_y + 15.0)]))
        flags.append((wp, (p7_x + 15.0, p7_y + 15.0), "up"))

    # Pin 6 (SCL) & Pin 5 (SDA) -> straight horizontal right to pull-ups + Off-Page Connectors
    p6_x, p6_y = tip(u_ref, "6")
    p5_x, p5_y = tip(u_ref, "5")
    out_x = max([p6_x + 40.0, *(term(r, scl)[0] + 35.0 for r in t["r_scl"]), *(term(r, sda)[0] + 35.0 for r in t["r_sda"])])
    wires.append((scl, [(p6_x, p6_y), (out_x, p6_y)]))
    ports.append((scl, (out_x, p6_y), "BI", 1))
    for r in t["r_scl"]:
        rx, ry = term(r, scl)
        wires.append((scl, [(rx, ry), (rx, p6_y)]))
        vx, vy = term(r, vdd)
        wires.append((vdd, [(vx, vy), (vx, vy + 15.0)]))
        flags.append((vdd, (vx, vy + 15.0), "up"))

    wires.append((sda, [(p5_x, p5_y), (out_x, p5_y)]))
    ports.append((sda, (out_x, p5_y), "BI", 1))
    for r in t["r_sda"]:
        rx, ry = term(r, sda)
        wires.append((sda, [(rx, ry), (rx, p5_y)]))
        vx, vy = term(r, vdd)
        wires.append((vdd, [(vx, vy), (vx, vy + 15.0)]))
        flags.append((vdd, (vx, vy + 15.0), "up"))
    return wires, flags, ports


def carbon_atomic_layout(parts: dict[str, dict[str, Any]]) -> tuple[dict[str, tuple[float, float, int]], dict[str, Any]] | None:
    """Detect and lay out atomic Carbon sub-blocks (Crystal, Decoupling Bank, Passive Bank, OpAmp Divider, I2C Memory)."""
    for detector in (_detect_crystal, _detect_decoupling_bank, _detect_opamp_divider, _detect_i2c_memory, _detect_passive_bank):
        hit = detector(parts)
        if hit is not None:
            return hit
    return None


def carbon_atomic_wires(topo: dict[str, Any], points: dict[str, dict[str, Any]]) -> tuple[list, list, list]:
    """Emit collision-free direct wires, flags, and Off-Page Connectors for atomic Carbon sub-blocks."""
    kind = topo["kind"]
    if kind == "crystal":
        return _wire_crystal(topo, points)
    if kind == "decoupling_bank":
        return _wire_decoupling_bank(topo, points)
    if kind == "passive_bank":
        return _wire_passive_bank(topo, points)
    if kind == "opamp_divider":
        return _wire_opamp_divider(topo, points)
    if kind == "i2c_memory":
        return _wire_i2c_memory(topo, points)
    raise ValueError(f"Unknown carbon atomic topology kind: {kind}")
