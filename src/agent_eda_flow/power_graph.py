"""Generalized DC Power-Path Graph & Revision/Package-Bound Semiconductor Rules (`v3.4`).

Derives physical supply voltages strictly from populated circuit topology (connectors,
regulators, feedback resistor dividers, series inductors, populated 0-ohm jumpers, and
SoC internal LDO outputs) — NEVER by guessing voltage from net names or designator names.
"""

from __future__ import annotations

import html
import re
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_GROUND_NETS = frozenset({"GND", "VSS", "AGND", "DGND", "PGND", "VSSA", "GNDA"})

ESP32_P4_PSRAM_SOURCE = "ESP32-P4 datasheet §2.6, Table 5-1/5-2"
ESP32_P4_MIPI_SOURCE = "ESP32-P4 datasheet §2.6, Table 5-2"
ESP32_P4_DCDC_SOURCE = "ESP32-P4 Hardware Design Guidelines (External DC-DC Control)"
ESP32_P4_REV_SOURCE = "ESP32-P4 datasheet v1.3 vs v3.x Pin Definitions"
ESP32_P4_SDMMC_SOURCE = "ESP32-P4 datasheet §2.3 & Hardware Design Guidelines (SDMMC Slot 0 Fixed IO MUX)"
ESP32_P4_STRAP_SOURCE = "ESP32-P4 datasheet §3.1 Strapping Pins (GPIO35/GPIO36 Boot Mode)"
ESP32_C6_SOURCE = "ESP32-C6 QFN32 datasheet & Hardware Design Guidelines"
ESP32_C6_STRAP_SOURCE = "ESP32-C6 datasheet §2.5 Strapping Pins (GPIO8/GPIO9 Joint Download Boot)"
ESP32_C6_CLOCK_SOURCE = "ESP32-C6 Hardware Design Guidelines (40 MHz Crystal XTAL_P Series Component)"
ESP32_S31_SOURCE = "ESP32-S31 QFN-80 Hardware Reference & Design Guidelines (Candis-S31 EVT1)"
ESP32_S31_PSRAM_SOURCE = "ESP32-S31 QFN-80 In-Package Octal PSRAM Supply (VDD_PSRAM_1P8 = 1.8V via VDD_LDO_1P8 Pin 35)"
ESP32_S31_CLOCK_SOURCE = "ESP32-S31 Hardware Design Guidelines (40 MHz Crystal XTAL_P Pin 79 Series Component)"

P4_SDMMC_SLOT0_ROLES: dict[str, str] = {
    "80": "D0",
    "81": "D1",
    "82": "D2",
    "83": "D3",
    "84": "CLK",
    "86": "CMD",
}

C6_QFN32_SDIO_ROLES: dict[str, str] = {
    "23": "CMD",
    "24": "CLK",
    "25": "D0",
    "26": "D1",
    "27": "D2",
    "28": "D3",
}

TF_MICROSD_PIN_ROLES: dict[str, str] = {
    "1": "D2",
    "2": "D3",
    "3": "CMD",
    "5": "CLK",
    "7": "D0",
    "8": "D1",
}


def _norm_net(value: Any) -> str:
    return str(value or "").strip().upper()


def _is_connected(net: str) -> bool:
    return net not in {"", "NC", "DNC", "N/C"}


def _norm_id(value: Any) -> str:
    return str(value or "").strip().upper()


def parse_resistance_ohms(value: Any, mpn: Any = "") -> float | None:
    """Parse resistance in Ohms from component `value` (preferred) or `mpn`."""
    for raw in (value, mpn):
        s = str(raw or "").strip()
        if not s:
            continue
        # Clean whitespace & common Unicode Ohm symbols
        su = s.replace("Ω", "R").replace("Ω", "R").replace(" ", "")
        # Pure numeric zero / 0R / 0.0R / 0ohm
        if re.fullmatch(r"0+(?:\.0+)?(?:[Rr]|[Oo][Hh][Mm][Ss]?)?", su):
            return 0.0
        # Explicit unit pattern: 100kR / 100k / 4.02k / 22K / 1M / 10mR / 470R / 100ohm
        m = re.search(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)(m|k|K|M|G)?(?:[Rr]|[Oo][Hh][Mm][Ss]?)\b", su)
        if not m:
            m = re.search(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)(m|k|K|M)\b", su)
        if m:
            num = float(m.group(1))
            unit = m.group(2) or ""
            mult = {"m": 1e-3, "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9, "": 1.0}[unit]
            return num * mult
        # Compact R/k/M decimal notation: 4k7, 2R2, 1M5, 0R0
        m2 = re.search(r"(?<![A-Za-z0-9])(\d+)(R|r|k|K|M)(\d+)(?![A-Za-z0-9])", su)
        if m2:
            num = float(f"{m2.group(1)}.{m2.group(3)}")
            mult = {"r": 1.0, "R": 1.0, "k": 1e3, "K": 1e3, "M": 1e6}[m2.group(2)]
            return num * mult
        # Uni-Royal / Yageo 4-digit EIA resistor MPN code (e.g. 0603WAF1003T5E -> 100 * 10^3)
        m3 = re.search(r"(?:0402|0603|0805|1206)[A-Z]{2,4}(\d{3})(\d)[A-Z]", su.upper())
        if m3:
            sig = int(m3.group(1))
            exp = int(m3.group(2))
            return float(sig) * (10.0 ** exp)
        # Plain numeric ohms (e.g. "44000", "22000")
        if re.fullmatch(r"\d+(?:\.\d+)?", su):
            return float(su)
    return None


def _is_resistor_part(ref: str, part: dict[str, Any], pmap: dict[str, str]) -> bool:
    if len(pmap) != 2:
        return False
    rp = str(part.get("ref_prefix") or "").upper()
    if rp == "R" or re.fullmatch(r"R\d+", ref):
        return True
    mpn_u = f"{part.get('mpn') or ''} {part.get('value') or ''}".upper()
    return bool(re.search(r"(0402WAF|0603WAF|0805WAF|1206WAF|RC0603|RC0402|Ω)", mpn_u))


def _is_inductor_part(ref: str, part: dict[str, Any], pmap: dict[str, str]) -> bool:
    if len(pmap) != 2:
        return False
    if ref.startswith("LED"):
        return False
    rp = str(part.get("ref_prefix") or "").upper()
    if rp in {"L", "FB"} or re.fullmatch(r"(?:L|FB)\d+", ref):
        return True
    mpn_u = f"{part.get('mpn') or ''} {part.get('value') or ''}".upper()
    return bool(re.search(r"(?:\b\d+(?:\.\d+)?[UNM]H\b|ZENR|ASPI|SWPA|FXL0630|CDRH|NR4018|BLM\d)", mpn_u))


def _is_dc_pass_part(ref: str, part: dict[str, Any], pmap: dict[str, str]) -> str | None:
    """Return DC pass kind ('zero_ohm' | 'fuse' | 'ferrite' | 'diode') if populated 2-pin part passes DC."""
    if len(pmap) != 2:
        return None
    if _is_resistor_part(ref, part, pmap):
        ohms = parse_resistance_ohms(part.get("value"), part.get("mpn"))
        if ohms is not None and 0.0 <= ohms <= 1.0:
            return "zero_ohm"
        return None
    rp = str(part.get("ref_prefix") or "").upper()
    mpn_u = f"{part.get('mpn') or ''} {part.get('value') or ''}".upper()
    if rp == "F" or re.fullmatch(r"F\d+", ref) or re.search(r"(BSMD|PTC|MF-?MSMF|SMD0805P|FUSE)", mpn_u):
        return "fuse"
    if rp == "FB" or re.fullmatch(r"FB\d+", ref) or re.search(r"(BLM\d|FERRITE)", mpn_u):
        return "ferrite"
    if (rp == "D" or re.fullmatch(r"D\d+", ref)) and not re.search(r"(TVS|SMBJ|SMCJ|SMAJ|PESD|ESD|USBLC|LED|KT-0603)", mpn_u):
        if re.search(r"(SS\d{2}|B5819|1N58|MBR|SCHOTTKY|1N4148|BAT54)", mpn_u):
            return "diode"
    return None


@dataclass
class RegulatorSpec:
    kind: str  # "buck_adj" | "ldo_fixed" | "ldo_adj"
    family: str
    vref: float | None = None
    fixed_v: float | None = None
    vin_pin: str = ""
    gnd_pin: str = ""
    en_pin: str = ""
    sw_pin: str = ""
    fb_pin: str = ""
    out_pins: tuple[str, ...] = ()
    source_label: str = ""


def _match_regulator_spec(part: dict[str, Any]) -> RegulatorSpec | None:
    mpn_u = f"{part.get('mpn') or ''} {part.get('value') or ''}".upper()
    # Adjustable SOT-23-5 synchronous Bucks (Vref = 0.6 V)
    if re.search(r"(SY8089|SY8088|TLV62569|TLV62568|MP1605|MP2155|RY9121|MT3410|RT8059)", mpn_u):
        fam = re.search(r"(SY8089|SY8088|TLV62569|TLV62568|MP1605|MP2155|RY9121|MT3410|RT8059)", mpn_u).group(1)
        return RegulatorSpec(
            kind="buck_adj",
            family=fam,
            vref=0.6,
            en_pin="1",
            gnd_pin="2",
            sw_pin="3",
            vin_pin="4",
            fb_pin="5",
            source_label=f"{fam} FB",
        )
    if re.search(r"(TPS54360|TPS54331|TPS54202|TPS54302)", mpn_u):
        fam = re.search(r"(TPS54360|TPS54331|TPS54202|TPS54302)", mpn_u).group(1)
        if fam in {"TPS54202", "TPS54302"}:
            return RegulatorSpec(
                kind="buck_adj", family=fam, vref=0.596, gnd_pin="1", sw_pin="2", vin_pin="3", fb_pin="4", en_pin="5", source_label=f"{fam} FB",
            )
        return RegulatorSpec(
            kind="buck_adj", family=fam, vref=0.8, vin_pin="2", en_pin="3", fb_pin="5", gnd_pin="7", sw_pin="8", source_label=f"{fam} FB",
        )
    if re.search(r"(MP2315|SY8303)", mpn_u):
        fam = "MP2315" if "MP2315" in mpn_u else "SY8303"
        return RegulatorSpec(
            kind="buck_adj",
            family=fam,
            vref=0.8 if fam == "MP2315" else 0.6,
            vin_pin="2",
            sw_pin="3",
            gnd_pin="4",
            fb_pin="5",
            en_pin="6",
            source_label=f"{fam} FB",
        )
    # Fixed SOT-23-5 LDOs
    m_sot5 = re.search(r"(TLV743|ME6211C|ME6217C|RT9080-?|AP2112K-?|XC6206P)(\d{2}|1\.8|2\.5|3\.3|1\.2)", mpn_u)
    if m_sot5:
        code = m_sot5.group(2)
        vmap = {"12": 1.2, "1.2": 1.2, "18": 1.8, "1.8": 1.8, "25": 2.5, "2.5": 2.5, "28": 2.8, "30": 3.0, "33": 3.3, "3.3": 3.3}
        fv = vmap.get(code)
        if fv is not None:
            return RegulatorSpec(
                kind="ldo_fixed",
                family=m_sot5.group(1).rstrip("-"),
                fixed_v=fv,
                vin_pin="1",
                gnd_pin="2",
                en_pin="3",
                out_pins=("5",),
                source_label=f"{m_sot5.group(1).rstrip('-')}{code} fixed LDO",
            )
    # Fixed 3-pin/4-pin SOT-223 LDOs (AMS1117 / TLV1117 / AP2114H)
    m_1117 = re.search(r"(AMS1117|TLV1117|LM1117|AP2114H)[-_]?(1\.2|1\.8|2\.5|3\.3|5\.0|33|18|25|50)\b", mpn_u)
    if m_1117:
        code = m_1117.group(2)
        vmap = {"1.2": 1.2, "1.8": 1.8, "18": 1.8, "2.5": 2.5, "25": 2.5, "3.3": 3.3, "33": 3.3, "5.0": 5.0, "50": 5.0}
        fv = vmap.get(code)
        if fv is not None:
            return RegulatorSpec(
                kind="ldo_fixed",
                family=m_1117.group(1),
                fixed_v=fv,
                gnd_pin="1",
                out_pins=("2", "4"),
                vin_pin="3",
                source_label=f"{m_1117.group(1)}-{fv}V fixed LDO",
            )
    if "MIC29302" in mpn_u:
        return RegulatorSpec(
            kind="ldo_adj", family="MIC29302", vref=1.24, en_pin="1", vin_pin="2", gnd_pin="3", out_pins=("4",), fb_pin="5", source_label="MIC29302 ADJ",
        )
    return None


@dataclass
class RailSolution:
    net: str
    nominal_v: float | None
    kind: str  # "calculated" | "fixed" | "connector" | "internal_ldo" | "unproven"
    source_label: str
    contributors: list[str] = field(default_factory=list)
    path: list[str] = field(default_factory=list)
    reg_ref: str = ""
    reason: str = ""


@dataclass
class BuckAnalysis:
    reg_ref: str
    reg_mpn: str
    spec: RegulatorSpec
    vin_net: str
    en_net: str
    sw_net: str
    fb_net: str
    gnd_net: str
    inductor_ref: str | None
    inductor_sw_pin: str
    inductor_out_pin: str
    vout_net: str
    r_top_ref: str | None
    r_top_ohms: float | None
    r_bot_ref: str | None
    r_bot_ohms: float | None
    nominal_v: float | None
    dnp: bool


def _extract_pmos_sd_nets(ref: str, part: dict[str, Any], pmap: dict[str, str]) -> tuple[str, str, str, str] | None:
    """Detect reverse-polarity / ideal-diode P-MOSFET (e.g. AO4407A, SI2301, AO3401) connecting two power rails."""
    rp = str(part.get("ref_prefix") or "").upper()
    if not (rp == "Q" or re.fullmatch(r"Q\d+", ref)):
        return None
    mpn_u = f"{part.get('mpn') or ''} {part.get('value') or ''}".upper()
    is_known_pmos = bool(
        re.search(
            r"(AO4407|AO4409|AO4435|AO3401|AO3407|SI2301|SI2305|SI2307|FDS4435|DMG2305|APM4953|IRF9540|IRF4905|SQJ4|PMOS|P[-_]?MOS|IDEAL[-_ ]?DIODE)",
            mpn_u,
        )
    )
    # 8-pin SOIC-8 power MOSFET (pins 1-3 = Source, pin 4 = Gate, pins 5-8 = Drain)
    if len(pmap) == 8 and all(str(k) in pmap for k in ("1", "2", "3", "4", "5", "6", "7", "8")):
        s_nets = {pmap[k] for k in ("1", "2", "3") if _is_connected(pmap.get(k, ""))}
        d_nets = {pmap[k] for k in ("5", "6", "7", "8") if _is_connected(pmap.get(k, ""))}
        if len(s_nets) == 1 and len(d_nets) == 1:
            sn, dn = next(iter(s_nets)), next(iter(d_nets))
            if sn != dn and (is_known_pmos or (sn not in DEFAULT_GROUND_NETS and dn not in DEFAULT_GROUND_NETS)):
                return ("1", sn, "5", dn)
    # 3-pin SOT-23 / TO-252 P-MOSFET (if known P-MOS MPN: pin 1 = G, pin 2 = S, pin 3 = D)
    if is_known_pmos and len(pmap) == 3 and all(k in pmap for k in ("1", "2", "3")):
        sn, dn = pmap.get("2", ""), pmap.get("3", "")
        if _is_connected(sn) and _is_connected(dn) and sn != dn and sn not in DEFAULT_GROUND_NETS and dn not in DEFAULT_GROUND_NETS:
            return ("2", sn, "3", dn)
    return None


def _build_zero_ohm_graph(
    parts: dict[str, dict[str, Any]],
    pins: dict[str, dict[str, str]],
    *,
    include_fuses_diodes: bool = False,
) -> dict[str, list[tuple[str, str, str, str, str]]]:
    """Return adjacency map: net -> [(peer_net, part_ref, pin_from, pin_to, kind)]."""
    adj: dict[str, list[tuple[str, str, str, str, str]]] = {}
    for ref in sorted(parts):
        part = parts[ref]
        if part.get("dnp"):
            continue
        pmap = pins.get(ref, {})
        if include_fuses_diodes:
            pmos_sd = _extract_pmos_sd_nets(ref, part, pmap)
            if pmos_sd is not None:
                p_s, n_s, p_d, n_d = pmos_sd
                adj.setdefault(n_s, []).append((n_d, ref, p_s, p_d, "pmos_rpp"))
                adj.setdefault(n_d, []).append((n_s, ref, p_d, p_s, "pmos_rpp"))
                continue
        kind = _is_dc_pass_part(ref, part, pmap)
        if kind is None:
            continue
        if not include_fuses_diodes and kind not in {"zero_ohm", "ferrite"}:
            continue
        pitems = sorted(pmap.items())
        if len(pitems) != 2:
            continue
        (p1, n1), (p2, n2) = pitems
        if not (_is_connected(n1) and _is_connected(n2)) or n1 == n2:
            continue
        adj.setdefault(n1, []).append((n2, ref, p1, p2, kind))
        adj.setdefault(n2, []).append((n1, ref, p2, p1, kind))
    return adj


def _dc_cluster_with_paths(
    start_net: str,
    adj: dict[str, list[tuple[str, str, str, str, str]]],
    gnd_nets: set[str],
) -> dict[str, tuple[list[str], list[str]]]:
    """BFS from `start_net` across DC-short links -> {net: (extra_contributors, extra_path_nodes)}."""
    visited: dict[str, tuple[list[str], list[str]]] = {start_net: ([], [])}
    q: deque[str] = deque([start_net])
    while q:
        cur = q.popleft()
        cur_c, cur_p = visited[cur]
        for nxt, pref, p_in, p_out, _kind in adj.get(cur, []):
            if nxt in visited or nxt in gnd_nets:
                continue
            visited[nxt] = (cur_c + [pref], cur_p + [f"{pref}.{p_in}", f"{pref}.{p_out}"])
            q.append(nxt)
    return visited


def solve_dc_power_graph(
    parts: dict[str, dict[str, Any]],
    pins: dict[str, dict[str, str]],
) -> dict[str, Any]:
    """Solve DC supply voltages across all populated regulators, dividers, jumpers, and internal LDOs."""
    # 1. Identify ground nets dynamically (standard names + regulator GND pins)
    gnd_nets: set[str] = set(DEFAULT_GROUND_NETS)
    reg_entries: list[tuple[str, dict[str, Any], RegulatorSpec]] = []
    for ref in sorted(parts):
        part = parts[ref]
        spec = _match_regulator_spec(part)
        if spec is not None:
            reg_entries.append((ref, part, spec))
            g_net = pins.get(ref, {}).get(spec.gnd_pin, "")
            if _is_connected(g_net):
                gnd_nets.add(g_net)

    adj_zero = _build_zero_ohm_graph(parts, pins, include_fuses_diodes=False)
    adj_supply = _build_zero_ohm_graph(parts, pins, include_fuses_diodes=True)

    # 2. Pre-analyze all Buck regulators (including DNP ones so we know which rails belong to a DNP Buck!)
    buck_analyses: dict[str, BuckAnalysis] = {}
    dnp_reg_output_nets: set[str] = set()
    all_reg_output_nets: set[str] = set()

    # Build net -> inductors lookup (populated only)
    inductors_by_net: dict[str, list[tuple[str, str, str, str]]] = {}
    for ref in sorted(parts):
        part = parts[ref]
        if part.get("dnp"):
            continue
        pmap = pins.get(ref, {})
        if _is_inductor_part(ref, part, pmap):
            (p1, n1), (p2, n2) = sorted(pmap.items())
            if _is_connected(n1) and _is_connected(n2) and n1 != n2:
                inductors_by_net.setdefault(n1, []).append((ref, p1, p2, n2))
                inductors_by_net.setdefault(n2, []).append((ref, p2, p1, n1))

    # Build populated resistor list (> 100 ohm) for FB dividers
    divider_resistors: list[tuple[str, str, str, float]] = []
    for ref in sorted(parts):
        part = parts[ref]
        if part.get("dnp"):
            continue
        pmap = pins.get(ref, {})
        if not _is_resistor_part(ref, part, pmap):
            continue
        ohms = parse_resistance_ohms(part.get("value"), part.get("mpn"))
        if ohms is None or ohms < 100.0:
            continue
        (p1, n1), (p2, n2) = sorted(pmap.items())
        if _is_connected(n1) and _is_connected(n2) and n1 != n2:
            divider_resistors.append((ref, n1, n2, ohms))

    for ref, part, spec in reg_entries:
        pmap = pins.get(ref, {})
        if spec.kind == "buck_adj":
            sw_net = pmap.get(spec.sw_pin, "")
            fb_net = pmap.get(spec.fb_pin, "")
            vin_net = pmap.get(spec.vin_pin, "")
            en_net = pmap.get(spec.en_pin, "")
            g_net = pmap.get(spec.gnd_pin, "")
            l_ref: str | None = None
            l_in = l_out = vout_net = ""
            if _is_connected(sw_net):
                for cand_l, pin_sw, pin_out, net_out in inductors_by_net.get(sw_net, []):
                    if net_out not in gnd_nets:
                        l_ref, l_in, l_out, vout_net = cand_l, pin_sw, pin_out, net_out
                        break
            if vout_net:
                all_reg_output_nets.add(vout_net)
                if part.get("dnp"):
                    dnp_reg_output_nets.add(vout_net)
            r_top_ref = r_bot_ref = None
            r_top_ohms = r_bot_ohms = None
            nom_v: float | None = None
            if not part.get("dnp") and vout_net and _is_connected(fb_net):
                vout_cluster = set(_dc_cluster_with_paths(vout_net, adj_zero, gnd_nets).keys())
                fb_cluster = set(_dc_cluster_with_paths(fb_net, adj_zero, gnd_nets).keys())
                for rref, n1, n2, ohms in divider_resistors:
                    if (n1 in vout_cluster and n2 in fb_cluster) or (n2 in vout_cluster and n1 in fb_cluster):
                        if r_top_ref is None:
                            r_top_ref, r_top_ohms = rref, ohms
                    elif (n1 in fb_cluster and n2 in gnd_nets) or (n2 in fb_cluster and n1 in gnd_nets):
                        if r_bot_ref is None:
                            r_bot_ref, r_bot_ohms = rref, ohms
                if r_top_ohms is not None and r_bot_ohms is not None and r_bot_ohms > 0.0 and spec.vref is not None:
                    nom_v = spec.vref * (1.0 + r_top_ohms / r_bot_ohms)
            buck_analyses[ref] = BuckAnalysis(
                reg_ref=ref,
                reg_mpn=str(part.get("mpn") or ""),
                spec=spec,
                vin_net=vin_net,
                en_net=en_net,
                sw_net=sw_net,
                fb_net=fb_net,
                gnd_net=g_net,
                inductor_ref=l_ref,
                inductor_sw_pin=l_in,
                inductor_out_pin=l_out,
                vout_net=vout_net,
                r_top_ref=r_top_ref,
                r_top_ohms=r_top_ohms,
                r_bot_ref=r_bot_ref,
                r_bot_ohms=r_bot_ohms,
                nominal_v=nom_v,
                dnp=bool(part.get("dnp")),
            )
        elif spec.kind in {"ldo_fixed", "ldo_adj"}:
            for op in spec.out_pins:
                onet = pmap.get(op, "")
                if _is_connected(onet) and onet not in gnd_nets:
                    all_reg_output_nets.add(onet)
                    if part.get("dnp"):
                        dnp_reg_output_nets.add(onet)

    # 3. Seed root connector voltage sources (USB Type-C / DC power entries)
    rails: dict[str, RailSolution] = {}

    def _register_rail(sol: RailSolution, propagate_fuses: bool = False) -> bool:
        """Register `sol` on `sol.net` and propagate across populated zero-ohm / DC-pass links."""
        changed = False
        adj_use = adj_supply if propagate_fuses else adj_zero
        cluster = _dc_cluster_with_paths(sol.net, adj_use, gnd_nets)
        for tgt_net, (extra_c, extra_p) in cluster.items():
            if tgt_net in gnd_nets:
                continue
            cand = RailSolution(
                net=tgt_net,
                nominal_v=sol.nominal_v,
                kind=sol.kind,
                source_label=sol.source_label,
                contributors=list(dict.fromkeys(sol.contributors + extra_c)),
                path=list(sol.path) + list(extra_p),
                reg_ref=sol.reg_ref,
                reason=sol.reason,
            )
            prev = rails.get(tgt_net)
            # Prefer proven numeric sources over unproven, and calculated regulator sources over connector seeds
            if prev is None or (prev.nominal_v is None and cand.nominal_v is not None):
                rails[tgt_net] = cand
                changed = True
            elif prev.kind == "connector" and cand.kind in {"calculated", "fixed", "internal_ldo"} and cand.nominal_v is not None:
                rails[tgt_net] = cand
                changed = True
        return changed

    _dc_rail_v_re = re.compile(
        r"(?:^|_)(?:VIN|VBUS|VM|VDD|VCC|VPP|PWR|DC_?IN|BAT|VBAT|VSYS)(?:[A-Z0-9_]*?)_?(\d+(?:[V_.]\d+)?)V(?:_|$)|(?:^|_)(\d+)V_(?:IN|RAW|PWR|BUS|DC|SUPPLY|MAIN)(?:_|$)",
        re.IGNORECASE,
    )
    for ref in sorted(parts):
        part = parts[ref]
        if part.get("dnp"):
            continue
        mpn_u = f"{part.get('mpn') or ''} {part.get('value') or ''}".upper()
        pmap = pins.get(ref, {})
        if re.search(r"(TYPE[-_]?C|USB[-_]?C|MICRO[-_]?USB)", mpn_u):
            for pnum in ("A4B9", "B4A9", "A4", "B4", "A9", "B9", "VBUS"):
                vnet = pmap.get(pnum, "")
                if _is_connected(vnet) and vnet not in gnd_nets:
                    _register_rail(
                        RailSolution(
                            net=vnet,
                            nominal_v=5.0,
                            kind="connector",
                            source_label=f"USB VBUS ({ref})",
                            contributors=[ref],
                            path=[f"{ref}.{pnum}"],
                            reg_ref=ref,
                        ),
                        propagate_fuses=True,
                    )
        elif re.match(r"^(?:CN|J|TB|P|PWR)\d*$", ref, re.IGNORECASE) or re.search(
            r"(XT30|XT60|BARREL|DC[-_]?JACK|KF301|KF128|TERMINAL|POWER[-_ ]?IN)", mpn_u
        ):
            # Seed DC input power connectors whose net explicitly names its input voltage (e.g. VIN_24V_RAW, VIN_12V)
            for pnum, vnet in sorted(pmap.items()):
                if not _is_connected(vnet) or vnet in gnd_nets or vnet in all_reg_output_nets:
                    continue
                mv = _dc_rail_v_re.search(vnet)
                if not mv:
                    continue
                raw_v = (mv.group(1) or mv.group(2) or "").upper().replace("V", ".").replace("_", ".")
                try:
                    nom_v_in = float(raw_v)
                except ValueError:
                    continue
                if 1.0 <= nom_v_in <= 100.0:
                    _register_rail(
                        RailSolution(
                            net=vnet,
                            nominal_v=nom_v_in,
                            kind="connector",
                            source_label=f"DC Power Input ({ref})",
                            contributors=[ref],
                            path=[f"{ref}.{pnum}"],
                            reg_ref=ref,
                        ),
                        propagate_fuses=True,
                    )

    # 4. Iterative fixed-point propagation through Buck regulators, LDOs, and SoC internal LDOs
    def _vin_is_energized(vin_net: str) -> bool:
        if not _is_connected(vin_net) or vin_net in gnd_nets:
            return False
        sol = rails.get(vin_net)
        if sol is not None and sol.nominal_v is not None and sol.nominal_v > 0.5:
            return True
        # Allow standalone top-level regulator whose VIN is NOT the output of any other (populated or DNP) regulator!
        vin_dc = set(_dc_cluster_with_paths(vin_net, adj_supply, gnd_nets).keys())
        if vin_dc & all_reg_output_nets:
            return False
        return True

    for _iter in range(8):
        progressed = False
        # 4a. Populated Buck regulators
        for ref, ba in sorted(buck_analyses.items()):
            if ba.dnp or not ba.vout_net or not ba.inductor_ref:
                continue
            if not _vin_is_energized(ba.vin_net):
                continue
            if ba.nominal_v is not None:
                sol = RailSolution(
                    net=ba.vout_net,
                    nominal_v=ba.nominal_v,
                    kind="calculated",
                    source_label=ba.spec.source_label,
                    contributors=[c for c in (ref, ba.inductor_ref, ba.r_top_ref, ba.r_bot_ref) if c],
                    path=[f"{ref}.{ba.spec.sw_pin}", f"{ba.inductor_ref}.{ba.inductor_sw_pin}", f"{ba.inductor_ref}.{ba.inductor_out_pin}"],
                    reg_ref=ref,
                )
                if _register_rail(sol, propagate_fuses=False):
                    progressed = True
            else:
                sol = RailSolution(
                    net=ba.vout_net,
                    nominal_v=None,
                    kind="unproven",
                    source_label=ba.spec.source_label,
                    contributors=[c for c in (ref, ba.inductor_ref, ba.r_top_ref, ba.r_bot_ref) if c],
                    path=[f"{ref}.{ba.spec.sw_pin}", f"{ba.inductor_ref}.{ba.inductor_sw_pin}", f"{ba.inductor_ref}.{ba.inductor_out_pin}"],
                    reg_ref=ref,
                    reason="Incomplete or DNP feedback resistor divider",
                )
                if _register_rail(sol, propagate_fuses=False):
                    progressed = True

        # 4b. Populated Fixed / Adjustable LDOs
        for ref, part, spec in reg_entries:
            if part.get("dnp") or spec.kind not in {"ldo_fixed", "ldo_adj"}:
                continue
            pmap = pins.get(ref, {})
            vin_net = pmap.get(spec.vin_pin, "")
            if not _vin_is_energized(vin_net):
                continue
            out_pin = next((op for op in spec.out_pins if _is_connected(pmap.get(op, ""))), "")
            out_net = pmap.get(out_pin, "") if out_pin else ""
            if not out_net or out_net in gnd_nets:
                continue
            if spec.kind == "ldo_fixed" and spec.fixed_v is not None:
                sol = RailSolution(
                    net=out_net,
                    nominal_v=spec.fixed_v,
                    kind="fixed",
                    source_label=spec.source_label,
                    contributors=[ref],
                    path=[f"{ref}.{out_pin}"],
                    reg_ref=ref,
                )
                if _register_rail(sol, propagate_fuses=False):
                    progressed = True
            elif spec.kind == "ldo_adj" and spec.vref is not None:
                fb_net = pmap.get(spec.fb_pin, "")
                out_cl = set(_dc_cluster_with_paths(out_net, adj_zero, gnd_nets).keys())
                fb_cl = set(_dc_cluster_with_paths(fb_net, adj_zero, gnd_nets).keys()) if _is_connected(fb_net) else set()
                rt_r = rb_r = None
                rt_o = rb_o = None
                for rref, n1, n2, ohms in divider_resistors:
                    if (n1 in out_cl and n2 in fb_cl) or (n2 in out_cl and n1 in fb_cl):
                        rt_r, rt_o = rref, ohms
                    elif (n1 in fb_cl and n2 in gnd_nets) or (n2 in fb_cl and n1 in gnd_nets):
                        rb_r, rb_o = rref, ohms
                if rt_o is not None and rb_o is not None and rb_o > 0.0:
                    nom_v = spec.vref * (1.0 + rt_o / rb_o)
                    sol = RailSolution(
                        net=out_net,
                        nominal_v=nom_v,
                        kind="calculated",
                        source_label=spec.source_label,
                        contributors=[c for c in (ref, rt_r, rb_r) if c],
                        path=[f"{ref}.{out_pin}"],
                        reg_ref=ref,
                    )
                    if _register_rail(sol, propagate_fuses=False):
                        progressed = True

        # 4c. ESP32-P4 Internal LDO Outputs (Pin 72 = VO2 / VDDO_PSRAM -> nominal 1.8 V when SoC main rail energized)
        for ref in sorted(parts):
            part = parts[ref]
            if part.get("dnp"):
                continue
            mpn_u = str(part.get("mpn") or "").upper()
            if "ESP32-P4" not in mpn_u:
                continue
            pmap = pins.get(ref, {})
            vo2_net = pmap.get("72", "")
            if not _is_connected(vo2_net) or vo2_net in gnd_nets:
                continue
            # Check that at least one main 3.3V VDD pin on this P4 is energized
            p4_vdd_pins = ("9", "21", "51", "62", "75", "77", "85", "96", "101", "102")
            soc_powered = any(
                (rs := rails.get(pmap.get(vp, ""))) is not None and rs.nominal_v is not None and rs.nominal_v >= 2.5
                for vp in p4_vdd_pins
            )
            if soc_powered:
                sol = RailSolution(
                    net=vo2_net,
                    nominal_v=1.8,
                    kind="internal_ldo",
                    source_label=f"ESP32-P4 internal VDDO_PSRAM LDO ({ref}.72)",
                    contributors=[ref],
                    path=[f"{ref}.72"],
                    reg_ref=ref,
                )
                if _register_rail(sol, propagate_fuses=False):
                    progressed = True

        # 4c-2. ESP32-S31 Internal 1.8 V LDO Output (Pin 35 = VDD_LDO_1P8 -> nominal 1.8 V when SoC 3.3 V pins energized)
        for ref in sorted(parts):
            part = parts[ref]
            if part.get("dnp"):
                continue
            mpn_u = str(part.get("mpn") or "").upper()
            if "ESP32-S31" not in mpn_u:
                continue
            pmap = pins.get(ref, {})
            ldo18_net = pmap.get("35", "")
            if not _is_connected(ldo18_net) or ldo18_net in gnd_nets:
                continue
            s31_vdd_pins = ("11", "43", "54", "64", "77", "80")
            soc_powered = any(
                (rs := rails.get(pmap.get(vp, ""))) is not None and rs.nominal_v is not None and rs.nominal_v >= 2.5
                for vp in s31_vdd_pins
            )
            if soc_powered:
                sol = RailSolution(
                    net=ldo18_net,
                    nominal_v=1.8,
                    kind="internal_ldo",
                    source_label=f"ESP32-S31 internal VDD_LDO_1P8 ({ref}.35)",
                    contributors=[ref],
                    path=[f"{ref}.35"],
                    reg_ref=ref,
                )
                if _register_rail(sol, propagate_fuses=False):
                    progressed = True

        # 4d. Load Switches (TPS22917), Fixed 5V Boost (ISL9113), and ESP Wearable PMIC (TG28)
        for ref in sorted(parts):
            part = parts[ref]
            if part.get("dnp"):
                continue
            mpn_u = str(part.get("mpn") or "").upper()
            pmap = pins.get(ref, {})
            if "TPS22917" in mpn_u:
                vin_net = pmap.get("1", "")
                en_net = pmap.get("3", "")
                vout_net = pmap.get("6", "")
                if _is_connected(vin_net) and _is_connected(vout_net) and vout_net not in gnd_nets and en_net not in gnd_nets:
                    vin_sol = rails.get(vin_net)
                    if vin_sol is not None and vin_sol.nominal_v is not None:
                        sol = RailSolution(
                            net=vout_net,
                            nominal_v=vin_sol.nominal_v,
                            kind=vin_sol.kind,
                            source_label=f"{vin_sol.source_label} via TPS22917 ({ref})",
                            contributors=[*vin_sol.contributors, ref],
                            path=[*vin_sol.path, f"{ref}.1->{ref}.6"],
                            reg_ref=ref,
                        )
                        if _register_rail(sol, propagate_fuses=False):
                            progressed = True
            elif "ISL9113" in mpn_u:
                vin_net = pmap.get("7", "")
                en_net = pmap.get("5", "")
                vout_net = pmap.get("2", "")
                if _vin_is_energized(vin_net) and _is_connected(vout_net) and vout_net not in gnd_nets and en_net not in gnd_nets:
                    sol = RailSolution(
                        net=vout_net,
                        nominal_v=5.0,
                        kind="fixed",
                        source_label=f"ISL9113 5.0V synchronous Boost ({ref})",
                        contributors=[ref],
                        path=[f"{ref}.7->{ref}.2"],
                        reg_ref=ref,
                    )
                    if _register_rail(sol, propagate_fuses=False):
                        progressed = True
            elif "TG28" in mpn_u:
                vbus_net = pmap.get("37", "")
                bat_net = pmap.get("33", "")
                vsys_net = pmap.get("34", "")
                if (_vin_is_energized(vbus_net) or _is_connected(bat_net)) and _is_connected(vsys_net) and vsys_net not in gnd_nets:
                    if _register_rail(
                        RailSolution(
                            net=vsys_net,
                            nominal_v=3.8,
                            kind="fixed",
                            source_label=f"TG28 PMIC VSYS ({ref}.34)",
                            contributors=[ref],
                            path=[f"{ref}.34"],
                            reg_ref=ref,
                        ),
                        propagate_fuses=False,
                    ):
                        progressed = True
                    # TG28 ESP OTP defaults: DCDC1 (FB1 Pin 21) = 3.3 V, RTCLDO (Pin 28) = 3.0 V
                    for pno_o, nom_v, lbl_o in (("21", 3.3, "DCDC1"), ("28", 3.0, "RTCLDO")):
                        onet = pmap.get(pno_o, "")
                        if _is_connected(onet) and onet not in gnd_nets:
                            if _register_rail(
                                RailSolution(
                                    net=onet,
                                    nominal_v=nom_v,
                                    kind="fixed",
                                    source_label=f"TG28 PMIC {lbl_o} ({ref}.{pno_o})",
                                    contributors=[ref],
                                    path=[f"{ref}.{pno_o}"],
                                    reg_ref=ref,
                                ),
                                propagate_fuses=False,
                            ):
                                progressed = True

        if not progressed:
            break

    return {
        "gnd_nets": gnd_nets,
        "adj_zero": adj_zero,
        "buck_analyses": buck_analyses,
        "rails": rails,
        "dnp_reg_output_nets": dnp_reg_output_nets,
    }


def _resistor_pull_state(
    net: str,
    parts: dict[str, dict[str, Any]],
    pins: dict[str, dict[str, str]],
    gnd_nets: set[str],
    rails: dict[str, RailSolution],
) -> dict[str, Any]:
    """Detect populated pull-up / pull-down resistors (`100 Ω .. 220 kΩ`) on `net`."""
    pullups: list[str] = []
    pulldowns: list[str] = []
    if not _is_connected(net):
        return {"has_pullup": False, "has_pulldown": False, "pullup_refs": pullups, "pulldown_refs": pulldowns}
    for rref in sorted(parts):
        part = parts[rref]
        if part.get("dnp"):
            continue
        pmap = pins.get(rref, {})
        if not _is_resistor_part(rref, part, pmap):
            continue
        ohms = parse_resistance_ohms(part.get("value"), part.get("mpn"))
        if ohms is None or not (100.0 <= ohms <= 220_000.0):
            continue
        nets_pair = list(pmap.values())
        if net not in nets_pair:
            continue
        other = next((n for n in nets_pair if n != net), "")
        if not _is_connected(other):
            continue
        if other in gnd_nets:
            pulldowns.append(rref)
        else:
            sol = rails.get(other)
            if sol is not None and sol.nominal_v is not None and sol.nominal_v >= 2.5:
                pullups.append(rref)
            elif re.match(r"^(VDD_?3V3|VCC_?3V3|3V3|VDD3V3)$", other):
                pullups.append(rref)
    return {
        "has_pullup": bool(pullups),
        "has_pulldown": bool(pulldowns),
        "pullup_refs": pullups,
        "pulldown_refs": pulldowns,
    }


def _trace_series_signal_nets(
    start_net: str,
    parts: dict[str, dict[str, Any]],
    pins: dict[str, dict[str, str]],
    gnd_nets: set[str],
    max_series_ohms: float = 220.0,
) -> set[str]:
    """Return `start_net` plus nets reachable through 1-hop populated series damping resistors (`<= 220 Ω`) or inductors."""
    reached = {start_net}
    if not _is_connected(start_net) or start_net in gnd_nets:
        return reached
    for pref in sorted(parts):
        part = parts[pref]
        if part.get("dnp"):
            continue
        pmap = pins.get(pref, {})
        if len(pmap) != 2:
            continue
        is_series_r = _is_resistor_part(pref, part, pmap) and (
            (ohms := parse_resistance_ohms(part.get("value"), part.get("mpn"))) is not None and ohms <= max_series_ohms
        )
        is_series_l = _is_inductor_part(pref, part, pmap)
        if not (is_series_r or is_series_l):
            continue
        vals = list(pmap.values())
        if start_net in vals:
            other = next((n for n in vals if n != start_net), "")
            if _is_connected(other) and other not in gnd_nets:
                reached.add(other)
    return reached


def _infer_sdmmc_role_for_net(
    net: str,
    owner_ref: str,
    parts: dict[str, dict[str, Any]],
    pins: dict[str, dict[str, str]],
    gnd_nets: set[str],
) -> tuple[str | None, str]:
    """Infer SDMMC/SDIO signal role (`CLK|CMD|D0|D1|D2|D3`) from physical peer pins first, then net token."""
    if not _is_connected(net) or net in gnd_nets:
        return (None, "")
    reached = _trace_series_signal_nets(net, parts, pins, gnd_nets)
    # 1. Physical topology check against ESP32-C6 QFN-32 SDIO pins & MicroSD TF slot pins (immune to net renaming)
    for pref in sorted(parts):
        if pref == owner_ref or parts[pref].get("dnp"):
            continue
        pmpn = _norm_id(parts[pref].get("mpn"))
        pmap = pins.get(pref, {})
        if "ESP32-C6" in pmpn:
            for pno, role in C6_QFN32_SDIO_ROLES.items():
                if pmap.get(pno, "") in reached:
                    return (role, f"{pref}.{pno}")
        elif re.search(r"(TF[-_]?0|KH[-_]?TF|MICROSD|SDCARD|SD[-_]?SLOT)", pmpn):
            for pno, role in TF_MICROSD_PIN_ROLES.items():
                if pmap.get(pno, "") in reached:
                    return (role, f"{pref}.{pno}")
    # 2. Fallback explicit SDIO/SDMMC net-name convention when peer is external header/unnamed
    m = re.search(r"(?:^|_)(?:SDIO|SDMMC|SD|TF)\d?_(CLK|CMD|D0|D1|D2|D3|DAT0|DAT1|DAT2|DAT3)(?:$|_)", net)
    if m:
        tok = m.group(1).replace("DAT", "D")
        return (tok, f"net:{net}")
    return (None, "")


def _is_crystal_part(ref: str, part: dict[str, Any]) -> bool:
    if re.fullmatch(r"[XY]\d+", ref):
        return True
    mpn_u = f"{part.get('mpn') or ''} {part.get('value') or ''}".upper()
    return bool(re.search(r"(3225|2016|2520|XTAL|CRYSTAL|40MHZ|26MHZ|24MHZ|32\.768K)", mpn_u)) and not ref.startswith(("U", "C", "R", "L"))


def evaluate_device_power_rules(
    parts: dict[str, dict[str, Any]],
    pins: dict[str, dict[str, str]],
) -> tuple[list[dict[str, Any]], int]:
    """Run revision/package-bound physical-pin supply & control rules using solved DC power graph.

    Returns `(findings, rules_evaluated)`.
    """
    pg = solve_dc_power_graph(parts, pins)
    rails: dict[str, RailSolution] = pg["rails"]
    gnd_nets: set[str] = pg["gnd_nets"]
    adj_zero = pg["adj_zero"]
    buck_analyses: dict[str, BuckAnalysis] = pg["buck_analyses"]

    findings: list[dict[str, Any]] = []
    rules_evaluated = 0

    for ref in sorted(parts):
        part = parts[ref]
        if part.get("dnp"):
            continue
        mpn_u = _norm_id(part.get("mpn"))
        pmap = pins.get(ref, {})

        # ------------------------------------------------------------------
        # ESP32-P4 (QFN-104 / 105-pin) Physical-Pin Supply & Control Rules
        # ------------------------------------------------------------------
        if "ESP32-P4" in mpn_u:
            rules_evaluated += 3

            # 1) Pin 59 & Pin 67 = VDD_PSRAM_0 / VDD_PSRAM_1 (Rec: 1.65–1.95 V, Abs Max: 1.98 V)
            for psram_pin in ("59", "67"):
                pnet = pmap.get(psram_pin, "")
                if not _is_connected(pnet):
                    continue
                sol = rails.get(pnet)
                if sol is None or sol.nominal_v is None:
                    findings.append(
                        {
                            "code": "SUPPLY_UNPROVEN",
                            "ref": f"{ref}.{psram_pin}",
                            "message": (
                                f"ESP32-P4 pin {psram_pin} (VDD_PSRAM) supply net '{pnet}' has no proven populated voltage source"
                                + (f" ({sol.reason})" if sol and sol.reason else "")
                            ),
                            "source": ESP32_P4_PSRAM_SOURCE,
                            "evidence": {
                                "kind": "unproven",
                                "net": pnet,
                                "recommended_v": [1.65, 1.95],
                                "absolute_max_v": 1.98,
                                "contributors": list(sol.contributors) if sol else [],
                                "path": (list(sol.path) + [f"{ref}.{psram_pin}"]) if sol else [f"{ref}.{psram_pin}"],
                            },
                        }
                    )
                elif sol.nominal_v > 1.98:
                    src_str = f"{ESP32_P4_PSRAM_SOURCE} + {sol.source_label}" if sol.source_label else ESP32_P4_PSRAM_SOURCE
                    findings.append(
                        {
                            "code": "PSRAM_ABS_MAX",
                            "ref": f"{ref}.{psram_pin}",
                            "message": (
                                f"ESP32-P4 pin {psram_pin} (VDD_PSRAM) receives nominal {sol.nominal_v:.3f} V, "
                                "exceeding absolute maximum rating 1.98 V (recommended 1.65–1.95 V)."
                            ),
                            "source": src_str,
                            "evidence": {
                                "kind": sol.kind,
                                "nominal_v": round(sol.nominal_v, 6),
                                "absolute_max_v": 1.98,
                                "recommended_v": [1.65, 1.95],
                                "contributors": list(sol.contributors),
                                "path": list(sol.path) + [f"{ref}.{psram_pin}"],
                            },
                        }
                    )
                elif sol.nominal_v < 1.65 or sol.nominal_v > 1.95:
                    src_str = f"{ESP32_P4_PSRAM_SOURCE} + {sol.source_label}" if sol.source_label else ESP32_P4_PSRAM_SOURCE
                    findings.append(
                        {
                            "code": "PSRAM_SUPPLY_RANGE",
                            "ref": f"{ref}.{psram_pin}",
                            "message": (
                                f"ESP32-P4 pin {psram_pin} (VDD_PSRAM) receives nominal {sol.nominal_v:.3f} V, "
                                "outside recommended operating range 1.65–1.95 V."
                            ),
                            "source": src_str,
                            "evidence": {
                                "kind": sol.kind,
                                "nominal_v": round(sol.nominal_v, 6),
                                "absolute_max_v": 1.98,
                                "recommended_v": [1.65, 1.95],
                                "contributors": list(sol.contributors),
                                "path": list(sol.path) + [f"{ref}.{psram_pin}"],
                            },
                        }
                    )

            # 2) Pin 41 = VDD_MIPI_DPHY (2.25–2.75 V required when MIPI CSI/DSI lanes 35..40 or 42..47 are active)
            mipi_lane_pins = ("35", "36", "37", "38", "39", "40", "42", "43", "44", "45", "46", "47")
            mipi_active = any(
                _is_connected(pmap.get(lp, "")) and pmap.get(lp, "") not in gnd_nets
                for lp in mipi_lane_pins
            )
            if mipi_active:
                phy_net = pmap.get("41", "")
                sol = rails.get(phy_net) if _is_connected(phy_net) else None
                if sol is None or sol.nominal_v is None:
                    findings.append(
                        {
                            "code": "SUPPLY_UNPROVEN",
                            "ref": f"{ref}.41",
                            "message": (
                                f"ESP32-P4 pin 41 (VDD_MIPI_DPHY) supply net '{phy_net or 'NC'}' has no proven voltage source "
                                "while MIPI CSI/DSI lanes are connected (requires 2.25–2.75 V)."
                            ),
                            "source": ESP32_P4_MIPI_SOURCE,
                            "evidence": {
                                "kind": "unproven",
                                "net": phy_net,
                                "recommended_v": [2.25, 2.75],
                                "contributors": list(sol.contributors) if sol else [],
                                "path": (list(sol.path) + [f"{ref}.41"]) if sol else [f"{ref}.41"],
                            },
                        }
                    )
                elif sol.nominal_v < 2.25 or sol.nominal_v > 2.75:
                    src_str = f"{ESP32_P4_MIPI_SOURCE} + {sol.source_label}" if sol.source_label else ESP32_P4_MIPI_SOURCE
                    findings.append(
                        {
                            "code": "MIPI_PHY_RANGE",
                            "ref": f"{ref}.41",
                            "message": (
                                f"ESP32-P4 pin 41 (VDD_MIPI_DPHY) receives nominal {sol.nominal_v:.3f} V while MIPI CSI/DSI is active, "
                                "outside datasheet operating range 2.25–2.75 V."
                            ),
                            "source": src_str,
                            "evidence": {
                                "kind": sol.kind,
                                "nominal_v": round(sol.nominal_v, 6),
                                "recommended_v": [2.25, 2.75],
                                "contributors": list(sol.contributors),
                                "path": list(sol.path) + [f"{ref}.41"],
                            },
                        }
                    )

            # 3) Pin 78 = FB_DCDC (must connect directly to controlled Buck FB pin, NEVER shorted to VOUT!)
            fb_dcdc_net = pmap.get("78", "")
            en_dcdc_net = pmap.get("79", "")
            # Identify controlled core Buck driven by pin 79 (EN_DCDC) or supplying VDD_HP (pins 26/76/91)
            hp_nets = {pmap.get(hp, "") for hp in ("26", "76", "91") if _is_connected(pmap.get(hp, ""))}
            en_cluster = set(_dc_cluster_with_paths(en_dcdc_net, adj_zero, gnd_nets).keys()) if _is_connected(en_dcdc_net) else set()
            core_bucks = [
                ba for ba in buck_analyses.values()
                if not ba.dnp and (
                    (ba.en_net and ba.en_net in en_cluster)
                    or (ba.vout_net and bool(set(_dc_cluster_with_paths(ba.vout_net, adj_zero, gnd_nets).keys()) & hp_nets))
                )
            ]
            if core_bucks or _is_connected(fb_dcdc_net):
                if not _is_connected(fb_dcdc_net):
                    findings.append(
                        {
                            "code": "DCDC_FB_PATH",
                            "ref": f"{ref}.78",
                            "message": "ESP32-P4 pin 78 (FB_DCDC) is disconnected while external core DC-DC is present.",
                            "source": ESP32_P4_DCDC_SOURCE,
                            "evidence": {
                                "kind": "topology",
                                "reaches_buck_fb": False,
                                "shorts_to_vout": False,
                                "core_bucks": [b.reg_ref for b in core_bucks],
                                "path": [f"{ref}.78"],
                            },
                        }
                    )
                else:
                    fb78_map = _dc_cluster_with_paths(fb_dcdc_net, adj_zero, gnd_nets)
                    fb78_nets = set(fb78_map.keys())
                    reaches_fb_bucks = [ba for ba in core_bucks if ba.fb_net and ba.fb_net in fb78_nets]
                    shorts_vout_bucks = [ba for ba in core_bucks if ba.vout_net and ba.vout_net in fb78_nets]
                    if not reaches_fb_bucks or shorts_vout_bucks:
                        bad_buck = (shorts_vout_bucks or core_bucks or [None])[0]
                        extra_c: list[str] = []
                        extra_p: list[str] = []
                        if bad_buck and bad_buck.vout_net in fb78_map:
                            extra_c, extra_p = fb78_map[bad_buck.vout_net]
                        findings.append(
                            {
                                "code": "DCDC_FB_PATH",
                                "ref": f"{ref}.78",
                                "message": (
                                    f"ESP32-P4 pin 78 (FB_DCDC) does not connect cleanly to external core Buck FB pin "
                                    f"(reaches_buck_fb={bool(reaches_fb_bucks)}, shorts_to_vout={bool(shorts_vout_bucks)})."
                                ),
                                "source": ESP32_P4_DCDC_SOURCE,
                                "evidence": {
                                    "kind": "topology",
                                    "net": fb_dcdc_net,
                                    "reaches_buck_fb": bool(reaches_fb_bucks),
                                    "shorts_to_vout": bool(shorts_vout_bucks),
                                    "buck_ref": bad_buck.reg_ref if bad_buck else "",
                                    "contributors": [c for c in [ref, *extra_c, (bad_buck.reg_ref if bad_buck else "")] if c],
                                    "path": [f"{ref}.78", *extra_p],
                                },
                            }
                        )

            # 4) Revision check on Pin 54 (v3.x requires VDD_HP_1; v1.0/v1.3 leaves NC)
            rev_decl = str(part.get("silicon_rev") or part.get("revision") or "").strip().lower()
            if rev_decl.lstrip("v").startswith("3") or "NRW32X" in mpn_u:
                p54 = pmap.get("54", "")
                if not _is_connected(p54):
                    findings.append(
                        {
                            "code": "HP_PIN_MISSING",
                            "ref": f"{ref}.54",
                            "message": "ESP32-P4 v3.x pin 54 is VDD_HP_1 and must be connected to core HP supply (not NC).",
                            "source": ESP32_P4_REV_SOURCE,
                            "evidence": {"kind": "topology", "pin": "54", "net": p54 or "NC", "revision": rev_decl or "v3.x"},
                        }
                    )

            # 5) A3-02: Fixed SDMMC Slot 0 Pin-Order Check (Pins 80..84,86 = GPIO39..44 = D0,D1,D2,D3,CLK,CMD)
            rules_evaluated += 2
            slot0_sd_hits = 0
            for s0_pin, exp_role in P4_SDMMC_SLOT0_ROLES.items():
                snet = pmap.get(s0_pin, "")
                obs_role, peer_src = _infer_sdmmc_role_for_net(snet, ref, parts, pins, gnd_nets)
                if obs_role is not None:
                    slot0_sd_hits += 1
                    if obs_role != exp_role:
                        findings.append(
                            {
                                "code": "SDMMC_PINMAP",
                                "ref": f"{ref}.{s0_pin}",
                                "message": (
                                    f"ESP32-P4 fixed SDMMC Slot 0 pin {s0_pin} requires {exp_role} "
                                    f"(GPIO39..44 = D0,D1,D2,D3,CLK,CMD), but carries {obs_role} via '{snet}' ({peer_src})."
                                ),
                                "source": ESP32_P4_SDMMC_SOURCE,
                                "evidence": {
                                    "kind": "topology",
                                    "pin": s0_pin,
                                    "expected_role": exp_role,
                                    "observed_role": obs_role,
                                    "net": snet,
                                    "peer": peer_src,
                                },
                            }
                        )

            # 6) A3-01: Dual 4-bit SDMMC Resource Contention Check (Slot 0 fixed vs single routable Slot 1)
            sd_peer_groups: list[tuple[str, set[str]]] = []
            for pref in sorted(parts):
                if pref == ref or parts[pref].get("dnp"):
                    continue
                pmpn = _norm_id(parts[pref].get("mpn"))
                ppins = pins.get(pref, {})
                role_pins = None
                if "ESP32-C6" in pmpn:
                    role_pins = C6_QFN32_SDIO_ROLES
                elif re.search(r"(TF[-_]?0|KH[-_]?TF|MICROSD|SDCARD|SD[-_]?SLOT)", pmpn):
                    role_pins = TF_MICROSD_PIN_ROLES
                if role_pins:
                    peer_nets: set[str] = set()
                    for rpno in role_pins:
                        rn = ppins.get(rpno, "")
                        if _is_connected(rn) and rn not in gnd_nets:
                            peer_nets |= _trace_series_signal_nets(rn, parts, pins, gnd_nets)
                    matched_p4_pins = {pno for pno, pn in pmap.items() if pn in peer_nets}
                    if len(matched_p4_pins) >= 4:
                        sd_peer_groups.append((pref, matched_p4_pins))
            if len(sd_peer_groups) >= 2:
                slot0_set = set(P4_SDMMC_SLOT0_ROLES.keys())
                any_uses_slot0 = any(len(p_set & slot0_set) >= 4 for _pr, p_set in sd_peer_groups)
                if not any_uses_slot0:
                    findings.append(
                        {
                            "code": "SDMMC_RESOURCE",
                            "ref": ref,
                            "message": (
                                f"ESP32-P4 has {len(sd_peer_groups)} concurrent 4-bit SDMMC/SDIO buses "
                                f"({[g[0] for g in sd_peer_groups]}), but neither uses fixed SDMMC Slot 0 "
                                "(pins 80,81,82,83,84,86 = GPIO39..44); Slot 1 can only serve one bus."
                            ),
                            "source": ESP32_P4_SDMMC_SOURCE,
                            "evidence": {
                                "kind": "topology",
                                "buses": {pr: sorted(ps) for pr, ps in sd_peer_groups},
                                "slot0_pins": sorted(slot0_set),
                            },
                        }
                    )

            # 7) A3-03: ESP32-P4 Download Boot Strapping Check (GPIO35=Pin 66 LOW + GPIO36=Pin 68 HIGH)
            p66_net = pmap.get("66", "")
            p68_net = pmap.get("68", "")
            if _is_connected(p66_net):
                rules_evaluated += 1
                if p68_net in gnd_nets:
                    findings.append(
                        {
                            "code": "STRAP_INVALID",
                            "ref": f"{ref}.68",
                            "message": "ESP32-P4 pin 68 (GPIO36) is tied directly to GND; Download Boot requires GPIO35=LOW and GPIO36=HIGH.",
                            "source": ESP32_P4_STRAP_SOURCE,
                            "evidence": {"kind": "topology", "pin": "68", "net": p68_net, "required_download_level": "HIGH"},
                        }
                    )
                else:
                    pull68 = _resistor_pull_state(p68_net, parts, pins, gnd_nets, rails)
                    if pull68["has_pulldown"] and not pull68["has_pullup"]:
                        findings.append(
                            {
                                "code": "STRAP_INVALID",
                                "ref": f"{ref}.68",
                                "message": (
                                    f"ESP32-P4 pin 68 (GPIO36) is pulled LOW by {pull68['pulldown_refs']}; "
                                    "Download Boot requires GPIO36=HIGH during reset."
                                ),
                                "source": ESP32_P4_STRAP_SOURCE,
                                "evidence": {"kind": "topology", "pin": "68", "net": p68_net, **pull68},
                            }
                        )
                    elif not pull68["has_pullup"]:
                        findings.append(
                            {
                                "code": "STRAP_UNPROVEN",
                                "ref": f"{ref}.68",
                                "message": (
                                    f"ESP32-P4 pin 68 (GPIO36, net '{p68_net or 'NC'}') is floating by default and lacks a pull-up to 3.3V "
                                    "needed for deterministic Download Boot (GPIO35=LOW, GPIO36=HIGH)."
                                ),
                                "source": ESP32_P4_STRAP_SOURCE,
                                "evidence": {"kind": "topology", "pin": "68", "net": p68_net or "NC", **pull68},
                            }
                        )

        # ------------------------------------------------------------------
        # ESP32-C6 (QFN-32 / QFN-40) Supply, Strapping & XTAL_P Series Rules
        # ------------------------------------------------------------------
        elif "ESP32-C6" in mpn_u:
            rules_evaluated += 1
            c6_pwr_pins = ("2", "3", "5", "20", "29", "32")
            for cpin in c6_pwr_pins:
                cnet = pmap.get(cpin, "")
                if not _is_connected(cnet):
                    continue
                sol = rails.get(cnet)
                if sol is not None and sol.nominal_v is not None and (sol.nominal_v < 3.0 or sol.nominal_v > 3.6):
                    findings.append(
                        {
                            "code": "C6_SUPPLY_RANGE",
                            "ref": f"{ref}.{cpin}",
                            "message": f"ESP32-C6 pin {cpin} receives nominal {sol.nominal_v:.3f} V, outside 3.0–3.6 V.",
                            "source": ESP32_C6_SOURCE,
                            "evidence": {
                                "kind": sol.kind,
                                "nominal_v": round(sol.nominal_v, 6),
                                "recommended_v": [3.0, 3.6],
                                "contributors": list(sol.contributors),
                                "path": list(sol.path) + [f"{ref}.{cpin}"],
                            },
                        }
                    )

            # A3-04: ESP32-C6 QFN-32 Strapping Pin GPIO8 (Pin 14) must be HIGH for Joint Download Boot (GPIO9=LOW, GPIO8=HIGH)
            if _is_connected(pmap.get("4", "")) or _is_connected(pmap.get("15", "")):
                rules_evaluated += 1
                p14_net = pmap.get("14", "")
                if p14_net in gnd_nets:
                    findings.append(
                        {
                            "code": "STRAP_INVALID",
                            "ref": f"{ref}.14",
                            "message": "ESP32-C6 pin 14 (GPIO8) is tied to GND; Joint Download Boot requires GPIO9=LOW and GPIO8=HIGH.",
                            "source": ESP32_C6_STRAP_SOURCE,
                            "evidence": {"kind": "topology", "pin": "14", "net": p14_net, "required_download_level": "HIGH"},
                        }
                    )
                else:
                    pull14 = _resistor_pull_state(p14_net, parts, pins, gnd_nets, rails)
                    if pull14["has_pulldown"] and not pull14["has_pullup"]:
                        findings.append(
                            {
                                "code": "STRAP_INVALID",
                                "ref": f"{ref}.14",
                                "message": f"ESP32-C6 pin 14 (GPIO8) is pulled LOW by {pull14['pulldown_refs']}; Joint Download Boot requires GPIO8=HIGH.",
                                "source": ESP32_C6_STRAP_SOURCE,
                                "evidence": {"kind": "topology", "pin": "14", "net": p14_net, **pull14},
                            }
                        )
                    elif not pull14["has_pullup"]:
                        findings.append(
                            {
                                "code": "STRAP_UNPROVEN",
                                "ref": f"{ref}.14",
                                "message": (
                                    f"ESP32-C6 pin 14 (GPIO8, net '{p14_net or 'NC'}') is floating by default and has no pull-up resistor to 3.3V "
                                    "proving GPIO8=HIGH for Joint Download Boot."
                                ),
                                "source": ESP32_C6_STRAP_SOURCE,
                                "evidence": {"kind": "topology", "pin": "14", "net": p14_net or "NC", **pull14},
                            }
                        )

            # A3-05: ESP32-C6 QFN-32 XTAL_P (Pin 31) Series Component Check (24 nH / 0Ω placeholder required before 40 MHz crystal)
            xtal_p_net = pmap.get("31", "")
            if _is_connected(xtal_p_net) and xtal_p_net not in gnd_nets:
                rules_evaluated += 1
                direct_xtals = [
                    xref for xref in sorted(parts)
                    if xref != ref and not parts[xref].get("dnp") and _is_crystal_part(xref, parts[xref])
                    and xtal_p_net in set(pins.get(xref, {}).values())
                ]
                if direct_xtals:
                    findings.append(
                        {
                            "code": "CLOCK_SERIES",
                            "ref": f"{ref}.31",
                            "message": (
                                f"ESP32-C6 pin 31 (XTAL_P, net '{xtal_p_net}') connects directly to crystal {direct_xtals} "
                                "without a series component (24 nH inductor or 0Ω resistor placeholder) per Espressif Hardware Design Guidelines."
                            ),
                            "source": ESP32_C6_CLOCK_SOURCE,
                            "evidence": {
                                "kind": "topology",
                                "pin": "31",
                                "net": xtal_p_net,
                                "direct_crystals": direct_xtals,
                            },
                        }
                    )

        # ------------------------------------------------------------------
        # ESP32-S31 (QFN-80) Supply, In-Package Octal PSRAM 1.8 V & XTAL_P Rules
        # ------------------------------------------------------------------
        elif "ESP32-S31" in mpn_u:
            # 1) Main 3.3V IO/Analog rails (VDDPST_1..4, VDDA1..4: Pins 2,3,11,43,54,64,77,80)
            rules_evaluated += 1
            s31_3v3_pins = ("2", "3", "11", "43", "54", "64", "77", "80")
            for spin in s31_3v3_pins:
                snet = pmap.get(spin, "")
                if not _is_connected(snet):
                    continue
                sol = rails.get(snet)
                if sol is not None and sol.nominal_v is not None and (sol.nominal_v < 3.0 or sol.nominal_v > 3.6):
                    findings.append(
                        {
                            "code": "S31_SUPPLY_RANGE",
                            "ref": f"{ref}.{spin}",
                            "message": f"ESP32-S31 pin {spin} receives nominal {sol.nominal_v:.3f} V, outside 3.0–3.6 V.",
                            "source": ESP32_S31_SOURCE,
                            "evidence": {
                                "kind": sol.kind,
                                "nominal_v": round(sol.nominal_v, 6),
                                "recommended_v": [3.0, 3.6],
                                "contributors": list(sol.contributors),
                                "path": list(sol.path) + [f"{ref}.{spin}"],
                            },
                        }
                    )

            # 2) In-Package Octal PSRAM 1.8 V rail (Pins 30/34 = VDD_PSRAM_1P8_1/2, fed by Pin 35 VDD_LDO_1P8 or 1.8 V LDO)
            rules_evaluated += 1
            for ppin in ("30", "34"):
                pnet = pmap.get(ppin, "")
                if not _is_connected(pnet):
                    continue
                sol = rails.get(pnet)
                if sol is not None and sol.nominal_v is not None and (sol.nominal_v < 1.65 or sol.nominal_v > 1.98):
                    findings.append(
                        {
                            "code": "PSRAM_OVERVOLT" if sol.nominal_v > 1.98 else "PSRAM_UNDERVOLT",
                            "ref": f"{ref}.{ppin}",
                            "message": (
                                f"ESP32-S31 in-package Octal PSRAM pin {ppin} (VDD_PSRAM_1P8) receives {sol.nominal_v:.3f} V "
                                "(must be 1.65–1.98 V from internal VDD_LDO_1P8 Pin 35 or dedicated 1.8 V LDO)."
                            ),
                            "source": ESP32_S31_PSRAM_SOURCE,
                            "evidence": {
                                "kind": sol.kind,
                                "nominal_v": round(sol.nominal_v, 6),
                                "recommended_v": [1.65, 1.98],
                                "contributors": list(sol.contributors),
                                "path": list(sol.path) + [f"{ref}.{ppin}"],
                            },
                        }
                    )

            # 3) 40 MHz Crystal XTAL_P (Pin 79) Series Component Check (24 nH RF-harmonic inductor or 0-ohm placeholder)
            xtal_p_net = pmap.get("79", "")
            if _is_connected(xtal_p_net) and xtal_p_net not in gnd_nets:
                rules_evaluated += 1
                direct_xtals = [
                    xref
                    for xref in sorted(parts)
                    if xref != ref
                    and not parts[xref].get("dnp")
                    and _is_crystal_part(xref, parts[xref])
                    and xtal_p_net in set(pins.get(xref, {}).values())
                ]
                if direct_xtals:
                    findings.append(
                        {
                            "code": "CLOCK_SERIES",
                            "ref": f"{ref}.79",
                            "message": (
                                f"ESP32-S31 pin 79 (XTAL_P, net '{xtal_p_net}') connects directly to crystal {direct_xtals} "
                                "without a series component (24 nH inductor or 0Ω resistor placeholder) per Espressif Hardware Design Guidelines."
                            ),
                            "source": ESP32_S31_CLOCK_SOURCE,
                            "evidence": {
                                "kind": "topology",
                                "pin": "79",
                                "net": xtal_p_net,
                                "direct_crystals": direct_xtals,
                            },
                        }
                    )

    return findings, rules_evaluated


def parts_and_pins_from_enet(enet: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, str]]]:
    """Convert an EasyEDA `.enet` dict into normalized `(parts, pins)` for `evaluate_device_power_rules`."""
    parts: dict[str, dict[str, Any]] = {}
    pins: dict[str, dict[str, str]] = {}
    for comp in (enet.get("components") or {}).values():
        props = comp.get("props") or {}
        raw_des = str(props.get("Designator") or "").strip().upper()
        ref = re.sub(r"\.(?:\d+|P)$", "", raw_des)
        if not ref:
            continue
        if ref not in parts:
            dnp_val = str(props.get("Add into BOM") or "").strip().lower() in {"no", "false", "0"} and "DNP" in str(props.get("Value") or "").upper()
            parts[ref] = {
                "id": ref,
                "mpn": str(props.get("Manufacturer Part") or props.get("Name") or ""),
                "value": str(props.get("Value") or props.get("Name") or ""),
                "lcsc": str(props.get("Supplier Part") or ""),
                "footprint": str(props.get("FootprintName") or ""),
                "dnp": dnp_val,
            }
            pins[ref] = {}
        for pnum, pinfo in (comp.get("pinInfoMap") or {}).items():
            pins[ref][str(pnum).upper()] = _norm_net((pinfo or {}).get("net"))
    return parts, pins


def _is_cap_part(ref: str, part: dict[str, Any], pmap: dict[str, str]) -> bool:
    if len(pmap) != 2:
        return False
    return bool(re.fullmatch(r"C\d+", ref)) or str(part.get("ref_prefix") or "").upper() == "C"


def _is_led_part(ref: str, part: dict[str, Any], pmap: dict[str, str]) -> bool:
    if len(pmap) != 2:
        return False
    if ref.startswith("LED"):
        return True
    mpn_u = f"{part.get('mpn') or ''} {part.get('value') or ''}".upper()
    return bool(re.fullmatch(r"D\d+", ref) and re.search(r"(LED|KT-?0603|KT-?0805|WS2812|RGB)", mpn_u) and "WS2812" not in mpn_u)


def _is_usbc_connector(ref: str, part: dict[str, Any], pmap: dict[str, str]) -> bool:
    mpn_u = f"{part.get('mpn') or ''} {part.get('value') or ''} {part.get('footprint') or ''}".upper()
    return bool(re.search(r"(TYPE[-_ ]?C|USB[-_ ]?C|KH-TYPE|TYPEC)", mpn_u) and len(pmap) >= 6)


def _find_usbc_cc_nets(part_pins: dict[str, str], net_info: dict[str, Any] | None = None) -> tuple[str | None, str | None]:
    cc1: str | None = None
    cc2: str | None = None
    if net_info:
        for pno, info in net_info.items():
            nm = str((info or {}).get("name") or "").upper()
            net = _norm_net((info or {}).get("net"))
            if "CC1" in nm or pno.upper() == "A5":
                cc1 = net
            elif "CC2" in nm or pno.upper() == "B5":
                cc2 = net
    if cc1 is None and cc2 is None:
        for pno, net in part_pins.items():
            pu = pno.upper()
            if pu == "A5":
                cc1 = net
            elif pu == "B5":
                cc2 = net
    if cc1 is None and cc2 is None:
        for _pno, net in part_pins.items():
            if "CC1" in net:
                cc1 = net
            elif "CC2" in net:
                cc2 = net
    return cc1, cc2


def build_power_tree_report(enet_or_path: dict[str, Any] | Path) -> dict[str, Any]:
    """Build a generalized DC power-tree graph & burn-board safety audit from `.eprj3`/`.epro2`/`.enet` or dict."""
    if isinstance(enet_or_path, (str, Path)):
        p = Path(enet_or_path)
        if p.suffix.lower() == ".enet":
            import json as _json

            enet = _json.loads(p.read_text(encoding="utf-8"))
        else:
            from .eprj3_parser import extract_enet_from_project

            enet = extract_enet_from_project(p)
    else:
        enet = enet_or_path

    parts, pins = parts_and_pins_from_enet(enet)
    graph = solve_dc_power_graph(parts, pins)
    rails: dict[str, RailSolution] = graph["rails"]
    gnd_nets: set[str] = graph["gnd_nets"]
    buck_analyses: dict[str, BuckAnalysis] = graph["buck_analyses"]
    findings, _rules_eval = evaluate_device_power_rules(parts, pins)

    # Track pin names per component for Type-C CC1/CC2 detection
    raw_pin_info: dict[str, dict[str, Any]] = {}
    for comp in (enet.get("components") or {}).values():
        props = comp.get("props") or {}
        ref = re.sub(r"\.(?:\d+|P)$", "", str(props.get("Designator") or "").strip().upper())
        if ref:
            raw_pin_info.setdefault(ref, {}).update(comp.get("pinInfoMap") or {})

    # Identify power rails even if voltage could not be derived analytically (for decap/LED checks)
    all_power_nets: set[str] = set(rails.keys())
    pwr_name_re = re.compile(r"^(VCC|VDD|VBUS|VBAT|VIN|VOUT|VSYS|AVDD|AVCC|DVDD|PVDD|\+?\d+(?:\.\d+)?V)", re.IGNORECASE)
    for _ref, pmap in pins.items():
        for _p, net in pmap.items():
            if _is_connected(net) and net not in gnd_nets and pwr_name_re.match(net):
                if not re.search(r"(_EN|_FB|_SW|_LX|_PG|_CLK|_TX|_RX|_SDA|_SCL|_INT|_RST|_CC\d)$", net):
                    all_power_nets.add(net)

    # Count decoupling caps and load parts per rail
    decap_counts: dict[str, int] = {}
    rail_loads: dict[str, set[str]] = {}
    for ref, part in sorted(parts.items()):
        if part.get("dnp"):
            continue
        pmap = pins.get(ref, {})
        nets = {n for n in pmap.values() if _is_connected(n)}
        if _is_cap_part(ref, part, pmap):
            if nets & gnd_nets:
                for n in nets - gnd_nets:
                    decap_counts[n] = decap_counts.get(n, 0) + 1
        else:
            for n in nets & all_power_nets:
                rail_loads.setdefault(n, set()).add(ref)

    # Universal Burn-Board Check 1: LED directly tied between power rail and GND (no series resistor)
    for ref, part in sorted(parts.items()):
        if part.get("dnp"):
            continue
        pmap = pins.get(ref, {})
        if not _is_led_part(ref, part, pmap):
            continue
        nets = [n for n in pmap.values() if _is_connected(n)]
        if len(nets) != 2:
            continue
        has_gnd = any(n in gnd_nets for n in nets)
        pwr_side = [n for n in nets if n in all_power_nets]
        if has_gnd and pwr_side:
            rnet = pwr_side[0]
            sol = rails.get(rnet)
            vtxt = f"{sol.nominal_v:.2f}V" if (sol and sol.nominal_v is not None) else rnet
            findings.append(
                {
                    "code": "LED_NO_SERIES_RESISTOR",
                    "severity": "error",
                    "ref": ref,
                    "net": rnet,
                    "message": f"LED '{ref}' connects directly across {rnet} ({vtxt}) and GND without a current-limiting resistor (burnout risk).",
                }
            )

    # Universal Burn-Board Check 2: USB Type-C CC1/CC2 independent 5.1k pull-downs
    for ref, part in sorted(parts.items()):
        if part.get("dnp"):
            continue
        pmap = pins.get(ref, {})
        if not _is_usbc_connector(ref, part, pmap):
            continue
        cc1, cc2 = _find_usbc_cc_nets(pmap, raw_pin_info.get(ref))
        if cc1 is None and cc2 is None:
            continue
        if cc1 and cc2 and cc1 == cc2 and _is_connected(cc1):
            findings.append(
                {
                    "code": "USBC_CC_SHORTED",
                    "severity": "error",
                    "ref": ref,
                    "net": cc1,
                    "message": f"USB Type-C '{ref}' shorts CC1 and CC2 together on '{cc1}'; use two separate 5.1k pull-down resistors to GND.",
                }
            )
            continue
        missing: list[str] = []
        for label, cnet in (("CC1", cc1), ("CC2", cc2)):
            if not cnet or not _is_connected(cnet):
                missing.append(f"{label}=NC")
                continue
            pull = _resistor_pull_state(cnet, parts, pins, gnd_nets, rails)
            if not pull["has_pulldown"]:
                missing.append(f"{label}({cnet}) lacks 5.1k->GND")
        if missing:
            findings.append(
                {
                    "code": "USBC_MISSING_CC_PULLDOWN",
                    "severity": "warning",
                    "ref": ref,
                    "net": cc1 or cc2 or "CC",
                    "message": f"USB Type-C '{ref}' missing independent CC pull-downs ({', '.join(missing)}); E-marked cables may refuse 5V power.",
                }
            )

    # Universal Burn-Board Check 3: Multi-pin IC (>= 8 pins) power rail missing decoupling capacitor
    for ref, part in sorted(parts.items()):
        if part.get("dnp"):
            continue
        pmap = pins.get(ref, {})
        if len(pmap) < 8 or not re.match(r"^(U|IC)\d+", ref):
            continue
        ic_pwr_nets = sorted({n for n in pmap.values() if n in all_power_nets and n not in gnd_nets})
        for rnet in ic_pwr_nets:
            if decap_counts.get(rnet, 0) == 0:
                findings.append(
                    {
                        "code": "IC_RAIL_NO_DECAP",
                        "severity": "warning",
                        "ref": ref,
                        "net": rnet,
                        "message": f"IC '{ref}' supply rail '{rnet}' has 0 decoupling capacitors to GND.",
                    }
                )

    # Build structured sources, regulators, rails, edges
    sources_out: list[dict[str, Any]] = []
    for ref, part in sorted(parts.items()):
        if part.get("dnp"):
            continue
        pmap = pins.get(ref, {})
        if _is_usbc_connector(ref, part, pmap) or (re.match(r"^(CN|J|P)\d+", ref) and any(n in all_power_nets for n in pmap.values())):
            p_nets = sorted({n for n in pmap.values() if n in all_power_nets})
            if p_nets:
                sources_out.append({"ref": ref, "mpn": str(part.get("mpn") or part.get("value") or ref), "nets": p_nets})

    regs_out: list[dict[str, Any]] = []
    edges_out: list[dict[str, str]] = []
    for ref, part in sorted(parts.items()):
        spec = _match_regulator_spec(part)
        if spec is None or part.get("dnp"):
            continue
        pmap = pins.get(ref, {})
        vin_net = pmap.get(spec.vin_pin, "")
        if spec.kind == "buck_adj" and ref in buck_analyses:
            ba = buck_analyses[ref]
            formula = (
                f"{spec.vref:g}V*(1+{ba.r_top_ohms:g}/{ba.r_bot_ohms:g})={ba.nominal_v:.2f}V"
                if (ba.r_top_ohms and ba.r_bot_ohms and ba.nominal_v is not None and spec.vref is not None)
                else "FB divider unresolved"
            )
            regs_out.append(
                {
                    "ref": ref,
                    "kind": "buck_adj",
                    "mpn": str(part.get("mpn") or spec.family),
                    "vin_net": ba.vin_net,
                    "vout_net": ba.vout_net,
                    "nominal_v": round(ba.nominal_v, 3) if ba.nominal_v is not None else None,
                    "formula": formula,
                }
            )
            if ba.vin_net:
                edges_out.append({"from": ba.vin_net, "to": ref, "label": "VIN"})
            if ba.vout_net:
                edges_out.append({"from": ref, "to": ba.vout_net, "label": ba.inductor_ref or "SW->OUT"})
        else:
            onets = [pmap.get(op, "") for op in spec.out_pins if _is_connected(pmap.get(op, ""))]
            out_net = onets[0] if onets else ""
            regs_out.append(
                {
                    "ref": ref,
                    "kind": spec.kind,
                    "mpn": str(part.get("mpn") or spec.family),
                    "vin_net": vin_net,
                    "vout_net": out_net,
                    "nominal_v": spec.fixed_v,
                    "formula": f"fixed {spec.fixed_v:g}V" if spec.fixed_v is not None else "adjustable LDO",
                }
            )
            if vin_net:
                edges_out.append({"from": vin_net, "to": ref, "label": "VIN"})
            if out_net:
                edges_out.append({"from": ref, "to": out_net, "label": "VOUT"})

    findings_by_net: dict[str, list[dict[str, Any]]] = {}
    for f in findings:
        f_net = str(f.get("net") or "")
        if f_net:
            findings_by_net.setdefault(f_net, []).append(f)

    rails_out: list[dict[str, Any]] = []
    for rnet in sorted(all_power_nets):
        sol = rails.get(rnet)
        r_findings = findings_by_net.get(rnet, [])
        has_err = any(str(f.get("severity") or "error").lower() == "error" for f in r_findings)
        has_warn = any(str(f.get("severity") or "").lower() == "warning" for f in r_findings)
        status = "ERROR" if has_err else ("WARN" if has_warn else "OK")
        rails_out.append(
            {
                "net": rnet,
                "nominal_v": round(sol.nominal_v, 3) if (sol and sol.nominal_v is not None) else None,
                "kind": sol.kind if sol else "unproven",
                "source_label": sol.source_label if sol else "unknown",
                "load_count": len(rail_loads.get(rnet, set())),
                "loads_sample": sorted(rail_loads.get(rnet, set()))[:6],
                "decap_count": decap_counts.get(rnet, 0),
                "status": status,
            }
        )

    err_cnt = sum(1 for f in findings if str(f.get("severity") or "error").lower() == "error")
    warn_cnt = sum(1 for f in findings if str(f.get("severity") or "").lower() == "warning")
    return {
        "sources": sources_out,
        "regulators": regs_out,
        "rails": rails_out,
        "edges": edges_out,
        "findings": findings,
        "summary": {
            "source_count": len(sources_out),
            "regulator_count": len(regs_out),
            "rail_count": len(rails_out),
            "error_count": err_cnt,
            "warning_count": warn_cnt,
            "passed": err_cnt == 0,
        },
    }


def render_power_tree_svg(report: dict[str, Any]) -> str:
    """Render a clean Left->Right 4-column Power-Tree & Burn-Board Safety SVG (zero external deps)."""
    sources = report.get("sources") or []
    regs = report.get("regulators") or []
    rails = report.get("rails") or []
    findings = report.get("findings") or []
    summary = report.get("summary") or {}

    max_rows = max(1, len(sources), len(regs), len(rails), min(8, len(findings) or 1))
    canvas_w = 1280
    header_h = 74
    row_h = 68
    body_h = max(280, max_rows * row_h + 72)
    footer_h = max(56, 36 + min(5, len(findings)) * 22)
    total_h = header_h + body_h + footer_h

    passed = bool(summary.get("passed", True))
    v_col = "#10B981" if passed and not summary.get("warning_count") else ("#F59E0B" if passed else "#EF4444")
    badge = "PASS" if (passed and not summary.get("warning_count")) else ("WARN" if passed else f"FAIL ({summary.get('error_count', 0)}E)")

    col_x = (36, 338, 668, 996)
    box_w = (232, 260, 258, 248)
    col_titles = ("1. INPUT SOURCES", "2. REGULATORS / FORMULA", "3. DERIVED RAILS & DECAP", "4. LOADS & STATUS")

    svg: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{canvas_w}" height="{total_h}" viewBox="0 0 {canvas_w} {total_h}">',
        '<rect width="100%" height="100%" fill="#091016"/>',
        f'<rect x="0" y="0" width="{canvas_w}" height="{header_h}" fill="#111C26"/>',
        '<text x="24" y="30" fill="#F8FAFC" font-family="Segoe UI, Microsoft YaHei, sans-serif" font-size="18" font-weight="bold">Topology-Derived DC Power Tree &amp; Burn-Board Audit</text>',
        f'<text x="24" y="54" fill="#94A3B8" font-family="Consolas, monospace" font-size="13">'
        f'Sources: {summary.get("source_count", 0)}  |  Regulators: {summary.get("regulator_count", 0)}  |  '
        f'Rails: {summary.get("rail_count", 0)}  |  Errors: {summary.get("error_count", 0)}  |  Warnings: {summary.get("warning_count", 0)}</text>',
        f'<rect x="{canvas_w - 172}" y="18" width="148" height="36" rx="8" fill="{v_col}" fill-opacity="0.18" stroke="{v_col}" stroke-width="1.5"/>',
        f'<text x="{canvas_w - 98}" y="41" text-anchor="middle" fill="{v_col}" font-family="Consolas, monospace" font-size="13" font-weight="bold">{html.escape(badge)}</text>',
    ]

    for ci in range(4):
        svg.append(
            f'<text x="{col_x[ci]}" y="{header_h + 28}" fill="#64748B" font-family="Consolas, monospace" font-size="11.5" font-weight="bold">{col_titles[ci]}</text>'
        )

    src_pos: dict[str, tuple[float, float]] = {}
    for i, s in enumerate(sources):
        y = header_h + 44 + i * row_h
        svg.append(f'<rect x="{col_x[0]}" y="{y}" width="{box_w[0]}" height="52" rx="8" fill="#132232" stroke="#38BDF8" stroke-width="1.3"/>')
        svg.append(f'<text x="{col_x[0] + 12}" y="{y + 21}" fill="#F8FAFC" font-family="Consolas, monospace" font-size="12.5" font-weight="bold">{html.escape(s["ref"])}</text>')
        svg.append(f'<text x="{col_x[0] + 12}" y="{y + 40}" fill="#94A3B8" font-family="Consolas, monospace" font-size="11">{html.escape(", ".join(s.get("nets") or [])[:28])}</text>')
        for rn in s.get("nets") or []:
            src_pos[rn] = (col_x[0] + box_w[0], y + 26)

    reg_pos: dict[str, tuple[float, float, float, float]] = {}
    for i, r in enumerate(regs):
        y = header_h + 44 + i * row_h
        svg.append(f'<rect x="{col_x[1]}" y="{y}" width="{box_w[1]}" height="52" rx="8" fill="#172030" stroke="#A78BFA" stroke-width="1.3"/>')
        svg.append(f'<text x="{col_x[1] + 12}" y="{y + 20}" fill="#F8FAFC" font-family="Consolas, monospace" font-size="12" font-weight="bold">{html.escape(r["ref"] + " · " + r["mpn"][:18])}</text>')
        svg.append(f'<text x="{col_x[1] + 12}" y="{y + 39}" fill="#C4B5FD" font-family="Consolas, monospace" font-size="10.8">{html.escape(str(r.get("formula") or "")[:32])}</text>')
        reg_pos[r["ref"]] = (col_x[1], y + 26, col_x[1] + box_w[1], y + 26)

    rail_pos: dict[str, tuple[float, float, float, float]] = {}
    for i, rl in enumerate(rails):
        y = header_h + 44 + i * row_h
        st = rl.get("status", "OK")
        sc = "#10B981" if st == "OK" else ("#F59E0B" if st == "WARN" else "#EF4444")
        vstr = f"{rl['nominal_v']:.2f} V" if rl.get("nominal_v") is not None else "unproven"
        svg.append(f'<rect x="{col_x[2]}" y="{y}" width="{box_w[2]}" height="52" rx="8" fill="#111C26" stroke="{sc}" stroke-width="1.4"/>')
        svg.append(f'<text x="{col_x[2] + 12}" y="{y + 21}" fill="#F8FAFC" font-family="Consolas, monospace" font-size="12" font-weight="bold">{html.escape(rl["net"][:18])}</text>')
        svg.append(f'<text x="{col_x[2] + box_w[2] - 12}" y="{y + 21}" text-anchor="end" fill="{sc}" font-family="Consolas, monospace" font-size="12" font-weight="bold">{html.escape(vstr)}</text>')
        svg.append(f'<text x="{col_x[2] + 12}" y="{y + 40}" fill="#94A3B8" font-family="Consolas, monospace" font-size="10.8">Decaps: {rl.get("decap_count", 0)}  |  {html.escape(str(rl.get("source_label") or "")[:18])}</text>')
        rail_pos[rl["net"]] = (col_x[2], y + 26, col_x[2] + box_w[2], y + 26)

        # Column 4: Loads summary card
        svg.append(f'<rect x="{col_x[3]}" y="{y}" width="{box_w[3]}" height="52" rx="8" fill="#0F172A" stroke="#334155" stroke-width="1.1"/>')
        loads_txt = ", ".join(rl.get("loads_sample") or [])[:26] or "—"
        svg.append(f'<text x="{col_x[3] + 12}" y="{y + 21}" fill="#E2E8F0" font-family="Consolas, monospace" font-size="11.5">{rl.get("load_count", 0)} load(s) · {html.escape(st)}</text>')
        svg.append(f'<text x="{col_x[3] + 12}" y="{y + 40}" fill="#94A3B8" font-family="Consolas, monospace" font-size="10.5">{html.escape(loads_txt)}</text>')
        svg.append(f'<line x1="{col_x[2] + box_w[2]}" y1="{y + 26}" x2="{col_x[3]}" y2="{y + 26}" stroke="{sc}" stroke-opacity="0.55" stroke-width="1.4"/>')

    # Edges: source->regulator & regulator->rail
    for ed in report.get("edges") or []:
        f_node, t_node = ed["from"], ed["to"]
        if f_node in src_pos and t_node in reg_pos:
            x1, y1 = src_pos[f_node]
            x2, y2 = reg_pos[t_node][0], reg_pos[t_node][1]
            svg.append(f'<path d="M {x1:.1f} {y1:.1f} C {(x1 + x2) / 2:.1f} {y1:.1f}, {(x1 + x2) / 2:.1f} {y2:.1f}, {x2:.1f} {y2:.1f}" fill="none" stroke="#38BDF8" stroke-opacity="0.7" stroke-width="1.5"/>')
        elif f_node in rail_pos and t_node in reg_pos:
            x1, y1 = rail_pos[f_node][0], rail_pos[f_node][1]
            x2, y2 = reg_pos[t_node][0], reg_pos[t_node][1]
            svg.append(f'<path d="M {x1:.1f} {y1:.1f} C {x1 - 40:.1f} {y1:.1f}, {x2 - 40:.1f} {y2:.1f}, {x2:.1f} {y2:.1f}" fill="none" stroke="#94A3B8" stroke-dasharray="4,3" stroke-opacity="0.55" stroke-width="1.2"/>')
        elif f_node in reg_pos and t_node in rail_pos:
            x1, y1 = reg_pos[f_node][2], reg_pos[f_node][3]
            x2, y2 = rail_pos[t_node][0], rail_pos[t_node][1]
            svg.append(f'<path d="M {x1:.1f} {y1:.1f} C {(x1 + x2) / 2:.1f} {y1:.1f}, {(x1 + x2) / 2:.1f} {y2:.1f}, {x2:.1f} {y2:.1f}" fill="none" stroke="#A78BFA" stroke-opacity="0.8" stroke-width="1.7"/>')

    # Footer findings strip
    fy0 = header_h + body_h
    svg.append(f'<rect x="0" y="{fy0}" width="{canvas_w}" height="{footer_h}" fill="#0F172A"/>')
    if not findings:
        svg.append(f'<text x="24" y="{fy0 + 32}" fill="#10B981" font-family="Consolas, monospace" font-size="13">No burn-board / supply-range / CC pull-down / LED current-limit findings detected.</text>')
    else:
        for fi, fnd in enumerate(findings[:5]):
            fc = "#EF4444" if str(fnd.get("severity") or "error").lower() == "error" else "#F59E0B"
            msg = f"[{fnd.get('code', 'FINDING')}] {fnd.get('ref', '')}: {str(fnd.get('message') or '')[:122]}"
            svg.append(f'<text x="24" y="{fy0 + 26 + fi * 22}" fill="{fc}" font-family="Consolas, monospace" font-size="12">{html.escape(msg)}</text>')
    svg.append("</svg>")
    return "\n".join(svg)
