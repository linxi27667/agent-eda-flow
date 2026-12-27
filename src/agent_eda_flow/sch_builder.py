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
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .audit import audit_enet_data
from .blocks import instantiate_block
from .carbon_decomposer import decompose_carbon_subblocks
from .carbon_topologies import auto_arrange_ic_symbol_pins
from .diff_engine import diff_projects
from .eda_client_bridge import (
    client_doctor,
    convert_resolved_syslib_to_verified_device,
    find_verified_device_pinout,
    hydrate_device_pinout_live,
    lcsc_search_parts,
)
from .eprj3_bridge import run_eprj3_script
from .eprj3_parser import extract_enet_from_project, load_project_docs, parse_pcb_from_docs
from .parts_catalog import packages_compatible, parse_canonical_package, standardize_part_spec
from .physics_solver import solve_schematic_physics
from .sch_engine import (
    audit_schematic_canvas,
    polish_schematic_titles_and_symbol_headers,
    settle_generated_terminal_labels,
    synthesize_offsheet_layout_panels,
)
from .sch_topology_layout import (
    align_to_paper_margin,
    auto_split_multi_unit_parts,
    group_schematic_conductors,
    pack_printed_sheets,
    plan_landscape_bento_placements,
    route_datasheet_schematic_wires,
    truncate_mux_pin_name,
)
from .si_pi_engine import JLCPCB_STACKUPS, StackupPreset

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
    "VBUS_5V",
    "V5V",
    "VCC3V8",
    "VDD3V3",
    "VCC3V3",
    "V3V3",
    "VDD3V3_ETH",
    "VDDA_3V3",
    "VDD1V8",
    "V1V8",
    "VDD_HP",
    "V1V2",
}
GND_RAILS_DOWN = {"GND", "AGND", "PGND", "DGND"}


_POWER_VOLT_RE = re.compile(
    r"^\+?(?:1V[0-9]|1\.[0-9]V|2V[58]|3V[038]|3\.3V|5V|5\.0V|12V|24V)(?:_[A-Z0-9]+)?$",
    re.IGNORECASE,
)
_NON_POWER_SIGNAL_SUFFIX_RE = re.compile(
    r"(?:_EN|_FB|_SW|_LX|_PG|_PGOOD|_BST|_BOOT|_SS|_COMP|_SENSE|_ISNS|_CTRL|_MON|_DET|"
    r"_DRV|_GATE|_PWM|_STAT|_FAULT|_GOOD|_OK|_MODE|_SYNC|_RST|_CLK|_DATA|_SDA|_SCL|"
    r"_INT|_IRQ|_CS|_TX|_RX|_DN|_DP|_DM|_LED|_DIV|_ADC|_DAC|_SHDN|_SLEEP|_WAKE|"
    r"_P|_N|_POS|_NEG|_PLUS|_MINUS|_[CFDRLUQ]\d+)$",
    re.IGNORECASE,
)

_EXPLICIT_POWER_OR_BUS_NET_RE = re.compile(
    r"^(?:"
    r"(?:VCC|VDD|VBUS|VPP|VTT|VIN|VBAT|VOUT|AVDD|DVDD|PVDD|VDDA|VREF|VSYS|VMOT|VPWR|PWR)(?:_|$|[0-9])|"
    r"(?:SW|LX|BOOT|BST)(?:_|$|[0-9])|"
    r"(?:USB|ETH|RGMII|RMII|MDIO|MDC|HDMI|PCIE|DDR|LPDDR|MIPI|CSI|DSI|RF|ANT|CAN|CANFD|RS485|RS232|"
    r"I2C|SPI|QSPI|FSPI|SDMMC|SDIO|UART|I2S|PCM|CLK|XTAL|OSC|SWD|JTAG|FMC|FSMC)(?:_|$|[0-9])"
    r")|"
    r"(?:_SW|_LX|_BOOT|_BST|_DP|_DM|_TXP|_TXN|_RXP|_RXN|_CLKP|_CLKN|_DIFF_P|_DIFF_N|_SDA|_SCL|_SCK|_MOSI|_MISO|_CLK)$",
    re.IGNORECASE,
)


def _is_power_up_net(net: str) -> bool:
    u = (net or "").strip().upper()
    if not u or _NON_POWER_SIGNAL_SUFFIX_RE.search(u):
        return False
    return bool(
        u in POWER_RAILS_UP
        or u in {"VBUS", "VBAT", "VIN"}
        or u.startswith((
            "VCC",
            "VDD",
            "VIN_",
            "VBUS_",
            "VBAT_",
            "24V_EXT",
            "VCC5V_ISO",
            "VDD3V3_ISO",
            "AVDD",
            "DVDD",
            "PVDD",
            "VDDA",
            "AVCC",
            "DVCC",
            "PVCC",
            "VCCA",
        ))
        or _POWER_VOLT_RE.match(u)
    )


_DEFAULT_STACKUP_BY_LAYERS: dict[int, str] = {
    2: "JLC-2L-1.6MM",
    4: "JLC04161H-7628",
    6: "JLC06161H-3313",
    8: "JLC08161H-3313",
    10: "JLC10161H-3313",
    12: "JLC12161H-3313",
}
_SUPPORTED_PCB_LAYERS: frozenset[int] = frozenset(
    {p.layers for p in JLCPCB_STACKUPS.values()} | set(_DEFAULT_STACKUP_BY_LAYERS.keys())
)
_STACKUPS_BY_UPPER: dict[str, StackupPreset] = {k.upper(): v for k, v in JLCPCB_STACKUPS.items()}


def _lookup_stackup_preset(stackup: str | None) -> StackupPreset | None:
    s = str(stackup or "").strip()
    if not s:
        return None
    return JLCPCB_STACKUPS.get(s) or _STACKUPS_BY_UPPER.get(s.upper())


def _infer_layers_from_stackup(stackup: str | None) -> int | None:
    s = str(stackup or "").strip().upper()
    if not s:
        return None
    preset = _lookup_stackup_preset(s)
    if preset is not None:
        return int(preset.layers)
    m_jlc = re.search(r"JLC(\d{2})\d{3}", s)
    if m_jlc:
        val = int(m_jlc.group(1))
        if val > 0:
            return val
    m_l = re.search(r"(?:^|[-_])(\d{1,2})L(?:[-_]|$)", s)
    if m_l:
        val = int(m_l.group(1))
        if val > 0:
            return val
    return None


def _default_stackup_for_layers(layers: int) -> str:
    if layers not in _DEFAULT_STACKUP_BY_LAYERS:
        raise ValueError(
            f"Unsupported PCB layer count: {layers}. Supported layer counts: {sorted(_SUPPORTED_PCB_LAYERS)}"
        )
    return _DEFAULT_STACKUP_BY_LAYERS[layers]


def _resolve_board_layers_and_stackup(spec: dict[str, Any]) -> tuple[int, str]:
    """Resolve `(layers, stackup)` via unified `stackup_resolver` without silent tier aliasing or conflict suppression.

    Accepts nested `board.layers`/`board.stackup`/`board.custom_stackup` and top-level
    `pcb_layers`/`layers`/`stackup`/`custom_stackup`. Raises `ValueError` on unsupported
    layer counts (e.g. 1, 14, 16, 32) or conflicting `(layers, stackup)` declarations.
    """
    from .stackup_resolver import resolve_board_layers_and_stackup

    board_cfg = spec.get("board") if isinstance(spec.get("board"), dict) else {}

    raw_stackups = [
        str(v).strip()
        for v in (board_cfg.get("stackup"), spec.get("stackup"))
        if v is not None and str(v).strip()
    ]
    if len({s.upper() for s in raw_stackups}) > 1:
        raise ValueError(f"Conflicting stackup declarations: {raw_stackups}")
    raw_stackup = raw_stackups[0] if raw_stackups else None

    raw_layer_vals = [
        v
        for v in (board_cfg.get("layers"), spec.get("pcb_layers"), spec.get("layers"))
        if v is not None
    ]
    parsed_layers: list[int] = []
    for lv in raw_layer_vals:
        if isinstance(lv, bool):
            raise ValueError(f"Invalid boolean PCB layer count: {lv!r}")
        try:
            parsed_layers.append(int(lv))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid PCB layer count: {lv!r}") from exc
    if len(set(parsed_layers)) > 1:
        raise ValueError(f"Conflicting layer count declarations: {parsed_layers}")
    layers: int | None = parsed_layers[0] if parsed_layers else None

    # Primary unified resolution path via stackup_resolver (handles registered presets, custom_stackup,
    # explicit conflict rejection, and honest UNSUPPORTED rejection for 1/14/16/32L).
    try:
        return resolve_board_layers_and_stackup(spec, default_layers=4)
    except ValueError:
        # Backward-compatible allowance ONLY for an unregistered vendor code whose encoded layer count
        # explicitly matches a supported registered tier (e.g. `{"board": {"layers": 6, "stackup": "JLC06161H-7628"}}`),
        # while still strictly rejecting unsupported layer counts or layer/stackup conflicts.
        if raw_stackup and _lookup_stackup_preset(raw_stackup) is None and not (
            board_cfg.get("custom_stackup") or spec.get("custom_stackup")
        ):
            inferred = _infer_layers_from_stackup(raw_stackup)
            if (
                inferred is not None
                and inferred in _SUPPORTED_PCB_LAYERS
                and (layers is None or layers == inferred)
            ):
                return inferred, raw_stackup
        raise


def _extract_declared_net_names(raw: Any) -> set[str]:
    out: set[str] = set()
    if raw is None:
        return out
    if isinstance(raw, str):
        s = raw.strip()
        if s:
            out.add(s)
    elif isinstance(raw, dict):
        for k, v in raw.items():
            if isinstance(k, str) and k.strip() and k.lower() not in {"p", "n", "pos", "neg", "plus", "minus", "name", "net", "width", "width_mil", "impedance", "target_ohm"}:
                out.add(k.strip())
            if isinstance(v, (str, list, tuple, dict)):
                if isinstance(k, str) and k.lower() in {"p", "n", "pos", "neg", "plus", "minus", "name", "net", "nets", "pair", "members"}:
                    out.update(_extract_declared_net_names(v))
                elif isinstance(v, (list, tuple, dict)):
                    out.update(_extract_declared_net_names(v))
    elif isinstance(raw, (list, tuple, set)):
        for item in raw:
            out.update(_extract_declared_net_names(item))
    return out


def _collect_preserved_intra_block_nets(
    spec: dict[str, Any],
    wires: list[dict[str, Any]],
    flags: list[dict[str, Any]],
    ports: list[dict[str, Any]],
) -> dict[int, set[str]]:
    """Collect intra-block named nets per sheet that must emit native `ATTR key="NET"` instead of collapsing to `$...`."""
    declared_explicit: set[str] = set()
    containers = [
        spec,
        spec.get("board") if isinstance(spec.get("board"), dict) else {},
        spec.get("routing") if isinstance(spec.get("routing"), dict) else {},
        spec.get("constraints") if isinstance(spec.get("constraints"), dict) else {},
    ]
    for box in containers:
        for key in ("power_nets", "diff_pairs", "rf_nets", "custom_widths", "preserved_nets"):
            if key in box:
                declared_explicit.update(_extract_declared_net_names(box.get(key)))
    declared_upper = {n.upper() for n in declared_explicit if n}

    flagged_or_ported: set[tuple[int, str]] = set()
    for term in [*flags, *ports]:
        t_net = str(term.get("net") or "").strip()
        if t_net:
            flagged_or_ported.add((int(term.get("sheet", 1)), t_net))

    labeled_by_sheet: dict[int, set[str]] = {}
    for w in wires:
        s_no = int(w.get("sheet", 1))
        net = str(w.get("net") or "").strip()
        if not net or net.upper() == "NC" or net.startswith(("_", "$")):
            continue
        if (s_no, net) in flagged_or_ported:
            continue
        if net in declared_explicit or net.upper() in declared_upper or _EXPLICIT_POWER_OR_BUS_NET_RE.search(net):
            labeled_by_sheet.setdefault(s_no, set()).add(net)
    return labeled_by_sheet


def _is_gnd_down_net(net: str) -> bool:
    u = (net or "").strip().upper()
    return bool(
        u in GND_RAILS_DOWN
        or u in {"VSS", "VSSA", "AVSS", "DVSS", "TVSS", "CHS_GND"}
        or u.startswith(("GND_ISO", "GND_", "GNDA", "GNDP"))
        or u.endswith(("_GND", "_VSS"))
    )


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


def _get_syslib_geo_cache_path(syslib_cache_path: Path | None = None) -> Path:
    if syslib_cache_path is not None:
        return syslib_cache_path.resolve()
    return Path(tempfile.gettempdir()) / "agent-eda-syslib-geo-cache-v1.json"


def _extract_syslib_record_meta(raw_row: dict[str, Any]) -> dict[str, str]:
    """Extract catalog parity fields (`manufacturer`, `description`, `supplierFootprint`, `libraryUuid`, `footprintName`) from a `SYS_LIB` row."""
    other = raw_row.get("otherProperty") if isinstance(raw_row.get("otherProperty"), dict) else {}
    out: dict[str, str] = {}
    pairs = (
        ("manufacturer", raw_row.get("manufacturer") or other.get("Manufacturer")),
        ("description", raw_row.get("description") or other.get("Description")),
        ("supplierFootprint", raw_row.get("supplierFootprint") or other.get("Supplier Footprint")),
        ("footprintName", raw_row.get("footprintName") or (raw_row.get("footprint") or {}).get("name") if isinstance(raw_row.get("footprint"), dict) else raw_row.get("footprintName")),
        ("libraryUuid", raw_row.get("libraryUuid")),
        ("deviceUuid", raw_row.get("uuid") or raw_row.get("deviceUuid")),
        ("deviceSource", raw_row.get("source")),
    )
    for k, v in pairs:
        s = str(v or "").strip()
        if s:
            out[k] = s
    return out


def _lookup_syslib_geo_cache_row(
    identifier: str,
    *,
    syslib_cache_path: Path | None = None,
) -> dict[str, Any] | None:
    ident_up = (identifier or "").strip().upper()
    if not ident_up:
        return None
    p = _get_syslib_geo_cache_path(syslib_cache_path)
    if not p.is_file():
        return None
    try:
        cache = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(cache, dict):
        return None

    best: dict[str, Any] | None = None
    best_score = -1
    for ck, row in cache.items():
        if not isinstance(row, dict) or row.get("error"):
            continue
        sym = row.get("symbol") or {}
        if not isinstance(sym, dict) or not (sym.get("pins") or []):
            continue
        sup = str(row.get("supplierId") or row.get("lcsc") or "").strip().upper()
        name = str(row.get("name") or row.get("manufacturerPart") or "").strip().upper()
        key_lcsc = ""
        key_name = ""
        if isinstance(ck, str) and ck.startswith("["):
            try:
                parsed_ck = json.loads(ck)
                if isinstance(parsed_ck, list) and len(parsed_ck) >= 2:
                    key_lcsc = str(parsed_ck[0] or "").strip().upper()
                    key_name = str(parsed_ck[1] or "").strip().upper()
            except json.JSONDecodeError:
                pass
        if ident_up not in {sup, name, key_lcsc, key_name}:
            continue
        has_pads = isinstance(row.get("footprint"), dict) and bool(row["footprint"].get("pads") or [])
        pin_cnt = len(sym.get("pins") or [])
        score = (1000 if has_pads else 0) + (50 if sup == ident_up else 0) + min(pin_cnt, 500)
        if score > best_score:
            best_score = score
            best = row
    return best


def _find_pinout_with_syslib_fallback(
    identifier: str,
    *,
    hydrated_cache_path: Path | None = None,
    syslib_cache_path: Path | None = None,
) -> dict[str, Any] | None:
    """Unified lookup across verified catalog, `hydrated_pinouts.json`, and `agent-eda-syslib-geo-cache-v1.json`."""
    ident = (identifier or "").strip()
    if not ident:
        return None
    hit = find_verified_device_pinout(ident, include_hydrated=True, cache_path=hydrated_cache_path)
    geo_row = _lookup_syslib_geo_cache_row(ident, syslib_cache_path=syslib_cache_path)
    if hit is not None:
        if geo_row is not None:
            merged = dict(hit)
            extra = _extract_syslib_record_meta(geo_row)
            for k, v in extra.items():
                if not merged.get(k) or (k == "footprintName" and merged.get(k) == "SMD"):
                    merged[k] = v
            return merged
        return hit
    if geo_row is None:
        return None
    converted = convert_resolved_syslib_to_verified_device(geo_row)
    if converted is None:
        return None
    extra = _extract_syslib_record_meta(geo_row)
    for k, v in extra.items():
        if not converted.get(k) or (k == "footprintName" and converted.get(k) == "SMD"):
            converted[k] = v
    return converted


def _align_live_split_syslib_devices(
    board_dir: Path,
    live_split_meta: dict[str, dict[str, Any]],
) -> int:
    """Align Wave-2 `liveSplitFromSysLib` DEVICE/FOOTPRINT META and SCH_PAGE ATTR rows with native `SYS_LIB`.

    Eliminates EasyEDA Pro `ATTRMATCHCODE` warnings by restoring verbatim catalog `Manufacturer`,
    `Description`, `Supplier Footprint`, and `FOOTPRINT META title`, setting `Name="={Manufacturer Part}"`,
    and stripping conflicting component-level `ATTR` overrides (`Value`, `Add into BOM`, `Convert to PCB`).
    """
    if not live_split_meta:
        return 0
    drop_comp_attrs = {"Value", "Add into BOM", "Convert to PCB"}
    target_files = [
        f for f in sorted(board_dir.rglob("*"))
        if f.is_file() and f.suffix.lower() in {".epru", ".esch2", ".epcb2"}
    ]
    # Pass 1: discover component IDs, DEVICE UUIDs, and FOOTPRINT UUIDs for live-split refs
    dev_to_meta: dict[str, dict[str, Any]] = {}
    fp_to_meta: dict[str, dict[str, Any]] = {}
    for fpath in target_files:
        lines = fpath.read_text(encoding="utf-8").splitlines()
        comp_ref: dict[str, str] = {}
        comp_dev: dict[str, str] = {}
        comp_fp: dict[str, str] = {}
        cur_doc = ""
        cur_uuid = ""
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
            if h.get("type") == "DOCHEAD":
                cur_doc = str(b.get("docType") or "")
                cur_uuid = str(b.get("uuid") or "")
                continue
            if cur_doc == "SCH_PAGE":
                rt = h.get("type")
                if rt == "COMPONENT" and h.get("id"):
                    if b.get("deviceUuid"):
                        comp_dev[str(h["id"])] = str(b["deviceUuid"])
                    if b.get("footprintUuid"):
                        comp_fp[str(h["id"])] = str(b["footprintUuid"])
                elif rt == "ATTR" and b.get("parentId"):
                    pid = str(b["parentId"])
                    key = str(b.get("key") or "")
                    val = str(b.get("value") or "").strip()
                    if key == "Designator" and val:
                        base_ref = val.split(".", 1)[0]
                        if base_ref in live_split_meta:
                            comp_ref[pid] = base_ref
                    elif key == "Device" and val:
                        comp_dev[pid] = val
                    elif key == "Footprint" and val:
                        comp_fp[pid] = val
            elif cur_doc == "DEVICE" and h.get("type") == "META" and cur_uuid in dev_to_meta:
                fp_u = str((b.get("attributes") or {}).get("Footprint") or "").strip()
                if fp_u:
                    fp_to_meta[fp_u] = dev_to_meta[cur_uuid]
        for pid, base_ref in comp_ref.items():
            meta = live_split_meta[base_ref]
            if pid in comp_dev:
                dev_to_meta[comp_dev[pid]] = meta
            if pid in comp_fp:
                fp_to_meta[comp_fp[pid]] = meta

    # Collect any footprint UUIDs linked from matched DEVICE META docs across all files
    for fpath in target_files:
        lines = fpath.read_text(encoding="utf-8").splitlines()
        cur_doc = ""
        cur_uuid = ""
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
            if h.get("type") == "DOCHEAD":
                cur_doc = str(b.get("docType") or "")
                cur_uuid = str(b.get("uuid") or "")
                continue
            if cur_doc == "DEVICE" and h.get("type") == "META" and cur_uuid in dev_to_meta:
                fp_u = str((b.get("attributes") or {}).get("Footprint") or "").strip()
                if fp_u:
                    fp_to_meta[fp_u] = dev_to_meta[cur_uuid]

    # Pass 2: rewrite FOOTPRINT META title, DEVICE META attributes, and drop conflicting SCH_PAGE ATTR rows
    updated_records = 0
    for fpath in target_files:
        lines = fpath.read_text(encoding="utf-8").splitlines()
        split_comp_ids: set[str] = set()
        cur_doc = ""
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
            if h.get("type") == "DOCHEAD":
                cur_doc = str(b.get("docType") or "")
                continue
            if cur_doc == "SCH_PAGE" and h.get("type") == "ATTR" and b.get("key") == "Designator" and b.get("parentId"):
                val = str(b.get("value") or "").strip()
                if val.split(".", 1)[0] in live_split_meta:
                    split_comp_ids.add(str(b["parentId"]))

        out_lines: list[str] = []
        cur_doc = ""
        cur_uuid = ""
        dirty = False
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
                cur_doc = str(b.get("docType") or "")
                cur_uuid = str(b.get("uuid") or "")
                out_lines.append(ln)
                continue
            if cur_doc == "FOOTPRINT" and h.get("type") == "META" and cur_uuid in fp_to_meta:
                fp_title = str(fp_to_meta[cur_uuid].get("footprintName") or "").strip()
                if fp_title and b.get("title") != fp_title:
                    b["title"] = fp_title
                    hs_c = json.dumps(h, ensure_ascii=False, separators=(",", ":"))
                    bs_c = json.dumps(b, ensure_ascii=False, separators=(",", ":"))
                    out_lines.append(f"{hs_c}||{bs_c}|")
                    dirty = True
                    updated_records += 1
                    continue
            if cur_doc == "DEVICE" and h.get("type") == "META" and cur_uuid in dev_to_meta:
                meta = dev_to_meta[cur_uuid]
                dev_src = str(meta.get("deviceSource") or "").strip()
                if not dev_src and meta.get("deviceUuid") and meta.get("libraryUuid"):
                    dev_src = f"{meta['deviceUuid']}|{meta['libraryUuid']}"
                if dev_src:
                    b["source"] = dev_src
                attrs = dict(b.get("attributes") or {})
                des_pref = str(meta.get("designator") or "U").rstrip("?").strip() or "U"
                attrs["Designator"] = f"{des_pref}?"
                if meta.get("mpn"):
                    attrs["Name"] = "={Manufacturer Part}"
                    attrs["Manufacturer Part"] = str(meta["mpn"])
                if meta.get("manufacturer"):
                    attrs["Manufacturer"] = str(meta["manufacturer"])
                if meta.get("lcsc"):
                    attrs["Supplier"] = str(meta.get("supplier") or "LCSC")
                    attrs["Supplier Part"] = str(meta["lcsc"])
                if meta.get("supplierFootprint"):
                    attrs["Supplier Footprint"] = str(meta["supplierFootprint"])
                if meta.get("description"):
                    attrs["Description"] = str(meta["description"])
                attrs.pop("Value", None)
                fp_uuid = str(attrs.get("Footprint") or "").strip()
                fp_title = str(meta.get("footprintName") or "").strip()
                if fp_uuid and fp_title:
                    attrs["FootprintName"] = json.dumps(
                        {"name": fp_title, "uuid": fp_uuid, "source": ""},
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                if meta.get("dnp"):
                    attrs["Add into BOM"] = "no"
                b["attributes"] = attrs
                hs_c = json.dumps(h, ensure_ascii=False, separators=(",", ":"))
                bs_c = json.dumps(b, ensure_ascii=False, separators=(",", ":"))
                out_lines.append(f"{hs_c}||{bs_c}|")
                dirty = True
                updated_records += 1
                continue
            if cur_doc == "SCH_PAGE" and h.get("type") == "ATTR" and str(b.get("parentId")) in split_comp_ids:
                ak = str(b.get("key") or "")
                if ak in drop_comp_attrs:
                    dirty = True
                    updated_records += 1
                    continue
                if ak == "Footprint" and b.get("value") is not None:
                    b["value"] = None
                    hs_c = json.dumps(h, ensure_ascii=False, separators=(",", ":"))
                    bs_c = json.dumps(b, ensure_ascii=False, separators=(",", ":"))
                    out_lines.append(f"{hs_c}||{bs_c}|")
                    dirty = True
                    updated_records += 1
                    continue
            out_lines.append(ln)
        if dirty:
            with fpath.open("w", encoding="utf-8", newline="\n") as fh:
                fh.write("\n".join(out_lines) + "\n")
    return updated_records


def _stamp_bom_metadata_into_eprj3(
    board_dir: Path, meta_by_refdes: dict[str, dict[str, Any]], *, dnp_only: bool = False
) -> None:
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
            if not rdes:
                continue
            base_rdes = rdes.split(".", 1)[0]
            if rdes in meta_by_refdes:
                dev_to_ref[duuid] = rdes
            elif base_rdes in meta_by_refdes:
                dev_to_ref[duuid] = base_rdes

    for fpath in target_files:
        lines = fpath.read_text(encoding="utf-8").splitlines()
        comp_ref_local: dict[str, str] = {}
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
            if h.get("type") == "ATTR" and b.get("key") == "Designator" and b.get("parentId") and b.get("value"):
                comp_ref_local[str(b["parentId"])] = str(b["value"])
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
            if h.get("type") == "ATTR" and b.get("key") == "Add into BOM" and b.get("parentId"):
                rdes = comp_ref_local.get(str(b["parentId"]))
                base_rdes = rdes.split(".", 1)[0] if rdes else ""
                m_key = rdes if (rdes and rdes in meta_by_refdes) else (base_rdes if base_rdes in meta_by_refdes else "")
                if m_key:
                    m = meta_by_refdes[m_key]
                    b["value"] = "no" if m["dnp"] else "yes"
                    hs_clean = json.dumps(h, ensure_ascii=False, separators=(",", ":"))
                    bs_clean = json.dumps(b, ensure_ascii=False, separators=(",", ":"))
                    out_lines.append(f"{hs_clean}||{bs_clean}|")
                    continue
            if cur_doc_type == "DEVICE" and h.get("type") == "META" and cur_doc_uuid in dev_to_ref:
                m = meta_by_refdes[dev_to_ref[cur_doc_uuid]]
                if dnp_only and not m.get("dnp"):
                    out_lines.append(ln)
                    continue
                attrs = dict(b.get("attributes") or {})
                if not dnp_only:
                    attrs["Manufacturer Part"] = m["mpn"]
                    if m.get("lcsc"):
                        attrs["Supplier Part"] = m["lcsc"]
                        attrs.setdefault("Supplier", str(m.get("supplier") or "LCSC"))
                    if m.get("manufacturer"):
                        attrs["Manufacturer"] = str(m["manufacturer"])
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


def _sync_multi_unit_attributes_in_eprj3(
    board_dir: Path,
    meta_by_refdes: dict[str, dict[str, Any]],
    multi_unit_bases: set[str] | None = None,
    *,
    is_live_client_lib: bool = False,
) -> int:
    """Sync `Manufacturer Part`, `Supplier Part`, `Supplier`, `Manufacturer`, and `Value` identically
    across ALL schematic sub-units (`U6.1`, `U6.2`, ...) and their embedded `DEVICE META` records.

    Eliminates EasyEDA Pro V4.1.128 `ATTRMATCHCODE` warnings caused by divergent sub-unit attributes.
    """
    target_files = [
        f for f in sorted(board_dir.rglob("*"))
        if f.is_file() and f.suffix.lower() in {".epru", ".esch2", ".epcb2"}
    ]
    if not target_files:
        return 0

    declared_bases = {str(b).split(".", 1)[0] for b in (multi_unit_bases or set()) if str(b).strip()}

    # Pass 1: Discover all multi-unit base designators, component IDs, device UUIDs, and existing attribute values.
    base_instances: dict[str, int] = {}
    dev_to_base: dict[str, str] = {}
    discovered_attrs: dict[str, dict[str, str]] = {}

    def _merge_attr(base_ref: str, key: str, val: Any) -> None:
        s = str(val or "").strip()
        if not s:
            return
        bucket = discovered_attrs.setdefault(base_ref, {})
        if not bucket.get(key):
            bucket[key] = s

    for fpath in target_files:
        lines = fpath.read_text(encoding="utf-8").splitlines()
        cur_doc = ""
        cur_uuid = ""
        comp_base: dict[str, str] = {}
        comp_dev: dict[str, str] = {}
        comp_attrs_local: dict[str, dict[str, str]] = {}
        dev_meta_local: dict[str, dict[str, Any]] = {}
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
            rt = h.get("type")
            if rt == "DOCHEAD":
                cur_doc = str(b.get("docType") or "")
                cur_uuid = str(b.get("uuid") or "")
                continue
            if cur_doc == "DEVICE" and rt == "META" and cur_uuid:
                dev_meta_local[cur_uuid] = dict(b.get("attributes") or {})
            elif cur_doc == "SCH_PAGE":
                if rt == "COMPONENT" and h.get("id") and b.get("deviceUuid"):
                    comp_dev[str(h["id"])] = str(b["deviceUuid"])
                elif rt == "ATTR" and b.get("parentId"):
                    pid = str(b["parentId"])
                    ak = str(b.get("key") or "")
                    av = str(b.get("value") or "").strip()
                    if ak == "Designator" and av:
                        base_r = av.split(".", 1)[0]
                        comp_base[pid] = base_r
                        base_instances[base_r] = base_instances.get(base_r, 0) + 1
                    elif ak == "Device" and av:
                        comp_dev[pid] = av
                    elif ak in {"Manufacturer Part", "Supplier Part", "Supplier", "Manufacturer", "Value"} and av:
                        comp_attrs_local.setdefault(pid, {})[ak] = av
        for pid, base_r in comp_base.items():
            du = comp_dev.get(pid)
            if du:
                dev_to_base[du] = base_r
                dm = dev_meta_local.get(du) or {}
                for k_sync in ("Manufacturer Part", "Supplier Part", "Supplier", "Manufacturer", "Value"):
                    _merge_attr(base_r, k_sync, dm.get(k_sync))
            for k_sync, v_sync in (comp_attrs_local.get(pid) or {}).items():
                _merge_attr(base_r, k_sync, v_sync)

    active_bases = {b for b, cnt in base_instances.items() if cnt >= 2} | declared_bases
    if not active_bases:
        return 0

    canonical_by_base: dict[str, dict[str, str]] = {}
    for base_r in sorted(active_bases):
        m = meta_by_refdes.get(base_r) or {}
        disc = discovered_attrs.get(base_r) or {}
        mpn = str(m.get("mpn") or disc.get("Manufacturer Part") or "").strip()
        lcsc = str(m.get("lcsc") or disc.get("Supplier Part") or "").strip()
        supplier = str(m.get("supplier") or disc.get("Supplier") or ("LCSC" if lcsc else "")).strip()
        manufacturer = str(m.get("manufacturer") or disc.get("Manufacturer") or "").strip()
        value = str(m.get("value") or disc.get("Value") or "").strip()
        synced: dict[str, str] = {}
        if mpn:
            synced["Manufacturer Part"] = mpn
        if lcsc:
            synced["Supplier Part"] = lcsc
            if supplier:
                synced["Supplier"] = supplier
        if manufacturer:
            synced["Manufacturer"] = manufacturer
        if value and not is_live_client_lib:
            synced["Value"] = value
        if synced:
            canonical_by_base[base_r] = synced

    if not canonical_by_base:
        return 0

    # Pass 2: Rewrite DEVICE META and SCH_PAGE sub-unit ATTRs identically across all files.
    updated_records = 0
    for fpath in target_files:
        lines = fpath.read_text(encoding="utf-8").splitlines()
        cur_doc = ""
        sch_comp_base: dict[str, str] = {}
        sch_comp_existing_attrs: dict[str, set[str]] = {}
        max_ticket = 0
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
            tk = h.get("ticket")
            if isinstance(tk, int) and tk > max_ticket:
                max_ticket = tk
            if h.get("type") == "DOCHEAD":
                cur_doc = str(b.get("docType") or "")
                continue
            if cur_doc == "SCH_PAGE" and h.get("type") == "ATTR" and b.get("parentId"):
                pid = str(b["parentId"])
                ak = str(b.get("key") or "")
                av = str(b.get("value") or "").strip()
                if ak == "Designator" and av:
                    base_r = av.split(".", 1)[0]
                    if base_r in canonical_by_base:
                        sch_comp_base[pid] = base_r
                if ak:
                    sch_comp_existing_attrs.setdefault(pid, set()).add(ak)

        out_lines: list[str] = []
        cur_doc = ""
        cur_uuid = ""
        dirty = False
        inserted_for_comp: set[str] = set()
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
            rt = h.get("type")
            if rt == "DOCHEAD":
                cur_doc = str(b.get("docType") or "")
                cur_uuid = str(b.get("uuid") or "")
                out_lines.append(ln)
                continue
            if cur_doc == "DEVICE" and rt == "META" and cur_uuid in dev_to_base:
                base_r = dev_to_base[cur_uuid]
                sync_map = canonical_by_base.get(base_r)
                if sync_map:
                    attrs = dict(b.get("attributes") or {})
                    changed_dm = False
                    for sk, sv in sync_map.items():
                        if attrs.get(sk) != sv:
                            attrs[sk] = sv
                            changed_dm = True
                    if changed_dm:
                        b["attributes"] = attrs
                        hs_c = json.dumps(h, ensure_ascii=False, separators=(",", ":"))
                        bs_c = json.dumps(b, ensure_ascii=False, separators=(",", ":"))
                        out_lines.append(f"{hs_c}||{bs_c}|")
                        dirty = True
                        updated_records += 1
                        continue
            if cur_doc == "SCH_PAGE" and rt == "ATTR" and str(b.get("parentId") or "") in sch_comp_base:
                pid = str(b["parentId"])
                base_r = sch_comp_base[pid]
                sync_map = canonical_by_base[base_r]
                ak = str(b.get("key") or "")
                if ak in sync_map and b.get("value") != sync_map[ak]:
                    b["value"] = sync_map[ak]
                    hs_c = json.dumps(h, ensure_ascii=False, separators=(",", ":"))
                    bs_c = json.dumps(b, ensure_ascii=False, separators=(",", ":"))
                    out_lines.append(f"{hs_c}||{bs_c}|")
                    dirty = True
                    updated_records += 1
                    continue
                out_lines.append(ln)
                if ak == "Designator" and pid not in inserted_for_comp:
                    inserted_for_comp.add(pid)
                    existing_keys = sch_comp_existing_attrs.get(pid, set())
                    for sk, sv in sync_map.items():
                        if sk in existing_keys:
                            continue
                        max_ticket += 1
                        new_h = {"type": "ATTR", "ticket": max_ticket, "id": secrets.token_hex(8)}
                        new_b = {
                            "x": None,
                            "y": None,
                            "rotation": None,
                            "color": None,
                            "fontFamily": None,
                            "fontSize": None,
                            "fontWeight": None,
                            "italic": None,
                            "underline": None,
                            "align": None,
                            "value": sv,
                            "keyVisible": None,
                            "valueVisible": None,
                            "key": sk,
                            "parentId": pid,
                            "yAxisDirection": "up",
                        }
                        hs_c = json.dumps(new_h, ensure_ascii=False, separators=(",", ":"))
                        bs_c = json.dumps(new_b, ensure_ascii=False, separators=(",", ":"))
                        out_lines.append(f"{hs_c}||{bs_c}|")
                        dirty = True
                        updated_records += 1
                continue
            out_lines.append(ln)
        if dirty:
            with fpath.open("w", encoding="utf-8", newline="\n") as fh:
                fh.write("\n".join(out_lines) + "\n")
    return updated_records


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


def _sanitize_user_net_name(raw: Any) -> str:
    """Sanitize explicit user/LLM net names so EasyEDA Pro never renames them as auto-nets."""
    s = str(raw or "").strip()
    if s.startswith("@"):
        s = s.lstrip("@").strip()
    # EasyEDA Pro desktop client treats arbitrary leading `$` nets (e.g. `$VDD_VO3`) as anonymous
    # auto-nets during SCH->PCB import, rewriting them to `$1Nxx` and breaking ERC E006.
    if s.startswith("$") and not re.match(r"^\$\d+N\d+$", s):
        s = s.lstrip("$").strip()
    return s or "NC"


def _parse_circuit_revision_ref_parts(raw_rev: Any) -> bool | None:
    if raw_rev is None:
        return None
    rev = str(raw_rev).strip().lower()
    if not rev:
        return None
    if rev in {"reference-v2", "reference", "ref-v2", "v2"}:
        return True
    if rev in {"legacy-v1", "legacy", "v1"}:
        return False
    raise ValueError(
        f"Unsupported circuit_revision '{raw_rev}'. Expected 'reference-v2' or 'legacy-v1'."
    )


def _resolve_include_reference_parts(spec: dict[str, Any], bi: dict[str, Any] | None = None) -> bool:
    """Resolve optional reference-part inclusion purely from explicit circuit revision / assembly options.

    Paper/frame presets (`carbon-a4`, `carbon-a3`) and empty `quality={}` dicts never mutate BOM or netlist.
    """
    if isinstance(bi, dict):
        if bi.get("include_reference_parts") is not None:
            return bool(bi["include_reference_parts"])
        bi_rev = _parse_circuit_revision_ref_parts(bi.get("circuit_revision"))
        if bi_rev is not None:
            return bi_rev
    if spec.get("include_reference_parts") is not None:
        return bool(spec["include_reference_parts"])
    spec_rev = _parse_circuit_revision_ref_parts(spec.get("circuit_revision"))
    if spec_rev is not None:
        return spec_rev
    quality_cfg = spec.get("quality")
    if isinstance(quality_cfg, dict) and str(quality_cfg.get("profile") or "").strip().lower() == "datasheet-v1":
        return True
    return False


def _normalize_spec_to_flat_parts_and_blocks(spec: dict[str, Any]) -> tuple[list[str], list[dict[str, Any]], list[dict[str, Any]]]:
    """Expand `block_instances` + explicit `parts` into normalized `(sheet_names, blocks, parts)` while preserving 100% real pin numbers."""
    raw_sheets = [
        str(s.get("name") or s.get("title") or f"Sheet{idx + 1}") if isinstance(s, dict) else str(s)
        for idx, s in enumerate(spec.get("sheets") or [])
    ]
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
    # First pre-scan `ind.io.relay_220vac_uln2003` instances on the same (sheet, COIL_5V, GND) so
    # 2..7 relays share ONE 7-channel ULN2003 driver instead of wasting one ULN2003 per relay!
    raw_block_instances = list(spec.get("block_instances") or [])
    relay_group_counts: dict[tuple[int, str, str], int] = {}
    for bi in raw_block_instances:
        if str(bi.get("block_id") or "").strip() == "ind.io.relay_220vac_uln2003" and not (bi.get("pin_overrides") or {}):
            bindings_pre = {str(k): str(v) for k, v in (bi.get("port_bindings") or {}).items()}
            rkey = (
                int(bi.get("sheet", 1)),
                bindings_pre.get("COIL_5V", "VCC5V").strip().upper(),
                bindings_pre.get("GND", "GND").strip().upper(),
            )
            relay_group_counts[rkey] = relay_group_counts.get(rkey, 0) + 1
    shared_uln_pools: dict[tuple[int, str, str], dict[str, Any]] = {}

    auto_nc_candidates: list[tuple[dict[str, Any], str, str]] = []
    for bi in raw_block_instances:
        bid = str(bi["block_id"]).strip()
        inst_idx = int(bi.get("instance", 0))
        bindings = {str(k): str(v) for k, v in (bi.get("port_bindings") or {}).items()}
        pin_overrides = bi.get("pin_overrides") or {}
        unused_ports_nc = bool(bi.get("unused_ports_nc", False))
        sheet_no = int(bi.get("sheet", 1))
        # Circuit revision / explicit assembly flags control optional reference parts; paper preset & empty quality never do.
        include_ref_parts = _resolve_include_reference_parts(spec, bi)
        inst = instantiate_block(bid, instance_idx=inst_idx, port_bindings=bindings, include_reference_parts=include_ref_parts)
        rkey_cur = (
            sheet_no,
            inst["resolved_ports"].get("COIL_5V", "VCC5V").strip().upper(),
            inst["resolved_ports"].get("GND", "GND").strip().upper(),
        )
        coalesce_uln = (
            bid == "ind.io.relay_220vac_uln2003"
            and not pin_overrides
            and relay_group_counts.get(rkey_cur, 0) >= 2
        )
        default_only_nets = {
            net_val
            for port_k, net_val in inst["resolved_ports"].items()
            if port_k not in bindings and not _is_power_up_net(net_val) and not _is_gnd_down_net(net_val)
        }
        b_part_ids: list[str] = []
        for p_idx, pt in enumerate(inst["parts"]):
            pref = str(pt["ref_prefix"]).upper()
            part_pins = {str(k): str(v) for k, v in (pt.get("pins") or {}).items()}
            if coalesce_uln and pref == "U" and "ULN2003" in str(pt.get("mpn") or "").upper():
                pool = shared_uln_pools.get(rkey_cur)
                if pool is None or pool["next_ch"] > 7:
                    n_idx = ref_counters.get(pref, 0) + 1
                    ref_counters[pref] = n_idx
                    u_ref = f"{pref}{n_idx}"
                    u_obj = {
                        "id": u_ref,
                        "ref_prefix": pref,
                        "mpn": str(pt["mpn"]),
                        "lcsc": str(pt.get("lcsc") or ""),
                        "value": str(pt.get("value") or pt["mpn"]),
                        "footprint": pt.get("footprint") or "",
                        "dnp": bool(pt.get("dnp", False)),
                        "role": str(pt.get("role") or ""),
                        "sheet": sheet_no,
                        "pins": part_pins,
                    }
                    norm_parts.append(u_obj)
                    norm_blocks.append({"title": "220VAC继电器驱动 (ULN2003)", "parts": [u_ref], "sheet": sheet_no})
                    shared_uln_pools[rkey_cur] = {"part": u_obj, "next_ch": 2}
                else:
                    ch = pool["next_ch"]
                    pool["next_ch"] = ch + 1
                    in_net = part_pins.get("1", "NC")
                    out_net = part_pins.get("16", "NC")
                    pool["part"]["pins"][str(ch)] = in_net
                    pool["part"]["pins"][str(17 - ch)] = out_net
                continue
            n_idx = ref_counters.get(pref, 0) + 1
            ref_counters[pref] = n_idx
            refdes = f"{pref}{n_idx}"
            b_part_ids.append(refdes)
            overridden_pnums: set[str] = set()
            v_alias_keys: list[str] = []
            v_hit_ov = find_verified_device_pinout(str(pt.get("lcsc") or pt["mpn"]), include_hydrated=False)
            if v_hit_ov:
                v_alias_keys = [str(a) for a in (v_hit_ov.get("aliases") or [])]
            for ov_key in (str(p_idx), str(pt["mpn"]), str(pt.get("lcsc") or ""), refdes, *v_alias_keys):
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
                "footprint": pt.get("footprint") or "",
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
        part_norm: dict[str, Any] = {
            "id": rid,
            "ref_prefix": pref,
            "mpn": mpn,
            "lcsc": str(ep.get("lcsc") or ""),
            "value": str(ep.get("value") or mpn),
            "footprint": ep.get("footprint") or "",
            "dnp": bool(ep.get("dnp", False)),
            "role": str(ep.get("role") or ""),
            "sheet": sheet_no,
            "pins": {str(k): _sanitize_user_net_name(v) for k, v in (ep.get("pins") or {}).items()},
            "pin_defs": ep.get("pin_defs"),
            "pinout_source": ep.get("pinout_source"),
        }
        for opt_pk in ("sub_parts", "native_sub_parts", "deviceUuid", "supplier", "manufacturer", "preserve_pin_order"):
            if ep.get(opt_pk) is not None:
                part_norm[opt_pk] = ep[opt_pk]
        norm_parts.append(part_norm)
        explicit_block_map.setdefault((sheet_no, blk_title), []).append(rid)

    # Merge explicit blocks defined in `spec["blocks"]` or synthesized from `(sheet, block)` tags
    if spec.get("blocks"):
        covered: set[str] = {pid for b in norm_blocks for pid in b["parts"]}
        for sb in spec["blocks"]:
            pids = [str(x) for x in (sb.get("parts") or []) if str(x) not in covered]
            if pids:
                covered.update(pids)
                blk_entry: dict[str, Any] = {
                    "title": str(sb.get("title") or sb.get("name") or "Module"),
                    "parts": pids,
                    "sheet": int(sb.get("sheet", 1)),
                }
                for opt_k in ("decompose", "keep_intact", "pattern", "layout", "local_layout"):
                    if opt_k in sb:
                        blk_entry[opt_k] = sb[opt_k]
                if "layout" in blk_entry or "local_layout" in blk_entry:
                    blk_entry.setdefault("keep_intact", True)
                norm_blocks.append(blk_entry)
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
        raw_sheets[i] if i < len(raw_sheets) else f"{i + 1:02d}_原理图第{i + 1}页"
        for i in range(max_sheet)
    ]
    return sheet_names, norm_blocks, norm_parts


# Known multi-part SYS_LIB devices (LCSC -> [(subPartName, unit_pin_set, is_power_unit), ...]).
# When use_client_lib=True, these are split into their authentic EasyEDA Pro SYS_LIB units
# (e.g. LM358ADRG.1/.2 triangle op-amps, STM32F407ZET6.1/.2/.3 matching Carbon Page 2!).
CLIENT_LIB_MULTIPARTS: dict[str, list[tuple[str, tuple[str, ...], bool]]] = {
    "C19723730": [
        ("LM358ADRG.1", ("1", "2", "3", "4", "8"), False),
        ("LM358ADRG.2", ("5", "6", "7"), False),
    ],
    "C36869": [
        ("STM32F407ZET6.1", (
            "7", "8", "9", "26", "27", "28", "29", "34", "35", "36", "37", "40", "41", "42", "43",
            "44", "45", "46", "47", "48", "69", "70", "73", "74", "75", "76", "77", "78", "79", "80",
            "81", "82", "85", "86", "96", "97", "98", "99", "100", "101", "102", "103", "104", "105",
            "109", "110", "111", "112", "113", "114", "115", "116", "117", "118", "119", "122", "123",
            "133", "134", "135", "136", "137", "139", "140",
        ), False),
        ("STM32F407ZET6.2", (
            "1", "2", "3", "4", "5", "10", "11", "12", "13", "14", "15", "18", "19", "20", "21", "22",
            "23", "24", "25", "49", "50", "53", "54", "55", "56", "57", "58", "59", "60", "63", "64",
            "65", "66", "67", "68", "71", "87", "88", "89", "90", "91", "92", "93", "106", "124", "125",
            "126", "127", "128", "129", "132", "138", "141", "142", "143",
        ), False),
        ("STM32F407ZET6.3", (
            "6", "16", "17", "30", "31", "32", "33", "38", "39", "51", "52", "61", "62", "72", "83",
            "84", "94", "95", "107", "108", "120", "121", "130", "131", "144",
        ), True),
    ],
    "C28730": [
        ("STM32F407VET6.1", (
            "1", "2", "3", "4", "5", "7", "8", "9", "12", "13", "14", "15", "16", "17", "18", "23",
            "24", "25", "26", "29", "30", "31", "32", "33", "34", "35", "36", "37", "38", "39", "40",
            "41", "42", "43", "44", "45", "46", "47", "48", "49", "51", "52", "53", "54", "55", "56",
            "57", "58", "59", "60", "61", "62", "63", "64", "65", "66", "67", "68", "69", "70", "71",
            "72", "73", "76", "77", "78", "79", "80", "81", "82", "83", "84", "85", "86", "87", "88",
            "89", "90", "91", "92", "93", "94", "95", "96", "97", "98",
        ), False),
        ("STM32F407VET6.2", (
            "6", "10", "11", "19", "20", "21", "22", "27", "28", "50", "74", "75", "99", "100",
        ), True),
    ],
}


def resolve_multi_unit_splits(
    design_parts: list[dict[str, Any]],
    working_blocks: list[dict[str, Any]],
    *,
    use_client_lib: bool,
    auto_multi_unit: bool = True,
    unit_groups: dict[str, list[dict[str, Any]]] | None = None,
    carbon_mode: bool = False,
    schematic_only: bool = False,
    auto_hydrate: bool = True,
    hydrated_cache_path: Path | None = None,
    syslib_cache_path: Path | None = None,
    raw_parts_by_id: dict[str, dict[str, Any]] | None = None,
    preserve_pin_order: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, list[str]]]:
    """Unified Live + Offline multi-unit splitter for large ICs/BGAs (`>=48` offline, `>=64` live).

    Priority in Live (`use_client_lib=True`) mode:
      1. Native `SYS_LIB` `subPartName` definitions (from `CLIENT_LIB_MULTIPARTS`, `raw_parts_by_id[*].sub_parts`,
         or `schematic_units[*][*].subPartName`).
      2. Explicit `schematic_units` domain splits (e.g., `.DDR` / `.PWR` / `.MIPI` / `.IO`) or automatic
         splits for single-unit `>= 64`-pin BGA/SoC symbols, keeping base designator, `lcsc`/`mpn`/`deviceUuid`,
         and 100% pin mapping conservation (never silently dropping pins).
    """
    unit_groups = dict(unit_groups or {})
    raw_meta_map = raw_parts_by_id or {}
    part_ids_set = {str(dp["id"]) for dp in design_parts}
    missing = unit_groups.keys() - part_ids_set
    if missing:
        raise ValueError(f"schematic_units targets unknown parts: {sorted(missing)}")

    if not use_client_lib:
        if auto_multi_unit or unit_groups:
            return auto_split_multi_unit_parts(
                design_parts,
                working_blocks,
                min_pins_to_split=33,
                unit_groups=unit_groups or None,
                split_extra_units_to_blocks=bool(carbon_mode and not unit_groups),
                preserve_pin_order=preserve_pin_order,
            )
        return design_parts, copy.deepcopy(working_blocks), {}

    # --- Live (`use_client_lib=True`) Dual-Track Multi-Unit Splitting ---
    working_parts: list[dict[str, Any]] = []
    cur_blocks = copy.deepcopy(working_blocks)
    multi_unit_map: dict[str, list[str]] = {}
    unit_destinations: dict[str, tuple[int, str]] = {}
    power_unit_splits: dict[str, tuple[str, str]] = {}
    remaining_unit_groups: dict[str, list[dict[str, Any]]] = {}

    def _apply_native_subparts(
        dp_in: dict[str, Any],
        native_rows: list[dict[str, Any]],
    ) -> dict[str, Any]:
        base_id = str(dp_in["id"])
        raw_pins = {str(k): str(v) for k, v in (dp_in.get("pins") or {}).items()}
        seen_p: set[str] = set()
        seen_ids: set[str] = set()
        units_list: list[dict[str, Any]] = []
        unit_ids: list[str] = []
        for idx, row in enumerate(native_rows, 1):
            sp_name = str(row.get("subPartName") or "").strip()
            if not sp_name:
                raise ValueError(f"{base_id}: native subPart entry {idx} missing subPartName")
            pins = [str(p) for p in (row.get("pins") or ())]
            if not pins or len(pins) != len(set(pins)) or (set(pins) & seen_p):
                raise ValueError(f"{base_id}: invalid or duplicate pin(s) in native subPart '{sp_name}'")
            seen_p.update(pins)
            raw_uid = str(row.get("id") or "").strip()
            suffix = f".{raw_uid.lstrip('.')}" if raw_uid else f".{idx}"
            if suffix in seen_ids:
                raise ValueError(f"{base_id}: duplicate schematic unit id '{suffix}'")
            seen_ids.add(suffix)
            uid = f"{base_id}{suffix}"
            unit_ids.append(uid)
            units_list.append(
                {
                    "id": suffix,
                    "subPartName": sp_name,
                    "pins": {p: raw_pins.get(p, "NC") for p in pins},
                }
            )
            if row.get("sheet") is not None and row.get("block"):
                dest_sheet = int(row["sheet"])
                dest_block = str(row["block"]).strip()
                if dest_sheet < 1 or not dest_block:
                    raise ValueError(f"{base_id}: invalid sheet/block in native subPart '{sp_name}'")
                unit_destinations[uid] = (dest_sheet, dest_block)
            elif row.get("power") and carbon_mode:
                power_unit_splits[base_id] = (uid, f"{dp_in.get('ic') or base_id}供电与退耦")
        # Guard against silently dropping any non-NC mapped pin on the device
        missing_mapped = sorted(p for p, net in raw_pins.items() if net and str(net).upper() != "NC" and p not in seen_p)
        if missing_mapped:
            raise ValueError(f"{base_id}: native subParts omit mapped physical pin(s): {missing_mapped}")
        new_dp = dict(dp_in)
        new_dp["units"] = units_list
        new_dp.pop("pins", None)
        multi_unit_map[base_id] = unit_ids
        return new_dp

    def _prepare_inline_live_part(dp_in: dict[str, Any], *, require_split: bool) -> dict[str, Any] | None:
        base_id = str(dp_in["id"])
        raw_pt = raw_meta_map.get(base_id) or {}
        raw_pins = {str(k): str(v) for k, v in (dp_in.get("pins") or {}).items()}
        lcsc = str(dp_in.get("lcsc") or raw_pt.get("lcsc") or "").strip().upper()
        mpn = str(dp_in.get("mpn") or raw_pt.get("mpn") or dp_in.get("ic") or base_id)
        pref_m = re.match(r"^([A-Za-z]+)", base_id)
        pref = str(raw_pt.get("ref_prefix") or (pref_m.group(1).upper() if pref_m else "U"))
        verified = _find_pinout_with_syslib_fallback(
            lcsc or mpn,
            hydrated_cache_path=hydrated_cache_path,
            syslib_cache_path=syslib_cache_path,
        )
        if (
            verified is None
            and auto_hydrate
            and not isinstance(raw_pt.get("pin_defs"), dict)
            and lcsc
            and re.fullmatch(r"C\d{4,}", lcsc, re.IGNORECASE)
        ):
            hydrated = hydrate_device_pinout_live(lcsc, cache_path=hydrated_cache_path)
            if hydrated is not None:
                verified = _find_pinout_with_syslib_fallback(
                    lcsc or mpn,
                    hydrated_cache_path=hydrated_cache_path,
                    syslib_cache_path=syslib_cache_path,
                ) or hydrated

        pin_defs_map: dict[str, str] = {}
        if isinstance(raw_pt.get("pin_defs"), dict) and raw_pt["pin_defs"]:
            pin_defs_map = {str(k): str(v or k) for k, v in raw_pt["pin_defs"].items()}
        elif verified and verified.get("pins"):
            pin_defs_map = {str(p["num"]): str(p.get("name") or p["num"]) for p in verified["pins"]}
        elif raw_pins:
            pin_defs_map = {pnum: pnum for pnum in raw_pins}

        # Include any declared unit pin names as labels when pin_defs wasn't supplied
        if base_id in unit_groups:
            for row in unit_groups[base_id]:
                r_pnames = row.get("pin_names") or {}
                if isinstance(r_pnames, dict):
                    for pk, pv in r_pnames.items():
                        if str(pk) in pin_defs_map and pv:
                            pin_defs_map[str(pk)] = str(pv)

        pin_count = len(pin_defs_map)
        if not require_split and (pin_count <= 32 or pref not in {"U", "IC"}):
            return None

        fp_override = raw_pt.get("footprint") if isinstance(raw_pt.get("footprint"), dict) else None
        if fp_override is not None:
            fp_obj = copy.deepcopy(fp_override)
        elif verified and verified.get("pads"):
            pads_clean = [[int(pad[0]) if str(pad[0]).isdigit() else str(pad[0]), *pad[1:]] for pad in verified["pads"]]
            verbatim_fp_name = str(verified.get("footprintName") or "").strip()
            fp_name = (
                verbatim_fp_name
                if verbatim_fp_name and verbatim_fp_name.upper() != "SMD"
                else f"FP_{base_id}_{re.sub(r'[^A-Za-z0-9]+', '_', mpn)[:18]}"
            )
            fp_obj = {
                "name": fp_name,
                "designator": pref,
                "pads": pads_clean,
                "outline": verified.get("outline") or [-120, -120, 120, 120],
                "silks": verified.get("silks") or [],
            }
        elif schematic_only:
            fp_obj = {"name": f"FP_SCHONLY_{base_id}", "designator": pref, "pads": []}
        elif not require_split:
            return None
        else:
            raise ValueError(
                f"{base_id} ({mpn} / {lcsc or 'no-LCSC'}): live single-unit multi-unit split requires "
                "native SYS_LIB subPartName definitions, a hydrated footprint via eda_lcsc_pins, "
                "an explicit footprint dict, or schematic_only=True."
            )

        keep_caller_order = bool(
            preserve_pin_order
            or raw_pt.get("preserve_pin_order")
            or any(isinstance(r, dict) and r.get("preserve_pin_order") for r in (unit_groups.get(base_id) or []))
        )
        pin_items_iter = (
            list(pin_defs_map.items())
            if keep_caller_order
            else sorted(
                pin_defs_map.items(),
                key=lambda kv: (int(kv[0]) if kv[0].isdigit() else 99999, kv[0]),
            )
        )
        pin_specs = []
        for pnum, pname in pin_items_iter:
            short_pn = truncate_mux_pin_name(str(pname or pnum))
            clean_pn = re.sub(r"[:;\s]+", "_", short_pn).strip("_") or pnum
            pin_specs.append(f"{pnum}:{clean_pn}")
        full_pins = {pnum: raw_pins.get(pnum, "NC") for pnum in pin_defs_map}
        out_entry: dict[str, Any] = {
            "id": base_id,
            "name": mpn,
            "value": str(dp_in.get("value") or mpn),
            "symbol": {
                "name": f"SYM_{base_id}_{re.sub(r'[^A-Za-z0-9]+', '_', mpn)[:18]}",
                "designator": pref,
                "pitch": 100,
                "pins": pin_specs,
            },
            "footprint": fp_obj,
            "pins": full_pins,
            "pinoutSource": str(raw_pt.get("pinout_source") or f"Live SYS_LIB multi-unit split ({lcsc or mpn})"),
            "liveSplitFromSysLib": True,
        }
        if lcsc:
            out_entry["lcsc"] = lcsc
            out_entry["supplier"] = str(dp_in.get("supplier") or raw_pt.get("supplier") or "LCSC")
        if mpn:
            out_entry["mpn"] = mpn
        dev_uuid = dp_in.get("deviceUuid") or raw_pt.get("deviceUuid") or (verified.get("uuid") if verified else None)
        if dev_uuid:
            out_entry["deviceUuid"] = str(dev_uuid)
        for meta_k in ("manufacturer", "description", "supplierFootprint", "footprintName", "libraryUuid", "deviceSource"):
            meta_v = raw_pt.get(meta_k) or (verified.get(meta_k) if verified else None)
            if meta_v and (meta_k != "footprintName" or str(meta_v).strip().upper() != "SMD"):
                out_entry[meta_k] = str(meta_v).strip()
        return out_entry

    for dp in design_parts:
        base_id = str(dp["id"])
        if dp.get("units") or not dp.get("ic"):
            working_parts.append(dp)
            continue
        lcsc = str(dp.get("lcsc") or "").strip().upper()
        raw_pt = raw_meta_map.get(base_id) or {}
        declared = unit_groups.get(base_id)
        native_rows_raw = raw_pt.get("sub_parts") or raw_pt.get("native_sub_parts")

        # Priority 1a: Explicit schematic_units carrying native SYS_LIB subPartName
        if declared is not None and declared and all(str(r.get("subPartName") or "").strip() for r in declared):
            working_parts.append(_apply_native_subparts(dp, declared))
            continue

        # Priority 1b: No custom schematic_units override -> built-in / live-provided native subParts
        if declared is None and lcsc in CLIENT_LIB_MULTIPARTS:
            sub_specs = [
                {"subPartName": sp_name, "pins": list(pin_nums), "power": bool(is_pwr)}
                for sp_name, pin_nums, is_pwr in CLIENT_LIB_MULTIPARTS[lcsc]
            ]
            working_parts.append(_apply_native_subparts(dp, sub_specs))
            continue
        if declared is None and isinstance(native_rows_raw, list) and native_rows_raw and all(
            isinstance(r, dict) and str(r.get("subPartName") or "").strip() for r in native_rows_raw
        ):
            working_parts.append(_apply_native_subparts(dp, native_rows_raw))
            continue

        # Priority 2: Single-unit oversized BGA/SoC (`>=64` pins) or explicit domain `schematic_units`
        if declared is not None or auto_multi_unit:
            converted = _prepare_inline_live_part(dp, require_split=(declared is not None))
            if converted is not None:
                working_parts.append(converted)
                if declared is not None:
                    remaining_unit_groups[base_id] = declared
                continue

        working_parts.append(dp)

    # Apply native subPart block routing first
    if multi_unit_map:
        updated_blocks: list[dict[str, Any]] = []
        for blk in cur_blocks:
            new_pids: list[str] = []
            extra_blocks: list[dict[str, Any]] = []
            for pid in blk.get("parts") or []:
                if pid in multi_unit_map:
                    uids = list(multi_unit_map[pid])
                    if pid in power_unit_splits:
                        pwr_uid, pwr_title = power_unit_splits[pid]
                        new_pids.extend([u for u in uids if u != pwr_uid and u not in unit_destinations])
                        extra_blocks.append({
                            "title": pwr_title,
                            "desc": "",
                            "sheet": blk.get("sheet", 1),
                            "parts": [pwr_uid],
                        })
                    else:
                        new_pids.extend(u for u in uids if u not in unit_destinations)
                else:
                    new_pids.append(pid)
            updated_blocks.append({**blk, "parts": new_pids})
            updated_blocks.extend(extra_blocks)
        by_title = {(int(b["sheet"]), str(b["title"])): b for b in updated_blocks}
        for uid, (sh, title) in unit_destinations.items():
            target_b = by_title.get((sh, title))
            if target_b is None:
                target_b = {"sheet": sh, "title": title, "desc": "", "parts": []}
                by_title[(sh, title)] = target_b
                updated_blocks.append(target_b)
            target_b["parts"].insert(0, uid)
        cur_blocks = [b for b in updated_blocks if b["parts"]]

    # Now run the shared multi-unit domain splitter on any converted single-unit oversized parts
    has_converted = any(p.get("liveSplitFromSysLib") for p in working_parts)
    if has_converted or remaining_unit_groups:
        working_parts, cur_blocks, extra_map = auto_split_multi_unit_parts(
            working_parts,
            cur_blocks,
            min_pins_to_split=33,
            unit_groups=remaining_unit_groups or None,
            split_extra_units_to_blocks=bool(carbon_mode and not remaining_unit_groups),
            preserve_pin_order=preserve_pin_order,
        )
        multi_unit_map.update(extra_map)

    return working_parts, cur_blocks, multi_unit_map


def _split_client_lib_multiparts(
    design_parts: list[dict[str, Any]],
    norm_blocks: list[dict[str, Any]],
    *,
    split_power_unit_to_block: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, list[str]]]:
    """Expand multi-part SYS_LIB devices (`LM358ADRG`, `STM32F407ZET6/VET6`) into real `subPartName` units."""
    out_parts: list[dict[str, Any]] = []
    multi_unit_map: dict[str, list[str]] = {}
    power_unit_splits: dict[str, tuple[str, str]] = {}  # base_id -> (pwr_uid, title)

    for dp in design_parts:
        lcsc = str(dp.get("lcsc") or "").strip().upper()
        spec_units = CLIENT_LIB_MULTIPARTS.get(lcsc)
        if not dp.get("ic") or dp.get("units") or not spec_units:
            out_parts.append(dp)
            continue
        base_id = str(dp["id"])
        raw_pins = dict(dp.get("pins") or {})
        units_list: list[dict[str, Any]] = []
        unit_ids: list[str] = []
        for idx, (sp_name, pin_nums, is_pwr) in enumerate(spec_units, 1):
            suffix = f".{idx}"
            uid = f"{base_id}{suffix}"
            unit_ids.append(uid)
            u_pins = {p: raw_pins.get(p, "NC") for p in pin_nums}
            units_list.append({"id": suffix, "subPartName": sp_name, "pins": u_pins})
            if is_pwr and split_power_unit_to_block:
                power_unit_splits[base_id] = (uid, f"{dp.get('ic') or base_id}供电与退耦")
        new_dp = dict(dp)
        new_dp["units"] = units_list
        new_dp.pop("pins", None)
        out_parts.append(new_dp)
        multi_unit_map[base_id] = unit_ids

    out_blocks: list[dict[str, Any]] = []
    for blk in norm_blocks:
        new_blk = dict(blk)
        new_pids: list[str] = []
        extra_blocks: list[dict[str, Any]] = []
        for pid in blk.get("parts") or []:
            if pid in multi_unit_map:
                uids = list(multi_unit_map[pid])
                if pid in power_unit_splits:
                    pwr_uid, pwr_title = power_unit_splits[pid]
                    new_pids.extend([u for u in uids if u != pwr_uid])
                    extra_blocks.append({
                        "title": pwr_title,
                        "desc": "",
                        "sheet": blk.get("sheet", 1),
                        "parts": [pwr_uid],
                    })
                else:
                    new_pids.extend(uids)
            else:
                new_pids.append(pid)
        new_blk["parts"] = new_pids
        out_blocks.append(new_blk)
        out_blocks.extend(extra_blocks)
    return out_parts, out_blocks, multi_unit_map


def _repack_pcb_from_geometry(
    footprints_geom: list[dict[str, Any]],
    pcb_place: dict[str, list[float]],
    preserved: dict[str, list[float]],
    board_w: int,
    board_h: int,
    explicit_board: bool,
) -> tuple[dict[str, list[float]], int, int]:
    """Pack non-preserved PCB footprints in clean non-overlapping rows using real SYS_LIB bboxes."""
    if not footprints_geom:
        return pcb_place, board_w, board_h
    gap = 90.0
    margin = 180.0
    items: list[tuple[str, float, float, float, float]] = []
    for fp in footprints_geom:
        ref = str(fp.get("ref") or "")
        if not ref or ref in preserved:
            continue
        bb = fp.get("bbox")
        if not isinstance(bb, dict):
            w, h, cx_off, cy_off = 140.0, 140.0, 0.0, 0.0
        else:
            x1, y1, x2, y2 = float(bb.get("x1", -70)), float(bb.get("y1", -70)), float(bb.get("x2", 70)), float(bb.get("y2", 70))
            w = max(80.0, x2 - x1)
            h = max(80.0, y2 - y1)
            cx_off = (x1 + x2) / 2.0
            cy_off = (y1 + y2) / 2.0
        items.append((ref, w, h, cx_off, cy_off))
    if not items:
        return pcb_place, board_w, board_h
    # Estimate clean landscape width from total footprint area so big boards fit comfortably
    total_area = sum((w + gap) * (h + gap) for _, w, h, _, _ in items)
    target_w = float(board_w) if explicit_board else max(float(board_w), math.ceil((math.sqrt(total_area * 1.45) + 2 * margin) / 100.0) * 100.0)
    cur_x = margin
    cur_y = margin
    row_h = 0.0
    max_x_used = margin
    new_place = dict(pcb_place)
    for ref, w, h, cx_off, cy_off in items:
        if cur_x > margin and cur_x + w > target_w - margin:
            cur_x = margin
            cur_y += row_h + gap
            row_h = 0.0
        px = round((cur_x + w / 2.0 - cx_off) / 5.0) * 5.0
        py = round((cur_y + h / 2.0 - cy_off) / 5.0) * 5.0
        new_place[ref] = [float(px), float(py), 0.0]
        cur_x += w + gap
        max_x_used = max(max_x_used, cur_x)
        row_h = max(row_h, h)
    needed_h = cur_y + row_h + margin
    out_w = int(board_w if explicit_board else max(board_w, math.ceil((max_x_used + margin) / 100.0) * 100))
    out_h = int(board_h if explicit_board else max(board_h, math.ceil(needed_h / 100.0) * 100))
    return new_place, out_w, out_h


def _build_design_part_entry(
    pt: dict[str, Any],
    *,
    use_client_lib: bool,
    powers_dict: dict[str, str],
    auto_hydrate: bool = True,
    hydrated_cache_path: Path | None = None,
    syslib_cache_path: Path | None = None,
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

    fp_override = pt.get("footprint")
    if isinstance(fp_override, dict) and fp_override.get("artwork") and (
        str(fp_override.get("source_mpn") or "").casefold() != mpn.casefold()
        or str(fp_override.get("source_lcsc") or "").casefold() != lcsc.casefold()
    ):
        raise ValueError(f"{refdes}: captured footprint does not match the selected manufacturer and supplier part")

    # Case B (FIRST when use_client_lib=True!): Live EasyEDA Pro Desktop Client `SYS_LIB` placement!
    # Every component (2-pin passives, terminals, fuses, MOV, TVS, diodes, LEDs, AND ICs) uses its
    # 100% authentic EasyEDA Pro SYS_LIB symbol + official PCB footprint + 3D model + LCSC binding!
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
        if pref == "D" and (any(_is_gnd_down_net(v) for v in raw_pins.values()) or "TVS" in pt.get("role", "").upper()):
            entry_ic["role"] = "shunt"
        return entry_ic

    # Case A: Offline 2-pin passive / diode / fuse / LED (for headless CI / no-client builds).
    # Always map standard 2-pin discretes (R/C/L/D/LED/F) to real vector presets rather than
    # bare rectangles (even when offline pinout cache has a verified entry for the MPN).
    verified = _find_pinout_with_syslib_fallback(
        lcsc or mpn,
        hydrated_cache_path=hydrated_cache_path,
        syslib_cache_path=syslib_cache_path,
    )
    if len(raw_pins) == 2 and pref in {"R", "C", "L", "D", "LED", "F"}:
        pkeys = sorted(raw_pins.keys(), key=lambda x: (int(x) if x.isdigit() else 999, x))
        fp_spec = (
            pt["footprint"]
            if isinstance(pt["footprint"], dict)
            else _two_pin_passive_footprint(str(pt["footprint"]), pkeys[0], pkeys[1], pref)
        )
        if pkeys == ["1", "2"]:
            sym_map = {"R": "RES", "C": "CAP", "L": "IND", "D": "DIODE", "LED": "LED", "F": "FUSE"}
            entry: dict[str, Any] = {
                "id": refdes,
                "symbol": sym_map[pref],
                "footprint": fp_spec,
                "name": mpn,
                "value": val_clean,
                "pins": raw_pins,
            }
            if val_clean and pref in {"R", "C", "L"}:
                entry["displayValue"] = True
            if lcsc:
                entry["lcsc"] = lcsc
                entry["supplier"] = str(pt.get("supplier") or "LCSC")
            if pref == "D" and (any(_is_gnd_down_net(v) for v in raw_pins.values()) or "TVS" in pt.get("role", "").upper()):
                entry["role"] = "shunt"
            return entry
        if verified is None:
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
            short_nm = truncate_mux_pin_name(str(vp["name"] or pnum))
            pname = re.sub(r"[:;\s]+", "_", short_nm).strip("_") or pnum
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
            "silks": verified.get("silks") or [],
        }
        if isinstance(pt["footprint"], dict):
            # Explicit, evidence-backed override can supplement an offline package snapshot.
            # Keep its real pads unless the footprint explicitly supplies a complete alternative.
            fp_obj.update(pt["footprint"])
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
    custom_items = (
        list(pin_defs.items())
        if pt.get("preserve_pin_order")
        else sorted(pin_defs.items(), key=lambda kv: (int(kv[0]) if str(kv[0]).isdigit() else 9999, str(kv[0])))
    )
    for pnum_k, pname_v in custom_items:
        pnum_s = str(pnum_k)
        short_nm = truncate_mux_pin_name(str(pname_v or pnum_s))
        clean_nm = re.sub(r"[:;\s]+", "_", short_nm).strip("_") or pnum_s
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


def resolve_use_client_lib(requested: bool | str | None, spec: dict[str, Any] | None = None) -> bool:
    """Resolve `use_client_lib`: supports True / False / 'auto' (live SYS_LIB when EasyEDA Pro client is running)."""
    if isinstance(requested, bool):
        return requested
    if isinstance(requested, str):
        low = requested.strip().lower()
        if low in {"true", "1", "yes", "on"}:
            return True
        if low in {"false", "0", "no", "off", "offline"}:
            return False
    # 'auto' or None: stay fast offline during pytest or explicit AGENT_EDA_OFFLINE=1
    if os.environ.get("AGENT_EDA_OFFLINE", "").strip().lower() in {"1", "true", "yes"}:
        return False
    if "PYTEST_CURRENT_TEST" in os.environ:
        return False
    if isinstance(spec, dict) and spec.get("use_client_lib") is not None:
        return bool(spec["use_client_lib"])
    try:
        info = client_doctor()
        return bool(info.get("ok") and info.get("connected"))
    except Exception:
        return False


def build_schematic_from_spec(
    spec: dict[str, Any],
    out_dir: Path,
    *,
    use_client_lib: bool | str = False,
    auto_hydrate: bool = True,
    hydrated_cache_path: Path | None = None,
    syslib_cache_path: Path | None = None,
    preserve_pcb_placements: dict[str, list[float]] | None = None,
) -> dict[str, Any]:
    """Build a schema-valid multi-sheet `.eprj3` project from an Agent-authored structured circuit spec."""
    use_client_lib = resolve_use_client_lib(use_client_lib, spec)
    board_dir = out_dir.resolve()
    from .quality_gate import QUALITY_REPORT, audit_design_quality, check_build_destination

    strict_quality = "quality" in spec
    schematic_only = spec.get("schematic_only") is True
    expected_direct = spec.get("schematic_direct_links") or []
    pin_sides = spec.get("schematic_pin_sides") or {}
    rotations = spec.get("schematic_rotations") or {}
    check_build_destination(board_dir, strict=strict_quality)
    frame_options = dict(spec.get("frame") or {})
    if not isinstance(frame_options, dict):
        raise ValueError("frame must be an object")
    preset = str(spec.get("preset") or frame_options.get("preset") or "").strip().lower()
    compact_a4_mode = preset in {"carbon-a4", "a4-compact", "a4-dashed", "a4-solid", "a4", "compact"}
    carbon_auto = compact_a4_mode or preset in {"carbon", "carbon-auto", "carbon-a4-a3"}
    carbon_a3 = preset == "carbon-a3"
    carbon_mode = carbon_a3 or carbon_auto
    if compact_a4_mode:
        frame_options.setdefault("paper", "A4-A3")
        frame_options.setdefault("cleanSchematic", True)
        frame_options.setdefault("zoneStyle", "carbon")
        frame_options.setdefault("zoneStroke", "SOLID" if preset == "a4-solid" else "SHORT_DASH")
        frame_options.setdefault("tightGrid", True)
        frame_options.setdefault("autoPack", True)
    elif carbon_auto:
        frame_options.setdefault("paper", "A4-A3")
        frame_options.setdefault("cleanSchematic", True)
        frame_options.setdefault("zoneStyle", "carbon")
        frame_options.setdefault("autoPack", True)
    elif carbon_a3:
        frame_options.setdefault("paper", "A3")
        frame_options.setdefault("cleanSchematic", True)
        frame_options.setdefault("zoneStyle", "carbon")
        frame_options.setdefault("autoPack", True)
    paper = frame_options.get("paper")
    if strict_quality and paper is None:
        paper = "A4-A3"
    paper_limits = {
        "A4": (1170, 825),
        "A3": (1680, 1170),
        "A2": (2360, 1656),
        "A1": (3350, 2360),
        "A4-A3": (1680, 1170),
    }
    if paper is not None and (not isinstance(paper, str) or paper not in paper_limits):
        raise ValueError("frame.paper must be A4, A3, A2, A1 or A4-A3")
    sheet_groups = frame_options.get("sheetGroups")
    if sheet_groups is not None and (
        paper not in {"A3", "A2", "A1", "A4-A3"} or not frame_options.get("cleanSchematic", True)
        or not isinstance(sheet_groups, list)
        or any(not isinstance(group, dict) or not isinstance(group.get("title"), str)
               or not group["title"].strip() or not isinstance(group.get("sheets"), list) for group in sheet_groups)
    ):
        raise ValueError("frame.sheetGroups requires cleanSchematic and A3/A2/A1/A4-A3, with title/sheets per group")
    if spec.get("use_client_lib") is True:
        use_client_lib = True
    elif spec.get("use_client_lib") is False:
        use_client_lib = False
    pack_a3 = bool(
        paper in {"A4", "A3", "A2", "A1", "A4-A3"}
        and (sheet_groups is not None or frame_options.get("autoPack") or carbon_mode)
    )
    if pack_a3:
        frame_options.setdefault("cleanSchematic", True)
        frame_options.setdefault("zoneStyle", "carbon")
    if use_client_lib:
        doc = client_doctor()
        if not doc["ok"]:
            raise RuntimeError(f"use_client_lib=True requires running EasyEDA Pro Desktop V4.1.94+: {doc}")

    board_name = str(spec.get("board_name") or board_dir.name)
    sheet_names, norm_blocks, norm_parts = _normalize_spec_to_flat_parts_and_blocks(spec)
    if not norm_parts:
        raise ValueError("Schematic spec contains 0 parts; supply `parts` and/or `block_instances`.")

    quality_spec = {"parts": norm_parts, "blocks": norm_blocks, "quality": spec.get("quality"),
                    "schematic_only": schematic_only} if strict_quality else None
    if quality_spec is not None:
        quality = audit_design_quality(quality_spec)
        if not quality["ok"]:
            return {"ok": False, "stage": "design-input", "design_quality": quality}
    board_dir.mkdir(parents=True, exist_ok=True)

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
    auto_standardized_parts: list[str] = []

    resolved_layers, resolved_stackup = _resolve_board_layers_and_stackup(spec)
    default_passive_pkg = str(
        spec.get("passive_package")
        or ("0402" if resolved_layers >= 6 else "0603")
    ).strip().upper()
    for pt in norm_parts:
        had_explicit_fp = bool(pt.get("footprint"))
        pref_pkg_opt = (
            default_passive_pkg
            if (
                not had_explicit_fp
                and pt.get("ref_prefix") in {"R", "C"}
                and len(pt.get("pins") or {}) == 2
                and default_passive_pkg in {"0402", "0603", "0805"}
            )
            else None
        )
        pt, was_auto_std = standardize_part_spec(pt, preferred_package=pref_pkg_opt)
        if not pt.get("footprint") and pref_pkg_opt:
            pt["footprint"] = pref_pkg_opt
        # Live passive auto-resolver: if a 2-pin passive omitted `lcsc` and wasn't in `standard_parts.json`
        # (e.g. E96 `45.3kΩ 0603`, `4.02kΩ 0603`, `220Ω 0603`, `1pF 0402`), look up a real non-C99 SMD part
        # via cached live `SYS_LIB` search instead of letting `build.js` crash or grab a random TH axial part!
        if (
            use_client_lib
            and not pt.get("lcsc")
            and pt.get("ref_prefix") in {"R", "C", "L", "D", "LED", "F"}
            and len(pt.get("pins") or {}) == 2
        ):
            val_q = str(pt.get("value") or pt.get("mpn") or "").strip().replace("Ω", "").replace("ω", "")
            fp_s = str(pt.get("footprint") or "").strip()
            canon_pkg = parse_canonical_package(fp_s) if had_explicit_fp else ""
            pkg_tok = canon_pkg or (default_passive_pkg if pt.get("ref_prefix") in {"R", "C", "LED"} else "")
            if val_q:
                q_live = f"{val_q} {pkg_tok}".strip()
                lres = lcsc_search_parts(q_live, live=True, limit=12)
                for cand in lres.get("items") or []:
                    c_lcsc = str(cand.get("lcsc") or "").strip().upper()
                    c_fp = str(cand.get("footprint") or "").upper()
                    if not c_lcsc or re.match(r"^C99\d{6,}$", c_lcsc):
                        continue
                    if had_explicit_fp and not packages_compatible(fp_s, c_fp):
                        continue
                    if not had_explicit_fp and pkg_tok and pkg_tok not in c_fp and ("-TH" in c_fp or "AXIAL" in c_fp):
                        continue
                    pt["lcsc"] = c_lcsc
                    if cand.get("mpn"):
                        pt["mpn"] = str(cand["mpn"])
                    if cand.get("footprint"):
                        pt["supplier_footprint"] = str(cand["footprint"])
                    pt["supplier"] = "LCSC"
                    pt["part_match_status"] = "MATCHED"
                    pt.pop("missing_package_reason", None)
                    was_auto_std = True
                    break
        if was_auto_std:
            auto_standardized_parts.append(f"{pt['id']}:{pt.get('lcsc')}({pt.get('mpn')})")
        d_entry = _build_design_part_entry(
            pt,
            use_client_lib=use_client_lib,
            powers_dict=powers_dict,
            auto_hydrate=auto_hydrate,
            hydrated_cache_path=hydrated_cache_path,
            syslib_cache_path=syslib_cache_path,
            hydrated_log=hydrated_parts,
        )
        if pt.get("lcsc"):
            d_entry["lcsc"] = str(pt["lcsc"]).upper()
            d_entry["supplier"] = str(pt.get("supplier") or "LCSC")
        if pt.get("mpn"):
            d_entry["mpn"] = str(pt["mpn"])
        ver_meta_lookup = _find_pinout_with_syslib_fallback(
            pt["lcsc"] or pt["mpn"],
            hydrated_cache_path=hydrated_cache_path,
            syslib_cache_path=syslib_cache_path,
        ) or {}
        part_mfr = str(pt.get("manufacturer") or ver_meta_lookup.get("manufacturer") or "").strip()
        if part_mfr:
            d_entry["manufacturer"] = part_mfr
        if pt.get("supplier_footprint"):
            d_entry["supplierFootprint"] = str(pt["supplier_footprint"])
        if pt.get("jlcpcb_part_class"):
            d_entry["jlcpcbPartClass"] = str(pt["jlcpcb_part_class"])
        if pt.get("dnp"):
            d_entry["dnp"] = True
        if (strict_quality or schematic_only) and not use_client_lib and pt["value"] and re.fullmatch(r"(?:[RCL]|CN|JP)\d+", pt["id"]):
            d_entry["displayValue"] = True
        if sides := pin_sides.get(pt["id"]):
            symbol = d_entry.get("symbol")
            if not isinstance(symbol, dict) or symbol.get("raw") or set(sides) - d_entry["pins"].keys():
                raise ValueError(f"{pt['id']}: schematic_pin_sides needs an offline pin-defined symbol and valid pins")
            if set(sides.values()) - {"L", "R"}:
                raise ValueError(f"{pt['id']}: schematic_pin_sides values must be L or R")
            rows = []
            for row in symbol["pins"]:
                fields = row.split(":")
                if fields[0] in sides:
                    direction = fields[2] if len(fields) > 2 else "B"
                    row = ":".join([*fields[:2], direction, sides[fields[0]]])
                rows.append(row)
            symbol["pins"] = rows
        design_parts.append(d_entry)
        fp_title = pt["footprint"] if isinstance(pt["footprint"], str) and pt["footprint"] else (
            ver_meta_lookup.get("footprintName") or "SMD"
        )
        meta_by_refdes[pt["id"]] = {
            "mpn": pt["mpn"],
            "lcsc": pt["lcsc"],
            "supplier": str(pt.get("supplier") or ("LCSC" if pt.get("lcsc") else "")),
            "manufacturer": part_mfr,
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
    layers = resolved_layers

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

    orig_norm_blocks = copy.deepcopy(norm_blocks)
    # v4.4 Unified Live + Offline Multi-Unit Schematic Engine:
    #   1) Supports BOTH Offline (`>=48` pins) and Live `SYS_LIB` (`>=64` pins or explicit `schematic_units`);
    #   2) Native `SYS_LIB` `subPartName` definitions take priority; single-unit oversized BGAs/SoCs split
    #      cleanly into validated functional domains (`.DDR`/`.PWR`/`.MIPI`/`.IO`) with 100% pin conservation;
    #   3) Routes collision-free orthogonal point-to-point intra-block wires + shared rail buses.
    auto_split_enabled = bool(spec.get("auto_multi_unit", True))
    unit_groups = spec.get("schematic_units") or {}
    auto_decompose = bool(spec.get("auto_decompose", True))
    raw_parts_by_id = {str(p["id"]): p for p in norm_parts}
    if carbon_mode and auto_decompose and not spec.get("schematic_positions"):
        if not unit_groups:
            working_blocks = decompose_carbon_subblocks(
                design_parts,
                norm_blocks,
                required_direct_links=spec.get("schematic_direct_links") or [],
            )
        else:
            # Scope the schematic_units bypass strictly to blocks carrying split multi-unit IC
            # references (or explicit unit destinations), keeping peripheral/power sheets eligible.
            split_refs = {str(k) for k in unit_groups}
            split_dest_keys = {
                (int(row["sheet"]), str(row["block"]).strip())
                for rows in unit_groups.values()
                if isinstance(rows, list)
                for row in rows
                if isinstance(row, dict) and row.get("sheet") is not None and row.get("block")
            }
            protected_idxs: set[int] = set()
            for idx_b, blk in enumerate(norm_blocks):
                blk_key = (int(blk.get("sheet", 1)), str(blk.get("title") or "").strip())
                blk_parts = {str(p) for p in (blk.get("parts") or [])}
                if (blk_parts & split_refs) or (blk_key in split_dest_keys):
                    protected_idxs.add(idx_b)
            eligible_blocks = [b for i, b in enumerate(norm_blocks) if i not in protected_idxs]
            if eligible_blocks:
                decomposed_eligible = decompose_carbon_subblocks(
                    design_parts,
                    eligible_blocks,
                    required_direct_links=spec.get("schematic_direct_links") or [],
                )
                # Preserve original sheet order so protected multi-unit sheets never jump ahead of Sheet 1
                merged_by_sheet: dict[int, list[dict[str, Any]]] = {}
                for blk in norm_blocks:
                    s_no_b = int(blk.get("sheet", 1))
                    merged_by_sheet.setdefault(s_no_b, [])
                for idx_b, blk in enumerate(norm_blocks):
                    if idx_b in protected_idxs:
                        merged_by_sheet[int(blk.get("sheet", 1))].append(blk)
                for blk in decomposed_eligible:
                    merged_by_sheet.setdefault(int(blk.get("sheet", 1)), []).append(blk)
                working_blocks = [
                    blk
                    for s_no_b in sorted(merged_by_sheet)
                    for blk in merged_by_sheet[s_no_b]
                ]
            else:
                working_blocks = norm_blocks
    else:
        working_blocks = norm_blocks

    # Ensure live pinout hydration runs BEFORE resolve_multi_unit_splits() even when
    # use_client_lib=True (Case B), whenever pinout data is missing from both caches.
    if use_client_lib and auto_hydrate:
        for dp in design_parts:
            if dp.get("units") or not dp.get("ic"):
                continue
            ref_id = str(dp["id"])
            lcsc_id = str(dp.get("lcsc") or "").strip().upper()
            raw_pt = raw_parts_by_id.get(ref_id) or {}
            pref_id = str(raw_pt.get("ref_prefix") or (re.match(r"^([A-Za-z]+)", ref_id).group(1).upper() if re.match(r"^([A-Za-z]+)", ref_id) else "U"))
            if not lcsc_id or not re.fullmatch(r"C\d{4,}", lcsc_id):
                continue
            if lcsc_id in CLIENT_LIB_MULTIPARTS or raw_pt.get("sub_parts") or raw_pt.get("native_sub_parts") or isinstance(raw_pt.get("pin_defs"), dict):
                continue
            if ref_id not in unit_groups and pref_id not in {"U", "IC"}:
                continue
            if _find_pinout_with_syslib_fallback(
                lcsc_id or str(dp.get("mpn") or ""),
                hydrated_cache_path=hydrated_cache_path,
                syslib_cache_path=syslib_cache_path,
            ) is None:
                hyd_res = hydrate_device_pinout_live(lcsc_id, cache_path=hydrated_cache_path)
                if hyd_res is not None:
                    hydrated_parts.append(f"{ref_id}:{lcsc_id}({hyd_res.get('mpn')})")

    design_parts_sch, sch_blocks, multi_unit_map = resolve_multi_unit_splits(
        design_parts,
        working_blocks,
        use_client_lib=use_client_lib,
        auto_multi_unit=auto_split_enabled,
        unit_groups=unit_groups or None,
        carbon_mode=carbon_mode,
        schematic_only=schematic_only,
        auto_hydrate=auto_hydrate,
        hydrated_cache_path=hydrated_cache_path,
        syslib_cache_path=syslib_cache_path,
        raw_parts_by_id=raw_parts_by_id,
        preserve_pin_order=bool(spec.get("preserve_pin_order", False)),
    )

    unit_to_base = {uid: base for base, uids in multi_unit_map.items() for uid in uids}
    # Expand base-designator rotations onto split multi-unit references cleanly (e.g. "U1" -> "U1.1", "U1.2", ...)
    resolved_rotations: dict[str, int] = {}
    if isinstance(rotations, dict):
        for r_key, r_val in rotations.items():
            rk_s = str(r_key)
            if rk_s in multi_unit_map:
                for uid in multi_unit_map[rk_s]:
                    resolved_rotations.setdefault(uid, r_val)
            else:
                resolved_rotations[rk_s] = r_val
    block_placements = spec.get("schematic_positions") or {}
    if (not isinstance(block_placements, dict)
        or block_placements.keys() - {part["id"] for part in design_parts_sch}
        or any(not isinstance(pos, list) or len(pos) != 3 or any(type(v) is not int for v in pos)
               or pos[0] % 10 or pos[1] % 10 or pos[2] not in (0, 90, 180, 270) for pos in block_placements.values())):
        raise ValueError("schematic_positions requires known symbol refs and [x, y, rotation] on the 10-unit grid")
    print_sources = [block["sheet"] for block in sch_blocks]
    if pack_a3:
        # A private routing canvas per section gives exact extents and prevents
        # two neighboring regions from being joined by accidental geometry.
        for i, block in enumerate(sch_blocks, 1):
            block["sheet"] = i
    buck_blocks: dict[int, tuple[dict, dict]] | None = {} if (strict_quality or schematic_only or pack_a3) else None
    carbon_blocks: dict[int, tuple[dict, dict]] | None = {} if pack_a3 else None
    sch_place, layout_meta = plan_landscape_bento_placements(
        design_parts_sch,
        sch_blocks,
        is_power_up_fn=_is_power_up_net,
        is_gnd_down_fn=_is_gnd_down_net,
        buck_blocks=buck_blocks,
        carbon_blocks=carbon_blocks,
        paper_limit=paper_limits.get(paper) if paper else None,
        forced_rotations=resolved_rotations,
        block_placements=block_placements,
        compact_sections=pack_a3,
    )
    built_sheet_names = list(sheet_names)
    sheet_sources = list(layout_meta["sheet_sources"].values())
    if pack_a3:
        built_sheet_names = [block["title"] for block in sch_blocks]
    elif sheet_sources:
        counters: dict[int, int] = {}
        built_sheet_names = []
        for source in sheet_sources:
            counters[source] = counters.get(source, 0) + 1
            name = sheet_names[source - 1]
            built_sheet_names.append(name if counters[source] == 1 else f"{name} {counters[source]}")
        built_sheet_names.extend(sheet_names[max(sheet_sources):])
    sch_entries = {part["id"]: part for part in design_parts_sch}
    arranged_refs: set[str] = set(pin_sides.keys())
    if bool(spec.get("preserve_pin_order", False)):
        arranged_refs.update(sch_entries.keys())
    for u_base, u_rows in (unit_groups or {}).items():
        if isinstance(u_rows, list) and any(isinstance(r, dict) and r.get("preserve_pin_order") for r in u_rows):
            arranged_refs.add(str(u_base))
            arranged_refs.update(multi_unit_map.get(str(u_base), []))
    for pt_raw in norm_parts:
        if pt_raw.get("preserve_pin_order"):
            arranged_refs.add(str(pt_raw["id"]))
    for placement, topology in (buck_blocks or {}).values():
        b_entry = sch_entries[topology["ref"]]
        if isinstance(b_entry.get("symbol"), dict):
            symbol = b_entry["symbol"]
            names = {row.split(":", 2)[0]: row.split(":", 2)[1] for row in symbol["pins"]}
            symbol["pitch"] = 100
            # Bottom-to-top: RT/EN/VIN on the left, BOOT above SW on the right.
            pin_columns = {"L": ("4", "3", "2"), "R": ("5", "6", "9", "7", "8", "1")}
            symbol["pins"] = [f"{pin}:{names[pin]}:B:{side}" for side, column in pin_columns.items() for pin in column]
        arranged_refs.add(topology["ref"])
        for ref in placement:
            if ref != topology["ref"]:
                sch_entries[ref]["displayValue"] = True
    for placement, ctopo in (carbon_blocks or {}).values():
        for sym_ref, col_spec in (ctopo.get("symbol_pin_columns") or {}).items():
            entry = sch_entries.get(sym_ref)
            if not entry or not isinstance(entry.get("symbol"), dict) or entry["symbol"].get("raw"):
                continue
            symbol = entry["symbol"]
            names = {row.split(":", 2)[0]: (row.split(":", 2)[1] if len(row.split(":", 2)) > 1 else row.split(":", 2)[0]) for row in symbol["pins"]}
            if col_spec.get("pitch"):
                symbol["pitch"] = int(col_spec["pitch"])
            new_rows = []
            for side in ("L", "R"):
                for pin in col_spec.get(side) or ():
                    if pin in names:
                        new_rows.append(f"{pin}:{names[pin]}:B:{side}")
            if len(new_rows) == len(symbol["pins"]):
                symbol["pins"] = new_rows
                arranged_refs.add(sym_ref)
        for ref in placement:
            if ref in sch_entries and re.fullmatch(r"(?:[RCL]|F)\d+", ref):
                sch_entries[ref]["displayValue"] = True
    if pack_a3 and not use_client_lib:
        for ref, entry in sch_entries.items():
            if ref not in arranged_refs:
                auto_arrange_ic_symbol_pins(entry)

    draft_design: dict[str, Any] = {
        "name": board_name,
        "sheets": len(built_sheet_names),
        "sheetNames": built_sheet_names,
        "frame": {
            "titleBlock": True, "standardPaper": not strict_quality, "adaptiveLandscape": strict_quality,
            "cleanSchematic": strict_quality or carbon_mode,
            **frame_options, "paper": paper,
        },
        "board": {"width": board_w, "height": board_h, "layers": layers},
        "powers": powers_dict,
        "blocks": sch_blocks,
        "parts": design_parts_sch,
        "skipPcb": schematic_only,
        "pcb": {"mode": "placed-only", "place": pcb_place},
        "sch": {"place": sch_place, "wires": [], "flags": [], "ports": []},
    }

    draft_path = board_dir.parent / f"_{board_dir.name}_draft_geom.json"
    draft_path.write_text(json.dumps(draft_design, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        geom_flags = ["--design", str(draft_path), "--dir", str(board_dir), "--geometry"]
        if schematic_only:
            geom_flags.append("--schematic-only")
        geom_res = run_eprj3_script("build", geom_flags)
    finally:
        draft_path.unlink(missing_ok=True)

    if not geom_res["ok"] or not isinstance(geom_res["data"], dict):
        raise RuntimeError(f"eprj3 --geometry probe failed: {geom_res['stderr'] or geom_res['stdout']}")

    # Universal SYS_LIB 2-Pin Orientation Self-Calibration:
    # Some EasyEDA Pro SYS_LIB passive symbols (e.g. C371977 0402 cap) are drawn natively VERTICAL at rot=0
    # rather than horizontal. Probe true pin vectors and auto-calibrate rotation so every shunt/decoupling
    # passive stands strictly vertical (power UP, GND DOWN) and every series passive stays strictly horizontal!
    if use_client_lib and not block_placements:
        recalibrated = 0
        for gp in geom_res["data"].get("parts") or []:
            ref = str(gp.get("ref") or "")
            if ref not in sch_place or ref in rotations:
                continue
            pref_m = re.match(r"^([A-Za-z]+)", ref)
            pref = pref_m.group(1).upper() if pref_m else ""
            gpins = gp.get("pins") or []
            if pref not in {"R", "C", "L", "FB", "D", "TVS", "LED", "F"} or len(gpins) != 2:
                continue
            cur_rot = int(sch_place[ref][2]) % 360
            cx, cy = float(gp.get("at", [0, 0])[0]), float(gp.get("at", [0, 0])[1])
            p_a, p_b = gpins[0], gpins[1]
            ax, ay = float(p_a["sheetAt"][0]) - cx, float(p_a["sheetAt"][1]) - cy
            bx, by = float(p_b["sheetAt"][0]) - cx, float(p_b["sheetAt"][1]) - cy
            na, nb = str(p_a.get("net") or "").strip(), str(p_b.get("net") or "").strip()
            both_gnd = _is_gnd_down_net(na) and _is_gnd_down_net(nb)
            both_pwr = _is_power_up_net(na) and _is_power_up_net(nb)
            # Dual-ground (EMI Y-cap e.g. ETH2_CHS_GND<->GND) and dual-power bridges MUST stay horizontal!
            want_vert = False if (both_gnd or both_pwr) else (cur_rot in (90, 270))
            is_vert_now = abs(ay - by) > abs(ax - bx) + 1.0
            is_horiz_now = abs(ax - bx) > abs(ay - by) + 1.0
            # Recover native rot=0 pin offsets by inverse-rotating current world offsets by -cur_rot
            rad_inv = math.radians(-cur_rot)
            ci, si = math.cos(rad_inv), math.sin(rad_inv)
            rax, ray = ax * ci - ay * si, ax * si + ay * ci
            rbx, rby = bx * ci - by * si, bx * si + by * ci

            def _rot_pt(rx: float, ry: float, deg: int) -> tuple[float, float]:
                r = math.radians(deg)
                return rx * math.cos(r) - ry * math.sin(r), rx * math.sin(r) + ry * math.cos(r)

            need_fix = (want_vert and not is_vert_now) or ((not want_vert) and not is_horiz_now)
            if want_vert and is_vert_now:
                # Also verify GND is DOWN (-Y) and POWER is UP (+Y)
                if (_is_gnd_down_net(na) and not _is_gnd_down_net(nb) and ay > by + 1.0) or (
                    _is_gnd_down_net(nb) and not _is_gnd_down_net(na) and by > ay + 1.0
                ):
                    need_fix = True
                elif (_is_power_up_net(na) and not _is_power_up_net(nb) and ay < by - 1.0) or (
                    _is_power_up_net(nb) and not _is_power_up_net(na) and by < ay - 1.0
                ):
                    need_fix = True
            if need_fix:
                best_r = cur_rot
                for cand_r in (0, 90, 180, 270):
                    cax, cay = _rot_pt(rax, ray, cand_r)
                    cbx, cby = _rot_pt(rbx, rby, cand_r)
                    if want_vert:
                        if abs(cay - cby) <= abs(cax - cbx) + 1.0:
                            continue
                        if _is_gnd_down_net(na) and cay > cby:
                            continue
                        if _is_gnd_down_net(nb) and cby > cay:
                            continue
                        if _is_power_up_net(na) and not _is_power_up_net(nb) and cay < cby:
                            continue
                        if _is_power_up_net(nb) and not _is_power_up_net(na) and cby < cay:
                            continue
                        best_r = cand_r
                        break
                    else:
                        if abs(cax - cbx) > abs(cay - cby) + 1.0:
                            best_r = cand_r
                            break
                if best_r != cur_rot:
                    sch_place[ref][2] = best_r
                    recalibrated += 1

        # Real SYS_LIB Body Overlap Guard: when an IC only declares a subset of its physical pins
        # (e.g. 18 connected pins on a 100-pin LQFP), pre-geometry estimation underestimates its real
        # SYS_LIB symbol height. Push any overlapping non-Carbon satellite cleanly below the IC body!
        protected_refs: set[str] = {
            r for pl, _ in [*(carbon_blocks or {}).values(), *(buck_blocks or {}).values()] for r in pl
        }
        gparts_by_sheet: dict[int, list[tuple[str, int, tuple[float, float, float, float], float, float]]] = {}
        for gp in geom_res["data"].get("parts") or []:
            ref = str(gp.get("ref") or "")
            if ref not in sch_place:
                continue
            s_no = int(gp.get("sheet", 1))
            gpins = gp.get("pins") or []
            p_at = gp.get("place") or gp.get("at") or [sch_place[ref][0], sch_place[ref][1], 0]
            cx, cy = float(p_at[0]), float(p_at[1])
            gbb = gp.get("bbox") or {}
            xs = [cx - 12.0, cx + 12.0]
            ys = [cy - 12.0, cy + 12.0]
            if isinstance(gbb, dict) and {"x1", "y1", "x2", "y2"} <= set(gbb):
                xs.extend([cx + float(gbb["x1"]), cx + float(gbb["x2"])])
                ys.extend([cy + float(gbb["y1"]), cy + float(gbb["y2"])])
            for p in gpins:
                xs.append(float(p["sheetAt"][0]))
                ys.append(float(p["sheetAt"][1]))
            bb = (min(xs), min(ys), max(xs), max(ys))
            # Reserve vertical staircase halo above/below 4-sided dense SYS_LIB ICs (e.g. 64/100/144p LQFP)
            # so neighboring passives on the same sheet never land inside the staircase fanout zone!
            n_top_v = sum(1 for p in gpins if abs(float(p["sheetAt"][1]) - bb[3]) <= 2.0 and (bb[0] + 5.0 < float(p["sheetAt"][0]) < bb[2] - 5.0))
            n_bot_v = sum(1 for p in gpins if abs(float(p["sheetAt"][1]) - bb[1]) <= 2.0 and (bb[0] + 5.0 < float(p["sheetAt"][0]) < bb[2] - 5.0))
            stair_top = (35.0 + (n_top_v // 2 + 2) * 10.0) if n_top_v >= 4 else 35.0
            stair_bot = (35.0 + (n_bot_v // 2 + 2) * 10.0) if n_bot_v >= 4 else 35.0
            gparts_by_sheet.setdefault(s_no, []).append((ref, len(gpins), bb, stair_top, stair_bot))
        for _s_no, items in gparts_by_sheet.items():
            anchors = [(r, pc, bb, st, sb) for r, pc, bb, st, sb in items if pc >= 8]
            if anchors:
                pushed_bot_xs: list[float] = []
                pushed_top_xs: list[float] = []
                for oref, opc, obb, _ost, _osb in items:
                    if oref in protected_refs:
                        continue
                    hit_anchors = [
                        (abb, ast, asb) for aref, apc, abb, ast, asb in anchors
                        if aref != oref and opc < apc
                        and min(obb[2], abb[2] + 55.0) > max(obb[0], abb[0] - 55.0)
                        and min(obb[3], abb[3] + ast) > max(obb[1], abb[1] - asb)
                    ]
                    if not hit_anchors:
                        continue
                    ocy = 0.5 * (obb[1] + obb[3])
                    acy = 0.5 * (min(abb[1] for abb, _, _ in hit_anchors) + max(abb[3] for abb, _, _ in hit_anchors))
                    oh = max(40.0, obb[3] - obb[1])
                    new_x = float(sch_place[oref][0])
                    if ocy >= acy:
                        highest_y = max(abb[3] + ast for abb, ast, _ in hit_anchors)
                        new_y = math.ceil((highest_y + oh / 2.0 + 45.0) / 10.0) * 10.0
                        while any(abs(new_x - px) < 75.0 for px in pushed_top_xs):
                            new_x += 80.0
                        pushed_top_xs.append(new_x)
                    else:
                        lowest_y = min(abb[1] - asb for abb, _, asb in hit_anchors)
                        new_y = math.floor((lowest_y - oh / 2.0 - 45.0) / 10.0) * 10.0
                        while any(abs(new_x - px) < 75.0 for px in pushed_bot_xs):
                            new_x += 80.0
                        pushed_bot_xs.append(new_x)
                    sch_place[oref][0] = new_x
                    sch_place[oref][1] = new_y
                    recalibrated += 1

            # Also prevent tight horizontal crowding between real SYS_LIB multi-pin symbols (>=3 pins, e.g. WS2812B-V5
            # LED chains, SOT-23-5/6 chips, connectors) whose live symbol width exceeds offline estimates!
            multi_items = [
                (r, pc, bb)
                for r, pc, bb, _st, _sb in items
                if r not in protected_refs and pc >= 3
            ]
            if len(multi_items) >= 2:
                multi_items.sort(key=lambda it: (round(0.5 * (it[2][1] + it[2][3]) / 50.0), it[2][0]))
                placed_rows: list[tuple[float, float, float, float]] = []
                for ref_m, _pc_m, bb_m in multi_items:
                    dx_shift = 0.0
                    for px1, py1, px2, py2 in placed_rows:
                        if min(bb_m[3], py2) > max(bb_m[1], py1) - 20.0:
                            gap_x = (bb_m[0] + dx_shift) - px2
                            if gap_x < 60.0 and (bb_m[2] + dx_shift) > px1:
                                need = math.ceil((60.0 - gap_x) / 10.0) * 10.0
                                dx_shift += need
                    if dx_shift > 0.0:
                        sch_place[ref_m][0] = float(sch_place[ref_m][0]) + dx_shift
                        recalibrated += 1
                    placed_rows.append((bb_m[0] + dx_shift, bb_m[1], bb_m[2] + dx_shift, bb_m[3]))

        if recalibrated > 0:
            draft_design["sch"]["place"] = sch_place
            draft_path2 = board_dir.parent / f"_{board_dir.name}_draft_geom2.json"
            draft_path2.write_text(json.dumps(draft_design, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                geom_flags2 = ["--design", str(draft_path2), "--dir", str(board_dir), "--geometry"]
                if schematic_only:
                    geom_flags2.append("--schematic-only")
                geom_res2 = run_eprj3_script("build", geom_flags2)
            finally:
                draft_path2.unlink(missing_ok=True)
            if geom_res2["ok"] and isinstance(geom_res2["data"], dict):
                geom_res = geom_res2

    if not schematic_only and (geom_res["data"].get("footprints") or []):
        explicit_board = bool(board_cfg.get("width_mil") and board_cfg.get("height_mil"))
        pcb_place, board_w, board_h = _repack_pcb_from_geometry(
            geom_res["data"]["footprints"],
            pcb_place,
            existing_map,
            board_w,
            board_h,
            explicit_board=explicit_board,
        )
        draft_design["pcb"]["place"] = pcb_place
        draft_design["board"]["width"] = board_w
        draft_design["board"]["height"] = board_h

    tight_grid_mode = bool(
        frame_options.get("tightGrid")
        or str(frame_options.get("zoneStroke") or "").strip().upper() == "SOLID"
    )
    wires, flags, ports, frames, wire_meta = route_datasheet_schematic_wires(
        geom_res["data"].get("parts") or [],
        sch_blocks,
        powers_dict,
        is_power_up_fn=_is_power_up_net,
        is_gnd_down_fn=_is_gnd_down_net,
        required_direct_links=[*expected_direct, *((spec.get("quality") or {}).get("direct_links") or [])],
        buck_blocks=buck_blocks,
        carbon_blocks=carbon_blocks,
        link_all_islands=bool(draft_design["frame"]["cleanSchematic"]),
        compact_frames=pack_a3,
        tight_frames=tight_grid_mode,
    )

    draft_design["sch"] = {
        "place": sch_place,
        "wires": wires,
        "flags": flags,
        "ports": ports,
        "frames": frames,
    }
    paper_decisions: dict[str, dict[str, Any]] = {}
    if paper:
        if pack_a3:
            tight_grid = bool(
                frame_options.get("tightGrid")
                or str(frame_options.get("zoneStroke") or "").strip().upper() == "SOLID"
            )
            preserve_order = bool(
                frame_options.get("preserveBlockOrder")
                or frame_options.get("preserve_block_order")
                or spec.get("preserve_block_order")
            )
            raw_sp = frame_options.get("sheetPapers") or frame_options.get("sheet_papers") or spec.get("sheet_papers") or {}
            resolved_sheet_papers: dict[str, tuple[int, int]] = {}
            if isinstance(raw_sp, dict):
                for sp_k, sp_v in raw_sp.items():
                    sp_tag = str(sp_v).strip().upper()
                    if sp_tag in paper_limits and sp_tag != "A4-A3":
                        resolved_sheet_papers[str(sp_k)] = paper_limits[sp_tag]
            zone_stroke_upper = str(frame_options.get("zoneStroke") or "SHORT_DASH").strip().upper()
            raw_gutter = frame_options.get("zoneGutter")
            resolved_gutter = (
                int(raw_gutter)
                if isinstance(raw_gutter, (int, float))
                else (0 if (tight_grid and zone_stroke_upper == "SOLID") else (30 if tight_grid else 50))
            )
            built_sheet_names = pack_printed_sheets(
                draft_design["sch"], sch_blocks, print_sources, sheet_names, sheet_groups, paper_limits[paper],
                paper_mode=paper,
                tight_grid=tight_grid,
                frame_gutter=resolved_gutter,
                preserve_block_order=preserve_order,
                sheet_papers=resolved_sheet_papers or None,
                paper_decisions_out=paper_decisions,
            )
            draft_design["sheets"] = len(built_sheet_names)
            draft_design["sheetNames"] = built_sheet_names
        else:
            align_to_paper_margin(draft_design["sch"], sch_blocks, 195 if draft_design["frame"]["titleBlock"] else 35)
    if draft_design["frame"]["cleanSchematic"]:
        preserved_by_sheet = _collect_preserved_intra_block_nets(
            spec,
            draft_design["sch"]["wires"],
            draft_design["sch"]["flags"],
            draft_design["sch"]["ports"],
        )
        draft_design["sch"]["wires"] = group_schematic_conductors(
            draft_design["sch"]["wires"],
            labeled_nets_by_sheet=preserved_by_sheet,
        )

    build_json_tmp = board_dir.parent / f"_{board_dir.name}_design_build.json"
    build_json_tmp.write_text(json.dumps(draft_design, ensure_ascii=False, indent=2), encoding="utf-8")
    stage_dir: Path | None = None
    try:
        has_existing = any(board_dir.glob("*.eprj3"))
        if has_existing and strict_quality:
            raise FileExistsError(f"Output directory acquired an existing project: {board_dir}")
        use_staging = not strict_quality
        target_dir = board_dir
        if use_staging:
            stage_dir = board_dir.parent / f"_{board_dir.name}_stage_{os.getpid()}"
            if stage_dir.exists():
                shutil.rmtree(stage_dir, ignore_errors=True)
            stage_dir.mkdir(parents=True, exist_ok=True)
            target_dir = stage_dir
        build_flags = ["--design", str(build_json_tmp), "--dir", str(target_dir), "--allow-intent", "--allow-lint", "--allow-drc"]
        if schematic_only:
            build_flags.append("--schematic-only")
        if not strict_quality:
            build_flags.append("--force")
        if use_client_lib:
            build_flags.append("--allow-sch-drc")
        build_res = run_eprj3_script("build", build_flags)
        if build_res["ok"] and stage_dir is not None:
            owned_dirs = ("sch", "pcb", "panel", ".tmp")
            for owned_dir in owned_dirs:
                shutil.rmtree(board_dir / owned_dir, ignore_errors=True)
            for idx_file in board_dir.glob("*.eprj3"):
                idx_file.unlink(missing_ok=True)
            (board_dir / ".easyeda-pro-client.json").unlink(missing_ok=True)
            for owned_dir in owned_dirs:
                src_sub = stage_dir / owned_dir
                if src_sub.exists():
                    shutil.move(str(src_sub), str(board_dir / owned_dir))
            for idx_file in stage_dir.glob("*.eprj3"):
                shutil.move(str(idx_file), str(board_dir / idx_file.name))
            client_meta = stage_dir / ".easyeda-pro-client.json"
            if client_meta.exists():
                shutil.move(str(client_meta), str(board_dir / client_meta.name))
    finally:
        build_json_tmp.unlink(missing_ok=True)
        if stage_dir is not None and stage_dir.exists():
            shutil.rmtree(stage_dir, ignore_errors=True)

    if not build_res["ok"]:
        out_tail = (build_res["stdout"] or "")[-1800:]
        stderr = build_res["stderr"] or ""
        paper_error = next((line.removeprefix("Error: ") for line in stderr.splitlines()
                            if line.startswith("Error: Schematic page ")), None)
        if paper_error:
            return {"ok": False, "stage": "schematic-paper", "error": paper_error}
        err_tail = stderr[-1200:]
        raise RuntimeError(f"eprj3 build failed:\nSTDERR: {err_tail}\nSTDOUT_TAIL: {out_tail}")

    if not use_client_lib:
        # Authentic SYS_LIB devices already carry exact LCSC BOM metadata; stamping
        # synthetic Value overrides onto SYS_LIB DEVICE docs triggers ATTRMATCHCODE.
        _stamp_bom_metadata_into_eprj3(board_dir, meta_by_refdes)
    else:
        live_split_meta: dict[str, dict[str, Any]] = {}
        for dp_s in design_parts_sch:
            if not dp_s.get("liveSplitFromSysLib"):
                continue
            ref_s = str(dp_s["id"])
            raw_s = raw_parts_by_id.get(ref_s) or {}
            ver_s = _find_pinout_with_syslib_fallback(
                str(dp_s.get("lcsc") or dp_s.get("mpn") or ""),
                hydrated_cache_path=hydrated_cache_path,
                syslib_cache_path=syslib_cache_path,
            ) or {}
            fp_n = str(
                dp_s.get("footprintName")
                or ver_s.get("footprintName")
                or (dp_s.get("footprint") or {}).get("name")
                or ""
            ).strip()
            if fp_n.upper() == "SMD":
                fp_n = ""
            live_split_meta[ref_s] = {
                "designator": str(dp_s.get("designator") or raw_s.get("ref_prefix") or "U"),
                "mpn": str(dp_s.get("mpn") or raw_s.get("mpn") or ver_s.get("mpn") or ""),
                "lcsc": str(dp_s.get("lcsc") or raw_s.get("lcsc") or ver_s.get("lcsc") or ""),
                "supplier": str(dp_s.get("supplier") or raw_s.get("supplier") or "LCSC"),
                "manufacturer": str(dp_s.get("manufacturer") or raw_s.get("manufacturer") or ver_s.get("manufacturer") or ""),
                "description": str(dp_s.get("description") or raw_s.get("description") or ver_s.get("description") or ""),
                "supplierFootprint": str(dp_s.get("supplierFootprint") or raw_s.get("supplierFootprint") or ver_s.get("supplierFootprint") or ""),
                "footprintName": fp_n,
                "deviceUuid": str(dp_s.get("deviceUuid") or raw_s.get("deviceUuid") or ver_s.get("uuid") or ""),
                "libraryUuid": str(dp_s.get("libraryUuid") or raw_s.get("libraryUuid") or ver_s.get("libraryUuid") or ""),
                "deviceSource": str(dp_s.get("deviceSource") or raw_s.get("deviceSource") or ver_s.get("deviceSource") or ""),
                "dnp": bool(raw_s.get("dnp", False)),
            }
        if live_split_meta:
            _align_live_split_syslib_devices(board_dir, live_split_meta)
        if any(m.get("dnp") for m in meta_by_refdes.values()):
            _stamp_bom_metadata_into_eprj3(board_dir, meta_by_refdes, dnp_only=True)
    if multi_unit_map:
        _sync_multi_unit_attributes_in_eprj3(
            board_dir,
            meta_by_refdes,
            set(multi_unit_map.keys()),
            is_live_client_lib=bool(use_client_lib),
        )
    zone_style = str(draft_design["frame"].get("zoneStyle") or ("carbon" if draft_design["frame"].get("cleanSchematic") else "dashed"))
    eff_board_layers = int(draft_design.get("board", {}).get("layers") or 0) or None
    panel_res = synthesize_offsheet_layout_panels(
        board_dir,
        upgrade_bento_dashed=(zone_style == "dashed"),
        layer_count=eff_board_layers,
    )
    polish_schematic_titles_and_symbol_headers(board_dir)
    labels_settled = settle_generated_terminal_labels(board_dir) if draft_design["frame"]["cleanSchematic"] else 0

    # Persist normalized flat Agent spec inside project directory so `eda_sch_patch` can execute surgical incremental ECOs
    full_pins_by_id: dict[str, dict[str, str]] = {
        str(dp["id"]): {str(k): str(v) for k, v in (dp.get("pins") or {}).items()}
        for dp in design_parts
    }
    for gpart in geom_res["data"].get("parts") or []:
        gref = unit_to_base.get(str(gpart.get("ref") or ""), str(gpart.get("ref") or ""))
        pmap = full_pins_by_id.setdefault(gref, {})
        for gpin in gpart.get("pins") or []:
            pnum = str(gpin.get("num") or "")
            if pnum and pnum not in pmap:
                pmap[pnum] = str(gpin.get("net") or "NC")

    canonical_spec = {
        "schema": "agent-eda-flow/sch-spec/v1",
        "board_name": board_name,
        "use_client_lib": bool(use_client_lib),
        "board": {"width_mil": board_w, "height_mil": board_h, "layers": layers, "stackup": resolved_stackup},
        "sheets": sheet_names,
        "blocks": orig_norm_blocks,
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
    # Preserve `preset` (including nested `frame.preset` or prior on-disk `agent_sch_spec.json` preset)
    # and authoring fields so `sch-build` never silently strips `"preset": "carbon-a4"` on rebuild!
    prior_spec_preset: str | None = None
    existing_spec_file = board_dir / SPEC_FILENAME
    if existing_spec_file.is_file():
        try:
            _prev_spec = json.loads(existing_spec_file.read_text(encoding="utf-8"))
            if isinstance(_prev_spec, dict) and _prev_spec.get("preset"):
                prior_spec_preset = str(_prev_spec["preset"])
        except (OSError, ValueError, TypeError):
            prior_spec_preset = None
    for key in (
        "preset",
        "passive_package",
        "auto_decompose",
        "quality",
        "frame",
        "schematic_only",
        "schematic_units",
        "schematic_direct_links",
        "schematic_pin_sides",
        "schematic_rotations",
        "schematic_positions",
        "pcb_layers",
        "stackup",
        "preserve_pin_order",
        "power_nets",
        "diff_pairs",
        "rf_nets",
        "custom_widths",
    ):
        if key in spec:
            canonical_spec[key] = spec[key]
    if "preset" not in canonical_spec:
        if preset:
            canonical_spec["preset"] = preset
        elif prior_spec_preset:
            canonical_spec["preset"] = prior_spec_preset
    (board_dir / SPEC_FILENAME).write_text(json.dumps(canonical_spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Record deterministic artifact provenance (tool version + timestamp + canonical spec SHA-256)
    from .provenance import record_build_provenance

    manifest = record_build_provenance(board_dir, stage="sch-build", spec=canonical_spec)

    # Run immediate verification gates so the Agent receives actionable feedback in one round-trip
    eprj3_val = run_eprj3_script("validate", ["--dir", str(board_dir), "--json"])
    eprj3_erc = run_eprj3_script("erc", ["--dir", str(board_dir), "--json"])
    eprj3_lint = run_eprj3_script("lint-layout", ["--dir", str(board_dir), "--json"])
    sch_canvas_audit = audit_schematic_canvas(board_dir, require_offsheet_panel=True)
    if schematic_only:
        from .tapeout_signoff import _extract_pure_schematic_enet

        enet = _extract_pure_schematic_enet(load_project_docs(board_dir)) or {"components": {}}
    else:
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

    structural_ok = bool(eprj3_val["ok"] and sch_canvas_audit["passed"])
    pinmux_errors = [
        e for e in (net_audit.get("errors") or [])
        if str(e.get("gate") or "").startswith("G7_")
    ]
    non_pinmux_net_errors = [
        e for e in (net_audit.get("errors") or [])
        if not str(e.get("gate") or "").startswith("G7_")
    ]
    direct_errors = []
    if expected_direct:
        from .quality_gate import _parse_schematic

        pins, _, islands, _, _ = _parse_schematic(load_project_docs(board_dir))
        for a, b in expected_direct:
            ap, bp = tuple(a.upper().rsplit(".", 1)), tuple(b.upper().rsplit(".", 1))
            net = pins.get(ap[0], {}).get(ap[1])
            if (not net or net != pins.get(bp[0], {}).get(bp[1]) or not islands.get(ap) or islands[ap] != islands.get(bp)):
                direct_errors.append([a, b])
    electrical_ok = bool(len(non_pinmux_net_errors) == 0 and physics_res["passed"] and not direct_errors)
    pinmux_ok = bool(len(pinmux_errors) == 0)
    design_quality = audit_design_quality(canonical_spec, board_dir) if strict_quality else None
    if design_quality is not None:
        (board_dir / QUALITY_REPORT).write_text(
            json.dumps(design_quality, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )
    all_passed = bool(
        structural_ok and electrical_ok and pinmux_ok and
        (design_quality is None or design_quality["ok"] and eprj3_erc["ok"] and eprj3_lint["ok"])
    )
    schematic_delivery_ready = bool(
        all_passed
        and erc_errors == 0
        and erc_warnings == 0
        and bool(sch_canvas_audit.get("delivery_ready"))
    )
    return {
        "ok": all_passed,
        "schematic_delivery_ready": schematic_delivery_ready,
        "schematic_delivery_blockers": list(sch_canvas_audit.get("delivery_blockers") or []),
        "design_quality": design_quality,
        "structural_ok": structural_ok,
        "electrical_ok": electrical_ok,
        "pinmux_ok": pinmux_ok,
        "project_dir": str(board_dir),
        "spec_file": str(board_dir / SPEC_FILENAME),
        "board_name": board_name,
        "generator": manifest.get("generator"),
        "summary": {
            "total_parts": len(design_parts),
            "sheets": len(built_sheet_names),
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
        "sheet_count": len(built_sheet_names),
        "block_count": len(norm_blocks),
        "part_count": len(design_parts),
        "standardization": {
            "total_parts": len(norm_parts),
            "lcsc_bound": sum(1 for p in norm_parts if p.get("lcsc")),
            "lcsc_coverage_pct": round(100.0 * sum(1 for p in norm_parts if p.get("lcsc")) / max(1, len(norm_parts)), 1),
            "basic_parts": sum(1 for p in norm_parts if p.get("jlcpcb_part_class") == "Basic Part"),
            "dnp_parts": sum(1 for p in norm_parts if p.get("dnp")),
            "auto_standardized": auto_standardized_parts,
            "missing_lcsc": [p["id"] for p in norm_parts if not p.get("lcsc")],
        },
        "hydrated_parts": hydrated_parts,
        "preserved_pcb_placements": kept_pcb_count,
        "offsheet_panels": panel_res["sheets_updated"],
        "terminal_labels_settled": labels_settled,
        "schematic_direct_links": {"checked": len(expected_direct), "failed": direct_errors},
        "paper_decisions": paper_decisions,
        "paper_escalation_reasons": {
            sname: dec["paper_escalation_reason"]
            for sname, dec in paper_decisions.items()
            if dec.get("paper_escalation_reason")
        },
        "topology_metrics": {
            **layout_meta,
            **wire_meta,
            "multi_unit_ics": multi_unit_map,
            "paper_decisions": paper_decisions,
        },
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

    if "quality" in base_spec and target_dir == src_dir:
        raise ValueError("Datasheet-profile ECOs must target a new directory; the source project is read-only")
    if "quality" in patch:
        base_spec["quality"] = patch["quality"]
    if isinstance(patch.get("board"), dict):
        base_spec.setdefault("board", {}).update(patch["board"])
    if isinstance(patch.get("sheets"), list):
        base_spec["sheets"] = list(patch["sheets"])
    raw_sheet_names = patch.get("sheet_names")
    if isinstance(raw_sheet_names, list) and raw_sheet_names:
        base_spec["sheets"] = [str(s).strip() or f"Sheet{i}" for i, s in enumerate(raw_sheet_names, 1)]
    elif isinstance(raw_sheet_names, dict) and raw_sheet_names:
        cur_sheets = list(base_spec.get("sheets") or ["01_主原理图"])
        for k, v in raw_sheet_names.items():
            try:
                idx_1 = int(str(k).strip())
            except ValueError:
                continue
            if idx_1 >= 1:
                while len(cur_sheets) < idx_1:
                    cur_sheets.append(f"Sheet{len(cur_sheets) + 1}")
                cur_sheets[idx_1 - 1] = str(v).strip() or cur_sheets[idx_1 - 1]
        base_spec["sheets"] = cur_sheets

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
    raw_up = patch.get("update_parts") or {}
    if isinstance(raw_up, list):
        norm_up: dict[str, dict[str, Any]] = {}
        for item in raw_up:
            if isinstance(item, dict):
                rid = str(item.get("id") or item.get("ref") or item.get("designator") or "").strip()
                if rid:
                    norm_up[rid] = item
        raw_up = norm_up
    for ref_id, prop_updates in raw_up.items():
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
        if not (target_dir / SPEC_FILENAME).is_file():
            return build_out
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


def extract_live_schematic_preview(board_dir: Path, *, max_sheets: int = 6) -> dict[str, Any]:
    """Extract compact vector blueprint data from `.esch2` sheets for instant inline live preview."""
    root = Path(board_dir)
    if not root.is_dir():
        return {"sheets": []}
    esch_files = sorted(root.rglob("*.esch2"))
    spec_file = root / SPEC_FILENAME
    if spec_file.is_file():
        try:
            spec_sheets = [str(s).strip() for s in (json.loads(spec_file.read_text(encoding="utf-8")).get("sheets") or [])]
            order_map = {name: i for i, name in enumerate(spec_sheets)}
            esch_files.sort(key=lambda p: (order_map.get(p.stem, 9999), p.name))
        except Exception:
            pass
    esch_files = esch_files[:max_sheets]
    if not esch_files:
        return {"sheets": []}
    sheets_out: list[dict[str, Any]] = []
    for ef in esch_files:
        comp_pos: dict[str, tuple[float, float]] = {}
        comp_des: dict[str, str] = {}
        wire_ids: set[str] = set()
        raw_lines: list[tuple[str, list[float]]] = []
        legacy_wires: list[list[float]] = []
        raw_boxes: list[tuple[float, float, float, float]] = []
        texts: list[dict[str, Any]] = []
        try:
            lines = ef.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        has_dochead = any('"type":"DOCHEAD"' in ln or '"type": "DOCHEAD"' in ln for ln in lines[:400])
        in_sch_page = not has_dochead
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
            rt = h.get("type")
            if rt == "DOCHEAD":
                dt = str(b.get("docType") or "").upper()
                in_sch_page = dt in {"SCH_PAGE", "SCHEMATIC_PAGE", "SCH"}
                continue
            if not in_sch_page:
                continue
            if rt == "COMPONENT" and h.get("id"):
                x, y = float(b.get("x") or 0.0), float(b.get("y") or 0.0)
                comp_pos[str(h["id"])] = (x, y)
            elif rt == "ATTR" and b.get("key") == "Designator" and b.get("parentId") and b.get("value"):
                comp_des[str(b["parentId"])] = str(b["value"])
            elif rt == "WIRE":
                if h.get("id"):
                    wire_ids.add(str(h["id"]))
                pts = b.get("points") or b.get("line") or []
                if isinstance(pts, list) and len(pts) >= 4 and all(isinstance(v, (int, float)) for v in pts[:4]):
                    legacy_wires.append([round(float(pts[0]), 1), round(float(pts[1]), 1), round(float(pts[2]), 1), round(float(pts[3]), 1)])
                elif isinstance(pts, list) and len(pts) >= 2 and isinstance(pts[0], (list, tuple)) and len(pts[0]) >= 2:
                    for p1, p2 in zip(pts, pts[1:], strict=False):
                        if len(p1) >= 2 and len(p2) >= 2:
                            legacy_wires.append([round(float(p1[0]), 1), round(float(p1[1]), 1), round(float(p2[0]), 1), round(float(p2[1]), 1)])
            elif rt == "LINE":
                lg = str(b.get("lineGroup") or "")
                sx = b.get("startX")
                sy = b.get("startY")
                ex = b.get("endX")
                ey = b.get("endY")
                if all(isinstance(v, (int, float)) for v in (sx, sy, ex, ey)):
                    raw_lines.append((lg, [round(float(sx), 1), round(float(sy), 1), round(float(ex), 1), round(float(ey), 1)]))
            elif rt == "RECT" and not b.get("partId"):
                if all(isinstance(b.get(k), (int, float)) for k in ("dotX1", "dotY1", "dotX2", "dotY2")):
                    rx1, ry1 = float(b["dotX1"]), float(b["dotY1"])
                    rx2, ry2 = float(b["dotX2"]), float(b["dotY2"])
                else:
                    rx1 = float(b.get("x") or 0.0)
                    ry1 = float(b.get("y") or 0.0)
                    rx2 = rx1 + float(b.get("width") or 0.0)
                    ry2 = ry1 + float(b.get("height") or 0.0)
                bx1, bx2 = min(rx1, rx2), max(rx1, rx2)
                by1, by2 = min(ry1, ry2), max(ry1, ry2)
                bw, bh = bx2 - bx1, by2 - by1
                if 120.0 <= bw <= 1150.0 and 80.0 <= bh <= 800.0:
                    raw_boxes.append((round(bx1, 1), round(by1, 1), round(bx2, 1), round(by2, 1)))
            elif rt == "POLY" and not b.get("partId"):
                pts = b.get("points")
                if isinstance(pts, list) and len(pts) >= 4:
                    p_xs = [float(p[0]) for p in pts if isinstance(p, (list, tuple)) and len(p) >= 2 and isinstance(p[0], (int, float))]
                    p_ys = [float(p[1]) for p in pts if isinstance(p, (list, tuple)) and len(p) >= 2 and isinstance(p[1], (int, float))]
                    if p_xs and p_ys:
                        bx1, bx2, by1, by2 = min(p_xs), max(p_xs), min(p_ys), max(p_ys)
                        if 120.0 <= (bx2 - bx1) <= 1150.0 and 80.0 <= (by2 - by1) <= 800.0:
                            raw_boxes.append((round(bx1, 1), round(by1, 1), round(bx2, 1), round(by2, 1)))
            elif rt == "TEXT":
                val = str(b.get("value") or "").strip()
                tx = b.get("x")
                ty = b.get("y")
                if val and isinstance(tx, (int, float)) and isinstance(ty, (int, float)):
                    texts.append({
                        "value": val,
                        "x": float(tx),
                        "y": float(ty),
                        "color": str(b.get("color") or "").upper(),
                    })

        wires: list[list[float]] = [
            seg for lg, seg in raw_lines if (lg in wire_ids if wire_ids else True)
        ]
        if not wires and legacy_wires:
            wires = legacy_wires

        blocks_out: list[dict[str, Any]] = []
        for bx1, by1, bx2, by2 in raw_boxes:
            best_title = ""
            best_score = 1e9
            for t in texts:
                tx, ty = t["x"], t["y"]
                if (bx1 - 15.0) <= tx <= (bx2 - 20.0) and (by2 - 48.0) <= ty <= (by2 + 24.0):
                    dist = abs(tx - bx1) + abs(by2 - ty) * 2.0
                    # Strongly prefer magenta Bento module headers (#AA00AA)
                    if t["color"] == "#AA00AA":
                        dist -= 100.0
                    if dist < best_score:
                        best_score = dist
                        best_title = t["value"]
            if best_title.startswith("[PCB布局与走线红线"):
                continue
            blocks_out.append({
                "title": best_title[:40] if best_title else "",
                "x1": bx1,
                "y1": by1,
                "x2": bx2,
                "y2": by2,
            })

        # Ignore off-sheet right-hand boxes if schematic has main-sheet blocks
        main_blocks = [bk for bk in blocks_out if bk["x1"] < 1185.0]
        if main_blocks:
            blocks_out = main_blocks
        # Sort top-to-bottom (higher y2 first), then left-to-right (lower x1 first)
        blocks_out.sort(key=lambda bk: (-round(bk["y2"] / 120.0), bk["x1"]))
        for bi, bk in enumerate(blocks_out, 1):
            if not bk["title"]:
                bk["title"] = f"模块 {bi}"

        parts_list = [
            {"id": comp_des.get(cid, ""), "x": round(xy[0], 1), "y": round(xy[1], 1)}
            for cid, xy in comp_pos.items()
            if comp_des.get(cid)
        ]

        xs: list[float] = []
        ys: list[float] = []
        for bk in blocks_out:
            xs.extend([bk["x1"], bk["x2"]])
            ys.extend([bk["y1"], bk["y2"]])
        for pt in parts_list:
            xs.append(pt["x"])
            ys.append(pt["y"])
        for sg in wires[:500]:
            xs.extend([sg[0], sg[2]])
            ys.extend([sg[1], sg[3]])
        if not xs or not ys:
            xs, ys = [0.0, 1170.0], [0.0, 825.0]

        sheets_out.append(
            {
                "name": ef.stem,
                "bbox": [round(min(xs) - 30, 1), round(min(ys) - 30, 1), round(max(xs) + 30, 1), round(max(ys) + 30, 1)],
                "blocks": blocks_out[:24],
                "parts": parts_list[:180],
                "wires": wires[:500],
                "part_count": len(parts_list),
                "wire_count": len(wires),
            }
        )
    return {"sheets": sheets_out}


# ---------------------------------------------------------------------------
# v6.1 Circuit Topology vs Schematic Render Layout Decoupling & Invariance
# ---------------------------------------------------------------------------


@dataclass
class CircuitTopology:
    """Canonical electrical & BOM truth completely decoupled from schematic render layout.

    Excludes paper size, sheet pagination, block ordering, symbol coordinates, rotations,
    wire geometry, and visual presets so pure layout changes produce an identical topology
    and identical `topology_hash`.
    """

    board_name: str
    parts_bom: dict[str, dict[str, Any]]
    pin_net_equivalence_classes: list[list[tuple[str, str]]]
    assembly_variants: dict[str, Any]
    topology_hash: str
    source_kind: str = "spec"

    def to_dict(self) -> dict[str, Any]:
        return {
            "board_name": self.board_name,
            "source_kind": self.source_kind,
            "topology_hash": self.topology_hash,
            "part_count": len(self.parts_bom),
            "net_class_count": len(self.pin_net_equivalence_classes),
            "parts_bom": self.parts_bom,
            "pin_net_equivalence_classes": [
                [[ref, pin] for ref, pin in cls]
                for cls in self.pin_net_equivalence_classes
            ],
            "assembly_variants": self.assembly_variants,
        }


@dataclass
class SchematicRenderLayout:
    """Pure schematic presentation & pagination parameters decoupled from `CircuitTopology`."""

    preset: str | None = None
    paper: str | None = None
    sheets: list[str] = field(default_factory=list)
    sheet_plan: dict[str, Any] | list[dict[str, Any]] | None = None
    local_block_order: dict[str, list[str]] | list[str] | None = None
    symbol_rotations: dict[str, int] = field(default_factory=dict)
    pin_sides: dict[str, dict[str, str]] = field(default_factory=dict)
    frame_options: dict[str, Any] = field(default_factory=dict)
    auto_decompose: bool | None = None
    schematic_units: dict[str, Any] | None = None

    @classmethod
    def from_spec(cls, spec: dict[str, Any]) -> SchematicRenderLayout:
        frame = dict(spec.get("frame") or {}) if isinstance(spec.get("frame"), dict) else {}
        raw_sheets = [
            str(s.get("name") or s.get("title") or f"{idx + 1:02d}_原理图第{idx + 1}页")
            if isinstance(s, dict)
            else str(s)
            for idx, s in enumerate(spec.get("sheets") or [])
        ]
        rots = {
            str(k): int(v) % 360
            for k, v in (spec.get("schematic_rotations") or {}).items()
            if isinstance(v, (int, float))
        }
        pin_sides_raw = spec.get("schematic_pin_sides") or {}
        pin_sides_clean = (
            {str(k): {str(pk): str(pv) for pk, pv in v.items()} for k, v in pin_sides_raw.items() if isinstance(v, dict)}
            if isinstance(pin_sides_raw, dict)
            else {}
        )
        return cls(
            preset=str(spec.get("preset") or frame.get("preset") or "").strip() or None,
            paper=str(frame.get("paper") or "").strip() or None,
            sheets=raw_sheets,
            sheet_plan=copy.deepcopy(spec.get("sheet_plan")),
            local_block_order=copy.deepcopy(spec.get("local_block_order")),
            symbol_rotations=rots,
            pin_sides=pin_sides_clean,
            frame_options=frame,
            auto_decompose=spec.get("auto_decompose") if "auto_decompose" in spec else None,
            schematic_units=copy.deepcopy(spec.get("schematic_units")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "preset": self.preset,
            "paper": self.paper,
            "sheets": list(self.sheets),
            "sheet_plan": copy.deepcopy(self.sheet_plan),
            "local_block_order": copy.deepcopy(self.local_block_order),
            "symbol_rotations": dict(self.symbol_rotations),
            "pin_sides": copy.deepcopy(self.pin_sides),
            "frame_options": copy.deepcopy(self.frame_options),
            "auto_decompose": self.auto_decompose,
            "schematic_units": copy.deepcopy(self.schematic_units),
        }


_UNIT_SUFFIX_RE = re.compile(r"\.(?:\d+|P)$", re.IGNORECASE)
_SYNTHETIC_FP_PREFIX_RE = re.compile(r"^FP_[A-Za-z]+\d+_", re.IGNORECASE)


def _base_physical_designator(ref: str) -> str:
    return _UNIT_SUFFIX_RE.sub("", str(ref or "").strip())


def _pin_natural_sort_key(pin_no: str) -> tuple[int, int, str]:
    s = str(pin_no or "").strip()
    if s.isdigit():
        return (0, int(s), s)
    m = re.match(r"^([A-Za-z]+)(\d+)$", s)
    if m:
        return (1, int(m.group(2)), m.group(1).upper())
    return (2, 0, s.upper())


def _canonical_footprint_label(raw_fp: Any, supplier_fp: str = "") -> str:
    """Normalize footprint identifiers across specs and `.eprj3` DEVICE docs without aliasing distinct packages."""
    candidates: list[str] = []
    for src in (supplier_fp, raw_fp):
        if isinstance(src, dict):
            nm = str(src.get("name") or "").strip()
            if nm:
                candidates.append(nm)
        elif isinstance(src, str):
            s = src.strip()
            if not s:
                continue
            if s.startswith("{") and s.endswith("}"):
                try:
                    parsed = json.loads(s)
                    if isinstance(parsed, dict) and parsed.get("name"):
                        s = str(parsed["name"]).strip()
                except ValueError:
                    pass
            if s:
                candidates.append(s)

    # Prefer genuine package names over synthetic `FP_<ref>_<mpn>` or generic `SMD` placeholders
    filtered = [
        c for c in candidates
        if c.upper() != "SMD" and not _SYNTHETIC_FP_PREFIX_RE.match(c)
    ]
    ordered = filtered or candidates
    for cand in ordered:
        canon = parse_canonical_package(cand)
        if canon:
            return canon
    if ordered:
        return ordered[0].strip().upper()
    return ""


def _compute_pin_equivalence_classes(
    pin_entries: list[tuple[str, str, str, tuple[Any, ...] | None]],
) -> list[list[tuple[str, str]]]:
    """Compute canonical connected physical `(designator, pin)` equivalence classes via Union-Find.

    Unions pins sharing the same non-empty non-NC logical net OR the same physical `wire_island`,
    making the resulting partition 100% invariant to auto-net renaming, sheet splitting, and direct-wire
    vs off-page-connector representation.
    """
    parent: dict[tuple[str, str], tuple[str, str]] = {}

    def _find(x: tuple[str, str]) -> tuple[str, str]:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: tuple[str, str], b: tuple[str, str]) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    net_anchor: dict[str, tuple[str, str]] = {}
    island_anchor: dict[tuple[Any, ...], tuple[str, str]] = {}

    for ref_raw, pin_raw, net_raw, island in pin_entries:
        ref = _base_physical_designator(ref_raw)
        pin = str(pin_raw or "").strip()
        if not ref or not pin:
            continue
        ep = (ref, pin)
        parent.setdefault(ep, ep)

        net_clean = str(net_raw or "").strip()
        if net_clean and net_clean.upper() not in {"NC", "UNCONNECTED", "NO_CONNECT"}:
            prev = net_anchor.get(net_clean)
            if prev is None:
                net_anchor[net_clean] = ep
            else:
                _union(prev, ep)

        if island is not None:
            prev_i = island_anchor.get(island)
            if prev_i is None:
                island_anchor[island] = ep
            else:
                _union(prev_i, ep)

    groups: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for ep in parent:
        groups.setdefault(_find(ep), []).append(ep)

    classes: list[list[tuple[str, str]]] = []
    for members in groups.values():
        if len(members) >= 2:
            members.sort(key=lambda it: (it[0], _pin_natural_sort_key(it[1])))
            classes.append(members)
    classes.sort(key=lambda cls: (cls[0][0], _pin_natural_sort_key(cls[0][1]), len(cls)))
    return classes


def _compute_topology_hash(
    parts_bom: dict[str, dict[str, Any]],
    pin_classes: list[list[tuple[str, str]]],
    assembly_variants: dict[str, Any],
) -> str:
    payload = {
        "parts_bom": parts_bom,
        "pin_net_equivalence_classes": [[[r, p] for r, p in cls] for cls in pin_classes],
        "assembly_variants": assembly_variants,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _normalize_assembly_variants(
    parts_bom: dict[str, dict[str, Any]],
    raw_variants: Any = None,
) -> dict[str, Any]:
    populated = sorted(ref for ref, row in parts_bom.items() if not row.get("dnp"))
    dnp = sorted(ref for ref, row in parts_bom.items() if row.get("dnp"))
    out: dict[str, Any] = {
        "default": {"populated": populated, "dnp": dnp},
    }
    if isinstance(raw_variants, dict):
        for vname, vcfg in sorted(raw_variants.items()):
            vn = str(vname).strip()
            if not vn or vn == "default":
                continue
            if isinstance(vcfg, dict):
                v_dnp = sorted({str(x).strip() for x in (vcfg.get("dnp") or []) if str(x).strip()})
                v_pop = sorted(
                    {str(x).strip() for x in (vcfg.get("populated") or []) if str(x).strip()}
                    or (set(parts_bom.keys()) - set(v_dnp))
                )
                out[vn] = {"populated": v_pop, "dnp": v_dnp}
    return out


def extract_canonical_circuit_topology(
    spec_or_project_dir: dict[str, Any] | str | Path,
) -> CircuitTopology:
    """Extract canonical `(parts_bom, pin_net_equivalence_classes, assembly_variants)` from a spec or `.eprj3` project.

    Completely ignores page numbers, paper size (A4/A3), symbol coordinates/rotations, wire geometry,
    block ordering, and render presets. When given an `.eprj3` project directory, reads the real generated
    schematic/DEVICE/netlist documents directly rather than trusting cached spec JSON.
    """
    if isinstance(spec_or_project_dir, (str, Path)):
        path_obj = Path(spec_or_project_dir)
        if path_obj.is_file() and path_obj.suffix.lower() == ".json":
            spec_loaded = json.loads(path_obj.read_text(encoding="utf-8"))
            if not isinstance(spec_loaded, dict):
                raise ValueError(f"Expected JSON object in spec file: {path_obj}")
            return extract_canonical_circuit_topology(spec_loaded)
        if not path_obj.is_dir():
            raise FileNotFoundError(f"Project directory or spec file not found: {path_obj}")

        docs = load_project_docs(path_obj)
        from .tapeout_signoff import _extract_pure_schematic_enet

        enet = _extract_pure_schematic_enet(docs)
        if not (enet and enet.get("components")):
            enet = extract_enet_from_project(path_obj)

        # Build DEVICE attribute lookup directly from `.eprj3` DEVICE + SCH_PAGE docs so real footprints/BOM
        # attributes are read back faithfully without synthetic `FP_<ref>_...` pollution.
        dev_attrs_by_uuid: dict[str, dict[str, str]] = {}
        for d in docs:
            if d.doc_type == "DEVICE":
                meta_rec = d.records.get("META")
                if meta_rec and isinstance(meta_rec[2], dict):
                    attrs = meta_rec[2].get("attributes") or {}
                    if isinstance(attrs, dict):
                        dev_attrs_by_uuid[d.uuid] = {str(k): str(v) for k, v in attrs.items()}

        dev_attrs_by_des: dict[str, dict[str, str]] = {}
        for d in docs:
            if d.doc_type != "SCH_PAGE":
                continue
            comp_dev: dict[str, str] = {}
            comp_des: dict[str, str] = {}
            for rid, (_ln, rt, body) in d.records.items():
                if rt == "COMPONENT":
                    du = body.get("deviceUuid") or body.get("device")
                    if du:
                        comp_dev[str(rid)] = str(du)
                elif rt == "ATTR" and body.get("key") == "Device" and body.get("parentId") and body.get("value"):
                    comp_dev[str(body["parentId"])] = str(body["value"])
                elif rt == "ATTR" and body.get("key") == "Designator" and body.get("parentId"):
                    val = str(body.get("value") or "").strip()
                    if val:
                        comp_des[str(body["parentId"])] = val
            for cid, des_raw in comp_des.items():
                base_des = _base_physical_designator(des_raw)
                duuid = comp_dev.get(cid, "")
                if base_des and duuid in dev_attrs_by_uuid and base_des not in dev_attrs_by_des:
                    dev_attrs_by_des[base_des] = dev_attrs_by_uuid[duuid]

        parts_bom: dict[str, dict[str, Any]] = {}
        pin_entries: list[tuple[str, str, str, tuple[Any, ...] | None]] = []

        for _cid, comp in sorted((enet.get("components") or {}).items()):
            props = comp.get("props") or {}
            raw_des = str(props.get("Designator") or "").strip()
            base_des = _base_physical_designator(raw_des)
            if not base_des:
                continue
            dattrs = dev_attrs_by_des.get(base_des) or {}
            pref_m = re.match(r"^([A-Za-z]+)", base_des)
            ref_prefix = pref_m.group(1).upper() if pref_m else ""
            mpn = str(props.get("Manufacturer Part") or dattrs.get("Manufacturer Part") or props.get("Value") or "").strip()
            lcsc = str(props.get("Supplier Part") or dattrs.get("Supplier Part") or "").strip().upper()
            val = str(props.get("Value") or dattrs.get("Value") or mpn).strip()
            fp = _canonical_footprint_label(
                dattrs.get("FootprintName") or props.get("FootprintName") or "",
                supplier_fp=str(dattrs.get("Supplier Footprint") or ""),
            )
            add_bom_raw = str(props.get("Add into BOM") or dattrs.get("Add into BOM") or "yes").strip().lower()
            dnp = add_bom_raw not in {"yes", "true", "1", ""}

            if base_des not in parts_bom:
                parts_bom[base_des] = {
                    "designator": base_des,
                    "ref_prefix": ref_prefix,
                    "mpn": mpn,
                    "lcsc": lcsc,
                    "value": val,
                    "footprint": fp,
                    "dnp": dnp,
                }

            for pno, pinfo in (comp.get("pinInfoMap") or {}).items():
                if not isinstance(pinfo, dict):
                    continue
                net_s = str(pinfo.get("net") or "").strip()
                w_isl = pinfo.get("wire_island")
                isl_key = tuple(w_isl) if isinstance(w_isl, (tuple, list)) and len(w_isl) >= 2 else None
                pin_entries.append((base_des, str(pno), net_s, isl_key))

        parts_bom = dict(sorted(parts_bom.items()))
        pin_classes = _compute_pin_equivalence_classes(pin_entries)

        # Read optional named assembly variants (non-default) only if explicitly declared on disk
        raw_variants = None
        board_name = path_obj.name
        spec_file = path_obj / SPEC_FILENAME
        if spec_file.is_file():
            try:
                disk_spec = json.loads(spec_file.read_text(encoding="utf-8"))
                if isinstance(disk_spec, dict):
                    board_name = str(disk_spec.get("board_name") or board_name)
                    raw_variants = disk_spec.get("assembly_variants")
            except (OSError, ValueError):
                pass

        assembly_variants = _normalize_assembly_variants(parts_bom, raw_variants)
        topo_hash = _compute_topology_hash(parts_bom, pin_classes, assembly_variants)
        return CircuitTopology(
            board_name=board_name,
            parts_bom=parts_bom,
            pin_net_equivalence_classes=pin_classes,
            assembly_variants=assembly_variants,
            topology_hash=topo_hash,
            source_kind="eprj3",
        )

    if not isinstance(spec_or_project_dir, dict):
        raise TypeError(f"Expected spec dict or project path, got {type(spec_or_project_dir).__name__}")

    spec = copy.deepcopy(spec_or_project_dir)
    _sheet_names, _norm_blocks, norm_parts = _normalize_spec_to_flat_parts_and_blocks(spec)

    if bool(spec.get("prune_single_pin_nets", False)):
        net_counts: dict[str, int] = {}
        for pt in norm_parts:
            for net in (pt.get("pins") or {}).values():
                if net and str(net).upper() != "NC":
                    net_counts[str(net)] = net_counts.get(str(net), 0) + 1
        for pt in norm_parts:
            for pno, net in list((pt.get("pins") or {}).items()):
                ns = str(net or "")
                if ns and ns.upper() != "NC" and net_counts.get(ns, 0) < 2 and not _is_power_up_net(ns) and not _is_gnd_down_net(ns):
                    pt["pins"][pno] = "NC"

    resolved_layers, _resolved_stackup = _resolve_board_layers_and_stackup(spec)
    default_passive_pkg = str(
        spec.get("passive_package")
        or ("0402" if resolved_layers >= 6 else "0603")
    ).strip().upper()

    parts_bom = {}
    pin_entries = []
    for pt in norm_parts:
        had_explicit_fp = bool(pt.get("footprint"))
        pref_pkg_opt = (
            default_passive_pkg
            if (
                not had_explicit_fp
                and pt.get("ref_prefix") in {"R", "C"}
                and len(pt.get("pins") or {}) == 2
                and default_passive_pkg in {"0402", "0603", "0805"}
            )
            else None
        )
        pt_std, _ = standardize_part_spec(pt, preferred_package=pref_pkg_opt)
        if not pt_std.get("footprint") and pref_pkg_opt:
            pt_std["footprint"] = pref_pkg_opt

        base_des = _base_physical_designator(str(pt_std.get("id") or ""))
        if not base_des:
            continue
        ver_meta = find_verified_device_pinout(
            str(pt_std.get("lcsc") or pt_std.get("mpn") or ""),
            include_hydrated=False,
        ) or {}
        mpn = str(pt_std.get("mpn") or pt_std.get("value") or base_des).strip()
        lcsc = str(pt_std.get("lcsc") or "").strip().upper()
        val = str(pt_std.get("value") or mpn).strip()
        fp = _canonical_footprint_label(
            pt_std.get("footprint") or ver_meta.get("footprintName") or "",
            supplier_fp=str(pt_std.get("supplier_footprint") or ver_meta.get("supplierFootprint") or ""),
        )
        dnp = bool(pt_std.get("dnp", False))
        parts_bom[base_des] = {
            "designator": base_des,
            "ref_prefix": str(pt_std.get("ref_prefix") or "").upper(),
            "mpn": mpn,
            "lcsc": lcsc,
            "value": val,
            "footprint": fp,
            "dnp": dnp,
        }
        for pno, net in (pt_std.get("pins") or {}).items():
            pin_entries.append((base_des, str(pno), str(net or "").strip(), None))

    parts_bom = dict(sorted(parts_bom.items()))
    pin_classes = _compute_pin_equivalence_classes(pin_entries)
    assembly_variants = _normalize_assembly_variants(parts_bom, spec.get("assembly_variants"))
    topo_hash = _compute_topology_hash(parts_bom, pin_classes, assembly_variants)
    return CircuitTopology(
        board_name=str(spec.get("board_name") or "SchematicSpec"),
        parts_bom=parts_bom,
        pin_net_equivalence_classes=pin_classes,
        assembly_variants=assembly_variants,
        topology_hash=topo_hash,
        source_kind="spec",
    )


def verify_schematic_layout_invariance(
    project_a: dict[str, Any] | str | Path,
    project_b: dict[str, Any] | str | Path,
) -> dict[str, Any]:
    """Verify 100% BOM and physical per-pin netlist equivalence across schematic layout changes.

    Compares:
      1. Every BOM item per designator (`mpn`, `lcsc`, `value`, `footprint`, `dnp`);
      2. Physical `(designator, pin)` electrical connectivity equivalence classes (ignoring auto-net
         names, coordinates, sheet numbers, paper size, and wire geometry);
      3. Assembly variants (`populated` / `dnp` sets).
    """
    topo_a = extract_canonical_circuit_topology(project_a)
    topo_b = extract_canonical_circuit_topology(project_b)

    bom_a, bom_b = topo_a.parts_bom, topo_b.parts_bom
    refs_a, refs_b = set(bom_a.keys()), set(bom_b.keys())
    missing_parts = sorted(refs_a - refs_b)
    extra_parts = sorted(refs_b - refs_a)

    bom_fields = ("mpn", "lcsc", "value", "footprint", "dnp")
    modified_parts: list[dict[str, Any]] = []
    for ref in sorted(refs_a & refs_b):
        field_diffs: dict[str, dict[str, Any]] = {}
        for fld in bom_fields:
            va, vb = bom_a[ref].get(fld), bom_b[ref].get(fld)
            if va != vb:
                field_diffs[fld] = {"a": va, "b": vb}
        if field_diffs:
            modified_parts.append({"designator": ref, "diffs": field_diffs})

    bom_identical = not (missing_parts or extra_parts or modified_parts)

    # Compare physical (designator, pin) connectivity equivalence classes
    set_a = {tuple(cls) for cls in topo_a.pin_net_equivalence_classes}
    set_b = {tuple(cls) for cls in topo_b.pin_net_equivalence_classes}
    missing_classes = [
        [[r, p] for r, p in cls]
        for cls in sorted(set_a - set_b)
    ]
    extra_classes = [
        [[r, p] for r, p in cls]
        for cls in sorted(set_b - set_a)
    ]

    pin_map_a: dict[tuple[str, str], tuple[tuple[str, str], ...]] = {
        ep: cls for cls in set_a for ep in cls
    }
    pin_map_b: dict[tuple[str, str], tuple[tuple[str, str], ...]] = {
        ep: cls for cls in set_b for ep in cls
    }
    changed_pins: list[dict[str, Any]] = []
    for ep in sorted(set(pin_map_a.keys()) | set(pin_map_b.keys())):
        ca = pin_map_a.get(ep)
        cb = pin_map_b.get(ep)
        if ca != cb:
            changed_pins.append(
                {
                    "pin": f"{ep[0]}.{ep[1]}",
                    "class_a": [[r, p] for r, p in ca] if ca else [],
                    "class_b": [[r, p] for r, p in cb] if cb else [],
                }
            )
    pin_net_identical = (set_a == set_b)

    variant_diffs: list[dict[str, Any]] = []
    all_vkeys = sorted(set(topo_a.assembly_variants.keys()) | set(topo_b.assembly_variants.keys()))
    for vk in all_vkeys:
        va = topo_a.assembly_variants.get(vk)
        vb = topo_b.assembly_variants.get(vk)
        if va != vb:
            variant_diffs.append({"variant": vk, "a": va, "b": vb})
    assembly_variants_identical = len(variant_diffs) == 0

    errors: list[str] = []
    if missing_parts:
        errors.append(f"BOM missing {len(missing_parts)} part(s): {missing_parts[:10]}")
    if extra_parts:
        errors.append(f"BOM has {len(extra_parts)} unexpected extra part(s): {extra_parts[:10]}")
    for mp in modified_parts[:10]:
        errors.append(f"BOM mismatch on {mp['designator']}: {mp['diffs']}")
    if missing_classes or extra_classes:
        errors.append(
            f"Pin-net connectivity drift: {len(missing_classes)} class(es) lost, "
            f"{len(extra_classes)} class(es) added, {len(changed_pins)} physical pin(s) affected"
        )
    if variant_diffs:
        errors.append(f"Assembly variant mismatch on {[d['variant'] for d in variant_diffs]}")

    passed = bool(bom_identical and pin_net_identical and assembly_variants_identical)
    return {
        "passed": passed,
        "ok": passed,
        "bom_identical": bom_identical,
        "pin_net_identical": pin_net_identical,
        "assembly_variants_identical": assembly_variants_identical,
        "topology_hash_a": topo_a.topology_hash,
        "topology_hash_b": topo_b.topology_hash,
        "part_count_a": len(bom_a),
        "part_count_b": len(bom_b),
        "net_class_count_a": len(set_a),
        "net_class_count_b": len(set_b),
        "bom_diffs": {
            "missing_parts": missing_parts,
            "extra_parts": extra_parts,
            "modified_parts": modified_parts,
        },
        "pin_net_diffs": {
            "missing_classes": missing_classes,
            "extra_classes": extra_classes,
            "changed_pins": changed_pins,
        },
        "assembly_variant_diffs": variant_diffs,
        "errors": errors,
    }


def relayout_schematic_spec(
    spec: dict[str, Any] | str | Path,
    *,
    paper: str | None = None,
    sheet_plan: dict[str, Any] | list[dict[str, Any]] | None = None,
    local_block_order: dict[int | str, list[str]] | list[str] | None = None,
    symbol_rotations: dict[str, int] | None = None,
    preset: str | None = None,
    sheets: list[str] | None = None,
    out_dir: Path | str | None = None,
    reference_project_dir: Path | str | None = None,
    verify_invariance: bool = True,
    use_client_lib: bool = False,
    auto_hydrate: bool = False,
) -> dict[str, Any]:
    """Re-layout a schematic spec (paper, pagination, block order, local symbol rotations) with 0 topology drift.

    Freezes canonical expanded parts, designators, BOM attributes, and pin connections first so changing
    A4 <-> A3, merging/splitting sheets, reordering blocks, or rotating symbols NEVER alters electrical
    connectivity or BOM. When `out_dir` is given, triggers local schematic rebuild and verifies real
    `.eprj3` readback invariance via `verify_schematic_layout_invariance`.
    """
    if isinstance(spec, (str, Path)):
        src_path = Path(spec)
        if src_path.is_dir():
            orig_spec = _reconstruct_spec_from_eprj3(src_path)
            if reference_project_dir is None:
                reference_project_dir = src_path
        else:
            orig_spec = json.loads(src_path.read_text(encoding="utf-8"))
    elif isinstance(spec, dict):
        orig_spec = copy.deepcopy(spec)
    else:
        raise TypeError(f"Expected spec dict or project path, got {type(spec).__name__}")

    # Step 1: Freeze canonical circuit topology (expanded flat parts + blocks with immutable designators & pins)
    flat_sheets, flat_blocks, flat_parts = _normalize_spec_to_flat_parts_and_blocks(orig_spec)
    new_spec: dict[str, Any] = {
        "schema": str(orig_spec.get("schema") or "agent-eda-flow/sch-spec/v1"),
        "board_name": str(orig_spec.get("board_name") or "RelayoutBoard"),
        "sheets": list(flat_sheets),
        "blocks": copy.deepcopy(flat_blocks),
        "parts": copy.deepcopy(flat_parts),
    }
    for carry_key in (
        "board",
        "preset",
        "frame",
        "circuit_revision",
        "include_reference_parts",
        "passive_package",
        "prune_single_pin_nets",
        "schematic_only",
        "use_client_lib",
        "auto_decompose",
        "auto_multi_unit",
        "quality",
        "schematic_units",
        "schematic_direct_links",
        "schematic_pin_sides",
        "schematic_rotations",
        "pcb_layers",
        "stackup",
        "preserve_pin_order",
        "preserve_block_order",
        "sheet_papers",
        "power_nets",
        "diff_pairs",
        "rf_nets",
        "custom_widths",
        "assembly_variants",
    ):
        if carry_key in orig_spec:
            new_spec[carry_key] = copy.deepcopy(orig_spec[carry_key])

    frame_cfg = dict(new_spec.get("frame") or {}) if isinstance(new_spec.get("frame"), dict) else {}

    # Step 2: Apply paper / preset switch (A4 <-> A3 <-> A4-A3) cleanly without stale frame overrides
    known_presets = {
        "carbon-a4",
        "carbon-a3",
        "a4-compact",
        "a4-dashed",
        "a4-solid",
        "a4",
        "compact",
        "carbon",
        "carbon-auto",
        "carbon-a4-a3",
    }
    valid_papers = {"A4", "A3", "A2", "A1", "A4-A3"}

    def _apply_preset_tag(tag: str) -> None:
        tl = tag.strip().lower()
        new_spec["preset"] = tl
        frame_cfg["cleanSchematic"] = True
        frame_cfg["zoneStyle"] = "carbon"
        frame_cfg["autoPack"] = True
        if tl == "carbon-a3":
            frame_cfg["paper"] = "A3"
            frame_cfg["tightGrid"] = False
            frame_cfg["zoneStroke"] = "SHORT_DASH"
        elif tl == "a4-solid":
            frame_cfg["paper"] = "A4-A3"
            frame_cfg["tightGrid"] = True
            frame_cfg["zoneStroke"] = "SOLID"
        elif tl in {"carbon-a4", "a4-compact", "a4-dashed", "a4", "compact"}:
            frame_cfg["paper"] = "A4-A3"
            frame_cfg["tightGrid"] = True
            frame_cfg["zoneStroke"] = "SHORT_DASH"
        else:
            frame_cfg["paper"] = "A4-A3"
            frame_cfg["tightGrid"] = False
            frame_cfg["zoneStroke"] = "SHORT_DASH"

    if preset is not None:
        _apply_preset_tag(preset)

    if paper is not None:
        p_raw = str(paper).strip()
        if p_raw.lower() in known_presets:
            _apply_preset_tag(p_raw)
        elif p_raw.upper() in valid_papers:
            pu = p_raw.upper()
            frame_cfg["paper"] = pu
            frame_cfg["autoPack"] = True
            frame_cfg.setdefault("cleanSchematic", True)
            frame_cfg.setdefault("zoneStyle", "carbon")
            if pu == "A3":
                new_spec["preset"] = "carbon-a3"
                frame_cfg["tightGrid"] = False
            elif pu in {"A4", "A4-A3"}:
                new_spec["preset"] = "carbon-a4"
                frame_cfg["tightGrid"] = True
        else:
            raise ValueError(
                f"Unsupported paper/preset '{paper}'. Expected one of {sorted(valid_papers | known_presets)}"
            )

    # Step 3: Apply sheet_plan (merge sheets, split sheets, reassign blocks/parts, rename sheets)
    cur_sheets: list[str] = list(new_spec["sheets"])
    cur_blocks: list[dict[str, Any]] = list(new_spec["blocks"])
    parts_by_id: dict[str, dict[str, Any]] = {str(p["id"]): p for p in new_spec["parts"]}

    def _resolve_sheet_index(target: int | str) -> int:
        if isinstance(target, int) and target >= 1:
            while len(cur_sheets) < target:
                cur_sheets.append(f"{len(cur_sheets) + 1:02d}_原理图第{len(cur_sheets) + 1}页")
            return target
        ts = str(target).strip()
        if ts.isdigit() and int(ts) >= 1:
            return _resolve_sheet_index(int(ts))
        if ts in cur_sheets:
            return cur_sheets.index(ts) + 1
        cur_sheets.append(ts)
        return len(cur_sheets)

    if sheets is not None:
        cur_sheets = [str(s).strip() or f"{i:02d}_原理图第{i}页" for i, s in enumerate(sheets, 1)]

    if sheet_plan is not None:
        if isinstance(sheet_plan, list):
            # Format: [{"title": "01_总页", "blocks": [...], "parts": [...], "source_sheets": [1, 2]}]
            planned_titles: list[str] = []
            assigned_blocks: set[int] = set()
            assigned_part_sheet: dict[str, int] = {}
            for s_idx, entry in enumerate(sheet_plan, 1):
                if not isinstance(entry, dict):
                    raise ValueError("sheet_plan list entries must be objects")
                stitle = str(entry.get("title") or entry.get("name") or f"{s_idx:02d}_原理图第{s_idx}页").strip()
                planned_titles.append(stitle)
                want_blocks = {str(x).strip() for x in (entry.get("blocks") or [])}
                want_parts = {str(x).strip() for x in (entry.get("parts") or [])}
                want_src_sheets = {int(x) for x in (entry.get("source_sheets") or entry.get("sheets") or [])}
                for b_i, blk in enumerate(cur_blocks):
                    b_title = str(blk.get("title") or "").strip()
                    b_parts = {str(pid) for pid in (blk.get("parts") or [])}
                    if (
                        b_title in want_blocks
                        or (want_parts and bool(b_parts & want_parts))
                        or (int(blk.get("sheet", 1)) in want_src_sheets)
                    ):
                        blk["sheet"] = s_idx
                        assigned_blocks.add(b_i)
                        for pid in blk.get("parts") or []:
                            assigned_part_sheet[str(pid)] = s_idx
                for pid in want_parts:
                    assigned_part_sheet[pid] = s_idx
            # Preserve any unassigned blocks on a valid sheet so zero parts are ever dropped
            for b_i, blk in enumerate(cur_blocks):
                if b_i not in assigned_blocks:
                    old_s = int(blk.get("sheet", 1))
                    clamped_s = min(max(1, old_s), max(1, len(planned_titles)))
                    blk["sheet"] = clamped_s
                    for pid in blk.get("parts") or []:
                        assigned_part_sheet.setdefault(str(pid), clamped_s)
            cur_sheets = planned_titles or cur_sheets
            for pid, p_obj in parts_by_id.items():
                if pid in assigned_part_sheet:
                    p_obj["sheet"] = assigned_part_sheet[pid]
        elif isinstance(sheet_plan, dict):
            structured_keys = {
                "sheets",
                "block_sheets",
                "part_sheets",
                "merge_sheets",
                "merge_all",
                "sheet_groups",
                "sheet_papers",
                "title",
            }
            if set(sheet_plan.keys()) & structured_keys:
                if isinstance(sheet_plan.get("sheets"), list) and sheet_plan["sheets"]:
                    cur_sheets = [
                        str(s).strip() or f"{i:02d}_原理图第{i}页"
                        for i, s in enumerate(sheet_plan["sheets"], 1)
                    ]
                if sheet_plan.get("merge_all"):
                    merged_title = str(sheet_plan.get("title") or (cur_sheets[0] if cur_sheets else "01_完整原理图")).strip()
                    cur_sheets = [merged_title]
                    for blk in cur_blocks:
                        blk["sheet"] = 1
                    for p_obj in parts_by_id.values():
                        p_obj["sheet"] = 1
                if isinstance(sheet_plan.get("merge_sheets"), list):
                    # Merge groups of 1-based source sheet indices onto new contiguous 1-based sheets
                    src_to_dst: dict[int, int] = {}
                    new_titles: list[str] = []
                    used_src: set[int] = set()
                    for grp in sheet_plan["merge_sheets"]:
                        g_list = [int(x) for x in grp] if isinstance(grp, (list, tuple)) else [int(grp)]
                        if not g_list:
                            continue
                        dst_no = len(new_titles) + 1
                        first_s = g_list[0]
                        title_g = cur_sheets[first_s - 1] if 1 <= first_s <= len(cur_sheets) else f"{dst_no:02d}_合并页{dst_no}"
                        new_titles.append(title_g)
                        for s_old in g_list:
                            src_to_dst[s_old] = dst_no
                            used_src.add(s_old)
                    for s_old in range(1, len(cur_sheets) + 1):
                        if s_old not in used_src:
                            dst_no = len(new_titles) + 1
                            new_titles.append(cur_sheets[s_old - 1])
                            src_to_dst[s_old] = dst_no
                    for blk in cur_blocks:
                        blk["sheet"] = src_to_dst.get(int(blk.get("sheet", 1)), 1)
                    for p_obj in parts_by_id.values():
                        p_obj["sheet"] = src_to_dst.get(int(p_obj.get("sheet", 1)), 1)
                    if not (isinstance(sheet_plan.get("sheets"), list) and sheet_plan["sheets"]):
                        cur_sheets = new_titles
                if isinstance(sheet_plan.get("block_sheets"), dict):
                    for b_key, target_s in sheet_plan["block_sheets"].items():
                        dst_s = _resolve_sheet_index(target_s)
                        for blk in cur_blocks:
                            if str(blk.get("title") or "").strip() == str(b_key).strip():
                                blk["sheet"] = dst_s
                                for pid in blk.get("parts") or []:
                                    if str(pid) in parts_by_id:
                                        parts_by_id[str(pid)]["sheet"] = dst_s
                if isinstance(sheet_plan.get("part_sheets"), dict):
                    part_moves: dict[str, int] = {
                        str(pk).strip(): _resolve_sheet_index(tv)
                        for pk, tv in sheet_plan["part_sheets"].items()
                    }
                    for pid, dst_s in part_moves.items():
                        if pid in parts_by_id:
                            parts_by_id[pid]["sheet"] = dst_s
                    # Keep blocks consistent if all parts of a block moved to the same sheet
                    for blk in cur_blocks:
                        b_pids = [str(x) for x in (blk.get("parts") or [])]
                        moved_sheets = {part_moves[p] for p in b_pids if p in part_moves}
                        if len(moved_sheets) == 1 and all(p in part_moves for p in b_pids):
                            blk["sheet"] = next(iter(moved_sheets))
                if isinstance(sheet_plan.get("sheet_groups"), list):
                    frame_cfg["sheetGroups"] = copy.deepcopy(sheet_plan["sheet_groups"])
                if isinstance(sheet_plan.get("sheet_papers"), dict):
                    frame_cfg["sheetPapers"] = copy.deepcopy(sheet_plan["sheet_papers"])
            else:
                # Flat mapping `{block_title_or_part_id: target_sheet}`
                for key_m, target_s in sheet_plan.items():
                    dst_s = _resolve_sheet_index(target_s)
                    matched_blk = False
                    for blk in cur_blocks:
                        if str(blk.get("title") or "").strip() == str(key_m).strip():
                            blk["sheet"] = dst_s
                            matched_blk = True
                            for pid in blk.get("parts") or []:
                                if str(pid) in parts_by_id:
                                    parts_by_id[str(pid)]["sheet"] = dst_s
                    if not matched_blk and str(key_m).strip() in parts_by_id:
                        parts_by_id[str(key_m).strip()]["sheet"] = dst_s
        else:
            raise ValueError("sheet_plan must be a dict or list of sheet objects")

    # Sync any `schematic_units` sheet references with updated part sheets
    if isinstance(new_spec.get("schematic_units"), dict):
        for u_ref, u_rows in new_spec["schematic_units"].items():
            if str(u_ref) in parts_by_id and isinstance(u_rows, list):
                new_u_sheet = int(parts_by_id[str(u_ref)].get("sheet", 1))
                for u_row in u_rows:
                    if isinstance(u_row, dict) and "sheet" in u_row:
                        u_row["sheet"] = new_u_sheet

    # Ensure `cur_sheets` covers every referenced block/part sheet index
    max_s_idx = max([int(b.get("sheet", 1)) for b in cur_blocks] + [1])
    while len(cur_sheets) < max_s_idx:
        cur_sheets.append(f"{len(cur_sheets) + 1:02d}_原理图第{len(cur_sheets) + 1}页")
    # Compact sheet list down to active max sheet only when sheet_plan explicitly shrank sheet count
    if sheet_plan is not None and len(cur_sheets) > max_s_idx:
        cur_sheets = cur_sheets[:max_s_idx]
    new_spec["sheets"] = cur_sheets

    # Step 4: Apply local_block_order (global list or per-sheet dict) and enable preserveBlockOrder
    if local_block_order is not None:
        if isinstance(local_block_order, list):
            rank_map = {str(t).strip(): idx for idx, t in enumerate(local_block_order)}
            cur_blocks = [
                blk
                for _i, blk in sorted(
                    enumerate(cur_blocks),
                    key=lambda it: (
                        int(it[1].get("sheet", 1)),
                        rank_map.get(str(it[1].get("title") or "").strip(), len(rank_map) + it[0]),
                        it[0],
                    ),
                )
            ]
        elif isinstance(local_block_order, dict):
            per_sheet_ranks: dict[int, dict[str, int]] = {}
            for sk, order_list in local_block_order.items():
                if isinstance(sk, int):
                    s_no_k = sk
                elif str(sk).strip().isdigit():
                    s_no_k = int(str(sk).strip())
                elif str(sk).strip() in cur_sheets:
                    s_no_k = cur_sheets.index(str(sk).strip()) + 1
                else:
                    continue
                per_sheet_ranks[s_no_k] = {str(t).strip(): idx for idx, t in enumerate(order_list or [])}
            cur_blocks = [
                blk
                for _i, blk in sorted(
                    enumerate(cur_blocks),
                    key=lambda it: (
                        int(it[1].get("sheet", 1)),
                        per_sheet_ranks.get(int(it[1].get("sheet", 1)), {}).get(
                            str(it[1].get("title") or "").strip(),
                            10000 + it[0],
                        ),
                        it[0],
                    ),
                )
            ]
        else:
            raise ValueError("local_block_order must be a list of block titles or dict mapping sheet -> list of titles")
        frame_cfg["preserveBlockOrder"] = True
        new_spec["preserve_block_order"] = True

    new_spec["blocks"] = cur_blocks

    # Step 5: Apply local symbol_rotations cleanly without altering connectivity
    if symbol_rotations is not None:
        if not isinstance(symbol_rotations, dict):
            raise ValueError("symbol_rotations must be a dict mapping designator -> rotation (0/90/180/270)")
        merged_rots = dict(new_spec.get("schematic_rotations") or {})
        valid_part_ids = set(parts_by_id.keys())
        for ref_r, deg_raw in symbol_rotations.items():
            ref_s = str(ref_r).strip()
            base_s = _base_physical_designator(ref_s)
            if base_s not in valid_part_ids:
                raise KeyError(f"symbol_rotations target '{ref_s}' not found in circuit parts")
            deg = int(deg_raw) % 360
            if deg not in (0, 90, 180, 270):
                raise ValueError(f"symbol_rotations['{ref_s}'] must be 0, 90, 180, or 270; got {deg_raw}")
            merged_rots[ref_s] = deg
        new_spec["schematic_rotations"] = merged_rots
        # Clear manual block-level fixed layout on any block containing a rotated part so router re-routes cleanly
        rot_bases = {_base_physical_designator(k) for k in symbol_rotations}
        for blk in new_spec["blocks"]:
            if any(_base_physical_designator(pid) in rot_bases for pid in (blk.get("parts") or [])):
                blk.pop("layout", None)
                blk.pop("local_layout", None)

    if frame_cfg:
        new_spec["frame"] = frame_cfg

    # Step 6: Verify spec-level topology invariance before touching disk
    spec_invariance = verify_schematic_layout_invariance(orig_spec, new_spec)
    if verify_invariance and not spec_invariance["passed"]:
        raise RuntimeError(f"Relayout violated circuit topology invariance: {spec_invariance['errors']}")

    render_layout = SchematicRenderLayout.from_spec(new_spec)
    build_res: dict[str, Any] | None = None
    final_invariance = spec_invariance

    if out_dir is not None:
        out_path = Path(out_dir)
        build_res = build_schematic_from_spec(
            new_spec,
            out_path,
            use_client_lib=use_client_lib,
            auto_hydrate=auto_hydrate,
        )
        baseline_ref = reference_project_dir if reference_project_dir is not None else orig_spec
        final_invariance = verify_schematic_layout_invariance(baseline_ref, out_path)
        if verify_invariance and not final_invariance["passed"]:
            return {
                "ok": False,
                "spec": new_spec,
                "render_layout": render_layout.to_dict(),
                "build_result": build_res,
                "invariance": final_invariance,
                "spec_invariance": spec_invariance,
            }

    return {
        "ok": bool(final_invariance["passed"] and (build_res is None or build_res.get("ok"))),
        "spec": new_spec,
        "render_layout": render_layout.to_dict(),
        "build_result": build_res,
        "invariance": final_invariance,
        "spec_invariance": spec_invariance,
    }
