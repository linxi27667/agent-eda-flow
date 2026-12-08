"""Schematic Reverse Physics Solver, 4-Layer Voltage-Tree Propagator & ESD Auditor (`v0.8.0`).

Parses passive engineering values (`68kΩ`, `4k7`, `100nF`, `10uF/6.3V`, `22pF`) directly from
`.eprj3` / `.epro2` / `.enet` and reverse-computes physical behavior:
  1. Regulator `FB / ADJ` voltage dividers + Fixed-output LDO recognition -> actual `V_out`;
  2. Zero-Declaration 4-Tier Voltage Propagation: propagates solved/declared rail voltages across
     0-ohm jumpers, inductors (`L*`), ferrite beads (`FB*`), and fuses (`F*`);
  3. Capacitor Voltage Rating & Derating Check (`CAP_VOLTAGE_UNDERRATED`) + USB Type-C UFP `5.1kΩ`
     `CC1/CC2` Pull-Down Verification (`USBC_CC_PULLDOWN_MISSING`);
  4. High-voltage `ADC` sensing dividers -> full-scale `V_adc` (`<= 3.35V` MCU safety check) & power `P`;
  5. `RC` filters -> `-3dB` cutoff `f_c` & `tau`; Crystal (`X*`) load caps -> effective `C_L`;
  6. External Connector (`CN* / J* / USB* / RJ* / SIM*`) pin-by-pin ESD / TVS / Opto / Surge matrix.
"""

from __future__ import annotations

import math
import re
from collections import deque
from typing import Any

GND_NETS = {"GND", "AGND", "PGND", "DGND", "EARTH", "PE", "CHASSIS"}

REGULATOR_VREF_TABLE: list[tuple[re.Pattern[str], float, str]] = [
    (re.compile(r"TPS54360|TPS54331|TPS54560|MP1584|MP2359|MP2451|MP2459", re.IGNORECASE), 0.800, "Buck 0.80V Vref"),
    (re.compile(r"TPS54202|TPS562200|TPS563200", re.IGNORECASE), 0.768, "Buck 0.768V Vref"),
    (re.compile(r"MIC29302|MIC29502|MIC29152", re.IGNORECASE), 1.240, "LDO 1.24V Vref"),
    (re.compile(r"AMS1117|TLV1117|LM1117|LD1117|LM317", re.IGNORECASE), 1.250, "LDO 1.25V Vref"),
    (re.compile(r"LM2596|LM2576|XL4015|XL1509", re.IGNORECASE), 1.230, "Buck 1.23V Vref"),
    (re.compile(r"SY8089|SY8088|MT2492|TLV62569|AP63200", re.IGNORECASE), 0.600, "Buck 0.60V Vref"),
]

FIXED_LDO_VOUT_TABLE: list[tuple[re.Pattern[str], float]] = [
    (re.compile(r"(AMS1117|TLV1117|LM1117|LD1117)[-_.]?3\.?3|ME6217C33|HT7333|XC6206P33|RT9013[-_]?33", re.IGNORECASE), 3.3),
    (re.compile(r"(AMS1117|TLV1117|LM1117)[-_.]?5\.?0|78M05|L7805|HT7550", re.IGNORECASE), 5.0),
    (re.compile(r"(AMS1117|TLV1117)[-_.]?1\.?8|RT9013[-_]?18|XC6206P18", re.IGNORECASE), 1.8),
    (re.compile(r"(AMS1117|TLV1117)[-_.]?1\.?2", re.IGNORECASE), 1.2),
]

RAIL_VOLTAGE_HINTS: list[tuple[re.Pattern[str], float]] = [
    (re.compile(r"24V", re.IGNORECASE), 24.0),
    (re.compile(r"12V", re.IGNORECASE), 12.0),
    (re.compile(r"(5V|VBUS)", re.IGNORECASE), 5.0),
    (re.compile(r"3V8|3\.8V|VBAT", re.IGNORECASE), 3.8),
    (re.compile(r"3V3|3\.3V", re.IGNORECASE), 3.3),
    (re.compile(r"1V8|1\.8V", re.IGNORECASE), 1.8),
    (re.compile(r"1V2|1\.2V", re.IGNORECASE), 1.2),
]

PROTECTION_MPN_RE = re.compile(
    r"(SMBJ|SMCJ|SMAJ|TVS|ESD|PESD|PSM712|TPD4E|SRV05|USBLC6|PRTR5V|10D\d+|MOV|PPTC|ASMD|BSMD|EL357|PC817|TLP|HR911105)",
    re.IGNORECASE,
)

PD_CONTROLLER_MPN_RE = re.compile(r"(FUSB302|CH224|HUSB238|STUSB4500|IP2721|TPS6598)", re.IGNORECASE)
CAP_RATED_V_RE = re.compile(r"(?:/|\s|\()(\d+(?:\.\d+)?)\s*V\b", re.IGNORECASE)

SCALE_FACTORS = {
    "p": 1e-12,
    "n": 1e-9,
    "u": 1e-6,
    "µ": 1e-6,
    "μ": 1e-6,
    "m": 1e-3,
    "": 1.0,
    "k": 1e3,
    "K": 1e3,
    "M": 1e6,
    "G": 1e9,
}


def parse_eng_value(raw: str, expected_kind: str | None = None) -> float | None:
    """Parse human/schematic values like `'68kΩ'`, `'4k7'`, `'330R'`, `'100nF'`, `'2.2uF/50V'`, `'0Ω'`."""
    if not raw:
        return None
    s = raw.strip().split("/")[0].split("(")[0].strip()
    if not s or s.upper() in {"NC", "DNP", "TBD"}:
        return None

    m_short = re.match(r"^(\d+)([rRkKmMuUnNpP])(\d+)$", s)
    if m_short:
        whole, sep, frac = m_short.groups()
        num = float(f"{whole}.{frac}")
        if sep in {"r", "R"}:
            return num
        factor = SCALE_FACTORS.get(sep if sep == "M" else sep.lower(), 1.0)
        return num * factor

    m = re.search(r"(\d+(?:\.\d+)?)\s*([pnuµμmkKMG]?)\s*(Ω|ohm|R|F|H|Hz|V)?\b", s, re.IGNORECASE)
    if not m:
        return None
    val = float(m.group(1))
    prefix = m.group(2)
    unit = (m.group(3) or "").strip()

    if expected_kind == "R" and prefix in {"m"} and unit.lower() not in {"ohm", "ω", "r"}:
        return None
    if expected_kind == "C" and prefix == "" and unit.upper() != "F" and val > 1.0:
        return None

    if prefix == "M" and (expected_kind == "R" or unit.lower() in {"ohm", "ω", "hz", ""}):
        scale = 1e6
    elif prefix == "m":
        scale = 1e-3
    else:
        scale = SCALE_FACTORS.get(prefix, 1.0)
    return val * scale


def _parse_cap_rated_voltage(raw_val: str, raw_mpn: str) -> float | None:
    for text in (raw_val, raw_mpn):
        m = CAP_RATED_V_RE.search(text or "")
        if m:
            v = float(m.group(1))
            if 1.5 <= v <= 2000.0:
                return v
    return None


NON_RAIL_SIGNAL_RE = re.compile(
    r"(^|_)(FB|ADJ|VFB|FEEDBACK|SENSE|SNS|ADC|AIN|EN|SHDN|PG|PGOOD|SW|LX|BOOT|BST|UART|TX|RX|TXD|RXD|SDA|SCL|MOSI|MISO|SCK|CLK|PWM|OUT\d+)($|_|\d)",
    re.IGNORECASE,
)


def infer_rail_voltage(net_name: str) -> float | None:
    if not net_name or net_name.upper() in GND_NETS:
        return 0.0
    if NON_RAIL_SIGNAL_RE.search(net_name):
        return None
    for pat, v in RAIL_VOLTAGE_HINTS:
        if pat.search(net_name):
            return v
    return None


def solve_schematic_physics(enet: dict[str, Any]) -> dict[str, Any]:
    """Extract & verify regulator Vout, 4-tier propagated rail voltages, cap derating, Type-C CC, ADC dividers, RC/XTAL & ESD."""
    comps = enet.get("components") or {}

    resistors: dict[str, dict[str, Any]] = {}
    capacitors: dict[str, dict[str, Any]] = {}
    pass_through_edges: list[tuple[str, str]] = []  # 0-ohm R, inductors L*, ferrite beads FB*, fuses F*
    crystals: dict[str, dict[str, Any]] = {}
    ics: dict[str, dict[str, Any]] = {}
    connectors: dict[str, dict[str, Any]] = {}
    protectors_on_net: set[str] = set()
    pd_controller_nets: set[str] = set()
    net_to_parts: dict[str, list[tuple[str, str, str]]] = {}

    for _cid, comp in comps.items():
        props = comp.get("props") or {}
        des = str(props.get("Designator") or "").strip()
        if not des:
            continue
        add_bom = str(props.get("Add into BOM") or "yes").strip().lower() not in {"no", "false", "0"}
        val_s = str(props.get("Value") or "").strip()
        mpn = str(props.get("Manufacturer Part") or "").strip()
        pin_map = comp.get("pinInfoMap") or {}

        pins_clean: list[tuple[str, str, str]] = []
        for pno, pinfo in pin_map.items():
            pname = str(pinfo.get("name") or pno)
            pnet = str(pinfo.get("net") or "").strip()
            if pnet and pnet.upper() != "NC":
                pins_clean.append((str(pno), pname, pnet))
                net_to_parts.setdefault(pnet, []).append((des, str(pno), pname))

        u_des = des.upper()
        if PD_CONTROLLER_MPN_RE.search(mpn) or PD_CONTROLLER_MPN_RE.search(val_s):
            for _pno, _pn, pnet in pins_clean:
                pd_controller_nets.add(pnet)

        if PROTECTION_MPN_RE.search(mpn) or PROTECTION_MPN_RE.search(val_s) or u_des.startswith(("F", "TVS", "RV")):
            for _pno, _pname, pnet in pins_clean:
                if pnet.upper() not in GND_NETS:
                    protectors_on_net.add(pnet)
        elif u_des.startswith("D") and len(pins_clean) >= 2:
            nets_non_gnd = [n for _, _, n in pins_clean if n.upper() not in GND_NETS]
            if any(n.upper() in GND_NETS for _, _, n in pins_clean):
                protectors_on_net.update(nets_non_gnd)

        if re.match(r"^(L|FB|F)\d+$", u_des) and add_bom and len(pins_clean) == 2:
            n_a, n_b = pins_clean[0][2], pins_clean[1][2]
            if n_a.upper() not in GND_NETS and n_b.upper() not in GND_NETS:
                pass_through_edges.append((n_a, n_b))

        if re.match(r"^R\d+$", u_des) and add_bom and len(pins_clean) == 2:
            rv = parse_eng_value(val_s or mpn, expected_kind="R")
            if rv is not None and rv >= 0.0:
                if rv <= 1.0 and pins_clean[0][2].upper() not in GND_NETS and pins_clean[1][2].upper() not in GND_NETS:
                    pass_through_edges.append((pins_clean[0][2], pins_clean[1][2]))
                elif rv > 0.0:
                    resistors[des] = {"val": rv, "raw": val_s or mpn, "nets": (pins_clean[0][2], pins_clean[1][2])}
        elif re.match(r"^C\d+$", u_des) and add_bom and len(pins_clean) == 2:
            cv = parse_eng_value(val_s or mpn, expected_kind="C")
            rated_v = _parse_cap_rated_voltage(val_s, mpn)
            if cv is not None and cv > 0:
                capacitors[des] = {
                    "val": cv,
                    "raw": val_s or mpn,
                    "rated_v": rated_v,
                    "nets": (pins_clean[0][2], pins_clean[1][2]),
                }
        elif u_des.startswith("X"):
            crystals[des] = {"val_str": val_s or mpn, "pins": pins_clean}
        elif u_des.startswith("U"):
            ics[des] = {"mpn": mpn or val_s, "pins": pins_clean}
        elif u_des.startswith(("CN", "J", "USB", "RJ", "SIM")) and not u_des.startswith("JP"):
            connectors[des] = {"mpn": mpn or val_s, "pins": pins_clean}

    findings: list[dict[str, str]] = []
    regulators_solved: list[dict[str, Any]] = []
    adc_dividers: list[dict[str, Any]] = []
    rc_filters: list[dict[str, Any]] = []
    crystal_caps: list[dict[str, Any]] = []
    rail_voltages: dict[str, float] = {}

    for n in net_to_parts:
        v_hint = infer_rail_voltage(n)
        if v_hint is not None and v_hint > 0.0:
            rail_voltages[n] = v_hint

    # 1. Regulator Feedback Dividers (`FB` / `ADJ`) & Fixed-Output LDO Propagation
    used_divider_nodes: set[str] = set()
    for u_des, ic in ics.items():
        # Check fixed-output LDOs first
        fixed_match = next((v for pat, v in FIXED_LDO_VOUT_TABLE if pat.search(ic["mpn"])), None)
        if fixed_match is not None:
            for _pno, pname, pnet in ic["pins"]:
                if re.search(r"^(V?OUT|OUTPUT)$", pname, re.IGNORECASE) and pnet.upper() not in GND_NETS:
                    rail_voltages.setdefault(pnet, fixed_match)

        vref_match = next(((vref, desc) for pat, vref, desc in REGULATOR_VREF_TABLE if pat.search(ic["mpn"])), None)
        if not vref_match:
            continue
        vref, reg_desc = vref_match
        for _pno, pname, fb_net in ic["pins"]:
            if not re.search(r"^(FB|ADJ|VFB|FEEDBACK)$", pname, re.IGNORECASE) and "FB" not in fb_net.upper():
                continue
            if fb_net.upper() in GND_NETS or infer_rail_voltage(fb_net) not in (None, 0.0):
                continue
            r_connected = [
                (r_des, r_info, r_info["nets"][1] if r_info["nets"][0] == fb_net else r_info["nets"][0])
                for r_des, r_info in resistors.items()
                if fb_net in r_info["nets"]
            ]
            r_gnd = [(rd, ri, onet) for rd, ri, onet in r_connected if onet.upper() in GND_NETS]
            r_top = [(rd, ri, onet) for rd, ri, onet in r_connected if onet.upper() not in GND_NETS]
            if len(r_gnd) == 1 and len(r_top) == 1:
                used_divider_nodes.add(fb_net)
                rt_des, rt_info, out_rail = r_top[0]
                rb_des, rb_info, _ = r_gnd[0]
                vout = vref * (1.0 + rt_info["val"] / rb_info["val"])
                expected_v = infer_rail_voltage(out_rail)
                status = "ok"
                if expected_v and abs(vout - expected_v) / expected_v > 0.08:
                    status = "error"
                    findings.append(
                        {
                            "severity": "error",
                            "category": "REGULATOR_VOUT_MISMATCH",
                            "item": f"{u_des} ({rt_des}/{rb_des})",
                            "msg": f"{u_des} ({ic['mpn']}) feedback {rt_des}={rt_info['raw']} / {rb_des}={rb_info['raw']} produces Vout={vout:.2f}V, mismatching rail '{out_rail}' ({expected_v:.2f}V)!",
                        }
                    )
                else:
                    rail_voltages[out_rail] = round(vout, 3)
                regulators_solved.append(
                    {
                        "ic": u_des,
                        "mpn": ic["mpn"],
                        "type": reg_desc,
                        "fb_net": fb_net,
                        "output_rail": out_rail,
                        "r_top": f"{rt_des} ({rt_info['raw']})",
                        "r_bot": f"{rb_des} ({rb_info['raw']})",
                        "computed_vout_v": round(vout, 3),
                        "expected_rail_v": expected_v,
                        "status": status,
                    }
                )

    # 1b. BFS propagate rail voltages across 0-ohm jumpers, ferrite beads, inductors, and fuses
    adj_pt: dict[str, list[str]] = {}
    for na, nb in pass_through_edges:
        if not NON_RAIL_SIGNAL_RE.search(na) and not NON_RAIL_SIGNAL_RE.search(nb):
            adj_pt.setdefault(na, []).append(nb)
            adj_pt.setdefault(nb, []).append(na)
    q_rails = deque(sorted(rail_voltages))
    while q_rails:
        cur_net = q_rails.popleft()
        cur_v = rail_voltages[cur_net]
        for nxt in adj_pt.get(cur_net, []):
            if nxt not in rail_voltages and nxt.upper() not in GND_NETS:
                rail_voltages[nxt] = cur_v
                q_rails.append(nxt)

    # 1c. Capacitor Rated-Voltage Derating Check (when explicit voltage rating `xxV` is present)
    for c_des, c_info in sorted(capacitors.items()):
        rv_cap = c_info.get("rated_v")
        if rv_cap is None:
            continue
        n1, n2 = c_info["nets"]
        v1 = 0.0 if n1.upper() in GND_NETS else rail_voltages.get(n1)
        v2 = 0.0 if n2.upper() in GND_NETS else rail_voltages.get(n2)
        if v1 is not None and v2 is not None:
            v_bias = abs(v1 - v2)
            if v_bias > rv_cap:
                findings.append(
                    {
                        "severity": "error",
                        "category": "CAP_VOLTAGE_UNDERRATED",
                        "item": f"{c_des} ({c_info['raw']})",
                        "msg": f"Capacitor '{c_des}' rated {rv_cap:g}V is placed across {v_bias:.2f}V ('{n1}'/'{n2}'), causing dielectric breakdown!",
                    }
                )
            elif v_bias > 0.85 * rv_cap:
                findings.append(
                    {
                        "severity": "warning",
                        "category": "CAP_DERATING_MARGIN_LOW",
                        "item": f"{c_des} ({c_info['raw']})",
                        "msg": f"Capacitor '{c_des}' rated {rv_cap:g}V operates at {v_bias:.2f}V (>85% rating; heavy MLCC DC-bias derating).",
                    }
                )

    # 1d. USB Type-C Sink 5.1kΩ CC1/CC2 Pull-Down Check
    for cn_des, cn_info in sorted(connectors.items()):
        cc_pins = [
            (pno, pn, net)
            for pno, pn, net in cn_info["pins"]
            if re.match(r"^CC[12]$", pn.strip(), re.IGNORECASE)
        ]
        has_vbus = any("VBUS" in pn.upper() or "VBUS" in net.upper() for _, pn, net in cn_info["pins"])
        if has_vbus and cc_pins:
            for _pno, pn, cc_net in cc_pins:
                if cc_net in pd_controller_nets:
                    continue
                pd_res = [
                    ri["val"]
                    for ri in resistors.values()
                    if cc_net in ri["nets"]
                    and (ri["nets"][0].upper() in GND_NETS or ri["nets"][1].upper() in GND_NETS)
                ]
                if not pd_res or not any(4400.0 <= rv <= 5800.0 for rv in pd_res):
                    findings.append(
                        {
                            "severity": "error",
                            "category": "USBC_CC_PULLDOWN_MISSING",
                            "item": f"{cn_des}.{pn}",
                            "msg": f"USB Type-C port '{cn_des}' pin {pn} ('{cc_net}') lacks a dedicated 5.1kΩ pull-down to GND (C-to-C cable will output 0V).",
                        }
                    )

    # 2. ADC Voltage-Sensing Dividers (powered by propagated rail voltages!)
    for mid_net, members in net_to_parts.items():
        if mid_net in used_divider_nodes or mid_net.upper() in GND_NETS:
            continue
        touches_adc_or_opamp = any(
            d.upper().startswith("U") and ("ADC" in mid_net.upper() or re.search(r"(IN\d*\+|ADC|AIN)", pn, re.IGNORECASE))
            for d, _pno, pn in members
        )
        if not touches_adc_or_opamp:
            continue
        r_conn = [
            (r_des, r_info, r_info["nets"][1] if r_info["nets"][0] == mid_net else r_info["nets"][0])
            for r_des, r_info in resistors.items()
            if mid_net in r_info["nets"]
        ]
        r_gnd = [(rd, ri, onet) for rd, ri, onet in r_conn if onet.upper() in GND_NETS]
        r_src = [
            (rd, ri, onet)
            for rd, ri, onet in r_conn
            if (onet in rail_voltages and rail_voltages[onet] > 0.0) or infer_rail_voltage(onet) not in (None, 0.0)
        ]
        if len(r_gnd) == 1 and len(r_src) == 1:
            used_divider_nodes.add(mid_net)
            rt_des, rt_info, src_rail = r_src[0]
            rb_des, rb_info, _ = r_gnd[0]
            vin = rail_voltages.get(src_rail) or infer_rail_voltage(src_rail) or 0.0
            v_sense = vin * (rb_info["val"] / (rt_info["val"] + rb_info["val"]))
            p_top_mw = ((vin - v_sense) ** 2 / rt_info["val"]) * 1000.0
            status = "ok"
            if v_sense > 3.35:
                status = "error"
                findings.append(
                    {
                        "severity": "error",
                        "category": "ADC_PIN_OVERVOLTAGE",
                        "item": f"{mid_net} ({rt_des}/{rb_des})",
                        "msg": f"Voltage divider {rt_des}/{rb_des} from '{src_rail}' ({vin}V) outputs {v_sense:.2f}V (> 3.3V MCU ADC limit)!",
                    }
                )
            adc_dividers.append(
                {
                    "sense_net": mid_net,
                    "source_rail": src_rail,
                    "vin_v": vin,
                    "r_top": f"{rt_des} ({rt_info['raw']})",
                    "r_bot": f"{rb_des} ({rb_info['raw']})",
                    "v_sense_v": round(v_sense, 3),
                    "r_top_power_mw": round(p_top_mw, 2),
                    "status": status,
                }
            )

    # 3. RC Low-Pass / Reset / Charge-Bucket Filters
    shunt_caps_by_net: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for c_des, c_info in capacitors.items():
        n1, n2 = c_info["nets"]
        if n1.upper() in GND_NETS and n2 not in rail_voltages and infer_rail_voltage(n2) is None:
            shunt_caps_by_net.setdefault(n2, []).append((c_des, c_info))
        elif n2.upper() in GND_NETS and n1 not in rail_voltages and infer_rail_voltage(n1) is None:
            shunt_caps_by_net.setdefault(n1, []).append((c_des, c_info))

    for r_des, r_info in resistors.items():
        n1, n2 = r_info["nets"]
        if n1.upper() in GND_NETS or n2.upper() in GND_NETS:
            continue
        for target_net in (n1, n2):
            if target_net in used_divider_nodes or target_net not in shunt_caps_by_net:
                continue
            if any(d.upper().startswith("X") for d, _, _ in net_to_parts.get(target_net, [])):
                continue
            for c_des, c_info in shunt_caps_by_net[target_net]:
                fc = 1.0 / (2.0 * math.pi * r_info["val"] * c_info["val"])
                tau_us = r_info["val"] * c_info["val"] * 1e6
                rc_filters.append(
                    {
                        "net": target_net,
                        "resistor": f"{r_des} ({r_info['raw']})",
                        "capacitor": f"{c_des} ({c_info['raw']})",
                        "fc_hz": round(fc, 1),
                        "tau_us": round(tau_us, 2),
                    }
                )

    # 4. Crystal Load Capacitance Validation
    c_stray_pf = 3.0
    for x_des, x_info in crystals.items():
        sig_nets = [n for _pno, _pn, n in x_info["pins"] if n.upper() not in GND_NETS]
        load_c_pf: list[tuple[str, float]] = []
        for snet in sig_nets:
            for c_des, c_info in shunt_caps_by_net.get(snet, []):
                load_c_pf.append((c_des, c_info["val"] * 1e12))
        if len(load_c_pf) == 2:
            (c1_d, c1_v), (c2_d, c2_v) = load_c_pf
            cl_eff = (c1_v * c2_v) / (c1_v + c2_v) + c_stray_pf
            status = "ok"
            if abs(c1_v - c2_v) > 2.0 or not (6.0 <= cl_eff <= 25.0):
                status = "warning"
                findings.append(
                    {
                        "severity": "warning",
                        "category": "CRYSTAL_LOAD_CAP",
                        "item": x_des,
                        "msg": f"Crystal '{x_des}' load caps {c1_d}={c1_v:.1f}pF, {c2_d}={c2_v:.1f}pF give CL≈{cl_eff:.1f}pF (check symmetry / 8..20pF spec).",
                    }
                )
            crystal_caps.append(
                {
                    "crystal": x_des,
                    "freq": x_info["val_str"],
                    "caps": [f"{c1_d}={c1_v:.1f}pF", f"{c2_d}={c2_v:.1f}pF"],
                    "computed_cl_pf": round(cl_eff, 2),
                    "status": status,
                }
            )

    # 5. Connector ESD / Surge Coverage Matrix
    protected_1hop = set(protectors_on_net)
    for _r_des, r_info in resistors.items():
        n1, n2 = r_info["nets"]
        if n1 in protectors_on_net:
            protected_1hop.add(n2)
        elif n2 in protectors_on_net:
            protected_1hop.add(n1)

    for net_name, members in net_to_parts.items():
        has_rly = any(d.upper().startswith("RLY") for d, _, _ in members)
        has_silicon = any(d.upper().startswith(("U", "Q")) for d, _, _ in members)
        if has_rly and not has_silicon:
            protected_1hop.add(net_name)

    connector_audit: list[dict[str, Any]] = []
    for cn_des, cn_info in sorted(connectors.items()):
        non_gnd_pins = [(pno, pn, net) for pno, pn, net in cn_info["pins"] if net.upper() not in GND_NETS]
        if not non_gnd_pins:
            continue
        prot_pins = [f"{pno}({net})" for pno, _pn, net in non_gnd_pins if net in protected_1hop]
        unprot_pins = [f"{pno}({net})" for pno, _pn, net in non_gnd_pins if net not in protected_1hop]
        connector_audit.append(
            {
                "connector": cn_des,
                "mpn": cn_info["mpn"],
                "non_gnd_pins": len(non_gnd_pins),
                "protected_pins": len(prot_pins),
                "unprotected_pins": unprot_pins,
                "coverage_pct": round(100.0 * len(prot_pins) / len(non_gnd_pins), 1),
            }
        )
        if unprot_pins and not cn_des.upper().startswith(("SWD", "JTAG")):
            findings.append(
                {
                    "severity": "warning",
                    "category": "CONNECTOR_ESD_GAP",
                    "item": cn_des,
                    "msg": f"Connector '{cn_des}' has {len(unprot_pins)}/{len(non_gnd_pins)} non-GND pin(s) without direct/1-hop TVS/ESD/Surge/Opto protection: {unprot_pins[:4]}",
                }
            )

    errors = [f for f in findings if f["severity"] == "error"]
    warnings = [f for f in findings if f["severity"] == "warning"]

    return {
        "passed": len(errors) == 0,
        "summary": {
            "regulators_verified": len(regulators_solved),
            "propagated_rails_count": len(rail_voltages),
            "adc_dividers_verified": len(adc_dividers),
            "rc_filters_detected": len(rc_filters),
            "crystals_verified": len(crystal_caps),
            "connectors_audited": len(connector_audit),
            "error_count": len(errors),
            "warning_count": len(warnings),
        },
        "propagated_rail_voltages": dict(sorted(rail_voltages.items())),
        "regulators": regulators_solved,
        "adc_dividers": adc_dividers,
        "rc_filters": rc_filters,
        "crystals": crystal_caps,
        "connector_esd_matrix": connector_audit,
        "findings": findings,
    }
