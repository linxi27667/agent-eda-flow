"""Deterministic Electrical, Surge-Derating & Netlist Gate Auditor."""

from __future__ import annotations

import re
from typing import Any

from .mcu_pinmux_validator import validate_mcu_and_board_pinmux

VALID_PREFIX_RE = re.compile(r"^(U|R|C|L|D|Q|F|CN|JP|SW|LED|RLY|X|TP|MARK)\d+$")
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


def audit_enet_data(enet: dict[str, Any], allow_single_pin_nets: set[str] | None = None) -> dict[str, Any]:
    allow_sp = allow_single_pin_nets or set()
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

    pinmux_res = validate_mcu_and_board_pinmux(enet)
    errors.extend(pinmux_res["errors"])
    warnings.extend(pinmux_res["warnings"])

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
        "errors": errors,
        "warnings": warnings,
    }
