"""Visual Microscope Contact-Sheet Renderer & Clean-Density HTML5 Sign-Off Workbench (`v0.8.0`).

Solves the multimodal AI "whole-board tiny-pixel blindness" problem without external dependencies:
  1. `render_contact_sheet_svg` (`agent-eda lens`):
     - Crops & magnifies individual components (`active_ics`, `polarized`, `connectors`, `all`, or explicit `--refs`)
       into a high-clarity multi-tile inspection contact sheet;
     - Automatically horizontally mirrors Bottom-side (`layer_id == 2`) tiles with explicit `BOT (MIRRORED)` banner;
     - Overlays 0.5 mm calibration grid, 1.0 mm scale bar, +3 mil solder-mask pad halos, Pin-1 target ring,
       CPL pick-and-place rotation vector arrow, local copper traces/vias, and silkscreen labels.
  2. `render_signoff_workbench_html`:
     - Emits a zero-CDN, single-file, Flat-White + ISA-101 CAD dark-viewport HTML5 engineering sign-off workbench
       aggregating 10-gate PCB red-circle map, 4-layer sign-off sheet, microscope contact sheet, BOM savings,
       and C11 firmware pin contract.
"""

from __future__ import annotations

import html
import math
import re
from pathlib import Path
from typing import Any

from .eprj3_parser import ParsedPcb, PcbComponent, load_project_docs, parse_pcb_from_docs

POLARIZED_REF_RE = re.compile(r"^(D|LED|TVS|ZD|U|Q)\d+", re.IGNORECASE)
POLARIZED_PART_RE = re.compile(r"(TAJ|TANT|ELEC|ALUM|LED|SS\d+|SMBJ|SMAJ|1N\d+|SOD|SMA|SMB)", re.IGNORECASE)
ACTIVE_IC_REF_RE = re.compile(r"^(U|Q|MOD|IC)\d*", re.IGNORECASE)
CONNECTOR_REF_RE = re.compile(r"^(J|CN|USB|RJ|SIM|CON|P)\d+", re.IGNORECASE)
CRYSTAL_REF_RE = re.compile(r"^(X|Y)\d+", re.IGNORECASE)
IGNORED_REF_RE = re.compile(r"^(TP|MARK|MH|FID|LOGO)\d*$", re.IGNORECASE)


def select_lens_components(
    pcb: ParsedPcb,
    *,
    focus_group: str = "active_ics",
    refs: list[str] | None = None,
    max_tiles: int = 16,
) -> list[PcbComponent]:
    """Select target components for microscope contact-sheet inspection."""
    if refs:
        chosen = [pcb.components[r] for r in refs if r in pcb.components]
        if chosen:
            return chosen[:max_tiles]

    candidates = [c for d, c in sorted(pcb.components.items()) if c.pads and not IGNORED_REF_RE.match(d)]
    grp = (focus_group or "active_ics").strip().lower()

    if grp == "active_ics":
        matched = [c for c in candidates if ACTIVE_IC_REF_RE.match(c.designator)]
    elif grp == "polarized":
        matched = [
            c
            for c in candidates
            if POLARIZED_REF_RE.match(c.designator)
            or POLARIZED_PART_RE.search(c.mpn or "")
            or POLARIZED_PART_RE.search(c.footprint_name or "")
            or POLARIZED_PART_RE.search(c.value or "")
        ]
    elif grp == "connectors":
        matched = [c for c in candidates if CONNECTOR_REF_RE.match(c.designator)]
    elif grp == "crystals":
        matched = [c for c in candidates if CRYSTAL_REF_RE.match(c.designator)]
    else:
        matched = candidates

    pool = matched if matched else candidates
    pool.sort(key=lambda c: (-len(c.pads), c.designator))
    return pool[:max_tiles]


def render_contact_sheet_svg(
    pcb: ParsedPcb,
    *,
    focus_group: str = "active_ics",
    refs: list[str] | None = None,
    margin_mil: float = 95.0,
    max_tiles: int = 16,
) -> str:
    """Render an ISA-101 dark-CAD high-magnification multi-component microscope contact sheet SVG."""
    targets = select_lens_components(pcb, focus_group=focus_group, refs=refs, max_tiles=max_tiles)
    n = len(targets)
    cols = 1 if n <= 1 else (2 if n <= 4 else (3 if n <= 9 else 4))
    rows = max(1, int(math.ceil(n / cols)))

    tile_w = 420
    tile_h = 340
    gap = 14
    pad_outer = 16
    header_h = 64
    canvas_w = pad_outer * 2 + cols * tile_w + (cols - 1) * gap
    canvas_h = header_h + pad_outer * 2 + rows * tile_h + (rows - 1) * gap

    svg: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{canvas_w}" height="{canvas_h}" viewBox="0 0 {canvas_w} {canvas_h}">',
        '<rect width="100%" height="100%" fill="#0E1013"/>',
        f'<rect x="0" y="0" width="{canvas_w}" height="{header_h}" fill="#15181D"/>',
        f'<line x1="0" y1="{header_h}" x2="{canvas_w}" y2="{header_h}" stroke="#262B34" stroke-width="1"/>',
        f'<text x="20" y="27" fill="#F0F2F5" font-family="Microsoft YaHei UI, Segoe UI, sans-serif" font-size="16" font-weight="bold">'
        f'PCB 局部视觉显微接触表 (Contact Sheet) — {html.escape(pcb.title)}</text>',
        f'<text x="20" y="48" fill="#94A3B8" font-family="Consolas, monospace" font-size="12">'
        f'Focus: {html.escape(focus_group)} | Tiles: {n} | Grid: 0.50 mm (19.7 mil) | Halo: +3.0 mil | Auto Bottom Mirror</text>',
    ]

    for idx, comp in enumerate(targets):
        r_idx = idx // cols
        c_idx = idx % cols
        tx0 = pad_outer + c_idx * (tile_w + gap)
        ty0 = header_h + pad_outer + r_idx * (tile_h + gap)
        mirrored = comp.layer_id == 2

        eff_margin = max(margin_mil, 175.0) if (focus_group or "").strip().lower() == "crystals" else margin_mil
        cx1, cy1, cx2, cy2 = comp.bbox
        vx1, vy1 = cx1 - eff_margin, cy1 - eff_margin
        vx2, vy2 = cx2 + eff_margin, cy2 + eff_margin
        vw = max(120.0, vx2 - vx1)
        vh = max(100.0, vy2 - vy1)

        title_h = 30
        inner_w = tile_w - 20
        inner_h = tile_h - title_h - 20
        scale = min(inner_w / vw, inner_h / vh)
        ox = tx0 + 10 + (inner_w - vw * scale) / 2.0
        oy = ty0 + title_h + 10 + (inner_h - vh * scale) / 2.0

        def map_x(
            wx: float,
            _ox: float = ox,
            _vx1: float = vx1,
            _vx2: float = vx2,
            _m: bool = mirrored,
            _sc: float = scale,
        ) -> float:
            rel = (_vx2 - wx) if _m else (wx - _vx1)
            return _ox + rel * _sc

        def map_y(wy: float, _oy: float = oy, _vy2: float = vy2, _sc: float = scale) -> float:
            return _oy + (_vy2 - wy) * _sc

        clip_id = f"tile_clip_{idx}"
        svg.append(
            f'<defs><clipPath id="{clip_id}"><rect x="{tx0 + 2}" y="{ty0 + title_h}" width="{tile_w - 4}" height="{tile_h - title_h - 2}"/></clipPath></defs>'
        )
        svg.append(f'<rect x="{tx0}" y="{ty0}" width="{tile_w}" height="{tile_h}" rx="2" fill="#15181D" stroke="#262B34"/>')
        svg.append(f'<rect x="{tx0}" y="{ty0}" width="{tile_w}" height="{title_h}" fill="#171B22"/>')

        side_tag = "BOT (MIRRORED)" if mirrored else "TOP"
        side_col = "#4C9AFF" if mirrored else "#2EB872"
        label_meta = f"{comp.designator} · {comp.mpn or comp.value or comp.footprint_name}"
        svg.append(
            f'<text x="{tx0 + 10}" y="{ty0 + 20}" fill="#F0F2F5" font-family="Consolas, Microsoft YaHei UI, monospace" font-size="12.5" font-weight="bold">{html.escape(label_meta[:34])}</text>'
        )
        svg.append(
            f'<text x="{tx0 + tile_w - 10}" y="{ty0 + 20}" text-anchor="end" fill="{side_col}" font-family="Consolas, monospace" font-size="11" font-weight="bold">{side_tag} · CPL {comp.angle % 360:.0f}°</text>'
        )

        svg.append(f'<g clip-path="url(#{clip_id})">')

        # 1. 0.5 mm (19.685 mil) calibration grid
        grid_step = 19.685
        gx_start = math.floor(vx1 / grid_step) * grid_step
        while gx_start <= vx2:
            px = map_x(gx_start)
            svg.append(
                f'<line x1="{px:.1f}" y1="{ty0 + title_h}" x2="{px:.1f}" y2="{ty0 + tile_h}" stroke="#1E242E" stroke-width="0.7"/>'
            )
            gx_start += grid_step
        gy_start = math.floor(vy1 / grid_step) * grid_step
        while gy_start <= vy2:
            py = map_y(gy_start)
            svg.append(
                f'<line x1="{tx0}" y1="{py:.1f}" x2="{tx0 + tile_w}" y2="{py:.1f}" stroke="#1E242E" stroke-width="0.7"/>'
            )
            gy_start += grid_step

        comp_nets = {p.net for p in comp.pads if p.net}

        # 1b. Purple keepout REGION boxes & cyan physical milled slots in viewport
        for reg in pcb.regions:
            rx0, ry0, rx1, ry1 = reg.bbox
            if rx1 < vx1 or rx0 > vx2 or ry1 < vy1 or ry0 > vy2:
                continue
            rl_x = min(map_x(rx0), map_x(rx1))
            rt_y = min(map_y(ry0), map_y(ry1))
            svg.append(
                f'<rect x="{rl_x:.1f}" y="{rt_y:.1f}" width="{(rx1 - rx0) * scale:.1f}" height="{(ry1 - ry0) * scale:.1f}" '
                f'fill="#966EEB" fill-opacity="0.08" stroke="#A78BFA" stroke-width="1.2" stroke-dasharray="4,2"/>'
            )
        for ct in pcb.cutouts:
            sx0, sy0, sx1, sy1 = ct
            if sx1 < vx1 or sx0 > vx2 or sy1 < vy1 or sy0 > vy2:
                continue
            sl_x = min(map_x(sx0), map_x(sx1))
            st_y = min(map_y(sy0), map_y(sy1))
            svg.append(
                f'<rect x="{sl_x:.1f}" y="{st_y:.1f}" width="{(sx1 - sx0) * scale:.1f}" height="{(sy1 - sy0) * scale:.1f}" '
                f'fill="#06B6D4" fill-opacity="0.22" stroke="#22D3EE" stroke-width="1.5"/>'
            )

        # 1c. Neighbor component courtyards & pads in viewport (critical for crystal C_L1/C_L2 sandwich context!)
        for ncomp in pcb.components.values():
            if ncomp.designator == comp.designator or ncomp.layer_id != comp.layer_id:
                continue
            nb0, nb1, nb2, nb3 = ncomp.bbox
            if nb2 < vx1 or nb0 > vx2 or nb3 < vy1 or nb1 > vy2:
                continue
            n_left = min(map_x(nb0), map_x(nb2))
            n_top = min(map_y(nb1), map_y(nb3))
            svg.append(
                f'<rect x="{n_left:.1f}" y="{n_top:.1f}" width="{(nb2 - nb0) * scale:.1f}" height="{(nb3 - nb1) * scale:.1f}" '
                f'fill="none" stroke="#CA8A04" stroke-width="0.9" stroke-opacity="0.7"/>'
            )
            for npad in ncomp.pads:
                if npad.x < vx1 - 20 or npad.x > vx2 + 20 or npad.y < vy1 - 20 or npad.y > vy2 + 20:
                    continue
                npw, nph = max(2.5, npad.width * scale), max(2.5, npad.height * scale)
                npx, npy = map_x(npad.x), map_y(npad.y)
                shared = npad.net in comp_nets
                nfill = "#DC2626" if shared else "#64748B"
                svg.append(
                    f'<rect x="{npx - npw / 2:.1f}" y="{npy - nph / 2:.1f}" width="{npw:.1f}" height="{nph:.1f}" '
                    f'fill="{nfill}" fill-opacity="{0.82 if shared else 0.45}"/>'
                )

        # 2. Local copper traces in viewport
        for tr in pcb.tracks:
            if max(tr.x1, tr.x2) < vx1 or min(tr.x1, tr.x2) > vx2 or max(tr.y1, tr.y2) < vy1 or min(tr.y1, tr.y2) > vy2:
                continue
            is_own = tr.net in comp_nets
            tcol = ("#4C9AFF" if tr.layer_id == 2 else "#E05252") if is_own else "#333B48"
            op = "0.85" if is_own else "0.40"
            sw = max(1.2, tr.width * scale)
            svg.append(
                f'<line x1="{map_x(tr.x1):.1f}" y1="{map_y(tr.y1):.1f}" x2="{map_x(tr.x2):.1f}" y2="{map_y(tr.y2):.1f}" '
                f'stroke="{tcol}" stroke-width="{sw:.1f}" stroke-linecap="round" stroke-opacity="{op}"/>'
            )

        # 3. Local vias
        for v in pcb.vias:
            if vx1 <= v.x <= vx2 and vy1 <= v.y <= vy2:
                vr = max(2.2, (v.via_d / 2.0) * scale)
                hr = max(1.0, (v.hole_d / 2.0) * scale)
                svg.append(f'<circle cx="{map_x(v.x):.1f}" cy="{map_y(v.y):.1f}" r="{vr:.1f}" fill="#C89B3C" fill-opacity="0.88"/>')
                svg.append(f'<circle cx="{map_x(v.x):.1f}" cy="{map_y(v.y):.1f}" r="{hr:.1f}" fill="#0E1013"/>')

        # 4. Component courtyard outline
        bx_left = min(map_x(cx1), map_x(cx2))
        by_top = min(map_y(cy1), map_y(cy2))
        svg.append(
            f'<rect x="{bx_left:.1f}" y="{by_top:.1f}" width="{(cx2 - cx1) * scale:.1f}" height="{(cy2 - cy1) * scale:.1f}" '
            f'fill="none" stroke="#64748B" stroke-width="1.1" stroke-dasharray="3,2"/>'
        )

        # 5. Pads + +3 mil solder-mask reference halo + Pin-1 target indicator
        for p in comp.pads:
            pw = max(3.0, p.width * scale)
            ph = max(3.0, p.height * scale)
            hw = max(4.5, (p.width + 6.0) * scale)
            hh = max(4.5, (p.height + 6.0) * scale)
            px, py = map_x(p.x), map_y(p.y)
            is_pin1 = str(p.num).upper() in {"1", "A1", "K", "C"}
            pfill = "#E5A032" if is_pin1 else ("#4C9AFF" if p.layer_id == 2 else "#D9534F")
            svg.append(
                f'<rect x="{px - hw / 2:.1f}" y="{py - hh / 2:.1f}" width="{hw:.1f}" height="{hh:.1f}" '
                f'fill="none" stroke="#2EB872" stroke-width="0.8" stroke-opacity="0.65" stroke-dasharray="2,2"/>'
            )
            svg.append(
                f'<rect x="{px - pw / 2:.1f}" y="{py - ph / 2:.1f}" width="{pw:.1f}" height="{ph:.1f}" '
                f'fill="{pfill}" fill-opacity="0.88" stroke="#F0F2F5" stroke-width="{1.3 if is_pin1 else 0.5}"/>'
            )
            lbl = f"1★{p.net[:7]}" if is_pin1 else f"{p.num}:{p.net[:6]}"
            svg.append(
                f'<text x="{px:.1f}" y="{py + 3:.1f}" text-anchor="middle" fill="#F0F2F5" font-family="Consolas, monospace" font-size="8.5" font-weight="bold">{html.escape(lbl)}</text>'
            )

        # 6. CPL rotation vector arrow at component centroid
        ccx, ccy = map_x(comp.x), map_y(comp.y)
        ang_rad = math.radians(comp.angle)
        dx_w = 28.0 * math.cos(ang_rad) * (-1.0 if mirrored else 1.0)
        dy_w = -28.0 * math.sin(ang_rad)
        svg.append(f'<circle cx="{ccx:.1f}" cy="{ccy:.1f}" r="3.2" fill="#2EB872"/>')
        svg.append(
            f'<line x1="{ccx:.1f}" y1="{ccy:.1f}" x2="{ccx + dx_w:.1f}" y2="{ccy + dy_w:.1f}" stroke="#2EB872" stroke-width="2.0"/>'
        )

        # 7. Silkscreen strings in viewport
        expected_silk_lid = 4 if comp.layer_id == 2 else 3
        for s in pcb.silk_texts:
            if s.layer_id == expected_silk_lid and vx1 <= s.x <= vx2 and vy1 <= s.y <= vy2 and s.text.strip():
                svg.append(
                    f'<text x="{map_x(s.x):.1f}" y="{map_y(s.y) + 3:.1f}" text-anchor="middle" fill="#FACC15" '
                    f'font-family="Consolas, monospace" font-size="10.5" font-weight="bold">{html.escape(s.text.strip())}</text>'
                )

        # 8. 1.0 mm (39.37 mil) physical scale bar at bottom-right
        bar_px = min(120.0, max(16.0, 39.37 * scale))
        bx0 = tx0 + tile_w - bar_px - 14
        by0 = ty0 + tile_h - 12
        svg.append(f'<line x1="{bx0:.1f}" y1="{by0:.1f}" x2="{bx0 + bar_px:.1f}" y2="{by0:.1f}" stroke="#F0F2F5" stroke-width="2"/>')
        svg.append(
            f'<text x="{bx0 + bar_px / 2:.1f}" y="{by0 - 4:.1f}" text-anchor="middle" fill="#CBD5E1" font-family="Consolas, monospace" font-size="9">1.0 mm</text>'
        )
        svg.append("</g>")

    svg.append("</svg>")
    return "\n".join(svg)


def run_lens_file(
    project_path: Path,
    out_svg: Path,
    *,
    pcb_title: str | None = None,
    focus_group: str = "active_ics",
    refs: list[str] | None = None,
    margin_mil: float = 95.0,
) -> dict[str, Any]:
    """Generate a high-magnification microscope contact-sheet SVG from `.eprj3` / `.epro2` / `.epcb2`."""
    docs = load_project_docs(project_path)
    pcb = parse_pcb_from_docs(docs, pcb_title=pcb_title)
    selected = select_lens_components(pcb, focus_group=focus_group, refs=refs)
    svg_text = render_contact_sheet_svg(pcb, focus_group=focus_group, refs=refs, margin_mil=margin_mil)
    out_svg.parent.mkdir(parents=True, exist_ok=True)
    out_svg.write_text(svg_text, encoding="utf-8")
    return {
        "ok": True,
        "pcb_title": pcb.title,
        "focus_group": focus_group,
        "tiles_rendered": len(selected),
        "designators": [c.designator for c in selected],
        "svg_out": str(out_svg.resolve()),
    }


def render_signoff_workbench_html(
    review_report: dict[str, Any],
    *,
    audit_svg: str = "",
    signoff_layers_svg: str = "",
    contact_sheet_svg: str = "",
    board_pins_h: str = "",
) -> str:
    """Render a zero-CDN, Flat-White + ISA-101 CAD single-file HTML5 executive sign-off workbench."""
    passed = bool(review_report.get("passed"))
    ex = review_report.get("executive_summary") or {}
    proj_name = Path(str(review_report.get("project_path") or "Board")).name
    status_dot = "#2EB872" if passed else "#DC2626"
    status_text = {"PASS": "设计检查通过 (PASS)", "FAIL": "设计检查失败 (FAIL)"}.get(
        review_report.get("verdict"), "设计检查未测 (UNMEASURED)")

    rows_html: list[str] = []
    top_f = review_report.get("top_findings") or {}
    for domain_label, items in [
        ("网表电气门禁", top_f.get("netlist_errors") or []),
        ("反向物理与耐压", top_f.get("physics_and_esd") or []),
        ("PCB 十门禁几何", top_f.get("pcb") or []),
        ("四阶量产与回流", top_f.get("fourth_order_signoff") or []),
        ("电源完整性压降", top_f.get("power_integrity") or []),
    ]:
        for it in items:
            if isinstance(it, dict):
                sev = str(it.get("severity") or "error").lower()
                code = str(it.get("gate") or it.get("category") or it.get("code") or domain_label)
                target = str(it.get("item") or it.get("rail") or "—")
                msg = str(it.get("msg") or "")
            else:
                sev = "error"
                code = domain_label
                target = "—"
                msg = str(it)
            dot_c = "#DC2626" if sev in {"error", "blocker"} else "#D97706"
            rows_html.append(
                f"<tr>"
                f"<td><span class='dot' style='background:{dot_c}'></span>{html.escape(sev.upper())}</td>"
                f"<td><code>{html.escape(code)}</code></td>"
                f"<td>{html.escape(target)}</td>"
                f"<td>{html.escape(msg)}</td>"
                f"</tr>"
            )
    if not rows_html:
        rows_html.append(
            "<tr><td><span class='dot' style='background:#2EB872'></span>PASS</td>"
            "<td><code>ALL_GATES_CLEAN</code></td><td>整板全检</td>"
            "<td>网表电气、反向物理、立创 SMT 换料、PCB 几何与四阶回流门禁全部零错误通过。</td></tr>"
        )

    bom_rows_html: list[str] = []
    for sw in top_f.get("bom_basic_swaps") or []:
        bom_rows_html.append(
            f"<tr>"
            f"<td>{html.escape(','.join(sw.get('designators') or []))}</td>"
            f"<td>{html.escape(str(sw.get('value') or ''))}</td>"
            f"<td>{html.escape(str(sw.get('footprint') or ''))}</td>"
            f"<td><code>{html.escape(str(sw.get('current_lcsc') or ''))}</code></td>"
            f"<td><code>{html.escape(str(sw.get('suggested_basic_lcsc') or ''))}</code> ({html.escape(str(sw.get('suggested_label') or ''))})</td>"
            f"<td class='num'>¥{sw.get('saves_feeder_fee_cny', 20):.1f}</td>"
            f"</tr>"
        )
    if not bom_rows_html:
        bom_rows_html.append("<tr><td colspan='6'>当前无可替换为嘉立创基础库的扩展库阻容（可省换料费 ¥0.0）。</td></tr>")

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>硬件量产签核工作台 — {html.escape(proj_name)}</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    background: #FFFFFF;
    color: #111827;
    font-family: "Microsoft YaHei UI", "PingFang SC", "Segoe UI", "Microsoft YaHei", sans-serif;
    font-size: 13px;
    line-height: 1.5;
    -webkit-font-smoothing: auto;
    font-variant-numeric: tabular-nums;
  }}
  .topbar {{
    height: 44px;
    border-bottom: 1px solid #E2E8F0;
    padding: 0 20px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    background: #FFFFFF;
  }}
  .topbar-title {{ font-size: 15px; font-weight: 600; color: #111827; display: flex; align-items: center; gap: 10px; }}
  .status-indicator {{ display: inline-flex; align-items: center; gap: 6px; font-size: 13px; font-weight: 600; color: #111827; }}
  .dot {{ width: 6px; height: 6px; border-radius: 50%; display: inline-block; margin-right: 6px; vertical-align: middle; }}
  .metrics-strip {{
    display: grid;
    grid-template-columns: repeat(6, 1fr);
    border-bottom: 1px solid #E2E8F0;
    background: #F8FAFC;
  }}
  .metric-cell {{ padding: 10px 16px; border-right: 1px solid #E2E8F0; }}
  .metric-cell:last-child {{ border-right: none; }}
  .metric-label {{ font-size: 12px; color: #64748B; }}
  .metric-val {{ font-size: 18px; font-weight: 600; color: #111827; margin-top: 2px; }}
  .metric-val.err {{ color: #DC2626; }}
  .tabs {{
    display: flex;
    gap: 24px;
    padding: 0 20px;
    border-bottom: 1px solid #E2E8F0;
    background: #FFFFFF;
  }}
  .tab-btn {{
    height: 38px;
    border: none;
    background: none;
    font-family: inherit;
    font-size: 13px;
    color: #374151;
    cursor: pointer;
    border-bottom: 2px solid transparent;
    font-weight: 500;
  }}
  .tab-btn.active {{ color: #1677FF; border-bottom-color: #1677FF; font-weight: 600; }}
  .panel {{ display: none; padding: 16px 20px; }}
  .panel.active {{ display: block; }}
  table {{ width: 100%; border-collapse: collapse; border: 1px solid #E2E8F0; }}
  th {{
    background: #F8FAFC;
    color: #374151;
    font-weight: 600;
    text-align: left;
    padding: 8px 12px;
    border: 1px solid #E2E8F0;
    font-size: 12.5px;
  }}
  td {{ padding: 8px 12px; border: 1px solid #E2E8F0; color: #111827; font-size: 13px; vertical-align: top; }}
  td.num {{ text-align: right; }}
  code {{ font-family: Consolas, "SFMono-Regular", monospace; font-size: 12px; color: #1E293B; background: #F1F5F9; padding: 1px 5px; border-radius: 2px; }}
  .cad-viewport {{
    background: #0E1013;
    border: 1px solid #262B34;
    border-radius: 2px;
    padding: 12px;
    overflow: auto;
    text-align: center;
  }}
  .cad-viewport svg {{ max-width: 100%; height: auto; }}
  pre.code-box {{
    background: #F8FAFC;
    border: 1px solid #E2E8F0;
    padding: 14px;
    font-family: Consolas, monospace;
    font-size: 12.5px;
    overflow-x: auto;
    color: #111827;
  }}
</style>
</head>
<body>
  <header class="topbar">
    <div class="topbar-title">
      <span>AgentEDA-Flow 量产签核工作台</span>
      <span style="color:#CBD5E1">|</span>
      <span style="color:#374151;font-weight:400">{html.escape(proj_name)}</span>
    </div>
    <div class="status-indicator">
      <span class="dot" style="background:{status_dot};width:8px;height:8px"></span>
      <span>{status_text}</span>
    </div>
  </header>

  <section class="metrics-strip">
    <div class="metric-cell">
      <div class="metric-label">网表电气错误</div>
      <div class="metric-val {'err' if (ex.get('netlist_errors') or 0) > 0 else ''}">{ex.get('netlist_errors', 0)}</div>
    </div>
    <div class="metric-cell">
      <div class="metric-label">反向物理 / 耐压错误</div>
      <div class="metric-val {'err' if (ex.get('physics_errors') or 0) > 0 else ''}">{ex.get('physics_errors', 0)}</div>
    </div>
    <div class="metric-cell">
      <div class="metric-label">PCB 几何门禁错误</div>
      <div class="metric-val {'err' if (ex.get('pcb_errors') or 0) > 0 else ''}">{ex.get('pcb_errors') if ex.get('pcb_errors') is not None else '—'}</div>
    </div>
    <div class="metric-cell">
      <div class="metric-label">四阶签核 / 跨分割错误</div>
      <div class="metric-val {'err' if (ex.get('signoff_errors') or 0) > 0 else ''}">{ex.get('signoff_errors') if ex.get('signoff_errors') is not None else '—'}</div>
    </div>
    <div class="metric-cell">
      <div class="metric-label">BOM 唯一料号数</div>
      <div class="metric-val">{ex.get('bom_unique_lines', 0)}</div>
    </div>
    <div class="metric-cell">
      <div class="metric-label">基础库可省换料费</div>
      <div class="metric-val">¥{ex.get('bom_potential_savings_cny', 0.0):.1f}</div>
    </div>
  </section>

  <nav class="tabs">
    <button class="tab-btn active" onclick="showTab('findings', this)">签核问题明细</button>
    <button class="tab-btn" onclick="showTab('lens', this)">IC与极性显微接触表</button>
    <button class="tab-btn" onclick="showTab('layers', this)">四层物理签核视图</button>
    <button class="tab-btn" onclick="showTab('redcircle', this)">10门禁红圈定位图</button>
    <button class="tab-btn" onclick="showTab('bom', this)">SMT基础库换料优化</button>
    <button class="tab-btn" onclick="showTab('firmware', this)">C11固件引脚契约</button>
  </nav>

  <main>
    <section id="tab-findings" class="panel active">
      <table>
        <thead><tr><th style="width:110px">级别</th><th style="width:230px">规则编号</th><th style="width:200px">定位对象</th><th>核查结论与修复依据</th></tr></thead>
        <tbody>{''.join(rows_html)}</tbody>
      </table>
    </section>

    <section id="tab-lens" class="panel">
      <div class="cad-viewport">{contact_sheet_svg or '<p style="color:#94A3B8;padding:24px">当前工程无 PCB 图元</p>'}</div>
    </section>

    <section id="tab-layers" class="panel">
      <div class="cad-viewport">{signoff_layers_svg or '<p style="color:#94A3B8;padding:24px">当前工程无四层 PCB 图元</p>'}</div>
    </section>

    <section id="tab-redcircle" class="panel">
      <div class="cad-viewport">{audit_svg or '<p style="color:#94A3B8;padding:24px">当前工程无 PCB 审计图</p>'}</div>
    </section>

    <section id="tab-bom" class="panel">
      <table>
        <thead><tr><th>位号</th><th>参数值</th><th>封装</th><th>当前料号</th><th>推荐立创基础库料号</th><th style="width:120px;text-align:right">可省换料费</th></tr></thead>
        <tbody>{''.join(bom_rows_html)}</tbody>
      </table>
    </section>

    <section id="tab-firmware" class="panel">
      <pre class="code-box">{html.escape(board_pins_h or '/* 当前工程未检出支持自动交接的 MCU 主控符号 */')}</pre>
    </section>
  </main>

  <script>
    function showTab(id, btn) {{
      document.querySelectorAll('.panel').forEach(p => p.classList.remove('active'));
      document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
      document.getElementById('tab-' + id).classList.add('active');
      btn.classList.add('active');
    }}
  </script>
</body>
</html>
"""


def render_artwork_detail(pcb, finding: dict, panels: list[tuple[str, object]]) -> str:
    """Crop once for all panels. Coordinates are in the same non-mirrored manufacturing frame."""
    import shapely as sg

    from .copper_geometry import polygons
    from .gerber_ir import MM

    lid = finding["layer"]
    x, y = finding["x_mm"], finding["y_mm"]
    x0, y0, x1, y1 = finding["bbox_mm"]
    radius = max(1.15, min(5, max(x1 - x0, y1 - y0) * 0.55 + 0.65))
    u, v = (x0 + x1) / 2, (y0 + y1) / 2
    if max(abs(x - u), abs(y - v)) > radius * 0.85:
        u, v = x, y
    unit = 180 / radius
    clip = sg.box(
        (u - radius * 1.4) * MM, (v - radius) * MM, (u + radius * 1.4) * MM, (v + radius) * MM
    )

    def project(a, b):
        return 268 + (a / MM - u) * unit, 192 - (b / MM - v) * unit

    def paths(geom, fill, stroke="none", width=1.2):
        commands = []
        for poly in polygons(sg.intersection(geom, clip, grid_size=1)):
            for ring in (poly.exterior, *poly.interiors):
                commands.append(
                    "M"
                    + " ".join("{:.3f},{:.3f}".format(*project(a, b)) for a, b in ring.coords)
                    + "Z"
                )
        if not commands:
            return ""
        return (
            f'<path d="{"".join(commands)}" fill-rule="evenodd" fill="{fill}" '
            f'stroke="{stroke}" stroke-width="{width}"/>'
        )

    esc = html.escape
    width = 24 + 552 * len(panels)
    title = esc(finding["code"] + "   /   " + ", ".join(finding.get("nets", [])))
    objects = finding.get("objects") or []
    src = objects[0] if objects else {}
    source = esc(
        f"{src.get('file', finding['ref'])}   ·   layer {lid}   ·   line {src.get('line', '-')}   ·   object {src.get('operation', '-')}"
    )
    items = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="582" viewBox="0 0 {width} 582" font-family="Consolas,monospace">',
        f'<title>{title}</title><rect width="100%" height="100%" fill="#f2f5f6"/>',
        f'<text x="24" y="31" font-size="19" font-weight="bold" fill="#192934">{title}</text>',
        f'<text x="24" y="54" font-size="13" fill="#325564">{source}</text>',
    ]
    for j, (caption, cu) in enumerate(panels):
        img = cu.images[lid]
        items.extend(
            [
                f'<g transform="translate({20 + 552 * j},103)" data-scale="{unit:.8f}">',
                f'<text x="0" y="-14" fill="#223746" font-size="15">{esc(caption)}</text>',
                '<rect width="536" height="384" fill="#10252c" rx="3"/>',
                paths(cu.layers[lid], "#e9aa5e"),
            ]
        )
        for i in img.tree.query(clip):
            if not img.layer.operations[i].dark:
                items.append(paths(img.shapes[i], "none", "#f87583", 2))
        for hole in img.holes:
            if hole.intersects(clip):
                items.append(paths(hole, "#091216", "#7fd6e4", 1.5))
        for ref, comp in pcb.components.items():
            for p in comp.pads:
                if p.layer_id not in (lid, 12):
                    continue
                a, b = p.x * 25400, p.y * 25400
                w, h = p.width * 12700, p.height * 12700
                shape = sg.box(a - w, b - h, a + w, b + h)
                if shape.intersects(clip):
                    items.append(paths(shape, "none", "#daecf7"))
                    px, py = project(a, b)
                    if 30 < px < 506 and 28 < py < 365:
                        name = esc(f"{ref}.{p.num}")
                        width = 10 + 9 * len(name)
                        items.append(
                            f'<rect x="{px - width / 2:.1f}" y="{py - 32:.1f}" width="{width}" height="20" rx="3" fill="#0a1c24"/>'
                            f'<text x="{px:.1f}" y="{py - 17:.1f}" text-anchor="middle" fill="white" font-size="14">{name}</text>'
                        )
        a, b = project(x * MM, y * MM)
        bar = 0.5 if radius < 2 else 1
        items.extend(
            [
                f'<path d="M{a - 10:.1f} {b:.1f}h20 M{a:.1f} {b - 10:.1f}v20" stroke="#fa3050" stroke-width="3"/>',
                f'<path d="M14 368h{bar * unit:.3f}" stroke="white" stroke-width="3"/>',
                f'<text x="14" y="358" fill="white" font-size="12">{bar:g} mm</text></g>',
            ]
        )
    for i, (name, color) in enumerate(
        (
            ("Copper", "#cc8540"),
            ("Pad", "#628296"),
            ("Hole", "#168698"),
            ("Clear", "#ed687c"),
            ("Check", "#fa3050"),
        )
    ):
        items.append(
            f'<rect x="{22 + i * 105}" y="506" height="10" width="10" fill="{color}"/>'
            f'<text x="{39 + i * 105}" y="516" font-size="13" fill="#263b49">{name}</text>'
        )
    items.append(
        f'<text x="22" y="552" font-size="13" fill="#263b49">X {x:.5f} mm  Y {y:.5f} mm   ·   same scale, top view</text></svg>'
    )
    return "\n".join(items)
