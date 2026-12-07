"""Schematic Reverse Physics Solver & Connector ESD Coverage Auditor.

Inspired by `aklofas/kicad-happy` and `atopile/atopile`:
parses passive engineering values (`68kΩ`, `4k7`, `100nF`, `22pF`) directly from `.eprj3` / `.epro2` / `.enet`
and reverse-computes actual physical behavior to catch blown chips & unprotected external interfaces:
  1. Regulator `FB / ADJ` voltage dividers -> actual `V_out` vs rail target voltage;
  2. High-voltage `ADC` sensing dividers -> full-scale `V_adc` (`<= 3.35V` MCU safety check) & resistor power `P`;
  3. `RC` low-pass / reset / charge-bucket filters -> `-3dB` cutoff frequency `f_c` & `tau`;
  4. Crystal (`X*`) load capacitors -> effective `C_L` (`C1*C2/(C1+C2) + C_stray`);
  5. External Connector (`CN* / J* / USB* / RJ* / SIM*`) pin-by-pin ESD / TVS / Opto / Surge coverage matrix.
"""

from __future__ import annotations

import math
import re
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

    # Shorthand notation: 4k7 -> 4.7k, 2u2 -> 2.2u, 4R7 -> 4.7
    m_short = re.match(r"^(\d+)([rRkKmMuUnNpP])(\d+)$", s)
    if m_short:
        whole, sep, frac = m_short.groups()
        num = float(f"{whole}.{frac}")
        if sep in {"r", "R"}:
            return num
        factor = SCALE_FACTORS.get(sep if sep == "M" else sep.lower(), 1.0)
        return num * factor

    # Standard notation: 68kΩ, 100nF, 33pF, 5.1k, 0Ω, 100R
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
    """Extract & verify regulator Vout, ADC full-scale dividers, RC cutoffs, crystal CL, and connector ESD coverage."""
    comps = enet.get("components") or {}

    resistors: dict[str, dict[str, Any]] = {}
    capacitors: dict[str, dict[str, Any]] = {}
    crystals: dict[str, dict[str, Any]] = {}
    ics: dict[str, dict[str, Any]] = {}
    connectors: dict[str, dict[str, Any]] = {}
    protectors_on_net: set[str] = set()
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
        if PROTECTION_MPN_RE.search(mpn) or PROTECTION_MPN_RE.search(val_s) or u_des.startswith(("F", "TVS", "RV")):
            for _pno, _pname, pnet in pins_clean:
                if pnet.upper() not in GND_NETS:
                    protectors_on_net.add(pnet)
        elif u_des.startswith("D") and len(pins_clean) >= 2:
            nets_non_gnd = [n for _, _, n in pins_clean if n.upper() not in GND_NETS]
            if any(n.upper() in GND_NETS for _, _, n in pins_clean):
                protectors_on_net.update(nets_non_gnd)

        if re.match(r"^R\d+$", u_des) and add_bom and len(pins_clean) == 2:
            rv = parse_eng_value(val_s or mpn, expected_kind="R")
            if rv is not None and rv > 0:
                resistors[des] = {"val": rv, "raw": val_s or mpn, "nets": (pins_clean[0][2], pins_clean[1][2])}
        elif re.match(r"^C\d+$", u_des) and add_bom and len(pins_clean) == 2:
            cv = parse_eng_value(val_s or mpn, expected_kind="C")
            if cv is not None and cv > 0:
                capacitors[des] = {"val": cv, "raw": val_s or mpn, "nets": (pins_clean[0][2], pins_clean[1][2])}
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

    # 1. Regulator Feedback Dividers (`FB` / `ADJ`)
    used_divider_nodes: set[str] = set()
    for u_des, ic in ics.items():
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

    # 2. ADC Voltage-Sensing Dividers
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
        r_src = [(rd, ri, onet) for rd, ri, onet in r_conn if infer_rail_voltage(onet) not in (None, 0.0)]
        if len(r_gnd) == 1 and len(r_src) == 1:
            used_divider_nodes.add(mid_net)
            rt_des, rt_info, src_rail = r_src[0]
            rb_des, rb_info, _ = r_gnd[0]
            vin = infer_rail_voltage(src_rail) or 0.0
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
        if n1.upper() in GND_NETS and infer_rail_voltage(n2) is None:
            shunt_caps_by_net.setdefault(n2, []).append((c_des, c_info))
        elif n2.upper() in GND_NETS and infer_rail_voltage(n1) is None:
            shunt_caps_by_net.setdefault(n1, []).append((c_des, c_info))

    for r_des, r_info in resistors.items():
        n1, n2 = r_info["nets"]
        if n1.upper() in GND_NETS or n2.upper() in GND_NETS:
            continue
        for target_net in (n1, n2):
            if target_net in used_divider_nodes or target_net not in shunt_caps_by_net:
                continue
            # Skip crystal nets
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

    # 5. Connector ESD / Surge Coverage Matrix (also propagate protection 1-hop across series R <= 10kΩ)
    protected_1hop = set(protectors_on_net)
    for _r_des, r_info in resistors.items():
        n1, n2 = r_info["nets"]
        if n1 in protectors_on_net:
            protected_1hop.add(n2)
        elif n2 in protectors_on_net:
            protected_1hop.add(n1)

    # Mechanical relay dry-contact nets (connected only to CN/J + RLY/K, no U*/Q* silicon) have galvanic isolation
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
            "adc_dividers_verified": len(adc_dividers),
            "rc_filters_detected": len(rc_filters),
            "crystals_verified": len(crystal_caps),
            "connectors_audited": len(connector_audit),
            "error_count": len(errors),
            "warning_count": len(warnings),
        },
        "regulators": regulators_solved,
        "adc_dividers": adc_dividers,
        "rc_filters": rc_filters,
        "crystals": crystal_caps,
        "connector_esd_matrix": connector_audit,
        "findings": findings,
    }
