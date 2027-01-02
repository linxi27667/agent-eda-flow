"""Wave 8.0 Optional Circuit Simulation & Electrical Audit Engine (`sim_suite.py`).

Pure-Python (stdlib-only) electrical subcircuit discovery, analytical physics audit,
controlled real `ngspice` execution (`.op` / `.tran` / `.ac`), and zero-CDN offline
interactive SVG waveform HTML reporting for `.eprj3`, `.epro2`, and `.enet` designs.

Anti-fabrication contract:
  - Analytical DC/RC/LED/power/thermal/PCB-timing metrics are computed deterministically.
  - Real SPICE waveforms (`tran_points`, `ac_points`, `measured_fc_hz`, `measured_t63_s`)
    are ONLY populated from real `ngspice` batch execution output.
  - When `ngspice` is unavailable or `mode == "analytical"`, SPICE simulation status is
    honestly marked `"UNMEASURED"` with empty waveform lists (never fabricated curves).
"""

from __future__ import annotations

import html
import json
import math
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any
from uuid import uuid4

from .. import spice_gen, spice_verify
from ..eprj3_parser import (
    ParsedPcb,
    extract_enet_from_project,
    load_project_docs,
    parse_pcb_from_docs,
)
from ..physics_solver import (
    FIXED_LDO_VOUT_TABLE,
    GND_NETS,
    infer_rail_voltage,
    solve_schematic_physics,
)
from ..spice_gen import (
    APPROVED_MODEL_REGISTRY,
    SCHOTTKY_RE,
    _fmt_freq,
    _fmt_spice_val,
    _spice_node,
    parse_strict_spice_value,
)
from ..spice_verify import (
    CONVERGENCE_ERROR_RE,
    check_deck_safety,
    detect_ngspice_version,
    find_ngspice,
    parse_wrdata,
)

SIM_SUITE_SCHEMA = "agent-eda-flow/sim-suite/v1"
SUPPORTED_ANALYSES = ["op", "tran", "ac", "analytical_dc_rc_power_thermal"]

_ORIG_WHICH = shutil.which

PACKAGE_WATTAGE_W: dict[str, float] = {
    "0201": 0.05,
    "0402": 0.063,
    "0603": 0.10,
    "0805": 0.125,
    "1206": 0.25,
    "1210": 0.50,
    "2010": 0.75,
    "2512": 1.00,
}
DEFAULT_RESISTOR_WATTAGE_W = 0.10

_PKG_CODE_RE = re.compile(r"(?:^|[^0-9])(0201|0402|0603|0805|1206|1210|2010|2512)(?:$|[^0-9])")
_LED_VALUE_COLORS = {"RED", "GREEN", "BLUE", "YELLOW", "WHITE", "AMBER", "ORANGE", "LED", "PWR", "STAT"}
_LDO_MPN_RE = re.compile(
    r"(AMS1117|LM1117|LD1117|TLV1117|ME6211|ME6217|RT9013|TPS7A[0-9A-Z]*|XC6206|HT7333|LP5907)",
    re.IGNORECASE,
)
_SOT223_LDO_RE = re.compile(r"(AMS1117|LM1117|LD1117|TLV1117)", re.IGNORECASE)

# Calibrated indicator-LED SPICE diode model (Vf ~ 2.0V at 10 mA, zero external .include/.lib).
LED_MODEL_CARD = ".model D_LED D(Is=1e-18 Rs=2.0 N=2.1 Cjo=15p Bv=5 Ibv=10u)"

# FR4 typical propagation delay (ps/inch): outer microstrip ~152 ps/in, inner stripline ~170 ps/in.
FR4_MICROSTRIP_PS_PER_INCH = 152.0
FR4_STRIPLINE_PS_PER_INCH = 170.0
MIL_PER_INCH = 1000.0
MIL_PER_MM = 39.37007874015748

_DIFF_PAIR_PATTERNS: list[tuple[re.Pattern[str], str, str]] = [
    (re.compile(r"^(.+?)_P$", re.IGNORECASE), "_P", "_N"),
    (re.compile(r"^(.+?)_DP$", re.IGNORECASE), "_DP", "_DM"),
    (re.compile(r"^(.+?)_TXP$", re.IGNORECASE), "_TXP", "_TXN"),
    (re.compile(r"^(.+?)_RXP$", re.IGNORECASE), "_RXP", "_RXN"),
    (re.compile(r"^(.+?)\+$"), "+", "-"),
    (re.compile(r"^(.+?)_D\+$", re.IGNORECASE), "_D+", "_D-"),
    (re.compile(r"^(.+?CAN\d*[_-]?)H$", re.IGNORECASE), "H", "L"),
    (re.compile(r"^(.+?RS485[_-]?)A$", re.IGNORECASE), "A", "B"),
]


# ---------------------------------------------------------------------------
# 1. Real ngspice Discovery & Doctor
# ---------------------------------------------------------------------------


def _upgrade_to_console_ngspice(binary: str | None) -> str | None:
    """On Windows, ALWAYS prefer sibling `ngspice_con.exe` over GUI `ngspice.exe`."""
    if not binary:
        return None
    if os.name == "nt":
        p = Path(binary)
        if p.name.lower() == "ngspice.exe":
            con = p.with_name("ngspice_con.exe")
            if con.is_file():
                return str(con.resolve())
    return binary


def _is_win_gui_ngspice(binary: str | None) -> bool:
    return bool(binary) and os.name == "nt" and Path(str(binary)).name.lower() == "ngspice.exe"


def find_sim_ngspice(explicit_bin: str | Path | None = None) -> str | None:
    """Locate `ngspice` executable (preferring `ngspice_con.exe` on Windows, respecting test monkeypatches)."""
    if explicit_bin is not None:
        return _upgrade_to_console_ngspice(find_ngspice(explicit_bin))

    found = _upgrade_to_console_ngspice(find_ngspice(None))
    if found:
        return found

    # Respect unit-test `shutil.which` monkeypatches on either `shutil` or `spice_gen.shutil`.
    which_unpatched = shutil.which is _ORIG_WHICH and spice_gen.shutil.which is spice_verify._ORIG_WHICH
    if which_unpatched and os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "")
        candidates = [
            Path(local_app) / "Programs" / "ngspice" / "bin" / "ngspice_con.exe",
            Path(r"C:\Spice64\bin\ngspice_con.exe"),
            Path(local_app) / "Programs" / "ngspice" / "bin" / "ngspice.exe",
            Path(r"C:\Spice64\bin\ngspice.exe"),
        ]
        for cand in candidates:
            if cand.is_file():
                return str(cand.resolve())
    return None


def _safe_detect_version(binary: str | None) -> str | None:
    if not binary:
        return None
    # Never invoke GUI `ngspice.exe -v` on Windows because it pops up a blocking GUI window.
    if _is_win_gui_ngspice(binary):
        return "ngspice-gui"
    return detect_ngspice_version(binary)


def doctor_sim(ngspice_bin: str | Path | None = None) -> dict[str, Any]:
    """Inspect host `ngspice` readiness and supported simulation analyses."""
    binary = find_sim_ngspice(ngspice_bin)
    version = _safe_detect_version(binary) if binary else None
    return {
        "available": bool(binary),
        "binary": binary,
        "version": version,
        "supported_analyses": list(SUPPORTED_ANALYSES),
        "install_hint": (
            "Install ngspice console build (Windows: extract portable ngspice so "
            "%LOCALAPPDATA%\\Programs\\ngspice\\bin\\ngspice_con.exe exists; "
            "macOS: brew install ngspice; Linux: apt install ngspice) or set AGENT_EDA_NGSPICE."
        ),
    }


# ---------------------------------------------------------------------------
# 2. Netlist Loading, Component Parsing & Subcircuit Discovery
# ---------------------------------------------------------------------------


def _is_gnd(net: str) -> bool:
    return bool(net) and net.strip().upper() in GND_NETS


def _infer_resistor_rating(props: dict[str, Any]) -> tuple[str, float]:
    fp = str(props.get("FootprintName") or props.get("Footprint") or "")
    mpn = str(props.get("Manufacturer Part") or "")
    val = str(props.get("Value") or "")
    for field in (fp, mpn, val):
        m = _PKG_CODE_RE.search(field)
        if m:
            code = m.group(1)
            return code, PACKAGE_WATTAGE_W.get(code, DEFAULT_RESISTOR_WATTAGE_W)
    return "default", DEFAULT_RESISTOR_WATTAGE_W


def _classify_diode(des: str, val_raw: str, mpn: str, footprint: str) -> tuple[str, float, str, str]:
    """Return `(diode_kind, nominal_vf_v, model_name, model_card)`."""
    tag = f"{val_raw} {mpn} {footprint}"
    du = des.upper()
    val_u = val_raw.strip().upper()
    is_led = (
        du.startswith(("LED", "DS"))
        or "LED" in footprint.upper()
        or "LED" in mpn.upper()
        or "LED" in val_u
        or val_u in _LED_VALUE_COLORS
        or mpn.upper().startswith("KT-")
    )
    if is_led:
        return "led", 2.0, "D_LED", LED_MODEL_CARD
    if SCHOTTKY_RE.search(tag) or "SCHOTTKY" in tag.upper():
        return "schottky", 0.35, "D_SCHOTTKY", APPROVED_MODEL_REGISTRY["D_SCHOTTKY"]["card"]
    return "si_diode", 0.70, "D_GEN", APPROVED_MODEL_REGISTRY["D_GEN"]["card"]


def _load_project_inputs(project_path: str | Path) -> tuple[dict[str, Any], ParsedPcb | None]:
    p = Path(project_path)
    if not p.exists():
        raise FileNotFoundError(f"Simulation target path not found: {project_path}")

    if p.is_file() and p.suffix.lower() in {".enet", ".json"}:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict) or not isinstance(data.get("components"), dict):
            raise ValueError(f"File '{p}' is not a valid .enet JSON with a 'components' object.")
        return data, None

    enet = extract_enet_from_project(p)
    pcb: ParsedPcb | None = None
    try:
        docs = load_project_docs(p)
        pcb = parse_pcb_from_docs(docs)
    except (ValueError, FileNotFoundError):
        pcb = None
    return enet, pcb


def _collect_rail_voltages(enet: dict[str, Any]) -> dict[str, float]:
    rails: dict[str, float] = {}
    try:
        phys = solve_schematic_physics(enet)
        for net, v in (phys.get("propagated_rail_voltages") or {}).items():
            if isinstance(v, (int, float)) and math.isfinite(float(v)) and abs(float(v)) > 0.0:
                rails[net] = float(v)
    except Exception:
        pass

    for comp in (enet.get("components") or {}).values():
        for pinfo in (comp.get("pinInfoMap") or {}).values():
            net = str((pinfo or {}).get("net") or "").strip()
            if not net or _is_gnd(net) or net in rails:
                continue
            rv = infer_rail_voltage(net)
            if rv is not None and abs(rv) > 0.0:
                rails[net] = float(rv)
    return rails


def _extract_circuit_entities(
    enet: dict[str, Any],
    rail_voltages: dict[str, float],
) -> dict[str, Any]:
    """Parse active BOM R/C/L/D/LED/IC entities and net connectivity from `.enet`."""
    comps = enet.get("components") or {}
    resistors: dict[str, dict[str, Any]] = {}
    capacitors: dict[str, dict[str, Any]] = {}
    inductors: dict[str, dict[str, Any]] = {}
    diodes: dict[str, dict[str, Any]] = {}
    ics: dict[str, dict[str, Any]] = {}
    net_to_parts: dict[str, list[tuple[str, str, str]]] = {}
    net_ic_vcc: dict[str, float] = {}
    crystal_nets: set[str] = set()
    power_connector_nets: set[str] = set()

    for _cid, comp in sorted(comps.items()):
        props = comp.get("props") or {}
        des = str(props.get("Designator") or "").strip()
        if not des:
            continue
        add_bom = str(props.get("Add into BOM") or "yes").strip().lower() not in {"no", "false", "0"}
        if not add_bom:
            continue

        val_raw = str(props.get("Value") or "").strip()
        mpn = str(props.get("Manufacturer Part") or "").strip()
        fp = str(props.get("FootprintName") or props.get("Footprint") or "").strip()
        pin_map = comp.get("pinInfoMap") or {}

        pins: list[tuple[str, str, str]] = []
        for pno, pinfo in sorted(pin_map.items(), key=lambda kv: str(kv[0])):
            pnet = str((pinfo or {}).get("net") or "").strip()
            pname = str((pinfo or {}).get("name") or pno).strip()
            if pnet and pnet.upper() != "NC":
                pins.append((str(pno), pname, pnet))
                net_to_parts.setdefault(pnet, []).append((des, str(pno), pname))

        du = des.upper()
        if du.startswith("X") and not re.search(r"CONN|HDR|JST|WAFER", f"{mpn} {val_raw} {fp}", re.IGNORECASE):
            for _, _, pnet in pins:
                if not _is_gnd(pnet):
                    crystal_nets.add(pnet)
            continue

        if re.match(r"^(J|CN|P|USB)\d*$", du):
            for _, _, pnet in pins:
                if pnet in rail_voltages:
                    power_connector_nets.add(pnet)

        if re.match(r"^R\d+$", du) and len(pins) == 2:
            n1, n2 = pins[0][2], pins[1][2]
            if n1 == n2:
                continue
            raw_src = val_raw or mpn
            rv, err = parse_strict_spice_value(raw_src, "R")
            if rv is not None and err is None and rv > 0.0:
                pkg, rated_w = _infer_resistor_rating(props)
                resistors[des] = {
                    "des": des,
                    "val": rv,
                    "raw": raw_src,
                    "nets": (n1, n2),
                    "pkg": pkg,
                    "rated_w": rated_w,
                }
        elif re.match(r"^C\d+$", du) and len(pins) == 2:
            n1, n2 = pins[0][2], pins[1][2]
            if n1 == n2:
                continue
            raw_src = val_raw or mpn
            cv, err = parse_strict_spice_value(raw_src, "C")
            if cv is not None and err is None and cv > 0.0:
                capacitors[des] = {
                    "des": des,
                    "val": cv,
                    "raw": raw_src,
                    "nets": (n1, n2),
                    "fp": fp,
                }
        elif re.match(r"^L\d+$", du) and len(pins) == 2:
            n1, n2 = pins[0][2], pins[1][2]
            if n1 == n2:
                continue
            raw_src = val_raw or mpn
            lv, err = parse_strict_spice_value(raw_src, "L")
            if lv is not None and err is None and lv > 0.0:
                inductors[des] = {
                    "des": des,
                    "val": lv,
                    "raw": raw_src,
                    "nets": (n1, n2),
                }
        elif re.match(r"^(D|LED|DS)\d+$", du) and len(pins) == 2:
            n1, n2 = pins[0][2], pins[1][2]
            if n1 == n2:
                continue
            p1_name = pins[0][1].upper()
            p2_name = pins[1][1].upper()
            anode, cathode = n1, n2
            if p1_name in {"K", "C", "CATHODE", "-"} or p2_name in {"A", "ANODE", "+"}:
                anode, cathode = n2, n1
            dkind, vf_v, model_name, model_card = _classify_diode(des, val_raw, mpn, fp)
            diodes[des] = {
                "des": des,
                "anode": anode,
                "cathode": cathode,
                "kind": dkind,
                "vf_v": vf_v,
                "model_name": model_name,
                "model_card": model_card,
                "raw": val_raw or mpn or dkind.upper(),
                "fp": fp,
            }
        elif re.match(r"^(U|IC)\d+$", du):
            ic_rails = [rail_voltages[pn] for _, _, pn in pins if pn in rail_voltages and rail_voltages[pn] > 0.0]
            vcc = max(ic_rails) if ic_rails else None
            ics[des] = {
                "des": des,
                "mpn": mpn or val_raw,
                "value": val_raw,
                "fp": fp,
                "pins": pins,
                "vcc": vcc,
            }
            if vcc is not None:
                for _, _, pn in pins:
                    if not _is_gnd(pn) and pn not in rail_voltages:
                        net_ic_vcc[pn] = max(vcc, net_ic_vcc.get(pn, 0.0))

    return {
        "resistors": resistors,
        "capacitors": capacitors,
        "inductors": inductors,
        "diodes": diodes,
        "ics": ics,
        "net_to_parts": net_to_parts,
        "net_ic_vcc": net_ic_vcc,
        "crystal_nets": crystal_nets,
        "power_connector_nets": power_connector_nets,
    }


def _wattage_finding(
    block_id: str,
    des: str,
    pkg: str,
    power_w: float,
    rated_w: float,
) -> dict[str, Any] | None:
    util = power_w / rated_w if rated_w > 0 else 0.0
    if power_w > 0.8 * rated_w:
        return {
            "severity": "ERROR",
            "code": "RESISTOR_OVER_WATTAGE",
            "block_id": block_id,
            "item": des,
            "message": (
                f"{des} ({pkg}, rated {rated_w * 1e3:.0f} mW) dissipates "
                f"{power_w * 1e3:.2f} mW ({util * 100:.1f}% of rating, >80% safe limit)."
            ),
        }
    if power_w > 0.5 * rated_w:
        return {
            "severity": "WARNING",
            "code": "RESISTOR_HIGH_POWER_DERATING",
            "block_id": block_id,
            "item": des,
            "message": (
                f"{des} ({pkg}, rated {rated_w * 1e3:.0f} mW) dissipates "
                f"{power_w * 1e3:.2f} mW ({util * 100:.1f}% of rating, >50% derating threshold)."
            ),
        }
    return None


def _safe_spice_id(des: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", des.strip()) or "X"


def _build_divider_deck(
    *,
    title: str,
    src_net: str,
    mid_net: str,
    v_rail: float,
    r_top: dict[str, Any],
    r_bot: dict[str, Any],
    shunt_caps: list[dict[str, Any]],
    tau_s: float | None,
    fc_hz: float | None,
) -> str:
    snode = _spice_node(src_net)
    mnode = _spice_node(mid_net)
    lines = [
        f"* {title} - agent-eda-flow sim_suite",
        ".options rshunt=1e12 reltol=1e-4",
        f"VIN {snode} 0 DC {v_rail:g} AC 1.0",
        f"R_{_safe_spice_id(r_top['des'])} {snode} {mnode} {_fmt_spice_val(r_top['val'])} ; {r_top['raw']}",
        f"R_{_safe_spice_id(r_bot['des'])} {mnode} 0 {_fmt_spice_val(r_bot['val'])} ; {r_bot['raw']}",
    ]
    for cap in shunt_caps:
        lines.append(f"C_{_safe_spice_id(cap['des'])} {mnode} 0 {_fmt_spice_val(cap['val'])} ; {cap['raw']}")
    lines.append(".op")
    t_stop = 5.0 * tau_s if tau_s and tau_s > 0 else 1e-3
    t_step = t_stop / 100.0
    lines.append(f".tran {t_step:.4g} {t_stop:.4g}")
    if fc_hz and fc_hz > 0:
        lines.append(f".ac dec 30 {_fmt_freq(max(1e-4, fc_hz / 100.0))} {_fmt_freq(fc_hz * 100.0)}")
    lines.append(".end")
    return "\n".join(lines) + "\n"


def _build_rc_deck(
    *,
    title: str,
    src_net: str,
    out_net: str,
    v_stim: float,
    series_part: dict[str, Any],
    series_kind: str,
    shunt_caps: list[dict[str, Any]],
    tau_s: float,
    fc_hz: float,
) -> str:
    snode = _spice_node(src_net)
    onode = _spice_node(out_net)
    sid = _safe_spice_id(series_part["des"])
    lines = [
        f"* {title} - agent-eda-flow sim_suite",
        ".options rshunt=1e12 reltol=1e-4",
        f"VIN {snode} 0 DC {v_stim:g} AC 1.0",
    ]
    if series_kind == "R":
        lines.append(f"R_{sid} {snode} {onode} {_fmt_spice_val(series_part['val'])} ; {series_part['raw']}")
    else:
        mid = f"N_L_{sid}"
        lines.append(f"R_DCR_{sid} {snode} {mid} 0.1 ; inductor DCR")
        lines.append(f"L_{sid} {mid} {onode} {_fmt_spice_val(series_part['val'])} ; {series_part['raw']}")
    for cap in shunt_caps:
        lines.append(f"C_{_safe_spice_id(cap['des'])} {onode} 0 {_fmt_spice_val(cap['val'])} ; {cap['raw']}")
    t_stop = max(1e-9, 5.0 * tau_s)
    t_step = t_stop / 100.0
    lines.extend(
        [
            ".op",
            f".tran {t_step:.4g} {t_stop:.4g}",
            f".ac dec 30 {_fmt_freq(max(1e-4, fc_hz / 100.0))} {_fmt_freq(fc_hz * 100.0)}",
            ".end",
        ]
    )
    return "\n".join(lines) + "\n"


def _build_diode_deck(
    *,
    title: str,
    src_net: str,
    mid_net: str,
    v_drive: float,
    resistor: dict[str, Any],
    diode: dict[str, Any],
    order: str,
) -> str:
    snode = _spice_node(src_net)
    mnode = _spice_node(mid_net)
    rid = _safe_spice_id(resistor["des"])
    did = _safe_spice_id(diode["des"])
    lines = [
        f"* {title} - agent-eda-flow sim_suite",
        ".options rshunt=1e12 reltol=1e-4",
        f"VIN {snode} 0 DC {v_drive:g}",
    ]
    if order == "R_THEN_D":
        lines.append(f"R_{rid} {snode} {mnode} {_fmt_spice_val(resistor['val'])} ; {resistor['raw']}")
        lines.append(f"D_{did} {mnode} 0 {diode['model_name']} ; {diode['raw']}")
    else:
        lines.append(f"D_{did} {snode} {mnode} {diode['model_name']} ; {diode['raw']}")
        lines.append(f"R_{rid} {mnode} 0 {_fmt_spice_val(resistor['val'])} ; {resistor['raw']}")
    lines.extend([diode["model_card"], ".op", ".end"])
    return "\n".join(lines) + "\n"


def _discover_pcb_timing_block(pcb: ParsedPcb) -> dict[str, Any] | None:
    if not pcb or not pcb.tracks:
        return None
    net_len_mil: dict[str, float] = {}
    net_delay_ps: dict[str, float] = {}
    net_layers: dict[str, set[int]] = {}
    for tr in pcb.tracks:
        net = (tr.net or "").strip()
        if not net or _is_gnd(net):
            continue
        seg_mil = math.hypot(tr.x2 - tr.x1, tr.y2 - tr.y1)
        if seg_mil <= 0.0:
            continue
        ps_per_in = FR4_MICROSTRIP_PS_PER_INCH if tr.layer_id in {1, 2} else FR4_STRIPLINE_PS_PER_INCH
        net_len_mil[net] = net_len_mil.get(net, 0.0) + seg_mil
        net_delay_ps[net] = net_delay_ps.get(net, 0.0) + (seg_mil / MIL_PER_INCH) * ps_per_in
        net_layers.setdefault(net, set()).add(int(tr.layer_id))

    if not net_len_mil:
        return None

    sorted_nets = sorted(net_len_mil.items(), key=lambda kv: (-kv[1], kv[0]))
    max_net, max_mil = sorted_nets[0]
    max_delay_ps = net_delay_ps[max_net]

    # Differential pair intra-pair skew detection
    routed_set = set(net_len_mil)
    diff_pairs: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()
    findings: list[dict[str, Any]] = []

    for net in sorted(routed_set):
        for pat, _pos_sfx, neg_sfx in _DIFF_PAIR_PATTERNS:
            m = pat.match(net)
            if not m:
                continue
            cand_n = f"{m.group(1)}{neg_sfx}"
            if cand_n in routed_set and cand_n != net:
                key = (min(net, cand_n), max(net, cand_n))
                if key in seen_pairs:
                    continue
                seen_pairs.add(key)
                skew_ps = abs(net_delay_ps[net] - net_delay_ps[cand_n])
                delta_mm = abs(net_len_mil[net] - net_len_mil[cand_n]) / MIL_PER_MM
                pair_info = {
                    "pos_net": net,
                    "neg_net": cand_n,
                    "pos_len_mm": round(net_len_mil[net] / MIL_PER_MM, 3),
                    "neg_len_mm": round(net_len_mil[cand_n] / MIL_PER_MM, 3),
                    "delta_mm": round(delta_mm, 3),
                    "pos_delay_ps": round(net_delay_ps[net], 2),
                    "neg_delay_ps": round(net_delay_ps[cand_n], 2),
                    "skew_ps": round(skew_ps, 2),
                }
                diff_pairs.append(pair_info)
                if skew_ps > 50.0:
                    findings.append(
                        {
                            "severity": "WARNING",
                            "code": "DIFF_PAIR_SKEW_HIGH",
                            "block_id": "pcb_timing_1",
                            "item": f"{net}/{cand_n}",
                            "message": (
                                f"Differential pair {net}/{cand_n} intra-pair skew is {skew_ps:.1f} ps "
                                f"(ΔL={delta_mm:.2f} mm, >50 ps high-speed guideline)."
                            ),
                        }
                    )
                break

    top_traces = [
        {
            "net": n,
            "length_mil": round(ln, 2),
            "length_mm": round(ln / MIL_PER_MM, 3),
            "length_in": round(ln / MIL_PER_INCH, 4),
            "delay_ps": round(net_delay_ps[n], 2),
            "layers": sorted(net_layers.get(n, ())),
        }
        for n, ln in sorted_nets[:8]
    ]

    return {
        "id": "pcb_timing_1",
        "type": "pcb_timing_estimate",
        "title": "PCB Trace Propagation Delay & Skew",
        "primary_net": max_net,
        "nets": sorted(routed_set),
        "components": [],
        "spice_applicable": False,
        "spice_deck": None,
        "analytical": {
            "routed_signal_nets": len(net_len_mil),
            "total_tracks": len(pcb.tracks),
            "max_trace_net": max_net,
            "max_trace_len_mil": round(max_mil, 2),
            "max_trace_len_mm": round(max_mil / MIL_PER_MM, 3),
            "max_trace_len_in": round(max_mil / MIL_PER_INCH, 4),
            "max_delay_ps": round(max_delay_ps, 2),
            "fr4_microstrip_ps_per_in": FR4_MICROSTRIP_PS_PER_INCH,
            "fr4_stripline_ps_per_in": FR4_STRIPLINE_PS_PER_INCH,
            "diff_pairs": diff_pairs,
            "top_traces": top_traces,
        },
        "spice": {"status": "NOT_APPLICABLE", "executed": False, "tran_points": [], "ac_points": []},
        "findings": findings,
    }


def discover_simulatable_blocks(
    enet_or_path: dict[str, Any] | str | Path,
    *,
    pcb: ParsedPcb | None = None,
    focus_net: str | None = None,
    max_blocks: int = 8,
) -> list[dict[str, Any]]:
    """Automatically discover simulatable & auditable electrical blocks from `.eprj3`/`.epro2`/`.enet`."""
    if isinstance(enet_or_path, (str, Path)):
        enet, loaded_pcb = _load_project_inputs(enet_or_path)
        if pcb is None:
            pcb = loaded_pcb
    else:
        enet = enet_or_path

    rail_voltages = _collect_rail_voltages(enet)
    ent = _extract_circuit_entities(enet, rail_voltages)
    resistors: dict[str, dict[str, Any]] = ent["resistors"]
    capacitors: dict[str, dict[str, Any]] = ent["capacitors"]
    inductors: dict[str, dict[str, Any]] = ent["inductors"]
    diodes: dict[str, dict[str, Any]] = ent["diodes"]
    ics: dict[str, dict[str, Any]] = ent["ics"]
    net_ic_vcc: dict[str, float] = ent["net_ic_vcc"]
    crystal_nets: set[str] = ent["crystal_nets"]
    power_connector_nets: set[str] = ent["power_connector_nets"]

    # Index shunt capacitors (net <-> GND)
    shunt_caps_by_net: dict[str, list[dict[str, Any]]] = {}
    for cap in capacitors.values():
        n1, n2 = cap["nets"]
        if _is_gnd(n1) and not _is_gnd(n2):
            shunt_caps_by_net.setdefault(n2, []).append(cap)
        elif _is_gnd(n2) and not _is_gnd(n1):
            shunt_caps_by_net.setdefault(n1, []).append(cap)

    # Index resistors touching each net
    res_by_net: dict[str, list[tuple[dict[str, Any], str]]] = {}
    for r in resistors.values():
        n1, n2 = r["nets"]
        res_by_net.setdefault(n1, []).append((r, n2))
        res_by_net.setdefault(n2, []).append((r, n1))

    spice_blocks: list[dict[str, Any]] = []
    summary_blocks: list[dict[str, Any]] = []
    claimed_divider_nets: set[str] = set()
    claimed_resistors_in_diode: set[str] = set()

    # --- Type A: Voltage Dividers / Feedback Networks ---
    div_idx = 0
    for mid_net in sorted(res_by_net):
        if _is_gnd(mid_net) or infer_rail_voltage(mid_net) not in (None, 0.0):
            continue
        conn = res_by_net[mid_net]
        r_bots = [r for r, other in conn if _is_gnd(other)]
        r_tops = [
            (r, other, rail_voltages[other])
            for r, other in conn
            if other in rail_voltages and rail_voltages[other] > 0.0
        ]
        if not r_bots or not r_tops:
            continue
        r_top, src_rail, v_rail = sorted(r_tops, key=lambda x: (-x[2], x[0]["des"]))[0]
        r_bot = sorted(r_bots, key=lambda r: r["des"])[0]
        div_idx += 1
        bid = f"divider_{div_idx}_{_spice_node(mid_net)}"
        claimed_divider_nets.add(mid_net)

        r_top_val = r_top["val"]
        r_bot_val = r_bot["val"]
        v_mid = v_rail * r_bot_val / (r_top_val + r_bot_val)
        i_div = v_rail / (r_top_val + r_bot_val)
        p_top_w = (i_div ** 2) * r_top_val
        p_bot_w = (i_div ** 2) * r_bot_val

        shunt_caps = sorted(shunt_caps_by_net.get(mid_net, []), key=lambda c: c["des"])
        c_shunt_f = sum(c["val"] for c in shunt_caps) if shunt_caps else 0.0
        r_th = (r_top_val * r_bot_val) / (r_top_val + r_bot_val)
        tau_s = (r_th * c_shunt_f) if c_shunt_f > 0 else None
        fc_hz = (1.0 / (2.0 * math.pi * r_th * c_shunt_f)) if c_shunt_f > 0 else None

        findings: list[dict[str, Any]] = []
        for r_item, p_w in ((r_top, p_top_w), (r_bot, p_bot_w)):
            f_row = _wattage_finding(bid, r_item["des"], r_item["pkg"], p_w, r_item["rated_w"])
            if f_row:
                findings.append(f_row)

        title = f"Voltage Divider ({r_top['des']}/{r_bot['des']} -> {mid_net})"
        deck = _build_divider_deck(
            title=title,
            src_net=src_rail,
            mid_net=mid_net,
            v_rail=v_rail,
            r_top=r_top,
            r_bot=r_bot,
            shunt_caps=shunt_caps,
            tau_s=tau_s,
            fc_hz=fc_hz,
        )
        analyses = ["op", "tran", "ac"] if c_shunt_f > 0 else ["op", "tran"]
        spice_blocks.append(
            {
                "id": bid,
                "type": "voltage_divider",
                "title": title,
                "primary_net": mid_net,
                "nets": sorted({src_rail, mid_net, "GND"}),
                "components": [r_top["des"], r_bot["des"], *[c["des"] for c in shunt_caps]],
                "spice_applicable": True,
                "spice_deck": deck,
                "_spice_cfg": {
                    "analyses": analyses,
                    "src_node": _spice_node(src_rail),
                    "out_node": _spice_node(mid_net),
                    "v_stim": v_rail,
                    "tau_s": tau_s,
                    "fc_hz": fc_hz,
                    "expected_dc_v": v_mid,
                },
                "analytical": {
                    "source_rail": src_rail,
                    "v_rail_v": round(v_rail, 4),
                    "mid_net": mid_net,
                    "r_top": r_top["des"],
                    "r_top_ohm": r_top_val,
                    "r_top_pkg": r_top["pkg"],
                    "r_top_rated_w": r_top["rated_w"],
                    "r_bot": r_bot["des"],
                    "r_bot_ohm": r_bot_val,
                    "r_bot_pkg": r_bot["pkg"],
                    "r_bot_rated_w": r_bot["rated_w"],
                    "v_mid_v": round(v_mid, 6),
                    "i_div_a": round(i_div, 9),
                    "i_div_ma": round(i_div * 1e3, 4),
                    "p_top_w": round(p_top_w, 6),
                    "p_top_mw": round(p_top_w * 1e3, 3),
                    "p_top_util_pct": round(100.0 * p_top_w / r_top["rated_w"], 1),
                    "p_bot_w": round(p_bot_w, 6),
                    "p_bot_mw": round(p_bot_w * 1e3, 3),
                    "p_bot_util_pct": round(100.0 * p_bot_w / r_bot["rated_w"], 1),
                    "shunt_caps": [c["des"] for c in shunt_caps],
                    "c_shunt_f": c_shunt_f if c_shunt_f > 0 else None,
                    "r_th_ohm": round(r_th, 4),
                    "tau_s": round(tau_s, 9) if tau_s is not None else None,
                    "fc_hz": round(fc_hz, 4) if fc_hz is not None else None,
                    "rise_time_10_90_s": round(2.2 * tau_s, 9) if tau_s is not None else None,
                },
                "spice": {"status": "UNMEASURED", "executed": False, "tran_points": [], "ac_points": []},
                "findings": findings,
            }
        )

    # --- Type B: RC / LC Low-Pass, Reset, Debounce & Timing Filters ---
    rc_idx = 0
    board_logic_v = (
        3.3
        if any(math.isclose(v, 3.3, abs_tol=0.15) for v in rail_voltages.values())
        else (5.0 if any(math.isclose(v, 5.0, abs_tol=0.25) for v in rail_voltages.values()) else 3.3)
    )
    for node_out in sorted(shunt_caps_by_net):
        if node_out in claimed_divider_nets or node_out in crystal_nets or _is_gnd(node_out):
            continue
        shunt_caps = sorted(shunt_caps_by_net[node_out], key=lambda c: c["des"])
        c_total_f = sum(c["val"] for c in shunt_caps)
        if c_total_f <= 0.0:
            continue

        # Avoid bulk power-rail decoupling false positives unless explicitly series-filtered (not raw connector rail)
        is_raw_rail = node_out in power_connector_nets or infer_rail_voltage(node_out) not in (None, 0.0)

        series_res = [
            (r, other)
            for r, other in res_by_net.get(node_out, [])
            if not _is_gnd(other) and r["val"] >= 1.0
        ]
        series_ind = [
            (ind, ind["nets"][1] if ind["nets"][0] == node_out else ind["nets"][0])
            for ind in inductors.values()
            if node_out in ind["nets"]
            and not _is_gnd(ind["nets"][1] if ind["nets"][0] == node_out else ind["nets"][0])
        ]

        if is_raw_rail and not series_res:
            continue

        if series_res:
            # Prefer a series resistor coming from a known rail or driven source net
            series_res.sort(
                key=lambda item: (
                    0 if item[1] in rail_voltages else (1 if item[1] in net_ic_vcc else 2),
                    item[0]["des"],
                )
            )
            r_part, src_net = series_res[0]
            if is_raw_rail and src_net in power_connector_nets and r_part["val"] < 5.0:
                continue
            rc_idx += 1
            bid = f"rc_filter_{rc_idx}_{_spice_node(node_out)}"
            r_val = r_part["val"]
            tau_s = r_val * c_total_f
            fc_hz = 1.0 / (2.0 * math.pi * tau_s)
            t_rise = 2.2 * tau_s
            v_stim = rail_voltages.get(src_net) or net_ic_vcc.get(src_net) or board_logic_v
            p_peak_w = (v_stim ** 2) / r_val

            findings = []
            if p_peak_w > 10.0 * r_part["rated_w"]:
                findings.append(
                    {
                        "severity": "WARNING",
                        "code": "RC_PEAK_SURGE_POWER",
                        "block_id": bid,
                        "item": r_part["des"],
                        "message": (
                            f"{r_part['des']} ({r_part['pkg']}) peak step surge {p_peak_w * 1e3:.1f} mW "
                            f"exceeds 10x continuous rating ({r_part['rated_w'] * 1e3:.0f} mW)."
                        ),
                    }
                )

            cap_names = "+".join(c["des"] for c in shunt_caps)
            title = f"RC Filter ({r_part['des']} + {cap_names} -> {node_out})"
            deck = _build_rc_deck(
                title=title,
                src_net=src_net,
                out_net=node_out,
                v_stim=v_stim,
                series_part=r_part,
                series_kind="R",
                shunt_caps=shunt_caps,
                tau_s=tau_s,
                fc_hz=fc_hz,
            )
            spice_blocks.append(
                {
                    "id": bid,
                    "type": "rc_filter",
                    "title": title,
                    "primary_net": node_out,
                    "nets": sorted({src_net, node_out, "GND"}),
                    "components": [r_part["des"], *[c["des"] for c in shunt_caps]],
                    "spice_applicable": True,
                    "spice_deck": deck,
                    "_spice_cfg": {
                        "analyses": ["op", "tran", "ac"],
                        "src_node": _spice_node(src_net),
                        "out_node": _spice_node(node_out),
                        "v_stim": v_stim,
                        "tau_s": tau_s,
                        "fc_hz": fc_hz,
                        "expected_dc_v": v_stim,
                    },
                    "analytical": {
                        "topology": "RC_LPF",
                        "source_net": src_net,
                        "output_net": node_out,
                        "v_stim_v": round(v_stim, 4),
                        "resistor": r_part["des"],
                        "r_ohm": r_val,
                        "r_pkg": r_part["pkg"],
                        "r_rated_w": r_part["rated_w"],
                        "capacitors": [c["des"] for c in shunt_caps],
                        "c_f": c_total_f,
                        "tau_s": round(tau_s, 12),
                        "tau_us": round(tau_s * 1e6, 4),
                        "fc_hz": round(fc_hz, 4),
                        "rise_time_10_90_s": round(t_rise, 12),
                        "rise_time_10_90_us": round(t_rise * 1e6, 4),
                        "p_peak_surge_w": round(p_peak_w, 6),
                        "p_peak_surge_mw": round(p_peak_w * 1e3, 3),
                    },
                    "spice": {"status": "UNMEASURED", "executed": False, "tran_points": [], "ac_points": []},
                    "findings": findings,
                }
            )
        elif series_ind and not is_raw_rail:
            l_part, src_net = sorted(series_ind, key=lambda x: x[0]["des"])[0]
            rc_idx += 1
            bid = f"lc_filter_{rc_idx}_{_spice_node(node_out)}"
            l_val = l_part["val"]
            fc_hz = 1.0 / (2.0 * math.pi * math.sqrt(l_val * c_total_f))
            tau_s = 1.0 / (2.0 * math.pi * fc_hz)
            v_stim = rail_voltages.get(src_net) or net_ic_vcc.get(src_net) or board_logic_v
            cap_names = "+".join(c["des"] for c in shunt_caps)
            title = f"LC Filter ({l_part['des']} + {cap_names} -> {node_out})"
            deck = _build_rc_deck(
                title=title,
                src_net=src_net,
                out_net=node_out,
                v_stim=v_stim,
                series_part=l_part,
                series_kind="L",
                shunt_caps=shunt_caps,
                tau_s=tau_s,
                fc_hz=fc_hz,
            )
            spice_blocks.append(
                {
                    "id": bid,
                    "type": "rc_filter",
                    "title": title,
                    "primary_net": node_out,
                    "nets": sorted({src_net, node_out, "GND"}),
                    "components": [l_part["des"], *[c["des"] for c in shunt_caps]],
                    "spice_applicable": True,
                    "spice_deck": deck,
                    "_spice_cfg": {
                        "analyses": ["op", "tran", "ac"],
                        "src_node": _spice_node(src_net),
                        "out_node": _spice_node(node_out),
                        "v_stim": v_stim,
                        "tau_s": tau_s,
                        "fc_hz": fc_hz,
                        "expected_dc_v": v_stim,
                    },
                    "analytical": {
                        "topology": "LC_LPF",
                        "source_net": src_net,
                        "output_net": node_out,
                        "v_stim_v": round(v_stim, 4),
                        "inductor": l_part["des"],
                        "l_h": l_val,
                        "capacitors": [c["des"] for c in shunt_caps],
                        "c_f": c_total_f,
                        "tau_s": round(tau_s, 12),
                        "tau_us": round(tau_s * 1e6, 4),
                        "fc_hz": round(fc_hz, 4),
                        "rise_time_10_90_s": round(2.2 * tau_s, 12),
                        "rise_time_10_90_us": round(2.2 * tau_s * 1e6, 4),
                    },
                    "spice": {"status": "UNMEASURED", "executed": False, "tran_points": [], "ac_points": []},
                    "findings": [],
                }
            )

    # --- Type C: Series Current-Limiting / LED / Diode Branches ---
    led_idx = 0
    for d_des in sorted(diodes):
        d_info = diodes[d_des]
        anode, cathode = d_info["anode"], d_info["cathode"]
        matched: tuple[str, dict[str, Any], str, str, str, float] | None = None

        # Pattern 1: src_net -> R -> anode (mid) -> D -> cathode (GND or sink)
        if not _is_gnd(anode) and anode not in rail_voltages:
            for r, other in sorted(res_by_net.get(anode, []), key=lambda x: x[0]["des"]):
                if _is_gnd(other) or r["des"] in claimed_resistors_in_diode:
                    continue
                v_drv = rail_voltages.get(other) or net_ic_vcc.get(other)
                if v_drv is None and _is_gnd(cathode):
                    v_drv = board_logic_v
                if v_drv is not None and v_drv > 0.0 and (_is_gnd(cathode) or cathode in net_ic_vcc):
                    matched = ("R_THEN_D", r, other, anode, cathode, v_drv)
                    break

        # Pattern 2: src_net (rail) -> D (anode -> cathode=mid) -> R -> sink (GND or MCU pin)
        if matched is None and not _is_gnd(cathode) and cathode not in rail_voltages:
            v_drv = rail_voltages.get(anode) or net_ic_vcc.get(anode)
            if v_drv is not None and v_drv > 0.0:
                for r, other in sorted(res_by_net.get(cathode, []), key=lambda x: x[0]["des"]):
                    if r["des"] in claimed_resistors_in_diode:
                        continue
                    if _is_gnd(other) or other in net_ic_vcc or other not in rail_voltages:
                        matched = ("D_THEN_R", r, anode, cathode, other, v_drv)
                        break

        if matched is None:
            continue

        order, r_part, src_net, mid_net, sink_net, v_drive = matched
        claimed_resistors_in_diode.add(r_part["des"])
        led_idx += 1
        bid = f"diode_branch_{led_idx}_{_spice_node(d_des)}"

        vf_v = d_info["vf_v"]
        r_val = r_part["val"]
        i_f_a = max(0.0, (v_drive - vf_v) / r_val)
        i_f_ma = i_f_a * 1e3
        p_res_w = (i_f_a ** 2) * r_val
        p_diode_w = i_f_a * vf_v

        findings = []
        if d_info["kind"] == "led" and i_f_ma > 25.0:
            findings.append(
                {
                    "severity": "ERROR",
                    "code": "LED_OVERCURRENT",
                    "block_id": bid,
                    "item": f"{d_des}/{r_part['des']}",
                    "message": (
                        f"LED branch {r_part['des']} ({r_part['raw']}) + {d_des} on {src_net} ({v_drive:g}V) "
                        f"draws {i_f_ma:.2f} mA (>25 mA max safe indicator LED current)."
                    ),
                }
            )
        elif d_info["kind"] == "led" and i_f_ma > 20.0:
            findings.append(
                {
                    "severity": "WARNING",
                    "code": "LED_HIGH_CURRENT",
                    "block_id": bid,
                    "item": f"{d_des}/{r_part['des']}",
                    "message": (
                        f"LED branch {r_part['des']} + {d_des} draws {i_f_ma:.2f} mA (>20 mA nominal rating)."
                    ),
                }
            )

        w_find = _wattage_finding(bid, r_part["des"], r_part["pkg"], p_res_w, r_part["rated_w"])
        if w_find:
            findings.append(w_find)

        label_kind = "LED Branch" if d_info["kind"] == "led" else "Diode Branch"
        title = f"{label_kind} ({r_part['des']} + {d_des} on {src_net})"
        deck = _build_diode_deck(
            title=title,
            src_net=src_net,
            mid_net=mid_net,
            v_drive=v_drive,
            resistor=r_part,
            diode=d_info,
            order=order,
        )
        spice_blocks.append(
            {
                "id": bid,
                "type": "led_or_diode_branch",
                "title": title,
                "primary_net": mid_net,
                "nets": sorted({src_net, mid_net, sink_net}),
                "components": [r_part["des"], d_des],
                "spice_applicable": True,
                "spice_deck": deck,
                "_spice_cfg": {
                    "analyses": ["op"],
                    "src_node": _spice_node(src_net),
                    "out_node": _spice_node(mid_net),
                    "v_stim": v_drive,
                    "tau_s": None,
                    "fc_hz": None,
                    "expected_dc_v": vf_v if order == "R_THEN_D" else max(0.0, v_drive - vf_v),
                    "expected_i_a": i_f_a,
                },
                "analytical": {
                    "diode": d_des,
                    "diode_kind": d_info["kind"],
                    "diode_model": d_info["model_name"],
                    "resistor": r_part["des"],
                    "r_ohm": r_val,
                    "r_pkg": r_part["pkg"],
                    "r_rated_w": r_part["rated_w"],
                    "source_net": src_net,
                    "mid_net": mid_net,
                    "sink_net": sink_net,
                    "topology": order,
                    "v_drive_v": round(v_drive, 4),
                    "v_f_nominal_v": vf_v,
                    "i_f_a": round(i_f_a, 9),
                    "i_f_ma": round(i_f_ma, 3),
                    "p_res_w": round(p_res_w, 6),
                    "p_res_mw": round(p_res_w * 1e3, 3),
                    "p_res_util_pct": round(100.0 * p_res_w / r_part["rated_w"], 1),
                    "p_diode_mw": round(p_diode_w * 1e3, 3),
                },
                "spice": {"status": "UNMEASURED", "executed": False, "tran_points": [], "ac_points": []},
                "findings": findings,
            }
        )

    # --- Type D: Power Rail Decoupling & LDO Thermal / PDN Summary ---
    if rail_voltages:
        rails_table: list[dict[str, Any]] = []
        for rnet, rvolt in sorted(rail_voltages.items(), key=lambda kv: (-abs(kv[1]), kv[0])):
            rcaps = sorted(shunt_caps_by_net.get(rnet, []), key=lambda c: c["des"])
            total_uf = sum(c["val"] for c in rcaps) * 1e6
            rails_table.append(
                {
                    "net": rnet,
                    "voltage_v": round(rvolt, 3),
                    "decoupling_cap_count": len(rcaps),
                    "total_decoupling_uf": round(total_uf, 4),
                    "caps": [f"{c['des']}({c['raw']})" for c in rcaps],
                }
            )

        ldo_estimates: list[dict[str, Any]] = []
        pdn_findings: list[dict[str, Any]] = []
        for u_des, ic in sorted(ics.items()):
            mpn = ic["mpn"]
            if not _LDO_MPN_RE.search(mpn):
                continue
            vin_net, vin_v = "", None
            vout_net, vout_v = "", None
            for _pno, pname, pnet in ic["pins"]:
                if _is_gnd(pnet):
                    continue
                pu = pname.upper()
                pv = rail_voltages.get(pnet)
                if re.search(r"^(V?IN|INPUT|VDD_IN)$", pu) and pv is not None:
                    vin_net, vin_v = pnet, pv
                elif re.search(r"^(V?OUT|OUTPUT)$", pu):
                    vout_net = pnet
                    if pv is not None:
                        vout_v = pv
            if vout_v is None:
                vout_v = next((v for pat, v in FIXED_LDO_VOUT_TABLE if pat.search(mpn)), None)
            if vin_v is None:
                cand_vs = [(rail_voltages[pn], pn) for _, _, pn in ic["pins"] if pn in rail_voltages]
                if cand_vs:
                    vin_v, vin_net = max(cand_vs)
            if vout_v is None:
                cand_vs = [
                    (rail_voltages[pn], pn)
                    for _, _, pn in ic["pins"]
                    if pn in rail_voltages and pn != vin_net
                ]
                if cand_vs:
                    vout_v, vout_net = min(cand_vs)
            if vin_v is not None and vout_v is not None and vin_v > vout_v:
                is_sot223 = bool(_SOT223_LDO_RE.search(mpn))
                i_est_a = 0.25 if is_sot223 else 0.15
                theta_ja = 65.0 if is_sot223 else 200.0
                p_diss_w = (vin_v - vout_v) * i_est_a
                delta_t_c = p_diss_w * theta_ja
                ldo_estimates.append(
                    {
                        "ic": u_des,
                        "mpn": mpn,
                        "vin_net": vin_net,
                        "vin_v": round(vin_v, 3),
                        "vout_net": vout_net,
                        "vout_v": round(vout_v, 3),
                        "i_est_a": i_est_a,
                        "p_diss_w": round(p_diss_w, 4),
                        "theta_ja_c_per_w": theta_ja,
                        "delta_t_est_c": round(delta_t_c, 1),
                    }
                )
                if delta_t_c > 60.0:
                    pdn_findings.append(
                        {
                            "severity": "WARNING",
                            "code": "LDO_THERMAL_RISE_HIGH",
                            "block_id": "power_rail_summary_1",
                            "item": u_des,
                            "message": (
                                f"LDO {u_des} ({mpn}) dropping {vin_v:g}V->{vout_v:g}V at est. {i_est_a * 1e3:.0f} mA "
                                f"dissipates {p_diss_w:.2f} W (est. ΔT≈{delta_t_c:.0f}°C > 60°C)."
                            ),
                        }
                    )

        summary_blocks.append(
            {
                "id": "power_rail_summary_1",
                "type": "power_rail_summary",
                "title": "Power Rail Decoupling & Thermal PDN Summary",
                "primary_net": rails_table[0]["net"],
                "nets": sorted(rail_voltages),
                "components": [ldo["ic"] for ldo in ldo_estimates],
                "spice_applicable": False,
                "spice_deck": None,
                "analytical": {
                    "rail_count": len(rails_table),
                    "total_decoupling_uf": round(sum(r["total_decoupling_uf"] for r in rails_table), 4),
                    "rails": rails_table,
                    "ldo_thermal_estimates": ldo_estimates,
                },
                "spice": {"status": "NOT_APPLICABLE", "executed": False, "tran_points": [], "ac_points": []},
                "findings": pdn_findings,
            }
        )

    # --- Type E: PCB Trace Propagation Delay & Skew ---
    if pcb is not None:
        pcb_block = _discover_pcb_timing_block(pcb)
        if pcb_block is not None:
            summary_blocks.append(pcb_block)

    all_blocks = spice_blocks + summary_blocks

    # Apply focus_net filter if requested
    if focus_net:
        target_low = focus_net.strip().lower()
        filtered = [
            b
            for b in all_blocks
            if b["primary_net"].lower() == target_low
            or any(n.lower() == target_low for n in b.get("nets") or [])
        ]
        all_blocks = filtered

    limit = max(1, int(max_blocks))
    return all_blocks[:limit]


# ---------------------------------------------------------------------------
# 3. Real ngspice Execution & Waveform Extraction
# ---------------------------------------------------------------------------


def _downsample_points(points: list[tuple[Any, ...]], max_pts: int = 160) -> list[tuple[Any, ...]]:
    if len(points) <= max_pts:
        return points
    step = (len(points) - 1) / float(max_pts - 1)
    idxs = sorted({round(i * step) for i in range(max_pts)})
    return [points[i] for i in idxs]


def _measure_t63(tran_points: list[tuple[float, float]], v_target: float) -> float | None:
    if len(tran_points) < 2 or abs(v_target) <= 1e-9:
        return None
    thresh = 0.6321205588285577 * v_target
    sign = 1.0 if v_target > 0 else -1.0
    for i in range(len(tran_points) - 1):
        t0, v0 = tran_points[i]
        t1, v1 = tran_points[i + 1]
        if sign * v0 <= sign * thresh <= sign * v1 and v1 != v0:
            frac = (thresh - v0) / (v1 - v0)
            return t0 + frac * (t1 - t0)
    return None


def _measure_fc_3db(ac_points: list[tuple[float, float, float]]) -> float | None:
    if len(ac_points) < 3:
        return None
    ref_db = ac_points[0][1]
    target_db = ref_db - (20.0 * math.log10(math.sqrt(2.0)))  # -3.0103 dB half-power
    for i in range(len(ac_points) - 1):
        f0, g0, _ = ac_points[i]
        f1, g1, _ = ac_points[i + 1]
        if g0 >= target_db >= g1 and g0 > g1 and f0 > 0 and f1 > 0:
            frac = (target_db - g0) / (g1 - g0)
            lf = math.log10(f0) + frac * (math.log10(f1) - math.log10(f0))
            return 10.0 ** lf
    return None


def _build_batch_control_deck(
    base_deck: str,
    *,
    analyses: list[str],
    src_node: str,
    out_node: str,
    v_stim: float,
    tau_s: float | None,
    fc_hz: float | None,
    run_token: str,
) -> str:
    violations = check_deck_safety(base_deck)
    if violations:
        raise ValueError("Unsafe SPICE deck rejected: " + "; ".join(violations))

    cleaned: list[str] = []
    for line in base_deck.splitlines():
        low = line.strip().lower()
        if low in {".op", ".end"} or low.startswith((".ac ", ".tran ")):
            continue
        cleaned.append(line)

    onode = out_node.lower()
    snode = src_node.lower()
    ctrl: list[str] = [
        "",
        "* --- Controlled Wave 8.0 Batch Measurement Block ---",
        ".control",
        "set noaskquit",
        "set wr_singlescale",
        "set wr_vecnames",
        f"echo AEF_SIM_TOKEN={run_token}",
        "op",
        f"wrdata dc.dat v({onode}) v({snode}) i(vin)",
    ]

    if "ac" in analyses and fc_hz and fc_hz > 0:
        f_start = max(1e-4, fc_hz / 100.0)
        f_stop = fc_hz * 100.0
        ctrl.extend(
            [
                f"ac dec 30 {f_start:.6g} {f_stop:.6g}",
                f"wrdata ac.dat vdb({onode}) vm({onode}) vp({onode})",
            ]
        )

    if "tran" in analyses:
        t_stop = (5.0 * tau_s) if (tau_s and tau_s > 0) else 1e-3
        t_step = t_stop / 100.0
        t_rise = max(1e-12, t_stop * 1e-4)
        t_pw = t_stop * 2.0
        t_per = t_stop * 4.0
        ctrl.extend(
            [
                f"alter @vin[pulse] = [ 0 {v_stim:g} 0 {t_rise:.4g} {t_rise:.4g} {t_pw:.4g} {t_per:.4g} ]",
                f"tran {t_step:.4g} {t_stop:.4g} uic",
                f"wrdata tran.dat v({onode}) v({snode})",
            ]
        )

    ctrl.extend(["quit 0", ".endc", ".end", ""])
    return "\n".join(cleaned + ctrl)


def run_ngspice_block(
    block: dict[str, Any],
    *,
    ngspice_bin: str | Path | None = None,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    """Execute real `ngspice -b` for a single discovered block and extract real measured waveforms."""
    if not block.get("spice_applicable") or not block.get("spice_deck"):
        return {
            "status": "NOT_APPLICABLE",
            "executed": False,
            "converged": False,
            "dc_vout": None,
            "dc_current_a": None,
            "tran_points": [],
            "ac_points": [],
            "measured_fc_hz": None,
            "measured_t63_s": None,
        }

    base_deck = str(block["spice_deck"])
    violations = check_deck_safety(base_deck)
    if violations:
        return {
            "status": "ERROR",
            "executed": False,
            "converged": False,
            "reason": "UNSAFE_SPICE_DECK: " + "; ".join(violations),
            "dc_vout": None,
            "dc_current_a": None,
            "tran_points": [],
            "ac_points": [],
            "measured_fc_hz": None,
            "measured_t63_s": None,
        }

    binary = find_sim_ngspice(ngspice_bin)
    if not binary:
        return {
            "status": "UNMEASURED",
            "executed": False,
            "converged": False,
            "reason": "NGSPICE_NOT_FOUND",
            "dc_vout": None,
            "dc_current_a": None,
            "tran_points": [],
            "ac_points": [],
            "measured_fc_hz": None,
            "measured_t63_s": None,
        }

    cfg = block.get("_spice_cfg") or {}
    analyses = list(cfg.get("analyses") or ["op"])
    src_node = str(cfg.get("src_node") or "in")
    out_node = str(cfg.get("out_node") or "out")
    v_stim = float(cfg.get("v_stim") or 3.3)
    tau_s = cfg.get("tau_s")
    fc_hz = cfg.get("fc_hz")
    run_token = uuid4().hex[:16]

    batch_deck = _build_batch_control_deck(
        base_deck,
        analyses=analyses,
        src_node=src_node,
        out_node=out_node,
        v_stim=v_stim,
        tau_s=float(tau_s) if tau_s is not None else None,
        fc_hz=float(fc_hz) if fc_hz is not None else None,
        run_token=run_token,
    )

    with tempfile.TemporaryDirectory(prefix="aef-sim-") as td:
        work_dir = Path(td)
        cir_path = work_dir / "batch.cir"
        cir_path.write_text(batch_deck, encoding="utf-8")

        try:
            proc = spice_gen.subprocess.run(
                [binary, "-b", cir_path.name],
                cwd=str(work_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                check=False,
            )
        except (spice_gen.subprocess.TimeoutExpired, OSError) as exc:
            return {
                "status": "ERROR",
                "executed": False,
                "converged": False,
                "reason": f"NGSPICE_EXEC_ERROR:{type(exc).__name__}",
                "dc_vout": None,
                "dc_current_a": None,
                "tran_points": [],
                "ac_points": [],
                "measured_fc_hz": None,
                "measured_t63_s": None,
            }

        combined_log = f"{proc.stdout}\n{proc.stderr}"
        conv_hit = CONVERGENCE_ERROR_RE.search(combined_log)
        if proc.returncode != 0 or conv_hit is not None or f"AEF_SIM_TOKEN={run_token}" not in proc.stdout:
            reason = (
                f"CONVERGENCE_ERROR:{conv_hit.group(0)}"
                if conv_hit
                else (f"EXIT_{proc.returncode}" if proc.returncode != 0 else "MISSING_RUN_TOKEN")
            )
            return {
                "status": "ERROR",
                "executed": True,
                "converged": False,
                "returncode": proc.returncode,
                "reason": reason,
                "dc_vout": None,
                "dc_current_a": None,
                "tran_points": [],
                "ac_points": [],
                "measured_fc_hz": None,
                "measured_t63_s": None,
            }

        onode = out_node.lower()
        dc_vout: float | None = None
        dc_current_a: float | None = None
        tran_points: list[tuple[float, float]] = []
        ac_points: list[tuple[float, float, float]] = []

        try:
            dc_headers, dc_rows = parse_wrdata(work_dir / "dc.dat")
            v_col = f"v({onode})"
            if v_col in dc_headers:
                dc_vout = round(dc_rows[0][dc_headers.index(v_col)], 9)
            i_col = next((idx for idx, h in enumerate(dc_headers) if "vin" in h and ("branch" in h or h.startswith("i("))), None)
            if i_col is not None:
                dc_current_a = round(-dc_rows[0][i_col], 9)

            if "tran" in analyses and (work_dir / "tran.dat").is_file():
                tr_headers, tr_rows = parse_wrdata(work_dir / "tran.dat")
                t_col = next((idx for idx, h in enumerate(tr_headers) if "time" in h), 0)
                tv_col = tr_headers.index(v_col)
                raw_tran = [(row[t_col], row[tv_col]) for row in tr_rows]
                tran_points = [(round(t, 12), round(v, 9)) for t, v in _downsample_points(raw_tran, 160)]

            if "ac" in analyses and (work_dir / "ac.dat").is_file():
                ac_headers, ac_rows = parse_wrdata(work_dir / "ac.dat")
                f_col = next((idx for idx, h in enumerate(ac_headers) if "freq" in h), 0)
                vdb_col = ac_headers.index(f"vdb({onode})")
                vp_col = ac_headers.index(f"vp({onode})") if f"vp({onode})" in ac_headers else None
                raw_ac: list[tuple[float, float, float]] = []
                for row in ac_rows:
                    phase_deg = math.degrees(row[vp_col]) if vp_col is not None else 0.0
                    raw_ac.append((row[f_col], row[vdb_col], phase_deg))
                ac_points = [(round(f, 6), round(g, 4), round(p, 3)) for f, g, p in _downsample_points(raw_ac, 160)]
        except (FileNotFoundError, ValueError, IndexError) as exc:
            return {
                "status": "ERROR",
                "executed": True,
                "converged": False,
                "reason": f"WRDATA_PARSE_ERROR:{exc}",
                "dc_vout": None,
                "dc_current_a": None,
                "tran_points": [],
                "ac_points": [],
                "measured_fc_hz": None,
                "measured_t63_s": None,
            }

        measured_fc_hz = _measure_fc_3db(ac_points) if ac_points else None
        measured_t63_s = _measure_t63(tran_points, dc_vout) if (tran_points and dc_vout is not None and tau_s) else None

        res: dict[str, Any] = {
            "status": "MEASURED",
            "executed": True,
            "converged": True,
            "returncode": proc.returncode,
            "dc_vout": dc_vout,
            "dc_current_a": dc_current_a,
            "dc_current_ma": round(dc_current_a * 1e3, 4) if dc_current_a is not None else None,
            "tran_points": tran_points,
            "ac_points": ac_points,
            "measured_fc_hz": round(measured_fc_hz, 4) if measured_fc_hz is not None else None,
            "measured_t63_s": round(measured_t63_s, 12) if measured_t63_s is not None else None,
        }
        return res


# ---------------------------------------------------------------------------
# 4. Zero-CDN Offline Interactive SVG Waveform & Electrical Audit HTML Report
# ---------------------------------------------------------------------------


def _fmt_eng(val: float | None, unit: str) -> str:
    if val is None or not math.isfinite(val):
        return "—"
    av = abs(val)
    if av == 0.0:
        return f"0 {unit}"
    if av >= 1e6:
        return f"{val / 1e6:.3g} M{unit}"
    if av >= 1e3:
        return f"{val / 1e3:.3g} k{unit}"
    if av >= 1.0:
        return f"{val:.4g} {unit}"
    if av >= 1e-3:
        return f"{val * 1e3:.3g} m{unit}"
    if av >= 1e-6:
        return f"{val * 1e6:.3g} u{unit}"
    if av >= 1e-9:
        return f"{val * 1e9:.3g} n{unit}"
    return f"{val * 1e12:.3g} p{unit}"


def _svg_tran_chart(tran_points: list[tuple[float, float]], measured_t63_s: float | None, dc_vout: float | None) -> str:
    w, h = 520, 210
    pl, pr, pt, pb = 54, 18, 22, 34
    pw, ph = w - pl - pr, h - pt - pb

    ts = [p[0] for p in tran_points]
    vs = [p[1] for p in tran_points]
    t_min, t_max = min(ts), max(ts)
    v_min, v_max = min(0.0, min(vs)), max(vs)
    if abs(v_max - v_min) < 1e-9:
        v_max = v_min + max(1.0, abs(v_min) * 0.2)
    else:
        v_max += 0.08 * (v_max - v_min)
    t_span = max(t_max - t_min, 1e-18)
    v_span = max(v_max - v_min, 1e-12)

    def sx(t: float) -> float:
        return pl + ((t - t_min) / t_span) * pw

    def sy(v: float) -> float:
        return pt + ph - ((v - v_min) / v_span) * ph

    poly = " ".join(f"{sx(t):.1f},{sy(v):.1f}" for t, v in tran_points)

    grid_parts: list[str] = []
    for k in range(5):
        frac = k / 4.0
        yv = v_min + frac * v_span
        yy = sy(yv)
        grid_parts.append(f'<line x1="{pl}" y1="{yy:.1f}" x2="{w - pr}" y2="{yy:.1f}" stroke="#E5E3DA" stroke-width="1"/>')
        grid_parts.append(
            f'<text x="{pl - 6}" y="{yy + 3:.1f}" text-anchor="end" font-size="10" fill="#666B75" font-family="ui-monospace,Consolas,monospace">{yv:.2g}V</text>'
        )
    for k in range(5):
        frac = k / 4.0
        tv = t_min + frac * t_span
        xx = sx(tv)
        grid_parts.append(f'<line x1="{xx:.1f}" y1="{pt}" x2="{xx:.1f}" y2="{h - pb}" stroke="#EFECE4" stroke-width="1"/>')
        grid_parts.append(
            f'<text x="{xx:.1f}" y="{h - pb + 14}" text-anchor="middle" font-size="10" fill="#666B75" font-family="ui-monospace,Consolas,monospace">{html.escape(_fmt_eng(tv, "s"))}</text>'
        )

    marker = ""
    if measured_t63_s is not None and dc_vout is not None and t_min <= measured_t63_s <= t_max:
        mx = sx(measured_t63_s)
        my = sy(0.63212 * dc_vout)
        marker = (
            f'<line x1="{mx:.1f}" y1="{pt}" x2="{mx:.1f}" y2="{h - pb}" stroke="#9A5B13" stroke-dasharray="4,3" stroke-width="1"/>'
            f'<circle cx="{mx:.1f}" cy="{my:.1f}" r="3.5" fill="#9A5B13"/>'
            f'<text x="{min(mx + 6, w - pr - 90):.1f}" y="{pt + 12}" font-size="10" fill="#9A5B13" font-family="ui-monospace,Consolas,monospace">τ63={html.escape(_fmt_eng(measured_t63_s, "s"))}</text>'
        )

    return (
        f'<svg viewBox="0 0 {w} {h}" class="wave-svg" role="img" aria-label="Transient Step Response">'
        f'<rect x="{pl}" y="{pt}" width="{pw}" height="{ph}" fill="#FCFBF8" stroke="#DFDDD4" stroke-width="1"/>'
        + "".join(grid_parts)
        + f'<polyline fill="none" stroke="#0E6B47" stroke-width="2" points="{poly}"/>'
        + marker
        + f'<text x="{pl}" y="14" font-size="11" font-weight="600" fill="#141517">Transient Step Response (real ngspice .tran)</text>'
        + "</svg>"
    )


def _svg_bode_chart(ac_points: list[tuple[float, float, float]], measured_fc_hz: float | None) -> str:
    w, h = 520, 210
    pl, pr, pt, pb = 54, 46, 22, 34
    pw, ph = w - pl - pr, h - pt - pb

    freqs = [p[0] for p in ac_points if p[0] > 0]
    mags = [p[1] for p in ac_points if p[0] > 0]
    phases = [p[2] for p in ac_points if p[0] > 0]
    if len(freqs) < 2:
        return ""

    lf_min, lf_max = math.log10(min(freqs)), math.log10(max(freqs))
    lf_span = max(lf_max - lf_min, 1e-6)
    g_min, g_max = min(mags), max(mags)
    if abs(g_max - g_min) < 1.0:
        g_min -= 3.0
        g_max += 3.0
    else:
        g_min -= 2.0
        g_max += 2.0
    g_span = max(g_max - g_min, 1e-6)

    p_min, p_max = min(-90.0, min(phases)), max(0.0, max(phases))
    p_span = max(p_max - p_min, 10.0)

    def sx(f: float) -> float:
        return pl + ((math.log10(f) - lf_min) / lf_span) * pw

    def sy_g(g: float) -> float:
        return pt + ph - ((g - g_min) / g_span) * ph

    def sy_p(ph_deg: float) -> float:
        return pt + ph - ((ph_deg - p_min) / p_span) * ph

    mag_poly = " ".join(f"{sx(f):.1f},{sy_g(g):.1f}" for f, g, _ in ac_points if f > 0)
    ph_poly = " ".join(f"{sx(f):.1f},{sy_p(p):.1f}" for f, _, p in ac_points if f > 0)

    grid_parts: list[str] = []
    for k in range(5):
        frac = k / 4.0
        gv = g_min + frac * g_span
        yy = sy_g(gv)
        grid_parts.append(f'<line x1="{pl}" y1="{yy:.1f}" x2="{w - pr}" y2="{yy:.1f}" stroke="#E5E3DA" stroke-width="1"/>')
        grid_parts.append(
            f'<text x="{pl - 6}" y="{yy + 3:.1f}" text-anchor="end" font-size="10" fill="#0E6B47" font-family="ui-monospace,Consolas,monospace">{gv:.1f}dB</text>'
        )
        pv = p_min + frac * p_span
        grid_parts.append(
            f'<text x="{w - pr + 6}" y="{yy + 3:.1f}" text-anchor="start" font-size="10" fill="#9A5B13" font-family="ui-monospace,Consolas,monospace">{pv:.0f}°</text>'
        )

    dec_start = math.ceil(lf_min)
    dec_end = math.floor(lf_max)
    tick_exps = list(range(dec_start, dec_end + 1))
    if not tick_exps:
        tick_exps = [round(lf_min), round(lf_max)]
    for exp in tick_exps[:6]:
        fv = 10.0 ** exp
        if min(freqs) <= fv <= max(freqs):
            xx = sx(fv)
            grid_parts.append(f'<line x1="{xx:.1f}" y1="{pt}" x2="{xx:.1f}" y2="{h - pb}" stroke="#EFECE4" stroke-width="1"/>')
            grid_parts.append(
                f'<text x="{xx:.1f}" y="{h - pb + 14}" text-anchor="middle" font-size="10" fill="#666B75" font-family="ui-monospace,Consolas,monospace">{html.escape(_fmt_eng(fv, "Hz"))}</text>'
            )

    marker = ""
    if measured_fc_hz is not None and min(freqs) <= measured_fc_hz <= max(freqs):
        mx = sx(measured_fc_hz)
        my = sy_g(ac_points[0][1] - 3.0103)
        marker = (
            f'<line x1="{mx:.1f}" y1="{pt}" x2="{mx:.1f}" y2="{h - pb}" stroke="#B42318" stroke-dasharray="4,3" stroke-width="1"/>'
            f'<circle cx="{mx:.1f}" cy="{my:.1f}" r="3.5" fill="#B42318"/>'
            f'<text x="{min(mx + 6, w - pr - 98):.1f}" y="{pt + 12}" font-size="10" fill="#B42318" font-family="ui-monospace,Consolas,monospace">f-3dB={html.escape(_fmt_eng(measured_fc_hz, "Hz"))}</text>'
        )

    return (
        f'<svg viewBox="0 0 {w} {h}" class="wave-svg" role="img" aria-label="AC Bode Magnitude and Phase">'
        f'<rect x="{pl}" y="{pt}" width="{pw}" height="{ph}" fill="#FCFBF8" stroke="#DFDDD4" stroke-width="1"/>'
        + "".join(grid_parts)
        + f'<polyline fill="none" stroke="#9A5B13" stroke-width="1.3" stroke-dasharray="4,3" points="{ph_poly}"/>'
        + f'<polyline fill="none" stroke="#0E6B47" stroke-width="2" points="{mag_poly}"/>'
        + marker
        + f'<text x="{pl}" y="14" font-size="11" font-weight="600" fill="#141517">AC Bode Magnitude (dB) &amp; Phase (deg) — real ngspice .ac</text>'
        + "</svg>"
    )


def _render_block_metrics(block: dict[str, Any]) -> str:
    btype = block["type"]
    ana = block.get("analytical") or {}
    sp = block.get("spice") or {}
    rows: list[tuple[str, str]] = []

    if btype == "voltage_divider":
        rows.extend(
            [
                ("Rail / Net", f"{ana.get('source_rail')} ({ana.get('v_rail_v')} V) → {ana.get('mid_net')}"),
                ("Resistors", f"{ana.get('r_top')}={_fmt_eng(ana.get('r_top_ohm'), 'Ω')} ({ana.get('r_top_pkg')}), {ana.get('r_bot')}={_fmt_eng(ana.get('r_bot_ohm'), 'Ω')} ({ana.get('r_bot_pkg')})"),
                ("Analytical Vmid", f"{ana.get('v_mid_v'):.4f} V  (I={ana.get('i_div_ma'):.3f} mA)"),
                ("Power Dissipation", f"Rtop {ana.get('p_top_mw'):.2f} mW ({ana.get('p_top_util_pct')}%) · Rbot {ana.get('p_bot_mw'):.2f} mW ({ana.get('p_bot_util_pct')}%)"),
            ]
        )
        if ana.get("fc_hz") is not None:
            rows.append(("Shunt RC Cutoff", f"fc={_fmt_eng(ana.get('fc_hz'), 'Hz')} · τ={_fmt_eng(ana.get('tau_s'), 's')}"))
        if sp.get("status") == "MEASURED":
            sp_line = f"DC={sp.get('dc_vout'):.4f} V"
            if sp.get("measured_fc_hz") is not None:
                sp_line += f" · f-3dB={_fmt_eng(sp.get('measured_fc_hz'), 'Hz')}"
            rows.append(("SPICE Measured", sp_line))

    elif btype == "rc_filter":
        rows.extend(
            [
                ("Topology", f"{ana.get('topology')} · {ana.get('source_net')} → {ana.get('output_net')} (Vstim={ana.get('v_stim_v')} V)"),
                ("Analytical fc / τ", f"fc={_fmt_eng(ana.get('fc_hz'), 'Hz')} · τ={_fmt_eng(ana.get('tau_s'), 's')} · t10-90={_fmt_eng(ana.get('rise_time_10_90_s'), 's')}"),
            ]
        )
        if ana.get("p_peak_surge_mw") is not None:
            rows.append(("Peak Step Surge", f"{ana.get('p_peak_surge_mw'):.2f} mW on {ana.get('resistor')} ({ana.get('r_pkg')})"))
        if sp.get("status") == "MEASURED":
            rows.append(
                (
                    "SPICE Measured",
                    f"f-3dB={_fmt_eng(sp.get('measured_fc_hz'), 'Hz')} · τ63={_fmt_eng(sp.get('measured_t63_s'), 's')} · DC={sp.get('dc_vout'):.4f} V",
                )
            )

    elif btype == "led_or_diode_branch":
        rows.extend(
            [
                ("Branch", f"{ana.get('source_net')} ({ana.get('v_drive_v')} V) → {ana.get('resistor')} ({_fmt_eng(ana.get('r_ohm'), 'Ω')}, {ana.get('r_pkg')}) + {ana.get('diode')} ({ana.get('diode_kind')})"),
                ("Analytical If / Vf", f"If={ana.get('i_f_ma'):.2f} mA · Vf≈{ana.get('v_f_nominal_v')} V"),
                ("Resistor Power", f"{ana.get('p_res_mw'):.2f} mW ({ana.get('p_res_util_pct')}% of {ana.get('r_rated_w', 0.1) * 1e3:.0f} mW)"),
            ]
        )
        if sp.get("status") == "MEASURED":
            rows.append(
                (
                    "SPICE .op Measured",
                    f"If={sp.get('dc_current_ma')} mA · Vmid={sp.get('dc_vout'):.4f} V",
                )
            )

    elif btype == "power_rail_summary":
        rails = ana.get("rails") or []
        rail_txt = ", ".join(f"{r['net']} ({r['voltage_v']}V, {r['total_decoupling_uf']:g}uF)" for r in rails[:6])
        rows.append(("Detected Rails", rail_txt or "None"))
        ldos = ana.get("ldo_thermal_estimates") or []
        if ldos:
            ldo_txt = "; ".join(
                f"{ldo['ic']} ({ldo['mpn']}): {ldo['p_diss_w']:.2f}W (ΔT≈{ldo['delta_t_est_c']}°C)"
                for ldo in ldos[:4]
            )
            rows.append(("LDO Thermal Est.", ldo_txt))

    elif btype == "pcb_timing_estimate":
        rows.extend(
            [
                ("Routed Nets / Tracks", f"{ana.get('routed_signal_nets')} nets · {ana.get('total_tracks')} tracks"),
                ("Longest Trace", f"{ana.get('max_trace_net')}: {ana.get('max_trace_len_mm')} mm ({ana.get('max_delay_ps')} ps)"),
            ]
        )
        pairs = ana.get("diff_pairs") or []
        if pairs:
            pair_txt = "; ".join(f"{p['pos_net']}/{p['neg_net']}: skew {p['skew_ps']} ps (Δ{p['delta_mm']} mm)" for p in pairs[:4])
            rows.append(("Differential Skew", pair_txt))

    return "".join(
        f'<div class="metric-row"><span class="metric-k">{html.escape(k)}</span>'
        f'<span class="metric-v mono num">{html.escape(v)}</span></div>'
        for k, v in rows
    )


def render_sim_html_report(result: dict[str, Any]) -> str:
    """Render a zero-CDN, Swiss-technical offline HTML electrical audit & SVG waveform report."""
    project_label = html.escape(Path(str(result.get("project") or "design")).name)
    verdict = str(result.get("verdict") or "UNMEASURED")
    verdict_cls = {"PASS": "badge-pass", "FAIL": "badge-fail"}.get(verdict, "badge-warn")
    engine = html.escape(str(result.get("engine") or "unknown"))
    metrics = result.get("metrics") or {}
    blocks = result.get("blocks") or []
    findings = result.get("findings") or []

    findings_html = ""
    if findings:
        f_rows = "".join(
            f"<tr>"
            f'<td><span class="sev sev-{html.escape(str(f.get("severity", "INFO")).lower())}">{html.escape(str(f.get("severity", "INFO")))}</span></td>'
            f'<td class="mono">{html.escape(str(f.get("code") or ""))}</td>'
            f'<td class="mono">{html.escape(str(f.get("item") or ""))}</td>'
            f'<td>{html.escape(str(f.get("message") or ""))}</td>'
            f"</tr>"
            for f in findings
        )
        findings_html = (
            '<section class="panel">'
            '<div class="panel-head"><h2>Electrical &amp; Thermal Audit Findings</h2></div>'
            '<div class="table-wrap"><table><thead><tr><th>Severity</th><th>Code</th><th>Item</th><th>Detail</th></tr></thead>'
            f"<tbody>{f_rows}</tbody></table></div></section>"
        )

    cards_html: list[str] = []
    for blk in blocks:
        btype = str(blk.get("type") or "other")
        sp = blk.get("spice") or {}
        sp_status = str(sp.get("status") or "UNMEASURED")
        sp_cls = {"MEASURED": "badge-pass", "ERROR": "badge-fail", "NOT_APPLICABLE": "badge-muted"}.get(
            sp_status, "badge-warn"
        )

        charts_parts: list[str] = []
        if sp_status == "MEASURED":
            if len(sp.get("tran_points") or []) >= 2:
                charts_parts.append(
                    _svg_tran_chart(sp["tran_points"], sp.get("measured_t63_s"), sp.get("dc_vout"))
                )
            if len(sp.get("ac_points") or []) >= 2:
                charts_parts.append(_svg_bode_chart(sp["ac_points"], sp.get("measured_fc_hz")))
        elif blk.get("spice_applicable"):
            reason = html.escape(str(sp.get("reason") or "ngspice not installed or analytical-only mode"))
            charts_parts.append(
                f'<div class="unmeasured-box"><strong>UNMEASURED</strong> — {reason}. '
                "Analytical metrics above are exact closed-form physics; no simulated SPICE waveform was fabricated.</div>"
            )

        charts_html = f'<div class="charts-grid">{"".join(charts_parts)}</div>' if charts_parts else ""
        deck_html = ""
        if blk.get("spice_deck"):
            deck_html = (
                '<details class="deck-box"><summary>SPICE Netlist Deck (.cir)</summary>'
                f'<pre class="mono">{html.escape(str(blk["spice_deck"]))}</pre></details>'
            )

        cards_html.append(
            f'<article class="block-card" data-btype="{html.escape(btype)}">'
            f'<div class="card-head">'
            f'<div><span class="type-chip mono">{html.escape(btype)}</span>'
            f'<h3>{html.escape(str(blk.get("title") or blk.get("id")))}</h3></div>'
            f'<span class="badge {sp_cls}">SPICE: {html.escape(sp_status)}</span>'
            f"</div>"
            f'<div class="metrics-list">{_render_block_metrics(blk)}</div>'
            f"{charts_html}"
            f"{deck_html}"
            f"</article>"
        )

    cards_joined = "".join(cards_html) or '<div class="panel"><p>No simulatable electrical blocks discovered.</p></div>'
    summary_esc = html.escape(str(result.get("summary") or ""))

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{project_label} | Circuit Simulation &amp; Electrical Audit</title>
<style>
:root {{
  --bg: #F6F5F0;
  --surface: #FFFFFF;
  --surface-alt: #EFECE4;
  --border: #DFDDD4;
  --border-strong: #C9C5B8;
  --ink: #141517;
  --ink-body: #3C4047;
  --ink-muted: #666B75;
  --accent: #0E6B47;
  --accent-tint: #EAF5EF;
  --accent-line: #B7DEC9;
  --copper: #9A5B13;
  --copper-tint: #FAF3E8;
  --copper-line: #E5CFAF;
  --crimson: #B42318;
  --crimson-tint: #FEF2F2;
  --crimson-line: #F5C2BE;
  --sans: "Segoe UI", -apple-system, BlinkMacSystemFont, "Microsoft YaHei UI", sans-serif;
  --mono: ui-monospace, "Cascadia Mono", Consolas, "SFMono-Regular", monospace;
}}
*, *::before, *::after {{ box-sizing: border-box; }}
body {{ margin: 0; background: var(--bg); color: var(--ink-body); font-family: var(--sans); font-size: 14px; line-height: 1.55; }}
.mono {{ font-family: var(--mono); }}
.num {{ font-variant-numeric: tabular-nums; }}
.topbar {{ position: sticky; top: 0; z-index: 20; background: rgba(246, 245, 240, 0.96); border-bottom: 1px solid var(--border); }}
.topbar-inner {{ max-width: 1240px; margin: 0 auto; padding: 12px 24px; display: flex; align-items: center; justify-content: space-between; gap: 16px; }}
.brand {{ display: flex; align-items: center; gap: 10px; }}
.brand-mark {{ width: 24px; height: 24px; border-radius: 4px; background: var(--ink); color: #FFF; display: inline-flex; align-items: center; justify-content: center; font-family: var(--mono); font-size: 11px; font-weight: 700; }}
.brand-title {{ font-weight: 700; color: var(--ink); font-size: 15px; }}
.brand-sub {{ color: var(--ink-muted); font-size: 13px; }}
.container {{ max-width: 1240px; margin: 0 auto; padding: 20px 24px 48px; }}
.summary-banner {{ background: var(--surface); border: 1px solid var(--border); border-radius: 8px; padding: 14px 18px; margin-bottom: 16px; color: var(--ink); }}
.kpi-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 12px; margin-bottom: 20px; }}
.kpi {{ background: var(--surface); border: 1px solid var(--border); border-radius: 8px; padding: 14px 16px; }}
.kpi-label {{ font-size: 11px; text-transform: uppercase; letter-spacing: 0.05em; color: var(--ink-muted); margin-bottom: 4px; }}
.kpi-value {{ font-size: 18px; font-weight: 700; color: var(--ink); }}
.badge {{ display: inline-block; padding: 2px 9px; border-radius: 4px; font-size: 12px; font-weight: 600; border: 1px solid var(--border); }}
.badge-pass {{ background: var(--accent-tint); color: var(--accent); border-color: var(--accent-line); }}
.badge-fail {{ background: var(--crimson-tint); color: var(--crimson); border-color: var(--crimson-line); }}
.badge-warn {{ background: var(--copper-tint); color: var(--copper); border-color: var(--copper-line); }}
.badge-muted {{ background: var(--surface-alt); color: var(--ink-muted); border-color: var(--border); }}
.panel {{ background: var(--surface); border: 1px solid var(--border); border-radius: 8px; margin-bottom: 20px; overflow: hidden; }}
.panel-head {{ padding: 12px 16px; border-bottom: 1px solid var(--border); background: #FCFBF8; }}
.panel-head h2 {{ margin: 0; font-size: 14px; color: var(--ink); }}
.table-wrap {{ overflow-x: auto; }}
table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
th, td {{ padding: 9px 14px; border-bottom: 1px solid var(--border); text-align: left; vertical-align: top; }}
th {{ font-size: 11px; text-transform: uppercase; letter-spacing: 0.04em; color: var(--ink-muted); background: #FAF9F5; }}
.sev {{ display: inline-block; padding: 1px 7px; border-radius: 3px; font-size: 11px; font-weight: 700; }}
.sev-error {{ background: var(--crimson-tint); color: var(--crimson); border: 1px solid var(--crimson-line); }}
.sev-warning {{ background: var(--copper-tint); color: var(--copper); border: 1px solid var(--copper-line); }}
.sev-info {{ background: var(--surface-alt); color: var(--ink-muted); border: 1px solid var(--border); }}
.filter-bar {{ display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 16px; }}
.filter-btn {{ background: var(--surface); border: 1px solid var(--border); border-radius: 6px; padding: 6px 12px; font-size: 12px; color: var(--ink-body); cursor: pointer; }}
.filter-btn.active {{ background: var(--ink); color: #FFF; border-color: var(--ink); }}
.block-card {{ background: var(--surface); border: 1px solid var(--border); border-radius: 8px; padding: 16px 18px; margin-bottom: 16px; }}
.block-card.hidden {{ display: none; }}
.card-head {{ display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; padding-bottom: 12px; border-bottom: 1px solid var(--border); margin-bottom: 12px; }}
.card-head h3 {{ margin: 4px 0 0; font-size: 15px; color: var(--ink); }}
.type-chip {{ font-size: 11px; color: var(--ink-muted); background: var(--surface-alt); padding: 2px 6px; border-radius: 3px; }}
.metrics-list {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 8px 18px; margin-bottom: 12px; }}
.metric-row {{ display: flex; flex-direction: column; padding: 6px 10px; background: #FAF9F5; border: 1px solid var(--border); border-radius: 6px; }}
.metric-k {{ font-size: 11px; color: var(--ink-muted); }}
.metric-v {{ font-size: 12.5px; color: var(--ink); margin-top: 2px; }}
.charts-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(360px, 1fr)); gap: 14px; margin-top: 10px; }}
.wave-svg {{ width: 100%; height: auto; border: 1px solid var(--border); border-radius: 6px; background: #FFFFFF; display: block; }}
.unmeasured-box {{ padding: 12px 14px; border: 1px dashed var(--border-strong); border-radius: 6px; background: #FAF9F5; color: var(--copper); font-size: 13px; }}
.deck-box {{ margin-top: 12px; border: 1px solid var(--border); border-radius: 6px; background: #FAF9F5; padding: 8px 12px; }}
.deck-box summary {{ cursor: pointer; font-size: 12px; font-weight: 600; color: var(--ink-body); }}
.deck-box pre {{ margin: 10px 0 2px; padding: 10px; background: #FFFFFF; border: 1px solid var(--border); border-radius: 4px; font-size: 12px; overflow-x: auto; color: var(--ink); }}
</style>
</head>
<body>
<header class="topbar">
  <div class="topbar-inner">
    <div class="brand">
      <span class="brand-mark">SP</span>
      <div>
        <div class="brand-title">Circuit Simulation &amp; Electrical Audit</div>
        <div class="brand-sub mono">{project_label}</div>
      </div>
    </div>
    <span class="badge {verdict_cls}">{html.escape(verdict)}</span>
  </div>
</header>
<main class="container">
  <div class="summary-banner">{summary_esc}</div>
  <section class="kpi-grid">
    <div class="kpi"><div class="kpi-label">Simulation Engine</div><div class="kpi-value mono">{engine}</div></div>
    <div class="kpi"><div class="kpi-label">Verdict</div><div class="kpi-value"><span class="badge {verdict_cls}">{html.escape(verdict)}</span></div></div>
    <div class="kpi"><div class="kpi-label">Blocks Analyzed</div><div class="kpi-value num">{int(metrics.get("blocks_analyzed", len(blocks)))}</div></div>
    <div class="kpi"><div class="kpi-label">SPICE Verified</div><div class="kpi-value num">{int(metrics.get("spice_verified_blocks", 0))} / {int(metrics.get("spice_applicable_blocks", 0))}</div></div>
    <div class="kpi"><div class="kpi-label">Findings (Err / Warn)</div><div class="kpi-value num">{int(metrics.get("error_count", 0))} / {int(metrics.get("warning_count", 0))}</div></div>
  </section>
  {findings_html}
  <div class="filter-bar" id="filterBar">
    <button type="button" class="filter-btn active" data-filter="all">All ({len(blocks)})</button>
    <button type="button" class="filter-btn" data-filter="voltage_divider">Voltage Dividers</button>
    <button type="button" class="filter-btn" data-filter="rc_filter">RC / LC Filters</button>
    <button type="button" class="filter-btn" data-filter="led_or_diode_branch">LED / Diode Branches</button>
    <button type="button" class="filter-btn" data-filter="power_rail_summary">Power &amp; PDN</button>
    <button type="button" class="filter-btn" data-filter="pcb_timing_estimate">PCB Timing</button>
  </div>
  <section id="blockList">{cards_joined}</section>
</main>
<script>
(function() {{
  var bar = document.getElementById("filterBar");
  if (!bar) return;
  bar.addEventListener("click", function(ev) {{
    var btn = ev.target.closest(".filter-btn");
    if (!btn) return;
    var target = btn.getAttribute("data-filter");
    bar.querySelectorAll(".filter-btn").forEach(function(b) {{ b.classList.toggle("active", b === btn); }});
    document.querySelectorAll(".block-card").forEach(function(card) {{
      var match = target === "all" || card.getAttribute("data-btype") === target;
      card.classList.toggle("hidden", !match);
    }});
  }});
}})();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# 5. Frozen Public Entrypoint (`run_sim_suite`)
# ---------------------------------------------------------------------------


def _cross_check_block_spice(block: dict[str, Any], sp: dict[str, Any]) -> list[dict[str, Any]]:
    extra: list[dict[str, Any]] = []
    bid = block["id"]
    btype = block["type"]
    ana = block.get("analytical") or {}

    if sp.get("status") == "ERROR":
        extra.append(
            {
                "severity": "ERROR",
                "code": "SPICE_SIMULATION_FAILED",
                "block_id": bid,
                "item": block.get("primary_net") or bid,
                "message": f"ngspice execution failed for {bid}: {sp.get('reason')}",
            }
        )
        return extra

    if sp.get("status") != "MEASURED":
        return extra

    if btype == "voltage_divider":
        exp_v = ana.get("v_mid_v")
        meas_v = sp.get("dc_vout")
        if exp_v is not None and meas_v is not None and abs(exp_v) > 1e-6:
            rel_err = abs(meas_v - exp_v) / abs(exp_v)
            if rel_err > 0.02:
                extra.append(
                    {
                        "severity": "ERROR",
                        "code": "SPICE_DC_MISMATCH",
                        "block_id": bid,
                        "item": ana.get("mid_net") or bid,
                        "message": f"SPICE DC {meas_v:.4f}V disagrees with analytical {exp_v:.4f}V ({rel_err * 100:.2f}%).",
                    }
                )
        exp_fc = ana.get("fc_hz")
        meas_fc = sp.get("measured_fc_hz")
        if exp_fc and meas_fc and abs(meas_fc - exp_fc) / exp_fc > 0.05:
            extra.append(
                {
                    "severity": "ERROR",
                    "code": "SPICE_FC_MISMATCH",
                    "block_id": bid,
                    "item": ana.get("mid_net") or bid,
                    "message": f"SPICE -3dB cutoff {meas_fc:.2f} Hz disagrees with analytical {exp_fc:.2f} Hz (>5%).",
                }
            )

    elif btype == "rc_filter" and ana.get("topology") == "RC_LPF":
        exp_fc = ana.get("fc_hz")
        meas_fc = sp.get("measured_fc_hz")
        if exp_fc and meas_fc:
            rel_err = abs(meas_fc - exp_fc) / exp_fc
            if rel_err > 0.05:
                extra.append(
                    {
                        "severity": "ERROR",
                        "code": "SPICE_FC_MISMATCH",
                        "block_id": bid,
                        "item": ana.get("output_net") or bid,
                        "message": f"SPICE -3dB cutoff {meas_fc:.2f} Hz disagrees with analytical {exp_fc:.2f} Hz ({rel_err * 100:.2f}% > 5%).",
                    }
                )
        exp_tau = ana.get("tau_s")
        meas_t63 = sp.get("measured_t63_s")
        if exp_tau and meas_t63 and abs(meas_t63 - exp_tau) / exp_tau > 0.10:
            extra.append(
                {
                    "severity": "WARNING",
                    "code": "SPICE_TAU_DRIFT",
                    "block_id": bid,
                    "item": ana.get("output_net") or bid,
                    "message": f"SPICE transient τ63={meas_t63:.4g}s differs from analytical τ={exp_tau:.4g}s (>10%).",
                }
            )

    return extra


def run_sim_suite(
    project_path: str | Path,
    *,
    mode: str = "auto",
    focus_net: str | None = None,
    out_dir: str | Path | None = None,
    html_out: str | Path | None = None,
    ngspice_bin: str | Path | None = None,
    max_blocks: int = 8,
) -> dict[str, Any]:
    """Run Wave 8.0 automatic electrical audit & optional real `ngspice` simulation suite."""
    mode_norm = str(mode or "auto").strip().lower()
    if mode_norm not in {"auto", "spice", "analytical"}:
        raise ValueError(f"Unsupported simulation mode '{mode}'. Expected 'auto', 'spice', or 'analytical'.")

    doc = doctor_sim(ngspice_bin)
    ngspice_available = bool(doc["available"])
    ngspice_version = doc["version"]
    resolved_bin = doc["binary"]

    enet, pcb = _load_project_inputs(project_path)
    blocks = discover_simulatable_blocks(enet, pcb=pcb, focus_net=focus_net, max_blocks=max_blocks)

    should_run_spice = mode_norm in {"auto", "spice"} and ngspice_available and resolved_bin is not None
    spice_applicable_count = 0
    spice_verified_count = 0
    all_findings: list[dict[str, Any]] = []

    for blk in blocks:
        blk_findings = list(blk.get("findings") or [])
        if blk.get("spice_applicable"):
            spice_applicable_count += 1
            if should_run_spice:
                sp_res = run_ngspice_block(blk, ngspice_bin=resolved_bin)
                blk["spice"] = sp_res
                if sp_res.get("status") == "MEASURED":
                    spice_verified_count += 1
                blk_findings.extend(_cross_check_block_spice(blk, sp_res))
            else:
                reason = "ANALYTICAL_MODE_ONLY" if mode_norm == "analytical" else "NGSPICE_NOT_FOUND"
                blk["spice"] = {
                    "status": "UNMEASURED",
                    "executed": False,
                    "converged": False,
                    "reason": reason,
                    "dc_vout": None,
                    "dc_current_a": None,
                    "tran_points": [],
                    "ac_points": [],
                    "measured_fc_hz": None,
                    "measured_t63_s": None,
                }
        blk["findings"] = blk_findings
        all_findings.extend(blk_findings)
        # Strip internal helper config before emitting public schema
        blk.pop("_spice_cfg", None)

    if focus_net and not blocks:
        all_findings.append(
            {
                "severity": "INFO",
                "code": "FOCUS_NET_NO_MATCH",
                "block_id": "",
                "item": focus_net,
                "message": f"No simulatable block matched focus_net='{focus_net}'.",
            }
        )

    error_count = sum(1 for f in all_findings if f.get("severity") == "ERROR")
    warning_count = sum(1 for f in all_findings if f.get("severity") == "WARNING")

    if should_run_spice:
        engine = f"{ngspice_version or 'ngspice'} (real)"
    elif not ngspice_available:
        engine = "analytical-only (ngspice not found)"
    else:
        engine = "analytical-only (mode=analytical)"

    # Verdict & exit code policy (strict anti-fabrication)
    if focus_net and not blocks:
        verdict, exit_code = "UNMEASURED", 2
    elif mode_norm == "spice" and not ngspice_available:
        verdict, exit_code = "UNMEASURED", 2
    elif mode_norm == "auto" and not ngspice_available:
        if error_count > 0:
            verdict, exit_code = "FAIL", 1
        else:
            verdict, exit_code = "UNMEASURED", 2
    elif error_count > 0:
        verdict, exit_code = "FAIL", 1
    elif mode_norm in {"auto", "spice"} and spice_applicable_count > 0 and spice_verified_count == 0:
        verdict, exit_code = "UNMEASURED", 2
    else:
        verdict, exit_code = "PASS", 0

    summary = (
        f"Verdict={verdict} | engine={engine} | blocks={len(blocks)} "
        f"(SPICE verified {spice_verified_count}/{spice_applicable_count}) | "
        f"errors={error_count}, warnings={warning_count}"
    )

    artifacts: dict[str, Any] = {}
    result: dict[str, Any] = {
        "schema": SIM_SUITE_SCHEMA,
        "project": str(project_path),
        "verdict": verdict,
        "exit_code": exit_code,
        "mode": mode_norm,
        "engine": engine,
        "ngspice_available": ngspice_available,
        "ngspice_version": ngspice_version,
        "summary": summary,
        "metrics": {
            "blocks_analyzed": len(blocks),
            "spice_applicable_blocks": spice_applicable_count,
            "spice_verified_blocks": spice_verified_count,
            "error_count": error_count,
            "warning_count": warning_count,
            "has_pcb_timing": any(b["type"] == "pcb_timing_estimate" for b in blocks),
        },
        "blocks": blocks,
        "findings": all_findings,
        "artifacts": artifacts,
    }

    out_dir_path = Path(out_dir) if out_dir is not None else None
    if out_dir_path is not None:
        out_dir_path.mkdir(parents=True, exist_ok=True)
        decks_dir = out_dir_path / "decks"
        written_decks: dict[str, str] = {}
        for blk in blocks:
            if blk.get("spice_deck"):
                decks_dir.mkdir(parents=True, exist_ok=True)
                dpath = decks_dir / f"{blk['id']}.cir"
                dpath.write_text(str(blk["spice_deck"]), encoding="utf-8")
                written_decks[blk["id"]] = str(dpath.resolve())
        if written_decks:
            artifacts["decks"] = written_decks

    target_html = Path(html_out) if html_out is not None else (out_dir_path / "sim_report.html" if out_dir_path else None)
    if target_html is not None:
        target_html.parent.mkdir(parents=True, exist_ok=True)
        target_html.write_text(render_sim_html_report(result), encoding="utf-8")
        artifacts["html_report"] = str(target_html.resolve())

    if out_dir_path is not None:
        json_path = out_dir_path / "sim_report.json"
        json_path.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
        artifacts["json_report"] = str(json_path.resolve())

    return result
