"""JLCPCB SMT Feeder-Fee (`¥20 / Extended Part`) & Basic-Library BOM Optimizer.

Inspired by `Bouni/kicad-jlcpcb-tools`: groups all BOM lines by `(LCSC, MPN, Value, Footprint)`,
classifies JLCPCB Basic (`¥0` feeder setup fee) vs Extended (`¥20` feeder setup fee per unique line),
recommends 1:1 drop-in JLCPCB Basic Part replacements for generic passives (`0402/0603/0805/1206`),
and optionally queries live LCSC stock when `--live` is enabled.
"""

from __future__ import annotations

import json
import re
import urllib.request
from pathlib import Path
from typing import Any

from .physics_solver import parse_eng_value

PKG_RE = re.compile(r"(0402|0603|0805|1206|1210|SOT-23|SOT-223|SOIC-8|SOP-8|SOD-323|SMA|SMB|CASE-A|CASE-B)", re.IGNORECASE)


def load_basic_db() -> dict[str, Any]:
    p = Path(__file__).resolve().parent / "data" / "jlcpcb_basic_parts.json"
    raw = json.loads(p.read_text(encoding="utf-8"))
    clean_set: dict[str, dict[str, Any]] = {}
    for code, entry in (raw.get("basic_lcsc_set") or {}).items():
        if "_" not in code and "alias" not in entry:
            clean_set[code.upper()] = entry
    return {
        "feeder_fee_cny": float(raw.get("feeder_fee_cny_per_extended_part", 20.0)),
        "parts": clean_set,
    }


def _extract_pkg(footprint: str) -> str:
    m = PKG_RE.search(footprint or "")
    if m:
        return m.group(1).upper().replace("SOP-8", "SOIC-8")
    return ""


def _query_lcsc_live(lcsc_code: str, timeout_s: float = 3.0) -> dict[str, Any] | None:
    url = f"https://wmsc.lcsc.com/ftps/wm/product/detail?productCode={lcsc_code}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) agent-eda-flow/0.3",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
        res = payload.get("result") or {}
        if not res:
            return None
        return {
            "stock": int(res.get("stockNumber") or 0),
            "mpn": str(res.get("productModel") or ""),
            "brand": str(res.get("brandNameEn") or ""),
        }
    except Exception:
        return None


def optimize_bom_from_enet(enet: dict[str, Any], *, live_stock: bool = False) -> dict[str, Any]:
    """Analyze BOM lines for JLCPCB Basic vs Extended SMT feeder fees & suggest Basic alternatives."""
    db = load_basic_db()
    basic_parts: dict[str, dict[str, Any]] = db["parts"]
    fee_per_ext: float = db["feeder_fee_cny"]

    # Build `(kind, pkg)` index for fast 1:1 Basic passive replacement lookup
    by_kind_pkg: dict[tuple[str, str], list[tuple[str, float, str]]] = {}
    for code, meta in basic_parts.items():
        k = str(meta.get("kind") or "")
        pkg = str(meta.get("pkg") or "")
        if k in {"R", "C"} and pkg:
            by_kind_pkg.setdefault((k, pkg), []).append((code, float(meta.get("val") or 0.0), str(meta.get("label") or "")))

    groups: dict[str, dict[str, Any]] = {}
    for _cid, comp in (enet.get("components") or {}).items():
        props = comp.get("props") or {}
        add_bom = str(props.get("Add into BOM") or "yes").strip().lower()
        if add_bom in {"no", "false", "0"}:
            continue
        des = str(props.get("Designator") or "").strip()
        if not des or des.upper().startswith(("TP", "MARK")):
            continue
        lcsc = str(props.get("Supplier Part") or "").strip().upper()
        mpn = str(props.get("Manufacturer Part") or "").strip()
        val = str(props.get("Value") or "").strip()
        fp = str(props.get("FootprintName") or "").strip()
        gkey = lcsc if lcsc else f"NOLCSC:{mpn}:{val}:{fp}"
        entry = groups.setdefault(
            gkey,
            {
                "lcsc": lcsc,
                "mpn": mpn,
                "value": val,
                "footprint": fp,
                "qty": 0,
                "designators": [],
            },
        )
        entry["qty"] += 1
        entry["designators"].append(des)

    line_items: list[dict[str, Any]] = []
    recommendations: list[dict[str, Any]] = []
    basic_lines = 0
    extended_lines = 0
    missing_lcsc_lines = 0
    stock_warnings: list[dict[str, Any]] = []

    for _gkey, grp in sorted(groups.items(), key=lambda kv: (-kv[1]["qty"], kv[0])):
        lcsc = grp["lcsc"]
        des_list = sorted(grp["designators"])
        ref0 = des_list[0]
        m_pref = re.match(r"^([A-Za-z]+)", ref0)
        kind = m_pref.group(1).upper() if m_pref else ""

        if not lcsc:
            tier = "missing_lcsc"
            missing_lcsc_lines += 1
        elif lcsc in basic_parts:
            tier = "basic"
            basic_lines += 1
        else:
            tier = "extended"
            extended_lines += 1

        rec_basic: dict[str, Any] | None = None
        if tier != "basic" and kind in {"R", "C"}:
            pkg = _extract_pkg(grp["footprint"])
            parsed = parse_eng_value(grp["value"] or grp["mpn"], expected_kind=kind)
            if pkg and parsed is not None:
                candidates = by_kind_pkg.get((kind, pkg), [])
                for b_code, b_val, b_lbl in candidates:
                    if b_val == 0.0 and parsed == 0.0:
                        rec_basic = {"suggested_lcsc": b_code, "label": b_lbl}
                        break
                    if b_val > 0 and parsed > 0 and abs(parsed - b_val) / b_val <= 0.005:
                        rec_basic = {"suggested_lcsc": b_code, "label": b_lbl}
                        break

        live_info = _query_lcsc_live(lcsc) if (live_stock and lcsc.startswith("C")) else None
        if live_info is not None and live_info["stock"] < max(20, grp["qty"] * 5):
            stock_warnings.append(
                {
                    "lcsc": lcsc,
                    "mpn": grp["mpn"],
                    "qty_needed": grp["qty"],
                    "stock_available": live_info["stock"],
                }
            )

        item_out: dict[str, Any] = {
            "lcsc": lcsc,
            "tier": tier,
            "qty": grp["qty"],
            "value": grp["value"],
            "mpn": grp["mpn"],
            "footprint": grp["footprint"],
            "designators": des_list,
        }
        if live_info is not None:
            item_out["live_stock"] = live_info["stock"]
        if rec_basic is not None:
            item_out["basic_alternative"] = rec_basic
            recommendations.append(
                {
                    "current_lcsc": lcsc or "(none)",
                    "designators": des_list,
                    "value": grp["value"],
                    "footprint": grp["footprint"],
                    "suggested_basic_lcsc": rec_basic["suggested_lcsc"],
                    "suggested_label": rec_basic["label"],
                    "saves_feeder_fee_cny": fee_per_ext,
                }
            )
        line_items.append(item_out)

    est_current_fee = round(extended_lines * fee_per_ext, 2)
    est_savable_fee = round(len(recommendations) * fee_per_ext, 2)

    return {
        "summary": {
            "unique_bom_lines": len(line_items),
            "total_bom_placements": sum(x["qty"] for x in line_items),
            "basic_part_lines": basic_lines,
            "extended_part_lines": extended_lines,
            "missing_lcsc_lines": missing_lcsc_lines,
            "estimated_extended_feeder_fee_cny": est_current_fee,
            "optimizable_passive_lines": len(recommendations),
            "potential_feeder_savings_cny": est_savable_fee,
            "estimated_fee_after_optimization_cny": round(max(0.0, est_current_fee - est_savable_fee), 2),
        },
        "basic_replacements": recommendations,
        "stock_warnings": stock_warnings,
        "bom_lines": line_items,
    }


def export_jlcpcb_cart_csv(
    bom_result: dict[str, Any],
    out_csv: Path,
    *,
    board_sets: int = 5,
    apply_basic_swaps: bool = True,
) -> dict[str, Any]:
    """Export a merged LCSC/JLCPCB shopping-cart CSV (`LCSC Part Number,Quantity,Designators,Comment`)."""
    import csv

    sets = max(1, int(board_sets))
    merged: dict[str, dict[str, Any]] = {}
    skipped_unassigned: list[str] = []

    for item in bom_result.get("bom_lines") or []:
        lcsc = str(item.get("lcsc") or "").strip().upper()
        alt = item.get("basic_alternative")
        if apply_basic_swaps and isinstance(alt, dict) and alt.get("suggested_lcsc"):
            lcsc = str(alt["suggested_lcsc"]).strip().upper()
        if not lcsc.startswith("C"):
            skipped_unassigned.extend(item.get("designators") or [])
            continue
        rec = merged.setdefault(
            lcsc,
            {
                "lcsc": lcsc,
                "order_qty": 0,
                "designators": [],
                "comment": str(item.get("value") or item.get("mpn") or ""),
            },
        )
        rec["order_qty"] += int(item.get("qty") or 0) * sets
        rec["designators"].extend(item.get("designators") or [])

    out_csv.parent.mkdir(parents=True, exist_ok=True)
    with out_csv.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["LCSC Part Number", "Quantity", "Designators", "Comment"])
        for lcsc, row in sorted(merged.items()):
            writer.writerow([lcsc, row["order_qty"], ",".join(sorted(row["designators"])), row["comment"]])

    return {
        "cart_csv": str(out_csv.resolve()),
        "board_sets": sets,
        "unique_order_skus": len(merged),
        "total_order_pieces": sum(r["order_qty"] for r in merged.values()),
        "skipped_without_lcsc": sorted(skipped_unassigned),
    }
