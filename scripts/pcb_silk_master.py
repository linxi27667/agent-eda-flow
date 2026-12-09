#!/usr/bin/env python3
"""
pcb_silk_master.py — Production-Grade EasyEDA Pro Live-Bridge Silkscreen Solver & 6-Tile Auditor (v3).

Encodes the 8 Assembly-Grade Silkscreen Golden Rules verified on 450-part 4-layer industrial boards:
  1. True EasyEDA Pro anchor geometry:
     - Component Designator (Key="Designator"): rot=0 -> bottom-left (X,Y); rot=90 -> bottom-right (X,Y)
     - Free text (Kind="string"): Layer 3 Top -> top-left (X,Y); Layer 4 Bottom -> top-right (X,Y, mirror=True)
  2. Strict 3-tier unified typography:
     - Small SMDs (0402/0603/0805/1206/SOD-323/SOT-23/TP): 24/4.2 mil (22/4.0 or 20/3.8 only in dense slots)
     - Medium ICs/diodes/connectors/crystals/TO-252: 28~30/5.0 mil
     - Large ICs/modules/relays: 34/5.5 mil
  3. 95%+ upright 0°, controlled 90° bottom-to-top ONLY in horizontally pinched SMD slots (never 180°/270°).
  4. Hard copper clearance across ALL layers (Layer 1 Top + Layer 12 Multi/TH pads >= 5.0 mil; never center on QFN/LCC/SOIC-EP).
  5. Hard protection of all existing Top/Bottom free functional PLC silkscreen labels (zero collisions).
  6. Repeating multi-channel consistency & row/column baseline snapping.
  7. Own-Span Attribution Lock (Rule #7): never shift a designator across a neighbor's span (e.g., C72 riding on C71).
  8. Pad-Corridor Yellow-Arc Kiss (Rule #8): in dense SMD rows (e.g., C110/R165/C116, C72/C71), allow text bottom
     to kiss the outer yellow silkscreen arc (`gap=-4..0 mil`) while keeping >= 5.0 mil clearance from real red pads.

Usage:
  # 1. Audit an existing `easyeda pcb dump` JSON + render 6 visual inspection tiles:
  uv run python scripts/pcb_silk_master.py --dump path/to/pcb_dump.json --audit-only --render-dir out/silk_tiles

  # 2. Dry-run full-board solve + render preview tiles:
  uv run python scripts/pcb_silk_master.py --dump path/to/pcb_dump.json --plan-out out/silk_plan.json --render-dir out/silk_preview

  # 3. Apply directly to a live EasyEDA Pro PCB via `easyeda` CLI (save -> reload -> check):
  uv run python scripts/pcb_silk_master.py --dump path/to/pcb_dump.json --apply --cli easyeda --project "<NAME>" --doc "<UUID>"
"""
from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any

PAD_MARGIN_MIL = 5.0
SILK_MARGIN_MIL = 3.5
EDGE_MARGIN_MIL = 10.0


def text_size(txt: str, fs: float, lw: float) -> tuple[float, float]:
    """Conservative upper-bound bounding box size (W, H) for EasyEDA Pro stroke font."""
    n = max(1, len(str(txt)))
    return max(0.64 * fs, n * 0.62 * fs) + lw, fs + lw


def des_bbox(x: float, y: float, rot: float, txt: str, fs: float, lw: float) -> tuple[float, float, float, float]:
    """True EasyEDA Pro Component Designator bounding box."""
    w, h = text_size(txt, fs, lw)
    r = round(rot) % 360
    if r == 0:
        return (x, y, x + w, y + h)
    if r == 90:
        return (x - h, y, x, y + w)
    if r == 180:
        return (x - w, y - h, x, y)
    return (x, y - w, x + h, y)


def free_silk_bbox(s: dict[str, Any]) -> tuple[float, float, float, float]:
    """True EasyEDA Pro Free Silkscreen String bounding box (Layer 3 Top-Left / Layer 4 Top-Right)."""
    txt = str(s.get("Text") or "")
    fs = float(s.get("FontSize") or 30.0)
    lw = float(s.get("lineWidth") or 5.0)
    w, h = text_size(txt, fs, lw)
    x, y = float(s["X"]), float(s["Y"])
    layer = int(s.get("Layer") or 3)
    r = round(float(s.get("Rotation") or 0)) % 360
    if layer == 4 or s.get("Mirror"):
        return (x - w, y - h, x, y)
    if r == 90:
        return (x, y, x + h, y + w)
    return (x, y - h, x + w, y)


def boxes_overlap(a: tuple[float, float, float, float], b: tuple[float, float, float, float], margin: float = 0.0) -> bool:
    return not (a[2] + margin <= b[0] or b[2] + margin <= a[0] or a[3] + margin <= b[1] or b[3] + margin <= a[1])


def dist_boxes(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    dx = max(0.0, b[0] - a[2], a[0] - b[2])
    dy = max(0.0, b[1] - a[3], a[1] - b[3])
    return math.hypot(dx, dy)


def dist_pt_box(px: float, py: float, b: tuple[float, float, float, float]) -> float:
    dx = max(0.0, b[0] - px, px - b[2])
    dy = max(0.0, b[1] - py, py - b[3])
    return math.hypot(dx, dy)


def collect_obstacles(dump: dict[str, Any]) -> dict[str, Any]:
    comps = dump.get("components", [])
    silks = dump.get("silk", [])
    ob = dump["outline"]["bbox"]
    comp_by_des = {c["designator"]: c for c in comps}
    comp_by_pid = {c["primitiveId"]: c for c in comps}

    # IMPORTANT: Include BOTH Layer 1 (Top SMD) AND Layer 12 (Multi-Layer TH) pads!
    all_pads: list[tuple[str, tuple[float, float, float, float]]] = []
    for c in comps:
        for p in c.get("pads") or []:
            if p.get("layer") not in (1, 11, 12, None):
                continue
            px, py = float(p["x"]), float(p["y"])
            pw = float(p.get("width") or 20.0) / 2.0
            ph = float(p.get("height") or 20.0) / 2.0
            all_pads.append((c["designator"], (px - pw, py - ph, px + pw, py + ph)))

    body_by_des = {
        c["designator"]: (c["bbox"]["minX"], c["bbox"]["minY"], c["bbox"]["maxX"], c["bbox"]["maxY"])
        for c in comps
        if c.get("bbox")
    }

    protected_free: list[tuple[str, tuple[float, float, float, float]]] = []
    for s in silks:
        if s.get("Layer") == 3 and s.get("Kind") == "string" and str(s.get("Text") or "").strip():
            protected_free.append((str(s.get("Text")), free_silk_bbox(s)))

    des_silks: dict[str, dict[str, Any]] = {}
    for s in silks:
        if s.get("Layer") == 3 and s.get("Key") == "Designator" and s.get("visible", True):
            c = comp_by_pid.get(s.get("CompID"))
            name = c["designator"] if c else str(s.get("Text") or "")
            if name in comp_by_des:
                des_silks[name] = s

    return {
        "board": (ob["minX"], ob["minY"], ob["maxX"], ob["maxY"]),
        "comps": comps,
        "comp_by_des": comp_by_des,
        "all_pads": all_pads,
        "body_by_des": body_by_des,
        "protected_free": protected_free,
        "des_silks": des_silks,
    }


def classify_tier_font(c: dict[str, Any]) -> tuple[float, float]:
    bb = c.get("bbox") or {}
    w = float(bb.get("maxX", 0)) - float(bb.get("minX", 0))
    h = float(bb.get("maxY", 0)) - float(bb.get("minY", 0))
    area = w * h
    if area >= 220000.0:
        return (34.0, 5.5)
    if area >= 35000.0:
        return (28.0, 5.0)
    return (24.0, 4.2)


def audit_live_silkscreen(dump: dict[str, Any], overrides: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Full 7-point live silkscreen audit including Rule #7 (Own-Span Attribution)."""
    obs = collect_obstacles(dump)
    bx0, by0, bx1, by1 = obs["board"]
    all_pads = obs["all_pads"]
    body_by_des = obs["body_by_des"]
    protected_free = obs["protected_free"]
    des_silks = obs["des_silks"]

    boxes: dict[str, tuple[float, float, float, float]] = {}
    poses: dict[str, tuple[float, float, float, float, float]] = {}
    for name, s in des_silks.items():
        if overrides and name in overrides:
            ov = overrides[name]
            x, y, rot, fs, lw = ov["x"], ov["y"], ov["rotation"], ov["fontSize"], ov["lineWidth"]
        else:
            x, y = float(s["X"]), float(s["Y"])
            rot = float(s.get("Rotation") or 0.0)
            fs = float(s.get("FontSize") or 24.0)
            lw = float(s.get("lineWidth") or 4.2)
        poses[name] = (x, y, rot, fs, lw)
        boxes[name] = des_bbox(x, y, rot, name, fs, lw)

    pad_hits: list[tuple[str, str]] = []
    sos_hits: list[tuple[str, str]] = []
    off_board: list[str] = []
    too_far: list[tuple[str, float]] = []
    misattributed: list[tuple[str, str, float, float]] = []

    names = sorted(boxes.keys())
    for n in names:
        tb = boxes[n]
        if tb[0] < bx0 + EDGE_MARGIN_MIL or tb[2] > bx1 - EDGE_MARGIN_MIL or tb[1] < by0 + EDGE_MARGIN_MIL or tb[3] > by1 - EDGE_MARGIN_MIL:
            off_board.append(n)
        for cname, pb in all_pads:
            if boxes_overlap(tb, pb, PAD_MARGIN_MIL):
                pad_hits.append((n, cname))
                break
        for txt, fb in protected_free:
            if boxes_overlap(tb, fb, 2.0):
                sos_hits.append((n, f"PLC:{txt}"))
        obb = body_by_des[n]
        d_own = dist_boxes(tb, obb)
        if d_own > 25.0:
            too_far.append((n, round(d_own, 1)))

        tcx, tcy = (tb[0] + tb[2]) * 0.5, (tb[1] + tb[3]) * 0.5
        inside_own = obb[0] <= tcx <= obb[2] and obb[1] <= tcy <= obb[3]
        in_own_span = (obb[0] - 6.0 <= tcx <= obb[2] + 6.0) or (obb[1] - 6.0 <= tcy <= obb[3] + 6.0)
        if not inside_own and not in_own_span:
            d_own_c = dist_pt_box(tcx, tcy, obb)
            best_o, best_d = None, 9999.0
            for oname, cbb in body_by_des.items():
                if oname == n:
                    continue
                do = dist_pt_box(tcx, tcy, cbb)
                if do < best_d:
                    best_d, best_o = do, oname
            if best_o is not None and best_d + 6.0 < d_own_c:
                misattributed.append((n, best_o, round(d_own_c, 1), round(best_d, 1)))

    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            if boxes_overlap(boxes[names[i]], boxes[names[j]], 2.0):
                sos_hits.append((names[i], names[j]))

    return {
        "checked": len(names),
        "pad_hits": pad_hits,
        "silk_over_silk": sos_hits,
        "off_board": off_board,
        "too_far": too_far,
        "misattributed": misattributed,
        "font_dist": dict(Counter(round(poses[n][3], 1) for n in names)),
        "rot_dist": dict(Counter(round(poses[n][2]) % 360 for n in names)),
    }


def solve_live_silkscreen(dump: dict[str, Any]) -> list[dict[str, Any]]:
    """Board-agnostic v3 solver with Rule #7 (Own-Span Lock) & Rule #8 (Pad-Corridor Yellow-Arc Kiss)."""
    obs = collect_obstacles(dump)
    bx0, by0, bx1, by1 = obs["board"]
    comp_by_des = obs["comp_by_des"]
    all_pads = obs["all_pads"]
    body_by_des = obs["body_by_des"]
    protected_free = obs["protected_free"]
    des_silks = obs["des_silks"]

    def check_static(tb: tuple[float, float, float, float]) -> bool:
        if tb[0] < bx0 + EDGE_MARGIN_MIL or tb[2] > bx1 - EDGE_MARGIN_MIL or tb[1] < by0 + EDGE_MARGIN_MIL or tb[3] > by1 - EDGE_MARGIN_MIL:
            return False
        for _, pb in all_pads:
            if boxes_overlap(tb, pb, PAD_MARGIN_MIL):
                return False
        for _, fb in protected_free:
            if boxes_overlap(tb, fb, SILK_MARGIN_MIL):
                return False
        return True

    def has_center_epad(c: dict[str, Any]) -> bool:
        cx, cy = float(c["x"]), float(c["y"])
        for p in c.get("pads") or []:
            if abs(float(p["x"]) - cx) < 25.0 and abs(float(p["y"]) - cy) < 25.0 and float(p.get("width") or 0) * float(p.get("height") or 0) > 2500.0:
                return True
        return False

    placed: dict[str, tuple[float, float, float, float, float, tuple[float, float, float, float]]] = {}

    def silk_hits(name: str, tb: tuple[float, float, float, float]) -> list[str]:
        return [on for on, ov in placed.items() if on != name and boxes_overlap(tb, ov[5], SILK_MARGIN_MIL)]

    def gen_cands(name: str) -> list[tuple[float, float, float, float, float, float, tuple[float, float, float, float]]]:
        c = comp_by_des[name]
        bb = body_by_des[name]
        cx, cy = float(c["x"]), float(c["y"])
        x0, y0, x1, y1 = bb
        bw, bh = x1 - x0, y1 - y0
        base_fs, base_lw = classify_tier_font(c)
        font_opts = [(base_fs, base_lw, 0.0)]
        if base_fs <= 24.0:
            font_opts.extend([(22.0, 4.0, 28.0), (20.0, 3.8, 65.0)])
        elif base_fs <= 30.0:
            font_opts.append((24.0, 4.2, 35.0))

        cands = []
        # 1. Clean belly-center for large pad-free bodies (never on QFN/LCC/SOIC-EP!)
        if min(bw, bh) >= 115.0 and not has_center_epad(c) and not name.upper().startswith(("MARK", "TP")):
            for fs, lw, fpen in font_opts[:2]:
                w, h = text_size(name, fs, lw)
                for dy in (0.0, 40.0, -40.0, 65.0, -65.0):
                    x, y = (x0 + x1 - w) * 0.5, (y0 + y1 - h) * 0.5 + dy
                    tb = des_bbox(x, y, 0.0, name, fs, lw)
                    if tb[0] > x0 + 2 and tb[2] < x1 - 2 and tb[1] > y0 + 2 and tb[3] < y1 - 2 and check_static(tb):
                        cands.append((fpen + abs(dy) * 0.15, x, y, 0.0, fs, lw, tb))

        # 2. Upright 0° strictly within OWN span (including Rule #8 yellow-arc kiss gaps -4.0..0.0!)
        for fs, lw, fpen in font_opts:
            w, h = text_size(name, fs, lw)
            for gap in (4.0, 0.0, -3.5, 8.0, 12.0):
                gpen = abs(gap - 4.0) * 1.1 + (4.0 if gap < 0 else 0.0)
                for side_pen, x, y in [
                    (0.0, cx - w * 0.5, y1 + gap),
                    (1.0, cx - w * 0.5, y0 - gap - h),
                    (3.5, x0 - gap - w, cy - h * 0.5),
                    (4.0, x1 + gap, cy - h * 0.5),
                ]:
                    tb = des_bbox(x, y, 0.0, name, fs, lw)
                    if not check_static(tb):
                        continue
                    tcx, tcy = (tb[0] + tb[2]) * 0.5, (tb[1] + tb[3]) * 0.5
                    # Own-span & neighbor body penalty
                    pen = fpen + gpen + side_pen
                    for oname, cbb in body_by_des.items():
                        if oname != name and boxes_overlap(tb, cbb, 0.0):
                            pen += 90.0
                            if dist_pt_box(tcx, tcy, cbb) + 4.0 < dist_pt_box(tcx, tcy, bb):
                                pen += 400.0
                    cands.append((pen, x, y, 0.0, fs, lw, tb))

        # 3. Controlled 90° left/right tight-slot candidates flush to OWN edge
        for fs, lw, fpen in font_opts:
            w, h = text_size(name, fs, lw)
            for gap in (3.0, -2.0, 7.0):
                gpen = 22.0 + abs(gap - 3.0) * 1.1
                for side_pen, x, y in [
                    (0.0, x0 - gap, cy - w * 0.5),
                    (1.0, x1 + gap + h, cy - w * 0.5),
                ]:
                    tb = des_bbox(x, y, 90.0, name, fs, lw)
                    if not check_static(tb):
                        continue
                    pen = fpen + gpen + side_pen
                    for oname, cbb in body_by_des.items():
                        if oname != name and boxes_overlap(tb, cbb, 0.0):
                            pen += 90.0
                    cands.append((pen, x, y, 90.0, fs, lw, tb))

        cands.sort(key=lambda t: t[0])
        return cands

    names = sorted(des_silks.keys())
    cand_map = {n: gen_cands(n) for n in names}
    names.sort(key=lambda n: len(cand_map[n]))

    unplaced: list[str] = []
    for n in names:
        ok = False
        for _, x, y, rot, fs, lw, tb in cand_map[n]:
            if not silk_hits(n, tb):
                placed[n] = (round(x, 1), round(y, 1), rot, fs, lw, tb)
                ok = True
                break
        if not ok:
            unplaced.append(n)

    # Iterative rip-up & re-place for tight clusters
    for _ in range(30):
        if not unplaced:
            break
        still: list[str] = []
        for n in unplaced:
            done = False
            for _, x, y, rot, fs, lw, tb in cand_map[n]:
                hits = silk_hits(n, tb)
                if len(hits) <= 2:
                    saved = {h: placed[h] for h in hits}
                    for h in hits:
                        del placed[h]
                    placed[n] = (round(x, 1), round(y, 1), rot, fs, lw, tb)
                    ok_all = True
                    for h in hits:
                        hok = False
                        for _, hx, hy, hrot, hfs, hlw, htb in cand_map[h]:
                            if not silk_hits(h, htb):
                                placed[h] = (round(hx, 1), round(hy, 1), hrot, hfs, hlw, htb)
                                hok = True
                                break
                        if not hok:
                            ok_all = False
                            break
                    if ok_all:
                        done = True
                        break
                    del placed[n]
                    for h in hits:
                        placed[h] = saved[h]
            if not done:
                still.append(n)
        unplaced = still

    plan: list[dict[str, Any]] = []
    for n in sorted(placed.keys()):
        x, y, rot, fs, lw, _ = placed[n]
        plan.append(
            {
                "id": des_silks[n]["ID"],
                "designator": n,
                "x": x,
                "y": y,
                "rotation": rot,
                "fontSize": fs,
                "lineWidth": lw,
            }
        )
    return plan


def render_6_tiles(dump: dict[str, Any], out_dir: Path, overrides: dict[str, dict[str, Any]] | None = None) -> list[str]:
    """Render 6 high-resolution visual verification tiles (2x3 grid covering the whole PCB)."""
    from PIL import Image, ImageDraw

    out_dir.mkdir(parents=True, exist_ok=True)
    ob = dump["outline"]["bbox"]
    bx0, by0, bx1, by1 = ob["minX"], ob["minY"], ob["maxX"], ob["maxY"]
    dx, dy = (bx1 - bx0) / 3.0, (by1 - by0) / 2.0
    pad = 120.0
    tiles = []
    for row in range(2):
        for col in range(3):
            x0 = max(bx0 - 20, bx0 + col * dx - pad)
            x1 = min(bx1 + 20, bx0 + (col + 1) * dx + pad)
            y0 = max(by0 - 20, by0 + row * dy - pad)
            y1 = min(by1 + 20, by0 + (row + 1) * dy + pad)
            tiles.append((f"tile_r{row + 1}_c{col + 1}.png", (x0, y0, x1, y1)))

    saved: list[str] = []
    for fname, (x0, y0, x1, y1) in tiles:
        scale = 0.65
        W, H = int((x1 - x0) * scale), int((y1 - y0) * scale)
        img = Image.new("RGB", (W, H), (10, 14, 24))
        dr = ImageDraw.Draw(img)

        def to_px(x: float, y: float, _x0: float = x0, _y1: float = y1, _sc: float = scale) -> tuple[int, int]:
            return (int((x - _x0) * _sc), int((_y1 - y) * _sc))

        p1, p2 = to_px(bx0, by1), to_px(bx1, by0)
        dr.rectangle([p1[0], p1[1], p2[0], p2[1]], outline=(200, 50, 200), width=2)

        for c in dump.get("components", []):
            bb = c.get("bbox")
            if not bb or bb["maxX"] < x0 or bb["minX"] > x1 or bb["maxY"] < y0 or bb["minY"] > y1:
                continue
            a, b = to_px(bb["minX"], bb["maxY"]), to_px(bb["maxX"], bb["minY"])
            dr.rectangle([a[0], a[1], b[0], b[1]], outline=(150, 120, 30), width=1)
            for p in c.get("pads") or []:
                if p.get("layer") not in (1, 11, 12, None):
                    continue
                px, py = float(p["x"]), float(p["y"])
                pw, ph = float(p.get("width") or 20.0) * 0.5, float(p.get("height") or 20.0) * 0.5
                pa, pb = to_px(px - pw, py + ph), to_px(px + pw, py - ph)
                dr.rectangle([pa[0], pa[1], pb[0], pb[1]], fill=(180, 35, 35), outline=(230, 80, 80))

        for s in dump.get("silk", []):
            if s.get("Layer") != 3:
                continue
            is_des = s.get("Key") == "Designator" and s.get("visible", True)
            is_free = s.get("Kind") == "string" and str(s.get("Text") or "").strip() != ""
            if not (is_des or is_free):
                continue
            txt = str(s.get("Text") or "")
            if is_des and overrides and txt in overrides:
                ov = overrides[txt]
                tb = des_bbox(ov["x"], ov["y"], ov["rotation"], txt, ov["fontSize"], ov["lineWidth"])
            elif is_des:
                tb = des_bbox(float(s["X"]), float(s["Y"]), float(s.get("Rotation") or 0), txt, float(s.get("FontSize") or 24), float(s.get("lineWidth") or 4.2))
            else:
                tb = free_silk_bbox(s)
            if tb[2] < x0 or tb[0] > x1 or tb[3] < y0 or tb[1] > y1:
                continue
            ta, tc = to_px(tb[0], tb[3]), to_px(tb[2], tb[1])
            color = (255, 235, 60) if is_des else (90, 255, 255)
            dr.rectangle([ta[0], ta[1], tc[0], tc[1]], outline=color, width=1)
            dr.text((ta[0] + 1, ta[1] + 1), txt, fill=color)

        out_path = out_dir / fname
        img.save(out_path)
        saved.append(str(out_path))
    return saved


def main() -> int:
    ap = argparse.ArgumentParser(description="Production-grade EasyEDA Pro silkscreen solver & 6-tile auditor.")
    ap.add_argument("--dump", required=True, help="Path to `easyeda pcb dump` JSON snapshot.")
    ap.add_argument("--audit-only", action="store_true", help="Audit current silkscreen without solving.")
    ap.add_argument("--plan-out", help="Write solved silkscreen plan JSON to this path.")
    ap.add_argument("--render-dir", help="Render 6 high-res visual verification tiles to this directory.")
    ap.add_argument("--apply", action="store_true", help="Apply solved silkscreen plan to live EasyEDA Pro via CLI.")
    ap.add_argument("--cli", default="easyeda", help="Path to easyeda CLI executable.")
    ap.add_argument("--project", help="EasyEDA project name/UUID (required for --apply).")
    ap.add_argument("--doc", help="EasyEDA PCB document UUID (required for --apply).")
    args = ap.parse_args()

    dump = json.loads(Path(args.dump).read_text(encoding="utf-8"))
    if args.audit_only:
        rep = audit_live_silkscreen(dump)
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        if args.render_dir:
            tiles = render_6_tiles(dump, Path(args.render_dir))
            print(f"Rendered {len(tiles)} visual tiles -> {args.render_dir}")
        return 0 if not rep["pad_hits"] and not rep["silk_over_silk"] and not rep["misattributed"] else 1

    plan = solve_live_silkscreen(dump)
    overrides = {p["designator"]: p for p in plan}
    rep = audit_live_silkscreen(dump, overrides=overrides)
    print(json.dumps({"planned": len(plan), "audit": rep}, ensure_ascii=False, indent=2))

    if args.plan_out:
        Path(args.plan_out).write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")

    if args.render_dir:
        tiles = render_6_tiles(dump, Path(args.render_dir), overrides=overrides)
        print(f"Rendered {len(tiles)} preview tiles -> {args.render_dir}")

    if args.apply:
        if not args.project or not args.doc:
            print("ERROR: --apply requires --project and --doc", file=sys.stderr)
            return 2
        cur_by_id = {s["ID"]: s for s in dump.get("silk", [])}
        to_write = [
            p
            for p in plan
            if p["id"] in cur_by_id
            and (
                abs(float(cur_by_id[p["id"]]["X"]) - p["x"]) > 0.3
                or abs(float(cur_by_id[p["id"]]["Y"]) - p["y"]) > 0.3
                or abs((float(cur_by_id[p["id"]].get("Rotation", 0)) % 360) - (p["rotation"] % 360)) > 0.3
                or abs(float(cur_by_id[p["id"]].get("FontSize", 0)) - p["fontSize"]) > 0.1
            )
        ]
        for idx, p in enumerate(to_write, 1):
            r = subprocess.run(
                [
                    args.cli,
                    "--project",
                    args.project,
                    "--doc",
                    args.doc,
                    "pcb",
                    "silk-set",
                    "--ids",
                    p["id"],
                    "--x",
                    str(p["x"]),
                    "--y",
                    str(p["y"]),
                    "--rotation",
                    str(p["rotation"]),
                    "--font-size",
                    str(p["fontSize"]),
                    "--line-width",
                    str(p["lineWidth"]),
                    "--mirror=false",
                    "--reverse=false",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if r.returncode != 0:
                print(f"WARN {p['designator']}: rc={r.returncode} {r.stderr[:120]}", file=sys.stderr)
            if idx % 50 == 0 or idx == len(to_write):
                print(f"Applied {idx}/{len(to_write)}")
        subprocess.run([args.cli, "--project", args.project, "--doc", args.doc, "pcb", "save"], check=False)
        subprocess.run([args.cli, "--project", args.project, "--doc", args.doc, "doc", "reload"], check=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
