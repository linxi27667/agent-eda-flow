"""Deterministic Electrical, Surge-Derating & Netlist Gate Auditor."""

from __future__ import annotations

import re
from typing import Any

from .mcu_pinmux_validator import validate_mcu_and_board_pinmux

VALID_PREFIX_RE = re.compile(
    r"^(U|R|C|L|D|Q|F|FB|CN|J|JP|H|MH|M|P|CON|FPC|RJ|USB|HDMI|CARD|SD|TF|AUDIO|MIC|SPK|DC|KEY|BTN|BAT|BT|ANT|SW|LED|RLY|X|Y|TP|MARK|FID|TVS|ESD|ED|CR|VR|RV|RT|RN|RP|NT|SH|HS|FAN|CAN|ETH|SIM|BZ|LS|MK|ZD|DZ|B|E|K|S|T|W|Z)\d+$"
)
LCSC_RE = re.compile(r"^C\d{3,12}$")
NONSTANDARD_C99_RE = re.compile(r"^C99000\d+$", re.IGNORECASE)

EXTERNAL_POWER_RAILS = {
    "GND",
    "AGND",
    "PGND",
    "VPP24V",
    "VDD24V",
    "VIN_24V",
    "VCC5V",
    "VDD5V",
    "VBUS",
    "VCC3V8",
    "VDD3V3",
    "VCC3V3",
    "VDD3V3_ETH",
    "VDDA_3V3",
}

INTERNAL_LDO_PATTERNS = (
    re.compile(r"VCAP", re.IGNORECASE),
    re.compile(r"VDDCR", re.IGNORECASE),
    re.compile(r"PN532_[DS]VDD", re.IGNORECASE),
    re.compile(r"^USIM\d*_VDD$", re.IGNORECASE),
)

KNOWN_DIFF_PAIRS = [
    ("ETH_TXP", "ETH_TXN"),
    ("ETH_RXP", "ETH_RXN"),
    ("4G_DP", "4G_DN"),
    ("USB_DP", "USB_DM"),
    ("CANH", "CANL"),
    ("CAN_H", "CAN_L"),
    ("RS485_A", "RS485_B"),
]

RF_NET_PREFIXES = ("ANT_", "NFC_TX", "RF_")


def audit_enet_data(
    enet: dict[str, Any],
    allow_single_pin_nets: set[str] | None = None,
    allow_missing_lcsc_refs: set[str] | None = None,
) -> dict[str, Any]:
    allow_sp = allow_single_pin_nets or set()
    allow_no_lcsc = {str(r).strip().upper() for r in (allow_missing_lcsc_refs or ())}
    comps = enet.get("components") or {}
    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []

    net_to_pins: dict[str, list[tuple[str, str, str]]] = {}
    by_des: dict[str, dict[str, Any]] = {}
    bom_count = 0
    non_bom_count = 0

    for cid, comp in comps.items():
        props = comp.get("props") or {}
        des = str(props.get("Designator") or "").strip()
        mpn = str(props.get("Manufacturer Part") or "").strip()
        lcsc = str(props.get("Supplier Part") or "").strip()
        fp = str(props.get("FootprintName") or "").strip()
        add_bom = str(props.get("Add into BOM") or "yes").strip().lower() == "yes"

        if not des or "?" in des:
            errors.append({"gate": "G3_DESIGNATOR", "item": cid, "msg": f"Unannotated or empty designator: '{des}'"})
            continue
        if not VALID_PREFIX_RE.match(des):
            errors.append({"gate": "G3_DESIGNATOR", "item": des, "msg": f"Non-standard designator prefix: '{des}'"})
        if des in by_des:
            errors.append({"gate": "G3_DUPLICATE_DES", "item": des, "msg": f"Duplicate designator '{des}'"})
        by_des[des] = comp

        is_mech_or_tp = des.startswith("TP") or des.startswith("MARK")
        if is_mech_or_tp and add_bom:
            errors.append(
                {"gate": "G3_TP_IN_BOM", "item": des, "msg": f"Test point / fiducial '{des}' must have Add into BOM=no"}
            )
        if add_bom:
            bom_count += 1
            if not LCSC_RE.match(lcsc):
                if lcsc.upper() == "UNSPECIFIED_IN_CLEAN_INPUT" or des.upper() in allow_no_lcsc:
                    warnings.append(
                        {
                            "gate": "G3_UNSPECIFIED_LCSC_GAP",
                            "item": des,
                            "msg": f"BOM part '{des}' ({mpn}) has explicitly unspecified/gap LCSC C-code: '{lcsc}'",
                        }
                    )
                else:
                    errors.append(
                        {
                            "gate": "G3_MISSING_LCSC",
                            "item": des,
                            "msg": f"BOM part '{des}' ({mpn}) missing valid LCSC C-code: '{lcsc}'",
                        }
                    )
            elif NONSTANDARD_C99_RE.match(lcsc):
                warnings.append(
                    {
                        "gate": "G3_NONSTANDARD_LCSC_C99",
                        "item": des,
                        "msg": (
                            f"BOM part '{des}' ({mpn}) uses non-standard internal placeholder code '{lcsc}'; "
                            "replace with a public JLCPCB/LCSC catalog part (e.g. C8445 for 5.08mm 2P header, C123944 for SS510C)."
                        ),
                    }
                )
            elif lcsc.upper() == "C71371":
                errors.append(
                    {
                        "gate": "G3_WIRE_PLUG_ON_PCB",
                        "item": des,
                        "msg": (
                            f"Connector '{des}' ({mpn}) selected C71371, which is a free-hanging wire-end male plug (cannot solder to PCB)! "
                            "Use PCB female socket WJ2EDGVC-5.08-02P (C8445) or 03P (C8412)."
                        ),
                    }
                )
            if not fp:
                errors.append({"gate": "G3_MISSING_FP", "item": des, "msg": f"BOM part '{des}' ({mpn}) missing footprint"})
        else:
            non_bom_count += 1
            val_raw = str(props.get("Value") or "").strip()
            if des[0].upper() in {"C", "R", "L"} and val_raw.upper() in {"DNP", "NC", "DNS", "NF"}:
                warnings.append(
                    {
                        "gate": "G6_DNP_ATTRMATCH_RISK",
                        "item": des,
                        "msg": (
                            f"DNP passive '{des}' overwrote Value='{val_raw}'; keep real engineering Value (e.g. '27pF') "
                            "with Add into BOM=no to prevent EasyEDA ATTRMATCHCODE warnings."
                        ),
                    }
                )

        if add_bom and des.upper().startswith("C") and (
            "TAJA" in mpn.upper() or "TAJB" in mpn.upper() or lcsc.upper() in {"C7171", "C8032"}
        ):
            c_nets = {str(v.get("net") or "").upper() for v in (comp.get("pinInfoMap") or {}).values()}
            if any("TVDD" in cn or "RF_VDD" in cn for cn in c_nets):
                warnings.append(
                    {
                        "gate": "G5_RF_TANTALUM_ESR",
                        "item": des,
                        "msg": (
                            f"MnO2 Tantalum '{des}' ({mpn}, ESR~3Ω) on RF pulse rail {sorted(c_nets)}; "
                            "replace with low-ESR 0805 25V X5R MLCC (e.g. 4.7uF C1779) for 13.56MHz transient decoupling."
                        ),
                    }
                )

        pin_map = comp.get("pinInfoMap") or {}
        for pno, pinfo in pin_map.items():
            net = str(pinfo.get("net") or "").strip()
            pname = str(pinfo.get("name") or "").strip()
            if net:
                net_to_pins.setdefault(net, []).append((des, str(pno), pname))

        if "LM358" in mpn.upper():
            for req_pin in ("1", "2", "3", "4", "5", "6", "7", "8"):
                pnet = str((pin_map.get(req_pin) or {}).get("net") or "").strip()
                if not pnet:
                    errors.append(
                        {
                            "gate": "G4_UNTERMINATED_OPAMP",
                            "item": f"{des}.Pin{req_pin}",
                            "msg": f"Dual OpAmp {des} ({mpn}) pin {req_pin} is floating; tie unused channel as follower to GND.",
                        }
                    )

        if "SS34" in mpn.upper():
            connected_nets = {str(v.get("net") or "") for v in pin_map.values()}
            if any("24V" in n.upper() for n in connected_nets):
                errors.append(
                    {
                        "gate": "G5_SURGE_DERATING",
                        "item": des,
                        "msg": f"40V Schottky {des} ({mpn}) used on 24V rail {connected_nets}; breaks down below 53.3V TVS clamp! Use 100V SS310SMA/SS510C.",
                    }
                )

    for net, plist in sorted(net_to_pins.items()):
        if net.startswith("$") or net in allow_sp:
            continue
        if len(plist) == 1:
            des, pno, pname = plist[0]
            errors.append(
                {
                    "gate": "G1_SINGLE_PIN_NET",
                    "item": net,
                    "msg": f"Named net '{net}' has only 1 pin ({des}.{pno} {pname}) — likely cross-sheet typo or missing OPC!",
                }
            )

    for net in net_to_pins:
        if any(pat.search(net) for pat in INTERNAL_LDO_PATTERNS) and net.upper() in EXTERNAL_POWER_RAILS:
            errors.append(
                {
                    "gate": "G2_INTERNAL_LDO_SHORT",
                    "item": net,
                    "msg": f"Internal self-generated rail '{net}' is shorted to external power/GND!",
                }
            )

    for pos_net, neg_net in KNOWN_DIFF_PAIRS:
        if pos_net in net_to_pins or neg_net in net_to_pins:
            if pos_net == neg_net:
                errors.append({"gate": "G2_DIFF_SHORT", "item": pos_net, "msg": "Diff pair P/N share identical net"})
            for dn in (pos_net, neg_net):
                if dn in EXTERNAL_POWER_RAILS:
                    errors.append(
                        {"gate": "G2_DIFF_RAIL_SHORT", "item": dn, "msg": f"Differential net '{dn}' shorted to power/GND"}
                    )

    for des, comp in by_des.items():
        mpn = str((comp.get("props") or {}).get("Manufacturer Part") or "").upper()
        pmap = comp.get("pinInfoMap") or {}
        if any(k in mpn for k in ("THVD1410", "SN65HVD230", "SP3485", "TJA1050")):
            n6 = str((pmap.get("6") or {}).get("net") or "")
            n7 = str((pmap.get("7") or {}).get("net") or "")
            if not n6 or not n7 or n6 == n7:
                errors.append(
                    {
                        "gate": "G2_BUS_DIFF_SHORT",
                        "item": des,
                        "msg": f"Bus transceiver {des} pins 6/7 invalid or shorted: {n6!r} vs {n7!r}",
                    }
                )
            for bus_net in (n6, n7):
                if bus_net.upper() in EXTERNAL_POWER_RAILS:
                    errors.append(
                        {
                            "gate": "G2_BUS_GND_SHORT",
                            "item": des,
                            "msg": f"Bus transceiver {des} differential line '{bus_net}' shorted to power/GND!",
                        }
                    )

    for net in net_to_pins:
        if net.upper().startswith(RF_NET_PREFIXES) and net.upper() in EXTERNAL_POWER_RAILS:
            errors.append({"gate": "G2_RF_SHORT", "item": net, "msg": f"RF net '{net}' shorted to power/GND"})

    for des, comp in by_des.items():
        mpn = str((comp.get("props") or {}).get("Manufacturer Part") or "").upper()
        if "EL357" in mpn or "PC817" in mpn:
            an_net = str(((comp.get("pinInfoMap") or {}).get("1") or {}).get("net") or "")
            for r_des, _, _ in net_to_pins.get(an_net, []):
                if r_des.startswith("R"):
                    r_props = (by_des.get(r_des) or {}).get("props") or {}
                    r_fp = str(r_props.get("FootprintName") or "").upper()
                    r_val = str(r_props.get("Value") or "")
                    if "K" in r_val.upper() and ("0402" in r_fp or "0603" in r_fp):
                        warnings.append(
                            {
                                "gate": "G5_OPTO_RES_PACKAGE",
                                "item": r_des,
                                "msg": f"Optocoupler {des} resistor {r_des} ({r_val}) uses '{r_fp}'; verify <=50% derating on 24V.",
                            }
                        )

    # G8: Hardware Engineering & BOM Selection Rationality Gates
    uln_drivers: list[tuple[str, int]] = []
    for des, comp in by_des.items():
        props = comp.get("props") or {}
        mpn = str(props.get("Manufacturer Part") or "").upper()
        fp = str(props.get("FootprintName") or "").upper()
        pmap = comp.get("pinInfoMap") or {}

        # G8.1: Under-utilized multi-channel Darlington driver arrays (e.g. 2x 7-ch ULN2003 driving only 2 relays!)
        if any(k in mpn for k in ("ULN2003", "ULN2803", "TPL7407")):
            active_in = sum(
                1 for pno in ("1", "2", "3", "4", "5", "6", "7")
                if str((pmap.get(pno) or {}).get("net") or "").strip().upper() not in {"", "NC"}
            )
            uln_drivers.append((des, active_in))

        # G8.2: ESP32-P4 bare-chip VDD_HP core rail overvoltage protection (NEVER connect VDD_HP to 3.3V or 5V!)
        if "ESP32-P4" in mpn and "MODULE" not in mpn and "CORE" not in mpn:
            for pno, pinfo in pmap.items():
                pname = str((pinfo or {}).get("name") or "").upper()
                pnet = str((pinfo or {}).get("net") or "").strip().upper()
                if pname.startswith("VDD_HP") and pnet:
                    if re.search(r"(3V3|3P3|3\.3V|5V|VBUS|24V)", pnet):
                        errors.append(
                            {
                                "gate": "G8_CORE_RAIL_OVERVOLTAGE",
                                "item": f"{des}.Pin{pno} ({pname})",
                                "msg": f"ESP32-P4 core rail {des}.{pname} is tied to high-voltage rail '{pnet}'! VDD_HP must be powered by a dedicated 1.1V~1.25V external DC-DC Buck controlled by EN_DCDC/FB_DCDC.",
                            }
                        )

        # G8.2b: ESP32-S31 bare-chip VDD_PSRAM_1P8_1/2 overvoltage guard (must be 1.8V from VDD_LDO_1P8 Pin 35, NEVER 3.3V!)
        if "ESP32-S31" in mpn and "MODULE" not in mpn and "CORE" not in mpn:
            for pno, pinfo in pmap.items():
                pname = str((pinfo or {}).get("name") or "").upper()
                pnet = str((pinfo or {}).get("net") or "").strip().upper()
                if (pname.startswith("VDD_PSRAM_1P8") or str(pno) in {"30", "34"}) and pnet:
                    if re.search(r"(3V3|3P3|3\.3V|5V|VBUS|24V)", pnet):
                        errors.append(
                            {
                                "gate": "G8_CORE_RAIL_OVERVOLTAGE",
                                "item": f"{des}.Pin{pno} ({pname or 'VDD_PSRAM_1P8'})",
                                "msg": f"ESP32-S31 in-package Octal PSRAM rail {des}.Pin{pno} is tied to high-voltage rail '{pnet}'! VDD_PSRAM_1P8_1/2 (Pins 30/34) must connect to internal VDD_LDO_1P8 (Pin 35) or a dedicated 1.8V rail.",
                            }
                        )

        # G8.3: Bare RF chip (ESP32-C6/C3/S31/S3/H2 QFN, not WROOM/MINI module) must connect ANT/LNA_IN (not NC or GND!)
        if re.search(r"ESP32-(C6|C3|S31|S3|H2)", mpn) and not re.search(r"(WROOM|WROVER|MINI|ZERO|DEV|MODULE)", mpn) and "QFN" in fp:
            for pno, pinfo in pmap.items():
                pname = str((pinfo or {}).get("name") or "").upper()
                pnet = str((pinfo or {}).get("net") or "").strip().upper()
                if pname in {"ANT", "LNA_IN"}:
                    if not pnet or pnet == "NC" or pnet in EXTERNAL_POWER_RAILS:
                        errors.append(
                            {
                                "gate": "G8_RF_ANTENNA_UNCONNECTED",
                                "item": f"{des}.Pin{pno} ({pname})",
                                "msg": f"Bare RF chip {des} ({mpn}) RF pin {pname} is invalid ('{pnet or 'NC'}')! Connect through a 2.4GHz CLC pi-matching network to a U.FL/SMA/chip antenna.",
                            }
                        )

        # G8.4: USB Type-C receptacle CC1/CC2 must NOT be missing or shorted to the same net!
        if any(k in mpn for k in ("TYPE-C", "USB-C", "USB_C")) or ("TYPE-C" in fp):
            cc1_net = ""
            cc2_net = ""
            for pno, pinfo in pmap.items():
                pname = str((pinfo or {}).get("name") or "").upper()
                pno_u = str(pno).upper()
                pnet = str((pinfo or {}).get("net") or "").strip()
                if pname == "CC1" or pno_u == "A5":
                    cc1_net = pnet
                elif pname == "CC2" or pno_u == "B5":
                    cc2_net = pnet
            if cc1_net and cc2_net and cc1_net == cc2_net:
                errors.append(
                    {
                        "gate": "G8_USBC_CC_ERROR",
                        "item": des,
                        "msg": f"USB Type-C {des} shorts CC1 and CC2 to the same net '{cc1_net}'! Use two SEPARATE 5.1kΩ pull-down resistors to GND (sharing one resistor breaks USB-C e-marked cables).",
                    }
                )
            elif (not cc1_net or cc1_net.upper() == "NC") or (not cc2_net or cc2_net.upper() == "NC"):
                errors.append(
                    {
                        "gate": "G8_USBC_CC_ERROR",
                        "item": des,
                        "msg": f"USB Type-C {des} has unconnected CC1 ('{cc1_net or 'NC'}') or CC2 ('{cc2_net or 'NC'}')! Connect each via an independent 5.1kΩ pull-down resistor to GND for 5V Sink detection.",
                    }
                )

        # G8.5: WS2812B RGB LED powered from 3.3V (datasheet VDD min = 3.5V~3.7V, needs 5V + level shift!)
        if "WS2812" in mpn:
            for pno, pinfo in pmap.items():
                pname = str((pinfo or {}).get("name") or "").upper()
                pnet = str((pinfo or {}).get("net") or "").strip().upper()
                if (pname in {"VDD", "VCC", "1"} or pno == "1") and re.search(r"(3V3|3P3|3\.3V|1V8)", pnet):
                    warnings.append(
                        {
                            "gate": "G8_WS2812_UNDERVOLTAGE",
                            "item": f"{des}.Pin{pno}",
                            "msg": f"WS2812B LED '{des}' VDD is powered by '{pnet}' (<3.5V min datasheet spec)! Power VDD from 5V (VBUS_5V) and drive DIN via a 3.3V->5V level shifter (e.g. 74AHCT1G125) or diode drop.",
                        }
                    )

        # G8.6: Class-D audio amplifier (NS4150/PAM8403/HT6872) missing series gain-setting input resistors
        if re.search(r"(NS4150|PAM8403|HT6872|MAX98357)", mpn) and "MAX98357" not in mpn:
            in_nets = {
                str((pinfo or {}).get("net") or "").strip()
                for _pno, pinfo in pmap.items()
                if any(k in str((pinfo or {}).get("name") or "").upper() for k in ("INP", "INN", "IN+", "IN-"))
            }
            for inet in in_nets:
                if not inet or inet.upper() == "NC":
                    continue
                peers = [d for d, _pn, _pname in net_to_pins.get(inet, []) if d != des]
                if peers and all(d.startswith("C") for d in peers):
                    has_series_res = False
                    for c_des in peers:
                        c_pmap = (by_des.get(c_des) or {}).get("pinInfoMap") or {}
                        for _cpno, cpinfo in c_pmap.items():
                            c_net = str((cpinfo or {}).get("net") or "").strip()
                            if c_net and c_net != inet:
                                if any(pd.startswith("R") for pd, _, _ in net_to_pins.get(c_net, [])):
                                    has_series_res = True
                    if not has_series_res:
                        warnings.append(
                            {
                                "gate": "G8_CLASS_D_AMP_NO_INPUT_RES",
                                "item": f"{des} ({inet})",
                                "msg": f"Analog Class-D amp '{des}' input net '{inet}' connects only to coupling capacitor(s) {peers} with no series gain-setting resistor (Ri)! Add 10kΩ~20kΩ series resistors between coupling cap and INP/INN to prevent excessive gain clipping.",
                            }
                        )

    if len(uln_drivers) >= 2 and sum(cnt for _, cnt in uln_drivers) <= 7:
        warnings.append(
            {
                "gate": "G8_UNDERUTILIZED_MULTI_CHANNEL_IC",
                "item": ", ".join(d for d, _ in uln_drivers),
                "msg": (
                    f"{len(uln_drivers)} multi-channel Darlington arrays ({', '.join(f'{d}({c}ch)' for d, c in uln_drivers)}) "
                    f"drive only {sum(cnt for _, cnt in uln_drivers)} total channel(s) <= 7! Consolidate onto ONE ULN2003 or use discrete SOT-23 NPN transistors."
                ),
            }
        )

    pinmux_res = validate_mcu_and_board_pinmux(enet)
    errors.extend(pinmux_res["errors"])
    warnings.extend(pinmux_res["warnings"])

    from .sch_links_guard import audit_rc_and_interface_topology

    topology_review = audit_rc_and_interface_topology(enet)

    return {
        "passed": len(errors) == 0,
        "summary": {
            "total_components": len(by_des),
            "bom_components": bom_count,
            "non_bom_components": non_bom_count,
            "total_nets": len(net_to_pins),
            "checked_mcus": len(pinmux_res["checked_mcus"]),
            "error_count": len(errors),
            "warning_count": len(warnings),
        },
        "pinmux": pinmux_res,
        "topology_review": topology_review,
        "errors": errors,
        "warnings": warnings,
    }
