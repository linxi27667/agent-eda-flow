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
    (re.compile(r"TPS54360|TPS54331|TPS54560|TPS6213\d|TPS62140|TPS62150|MP1584|MP2359|MP2451|MP2459", re.IGNORECASE), 0.800, "Buck 0.80V Vref"),
    (re.compile(r"TPS54202|TPS562200|TPS563200", re.IGNORECASE), 0.768, "Buck 0.768V Vref"),
    (re.compile(r"MIC29302|MIC29502|MIC29152", re.IGNORECASE), 1.240, "LDO 1.24V Vref"),
    (re.compile(r"AMS1117|TLV1117|LM1117|LD1117|LM317", re.IGNORECASE), 1.250, "LDO 1.25V Vref"),
    (re.compile(r"LM2596|LM2576|XL4015|XL1509", re.IGNORECASE), 1.230, "Buck 1.23V Vref"),
    (re.compile(r"SY8089|SY8088|SY8113|MP8759|MT2492|TLV62569|AP63200", re.IGNORECASE), 0.600, "Buck 0.60V Vref"),
]

FIXED_LDO_VOUT_TABLE: list[tuple[re.Pattern[str], float]] = [
    (re.compile(r"(AMS1117|TLV1117|LM1117|LD1117)[-_.]?3\.?3|ME6217C33|HT7333|XC6206P33|RT9013[-_]?33|LP5907(?:[A-Z]{2,4})?[-_.]?3\.?3", re.IGNORECASE), 3.3),
    (re.compile(r"(AMS1117|TLV1117|LM1117)[-_.]?5\.?0|78M05|L7805|HT7550", re.IGNORECASE), 5.0),
    (re.compile(r"LP5907(?:[A-Z]{2,4})?[-_.]?3\.?0", re.IGNORECASE), 3.0),
    (re.compile(r"LP5907(?:[A-Z]{2,4})?[-_.]?2\.?8", re.IGNORECASE), 2.8),
    (re.compile(r"(AMS1117|TLV1117)[-_.]?1\.?8|RT9013[-_]?18|XC6206P18|LP5907(?:[A-Z]{2,4})?[-_.]?1\.?8", re.IGNORECASE), 1.8),
    (re.compile(r"(AMS1117|TLV1117)[-_.]?1\.?2|LP5907(?:[A-Z]{2,4})?[-_.]?1\.?2", re.IGNORECASE), 1.2),
]

RAIL_VOLTAGE_HINTS: list[tuple[re.Pattern[str], float]] = [
    (re.compile(r"(?:^|[_-])(?:NEG|N|VEE|AVEE)[_-]?15V|^-15V", re.IGNORECASE), -15.0),
    (re.compile(r"(?:^|[_-])(?:NEG|N|VEE|AVEE)[_-]?12V|^-12V", re.IGNORECASE), -12.0),
    (re.compile(r"(?:^|[_-])(?:NEG|N|VEE|AVEE)[_-]?5V|^-5V", re.IGNORECASE), -5.0),
    (re.compile(r"(?:^|[_-])(?:NEG|N|VEE|AVEE)[_-]?3V3|^-3\.?3V", re.IGNORECASE), -3.3),
    (re.compile(r"24V", re.IGNORECASE), 24.0),
    (re.compile(r"12V", re.IGNORECASE), 12.0),
    (re.compile(r"(5V|VBUS)", re.IGNORECASE), 5.0),
    (re.compile(r"3V8|3\.8V|VBAT", re.IGNORECASE), 3.8),
    (re.compile(r"3V3|3\.3V", re.IGNORECASE), 3.3),
    (re.compile(r"2V8|2\.8V", re.IGNORECASE), 2.8),
    (re.compile(r"2V5|2\.5V", re.IGNORECASE), 2.5),
    (re.compile(r"1V8|1\.8V", re.IGNORECASE), 1.8),
    (re.compile(r"1V5|1\.5V", re.IGNORECASE), 1.5),
    (re.compile(r"1V35|1\.35V", re.IGNORECASE), 1.35),
    (re.compile(r"1V2|1\.2V", re.IGNORECASE), 1.2),
    (re.compile(r"1V1|1\.1V", re.IGNORECASE), 1.1),
    (re.compile(r"0V9|0\.9V", re.IGNORECASE), 0.9),
    (re.compile(r"0V85|0\.85V", re.IGNORECASE), 0.85),
    (re.compile(r"0V8|0\.8V", re.IGNORECASE), 0.8),
    (re.compile(r"0V75|0\.75V", re.IGNORECASE), 0.75),
    (re.compile(r"0V6|0\.6V", re.IGNORECASE), 0.6),
    (re.compile(r"0V55|0\.55V", re.IGNORECASE), 0.55),
]

RK806_DEFAULT_RAIL_HINTS: list[tuple[re.Pattern[str], float]] = [
    (re.compile(r"VDD_CPU_BIG[01]|VDD_CPU_LIT|VDD_DDR(?!Q|2)", re.IGNORECASE), 0.85),
    (re.compile(r"VDD_GPU|VDD_NPU|VDD_LOG|VDD_VDENC", re.IGNORECASE), 0.75),
    (re.compile(r"VDDQ_DDR|VDD2_DDR|VDD_DDR_S0", re.IGNORECASE), 1.1),
]

PROTECTION_MPN_RE = re.compile(
    r"(SMBJ|SMCJ|SMAJ|TVS|ESD|PESD|PSM712|TPD4E|SRV05|USBLC6|PRTR5V|10D\d+|MOV|PPTC|ASMD|BSMD|EL357|PC817|TLP|HR911105)",
    re.IGNORECASE,
)

PD_CONTROLLER_MPN_RE = re.compile(r"(FUSB302|CH224|HUSB238|STUSB4500|IP2721|TPS6598)", re.IGNORECASE)
CAP_RATED_V_RE = re.compile(r"(?:/|\s|\()(\d+(?:\.\d+)?)\s*V\b", re.IGNORECASE)
ACTIVE_XO_RE = re.compile(r"(SG-8018|SG-8002|OSC-SMD|SIT8\d+|ASE-\d+|ECS-\d+.*OSC)", re.IGNORECASE)
INTERNAL_LDO_SEED_RE = re.compile(r"(VCAP\d*|VDDCR|PN532_[DS]VDD|VDD_EXT\w*|^USIM\d*_VDD$)", re.IGNORECASE)

KNOWN_CRYSTAL_SPECS: list[tuple[re.Pattern[str], float, float]] = [
    # (pattern, nominal_cl_pf, max_esr_ohm)
    (re.compile(r"C70591|X32252712MSB4SI", re.IGNORECASE), 20.0, 50.0),
    (re.compile(r"C113669|X32252712MOB4SI", re.IGNORECASE), 12.0, 50.0),
    (re.compile(r"C9006|X322525MOB4SI", re.IGNORECASE), 12.0, 40.0),
    (re.compile(r"C9002|C12674|X32258MSB4SI", re.IGNORECASE), 12.0, 60.0),
    (re.compile(r"X322512MSB4SI", re.IGNORECASE), 20.0, 60.0),
]


def parse_crystal_freq_hz(val_str: str, mpn_str: str = "") -> float | None:
    """Parse crystal/oscillator frequency in Hz from schematic value (`'27.12MHz'`) or MPN (`'X32252712MOB4SI'`)."""
    combined = f"{val_str} {mpn_str}"
    m = re.search(r"(\d+(?:\.\d+)?)\s*([kKmM])\s*Hz\b", combined)
    if m:
        num = float(m.group(1))
        return num * (1e6 if m.group(2).upper() == "M" else 1e3)
    m_mpn_27 = re.search(r"3225(2712|2500|2400|1600|1200)", combined)
    if m_mpn_27:
        code = m_mpn_27.group(1)
        return (27.12e6 if code == "2712" else float(code) / 100.0 * 1e6)
    if re.search(r"32258M", combined, re.IGNORECASE):
        return 8.0e6
    if "32.768" in combined or "32768" in combined:
        return 32768.0
    return None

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
            lcsc_s = str(props.get("Supplier Part") or "").strip()
            fp_s = str(props.get("FootprintName") or "").strip()
            # Exclude European/Chinese `X*` connector designators (e.g. GH125 / JST / HDR / WAFER) from crystal checks
            if re.search(r"(?:CONN|HDR|HEADER|WAFER|JST|GH125|PH2\.0|XH2\.54|SH1\.0|PINHDR|SOCKET|JACK)", f"{mpn} {val_s} {fp_s}", re.IGNORECASE):
                connectors[des] = {"mpn": mpn or val_s, "value": val_s, "footprint": fp_s, "pins": pins_clean}
            else:
                crystals[des] = {"val_str": val_s or mpn, "mpn": mpn, "lcsc": lcsc_s, "footprint": fp_s, "pins": pins_clean}
        elif u_des.startswith("U"):
            ics[des] = {"mpn": mpn or val_s, "pins": pins_clean}
        elif u_des.startswith(("CN", "J", "USB", "RJ", "SIM")) and not u_des.startswith("JP"):
            fp_cn = str(props.get("FootprintName") or "").strip()
            connectors[des] = {"mpn": mpn or val_s, "value": val_s, "footprint": fp_cn, "pins": pins_clean}

    findings: list[dict[str, str]] = []
    regulators_solved: list[dict[str, Any]] = []
    adc_dividers: list[dict[str, Any]] = []
    rc_filters: list[dict[str, Any]] = []
    crystal_caps: list[dict[str, Any]] = []
    rail_voltages: dict[str, float] = {}

    for n in net_to_parts:
        v_hint = infer_rail_voltage(n)
        if v_hint is not None and abs(v_hint) > 0.0:
            rail_voltages[n] = v_hint

    # 1. Regulator Feedback Dividers (`FB` / `ADJ`), Fixed-Output LDOs, LM27762 Dual-Rail, TPS51200 VTT & RK806 PMIC
    used_divider_nodes: set[str] = set()
    for u_des, ic in ics.items():
        mpn_ic = ic["mpn"]

        # 1a. Dual +/- Charge-Pump + LDO: LM27762 (`FB+` Vref=+1.20V, `FB-` Vref=-1.22V)
        if re.search(r"LM27762", mpn_ic, re.IGNORECASE):
            for _pno, pname, fb_net in ic["pins"]:
                pn_u = pname.strip().upper()
                fn_u = fb_net.strip().upper()
                is_fb_pos = bool(re.match(r"^(?:FB\+|FBP|FB_?POS|FB_?P)$", pn_u) or re.search(r"(?:^|_)FB_?(?:POS|P)(?:$|_)", fn_u))
                is_fb_neg = bool(re.match(r"^(?:FB-|FBN|FB_?NEG|FB_?N)$", pn_u) or re.search(r"(?:^|_)FB_?(?:NEG|N)(?:$|_)", fn_u))
                if not (is_fb_pos or is_fb_neg):
                    continue
                if fn_u in GND_NETS:
                    continue
                vref_lm = -1.220 if is_fb_neg else 1.200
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
                    vout = vref_lm * (1.0 + rt_info["val"] / rb_info["val"])
                    expected_v = infer_rail_voltage(out_rail)
                    if expected_v is not None and is_fb_neg and expected_v > 0:
                        expected_v = -expected_v
                    status = "ok"
                    if expected_v is not None and abs(expected_v) > 0.0 and abs(abs(vout) - abs(expected_v)) / abs(expected_v) > 0.08:
                        status = "error"
                        findings.append(
                            {
                                "severity": "error",
                                "category": "REGULATOR_VOUT_MISMATCH",
                                "item": f"{u_des} ({rt_des}/{rb_des})",
                                "msg": f"{u_des} ({mpn_ic}) feedback {rt_des}={rt_info['raw']} / {rb_des}={rb_info['raw']} produces Vout={vout:.2f}V, mismatching rail '{out_rail}' ({expected_v:.2f}V)!",
                            }
                        )
                    else:
                        rail_voltages[out_rail] = round(vout, 3)
                    regulators_solved.append(
                        {
                            "ic": u_des,
                            "mpn": mpn_ic,
                            "type": "LM27762 Negative LDO -1.22V Vref" if is_fb_neg else "LM27762 Positive LDO +1.20V Vref",
                            "fb_net": fb_net,
                            "output_rail": out_rail,
                            "r_top": f"{rt_des} ({rt_info['raw']})",
                            "r_bot": f"{rb_des} ({rb_info['raw']})",
                            "computed_vout_v": round(vout, 3),
                            "expected_rail_v": expected_v,
                            "status": status,
                        }
                    )
            continue

        # 1b. DDR VTT Termination LDO: TPS51200 (`VTT = 0.5 * VDDQ`, `REFOUT = REFIN`)
        if re.search(r"TPS51200", mpn_ic, re.IGNORECASE):
            vldoin_v: float | None = None
            refin_v: float | None = None
            vtt_net: str | None = None
            refout_net: str | None = None
            for _pno, pname, pnet in ic["pins"]:
                pn_u = pname.strip().upper()
                if pn_u in {"VLDOIN", "VDDQ", "VDDQSNS"} and pnet.upper() not in GND_NETS:
                    vv = rail_voltages.get(pnet) or infer_rail_voltage(pnet)
                    if vv and vv > 0.0:
                        vldoin_v = vv
                elif pn_u == "REFIN" and pnet.upper() not in GND_NETS:
                    # Check if REFIN has a resistor divider from VDDQ to GND
                    r_conn_ref = [
                        (r_des, r_info, r_info["nets"][1] if r_info["nets"][0] == pnet else r_info["nets"][0])
                        for r_des, r_info in resistors.items()
                        if pnet in r_info["nets"]
                    ]
                    rg_ref = [(rd, ri, onet) for rd, ri, onet in r_conn_ref if onet.upper() in GND_NETS]
                    rt_ref = [(rd, ri, onet) for rd, ri, onet in r_conn_ref if onet.upper() not in GND_NETS]
                    if len(rg_ref) == 1 and len(rt_ref) == 1:
                        used_divider_nodes.add(pnet)
                        src_v = rail_voltages.get(rt_ref[0][2]) or infer_rail_voltage(rt_ref[0][2])
                        if src_v and src_v > 0.0:
                            refin_v = src_v * (rg_ref[0][1]["val"] / (rt_ref[0][1]["val"] + rg_ref[0][1]["val"]))
                    else:
                        rv_dir = rail_voltages.get(pnet) or infer_rail_voltage(pnet)
                        if rv_dir and rv_dir > 0.0:
                            refin_v = rv_dir
                elif pn_u in {"VO", "VTT", "VOUT"} and pnet.upper() not in GND_NETS:
                    vtt_net = pnet
                elif pn_u == "REFOUT" and pnet.upper() not in GND_NETS:
                    refout_net = pnet
            solved_vtt = refin_v if refin_v is not None else (0.5 * vldoin_v if vldoin_v is not None else None)
            if solved_vtt is not None and vtt_net:
                expected_vtt = infer_rail_voltage(vtt_net)
                status_vtt = "ok"
                if expected_vtt and abs(solved_vtt - expected_vtt) / expected_vtt > 0.08:
                    status_vtt = "error"
                    findings.append(
                        {
                            "severity": "error",
                            "category": "REGULATOR_VOUT_MISMATCH",
                            "item": f"{u_des} (VTT)",
                            "msg": f"{u_des} ({mpn_ic}) produces VTT={solved_vtt:.3f}V (0.5*VDDQ), mismatching rail '{vtt_net}' ({expected_vtt:.3f}V)!",
                        }
                    )
                else:
                    rail_voltages[vtt_net] = round(solved_vtt, 3)
                if refout_net:
                    rail_voltages.setdefault(refout_net, round(solved_vtt, 3))
                regulators_solved.append(
                    {
                        "ic": u_des,
                        "mpn": mpn_ic,
                        "type": "DDR VTT Termination LDO (0.5 * VDDQ)",
                        "fb_net": "REFIN",
                        "output_rail": vtt_net,
                        "r_top": "",
                        "r_bot": "",
                        "computed_vout_v": round(solved_vtt, 3),
                        "expected_rail_v": expected_vtt,
                        "status": status_vtt,
                    }
                )
            continue

        # 1c. Rockchip Multi-Buck/LDO Programmable PMIC: RK806 (`RK806-1`, `RK806-2`)
        if re.search(r"RK806", mpn_ic, re.IGNORECASE):
            pmic_rails: dict[str, float] = {}
            ind_adj: dict[str, list[str]] = {}
            for na, nb in pass_through_edges:
                ind_adj.setdefault(na, []).append(nb)
                ind_adj.setdefault(nb, []).append(na)
            for _pno, pname, pnet in ic["pins"]:
                pn_u = pname.strip().upper()
                if pnet.upper() in GND_NETS:
                    continue
                cand_rails: list[str] = []
                if re.match(r"^(?:FB\d+|PLDO\d+|NLDO\d+|LDO\d+)$", pn_u):
                    cand_rails.append(pnet)
                elif re.match(r"^SW\d+$", pn_u):
                    cand_rails.extend(ind_adj.get(pnet, []))
                for cr in cand_rails:
                    if cr.upper() in GND_NETS or NON_RAIL_SIGNAL_RE.search(cr):
                        continue
                    v_cr = rail_voltages.get(cr) or infer_rail_voltage(cr)
                    if v_cr is None:
                        v_cr = next((v for pat, v in RK806_DEFAULT_RAIL_HINTS if pat.search(cr)), None)
                    if v_cr is not None and v_cr > 0.0:
                        rail_voltages[cr] = round(v_cr, 3)
                        pmic_rails[cr] = round(v_cr, 3)
            if pmic_rails:
                regulators_solved.append(
                    {
                        "ic": u_des,
                        "mpn": mpn_ic,
                        "type": "Multi-Buck/LDO PMIC (SPI/I2C programmable)",
                        "fb_net": "KELVIN_SENSE",
                        "output_rail": ", ".join(sorted(pmic_rails)[:6]),
                        "r_top": "",
                        "r_bot": "",
                        "computed_vout_v": next(iter(pmic_rails.values())),
                        "expected_rail_v": None,
                        "rails": dict(sorted(pmic_rails.items())),
                        "status": "ok",
                    }
                )
            continue

        # Check fixed-output LDOs next (AMS1117/TLV1117/ME6217/LP5907/etc.)
        fixed_match = next((v for pat, v in FIXED_LDO_VOUT_TABLE if pat.search(mpn_ic)), None)
        if fixed_match is not None:
            for _pno, pname, pnet in ic["pins"]:
                if re.search(r"^(V?OUT|OUTPUT)$", pname, re.IGNORECASE) and pnet.upper() not in GND_NETS:
                    rail_voltages.setdefault(pnet, fixed_match)
                    if re.search(r"LP5907", mpn_ic, re.IGNORECASE):
                        expected_ldo = infer_rail_voltage(pnet)
                        ldo_st = "ok"
                        if expected_ldo and abs(fixed_match - expected_ldo) / expected_ldo > 0.08:
                            ldo_st = "error"
                            findings.append(
                                {
                                    "severity": "error",
                                    "category": "REGULATOR_VOUT_MISMATCH",
                                    "item": f"{u_des} ({mpn_ic})",
                                    "msg": f"{u_des} ({mpn_ic}) fixed LDO outputs {fixed_match:.2f}V, mismatching rail '{pnet}' ({expected_ldo:.2f}V)!",
                                }
                            )
                        regulators_solved.append(
                            {
                                "ic": u_des,
                                "mpn": mpn_ic,
                                "type": f"Fixed LDO {fixed_match:.1f}V",
                                "fb_net": "INTERNAL",
                                "output_rail": pnet,
                                "r_top": "",
                                "r_bot": "",
                                "computed_vout_v": fixed_match,
                                "expected_rail_v": expected_ldo,
                                "status": ldo_st,
                            }
                        )

        vref_match = next(((vref, desc) for pat, vref, desc in REGULATOR_VREF_TABLE if pat.search(mpn_ic)), None)
        if not vref_match:
            continue
        vref, reg_desc = vref_match
        for _pno, pname, fb_net in ic["pins"]:
            if not re.search(r"^(FB[+-]?|FB_?(?:POS|NEG|P|N)|FBP|FBN|ADJ|VFB|FEEDBACK)$", pname, re.IGNORECASE) and "FB" not in fb_net.upper():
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

    # 4. Crystal Load Capacitance, Active XO Disambiguation & ST AN2867 Startup Transconductance (Gm_crit)
    c_stray_pf = 3.0
    c0_shunt_pf = 2.0
    for x_des, x_info in crystals.items():
        mpn_x = x_info.get("mpn", "")
        lcsc_x = x_info.get("lcsc", "")
        fp_x = x_info.get("footprint", "")
        combined_id = f"{x_info['val_str']} {mpn_x} {lcsc_x} {fp_x}"
        sig_nets = [n for _pno, _pn, n in x_info["pins"] if n.upper() not in GND_NETS]
        touches_pwr_rail = any((n in rail_voltages and rail_voltages[n] >= 1.5) for n in sig_nets)
        is_active_xo = bool(ACTIVE_XO_RE.search(combined_id) or (len(x_info["pins"]) >= 4 and touches_pwr_rail))
        freq_hz = parse_crystal_freq_hz(x_info["val_str"], mpn_x)

        if is_active_xo:
            crystal_caps.append(
                {
                    "crystal": x_des,
                    "kind": "active_cmos_xo",
                    "freq": x_info["val_str"],
                    "freq_hz": freq_hz,
                    "caps": [],
                    "computed_cl_pf": None,
                    "gm_crit_mav": None,
                    "gm_5x_req_mav": None,
                    "status": "ok",
                }
            )
            continue

        load_c_pf: list[tuple[str, float]] = []
        for snet in sig_nets:
            for c_des, c_info in shunt_caps_by_net.get(snet, []):
                load_c_pf.append((c_des, c_info["val"] * 1e12))
        if len(load_c_pf) == 2:
            (c1_d, c1_v), (c2_d, c2_v) = load_c_pf
            cl_eff = (c1_v * c2_v) / (c1_v + c2_v) + c_stray_pf
            status = "ok"
            spec_match = next(
                ((nom_cl, max_esr) for pat, nom_cl, max_esr in KNOWN_CRYSTAL_SPECS if pat.search(combined_id)),
                None,
            )
            nom_cl_pf = spec_match[0] if spec_match else None
            esr_ohm = spec_match[1] if spec_match else (70000.0 if (freq_hz and freq_hz < 100e3) else 50.0)

            gm_crit_mav: float | None = None
            gm_5x_mav: float | None = None
            if freq_hz and freq_hz >= 1.0e6:
                omega = 2.0 * math.pi * freq_hz
                c_tot_f = (c0_shunt_pf + cl_eff) * 1e-12
                gm_crit_mav = round(4.0 * esr_ohm * (omega ** 2) * (c_tot_f ** 2) * 1000.0, 3)
                gm_5x_mav = round(5.0 * gm_crit_mav, 2)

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
            if nom_cl_pf is not None and abs(cl_eff - nom_cl_pf) > 3.2:
                status = "warning"
                findings.append(
                    {
                        "severity": "warning",
                        "category": "CRYSTAL_NOMINAL_CL_MISMATCH",
                        "item": x_des,
                        "msg": (
                            f"Crystal '{x_des}' ({mpn_x or lcsc_x}, nominal CL={nom_cl_pf:.1f}pF) paired with "
                            f"{c1_d}/{c2_d} produces CL_eff≈{cl_eff:.1f}pF (Δ={cl_eff - nom_cl_pf:+.1f}pF ppm frequency pull)!"
                        ),
                    }
                )
            # Datasheet-backed MCU/IC family oscillator transconductance limit (mA/V)
            gm_limit_mav = 8.5
            gm_host_label = "IC"
            for snet in sig_nets:
                for p_des, _pno, _pname in net_to_parts.get(snet, []):
                    if p_des in ics:
                        host_mpn = ics[p_des].get("mpn", "").upper()
                        if "ESP32" in host_mpn:
                            gm_limit_mav = max(gm_limit_mav, 20.0)
                            gm_host_label = "ESP32"
                        elif "STM32H7" in host_mpn:
                            gm_limit_mav = max(gm_limit_mav, 20.0)
                            gm_host_label = "STM32H7"
                        elif "STM32F4" in host_mpn:
                            gm_limit_mav = max(gm_limit_mav, 15.0)
                            gm_host_label = "STM32F4"
                        elif "PN532" in host_mpn:
                            gm_limit_mav = max(gm_limit_mav, 15.0)
                            gm_host_label = "PN532"
                        elif "LAN8720" in host_mpn or "RTL8201" in host_mpn:
                            gm_limit_mav = max(gm_limit_mav, 15.0)
                            gm_host_label = "PHY"
            if freq_hz and freq_hz >= 20.0e6 and gm_5x_mav is not None and gm_5x_mav > gm_limit_mav:
                status = "warning"
                findings.append(
                    {
                        "severity": "warning",
                        "category": "CRYSTAL_GM_STARTUP_OVERLOAD",
                        "item": x_des,
                        "msg": (
                            f"High-freq crystal '{x_des}' ({freq_hz / 1e6:.2f}MHz) with {c1_d}={c1_v:.0f}pF/{c2_d}={c2_v:.0f}pF "
                            f"(CL_eff={cl_eff:.1f}pF) demands 5x startup transconductance {gm_5x_mav:.2f}mA/V (>{gm_limit_mav:.1f}mA/V safe {gm_host_label} limit); "
                            "switch to CL=12pF crystal (e.g. C113669) + 2x18pF C0G (C1647) for >=2.2x cold/hot startup margin!"
                        ),
                    }
                )
            crystal_caps.append(
                {
                    "crystal": x_des,
                    "kind": "passive_pierce",
                    "freq": x_info["val_str"],
                    "freq_hz": freq_hz,
                    "nominal_cl_pf": nom_cl_pf,
                    "caps": [f"{c1_d}={c1_v:.1f}pF", f"{c2_d}={c2_v:.1f}pF"],
                    "computed_cl_pf": round(cl_eff, 2),
                    "gm_crit_mav": gm_crit_mav,
                    "gm_5x_req_mav": gm_5x_mav,
                    "status": status,
                }
            )

    # 4b. Chip-Internal Self-Generated Micro-LDO (DVDD / VCAP / VDDCR) Downstream MLCC Load Audit
    internal_ldo_loads: list[dict[str, Any]] = []
    pt_graph: dict[str, set[str]] = {}
    for na, nb in pass_through_edges:
        pt_graph.setdefault(na, set()).add(nb)
        pt_graph.setdefault(nb, set()).add(na)

    visited_ldo_nets: set[str] = set()
    for net_name in sorted(net_to_parts):
        if net_name in visited_ldo_nets or not INTERNAL_LDO_SEED_RE.search(net_name):
            continue
        if net_name in rail_voltages and infer_rail_voltage(net_name) is not None:
            continue
        island: set[str] = {net_name}
        dq = deque([net_name])
        while dq:
            cur = dq.popleft()
            for nxt in pt_graph.get(cur, ()):
                if nxt not in island and nxt.upper() not in GND_NETS and infer_rail_voltage(nxt) in (None, 0.0):
                    island.add(nxt)
                    dq.append(nxt)
        visited_ldo_nets.update(island)

        island_caps: list[tuple[str, float]] = []
        for c_des, c_info in sorted(capacitors.items()):
            cn1, cn2 = c_info["nets"]
            if (cn1 in island and cn2.upper() in GND_NETS) or (cn2 in island and cn1.upper() in GND_NETS):
                island_caps.append((c_des, round(c_info["val"] * 1e6, 4)))
        total_uf = round(sum(v for _, v in island_caps), 3)
        max_safe_uf = 12.0
        ldo_status = "ok"
        if total_uf > max_safe_uf:
            ldo_status = "warning"
            findings.append(
                {
                    "severity": "warning",
                    "category": "INTERNAL_LDO_CAP_OVERLOAD",
                    "item": net_name,
                    "msg": (
                        f"Chip-internal micro-LDO island {sorted(island)} drives {total_uf:.2f}uF total shunt MLCC "
                        f"({[f'{d}={v:g}uF' for d, v in island_caps]}), exceeding {max_safe_uf:.0f}uF phase-margin limit!"
                    ),
                }
            )
        internal_ldo_loads.append(
            {
                "seed_net": net_name,
                "coupled_nets": sorted(island),
                "shunt_caps_uf": [f"{d}={v:g}uF" for d, v in island_caps],
                "total_cap_uf": total_uf,
                "max_safe_uf": max_safe_uf,
                "status": ldo_status,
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

    bat_holder_re = re.compile(r"(?:^BAT[-_]|BATTERY|CR1220|CR2032|CR2025|COIN[-_]?CELL|RTC[-_]?BAT)", re.IGNORECASE)
    connector_audit: list[dict[str, Any]] = []
    for cn_des, cn_info in sorted(connectors.items()):
        fp_cn = str(cn_info.get("footprint") or "")
        mpn_cn = str(cn_info.get("mpn") or "")
        val_cn = str(cn_info.get("value") or "")
        if bat_holder_re.search(fp_cn) or bat_holder_re.search(mpn_cn) or bat_holder_re.search(val_cn):
            continue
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
            "internal_ldos_audited": len(internal_ldo_loads),
            "connectors_audited": len(connector_audit),
            "error_count": len(errors),
            "warning_count": len(warnings),
        },
        "propagated_rail_voltages": dict(sorted(rail_voltages.items())),
        "regulators": regulators_solved,
        "adc_dividers": adc_dividers,
        "rc_filters": rc_filters,
        "crystals": crystal_caps,
        "internal_ldo_loads": internal_ldo_loads,
        "connector_esd_matrix": connector_audit,
        "findings": findings,
    }
