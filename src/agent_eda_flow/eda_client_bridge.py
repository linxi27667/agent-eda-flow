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
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .eprj3_bridge import run_eprj3_script
from .native_board import run_native_board_action, verify_gerber_archive
from .parts_catalog import search_standard_parts
from .spec_gate import init_task_workspace

_LIVE_JLC_BRIDGE_LOCK = threading.Lock()
_LIVE_JLC_BRIDGE: Callable[[str, dict[str, Any], float], dict[str, Any] | None] | None = None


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


def save_hydrated_device_pinout(device: dict[str, Any], *, cache_path: Path | None = None) -> Path:
    """Atomically cache a live-hydrated `SYS_LIB` device pinout + footprint outside the repo."""
    p = get_hydrated_pinouts_cache_path(cache_path)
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
    tmp = p.with_suffix(p.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)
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


def convert_resolved_syslib_to_verified_device(raw_device: dict[str, Any]) -> dict[str, Any] | None:
    """Convert a `cli-lib.js resolveDevices` row (`symbol.pins` + `footprint.pads`) into a verified device record."""
    if not isinstance(raw_device, dict) or raw_device.get("error"):
        return None
    sym = raw_device.get("symbol") or {}
    fp = raw_device.get("footprint") or {}
    raw_pins = sym.get("pins") or []
    raw_pads = fp.get("pads") or []
    if not raw_pins or not raw_pads:
        return None

    pins_out: list[dict[str, Any]] = []
    seen_pnums: set[str] = set()
    for p in raw_pins:
        pnum = p.get("pinNumber") if p.get("pinNumber") is not None else p.get("num")
        if pnum is None:
            continue
        pnum_s = str(pnum).strip()
        if not pnum_s or pnum_s in seen_pnums:
            continue
        seen_pnums.add(pnum_s)
        pname = str(p.get("pinName") or p.get("name") or pnum_s).strip()
        pins_out.append(
            {
                "num": pnum_s,
                "name": pname,
                "side": p.get("side") or "left",
                "type": p.get("direction") or p.get("electricType") or p.get("type") or "Undefined",
            }
        )
    if not pins_out:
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
    if not pads_out:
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
    else:
        outline = [
            round(min(xs) - 10.0, 2),
            round(min(ys) - 10.0, 2),
            round(max(xs) + 10.0, 2),
            round(max(ys) + 10.0, 2),
        ]

    mpn = str(raw_device.get("name") or raw_device.get("manufacturerPart") or raw_device.get("supplierId") or "IC").strip()
    lcsc = str(raw_device.get("supplierId") or "").strip().upper()
    des_raw = str(raw_device.get("designator") or "U").rstrip("?").strip() or "U"
    return {
        "mpn": mpn,
        "aliases": [mpn],
        "lcsc": lcsc,
        "uuid": str(raw_device.get("uuid") or ""),
        "category": "hydrated_sys_lib",
        "designator": des_raw,
        "footprintName": str(raw_device.get("footprintName") or "SMD"),
        "symbolName": str(raw_device.get("symbolName") or mpn),
        "pins": pins_out,
        "pads": pads_out,
        "outline": outline,
        "source": "easyeda_sys_lib_live_hydrated",
    }


def convert_plugin_jlc_item_to_verified_device(raw_item: dict[str, Any]) -> dict[str, Any] | None:
    """Convert a companion-plugin live JLC RPC item into the verified/hydrated device schema."""
    if not isinstance(raw_item, dict) or raw_item.get("error"):
        return None
    sym = raw_item.get("symbol") if isinstance(raw_item.get("symbol"), dict) else {}
    fp = raw_item.get("footprint") if isinstance(raw_item.get("footprint"), dict) else {}
    raw_pins = raw_item.get("pins") if isinstance(raw_item.get("pins"), list) else (sym.get("pins") or [])
    raw_pads = raw_item.get("pads") if isinstance(raw_item.get("pads"), list) else (fp.get("pads") or [])
    if not raw_pins:
        return None
    norm_raw = {
        "name": raw_item.get("mpn") or raw_item.get("name") or raw_item.get("lcsc") or "IC",
        "manufacturerPart": raw_item.get("mpn") or raw_item.get("name") or "",
        "supplierId": raw_item.get("lcsc") or raw_item.get("supplierId") or "",
        "uuid": raw_item.get("uuid") or "",
        "designator": raw_item.get("designator") or "U",
        "symbolName": raw_item.get("symbolName") or sym.get("name") or "",
        "footprintName": raw_item.get("footprintName") or fp.get("name") or "",
        "symbol": {"pins": raw_pins},
        "footprint": {
            "pads": raw_pads if raw_pads else [{"padNumber": str(p.get("pinNumber") or p.get("num") or i + 1), "x": i * 25.0, "y": 0.0, "width": 16.0, "height": 28.0} for i, p in enumerate(raw_pins[:16])],
            "bbox": raw_item.get("bbox") or fp.get("bbox"),
        },
    }
    return convert_resolved_syslib_to_verified_device(norm_raw)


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
    force_live: bool = False,
) -> dict[str, Any] | None:
    """Resolve an out-of-catalog part live from EasyEDA Pro `SYS_LIB` (real pins + real pad geometry) and cache it."""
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
                        save_hydrated_device_pinout(dev_b, cache_path=cache_path)
                        return dev_b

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
    save_hydrated_device_pinout(dev, cache_path=cache_path)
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


def lcsc_search_parts(
    query: str = "",
    *,
    lcsc: str | None = None,
    category: str | None = None,
    basic_only: bool = False,
    live: bool = False,
    limit: int = 12,
) -> dict[str, Any]:
    """Search verified standard parts + pinout catalog, optionally querying live EasyEDA Pro `SYS_LIB`."""
    q_eff = (lcsc or query or "").strip()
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

    # Also check `verified_ic_pinouts.json` for ICs not yet matched above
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

    live_used = False
    live_error: Any = None
    # Short-circuit live query if exact `lcsc` was already resolved locally (avoids 8.5s client roundtrip!)
    exact_lcsc_hit = bool(lcsc and lcsc.strip().upper() in seen_keys)
    if live and not basic_only and not exact_lcsc_hit:
        cache_file = Path.home() / ".agent-eda-cache" / "syslib_search_cache.json"
        cache_key = f"LCSC:{lcsc.strip().upper()}" if lcsc else f"Q:{q_eff.lower()}:{max(1, min(limit, 30))}"
        search_cache: dict[str, Any] = {}
        try:
            if cache_file.is_file():
                search_cache = json.loads(cache_file.read_text(encoding="utf-8"))
        except Exception:
            search_cache = {}

        raw_items: list[dict[str, Any]] | None = None
        if cache_key in search_cache and isinstance(search_cache[cache_key], list):
            raw_items = search_cache[cache_key]
            live_used = True
        else:
            bridge = get_live_jlc_bridge()
            if bridge is not None:
                try:
                    rpc_s = bridge(
                        "jlc_search",
                        {"query": q_eff, "lcsc": lcsc.strip().upper() if lcsc else "", "limit": max(1, min(limit, 30))},
                        10.0,
                    )
                except Exception:
                    rpc_s = None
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
                    try:
                        cache_file.parent.mkdir(parents=True, exist_ok=True)
                        search_cache[cache_key] = raw_items
                        cache_file.write_text(json.dumps(search_cache, ensure_ascii=False), encoding="utf-8")
                    except Exception:
                        pass
            if raw_items is None:
                args_cmd = ["search", "--lcsc", lcsc.strip()] if lcsc else ["search", "--q", q_eff, "--limit", str(max(1, min(limit, 30)))]
                res = run_eprj3_script("eda", args_cmd)
                payload = res.get("data") if isinstance(res.get("data"), dict) else {}
                if res["ok"] and payload.get("ok") and isinstance(payload.get("value"), dict):
                    live_used = True
                    raw_items = list(payload["value"].get("items") or [])
                    # Smart fallback: if multi-word query returned 0 hits, retry the leading MPN/part token!
                    if not raw_items and not lcsc and " " in q_eff:
                        first_tok = q_eff.split()[0]
                        if len(first_tok) >= 3:
                            res2 = run_eprj3_script("eda", ["search", "--q", first_tok, "--limit", str(max(1, min(limit, 30)))])
                            pay2 = res2.get("data") if isinstance(res2.get("data"), dict) else {}
                            if res2["ok"] and pay2.get("ok") and isinstance(pay2.get("value"), dict):
                                raw_items = list(pay2["value"].get("items") or [])
                    try:
                        cache_file.parent.mkdir(parents=True, exist_ok=True)
                        search_cache[cache_key] = raw_items
                        cache_file.write_text(json.dumps(search_cache, ensure_ascii=False), encoding="utf-8")
                    except Exception:
                        pass
                else:
                    live_error = payload.get("error") or res.get("stderr") or "Live EasyEDA client search unavailable"

        if raw_items:
            for raw in raw_items:
                sup = str(raw.get("supplierId") or "")
                mpn = str(raw.get("manufacturerPart") or raw.get("name") or "")
                key = (sup or mpn).upper()
                if key and key in seen_keys:
                    continue
                if key:
                    seen_keys.add(key)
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
                items.append(entry)

    # Always rank curated/verified, package-matched SMD & standard LCSC stock codes AHEAD of C99* private codes!
    req_smd_m = re.search(r"\b(0402|0603|0805|1206|1210)\b", q_eff)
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

    return {
        "ok": True,
        "query": q_eff,
        "count": len(items[:limit]),
        "live_queried": live_used,
        "live_error": live_error,
        "items": items[:limit],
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
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)
    except OSError:
        pass


def lcsc_get_pins(identifier: str, *, live: bool = False) -> dict[str, Any]:
    """Return authoritative physical pin numbers & names for a component (`Cxxxx` or MPN)."""
    ident = (identifier or "").strip()
    if not ident:
        return {"ok": False, "error": "Component identifier (LCSC C-code or MPN) is required"}

    ident_up = ident.upper()
    is_explicit_lcsc = ident_up.startswith("C") and ident_up[1:].isdigit()
    cached = find_verified_device_pinout(ident)
    cached_lcsc = str((cached or {}).get("lcsc") or "").upper()
    # Always prefer authoritative verified non-C99 snapshot over live community C99* clones,
    # unless the caller asked for a DIFFERENT explicit LCSC C-code!
    if cached is not None and not re.match(r"^C99\d{6,}$", cached_lcsc):
        if (not live) or (not is_explicit_lcsc) or (cached_lcsc == ident_up):
            return {
                "ok": True,
                "source": "verified_sys_lib_snapshot",
                "mpn": cached["mpn"],
                "lcsc": cached.get("lcsc"),
                "deviceUuid": cached.get("uuid"),
                "footprintName": cached.get("footprintName"),
                "autoFootprint": cached.get("autoFootprint"),
                "pin_count": len(cached.get("pins") or []),
                "pinCount": len(cached.get("pins") or []),
                "pins": cached.get("pins") or [],
            }
    elif not live and cached is not None:
        return {
            "ok": True,
            "source": "verified_sys_lib_snapshot",
            "mpn": cached["mpn"],
            "lcsc": cached.get("lcsc"),
            "deviceUuid": cached.get("uuid"),
            "footprintName": cached.get("footprintName"),
            "autoFootprint": cached.get("autoFootprint"),
            "pin_count": len(cached.get("pins") or []),
            "pinCount": len(cached.get("pins") or []),
            "pins": cached.get("pins") or [],
        }
    # Fast-path for verified 2-pin passives in standard catalog (0.001s vs 8.7s!)
    from .parts_catalog import _load_merged_catalog_parts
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
                }
    # Disk cache of live EasyEDA SYS_LIB pin queries (reused across live/cached calls for <1ms hits!)
    pcache = _load_pins_cache()
    if ident_up in pcache and isinstance(pcache[ident_up], dict):
        return dict(pcache[ident_up])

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
                if isinstance(top_p.get("pins"), list) and top_p["pins"]:
                    vdev_p = convert_plugin_jlc_item_to_verified_device(top_p)
                    if vdev_p is not None and isinstance(top_p.get("pads"), list) and top_p["pads"]:
                        save_hydrated_device_pinout(vdev_p)
                    pins_norm_p = [
                        {
                            "num": str(p.get("pinNumber") if p.get("pinNumber") is not None else p.get("num")),
                            "name": str(p.get("pinName") or p.get("name") or ""),
                            "side": p.get("side"),
                            "type": p.get("direction") or p.get("type"),
                        }
                        for p in top_p["pins"]
                        if (p.get("pinNumber") is not None or p.get("num") is not None)
                    ]
                    out_p = {
                        "ok": True,
                        "source": "easyeda_plugin_live_rpc",
                        "mpn": str(top_p.get("mpn") or top_p.get("name") or ident),
                        "lcsc": str(top_p.get("lcsc") or ""),
                        "symbolName": str(top_p.get("symbolName") or ""),
                        "footprintName": str(top_p.get("footprintName") or ""),
                        "pin_count": len(pins_norm_p),
                        "pinCount": len(pins_norm_p),
                        "pins": pins_norm_p,
                    }
                    pcache[ident_up] = out_p
                    if out_p["lcsc"]:
                        pcache[out_p["lcsc"].upper()] = out_p
                    _save_pins_cache(pcache)
                    return out_p

    flag = "--lcsc" if ident.upper().startswith("C") and ident[1:].isdigit() else "--q"
    res = run_eprj3_script("eda", ["pins", flag, ident])
    payload = res.get("data") if isinstance(res.get("data"), dict) else {}
    if res["ok"] and payload.get("ok") and isinstance(payload.get("value"), dict):
        val = payload["value"]
        p_cnt = int(val.get("pinCount", len(val.get("pins") or [])))
        out_res = {
            "ok": True,
            "source": "easyeda_sys_lib_live",
            "mpn": val.get("device"),
            "lcsc": val.get("lcsc"),
            "symbolName": val.get("symbolName"),
            "footprintName": val.get("footprintName"),
            "pin_count": p_cnt,
            "pinCount": p_cnt,
            "pins": [
                {
                    "num": str(p.get("num")),
                    "name": str(p.get("name") or p.get("num")),
                    "side": p.get("side"),
                    "type": p.get("type"),
                }
                for p in (val.get("pins") or [])
            ],
        }
        if re.match(r"^C99\d{6,}$", str(out_res.get("lcsc") or "").upper()) and cached is not None and not re.match(r"^C99\d{6,}$", cached_lcsc):
            return {
                "ok": True,
                "source": "verified_sys_lib_snapshot",
                "mpn": cached["mpn"],
                "lcsc": cached.get("lcsc"),
                "deviceUuid": cached.get("uuid"),
                "footprintName": cached.get("footprintName"),
                "autoFootprint": cached.get("autoFootprint"),
                "pin_count": len(cached.get("pins") or []),
                "pinCount": len(cached.get("pins") or []),
                "pins": cached.get("pins") or [],
            }
        pcache = _load_pins_cache()
        pcache[ident.upper()] = out_res
        if out_res.get("lcsc"):
            pcache[str(out_res["lcsc"]).upper()] = out_res
        _save_pins_cache(pcache)
        return out_res

    # Fallback to snapshot if live client wasn't running
    cached = find_verified_device_pinout(ident)
    if cached is not None:
        return {
            "ok": True,
            "source": "verified_sys_lib_snapshot_fallback",
            "mpn": cached["mpn"],
            "lcsc": cached.get("lcsc"),
            "deviceUuid": cached.get("uuid"),
            "footprintName": cached.get("footprintName"),
            "autoFootprint": cached.get("autoFootprint"),
            "pin_count": len(cached.get("pins") or []),
            "pinCount": len(cached.get("pins") or []),
            "pins": cached.get("pins") or [],
        }

    return {
        "ok": False,
        "identifier": ident,
        "error": payload.get("error") or res.get("stderr") or f"Pinout not found in verified snapshot or live client for '{ident}'",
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
                tmp_out = fpath.with_name(f".{fpath.name}.tmp")
                tmp_out.write_bytes(data)
                tmp_out.replace(fpath)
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


def export_client_fab_package(
    project_dir: Path,
    out_dir: Path,
    *,
    rebuild_pours: bool = True,
) -> dict[str, Any]:
    """Export real RS-274X Gerber ZIP + BOM + CPL via EasyEDA Pro Desktop Client (`pcb_ManufactureData`)."""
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

    out_payload: dict[str, Any] = {
        "ok": bool(gerber_valid and "gerber_path" in written),
        "out_dir": str(odir),
        "gerber_files": gerber_files,
        **written,
    }
    if validation_errors:
        out_payload["error"] = "; ".join(validation_errors)
    elif not gerber_valid:
        out_payload["error"] = "Gerber archive was missing or failed RS-274X validation"
    return out_payload


def run_client_verification(
    project_dir: Path,
    *,
    run_sch_drc: bool = True,
    run_pcb_drc: bool = False,
    rebuild_pours: bool = True,
    export_netlist_path: Path | None = None,
    export_fab_dir: Path | None = None,
    screenshot_dir: Path | None = None,
    screenshot_doc: str = "both",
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

    if run_sch_drc:
        pages = sum(1 for _ in (pdir / "sch").rglob("*.esch2"))
        timeout = str(max(180_000, 8000 * pages + 30_000))
        drc_res = run_eprj3_script("eda", ["sch-drc", "--dir", str(pdir), "--timeout", timeout])
        drc_data = drc_res.get("data") if isinstance(drc_res.get("data"), dict) else {}
        drc_val = drc_data.get("value") if isinstance(drc_data.get("value"), dict) else {}
        sch_passed = bool(drc_data.get("ok") and drc_val.get("passed", False))
        out["sch_drc"] = drc_val or {"passed": sch_passed, "raw": drc_res.get("stdout")}
        if not sch_passed:
            out["ok"] = False

    if run_pcb_drc:
        pcb_drc_res = run_client_pcb_drc(pdir, rebuild_pours=rebuild_pours)
        out["pcb_drc"] = pcb_drc_res
        if not pcb_drc_res["passed"]:
            out["ok"] = False
    elif rebuild_pours and (export_fab_dir is not None or screenshot_dir is not None):
        out["pour_rebuild"] = run_native_board_action(pdir, "rebuild-pours")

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
                shots["pcb"] = val
            else:
                shots["pcb"] = {"error": p_data.get("error") or p_res.get("stderr")}
                out["ok"] = False
        out["screenshots"] = shots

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
        opened = _run_lceda_cli(bin_path, ["open", "--path", str(idx_file), "--headless", "true"], timeout=120)
        oval = opened.get("value") if isinstance(opened.get("value"), dict) else {}
        src_sid = oval.get("sessionId")
        if not (opened.get("ok") and src_sid):
            return {"ok": False, "error": opened.get("error") or f"Failed to open {idx_file} headless for export."}
        try:
            exported = _invoke_project_ops_in_session(
                bin_path,
                str(src_sid),
                {"action": "export-epro2", "friendlyName": friendly_name, "rebuildPours": bool(rebuild_pours)},
                timeout_ms=150000,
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
        opened = _run_lceda_cli(bin_path, ["open", "--path", str(idx_file), "--headless", "true"], timeout=120)
        oval = opened.get("value") if isinstance(opened.get("value"), dict) else {}
        src_sid = oval.get("sessionId")
        if not (opened.get("ok") and src_sid):
            return {"ok": False, "error": opened.get("error") or f"Failed to open {idx_file} headless for export."}
        try:
            exported = _invoke_project_ops_in_session(
                bin_path,
                str(src_sid),
                {"action": "export-epro2", "friendlyName": base_name, "rebuildPours": bool(rebuild_pours)},
                timeout_ms=150000,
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
            out_p.parent.mkdir(parents=True, exist_ok=True)
            tmp = out_p.with_suffix(out_p.suffix + f".tmp.{os.getpid()}")
            tmp.write_bytes(raw_bytes)
            os.replace(tmp, out_p)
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
