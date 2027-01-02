"""Build & validate the EasyEDA Pro Companion Extension (`.eext`) from single-source-of-truth Python data.

Zero external runtime dependencies (pure Python stdlib):
  1. Exports all 17 JLCPCB stackup impedance profiles directly from `agent_eda_flow.si_pi_engine`
     and all JLCPCB Basic Parts from `data/standard_parts.json` into `extension/iframe/catalog_data.js`;
  2. Generates a crisp 256x256 1:1 custom Swiss-engineering PNG logo (`extension/images/logo.png`)
     so the extension never uses the default SDK icon (`jlc-ext.com` marketplace requirement);
  3. Packages `extension/dist/agent-eda-flow-companion-<version>.eext` (valid ZIP archive);
  4. Validates every `jlc-ext.com` marketplace review rule (manifest schema, 32-char UUID, custom 1:1 PNG < 5 MiB,
     README/CHANGELOG/LICENSE, `edaEsbuildExportName` IIFE entry, zero external CDNs, zero privacy leaks).

Usage:
  uv run python scripts/build_extension.py
  uv run python scripts/build_extension.py --validate-only
"""

from __future__ import annotations

import argparse
import json
import re
import struct
import sys
import zipfile
import zlib
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from agent_eda_flow.si_pi_engine import JLCPCB_STACKUPS, build_stackup_design_profile  # noqa: E402

EXT_DIR = REPO_ROOT / "extension"
STANDARD_PARTS_PATH = REPO_ROOT / "src" / "agent_eda_flow" / "data" / "standard_parts.json"
JLCPCB_BASIC_PARTS_PATH = REPO_ROOT / "src" / "agent_eda_flow" / "data" / "jlcpcb_basic_parts.json"

REQUIRED_MANIFEST_FIELDS = (
    "name",
    "uuid",
    "displayName",
    "description",
    "version",
    "publisher",
    "engines",
    "license",
    "entry",
    "images",
)
PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
EMPLOYER_LEAK_RE = re.compile(
    r"|".join((r"corp\.gao" + "chang", "gao" + r"chang\.com", "juncheng" + r"\.liu")),
    re.IGNORECASE,
)
EXTERNAL_URL_RE = re.compile(r"""(?:src|href)\s*=\s*["']https?://""", re.IGNORECASE)


def _encode_png_rgba(width: int, height: int, rgba_rows: list[bytes]) -> bytes:
    """Pure-stdlib RGBA PNG encoder (no Pillow dependency)."""
    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    raw = b"".join(b"\x00" + row for row in rgba_rows)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw, level=9))
        + _chunk(b"IEND", b"")
    )


def _dist_to_segment(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    """Euclidean distance from point (px, py) to segment (x1, y1)-(x2, y2)."""
    dx = x2 - x1
    dy = y2 - y1
    len_sq = dx * dx + dy * dy
    if len_sq <= 1e-9:
        return ((px - x1) ** 2 + (py - y1) ** 2) ** 0.5
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / len_sq))
    cx = x1 + t * dx
    cy = y1 + t * dy
    return ((px - cx) ** 2 + (py - cy) ** 2) ** 0.5


def _rounded_rect_sdf(px: float, py: float, x0: float, y0: float, x1: float, y1: float, rad: float) -> float:
    """Signed distance to axis-aligned rounded rectangle (negative inside)."""
    cx = 0.5 * (x0 + x1)
    cy = 0.5 * (y0 + y1)
    hx = 0.5 * (x1 - x0) - rad
    hy = 0.5 * (y1 - y0) - rad
    dx = max(abs(px - cx) - hx, 0.0)
    dy = max(abs(py - cy) - hy, 0.0)
    inside = min(max(abs(px - cx) - hx, abs(py - cy) - hy), 0.0)
    return (dx * dx + dy * dy) ** 0.5 + inside - rad


def generate_swiss_logo_png(out_path: Path, size: int = 256) -> Path:
    """Render a crisp 4x4 supersampled anti-aliased Cobalt monogram + solder-via PNG logo."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    scale = float(size) / 256.0
    sub_offsets = (0.125, 0.375, 0.625, 0.875)

    # Geometry defined in 256x256 design space
    pad = 6.0 * scale
    rad = 58.0 * scale
    stroke_r = 13.5 * scale
    cross_r = 12.0 * scale
    via_outer_r = 15.0 * scale
    via_hole_r = 6.0 * scale

    leg1 = (76.0 * scale, 186.0 * scale, 128.0 * scale, 72.0 * scale)
    leg2 = (128.0 * scale, 72.0 * scale, 180.0 * scale, 186.0 * scale)
    cross = (96.0 * scale, 148.0 * scale, 142.0 * scale, 148.0 * scale)
    via_cx = 154.0 * scale
    via_cy = 148.0 * scale

    rows: list[bytes] = []
    for y in range(size):
        row = bytearray(size * 4)
        for x in range(size):
            r_acc = 0.0
            g_acc = 0.0
            b_acc = 0.0
            a_acc = 0.0
            for oy in sub_offsets:
                py = y + oy
                t_y = max(0.0, min(1.0, (py - pad) / max(1.0, size - 2.0 * pad)))
                # Crisp Cobalt Sapphire vertical gradient (#2563EB -> #1D4ED8)
                bg_r = 37.0 + (29.0 - 37.0) * t_y
                bg_g = 99.0 + (78.0 - 99.0) * t_y
                bg_b = 235.0 + (216.0 - 235.0) * t_y
                for ox in sub_offsets:
                    px = x + ox
                    d_box = _rounded_rect_sdf(px, py, pad, pad, size - pad, size - pad, rad)
                    if d_box > 0.0:
                        continue
                    cr, cg, cb = bg_r, bg_g, bg_b
                    # Smooth top inner specular highlight fading gently downward
                    if -2.0 * scale < d_box <= 0.0 and py < size * 0.45:
                        fade = max(0.0, 1.0 - py / (size * 0.45))
                        cr = min(255.0, cr + 30.0 * fade)
                        cg = min(255.0, cg + 28.0 * fade)
                        cb = min(255.0, cb + 14.0 * fade)

                    # Clean white geometric routed "A" + solder-via crossbar
                    d_a1 = _dist_to_segment(px, py, *leg1) - stroke_r
                    d_a2 = _dist_to_segment(px, py, *leg2) - stroke_r
                    d_cr = _dist_to_segment(px, py, *cross) - cross_r
                    d_vo = ((px - via_cx) ** 2 + (py - via_cy) ** 2) ** 0.5 - via_outer_r
                    d_vh = ((px - via_cx) ** 2 + (py - via_cy) ** 2) ** 0.5 - via_hole_r

                    is_white = (d_a1 <= 0.0 or d_a2 <= 0.0 or d_cr <= 0.0 or d_vo <= 0.0) and d_vh > 0.0
                    if is_white:
                        cr, cg, cb = 255.0, 255.0, 255.0
                    elif d_vh <= 0.0:
                        # Clean Cobalt drill hole matching lower gradient
                        cr, cg, cb = 29.0, 78.0, 216.0

                    r_acc += cr
                    g_acc += cg
                    b_acc += cb
                    a_acc += 1.0

            off = x * 4
            if a_acc > 0.0:
                row[off] = max(0, min(255, int(round(r_acc / a_acc))))
                row[off + 1] = max(0, min(255, int(round(g_acc / a_acc))))
                row[off + 2] = max(0, min(255, int(round(b_acc / a_acc))))
                row[off + 3] = max(0, min(255, int(round(a_acc * 255.0 / 16.0))))
        rows.append(bytes(row))
    out_path.write_bytes(_encode_png_rgba(size, size, rows))
    return out_path


def sync_catalog_data(manifest_version: str) -> dict[str, Any]:
    """Export all 22 JLCPCB stackups & merged curated JLCPCB Basic Parts into `extension/iframe/catalog_data.js`."""
    stackups = [build_stackup_design_profile(code) for code in JLCPCB_STACKUPS]
    raw_parts = json.loads(STANDARD_PARTS_PATH.read_text(encoding="utf-8")).get("parts") or []
    merged_by_lcsc: dict[str, dict[str, Any]] = {}
    for p in raw_parts:
        if p.get("basic") is True and p.get("lcsc"):
            code = str(p.get("lcsc") or "").strip().upper()
            if code and code not in merged_by_lcsc:
                merged_by_lcsc[code] = {
                    "id": p.get("id", ""),
                    "category": p.get("category", ""),
                    "value": p.get("value", ""),
                    "mpn": p.get("mpn", ""),
                    "lcsc": code,
                    "footprint": p.get("footprint", ""),
                    "notes": p.get("notes", ""),
                }
    if JLCPCB_BASIC_PARTS_PATH.is_file():
        raw_basic = json.loads(JLCPCB_BASIC_PARTS_PATH.read_text(encoding="utf-8")).get("basic_lcsc_set") or {}
        for raw_code, entry in raw_basic.items():
            if not isinstance(entry, dict) or "_" in raw_code or "alias" in entry:
                continue
            code = str(raw_code).strip().upper()
            if code and code not in merged_by_lcsc:
                merged_by_lcsc[code] = {
                    "id": f"jlc_basic_{code.lower()}",
                    "category": str(entry.get("kind") or ""),
                    "value": str(entry.get("label") or ""),
                    "mpn": "",
                    "lcsc": code,
                    "footprint": str(entry.get("pkg") or ""),
                    "notes": str(entry.get("label") or ""),
                }
    basic_parts = list(merged_by_lcsc.values())
    payload = {
        "version": manifest_version,
        "stackupCount": len(stackups),
        "basicPartCount": len(basic_parts),
        "basicPartScope": "curated_offline_snapshot",
        "basicPartNote": f"内置离线常用基础库快照（共 {len(basic_parts)} 条，未收录料号请以嘉立创下单页实时判定为准）",
        "stackups": stackups,
        "basicParts": basic_parts,
    }
    out_js = EXT_DIR / "iframe" / "catalog_data.js"
    out_js.parent.mkdir(parents=True, exist_ok=True)
    out_js.write_text(
        "// Auto-generated by scripts/build_extension.py from si_pi_engine.py, standard_parts.json & jlcpcb_basic_parts.json — DO NOT EDIT BY HAND.\n"
        "window.AGENT_EDA_CATALOG = "
        + json.dumps(payload, ensure_ascii=False, indent=2)
        + ";\n",
        encoding="utf-8",
    )
    return payload


def package_eext(manifest: dict[str, Any]) -> Path:
    """Package the EasyEDA Pro `.eext` archive ready for local import or `jlc-ext.com` upload."""
    name = str(manifest["name"])
    version = str(manifest["version"])
    out_eext = EXT_DIR / "dist" / f"{name}-{version}.eext"
    out_eext.parent.mkdir(parents=True, exist_ok=True)

    include_dirs = ("dist/", "images/", "iframe/")
    include_files = [
        "extension.json",
        "README.md",
        "CHANGELOG.md",
        "LICENSE",
        "images/logo.png",
        "dist/index.js",
        "iframe/index.html",
        "iframe/app_core.js",
        "iframe/app_ui.js",
        "iframe/catalog_data.js",
    ]
    def _build_inlined_iframe_html() -> bytes:
        """Inline local JS bundles into packaged iframe/index.html so EasyEDA Pro V4 `blob:` iframes execute cleanly."""
        html = (EXT_DIR / "iframe" / "index.html").read_text(encoding="utf-8")
        for script_name in ("catalog_data.js", "app_core.js", "app_ui.js"):
            js_src = (EXT_DIR / "iframe" / script_name).read_text(encoding="utf-8")
            # Escape closing script tags defensively to avoid breaking inline HTML parsing
            safe_js = js_src.replace("</script>", "<\\/script>").replace("</SCRIPT>", "<\\/SCRIPT>")
            tag = f'<script src="./{script_name}"></script>'
            if tag not in html:
                raise ValueError(f"Expected script tag not found in iframe/index.html: {tag}")
            html = html.replace(tag, f"<script>\n{safe_js}\n</script>", 1)
        return html.encode("utf-8")

    with zipfile.ZipFile(out_eext, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for dir_arc in include_dirs:
            zinfo = zipfile.ZipInfo(dir_arc)
            zinfo.external_attr = 0o40755 << 16
            zf.writestr(zinfo, b"")
        for rel in include_files:
            src = EXT_DIR / rel
            if not src.is_file():
                raise FileNotFoundError(f"Missing required extension file: {src}")
            if rel == "iframe/index.html":
                zf.writestr(rel, _build_inlined_iframe_html())
            else:
                zf.write(src, arcname=rel)
    return out_eext


def validate_eext(eext_path: Path) -> dict[str, Any]:
    """Validate `.eext` archive against EasyEDA Pro (`jlc-ext.com`) marketplace publishing checklist."""
    errors: list[str] = []
    if not eext_path.is_file():
        return {"ok": False, "errors": [f"Archive not found: {eext_path}"]}

    with zipfile.ZipFile(eext_path, "r") as zf:
        names = set(zf.namelist())
        for req in (
            "extension.json",
            "README.md",
            "CHANGELOG.md",
            "LICENSE",
            "dist/index.js",
            "iframe/index.html",
            "iframe/app_core.js",
            "iframe/app_ui.js",
            "iframe/catalog_data.js",
        ):
            if req not in names:
                errors.append(f"Missing required archive member: {req}")

        manifest = json.loads(zf.read("extension.json").decode("utf-8")) if "extension.json" in names else {}
        for key in REQUIRED_MANIFEST_FIELDS:
            if not manifest.get(key):
                errors.append(f"extension.json missing required field: {key}")
        uuid_val = str(manifest.get("uuid") or "")
        if not re.fullmatch(r"[0-9a-f]{32}", uuid_val):
            errors.append(f"extension.json uuid must be 32 lowercase hex chars, got: {uuid_val!r}")

        logo_rel = str((manifest.get("images") or {}).get("logo") or "").lstrip("./")
        if logo_rel not in names:
            errors.append(f"Logo file {logo_rel!r} missing from archive")
        else:
            logo_bytes = zf.read(logo_rel)
            if len(logo_bytes) >= 5 * 1024 * 1024:
                errors.append("Logo exceeds 5 MiB limit")
            if not logo_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
                errors.append("Logo must be a valid PNG image")
            else:
                w, h = struct.unpack(">II", logo_bytes[16:24])
                if w != h or w < 64:
                    errors.append(f"Logo must be square >=64px (1:1), got {w}x{h}")

        # Verify IIFE runtime export symbol `edaEsbuildExportName` & all headerMenus registerFns exist
        idx_js = zf.read("dist/index.js").decode("utf-8") if "dist/index.js" in names else ""
        if "edaEsbuildExportName" not in idx_js:
            errors.append("dist/index.js missing EasyEDA Pro IIFE global `edaEsbuildExportName`")
        for _scope, groups in (manifest.get("headerMenus") or {}).items():
            for grp in groups or []:
                for item in grp.get("menuItems") or []:
                    fn = item.get("registerFn")
                    if fn and fn not in idx_js:
                        errors.append(f"headerMenus registerFn `{fn}` not found in dist/index.js")

        # Verify zero external CDN links in iframe & zero privacy/phone leaks across all text files
        html = zf.read("iframe/index.html").decode("utf-8") if "iframe/index.html" in names else ""
        if EXTERNAL_URL_RE.search(html):
            errors.append("iframe/index.html contains forbidden external HTTP/HTTPS asset URL")
        for member in names:
            if member.endswith((".json", ".md", ".js", ".html", ".ts")):
                txt = zf.read(member).decode("utf-8", errors="ignore")
                if PHONE_RE.search(txt):
                    errors.append(f"Potential personal phone number detected in {member}")
                if EMPLOYER_LEAK_RE.search(txt):
                    errors.append(f"Employer domain/email leak detected in {member}")

    return {
        "ok": len(errors) == 0,
        "archive": str(eext_path),
        "archive_bytes": eext_path.stat().st_size,
        "members": sorted(names),
        "errors": errors,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Build & validate AgentEDA-Flow EasyEDA Pro .eext companion extension")
    ap.add_argument("--validate-only", action="store_true", help="Only validate existing .eext archive without rebuilding")
    args = ap.parse_args()

    manifest = json.loads((EXT_DIR / "extension.json").read_text(encoding="utf-8"))
    if not args.validate_only:
        cat = sync_catalog_data(str(manifest["version"]))
        generate_swiss_logo_png(EXT_DIR / "images" / "logo.png", size=256)
        eext_path = package_eext(manifest)
    else:
        eext_path = EXT_DIR / "dist" / f"{manifest['name']}-{manifest['version']}.eext"
        cat = {"stackupCount": len(JLCPCB_STACKUPS), "basicPartCount": None}

    check = validate_eext(eext_path)
    result = {
        "ok": check["ok"],
        "version": manifest["version"],
        "stackup_count": cat["stackupCount"],
        "basic_part_count": cat["basicPartCount"],
        **check,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if check["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
