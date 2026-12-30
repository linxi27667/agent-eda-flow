"""Curated EasyEDA Pro `SYS_LIB` & JLCPCB Basic-First Standard Parts Resolver (`v1.0.0`)."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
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
            from .eda_client_bridge import estimate_ipc_envelope_for_footprint

            out = dict(item)
            out.update(estimate_ipc_envelope_for_footprint(item.get("footprint")))
            return out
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

# Imperial <-> Metric (IEC) 2-terminal SMD chip code mappings
_IMPERIAL_CHIP_CODES: tuple[str, ...] = (
    "01005",
    "0201",
    "0402",
    "0603",
    "0805",
    "1206",
    "1210",
    "1812",
    "2010",
    "2512",
    "2920",
)
_METRIC_TO_IMPERIAL: dict[str, str] = {
    "0402": "01005",
    "0603": "0201",
    "1005": "0402",
    "1608": "0603",
    "2012": "0805",
    "3216": "1206",
    "3225": "1210",
    "4532": "1812",
    "5025": "2010",
    "6332": "2512",
    "7451": "2920",
}
_IMPERIAL_TO_METRIC: dict[str, str] = {v: k for k, v in _METRIC_TO_IMPERIAL.items()}
_METRIC_ONLY_CODES: frozenset[str] = frozenset(_METRIC_TO_IMPERIAL.keys()) - frozenset(_IMPERIAL_CHIP_CODES)

_DISCRETE_PACKAGE_SYNONYMS: dict[str, str] = {
    "DO-214AC": "SMA",
    "DO214AC": "SMA",
    "DO-214AA": "SMB",
    "DO214AA": "SMB",
    "DO-214AB": "SMC",
    "DO214AB": "SMC",
    "SOT-23": "SOT-23-3",
    "SOT23": "SOT-23-3",
    "SOT23-3": "SOT-23-3",
    "SOT23-5": "SOT-23-5",
    "SOT23-6": "SOT-23-6",
    "TSOT23-5": "TSOT-23-5",
    "TSOT23-6": "TSOT-23-6",
    "SOD123": "SOD-123",
    "SOD123F": "SOD-123F",
    "SOD123FL": "SOD-123F",
    "SOD-123FL": "SOD-123F",
    "SOD323": "SOD-323",
    "SOD523": "SOD-523",
    "SOD723": "SOD-723",
    "SOD882": "DFN1006",
    "SOD-882": "DFN1006",
    "DFN-1006": "DFN1006",
    "DFN_1006": "DFN1006",
    "DFN1006-2": "DFN1006",
    "DFN1006-2L": "DFN1006",
    "DFN-1006-2": "DFN1006",
}

_TWO_PIN_PACKAGES: frozenset[str] = frozenset(
    {
        *_IMPERIAL_CHIP_CODES,
        "SMA",
        "SMB",
        "SMC",
        "SOD-123",
        "SOD-123F",
        "SOD-323",
        "SOD-523",
        "SOD-723",
        "DFN1006",
    }
)

_DISCRETE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![A-Z0-9])(DO-?214A[CAB])(?![A-Z0-9])", re.I), "alias"),
    (re.compile(r"(?<![A-Z0-9])(TSOT-?23-\d+)(?![A-Z0-9])", re.I), "sot"),
    (re.compile(r"(?<![A-Z0-9])(SOT-?23(?:-\d+)?)(?![A-Z0-9])", re.I), "sot"),
    (re.compile(r"(?<![A-Z0-9])(SOT-?(?:223|89|323|363|523)(?:-\d+)?)(?![A-Z0-9])", re.I), "sot"),
    (re.compile(r"(?<![A-Z0-9])(SC-?70(?:-\d+)?)(?![A-Z0-9])", re.I), "sot"),
    (re.compile(r"(?<![A-Z0-9])(SOD-?(?:123FL?|323|523|723|882))(?![A-Z0-9])", re.I), "sod"),
    (re.compile(r"(?<![A-Z0-9])(DFN[-_]?1006(?:[-_]?2L?)?)(?![A-Z0-9])", re.I), "dfn"),
    (re.compile(r"(?<![A-Z0-9])(DFN[-_]?\d{3,4}(?:-\d+)?)(?![A-Z0-9])", re.I), "dfn"),
    (re.compile(r"(?<![A-Z0-9])(SM[ABC])(?=(?:[_-]|$|\s))", re.I), "smx"),
    (
        re.compile(
            r"(?<![A-Z0-9])((?:FC|VF|TF|F|T|W|L)?(?:BGA|QFN|QFP|SOIC|SOP|SSOP|TSSOP|MSOP|WSON|VSON)[-_]?\d+)(?![A-Z0-9])",
            re.I,
        ),
        "ic",
    ),
)

_CHIP_TOKEN_RE = re.compile(
    r"(?:^|[^A-Z0-9]|(?:RES|CAP|IND|LED|FUSE)[-_]?(?:SMD)?[-_]?|(?:[RCLFM]|LED))(01005|0201|0402|0603|0805|1206|1210|1812|2010|2512|2920|1005|1608|2012|3216|3225|4532|5025|6332|7451)(?=$|[^0-9])",
    re.I,
)


def _extract_raw_footprint_str(raw: Any) -> str:
    if isinstance(raw, dict):
        for k in ("name", "footprint", "package", "auto"):
            v = raw.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
        return ""
    return str(raw or "").strip()


def _infer_expected_pin_count_from_package(canon: str, raw: str = "") -> int | None:
    c = (canon or "").strip().upper()
    if not c:
        return None
    if c in _TWO_PIN_PACKAGES:
        return 2
    m_sot = re.match(r"^T?SOT-23-(\d+)$", c)
    if m_sot:
        return int(m_sot.group(1))
    m_ic = re.match(r"^(?:FC|VF|TF|F|T|W|L)?(?:BGA|QFN|QFP|SOIC|SOP|SSOP|TSSOP|MSOP|WSON|VSON|DFN\d+)-(\d+)$", c)
    if m_ic:
        return int(m_ic.group(1))
    m_p = re.search(r"(?:^|[-_])(\d+)P(?:[-_]|$)", (raw or "").upper())
    if m_p:
        return int(m_p.group(1))
    return None


def parse_package_info(raw: Any) -> dict[str, Any]:
    """Parse imperial, metric, and vendor-aliased footprint strings into a canonical package descriptor.

    Examples:
      - `R0201`, `C0201`, `RES-SMD_0201`, `0603(metric 0201)`, `0201 (0603 Metric)`, `metric 0603` -> `0201`
      - `R0402`, `1005`, `1005 metric`, `CAP-SMD_0402` -> `0402`
      - `R0603`, `1608`, `C1608` -> `0603`
      - `SMA_L4.3-W2.6-LS5.0-RD`, `DO-214AC` -> `SMA`
      - `DFN-1006-2`, `SOD-882`, `DFN1006` -> `DFN1006`
    """
    raw_s = _extract_raw_footprint_str(raw)
    if not raw_s:
        return {
            "raw": "",
            "canonical": "",
            "family": "",
            "imperial_code": "",
            "metric_code": "",
            "expected_pins": None,
            "known": False,
        }
    up = raw_s.upper()

    # 1. Check explicit IC / diode / transistor / DFN packages before generic 4-digit chip scan
    #    so e.g. `DFN1006` or `DFN2510-10` is never misparsed as a chip size code.
    for pat, fam in _DISCRETE_PATTERNS:
        m = pat.search(up)
        if not m:
            continue
        tok = m.group(1).upper().replace("_", "-")
        if fam == "ic":
            tok = re.sub(r"^([A-Z]+)(\d+)$", r"\1-\2", tok)
        elif fam == "sot":
            tok = re.sub(r"^(T?SOT)(\d+)", r"\1-\2", tok)
        elif fam == "sod":
            tok = re.sub(r"^SOD(\d+)", r"SOD-\1", tok)
        canon = _DISCRETE_PACKAGE_SYNONYMS.get(tok, tok)
        if canon.startswith("DFN-"):
            canon = "DFN" + canon[4:]
        return {
            "raw": raw_s,
            "canonical": canon,
            "family": "chip" if canon in _IMPERIAL_CHIP_CODES else fam,
            "imperial_code": canon if canon in _IMPERIAL_CHIP_CODES else "",
            "metric_code": _IMPERIAL_TO_METRIC.get(canon, ""),
            "expected_pins": _infer_expected_pin_count_from_package(canon, raw_s),
            "known": True,
        }

    # 2. Extract 4/5-digit chip size tokens (handles imperial, metric, and dual annotations like `0603(metric 0201)`)
    codes = [m.group(1) for m in _CHIP_TOKEN_RE.finditer(up)]
    has_metric_hint = bool(re.search(r"\bMETRIC\b|_METRIC\b|\bM(?:0402|0603|1005|1608|2012|3216|3225|5025|6332)\b|(?:0402|0603|1005|1608|2012|3216)M\b", up))
    if codes:
        resolved_imp = ""
        # 2a. Dual-code annotation (e.g. `0603(metric 0201)`, `0201 (0603 Metric)`, `1608 / 0603`)
        if len(codes) >= 2:
            for a in codes:
                for b in codes:
                    if a == b:
                        continue
                    if _METRIC_TO_IMPERIAL.get(a) == b:
                        resolved_imp = b
                        break
                    if _METRIC_TO_IMPERIAL.get(b) == a:
                        resolved_imp = a
                        break
                if resolved_imp:
                    break
        # 2b. Single code (or multiple identical codes)
        if not resolved_imp:
            code0 = codes[0]
            if code0 in _METRIC_ONLY_CODES:
                resolved_imp = _METRIC_TO_IMPERIAL[code0]
            elif has_metric_hint and code0 in _METRIC_TO_IMPERIAL:
                resolved_imp = _METRIC_TO_IMPERIAL[code0]
            elif code0 in _IMPERIAL_CHIP_CODES:
                resolved_imp = code0
        if resolved_imp:
            return {
                "raw": raw_s,
                "canonical": resolved_imp,
                "family": "chip",
                "imperial_code": resolved_imp,
                "metric_code": _IMPERIAL_TO_METRIC.get(resolved_imp, ""),
                "expected_pins": 2,
                "known": True,
            }

    return {
        "raw": raw_s,
        "canonical": "",
        "family": "",
        "imperial_code": "",
        "metric_code": "",
        "expected_pins": _infer_expected_pin_count_from_package("", raw_s),
        "known": False,
    }


def parse_canonical_package(raw: Any) -> str:
    """Return the canonical uppercase package identifier (e.g. `0201`, `0402`, `SMA`, `DFN1006`), or `""`."""
    return str(parse_package_info(raw).get("canonical") or "")


def packages_compatible(requested: Any, candidate: Any) -> bool:
    """Return True iff `candidate` package is physically compatible with `requested` package."""
    req_raw = _extract_raw_footprint_str(requested)
    if not req_raw or req_raw.upper() in {"AUTO", "SMD", "PASSIVE"}:
        return True
    cand_raw = _extract_raw_footprint_str(candidate)
    if not cand_raw:
        return False
    req_canon = parse_canonical_package(req_raw)
    cand_canon = parse_canonical_package(cand_raw)
    if req_canon and cand_canon:
        return req_canon == cand_canon
    if req_canon and not cand_canon:
        return False
    return req_raw.upper() == cand_raw.upper()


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


def _extract_voltage_rating_from_text(text: str) -> int | None:
    s = str(text or "")
    m_kv = re.search(r"(\d+(?:\.\d+)?)\s*kV\b", s, re.I)
    if m_kv:
        return int(round(float(m_kv.group(1)) * 1000.0))
    m_v = re.search(r"(\d{1,4})\s*V\b", s, re.I)
    if m_v:
        return int(m_v.group(1))
    return None


def _voltage_rating(item: dict[str, Any]) -> int:
    val_v = _extract_voltage_rating_from_text(str(item.get("value") or ""))
    if val_v is not None:
        return val_v
    notes_v = _extract_voltage_rating_from_text(f"{item.get('notes', '')} {item.get('id', '')}")
    return notes_v if notes_v is not None else 25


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


def standardize_part_spec(
    pt: dict[str, Any],
    *,
    catalog_path: Path | None = None,
    preferred_package: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """Standardize a normalized part dict against the JLCPCB Basic-First catalog (`standard_parts.json`).

    - Existing `lcsc` / `mpn`: enriches `supplier_footprint`, `jlcpcb_part_class` (`Basic Part` / `Extended Part`),
      and fills missing `mpn` / `footprint` / `value`.
    - Missing `lcsc` on 2-pin passives (`R`/`C`/`L`/`D`/`LED`/`F`):
      1. Applies electrical spec filtering first (24V+ rail capacitor derating `>=50V` and explicit voltage ratings);
      2. When an explicit footprint/package is requested (e.g. `R0201`, `C0201`, `R0402`, `0603(metric 0201)`),
         applies a **hard physical package filter** before ranking by Basic/price/stock. If no compatible
         package exists in the catalog, leaves `auto_bound=False`, never fills a fake `lcsc` or mismatched
         `R0603`, and records `part_match_status="UNMATCHED_PACKAGE"` and `missing_package_reason`.
      3. When no explicit footprint is requested, preserves Basic-First + optional `preferred_package` (or `0603` default).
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
    unmatched_pkg_reason: str | None = None

    matched: dict[str, Any] | None = None
    if lcsc and lcsc in by_lcsc:
        matched = by_lcsc[lcsc]
    elif mpn and mpn.upper() in by_mpn:
        matched = by_mpn[mpn.upper()]
    elif not lcsc and pref in _PREFIX_CATEGORY_MAP and len(pins) == 2:
        cat = _PREFIX_CATEGORY_MAP[pref]
        tok = _norm_val_token(val or mpn, cat)
        cands = list(by_val.get(tok) or [])
        req_fp_raw = _extract_raw_footprint_str(pt.get("footprint"))
        has_explicit_fp = bool(req_fp_raw) and req_fp_raw.upper() not in {"AUTO", "SMD", "PASSIVE"}
        req_pkg = parse_canonical_package(req_fp_raw) if has_explicit_fp else ""
        pref_pkg = parse_canonical_package(preferred_package) if (preferred_package and not has_explicit_fp) else ""

        is_hv_rail = any(_HIGH_VOLT_NET_RE.search(str(n)) for n in pins.values())
        req_val_v = _extract_voltage_rating_from_text(val) if cat == "capacitor" else None
        min_req_v = 0
        if cat == "capacitor":
            if is_hv_rail:
                min_req_v = max(min_req_v, 50)
            if req_val_v is not None:
                min_req_v = max(min_req_v, req_val_v)

        elec_cands = (
            [c for c in cands if _voltage_rating(c) >= min_req_v]
            if (cat == "capacitor" and min_req_v > 0)
            else list(cands)
        )

        def _commercial_rank(c: dict[str, Any], target_pref: str) -> tuple[int, int, float, int, int]:
            vr = _voltage_rating(c)
            hv_ok = 0 if (not is_hv_rail or cat != "capacitor" or vr >= 50) else 1
            c_canon = parse_canonical_package(c.get("footprint"))
            pref_hit = 0 if (target_pref and c_canon == target_pref) else (1 if target_pref else 0)
            basic_ok = 0 if c.get("basic") else 1
            raw_price = c.get("unit_price") or c.get("price")
            price_val = float(raw_price) if isinstance(raw_price, (int, float)) else 0.0
            raw_stock = c.get("stock")
            stock_neg = -int(raw_stock) if isinstance(raw_stock, (int, float)) else 0
            default_0603 = 0 if c_canon == "0603" else 1
            return (hv_ok, pref_hit, basic_ok + price_val * 1e-6, stock_neg, default_0603)

        if has_explicit_fp:
            pkg_cands = [c for c in elec_cands if packages_compatible(req_fp_raw, c.get("footprint"))]
            if pkg_cands:
                matched = min(pkg_cands, key=lambda c: _commercial_rank(c, req_pkg))
                auto_bound = True
                pt["part_match_status"] = "MATCHED"
                pt.pop("missing_package_reason", None)
            else:
                avail_pkgs = sorted(
                    {
                        parse_canonical_package(c.get("footprint")) or str(c.get("footprint") or "")
                        for c in cands
                        if c.get("footprint")
                    }
                )
                req_label = req_pkg or req_fp_raw
                if cat == "capacitor" and min_req_v > 0 and any(packages_compatible(req_fp_raw, c.get("footprint")) for c in cands):
                    unmatched_pkg_reason = (
                        f"Catalog {cat} value '{val or mpn}' in package '{req_label}' fails voltage derating "
                        f"(required >={min_req_v}V; requested footprint='{req_fp_raw}')."
                    )
                else:
                    unmatched_pkg_reason = (
                        f"No catalog {cat} matching value '{val or mpn}' with compatible package '{req_label}' "
                        f"(requested footprint='{req_fp_raw}'; available packages={avail_pkgs})."
                    )
                pt["part_match_status"] = "UNMATCHED_PACKAGE"
                pt["missing_package_reason"] = unmatched_pkg_reason
        elif cands:
            pool = elec_cands if elec_cands else cands
            matched = min(pool, key=lambda c: _commercial_rank(c, pref_pkg))
            auto_bound = True
            pt["part_match_status"] = "MATCHED"
            pt.pop("missing_package_reason", None)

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
        pt.setdefault("part_match_status", "MATCHED")
    elif unmatched_pkg_reason is None:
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


def audit_part_consistency(
    pt: dict[str, Any],
    *,
    catalog_path: Path | None = None,
    expected_pad_count: int | None = None,
) -> dict[str, Any]:
    """Structured MPN / LCSC / canonical-package / pad-count consistency check.

    - Returns `status="MISMATCH"` on conflicting LCSC-vs-MPN, incompatible requested-vs-supplier/catalog
      package, or incompatible pin/pad count.
    - Returns `status="PENDING_VERIFICATION"` whenever any required fact (MPN, LCSC, footprint, catalog entry,
      or pad count) is missing and cannot be confirmed offline.
    - Returns `status="VERIFIED"` only when all checked facts are present and mutually consistent.
    """
    by_lcsc, by_mpn, _ = _standard_parts_index(str(catalog_path) if catalog_path else "")
    part_id = str(pt.get("id") or pt.get("designator") or "").strip()
    lcsc = str(pt.get("lcsc") or "").strip().upper()
    mpn = str(pt.get("mpn") or "").strip()
    req_fp_raw = _extract_raw_footprint_str(pt.get("footprint"))
    sup_fp_raw = _extract_raw_footprint_str(pt.get("supplier_footprint"))
    req_pkg_info = parse_package_info(req_fp_raw)
    sup_pkg_info = parse_package_info(sup_fp_raw)

    mismatches: list[dict[str, Any]] = []
    pending_checks: list[dict[str, Any]] = []

    if not lcsc:
        pending_checks.append({"field": "lcsc", "reason": "missing_lcsc_code"})
    if not mpn:
        pending_checks.append({"field": "mpn", "reason": "missing_mpn"})
    if not req_fp_raw:
        pending_checks.append({"field": "footprint", "reason": "missing_footprint"})

    cat_by_lcsc = by_lcsc.get(lcsc) if lcsc else None
    cat_by_mpn = by_mpn.get(mpn.upper()) if mpn else None
    cat_entry = cat_by_lcsc or cat_by_mpn

    if lcsc and cat_by_lcsc is None:
        pending_checks.append({"field": "lcsc", "reason": "lcsc_not_in_local_catalog", "value": lcsc})
    if cat_by_lcsc is not None and mpn:
        cat_mpn = str(cat_by_lcsc.get("mpn") or "").strip()
        if cat_mpn and cat_mpn.upper() != mpn.upper():
            mismatches.append(
                {
                    "code": "LCSC_MPN_MISMATCH",
                    "lcsc": lcsc,
                    "requested_mpn": mpn,
                    "catalog_mpn": cat_mpn,
                }
            )
    if cat_by_mpn is not None and lcsc:
        cat_lcsc = str(cat_by_mpn.get("lcsc") or "").strip().upper()
        if cat_lcsc and cat_lcsc != lcsc and cat_by_lcsc is None:
            mismatches.append(
                {
                    "code": "MPN_LCSC_MISMATCH",
                    "mpn": mpn,
                    "requested_lcsc": lcsc,
                    "catalog_lcsc": cat_lcsc,
                }
            )

    if req_fp_raw and sup_fp_raw and not packages_compatible(req_fp_raw, sup_fp_raw):
        mismatches.append(
            {
                "code": "SUPPLIER_PACKAGE_MISMATCH",
                "requested_footprint": req_fp_raw,
                "requested_canonical": req_pkg_info["canonical"],
                "supplier_footprint": sup_fp_raw,
                "supplier_canonical": sup_pkg_info["canonical"],
            }
        )
    if cat_entry is not None:
        cat_fp_raw = _extract_raw_footprint_str(cat_entry.get("footprint"))
        if req_fp_raw and cat_fp_raw and not packages_compatible(req_fp_raw, cat_fp_raw):
            mismatches.append(
                {
                    "code": "CATALOG_PACKAGE_MISMATCH",
                    "requested_footprint": req_fp_raw,
                    "requested_canonical": req_pkg_info["canonical"],
                    "catalog_footprint": cat_fp_raw,
                    "catalog_canonical": parse_canonical_package(cat_fp_raw),
                }
            )

    pins = pt.get("pins")
    actual_pad_count: int | None = None
    if expected_pad_count is not None:
        actual_pad_count = int(expected_pad_count)
    elif isinstance(pt.get("pad_count"), int):
        actual_pad_count = int(pt["pad_count"])
    elif isinstance(pins, dict) and pins:
        actual_pad_count = len(pins)
    elif isinstance(pins, (list, tuple)) and pins:
        actual_pad_count = len(pins)

    pkg_expected_pins = req_pkg_info.get("expected_pins") or (
        parse_package_info(cat_entry.get("footprint")).get("expected_pins") if cat_entry else None
    )
    if actual_pad_count is None:
        pending_checks.append({"field": "pad_count", "reason": "missing_pad_or_pin_count"})
    elif pkg_expected_pins is None:
        pending_checks.append({"field": "pad_count", "reason": "unverified_package_pin_count", "actual_pad_count": actual_pad_count})
    else:
        # Allow +1 exposed thermal pad (EP) on QFN/DFN/SOIC/MSOP/WSON/VSON packages
        allows_ep = bool(re.match(r"^(?:T|W|VF)?(?:QFN|DFN|SOIC|SOP|MSOP|TSSOP|WSON|VSON)", req_pkg_info["canonical"]))
        valid_counts = {pkg_expected_pins, pkg_expected_pins + 1} if allows_ep else {pkg_expected_pins}
        if actual_pad_count not in valid_counts:
            mismatches.append(
                {
                    "code": "PAD_COUNT_MISMATCH",
                    "actual_pad_count": actual_pad_count,
                    "expected_pad_count": pkg_expected_pins,
                    "canonical_package": req_pkg_info["canonical"],
                }
            )

    if pt.get("part_match_status") == "UNMATCHED_PACKAGE":
        pending_checks.append(
            {
                "field": "package_availability",
                "reason": str(pt.get("missing_package_reason") or "unmatched_package"),
            }
        )

    if mismatches:
        status = "MISMATCH"
    elif pending_checks:
        status = "PENDING_VERIFICATION"
    else:
        status = "VERIFIED"

    return {
        "id": part_id,
        "status": status,
        "ok": status == "VERIFIED",
        "mpn": mpn,
        "lcsc": lcsc,
        "footprint": req_fp_raw,
        "canonical_package": req_pkg_info["canonical"],
        "supplier_footprint": sup_fp_raw,
        "supplier_canonical_package": sup_pkg_info["canonical"],
        "actual_pad_count": actual_pad_count,
        "expected_pad_count": pkg_expected_pins,
        "catalog_matched": cat_entry is not None,
        "mismatches": mismatches,
        "pending_checks": pending_checks,
    }


def audit_parts_consistency(
    parts: list[dict[str, Any]],
    *,
    catalog_path: Path | None = None,
) -> dict[str, Any]:
    """Batch consistency audit across a BOM/part list."""
    rows = [audit_part_consistency(pt, catalog_path=catalog_path) for pt in parts]
    return {
        "total": len(rows),
        "verified": sum(1 for r in rows if r["status"] == "VERIFIED"),
        "pending_verification": sum(1 for r in rows if r["status"] == "PENDING_VERIFICATION"),
        "mismatches": sum(1 for r in rows if r["status"] == "MISMATCH"),
        "ok": all(r["status"] != "MISMATCH" for r in rows),
        "parts": rows,
    }


def extract_voltage_rating_v(item: dict[str, Any]) -> float | None:
    """Extract numeric voltage rating in Volts from catalog metadata (`6.3V`, `6v3`, `50V`, `2kV`)."""
    explicit = item.get("rated_voltage_v")
    if isinstance(explicit, (int, float)) and not isinstance(explicit, bool) and float(explicit) > 0:
        return float(explicit)

    for text in (str(item.get("value") or ""), str(item.get("notes") or ""), str(item.get("id") or "")):
        if not text:
            continue
        m_kv = re.search(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*kV\b", text, re.I)
        if m_kv:
            return float(m_kv.group(1)) * 1000.0
        # Avoid matching "24V->5V" target rail descriptions when a real rating like "60V" appears first
        m_v = re.search(r"(?<![A-Za-z0-9.>/-])(\d+(?:\.\d+)?)\s*V(?:DC|RMS)?\b", text, re.I)
        if m_v:
            return float(m_v.group(1))
        m_vx = re.search(r"(?:^|[_-])(\d+)v(\d+)(?:[_-]|$)", text, re.I)
        if m_vx:
            return float(f"{m_vx.group(1)}.{m_vx.group(2)}")
    return None


def extract_current_rating_a(item: dict[str, Any]) -> float | None:
    """Extract numeric current rating in Amperes from catalog metadata (`3.5A`, `250mA`, `1.1A`, `1a1`)."""
    explicit = item.get("rated_current_a")
    if isinstance(explicit, (int, float)) and not isinstance(explicit, bool) and float(explicit) > 0:
        return float(explicit)

    for text in (str(item.get("value") or ""), str(item.get("notes") or ""), str(item.get("id") or "")):
        if not text:
            continue
        m_ma = re.search(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*mA\b", text)
        if m_ma:
            return float(m_ma.group(1)) / 1000.0
        m_a = re.search(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*A(?:\+)?(?![A-Za-z0-9])", text)
        if m_a:
            return float(m_a.group(1))
        m_ax = re.search(r"(?:^|[_-])(\d+)a(\d+)(?:[_-]|$)", text, re.I)
        if m_ax:
            return float(f"{m_ax.group(1)}.{m_ax.group(2)}")
    return None


def extract_power_rating_w(item: dict[str, Any]) -> float | None:
    """Extract numeric power rating in Watts from catalog metadata (`1/4W`, `250mW`, `1W`, `600W`)."""
    explicit = item.get("power_rating_w")
    if isinstance(explicit, (int, float)) and not isinstance(explicit, bool) and float(explicit) > 0:
        return float(explicit)

    for text in (str(item.get("value") or ""), str(item.get("notes") or ""), str(item.get("id") or "")):
        if not text:
            continue
        m_frac = re.search(r"(?<![A-Za-z0-9.])(\d+)\s*/\s*(\d+)\s*W\b", text, re.I)
        if m_frac and int(m_frac.group(2)) > 0:
            return float(m_frac.group(1)) / float(m_frac.group(2))
        m_mw = re.search(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*mW\b", text)
        if m_mw:
            return float(m_mw.group(1)) / 1000.0
        m_w = re.search(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*W\b", text)
        if m_w:
            return float(m_w.group(1))

    # Standard EIA thick-film chip resistor nominal power ratings when notes omit explicit wattage
    cat = str(item.get("category") or "").strip().lower()
    if cat == "resistor":
        canon = parse_canonical_package(item.get("footprint"))
        chip_w = {
            "0201": 0.05,
            "0402": 0.0625,
            "0603": 0.1,
            "0805": 0.125,
            "1206": 0.25,
            "1210": 0.5,
            "2010": 0.75,
            "2512": 1.0,
        }
        if canon in chip_w:
            return chip_w[canon]
    return None


def query_compatible_parts(
    *,
    category: str | None = None,
    value: str | None = None,
    query: str = "",
    packages: Sequence[str] | str | None = None,
    preferred_package: str | None = None,
    min_voltage_v: float | None = None,
    operating_voltage_v: float | None = None,
    voltage_derating_factor: float = 1.0,
    min_current_a: float | None = None,
    operating_current_a: float | None = None,
    current_derating_factor: float = 1.0,
    min_power_w: float | None = None,
    basic_only: bool = False,
    prefer_basic: bool = True,
    density_tier: str | None = None,
    catalog_path: Path | None = None,
    include_rejected: bool = False,
) -> list[dict[str, Any]] | dict[str, Any]:
    """Query multiple compatible catalog candidates using electrical, package, derating, and Basic-library filters.

    Hard electrical and physical package filters always run BEFORE commercial preference ranking
    (Basic part class, preferred package, price/stock). Does not mutate cached catalog entries or
    alter `standardize_part_spec` behavior.
    """
    parts = _load_merged_catalog_parts(str(catalog_path) if catalog_path else "")

    cat_synonyms = {
        "res": "resistor",
        "resistor": "resistor",
        "cap": "capacitor",
        "capacitor": "capacitor",
        "mlcc": "capacitor",
        "ind": "inductor",
        "inductor": "inductor",
        "diode": "diode",
        "schottky": "diode",
        "led": "led",
        "tvs": "protection",
        "fuse": "protection",
        "protection": "protection",
        "power": "power_ic",
        "regulator": "power_ic",
        "power_ic": "power_ic",
        "mcu": "mcu",
        "bus": "bus_ic",
        "bus_ic": "bus_ic",
        "crystal": "crystal",
        "xtal": "crystal",
    }
    cat_filter = cat_synonyms.get(category.strip().lower(), category.strip().lower()) if category else None

    pkg_list: list[str] = []
    if isinstance(packages, str):
        if packages.strip():
            pkg_list = [packages.strip()]
    elif packages is not None:
        pkg_list = [str(p).strip() for p in packages if str(p).strip()]

    pref_canon = parse_canonical_package(preferred_package) if preferred_package else ""
    tier_filter = density_tier.strip().lower() if density_tier else None

    val_str = (value or "").strip()
    val_tok = _norm_val_token(val_str, cat_filter or "") if (val_str and cat_filter in {"resistor", "capacitor", "inductor"}) else ""
    q_tokens = [t for t in re.split(r"\s+", _normalize_search_text(query).strip()) if t]

    req_voltage_v = max(
        float(min_voltage_v) if min_voltage_v is not None else 0.0,
        (float(operating_voltage_v) * max(1.0, float(voltage_derating_factor)))
        if operating_voltage_v is not None
        else 0.0,
    )
    req_current_a = max(
        float(min_current_a) if min_current_a is not None else 0.0,
        (float(operating_current_a) * max(1.0, float(current_derating_factor)))
        if operating_current_a is not None
        else 0.0,
    )
    req_power_w = float(min_power_w) if min_power_w is not None else 0.0

    compatible: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []

    for item in parts:
        item_cat = str(item.get("category") or "").strip().lower()
        if cat_filter and item_cat != cat_filter:
            continue

        if val_str:
            if val_tok and item_cat in {"resistor", "capacitor", "inductor"}:
                if _norm_val_token(str(item.get("value") or ""), item_cat) != val_tok:
                    continue
            else:
                hay_val = _normalize_search_text(f"{item.get('value', '')} {item.get('mpn', '')} {item.get('id', '')}")
                if _normalize_search_text(val_str) not in hay_val:
                    continue

        if q_tokens:
            hay = _normalize_search_text(
                " ".join(str(item.get(k, "")) for k in ("id", "category", "value", "mpn", "lcsc", "footprint", "notes"))
            )
            hay_compact = hay.replace("ohm", "")
            if not all(
                (tok in hay or ((tok[:-3] if tok.endswith("ohm") and len(tok) > 3 else tok) in hay_compact))
                for tok in q_tokens
            ):
                continue

        reasons: list[str] = []
        canon_pkg = parse_canonical_package(item.get("footprint"))
        rated_v = extract_voltage_rating_v(item)
        rated_a = extract_current_rating_a(item)
        rated_w = extract_power_rating_w(item)

        if pkg_list and not any(packages_compatible(req_p, item.get("footprint")) for req_p in pkg_list):
            reasons.append(f"PACKAGE_INCOMPATIBLE: footprint '{item.get('footprint')}' not in {pkg_list}")

        if basic_only and not item.get("basic", False):
            reasons.append("NOT_BASIC_PART: basic_only=True")

        if tier_filter:
            item_tier = str(item.get("density_tier") or ("compact" if canon_pkg in {"0201", "0402"} else "standard")).lower()
            if item_tier != tier_filter:
                reasons.append(f"DENSITY_TIER_MISMATCH: item_tier='{item_tier}' != '{tier_filter}'")

        if req_voltage_v > 0.0:
            if rated_v is None:
                reasons.append(f"VOLTAGE_RATING_UNVERIFIED: required>={req_voltage_v:.2f}V")
            elif rated_v + 1e-9 < req_voltage_v:
                reasons.append(
                    f"VOLTAGE_DERATING_INSUFFICIENT: rated={rated_v:g}V < required={req_voltage_v:.2f}V"
                )

        if req_current_a > 0.0:
            if rated_a is None:
                reasons.append(f"CURRENT_RATING_UNVERIFIED: required>={req_current_a:.3f}A")
            elif rated_a + 1e-9 < req_current_a:
                reasons.append(
                    f"CURRENT_DERATING_INSUFFICIENT: rated={rated_a:g}A < required={req_current_a:.3f}A"
                )

        if req_power_w > 0.0:
            if rated_w is None:
                reasons.append(f"POWER_RATING_UNVERIFIED: required>={req_power_w:.4f}W")
            elif rated_w + 1e-9 < req_power_w:
                reasons.append(
                    f"POWER_DERATING_INSUFFICIENT: rated={rated_w:g}W < required={req_power_w:.4f}W"
                )

        enriched = dict(item)
        enriched["canonical_package"] = canon_pkg
        enriched["rated_voltage_v"] = rated_v
        enriched["rated_current_a"] = rated_a
        enriched["power_rating_w"] = rated_w
        enriched["jlcpcb_part_class"] = "Basic Part" if item.get("basic") else "Extended Part"
        enriched["voltage_derating_ratio"] = (
            round(rated_v / float(operating_voltage_v), 3)
            if (rated_v is not None and operating_voltage_v is not None and float(operating_voltage_v) > 0)
            else None
        )
        enriched["current_derating_ratio"] = (
            round(rated_a / float(operating_current_a), 3)
            if (rated_a is not None and operating_current_a is not None and float(operating_current_a) > 0)
            else None
        )

        if reasons:
            rejected.append({"entry": enriched, "reasons": reasons})
        else:
            compatible.append(enriched)

    def _sort_key(c: dict[str, Any]) -> tuple[int, int, float, float, str, str]:
        c_pkg = str(c.get("canonical_package") or "")
        pref_rank = 0 if (pref_canon and c_pkg == pref_canon) else (1 if pref_canon else 0)
        basic_rank = (0 if c.get("basic") else 1) if prefer_basic else 0
        raw_price = c.get("unit_price") or c.get("price")
        price_val = float(raw_price) if isinstance(raw_price, (int, float)) else 0.0
        v_margin = -(float(c["voltage_derating_ratio"])) if isinstance(c.get("voltage_derating_ratio"), (int, float)) else 0.0
        return (pref_rank, basic_rank, price_val, v_margin, c_pkg, str(c.get("lcsc") or c.get("id") or ""))

    compatible.sort(key=_sort_key)

    if include_rejected:
        return {
            "compatible": compatible,
            "rejected": rejected,
            "filters": {
                "category": cat_filter,
                "value": val_str or None,
                "packages": pkg_list,
                "required_voltage_v": round(req_voltage_v, 3) if req_voltage_v > 0 else None,
                "required_current_a": round(req_current_a, 4) if req_current_a > 0 else None,
                "required_power_w": round(req_power_w, 4) if req_power_w > 0 else None,
                "basic_only": basic_only,
                "density_tier": tier_filter,
            },
        }
    return compatible
