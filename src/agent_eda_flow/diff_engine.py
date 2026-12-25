"""Hardware Git PR Revision Diff, High-Risk ECO Triage & Anchor Lock Verifier (`v0.8.0`).

Purpose-built for EasyEDA Pro (`.eprj3` folders and `.epro2` archives):
  1. Netlist & BOM Diff: added/removed components, changed Value/MPN/LCSC/Footprint, and pin-net rewires;
  2. Physical PCB Diff: moved/rotated components (`>= 5 mil` or `>= 1 deg`), added/removed copper tracks & vias;
  3. High-Risk Semantic ECO Triage (`risk_level: CLEAN | LOW | MEDIUM | HIGH`):
     Flags `DECOUPLING_CAP_REMOVED`, `POWER_NET_DISCONNECTED`, `PROTECTION_PART_REMOVED`,
     `STACKUP_OR_OUTLINE_CHANGED`, and `LOCKED_ANCHOR_MOVED` (0-drift proof against `board-plan` anchors);
  4. Red/Green Visual Overlay SVG & optional Markdown `ECO.md` engineering change order sheet.
"""

from __future__ import annotations

import fnmatch
import hashlib
import html
import json
import math
import re
from pathlib import Path
from typing import Any

from .board_plan import load_board_plan
from .eprj3_parser import (
    ParsedPcb,
    PcbTrack,
    PcbVia,
    extract_enet_from_project,
    load_project_docs,
    parse_pcb_from_docs,
)
from .physics_solver import GND_NETS, PROTECTION_MPN_RE

POWER_RAIL_RE = re.compile(
    r"^(GND|AGND|PGND|DGND|VSSA|VDDA.*|VCC.*|VDD.*|VPP.*|VBAT.*|VBUS.*|VIN.*|3V3|5V|12V|24V|1V8)$",
    re.IGNORECASE,
)


def _index_enet_by_des(enet: dict[str, Any]) -> dict[str, dict[str, Any]]:
    by_des: dict[str, dict[str, Any]] = {}
    for _cid, comp in (enet.get("components") or {}).items():
        props = comp.get("props") or {}
        des = str(props.get("Designator") or "").strip()
        if not des:
            continue
        pins: dict[str, str] = {}
        for pno, pinfo in (comp.get("pinInfoMap") or {}).items():
            net = str(pinfo.get("net") or "").strip()
            if net:
                pins[str(pno)] = net
        by_des[des] = {
            "value": str(props.get("Value") or "").strip(),
            "mpn": str(props.get("Manufacturer Part") or "").strip(),
            "lcsc": str(props.get("Supplier Part") or "").strip(),
            "footprint": str(props.get("FootprintName") or "").strip(),
            "pins": pins,
        }
    return by_des


def _track_key(t: PcbTrack) -> tuple[int, str, int, int, int, int, int]:
    p1 = (round(t.x1), round(t.y1))
    p2 = (round(t.x2), round(t.y2))
    if p2 < p1:
        p1, p2 = p2, p1
    return (t.layer_id, t.net, p1[0], p1[1], p2[0], p2[1], round(t.width))


def _via_key(v: PcbVia) -> tuple[str, int, int, int, int]:
    return (v.net, round(v.x), round(v.y), round(v.via_d), round(v.hole_d))


def render_pcb_diff_svg(
    old_pcb: ParsedPcb,
    new_pcb: ParsedPcb,
    removed_tracks: list[PcbTrack],
    added_tracks: list[PcbTrack],
    unchanged_tracks: list[PcbTrack],
    removed_vias: list[PcbVia],
    added_vias: list[PcbVia],
    moved_refs: set[str],
    added_refs: set[str],
    removed_refs: set[str],
    scope_proof: dict[str, Any] | None = None,
) -> str:
    """Render a Red/Green hardware PR diff overlay SVG."""
    bx1 = min(old_pcb.board_bbox[0], new_pcb.board_bbox[0])
    by1 = min(old_pcb.board_bbox[1], new_pcb.board_bbox[1])
    bx2 = max(old_pcb.board_bbox[2], new_pcb.board_bbox[2])
    by2 = max(old_pcb.board_bbox[3], new_pcb.board_bbox[3])
    bw = max(bx2 - bx1, 400.0)
    bh = max(by2 - by1, 300.0)
    margin = max(bw, bh) * 0.06
    vx1, vy1 = bx1 - margin, by1 - margin
    vw, vh = bw + 2 * margin, bh + 2 * margin

    canvas_w = 1280
    header_h = 72
    footer_h = 54
    board_h = max(480, min(960, int(canvas_w * (vh / vw))))
    scale = min((canvas_w - 80) / vw, (board_h - 60) / vh)
    ox = (canvas_w - vw * scale) / 2.0
    oy = (board_h - vh * scale) / 2.0
    total_h = header_h + board_h + footer_h

    def tx(x: float) -> float:
        return ox + (x - vx1) * scale

    def ty(y: float) -> float:
        return oy + (vy1 + vh - y) * scale

    svg: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{canvas_w}" height="{total_h}" viewBox="0 0 {canvas_w} {total_h}">',
        '<rect width="100%" height="100%" fill="#091016"/>',
        f'<rect x="0" y="0" width="{canvas_w}" height="{header_h}" fill="#111C26"/>',
        f'<text x="24" y="28" fill="#F8FAFC" font-family="Segoe UI, sans-serif" font-size="18" font-weight="bold">'
        f'agent-eda-flow Hardware Revision Diff — {html.escape(old_pcb.title)} → {html.escape(new_pcb.title)}</text>',
        f'<text x="24" y="52" fill="#94A3B8" font-family="Consolas, monospace" font-size="13">'
        f'+{len(added_refs)} / -{len(removed_refs)} / ~{len(moved_refs)} Parts | '
        f'+{len(added_tracks)} / -{len(removed_tracks)} Tracks | '
        f'+{len(added_vias)} / -{len(removed_vias)} Vias</text>',
    ]
    if scope_proof is not None:
        sp_ok = bool(scope_proof.get("passed"))
        sp_col = "#10B981" if sp_ok else "#EF4444"
        sp_txt = "ZERO-COLLATERAL PASS" if sp_ok else f"COLLATERAL ({scope_proof.get('collateral_component_count', 0)})"
        svg.append(
            f'<rect x="{canvas_w - 236}" y="18" width="212" height="36" rx="8" fill="{sp_col}" fill-opacity="0.18" stroke="{sp_col}" stroke-width="1.5"/>'
        )
        svg.append(
            f'<text x="{canvas_w - 130}" y="41" text-anchor="middle" fill="{sp_col}" font-family="Consolas, monospace" font-size="12" font-weight="bold">{html.escape(sp_txt)}</text>'
        )
    svg.append(f'<g transform="translate(0, {header_h})">')

    if len(new_pcb.board_outline) >= 3:
        pts_str = " ".join(f"{tx(px):.1f},{ty(py):.1f}" for px, py in new_pcb.board_outline)
        svg.append(f'<polygon points="{pts_str}" fill="#0E1B18" stroke="#475569" stroke-width="2"/>')
    else:
        svg.append(
            f'<rect x="{tx(bx1):.1f}" y="{ty(by2):.1f}" width="{bw * scale:.1f}" height="{bh * scale:.1f}" fill="#0E1B18" stroke="#475569" stroke-width="2"/>'
        )

    for t in unchanged_tracks:
        sw = max(0.7, min(3.5, t.width * scale))
        svg.append(
            f'<line x1="{tx(t.x1):.1f}" y1="{ty(t.y1):.1f}" x2="{tx(t.x2):.1f}" y2="{ty(t.y2):.1f}" '
            f'stroke="#334155" stroke-width="{sw:.1f}" stroke-linecap="round" stroke-opacity="0.55"/>'
        )

    for t in removed_tracks:
        sw = max(1.4, min(5.0, t.width * scale))
        svg.append(
            f'<line x1="{tx(t.x1):.1f}" y1="{ty(t.y1):.1f}" x2="{tx(t.x2):.1f}" y2="{ty(t.y2):.1f}" '
            f'stroke="#EF4444" stroke-width="{sw:.1f}" stroke-linecap="round" stroke-opacity="0.88"/>'
        )

    for t in added_tracks:
        sw = max(1.4, min(5.0, t.width * scale))
        svg.append(
            f'<line x1="{tx(t.x1):.1f}" y1="{ty(t.y1):.1f}" x2="{tx(t.x2):.1f}" y2="{ty(t.y2):.1f}" '
            f'stroke="#10B981" stroke-width="{sw:.1f}" stroke-linecap="round" stroke-opacity="0.92"/>'
        )

    for v in removed_vias:
        vr = max(2.2, (v.via_d / 2.0) * scale)
        svg.append(f'<circle cx="{tx(v.x):.1f}" cy="{ty(v.y):.1f}" r="{vr:.1f}" fill="none" stroke="#EF4444" stroke-width="1.8"/>')
    for v in added_vias:
        vr = max(2.2, (v.via_d / 2.0) * scale)
        svg.append(f'<circle cx="{tx(v.x):.1f}" cy="{ty(v.y):.1f}" r="{vr:.1f}" fill="#10B981" fill-opacity="0.9"/>')

    for des, comp in old_pcb.components.items():
        if des in removed_refs:
            cx1, cy1, cx2, cy2 = comp.bbox
            svg.append(
                f'<rect x="{tx(cx1):.1f}" y="{ty(cy2):.1f}" width="{max(3.0, (cx2 - cx1) * scale):.1f}" '
                f'height="{max(3.0, (cy2 - cy1) * scale):.1f}" fill="#EF4444" fill-opacity="0.16" stroke="#EF4444" stroke-width="1.6" stroke-dasharray="3,2"/>'
            )

    for des, comp in new_pcb.components.items():
        cx1, cy1, cx2, cy2 = comp.bbox
        if des in added_refs:
            col, sw, fop = "#10B981", "1.8", "0.18"
        elif des in moved_refs:
            col, sw, fop = "#FACC15", "1.8", "0.14"
        else:
            col, sw, fop = "#475569", "0.7", "0.0"
        svg.append(
            f'<rect x="{tx(cx1):.1f}" y="{ty(cy2):.1f}" width="{max(2.5, (cx2 - cx1) * scale):.1f}" '
            f'height="{max(2.5, (cy2 - cy1) * scale):.1f}" fill="{col}" fill-opacity="{fop}" stroke="{col}" stroke-width="{sw}"/>'
        )
        if des in (added_refs | moved_refs):
            svg.append(
                f'<text x="{tx(comp.x):.1f}" y="{ty(comp.y) + 3:.1f}" text-anchor="middle" fill="{col}" '
                f'font-family="Consolas, monospace" font-size="10" font-weight="bold">{html.escape(des)}</text>'
            )

    svg.append("</g>")
    fy0 = header_h + board_h
    svg.append(f'<rect x="0" y="{fy0}" width="{canvas_w}" height="{footer_h}" fill="#0F172A"/>')
    svg.append(
        f'<text x="24" y="{fy0 + 32}" fill="#E2E8F0" font-family="Consolas, monospace" font-size="13">'
        f'Legend: [GREEN #10B981] Added Copper/Vias/Parts   [RED #EF4444] Removed Copper/Vias/Parts   '
        f'[AMBER #FACC15] Moved/Rotated Parts   [SLATE] Unchanged</text>'
    )
    if scope_proof is not None:
        cert = str(scope_proof.get("certificate_sha256") or "")[:16]
        svg.append(
            f'<text x="{canvas_w - 24}" y="{fy0 + 32}" text-anchor="end" fill="#94A3B8" font-family="Consolas, monospace" font-size="12">'
            f'SHA256: {html.escape(cert)}</text>'
        )
    svg.append("</svg>")
    return "\n".join(svg)


def render_eco_markdown(diff_report: dict[str, Any]) -> str:
    """Render a deterministic Engineering Change Order (`ECO.md`) summary with risk triage & constraint proof."""
    nd = diff_report["netlist_diff"]
    pd = diff_report.get("pcb_diff") or {}
    rk = diff_report["risk_assessment"]
    lines = [
        "# 硬件改版工程变更单 (ECO Report)",
        "",
        f"- **基准旧版**: `{diff_report['old_path']}`",
        f"- **待审新版**: `{diff_report['new_path']}`",
        f"- **综合风险等级**: **`{rk['risk_level']}`**（高危告警 `{rk['high_risk_count']}` 条，锚点锁定违例 `{rk['anchor_lock_violations']}` 条）",
        "",
        "## 一、高风险语义变更与约束锁核验",
        "",
    ]
    if not rk["alerts"]:
        lines.append("- 无高风险语义告警（未检出去耦电容删除、电源断网、叠层/板框异动或锚点偏移）。")
    else:
        for al in rk["alerts"]:
            lines.append(f"- **[{al['severity'].upper()}] `{al['code']}`** (`{al['target']}`): {al['msg']}")

    lines.extend(
        [
            "",
            "## 二、网表与 BOM 变更摘要",
            "",
            f"- 新增器件 ({len(nd['added_components'])}): `{nd['added_components']}`",
            f"- 删除器件 ({len(nd['removed_components'])}): `{nd['removed_components']}`",
            f"- 属性变更 ({nd['property_changes_count']}): "
            + (", ".join(f"`{c['designator']}` {c['changes']}" for c in nd["property_changes"][:15]) or "无"),
            f"- 引脚改接 ({nd['pin_net_changes_count']}): "
            + (", ".join(f"`{c['designator']}.{c['pin']}` ({c['old_net']} -> {c['new_net']})" for c in nd["pin_net_changes"][:15]) or "无"),
            "",
            "## 三、物理 PCB 布局布线变更",
            "",
            f"- 位移/旋转器件数: `{pd.get('moved_components_count', 0)}`",
            f"- 走线增删: `+{pd.get('added_tracks_count', 0)} / -{pd.get('removed_tracks_count', 0)}`（未变 `{pd.get('unchanged_tracks_count', 0)}`）",
            f"- 过孔增删: `+{pd.get('added_vias_count', 0)} / -{pd.get('removed_vias_count', 0)}`",
            "",
        ]
    )
    ci = diff_report.get("contract_impact")
    if isinstance(ci, dict):
        lines.extend(
            [
                "## 四、模块契约变更影响与失效证据",
                "",
                f"- 受影响模块 ({len(ci.get('affected_modules') or [])}): `{ci.get('affected_modules') or []}`",
                f"- 失效证据清单: `{ci.get('invalidated_evidence') or []}`",
                f"- 需复核固件项: `{ci.get('firmware_items_to_recheck') or []}`",
                f"- 必重跑验收项: `{ci.get('required_retests') or []}`",
                "",
            ]
        )
    zcp = diff_report.get("zero_collateral_proof")
    if isinstance(zcp, dict):
        status_txt = "PASS（零误伤）" if zcp.get("passed") else "FAIL（存在范围外变动）"
        lines.extend(
            [
                "## 零误伤作用域证明 (Zero-Collateral ECO Proof)",
                "",
                f"- **声明改动作用域 (`declared_scope`)**: `{zcp.get('declared_scope')}`",
                f"- **证明结果**: **`{status_txt}`**",
                f"- **范围外意外改动器件 ({zcp.get('collateral_component_count', 0)})**: `{zcp.get('collateral_components') or []}`",
                f"- **未受影响器件数**: `{zcp.get('unaffected_components_count', 0)}` | **未受影响走线数**: `{zcp.get('unaffected_tracks_count', 0)}`",
                f"- **SHA-256 校验摘要**: `{zcp.get('certificate_sha256')}`",
                "",
            ]
        )
    return "\n".join(lines)


def _match_declared_scope(token: str, patterns: list[str]) -> bool:
    tu = (token or "").strip().upper()
    if not tu:
        return False
    for raw in patterns:
        pu = (raw or "").strip().upper()
        if not pu:
            continue
        if tu == pu or fnmatch.fnmatchcase(tu, pu):
            return True
    return False


def diff_projects(
    old_path: Path,
    new_path: Path,
    svg_out: Path | None = None,
    *,
    board_plan_path: Path | None = None,
    eco_md_out: Path | None = None,
    module_contracts_path: Path | None = None,
    declared_scope: list[str] | None = None,
) -> dict[str, Any]:
    """Compare two `.eprj3` or `.epro2` snapshots with Red/Green SVG, high-risk ECO triage & anchor-lock proof."""
    old_enet = extract_enet_from_project(old_path)
    new_enet = extract_enet_from_project(new_path)
    old_by_des = _index_enet_by_des(old_enet)
    new_by_des = _index_enet_by_des(new_enet)

    old_set = set(old_by_des)
    new_set = set(new_by_des)
    added_parts = sorted(new_set - old_set)
    removed_parts = sorted(old_set - new_set)

    changed_props: list[dict[str, Any]] = []
    pin_net_changes: list[dict[str, Any]] = []
    alerts: list[dict[str, str]] = []

    def add_alert(code: str, severity: str, target: str, msg: str) -> None:
        alerts.append({"code": code, "severity": severity, "target": target, "msg": msg})

    # Triage removed components (decoupling caps & surge/ESD protection parts)
    for rdes in removed_parts:
        oinfo = old_by_des[rdes]
        p_nets = list(oinfo["pins"].values())
        if re.match(r"^C\d+$", rdes.upper()) and len(p_nets) == 2:
            has_gnd = any(n.upper() in GND_NETS for n in p_nets)
            has_pwr = any(POWER_RAIL_RE.match(n) and n.upper() not in GND_NETS for n in p_nets)
            if has_gnd and has_pwr:
                add_alert(
                    "DECOUPLING_CAP_REMOVED",
                    "high",
                    rdes,
                    f"Power-rail decoupling capacitor '{rdes}' ({oinfo['value']}) across {p_nets} was removed.",
                )
        if PROTECTION_MPN_RE.search(oinfo["mpn"]) or PROTECTION_MPN_RE.search(oinfo["value"]) or rdes.upper().startswith(("F", "TVS")):
            add_alert(
                "PROTECTION_PART_REMOVED",
                "high",
                rdes,
                f"Protection/safety device '{rdes}' ({oinfo['mpn'] or oinfo['value']}) was removed.",
            )

    for des in sorted(old_set & new_set):
        o = old_by_des[des]
        n = new_by_des[des]
        prop_diffs: dict[str, list[str]] = {}
        for k in ("value", "mpn", "lcsc", "footprint"):
            if o[k] != n[k]:
                prop_diffs[k] = [o[k], n[k]]
        if prop_diffs:
            changed_props.append({"designator": des, "changes": prop_diffs})
            if "mpn" in prop_diffs or "footprint" in prop_diffs:
                add_alert(
                    "PART_MPN_OR_FOOTPRINT_CHANGED",
                    "medium",
                    des,
                    f"Component '{des}' changed MPN/Footprint: {prop_diffs}.",
                )
        all_pins = sorted(set(o["pins"]) | set(n["pins"]))
        for pno in all_pins:
            op = o["pins"].get(pno, "")
            np = n["pins"].get(pno, "")
            if op != np:
                pin_net_changes.append({"designator": des, "pin": pno, "old_net": op, "new_net": np})
                if op and POWER_RAIL_RE.match(op) and (not np or not POWER_RAIL_RE.match(np)):
                    add_alert(
                        "POWER_NET_DISCONNECTED",
                        "high",
                        f"{des}.{pno}",
                        f"Power/ground pin '{des}.{pno}' disconnected from '{op}' (now '{np or 'UNCONNECTED'}').",
                    )

    pcb_diff: dict[str, Any] | None = None
    anchor_violations = 0
    old_docs = load_project_docs(old_path)
    new_docs = load_project_docs(new_path)
    has_old_pcb = any(d.doc_type == "PCB" for d in old_docs)
    has_new_pcb = any(d.doc_type == "PCB" for d in new_docs)

    if has_old_pcb and has_new_pcb:
        old_pcb = parse_pcb_from_docs(old_docs)
        new_pcb = parse_pcb_from_docs(new_docs)

        old_cu = sorted(set(old_pcb.layers) & {1, 2, *range(15, 45)})
        new_cu = sorted(set(new_pcb.layers) & {1, 2, *range(15, 45)})
        if old_cu != new_cu:
            add_alert(
                "STACKUP_COPPER_LAYERS_CHANGED",
                "high",
                "PCB_STACKUP",
                f"Copper layer stack changed from {old_cu} to {new_cu} (requires re-verifying impedance & fab rules).",
            )
        ow = old_pcb.board_bbox[2] - old_pcb.board_bbox[0]
        oh = old_pcb.board_bbox[3] - old_pcb.board_bbox[1]
        nw = new_pcb.board_bbox[2] - new_pcb.board_bbox[0]
        nh = new_pcb.board_bbox[3] - new_pcb.board_bbox[1]
        if abs(nw - ow) >= 5.0 or abs(nh - oh) >= 5.0:
            add_alert(
                "BOARD_OUTLINE_CHANGED",
                "high",
                "BOARD_OUTLINE",
                f"Board outline dimensions changed from {ow:.1f}x{oh:.1f} mil to {nw:.1f}x{nh:.1f} mil.",
            )

        if board_plan_path is not None:
            plan = load_board_plan(board_plan_path)
            for anc in plan.anchors:
                nc = new_pcb.components.get(anc.ref)
                if nc is None:
                    anchor_violations += 1
                    add_alert("LOCKED_ANCHOR_MISSING", "high", anc.ref, f"Locked board-plan anchor '{anc.ref}' is missing in new PCB.")
                else:
                    drift = math.hypot(nc.x - anc.x, nc.y - anc.y)
                    adiff = abs((nc.angle - anc.angle + 180.0) % 360.0 - 180.0)
                    if drift > 0.15 or adiff > 0.15:
                        anchor_violations += 1
                        add_alert(
                            "LOCKED_ANCHOR_MOVED",
                            "high",
                            anc.ref,
                            f"Locked anchor '{anc.ref}' drifted by {drift:.2f} mil / {adiff:.1f} deg from locked pose ({anc.x}, {anc.y}, {anc.angle}°).",
                        )

        moved_components: list[dict[str, Any]] = []
        moved_refs: set[str] = set()
        for des in sorted(set(old_pcb.components) & set(new_pcb.components)):
            oc = old_pcb.components[des]
            nc = new_pcb.components[des]
            shift_mil = math.hypot(nc.x - oc.x, nc.y - oc.y)
            rot_diff = abs((nc.angle - oc.angle + 180.0) % 360.0 - 180.0)
            if shift_mil >= 5.0 or rot_diff >= 1.0 or oc.layer_id != nc.layer_id:
                moved_refs.add(des)
                moved_components.append(
                    {
                        "designator": des,
                        "shift_mil": round(shift_mil, 1),
                        "old_xy": [round(oc.x, 1), round(oc.y, 1)],
                        "new_xy": [round(nc.x, 1), round(nc.y, 1)],
                        "old_angle": oc.angle,
                        "new_angle": nc.angle,
                    }
                )

        old_tracks_by_k: dict[tuple[Any, ...], list[PcbTrack]] = {}
        for t in old_pcb.tracks:
            old_tracks_by_k.setdefault(_track_key(t), []).append(t)

        added_tracks: list[PcbTrack] = []
        unchanged_tracks: list[PcbTrack] = []
        for t in new_pcb.tracks:
            k = _track_key(t)
            bucket = old_tracks_by_k.get(k)
            if bucket:
                bucket.pop()
                unchanged_tracks.append(t)
            else:
                added_tracks.append(t)
        removed_tracks = [t for rem in old_tracks_by_k.values() for t in rem]

        old_vias_by_k: dict[tuple[Any, ...], list[PcbVia]] = {}
        for v in old_pcb.vias:
            old_vias_by_k.setdefault(_via_key(v), []).append(v)

        added_vias: list[PcbVia] = []
        for v in new_pcb.vias:
            k = _via_key(v)
            bucket = old_vias_by_k.get(k)
            if bucket:
                bucket.pop()
            else:
                added_vias.append(v)
        removed_vias = [v for rem in old_vias_by_k.values() for v in rem]

        changed_nets = sorted({t.net for t in added_tracks + removed_tracks if t.net})
        pcb_diff = {
            "moved_components_count": len(moved_components),
            "added_tracks_count": len(added_tracks),
            "removed_tracks_count": len(removed_tracks),
            "unchanged_tracks_count": len(unchanged_tracks),
            "added_vias_count": len(added_vias),
            "removed_vias_count": len(removed_vias),
            "rerouted_nets": changed_nets[:50],
            "moved_components": moved_components[:80],
        }
        _svg_ctx = {
            "old_pcb": old_pcb,
            "new_pcb": new_pcb,
            "removed_tracks": removed_tracks,
            "added_tracks": added_tracks,
            "unchanged_tracks": unchanged_tracks,
            "removed_vias": removed_vias,
            "added_vias": added_vias,
            "moved_refs": moved_refs,
            "added_refs": set(added_parts),
            "removed_refs": set(removed_parts),
        }
    else:
        moved_refs = set()
        _svg_ctx = None

    scope_list = [str(s).strip() for s in (declared_scope or ()) if str(s).strip()]
    zero_collateral_proof: dict[str, Any] | None = None
    if scope_list:
        changed_refs_all: set[str] = set(added_parts) | set(removed_parts) | set(moved_refs)
        for ch in changed_props:
            changed_refs_all.add(ch["designator"])
        ref_has_in_scope_net: set[str] = set()
        for pn in pin_net_changes:
            d = pn["designator"]
            changed_refs_all.add(d)
            if _match_declared_scope(pn["old_net"], scope_list) or _match_declared_scope(pn["new_net"], scope_list):
                ref_has_in_scope_net.add(d)
        collateral = sorted(
            r for r in changed_refs_all
            if not _match_declared_scope(r, scope_list) and r not in ref_has_in_scope_net
        )
        all_known_refs = old_set | new_set
        unaffected_comps = len(all_known_refs - changed_refs_all)
        unaffected_trks = int((pcb_diff or {}).get("unchanged_tracks_count", 0))
        proof_payload = {
            "declared_scope": scope_list,
            "added_components": added_parts,
            "removed_components": removed_parts,
            "changed_components": sorted(changed_refs_all),
            "collateral_components": collateral,
            "unaffected_components_count": unaffected_comps,
            "unaffected_tracks_count": unaffected_trks,
        }
        cert_sha = hashlib.sha256(
            json.dumps(proof_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        zero_collateral_proof = {
            "declared_scope": scope_list,
            "passed": len(collateral) == 0,
            "collateral_component_count": len(collateral),
            "collateral_components": collateral,
            "unaffected_components_count": unaffected_comps,
            "unaffected_tracks_count": unaffected_trks,
            "certificate_sha256": cert_sha,
        }
        if collateral:
            add_alert(
                "COLLATERAL_CHANGE_OUTSIDE_SCOPE",
                "high",
                ",".join(collateral[:8]),
                f"{len(collateral)} component(s) changed outside declared_scope {scope_list}: {collateral[:8]}",
            )

    if svg_out is not None and _svg_ctx is not None and pcb_diff is not None:
        svg_out.parent.mkdir(parents=True, exist_ok=True)
        svg_text = render_pcb_diff_svg(**_svg_ctx, scope_proof=zero_collateral_proof)
        svg_out.write_text(svg_text, encoding="utf-8")
        pcb_diff["diff_svg"] = str(svg_out.resolve())

    high_cnt = sum(1 for a in alerts if a["severity"] == "high")
    med_cnt = sum(1 for a in alerts if a["severity"] == "medium")
    if high_cnt > 0:
        risk_level = "HIGH"
    elif med_cnt > 0 or len(pin_net_changes) > 0:
        risk_level = "MEDIUM"
    elif added_parts or removed_parts or changed_props:
        risk_level = "LOW"
    else:
        risk_level = "CLEAN"

    result: dict[str, Any] = {
        "old_path": str(old_path),
        "new_path": str(new_path),
        "risk_assessment": {
            "risk_level": risk_level,
            "high_risk_count": high_cnt,
            "medium_risk_count": med_cnt,
            "anchor_lock_violations": anchor_violations,
            "alerts": alerts,
        },
        "netlist_diff": {
            "added_components": added_parts,
            "removed_components": removed_parts,
            "property_changes_count": len(changed_props),
            "pin_net_changes_count": len(pin_net_changes),
            "property_changes": changed_props[:80],
            "pin_net_changes": pin_net_changes[:120],
        },
        "pcb_diff": pcb_diff,
    }
    if zero_collateral_proof is not None:
        result["zero_collateral_proof"] = zero_collateral_proof

    if module_contracts_path is not None:
        from .module_contracts import analyze_contract_change_impact

        result["contract_impact"] = analyze_contract_change_impact(old_enet, new_enet, module_contracts_path)

    if eco_md_out is not None:
        eco_md_out.parent.mkdir(parents=True, exist_ok=True)
        eco_md_out.write_text(render_eco_markdown(result), encoding="utf-8")
        result["eco_markdown"] = str(eco_md_out.resolve())

    return result


def write_artwork_details(report_path, pcb, copper, conflicts, reference):
    """Render both inputs independently. A reference can never repair or change a verdict."""
    from .artwork_lvs import inspect
    from .evidence import sha
    from .lens import render_artwork_detail

    report_path = Path(report_path)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    panel = None
    result = {"files": [], "reference_status": "not supplied"}
    if reference is not None:
        result["reference_status"] = "unavailable"
        result["reference_hashes"] = reference.hashes
        if (
            not reference.issues
            and set(reference.copper_layers) == set(copper.layers)
            and (not pcb.vias or reference.drills)
        ):
            details, issues, other = inspect(pcb, reference)
            if other is not None:
                panel = other
                result["reference_status"] = "comparison only"
                result["reference_findings"] = [item["code"] for item in issues]
                result["reference_geometry"] = details["geometry_sha256"]
    for index, issue in enumerate(conflicts, 1):
        lid = issue.get("layer")
        if lid not in copper.layers or issue.get("x_mm") is None or "bbox_mm" not in issue:
            continue
        panels = [("A   Inspected artwork", copper)]
        if panel is not None:
            panels.append(("B   Reference artwork", panel))
        path = report_path.with_name(f"{report_path.stem}.copper-{index:03}.svg")
        svg = render_artwork_detail(pcb, issue, panels)
        path.write_bytes(svg.encode())
        issue["detail_svg"] = path.name
        issue["evidence"].append(path.name)
        result["files"].append({"name": path.name, "sha256": sha(path.read_bytes())})
    return result
