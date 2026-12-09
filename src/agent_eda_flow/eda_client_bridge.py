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
import tempfile
from pathlib import Path
from typing import Any

from .eprj3_bridge import run_eprj3_script
from .native_board import run_native_board_action
from .parts_catalog import search_standard_parts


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

    # Pass 2: Prefix / substring match on MPN or aliases (e.g. "STM32H750VBT6TR" -> "STM32H750VBT6")
    for dev in devices:
        mpn_u = str(dev.get("mpn") or "").upper()
        if mpn_u and (up.startswith(mpn_u) or mpn_u.startswith(up)):
            return dev
        for alias in dev.get("aliases") or []:
            au = str(alias).upper()
            if au and len(au) >= 6 and (up.startswith(au) or au in up):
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
        pnum = pd.get("number") if pd.get("number") is not None else pd.get("num")
        if pnum is None:
            continue
        px = round(float(pd.get("x", 0.0)), 3)
        py = round(float(pd.get("y", 0.0)), 3)
        pw = round(max(6.0, float(pd.get("width", pd.get("w", 24.0)))), 3)
        ph = round(max(6.0, float(pd.get("height", pd.get("h", 24.0)))), 3)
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
    if live and not basic_only:
        args_cmd = ["search", "--lcsc", lcsc.strip()] if lcsc else ["search", "--q", q_eff, "--limit", str(max(1, min(limit, 30)))]
        res = run_eprj3_script("eda", args_cmd)
        payload = res.get("data") if isinstance(res.get("data"), dict) else {}
        if res["ok"] and payload.get("ok") and isinstance(payload.get("value"), dict):
            live_used = True
            for raw in payload["value"].get("items") or []:
                sup = str(raw.get("supplierId") or "")
                mpn = str(raw.get("manufacturerPart") or raw.get("name") or "")
                key = (sup or mpn).upper()
                if key and key in seen_keys:
                    continue
                if key:
                    seen_keys.add(key)
                items.append(
                    {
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
                )
        else:
            live_error = payload.get("error") or res.get("stderr") or "Live EasyEDA client search unavailable"

    return {
        "ok": True,
        "query": q_eff,
        "count": len(items[:limit]),
        "live_queried": live_used,
        "live_error": live_error,
        "items": items[:limit],
    }


def lcsc_get_pins(identifier: str, *, live: bool = False) -> dict[str, Any]:
    """Return authoritative physical pin numbers & names for a component (`Cxxxx` or MPN)."""
    ident = (identifier or "").strip()
    if not ident:
        return {"ok": False, "error": "Component identifier (LCSC C-code or MPN) is required"}

    if not live:
        cached = find_verified_device_pinout(ident)
        if cached is not None:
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

    flag = "--lcsc" if ident.upper().startswith("C") and ident[1:].isdigit() else "--q"
    res = run_eprj3_script("eda", ["pins", flag, ident])
    payload = res.get("data") if isinstance(res.get("data"), dict) else {}
    if res["ok"] and payload.get("ok") and isinstance(payload.get("value"), dict):
        val = payload["value"]
        p_cnt = int(val.get("pinCount", len(val.get("pins") or [])))
        return {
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


def run_client_pcb_drc(project_dir: Path) -> dict[str, Any]:
    """Run EasyEDA Pro Desktop Client's native PCB DRC (`eda.pcb_Drc.check`) on a `.eprj3` folder."""
    pdir = project_dir.resolve()
    res = run_native_board_action(pdir, "pcb-drc")
    return {
        "ok": bool(res.get("passed", False)),
        "passed": bool(res.get("passed", False)),
        "total_violations": int(res.get("totalViolations", 0) or 0),
        "groups": res.get("groups") or [],
        "error": res.get("error"),
    }


def export_client_fab_package(project_dir: Path, out_dir: Path) -> dict[str, Any]:
    """Export real RS-274X Gerber ZIP + BOM + CPL via EasyEDA Pro Desktop Client (`pcb_ManufactureData`)."""
    pdir = project_dir.resolve()
    odir = out_dir.resolve()
    odir.mkdir(parents=True, exist_ok=True)
    res = run_native_board_action(pdir, "export-fab")
    if not res.get("passed"):
        return {"ok": False, "error": res.get("error") or "Client fab export failed"}
    written: dict[str, str] = {}
    for key, default_name in (("gerber", "Gerber.zip"), ("bom", "BOM.csv"), ("cpl", "CPL.csv")):
        entry = res.get(key)
        if isinstance(entry, dict) and entry.get("base64"):
            fname = str(entry.get("name") or default_name)
            dest = odir / fname
            dest.write_bytes(base64.b64decode(entry["base64"]))
            written[f"{key}_path"] = str(dest)
    return {"ok": "gerber_path" in written, "out_dir": str(odir), **written}


def run_client_verification(
    project_dir: Path,
    *,
    run_sch_drc: bool = True,
    run_pcb_drc: bool = False,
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
        drc_res = run_eprj3_script("eda", ["sch-drc", "--dir", str(pdir)])
        drc_data = drc_res.get("data") if isinstance(drc_res.get("data"), dict) else {}
        drc_val = drc_data.get("value") if isinstance(drc_data.get("value"), dict) else {}
        sch_passed = bool(drc_data.get("ok") and drc_val.get("passed", False))
        out["sch_drc"] = drc_val or {"passed": sch_passed, "raw": drc_res.get("stdout")}
        if not sch_passed:
            out["ok"] = False

    if run_pcb_drc:
        pcb_drc_res = run_client_pcb_drc(pdir)
        out["pcb_drc"] = pcb_drc_res
        if not pcb_drc_res["passed"]:
            out["ok"] = False

    if export_netlist_path is not None:
        nl_res = run_eprj3_script("eda", ["netlist", "--dir", str(pdir), "--out", str(export_netlist_path.resolve())])
        nl_data = nl_res.get("data") if isinstance(nl_res.get("data"), dict) else {}
        out["netlist"] = nl_data.get("value") if nl_data.get("ok") else {"error": nl_data.get("error") or nl_res.get("stderr")}

    if export_fab_dir is not None:
        out["fab_export"] = export_client_fab_package(pdir, export_fab_dir)

    if screenshot_dir is not None:
        sdir = screenshot_dir.resolve()
        sdir.mkdir(parents=True, exist_ok=True)
        shots: dict[str, Any] = {}
        if screenshot_doc in {"sch", "both"}:
            s_res = run_eprj3_script("eda", ["screenshot", "--dir", str(pdir), "--out", str(sdir), "--doc", "sch"])
            s_data = s_res.get("data") if isinstance(s_res.get("data"), dict) else {}
            shots["schematic"] = s_data.get("value") if s_data.get("ok") else {"error": s_data.get("error")}
        if screenshot_doc in {"pcb", "both"}:
            p_res = run_eprj3_script("eda", ["screenshot", "--dir", str(pdir), "--out", str(sdir), "--doc", "pcb"])
            p_data = p_res.get("data") if isinstance(p_res.get("data"), dict) else {}
            shots["pcb"] = p_data.get("value") if p_data.get("ok") else {"error": p_data.get("error")}
        out["screenshots"] = shots

    return out


def run_client_autoroute(project_dir: Path, *, timeout_ms: int = 300_000) -> dict[str, Any]:
    """Invoke EasyEDA Pro Desktop Client's native auto-router (`pcb_Document.autoRouting`) via `eda.js route`."""
    pdir = project_dir.resolve()
    res = run_eprj3_script("eda", ["route", "--dir", str(pdir), "--timeout", str(int(timeout_ms))])
    payload = res.get("data") if isinstance(res.get("data"), dict) else {}
    val = payload.get("value") if isinstance(payload.get("value"), dict) else {}
    ok = bool(res["ok"] and payload.get("ok") and val.get("routed", False))
    return {
        "ok": ok,
        "engine": "easyeda_pro_client_autorouter",
        "details": val if val else (payload.get("error") or res.get("stderr") or res.get("stdout")),
    }
