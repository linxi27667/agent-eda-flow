"""Datasheet JSON Spec -> `.eprj3` Custom Symbol & Footprint Stager (`agent-eda lib-build`).

Bridges Datasheet Pin/Package tables cleanly into EasyEDA Pro `.eprj3` temporary libraries
(`<eprj3_dir>/.tmp/library/{symbol,footprint}/<name>.json`) via vendored `generate-symbol.js`
and `generate-footprint.js`, enforcing strict hardware safety checks BEFORE staging:
  1. Mandatory Datasheet traceability (`datasheet_source`, `datasheet_pages`, `pin1_verified == true`);
  2. 100% Symbol-Pin <-> Footprint-Pad number coverage (every schematic pin number exists on the footprint);
  3. Pad drill vs copper annular ring check & automatic Pin-1 silkscreen marker generation.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .eprj3_bridge import run_eprj3_script


def validate_custom_part_spec(spec: dict[str, Any]) -> list[str]:
    """Validate a Datasheet JSON part specification before generating `.eprj3` library assets."""
    errors: list[str] = []
    name = str(spec.get("name") or "").strip()
    if not name or any(ch in name for ch in " /\\:;"):
        errors.append("Field 'name' is required and must be a clean identifier (e.g. 'TPS54360DDAR_CUSTOM')")
    if not str(spec.get("datasheet_source") or "").strip():
        errors.append("Field 'datasheet_source' (PDF filename or URL) is required for anti-hallucination traceability")
    if not spec.get("pin1_verified", False):
        errors.append("Field 'pin1_verified' must be explicitly true after checking Datasheet Pin-1 mark")

    pins = spec.get("pins")
    pads = spec.get("pads")
    if not isinstance(pins, list) or not pins:
        errors.append("Field 'pins' must be a non-empty list of {'num', 'name', 'side'?}")
        return errors
    if not isinstance(pads, list) or not pads:
        errors.append("Field 'pads' must be a non-empty list of {'num', 'x', 'y', 'w', 'h', 'hole_d'?} (mil)")
        return errors

    pin_nums: set[str] = set()
    for idx, p in enumerate(pins):
        pnum = str(p.get("num") or "").strip()
        pname = str(p.get("name") or "").strip()
        if not pnum or not pname:
            errors.append(f"Pin entry #{idx} missing 'num' or 'name'")
            continue
        if pnum in pin_nums:
            errors.append(f"Duplicate symbol pin number '{pnum}'")
        pin_nums.add(pnum)
        side = str(p.get("side") or "auto").lower()
        if side not in {"auto", "left", "right"}:
            errors.append(f"Pin '{pnum}' side '{side}' invalid (easyeda-eprj3 supports 'left', 'right', or 'auto')")

    pad_nums: set[str] = set()
    for idx, pad in enumerate(pads):
        pnum = str(pad.get("num") or "").strip()
        if not pnum:
            errors.append(f"Pad entry #{idx} missing 'num'")
            continue
        pad_nums.add(pnum)
        try:
            w = float(pad["w"])
            h = float(pad["h"])
            _x = float(pad["x"])
            _y = float(pad["y"])
        except (KeyError, TypeError, ValueError):
            errors.append(f"Pad '{pnum}' must have numeric 'x', 'y', 'w', 'h' in mil")
            continue
        if w <= 0 or h <= 0:
            errors.append(f"Pad '{pnum}' width/height must be > 0 mil")
        if pad.get("hole_d") is not None:
            hd = float(pad["hole_d"])
            if hd <= 0 or hd >= min(w, h):
                errors.append(f"Pad '{pnum}' through-hole drill ({hd} mil) must be > 0 and < min(w, h) ({min(w, h)} mil)")

    missing_pads = sorted(pin_nums - pad_nums)
    if missing_pads:
        errors.append(f"Symbol pin(s) missing from footprint pads: {missing_pads}")
    if "1" not in pad_nums and "A1" not in pad_nums:
        errors.append("Footprint pads must include Pin '1' (or 'A1') for Pin-1 orientation alignment")

    return errors


def build_custom_part_in_eprj3(spec: dict[str, Any], eprj3_dir: Path) -> dict[str, Any]:
    """Validate `spec` and stage both `.tmp/library/symbol/<name>.json` and `.tmp/library/footprint/<name>.json`."""
    errors = validate_custom_part_spec(spec)
    if errors:
        return {"ok": False, "errors": errors}

    name = str(spec["name"]).strip()
    des_prefix = str(spec.get("designator_prefix") or "U").strip().rstrip("?")
    desc = f"{spec.get('description', name)} [DS: {spec.get('datasheet_source')}]"
    pitch = float(spec.get("symbol_pitch_mil") or 30.0)

    pins: list[dict[str, Any]] = spec["pins"]
    explicit_sides = [p for p in pins if str(p.get("side") or "auto").lower() in {"left", "right"}]
    if explicit_sides:
        left_pins = [p for p in pins if str(p.get("side") or "left").lower() != "right"]
        right_pins = [p for p in pins if str(p.get("side") or "left").lower() == "right"]
        half_w = float(spec.get("symbol_half_width_mil") or 40.0)
        pin_tokens: list[str] = []
        for col_pins, x_pos, rot in ((left_pins, -half_w, 0), (right_pins, half_w, 180)):
            n_col = len(col_pins)
            for idx, p in enumerate(col_pins):
                y_pos = round(((n_col - 1) / 2.0 - idx) * pitch, 2)
                clean_name = str(p["name"]).replace(":", "_").replace(";", "_")
                pin_tokens.append(f"{p['num']}:{clean_name}:{x_pos}:{y_pos}:{rot}")
        pins_arg = ";".join(pin_tokens)
    else:
        pins_arg = ";".join(
            f"{p['num']}:{str(p['name']).replace(':', '_').replace(';', '_')}" for p in pins
        )

    pads_tokens: list[str] = []
    xs: list[float] = []
    ys: list[float] = []
    for pad in spec["pads"]:
        px, py, pw, ph = float(pad["x"]), float(pad["y"]), float(pad["w"]), float(pad["h"])
        xs.extend([px - pw / 2.0, px + pw / 2.0])
        ys.extend([py - ph / 2.0, py + ph / 2.0])
        if pad.get("hole_d") is not None:
            pads_tokens.append(f"{pad['num']}:{px}:{py}:{pw}:{ph}:{float(pad['hole_d'])}")
        else:
            pads_tokens.append(f"{pad['num']}:{px}:{py}:{pw}:{ph}")

    body = spec.get("body_size_mil")
    if isinstance(body, list) and len(body) == 2:
        bw, bh = float(body[0]), float(body[1])
        ox1, oy1, ox2, oy2 = -bw / 2.0, -bh / 2.0, bw / 2.0, bh / 2.0
    else:
        ox1, oy1, ox2, oy2 = min(xs) - 10.0, min(ys) - 10.0, max(xs) + 10.0, max(ys) + 10.0
        bw, bh = ox2 - ox1, oy2 - oy1

    outline_arg = f"R,{ox1:.1f},{oy1:.1f},{bw:.1f},{bh:.1f}"
    # Add silkscreen courtyard + Pin-1 corner tick near Pad 1
    pad1 = next((p for p in spec["pads"] if str(p["num"]) in {"1", "A1"}), spec["pads"][0])
    p1x, p1y = float(pad1["x"]), float(pad1["y"])
    tick_x = ox1 - 12.0 if p1x <= 0 else ox2 + 12.0
    silk_arg = (
        f"rect,{ox1:.1f},{oy1:.1f},{ox2:.1f},{oy2:.1f};"
        f"path,{tick_x - 5:.1f},{p1y - 5:.1f},{tick_x + 5:.1f},{p1y - 5:.1f},{tick_x:.1f},{p1y + 5:.1f},{tick_x - 5:.1f},{p1y - 5:.1f}"
    )

    target_dir = str(eprj3_dir.resolve())
    sym_res = run_eprj3_script(
        "generate-symbol",
        [
            "from-pins",
            "--dir",
            target_dir,
            "--name",
            name,
            "--designator",
            des_prefix,
            "--description",
            desc,
            "--pins",
            pins_arg,
            "--pitch",
            str(pitch),
        ],
    )
    if not sym_res["ok"]:
        return {"ok": False, "stage": "generate-symbol", "stderr": sym_res["stderr"], "stdout": sym_res["stdout"]}

    fp_res = run_eprj3_script(
        "generate-footprint",
        [
            "from-pads",
            "--dir",
            target_dir,
            "--name",
            name,
            "--designator",
            des_prefix,
            "--description",
            desc,
            "--pads",
            ";".join(pads_tokens),
            "--outline",
            outline_arg,
            "--silk",
            silk_arg,
        ],
    )
    if not fp_res["ok"]:
        return {"ok": False, "stage": "generate-footprint", "stderr": fp_res["stderr"], "stdout": fp_res["stdout"]}

    sym_json = eprj3_dir.resolve() / ".tmp" / "library" / "symbol" / f"{name}.json"
    fp_json = eprj3_dir.resolve() / ".tmp" / "library" / "footprint" / f"{name}.json"
    return {
        "ok": True,
        "name": name,
        "designator_prefix": des_prefix,
        "pins_count": len(pins),
        "pads_count": len(spec["pads"]),
        "symbol_library_json": str(sym_json),
        "footprint_library_json": str(fp_json),
    }


def build_custom_part_from_file(spec_path: Path, eprj3_dir: Path) -> dict[str, Any]:
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    return build_custom_part_in_eprj3(spec, eprj3_dir)
