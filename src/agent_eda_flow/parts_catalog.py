"""Curated EasyEDA Pro `SYS_LIB` & JLCPCB Basic-First Standard Parts Resolver (`v1.0.0`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def get_standard_parts_path() -> Path:
    return Path(__file__).resolve().parent / "data" / "standard_parts.json"


def load_standard_parts(catalog_path: Path | None = None) -> dict[str, Any]:
    p = catalog_path or get_standard_parts_path()
    return json.loads(p.read_text(encoding="utf-8"))


def search_standard_parts(
    query: str = "",
    *,
    category: str | None = None,
    basic_only: bool = False,
    catalog_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Search verified JLCPCB/EasyEDA standard parts by value, MPN, LCSC C-code, or keyword."""
    parts = load_standard_parts(catalog_path).get("parts") or []
    q = query.strip().lower()
    cat = category.strip().lower() if category else None
    out: list[dict[str, Any]] = []
    for item in parts:
        if cat and str(item.get("category", "")).lower() != cat:
            continue
        if basic_only and not item.get("basic", False):
            continue
        if q:
            hay = " ".join(
                str(item.get(k, ""))
                for k in ("id", "category", "value", "mpn", "lcsc", "footprint", "notes")
            ).lower()
            if q not in hay:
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
