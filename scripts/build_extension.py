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


def generate_swiss_logo_png(out_path: Path, size: int = 256) -> Path:
    """Render a crisp 256x256 1:1 Swiss Hardware Technical Monograph PCB mark as custom extension icon."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # Palette aligned with v4.0 monochrome Studio shell: obsidian PCB die (#18181B),
    # matte zinc grid (#27272A), crisp chalk traces (#F4F4F5), and ENIG gold Pin-1/pads (#D4A03E).
    bg = (24, 24, 27, 255)
    bg_dark = (15, 15, 18, 255)
    ivory = (244, 244, 245, 255)
    copper = (212, 160, 62, 255)
    border = (9, 9, 11, 255)
    grid_c = (39, 39, 42, 255)

    def _px(x: int, y: int) -> tuple[int, int, int, int]:
        # Outer rounded card border (radius 34)
        rad = 34
        dx = max(0, rad - x, x - (size - 1 - rad))
        dy = max(0, rad - y, y - (size - 1 - rad))
        d2 = dx * dx + dy * dy
        if d2 > rad * rad:
            return (0, 0, 0, 0)
        if d2 > (rad - 6) * (rad - 6):
            return border

        # Subtle upper/lower drafting split & 32px technical reticle grid
        col = bg if y < 186 else bg_dark
        if x % 32 == 0 or y % 32 == 0:
            col = grid_c

        # Central IC QFN package outline (76..180, 62..166)
        if 76 <= x <= 180 and 62 <= y <= 166:
            if x < 84 or x > 172 or y < 70 or y > 158:
                return ivory
            # Inner ENIG die mark + Pin-1 chamfer dot
            if (x - 98) ** 2 + (y - 84) ** 2 <= 7 * 7:
                return copper
            # Clean diagonal differential routing motif inside IC frame
            if abs((x - 128) - (y - 114)) <= 4 and 100 <= x <= 156:
                return ivory
            if abs((x - 138) - (y - 104)) <= 4 and 110 <= x <= 156:
                return copper
            return bg_dark

        # 4-side symmetric copper pins extending from IC body + circular solder pads/vias
        for py in (84, 114, 144):
            if abs(y - py) <= 4 and (42 <= x < 76 or 180 < x <= 214):
                return ivory
            for cx in (40, 216):
                r2 = (x - cx) ** 2 + (y - py) ** 2
                if r2 <= 10 * 10:
                    return bg_dark if r2 <= 4 * 4 else copper
        for px in (98, 128, 158):
            if abs(x - px) <= 4 and (34 <= y < 62 or 166 < y <= 198):
                return ivory
            for cy in (32, 200):
                r2 = (x - px) ** 2 + (y - cy) ** 2
                if r2 <= 10 * 10:
                    return bg_dark if r2 <= 4 * 4 else copper

        # Bottom copper rule bar (Swiss monograph technical footer)
        if 218 <= y <= 224 and 48 <= x <= 208:
            return copper
        return col

    rows: list[bytes] = []
    for y in range(size):
        row = bytearray(size * 4)
        for x in range(size):
            r, g, b, a = _px(x, y)
            off = x * 4
            row[off] = r
            row[off + 1] = g
            row[off + 2] = b
            row[off + 3] = a
        rows.append(bytes(row))
    out_path.write_bytes(_encode_png_rgba(size, size, rows))
    return out_path


def sync_catalog_data(manifest_version: str) -> dict[str, Any]:
    """Export all 17 JLCPCB stackups & JLCPCB Basic Parts into `extension/iframe/catalog_data.js`."""
    stackups = [build_stackup_design_profile(code) for code in JLCPCB_STACKUPS]
    raw_parts = json.loads(STANDARD_PARTS_PATH.read_text(encoding="utf-8")).get("parts") or []
    basic_parts = [
        {
            "id": p.get("id", ""),
            "category": p.get("category", ""),
            "value": p.get("value", ""),
            "mpn": p.get("mpn", ""),
            "lcsc": str(p.get("lcsc") or "").upper(),
            "footprint": p.get("footprint", ""),
            "notes": p.get("notes", ""),
        }
        for p in raw_parts
        if p.get("basic") is True and p.get("lcsc")
    ]
    payload = {
        "version": manifest_version,
        "stackupCount": len(stackups),
        "basicPartCount": len(basic_parts),
        "stackups": stackups,
        "basicParts": basic_parts,
    }
    out_js = EXT_DIR / "iframe" / "catalog_data.js"
    out_js.parent.mkdir(parents=True, exist_ok=True)
    out_js.write_text(
        "// Auto-generated by scripts/build_extension.py from si_pi_engine.py & standard_parts.json — DO NOT EDIT BY HAND.\n"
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
