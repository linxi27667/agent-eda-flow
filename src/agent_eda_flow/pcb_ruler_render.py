"""Pure-Python, zero-dependency lossless PNG renderer for `pcb-ruler bundle_inspect`.

Renders an engineering-grade coordinate-grid planning view (200 mil major grid + axis ticks,
board outline, 11.8 mil slot/hole halos, inner power-plane split lines, foreign pads/vias/tracks,
vivid color-coded target nets/pairs, ratlines, and `REF.PIN` tags) using only Python stdlib
(`zlib`, `struct`, `bytearray`) so it works identically even when NumPy/Pillow are not installed.
"""

from __future__ import annotations

import math
import struct
import zlib
from collections.abc import Sequence
from pathlib import Path

from .eprj3_parser import ParsedPcb
from .pcb_metrics import NATIVE_SLOT_CLEARANCE_MIL, SlotHoleGeom

# High-contrast vivid palette for up to 12 distinct target nets / diff pairs on dark CAD canvas
BUNDLE_PALETTE: tuple[tuple[int, int, int], ...] = (
    (56, 189, 248),   # sky cyan
    (250, 204, 21),   # vivid yellow
    (74, 222, 128),   # bright green
    (251, 113, 133),  # coral rose
    (167, 139, 250),  # violet
    (251, 146, 60),   # amber orange
    (45, 212, 191),   # teal
    (244, 114, 182),  # magenta pink
    (163, 230, 53),   # lime
    (96, 165, 250),   # royal blue
    (248, 113, 113),  # salmon red
    (52, 211, 153),   # emerald
)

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
    ",": ("00000", "00000", "00000", "00000", "00100", "00100", "01000"),
    "-": ("00000", "00000", "00000", "11111", "00000", "00000", "00000"),
    "_": ("00000", "00000", "00000", "00000", "00000", "00000", "11111"),
    ":": ("00000", "01100", "01100", "00000", "01100", "01100", "00000"),
    "/": ("00001", "00010", "00010", "00100", "01000", "01000", "10000"),
    "(": ("00010", "00100", "01000", "01000", "01000", "00100", "00010"),
    ")": ("01000", "00100", "00010", "00010", "00010", "00100", "01000"),
    "+": ("00000", "00100", "00100", "11111", "00100", "00100", "00000"),
    "=": ("00000", "00000", "11111", "00000", "11111", "00000", "00000"),
    "#": ("01010", "11111", "01010", "01010", "11111", "01010", "00000"),
    "$": ("00100", "01111", "10100", "01110", "00101", "11110", "00100"),
    "[": ("01110", "01000", "01000", "01000", "01000", "01000", "01110"),
    "]": ("01110", "00010", "00010", "00010", "00010", "00010", "01110"),
    "|": ("00100", "00100", "00100", "00100", "00100", "00100", "00100"),
}


class _RgbCanvas:
    """Fast pure-Python RGB24 framebuffer with lossless PNG export (zero external deps)."""

    __slots__ = ("w", "h", "buf", "stride")

    def __init__(self, w: int, h: int, bg: tuple[int, int, int]) -> None:
        self.w = int(w)
        self.h = int(h)
        self.stride = self.w * 3
        row = bytes(bg) * self.w
        self.buf = bytearray(row * self.h)

    def _blend_pixel(self, x: int, y: int, rgb: tuple[int, int, int], alpha: float = 1.0) -> None:
        if x < 0 or x >= self.w or y < 0 or y >= self.h:
            return
        idx = y * self.stride + x * 3
        if alpha >= 0.99:
            self.buf[idx] = rgb[0]
            self.buf[idx + 1] = rgb[1]
            self.buf[idx + 2] = rgb[2]
        else:
            inv = 1.0 - alpha
            self.buf[idx] = int(self.buf[idx] * inv + rgb[0] * alpha)
            self.buf[idx + 1] = int(self.buf[idx + 1] * inv + rgb[1] * alpha)
            self.buf[idx + 2] = int(self.buf[idx + 2] * inv + rgb[2] * alpha)

    def fill_rect(
        self, x0: int, y0: int, x1: int, y1: int, rgb: tuple[int, int, int], alpha: float = 1.0
    ) -> None:
        ax = max(0, min(x0, x1))
        bx = min(self.w, max(x0, x1))
        ay = max(0, min(y0, y1))
        by = min(self.h, max(y0, y1))
        if bx <= ax or by <= ay:
            return
        if alpha >= 0.99:
            span = bytes(rgb) * (bx - ax)
            s_len = len(span)
            for y in range(ay, by):
                off = y * self.stride + ax * 3
                self.buf[off : off + s_len] = span
        else:
            inv = 1.0 - alpha
            r_a, g_a, b_a = rgb[0] * alpha, rgb[1] * alpha, rgb[2] * alpha
            for y in range(ay, by):
                off = y * self.stride + ax * 3
                for _ in range(bx - ax):
                    self.buf[off] = int(self.buf[off] * inv + r_a)
                    self.buf[off + 1] = int(self.buf[off + 1] * inv + g_a)
                    self.buf[off + 2] = int(self.buf[off + 2] * inv + b_a)
                    off += 3

    def stroke_rect(
        self, x0: int, y0: int, x1: int, y1: int, rgb: tuple[int, int, int], width: int = 1, alpha: float = 1.0
    ) -> None:
        ax, bx = min(x0, x1), max(x0, x1)
        ay, by = min(y0, y1), max(y0, y1)
        w = max(1, int(width))
        self.fill_rect(ax, ay, bx + 1, ay + w, rgb, alpha)
        self.fill_rect(ax, by - w + 1, bx + 1, by + 1, rgb, alpha)
        self.fill_rect(ax, ay, ax + w, by + 1, rgb, alpha)
        self.fill_rect(bx - w + 1, ay, bx + 1, by + 1, rgb, alpha)

    def fill_circle(
        self, cx: float, cy: float, r: float, rgb: tuple[int, int, int], alpha: float = 1.0
    ) -> None:
        ri = max(1, int(math.ceil(r)))
        r2 = r * r
        y0 = max(0, int(math.floor(cy - ri)))
        y1 = min(self.h - 1, int(math.ceil(cy + ri)))
        for y in range(y0, y1 + 1):
            dy = y - cy
            rem = r2 - dy * dy
            if rem < 0.0:
                continue
            dx = math.sqrt(rem)
            x0 = max(0, int(math.floor(cx - dx)))
            x1 = min(self.w, int(math.ceil(cx + dx)) + 1)
            if x1 > x0:
                self.fill_rect(x0, y, x1, y + 1, rgb, alpha)

    def stroke_circle(
        self, cx: float, cy: float, r: float, rgb: tuple[int, int, int], thickness: float = 1.4, alpha: float = 1.0
    ) -> None:
        steps = max(20, int(math.ceil(2.0 * math.pi * max(r, 2.0) * 0.8)))
        pts = [
            (cx + r * math.cos(2.0 * math.pi * k / steps), cy + r * math.sin(2.0 * math.pi * k / steps))
            for k in range(steps)
        ]
        for i in range(steps):
            a = pts[i]
            b = pts[(i + 1) % steps]
            self.draw_line(a[0], a[1], b[0], b[1], rgb, radius=0.5 * thickness, alpha=alpha)

    def draw_line(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        rgb: tuple[int, int, int],
        *,
        radius: float = 1.0,
        alpha: float = 1.0,
    ) -> None:
        rad = max(0.5, float(radius))
        if rad <= 0.85:
            # Fast integer Bresenham for 1px lines
            ix1, iy1 = int(round(x1)), int(round(y1))
            ix2, iy2 = int(round(x2)), int(round(y2))
            dx, dy = abs(ix2 - ix1), abs(iy2 - iy1)
            sx = 1 if ix1 < ix2 else -1
            sy = 1 if iy1 < iy2 else -1
            err = dx - dy
            while True:
                self._blend_pixel(ix1, iy1, rgb, alpha)
                if ix1 == ix2 and iy1 == iy2:
                    break
                e2 = 2 * err
                if e2 > -dy:
                    err -= dy
                    ix1 += sx
                if e2 < dx:
                    err += dx
                    iy1 += sy
            return

        # Thick capsule scanline rasterizer (clean round caps & exact width)
        pad = int(math.ceil(rad + 1.0))
        bx0 = max(0, int(math.floor(min(x1, x2))) - pad)
        bx1 = min(self.w - 1, int(math.ceil(max(x1, x2))) + pad)
        by0 = max(0, int(math.floor(min(y1, y2))) - pad)
        by1 = min(self.h - 1, int(math.ceil(max(y1, y2))) + pad)
        if bx1 < bx0 or by1 < by0:
            return
        dx, dy = x2 - x1, y2 - y1
        l2 = dx * dx + dy * dy
        r2 = rad * rad
        for y in range(by0, by1 + 1):
            for x in range(bx0, bx1 + 1):
                if l2 <= 1e-6:
                    d2 = (x - x1) * (x - x1) + (y - y1) * (y - y1)
                else:
                    t = ((x - x1) * dx + (y - y1) * dy) / l2
                    if t < 0.0:
                        t = 0.0
                    elif t > 1.0:
                        t = 1.0
                    px = x1 + t * dx
                    py = y1 + t * dy
                    d2 = (x - px) * (x - px) + (y - py) * (y - py)
                if d2 <= r2:
                    self._blend_pixel(x, y, rgb, alpha)

    def draw_dashed_line(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        rgb: tuple[int, int, int],
        *,
        dash_px: float = 8.0,
        gap_px: float = 5.0,
        radius: float = 0.8,
        alpha: float = 0.9,
    ) -> None:
        dist = math.hypot(x2 - x1, y2 - y1)
        if dist < 1e-3:
            return
        ux, uy = (x2 - x1) / dist, (y2 - y1) / dist
        s = 0.0
        step = max(2.0, dash_px + gap_px)
        while s < dist:
            e = min(dist, s + dash_px)
            self.draw_line(x1 + ux * s, y1 + uy * s, x1 + ux * e, y1 + uy * e, rgb, radius=radius, alpha=alpha)
            s += step

    def draw_polygon_outline(
        self,
        pts: Sequence[tuple[float, float]],
        rgb: tuple[int, int, int],
        *,
        radius: float = 1.0,
        dashed: bool = False,
        alpha: float = 1.0,
    ) -> None:
        n = len(pts)
        if n < 2:
            return
        for i in range(n):
            a = pts[i]
            b = pts[(i + 1) % n]
            if dashed:
                self.draw_dashed_line(a[0], a[1], b[0], b[1], rgb, radius=radius, alpha=alpha)
            else:
                self.draw_line(a[0], a[1], b[0], b[1], rgb, radius=radius, alpha=alpha)

    def draw_text(
        self,
        x: int,
        y: int,
        text: str,
        rgb: tuple[int, int, int],
        *,
        scale: int = 1,
        bg: tuple[int, int, int] | None = None,
        bg_alpha: float = 0.85,
    ) -> None:
        sc = max(1, int(scale))
        s = str(text).upper()
        if bg is not None and s:
            tw = len(s) * 6 * sc + 4
            th = 7 * sc + 4
            self.fill_rect(x - 2, y - 2, x - 2 + tw, y - 2 + th, bg, alpha=bg_alpha)
        cur_x = int(x)
        for ch in s:
            glyph = _FONT_5X7.get(ch, _FONT_5X7[" "])
            for row_i, row_s in enumerate(glyph):
                for col_i, bit in enumerate(row_s):
                    if bit == "1":
                        self.fill_rect(
                            cur_x + col_i * sc,
                            y + row_i * sc,
                            cur_x + (col_i + 1) * sc,
                            y + (row_i + 1) * sc,
                            rgb,
                        )
            cur_x += 6 * sc

    def to_png_bytes(self) -> bytes:
        raw_rows = bytearray()
        row_b = self.stride
        for y in range(self.h):
            raw_rows.append(0)
            off = y * row_b
            raw_rows.extend(self.buf[off : off + row_b])
        compressed = zlib.compress(bytes(raw_rows), level=6)

        def _chunk(tag: bytes, data: bytes) -> bytes:
            crc = zlib.crc32(tag + data) & 0xFFFFFFFF
            return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

        ihdr = struct.pack(">IIBBBBB", self.w, self.h, 8, 2, 0, 0, 0)
        return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", compressed) + _chunk(b"IEND", b"")


def render_bundle_inspect_png(
    pcb: ParsedPcb,
    *,
    bbox_mil: tuple[float, float, float, float],
    target_nets: Sequence[str],
    layer_id: int | None,
    slot_holes: Sequence[SlotHoleGeom],
    power_split_edges: Sequence[tuple[float, float, float, float, str, int]],
    crossing_count: int,
    out_path: Path,
    grid_step_mil: float = 200.0,
    max_width_px: int = 1480,
) -> tuple[int, int]:
    """Render a crisp 200-mil coordinate-grid planning PNG for `pcb-ruler bundle_inspect`."""
    bx1, by1, bx2, by2 = bbox_mil
    span_x = max(100.0, bx2 - bx1)
    span_y = max(100.0, by2 - by1)

    header_h = 84
    margin_l = 76
    margin_r = 28
    margin_b = 48

    plot_w = max(720, min(max_width_px - margin_l - margin_r, 1360))
    scale = plot_w / span_x
    plot_h = int(round(span_y * scale))
    if plot_h > 960:
        plot_h = 960
        scale = plot_h / span_y
        plot_w = max(480, int(round(span_x * scale)))
    elif plot_h < 420:
        plot_h = 420
        scale = min(plot_w / span_x, plot_h / span_y)

    # Re-center viewport cleanly in plot area
    eff_w_px = span_x * scale
    eff_h_px = span_y * scale
    ox = margin_l + 0.5 * (plot_w - eff_w_px)
    oy = header_h + 0.5 * (plot_h - eff_h_px)

    total_w = margin_l + plot_w + margin_r
    total_h = header_h + plot_h + margin_b
    canvas = _RgbCanvas(total_w, total_h, (13, 21, 28))

    def tx(x: float) -> float:
        return ox + (x - bx1) * scale

    def ty(y: float) -> float:
        return oy + (by2 - y) * scale

    # Plot backdrop & border
    p_x0, p_y0 = int(round(tx(bx1))), int(round(ty(by2)))
    p_x1, p_y1 = int(round(tx(bx2))), int(round(ty(by1)))
    canvas.fill_rect(p_x0, p_y0, p_x1, p_y1, (16, 26, 35))

    # 1. 200-mil coordinate grid lines + numeric mil ticks
    step = float(grid_step_mil) if grid_step_mil > 0 else 200.0
    label_every = step
    while (span_x / label_every) > 14:
        label_every *= 2.0

    gx = math.ceil(bx1 / step) * step
    while gx <= bx2 + 1e-3:
        px = int(round(tx(gx)))
        is_major = abs((gx / label_every) - round(gx / label_every)) < 1e-3
        col = (38, 56, 74) if is_major else (24, 37, 49)
        canvas.fill_rect(px, p_y0, px + 1, p_y1, col)
        if is_major and p_x0 <= px <= p_x1:
            canvas.fill_rect(px, p_y1, px + 1, p_y1 + 5, (148, 163, 184))
            lbl = f"{int(round(gx))}"
            canvas.draw_text(px - len(lbl) * 3, p_y1 + 9, lbl, (148, 163, 184), scale=1)
        gx += step

    gy = math.ceil(by1 / step) * step
    while gy <= by2 + 1e-3:
        py = int(round(ty(gy)))
        is_major = abs((gy / label_every) - round(gy / label_every)) < 1e-3
        col = (38, 56, 74) if is_major else (24, 37, 49)
        canvas.fill_rect(p_x0, py, p_x1, py + 1, col)
        if is_major and p_y0 <= py <= p_y1:
            canvas.fill_rect(p_x0 - 5, py, p_x0, py + 1, (148, 163, 184))
            lbl = f"{int(round(gy))}"
            canvas.draw_text(max(4, p_x0 - 9 - len(lbl) * 6), py - 3, lbl, (148, 163, 184), scale=1)
        gy += step

    canvas.draw_text(margin_l + plot_w // 2 - 42, total_h - 16, "X (MIL)", (148, 163, 184), scale=1)
    canvas.draw_text(6, header_h + 6, "Y(MIL)", (148, 163, 184), scale=1)

    # 2. Board outline
    if len(pcb.board_outline) >= 3:
        ol_px = [(tx(px), ty(py)) for px, py in pcb.board_outline]
        canvas.draw_polygon_outline(ol_px, (52, 211, 153), radius=1.2, alpha=0.85)

    # 3. Inner power-plane split boundaries (magenta dashed)
    for sx1, sy1, sx2, sy2, _pnet, _plid in power_split_edges:
        canvas.draw_dashed_line(
            tx(sx1), ty(sy1), tx(sx2), ty(sy2), (192, 132, 252), dash_px=10.0, gap_px=6.0, radius=1.0, alpha=0.8
        )

    # 4. Keepout regions inside bbox
    for reg in pcb.regions:
        if layer_id is not None and reg.layer_id not in {layer_id, 12}:
            continue
        rx1, ry1, rx2, ry2 = reg.bbox
        if rx2 < bx1 or rx1 > bx2 or ry2 < by1 or ry1 > by2:
            continue
        if len(reg.polygon) >= 3:
            canvas.draw_polygon_outline(
                [(tx(px), ty(py)) for px, py in reg.polygon], (245, 158, 11), radius=0.9, dashed=True, alpha=0.85
            )
        else:
            canvas.stroke_rect(int(tx(rx1)), int(ty(ry2)), int(tx(rx2)), int(ty(ry1)), (245, 158, 11), width=1)

    target_set_u = {n.upper() for n in target_nets}
    net_color: dict[str, tuple[int, int, int]] = {}
    for idx, n in enumerate(target_nets):
        net_color[n.upper()] = BUNDLE_PALETTE[idx % len(BUNDLE_PALETTE)]

    # 5. Foreign existing copper tracks, pads, vias (muted context layer)
    for tr in pcb.tracks:
        if layer_id is not None and tr.layer_id != layer_id:
            continue
        if (tr.net or "").upper() in target_set_u:
            continue
        if max(tr.x1, tr.x2) < bx1 or min(tr.x1, tr.x2) > bx2 or max(tr.y1, tr.y2) < by1 or min(tr.y1, tr.y2) > by2:
            continue
        rad = max(0.6, min(3.5, 0.5 * tr.width * scale))
        canvas.draw_line(tx(tr.x1), ty(tr.y1), tx(tr.x2), ty(tr.y2), (51, 65, 85), radius=rad, alpha=0.85)

    from .pcb_metrics import component_body_bbox, component_silk_bbox

    for comp in pcb.components.values():
        bd = component_body_bbox(comp)
        sk = component_silk_bbox(comp)
        ux1, uy1, ux2, uy2 = min(bd[0], sk[0]), min(bd[1], sk[1]), max(bd[2], sk[2]), max(bd[3], sk[3])
        if ux2 < bx1 or ux1 > bx2 or uy2 < by1 or uy1 > by2:
            continue
        b_col = (120, 88, 32) if comp.layer_id == 1 else (36, 98, 130)
        canvas.fill_rect(
            int(round(tx(bd[0]))),
            int(round(ty(bd[3]))),
            int(round(tx(bd[2]))),
            int(round(ty(bd[1]))),
            b_col,
            alpha=0.22,
        )
        canvas.stroke_rect(
            int(round(tx(sk[0]))),
            int(round(ty(sk[3]))),
            int(round(tx(sk[2]))),
            int(round(ty(sk[1]))),
            (180, 195, 210),
            width=1,
            alpha=0.62,
        )
        for p in comp.pads:
            if p.x < bx1 - 30 or p.x > bx2 + 30 or p.y < by1 - 30 or p.y > by2 + 30:
                continue
            if (p.net or "").upper() in target_set_u:
                continue
            if layer_id is not None and p.layer_id not in {layer_id, 12}:
                continue
            pw = max(2, int(round(p.width * scale)))
            ph = max(2, int(round(p.height * scale)))
            px, py = int(round(tx(p.x))), int(round(ty(p.y)))
            canvas.fill_rect(px - pw // 2, py - ph // 2, px + (pw + 1) // 2, py + (ph + 1) // 2, (71, 85, 105), alpha=0.8)

    for v in (*pcb.vias, *pcb.footprint_vias):
        if v.x < bx1 - 20 or v.x > bx2 + 20 or v.y < by1 - 20 or v.y > by2 + 20:
            continue
        if (v.net or "").upper() in target_set_u:
            continue
        vr = max(1.5, 0.5 * v.via_d * scale)
        hr = max(0.8, 0.5 * v.hole_d * scale)
        vx, vy = tx(v.x), ty(v.y)
        canvas.fill_circle(vx, vy, vr, (146, 64, 14), alpha=0.85)
        canvas.fill_circle(vx, vy, hr, (16, 26, 35))

    # 6. Native 11.8 mil Slot Regions / footprint_holes / cutouts (vivid warning red + 11.8 mil halo)
    for hole in slot_holes:
        hx1, hy1, hx2, hy2 = hole.bbox
        if hx2 < bx1 - 20 or hx1 > bx2 + 20 or hy2 < by1 - 20 or hy1 > by2 + 20:
            continue
        if hole.circle is not None:
            cx, cy, r = hole.circle
            canvas.fill_circle(tx(cx), ty(cy), max(2.0, r * scale), (127, 29, 29), alpha=0.75)
            canvas.stroke_circle(tx(cx), ty(cy), max(2.0, r * scale), (239, 68, 68), thickness=1.8)
            canvas.stroke_circle(
                tx(cx), ty(cy), max(3.0, (r + NATIVE_SLOT_CLEARANCE_MIL) * scale), (248, 113, 113), thickness=1.0, alpha=0.85
            )
        elif len(hole.polygon) >= 3:
            pts_px = [(tx(px), ty(py)) for px, py in hole.polygon]
            canvas.draw_polygon_outline(pts_px, (239, 68, 68), radius=1.5)
            # 11.8 mil dashed bbox halo
            canvas.stroke_rect(
                int(round(tx(hx1 - NATIVE_SLOT_CLEARANCE_MIL))),
                int(round(ty(hy2 + NATIVE_SLOT_CLEARANCE_MIL))),
                int(round(tx(hx2 + NATIVE_SLOT_CLEARANCE_MIL))),
                int(round(ty(hy1 - NATIVE_SLOT_CLEARANCE_MIL))),
                (248, 113, 113),
                width=1,
                alpha=0.8,
            )
        else:
            canvas.fill_rect(
                int(round(tx(hx1))), int(round(ty(hy2))), int(round(tx(hx2))), int(round(ty(hy1))), (127, 29, 29), alpha=0.75
            )
            canvas.stroke_rect(
                int(round(tx(hx1 - NATIVE_SLOT_CLEARANCE_MIL))),
                int(round(ty(hy2 + NATIVE_SLOT_CLEARANCE_MIL))),
                int(round(tx(hx2 + NATIVE_SLOT_CLEARANCE_MIL))),
                int(round(ty(hy1 - NATIVE_SLOT_CLEARANCE_MIL))),
                (239, 68, 68),
                width=1,
            )

    # 7. Target nets: existing copper tracks + ratlines + highlighted pads + REF.PIN labels
    for tr in pcb.tracks:
        nu = (tr.net or "").upper()
        if nu not in target_set_u:
            continue
        if layer_id is not None and tr.layer_id != layer_id:
            continue
        col = net_color[nu]
        rad = max(1.2, min(4.5, 0.5 * tr.width * scale))
        canvas.draw_line(tx(tr.x1), ty(tr.y1), tx(tr.x2), ty(tr.y2), col, radius=rad, alpha=0.95)

    # Collect target pads per net for ratlines & labels
    pads_by_target: dict[str, list[tuple[str, float, float, float, float, str]]] = {}
    for des, comp in pcb.components.items():
        for p in comp.pads:
            nu = (p.net or "").upper()
            if nu in target_set_u:
                pads_by_target.setdefault(nu, []).append((f"{des}.{p.num}", p.x, p.y, p.width, p.height, p.pad_shape))

    for nu, plist in pads_by_target.items():
        col = net_color[nu]
        if len(plist) >= 2:
            # Draw clean dashed ratline chain (nearest-neighbor order)
            rem = list(plist)
            cur = rem.pop(0)
            while rem:
                nxt_i = min(range(len(rem)), key=lambda i: math.hypot(rem[i][1] - cur[1], rem[i][2] - cur[2]))
                nxt = rem.pop(nxt_i)
                canvas.draw_dashed_line(
                    tx(cur[1]), ty(cur[2]), tx(nxt[1]), ty(nxt[2]), col, dash_px=6.0, gap_px=5.0, radius=0.8, alpha=0.65
                )
                cur = nxt

    placed_label_boxes: list[tuple[int, int, int, int]] = []
    for n in target_nets:
        nu = n.upper()
        col = net_color[nu]
        for ref_pin, px_m, py_m, pw_m, ph_m, pshape in pads_by_target.get(nu, ()):
            px, py = tx(px_m), ty(py_m)
            if pshape in {"CIRCLE", "ELLIPSE"} and abs(pw_m - ph_m) <= 0.1:
                pr = max(3.0, 0.5 * pw_m * scale)
                canvas.fill_circle(px, py, pr, col, alpha=0.95)
                canvas.stroke_circle(px, py, pr + 1.5, (255, 255, 255), thickness=1.0)
            else:
                w_px = max(5, int(round(pw_m * scale)))
                h_px = max(5, int(round(ph_m * scale)))
                ix, iy = int(round(px)), int(round(py))
                canvas.fill_rect(ix - w_px // 2, iy - h_px // 2, ix + (w_px + 1) // 2, iy + (h_px + 1) // 2, col)
                canvas.stroke_rect(ix - w_px // 2 - 1, iy - h_px // 2 - 1, ix + (w_px + 1) // 2, iy + (h_px + 1) // 2, (255, 255, 255), width=1)
            # Non-overlapping crisp pin label
            lw = len(ref_pin) * 6 + 6
            lh = 11
            lx, ly = int(round(px)) + 7, int(round(py)) - 5
            for dx_try, dy_try in ((7, -5), (-lw - 7, -5), (7, 8), (7, -17), (-lw - 7, 8), (-lw - 7, -17)):
                cx0 = max(p_x0 + 2, min(p_x1 - lw - 2, int(round(px)) + dx_try))
                cy0 = max(p_y0 + 2, min(p_y1 - lh - 2, int(round(py)) + dy_try))
                cand = (cx0, cy0, cx0 + lw, cy0 + lh)
                if not any(
                    not (cand[2] < ob[0] or cand[0] > ob[2] or cand[3] < ob[1] or cand[1] > ob[3])
                    for ob in placed_label_boxes
                ):
                    lx, ly = cx0, cy0
                    placed_label_boxes.append(cand)
                    break
            canvas.draw_text(lx, ly, ref_pin, (248, 250, 252), scale=1, bg=(10, 17, 24), bg_alpha=0.88)

    # Highlight target vias
    for v in pcb.vias:
        nu = (v.net or "").upper()
        if nu not in target_set_u:
            continue
        col = net_color[nu]
        vr = max(2.2, 0.5 * v.via_d * scale)
        hr = max(1.0, 0.5 * v.hole_d * scale)
        canvas.fill_circle(tx(v.x), ty(v.y), vr, col)
        canvas.fill_circle(tx(v.x), ty(v.y), hr, (13, 21, 28))

    # Plot frame outline
    canvas.stroke_rect(p_x0, p_y0, p_x1, p_y1, (71, 85, 105), width=1)

    # 8. Header & Color Legend Bar
    canvas.fill_rect(0, 0, total_w, header_h - 2, (11, 18, 25))
    canvas.fill_rect(0, header_h - 2, total_w, header_h - 1, (51, 65, 85))
    lyr_str = f"L{layer_id}" if layer_id is not None else "ALL-LAYERS"
    title = (
        f"BUNDLE INSPECT | {pcb.title} | {lyr_str} | "
        f"BBOX=[{int(round(bx1))},{int(round(by1))},{int(round(bx2))},{int(round(by2))}] MIL | "
        f"GRID={int(round(step))}MIL | CROSSINGS={crossing_count}"
    )
    canvas.draw_text(16, 12, title, (248, 250, 252), scale=1)
    # Net color legend swatches (up to 2 rows)
    lx_cur, ly_cur = 16, 34
    for n in target_nets[:20]:
        col = net_color[n.upper()]
        lbl = n[:20]
        chip_w = 14 + len(lbl) * 6 + 12
        if lx_cur + chip_w > total_w - 16:
            lx_cur = 16
            ly_cur += 16
            if ly_cur > header_h - 14:
                break
        canvas.fill_rect(lx_cur, ly_cur, lx_cur + 10, ly_cur + 8, col)
        canvas.draw_text(lx_cur + 14, ly_cur + 1, lbl, (226, 232, 240), scale=1)
        lx_cur += chip_w

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(canvas.to_png_bytes())
    return (total_w, total_h)
