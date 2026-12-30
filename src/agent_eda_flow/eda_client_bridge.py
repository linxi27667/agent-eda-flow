"""Unified Bridge to EasyEDA Pro Desktop Client (`V4.1.94+` via `eda.js`) & Verified `SYS_LIB` Pinout Catalog (`v1.1.0`).

Empowers AI Agents (Claude / Gemini / GPT / DeepSeek / Qwen / etc. via stdio MCP or CLI) to:
  1. Search verified JLCPCB/LCSC & EasyEDA Pro `SYS_LIB` (`0819f05c4eef4c71ace90d822a990e87`) parts (`lcsc_search_parts`);
  2. Query exact physical pin numbers & pin names (`1..N`, NEVER fabricated sequential `1..K` pins!) for ICs and modules (`lcsc_get_pins`);
  3. Run real EasyEDA Pro Desktop client schematic DRC, authoritative netlist extraction, headless auto-routing/pouring, and high-res schematic/PCB PNG rendering (`run_client_verification`).

Offline / CI Determinism Guarantee:
  - Ships `data/verified_ic_pinouts.json` captured directly from official EasyEDA Pro `SYS_LIB` (`V4.1.126`) + vendor datasheets so standard industrial MCUs, PHYs, memories, isolators, and power ICs resolve in `<2 ms` even on headless Linux CI without a desktop client;
  - Seamlessly delegates to live `eda.js` (`lceda-pro` / `easyeda-pro`) when `live=True` or querying arbitrary parts on a workstation with EasyEDA Pro installed.
"""

from __future__ import annotations

import base64
import csv
import io
import json
import math
import os
import random
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
import zlib
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .eprj3_bridge import run_eprj3_script
from .native_board import run_native_board_action, verify_gerber_archive
from .parts_catalog import search_standard_parts
from .spec_gate import init_task_workspace

_LIVE_JLC_BRIDGE_LOCK = threading.Lock()
_LIVE_JLC_BRIDGE: Callable[[str, dict[str, Any], float], dict[str, Any] | None] | None = None

_PRIVATE_C99_FOOTPRINT_RE = re.compile(r"_C99\d+", re.IGNORECASE)
_IGNORED_MECH_REF_RE = re.compile(r"^(TP|MARK|MH|H|FID|LOGO)\d*$", re.IGNORECASE)
_DESIGNATOR_HEADER_KEYS = frozenset(
    {"designator", "位号", "ref", "refdes", "reference", "component", "元件位号"}
)
_BOM_FITTED_HEADER_KEYS = frozenset(
    {"add into bom", "addintobom", "加入bom", "fitted", "populate", "贴片", "是否贴片"}
)
_BOM_DNP_HEADER_KEYS = frozenset({"dnp", "do not populate", "不贴片"})
_FALSY_ATTR_VALUES = frozenset({"no", "false", "0", "n", "否", "dnp"})
_TRUTHY_ATTR_VALUES = frozenset({"yes", "true", "1", "y", "是", "dnp"})


def set_live_jlc_bridge(
    fn: Callable[[str, dict[str, Any], float], dict[str, Any] | None] | None,
) -> None:
    """Register (or clear) the live EasyEDA Pro companion plugin reverse-RPC bridge."""
    global _LIVE_JLC_BRIDGE
    with _LIVE_JLC_BRIDGE_LOCK:
        _LIVE_JLC_BRIDGE = fn


def get_live_jlc_bridge() -> Callable[[str, dict[str, Any], float], dict[str, Any] | None] | None:
    """Return the currently registered live JLC reverse-RPC callable, if any."""
    with _LIVE_JLC_BRIDGE_LOCK:
        return _LIVE_JLC_BRIDGE


def get_verified_pinouts_path() -> Path:
    return Path(__file__).resolve().parent / "data" / "verified_ic_pinouts.json"


def get_hydrated_pinouts_cache_path(cache_path: Path | None = None) -> Path:
    if cache_path is not None:
        return cache_path.resolve()
    return Path.home() / ".cache" / "agent-eda-flow" / "hydrated_pinouts.json"


def get_syslib_geo_cache_path(geo_cache_path: Path | None = None) -> Path:
    """Return path to `agent-eda-syslib-geo-cache-v1.json` (shared with `cli-lib.js`)."""
    if geo_cache_path is not None:
        return geo_cache_path.resolve()
    return Path(tempfile.gettempdir()) / "agent-eda-syslib-geo-cache-v1.json"


def load_syslib_geo_cache(geo_cache_path: Path | None = None) -> dict[str, Any]:
    p = get_syslib_geo_cache_path(geo_cache_path)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _is_finite_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def _is_valid_symbol_bbox(bbox: Any) -> bool:
    if not isinstance(bbox, dict):
        return False
    for k in ("minX", "minY", "maxX", "maxY"):
        if not _is_finite_number(bbox.get(k)):
            return False
    min_x, min_y = float(bbox["minX"]), float(bbox["minY"])
    max_x, max_y = float(bbox["maxX"]), float(bbox["maxY"])
    return max_x >= min_x and max_y >= min_y and (max_x > min_x or max_y > min_y)


def has_valid_syslib_symbol_geometry(symbol: Any) -> bool:
    """Return True iff `symbol` carries real numeric `bodyBBox`/`fullBBox`, non-empty pins with finite `(x, y)` coords, and valid `uuid` if present."""
    if not isinstance(symbol, dict):
        return False
    if "uuid" in symbol and not str(symbol.get("uuid") or "").strip():
        return False
    if not (_is_valid_symbol_bbox(symbol.get("bodyBBox")) or _is_valid_symbol_bbox(symbol.get("fullBBox"))):
        return False
    pins = symbol.get("pins")
    if not isinstance(pins, list) or len(pins) < 1:
        return False
    for p in pins:
        if not isinstance(p, dict):
            return False
        if "pinNumber" in p and not str(p.get("pinNumber") or "").strip():
            return False
        if "num" in p and not str(p.get("num") or "").strip():
            return False
        if not (_is_finite_number(p.get("x")) and _is_finite_number(p.get("y"))):
            return False
    return True


def _atomic_replace(src: Path, dst: Path, *, max_attempts: int = 6) -> None:
    """Atomically replace `dst` with `src`, retrying transient Windows `WinError 5/32` locks with jittered backoff."""
    attempts = max(1, int(max_attempts))
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt + 1 >= attempts:
                raise
            base = min(0.35, 0.05 * (2**attempt))
            delay = min(0.35, max(0.05, base * random.uniform(0.7, 1.3)))
            time.sleep(delay)
        except OSError as exc:
            if getattr(exc, "winerror", None) in {5, 32} and attempt + 1 < attempts:
                base = min(0.35, 0.05 * (2**attempt))
                delay = min(0.35, max(0.05, base * random.uniform(0.7, 1.3)))
                time.sleep(delay)
            else:
                raise


def _unique_temp_path(dst: Path) -> Path:
    return dst.with_name(
        f".{dst.name}.tmp.{os.getpid()}.{threading.get_ident()}.{random.randint(100000, 999999)}"
    )


def _atomic_write_text(dst: Path, content: str, *, encoding: str = "utf-8", max_attempts: int = 6) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = _unique_temp_path(dst)
    try:
        tmp.write_text(content, encoding=encoding)
        _atomic_replace(tmp, dst, max_attempts=max_attempts)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _atomic_write_bytes(dst: Path, content: bytes, *, max_attempts: int = 6) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = _unique_temp_path(dst)
    try:
        tmp.write_bytes(content)
        _atomic_replace(tmp, dst, max_attempts=max_attempts)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _build_syslib_geo_cache_entry(device: dict[str, Any]) -> dict[str, Any]:
    """Build a `cli-lib.js`-compatible geo-cache record preserving multi-part & catalog metadata."""
    lcsc = str(device.get("lcsc") or device.get("supplierId") or "").strip().upper()
    mpn = str(device.get("mpn") or device.get("name") or lcsc or "IC").strip()
    dev_name = str(device.get("deviceName") or device.get("name") or mpn).strip()
    fp_name = str(device.get("footprintName") or "").strip()
    fp_title = str(device.get("footprint_title") or fp_name).strip()
    raw_sym = device.get("symbol") if isinstance(device.get("symbol"), dict) else {}
    raw_fp = device.get("footprint") if isinstance(device.get("footprint"), dict) else {}

    raw_sym_pins = raw_sym.get("pins") if isinstance(raw_sym.get("pins"), list) else None
    src_pins = raw_sym_pins if raw_sym_pins is not None else (device.get("pins") or [])
    sym_pins_geo: list[dict[str, Any]] = []
    for p in src_pins:
        if not isinstance(p, dict):
            continue
        pnum = p.get("num") if p.get("num") is not None else p.get("pinNumber")
        if pnum is None:
            continue
        p_out: dict[str, Any] = {
            "pinNumber": str(pnum).strip(),
            "pinName": str(p.get("name") or p.get("pinName") or pnum).strip(),
            "side": str(p.get("side") or "left"),
            "direction": str(p.get("type") or p.get("direction") or p.get("electricType") or "Undefined"),
        }
        if _is_finite_number(p.get("x")) and _is_finite_number(p.get("y")):
            p_out["x"] = float(p["x"])
            p_out["y"] = float(p["y"])
        if _is_finite_number(p.get("length")):
            p_out["length"] = float(p["length"])
        if _is_finite_number(p.get("rotation")):
            p_out["rotation"] = float(p["rotation"])
        if p.get("pinId") or p.get("id"):
            p_out["pinId"] = str(p.get("pinId") or p.get("id")).strip()
        if p.get("unit_index") is not None:
            p_out["unit_index"] = int(p["unit_index"])
        if p.get("sub_part_name"):
            p_out["sub_part_name"] = str(p["sub_part_name"])
        sym_pins_geo.append(p_out)

    pads_geo: list[dict[str, Any]] = []
    for pd in device.get("pads") or raw_fp.get("pads") or []:
        if isinstance(pd, dict):
            pads_geo.append(dict(pd))
        elif isinstance(pd, (list, tuple)) and len(pd) >= 5:
            pd_out: dict[str, Any] = {
                "padNumber": str(pd[0]),
                "x": pd[1],
                "y": pd[2],
                "width": pd[3],
                "height": pd[4],
            }
            if len(pd) >= 6:
                pd_out["holeDiameter"] = pd[5]
            pads_geo.append(pd_out)

    sub_parts = list(device.get("sub_parts") or device.get("subParts") or [])
    sym_payload: dict[str, Any] = {"bbox": raw_sym.get("bbox"), "pins": sym_pins_geo}
    if "uuid" in raw_sym:
        sym_payload["uuid"] = str(raw_sym.get("uuid") or "").strip()
    else:
        inferred_sym_uuid = str(
            device.get("symbolUuid")
            or (sub_parts[0].get("symbolUuid") if (sub_parts and isinstance(sub_parts[0], dict)) else "")
            or ""
        ).strip()
        if inferred_sym_uuid:
            sym_payload["uuid"] = inferred_sym_uuid
    if _is_valid_symbol_bbox(raw_sym.get("bodyBBox")):
        sym_payload["bodyBBox"] = dict(raw_sym["bodyBBox"])
    if _is_valid_symbol_bbox(raw_sym.get("fullBBox")):
        sym_payload["fullBBox"] = dict(raw_sym["fullBBox"])

    entry: dict[str, Any] = {
        "key": lcsc or dev_name,
        "name": dev_name,
        "deviceName": dev_name,
        "mpn": mpn,
        "uuid": str(device.get("uuid") or ""),
        "libraryUuid": str(device.get("libraryUuid") or "0819f05c4eef4c71ace90d822a990e87"),
        "designator": str(device.get("designator") or "U"),
        "supplierId": lcsc or None,
        "symbolName": str(device.get("symbolName") or mpn),
        "footprintName": fp_name,
        "footprint_title": fp_title,
        "manufacturer": str(device.get("manufacturer") or ""),
        "description": str(device.get("description") or ""),
        "supplierFootprint": str(device.get("supplierFootprint") or fp_title or fp_name),
        "otherProperty": dict(device.get("otherProperty") or {}),
        "symbol": sym_payload,
        "footprint": {
            "name": fp_name,
            "title": fp_title,
            "bbox": raw_fp.get("bbox") if raw_fp.get("bbox") is not None else device.get("outline"),
            "pads": pads_geo,
        },
    }
    if sub_parts:
        entry["subParts"] = sub_parts
        entry["sub_parts"] = sub_parts
        entry["unit_count"] = len(sub_parts)
    if device.get("warnings"):
        entry["warnings"] = list(device["warnings"])
        entry["warning"] = entry["warnings"][0]
    return entry


def _is_non_empty_device_pin_list(pins: Any) -> bool:
    if not isinstance(pins, list) or len(pins) < 1:
        return False
    for p in pins:
        if not isinstance(p, dict):
            continue
        pnum = p.get("num") if p.get("num") is not None else p.get("pinNumber")
        if pnum is not None and str(pnum).strip():
            return True
    return False


def save_syslib_geo_cache_entry(
    device: dict[str, Any],
    *,
    geo_cache_path: Path | None = None,
) -> Path | None:
    """Atomically write a device record into `agent-eda-syslib-geo-cache-v1.json` iff symbol geometry is complete.

    Refuses to write pinout-only or empty-pin records (missing numeric `bodyBBox`/`fullBBox`, empty `pins`,
    explicitly empty `symbol.uuid`, or missing/non-finite pin `x`/`y`) AND never clobbers an existing richer
    valid geo-cache entry (more verified pins, existing `symbol.uuid` / device `uuid`, or existing pads).
    """
    raw_sym = device.get("symbol") if isinstance(device.get("symbol"), dict) else {}
    if "uuid" in raw_sym and not str(raw_sym.get("uuid") or "").strip():
        return None
    entry = _build_syslib_geo_cache_entry(device)
    if not has_valid_syslib_symbol_geometry(entry.get("symbol")):
        return None
    p = get_syslib_geo_cache_path(geo_cache_path)
    cache = load_syslib_geo_cache(p)
    lcsc_up = str(entry.get("supplierId") or "").upper()
    name_str = str(entry.get("name") or "")
    mpn_str = str(entry.get("mpn") or "")
    keys_to_write = [json.dumps([lcsc_up, name_str, ""], separators=(",", ":"), ensure_ascii=False)]
    if mpn_str and mpn_str != name_str:
        keys_to_write.append(json.dumps([lcsc_up, mpn_str, ""], separators=(",", ":"), ensure_ascii=False))
    for ck in keys_to_write:
        existing = cache.get(ck)
        if isinstance(existing, dict) and has_valid_syslib_symbol_geometry(existing.get("symbol")):
            ex_sym = existing.get("symbol") or {}
            nw_sym = entry.get("symbol") or {}
            ex_pins = ex_sym.get("pins") or []
            nw_pins = nw_sym.get("pins") or []
            if len(nw_pins) < len(ex_pins):
                return None
            ex_sym_uuid = str(ex_sym.get("uuid") or "").strip()
            nw_sym_uuid = str(nw_sym.get("uuid") or "").strip()
            if ex_sym_uuid and not nw_sym_uuid:
                return None
            ex_dev_uuid = str(existing.get("uuid") or "").strip()
            nw_dev_uuid = str(entry.get("uuid") or "").strip()
            if ex_dev_uuid and not nw_dev_uuid:
                return None
            ex_pads = (existing.get("footprint") or {}).get("pads") or []
            nw_pads = (entry.get("footprint") or {}).get("pads") or []
            if len(ex_pads) > 0 and len(nw_pads) == 0 and len(nw_pins) <= len(ex_pins):
                return None
    for ck in keys_to_write:
        cache[ck] = entry
    _atomic_write_text(p, json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    return p


def load_verified_ic_pinouts(pinouts_path: Path | None = None) -> dict[str, Any]:
    p = pinouts_path or get_verified_pinouts_path()
    if not p.is_file():
        return {"devices": []}
    return json.loads(p.read_text(encoding="utf-8"))


def load_hydrated_ic_pinouts(cache_path: Path | None = None) -> dict[str, Any]:
    p = get_hydrated_pinouts_cache_path(cache_path)
    if not p.is_file():
        return {"schemaVersion": "1.2.0", "devices": []}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"schemaVersion": "1.2.0", "devices": []}
    except (OSError, json.JSONDecodeError):
        return {"schemaVersion": "1.2.0", "devices": []}


def save_hydrated_device_pinout(
    device: dict[str, Any],
    *,
    cache_path: Path | None = None,
    geo_cache_path: Path | None = None,
) -> Path:
    """Atomically cache a live-hydrated `SYS_LIB` device pinout in both local caches.

    Refuses to overwrite an existing hydrated device (or persist a broken record) when `device['pins']` is empty.
    """
    p = get_hydrated_pinouts_cache_path(cache_path)
    if not _is_non_empty_device_pin_list(device.get("pins")):
        return p
    p.parent.mkdir(parents=True, exist_ok=True)
    data = load_hydrated_ic_pinouts(p)
    devices = [d for d in (data.get("devices") or []) if isinstance(d, dict)]
    key_lcsc = str(device.get("lcsc") or "").upper()
    key_mpn = str(device.get("mpn") or "").upper()
    devices = [
        d for d in devices
        if not (
            (key_lcsc and str(d.get("lcsc") or "").upper() == key_lcsc)
            or (key_mpn and str(d.get("mpn") or "").upper() == key_mpn)
        )
    ]
    devices.append(device)
    payload = {
        "schemaVersion": "1.2.0",
        "source": "Live-Hydrated EasyEDA Pro SYS_LIB Local Cache",
        "deviceCount": len(devices),
        "devices": devices,
    }
    _atomic_write_text(p, json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if geo_cache_path is not None or cache_path is None:
        save_syslib_geo_cache_entry(device, geo_cache_path=geo_cache_path)
    return p


def _match_device_in_list(ident: str, devices: list[dict[str, Any]]) -> dict[str, Any] | None:
    up = ident.upper()
    # Pass 1: Exact LCSC or exact MPN / alias match
    for dev in devices:
        if str(dev.get("lcsc") or "").upper() == up:
            return dev
        if str(dev.get("mpn") or "").upper() == up:
            return dev
        aliases = [str(a).upper() for a in (dev.get("aliases") or [])]
        if up in aliases:
            return dev

    # Pass 2: Prefix / substring match on MPN or aliases (e.g. "STM32H750VBT6TR" -> "STM32H750VBT6"),
    # rejecting digit-boundary mismatches such as "ESP32-S31" matching "ESP32-S3"!
    def _prefix_boundary_ok(longer: str, shorter: str) -> bool:
        if not longer.startswith(shorter):
            return False
        if len(longer) > len(shorter) and shorter[-1].isdigit() and longer[len(shorter)].isdigit():
            return False
        return True

    for dev in devices:
        mpn_u = str(dev.get("mpn") or "").upper()
        if mpn_u and (_prefix_boundary_ok(up, mpn_u) or _prefix_boundary_ok(mpn_u, up)):
            return dev
        for alias in dev.get("aliases") or []:
            au = str(alias).upper()
            if not au or len(au) < 6:
                continue
            if _prefix_boundary_ok(up, au):
                return dev
            idx_a = up.find(au)
            if idx_a >= 0:
                end_i = idx_a + len(au)
                before_bad = idx_a > 0 and au[0].isalnum() and up[idx_a - 1].isalnum()
                after_bad = end_i < len(up) and au[-1].isdigit() and up[end_i].isdigit()
                if not before_bad and not after_bad:
                    return dev
    return None


def find_verified_device_pinout(
    identifier: str,
    pinouts_path: Path | None = None,
    *,
    include_hydrated: bool = True,
    cache_path: Path | None = None,
) -> dict[str, Any] | None:
    """Lookup an authoritative `SYS_LIB` / Datasheet pinout entry by LCSC `Cxxxx`, exact MPN, or alias."""
    ident = (identifier or "").strip()
    if not ident:
        return None
    devices = load_verified_ic_pinouts(pinouts_path).get("devices") or []
    hit = _match_device_in_list(ident, devices)
    if hit is not None:
        return hit
    if include_hydrated:
        hyd = load_hydrated_ic_pinouts(cache_path).get("devices") or []
        return _match_device_in_list(ident, hyd)
    return None


def _extract_catalog_metadata(raw_device: dict[str, Any], fp: dict[str, Any]) -> dict[str, Any]:
    """Extract verbatim catalog metadata (`Manufacturer`, `Description`, `Supplier Footprint`, `footprint_title`)."""
    other_raw = raw_device.get("otherProperty") if isinstance(raw_device.get("otherProperty"), dict) else {}
    other_prop = {str(k): v for k, v in other_raw.items() if v is not None and str(v).strip() != ""}
    mpn = str(
        raw_device.get("manufacturerPart")
        or other_prop.get("Manufacturer Part")
        or raw_device.get("mpn")
        or raw_device.get("name")
        or raw_device.get("supplierId")
        or raw_device.get("lcsc")
        or ""
    ).strip()
    lcsc = str(
        raw_device.get("supplierId")
        or other_prop.get("Supplier Part")
        or raw_device.get("lcsc")
        or ""
    ).strip().upper()
    manufacturer = str(
        raw_device.get("manufacturer") or other_prop.get("Manufacturer") or ""
    ).strip()
    description = str(
        raw_device.get("description") or other_prop.get("Description") or ""
    ).strip()
    fp_title = str(
        raw_device.get("footprint_title")
        or raw_device.get("footprintTitle")
        or fp.get("title")
        or raw_device.get("footprintName")
        or fp.get("name")
        or ""
    ).strip()
    fp_name = str(
        raw_device.get("footprintName") or fp.get("name") or fp_title or "SMD"
    ).strip()
    supplier_footprint = str(
        raw_device.get("supplierFootprint")
        or raw_device.get("supplier_footprint")
        or other_prop.get("Supplier Footprint")
        or fp_title
        or fp_name
        or ""
    ).strip()
    des_raw = str(
        raw_device.get("designator") or other_prop.get("Designator") or "U"
    ).rstrip("?").strip() or "U"

    if manufacturer and "Manufacturer" not in other_prop:
        other_prop["Manufacturer"] = manufacturer
    if description and "Description" not in other_prop:
        other_prop["Description"] = description
    if supplier_footprint and "Supplier Footprint" not in other_prop:
        other_prop["Supplier Footprint"] = supplier_footprint
    if lcsc and "Supplier Part" not in other_prop:
        other_prop["Supplier Part"] = lcsc
    if mpn and "Manufacturer Part" not in other_prop:
        other_prop["Manufacturer Part"] = mpn

    c99_warnings: list[str] = []
    for candidate in (fp_title, fp_name):
        if candidate and _PRIVATE_C99_FOOTPRINT_RE.search(candidate):
            msg = (
                f"Private/community footprint suffix detected in '{candidate}' "
                "(matches _C99*); verify pad geometry and prefer a standard SYS_LIB part."
            )
            if msg not in c99_warnings:
                c99_warnings.append(msg)

    return {
        "mpn": mpn,
        "lcsc": lcsc,
        "designator": des_raw,
        "manufacturer": manufacturer,
        "description": description,
        "supplierFootprint": supplier_footprint,
        "footprintName": fp_name,
        "footprint_title": fp_title,
        "otherProperty": other_prop,
        "warnings": c99_warnings,
    }


def _normalize_single_pin(
    p: dict[str, Any],
    *,
    unit_index: int | None = None,
    sub_part_name: str | None = None,
) -> dict[str, Any] | None:
    pnum = p.get("pinNumber") if p.get("pinNumber") is not None else p.get("num")
    if pnum is None:
        return None
    pnum_s = str(pnum).strip()
    if not pnum_s:
        return None
    pname = str(p.get("pinName") or p.get("name") or pnum_s).strip()
    pin_out: dict[str, Any] = {
        "num": pnum_s,
        "name": pname,
        "side": p.get("side") or "left",
        "type": p.get("direction") or p.get("electricType") or p.get("type") or "Undefined",
    }
    if _is_finite_number(p.get("x")) and _is_finite_number(p.get("y")):
        pin_out["x"] = float(p["x"])
        pin_out["y"] = float(p["y"])
    if _is_finite_number(p.get("length")):
        pin_out["length"] = float(p["length"])
    if _is_finite_number(p.get("rotation")):
        pin_out["rotation"] = float(p["rotation"])
    if p.get("pinId") or p.get("id"):
        pin_out["pinId"] = str(p.get("pinId") or p.get("id")).strip()
    raw_uidx = unit_index if unit_index is not None else (p.get("unit_index") if p.get("unit_index") is not None else p.get("unitIndex"))
    raw_sp = sub_part_name if sub_part_name else (p.get("sub_part_name") or p.get("subPartName"))
    if raw_uidx is not None:
        try:
            pin_out["unit_index"] = int(raw_uidx)
        except (TypeError, ValueError):
            pass
    if raw_sp:
        pin_out["sub_part_name"] = str(raw_sp).strip()
    return pin_out


def _merge_syslib_multipart_pins(
    raw_device: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Merge pins across all native multi-part `SYS_LIB` symbol units preserving `unit_index`/`sub_part_name`."""
    sym = raw_device.get("symbol") if isinstance(raw_device.get("symbol"), dict) else {}
    warnings_out: list[str] = []
    for w in raw_device.get("warnings") or []:
        ws = str(w or "").strip()
        if ws and ws not in warnings_out:
            warnings_out.append(ws)

    unit_candidates: list[Any] = []
    for src in (
        raw_device.get("subParts"),
        raw_device.get("sub_parts"),
        raw_device.get("symbolUnits"),
        sym.get("subParts"),
        sym.get("sub_parts"),
        sym.get("units"),
    ):
        if isinstance(src, list) and src:
            unit_candidates = src
            break

    units_with_pins: list[dict[str, Any]] = []
    declared_unit_count = 0
    for item in unit_candidates:
        if isinstance(item, dict):
            declared_unit_count += 1
            item_sym = item.get("symbol") if isinstance(item.get("symbol"), dict) else {}
            item_pins = item.get("pins") if isinstance(item.get("pins"), list) else item_sym.get("pins")
            if isinstance(item_pins, list) and item_pins:
                units_with_pins.append(item)
        elif isinstance(item, str) and item.strip():
            declared_unit_count += 1

    sym_uuids = raw_device.get("symbolUuids") or sym.get("symbolUuids") or []
    if isinstance(sym_uuids, list):
        declared_unit_count = max(declared_unit_count, len([u for u in sym_uuids if u]))

    raw_flat_pins = sym.get("pins") if isinstance(sym.get("pins"), list) else (raw_device.get("pins") or [])
    pins_out: list[dict[str, Any]] = []
    seen_pnums: set[str] = set()
    sub_parts_summary: list[dict[str, Any]] = []

    if units_with_pins:
        for enum_idx, u in enumerate(units_with_pins, 1):
            raw_ui = u.get("unit_index") if u.get("unit_index") is not None else u.get("unitIndex")
            try:
                unit_idx = int(raw_ui) if raw_ui is not None and int(raw_ui) >= 1 else enum_idx
            except (TypeError, ValueError):
                unit_idx = enum_idx
            sp_name = str(
                u.get("subPartName")
                or u.get("sub_part_name")
                or u.get("partName")
                or u.get("name")
                or f"Part{unit_idx}"
            ).strip()
            u_sym_uuid = str(u.get("symbolUuid") or u.get("uuid") or "").strip()
            u_sym = u.get("symbol") if isinstance(u.get("symbol"), dict) else {}
            u_pins_raw = u.get("pins") if isinstance(u.get("pins"), list) else (u_sym.get("pins") or [])
            u_pin_nums: list[str] = []
            for p in u_pins_raw:
                if not isinstance(p, dict):
                    continue
                norm = _normalize_single_pin(p, unit_index=unit_idx, sub_part_name=sp_name)
                if norm is None:
                    continue
                if norm["num"] not in u_pin_nums:
                    u_pin_nums.append(norm["num"])
                if norm["num"] not in seen_pnums:
                    seen_pnums.add(norm["num"])
                    pins_out.append(norm)
            if u_pin_nums:
                sub_parts_summary.append(
                    {
                        "id": str(u.get("id") or unit_idx),
                        "unit_index": unit_idx,
                        "subPartName": sp_name,
                        "sub_part_name": sp_name,
                        "symbolUuid": u_sym_uuid,
                        "pins": u_pin_nums,
                        "pin_count": len(u_pin_nums),
                    }
                )
        for p in raw_flat_pins:
            if not isinstance(p, dict):
                continue
            norm = _normalize_single_pin(p)
            if norm is not None and norm["num"] not in seen_pnums:
                seen_pnums.add(norm["num"])
                pins_out.append(norm)
    else:
        grouped_order: list[tuple[int, str]] = []
        grouped_pins: dict[tuple[int, str], list[str]] = {}
        has_unit_annotations = False
        for p in raw_flat_pins:
            if not isinstance(p, dict):
                continue
            norm = _normalize_single_pin(p)
            if norm is None or norm["num"] in seen_pnums:
                continue
            seen_pnums.add(norm["num"])
            pins_out.append(norm)
            if "unit_index" in norm or "sub_part_name" in norm:
                has_unit_annotations = True
                u_idx = int(norm.get("unit_index") or 1)
                sp_nm = str(norm.get("sub_part_name") or f"Part{u_idx}")
                gkey = (u_idx, sp_nm)
                if gkey not in grouped_pins:
                    grouped_order.append(gkey)
                    grouped_pins[gkey] = []
                grouped_pins[gkey].append(norm["num"])
        if has_unit_annotations:
            for u_idx, sp_nm in grouped_order:
                p_list = grouped_pins[(u_idx, sp_nm)]
                sub_parts_summary.append(
                    {
                        "id": str(u_idx),
                        "unit_index": u_idx,
                        "subPartName": sp_nm,
                        "sub_part_name": sp_nm,
                        "symbolUuid": "",
                        "pins": p_list,
                        "pin_count": len(p_list),
                    }
                )

    if declared_unit_count > 1 and len(sub_parts_summary) < declared_unit_count:
        warn_mp = (
            f"Device declares {declared_unit_count} native sub-parts but only "
            f"{len(sub_parts_summary) or 1} unit(s) provided pins; pinout may be incomplete."
        )
        if warn_mp not in warnings_out:
            warnings_out.append(warn_mp)

    return pins_out, sub_parts_summary, warnings_out


def convert_resolved_syslib_to_verified_device(
    raw_device: dict[str, Any],
    *,
    allow_missing_pads: bool = False,
) -> dict[str, Any] | None:
    """Convert a `cli-lib.js resolveDevices` row (single- or multi-part) into a verified device record."""
    if not isinstance(raw_device, dict) or raw_device.get("error"):
        return None
    fp = raw_device.get("footprint") if isinstance(raw_device.get("footprint"), dict) else {}
    raw_pads = fp.get("pads") or []

    pins_out, sub_parts_summary, mp_warnings = _merge_syslib_multipart_pins(raw_device)
    if not pins_out:
        return None
    if not raw_pads and not allow_missing_pads:
        return None

    pads_out: list[list[Any]] = []
    xs: list[float] = []
    ys: list[float] = []
    for pd in raw_pads:
        pnum = next(
            (pd.get(k) for k in ("padNumber", "number", "num") if pd.get(k) is not None),
            None,
        )
        if pnum is None:
            continue
        px = round(float(pd.get("x", 0.0)), 3)
        py = round(float(pd.get("y", 0.0)), 3)
        raw_pw = round(max(6.0, float(pd.get("width", pd.get("w", 24.0)))), 3)
        raw_ph = round(max(6.0, float(pd.get("height", pd.get("h", 24.0)))), 3)
        rot_raw = float(pd.get("rotation", pd.get("padAngle", 0.0)) or 0.0) % 180.0
        if 45.0 <= rot_raw <= 135.0:
            pw, ph = raw_ph, raw_pw
        else:
            pw, ph = raw_pw, raw_ph
        hole = round(float(pd.get("holeDiameter", pd.get("hole_d", 0.0)) or 0.0), 3)
        xs.extend((px - pw / 2.0, px + pw / 2.0))
        ys.extend((py - ph / 2.0, py + ph / 2.0))
        if hole > 0.1:
            pads_out.append([str(pnum), px, py, pw, ph, hole])
        else:
            pads_out.append([str(pnum), px, py, pw, ph])
    if not pads_out and not allow_missing_pads:
        return None

    bbox = fp.get("bbox")
    if isinstance(bbox, list) and len(bbox) == 4:
        outline = [round(float(v), 2) for v in bbox]
    elif isinstance(bbox, dict) and all(k in bbox for k in ("x1", "y1", "x2", "y2")):
        outline = [
            round(float(bbox["x1"]), 2),
            round(float(bbox["y1"]), 2),
            round(float(bbox["x2"]), 2),
            round(float(bbox["y2"]), 2),
        ]
    elif xs and ys:
        outline = [
            round(min(xs) - 10.0, 2),
            round(min(ys) - 10.0, 2),
            round(max(xs) + 10.0, 2),
            round(max(ys) + 10.0, 2),
        ]
    else:
        outline = [0.0, 0.0, 0.0, 0.0]

    meta = _extract_catalog_metadata(raw_device, fp)
    mpn = meta["mpn"] or str(raw_device.get("name") or raw_device.get("supplierId") or "IC").strip()
    dev_name = str(raw_device.get("name") or mpn).strip()
    lcsc = meta["lcsc"]
    all_warnings = list(mp_warnings)
    for wm in meta["warnings"]:
        if wm not in all_warnings:
            all_warnings.append(wm)

    out_dev: dict[str, Any] = {
        "mpn": mpn,
        "deviceName": dev_name,
        "aliases": [mpn] if dev_name == mpn else [mpn, dev_name],
        "lcsc": lcsc,
        "uuid": str(raw_device.get("uuid") or ""),
        "libraryUuid": str(raw_device.get("libraryUuid") or "0819f05c4eef4c71ace90d822a990e87"),
        "category": "hydrated_sys_lib",
        "designator": meta["designator"],
        "manufacturer": meta["manufacturer"],
        "description": meta["description"],
        "supplierFootprint": meta["supplierFootprint"],
        "footprintName": meta["footprintName"],
        "footprint_title": meta["footprint_title"],
        "otherProperty": meta["otherProperty"],
        "symbolName": str(raw_device.get("symbolName") or mpn),
        "pins": pins_out,
        "pads": pads_out,
        "outline": outline,
        "source": "easyeda_sys_lib_live_hydrated",
    }
    raw_sym = raw_device.get("symbol") if isinstance(raw_device.get("symbol"), dict) else {}
    sym_uuid = str(
        raw_sym.get("uuid")
        or raw_device.get("symbolUuid")
        or (sub_parts_summary[0].get("symbolUuid") if sub_parts_summary else "")
        or ""
    ).strip()
    if _is_valid_symbol_bbox(raw_sym.get("bodyBBox")) or _is_valid_symbol_bbox(raw_sym.get("fullBBox")):
        sym_kept: dict[str, Any] = {"pins": pins_out}
        if "uuid" in raw_sym:
            sym_kept["uuid"] = str(raw_sym.get("uuid") or "").strip()
        elif sym_uuid:
            sym_kept["uuid"] = sym_uuid
        if _is_valid_symbol_bbox(raw_sym.get("bodyBBox")):
            sym_kept["bodyBBox"] = dict(raw_sym["bodyBBox"])
        if _is_valid_symbol_bbox(raw_sym.get("fullBBox")):
            sym_kept["fullBBox"] = dict(raw_sym["fullBBox"])
        if raw_sym.get("bbox") is not None:
            sym_kept["bbox"] = raw_sym["bbox"]
        out_dev["symbol"] = sym_kept
    if sub_parts_summary:
        out_dev["sub_parts"] = sub_parts_summary
        out_dev["subParts"] = sub_parts_summary
        out_dev["unit_count"] = len(sub_parts_summary)
    if all_warnings:
        out_dev["warnings"] = all_warnings
        out_dev["warning"] = all_warnings[0]
    return out_dev


def convert_plugin_jlc_item_to_verified_device(
    raw_item: dict[str, Any],
    *,
    allow_missing_pads: bool = False,
) -> dict[str, Any] | None:
    """Convert a companion-plugin live JLC RPC item into the verified/hydrated device schema."""
    if not isinstance(raw_item, dict) or raw_item.get("error"):
        return None
    sym = raw_item.get("symbol") if isinstance(raw_item.get("symbol"), dict) else {}
    fp = raw_item.get("footprint") if isinstance(raw_item.get("footprint"), dict) else {}
    raw_pins = raw_item.get("pins") if isinstance(raw_item.get("pins"), list) else (sym.get("pins") or [])
    has_sub_part_pins = any(
        isinstance(src, list)
        and any(isinstance(u, dict) and (u.get("pins") or (isinstance(u.get("symbol"), dict) and u["symbol"].get("pins"))) for u in src)
        for src in (
            raw_item.get("subParts"),
            raw_item.get("sub_parts"),
            raw_item.get("symbolUnits"),
            sym.get("subParts"),
            sym.get("sub_parts"),
            sym.get("units"),
        )
    )
    if not raw_pins and not has_sub_part_pins:
        return None
    raw_pads = raw_item.get("pads") if isinstance(raw_item.get("pads"), list) else (fp.get("pads") or [])
    pads_norm = raw_pads
    if not pads_norm and not allow_missing_pads and raw_pins:
        pads_norm = [
            {"padNumber": str(p.get("pinNumber") or p.get("num") or i + 1), "x": i * 25.0, "y": 0.0, "width": 16.0, "height": 28.0}
            for i, p in enumerate(raw_pins[:16])
        ]
    norm_raw: dict[str, Any] = {
        "name": raw_item.get("mpn") or raw_item.get("name") or raw_item.get("lcsc") or "IC",
        "manufacturerPart": raw_item.get("mpn") or raw_item.get("name") or "",
        "supplierId": raw_item.get("lcsc") or raw_item.get("supplierId") or "",
        "uuid": raw_item.get("uuid") or "",
        "libraryUuid": raw_item.get("libraryUuid") or "0819f05c4eef4c71ace90d822a990e87",
        "designator": raw_item.get("designator") or "U",
        "manufacturer": raw_item.get("manufacturer") or "",
        "description": raw_item.get("description") or "",
        "supplierFootprint": raw_item.get("supplierFootprint") or raw_item.get("supplier_footprint") or "",
        "otherProperty": raw_item.get("otherProperty") if isinstance(raw_item.get("otherProperty"), dict) else {},
        "symbolName": raw_item.get("symbolName") or sym.get("name") or "",
        "footprintName": raw_item.get("footprintName") or fp.get("name") or "",
        "footprint_title": raw_item.get("footprint_title") or raw_item.get("footprintTitle") or fp.get("title") or "",
        "symbol": {**sym, "pins": raw_pins},
        "footprint": {
            **fp,
            "pads": pads_norm,
            "bbox": raw_item.get("bbox") or fp.get("bbox"),
        },
    }
    for k in ("subParts", "sub_parts", "symbolUnits", "symbolUuids", "warnings"):
        if raw_item.get(k):
            norm_raw[k] = raw_item[k]
    return convert_resolved_syslib_to_verified_device(norm_raw, allow_missing_pads=allow_missing_pads)


def _fetch_syslib_device_multipart_live(
    identifier: str,
    *,
    timeout_ms: int = 90_000,
) -> dict[str, Any] | None:
    """Query EasyEDA Pro `SYS_LIB` directly via headless CLI, enumerating ALL sub-part symbol units."""
    bin_path = _find_lceda_cli_bin()
    if not bin_path:
        return None
    ident = (identifier or "").strip()
    if not ident:
        return None
    is_lcsc = ident.upper().startswith("C") and ident[1:].isdigit()
    lcsc_val = ident.upper() if is_lcsc else ""

    sid, should_close, err = _open_workspace_session(bin_path, isolate=True)
    if err or not sid:
        return None

    js_body = f"""
'use strict';
async function try2(fn) {{
  let last;
  for (let i = 0; i < 3; i += 1) {{
    try {{ return await fn(); }} catch (e) {{ last = e; await new Promise((r) => setTimeout(r, 800)); }}
  }}
  throw last;
}}
const sys = await eda.lib_LibrariesList.getSystemLibraryUuid();
await eda.lib_LibrariesList.getAllLibrariesList().catch(() => {{}});
try {{ await eda.lib_Device.searchByProperties({{ supplierId: 'C7950' }}, sys, undefined, undefined, 1, 1); }} catch (e) {{ /* warm-up */ }}

const reqLcsc = {json.dumps(lcsc_val)};
const reqQuery = {json.dumps(ident)};
let items = [];
if (reqLcsc) {{
  items = await try2(() => eda.lib_Device.searchByProperties({{ supplierId: reqLcsc }}, sys, undefined, undefined, 5, 1)).catch(() => []);
  if ((!items || !items.length) && typeof eda.lib_Device.getByLcscIds === 'function') {{
    let r = await try2(() => eda.lib_Device.getByLcscIds([reqLcsc], sys, true)).catch(() => null);
    if (!r || (Array.isArray(r) && !r.length)) {{
      r = await try2(() => eda.lib_Device.getByLcscIds(reqLcsc, sys, true)).catch(() => null);
    }}
    items = Array.isArray(r) ? r : (r ? [r] : []);
  }}
}}
if (!items || !items.length) {{
  items = await try2(() => eda.lib_Device.search(reqQuery, sys, undefined, undefined, 10, 1)).catch(() => []);
}}
const exact = (items || []).find((x) => {{
  const sup = String((x && (x.supplierId || (x.otherProperty && x.otherProperty['Supplier Part']))) || '').toUpperCase();
  return (reqLcsc && sup === reqLcsc) || String((x && x.name) || '').toLowerCase() === reqQuery.toLowerCase();
}});
const d = exact || (items && items[0]) || null;
if (!d) return null;

let dFull = d;
if (d.uuid && typeof eda.lib_Device.get === 'function') {{
  const got = await eda.lib_Device.get(d.uuid, d.libraryUuid || sys).catch(() => null);
  if (got && typeof got === 'object') dFull = Object.assign({{}}, d, got);
}}
const otherProp = Object.assign({{}}, (d.otherProperty || {{}}), (dFull.otherProperty || {{}}));
const symObj = (dFull.symbol && typeof dFull.symbol === 'object') ? dFull.symbol : ((d.symbol && typeof d.symbol === 'object') ? d.symbol : {{}});
const fpObj = (dFull.footprint && typeof dFull.footprint === 'object') ? dFull.footprint : ((d.footprint && typeof d.footprint === 'object') ? d.footprint : {{}});
const symUuid = symObj.uuid || dFull.symbolUuid || d.symbolUuid || '';
const fpUuid = fpObj.uuid || dFull.footprintUuid || d.footprintUuid || '';

let symDoc = null;
if (symUuid && eda.lib_Symbol && typeof eda.lib_Symbol.get === 'function') {{
  symDoc = await eda.lib_Symbol.get(symUuid, symObj.libraryUuid || sys).catch(() => null);
}}

const unitNames = [];
const unitUuids = [];
const pushName = (n) => {{
  const s = String(n || '').trim();
  if (s && !unitNames.includes(s)) unitNames.push(s);
}};
const pushUuid = (u, nm) => {{
  const us = String(u || '').trim();
  if (us && !unitUuids.some((x) => x.uuid === us)) unitUuids.push({{ uuid: us, name: String(nm || '').trim() }});
}};
const collectFrom = (src) => {{
  if (!Array.isArray(src)) return;
  for (const it of src) {{
    if (typeof it === 'string') pushName(it);
    else if (it && typeof it === 'object') {{
      const u = it.symbolUuid || it.uuid;
      const nm = it.subPartName || it.sub_part_name || it.partName || it.name || it.title;
      if (u && u !== symUuid) pushUuid(u, nm);
      else if (nm) pushName(nm);
    }}
  }}
}};
for (const obj of [d, dFull, symObj, symDoc]) {{
  if (!obj || typeof obj !== 'object') continue;
  collectFrom(obj.subParts);
  collectFrom(obj.subPartList);
  collectFrom(obj.subPartNames);
  collectFrom(obj.symbolUnits);
  collectFrom(obj.units);
  collectFrom(obj.symbolUuids);
}}

const subPartsOut = [];
const warningsOut = [];
const fetchGeo = async (u, spName) => {{
  if (!u || !eda.lib_Symbol || typeof eda.lib_Symbol.getGeometry !== 'function') return null;
  return await try2(() => eda.lib_Symbol.getGeometry(u, symObj.libraryUuid || sys, spName || undefined)).catch(() => null);
}};

if (unitUuids.length > 0) {{
  for (let i = 0; i < unitUuids.length; i += 1) {{
    const entry = unitUuids[i];
    const g = await fetchGeo(entry.uuid, undefined);
    const pins = (g && Array.isArray(g.pins)) ? g.pins : [];
    subPartsOut.push({{
      unit_index: i + 1,
      subPartName: entry.name || (g && (g.subPartName || g.name)) || ('Part' + (i + 1)),
      symbolUuid: entry.uuid,
      bbox: (g && g.bbox) || null,
      bodyBBox: (g && g.bodyBBox) || null,
      fullBBox: (g && g.fullBBox) || null,
      pins,
    }});
    if (!pins.length) warningsOut.push('Sub-part ' + (i + 1) + ' (' + entry.uuid + ') returned 0 pins.');
  }}
}} else if (unitNames.length > 0 && symUuid) {{
  for (let i = 0; i < unitNames.length; i += 1) {{
    const nm = unitNames[i];
    const g = await fetchGeo(symUuid, nm);
    const pins = (g && Array.isArray(g.pins)) ? g.pins : [];
    subPartsOut.push({{
      unit_index: i + 1,
      subPartName: nm,
      symbolUuid: symUuid,
      bbox: (g && g.bbox) || null,
      bodyBBox: (g && g.bodyBBox) || null,
      fullBBox: (g && g.fullBBox) || null,
      pins,
    }});
    if (!pins.length) warningsOut.push('Sub-part ' + (i + 1) + ' (' + nm + ') returned 0 pins.');
  }}
}} else if (symUuid) {{
  const g0 = await fetchGeo(symUuid, undefined);
  const innerUnits = [];
  if (g0 && typeof g0 === 'object') {{
    for (const k of ['subParts', 'subPartNames', 'units']) {{
      if (Array.isArray(g0[k]) && g0[k].length > 1) {{
        for (const it of g0[k]) {{
          if (typeof it === 'string' && it.trim() && !innerUnits.includes(it.trim())) innerUnits.push(it.trim());
          else if (it && typeof it === 'object') {{
            const nm = String(it.subPartName || it.name || '').trim();
            if (nm && !innerUnits.includes(nm)) innerUnits.push(nm);
          }}
        }}
      }}
    }}
  }}
  if (innerUnits.length > 1) {{
    for (let i = 0; i < innerUnits.length; i += 1) {{
      const nm = innerUnits[i];
      const gi = await fetchGeo(symUuid, nm);
      subPartsOut.push({{
        unit_index: i + 1,
        subPartName: nm,
        symbolUuid: symUuid,
        bbox: (gi && gi.bbox) || null,
        bodyBBox: (gi && gi.bodyBBox) || null,
        fullBBox: (gi && gi.fullBBox) || null,
        pins: (gi && Array.isArray(gi.pins)) ? gi.pins : [],
      }});
    }}
  }} else if (g0) {{
    subPartsOut.push({{
      unit_index: 1,
      subPartName: g0.subPartName || dFull.symbolName || symObj.name || 'Part1',
      symbolUuid: symUuid,
      bbox: g0.bbox || null,
      bodyBBox: g0.bodyBBox || null,
      fullBBox: g0.fullBBox || null,
      pins: Array.isArray(g0.pins) ? g0.pins : [],
    }});
  }}
}}

const mergedPins = [];
const seenNums = new Set();
for (const sp of subPartsOut) {{
  for (const p of sp.pins || []) {{
    const num = p.pinNumber != null ? String(p.pinNumber) : (p.num != null ? String(p.num) : '');
    if (!num || seenNums.has(num)) continue;
    seenNums.add(num);
    mergedPins.push(Object.assign({{}}, p, {{ unit_index: sp.unit_index, sub_part_name: sp.subPartName }}));
  }}
}}

const fp = (fpUuid && eda.lib_Footprint && typeof eda.lib_Footprint.getGeometry === 'function')
  ? await try2(() => eda.lib_Footprint.getGeometry(fpUuid, fpObj.libraryUuid || sys)).catch(() => null)
  : null;
const fpTitle = String(dFull.footprintName || d.footprintName || fpObj.title || fpObj.name || (fp && (fp.title || fp.name)) || '').trim();
if (/_C99\\d+/i.test(fpTitle)) {{
  warningsOut.push('Private/community footprint suffix detected in ' + fpTitle + ' (matches _C99*).');
}}

return {{
  key: reqLcsc || reqQuery,
  name: dFull.name || d.name || reqQuery,
  manufacturerPart: otherProp['Manufacturer Part'] || dFull.manufacturerPart || d.manufacturerId || dFull.name || d.name || '',
  manufacturer: otherProp.Manufacturer || dFull.manufacturer || d.manufacturer || '',
  description: dFull.description || d.description || otherProp.Description || '',
  supplierFootprint: otherProp['Supplier Footprint'] || dFull.supplierFootprint || fpTitle || '',
  otherProperty: otherProp,
  uuid: dFull.uuid || d.uuid || '',
  libraryUuid: dFull.libraryUuid || d.libraryUuid || sys,
  designator: otherProp.Designator || 'U?',
  supplierId: otherProp['Supplier Part'] || dFull.supplierId || d.supplierId || reqLcsc || null,
  symbolName: dFull.symbolName || d.symbolName || symObj.name || null,
  footprintName: fpTitle || null,
  footprint_title: fpTitle || null,
  subParts: subPartsOut,
  symbol: {{
    uuid: symUuid || (subPartsOut[0] && subPartsOut[0].symbolUuid) || '',
    pins: mergedPins,
    bbox: (subPartsOut[0] && subPartsOut[0].bbox) || null,
    bodyBBox: (subPartsOut[0] && subPartsOut[0].bodyBBox) || null,
    fullBBox: (subPartsOut[0] && subPartsOut[0].fullBBox) || null,
  }},
  footprint: fp || null,
  warnings: warningsOut,
}};
"""
    try:
        with tempfile.TemporaryDirectory() as td:
            cf = Path(td) / "multipart_pins.js"
            cf.write_text(js_body, encoding="utf-8")
            res = _run_lceda_cli(
                bin_path,
                ["invoke", "--session", str(sid), "--code-file", str(cf), "--timeout", str(timeout_ms)],
                timeout=max(60, int(timeout_ms // 1000) + 30),
            )
        if not res.get("ok"):
            return None
        val = res.get("value")
        return val if isinstance(val, dict) and not val.get("error") else None
    except Exception:
        return None
    finally:
        if should_close:
            _close_lceda_session(bin_path, sid)


def _format_compact_pins_list(pins: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for p in pins[:160]:
        pnum = str(p.get("num") or p.get("pinNumber") or "").strip()
        pname = str(p.get("name") or p.get("pinName") or pnum).strip()
        if not pnum:
            continue
        side_raw = str(p.get("side") or "").strip().upper()
        sc = side_raw[:1] if side_raw[:1] in {"L", "R", "T", "B"} else ""
        parts.append(f"{pnum}:{pname}" + (f"({sc})" if sc else ""))
    return ", ".join(parts)


def batch_resolve_parts_live(
    items: list[dict[str, Any]],
    *,
    limit_per_item: int = 5,
    cache_path: Path | None = None,
    timeout_s: float = 18.0,
) -> dict[str, Any]:
    """Resolve up to 30 parts in 1 turn: local verified cache first, then 1 live plugin RPC batch."""
    t0 = time.monotonic()
    clean_items = [it for it in (items or []) if isinstance(it, dict)][:30]
    results: list[dict[str, Any] | None] = [None] * len(clean_items)
    missing: list[dict[str, Any]] = []

    for idx, it in enumerate(clean_items):
        lcsc_req = str(it.get("lcsc") or "").strip().upper()
        query_req = str(it.get("query") or it.get("mpn") or lcsc_req).strip()
        need_pins = bool(it.get("need_pins", False))
        force_live = bool(it.get("force_live", False))
        lim = max(1, min(int(it.get("limit") or limit_per_item), 12))
        if not query_req and not lcsc_req:
            results[idx] = {"ok": False, "error": "empty query/lcsc"}
            continue

        if not force_live:
            ident = lcsc_req or query_req
            vdev = find_verified_device_pinout(ident, include_hydrated=True, cache_path=cache_path)
            if vdev is not None:
                v_pins = list(vdev.get("pins") or [])
                entry: dict[str, Any] = {
                    "ok": True,
                    "query": query_req,
                    "source": "local_verified",
                    "lcsc": vdev.get("lcsc") or lcsc_req,
                    "mpn": vdev.get("mpn") or query_req,
                    "footprint": vdev.get("footprintName") or "",
                    "pin_count": len(v_pins),
                }
                if need_pins and v_pins:
                    entry["pins"] = _format_compact_pins_list(v_pins)
                results[idx] = entry
                continue
            if not need_pins:
                local_hits = search_standard_parts(ident)
                if local_hits:
                    top = local_hits[0]
                    results[idx] = {
                        "ok": True,
                        "query": query_req,
                        "source": "local_standard",
                        "lcsc": top.get("lcsc") or "",
                        "mpn": top.get("mpn") or top.get("value") or query_req,
                        "footprint": top.get("footprint") or "",
                        "basic": bool(top.get("basic")),
                        "pin_count": 2 if top.get("category") in {"resistor", "capacitor", "inductor", "diode", "led", "fuse"} else None,
                    }
                    continue

        missing.append(
            {
                "idx": idx,
                "query": query_req,
                "lcsc": lcsc_req,
                "need_pins": need_pins,
                "limit": lim,
            }
        )

    jlc_bridge_used = False
    bridge_error: str | None = None
    hydrated_saved = 0
    if missing:
        bridge = get_live_jlc_bridge()
        if bridge is not None:
            try:
                rpc_res = bridge(
                    "jlc_batch_resolve",
                    {"queries": missing, "limit": limit_per_item},
                    timeout_s,
                )
            except Exception as exc:
                rpc_res = None
                bridge_error = str(exc)[:180]
            if isinstance(rpc_res, dict) and rpc_res.get("ok"):
                jlc_bridge_used = True
                rows_map: dict[int, dict[str, Any]] = {}
                for row in rpc_res.get("results") or []:
                    if isinstance(row, dict) and row.get("idx") is not None:
                        try:
                            rows_map[int(row["idx"])] = row
                        except (TypeError, ValueError):
                            pass
                pcache = _load_pins_cache()
                pcache_dirty = False
                for m in missing:
                    idx = int(m["idx"])
                    r = rows_map.get(idx)
                    if not r or not r.get("ok"):
                        results[idx] = {
                            "ok": False,
                            "query": m["query"],
                            "source": "live_jlc_rpc",
                            "error": str((r or {}).get("error") or "not found in JLC SYS_LIB"),
                        }
                        continue
                    cands = [c for c in (r.get("items") or []) if isinstance(c, dict)]
                    if not cands:
                        results[idx] = {
                            "ok": False,
                            "query": m["query"],
                            "source": "live_jlc_rpc",
                            "error": "0 matches in JLC SYS_LIB",
                        }
                        continue
                    top_raw = cands[0]
                    has_real_pads = isinstance(top_raw.get("pads"), list) and len(top_raw["pads"]) > 0
                    has_real_pins = isinstance(top_raw.get("pins"), list) and len(top_raw["pins"]) > 0
                    if has_real_pins and has_real_pads:
                        vdev = convert_plugin_jlc_item_to_verified_device(top_raw)
                        if vdev is not None:
                            save_hydrated_device_pinout(vdev, cache_path=cache_path)
                            hydrated_saved += 1
                    if has_real_pins:
                        norm_pins = [
                            {
                                "num": str(p.get("pinNumber") if p.get("pinNumber") is not None else p.get("num")),
                                "name": str(p.get("pinName") or p.get("name") or ""),
                                "side": p.get("side"),
                                "type": p.get("direction") or p.get("type"),
                            }
                            for p in top_raw["pins"]
                            if (p.get("pinNumber") is not None or p.get("num") is not None)
                        ]
                        pin_rec = {
                            "ok": True,
                            "source": "easyeda_plugin_live_rpc",
                            "mpn": str(top_raw.get("mpn") or top_raw.get("name") or m["query"]),
                            "lcsc": str(top_raw.get("lcsc") or ""),
                            "symbolName": str(top_raw.get("symbolName") or ""),
                            "footprintName": str(top_raw.get("footprintName") or ""),
                            "pin_count": len(norm_pins),
                            "pinCount": len(norm_pins),
                            "pins": norm_pins,
                        }
                        if pin_rec["lcsc"]:
                            pcache[pin_rec["lcsc"].upper()] = pin_rec
                            pcache_dirty = True
                        if pin_rec["mpn"]:
                            pcache[pin_rec["mpn"].upper()] = pin_rec
                            pcache_dirty = True
                    else:
                        norm_pins = []
                    entry_live: dict[str, Any] = {
                        "ok": True,
                        "query": m["query"],
                        "source": "live_jlc_rpc",
                        "lcsc": str(top_raw.get("lcsc") or ""),
                        "mpn": str(top_raw.get("mpn") or top_raw.get("name") or m["query"]),
                        "footprint": str(top_raw.get("footprintName") or ""),
                        "hydrated": bool(has_real_pins and has_real_pads),
                        "pin_count": len(norm_pins) if norm_pins else None,
                    }
                    if m["need_pins"] and norm_pins:
                        entry_live["pins"] = _format_compact_pins_list(norm_pins)
                    if len(cands) > 1:
                        entry_live["alternatives"] = [
                            {
                                "lcsc": str(c.get("lcsc") or ""),
                                "mpn": str(c.get("mpn") or c.get("name") or ""),
                                "footprint": str(c.get("footprintName") or ""),
                            }
                            for c in cands[1:3]
                        ]
                    results[idx] = entry_live
                if pcache_dirty:
                    _save_pins_cache(pcache)
            elif rpc_res is None:
                bridge_error = bridge_error or "plugin RPC offline or timed out"
            else:
                bridge_error = str(rpc_res.get("error") or "plugin RPC error")[:180]
        else:
            bridge_error = "plugin RPC bridge not registered"

    # Fill remaining unresolved items via local fallback (never spawn slow eda.js in batch mode)
    for m in missing:
        idx = int(m["idx"])
        if results[idx] is None:
            results[idx] = {
                "ok": False,
                "query": m["query"],
                "source": "unresolved",
                "error": bridge_error or "not found locally and live JLC bridge offline",
            }

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    return {
        "ok": True,
        "count": len(clean_items),
        "resolved_count": sum(1 for r in results if r and r.get("ok")),
        "hydrated_saved": hydrated_saved,
        "jlc_bridge_used": jlc_bridge_used,
        "bridge_error": bridge_error,
        "elapsed_ms": elapsed_ms,
        "results": [r for r in results if r is not None],
    }


def hydrate_device_pinout_live(
    identifier: str,
    *,
    cache_path: Path | None = None,
    geo_cache_path: Path | None = None,
    force_live: bool = False,
) -> dict[str, Any] | None:
    """Resolve an out-of-catalog part live from EasyEDA Pro `SYS_LIB` (all sub-parts + metadata) and dual-cache it."""
    ident = (identifier or "").strip()
    if not ident:
        return None
    if not force_live:
        existing = find_verified_device_pinout(ident, include_hydrated=True, cache_path=cache_path)
        if existing is not None:
            return existing

    # Fast path: live companion plugin reverse-RPC (~200 ms, stays in Full Online mode!)
    bridge = get_live_jlc_bridge()
    if bridge is not None:
        is_lcsc_b = ident.upper().startswith("C") and ident[1:].isdigit()
        q_item = {"idx": 0, "query": ident, "lcsc": ident.upper() if is_lcsc_b else "", "need_pins": True, "limit": 3}
        try:
            rpc_res = bridge("jlc_batch_resolve", {"queries": [q_item], "limit": 3}, 12.0)
        except Exception:
            rpc_res = None
        if isinstance(rpc_res, dict) and rpc_res.get("ok"):
            rows_b = rpc_res.get("results") or []
            if rows_b and isinstance(rows_b[0], dict) and rows_b[0].get("ok"):
                cands_b = rows_b[0].get("items") or []
                if cands_b:
                    dev_b = convert_plugin_jlc_item_to_verified_device(cands_b[0])
                    if dev_b is not None:
                        mp_incomplete = any("may be incomplete" in str(w) for w in (dev_b.get("warnings") or []))
                        if not mp_incomplete:
                            save_hydrated_device_pinout(dev_b, cache_path=cache_path, geo_cache_path=geo_cache_path)
                            return dev_b

    # Direct headless EasyEDA Pro SYS_LIB multi-part enumerator (handles sub-parts 2..N + full metadata)
    mp_raw = _fetch_syslib_device_multipart_live(ident)
    if mp_raw is not None:
        dev_mp = convert_resolved_syslib_to_verified_device(mp_raw)
        if dev_mp is not None:
            save_hydrated_device_pinout(dev_mp, cache_path=cache_path, geo_cache_path=geo_cache_path)
            return dev_mp

    doc = client_doctor()
    if not doc.get("ok"):
        return None

    is_lcsc = ident.upper().startswith("C") and ident[1:].isdigit()
    req_item = {"key": ident, "lcsc": ident.upper()} if is_lcsc else {"key": ident, "name": ident}
    with tempfile.TemporaryDirectory() as td:
        req_file = Path(td) / "req.json"
        out_file = Path(td) / "res.json"
        req_file.write_text(json.dumps([req_item], ensure_ascii=False), encoding="utf-8")
        res = run_eprj3_script("eda", ["pins", "--batch", str(req_file), "--out", str(out_file)])
        if not res["ok"] or not out_file.is_file():
            return None
        try:
            rows = json.loads(out_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
    if not isinstance(rows, list) or not rows:
        return None
    dev = convert_resolved_syslib_to_verified_device(rows[0])
    if dev is None:
        return None
    save_hydrated_device_pinout(dev, cache_path=cache_path, geo_cache_path=geo_cache_path)
    return dev


def client_doctor() -> dict[str, Any]:
    """Check whether EasyEDA Pro Desktop Client CLI (`V4.1.94+`) is installed and reachable."""
    res = run_eprj3_script("eda", ["doctor"])
    payload = res.get("data") if isinstance(res.get("data"), dict) else {}
    val = payload.get("value") if isinstance(payload.get("value"), dict) else {}
    ok = bool(res["ok"] and payload.get("ok") and val.get("ok"))
    return {
        "ok": ok,
        "connected": bool(val.get("connected", False)),
        "version": val.get("version"),
        "min_version": val.get("minVersion", "4.1.94"),
        "bin": val.get("bin"),
        "error": payload.get("error") if not ok else None,
    }


def _matches_package_filter(item: dict[str, Any], package_filter: str | None) -> bool:
    """Return True if `item` matches a comma-separated package filter (e.g. `0402`, `QFN`, `DFN`, `SOT-23`)."""
    raw = (package_filter or "").strip()
    if not raw:
        return True
    tokens = [tok.strip().upper() for tok in re.split(r"[,;|/]+", raw) if tok.strip()]
    if not tokens:
        return True
    hay_parts = [
        str(item.get("footprint") or ""),
        str(item.get("footprintName") or ""),
        str(item.get("supplierFootprint") or ""),
        str(item.get("footprint_title") or ""),
        str(item.get("value") or ""),
        str(item.get("mpn") or ""),
        str(item.get("id") or ""),
        str(item.get("notes") or ""),
    ]
    hay_upper = " ".join(hay_parts).upper()
    hay_compact = re.sub(r"[-_\s]+", "", hay_upper)
    for tok in tokens:
        tok_compact = re.sub(r"[-_\s]+", "", tok)
        if tok in hay_upper or (tok_compact and tok_compact in hay_compact):
            return True
    return False


def _fetch_syslib_devices_multipart_batch_live(
    identifiers: list[str],
    *,
    timeout_ms: int = 120_000,
) -> dict[str, dict[str, Any]] | None:
    """Query multiple EasyEDA Pro `SYS_LIB` devices (all sub-parts + pads) in ONE headless CLI session."""
    clean_idents = [str(x).strip() for x in (identifiers or []) if str(x).strip()]
    if not clean_idents:
        return {}
    bin_path = _find_lceda_cli_bin()
    if not bin_path:
        return None
    sid, should_close, err = _open_workspace_session(bin_path, isolate=True)
    if err or not sid:
        return None

    req_rows = [
        {
            "ident": ident,
            "lcsc": ident.upper() if (ident.upper().startswith("C") and ident[1:].isdigit()) else "",
        }
        for ident in clean_idents
    ]
    js_body = f"""
'use strict';
async function try2(fn) {{
  let last;
  for (let i = 0; i < 3; i += 1) {{
    try {{ return await fn(); }} catch (e) {{ last = e; await new Promise((r) => setTimeout(r, 800)); }}
  }}
  throw last;
}}
const sys = await eda.lib_LibrariesList.getSystemLibraryUuid();
await eda.lib_LibrariesList.getAllLibrariesList().catch(() => {{}});
try {{ await eda.lib_Device.searchByProperties({{ supplierId: 'C7950' }}, sys, undefined, undefined, 1, 1); }} catch (e) {{ /* warm-up */ }}

const reqList = {json.dumps(req_rows, ensure_ascii=False)};
const results = {{}};

for (const row of reqList) {{
  const reqQuery = row.ident;
  const reqLcsc = row.lcsc;
  try {{
    let items = [];
    if (reqLcsc) {{
      items = await try2(() => eda.lib_Device.searchByProperties({{ supplierId: reqLcsc }}, sys, undefined, undefined, 5, 1)).catch(() => []);
      if ((!items || !items.length) && typeof eda.lib_Device.getByLcscIds === 'function') {{
        let r = await try2(() => eda.lib_Device.getByLcscIds([reqLcsc], sys, true)).catch(() => null);
        if (!r || (Array.isArray(r) && !r.length)) {{
          r = await try2(() => eda.lib_Device.getByLcscIds(reqLcsc, sys, true)).catch(() => null);
        }}
        items = Array.isArray(r) ? r : (r ? [r] : []);
      }}
    }}
    if (!items || !items.length) {{
      items = await try2(() => eda.lib_Device.search(reqQuery, sys, undefined, undefined, 10, 1)).catch(() => []);
    }}
    const exact = (items || []).find((x) => {{
      const sup = String((x && (x.supplierId || (x.otherProperty && x.otherProperty['Supplier Part']))) || '').toUpperCase();
      return (reqLcsc && sup === reqLcsc) || String((x && x.name) || '').toLowerCase() === reqQuery.toLowerCase();
    }});
    const d = exact || (items && items[0]) || null;
    if (!d) {{
      results[reqQuery] = {{ error: 'Not found in SYS_LIB' }};
      continue;
    }}
    let dFull = d;
    if (d.uuid && typeof eda.lib_Device.get === 'function') {{
      const got = await eda.lib_Device.get(d.uuid, d.libraryUuid || sys).catch(() => null);
      if (got && typeof got === 'object') dFull = Object.assign({{}}, d, got);
    }}
    const otherProp = Object.assign({{}}, (d.otherProperty || {{}}), (dFull.otherProperty || {{}}));
    const symObj = (dFull.symbol && typeof dFull.symbol === 'object') ? dFull.symbol : ((d.symbol && typeof d.symbol === 'object') ? d.symbol : {{}});
    const fpObj = (dFull.footprint && typeof dFull.footprint === 'object') ? dFull.footprint : ((d.footprint && typeof d.footprint === 'object') ? d.footprint : {{}});
    const symUuid = symObj.uuid || dFull.symbolUuid || d.symbolUuid || '';
    const fpUuid = fpObj.uuid || dFull.footprintUuid || d.footprintUuid || '';

    let symDoc = null;
    if (symUuid && eda.lib_Symbol && typeof eda.lib_Symbol.get === 'function') {{
      symDoc = await eda.lib_Symbol.get(symUuid, symObj.libraryUuid || sys).catch(() => null);
    }}
    const unitNames = [];
    const unitUuids = [];
    const pushName = (n) => {{
      const s = String(n || '').trim();
      if (s && !unitNames.includes(s)) unitNames.push(s);
    }};
    const pushUuid = (u, nm) => {{
      const us = String(u || '').trim();
      if (us && !unitUuids.some((x) => x.uuid === us)) unitUuids.push({{ uuid: us, name: String(nm || '').trim() }});
    }};
    const collectFrom = (src) => {{
      if (!Array.isArray(src)) return;
      for (const it of src) {{
        if (typeof it === 'string') pushName(it);
        else if (it && typeof it === 'object') {{
          const u = it.symbolUuid || it.uuid;
          const nm = it.subPartName || it.sub_part_name || it.partName || it.name || it.title;
          if (u && u !== symUuid) pushUuid(u, nm);
          else if (nm) pushName(nm);
        }}
      }}
    }};
    for (const obj of [d, dFull, symObj, symDoc]) {{
      if (!obj || typeof obj !== 'object') continue;
      collectFrom(obj.subParts);
      collectFrom(obj.subPartList);
      collectFrom(obj.subPartNames);
      collectFrom(obj.symbolUnits);
      collectFrom(obj.units);
      collectFrom(obj.symbolUuids);
    }}
    const subPartsOut = [];
    const warningsOut = [];
    const fetchGeo = async (u, spName) => {{
      if (!u || !eda.lib_Symbol || typeof eda.lib_Symbol.getGeometry !== 'function') return null;
      return await try2(() => eda.lib_Symbol.getGeometry(u, symObj.libraryUuid || sys, spName || undefined)).catch(() => null);
    }};
    if (unitUuids.length > 0) {{
      for (let i = 0; i < unitUuids.length; i += 1) {{
        const entry = unitUuids[i];
        const g = await fetchGeo(entry.uuid, undefined);
        const pins = (g && Array.isArray(g.pins)) ? g.pins : [];
        subPartsOut.push({{
          unit_index: i + 1,
          subPartName: entry.name || (g && (g.subPartName || g.name)) || ('Part' + (i + 1)),
          symbolUuid: entry.uuid,
          bbox: (g && g.bbox) || null,
          bodyBBox: (g && g.bodyBBox) || null,
          fullBBox: (g && g.fullBBox) || null,
          pins,
        }});
      }}
    }} else if (unitNames.length > 0 && symUuid) {{
      for (let i = 0; i < unitNames.length; i += 1) {{
        const nm = unitNames[i];
        const g = await fetchGeo(symUuid, nm);
        const pins = (g && Array.isArray(g.pins)) ? g.pins : [];
        subPartsOut.push({{
          unit_index: i + 1,
          subPartName: nm,
          symbolUuid: symUuid,
          bbox: (g && g.bbox) || null,
          bodyBBox: (g && g.bodyBBox) || null,
          fullBBox: (g && g.fullBBox) || null,
          pins,
        }});
      }}
    }} else if (symUuid) {{
      const g0 = await fetchGeo(symUuid, undefined);
      const innerUnits = [];
      if (g0 && typeof g0 === 'object') {{
        for (const k of ['subParts', 'subPartNames', 'units']) {{
          if (Array.isArray(g0[k]) && g0[k].length > 1) {{
            for (const it of g0[k]) {{
              if (typeof it === 'string' && it.trim() && !innerUnits.includes(it.trim())) innerUnits.push(it.trim());
              else if (it && typeof it === 'object') {{
                const nm = String(it.subPartName || it.name || '').trim();
                if (nm && !innerUnits.includes(nm)) innerUnits.push(nm);
              }}
            }}
          }}
        }}
      }}
      if (innerUnits.length > 1) {{
        for (let i = 0; i < innerUnits.length; i += 1) {{
          const nm = innerUnits[i];
          const gi = await fetchGeo(symUuid, nm);
          subPartsOut.push({{
            unit_index: i + 1,
            subPartName: nm,
            symbolUuid: symUuid,
            bbox: (gi && gi.bbox) || null,
            bodyBBox: (gi && gi.bodyBBox) || null,
            fullBBox: (gi && gi.fullBBox) || null,
            pins: (gi && Array.isArray(gi.pins)) ? gi.pins : [],
          }});
        }}
      }} else if (g0) {{
        subPartsOut.push({{
          unit_index: 1,
          subPartName: g0.subPartName || dFull.symbolName || symObj.name || 'Part1',
          symbolUuid: symUuid,
          bbox: g0.bbox || null,
          bodyBBox: g0.bodyBBox || null,
          fullBBox: g0.fullBBox || null,
          pins: Array.isArray(g0.pins) ? g0.pins : [],
        }});
      }}
    }}
    const mergedPins = [];
    const seenNums = new Set();
    for (const sp of subPartsOut) {{
      for (const p of sp.pins || []) {{
        const num = p.pinNumber != null ? String(p.pinNumber) : (p.num != null ? String(p.num) : '');
        if (!num || seenNums.has(num)) continue;
        seenNums.add(num);
        mergedPins.push(Object.assign({{}}, p, {{ unit_index: sp.unit_index, sub_part_name: sp.subPartName }}));
      }}
    }}
    if (!symUuid || mergedPins.length === 0) {{
      warningsOut.push('Incomplete SYS_LIB symbol metadata (missing symbol.uuid or 0 pins); geo-cache write skipped.');
    }}
    const fp = (fpUuid && eda.lib_Footprint && typeof eda.lib_Footprint.getGeometry === 'function')
      ? await try2(() => eda.lib_Footprint.getGeometry(fpUuid, fpObj.libraryUuid || sys)).catch(() => null)
      : null;
    const fpTitle = String(dFull.footprintName || d.footprintName || fpObj.title || fpObj.name || (fp && (fp.title || fp.name)) || '').trim();
    if (/_C99\\d+/i.test(fpTitle)) {{
      warningsOut.push('Private/community footprint suffix detected in ' + fpTitle + ' (matches _C99*).');
    }}
    results[reqQuery] = {{
      key: reqLcsc || reqQuery,
      name: dFull.name || d.name || reqQuery,
      manufacturerPart: otherProp['Manufacturer Part'] || dFull.manufacturerPart || d.manufacturerId || dFull.name || d.name || '',
      manufacturer: otherProp.Manufacturer || dFull.manufacturer || d.manufacturer || '',
      description: dFull.description || d.description || otherProp.Description || '',
      supplierFootprint: otherProp['Supplier Footprint'] || dFull.supplierFootprint || fpTitle || '',
      otherProperty: otherProp,
      uuid: dFull.uuid || d.uuid || '',
      libraryUuid: dFull.libraryUuid || d.libraryUuid || sys,
      designator: otherProp.Designator || 'U?',
      supplierId: otherProp['Supplier Part'] || dFull.supplierId || d.supplierId || reqLcsc || null,
      symbolName: dFull.symbolName || d.symbolName || symObj.name || null,
      footprintName: fpTitle || null,
      footprint_title: fpTitle || null,
      subParts: subPartsOut,
      symbol: {{
        uuid: symUuid || (subPartsOut[0] && subPartsOut[0].symbolUuid) || '',
        pins: mergedPins,
        bbox: (subPartsOut[0] && subPartsOut[0].bbox) || null,
        bodyBBox: (subPartsOut[0] && subPartsOut[0].bodyBBox) || null,
        fullBBox: (subPartsOut[0] && subPartsOut[0].fullBBox) || null,
      }},
      footprint: fp || null,
      warnings: warningsOut,
    }};
  }} catch (e) {{
    results[reqQuery] = {{ error: String(e && e.message ? e.message : e) }};
  }}
}}
return results;
"""
    try:
        with tempfile.TemporaryDirectory() as td:
            cf = Path(td) / "multipart_pins_batch.js"
            cf.write_text(js_body, encoding="utf-8")
            res = _run_lceda_cli(
                bin_path,
                ["invoke", "--session", str(sid), "--code-file", str(cf), "--timeout", str(timeout_ms)],
                timeout=max(90, int(timeout_ms // 1000) + 30),
            )
        if not res.get("ok"):
            return None
        val = res.get("value")
        return val if isinstance(val, dict) else None
    except Exception:
        return None
    finally:
        if should_close:
            _close_lceda_session(bin_path, sid)


def _search_syslib_parts_batch_live(
    queries: list[str],
    *,
    limit: int = 12,
    timeout_ms: int = 120_000,
) -> dict[str, list[dict[str, Any]]] | None:
    """Execute multiple EasyEDA Pro `SYS_LIB` device searches inside ONE single headless CLI session."""
    clean_queries = [str(q).strip() for q in (queries or []) if str(q).strip()]
    if not clean_queries:
        return {}
    bin_path = _find_lceda_cli_bin()
    if not bin_path:
        return None
    sid, should_close, err = _open_workspace_session(bin_path, isolate=True)
    if err or not sid:
        return None

    lim = max(1, min(int(limit or 12), 30))
    js_body = f"""
'use strict';
async function try2(fn) {{
  let last;
  for (let i = 0; i < 3; i += 1) {{
    try {{ return await fn(); }} catch (e) {{ last = e; await new Promise((r) => setTimeout(r, 800)); }}
  }}
  throw last;
}}
const sys = await eda.lib_LibrariesList.getSystemLibraryUuid();
await eda.lib_LibrariesList.getAllLibrariesList().catch(() => {{}});
try {{ await eda.lib_Device.searchByProperties({{ supplierId: 'C7950' }}, sys, undefined, undefined, 1, 1); }} catch (e) {{ /* warm-up */ }}

const queries = {json.dumps(clean_queries, ensure_ascii=False)};
const lim = {lim};
const results = {{}};

for (const q of queries) {{
  try {{
    const isLcsc = /^C\\d{{3,12}}$/i.test(q);
    const lcscUp = isLcsc ? q.toUpperCase() : '';
    let items = [];
    if (lcscUp) {{
      items = await try2(() => eda.lib_Device.searchByProperties({{ supplierId: lcscUp }}, sys, undefined, undefined, Math.min(lim, 10), 1)).catch(() => []);
      if ((!items || !items.length) && typeof eda.lib_Device.getByLcscIds === 'function') {{
        let r = await try2(() => eda.lib_Device.getByLcscIds([lcscUp], sys, true)).catch(() => null);
        if (!r || (Array.isArray(r) && !r.length)) {{
          r = await try2(() => eda.lib_Device.getByLcscIds(lcscUp, sys, true)).catch(() => null);
        }}
        items = Array.isArray(r) ? r : (r ? [r] : []);
      }}
    }}
    if (!items || !items.length) {{
      items = await try2(() => eda.lib_Device.search(q, sys, undefined, undefined, lim, 1)).catch(() => []);
      if ((!items || !items.length) && !lcscUp && q.includes(' ')) {{
        const firstTok = q.split(/\\s+/)[0];
        if (firstTok && firstTok.length >= 3) {{
          items = await try2(() => eda.lib_Device.search(firstTok, sys, undefined, undefined, lim, 1)).catch(() => []);
        }}
      }}
    }}
    results[q] = (items || []).slice(0, lim).map((x) => {{
      const op = (x && typeof x.otherProperty === 'object' && x.otherProperty) ? x.otherProperty : {{}};
      return {{
        supplierId: op['Supplier Part'] || x.supplierId || '',
        manufacturerPart: op['Manufacturer Part'] || x.manufacturerPart || x.name || '',
        name: x.name || op['Manufacturer Part'] || '',
        uuid: x.uuid || '',
        libraryUuid: x.libraryUuid || sys,
        footprintName: x.footprintName || op['Supplier Footprint'] || '',
        symbolName: x.symbolName || '',
        description: x.description || op.Description || '',
      }};
    }});
  }} catch (e) {{
    results[q] = [];
  }}
}}
return results;
"""
    try:
        with tempfile.TemporaryDirectory() as td:
            cf = Path(td) / "search_parts_batch.js"
            cf.write_text(js_body, encoding="utf-8")
            res = _run_lceda_cli(
                bin_path,
                ["invoke", "--session", str(sid), "--code-file", str(cf), "--timeout", str(timeout_ms)],
                timeout=max(90, int(timeout_ms // 1000) + 30),
            )
        if not res.get("ok"):
            return None
        val = res.get("value")
        return val if isinstance(val, dict) else None
    except Exception:
        return None
    finally:
        if should_close:
            _close_lceda_session(bin_path, sid)


def _rank_search_items(items: list[dict[str, Any]], q_eff: str, package_filter: str | None = None) -> None:
    req_smd_m = re.search(r"\b(0201|0402|0603|0805|1206|1210)\b", f"{q_eff} {package_filter or ''}")
    req_smd = req_smd_m.group(1) if req_smd_m else ""

    def _sort_rank(it: dict[str, Any]) -> tuple[int, int, int, int]:
        sup_u = str(it.get("lcsc") or "").upper()
        is_c99 = 1 if re.match(r"^C99\d{6,}$", sup_u) else 0
        fp_u = str(it.get("footprint") or "").upper()
        pkg_pen = 0
        if req_smd:
            if req_smd in fp_u:
                pkg_pen = 0
            elif "-TH" in fp_u or "AXIAL" in fp_u or "0201" in fp_u:
                pkg_pen = 2
            else:
                pkg_pen = 1
        src_rank = 0 if it.get("source") in {"curated_verified", "verified_pinout_catalog"} else 1
        basic_rank = 0 if it.get("basic") else 1
        return (is_c99, pkg_pen, src_rank, basic_rank)

    items.sort(key=_sort_rank)
    for it in items:
        if it.get("category") in {"resistor", "capacitor", "inductor", "diode", "led", "fuse"} or it.get("pinCount") == 2:
            it.setdefault("pinNote", "2-pin passive (pins 1 & 2) — no need to call eda_lcsc_pins")


def _collect_local_search_items(
    q_eff: str,
    *,
    category: str | None = None,
    basic_only: bool = False,
) -> tuple[list[dict[str, Any]], set[str]]:
    local_matches = search_standard_parts(q_eff, category=category, basic_only=basic_only)
    seen_keys: set[str] = set()
    items: list[dict[str, Any]] = []

    for pt in local_matches:
        key = (str(pt.get("lcsc") or "") or str(pt.get("mpn") or "")).upper()
        if key:
            seen_keys.add(key)
        pin_entry = find_verified_device_pinout(str(pt.get("lcsc") or pt.get("mpn") or ""))
        items.append(
            {
                **pt,
                "hasVerifiedPinout": pin_entry is not None,
                "pinCount": len(pin_entry.get("pins") or []) if pin_entry else (2 if pt.get("category") in {"resistor", "capacitor", "inductor", "diode"} else None),
                "source": "curated_verified",
            }
        )

    if not basic_only:
        ql = q_eff.lower()
        for dev in load_verified_ic_pinouts().get("devices") or []:
            key = (str(dev.get("lcsc") or "") or str(dev.get("mpn") or "")).upper()
            if key in seen_keys:
                continue
            if category and str(dev.get("category") or "").lower() != category.lower():
                continue
            hay = " ".join([str(dev.get("mpn", "")), str(dev.get("lcsc", "")), str(dev.get("description", "")), " ".join(dev.get("aliases") or [])]).lower()
            if not ql or ql in hay:
                seen_keys.add(key)
                items.append(
                    {
                        "id": f"verified.{str(dev.get('mpn', '')).lower()}",
                        "category": dev.get("category", "ic"),
                        "value": dev.get("mpn"),
                        "mpn": dev.get("mpn"),
                        "lcsc": dev.get("lcsc"),
                        "deviceUuid": dev.get("uuid", ""),
                        "footprint": dev.get("footprintName", ""),
                        "basic": False,
                        "hasVerifiedPinout": True,
                        "pinCount": len(dev.get("pins") or []),
                        "notes": dev.get("description", ""),
                        "source": "verified_pinout_catalog",
                    }
                )
    return items, seen_keys


def _append_live_raw_search_items(
    items: list[dict[str, Any]],
    seen_keys: set[str],
    raw_items: list[dict[str, Any]],
    *,
    category: str | None = None,
    prefer_live_override: bool = False,
) -> None:
    index_by_key = {
        (str(it.get("lcsc") or "") or str(it.get("mpn") or "")).upper(): idx
        for idx, it in enumerate(items)
        if (it.get("lcsc") or it.get("mpn"))
    }
    for raw in raw_items or []:
        if not isinstance(raw, dict):
            continue
        sup = str(raw.get("supplierId") or raw.get("lcsc") or "")
        mpn = str(raw.get("manufacturerPart") or raw.get("mpn") or raw.get("name") or "")
        key = (sup or mpn).upper()
        is_c99 = bool(re.match(r"^C99\d{6,}$", sup.upper()))
        entry: dict[str, Any] = {
            "id": f"syslib.{sup.lower() or mpn.lower()}",
            "category": category or "sys_lib",
            "value": mpn,
            "mpn": mpn,
            "lcsc": sup,
            "deviceUuid": raw.get("uuid", ""),
            "libraryUuid": raw.get("libraryUuid", "0819f05c4eef4c71ace90d822a990e87"),
            "footprint": raw.get("footprintName", ""),
            "symbolName": raw.get("symbolName", ""),
            "basic": False,
            "hasVerifiedPinout": True,
            "notes": raw.get("description", ""),
            "source": "easyeda_sys_lib_live",
        }
        if is_c99:
            entry["nonStandardPrivateCode"] = True
            entry["warning"] = "Non-standard C99* private code — prefer a standard LCSC stock code if available"
        if key and key in seen_keys:
            if prefer_live_override and not is_c99 and key in index_by_key:
                existing = items[index_by_key[key]]
                if existing.get("source") != "curated_verified":
                    items[index_by_key[key]] = {**existing, **entry, "basic": bool(existing.get("basic"))}
                elif entry.get("deviceUuid") and not existing.get("deviceUuid"):
                    existing["deviceUuid"] = entry["deviceUuid"]
            continue
        if key:
            seen_keys.add(key)
            index_by_key[key] = len(items)
        items.append(entry)


def lcsc_search_parts(
    query: str = "",
    *,
    lcsc: str | None = None,
    category: str | None = None,
    package_filter: str | None = None,
    basic_only: bool = False,
    live: bool = False,
    limit: int = 12,
) -> dict[str, Any]:
    """Search verified standard parts + pinout catalog, optionally querying live EasyEDA Pro `SYS_LIB`.

    When `live=True`, bypasses stale offline search caches and queries live EasyEDA Pro `SYS_LIB` first,
    falling back gracefully to cached/local entries only if live discovery is unavailable.
    """
    q_eff = (lcsc or query or "").strip()
    items, seen_keys = _collect_local_search_items(q_eff, category=category, basic_only=basic_only)

    live_used = False
    live_error: Any = None
    fetch_limit = min(30, max(limit * 3, 15)) if package_filter else max(1, min(limit, 30))

    if live and not basic_only:
        cache_file = Path.home() / ".agent-eda-cache" / "syslib_search_cache.json"
        cache_key = f"LCSC:{lcsc.strip().upper()}" if lcsc else f"Q:{q_eff.lower()}:{fetch_limit}"
        search_cache: dict[str, Any] = {}
        try:
            if cache_file.is_file():
                search_cache = json.loads(cache_file.read_text(encoding="utf-8"))
        except Exception:
            search_cache = {}

        raw_items: list[dict[str, Any]] | None = None
        bridge = get_live_jlc_bridge()
        if bridge is not None:
            try:
                rpc_s = bridge(
                    "jlc_search",
                    {"query": q_eff, "lcsc": lcsc.strip().upper() if lcsc else "", "limit": fetch_limit},
                    10.0,
                )
            except Exception as exc:
                rpc_s = None
                live_error = str(exc)[:180]
            if isinstance(rpc_s, dict) and rpc_s.get("ok") and isinstance(rpc_s.get("items"), list):
                live_used = True
                raw_items = [
                    {
                        "supplierId": r.get("lcsc") or r.get("supplierId") or "",
                        "manufacturerPart": r.get("mpn") or r.get("name") or "",
                        "name": r.get("name") or r.get("mpn") or "",
                        "uuid": r.get("uuid") or "",
                        "libraryUuid": r.get("libraryUuid") or "0819f05c4eef4c71ace90d822a990e87",
                        "footprintName": r.get("footprintName") or "",
                        "symbolName": r.get("symbolName") or "",
                        "description": r.get("description") or "",
                    }
                    for r in rpc_s["items"]
                    if isinstance(r, dict)
                ]
        if raw_items is None:
            args_cmd = ["search", "--lcsc", lcsc.strip()] if lcsc else ["search", "--q", q_eff, "--limit", str(fetch_limit)]
            res = run_eprj3_script("eda", args_cmd)
            payload = res.get("data") if isinstance(res.get("data"), dict) else {}
            if res["ok"] and payload.get("ok") and isinstance(payload.get("value"), dict):
                live_used = True
                raw_items = list(payload["value"].get("items") or [])
                if not raw_items and not lcsc and " " in q_eff:
                    first_tok = q_eff.split()[0]
                    if len(first_tok) >= 3:
                        res2 = run_eprj3_script("eda", ["search", "--q", first_tok, "--limit", str(fetch_limit)])
                        pay2 = res2.get("data") if isinstance(res2.get("data"), dict) else {}
                        if res2["ok"] and pay2.get("ok") and isinstance(pay2.get("value"), dict):
                            raw_items = list(pay2["value"].get("items") or [])
            else:
                live_error = payload.get("error") or res.get("stderr") or live_error or "Live EasyEDA client search unavailable"

        if live_used and raw_items is not None:
            try:
                cache_file.parent.mkdir(parents=True, exist_ok=True)
                search_cache[cache_key] = raw_items
                cache_file.write_text(json.dumps(search_cache, ensure_ascii=False), encoding="utf-8")
            except Exception:
                pass
        elif raw_items is None and cache_key in search_cache and isinstance(search_cache[cache_key], list):
            # Graceful fallback to cached search snapshot only when live query was unavailable
            raw_items = search_cache[cache_key]

        if raw_items:
            _append_live_raw_search_items(
                items,
                seen_keys,
                raw_items,
                category=category,
                prefer_live_override=live_used,
            )

    if package_filter:
        items = [it for it in items if _matches_package_filter(it, package_filter)]
    if basic_only:
        items = [it for it in items if it.get("basic")]

    _rank_search_items(items, q_eff, package_filter=package_filter)
    sliced = items[: max(1, int(limit))]
    out: dict[str, Any] = {
        "ok": True,
        "query": q_eff,
        "count": len(sliced),
        "live_queried": live_used,
        "live_error": live_error,
        "items": sliced,
    }
    if package_filter:
        out["package_filter"] = package_filter
    if basic_only:
        out["basic_only"] = True
    return out


def lcsc_search_parts_batch(
    queries: list[str],
    *,
    live: bool = True,
    package_filter: str | None = None,
    basic_only: bool = False,
    category: str | None = None,
    limit: int = 10,
    timeout_ms: int = 120_000,
) -> dict[str, Any]:
    """Search multiple queries/LCSC codes in ONE single EasyEDA Pro bridge session with graceful fallback."""
    t0 = time.monotonic()
    clean_queries: list[str] = []
    seen_q: set[str] = set()
    for raw_q in queries or []:
        qs = str(raw_q or "").strip()
        if qs and qs.lower() not in seen_q:
            seen_q.add(qs.lower())
            clean_queries.append(qs)

    fetch_limit = min(30, max(int(limit) * 3, 15)) if package_filter else max(1, min(int(limit), 30))
    live_map: dict[str, list[dict[str, Any]]] = {}
    live_queried = False
    bridge_used = False
    session_count = 0
    batch_live_error: str | None = None

    if live and not basic_only and clean_queries:
        bridge = get_live_jlc_bridge()
        remaining = list(clean_queries)
        if bridge is not None:
            rpc_queries = [
                {
                    "idx": idx,
                    "query": q,
                    "lcsc": q.upper() if (q.upper().startswith("C") and q[1:].isdigit()) else "",
                    "need_pins": False,
                    "limit": fetch_limit,
                }
                for idx, q in enumerate(clean_queries)
            ]
            try:
                rpc_res = bridge("jlc_batch_resolve", {"queries": rpc_queries, "limit": fetch_limit}, 20.0)
            except Exception as exc:
                rpc_res = None
                batch_live_error = str(exc)[:180]
            if isinstance(rpc_res, dict) and rpc_res.get("ok"):
                bridge_used = True
                live_queried = True
                session_count = 1
                rows_by_idx = {
                    int(r["idx"]): r
                    for r in (rpc_res.get("results") or [])
                    if isinstance(r, dict) and r.get("idx") is not None
                }
                remaining = []
                for idx, q in enumerate(clean_queries):
                    row = rows_by_idx.get(idx)
                    if row and row.get("ok") and isinstance(row.get("items"), list):
                        live_map[q] = list(row["items"])
                    else:
                        remaining.append(q)

        if remaining and not bridge_used:
            cli_batch = _search_syslib_parts_batch_live(remaining, limit=fetch_limit, timeout_ms=timeout_ms)
            if cli_batch is not None:
                live_queried = True
                session_count = max(session_count, 1)
                for q in remaining:
                    if isinstance(cli_batch.get(q), list):
                        live_map[q] = list(cli_batch[q])
            else:
                batch_live_error = batch_live_error or "Live EasyEDA client batch search unavailable"

    # Update disk search cache for live hits
    cache_file = Path.home() / ".agent-eda-cache" / "syslib_search_cache.json"
    search_cache: dict[str, Any] = {}
    try:
        if cache_file.is_file():
            search_cache = json.loads(cache_file.read_text(encoding="utf-8"))
    except Exception:
        search_cache = {}
    if live_map:
        try:
            cache_changed = False
            for q, raws in live_map.items():
                if not raws:
                    continue
                is_lcsc_q = q.upper().startswith("C") and q[1:].isdigit()
                ck = f"LCSC:{q.upper()}" if is_lcsc_q else f"Q:{q.lower()}:{fetch_limit}"
                search_cache[ck] = raws
                cache_changed = True
            if cache_changed:
                cache_file.parent.mkdir(parents=True, exist_ok=True)
                cache_file.write_text(json.dumps(search_cache, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    results_list: list[dict[str, Any]] = []
    by_query: dict[str, dict[str, Any]] = {}
    for q in clean_queries:
        items, seen_keys = _collect_local_search_items(q, category=category, basic_only=basic_only)
        q_live_used = q in live_map
        q_raws = live_map.get(q)
        if q_raws is None and live and not basic_only:
            is_lcsc_q = q.upper().startswith("C") and q[1:].isdigit()
            ck = f"LCSC:{q.upper()}" if is_lcsc_q else f"Q:{q.lower()}:{fetch_limit}"
            if isinstance(search_cache.get(ck), list):
                q_raws = search_cache[ck]
        if q_raws:
            _append_live_raw_search_items(
                items,
                seen_keys,
                q_raws,
                category=category,
                prefer_live_override=q_live_used,
            )
        if package_filter:
            items = [it for it in items if _matches_package_filter(it, package_filter)]
        if basic_only:
            items = [it for it in items if it.get("basic")]
        _rank_search_items(items, q, package_filter=package_filter)
        sliced = items[: max(1, int(limit))]
        entry_res: dict[str, Any] = {
            "ok": True,
            "query": q,
            "count": len(sliced),
            "live_queried": q_live_used,
            "live_error": None if q_live_used else (batch_live_error if (live and not basic_only) else None),
            "items": sliced,
        }
        if package_filter:
            entry_res["package_filter"] = package_filter
        results_list.append(entry_res)
        by_query[q] = entry_res

    return {
        "ok": True,
        "count": len(clean_queries),
        "live_queried": live_queried,
        "session_count": session_count,
        "bridge_used": bridge_used,
        "package_filter": package_filter,
        "basic_only": basic_only,
        "limit": limit,
        "live_error": batch_live_error,
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
        "results": results_list,
        "by_query": by_query,
    }


def _pins_cache_path() -> Path:
    return Path.home() / ".agent-eda-cache" / "syslib_pins_cache.json"


def _load_pins_cache() -> dict[str, Any]:
    p = _pins_cache_path()
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_pins_cache(cache: dict[str, Any]) -> None:
    p = _pins_cache_path()
    try:
        _atomic_write_text(p, json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


_PKG_ENVELOPE_EST_TABLE_MIL: tuple[tuple[re.Pattern[str], tuple[float, float], tuple[float, float]], ...] = (
    (re.compile(r"(?:^|[RCFL_\-])01005(?:\b|_)", re.I), (15.7, 7.9), (20.0, 9.0)),
    (re.compile(r"(?:^|[RCFL_\-])0201(?:\b|_)", re.I), (23.6, 11.8), (49.0, 30.8)),
    (re.compile(r"(?:^|[RCFL_\-])0402(?:\b|_)", re.I), (39.4, 19.7), (68.8, 39.3)),
    (re.compile(r"(?:^|[RCFL_\-])0603(?:\b|_)", re.I), (63.0, 31.5), (92.0, 48.0)),
    (re.compile(r"(?:^|[RCFL_\-])0805(?:\b|_)", re.I), (78.7, 49.2), (114.0, 66.0)),
    (re.compile(r"(?:^|[RCFL_\-])1206(?:\b|_)", re.I), (126.0, 63.0), (160.0, 78.0)),
    (re.compile(r"(?:^|[RCFL_\-])1210(?:\b|_)", re.I), (126.0, 98.4), (160.0, 112.0)),
    (re.compile(r"DFN[-_]?1006", re.I), (39.4, 23.6), (48.0, 30.0)),
    (re.compile(r"SOD[-_]?323", re.I), (66.9, 49.2), (108.0, 56.0)),
    (re.compile(r"SOD[-_]?123", re.I), (106.3, 63.0), (152.0, 72.0)),
    (re.compile(r"SOT[-_]?23[-_]?[56]", re.I), (114.2, 63.0), (122.0, 118.0)),
    (re.compile(r"SOT[-_]?23", re.I), (114.2, 51.2), (122.0, 102.0)),
    (re.compile(r"SOIC[-_]?8", re.I), (208.7, 208.7), (215.0, 260.0)),
    (re.compile(r"MSOP[-_]?10", re.I), (118.1, 118.1), (124.0, 150.0)),
)


def estimate_ipc_envelope_for_footprint(footprint_name: str | None) -> dict[str, Any]:
    """Return an honest `estimated_ipc_package` local envelope (or UNMEASURED if unknown)."""
    fp = str(footprint_name or "").strip()
    for pat, (bw, bh), (sw, sh) in _PKG_ENVELOPE_EST_TABLE_MIL:
        if pat.search(fp):
            return {
                "body_bbox_local_mil": [round(-0.5 * bw, 2), round(-0.5 * bh, 2), round(0.5 * bw, 2), round(0.5 * bh, 2)],
                "silk_bbox_local_mil": [round(-0.5 * sw, 2), round(-0.5 * sh, 2), round(0.5 * sw, 2), round(0.5 * sh, 2)],
                "origin_to_edge_mil": {
                    "left": round(0.5 * bw, 2),
                    "right": round(0.5 * bw, 2),
                    "bottom": round(0.5 * bh, 2),
                    "top": round(0.5 * bh, 2),
                },
                "envelope_source": "estimated_ipc_package",
            }
    return {
        "body_bbox_local_mil": None,
        "silk_bbox_local_mil": None,
        "origin_to_edge_mil": None,
        "envelope_source": "UNMEASURED",
    }


def _build_live_pin_response(ident: str, val_raw: dict[str, Any], source_tag: str) -> dict[str, Any]:
    pins_merged, sub_parts_sum, mp_warns = _merge_syslib_multipart_pins(val_raw)
    fp_obj = val_raw.get("footprint") if isinstance(val_raw.get("footprint"), dict) else {}
    meta = _extract_catalog_metadata(val_raw, fp_obj)
    all_warns = list(mp_warns)
    for wm in meta["warnings"]:
        if wm not in all_warns:
            all_warns.append(wm)
    p_cnt = len(pins_merged) if pins_merged else int(val_raw.get("pinCount", 0) or 0)
    res_obj: dict[str, Any] = {
        "ok": True,
        "source": source_tag,
        "mpn": meta["mpn"] or val_raw.get("device") or val_raw.get("name") or ident,
        "lcsc": meta["lcsc"] or val_raw.get("lcsc") or "",
        "symbolName": str(val_raw.get("symbolName") or ""),
        "footprintName": meta["footprintName"],
        "footprint_title": meta["footprint_title"],
        "manufacturer": meta["manufacturer"],
        "description": meta["description"],
        "supplierFootprint": meta["supplierFootprint"],
        "otherProperty": meta["otherProperty"],
        "pin_count": p_cnt,
        "pinCount": p_cnt,
        "pins": pins_merged,
        **estimate_ipc_envelope_for_footprint(meta["footprint_title"] or meta["footprintName"] or meta["supplierFootprint"]),
    }
    if sub_parts_sum:
        res_obj["sub_parts"] = sub_parts_sum
        res_obj["subParts"] = sub_parts_sum
        res_obj["unit_count"] = len(sub_parts_sum)
    if all_warns:
        res_obj["warnings"] = all_warns
        res_obj["warning"] = all_warns[0]
    return res_obj


def _lookup_2pin_passive_fastpath(ident: str) -> dict[str, Any] | None:
    from .parts_catalog import _load_merged_catalog_parts

    ident_up = ident.upper()
    for pt in _load_merged_catalog_parts():
        if (
            str(pt.get("lcsc") or "").upper() == ident_up
            or str(pt.get("mpn") or "").upper() == ident_up
        ):
            cat = str(pt.get("category") or "").lower()
            fp_norm = str(pt.get("footprint") or "").strip().upper()
            meta_txt = f"{pt.get('mpn') or ''} {pt.get('notes') or ''}".upper()
            pin_cnt_hint = pt.get("pinCount")
            is_std_2pin_smd = bool(re.fullmatch(r"[RCL]?_?(?:0201|0402|0603|0805|1206|1210)", fp_norm))
            if (
                cat in {"resistor", "capacitor", "inductor"}
                and is_std_2pin_smd
                and (pin_cnt_hint is None or int(pin_cnt_hint) == 2)
                and "ARRAY" not in meta_txt
                and "NETWORK" not in meta_txt
            ):
                return {
                    "ok": True,
                    "source": "standard_2pin_passive_fastpath",
                    "mpn": pt.get("mpn") or ident,
                    "lcsc": pt.get("lcsc") or ident,
                    "footprintName": pt.get("footprint") or "",
                    "pin_count": 2,
                    "pinCount": 2,
                    "pins": [{"num": "1", "name": "1", "side": "left"}, {"num": "2", "name": "2", "side": "right"}],
                    **estimate_ipc_envelope_for_footprint(pt.get("footprint")),
                }
    return None


def _snapshot_pin_response(cached: dict[str, Any], *, source: str) -> dict[str, Any]:
    fp_hint = cached.get("footprintName") or cached.get("autoFootprint") or ""
    return {
        "ok": True,
        "source": source,
        "mpn": cached["mpn"],
        "lcsc": cached.get("lcsc"),
        "deviceUuid": cached.get("uuid"),
        "footprintName": cached.get("footprintName"),
        "autoFootprint": cached.get("autoFootprint"),
        "pin_count": len(cached.get("pins") or []),
        "pinCount": len(cached.get("pins") or []),
        "pins": cached.get("pins") or [],
        **estimate_ipc_envelope_for_footprint(fp_hint),
    }


def lcsc_get_pins(identifier: str, *, live: bool = False) -> dict[str, Any]:
    """Return authoritative physical pin numbers & names for a component (`Cxxxx` or MPN).

    When `live=True`, explicit LCSC C-codes and hydrated snapshots bypass stale offline snapshots and query
    live EasyEDA Pro `SYS_LIB` first, falling back gracefully to offline snapshots if live is unavailable.
    """
    ident = (identifier or "").strip()
    if not ident:
        return {"ok": False, "error": "Component identifier (LCSC C-code or MPN) is required"}

    ident_up = ident.upper()
    is_explicit_lcsc = ident_up.startswith("C") and ident_up[1:].isdigit()
    builtin_cached = find_verified_device_pinout(ident, include_hydrated=False)
    cached = find_verified_device_pinout(ident, include_hydrated=True)
    cached_lcsc = str((cached or {}).get("lcsc") or "").upper()
    builtin_lcsc = str((builtin_cached or {}).get("lcsc") or "").upper()

    if not live:
        if cached is not None:
            return _snapshot_pin_response(cached, source="verified_sys_lib_snapshot")
        fast_2p = _lookup_2pin_passive_fastpath(ident)
        if fast_2p is not None:
            return fast_2p
        pcache = _load_pins_cache()
        if ident_up in pcache and isinstance(pcache[ident_up], dict):
            return dict(pcache[ident_up])
    elif (not is_explicit_lcsc) and builtin_cached is not None and not re.match(r"^C99\d{6,}$", builtin_lcsc):
        # Built-in verified MPN snapshots (e.g. ESP32-P4NRW32 -> C22387510) stay immune to C99* community clones
        return _snapshot_pin_response(builtin_cached, source="verified_sys_lib_snapshot")

    pcache = _load_pins_cache()

    # Fast path: live companion plugin reverse-RPC (~200 ms, stays in Full Online mode!)
    bridge = get_live_jlc_bridge()
    if bridge is not None:
        try:
            rpc_p = bridge(
                "jlc_batch_resolve",
                {"queries": [{"idx": 0, "query": ident, "lcsc": ident_up if is_explicit_lcsc else "", "need_pins": True, "limit": 3}], "limit": 3},
                12.0,
            )
        except Exception:
            rpc_p = None
        if isinstance(rpc_p, dict) and rpc_p.get("ok"):
            rows_p = rpc_p.get("results") or []
            if rows_p and isinstance(rows_p[0], dict) and rows_p[0].get("ok") and (rows_p[0].get("items") or []):
                top_p = rows_p[0]["items"][0]
                out_p = _build_live_pin_response(ident, top_p, "easyeda_plugin_live_rpc")
                mp_incomplete_p = any("may be incomplete" in str(w) for w in (out_p.get("warnings") or []))
                if out_p["pins"] and not mp_incomplete_p:
                    vdev_p = convert_plugin_jlc_item_to_verified_device(top_p, allow_missing_pads=True)
                    if vdev_p is not None:
                        hyd_path = save_hydrated_device_pinout(vdev_p)
                        written_p = [str(hyd_path)]
                        if has_valid_syslib_symbol_geometry(_build_syslib_geo_cache_entry(vdev_p).get("symbol")):
                            written_p.append(str(get_syslib_geo_cache_path()))
                        out_p["caches_written"] = written_p
                    pcache[ident_up] = out_p
                    if out_p["lcsc"]:
                        pcache[out_p["lcsc"].upper()] = out_p
                    _save_pins_cache(pcache)
                    return out_p

    # Direct headless EasyEDA Pro SYS_LIB multi-part enumerator (handles sub-parts 2..N + full metadata)
    mp_raw = _fetch_syslib_device_multipart_live(ident)
    val: dict[str, Any] | None = mp_raw if isinstance(mp_raw, dict) else None
    payload: dict[str, Any] = {}
    res: dict[str, Any] = {"ok": False, "stderr": ""}
    if val is None:
        flag = "--lcsc" if is_explicit_lcsc else "--q"
        res = run_eprj3_script("eda", ["pins", flag, ident])
        payload = res.get("data") if isinstance(res.get("data"), dict) else {}
        if res["ok"] and payload.get("ok") and isinstance(payload.get("value"), dict):
            val = payload["value"]

    if val is not None:
        out_res = _build_live_pin_response(ident, val, "easyeda_sys_lib_live")
        if re.match(r"^C99\d{6,}$", str(out_res.get("lcsc") or "").upper()) and cached is not None and not re.match(r"^C99\d{6,}$", cached_lcsc):
            return _snapshot_pin_response(cached, source="verified_sys_lib_snapshot")
        if out_res.get("pins"):
            raw_for_dev = dict(val)
            if not raw_for_dev.get("symbol"):
                raw_for_dev["symbol"] = {"pins": out_res["pins"]}
            if not raw_for_dev.get("name"):
                raw_for_dev["name"] = out_res["mpn"]
            if not raw_for_dev.get("supplierId") and out_res["lcsc"]:
                raw_for_dev["supplierId"] = out_res["lcsc"]
            dev_hyd = convert_resolved_syslib_to_verified_device(raw_for_dev, allow_missing_pads=True)
            if dev_hyd is not None:
                hyd_p = save_hydrated_device_pinout(dev_hyd)
                written_h = [str(hyd_p)]
                if has_valid_syslib_symbol_geometry(_build_syslib_geo_cache_entry(dev_hyd).get("symbol")):
                    written_h.append(str(get_syslib_geo_cache_path()))
                out_res["caches_written"] = written_h
            pcache = _load_pins_cache()
            pcache[ident_up] = out_res
            if out_res.get("lcsc"):
                pcache[str(out_res["lcsc"]).upper()] = out_res
            _save_pins_cache(pcache)
            return out_res

    # Fallback to snapshot / 2-pin fastpath / disk cache if live client wasn't running
    if cached is not None:
        return _snapshot_pin_response(cached, source="verified_sys_lib_snapshot_fallback")
    fast_2p_fb = _lookup_2pin_passive_fastpath(ident)
    if fast_2p_fb is not None:
        return fast_2p_fb
    if ident_up in pcache and isinstance(pcache[ident_up], dict):
        fb = dict(pcache[ident_up])
        fb["source"] = str(fb.get("source") or "disk_cache") + "_fallback"
        return fb

    return {
        "ok": False,
        "identifier": ident,
        "error": payload.get("error") or res.get("stderr") or f"Pinout not found in verified snapshot or live client for '{ident}'",
    }


def lcsc_get_pins_batch(
    lcsc_codes: list[str],
    *,
    live: bool = True,
    cache_path: Path | None = None,
    geo_cache_path: Path | None = None,
    timeout_ms: int = 120_000,
) -> dict[str, Any]:
    """Resolve physical pinouts for multiple LCSC codes/MPNs in ONE single EasyEDA Pro bridge session.

    When `live=True`, bypasses stale offline snapshots and queries live `SYS_LIB` in a single batched
    session (plugin RPC or headless CLI), with graceful per-item fallback to offline verified snapshots.
    """
    t0 = time.monotonic()
    clean_codes: list[str] = []
    seen_codes: set[str] = set()
    for raw_c in lcsc_codes or []:
        cs = str(raw_c or "").strip()
        if cs and cs.upper() not in seen_codes:
            seen_codes.add(cs.upper())
            clean_codes.append(cs)

    results_by_code: dict[str, dict[str, Any]] = {}
    live_queried = False
    bridge_used = False
    session_count = 0
    batch_error: str | None = None
    pcache = _load_pins_cache()
    pcache_dirty = False

    def _persist_live_item(ident: str, raw_val: dict[str, Any], source_tag: str, *, from_plugin: bool = False) -> dict[str, Any]:
        nonlocal pcache_dirty
        out_item = _build_live_pin_response(ident, raw_val, source_tag)
        if not out_item.get("pins"):
            out_item["ok"] = False
            out_item["error"] = "Live SYS_LIB response returned 0 symbol pins; cache write skipped."
            return out_item
        cached_snap = find_verified_device_pinout(ident, include_hydrated=True, cache_path=cache_path)
        cached_lcsc = str((cached_snap or {}).get("lcsc") or "").upper()
        if (
            re.match(r"^C99\d{6,}$", str(out_item.get("lcsc") or "").upper())
            and cached_snap is not None
            and not re.match(r"^C99\d{6,}$", cached_lcsc)
        ):
            return _snapshot_pin_response(cached_snap, source="verified_sys_lib_snapshot")
        if from_plugin:
            dev_h = convert_plugin_jlc_item_to_verified_device(raw_val, allow_missing_pads=True)
        else:
            raw_copy = dict(raw_val)
            if not raw_copy.get("symbol"):
                raw_copy["symbol"] = {"pins": out_item["pins"]}
            if not raw_copy.get("name"):
                raw_copy["name"] = out_item["mpn"]
            if not raw_copy.get("supplierId") and out_item["lcsc"]:
                raw_copy["supplierId"] = out_item["lcsc"]
            dev_h = convert_resolved_syslib_to_verified_device(raw_copy, allow_missing_pads=True)
        if dev_h is not None:
            hyd_p = save_hydrated_device_pinout(dev_h, cache_path=cache_path, geo_cache_path=geo_cache_path)
            written = [str(hyd_p)]
            if has_valid_syslib_symbol_geometry(_build_syslib_geo_cache_entry(dev_h).get("symbol")):
                written.append(str(geo_cache_path or get_syslib_geo_cache_path()))
            out_item["caches_written"] = written
        pcache[ident.upper()] = out_item
        if out_item.get("lcsc"):
            pcache[str(out_item["lcsc"]).upper()] = out_item
        pcache_dirty = True
        return out_item

    if live and clean_codes:
        remaining = list(clean_codes)
        bridge = get_live_jlc_bridge()
        if bridge is not None:
            rpc_queries = [
                {
                    "idx": idx,
                    "query": code,
                    "lcsc": code.upper() if (code.upper().startswith("C") and code[1:].isdigit()) else "",
                    "need_pins": True,
                    "limit": 3,
                }
                for idx, code in enumerate(clean_codes)
            ]
            try:
                rpc_res = bridge("jlc_batch_resolve", {"queries": rpc_queries, "limit": 3}, 25.0)
            except Exception as exc:
                rpc_res = None
                batch_error = str(exc)[:180]
            if isinstance(rpc_res, dict) and rpc_res.get("ok"):
                bridge_used = True
                live_queried = True
                session_count = 1
                rows_by_idx = {
                    int(r["idx"]): r
                    for r in (rpc_res.get("results") or [])
                    if isinstance(r, dict) and r.get("idx") is not None
                }
                remaining = []
                for idx, code in enumerate(clean_codes):
                    row = rows_by_idx.get(idx)
                    cands = (row.get("items") or []) if (row and row.get("ok")) else []
                    if cands and isinstance(cands[0], dict):
                        out_p = _persist_live_item(code, cands[0], "easyeda_plugin_live_rpc", from_plugin=True)
                        mp_inc = any("may be incomplete" in str(w) for w in (out_p.get("warnings") or []))
                        if out_p.get("pins") and not mp_inc:
                            results_by_code[code] = out_p
                            continue
                    remaining.append(code)

        if remaining:
            raw_batch = _fetch_syslib_devices_multipart_batch_live(remaining, timeout_ms=timeout_ms)
            if isinstance(raw_batch, dict):
                live_queried = True
                session_count = max(session_count, 1)
                for code in remaining:
                    raw_dev = raw_batch.get(code)
                    if isinstance(raw_dev, dict) and not raw_dev.get("error"):
                        out_d = _persist_live_item(code, raw_dev, "easyeda_sys_lib_live", from_plugin=False)
                        if out_d.get("pins"):
                            results_by_code[code] = out_d
            else:
                batch_error = batch_error or "Live EasyEDA client batch pin hydration unavailable"

    if pcache_dirty:
        _save_pins_cache(pcache)

    # Graceful per-item local fallback (or direct offline path when live=False)
    ordered_results: list[dict[str, Any]] = []
    for code in clean_codes:
        item_res = results_by_code.get(code)
        if item_res is None:
            cached = find_verified_device_pinout(code, include_hydrated=True, cache_path=cache_path)
            if cached is not None:
                src = "verified_sys_lib_snapshot_fallback" if live else "verified_sys_lib_snapshot"
                item_res = _snapshot_pin_response(cached, source=src)
            else:
                fast_2p = _lookup_2pin_passive_fastpath(code)
                if fast_2p is not None:
                    item_res = fast_2p
                elif code.upper() in pcache and isinstance(pcache[code.upper()], dict):
                    item_res = dict(pcache[code.upper()])
                    if live:
                        item_res["source"] = str(item_res.get("source") or "disk_cache") + "_fallback"
                else:
                    item_res = {
                        "ok": False,
                        "identifier": code,
                        "error": batch_error or f"Pinout not found in live SYS_LIB or offline snapshot for '{code}'",
                    }
        item_res = {"identifier": code, **item_res}
        results_by_code[code] = item_res
        ordered_results.append(item_res)

    resolved_count = sum(1 for r in ordered_results if r.get("ok"))
    return {
        "ok": resolved_count > 0 or len(clean_codes) == 0,
        "count": len(clean_codes),
        "resolved_count": resolved_count,
        "failed_count": len(clean_codes) - resolved_count,
        "live_queried": live_queried,
        "session_count": session_count,
        "bridge_used": bridge_used,
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
        "results": ordered_results,
        "by_code": results_by_code,
    }


def run_client_pcb_drc(project_dir: Path, *, rebuild_pours: bool = True) -> dict[str, Any]:
    """Run EasyEDA Pro Desktop Client's native PCB DRC (`eda.pcb_Drc.check`) on a `.eprj3` folder."""
    pdir = project_dir.resolve()
    res = run_native_board_action(pdir, "pcb-drc", extra_args={"rebuildPours": rebuild_pours})
    return {
        "ok": bool(res.get("passed", False)),
        "passed": bool(res.get("passed", False)),
        "zones_total": int(res.get("zones", 0) or 0),
        "copper_regions_rebuilt": int(res.get("copperRegions", 0) or 0),
        "saved": bool(res.get("saved", False)),
        "netlist_synced": bool(res.get("netlistSynced", False)),
        "total_violations": int(res.get("totalViolations", 0) or 0),
        "groups": res.get("groups") or [],
        "error": res.get("error"),
    }


def _normalize_exported_screenshots(sdir: Path) -> list[dict[str, Any]]:
    """Unpack EasyEDA Pro ZIP-wrapped schematic PNG exports (single-bundle or per-page) into real PNG files."""
    normalized: list[dict[str, Any]] = []
    if not sdir.is_dir():
        return normalized
    bundle_zip = sdir / "_schematics_bundle.zip"
    if bundle_zip.is_file():
        try:
            with zipfile.ZipFile(bundle_zip, "r") as zf:
                png_entries = [
                    n
                    for n in zf.namelist()
                    if not n.endswith("/") and "__MACOSX" not in n and n.lower().endswith(".png")
                ]
                for idx_e, entry in enumerate(png_entries, 1):
                    cand = zf.read(entry)
                    if not cand.startswith(b"\x89PNG"):
                        continue
                    base = Path(entry).name
                    # EasyEDA Pro names entries `SCH_<Sch>_<PageIdx>-<PageName>_<YYYY-MM-DD>.png`
                    m = re.search(r"-\s*(.+?)_\d{4}-\d{2}-\d{2}\.png$", base)
                    raw_stem = m.group(1) if m else Path(base).stem
                    safe_stem = re.sub(r'[\\/:*?"<>|]+', "_", raw_stem).strip() or f"page-{idx_e}"
                    out_p = sdir / f"{safe_stem}.png"
                    out_p.write_bytes(cand)
                    normalized.append(
                        {"file": str(out_p), "size": out_p.stat().st_size, "unpacked_from_zip": True}
                    )
        except Exception:
            pass
        finally:
            bundle_zip.unlink(missing_ok=True)
        if normalized:
            return normalized
    for fpath in sorted(sdir.glob("*.png")):
        unpacked = False
        try:
            with fpath.open("rb") as fh:
                magic = fh.read(4)
            data: bytes | None = None
            if magic == b"PK\x03\x04":
                with zipfile.ZipFile(fpath, "r") as zf:
                    png_names = [
                        n
                        for n in zf.namelist()
                        if not n.endswith("/")
                        and "__MACOSX" not in n
                        and n.lower().endswith(".png")
                    ]
                    if png_names:
                        stem_low = fpath.stem.lower()
                        chosen = next(
                            (n for n in png_names if f"-{stem_low}_" in Path(n).name.lower()),
                            None,
                        )
                        if chosen is None:
                            chosen = next(
                                (n for n in png_names if stem_low in Path(n).name.lower()),
                                png_names[0],
                            )
                        cand = zf.read(chosen)
                        if cand.startswith(b"\x89PNG"):
                            data = cand
            if data is not None:
                _atomic_write_bytes(fpath, data)
                unpacked = True
        except (OSError, zipfile.BadZipFile):
            pass
        normalized.append(
            {
                "file": str(fpath),
                "size": fpath.stat().st_size if fpath.is_file() else 0,
                "unpacked_from_zip": unpacked,
            }
        )
    return normalized


def _detect_csv_encoding(raw: bytes) -> tuple[str, bool]:
    """Detect `(encoding, has_bom)` for EasyEDA Pro BOM/CPL exports (UTF-8/UTF-8-SIG/UTF-16/GB18030)."""
    if raw.startswith(b"\xef\xbb\xbf"):
        return ("utf-8-sig", True)
    if raw.startswith(b"\xff\xfe"):
        return ("utf-16-le", True)
    if raw.startswith(b"\xfe\xff"):
        return ("utf-16-be", True)
    sample = raw[:256]
    if len(sample) >= 4 and sum(1 for i in range(1, len(sample), 2) if sample[i] == 0) >= max(2, len(sample) // 8):
        return ("utf-16-le", False)
    if len(sample) >= 4 and sum(1 for i in range(0, len(sample), 2) if sample[i] == 0) >= max(2, len(sample) // 8):
        return ("utf-16-be", False)
    for enc in ("utf-8", "gb18030", "latin-1"):
        try:
            raw.decode(enc)
            return (enc, False)
        except UnicodeDecodeError:
            continue
    return ("utf-8", False)


def _decode_csv_bytes(raw: bytes) -> tuple[str, str, bool]:
    enc, has_bom = _detect_csv_encoding(raw)
    text = raw.decode(enc, errors="replace")
    if text.startswith("\ufeff"):
        text = text[1:]
    return (text, enc, has_bom)


def _encode_csv_text(text: str, enc: str, has_bom: bool) -> bytes:
    if enc == "utf-8-sig":
        return text.lstrip("\ufeff").encode("utf-8-sig")
    if enc in {"utf-16-le", "utf-16-be"} and has_bom:
        return ("\ufeff" + text.lstrip("\ufeff")).encode(enc)
    return text.encode(enc, errors="replace")


def _parse_tabular_rows_preserve(raw: bytes) -> tuple[list[str], list[list[str]], str, str, str, bool]:
    text, enc, has_bom = _decode_csv_bytes(raw)
    newline = "\r\n" if "\r\n" in text else "\n"
    first_line = next((ln for ln in text.splitlines() if ln.strip()), "")
    delim = "\t" if "\t" in first_line else ","
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delim)
    all_rows = [row for row in reader if any(cell.strip() for cell in row)]
    if not all_rows:
        return ([], [], delim, newline, enc, has_bom)
    header = [c.lstrip("\ufeff") for c in all_rows[0]]
    return (header, all_rows[1:], delim, newline, enc, has_bom)


def _find_col_idx(header: list[str], candidates: frozenset[str]) -> int | None:
    for idx, col in enumerate(header):
        norm = col.strip().lstrip("\ufeff").strip('"').strip().lower()
        if norm in candidates:
            return idx
    return None


def _parse_xlsx_first_sheet_rows(raw: bytes) -> list[list[str]]:
    """Best-effort stdlib reader for OOXML `.xlsx` BOM exports (returns [] on malformed bytes)."""
    import xml.etree.ElementTree as ET

    try:
        with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
            names = set(zf.namelist())
            sheet_name = next(
                (n for n in sorted(names) if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)),
                None,
            )
            if not sheet_name:
                return []
            shared: list[str] = []
            if "xl/sharedStrings.xml" in names:
                sroot = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                for si in sroot.iter():
                    if si.tag.endswith("}si") or si.tag == "si":
                        txt_parts = [t.text or "" for t in si.iter() if t.tag.endswith("}t") or t.tag == "t"]
                        shared.append("".join(txt_parts))
            root = ET.fromstring(zf.read(sheet_name))
            rows_out: list[list[str]] = []
            for row_el in root.iter():
                if not (row_el.tag.endswith("}row") or row_el.tag == "row"):
                    continue
                vals: list[str] = []
                for c_el in row_el:
                    if not (c_el.tag.endswith("}c") or c_el.tag == "c"):
                        continue
                    ctype = c_el.attrib.get("t", "")
                    val = ""
                    if ctype == "inlineStr":
                        val = "".join(t.text or "" for t in c_el.iter() if t.tag.endswith("}t") or t.tag == "t")
                    else:
                        v_el = next((ch for ch in c_el if ch.tag.endswith("}v") or ch.tag == "v"), None)
                        if v_el is not None and v_el.text is not None:
                            if ctype == "s":
                                try:
                                    val = shared[int(v_el.text)]
                                except (ValueError, IndexError):
                                    val = v_el.text
                            else:
                                val = v_el.text
                    vals.append(val)
                if any(v.strip() for v in vals):
                    rows_out.append(vals)
            return rows_out
    except Exception:
        return []


def _extract_bom_fitted_and_dnp_refs(bom_path: Path | None) -> tuple[set[str], set[str]]:
    """Return `(fitted_upper_refs, explicit_dnp_upper_refs)` parsed from a BOM CSV/XLSX file."""
    fitted: set[str] = set()
    dnp: set[str] = set()
    if bom_path is None or not bom_path.is_file():
        return (fitted, dnp)
    raw = bom_path.read_bytes()
    if bom_path.suffix.lower() == ".xlsx" or raw.startswith(b"PK\x03\x04"):
        xrows = _parse_xlsx_first_sheet_rows(raw)
        if not xrows:
            return (fitted, dnp)
        header, data_rows = xrows[0], xrows[1:]
    else:
        header, data_rows, _, _, _, _ = _parse_tabular_rows_preserve(raw)
    if not header:
        return (fitted, dnp)
    des_col = _find_col_idx(header, _DESIGNATOR_HEADER_KEYS)
    if des_col is None:
        return (fitted, dnp)
    fit_col = _find_col_idx(header, _BOM_FITTED_HEADER_KEYS)
    dnp_col = _find_col_idx(header, _BOM_DNP_HEADER_KEYS)
    for row in data_rows:
        if des_col >= len(row):
            continue
        refs = [r.strip().upper() for r in re.split(r"[,;\s]+", row[des_col]) if r.strip()]
        if not refs:
            continue
        is_dnp_row = False
        if fit_col is not None and fit_col < len(row):
            fv = row[fit_col].strip().lower()
            if fv in _FALSY_ATTR_VALUES:
                is_dnp_row = True
        if dnp_col is not None and dnp_col < len(row):
            dv = row[dnp_col].strip().lower()
            if dv in _TRUTHY_ATTR_VALUES:
                is_dnp_row = True
        if is_dnp_row:
            dnp.update(refs)
        else:
            fitted.update(refs)
    return (fitted, dnp)


def _extract_project_dnp_and_fitted_refs(project_dir: Path | None) -> tuple[set[str], set[str]]:
    """Scan `.esch`/`.esch2`, `.evar`, and `agent_sch_spec.json` for explicit DNP vs fitted designators."""
    dnp: set[str] = set()
    fitted: set[str] = set()
    if project_dir is None or not project_dir.is_dir():
        return (dnp, fitted)

    spec_file = project_dir / "agent_sch_spec.json"
    if spec_file.is_file():
        try:
            spec = json.loads(spec_file.read_text(encoding="utf-8-sig"))
            for pt in spec.get("parts") or []:
                if not isinstance(pt, dict):
                    continue
                ref = str(pt.get("id") or pt.get("designator") or "").strip().upper()
                if not ref:
                    continue
                if pt.get("dnp") is True or pt.get("add_into_bom") is False or pt.get("fitted") is False:
                    dnp.add(ref)
                else:
                    fitted.add(ref)
        except (OSError, json.JSONDecodeError):
            pass

    for ev in sorted(project_dir.rglob("*.evar")):
        try:
            txt = ev.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if not txt:
            continue
        try:
            obj = json.loads(txt)
            if isinstance(obj, dict) and isinstance(obj.get("dnp"), list):
                dnp.update(str(x).strip().upper() for x in obj["dnp"] if str(x).strip())
        except json.JSONDecodeError:
            for line in txt.splitlines():
                if "||" not in line:
                    continue
                _, rest = line.split("||", 1)
                try:
                    b = json.loads(rest.rstrip("|") or "{}")
                except json.JSONDecodeError:
                    continue
                if isinstance(b, dict) and (b.get("fitted") is False or b.get("addIntoBom") is False):
                    des = str(b.get("designator") or b.get("Designator") or "").strip().upper()
                    if des:
                        dnp.add(des)

    sch_files = sorted(list(project_dir.rglob("*.esch2")) + list(project_dir.rglob("*.esch")))
    for sf in sch_files:
        try:
            lines = sf.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        cur_doc_type = ""
        cur_doc_uuid = ""
        dev_add_bom: dict[str, str] = {}
        dev_dnp: dict[str, str] = {}
        comp_des: dict[str, str] = {}
        comp_dev: dict[str, str] = {}
        comp_add_bom: dict[str, str] = {}
        comp_dnp: dict[str, str] = {}
        for ln in lines:
            if "||" not in ln:
                continue
            hs, bs = ln.split("||", 1)
            try:
                h = json.loads(hs)
                b = json.loads(bs.rstrip("|") or "{}")
            except json.JSONDecodeError:
                continue
            if not isinstance(h, dict) or not isinstance(b, dict):
                continue
            ht = h.get("type")
            if ht == "DOCHEAD":
                cur_doc_type = str(b.get("docType") or "")
                cur_doc_uuid = str(b.get("uuid") or "")
            elif cur_doc_type == "DEVICE" and ht == "META" and cur_doc_uuid:
                attrs = b.get("attributes") if isinstance(b.get("attributes"), dict) else {}
                for ak, av in attrs.items():
                    akl = str(ak).strip().lower()
                    if akl == "add into bom":
                        dev_add_bom[cur_doc_uuid] = str(av).strip().lower()
                    elif akl == "dnp":
                        dev_dnp[cur_doc_uuid] = str(av).strip().lower()
            elif ht == "ATTR" and b.get("parentId"):
                pid = str(b["parentId"])
                kl = str(b.get("key") or "").strip().lower()
                val = str(b.get("value") if b.get("value") is not None else "").strip()
                if kl == "designator" and val:
                    comp_des[pid] = val.upper()
                elif kl == "device" and val:
                    comp_dev[pid] = val
                elif kl == "add into bom":
                    comp_add_bom[pid] = val.lower()
                elif kl == "dnp":
                    comp_dnp[pid] = val.lower()
        for pid, des_u in comp_des.items():
            duuid = comp_dev.get(pid, "")
            add_val = comp_add_bom.get(pid, dev_add_bom.get(duuid, ""))
            dnp_val = comp_dnp.get(pid, dev_dnp.get(duuid, ""))
            if add_val in _FALSY_ATTR_VALUES or dnp_val in _TRUTHY_ATTR_VALUES:
                dnp.add(des_u)
            elif add_val in _TRUTHY_ATTR_VALUES:
                fitted.add(des_u)
    return (dnp, fitted)


def filter_cpl_dnp_rows(
    cpl_path: Path,
    *,
    bom_path: Path | None = None,
    project_dir: Path | None = None,
    backup_name: str = "CPL_raw_with_dnp.csv",
) -> dict[str, Any]:
    """Cross-check `CPL.csv` against `BOM.*` and project DNP attributes; archive raw export if stripped."""
    raw = cpl_path.read_bytes()
    header, data_rows, delim, newline, enc, has_bom = _parse_tabular_rows_preserve(raw)
    if not header:
        return {"cpl_dnp_filtered": False, "stripped_dnp_designators": []}
    des_col = _find_col_idx(header, _DESIGNATOR_HEADER_KEYS)
    if des_col is None:
        return {
            "cpl_dnp_filtered": False,
            "stripped_dnp_designators": [],
            "cpl_filter_warning": "CPL designator column not found (expected Designator / 位号)",
        }

    bom_fitted, bom_dnp = _extract_bom_fitted_and_dnp_refs(bom_path)
    proj_dnp, proj_fitted = _extract_project_dnp_and_fitted_refs(project_dir)
    explicit_dnp = bom_dnp | proj_dnp

    kept_rows: list[list[str]] = []
    stripped_refs: list[str] = []
    for row in data_rows:
        des = row[des_col].strip() if des_col < len(row) else ""
        if not des:
            kept_rows.append(row)
            continue
        des_u = des.upper()
        is_explicit_dnp = des_u in explicit_dnp
        is_missing_from_bom = bool(
            bom_fitted
            and des_u not in bom_fitted
            and des_u not in proj_fitted
            and not _IGNORED_MECH_REF_RE.match(des)
        )
        if is_explicit_dnp or is_missing_from_bom:
            stripped_refs.append(des)
        else:
            kept_rows.append(row)

    out_info: dict[str, Any] = {
        "cpl_dnp_filtered": True,
        "stripped_dnp_designators": sorted(set(stripped_refs)),
    }
    if stripped_refs:
        backup_path = cpl_path.parent / backup_name
        backup_path.write_bytes(raw)
        buf = io.StringIO(newline="")
        writer = csv.writer(buf, delimiter=delim, lineterminator=newline)
        writer.writerow(header)
        writer.writerows(kept_rows)
        cpl_path.write_bytes(_encode_csv_text(buf.getvalue(), enc, has_bom))
        out_info["cpl_raw_backup_path"] = str(backup_path)
    return out_info


def export_client_fab_package(
    project_dir: Path,
    out_dir: Path,
    *,
    rebuild_pours: bool = True,
) -> dict[str, Any]:
    """Export real RS-274X Gerber ZIP + BOM + DNP-filtered CPL via EasyEDA Pro Desktop Client (`pcb_ManufactureData`)."""
    pdir = project_dir.resolve()
    odir = out_dir.resolve()
    odir.mkdir(parents=True, exist_ok=True)
    res = run_native_board_action(
        pdir,
        "export-fab",
        extra_args={
            "rebuildPours": rebuild_pours,
            "gerberName": "Gerber",
            "bomName": "BOM",
            "cplName": "CPL",
        },
        timeout_ms=150000,
    )
    if not res.get("passed"):
        return {"ok": False, "error": res.get("error") or "Client fab export failed"}

    written: dict[str, str] = {}
    gerber_files: list[str] = []
    gerber_valid = False
    validation_errors: list[str] = []

    gerber_entry = res.get("gerber")
    if isinstance(gerber_entry, dict) and gerber_entry.get("base64"):
        raw_name = Path(str(gerber_entry.get("name") or "Gerber.zip")).name
        stem = Path(raw_name).stem or "Gerber"
        if stem.lower() in {"bom", "cpl", "fab-export"}:
            stem = "Gerber"
        gerber_dest = odir / f"{stem}.zip"
        try:
            raw_bytes, files = verify_gerber_archive(gerber_entry["base64"], {".gtl", ".gbl"})
            suffixes = {Path(name).suffix.lower() for name in files}
            if not ({".drl", ".xln"} & suffixes):
                raise ValueError("Gerber archive missing drill file (.drl/.xln)")
            gerber_dest.write_bytes(raw_bytes)
            written["gerber_path"] = str(gerber_dest)
            gerber_files = files
            gerber_valid = True
        except Exception as exc:
            validation_errors.append(f"Invalid Gerber ZIP: {exc}")

    for key, prefix in (("bom", "BOM"), ("cpl", "CPL")):
        entry = res.get(key)
        if not (isinstance(entry, dict) and entry.get("base64")):
            continue
        raw_bytes = base64.b64decode(entry["base64"])
        ext = ".xlsx" if raw_bytes.startswith(b"PK\x03\x04") else ".csv"
        dest = odir / f"{prefix}{ext}"
        dest.write_bytes(raw_bytes)
        written[f"{key}_path"] = str(dest)

    cpl_filter_info: dict[str, Any] = {}
    if "cpl_path" in written and Path(written["cpl_path"]).suffix.lower() == ".csv":
        cpl_filter_info = filter_cpl_dnp_rows(
            Path(written["cpl_path"]),
            bom_path=Path(written["bom_path"]) if "bom_path" in written else None,
            project_dir=pdir,
        )

    out_payload: dict[str, Any] = {
        "ok": bool(gerber_valid and "gerber_path" in written),
        "out_dir": str(odir),
        "gerber_files": gerber_files,
        **written,
        **cpl_filter_info,
    }
    if validation_errors:
        out_payload["error"] = "; ".join(validation_errors)
    elif not gerber_valid:
        out_payload["error"] = "Gerber archive was missing or failed RS-274X validation"
    return out_payload


def _decode_png_rgb_samples(data: bytes) -> tuple[int, int, list[tuple[int, int, int]]] | None:
    """Pure-Python stdlib PNG pixel sampler (supports color types 0/2/3/4/6, 8-bit non-interlaced)."""
    if len(data) < 33 or data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    pos = 8
    w = h = bit_depth = color_type = 0
    palette: list[tuple[int, int, int]] = []
    idat = bytearray()
    while pos + 8 <= len(data):
        length, ctype = struct.unpack(">I4s", data[pos : pos + 8])
        if pos + 12 + length > len(data):
            break
        chunk = data[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR" and len(chunk) >= 13:
            w, h, bit_depth, color_type, _comp, _filt, interlace = struct.unpack(">IIBBBBB", chunk[:13])
            if bit_depth != 8 or interlace != 0 or color_type not in (0, 2, 3, 4, 6):
                return None
        elif ctype == b"PLTE":
            palette = [(chunk[i], chunk[i + 1], chunk[i + 2]) for i in range(0, len(chunk) - 2, 3)]
        elif ctype == b"IDAT":
            idat.extend(chunk)
        elif ctype == b"IEND":
            break
    if w <= 0 or h <= 0 or not idat:
        return None
    bpp = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color_type]
    stride = w * bpp
    try:
        raw = zlib.decompress(bytes(idat))
    except zlib.error:
        return None
    if len(raw) < h * (stride + 1):
        return None
    prev = bytearray(stride)
    step_y = max(1, h // 120)
    step_x = max(1, w // 160)
    samples: list[tuple[int, int, int]] = []
    idx = 0
    for y in range(h):
        ftype = raw[idx]
        idx += 1
        row = bytearray(raw[idx : idx + stride])
        idx += stride
        if ftype == 1:
            for i in range(bpp, stride):
                row[i] = (row[i] + row[i - bpp]) & 0xFF
        elif ftype == 2:
            for i in range(stride):
                row[i] = (row[i] + prev[i]) & 0xFF
        elif ftype == 3:
            for i in range(stride):
                a = row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + ((a + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:
            for i in range(stride):
                a = row[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                row[i] = (row[i] + pr) & 0xFF
        elif ftype != 0:
            return None
        prev = row
        if y % step_y == 0:
            for x in range(0, w, step_x):
                off = x * bpp
                if color_type in (2, 6):
                    samples.append((row[off], row[off + 1], row[off + 2]))
                elif color_type == 3:
                    pidx = row[off]
                    samples.append(palette[pidx] if pidx < len(palette) else (pidx, pidx, pidx))
                else:
                    v = row[off]
                    samples.append((v, v, v))
    return (w, h, samples)


def inspect_screenshot_blank_status(
    png_path_or_bytes: Path | bytes,
    *,
    uniform_ratio_threshold: float = 0.992,
    min_bytes_fallback: int = 4096,
) -> dict[str, Any]:
    """Detect empty, corrupt, or near-uniform/all-white screenshot PNGs caused by headless render races."""
    if isinstance(png_path_or_bytes, Path):
        if not png_path_or_bytes.is_file():
            return {
                "is_blank": True,
                "reason": "file_missing",
                "size_bytes": 0,
                "width": None,
                "height": None,
                "dominant_ratio": None,
                "non_background_ratio": None,
            }
        data = png_path_or_bytes.read_bytes()
    else:
        data = bytes(png_path_or_bytes)

    size_bytes = len(data)
    if size_bytes < 64 or not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return {
            "is_blank": True,
            "reason": "invalid_or_empty_png",
            "size_bytes": size_bytes,
            "width": None,
            "height": None,
            "dominant_ratio": None,
            "non_background_ratio": None,
        }

    decoded = _decode_png_rgb_samples(data)
    if decoded is None:
        is_small = size_bytes < min_bytes_fallback
        return {
            "is_blank": is_small,
            "reason": "undersized_png" if is_small else None,
            "size_bytes": size_bytes,
            "width": None,
            "height": None,
            "dominant_ratio": None,
            "non_background_ratio": None,
        }

    w, h, samples = decoded
    if not samples:
        return {
            "is_blank": True,
            "reason": "empty_pixel_grid",
            "size_bytes": size_bytes,
            "width": w,
            "height": h,
            "dominant_ratio": 1.0,
            "non_background_ratio": 0.0,
        }
    buckets = Counter((r // 16, g // 16, b // 16) for r, g, b in samples)
    dom_bucket, _ = buckets.most_common(1)[0]
    bg = (dom_bucket[0] * 16 + 8, dom_bucket[1] * 16 + 8, dom_bucket[2] * 16 + 8)
    near_bg = sum(
        1
        for r, g, b in samples
        if max(abs(r - bg[0]), abs(g - bg[1]), abs(b - bg[2])) <= 18
    )
    dom_ratio = near_bg / len(samples)
    non_bg_ratio = max(0.0, 1.0 - dom_ratio)
    is_blank = dom_ratio >= uniform_ratio_threshold
    return {
        "is_blank": is_blank,
        "reason": "near_uniform_background" if is_blank else None,
        "size_bytes": size_bytes,
        "width": w,
        "height": h,
        "dominant_ratio": round(dom_ratio, 5),
        "non_background_ratio": round(non_bg_ratio, 5),
    }


def _summarize_sch_drc_rule_counts(drc_val: dict[str, Any]) -> dict[str, int]:
    """Return full `{RULE_CODE: count}` tally even when `violations` is truncated at 200 items."""
    raw_rc = drc_val.get("rule_counts")
    if isinstance(raw_rc, dict):
        return {str(k): int(v) for k, v in raw_rc.items()}
    counts: dict[str, int] = {}
    for item in drc_val.get("violations") or ():
        if isinstance(item, dict):
            code = str(item.get("rule") or item.get("code") or "UNKNOWN")
        else:
            code = "UNKNOWN"
        counts[code] = counts.get(code, 0) + 1
    return counts


_LARGE_PROJECT_SOURCE_BYTES = 3 * 1024 * 1024  # 3 MB total .epcb2/.esch2 -> 180 s cold-mount budget
_DEFAULT_CLIENT_MOUNT_TIMEOUT_S = 30.0
_LARGE_CLIENT_MOUNT_TIMEOUT_S = 180.0


def compute_project_source_bytes(project_dir: Path | None) -> int:
    """Return total byte size of `.epcb2` and `.esch2` files under `project_dir` (ignoring `.tmp`)."""
    if project_dir is None:
        return 0
    try:
        root = Path(project_dir).resolve()
        if not root.exists():
            return 0
        if root.is_file():
            root = root.parent
    except OSError:
        return 0
    total = 0
    for sub in root.rglob("*"):
        if ".tmp" in sub.parts or ".git" in sub.parts:
            continue
        if sub.is_file() and sub.suffix.lower() in {".epcb2", ".esch2"}:
            try:
                total += sub.stat().st_size
            except OSError:
                pass
    return total


def resolve_client_mount_timeout_s(
    project_dir: Path | None = None,
    *,
    env: dict[str, str] | None = None,
) -> float:
    """Resolve adaptive EasyEDA Pro cold-mount polling timeout in seconds.

    Priority:
      1. `AEF_CLIENT_MOUNT_TIMEOUT_S` environment variable (positive finite float);
      2. `180.0 s` when total `.epcb2` + `.esch2` size in `project_dir` exceeds `3 MB`;
      3. `30.0 s` default for standard-sized projects.
    """
    env_map = os.environ if env is None else env
    raw_env = env_map.get("AEF_CLIENT_MOUNT_TIMEOUT_S")
    if raw_env is not None and str(raw_env).strip():
        try:
            val = float(str(raw_env).strip())
            if math.isfinite(val) and val > 0.0:
                return max(1.0, val)
        except ValueError:
            pass
    if compute_project_source_bytes(project_dir) > _LARGE_PROJECT_SOURCE_BYTES:
        return _LARGE_CLIENT_MOUNT_TIMEOUT_S
    return _DEFAULT_CLIENT_MOUNT_TIMEOUT_S


def _build_single_session_sch_screenshots_js(
    out_dir: Path,
    *,
    settle_ms: int = 350,
    zoom_settle_ms: int = 250,
    page_indices: list[int] | None = None,
    mount_timeout_s: float = _DEFAULT_CLIENT_MOUNT_TIMEOUT_S,
) -> str:
    """Build ONE self-contained EasyEDA Pro JS batch script exporting ALL (or selected) schematic sheets in a single open session.

    Includes adaptive cold-mount polling (zero extra wait once ready) and in-canvas blank-image retry.
    """
    out_dir_str = str(out_dir.resolve())
    s_ms = max(50, int(settle_ms))
    z_ms = max(50, int(zoom_settle_ms))
    poll_ms = 750
    mount_ms = max(1000, int(round(float(mount_timeout_s) * 1000)))
    max_rounds = max(1, int(math.ceil(mount_ms / poll_ms)))
    mount_sec = int(round(mount_ms / 1000))
    target_indices_js = json.dumps(page_indices) if page_indices is not None else "null"
    return f"""'use strict';
async function waitMs(ms) {{
  await new Promise((r) => setTimeout(r, ms));
}}
async function waitReady() {{
  try {{
    if (eda.dmt_Project && typeof eda.dmt_Project.waitForReady === 'function') {{
      await eda.dmt_Project.waitForReady();
    }}
  }} catch (e) {{ /* older builds */ }}
}}
async function pagesOf() {{
  await waitReady();
  let pages = await eda.dmt_Schematic.getAllSchematicPagesInfo();
  for (let i = 0; i < {max_rounds} && (!Array.isArray(pages) || pages.length === 0); i += 1) {{
    await waitMs({poll_ms});
    pages = await eda.dmt_Schematic.getAllSchematicPagesInfo();
  }}
  if (!Array.isArray(pages) || !pages.length) {{
    throw new Error('schematic pages unavailable after {mount_sec}s (project not loaded?)');
  }}
  return pages;
}}
async function toBase64(fileObj) {{
  const buf = new Uint8Array(await fileObj.arrayBuffer());
  let bin = '';
  const CH = 0x8000;
  for (let i = 0; i < buf.length; i += CH) {{
    bin += String.fromCharCode.apply(null, buf.subarray(i, i + CH));
  }}
  return btoa(bin);
}}
async function isLikelyBlankBlob(fileObj) {{
  if (!fileObj || (fileObj.size || 0) < 4096) return true;
  try {{
    if (typeof createImageBitmap !== 'function') return (fileObj.size || 0) < 24000;
    const bmp = await createImageBitmap(fileObj);
    const sw = Math.min(160, Math.max(16, bmp.width || 0));
    const sh = Math.min(120, Math.max(16, bmp.height || 0));
    let canvas = null;
    if (typeof OffscreenCanvas === 'function') {{
      canvas = new OffscreenCanvas(sw, sh);
    }} else if (typeof document !== 'undefined' && document.createElement) {{
      canvas = document.createElement('canvas');
      canvas.width = sw;
      canvas.height = sh;
    }}
    if (!canvas) {{
      if (typeof bmp.close === 'function') bmp.close();
      return (fileObj.size || 0) < 24000;
    }}
    const ctx = canvas.getContext('2d');
    ctx.drawImage(bmp, 0, 0, sw, sh);
    if (typeof bmp.close === 'function') bmp.close();
    const px = ctx.getImageData(0, 0, sw, sh).data;
    const bgR = px[0], bgG = px[1], bgB = px[2];
    let nearBg = 0;
    const total = sw * sh;
    for (let k = 0; k < px.length; k += 4) {{
      if (Math.abs(px[k] - bgR) <= 18 && Math.abs(px[k + 1] - bgG) <= 18 && Math.abs(px[k + 2] - bgB) <= 18) {{
        nearBg += 1;
      }}
    }}
    return total > 0 && (nearBg / total) >= 0.992;
  }} catch (e) {{
    return (fileObj.size || 0) < 24000;
  }}
}}
function joinPath(dir, name) {{
  const sep = dir.includes('\\\\') ? '\\\\' : '/';
  return dir.replace(/[\\\\/]+$/, '') + sep + name;
}}

const outDir = {json.dumps(out_dir_str, ensure_ascii=False)};
const pages = await pagesOf();
const multiPage = pages.length > 1;
const targetIndices = {target_indices_js};
const targetSet = Array.isArray(targetIndices) ? new Set(targetIndices) : null;
const usedNames = new Set();
const exported = [];

for (let i = 0; i < pages.length; i += 1) {{
  const p = pages[i];
  const rawName = String((p && p.name) || ('page-' + (i + 1)));
  let safeStem = rawName.replace(/[\\\\/:*?"<>|]+/g, '_').trim() || ('page-' + (i + 1));
  let uniqStem = safeStem;
  let dupIdx = 2;
  while (usedNames.has(uniqStem.toLowerCase())) {{
    uniqStem = safeStem + '_' + dupIdx;
    dupIdx += 1;
  }}
  usedNames.add(uniqStem.toLowerCase());
  if (targetSet && !targetSet.has(i)) continue;

  const tab = await eda.dmt_EditorControl.openDocument(p.uuid);
  await waitMs(i === 0 ? Math.max(1200, {s_ms}) : {s_ms});
  try {{ await eda.dmt_EditorControl.zoomToAllPrimitives(tab); }} catch (e) {{ /* keep active zoom */ }}
  await waitMs(i === 0 ? Math.max(600, {z_ms}) : {z_ms});

  let img = null;
  let jsRetries = 0;
  let blankHit = false;
  if (!multiPage) {{
    try {{
      const cand = await eda.sch_ManufactureData.getPngFile(uniqStem);
      if (cand && (cand.size || 0) > 0 && (cand.size || 0) <= 5500000 && !(await isLikelyBlankBlob(cand))) {{
        img = cand;
      }}
    }} catch (e) {{
      img = null;
    }}
  }}
  if (!img) {{
    for (let attempt = 0; attempt <= 2; attempt += 1) {{
      if (attempt > 0) {{
        jsRetries = attempt;
        try {{ await eda.dmt_EditorControl.openDocument(p.uuid); }} catch (e) {{ /* retry open */ }}
        await waitMs(450 + attempt * 350);
        try {{ await eda.dmt_EditorControl.zoomToAllPrimitives(tab); }} catch (e) {{ /* retry zoom */ }}
        await waitMs(550 + attempt * 350);
      }}
      img = await eda.dmt_EditorControl.getCurrentRenderedAreaImage(tab);
      const blankNow = await isLikelyBlankBlob(img);
      if (blankNow) blankHit = true;
      if (img && !blankNow) {{
        break;
      }}
    }}
  }}
  if (!img) {{
    throw new Error('schematic screenshot returned no image for page ' + rawName);
  }}

  const mime = String(img.type || 'image/png');
  const ext = /jpeg|jpg/i.test(mime) ? '.jpg' : '.png';
  const targetFile = joinPath(outDir, uniqStem + ext);
  let savedToDisk = false;
  if (eda.sys_FileSystem && typeof eda.sys_FileSystem.saveFileToFileSystem === 'function') {{
    try {{
      savedToDisk = (await eda.sys_FileSystem.saveFileToFileSystem(targetFile, img)) === true;
    }} catch (e) {{
      savedToDisk = false;
    }}
  }}
  const rec = {{
    index: i + 1,
    name: rawName,
    uuid: p.uuid || '',
    file: targetFile,
    size: Number(img.size || 0),
    mime,
    savedToDisk,
    js_retries: jsRetries,
    blank_detected_in_js: blankHit,
  }};
  if (!savedToDisk) {{
    rec.base64 = await toBase64(img);
  }}
  exported.push(rec);
}}

return {{
  ok: true,
  mode: 'single_session_batch',
  session_count: 1,
  pageCount: pages.length,
  pages: exported,
}};
"""


def _export_schematic_screenshots_single_session(
    project_dir: Path,
    out_dir: Path,
    *,
    bin_path: str | None = None,
    timeout_ms: int | None = None,
    page_indices: list[int] | None = None,
    max_blank_retries: int = 2,
) -> dict[str, Any]:
    """Export ALL (or selected) schematic sheets inside ONE open EasyEDA Pro headless document session."""
    pdir = project_dir.resolve()
    sdir = out_dir.resolve()
    sdir.mkdir(parents=True, exist_ok=True)

    cli_bin = str(bin_path or "").strip()
    if not cli_bin:
        return {"ok": False, "fallback_legacy": True, "error": "EasyEDA Pro CLI binary not specified"}
    idx_file = _resolve_eprj3_index(pdir)
    if not idx_file.exists():
        return {"ok": False, "fallback_legacy": True, "error": f"Project index not found: {idx_file}"}

    page_est = max(1, sum(1 for _ in (pdir / "sch").rglob("*.esch2")) if (pdir / "sch").is_dir() else 1)
    mount_s = resolve_client_mount_timeout_s(pdir)
    eff_timeout_ms = (
        int(timeout_ms)
        if timeout_ms is not None
        else max(120_000, 12_000 * page_est + 45_000, int((mount_s + 60.0) * 1000))
    )

    conn = _ensure_lceda_server_connected(cli_bin)
    if not conn.get("ok"):
        return {"ok": False, "fallback_legacy": True, "error": conn.get("error") or "EasyEDA server unavailable"}
    boot_sid = str(conn["session_id"]) if conn.get("session_id") else None

    src_sid: str | None = None
    try:
        opened = _run_lceda_cli(
            cli_bin,
            ["open", "--path", str(idx_file), "--headless", "true"],
            timeout=max(120, int(mount_s) + 30),
        )
        oval = opened.get("value") if isinstance(opened.get("value"), dict) else {}
        src_sid = str(oval["sessionId"]) if (opened.get("ok") and oval.get("sessionId")) else None
        if not src_sid:
            return {
                "ok": False,
                "fallback_legacy": True,
                "error": opened.get("error") or f"Failed to open {idx_file} headless for schematic screenshots",
            }

        def _invoke_pages(indices: list[int] | None, *, settle_ms: int = 350, zoom_settle_ms: int = 250) -> list[dict[str, Any]] | None:
            js_body = _build_single_session_sch_screenshots_js(
                sdir,
                settle_ms=settle_ms,
                zoom_settle_ms=zoom_settle_ms,
                page_indices=indices,
                mount_timeout_s=mount_s,
            )
            with tempfile.TemporaryDirectory() as td:
                cf = Path(td) / "sch_screenshots_single_session.js"
                cf.write_text(js_body, encoding="utf-8")
                inv = _run_lceda_cli(
                    cli_bin,
                    ["invoke", "--session", src_sid, "--code-file", str(cf), "--timeout", str(eff_timeout_ms)],
                    timeout=max(120, int(eff_timeout_ms // 1000) + 30),
                )
            if not inv.get("ok") or not isinstance(inv.get("value"), dict):
                return None
            raw_p = inv["value"].get("pages")
            return raw_p if isinstance(raw_p, list) else []

        raw_pages = _invoke_pages(page_indices)
        if raw_pages is None:
            return {
                "ok": False,
                "fallback_legacy": True,
                "error": "Single-session schematic screenshot invoke failed",
            }

        def _materialize_pages(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
            out_w: list[dict[str, Any]] = []
            for item in items:
                if not isinstance(item, dict) or not item.get("file"):
                    continue
                target_p = Path(str(item["file"]))
                if not item.get("savedToDisk") and item.get("base64"):
                    raw_bytes = base64.b64decode(str(item["base64"]))
                    _atomic_write_bytes(target_p, raw_bytes)
                size_actual = target_p.stat().st_size if target_p.is_file() else int(item.get("size") or 0)
                out_w.append(
                    {
                        "index": int(item.get("index") or (len(out_w) + 1)),
                        "file": str(target_p),
                        "name": str(item.get("name") or target_p.stem),
                        "size": size_actual,
                        "saved_to_disk": bool(item.get("savedToDisk")),
                        "js_retries": int(item.get("js_retries") or 0),
                    }
                )
            return out_w

        written = _materialize_pages(raw_pages)
        norm = _normalize_exported_screenshots(sdir)
        norm_by_path = {str(Path(it["file"]).resolve()): it for it in norm}
        for w in written:
            hit = norm_by_path.get(str(Path(w["file"]).resolve()))
            if hit:
                w["size"] = hit["size"]
                w["unpacked_from_zip"] = hit["unpacked_from_zip"]

        # Python-side PNG blank/white-image inspection & automatic recapture retry (up to max_blank_retries=2)
        blank_initial: list[str] = []
        recovered_pages: list[str] = []
        retries_attempted = 0
        per_page_blank: dict[str, dict[str, Any]] = {}
        blank_indices: list[int] = []
        for w in written:
            st = inspect_screenshot_blank_status(Path(w["file"]))
            w["blank_check"] = st
            per_page_blank[w["name"]] = st
            if st["is_blank"]:
                blank_initial.append(w["name"])
                blank_indices.append(max(0, int(w.get("index", 1)) - 1))

        for retry_no in range(1, max(0, int(max_blank_retries)) + 1):
            if not blank_indices:
                break
            time.sleep(0.8 * retry_no)
            retries_attempted += len(blank_indices)
            retry_raw = _invoke_pages(
                blank_indices,
                settle_ms=700 + retry_no * 400,
                zoom_settle_ms=500 + retry_no * 300,
            )
            if not retry_raw:
                continue
            retry_mat = _materialize_pages(retry_raw)
            _normalize_exported_screenshots(sdir)
            by_idx = {int(it["index"]): it for it in retry_mat}
            next_blank: list[int] = []
            for w in written:
                idx_0 = max(0, int(w.get("index", 1)) - 1)
                if idx_0 not in blank_indices:
                    continue
                upd = by_idx.get(int(w["index"]))
                if upd:
                    w["size"] = Path(w["file"]).stat().st_size if Path(w["file"]).is_file() else upd["size"]
                    w["retries"] = int(w.get("retries", 0)) + 1
                st = inspect_screenshot_blank_status(Path(w["file"]))
                w["blank_check"] = st
                per_page_blank[w["name"]] = st
                if st["is_blank"]:
                    next_blank.append(idx_0)
                elif w["name"] not in recovered_pages:
                    recovered_pages.append(w["name"])
            blank_indices = next_blank

        remaining_blank = [w["name"] for w in written if (w.get("blank_check") or {}).get("is_blank")]
        res_out: dict[str, Any] = {
            "ok": len(written) > 0,
            "mode": "single_session_batch",
            "session_count": 1,
            "dir": str(sdir),
            "pages_exported": len(written),
            "files": written,
            "written": written,
            "blank_detection": {
                "checked_count": len(written),
                "blank_detected_initial": blank_initial,
                "retries_attempted": retries_attempted,
                "recovered_pages": recovered_pages,
                "remaining_blank_pages": remaining_blank,
            },
        }
        if remaining_blank:
            res_out["blank_warning"] = (
                f"{len(remaining_blank)} schematic screenshot(s) remained near-blank after "
                f"{max_blank_retries} retry attempt(s): {remaining_blank}"
            )
        return res_out
    except Exception as exc:
        return {"ok": False, "fallback_legacy": True, "error": str(exc)}
    finally:
        if src_sid:
            _close_lceda_session(cli_bin, src_sid)
        if boot_sid:
            _close_lceda_session(cli_bin, boot_sid)


def _check_and_retry_legacy_screenshots(
    pdir: Path,
    sdir: Path,
    entries: list[dict[str, Any]],
    *,
    doc_kind: str,
    max_blank_retries: int = 2,
) -> dict[str, Any]:
    """Verify legacy `eda.js screenshot` PNGs and automatically retry blank pages up to `max_blank_retries` times."""
    blank_initial: list[str] = []
    recovered: list[str] = []
    retries_attempted = 0
    blank_positions: list[int] = []

    for pos, item in enumerate(entries):
        fp = Path(str(item["file"]))
        st = inspect_screenshot_blank_status(fp)
        item["blank_check"] = st
        if st["is_blank"]:
            label = str(item.get("name") or fp.stem)
            blank_initial.append(label)
            blank_positions.append(pos)

    for retry_no in range(1, max(0, int(max_blank_retries)) + 1):
        if not blank_positions:
            break
        time.sleep(0.8 * retry_no)
        next_blank: list[int] = []
        for pos in blank_positions:
            item = entries[pos]
            fp = Path(str(item["file"]))
            label = str(item.get("name") or fp.stem)
            retries_attempted += 1
            item["retries"] = int(item.get("retries", 0)) + 1
            cli_args = ["screenshot", "--dir", str(pdir), "--out", str(sdir), "--doc", doc_kind]
            if doc_kind == "sch":
                cli_args.extend(["--page", str(int(item.get("index") or (pos + 1)))])
            run_eprj3_script("eda", cli_args)
            _normalize_exported_screenshots(sdir)
            if fp.is_file():
                item["size"] = fp.stat().st_size
            st = inspect_screenshot_blank_status(fp)
            item["blank_check"] = st
            if st["is_blank"]:
                next_blank.append(pos)
            elif label not in recovered:
                recovered.append(label)
        blank_positions = next_blank

    remaining = [
        str(item.get("name") or Path(str(item["file"])).stem)
        for item in entries
        if (item.get("blank_check") or {}).get("is_blank")
    ]
    return {
        "checked_count": len(entries),
        "blank_detected_initial": blank_initial,
        "retries_attempted": retries_attempted,
        "recovered_pages": recovered,
        "remaining_blank_pages": remaining,
    }


def _run_post_rebuild_island_pruning_pass(
    project_dir: Path,
    *,
    run_pcb_drc: bool = False,
) -> dict[str, Any]:
    """Read-only P17 check on EasyEDA-rebuilt outer copper islands (legacy auto-pruning solver removed)."""
    from .eprj3_parser import load_project_docs, parse_pcb_from_docs
    from .pcb_audit import _classify_p17_poured_islands

    del run_pcb_drc  # Auto-mutation pass removed per docs/PLUGIN_AND_BASE_CHARTER.md
    pdir = project_dir.resolve()
    pcb = parse_pcb_from_docs(load_project_docs(pdir))
    p17 = _classify_p17_poured_islands(pcb)
    dead_outer = sum(
        int(rec["dead_islands"])
        for rec in p17["by_layer"].values()
        if int(rec["layer_id"]) in {1, 2}
    )
    unstitched_outer = sum(
        int(rec["unstitched_zero_via"])
        for rec in p17["by_layer"].values()
        if int(rec["layer_id"]) in {1, 2}
    )
    return {
        "ok": dead_outer == 0,
        "triggered": False,
        "auto_pruning_removed": True,
        "dead_outer_islands_before": dead_outer,
        "unstitched_outer_islands_before": unstitched_outer,
        "micro_dots_ignored": int(p17["micro_dots_ignored_total"]),
        "stitch_vias_added": 0,
        "cleanup_regions_added": 0,
        "dead_outer_islands_after": dead_outer,
        "p17_errors_after": int(p17["p17_error_count"]),
        "p17_passed": int(p17["p17_error_count"]) == 0,
        "note": (
            "Read-only P17 inspection only; legacy auto-pour pruning was physically removed. "
            "Use `draw-pcb` with explicit vias or regions to resolve dead outer islands."
        )
        if dead_outer > 0
        else "No dead outer-layer poured islands detected.",
    }


def _easyeda_lock_busy(lock_path: Path | None = None) -> tuple[bool, str | None]:
    lp = lock_path or (Path.home() / ".easyeda_client.lock")
    if not lp.exists():
        return False, None
    try:
        content = lp.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        content = "(unreadable)"
    return True, f"Client lock active at {lp}: {content[:120]}"


def _png_paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def _crop_png_stdlib(
    src: Path,
    dst: Path,
    *,
    bg_threshold: int = 18,
    pad_px: int = 24,
) -> dict[str, Any]:
    """Zero-dependency stdlib PNG cropper for 8-bit RGB/RGBA non-interlaced PNGs (e.g. WebGPU screenshots)."""
    raw = src.read_bytes()
    if raw[:8] != b"\x89PNG\r\n\x1a\n":
        return {"cropped": False, "file": None, "reason": "not_a_png"}
    pos = 8
    width = height = bit_depth = color_type = interlace = 0
    idat_parts: list[bytes] = []
    while pos + 8 <= len(raw):
        clen = struct.unpack(">I", raw[pos : pos + 4])[0]
        ctype = raw[pos + 4 : pos + 8]
        cdata = raw[pos + 8 : pos + 8 + clen]
        pos += 12 + clen
        if ctype == b"IHDR":
            width, height, bit_depth, color_type, _comp, _filt, interlace = struct.unpack(">IIBBBBB", cdata)
        elif ctype == b"IDAT":
            idat_parts.append(cdata)
        elif ctype == b"IEND":
            break
    if bit_depth != 8 or color_type not in (2, 6) or interlace != 0 or width <= 0 or height <= 0:
        return {"cropped": False, "file": None, "reason": f"unsupported_png_format(bd={bit_depth},ct={color_type},il={interlace})"}
    bpp = 3 if color_type == 2 else 4
    stride = width * bpp
    decompressed = zlib.decompress(b"".join(idat_parts))
    if len(decompressed) < height * (stride + 1):
        return {"cropped": False, "file": None, "reason": "truncated_png_data"}

    rows: list[bytearray] = []
    prev = bytearray(stride)
    idx = 0
    for _y in range(height):
        ftype = decompressed[idx]
        idx += 1
        cur = bytearray(decompressed[idx : idx + stride])
        idx += stride
        if ftype == 1:
            for i in range(bpp, stride):
                cur[i] = (cur[i] + cur[i - bpp]) & 0xFF
        elif ftype == 2:
            for i in range(stride):
                cur[i] = (cur[i] + prev[i]) & 0xFF
        elif ftype == 3:
            for i in range(stride):
                a = cur[i - bpp] if i >= bpp else 0
                cur[i] = (cur[i] + ((a + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:
            for i in range(stride):
                a = cur[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                cur[i] = (cur[i] + _png_paeth(a, b, c)) & 0xFF
        rows.append(cur)
        prev = cur

    corners = [
        (rows[0][0], rows[0][1], rows[0][2]),
        (rows[0][(width - 1) * bpp], rows[0][(width - 1) * bpp + 1], rows[0][(width - 1) * bpp + 2]),
        (rows[height - 1][0], rows[height - 1][1], rows[height - 1][2]),
        (rows[height - 1][(width - 1) * bpp], rows[height - 1][(width - 1) * bpp + 1], rows[height - 1][(width - 1) * bpp + 2]),
    ]
    bg_r = min(bg_threshold, sorted(c[0] for c in corners)[1])
    bg_g = min(bg_threshold, sorted(c[1] for c in corners)[1])
    bg_b = min(bg_threshold, sorted(c[2] for c in corners)[1])

    # Fast 2-pass scan for bounding box (coarse step 2 for large images, exact edge refine)
    min_x, min_y, max_x, max_y = width, height, -1, -1
    step = 2 if width * height > 500_000 else 1
    for y in range(0, height, step):
        row = rows[y]
        for x in range(0, width, step):
            o = x * bpp
            if (
                abs(row[o] - bg_r) > bg_threshold
                or abs(row[o + 1] - bg_g) > bg_threshold
                or abs(row[o + 2] - bg_b) > bg_threshold
            ):
                if x < min_x:
                    min_x = x
                if x > max_x:
                    max_x = x
                if y < min_y:
                    min_y = y
                if y > max_y:
                    max_y = y
    if max_x < min_x or max_y < min_y:
        return {"cropped": False, "file": None, "orig_size": [width, height], "reason": "no_foreground_pixels"}
    x0 = max(0, min_x - int(pad_px))
    y0 = max(0, min_y - int(pad_px))
    x1 = min(width, max_x + 1 + step + int(pad_px))
    y1 = min(height, max_y + 1 + step + int(pad_px))
    cw, ch = x1 - x0, y1 - y0

    def _chunk(ctype_b: bytes, data_b: bytes) -> bytes:
        crc = zlib.crc32(ctype_b + data_b) & 0xFFFFFFFF
        return struct.pack(">I", len(data_b)) + ctype_b + data_b + struct.pack(">I", crc)

    out_scan = bytearray()
    for y in range(y0, y1):
        out_scan.append(0)
        out_scan.extend(rows[y][x0 * bpp : x1 * bpp])
    ihdr = struct.pack(">IIBBBBB", cw, ch, 8, color_type, 0, 0, 0)
    png_bytes = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(bytes(out_scan), level=6))
        + _chunk(b"IEND", b"")
    )
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(png_bytes)
    return {
        "cropped": (cw < width) or (ch < height),
        "file": str(dst),
        "orig_size": [width, height],
        "crop_size": [cw, ch],
        "crop_box": [x0, y0, x1, y1],
        "size": len(png_bytes),
        "backend": "stdlib",
    }


def auto_crop_black_border(
    image_path: Path,
    out_path: Path | None = None,
    *,
    bg_threshold: int = 18,
    pad_px: int = 24,
) -> dict[str, Any]:
    """Crop pure-black/uniform dark letterbox margins from a 3D preview PNG (Pillow or pure-stdlib fallback).

    Preserves the original capture when `out_path` differs from `image_path`.
    """
    src = Path(image_path).resolve()
    dst = Path(out_path).resolve() if out_path is not None else src.with_name(f"{src.stem}_crop{src.suffix}")
    try:
        from PIL import Image, ImageChops
    except Exception:
        try:
            return _crop_png_stdlib(src, dst, bg_threshold=bg_threshold, pad_px=pad_px)
        except Exception as exc:
            return {"cropped": False, "file": None, "reason": str(exc)}
    try:
        with Image.open(src) as im:
            rgb = im.convert("RGB")
            w, h = rgb.size
            # Build difference against corner background pixel (clamped to near-black so bright BG isn't stripped).
            corners = [rgb.getpixel((0, 0)), rgb.getpixel((w - 1, 0)), rgb.getpixel((0, h - 1)), rgb.getpixel((w - 1, h - 1))]
            bg_r = min(bg_threshold, int(sorted(c[0] for c in corners)[1]))
            bg_g = min(bg_threshold, int(sorted(c[1] for c in corners)[1]))
            bg_b = min(bg_threshold, int(sorted(c[2] for c in corners)[1]))
            bg = Image.new("RGB", rgb.size, (bg_r, bg_g, bg_b))
            diff = ImageChops.difference(rgb, bg).convert("L")
            mask = diff.point(lambda p: 255 if p > bg_threshold else 0)
            bbox = mask.getbbox()
            if not bbox:
                return {"cropped": False, "file": None, "orig_size": [w, h], "reason": "no_foreground_pixels"}
            x0 = max(0, bbox[0] - int(pad_px))
            y0 = max(0, bbox[1] - int(pad_px))
            x1 = min(w, bbox[2] + int(pad_px))
            y1 = min(h, bbox[3] + int(pad_px))
            cropped_im = im.crop((x0, y0, x1, y1))
            dst.parent.mkdir(parents=True, exist_ok=True)
            cropped_im.save(dst, format="PNG")
            return {
                "cropped": (x1 - x0 < w) or (y1 - y0 < h),
                "file": str(dst),
                "orig_size": [w, h],
                "crop_size": [x1 - x0, y1 - y0],
                "crop_box": [x0, y0, x1, y1],
                "size": dst.stat().st_size,
                "backend": "pillow",
            }
    except Exception as exc:
        return {"cropped": False, "file": None, "reason": str(exc)}


def capture_3d_views(
    project_dir: Path,
    out_dir: Path,
    *,
    views: list[str] | tuple[str, ...] = ("top", "bottom", "iso", "bottom_iso"),
    camera_dist: float | None = None,
    camera_scale: float = 0.25,
    settle_ms: int = 2500,
    pose_settle_ms: int = 1200,
    crop_black_border: bool = True,
    lock_path: Path | None = None,
) -> dict[str, Any]:
    """Export real EasyEDA Pro V4.1.128 3D preview screenshots (`top`, `bottom`, `iso`, `bottom_iso`).

    Honesty guarantee: NEVER fabricates PASS when headless, locked, or missing 3D WebGL camera API —
    always returns `status: "3D_UNVERIFIED"` with the exact factual blocker reason.
    """
    pdir = project_dir.resolve()
    busy, busy_reason = _easyeda_lock_busy(lock_path)
    if busy:
        return {"ok": False, "status": "3D_UNVERIFIED", "reason": busy_reason, "views": {}}
    doc_check = client_doctor()
    if not doc_check.get("ok"):
        return {
            "ok": False,
            "status": "3D_UNVERIFIED",
            "reason": "EasyEDA Pro Desktop Client is not installed or unavailable.",
            "views": {},
        }
    import base64

    board_span_mil = 0.0
    board_center_mil: dict[str, float] | None = None
    try:
        from .eprj3_parser import load_project_docs, parse_pcb_from_docs

        pcb_tmp = parse_pcb_from_docs(load_project_docs(pdir))
        bx1, by1, bx2, by2 = pcb_tmp.board_bbox
        bw, bh = max(0.0, bx2 - bx1), max(0.0, by2 - by1)
        if bw > 10.0 and bh > 10.0:
            board_span_mil = round(max(bw, bh), 2)
            board_center_mil = {"x": round(0.5 * (bx1 + bx2), 2), "y": round(0.5 * (by1 + by2), 2), "z": -35.0}
    except Exception:
        pass

    js_args: dict[str, Any] = {
        "views": list(views),
        "cameraScale": float(camera_scale),
        "settleMs": int(settle_ms),
        "poseSettleMs": int(pose_settle_ms),
        "boardSpanMil": board_span_mil,
    }
    if board_center_mil is not None:
        js_args["boardCenterMil"] = board_center_mil
    if camera_dist is not None and float(camera_dist) > 0:
        js_args["cameraDist"] = float(camera_dist)

    res = run_native_board_action(
        pdir,
        "capture-3d",
        js_args,
        timeout_ms=180000,
    )
    val = res if isinstance(res, dict) else {}
    raw_views = val.get("views") if isinstance(val.get("views"), dict) else {}
    out_dir_p = out_dir.resolve()
    out_dir_p.mkdir(parents=True, exist_ok=True)
    saved_views: dict[str, Any] = {}
    for vname, vobj in raw_views.items():
        if isinstance(vobj, dict) and isinstance(vobj.get("base64"), str) and vobj["base64"]:
            fp = out_dir_p / f"pcb_3d_{vname}.png"
            data = base64.b64decode(vobj["base64"])
            fp.write_bytes(data)
            blank_st = inspect_screenshot_blank_status(fp)
            entry: dict[str, Any] = {"file": str(fp), "size": len(data), "blank_status": blank_st}
            if crop_black_border:
                crop_info = auto_crop_black_border(fp, out_dir_p / f"pcb_3d_{vname}_crop.png")
                entry["crop"] = crop_info
                if crop_info.get("file"):
                    entry["cropped_file"] = crop_info["file"]
            saved_views[vname] = entry
        else:
            saved_views[vname] = vobj if isinstance(vobj, dict) else {"error": str(vobj)}

    verified_ok = bool(
        val.get("status") == "VERIFIED"
        and "top" in saved_views
        and "bottom" in saved_views
        and saved_views["top"].get("file")
        and saved_views["bottom"].get("file")
        and not (saved_views["top"].get("blank_status") or {}).get("is_blank")
        and not (saved_views["bottom"].get("blank_status") or {}).get("is_blank")
    )
    return {
        "ok": verified_ok,
        "status": "VERIFIED" if verified_ok else "3D_UNVERIFIED",
        "reason": None if verified_ok else (val.get("reason") or "Top/bottom 3D views could not be verified."),
        "engine": val.get("engine"),
        "camera_dist_mil": val.get("cameraDistMil"),
        "camera_target_mil": val.get("cameraTargetMil"),
        "views": saved_views,
    }


def run_client_verification(
    project_dir: Path,
    *,
    run_sch_drc: bool = True,
    run_pcb_drc: bool = False,
    rebuild_pours: bool = True,
    prune_rebuilt_islands: bool = False,
    export_netlist_path: Path | None = None,
    export_fab_dir: Path | None = None,
    screenshot_dir: Path | None = None,
    screenshot_doc: str = "both",
    capture_3d: bool = False,
) -> dict[str, Any]:
    """Run real EasyEDA Pro Desktop Client checks (`sch-drc`, `pcb-drc`, `netlist`, `fab`, `screenshot`) on a `.eprj3` folder."""
    pdir = project_dir.resolve()
    doc_check = client_doctor()
    if not doc_check["ok"]:
        return {
            "ok": False,
            "client_available": False,
            "doctor": doc_check,
            "error": "EasyEDA Pro Desktop Client (V4.1.94+) is not running or not installed on this host.",
        }

    out: dict[str, Any] = {
        "ok": True,
        "client_available": True,
        "doctor": doc_check,
    }

    mount_s = resolve_client_mount_timeout_s(pdir)
    if run_sch_drc:
        pages = sum(1 for _ in (pdir / "sch").rglob("*.esch2"))
        timeout = str(max(180_000, 8000 * pages + 30_000, int((mount_s + 90.0) * 1000)))
        drc_res = run_eprj3_script("eda", ["sch-drc", "--dir", str(pdir), "--timeout", timeout])
        drc_data = drc_res.get("data") if isinstance(drc_res.get("data"), dict) else {}
        drc_val = drc_data.get("value") if isinstance(drc_data.get("value"), dict) else {}
        sch_passed = bool(drc_data.get("ok") and drc_val.get("passed", False))
        sch_drc_out = dict(drc_val) if drc_val else {"passed": sch_passed, "raw": drc_res.get("stdout")}
        sch_drc_out["rule_counts"] = _summarize_sch_drc_rule_counts(sch_drc_out)
        out["sch_drc"] = sch_drc_out
        if not sch_passed:
            out["ok"] = False

    if run_pcb_drc:
        pcb_drc_res = run_client_pcb_drc(pdir, rebuild_pours=rebuild_pours)
        out["pcb_drc"] = pcb_drc_res
        if not pcb_drc_res["passed"]:
            out["ok"] = False
    elif rebuild_pours and (prune_rebuilt_islands or export_fab_dir is not None or screenshot_dir is not None):
        out["pour_rebuild"] = run_native_board_action(pdir, "rebuild-pours")

    if rebuild_pours and prune_rebuilt_islands:
        prune_rep = _run_post_rebuild_island_pruning_pass(pdir, run_pcb_drc=run_pcb_drc)
        out["post_rebuild_island_pruning"] = prune_rep
        if prune_rep.get("second_pass_pcb_drc") is not None:
            out["pcb_drc"] = prune_rep["second_pass_pcb_drc"]
            sch_ok_now = bool(out.get("sch_drc", {}).get("passed", True)) if run_sch_drc else True
            out["ok"] = sch_ok_now and bool(out["pcb_drc"].get("passed", False))
        elif prune_rep.get("second_pass_rebuild") is not None:
            out["pour_rebuild"] = prune_rep["second_pass_rebuild"]
        if not prune_rep.get("p17_passed", True):
            out["ok"] = False

    if export_netlist_path is not None:
        nl_res = run_eprj3_script("eda", ["netlist", "--dir", str(pdir), "--out", str(export_netlist_path.resolve())])
        nl_data = nl_res.get("data") if isinstance(nl_res.get("data"), dict) else {}
        out["netlist"] = nl_data.get("value") if nl_data.get("ok") else {"error": nl_data.get("error") or nl_res.get("stderr")}
        if not nl_data.get("ok"):
            out["ok"] = False
        elif screenshot_doc == "sch" and (spec_file := pdir / "agent_sch_spec.json").is_file():
            from .quality_gate import compare_native_schematic_netlist

            spec = json.loads(spec_file.read_text(encoding="utf-8-sig"))
            native = json.loads(export_netlist_path.read_text(encoding="utf-8-sig"))
            compared = compare_native_schematic_netlist(spec, native)
            out["netlist_comparison"] = compared
            out["ok"] = out["ok"] and compared["passed"]

    if export_fab_dir is not None:
        fab_res = export_client_fab_package(pdir, export_fab_dir, rebuild_pours=False)
        out["fab_export"] = fab_res
        if not fab_res.get("ok"):
            out["ok"] = False

    if screenshot_dir is not None:
        sdir = screenshot_dir.resolve()
        sdir.mkdir(parents=True, exist_ok=True)
        shots: dict[str, Any] = {}
        if screenshot_doc in {"sch", "both"}:
            fast_sch: dict[str, Any] | None = None
            if doc_check.get("bin"):
                fast_sch = _export_schematic_screenshots_single_session(
                    pdir,
                    sdir,
                    bin_path=str(doc_check["bin"]),
                )
            if fast_sch is not None and fast_sch.get("ok"):
                shots["schematic"] = fast_sch
            else:
                s_res = run_eprj3_script("eda", ["screenshot", "--dir", str(pdir), "--out", str(sdir), "--doc", "sch"])
                s_data = s_res.get("data") if isinstance(s_res.get("data"), dict) else {}
                if s_data.get("ok"):
                    val = dict(s_data.get("value") or {})
                    norm = _normalize_exported_screenshots(sdir)
                    norm_by_path = {str(Path(item["file"]).resolve()): item for item in norm}
                    if isinstance(val.get("files"), list) and any(isinstance(w, dict) and w.get("bundle") for w in val["files"]):
                        val["files"] = norm
                        val["written"] = norm
                    elif isinstance(val.get("written"), list):
                        for w in val["written"]:
                            if isinstance(w, dict) and w.get("file"):
                                hit = norm_by_path.get(str(Path(str(w["file"])).resolve()))
                                if hit:
                                    w["size"] = hit["size"]
                                    w["unpacked_from_zip"] = hit["unpacked_from_zip"]
                    check_entries = [
                        w
                        for w in (val.get("written") or val.get("files") or norm)
                        if isinstance(w, dict) and w.get("file")
                    ]
                    if check_entries:
                        bd = _check_and_retry_legacy_screenshots(pdir, sdir, check_entries, doc_kind="sch")
                        val["blank_detection"] = bd
                        if bd["remaining_blank_pages"]:
                            val["blank_warning"] = (
                                f"{len(bd['remaining_blank_pages'])} schematic screenshot(s) remained near-blank "
                                f"after retries: {bd['remaining_blank_pages']}"
                            )
                    shots["schematic"] = val
                else:
                    shots["schematic"] = {"error": s_data.get("error") or s_res.get("stderr")}
                    out["ok"] = False
        if screenshot_doc in {"pcb", "both"}:
            p_res = run_eprj3_script("eda", ["screenshot", "--dir", str(pdir), "--out", str(sdir), "--doc", "pcb"])
            p_data = p_res.get("data") if isinstance(p_res.get("data"), dict) else {}
            if p_data.get("ok"):
                val = dict(p_data.get("value") or {})
                norm = _normalize_exported_screenshots(sdir)
                norm_by_path = {str(Path(item["file"]).resolve()): item for item in norm}
                if isinstance(val.get("written"), list):
                    for w in val["written"]:
                        if isinstance(w, dict) and w.get("file"):
                            hit = norm_by_path.get(str(Path(str(w["file"])).resolve()))
                            if hit:
                                w["size"] = hit["size"]
                                w["unpacked_from_zip"] = hit["unpacked_from_zip"]
                check_entries = [
                    w
                    for w in (val.get("written") or val.get("files") or [])
                    if isinstance(w, dict) and w.get("file")
                ]
                if check_entries:
                    bd = _check_and_retry_legacy_screenshots(pdir, sdir, check_entries, doc_kind="pcb")
                    val["blank_detection"] = bd
                    if bd["remaining_blank_pages"]:
                        val["blank_warning"] = (
                            f"{len(bd['remaining_blank_pages'])} PCB screenshot(s) remained near-blank "
                            f"after retries: {bd['remaining_blank_pages']}"
                        )
                shots["pcb"] = val
            else:
                shots["pcb"] = {"error": p_data.get("error") or p_res.get("stderr")}
                out["ok"] = False
        out["screenshots"] = shots

    if capture_3d and screenshot_dir is not None and screenshot_doc in {"pcb", "both"}:
        out["review_3d"] = capture_3d_views(pdir, screenshot_dir.resolve())
    else:
        out["review_3d"] = {
            "ok": False,
            "status": "3D_UNVERIFIED",
            "reason": "3D top/bottom/iso capture was not executed in this verification run.",
            "views": {},
        }

    return out


_NATIVE_PROJECT_OPS_SCRIPT = Path(__file__).resolve().parent / "data" / "native_project_ops.js"


def _parse_cli_json_envelope(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("{"):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue
    return {}


def _find_lceda_cli_bin() -> str | None:
    doc = client_doctor()
    if doc.get("bin"):
        return str(doc["bin"])
    for key in ("LCEDA_PRO_CLI", "EASYEDA_PRO_CLI"):
        val = os.environ.get(key)
        if val and Path(val).exists():
            return val
    candidates = [
        Path(r"C:\Program Files\lceda-pro\lceda-pro.exe"),
        Path(r"C:\Program Files\lceda-pro\lceda-pro"),
        Path(r"C:\Program Files\EasyEDA Pro\easyeda-pro.exe"),
        Path(r"C:\Program Files\easyeda-pro\easyeda-pro.exe"),
    ]
    for cand in candidates:
        if cand.exists():
            return str(cand)
    for name in ("lceda-pro", "easyeda-pro"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _run_lceda_cli(bin_path: str, cmd_args: list[str], *, timeout: int = 120) -> dict[str, Any]:
    proc = subprocess.run(
        [bin_path, *cmd_args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    env = _parse_cli_json_envelope(proc.stdout)
    if not env:
        return {
            "ok": False,
            "error": {
                "code": "CLI_UNPARSEABLE_OUTPUT",
                "message": proc.stderr.strip() or proc.stdout.strip() or f"exit={proc.returncode}",
            },
        }
    return env


def _ensure_lceda_server_connected(bin_path: str) -> dict[str, Any]:
    probe = _run_lceda_cli(bin_path, ["doctor"], timeout=20)
    val = probe.get("value") if isinstance(probe.get("value"), dict) else {}
    if val.get("connected"):
        return {"ok": True, "session_id": None, "booted": False}
    boot = _run_lceda_cli(bin_path, ["open", "--headless", "true"], timeout=90)
    bval = boot.get("value") if isinstance(boot.get("value"), dict) else {}
    sid = bval.get("sessionId")
    if boot.get("ok") and sid:
        return {"ok": True, "session_id": str(sid), "booted": True}
    return {
        "ok": False,
        "error": (boot.get("error") if isinstance(boot.get("error"), dict) else None)
        or "EasyEDA Pro Desktop Client is not running and failed headless boot.",
    }


def _invoke_project_ops_in_session(
    bin_path: str,
    session_id: str,
    args_payload: dict[str, Any],
    *,
    timeout_ms: int = 60000,
) -> dict[str, Any]:
    script_body = _NATIVE_PROJECT_OPS_SCRIPT.read_text(encoding="utf-8")
    code = f"'use strict';\nconst __args = {json.dumps(args_payload, ensure_ascii=False)};\n{script_body}\n"
    with tempfile.TemporaryDirectory() as td:
        cf = Path(td) / "project_ops.js"
        cf.write_text(code, encoding="utf-8")
        res = _run_lceda_cli(
            bin_path,
            ["invoke", "--session", str(session_id), "--code-file", str(cf), "--timeout", str(timeout_ms)],
            timeout=max(60, int(timeout_ms // 1000) + 30),
        )
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error") or "EasyEDA Pro invoke failed"}
    val = res.get("value")
    return val if isinstance(val, dict) else {"ok": True, "value": val}


def _open_workspace_session(bin_path: str, *, isolate: bool = False) -> tuple[str | None, bool, dict[str, Any] | None]:
    """Return `(session_id, should_close, error_dict)` without ever switching the user's active GUI project."""
    conn = _ensure_lceda_server_connected(bin_path)
    if not conn.get("ok"):
        return None, False, conn
    if conn.get("session_id"):
        return str(conn["session_id"]), True, None
    slist = _run_lceda_cli(bin_path, ["session", "list"], timeout=20)
    rows = slist.get("value") if isinstance(slist.get("value"), list) else []
    alive_rows = [r for r in rows if isinstance(r, dict) and r.get("status") == "alive" and r.get("sessionId")]
    for row in alive_rows:
        if row.get("headless") is True and row.get("origin") == "cli" and not row.get("path"):
            return str(row["sessionId"]), False, None
    if not isolate:
        for row in alive_rows:
            if row.get("origin") != "user" and not row.get("path"):
                return str(row["sessionId"]), False, None
        for row in alive_rows:
            return str(row["sessionId"]), False, None
    opened = _run_lceda_cli(bin_path, ["open", "--headless", "true"], timeout=90)
    oval = opened.get("value") if isinstance(opened.get("value"), dict) else {}
    if opened.get("ok") and oval.get("sessionId"):
        return str(oval["sessionId"]), True, None
    return None, False, {"ok": False, "error": opened.get("error") or "Failed to open headless EasyEDA Pro session"}


def _close_lceda_session(bin_path: str, session_id: str | None) -> None:
    if not session_id:
        return
    try:
        _run_lceda_cli(bin_path, ["session", "close", "--session", str(session_id), "--destroy", "true"], timeout=30)
    except Exception:
        pass


def _resolve_eprj3_index(project_path: Path) -> Path:
    p = project_path.resolve()
    if p.is_dir():
        for ext in ("*.eprj3", "*.eprj2", "*.eprj", "*.epro2"):
            hits = sorted(p.glob(ext))
            if hits:
                return hits[0]
    return p


def _match_project_in_tree(
    tree_payload: dict[str, Any],
    *,
    name: str,
    team: str = "Personal",
    folder: str | None = None,
) -> str | None:
    wanted_team = team.strip().lower()
    wanted_folder = folder.strip().lower() if folder else None
    wanted_name = name.strip().lower()

    def _walk_folders(nodes: list[dict[str, Any]]) -> str | None:
        for fn in nodes:
            if not isinstance(fn, dict):
                continue
            fname = str(fn.get("name") or "").strip().lower()
            fuuid = str(fn.get("uuid") or "").strip().lower()
            if wanted_folder is None or fname == wanted_folder or fuuid == wanted_folder:
                for pr in fn.get("projects") or []:
                    if (
                        str(pr.get("friendlyName") or "").strip().lower() == wanted_name
                        or str(pr.get("name") or "").strip().lower() == wanted_name
                    ):
                        return str(pr["uuid"])
            sub = _walk_folders(fn.get("childrenFolders") or [])
            if sub:
                return sub
        return None

    for tnode in tree_payload.get("teams") or []:
        tname = str(tnode.get("name") or "").strip().lower()
        tuuid = str(tnode.get("uuid") or "").strip().lower()
        if tname != wanted_team and tuuid != wanted_team:
            continue
        if wanted_folder is None:
            for pr in tnode.get("rootProjects") or []:
                if str(pr.get("friendlyName") or "").strip().lower() == wanted_name:
                    return str(pr["uuid"])
        hit = _walk_folders(tnode.get("folders") or [])
        if hit:
            return hit
    return None


def open_project_in_client(
    *,
    project_path: Path | None = None,
    project_uuid: str | None = None,
    name: str | None = None,
    team: str = "Personal",
    folder: str | None = None,
    doc: str = "pcb",
) -> dict[str, Any]:
    """Open a local `.eprj3` project or EasyEDA Pro workspace project in a new visible GUI window safely."""
    bin_path = _find_lceda_cli_bin()
    if not bin_path:
        return {"ok": False, "error": "EasyEDA Pro Desktop Client CLI not found on this host."}
    conn = _ensure_lceda_server_connected(bin_path)
    if not conn.get("ok"):
        return conn
    boot_sid = str(conn["session_id"]) if conn.get("session_id") else None

    try:
        resolved_uuid = project_uuid
        if project_path is None and not resolved_uuid:
            if not name:
                return {"ok": False, "error": "Specify --path <dir>, --project-uuid <uuid>, or --name <friendlyName>."}
            tree = client_project_ops("list")
            if not tree.get("ok"):
                return tree
            resolved_uuid = _match_project_in_tree(tree, name=name, team=team, folder=folder)
            if not resolved_uuid:
                return {"ok": False, "error": f"Workspace project '{name}' not found under {team}/{folder or '(root)'}."}

        if project_path is not None:
            idx_file = _resolve_eprj3_index(project_path)
            if not idx_file.exists():
                return {"ok": False, "error": f"Project path not found: {idx_file}"}
            opened = _run_lceda_cli(bin_path, ["open", "--path", str(idx_file), "--headless", "false"], timeout=90)
            oval = opened.get("value") if isinstance(opened.get("value"), dict) else {}
            if not (opened.get("ok") and oval.get("sessionId")):
                return {"ok": False, "error": opened.get("error") or "Failed to open project in EasyEDA Pro GUI."}
            sid = str(oval["sessionId"])
            focus_res: dict[str, Any] = {}
            if doc in {"pcb", "sch"}:
                focus_res = _invoke_project_ops_in_session(bin_path, sid, {"action": "focus-doc", "doc": doc})
            return {
                "ok": True,
                "mode": "local_eprj3_gui",
                "session_id": sid,
                "target": str(idx_file),
                "doc_opened": focus_res.get("doc_opened"),
            }

        bare = _run_lceda_cli(bin_path, ["open", "--headless", "false"], timeout=90)
        bval = bare.get("value") if isinstance(bare.get("value"), dict) else {}
        if not (bare.get("ok") and bval.get("sessionId")):
            return {"ok": False, "error": bare.get("error") or "Failed to launch bare EasyEDA Pro GUI window."}
        sid = str(bval["sessionId"])
        focus_res = _invoke_project_ops_in_session(
            bin_path,
            sid,
            {"action": "focus-doc", "projectUuid": str(resolved_uuid), "doc": doc},
            timeout_ms=90000,
        )
        if focus_res.get("ok") and (doc == "none" or focus_res.get("doc_opened")):
            act = _run_lceda_cli(bin_path, ["activate"], timeout=15)
            return {
                "ok": True,
                "mode": "workspace_project_gui",
                "session_id": sid,
                "project_uuid": str(resolved_uuid),
                "doc_opened": focus_res.get("doc_opened"),
                "activated": bool(act.get("ok")),
            }

        # HALF_OFFLINE fallback: secondary windows start in local-offline workspace mode and cannot open cloud UUIDs.
        _close_lceda_session(bin_path, sid)
        slist = _run_lceda_cli(bin_path, ["session", "list"], timeout=20)
        rows = slist.get("value") if isinstance(slist.get("value"), list) else []
        alive_cli = [
            r for r in rows
            if isinstance(r, dict) and r.get("status") == "alive" and r.get("origin") == "cli" and r.get("sessionId")
        ]
        ws_sid: str | None = None
        for row in alive_cli:
            if not row.get("path"):
                ws_sid = str(row["sessionId"])
                break
        if not ws_sid:
            ws_sid, ws_close, err = _open_workspace_session(bin_path, isolate=False)
            if err or not ws_sid:
                return {"ok": False, "error": focus_res.get("error") or (err or {}).get("error") or "Failed to open workspace project in EasyEDA Pro."}
            # Never clobber a user-owned session that has a path open.
            for row in rows:
                if isinstance(row, dict) and str(row.get("sessionId")) == ws_sid and row.get("origin") == "user" and row.get("path"):
                    if ws_close:
                        _close_lceda_session(bin_path, ws_sid)
                    return {"ok": False, "error": "Refusing to switch pre-existing user GUI session to open workspace project."}
        focus_ws = _invoke_project_ops_in_session(
            bin_path,
            ws_sid,
            {"action": "focus-doc", "projectUuid": str(resolved_uuid), "doc": doc},
            timeout_ms=90000,
        )
        if not focus_ws.get("ok"):
            return {"ok": False, "session_id": ws_sid, **focus_ws}
        act = _run_lceda_cli(bin_path, ["activate"], timeout=15)
        return {
            "ok": True,
            "mode": "workspace_project_gui",
            "session_id": ws_sid,
            "project_uuid": str(resolved_uuid),
            "doc_opened": focus_ws.get("doc_opened"),
            "activated": bool(act.get("ok")),
        }
    finally:
        if boot_sid:
            _close_lceda_session(bin_path, boot_sid)


def client_project_ops(
    action: str,
    *,
    name: str | None = None,
    team: str = "Personal",
    folder: str | None = None,
    create_folder: bool = False,
    description: str = "",
    project_path: Path | None = None,
    init_local_dir: Path | None = None,
    rebuild_pours: bool = True,
    open_gui: bool = False,
    allow_imperfect_schematic: bool = False,
) -> dict[str, Any]:
    """Create, list, or publish EasyEDA Pro workspace projects (and optional local workspaces) safely."""
    act = (action or "").strip().lower()
    if act not in {"list", "create", "publish"}:
        return {"ok": False, "error": f"Unsupported action '{action}'. Use list | create | publish."}

    # For `publish`, run offline quality & schematic perfection gates BEFORE requiring the
    # desktop EasyEDA Pro CLI binary so imperfect designs fast-fail deterministically even on
    # headless CI/offline environments.
    if act == "publish":
        if project_path is None:
            return {"ok": False, "error": "--path <eprj3_dir> is required for publish."}
        pdir = project_path.resolve()
        from .quality_gate import audit_project_quality

        design_quality = audit_project_quality(pdir)
        if design_quality is not None and not design_quality["ok"]:
            return {"ok": False, "stage": "design-quality", "design_quality": design_quality}
        # Schematic Perfection Delivery Gate: refuse cloud publish if any real schematic sheet has
        # symbol/flag/text/frame/port collisions unless explicitly bypassed (`allow_imperfect_schematic=True`).
        if not allow_imperfect_schematic and any(pdir.rglob("*.esch*")):
            from .sch_engine import audit_schematic_canvas

            sch_perf = audit_schematic_canvas(pdir, strict_opc=True, strict_visual=True)
            if not sch_perf.get("passed") or not sch_perf.get("delivery_ready"):
                return {
                    "ok": False,
                    "stage": "schematic-perfection-gate",
                    "error": (
                        "Refusing to publish imperfect schematic: zero text/flag/symbol/frame/port collisions "
                        "and zero wire-through-text hits are required before delivery."
                    ),
                    "delivery_blockers": sch_perf.get("delivery_blockers") or [],
                    "canvas_audit": sch_perf,
                }

    bin_path = _find_lceda_cli_bin()
    if not bin_path:
        return {"ok": False, "error": "EasyEDA Pro Desktop Client CLI not found on this host."}

    if act == "list":
        sid, should_close, err = _open_workspace_session(bin_path)
        if err or not sid:
            return err or {"ok": False, "error": "Unable to acquire EasyEDA Pro session"}
        try:
            return _invoke_project_ops_in_session(bin_path, sid, {"action": "list"})
        finally:
            if should_close:
                _close_lceda_session(bin_path, sid)

    if act == "create":
        if not name or not name.strip():
            return {"ok": False, "error": "--name <projectName> is required for create."}
        sid, should_close, err = _open_workspace_session(bin_path, isolate=True)
        if err or not sid:
            return err or {"ok": False, "error": "Unable to acquire EasyEDA Pro session"}
        try:
            res = _invoke_project_ops_in_session(
                bin_path,
                sid,
                {
                    "action": "create",
                    "friendlyName": name.strip(),
                    "team": team,
                    "folder": folder,
                    "createFolder": bool(create_folder),
                    "description": description,
                },
                timeout_ms=90000,
            )
        finally:
            if should_close:
                _close_lceda_session(bin_path, sid)
        if res.get("ok") and init_local_dir is not None:
            manifest = init_task_workspace(
                name.strip(),
                str(res.get("project_uuid") or ""),
                init_local_dir.resolve(),
            )
            res["local_workspace"] = manifest
        if res.get("ok") and open_gui and res.get("project_uuid"):
            res["gui"] = open_project_in_client(project_uuid=str(res["project_uuid"]), doc="none")
        return res

    # act == "publish": export local .eprj3 via isolated headless session -> import into EasyEDA workspace folder
    idx_file = _resolve_eprj3_index(pdir)
    if not idx_file.exists():
        return {"ok": False, "error": f"Project index not found: {idx_file}"}
    friendly_name = (name or pdir.name).strip()

    conn = _ensure_lceda_server_connected(bin_path)
    if not conn.get("ok"):
        return conn
    boot_sid = str(conn["session_id"]) if conn.get("session_id") else None

    try:
        mount_s = resolve_client_mount_timeout_s(pdir)
        opened = _run_lceda_cli(
            bin_path,
            ["open", "--path", str(idx_file), "--headless", "true"],
            timeout=max(120, int(mount_s) + 30),
        )
        oval = opened.get("value") if isinstance(opened.get("value"), dict) else {}
        src_sid = oval.get("sessionId")
        if not (opened.get("ok") and src_sid):
            return {"ok": False, "error": opened.get("error") or f"Failed to open {idx_file} headless for export."}
        try:
            exported = _invoke_project_ops_in_session(
                bin_path,
                str(src_sid),
                {
                    "action": "export-epro2",
                    "friendlyName": friendly_name,
                    "rebuildPours": bool(rebuild_pours),
                    "mountTimeoutMs": int(round(mount_s * 1000)),
                },
                timeout_ms=max(150000, int((mount_s + 90.0) * 1000)),
            )
        finally:
            _close_lceda_session(bin_path, str(src_sid))

        if not exported.get("ok") or not exported.get("base64"):
            return {"ok": False, "error": exported.get("error") or "Failed to export .epro2 bundle from local .eprj3"}

        if boot_sid:
            ws_sid, ws_close, err = boot_sid, False, None
        else:
            # Reuse the primary online workspace session (isolate=False): secondary isolated windows
            # start in EasyEDA Pro HALF_OFFLINE local-only mode and cannot see cloud teams like Personal!
            ws_sid, ws_close, err = _open_workspace_session(bin_path, isolate=False)
            if err or not ws_sid:
                ws_sid, ws_close, err = _open_workspace_session(bin_path, isolate=True)
        if err or not ws_sid:
            return err or {"ok": False, "error": "Unable to acquire EasyEDA Pro workspace session for import."}
        try:
            archive_data = str(exported["base64"])
            max_inline_chars = 650_000
            part_size = 450_000
            if len(archive_data) > max_inline_chars:
                transfer_id = uuid.uuid4().hex
                parts = [archive_data[i : i + part_size] for i in range(0, len(archive_data), part_size)]
                part_error: dict[str, Any] | None = None
                for part_idx, part_text in enumerate(parts):
                    part_res = _invoke_project_ops_in_session(
                        bin_path,
                        ws_sid,
                        {
                            "action": "import-epro2-chunk",
                            "transferId": transfer_id,
                            "index": part_idx,
                            "total": len(parts),
                            "chunk": part_text,
                        },
                        timeout_ms=60000,
                    )
                    if not part_res.get("ok"):
                        part_error = part_res
                        break
                if part_error is not None:
                    imported = part_error
                else:
                    imported = _invoke_project_ops_in_session(
                        bin_path,
                        ws_sid,
                        {
                            "action": "import-epro2",
                            "friendlyName": friendly_name,
                            "fileName": str(exported.get("name") or f"{friendly_name}.epro2"),
                            "transferId": transfer_id,
                            "team": team,
                            "folder": folder,
                            "createFolder": bool(create_folder),
                            "description": description,
                        },
                        timeout_ms=180000,
                    )
            else:
                imported = _invoke_project_ops_in_session(
                    bin_path,
                    ws_sid,
                    {
                        "action": "import-epro2",
                        "friendlyName": friendly_name,
                        "fileName": str(exported.get("name") or f"{friendly_name}.epro2"),
                        "base64": archive_data,
                        "team": team,
                        "folder": folder,
                        "createFolder": bool(create_folder),
                        "description": description,
                    },
                    timeout_ms=150000,
                )
        finally:
            if ws_close:
                _close_lceda_session(bin_path, ws_sid)

        if imported.get("ok"):
            imported["exported_epro2_bytes"] = exported.get("size")
            if open_gui and imported.get("project_uuid"):
                imported["gui"] = open_project_in_client(project_uuid=str(imported["project_uuid"]), doc="pcb")
        return imported
    finally:
        if boot_sid:
            _close_lceda_session(bin_path, boot_sid)


def export_project_to_epro2_bytes(
    project_path: Path,
    *,
    friendly_name: str | None = None,
    rebuild_pours: bool = True,
    out_epro2_path: Path | None = None,
) -> dict[str, Any]:
    """Export a local `.eprj3` folder or `.epro2` file into base64 `.epro2` bytes without touching user GUI windows."""
    raw_p = Path(project_path).resolve()
    if not raw_p.exists():
        return {"ok": False, "error": f"Project path not found: {raw_p}"}

    if raw_p.is_file() and raw_p.suffix.lower() == ".epro2":
        data = raw_p.read_bytes()
        if out_epro2_path is not None and out_epro2_path.resolve() != raw_p:
            out_p = out_epro2_path.resolve()
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_bytes(data)
            saved_path: str | None = str(out_p)
        else:
            saved_path = str(raw_p)
        return {
            "ok": True,
            "name": raw_p.name,
            "size": len(data),
            "base64": base64.b64encode(data).decode("ascii"),
            "source": "direct_epro2",
            "board_path": str(raw_p),
            "saved_epro2": saved_path,
        }

    idx_file = _resolve_eprj3_index(raw_p)
    if not idx_file.exists():
        return {"ok": False, "error": f"Project index not found: {idx_file}"}
    base_name = (friendly_name or (raw_p.name if raw_p.is_dir() else raw_p.stem)).strip() or "AgentEDA_Board"

    sch_audit_passed: bool | None = None
    pdir = raw_p if raw_p.is_dir() else raw_p.parent
    if any(pdir.rglob("*.esch*")):
        try:
            from .sch_engine import audit_schematic_canvas

            aud = audit_schematic_canvas(pdir, strict_opc=True, strict_visual=True)
            sch_audit_passed = bool(aud.get("passed"))
        except Exception:
            sch_audit_passed = None

    bin_path = _find_lceda_cli_bin()
    if not bin_path:
        return {"ok": False, "error": "EasyEDA Pro Desktop Client CLI not found on this host."}
    conn = _ensure_lceda_server_connected(bin_path)
    if not conn.get("ok"):
        return conn
    boot_sid = str(conn["session_id"]) if conn.get("session_id") else None

    try:
        mount_s = resolve_client_mount_timeout_s(pdir)
        opened = _run_lceda_cli(
            bin_path,
            ["open", "--path", str(idx_file), "--headless", "true"],
            timeout=max(120, int(mount_s) + 30),
        )
        oval = opened.get("value") if isinstance(opened.get("value"), dict) else {}
        src_sid = oval.get("sessionId")
        if not (opened.get("ok") and src_sid):
            return {"ok": False, "error": opened.get("error") or f"Failed to open {idx_file} headless for export."}
        try:
            exported = _invoke_project_ops_in_session(
                bin_path,
                str(src_sid),
                {
                    "action": "export-epro2",
                    "friendlyName": base_name,
                    "rebuildPours": bool(rebuild_pours),
                    "mountTimeoutMs": int(round(mount_s * 1000)),
                },
                timeout_ms=max(150000, int((mount_s + 90.0) * 1000)),
            )
        finally:
            _close_lceda_session(bin_path, str(src_sid))

        if not exported.get("ok") or not exported.get("base64"):
            return {"ok": False, "error": exported.get("error") or "Failed to export .epro2 bundle from local .eprj3"}

        b64 = str(exported["base64"])
        saved_path = None
        if out_epro2_path is not None:
            raw_bytes = base64.b64decode(b64)
            out_p = out_epro2_path.resolve()
            _atomic_write_bytes(out_p, raw_bytes)
            saved_path = str(out_p)
        return {
            "ok": True,
            "name": str(exported.get("name") or f"{base_name}.epro2"),
            "size": int(exported.get("size") or 0),
            "base64": b64,
            "source": "headless_lceda_export",
            "board_path": str(raw_p),
            "saved_epro2": saved_path,
            "sch_audit_passed": sch_audit_passed,
        }
    finally:
        if boot_sid:
            _close_lceda_session(bin_path, boot_sid)


def run_client_autoroute(project_dir: Path, *, timeout_ms: int = 300_000) -> dict[str, Any]:
    """Forbidden stub: EasyEDA Pro native client auto-routing (`pcb_Document.autoRouting`) and auto-placement are disabled."""
    raise RuntimeError(
        "Forbidden by project architecture policy: EasyEDA Pro built-in auto-routing (`pcb_Document.autoRouting`), "
        "native auto-placement, and external autorouters (Freerouting / Fastroute) are disabled. Schematic, layout "
        "placement (`board-plan.json` / `pcb-place`), pure in-house routing (`builtin` or AI-authored explicit tracks), "
        "silkscreen, and final layout refinement MUST be driven by the AI Agent using project rules and Knowledge Base manuals."
    )
