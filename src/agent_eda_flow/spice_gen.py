"""Direct Schematic -> SPICE `.cir` Simulation Deck Generator (`agent-eda spice` / MCP `eda_export_spice`).

Extracts passive (`R`, `C`, `L`, `FB`) and semiconductor (`D`, `TVS`) networks directly from
EasyEDA Pro `.eprj3` folders, `.epro2` archives, or `.enet` netlists into standard `ngspice` / LTspice
`.cir` simulation decks:
  1. Subcircuit / neighborhood slicing (`focus_net`, BFS radius `hops=2`, stopping at supply/GND rails)
     so engineers can verify a single ADC divider, RC anti-aliasing filter, LC Buck output filter, or
     EMC Pi-filter on a 500-part industrial board without floating digital clutter;
  2. Automatic rail DC source synthesis (`VRAIL_*`) from `infer_rail_voltage` + AC/DC stimulus (`VSTIM`);
  3. Zero-ohm jumper protection (`0Ω -> 1mΩ` to prevent singular conductance matrices) & ferrite-bead
     high-frequency RL macro-modeling (`600Ω@100MHz`);
  4. Optional headless `ngspice -b` batch execution when `ngspice` is installed on `PATH`.
"""

from __future__ import annotations

import math
import re
import shutil
import subprocess
from collections import deque
from pathlib import Path
from typing import Any

from .physics_solver import GND_NETS, infer_rail_voltage, parse_eng_value

SPICE_UNSAFE_NODE_RE = re.compile(r"[^A-Za-z0-9_]+")
SCHOTTKY_RE = re.compile(r"(SS\d\d|B5819|1N5819|BAT54|MBR|SB\d|SK\d\d)", re.IGNORECASE)
TVS_24_RE = re.compile(r"(SMBJ24|SMCJ24|SMAJ24|24CA|24A)", re.IGNORECASE)
TVS_5_RE = re.compile(r"(SMAJ5|SMBJ5|PESD5|USBLC6|SRV05|TPD4E)", re.IGNORECASE)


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


def _extract_two_pin_elements(enet: dict[str, Any]) -> list[dict[str, Any]]:
    comps = enet.get("components") or {}
    elements: list[dict[str, Any]] = []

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
        pin_map = comp.get("pinInfoMap") or {}

        pins: list[tuple[str, str, str]] = []
        for pno, pinfo in sorted(pin_map.items(), key=lambda kv: str(kv[0])):
            net = str((pinfo or {}).get("net") or "").strip()
            pname = str((pinfo or {}).get("name") or "").strip()
            if net:
                pins.append((str(pno), pname, net))
        if len(pins) != 2:
            continue

        du = des.upper()
        n1, n2 = pins[0][2], pins[1][2]
        if n1 == n2:
            continue

        if re.match(r"^R\d+$", du):
            rv = parse_eng_value(val_raw or mpn, expected_kind="R")
            if rv is None:
                continue
            elements.append(
                {
                    "kind": "R",
                    "des": des,
                    "n1": n1,
                    "n2": n2,
                    "value": max(1e-3, rv),  # 0-ohm -> 1 mOhm to avoid singular SPICE matrix
                    "raw": val_raw or mpn,
                }
            )
        elif re.match(r"^C\d+$", du):
            cv = parse_eng_value(val_raw or mpn, expected_kind="C")
            if cv is None or cv <= 0:
                continue
            elements.append({"kind": "C", "des": des, "n1": n1, "n2": n2, "value": cv, "raw": val_raw or mpn})
        elif re.match(r"^(L|FB)\d+$", du):
            if du.startswith("FB") or "@100M" in (val_raw + mpn).upper():
                z100 = parse_eng_value((val_raw or mpn).split("@")[0], expected_kind="R") or 600.0
                # Equivalent parallel-damped inductor @ 100 MHz
                l_eq = z100 / (2.0 * math.pi * 100e6)
                elements.append(
                    {
                        "kind": "FB",
                        "des": des,
                        "n1": n1,
                        "n2": n2,
                        "value": l_eq,
                        "r_damp": max(50.0, z100),
                        "raw": val_raw or mpn or "600R@100MHz",
                    }
                )
            else:
                lv = parse_eng_value(val_raw or mpn, expected_kind="L") or 10e-6
                elements.append({"kind": "L", "des": des, "n1": n1, "n2": n2, "value": max(1e-9, lv), "raw": val_raw or mpn})
        elif re.match(r"^(D|TVS|ESD|ZD)\d+$", du):
            # Orient anode -> cathode if pin names hint A/K or +/-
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
            elements.append({"kind": "D", "des": des, "n1": anode, "n2": cathode, "model": model, "raw": val_raw or mpn})

    return elements


def generate_spice_deck(
    enet: dict[str, Any],
    *,
    title: str = "agent_eda_flow_subckt",
    focus_net: str | None = None,
    stim_net: str | None = None,
    hops: int = 2,
    out_cir: Path | None = None,
    run_ngspice: bool = False,
) -> dict[str, Any]:
    """Generate a ready-to-run `ngspice` / LTspice `.cir` simulation deck from `enet`."""
    all_elems = _extract_two_pin_elements(enet)

    if focus_net:
        # Neighborhood BFS around `focus_net` without crossing GND or fixed DC rails
        adj: dict[str, list[int]] = {}
        for idx, el in enumerate(all_elems):
            adj.setdefault(el["n1"], []).append(idx)
            adj.setdefault(el["n2"], []).append(idx)

        selected_idx: set[int] = set()
        visited_nets: set[str] = {focus_net}
        q: deque[tuple[str, int]] = deque([(focus_net, 0)])
        while q:
            cur_net, dist = q.popleft()
            if dist >= hops:
                continue
            for e_idx in adj.get(cur_net, []):
                selected_idx.add(e_idx)
                el = all_elems[e_idx]
                other = el["n2"] if el["n1"] == cur_net else el["n1"]
                is_rail_or_gnd = other.upper() in GND_NETS or (infer_rail_voltage(other) not in (None, 0.0))
                if other not in visited_nets and not is_rail_or_gnd:
                    visited_nets.add(other)
                    q.append((other, dist + 1))
        elems = [all_elems[i] for i in sorted(selected_idx)]
    else:
        elems = all_elems

    referenced_nets: set[str] = set()
    used_models: set[str] = set()
    body_lines: list[str] = []

    for el in elems:
        referenced_nets.add(el["n1"])
        referenced_nets.add(el["n2"])
        sn1, sn2 = _spice_node(el["n1"]), _spice_node(el["n2"])
        safe_id = re.sub(r"[^A-Za-z0-9_]", "", el["des"])
        k = el["kind"]
        if k == "R":
            body_lines.append(f"R_{safe_id} {sn1} {sn2} {_fmt_spice_val(el['value'])} ; {el['raw']}")
        elif k == "C":
            body_lines.append(f"C_{safe_id} {sn1} {sn2} {_fmt_spice_val(el['value'])} ; {el['raw']}")
        elif k == "L":
            body_lines.append(f"L_{safe_id} {sn1} {sn2} {_fmt_spice_val(el['value'])} ; {el['raw']}")
        elif k == "FB":
            mid = f"N_FB_{safe_id}"
            body_lines.append(f"R_FBDC_{safe_id} {sn1} {mid} 0.08 ; {el['raw']} DCR")
            body_lines.append(f"L_FB_{safe_id} {mid} {sn2} {_fmt_spice_val(el['value'])}")
            body_lines.append(f"R_FBDAMP_{safe_id} {mid} {sn2} {_fmt_spice_val(el['r_damp'])}")
        elif k == "D":
            used_models.add(el["model"])
            body_lines.append(f"D_{safe_id} {sn1} {sn2} {el['model']} ; {el['raw']}")

    # Synthesize DC rail sources & optional AC stimulus
    source_lines: list[str] = []
    rails_synthesized: dict[str, float] = {}
    stim_target = stim_net
    if stim_target is None and focus_net:
        # Pick a driving rail or non-GND neighbor if present, else stimulate focus_net through 50-ohm source if standalone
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

    if stim_net and stim_net not in referenced_nets:
        snode = _spice_node(stim_net)
        dc_v = infer_rail_voltage(stim_net) or 1.0
        source_lines.append(f"VSTIM {snode} 0 DC {dc_v:g} AC 1.0")

    model_defs = {
        "D_GEN": ".model D_GEN D(Is=2.52e-9 Rs=0.568 N=1.752 Cjo=4p Bv=100 Ibv=100u)",
        "D_SCHOTTKY": ".model D_SCHOTTKY D(Is=1.2e-7 Rs=0.045 N=1.06 Cjo=110p Bv=40 Ibv=1m)",
        "D_TVS24V": ".model D_TVS24V D(Is=1e-11 Rs=0.08 N=1.5 Cjo=650p Bv=27.5 Ibv=1m)",
        "D_TVS5V": ".model D_TVS5V D(Is=1e-12 Rs=0.12 N=1.4 Cjo=12p Bv=6.4 Ibv=1m)",
    }

    deck_lines = [
        f"* {title} - Auto-generated by agent-eda-flow v0.5.0 SPICE Engine",
        "* Compatible with ngspice (`ngspice -b deck.cir`) and LTspice",
        ".options rshunt=1e12 reltol=1e-3",
        "",
        "* --- Synthesized Power Rails & AC Stimulus ---",
        *(source_lines or ["* (No independent DC rail sources detected; attach external stimulus as needed)"]),
        "",
        "* --- Extracted Schematic Passive & Diode Network ---",
        *(body_lines or ["R_DUMMY N_EMPTY 0 1Meg"]),
        "",
    ]
    if used_models:
        deck_lines.append("* --- Semiconductor Device Models ---")
        for m in sorted(used_models):
            deck_lines.append(model_defs[m])
        deck_lines.append("")

    deck_lines.extend(
        [
            "* --- Standard Analyses ---",
            ".op",
            *(
                [".ac dec 50 10 100Meg"]
                if any(ln.startswith("VSTIM ") for ln in source_lines)
                else ["* .ac dec 50 10 100Meg  ; Add `AC 1.0` source or `--stim-net` to enable AC sweep"]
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

    ngspice_bin = shutil.which("ngspice")
    sim_result: dict[str, Any] = {"available": bool(ngspice_bin), "executed": False}
    if run_ngspice and ngspice_bin and out_cir is not None:
        proc = subprocess.run(
            [ngspice_bin, "-b", str(out_cir.resolve())],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        sim_result = {
            "available": True,
            "executed": True,
            "returncode": proc.returncode,
            "stdout_tail": "\n".join(proc.stdout.splitlines()[-30:]),
        }

    return {
        "ok": True,
        "title": title,
        "focus_net": focus_net,
        "stim_net": stim_target,
        "elements_exported": len(elems),
        "nets_referenced": sorted(referenced_nets),
        "rails_synthesized": rails_synthesized,
        "models_included": sorted(used_models),
        "written_cir": written_path,
        "ngspice": sim_result,
        "deck_text": deck_text,
    }
