"""Curated EasyEDA Pro `SYS_LIB` & JLCPCB Basic-First Standard Parts Resolver (`v1.0.0`)."""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any


def get_standard_parts_path() -> Path:
    return Path(__file__).resolve().parent / "data" / "standard_parts.json"


def load_standard_parts(catalog_path: Path | None = None) -> dict[str, Any]:
    p = catalog_path or get_standard_parts_path()
    return json.loads(p.read_text(encoding="utf-8"))


@lru_cache(maxsize=2)
def _load_merged_catalog_parts(catalog_path_str: str = "") -> list[dict[str, Any]]:
    """Return 100%-verified EasyEDA Pro `SYS_LIB` entries from `standard_parts.json`."""
    return list(load_standard_parts(Path(catalog_path_str) if catalog_path_str else None).get("parts") or [])


def _normalize_search_text(text: str) -> str:
    return (
        (text or "")
        .lower()
        .replace("ω", "ohm")
        .replace("μ", "u")
        .replace("Ω", "ohm")
        .replace("±", " ")
        .replace("/", " ")
        .replace(",", " ")
    )


def search_standard_parts(
    query: str = "",
    *,
    category: str | None = None,
    basic_only: bool = False,
    catalog_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Search verified JLCPCB/EasyEDA standard + basic parts using multi-token normalized matching."""
    parts = _load_merged_catalog_parts(str(catalog_path) if catalog_path else "")
    q_norm = _normalize_search_text(query).strip()
    cat = category.strip().lower() if category else None
    cat_synonyms = {
        "res": "resistor", "resistor": "resistor", "电阻": "resistor",
        "cap": "capacitor", "capacitor": "capacitor", "电容": "capacitor",
        "ind": "inductor", "inductor": "inductor", "电感": "inductor",
        "diode": "diode", "schottky": "diode", "二极管": "diode",
        "led": "led", "灯": "led",
        "smd": "", "chip": "", "thick": "", "film": "", "mlcc": "capacitor", "power": "",
    }
    raw_tokens = [t for t in re.split(r"\s+", q_norm) if t]
    tokens: list[str] = []
    for tok in raw_tokens:
        mapped = cat_synonyms.get(tok, tok)
        if mapped:
            tokens.append(mapped)

    is_exact_lcsc_query = bool(re.fullmatch(r"c\d{3,12}", q_norm))
    out: list[dict[str, Any]] = []
    for item in parts:
        if cat and str(item.get("category", "")).lower() != cat:
            continue
        if basic_only and not item.get("basic", False):
            continue
        if is_exact_lcsc_query:
            if str(item.get("lcsc", "")).strip().lower() != q_norm:
                continue
        elif tokens:
            hay = _normalize_search_text(
                " ".join(
                    str(item.get(k, ""))
                    for k in ("id", "category", "value", "mpn", "lcsc", "footprint", "notes")
                )
            )
            # Also add bare unitless value variant (`10kohm` -> `10k`, `33ohm` -> `33`) so `10k` matches `10kΩ`!
            hay_compact = hay.replace("ohm", "")
            matched_all = True
            for tok in tokens:
                tok_bare = tok[:-3] if tok.endswith("ohm") and len(tok) > 3 else tok
                if tok not in hay and tok_bare not in hay_compact:
                    matched_all = False
                    break
            if not matched_all:
                continue
        out.append(item)
    return out


def resolve_part_by_lcsc_or_id(identifier: str, catalog_path: Path | None = None) -> dict[str, Any]:
    """Resolve an exact part entry by its catalog `id` (`cap.18pf_0603_c0g`) or LCSC code (`C1647`)."""
    ident = identifier.strip()
    ident_up = ident.upper()
    for item in load_standard_parts(catalog_path).get("parts") or []:
        if item["id"] == ident or str(item.get("lcsc", "")).upper() == ident_up:
            return item
    raise KeyError(f"Standard part not found for '{identifier}'")


_PREFIX_CATEGORY_MAP: dict[str, str] = {
    "R": "resistor",
    "C": "capacitor",
    "L": "inductor",
    "D": "diode",
    "LED": "led",
    "F": "fuse",
}

_HIGH_VOLT_NET_RE = re.compile(r"(?:24V|28V|36V|48V|VBUS_24|VIN_24|RAW_24|VALVE|DO\d+_OUT)", re.I)


def _norm_val_token(raw: str, category: str) -> str:
    """Normalize passive value strings (`10k`, `10KΩ`, `100nF 50V`, `0.1uF`) into a canonical lookup key."""
    s = (raw or "").strip().lower().replace("ω", "").replace("ohm", "").replace("μ", "u").replace(" ", "")
    if not s:
        return ""
    if category == "resistor":
        m = re.match(r"^(\d+(?:\.\d+)?)([kmg]?r?)", s)
        if not m:
            return s
        num = float(m.group(1))
        unit = m.group(2)
        if unit.startswith("k"):
            ohms = num * 1e3
        elif unit.startswith("m"):
            ohms = num * 1e6
        else:
            ohms = num
        return f"r:{ohms:.6g}"
    if category == "capacitor":
        m = re.match(r"^(\d+(?:\.\d+)?)(pf|nf|uf|f)", s)
        if not m:
            return s
        num = float(m.group(1))
        unit = m.group(2)
        scale = {"pf": 1e-12, "nf": 1e-9, "uf": 1e-6, "f": 1.0}[unit]
        return f"c:{num * scale:.6g}"
    if category == "inductor":
        m = re.match(r"^(\d+(?:\.\d+)?)(nh|uh|mh)", s)
        if not m:
            return s
        num = float(m.group(1))
        unit = m.group(2)
        scale = {"nh": 1e-9, "uh": 1e-6, "mh": 1e-3}[unit]
        return f"l:{num * scale:.6g}"
    return s


def _voltage_rating(item: dict[str, Any]) -> int:
    text = f"{item.get('value', '')} {item.get('notes', '')} {item.get('id', '')}"
    m = re.search(r"(\d{2,4})\s*V\b", text, re.I)
    return int(m.group(1)) if m else 25


@lru_cache(maxsize=2)
def _standard_parts_index(catalog_path_str: str = "") -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    parts = _load_merged_catalog_parts(catalog_path_str)
    by_lcsc: dict[str, dict[str, Any]] = {}
    by_mpn: dict[str, dict[str, Any]] = {}
    by_val: dict[str, list[dict[str, Any]]] = {}
    for item in parts:
        lcsc = str(item.get("lcsc") or "").strip().upper()
        mpn = str(item.get("mpn") or "").strip().upper()
        if lcsc:
            by_lcsc[lcsc] = item
        if mpn:
            by_mpn[mpn] = item
        cat = str(item.get("category") or "").strip().lower()
        tok = _norm_val_token(str(item.get("value") or ""), cat)
        if tok:
            by_val.setdefault(tok, []).append(item)
    return by_lcsc, by_mpn, by_val


def standardize_part_spec(pt: dict[str, Any], *, catalog_path: Path | None = None) -> tuple[dict[str, Any], bool]:
    """Standardize a normalized part dict against the JLCPCB Basic-First catalog (`standard_parts.json`).

    - Existing `lcsc` / `mpn`: enriches `supplier_footprint`, `jlcpcb_part_class` (`Basic Part` / `Extended Part`),
      and fills missing `mpn` / `footprint` / `value`.
    - Missing `lcsc` on 2-pin passives (`R`/`C`/`L`/`D`/`LED`/`F`): auto-binds the verified JLCPCB Basic-First
      LCSC `C`-code, MPN, and standard footprint, respecting 24V rail voltage derating (`>=50V` caps on 24V rails!).
    - Preserves `dnp` (`Add into BOM = no`, `Convert to PCB = yes`) without mutating real `Value`/`MPN` into `"NC"`.

    Returns `(updated_part, was_auto_bound)`.
    """
    by_lcsc, by_mpn, by_val = _standard_parts_index(str(catalog_path) if catalog_path else "")
    lcsc = str(pt.get("lcsc") or "").strip().upper()
    mpn = str(pt.get("mpn") or "").strip()
    pref = str(pt.get("ref_prefix") or "").strip().upper()
    pins = pt.get("pins") or {}
    val = str(pt.get("value") or "").strip()
    auto_bound = False

    matched: dict[str, Any] | None = None
    if lcsc and lcsc in by_lcsc:
        matched = by_lcsc[lcsc]
    elif mpn and mpn.upper() in by_mpn:
        matched = by_mpn[mpn.upper()]
    elif not lcsc and pref in _PREFIX_CATEGORY_MAP and len(pins) == 2:
        cat = _PREFIX_CATEGORY_MAP[pref]
        tok = _norm_val_token(val or mpn, cat)
        cands = by_val.get(tok) or []
        if cands:
            is_hv_rail = any(_HIGH_VOLT_NET_RE.search(str(n)) for n in pins.values())
            req_fp = str(pt.get("footprint") or "").upper()
            req_pkg_m = re.search(r"(0402|0603|0805|1206|SMA|SMB|SMC|SOD-323|SOT-23)", req_fp)
            req_pkg = req_pkg_m.group(1) if req_pkg_m else ""

            def _rank(c: dict[str, Any]) -> tuple[int, int, int, int]:
                vr = _voltage_rating(c)
                hv_ok = 0 if (not is_hv_rail or vr >= 50) else 1
                c_fp = str(c.get("footprint") or "").upper()
                pkg_exact = 0 if (req_pkg and req_pkg in c_fp) else (1 if req_pkg else 0)
                basic_ok = 0 if c.get("basic") else 1
                pkg_pref = 0 if c_fp.endswith("0603") else 1
                return (hv_ok, pkg_exact, basic_ok, pkg_pref)
            matched = min(cands, key=_rank)
            auto_bound = True

    if matched is not None:
        if not lcsc and matched.get("lcsc"):
            pt["lcsc"] = str(matched["lcsc"]).upper()
            auto_bound = True
        if (not mpn or mpn == pt.get("id") or mpn == val) and matched.get("mpn"):
            pt["mpn"] = str(matched["mpn"])
        if not pt.get("footprint") and matched.get("footprint"):
            pt["footprint"] = str(matched["footprint"])
        if not val and matched.get("value"):
            pt["value"] = str(matched["value"])
        pt["jlcpcb_part_class"] = "Basic Part" if matched.get("basic") else "Extended Part"
        pt["supplier_footprint"] = str(matched.get("footprint") or (pt.get("footprint") if isinstance(pt.get("footprint"), str) else ""))
    else:
        fp_s = pt.get("footprint")
        if isinstance(fp_s, str) and fp_s:
            pt.setdefault("supplier_footprint", fp_s)
        elif isinstance(fp_s, dict) and fp_s.get("name"):
            pt.setdefault("supplier_footprint", str(fp_s["name"]))
        if lcsc:
            pt.setdefault("jlcpcb_part_class", "Extended Part")

    if pt.get("lcsc"):
        pt["supplier"] = "LCSC"
    return pt, auto_bound
