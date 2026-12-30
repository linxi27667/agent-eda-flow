"""Unified 3-View PCB Renderer, Anonymous Blind-Review Exporter & Objective Routing Quality Extractor (`v6.4`).

Shared by v6.4 engineering views and Section-6 blind comparative review:
  1. Three synchronized high-resolution views (scalable SVG + lossless RGB PNG via pure Python + NumPy,
     zero Pillow/Cairo requirement):
       - `functional_color`: native `NET.specialColor` functional coloring with legend & scale bar;
       - `per_layer_neutral`: neutral monochrome physical copper geometry (functional colors OFF,
         fixed `px_per_mm` scale, aligned physical crop window, strict anonymization when `anonymous=True`);
       - `unrouted_airwires`: dims routed copper and highlights ALL real disconnected airwires with
         exact `Ref.Pad` endpoints (never hides unrouted connections).
  2. `export_blind_review_pair`: exports matched-scale, aligned-window, metadata-stripped Round-1
     neutral views, Round-2 functional-color views, and Round-3 unrouted views with optional deterministic
     left/right blinding and isolated judge mapping output.
  3. `measure_routing_quality`: independent Section-6 objective routing quality extractor separating
     point-to-point vs multi-branch nets, fanout/trunk/compensation zones, bundling & order inversions,
     serpentine self-coupling & timing margins, per-domain decoupling loops, and engineering readability,
     exposing explicit denominators, units, unmeasured reasons, and worst-offender coordinates.
"""

from __future__ import annotations

import collections
import json
import math
import random
import re
import struct
import zlib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as _xml_escape

try:
    import numpy as np
except ImportError:  # pragma: no cover - optional PNG rasterizer dependency
    np = None  # type: ignore[assignment]

from .eprj3_parser import (
    ParsedPcb,
    PcbPad,
    PcbTrack,
    active_copper_layers,
    point_in_polygon,
)
from .pcb_audit import DIFF_SUFFIX_PAIRS
from .pcb_metrics import (
    _is_octilinear_seg,
    _seg_to_point_dist,
    _seg_to_seg_dist,
    compute_path_propagation_delay_ps,
)
from .pcb_writer import (
    build_native_net_attributes_from_manifest,
    read_native_net_attributes,
)

MIL_TO_MM = 0.0254
MM_TO_MIL = 1.0 / MIL_TO_MM

_NC_RE = re.compile(r"^(?:NC|N/C|NO_CONNECT|DNC\d*)$", re.IGNORECASE)
_GND_RE = re.compile(r"^(?:GND|AGND|DGND|PGND|VSS|VSSA|EARTH|GNDA|GNDD)(?:$|_|\d)", re.IGNORECASE)
_PWR_RE = re.compile(
    r"^(?:VDD|VCC|AVDD|AVCC|DVDD|PVDD|VBAT|VBUS|VSYS|VIN|VOUT|PWR|3V3|5V|1V8|1V2|1V1|0V8|24V|12V)",
    re.IGNORECASE,
)
_XTAL_REF_RE = re.compile(r"^(?:X|Y|OSC)\d+", re.IGNORECASE)

# Minimal 5x7 crisp bitmap font for dependency-free PNG labels (uppercase, digits, punctuation)
_FONT_5X7: dict[str, tuple[str, ...]] = {
    " ": ("00000", "00000", "00000", "00000", "00000", "00000", "00000"),
    "0": ("01110", "10001", "10011", "10101", "11001", "10001", "01110"),
    "1": ("00100", "01100", "00100", "00100", "00100", "00100", "01110"),
    "2": ("01110", "10001", "00001", "00110", "01000", "10000", "11111"),
    "3": ("11110", "00001", "00001", "01110", "00001", "00001", "11110"),
    "4": ("00010", "00110", "01010", "10010", "11111", "00010", "00010"),
    "5": ("11111", "10000", "11110", "00001", "00001", "10001", "01110"),
    "6": ("01110", "10000", "11110", "10001", "10001", "10001", "01110"),
    "7": ("11111", "00001", "00010", "00100", "01000", "01000", "01000"),
    "8": ("01110", "10001", "10001", "01110", "10001", "10001", "01110"),
    "9": ("01110", "10001", "10001", "01111", "00001", "00001", "01110"),
    "A": ("01110", "10001", "10001", "11111", "10001", "10001", "10001"),
    "B": ("11110", "10001", "10001", "11110", "10001", "10001", "11110"),
    "C": ("01110", "10001", "10000", "10000", "10000", "10001", "01110"),
    "D": ("11100", "10010", "10001", "10001", "10001", "10010", "11100"),
    "E": ("11111", "10000", "10000", "11110", "10000", "10000", "11111"),
    "F": ("11111", "10000", "10000", "11110", "10000", "10000", "10000"),
    "G": ("01110", "10001", "10000", "10111", "10001", "10001", "01110"),
    "H": ("10001", "10001", "10001", "11111", "10001", "10001", "10001"),
    "I": ("01110", "00100", "00100", "00100", "00100", "00100", "01110"),
    "J": ("00111", "00010", "00010", "00010", "10010", "10010", "01100"),
    "K": ("10001", "10010", "10100", "11000", "10100", "10010", "10001"),
    "L": ("10000", "10000", "10000", "10000", "10000", "10000", "11111"),
    "M": ("10001", "11011", "10101", "10101", "10001", "10001", "10001"),
    "N": ("10001", "11001", "10101", "10011", "10001", "10001", "10001"),
    "O": ("01110", "10001", "10001", "10001", "10001", "10001", "01110"),
    "P": ("11110", "10001", "10001", "11110", "10000", "10000", "10000"),
    "Q": ("01110", "10001", "10001", "10001", "10101", "10010", "01101"),
    "R": ("11110", "10001", "10001", "11110", "10100", "10010", "10001"),
    "S": ("01111", "10000", "10000", "01110", "00001", "00001", "11110"),
    "T": ("11111", "00100", "00100", "00100", "00100", "00100", "00100"),
    "U": ("10001", "10001", "10001", "10001", "10001", "10001", "01110"),
    "V": ("10001", "10001", "10001", "10001", "10001", "01010", "00100"),
    "W": ("10001", "10001", "10001", "10101", "10101", "11011", "10001"),
    "X": ("10001", "10001", "01010", "00100", "01010", "10001", "10001"),
    "Y": ("10001", "10001", "01010", "00100", "00100", "00100", "00100"),
    "Z": ("11111", "00001", "00010", "00100", "01000", "10000", "11111"),
    ".": ("00000", "00000", "00000", "00000", "00000", "01100", "01100"),
    "-": ("00000", "00000", "00000", "11111", "00000", "00000", "00000"),
    "_": ("00000", "00000", "00000", "00000", "00000", "00000", "11111"),
    ":": ("00000", "01100", "01100", "00000", "01100", "01100", "00000"),
    "/": ("00001", "00010", "00010", "00100", "01000", "01000", "10000"),
    "(": ("00010", "00100", "01000", "01000", "01000", "00100", "00010"),
    ")": ("01000", "00100", "00010", "00010", "00010", "00100", "01000"),
    "+": ("00000", "00100", "00100", "11111", "00100", "00100", "00000"),
    "#": ("01010", "11111", "01010", "01010", "11111", "01010", "00000"),
}


# ---------------------------------------------------------------------------
# Pure-Python + NumPy Anti-Aliased PNG Rasterizer & Encoder
# ---------------------------------------------------------------------------


def _hex_to_rgb(hex_str: str) -> tuple[int, int, int]:
    s = hex_str.strip().lstrip("#")
    if len(s) == 3:
        s = "".join(c * 2 for c in s)
    if len(s) != 6:
        return (180, 190, 200)
    return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))


def _require_numpy() -> Any:
    if np is None:
        raise RuntimeError(
            "NumPy is required for PNG rasterization in board_views; install numpy or request formats=('svg',)."
        )
    return np


def _encode_png_rgb(img: np.ndarray) -> bytes:
    """Encode an `(H, W, 3)` uint8 NumPy array into a standard lossless 8-bit RGB PNG."""
    _require_numpy()
    h, w, c = img.shape
    if c != 3:
        raise ValueError(f"Expected RGB (H, W, 3) array, got {img.shape}")
    arr = np.ascontiguousarray(img, dtype=np.uint8)
    raw = b"".join(b"\x00" + arr[row].tobytes() for row in range(h))
    compressed = zlib.compress(raw, level=6)

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", compressed) + _chunk(b"IEND", b"")


def _blend_mask(img: np.ndarray, y0: int, y1: int, x0: int, x1: int, alpha_mask: np.ndarray, rgb: tuple[int, int, int]) -> None:
    if y1 <= y0 or x1 <= x0:
        return
    sub = img[y0:y1, x0:x1]
    a = alpha_mask[..., None]
    col = np.array(rgb, dtype=np.float32)
    blended = sub.astype(np.float32) * (1.0 - a) + col * a
    img[y0:y1, x0:x1] = np.clip(blended, 0.0, 255.0).astype(np.uint8)


def _draw_capsule(
    img: np.ndarray,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    radius: float,
    rgb: tuple[int, int, int],
    alpha: float = 1.0,
) -> None:
    h, w, _ = img.shape
    r = max(0.55, float(radius))
    pad = int(math.ceil(r + 1.5))
    bx0 = max(0, int(math.floor(min(x1, x2))) - pad)
    bx1 = min(w, int(math.ceil(max(x1, x2))) + pad + 1)
    by0 = max(0, int(math.floor(min(y1, y2))) - pad)
    by1 = min(h, int(math.ceil(max(y1, y2))) + pad + 1)
    if bx1 <= bx0 or by1 <= by0:
        return

    xs = np.arange(bx0, bx1, dtype=np.float32)[None, :]
    ys = np.arange(by0, by1, dtype=np.float32)[:, None]
    dx = x2 - x1
    dy = y2 - y1
    l2 = dx * dx + dy * dy
    if l2 < 1e-6:
        dist = np.hypot(xs - x1, ys - y1)
    else:
        t = np.clip(((xs - x1) * dx + (ys - y1) * dy) / l2, 0.0, 1.0)
        dist = np.hypot(xs - (x1 + t * dx), ys - (y1 + t * dy))
    cov = np.clip(r + 0.5 - dist, 0.0, 1.0) * float(alpha)
    if np.any(cov > 0.01):
        _blend_mask(img, by0, by1, bx0, bx1, cov, rgb)


def _draw_circle(
    img: np.ndarray,
    cx: float,
    cy: float,
    radius: float,
    rgb: tuple[int, int, int],
    alpha: float = 1.0,
) -> None:
    h, w, _ = img.shape
    r = max(0.6, float(radius))
    pad = int(math.ceil(r + 1.5))
    bx0 = max(0, int(math.floor(cx)) - pad)
    bx1 = min(w, int(math.ceil(cx)) + pad + 1)
    by0 = max(0, int(math.floor(cy)) - pad)
    by1 = min(h, int(math.ceil(cy)) + pad + 1)
    if bx1 <= bx0 or by1 <= by0:
        return
    xs = np.arange(bx0, bx1, dtype=np.float32)[None, :]
    ys = np.arange(by0, by1, dtype=np.float32)[:, None]
    dist = np.hypot(xs - cx, ys - cy)
    cov = np.clip(r + 0.5 - dist, 0.0, 1.0) * float(alpha)
    if np.any(cov > 0.01):
        _blend_mask(img, by0, by1, bx0, bx1, cov, rgb)


def _draw_rect(
    img: np.ndarray,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    rgb: tuple[int, int, int],
    alpha: float = 1.0,
) -> None:
    h, w, _ = img.shape
    ix0 = max(0, int(round(min(x0, x1))))
    ix1 = min(w, max(ix0 + 1, int(round(max(x0, x1)))))
    iy0 = max(0, int(round(min(y0, y1))))
    iy1 = min(h, max(iy0 + 1, int(round(max(y0, y1)))))
    if ix1 <= ix0 or iy1 <= iy0:
        return
    if alpha >= 0.99:
        img[iy0:iy1, ix0:ix1] = rgb
    else:
        mask = np.full((iy1 - iy0, ix1 - ix0), float(alpha), dtype=np.float32)
        _blend_mask(img, iy0, iy1, ix0, ix1, mask, rgb)


def _draw_dashed_line(
    img: np.ndarray,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    radius: float,
    dash_px: float,
    rgb: tuple[int, int, int],
    alpha: float = 0.95,
) -> None:
    dist = math.hypot(x2 - x1, y2 - y1)
    if dist < 1e-3:
        return
    ux, uy = (x2 - x1) / dist, (y2 - y1) / dist
    step = max(3.0, dash_px)
    s = 0.0
    while s < dist:
        e = min(dist, s + step * 0.6)
        _draw_capsule(img, x1 + ux * s, y1 + uy * s, x1 + ux * e, y1 + uy * e, radius, rgb, alpha=alpha)
        s += step


def _draw_text(
    img: np.ndarray,
    x: int,
    y: int,
    text: str,
    rgb: tuple[int, int, int],
    scale: int = 1,
) -> None:
    h, w, _ = img.shape
    sc = max(1, int(scale))
    cur_x = int(x)
    for ch in text.upper():
        glyph = _FONT_5X7.get(ch, _FONT_5X7[" "])
        for row_i, row_s in enumerate(glyph):
            for col_i, bit in enumerate(row_s):
                if bit == "1":
                    px0 = cur_x + col_i * sc
                    py0 = y + row_i * sc
                    if 0 <= px0 < w and 0 <= py0 < h:
                        img[py0 : min(h, py0 + sc), px0 : min(w, px0 + sc)] = rgb
        cur_x += 6 * sc


# ---------------------------------------------------------------------------
# True Physical Connectivity & Unrouted Airwires Extractor
# ---------------------------------------------------------------------------


def extract_unrouted_airwires(pcb: ParsedPcb) -> dict[str, Any]:
    """Independently compute ALL real unrouted airwires with exact `Ref.Pad` endpoints, separating:
      - true unrouted signal airwires vs power/GND airwires;
      - zero-track nets vs partial-stub disconnected nets;
      - projected 2D cross-layer crossings (explicitly distinguished from shorts and airwires).

    NEVER hides any unrouted connection.
    """
    pads_by_key: dict[str, list[tuple[str, PcbPad]]] = {}
    display_by_key: dict[str, str] = {}
    for ref, comp in sorted(pcb.components.items()):
        for pad in comp.pads:
            net = (pad.net or "").strip()
            if net and not _NC_RE.match(net):
                k = net.upper()
                pads_by_key.setdefault(k, []).append((ref, pad))
                display_by_key.setdefault(k, net)

    tracks_by_key: dict[str, list[PcbTrack]] = collections.defaultdict(list)
    for t in pcb.tracks:
        net = (t.net or "").strip()
        if net:
            tracks_by_key[net.upper()].append(t)

    vias_by_key: dict[str, list[tuple[float, float, float]]] = collections.defaultdict(list)
    for v in pcb.vias:
        net = (v.net or "").strip()
        if net:
            vias_by_key[net.upper()].append((v.x, v.y, max(v.via_d, v.hole_d) * 0.5))
    for fv in pcb.footprint_vias:
        net = (fv.net or "").strip()
        if net:
            vias_by_key[net.upper()].append((fv.x, fv.y, max(fv.via_d, fv.hole_d) * 0.5))

    pours_by_key: dict[str, list[Any]] = collections.defaultdict(list)
    all_pours_by_layer: dict[int, list[Any]] = collections.defaultdict(list)
    for pr in (*pcb.pours, *getattr(pcb, "fills", ())):
        net = (pr.net or "").strip()
        if net:
            pours_by_key[net.upper()].append(pr)
            all_pours_by_layer[pr.layer_id].append(pr)

    def _pt_in_pour(px: float, py: float, pr_obj: Any, net_key_u: str) -> bool:
        bx1, by1, bx2, by2 = pr_obj.bbox
        if not (bx1 - 5.0 <= px <= bx2 + 5.0 and by1 - 5.0 <= py <= by2 + 5.0):
            return False
        poly = getattr(pr_obj, "polygon", None)
        if poly and len(poly) >= 3 and not point_in_polygon(px, py, poly, eps=5.0):
            return False
        pr_ord = int(getattr(pr_obj, "order", 0))
        for other in all_pours_by_layer.get(pr_obj.layer_id, ()):
            if other is pr_obj or (other.net or "").strip().upper() == net_key_u:
                continue
            if int(getattr(other, "order", 0)) < pr_ord:
                obx1, oby1, obx2, oby2 = other.bbox
                if obx1 <= px <= obx2 and oby1 <= py <= oby2:
                    opoly = getattr(other, "polygon", None)
                    if not opoly or len(opoly) < 3 or point_in_polygon(px, py, opoly, eps=-1.0):
                        return False
        return True

    airwires: list[dict[str, Any]] = []
    unrouted_nets: list[str] = []
    unrouted_signal_nets: list[str] = []
    zero_track_nets: list[str] = []
    partial_stub_nets: list[str] = []
    total_multi_pad_nets = 0
    total_signal_multi_pad_nets = 0
    routed_signal_nets = 0

    for net_key, ref_pads in sorted(pads_by_key.items()):
        if len(ref_pads) < 2:
            continue
        net_name = display_by_key[net_key]
        is_pwr_gnd = bool(_GND_RE.match(net_name) or _PWR_RE.match(net_name))
        total_multi_pad_nets += 1
        if not is_pwr_gnd:
            total_signal_multi_pad_nets += 1

        tlist = tracks_by_key.get(net_key, [])
        vlist = vias_by_key.get(net_key, [])
        prlist = pours_by_key.get(net_key, [])

        n_pads = len(ref_pads)
        n_trks = len(tlist)
        n_vias = len(vlist)
        n_pours = len(prlist)
        parent = list(range(n_pads + n_trks + n_vias + n_pours))

        def _find(a: int, _p: list[int] = parent) -> int:
            while _p[a] != a:
                _p[a] = _p[_p[a]]
                a = _p[a]
            return a

        def _union(a: int, b: int, _p: list[int] = parent) -> None:
            ra, rb = _find(a, _p), _find(b, _p)
            if ra != rb:
                _p[rb] = ra

        trk_off = n_pads
        via_off = n_pads + n_trks
        pour_off = via_off + n_vias

        if prlist:
            for pi, pr in enumerate(prlist):
                plid = pr.layer_id
                pnode = pour_off + pi
                for i, (_ref, p) in enumerate(ref_pads):
                    if p.layer_id in {plid, 12} and _pt_in_pour(p.x, p.y, pr, net_key):
                        _union(i, pnode)
                for vi, (vx, vy, _vr) in enumerate(vlist):
                    if _pt_in_pour(vx, vy, pr, net_key):
                        _union(via_off + vi, pnode)
                for ti, t in enumerate(tlist):
                    if t.layer_id == plid and (_pt_in_pour(t.x1, t.y1, pr, net_key) or _pt_in_pour(t.x2, t.y2, pr, net_key)):
                        _union(trk_off + ti, pnode)

        for i in range(n_pads):
            pa = ref_pads[i][1]
            for j in range(i + 1, n_pads):
                pb = ref_pads[j][1]
                if pa.layer_id != 12 and pb.layer_id != 12 and pa.layer_id != pb.layer_id:
                    continue
                if abs(pa.x - pb.x) <= 0.5 * (pa.width + pb.width) + 2.0 and abs(pa.y - pb.y) <= 0.5 * (pa.height + pb.height) + 2.0:
                    _union(i, j)

        t_bboxes = [(min(t.x1, t.x2), min(t.y1, t.y2), max(t.x1, t.x2), max(t.y1, t.y2)) for t in tlist]
        for i, ta in enumerate(tlist):
            ax1, ay1, ax2, ay2 = t_bboxes[i]
            for j in range(i + 1, n_trks):
                tb = tlist[j]
                if tb.layer_id != ta.layer_id:
                    continue
                tol = max(2.0, 0.5 * (ta.width + tb.width) + 0.5)
                bx1, by1, bx2, by2 = t_bboxes[j]
                if ax2 + tol < bx1 or bx2 + tol < ax1 or ay2 + tol < by1 or by2 + tol < ay1:
                    continue
                if _seg_to_seg_dist(ta.x1, ta.y1, ta.x2, ta.y2, tb.x1, tb.y1, tb.x2, tb.y2) <= tol:
                    _union(trk_off + i, trk_off + j)
            for vi, (vx, vy, vr) in enumerate(vlist):
                tol_v = max(2.0, vr + ta.width * 0.5 + 0.5)
                if ax1 - tol_v <= vx <= ax2 + tol_v and ay1 - tol_v <= vy <= ay2 + tol_v:
                    if _seg_to_point_dist(ta.x1, ta.y1, ta.x2, ta.y2, vx, vy) <= tol_v:
                        _union(trk_off + i, via_off + vi)
            for pi, (_ref, pp) in enumerate(ref_pads):
                if pp.layer_id not in {ta.layer_id, 12}:
                    continue
                tol_p = max(1.5, ta.width * 0.5 + 1.0)
                px1, py1 = pp.x - pp.width * 0.5, pp.y - pp.height * 0.5
                px2, py2 = pp.x + pp.width * 0.5, pp.y + pp.height * 0.5
                if ax2 + tol_p < px1 or px2 + tol_p < ax1 or ay2 + tol_p < py1 or py2 + tol_p < ay1:
                    continue
                if _seg_to_point_dist(ta.x1, ta.y1, ta.x2, ta.y2, pp.x, pp.y) <= max(pp.width, pp.height) * 0.5 + tol_p:
                    # Exact segment-to-pad-rect check
                    if (
                        min(
                            _seg_to_point_dist(ta.x1, ta.y1, ta.x2, ta.y2, px1, py1),
                            _seg_to_point_dist(ta.x1, ta.y1, ta.x2, ta.y2, px2, py1),
                            _seg_to_point_dist(ta.x1, ta.y1, ta.x2, ta.y2, px2, py2),
                            _seg_to_point_dist(ta.x1, ta.y1, ta.x2, ta.y2, px1, py2),
                        ) <= tol_p
                        or (px1 - tol_p <= ta.x1 <= px2 + tol_p and py1 - tol_p <= ta.y1 <= py2 + tol_p)
                        or (px1 - tol_p <= ta.x2 <= px2 + tol_p and py1 - tol_p <= ta.y2 <= py2 + tol_p)
                        or _seg_to_point_dist(ta.x1, ta.y1, ta.x2, ta.y2, pp.x, pp.y) <= min(pp.width, pp.height) * 0.5 + tol_p
                    ):
                        _union(pi, trk_off + i)

        for pi, (_ref, pp) in enumerate(ref_pads):
            for vi, (vx, vy, vr) in enumerate(vlist):
                if abs(vx - pp.x) <= pp.width * 0.5 + vr + 1.5 and abs(vy - pp.y) <= pp.height * 0.5 + vr + 1.5:
                    _union(pi, via_off + vi)

        # Group pads into disconnected copper islands
        islands_map: dict[int, list[tuple[str, PcbPad]]] = collections.defaultdict(list)
        for pi, item in enumerate(ref_pads):
            islands_map[_find(pi)].append(item)

        if len(islands_map) <= 1:
            if not is_pwr_gnd:
                routed_signal_nets += 1
            continue

        unrouted_nets.append(net_name)
        if not is_pwr_gnd:
            unrouted_signal_nets.append(net_name)
        is_zero = len(tlist) == 0 and len(prlist) == 0
        if is_zero:
            zero_track_nets.append(net_name)
        else:
            partial_stub_nets.append(net_name)

        # Standard O(k^2) Prim MST across disconnected pad islands to emit exact minimal airwire connections
        isl_list = list(islands_map.values())
        k_isl = len(isl_list)
        if k_isl >= 2:
            def _closest_pair(
                ia: int,
                ib: int,
                _isl: list[list[tuple[str, PcbPad]]] = isl_list,
            ) -> tuple[float, tuple[str, PcbPad], tuple[str, PcbPad]]:
                la, lb = _isl[ia], _isl[ib]
                bd = 1e18
                ba, bb = la[0], lb[0]
                for ra, pa in la:
                    ax, ay = pa.x, pa.y
                    for rb, pb in lb:
                        d = math.hypot(ax - pb.x, ay - pb.y)
                        if d < bd:
                            bd = d
                            ba, bb = (ra, pa), (rb, pb)
                return bd, ba, bb

            in_tree = [False] * k_isl
            in_tree[0] = True
            best_edge: list[tuple[float, tuple[str, PcbPad], tuple[str, PcbPad]] | None] = [None] * k_isl
            for j in range(1, k_isl):
                best_edge[j] = _closest_pair(0, j)

            for _step in range(k_isl - 1):
                nxt_j = -1
                best_d = 1e18
                for j in range(1, k_isl):
                    if not in_tree[j]:
                        be = best_edge[j]
                        if be is not None and be[0] < best_d:
                            best_d = be[0]
                            nxt_j = j
                if nxt_j < 0:
                    break
                be_win = best_edge[nxt_j]
                assert be_win is not None
                _, (ra, pa), (rb, pb) = be_win
                in_tree[nxt_j] = True
                airwires.append(
                    {
                        "net": net_name,
                        "is_power_or_gnd": is_pwr_gnd,
                        "zero_track_net": is_zero,
                        "from_ref": ra,
                        "from_pad": str(pa.num),
                        "from_label": f"{ra}.{pa.num}",
                        "from_xy_mil": [round(pa.x, 2), round(pa.y, 2)],
                        "from_xy_mm": [round(pa.x * MIL_TO_MM, 3), round(pa.y * MIL_TO_MM, 3)],
                        "to_ref": rb,
                        "to_pad": str(pb.num),
                        "to_label": f"{rb}.{pb.num}",
                        "to_xy_mil": [round(pb.x, 2), round(pb.y, 2)],
                        "to_xy_mm": [round(pb.x * MIL_TO_MM, 3), round(pb.y * MIL_TO_MM, 3)],
                        "distance_mil": round(best_d, 2),
                        "distance_mm": round(best_d * MIL_TO_MM, 3),
                    }
                )
                for j in range(1, k_isl):
                    if not in_tree[j]:
                        cand = _closest_pair(nxt_j, j)
                        cur_be = best_edge[j]
                        if cur_be is None or cand[0] < cur_be[0]:
                            best_edge[j] = cand

    # Count 2D projected cross-layer crossings separately from airwires/shorts using spatial hashing
    projected_crossings = 0
    bucket_sz = 120.0
    buckets: dict[tuple[int, int], list[int]] = collections.defaultdict(list)
    trks = pcb.tracks
    for idx, t in enumerate(trks):
        ix0 = int(math.floor(min(t.x1, t.x2) / bucket_sz))
        ix1 = int(math.floor(max(t.x1, t.x2) / bucket_sz))
        iy0 = int(math.floor(min(t.y1, t.y2) / bucket_sz))
        iy1 = int(math.floor(max(t.y1, t.y2) / bucket_sz))
        for ix in range(ix0, ix1 + 1):
            for iy in range(iy0, iy1 + 1):
                buckets[(ix, iy)].append(idx)

    def _proper_cross(a: PcbTrack, b: PcbTrack) -> bool:
        def _ori(px: float, py: float, qx: float, qy: float, rx: float, ry: float) -> float:
            return (qx - px) * (ry - py) - (qy - py) * (rx - px)

        o1 = _ori(a.x1, a.y1, a.x2, a.y2, b.x1, b.y1)
        o2 = _ori(a.x1, a.y1, a.x2, a.y2, b.x2, b.y2)
        o3 = _ori(b.x1, b.y1, b.x2, b.y2, a.x1, a.y1)
        o4 = _ori(b.x1, b.y1, b.x2, b.y2, a.x2, a.y2)
        return (o1 * o2 < -1e-3) and (o3 * o4 < -1e-3)

    checked_pairs: set[tuple[int, int]] = set()
    for cell_idxs in buckets.values():
        if len(cell_idxs) < 2 or len(cell_idxs) > 120:
            # Skip ultra-dense BGA pad cells only if huge, else check all
            c_lim = cell_idxs[:120]
        else:
            c_lim = cell_idxs
        m = len(c_lim)
        for i in range(m):
            ia = c_lim[i]
            ta = trks[ia]
            for j in range(i + 1, m):
                ib = c_lim[j]
                tb = trks[ib]
                if ta.layer_id == tb.layer_id:
                    continue
                pk = (ia, ib) if ia < ib else (ib, ia)
                if pk in checked_pairs:
                    continue
                checked_pairs.add(pk)
                if _proper_cross(ta, tb):
                    projected_crossings += 1

    signal_airwires = [aw for aw in airwires if not aw["is_power_or_gnd"]]
    power_airwires = [aw for aw in airwires if aw["is_power_or_gnd"]]
    return {
        "total_multi_pad_nets": total_multi_pad_nets,
        "total_signal_multi_pad_nets": total_signal_multi_pad_nets,
        "routed_signal_nets": routed_signal_nets,
        "signal_routed_ratio": round(routed_signal_nets / max(1, total_signal_multi_pad_nets), 4),
        "unrouted_net_count": len(unrouted_nets),
        "unrouted_signal_net_count": len(unrouted_signal_nets),
        "zero_track_net_count": len(zero_track_nets),
        "partial_stub_net_count": len(partial_stub_nets),
        "unrouted_airwire_count": len(airwires),
        "signal_airwire_count": len(signal_airwires),
        "power_gnd_airwire_count": len(power_airwires),
        "projected_cross_layer_crossings": projected_crossings,
        "unrouted_nets": unrouted_nets,
        "unrouted_signal_nets": unrouted_signal_nets,
        "zero_track_nets": zero_track_nets,
        "partial_stub_nets": partial_stub_nets,
        "airwires": airwires,
    }


# ---------------------------------------------------------------------------
# Three Synchronized Views (SVG + PNG) & Anonymous Blind-Review Exporter
# ---------------------------------------------------------------------------


def _resolve_crop_mil(
    pcb: ParsedPcb,
    crop_mil: tuple[float, float, float, float] | None,
    crop_mm: tuple[float, float, float, float] | None,
    pad_mil: float = 80.0,
) -> tuple[float, float, float, float]:
    if crop_mil is not None:
        return (
            min(float(crop_mil[0]), float(crop_mil[2])),
            min(float(crop_mil[1]), float(crop_mil[3])),
            max(float(crop_mil[0]), float(crop_mil[2])),
            max(float(crop_mil[1]), float(crop_mil[3])),
        )
    if crop_mm is not None:
        return (
            min(float(crop_mm[0]), float(crop_mm[2])) * MM_TO_MIL,
            min(float(crop_mm[1]), float(crop_mm[3])) * MM_TO_MIL,
            max(float(crop_mm[0]), float(crop_mm[2])) * MM_TO_MIL,
            max(float(crop_mm[1]), float(crop_mm[3])) * MM_TO_MIL,
        )
    bx1, by1, bx2, by2 = pcb.board_bbox
    if bx2 <= bx1 or by2 <= by1:
        xs = [t.x1 for t in pcb.tracks] + [t.x2 for t in pcb.tracks] + [c.x for c in pcb.components.values()]
        ys = [t.y1 for t in pcb.tracks] + [t.y2 for t in pcb.tracks] + [c.y for c in pcb.components.values()]
        if xs and ys:
            bx1, by1, bx2, by2 = min(xs), min(ys), max(xs), max(ys)
        else:
            bx1, by1, bx2, by2 = 0.0, 0.0, 2000.0, 1500.0
    return (bx1 - pad_mil, by1 - pad_mil, bx2 + pad_mil, by2 + pad_mil)


def _choose_scale_bar_mm(view_w_mm: float) -> float:
    for cand in (50.0, 20.0, 10.0, 5.0, 2.0, 1.0, 0.5):
        if cand <= view_w_mm * 0.35:
            return cand
    return 1.0


def _render_canvas_common(
    pcb: ParsedPcb,
    *,
    view_type: str,
    crop_box: tuple[float, float, float, float],
    px_per_mm: float,
    bg_hex: str,
    outline_hex: str,
    tracks_to_draw: list[tuple[PcbTrack, str, float]],  # (track, hex_color, alpha)
    pads_to_draw: list[tuple[PcbPad, str, float]],
    vias_to_draw: list[tuple[Any, str, str]],  # (via, ring_hex, hole_hex)
    airwires_to_draw: list[dict[str, Any]] | None = None,
    legend_entries: list[tuple[str, str]] | None = None,
    header_label: str | None = None,
    formats: Sequence[str] = ("svg", "png"),
    out_base_path: Path | None = None,
    show_airwire_labels: bool = True,
) -> dict[str, Any]:
    vx1, vy1, vx2, vy2 = crop_box
    view_w_mil = max(10.0, vx2 - vx1)
    view_h_mil = max(10.0, vy2 - vy1)
    view_w_mm = view_w_mil * MIL_TO_MM
    view_h_mm = view_h_mil * MIL_TO_MM

    px_per_mil = float(px_per_mm) * MIL_TO_MM
    margin_px = 28
    legend_w_px = 210 if legend_entries else 0
    header_h_px = 26 if header_label else 0
    board_w_px = max(64, int(round(view_w_mm * px_per_mm)))
    board_h_px = max(64, int(round(view_h_mm * px_per_mm)))
    total_w_px = board_w_px + 2 * margin_px + legend_w_px
    total_h_px = board_h_px + 2 * margin_px + header_h_px

    def _to_px(xm: float, ym: float) -> tuple[float, float]:
        return (
            margin_px + (xm - vx1) * px_per_mil,
            margin_px + header_h_px + (vy2 - ym) * px_per_mil,
        )

    def _in_crop_seg(x1: float, y1: float, x2: float, y2: float, pad: float = 30.0) -> bool:
        return not (
            max(x1, x2) < vx1 - pad
            or min(x1, x2) > vx2 + pad
            or max(y1, y2) < vy1 - pad
            or min(y1, y2) > vy2 + pad
        )

    def _in_crop_pt(x: float, y: float, pad: float = 40.0) -> bool:
        return vx1 - pad <= x <= vx2 + pad and vy1 - pad <= y <= vy2 + pad

    scale_bar_mm = _choose_scale_bar_mm(view_w_mm)
    scale_bar_px = scale_bar_mm * px_per_mm
    sb_x0 = margin_px + 10
    sb_y = total_h_px - 14
    sb_label = f"{int(scale_bar_mm)} MM" if scale_bar_mm >= 1.0 else f"{scale_bar_mm:.1f} MM"

    fmt_set = {str(f).strip().lower() for f in formats}
    svg_text: str | None = None
    png_bytes: bytes | None = None

    if "svg" in fmt_set:
        parts: list[str] = [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{total_w_px}" height="{total_h_px}" '
            f'viewBox="0 0 {total_w_px} {total_h_px}">',
            f'<rect x="0" y="0" width="{total_w_px}" height="{total_h_px}" fill="{bg_hex}"/>',
        ]
        if header_label:
            parts.append(
                f'<text x="{margin_px}" y="{margin_px + 12}" fill="#e2e8f0" font-family="monospace" '
                f'font-size="13" font-weight="bold">{_xml_escape(header_label)}</text>'
            )
        # Board outline
        if len(pcb.board_outline) >= 3:
            pts_s = " ".join(f"{_to_px(px, py)[0]:.2f},{_to_px(px, py)[1]:.2f}" for px, py in pcb.board_outline)
            parts.append(
                f'<g id="board-outline"><polygon points="{pts_s}" fill="none" stroke="{outline_hex}" stroke-width="1.5"/></g>'
            )
        # Pads
        parts.append('<g id="pads">')
        for p, col_h, opa in pads_to_draw:
            if not _in_crop_pt(p.x, p.y):
                continue
            cx, cy = _to_px(p.x, p.y)
            pw = max(1.2, p.width * px_per_mil)
            ph = max(1.2, p.height * px_per_mil)
            parts.append(
                f'<rect x="{cx - pw * 0.5:.2f}" y="{cy - ph * 0.5:.2f}" width="{pw:.2f}" height="{ph:.2f}" '
                f'fill="{col_h}" fill-opacity="{opa:.2f}" rx="{min(pw, ph) * 0.25:.2f}"/>'
            )
        parts.append("</g>")
        # Tracks
        parts.append('<g id="tracks" stroke-linecap="round">')
        for t, col_h, opa in tracks_to_draw:
            if not _in_crop_seg(t.x1, t.y1, t.x2, t.y2):
                continue
            ax, ay = _to_px(t.x1, t.y1)
            bx, by = _to_px(t.x2, t.y2)
            sw = max(0.8, t.width * px_per_mil)
            parts.append(
                f'<line x1="{ax:.2f}" y1="{ay:.2f}" x2="{bx:.2f}" y2="{by:.2f}" '
                f'stroke="{col_h}" stroke-width="{sw:.2f}" stroke-opacity="{opa:.2f}"/>'
            )
        parts.append("</g>")
        # Vias
        parts.append('<g id="vias">')
        for v, ring_h, hole_h in vias_to_draw:
            if not _in_crop_pt(v.x, v.y):
                continue
            cx, cy = _to_px(v.x, v.y)
            ro = max(1.1, v.via_d * 0.5 * px_per_mil)
            ri = max(0.5, v.hole_d * 0.5 * px_per_mil)
            parts.append(f'<circle cx="{cx:.2f}" cy="{cy:.2f}" r="{ro:.2f}" fill="{ring_h}"/>')
            parts.append(f'<circle cx="{cx:.2f}" cy="{cy:.2f}" r="{ri:.2f}" fill="{hole_h}"/>')
        parts.append("</g>")
        # Unrouted airwires
        if airwires_to_draw:
            parts.append('<g id="unrouted-airwires">')
            for idx_aw, aw in enumerate(airwires_to_draw):
                fx, fy = aw["from_xy_mil"]
                tx, ty = aw["to_xy_mil"]
                if not _in_crop_seg(fx, fy, tx, ty):
                    continue
                ax, ay = _to_px(fx, fy)
                bx, by = _to_px(tx, ty)
                col_aw = "#ff3b30" if not aw.get("is_power_or_gnd") else "#ff9500"
                parts.append(
                    f'<line x1="{ax:.2f}" y1="{ay:.2f}" x2="{bx:.2f}" y2="{by:.2f}" '
                    f'stroke="{col_aw}" stroke-width="1.8" stroke-dasharray="6,4"/>'
                )
                parts.append(f'<circle cx="{ax:.2f}" cy="{ay:.2f}" r="3.2" fill="none" stroke="#ffcc00" stroke-width="1.2"/>')
                parts.append(f'<circle cx="{bx:.2f}" cy="{by:.2f}" r="3.2" fill="none" stroke="#ffcc00" stroke-width="1.2"/>')
                if show_airwire_labels and idx_aw < 80:
                    parts.append(
                        f'<text x="{ax + 4:.1f}" y="{ay - 4:.1f}" fill="#ffd60a" font-family="monospace" '
                        f'font-size="9">{_xml_escape(str(aw.get("from_label") or ""))}</text>'
                    )
                    parts.append(
                        f'<text x="{bx + 4:.1f}" y="{by - 4:.1f}" fill="#ffd60a" font-family="monospace" '
                        f'font-size="9">{_xml_escape(str(aw.get("to_label") or ""))}</text>'
                    )
            parts.append("</g>")
        # Scale bar
        parts.append('<g id="scale-bar">')
        parts.append(
            f'<line x1="{sb_x0:.1f}" y1="{sb_y}" x2="{sb_x0 + scale_bar_px:.1f}" y2="{sb_y}" '
            f'stroke="#cbd5e1" stroke-width="2.0"/>'
        )
        parts.append(
            f'<text x="{sb_x0 + scale_bar_px + 6:.1f}" y="{sb_y + 3}" fill="#cbd5e1" '
            f'font-family="monospace" font-size="10">{_xml_escape(sb_label)}</text>'
        )
        parts.append("</g>")
        # Optional legend (never emitted for anonymous neutral views)
        if legend_entries:
            lx = board_w_px + margin_px + 14
            ly = margin_px + header_h_px + 10
            parts.append('<g id="legend">')
            parts.append(
                f'<rect x="{lx - 6}" y="{ly - 10}" width="{legend_w_px - 16}" '
                f'height="{min(board_h_px, 22 + len(legend_entries) * 18)}" fill="#18202c" '
                f'stroke="#334155" stroke-width="1" rx="4"/>'
            )
            parts.append(
                f'<text x="{lx + 2}" y="{ly + 4}" fill="#f1f5f9" font-family="monospace" '
                f'font-size="11" font-weight="bold">LEGEND</text>'
            )
            for i_leg, (swatch_hex, lbl) in enumerate(legend_entries[:28]):
                ry = ly + 18 + i_leg * 18
                parts.append(f'<rect x="{lx + 2}" y="{ry - 9}" width="12" height="10" fill="{swatch_hex}" rx="2"/>')
                parts.append(
                    f'<text x="{lx + 20}" y="{ry}" fill="#e2e8f0" font-family="monospace" '
                    f'font-size="10">{_xml_escape(lbl[:24])}</text>'
                )
            parts.append("</g>")
        parts.append("</svg>\n")
        svg_text = "\n".join(parts)

    if "png" in fmt_set:
        _require_numpy()
        bg_rgb = _hex_to_rgb(bg_hex)
        img = np.empty((total_h_px, total_w_px, 3), dtype=np.uint8)
        img[:, :] = bg_rgb

        if header_label:
            _draw_text(img, margin_px, margin_px + 2, header_label[:64], (226, 232, 240), scale=2)

        outline_rgb = _hex_to_rgb(outline_hex)
        if len(pcb.board_outline) >= 3:
            ring = list(pcb.board_outline) + [pcb.board_outline[0]]
            for a_pt, b_pt in zip(ring, ring[1:], strict=False):
                ax, ay = _to_px(a_pt[0], a_pt[1])
                bx, by = _to_px(b_pt[0], b_pt[1])
                _draw_capsule(img, ax, ay, bx, by, 0.9, outline_rgb, alpha=0.95)

        for p, col_h, opa in pads_to_draw:
            if not _in_crop_pt(p.x, p.y):
                continue
            cx, cy = _to_px(p.x, p.y)
            pw = max(1.2, p.width * px_per_mil)
            ph = max(1.2, p.height * px_per_mil)
            _draw_rect(img, cx - pw * 0.5, cy - ph * 0.5, cx + pw * 0.5, cy + ph * 0.5, _hex_to_rgb(col_h), alpha=opa)

        for t, col_h, opa in tracks_to_draw:
            if not _in_crop_seg(t.x1, t.y1, t.x2, t.y2):
                continue
            ax, ay = _to_px(t.x1, t.y1)
            bx, by = _to_px(t.x2, t.y2)
            rad = max(0.55, 0.5 * t.width * px_per_mil)
            _draw_capsule(img, ax, ay, bx, by, rad, _hex_to_rgb(col_h), alpha=opa)

        for v, ring_h, hole_h in vias_to_draw:
            if not _in_crop_pt(v.x, v.y):
                continue
            cx, cy = _to_px(v.x, v.y)
            ro = max(1.1, v.via_d * 0.5 * px_per_mil)
            ri = max(0.5, v.hole_d * 0.5 * px_per_mil)
            _draw_circle(img, cx, cy, ro, _hex_to_rgb(ring_h), alpha=1.0)
            _draw_circle(img, cx, cy, ri, _hex_to_rgb(hole_h), alpha=1.0)

        if airwires_to_draw:
            for idx_aw, aw in enumerate(airwires_to_draw):
                fx, fy = aw["from_xy_mil"]
                tx, ty = aw["to_xy_mil"]
                if not _in_crop_seg(fx, fy, tx, ty):
                    continue
                ax, ay = _to_px(fx, fy)
                bx, by = _to_px(tx, ty)
                col_rgb = (255, 59, 48) if not aw.get("is_power_or_gnd") else (255, 149, 0)
                _draw_dashed_line(img, ax, ay, bx, by, 1.0, 9.0, col_rgb, alpha=0.95)
                _draw_circle(img, ax, ay, 3.0, (255, 204, 0), alpha=0.95)
                _draw_circle(img, bx, by, 3.0, (255, 204, 0), alpha=0.95)
                if show_airwire_labels and idx_aw < 40:
                    _draw_text(img, int(ax) + 4, max(2, int(ay) - 9), str(aw.get("from_label") or ""), (255, 214, 10), scale=1)
                    _draw_text(img, int(bx) + 4, max(2, int(by) - 9), str(aw.get("to_label") or ""), (255, 214, 10), scale=1)

        # Scale bar
        _draw_capsule(img, sb_x0, sb_y, sb_x0 + scale_bar_px, sb_y, 1.1, (203, 213, 225), alpha=1.0)
        _draw_text(img, int(sb_x0 + scale_bar_px) + 6, sb_y - 3, sb_label, (203, 213, 225), scale=1)

        if legend_entries:
            lx = board_w_px + margin_px + 14
            ly = margin_px + header_h_px + 10
            box_h = min(board_h_px, 22 + len(legend_entries) * 18)
            _draw_rect(img, lx - 6, ly - 10, lx + legend_w_px - 22, ly - 10 + box_h, (24, 32, 44), alpha=0.95)
            _draw_text(img, lx + 2, ly - 4, "LEGEND", (241, 245, 249), scale=1)
            for i_leg, (swatch_hex, lbl) in enumerate(legend_entries[:28]):
                ry = ly + 12 + i_leg * 18
                _draw_rect(img, lx + 2, ry, lx + 14, ry + 9, _hex_to_rgb(swatch_hex), alpha=1.0)
                _draw_text(img, lx + 20, ry + 1, lbl[:22], (226, 232, 240), scale=1)

        png_bytes = _encode_png_rgb(img)

    files: dict[str, str] = {}
    if out_base_path is not None:
        base = Path(out_base_path)
        base.parent.mkdir(parents=True, exist_ok=True)
        if svg_text is not None:
            svg_p = base.with_suffix(".svg")
            svg_p.write_text(svg_text, encoding="utf-8")
            files["svg"] = str(svg_p)
        if png_bytes is not None:
            png_p = base.with_suffix(".png")
            png_p.write_bytes(png_bytes)
            files["png"] = str(png_p)

    return {
        "view_type": view_type,
        "width_px": total_w_px,
        "height_px": total_h_px,
        "px_per_mm": float(px_per_mm),
        "crop_mil": [round(v, 3) for v in crop_box],
        "crop_mm": [round(v * MIL_TO_MM, 3) for v in crop_box],
        "scale_bar_mm": scale_bar_mm,
        "files": files,
        "svg_text": svg_text,
        "png_byte_size": len(png_bytes) if png_bytes is not None else 0,
    }


def render_functional_color_view(
    pcb: ParsedPcb,
    out_base_path: Path | None = None,
    *,
    net_attributes: Mapping[str, Mapping[str, Any]] | None = None,
    interface_manifest: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None = None,
    project_path: Path | None = None,
    layer_ids: Sequence[int] | None = None,
    filter_nets: Sequence[str] | None = None,
    filter_net_types: Sequence[str] | None = None,
    crop_mil: tuple[float, float, float, float] | None = None,
    crop_mm: tuple[float, float, float, float] | None = None,
    px_per_mm: float = 10.0,
    formats: Sequence[str] = ("svg", "png"),
    title: str | None = None,
) -> dict[str, Any]:
    """Render View 1 (`functional_color`): native `NET.specialColor` functional bus coloring with legend."""
    resolved_attrs: dict[str, dict[str, Any]] = {}
    if project_path is not None:
        resolved_attrs.update(read_native_net_attributes(project_path))
    if net_attributes:
        for k, v in net_attributes.items():
            resolved_attrs[str(k)] = dict(v)
    if interface_manifest is not None:
        built = build_native_net_attributes_from_manifest(interface_manifest, resolved_attrs, preserve_manual=True)
        resolved_attrs.update(built)

    attrs_upper = {k.upper(): v for k, v in resolved_attrs.items()}
    allowed_layers = set(int(x) for x in layer_ids) if layer_ids is not None else None
    filter_nets_u = {str(n).strip().upper() for n in filter_nets} if filter_nets else None
    filter_types_u = {str(t).strip().upper() for t in filter_net_types} if filter_net_types else None

    def _net_color_and_type(net_name: str) -> tuple[str | None, str | None]:
        rec = attrs_upper.get((net_name or "").upper())
        if not rec:
            return None, None
        return rec.get("specialColor"), rec.get("netType")

    tracks_draw: list[tuple[PcbTrack, str, float]] = []
    colored_tracks = 0
    legend_counts: dict[tuple[str, str], set[str]] = collections.defaultdict(set)

    # Draw uncolored background tracks first, then vivid functional-colored tracks on top
    bg_tracks: list[tuple[PcbTrack, str, float]] = []
    fg_tracks: list[tuple[PcbTrack, str, float]] = []
    for t in pcb.tracks:
        if allowed_layers is not None and t.layer_id not in allowed_layers:
            continue
        nu = (t.net or "").upper()
        col, ntype = _net_color_and_type(t.net)
        if filter_nets_u is not None and nu not in filter_nets_u:
            bg_tracks.append((t, "#2d3748", 0.35))
            continue
        if filter_types_u is not None and (ntype or "").upper() not in filter_types_u:
            bg_tracks.append((t, "#2d3748", 0.35))
            continue
        if col:
            fg_tracks.append((t, str(col), 0.95))
            colored_tracks += 1
            legend_counts[(str(col).lower(), str(ntype or "CUSTOM"))].add(t.net)
        else:
            bg_tracks.append((t, "#4a5568", 0.55))
    tracks_draw = bg_tracks + fg_tracks

    pads_draw: list[tuple[PcbPad, str, float]] = []
    for comp in pcb.components.values():
        for p in comp.pads:
            if allowed_layers is not None and p.layer_id not in allowed_layers and p.layer_id != 12:
                continue
            col, _nt = _net_color_and_type(p.net)
            pads_draw.append((p, str(col) if col else "#3b4758", 0.85 if col else 0.45))

    vias_draw = [(v, "#7c8da6", "#10141b") for v in pcb.vias]
    legend_entries = [
        (col_h, f"{lbl} ({len(nset)})")
        for (col_h, lbl), nset in sorted(legend_counts.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    ]
    if not legend_entries:
        legend_entries = [("#4a5568", "UNCOLORED NETS")]

    crop_box = _resolve_crop_mil(pcb, crop_mil, crop_mm)
    res = _render_canvas_common(
        pcb,
        view_type="functional_color",
        crop_box=crop_box,
        px_per_mm=px_per_mm,
        bg_hex="#10141b",
        outline_hex="#64748b",
        tracks_to_draw=tracks_draw,
        pads_to_draw=pads_draw,
        vias_to_draw=vias_draw,
        legend_entries=legend_entries,
        header_label=title,
        formats=formats,
        out_base_path=out_base_path,
    )
    res["colored_tracks_count"] = colored_tracks
    res["total_tracks_count"] = len(tracks_draw)
    res["legend"] = [{"color": c, "label": lbl} for c, lbl in legend_entries]
    return res


def render_per_layer_neutral_view(
    pcb: ParsedPcb,
    out_base_path: Path | None = None,
    *,
    layer_id: int | None = None,
    layer_ids: Sequence[int] | None = None,
    crop_mil: tuple[float, float, float, float] | None = None,
    crop_mm: tuple[float, float, float, float] | None = None,
    px_per_mm: float = 10.0,
    formats: Sequence[str] = ("svg", "png"),
    anonymous: bool = True,
    anonymous_label: str | None = None,
    show_vias: bool = True,
    show_pads: bool = True,
) -> dict[str, Any]:
    """Render View 2 (`per_layer_neutral`): neutral-color geometry view for physical layer inspection & blind review.

    Explicitly disables all `specialColor` functional coloring so geometry is judged purely on copper
    routing order, smoothness, and bundling. When `anonymous=True`, strips all board names, authors,
    versions, and scores.
    """
    if layer_id is not None:
        selected_layers = {int(layer_id)}
    elif layer_ids is not None:
        selected_layers = {int(x) for x in layer_ids}
    else:
        selected_layers = set(active_copper_layers(pcb))

    tracks_draw = [(t, "#d6dce5", 0.92) for t in pcb.tracks if t.layer_id in selected_layers]
    pads_draw: list[tuple[PcbPad, str, float]] = []
    if show_pads:
        for comp in pcb.components.values():
            for p in comp.pads:
                if p.layer_id in selected_layers or p.layer_id == 12:
                    pads_draw.append((p, "#9aa7b8", 0.78))
    vias_draw = [(v, "#8fa4be", "#12151a") for v in pcb.vias] if show_vias else []

    header = (
        anonymous_label
        if anonymous
        else (f"LAYER L{layer_id} NEUTRAL" if layer_id is not None else f"LAYERS {sorted(selected_layers)} NEUTRAL")
    )
    crop_box = _resolve_crop_mil(pcb, crop_mil, crop_mm)
    res = _render_canvas_common(
        pcb,
        view_type="per_layer_neutral",
        crop_box=crop_box,
        px_per_mm=px_per_mm,
        bg_hex="#12151a",
        outline_hex="#5a6678",
        tracks_to_draw=tracks_draw,
        pads_to_draw=pads_draw,
        vias_to_draw=vias_draw,
        legend_entries=None,
        header_label=header,
        formats=formats,
        out_base_path=out_base_path,
    )
    res["anonymous"] = bool(anonymous)
    res["selected_layers"] = sorted(selected_layers)
    res["tracks_rendered"] = len(tracks_draw)
    return res


def render_unrouted_airwires_view(
    pcb: ParsedPcb,
    out_base_path: Path | None = None,
    *,
    airwire_report: dict[str, Any] | None = None,
    crop_mil: tuple[float, float, float, float] | None = None,
    crop_mm: tuple[float, float, float, float] | None = None,
    px_per_mm: float = 10.0,
    formats: Sequence[str] = ("svg", "png"),
    anonymous: bool = False,
    anonymous_label: str | None = None,
    show_all_labels: bool = True,
) -> dict[str, Any]:
    """Render View 3 (`unrouted_airwires`): highlights ALL real unrouted connections and their `Ref.Pad` endpoints."""
    aw_rep = airwire_report if airwire_report is not None else extract_unrouted_airwires(pcb)
    tracks_draw = [(t, "#334155", 0.45) for t in pcb.tracks]
    pads_draw = [(p, "#475569", 0.55) for c in pcb.components.values() for p in c.pads]
    vias_draw = [(v, "#475569", "#10141b") for v in pcb.vias]

    legend_entries = None if anonymous else [
        ("#ff3b30", f"SIG AIRWIRES ({aw_rep['signal_airwire_count']})"),
        ("#ff9500", f"PWR/GND AIRWIRES ({aw_rep['power_gnd_airwire_count']})"),
        ("#ffcc00", f"UNROUTED NETS ({aw_rep['unrouted_net_count']})"),
    ]
    header = anonymous_label if anonymous else f"UNROUTED AIRWIRES: {aw_rep['unrouted_airwire_count']}"
    crop_box = _resolve_crop_mil(pcb, crop_mil, crop_mm)
    res = _render_canvas_common(
        pcb,
        view_type="unrouted_airwires",
        crop_box=crop_box,
        px_per_mm=px_per_mm,
        bg_hex="#10141b",
        outline_hex="#64748b",
        tracks_to_draw=tracks_draw,
        pads_to_draw=pads_draw,
        vias_to_draw=vias_draw,
        airwires_to_draw=aw_rep["airwires"],
        legend_entries=legend_entries,
        header_label=header,
        formats=formats,
        out_base_path=out_base_path,
        show_airwire_labels=show_all_labels,
    )
    res["airwire_summary"] = {
        "unrouted_net_count": aw_rep["unrouted_net_count"],
        "unrouted_signal_net_count": aw_rep["unrouted_signal_net_count"],
        "unrouted_airwire_count": aw_rep["unrouted_airwire_count"],
        "signal_airwire_count": aw_rep["signal_airwire_count"],
        "power_gnd_airwire_count": aw_rep["power_gnd_airwire_count"],
        "projected_cross_layer_crossings": aw_rep["projected_cross_layer_crossings"],
        "signal_routed_ratio": aw_rep["signal_routed_ratio"],
    }
    res["airwires"] = aw_rep["airwires"]
    return res


def export_three_views(
    pcb: ParsedPcb,
    out_dir: Path,
    *,
    net_attributes: Mapping[str, Mapping[str, Any]] | None = None,
    interface_manifest: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None = None,
    project_path: Path | None = None,
    px_per_mm: float = 8.0,
    formats: Sequence[str] = ("svg", "png"),
    include_per_layer: bool = True,
) -> dict[str, Any]:
    """Export the complete synchronized 3-view pack (`functional_color`, `per_layer_neutral`, `unrouted_airwires`)."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    v_func = render_functional_color_view(
        pcb,
        out / "view1_functional_color",
        net_attributes=net_attributes,
        interface_manifest=interface_manifest,
        project_path=project_path,
        px_per_mm=px_per_mm,
        formats=formats,
    )
    v_neutral_all = render_per_layer_neutral_view(
        pcb,
        out / "view2_neutral_all_layers",
        px_per_mm=px_per_mm,
        formats=formats,
        anonymous=False,
    )
    per_layer_views: dict[str, dict[str, Any]] = {}
    if include_per_layer:
        layers_with_tracks = sorted({t.layer_id for t in pcb.tracks}) or active_copper_layers(pcb)
        for lid in layers_with_tracks:
            per_layer_views[f"L{lid}"] = render_per_layer_neutral_view(
                pcb,
                out / f"view2_neutral_L{lid}",
                layer_id=lid,
                px_per_mm=px_per_mm,
                formats=formats,
                anonymous=False,
            )
    v_airwires = render_unrouted_airwires_view(
        pcb,
        out / "view3_unrouted_airwires",
        px_per_mm=px_per_mm,
        formats=formats,
    )

    manifest = {
        "px_per_mm": float(px_per_mm),
        "formats": list(formats),
        "functional_color": {k: v for k, v in v_func.items() if k != "svg_text"},
        "per_layer_neutral_all": {k: v for k, v in v_neutral_all.items() if k != "svg_text"},
        "per_layer_neutral": {
            lk: {k: v for k, v in lv.items() if k != "svg_text"} for lk, lv in per_layer_views.items()
        },
        "unrouted_airwires": {k: v for k, v in v_airwires.items() if k not in {"svg_text", "airwires"}},
    }
    manifest_path = out / "views_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    manifest["manifest_path"] = str(manifest_path)
    return manifest


def export_blind_review_pair(
    pcb_a: ParsedPcb,
    pcb_b: ParsedPcb,
    out_dir: Path,
    *,
    label_a: str = "candidate_a",
    label_b: str = "candidate_b",
    net_attrs_a: Mapping[str, Mapping[str, Any]] | None = None,
    net_attrs_b: Mapping[str, Mapping[str, Any]] | None = None,
    region_crops: Sequence[Mapping[str, Any]] | None = None,
    px_per_mm: float = 10.0,
    formats: Sequence[str] = ("svg", "png"),
    shuffle_seed: int | None = None,
    judge_mapping_path: Path | None = None,
) -> dict[str, Any]:
    """Export anonymous, fixed-scale (`px_per_mm`), aligned-window blind-review comparisons for Section 6.

    Guarantees:
      - Identical physical window size `(width_mm, height_mm)` and identical `px_per_mm` across LEFT & RIGHT;
      - Round 1 uses neutral monochrome copper (`specialColor` OFF) with ZERO author/version/score leaks;
      - Round 2 exports native functional-color views separately;
      - Round 3 exports real unrouted airwires separately (never hiding unrouted);
      - Judge de-blinding mapping is saved ONLY to `judge_mapping_path` (never leaked into blind outputs).
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    swapped = False
    if shuffle_seed is not None:
        rng = random.Random(int(shuffle_seed))
        swapped = bool(rng.randint(0, 1))

    if swapped:
        slots = [
            ("LEFT", pcb_b, label_b, net_attrs_b),
            ("RIGHT", pcb_a, label_a, net_attrs_a),
        ]
    else:
        slots = [
            ("LEFT", pcb_a, label_a, net_attrs_a),
            ("RIGHT", pcb_b, label_b, net_attrs_b),
        ]

    # Align full-board window dimensions so both sides share identical physical W x H mm around each board center
    box_l = _resolve_crop_mil(slots[0][1], None, None)
    box_r = _resolve_crop_mil(slots[1][1], None, None)
    max_w = max(box_l[2] - box_l[0], box_r[2] - box_r[0])
    max_h = max(box_l[3] - box_l[1], box_r[3] - box_r[1])

    def _centered_box(bx: tuple[float, float, float, float], w: float, h: float) -> tuple[float, float, float, float]:
        cx = 0.5 * (bx[0] + bx[2])
        cy = 0.5 * (bx[1] + bx[3])
        return (cx - 0.5 * w, cy - 0.5 * h, cx + 0.5 * w, cy + 0.5 * h)

    aligned_boxes = {
        "LEFT": _centered_box(box_l, max_w, max_h),
        "RIGHT": _centered_box(box_r, max_w, max_h),
    }

    round1_neutral: dict[str, Any] = {}
    round2_color: dict[str, Any] = {}
    round3_unrouted: dict[str, Any] = {}

    for slot_id, pcb_s, _orig_lbl, nattrs in slots:
        cbox = aligned_boxes[slot_id]
        r1 = render_per_layer_neutral_view(
            pcb_s,
            out / f"round1_neutral_full_{slot_id}",
            crop_mil=cbox,
            px_per_mm=px_per_mm,
            formats=formats,
            anonymous=True,
            anonymous_label=slot_id,
        )
        round1_neutral[slot_id] = {k: v for k, v in r1.items() if k != "svg_text"}

        r2 = render_functional_color_view(
            pcb_s,
            out / f"round2_functional_color_{slot_id}",
            net_attributes=nattrs,
            crop_mil=cbox,
            px_per_mm=px_per_mm,
            formats=formats,
            title=slot_id,
        )
        round2_color[slot_id] = {k: v for k, v in r2.items() if k != "svg_text"}

        r3 = render_unrouted_airwires_view(
            pcb_s,
            out / f"round3_unrouted_{slot_id}",
            crop_mil=cbox,
            px_per_mm=px_per_mm,
            formats=formats,
            anonymous=True,
            anonymous_label=slot_id,
        )
        round3_unrouted[slot_id] = {k: v for k, v in r3.items() if k not in {"svg_text", "airwires"}}

    # Optional local region crops (supporting translated centers across candidates with identical W x H mm)
    local_crops_out: list[dict[str, Any]] = []
    for idx_c, rc in enumerate(region_crops or ()):
        rname = str(rc.get("name") or f"region_{idx_c}")
        w_mm = float(rc.get("width_mm", 25.0))
        h_mm = float(rc.get("height_mm", 25.0))
        lid_rc = rc.get("layer_id")
        pair_rec: dict[str, Any] = {"name": rname, "width_mm": w_mm, "height_mm": h_mm, "layer_id": lid_rc, "slots": {}}
        for slot_id, pcb_s, orig_lbl, _nattrs in slots:
            center_key = "center_a_mm" if orig_lbl == label_a else "center_b_mm"
            c_mm = rc.get(center_key) or rc.get("center_mm")
            if c_mm is not None:
                cx_m, cy_m = float(c_mm[0]) * MM_TO_MIL, float(c_mm[1]) * MM_TO_MIL
            else:
                bb = pcb_s.board_bbox
                cx_m, cy_m = 0.5 * (bb[0] + bb[2]), 0.5 * (bb[1] + bb[3])
            hw_m, hh_m = 0.5 * w_mm * MM_TO_MIL, 0.5 * h_mm * MM_TO_MIL
            r_crop = render_per_layer_neutral_view(
                pcb_s,
                out / f"round1_crop_{rname}_{slot_id}",
                layer_id=int(lid_rc) if lid_rc is not None else None,
                crop_mil=(cx_m - hw_m, cy_m - hh_m, cx_m + hw_m, cy_m + hh_m),
                px_per_mm=px_per_mm * 2.0,
                formats=formats,
                anonymous=True,
                anonymous_label=f"{rname} {slot_id}",
            )
            pair_rec["slots"][slot_id] = {k: v for k, v in r_crop.items() if k != "svg_text"}
        local_crops_out.append(pair_rec)

    blind_mapping = {
        "LEFT": slots[0][2],
        "RIGHT": slots[1][2],
        "swapped": swapped,
        "shuffle_seed": shuffle_seed,
    }
    if judge_mapping_path is not None:
        jp = Path(judge_mapping_path)
        jp.parent.mkdir(parents=True, exist_ok=True)
        jp.write_text(json.dumps(blind_mapping, indent=2, ensure_ascii=False), encoding="utf-8")

    return {
        "out_dir": str(out),
        "px_per_mm": float(px_per_mm),
        "aligned_window_mm": [round(max_w * MIL_TO_MM, 3), round(max_h * MIL_TO_MM, 3)],
        "round1_neutral": round1_neutral,
        "round2_functional_color": round2_color,
        "round3_unrouted": round3_unrouted,
        "local_crops": local_crops_out,
        "judge_mapping_path": str(judge_mapping_path) if judge_mapping_path is not None else None,
        "blind_mapping": blind_mapping,
    }


# ---------------------------------------------------------------------------
# Section-6 Independent Objective Routing Quality Extractor
# ---------------------------------------------------------------------------


def _percentile(sorted_vals: Sequence[float], q: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = (len(sorted_vals) - 1) * q
    lo = int(math.floor(pos))
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = pos - lo
    return float(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac)


def _mst_manhattan_mil(pts: Sequence[tuple[float, float]]) -> float:
    n = len(pts)
    if n < 2:
        return 0.0
    if n == 2:
        return abs(pts[0][0] - pts[1][0]) + abs(pts[0][1] - pts[1][1])
    in_t = [False] * n
    in_t[0] = True
    dist = [abs(pts[0][0] - pts[i][0]) + abs(pts[0][1] - pts[i][1]) for i in range(n)]
    tot = 0.0
    for _ in range(n - 1):
        best_i = -1
        best_d = 1e18
        for i in range(n):
            if not in_t[i] and dist[i] < best_d:
                best_d = dist[i]
                best_i = i
        if best_i < 0:
            break
        in_t[best_i] = True
        tot += best_d
        for j in range(n):
            if not in_t[j]:
                d = abs(pts[best_i][0] - pts[j][0]) + abs(pts[best_i][1] - pts[j][1])
                if d < dist[j]:
                    dist[j] = d
    return tot


def _count_order_inversions(seq_a: Sequence[str], seq_b: Sequence[str]) -> int:
    pos_b = {k: i for i, k in enumerate(seq_b)}
    arr = [pos_b[k] for k in seq_a if k in pos_b]
    inv = 0
    for i in range(len(arr)):
        for j in range(i + 1, len(arr)):
            if arr[i] > arr[j]:
                inv += 1
    return inv


def _auto_detect_interfaces(pcb: ParsedPcb) -> list[dict[str, Any]]:
    """Auto-group standard high-speed interfaces when caller does not provide an explicit manifest."""
    all_nets = sorted(
        {t.net for t in pcb.tracks if t.net}
        | {p.net for c in pcb.components.values() for p in c.pads if p.net}
    )
    patterns: list[tuple[str, re.Pattern[str]]] = [
        ("EMMC", re.compile(r"^EMMC_(?:D\d+|CMD|CLK|RCLK|RST)", re.I)),
        ("RGMII_TX", re.compile(r"RGMII\d*_TX", re.I)),
        ("RGMII_RX", re.compile(r"RGMII\d*_RX", re.I)),
        ("LPDDR_CH0", re.compile(r"(?:LP)?DDR\d*_CH0_", re.I)),
        ("LPDDR_CH1", re.compile(r"(?:LP)?DDR\d*_CH1_", re.I)),
        ("MIPI", re.compile(r"MIPI_", re.I)),
        ("PCIE", re.compile(r"PCIE", re.I)),
        ("SDMMC", re.compile(r"(?:SDMMC|SDIO)\d*_", re.I)),
    ]
    out: list[dict[str, Any]] = []
    for name, pat in patterns:
        matched = [n for n in all_nets if pat.search(n) and not _PWR_RE.match(n) and not _GND_RE.match(n)]
        if len(matched) >= 2:
            out.append({"interface": name, "nets": matched})
    return out


def measure_routing_quality(
    pcb: ParsedPcb,
    *,
    interfaces: Sequence[Mapping[str, Any]] | None = None,
    stackup: Any = None,
    package_delay_ps: Mapping[str, float] | None = None,
    package_delay_reference_plane: str | None = None,
    net_attributes: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Independent Section-6 objective PCB routing quality measurement suite.

    Measures all 5 engineering pillars with explicit denominators, units, unmeasured reasons,
    and worst-offender coordinates:
      1. `flow_smoothness`: P2P vs multi-branch detour ratios (median & P95), vias/net, redundant
         layer bounces, non-tuning short fragments, and non-tuning reverse foldbacks;
      2. `bundling_order`: per-interface completeness, endpoint order inversions, trunk-zone
         same-layer ratio, intra-group spacing variation, off-corridor detours, and zone-split
         (`fanout` / `trunk` / `compensation`) angle consistency;
      3. `serpentine_timing`: meander compensation zones, wave spacing & self-coupling risks (`< 3W`),
         differential intra-pair & inter-pair skews (`mil` and `ps` when stackup model complete);
      4. `layout_decoupling`: per-power-domain decoupling service paths, BGA backside context,
         crystal proximity;
      5. `engineering_readability`: functional color/attribute coverage, silkscreen pad/via overlap,
         and true signal unrouted airwires (excluding power planes).
    """
    airwire_rep = extract_unrouted_airwires(pcb)
    unrouted_set = set(airwire_rep["unrouted_nets"])

    # Index pads, tracks, vias per net
    pads_by_net: dict[str, list[tuple[str, PcbPad]]] = collections.defaultdict(list)
    for ref, comp in pcb.components.items():
        for p in comp.pads:
            if p.net and not _NC_RE.match(p.net):
                pads_by_net[p.net].append((ref, p))

    tracks_by_net: dict[str, list[PcbTrack]] = collections.defaultdict(list)
    for t in pcb.tracks:
        if t.net:
            tracks_by_net[t.net].append(t)

    vias_by_net: dict[str, list[Any]] = collections.defaultdict(list)
    for v in pcb.vias:
        if v.net:
            vias_by_net[v.net].append(v)

    signal_nets = sorted(
        n
        for n in (set(tracks_by_net) | set(pads_by_net))
        if n and not _GND_RE.match(n) and not _PWR_RE.match(n) and not _NC_RE.match(n)
    )

    # ------------------------------------------------------------------
    # Classify every signal track into fanout / compensation / trunk zone
    # ------------------------------------------------------------------
    def _qpt2(x: float, y: float) -> tuple[int, int]:
        return (int(round(x * 20.0)), int(round(y * 20.0)))

    zone_stats: dict[str, dict[str, Any]] = {
        "fanout_zone": {"total_segments": 0, "octilinear_segments": 0, "off_45_count": 0, "worst_net": None, "worst_xy_mil": None},
        "trunk_zone": {"total_segments": 0, "octilinear_segments": 0, "off_45_count": 0, "worst_net": None, "worst_xy_mil": None},
        "compensation_zone": {"total_segments": 0, "octilinear_segments": 0, "off_45_count": 0, "worst_net": None, "worst_xy_mil": None},
    }

    seg_zone_map: dict[int, str] = {}
    meander_zone_count = 0
    self_coupling_risks: list[dict[str, Any]] = []
    min_wave_gap_overall: float | None = None
    non_tuning_short_frags = 0
    non_tuning_sig_segs = 0
    worst_frag: tuple[float, str, list[float]] | None = None
    non_tuning_foldbacks = 0
    non_tuning_corners = 0
    worst_foldback: tuple[float, str, list[float]] | None = None
    redundant_bounces: list[dict[str, Any]] = []

    for net in signal_nets:
        nt = tracks_by_net.get(net, [])
        if not nt:
            continue
        npads = [p for _r, p in pads_by_net.get(net, ())]
        nvias = vias_by_net.get(net, [])

        # Group by layer to build chains for meander/corner/foldback/bounce inspection
        by_lid: dict[int, list[PcbTrack]] = collections.defaultdict(list)
        for t in nt:
            by_lid[t.layer_id].append(t)

        # Redundant layer bounce check (layer component touching 0 pads and exactly 2 vias connecting to same other layer)
        if len(nvias) >= 2 and len(by_lid) >= 2:
            for lid, lsegs in by_lid.items():
                if any(
                    _seg_to_point_dist(s.x1, s.y1, s.x2, s.y2, p.x, p.y) <= max(p.width, p.height) * 0.5 + s.width * 0.5 + 2.0
                    for s in lsegs
                    for p in npads
                    if p.layer_id in {lid, 12}
                ):
                    continue
                touch_vs = [
                    v
                    for v in nvias
                    if any(_seg_to_point_dist(s.x1, s.y1, s.x2, s.y2, v.x, v.y) <= v.via_d * 0.5 + s.width * 0.5 + 1.5 for s in lsegs)
                ]
                if len(touch_vs) == 2:
                    v1, v2 = touch_vs
                    other_l1 = {
                        o.layer_id
                        for o in nt
                        if o.layer_id != lid and _seg_to_point_dist(o.x1, o.y1, o.x2, o.y2, v1.x, v1.y) <= v1.via_d * 0.5 + o.width * 0.5 + 1.5
                    }
                    other_l2 = {
                        o.layer_id
                        for o in nt
                        if o.layer_id != lid and _seg_to_point_dist(o.x1, o.y1, o.x2, o.y2, v2.x, v2.y) <= v2.via_d * 0.5 + o.width * 0.5 + 1.5
                    }
                    if other_l1 and other_l1 == other_l2:
                        redundant_bounces.append(
                            {
                                "net": net,
                                "bounce_layer_id": lid,
                                "return_layer_id": next(iter(other_l1)),
                                "xy_mil": [round(0.5 * (v1.x + v2.x), 2), round(0.5 * (v1.y + v2.y), 2)],
                            }
                        )

        for lid, lsegs in by_lid.items():
            # Identify fanout segments (within 45 mil of any pad of this net)
            fanout_ids: set[int] = set()
            for s in lsegs:
                if any(_seg_to_point_dist(s.x1, s.y1, s.x2, s.y2, p.x, p.y) <= 45.0 for p in npads):
                    fanout_ids.add(id(s))

            # Build adjacency to detect meander clusters (series of >= 4 alternating bends with bounded segment lengths <= 95 mil)
            adj: dict[tuple[int, int], list[int]] = collections.defaultdict(list)
            for idx_s, s in enumerate(lsegs):
                adj[_qpt2(s.x1, s.y1)].append(idx_s)
                adj[_qpt2(s.x2, s.y2)].append(idx_s)

            # Detect compensation-zone clusters: chains of >= 4 connected non-fanout segments of length <= 95 mil with >= 3 turns
            visited_m = [False] * len(lsegs)
            comp_ids: set[int] = set()
            for idx_s, s in enumerate(lsegs):
                if visited_m[idx_s] or id(s) in fanout_ids:
                    continue
                sl = math.hypot(s.x2 - s.x1, s.y2 - s.y1)
                if sl > 95.0:
                    continue
                cluster: list[int] = [idx_s]
                visited_m[idx_s] = True
                qi = 0
                while qi < len(cluster):
                    ci = cluster[qi]
                    qi += 1
                    cs = lsegs[ci]
                    for ep in (_qpt2(cs.x1, cs.y1), _qpt2(cs.x2, cs.y2)):
                        for nb in adj[ep]:
                            if visited_m[nb] or id(lsegs[nb]) in fanout_ids:
                                continue
                            if math.hypot(lsegs[nb].x2 - lsegs[nb].x1, lsegs[nb].y2 - lsegs[nb].y1) <= 95.0:
                                visited_m[nb] = True
                                cluster.append(nb)
                if len(cluster) >= 4:
                    # Count distinct direction changes to distinguish true serpentine waves from a simple 2-bend jog
                    dirs = set()
                    for ci in cluster:
                        cs = lsegs[ci]
                        ang = round(math.degrees(math.atan2(cs.y2 - cs.y1, cs.x2 - cs.x1)) / 22.5) % 8
                        dirs.add(ang)
                    if len(dirs) >= 3:
                        meander_zone_count += 1
                        c_segs = [lsegs[ci] for ci in cluster]
                        for cs in c_segs:
                            comp_ids.add(id(cs))
                        # Measure intra-meander self-coupling gap on parallel/non-adjacent segments
                        min_g_cluster: float | None = None
                        worst_pair_xy: list[float] | None = None
                        for ai in range(len(c_segs)):
                            sa = c_segs[ai]
                            la = math.hypot(sa.x2 - sa.x1, sa.y2 - sa.y1)
                            if la < 1.0:
                                continue
                            for bi in range(ai + 1, len(c_segs)):
                                sb = c_segs[bi]
                                # Skip adjacent segments sharing an endpoint
                                if (
                                    _qpt2(sa.x1, sa.y1) in {_qpt2(sb.x1, sb.y1), _qpt2(sb.x2, sb.y2)}
                                    or _qpt2(sa.x2, sa.y2) in {_qpt2(sb.x1, sb.y1), _qpt2(sb.x2, sb.y2)}
                                ):
                                    continue
                                g = _seg_to_seg_dist(sa.x1, sa.y1, sa.x2, sa.y2, sb.x1, sb.y1, sb.x2, sb.y2) - 0.5 * (sa.width + sb.width)
                                if min_g_cluster is None or g < min_g_cluster:
                                    min_g_cluster = g
                                    worst_pair_xy = [round(0.25 * (sa.x1 + sa.x2 + sb.x1 + sb.x2), 2), round(0.25 * (sa.y1 + sa.y2 + sb.y1 + sb.y2), 2)]
                        if min_g_cluster is not None:
                            if min_wave_gap_overall is None or min_g_cluster < min_wave_gap_overall:
                                min_wave_gap_overall = min_g_cluster
                            req_3w = 3.0 * c_segs[0].width
                            if min_g_cluster < req_3w - 0.5:
                                self_coupling_risks.append(
                                    {
                                        "net": net,
                                        "layer_id": lid,
                                        "min_self_gap_mil": round(min_g_cluster, 2),
                                        "required_3w_mil": round(req_3w, 2),
                                        "xy_mil": worst_pair_xy,
                                    }
                                )

            # Tag each segment and update zone angle stats & non-tuning fragment count
            for s in lsegs:
                sid = id(s)
                if sid in comp_ids:
                    z = "compensation_zone"
                elif sid in fanout_ids:
                    z = "fanout_zone"
                else:
                    z = "trunk_zone"
                seg_zone_map[sid] = z
                sl = math.hypot(s.x2 - s.x1, s.y2 - s.y1)
                zs = zone_stats[z]
                zs["total_segments"] += 1
                is_oct = sl < 4.0 or _is_octilinear_seg((s.x1, s.y1), (s.x2, s.y2), tol_deg=2.5)
                if is_oct:
                    zs["octilinear_segments"] += 1
                else:
                    zs["off_45_count"] += 1
                    if zs["worst_net"] is None:
                        zs["worst_net"] = net
                        zs["worst_xy_mil"] = [round(0.5 * (s.x1 + s.x2), 2), round(0.5 * (s.y1 + s.y2), 2)]
                if z == "trunk_zone":
                    non_tuning_sig_segs += 1
                    if sl < 10.0:
                        non_tuning_short_frags += 1
                        if worst_frag is None or sl < worst_frag[0]:
                            worst_frag = (sl, net, [round(0.5 * (s.x1 + s.x2), 2), round(0.5 * (s.y1 + s.y2), 2)])

            # Non-tuning reverse foldbacks at shared degree-2 vertices
            for qv, eidxs in adj.items():
                if len(eidxs) != 2:
                    continue
                sa, sb = lsegs[eidxs[0]], lsegs[eidxs[1]]
                if seg_zone_map.get(id(sa)) == "compensation_zone" or seg_zone_map.get(id(sb)) == "compensation_zone":
                    continue
                non_tuning_corners += 1
                vx, vy = qv[0] / 20.0, qv[1] / 20.0
                # Vectors pointing away from shared vertex qv
                ax, ay = (sa.x2 - vx, sa.y2 - vy) if _qpt2(sa.x1, sa.y1) == qv else (sa.x1 - vx, sa.y1 - vy)
                bx, by = (sb.x2 - vx, sb.y2 - vy) if _qpt2(sb.x1, sb.y1) == qv else (sb.x1 - vx, sb.y1 - vy)
                la, lb = math.hypot(ax, ay), math.hypot(bx, by)
                if la < 1e-3 or lb < 1e-3:
                    continue
                # Notice: vectors point AWAY from shared vertex, so 180° straight has dot = -1, acute foldback (<60°) has dot > +0.5!
                dot = (ax * bx + ay * by) / (la * lb)
                if dot > 0.5:
                    non_tuning_foldbacks += 1
                    if worst_foldback is None or dot > worst_foldback[0]:
                        worst_foldback = (dot, net, [round(vx, 2), round(vy, 2)])

    # ------------------------------------------------------------------
    # Pillar 1: Flow & Smoothness (P2P vs multi-branch detour ratios)
    # ------------------------------------------------------------------
    p2p_ratios: list[tuple[float, str, list[float]]] = []
    multi_ratios: list[tuple[float, str, list[float]]] = []
    vias_per_sig: list[tuple[int, str, list[float]]] = []

    for net in signal_nets:
        nt = tracks_by_net.get(net, [])
        npads = pads_by_net.get(net, [])
        nv = vias_by_net.get(net, [])
        if nt or nv:
            v_loc = [round(nv[0].x, 2), round(nv[0].y, 2)] if nv else [round(nt[0].x1, 2), round(nt[0].y1, 2)]
            vias_per_sig.append((len(nv), net, v_loc))
        if net in unrouted_set or len(npads) < 2 or not nt:
            continue
        actual_len = sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in nt)
        pts = [(p.x, p.y) for _r, p in npads]
        mst_man = _mst_manhattan_mil(pts)
        if mst_man < 5.0:
            continue
        ratio = actual_len / mst_man
        loc = [round(0.5 * (pts[0][0] + pts[-1][0]), 2), round(0.5 * (pts[0][1] + pts[-1][1]), 2)]
        if len(npads) == 2:
            p2p_ratios.append((ratio, net, loc))
        else:
            multi_ratios.append((ratio, net, loc))

    p2p_vals = sorted(r for r, _n, _l in p2p_ratios)
    multi_vals = sorted(r for r, _n, _l in multi_ratios)
    via_vals = sorted(float(c) for c, _n, _l in vias_per_sig)
    worst_p2p = max(p2p_ratios, key=lambda x: x[0]) if p2p_ratios else None
    worst_multi = max(multi_ratios, key=lambda x: x[0]) if multi_ratios else None
    worst_via = max(vias_per_sig, key=lambda x: x[0]) if vias_per_sig else None

    flow_smoothness = {
        "p2p_detour_ratio": {
            "median": round(_percentile(p2p_vals, 0.5) or 0.0, 4) if p2p_vals else None,
            "p95": round(_percentile(p2p_vals, 0.95) or 0.0, 4) if p2p_vals else None,
            "max": round(worst_p2p[0], 4) if worst_p2p else None,
            "denominator": len(p2p_vals),
            "unit": "ratio (actual_len / manhattan_len)",
            "status": "MEASURED" if p2p_vals else "UNMEASURED",
            "unmeasured_reason": None if p2p_vals else "no_routed_2pad_signal_nets",
            "worst_net": worst_p2p[1] if worst_p2p else None,
            "worst_location_mil": worst_p2p[2] if worst_p2p else None,
            "worst_location_mm": [round(v * MIL_TO_MM, 3) for v in worst_p2p[2]] if worst_p2p else None,
        },
        "multi_branch_detour_ratio": {
            "median": round(_percentile(multi_vals, 0.5) or 0.0, 4) if multi_vals else None,
            "p95": round(_percentile(multi_vals, 0.95) or 0.0, 4) if multi_vals else None,
            "max": round(worst_multi[0], 4) if worst_multi else None,
            "denominator": len(multi_vals),
            "unit": "ratio (actual_len / mst_manhattan_len)",
            "status": "MEASURED" if multi_vals else "NOT_APPLICABLE",
            "unmeasured_reason": None if multi_vals else "no_routed_3plus_pad_signal_nets",
            "worst_net": worst_multi[1] if worst_multi else None,
            "worst_location_mil": worst_multi[2] if worst_multi else None,
            "worst_location_mm": [round(v * MIL_TO_MM, 3) for v in worst_multi[2]] if worst_multi else None,
        },
        "vias_per_signal_net": {
            "mean": round(sum(via_vals) / max(1, len(via_vals)), 3) if via_vals else None,
            "median": round(_percentile(via_vals, 0.5) or 0.0, 2) if via_vals else None,
            "p95": round(_percentile(via_vals, 0.95) or 0.0, 2) if via_vals else None,
            "max": int(worst_via[0]) if worst_via else None,
            "denominator": len(via_vals),
            "unit": "vias/net",
            "status": "MEASURED" if via_vals else "UNMEASURED",
            "unmeasured_reason": None if via_vals else "no_signal_nets",
            "worst_net": worst_via[1] if worst_via else None,
            "worst_location_mil": worst_via[2] if worst_via else None,
            "worst_location_mm": [round(v * MIL_TO_MM, 3) for v in worst_via[2]] if worst_via else None,
        },
        "redundant_layer_bounces": {
            "count": len(redundant_bounces),
            "denominator": len(signal_nets),
            "unit": "bounces",
            "status": "MEASURED",
            "unmeasured_reason": None,
            "worst_net": redundant_bounces[0]["net"] if redundant_bounces else None,
            "worst_location_mil": redundant_bounces[0]["xy_mil"] if redundant_bounces else None,
            "worst_location_mm": [round(v * MIL_TO_MM, 3) for v in redundant_bounces[0]["xy_mil"]] if redundant_bounces else None,
            "samples": redundant_bounces[:10],
        },
        "non_tuning_short_fragments": {
            "count": non_tuning_short_frags,
            "ratio_pct": round(100.0 * non_tuning_short_frags / max(1, non_tuning_sig_segs), 2),
            "denominator": non_tuning_sig_segs,
            "unit": "segments (< 10 mil in trunk zone)",
            "status": "MEASURED" if non_tuning_sig_segs else "UNMEASURED",
            "unmeasured_reason": None if non_tuning_sig_segs else "no_trunk_signal_segments",
            "worst_net": worst_frag[1] if worst_frag else None,
            "worst_location_mil": worst_frag[2] if worst_frag else None,
            "worst_location_mm": [round(v * MIL_TO_MM, 3) for v in worst_frag[2]] if worst_frag else None,
        },
        "non_tuning_reverse_foldbacks": {
            "count": non_tuning_foldbacks,
            "denominator": non_tuning_corners,
            "unit": "acute foldback vertices (> 120 deg turn)",
            "status": "MEASURED" if non_tuning_corners else "NOT_APPLICABLE",
            "unmeasured_reason": None if non_tuning_corners else "no_non_tuning_corners",
            "worst_net": worst_foldback[1] if worst_foldback else None,
            "worst_location_mil": worst_foldback[2] if worst_foldback else None,
            "worst_location_mm": [round(v * MIL_TO_MM, 3) for v in worst_foldback[2]] if worst_foldback else None,
        },
    }

    # ------------------------------------------------------------------
    # Pillar 2: Bundling & Order (per-interface + zone-split angle discipline)
    # ------------------------------------------------------------------
    iface_list = list(interfaces) if interfaces is not None else _auto_detect_interfaces(pcb)
    iface_reports: list[dict[str, Any]] = []
    for item in iface_list:
        iname = str(item.get("interface") or item.get("name") or item.get("group") or "GROUP")
        gnets = list(dict.fromkeys(str(n) for n in (item.get("nets") or ()) if str(n)))
        if not gnets:
            continue
        connected_g = [n for n in gnets if n not in unrouted_set and (tracks_by_net.get(n) or len(pads_by_net.get(n, ())) < 2)]
        missing_g = [n for n in gnets if not tracks_by_net.get(n)]

        # Endpoint order inversions (project source/dest pads along principal transverse axis)
        src_pts: list[tuple[str, float, float]] = []
        dst_pts: list[tuple[str, float, float]] = []
        for n in gnets:
            plist = pads_by_net.get(n, [])
            if len(plist) >= 2:
                # Deterministic endpoint ordering: leftmost/bottom pad vs rightmost/top pad
                p_sorted = sorted(plist, key=lambda rp: (rp[1].x, rp[1].y))
                src_pts.append((n, p_sorted[0][1].x, p_sorted[0][1].y))
                dst_pts.append((n, p_sorted[-1][1].x, p_sorted[-1][1].y))
        inversions = None
        inv_denom = 0
        if len(src_pts) >= 2:
            vx = sum(d[1] - s[1] for s, d in zip(src_pts, dst_pts, strict=False)) / len(src_pts)
            vy = sum(d[2] - s[2] for s, d in zip(src_pts, dst_pts, strict=False)) / len(src_pts)
            vl = math.hypot(vx, vy)
            if vl > 1e-3:
                nx_a, ny_a = -vy / vl, vx / vl
                order_src = [n for n, _x, _y in sorted(src_pts, key=lambda t: t[1] * nx_a + t[2] * ny_a)]
                order_dst = [n for n, _x, _y in sorted(dst_pts, key=lambda t: t[1] * nx_a + t[2] * ny_a)]
                inversions = _count_order_inversions(order_src, order_dst)
                inv_denom = len(src_pts) * (len(src_pts) - 1) // 2

        # Trunk-zone same-layer ratio, intra-group spacing variation, and off-corridor detours
        trunk_len_by_layer: dict[int, float] = collections.defaultdict(float)
        trunk_segs_group: list[PcbTrack] = []
        for n in gnets:
            for s in tracks_by_net.get(n, ()):
                if seg_zone_map.get(id(s), "trunk_zone") == "trunk_zone":
                    sl = math.hypot(s.x2 - s.x1, s.y2 - s.y1)
                    trunk_len_by_layer[s.layer_id] += sl
                    trunk_segs_group.append(s)
        tot_trunk_len = sum(trunk_len_by_layer.values())
        dom_layer = max(trunk_len_by_layer.items(), key=lambda kv: kv[1])[0] if trunk_len_by_layer else None
        same_layer_ratio = round(trunk_len_by_layer[dom_layer] / tot_trunk_len, 4) if (dom_layer is not None and tot_trunk_len > 0) else None

        # Intra-group spacing variation on dominant layer parallel trunk segments (strictly within THIS group!)
        pitches: list[float] = []
        if dom_layer is not None:
            dom_segs = [s for s in trunk_segs_group if s.layer_id == dom_layer and math.hypot(s.x2 - s.x1, s.y2 - s.y1) >= 25.0]
            for i_s, sa in enumerate(dom_segs):
                la = math.hypot(sa.x2 - sa.x1, sa.y2 - sa.y1)
                ux, uy = (sa.x2 - sa.x1) / la, (sa.y2 - sa.y1) / la
                best_d: float | None = None
                for j_s, sb in enumerate(dom_segs):
                    if i_s == j_s or sb.net == sa.net:
                        continue
                    lb = math.hypot(sb.x2 - sb.x1, sb.y2 - sb.y1)
                    if abs(ux * (sb.x2 - sb.x1) / lb + uy * (sb.y2 - sb.y1) / lb) < 0.97:
                        continue
                    d = _seg_to_seg_dist(sa.x1, sa.y1, sa.x2, sa.y2, sb.x1, sb.y1, sb.x2, sb.y2)
                    if d <= 120.0 and (best_d is None or d < best_d):
                        best_d = d
                if best_d is not None:
                    pitches.append(best_d)
        if len(pitches) >= 2:
            _mean_p = sum(pitches) / len(pitches)
            spacing_std = round(math.sqrt(sum((v - _mean_p) ** 2 for v in pitches) / len(pitches)), 3)
        else:
            spacing_std = 0.0 if len(pitches) == 1 else None
        spacing_spread = round(max(pitches) - min(pitches), 3) if len(pitches) >= 2 else (0.0 if len(pitches) == 1 else None)

        # Off-corridor detours relative to median lateral coordinate of group trunk midpoints
        off_corridor_nets: list[str] = []
        worst_corridor: tuple[float, str, list[float]] | None = None
        if len(src_pts) >= 2 and trunk_segs_group:
            vx = sum(d[1] - s[1] for s, d in zip(src_pts, dst_pts, strict=False)) / len(src_pts)
            vy = sum(d[2] - s[2] for s, d in zip(src_pts, dst_pts, strict=False)) / len(src_pts)
            vl = math.hypot(vx, vy)
            if vl > 1e-3:
                nx_a, ny_a = -vy / vl, vx / vl
                pad_lats = [p[1] * nx_a + p[2] * ny_a for p in (*src_pts, *dst_pts)]
                corr_lo, corr_hi = min(pad_lats) - 120.0, max(pad_lats) + 120.0
                for n in gnets:
                    for s in tracks_by_net.get(n, ()):
                        if seg_zone_map.get(id(s), "trunk_zone") != "trunk_zone":
                            continue
                        mx, my = 0.5 * (s.x1 + s.x2), 0.5 * (s.y1 + s.y2)
                        lat = mx * nx_a + my * ny_a
                        dev = max(0.0, corr_lo - lat, lat - corr_hi)
                        if dev > 0.0:
                            if n not in off_corridor_nets:
                                off_corridor_nets.append(n)
                            if worst_corridor is None or dev > worst_corridor[0]:
                                worst_corridor = (dev, n, [round(mx, 2), round(my, 2)])

        iface_reports.append(
            {
                "interface": iname,
                "planned_members": len(gnets),
                "complete_members": len(connected_g),
                "missing_members": missing_g,
                "complete_ratio": round(len(connected_g) / max(1, len(gnets)), 4),
                "endpoint_order_inversions": {
                    "count": inversions,
                    "denominator": inv_denom,
                    "unit": "inversions",
                    "status": "MEASURED" if inversions is not None else "UNMEASURED",
                },
                "trunk_dominant_layer_id": dom_layer,
                "trunk_same_layer_ratio": {
                    "value": same_layer_ratio,
                    "denominator_mil": round(tot_trunk_len, 2),
                    "unit": "ratio",
                    "status": "MEASURED" if same_layer_ratio is not None else "UNMEASURED",
                },
                "intra_group_spacing_variation_mil": {
                    "std_mil": spacing_std,
                    "spread_mil": spacing_spread,
                    "denominator": len(pitches),
                    "unit": "mil",
                    "status": "MEASURED" if pitches else "UNMEASURED",
                },
                "off_corridor_detour": {
                    "count": len(off_corridor_nets),
                    "denominator": len(gnets),
                    "off_corridor_nets": off_corridor_nets,
                    "worst_net": worst_corridor[1] if worst_corridor else None,
                    "worst_deviation_mil": round(worst_corridor[0], 2) if worst_corridor else 0.0,
                    "worst_location_mil": worst_corridor[2] if worst_corridor else None,
                },
            }
        )

    angle_by_zone = {}
    for zname, zs in zone_stats.items():
        tot_z = zs["total_segments"]
        angle_by_zone[zname] = {
            "octilinear_pct": round(100.0 * zs["octilinear_segments"] / tot_z, 2) if tot_z else None,
            "off_45_count": zs["off_45_count"],
            "denominator": tot_z,
            "unit": "percent",
            "status": "MEASURED" if tot_z else "NOT_APPLICABLE",
            "worst_net": zs["worst_net"],
            "worst_location_mil": zs["worst_xy_mil"],
            "worst_location_mm": [round(v * MIL_TO_MM, 3) for v in zs["worst_xy_mil"]] if zs["worst_xy_mil"] else None,
        }

    bundling_order = {
        "interface_groups": iface_reports,
        "angle_consistency_by_zone": angle_by_zone,
    }

    # ------------------------------------------------------------------
    # Pillar 3: Serpentine & Timing Effectiveness (geometry + ps if stackup valid)
    # ------------------------------------------------------------------
    diff_pairs_found: list[tuple[str, str]] = []
    seen_dp: set[tuple[str, str]] = set()
    trks_net_set = set(tracks_by_net)
    for net in sorted(trks_net_set):
        for sp, sn in DIFF_SUFFIX_PAIRS:
            if net.upper().endswith(sp):
                cand_u = (net[: len(net) - len(sp)] + sn).upper()
                mate = next((m for m in trks_net_set if m.upper() == cand_u and m != net), None)
                if mate:
                    pk = (min(net, mate), max(net, mate))
                    if pk not in seen_dp:
                        seen_dp.add(pk)
                        diff_pairs_found.append((net, mate))
                    break

    intra_skews_mil: list[tuple[float, str, list[float]]] = []
    intra_skews_ps: list[tuple[float, str, list[float]]] = []
    timing_gaps_global: list[str] = []
    for pn, nn in diff_pairs_found:
        lp = sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in tracks_by_net[pn])
        ln = sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in tracks_by_net[nn])
        loc = [round(tracks_by_net[pn][0].x1, 2), round(tracks_by_net[pn][0].y1, 2)]
        intra_skews_mil.append((abs(lp - ln), f"{pn}/{nn}", loc))
        if stackup is not None:
            dp_p = compute_path_propagation_delay_ps(
                pcb, pcb.tracks, pcb.vias, pn, stackup,
                package_delay_ps=package_delay_ps,
                package_delay_reference_plane=package_delay_reference_plane,
            )
            dp_n = compute_path_propagation_delay_ps(
                pcb, pcb.tracks, pcb.vias, nn, stackup,
                package_delay_ps=package_delay_ps,
                package_delay_reference_plane=package_delay_reference_plane,
            )
            timing_gaps_global.extend(dp_p.get("timing_model_gaps") or ())
            timing_gaps_global.extend(dp_n.get("timing_model_gaps") or ())
            if dp_p.get("total_delay_ps") is not None and dp_n.get("total_delay_ps") is not None:
                intra_skews_ps.append((abs(float(dp_p["total_delay_ps"]) - float(dp_n["total_delay_ps"])), f"{pn}/{nn}", loc))
        else:
            timing_gaps_global.append("missing_resolved_stackup")

    intra_mil_vals = sorted(x[0] for x in intra_skews_mil)
    intra_ps_vals = sorted(x[0] for x in intra_skews_ps)
    worst_intra_mil = max(intra_skews_mil, key=lambda x: x[0]) if intra_skews_mil else None
    worst_intra_ps = max(intra_skews_ps, key=lambda x: x[0]) if intra_skews_ps else None
    timing_gaps_global = list(dict.fromkeys(timing_gaps_global))

    # Inter-pair skew across differential pairs sharing the same interface group
    inter_pair_groups: list[dict[str, Any]] = []
    dp_by_member: dict[str, tuple[str, str]] = {}
    for pn, nn in diff_pairs_found:
        dp_by_member[pn] = (pn, nn)
        dp_by_member[nn] = (pn, nn)
    for item in iface_list:
        iname = str(item.get("interface") or item.get("name") or item.get("group") or "GROUP")
        gnets = set(str(n) for n in (item.get("nets") or ()) if str(n))
        pairs_in_grp = sorted({dp_by_member[n] for n in gnets if n in dp_by_member})
        if len(pairs_in_grp) < 2:
            continue
        pair_avg_mil: dict[str, float] = {}
        pair_avg_ps: dict[str, float] = {}
        for pn, nn in pairs_in_grp:
            lbl_p = f"{pn}/{nn}"
            lp = sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in tracks_by_net.get(pn, ()))
            ln = sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in tracks_by_net.get(nn, ()))
            pair_avg_mil[lbl_p] = 0.5 * (lp + ln)
            if stackup is not None:
                dp_p = compute_path_propagation_delay_ps(
                    pcb, pcb.tracks, pcb.vias, pn, stackup,
                    package_delay_ps=package_delay_ps,
                    package_delay_reference_plane=package_delay_reference_plane,
                )
                dp_n = compute_path_propagation_delay_ps(
                    pcb, pcb.tracks, pcb.vias, nn, stackup,
                    package_delay_ps=package_delay_ps,
                    package_delay_reference_plane=package_delay_reference_plane,
                )
                if dp_p.get("total_delay_ps") is not None and dp_n.get("total_delay_ps") is not None:
                    pair_avg_ps[lbl_p] = 0.5 * (float(dp_p["total_delay_ps"]) + float(dp_n["total_delay_ps"]))
        spread_mil_ip = max(pair_avg_mil.values()) - min(pair_avg_mil.values())
        spread_ps_ip = (
            round(max(pair_avg_ps.values()) - min(pair_avg_ps.values()), 4)
            if len(pair_avg_ps) == len(pairs_in_grp)
            else None
        )
        inter_pair_groups.append(
            {
                "interface": iname,
                "pair_count": len(pairs_in_grp),
                "inter_pair_skew_mil": round(spread_mil_ip, 3),
                "inter_pair_skew_mm": round(spread_mil_ip * MIL_TO_MM, 4),
                "inter_pair_skew_ps": spread_ps_ip,
                "status": "MEASURED" if spread_ps_ip is not None else "GEOMETRY_ONLY",
                "worst_pair": min(pair_avg_mil.items(), key=lambda kv: kv[1])[0],
            }
        )

    serpentine_timing = {
        "compensation_zone_count": {
            "count": meander_zone_count,
            "denominator": len(signal_nets),
            "unit": "zones",
            "status": "MEASURED",
        },
        "self_coupling_risk": {
            "count": len(self_coupling_risks),
            "min_wave_self_gap_mil": round(min_wave_gap_overall, 2) if min_wave_gap_overall is not None else None,
            "denominator": meander_zone_count,
            "unit": "zones with edge gap < 3W",
            "status": "MEASURED" if meander_zone_count else "NOT_APPLICABLE",
            "worst_net": self_coupling_risks[0]["net"] if self_coupling_risks else None,
            "worst_location_mil": self_coupling_risks[0]["xy_mil"] if self_coupling_risks else None,
            "samples": self_coupling_risks[:10],
        },
        "diff_intra_pair_skew_mil": {
            "median": round(_percentile(intra_mil_vals, 0.5) or 0.0, 3) if intra_mil_vals else None,
            "p95": round(_percentile(intra_mil_vals, 0.95) or 0.0, 3) if intra_mil_vals else None,
            "max": round(worst_intra_mil[0], 3) if worst_intra_mil else None,
            "denominator": len(intra_mil_vals),
            "unit": "mil",
            "status": "MEASURED" if intra_mil_vals else "NOT_APPLICABLE",
            "worst_net": worst_intra_mil[1] if worst_intra_mil else None,
            "worst_location_mil": worst_intra_mil[2] if worst_intra_mil else None,
        },
        "diff_intra_pair_skew_ps": {
            "median": round(_percentile(intra_ps_vals, 0.5) or 0.0, 4) if intra_ps_vals else None,
            "max": round(worst_intra_ps[0], 4) if worst_intra_ps else None,
            "denominator": len(intra_ps_vals),
            "unit": "ps",
            "status": "MEASURED" if intra_ps_vals else "UNMEASURED",
            "unmeasured_reason": None if intra_ps_vals else (",".join(timing_gaps_global) or "no_diff_pairs_or_stackup"),
            "worst_net": worst_intra_ps[1] if worst_intra_ps else None,
            "worst_location_mil": worst_intra_ps[2] if worst_intra_ps else None,
        },
        "diff_inter_pair_groups": {
            "groups": inter_pair_groups,
            "denominator": len(inter_pair_groups),
            "unit": "multi-pair interface groups",
            "status": "MEASURED" if inter_pair_groups else "NOT_APPLICABLE",
        },
    }

    # ------------------------------------------------------------------
    # Pillar 4: Layout & Decoupling Rationality
    # ------------------------------------------------------------------
    ic_comps = [c for c in pcb.components.values() if c.designator.upper().startswith("U")]
    cap_comps = [c for c in pcb.components.values() if c.designator.upper().startswith("C")]
    gnd_vias = [(v.x, v.y) for v in pcb.vias if _GND_RE.match(v.net or "")]

    power_domains: list[dict[str, Any]] = []
    pwr_nets_on_ic = sorted({p.net for u in ic_comps for p in u.pads if p.net and _PWR_RE.match(p.net) and not _GND_RE.match(p.net)})
    for pnet in pwr_nets_on_ic[:30]:
        u_pads = [(u.designator, p) for u in ic_comps for p in u.pads if p.net == pnet]
        c_pads = [(c.designator, p, c) for c in cap_comps for p in c.pads if p.net == pnet]
        if not u_pads:
            continue
        if not c_pads:
            power_domains.append(
                {
                    "rail": pnet,
                    "ic_power_pins": len(u_pads),
                    "decoupling_caps_found": 0,
                    "worst_pin_to_cap_mm": None,
                    "status": "NO_LOCAL_DECOUPLING_CAP",
                    "worst_location_mil": [round(u_pads[0][1].x, 2), round(u_pads[0][1].y, 2)],
                }
            )
            continue
        worst_d = -1.0
        worst_u = ""
        worst_c = ""
        worst_xy = [0.0, 0.0]
        for udes, up in u_pads:
            d_min, c_near = min((math.hypot(up.x - cp.x, up.y - cp.y), cdes) for cdes, cp, _cc in c_pads)
            if d_min > worst_d:
                worst_d = d_min
                worst_u = f"{udes}.{up.num}"
                worst_c = c_near
                worst_xy = [round(up.x, 2), round(up.y, 2)]
        # Estimate GND return distance for capacitors on this rail
        gnd_ret_dists: list[float] = []
        for _cdes, _cp, cobj in c_pads:
            for gp in cobj.pads:
                if _GND_RE.match(gp.net or "") and gnd_vias:
                    gnd_ret_dists.append(min(math.hypot(gp.x - vx, gp.y - vy) for vx, vy in gnd_vias))
        power_domains.append(
            {
                "rail": pnet,
                "ic_power_pins": len(u_pads),
                "decoupling_caps_found": len({cd for cd, _p, _c in c_pads}),
                "worst_pin_to_cap_mm": round(worst_d * MIL_TO_MM, 3),
                "worst_ic_pin": worst_u,
                "nearest_cap_for_worst_pin": worst_c,
                "median_cap_gnd_via_mm": round((_percentile(sorted(gnd_ret_dists), 0.5) or 0.0) * MIL_TO_MM, 3) if gnd_ret_dists else None,
                "status": "MEASURED",
                "worst_location_mil": worst_xy,
            }
        )

    # Large BGA backside component context (descriptive only — never a raw count pass target)
    bga_backside: list[dict[str, Any]] = []
    for u in ic_comps:
        if len(u.pads) >= 100:
            x1, y1, x2, y2 = u.bbox
            opp_lid = 2 if u.layer_id == 1 else 1
            back_refs = [
                c.designator
                for c in pcb.components.values()
                if c.layer_id == opp_lid and x1 <= c.x <= x2 and y1 <= c.y <= y2
            ]
            bga_backside.append(
                {
                    "bga_ref": u.designator,
                    "pad_count": len(u.pads),
                    "backside_components_in_bbox": len(back_refs),
                    "bbox_mil": [round(x1, 1), round(y1, 1), round(x2, 1), round(y2, 1)],
                }
            )

    xtals = [
        {"ref": c.designator, "xy_mil": [round(c.x, 1), round(c.y, 1)], "layer_id": c.layer_id}
        for c in pcb.components.values()
        if _XTAL_REF_RE.match(c.designator)
    ]

    layout_decoupling = {
        "power_domains": power_domains,
        "bga_backside_context": bga_backside,
        "crystals": xtals,
    }

    # ------------------------------------------------------------------
    # Pillar 5: Engineering Readability (colors, silkscreen, unrouted)
    # ------------------------------------------------------------------
    all_pads = [p for c in pcb.components.values() for p in c.pads]
    silk_over_pad = 0
    silk_over_via = 0
    worst_silk: dict[str, Any] | None = None
    for st in pcb.silk_texts:
        cu_lid = 1 if st.layer_id == 3 else (2 if st.layer_id == 4 else None)
        if cu_lid is None:
            continue
        hit_p = any(
            p.layer_id in {cu_lid, 12} and abs(st.x - p.x) <= p.width * 0.5 + 4.0 and abs(st.y - p.y) <= p.height * 0.5 + 4.0
            for p in all_pads
        )
        hit_v = any(math.hypot(st.x - v.x, st.y - v.y) <= v.via_d * 0.5 + 3.0 for v in pcb.vias)
        if hit_p:
            silk_over_pad += 1
            if worst_silk is None:
                worst_silk = {"text": st.text, "reason": "silk_over_pad", "xy_mil": [round(st.x, 1), round(st.y, 1)]}
        if hit_v:
            silk_over_via += 1
            if worst_silk is None:
                worst_silk = {"text": st.text, "reason": "silk_over_via", "xy_mil": [round(st.x, 1), round(st.y, 1)]}

    if net_attributes is not None:
        colored_n = sum(1 for v in net_attributes.values() if v.get("specialColor"))
        typed_n = sum(1 for v in net_attributes.values() if v.get("netType"))
        diff_n = sum(1 for v in net_attributes.values() if v.get("differentialName"))
        eq_n = sum(1 for v in net_attributes.values() if v.get("equalLengthGroupName"))
        color_cov = {
            "colored_nets": colored_n,
            "net_type_assigned": typed_n,
            "differential_name_assigned": diff_n,
            "equal_length_group_assigned": eq_n,
            "denominator": max(1, len(net_attributes)),
            "unit": "nets",
            "status": "MEASURED",
        }
    else:
        color_cov = {
            "colored_nets": None,
            "net_type_assigned": None,
            "differential_name_assigned": None,
            "equal_length_group_assigned": None,
            "denominator": 0,
            "unit": "nets",
            "status": "UNMEASURED",
            "unmeasured_reason": "net_attributes_not_supplied",
        }

    engineering_readability = {
        "native_net_attributes": color_cov,
        "silkscreen": {
            "total_silk_texts": len(pcb.silk_texts),
            "silk_over_pad_count": silk_over_pad,
            "silk_over_via_count": silk_over_via,
            "denominator": len(pcb.silk_texts),
            "unit": "silk texts",
            "status": "MEASURED" if pcb.silk_texts else "NOT_APPLICABLE",
            "worst_offender": worst_silk,
        },
        "unrouted_signals": {
            "unrouted_signal_net_count": airwire_rep["unrouted_signal_net_count"],
            "signal_airwire_count": airwire_rep["signal_airwire_count"],
            "power_gnd_airwire_count": airwire_rep["power_gnd_airwire_count"],
            "signal_routed_ratio": airwire_rep["signal_routed_ratio"],
            "denominator": airwire_rep["total_signal_multi_pad_nets"],
            "unit": "signal nets (excluding power/GND planes)",
            "projected_cross_layer_crossings": airwire_rep["projected_cross_layer_crossings"],
            "status": "MEASURED",
        },
    }

    # Best & worst representative excerpts (anti cherry-picking per Section 6)
    best_p2p = min(p2p_ratios, key=lambda x: x[0]) if p2p_ratios else None
    excerpts = {
        "best_p2p_net": {"net": best_p2p[1], "detour_ratio": round(best_p2p[0], 4), "xy_mil": best_p2p[2]} if best_p2p else None,
        "worst_p2p_net": {"net": worst_p2p[1], "detour_ratio": round(worst_p2p[0], 4), "xy_mil": worst_p2p[2]} if worst_p2p else None,
        "worst_via_net": {"net": worst_via[1], "vias": worst_via[0], "xy_mil": worst_via[2]} if worst_via else None,
        "worst_unrouted_airwire": airwire_rep["airwires"][0] if airwire_rep["airwires"] else None,
    }

    return {
        "board_title": pcb.title,
        "copper_layers": active_copper_layers(pcb),
        "signal_nets_count": len(signal_nets),
        "flow_smoothness": flow_smoothness,
        "bundling_order": bundling_order,
        "serpentine_timing": serpentine_timing,
        "layout_decoupling": layout_decoupling,
        "engineering_readability": engineering_readability,
        "best_and_worst_excerpts": excerpts,
    }


def render_dfm_overlay_view(
    pcb: ParsedPcb,
    out_base_path: Path | None = None,
    *,
    audit_report: Mapping[str, Any] | None = None,
    crop_mil: tuple[float, float, float, float] | None = None,
    layer_filter: int | None = None,
    px_per_mm: float = 16.0,
    formats: Sequence[str] = ("svg", "png"),
    title: str | None = None,
) -> dict[str, Any]:
    """Render a 2D DFM verification overlay showing rounded outline, L48 translucent body, L3/L4 silk white frames,
    designator text bboxes, and vivid RED highlight boxes on body/silk collisions, overhangs & via-in-body findings.
    """
    from .pcb_metrics import component_body_bbox, component_silk_bbox, estimate_silk_text_bbox

    if audit_report is None:
        from .pcb_audit import audit_pcb_geometry

        audit_report = audit_pcb_geometry(pcb)

    sm = audit_report.get("summary") or {}
    p21_s = sm.get("placement_dfm_p21") or {}
    p22_s = sm.get("board_edge_overhang_p22") or {}
    p23_s = sm.get("via_body_pad_dfm_p23") or {}

    crop_box = _resolve_crop_mil(pcb, crop_mil, None)
    cx1, cy1, cx2, cy2 = crop_box
    px_per_mil = float(px_per_mm) * MIL_TO_MM
    board_w_px = max(320, int(round((cx2 - cx1) * px_per_mil)))
    board_h_px = max(240, int(round((cy2 - cy1) * px_per_mil)))
    margin_px = 28
    header_h_px = 38
    total_w_px = board_w_px + margin_px * 2
    total_h_px = board_h_px + margin_px * 2 + header_h_px

    def _to_px(xm: float, ym: float) -> tuple[float, float]:
        return (
            margin_px + (xm - cx1) * px_per_mil,
            margin_px + header_h_px + (cy2 - ym) * px_per_mil,
        )

    def _in_box(bb: tuple[float, float, float, float]) -> bool:
        return not (bb[2] < cx1 or bb[0] > cx2 or bb[3] < cy1 or bb[1] > cy2)

    red_refs: set[str] = set()
    for hi in (
        *(p21_s.get("body_collisions") or {}).get("items", ()),
        *(p21_s.get("body_over_pad") or {}).get("items", ()),
        *(p21_s.get("silk_courtyard_overlap") or {}).get("errors", ()),
    ):
        for r in hi.get("refs", ()):
            red_refs.add(str(r))
    amber_refs: set[str] = set()
    for hi in (p21_s.get("silk_courtyard_overlap") or {}).get("warnings", ()):
        for r in hi.get("refs", ()):
            if str(r) not in red_refs:
                amber_refs.add(str(r))
    overhang_refs = {str(ov.get("ref")) for ov in p22_s.get("violations", ()) if ov.get("ref")}
    via_warn_pts = [(float(v["x"]), float(v["y"])) for v in p23_s.get("body_warnings", ())]
    via_err_pts = [(float(v["x"]), float(v["y"])) for v in p23_s.get("pad_errors", ())]

    hdr = title or (
        f"DFM 3-LAYER OVERLAY | {pcb.title} | "
        f"BODY/SILK ERR={len(red_refs)} | OVERHANG={len(overhang_refs)} | VIA_BODY={len(via_warn_pts)}"
    )
    fmt_set = {f.lower() for f in formats}
    svg_text: str | None = None
    png_bytes: bytes | None = None

    if "svg" in fmt_set:
        parts = [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{total_w_px}" height="{total_h_px}" viewBox="0 0 {total_w_px} {total_h_px}">',
            '<rect width="100%" height="100%" fill="#0b1219"/>',
            f'<text x="{margin_px}" y="26" fill="#f1f5f9" font-family="Consolas, monospace" font-size="13" font-weight="bold">{_xml_escape(hdr)}</text>',
        ]
        if len(pcb.board_outline) >= 3:
            ol_s = " ".join(f"{_to_px(px, py)[0]:.1f},{_to_px(px, py)[1]:.1f}" for px, py in pcb.board_outline)
            parts.append(f'<polygon points="{ol_s}" fill="#102520" stroke="#34d399" stroke-width="2"/>')
        for tr in pcb.tracks:
            if layer_filter is not None and tr.layer_id != layer_filter:
                continue
            if not _in_box((min(tr.x1, tr.x2), min(tr.y1, tr.y2), max(tr.x1, tr.x2), max(tr.y1, tr.y2))):
                continue
            ax, ay = _to_px(tr.x1, tr.y1)
            bx, by = _to_px(tr.x2, tr.y2)
            tcol = "#991b1b" if tr.layer_id == 1 else ("#1d4ed8" if tr.layer_id == 2 else "#7e22ce")
            parts.append(f'<line x1="{ax:.1f}" y1="{ay:.1f}" x2="{bx:.1f}" y2="{by:.1f}" stroke="{tcol}" stroke-width="{max(0.8, tr.width * px_per_mil):.1f}" stroke-opacity="0.65"/>')
        for des, comp in sorted(pcb.components.items()):
            if layer_filter is not None and comp.layer_id != layer_filter:
                continue
            bd = component_body_bbox(comp)
            sk = component_silk_bbox(comp)
            if not _in_box((min(bd[0], sk[0]), min(bd[1], sk[1]), max(bd[2], sk[2]), max(bd[3], sk[3]))):
                continue
            bcol = "#f59e0b" if comp.layer_id == 1 else "#38bdf8"
            bx0, by0 = _to_px(bd[0], bd[3])
            bx1, by1 = _to_px(bd[2], bd[1])
            parts.append(f'<rect x="{bx0:.1f}" y="{by0:.1f}" width="{max(2.0, bx1 - bx0):.1f}" height="{max(2.0, by1 - by0):.1f}" fill="{bcol}" fill-opacity="0.22" stroke="{bcol}" stroke-width="1"/>')
            sx0, sy0 = _to_px(sk[0], sk[3])
            sx1, sy1 = _to_px(sk[2], sk[1])
            parts.append(f'<rect x="{sx0:.1f}" y="{sy0:.1f}" width="{max(2.0, sx1 - sx0):.1f}" height="{max(2.0, sy1 - sy0):.1f}" fill="none" stroke="#f8fafc" stroke-width="1" stroke-dasharray="3,2"/>')
            for p in comp.pads:
                px0, py0 = _to_px(p.x - 0.5 * p.width, p.y + 0.5 * p.height)
                px1, py1 = _to_px(p.x + 0.5 * p.width, p.y - 0.5 * p.height)
                pcol = "#fbbf24" if p.layer_id == 12 else ("#f87171" if p.layer_id == 1 else "#60a5fa")
                parts.append(f'<rect x="{px0:.1f}" y="{py0:.1f}" width="{max(1.5, px1 - px0):.1f}" height="{max(1.5, py1 - py0):.1f}" fill="{pcol}" fill-opacity="0.88"/>')
            if des in red_refs or des in overhang_refs:
                parts.append(f'<rect x="{sx0 - 3:.1f}" y="{sy0 - 3:.1f}" width="{max(6.0, sx1 - sx0 + 6):.1f}" height="{max(6.0, sy1 - sy0 + 6):.1f}" fill="#ef4444" fill-opacity="0.18" stroke="#ff2e2e" stroke-width="2.4"/>')
            elif des in amber_refs:
                parts.append(f'<rect x="{sx0 - 2:.1f}" y="{sy0 - 2:.1f}" width="{max(5.0, sx1 - sx0 + 4):.1f}" height="{max(5.0, sy1 - sy0 + 4):.1f}" fill="none" stroke="#f59e0b" stroke-width="1.8" stroke-dasharray="4,2"/>')
            parts.append(f'<text x="{0.5 * (bx0 + bx1):.1f}" y="{0.5 * (by0 + by1) + 3:.1f}" text-anchor="middle" fill="#e2e8f0" font-family="Consolas, monospace" font-size="9">{_xml_escape(des)}</text>')
        for v in pcb.vias:
            if not _in_box((v.x - v.via_d, v.y - v.via_d, v.x + v.via_d, v.y + v.via_d)):
                continue
            vx, vy = _to_px(v.x, v.y)
            ro = max(1.5, 0.5 * v.via_d * px_per_mil)
            ri = max(0.7, 0.5 * v.hole_d * px_per_mil)
            parts.append(f'<circle cx="{vx:.1f}" cy="{vy:.1f}" r="{ro:.1f}" fill="#eab308"/>')
            parts.append(f'<circle cx="{vx:.1f}" cy="{vy:.1f}" r="{ri:.1f}" fill="#0b1219"/>')
        for vx_m, vy_m in via_warn_pts + via_err_pts:
            if _in_box((vx_m - 20, vy_m - 20, vx_m + 20, vy_m + 20)):
                vx, vy = _to_px(vx_m, vy_m)
                parts.append(f'<circle cx="{vx:.1f}" cy="{vy:.1f}" r="11" fill="none" stroke="#ff2e2e" stroke-width="2.2"/>')
        parts.append("</svg>\n")
        svg_text = "\n".join(parts)

    if "png" in fmt_set:
        from .pcb_ruler_render import _RgbCanvas

        canvas = _RgbCanvas(total_w_px, total_h_px, (11, 18, 25))
        canvas.draw_text(margin_px, 12, hdr[:96], (241, 245, 249), scale=2)
        if len(pcb.board_outline) >= 3:
            canvas.draw_polygon_outline(
                [_to_px(px, py) for px, py in pcb.board_outline],
                (52, 211, 153),
                radius=1.3,
                alpha=0.95,
            )
        for tr in pcb.tracks:
            if layer_filter is not None and tr.layer_id != layer_filter:
                continue
            if not _in_box((min(tr.x1, tr.x2), min(tr.y1, tr.y2), max(tr.x1, tr.x2), max(tr.y1, tr.y2))):
                continue
            ax, ay = _to_px(tr.x1, tr.y1)
            bx, by = _to_px(tr.x2, tr.y2)
            tcol = (153, 27, 27) if tr.layer_id == 1 else ((30, 64, 175) if tr.layer_id == 2 else (126, 34, 206))
            canvas.draw_line(ax, ay, bx, by, tcol, radius=max(0.6, 0.5 * tr.width * px_per_mil), alpha=0.6)
        for des, comp in sorted(pcb.components.items()):
            if layer_filter is not None and comp.layer_id != layer_filter:
                continue
            bd = component_body_bbox(comp)
            sk = component_silk_bbox(comp)
            if not _in_box((min(bd[0], sk[0]), min(bd[1], sk[1]), max(bd[2], sk[2]), max(bd[3], sk[3]))):
                continue
            bx0, by0 = _to_px(bd[0], bd[3])
            bx1, by1 = _to_px(bd[2], bd[1])
            b_rgb = (245, 158, 11) if comp.layer_id == 1 else (56, 189, 248)
            canvas.fill_rect(int(bx0), int(by0), max(int(bx0) + 1, int(bx1)), max(int(by0) + 1, int(by1)), b_rgb, alpha=0.22)
            canvas.stroke_rect(int(bx0), int(by0), int(bx1), int(by1), b_rgb, width=1, alpha=0.75)
            sx0, sy0 = _to_px(sk[0], sk[3])
            sx1, sy1 = _to_px(sk[2], sk[1])
            canvas.draw_polygon_outline([(sx0, sy0), (sx1, sy0), (sx1, sy1), (sx0, sy1)], (241, 245, 249), radius=0.8, dashed=True, alpha=0.85)
            for p in comp.pads:
                px0, py0 = _to_px(p.x - 0.5 * p.width, p.y + 0.5 * p.height)
                px1, py1 = _to_px(p.x + 0.5 * p.width, p.y - 0.5 * p.height)
                p_rgb = (251, 191, 36) if p.layer_id == 12 else ((248, 113, 113) if p.layer_id == 1 else (96, 165, 250))
                canvas.fill_rect(int(px0), int(py0), max(int(px0) + 1, int(px1)), max(int(py0) + 1, int(py1)), p_rgb, alpha=0.88)
            if des in red_refs or des in overhang_refs:
                canvas.fill_rect(int(sx0) - 3, int(sy0) - 3, int(sx1) + 3, int(sy1) + 3, (239, 68, 68), alpha=0.22)
                canvas.stroke_rect(int(sx0) - 3, int(sy0) - 3, int(sx1) + 3, int(sy1) + 3, (255, 46, 46), width=3, alpha=0.98)
            elif des in amber_refs:
                canvas.stroke_rect(int(sx0) - 2, int(sy0) - 2, int(sx1) + 2, int(sy1) + 2, (245, 158, 11), width=2, alpha=0.95)
            if max(sx1 - sx0, sy1 - sy0) >= 24.0:
                canvas.draw_text(int(0.5 * (bx0 + bx1)) - len(des) * 3, int(0.5 * (by0 + by1)) - 3, des, (248, 250, 252), scale=1)
        for st in pcb.silk_texts:
            txt_s = st.text.strip()
            if txt_s not in pcb.components or st.layer_id not in {3, 4}:
                continue
            if layer_filter is not None and ((layer_filter == 1 and st.layer_id != 3) or (layer_filter == 2 and st.layer_id != 4)):
                continue
            tb = estimate_silk_text_bbox(st.x, st.y, txt_s, float(st.font_size or 40.0), float(st.angle), str(getattr(st, "origin", "CENTER_MIDDLE") or "CENTER_MIDDLE"), mirror=bool(st.mirror))
            if not _in_box(tb):
                continue
            tx0, ty0 = _to_px(tb[0], tb[3])
            tx1, ty1 = _to_px(tb[2], tb[1])
            canvas.stroke_rect(int(tx0), int(ty0), int(tx1), int(ty1), (253, 224, 71) if st.layer_id == 3 else (103, 232, 249), width=1, alpha=0.72)
        for v in pcb.vias:
            if not _in_box((v.x - v.via_d, v.y - v.via_d, v.x + v.via_d, v.y + v.via_d)):
                continue
            vx, vy = _to_px(v.x, v.y)
            canvas.fill_circle(vx, vy, max(1.4, 0.5 * v.via_d * px_per_mil), (234, 179, 8), alpha=0.9)
            canvas.fill_circle(vx, vy, max(0.7, 0.5 * v.hole_d * px_per_mil), (11, 18, 25), alpha=1.0)
        for vx_m, vy_m in via_warn_pts + via_err_pts:
            if _in_box((vx_m - 20, vy_m - 20, vx_m + 20, vy_m + 20)):
                vx, vy = _to_px(vx_m, vy_m)
                canvas.stroke_circle(vx, vy, 10.0, (255, 46, 46), thickness=2.4, alpha=0.98)
        png_bytes = canvas.to_png_bytes()

    files: dict[str, str] = {}
    if out_base_path is not None:
        base = Path(out_base_path)
        base.parent.mkdir(parents=True, exist_ok=True)
        if svg_text is not None:
            sp = base.with_suffix(".svg")
            sp.write_text(svg_text, encoding="utf-8")
            files["svg"] = str(sp)
        if png_bytes is not None:
            pp = base.with_suffix(".png")
            pp.write_bytes(png_bytes)
            files["png"] = str(pp)

    return {
        "view_type": "dfm_overlay",
        "width_px": total_w_px,
        "height_px": total_h_px,
        "red_refs": sorted(red_refs),
        "amber_refs": sorted(amber_refs),
        "overhang_refs": sorted(overhang_refs),
        "via_warn_count": len(via_warn_pts),
        "via_err_count": len(via_err_pts),
        "files": files,
    }
