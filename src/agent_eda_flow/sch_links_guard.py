"""Declarative pin-link expansion and schematic RC/interface topology guards.

Provides two clean-room, deterministic utilities for ``agent-eda-flow/sch-compose/v1``
and EasyEDA Pro / normalized netlist audits:

1. ``expand_pin_links(spec)``: expands concise ``spec["links"]`` passive-branch
   declarations (parallel shunts and series chains) into standard ``parts`` entries
   and owner-block placements/attachments without mutating the caller's ``spec``.
2. ``audit_rc_and_interface_topology(source)``: inspects normalized netlist dicts,
   EasyEDA ``.enet`` dicts, ``sch-compose/v1`` / ``draw-sch`` dicts, ``.eprj3``/``.epro2``
   paths, or objects exposing ``.components`` / ``.nets`` for four common electrical
   topology defects:
     - ``G_SCH_TOPO_FILTER_ORDER``
     - ``G_SCH_TOPO_TYPEC_CC_SHORT`` / ``G_SCH_TOPO_TYPEC_CC_MISSING_PULLDOWN``
     - ``G_SCH_TOPO_USB_VBUS_CAP`` / ``G_SCH_TOPO_USB_FS_PULLUP``
     - ``G_SCH_TOPO_XTAL_LOAD``
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Constants & Classifiers
# ---------------------------------------------------------------------------

_ROOT_PIN_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_]*)\.([A-Za-z0-9_]+)$")
_CAP_REF_RE = re.compile(r"^C\d+[A-Z]?$", re.IGNORECASE)
_RES_REF_RE = re.compile(r"^(?:R|RN)\d+[A-Z]?$", re.IGNORECASE)
_BEAD_IND_REF_RE = re.compile(r"^(?:FB|L)\d+[A-Z]?$", re.IGNORECASE)
_XTAL_REF_RE = re.compile(r"^(?:Y|X)\d+[A-Z]?$", re.IGNORECASE)
_CONN_REF_RE = re.compile(r"^(?:J|CN|CON|P|USB|TYPEC|USBC)\d+[A-Z]?$", re.IGNORECASE)

_GROUND_NET_RE = re.compile(
    r"^(?:(?:[A-Z]+_)?(?:GND|VSS)(?:_[A-Z0-9]+|\d+)?|(?:A|D|P|C|S|T|IO|RF|SYS|ISO)?"
    r"(?:GND|VSS)(?:_[A-Z0-9]+|\d+)?|EARTH|PE)$",
    re.IGNORECASE,
)
_NC_NET_RE = re.compile(r"^(?:D?NC(?:\d+|_[A-Z0-9]+)?|N/C|-|~)$", re.IGNORECASE)
_ANA_RF_PWR_PIN_RE = re.compile(
    r"^(?:AVDD|VDDA|VDD_?RF|TVDD|VDD_?ANA|AVCC|VCCA|RF_?VDD|VDD_?PLL|"
    r"PVDD_?RF|VDD3P3_?RF|VDD_?DAC|VDD_?ADC)(?:_[A-Z0-9]+|\d+)?$",
    re.IGNORECASE,
)
_USB_VBUS_PIN_RE = re.compile(r"^VBUS(?:_[A-Z0-9]+|\d+)?$", re.IGNORECASE)
_USB_DP_PIN_RE = re.compile(r"^(?:D\+|DP\d*|USB_?D\+|USB_?DP|D_?P)(?:_[A-Z0-9]+)?$", re.IGNORECASE)
_USB_DATA_PIN_RE = re.compile(
    r"^(?:D[+-]|D[PM]\d*|USB_?D[+-]|USB_?D[PM]|D_?[PM])(?:_[A-Z0-9]+)?$",
    re.IGNORECASE,
)
_USB_TYPEC_HINT_RE = re.compile(r"(?:TYPE[-_ ]?C|USB[-_ ]?C|TYPEC|USBC)", re.IGNORECASE)
_USB_CONN_HINT_RE = re.compile(
    r"(?:USB|TYPE[-_ ]?C|USB[-_ ]?C|MICRO[-_ ]?USB|MINI[-_ ]?USB|TYPE[-_ ]?A)",
    re.IGNORECASE,
)
_PD_IC_HINT_RE = re.compile(
    r"(?:\bPD\b|PD_?CTRL|TYPE.?C.?CTRL|FUSB\d|STUSB\d|TPS659\d|TPS257\d|"
    r"CH224|HUSB\d|IP27\d|TUSB320|TUSB422|CYPD\d|VL10\d|PTN51|WUSB38|TCPC|CC_CTRL)",
    re.IGNORECASE,
)
_USB_INTERNAL_PULLUP_RE = re.compile(
    r"(?:STM32|ESP32[-_ ]?(?:S2|S3|C3|P4)|RP2040|CH340|CP210|FT232|FT2232|"
    r"CH32V|NRF52840|ATMEGA32U|USB_?HUB|SL2\.1|GL850)",
    re.IGNORECASE,
)
_XTAL_HINT_RE = re.compile(r"(?:MHZ|KHZ|XTAL|CRYSTAL|OSC)", re.IGNORECASE)
_ACTIVE_OSC_PIN_RE = re.compile(r"^(?:VDD|VCC|OE|EN|CLKOUT|OUT|STBY)$", re.IGNORECASE)
_XTAL_GND_PIN_NAME_RE = re.compile(r"^(?:GND|SHIELD|CASE|NC|DNC|VSS)\d*$", re.IGNORECASE)
_BEAD_MPN_HINT_RE = re.compile(r"(?:FERRITE|BEAD|BLM\d)", re.IGNORECASE)

_GROUND_OR_NC_CHAIN_BLOCKLIST = frozenset(
    {"GND", "AGND", "DGND", "PGND", "CGND", "SGND", "VSS", "VSSA", "AVSS", "DVSS", "NC", "DNC", "-", "~"}
)
_SERIES_AUTO_NET_SENTINELS = frozenset({"", "~", "SERIES"})

_CAP_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9.])(?:(\d+(?:\.\d+)?)\s*(pF|nF|uF|µF|μF|mF|p|n|u)(?![A-Za-z])"
    r"|(\d+)([pnuµμ])(\d+)(?![A-Za-z0-9]))",
    re.IGNORECASE,
)
_RES_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9.])(?:(\d+(?:\.\d+)?)\s*(MΩ|kΩ|KΩ|Ω|Mohm|kohm|ohm|M|k|K|R)(?![A-Za-z])"
    r"|(\d+)([RkKM])(\d+)(?![A-Za-z0-9]))"
)
_RES_PLAIN_NUM_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*$")

_SEVERITY_ORDER = {"ERROR": 0, "WARN": 1, "INFO": 2}
_USB_VBUS_MAX_PF = 10_000_000.0  # 10 uF in pF (USB 2.0 spec)
_TYPEC_CC_MIN_OHM = 4700.0
_TYPEC_CC_MAX_OHM = 5600.0
_USB_FS_PULLUP_MIN_OHM = 1300.0
_USB_FS_PULLUP_MAX_OHM = 1800.0
_XTAL_LOAD_MAX_MISMATCH = 0.20


def _is_ground_net(net: str) -> bool:
    s = str(net or "").strip()
    return bool(s) and bool(_GROUND_NET_RE.match(s))


def _is_nc_net(net: str) -> bool:
    s = str(net or "").strip()
    return (not s) or bool(_NC_NET_RE.match(s))


def _is_ground_or_nc_rail(net: str) -> bool:
    s = str(net or "").strip()
    return (not s) or (s.upper() in _GROUND_OR_NC_CHAIN_BLOCKLIST) or _is_ground_net(s) or _is_nc_net(s)


def _infer_passive_symbol_and_footprint(ref: str) -> tuple[str, str]:
    up = ref.strip().upper()
    if up.startswith("FB"):
        return ("IND", "L0603")
    if up.startswith("TVS") or up.startswith("ESD"):
        return ("DIODE", "SOD-323")
    if up.startswith("LED"):
        return ("LED", "LED0603")
    if up.startswith("C"):
        return ("CAP", "C0402")
    if up.startswith("R"):
        return ("RES", "R0402")
    if up.startswith("L"):
        return ("IND", "L0603")
    if up.startswith("D"):
        return ("DIODE", "SOD-323")
    if up.startswith("F"):
        return ("FUSE", "F0603")
    return ("RES", "R0402")


def _parse_capacitance_pf(text: str) -> float | None:
    """Parse a capacitor value string into picofarads (pF), or ``None`` if unrecognized."""
    s = str(text or "").strip()
    if not s:
        return None
    m = _CAP_TOKEN_RE.search(s)
    if not m:
        return None
    if m.group(1) is not None:
        num = float(m.group(1))
        unit = m.group(2).lower()
    else:
        num = float(f"{m.group(3)}.{m.group(5)}")
        unit = m.group(4).lower()
    unit_norm = unit.replace("µ", "u").replace("μ", "u")
    if unit_norm in {"pf", "p"}:
        return num
    if unit_norm in {"nf", "n"}:
        return num * 1_000.0
    if unit_norm in {"uf", "u"}:
        return num * 1_000_000.0
    if unit_norm == "mf":
        return num * 1_000_000_000.0
    return None


def _parse_resistance_ohm(text: str) -> float | None:
    """Parse a resistor value string into ohms, or ``None`` if unrecognized."""
    s = str(text or "").strip()
    if not s:
        return None
    m = _RES_TOKEN_RE.search(s)
    if m:
        if m.group(1) is not None:
            num = float(m.group(1))
            unit = m.group(2)
        else:
            num = float(f"{m.group(3)}.{m.group(5)}")
            unit = m.group(4)
        u = unit.lower().replace("ω", "").replace("ohm", "")
        if u in {"", "r"}:
            return num
        if u == "k":
            return num * 1_000.0
        if u == "m":
            return num * 1_000_000.0
        return None
    m_plain = _RES_PLAIN_NUM_RE.match(s)
    if m_plain:
        return float(m_plain.group(1))
    return None


def _format_pf(pf: float) -> str:
    if pf >= 1_000_000.0:
        return f"{pf / 1_000_000.0:g}uF"
    if pf >= 1_000.0:
        return f"{pf / 1_000.0:g}nF"
    return f"{pf:g}pF"


def _format_ohm(ohm: float) -> str:
    if ohm >= 1_000_000.0:
        return f"{ohm / 1_000_000.0:g}MΩ"
    if ohm >= 1_000.0:
        return f"{ohm / 1_000.0:g}kΩ"
    return f"{ohm:g}Ω"


# ---------------------------------------------------------------------------
# Public API 1: Declarative Pin-Link Expander (`expand_pin_links`)
# ---------------------------------------------------------------------------


def _collect_item_refs(item: dict[str, Any]) -> list[str]:
    itype = str(item.get("type", "")).lower().strip()
    refs: list[str] = []
    if itype == "series_chain":
        if isinstance(item.get("start_part"), dict) and item["start_part"].get("ref"):
            refs.append(str(item["start_part"]["ref"]))
        refs.extend(str(r) for r in (item.get("refs") or []))
        for sh in item.get("shunts") or []:
            if "refs" in sh:
                refs.extend(str(r) for r in (sh.get("refs") or []))
            elif "ref" in sh:
                refs.append(str(sh["ref"]))
        if isinstance(item.get("end_part"), dict) and item["end_part"].get("ref"):
            refs.append(str(item["end_part"]["ref"]))
    elif itype in {"cap_comb", "shunt_array"}:
        refs.extend(str(r) for r in (item.get("refs") or []))
    elif itype == "divider":
        if item.get("top_ref"):
            refs.append(str(item["top_ref"]))
        if item.get("bot_ref"):
            refs.append(str(item["bot_ref"]))
        if item.get("shunt_cap"):
            refs.append(str(item["shunt_cap"]))
    elif itype in {"ic_fanout", "butterfly_fanout"}:
        if item.get("ref"):
            refs.append(str(item["ref"]))
        for att in item.get("attachments") or []:
            if "ref" in att:
                refs.append(str(att["ref"]))
            for sh in att.get("shunts") or []:
                if "ref" in sh:
                    refs.append(str(sh["ref"]))
    elif itype == "esd_column":
        raw_esd_refs = item.get("refs") if item.get("refs") is not None else ([item["ref"]] if item.get("ref") else [])
        refs.extend(str(r) for r in raw_esd_refs)
    elif itype == "place":
        if item.get("ref"):
            refs.append(str(item["ref"]))
    elif itype in {"cell_row", "cell_grid"}:
        for cell in item.get("cells") or []:
            refs.extend(_collect_item_refs(cell))
    elif itype == "group":
        for sub in item.get("items") or []:
            refs.extend(_collect_item_refs(sub))
    return refs


def _find_owner_block_and_item(
    blocks: list[dict[str, Any]],
    root_ref: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str | None]:
    """Find ``(block, fanout_item, items_key)`` containing ``root_ref``."""
    for blk in blocks:
        if not isinstance(blk, dict):
            continue
        items_key = "items" if "items" in blk else ("groups" if "groups" in blk else None)
        found_in_block = False
        fanout_item: dict[str, Any] | None = None

        blk_parts = blk.get("parts")
        if isinstance(blk_parts, list) and root_ref in [str(r) for r in blk_parts]:
            found_in_block = True

        if items_key is not None and isinstance(blk.get(items_key), list):
            for it in blk[items_key]:
                if not isinstance(it, dict):
                    continue
                if root_ref in _collect_item_refs(it):
                    found_in_block = True
                if str(it.get("type", "")).lower().strip() in {"ic_fanout", "butterfly_fanout"} and str(
                    it.get("ref", "")
                ) == root_ref:
                    fanout_item = it
                    found_in_block = True
        if found_in_block:
            return (blk, fanout_item, items_key)
    return (None, None, None)


def _infer_far_pin(near_pin: str, explicit_far_pin: str | None, ref: str, row_idx: int) -> str:
    if explicit_far_pin is not None and str(explicit_far_pin).strip():
        far = str(explicit_far_pin).strip()
        if far == near_pin:
            raise ValueError(f"Link row {row_idx} part {ref!r} near_pin and far_pin cannot match ({near_pin!r})")
        return far
    if near_pin == "1":
        return "2"
    if near_pin == "2":
        return "1"
    raise ValueError(
        f"Link row {row_idx} part {ref!r} uses non-standard near_pin {near_pin!r}; specify explicit far_pin"
    )


def _parse_root_pin(raw_pin: Any, row_idx: int) -> tuple[str, str]:
    text = str(raw_pin or "").strip()
    m = _ROOT_PIN_RE.match(text)
    if not m:
        raise ValueError(f"Link row {row_idx} has invalid ROOT.PIN syntax: {raw_pin!r}")
    return (m.group(1), m.group(2))


def _parse_link_element(raw_elem: Any, row_idx: int, elem_idx: int) -> dict[str, Any]:
    if isinstance(raw_elem, (list, tuple)):
        if len(raw_elem) < 3 or len(raw_elem) > 6:
            raise ValueError(
                f"Link row {row_idx} element {elem_idx} must have 3..6 fields "
                "[ref, lcsc, value, far_net?, near_pin?, footprint?]"
            )
        ref = str(raw_elem[0] or "").strip()
        lcsc = str(raw_elem[1] or "").strip()
        value = str(raw_elem[2] or "").strip()
        far_raw = raw_elem[3] if len(raw_elem) >= 4 else None
        near_pin = str(raw_elem[4]).strip() if len(raw_elem) >= 5 and raw_elem[4] is not None else "1"
        footprint = str(raw_elem[5]).strip() if len(raw_elem) >= 6 and raw_elem[5] is not None else ""
        if not ref:
            raise ValueError(f"Link row {row_idx} element {elem_idx} has empty component ref")
        if not lcsc:
            raise ValueError(f"Link row {row_idx} part {ref!r} has empty LCSC code")
        if not value:
            raise ValueError(f"Link row {row_idx} part {ref!r} has empty value")
        far_pin = _infer_far_pin(near_pin, None, ref, row_idx)
        symbol, default_fp = _infer_passive_symbol_and_footprint(ref)
        return {
            "ref": ref,
            "lcsc": lcsc,
            "value": value,
            "far_raw": far_raw,
            "near_pin": near_pin,
            "far_pin": far_pin,
            "symbol": symbol,
            "footprint": footprint or default_fp,
            "mpn": "",
            "dir": None,
        }
    raise ValueError(f"Link row {row_idx} element {elem_idx} must be a list/tuple, got {type(raw_elem).__name__}")


def _parse_link_row(row: Any, row_idx: int) -> tuple[str, str, list[dict[str, Any]]]:
    if isinstance(row, dict):
        root_ref, root_pin = _parse_root_pin(row.get("pin"), row_idx)
        ref = str(row.get("ref") or "").strip()
        lcsc = str(row.get("lcsc") or "").strip()
        value = str(row.get("value") or "").strip()
        if not ref:
            raise ValueError(f"Link row {row_idx} dict entry has empty component ref")
        if not lcsc:
            raise ValueError(f"Link row {row_idx} part {ref!r} has empty LCSC code")
        if not value:
            raise ValueError(f"Link row {row_idx} part {ref!r} has empty value")
        near_pin = str(row.get("near_pin") if row.get("near_pin") is not None else "1").strip()
        far_pin = _infer_far_pin(near_pin, row.get("far_pin"), ref, row_idx)
        far_raw = row.get("to") if "to" in row else row.get("far_net")
        default_sym, default_fp = _infer_passive_symbol_and_footprint(ref)
        elem = {
            "ref": ref,
            "lcsc": lcsc,
            "value": value,
            "far_raw": far_raw,
            "near_pin": near_pin,
            "far_pin": far_pin,
            "symbol": row.get("symbol") or default_sym,
            "footprint": str(row.get("footprint") or "").strip() or default_fp,
            "mpn": str(row.get("mpn") or "").strip(),
            "dir": row.get("dir"),
        }
        return (root_ref, root_pin, [elem])

    if isinstance(row, (list, tuple)):
        if len(row) < 2:
            raise ValueError(f"Link row {row_idx} must contain [ROOT.PIN, elem1, ...]")
        root_ref, root_pin = _parse_root_pin(row[0], row_idx)
        elems = [_parse_link_element(el, row_idx, idx) for idx, el in enumerate(row[1:], start=1)]
        return (root_ref, root_pin, elems)

    raise ValueError(f"Link row {row_idx} must be a list/tuple or dict, got {type(row).__name__}")


def expand_pin_links(spec: dict[str, Any]) -> dict[str, Any]:
    """Expand declarative ``spec["links"]`` branches into a deep-copied ``sch-compose/v1`` dict.

    Input ``spec`` is never mutated. When ``"links"`` is missing or empty, returns a
    backward-compatible deep copy with zero added parts and a summary ``_links_expansion``
    metadata object.
    """
    if not isinstance(spec, dict):
        raise ValueError(f"spec must be a dict, got {type(spec).__name__}")

    out = copy.deepcopy(spec)
    raw_links = out.get("links")
    if raw_links is None or raw_links == []:
        out["_links_expansion"] = {
            "link_rows": 0,
            "added_parts": 0,
            "added_refs": [],
            "created_nets": [],
            "entries": [],
        }
        return out
    if not isinstance(raw_links, list):
        raise ValueError(f"spec['links'] must be a list, got {type(raw_links).__name__}")

    parts_list = out.get("parts")
    if parts_list is None:
        parts_list = []
        out["parts"] = parts_list
    if not isinstance(parts_list, list):
        raise ValueError("spec['parts'] must be a list")

    parts_by_id: dict[str, dict[str, Any]] = {}
    used_nets: set[str] = set()
    for part in parts_list:
        if not isinstance(part, dict):
            continue
        pid = str(part.get("id") or part.get("ref") or "").strip()
        if pid:
            parts_by_id[pid] = part
        ppins = part.get("pins")
        if isinstance(ppins, dict):
            for pnet in ppins.values():
                s_net = str(pnet or "").strip()
                if s_net:
                    used_nets.add(s_net)

    block_key = "modules" if isinstance(out.get("modules"), list) and out.get("modules") else "blocks"
    blocks = out.get(block_key) if isinstance(out.get(block_key), list) else []

    added_refs: list[str] = []
    created_nets: list[str] = []
    entries: list[dict[str, Any]] = []
    synth_counter: dict[tuple[str, str], int] = {}

    def _next_series_net(root_ref: str, root_pin: str) -> str:
        key = (root_ref, root_pin)
        idx = synth_counter.get(key, 0) + 1
        while True:
            cand = f"LINK_{root_ref}_{root_pin}_{idx}"
            if cand not in used_nets:
                synth_counter[key] = idx
                used_nets.add(cand)
                created_nets.append(cand)
                return cand
            idx += 1

    for row_idx, raw_row in enumerate(raw_links, start=1):
        root_ref, root_pin, elems = _parse_link_row(raw_row, row_idx)

        root_part = parts_by_id.get(root_ref)
        if root_part is not None:
            root_pins = root_part.setdefault("pins", {})
            existing_root_net = str(root_pins.get(root_pin) or "").strip()
            if existing_root_net and not _is_nc_net(existing_root_net):
                root_net = existing_root_net
            else:
                root_net = f"LINK_{root_ref}_{root_pin}"
                root_pins[root_pin] = root_net
                if root_net not in used_nets:
                    used_nets.add(root_net)
                    created_nets.append(root_net)
        else:
            root_net = f"LINK_{root_ref}_{root_pin}"
            if root_net not in used_nets:
                used_nets.add(root_net)
                created_nets.append(root_net)

        chain_records: list[dict[str, Any]] = []
        current_net = root_net
        for elem_idx, elem in enumerate(elems):
            ref = elem["ref"]
            if ref in parts_by_id:
                raise ValueError(f"Duplicate component ref {ref!r} in link row {row_idx}")

            far_raw = elem["far_raw"]
            far_str = "" if far_raw is None else str(far_raw).strip()
            is_auto_series = far_str.upper() in _SERIES_AUTO_NET_SENTINELS
            is_last = elem_idx == len(elems) - 1

            if is_auto_series:
                if is_last:
                    raise ValueError(
                        f"Link row {row_idx} ({root_ref}.{root_pin}) terminal part {ref!r} "
                        "requires a non-empty far net"
                    )
                far_net = _next_series_net(root_ref, root_pin)
            else:
                far_net = far_str
                if (not is_last) and _is_ground_or_nc_rail(far_net):
                    raise ValueError(
                        f"Cannot chain a series component off ground/NC rail {far_net!r} "
                        f"after {ref!r} (row {row_idx}, root {root_ref}.{root_pin})"
                    )
                if far_net not in used_nets:
                    used_nets.add(far_net)

            near_pin = elem["near_pin"]
            far_pin = elem["far_pin"]
            new_part: dict[str, Any] = {
                "id": ref,
                "symbol": elem["symbol"],
                "footprint": elem["footprint"],
                "lcsc": elem["lcsc"],
                "value": elem["value"],
                "displayValue": True,
                "pins": {near_pin: current_net, far_pin: far_net},
            }
            if elem["mpn"]:
                new_part["mpn"] = elem["mpn"]

            parts_list.append(new_part)
            parts_by_id[ref] = new_part
            added_refs.append(ref)
            chain_records.append(
                {
                    "ref": ref,
                    "near_pin": near_pin,
                    "near_net": current_net,
                    "far_pin": far_pin,
                    "far_net": far_net,
                    "dir": elem["dir"],
                }
            )
            current_net = far_net

        # Place generated parts into the same block/module as root_ref
        blk, fanout_item, items_key = _find_owner_block_and_item(blocks, root_ref)
        block_title = str(blk.get("title") or "") if blk is not None else None
        if blk is not None:
            if isinstance(blk.get("parts"), list):
                existing_blk_parts = {str(r) for r in blk["parts"]}
                for rec in chain_records:
                    if rec["ref"] not in existing_blk_parts:
                        blk["parts"].append(rec["ref"])
                        existing_blk_parts.add(rec["ref"])

            if fanout_item is not None:
                atts = fanout_item.setdefault("attachments", [])
                if len(chain_records) == 1:
                    rec = chain_records[0]
                    sdir = rec["dir"] or ("down" if _is_ground_net(rec["far_net"]) else "up")
                    atts.append(
                        {
                            "kind": "shunt",
                            "pin": root_pin,
                            "ref": rec["ref"],
                            "to": rec["far_net"],
                            "dir": sdir,
                        }
                    )
                elif len(chain_records) == 2:
                    head, tail = chain_records[0], chain_records[1]
                    tdir = tail["dir"] or ("down" if _is_ground_net(tail["far_net"]) else "up")
                    atts.append(
                        {
                            "kind": "series",
                            "pin": root_pin,
                            "ref": head["ref"],
                            "out_net": head["far_net"],
                            "shunts": [
                                {
                                    "ref": tail["ref"],
                                    "to": tail["far_net"],
                                    "dir": tdir,
                                }
                            ],
                        }
                    )
                else:
                    head = chain_records[0]
                    tail = chain_records[-1]
                    mid_recs = chain_records[1:-1]
                    atts.append(
                        {
                            "kind": "series",
                            "pin": root_pin,
                            "ref": head["ref"],
                            "out_net": head["far_net"],
                            "shunts": [],
                        }
                    )
                    if items_key is not None and isinstance(blk.get(items_key), list):
                        for rec in [*mid_recs, tail]:
                            blk[items_key].append({"type": "place", "ref": rec["ref"]})
            elif items_key is not None and isinstance(blk.get(items_key), list):
                for rec in chain_records:
                    blk[items_key].append({"type": "place", "ref": rec["ref"]})
                if isinstance(blk.get("connect"), list):
                    blk["connect"].append([f"{root_ref}.{root_pin}", f"{chain_records[0]['ref']}.{chain_records[0]['near_pin']}"])
                    for prev_r, next_r in zip(chain_records, chain_records[1:], strict=False):
                        blk["connect"].append([f"{prev_r['ref']}.{prev_r['far_pin']}", f"{next_r['ref']}.{next_r['near_pin']}"])

        entries.append(
            {
                "root": f"{root_ref}.{root_pin}",
                "root_net": root_net,
                "block": block_title,
                "chain": [
                    {
                        "ref": r["ref"],
                        "near_pin": r["near_pin"],
                        "near_net": r["near_net"],
                        "far_pin": r["far_pin"],
                        "far_net": r["far_net"],
                    }
                    for r in chain_records
                ],
            }
        )

    out.pop("links", None)
    out["_links_expansion"] = {
        "link_rows": len(raw_links),
        "added_parts": len(added_refs),
        "added_refs": added_refs,
        "created_nets": created_nets,
        "entries": entries,
    }
    return out


# ---------------------------------------------------------------------------
# Public API 2: RC & Interface Topology Guard (`audit_rc_and_interface_topology`)
# ---------------------------------------------------------------------------


@dataclass
class _NormPin:
    num: str
    name: str
    net: str


@dataclass
class _NormComp:
    ref: str
    value: str = ""
    mpn: str = ""
    footprint: str = ""
    pins: dict[str, _NormPin] = field(default_factory=dict)
    props: dict[str, Any] = field(default_factory=dict)


def _normalize_pin_entry(pin_no: str, raw_val: Any, sym_pin_names: dict[str, str]) -> _NormPin:
    pno = str(pin_no).strip()
    if isinstance(raw_val, dict):
        net = str(raw_val.get("net") or raw_val.get("padNet") or "").strip()
        name = str(raw_val.get("name") or sym_pin_names.get(pno) or "").strip()
        return _NormPin(num=pno, name=name, net=net)
    if isinstance(raw_val, str):
        return _NormPin(num=pno, name=sym_pin_names.get(pno, ""), net=raw_val.strip())
    net = str(getattr(raw_val, "net", "") or "").strip()
    name = str(getattr(raw_val, "name", "") or sym_pin_names.get(pno) or "").strip()
    return _NormPin(num=pno, name=name, net=net)


def _build_nets_index(
    comps: dict[str, _NormComp],
    extra_nets: Any = None,
) -> dict[str, list[tuple[str, str, str]]]:
    nets: dict[str, list[tuple[str, str, str]]] = {}
    seen: set[tuple[str, str, str]] = set()

    for comp in comps.values():
        for pin in comp.pins.values():
            if not pin.net or _is_nc_net(pin.net):
                continue
            key = (pin.net, comp.ref, pin.num)
            if key not in seen:
                seen.add(key)
                nets.setdefault(pin.net, []).append((comp.ref, pin.num, pin.name))

    if isinstance(extra_nets, dict):
        for net_name, plist in extra_nets.items():
            net_s = str(net_name or "").strip()
            if not net_s or _is_nc_net(net_s) or not isinstance(plist, (list, tuple)):
                continue
            for item in plist:
                if isinstance(item, dict):
                    ref = str(item.get("ref") or "").strip()
                    pno = str(item.get("pin") or item.get("num") or "").strip()
                    pname = str(item.get("name") or "").strip()
                elif isinstance(item, (list, tuple)) and len(item) >= 2:
                    ref = str(item[0] or "").strip()
                    pno = str(item[1] or "").strip()
                    pname = str(item[2] or "").strip() if len(item) >= 3 else ""
                else:
                    continue
                if not ref:
                    continue
                if ref not in comps:
                    comps[ref] = _NormComp(ref=ref)
                comp = comps[ref]
                if pno and pno not in comp.pins:
                    comp.pins[pno] = _NormPin(num=pno, name=pname, net=net_s)
                key = (net_s, ref, pno)
                if key not in seen:
                    seen.add(key)
                    nets.setdefault(net_s, []).append((ref, pno, pname))

    return nets


def _normalize_source(source: Any) -> tuple[dict[str, _NormComp], dict[str, list[tuple[str, str, str]]]]:
    if isinstance(source, (Path, str)):
        from .eprj3_parser import extract_enet_from_project

        source = extract_enet_from_project(Path(source))

    comps: dict[str, _NormComp] = {}
    extra_nets: Any = None

    if isinstance(source, dict):
        if "components" in source:
            raw_comps = source["components"]
            extra_nets = source.get("nets")
            if isinstance(raw_comps, list):
                for c in raw_comps:
                    if not isinstance(c, dict):
                        continue
                    ref = str(c.get("ref") or c.get("id") or c.get("designator") or "").strip()
                    if not ref:
                        continue
                    props = dict(c.get("props") or {})
                    raw_pins = c.get("pins") or c.get("pinInfoMap") or {}
                    pins: dict[str, _NormPin] = {}
                    if isinstance(raw_pins, dict):
                        for pno, pval in raw_pins.items():
                            pins[str(pno)] = _normalize_pin_entry(str(pno), pval, {})
                    comps[ref] = _NormComp(
                        ref=ref,
                        value=str(c.get("value") or props.get("Value") or "").strip(),
                        mpn=str(c.get("mpn") or props.get("Manufacturer Part") or "").strip(),
                        footprint=str(c.get("footprint") or props.get("FootprintName") or "").strip(),
                        pins=pins,
                        props={**c, **props},
                    )
            elif isinstance(raw_comps, dict):
                # EasyEDA `.enet` format: {cid: {"props": {...}, "pinInfoMap": {...}}}
                for cid, c in raw_comps.items():
                    if not isinstance(c, dict):
                        continue
                    props = dict(c.get("props") or {})
                    ref = str(
                        props.get("Designator") or c.get("ref") or c.get("designator") or cid
                    ).strip()
                    if not ref:
                        continue
                    raw_pins = c.get("pinInfoMap") or c.get("pins") or {}
                    pins = {}
                    if isinstance(raw_pins, dict):
                        for pno, pval in raw_pins.items():
                            pins[str(pno)] = _normalize_pin_entry(str(pno), pval, {})
                    comps[ref] = _NormComp(
                        ref=ref,
                        value=str(props.get("Value") or c.get("value") or "").strip(),
                        mpn=str(props.get("Manufacturer Part") or c.get("mpn") or "").strip(),
                        footprint=str(props.get("FootprintName") or c.get("footprint") or "").strip(),
                        pins=pins,
                        props=props,
                    )
        elif "parts" in source and isinstance(source["parts"], list):
            # `sch-compose/v1` / `draw-sch` dict
            extra_nets = source.get("nets")
            for p in source["parts"]:
                if not isinstance(p, dict):
                    continue
                ref = str(p.get("id") or p.get("ref") or "").strip()
                if not ref:
                    continue
                sym = p.get("symbol")
                sym_pin_names: dict[str, str] = {}
                sym_name = ""
                if isinstance(sym, dict):
                    sym_name = str(sym.get("name") or "")
                    for sp in sym.get("pins") or []:
                        if isinstance(sp, dict) and sp.get("num") is not None:
                            sym_pin_names[str(sp["num"])] = str(sp.get("name") or "").strip()
                elif isinstance(sym, str):
                    sym_name = sym
                fp_raw = p.get("footprint")
                fp_str = str(fp_raw.get("name") or "") if isinstance(fp_raw, dict) else str(fp_raw or "")
                raw_pins = p.get("pins") or {}
                pins = {}
                if isinstance(raw_pins, dict):
                    for pno, pval in raw_pins.items():
                        pins[str(pno)] = _normalize_pin_entry(str(pno), pval, sym_pin_names)
                comps[ref] = _NormComp(
                    ref=ref,
                    value=str(p.get("value") or sym_name).strip(),
                    mpn=str(p.get("mpn") or p.get("ic") or sym_name).strip(),
                    footprint=fp_str.strip(),
                    pins=pins,
                    props=dict(p),
                )
        elif "nets" in source and isinstance(source["nets"], dict):
            extra_nets = source["nets"]
        else:
            raise ValueError(
                "Unsupported netlist dict format: expected 'components', 'parts', or 'nets' key"
            )
    elif hasattr(source, "components") or hasattr(source, "nets"):
        raw_comps = getattr(source, "components", None) or []
        extra_nets = getattr(source, "nets", None)
        comp_iter = raw_comps.values() if isinstance(raw_comps, dict) else raw_comps
        for c in comp_iter:
            ref = str(
                getattr(c, "ref", "") or getattr(c, "designator", "") or getattr(c, "id", "")
            ).strip()
            if not ref:
                continue
            pins = {}
            raw_pins = getattr(c, "pins", None)
            if isinstance(raw_pins, dict):
                for pno, pval in raw_pins.items():
                    pins[str(pno)] = _normalize_pin_entry(str(pno), pval, {})
            else:
                raw_pads = getattr(c, "pads", None) or []
                for pad in raw_pads:
                    pno = str(getattr(pad, "num", "") or "").strip()
                    if pno:
                        pins[pno] = _NormPin(
                            num=pno,
                            name=str(getattr(pad, "name", "") or "").strip(),
                            net=str(getattr(pad, "net", "") or "").strip(),
                        )
            fp_attr = getattr(c, "footprint", None) or getattr(c, "footprint_name", "")
            comps[ref] = _NormComp(
                ref=ref,
                value=str(getattr(c, "value", "") or "").strip(),
                mpn=str(getattr(c, "mpn", "") or "").strip(),
                footprint=str(fp_attr or "").strip(),
                pins=pins,
            )
    else:
        raise ValueError(
            f"Unsupported source type {type(source).__name__}; expected dict, path, or netlist object"
        )

    nets = _build_nets_index(comps, extra_nets)
    return (comps, nets)


def _is_cap(comp: _NormComp) -> bool:
    return bool(_CAP_REF_RE.match(comp.ref))


def _is_res(comp: _NormComp) -> bool:
    return bool(_RES_REF_RE.match(comp.ref))


def _is_bead_or_inductor(comp: _NormComp) -> bool:
    if len(comp.pins) != 2:
        return False
    if _BEAD_IND_REF_RE.match(comp.ref):
        return True
    meta = f"{comp.mpn} {comp.value}"
    return bool(_BEAD_MPN_HINT_RE.search(meta))


def _is_crystal(comp: _NormComp) -> bool:
    if not _XTAL_REF_RE.match(comp.ref):
        return False
    if len(comp.pins) not in {2, 4}:
        return False
    meta = f"{comp.value} {comp.mpn} {comp.footprint}"
    if not _XTAL_HINT_RE.search(meta):
        return False
    # Exclude active canned oscillators with power/output pins
    if any(_ACTIVE_OSC_PIN_RE.match(p.name) for p in comp.pins.values() if p.name):
        return False
    return True


def _is_pd_controller_ic(comp: _NormComp) -> bool:
    if not comp.ref.upper().startswith("U"):
        return False
    meta = f"{comp.mpn} {comp.value}"
    return bool(_PD_IC_HINT_RE.search(meta))


def _is_usb_typec(comp: _NormComp) -> bool:
    if _is_pd_controller_ic(comp):
        return False
    meta = f"{comp.mpn} {comp.footprint} {comp.value}"
    if _USB_TYPEC_HINT_RE.search(meta):
        return True
    if not _CONN_REF_RE.match(comp.ref):
        return False
    has_cc1 = any(p.name.upper() == "CC1" or p.num.upper() == "A5" for p in comp.pins.values())
    has_cc2 = any(p.name.upper() == "CC2" or p.num.upper() == "B5" for p in comp.pins.values())
    return has_cc1 and has_cc2


def _is_usb_connector(comp: _NormComp) -> bool:
    if _is_usb_typec(comp):
        return True
    if comp.ref.upper().startswith("U") and not _CONN_REF_RE.match(comp.ref):
        return False
    meta = f"{comp.mpn} {comp.footprint} {comp.value}"
    if _USB_CONN_HINT_RE.search(meta):
        return True
    if _CONN_REF_RE.match(comp.ref):
        has_vbus = any(_USB_VBUS_PIN_RE.match(p.name) for p in comp.pins.values() if p.name)
        has_data = any(_USB_DATA_PIN_RE.match(p.name) for p in comp.pins.values() if p.name)
        return has_vbus and has_data
    return False


def _other_pin_net(comp: _NormComp, current_net: str) -> str | None:
    if len(comp.pins) != 2:
        return None
    pin_nets = [p.net for p in comp.pins.values()]
    if current_net not in pin_nets:
        return None
    for n in pin_nets:
        if n != current_net:
            return n
    return None


def _shunt_caps_to_gnd(
    net_name: str,
    comps: dict[str, _NormComp],
    nets: dict[str, list[tuple[str, str, str]]],
) -> list[_NormComp]:
    found: list[_NormComp] = []
    seen: set[str] = set()
    for ref, _pno, _pname in nets.get(net_name, []):
        if ref in seen:
            continue
        comp = comps.get(ref)
        if comp is None or not _is_cap(comp):
            continue
        other = _other_pin_net(comp, net_name)
        if other and _is_ground_net(other):
            seen.add(ref)
            found.append(comp)
    return found


def _shunt_resistors_to_gnd(
    net_name: str,
    comps: dict[str, _NormComp],
    nets: dict[str, list[tuple[str, str, str]]],
) -> list[_NormComp]:
    found: list[_NormComp] = []
    seen: set[str] = set()
    for ref, _pno, _pname in nets.get(net_name, []):
        if ref in seen:
            continue
        comp = comps.get(ref)
        if comp is None or not _is_res(comp):
            continue
        other = _other_pin_net(comp, net_name)
        if other and _is_ground_net(other):
            seen.add(ref)
            found.append(comp)
    return found


def _check_filter_order(
    comps: dict[str, _NormComp],
    nets: dict[str, list[tuple[str, str, str]]],
    findings: list[dict[str, str]],
) -> None:
    seen_checks: set[tuple[str, str, str]] = set()
    for comp in sorted(comps.values(), key=lambda c: c.ref):
        if not comp.ref.upper().startswith("U") or len(comp.pins) < 3:
            continue
        for pin in comp.pins.values():
            if not pin.name or not _ANA_RF_PWR_PIN_RE.match(pin.name):
                continue
            load_net = pin.net
            if not load_net or _is_nc_net(load_net) or _is_ground_net(load_net):
                continue
            for peer_ref, _pno, _pname in nets.get(load_net, []):
                peer = comps.get(peer_ref)
                if peer is None or not _is_bead_or_inductor(peer):
                    continue
                upstream_net = _other_pin_net(peer, load_net)
                if not upstream_net or _is_nc_net(upstream_net) or _is_ground_net(upstream_net):
                    continue
                check_key = (comp.ref, load_net, peer.ref)
                if check_key in seen_checks:
                    continue
                seen_checks.add(check_key)
                load_caps = _shunt_caps_to_gnd(load_net, comps, nets)
                if load_caps:
                    continue
                upstream_caps = _shunt_caps_to_gnd(upstream_net, comps, nets)
                if upstream_caps:
                    up_refs = ", ".join(c.ref for c in sorted(upstream_caps, key=lambda c: c.ref))
                    findings.append(
                        {
                            "rule": "G_SCH_TOPO_FILTER_ORDER",
                            "severity": "ERROR",
                            "ref": comp.ref,
                            "net": load_net,
                            "message": (
                                f"Series filter {peer.ref} feeds {comp.ref}.{pin.num} ({pin.name}) "
                                f"on '{load_net}' with decoupling cap(s) ({up_refs}) only on upstream "
                                f"net '{upstream_net}' and NO IC-side shunt cap on '{load_net}'."
                            ),
                        }
                    )
                else:
                    findings.append(
                        {
                            "rule": "G_SCH_TOPO_FILTER_ORDER",
                            "severity": "WARN",
                            "ref": comp.ref,
                            "net": load_net,
                            "message": (
                                f"Series filter {peer.ref} feeds {comp.ref}.{pin.num} ({pin.name}) "
                                f"on '{load_net}' with NO local IC-side decoupling cap to GND."
                            ),
                        }
                    )


def _check_typec_cc(
    comps: dict[str, _NormComp],
    nets: dict[str, list[tuple[str, str, str]]],
    findings: list[dict[str, str]],
) -> None:
    for comp in sorted(comps.values(), key=lambda c: c.ref):
        if not _is_usb_typec(comp):
            continue
        cc1_net = ""
        cc2_net = ""
        for pin in comp.pins.values():
            pname_u = pin.name.upper()
            pnum_u = pin.num.upper()
            if pname_u == "CC1" or pnum_u == "A5":
                cc1_net = pin.net
            elif pname_u == "CC2" or pnum_u == "B5":
                cc2_net = pin.net

        cc1_active = bool(cc1_net) and not _is_nc_net(cc1_net)
        cc2_active = bool(cc2_net) and not _is_nc_net(cc2_net)
        if cc1_active and cc2_active and cc1_net == cc2_net:
            findings.append(
                {
                    "rule": "G_SCH_TOPO_TYPEC_CC_SHORT",
                    "severity": "ERROR",
                    "ref": comp.ref,
                    "net": cc1_net,
                    "message": (
                        f"Type-C connector {comp.ref} shorts CC1 and CC2 to the same net '{cc1_net}'; "
                        "breaks E-Marker cables. Use two independent 5.1kΩ pull-downs to GND."
                    ),
                }
            )
            continue

        for label, cc_net, active in (("CC1", cc1_net, cc1_active), ("CC2", cc2_net, cc2_active)):
            if not active:
                findings.append(
                    {
                        "rule": "G_SCH_TOPO_TYPEC_CC_MISSING_PULLDOWN",
                        "severity": "WARN",
                        "ref": comp.ref,
                        "net": cc_net or label,
                        "message": (
                            f"Type-C connector {comp.ref} {label} is unconnected; "
                            "add an independent 5.1kΩ (4.7k–5.6kΩ) pull-down resistor to GND."
                        ),
                    }
                )
                continue

            has_pd_ic = any(
                (peer := comps.get(peer_ref)) is not None and _is_pd_controller_ic(peer)
                for peer_ref, _pno, _pname in nets.get(cc_net, [])
            )
            if has_pd_ic:
                continue

            pulldowns = _shunt_resistors_to_gnd(cc_net, comps, nets)
            valid_pd = False
            seen_vals: list[str] = []
            for r in pulldowns:
                ohm = _parse_resistance_ohm(r.value) or _parse_resistance_ohm(r.mpn)
                if ohm is not None:
                    seen_vals.append(f"{r.ref}={_format_ohm(ohm)}")
                    if _TYPEC_CC_MIN_OHM <= ohm <= _TYPEC_CC_MAX_OHM:
                        valid_pd = True
                        break
                else:
                    seen_vals.append(f"{r.ref}({r.value or 'unknown'})")
            if not valid_pd:
                detail = f" (found: {', '.join(seen_vals)})" if seen_vals else ""
                findings.append(
                    {
                        "rule": "G_SCH_TOPO_TYPEC_CC_MISSING_PULLDOWN",
                        "severity": "WARN",
                        "ref": comp.ref,
                        "net": cc_net,
                        "message": (
                            f"Type-C connector {comp.ref} {label} net '{cc_net}' lacks an independent "
                            f"~5.1kΩ (4.7k–5.6kΩ) pull-down resistor to GND{detail}."
                        ),
                    }
                )


def _check_usb_vbus_and_pullup(
    comps: dict[str, _NormComp],
    nets: dict[str, list[tuple[str, str, str]]],
    findings: list[dict[str, str]],
) -> None:
    seen_vbus_nets: set[tuple[str, str]] = set()
    seen_dp_nets: set[tuple[str, str]] = set()

    for comp in sorted(comps.values(), key=lambda c: c.ref):
        if not _is_usb_connector(comp):
            continue
        is_typec = _is_usb_typec(comp)

        for pin in comp.pins.values():
            pname_u = pin.name.upper()
            pnum_u = pin.num.upper()
            net = pin.net
            if not net or _is_nc_net(net) or _is_ground_net(net):
                continue

            if _USB_VBUS_PIN_RE.match(pname_u) or (is_typec and pnum_u in {"A4", "B4", "A9", "B9"}):
                key = (comp.ref, net)
                if key not in seen_vbus_nets:
                    seen_vbus_nets.add(key)
                    caps = _shunt_caps_to_gnd(net, comps, nets)
                    if not caps:
                        findings.append(
                            {
                                "rule": "G_SCH_TOPO_USB_VBUS_CAP",
                                "severity": "WARN",
                                "ref": comp.ref,
                                "net": net,
                                "message": (
                                    f"USB connector {comp.ref} VBUS net '{net}' has no bypass capacitor to GND."
                                ),
                            }
                        )
                    else:
                        total_pf = 0.0
                        parsed_any = False
                        for c in caps:
                            val_pf = _parse_capacitance_pf(c.value) or _parse_capacitance_pf(c.mpn)
                            if val_pf is not None:
                                total_pf += val_pf
                                parsed_any = True
                        if parsed_any and total_pf > _USB_VBUS_MAX_PF + 1e-3:
                            findings.append(
                                {
                                    "rule": "G_SCH_TOPO_USB_VBUS_CAP",
                                    "severity": "WARN",
                                    "ref": comp.ref,
                                    "net": net,
                                    "message": (
                                        f"USB connector {comp.ref} VBUS net '{net}' total lumped bypass "
                                        f"capacitance {_format_pf(total_pf)} exceeds 10uF (USB 2.0 inrush surge risk)."
                                    ),
                                }
                            )

            if _USB_DP_PIN_RE.match(pname_u) or (is_typec and not pname_u and pnum_u in {"A6", "B6"}):
                dp_key = (comp.ref, net)
                if dp_key not in seen_dp_nets:
                    seen_dp_nets.add(dp_key)
                    has_ext_pullup = False
                    has_known_ctrl = False
                    for peer_ref, _pno, _pname in nets.get(net, []):
                        peer = comps.get(peer_ref)
                        if peer is None or peer.ref == comp.ref:
                            continue
                        if _is_res(peer):
                            other = _other_pin_net(peer, net)
                            if other and not _is_ground_net(other) and not _is_nc_net(other):
                                ohm = _parse_resistance_ohm(peer.value) or _parse_resistance_ohm(peer.mpn)
                                if ohm is not None and _USB_FS_PULLUP_MIN_OHM <= ohm <= _USB_FS_PULLUP_MAX_OHM:
                                    has_ext_pullup = True
                                    break
                        if peer.props.get("usb_fs_pullup") or _USB_INTERNAL_PULLUP_RE.search(
                            f"{peer.mpn} {peer.value}"
                        ):
                            has_known_ctrl = True
                            break
                    if not has_ext_pullup and not has_known_ctrl:
                        findings.append(
                            {
                                "rule": "G_SCH_TOPO_USB_FS_PULLUP",
                                "severity": "INFO",
                                "ref": comp.ref,
                                "net": net,
                                "message": (
                                    f"USB data line '{net}' on {comp.ref} has no external 1.5kΩ FS pull-up "
                                    "detected; verify whether the USB controller integrates it internally."
                                ),
                            }
                        )


def _check_xtal_load_caps(
    comps: dict[str, _NormComp],
    nets: dict[str, list[tuple[str, str, str]]],
    findings: list[dict[str, str]],
) -> None:
    for comp in sorted(comps.values(), key=lambda c: c.ref):
        if not _is_crystal(comp):
            continue
        active_nets: list[str] = []
        for pin in comp.pins.values():
            if pin.name and _XTAL_GND_PIN_NAME_RE.match(pin.name):
                continue
            if _is_nc_net(pin.net) or _is_ground_net(pin.net):
                continue
            if pin.net not in active_nets:
                active_nets.append(pin.net)

        if len(active_nets) != 2:
            continue

        net_a, net_b = active_nets
        caps_a = _shunt_caps_to_gnd(net_a, comps, nets)
        caps_b = _shunt_caps_to_gnd(net_b, comps, nets)
        if not caps_a:
            findings.append(
                {
                    "rule": "G_SCH_TOPO_XTAL_LOAD",
                    "severity": "WARN",
                    "ref": comp.ref,
                    "net": net_a,
                    "message": f"Crystal {comp.ref} terminal net '{net_a}' is missing a load capacitor to GND.",
                }
            )
        if not caps_b:
            findings.append(
                {
                    "rule": "G_SCH_TOPO_XTAL_LOAD",
                    "severity": "WARN",
                    "ref": comp.ref,
                    "net": net_b,
                    "message": f"Crystal {comp.ref} terminal net '{net_b}' is missing a load capacitor to GND.",
                }
            )
        if not caps_a or not caps_b:
            continue

        pf_a_vals = [v for c in caps_a if (v := (_parse_capacitance_pf(c.value) or _parse_capacitance_pf(c.mpn))) is not None]
        pf_b_vals = [v for c in caps_b if (v := (_parse_capacitance_pf(c.value) or _parse_capacitance_pf(c.mpn))) is not None]
        if not pf_a_vals or not pf_b_vals:
            continue
        total_a = sum(pf_a_vals)
        total_b = sum(pf_b_vals)
        hi = max(total_a, total_b)
        if hi <= 0.0:
            continue
        diff_ratio = abs(total_a - total_b) / hi
        if diff_ratio > _XTAL_LOAD_MAX_MISMATCH + 1e-9:
            findings.append(
                {
                    "rule": "G_SCH_TOPO_XTAL_LOAD",
                    "severity": "WARN",
                    "ref": comp.ref,
                    "net": f"{net_a},{net_b}",
                    "message": (
                        f"Crystal {comp.ref} load capacitors mismatched: {net_a}={_format_pf(total_a)} "
                        f"vs {net_b}={_format_pf(total_b)} ({diff_ratio * 100.0:.1f}% > 20%)."
                    ),
                }
            )


def audit_rc_and_interface_topology(source: Any) -> dict[str, Any]:
    """Audit RC decoupling, Type-C CC, USB VBUS/D+, and crystal load-cap topology.

    Accepts a normalized netlist dict, EasyEDA ``.enet`` dict, ``sch-compose/v1`` /
    ``draw-sch`` dict, ``.eprj3``/``.epro2`` path, or an object with ``.components``/``.nets``.
    """
    comps, nets = _normalize_source(source)
    findings: list[dict[str, str]] = []

    _check_filter_order(comps, nets, findings)
    _check_typec_cc(comps, nets, findings)
    _check_usb_vbus_and_pullup(comps, nets, findings)
    _check_xtal_load_caps(comps, nets, findings)

    findings.sort(key=lambda f: (_SEVERITY_ORDER.get(f["severity"], 9), f["rule"], f["ref"], f["net"]))
    error_count = sum(1 for f in findings if f["severity"] == "ERROR")
    warning_count = sum(1 for f in findings if f["severity"] == "WARN")
    info_count = sum(1 for f in findings if f["severity"] == "INFO")

    return {
        "ok": error_count == 0,
        "error_count": error_count,
        "warning_count": warning_count,
        "info_count": info_count,
        "findings": findings,
    }
