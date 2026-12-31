"""Production Fourth-Order Hardware Sign-Off, Ground-Stitch & Per-Layer Renderer (`v0.6.0`).

Distills battle-tested 4-layer industrial PCB sign-off checks into a 100% clean-room,
zero-dependency, parameterized Python engine for any EasyEDA Pro `.eprj3`, `.epro2`, or `.epcb2`:

  1. Gate S1 — RF 50-ohm Continuity & Zero-Stub Audit:
     Verifies RF microstrip traces (`ANT_*`, `RF_*`, or custom regex) maintain uniform target width
     and flags open-circuit side stubs (`> max_stub_mil`) that degrade GHz return loss.
  2. Gate S2 — 3W Parallel Long-Run Crosstalk Audit:
     Flags any distinct signal nets running parallel on the same layer for `>= min_parallel_mil`
     with edge-to-edge gap `< crosstalk_factor * max(w1, w2)`.
  3. Gate S3 — JLCPCB Free-Via & Green Solder-Mask Dam Gate:
     Enforces free-spec through-vias (`>= 24.0 / 12.0 mil` configurable) and flags sub-0.112 mm
     (`< 4.4 mil`) green solder-mask bridges between distinct-net SMD pads / vias.
  4. Gate S4 — Assembly-Grade 6-Point Silkscreen Audit:
     Checks `silk_over_pad`, `silk_over_via`, `silk_off_board`, `silk_flipped`, `silk_overlap`,
     and `silk_too_far` across all component designators.
  5. Gate S5 — Copper Pour Interlayer Anchor & Ground-Stitch Coverage:
     Verifies every `POUR` zone has interlayer stitching anchors (`0-via` floating pour detector),
     and provides `stitch_ground_vias()` to deterministically synthesize free-spec `24.2/12.1 mil`
     GND perimeter stitch vias + companion high-speed return vias with zero DRC collisions.
  6. Per-Layer 4-Panel SVG Inspection Sheet (`render_signoff_layers_svg`):
     Renders Top (L1), Inner1 (L2), Inner2 (L3), and Bottom (L4) with sign-off scorecard.
"""

from __future__ import annotations

import html
import math
import re
from pathlib import Path
from typing import Any

from .eprj3_parser import (
    ParsedPcb,
    PcbTrack,
    active_copper_layers,
    inset_board_polygon,
    load_project_docs,
    parse_pcb_from_docs,
    point_in_polygon,
)
from .pcb_audit import (
    DIFF_SUFFIX_PAIRS,
    RF_NET_RE,
    audit_part_standardization_p26,
    audit_placement_dfm_p21,
    audit_timing_groups,
    compute_diff_pair_body_coupling,
    detect_hv_nets,
    detect_isolated_domains,
    resolve_pcb_layer_roles,
)
from .pcb_metrics import (
    component_pad_bbox,
    estimate_silk_text_bbox,
    is_exempt_structural_component,
)
from .pcb_writer import PcbPatch, ViaSpec, write_pcb_patch

HIGH_SPEED_NET_RE = re.compile(
    r"(CLK|SCK|ETH_|RMII_|USB_(?!VBUS\b|5V\b|5V_|CC\d?\b|ID\b|PWR|EN\b|FLT\b)|USB\d+_D|TYPEC\d+_D[PNM]|CSI_|MIPI_|SDIO_|SDMMC\d*_|QSPI|QUADSPI|FLASH_C|FMC_|SDRAM_|SAI\d*_|I2S\d*_|CAN_|RS485_|485_|SPI\d*_|SWD|ANT_|_ANT$|RF_|HSE|OSC|XTAL)",
    re.IGNORECASE,
)
POWER_OR_GND_RE = re.compile(
    r"^(?:GND(?:I\d*|[_-].*)?|AGND|PGND|DGND|VSS\w*|AVSS\w*|DVSS\w*|"
    r"VCC.*|VDD.*|VPP.*|VBAT.*|VBUS.*|VIN.*|V_?ISO.*|USB_VBUS\w*|USB_5V\w*|"
    r"PWR\d*.*|\+?(?:1V2|1V5|1V8|2V5|3V3|3P3|5V0?|12V|24V|48V)(?:[_-].*)?)$",
    re.IGNORECASE,
)


def _rect_gap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    dx = max(0.0, max(a[0] - b[2], b[0] - a[2]))
    dy = max(0.0, max(a[1] - b[3], b[1] - a[3]))
    if dx > 0.0 and dy > 0.0:
        return math.hypot(dx, dy)
    if dx == 0.0 and dy == 0.0:
        ox = min(a[2], b[2]) - max(a[0], b[0])
        oy = min(a[3], b[3]) - max(a[1], b[1])
        return -min(ox, oy)
    return max(dx, dy)


def _seg_point_dist(x1: float, y1: float, x2: float, y2: float, px: float, py: float) -> float:
    dx, dy = x2 - x1, y2 - y1
    lsq = dx * dx + dy * dy
    if lsq <= 1e-9:
        return math.hypot(px - x1, py - y1)
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / lsq))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def _seg_len(t: PcbTrack) -> float:
    return math.hypot(t.x2 - t.x1, t.y2 - t.y1)


def _point_in_bbox(px: float, py: float, bb: tuple[float, float, float, float], pad: float = 0.0) -> bool:
    return (bb[0] - pad) <= px <= (bb[2] + pad) and (bb[1] - pad) <= py <= (bb[3] + pad)


def _point_in_polygon(px: float, py: float, poly: list[tuple[float, float]]) -> bool:
    """Ray-casting point-in-polygon test in mil coordinates (inclusive of small boundary tolerance)."""
    n = len(poly)
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = poly[i]
        xj, yj = poly[j]
        if _seg_point_dist(xj, yj, xi, yi, px, py) <= 0.5:
            return True
        if ((yi > py) != (yj > py)) and (px < (xj - xi) * (py - yi) / ((yj - yi) or 1e-12) + xi):
            inside = not inside
        j = i
    return inside


def _adjacent_reference_layer(
    pcb: ParsedPcb,
    track_layer_id: int,
    layer_roles: dict[int, str] | None = None,
) -> int | None:
    inner_cu = sorted(
        {lid for lid in pcb.layers if 15 <= lid <= 46}
        | {pr.layer_id for pr in pcb.pours if 15 <= pr.layer_id <= 46}
    )
    if inner_cu:
        roles = layer_roles or {}
        plane_set = {
            lid for lid, r in roles.items() if r in {"PLANE", "GND_PLANE", "PWR_PLANE"}
        }
        poured_lids = {pr.layer_id for pr in pcb.pours}
        if track_layer_id == 1:
            return inner_cu[0]
        if track_layer_id == 2:
            return inner_cu[-1]
        if track_layer_id in inner_cu:
            idx = inner_cu.index(track_layer_id)
            adj = [inner_cu[j] for j in (idx - 1, idx + 1) if 0 <= j < len(inner_cu)]
            # Prefer immediately adjacent explicit GND/PWR plane (with pour first) over adjacent signal layers
            for a in adj:
                if a in plane_set and a in poured_lids:
                    return a
            for a in adj:
                if a in plane_set:
                    return a
            for a in adj:
                if a in poured_lids:
                    return a
            return adj[0] if adj else None
        return None
    if track_layer_id == 1:
        return 2
    if track_layer_id == 2:
        return 1
    return None


def _has_reference_copper_at(pcb: ParsedPcb, ref_lid: int, px: float, py: float) -> bool:
    """Check whether point `(px, py)` on `ref_lid` has unbroken reference pour copper (not voided by cutouts/keepouts)."""
    for cx1, cy1, cx2, cy2 in pcb.cutouts:
        if cx1 <= px <= cx2 and cy1 <= py <= cy2:
            return False
    for reg in pcb.regions:
        if reg.layer_id in {ref_lid, 12} and any(pt.upper() in ("POUR", "COPPER", "PLANE", "ALL") for pt in reg.prohibit_types):
            if _point_in_bbox(px, py, reg.bbox):
                if len(reg.polygon) >= 3:
                    if _point_in_polygon(px, py, reg.polygon):
                        return False
                else:
                    return False
    for pr in pcb.pours:
        if pr.layer_id != ref_lid:
            continue
        if pr.net and not POWER_OR_GND_RE.match(pr.net):
            continue
        if not _point_in_bbox(px, py, pr.bbox, pad=0.5):
            continue
        if len(pr.polygon) >= 3:
            if _point_in_polygon(px, py, pr.polygon):
                return True
        else:
            return True
    return False


def _parallel_overlap_and_gap(t1: PcbTrack, t2: PcbTrack) -> tuple[float, float, tuple[float, float]] | None:
    """Return `(parallel_overlap_mil, edge_to_edge_gap_mil, midpoint)` if two tracks are nearly parallel."""
    dx1, dy1 = t1.x2 - t1.x1, t1.y2 - t1.y1
    dx2, dy2 = t2.x2 - t2.x1, t2.y2 - t2.y1
    l1 = math.hypot(dx1, dy1)
    l2 = math.hypot(dx2, dy2)
    if l1 < 30.0 or l2 < 30.0:
        return None
    ux, uy = dx1 / l1, dy1 / l1
    vx, vy = dx2 / l2, dy2 / l2
    cos_a = abs(ux * vx + uy * vy)
    if cos_a < 0.985:  # within ~10 deg of parallel
        return None

    # Project t2 endpoints onto t1's unit basis (u along t1, n perpendicular)
    nx, ny = -uy, ux
    p1_u = (t2.x1 - t1.x1) * ux + (t2.y1 - t1.y1) * uy
    p2_u = (t2.x2 - t1.x1) * ux + (t2.y2 - t1.y1) * uy
    u_lo = max(0.0, min(p1_u, p2_u))
    u_hi = min(l1, max(p1_u, p2_u))
    overlap = u_hi - u_lo
    if overlap <= 0.0:
        return None

    # Perpendicular centerline separation at overlap midpoint
    u_mid = 0.5 * (u_lo + u_hi)
    mx1, my1 = t1.x1 + u_mid * ux, t1.y1 + u_mid * uy
    p1_n = (t2.x1 - t1.x1) * nx + (t2.y1 - t1.y1) * ny
    p2_n = (t2.x2 - t1.x1) * nx + (t2.y2 - t1.y1) * ny
    perp_dist = 0.5 * (abs(p1_n) + abs(p2_n))
    edge_gap = perp_dist - 0.5 * (t1.width + t2.width)
    mx2 = mx1 + 0.5 * (p1_n + p2_n) * nx
    my2 = my1 + 0.5 * (p1_n + p2_n) * ny
    return overlap, edge_gap, (0.5 * (mx1 + mx2), 0.5 * (my1 + my2))


def audit_silkscreen_quality(
    pcb: ParsedPcb,
    *,
    board_margin_mil: float = 12.0,
    pad_clearance_mil: float = 4.0,
    via_clearance_mil: float = 3.0,
    max_comp_dist_mil: float = 120.0,
) -> dict[str, Any]:
    """Run assembly-grade 6-point silkscreen audit on all component designator labels."""
    bx1, by1, bx2, by2 = pcb.board_bbox
    comp_map = pcb.components

    # Collect pad boxes & via circles
    pad_boxes: list[tuple[float, float, float, float, int, str]] = []
    for des, comp in comp_map.items():
        for p in comp.pads:
            pad_boxes.append(
                (p.x - p.width / 2.0, p.y - p.height / 2.0, p.x + p.width / 2.0, p.y + p.height / 2.0, p.layer_id, des)
            )
    vias = [(v.x, v.y, v.via_d / 2.0 + via_clearance_mil) for v in pcb.vias]

    # Map designator text labels (layer 3 = TopSilk, layer 4 = BotSilk)
    des_silks = [s for s in pcb.silk_texts if s.text.strip() in comp_map and s.layer_id in {3, 4}]
    boxes: list[tuple[str, tuple[float, float, float, float], int, float, bool]] = []
    for s in des_silks:
        des = s.text.strip()
        tb = estimate_silk_text_bbox(
            s.x,
            s.y,
            des,
            float(s.font_size or 40.0),
            float(s.angle),
            str(getattr(s, "origin", "CENTER_MIDDLE") or "CENTER_MIDDLE"),
            mirror=bool(s.mirror),
        )
        boxes.append((des, tb, s.layer_id, float(s.angle), bool(s.mirror)))

    non_exempt_bodies: dict[int, list[tuple[str, tuple[float, float, float, float]]]] = {1: [], 2: []}
    from .pcb_metrics import component_body_bbox, component_silk_bbox

    for odes, ocomp in comp_map.items():
        if ocomp.layer_id in {1, 2} and not is_exempt_structural_component(ocomp):
            pb_o = component_pad_bbox(ocomp)
            bb_o = component_body_bbox(ocomp)
            sb_o = component_silk_bbox(ocomp)
            # Union of neighbor body + pad + silk envelopes for strict S4_SILK_OVER_BODY protection
            ub_o = (
                min(pb_o[0], bb_o[0], sb_o[0]),
                min(pb_o[1], bb_o[1], sb_o[1]),
                max(pb_o[2], bb_o[2], sb_o[2]),
                max(pb_o[3], bb_o[3], sb_o[3]),
            )
            non_exempt_bodies[ocomp.layer_id].append((odes, ub_o))

    over_pad: list[dict[str, Any]] = []
    over_via: list[dict[str, Any]] = []
    off_board: list[dict[str, Any]] = []
    flipped: list[dict[str, Any]] = []
    bottom_not_mirrored: list[dict[str, Any]] = []
    side_mismatch: list[dict[str, Any]] = []
    overlaps: list[dict[str, Any]] = []
    over_body: list[dict[str, Any]] = []
    too_far: list[dict[str, Any]] = []
    misattributed: list[dict[str, Any]] = []

    def _pt_bbox_dist(px: float, py: float, b: tuple[float, float, float, float]) -> float:
        dx = max(0.0, b[0] - px, px - b[2])
        dy = max(0.0, b[1] - py, py - b[3])
        return math.hypot(dx, dy)

    for idx, (des, tb, slid, ang, mirror) in enumerate(boxes):
        cx, cy = 0.5 * (tb[0] + tb[2]), 0.5 * (tb[1] + tb[3])
        copper_lid = 1 if slid == 3 else 2

        if tb[0] < bx1 + board_margin_mil or tb[2] > bx2 - board_margin_mil or tb[1] < by1 + board_margin_mil or tb[3] > by2 - board_margin_mil:
            off_board.append({"designator": des, "x": round(cx, 1), "y": round(cy, 1)})

        norm_ang = round(ang) % 360
        expected_mirror = slid == 4
        comp_side = int(comp_map[des].layer_id)
        expected_slid = 4 if comp_side == 2 else 3
        if slid != expected_slid:
            side_mismatch.append(
                {
                    "designator": des,
                    "component_layer_id": comp_side,
                    "silk_layer_id": slid,
                    "expected_silk_layer_id": expected_slid,
                    "x": round(cx, 1),
                    "y": round(cy, 1),
                }
            )
        if slid == 4 and not mirror:
            bottom_not_mirrored.append({"designator": des, "layer_id": slid, "mirror": mirror, "x": round(cx, 1), "y": round(cy, 1)})
        if norm_ang not in (0, 90) or (mirror != expected_mirror):
            flipped.append({"designator": des, "angle": norm_ang, "mirror": mirror, "x": round(cx, 1), "y": round(cy, 1)})

        for px1, py1, px2, py2, plid, pdes in pad_boxes:
            if plid in {copper_lid, 12} and _rect_gap(tb, (px1, py1, px2, py2)) < pad_clearance_mil:
                over_pad.append({"designator": des, "hit_component": pdes, "x": round(cx, 1), "y": round(cy, 1)})
                break

        for vx, vy, vr in vias:
            near_x = min(max(vx, tb[0]), tb[2])
            near_y = min(max(vy, tb[1]), tb[3])
            if math.hypot(vx - near_x, vy - near_y) < vr:
                over_via.append({"designator": des, "via_xy": [round(vx, 1), round(vy, 1)], "x": round(cx, 1), "y": round(cy, 1)})
                break

        comp = comp_map[des]
        dist_own = _rect_gap(tb, comp.bbox)
        if dist_own > max_comp_dist_mil:
            too_far.append({"designator": des, "gap_mil": round(dist_own, 1), "x": round(cx, 1), "y": round(cy, 1)})

        # Gate S4.7 — Own-span attribution check: catch labels shifted onto a neighbor's head (e.g., C72 riding on C71)
        ob = comp.bbox
        inside_own = ob[0] <= cx <= ob[2] and ob[1] <= cy <= ob[3]
        in_own_span = (ob[0] - 6.0 <= cx <= ob[2] + 6.0) or (ob[1] - 6.0 <= cy <= ob[3] + 6.0)
        if not inside_own and not in_own_span:
            d_own_center = _pt_bbox_dist(cx, cy, ob)
            nearest_other: str | None = None
            nearest_d = float("inf")
            for odes, ocomp in comp_map.items():
                if odes == des or ocomp.layer_id != comp.layer_id:
                    continue
                d_o = _pt_bbox_dist(cx, cy, ocomp.bbox)
                if d_o < nearest_d:
                    nearest_d = d_o
                    nearest_other = odes
            if nearest_other is not None and nearest_d + 6.0 < d_own_center:
                misattributed.append(
                    {
                        "designator": des,
                        "riding_on": nearest_other,
                        "dist_own_mil": round(d_own_center, 1),
                        "dist_other_mil": round(nearest_d, 1),
                        "x": round(cx, 1),
                        "y": round(cy, 1),
                    }
                )

        for jdx in range(idx + 1, len(boxes)):
            odes, otb, oslid, _, _ = boxes[jdx]
            if oslid == slid and odes != des and _rect_gap(tb, otb) < 2.0:
                overlaps.append({"pair": [des, odes], "silk_layer_id": slid, "x": round(cx, 1), "y": round(cy, 1)})

        for odes, opb in non_exempt_bodies.get(copper_lid, ()):
            if odes == des:
                continue
            g_ob = _rect_gap(tb, opb)
            if g_ob < -0.05:
                over_body.append(
                    {
                        "designator": des,
                        "hit_component": odes,
                        "silk_layer_id": slid,
                        "overlap_mil": round(-g_ob, 2),
                        "x": round(cx, 1),
                        "y": round(cy, 1),
                    }
                )
                break

    # Also catch non-designator visible Bottom Silkscreen (layerId=4) text left unmirrored
    seen_bm = {(r["designator"], round(r["x"], 1), round(r["y"], 1)) for r in bottom_not_mirrored}
    for s_all in pcb.silk_texts:
        txt_all = s_all.text.strip()
        if s_all.layer_id == 4 and txt_all and not s_all.mirror:
            key_bm = (txt_all, round(s_all.x, 1), round(s_all.y, 1))
            if key_bm not in seen_bm:
                seen_bm.add(key_bm)
                bottom_not_mirrored.append({"designator": txt_all, "layer_id": 4, "mirror": False, "x": round(s_all.x, 1), "y": round(s_all.y, 1)})

    # Wave 7.7: Standalone functional `STRING` silkscreen checks (distinct from component designator counts)
    fab_placeholder_re = re.compile(r"^JLC(?:JLC)+$", re.IGNORECASE)
    string_boxes: list[tuple[str, tuple[float, float, float, float], int]] = []
    outside_board_legends = 0
    for s_str in pcb.silk_texts:
        txt_s = s_str.text.strip()
        if not txt_s or txt_s in comp_map or s_str.layer_id not in {3, 4}:
            continue
        if fab_placeholder_re.match(txt_s):
            continue
        tb_s = estimate_silk_text_bbox(
            s_str.x,
            s_str.y,
            txt_s,
            float(s_str.font_size or 40.0),
            float(s_str.angle),
            str(getattr(s_str, "origin", "CENTER_MIDDLE") or "CENTER_MIDDLE"),
            mirror=bool(s_str.mirror),
        )
        scx, scy = 0.5 * (tb_s[0] + tb_s[2]), 0.5 * (tb_s[1] + tb_s[3])
        if not (bx1 <= scx <= bx2 and by1 <= scy <= by2):
            outside_board_legends += 1
            continue
        string_boxes.append((txt_s, tb_s, int(s_str.layer_id)))

    string_over_pad: list[dict[str, Any]] = []
    string_over_via: list[dict[str, Any]] = []
    string_over_silk: list[dict[str, Any]] = []
    string_over_body: list[dict[str, Any]] = []
    str_vias = [(v.x, v.y, v.via_d / 2.0 + 1.0) for v in (*pcb.vias, *pcb.footprint_vias)]
    for sidx, (stxt, stb, slid_s) in enumerate(string_boxes):
        scx, scy = 0.5 * (stb[0] + stb[2]), 0.5 * (stb[1] + stb[3])
        cl_s = 1 if slid_s == 3 else 2
        for px1, py1, px2, py2, plid, pdes in pad_boxes:
            if plid in {cl_s, 12} and pdes in comp_map and not is_exempt_structural_component(comp_map[pdes]):
                gp_s = _rect_gap(stb, (px1, py1, px2, py2))
                if gp_s < -0.05:
                    string_over_pad.append({"text": stxt, "hit_component": pdes, "silk_layer_id": slid_s, "overlap_mil": round(-gp_s, 2), "x": round(scx, 1), "y": round(scy, 1)})
                    break
        for vx, vy, vr in str_vias:
            nx = min(max(vx, stb[0]), stb[2])
            ny = min(max(vy, stb[1]), stb[3])
            if math.hypot(vx - nx, vy - ny) < vr:
                string_over_via.append({"text": stxt, "via_xy": [round(vx, 1), round(vy, 1)], "silk_layer_id": slid_s, "x": round(scx, 1), "y": round(scy, 1)})
                break
        for odes, opb in non_exempt_bodies.get(cl_s, ()):
            g_sb = _rect_gap(stb, opb)
            if g_sb < -0.05:
                string_over_body.append({"text": stxt, "hit_component": odes, "silk_layer_id": slid_s, "overlap_mil": round(-g_sb, 2), "x": round(scx, 1), "y": round(scy, 1)})
                break
        for oidx in range(sidx + 1, len(string_boxes)):
            otxt, otb, oslid = string_boxes[oidx]
            if oslid == slid_s and _rect_gap(stb, otb) < -0.05:
                string_over_silk.append({"pair": [stxt, otxt], "other_kind": "string", "silk_layer_id": slid_s, "x": round(scx, 1), "y": round(scy, 1)})
        for dtxt, dtb, dslid, _, _ in boxes:
            if dslid == slid_s and _rect_gap(stb, dtb) < -0.05:
                string_over_silk.append({"pair": [stxt, dtxt], "other_kind": "designator", "silk_layer_id": slid_s, "x": round(scx, 1), "y": round(scy, 1)})

    string_total_issues = len(string_over_pad) + len(string_over_via) + len(string_over_silk) + len(string_over_body)
    total_issues = (
        len(over_pad)
        + len(over_via)
        + len(off_board)
        + len(flipped)
        + len(bottom_not_mirrored)
        + len(side_mismatch)
        + len(overlaps)
        + len(over_body)
        + len(too_far)
        + len(misattributed)
        + string_total_issues
    )
    return {
        "checked_designators": len(boxes),
        "checked_strings": len(string_boxes),
        "outside_board_legends": outside_board_legends,
        "total_issues": total_issues,
        "string_total_issues": string_total_issues,
        "silk_over_pad": over_pad,
        "silk_over_via": over_via,
        "silk_off_board": off_board,
        "silk_flipped": flipped,
        "silk_bottom_not_mirrored": bottom_not_mirrored,
        "silk_side_mismatch": side_mismatch,
        "silk_overlap": overlaps,
        "silk_text_overlap": overlaps,
        "silk_over_body": over_body,
        "silk_text_over_other_body": over_body,
        "silk_too_far": too_far,
        "silk_misattributed": misattributed,
        "string_over_pad": string_over_pad,
        "string_over_via": string_over_via,
        "string_over_silk": string_over_silk,
        "string_over_body": string_over_body,
    }


def audit_via_wall_antipad_slots(
    pcb: ParsedPcb,
    *,
    min_drill_wall_mil: float = 10.0,
    warn_drill_wall_mil: float = 14.0,
    antipad_clear_mil: float = 9.0,
    max_slot_span_mil: float = 240.0,
    hs_max_slot_span_mil: float = 160.0,
) -> dict[str, Any]:
    """Audit dense via rows for fab drill-wall violations and merged inner-plane anti-pad 'Swiss-cheese' slots (`v3.9`).

    Checks:
      1. Different-net via hole-to-hole wall clearance (`< 10 mil / 0.254 mm` fab error; `< 14 mil` warning).
      2. Connected clusters of non-GND vias whose inner-plane anti-pads overlap (`c-c < (d1+d2)/2 + 2*antipad_clear_mil`),
         flagging continuous plane slots exceeding `max_slot_span_mil` (or `hs_max_slot_span_mil` when touching high-speed nets).
    """
    gnd_names = {"GND", "AGND", "PGND", "DGND", "VSS", "VSSA", "AVSS", "DVSS"}
    vias = list(pcb.vias)
    n = len(vias)
    drill_wall_errors: list[dict[str, Any]] = []
    drill_wall_warnings: list[dict[str, Any]] = []

    non_gnd_idx = [i for i, v in enumerate(vias) if (v.net or "").strip().upper() not in gnd_names]
    parent = {i: i for i in non_gnd_idx}

    def _find(a: int) -> int:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[rb] = ra

    # Spatial grid acceleration (50 mil cell)
    cell = 50.0
    grid: dict[tuple[int, int], list[int]] = {}
    for i, v in enumerate(vias):
        grid.setdefault((int(math.floor(v.x / cell)), int(math.floor(v.y / cell))), []).append(i)

    seen_pairs: set[tuple[int, int]] = set()
    for i, v1 in enumerate(vias):
        gx, gy = int(math.floor(v1.x / cell)), int(math.floor(v1.y / cell))
        n1 = (v1.net or "").strip().upper()
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for j in grid.get((gx + dx, gy + dy), ()):
                    if j <= i:
                        continue
                    pk = (i, j)
                    if pk in seen_pairs:
                        continue
                    seen_pairs.add(pk)
                    v2 = vias[j]
                    n2 = (v2.net or "").strip().upper()
                    dist = math.hypot(v1.x - v2.x, v1.y - v2.y)
                    if n1 != n2:
                        wall = dist - 0.5 * (v1.hole_d + v2.hole_d)
                        if wall < min_drill_wall_mil - 0.05:
                            drill_wall_errors.append(
                                {
                                    "nets": [v1.net or "-", v2.net or "-"],
                                    "wall_mil": round(wall, 2),
                                    "wall_mm": round(wall * 0.0254, 3),
                                    "center_dist_mil": round(dist, 2),
                                    "x": round(0.5 * (v1.x + v2.x), 1),
                                    "y": round(0.5 * (v1.y + v2.y), 1),
                                }
                            )
                        elif wall < warn_drill_wall_mil - 0.05:
                            drill_wall_warnings.append(
                                {
                                    "nets": [v1.net or "-", v2.net or "-"],
                                    "wall_mil": round(wall, 2),
                                    "wall_mm": round(wall * 0.0254, 3),
                                    "center_dist_mil": round(dist, 2),
                                    "x": round(0.5 * (v1.x + v2.x), 1),
                                    "y": round(0.5 * (v1.y + v2.y), 1),
                                }
                            )
                    if i in parent and j in parent:
                        merge_thresh = 0.5 * (v1.via_d + v2.via_d) + 2.0 * antipad_clear_mil
                        if dist < merge_thresh:
                            _union(i, j)

    clusters: dict[int, list[int]] = {}
    for i in non_gnd_idx:
        clusters.setdefault(_find(i), []).append(i)

    via_wall_hs_re = re.compile(
        r"(?:CLK|HSE|XTAL|ETH|RMII|MIPI|CSI|DSI|USB|4G_D|SPI\d*_|QSPI|SDMMC|SDIO|DDR|RF|ANT)",
        re.IGNORECASE,
    )
    slot_warnings: list[dict[str, Any]] = []
    max_observed_slot_mil = 0.0
    for members in clusters.values():
        if len(members) < 3:
            continue
        xs = [vias[i].x for i in members]
        ys = [vias[i].y for i in members]
        max_vd = max(vias[i].via_d for i in members)
        pad_ext = max_vd + 2.0 * antipad_clear_mil
        span_x = (max(xs) - min(xs)) + pad_ext
        span_y = (max(ys) - min(ys)) + pad_ext
        span_mil = max(span_x, span_y)
        if span_mil > max_observed_slot_mil:
            max_observed_slot_mil = span_mil
        nets = sorted({(vias[i].net or "").strip() for i in members if (vias[i].net or "").strip()})
        has_hs = any(via_wall_hs_re.search(nm) for nm in nets)
        thresh = hs_max_slot_span_mil if has_hs else max_slot_span_mil
        if span_mil >= thresh:
            slot_warnings.append(
                {
                    "via_count": len(members),
                    "span_mil": round(span_mil, 1),
                    "span_mm": round(span_mil * 0.0254, 2),
                    "has_high_speed": has_hs,
                    "nets": nets[:8],
                    "x": round(0.5 * (min(xs) + max(xs)), 1),
                    "y": round(0.5 * (min(ys) + max(ys)), 1),
                }
            )

    slot_warnings.sort(key=lambda s: -s["span_mil"])
    return {
        "vias_checked": n,
        "drill_wall_errors": drill_wall_errors,
        "drill_wall_warnings": drill_wall_warnings,
        "antipad_slot_warnings": slot_warnings,
        "max_slot_span_mil": round(max_observed_slot_mil, 1),
        "max_slot_span_mm": round(max_observed_slot_mil * 0.0254, 2),
    }


def compute_series_bus_paths(pcb: ParsedPcb) -> list[dict[str, Any]]:
    """Trace high-speed nets bridged by 2-pin series damping resistors (e.g. `SDIO_CLK_P4 -> R23 -> SDIO_CLK`)."""
    len_by_net: dict[str, float] = {}
    for t in pcb.tracks:
        if t.net:
            len_by_net[t.net] = len_by_net.get(t.net, 0.0) + _seg_len(t)

    paths: list[dict[str, Any]] = []
    for des, comp in sorted(pcb.components.items()):
        if not re.match(r"^R\d+$", des.upper()) or len(comp.pads) != 2:
            continue
        n0 = (comp.pads[0].net or "").strip()
        n1 = (comp.pads[1].net or "").strip()
        if not n0 or not n1 or n0 == n1:
            continue
        if POWER_OR_GND_RE.match(n0) or POWER_OR_GND_RE.match(n1):
            continue
        if not (HIGH_SPEED_NET_RE.search(n0) or HIGH_SPEED_NET_RE.search(n1)):
            continue
        # Require common stem (e.g. SDIO_CLK* / CLK* / FLASH_*) or both matching high-speed bus tokens
        t0 = re.split(r"[_-]", n0.upper())[0]
        t1 = re.split(r"[_-]", n1.upper())[0]
        if t0 != t1 and not (HIGH_SPEED_NET_RE.search(n0) and HIGH_SPEED_NET_RE.search(n1)):
            continue
        l0 = round(len_by_net.get(n0, 0.0), 2)
        l1 = round(len_by_net.get(n1, 0.0), 2)
        paths.append(
            {
                "series_part": des,
                "nets": [n0, n1],
                "segment_lengths_mil": {n0: l0, n1: l1},
                "total_length_mil": round(l0 + l1, 2),
                "incomplete": (l0 > 0.0) != (l1 > 0.0),
                "x": round(comp.x, 1),
                "y": round(comp.y, 1),
            }
        )
    return paths


def run_production_signoff(
    pcb: ParsedPcb,
    *,
    rf_target_width_mil: float | None = None,
    rf_max_stub_mil: float = 18.0,
    crosstalk_min_parallel_mil: float = 250.0,
    crosstalk_w_factor: float = 3.0,
    min_free_via_diam_mil: float | None = None,
    min_free_via_drill_mil: float | None = None,
    min_soldermask_dam_mil: float = 4.4,
    hv_clearance_mil: float = 100.0,
    max_decap_loop_mil: float = 650.0,
    mipi_max_intra_skew_mil: float = 10.0,
    stackup_roles: dict[int | str, str] | None = None,
    diff_pairs: list[Any] | None = None,
    timing_groups: list[dict[str, Any]] | None = None,
    strict_3d: bool = False,
) -> dict[str, Any]:
    """Execute the fourth-order hardware sign-off suite (including 6–12L stackup roles, diff-pair coupling & timing groups)."""
    resolved_layer_roles = resolve_pcb_layer_roles(pcb, stackup_roles=stackup_roles)
    findings: list[dict[str, Any]] = []

    def add(
        gate: str,
        severity: str,
        item: str,
        x: float,
        y: float,
        msg: str,
        fix: str,
        *,
        code: str | None = None,
    ) -> None:
        row: dict[str, Any] = {
            "gate": gate,
            "severity": severity,
            "item": item,
            "x": round(x, 1),
            "y": round(y, 1),
            "msg": msg,
            "fix": fix,
        }
        if code:
            row["code"] = code
        findings.append(row)

    # --- Gate S1: RF 50-ohm Continuity, Zero-Via, Zero-Stub, Crystal Zero-Via & Copper-Cutout Audit ---
    rf_nets = sorted(n for n in pcb.nets if n and RF_NET_RE.search(n))
    rf_stub_count = 0
    rf_width_issues = 0
    rf_via_count = 0
    for net in rf_nets:
        rf_vias = [v for v in pcb.vias if v.net == net]
        for rv in rf_vias:
            rf_via_count += 1
            add(
                "S1_RF_SIGNAL_VIA",
                "error",
                f"VIA({net})",
                rv.x,
                rv.y,
                f"RF feed net '{net}' has a signal layer-transition via at ({rv.x:.1f}, {rv.y:.1f}) mil (impedance discontinuity).",
                f"Route '{net}' entirely on outer L1 microstrip with zero signal vias.",
                code="RF_VIA",
            )
        ntracks = [t for t in pcb.tracks if t.net == net]
        if not ntracks:
            continue
        widths = sorted({round(t.width, 1) for t in ntracks})
        if rf_target_width_mil is not None:
            for t in ntracks:
                if abs(t.width - rf_target_width_mil) > 1.5:
                    rf_width_issues += 1
                    add(
                        "S1_RF_WIDTH_MISMATCH",
                        "error",
                        f"{net} ({t.width:.1f} mil)",
                        0.5 * (t.x1 + t.x2),
                        0.5 * (t.y1 + t.y2),
                        f"RF net '{net}' trace width {t.width:.1f} mil deviates from 50-ohm target {rf_target_width_mil:.1f} mil.",
                        f"Set entire RF microstrip on '{net}' to {rf_target_width_mil:.1f} mil with continuous GND reference.",
                    )
                    break
        elif len(widths) > 1 and (max(widths) - min(widths)) > 2.5:
            rf_width_issues += 1
            t0 = ntracks[0]
            add(
                "S1_RF_WIDTH_DISCONTINUITY",
                "warning",
                f"{net} ({widths})",
                0.5 * (t0.x1 + t0.x2),
                0.5 * (t0.y1 + t0.y2),
                f"RF net '{net}' has mixed widths {widths} mil causing impedance reflections.",
                "Unify all segments on this RF path to a single calculated 50-ohm width.",
            )

        # Open-circuit T-stub detection: endpoint with degree 1 that does not land on any component pad or via
        pad_pts = [
            (p.x, p.y)
            for c in pcb.components.values()
            for p in c.pads
            if p.net == net
        ]
        via_pts = [(v.x, v.y) for v in pcb.vias if v.net == net]
        anchors = pad_pts + via_pts

        def _snap_pt(x: float, y: float) -> tuple[int, int]:
            return (int(round(x / 4.0)), int(round(y / 4.0)))

        deg: dict[tuple[int, int], int] = {}
        for t in ntracks:
            p1 = _snap_pt(t.x1, t.y1)
            p2 = _snap_pt(t.x2, t.y2)
            deg[p1] = deg.get(p1, 0) + 1
            deg[p2] = deg.get(p2, 0) + 1

        for t in ntracks:
            tlen = _seg_len(t)
            if tlen < rf_max_stub_mil:
                continue
            for ex, ey in ((t.x1, t.y1), (t.x2, t.y2)):
                if deg.get(_snap_pt(ex, ey), 0) == 1:
                    near_anchor = any(math.hypot(ex - ax, ey - ay) <= 18.0 for ax, ay in anchors)
                    if not near_anchor:
                        rf_stub_count += 1
                        add(
                            "S1_RF_OPEN_STUB",
                            "error",
                            f"{net} ({tlen:.1f} mil stub)",
                            ex,
                            ey,
                            f"RF net '{net}' has an unanchored {tlen:.1f} mil open-circuit stub (> {rf_max_stub_mil:.0f} mil).",
                            "Mount shunt Pi-matching/DNP caps coaxially inline on the 50-ohm line and remove side stubs.",
                        )

    # A7-04: Passive crystal oscillation nets MUST have zero signal vias
    from .pcb_metrics import discover_crystal_clusters

    xtal_sig_nets: set[str] = set()
    for cl_x in discover_crystal_clusters(pcb):
        if cl_x.get("kind") != "passive_pi_sandwich":
            continue
        for k_xn in ("net_a", "net_b", "ic_net_a", "ic_net_b"):
            xn = cl_x.get(k_xn)
            if xn:
                xtal_sig_nets.add(str(xn))
    clock_via_count = 0
    for v_ck in pcb.vias:
        if v_ck.net and v_ck.net in xtal_sig_nets:
            clock_via_count += 1
            add(
                "S1_CLOCK_SIGNAL_VIA",
                "error",
                f"VIA({v_ck.net})",
                v_ck.x,
                v_ck.y,
                f"Passive crystal oscillation net '{v_ck.net}' contains a signal via at ({v_ck.x:.1f}, {v_ck.y:.1f}) mil.",
                f"Route crystal net '{v_ck.net}' strictly on same surface layer with zero signal vias.",
                code="CLOCK_VIA",
            )

    # A9-08 / Wave 7.2: Native 11.8 mil (0.3 mm) board cutout & footprint slot/hole guardrail
    # (catches tracks, vias, and foreign component pads violating EasyEDA Pro V4.1.128 Slot Region rules)
    from .pcb_metrics import NATIVE_SLOT_CLEARANCE_MIL, audit_slot_clearances

    slot_hits_s1 = audit_slot_clearances(pcb, min_clearance_mil=NATIVE_SLOT_CLEARANCE_MIL)
    copper_cutout_count = len(slot_hits_s1)
    slot_clearance_count = 0
    for idx_sh, sh in enumerate(slot_hits_s1):
        is_crossing = bool(sh.get("crossing"))
        sh_kind = str(sh.get("kind") or "")
        if sh_kind == "pad_slot":
            slot_clearance_count += 1
            if idx_sh < 12:
                add(
                    "S1_PAD_SLOT_CLEARANCE",
                    "error",
                    str(sh["item"]),
                    float(sh["x"]),
                    float(sh["y"]),
                    (
                        f"Foreign component pad '{sh['item']}' is {sh['gap_mil']:.2f} mil from {sh['hole_id']} "
                        f"(< {sh['required_mil']:.1f} mil EasyEDA Pro native slot/hole rule)."
                    ),
                    f"Move component away from {sh['hole_id']} so all foreign pads clear >= {sh['required_mil']:.1f} mil.",
                    code="PAD_SLOT_CLEARANCE",
                )
        elif is_crossing and sh["hole_kind"] == "cutout":
            if idx_sh < 12:
                add(
                    "S1_COPPER_OVER_CUTOUT",
                    "error",
                    str(sh["item"]),
                    float(sh["x"]),
                    float(sh["y"]),
                    f"{sh_kind} '{sh['item']}' crosses milled board cutout {sh['hole_id']} at ({sh['x']:.1f}, {sh['y']:.1f}) mil.",
                    f"Reroute '{sh['item']}' cleanly around {sh['hole_id']} with >= {sh['required_mil']:.1f} mil clearance.",
                    code="COPPER_CUTOUT",
                )
        else:
            slot_clearance_count += 1
            if idx_sh < 12:
                add(
                    "S1_SLOT_CLEARANCE",
                    "error",
                    str(sh["item"]),
                    float(sh["x"]),
                    float(sh["y"]),
                    (
                        f"{sh_kind} '{sh['item']}' is {sh['gap_mil']:.2f} mil from {sh['hole_id']} "
                        f"(< {sh['required_mil']:.1f} mil EasyEDA Pro native slot/hole rule)."
                    ),
                    f"Shift '{sh['item']}' clear of {sh['hole_id']} by >= {sh['required_mil']:.1f} mil.",
                    code="SLOT_CLEARANCE",
                )

    # --- Gate S2: 3W Parallel Long-Run Crosstalk Audit ---
    sig_tracks = [
        t for t in pcb.tracks
        if t.net and not POWER_OR_GND_RE.match(t.net) and _seg_len(t) >= 80.0
    ]
    crosstalk_pairs_seen: set[tuple[str, str, int]] = set()
    crosstalk_count = 0
    for i in range(len(sig_tracks)):
        t1 = sig_tracks[i]
        for j in range(i + 1, len(sig_tracks)):
            t2 = sig_tracks[j]
            if t1.layer_id != t2.layer_id or t1.net == t2.net:
                continue
            # Skip intentional differential pair siblings (same prefix ending in P/N, DP/DM, A/B, H/L)
            n1u, n2u = t1.net.upper(), t2.net.upper()
            if len(n1u) >= 3 and n1u[:-1] == n2u[:-1] and {n1u[-1], n2u[-1]} in ({"P", "N"}, {"A", "B"}, {"H", "L"}):
                continue
            if len(n1u) >= 4 and n1u[:-2] == n2u[:-2] and {n1u[-2:], n2u[-2:]} in ({"DP", "DN"}, {"DP", "DM"}):
                continue
            res = _parallel_overlap_and_gap(t1, t2)
            if res is None:
                continue
            overlap, edge_gap, (mx, my) = res
            req_gap = crosstalk_w_factor * max(t1.width, t2.width)
            if overlap >= crosstalk_min_parallel_mil and edge_gap < req_gap:
                pair_key = (min(t1.net, t2.net), max(t1.net, t2.net), t1.layer_id)
                if pair_key not in crosstalk_pairs_seen:
                    crosstalk_pairs_seen.add(pair_key)
                    crosstalk_count += 1
                    add(
                        "S2_3W_CROSSTALK",
                        "warning",
                        f"{t1.net} <-> {t2.net} (L{t1.layer_id})",
                        mx,
                        my,
                        f"Parallel run {overlap:.0f} mil with edge gap {edge_gap:.1f} mil (< {crosstalk_w_factor:.1f}W = {req_gap:.1f} mil).",
                        f"Separate '{t1.net}' and '{t2.net}' to >= {req_gap:.1f} mil or route orthogonally on an adjacent layer.",
                    )

    # --- Gate S3: JLCPCB Free-Via & Green Solder-Mask Dam Gate ---
    # JLCPCB process tiers: 2-4L free floor = 0.60/0.30 mm (23.6/11.8 mil); 6-20L standard floor = 0.35/0.20 mm (13.5/7.8 mil).
    cu_layer_count = len({lid for lid in pcb.layers if lid in {1, 2} or 15 <= lid <= 46})
    eff_via_diam = min_free_via_diam_mil if min_free_via_diam_mil is not None else (13.5 if cu_layer_count >= 6 else 23.6)
    eff_via_drill = min_free_via_drill_mil if min_free_via_drill_mil is not None else (7.8 if cu_layer_count >= 6 else 11.8)
    sub_free_vias = [
        v for v in pcb.vias
        if v.via_d < eff_via_diam or v.hole_d < eff_via_drill
    ]
    for v in sub_free_vias[:5]:
        add(
            "S3_PAID_MICROVIA",
            "error",
            f"VIA({v.net}) {v.via_d:.1f}/{v.hole_d:.1f}mil",
            v.x,
            v.y,
            f"Via on '{v.net}' ({v.via_d:.1f}/{v.hole_d:.1f} mil) is below JLCPCB {cu_layer_count}L standard floor ({eff_via_diam:.1f}/{eff_via_drill:.1f} mil).",
            "Upsize via to >= 14/8 mil (6-20L) or >= 24.2/12.1 mil (2-4L) to avoid paid microvia surcharges.",
        )

    # Detect mutually-exclusive 0-ohm RF V-switch resistor pairs (two 2-pin 0-ohm resistors sharing an
    # intentionally overlapping common pad on the exact same net for zero-stub antenna switching, e.g. R1/R2).
    rf_vswitch_pairs: set[tuple[str, str]] = set()
    zero_r_comps = [
        (des, c)
        for des, c in pcb.components.items()
        if re.match(r"^R\d+$", des, re.IGNORECASE)
        and len(c.pads) == 2
        and (
            re.search(r"(?:^|\b)0(?:\.0+)?\s*(?:Ω|OHM|R)?(?:\b|$)", (c.value or "").strip(), re.IGNORECASE)
            or re.search(r"0R0|0RL|0000", (c.mpn or "").upper())
        )
    ]
    for a_i in range(len(zero_r_comps)):
        da, ca = zero_r_comps[a_i]
        for b_i in range(a_i + 1, len(zero_r_comps)):
            db, cb = zero_r_comps[b_i]
            if ca.layer_id != cb.layer_id:
                continue
            shared_overlap = any(
                pa.net and pa.net == pb.net and math.hypot(pa.x - pb.x, pa.y - pb.y) < 4.0
                for pa in ca.pads
                for pb in cb.pads
            )
            if shared_overlap:
                rf_vswitch_pairs.add((da, db))
                rf_vswitch_pairs.add((db, da))

    # Solder-mask dam check across distinct-net SMD pads on same surface layer (inter-component bridges)
    smd_pads = [
        (des, p)
        for des, c in pcb.components.items()
        for p in c.pads
        if p.layer_id in {1, 2} and p.hole_d <= 0.1
    ]
    dam_violations = 0
    for i in range(len(smd_pads)):
        d1, p1 = smd_pads[i]
        b1 = (p1.x - p1.width / 2.0, p1.y - p1.height / 2.0, p1.x + p1.width / 2.0, p1.y + p1.height / 2.0)
        for j in range(i + 1, len(smd_pads)):
            d2, p2 = smd_pads[j]
            if d1 == d2 or p1.layer_id != p2.layer_id or (d1, d2) in rf_vswitch_pairs:
                continue
            if p1.net and p1.net == p2.net:
                continue
            b2 = (p2.x - p2.width / 2.0, p2.y - p2.height / 2.0, p2.x + p2.width / 2.0, p2.y + p2.height / 2.0)
            gap = _rect_gap(b1, b2)
            if 0.0 <= gap < min_soldermask_dam_mil:
                dam_violations += 1
                if dam_violations <= 5:
                    add(
                        "S3_SOLDERMASK_DAM",
                        "error",
                        f"{d1}.{p1.num} <-> {d2}.{p2.num}",
                        0.5 * (p1.x + p2.x),
                        0.5 * (p1.y + p2.y),
                        f"Inter-component SMD pad gap {gap:.2f} mil (< {min_soldermask_dam_mil:.1f} mil / 0.112 mm green solder-mask dam minimum).",
                        "Increase component spacing so distinct-net pads keep >= 6.0 mil solder-mask web.",
                    )

    # --- Gate S4: Silkscreen 6-Point Assembly Audit ---
    silk_rep = audit_silkscreen_quality(pcb)
    for item in silk_rep["silk_over_pad"][:5]:
        add(
            "S4_SILK_OVER_PAD",
            "error",
            item["designator"],
            item["x"],
            item["y"],
            f"Designator '{item['designator']}' overlaps SMD/THT pad of {item['hit_component']} (ink causes solder-wetting defects).",
            "Run `agent-eda pcb-silk` to relocate designators cleanly outside all pad & via halos.",
        )
    for item in silk_rep["silk_over_via"][:5]:
        add(
            "S4_SILK_OVER_VIA",
            "warning",
            item["designator"],
            item["x"],
            item["y"],
            f"Designator '{item['designator']}' overlaps via drill halo at {item['via_xy']}.",
            "Run `agent-eda pcb-silk` to clear all via holes for crisp assembly legibility.",
        )
    for item in silk_rep["silk_off_board"][:5]:
        add(
            "S4_SILK_OFF_BOARD",
            "error",
            item["designator"],
            item["x"],
            item["y"],
            f"Designator '{item['designator']}' extends outside board edge margin.",
            "Run `agent-eda pcb-silk` to pull silkscreen safely inside the board outline.",
        )
    for item in silk_rep["silk_overlap"][:5]:
        add(
            "S4_SILK_OVER_SILK",
            "warning",
            f"{item['pair'][0]} / {item['pair'][1]}",
            item["x"],
            item["y"],
            f"Designators {item['pair'][0]} and {item['pair'][1]} collide on the same silkscreen layer.",
            "Relocate colliding designators cleanly (e.g. via `pcb-ruler place_array` or explicit `draw-pcb` silk coordinates).",
            code="SILK_OVER_SILK",
        )
    for item in silk_rep.get("silk_bottom_not_mirrored", [])[:8]:
        add(
            "S4_BOTTOM_SILK_NOT_MIRRORED",
            "error",
            item["designator"],
            item["x"],
            item["y"],
            f"Bottom silkscreen '{item['designator']}' (layerId=4) has mirror=false and will print mirrored backwards.",
            "Set mirror=true on all Bottom Silkscreen (layerId=4) designators and strings (auto-fixed on flip in Wave 7.5).",
            code="BOTTOM_SILK_NOT_MIRRORED",
        )
    for item in silk_rep.get("silk_side_mismatch", [])[:8]:
        add(
            "S4_SILK_SIDE_MISMATCH",
            "error",
            item["designator"],
            item["x"],
            item["y"],
            (
                f"Designator '{item['designator']}' silkscreen is on layer {item['silk_layer_id']} "
                f"but component sits on layer {item['component_layer_id']} (expected silk layer {item['expected_silk_layer_id']})."
            ),
            "Move the Designator silkscreen to match the component side (Top L1 -> L3 unmirrored, Bottom L2 -> L4 mirrored).",
            code="SILK_SIDE_MISMATCH",
        )
    for item in silk_rep.get("silk_over_body", [])[:5]:
        add(
            "S4_SILK_OVER_BODY",
            "warning",
            f"{item['designator']} -> {item['hit_component']}",
            item["x"],
            item["y"],
            f"Designator '{item['designator']}' overlaps neighbor component {item['hit_component']} body/pad area ({item['overlap_mil']} mil).",
            "Place each designator strictly outside neighbor component bodies and pads (e.g. in >= 28 mil via streets).",
            code="SILK_OVER_BODY",
        )
    for item in silk_rep.get("silk_misattributed", [])[:5]:
        add(
            "S4_SILK_MISATTRIBUTED",
            "warning",
            item["designator"],
            item["x"],
            item["y"],
            f"Designator '{item['designator']}' sits outside its own span and closer to neighbor {item['riding_on']} ({item['dist_other_mil']} mil vs {item['dist_own_mil']} mil).",
            "Run `agent-eda pcb-silk` to snap the designator back onto its own component span (use yellow-arc flush corridor if vertical gap is tight).",
        )
    for item in silk_rep.get("string_over_pad", [])[:5]:
        add(
            "S4_SILK_STRING_OVER_PAD",
            "error",
            item["text"],
            item["x"],
            item["y"],
            f"Functional STRING '{item['text']}' overlaps pad of {item['hit_component']} ({item['overlap_mil']} mil).",
            "Move standalone functional silkscreen labels into open soldermask space (Stage C after routing & pour).",
            code="SILK_STRING_OVER_PAD",
        )
    for item in silk_rep.get("string_over_via", [])[:5]:
        add(
            "S4_SILK_STRING_OVER_VIA",
            "warning",
            item["text"],
            item["x"],
            item["y"],
            f"Functional STRING '{item['text']}' overlaps via ring at {item['via_xy']}.",
            "Move standalone functional silkscreen labels clear of via rings.",
            code="SILK_STRING_OVER_VIA",
        )
    for item in silk_rep.get("string_over_silk", [])[:5]:
        add(
            "S4_SILK_STRING_OVER_SILK",
            "warning",
            f"{item['pair'][0]} / {item['pair'][1]}",
            item["x"],
            item["y"],
            f"Functional STRING '{item['pair'][0]}' collides with {item['other_kind']} '{item['pair'][1]}' on L{item['silk_layer_id']}.",
            "Separate overlapping functional silkscreen strings and designators.",
            code="SILK_STRING_OVER_SILK",
        )
    for item in silk_rep.get("string_over_body", [])[:5]:
        add(
            "S4_SILK_STRING_OVER_BODY",
            "warning",
            f"{item['text']} -> {item['hit_component']}",
            item["x"],
            item["y"],
            f"Functional STRING '{item['text']}' overlaps component {item['hit_component']} body/silkbox ({item['overlap_mil']} mil).",
            "Place standalone functional silkscreen labels outside component bodies and white frames.",
            code="SILK_STRING_OVER_BODY",
        )

    # --- Gate S5: Pour Interlayer Anchor & Ground-Stitch Coverage ---
    unanchored_pours = 0
    for pr in pcb.pours:
        anchors = [
            v for v in pcb.vias
            if v.net == pr.net and _point_in_bbox(v.x, v.y, pr.bbox, pad=10.0)
        ]
        tht_anchors = [
            p for c in pcb.components.values()
            for p in c.pads
            if p.net == pr.net and p.layer_id == 12 and _point_in_bbox(p.x, p.y, pr.bbox, pad=10.0)
        ]
        # Outer-layer local high-current SMD pours (e.g. Buck SW node, fused 24V entry) anchored
        # directly to >= 2 same-net SMD pads on the same copper layer are electrically driven, not floating.
        smd_anchors = (
            [
                p for c in pcb.components.values()
                for p in c.pads
                if p.net == pr.net and p.layer_id == pr.layer_id and _point_in_bbox(p.x, p.y, pr.bbox, pad=10.0)
            ]
            if pr.layer_id in {1, 2}
            else []
        )
        if not anchors and not tht_anchors and len(smd_anchors) < 2:
            unanchored_pours += 1
            add(
                "S5_FLOATING_POUR_ZERO_VIA",
                "error",
                f"{pr.name or pr.net} (L{pr.layer_id})",
                0.5 * (pr.bbox[0] + pr.bbox[2]),
                0.5 * (pr.bbox[1] + pr.bbox[3]),
                f"Copper pour '{pr.name or pr.net}' on layer {pr.layer_id} has 0 interlayer vias/THT anchors (floating copper risk).",
                "Run `agent-eda ground-stitch` to stitch GND/power pours with >= 24.2/12.1 mil interlayer vias.",
            )

    # Check high-speed vias missing nearby same-domain GND return via
    # (never demand a primary GND via inside a galvanically isolated domain!).
    iso_dom_nets = {n.upper() for ns in detect_isolated_domains(pcb).values() for n in ns}
    gnd_vias = [v for v in pcb.vias if v.net.upper() in {"GND", "PGND", "AGND", "DGND", "VSS"}]
    iso_gnd_vias = [
        v for v in pcb.vias
        if v.net and re.match(r"^(?:GND(?:I\d*|[_-]?ISO\w*)|ISO\w*[_-]?GND)$", v.net.strip(), re.IGNORECASE)
    ]
    hs_unpaired = 0
    for v in pcb.vias:
        if v.net and HIGH_SPEED_NET_RE.search(v.net) and not POWER_OR_GND_RE.match(v.net):
            is_iso_via = v.net.upper() in iso_dom_nets
            return_pool = (iso_gnd_vias if (is_iso_via and iso_gnd_vias) else gnd_vias)
            min_d = min((math.hypot(v.x - gv.x, v.y - gv.y) for gv in return_pool), default=9999.0)
            if min_d > 160.0:
                hs_unpaired += 1
                if hs_unpaired <= 3:
                    ret_lbl = "isolated GND_ISO" if (is_iso_via and iso_gnd_vias) else "GND"
                    add(
                        "S5_HS_VIA_NO_RETURN_STITCH",
                        "warning",
                        f"VIA({v.net})",
                        v.x,
                        v.y,
                        f"High-speed via on '{v.net}' has nearest {ret_lbl} return via {min_d:.0f} mil away (> 160 mil).",
                        f"Place a companion 24.2/12.1 mil {ret_lbl} return via within 90 mil.",
                        code="RETURN_MISSING",
                    )

    # Multi-layer 220VAC HV clearance summary check
    hv_nets = detect_hv_nets(pcb)
    hv_min_gap_by_layer: dict[int, float] = {}
    if hv_nets:
        hv_tracks = [t for t in pcb.tracks if t.net in hv_nets]
        lv_tracks = [t for t in pcb.tracks if t.net and t.net not in hv_nets]
        for ht in hv_tracks:
            for lt in lv_tracks:
                if ht.layer_id != lt.layer_id:
                    continue
                d = min(
                    _seg_point_dist(ht.x1, ht.y1, ht.x2, ht.y2, lt.x1, lt.y1),
                    _seg_point_dist(ht.x1, ht.y1, ht.x2, ht.y2, lt.x2, lt.y2),
                    _seg_point_dist(lt.x1, lt.y1, lt.x2, lt.y2, ht.x1, ht.y1),
                    _seg_point_dist(lt.x1, lt.y1, lt.x2, lt.y2, ht.x2, ht.y2),
                ) - 0.5 * (ht.width + lt.width)
                prev = hv_min_gap_by_layer.get(ht.layer_id)
                if prev is None or d < prev:
                    hv_min_gap_by_layer[ht.layer_id] = round(d, 1)
        for lid, gap in sorted(hv_min_gap_by_layer.items()):
            if gap < hv_clearance_mil:
                ht0 = next(t for t in hv_tracks if t.layer_id == lid)
                add(
                    "S5_HV_LAYER_CREEPAGE",
                    "error",
                    f"L{lid} HV<->LV ({gap:.1f} mil)",
                    0.5 * (ht0.x1 + ht0.x2),
                    0.5 * (ht0.y1 + ht0.y2),
                    f"Layer {lid} HV-to-LV track clearance is {gap:.1f} mil (< {hv_clearance_mil:.0f} mil / 2.54 mm IEC 60664-1).",
                    "Expand HV keepout region across all copper layers so every layer achieves >= 100 mil clearance.",
                )

    # --- Gate S6: High-Speed Return-Path Split Crossing & IC Decoupling Loop Audit ---
    split_crossings = 0
    ref_void_warnings = 0
    pours_by_layer: dict[int, list[Any]] = {}
    for pr in pcb.pours:
        if not pr.net or POWER_OR_GND_RE.match(pr.net):
            pours_by_layer.setdefault(pr.layer_id, []).append(pr)

    split_seen_keys: set[tuple[str, int, int, int]] = set()
    for t in pcb.tracks:
        if not t.net or POWER_OR_GND_RE.match(t.net) or not HIGH_SPEED_NET_RE.search(t.net):
            continue
        tlen = _seg_len(t)
        if tlen < 24.0:
            continue
        ref_lid = _adjacent_reference_layer(pcb, t.layer_id, layer_roles=resolved_layer_roles)
        if ref_lid is None or not pours_by_layer.get(ref_lid):
            continue

        step_mil = 4.0  # ~0.10 mm spatial sampling along trace centerline
        n_steps = max(2, int(math.ceil(tlen / step_mil)))
        samples: list[tuple[float, float, bool]] = []
        for k in range(n_steps + 1):
            alpha = k / n_steps
            sx = t.x1 + alpha * (t.x2 - t.x1)
            sy = t.y1 + alpha * (t.y2 - t.y1)
            samples.append((sx, sy, _has_reference_copper_at(pcb, ref_lid, sx, sy)))

        runs: list[tuple[bool, int, int]] = []
        run_start = 0
        for idx in range(1, len(samples)):
            if samples[idx][2] != samples[run_start][2]:
                runs.append((samples[run_start][2], run_start, idx - 1))
                run_start = idx
        runs.append((samples[run_start][2], run_start, len(samples) - 1))

        found_split_on_seg = False
        for r_idx in range(1, len(runs) - 1):
            cov, i0, i1 = runs[r_idx]
            if not cov and runs[r_idx - 1][0] and runs[r_idx + 1][0]:
                x0, y0, _ = samples[i0]
                x1, y1, _ = samples[i1]
                gap_span = math.hypot(x1 - x0, y1 - y0) + step_mil
                if gap_span >= 12.0:
                    mx, my = 0.5 * (x0 + x1), 0.5 * (y0 + y1)
                    dedup_k = (t.net, t.layer_id, int(round(mx / 25.0)), int(round(my / 25.0)))
                    if dedup_k not in split_seen_keys:
                        split_seen_keys.add(dedup_k)
                        split_crossings += 1
                        found_split_on_seg = True
                        add(
                            "S6_RETURN_PATH_SPLIT_CROSSING",
                            "error",
                            f"{t.net} (L{t.layer_id} over L{ref_lid})",
                            mx,
                            my,
                            f"High-speed net '{t.net}' on L{t.layer_id} crosses a {gap_span:.1f} mil ({gap_span * 0.0254:.2f} mm) slot/split in reference plane L{ref_lid}, severing image return current.",
                            f"Reroute '{t.net}' over continuous L{ref_lid} reference copper or bridge the plane gap.",
                            code="REFERENCE_VOID",
                        )
        if not found_split_on_seg:
            uncovered = sum(1 for _x, _y, c in samples if not c)
            uncov_len = (uncovered / max(1, len(samples))) * tlen
            if uncov_len >= 80.0 and uncovered / max(1, len(samples)) >= 0.45:
                ref_void_warnings += 1
                if ref_void_warnings <= 4:
                    add(
                        "S6_REF_PLANE_VOID",
                        "warning",
                        f"{t.net} (L{t.layer_id})",
                        0.5 * (t.x1 + t.x2),
                        0.5 * (t.y1 + t.y2),
                        f"High-speed net '{t.net}' runs {uncov_len:.0f} mil outside L{ref_lid} reference plane coverage.",
                        f"Expand L{ref_lid} GND/power pour to cover the entire '{t.net}' corridor.",
                    )

    # IC Decoupling Loop Length Audit
    decap_candidates: list[tuple[str, Any, Any]] = []
    for des, comp in pcb.components.items():
        if not re.match(r"^C\d+$", des.upper()) or len(comp.pads) != 2:
            continue
        p0, p1 = comp.pads[0], comp.pads[1]
        n0, n1 = (p0.net or "").strip(), (p1.net or "").strip()
        if n0.upper() in {"GND", "AGND", "PGND", "DGND"} and n1 and POWER_OR_GND_RE.match(n1) and n1.upper() not in {"GND", "AGND", "PGND", "DGND"}:
            decap_candidates.append((des, p1, p0))
        elif n1.upper() in {"GND", "AGND", "PGND", "DGND"} and n0 and POWER_OR_GND_RE.match(n0) and n0.upper() not in {"GND", "AGND", "PGND", "DGND"}:
            decap_candidates.append((des, p0, p1))

    decap_warnings = 0
    if decap_candidates:
        for des, comp in sorted(pcb.components.items()):
            if not des.upper().startswith("U"):
                continue
            gnd_pads = [p for p in comp.pads if (p.net or "").upper() in {"GND", "AGND", "PGND", "DGND"}]
            pwr_pads_by_rail: dict[str, list[Any]] = {}
            for p in comp.pads:
                pn = (p.net or "").strip()
                if pn and POWER_OR_GND_RE.match(pn) and pn.upper() not in {"GND", "AGND", "PGND", "DGND"}:
                    pwr_pads_by_rail.setdefault(pn, []).append(p)
            for rail, ppads in pwr_pads_by_rail.items():
                rail_caps = [(cdes, cpwr, cgnd) for cdes, cpwr, cgnd in decap_candidates if cpwr.net == rail]
                if not rail_caps:
                    continue
                for pp in ppads:
                    best_loop = 999999.0
                    best_cap = ""
                    for cdes, cpwr, cgnd in rail_caps:
                        d_supply = math.hypot(pp.x - cpwr.x, pp.y - cpwr.y)
                        d_body = math.hypot(cpwr.x - cgnd.x, cpwr.y - cgnd.y)
                        d_ret_pad = min((math.hypot(cgnd.x - gp.x, cgnd.y - gp.y) for gp in gnd_pads), default=999999.0)
                        d_ret_via = (
                            min((math.hypot(cgnd.x - gv.x, cgnd.y - gv.y) for gv in gnd_vias), default=999999.0)
                            + min((math.hypot(pp.x - gv.x, pp.y - gv.y) for gv in gnd_vias), default=999999.0)
                        )
                        loop_len = d_supply + d_body + min(d_ret_pad, d_ret_via)
                        if loop_len < best_loop:
                            best_loop = loop_len
                            best_cap = cdes
                    if best_loop > max_decap_loop_mil:
                        decap_warnings += 1
                        if decap_warnings <= 4:
                            add(
                                "S6_DECOUPLING_LOOP_TOO_LONG",
                                "warning",
                                f"{des}.{pp.num} ({rail}) <-> {best_cap}",
                                pp.x,
                                pp.y,
                                f"Decoupling loop for {des} pin {pp.num} ('{rail}' via {best_cap}) is {best_loop:.0f} mil ({best_loop * 0.0254:.1f} mm > {max_decap_loop_mil:.0f} mil limit).",
                                f"Move decoupling capacitor {best_cap} within 120 mil of {des} pin {pp.num} with direct GND return via.",
                            )
                        break

    # A9-03: MIPI/CSI differential intra-pair skew check (<= 10 mil per Espressif P4 PCB guide)
    mipi_intra_skew_errors = 0
    len_by_net_s6: dict[str, float] = {}
    mid_by_net_s6: dict[str, tuple[float, float]] = {}
    for tr_s6 in pcb.tracks:
        if tr_s6.net:
            len_by_net_s6[tr_s6.net] = len_by_net_s6.get(tr_s6.net, 0.0) + _seg_len(tr_s6)
            mid_by_net_s6.setdefault(tr_s6.net, (0.5 * (tr_s6.x1 + tr_s6.x2), 0.5 * (tr_s6.y1 + tr_s6.y2)))
    seen_mipi_pairs: set[tuple[str, str]] = set()
    for n_m in sorted(len_by_net_s6):
        if not re.search(r"(CSI|MIPI)", n_m, re.IGNORECASE):
            continue
        for sp, sn in DIFF_SUFFIX_PAIRS:
            if n_m.upper().endswith(sp):
                mate_m = next((m for m in len_by_net_s6 if m.upper() == (n_m[: len(n_m) - len(sp)] + sn).upper() and m != n_m), None)
                if not mate_m:
                    continue
                pk_m = (min(n_m, mate_m), max(n_m, mate_m))
                if pk_m in seen_mipi_pairs:
                    continue
                seen_mipi_pairs.add(pk_m)
                skew_m = abs(len_by_net_s6[n_m] - len_by_net_s6[mate_m])
                if skew_m > mipi_max_intra_skew_mil + 0.01:
                    mipi_intra_skew_errors += 1
                    mx_m, my_m = mid_by_net_s6.get(n_m, (0.0, 0.0))
                    add(
                        "S6_MIPI_INTRA_SKEW",
                        "error",
                        f"{pk_m[0]} / {pk_m[1]} ({skew_m:.1f} mil)",
                        mx_m,
                        my_m,
                        f"MIPI/CSI differential pair {pk_m[0]}/{pk_m[1]} intra-pair skew is {skew_m:.1f} mil (> {mipi_max_intra_skew_mil:.1f} mil limit).",
                        "Length-match the shorter MIPI/CSI lane with a 135-deg trombone meander so intra-pair skew <= 10 mil.",
                        code="MIPI_INTRA_SKEW",
                    )
                break

    # A9-04: Series-resistor bus path continuity (e.g. SDIO_CLK_P4 -> R23 -> SDIO_CLK)
    series_bus_paths = compute_series_bus_paths(pcb)
    series_path_incomplete = 0
    for sbp in series_bus_paths:
        if sbp["incomplete"]:
            series_path_incomplete += 1
            add(
                "S6_SERIES_PATH_INCOMPLETE",
                "error",
                f"{sbp['series_part']} ({' <-> '.join(sbp['nets'])})",
                sbp["x"],
                sbp["y"],
                f"High-speed series-damped path across {sbp['series_part']} has only one routed leg: {sbp['segment_lengths_mil']}.",
                "Route both legs across the series damping resistor and evaluate combined end-to-end path length.",
                code="PATH_INCOMPLETE",
            )

    # v3.9: Via drill-wall & inner-plane anti-pad 'Swiss-cheese' slot audit
    via_wall_rep = audit_via_wall_antipad_slots(pcb)
    for dwe in via_wall_rep["drill_wall_errors"][:5]:
        add(
            "S4_VIA_DRILL_WALL_TOO_TIGHT",
            "error",
            f"VIAs {' / '.join(dwe['nets'])} ({dwe['wall_mm']:.3f}mm wall)",
            float(dwe["x"]),
            float(dwe["y"]),
            (
                f"Different-net vias ({dwe['nets'][0]} <-> {dwe['nets'][1]}) have hole-to-hole wall "
                f"{dwe['wall_mil']:.1f} mil ({dwe['wall_mm']:.3f} mm < 0.254 mm JLCPCB drill-wall floor)."
            ),
            "Spread adjacent different-net vias so drill-wall spacing >= 10 mil (0.254 mm), ideally >= 16 mil.",
            code="VIA_DRILL_WALL",
        )
    for sw in via_wall_rep["antipad_slot_warnings"][:4]:
        add(
            "S6_VIA_WALL_ANTIPAD_SLOT",
            "warning",
            f"{sw['via_count']} vias ({sw['span_mm']:.2f}mm slot)",
            float(sw["x"]),
            float(sw["y"]),
            (
                f"Cluster of {sw['via_count']} tightly packed signal vias ({', '.join(sw['nets'][:4])}) merges "
                f"inner-plane anti-pads into a {sw['span_mil']:.0f} mil ({sw['span_mm']:.2f} mm) Swiss-cheese slot."
            ),
            "Stagger parallel via rows into 2 zig-zag ranks (center-to-center >= 45 mil) so inner copper bridges cleanly between vias.",
            code="VIA_WALL_SLOT",
        )

    # v3.18: Real POURED copper island & GND via stitching density audit
    island_rep = analyze_poured_islands_and_stitching(pcb)
    if island_rep["dead_islands_total"] > 0:
        sample_dead = island_rep["unstitched_island_samples"][:4]
        sx_d = float(sample_dead[0]["x"]) if sample_dead else 0.0
        sy_d = float(sample_dead[0]["y"]) if sample_dead else 0.0
        add(
            "S8_DEAD_COPPER_ISLANDS",
            "warning",
            f"{island_rep['dead_islands_total']} dead / {island_rep['unstitched_islands_total']} zero-via islands",
            sx_d,
            sy_d,
            (
                f"Rebuilt copper pours contain {island_rep['dead_islands_total']} floating dead islands and "
                f"{island_rep['unstitched_islands_total']} zero-via pockets across {len(island_rep['by_layer'])} layers "
                f"(GND via density {island_rep['gnd_vias_per_cm2']:.2f}/cm²)."
            ),
            "Run `ground-stitch` (auto stackup via + interior matrix + island-seeking stitching) and re-pour with fineness=3, or disable outer-layer pours on ultra-dense 6L+ boards.",
            code="DEAD_COPPER_ISLANDS",
        )
    elif island_rep["board_area_cm2"] >= 10.0 and len(active_copper_layers(pcb)) >= 4 and len(pcb.pours) >= 2 and island_rep["gnd_vias_per_cm2"] < 2.5:
        bx1_i, by1_i, bx2_i, by2_i = pcb.board_bbox
        add(
            "S8_LOW_GND_STITCH_DENSITY",
            "warning",
            f"{island_rep['gnd_vias_total']} GND vias ({island_rep['gnd_vias_per_cm2']:.2f}/cm²)",
            0.5 * (bx1_i + bx2_i),
            0.5 * (by1_i + by2_i),
            (
                f"Multi-layer board ({island_rep['board_area_cm2']:.1f} cm²) has low GND stitching density "
                f"({island_rep['gnd_vias_per_cm2']:.2f} GND vias/cm², interior={island_rep['gnd_vias_interior']})."
            ),
            "Run `agent-eda ground-stitch` to populate stackup-matched interior GND stitching vias across open board pockets.",
            code="LOW_GND_STITCH",
        )

    # --- Gate S7: Differential Pair Tight-Coupling & High-Speed Timing-Group Audit (Wave 7) ---
    from .pcb_metrics import compute_diff_pair_coupling_metrics

    tracks_by_net_s7: dict[str, list[PcbTrack]] = {}
    for tr_s7 in pcb.tracks:
        if tr_s7.net:
            tracks_by_net_s7.setdefault(tr_s7.net, []).append(tr_s7)
    all_pads_s7 = [p for c in pcb.components.values() for p in c.pads]
    non_hs_dp_re_s7 = re.compile(
        r"(?:^|_)(?:XTAL|OSC|XIN|XOUT|CLK32K|MIC\d*|SPK\d*|LOUT|ROUT|AOUT)(?:$|_|[PN\d])",
        re.IGNORECASE,
    )
    dp_specs_s7: list[tuple[str, str, float, float, float, bool]] = []
    seen_s7_pairs: set[tuple[str, str]] = set()
    if diff_pairs:
        for dp_item in diff_pairs:
            if isinstance(dp_item, dict):
                pn_s = str(dp_item.get("p_net") or dp_item.get("pos") or dp_item.get("pos_net") or "").strip()
                nn_s = str(dp_item.get("n_net") or dp_item.get("neg") or dp_item.get("neg_net") or "").strip()
                w_s = float(dp_item.get("width_mil", 6.5) or 6.5)
                g_s = float(dp_item.get("gap_mil", 8.0) or 8.0)
                ms_s = float(dp_item.get("max_skew_mil", 25.0) or 25.0)
            elif isinstance(dp_item, (list, tuple)) and len(dp_item) >= 2:
                pn_s, nn_s = str(dp_item[0]).strip(), str(dp_item[1]).strip()
                w_s, g_s, ms_s = 6.5, 8.0, 25.0
            else:
                continue
            if pn_s and nn_s and pn_s != nn_s:
                pk_s = (min(pn_s, nn_s), max(pn_s, nn_s))
                if pk_s not in seen_s7_pairs:
                    seen_s7_pairs.add(pk_s)
                    dp_specs_s7.append((pn_s, nn_s, w_s, g_s, ms_s, True))
    else:
        for net_a in sorted(tracks_by_net_s7):
            if non_hs_dp_re_s7.search(net_a):
                continue
            for sp_a, sn_a in DIFF_SUFFIX_PAIRS:
                if net_a.upper().endswith(sp_a):
                    pref_a = net_a[: len(net_a) - len(sp_a)]
                    mate_a = next(
                        (m for m in tracks_by_net_s7 if m.upper() == (pref_a + sn_a).upper() and m != net_a),
                        None,
                    )
                    if mate_a:
                        pk_a = (min(net_a, mate_a), max(net_a, mate_a))
                        if pk_a not in seen_s7_pairs:
                            seen_s7_pairs.add(pk_a)
                            avg_w_a = sum(t.width for t in tracks_by_net_s7[net_a]) / max(1, len(tracks_by_net_s7[net_a]))
                            dp_specs_s7.append((net_a, mate_a, avg_w_a, max(6.0, avg_w_a), 25.0, False))
                    break

    s7_diff_pairs: list[dict[str, Any]] = []
    s7_diff_issues = 0
    for pn_s, nn_s, w_s, g_s, ms_s, is_explicit in dp_specs_s7:
        tp_s = tracks_by_net_s7.get(pn_s, [])
        tn_s = tracks_by_net_s7.get(nn_s, [])
        if not tp_s or not tn_s:
            continue
        vp_s = [v for v in pcb.vias if v.net == pn_s]
        vn_s = [v for v in pcb.vias if v.net == nn_s]
        pp_s = [p for p in all_pads_s7 if p.net == pn_s]
        pn_pads = [p for p in all_pads_s7 if p.net == nn_s]
        m_s7 = compute_diff_pair_coupling_metrics(
            tp_s, tn_s, vp_s, vn_s, pp_s, pn_pads, width_mil=w_s, gap_mil=g_s, max_skew_mil=ms_s
        )
        b_s7 = compute_diff_pair_body_coupling(
            tp_s, tn_s, pp_s, pn_pads, width_mil=w_s, gap_mil=g_s
        )
        cpct_s = float(m_s7["coupling_pct"])
        body_cpct_s = float(b_s7["body_coupled_ratio_pct"])
        eff_cpct_s = max(cpct_s, body_cpct_s) if b_s7["body_length_mil"] >= 60.0 else cpct_s
        skew_s = float(m_s7["skew_mil"])
        min_len_s = min(float(m_s7["len_pos_mil"]), float(m_s7["len_neg_mil"]))
        fx_s = 0.5 * (tp_s[0].x1 + tp_s[0].x2)
        fy_s = 0.5 * (tp_s[0].y1 + tp_s[0].y2)

        status_s = "pass"
        if is_explicit and eff_cpct_s < 35.0:
            status_s = "error"
            s7_diff_issues += 1
            add(
                "S7_DIFF_PAIR_UNCOUPLED",
                "error",
                f"{pn_s}/{nn_s} ({cpct_s:.1f}%)",
                fx_s,
                fy_s,
                (
                    f"Differential pair '{pn_s}/{nn_s}' coupling is {cpct_s:.1f}% (body={body_cpct_s:.1f}%, "
                    f"max_sep={b_s7['max_separation_mil']:.1f} mil, skew={skew_s:.1f} mil) < 35.0%."
                ),
                "Reroute with `agent-eda pcb-ruler diff_pair` for tight constant-gap parallel coupling and 135-deg phase matching.",
                code="DIFF_UNCOUPLED",
            )
        elif (is_explicit and eff_cpct_s < 60.0) or (not is_explicit and min_len_s >= 180.0 and eff_cpct_s < 50.0):
            status_s = "warning"
            s7_diff_issues += 1
            add(
                "S7_DIFF_PAIR_UNCOUPLED",
                "warning",
                f"{pn_s}/{nn_s} ({cpct_s:.1f}%)",
                fx_s,
                fy_s,
                (
                    f"Differential pair '{pn_s}/{nn_s}' has loose parallel coupling {cpct_s:.1f}% "
                    f"(body={body_cpct_s:.1f}%, max_sep={b_s7['max_separation_mil']:.1f} mil, skew={skew_s:.1f} mil)."
                ),
                "Tighten differential pair parallel spacing using `agent-eda pcb-ruler diff_pair`.",
                code="DIFF_UNCOUPLED",
            )
        if is_explicit and skew_s > ms_s + 0.05:
            status_s = "error" if status_s != "error" else status_s
            s7_diff_issues += 1
            add(
                "S7_DIFF_PAIR_SKEW",
                "error",
                f"{pn_s}/{nn_s} (skew={skew_s:.1f}mil)",
                fx_s,
                fy_s,
                f"Differential pair '{pn_s}/{nn_s}' length skew {skew_s:.1f} mil exceeds limit {ms_s:.1f} mil.",
                "Apply 135-deg phase compensation via `agent-eda pcb-ruler diff_pair`.",
                code="DIFF_SKEW",
            )
        s7_diff_pairs.append(
            {
                "pair": f"{pn_s}/{nn_s}",
                "len_pos_mil": float(m_s7["len_pos_mil"]),
                "len_neg_mil": float(m_s7["len_neg_mil"]),
                "skew_mil": skew_s,
                "coupled_ratio_pct": cpct_s,
                "body_coupled_ratio_pct": body_cpct_s,
                "max_separation_mil": float(b_s7["max_separation_mil"]),
                "median_separation_mil": float(b_s7["median_separation_mil"]),
                "status": status_s,
            }
        )

    timing_group_rep_s7 = audit_timing_groups(pcb, timing_groups)
    for _g_gate, g_sev, g_item, gx, gy, g_msg, g_fix in timing_group_rep_s7["findings"]:
        add("S7_TIMING_GROUP_SKEW", g_sev, g_item, gx, gy, g_msg, g_fix, code="TIMING_GROUP_SKEW")

    # --- Gate P21: IPC-7351 Placement DFM, Mounting-Hole Keepout, Silk Collision & Passive Channel Audit (Wave 7.3) ---
    p21_rep_so = audit_placement_dfm_p21(pcb)
    for p21_sev, p21_item, p21_x, p21_y, p21_msg, p21_fix in p21_rep_so["findings"]:
        add("P21_PLACEMENT_DFM_CRAFTSMANSHIP", p21_sev, p21_item, p21_x, p21_y, p21_msg, p21_fix, code="P21_PLACEMENT_DFM")

    # --- Gate P26: 100% 3D Standardization, BOM Fragmentation & Anonymous Power Nets (Wave 7.7) ---
    p26_rep_so = audit_part_standardization_p26(pcb, strict_3d=strict_3d)
    for p26_sev, p26_item, p26_x, p26_y, p26_msg, p26_fix in p26_rep_so["findings"]:
        add("P26_PART_STANDARDIZATION_AND_3D", p26_sev, p26_item, p26_x, p26_y, p26_msg, p26_fix, code="P26_PART_STANDARDIZATION_AND_3D")

    errors = [f for f in findings if f["severity"] == "error"]
    warnings = [f for f in findings if f["severity"] == "warning"]

    return {
        "passed": len(errors) == 0,
        "pcb_title": pcb.title,
        "summary": {
            "error_count": len(errors),
            "warning_count": len(warnings),
            "rf_nets_checked": len(rf_nets),
            "rf_open_stubs": rf_stub_count,
            "rf_width_issues": rf_width_issues,
            "rf_signal_vias": rf_via_count,
            "clock_signal_vias": clock_via_count,
            "copper_cutout_violations": copper_cutout_count,
            "slot_clearance_violations": slot_clearance_count,
            "crosstalk_3w_pairs": crosstalk_count,
            "paid_microvias": len(sub_free_vias),
            "soldermask_dam_violations": dam_violations,
            "silk_total_issues": silk_rep["total_issues"],
            "silk_over_silk": len(silk_rep["silk_overlap"]),
            "silk_over_body": len(silk_rep.get("silk_over_body", [])),
            "floating_zero_via_pours": unanchored_pours,
            "hs_vias_missing_return": hs_unpaired,
            "return_path_split_crossings": split_crossings,
            "ref_plane_void_warnings": ref_void_warnings,
            "mipi_intra_skew_errors": mipi_intra_skew_errors,
            "series_path_incomplete": series_path_incomplete,
            "decoupling_loop_warnings": decap_warnings,
            "via_drill_wall_errors": len(via_wall_rep["drill_wall_errors"]),
            "via_wall_slot_warnings": len(via_wall_rep["antipad_slot_warnings"]),
            "hv_min_gap_by_layer_mil": hv_min_gap_by_layer,
            "gnd_vias_total": island_rep["gnd_vias_total"],
            "gnd_vias_per_cm2": island_rep["gnd_vias_per_cm2"],
            "poured_islands_total": island_rep["filled_islands_total"],
            "dead_copper_islands": island_rep["dead_islands_total"],
            "unstitched_copper_islands": island_rep["unstitched_islands_total"],
            "diff_pairs_checked": len(s7_diff_pairs),
            "diff_pair_coupling_issues": s7_diff_issues,
            "timing_groups_checked": timing_group_rep_s7["groups_checked"],
            "timing_group_errors": timing_group_rep_s7["error_count"],
            "placement_dfm_p21": p21_rep_so["summary"],
            "part_standardization_p26": p26_rep_so["summary"],
        },
        "resolved_layer_roles": {str(k): v for k, v in sorted(resolved_layer_roles.items())},
        "diff_pair_coupling_metrics": s7_diff_pairs,
        "timing_group_metrics": {
            "groups_checked": timing_group_rep_s7["groups_checked"],
            "error_count": timing_group_rep_s7["error_count"],
            "groups": timing_group_rep_s7["groups"],
        },
        "copper_island_metrics": island_rep,
        "via_wall_metrics": via_wall_rep,
        "series_bus_paths": series_bus_paths,
        "silkscreen_metrics": {
            "checked": silk_rep["checked_designators"],
            "checked_strings": silk_rep["checked_strings"],
            "outside_board_legends": silk_rep["outside_board_legends"],
            "over_pad": len(silk_rep["silk_over_pad"]),
            "over_via": len(silk_rep["silk_over_via"]),
            "off_board": len(silk_rep["silk_off_board"]),
            "flipped": len(silk_rep["silk_flipped"]),
            "overlap": len(silk_rep["silk_overlap"]),
            "over_body": len(silk_rep.get("silk_over_body", [])),
            "too_far": len(silk_rep["silk_too_far"]),
            "misattributed": len(silk_rep.get("silk_misattributed", [])),
            "string_over_pad": len(silk_rep["string_over_pad"]),
            "string_over_via": len(silk_rep["string_over_via"]),
            "string_over_silk": len(silk_rep["string_over_silk"]),
            "string_over_body": len(silk_rep["string_over_body"]),
            "string_total_issues": silk_rep["string_total_issues"],
        },
        "findings": findings,
    }


def analyze_poured_islands_and_stitching(pcb: ParsedPcb, *, gnd_net: str = "GND") -> dict[str, Any]:
    """Audit EasyEDA Pro rebuilt `POURED` copper islands and full-board GND stitching via density (`v3.18`)."""
    bx1, by1, bx2, by2 = pcb.board_bbox
    bw_mm = max(0.0, (bx2 - bx1) * 0.0254)
    bh_mm = max(0.0, (by2 - by1) * 0.0254)
    area_cm2 = round((bw_mm * bh_mm) / 100.0, 2)

    gnd_u = (gnd_net or "GND").strip().upper()
    all_vias = [*pcb.vias, *pcb.footprint_vias]
    gnd_vias = [v for v in all_vias if (v.net or "").strip().upper() == gnd_u]
    gnd_perim = sum(
        1 for v in gnd_vias
        if v.x < bx1 + 150.0 or v.x > bx2 - 150.0 or v.y < by1 + 150.0 or v.y > by2 - 150.0
    )
    gnd_interior = len(gnd_vias) - gnd_perim
    density = round(len(gnd_vias) / area_cm2, 2) if area_cm2 > 0.05 else 0.0

    by_layer: dict[str, dict[str, Any]] = {}
    unstitched_samples: list[dict[str, Any]] = []
    dead_total = 0
    unstitched_total = 0
    single_via_peninsulas = 0
    tiny_slivers = 0

    all_pads = [p for c in pcb.components.values() for p in c.pads]
    for isl in getattr(pcb, "poured_islands", ()):
        net_u = (isl.net or "").strip().upper()
        lid = int(isl.layer_id)
        key = f"L{lid}_{isl.pour_name}"
        rec = by_layer.setdefault(
            key,
            {
                "layer_id": lid,
                "pour_name": isl.pour_name,
                "net": isl.net,
                "filled_islands": 0,
                "dead_islands": 0,
                "unstitched_zero_via": 0,
                "single_via_peninsulas": 0,
                "multi_via_stitched": 0,
                "tiny_slivers": 0,
            },
        )
        rec["filled_islands"] += 1
        ix1, iy1, ix2, iy2 = isl.bbox
        w_mil, h_mil = isl.width_mil, isl.height_mil
        if min(w_mil, h_mil) < 20.0 or max(w_mil, h_mil) < 80.0:
            rec["tiny_slivers"] += 1
            tiny_slivers += 1

        v_in = 0
        for v in all_vias:
            if (v.net or "").strip().upper() != net_u:
                continue
            if ix1 - 12.0 <= v.x <= ix2 + 12.0 and iy1 - 12.0 <= v.y <= iy2 + 12.0:
                if len(isl.polygon) < 3 or point_in_polygon(v.x, v.y, isl.polygon, eps=12.0):
                    v_in += 1

        p_in = 0
        for p in all_pads:
            if (p.net or "").strip().upper() != net_u:
                continue
            if p.layer_id not in {lid, 12}:
                continue
            if ix1 - 12.0 <= p.x <= ix2 + 12.0 and iy1 - 12.0 <= p.y <= iy2 + 12.0:
                p_in += 1

        t_in = 0
        for tr in pcb.tracks:
            if tr.layer_id != lid or (tr.net or "").strip().upper() != net_u:
                continue
            if (ix1 - 12.0 <= tr.x1 <= ix2 + 12.0 and iy1 - 12.0 <= tr.y1 <= iy2 + 12.0) or (
                ix1 - 12.0 <= tr.x2 <= ix2 + 12.0 and iy1 - 12.0 <= tr.y2 <= iy2 + 12.0
            ):
                t_in += 1

        if v_in == 0:
            rec["unstitched_zero_via"] += 1
            unstitched_total += 1
            is_dead = (p_in == 0 and t_in == 0)
            if is_dead:
                rec["dead_islands"] += 1
                dead_total += 1
            if len(unstitched_samples) < 25 and max(w_mil, h_mil) >= 25.0:
                unstitched_samples.append(
                    {
                        "layer_id": lid,
                        "net": isl.net,
                        "pour_name": isl.pour_name,
                        "x": round(0.5 * (ix1 + ix2), 1),
                        "y": round(0.5 * (iy1 + iy2), 1),
                        "w_mil": w_mil,
                        "h_mil": h_mil,
                        "area_sq_mil": isl.area_sq_mil,
                        "dead": is_dead,
                    }
                )
        elif v_in == 1 and max(w_mil, h_mil) >= 220.0:
            rec["single_via_peninsulas"] += 1
            single_via_peninsulas += 1
        else:
            rec["multi_via_stitched"] += 1

    unstitched_samples.sort(key=lambda item: (-int(item["dead"]), -float(item["area_sq_mil"])))
    return {
        "board_area_cm2": area_cm2,
        "gnd_net": gnd_net,
        "gnd_vias_total": len(gnd_vias),
        "gnd_vias_perimeter": gnd_perim,
        "gnd_vias_interior": gnd_interior,
        "gnd_vias_per_cm2": density,
        "poured_records": pcb.poured_count,
        "filled_islands_total": len(getattr(pcb, "poured_islands", ())),
        "dead_islands_total": dead_total,
        "unstitched_islands_total": unstitched_total,
        "single_via_peninsulas_total": single_via_peninsulas,
        "tiny_slivers_total": tiny_slivers,
        "by_layer": by_layer,
        "unstitched_island_samples": unstitched_samples[:12],
    }


def plan_ground_stitch_vias(
    pcb: ParsedPcb,
    *,
    gnd_net: str = "GND",
    perimeter_pitch_mil: float | None = None,
    interior_pitch_mil: float | None = None,
    interior_grid_style: str = "ortho",
    corner_keepout_mil: float = 0.0,
    edge_inset_mil: float | None = None,
    via_diam_mil: float | None = None,
    hole_diam_mil: float | None = None,
    clearance_mil: float | None = None,
    hv_clearance_mil: float = 120.0,
    protect_inner_power_necks: bool = True,
    stitch_islands: bool = True,
) -> dict[str, Any]:
    """Deterministically plan collision-free stackup-aware GND perimeter + full-field interior + island-seeking stitching vias.

    `v3.18` upgrades:
      - Auto-selects JLCPCB free via geometry per stackup (`14.0/8.0 mil`, `8.5 mil` clr on 6L+; `24.2/12.1 mil`, `14.0 mil` clr on 2-4L) while honoring any explicit override;
      - Enables stackup-matched interior GND stitching grid by default (`180 mil` on 6L+, `260 mil` on 4L, `300 mil` on 2L when board >= 800 mil; pass `0.0` to disable);
      - Walks real rounded/polygon `board_outline` for perimeter fence & enforces exact polygon containment;
      - Respects keepouts across ALL copper layers (`1, 2, 12, 15..46`) and protects isolated non-main-GND pours (`AGND`/`PGND`);
      - Pass 5 (`stitch_islands=True`) directly targets every 0-via / large 1-via rebuilt `POURED` island + open interior pockets!
    """
    bx1, by1, bx2, by2 = pcb.board_bbox
    bw_mil, bh_mil = max(0.0, bx2 - bx1), max(0.0, by2 - by1)
    cu_layers = active_copper_layers(pcb)
    is_6plus = len(cu_layers) >= 6 or 17 in cu_layers or 18 in cu_layers
    is_4plus = len(cu_layers) >= 4 or 15 in cu_layers

    vd = float(via_diam_mil) if via_diam_mil is not None else (14.0 if is_6plus else 24.2)
    hd = float(hole_diam_mil) if hole_diam_mil is not None else (8.0 if is_6plus else 12.1)
    clr = float(clearance_mil) if clearance_mil is not None else (8.5 if is_6plus else 14.0)
    perim_pitch = float(perimeter_pitch_mil) if perimeter_pitch_mil is not None else (200.0 if is_6plus else 300.0)
    edge_in = float(edge_inset_mil) if edge_inset_mil is not None else (45.0 if is_6plus else 70.0)
    if interior_pitch_mil is None:
        if min(bw_mil, bh_mil) >= 800.0:
            ip_val = 180.0 if is_6plus else (260.0 if is_4plus else 300.0)
        else:
            ip_val = 0.0
    else:
        ip_val = float(interior_pitch_mil)

    vr = vd / 2.0
    hv_nets = detect_hv_nets(pcb)
    gnd_u = (gnd_net or "GND").strip().upper()
    gnd_upper = {gnd_u, "GND", "AGND", "PGND", "DGND", "VSS"}

    # Non-GND inner-layer power pours whose narrow necks must not be severed by GND anti-pads
    inner_pwr_pours = [
        pr
        for pr in pcb.pours
        if 15 <= pr.layer_id <= 46 and (pr.net or "").strip().upper() not in gnd_upper
    ]
    # Isolated alternate-ground pours (e.g. AGND island) that must not be punctured by main GND stitch vias
    alt_gnd_pours = [
        pr
        for pr in pcb.pours
        if (pr.net or "").strip().upper() in (gnd_upper - {gnd_u})
    ]
    skipped_inner_power_neck = 0

    safe_outline = (
        inset_board_polygon(pcb.board_outline, max(28.0, vr + 16.0), bbox=pcb.board_bbox)
        if len(pcb.board_outline) >= 3
        else []
    )
    perim_outline = (
        inset_board_polygon(pcb.board_outline, edge_in, bbox=pcb.board_bbox)
        if len(pcb.board_outline) >= 3
        else []
    )

    # Gather obstacles
    all_pads = [p for c in pcb.components.values() for p in c.pads]
    hv_pads = [p for p in all_pads if p.net in hv_nets]
    hv_tracks = [t for t in pcb.tracks if t.net in hv_nets]
    hv_edge_keepouts: list[tuple[float, float, float, float]] = []
    hv_edge_flush_mil = 260.0
    if hv_pads:
        cluster_dist = 2.0 * hv_clearance_mil + 360.0
        visited = [False] * len(hv_pads)
        for i in range(len(hv_pads)):
            if visited[i]:
                continue
            visited[i] = True
            queue = [i]
            island = []
            while queue:
                cur = queue.pop()
                p_cur = hv_pads[cur]
                island.append(p_cur)
                for j in range(len(hv_pads)):
                    if visited[j]:
                        continue
                    if math.hypot(hv_pads[j].x - p_cur.x, hv_pads[j].y - p_cur.y) <= cluster_dist:
                        visited[j] = True
                        queue.append(j)
            hvx1 = min(p.x - p.width / 2.0 for p in island) - hv_clearance_mil
            hvy1 = min(p.y - p.height / 2.0 for p in island) - hv_clearance_mil
            hvx2 = max(p.x + p.width / 2.0 for p in island) + hv_clearance_mil
            hvy2 = max(p.y + p.height / 2.0 for p in island) + hv_clearance_mil
            if hvx1 - bx1 <= hv_edge_flush_mil:
                hvx1 = bx1
            if bx2 - hvx2 <= hv_edge_flush_mil:
                hvx2 = bx2
            if hvy1 - by1 <= hv_edge_flush_mil:
                hvy1 = by1
            if by2 - hvy2 <= hv_edge_flush_mil:
                hvy2 = by2
            hv_edge_keepouts.append((hvx1, hvy1, hvx2, hvy2))

    # Build fast spatial lookup for pads, tracks, vias
    existing_vias = [
        (v.x, v.y, max(v.via_d / 2.0, v.hole_d / 2.0), (v.net or "").strip().upper())
        for v in (*pcb.vias, *pcb.footprint_vias)
    ]
    non_gnd_tracks = [t for t in pcb.tracks if (t.net or "").strip().upper() != gnd_u or t.net in hv_nets]
    # Pre-filter active copper keepout regions across ALL copper layers (1, 2, 12, 15..46)
    keepout_regions = [
        reg
        for reg in pcb.regions
        if ({pt.upper() for pt in reg.prohibit_types} & {"VIA", "ALL", "TRACK", "POUR", "COPPER", "PLANE"})
        and (reg.layer_id in {1, 2, 12} or 15 <= reg.layer_id <= 46)
    ]
    planned: list[ViaSpec] = []

    def _pinches_inner_power_neck(x: float, y: float) -> bool:
        if not protect_inner_power_necks or not inner_pwr_pours:
            return False
        antipad_r = vr + (8.0 if is_6plus else 12.0)
        for pr in inner_pwr_pours:
            px1, py1, px2, py2 = pr.bbox
            if not (px1 - antipad_r <= x <= px2 + antipad_r and py1 - antipad_r <= y <= py2 + antipad_r):
                continue
            pw, ph = px2 - px1, py2 - py1
            if min(pw, ph) < (55.0 if is_6plus else 85.0):
                return True
            near_edge_x = min(abs(x - px1), abs(px2 - x))
            near_edge_y = min(abs(y - py1), abs(py2 - y))
            if near_edge_x < antipad_r + 12.0 and near_edge_y < antipad_r + 12.0:
                return True
        return False

    def _is_clear(x: float, y: float, *, min_same_net_sep: float | None = None) -> bool:
        nonlocal skipped_inner_power_neck
        if safe_outline:
            if not point_in_polygon(x, y, safe_outline, eps=-0.5):
                return False
        else:
            eb = max(28.0, vr + 18.0)
            if x < bx1 + eb or x > bx2 - eb or y < by1 + eb or y > by2 - eb:
                return False
        if corner_keepout_mil > 0.0:
            if (x - bx1) + (y - by1) < corner_keepout_mil:
                return False
            if (bx2 - x) + (y - by1) < corner_keepout_mil:
                return False
            if (x - bx1) + (by2 - y) < corner_keepout_mil:
                return False
            if (bx2 - x) + (by2 - y) < corner_keepout_mil:
                return False
        hole_pad = vr + (12.0 if is_6plus else 18.0)
        for cx1, cy1, cx2, cy2 in (*pcb.cutouts, *pcb.footprint_holes):
            if (cx1 - hole_pad) <= x <= (cx2 + hole_pad) and (cy1 - hole_pad) <= y <= (cy2 + hole_pad):
                return False
        fp_ol_req = vr + 13.0
        for ox1, oy1, ox2, oy2 in getattr(pcb, "footprint_outline_lines", ()):
            if _seg_point_dist(ox1, oy1, ox2, oy2, x, y) < fp_ol_req:
                return False
        for reg in keepout_regions:
            rx1, ry1, rx2, ry2 = reg.bbox
            kpad = vr + (8.0 if is_6plus else 12.0)
            if (rx1 - kpad) <= x <= (rx2 + kpad) and (ry1 - kpad) <= y <= (ry2 + kpad):
                if len(reg.polygon) < 3 or point_in_polygon(x, y, reg.polygon, eps=kpad):
                    return False
        for apr in alt_gnd_pours:
            ax1, ay1, ax2, ay2 = apr.bbox
            if (ax1 - vr - 6.0) <= x <= (ax2 + vr + 6.0) and (ay1 - vr - 6.0) <= y <= (ay2 + vr + 6.0):
                if len(apr.polygon) < 3 or point_in_polygon(x, y, apr.polygon, eps=vr + 6.0):
                    return False
        if _pinches_inner_power_neck(x, y):
            skipped_inner_power_neck += 1
            return False
        for p in all_pads:
            pb = (p.x - p.width / 2.0, p.y - p.height / 2.0, p.x + p.width / 2.0, p.y + p.height / 2.0)
            req = (hv_clearance_mil + vr) if p.net in hv_nets else (vr + clr)
            if x < pb[0] - req or x > pb[2] + req or y < pb[1] - req or y > pb[3] + req:
                continue
            near_x = min(max(x, pb[0]), pb[2])
            near_y = min(max(y, pb[1]), pb[3])
            if math.hypot(x - near_x, y - near_y) < req:
                return False
        for hx1, hy1, hx2, hy2 in hv_edge_keepouts:
            if (hx1 - vr) <= x <= (hx2 + vr) and (hy1 - vr) <= y <= (hy2 + vr):
                return False
        for p in hv_pads:
            if math.hypot(x - p.x, y - p.y) < hv_clearance_mil:
                return False
        for t in non_gnd_tracks:
            req = hv_clearance_mil if t.net in hv_nets else (vr + t.width / 2.0 + clr)
            if x < min(t.x1, t.x2) - req or x > max(t.x1, t.x2) + req or y < min(t.y1, t.y2) - req or y > max(t.y1, t.y2) + req:
                continue
            if _seg_point_dist(t.x1, t.y1, t.x2, t.y2, x, y) < req:
                return False
        for ht in hv_tracks:
            if _seg_point_dist(ht.x1, ht.y1, ht.x2, ht.y2, x, y) < hv_clearance_mil:
                return False
        for vx, vy, vrad, vnet in existing_vias:
            req_v = (min_same_net_sep if (min_same_net_sep is not None and vnet == gnd_u) else (vr + vrad + clr))
            if abs(x - vx) < req_v and abs(y - vy) < req_v and math.hypot(x - vx, y - vy) < req_v:
                return False
        for pv in planned:
            req_p = min_same_net_sep if min_same_net_sep is not None else (vd + clr)
            if abs(x - pv.x) < req_p and abs(y - pv.y) < req_p and math.hypot(x - pv.x, y - pv.y) < req_p:
                return False
        return True

    def _try_add(x: float, y: float, *, snap_mil: float = 5.0, min_same_net_sep: float | None = None) -> bool:
        sx = round(x / snap_mil) * snap_mil if snap_mil > 0 else round(x, 2)
        sy = round(y / snap_mil) * snap_mil if snap_mil > 0 else round(y, 2)
        if _is_clear(sx, sy, min_same_net_sep=min_same_net_sep):
            planned.append(ViaSpec(net=gnd_net, x=round(sx, 2), y=round(sy, 2), via_d=vd, hole_d=hd))
            return True
        return False

    # 1. Companion return vias next to high-speed signal vias
    companion_added = 0
    gnd_via_pts = [(v.x, v.y) for v in (*pcb.vias, *pcb.footprint_vias) if (v.net or "").strip().upper() == gnd_u]
    hs_rad_cands = (32.0, 44.0, 58.0, 76.0, 96.0) if is_6plus else (55.0, 75.0, 95.0, 115.0)
    hs_max_dist = 100.0 if is_6plus else 140.0
    for v in pcb.vias:
        if v.net and HIGH_SPEED_NET_RE.search(v.net) and (v.net or "").strip().upper() != gnd_u:
            min_d = min((math.hypot(v.x - gx, v.y - gy) for gx, gy in gnd_via_pts), default=9999.0)
            if min_d > hs_max_dist:
                placed = False
                for rad in hs_rad_cands:
                    for deg in (0, 45, 90, 135, 180, 225, 270, 315):
                        cx = v.x + rad * math.cos(math.radians(deg))
                        cy = v.y + rad * math.sin(math.radians(deg))
                        if _try_add(cx, cy, snap_mil=2.0 if is_6plus else 5.0):
                            gnd_via_pts.append((planned[-1].x, planned[-1].y))
                            companion_added += 1
                            placed = True
                            break
                    if placed:
                        break

    # 2. Ensure every GND pour zone has at least 2 interlayer anchor vias
    pour_anchors_added = 0
    for pr in pcb.pours:
        if (pr.net or "").strip().upper() != gnd_u:
            continue
        existing_in_pour = sum(
            1 for gx, gy in gnd_via_pts
            if _point_in_bbox(gx, gy, pr.bbox, pad=5.0)
        )
        if existing_in_pour >= 2:
            continue
        px1, py1, px2, py2 = pr.bbox
        cx, cy = 0.5 * (px1 + px2), 0.5 * (py1 + py2)
        for ox, oy in ((0, 0), (-120, 0), (120, 0), (0, -120), (0, 120), (-180, -120), (180, 120)):
            if existing_in_pour >= 2:
                break
            if _try_add(cx + ox, cy + oy):
                gnd_via_pts.append((planned[-1].x, planned[-1].y))
                existing_in_pour += 1
                pour_anchors_added += 1

    # 3. Board perimeter Faraday fence stitch vias (walks real rounded/custom polygon outline!)
    perimeter_added = 0
    if len(perim_outline) >= 3:
        ring_pts: list[tuple[float, float]] = []
        for idx_e in range(len(perim_outline)):
            ax_s, ay_s = perim_outline[idx_e]
            bx_s, by_s = perim_outline[(idx_e + 1) % len(perim_outline)]
            elen = math.hypot(bx_s - ax_s, by_s - ay_s)
            if elen < 15.0:
                continue
            n_st = max(1, int(elen // perim_pitch))
            for k_s in range(n_st):
                frac_s = k_s / float(n_st)
                ring_pts.append((ax_s + (bx_s - ax_s) * frac_s, ay_s + (by_s - ay_s) * frac_s))
        for rx, ry in ring_pts:
            if _try_add(rx, ry, snap_mil=2.0 if is_6plus else 5.0):
                gnd_via_pts.append((planned[-1].x, planned[-1].y))
                perimeter_added += 1
    else:
        x_lo, x_hi = bx1 + edge_in, bx2 - edge_in
        y_lo, y_hi = by1 + edge_in, by2 - edge_in
        if x_hi > x_lo + 100.0 and y_hi > y_lo + 100.0:
            n_x = max(2, int((x_hi - x_lo) / perim_pitch))
            n_y = max(2, int((y_hi - y_lo) / perim_pitch))
            ring_pts = []
            for i in range(n_x + 1):
                px = x_lo + (x_hi - x_lo) * i / n_x
                ring_pts.append((px, y_lo))
                ring_pts.append((px, y_hi))
            for j in range(1, n_y):
                py = y_lo + (y_hi - y_lo) * j / n_y
                ring_pts.append((x_lo, py))
                ring_pts.append((x_hi, py))
            for rx, ry in ring_pts:
                if _try_add(rx, ry):
                    gnd_via_pts.append((planned[-1].x, planned[-1].y))
                    perimeter_added += 1

    # 4. Full-field interior GND stitching via matrix (zero-jitter ruler-straight ortho OR staggered)
    interior_added = 0
    if ip_val >= 80.0:
        use_stagger = str(interior_grid_style or "ortho").strip().lower() == "staggered"
        inset_int = max(edge_in + 45.0, 95.0 if is_6plus else 135.0)
        ix_lo, ix_hi = bx1 + inset_int, bx2 - inset_int
        iy_lo, iy_hi = by1 + inset_int, by2 - inset_int
        row = 0
        yy = iy_lo
        while yy <= iy_hi:
            xx = ix_lo + (0.5 * ip_val if (use_stagger and row % 2) else 0.0)
            while xx <= ix_hi:
                if _try_add(xx, yy):
                    gnd_via_pts.append((planned[-1].x, planned[-1].y))
                    interior_added += 1
                xx += ip_val
            yy += ip_val
            row += 1

    # 5. Island-seeking & open-pocket stitcher (`v3.18`):
    #    (5a) Directly probe every 0-via or large 1-via rebuilt POURED GND island;
    #    (5b) Sweep open interior pockets whose nearest GND via is still > 0.85 * ip_val away.
    island_vias_added = 0
    if stitch_islands:
        min_island_sep = max(vd + clr, 36.0 if is_6plus else 55.0)
        for isl in getattr(pcb, "poured_islands", ()):
            if (isl.net or "").strip().upper() != gnd_u:
                continue
            if isl.width_mil < 22.0 or isl.height_mil < 22.0:
                continue
            ix1, iy1, ix2, iy2 = isl.bbox
            v_in = sum(
                1 for gx, gy in gnd_via_pts
                if ix1 - 10.0 <= gx <= ix2 + 10.0 and iy1 - 10.0 <= gy <= iy2 + 10.0
                and (len(isl.polygon) < 3 or point_in_polygon(gx, gy, isl.polygon, eps=10.0))
            )
            target_v = 2 if max(isl.width_mil, isl.height_mil) >= 240.0 else 1
            if v_in >= target_v:
                continue
            cx_i, cy_i = 0.5 * (ix1 + ix2), 0.5 * (iy1 + iy2)
            step_i = max(14.0 if is_6plus else 24.0, min(isl.width_mil, isl.height_mil) * 0.25)
            probe_pts: list[tuple[float, float]] = [(cx_i, cy_i)]
            # Sample interior grid points inside the island polygon sorted by distance from centroid
            nx_i = min(7, max(1, int(isl.width_mil // step_i)))
            ny_i = min(7, max(1, int(isl.height_mil // step_i)))
            for kx in range(nx_i):
                for ky in range(ny_i):
                    px_i = ix1 + (kx + 0.5) * (isl.width_mil / nx_i)
                    py_i = iy1 + (ky + 0.5) * (isl.height_mil / ny_i)
                    probe_pts.append((px_i, py_i))
            for px_i, py_i in probe_pts:
                if v_in >= target_v:
                    break
                if len(isl.polygon) >= 3 and not point_in_polygon(px_i, py_i, isl.polygon, eps=2.0):
                    continue
                if _try_add(px_i, py_i, snap_mil=1.0, min_same_net_sep=min_island_sep):
                    gnd_via_pts.append((planned[-1].x, planned[-1].y))
                    island_vias_added += 1
                    v_in += 1

        # (5b) Open-pocket sub-grid sweep when interior grid is active: rescues trapped pockets between grid lines
        if ip_val >= 80.0:
            sub_step = max(65.0 if is_6plus else 95.0, ip_val * 0.45)
            gap_thresh = ip_val * 0.85
            inset_sub = max(edge_in + 40.0, 85.0 if is_6plus else 120.0)
            yy = by1 + inset_sub
            while yy <= by2 - inset_sub:
                xx = bx1 + inset_sub
                while xx <= bx2 - inset_sub:
                    near_d = min((math.hypot(xx - gx, yy - gy) for gx, gy in gnd_via_pts), default=9999.0)
                    if near_d >= gap_thresh:
                        # Try center and 4 small jitter offsets to fit cleanly between traces/pads
                        for jx, jy in ((0.0, 0.0), (20.0, 0.0), (-20.0, 0.0), (0.0, 20.0), (0.0, -20.0)):
                            if _try_add(xx + jx, yy + jy, snap_mil=2.0 if is_6plus else 5.0):
                                gnd_via_pts.append((planned[-1].x, planned[-1].y))
                                island_vias_added += 1
                                break
                    xx += sub_step
                yy += sub_step

    return {
        "gnd_net": gnd_net,
        "via_spec_mil": [vd, hd],
        "clearance_mil": clr,
        "interior_pitch_mil": ip_val,
        "interior_grid_style": "staggered" if str(interior_grid_style or "ortho").strip().lower() == "staggered" else "ortho",
        "vias": planned,
        "stats": {
            "total_added": len(planned),
            "companion_return_vias": companion_added,
            "pour_anchor_vias": pour_anchors_added,
            "perimeter_fence_vias": perimeter_added,
            "interior_grid_vias": interior_added,
            "island_pocket_vias": island_vias_added,
            "skipped_inner_power_neck": skipped_inner_power_neck,
        },
    }


def render_signoff_layers_svg(pcb: ParsedPcb, signoff_report: dict[str, Any]) -> str:
    """Render a 2x2 per-layer PCB inspection sheet (L1 Top, L2 Inner1, L3 Inner2, L4 Bottom) + Sign-Off Header."""
    bx1, by1, bx2, by2 = pcb.board_bbox
    bw = max(bx2 - bx1, 300.0)
    bh = max(by2 - by1, 200.0)
    margin = max(bw, bh) * 0.08
    vx1, vy1 = bx1 - margin, by1 - margin
    vw, vh = bw + 2 * margin, bh + 2 * margin

    copper_active = active_copper_layers(pcb)
    inner_active = [lid for lid in copper_active if 15 <= lid <= 46]
    is_6plus_svg = len(inner_active) >= 4
    layer_count_lbl = f"{len(copper_active)}-Layer" if len(copper_active) >= 6 else "4-Layer"

    if is_6plus_svg:
        panel_specs = [
            (1, "L1 — Top Signal & Silkscreen", "#EF4444"),
            (15, "L2 — Inner1 Reference (GND)", "#10B981"),
            (16, "L3 — Inner2 Signal / Plane", "#F59E0B"),
            (17, "L4 — Inner3 Power / Signal", "#A855F7"),
            (18, "L5 — Inner4 Reference (GND)", "#14B8A6"),
            (2, f"L{len(copper_active)} — Bottom Signal & Vias", "#3B82F6"),
        ]
    else:
        panel_specs = [
            (1, "L1 — Top Signal & Silkscreen", "#EF4444"),
            (15, "L2 — Inner1 Reference (GND)", "#10B981"),
            (16, "L3 — Inner2 Power & Routing", "#F59E0B"),
            (2, "L4 — Bottom Signal & Vias", "#3B82F6"),
        ]

    num_rows = (len(panel_specs) + 1) // 2
    canvas_w = 1440
    header_h = 74
    panel_w = 700
    panel_h = 440
    gap = 16
    footer_h = 110
    total_h = header_h + panel_h * num_rows + gap * (num_rows + 1) + footer_h

    sm = signoff_report["summary"]
    passed = bool(signoff_report["passed"])
    badge_col = "#10B981" if passed else "#EF4444"
    badge_txt = "SIGNOFF PASS (0 ERRORS)" if passed else f"SIGNOFF FAIL ({sm['error_count']}E / {sm['warning_count']}W)"

    svg: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{canvas_w}" height="{total_h}" viewBox="0 0 {canvas_w} {total_h}">',
        '<rect width="100%" height="100%" fill="#091118"/>',
        f'<rect x="0" y="0" width="{canvas_w}" height="{header_h}" fill="#111C26"/>',
        f'<text x="24" y="30" fill="#F8FAFC" font-family="Segoe UI, sans-serif" font-size="19" font-weight="bold">'
        f'agent-eda-flow {layer_count_lbl} Production Sign-Off Sheet — {html.escape(pcb.title)}</text>',
        f'<text x="24" y="54" fill="#94A3B8" font-family="Consolas, monospace" font-size="13">'
        f'RF Stubs: {sm["rf_open_stubs"]} | 3W Crosstalk: {sm["crosstalk_3w_pairs"]} | Paid Vias: {sm["paid_microvias"]} | '
        f'Mask Dam: {sm["soldermask_dam_violations"]} | Silk Issues: {sm["silk_total_issues"]} | 0-Via Pours: {sm["floating_zero_via_pours"]}</text>',
        f'<rect x="{canvas_w - 290}" y="18" width="266" height="38" rx="6" fill="{badge_col}" fill-opacity="0.16" stroke="{badge_col}" stroke-width="1.8"/>',
        f'<text x="{canvas_w - 157}" y="42" text-anchor="middle" fill="{badge_col}" font-family="Consolas, monospace" font-size="14" font-weight="bold">{badge_txt}</text>',
    ]

    panels = [
        (
            lid,
            title,
            accent,
            16 + (idx % 2) * (panel_w + gap),
            header_h + gap + (idx // 2) * (panel_h + gap),
        )
        for idx, (lid, title, accent) in enumerate(panel_specs)
    ]

    scale = min((panel_w - 40) / vw, (panel_h - 56) / vh)

    for lid, title, accent, px0, py0 in panels:
        ox = px0 + (panel_w - vw * scale) / 2.0
        oy = py0 + 34 + (panel_h - 44 - vh * scale) / 2.0

        def tx(x: float, _ox: float = ox) -> float:
            return _ox + (x - vx1) * scale

        def ty(y: float, _oy: float = oy) -> float:
            return _oy + (vy1 + vh - y) * scale

        svg.append(f'<rect x="{px0}" y="{py0}" width="{panel_w}" height="{panel_h}" rx="8" fill="#0E1720" stroke="#1E293B" stroke-width="1.2"/>')
        svg.append(f'<rect x="{px0}" y="{py0}" width="{panel_w}" height="30" rx="8" fill="#132230"/>')
        svg.append(f'<circle cx="{px0 + 16}" cy="{py0 + 15}" r="5" fill="{accent}"/>')
        svg.append(f'<text x="{px0 + 28}" y="{py0 + 20}" fill="#E2E8F0" font-family="Segoe UI, sans-serif" font-size="13" font-weight="bold">{html.escape(title)}</text>')

        # Board outline (true rounded polygon when available)
        if len(pcb.board_outline) >= 3:
            ol_pts = " ".join(f"{tx(px):.1f},{ty(py):.1f}" for px, py in pcb.board_outline)
            svg.append(
                f'<polygon points="{ol_pts}" fill="#10231C" stroke="#34D399" stroke-width="1.4"/>'
            )
        else:
            svg.append(
                f'<rect x="{tx(bx1):.1f}" y="{ty(by2):.1f}" width="{bw * scale:.1f}" height="{bh * scale:.1f}" fill="#10231C" stroke="#34D399" stroke-width="1.4"/>'
            )
        # Pours on this layer
        for pr in pcb.pours:
            if pr.layer_id == lid:
                rx1, ry1, rx2, ry2 = pr.bbox
                svg.append(
                    f'<rect x="{tx(rx1):.1f}" y="{ty(ry2):.1f}" width="{max(2.0, (rx2 - rx1) * scale):.1f}" height="{max(2.0, (ry2 - ry1) * scale):.1f}" fill="{accent}" fill-opacity="0.14" stroke="{accent}" stroke-width="0.9" stroke-dasharray="4,2"/>'
                )
        # Keepout regions on this layer
        for reg in pcb.regions:
            if reg.layer_id == lid:
                rx1, ry1, rx2, ry2 = reg.bbox
                svg.append(
                    f'<rect x="{tx(rx1):.1f}" y="{ty(ry2):.1f}" width="{max(2.0, (rx2 - rx1) * scale):.1f}" height="{max(2.0, (ry2 - ry1) * scale):.1f}" fill="#DC2626" fill-opacity="0.16" stroke="#F87171" stroke-width="1" stroke-dasharray="3,2"/>'
                )
        # Tracks on this layer
        for t in pcb.tracks:
            if t.layer_id == lid:
                sw = max(1.0, min(4.0, t.width * scale))
                svg.append(
                    f'<line x1="{tx(t.x1):.1f}" y1="{ty(t.y1):.1f}" x2="{tx(t.x2):.1f}" y2="{ty(t.y2):.1f}" stroke="{accent}" stroke-width="{sw:.1f}" stroke-linecap="round" stroke-opacity="0.88"/>'
                )
        # Pads on this layer (or multi-layer THT = 12)
        for comp in pcb.components.values():
            for p in comp.pads:
                if p.layer_id in {lid, 12}:
                    pw = max(1.6, p.width * scale)
                    ph = max(1.6, p.height * scale)
                    pcol = "#F59E0B" if p.layer_id == 12 else accent
                    svg.append(
                        f'<rect x="{tx(p.x) - pw / 2:.1f}" y="{ty(p.y) - ph / 2:.1f}" width="{pw:.1f}" height="{ph:.1f}" fill="{pcol}" fill-opacity="0.85"/>'
                    )
        # All through-vias
        for v in pcb.vias:
            vr = max(1.4, (v.via_d / 2.0) * scale)
            vcol = "#22D3EE" if v.net.upper() == "GND" else "#EAB308"
            svg.append(f'<circle cx="{tx(v.x):.1f}" cy="{ty(v.y):.1f}" r="{vr:.1f}" fill="{vcol}" fill-opacity="0.85"/>')

        # Silkscreen on Top (L1) / Bottom (L4)
        if lid in {1, 2}:
            slid = 3 if lid == 1 else 4
            for s in pcb.silk_texts:
                if s.layer_id == slid and s.text.strip():
                    svg.append(
                        f'<text x="{tx(s.x):.1f}" y="{ty(s.y) + 3:.1f}" text-anchor="middle" fill="#F8FAFC" font-family="Consolas, monospace" font-size="8.5" fill-opacity="0.82">{html.escape(s.text.strip())}</text>'
                    )

    # Footer summary
    fy = header_h + panel_h * num_rows + gap * (num_rows + 1)
    svg.append(f'<rect x="16" y="{fy}" width="{canvas_w - 32}" height="{footer_h - 14}" rx="8" fill="#0F1A24" stroke="#1E293B"/>')
    findings = signoff_report.get("findings") or []
    if not findings:
        svg.append(
            f'<text x="32" y="{fy + 36}" fill="#34D399" font-family="Consolas, monospace" font-size="14" font-weight="bold">'
            f'ALL 5 FOURTH-ORDER SIGNOFF GATES PASSED — Zero RF stubs, zero paid microvias, zero solder-mask dam risks, zero floating pours, clean silkscreen.</text>'
        )
    else:
        svg.append(
            f'<text x="32" y="{fy + 24}" fill="#F8FAFC" font-family="Segoe UI, sans-serif" font-size="13" font-weight="bold">'
            f'Top Sign-Off Findings ({len(findings)} total):</text>'
        )
        for idx, f in enumerate(findings[:3]):
            col = "#FF4D4D" if f["severity"] == "error" else "#FBBF24"
            line = f"[{f['severity'].upper()}] {f['gate']} | {f['item']}: {f['msg']}"
            svg.append(
                f'<text x="32" y="{fy + 46 + idx * 18}" fill="{col}" font-family="Consolas, monospace" font-size="11.5">{html.escape(line[:165])}</text>'
            )

    svg.append("</svg>")
    return "\n".join(svg)


def run_signoff_file(
    project_path: Path,
    *,
    pcb_title: str | None = None,
    svg_out: Path | None = None,
    rf_target_width_mil: float | None = None,
    stackup_roles: dict[int | str, str] | None = None,
    diff_pairs: list[Any] | None = None,
    timing_groups: list[dict[str, Any]] | None = None,
    strict_3d: bool = False,
) -> dict[str, Any]:
    """Load `.eprj3` / `.epro2` / `.epcb2`, run fourth-order sign-off, and optionally emit multi-layer SVG."""
    docs = load_project_docs(project_path)
    pcb = parse_pcb_from_docs(docs, pcb_title=pcb_title)
    report = run_production_signoff(
        pcb,
        rf_target_width_mil=rf_target_width_mil,
        stackup_roles=stackup_roles,
        diff_pairs=diff_pairs,
        timing_groups=timing_groups,
        strict_3d=strict_3d,
    )
    if svg_out is not None:
        svg_out.parent.mkdir(parents=True, exist_ok=True)
        svg_out.write_text(render_signoff_layers_svg(pcb, report), encoding="utf-8")
        report["layers_svg"] = str(svg_out.resolve())
    return report


def run_ground_stitch_file(
    project_path: Path,
    *,
    out_path: Path | None = None,
    pcb_title: str | None = None,
    gnd_net: str = "GND",
    perimeter_pitch_mil: float | None = None,
    interior_pitch_mil: float | None = None,
    interior_grid_style: str = "ortho",
    corner_keepout_mil: float = 0.0,
    edge_inset_mil: float | None = None,
    via_diam_mil: float | None = None,
    hole_diam_mil: float | None = None,
    clearance_mil: float | None = None,
    stitch_islands: bool = True,
) -> dict[str, Any]:
    """Synthesize and write collision-free stackup-aware GND stitching vias into `.eprj3` / `.epro2` / `.epcb2`."""
    docs = load_project_docs(project_path)
    pcb = parse_pcb_from_docs(docs, pcb_title=pcb_title)
    before_islands = analyze_poured_islands_and_stitching(pcb, gnd_net=gnd_net)
    plan = plan_ground_stitch_vias(
        pcb,
        gnd_net=gnd_net,
        perimeter_pitch_mil=perimeter_pitch_mil,
        interior_pitch_mil=interior_pitch_mil,
        interior_grid_style=interior_grid_style,
        corner_keepout_mil=corner_keepout_mil,
        edge_inset_mil=edge_inset_mil,
        via_diam_mil=via_diam_mil,
        hole_diam_mil=hole_diam_mil,
        clearance_mil=clearance_mil,
        stitch_islands=stitch_islands,
    )
    written = write_pcb_patch(
        project_path,
        PcbPatch(vias=plan["vias"]),
        out_path=out_path,
        target_pcb_uuid=pcb.uuid,
    )
    from .provenance import record_build_provenance

    record_build_provenance(written, stage="ground-stitch")
    return {
        "ok": True,
        "pcb_title": pcb.title,
        "gnd_net": plan["gnd_net"],
        "via_spec_mil": plan["via_spec_mil"],
        "clearance_mil": plan["clearance_mil"],
        "interior_pitch_mil": plan["interior_pitch_mil"],
        "stats": plan["stats"],
        "before_stitching": {
            "gnd_vias_total": before_islands["gnd_vias_total"],
            "gnd_vias_per_cm2": before_islands["gnd_vias_per_cm2"],
            "dead_islands_total": before_islands["dead_islands_total"],
            "unstitched_islands_total": before_islands["unstitched_islands_total"],
        },
        "written_path": str(written),
    }
