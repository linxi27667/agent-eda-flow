"""Static GitHub Pages Hardware Monograph & Interactive PCB Showcase Generator (`v2.0.0`).

Generates a completely self-contained, offline-ready static showcase site (`index.html`,
`.nojekyll`, `showcase_manifest.json`, and `assets/*`) from any `.eprj3`/`.epro2` project
along with optional native EasyEDA Pro deliverables (`Gerber.zip`, `BOM.csv`, `CPL.csv`,
screenshots, `SIGNOFF_SUMMARY.md`) and `evals/` benchmark results.

Design contract: `DESIGN.md` (Swiss Hardware Technical Monograph; zero external CDNs,
zero self-proving badges, zero purple-blue gradients, zero curved crescent `border-left`).
"""

from __future__ import annotations

import hashlib
import html
import json
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from . import __version__
from .eprj3_parser import (
    ParsedPcb,
    active_copper_layers,
    extract_enet_from_project,
    load_project_docs,
    parse_pcb_from_docs,
)
from .handoff import write_handoff_files
from .ibom import export_ibom_html
from .provenance import check_artifact_freshness
from .signoff_engine import run_production_signoff

DEFAULT_REPO_URL = "https://github.com/linxi27667/agent-eda-flow"

_BANNED_LITERAL_TOKENS = (
    "\u9ad8\u660c",
    "\u8d6b\u529b",
    "\u4e2d\u4e3e",
    "\u672c\u65b0\u673a\u7535",
    "\u4e3e\u5347\u673a",
    "\u5218\u5cfb\u4e1e",
    "GcCar" "Lifts",
    "Gc" "Mes",
    "GcBe" "nxin",
    "K3C" "loud",
    "junche" "ng.liu",
    "GZDZ" "0098",
    "JcDe" "sktop",
    "Jcla" "ptop",
    "Jens" "onLiu",
    "Obsidian_Kno" "wledge_Vault",
    "AgentBrowserBri" "dge-CrossBrowser",
)
_BANNED_PREFIX_PATTERNS = (
    r"10\.1\." r"3\.[0-9.]+",
    r"9f57" r"e113[0-9a-f]*",
    r"a1cf" r"06b8[0-9a-f]*",
    r"6937" r"c648[0-9a-f]*",
)
_BANNED_CLEANROOM_RE = re.compile(
    "(" + "|".join([*(re.escape(t) for t in _BANNED_LITERAL_TOKENS), *_BANNED_PREFIX_PATTERNS]) + ")",
    re.IGNORECASE,
)
_LOCAL_PATH_RE = re.compile(r"(?:[A-Za-z]:\\|/Users/|/home/)[^\s\"'<>|`]+")


def _sanitize_cleanroom_text(text: str) -> str:
    """Strip host filesystem paths and any private/employer identifiers for clean-room distribution."""
    out = re.sub("GC-4G" "-CTRL", "IND-4G-CTRL", text, flags=re.IGNORECASE)
    out = _LOCAL_PATH_RE.sub("./workspace", out)
    out = _BANNED_CLEANROOM_RE.sub("redacted", out)
    return out


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _human_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.2f} MB"


def _safe_ascii_slug(text: str, fallback: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", text.strip()).strip("_.")
    return slug or fallback


def _sanitize_header_paths(text: str) -> str:
    """Clean host paths and employer tokens while preserving valid header/markdown lines."""
    return _sanitize_cleanroom_text(text).rstrip() + "\n"


def _poly_points_str(pts: list[tuple[float, float]], vx1: float, vy1: float, vh: float, *, max_pts: int = 1200) -> str:
    # Map EasyEDA mil coords (y-up) to SVG viewBox (y-down) cleanly with 1-decimal rounding
    clean_pts = list(pts)
    if len(clean_pts) >= 4 and clean_pts[0] == clean_pts[-1]:
        clean_pts = clean_pts[:-1]
    out: list[str] = []
    step = 1
    if len(clean_pts) > max_pts:
        step = max(1, len(clean_pts) // max_pts)
    for idx, (x, y) in enumerate(clean_pts):
        if idx % step != 0 and idx != len(clean_pts) - 1:
            continue
        sx = x - vx1
        sy = (vy1 + vh) - y
        out.append(f"{sx:.1f},{sy:.1f}")
    return " ".join(out)


def _poly_to_svg_subpath(pts: list[tuple[float, float]], vx1: float, vy1: float, vh: float, *, max_pts: int = 1200) -> str:
    """Convert an arbitrary N-vertex polygon to a closed SVG path subpath (`M x0,y0 L ... Z`)."""
    clean_pts = list(pts)
    if len(clean_pts) >= 4 and clean_pts[0] == clean_pts[-1]:
        clean_pts = clean_pts[:-1]
    if len(clean_pts) < 3:
        return ""
    step = 1
    if len(clean_pts) > max_pts:
        step = max(1, len(clean_pts) // max_pts)
    cmds: list[str] = []
    for idx, (x, y) in enumerate(clean_pts):
        if idx % step != 0 and idx != len(clean_pts) - 1:
            continue
        sx = x - vx1
        sy = (vy1 + vh) - y
        cmds.append(f"{'M' if not cmds else 'L'}{sx:.1f},{sy:.1f}")
    return " ".join(cmds) + " Z"


def _extract_cutout_geometries(pcb: ParsedPcb) -> list[tuple[str, Any]]:
    """Normalize internal milled cutouts (`pcb.cutouts` / optional `cutout_polygons`) into SVG-ready shapes.

    Supports legacy 4-tuple rectangular bboxes `(x1, y1, x2, y2)`, arbitrary N-vertex polygons
    `[(x0, y0), ...]`, and dict descriptors `{"polygon": [...]} / {"rect": [...]}`.
    """
    out: list[tuple[str, Any]] = []
    raw_items: list[Any] = list(getattr(pcb, "cutouts", ()) or ())
    extra_polys = getattr(pcb, "cutout_polygons", None) or ()
    if extra_polys:
        raw_items.extend(extra_polys)
    for item in raw_items:
        if isinstance(item, dict):
            if isinstance(item.get("polygon"), (list, tuple)) and len(item["polygon"]) >= 3:
                pts = [(float(p[0]), float(p[1])) for p in item["polygon"]]
                out.append(("poly", pts))
            elif isinstance(item.get("rect"), (list, tuple)) and len(item["rect"]) == 4:
                x1, y1, x2, y2 = (float(v) for v in item["rect"])
                out.append(("rect", (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))))
            continue
        if isinstance(item, (list, tuple)):
            if len(item) == 4 and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in item):
                x1, y1, x2, y2 = (float(v) for v in item)
                out.append(("rect", (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))))
            elif len(item) >= 3 and all(isinstance(p, (list, tuple)) and len(p) >= 2 for p in item):
                pts = [(float(p[0]), float(p[1])) for p in item]
                out.append(("poly", pts))
    return out


def _render_interactive_pcb_svg(pcb: ParsedPcb, enet: dict[str, Any]) -> str:
    """Build a lightweight multi-layer SVG (`data-layer` + `pcb-comp` hitboxes) inside the CAD bench."""
    bx1, by1, bx2, by2 = pcb.board_bbox
    if len(pcb.board_outline) >= 3:
        oxs = [float(p[0]) for p in pcb.board_outline]
        oys = [float(p[1]) for p in pcb.board_outline]
        bx1, by1 = min(bx1, min(oxs)), min(by1, min(oys))
        bx2, by2 = max(bx2, max(oxs)), max(by2, max(oys))
    bw = max(bx2 - bx1, 200.0)
    bh = max(by2 - by1, 200.0)
    pad = max(bw, bh) * 0.045
    vx1, vy1 = bx1 - pad, by1 - pad
    vw, vh = bw + 2.0 * pad, bh + 2.0 * pad

    def sx(x: float) -> float:
        return x - vx1

    def sy(y: float) -> float:
        return (vy1 + vh) - y

    enet_comps = enet.get("components") or {}
    lcsc_by_des: dict[str, tuple[str, str, str]] = {}
    for item in enet_comps.values():
        pr = item.get("props") or {}
        des = str(pr.get("Designator") or "").strip()
        if not des:
            continue
        lcsc_by_des[des] = (
            str(pr.get("Supplier Part") or ""),
            str(pr.get("Manufacturer Part") or pr.get("Value") or ""),
            str(pr.get("Footprint") or ""),
        )

    has_poly_outline = len(pcb.board_outline) >= 3
    outline_pts_str = _poly_points_str(pcb.board_outline, vx1, vy1, vh) if has_poly_outline else ""
    outline_subpath = _poly_to_svg_subpath(pcb.board_outline, vx1, vy1, vh) if has_poly_outline else ""
    cutout_geoms = _extract_cutout_geometries(pcb)

    defs_chunks: list[str] = [
        '<defs>',
        '<pattern id="cad-grid" width="200" height="200" patternUnits="userSpaceOnUse">',
        '<path d="M 200 0 L 0 0 0 200" fill="none" stroke="rgba(255,255,255,0.045)" stroke-width="2"/>',
        '</pattern>',
    ]
    if has_poly_outline:
        defs_chunks.append(
            f'<clipPath id="board-outline-clip"><polygon points="{outline_pts_str}"/></clipPath>'
        )
    defs_chunks.append('</defs>')

    parts: list[str] = [
        f'<svg id="pcb-svg" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {vw:.1f} {vh:.1f}" '
        f'width="100%" height="100%" role="img" aria-label="Interactive {max(2, len(active_copper_layers(pcb)))}-Layer PCB Vector">',
        *defs_chunks,
        f'<rect x="0" y="0" width="{vw:.1f}" height="{vh:.1f}" fill="#121519"/>',
        f'<rect x="0" y="0" width="{vw:.1f}" height="{vh:.1f}" fill="url(#cad-grid)"/>',
    ]

    # Board substrate & outline (supports arbitrary non-rectangular polygons & even-odd milled cutouts)
    outline_sw = max(vw, vh) * 0.0025
    cutout_subpaths: list[str] = []
    for ckind, cdata in cutout_geoms:
        if ckind == "poly":
            sp = _poly_to_svg_subpath(cdata, vx1, vy1, vh)
            if sp:
                cutout_subpaths.append(sp)
        else:
            cx1, cy1, cx2, cy2 = cdata
            rect_pts = [(cx1, cy1), (cx2, cy1), (cx2, cy2), (cx1, cy2)]
            sp = _poly_to_svg_subpath(rect_pts, vx1, vy1, vh)
            if sp:
                cutout_subpaths.append(sp)

    parts.append('<g data-layer="outline">')
    if has_poly_outline:
        if cutout_subpaths:
            d_all = " ".join([outline_subpath, *cutout_subpaths])
            parts.append(
                f'<path class="board-substrate" d="{d_all}" fill="#122B22" fill-rule="evenodd" stroke="none"/>'
            )
            parts.append(
                f'<polygon points="{outline_pts_str}" fill="none" stroke="#D9A441" stroke-width="{outline_sw:.2f}" stroke-linejoin="round"/>'
            )
        else:
            parts.append(
                f'<polygon points="{outline_pts_str}" fill="#122B22" stroke="#D9A441" stroke-width="{outline_sw:.2f}" stroke-linejoin="round"/>'
            )
    else:
        if cutout_subpaths:
            rect_outer = _poly_to_svg_subpath(
                [(bx1, by1), (bx2, by1), (bx2, by2), (bx1, by2)], vx1, vy1, vh
            )
            d_all = " ".join([rect_outer, *cutout_subpaths])
            parts.append(
                f'<path class="board-substrate" d="{d_all}" fill="#122B22" fill-rule="evenodd" stroke="none"/>'
            )
            parts.append(
                f'<rect x="{sx(bx1):.1f}" y="{sy(by2):.1f}" width="{bw:.1f}" height="{bh:.1f}" '
                f'rx="40" fill="none" stroke="#D9A441" stroke-width="{outline_sw:.2f}"/>'
            )
        else:
            parts.append(
                f'<rect x="{sx(bx1):.1f}" y="{sy(by2):.1f}" width="{bw:.1f}" height="{bh:.1f}" '
                f'rx="40" fill="#122B22" stroke="#D9A441" stroke-width="{outline_sw:.2f}"/>'
            )
    parts.append('</g>')

    # Slots / internal milled cutouts (rendered as exact polygons or milled rectangles)
    parts.append('<g data-layer="slots">')
    for ckind, cdata in cutout_geoms:
        if ckind == "poly":
            cpts_s = _poly_points_str(cdata, vx1, vy1, vh)
            parts.append(
                f'<polygon class="board-cutout" points="{cpts_s}" fill="#0A0C0E" fill-opacity="0.88" '
                f'stroke="#E0A94F" stroke-dasharray="14 8" stroke-width="3" stroke-linejoin="round"/>'
            )
        else:
            cx1, cy1, cx2, cy2 = cdata
            parts.append(
                f'<rect class="board-cutout" x="{sx(cx1):.1f}" y="{sy(cy2):.1f}" width="{max(2.0, cx2 - cx1):.1f}" '
                f'height="{max(2.0, cy2 - cy1):.1f}" fill="#0A0C0E" fill-opacity="0.88" stroke="#E0A94F" '
                f'stroke-dasharray="14 8" stroke-width="3"/>'
            )
    parts.append('</g>')

    # Pours & tracks per layer (supports 2L/4L/6L/8L/10L/12L copper stacks cleanly)
    cu_ids = sorted(active_copper_layers(pcb))
    inner_ids = [lid for lid in cu_ids if 15 <= lid <= 46]
    total_cu = max(len(cu_ids), 2 + len(inner_ids))
    if total_cu >= 8:
        inner_palette = [
            "#1F8A5B", "#9A67EA", "#06B6D4", "#D99126",
            "#EC4899", "#19806F", "#84CC16", "#F97316",
            "#14B8A6", "#A855F7",
        ]
        layer_cfg = [
            (lid, f"l{idx + 2}", inner_palette[idx % len(inner_palette)], 0.22)
            for idx, lid in enumerate(inner_ids)
        ]
        layer_cfg.append((2, f"l{total_cu}", "#4A8FE7", 0.18))
        layer_cfg.append((1, "l1", "#D9483B", 0.16))
    elif total_cu >= 6 or 17 in inner_ids or 18 in inner_ids:
        layer_cfg = [
            (15, "l2", "#1F8A5B", 0.24),
            (16, "l3", "#9A67EA", 0.22),
            (17, "l4", "#D99126", 0.26),
            (18, "l5", "#19806F", 0.24),
            (2, "l6", "#4A8FE7", 0.18),
            (1, "l1", "#D9483B", 0.16),
        ]
    else:
        layer_cfg = [
            (15, "l2", "#1F8A5B", 0.24),
            (16, "l3", "#D99126", 0.26),
            (2, "l4", "#4A8FE7", 0.18),
            (1, "l1", "#D9483B", 0.16),
        ]
    pour_clip_attr = ' clip-path="url(#board-outline-clip)"' if has_poly_outline else ""
    for lid, lname, col, op in layer_cfg:
        parts.append(f'<g data-layer="{lname}">')
        layer_pours = [pr for pr in pcb.pours if pr.layer_id == lid]
        if layer_pours:
            parts.append(f"<g{pour_clip_attr}>")
            for pr in layer_pours:
                if len(pr.polygon) >= 3:
                    pts_s = _poly_points_str(pr.polygon, vx1, vy1, vh)
                    parts.append(
                        f'<polygon points="{pts_s}" fill="{col}" fill-opacity="{op:.2f}" '
                        f'stroke="{col}" stroke-opacity="0.45" stroke-width="2"/>'
                    )
                else:
                    px1, py1, px2, py2 = pr.bbox
                    if px2 > px1 and py2 > py1:
                        parts.append(
                            f'<rect x="{sx(px1):.1f}" y="{sy(py2):.1f}" width="{px2 - px1:.1f}" '
                            f'height="{py2 - py1:.1f}" fill="{col}" fill-opacity="{op:.2f}" '
                            f'stroke="{col}" stroke-opacity="0.45" stroke-width="2"/>'
                        )
            parts.append("</g>")
        # Tracks on this layer
        line_chunks: list[str] = []
        for tr in pcb.tracks:
            if tr.layer_id != lid:
                continue
            w = max(tr.width, 5.0)
            line_chunks.append(
                f'<line x1="{sx(tr.x1):.1f}" y1="{sy(tr.y1):.1f}" '
                f'x2="{sx(tr.x2):.1f}" y2="{sy(tr.y2):.1f}" '
                f'stroke="{col}" stroke-width="{w:.1f}" stroke-linecap="round" stroke-opacity="0.88"/>'
            )
        parts.extend(line_chunks)
        parts.append('</g>')

    # Keepout regions (subtle hashed outline on outline/slots layer)
    parts.append('<g data-layer="keepouts">')
    for reg in pcb.regions:
        if len(reg.polygon) >= 3:
            pts_s = _poly_points_str(reg.polygon, vx1, vy1, vh)
            parts.append(
                f'<polygon points="{pts_s}" fill="none" stroke="#B45309" stroke-opacity="0.45" '
                f'stroke-dasharray="10 8" stroke-width="2"/>'
            )
    parts.append('</g>')

    # Pads
    parts.append('<g data-layer="pads">')
    for comp in pcb.components.values():
        for p in comp.pads:
            pw = max(p.width, 8.0)
            ph = max(p.height, 8.0)
            fill = "#E0B45A" if p.layer_id in (1, 11) else "#7AB3FF"
            parts.append(
                f'<rect x="{sx(p.x) - pw * 0.5:.1f}" y="{sy(p.y) - ph * 0.5:.1f}" '
                f'width="{pw:.1f}" height="{ph:.1f}" rx="{min(pw, ph) * 0.25:.1f}" '
                f'fill="{fill}" fill-opacity="0.92"/>'
            )
            if p.hole_d > 0.5:
                parts.append(
                    f'<circle cx="{sx(p.x):.1f}" cy="{sy(p.y):.1f}" r="{p.hole_d * 0.5:.1f}" fill="#121519"/>'
                )
    parts.append('</g>')

    # Vias
    parts.append('<g data-layer="vias">')
    for v in pcb.vias:
        vr = max(v.via_d * 0.5, 10.0)
        hr = max(v.hole_d * 0.5, 4.5)
        parts.append(
            f'<circle cx="{sx(v.x):.1f}" cy="{sy(v.y):.1f}" r="{vr:.1f}" fill="#C8D0D8" fill-opacity="0.92"/>'
            f'<circle cx="{sx(v.x):.1f}" cy="{sy(v.y):.1f}" r="{hr:.1f}" fill="#121519"/>'
        )
    parts.append('</g>')

    # Silkscreen / Component hit targets
    parts.append('<g data-layer="silk">')
    for comp in sorted(pcb.components.values(), key=lambda c: c.designator):
        bx_lo, by_lo, bx_hi, by_hi = comp.bbox
        if bx_hi <= bx_lo or by_hi <= by_lo:
            bx_lo, by_lo, bx_hi, by_hi = comp.x - 35.0, comp.y - 35.0, comp.x + 35.0, comp.y + 35.0
        cw = max(bx_hi - bx_lo, 40.0)
        ch = max(by_hi - by_lo, 40.0)
        elcsc, empn, efp = lcsc_by_des.get(comp.designator, ("", "", ""))
        lcsc = comp.lcsc or elcsc or "-"
        val = comp.value or comp.mpn or empn or "-"
        fp = comp.footprint_name or efp or "-"
        des_esc = html.escape(comp.designator, quote=True)
        val_esc = html.escape(val, quote=True)
        fp_esc = html.escape(fp, quote=True)
        lcsc_esc = html.escape(lcsc, quote=True)
        parts.append(
            f'<g class="pcb-comp" tabindex="0" data-ref="{des_esc}" data-val="{val_esc}" '
            f'data-fp="{fp_esc}" data-lcsc="{lcsc_esc}" data-x="{comp.x:.1f}" data-y="{comp.y:.1f}" '
            f'data-pins="{len(comp.pads)}">'
            f'<rect class="comp-box" x="{sx(bx_lo):.1f}" y="{sy(by_hi):.1f}" width="{cw:.1f}" height="{ch:.1f}" '
            f'rx="4" fill="rgba(255,255,255,0.02)" stroke="rgba(229,231,235,0.42)" stroke-width="3"/>'
            f'<text x="{sx(comp.x):.1f}" y="{sy(comp.y) + 8:.1f}" text-anchor="middle" '
            f'fill="#F3F4F6" font-family="ui-monospace,Consolas,monospace" font-size="{min(max(cw * 0.24, 18.0), 34.0):.1f}" '
            f'font-weight="600">{html.escape(comp.designator)}</text>'
            f'</g>'
        )
    parts.append('</g>')
    parts.append('</svg>')
    return "".join(parts)


def _detect_mcu_summary(enet: dict[str, Any]) -> str:
    comps = enet.get("components") or {}
    for item in comps.values():
        pr = item.get("props") or {}
        mpn = str(pr.get("Manufacturer Part") or pr.get("Value") or "")
        up = mpn.upper()
        if any(k in up for k in ("RK3588", "K230", "RK3566", "RV1106", "T113", "V853", "STM32MP", "STM32", "ESP32", "GD32", "CH32", "MSPM0", "RP2040", "NRF5")):
            return mpn
    return "MCU"


def _parse_signoff_metrics(signoff_text: str) -> dict[str, str]:
    # Legacy Markdown is historical evidence only. Never infer success from free text.
    verdicts = re.findall(r"(?m)^- \*\*Verdict\*\*:\s*`(PASS|FAIL|UNMEASURED)`", signoff_text)
    out = {
        "verdict": "FAIL" if verdicts == ["FAIL"] else "UNMEASURED",
        "gate_summary": "",
        "spec_sha256": "",
        "version": "",
    }
    m_gs = re.search(r"Gate Summary\*\*:\s*`([^`]+)`", signoff_text)
    if m_gs:
        out["gate_summary"] = m_gs.group(1)
    m_sha = re.search(r"Spec SHA-256\*\*:\s*`([0-9a-fA-F]+)`", signoff_text)
    if m_sha:
        out["spec_sha256"] = m_sha.group(1)
    m_ver = re.search(r"artifact `([^`]+)`", signoff_text)
    if m_ver:
        out["version"] = m_ver.group(1)
    return out


def _bound_signoff(md: Path | None, project: Path, pcb, fab_dir: Path | None) -> tuple[str, str]:
    """Require a matching, complete sidecar. Do not follow filesystem paths from reports."""
    from .evidence import digest, project_files, sha
    from .quality_gate import runtime_identity
    from .verdict import FAB_GATE_PREFIXES, SCHEMA, STACK_CHECKS, decide

    unknown = ("UNMEASURED", "missing or historical report")
    if not md or not md.is_file():
        return unknown
    companion = md.with_suffix(md.suffix + ".json")
    if not companion.is_file():
        return _parse_signoff_metrics(md.read_text(encoding="utf-8", errors="replace"))["verdict"], "legacy report"
    try:
        report = json.loads(companion.read_text(encoding="utf-8"))
        hashes = report["input_hashes"]
        runtime = runtime_identity()
        if (report["schema"] != SCHEMA or report["markdown_sha256"] != sha(md.read_bytes())
                or hashes["board"] != digest(project_files(project)) or hashes["geometry"] != digest(pcb)
                or hashes["rules"] != runtime["implementation_sha256"]
                or hashes["dependencies"] != runtime["dependencies_sha256"]):
            return unknown
        if report["verdict"] == "FAIL":
            return "FAIL", "reported failure"
        if (report["scope"] != "fabrication" or report["source_kind"] != "external_unbound"
                or not report["require_full_fab"] or not report["strict_freshness"] or report["lvs_only"]
                or report["variant_name"] or "board_plan" in hashes or not fab_dir
                or report.get("unmeasured_gates") or report["missing"] or report["exit_code"] != 0
                or not report["passed"] or report["verdict"] != "PASS"
                or any(f["severity"] in ("blocker", "error") for f in report["findings"])):
            return unknown
        for key, filename in (("gerber_zip", "Gerber.zip"), ("bom", "BOM.csv"), ("cpl", "CPL.csv")):
            if hashes[key] != sha((fab_dir / filename).read_bytes()):
                return unknown
        gates = {*FAB_GATE_PREFIXES, *STACK_CHECKS, "DISK_PARITY"}
        result = decide("fabrication", report["source_kind"], gates | set(report["required_checks"]),
                        report["checks"])
        if result["passed"]:
            return "PASS", "offline fabrication checks only"
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    return unknown


def _load_eval_rows(evals_dir: Path | None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen_vendors: set[str] = set()
    if evals_dir and evals_dir.is_dir():
        res_dir = evals_dir / "results"
        if res_dir.is_dir():
            for jf in sorted(res_dir.glob("*.json"), reverse=True):
                try:
                    data = json.loads(jf.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                results = data.get("tasks") or data.get("results") or []
                t_map = {
                    str(r.get("task_id", "")).split("_")[0]: (
                        "PASS" if (r.get("passed") if "passed" in r else r.get("ok")) else "FAIL"
                    )
                    for r in results
                }
                passed_cnt = sum(1 for v in t_map.values() if v == "PASS")
                total_cnt = max(len(t_map), 6)
                is_ok = bool(data.get("passed") if "passed" in data else data.get("ok"))
                if jf.name.startswith("mcp-stdio-contract__") and "mcp-contract" not in seen_vendors:
                    seen_vendors.add("mcp-contract")
                    rows.append(
                        {
                            "vendor": "MCP Stdio Contract",
                            "model": str(data.get("model") or jf.stem),
                            "version": f"v{data.get('benchmark_version') or __version__}",
                            "tools": str(data.get("tools_exposed") or data.get("tools_count") or 53),
                            "tasks": t_map,
                            "passed_count": passed_cnt,
                            "total_count": total_cnt,
                            "status": "PASS" if is_ok else "FAIL",
                            "note": "Offline deterministic contract & OpenAI/Anthropic/Gemini schema gate",
                        }
                    )
                elif not jf.name.startswith("mcp-stdio-contract__"):
                    vendor = str(data.get("vendor") or jf.stem.split("__")[0])
                    vkey = vendor.lower()
                    if vkey in seen_vendors:
                        continue
                    seen_vendors.add(vkey)
                    status_str = "PASS" if is_ok else (f"{passed_cnt}/{total_cnt}" if passed_cnt > 0 else "FAIL")
                    rows.append(
                        {
                            "vendor": vendor,
                            "model": str(data.get("model") or "-"),
                            "version": f"v{data.get('benchmark_version') or __version__}",
                            "tools": str(data.get("tools_exposed") or data.get("tools_count") or 53),
                            "tasks": t_map,
                            "passed_count": passed_cnt,
                            "total_count": total_cnt,
                            "status": status_str,
                            "note": "Live MCP API verification",
                        }
                    )

    vendor_order = {
        "mcp stdio contract": 0,
        "deepseek": 1,
        "qwen": 2,
        "glm": 3,
        "kimi": 4,
        "minimax": 5,
    }
    rows.sort(key=lambda r: (vendor_order.get(r["vendor"].lower(), 50), r["vendor"].lower()))

    pending_vendors = [
        ("Anthropic", "claude-sonnet-4.6"),
        ("Google", "gemini-3.1-pro"),
        ("OpenAI", "gpt-5.4"),
        ("DeepSeek", "deepseek-v4-pro"),
        ("Qwen", "qwen4-max"),
        ("GLM", "glm-5.4"),
        ("Kimi", "kimi-k3.1-pro"),
        ("MiniMax", "minimax-m4"),
    ]
    for vendor, model_hint in pending_vendors:
        if vendor.lower() in seen_vendors:
            continue
        rows.append(
            {
                "vendor": vendor,
                "model": model_hint,
                "version": "—",
                "tools": "53",
                "tasks": {},
                "passed_count": 0,
                "total_count": 6,
                "status": "PENDING",
                "note": "Pending live API bench run",
            }
        )
    return rows


def _copy_sanitized_text_file(src: Path, dst: Path) -> None:
    txt = _sanitize_cleanroom_text(src.read_text(encoding="utf-8", errors="replace"))
    dst.write_text(txt, encoding="utf-8")


def _prepare_gallery_boards(
    gallery_boards: list[dict[str, Any]] | None,
    odir: Path,
    assets_dir: Path,
) -> list[dict[str, Any]]:
    prepared: list[dict[str, Any]] = []
    if not gallery_boards:
        return prepared

    gallery_root = assets_dir / "gallery"
    for idx, raw in enumerate(gallery_boards, 1):
        title = _sanitize_cleanroom_text(str(raw.get("title") or f"AI_Board_{idx}"))
        slug = _safe_ascii_slug(str(raw.get("slug") or title), f"board_{idx}")
        bdir = gallery_root / slug
        shots_dir = bdir / "shots"
        fab_dir = bdir / "fab"
        shots_dir.mkdir(parents=True, exist_ok=True)
        fab_dir.mkdir(parents=True, exist_ok=True)

        shots: list[dict[str, str]] = []
        src_shots = Path(str(raw["shots_dir"])) if raw.get("shots_dir") else None
        if src_shots and src_shots.is_dir():
            pngs = sorted(src_shots.glob("*.png"), key=lambda p: (0 if p.stem.lower() == "pcb" else 1, p.name))
            sch_i = 1
            for png in pngs:
                if png.stem.lower() == "pcb":
                    dest_name = "pcb.png"
                    cap_zh = f"{title} 嘉立创专业版实机 PCB 截图"
                    cap_en = f"{title} EasyEDA Pro Native PCB View"
                else:
                    dest_name = f"sch_{sch_i:02d}.png"
                    sch_i += 1
                    clean_stem = _sanitize_cleanroom_text(png.stem)
                    cap_zh = f"{title} 原理图：{clean_stem}"
                    cap_en = f"{title} Schematic: {clean_stem}"
                dst_png = shots_dir / dest_name
                shutil.copy2(png, dst_png)
                shots.append(
                    {
                        "rel": f"assets/gallery/{slug}/shots/{dest_name}",
                        "name": dest_name,
                        "title_zh": cap_zh,
                        "title_en": cap_en,
                        "human": _human_size(dst_png.stat().st_size),
                    }
                )

        downloads: list[dict[str, Any]] = []
        src_fab = Path(str(raw["fab_dir"])) if raw.get("fab_dir") else None
        if src_fab and src_fab.is_dir():
            for fname in ("Gerber.zip", "BOM.csv", "CPL.csv"):
                src_f = src_fab / fname
                if src_f.is_file():
                    dst_f = fab_dir / fname
                    if fname.endswith(".csv"):
                        _copy_sanitized_text_file(src_f, dst_f)
                    else:
                        shutil.copy2(src_f, dst_f)
                    downloads.append(
                        {
                            "name": fname,
                            "rel": f"assets/gallery/{slug}/fab/{fname}",
                            "human": _human_size(dst_f.stat().st_size),
                        }
                    )

        src_sig = Path(str(raw["signoff_md"])) if raw.get("signoff_md") else None
        if src_sig and src_sig.is_file():
            dst_sig = fab_dir / "SIGNOFF_SUMMARY.md"
            _copy_sanitized_text_file(src_sig, dst_sig)
            downloads.append(
                {
                    "name": "SIGNOFF_SUMMARY.md",
                    "rel": f"assets/gallery/{slug}/fab/SIGNOFF_SUMMARY.md",
                    "human": _human_size(dst_sig.stat().st_size),
                }
            )

        pcb_shot = next((s for s in shots if s["name"] == "pcb.png"), shots[0] if shots else None)
        sch_shots = [s for s in shots if s["name"] != "pcb.png"]
        prepared.append(
            {
                "slug": slug,
                "title": title,
                "model_badge": _sanitize_cleanroom_text(str(raw.get("model_badge") or "AI Agent")),
                "mcu": _sanitize_cleanroom_text(str(raw.get("mcu") or "MCU")),
                "board_mm": _sanitize_cleanroom_text(str(raw.get("board_mm") or "4L")),
                "parts": int(raw.get("parts") or 0),
                "nets": int(raw.get("nets") or 0),
                "tracks": int(raw.get("tracks") or 0),
                "vias": int(raw.get("vias") or 0),
                "drc_summary_zh": _sanitize_cleanroom_text(str(raw.get("drc_summary_zh") or raw.get("drc_summary") or "UNMEASURED")),
                "drc_summary_en": _sanitize_cleanroom_text(str(raw.get("drc_summary_en") or raw.get("drc_summary") or "UNMEASURED")),
                "workspace": _sanitize_cleanroom_text(str(raw.get("workspace") or "Personal / Agent测试")),
                "pcb_shot": pcb_shot,
                "sch_shots": sch_shots,
                "shots": shots,
                "downloads": downloads,
            }
        )
    return prepared


def generate_showcase_site(
    project_path: Path,
    out_dir: Path,
    *,
    fab_dir: Path | None = None,
    screenshots_dir: Path | None = None,
    signoff_md: Path | None = None,
    handoff_dir: Path | None = None,
    evals_dir: Path | None = None,
    title: str | None = None,
    pcb_title: str | None = None,
    repo_url: str = DEFAULT_REPO_URL,
    video_url: str | None = None,
    workspace_folder: str | None = None,
    workspace_project_uuid: str | None = None,
    gallery_boards: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Generate a self-contained anti-AI-slop GitHub Pages showcase site in `out_dir`."""
    pdir = project_path.resolve()
    odir = out_dir.resolve()
    assets_dir = odir / "assets"
    fab_out = assets_dir / "fab"
    shots_out = assets_dir / "shots"
    odir.mkdir(parents=True, exist_ok=True)
    assets_dir.mkdir(parents=True, exist_ok=True)
    fab_out.mkdir(parents=True, exist_ok=True)
    shots_out.mkdir(parents=True, exist_ok=True)

    pcb = parse_pcb_from_docs(load_project_docs(pdir), pcb_title=pcb_title)
    enet = extract_enet_from_project(pdir)
    signoff_rep = run_production_signoff(pcb)
    prov = check_artifact_freshness(pdir)
    board_title = _sanitize_cleanroom_text(title or pcb.title or pdir.name)
    mcu_name = _detect_mcu_summary(enet)
    bx1, by1, bx2, by2 = pcb.board_bbox
    bw_mm = (bx2 - bx1) * 0.0254
    bh_mm = (by2 - by1) * 0.0254
    layer_count = len(active_copper_layers(pcb))
    comp_count = len(pcb.components)
    net_count = len([n for n in pcb.nets if n])
    track_count = len(pcb.tracks)
    via_count = len(pcb.vias)
    pour_count = len(pcb.pours)

    # Generate interactive BOM (clean-room sanitized)
    ibom_dest = assets_dir / "ibom.html"
    export_ibom_html(pdir, ibom_dest, pcb_title=pcb.title)
    ibom_dest.write_text(_sanitize_cleanroom_text(ibom_dest.read_text(encoding="utf-8", errors="replace")), encoding="utf-8")

    # Generate or copy C11 firmware handoff header (clean-room sanitized)
    pins_dest = assets_dir / "board_pins.h"
    src_pins = (handoff_dir / "board_pins.h") if (handoff_dir and (handoff_dir / "board_pins.h").exists()) else None
    if src_pins is not None:
        pins_text = _sanitize_header_paths(src_pins.read_text(encoding="utf-8", errors="replace"))
        pins_dest.write_text(pins_text, encoding="utf-8")
    else:
        with tempfile.TemporaryDirectory() as td:
            try:
                write_handoff_files(enet, Path(td), project_name=_safe_ascii_slug(board_title, "openplc_board"))
                pins_text = _sanitize_header_paths((Path(td) / "board_pins.h").read_text(encoding="utf-8", errors="replace"))
            except ValueError:
                pins_text = (
                    f"/* {board_title}: Non-MCU hardware design — no programmable pin header required. */\n"
                    "#ifndef BOARD_PINS_H\n#define BOARD_PINS_H\n#define BOARD_HAS_MCU 0\n#endif\n"
                )
            pins_dest.write_text(pins_text, encoding="utf-8")

    status, reason = _bound_signoff(signoff_md, pdir, pcb, fab_dir)
    signoff_meta = {"verdict": status, "reason": reason}
    signoff_dest = assets_dir / "SIGNOFF_SUMMARY.md"
    history = ""
    if signoff_md and signoff_md.is_file():
        history = "\n## Supplied report (historical)\n\n" + _sanitize_header_paths(
            signoff_md.read_text(encoding="utf-8", errors="replace"))
    signoff_dest.write_text(
        f"# Fabrication checks · {board_title}\n\n- **Verdict**: `{status}`\n- {reason}\n"
        f"- Native DRC · UNMEASURED\n- Release eligible · false\n{history}", encoding="utf-8")
    spec_sha = str(prov.get("spec_sha256") or "")
    art_ver = str(prov.get("artifact_version") or __version__)

    # Copy Fab package files (Gerber.zip, BOM.csv, CPL.csv)
    download_ledger: list[dict[str, Any]] = []
    if fab_dir and fab_dir.is_dir():
        for fname, role_zh, role_en in [
            ("Gerber.zip", f"{layer_count} 层 RS-274X 光绘与钻孔包", f"{layer_count}-Layer RS-274X Gerber & Excellon Drill Bundle"),
            ("BOM.csv", "立创 SMT 标准物料清单", "Standard SMT Bill of Materials"),
            ("CPL.csv", "贴片机坐标 Pick-and-Place 文件", "SMT Component Placement Coordinates"),
        ]:
            src_f = fab_dir / fname
            if src_f.is_file():
                dst_f = fab_out / fname
                if fname.endswith(".csv"):
                    _copy_sanitized_text_file(src_f, dst_f)
                else:
                    shutil.copy2(src_f, dst_f)
                download_ledger.append(
                    {
                        "name": fname,
                        "rel": f"assets/fab/{fname}",
                        "role_zh": role_zh,
                        "role_en": role_en,
                        "bytes": dst_f.stat().st_size,
                        "human": _human_size(dst_f.stat().st_size),
                        "sha256": _sha256_file(dst_f)[:12],
                    }
                )

    for rel_path, fname, role_zh, role_en in [
        ("assets/board_pins.h", "board_pins.h", "C11 固件硬件引脚映射头文件", "C11 Firmware Pin Mapping Header"),
        ("assets/SIGNOFF_SUMMARY.md", "SIGNOFF_SUMMARY.md", "全栈签核结果摘要卡", "Full-Stack Sign-Off Summary Card"),
        ("assets/ibom.html", "ibom.html", "离线交互式装配与焊盘检查表", "Offline Interactive BOM Workbench"),
    ]:
        fpath = odir / rel_path
        download_ledger.append(
            {
                "name": fname,
                "rel": rel_path,
                "role_zh": role_zh,
                "role_en": role_en,
                "bytes": fpath.stat().st_size,
                "human": _human_size(fpath.stat().st_size),
                "sha256": _sha256_file(fpath)[:12],
            }
        )

    # Copy client screenshots with clean ASCII filenames
    shots_ledger: list[dict[str, str]] = []
    if screenshots_dir and screenshots_dir.is_dir():
        pngs = sorted(screenshots_dir.glob("*.png"), key=lambda p: (0 if p.stem.lower() == "pcb" else 1, p.name))
        sch_idx = 1
        for png in pngs:
            stem = _sanitize_cleanroom_text(png.stem)
            if png.stem.lower() == "pcb":
                dest_name = "pcb.png"
                cap_zh = f"{board_title} 嘉立创专业版 {layer_count} 层 PCB 实机铺铜视图"
                cap_en = f"{board_title} EasyEDA Pro Native Filled {layer_count}L PCB View"
            else:
                dest_name = f"sch_{sch_idx:02d}.png"
                sch_idx += 1
                cap_zh = f"视图：{stem}"
                cap_en = f"View: {stem}"
            dst_png = shots_out / dest_name
            shutil.copy2(png, dst_png)
            shots_ledger.append(
                {
                    "rel": f"assets/shots/{dest_name}",
                    "name": dest_name,
                    "title_zh": cap_zh,
                    "title_en": cap_en,
                    "human": _human_size(dst_png.stat().st_size),
                }
            )

    gallery_entries = _prepare_gallery_boards(gallery_boards, odir, assets_dir)
    svg_markup = _sanitize_cleanroom_text(_render_interactive_pcb_svg(pcb, enet))
    eval_rows = _load_eval_rows(evals_dir)

    pcb_shot = next((s for s in shots_ledger if s["name"] == "pcb.png"), None)
    pins_preview_lines = "\n".join(pins_text.splitlines()[:28])

    ws_label = _sanitize_cleanroom_text(workspace_folder or "Personal / Agent测试")
    ws_uuid = _sanitize_cleanroom_text(workspace_project_uuid or "")

    index_html = _sanitize_cleanroom_text(
        _build_html_document(
            board_title=board_title,
            mcu_name=mcu_name,
            layer_count=layer_count,
            bw_mil=bx2 - bx1,
            bh_mil=by2 - by1,
            bw_mm=bw_mm,
            bh_mm=bh_mm,
            comp_count=comp_count,
            net_count=net_count,
            track_count=track_count,
            via_count=via_count,
            pour_count=pour_count,
            art_ver=art_ver,
            spec_sha=spec_sha,
            signoff_rep=signoff_rep,
            signoff_meta=signoff_meta,
            ws_label=ws_label,
            ws_uuid=ws_uuid,
            repo_url=repo_url,
            video_url=video_url,
            svg_markup=svg_markup,
            shots_ledger=shots_ledger,
            pcb_shot=pcb_shot,
            pins_preview=pins_preview_lines,
            download_ledger=download_ledger,
            eval_rows=eval_rows,
            gallery_entries=gallery_entries,
        )
    )

    (odir / ".nojekyll").write_text("", encoding="utf-8")
    (odir / "index.html").write_text(index_html, encoding="utf-8")

    verification = {"scope": "fabrication", "verdict": status, "signoff_passed": status == "PASS",
                    "signoff_reason": reason, "native_drc": "UNMEASURED", "eligible_for_release": False}
    manifest_out = {
        "ok": True,
        "generator": f"agent-eda-flow v{__version__}",
        "title": board_title,
        "mcu": mcu_name,
        "layers": layer_count,
        "components": comp_count,
        "nets": net_count,
        "tracks": track_count,
        "vias": via_count,
        "pours": pour_count,
        "board_mm": [round(bw_mm, 2), round(bh_mm, 2)],
        "spec_sha256": spec_sha,
        **verification,
        "screenshots": shots_ledger,
        "downloads": download_ledger,
        "gallery": [
            {
                "slug": g["slug"],
                "title": g["title"],
                "model_badge": g["model_badge"],
                "mcu": g["mcu"],
                "board_mm": g["board_mm"],
                "parts": g["parts"],
                "nets": g["nets"],
                "tracks": g["tracks"],
                "vias": g["vias"],
                "shots_count": len(g["shots"]),
                "downloads_count": len(g["downloads"]),
            }
            for g in gallery_entries
        ],
        "eval_rows": len(eval_rows),
        "index_bytes": (odir / "index.html").stat().st_size,
    }
    manifest_txt = _sanitize_cleanroom_text(json.dumps(manifest_out, ensure_ascii=False, indent=2) + "\n")
    (odir / "showcase_manifest.json").write_text(manifest_txt, encoding="utf-8")
    return {
        "ok": True,
        **verification,
        "out_dir": str(odir),
        "index_html": str(odir / "index.html"),
        "manifest_json": str(odir / "showcase_manifest.json"),
        "components": comp_count,
        "tracks": track_count,
        "vias": via_count,
        "screenshots_count": len(shots_ledger),
        "downloads_count": len(download_ledger),
        "gallery_count": len(gallery_entries),
        "index_bytes": manifest_out["index_bytes"],
    }


def _build_html_document(
    *,
    board_title: str,
    mcu_name: str,
    layer_count: int,
    bw_mil: float,
    bh_mil: float,
    bw_mm: float,
    bh_mm: float,
    comp_count: int,
    net_count: int,
    track_count: int,
    via_count: int,
    pour_count: int,
    art_ver: str,
    spec_sha: str,
    signoff_rep: dict[str, Any],
    signoff_meta: dict[str, str],
    ws_label: str,
    ws_uuid: str,
    repo_url: str,
    video_url: str | None,
    svg_markup: str,
    shots_ledger: list[dict[str, str]],
    pcb_shot: dict[str, str] | None,
    pins_preview: str,
    download_ledger: list[dict[str, Any]],
    eval_rows: list[dict[str, Any]],
    gallery_entries: list[dict[str, Any]],
) -> str:
    sha_short = spec_sha[:12] if spec_sha else "UNMEASURED"
    btitle_esc = html.escape(board_title)
    mcu_esc = html.escape(mcu_name)
    repo_esc = html.escape(repo_url)
    ws_esc = html.escape(ws_label)
    ws_uuid_short = html.escape(ws_uuid[:12] + "..." if len(ws_uuid) > 12 else ws_uuid)

    shots_cards_html = ""
    if shots_ledger:
        card_items: list[str] = []
        for idx, sh in enumerate(shots_ledger):
            rel_e = html.escape(sh["rel"])
            tz = html.escape(sh["title_zh"])
            te = html.escape(sh["title_en"])
            sz = html.escape(sh["human"])
            card_items.append(
                f'<button type="button" class="shot-card" data-shot-idx="{idx}" '
                f'data-src="{rel_e}" data-cap-zh="{tz}" data-cap-en="{te}">'
                f'<div class="shot-thumb"><img src="{rel_e}" alt="{te}" loading="lazy"></div>'
                f'<div class="shot-meta"><span class="shot-title" data-zh="{tz}" data-en="{te}">{tz}</span>'
                f'<span class="shot-size mono">{sz}</span></div></button>'
            )
        shots_cards_html = "".join(card_items)
    else:
        shots_cards_html = (
            '<div class="empty-bench" data-zh="未传入桌面端截图目录（运行 client-verify --screenshot-dir 后可自动嵌入原理图与 PCB 实图）。" '
            'data-en="No client screenshot directory provided (pass --screenshots-dir from client-verify to embed PNGs).">'
            '未传入桌面端截图目录（运行 client-verify --screenshot-dir 后可自动嵌入原理图与 PCB 实图）。</div>'
        )

    dl_rows_html: list[str] = []
    for item in download_ledger:
        rel_e = html.escape(item["rel"])
        nm_e = html.escape(item["name"])
        rz = html.escape(item["role_zh"])
        re_ = html.escape(item["role_en"])
        hm = html.escape(item["human"])
        sh_s = html.escape(item["sha256"])
        dl_rows_html.append(
            f'<tr>'
            f'<td class="mono strong-cell">{nm_e}</td>'
            f'<td data-zh="{rz}" data-en="{re_}">{rz}</td>'
            f'<td class="mono num">{hm}</td>'
            f'<td class="mono muted-cell">{sh_s}</td>'
            f'<td class="act-cell"><a class="dl-link" href="{rel_e}" download="{nm_e}" '
            f'data-zh="下载" data-en="Download">下载</a></td>'
            f'</tr>'
        )

    eval_rows_html: list[str] = []
    for er in eval_rows:
        st = er["status"]
        if st == "PASS":
            badge_cls = "tag-pass"
            st_zh, st_en = "通过", "PASS"
        elif "/" in st:
            badge_cls = "tag-warn"
            st_zh, st_en = f"{st} 通过", f"{st} PASS"
        elif st == "FAIL":
            badge_cls = "tag-fail"
            st_zh, st_en = "失败", "FAIL"
        else:
            badge_cls = "tag-pending"
            st_zh, st_en = "待实测", "Pending"
        tcells = []
        for tid in ("T1", "T2", "T3", "T4", "T5", "T6"):
            tv = er["tasks"].get(tid, "—")
            tcls = "mono num"
            if tv == "PASS":
                tcls += " cell-pass"
            elif tv == "FAIL":
                tcls += " cell-fail"
            else:
                tcls += " muted-cell"
            tcells.append(f'<td class="{tcls}">{html.escape(tv)}</td>')
        eval_rows_html.append(
            f'<tr>'
            f'<td class="strong-cell">{html.escape(er["vendor"])}</td>'
            f'<td class="mono">{html.escape(er["model"])}</td>'
            f'<td class="mono num">{html.escape(er["version"])}</td>'
            f'{"".join(tcells)}'
            f'<td><span class="status-tag {badge_cls}" data-zh="{st_zh}" data-en="{st_en}">{st_zh}</span></td>'
            f'</tr>'
        )

    sec_num = 2
    gallery_nav_link = ""
    gallery_section_html = ""
    if gallery_entries:
        gallery_nav_link = '<a href="#gallery" data-zh="多模型画廊" data-en="AI Gallery">多模型画廊</a>'
        g_cards: list[str] = []
        for g in gallery_entries:
            gt_e = html.escape(g["title"])
            gb_e = html.escape(g["model_badge"])
            gm_e = html.escape(g["mcu"])
            gsz_e = html.escape(g["board_mm"])
            gws_e = html.escape(g["workspace"])
            gdrc_zh = html.escape(g["drc_summary_zh"])
            gdrc_en = html.escape(g["drc_summary_en"])
            if g["pcb_shot"]:
                ps = g["pcb_shot"]
                prel = html.escape(ps["rel"])
                pcz = html.escape(ps["title_zh"])
                pce = html.escape(ps["title_en"])
                main_shot_html = (
                    f'<button type="button" class="shot-card gallery-main-shot" '
                    f'data-src="{prel}" data-cap-zh="{pcz}" data-cap-en="{pce}">'
                    f'<img src="{prel}" alt="{pce}" loading="lazy">'
                    f'<span class="shot-pill mono" data-zh="PCB 铺铜实图 · 点击放大" data-en="Native PCB View · Zoom">PCB 铺铜实图 · 点击放大</span>'
                    f'</button>'
                )
            else:
                main_shot_html = '<div class="empty-bench">No PCB preview</div>'

            thumb_items: list[str] = []
            for ss in g["sch_shots"][:4]:
                srel = html.escape(ss["rel"])
                scz = html.escape(ss["title_zh"])
                sce = html.escape(ss["title_en"])
                thumb_items.append(
                    f'<button type="button" class="shot-card gallery-thumb-btn" '
                    f'data-src="{srel}" data-cap-zh="{scz}" data-cap-en="{sce}">'
                    f'<img src="{srel}" alt="{sce}" loading="lazy">'
                    f'</button>'
                )
            thumbs_html = f'<div class="gallery-thumbs">{"".join(thumb_items)}</div>' if thumb_items else ""

            dl_items: list[str] = []
            for d in g["downloads"]:
                drel = html.escape(d["rel"])
                dnm = html.escape(d["name"])
                dh = html.escape(d["human"])
                dl_items.append(
                    f'<a class="dl-link" href="{drel}" download="{dnm}" title="{dnm} ({dh})">{dnm}</a>'
                )

            g_cards.append(
                f'<article class="gallery-card">'
                f'  <div class="gallery-card-head">'
                f'    <div>'
                f'      <h3 class="gallery-title mono">{gt_e}</h3>'
                f'      <div class="gallery-sub mono">{gm_e} · {gsz_e}</div>'
                f'    </div>'
                f'    <span class="status-tag tag-pass mono">{gb_e}</span>'
                f'  </div>'
                f'  {main_shot_html}'
                f'  {thumbs_html}'
                f'  <dl class="gallery-meta">'
                f'    <div><dt data-zh="物理规模" data-en="Scale">物理规模</dt><dd class="mono num">{g["parts"]} parts · {g["nets"]} nets · {g["tracks"]} tracks · {g["vias"]} vias</dd></div>'
                f'    <div><dt data-zh="历史记录" data-en="Historical note">历史记录</dt><dd class="mono" data-zh="{gdrc_zh}" data-en="{gdrc_en}">{gdrc_zh}</dd></div>'
                f'    <div><dt data-zh="工作区" data-en="Workspace">工作区</dt><dd class="mono">{gws_e}</dd></div>'
                f'  </dl>'
                f'  <div class="gallery-dl-row">{"".join(dl_items)}</div>'
                f'</article>'
            )

        gallery_section_html = f"""
<section id="gallery" class="section">
  <div class="container">
    <div class="sec-head">
      <div>
        <h2 class="sec-title"><span class="sec-index">{sec_num:02d}</span><span data-zh="多模型自主出板实机画廊" data-en="Model-Tagged Autonomous Board Gallery">多模型自主出板实机画廊</span></h2>
      </div>
      <p class="sec-sub" data-zh="各项目独立归档，结果以对应报告为准" data-en="Each project has separate evidence">各项目独立归档，结果以对应报告为准</p>
    </div>
    <div class="gallery-grid">
      {"".join(g_cards)}
    </div>
  </div>
</section>
"""
        sec_num += 1

    ev_idx = f"{sec_num:02d}"
    wf_idx = f"{sec_num + 1:02d}"
    deliv_idx = f"{sec_num + 2:02d}"
    bench_idx = f"{sec_num + 3:02d}"

    status = signoff_meta["verdict"]
    drc_rows_html = (
        f'<tr><td>Local signoff</td><td>Design</td><td>{signoff_rep["summary"]["error_count"]} errors</td></tr>'
        f'<tr><td>Fabrication</td><td>{signoff_meta["reason"]}</td><td>{status}</td></tr>'
        '<tr><td>Native DRC</td><td>Client</td><td>UNMEASURED</td></tr>'
    )
    hero_subtitle_zh = f"{btitle_esc} · {layer_count} 层 PCB 工程记录"
    hero_subtitle_en = f"{btitle_esc} · {layer_count}-layer PCB project"
    hero_lead_zh = f"{comp_count} 个器件，{net_count} 个网络，{track_count} 条走线。制造文件检查 {status}。"
    hero_lead_en = f"{comp_count} parts, {net_count} nets, {track_count} tracks. Fabrication checks {status}."

    if video_url:
        vurl_e = html.escape(video_url)
        video_block = (
            f'<div class="video-frame">'
            f'<video controls preload="metadata" playsinline style="width:100%;height:100%;object-fit:contain;background:#121519;">'
            f'<source src="{vurl_e}" type="video/mp4">'
            f'</video></div>'
        )
    elif pcb_shot:
        pcb_rel = html.escape(pcb_shot["rel"])
        video_block = (
            f'<div class="video-slot">'
            f'<img src="{pcb_rel}" alt="{btitle_esc} EasyEDA Pro PCB">'
            f'<div class="video-caption">'
            f'<div class="cap-title" data-zh="实机双窗演示录屏接入位（--video-url）" data-en="Live Dual-Window Recording Slot (--video-url)">实机双窗演示录屏接入位（--video-url）</div>'
            f'<div class="cap-sub" data-zh="上图为 {btitle_esc} 四层实板无压缩铺铜渲染；传入 MP4 或嵌入地址后直接渲染播放器。" '
            f'data-en="Showing {btitle_esc} 4-layer copper-filled PCB render; pass --video-url when exporting to embed playback.">'
            f'上图为 {btitle_esc} 四层实板无压缩铺铜渲染；传入 MP4 或嵌入地址后直接渲染播放器。</div>'
            f'</div></div>'
        )
    else:
        video_block = (
            '<div class="video-slot empty-video">'
            '<div class="video-caption">'
            '<div class="cap-title" data-zh="演示视频接入位（--video-url）" data-en="Demo Video Slot (--video-url)">演示视频接入位（--video-url）</div>'
            '<div class="cap-sub" data-zh="构建时传入 --video-url <mp4> 即可嵌入真实双屏演示。" data-en="Pass --video-url <mp4> during generation to embed recorded playback.">构建时传入 --video-url &lt;mp4&gt; 即可嵌入真实双屏演示。</div>'
            '</div></div>'
        )

    if layer_count >= 8:
        if layer_count >= 12:
            stack_code, stack_title = "JLC12161H-3313", "12-Layer High-Density SoC/LPDDR5/PCIe3"
            layer_meta = [
                ("l1", "L1 Top", "#D9483B", "L1 Top Signal · 1 oz"),
                ("l2", "L2 GND", "#1F8A5B", "L2 Solid Reference GND · 0.5 oz"),
                ("l3", "L3 Sig", "#9A67EA", "L3 Inner Signal (H) · 0.5 oz"),
                ("l4", "L4 Sig", "#06B6D4", "L4 Inner Signal (V) · 0.5 oz"),
                ("l5", "L5 GND", "#19806F", "L5 Solid Reference GND · 0.5 oz"),
                ("l6", "L6 PWR", "#D99126", "L6 Split Core/DDR Power · 0.5 oz"),
                ("l7", "L7 PWR", "#F97316", "L7 Split IO/Aux Power · 0.5 oz"),
                ("l8", "L8 GND", "#14B8A6", "L8 Solid Reference GND · 0.5 oz"),
                ("l9", "L9 Sig", "#EC4899", "L9 Inner Signal (H) · 0.5 oz"),
                ("l10", "L10 Sig", "#84CC16", "L10 Inner Signal (V) · 0.5 oz"),
                ("l11", "L11 GND", "#0F766E", "L11 Solid Reference GND · 0.5 oz"),
                ("l12", "L12 Bot", "#4A8FE7", "L12 Bottom Signal / Decap · 1 oz"),
            ]
        elif layer_count >= 10:
            stack_code, stack_title = "JLC10161H-3313", "10-Layer High-Density SoC/DDR"
            layer_meta = [
                ("l1", "L1 Top", "#D9483B", "L1 Top Signal · 1 oz"),
                ("l2", "L2 GND", "#1F8A5B", "L2 Solid Reference GND · 0.5 oz"),
                ("l3", "L3 Sig", "#9A67EA", "L3 Inner Signal (H) · 0.5 oz"),
                ("l4", "L4 Sig", "#06B6D4", "L4 Inner Signal (V) · 0.5 oz"),
                ("l5", "L5 GND", "#19806F", "L5 Solid Reference GND · 0.5 oz"),
                ("l6", "L6 PWR", "#D99126", "L6 Split Power Islands · 0.5 oz"),
                ("l7", "L7 Sig", "#EC4899", "L7 Inner Signal (H) · 0.5 oz"),
                ("l8", "L8 Sig", "#84CC16", "L8 Inner Signal (V) · 0.5 oz"),
                ("l9", "L9 GND", "#0F766E", "L9 Solid Reference GND · 0.5 oz"),
                ("l10", "L10 Bot", "#4A8FE7", "L10 Bottom Signal / Decap · 1 oz"),
            ]
        else:
            stack_code, stack_title = "JLC08161H-3313", "8-Layer High-Speed BGA/SoC"
            layer_meta = [
                ("l1", "L1 Top", "#D9483B", "L1 Top Signal · 1 oz (No Outer Pour)"),
                ("l2", "L2 GND", "#1F8A5B", "L2 Solid Reference GND · 0.5 oz"),
                ("l3", "L3 Sig", "#9A67EA", "L3 Inner Signal (H) · 0.5 oz"),
                ("l4", "L4 Sig", "#06B6D4", "L4 Inner Signal (V) · 0.5 oz"),
                ("l5", "L5 PWR", "#D99126", "L5 Split Power Islands · 0.5 oz"),
                ("l6", "L6 Sig", "#EC4899", "L6 Inner Signal (H) · 0.5 oz"),
                ("l7", "L7 GND", "#19806F", "L7 Solid Reference GND · 0.5 oz"),
                ("l8", "L8 Bot", "#4A8FE7", "L8 Bottom Signal / BGA Decap · 1 oz"),
            ]
        layer_pills_html = "\n            ".join(
            f'<button type="button" class="layer-btn active" data-layer-toggle="{k}"><span class="swatch" style="background:{c}"></span>{lbl}</button>'
            for k, lbl, c, _ in layer_meta
        )
        svg_h = 60 + len(layer_meta) * 26
        bars = []
        for i, (_k, _lbl, c, desc) in enumerate(layer_meta):
            yy = 44 + i * 26
            bars.append(f'<rect x="16" y="{yy}" width="520" height="20" fill="{c}" rx="2"/>')
            bars.append(
                f'<text x="28" y="{yy + 14}" font-family="ui-monospace,Consolas,monospace" '
                f'font-size="11.5" font-weight="700" fill="#FFFFFF">{desc}</text>'
            )
        bars_str = "\n            ".join(bars)
        stackup_svg_html = f"""<svg viewBox="0 0 920 {svg_h}" width="100%" style="max-width:920px;display:block;margin:0 auto;" role="img" aria-label="{stack_code} {layer_count}-Layer Stackup">
            <rect x="0" y="0" width="920" height="{svg_h}" fill="#FFFFFF"/>
            <text x="16" y="26" font-family="ui-monospace,Consolas,monospace" font-size="13" font-weight="700" fill="#141517">STACKUP: {stack_code} (1.60 mm {stack_title} · Er = 4.10)</text>
            {bars_str}
            <rect x="560" y="44" width="344" height="{max(196, svg_h - 60)}" fill="#F9F8F4" stroke="#DFDDD4" rx="4"/>
            <text x="578" y="72" font-family="ui-monospace,Consolas,monospace" font-size="12.5" font-weight="700" fill="#141517">{layer_count}-LAYER HIGH-DENSITY FLOOR</text>
            <line x1="578" y1="84" x2="886" y2="84" stroke="#DFDDD4"/>
            <text x="578" y="114" font-family="ui-monospace,Consolas,monospace" font-size="12" fill="#0E6B47" font-weight="700">Min Trace/Space : 3.5 / 3.5 mil</text>
            <text x="578" y="144" font-family="ui-monospace,Consolas,monospace" font-size="12" fill="#141517">Free VIPPO Via  : 14.0 / 8.0 mil (0.35/0.20mm)</text>
            <text x="578" y="174" font-family="ui-monospace,Consolas,monospace" font-size="12" fill="#141517">BGA Escape      : 0.65 mm Dogbone / Resin VIPPO</text>
            <text x="578" y="204" font-family="ui-monospace,Consolas,monospace" font-size="12" fill="#141517">Impedance       : 50R SE · 85/90/100R Diff</text>
            <text x="578" y="234" font-family="ui-monospace,Consolas,monospace" font-size="12" fill="#3C4047">Outer Pour      : None (P17 = 0, Solid Inner GND)</text>
          </svg>"""
        stackup_hint_zh = f"{stack_code} {layer_count} 层高密 BGA 阻抗叠层与免费 VIPPO 工艺"
        stackup_hint_en = f"{stack_code} {layer_count}-layer high-density BGA stackup & free VIPPO floor"
    elif layer_count >= 6:
        layer_pills_html = (
            '<button type="button" class="layer-btn active" data-layer-toggle="l1"><span class="swatch" style="background:#D9483B"></span>L1 Top</button>\n'
            '            <button type="button" class="layer-btn active" data-layer-toggle="l2"><span class="swatch" style="background:#1F8A5B"></span>L2 GND</button>\n'
            '            <button type="button" class="layer-btn active" data-layer-toggle="l3"><span class="swatch" style="background:#9A67EA"></span>L3 Sig</button>\n'
            '            <button type="button" class="layer-btn active" data-layer-toggle="l4"><span class="swatch" style="background:#D99126"></span>L4 PWR</button>\n'
            '            <button type="button" class="layer-btn active" data-layer-toggle="l5"><span class="swatch" style="background:#19806F"></span>L5 GND</button>\n'
            '            <button type="button" class="layer-btn active" data-layer-toggle="l6"><span class="swatch" style="background:#4A8FE7"></span>L6 Bot</button>'
        )
        stackup_svg_html = """<svg viewBox="0 0 920 336" width="100%" style="max-width:920px;display:block;margin:0 auto;" role="img" aria-label="JLC06161H-3313 6-Layer Stackup">
            <rect x="0" y="0" width="920" height="336" fill="#FFFFFF"/>
            <text x="16" y="26" font-family="ui-monospace,Consolas,monospace" font-size="13" font-weight="700" fill="#141517">STACKUP: JLC06161H-3313 (1.60 mm Standard 6-Layer · Er = 4.10 / 4.40)</text>
            <rect x="16" y="44" width="520" height="22" fill="#D9483B" rx="2"/>
            <text x="28" y="59" font-family="ui-monospace,Consolas,monospace" font-size="12" font-weight="700" fill="#FFFFFF">L1 Top Signal · 1 oz (1.38 mil / 35 um)</text>
            <rect x="16" y="68" width="520" height="20" fill="#EFECE4" stroke="#DFDDD4"/>
            <text x="28" y="82" font-family="ui-monospace,Consolas,monospace" font-size="11" fill="#3C4047">Prepreg 3313 · 3.94 mil (0.100 mm) · Dk = 4.10</text>
            <rect x="16" y="90" width="520" height="18" fill="#0E6B47" rx="2"/>
            <text x="28" y="103" font-family="ui-monospace,Consolas,monospace" font-size="11.5" font-weight="700" fill="#FFFFFF">L2 Solid Reference GND · 0.5 oz (0.69 mil) — Uncut Shield</text>
            <rect x="16" y="110" width="520" height="24" fill="#F6F5F0" stroke="#DFDDD4"/>
            <text x="28" y="126" font-family="ui-monospace,Consolas,monospace" font-size="11" fill="#3C4047">FR4 Core · 21.65 mil (0.550 mm)</text>
            <rect x="16" y="136" width="520" height="18" fill="#334155" rx="2"/>
            <text x="28" y="149" font-family="ui-monospace,Consolas,monospace" font-size="11.5" font-weight="700" fill="#FFFFFF">L3 Inner Signal (Inner2) · 0.5 oz + Coplanar GND Pour</text>
            <rect x="16" y="156" width="520" height="24" fill="#EFECE4" stroke="#DFDDD4"/>
            <text x="28" y="172" font-family="ui-monospace,Consolas,monospace" font-size="11" fill="#3C4047">Prepreg 7628×2 · 16.54 mil (0.420 mm)</text>
            <rect x="16" y="182" width="520" height="18" fill="#9A5B13" rx="2"/>
            <text x="28" y="195" font-family="ui-monospace,Consolas,monospace" font-size="11.5" font-weight="700" fill="#FFFFFF">L4 Split Power Islands (Inner3) · 0.5 oz</text>
            <rect x="16" y="202" width="520" height="24" fill="#F6F5F0" stroke="#DFDDD4"/>
            <text x="28" y="218" font-family="ui-monospace,Consolas,monospace" font-size="11" fill="#3C4047">FR4 Core · 21.65 mil (0.550 mm)</text>
            <rect x="16" y="228" width="520" height="18" fill="#0F766E" rx="2"/>
            <text x="28" y="241" font-family="ui-monospace,Consolas,monospace" font-size="11.5" font-weight="700" fill="#FFFFFF">L5 Solid Reference GND (Inner4) · 0.5 oz</text>
            <rect x="16" y="248" width="520" height="20" fill="#EFECE4" stroke="#DFDDD4"/>
            <text x="28" y="262" font-family="ui-monospace,Consolas,monospace" font-size="11" fill="#3C4047">Prepreg 3313 · 3.94 mil (0.100 mm) · Dk = 4.10</text>
            <rect x="16" y="270" width="520" height="22" fill="#2563EB" rx="2"/>
            <text x="28" y="285" font-family="ui-monospace,Consolas,monospace" font-size="12" font-weight="700" fill="#FFFFFF">L6 Bottom Signal / Passive Bank · 1 oz (1.38 mil / 35 um)</text>
            <rect x="560" y="44" width="344" height="248" fill="#F9F8F4" stroke="#DFDDD4" rx="4"/>
            <text x="578" y="72" font-family="ui-monospace,Consolas,monospace" font-size="12.5" font-weight="700" fill="#141517">6-LAYER PROCESS FLOOR</text>
            <line x1="578" y1="84" x2="886" y2="84" stroke="#DFDDD4"/>
            <text x="578" y="114" font-family="ui-monospace,Consolas,monospace" font-size="12" fill="#0E6B47" font-weight="700">Min Trace/Space : 4.0 / 4.0 mil</text>
            <text x="578" y="146" font-family="ui-monospace,Consolas,monospace" font-size="12" fill="#141517">Free Via Floor  : 14.0 / 8.0 mil (0.35/0.20mm)</text>
            <text x="578" y="178" font-family="ui-monospace,Consolas,monospace" font-size="12" fill="#141517">50 Ohm Single   : W ≈ 5.8 mil (L1→L2)</text>
            <text x="578" y="210" font-family="ui-monospace,Consolas,monospace" font-size="12" fill="#141517">90/100 Ohm Diff : Fine-pitch CSI/USB/CAN</text>
            <text x="578" y="242" font-family="ui-monospace,Consolas,monospace" font-size="12" fill="#3C4047">Hole-to-Hole    : >= 10.0 mil</text>
            <text x="578" y="274" font-family="ui-monospace,Consolas,monospace" font-size="12" fill="#3C4047">Edge Clearance  : >= 15.0 mil (rounded corners)</text>
          </svg>"""
        stackup_hint_zh = "JLC06161H-3313 标准六层叠层与免费过孔工艺"
        stackup_hint_en = "JLC06161H-3313 6-layer stackup & free via floor"
    else:
        layer_pills_html = (
            '<button type="button" class="layer-btn active" data-layer-toggle="l1"><span class="swatch" style="background:#D9483B"></span>L1 Top</button>\n'
            '            <button type="button" class="layer-btn active" data-layer-toggle="l2"><span class="swatch" style="background:#1F8A5B"></span>L2 GND</button>\n'
            '            <button type="button" class="layer-btn active" data-layer-toggle="l3"><span class="swatch" style="background:#D99126"></span>L3 PWR</button>\n'
            '            <button type="button" class="layer-btn active" data-layer-toggle="l4"><span class="swatch" style="background:#4A8FE7"></span>L4 Bot</button>'
        )
        stackup_svg_html = """<svg viewBox="0 0 920 290" width="100%" style="max-width:920px;display:block;margin:0 auto;" role="img" aria-label="JLC04161H-7628 4-Layer Stackup">
            <rect x="0" y="0" width="920" height="290" fill="#FFFFFF"/>
            <text x="16" y="26" font-family="ui-monospace,Consolas,monospace" font-size="13" font-weight="700" fill="#141517">STACKUP: JLC04161H-7628 (1.60 mm Standard 4-Layer · Er = 4.4 / 4.2)</text>
            <rect x="16" y="46" width="520" height="22" fill="#D9483B" rx="2"/>
            <text x="28" y="61" font-family="ui-monospace,Consolas,monospace" font-size="12" font-weight="700" fill="#FFFFFF">L1 Top Signal · 1 oz (1.38 mil / 35 um)</text>
            <rect x="16" y="72" width="520" height="32" fill="#EFECE4" stroke="#DFDDD4"/>
            <text x="28" y="92" font-family="ui-monospace,Consolas,monospace" font-size="12" fill="#3C4047">Prepreg 7628 · 8.28 mil (0.210 mm) · Dk = 4.4</text>
            <rect x="16" y="108" width="520" height="18" fill="#0E6B47" rx="2"/>
            <text x="28" y="121" font-family="ui-monospace,Consolas,monospace" font-size="11.5" font-weight="700" fill="#FFFFFF">L2 Solid Reference GND · 0.5 oz (0.69 mil) — No Splits</text>
            <rect x="16" y="130" width="520" height="58" fill="#F6F5F0" stroke="#DFDDD4"/>
            <text x="28" y="163" font-family="ui-monospace,Consolas,monospace" font-size="12" fill="#3C4047">FR4 Core · 47.24 mil (1.20 mm)</text>
            <rect x="16" y="192" width="520" height="18" fill="#9A5B13" rx="2"/>
            <text x="28" y="205" font-family="ui-monospace,Consolas,monospace" font-size="11.5" font-weight="700" fill="#FFFFFF">L3 Power Islands (VDD3V3 / VDD24V / VCC5V) · 0.5 oz</text>
            <rect x="16" y="214" width="520" height="32" fill="#EFECE4" stroke="#DFDDD4"/>
            <text x="28" y="234" font-family="ui-monospace,Consolas,monospace" font-size="12" fill="#3C4047">Prepreg 7628 · 8.28 mil (0.210 mm)</text>
            <rect x="16" y="250" width="520" height="22" fill="#2563EB" rx="2"/>
            <text x="28" y="265" font-family="ui-monospace,Consolas,monospace" font-size="12" font-weight="700" fill="#FFFFFF">L4 Bottom Signal · 1 oz (1.38 mil / 35 um)</text>
            <rect x="560" y="46" width="344" height="226" fill="#F9F8F4" stroke="#DFDDD4" rx="4"/>
            <text x="578" y="74" font-family="ui-monospace,Consolas,monospace" font-size="12.5" font-weight="700" fill="#141517">CALCULATED IMPEDANCE GEOMETRIES</text>
            <line x1="578" y1="86" x2="886" y2="86" stroke="#DFDDD4"/>
            <text x="578" y="114" font-family="ui-monospace,Consolas,monospace" font-size="12" fill="#0E6B47" font-weight="700">50 Ohm RF CPWG  : W = 13.26 mil, G = 12.0 mil</text>
            <text x="578" y="146" font-family="ui-monospace,Consolas,monospace" font-size="12" fill="#141517">90 Ohm USB Diff : W =  8.00 mil, S =  6.5 mil</text>
            <text x="578" y="178" font-family="ui-monospace,Consolas,monospace" font-size="12" fill="#141517">100 Ohm CAN/ETH : W =  6.80 mil, S =  7.5 mil</text>
            <text x="578" y="210" font-family="ui-monospace,Consolas,monospace" font-size="12" fill="#3C4047">1oz Min Trace   : >= 6.12 mil (Router &gt;= 7.5 mil)</text>
            <text x="578" y="242" font-family="ui-monospace,Consolas,monospace" font-size="12" fill="#3C4047">Hole-to-Hole    : &gt;= 12.2 mil (Std &gt;= 11.8 mil)</text>
          </svg>"""
        stackup_hint_zh = "JLC04161H-7628 免费四层标准叠层与阻抗参数"
        stackup_hint_en = "JLC04161H-7628 4-layer stackup & Z0 geometries"

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{btitle_esc} | agent-eda-flow v{html.escape(__version__)} Hardware Dossier</title>
<style>
:root {{
  --bg: #F6F5F0;
  --surface: #FFFFFF;
  --surface-alt: #EFECE4;
  --surface-subtle: #F9F8F4;
  --border: #DFDDD4;
  --border-strong: #C9C5B8;
  --stage: #121519;
  --ink: #141517;
  --ink-body: #3C4047;
  --ink-muted: #666B75;
  --accent: #0E6B47;
  --accent-hover: #0B5538;
  --accent-tint: #EAF5EF;
  --accent-line: #B7DEC9;
  --copper: #9A5B13;
  --copper-tint: #FAF3E8;
  --copper-line: #E5CFAF;
  --crimson: #B42318;
  --crimson-tint: #FEF2F2;
  --crimson-line: #F5C2BE;
  --sans: "Microsoft YaHei UI", "PingFang SC", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  --mono: ui-monospace, "Cascadia Mono", Consolas, "SFMono-Regular", monospace;
}}

*, *::before, *::after {{ box-sizing: border-box; }}
html {{ scroll-behavior: smooth; overflow-x: clip; }}
body {{
  margin: 0;
  background: var(--bg);
  color: var(--ink-body);
  font-family: var(--sans);
  font-size: 14px;
  line-height: 1.6;
  -webkit-font-smoothing: auto;
  overflow-x: clip;
}}
.mono {{ font-family: var(--mono); }}
.num {{ font-variant-numeric: tabular-nums; }}

a {{ color: inherit; text-decoration: none; }}
button {{ font-family: inherit; cursor: pointer; }}

.container {{
  max-width: 1280px;
  margin: 0 auto;
  padding: 0 24px;
}}

/* Sticky 56px Hairline Topbar */
.topbar {{
  position: sticky;
  top: 0;
  z-index: 40;
  height: 56px;
  background: rgba(246, 245, 240, 0.94);
  backdrop-filter: saturate(140%) blur(6px);
  border-bottom: 1px solid var(--border);
}}
.topbar-inner {{
  height: 100%;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
}}
.brand {{
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
  flex-shrink: 0;
  white-space: nowrap;
}}
.brand-mark {{
  width: 22px;
  height: 22px;
  border-radius: 4px;
  background: var(--ink);
  color: #FFFFFF;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-family: var(--mono);
  font-size: 11px;
  font-weight: 700;
}}
.brand-name {{
  font-size: 15px;
  font-weight: 700;
  color: var(--ink);
  letter-spacing: -0.01em;
}}
.ver-chip {{
  font-family: var(--mono);
  font-size: 12px;
  color: var(--ink-muted);
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 4px;
  padding: 1px 7px;
  white-space: nowrap;
}}
.nav-links {{
  display: flex;
  align-items: center;
  gap: 20px;
  overflow-x: auto;
}}
.nav-links a {{
  font-size: 13px;
  color: var(--ink-muted);
  white-space: nowrap;
  flex-shrink: 0;
  padding: 4px 0;
  transition: color 0.15s;
}}
.nav-links a:hover {{ color: var(--ink); }}
.top-actions {{
  display: flex;
  align-items: center;
  gap: 10px;
  flex-shrink: 0;
}}
.btn-lang, .btn-gh {{
  height: 32px;
  padding: 0 11px;
  border-radius: 4px;
  border: 1px solid var(--border-strong);
  background: var(--surface);
  color: var(--ink);
  font-size: 12px;
  font-weight: 600;
  display: inline-flex;
  align-items: center;
  white-space: nowrap;
  flex-shrink: 0;
}}
.btn-lang:hover, .btn-gh:hover {{
  background: var(--surface-alt);
}}

/* Section Rhythm */
.section {{
  padding: 44px 0;
  border-bottom: 1px solid var(--border);
}}
.section:last-of-type {{ border-bottom: none; }}
.sec-head {{
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 16px;
  margin-bottom: 20px;
  flex-wrap: wrap;
}}
.sec-index {{
  font-family: var(--mono);
  font-size: 12px;
  color: var(--copper);
  letter-spacing: 0.04em;
  margin-right: 8px;
}}
.sec-title {{
  margin: 0;
  font-size: 20px;
  font-weight: 700;
  color: var(--ink);
  letter-spacing: -0.015em;
}}
.sec-sub {{
  margin: 0;
  font-size: 13px;
  color: var(--ink-muted);
}}

/* Editorial Hero (7:5 Split) */
.hero {{
  padding: 40px 0 44px;
  border-bottom: 1px solid var(--border);
}}
.hero-grid {{
  display: grid;
  grid-template-columns: minmax(0, 7fr) minmax(0, 5fr);
  gap: 28px;
  align-items: start;
}}
.hero-grid > *, .evidence-grid > *, .deliv-grid > *, .phase-rail > * {{
  min-width: 0;
  max-width: 100%;
}}
.hero-kicker {{
  font-family: var(--mono);
  font-size: 12px;
  color: var(--accent);
  font-weight: 600;
  margin-bottom: 10px;
  letter-spacing: 0.02em;
  overflow-wrap: anywhere;
}}
.hero-title {{
  margin: 0 0 14px;
  font-size: clamp(26px, 3.2vw, 38px);
  line-height: 1.18;
  font-weight: 700;
  color: var(--ink);
  letter-spacing: -0.02em;
}}
.hero-lead {{
  margin: 0 0 22px;
  font-size: 15px;
  color: var(--ink-body);
  max-width: 62ch;
}}
.hero-cta {{
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  margin-bottom: 22px;
}}
.btn-primary {{
  height: 38px;
  padding: 0 16px;
  border-radius: 4px;
  border: 1px solid var(--accent);
  background: var(--accent);
  color: #FFFFFF;
  font-size: 13px;
  font-weight: 600;
  display: inline-flex;
  align-items: center;
  white-space: nowrap;
  flex-shrink: 0;
}}
.btn-primary:hover {{ background: var(--accent-hover); }}
.btn-secondary {{
  height: 38px;
  padding: 0 16px;
  border-radius: 4px;
  border: 1px solid var(--border-strong);
  background: var(--surface);
  color: var(--ink);
  font-size: 13px;
  font-weight: 600;
  display: inline-flex;
  align-items: center;
  white-space: nowrap;
  flex-shrink: 0;
}}
.btn-secondary:hover {{ background: var(--surface-alt); }}

.cli-strip {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 10px 14px;
  min-width: 0;
  max-width: 100%;
}}
.cli-code {{
  font-family: var(--mono);
  font-size: 12.5px;
  color: var(--ink);
  overflow-x: auto;
  white-space: nowrap;
  min-width: 0;
  flex: 1 1 auto;
}}
.copy-btn {{
  height: 28px;
  padding: 0 10px;
  border-radius: 4px;
  border: 1px solid var(--border-strong);
  background: var(--surface-subtle);
  color: var(--ink);
  font-size: 12px;
  font-weight: 600;
  white-space: nowrap;
  flex-shrink: 0;
}}
.copy-btn:hover {{ background: var(--surface-alt); }}

/* Hardware Spec Plate */
.spec-plate {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 6px;
  overflow: hidden;
}}
.spec-plate-head {{
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 10px 14px;
  background: var(--surface-alt);
  border-bottom: 1px solid var(--border);
  font-size: 12px;
  font-weight: 700;
  color: var(--ink);
}}
.spec-table {{
  width: 100%;
  border-collapse: collapse;
}}
.spec-table th, .spec-table td {{
  padding: 8px 14px;
  border-bottom: 1px solid var(--border);
  font-size: 13px;
  text-align: left;
  vertical-align: middle;
}}
.spec-table tr:last-child th, .spec-table tr:last-child td {{ border-bottom: none; }}
.spec-table th {{
  width: 40%;
  color: var(--ink-muted);
  font-weight: 500;
}}
.spec-table td {{
  color: var(--ink);
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  word-break: break-word;
}}

.status-tag {{
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  border-radius: 4px;
  font-size: 12px;
  font-weight: 600;
  white-space: nowrap;
  flex-shrink: 0;
}}
.tag-pass {{
  background: var(--accent-tint);
  color: var(--accent);
  border: 1px solid var(--accent-line);
}}
.tag-fail {{
  background: var(--crimson-tint);
  color: var(--crimson);
  border: 1px solid var(--crimson-line);
}}
.tag-pending {{
  background: var(--surface-subtle);
  color: var(--ink-muted);
  border: 1px solid var(--border);
}}
.tag-warn {{
  background: var(--copper-tint);
  color: var(--copper);
  border: 1px solid var(--copper-line);
}}

/* Section 02: Model-Tagged Autonomous Board Gallery */
.gallery-grid {{
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 18px;
}}
.gallery-grid > * {{
  min-width: 0;
  max-width: 100%;
}}
.gallery-card {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 16px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}}
.gallery-card-head {{
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}}
.gallery-title {{
  margin: 0 0 3px;
  font-size: 16px;
  font-weight: 700;
  color: var(--ink);
}}
.gallery-sub {{
  font-size: 12px;
  color: var(--ink-muted);
}}
.gallery-main-shot {{
  position: relative;
  display: block;
  width: 100%;
  padding: 0;
  border: 1px solid var(--border);
  border-radius: 4px;
  overflow: hidden;
  background: #121519;
  height: 230px;
}}
.gallery-main-shot img {{
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}}
.shot-pill {{
  position: absolute;
  right: 8px;
  bottom: 8px;
  padding: 3px 8px;
  border-radius: 4px;
  background: rgba(18, 21, 25, 0.86);
  color: #E5E7EB;
  border: 1px solid rgba(255, 255, 255, 0.16);
  font-size: 11px;
}}
.gallery-thumbs {{
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 8px;
}}
.gallery-thumb-btn {{
  padding: 0;
  border: 1px solid var(--border);
  border-radius: 4px;
  background: #FFFFFF;
  height: 62px;
  overflow: hidden;
  display: flex;
  align-items: center;
  justify-content: center;
}}
.gallery-thumb-btn:hover, .gallery-main-shot:hover {{
  border-color: var(--ink);
}}
.gallery-thumb-btn img {{
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}}
.gallery-meta {{
  margin: 0;
  display: grid;
  grid-template-columns: 1fr;
  gap: 6px;
  padding: 10px 12px;
  background: var(--surface-subtle);
  border: 1px solid var(--border);
  border-radius: 4px;
}}
.gallery-meta > div {{
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  gap: 12px;
  font-size: 12.5px;
}}
.gallery-meta dt {{
  color: var(--ink-muted);
  flex-shrink: 0;
}}
.gallery-meta dd {{
  margin: 0;
  color: var(--ink);
  font-weight: 600;
  text-align: right;
  overflow-wrap: anywhere;
}}
.gallery-dl-row {{
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: auto;
}}

/* Section 01: CAD Inspection Workbench */
.workbench {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 6px;
  overflow: hidden;
}}
.wb-tabs {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 10px 14px;
  background: var(--surface-alt);
  border-bottom: 1px solid var(--border);
  flex-wrap: wrap;
}}
.tab-group {{
  display: flex;
  align-items: center;
  gap: 6px;
  overflow-x: auto;
  max-width: 100%;
}}
.wb-tab {{
  height: 32px;
  padding: 0 12px;
  border-radius: 4px;
  border: 1px solid transparent;
  background: transparent;
  color: var(--ink-muted);
  font-size: 13px;
  font-weight: 600;
  min-width: 0;
  flex-shrink: 0;
  white-space: nowrap;
}}
.wb-tab:hover {{ color: var(--ink); background: rgba(255,255,255,0.6); }}
.wb-tab.active {{
  background: var(--surface);
  color: var(--ink);
  border-color: var(--border-strong);
}}
.wb-panel {{ display: none; }}
.wb-panel.active {{ display: block; }}

.cad-toolbar {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 10px 14px;
  background: #181C22;
  border-bottom: 1px solid #262C35;
  flex-wrap: wrap;
}}
.layer-pills {{
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}}
.layer-btn {{
  height: 28px;
  padding: 0 10px;
  border-radius: 4px;
  border: 1px solid #303742;
  background: #20262E;
  color: #D4D8DF;
  font-size: 12px;
  font-family: var(--mono);
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  flex-shrink: 0;
  white-space: nowrap;
}}
.layer-btn.active {{
  border-color: #6B7280;
  background: #2A323D;
  color: #FFFFFF;
}}
.layer-btn:not(.active) {{ opacity: 0.48; }}
.swatch {{
  width: 8px;
  height: 8px;
  border-radius: 2px;
  display: inline-block;
}}
.cad-controls {{
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}}
.zoom-group {{
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
  white-space: nowrap;
}}
.ref-search {{
  height: 28px;
  width: 140px;
  min-width: 100px;
  flex: 1 1 120px;
  padding: 0 9px;
  border-radius: 4px;
  border: 1px solid #343B46;
  background: #101317;
  color: #F3F4F6;
  font-family: var(--mono);
  font-size: 12px;
}}
.zoom-btn {{
  height: 28px;
  min-width: 30px;
  padding: 0 8px;
  border-radius: 4px;
  border: 1px solid #343B46;
  background: #20262E;
  color: #E5E7EB;
  font-family: var(--mono);
  font-size: 12px;
  white-space: nowrap;
  flex-shrink: 0;
}}
.zoom-btn:hover {{ background: #2D3540; }}
.zoom-readout {{
  font-family: var(--mono);
  font-size: 12px;
  color: #B4BAC4;
  min-width: 44px;
  text-align: center;
}}

.cad-stage {{
  position: relative;
  height: 520px;
  background: var(--stage);
  overflow: hidden;
  cursor: grab;
  user-select: none;
}}
.cad-stage:active {{ cursor: grabbing; }}
.cad-transform {{
  width: 100%;
  height: 100%;
  transform-origin: center center;
  transition: transform 0.06s linear;
}}
.pcb-comp {{ cursor: pointer; }}
.pcb-comp:hover .comp-box, .pcb-comp.selected .comp-box {{
  stroke: #34D399 !important;
  stroke-width: 8 !important;
  fill: rgba(52, 211, 153, 0.16) !important;
}}
.cad-statusbar {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 9px 14px;
  background: #181C22;
  border-top: 1px solid #262C35;
  color: #D4D8DF;
  font-family: var(--mono);
  font-size: 12px;
  flex-wrap: wrap;
}}
.inspector-kv {{
  display: flex;
  gap: 16px;
  flex-wrap: wrap;
}}
.inspector-kv span b {{ color: #FFFFFF; font-weight: 600; }}

/* Screenshots Grid */
.shots-grid {{
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(240px, 1fr));
  gap: 14px;
  padding: 16px;
  background: var(--surface-subtle);
}}
.shot-card {{
  text-align: left;
  padding: 0;
  border: 1px solid var(--border);
  border-radius: 6px;
  background: var(--surface);
  overflow: hidden;
  transition: border-color 0.15s;
}}
.shot-card:hover {{ border-color: var(--ink); }}
.shot-thumb {{
  height: 165px;
  background: #121519;
  display: flex;
  align-items: center;
  justify-content: center;
  overflow: hidden;
}}
.shot-thumb img {{
  width: 100%;
  height: 100%;
  object-fit: cover;
}}
.shot-meta {{
  padding: 9px 11px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  border-top: 1px solid var(--border);
}}
.shot-title {{
  font-size: 12.5px;
  font-weight: 600;
  color: var(--ink);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}}
.shot-size {{ font-size: 12px; color: var(--ink-muted); flex-shrink: 0; }}
.empty-bench {{
  padding: 36px 20px;
  text-align: center;
  color: var(--ink-muted);
}}

/* iBOM Frame & Stackup */
.ibom-bar {{
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 8px 14px;
  background: var(--surface-subtle);
  border-bottom: 1px solid var(--border);
  font-size: 12.5px;
  color: var(--ink-muted);
}}
.ibom-frame {{
  width: 100%;
  height: 560px;
  border: none;
  background: #FFFFFF;
  display: block;
}}
.stackup-wrap {{
  padding: 20px;
  background: var(--surface);
  overflow-x: auto;
}}

/* Section 02: 3-Column Evidence Ledger */
.evidence-grid {{
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 16px;
}}
.panel {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 6px;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}}
.panel-head {{
  padding: 11px 14px;
  background: var(--surface-alt);
  border-bottom: 1px solid var(--border);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}}
.panel-head h3 {{
  margin: 0;
  font-size: 14px;
  font-weight: 700;
  color: var(--ink);
}}
.panel-body {{
  padding: 14px;
  flex: 1;
}}

.delta-table {{
  width: 100%;
  border-collapse: collapse;
}}
.delta-table th, .delta-table td {{
  padding: 7px 6px;
  border-bottom: 1px solid var(--border);
  font-size: 12.5px;
  text-align: left;
}}
.delta-table tr:last-child td {{ border-bottom: none; }}
.delta-before {{ color: var(--crimson); font-family: var(--mono); font-variant-numeric: tabular-nums; }}
.delta-after {{ color: var(--accent); font-family: var(--mono); font-weight: 700; font-variant-numeric: tabular-nums; }}

pre.code-box {{
  margin: 0;
  padding: 12px;
  background: #16181D;
  color: #E5E7EB;
  border-radius: 4px;
  font-family: var(--mono);
  font-size: 12px;
  line-height: 1.5;
  overflow-x: auto;
  max-height: 290px;
}}
.diff-add {{ color: #4ADE80; }}
.diff-del {{ color: #F87171; }}
.diff-meta {{ color: #9CA3AF; }}

/* Section 03: 6-Phase Pipeline & Guardrails */
.phase-rail {{
  display: grid;
  grid-template-columns: repeat(6, minmax(0, 1fr));
  gap: 10px;
  margin-bottom: 16px;
}}
.phase-card {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 12px;
}}
.phase-num {{
  font-family: var(--mono);
  font-size: 12px;
  color: var(--copper);
  font-weight: 700;
  margin-bottom: 4px;
}}
.phase-title {{
  font-size: 13.5px;
  font-weight: 700;
  color: var(--ink);
  margin-bottom: 6px;
}}
.phase-cmd {{
  font-family: var(--mono);
  font-size: 12px;
  color: var(--accent);
  background: var(--accent-tint);
  border: 1px solid var(--accent-line);
  border-radius: 4px;
  padding: 2px 6px;
  display: inline-block;
  margin-bottom: 6px;
}}
.phase-desc {{
  margin: 0;
  font-size: 12.5px;
  color: var(--ink-muted);
}}
.rule-banner {{
  background: var(--copper-tint);
  border: 1px solid var(--copper-line);
  border-radius: 6px;
  padding: 12px 16px;
  color: var(--ink);
  font-size: 13px;
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 16px;
  flex-wrap: wrap;
}}

/* Section 04: Fab Deliverables & Video Slot (7:5) */
.deliv-grid {{
  display: grid;
  grid-template-columns: minmax(0, 7fr) minmax(0, 5fr);
  gap: 20px;
}}
.data-table-wrap {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 6px;
  overflow-x: auto;
}}
.data-table {{
  width: 100%;
  border-collapse: collapse;
}}
.data-table th, .data-table td {{
  padding: 10px 12px;
  border-bottom: 1px solid var(--border);
  font-size: 13px;
  text-align: left;
  white-space: nowrap;
}}
.data-table thead th {{
  background: var(--surface-alt);
  color: var(--ink);
  font-weight: 700;
  font-size: 12.5px;
}}
.data-table tbody tr:last-child td {{ border-bottom: none; }}
.strong-cell {{ color: var(--ink); font-weight: 600; }}
.muted-cell {{ color: var(--ink-muted); }}
.cell-pass {{ color: var(--accent); font-weight: 700; }}
.cell-fail {{ color: var(--crimson); font-weight: 700; }}
.dl-link {{
  display: inline-flex;
  align-items: center;
  height: 26px;
  padding: 0 10px;
  border-radius: 4px;
  border: 1px solid var(--border-strong);
  background: var(--surface);
  color: var(--ink);
  font-size: 12px;
  font-weight: 600;
}}
.dl-link:hover {{ background: var(--accent); color: #FFFFFF; border-color: var(--accent); }}

.video-slot, .video-frame {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 6px;
  overflow: hidden;
  display: flex;
  flex-direction: column;
  height: 100%;
}}
.video-slot img {{
  width: 100%;
  height: 240px;
  object-fit: cover;
  background: #121519;
  display: block;
}}
.video-caption {{
  padding: 14px;
  border-top: 1px solid var(--border);
  background: var(--surface);
  flex: 1;
}}
.empty-video .video-caption {{ border-top: none; padding: 28px 18px; }}
.cap-title {{ font-size: 14px; font-weight: 700; color: var(--ink); margin-bottom: 4px; }}
.cap-sub {{ font-size: 12.5px; color: var(--ink-muted); }}

/* Lightbox Modal */
.lightbox {{
  position: fixed;
  inset: 0;
  z-index: 90;
  background: rgba(16, 18, 22, 0.88);
  display: none;
  align-items: center;
  justify-content: center;
  padding: 24px;
}}
.lightbox.open {{ display: flex; }}
.lb-card {{
  max-width: 1120px;
  width: 100%;
  background: var(--surface);
  border: 1px solid var(--border-strong);
  border-radius: 6px;
  overflow: hidden;
}}
.lb-bar {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 10px 14px;
  background: var(--surface-alt);
  border-bottom: 1px solid var(--border);
  color: var(--ink);
  font-weight: 600;
}}
.lb-close {{
  height: 28px;
  padding: 0 10px;
  border-radius: 4px;
  border: 1px solid var(--border-strong);
  background: var(--surface);
  color: var(--ink);
  font-size: 12px;
  font-weight: 600;
}}
.lb-img-wrap {{
  background: #121519;
  max-height: 78vh;
  display: flex;
  align-items: center;
  justify-content: center;
  overflow: auto;
}}
.lb-img-wrap img {{
  max-width: 100%;
  max-height: 78vh;
  object-fit: contain;
}}

/* Colophon Footer */
.footer {{
  padding: 26px 0 40px;
  border-top: 1px solid var(--border);
  font-size: 12.5px;
  color: var(--ink-muted);
}}
.footer-inner {{
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 16px;
  flex-wrap: wrap;
}}

@media (max-width: 1024px) {{
  .hero-grid, .evidence-grid, .deliv-grid, .gallery-grid {{
    grid-template-columns: 1fr;
  }}
  .phase-rail {{
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }}
}}
@media (max-width: 640px) {{
  .container {{ padding: 0 14px; }}
  .nav-links {{ display: none; }}
  .phase-rail {{ grid-template-columns: 1fr; }}
  .cad-stage {{ height: 340px; }}
  .hero {{ padding: 26px 0 30px; }}
  .section {{ padding: 28px 0; }}
  .tab-group {{
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    width: 100%;
    overflow: visible;
  }}
  .wb-tab {{
    width: 100%;
    text-align: center;
    padding: 0 8px;
    font-size: 12.5px;
  }}
  .spec-table th, .spec-table td {{
    padding: 7px 10px;
    font-size: 12.5px;
  }}
  .spec-table th {{ width: 34%; }}
}}
</style>
</head>
<body>

<header class="topbar">
  <div class="container topbar-inner">
    <a href="#top" class="brand">
      <span class="brand-mark">EDA</span>
      <span class="brand-name">agent-eda-flow</span>
      <span class="ver-chip">v{html.escape(__version__)}</span>
    </a>
    <nav class="nav-links" aria-label="Primary Navigation">
      <a href="#workbench" data-zh="实板检验台" data-en="Workbench">实板检验台</a>
      {gallery_nav_link}
      <a href="#evidence" data-zh="零DRC与交接" data-en="DRC &amp; Handoff">零DRC与交接</a>
      <a href="#workflow" data-zh="六阶段链路" data-en="6-Phase Flow">六阶段链路</a>
      <a href="#deliverables" data-zh="制板交付" data-en="Deliverables">制板交付</a>
      <a href="#benchmark" data-zh="多模型评测" data-en="Benchmarks">多模型评测</a>
    </nav>
    <div class="top-actions">
      <button type="button" id="lang-toggle" class="btn-lang">EN</button>
      <a href="{repo_esc}" target="_blank" rel="noopener noreferrer" class="btn-gh">GitHub</a>
    </div>
  </div>
</header>

<main id="top">

<section class="hero">
  <div class="container hero-grid">
    <div>
      <div class="hero-kicker mono">EASYEDA PRO V4.1.126 · 50 CLI / 53 MCP · NO NATIVE AUTO-ROUTE</div>
      <h1 class="hero-title" data-zh="{hero_subtitle_zh}" data-en="{hero_subtitle_en}">{hero_subtitle_zh}</h1>
      <p class="hero-lead" data-zh="{hero_lead_zh}" data-en="{hero_lead_en}">{hero_lead_zh}</p>
      <div class="hero-cta">
        <a href="#workbench" class="btn-primary" data-zh="打开 {layer_count} 层 PCB 检验台" data-en="Inspect {layer_count}-Layer PCB">打开 {layer_count} 层 PCB 检验台</a>
        <a href="#deliverables" class="btn-secondary" data-zh="下载 Gerber / BOM / 固件头" data-en="Download Gerber / BOM / C11">下载 Gerber / BOM / 固件头</a>
      </div>
      <div class="cli-strip">
        <code class="cli-code" id="quickstart-cmd">uv run agent-eda client-verify --path ./board --pcb-drc --export-fab ./fab</code>
        <button type="button" class="copy-btn" data-copy-target="quickstart-cmd" data-zh="复制" data-en="Copy">复制</button>
      </div>
    </div>

    <aside class="spec-plate" aria-label="Hardware Specification Plate">
      <div class="spec-plate-head">
        <span data-zh="工程硬件规格铭牌" data-en="HARDWARE SPECIFICATION PLATE">工程硬件规格铭牌</span>
        <span class="status-tag">Fabrication · {status}</span>
      </div>
      <table class="spec-table">
        <tr><th data-zh="板卡标识" data-en="Board Target">板卡标识</th><td class="mono">{btitle_esc} (v{html.escape(art_ver)})</td></tr>
        <tr><th data-zh="生成工具" data-en="Generator">生成工具</th><td class="mono">agent-eda-flow</td></tr>
        <tr><th data-zh="主控芯片" data-en="MCU">主控芯片</th><td class="mono">{mcu_esc}</td></tr>
        <tr><th data-zh="叠层与尺寸" data-en="Stackup &amp; Size">叠层与尺寸</th><td class="mono">{layer_count}L · {bw_mm:.1f} × {bh_mm:.1f} mm ({bw_mil:.0f} × {bh_mil:.0f} mil)</td></tr>
        <tr><th data-zh="电路规模" data-en="Netlist Scale">电路规模</th><td class="mono">{comp_count} parts · {net_count} nets · {track_count} tracks · {via_count} vias</td></tr>
        <tr><th data-zh="客户端 DRC" data-en="Native DRC">客户端 DRC</th><td class="mono">UNMEASURED</td></tr>
        <tr><th data-zh="制造文件" data-en="Fabrication">制造文件</th><td class="mono">{status}</td></tr>
        <tr><th data-zh="工作区归档" data-en="Workspace">工作区归档</th><td class="mono">{ws_esc}{(' · ' + ws_uuid_short) if ws_uuid_short else ''}</td></tr>
      </table>
    </aside>
  </div>
</section>

<section id="workbench" class="section">
  <div class="container">
    <div class="sec-head">
      <div>
        <h2 class="sec-title"><span class="sec-index">01</span><span data-zh="交互式实板检验台" data-en="Interactive Inspection Workbench">交互式实板检验台</span></h2>
      </div>
      <p class="sec-sub" data-zh="直接解析工程 .eprj3 容器与客户端导出图，支持逐层开关、滚轮缩放与位号检索" data-en="Parsed directly from .eprj3 geometry and native EasyEDA Pro exports with layer toggles and ref search">直接解析工程 .eprj3 容器与客户端导出图，支持逐层开关、滚轮缩放与位号检索</p>
    </div>

    <div class="workbench">
      <div class="wb-tabs">
        <div class="tab-group" role="tablist">
          <button type="button" class="wb-tab active" data-tab="pcb" role="tab" aria-selected="true" data-zh="{layer_count} 层矢量 PCB" data-en="{layer_count}-Layer Vector PCB">{layer_count} 层矢量 PCB</button>
          <button type="button" class="wb-tab" data-tab="shots" role="tab" aria-selected="false" data-zh="嘉立创真机截图" data-en="Client Screenshots">嘉立创真机截图</button>
          <button type="button" class="wb-tab" data-tab="ibom" role="tab" aria-selected="false" data-zh="交互装配表 iBOM" data-en="Interactive iBOM">交互装配表 iBOM</button>
          <button type="button" class="wb-tab" data-tab="stackup" role="tab" aria-selected="false" data-zh="{layer_count} 层叠层剖面" data-en="{layer_count}L Stackup &amp; Z0">{layer_count} 层叠层剖面</button>
        </div>
        <span id="wb-hint" class="mono" style="font-size:12px;color:var(--ink-muted);" data-zh="点击任意器件框读取真实焊盘与封装" data-en="Click any component outline to inspect pads &amp; LCSC">点击任意器件框读取真实焊盘与封装</span>
      </div>

      <!-- Tab 1: Interactive 4-Layer PCB -->
      <div class="wb-panel active" id="panel-pcb">
        <div class="cad-toolbar">
          <div class="layer-pills">
            {layer_pills_html}
            <button type="button" class="layer-btn active" data-layer-toggle="pads"><span class="swatch" style="background:#E0B45A"></span>Pads</button>
            <button type="button" class="layer-btn active" data-layer-toggle="vias"><span class="swatch" style="background:#C8D0D8"></span>Vias</button>
            <button type="button" class="layer-btn active" data-layer-toggle="silk"><span class="swatch" style="background:#F3F4F6"></span>Silk</button>
            <button type="button" class="layer-btn active" data-layer-toggle="slots"><span class="swatch" style="background:#E0A94F"></span>Slots</button>
          </div>
          <div class="cad-controls">
            <input type="text" id="ref-search-input" class="ref-search" placeholder="位号 U3 / CN1..." aria-label="Search component designator">
            <button type="button" id="ref-search-btn" class="zoom-btn" data-zh="定位" data-en="Find">定位</button>
            <div class="zoom-group">
              <button type="button" id="zoom-out" class="zoom-btn">-</button>
              <span id="zoom-readout" class="zoom-readout">1.0x</span>
              <button type="button" id="zoom-in" class="zoom-btn">+</button>
              <button type="button" id="zoom-reset" class="zoom-btn" data-zh="复位" data-en="Reset">复位</button>
            </div>
          </div>
        </div>
        <div class="cad-stage" id="cad-stage">
          <div class="cad-transform" id="cad-transform">
            {svg_markup}
          </div>
        </div>
        <div class="cad-statusbar">
          <div class="inspector-kv" id="comp-readout">
            <span><span data-zh="选中器件" data-en="Selected">选中器件</span>: <b id="ins-ref">—</b></span>
            <span><span data-zh="型号/参数" data-en="Value">型号/参数</span>: <b id="ins-val">—</b></span>
            <span><span data-zh="封装" data-en="Footprint">封装</span>: <b id="ins-fp">—</b></span>
            <span><span data-zh="立创编码" data-en="LCSC">立创编码</span>: <b id="ins-lcsc">—</b></span>
            <span><span data-zh="坐标(mil)" data-en="Coord">坐标(mil)</span>: <b id="ins-xy">—</b></span>
            <span><span data-zh="焊盘" data-en="Pads">焊盘</span>: <b id="ins-pins">—</b></span>
          </div>
          <span style="color:#8F98A6;" data-zh="滚轮缩放 · 拖拽平移" data-en="Scroll to zoom · Drag to pan">滚轮缩放 · 拖拽平移</span>
        </div>
      </div>

      <!-- Tab 2: EasyEDA Pro Native Screenshots -->
      <div class="wb-panel" id="panel-shots">
        <div class="shots-grid">
          {shots_cards_html}
        </div>
      </div>

      <!-- Tab 3: Interactive BOM -->
      <div class="wb-panel" id="panel-ibom">
        <div class="ibom-bar">
          <span data-zh="离线单页 HTML 装配核对视图（./assets/ibom.html，零外部网络请求）" data-en="Self-contained offline interactive BOM viewer (./assets/ibom.html)">离线单页 HTML 装配核对视图（./assets/ibom.html，零外部网络请求）</span>
          <a href="assets/ibom.html" target="_blank" rel="noopener noreferrer" class="dl-link" data-zh="独立页打开" data-en="Open Fullscreen">独立页打开</a>
        </div>
        <iframe class="ibom-frame" data-src="assets/ibom.html" title="Interactive BOM"></iframe>
      </div>

      <!-- Tab 4: Stackup Diagram -->
      <div class="wb-panel" id="panel-stackup">
        <div class="stackup-wrap">
          {stackup_svg_html}
        </div>
      </div>
    </div>
  </div>
</section>

{gallery_section_html}
<section id="evidence" class="section">
  <div class="container">
    <div class="sec-head">
      <div>
        <h2 class="sec-title"><span class="sec-index">{ev_idx}</span><span data-zh="检查记录" data-en="Verification">检查记录</span></h2>
      </div>
      <p class="sec-sub" data-zh="本页不提供投板授权" data-en="Release authorization is unavailable">本页不提供投板授权</p>
    </div>

    <div class="evidence-grid">
      <div class="panel">
        <div class="panel-head">
          <h3 data-zh="工程检查范围" data-en="Verification scope">工程检查范围</h3>
          <span class="mono" style="font-size:12px;color:var(--accent);">Offline</span>
        </div>
        <div class="panel-body">
          <table class="delta-table">
            <thead>
              <tr>
                <th data-zh="检查项" data-en="Check">检查项</th>
                <th data-zh="范围/修复前" data-en="Scope / Before">范围/修复前</th>
                <th data-zh="验证结果" data-en="Verified">验证结果</th>
              </tr>
            </thead>
            <tbody>
              {drc_rows_html}
            </tbody>
          </table>
        </div>
      </div>

      <div class="panel">
        <div class="panel-head">
          <h3 data-zh="报告范围" data-en="Report scope">报告范围</h3>
        </div>
        <div class="panel-body">
          <pre class="code-box">Fabrication · {status}
{signoff_meta["reason"]}
Release eligible · false</pre>
        </div>
      </div>

      <div class="panel">
        <div class="panel-head">
          <h3 data-zh="C11 固件交接头文件" data-en="C11 Firmware Handoff">C11 固件交接头文件</h3>
          <a href="assets/board_pins.h" download="board_pins.h" class="dl-link" data-zh="下载 .h" data-en="Download .h">下载 .h</a>
        </div>
        <div class="panel-body">
          <pre class="code-box">{html.escape(pins_preview)}</pre>
        </div>
      </div>
    </div>
  </div>
</section>

<section id="workflow" class="section">
  <div class="container">
    <div class="sec-head">
      <div>
        <h2 class="sec-title"><span class="sec-index">{wf_idx}</span><span data-zh="6 阶段 Agent 自主画板链路" data-en="6-Phase Agent Autonomous Pipeline">6 阶段 Agent 自主画板链路</span></h2>
      </div>
      <p class="sec-sub" data-zh="严格先查工程进度再按阶段推进，禁止客户端自动布局/自动布线" data-en="Progress-first phased execution; native client auto-place/auto-route strictly blocked">严格先查工程进度再按阶段推进，禁止客户端自动布局/自动布线</p>
    </div>

    <div class="phase-rail">
      <div class="phase-card">
        <div class="phase-num">PHASE 0</div>
        <div class="phase-title" data-zh="查进度与真实引脚" data-en="Roadmap &amp; Pins">查进度与真实引脚</div>
        <span class="phase-cmd">roadmap / lcsc-pins</span>
        <p class="phase-desc" data-zh="判断空白/已有原理图/半成品，并查询真实封装物理脚位。" data-en="Detect project progress and query authoritative LCSC physical pinouts."></p>
      </div>
      <div class="phase-card">
        <div class="phase-num">PHASE 1</div>
        <div class="phase-title" data-zh="结构化多页原理图" data-en="Multi-Sheet SCH">结构化多页原理图</div>
        <span class="phase-cmd">sch-build / pinmux</span>
        <p class="phase-desc" data-zh="生成棋盘分区原理图与布局面板，过 PinMux 与 ERC/LINT 门禁。" data-en="Compile Bento-grid sheets with PinMux AF checks and spec provenance."></p>
      </div>
      <div class="phase-card">
        <div class="phase-num">PHASE 2</div>
        <div class="phase-title" data-zh="规则驱动布局" data-en="Rule Layout">规则驱动布局</div>
        <span class="phase-cmd">pcb-place</span>
        <p class="phase-desc" data-zh="按热回路、晶振护城河、继电器隔离槽与 VCAP 距离锚定器件。" data-en="Enforce power loops, crystal moats, HV creepage slots, and VCAP proximity."></p>
      </div>
      <div class="phase-card">
        <div class="phase-num">PHASE 3</div>
        <div class="phase-title" data-zh="45° 规则布线" data-en="45° Routing">45° 规则布线</div>
        <span class="phase-cmd">pcb-route</span>
        <p class="phase-desc" data-zh="1oz 净空与孔距硬对齐，内层仅作参考地与电源岛，零短路收敛。" data-en="Exact 1oz clearance &amp; hole-gap routing with clean L2/L3 reference planes."></p>
      </div>
      <div class="phase-card">
        <div class="phase-num">PHASE 4</div>
        <div class="phase-title" data-zh="装配丝印求解" data-en="Silkscreen">装配丝印求解</div>
        <span class="phase-cmd">pcb-silk</span>
        <p class="phase-desc" data-zh="正立避让焊盘、铣槽与过孔，输出零压盘可读装配丝印。" data-en="Orient upright legible designators clear of pads, vias, and cutouts."></p>
      </div>
      <div class="phase-card">
        <div class="phase-num">PHASE 5</div>
        <div class="phase-title" data-zh="缝地、真机DRC与发布" data-en="Verify &amp; Publish">缝地、真机DRC与发布</div>
        <span class="phase-cmd">client-verify / publish</span>
        <p class="phase-desc" data-zh="铺铜重算、客户端零DRC、四源光绘签核并发布工作区开窗。" data-en="Rebuild pours, run native DRC, 4-source Gerber sign-off &amp; workspace publish."></p>
      </div>
    </div>

    <div class="rule-banner">
      <div>
        <strong data-zh="工程纪律约束：" data-en="Architectural Guardrails: ">工程纪律约束：</strong>
        <span data-zh="代码层永久禁用 EasyEDA Pro 自带 autoRouting（--engine client）；tapeout-signoff 默认开启 strict_freshness=True，杜绝拿旧产物冒充通过。" data-en="Native autoRouting (--engine client) is blocked in code; tapeout-signoff enforces strict_freshness=True by default to reject stale artifacts.">代码层永久禁用 EasyEDA Pro 自带 autoRouting（--engine client）；tapeout-signoff 默认开启 strict_freshness=True，杜绝拿旧产物冒充通过。</span>
      </div>
      <span class="mono" style="font-size:12px;">spec_sha256: {sha_short}</span>
    </div>
  </div>
</section>

<section id="deliverables" class="section">
  <div class="container">
    <div class="sec-head">
      <div>
        <h2 class="sec-title"><span class="sec-index">{deliv_idx}</span><span data-zh="可打样制板交付包与演示槽位" data-en="Fabrication Package &amp; Video Slot">可打样制板交付包与演示槽位</span></h2>
      </div>
      <p class="sec-sub" data-zh="以下全部文件与校验摘要均随本静态页打包发布，可直接下载核验或投板" data-en="All production files and SHA-256 digests are bundled directly under ./assets/ for verification">以下全部文件与校验摘要均随本静态页打包发布，可直接下载核验或投板</p>
    </div>

    <div class="deliv-grid">
      <div class="data-table-wrap">
        <table class="data-table">
          <thead>
            <tr>
              <th data-zh="文件名" data-en="Artifact">文件名</th>
              <th data-zh="用途说明" data-en="Purpose">用途说明</th>
              <th data-zh="大小" data-en="Size">大小</th>
              <th>SHA-256</th>
              <th data-zh="操作" data-en="Action">操作</th>
            </tr>
          </thead>
          <tbody>
            {"".join(dl_rows_html)}
          </tbody>
        </table>
      </div>

      <div>
        {video_block}
      </div>
    </div>
  </div>
</section>

<section id="benchmark" class="section">
  <div class="container">
    <div class="sec-head">
      <div>
        <h2 class="sec-title"><span class="sec-index">{bench_idx}</span><span data-zh="多模型 MCP 兼容评测台账" data-en="Cross-Model MCP Compatibility Matrix">多模型 MCP 兼容评测台账</span></h2>
      </div>
      <p class="sec-sub" data-zh="仅登记 evals/results/ 下已落盘的真实测试结果；未跑云端 API 如实标注待实测" data-en="Populated strictly from saved evals/results/*.json reports; unrun cloud APIs remain Pending">仅登记 evals/results/ 下已落盘的真实测试结果；未跑云端 API 如实标注待实测</p>
    </div>

    <div class="data-table-wrap" style="margin-bottom:14px;">
      <table class="data-table">
        <thead>
          <tr>
            <th data-zh="厂商 / 契约" data-en="Vendor">厂商 / 契约</th>
            <th data-zh="模型" data-en="Model">模型</th>
            <th data-zh="版本" data-en="Ver">版本</th>
            <th>T1</th><th>T2</th><th>T3</th><th>T4</th><th>T5</th><th>T6</th>
            <th data-zh="状态" data-en="Status">状态</th>
          </tr>
        </thead>
        <tbody>
          {"".join(eval_rows_html)}
        </tbody>
      </table>
    </div>

    <div class="cli-strip">
      <code class="cli-code" id="bench-cmd">uv run python evals/multi_model_bench.py --vendor-preset deepseek --model deepseek-v4-pro --save --markdown-row</code>
      <button type="button" class="copy-btn" data-copy-target="bench-cmd" data-zh="复制评测命令" data-en="Copy Eval Cmd">复制评测命令</button>
    </div>
  </div>
</section>

</main>

<div id="lightbox" class="lightbox" aria-hidden="true" role="dialog" aria-modal="true">
  <div class="lb-card">
    <div class="lb-bar">
      <span id="lb-caption">—</span>
      <button type="button" id="lb-close" class="lb-close" data-zh="关闭 (Esc)" data-en="Close (Esc)">关闭 (Esc)</button>
    </div>
    <div class="lb-img-wrap">
      <img id="lb-img" src="" alt="">
    </div>
  </div>
</div>

<footer class="footer">
  <div class="container footer-inner">
    <span>agent-eda-flow v{html.escape(__version__)} · MIT License · spec_sha256 {sha_short}</span>
    <a href="{repo_esc}" target="_blank" rel="noopener noreferrer" class="mono">github.com/linxi27667/agent-eda-flow</a>
  </div>
</footer>

<script>
(function () {{
  'use strict';
  let currentLang = 'zh';

  function applyLang(lang) {{
    currentLang = lang;
    document.documentElement.lang = lang === 'zh' ? 'zh-CN' : 'en';
    const langBtn = document.getElementById('lang-toggle');
    if (langBtn) langBtn.textContent = lang === 'zh' ? 'EN' : '中文';
    document.querySelectorAll('[data-zh][data-en]').forEach((el) => {{
      const val = el.getAttribute(lang === 'zh' ? 'data-zh' : 'data-en');
      if (val !== null) el.textContent = val;
    }});
    const srch = document.getElementById('ref-search-input');
    if (srch) srch.placeholder = lang === 'zh' ? '位号 U3 / CN1...' : 'Ref U3 / CN1...';
  }}

  const langToggle = document.getElementById('lang-toggle');
  if (langToggle) {{
    langToggle.addEventListener('click', () => applyLang(currentLang === 'zh' ? 'en' : 'zh'));
  }}
  applyLang('zh');

  // Workbench Tabs
  const tabs = document.querySelectorAll('.wb-tab');
  const panels = document.querySelectorAll('.wb-panel');
  const wbHint = document.getElementById('wb-hint');
  const tabHints = {{
    pcb: ['点击任意器件框读取真实焊盘与封装', 'Click any component outline to inspect pads & LCSC'],
    shots: ['点击缩略图打开嘉立创 V4.1.126 高清大图', 'Click any thumbnail to inspect native client PNG'],
    ibom: ['离线 HTML 装配定位表，支持按位号高亮排查', 'Self-contained offline iBOM viewer'],
    stackup: ['{stackup_hint_zh}', '{stackup_hint_en}'],
  }};
  tabs.forEach((btn) => {{
    btn.addEventListener('click', () => {{
      const target = btn.getAttribute('data-tab');
      tabs.forEach((t) => {{
        const active = t === btn;
        t.classList.toggle('active', active);
        t.setAttribute('aria-selected', active ? 'true' : 'false');
      }});
      if (wbHint && target && tabHints[target]) {{
        wbHint.setAttribute('data-zh', tabHints[target][0]);
        wbHint.setAttribute('data-en', tabHints[target][1]);
        wbHint.textContent = tabHints[target][currentLang === 'zh' ? 0 : 1];
      }}
      panels.forEach((p) => {{
        const active = p.id === 'panel-' + target;
        p.classList.toggle('active', active);
        if (active && target === 'ibom') {{
          const ifr = p.querySelector('iframe[data-src]');
          if (ifr && !ifr.getAttribute('src')) {{
            ifr.setAttribute('src', ifr.getAttribute('data-src'));
          }}
        }}
      }});
    }});
  }});

  // Copy Buttons
  document.querySelectorAll('.copy-btn').forEach((btn) => {{
    btn.addEventListener('click', async () => {{
      const tid = btn.getAttribute('data-copy-target');
      const target = tid ? document.getElementById(tid) : null;
      if (!target) return;
      try {{
        await navigator.clipboard.writeText(target.textContent || '');
        const old = btn.textContent;
        btn.textContent = currentLang === 'zh' ? '已复制' : 'Copied';
        setTimeout(() => {{ btn.textContent = old; }}, 1400);
      }} catch (e) {{ /* clipboard unavailable */ }}
    }});
  }});

  // Layer Visibility Toggles
  document.querySelectorAll('[data-layer-toggle]').forEach((btn) => {{
    btn.addEventListener('click', () => {{
      const layer = btn.getAttribute('data-layer-toggle');
      const nowActive = !btn.classList.contains('active');
      btn.classList.toggle('active', nowActive);
      const grp = document.querySelector(`#pcb-svg g[data-layer="${{layer}}"]`);
      if (grp) grp.style.display = nowActive ? '' : 'none';
    }});
  }});

  // CAD Pan & Zoom
  const stage = document.getElementById('cad-stage');
  const tfEl = document.getElementById('cad-transform');
  const zoomReadout = document.getElementById('zoom-readout');
  let scale = 1.0, panX = 0, panY = 0, dragging = false, startX = 0, startY = 0;

  function renderTransform() {{
    if (tfEl) tfEl.style.transform = `translate(${{panX.toFixed(1)}}px, ${{panY.toFixed(1)}}px) scale(${{scale.toFixed(2)}})`;
    if (zoomReadout) zoomReadout.textContent = scale.toFixed(1) + 'x';
  }}

  function setScale(next) {{
    scale = Math.max(0.8, Math.min(5.0, next));
    if (Math.abs(scale - 1.0) < 0.05 && panX === 0 && panY === 0) scale = 1.0;
    renderTransform();
  }}

  const zIn = document.getElementById('zoom-in');
  const zOut = document.getElementById('zoom-out');
  const zRst = document.getElementById('zoom-reset');
  if (zIn) zIn.addEventListener('click', () => setScale(scale + 0.5));
  if (zOut) zOut.addEventListener('click', () => setScale(scale - 0.5));
  if (zRst) zRst.addEventListener('click', () => {{ scale = 1.0; panX = 0; panY = 0; renderTransform(); }});

  if (stage) {{
    stage.addEventListener('wheel', (ev) => {{
      ev.preventDefault();
      const delta = ev.deltaY < 0 ? 0.25 : -0.25;
      setScale(scale + delta);
    }}, {{ passive: false }});

    stage.addEventListener('mousedown', (ev) => {{
      if (ev.button !== 0) return;
      dragging = true;
      startX = ev.clientX - panX;
      startY = ev.clientY - panY;
    }});
    window.addEventListener('mousemove', (ev) => {{
      if (!dragging) return;
      panX = ev.clientX - startX;
      panY = ev.clientY - startY;
      renderTransform();
    }});
    window.addEventListener('mouseup', () => {{ dragging = false; }});
  }}

  // Component Telemetry Inspector
  function selectComp(g) {{
    document.querySelectorAll('.pcb-comp.selected').forEach((n) => n.classList.remove('selected'));
    if (!g) return;
    g.classList.add('selected');
    document.getElementById('ins-ref').textContent = g.getAttribute('data-ref') || '-';
    document.getElementById('ins-val').textContent = g.getAttribute('data-val') || '-';
    document.getElementById('ins-fp').textContent = g.getAttribute('data-fp') || '-';
    document.getElementById('ins-lcsc').textContent = g.getAttribute('data-lcsc') || '-';
    document.getElementById('ins-xy').textContent = `${{g.getAttribute('data-x')}}, ${{g.getAttribute('data-y')}}`;
    document.getElementById('ins-pins').textContent = g.getAttribute('data-pins') || '0';
  }}

  document.querySelectorAll('.pcb-comp').forEach((g) => {{
    g.addEventListener('click', (ev) => {{ ev.stopPropagation(); selectComp(g); }});
    g.addEventListener('keydown', (ev) => {{ if (ev.key === 'Enter' || ev.key === ' ') {{ ev.preventDefault(); selectComp(g); }} }});
  }});

  function searchRef() {{
    const q = (document.getElementById('ref-search-input')?.value || '').trim().toUpperCase();
    if (!q) return;
    const comps = Array.from(document.querySelectorAll('.pcb-comp'));
    const hit = comps.find((c) => (c.getAttribute('data-ref') || '').toUpperCase() === q)
             || comps.find((c) => (c.getAttribute('data-ref') || '').toUpperCase().includes(q));
    if (hit) {{
      selectComp(hit);
      if (scale < 2.0) setScale(2.2);
    }}
  }}
  const sBtn = document.getElementById('ref-search-btn');
  const sInp = document.getElementById('ref-search-input');
  if (sBtn) sBtn.addEventListener('click', searchRef);
  if (sInp) sInp.addEventListener('keydown', (ev) => {{ if (ev.key === 'Enter') searchRef(); }});

  // Lightbox for Screenshots
  const lb = document.getElementById('lightbox');
  const lbImg = document.getElementById('lb-img');
  const lbCap = document.getElementById('lb-caption');
  const lbClose = document.getElementById('lb-close');

  function closeLightbox() {{
    if (!lb) return;
    lb.classList.remove('open');
    lb.setAttribute('aria-hidden', 'true');
  }}

  document.querySelectorAll('.shot-card').forEach((card) => {{
    card.addEventListener('click', () => {{
      if (!lb || !lbImg || !lbCap) return;
      lbImg.src = card.getAttribute('data-src') || '';
      lbCap.textContent = card.getAttribute(currentLang === 'zh' ? 'data-cap-zh' : 'data-cap-en') || '';
      lb.classList.add('open');
      lb.setAttribute('aria-hidden', 'false');
    }});
  }});
  if (lbClose) lbClose.addEventListener('click', closeLightbox);
  if (lb) lb.addEventListener('click', (ev) => {{ if (ev.target === lb) closeLightbox(); }});
  window.addEventListener('keydown', (ev) => {{ if (ev.key === 'Escape') closeLightbox(); }});
}})();
</script>
</body>
</html>
"""
