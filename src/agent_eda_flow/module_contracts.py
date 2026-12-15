"""W6 Reusable Circuit Module Contracts, Pre/Post Verification & Change-Impact Analysis.

Organizes hardware verification by functional circuit role (power, digital_interface,
analog_channel, repeated_channel), remaining invariant under component renumbering and
equivalent net renaming while strictly catching swapped feedback dividers, wrong rails,
PinMux/firmware drift, swapped stereo/op-amp channels, missing protection parts, and
missing datasheet provenance.
"""

from __future__ import annotations

import json
import math
import re
from collections import deque
from pathlib import Path
from typing import Any

from .evidence import digest
from .handoff import verify_firmware_pin_contract
from .mcu_pinmux_validator import validate_mcu_and_board_pinmux
from .physics_solver import GND_NETS, parse_eng_value
from .power_graph import parse_resistance_ohms
from .verdict import check, decide

CONTRACT_SCHEMA = "agent-eda-flow/module-contract/v1"

# Standard 8-pin dual op-amp pinouts (LM358 / OPA2134 / NE5532 / TL072 / LM2904)
DUAL_OPAMP_UNITS: dict[str, dict[str, str]] = {
    "A": {"out": "1", "in_neg": "2", "in_pos": "3"},
    "B": {"out": "7", "in_neg": "6", "in_pos": "5"},
}
TESTPOINT_DES_RE = re.compile(r"^(TP|J|CN|P|H|TEST)\d*", re.IGNORECASE)


def _norm_net(net: Any) -> str:
    return str(net or "").strip()


def _is_gnd(net: str) -> bool:
    return net.upper() in GND_NETS or net.upper() in {"VSS", "VSSA", "GNDA"}


def _is_connected(net: str) -> bool:
    return bool(net) and net.upper() not in {"NC", "N/C", "DNC", "NO_CONNECT"}


def _extract_parts(enet: dict[str, Any]) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = []
    for _cid, comp in sorted((enet.get("components") or {}).items()):
        props = comp.get("props") or {}
        des = str(props.get("Designator") or "").strip()
        if not des:
            continue
        add_bom = str(props.get("Add into BOM") or "yes").strip().lower() not in {"no", "false", "0"}
        val = str(props.get("Value") or "").strip()
        mpn = str(props.get("Manufacturer Part") or "").strip()
        fp = str(props.get("FootprintName") or props.get("Supplier Footprint") or "").strip()
        pins: dict[str, str] = {}
        pin_names: dict[str, str] = {}
        for pno, info in (comp.get("pinInfoMap") or {}).items():
            net = _norm_net((info or {}).get("net"))
            if _is_connected(net):
                pins[str(pno)] = net
            pname = str((info or {}).get("name") or "").strip()
            if pname:
                pin_names[str(pno)] = pname
        parts.append(
            {
                "des": des,
                "prefix": re.match(r"^[A-Za-z]+", des).group(0).upper() if re.match(r"^[A-Za-z]+", des) else des.upper(),
                "value": val,
                "mpn": mpn,
                "footprint": fp,
                "dnp": not add_bom,
                "pins": pins,
                "pin_names": pin_names,
            }
        )
    return parts


def _part_has_mpn(part: dict[str, Any], needle: str) -> bool:
    nu = needle.strip().upper()
    return nu in part["mpn"].upper() or nu in part["value"].upper()


def _find_ref_as_net_collisions(parts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Detect accidental confusion where a net name equals an existing component designator."""
    all_des = {p["des"].upper() for p in parts}
    collisions: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for p in parts:
        for pno, net in p["pins"].items():
            nu = net.upper()
            if nu in all_des and not _is_gnd(net) and (p["des"], net) not in seen:
                seen.add((p["des"], net))
                collisions.append({"ref": p["des"], "pin": pno, "net": net})
    return collisions


def _is_two_pin_dc_pass(part: dict[str, Any], *, include_inductor: bool = True) -> bool:
    if part["dnp"] or len(part["pins"]) != 2:
        return False
    pref = part["prefix"]
    if pref in {"FB", "F"} or (include_inductor and pref == "L"):
        return True
    if pref == "R":
        rv = parse_resistance_ohms(part["value"], part["mpn"])
        return rv is not None and rv <= 1.0
    return False


def _dc_connected(parts: list[dict[str, Any]], net_a: str, net_b: str, *, include_inductor: bool = True) -> bool:
    if net_a == net_b:
        return True
    adj: dict[str, set[str]] = {}
    for p in parts:
        if _is_two_pin_dc_pass(p, include_inductor=include_inductor):
            n1, n2 = list(p["pins"].values())
            if not _is_gnd(n1) and not _is_gnd(n2):
                adj.setdefault(n1, set()).add(n2)
                adj.setdefault(n2, set()).add(n1)
    seen = {net_a}
    q = deque([net_a])
    while q:
        cur = q.popleft()
        for nxt in adj.get(cur, ()):
            if nxt == net_b:
                return True
            if nxt not in seen:
                seen.add(nxt)
                q.append(nxt)
    return False


def _rail_filter_connected(parts: list[dict[str, Any]], net_a: str, net_b: str) -> bool:
    """DC connection across direct net / ferrite bead / fuse / 0-ohm jumper ONLY (never across buck inductor L)."""
    return _dc_connected(parts, net_a, net_b, include_inductor=False)


def _signal_path_exists(
    parts: list[dict[str, Any]],
    net_a: str,
    net_b: str,
    *,
    allow_ic_pass: bool = True,
    extra_dual_opamps: set[str] | None = None,
) -> bool:
    """Check whether a non-GND passive/active signal path links net_a and net_b."""
    if net_a == net_b:
        return True
    dual_keys = ("LM358", "OPA2134", "NE5532", "TL072", "LM2904", *(extra_dual_opamps or ()))
    adj: dict[str, set[str]] = {}
    for p in parts:
        if p["dnp"]:
            continue
        pref = p["prefix"]
        if len(p["pins"]) == 2 and pref in {"R", "C", "L", "FB", "F", "D"}:
            n1, n2 = list(p["pins"].values())
            if not _is_gnd(n1) and not _is_gnd(n2):
                adj.setdefault(n1, set()).add(n2)
                adj.setdefault(n2, set()).add(n1)
        elif allow_ic_pass and pref in {"U", "IC"}:
            # For dual op-amps, only link pins within the same physical op-amp unit (never across A<->B or power).
            tag = f"{p['mpn']} {p['value']}".upper()
            if any(k and k in tag for k in dual_keys):
                for unit in DUAL_OPAMP_UNITS.values():
                    u_nets = [p["pins"].get(pin, "") for pin in unit.values()]
                    u_nets = [n for n in u_nets if _is_connected(n) and not _is_gnd(n)]
                    for a in u_nets:
                        for b in u_nets:
                            if a != b:
                                adj.setdefault(a, set()).add(b)
    seen = {net_a}
    q = deque([net_a])
    while q:
        cur = q.popleft()
        for nxt in adj.get(cur, ()):
            if nxt == net_b:
                return True
            if nxt not in seen:
                seen.add(nxt)
                q.append(nxt)
    return False


def _has_testpoint_on_net(parts: list[dict[str, Any]], net: str) -> bool:
    for p in parts:
        if TESTPOINT_DES_RE.match(p["des"]) and net in p["pins"].values():
            return True
    return False


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant '{token}' is not allowed in module contracts.")


def _is_finite_number(val: Any) -> bool:
    return not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(float(val))


def load_module_contracts(spec: dict[str, Any] | Path | str) -> dict[str, Any]:
    data = (
        json.loads(Path(spec).read_text(encoding="utf-8-sig"), parse_constant=_reject_json_constant)
        if isinstance(spec, (Path, str))
        else dict(spec)
    )
    if not isinstance(data, dict) or data.get("schema") != CONTRACT_SCHEMA:
        raise ValueError(f"Expected module contract schema '{CONTRACT_SCHEMA}'.")
    modules = data.get("modules")
    if not isinstance(modules, list) or not modules:
        raise ValueError("Module contract bundle requires a non-empty 'modules' list.")
    return data


def validate_module_contract_spec(module: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Pre-build contract validation: checks required parameters, numeric finiteness, and datasheet provenance."""
    errors: list[dict[str, Any]] = []
    unmeasured: list[dict[str, Any]] = []
    mid = str(module.get("id") or "unnamed")
    kind = str(module.get("kind") or "").strip().lower()
    src = str(module.get("datasheet_source") or "").strip()

    if kind not in {"power", "digital_interface", "analog_channel", "repeated_channel"}:
        errors.append({"code": "MOD_UNSUPPORTED_KIND", "module": mid, "message": f"Unsupported module kind '{kind}'."})
        return errors, unmeasured
    if not src:
        unmeasured.append({"code": "MOD_MISSING_DATASHEET_SOURCE", "module": mid, "message": "Missing datasheet_source for critical limits."})

    if kind == "power":
        for req in ("regulator_mpn", "vin_net", "vout_net", "target_vout_v"):
            if module.get(req) is None or (isinstance(module.get(req), str) and not module[req].strip()):
                errors.append({"code": "MOD_PREBUILD_MISSING_PARAM", "module": mid, "field": req})
        tv = module.get("target_vout_v")
        if tv is not None and (not _is_finite_number(tv) or float(tv) <= 0.0):
            errors.append({"code": "MOD_PREBUILD_INVALID_NUMBER", "module": mid, "field": "target_vout_v"})
        tol = module.get("vout_tol_rel")
        if tol is not None and (not _is_finite_number(tol) or float(tol) < 0.0):
            errors.append({"code": "MOD_PREBUILD_INVALID_NUMBER", "module": mid, "field": "vout_tol_rel"})
        vref = module.get("vref_v")
        if vref is not None and (not _is_finite_number(vref) or float(vref) <= 0.0):
            errors.append({"code": "MOD_PREBUILD_INVALID_NUMBER", "module": mid, "field": "vref_v"})
        vin_range = module.get("vin_range_v")
        if vin_range is not None:
            if (
                not isinstance(vin_range, list)
                or len(vin_range) != 2
                or not _is_finite_number(vin_range[0])
                or not _is_finite_number(vin_range[1])
                or float(vin_range[0]) >= float(vin_range[1])
            ):
                errors.append({"code": "MOD_PREBUILD_INVALID_VIN_RANGE", "module": mid})
            elif _is_finite_number(tv) and float(tv) > float(vin_range[1]) and module.get("topology", "buck_or_ldo") != "boost":
                errors.append({"code": "MOD_PREBUILD_VOUT_EXCEEDS_VIN", "module": mid})
    elif kind == "digital_interface":
        if not module.get("mcu_mpn") or not isinstance(module.get("signals"), list) or not module["signals"]:
            errors.append({"code": "MOD_PREBUILD_MISSING_SIGNALS", "module": mid})
    elif kind == "analog_channel":
        for req in ("input_net", "output_net"):
            if not module.get(req):
                errors.append({"code": "MOD_PREBUILD_MISSING_PARAM", "module": mid, "field": req})
        load_cfg = module.get("load_resistor")
        if isinstance(load_cfg, dict):
            min_r = load_cfg.get("min_ohm")
            max_r = load_cfg.get("max_ohm")
            if min_r is not None and (not _is_finite_number(min_r) or float(min_r) < 0.0):
                errors.append({"code": "MOD_PREBUILD_INVALID_NUMBER", "module": mid, "field": "load_resistor.min_ohm"})
            if max_r is not None and (not _is_finite_number(max_r) or float(max_r) < 0.0):
                errors.append({"code": "MOD_PREBUILD_INVALID_NUMBER", "module": mid, "field": "load_resistor.max_ohm"})
            if _is_finite_number(min_r) and _is_finite_number(max_r) and float(min_r) > float(max_r):
                errors.append({"code": "MOD_PREBUILD_INVALID_NUMBER", "module": mid, "field": "load_resistor"})
    elif kind == "repeated_channel":
        chans = module.get("channels")
        if not isinstance(chans, list) or len(chans) < 2:
            errors.append({"code": "MOD_PREBUILD_INSUFFICIENT_CHANNELS", "module": mid})
    return errors, unmeasured


def verify_power_contract(parts: list[dict[str, Any]], module: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Verify regulator topology, supply path, feedback divider ratio, decoupling & load voltage domains."""
    mid = str(module["id"])
    findings: list[dict[str, Any]] = []
    reg_mpn = str(module["regulator_mpn"])
    vin_net = str(module["vin_net"])
    vout_net = str(module["vout_net"])
    fb_pin = str(module.get("fb_pin") or "")
    vout_pin = str(module.get("vout_pin") or "")
    sw_pin = str(module.get("sw_pin") or "")
    vin_pin = str(module.get("vin_pin") or "")
    en_pin = str(module.get("en_pin") or "")
    vref = module.get("vref_v")
    target_v = float(module["target_vout_v"])
    tol_rel = float(module.get("vout_tol_rel", 0.05))

    # Locate regulator topologically (invariant under U1 -> U99 renumbering and multi-regulator boards!).
    # Score output path (+4) and FB-divider affinity to vout_net (+3) above VIN (+1) so a broken inductor
    # on a 5V buck NEVER silently mis-selects a sibling 3.3V buck sharing the same VDD24V input rail.
    cands = [p for p in parts if not p["dnp"] and _part_has_mpn(p, reg_mpn)]

    def _fb_ties_to_vout(cand: dict[str, Any]) -> bool:
        if not fb_pin:
            return False
        fn = cand["pins"].get(fb_pin, "")
        if not fn:
            return False
        for rp in parts:
            if rp["dnp"] or rp["prefix"] != "R" or len(rp["pins"]) != 2:
                continue
            rn1, rn2 = list(rp["pins"].values())
            if fn in (rn1, rn2):
                other = rn2 if rn1 == fn else rn1
                if _rail_filter_connected(parts, other, vout_net):
                    return True
        return False

    scored_cands: list[tuple[int, dict[str, Any]]] = []
    for c in cands:
        score = 0
        if (vout_pin and _dc_connected(parts, c["pins"].get(vout_pin, ""), vout_net)) or (
            sw_pin and _dc_connected(parts, c["pins"].get(sw_pin, ""), vout_net)
        ):
            score += 4
        if _fb_ties_to_vout(c):
            score += 3
        if (vin_pin and _dc_connected(parts, c["pins"].get(vin_pin, ""), vin_net)) or vin_net in c["pins"].values():
            score += 1
        scored_cands.append((score, c))

    scored_cands.sort(key=lambda pair: pair[0], reverse=True)
    reg = scored_cands[0][1] if scored_cands else None
    if len(scored_cands) >= 2 and scored_cands[0][0] == scored_cands[1][0]:
        findings.append(
            {
                "code": "MOD_PWR_AMBIGUOUS_REGULATOR",
                "severity": "error",
                "module": mid,
                "refs": [scored_cands[0][1]["des"], scored_cands[1][1]["des"]],
                "message": f"Multiple '{reg_mpn}' regulators tie for contract '{mid}' (cannot uniquely bind to '{vout_net}').",
            }
        )
        return findings, {"regulator": None}

    if reg is None:
        findings.append({"code": "MOD_PWR_REGULATOR_MISSING", "severity": "error", "module": mid, "message": f"Populated regulator '{reg_mpn}' not found."})
        return findings, {"regulator": None}

    detail: dict[str, Any] = {"regulator": reg["des"], "mpn": reg["mpn"], "computed_vout_v": None}

    # 1. Supply path continuity (VIN -> reg, and SW/VOUT -> vout_net via inductor/bead/direct)
    if vin_pin:
        actual_vin = reg["pins"].get(vin_pin, "")
        if not actual_vin or not _dc_connected(parts, actual_vin, vin_net):
            findings.append(
                {
                    "code": "MOD_PWR_SUPPLY_PATH_BROKEN",
                    "severity": "error",
                    "module": mid,
                    "ref": reg["des"],
                    "message": f"Regulator {reg['des']} VIN pin {vin_pin} ({actual_vin or 'NC'}) has no DC path to {vin_net}.",
                }
            )
    out_src_pin = sw_pin or vout_pin
    if out_src_pin:
        actual_out = reg["pins"].get(out_src_pin, "")
        if not actual_out or not _dc_connected(parts, actual_out, vout_net):
            findings.append(
                {
                    "code": "MOD_PWR_SUPPLY_PATH_BROKEN",
                    "severity": "error",
                    "module": mid,
                    "ref": reg["des"],
                    "message": f"Regulator {reg['des']} output pin {out_src_pin} ({actual_out or 'NC'}) has no DC/inductor/bead path to {vout_net}.",
                }
            )

    if en_pin:
        en_net = reg["pins"].get(en_pin, "")
        en_active_low = bool(module.get("en_active_low", False))
        if not _is_connected(en_net):
            findings.append({"code": "MOD_PWR_EN_FLOATING", "severity": "error", "module": mid, "ref": reg["des"], "message": f"Enable pin {en_pin} is disconnected."})
        elif not en_active_low and _is_gnd(en_net):
            findings.append(
                {
                    "code": "MOD_PWR_EN_TIED_TO_GND",
                    "severity": "error",
                    "module": mid,
                    "ref": reg["des"],
                    "message": f"Active-high enable pin {en_pin} of {reg['des']} is tied to GND ('{en_net}'), permanently disabling output.",
                }
            )
        elif en_active_low and _dc_connected(parts, en_net, vin_net):
            findings.append(
                {
                    "code": "MOD_PWR_EN_TIED_TO_VIN",
                    "severity": "error",
                    "module": mid,
                    "ref": reg["des"],
                    "message": f"Active-low enable pin {en_pin} of {reg['des']} is tied to VIN ('{en_net}'), permanently disabling output.",
                }
            )

    # 2. Feedback divider check (catches swapped top/bottom resistors and FB wrongly tied to SW!)
    if fb_pin and vref is not None:
        fb_net = reg["pins"].get(fb_pin, "")
        if not fb_net:
            findings.append({"code": "MOD_PWR_FB_DISCONNECTED", "severity": "error", "module": mid, "ref": reg["des"], "message": f"FB pin {fb_pin} disconnected."})
        else:
            r_top_list: list[tuple[str, float]] = []
            r_bot_list: list[tuple[str, float]] = []
            for p in parts:
                if p["dnp"] or p["prefix"] != "R" or len(p["pins"]) != 2:
                    continue
                n1, n2 = list(p["pins"].values())
                if fb_net not in (n1, n2):
                    continue
                other = n2 if n1 == fb_net else n1
                rv = parse_resistance_ohms(p["value"], p["mpn"])
                if rv is None or rv <= 0:
                    continue
                if _rail_filter_connected(parts, other, vout_net):
                    r_top_list.append((p["des"], rv))
                elif _is_gnd(other):
                    r_bot_list.append((p["des"], rv))
            if not r_top_list or not r_bot_list:
                findings.append(
                    {
                        "code": "MOD_PWR_FB_DIVIDER_INCOMPLETE",
                        "severity": "error",
                        "module": mid,
                        "ref": reg["des"],
                        "message": f"Feedback net '{fb_net}' missing top ({len(r_top_list)}) or bottom ({len(r_bot_list)}) resistor.",
                    }
                )
            else:
                r_top_eq = 1.0 / sum(1.0 / r for _, r in r_top_list)
                r_bot_eq = 1.0 / sum(1.0 / r for _, r in r_bot_list)
                vout_calc = float(vref) * (1.0 + r_top_eq / r_bot_eq)
                detail["computed_vout_v"] = round(vout_calc, 4)
                detail["fb_resistors"] = {"top": r_top_list, "bottom": r_bot_list}
                rel_err = abs(vout_calc - target_v) / target_v
                if rel_err > tol_rel:
                    findings.append(
                        {
                            "code": "MOD_PWR_FB_RATIO_MISMATCH",
                            "severity": "error",
                            "module": mid,
                            "ref": reg["des"],
                            "message": f"Computed Vout={vout_calc:.3f}V deviates {rel_err * 100:.1f}% from target {target_v:.3f}V (check R_top/R_bot swap).",
                        }
                    )

    # 3. Output decoupling cap check (NEVER count caps upstream of buck inductor L on SW!)
    min_caps = int(module.get("min_output_caps", 1))
    out_caps = [
        p["des"]
        for p in parts
        if not p["dnp"]
        and p["prefix"] == "C"
        and len(p["pins"]) == 2
        and any(_rail_filter_connected(parts, n, vout_net) for n in p["pins"].values())
        and any(_is_gnd(n) for n in p["pins"].values())
    ]
    detail["output_caps"] = out_caps
    if len(out_caps) < min_caps:
        findings.append(
            {
                "code": "MOD_PWR_DECOUPLING_MISSING",
                "severity": "error",
                "module": mid,
                "message": f"Output rail '{vout_net}' has {len(out_caps)} decoupling cap(s), expected >= {min_caps}.",
            }
        )

    # 4. Load domain binding check (catches connecting load to wrong voltage rail or broken series bead!)
    by_des = {p["des"]: p for p in parts}
    for load in module.get("load_domains") or ():
        lref = str(load["ref"])
        lpin = str(load["pin"])
        exp_net = str(load.get("expected_net") or vout_net)
        lp = by_des.get(lref)
        if lp is None:
            findings.append({"code": "MOD_PWR_LOAD_MISSING", "severity": "error", "module": mid, "ref": lref})
            continue
        actual_net = lp["pins"].get(lpin, "")
        if not actual_net or not _dc_connected(parts, actual_net, exp_net):
            findings.append(
                {
                    "code": "MOD_PWR_WRONG_DOMAIN",
                    "severity": "error",
                    "module": mid,
                    "ref": f"{lref}.{lpin}",
                    "message": f"Load {lref}.{lpin} is on '{actual_net or 'NC'}', not connected to expected domain '{exp_net}'.",
                }
            )

    return findings, detail


def verify_digital_interface_contract(
    enet: dict[str, Any],
    parts: list[dict[str, Any]],
    module: dict[str, Any],
    *,
    firmware_path: Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Verify MCU exact model, PinMux legality, signal endpoint bindings, testpoints & firmware sync."""
    mid = str(module["id"])
    findings: list[dict[str, Any]] = []
    mcu_mpn = str(module["mcu_mpn"])
    mcus = [p for p in parts if not p["dnp"] and _part_has_mpn(p, mcu_mpn)]
    if not mcus:
        findings.append({"code": "MOD_DIG_MCU_MISSING", "severity": "error", "module": mid, "message": f"Expected MCU '{mcu_mpn}' not found."})
        return findings, {"mcu": None}
    mcu = mcus[0]
    detail: dict[str, Any] = {"mcu": mcu["des"], "mpn": mcu["mpn"], "signals_verified": 0}

    # 1. Run full datasheet PinMux validator
    pm_res = validate_mcu_and_board_pinmux(enet)
    if not pm_res.get("passed"):
        for err in pm_res.get("errors") or ():
            findings.append(
                {
                    "code": "MOD_DIG_PINMUX_CONFLICT",
                    "severity": "error",
                    "module": mid,
                    "ref": err.get("ref") or mcu["des"],
                    "source_gate": err.get("gate") or err.get("code"),
                    "message": err.get("msg") or err.get("message") or "MCU PinMux conflict",
                }
            )

    # 2. Verify every declared signal endpoint & testpoint
    for sig in module.get("signals") or ():
        role = str(sig.get("role") or sig.get("net"))
        exp_net = str(sig["net"])
        exp_pin = str(sig["pin"]) if sig.get("pin") is not None else None
        exp_gpio = str(sig["gpio"]).upper() if sig.get("gpio") else None
        matched = False
        for pno, net in mcu["pins"].items():
            if net != exp_net:
                continue
            pname = mcu["pin_names"].get(pno, "").upper()
            if exp_pin and pno != exp_pin:
                continue
            if exp_gpio and exp_gpio not in pname and exp_gpio != pno.upper():
                continue
            matched = True
            break
        if not matched:
            findings.append(
                {
                    "code": "MOD_DIG_SIGNAL_MISMATCH",
                    "severity": "error",
                    "module": mid,
                    "ref": mcu["des"],
                    "role": role,
                    "message": f"Signal '{role}' expected net '{exp_net}' on pin/gpio '{exp_pin or exp_gpio or 'any'}' of {mcu['des']}.",
                }
            )
        else:
            detail["signals_verified"] += 1
        if sig.get("testpoint_required") and not _has_testpoint_on_net(parts, exp_net):
            findings.append(
                {
                    "code": "MOD_DIG_TESTPOINT_MISSING",
                    "severity": "error",
                    "module": mid,
                    "net": exp_net,
                    "message": f"Required testpoint missing on digital net '{exp_net}'.",
                }
            )

    # 3. Optional bidirectional firmware pin contract cross-check
    fw = firmware_path or (Path(module["firmware_path"]) if module.get("firmware_path") else None)
    if fw is not None:
        fw_res = verify_firmware_pin_contract(enet, fw, mcu_des=mcu["des"])
        detail["firmware_checked"] = True
        detail["firmware_passed"] = fw_res["passed"]
        if not fw_res["passed"]:
            fw_errors = fw_res.get("errors") or [
                f for f in (fw_res.get("findings") or ()) if str(f.get("severity") or "error").lower() == "error"
            ]
            for err in fw_errors:
                findings.append(
                    {
                        "code": "MOD_DIG_FIRMWARE_DRIFT",
                        "severity": "error",
                        "module": mid,
                        "source_code": err.get("code"),
                        "message": err.get("msg") or err.get("message") or str(err),
                    }
                )

    return findings, detail


def verify_analog_channel_contract(
    enet: dict[str, Any],
    parts: list[dict[str, Any]],
    module: dict[str, Any],
    *,
    verify_spice: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Verify analog signal path, dual op-amp unit pairing, testpoints, load & optional SPICE spec."""
    mid = str(module["id"])
    findings: list[dict[str, Any]] = []
    unmeasured: list[dict[str, Any]] = []
    in_net = str(module["input_net"])
    out_net = str(module["output_net"])
    forbidden_cross_nets = [str(n) for n in (module.get("forbidden_cross_nets") or ())]
    opamp_mpn = module.get("opamp_mpn")
    opamp_unit = str(module.get("opamp_unit") or "").strip().upper()
    extra_opamps = {str(opamp_mpn).strip().upper()} if opamp_mpn else None

    # 1. Path continuity from input_net -> output_net
    if not _signal_path_exists(parts, in_net, out_net, allow_ic_pass=True, extra_dual_opamps=extra_opamps):
        findings.append(
            {
                "code": "MOD_ANA_CHANNEL_OPEN_OR_SWAP",
                "severity": "error",
                "module": mid,
                "message": f"Analog channel '{mid}' has no valid signal path from '{in_net}' to '{out_net}'.",
            }
        )

    # 2. Forbidden cross-channel coupling (e.g., Left input wired into Right output -> stereo swap!)
    for bad_net in forbidden_cross_nets:
        if _signal_path_exists(parts, in_net, bad_net, allow_ic_pass=True, extra_dual_opamps=extra_opamps):
            findings.append(
                {
                    "code": "MOD_ANA_CHANNEL_SWAP",
                    "severity": "error",
                    "module": mid,
                    "message": f"Analog input '{in_net}' erroneously reaches forbidden channel net '{bad_net}'.",
                }
            )

    # 3. Dual op-amp unit integrity (Unit A = pins 1/2/3, Unit B = pins 5/6/7 must not cross-wire)
    if opamp_mpn and opamp_unit:
        if opamp_unit not in DUAL_OPAMP_UNITS:
            findings.append(
                {
                    "code": "MOD_ANA_INVALID_OPAMP_UNIT",
                    "severity": "error",
                    "module": mid,
                    "message": f"Unsupported dual op-amp unit '{opamp_unit}' (expected 'A' or 'B').",
                }
            )
        else:
            opamps = [p for p in parts if not p["dnp"] and _part_has_mpn(p, str(opamp_mpn))]
            if not opamps:
                findings.append({"code": "MOD_ANA_OPAMP_MISSING", "severity": "error", "module": mid, "message": f"Op-amp '{opamp_mpn}' not found."})
            else:
                unit_pins = DUAL_OPAMP_UNITS[opamp_unit]
                other_unit = DUAL_OPAMP_UNITS["B" if opamp_unit == "A" else "A"]
                matched_unit = False
                for op in opamps:
                    u_in_pos = op["pins"].get(unit_pins["in_pos"], "")
                    u_in_neg = op["pins"].get(unit_pins["in_neg"], "")
                    u_out = op["pins"].get(unit_pins["out"], "")
                    o_out = op["pins"].get(other_unit["out"], "")
                    in_connected = (u_in_pos and _signal_path_exists(parts, in_net, u_in_pos, allow_ic_pass=False)) or (
                        u_in_neg and _signal_path_exists(parts, in_net, u_in_neg, allow_ic_pass=False)
                    )
                    out_connected = bool(u_out and _signal_path_exists(parts, u_out, out_net, allow_ic_pass=False))
                    cross_out = bool(o_out and _signal_path_exists(parts, o_out, out_net, allow_ic_pass=False))
                    if in_connected and out_connected:
                        matched_unit = True
                        break
                    if in_connected and cross_out and not out_connected:
                        findings.append(
                            {
                                "code": "MOD_ANA_MULTIUNIT_MISMATCH",
                                "severity": "error",
                                "module": mid,
                                "ref": op["des"],
                                "message": f"Dual op-amp {op['des']} unit {opamp_unit} input is cross-wired to the opposite unit output.",
                            }
                        )
                        matched_unit = True
                        break
                if not matched_unit:
                    findings.append(
                        {
                            "code": "MOD_ANA_MULTIUNIT_MISMATCH",
                            "severity": "error",
                            "module": mid,
                            "message": f"No dual op-amp '{opamp_mpn}' unit {opamp_unit} cleanly bridges '{in_net}' -> '{out_net}'.",
                        }
                    )

    # 4. Accessible testpoints
    for tp_net in module.get("testpoint_nets") or ():
        if not _has_testpoint_on_net(parts, str(tp_net)):
            findings.append(
                {
                    "code": "MOD_ANA_TESTPOINT_MISSING",
                    "severity": "error",
                    "module": mid,
                    "net": str(tp_net),
                    "message": f"Required analog testpoint missing on '{tp_net}'.",
                }
            )

    detail: dict[str, Any] = {"input_net": in_net, "output_net": out_net}

    # 5. Optional output load/termination resistance verification (catches dropped load resistor!)
    load_cfg = module.get("load_check")
    if isinstance(load_cfg, dict):
        lnet = str(load_cfg.get("net") or out_net)
        load_res: list[tuple[str, float]] = []
        for p in parts:
            if p["dnp"] or p["prefix"] != "R" or len(p["pins"]) != 2:
                continue
            rn1, rn2 = list(p["pins"].values())
            if (rn1 == lnet and _is_gnd(rn2)) or (rn2 == lnet and _is_gnd(rn1)):
                rv = parse_resistance_ohms(p["value"], p["mpn"])
                if rv is not None and rv > 0:
                    load_res.append((p["des"], rv))
        if not load_res:
            findings.append(
                {
                    "code": "MOD_ANA_LOAD_MISSING",
                    "severity": "error",
                    "module": mid,
                    "net": lnet,
                    "message": f"Expected output load/termination resistor to GND missing on '{lnet}'.",
                }
            )
        else:
            r_eq = 1.0 / sum(1.0 / r for _, r in load_res)
            detail["load_ohm_eq"] = round(r_eq, 3)
            min_r = load_cfg.get("min_ohm")
            max_r = load_cfg.get("max_ohm")
            if (min_r is not None and r_eq < float(min_r)) or (max_r is not None and r_eq > float(max_r)):
                findings.append(
                    {
                        "code": "MOD_ANA_LOAD_OUT_OF_RANGE",
                        "severity": "error",
                        "module": mid,
                        "net": lnet,
                        "measured_ohm": round(r_eq, 3),
                        "message": f"Output load {r_eq:.1f} Ω on '{lnet}' outside [{min_r}, {max_r}] Ω.",
                    }
                )

    # 6. Optional W4 SPICE verification hook (propagate BOTH FAIL and UNMEASURED — never silently PASS!)
    if verify_spice and isinstance(module.get("spice_spec"), dict):
        from .spice_verify import run_spice_verification

        sres = run_spice_verification(enet, verify_spec=module["spice_spec"])
        detail["spice_verdict"] = sres["verdict"]
        if sres["verdict"] == "FAIL":
            findings.append(
                {
                    "code": "MOD_ANA_SPICE_FAIL",
                    "severity": "error",
                    "module": mid,
                    "message": f"SPICE spec '{module['spice_spec'].get('name')}' failed.",
                }
            )
        elif sres["verdict"] == "UNMEASURED":
            unmeasured.append(
                {
                    "code": "MOD_ANA_SPICE_UNMEASURED",
                    "severity": "warning",
                    "module": mid,
                    "missing": sres.get("missing") or [],
                    "message": f"SPICE spec '{module['spice_spec'].get('name')}' returned UNMEASURED (missing={sres.get('missing')}).",
                }
            )
    return findings, unmeasured, detail


def _extract_channel_graph(
    parts: list[dict[str, Any]],
    entry_net: str,
    exit_net: str,
    shared_nets: set[str],
) -> dict[str, Any]:
    """Extract a channel's populated subgraph, endpoint reachability, and exact bipartite topology."""
    stop_nets = shared_nets | set(GND_NETS) | {"VSS", "VSSA", "GNDA"}
    net_to_parts: dict[str, list[int]] = {}
    for idx, p in enumerate(parts):
        if p["dnp"]:
            continue
        for net in set(p["pins"].values()):
            net_to_parts.setdefault(net, []).append(idx)

    entry_present = bool(net_to_parts.get(entry_net))
    exit_present = bool(net_to_parts.get(exit_net))

    # 1. Reachability strictly from entry_net -> exit_net (never crossing GND/shared rails).
    reach_visited: set[str] = {entry_net} if entry_present else set()
    rq = deque([entry_net] if entry_present else [])
    while rq:
        cur = rq.popleft()
        if cur != entry_net and cur in stop_nets:
            continue
        for pidx in net_to_parts.get(cur, ()):
            p = parts[pidx]
            if len(p["pins"]) > 6:
                continue
            for nxt in set(p["pins"].values()):
                if nxt not in reach_visited:
                    if nxt == exit_net or nxt not in stop_nets:
                        reach_visited.add(nxt)
                        if nxt not in stop_nets:
                            rq.append(nxt)
    entry_reaches_exit = entry_present and exit_present and (exit_net in reach_visited)

    # 2. Full channel subgraph reachable from entry_net or exit_net (captures dangling/split halves too).
    selected_idx: set[int] = set()
    visited_nets: set[str] = set()
    q: deque[str] = deque()
    for seed_net in (entry_net, exit_net):
        if seed_net and seed_net in net_to_parts and seed_net not in visited_nets:
            visited_nets.add(seed_net)
            q.append(seed_net)
    while q:
        cur = q.popleft()
        if cur not in (entry_net, exit_net) and cur in stop_nets:
            continue
        for pidx in net_to_parts.get(cur, ()):
            p = parts[pidx]
            if len(p["pins"]) > 6:
                continue
            selected_idx.add(pidx)
            for nxt in set(p["pins"].values()):
                if nxt not in visited_nets and nxt not in stop_nets:
                    visited_nets.add(nxt)
                    q.append(nxt)

    # 3. Build exact labeled bipartite records keeping distinct internal net vertices.
    internal_nets: set[str] = set()
    part_records: list[tuple[str, Any, tuple[tuple[str, tuple[str, str]], ...]]] = []
    for pidx in sorted(selected_idx):
        p = parts[pidx]
        pref = p["prefix"]
        val_norm: Any = p["mpn"].upper()
        if pref in {"R", "C", "L"}:
            pv = parse_eng_value(p["value"] or p["mpn"], expected_kind=pref)
            val_norm = round(pv, 12) if pv is not None else p["value"].upper()
        sym_passive = pref in {"R", "C", "L"} and len(p["pins"]) == 2
        pin_edges: list[tuple[str, tuple[str, str]]] = []
        for pno, net in sorted(p["pins"].items()):
            if _is_gnd(net):
                node = ("A", "GND")
            elif net == entry_net:
                node = ("A", "ENTRY")
            elif net == exit_net:
                node = ("A", "EXIT")
            elif net in shared_nets:
                node = ("A", f"SHARED:{net}")
            else:
                node = ("I", net)
                internal_nets.add(net)
            pin_edges.append(("*" if sym_passive else pno, node))
        part_records.append((pref, val_norm, tuple(sorted(pin_edges))))

    return {
        "entry_present": entry_present,
        "exit_present": exit_present,
        "entry_reaches_exit": entry_reaches_exit,
        "part_records": part_records,
        "internal_nets": sorted(internal_nets),
        "local_nets": visited_nets - stop_nets,
        "refs": {parts[i]["des"] for i in selected_idx},
    }


def _channels_graph_isomorphic(
    graph_a: dict[str, Any],
    graph_b: dict[str, Any],
    *,
    allow_value_differences: bool = False,
    max_steps: int = 20_000,
) -> bool | None:
    """Exact bipartite graph isomorphism preserving anchor roles, pin direction & distinct internal nets.

    Returns True (isomorphic), False (provably non-isomorphic), or None (symmetry search budget hit).
    """
    from collections import Counter

    def _norm_parts(recs: list[tuple[str, Any, tuple[tuple[str, tuple[str, str]], ...]]]):
        return [(pref, None if allow_value_differences else val, edges) for pref, val, edges in recs]

    pa = _norm_parts(graph_a["part_records"])
    pb = _norm_parts(graph_b["part_records"])
    ia = list(graph_a["internal_nets"])
    ib = list(graph_b["internal_nets"])

    if len(pa) != len(pb) or len(ia) != len(ib):
        return False

    # Anchor-only parts (touching zero internal nets) must match exactly as multisets.
    anc_a = Counter(r for r in pa if all(node[0] == "A" for _, node in r[2]))
    anc_b = Counter(r for r in pb if all(node[0] == "A" for _, node in r[2]))
    if anc_a != anc_b:
        return False

    int_parts_a = [r for r in pa if any(node[0] == "I" for _, node in r[2])]
    int_parts_b = [r for r in pb if any(node[0] == "I" for _, node in r[2])]
    if len(int_parts_a) != len(int_parts_b):
        return False
    if not ia:
        return True

    # 1-WL color refinement on internal-net vertices to prune search cleanly.
    def _wl_colors(int_nets: list[str], iparts: list[Any]) -> dict[str, Any]:
        colors: dict[str, Any] = {n: 0 for n in int_nets}
        net_inc: dict[str, list[Any]] = {n: [] for n in int_nets}
        for rec in iparts:
            for _, node in rec[2]:
                if node[0] == "I":
                    net_inc[node[1]].append(rec)
        for _ in range(max(2, len(int_nets) + 1)):
            next_raw: dict[str, Any] = {}
            for n in int_nets:
                sigs = []
                for pref, val, edges in net_inc[n]:
                    colored_edges = tuple(
                        sorted(
                            (pno, ("SELF" if node == ("I", n) else (f"I:{colors[node[1]]}" if node[0] == "I" else node[1])))
                            for pno, node in edges
                        )
                    )
                    sigs.append((pref, val, colored_edges))
                next_raw[n] = tuple(sorted(sigs))
            palette = {sig: idx for idx, sig in enumerate(sorted(set(next_raw.values())))}
            next_colors = {n: palette[sig] for n, sig in next_raw.items()}
            if next_colors == colors:
                return next_raw
            colors = next_colors
        return {n: next_raw[n] for n in int_nets}

    col_a = _wl_colors(ia, int_parts_a)
    col_b = _wl_colors(ib, int_parts_b)
    if Counter(col_a.values()) != Counter(col_b.values()):
        return False

    buckets_b: dict[Any, list[str]] = {}
    for nb, c in col_b.items():
        buckets_b.setdefault(c, []).append(nb)

    # Order internal nets of A by smallest candidate bucket first.
    order_a = sorted(ia, key=lambda na: (len(buckets_b[col_a[na]]), na))
    target_counts = Counter(int_parts_b)

    # Precompute which internal nets appear in each part of A for incremental pruning.
    part_req_a = [{node[1] for _, node in r[2] if node[0] == "I"} for r in int_parts_a]
    mapping: dict[str, str] = {}
    used_b: set[str] = set()
    steps = 0
    budget_hit = False

    def _apply_map(rec: Any) -> Any:
        pref, val, edges = rec
        mapped = tuple(sorted((pno, ("I", mapping[node[1]]) if node[0] == "I" else node) for pno, node in edges))
        return (pref, val, mapped)

    def _dfs(idx: int) -> bool:
        nonlocal steps, budget_hit
        if idx == len(order_a):
            return Counter(_apply_map(r) for r in int_parts_a) == target_counts
        na = order_a[idx]
        for nb in buckets_b[col_a[na]]:
            if nb in used_b:
                continue
            steps += 1
            if steps > max_steps:
                budget_hit = True
                return False
            mapping[na] = nb
            used_b.add(nb)
            # Incremental consistency check on all parts whose internal nets are now fully mapped.
            consistent = True
            partial_counts: Counter[Any] = Counter()
            for r, req in zip(int_parts_a, part_req_a, strict=True):
                if req.issubset(mapping):
                    mr = _apply_map(r)
                    partial_counts[mr] += 1
                    if partial_counts[mr] > target_counts[mr]:
                        consistent = False
                        break
            if consistent and _dfs(idx + 1):
                return True
            del mapping[na]
            used_b.remove(nb)
            if budget_hit:
                return False
        return False

    if _dfs(0):
        return True
    return None if budget_hit else False


def verify_repeated_channel_contract(
    parts: list[dict[str, Any]],
    module: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Verify endpoint reachability, exact bipartite isomorphism, isolation & shared IC capacity."""
    mid = str(module["id"])
    findings: list[dict[str, Any]] = []
    unmeasured: list[dict[str, Any]] = []
    channels = module["channels"]
    shared_nets = {str(n) for n in (module.get("shared_nets") or ())}

    graphs: list[tuple[str, dict[str, Any]]] = []
    for ch in channels:
        cid = str(ch["id"])
        entry = str(ch["entry_net"])
        exit_n = str(ch["exit_net"])
        if entry == exit_n:
            findings.append(
                {
                    "code": "MOD_REP_ENDPOINT_COLLISION",
                    "severity": "error",
                    "module": mid,
                    "channel": cid,
                    "message": f"Channel '{cid}' declares identical entry and exit net '{entry}'.",
                }
            )
        g = _extract_channel_graph(parts, entry, exit_n, shared_nets)
        graphs.append((cid, g))
        if not g["entry_present"] or not g["exit_present"]:
            missing_ends = [n for n, ok in ((entry, g["entry_present"]), (exit_n, g["exit_present"])) if not ok]
            findings.append(
                {
                    "code": "MOD_REP_ENDPOINT_MISSING",
                    "severity": "error",
                    "module": mid,
                    "channel": cid,
                    "missing_endpoints": missing_ends,
                    "message": f"Channel '{cid}' endpoint net(s) {missing_ends} missing on populated components.",
                }
            )
        elif not g["part_records"]:
            findings.append({"code": "MOD_REP_CHANNEL_EMPTY", "severity": "error", "module": mid, "channel": cid})
        elif not g["entry_reaches_exit"]:
            findings.append(
                {
                    "code": "MOD_REP_CHANNEL_OPEN",
                    "severity": "error",
                    "module": mid,
                    "channel": cid,
                    "entry_net": entry,
                    "exit_net": exit_n,
                    "message": f"Channel '{cid}' is open: no channel-internal path connects '{entry}' to '{exit_n}'.",
                }
            )

    # 1. Cross-channel isolation (same non-shared net or shared private component across two channels)
    for i in range(len(graphs)):
        for j in range(i + 1, len(graphs)):
            cid_i, gi = graphs[i]
            cid_j, gj = graphs[j]
            overlap_nets = sorted(gi["local_nets"] & gj["local_nets"])
            overlap_refs = sorted(gi["refs"] & gj["refs"])
            if overlap_nets or overlap_refs:
                findings.append(
                    {
                        "code": "MOD_REP_CROSS_CHANNEL_SHORT",
                        "severity": "error",
                        "module": mid,
                        "channels": [cid_i, cid_j],
                        "overlap_nets": overlap_nets,
                        "overlap_refs": overlap_refs,
                        "message": f"Channels {cid_i} and {cid_j} share private nets {overlap_nets} or parts {overlap_refs}.",
                    }
                )

    # 2. Exact bipartite graph isomorphism against channel 0 (preserving internal node topology & pin order)
    ref_cid, ref_g = graphs[0]
    allow_val_diff = bool(module.get("allow_value_differences", False))
    for cid, g in graphs[1:]:
        iso = _channels_graph_isomorphic(ref_g, g, allow_value_differences=allow_val_diff)
        if iso is False:
            findings.append(
                {
                    "code": "MOD_REP_TOPOLOGY_ASYMMETRY",
                    "severity": "error",
                    "module": mid,
                    "reference_channel": ref_cid,
                    "channel": cid,
                    "reference_parts": len(ref_g["part_records"]),
                    "channel_parts": len(g["part_records"]),
                    "reference_internal_nets": len(ref_g["internal_nets"]),
                    "channel_internal_nets": len(g["internal_nets"]),
                    "message": (
                        f"Channel '{cid}' topology is not graph-isomorphic to reference '{ref_cid}' "
                        f"(parts {len(g['part_records'])} vs {len(ref_g['part_records'])}, "
                        f"internal nets {len(g['internal_nets'])} vs {len(ref_g['internal_nets'])})."
                    ),
                }
            )
        elif iso is None:
            unmeasured.append(
                {
                    "code": "MOD_REP_ISOMORPHISM_BUDGET",
                    "severity": "warning",
                    "module": mid,
                    "reference_channel": ref_cid,
                    "channel": cid,
                    "message": f"Channel '{cid}' isomorphism check hit symmetry search budget against '{ref_cid}'.",
                }
            )

    # 3. Shared driver IC capacity check (e.g. max 7 channels per ULN2003)
    for cap_rule in module.get("shared_resource_caps") or ():
        mpn_key = str(cap_rule["mpn"])
        max_per_ic = int(cap_rule["max_channels_per_ic"])
        ic_count = sum(1 for p in parts if not p["dnp"] and _part_has_mpn(p, mpn_key))
        if ic_count * max_per_ic < len(channels):
            findings.append(
                {
                    "code": "MOD_REP_CAPACITY_EXCEEDED",
                    "severity": "error",
                    "module": mid,
                    "mpn": mpn_key,
                    "message": f"{len(channels)} channels exceed capacity of {ic_count} x {mpn_key} ({ic_count * max_per_ic} max).",
                }
            )

    detail = {
        "channel_count": len(channels),
        "reference_signature_parts": len(ref_g["part_records"]),
        "channels": [
            {
                "id": cid,
                "entry_reaches_exit": g["entry_reaches_exit"],
                "internal_net_count": len(g["internal_nets"]),
                "parts": sorted(g["refs"]),
                "local_nets": sorted(g["local_nets"]),
            }
            for cid, g in graphs
        ],
    }
    return findings, unmeasured, detail


def verify_module_contracts(
    enet: dict[str, Any],
    contract_spec: dict[str, Any] | Path | str,
    *,
    firmware_path: Path | None = None,
    verify_spice: bool = False,
) -> dict[str, Any]:
    """Run all W6 pre-build & post-write module contract checks and return a unified verdict."""
    bundle = load_module_contracts(contract_spec)
    parts = _extract_parts(enet)
    all_findings: list[dict[str, Any]] = []
    module_reports: dict[str, Any] = {}
    rows: list[dict[str, Any]] = []
    required: set[str] = {"MOD_REF_AS_NET_GUARD"}

    # Global guard: component designator accidentally used as a net name
    ref_collisions = _find_ref_as_net_collisions(parts)
    if ref_collisions:
        for col in ref_collisions:
            all_findings.append(
                {
                    "code": "MOD_CONTRACT_REF_AS_NET",
                    "severity": "error",
                    "ref": col["ref"],
                    "message": f"Pin {col['ref']}.{col['pin']} uses net '{col['net']}', which collides with a component designator.",
                }
            )
    rows.append(check("MOD_REF_AS_NET_GUARD", not ref_collisions, collisions=ref_collisions))

    for mod in bundle["modules"]:
        mid = str(mod.get("id") or "unnamed")
        rule_id = f"MODULE_{mid}"
        required.add(rule_id)
        pre_err, pre_unmeas = validate_module_contract_spec(mod)
        if pre_err:
            all_findings.extend(pre_err)
            rows.append(check(rule_id, False, stage="prebuild", errors=pre_err))
            module_reports[mid] = {"verdict": "FAIL", "findings": pre_err}
            continue

        kind = str(mod["kind"]).lower()
        mod_unmeas: list[dict[str, Any]] = []
        if kind == "power":
            mod_findings, detail = verify_power_contract(parts, mod)
        elif kind == "digital_interface":
            mod_findings, detail = verify_digital_interface_contract(enet, parts, mod, firmware_path=firmware_path)
        elif kind == "analog_channel":
            mod_findings, mod_unmeas, detail = verify_analog_channel_contract(enet, parts, mod, verify_spice=verify_spice)
        else:
            mod_findings, mod_unmeas, detail = verify_repeated_channel_contract(parts, mod)

        combined_unmeas = [*pre_unmeas, *mod_unmeas]
        all_findings.extend(mod_findings)
        all_findings.extend(combined_unmeas)
        if mod_findings:
            rows.append(check(rule_id, False, kind=kind, error_count=len(mod_findings)))
            module_reports[mid] = {"verdict": "FAIL", "kind": kind, "detail": detail, "findings": [*mod_findings, *combined_unmeas]}
        elif combined_unmeas:
            reason = str(combined_unmeas[0].get("code") or "MOD_UNMEASURED")
            rows.append(check(rule_id, None, kind=kind, reason=reason))
            module_reports[mid] = {"verdict": "UNMEASURED", "kind": kind, "detail": detail, "findings": combined_unmeas}
        else:
            rows.append(check(rule_id, True, kind=kind))
            module_reports[mid] = {"verdict": "PASS", "kind": kind, "detail": detail, "findings": []}

    hashes = {"enet": digest(enet), "contracts": digest(bundle)}
    decision = decide("module_contracts", "internal", required, rows, hashes)
    return {
        **decision,
        "ok": decision["passed"],
        "modules": module_reports,
        "finding_count": len(all_findings),
        "findings": all_findings,
    }


def _expand_module_internal_nets(
    parts_list: list[dict[str, Any]],
    seed_nets: set[str],
    *,
    stop_nets: set[str] | None = None,
    extra_dual_opamps: set[str] | None = None,
) -> set[str]:
    """Expand boundary nets of a module to include its reachable internal non-GND/non-shared nets."""
    stops = (stop_nets or set()) | set(GND_NETS) | {"VSS", "VSSA", "GNDA"}
    dual_keys = ("LM358", "OPA2134", "NE5532", "TL072", "LM2904", *(extra_dual_opamps or ()))
    adj: dict[str, set[str]] = {}
    for p in parts_list:
        pref = p["prefix"]
        if len(p["pins"]) == 2 and pref in {"R", "C", "L", "FB", "F", "D"}:
            n1, n2 = list(p["pins"].values())
            if not _is_gnd(n1) and not _is_gnd(n2):
                adj.setdefault(n1, set()).add(n2)
                adj.setdefault(n2, set()).add(n1)
        elif pref in {"U", "IC"}:
            tag = f"{p['mpn']} {p['value']}".upper()
            if any(k and k in tag for k in dual_keys):
                for unit in DUAL_OPAMP_UNITS.values():
                    u_nets = [p["pins"].get(pin, "") for pin in unit.values()]
                    u_nets = [n for n in u_nets if _is_connected(n) and not _is_gnd(n)]
                    for a in u_nets:
                        for b in u_nets:
                            if a != b:
                                adj.setdefault(a, set()).add(b)
    visited = {n for n in seed_nets if n and not _is_gnd(n)}
    q = deque(visited)
    while q:
        cur = q.popleft()
        for nxt in adj.get(cur, ()):
            if nxt not in visited and nxt not in stops:
                visited.add(nxt)
                q.append(nxt)
    return visited


def analyze_contract_change_impact(
    old_enet: dict[str, Any],
    new_enet: dict[str, Any],
    contract_spec: dict[str, Any] | Path | str,
) -> dict[str, Any]:
    """Identify which contracts, firmware macros, tests and cached evidence are invalidated by a pin/power/DNP change."""
    bundle = load_module_contracts(contract_spec)
    old_list = _extract_parts(old_enet)
    new_list = _extract_parts(new_enet)
    old_parts = {p["des"]: p for p in old_list}
    new_parts = {p["des"]: p for p in new_list}

    changed_pins: list[dict[str, Any]] = []
    changed_nets: set[str] = set()
    for des in sorted(set(old_parts) | set(new_parts)):
        op = old_parts.get(des)
        np = new_parts.get(des)
        if op is None or np is None:
            nets = {n for n in (op or np)["pins"].values() if not _is_gnd(n)}
            changed_nets.update(nets)
            changed_pins.append({"ref": des, "change": "added" if op is None else "removed", "nets": sorted(nets)})
            continue
        if op["dnp"] != np["dnp"]:
            nets = {n for n in (set(op["pins"].values()) | set(np["pins"].values())) if not _is_gnd(n)}
            changed_nets.update(nets)
            changed_pins.append({"ref": des, "change": "dnp_toggled", "old_dnp": op["dnp"], "new_dnp": np["dnp"], "nets": sorted(nets)})
        if op["value"] != np["value"] or op["mpn"] != np["mpn"]:
            nets = {n for n in (set(op["pins"].values()) | set(np["pins"].values())) if not _is_gnd(n)}
            changed_nets.update(nets)
            changed_pins.append({"ref": des, "change": "value_or_mpn", "old": op["value"], "new": np["value"]})
        for pno in sorted(set(op["pins"]) | set(np["pins"])):
            on, nn = op["pins"].get(pno, ""), np["pins"].get(pno, "")
            if on != nn:
                if on and not _is_gnd(on):
                    changed_nets.add(on)
                if nn and not _is_gnd(nn):
                    changed_nets.add(nn)
                changed_pins.append({"ref": des, "pin": pno, "old_net": on, "new_net": nn})

    affected_modules: list[str] = []
    firmware_recheck: list[str] = []
    invalidated_evidence: set[str] = set()
    required_retests: set[str] = set()
    combined_parts = [*old_list, *new_list]

    for mod in bundle["modules"]:
        mid = str(mod["id"])
        kind = str(mod["kind"]).lower()
        mod_nets: set[str] = set()
        for k in ("vin_net", "vout_net", "input_net", "output_net"):
            if mod.get(k):
                mod_nets.add(str(mod[k]))
        for sig in mod.get("signals") or ():
            mod_nets.add(str(sig["net"]))
        for ch in mod.get("channels") or ():
            mod_nets.add(str(ch["entry_net"]))
            mod_nets.add(str(ch["exit_net"]))
        for ld in mod.get("load_domains") or ():
            if ld.get("expected_net"):
                mod_nets.add(str(ld["expected_net"]))
        if isinstance(mod.get("spice_spec"), dict):
            for sk in ("focus_net", "stim_net"):
                if mod["spice_spec"].get(sk):
                    mod_nets.add(str(mod["spice_spec"][sk]))

        # Expand internal nets for analog/power/repeated modules so editing an internal filter cap,
        # feedback divider resistor, or series ferrite bead accurately invalidates this module!
        if kind == "analog_channel":
            extra_op = {str(mod["opamp_mpn"]).strip().upper()} if mod.get("opamp_mpn") else None
            mod_nets |= _expand_module_internal_nets(combined_parts, mod_nets, extra_dual_opamps=extra_op)
        elif kind == "power":
            reg_mpn = str(mod.get("regulator_mpn") or "")
            for p in combined_parts:
                if reg_mpn and _part_has_mpn(p, reg_mpn):
                    if any(n in mod_nets for n in p["pins"].values()):
                        mod_nets |= {n for n in p["pins"].values() if not _is_gnd(n)}
            mod_nets |= _expand_module_internal_nets(combined_parts, mod_nets)
        elif kind == "repeated_channel":
            shared = {str(n) for n in (mod.get("shared_nets") or ())}
            for ch in mod.get("channels") or ():
                go = _extract_channel_graph(old_list, str(ch["entry_net"]), str(ch["exit_net"]), shared)
                gn = _extract_channel_graph(new_list, str(ch["entry_net"]), str(ch["exit_net"]), shared)
                mod_nets |= go["local_nets"] | gn["local_nets"]

        mod_nets = {n for n in mod_nets if n and not _is_gnd(n)}

        if mod_nets & changed_nets:
            affected_modules.append(mid)
            invalidated_evidence.update({"PCB_LAYOUT_AND_DRC", "NATIVE_FAB_BATCH"})
            if kind == "digital_interface":
                invalidated_evidence.add("FIRMWARE_PIN_CONTRACT")
                required_retests.update({"mcu_pinmux_check", "firmware_handoff_verify"})
                for sig in mod.get("signals") or ():
                    if sig["net"] in changed_nets:
                        firmware_recheck.append(f"board_pins.h:{sig.get('role') or sig['net']}")
            elif kind == "power":
                invalidated_evidence.add("POWER_GRAPH_AND_DERATING")
                required_retests.update({"power_contract_check", "rail_bringup_check"})
            elif kind == "analog_channel":
                invalidated_evidence.add("SPICE_SIMULATION")
                required_retests.update({"spice_metric_verify", "analog_bench_loopback"})
            elif kind == "repeated_channel":
                required_retests.add("repeated_channel_isomorphism_check")

    return {
        "changed_pin_count": len(changed_pins),
        "changed_pins": changed_pins,
        "changed_nets": sorted(changed_nets),
        "affected_modules": affected_modules,
        "firmware_items_to_recheck": sorted(set(firmware_recheck)),
        "invalidated_evidence": sorted(invalidated_evidence),
        "required_retests": sorted(required_retests),
    }
