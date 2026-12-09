"""Verified Industrial & IoT Circuit Block Library Loader & Instantiator."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def get_default_catalog_path() -> Path:
    return Path(__file__).resolve().parent / "data" / "industrial_blocks.json"


def load_catalog(catalog_path: Path | None = None) -> dict[str, Any]:
    p = catalog_path or get_default_catalog_path()
    return json.loads(p.read_text(encoding="utf-8"))


def list_blocks(category: str | None = None, catalog_path: Path | None = None) -> list[dict[str, Any]]:
    blocks = load_catalog(catalog_path).get("blocks") or []
    if category:
        cat_low = category.strip().lower()
        blocks = [b for b in blocks if str(b.get("category", "")).lower() == cat_low]
    return [
        {
            "id": b["id"],
            "category": b["category"],
            "title": b["title"],
            "part_count": len(b["bom"]),
            "ports": list((b.get("ports") or {}).keys()),
        }
        for b in blocks
    ]


def get_block(block_id: str, catalog_path: Path | None = None) -> dict[str, Any]:
    for b in load_catalog(catalog_path).get("blocks") or []:
        if b["id"] == block_id:
            return b
    raise KeyError(f"Industrial block not found: '{block_id}'")


def instantiate_block(
    block_id: str,
    instance_idx: int = 0,
    port_bindings: dict[str, str] | None = None,
    catalog_path: Path | None = None,
) -> dict[str, Any]:
    blk = get_block(block_id, catalog_path)
    bindings = dict(blk.get("ports") or {})
    if port_bindings:
        for k, v in port_bindings.items():
            if k not in bindings:
                raise KeyError(f"Unknown port '{k}' for block '{block_id}'. Valid ports: {list(bindings.keys())}")
            bindings[k] = v

    resolved_ports = {k: v.format(idx=instance_idx) for k, v in bindings.items()}
    internal_prefix = f"_{block_id.split('.')[-1].upper()}_{instance_idx}_"

    inst_parts: list[dict[str, Any]] = []
    for part in blk["bom"]:
        resolved_pins: dict[str, str] = {}
        for pin_no, net_expr in (part.get("pins") or {}).items():
            if not net_expr or net_expr == "NC":
                resolved_pins[pin_no] = "NC"
            elif net_expr.startswith("@"):
                resolved_pins[pin_no] = resolved_ports[net_expr[1:]]
            elif net_expr.startswith("$"):
                resolved_pins[pin_no] = internal_prefix + net_expr[1:]
            else:
                resolved_pins[pin_no] = net_expr
        inst_parts.append(
            {
                "role": part["role"],
                "ref_prefix": part["ref_prefix"],
                "value": part.get("value", ""),
                "mpn": part["mpn"],
                "lcsc": part["lcsc"],
                "footprint": part["footprint"],
                "dnp": bool(part.get("dnp", False)),
                "pins": resolved_pins,
            }
        )

    return {
        "block_id": block_id,
        "title": blk["title"],
        "instance": instance_idx,
        "resolved_ports": resolved_ports,
        "parts": inst_parts,
        "pcb_layout_redlines": blk.get("pcb_layout_redlines", []),
        "design_notes": blk.get("design_notes", []),
    }
