"""Direct Schematic -> SPICE `.cir` Simulation Deck Generator (`agent-eda spice` / MCP `eda_export_spice`).

Extracts passive (`R`, `C`, `L`, `FB`) and semiconductor (`D`, `TVS`) networks directly from
EasyEDA Pro `.eprj3` folders, `.epro2` archives, or `.enet` netlists into standard `ngspice` / LTspice
`.cir` simulation decks:
  1. Subcircuit / neighborhood slicing (`focus_net`, BFS radius `hops=2`, stopping at supply/GND rails)
     with strict unit/value validation, component table audit, and unmodeled-part reporting;
  2. Automatic rail DC source synthesis (`VRAIL_*`) from `infer_rail_voltage` + AC/DC stimulus (`VSTIM`);
  3. Zero-ohm jumper protection (`0Ω -> 1mΩ` to prevent singular conductance matrices), ferrite-bead
     high-frequency RL macro-modeling (`600Ω@100MHz`), optional load attachment (`load_ohm`/`load_pf`),
     and approved model registry metadata;
  4. Controlled batch execution & numeric specification verification via `spice_verify.py` (W4).
"""

from __future__ import annotations

import math
import re
import shutil  # noqa: F401  # monkeypatch hook used by spice_verify & W1 tests
import subprocess  # noqa: F401  # monkeypatch hook used by spice_verify & W1 tests
from collections import deque
from pathlib import Path
from typing import Any

from .evidence import digest, sha
from .physics_solver import GND_NETS, infer_rail_voltage
from .verdict import check, decide

SPICE_UNSAFE_NODE_RE = re.compile(r"[^A-Za-z0-9_]+")
SCHOTTKY_RE = re.compile(r"(SS\d\d|B5819|1N5819|BAT54|MBR|SB\d|SK\d\d)", re.IGNORECASE)
TVS_24_RE = re.compile(r"(SMBJ24|SMCJ24|SMAJ24|24CA|24A)", re.IGNORECASE)
TVS_5_RE = re.compile(r"(SMAJ5|SMBJ5|PESD5|USBLC6|SRV05|TPD4E)", re.IGNORECASE)

# Approved built-in semiconductor models with explicit provenance & distribution metadata.
APPROVED_MODEL_REGISTRY: dict[str, dict[str, Any]] = {
    "D_GEN": {
        "card": ".model D_GEN D(Is=2.52e-9 Rs=0.568 N=1.752 Cjo=4p Bv=100 Ibv=100u)",
        "source": "agent-eda-flow builtin generic Si switching diode (1N4148-class)",
        "version": "1.0",
        "pin_map": ["A", "K"],
        "license": "MIT",
        "distribution_allowed": True,
    },
    "D_SCHOTTKY": {
        "card": ".model D_SCHOTTKY D(Is=1.2e-7 Rs=0.045 N=1.06 Cjo=110p Bv=40 Ibv=1m)",
        "source": "agent-eda-flow builtin 40V Schottky diode (SS34-class)",
        "version": "1.0",
        "pin_map": ["A", "K"],
        "license": "MIT",
        "distribution_allowed": True,
    },
    "D_TVS24V": {
        "card": ".model D_TVS24V D(Is=1e-11 Rs=0.08 N=1.5 Cjo=650p Bv=27.5 Ibv=1m)",
        "source": "agent-eda-flow builtin 24V standoff TVS approximation (SMBJ24-class)",
        "version": "1.0",
        "pin_map": ["A", "K"],
        "license": "MIT",
        "distribution_allowed": True,
    },
    "D_TVS5V": {
        "card": ".model D_TVS5V D(Is=1e-12 Rs=0.12 N=1.4 Cjo=12p Bv=6.4 Ibv=1m)",
        "source": "agent-eda-flow builtin 5V ESD/TVS approximation (SMAJ5-class)",
        "version": "1.0",
        "pin_map": ["A", "K"],
        "license": "MIT",
        "distribution_allowed": True,
    },
}

_STRICT_SCALE = {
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
    "Meg": 1e6,
    "MEG": 1e6,
    "meg": 1e6,
    "G": 1e9,
}

_IEC_SHORT_RE = re.compile(r"^(\d+)([rRkKmMuUnNpPµμ])(\d+)$")
_STD_VALUE_RE = re.compile(
    r"^(\d+(?:\.\d+)?)\s*(Meg|MEG|meg|[pnuµμmkKMG]?)\s*(Ω|ohm|OHM|Ohm|ohms|OHMS|R|r|F|f|H|h|Hz|HZ|hz|V|v|A|a|W|w)?(?=$|[\s/@,;(±+-])"
)
_UNIT_BAD_FOR_R = {"f", "h", "hz", "v", "a", "w"}
_UNIT_BAD_FOR_C = {"ω", "ohm", "ohms", "r", "h", "hz", "v", "a", "w"}
_UNIT_BAD_FOR_L = {"ω", "ohm", "ohms", "r", "f", "hz", "v", "a", "w"}


def parse_strict_spice_value(raw: str, expected_kind: str) -> tuple[float | None, str | None]:
    """Strictly parse a passive component value and reject mismatched physical units."""
    text = (raw or "").strip()
    if not text:
        return None, "MISSING_VALUE"
    head = text.split("/")[0].split("(")[0].strip()
    if not head:
        return None, "MISSING_VALUE"
    upper = head.upper()
    if upper in {"NC", "DNP"}:
        return None, "DNP"
    if upper == "TBD":
        return None, "UNRESOLVED_TBD"

    # IEC compact notation such as 4k7, 2R2, 100R, 4n7, 2u2, 10p5
    m_short = _IEC_SHORT_RE.match(head.split()[0])
    if m_short:
        whole, sep, frac = m_short.groups()
        num = float(f"{whole}.{frac}")
        if expected_kind == "R":
            if sep in {"r", "R"}:
                return num, None
            if sep in {"k", "K", "M", "m"}:
                return num * _STRICT_SCALE[sep], None
            return None, f"INVALID_PREFIX_FOR_R:{sep}"
        if expected_kind == "C":
            if sep in {"p", "n", "u", "µ", "μ", "m"}:
                return num * _STRICT_SCALE[sep], None
            return None, f"INVALID_PREFIX_FOR_C:{sep}"
        if expected_kind == "L":
            if sep in {"n", "u", "µ", "μ", "m"}:
                return num * _STRICT_SCALE[sep], None
            return None, f"INVALID_PREFIX_FOR_L:{sep}"

    m = _STD_VALUE_RE.match(head)
    if not m:
        return None, f"UNPARSEABLE_VALUE:{head}"
    val = float(m.group(1))
    prefix = m.group(2) or ""
    unit = (m.group(3) or "").strip()
    unit_low = unit.lower()

    if expected_kind == "R":
        if unit_low in _UNIT_BAD_FOR_R:
            return None, f"WRONG_UNIT_FOR_R:{unit}"
        if prefix in {"p", "n", "u", "µ", "μ"}:
            return None, f"INVALID_PREFIX_FOR_R:{prefix}"
        if prefix == "m" and unit_low not in {"ω", "ohm", "ohms", "r"}:
            return None, "AMBIGUOUS_MILLIOHM_UNIT"
        return val * _STRICT_SCALE[prefix], None

    if expected_kind == "C":
        if unit_low in _UNIT_BAD_FOR_C:
            return None, f"WRONG_UNIT_FOR_C:{unit}"
        if prefix in {"k", "K", "M", "Meg", "MEG", "meg", "G"}:
            return None, f"INVALID_PREFIX_FOR_C:{prefix}"
        if prefix == "" and unit_low != "f":
            return None, "MISSING_CAP_UNIT"
        if val <= 0:
            return None, "NON_POSITIVE_CAPACITANCE"
        return val * _STRICT_SCALE[prefix], None

    if expected_kind == "L":
        if unit_low in _UNIT_BAD_FOR_L:
            return None, f"WRONG_UNIT_FOR_L:{unit}"
        if prefix in {"k", "K", "M", "Meg", "MEG", "meg", "G"}:
            return None, f"INVALID_PREFIX_FOR_L:{prefix}"
        if prefix == "" and unit_low != "h":
            return None, "MISSING_IND_UNIT"
        if val <= 0:
            return None, "NON_POSITIVE_INDUCTANCE"
        return val * _STRICT_SCALE[prefix], None

    return None, f"UNSUPPORTED_KIND:{expected_kind}"


def _spice_node(net_name: str) -> str:
    if not net_name or net_name.strip().upper() in GND_NETS:
        return "0"
    cleaned = SPICE_UNSAFE_NODE_RE.sub("_", net_name.strip()).strip("_")
    if not cleaned:
        return "N_UNNAMED"
    if cleaned[0].isdigit():
        return f"N_{cleaned}"
    return cleaned


def _fmt_spice_val(val: float) -> str:
    av = abs(val)
    if av == 0.0:
        return "0"
    if av >= 1e6:
        return f"{val / 1e6:.6g}Meg"
    if av >= 1e3:
        return f"{val / 1e3:.6g}k"
    if av >= 1.0:
        return f"{val:.6g}"
    if av >= 1e-3:
        return f"{val * 1e3:.6g}m"
    if av >= 1e-6:
        return f"{val * 1e6:.6g}u"
    if av >= 1e-9:
        return f"{val * 1e9:.6g}n"
    return f"{val * 1e12:.6g}p"


def _fmt_freq(hz: float) -> str:
    if hz < 1e3:
        return f"{hz:g}"
    return _fmt_spice_val(hz)


def _classify_unmodeled(des: str) -> str:
    du = des.upper()
    if re.match(r"^(J|CN|P|H|CON|USB|ETH)\d*", du):
        return "connector"
    if re.match(r"^(U|IC)\d*", du):
        return "active_ic"
    if re.match(r"^(Q|M|T)\d*", du):
        return "transistor"
    if re.match(r"^(SW|K|RLY)\d*", du):
        return "switch_or_relay"
    return "other"


def _extract_components_and_issues(
    enet: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract 2-pin SPICE elements, invalid-value passives, DNP passives, and unmodeled parts."""
    comps = enet.get("components") or {}
    elements: list[dict[str, Any]] = []
    invalid_elements: list[dict[str, Any]] = []
    skipped_dnp: list[dict[str, Any]] = []
    unmodeled_all: list[dict[str, Any]] = []

    for _cid, comp in sorted(comps.items()):
        props = comp.get("props") or {}
        des = str(props.get("Designator") or "").strip()
        if not des:
            continue
        add_bom = str(props.get("Add into BOM") or "yes").strip().lower() not in {"no", "false", "0"}
        val_raw = str(props.get("Value") or "").strip()
        mpn = str(props.get("Manufacturer Part") or "").strip()
        pin_map = comp.get("pinInfoMap") or {}

        pins: list[tuple[str, str, str]] = []
        for pno, pinfo in sorted(pin_map.items(), key=lambda kv: str(kv[0])):
            net = str((pinfo or {}).get("net") or "").strip()
            pname = str((pinfo or {}).get("name") or "").strip()
            if net:
                pins.append((str(pno), pname, net))

        if not add_bom:
            skipped_dnp.append({"des": des, "value": val_raw, "nets": sorted({p[2] for p in pins})})
            continue

        du = des.upper()
        is_two_pin_supported = len(pins) == 2 and bool(re.match(r"^(R|C|L|FB|D|TVS|ESD|ZD)\d+$", du))
        if not is_two_pin_supported:
            if pins:
                unmodeled_all.append(
                    {
                        "des": des,
                        "category": _classify_unmodeled(des),
                        "value": val_raw,
                        "mpn": mpn,
                        "pins": {p[0]: p[2] for p in pins},
                        "nets": sorted({p[2] for p in pins}),
                    }
                )
            continue

        n1, n2 = pins[0][2], pins[1][2]
        if n1 == n2:
            continue

        if re.match(r"^R\d+$", du):
            raw_src = val_raw if val_raw else mpn
            rv, err = parse_strict_spice_value(raw_src, "R")
            if err == "DNP":
                skipped_dnp.append({"des": des, "value": raw_src, "nets": [n1, n2]})
                continue
            if rv is None:
                invalid_elements.append(
                    {
                        "des": des,
                        "kind": "R",
                        "raw": raw_src,
                        "explicit_value": bool(val_raw),
                        "reason": err or "INVALID_R",
                        "n1": n1,
                        "n2": n2,
                    }
                )
                continue
            elements.append(
                {
                    "kind": "R",
                    "des": des,
                    "n1": n1,
                    "n2": n2,
                    "value": max(1e-3, rv),  # 0-ohm -> 1 mOhm to avoid singular SPICE matrix
                    "raw": raw_src,
                    "model_source": "ideal_resistor",
                }
            )
        elif re.match(r"^C\d+$", du):
            raw_src = val_raw if val_raw else mpn
            cv, err = parse_strict_spice_value(raw_src, "C")
            if err == "DNP":
                skipped_dnp.append({"des": des, "value": raw_src, "nets": [n1, n2]})
                continue
            if cv is None or cv <= 0:
                invalid_elements.append(
                    {
                        "des": des,
                        "kind": "C",
                        "raw": raw_src,
                        "explicit_value": bool(val_raw),
                        "reason": err or "INVALID_C",
                        "n1": n1,
                        "n2": n2,
                    }
                )
                continue
            elements.append(
                {
                    "kind": "C",
                    "des": des,
                    "n1": n1,
                    "n2": n2,
                    "value": cv,
                    "raw": raw_src,
                    "model_source": "ideal_capacitor",
                }
            )
        elif re.match(r"^(L|FB)\d+$", du):
            raw_src = val_raw if val_raw else mpn
            if du.startswith("FB") or "@100M" in (val_raw + mpn).upper():
                z_part = raw_src.split("@")[0].strip() if raw_src else "600Ω"
                z100, err = parse_strict_spice_value(z_part, "R")
                if err == "DNP":
                    skipped_dnp.append({"des": des, "value": raw_src, "nets": [n1, n2]})
                    continue
                if z100 is None:
                    invalid_elements.append(
                        {
                            "des": des,
                            "kind": "FB",
                            "raw": raw_src,
                            "explicit_value": bool(val_raw),
                            "reason": err or "INVALID_FB",
                            "n1": n1,
                            "n2": n2,
                        }
                    )
                    continue
                l_eq = max(1e-9, z100 / (2.0 * math.pi * 100e6))
                elements.append(
                    {
                        "kind": "FB",
                        "des": des,
                        "n1": n1,
                        "n2": n2,
                        "value": l_eq,
                        "r_damp": max(50.0, z100),
                        "raw": raw_src or "600R@100MHz",
                        "model_source": "ferrite_bead_rl_macro_100mhz",
                    }
                )
            else:
                lv, err = parse_strict_spice_value(raw_src, "L")
                if err == "DNP":
                    skipped_dnp.append({"des": des, "value": raw_src, "nets": [n1, n2]})
                    continue
                if lv is None or lv <= 0:
                    invalid_elements.append(
                        {
                            "des": des,
                            "kind": "L",
                            "raw": raw_src,
                            "explicit_value": bool(val_raw),
                            "reason": err or "INVALID_L",
                            "n1": n1,
                            "n2": n2,
                        }
                    )
                    continue
                elements.append(
                    {
                        "kind": "L",
                        "des": des,
                        "n1": n1,
                        "n2": n2,
                        "value": max(1e-9, lv),
                        "raw": raw_src,
                        "model_source": "ideal_inductor",
                    }
                )
        elif re.match(r"^(D|TVS|ESD|ZD)\d+$", du):
            p1_name = pins[0][1].upper()
            p2_name = pins[1][1].upper()
            anode, cathode = n1, n2
            if p1_name in {"K", "C", "CATHODE", "-"} or p2_name in {"A", "ANODE", "+"}:
                anode, cathode = n2, n1
            tag = f"{val_raw} {mpn}"
            if TVS_24_RE.search(tag):
                model = "D_TVS24V"
            elif TVS_5_RE.search(tag):
                model = "D_TVS5V"
            elif SCHOTTKY_RE.search(tag):
                model = "D_SCHOTTKY"
            else:
                model = "D_GEN"
            elements.append(
                {
                    "kind": "D",
                    "des": des,
                    "n1": anode,
                    "n2": cathode,
                    "model": model,
                    "raw": val_raw or mpn,
                    "model_source": f"approved_builtin:{model}",
                }
            )

    return elements, invalid_elements, skipped_dnp, unmodeled_all


def _extract_two_pin_elements(enet: dict[str, Any]) -> list[dict[str, Any]]:
    """Backward-compatible helper returning only valid 2-pin extracted SPICE elements."""
    elems, _, _, _ = _extract_components_and_issues(enet)
    return elems


def _is_non_gnd_connected(elems: list[dict[str, Any]], net_a: str, net_b: str) -> bool:
    if net_a == net_b:
        return True
    adj: dict[str, set[str]] = {}
    for el in elems:
        n1, n2 = el["n1"], el["n2"]
        if n1.upper() in GND_NETS or n2.upper() in GND_NETS:
            continue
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


def _validate_approved_models(extra_models: dict[str, dict[str, Any]] | None) -> tuple[dict[str, dict[str, Any]], str | None]:
    registry = {k: dict(v) for k, v in APPROVED_MODEL_REGISTRY.items()}
    if not extra_models:
        return registry, None
    from .spice_verify import check_deck_safety

    for name, meta in extra_models.items():
        if not isinstance(meta, dict):
            return registry, f"INVALID_MODEL_ENTRY:{name}"
        card = str(meta.get("card") or "").strip()
        source = str(meta.get("source") or "").strip()
        version = str(meta.get("version") or "").strip()
        pin_map = meta.get("pin_map")
        if not card or not source or not version or not isinstance(pin_map, list) or not pin_map:
            return registry, f"INCOMPLETE_MODEL_PROVENANCE:{name}"
        if check_deck_safety(card):
            return registry, f"UNSAFE_MODEL_CARD:{name}"
        registry[name] = {
            "card": card,
            "source": source,
            "version": version,
            "pin_map": list(pin_map),
            "license": str(meta.get("license") or "unspecified"),
            "distribution_allowed": bool(meta.get("distribution_allowed", False)),
        }
    return registry, None


def generate_spice_deck(
    enet: dict[str, Any],
    *,
    title: str = "agent_eda_flow_subckt",
    focus_net: str | None = None,
    stim_net: str | None = None,
    hops: int = 2,
    out_cir: Path | None = None,
    run_ngspice: bool = False,
    ac_start_hz: float = 0.1,
    ac_stop_hz: float = 100_000.0,
    ac_points_per_dec: int = 50,
    load_ohm: float | None = None,
    load_pf: float | None = None,
    value_overrides: dict[str, float] | None = None,
    approved_models: dict[str, dict[str, Any]] | None = None,
    verify_spec: dict[str, Any] | Path | str | None = None,
    ngspice_bin: str | Path | None = None,
    report_md: Path | None = None,
    sweep_corners: bool = False,
) -> dict[str, Any]:
    """Generate a validated `ngspice` / LTspice `.cir` deck; delegate execution/verification to `spice_verify`."""
    if run_ngspice or verify_spec is not None:
        from .spice_verify import run_spice_verification

        return run_spice_verification(
            enet,
            title=title,
            focus_net=focus_net,
            stim_net=stim_net,
            hops=hops,
            out_cir=out_cir,
            run_ngspice=True,
            verify_spec=verify_spec,
            ac_start_hz=ac_start_hz,
            ac_stop_hz=ac_stop_hz,
            ac_points_per_dec=ac_points_per_dec,
            load_ohm=load_ohm,
            load_pf=load_pf,
            value_overrides=value_overrides,
            approved_models=approved_models,
            ngspice_bin=ngspice_bin,
            report_md=report_md,
            sweep_corners=sweep_corners,
        )

    model_registry, model_err = _validate_approved_models(approved_models)
    all_elems, invalid_all, skipped_dnp, unmodeled_all = _extract_components_and_issues(enet)

    # Compute slice neighborhood over BOTH valid and invalid 2-pin passives so corrupt parts cannot hide.
    if focus_net:
        combined = [(idx, el["n1"], el["n2"], True) for idx, el in enumerate(all_elems)] + [
            (idx, inv["n1"], inv["n2"], False) for idx, inv in enumerate(invalid_all)
        ]
        adj: dict[str, list[tuple[int, str, str, bool]]] = {}
        for item in combined:
            adj.setdefault(item[1], []).append(item)
            adj.setdefault(item[2], []).append(item)

        selected_valid: set[int] = set()
        selected_invalid: set[int] = set()
        visited_nets: set[str] = {focus_net}
        q: deque[tuple[str, int]] = deque([(focus_net, 0)])
        while q:
            cur_net, dist = q.popleft()
            if dist >= hops:
                continue
            for idx, n1, n2, is_valid in adj.get(cur_net, []):
                if is_valid:
                    selected_valid.add(idx)
                else:
                    selected_invalid.add(idx)
                other = n2 if n1 == cur_net else n1
                is_rail_or_gnd = other.upper() in GND_NETS or (infer_rail_voltage(other) not in (None, 0.0))
                if other not in visited_nets and not is_rail_or_gnd:
                    visited_nets.add(other)
                    q.append((other, dist + 1))
        elems = [dict(all_elems[i]) for i in sorted(selected_valid)]
        slice_invalid = [invalid_all[i] for i in sorted(selected_invalid)]
    else:
        elems = [dict(el) for el in all_elems]
        # On full-board export without focus_net, still reject explicitly invalid/wrong-unit Value fields.
        slice_invalid = [inv for inv in invalid_all if inv.get("explicit_value")]

    if value_overrides:
        for el in elems:
            if el["des"] in value_overrides and el["kind"] in {"R", "C", "L"}:
                ov = float(value_overrides[el["des"]])
                if not math.isfinite(ov) or ov <= 0:
                    slice_invalid.append(
                        {"des": el["des"], "kind": el["kind"], "raw": str(ov), "reason": "INVALID_OVERRIDE"}
                    )
                else:
                    el["value"] = max(1e-3, ov) if el["kind"] == "R" else ov
                    el["raw"] = f"{el['raw']} [override={_fmt_spice_val(el['value'])}]"

    referenced_nets: set[str] = set()
    used_models: set[str] = set()
    body_lines: list[str] = []
    component_table: list[dict[str, Any]] = []

    for el in elems:
        referenced_nets.add(el["n1"])
        referenced_nets.add(el["n2"])
        sn1, sn2 = _spice_node(el["n1"]), _spice_node(el["n2"])
        safe_id = re.sub(r"[^A-Za-z0-9_]", "", el["des"])
        safe_raw = re.sub(r"[\r\n]+", " ", str(el["raw"])).strip()
        k = el["kind"]
        if k == "R":
            sname = f"R_{safe_id}"
            body_lines.append(f"{sname} {sn1} {sn2} {_fmt_spice_val(el['value'])} ; {safe_raw}")
        elif k == "C":
            sname = f"C_{safe_id}"
            body_lines.append(f"{sname} {sn1} {sn2} {_fmt_spice_val(el['value'])} ; {safe_raw}")
        elif k == "L":
            sname = f"L_{safe_id}"
            body_lines.append(f"{sname} {sn1} {sn2} {_fmt_spice_val(el['value'])} ; {safe_raw}")
        elif k == "FB":
            sname = f"L_FB_{safe_id}"
            mid = f"N_FB_{safe_id}"
            body_lines.append(f"R_FBDC_{safe_id} {sn1} {mid} 0.08 ; {safe_raw} DCR")
            body_lines.append(f"L_FB_{safe_id} {mid} {sn2} {_fmt_spice_val(el['value'])}")
            body_lines.append(f"R_FBDAMP_{safe_id} {mid} {sn2} {_fmt_spice_val(el['r_damp'])}")
        elif k == "D":
            sname = f"D_{safe_id}"
            used_models.add(el["model"])
            body_lines.append(f"{sname} {sn1} {sn2} {el['model']} ; {safe_raw}")
        else:
            continue
        component_table.append(
            {
                "des": el["des"],
                "spice_name": sname,
                "kind": k,
                "raw_value": el["raw"],
                "parsed_value": el.get("value"),
                "n1": el["n1"],
                "n2": el["n2"],
                "spice_n1": sn1,
                "spice_n2": sn2,
                "model_source": el.get("model_source", "unknown"),
            }
        )

    # Identify unmodeled active/connector parts touching the slice's non-GND nets.
    slice_sig_nets = {n for n in referenced_nets if n.upper() not in GND_NETS}
    unmodeled_parts: list[dict[str, Any]] = []
    for part in unmodeled_all:
        touching = {pno: net for pno, net in part["pins"].items() if net in slice_sig_nets}
        if touching:
            unmodeled_parts.append(
                {
                    "des": part["des"],
                    "category": part["category"],
                    "value": part["value"],
                    "mpn": part["mpn"],
                    "pins_on_slice": touching,
                }
            )

    hashes = {
        "enet": digest(enet),
        "selection": digest(
            [focus_net, stim_net, hops, ac_start_hz, ac_stop_hz, ac_points_per_dec, load_ohm, load_pf, value_overrides]
        ),
    }
    required = {"SPICE_DECK"}
    known = {
        str(info.get("net") or "").strip()
        for c in (enet.get("components") or {}).values()
        for info in (c.get("pinInfoMap") or {}).values()
        if info
    }

    problem: str | None = model_err
    problem_detail: dict[str, Any] = {}
    if not problem:
        for target in (focus_net, stim_net):
            if target is not None and (not target.strip() or target not in known):
                problem = "SPICE_UNKNOWN_NET"
                problem_detail["net"] = target
                break
    if not problem and slice_invalid:
        problem = "SPICE_INVALID_VALUE"
        problem_detail["invalid_elements"] = slice_invalid
    if not problem and (not body_lines or hops <= 0):
        problem = "SPICE_EMPTY_SLICE"
    if not problem and any(n and n not in referenced_nets for n in (focus_net, stim_net)):
        problem = "SPICE_DISCONNECTED_TARGET"
    if not problem and stim_net and stim_net.upper() in GND_NETS:
        problem = "SPICE_INVALID_STIMULUS"
    if not problem and focus_net and stim_net and not _is_non_gnd_connected(elems, stim_net, focus_net):
        problem = "SPICE_DISCONNECTED_TARGET"
        problem_detail["reason_detail"] = f"No non-GND signal path between {stim_net} and {focus_net}."
    if not problem and (ac_start_hz <= 0 or ac_stop_hz <= ac_start_hz or ac_points_per_dec < 2):
        problem = "SPICE_INVALID_SWEEP"
    if not problem and load_ohm is not None and (not math.isfinite(load_ohm) or load_ohm <= 0):
        problem = "SPICE_INVALID_LOAD"
    if not problem and load_pf is not None and (not math.isfinite(load_pf) or load_pf <= 0):
        problem = "SPICE_INVALID_LOAD"

    signal_nodes = [n for n in referenced_nets if n.upper() not in GND_NETS]
    if not problem and len({_spice_node(n).lower() for n in signal_nodes}) != len(signal_nodes):
        problem = "SPICE_NODE_COLLISION"

    if problem:
        verdict = decide("simulation", "internal", required, [check("SPICE_DECK", False, reason=problem, **problem_detail)], hashes)
        return {
            **verdict,
            "ok": False,
            "error": problem,
            "invalid_elements": slice_invalid,
            "title": title,
            "focus_net": focus_net,
            "stim_net": stim_net,
            "elements_exported": 0,
            "component_table": [],
            "unmodeled_parts": unmodeled_parts,
            "skipped_dnp": skipped_dnp,
            "nets_referenced": sorted(referenced_nets),
            "models_included": [],
            "model_metadata": {},
            "rails_synthesized": {},
            "deck_text": "",
            "written_cir": None,
            "ngspice": {"executed": False},
            "generation": "FAIL",
            "execution": "UNMEASURED",
            "performance": "UNMEASURED",
        }

    # Optional explicit external load on focus_net -> GND
    load_lines: list[str] = []
    if focus_net and (load_ohm is not None or load_pf is not None):
        fnode = _spice_node(focus_net)
        if load_ohm is not None:
            load_lines.append(f"R_LOAD {fnode} 0 {_fmt_spice_val(load_ohm)} ; explicit load resistance")
        if load_pf is not None:
            load_lines.append(f"C_LOAD {fnode} 0 {_fmt_spice_val(load_pf * 1e-12)} ; explicit load capacitance")

    # Synthesize DC rail sources & optional AC stimulus
    source_lines: list[str] = []
    rails_synthesized: dict[str, float] = {}
    stim_target = stim_net
    if stim_target is None and focus_net:
        for n in sorted(referenced_nets):
            rv = infer_rail_voltage(n)
            if rv and rv > 0 and n != focus_net:
                stim_target = n
                break

    for net in sorted(referenced_nets):
        if net.upper() in GND_NETS:
            continue
        rv = infer_rail_voltage(net)
        snode = _spice_node(net)
        if stim_target and net == stim_target:
            dc_v = rv if (rv is not None and rv > 0) else 1.0
            source_lines.append(f"VSTIM {snode} 0 DC {dc_v:g} AC 1.0")
            rails_synthesized[net] = dc_v
        elif rv is not None and rv > 0:
            source_lines.append(f"VRAIL_{snode} {snode} 0 DC {rv:g}")
            rails_synthesized[net] = rv

    safe_title = re.sub(r"[\r\n]+", " ", str(title)).strip() or "agent_eda_flow_subckt"
    deck_lines = [
        f"* {safe_title} - Auto-generated by agent-eda-flow W4 SPICE Engine",
        "* Compatible with ngspice (`ngspice -b deck.cir`) and LTspice",
        ".options rshunt=1e12 reltol=1e-4",
        "",
        "* --- Synthesized Power Rails & AC Stimulus ---",
        *(source_lines or ["* (No independent DC rail sources detected; attach external stimulus as needed)"]),
        "",
        "* --- Extracted Schematic Passive & Diode Network ---",
        *body_lines,
        *(["", "* --- Explicit Load Model ---", *load_lines] if load_lines else []),
        "",
    ]

    model_metadata: dict[str, dict[str, Any]] = {}
    if used_models:
        deck_lines.append("* --- Approved Semiconductor Device Models ---")
        for m in sorted(used_models):
            meta = model_registry[m]
            deck_lines.append(meta["card"])
            model_metadata[m] = {k: v for k, v in meta.items() if k != "card"}
        deck_lines.append("")

    ac_cmd = f".ac dec {int(ac_points_per_dec)} {_fmt_freq(ac_start_hz)} {_fmt_freq(ac_stop_hz)}"
    deck_lines.extend(
        [
            "* --- Standard Analyses ---",
            ".op",
            *(
                [ac_cmd]
                if any(ln.startswith("VSTIM ") for ln in source_lines)
                else [f"* {ac_cmd}  ; Add `AC 1.0` source or `--stim-net` to enable AC sweep"]
            ),
            ".end",
            "",
        ]
    )
    deck_text = "\n".join(deck_lines)

    written_path: str | None = None
    if out_cir is not None:
        out_cir.parent.mkdir(parents=True, exist_ok=True)
        out_cir.write_text(deck_text, encoding="utf-8")
        written_path = str(out_cir.resolve())

    from .spice_verify import find_ngspice

    ngspice_found = find_ngspice(ngspice_bin)
    sim_result: dict[str, Any] = {"available": bool(ngspice_found), "executed": False}
    hashes["deck"] = sha(out_cir.read_bytes() if out_cir else deck_text.encode("utf-8"))

    rows = [
        check("SPICE_DECK", True),
        check("SPICE_EXECUTION", None, reason="not requested"),
        check("SPICE_MEASUREMENTS", None, reason="not requested"),
    ]
    decision = decide("simulation", "internal", required, rows, hashes)
    return {
        **decision,
        "ok": decision["passed"],
        "generation": "PASS",
        "execution": "UNMEASURED",
        "performance": "UNMEASURED",
        "title": title,
        "focus_net": focus_net,
        "stim_net": stim_target,
        "elements_exported": len(elems),
        "component_table": component_table,
        "unmodeled_parts": unmodeled_parts,
        "skipped_dnp": skipped_dnp,
        "invalid_elements": [],
        "nets_referenced": sorted(referenced_nets),
        "rails_synthesized": rails_synthesized,
        "models_included": sorted(used_models),
        "model_metadata": model_metadata,
        "written_cir": written_path,
        "ngspice": sim_result,
        "deck_text": deck_text,
    }
