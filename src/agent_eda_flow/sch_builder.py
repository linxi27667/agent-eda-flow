"""Agent-Authored Structured Multi-Sheet Bento Schematic Builder & Incremental ECO Patcher (`v1.1.0`).

Replaces the removed offline regex prompt parser (`intent_compiler.py`) with pure, deterministic
Agent-driven MCP/CLI primitives (`eda_sch_build` / `eda_sch_patch`):
  1. The **AI Agent (LLM)** owns hardware reasoning: selecting chips via `eda_lcsc_search` / `eda_lcsc_pins`,
     computing power/thermal/surge derating, mapping legal PinMux pins, and authoring a structured
     schematic specification (`agent-eda-flow/sch-spec/v1` JSON);
  2. **Zero Fake Sequential Pin Renumbering**: Every multi-pin IC/connector preserves its **100% authentic
     physical datasheet / EasyEDA `SYS_LIB` pin numbers and physical PCB pad land pattern** (either via
     live EasyEDA Pro Desktop Client `SYS_LIB` placement `use_client_lib=True`, or via `verified_ic_pinouts.json`
     exact `SYS_LIB` pin+pad snapshot for `<2s` portable builds & headless CI);
  3. **Two-Pass Exact-Geometry Bento Grid Layout**: Queries `build.js --geometry` for true `sheetAt` pin
     hotspots, synthesizes zero-crossing orthogonal stubs, `VCC/GND` flags, signal ports, `#000000` dashed
     Bento module frames, BOM metadata (`LCSC`, `MPN`, `Value`, `Add into BOM`), and right-side `#D60000`
     bold-red PCB layout callout panels;
  4. **Incremental ECO Patching (`patch_schematic_project`)**: Mutates only targeted pins, component values/LCSC
     codes, or added/removed sub-blocks while preserving **0.0 mil PCB coordinate drift** on all untouched parts,
     and immediately runs electrical/PinMux/physics gates + `diff_projects` verification.
"""

from __future__ import annotations

import copy
import json
import math
import re
import shutil
from pathlib import Path
from typing import Any

from .audit import audit_enet_data
from .blocks import instantiate_block
from .diff_engine import diff_projects
from .eda_client_bridge import (
    client_doctor,
    find_verified_device_pinout,
    hydrate_device_pinout_live,
)
from .eprj3_bridge import run_eprj3_script
from .eprj3_parser import extract_enet_from_project, load_project_docs, parse_pcb_from_docs
from .physics_solver import solve_schematic_physics
from .sch_engine import audit_schematic_canvas, synthesize_offsheet_layout_panels

SPEC_FILENAME = "agent_sch_spec.json"

POWER_RAILS_UP = {
    "VPP24V",
    "VDD24V",
    "VIN_24V",
    "VDD24V_IN",
    "VDD24V_SENSED",
    "VCC5V",
    "VDD5V",
    "VBUS",
    "VCC3V8",
    "VDD3V3",
    "VCC3V3",
    "VDD3V3_ETH",
    "VDDA_3V3",
}
GND_RAILS_DOWN = {"GND", "AGND", "PGND", "DGND"}


def _is_power_up_net(net: str) -> bool:
    u = (net or "").upper()
    return (
        u in POWER_RAILS_UP
        or u.startswith(("VCC", "VDD", "24V_EXT", "VCC5V_ISO", "VDD3V3_ISO"))
    )


def _is_gnd_down_net(net: str) -> bool:
    u = (net or "").upper()
    return u in GND_RAILS_DOWN or u.startswith(("GND_ISO", "GNDA", "GNDP"))


def _two_pin_passive_footprint(fp_hint: str, p1: str, p2: str, ref_prefix: str) -> str | dict[str, Any]:
    h = (fp_hint or "").upper()
    p1_n: int | str = int(p1) if str(p1).isdigit() else str(p1)
    p2_n: int | str = int(p2) if str(p2).isdigit() else str(p2)
    if (p1_n, p2_n) == (1, 2):
        if "0402" in h:
            return "R0402" if ref_prefix == "R" else ("L0402" if ref_prefix == "L" else "C0402")
        if "0603" in h:
            if ref_prefix == "R":
                return "R0603"
            if ref_prefix == "L":
                return "L0603"
            if ref_prefix == "LED":
                return "LED0603"
            return "C0603"
        if "SMA" in h and "RF" not in h:
            return "SMA"
    if "0805" in h:
        return {"name": f"FP_{ref_prefix}0805", "designator": ref_prefix, "pads": [[p1_n, -39.4, 0, 40, 52], [p2_n, 39.4, 0, 40, 52]], "outline": [-75, -42, 75, 42]}
    if "1206" in h:
        return {"name": f"FP_{ref_prefix}1206", "designator": ref_prefix, "pads": [[p1_n, -59.0, 0, 46, 66], [p2_n, 59.0, 0, 46, 66]], "outline": [-98, -50, 98, 50]}
    if "2512" in h:
        return {"name": f"FP_{ref_prefix}2512", "designator": ref_prefix, "pads": [[p1_n, -110.0, 0, 68, 128], [p2_n, 110.0, 0, 68, 128]], "outline": [-160, -80, 160, 80]}
    if "1812" in h:
        return {"name": f"FP_{ref_prefix}1812", "designator": ref_prefix, "pads": [[p1_n, -78.0, 0, 55, 125], [p2_n, 78.0, 0, 55, 125]], "outline": [-120, -78, 120, 78]}
    if "2920" in h:
        return {"name": f"FP_{ref_prefix}2920", "designator": ref_prefix, "pads": [[p1_n, -125.0, 0, 78, 200], [p2_n, 125.0, 0, 78, 200]], "outline": [-180, -118, 180, 118]}
    if "SMB" in h:
        return {"name": f"FP_{ref_prefix}_SMB", "designator": ref_prefix, "pads": [[p1_n, -85.0, 0, 68, 86], [p2_n, 85.0, 0, 68, 86]], "outline": [-135, -75, 135, 75]}
    if "SMC" in h:
        return {"name": f"FP_{ref_prefix}_SMC", "designator": ref_prefix, "pads": [[p1_n, -135.0, 0, 85, 135], [p2_n, 135.0, 0, 85, 135]], "outline": [-195, -120, 195, 120]}
    if "SOD-123" in h or "SOD-323" in h or "SOD-882" in h:
        span = 32.0 if "882" in h else (45.0 if "323" in h else 65.0)
        return {"name": f"FP_{ref_prefix}_SOD", "designator": ref_prefix, "pads": [[p1_n, -span, 0, 32, 36], [p2_n, span, 0, 32, 36]], "outline": [-span - 28, -32, span + 28, 32]}
    if "FXL0630" in h or "IND-SMD_L7" in h:
        return {"name": "FP_IND_7066", "designator": ref_prefix, "pads": [[p1_n, -115.0, 0, 78, 135], [p2_n, 115.0, 0, 78, 135]], "outline": [-175, -140, 175, 140]}
    if "BD6.3" in h or "CAP-SMD" in h:
        return {"name": "FP_CAP_ELEC", "designator": ref_prefix, "pads": [[p1_n, -85.0, 0, 75, 68], [p2_n, 85.0, 0, 75, 68]], "outline": [-140, -135, 140, 135]}
    if "RES-TH" in h or "MOV" in h:
        return {"name": "FP_MOV_TH", "designator": ref_prefix, "pads": [[p1_n, -147.6, 0, 70, 70, 39.4], [p2_n, 147.6, 0, 70, 70, 39.4]], "outline": [-210, -85, 210, 85]}
    return {"name": f"FP_{ref_prefix}_2P", "designator": ref_prefix, "pads": [[p1_n, -32.0, 0, 34, 40], [p2_n, 32.0, 0, 34, 40]], "outline": [-65, -35, 65, 35]}


def _stamp_bom_metadata_into_eprj3(board_dir: Path, meta_by_refdes: dict[str, dict[str, Any]]) -> None:
    """Stamp `Manufacturer Part`, `Supplier Part` (`Cxxxx`), `Value`, `Footprint`, and `Add into BOM` into `.eprj3`."""
    dev_to_ref: dict[str, str] = {}
    all_files = sorted(board_dir.rglob("*"))
    target_files = [f for f in all_files if f.is_file() and f.suffix.lower() in {".epru", ".esch2", ".epcb2"}]

    for fpath in target_files:
        lines = fpath.read_text(encoding="utf-8").splitlines()
        comp_dev: dict[str, str] = {}
        comp_ref: dict[str, str] = {}
        for ln in lines:
            if "||" not in ln:
                continue
            hs, bs = ln.split("||", 1)
            bs = bs[:-1] if bs.endswith("|") else bs
            try:
                h = json.loads(hs)
                b = json.loads(bs) if bs.strip() else {}
            except json.JSONDecodeError:
                continue
            rtype = h.get("type")
            if rtype == "COMPONENT" and h.get("id") and b.get("deviceUuid"):
                comp_dev[str(h["id"])] = str(b["deviceUuid"])
            elif rtype == "ATTR" and b.get("key") == "Device" and b.get("parentId") and b.get("value"):
                comp_dev[str(b["parentId"])] = str(b["value"])
            elif rtype == "ATTR" and b.get("key") == "Designator" and b.get("parentId") and b.get("value"):
                comp_ref[str(b["parentId"])] = str(b["value"])
        for cid, duuid in comp_dev.items():
            rdes = comp_ref.get(cid)
            if rdes and rdes in meta_by_refdes:
                dev_to_ref[duuid] = rdes

    for fpath in target_files:
        lines = fpath.read_text(encoding="utf-8").splitlines()
        out_lines: list[str] = []
        cur_doc_type = ""
        cur_doc_uuid = ""
        for ln in lines:
            if "||" not in ln:
                out_lines.append(ln)
                continue
            hs, bs = ln.split("||", 1)
            bs = bs[:-1] if bs.endswith("|") else bs
            try:
                h = json.loads(hs)
                b = json.loads(bs) if bs.strip() else {}
            except json.JSONDecodeError:
                out_lines.append(ln)
                continue
            if h.get("type") == "DOCHEAD":
                cur_doc_type = str(b.get("docType") or "")
                cur_doc_uuid = str(b.get("uuid") or "")
                out_lines.append(ln)
                continue
            if cur_doc_type == "DEVICE" and h.get("type") == "META" and cur_doc_uuid in dev_to_ref:
                m = meta_by_refdes[dev_to_ref[cur_doc_uuid]]
                attrs = dict(b.get("attributes") or {})
                attrs["Manufacturer Part"] = m["mpn"]
                if m["lcsc"]:
                    attrs["Supplier Part"] = m["lcsc"]
                attrs["Value"] = m["value"]
                existing_fp = str(attrs.get("Footprint") or "").strip()
                fp_title = str(m.get("footprint_title") or "").strip()
                if fp_title:
                    existing_fp_name = attrs.get("FootprintName")
                    fp_uuid = existing_fp
                    fp_source = ""
                    if isinstance(existing_fp_name, str) and existing_fp_name.strip().startswith("{"):
                        try:
                            parsed_fpn = json.loads(existing_fp_name)
                            if isinstance(parsed_fpn, dict):
                                fp_uuid = str(parsed_fpn.get("uuid") or fp_uuid)
                                fp_source = str(parsed_fpn.get("source") or "")
                        except json.JSONDecodeError:
                            pass
                    if not existing_fp and fp_uuid:
                        attrs["Footprint"] = fp_uuid
                    if fp_uuid:
                        attrs["FootprintName"] = json.dumps(
                            {"name": fp_title, "uuid": fp_uuid, "source": fp_source},
                            ensure_ascii=False,
                            separators=(",", ":"),
                        )
                attrs["Add into BOM"] = "no" if m["dnp"] else "yes"
                b["attributes"] = attrs
                hs_clean = json.dumps(h, ensure_ascii=False, separators=(",", ":"))
                bs_clean = json.dumps(b, ensure_ascii=False, separators=(",", ":"))
                out_lines.append(f"{hs_clean}||{bs_clean}|")
                continue
            out_lines.append(ln)
        with fpath.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(out_lines) + "\n")


def _extract_existing_pcb_placements(project_dir: Path) -> tuple[dict[str, list[float]], tuple[float, float] | None]:
    """Read existing `(x, y, angle)` component placements & board size from an existing `.eprj3` project."""
    placements: dict[str, list[float]] = {}
    board_wh: tuple[float, float] | None = None
    if not project_dir.is_dir() or not list(project_dir.glob("*.eprj3")):
        return placements, board_wh
    docs = load_project_docs(project_dir)
    if not any(d.doc_type == "PCB" for d in docs):
        return placements, board_wh
    pcb = parse_pcb_from_docs(docs)
    bx1, by1, bx2, by2 = pcb.board_bbox
    if bx2 > bx1 and by2 > by1:
        board_wh = (round(bx2 - bx1, 1), round(by2 - by1, 1))
    for ref, comp in pcb.components.items():
        placements[ref] = [round(float(comp.x), 2), round(float(comp.y), 2), round(float(comp.angle), 1)]
    return placements, board_wh


def _normalize_spec_to_flat_parts_and_blocks(spec: dict[str, Any]) -> tuple[list[str], list[dict[str, Any]], list[dict[str, Any]]]:
    """Expand `block_instances` + explicit `parts` into normalized `(sheet_names, blocks, parts)` while preserving 100% real pin numbers."""
    raw_sheets = list(spec.get("sheets") or [])
    ref_counters: dict[str, int] = {}

    explicit_parts = copy.deepcopy(spec.get("parts") or [])
    for ep in explicit_parts:
        rid = str(ep.get("id") or "").strip()
        m = re.match(r"^([A-Za-z]+)(\d+)$", rid)
        if m:
            pref, num = m.group(1).upper(), int(m.group(2))
            ref_counters[pref] = max(ref_counters.get(pref, 0), num)

    norm_blocks: list[dict[str, Any]] = []
    norm_parts: list[dict[str, Any]] = []

    # 1. Expand Agent-requested `block_instances` (each with explicit Agent-chosen `port_bindings`, `pin_overrides`, and `sheet`)
    auto_nc_candidates: list[tuple[dict[str, Any], str, str]] = []
    for bi in spec.get("block_instances") or []:
        bid = str(bi["block_id"]).strip()
        inst_idx = int(bi.get("instance", 0))
        bindings = {str(k): str(v) for k, v in (bi.get("port_bindings") or {}).items()}
        pin_overrides = bi.get("pin_overrides") or {}
        unused_ports_nc = bool(bi.get("unused_ports_nc", False))
        sheet_no = int(bi.get("sheet", 1))
        inst = instantiate_block(bid, instance_idx=inst_idx, port_bindings=bindings)
        default_only_nets = {
            net_val
            for port_k, net_val in inst["resolved_ports"].items()
            if port_k not in bindings and not _is_power_up_net(net_val) and not _is_gnd_down_net(net_val)
        }
        b_part_ids: list[str] = []
        for p_idx, pt in enumerate(inst["parts"]):
            pref = str(pt["ref_prefix"]).upper()
            n_idx = ref_counters.get(pref, 0) + 1
            ref_counters[pref] = n_idx
            refdes = f"{pref}{n_idx}"
            b_part_ids.append(refdes)
            part_pins = {str(k): str(v) for k, v in (pt.get("pins") or {}).items()}
            overridden_pnums: set[str] = set()
            for ov_key in (str(p_idx), str(pt["mpn"]), str(pt.get("lcsc") or ""), refdes):
                if ov_key and ov_key in pin_overrides and isinstance(pin_overrides[ov_key], dict):
                    for pk, pv in pin_overrides[ov_key].items():
                        part_pins[str(pk)] = str(pv) if pv else "NC"
                        overridden_pnums.add(str(pk))
            part_obj = {
                "id": refdes,
                "ref_prefix": pref,
                "mpn": str(pt["mpn"]),
                "lcsc": str(pt.get("lcsc") or ""),
                "value": str(pt.get("value") or pt["mpn"]),
                "footprint": str(pt.get("footprint") or ""),
                "dnp": bool(pt.get("dnp", False)),
                "role": str(pt.get("role") or ""),
                "sheet": sheet_no,
                "pins": part_pins,
            }
            norm_parts.append(part_obj)
            if unused_ports_nc:
                for pk, nv in part_pins.items():
                    if pk not in overridden_pnums and nv in default_only_nets:
                        auto_nc_candidates.append((part_obj, pk, nv))
        suffix = f" #{inst_idx + 1}" if inst_idx > 0 else ""
        b_title = str(bi.get("title") or f"{inst['title'][:28]}{suffix}")
        norm_blocks.append({"title": b_title, "parts": b_part_ids, "sheet": sheet_no})

    # 2. Add explicit Agent-authored `parts` (grouped by `sheet` + `block`)
    explicit_block_map: dict[tuple[int, str], list[str]] = {}
    for ep in explicit_parts:
        rid = str(ep.get("id") or "").strip()
        if not rid:
            pref = str(ep.get("ref_prefix") or "U").upper()
            n_idx = ref_counters.get(pref, 0) + 1
            ref_counters[pref] = n_idx
            rid = f"{pref}{n_idx}"
        m = re.match(r"^([A-Za-z]+)", rid)
        pref = m.group(1).upper() if m else "U"
        sheet_no = int(ep.get("sheet", 1))
        blk_title = str(ep.get("block") or f"Sheet{sheet_no}_Module")
        mpn = str(ep.get("mpn") or ep.get("value") or rid)
        norm_parts.append(
            {
                "id": rid,
                "ref_prefix": pref,
                "mpn": mpn,
                "lcsc": str(ep.get("lcsc") or ""),
                "value": str(ep.get("value") or mpn),
                "footprint": ep.get("footprint") or "",
                "dnp": bool(ep.get("dnp", False)),
                "role": str(ep.get("role") or ""),
                "sheet": sheet_no,
                "pins": {str(k): str(v) for k, v in (ep.get("pins") or {}).items()},
                "pin_defs": ep.get("pin_defs"),
                "pinout_source": ep.get("pinout_source"),
            }
        )
        explicit_block_map.setdefault((sheet_no, blk_title), []).append(rid)

    # Merge explicit blocks defined in `spec["blocks"]` or synthesized from `(sheet, block)` tags
    if spec.get("blocks"):
        covered: set[str] = {pid for b in norm_blocks for pid in b["parts"]}
        for sb in spec["blocks"]:
            pids = [str(x) for x in (sb.get("parts") or []) if str(x) not in covered]
            if pids:
                covered.update(pids)
                norm_blocks.append({"title": str(sb.get("title") or "Module"), "parts": pids, "sheet": int(sb.get("sheet", 1))})
        for (s_no, b_title), pids in explicit_block_map.items():
            rem = [pid for pid in pids if pid not in covered]
            if rem:
                norm_blocks.append({"title": b_title, "parts": rem, "sheet": s_no})
    else:
        for (s_no, b_title), pids in explicit_block_map.items():
            norm_blocks.append({"title": b_title, "parts": pids, "sheet": s_no})

    if auto_nc_candidates:
        net_degree: dict[str, int] = {}
        for np_item in norm_parts:
            for nv in np_item["pins"].values():
                if nv and str(nv).upper() != "NC":
                    net_degree[nv] = net_degree.get(nv, 0) + 1
        for part_obj, pk, nv in auto_nc_candidates:
            if net_degree.get(nv, 0) <= 1 and part_obj["pins"].get(pk) == nv:
                part_obj["pins"][pk] = "NC"

    max_sheet = max([int(b["sheet"]) for b in norm_blocks] + [len(raw_sheets), 1])
    sheet_names = [
        raw_sheets[i] if i < len(raw_sheets) else f"0{i + 1}_原理图第{i + 1}页"
        for i in range(max_sheet)
    ]
    return sheet_names, norm_blocks, norm_parts


def _build_design_part_entry(
    pt: dict[str, Any],
    *,
    use_client_lib: bool,
    powers_dict: dict[str, str],
    auto_hydrate: bool = True,
    hydrated_cache_path: Path | None = None,
    hydrated_log: list[str] | None = None,
) -> dict[str, Any]:
    """Convert a normalized part into a `build.js` `design.json` entry with 100% REAL physical pin numbers."""
    refdes = pt["id"]
    pref = pt["ref_prefix"]
    mpn = pt["mpn"]
    lcsc = pt["lcsc"]
    val_clean = pt["value"] or mpn
    raw_pins: dict[str, str] = {str(k): (str(v) if v else "NC") for k, v in pt["pins"].items()}

    for net_val in raw_pins.values():
        if _is_power_up_net(net_val):
            powers_dict[net_val] = "up"
        elif _is_gnd_down_net(net_val):
            powers_dict[net_val] = "down"

    # Case A: Standard 2-pin passive / diode / fuse / LED (never requires live IC pinout hydration)
    verified = find_verified_device_pinout(lcsc or mpn, include_hydrated=True, cache_path=hydrated_cache_path)
    if len(raw_pins) == 2 and pref in {"R", "C", "L", "D", "LED", "F"} and verified is None:
        pkeys = sorted(raw_pins.keys(), key=lambda x: (int(x) if x.isdigit() else 999, x))
        fp_spec = (
            pt["footprint"]
            if isinstance(pt["footprint"], dict)
            else _two_pin_passive_footprint(str(pt["footprint"]), pkeys[0], pkeys[1], pref)
        )
        if pref in {"R", "C", "L", "D", "LED"} and pkeys == ["1", "2"]:
            sym_map = {"R": "RES", "C": "CAP", "L": "IND", "D": "DIODE", "LED": "LED"}
            entry: dict[str, Any] = {
                "id": refdes,
                "symbol": sym_map[pref],
                "footprint": fp_spec,
                "name": mpn,
                "value": val_clean,
                "pins": raw_pins,
            }
            if pref == "D" and (any(_is_gnd_down_net(v) for v in raw_pins.values()) or "TVS" in pt.get("role", "").upper()):
                entry["role"] = "shunt"
            return entry
        return {
            "id": refdes,
            "symbol": {
                "name": f"SYM_{refdes}_{re.sub(r'[^A-Za-z0-9]+', '_', mpn)[:16]}",
                "designator": pref,
                "pitch": 20,
                "pins": [f"{pk}:{pk}" for pk in pkeys],
            },
            "footprint": fp_spec,
            "name": mpn,
            "value": val_clean,
            "pinoutSource": "Standard 2-terminal passive (IPC-7351B)",
            "pins": raw_pins,
        }

    # Case B: Live EasyEDA Pro Desktop Client `SYS_LIB` placement (`ic` + `lcsc` + `autoNC`)
    if use_client_lib and (lcsc or mpn):
        entry_ic: dict[str, Any] = {
            "id": refdes,
            "ic": mpn,
            "autoNC": True,
            "value": val_clean,
            "pins": raw_pins,
        }
        if lcsc:
            entry_ic["lcsc"] = lcsc
        return entry_ic

    # Case B.5: Live LCSC `SYS_LIB` Auto-Hydration for out-of-catalog multi-pin ICs/connectors/relays
    if (
        verified is None
        and auto_hydrate
        and not isinstance(pt.get("pin_defs"), dict)
        and lcsc
        and re.fullmatch(r"C\d{4,}", lcsc.strip(), re.IGNORECASE)
    ):
        verified = hydrate_device_pinout_live(lcsc.strip().upper(), cache_path=hydrated_cache_path)
        if verified is not None and hydrated_log is not None:
            hydrated_log.append(f"{refdes}:{lcsc.strip().upper()}({verified.get('mpn')})")

    # Case C: Verified Official `SYS_LIB` Pinout + Exact Physical Land-Pattern Snapshot (Zero Fake Pins!)
    if verified is not None:
        v_pins_list = verified.get("pins") or []
        v_pin_map = {str(p["num"]): str(p["name"]) for p in v_pins_list}
        illegal_pnums = sorted(k for k in raw_pins if k not in v_pin_map)
        if illegal_pnums:
            raise ValueError(
                f"Part '{refdes}' ({mpn} / {lcsc}) references non-existent physical pin number(s) {illegal_pnums}! "
                f"Valid physical pin numbers on {mpn}: {sorted(v_pin_map.keys(), key=lambda s: (int(s) if s.isdigit() else 9999, s))}"
            )

        # Preserve EVERY real physical pin number on the device; fill unused pins as "NC"
        full_real_pins: dict[str, str] = {}
        pin_specs: list[str] = []
        for vp in v_pins_list:
            pnum = str(vp["num"])
            pname = re.sub(r"[:;\s]+", "_", str(vp["name"] or pnum)).strip("_") or pnum
            full_real_pins[pnum] = raw_pins.get(pnum, "NC")
            side_hint = "L" if str(vp.get("side") or "").lower().startswith("l") else ("R" if str(vp.get("side") or "").lower().startswith("r") else "")
            if side_hint:
                pin_specs.append(f"{pnum}:{pname}:B:{side_hint}")
            else:
                pin_specs.append(f"{pnum}:{pname}")

        pads_clean = []
        for pad in verified.get("pads") or []:
            p_id: int | str = int(pad[0]) if str(pad[0]).isdigit() else str(pad[0])
            pads_clean.append([p_id, *pad[1:]])

        fp_obj = {
            "name": f"FP_{refdes}_{re.sub(r'[^A-Za-z0-9]+', '_', mpn)[:18]}",
            "designator": pref,
            "pads": pads_clean,
            "outline": verified.get("outline") or [-80, -80, 80, 80],
        }
        entry_v: dict[str, Any] = {
            "id": refdes,
            "symbol": {
                "name": f"SYM_{refdes}_{re.sub(r'[^A-Za-z0-9]+', '_', mpn)[:18]}",
                "designator": pref,
                "pitch": 30,
                "pins": pin_specs,
            },
            "footprint": fp_obj,
            "name": mpn,
            "value": val_clean,
            "pinoutSource": f"Verified EasyEDA Pro SYS_LIB ({lcsc or mpn})",
            "pins": full_real_pins,
        }
        if pref == "D" or verified.get("category") == "protection":
            entry_v["role"] = "shunt"
        return entry_v

    # Case D: Custom Datasheet-Declared Part (Agent MUST supply real pin definitions + footprint; NO 1..K renumbering!)
    pin_defs = pt.get("pin_defs")
    fp_custom = pt.get("footprint")
    if not isinstance(pin_defs, dict) or not pin_defs:
        raise ValueError(
            f"Part '{refdes}' ({mpn} / {lcsc or 'no-LCSC'}) is not in verified_ic_pinouts.json. "
            "Refusing to invent sequential fake pins! Query real pins via `eda_lcsc_pins` (with live=True) "
            "or provide explicit datasheet `pin_defs: {'<real_pin_num>': '<pin_name>'}` + `footprint`."
        )
    if not isinstance(fp_custom, dict):
        raise ValueError(
            f"Custom part '{refdes}' ({mpn}) must specify a structured `footprint` dict "
            "(e.g. `{'auto': 'LQFP64'}` or `{'name': '...', 'designator': 'U', 'pads': [...]}`)."
        )

    full_custom_pins: dict[str, str] = {}
    custom_pin_specs: list[str] = []
    for pnum_k, pname_v in sorted(pin_defs.items(), key=lambda kv: (int(kv[0]) if str(kv[0]).isdigit() else 9999, str(kv[0]))):
        pnum_s = str(pnum_k)
        clean_nm = re.sub(r"[:;\s]+", "_", str(pname_v or pnum_s)).strip("_") or pnum_s
        full_custom_pins[pnum_s] = raw_pins.get(pnum_s, "NC")
        custom_pin_specs.append(f"{pnum_s}:{clean_nm}")

    return {
        "id": refdes,
        "symbol": {
            "name": f"SYM_{refdes}_{re.sub(r'[^A-Za-z0-9]+', '_', mpn)[:18]}",
            "designator": pref,
            "pitch": 30,
            "pins": custom_pin_specs,
        },
        "footprint": fp_custom,
        "name": mpn,
        "value": val_clean,
        "pinoutSource": str(pt.get("pinout_source") or f"Agent datasheet specification ({mpn})"),
        "pins": full_custom_pins,
    }


def build_schematic_from_spec(
    spec: dict[str, Any],
    out_dir: Path,
    *,
    use_client_lib: bool = False,
    auto_hydrate: bool = True,
    hydrated_cache_path: Path | None = None,
    preserve_pcb_placements: dict[str, list[float]] | None = None,
) -> dict[str, Any]:
    """Build a schema-valid multi-sheet `.eprj3` project from an Agent-authored structured circuit spec."""
    board_dir = out_dir.resolve()
    board_dir.mkdir(parents=True, exist_ok=True)

    if use_client_lib:
        doc = client_doctor()
        if not doc["ok"]:
            raise RuntimeError(f"use_client_lib=True requires running EasyEDA Pro Desktop V4.1.94+: {doc}")

    board_name = str(spec.get("board_name") or board_dir.name)
    sheet_names, norm_blocks, norm_parts = _normalize_spec_to_flat_parts_and_blocks(spec)
    if not norm_parts:
        raise ValueError("Schematic spec contains 0 parts; supply `parts` and/or `block_instances`.")

    # Prune any single-pin orphan signal net across the board ONLY when explicitly requested (`prune_single_pin_nets=True`);
    # by default keep Agent's exact wiring so `audit_enet_data` catches accidental cross-sheet typos (`G1_SINGLE_PIN_NET`)!
    if bool(spec.get("prune_single_pin_nets", False)):
        net_counts: dict[str, int] = {}
        for pt in norm_parts:
            for net in pt["pins"].values():
                if net and net.upper() != "NC":
                    net_counts[net] = net_counts.get(net, 0) + 1
        for pt in norm_parts:
            for pno, net in list(pt["pins"].items()):
                if net and net.upper() != "NC" and net_counts.get(net, 0) < 2 and not _is_power_up_net(net) and not _is_gnd_down_net(net):
                    pt["pins"][pno] = "NC"

    powers_dict: dict[str, str] = {"GND": "down"}
    design_parts: list[dict[str, Any]] = []
    meta_by_refdes: dict[str, dict[str, Any]] = {}
    hydrated_parts: list[str] = []

    for pt in norm_parts:
        d_entry = _build_design_part_entry(
            pt,
            use_client_lib=use_client_lib,
            powers_dict=powers_dict,
            auto_hydrate=auto_hydrate,
            hydrated_cache_path=hydrated_cache_path,
            hydrated_log=hydrated_parts,
        )
        design_parts.append(d_entry)
        fp_title = pt["footprint"] if isinstance(pt["footprint"], str) and pt["footprint"] else (
            (find_verified_device_pinout(pt["lcsc"] or pt["mpn"], include_hydrated=True, cache_path=hydrated_cache_path) or {}).get("footprintName") or "SMD"
        )
        meta_by_refdes[pt["id"]] = {
            "mpn": pt["mpn"],
            "lcsc": pt["lcsc"],
            "value": pt["value"] or pt["mpn"],
            "footprint_title": fp_title,
            "dnp": bool(pt["dnp"]),
            "role": pt.get("role", ""),
        }

    board_cfg = spec.get("board") or {}
    total_parts = len(design_parts)
    default_w = max(2400, int(math.ceil(math.sqrt(total_parts) * 430 / 100.0) * 100))
    default_h = max(1800, int(math.ceil(default_w * 0.70 / 100.0) * 100))
    board_w = int(board_cfg.get("width_mil") or default_w)
    board_h = int(board_cfg.get("height_mil") or default_h)
    layers = int(board_cfg.get("layers") or 4)

    part_by_id = {p["id"]: p for p in design_parts}
    pcb_place: dict[str, list[float]] = {}
    kept_pcb_count = 0
    existing_map = preserve_pcb_placements or {}

    new_parts = [p for p in design_parts if p["id"] not in existing_map]
    pcb_cols = max(4, int(math.ceil(math.sqrt(max(1, len(new_parts))))))
    new_idx = 0
    for p in design_parts:
        pid = p["id"]
        if pid in existing_map:
            pcb_place[pid] = list(existing_map[pid])
            kept_pcb_count += 1
        else:
            px = 260 + (new_idx % pcb_cols) * int((board_w - 520) / max(1, pcb_cols - 1))
            py = 260 + (new_idx // pcb_cols) * int((board_h - 520) / max(1, math.ceil(max(1, len(new_parts)) / pcb_cols)))
            pcb_place[pid] = [float(px), float(min(board_h - 220, py)), 0.0]
            new_idx += 1

    # Compute generous Bento Grid schematic placement per sheet (accounting for high-pin-count LQFP-100 symbols!)
    blocks_per_sheet: dict[int, list[int]] = {}
    for b_idx, blk in enumerate(norm_blocks):
        blocks_per_sheet.setdefault(int(blk["sheet"]), []).append(b_idx)

    sch_place: dict[str, list[float]] = {}
    for _s_no, b_indices in sorted(blocks_per_sheet.items()):
        cur_block_y = 340.0
        pair_max_y = cur_block_y
        for col_slot, b_idx in enumerate(b_indices):
            blk = norm_blocks[b_idx]
            bx_origin = 380.0 if (col_slot % 2 == 0) else 2580.0
            if col_slot % 2 == 0:
                pair_max_y = cur_block_y
            by_origin = cur_block_y

            p_ids = blk["parts"]
            sub_cols = 2
            row_y = by_origin
            max_row_y = by_origin
            for k_i, pid in enumerate(p_ids):
                pt_obj = part_by_id[pid]
                p_cnt = len(pt_obj.get("pins") or {})
                part_h = max(230.0, (math.ceil(p_cnt / 2) + 2) * 34.0 + 150.0)
                if k_i > 0 and k_i % sub_cols == 0:
                    row_y = max_row_y + 120.0
                px_s = round((bx_origin + (k_i % sub_cols) * 820.0) / 10.0) * 10.0
                py_s = round((row_y + part_h / 2.0) / 10.0) * 10.0
                sch_place[pid] = [px_s, py_s, 0]
                max_row_y = max(max_row_y, row_y + part_h)

            pair_max_y = max(pair_max_y, max_row_y)
            if col_slot % 2 == 1 or col_slot == len(b_indices) - 1:
                cur_block_y = pair_max_y + 300.0

    draft_design: dict[str, Any] = {
        "name": board_name,
        "sheets": len(sheet_names),
        "sheetNames": sheet_names,
        "board": {"width": board_w, "height": board_h, "layers": layers},
        "powers": powers_dict,
        "blocks": norm_blocks,
        "parts": design_parts,
        "pcb": {"mode": "placed-only", "place": pcb_place},
        "sch": {"place": sch_place, "wires": [], "flags": [], "ports": []},
    }

    draft_path = board_dir.parent / f"_{board_dir.name}_draft_geom.json"
    draft_path.write_text(json.dumps(draft_design, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        geom_res = run_eprj3_script("build", ["--design", str(draft_path), "--dir", str(board_dir), "--geometry"])
    finally:
        draft_path.unlink(missing_ok=True)

    if not geom_res["ok"] or not isinstance(geom_res["data"], dict):
        raise RuntimeError(f"eprj3 --geometry probe failed: {geom_res['stderr'] or geom_res['stdout']}")

    wires: list[dict[str, Any]] = []
    flags: list[dict[str, Any]] = []
    ports: list[dict[str, Any]] = []
    block_extents: dict[int, list[tuple[float, float]]] = {}
    part_to_block_idx = {pid: b_idx for b_idx, blk in enumerate(norm_blocks) for pid in blk["parts"]}

    for gpart in geom_res["data"].get("parts") or []:
        ref = gpart["ref"]
        s_no = int(gpart["sheet"])
        cx, cy, _rot = gpart["place"]
        b_idx = part_to_block_idx.get(ref, 0)
        bb = gpart.get("bbox") or {"x1": -30, "y1": -30, "x2": 30, "y2": 30}
        pts_acc = block_extents.setdefault(b_idx, [])
        pts_acc.extend([(cx + bb["x1"] - 35, cy + bb["y1"] - 35), (cx + bb["x2"] + 75, cy + bb["y2"] + 35)])

        for idx_pin, pin in enumerate(gpart.get("pins") or []):
            net = pin.get("net")
            if not net or str(net).upper() == "NC":
                continue
            px, py = float(pin["sheetAt"][0]), float(pin["sheetAt"][1])
            side_sign = -1.0 if px < cx - 1.0 else (1.0 if px > cx + 1.0 else (-1.0 if idx_pin == 0 else 1.0))

            if _is_gnd_down_net(net):
                stub_x = px + side_sign * 25.0
                flag_y = py - 5.0
                wires.append({"net": net, "sheet": s_no, "label": False, "points": [[px, py], [stub_x, py], [stub_x, flag_y]]})
                flags.append({"net": net, "sheet": s_no, "at": [stub_x, flag_y], "kind": "down"})
                pts_acc.append((stub_x + side_sign * 25.0, flag_y - 28.0))
            elif powers_dict.get(net) == "up":
                stub_x = px + side_sign * 40.0
                flag_y = py + 5.0
                wires.append({"net": net, "sheet": s_no, "label": False, "points": [[px, py], [stub_x, py], [stub_x, flag_y]]})
                flags.append({"net": net, "sheet": s_no, "at": [stub_x, flag_y], "kind": "up"})
                pts_acc.append((stub_x + side_sign * 35.0, flag_y + 28.0))
            else:
                stub_x = px + side_sign * 55.0
                wires.append({"net": net, "sheet": s_no, "label": False, "points": [[px, py], [stub_x, py]]})
                ports.append({"net": net, "sheet": s_no, "at": [stub_x, py], "kind": "BI"})
                pts_acc.append((stub_x + side_sign * 145.0, py))

    frames: dict[str, list[float]] = {}
    for b_idx, pts in block_extents.items():
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        frames[str(b_idx + 1)] = [
            float(math.floor((min(xs) - 35.0) / 10.0) * 10),
            float(math.floor((min(ys) - 30.0) / 10.0) * 10),
            float(math.ceil((max(xs) + 35.0) / 10.0) * 10),
            float(math.ceil((max(ys) + 65.0) / 10.0) * 10),
        ]

    draft_design["sch"] = {
        "place": sch_place,
        "wires": wires,
        "flags": flags,
        "ports": ports,
        "frames": frames,
    }

    build_json_tmp = board_dir.parent / f"_{board_dir.name}_design_build.json"
    build_json_tmp.write_text(json.dumps(draft_design, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        if any(board_dir.glob("*.eprj3")):
            for owned_dir in ("sch", "pcb", "panel", ".tmp"):
                shutil.rmtree(board_dir / owned_dir, ignore_errors=True)
            for idx_file in board_dir.glob("*.eprj3"):
                idx_file.unlink(missing_ok=True)
            (board_dir / ".easyeda-pro-client.json").unlink(missing_ok=True)
        build_flags = ["--design", str(build_json_tmp), "--dir", str(board_dir), "--force", "--allow-intent", "--allow-lint", "--allow-drc"]
        if use_client_lib:
            build_flags.append("--allow-sch-drc")
        build_res = run_eprj3_script("build", build_flags)
    finally:
        build_json_tmp.unlink(missing_ok=True)

    if not build_res["ok"]:
        out_tail = (build_res["stdout"] or "")[-1800:]
        err_tail = (build_res["stderr"] or "")[-1200:]
        raise RuntimeError(f"eprj3 build failed:\nSTDERR: {err_tail}\nSTDOUT_TAIL: {out_tail}")

    _stamp_bom_metadata_into_eprj3(board_dir, meta_by_refdes)
    panel_res = synthesize_offsheet_layout_panels(board_dir, upgrade_bento_dashed=True)

    # Persist normalized flat Agent spec inside project directory so `eda_sch_patch` can execute surgical incremental ECOs
    full_pins_by_id: dict[str, dict[str, str]] = {
        str(dp["id"]): {str(k): str(v) for k, v in (dp.get("pins") or {}).items()}
        for dp in design_parts
    }
    for gpart in geom_res["data"].get("parts") or []:
        gref = str(gpart.get("ref") or "")
        pmap = full_pins_by_id.setdefault(gref, {})
        for gpin in gpart.get("pins") or []:
            pnum = str(gpin.get("num") or "")
            if pnum and pnum not in pmap:
                pmap[pnum] = str(gpin.get("net") or "NC")

    canonical_spec = {
        "schema": "agent-eda-flow/sch-spec/v1",
        "board_name": board_name,
        "use_client_lib": bool(use_client_lib),
        "board": {"width_mil": board_w, "height_mil": board_h, "layers": layers, "stackup": str(board_cfg.get("stackup") or "JLC04161H-7628")},
        "sheets": sheet_names,
        "blocks": norm_blocks,
        "parts": [
            {
                "id": p["id"],
                "ref_prefix": p["ref_prefix"],
                "mpn": p["mpn"],
                "lcsc": p["lcsc"],
                "value": p["value"],
                "footprint": p["footprint"],
                "dnp": p["dnp"],
                "role": p.get("role", ""),
                "sheet": p["sheet"],
                "pins": full_pins_by_id.get(p["id"], p["pins"]),
                **({"pin_defs": p["pin_defs"]} if p.get("pin_defs") else {}),
                **({"pinout_source": p["pinout_source"]} if p.get("pinout_source") else {}),
            }
            for p in norm_parts
        ],
    }
    (board_dir / SPEC_FILENAME).write_text(json.dumps(canonical_spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Record deterministic artifact provenance (tool version + timestamp + canonical spec SHA-256)
    from .provenance import record_build_provenance

    manifest = record_build_provenance(board_dir, stage="sch-build", spec=canonical_spec)

    # Run immediate verification gates so the Agent receives actionable feedback in one round-trip
    eprj3_val = run_eprj3_script("validate", ["--dir", str(board_dir), "--json"])
    eprj3_erc = run_eprj3_script("erc", ["--dir", str(board_dir), "--json"])
    eprj3_lint = run_eprj3_script("lint-layout", ["--dir", str(board_dir), "--json"])
    sch_canvas_audit = audit_schematic_canvas(board_dir, require_offsheet_panel=True)
    enet = extract_enet_from_project(board_dir)
    net_audit = audit_enet_data(enet)
    physics_res = solve_schematic_physics(enet)

    comps_map = enet.get("components") or {}
    total_pins = 0
    unique_nets: set[str] = set()
    for _cid, comp in comps_map.items():
        for pinfo in (comp.get("pinInfoMap") or {}).values():
            total_pins += 1
            nname = str((pinfo or {}).get("net") or "").strip()
            if nname and nname.upper() != "NC":
                unique_nets.add(nname)

    lint_data = eprj3_lint.get("data") if isinstance(eprj3_lint.get("data"), dict) else {}
    total_wires = sum(
        int(((sh.get("counts") or {}).get("wires")) or 0)
        for sh in (lint_data.get("sheets") or [])
        if isinstance(sh, dict)
    )
    erc_data = eprj3_erc.get("data") if isinstance(eprj3_erc.get("data"), dict) else {}
    erc_errors = len(erc_data.get("errors") or [])
    erc_warnings = len(erc_data.get("warnings") or [])
    lint_score = int(lint_data.get("score", 0)) if lint_data else None
    lint_errors = int(lint_data.get("errors", 0)) if lint_data else 0
    lint_warnings = int(lint_data.get("warnings", 0)) if lint_data else 0

    all_passed = bool(
        eprj3_val["ok"]
        and sch_canvas_audit["passed"]
        and net_audit["passed"]
        and physics_res["passed"]
    )
    return {
        "ok": all_passed,
        "project_dir": str(board_dir),
        "spec_file": str(board_dir / SPEC_FILENAME),
        "board_name": board_name,
        "generator": manifest.get("generator"),
        "summary": {
            "total_parts": len(design_parts),
            "sheets": len(sheet_names),
            "blocks": len(norm_blocks),
            "total_pins": total_pins,
            "total_nets": len(unique_nets),
            "total_wires": total_wires,
            "erc_errors": erc_errors,
            "erc_warnings": erc_warnings,
            "lint_score": lint_score,
            "lint_errors": lint_errors,
            "lint_warnings": lint_warnings,
        },
        "sheet_count": len(sheet_names),
        "block_count": len(norm_blocks),
        "part_count": len(design_parts),
        "hydrated_parts": hydrated_parts,
        "preserved_pcb_placements": kept_pcb_count,
        "offsheet_panels": panel_res["sheets_updated"],
        "eprj3_validate_ok": eprj3_val["ok"],
        "eprj3_erc_ok": bool(eprj3_erc["ok"]),
        "eprj3_lint_ok": bool(eprj3_lint["ok"]),
        "erc": erc_data,
        "lint_layout": lint_data,
        "canvas_audit": {
            "passed": sch_canvas_audit["passed"],
            "summary": sch_canvas_audit["summary"],
        },
        "netlist_and_pinmux_audit": {
            "passed": net_audit["passed"],
            "summary": net_audit["summary"],
            "errors": net_audit["errors"],
            "warnings": net_audit["warnings"],
        },
        "physics_audit": {
            "passed": physics_res["passed"],
            "summary": physics_res["summary"],
            "findings": physics_res["findings"],
        },
    }


def _normalize_rewire_pins(raw: Any) -> dict[str, dict[str, str]]:
    """Accept canonical `{des: {pin: net}}` plus common Agent variants (list, dict-of-lists, dotted `U3.89` keys)."""
    if not raw:
        return {}
    out: dict[str, dict[str, str]] = {}
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                raise ValueError(f"rewire_pins list items must be objects; got {type(item).__name__}")
            des = str(item.get("part_id") or item.get("designator") or item.get("ref") or item.get("id") or "").strip()
            pno = str(item.get("pin") or item.get("pin_number") or item.get("pinNumber") or "").strip()
            net = str(item.get("net") or item.get("signal") or "NC").strip() or "NC"
            if not des or not pno:
                raise ValueError(f"rewire_pins list item requires designator/part_id and pin: {item}")
            out.setdefault(des, {})[pno] = net
        return out
    if isinstance(raw, dict):
        for k, v in raw.items():
            key_s = str(k).strip()
            if isinstance(v, dict):
                tgt = out.setdefault(key_s, {})
                for pno, net in v.items():
                    tgt[str(pno).strip()] = str(net).strip() if net else "NC"
            elif isinstance(v, list):
                tgt = out.setdefault(key_s, {})
                for item in v:
                    if not isinstance(item, dict):
                        raise ValueError(f"rewire_pins['{key_s}'] list items must be objects")
                    pno = str(item.get("pin") or item.get("pin_number") or item.get("pinNumber") or "").strip()
                    net = str(item.get("net") or item.get("signal") or "NC").strip() or "NC"
                    if not pno:
                        raise ValueError(f"rewire_pins['{key_s}'] item requires pin: {item}")
                    tgt[pno] = net
            elif "." in key_s and (isinstance(v, str) or v is None):
                des, pno = key_s.split(".", 1)
                out.setdefault(des.strip(), {})[pno.strip()] = str(v).strip() if v else "NC"
            else:
                raise ValueError(
                    "rewire_pins must map designator to {pin: net}, e.g. {'U3': {'89': 'NC', '46': 'MCU_SPI2_SCK'}}"
                )
        return out
    raise ValueError("rewire_pins must be an object `{designator: {pin: net}}` or list of `{part_id, pin, net}`")


def _normalize_rename_nets(raw: Any) -> dict[str, str]:
    if not raw:
        return {}
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items()}
    if isinstance(raw, list):
        out: dict[str, str] = {}
        for item in raw:
            if isinstance(item, dict):
                old = str(item.get("from") or item.get("old") or item.get("src") or "").strip()
                new = str(item.get("to") or item.get("new") or item.get("dst") or "").strip()
                if old and new:
                    out[old] = new
        return out
    raise ValueError("rename_nets must be an object `{old_net: new_net}`")


def _reconstruct_spec_from_eprj3(project_dir: Path) -> dict[str, Any]:
    """Reconstruct a canonical `agent-eda-flow/sch-spec/v1` dict from an existing `.eprj3` folder."""
    spec_file = project_dir / SPEC_FILENAME
    if spec_file.is_file():
        return json.loads(spec_file.read_text(encoding="utf-8"))

    docs = load_project_docs(project_dir)
    sch_pages = [d for d in docs if d.doc_type == "SCH_PAGE"]
    sch_pages.sort(
        key=lambda d: (
            float((d.records.get("META") or (0, "", {}))[2].get("zIndex") or 0.0),
            str((d.records.get("META") or (0, "", {}))[2].get("title") or d.uuid),
        )
    )
    sheet_names: list[str] = []
    sheet_by_des: dict[str, int] = {}
    for s_idx, page in enumerate(sch_pages, 1):
        meta_body = (page.records.get("META") or (0, "", {}))[2]
        stitle = str(meta_body.get("title") or f"Sheet{s_idx}").strip() or f"Sheet{s_idx}"
        sheet_names.append(stitle)
        comp_ids = {rid for rid, (_ln, rt, _b) in page.records.items() if rt == "COMPONENT"}
        desig_by_cid = {
            str(b.get("parentId") or ""): str(b.get("value") or "").strip()
            for _rid, (_ln, rt, b) in page.records.items()
            if rt == "ATTR" and b.get("key") == "Designator"
        }
        for cid in comp_ids:
            des = desig_by_cid.get(cid, "")
            if des and des not in sheet_by_des:
                sheet_by_des[des] = s_idx

    enet = extract_enet_from_project(project_dir)
    _, board_wh = _extract_existing_pcb_placements(project_dir)
    parts_out: list[dict[str, Any]] = []
    for _cid, comp in sorted((enet.get("components") or {}).items()):
        props = comp.get("props") or {}
        des = str(props.get("Designator") or "").strip()
        if not des:
            continue
        m = re.match(r"^([A-Za-z]+)", des)
        pref = m.group(1).upper() if m else "U"
        pmap = comp.get("pinInfoMap") or {}
        pins_dict = {str(pno): (str(pinfo.get("net") or "NC") or "NC") for pno, pinfo in pmap.items()}
        pin_defs = {str(pno): str(pinfo.get("name") or pno) for pno, pinfo in pmap.items()}
        parts_out.append(
            {
                "id": des,
                "ref_prefix": pref,
                "mpn": str(props.get("Manufacturer Part") or props.get("Value") or des),
                "lcsc": str(props.get("Supplier Part") or ""),
                "value": str(props.get("Value") or ""),
                "footprint": str(props.get("FootprintName") or ""),
                "dnp": str(props.get("Add into BOM") or "yes").strip().lower() != "yes",
                "sheet": sheet_by_des.get(des, 1),
                "block": f"Sheet_{sheet_by_des.get(des, 1)}" if sheet_names else "Existing_Circuit",
                "pins": pins_dict,
                "pin_defs": pin_defs,
            }
        )
    return {
        "schema": "agent-eda-flow/sch-spec/v1",
        "board_name": project_dir.name,
        "board": {
            "width_mil": int(board_wh[0]) if board_wh else 4000,
            "height_mil": int(board_wh[1]) if board_wh else 3000,
            "layers": 4,
            "stackup": "JLC04161H-7628",
        },
        "sheets": sheet_names or ["01_主原理图"],
        "parts": parts_out,
    }


def patch_schematic_project(
    project_dir: Path,
    patch: dict[str, Any],
    *,
    out_dir: Path | None = None,
    use_client_lib: bool | None = None,
    eco_md_out: Path | None = None,
    diff_svg_out: Path | None = None,
) -> dict[str, Any]:
    """Apply an Agent-authored incremental ECO patch to an existing `.eprj3` project while preserving PCB coordinates."""
    src_dir = project_dir.resolve()
    target_dir = out_dir.resolve() if out_dir is not None else src_dir

    base_spec = copy.deepcopy(_reconstruct_spec_from_eprj3(src_dir))
    effective_use_client_lib = (
        bool(use_client_lib) if use_client_lib is not None else bool(base_spec.get("use_client_lib", False))
    )
    existing_placements, existing_wh = _extract_existing_pcb_placements(src_dir)
    if existing_wh and "board" in base_spec:
        base_spec["board"].setdefault("width_mil", int(existing_wh[0]))
        base_spec["board"].setdefault("height_mil", int(existing_wh[1]))

    if isinstance(patch.get("board"), dict):
        base_spec.setdefault("board", {}).update(patch["board"])
    if isinstance(patch.get("sheets"), list):
        base_spec["sheets"] = list(patch["sheets"])

    # 1. Remove parts
    remove_ids = {str(x).strip() for x in (patch.get("remove_parts") or [])}
    if remove_ids:
        base_spec["parts"] = [p for p in base_spec.get("parts", []) if p["id"] not in remove_ids]
        for blk in base_spec.get("blocks") or []:
            blk["parts"] = [pid for pid in blk.get("parts", []) if pid not in remove_ids]
        base_spec["blocks"] = [b for b in (base_spec.get("blocks") or []) if b.get("parts")]
        for rid in remove_ids:
            existing_placements.pop(rid, None)

    parts_by_id = {p["id"]: p for p in base_spec.get("parts", [])}

    # 2. Rewire specific pins (`{"U1": {"9": "NC", "70": "MCU_USB_DM", "71": "MCU_USB_DP"}}`)
    for ref_id, pin_updates in _normalize_rewire_pins(patch.get("rewire_pins")).items():
        if ref_id not in parts_by_id:
            raise KeyError(f"rewire_pins target designator '{ref_id}' does not exist in project")
        for pno, new_net in pin_updates.items():
            parts_by_id[ref_id]["pins"][str(pno)] = str(new_net) if new_net else "NC"

    # 3. Update component properties (`value`, `lcsc`, `mpn`, `footprint`, `dnp`, `pins`)
    for ref_id, prop_updates in (patch.get("update_parts") or {}).items():
        if ref_id not in parts_by_id:
            raise KeyError(f"update_parts target designator '{ref_id}' does not exist in project")
        tgt = parts_by_id[ref_id]
        for k in ("mpn", "lcsc", "value", "footprint", "dnp", "role", "sheet"):
            if k in prop_updates:
                tgt[k] = prop_updates[k]
        if isinstance(prop_updates.get("pins"), dict):
            for pno, new_net in prop_updates["pins"].items():
                tgt["pins"][str(pno)] = str(new_net) if new_net else "NC"

    # 4. Rename nets globally
    net_renames: dict[str, str] = _normalize_rename_nets(patch.get("rename_nets"))
    if net_renames:
        for p in base_spec.get("parts", []):
            for pno, cur_net in list(p["pins"].items()):
                if cur_net in net_renames:
                    p["pins"][pno] = net_renames[cur_net]

    # 5. Add new parts or new block_instances
    if patch.get("add_parts"):
        base_spec.setdefault("parts", []).extend(copy.deepcopy(patch["add_parts"]))
    if patch.get("add_block_instances"):
        base_spec.setdefault("block_instances", []).extend(copy.deepcopy(patch["add_block_instances"]))

    # If patching in-place and diff is requested, snapshot source to a sibling temp folder first
    diff_summary: dict[str, Any] | None = None
    if target_dir != src_dir:
        build_out = build_schematic_from_spec(
            base_spec,
            target_dir,
            use_client_lib=effective_use_client_lib,
            preserve_pcb_placements=existing_placements,
        )
        diff_res = diff_projects(src_dir, target_dir, svg_out=diff_svg_out, eco_md_out=eco_md_out)
    else:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_old:
            snap_old = Path(tmp_old) / "before_patch"
            shutil.copytree(src_dir, snap_old)
            build_out = build_schematic_from_spec(
                base_spec,
                target_dir,
                use_client_lib=effective_use_client_lib,
                preserve_pcb_placements=existing_placements,
            )
            diff_res = diff_projects(snap_old, target_dir, svg_out=diff_svg_out, eco_md_out=eco_md_out)

    diff_summary = {
        "risk_assessment": diff_res.get("risk_assessment"),
        "netlist_diff": diff_res.get("netlist_diff"),
        "moved_components_count": (diff_res.get("pcb_diff") or {}).get("moved_components_count", 0),
    }
    build_out["eco_diff_summary"] = diff_summary
    return build_out
