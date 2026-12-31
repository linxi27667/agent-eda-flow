"""0-Token deterministic schematic subcircuit layout ruler (`sch_ruler.py`).

Executes explicit Agent hardware intent (parts, nets, sheet partitioning, Bento
blocks, and transparent subcircuit primitives) using two-pass exact `--geometry`
pin queries from `manual_design.draw_schematic`, emitting a standard editable
`draw-sch` JSON design with:
  - 100% grid-10 alignment on wire endpoints, flags, ports, and pin tips;
  - zero micro-stub wires (every segment >= 10 sheet units);
  - explicit T-junction segment splitting and obstacle-aware Manhattan routing;
  - native `POWER`/`GND` flags (never OPCs on ground or supply rails);
  - Fail-Fast validation (unknown refs, net mismatches, generic passive
    placeholders, sheet/Bento/title-block overflow).

Charter compliance (`docs/PLUGIN_AND_BASE_CHARTER.md`):
  - No black-box part selection, no pin invention, no net renaming, no PCB
    auto-placement or auto-routing.
"""

from __future__ import annotations

import copy
import heapq
import json
import math
import re
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .manual_design import draw_schematic
from .sch_engine import est_text_bbox, measure_text_width, rect_overlap, seg_crosses_rect

SCHEMA = "agent-eda-flow/sch-compose/v1"

PAPER_DIMS: dict[str, tuple[int, int]] = {
    "A4": (1170, 825),
    "A3": (1680, 1170),
    "A2": (2360, 1656),
    "A1": (3350, 2360),
}

TITLE_BLOCK_KEEPOUTS: dict[str, tuple[int, int, int, int]] = {
    "A4": (460, 0, 1170, 193),
    "A3": (970, 0, 1680, 193),
    "A2": (1650, 0, 2360, 193),
    "A1": (2640, 0, 3350, 193),
}

_NC_RE = re.compile(r"^(?:D?NC\d*|N/C)$", re.I)
_PASSIVE_DISCRETE_RE = re.compile(r"^(?:R|C|L|FB|D|LED|F)\d+", re.I)
_DISCRETE_2PIN_RE = re.compile(r"^(?:TVS|ESD|LED|KEY|SW|FB|F|D|R|C|L)\d+", re.I)
_GENERIC_PLACEHOLDERS = frozenset(
    {"", "RES", "CAP", "IND", "DIODE", "RESISTOR", "CAPACITOR", "INDUCTOR"}
)
_DEFAULT_GND_RE = re.compile(
    r"^(?:[A-Z0-9_]*GND[A-Z0-9_]*|VSS[A-Z0-9_]*|DGND|AGND|PGND|CGND|SGND|EARTH|PE)$",
    re.I,
)
_DEFAULT_PWR_RE = re.compile(
    r"^(?:VCC|VDD|VBUS|USB_VBUS|VBAT|VSYS|AVDD|DVDD|PVDD|IOVDD|"
    r"3V3(?:_[A-Z0-9_]+)?|5V0?(?:_[A-Z0-9_]+)?|1V8(?:_[A-Z0-9_]+)?|"
    r"1V2(?:_[A-Z0-9_]+)?|2V8(?:_[A-Z0-9_]+)?|12V(?:_[A-Z0-9_]+)?|"
    r"24V(?:_[A-Z0-9_]+)?|PWR\d+(?:_[A-Z0-9_]+)?)$",
    re.I,
)


def _is_nc(net: str | None) -> bool:
    return not net or bool(_NC_RE.fullmatch(str(net).strip()))


def _clean_num(v: float) -> int | float:
    r = round(float(v), 3)
    if abs(r - round(r)) < 1e-4:
        return int(round(r))
    return r


def _snap(v: float, grid: int = 10) -> int:
    return int(round(float(v) / grid) * grid)


def _ceil_grid(v: float, grid: int = 10) -> int:
    return int(math.ceil(float(v) / grid - 1e-9) * grid)


def _floor_grid(v: float, grid: int = 10) -> int:
    return int(math.floor(float(v) / grid + 1e-9) * grid)


def _is_on_grid(v: float, grid: int = 10) -> bool:
    return abs(float(v) - _snap(v, grid)) < 1e-4


def _escape_to_grid(
    pt: tuple[int | float, int | float],
    out_dir: tuple[int, int] | None,
    grid: int = 10,
) -> list[tuple[int | float, int | float]]:
    """Minimal orthogonal escape from an off-grid pin tip to an exact `grid` vertex (no micro-stubs)."""
    x, y = _clean_num(pt[0]), _clean_num(pt[1])
    if _is_on_grid(x, grid) and _is_on_grid(y, grid):
        return [(int(round(x)), int(round(y)))]
    dx, dy = out_dir if (out_dir and (out_dir[0] != 0 or out_dir[1] != 0)) else (1, 0)
    if dx != 0:
        gx = _ceil_grid(x + 5.0, grid) if dx > 0 else _floor_grid(x - 5.0, grid)
        if abs(gx - x) < 5.0:
            gx += dx * grid
        if _is_on_grid(y, grid):
            return [(x, y), (gx, int(round(y)))]
        gy_up = _ceil_grid(y, grid)
        gy_dn = _floor_grid(y, grid)
        gy = gy_up if abs(gy_up - y) >= 4.5 else (gy_dn if abs(gy_dn - y) >= 4.5 else _ceil_grid(y + 5.0, grid))
        return [(x, y), (gx, y), (gx, gy)]
    gy = _ceil_grid(y + 5.0, grid) if dy > 0 else _floor_grid(y - 5.0, grid)
    if abs(gy - y) < 5.0:
        gy += dy * grid
    if _is_on_grid(x, grid):
        return [(x, y), (int(round(x)), gy)]
    gx_r = _ceil_grid(x, grid)
    gx_l = _floor_grid(x, grid)
    gx = gx_r if abs(gx_r - x) >= 4.5 else (gx_l if abs(gx_l - x) >= 4.5 else _ceil_grid(x + 5.0, grid))
    return [(x, y), (x, gy), (gx, gy)]


def rot_xy(x: float, y: float, rot: int) -> tuple[float, float]:
    """Counter-clockwise rotation by 0/90/180/270 deg matching EasyEDA +Y up."""
    r = int(rot) % 360
    if r == 0:
        return (x, y)
    if r == 90:
        return (-y, x)
    if r == 180:
        return (-x, -y)
    if r == 270:
        return (y, -x)
    raise ValueError(f"Rotation must be a multiple of 90 deg, got {rot}")


def _cardinal_dir(dx: float, dy: float) -> tuple[int, int]:
    if abs(dx) >= abs(dy):
        return (1 if dx >= 0 else -1, 0)
    return (0, 1 if dy >= 0 else -1)


@dataclass
class PinGeom:
    num: str
    name: str
    net: str
    lx: float
    ly: float
    rotation: float
    length: float
    ox: int
    oy: int


@dataclass
class PartGeom:
    ref: str
    part: dict[str, Any]
    bbox: tuple[float, float, float, float]
    pins: dict[str, PinGeom]
    pin_order: list[str]

    def pin_world(self, pin_num: str, cx: float, cy: float, rot: int = 0) -> tuple[int | float, int | float]:
        p = self.pins.get(str(pin_num))
        if p is None:
            raise ValueError(f"Unknown pin {self.ref}.{pin_num}; valid pins: {self.pin_order}")
        rx, ry = rot_xy(p.lx, p.ly, rot)
        return (_clean_num(cx + rx), _clean_num(cy + ry))

    def pin_outward(self, pin_num: str, rot: int = 0) -> tuple[int, int]:
        p = self.pins.get(str(pin_num))
        if p is None:
            raise ValueError(f"Unknown pin {self.ref}.{pin_num}; valid pins: {self.pin_order}")
        rx, ry = rot_xy(p.ox, p.oy, rot)
        return _cardinal_dir(rx, ry)

    def body_world(self, cx: float, cy: float, rot: int = 0) -> tuple[float, float, float, float]:
        x1, y1, x2, y2 = self.bbox
        corners = [rot_xy(x1, y1, rot), rot_xy(x2, y1, rot), rot_xy(x2, y2, rot), rot_xy(x1, y2, rot)]
        xs = [cx + c[0] for c in corners]
        ys = [cy + c[1] for c in corners]
        return (round(min(xs), 3), round(min(ys), 3), round(max(xs), 3), round(max(ys), 3))

    def two_pin_vertical(self, rot: int = 0) -> bool | None:
        if len(self.pins) != 2:
            return None
        p0, p1 = self.pins[self.pin_order[0]], self.pins[self.pin_order[1]]
        a = rot_xy(p0.lx, p0.ly, rot)
        b = rot_xy(p1.lx, p1.ly, rot)
        if abs(a[1] - b[1]) <= abs(a[0] - b[0]):
            return False
        # 2-pin headers/terminals have horizontal pin exits even when stacked vertically;
        # only true top/bottom-exit vertical passives keep side space clear for beside labels.
        for pn in self.pin_order:
            ox, oy = self.pin_outward(pn, rot)
            if abs(ox) > abs(oy):
                return False
        return True

    def label_bboxes(self, cx: float, cy: float, rot: int = 0) -> list[tuple[float, float, float, float]]:
        """Predict EasyEDA `attrRows` bounding boxes for Designator and Name/Value."""
        bx1, by1, bx2, by2 = self.body_world(cx, cy, rot)
        two_pin = len(self.pins) <= 2
        if not two_pin and self.pin_order:
            pin_ys = [float(self.pin_world(pn, cx, cy, rot)[1]) for pn in self.pin_order]
            by2 = max(by2, max(pin_ys) + 10.0)
            by1 = min(by1, min(pin_ys) - 10.0)
        vert = self.two_pin_vertical(rot)
        tall = ((by2 - by1) > (bx2 - bx1) + 10.0) if vert is None else bool(vert)
        if tall and two_pin:
            my = 0.5 * (by1 + by2)
            des_xy = (bx2 + 8.0, my + 10.0)
            name_xy = (bx2 + 8.0, my - 10.0)
        else:
            has_bot = (not two_pin) and any(self.pin_outward(pn, rot)[1] < 0 for pn in self.pin_order)
            has_top = (not two_pin) and any(self.pin_outward(pn, rot)[1] > 0 for pn in self.pin_order)
            if has_bot and not has_top:
                des_xy = (bx1, by2 + 18.0)
                name_xy = (bx1, by2 + 6.0)
            else:
                des_xy = (bx1, by2 + 8.0)
                name_xy = (bx1, by1 - 12.0)

        if self.part.get("ic"):
            val_s = str(self.part.get("value") or "").strip()
            ic_s = str(self.part.get("ic") or "").strip()
            # In EasyEDA SYS_LIB, R/C/L passives display their short electrical value (e.g. 10kΩ, 100nF, 8.2uH),
            # whereas ICs, LEDs, diodes, fuses, connectors, and switches display their SYS_LIB device Name (`ic`).
            if re.match(r"^(?:R|C|L)\d+", self.ref, re.I) and val_s:
                disp_text = val_s
            else:
                disp_text = ic_s if len(ic_s) >= len(val_s) else val_s
                if not disp_text:
                    disp_text = self.ref
        else:
            sym = self.part.get("symbol")
            sym_name = sym if isinstance(sym, str) else (sym.get("name", self.ref) if isinstance(sym, dict) else self.ref)
            disp_text = str(self.part.get("value") or sym_name) if self.part.get("displayValue") else str(sym_name)
        out: list[tuple[float, float, float, float]] = []
        for pos, txt in ((des_xy, self.ref), (name_xy, disp_text)):
            bb = est_text_bbox(pos[0], pos[1], txt, 8.5, 0.0, "LEFT_BOTTOM")
            if bb:
                out.append(bb)
        return out

    def sch_engine_bbox(self, cx: float, cy: float, rot: int = 0) -> tuple[float, float, float, float]:
        """Exact pin-and-margin bbox matching `sch_engine.parse_schematics_from_docs` (`G_SCH7/8/9/10`)."""
        bx1, by1, bx2, by2 = self.body_world(cx, cy, rot)
        xs = [cx - 15.0, cx + 15.0, bx1, bx2]
        ys = [cy - 15.0, cy + 15.0, by1, by2]
        for pnum in self.pin_order:
            wx, wy = self.pin_world(pnum, cx, cy, rot)
            xs.append(float(wx))
            ys.append(float(wy))
        return (round(min(xs), 2), round(min(ys), 2), round(max(xs), 2), round(max(ys), 2))

    def visual_bbox(self, cx: float, cy: float, rot: int = 0) -> tuple[float, float, float, float]:
        bx1, by1, bx2, by2 = self.sch_engine_bbox(cx, cy, rot)
        xs = [bx1, bx2]
        ys = [by1, by2]
        for lb in self.label_bboxes(cx, cy, rot):
            xs.extend([lb[0], lb[2]])
            ys.extend([lb[1], lb[3]])
        return (round(min(xs), 2), round(min(ys), 2), round(max(xs), 2), round(max(ys), 2))


def align_origin_for_pins(
    pg: PartGeom,
    cx: int,
    cy: int,
    rot: int,
    grid: int = 10,
) -> tuple[int, int]:
    """Shift component origin by majority pin-tip grid residue so pin tips land on exact `grid` multiples."""
    if not pg.pins:
        return (_snap(cx, grid), _snap(cy, grid))
    x_counts: dict[float, int] = defaultdict(int)
    y_counts: dict[float, int] = defaultdict(int)
    for p in pg.pins.values():
        if _is_nc(p.net) and len(pg.pins) > 2:
            continue
        rx, ry = rot_xy(p.lx, p.ly, rot)
        x_counts[round(rx % grid, 3)] += 1
        y_counts[round(ry % grid, 3)] += 1
    if not x_counts:
        for p in pg.pins.values():
            rx, ry = rot_xy(p.lx, p.ly, rot)
            x_counts[round(rx % grid, 3)] += 1
            y_counts[round(ry % grid, 3)] += 1
    ox = _snap(cx, grid)
    oy = _snap(cy, grid)
    # Pick exact-integer majority residue (preferring 0 on tie to keep origins clean)
    xm = max(x_counts.items(), key=lambda kv: (kv[1], kv[0] == 0.0))[0]
    if abs(xm) > 1e-4:
        shift = (grid - xm) % grid
        if abs(shift - round(shift)) < 1e-4:
            ox += int(round(shift))
    ym = max(y_counts.items(), key=lambda kv: (kv[1], kv[0] == 0.0))[0]
    if abs(ym) > 1e-4:
        shift = (grid - ym) % grid
        if abs(shift - round(shift)) < 1e-4:
            oy += int(round(shift))
    return (ox, oy)


def orient_2pin(
    pg: PartGeom,
    axis: str,
    a_net: str,
    b_net: str,
) -> tuple[int, str, str]:
    """Find exact 0/90/180/270 rotation for a 2-pin part so:
      - axis=='H': left pin carries `a_net`, right pin carries `b_net`
      - axis=='V': top pin carries `a_net`, bottom pin carries `b_net`
    Returns `(rot, pin_a, pin_b)`. Fails fast if impossible.
    """
    if len(pg.pins) != 2:
        raise ValueError(f"orient_2pin requires a 2-pin part, but {pg.ref} has {len(pg.pins)} pins")
    ax = axis.upper()
    if ax not in {"H", "V"}:
        raise ValueError(f"orient_2pin axis must be 'H' or 'V', got {axis!r}")
    pnums = list(pg.pin_order)
    for rot in (0, 90, 180, 270):
        pos = {pn: rot_xy(pg.pins[pn].lx, pg.pins[pn].ly, rot) for pn in pnums}
        if ax == "H":
            if abs(pos[pnums[0]][1] - pos[pnums[1]][1]) > 1e-3:
                continue
            left_p = min(pnums, key=lambda pn: pos[pn][0])
            right_p = max(pnums, key=lambda pn: pos[pn][0])
            if pg.pins[left_p].net == a_net and pg.pins[right_p].net == b_net:
                return (rot, left_p, right_p)
        else:
            if abs(pos[pnums[0]][0] - pos[pnums[1]][0]) > 1e-3:
                continue
            top_p = max(pnums, key=lambda pn: pos[pn][1])
            bot_p = min(pnums, key=lambda pn: pos[pn][1])
            if pg.pins[top_p].net == a_net and pg.pins[bot_p].net == b_net:
                return (rot, top_p, bot_p)
    actual = {pn: pg.pins[pn].net for pn in pnums}
    lpins = {pn: (pg.pins[pn].lx, pg.pins[pn].ly) for pn in pnums}
    raise ValueError(
        f"Cannot orient 2-pin part {pg.ref} along axis={ax} for ({a_net!r}, {b_net!r}); "
        f"actual pin nets={actual}, local pins={lpins}"
    )


def _flag_visual_bbox(net: str, x: float, y: float, kind: str) -> tuple[float, float, float, float]:
    w = measure_text_width(net, 8.5)
    hw = max(10.0, 0.5 * w + 2.0)
    if kind == "down":
        return (round(x - hw, 2), round(y - 37.0, 2), round(x + hw, 2), round(y, 2))
    return (round(x - hw, 2), round(y, 2), round(x + hw, 2), round(y + 28.0, 2))


def _flag_symbol_bbox(x: float, y: float, kind: str) -> tuple[float, float, float, float]:
    if kind == "down":
        return (x - 10.0, y - 18.0, x + 10.0, y)
    return (x - 8.0, y, x + 8.0, y + 14.0)


def _port_visual_bbox(
    net: str,
    x: float,
    y: float,
    direction: tuple[int, int],
) -> tuple[float, float, float, float]:
    w = measure_text_width(net, 8.5)
    dx, dy = direction
    if dx > 0:
        return (round(x, 2), round(y - 5.0, 2), round(x + 20.0 + w + 2.0, 2), round(y + 5.0, 2))
    if dx < 0:
        return (round(x - 20.0 - w - 2.0, 2), round(y - 5.0, 2), round(x, 2), round(y + 5.0, 2))
    if dy > 0:
        return (round(x - 6.0, 2), round(y, 2), round(x + 12.0 + w + 2.0, 2), round(y + 26.0, 2))
    return (round(x - 6.0, 2), round(y - 26.0, 2), round(x + 12.0 + w + 2.0, 2), round(y, 2))


def _port_chevron_bbox(x: float, y: float, direction: tuple[int, int]) -> tuple[float, float, float, float]:
    dx, dy = direction
    if dx > 0:
        return (x + 1.0, y - 4.5, x + 15.5, y + 4.5)
    if dx < 0:
        return (x - 15.5, y - 4.5, x - 1.0, y + 4.5)
    if dy > 0:
        return (x - 4.5, y + 1.0, x + 4.5, y + 15.5)
    return (x - 4.5, y - 15.5, x + 4.5, y - 1.0)


def _net_label_visual_bbox(
    net: str,
    start_pt: tuple[int | float, int | float],
    end_pt: tuple[int | float, int | float],
    direction: tuple[int, int],
) -> tuple[float, float, float, float]:
    """Conservative bounding box for an EasyEDA visible wire NET label (matching `eprj3.js::wireBlock`)."""
    w = measure_text_width(net, 9.2) + 4.0
    ex, ey = float(end_pt[0]), float(end_pt[1])
    dx, dy = direction
    if dx > 0:
        return (round(ex + 2.0, 2), round(ey - 4.1, 2), round(ex + 7.0 + w, 2), round(ey + 4.1, 2))
    if dx < 0:
        return (round(ex - 7.0 - w, 2), round(ey - 4.1, 2), round(ex - 2.0, 2), round(ey + 4.1, 2))
    if dy != 0:
        return (round(ex + 2.0, 2), round(ey - 4.1, 2), round(ex + 7.0 + w, 2), round(ey + 4.1, 2))
    mx = 0.5 * (float(start_pt[0]) + ex)
    return (round(mx, 2), round(ey - 4.1, 2), round(mx + w + 4.0, 2), round(ey + 4.1, 2))


@dataclass
class BlockDraft:
    block_idx: int
    sheet: int
    title: str
    desc: str = ""
    places: dict[str, tuple[int, int, int]] = field(default_factory=dict)
    part_refs: list[str] = field(default_factory=list)
    wires: list[tuple[str, list[tuple[int | float, int | float]]]] = field(default_factory=list)
    flags: list[tuple[str, int | float, int | float, str]] = field(default_factory=list)
    ports: list[tuple[str, int | float, int | float, str, tuple[int, int]]] = field(default_factory=list)
    labeled_stubs: list[
        tuple[str, tuple[int | float, int | float], tuple[int | float, int | float], tuple[int, int]]
    ] = field(default_factory=list)
    dual_side_parts: set[str] = field(default_factory=set)
    wired_pins: set[tuple[str, str]] = field(default_factory=set)

    def add_part(self, ref: str, x: int, y: int, rot: int) -> None:
        if ref in self.places:
            raise ValueError(f"Duplicate placement of part {ref!r} inside block '{self.title}'")
        self.places[ref] = (x, y, int(rot) % 360)
        self.part_refs.append(ref)

    def add_wire(self, net: str, pts: list[tuple[int | float, int | float]]) -> None:
        clean: list[tuple[int | float, int | float]] = []
        for px, py in pts:
            pt = (_clean_num(px), _clean_num(py))
            if not clean or abs(clean[-1][0] - pt[0]) > 1e-4 or abs(clean[-1][1] - pt[1]) > 1e-4:
                clean.append(pt)
        if len(clean) < 2:
            return
        # Collapse redundant collinear middle points on straight runs
        simp: list[tuple[int | float, int | float]] = [clean[0]]
        for p in clean[1:]:
            if len(simp) >= 2:
                a, b = simp[-2], simp[-1]
                if (abs(a[0] - b[0]) < 1e-4 and abs(b[0] - p[0]) < 1e-4) or (
                    abs(a[1] - b[1]) < 1e-4 and abs(b[1] - p[1]) < 1e-4
                ):
                    if (b[0] - a[0]) * (p[0] - b[0]) >= 0 and (b[1] - a[1]) * (p[1] - b[1]) >= 0:
                        simp[-1] = p
                        continue
            simp.append(p)
        for a, b in zip(simp, simp[1:], strict=False):
            if abs(a[0] - b[0]) > 1e-4 and abs(a[1] - b[1]) > 1e-4:
                raise ValueError(f"Non-orthogonal wire segment on net {net!r}: {a} -> {b}")
        self.wires.append((net, simp))

    def add_flag(self, net: str, x: int | float, y: int | float, kind: str) -> None:
        cx, cy = _clean_num(x), _clean_num(y)
        for en, ex, ey, ek in self.flags:
            if en == net and abs(ex - cx) < 1e-3 and abs(ey - cy) < 1e-3 and ek == kind:
                return
        self.flags.append((net, cx, cy, kind))

    def add_port(
        self,
        net: str,
        x: int | float,
        y: int | float,
        kind: str,
        direction: tuple[int, int],
    ) -> None:
        cx, cy = _clean_num(x), _clean_num(y)
        for en, ex, ey, _ek, _ed in self.ports:
            if en == net and abs(ex - cx) < 1e-3 and abs(ey - cy) < 1e-3:
                return
        self.ports.append((net, cx, cy, kind, direction))

    def add_labeled_stub(
        self,
        net: str,
        start_pt: tuple[int | float, int | float],
        end_pt: tuple[int | float, int | float],
        direction: tuple[int, int],
    ) -> None:
        sp = (_clean_num(start_pt[0]), _clean_num(start_pt[1]))
        ep = (_clean_num(end_pt[0]), _clean_num(end_pt[1]))
        for en, esp, eep, _ed in self.labeled_stubs:
            if (
                en == net
                and abs(esp[0] - sp[0]) < 1e-3
                and abs(esp[1] - sp[1]) < 1e-3
                and abs(eep[0] - ep[0]) < 1e-3
                and abs(eep[1] - ep[1]) < 1e-3
            ):
                return
        self.labeled_stubs.append((net, sp, ep, direction))

    def merge_from(self, other: BlockDraft, dx: int = 0, dy: int = 0) -> None:
        for ref in other.part_refs:
            x, y, rot = other.places[ref]
            self.add_part(ref, x + dx, y + dy, rot)
        for net, pts in other.wires:
            self.add_wire(net, [(p[0] + dx, p[1] + dy) for p in pts])
        for net, x, y, kind in other.flags:
            self.add_flag(net, x + dx, y + dy, kind)
        for net, x, y, kind, direction in other.ports:
            self.add_port(net, x + dx, y + dy, kind, direction)
        for net, sp, ep, direction in other.labeled_stubs:
            self.add_labeled_stub(net, (sp[0] + dx, sp[1] + dy), (ep[0] + dx, ep[1] + dy), direction)
        self.dual_side_parts |= other.dual_side_parts
        self.wired_pins |= other.wired_pins

    def translate(self, dx: int, dy: int) -> None:
        if dx == 0 and dy == 0:
            return
        self.places = {ref: (x + dx, y + dy, rot) for ref, (x, y, rot) in self.places.items()}
        self.wires = [(net, [(_clean_num(p[0] + dx), _clean_num(p[1] + dy)) for p in pts]) for net, pts in self.wires]
        self.flags = [(net, _clean_num(x + dx), _clean_num(y + dy), kind) for net, x, y, kind in self.flags]
        self.ports = [
            (net, _clean_num(x + dx), _clean_num(y + dy), kind, direction)
            for net, x, y, kind, direction in self.ports
        ]
        self.labeled_stubs = [
            (net, (_clean_num(sp[0] + dx), _clean_num(sp[1] + dy)), (_clean_num(ep[0] + dx), _clean_num(ep[1] + dy)), direction)
            for net, sp, ep, direction in self.labeled_stubs
        ]

    def visual_bbox(self, geoms: dict[str, PartGeom]) -> tuple[float, float, float, float]:
        xs: list[float] = []
        ys: list[float] = []
        for ref, (x, y, rot) in self.places.items():
            vb = geoms[ref].visual_bbox(x, y, rot)
            xs.extend([vb[0], vb[2]])
            ys.extend([vb[1], vb[3]])
        for _net, pts in self.wires:
            for px, py in pts:
                xs.append(float(px))
                ys.append(float(py))
        for net, x, y, kind in self.flags:
            fb = _flag_visual_bbox(net, x, y, kind)
            xs.extend([fb[0], fb[2]])
            ys.extend([fb[1], fb[3]])
        for net, x, y, _kind, direction in self.ports:
            pb = _port_visual_bbox(net, x, y, direction)
            xs.extend([pb[0], pb[2]])
            ys.extend([pb[1], pb[3]])
        for net, sp, ep, direction in self.labeled_stubs:
            lb = _net_label_visual_bbox(net, sp, ep, direction)
            xs.extend([lb[0], lb[2]])
            ys.extend([lb[1], lb[3]])
        if not xs:
            return (0.0, 0.0, 0.0, 0.0)
        return (round(min(xs), 2), round(min(ys), 2), round(max(xs), 2), round(max(ys), 2))


@dataclass
class ComposeContext:
    geoms: dict[str, PartGeom]
    gnd_rails: set[str]
    power_rails: set[str]
    net_sheets: dict[str, set[int]]
    net_blocks: dict[str, set[int]]
    grid: int = 10
    cross_module_net_labels: bool = True
    explicit_opc_nets: set[str] = field(default_factory=set)
    dual_side_net_labels: bool = True

    def is_gnd(self, net: str) -> bool:
        return net in self.gnd_rails

    def is_power(self, net: str) -> bool:
        return net in self.power_rails

    def is_rail(self, net: str) -> bool:
        return net in self.gnd_rails or net in self.power_rails

    def rail_flag_kind(self, net: str) -> str:
        return "down" if net in self.gnd_rails else "up"

    def is_cross_sheet(self, net: str) -> bool:
        return len(self.net_sheets.get(net, set())) >= 2

    def is_cross_module_same_sheet(self, net: str) -> bool:
        return len(self.net_sheets.get(net, set())) == 1 and len(self.net_blocks.get(net, set())) >= 2

    def needs_port(self, net: str) -> bool:
        if _is_nc(net) or self.is_rail(net):
            return False
        if self.is_cross_sheet(net):
            return True
        if self.is_cross_module_same_sheet(net):
            return (not self.cross_module_net_labels) or (net in self.explicit_opc_nets)
        return False

    def needs_net_label(self, net: str) -> bool:
        if _is_nc(net) or self.is_rail(net):
            return False
        return (
            self.cross_module_net_labels
            and self.is_cross_module_same_sheet(net)
            and (net not in self.explicit_opc_nets)
        )

    def needs_terminal(self, net: str) -> bool:
        return self.needs_port(net) or self.needs_net_label(net)


# ---------------------------------------------------------------------------
# Obstacle-aware orthogonal grid-10 router & safe terminal placement
# ---------------------------------------------------------------------------


def _wire_segments(draft: BlockDraft) -> list[tuple[str, float, float, float, float]]:
    segs: list[tuple[str, float, float, float, float]] = []
    for net, pts in draft.wires:
        for a, b in zip(pts, pts[1:], strict=False):
            segs.append((net, float(a[0]), float(a[1]), float(b[0]), float(b[1])))
    return segs


def _point_on_seg(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> bool:
    if abs(x1 - x2) < 1e-4:
        return abs(px - x1) < 1e-4 and (min(y1, y2) - 1e-4 <= py <= max(y1, y2) + 1e-4)
    if abs(y1 - y2) < 1e-4:
        return abs(py - y1) < 1e-4 and (min(x1, x2) - 1e-4 <= px <= max(x1, x2) + 1e-4)
    return False


def _segs_properly_cross(
    ax1: float, ay1: float, ax2: float, ay2: float,
    bx1: float, by1: float, bx2: float, by2: float,
) -> bool:
    a_h = abs(ay1 - ay2) < 1e-4
    b_h = abs(by1 - by2) < 1e-4
    if a_h == b_h:
        return False
    if a_h:
        hy, hx1, hx2 = ay1, min(ax1, ax2), max(ax1, ax2)
        vx, vy1, vy2 = bx1, min(by1, by2), max(by1, by2)
    else:
        hy, hx1, hx2 = by1, min(bx1, bx2), max(bx1, bx2)
        vx, vy1, vy2 = ax1, min(ay1, ay2), max(ay1, ay2)
    return (hx1 + 0.5 < vx < hx2 - 0.5) and (vy1 + 0.5 < hy < vy2 - 0.5)


def _segs_overlap_or_touch(
    ax1: float, ay1: float, ax2: float, ay2: float,
    bx1: float, by1: float, bx2: float, by2: float,
) -> bool:
    if _segs_properly_cross(ax1, ay1, ax2, ay2, bx1, by1, bx2, by2):
        return False  # crossing is allowed electrically (though penalized)
    a_h = abs(ay1 - ay2) < 1e-4
    b_h = abs(by1 - by2) < 1e-4
    if a_h and b_h and abs(ay1 - by1) < 1e-4:
        return min(max(ax1, ax2), max(bx1, bx2)) >= max(min(ax1, ax2), min(bx1, bx2)) - 1e-4
    if (not a_h) and (not b_h) and abs(ax1 - bx1) < 1e-4:
        return min(max(ay1, ay2), max(by1, by2)) >= max(min(ay1, ay2), min(by1, by2)) - 1e-4
    # Endpoint T-touching another net's segment is a short!
    return (
        _point_on_seg(ax1, ay1, bx1, by1, bx2, by2)
        or _point_on_seg(ax2, ay2, bx1, by1, bx2, by2)
        or _point_on_seg(bx1, by1, ax1, ay1, ax2, ay2)
        or _point_on_seg(bx2, by2, ax1, ay1, ax2, ay2)
    )


def _collect_block_obstacles(
    draft: BlockDraft,
    geoms: dict[str, PartGeom],
    net: str,
) -> tuple[
    list[tuple[float, float, float, float]],
    list[tuple[float, float, float, float]],
    list[tuple[float, float, float, float]],
    list[tuple[float, float]],
    list[tuple[float, float, float, float]],
]:
    """Return (hard_bodies, label_boxes, pin_zones, foreign_pts, foreign_wires)."""
    hard_bodies: list[tuple[float, float, float, float]] = []
    label_boxes: list[tuple[float, float, float, float]] = []
    pin_zones: list[tuple[float, float, float, float]] = []
    foreign_pts: list[tuple[float, float]] = []
    for ref, (cx, cy, rot) in draft.places.items():
        pg = geoms[ref]
        bb = pg.body_world(cx, cy, rot)
        if len(pg.pins) >= 3:
            # Block the full pin-stub + body box (shrunk by 1 unit on pin-tip faces so tips remain accessible)
            # so wires NEVER turn inward over a multi-pin IC's pin stubs (EasyEDA lint L004 = 0)!
            sbb = pg.sch_engine_bbox(cx, cy, rot)
            hard_bodies.append((sbb[0] + 1.0, sbb[1] + 1.0, sbb[2] - 1.0, sbb[3] - 1.0))
        elif len(pg.pins) == 2:
            # Exact 2-pin component core box matching `sch_engine.py` (`G_SCH11 = 0` for thin CAP/DIODE/RES!)
            p0 = pg.pin_world(pg.pin_order[0], cx, cy, rot)
            p1 = pg.pin_world(pg.pin_order[1], cx, cy, rot)
            mcx, mcy = 0.5 * (p0[0] + p1[0]), 0.5 * (p0[1] + p1[1])
            if abs(p0[1] - p1[1]) > abs(p0[0] - p1[0]) + 1.0:
                ylo, yhi = min(p0[1], p1[1]) + 3.0, max(p0[1], p1[1]) - 3.0
                if yhi > ylo + 1.0:
                    hard_bodies.append((mcx - 7.0, ylo, mcx + 7.0, yhi))
            elif abs(p0[0] - p1[0]) > 1.0:
                xlo, xhi = min(p0[0], p1[0]) + 3.0, max(p0[0], p1[0]) - 3.0
                if xhi > xlo + 1.0:
                    hard_bodies.append((xlo, mcy - 7.0, xhi, mcy + 7.0))
            if bb[2] - bb[0] > 4.0 and bb[3] - bb[1] > 4.0:
                hard_bodies.append((bb[0] + 1.0, bb[1] + 1.0, bb[2] - 1.0, bb[3] - 1.0))
        elif bb[2] - bb[0] > 4.0 and bb[3] - bb[1] > 4.0:
            hard_bodies.append((bb[0] + 1.0, bb[1] + 1.0, bb[2] - 1.0, bb[3] - 1.0))
        label_boxes.extend(pg.label_bboxes(cx, cy, rot))
        if len(pg.pins) <= 20:
            sb = pg.sch_engine_bbox(cx, cy, rot)
            pin_zones.append((sb[0] - 45.0, sb[1] - 45.0, sb[2] + 45.0, sb[3] + 45.0))
        for pnum, p in pg.pins.items():
            wx, wy = pg.pin_world(pnum, cx, cy, rot)
            if p.net != net:
                foreign_pts.append((float(wx), float(wy)))
                if not _is_nc(p.net) and (ref, pnum) not in draft.wired_pins:
                    ox, oy = pg.pin_outward(pnum, rot)
                    if ox != 0 or oy != 0:
                        foreign_pts.append((float(wx + ox * 10), float(wy + oy * 10)))
    for fn, fx, fy, fkind in draft.flags:
        hard_bodies.append(_flag_symbol_bbox(fx, fy, fkind))
        fb = _flag_visual_bbox(fn, fx, fy, fkind)
        label_boxes.append(fb)
        if fn != net:
            foreign_pts.append((float(fx), float(fy)))
    for pn, px, py, _pk, pdir in draft.ports:
        hard_bodies.append(_port_chevron_bbox(px, py, pdir))
        label_boxes.append(_port_visual_bbox(pn, px, py, pdir))
        if pn != net:
            foreign_pts.append((float(px), float(py)))
    for ln, lsp, lep, ldir in draft.labeled_stubs:
        label_boxes.append(_net_label_visual_bbox(ln, lsp, lep, ldir))
        if ln != net:
            foreign_pts.append((float(lep[0]), float(lep[1])))
    foreign_wires = [
        (x1, y1, x2, y2) for wnet, x1, y1, x2, y2 in _wire_segments(draft) if wnet != net
    ]
    # Also include unwired foreign pins' 35-unit exit rays as high-cost crossing guards so earlier
    # nets don't run vertical jumpers right across an adjacent unwired pin inside its pin zone.
    for ref, (cx, cy, rot) in draft.places.items():
        pg = geoms[ref]
        if len(pg.pins) <= 2:
            continue
        for pnum, p in pg.pins.items():
            if _is_nc(p.net) or p.net == net or (ref, pnum) in draft.wired_pins:
                continue
            wx, wy = pg.pin_world(pnum, cx, cy, rot)
            ox, oy = pg.pin_outward(pnum, rot)
            if ox != 0 or oy != 0:
                foreign_wires.append((float(wx + ox * 5), float(wy + oy * 5), float(wx + ox * 50), float(wy + oy * 50)))
    return hard_bodies, label_boxes, pin_zones, foreign_pts, foreign_wires


def _eval_path_cost(
    pts: list[tuple[int | float, int | float]],
    hard_bodies: list[tuple[float, float, float, float]],
    label_boxes: list[tuple[float, float, float, float]],
    pin_zones: list[tuple[float, float, float, float]],
    foreign_pts: list[tuple[float, float]],
    foreign_wires: list[tuple[float, float, float, float]],
) -> tuple[bool, float]:
    """Return (legal, cost). Illegal if slicing a hard body or shorting a foreign net."""
    cost = 0.0
    bends = max(0, len(pts) - 2)
    cost += bends * 25.0
    for a, b in zip(pts, pts[1:], strict=False):
        x1, y1, x2, y2 = float(a[0]), float(a[1]), float(b[0]), float(b[1])
        seg_len = abs(x2 - x1) + abs(y2 - y1)
        if seg_len < 1e-4:
            continue
        cost += seg_len
        for hb in hard_bodies:
            if seg_crosses_rect(x1, y1, x2, y2, hb, margin=0.2):
                return (False, float("inf"))
        for fpx, fpy in foreign_pts:
            if _point_on_seg(fpx, fpy, x1, y1, x2, y2):
                return (False, float("inf"))
        for fx1, fy1, fx2, fy2 in foreign_wires:
            if _segs_overlap_or_touch(x1, y1, x2, y2, fx1, fy1, fx2, fy2):
                return (False, float("inf"))
            if _segs_properly_cross(x1, y1, x2, y2, fx1, fy1, fx2, fy2):
                # Intersection point
                ix = fx1 if abs(fx1 - fx2) < 1e-4 else x1
                iy = fy1 if abs(fy1 - fy2) < 1e-4 else y1
                in_pz = any(pz[0] <= ix <= pz[2] and pz[1] <= iy <= pz[3] for pz in pin_zones)
                cost += 5000.0 if in_pz else 300.0
        for lb in label_boxes:
            if seg_crosses_rect(x1, y1, x2, y2, lb, margin=0.8):
                cost += 120.0
    return (True, cost)


def route_orthogonal_connect(
    draft: BlockDraft,
    geoms: dict[str, PartGeom],
    net: str,
    p1: tuple[int | float, int | float],
    p2: tuple[int | float, int | float],
    dir1: tuple[int, int] | None = None,
    dir2: tuple[int, int] | None = None,
    grid: int = 10,
) -> list[tuple[int | float, int | float]]:
    """Deterministically route an obstacle-free orthogonal grid-10 path between `p1` and `p2`."""
    x1, y1 = _clean_num(p1[0]), _clean_num(p1[1])
    x2, y2 = _clean_num(p2[0]), _clean_num(p2[1])
    if abs(x1 - x2) < 1e-4 and abs(y1 - y2) < 1e-4:
        return [(x1, y1)]

    hard_bodies, label_boxes, pin_zones, foreign_pts, foreign_wires = _collect_block_obstacles(
        draft, geoms, net
    )

    def _dedup_pts(raw: list[tuple[int | float, int | float]]) -> list[tuple[int | float, int | float]]:
        out: list[tuple[int | float, int | float]] = []
        for pt in raw:
            c = (_clean_num(pt[0]), _clean_num(pt[1]))
            if not out or abs(out[-1][0] - c[0]) > 1e-4 or abs(out[-1][1] - c[1]) > 1e-4:
                out.append(c)
        return out

    # Step 1: Canonical 1-seg, 2-seg (L), 3-seg (Z/U) candidates on grid-10
    candidates: list[list[tuple[int | float, int | float]]] = []
    if abs(x1 - x2) < 1e-4 or abs(y1 - y2) < 1e-4:
        candidates.append([(x1, y1), (x2, y2)])
    else:
        candidates.append([(x1, y1), (x2, y1), (x2, y2)])
        candidates.append([(x1, y1), (x1, y2), (x2, y2)])

    # Outward-stub L / Z / U detours (respecting outwardDir so wires exit away from symbol body/stubs)
    s1 = (x1 + dir1[0] * grid, y1 + dir1[1] * grid) if dir1 else (x1, y1)
    s2 = (x2 + dir2[0] * grid, y2 + dir2[1] * grid) if dir2 else (x2, y2)
    vb_all = draft.visual_bbox(geoms)
    mx = _snap(0.5 * (s1[0] + s2[0]), grid)
    my = _snap(0.5 * (s1[1] + s2[1]), grid)
    detour_xs = sorted(
        {
            _snap(s1[0], grid),
            _snap(s2[0], grid),
            mx,
            _floor_grid(min(x1, x2), grid) - 20,
            _floor_grid(min(x1, x2), grid) - 30,
            _floor_grid(min(x1, x2), grid) - 40,
            _floor_grid(min(x1, x2), grid) - 50,
            _floor_grid(min(x1, x2), grid) - 60,
            _floor_grid(min(x1, x2), grid) - 70,
            _floor_grid(vb_all[0], grid) - 20,
            _ceil_grid(max(x1, x2), grid) + 20,
            _ceil_grid(max(x1, x2), grid) + 30,
            _ceil_grid(max(x1, x2), grid) + 40,
            _ceil_grid(max(x1, x2), grid) + 50,
            _ceil_grid(max(x1, x2), grid) + 60,
            _ceil_grid(max(x1, x2), grid) + 70,
            _ceil_grid(vb_all[2], grid) + 20,
        }
    )
    detour_ys = sorted(
        {
            _snap(s1[1], grid),
            _snap(s2[1], grid),
            my,
            _floor_grid(min(y1, y2), grid) - 20,
            _floor_grid(min(y1, y2), grid) - 40,
            _floor_grid(min(y1, y2), grid) - 60,
            _floor_grid(min(y1, y2), grid) - 90,
            _floor_grid(vb_all[1], grid) - 20,
            _ceil_grid(max(y1, y2), grid) + 20,
            _ceil_grid(max(y1, y2), grid) + 40,
            _ceil_grid(max(y1, y2), grid) + 60,
            _ceil_grid(max(y1, y2), grid) + 90,
            _ceil_grid(vb_all[3], grid) + 20,
        }
    )
    for dx in detour_xs:
        candidates.append(_dedup_pts([(x1, y1), (dx, y1), (dx, y2), (x2, y2)]))
    for dy in detour_ys:
        candidates.append(_dedup_pts([(x1, y1), (x1, dy), (x2, dy), (x2, y2)]))
    if dir1 or dir2:
        for off1 in (grid, 2 * grid, 3 * grid, 4 * grid):
            s1_k = (x1 + dir1[0] * off1, y1 + dir1[1] * off1) if dir1 else (x1, y1)
            for off2 in (grid, 2 * grid, 3 * grid, 4 * grid):
                s2_k = (x2 + dir2[0] * off2, y2 + dir2[1] * off2) if dir2 else (x2, y2)
                for dy in detour_ys:
                    candidates.append(_dedup_pts([(x1, y1), s1_k, (s1_k[0], dy), (s2_k[0], dy), s2_k, (x2, y2)]))
                for dx in detour_xs:
                    candidates.append(_dedup_pts([(x1, y1), s1_k, (dx, s1_k[1]), (dx, s2_k[1]), s2_k, (x2, y2)]))

    def _enters_inward(cand: list[tuple[int | float, int | float]]) -> bool:
        if len(cand) < 2:
            return False
        if dir1 is not None:
            dx0, dy0 = cand[1][0] - cand[0][0], cand[1][1] - cand[0][1]
            if dx0 * dir1[0] + dy0 * dir1[1] < -1e-4:
                return True
        if dir2 is not None:
            dxn, dyn = cand[-2][0] - cand[-1][0], cand[-2][1] - cand[-1][1]
            if dxn * dir2[0] + dyn * dir2[1] < -1e-4:
                return True
        return False

    best_pts: list[tuple[int | float, int | float]] | None = None
    best_cost = float("inf")
    for cand in candidates:
        if len(cand) < 2 or _enters_inward(cand):
            continue
        if any(abs(a[0] - b[0]) > 1e-4 and abs(a[1] - b[1]) > 1e-4 for a, b in zip(cand, cand[1:], strict=False)):
            continue
        ok, c = _eval_path_cost(cand, hard_bodies, label_boxes, pin_zones, foreign_pts, foreign_wires)
        if ok and c < best_cost:
            best_cost = c
            best_pts = cand

    if best_pts is not None and best_cost < 4000.0:
        return best_pts

    # Step 2: Bounded deterministic grid-10 A* fallback for complex multi-obstacle detours
    # Supports off-grid SYS_LIB pin tips via minimal orthogonal grid-10 escape stubs.
    vb = vb_all
    gx_min = _floor_grid(min(vb[0], x1, x2) - 180, grid)
    gx_max = _ceil_grid(max(vb[2], x1, x2) + 180, grid)
    gy_min = _floor_grid(min(vb[1], y1, y2) - 180, grid)
    gy_max = _ceil_grid(max(vb[3], y1, y2) + 180, grid)

    esc1 = _escape_to_grid((x1, y1), dir1, grid)
    esc2 = _escape_to_grid((x2, y2), dir2, grid)
    start_g = (int(round(esc1[-1][0])), int(round(esc1[-1][1])))
    goal_g = (int(round(esc2[-1][0])), int(round(esc2[-1][1])))
    esc1_ok = len(esc1) == 1 or _eval_path_cost(esc1, hard_bodies, label_boxes, pin_zones, foreign_pts, foreign_wires)[0]
    esc2_ok = len(esc2) == 1 or _eval_path_cost(esc2, hard_bodies, label_boxes, pin_zones, foreign_pts, foreign_wires)[0]
    if esc1_ok and esc2_ok:
        pq: list[tuple[float, float, int, int, int, int]] = []
        heapq.heappush(pq, (abs(goal_g[0] - start_g[0]) + abs(goal_g[1] - start_g[1]), 0.0, start_g[0], start_g[1], 0, 0))
        dist_map: dict[tuple[int, int, int, int], float] = {(start_g[0], start_g[1], 0, 0): 0.0}
        prev_map: dict[tuple[int, int, int, int], tuple[int, int, int, int] | None] = {(start_g[0], start_g[1], 0, 0): None}
        found_state: tuple[int, int, int, int] | None = None
        expansions = 0
        while pq and expansions < 18000:
            _f, g_cost, cx, cy, pdx, pdy = heapq.heappop(pq)
            state = (cx, cy, pdx, pdy)
            if g_cost > dist_map.get(state, float("inf")) + 1e-6:
                continue
            if (cx, cy) == goal_g:
                found_state = state
                break
            expansions += 1
            for ndx, ndy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                if pdx == -ndx and pdy == -ndy and (pdx != 0 or pdy != 0):
                    continue
                if len(esc1) == 1 and (cx, cy) == start_g and dir1 is not None and (ndx * dir1[0] + ndy * dir1[1] < 0):
                    continue
                # Try 1-grid step; if blocked by landing ON a perpendicular foreign wire, allow a 2..4-grid
                # straight jump so orthogonal wire crossings remain routable in grid-10 A*.
                for step_k in (1, 2, 3, 4):
                    nx, ny = cx + ndx * grid * step_k, cy + ndy * grid * step_k
                    if not (gx_min <= nx <= gx_max and gy_min <= ny <= gy_max):
                        break
                    if len(esc2) == 1 and (nx, ny) == goal_g and dir2 is not None and ((-ndx) * dir2[0] + (-ndy) * dir2[1] < 0):
                        break
                    ok_step, sc = _eval_path_cost(
                        [(cx, cy), (nx, ny)], hard_bodies, label_boxes, pin_zones, foreign_pts, foreign_wires
                    )
                    if ok_step:
                        turn = 25.0 if (pdx != 0 or pdy != 0) and (pdx != ndx or pdy != ndy) else 0.0
                        ng = g_cost + sc + turn
                        nstate = (nx, ny, ndx, ndy)
                        if ng < dist_map.get(nstate, float("inf")):
                            dist_map[nstate] = ng
                            prev_map[nstate] = state
                            h = abs(goal_g[0] - nx) + abs(goal_g[1] - ny)
                            heapq.heappush(pq, (ng + h, ng, nx, ny, ndx, ndy))
                        break
                    if (nx, ny) == goal_g:
                        break
        if found_state is not None:
            rev: list[tuple[int | float, int | float]] = []
            cur: tuple[int, int, int, int] | None = found_state
            while cur is not None:
                rev.append((cur[0], cur[1]))
                cur = prev_map[cur]
            rev.reverse()
            return _dedup_pts([*esc1[:-1], *rev, *reversed(esc2[:-1])])

    if best_pts is not None:
        return best_pts
    raise ValueError(
        f"Cannot route obstacle-free orthogonal wire for net {net!r} from {p1} to {p2} in block '{draft.title}'"
    )


def _flag_slot_clear(
    draft: BlockDraft,
    geoms: dict[str, PartGeom],
    net: str,
    fx: float,
    fy: float,
    kind: str,
    path_pts: list[tuple[int | float, int | float]],
) -> bool:
    """Verify a candidate flag position + stub path has zero overlaps or foreign wire hits."""
    fbox = _flag_visual_bbox(net, fx, fy, kind)
    fsym = _flag_symbol_bbox(fx, fy, kind)
    # 1. No collision with existing flags (<15 units) or flag labels
    for en, ex, ey, ek in draft.flags:
        if math.hypot(ex - fx, ey - fy) < 18.0:
            return False
        if rect_overlap(fbox, _flag_visual_bbox(en, ex, ey, ek), eps=1.5):
            return False
    # 2. No collision with existing ports or semantic net labels
    for pn, px, py, _pk, pdir in draft.ports:
        if rect_overlap(fbox, _port_visual_bbox(pn, px, py, pdir), eps=1.5):
            return False
    for ln, lsp, lep, ldir in draft.labeled_stubs:
        if rect_overlap(fbox, _net_label_visual_bbox(ln, lsp, lep, ldir), eps=1.5):
            return False
    # 3. No collision with component bodies, pin-inclusive bboxes (G_SCH9), or labels
    for ref, (cx, cy, rot) in draft.places.items():
        pg = geoms[ref]
        sbb = pg.sch_engine_bbox(cx, cy, rot)
        if rect_overlap(fsym, sbb, eps=0.5):
            return False
        if rect_overlap(fbox, sbb, eps=1.5):
            return False
        for lb in pg.label_bboxes(cx, cy, rot):
            if rect_overlap(fbox, lb, eps=1.8):
                return False
    # 4. No existing wire slicing through the flag symbol or flag label
    for _wn, wx1, wy1, wx2, wy2 in _wire_segments(draft):
        if math.hypot(wx1 - fx, wy1 - fy) <= 1.0 or math.hypot(wx2 - fx, wy2 - fy) <= 1.0:
            continue
        if seg_crosses_rect(wx1, wy1, wx2, wy2, fsym, margin=0.2):
            return False
        if seg_crosses_rect(wx1, wy1, wx2, wy2, fbox, margin=0.5):
            return False
    # 4b. Never place a flag or its stub over an unwired pin's outward exit corridor (covering stub + label/port)
    for ref, (cx, cy, rot) in draft.places.items():
        pg = geoms[ref]
        for pn, p in pg.pins.items():
            if _is_nc(p.net) or p.net == net or (ref, pn) in draft.wired_pins:
                continue
            pt = pg.pin_world(pn, cx, cy, rot)
            od = pg.pin_outward(pn, rot)
            tbb = est_text_bbox(0.0, 0.0, p.net, 9.0, 0.0, "LEFT_BOTTOM")
            label_span = (tbb[2] - tbb[0]) if tbb else len(p.net) * 5.5
            corridor_len = max(60.0, min(130.0, 30.0 + label_span + 12.0))
            ex = (pt[0] + od[0] * corridor_len, pt[1] + od[1] * corridor_len)
            if seg_crosses_rect(pt[0], pt[1], ex[0], ex[1], fsym, margin=0.0):
                return False
            if seg_crosses_rect(pt[0], pt[1], ex[0], ex[1], fbox, margin=0.0):
                return False
            for a, b in zip(path_pts, path_pts[1:], strict=False):
                if _segs_overlap_or_touch(a[0], a[1], b[0], b[1], pt[0], pt[1], ex[0], ex[1]) or _segs_properly_cross(
                    a[0], a[1], b[0], b[1], pt[0], pt[1], ex[0], ex[1]
                ):
                    return False
    # 5. Stub path must not hit hard bodies or cross ANY foreign wire
    hard_bodies, label_boxes, pin_zones, foreign_pts, foreign_wires = _collect_block_obstacles(
        draft, geoms, net
    )
    ok, cost = _eval_path_cost(path_pts, hard_bodies, label_boxes, pin_zones, foreign_pts, foreign_wires)
    if not ok or cost >= 280.0:
        # Reject any candidate that crosses a foreign wire (cost += 300 or 5000)
        for a, b in zip(path_pts, path_pts[1:], strict=False):
            for fx1, fy1, fx2, fy2 in foreign_wires:
                if _segs_properly_cross(a[0], a[1], b[0], b[1], fx1, fy1, fx2, fy2):
                    return False
        if not ok or cost >= 4000.0:
            return False
    # Also ensure our own stub path doesn't slice through the new flag symbol!
    for a, b in zip(path_pts, path_pts[1:], strict=False):
        ax, ay, bx, by = float(a[0]), float(a[1]), float(b[0]), float(b[1])
        # Entering an 'up' flag vertically from above or a 'down' flag vertically from below slices the symbol!
        if abs(ax - bx) < 1e-4 and abs(ax - fx) < 1e-4:
            if kind == "up" and max(ay, by) > fy + 0.5 and min(ay, by) <= fy + 0.5:
                return False
            if kind == "down" and min(ay, by) < fy - 0.5 and max(ay, by) >= fy - 0.5:
                return False
        if math.hypot(ax - fx, ay - fy) <= 1.0 or math.hypot(bx - fx, by - fy) <= 1.0:
            continue
        if seg_crosses_rect(ax, ay, bx, by, fsym, margin=0.2):
            return False
    return True


def _port_slot_clear(
    draft: BlockDraft,
    geoms: dict[str, PartGeom],
    net: str,
    px: float,
    py: float,
    direction: tuple[int, int],
    path_pts: list[tuple[int | float, int | float]],
) -> bool:
    pbox = _port_visual_bbox(net, px, py, direction)
    pchev = _port_chevron_bbox(px, py, direction)
    for en, ex, ey, ek in draft.flags:
        if rect_overlap(pbox, _flag_visual_bbox(en, ex, ey, ek), eps=1.5):
            return False
    for pn, qx, qy, _pk, qdir in draft.ports:
        if math.hypot(qx - px, qy - py) < 9.5:
            return False
        if rect_overlap(pbox, _port_visual_bbox(pn, qx, qy, qdir), eps=1.5):
            return False
    for ln, lsp, lep, ldir in draft.labeled_stubs:
        if rect_overlap(pbox, _net_label_visual_bbox(ln, lsp, lep, ldir), eps=1.5):
            return False
    for ref, (cx, cy, rot) in draft.places.items():
        pg = geoms[ref]
        sbb = pg.sch_engine_bbox(cx, cy, rot)
        if rect_overlap(pbox, sbb, eps=1.5):
            return False
        if rect_overlap(pchev, sbb, eps=0.5):
            return False
        for lb in pg.label_bboxes(cx, cy, rot):
            if rect_overlap(pbox, lb, eps=1.8):
                return False
    for _wn, wx1, wy1, wx2, wy2 in _wire_segments(draft):
        if math.hypot(wx1 - px, wy1 - py) <= 1.0 or math.hypot(wx2 - px, wy2 - py) <= 1.0:
            continue
        if seg_crosses_rect(wx1, wy1, wx2, wy2, pchev, margin=0.2):
            return False
        if seg_crosses_rect(wx1, wy1, wx2, wy2, pbox, margin=0.5):
            return False
    # Never place a jogged port or its stub across another unwired pin's outward exit corridor!
    for ref, (cx, cy, rot) in draft.places.items():
        pg = geoms[ref]
        for pn, p in pg.pins.items():
            if _is_nc(p.net) or p.net == net or (ref, pn) in draft.wired_pins:
                continue
            pt = pg.pin_world(pn, cx, cy, rot)
            od = pg.pin_outward(pn, rot)
            ex = (pt[0] + od[0] * 60, pt[1] + od[1] * 60)
            if seg_crosses_rect(pt[0], pt[1], ex[0], ex[1], pchev, margin=0.0):
                return False
            if seg_crosses_rect(pt[0], pt[1], ex[0], ex[1], pbox, margin=0.0):
                return False
            for a, b in zip(path_pts, path_pts[1:], strict=False):
                if _segs_overlap_or_touch(a[0], a[1], b[0], b[1], pt[0], pt[1], ex[0], ex[1]) or _segs_properly_cross(
                    a[0], a[1], b[0], b[1], pt[0], pt[1], ex[0], ex[1]
                ):
                    return False
    hard_bodies, label_boxes, pin_zones, foreign_pts, foreign_wires = _collect_block_obstacles(
        draft, geoms, net
    )
    ok, cost = _eval_path_cost(path_pts, hard_bodies, label_boxes, pin_zones, foreign_pts, foreign_wires)
    if not ok:
        return False
    for a, b in zip(path_pts, path_pts[1:], strict=False):
        for fx1, fy1, fx2, fy2 in foreign_wires:
            if _segs_properly_cross(a[0], a[1], b[0], b[1], fx1, fy1, fx2, fy2):
                return False
    return cost < 4000.0


def _net_label_slot_clear(
    draft: BlockDraft,
    geoms: dict[str, PartGeom],
    net: str,
    start_pt: tuple[int | float, int | float],
    end_pt: tuple[int | float, int | float],
    direction: tuple[int, int],
    path_pts: list[tuple[int | float, int | float]],
) -> bool:
    """Verify a short outward semantic net-label stub + text has zero collisions or foreign wire hits."""
    px, py = float(end_pt[0]), float(end_pt[1])
    lbox = _net_label_visual_bbox(net, start_pt, end_pt, direction)
    for en, ex, ey, ek in draft.flags:
        if rect_overlap(lbox, _flag_visual_bbox(en, ex, ey, ek), eps=1.5):
            return False
    for pn, qx, qy, _pk, qdir in draft.ports:
        if math.hypot(qx - px, qy - py) < 9.5:
            return False
        if rect_overlap(lbox, _port_visual_bbox(pn, qx, qy, qdir), eps=1.5):
            return False
    for ln, lsp, lep, ldir in draft.labeled_stubs:
        if math.hypot(float(lep[0]) - px, float(lep[1]) - py) < 9.5:
            return False
        if rect_overlap(lbox, _net_label_visual_bbox(ln, lsp, lep, ldir), eps=1.5):
            return False
    for ref, (cx, cy, rot) in draft.places.items():
        pg = geoms[ref]
        sbb = pg.sch_engine_bbox(cx, cy, rot)
        if rect_overlap(lbox, sbb, eps=1.5):
            return False
        for lb in pg.label_bboxes(cx, cy, rot):
            if rect_overlap(lbox, lb, eps=1.8):
                return False
    for _wn, wx1, wy1, wx2, wy2 in _wire_segments(draft):
        if math.hypot(wx1 - px, wy1 - py) <= 1.0 or math.hypot(wx2 - px, wy2 - py) <= 1.0:
            continue
        if seg_crosses_rect(wx1, wy1, wx2, wy2, lbox, margin=0.5):
            return False
    for ref, (cx, cy, rot) in draft.places.items():
        pg = geoms[ref]
        for pn, p in pg.pins.items():
            if _is_nc(p.net) or p.net == net or (ref, pn) in draft.wired_pins:
                continue
            pt = pg.pin_world(pn, cx, cy, rot)
            od = pg.pin_outward(pn, rot)
            ex = (pt[0] + od[0] * 60, pt[1] + od[1] * 60)
            if seg_crosses_rect(pt[0], pt[1], ex[0], ex[1], lbox, margin=0.0):
                return False
            for a, b in zip(path_pts, path_pts[1:], strict=False):
                if _segs_overlap_or_touch(a[0], a[1], b[0], b[1], pt[0], pt[1], ex[0], ex[1]) or _segs_properly_cross(
                    a[0], a[1], b[0], b[1], pt[0], pt[1], ex[0], ex[1]
                ):
                    return False
    hard_bodies, label_boxes, pin_zones, foreign_pts, foreign_wires = _collect_block_obstacles(
        draft, geoms, net
    )
    ok, cost = _eval_path_cost(path_pts, hard_bodies, label_boxes, pin_zones, foreign_pts, foreign_wires)
    if not ok:
        return False
    for a, b in zip(path_pts, path_pts[1:], strict=False):
        for fx1, fy1, fx2, fy2 in foreign_wires:
            if _segs_properly_cross(a[0], a[1], b[0], b[1], fx1, fy1, fx2, fy2):
                return False
    return cost < 4000.0


def _attach_terminal(
    draft: BlockDraft,
    ctx: ComposeContext,
    net: str,
    tip: tuple[int | float, int | float],
    out_dir: tuple[int, int],
    mode: str = "auto",
    port_kind: str = "BI",
    stub_len: int = 30,
) -> None:
    """Attach a native power/GND flag, same-sheet cross-module semantic net label, or cross-sheet OPC."""
    if _is_nc(net) or mode == "none":
        return
    grid = ctx.grid
    sx, sy = out_dir
    want_flag = mode == "flag" or (mode == "auto" and ctx.is_rail(net))
    want_label = mode == "net_label" or (mode == "auto" and not want_flag and ctx.needs_net_label(net))
    want_port = mode == "port" or (mode == "auto" and not want_flag and not want_label and ctx.needs_port(net))
    if (want_port or want_label) and ctx.is_rail(net):
        raise ValueError(
            f"Rail net {net!r} must use a native POWER/GND flag, never an OPC port or signal label (G_SCH15)"
        )
    if not want_flag and not want_port and not want_label:
        return

    tx, ty = tip
    if want_flag:
        kind = ctx.rail_flag_kind(net)
        dy_flag = -20 if kind == "down" else 20
        # Build ordered candidate flag positions & paths (every flag lands on exact grid-10)
        cands: list[tuple[tuple[int | float, int | float], list[tuple[int | float, int | float]]]] = []
        if sy != 0 and ((sy > 0 and kind == "up") or (sy < 0 and kind == "down")):
            for step in (20, 30, 40, 50, 60):
                fx = _snap(tx, grid)
                fy = _snap(ty + sy * step, grid)
                if _is_on_grid(tx, grid):
                    cands.append(((fx, fy), [(tx, ty), (fx, fy)]))
                else:
                    ym = _snap(ty + sy * max(10, step - 10), grid)
                    cands.append(((fx, fy), [(tx, ty), (tx, ym), (fx, ym), (fx, fy)]))
        if sx != 0:
            for dx_s in (20, 30, 40, 50, 60, 80, 100):
                mx = _snap(tx + sx * dx_s, grid)
                if abs(mx - tx) < 5.0:
                    continue
                for dy_s in (dy_flag, dy_flag * 2, dy_flag * 3, 0):
                    fy = _snap(ty + dy_s, grid)
                    if dy_s == 0:
                        if not _is_on_grid(ty, grid):
                            continue
                        pts = [(tx, ty), (mx, ty)]
                    else:
                        if abs(fy - ty) < 4.5:
                            continue
                        pts = [(tx, ty), (mx, ty), (mx, fy)]
                    cands.append(((mx, fy), pts))
            # Also try stepping opposite vertical direction (e.g., top-edge GND going up above IC)
            opp = -dy_flag
            for dx_s in (20, 30, 40, 60):
                mx = _snap(tx + sx * dx_s, grid)
                if abs(mx - tx) < 5.0:
                    continue
                for mult in (2, 3, 4, 5):
                    fy = _snap(ty + opp * mult, grid)
                    fx = _snap(mx + sx * 20, grid)
                    cands.append(((fx, fy), [(tx, ty), (mx, ty), (mx, fy), (fx, fy)]))
        else:
            step_y0 = sy * 20 if sy != 0 else dy_flag
            for dx_s in (20, -20, 30, -30, 40, -40, 60, -60):
                mx = _snap(tx + dx_s, grid)
                my = _snap(ty + step_y0, grid)
                fy = _snap(my + dy_flag, grid) if (sy != 0 and ((sy > 0) != (kind == "up"))) else my
                if sy != 0:
                    pts = [(tx, ty), (tx, my), (mx, my)] if fy == my else [(tx, ty), (tx, my), (mx, my), (mx, fy)]
                else:
                    pts = [(tx, ty), (mx, ty), (mx, fy)]
                cands.append(((mx, fy), pts))

        for (fx, fy), pts in cands:
            if _flag_slot_clear(draft, ctx.geoms, net, fx, fy, kind, pts):
                draft.add_wire(net, pts)
                draft.add_flag(net, fx, fy, kind)
                return
        # Fallback: first simple candidate
        (fx, fy), pts = cands[0]
        draft.add_wire(net, pts)
        draft.add_flag(net, fx, fy, kind)
        return

    # OPC port (strictly horizontal left [-1,0] or right [1,0], always landing on exact grid-10)
    pdir = (sx, 0) if sx != 0 else (1, 0)
    base_len = max(20, _snap(stub_len, grid))
    on_grid_y = _is_on_grid(ty, grid)
    py0 = int(round(ty)) if on_grid_y else _snap(ty, grid)
    port_cands: list[tuple[tuple[int | float, int | float], list[tuple[int | float, int | float]], tuple[int, int]]] = []
    if sy != 0 and sx == 0:
        # Vertical pin (top/bottom IC edge): step straight outward vertically FIRST to clear adjacent pins!
        for dy_v in (20, 30, 40, 50, 60, 80, 100, 120):
            vy = _snap(ty + sy * dy_v, grid)
            for cand_dir in ((1, 0), (-1, 0)):
                for slen in (base_len, base_len + 20, base_len + 40, base_len + 70):
                    px = _snap(tx + cand_dir[0] * slen, grid)
                    port_cands.append(((px, vy), [(tx, ty), (tx, vy), (px, vy)], cand_dir))
    else:
        if on_grid_y:
            for slen in (base_len, base_len + 10, base_len + 20, base_len + 30, base_len + 50, base_len + 70):
                px = _snap(tx + pdir[0] * slen, grid)
                port_cands.append(((px, py0), [(tx, ty), (px, py0)], pdir))
        else:
            # Off-grid Y (e.g. mixed-parity SYS_LIB IC pin): minimal orthogonal escape to exact grid-10!
            gy_cands = sorted(
                {_ceil_grid(ty, grid), _floor_grid(ty, grid), _ceil_grid(ty + 10, grid), _floor_grid(ty - 10, grid)},
                key=lambda gy: abs(gy - ty),
            )
            for gy in gy_cands:
                if abs(gy - ty) < 4.5:
                    continue
                for jog_x in (20, 30, 40):
                    mx = _snap(tx + pdir[0] * jog_x, grid)
                    if abs(mx - tx) < 5.0:
                        continue
                    px = _snap(mx + pdir[0] * 20, grid)
                    port_cands.append(((px, gy), [(tx, ty), (mx, ty), (mx, gy), (px, gy)], pdir))
        for dy_jog in (20, -20, 30, -30, 40, -40, 50, -50, 60, -60, 80, -80):
            for jog_x in (20, 30, 40):
                mx = _snap(tx + pdir[0] * jog_x, grid)
                if abs(mx - tx) < 5.0:
                    continue
                py = _snap(py0 + dy_jog, grid)
                if abs(py - ty) < 4.5:
                    continue
                px = _snap(mx + pdir[0] * 20, grid)
                port_cands.append(((px, py), [(tx, ty), (mx, ty), (mx, py), (px, py)], pdir))
        # Step-back-and-over/under jogs when straight forward is blocked by an IC body right ahead
        for back_x in (20, 30, 40, 50, 60):
            bx = _snap(tx - pdir[0] * back_x, grid)
            for dy_jog in (40, -40, 60, -60, 80, -80, 100, -100, 120, -120):
                py = _snap(py0 + dy_jog, grid)
                for fwd_x in (60, 90, 120, 150):
                    px = _snap(tx + pdir[0] * fwd_x, grid)
                    port_cands.append(((px, py), [(tx, ty), (bx, ty), (bx, py), (px, py)], pdir))
    for (px, py), pts, cdir in port_cands:
        if want_label:
            if _net_label_slot_clear(draft, ctx.geoms, net, pts[-2], pts[-1], cdir, pts):
                draft.add_wire(net, pts)
                draft.add_labeled_stub(net, pts[-2], pts[-1], cdir)
                return
        elif _port_slot_clear(draft, ctx.geoms, net, px, py, cdir, pts):
            draft.add_wire(net, pts)
            draft.add_port(net, px, py, port_kind, cdir)
            return
    # Electrically legal fallback: pick minimum-cost candidate (avoiding pin-zone crossings & symbol hits!)
    hb, lb, pz, fpts_obs, fwires = _collect_block_obstacles(draft, ctx.geoms, net)
    best_clean: tuple[float, tuple[int | float, int | float], list[tuple[int | float, int | float]], tuple[int, int]] | None = None
    best_any: tuple[float, tuple[int | float, int | float], list[tuple[int | float, int | float]], tuple[int, int]] | None = None
    for (px, py), pts, cdir in port_cands:
        ok_fb, cost_fb = _eval_path_cost(pts, hb, lb, pz, fpts_obs, fwires)
        if not ok_fb:
            continue
        if best_any is None or cost_fb < best_any[0]:
            best_any = (cost_fb, (px, py), pts, cdir)
        tbox = _net_label_visual_bbox(net, pts[-2], pts[-1], cdir) if want_label else _port_chevron_bbox(px, py, cdir)
        if any(seg_crosses_rect(fx1, fy1, fx2, fy2, tbox, margin=0.2) for fx1, fy1, fx2, fy2 in fwires):
            continue
        if any(rect_overlap(tbox, h_body, eps=0.2) for h_body in hb):
            continue
        if best_clean is None or cost_fb < best_clean[0]:
            best_clean = (cost_fb, (px, py), pts, cdir)
    chosen_fb = best_clean or best_any
    if chosen_fb is not None:
        _, (px, py), pts, cdir = chosen_fb
        draft.add_wire(net, pts)
        if want_label:
            draft.add_labeled_stub(net, pts[-2], pts[-1], cdir)
        else:
            draft.add_port(net, px, py, port_kind, cdir)
        return
    (px, py), pts, cdir = port_cands[0]
    draft.add_wire(net, pts)
    if want_label:
        draft.add_labeled_stub(net, pts[-2], pts[-1], cdir)
    else:
        draft.add_port(net, px, py, port_kind, cdir)


# ---------------------------------------------------------------------------
# The 6 Deterministic Subcircuit Primitives
# ---------------------------------------------------------------------------


def _infer_series_nets(refs: list[str], ctx: ComposeContext, explicit_nets: list[str] | None) -> list[str]:
    if explicit_nets is not None:
        if len(explicit_nets) != len(refs) + 1:
            raise ValueError(
                f"series_chain nets length ({len(explicit_nets)}) must equal len(refs)+1 ({len(refs) + 1})"
            )
        return list(explicit_nets)
    if not refs:
        raise ValueError("series_chain requires at least one ref")
    if len(refs) == 1:
        pg = ctx.geoms[refs[0]]
        if len(pg.pins) != 2:
            raise ValueError(f"series_chain ref {refs[0]!r} must be a 2-pin part")
        return [pg.pins[pg.pin_order[0]].net, pg.pins[pg.pin_order[1]].net]
    # Infer chain nodes from consecutive shared nets
    pin_sets = [{p.net for p in ctx.geoms[r].pins.values()} for r in refs]
    nodes: list[str] = []
    for i in range(len(refs) - 1):
        shared = [n for n in (pin_sets[i] & pin_sets[i + 1]) if not _is_nc(n)]
        if len(shared) != 1:
            raise ValueError(
                f"series_chain cannot unambiguously infer shared net between {refs[i]} and {refs[i + 1]}; "
                f"shared={shared}. Provide explicit 'nets'."
            )
        nodes.append(shared[0])
    first_rem = [p.net for p in ctx.geoms[refs[0]].pins.values() if p.net != nodes[0]]
    last_rem = [p.net for p in ctx.geoms[refs[-1]].pins.values() if p.net != nodes[-1]]
    if len(first_rem) != 1 or len(last_rem) != 1:
        raise ValueError(f"series_chain cannot infer start/end nets for refs={refs}; provide explicit 'nets'")
    return [first_rem[0], *nodes, last_rem[0]]


def _compile_series_chain(item: dict[str, Any], ctx: ComposeContext) -> BlockDraft:
    draft = BlockDraft(block_idx=-1, sheet=1, title="series_chain")
    grid = ctx.grid
    ox, oy = (int(item["origin"][0]), int(item["origin"][1])) if "origin" in item else (0, 0)
    ox, oy = _snap(ox, grid), _snap(oy, grid)
    refs: list[str] = [str(r) for r in item.get("refs", [])]
    if not refs:
        raise ValueError("series_chain requires non-empty 'refs'")
    for r in refs:
        if r not in ctx.geoms:
            raise ValueError(f"series_chain unknown part ref: {r!r}")
    nets = _infer_series_nets(refs, ctx, item.get("nets"))
    step_x = max(70, _snap(int(item.get("step_x", 90)), grid))

    # Group shunts by node net
    shunts_by_net: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for sh in item.get("shunts", []):
        snet = str(sh["net"])
        srefs = [str(r) for r in sh["refs"]] if "refs" in sh else [str(sh["ref"])]
        sdir = str(sh.get("dir", "down")).lower()
        to_net = str(sh.get("to", "GND"))
        sdx = max(60, _snap(int(sh.get("dx", 70)), grid))
        for sr in srefs:
            if sr not in ctx.geoms:
                raise ValueError(f"series_chain shunt unknown part ref: {sr!r}")
            shunts_by_net[snet].append({"ref": sr, "to": to_net, "dir": sdir, "dx": sdx})

    y_bus = oy
    cur_x = ox

    # Optional start_part (e.g. 2-pin connector CN1 entering from the left)
    start_part = item.get("start_part")
    start_wire_x: int | float | None = None
    deferred_start_pins: list[tuple[str, str, str, tuple[int | float, int | float], tuple[int, int]]] = []
    if start_part:
        sp_ref = str(start_part["ref"])
        sp_pin = str(start_part["pin"])
        sp_rot = int(start_part.get("rotation", 0))
        if sp_ref not in ctx.geoms:
            raise ValueError(f"series_chain start_part unknown ref: {sp_ref!r}")
        sp_pg = ctx.geoms[sp_ref]
        if sp_pg.pins[sp_pin].net != nets[0]:
            raise ValueError(
                f"series_chain start_part {sp_ref}.{sp_pin} net {sp_pg.pins[sp_pin].net!r} != start net {nets[0]!r}"
            )
        # Position start_part so sp_pin lands at y == y_bus
        rx, ry = rot_xy(sp_pg.pins[sp_pin].lx, sp_pg.pins[sp_pin].ly, sp_rot)
        sp_x, sp_y = align_origin_for_pins(sp_pg, _snap(cur_x - rx, grid), _snap(y_bus - ry, grid), sp_rot, grid)
        # Re-align y_bus to exact pin Y in case of parity snap
        sp_tip = sp_pg.pin_world(sp_pin, sp_x, sp_y, sp_rot)
        y_bus = int(sp_tip[1])
        draft.add_part(sp_ref, sp_x, sp_y, sp_rot)
        draft.wired_pins.add((sp_ref, sp_pin))
        start_wire_x = sp_tip[0]
        # Defer terminating other pins of start_part until after main bus wire is drawn so flags never touch it!
        for opnum, op in sp_pg.pins.items():
            if opnum == sp_pin or _is_nc(op.net):
                continue
            ot = sp_pg.pin_world(opnum, sp_x, sp_y, sp_rot)
            od = sp_pg.pin_outward(opnum, sp_rot)
            deferred_start_pins.append((sp_ref, opnum, op.net, ot, od))
        cur_x = _ceil_grid(sp_tip[0] + 60, grid)

    def _place_shunts_for_node(
        node_net: str,
        x_start: int | float,
        after_end: bool = False,
    ) -> int:
        slist = shunts_by_net.pop(node_net, [])
        if not slist:
            return _ceil_grid(x_start + (30 if after_end else 0), grid)
        tap_x = _ceil_grid(x_start + 30, grid)
        bus_xs: list[int | float] = [x_start]
        gnd_groups: dict[tuple[str, str], list[tuple[int, int | float]]] = defaultdict(list)
        for idx, sh in enumerate(slist):
            sr = sh["ref"]
            to_net = sh["to"]
            sdir = sh["dir"]
            sdx = sh["dx"]
            if idx > 0:
                tap_x = _snap(tap_x + sdx, grid)
            pg = ctx.geoms[sr]
            if sdir == "down":
                srot, tp, bp = orient_2pin(pg, "V", node_net, to_net)
                sy = _snap(y_bus - 50, grid)
                sx_a, sy_a = align_origin_for_pins(pg, tap_x, sy, srot, grid)
                t_tip = pg.pin_world(tp, sx_a, sy_a, srot)
                b_tip = pg.pin_world(bp, sx_a, sy_a, srot)
                draft.add_part(sr, sx_a, sy_a, srot)
                draft.wired_pins.add((sr, tp))
                draft.wired_pins.add((sr, bp))
                draft.add_wire(node_net, [(t_tip[0], y_bus), t_tip])
                bus_xs.append(t_tip[0])
                gnd_groups[(to_net, "down")].append((int(b_tip[0]), b_tip[1]))
            else:
                srot, tp, bp = orient_2pin(pg, "V", to_net, node_net)
                sy = _snap(y_bus + 50, grid)
                sx_a, sy_a = align_origin_for_pins(pg, tap_x, sy, srot, grid)
                t_tip = pg.pin_world(tp, sx_a, sy_a, srot)
                b_tip = pg.pin_world(bp, sx_a, sy_a, srot)
                draft.add_part(sr, sx_a, sy_a, srot)
                draft.wired_pins.add((sr, tp))
                draft.wired_pins.add((sr, bp))
                draft.add_wire(node_net, [(b_tip[0], y_bus), b_tip])
                bus_xs.append(b_tip[0])
                gnd_groups[(to_net, "up")].append((int(t_tip[0]), t_tip[1]))
        # Connect main horizontal bus segment across all shunt taps
        bus_xs_sorted = sorted(set(bus_xs))
        for a, b in zip(bus_xs_sorted, bus_xs_sorted[1:], strict=False):
            draft.add_wire(node_net, [(a, y_bus), (b, y_bus)])
        # Merge shunt bottoms/tops on shared rail bus + single native flag
        for (rnet, rdir), bpts in gnd_groups.items():
            bpts_s = sorted(bpts, key=lambda t: t[0])
            y_rail = _floor_grid(min(p[1] for p in bpts_s) - 20, grid) if rdir == "down" else _ceil_grid(max(p[1] for p in bpts_s) + 20, grid)
            rxs = sorted({p[0] for p in bpts_s})
            for bx, by in bpts_s:
                draft.add_wire(rnet, [(bx, by), (bx, y_rail)])
            for a, b in zip(rxs, rxs[1:], strict=False):
                draft.add_wire(rnet, [(a, y_rail), (b, y_rail)])
            fx = rxs[len(rxs) // 2]
            if ctx.is_rail(rnet):
                fy = y_rail - 20 if rdir == "down" else y_rail + 20
                draft.add_wire(rnet, [(fx, y_rail), (fx, fy)])
                draft.add_flag(rnet, fx, fy, ctx.rail_flag_kind(rnet))
            else:
                _attach_terminal(draft, ctx, rnet, (rxs[-1], y_rail), (1, 0), mode="auto")
        # Leave room past last shunt's right-side Designator/Value text
        last_ref = slist[-1]["ref"]
        last_vb = ctx.geoms[last_ref].visual_bbox(*draft.places[last_ref])
        return _ceil_grid(max(tap_x + 50, last_vb[2] + 30), grid)

    prev_right_x: int | float | None = start_wire_x
    first_left_tip: tuple[int | float, int | float] | None = None
    last_right_tip: tuple[int | float, int | float] | None = None

    # Shunts on entry net[0]
    if nets[0] in shunts_by_net and prev_right_x is not None:
        cur_x = _place_shunts_for_node(nets[0], prev_right_x)
        prev_right_x = max(
            p[0] for wnet, pts in draft.wires if wnet == nets[0] for p in pts if abs(p[1] - y_bus) < 1e-4
        )

    for idx, ref in enumerate(refs):
        n_left, n_right = nets[idx], nets[idx + 1]
        pg = ctx.geoms[ref]
        rot, lp, rp = orient_2pin(pg, "H", n_left, n_right)
        # Ensure part body + left pin clears cur_x (respecting arbitrary SYS_LIB local Y offset!)
        lrx, lry = rot_xy(pg.pins[lp].lx, pg.pins[lp].ly, rot)
        cx_raw = _ceil_grid(cur_x - lrx, grid)
        cy_raw = _snap(y_bus - lry, grid)
        cx, cy = align_origin_for_pins(pg, cx_raw, cy_raw, rot, grid)
        l_tip = pg.pin_world(lp, cx, cy, rot)
        r_tip = pg.pin_world(rp, cx, cy, rot)
        draft.add_part(ref, cx, cy, rot)
        draft.wired_pins.add((ref, lp))
        draft.wired_pins.add((ref, rp))
        if first_left_tip is None:
            first_left_tip = l_tip
        if prev_right_x is not None and abs(l_tip[0] - prev_right_x) > 1e-4:
            draft.add_wire(n_left, [(prev_right_x, y_bus), l_tip])
        last_right_tip = r_tip
        prev_right_x = r_tip[0]

        if n_right in shunts_by_net:
            next_x = _place_shunts_for_node(n_right, r_tip[0], after_end=(idx == len(refs) - 1))
            prev_right_x = max(
                p[0] for wnet, pts in draft.wires if wnet == n_right for p in pts if abs(p[1] - y_bus) < 1e-4
            )
            cur_x = next_x
        else:
            cur_x = _ceil_grid(r_tip[0] + max(30, step_x - 40), grid)

    if shunts_by_net:
        raise ValueError(f"series_chain shunts referenced nets not in chain {nets}: {sorted(shunts_by_net)}")

    # Now terminate deferred start_part secondary pins with full visibility of the drawn chain wires
    for sp_ref, opnum, op_net, ot, od in deferred_start_pins:
        _attach_terminal(draft, ctx, op_net, ot, od, mode="auto")
        draft.wired_pins.add((sp_ref, opnum))

    # Start & end terminals
    if start_part is None and first_left_tip is not None:
        _attach_terminal(
            draft,
            ctx,
            nets[0],
            first_left_tip,
            (-1, 0),
            mode=str(item.get("start_terminal", "auto")),
            port_kind=str(item.get("start_port_kind", "IN")),
        )
    if last_right_tip is not None:
        end_tip = (prev_right_x if prev_right_x is not None else last_right_tip[0], y_bus)
        end_part = item.get("end_part")
        if end_part:
            ep_ref = str(end_part["ref"])
            ep_pin = str(end_part["pin"])
            ep_rot = int(end_part.get("rotation", 0))
            if ep_ref not in ctx.geoms:
                raise ValueError(f"series_chain end_part unknown ref: {ep_ref!r}")
            ep_pg = ctx.geoms[ep_ref]
            if ep_pg.pins[ep_pin].net != nets[-1]:
                raise ValueError(
                    f"series_chain end_part {ep_ref}.{ep_pin} net {ep_pg.pins[ep_pin].net!r} != end net {nets[-1]!r}"
                )
            erx, ery = rot_xy(ep_pg.pins[ep_pin].lx, ep_pg.pins[ep_pin].ly, ep_rot)
            ep_x, ep_y = align_origin_for_pins(
                ep_pg, _ceil_grid(cur_x - erx, grid), _snap(y_bus - ery, grid), ep_rot, grid
            )
            ep_tip = ep_pg.pin_world(ep_pin, ep_x, ep_y, ep_rot)
            draft.add_part(ep_ref, ep_x, ep_y, ep_rot)
            draft.wired_pins.add((ep_ref, ep_pin))
            if abs(ep_tip[1] - end_tip[1]) < 1e-4:
                draft.add_wire(nets[-1], [end_tip, ep_tip])
            else:
                mx = _ceil_grid(end_tip[0] + 20, grid)
                draft.add_wire(nets[-1], [end_tip, (mx, end_tip[1]), (mx, ep_tip[1]), ep_tip])
            for opnum, op in ep_pg.pins.items():
                if opnum == ep_pin or _is_nc(op.net):
                    continue
                ot = ep_pg.pin_world(opnum, ep_x, ep_y, ep_rot)
                od = ep_pg.pin_outward(opnum, ep_rot)
                _attach_terminal(draft, ctx, op.net, ot, od, mode="auto")
                draft.wired_pins.add((ep_ref, opnum))
        else:
            _attach_terminal(
                draft,
                ctx,
                nets[-1],
                end_tip,
                (1, 0),
                mode=str(item.get("end_terminal", "auto")),
                port_kind=str(item.get("end_port_kind", "OUT")),
            )
    return draft


def _compile_cap_comb(item: dict[str, Any], ctx: ComposeContext) -> BlockDraft:
    draft = BlockDraft(block_idx=-1, sheet=1, title="cap_comb")
    grid = ctx.grid
    ox, oy = (int(item["origin"][0]), int(item["origin"][1])) if "origin" in item else (0, 0)
    ox, oy = _snap(ox, grid), _snap(oy, grid)
    refs = [str(r) for r in item.get("refs", [])]
    if not refs:
        raise ValueError("cap_comb requires non-empty 'refs'")
    for r in refs:
        if r not in ctx.geoms:
            raise ValueError(f"cap_comb unknown part ref: {r!r}")

    # Infer rail & gnd if omitted
    gnd = item.get("gnd")
    rail = item.get("rail")
    if gnd is None or rail is None:
        p0_nets = [p.net for p in ctx.geoms[refs[0]].pins.values()]
        if len(p0_nets) != 2:
            raise ValueError(f"cap_comb ref {refs[0]!r} must be 2-pin")
        if gnd is None:
            g_cands = [n for n in p0_nets if ctx.is_gnd(n)]
            gnd = g_cands[0] if g_cands else p0_nets[1]
        if rail is None:
            r_cands = [n for n in p0_nets if n != gnd]
            rail = r_cands[0] if r_cands else p0_nets[0]
    rail, gnd = str(rail), str(gnd)

    dx = max(60, _snap(int(item.get("dx", 70)), grid))
    y_cap = oy
    y_rail = y_cap + 40
    y_gnd = y_cap - 40

    xs_top: list[int | float] = []
    xs_bot: list[int | float] = []
    for idx, ref in enumerate(refs):
        pg = ctx.geoms[ref]
        rot, tp, bp = orient_2pin(pg, "V", rail, gnd)
        cx, cy = align_origin_for_pins(pg, ox + idx * dx, y_cap, rot, grid)
        t_tip = pg.pin_world(tp, cx, cy, rot)
        b_tip = pg.pin_world(bp, cx, cy, rot)
        draft.add_part(ref, cx, cy, rot)
        draft.wired_pins.add((ref, tp))
        draft.wired_pins.add((ref, bp))
        draft.add_wire(rail, [t_tip, (t_tip[0], y_rail)])
        draft.add_wire(gnd, [b_tip, (b_tip[0], y_gnd)])
        xs_top.append(t_tip[0])
        xs_bot.append(b_tip[0])

    xs_top_s = sorted(set(xs_top))
    xs_bot_s = sorted(set(xs_bot))
    for a, b in zip(xs_top_s, xs_top_s[1:], strict=False):
        draft.add_wire(rail, [(a, y_rail), (b, y_rail)])
    for a, b in zip(xs_bot_s, xs_bot_s[1:], strict=False):
        draft.add_wire(gnd, [(a, y_gnd), (b, y_gnd)])

    flag_x_top = xs_top_s[len(xs_top_s) // 2]
    flag_x_bot = xs_bot_s[len(xs_bot_s) // 2]
    rail_term = item.get("rail_terminal")
    if rail_term is None:
        if item.get("rail_flag", True) and ctx.is_rail(rail):
            rail_term = "flag"
        elif item.get("rail_port", False) or ctx.needs_port(rail):
            rail_term = "port"
        elif ctx.needs_net_label(rail):
            rail_term = "net_label"
        else:
            rail_term = "auto"
    if rail_term == "flag" or (rail_term == "auto" and ctx.is_rail(rail)):
        fy = y_rail + 20 if ctx.rail_flag_kind(rail) == "up" else y_rail - 20
        draft.add_wire(rail, [(flag_x_top, y_rail), (flag_x_top, fy)])
        draft.add_flag(rail, flag_x_top, fy, ctx.rail_flag_kind(rail))
    elif rail_term == "port":
        _attach_terminal(
            draft, ctx, rail, (xs_top_s[0], y_rail), (-1, 0), mode="port", port_kind=str(item.get("rail_port_kind", "BI"))
        )
    elif rail_term == "net_label":
        _attach_terminal(draft, ctx, rail, (xs_top_s[0], y_rail), (-1, 0), mode="net_label")

    gnd_term = str(item.get("gnd_terminal", "flag" if item.get("gnd_flag", True) else "none"))
    if gnd_term == "flag" or (gnd_term == "auto" and ctx.is_rail(gnd)):
        fy = y_gnd - 20 if ctx.rail_flag_kind(gnd) == "down" else y_gnd + 20
        draft.add_wire(gnd, [(flag_x_bot, y_gnd), (flag_x_bot, fy)])
        draft.add_flag(gnd, flag_x_bot, fy, ctx.rail_flag_kind(gnd))
    elif gnd_term == "port":
        _attach_terminal(draft, ctx, gnd, (xs_bot_s[0], y_gnd), (-1, 0), mode="port")
    elif gnd_term == "net_label":
        _attach_terminal(draft, ctx, gnd, (xs_bot_s[0], y_gnd), (-1, 0), mode="net_label")

    return draft


def _compile_divider(item: dict[str, Any], ctx: ComposeContext) -> BlockDraft:
    draft = BlockDraft(block_idx=-1, sheet=1, title="divider")
    grid = ctx.grid
    ox, oy = (int(item["origin"][0]), int(item["origin"][1])) if "origin" in item else (0, 0)
    ox, oy = _snap(ox, grid), _snap(oy, grid)
    top_ref = str(item["top_ref"])
    bot_ref = str(item["bot_ref"])
    for r in (top_ref, bot_ref):
        if r not in ctx.geoms:
            raise ValueError(f"divider unknown part ref: {r!r}")
    pg_top, pg_bot = ctx.geoms[top_ref], ctx.geoms[bot_ref]
    if len(pg_top.pins) != 2 or len(pg_bot.pins) != 2:
        raise ValueError(f"divider requires 2-pin top_ref/bot_ref: {top_ref}, {bot_ref}")

    top_nets = [p.net for p in pg_top.pins.values()]
    bot_nets = [p.net for p in pg_bot.pins.values()]
    tap_net = item.get("tap_net")
    if tap_net is None:
        shared = [n for n in (set(top_nets) & set(bot_nets)) if not _is_nc(n)]
        if len(shared) != 1:
            raise ValueError(f"divider cannot infer shared tap_net between {top_ref} and {bot_ref}: {shared}")
        tap_net = shared[0]
    tap_net = str(tap_net)
    top_net = str(item.get("top_net") or next(n for n in top_nets if n != tap_net))
    bot_net = str(item.get("bot_net") or next(n for n in bot_nets if n != tap_net))

    t_rot, t_top_p, t_bot_p = orient_2pin(pg_top, "V", top_net, tap_net)
    b_rot, b_top_p, b_bot_p = orient_2pin(pg_bot, "V", tap_net, bot_net)

    y_mid = oy
    tx, ty = align_origin_for_pins(pg_top, ox, y_mid + 40, t_rot, grid)
    bx, by = align_origin_for_pins(pg_bot, ox, y_mid - 40, b_rot, grid)
    tt_tip = pg_top.pin_world(t_top_p, tx, ty, t_rot)
    tb_tip = pg_top.pin_world(t_bot_p, tx, ty, t_rot)
    bt_tip = pg_bot.pin_world(b_top_p, bx, by, b_rot)
    bb_tip = pg_bot.pin_world(b_bot_p, bx, by, b_rot)

    draft.add_part(top_ref, tx, ty, t_rot)
    draft.add_part(bot_ref, bx, by, b_rot)
    draft.wired_pins.update({(top_ref, t_top_p), (top_ref, t_bot_p), (bot_ref, b_top_p), (bot_ref, b_bot_p)})

    # Midpoint vertical stem split explicitly at (ox, y_mid)
    draft.add_wire(tap_net, [tb_tip, (ox, y_mid)])
    draft.add_wire(tap_net, [(ox, y_mid), bt_tip])

    # Optional parallel shunt capacitor across bot_ref (e.g. RC reset debounce!)
    shunt_cap = item.get("shunt_cap")
    tap_exit_x: int | float = ox
    y_bot_bus = _floor_grid(bb_tip[1] - 20, grid)
    if shunt_cap:
        sc_ref = str(shunt_cap)
        if sc_ref not in ctx.geoms:
            raise ValueError(f"divider unknown shunt_cap ref: {sc_ref!r}")
        sc_pg = ctx.geoms[sc_ref]
        sc_rot, sc_tp, sc_bp = orient_2pin(sc_pg, "V", tap_net, bot_net)
        sc_x_raw = _snap(ox + 70, grid)
        scx, scy = align_origin_for_pins(sc_pg, sc_x_raw, y_mid - 40, sc_rot, grid)
        sct = sc_pg.pin_world(sc_tp, scx, scy, sc_rot)
        scb = sc_pg.pin_world(sc_bp, scx, scy, sc_rot)
        draft.add_part(sc_ref, scx, scy, sc_rot)
        draft.wired_pins.update({(sc_ref, sc_tp), (sc_ref, sc_bp)})
        draft.add_wire(tap_net, [(ox, y_mid), (sct[0], y_mid)])
        draft.add_wire(tap_net, [(sct[0], y_mid), sct])
        draft.add_wire(bot_net, [bb_tip, (ox, y_bot_bus)])
        draft.add_wire(bot_net, [scb, (scb[0], y_bot_bus)])
        draft.add_wire(bot_net, [(ox, y_bot_bus), (scb[0], y_bot_bus)])
        tap_exit_x = sct[0]
    else:
        draft.add_wire(bot_net, [bb_tip, (ox, y_bot_bus)])

    # Top terminal
    top_mode = str(item.get("top_terminal", "auto"))
    if top_mode != "none":
        y_top_end = _ceil_grid(tt_tip[1] + 20, grid)
        if top_mode == "flag" or (top_mode == "auto" and ctx.is_rail(top_net)):
            draft.add_wire(top_net, [tt_tip, (tt_tip[0], y_top_end)])
            draft.add_flag(top_net, tt_tip[0], y_top_end, ctx.rail_flag_kind(top_net))
        else:
            _attach_terminal(draft, ctx, top_net, tt_tip, (-1, 0), mode=top_mode)

    # Bottom terminal
    bot_mode = str(item.get("bot_terminal", "auto"))
    if bot_mode != "none":
        if bot_mode == "flag" or (bot_mode == "auto" and ctx.is_rail(bot_net)):
            y_bf = y_bot_bus - 20 if ctx.rail_flag_kind(bot_net) == "down" else y_bot_bus + 20
            draft.add_wire(bot_net, [(ox, y_bot_bus), (ox, y_bf)])
            draft.add_flag(bot_net, ox, y_bf, ctx.rail_flag_kind(bot_net))
        else:
            _attach_terminal(draft, ctx, bot_net, (ox, y_bot_bus), (-1, 0), mode=bot_mode)

    # Midpoint tap wire + optional terminal
    tap_side = str(item.get("tap_side", "right")).lower()
    tap_len = max(20, _snap(int(item.get("tap_len", 40)), grid))
    tap_mode = str(item.get("tap_terminal", "auto"))
    tap_kind = str(item.get("tap_port_kind", "BI"))
    if tap_side != "none":
        sx = 1 if tap_side == "right" else -1
        start_x = tap_exit_x if sx > 0 else ox
        # If shunt_cap exists and tap exits right, ensure we clear shunt_cap's right-side label
        if shunt_cap and sx > 0:
            sc_vb = ctx.geoms[str(shunt_cap)].visual_bbox(*draft.places[str(shunt_cap)])
            end_x = _ceil_grid(max(start_x + tap_len, sc_vb[2] + 20), grid)
        else:
            end_x = _snap(start_x + sx * tap_len, grid)
        draft.add_wire(tap_net, [(start_x, y_mid), (end_x, y_mid)])
        if tap_mode != "none":
            if tap_mode == "net_label" or (tap_mode == "auto" and ctx.needs_net_label(tap_net)):
                draft.add_labeled_stub(tap_net, (start_x, y_mid), (end_x, y_mid), (sx, 0))
            elif tap_mode == "port" or (tap_mode == "auto" and ctx.needs_port(tap_net)):
                draft.add_port(tap_net, end_x, y_mid, tap_kind, (sx, 0))
            elif tap_mode == "flag" or (tap_mode == "auto" and ctx.is_rail(tap_net)):
                _attach_terminal(draft, ctx, tap_net, (end_x, y_mid), (sx, 0), mode="flag")

    return draft


def _compile_ic_fanout(item: dict[str, Any], ctx: ComposeContext) -> BlockDraft:
    draft = BlockDraft(block_idx=-1, sheet=1, title="ic_fanout")
    grid = ctx.grid
    ref = str(item["ref"])
    if ref not in ctx.geoms:
        raise ValueError(f"ic_fanout unknown part ref: {ref!r}")
    pg = ctx.geoms[ref]
    ox, oy = (int(item["origin"][0]), int(item["origin"][1])) if "origin" in item else (0, 0)
    rot = int(item.get("rotation", 0))
    cx, cy = align_origin_for_pins(pg, ox, oy, rot, grid)
    draft.add_part(ref, cx, cy, rot)

    stub_len = max(20, _snap(int(item.get("stub_len", 30)), grid))
    stagger_step = max(0, _snap(int(item.get("stagger_step", 0)), grid))
    merge_rails = bool(item.get("merge_rails", True))
    skip_pins = {str(p) for p in item.get("skip_pins", [])}
    skip_nets = {str(n) for n in item.get("skip_nets", [])}
    port_nets = {str(n) for n in item.get("port_nets", [])}
    label_nets = {str(n) for n in item.get("label_nets", [])}
    label_all_signals = bool(item.get("label_all_signals", False))
    dual_side_net_labels = bool(item.get("dual_side_net_labels", ctx.dual_side_net_labels))
    pin_port_kinds = {str(k): str(v) for k, v in (item.get("pin_port_kinds") or {}).items()}
    rail_dirs = {str(k): str(v).lower() for k, v in (item.get("rail_dirs") or {}).items()}

    ic_body = pg.body_world(cx, cy, rot)
    pin_tips: dict[str, tuple[int | float, int | float]] = {
        pn: pg.pin_world(pn, cx, cy, rot) for pn in pg.pin_order
    }
    pin_dirs: dict[str, tuple[int, int]] = {
        pn: pg.pin_outward(pn, rot) for pn in pg.pin_order
    }

    handled_pins: set[str] = set(skip_pins)
    for pn, p in pg.pins.items():
        if _is_nc(p.net) or p.net in skip_nets:
            handled_pins.add(pn)

    # Detect dual-row opposite-side shared signal nets (e.g. Type-C 24P A6/B6 DP, ESD5304D I/O<->NC)
    # so both left and right pins exit cleanly outward via short semantic net labels (ZERO wrap-around loops!).
    opposite_side_shared_nets: set[str] = set()
    if dual_side_net_labels:
        left_sig_nets = {
            pg.pins[p].net
            for p in pg.pin_order
            if p not in handled_pins
            and pin_dirs[p][0] < 0
            and not _is_nc(pg.pins[p].net)
            and not ctx.is_rail(pg.pins[p].net)
        }
        right_sig_nets = {
            pg.pins[p].net
            for p in pg.pin_order
            if p not in handled_pins
            and pin_dirs[p][0] > 0
            and not _is_nc(pg.pins[p].net)
            and not ctx.is_rail(pg.pins[p].net)
        }
        opposite_side_shared_nets = left_sig_nets & right_sig_nets
        if opposite_side_shared_nets or (len(left_sig_nets) >= 3 and len(right_sig_nets) >= 3):
            draft.dual_side_parts.add(ref)

    def _resolve_att_pin(att: dict[str, Any], key: str = "pin") -> str:
        if key in att:
            pn = str(att[key])
            if pn not in pg.pins:
                raise ValueError(f"ic_fanout attachment on {ref}: unknown pin {pn!r}")
            return pn
        if "net" in att:
            target = str(att["net"])
            matches = [pn for pn in pg.pin_order if pg.pins[pn].net == target]
            if not matches:
                raise ValueError(f"ic_fanout attachment on {ref}: no pin carries net {target!r}")
            return matches[0]
        raise ValueError(f"ic_fanout attachment on {ref} must specify 'pin' or 'net'")

    # Pass A: Process explicit local attachments (`bridge`, `series`, `shunt`, `pull`)
    attachments: list[dict[str, Any]] = list(item.get("attachments", []))
    # Track next monotonic X lane per (side_x, dir_y) for auto-staggered shunts
    shunt_lane_x: dict[tuple[int, str], int] = {}

    # 1) `bridge` first (e.g. bootstrap cap between BOOT and SW, keeping shared pins open for series)
    for att in attachments:
        if str(att.get("kind", "")).lower() != "bridge":
            continue
        bref = str(att["ref"])
        if bref not in ctx.geoms:
            raise ValueError(f"ic_fanout bridge unknown ref: {bref!r}")
        pa = _resolve_att_pin(att, "pin_a")
        pb = _resolve_att_pin(att, "pin_b")
        na, nb = pg.pins[pa].net, pg.pins[pb].net
        ta, tb = pin_tips[pa], pin_tips[pb]
        da, db = pin_dirs[pa], pin_dirs[pb]
        route_side = str(att.get("route", "below")).lower()
        clr = max(30, _snap(int(att.get("clearance", 40)), grid))
        bpg = ctx.geoms[bref]
        if route_side in {"below", "above"}:
            # Order left->right by pin X
            if ta[0] <= tb[0]:
                l_net, r_net, l_tip, r_tip, l_dir, r_dir = na, nb, ta, tb, da, db
            else:
                l_net, r_net, l_tip, r_tip, l_dir, r_dir = nb, na, tb, ta, db, da
            brot, blp, brp = orient_2pin(bpg, "H", l_net, r_net)
            by = _floor_grid(min(ic_body[1], ta[1], tb[1]) - clr, grid) if route_side == "below" else _ceil_grid(max(ic_body[3], ta[1], tb[1]) + clr, grid)
            bcx_raw = _snap(0.5 * (l_tip[0] + r_tip[0]), grid)
            bcx, bcy = align_origin_for_pins(bpg, bcx_raw, by, brot, grid)
            bl_tip = bpg.pin_world(blp, bcx, bcy, brot)
            br_tip = bpg.pin_world(brp, bcx, bcy, brot)
            draft.add_part(bref, bcx, bcy, brot)
            draft.wired_pins.update({(bref, blp), (bref, brp), (ref, pa), (ref, pb)})
            # Clean outward stub then drop/rise to bridge Y; leave an inner 20-unit lane if another
            # non-NC pin sits on the same side between this bridge pin and `bcy` (e.g. TPS54360 GND pin 9 above SW pin 8)
            def _bridge_turn_x(
                tip_pt: tuple[int | float, int | float],
                s_dir: tuple[int, int],
                p_id_self: str,
                bridge_y: int | float = bcy,
            ) -> int | float:
                if s_dir[0] == 0:
                    return tip_pt[0]
                ylo_b, yhi_b = min(tip_pt[1], bridge_y), max(tip_pt[1], bridge_y)
                has_intervening = any(
                    opn != p_id_self
                    and not _is_nc(pg.pins[opn].net)
                    and pin_dirs[opn] == s_dir
                    and ylo_b + 0.5 < pin_tips[opn][1] < yhi_b - 0.5
                    for opn in pg.pin_order
                )
                step_x = 40 if has_intervening else 20
                return _snap(tip_pt[0] + s_dir[0] * step_x, grid)

            l_pid = pa if ta[0] <= tb[0] else pb
            r_pid = pb if ta[0] <= tb[0] else pa
            lx_turn = _bridge_turn_x(l_tip, l_dir, l_pid)
            rx_turn = _bridge_turn_x(r_tip, r_dir, r_pid)
            draft.add_wire(l_net, [l_tip, (lx_turn, l_tip[1]), (lx_turn, bcy), bl_tip])
            draft.add_wire(r_net, [r_tip, (rx_turn, r_tip[1]), (rx_turn, bcy), br_tip])
            # Mark pin as handled ONLY if no other attachment uses it and it's internal-only
            other_att_pins = {
                str(a.get("pin")) for a in attachments if str(a.get("kind", "")).lower() != "bridge" and "pin" in a
            }
            for p_id, p_net in ((pa, na), (pb, nb)):
                if p_id not in other_att_pins and not ctx.needs_port(p_net) and not ctx.is_rail(p_net):
                    handled_pins.add(p_id)
        else:
            # Left/right vertical bridge
            if ta[1] >= tb[1]:
                t_net, b_net, t_tip, b_tip = na, nb, ta, tb
            else:
                t_net, b_net, t_tip, b_tip = nb, na, tb, ta
            brot, btp, bbp = orient_2pin(bpg, "V", t_net, b_net)
            bx = _floor_grid(min(ic_body[0], ta[0], tb[0]) - clr, grid) if route_side == "left" else _ceil_grid(max(ic_body[2], ta[0], tb[0]) + clr, grid)
            bcy_raw = _snap(0.5 * (t_tip[1] + b_tip[1]), grid)
            bcx, bcy = align_origin_for_pins(bpg, bx, bcy_raw, brot, grid)
            bt_tip = bpg.pin_world(btp, bcx, bcy, brot)
            bb_tip = bpg.pin_world(bbp, bcx, bcy, brot)
            draft.add_part(bref, bcx, bcy, brot)
            draft.wired_pins.update({(bref, btp), (bref, bbp), (ref, pa), (ref, pb)})
            draft.add_wire(t_net, [t_tip, (bcx, t_tip[1]), bt_tip])
            draft.add_wire(b_net, [b_tip, (bcx, b_tip[1]), bb_tip])
            for p_id, p_net in ((pa, na), (pb, nb)):
                if not ctx.needs_port(p_net) and not ctx.is_rail(p_net):
                    handled_pins.add(p_id)

    # 2) `series`, `shunt`, and `pull` attachments in declared order (so earlier attachment wires
    #    are visible to later `_attach_terminal` calls for obstacle-free flag/port placement)
    for att in attachments:
        att_kind = str(att.get("kind", "")).lower()
        if att_kind == "bridge":
            continue
        if att_kind == "series":
            sref = str(att["ref"])
            if sref not in ctx.geoms:
                raise ValueError(f"ic_fanout series unknown ref: {sref!r}")
            pn = _resolve_att_pin(att)
            in_net = pg.pins[pn].net
            spg = ctx.geoms[sref]
            if len(spg.pins) != 2:
                raise ValueError(f"ic_fanout series ref {sref!r} must be 2-pin")
            out_net = str(att.get("out_net") or next(p.net for p in spg.pins.values() if p.net != in_net))
            tip = pin_tips[pn]
            sx, _sy = pin_dirs[pn]
            if sx == 0:
                sx = 1
            dx_out = max(40, _snap(int(att.get("dx", 50)), grid))
            dy_out = _snap(int(att.get("dy", 0)), grid)
            # Leftward series puts out_net on left, in_net on right; rightward puts in_net on left, out_net on right
            if sx > 0:
                srot, in_p, out_p = orient_2pin(spg, "H", in_net, out_net)
            else:
                srot, out_p, in_p = orient_2pin(spg, "H", out_net, in_net)
            target_y = _snap(tip[1] + dy_out, grid)
            in_lx, _ = rot_xy(spg.pins[in_p].lx, spg.pins[in_p].ly, srot)
            scx_raw = _snap(tip[0] + sx * dx_out - in_lx, grid)
            scx, scy = align_origin_for_pins(spg, scx_raw, target_y, srot, grid)
            in_tip = spg.pin_world(in_p, scx, scy, srot)
            out_tip = spg.pin_world(out_p, scx, scy, srot)
            draft.add_part(sref, scx, scy, srot)
            draft.wired_pins.update({(sref, in_p), (sref, out_p), (ref, pn)})
            handled_pins.add(pn)
            if abs(in_tip[1] - tip[1]) < 1e-4:
                draft.add_wire(in_net, [tip, in_tip])
            else:
                mid_x = _snap(tip[0] + sx * 20, grid)
                draft.add_wire(in_net, [tip, (mid_x, tip[1]), (mid_x, in_tip[1]), in_tip])

            # Optional shunts hanging off `out_net` (e.g. L1 -> C5, C6 -> GND)
            shunts = list(att.get("shunts", []))
            cur_end = out_tip
            if shunts:
                tap_x = _snap(out_tip[0] + sx * 30, grid)
                bus_xs: list[int | float] = [out_tip[0]]
                rail_groups: dict[tuple[str, str], list[tuple[int, int | float]]] = defaultdict(list)
                for s_idx, sh in enumerate(shunts):
                    sh_ref = str(sh["ref"])
                    sh_to = str(sh.get("to", "GND"))
                    sh_dir = str(sh.get("dir", "down" if ctx.is_gnd(sh_to) else "up")).lower()
                    sh_dx = max(60, _snap(int(sh.get("dx", 70)), grid))
                    if s_idx > 0:
                        tap_x = _snap(tap_x + sx * sh_dx, grid)
                    sh_pg = ctx.geoms[sh_ref]
                    if sh_dir == "down":
                        sh_rot, tp, bp = orient_2pin(sh_pg, "V", out_net, sh_to)
                        sh_y = _snap(out_tip[1] - 50, grid)
                        shx, shy = align_origin_for_pins(sh_pg, tap_x, sh_y, sh_rot, grid)
                        st, sb = sh_pg.pin_world(tp, shx, shy, sh_rot), sh_pg.pin_world(bp, shx, shy, sh_rot)
                        draft.add_part(sh_ref, shx, shy, sh_rot)
                        draft.wired_pins.update({(sh_ref, tp), (sh_ref, bp)})
                        draft.add_wire(out_net, [(st[0], out_tip[1]), st])
                        bus_xs.append(st[0])
                        rail_groups[(sh_to, "down")].append((int(sb[0]), sb[1]))
                    else:
                        sh_rot, tp, bp = orient_2pin(sh_pg, "V", sh_to, out_net)
                        sh_y = _snap(out_tip[1] + 50, grid)
                        shx, shy = align_origin_for_pins(sh_pg, tap_x, sh_y, sh_rot, grid)
                        st, sb = sh_pg.pin_world(tp, shx, shy, sh_rot), sh_pg.pin_world(bp, shx, shy, sh_rot)
                        draft.add_part(sh_ref, shx, shy, sh_rot)
                        draft.wired_pins.update({(sh_ref, tp), (sh_ref, bp)})
                        draft.add_wire(out_net, [(sb[0], out_tip[1]), sb])
                        bus_xs.append(sb[0])
                        rail_groups[(sh_to, "up")].append((int(st[0]), st[1]))
                bxs = sorted(set(bus_xs))
                for a, b in zip(bxs, bxs[1:], strict=False):
                    draft.add_wire(out_net, [(a, out_tip[1]), (b, out_tip[1])])
                cur_end = (bxs[-1] if sx > 0 else bxs[0], out_tip[1])
                for (rnet, rdir), bpts in rail_groups.items():
                    bpts_s = sorted(bpts, key=lambda t: t[0])
                    yr = _floor_grid(min(p[1] for p in bpts_s) - 20, grid) if rdir == "down" else _ceil_grid(max(p[1] for p in bpts_s) + 20, grid)
                    rxs = sorted({p[0] for p in bpts_s})
                    for bx, by in bpts_s:
                        draft.add_wire(rnet, [(bx, by), (bx, yr)])
                    for a, b in zip(rxs, rxs[1:], strict=False):
                        draft.add_wire(rnet, [(a, yr), (b, yr)])
                    fx = rxs[len(rxs) // 2]
                    fy = yr - 20 if rdir == "down" else yr + 20
                    draft.add_wire(rnet, [(fx, yr), (fx, fy)])
                    draft.add_flag(rnet, fx, fy, ctx.rail_flag_kind(rnet))

            out_mode = str(att.get("out_terminal", "auto"))
            if out_mode != "none":
                _attach_terminal(
                    draft,
                    ctx,
                    out_net,
                    cur_end,
                    (sx, 0),
                    mode=out_mode,
                    port_kind=str(att.get("out_port_kind", "OUT" if sx > 0 else "IN")),
                    stub_len=30 if shunts else 20,
                )
            continue

        if att_kind in {"shunt", "pull"}:
            sref = str(att["ref"])
            if sref not in ctx.geoms:
                raise ValueError(f"ic_fanout {att_kind} unknown ref: {sref!r}")
            pn = _resolve_att_pin(att)
            pnet = pg.pins[pn].net
            to_net = str(att.get("to") or next(p.net for p in ctx.geoms[sref].pins.values() if p.net != pnet))
            sdir = str(att.get("dir", "down" if ctx.is_gnd(to_net) else "up")).lower()
            tip = pin_tips[pn]
            sx, _ = pin_dirs[pn]
            if sx == 0:
                sx = 1
            spg = ctx.geoms[sref]

            if "dx" in att:
                tap_x = _snap(tip[0] + sx * int(att["dx"]), grid)
            else:
                prev_lane = shunt_lane_x.get((sx, sdir))
                # Left-side vertical parts place Designator/Value to the RIGHT, so leave >=80 clear of IC pins/rails
                init_dx = 80 if sx < 0 else 50
                tap_x = _snap(tip[0] + sx * init_dx, grid) if prev_lane is None else _snap(prev_lane + sx * 70, grid)
                shunt_lane_x[(sx, sdir)] = tap_x

            dy_off = _snap(int(att.get("dy", 0)), grid)
            if sdir == "down":
                srot, tp, bp = orient_2pin(spg, "V", pnet, to_net)
                sy = _snap(tip[1] - 50 + dy_off, grid)
                scx, scy = align_origin_for_pins(spg, tap_x, sy, srot, grid)
                t_tip = spg.pin_world(tp, scx, scy, srot)
                b_tip = spg.pin_world(bp, scx, scy, srot)
                draft.add_part(sref, scx, scy, srot)
                draft.wired_pins.update({(sref, tp), (sref, bp), (ref, pn)})
                draft.add_wire(pnet, [tip, (t_tip[0], tip[1]), t_tip])
                fy = _floor_grid(b_tip[1] - 20, grid)
                if ctx.is_rail(to_net):
                    fkind_sh = ctx.rail_flag_kind(to_net)
                    if fkind_sh == "up":
                        fx = _snap(b_tip[0] + sx * 20, grid)
                        draft.add_wire(to_net, [b_tip, (b_tip[0], fy), (fx, fy)])
                        draft.add_flag(to_net, fx, fy, fkind_sh)
                    else:
                        draft.add_wire(to_net, [b_tip, (b_tip[0], fy)])
                        draft.add_flag(to_net, b_tip[0], fy, fkind_sh)
                else:
                    draft.add_wire(to_net, [b_tip, (b_tip[0], fy)])
                    _attach_terminal(draft, ctx, to_net, (b_tip[0], fy), (sx, 0), mode="auto")
            else:
                srot, tp, bp = orient_2pin(spg, "V", to_net, pnet)
                sy = _snap(tip[1] + 50 + dy_off, grid)
                scx, scy = align_origin_for_pins(spg, tap_x, sy, srot, grid)
                t_tip = spg.pin_world(tp, scx, scy, srot)
                b_tip = spg.pin_world(bp, scx, scy, srot)
                draft.add_part(sref, scx, scy, srot)
                draft.wired_pins.update({(sref, tp), (sref, bp), (ref, pn)})
                draft.add_wire(pnet, [tip, (b_tip[0], tip[1]), b_tip])
                fy = _ceil_grid(t_tip[1] + 20, grid)
                if ctx.is_rail(to_net):
                    fkind_sh = ctx.rail_flag_kind(to_net)
                    if fkind_sh == "down":
                        # Step LEFT (-20) away from the vertical 2-pin part's right-side Designator/Value text
                        fx = _snap(t_tip[0] - 20, grid)
                        draft.add_wire(to_net, [t_tip, (t_tip[0], fy), (fx, fy)])
                        draft.add_flag(to_net, fx, fy, fkind_sh)
                    else:
                        draft.add_wire(to_net, [t_tip, (t_tip[0], fy)])
                        draft.add_flag(to_net, t_tip[0], fy, fkind_sh)
                else:
                    draft.add_wire(to_net, [t_tip, (t_tip[0], fy)])
                    _attach_terminal(draft, ctx, to_net, (t_tip[0], fy), (sx, 0), mode="auto")

            if att_kind == "pull" and bool(att.get("continue_out", True)):
                svb = spg.visual_bbox(scx, scy, srot)
                cont_x = _ceil_grid(max(tap_x + 40, svb[2] + 20), grid) if sx > 0 else _floor_grid(min(tap_x - 40, svb[0] - 20), grid)
                draft.add_wire(pnet, [(tap_x, tip[1]), (cont_x, tip[1])])
                out_mode = str(att.get("out_terminal", "auto"))
                _attach_terminal(
                    draft,
                    ctx,
                    pnet,
                    (cont_x, tip[1]),
                    (sx, 0),
                    mode=out_mode,
                    port_kind=pin_port_kinds.get(pn, pin_port_kinds.get(pnet, "BI")),
                )
            handled_pins.add(pn)
            continue

        raise ValueError(f"Unknown ic_fanout attachment kind on {ref}: {att_kind!r}")

    # Pass B: Group remaining pins by side for contiguous rail merging + clean signal stubs
    by_side: dict[tuple[int, int], list[str]] = defaultdict(list)
    for pn in pg.pin_order:
        if pn in handled_pins:
            continue
        by_side[pin_dirs[pn]].append(pn)

    for sdir, pns in by_side.items():
        sx, sy = sdir
        # Order pins along the side axis (bottom->top for L/R; left->right for U/D)
        if sx != 0:
            pns_ordered = sorted(pns, key=lambda p: (pin_tips[p][1], p))
            all_side_wired_ys = sorted(
                pin_tips[p][1] for p in pg.pin_order if pin_dirs[p] == sdir and not _is_nc(pg.pins[p].net)
            )
        else:
            pns_ordered = sorted(pns, key=lambda p: (pin_tips[p][0], p))
            all_side_wired_ys = []

        # Partition remaining rail pins into contiguous clusters (never bridge over a foreign-net pin!)
        used_in_rail: set[str] = set()
        if merge_rails and sx != 0:
            # Build ordered list of ALL non-NC pins on this side to check contiguity
            side_all = sorted(
                [p for p in pg.pin_order if pin_dirs[p] == sdir and not _is_nc(pg.pins[p].net)],
                key=lambda p: pin_tips[p][1],
            )
            clusters: list[tuple[str, list[str]]] = []
            cur_net: str | None = None
            cur_list: list[str] = []
            for p in side_all:
                pnet = pg.pins[p].net
                if p not in handled_pins and ctx.is_rail(pnet):
                    if pnet == cur_net:
                        cur_list.append(p)
                    else:
                        if cur_list and cur_net is not None:
                            clusters.append((cur_net, cur_list))
                        cur_net = pnet
                        cur_list = [p]
                else:
                    if cur_list and cur_net is not None:
                        clusters.append((cur_net, cur_list))
                    cur_net = None
                    cur_list = []
            if cur_list and cur_net is not None:
                clusters.append((cur_net, cur_list))

            for rnet, cpns in clusters:
                fkind = ctx.rail_flag_kind(rnet)
                x_pin = pin_tips[cpns[0]][0]
                ys_c = [pin_tips[p][1] for p in cpns]
                y_lo, y_hi = min(ys_c), max(ys_c)
                has_above = any(y > y_hi + 0.5 for y in all_side_wired_ys)
                has_below = any(y < y_lo - 0.5 for y in all_side_wired_ys)

                pref_dir = rail_dirs.get(rnet, "")
                dvb = draft.visual_bbox(ctx.geoms)
                existing_segs = _wire_segments(draft)

                def _bar_segments_ok(
                    cx_bar: int,
                    _cpns: list[str] = cpns,
                    _rnet: str = rnet,
                    _y_lo: float = y_lo,
                    _y_hi: float = y_hi,
                    _segs: list[tuple[str, float, float, float, float]] = existing_segs,
                ) -> bool:
                    for _wn, wx1, wy1, wx2, wy2 in _segs:
                        if _wn == _rnet:
                            continue
                        if len(_cpns) >= 2 and (
                            _segs_overlap_or_touch(cx_bar, _y_lo, cx_bar, _y_hi, wx1, wy1, wx2, wy2)
                            or _segs_properly_cross(cx_bar, _y_lo, cx_bar, _y_hi, wx1, wy1, wx2, wy2)
                        ):
                            return False
                        for p in _cpns:
                            pt = pin_tips[p]
                            if _segs_overlap_or_touch(pt[0], pt[1], cx_bar, pt[1], wx1, wy1, wx2, wy2) or _segs_properly_cross(
                                pt[0], pt[1], cx_bar, pt[1], wx1, wy1, wx2, wy2
                            ):
                                return False
                    return True

                chosen_bar_x: int | None = None
                chosen_flag: tuple[tuple[int | float, int | float], list[tuple[int | float, int | float]]] | None = None
                fallback_bar_x: int | None = None
                fallback_flag: tuple[tuple[int | float, int | float], list[tuple[int | float, int | float]]] | None = None

                # Try clean top/bottom vertical escapes across ALL cand_dx BEFORE falling back to
                # horizontal sideways extensions (which can intrude into sibling signal-pin zones).
                pass_modes = ("preferred", "vertical_escape", "side_ext") if pref_dir in ("up", "down") else ("vertical_escape", "side_ext")
                for pass_mode in pass_modes:
                    for cand_dx in (20, 30, 40, 50, 60, 70, 80, 90, 100, 110, 120, 140):
                        cx_bar = _snap(x_pin + sx * cand_dx, grid)
                        if not _bar_segments_ok(cx_bar):
                            continue
                        # Prepend bar + pin-stub segments into full_pts so `_flag_slot_clear` validates the entire escape path!
                        bar_prefix: list[tuple[int | float, int | float]] = []
                        if len(cpns) >= 2:
                            bar_prefix = [(cx_bar, y_lo), (cx_bar, y_hi)]
                        pref_cands: list[tuple[tuple[int | float, int | float], list[tuple[int | float, int | float]]]] = []
                        vert_cands: list[tuple[tuple[int | float, int | float], list[tuple[int | float, int | float]]]] = []
                        side_cands: list[tuple[tuple[int | float, int | float], list[tuple[int | float, int | float]]]] = []
                        if fkind == "down" and (pref_dir == "up" or (not has_above and has_below)):
                            target_list = pref_cands if pref_dir == "up" else vert_cands
                            for top_clr in (40, 50, 60, 70, 20, 30):
                                fy = _ceil_grid(max(y_hi + top_clr, ic_body[3] + (30 if top_clr >= 40 else 20)), grid)
                                for side_sign in (1, -1):
                                    fx = _snap(cx_bar + sx * side_sign * 20, grid)
                                    target_list.append(((fx, fy), [(cx_bar, y_hi), (cx_bar, fy), (fx, fy)]))
                        if fkind == "up" and (pref_dir == "down" or (not has_below and has_above)):
                            target_list = pref_cands if pref_dir == "down" else vert_cands
                            for bot_clr in (40, 50, 60, 70, 20, 30):
                                fy = _floor_grid(min(y_lo - bot_clr, ic_body[1] - (30 if bot_clr >= 40 else 20)), grid)
                                for side_sign in (1, -1):
                                    fx = _snap(cx_bar + sx * side_sign * 20, grid)
                                    target_list.append(((fx, fy), [(cx_bar, y_lo), (cx_bar, fy), (fx, fy)]))
                        if (pref_dir == "up" and fkind == "up") or (fkind == "up" and not has_above and pref_dir != "down"):
                            target_list = pref_cands if pref_dir == "up" else vert_cands
                            for step in (20, 30, 40, 50, 60):
                                fy = _ceil_grid(max(y_hi + step, ic_body[3] + 20 if not has_above else y_hi + step), grid)
                                target_list.append(((cx_bar, fy), [(cx_bar, y_hi), (cx_bar, fy)]))
                        if (pref_dir == "down" and fkind == "down") or (fkind == "down" and not has_below and pref_dir != "up"):
                            target_list = pref_cands if pref_dir == "down" else vert_cands
                            for step in (20, 30, 40, 50, 60):
                                fy = _floor_grid(min(y_lo - step, ic_body[1] - 20 if not has_below else y_lo - step), grid)
                                target_list.append(((cx_bar, fy), [(cx_bar, y_lo), (cx_bar, fy)]))
                        _up_esc_cands: list[tuple[tuple[int | float, int | float], list[tuple[int | float, int | float]]]] = []
                        for y_esc in (
                            _ceil_grid(max(dvb[3], ic_body[3]) + 30, grid),
                            _ceil_grid(max(dvb[3], ic_body[3]) + 50, grid),
                            _ceil_grid(max(dvb[3], ic_body[3]) + 70, grid),
                        ):
                            for jx in (20, 30, 40, 0, -20) if fkind == "down" else (0, 20, 30, 40, -20):
                                fx = _snap(cx_bar + sx * jx, grid)
                                pts = [(cx_bar, y_hi), (cx_bar, y_esc)] if jx == 0 else [(cx_bar, y_hi), (cx_bar, y_esc), (fx, y_esc)]
                                _up_esc_cands.append(((fx, y_esc), pts))
                        _dn_esc_cands: list[tuple[tuple[int | float, int | float], list[tuple[int | float, int | float]]]] = []
                        for y_esc in (
                            _floor_grid(min(dvb[1], ic_body[1]) - 30, grid),
                            _floor_grid(min(dvb[1], ic_body[1]) - 50, grid),
                            _floor_grid(min(dvb[1], ic_body[1]) - 70, grid),
                        ):
                            for jx in (20, 30, 40, 0, -20) if fkind == "up" else (0, 20, 30, 40, -20):
                                fx = _snap(cx_bar + sx * jx, grid)
                                pts = [(cx_bar, y_lo), (cx_bar, y_esc)] if jx == 0 else [(cx_bar, y_lo), (cx_bar, y_esc), (fx, y_esc)]
                                _dn_esc_cands.append(((fx, y_esc), pts))
                        if pref_dir == "up":
                            pref_cands.extend(_up_esc_cands)
                            vert_cands.extend(_dn_esc_cands)
                        elif pref_dir == "down":
                            pref_cands.extend(_dn_esc_cands)
                            vert_cands.extend(_up_esc_cands)
                        else:
                            vert_cands.extend(_dn_esc_cands)
                            vert_cands.extend(_up_esc_cands)
                        exit_y = y_hi if fkind == "up" else y_lo
                        dy_f = 20 if fkind == "up" else -20
                        for ext in (20, 30, 40, 60, 80, 100, 120):
                            fx = _snap(cx_bar + sx * ext, grid)
                            side_cands.append(((fx, exit_y + dy_f), [(cx_bar, exit_y), (fx, exit_y), (fx, exit_y + dy_f)]))
                            side_cands.append(((fx, exit_y), [(cx_bar, exit_y), (fx, exit_y)]))

                        flag_cands = (
                            pref_cands
                            if pass_mode == "preferred"
                            else (vert_cands if pass_mode == "vertical_escape" else side_cands)
                        )
                        for cand in flag_cands:
                            (fx, fy), fpts = cand
                            check_pts = [*bar_prefix, *fpts] if bar_prefix else fpts
                            if _flag_slot_clear(draft, ctx.geoms, rnet, fx, fy, fkind, check_pts):
                                chosen_bar_x = cx_bar
                                chosen_flag = cand
                                break
                            if fallback_flag is None:
                                hb, lb, pz, fpts_obs, fwires = _collect_block_obstacles(draft, ctx.geoms, rnet)
                                ok_fb, _c_fb = _eval_path_cost(check_pts, hb, lb, pz, fpts_obs, fwires)
                                if ok_fb:
                                    fallback_bar_x = cx_bar
                                    fallback_flag = cand
                        if chosen_bar_x is not None:
                            break
                    if chosen_bar_x is not None:
                        break

                x_bar = chosen_bar_x if chosen_bar_x is not None else (fallback_bar_x if fallback_bar_x is not None else _snap(x_pin + sx * 20, grid))
                for p in cpns:
                    pt = pin_tips[p]
                    draft.add_wire(rnet, [pt, (x_bar, pt[1])])
                    draft.wired_pins.add((ref, p))
                    used_in_rail.add(p)
                for ya, yb in zip(sorted(ys_c), sorted(ys_c)[1:], strict=False):
                    draft.add_wire(rnet, [(x_bar, ya), (x_bar, yb)])
                if chosen_flag is not None:
                    (fx, fy), fpts = chosen_flag
                    draft.add_wire(rnet, fpts)
                    draft.add_flag(rnet, fx, fy, fkind)
                elif fallback_flag is not None:
                    (fx, fy), fpts = fallback_flag
                    draft.add_wire(rnet, fpts)
                    draft.add_flag(rnet, fx, fy, fkind)

        # Merge contiguous same-rail pins on TOP/BOTTOM sides (sy != 0, e.g. TF-01A shield GND, SRV05-4)
        if merge_rails and sy != 0 and sx == 0:
            side_all_tb = sorted(
                [p for p in pg.pin_order if pin_dirs[p] == sdir and not _is_nc(pg.pins[p].net)],
                key=lambda p: pin_tips[p][0],
            )
            tb_clusters: list[tuple[str, list[str]]] = []
            cur_net_tb: str | None = None
            cur_list_tb: list[str] = []
            for p in side_all_tb:
                pnet = pg.pins[p].net
                if p not in handled_pins and ctx.is_rail(pnet):
                    if pnet == cur_net_tb:
                        cur_list_tb.append(p)
                    else:
                        if cur_list_tb and cur_net_tb is not None:
                            tb_clusters.append((cur_net_tb, cur_list_tb))
                        cur_net_tb = pnet
                        cur_list_tb = [p]
                else:
                    if cur_list_tb and cur_net_tb is not None:
                        tb_clusters.append((cur_net_tb, cur_list_tb))
                    cur_net_tb = None
                    cur_list_tb = []
            if cur_list_tb and cur_net_tb is not None:
                tb_clusters.append((cur_net_tb, cur_list_tb))

            for rnet, cpns in tb_clusters:
                if len(cpns) < 2:
                    continue
                fkind = ctx.rail_flag_kind(rnet)
                y_pin = pin_tips[cpns[0]][1]
                xs_c = [pin_tips[p][0] for p in cpns]
                x_lo, x_hi = min(xs_c), max(xs_c)
                y_bar = _snap(y_pin + sy * 20, grid)
                for p in cpns:
                    pt = pin_tips[p]
                    draft.add_wire(rnet, [pt, (pt[0], y_bar)])
                    draft.wired_pins.add((ref, p))
                    used_in_rail.add(p)
                for xa, xb in zip(sorted(xs_c), sorted(xs_c)[1:], strict=False):
                    draft.add_wire(rnet, [(xa, y_bar), (xb, y_bar)])
                fx_mid = _snap(0.5 * (x_lo + x_hi), grid)
                if (sy > 0 and fkind == "up") or (sy < 0 and fkind == "down"):
                    fy_end = _snap(y_bar + sy * 20, grid)
                    draft.add_wire(rnet, [(fx_mid, y_bar), (fx_mid, fy_end)])
                    draft.add_flag(rnet, fx_mid, fy_end, fkind)
                else:
                    # Opposite flag direction (e.g. top-edge GND shield on TF-01A): step out sideways cleanly
                    _attach_terminal(draft, ctx, rnet, (x_hi, y_bar), (1, 0), mode="flag", stub_len=20)

        # Remaining pins on this side (signal pins & unmerged rails)
        if sy != 0 and sx == 0:
            # Handle any remaining single-pin rails on this top/bottom edge first
            tb_term_pins: list[tuple[str, str]] = []
            for pn in pns_ordered:
                if pn in used_in_rail:
                    continue
                pnet = pg.pins[pn].net
                tip = pin_tips[pn]
                if ctx.is_rail(pnet):
                    _attach_terminal(draft, ctx, pnet, tip, sdir, mode="flag", stub_len=stub_len)
                    draft.wired_pins.add((ref, pn))
                elif pnet in port_nets or ctx.needs_port(pnet):
                    tb_term_pins.append((pn, "port"))
                elif label_all_signals or pnet in label_nets or ctx.needs_net_label(pnet) or pnet in opposite_side_shared_nets:
                    tb_term_pins.append((pn, "net_label"))

            # Split-middle outer-to-inner staircase fanout for >= 2 top/bottom signal pins:
            # left half fans left (outermost bends earliest), right half fans right -> zero crossings!
            if len(tb_term_pins) >= 2:
                mid = len(tb_term_pins) // 2
                left_grp = tb_term_pins[:mid]
                right_grp = list(reversed(tb_term_pins[mid:]))
                groups_dir: list[tuple[list[tuple[str, str]], int]] = [(left_grp, -1), (right_grp, 1)]
                for grp, hdir in groups_dir:
                    if not grp:
                        continue
                    base_x = (
                        _floor_grid(min(ic_body[0], pin_tips[grp[0][0]][0]) - max(20, _snap(stub_len, grid)), grid)
                        if hdir < 0
                        else _ceil_grid(max(ic_body[2], pin_tips[grp[0][0]][0]) + max(20, _snap(stub_len, grid)), grid)
                    )
                    prev_vy: int | None = None
                    for rank, (pn, tmode) in enumerate(grp):
                        pnet = pg.pins[pn].net
                        tx, ty = pin_tips[pn]
                        pkind = pin_port_kinds.get(pn, pin_port_kinds.get(pnet, "BI"))
                        min_step = 20 + rank * 20
                        placed_stair = False
                        for extra_step in range(0, 140, 10):
                            vy = _snap(ty + sy * (min_step + extra_step), grid)
                            if prev_vy is not None and sy * (vy - prev_vy) < 18:
                                continue
                            for x_shift in (0, 20, 40, 60, 80):
                                px = _snap(base_x + hdir * x_shift, grid)
                                if hdir * (px - tx) < 15:
                                    px = _snap(tx + hdir * (20 + x_shift), grid)
                                pts_st = [(tx, ty), (tx, vy), (px, vy)]
                                slot_ok = (
                                    _net_label_slot_clear(draft, ctx.geoms, pnet, (tx, vy), (px, vy), (hdir, 0), pts_st)
                                    if tmode == "net_label"
                                    else _port_slot_clear(draft, ctx.geoms, pnet, px, vy, (hdir, 0), pts_st)
                                )
                                if slot_ok:
                                    draft.add_wire(pnet, pts_st)
                                    if tmode == "net_label":
                                        draft.add_labeled_stub(pnet, (tx, vy), (px, vy), (hdir, 0))
                                    else:
                                        draft.add_port(pnet, px, vy, pkind, (hdir, 0))
                                    draft.wired_pins.add((ref, pn))
                                    prev_vy = vy
                                    placed_stair = True
                                    break
                            if placed_stair:
                                break
                        if not placed_stair:
                            vy = _snap(ty + sy * min_step, grid)
                            if prev_vy is not None and sy * (vy - prev_vy) < 20:
                                vy = _snap(prev_vy + sy * 20, grid)
                            px = base_x if hdir * (base_x - tx) >= 20 else _snap(tx + hdir * 30, grid)
                            draft.add_wire(pnet, [(tx, ty), (tx, vy), (px, vy)])
                            if tmode == "net_label":
                                draft.add_labeled_stub(pnet, (tx, vy), (px, vy), (hdir, 0))
                            else:
                                draft.add_port(pnet, px, vy, pkind, (hdir, 0))
                            draft.wired_pins.add((ref, pn))
                            prev_vy = vy
            elif len(tb_term_pins) == 1:
                pn, tmode = tb_term_pins[0]
                pnet = pg.pins[pn].net
                pkind = pin_port_kinds.get(pn, pin_port_kinds.get(pnet, "BI"))
                _attach_terminal(draft, ctx, pnet, pin_tips[pn], sdir, mode=tmode, port_kind=pkind, stub_len=stub_len)
                draft.wired_pins.add((ref, pn))
        else:
            sig_rank = 0
            for pn in pns_ordered:
                if pn in used_in_rail:
                    continue
                pnet = pg.pins[pn].net
                tip = pin_tips[pn]
                eff_stub = stub_len + (stagger_step if (stagger_step > 0 and (sig_rank % 2 == 1)) else 0)
                if ctx.is_rail(pnet):
                    _attach_terminal(draft, ctx, pnet, tip, sdir, mode="flag", stub_len=stub_len)
                    draft.wired_pins.add((ref, pn))
                elif pnet in port_nets or ctx.needs_port(pnet):
                    pkind = pin_port_kinds.get(pn, pin_port_kinds.get(pnet, "BI"))
                    _attach_terminal(draft, ctx, pnet, tip, sdir, mode="port", port_kind=pkind, stub_len=eff_stub)
                    draft.wired_pins.add((ref, pn))
                    sig_rank += 1
                elif label_all_signals or pnet in label_nets or ctx.needs_net_label(pnet) or pnet in opposite_side_shared_nets:
                    _attach_terminal(draft, ctx, pnet, tip, sdir, mode="net_label", stub_len=eff_stub)
                    draft.wired_pins.add((ref, pn))
                    sig_rank += 1

    return draft


def _compile_esd_column(item: dict[str, Any], ctx: ComposeContext) -> BlockDraft:
    """Textbook independent ESD protection column (`s13` pattern): stacks ESD arrays vertically
    with symmetric dual-side outward short semantic net labels and per-side local GND flags
    (zero wrap-around loops, zero box-border piercings, zero crossings)."""
    grid = ctx.grid
    raw_refs = item.get("refs")
    if raw_refs is None and item.get("ref"):
        raw_refs = [item["ref"]]
    if not isinstance(raw_refs, list) or not raw_refs:
        raise ValueError("esd_column requires a non-empty 'refs' list (or 'ref')")
    refs = [str(r) for r in raw_refs]
    for r in refs:
        if r not in ctx.geoms:
            raise ValueError(f"esd_column unknown part ref: {r!r}")

    stub_len = max(20, _snap(int(item.get("stub_len", 30)), grid))
    stagger_step = max(0, _snap(int(item.get("stagger_step", 0)), grid))
    gap_y = max(20, _snap(int(item.get("gap_y", 40)), grid))
    pitch_y = _snap(int(item["pitch_y"]), grid) if item.get("pitch_y") is not None else None
    default_rot = int(item.get("rotation", 0))
    rot_map = {str(k): int(v) for k, v in (item.get("rotations") or {}).items()}
    label_all_signals = bool(item.get("label_all_signals", True))
    port_nets = list(item.get("port_nets", []))
    label_nets = list(item.get("label_nets", []))
    skip_pins = list(item.get("skip_pins", []))
    skip_nets = list(item.get("skip_nets", []))
    rail_dirs = dict(item.get("rail_dirs") or {})
    if "GND" not in rail_dirs:
        rail_dirs["GND"] = "down"

    draft = BlockDraft(block_idx=-1, sheet=1, title=str(item.get("title", "esd_column")))
    prev_bottom_y: float | None = None
    prev_origin_y: int | None = None
    for idx_e, ref in enumerate(refs):
        sub_spec: dict[str, Any] = {
            "type": "ic_fanout",
            "ref": ref,
            "rotation": rot_map.get(ref, default_rot),
            "stub_len": stub_len,
            "stagger_step": stagger_step,
            "merge_rails": bool(item.get("merge_rails", True)),
            "dual_side_net_labels": True,
            "label_all_signals": label_all_signals,
            "port_nets": port_nets,
            "label_nets": label_nets,
            "skip_pins": skip_pins,
            "skip_nets": skip_nets,
            "rail_dirs": rail_dirs,
        }
        sub = _compile_ic_fanout(sub_spec, ctx)
        sub.dual_side_parts.add(ref)
        svb = sub.visual_bbox(ctx.geoms)
        if idx_e == 0:
            dy = 0
        elif pitch_y is not None and prev_origin_y is not None:
            dy = prev_origin_y - pitch_y
        else:
            assert prev_bottom_y is not None
            dy = _floor_grid(prev_bottom_y - gap_y - svb[3], grid)
        draft.merge_from(sub, 0, dy)
        prev_bottom_y = svb[1] + dy
        prev_origin_y = dy
    return draft


def _compile_butterfly_fanout(item: dict[str, Any], ctx: ComposeContext) -> BlockDraft:
    """Symmetric dual-side butterfly fanout for multi-pin connectors / PHYs / ESDs (`s13` pattern):
    fans left and right pin rows cleanly outward with short semantic net labels (or cross-sheet OPCs)
    and per-side merged power/GND buses so zero concentric wrap-around loops ever form (`G_SCH19 = 0`)."""
    ref = str(item.get("ref") or "").strip()
    if not ref:
        raise ValueError("butterfly_fanout requires 'ref'")
    if ref not in ctx.geoms:
        raise ValueError(f"butterfly_fanout unknown part ref: {ref!r}")
    sub_spec = dict(item)
    sub_spec["type"] = "ic_fanout"
    sub_spec.setdefault("dual_side_net_labels", True)
    sub_spec.setdefault("label_all_signals", True)
    sub_spec.setdefault("merge_rails", True)
    sub_spec.setdefault("stub_len", 30)
    draft = _compile_ic_fanout(sub_spec, ctx)
    draft.dual_side_parts.add(ref)
    return draft


def _compile_place(item: dict[str, Any], ctx: ComposeContext) -> BlockDraft:
    draft = BlockDraft(block_idx=-1, sheet=1, title="place")
    grid = ctx.grid
    ref = str(item["ref"])
    if ref not in ctx.geoms:
        raise ValueError(f"place unknown part ref: {ref!r}")
    pg = ctx.geoms[ref]
    at = item.get("at") or item.get("origin") or [0, 0]
    if "orient" in item:
        ori = item["orient"]
        rot, _pa, _pb = orient_2pin(pg, str(ori["axis"]), str(ori["a"]), str(ori["b"]))
    else:
        rot = int(item.get("rot", item.get("rotation", 0)))
    cx, cy = align_origin_for_pins(pg, int(at[0]), int(at[1]), rot, grid)
    draft.add_part(ref, cx, cy, rot)
    # Optional quick per-pin terminals on placed part
    if item.get("auto_rails"):
        for pn, p in pg.pins.items():
            if ctx.is_rail(p.net):
                tip = pg.pin_world(pn, cx, cy, rot)
                od = pg.pin_outward(pn, rot)
                _attach_terminal(draft, ctx, p.net, tip, od, mode="flag")
                draft.wired_pins.add((ref, pn))
    if item.get("auto_ports") or item.get("auto_terminals"):
        for pn, p in pg.pins.items():
            if ctx.needs_port(p.net):
                tip = pg.pin_world(pn, cx, cy, rot)
                od = pg.pin_outward(pn, rot)
                _attach_terminal(draft, ctx, p.net, tip, od, mode="port")
                draft.wired_pins.add((ref, pn))
            elif ctx.needs_net_label(p.net):
                tip = pg.pin_world(pn, cx, cy, rot)
                od = pg.pin_outward(pn, rot)
                _attach_terminal(draft, ctx, p.net, tip, od, mode="net_label")
                draft.wired_pins.add((ref, pn))
    if item.get("auto_net_labels"):
        for pn, p in pg.pins.items():
            if (ref, pn) not in draft.wired_pins and ctx.needs_net_label(p.net):
                tip = pg.pin_world(pn, cx, cy, rot)
                od = pg.pin_outward(pn, rot)
                _attach_terminal(draft, ctx, p.net, tip, od, mode="net_label")
                draft.wired_pins.add((ref, pn))
    return draft


def _compile_item(item: dict[str, Any], ctx: ComposeContext) -> BlockDraft:
    itype = str(item.get("type", "")).lower().strip()
    if itype == "series_chain":
        return _compile_series_chain(item, ctx)
    if itype in {"cap_comb", "shunt_array"}:
        return _compile_cap_comb(item, ctx)
    if itype == "divider":
        return _compile_divider(item, ctx)
    if itype == "ic_fanout":
        return _compile_ic_fanout(item, ctx)
    if itype == "esd_column":
        return _compile_esd_column(item, ctx)
    if itype == "butterfly_fanout":
        return _compile_butterfly_fanout(item, ctx)
    if itype == "place":
        return _compile_place(item, ctx)
    if itype in {"cell_row", "cell_grid"}:
        return _compile_cell_grid(item, ctx, is_row=(itype == "cell_row"))
    if itype == "group":
        return _compile_subblock_group(item, ctx)
    raise ValueError(
        f"Unknown subcircuit item type {itype!r}; expected one of: "
        "series_chain, cap_comb, shunt_array, divider, ic_fanout, esd_column, butterfly_fanout, cell_row, cell_grid, place, group"
    )


def _compile_subblock_group(item: dict[str, Any], ctx: ComposeContext) -> BlockDraft:
    """Mini-group of items + local connects (e.g. reusable optocoupler channel cell)."""
    draft = BlockDraft(block_idx=-1, sheet=1, title=str(item.get("title", "group")))
    grid = ctx.grid
    sub_items = list(item.get("items", []))
    layout_dir = str(item.get("layout", "horizontal")).lower()
    for sub in sub_items:
        sd = _compile_item(sub, ctx)
        if "origin" in sub or "at" in sub:
            draft.merge_from(sd, 0, 0)
        else:
            svb = sd.visual_bbox(ctx.geoms)
            if not draft.part_refs:
                dx = _snap(-svb[0], grid)
                dy = _snap(-svb[1], grid)
                draft.merge_from(sd, dx, dy)
            elif layout_dir == "horizontal":
                dvb = draft.visual_bbox(ctx.geoms)
                dx = _ceil_grid(dvb[2] + 30 - svb[0], grid)
                dy = _snap(dvb[1] - svb[1], grid)
                draft.merge_from(sd, dx, dy)
            else:
                dvb = draft.visual_bbox(ctx.geoms)
                dx = _snap(dvb[0] - svb[0], grid)
                dy = _floor_grid(dvb[1] - 30 - svb[3], grid)
                draft.merge_from(sd, dx, dy)
    _apply_block_connects_and_extras(draft, item, ctx)
    if "origin" in item:
        ox, oy = _snap(int(item["origin"][0]), grid), _snap(int(item["origin"][1]), grid)
        draft.translate(ox, oy)
    return draft


def _compile_cell_grid(item: dict[str, Any], ctx: ComposeContext, *, is_row: bool) -> BlockDraft:
    draft = BlockDraft(block_idx=-1, sheet=1, title="cell_row" if is_row else "cell_grid")
    grid = ctx.grid
    cells = list(item.get("cells", []))
    if not cells:
        raise ValueError("cell_row / cell_grid requires non-empty 'cells'")
    cols = len(cells) if is_row else max(1, int(item.get("cols", 2)))
    compiled_cells = [_compile_item(c, ctx) for c in cells]
    bboxes = [cd.visual_bbox(ctx.geoms) for cd in compiled_cells]
    max_w = max((b[2] - b[0]) for b in bboxes)
    max_h = max((b[3] - b[1]) for b in bboxes)
    pitch_x = _ceil_grid(int(item.get("pitch_x", max_w + 40)), grid)
    pitch_y = _ceil_grid(int(item.get("pitch_y", max_h + 40)), grid)
    ox, oy = (int(item["origin"][0]), int(item["origin"][1])) if "origin" in item else (0, 0)
    ox, oy = _snap(ox, grid), _snap(oy, grid)

    for idx, (cd, bb) in enumerate(zip(compiled_cells, bboxes, strict=True)):
        r = idx // cols
        c = idx % cols
        # Align each cell's top-left consistently on grid-10
        dx = _snap(ox + c * pitch_x - bb[0], grid)
        dy = _snap(oy - r * pitch_y - bb[3], grid)
        draft.merge_from(cd, dx, dy)
    return draft


def _apply_block_connects_and_extras(
    draft: BlockDraft,
    blk_spec: dict[str, Any],
    ctx: ComposeContext,
) -> None:
    """Apply explicit `connect`, raw `wires`, `flags`, and `ports` inside a block."""
    grid = ctx.grid

    def _pin_info(ref_pin: Any) -> tuple[str, str, str, tuple[int | float, int | float], tuple[int, int]]:
        if isinstance(ref_pin, str) and "." in ref_pin:
            ref, pn = ref_pin.split(".", 1)
        elif isinstance(ref_pin, (list, tuple)) and len(ref_pin) == 2:
            ref, pn = str(ref_pin[0]), str(ref_pin[1])
        else:
            raise ValueError(f"Expected ['REF', 'PIN'] or 'REF.PIN', got {ref_pin!r}")
        if ref not in draft.places:
            raise ValueError(f"connect references unplaced part {ref!r} in block '{draft.title}'")
        pg = ctx.geoms[ref]
        if pn not in pg.pins:
            raise ValueError(f"connect unknown pin {ref}.{pn}; valid pins: {pg.pin_order}")
        cx, cy, rot = draft.places[ref]
        return (ref, pn, pg.pins[pn].net, pg.pin_world(pn, cx, cy, rot), pg.pin_outward(pn, rot))

    for conn in blk_spec.get("connect", []):
        if isinstance(conn, (list, tuple)) and len(conn) == 2:
            a = _pin_info(conn[0])
            b = _pin_info(conn[1])
            if a[2] != b[2] or _is_nc(a[2]):
                raise ValueError(
                    f"connect pin net mismatch: {a[0]}.{a[1]} ({a[2]!r}) != {b[0]}.{b[1]} ({b[2]!r})"
                )
            net = a[2]
            pts = route_orthogonal_connect(draft, ctx.geoms, net, a[3], b[3], a[4], b[4], grid)
            draft.add_wire(net, pts)
            draft.wired_pins.update({(a[0], a[1]), (b[0], b[1])})
            continue

        if not isinstance(conn, dict):
            raise ValueError(f"Invalid connect entry: {conn!r}")

        if "from" in conn and "to" in conn:
            a = _pin_info(conn["from"])
            b = _pin_info(conn["to"])
            net = str(conn.get("net") or a[2])
            if a[2] != net or b[2] != net:
                raise ValueError(
                    f"connect net mismatch for {net!r}: {a[0]}.{a[1]}={a[2]!r}, {b[0]}.{b[1]}={b[2]!r}"
                )
            if "via" in conn and conn["via"]:
                via_pts = [(_clean_num(p[0]), _clean_num(p[1])) for p in conn["via"]]
                pts = [a[3], *via_pts, b[3]]
            else:
                pts = route_orthogonal_connect(draft, ctx.geoms, net, a[3], b[3], a[4], b[4], grid)
            draft.add_wire(net, pts)
            draft.wired_pins.update({(a[0], a[1]), (b[0], b[1])})
            if conn.get("terminal"):
                t_side = str(conn.get("terminal_side", "right")).lower()
                t_dir = (1, 0) if t_side == "right" else (-1, 0)
                t_pt = b[3] if t_side == "right" else a[3]
                _attach_terminal(
                    draft, ctx, net, t_pt, t_dir, mode=str(conn["terminal"]), port_kind=str(conn.get("port_kind", "BI"))
                )
            continue

        if "pins" in conn:
            pin_infos = [_pin_info(rp) for rp in conn["pins"]]
            if not pin_infos:
                continue
            net = str(conn.get("net") or pin_infos[0][2])
            for info in pin_infos:
                if info[2] != net:
                    raise ValueError(f"connect.pins net mismatch for {net!r}: {info[0]}.{info[1]}={info[2]!r}")
            # Order pins left-to-right, then bottom-to-top, and connect sequentially via nearest already-routed point
            ordered = sorted(pin_infos, key=lambda x: (x[3][0], x[3][1]))
            draft.wired_pins.add((ordered[0][0], ordered[0][1]))
            connected_pts: list[tuple[tuple[int | float, int | float], tuple[int, int]]] = [
                (ordered[0][3], ordered[0][4])
            ]
            conn_pts: list[tuple[int | float, int | float]] = [ordered[0][3]]
            for info in ordered[1:]:
                nearest = min(
                    connected_pts,
                    key=lambda cp: abs(cp[0][0] - info[3][0]) + abs(cp[0][1] - info[3][1]),
                )
                pts = route_orthogonal_connect(draft, ctx.geoms, net, nearest[0], info[3], nearest[1], info[4], grid)
                draft.add_wire(net, pts)
                draft.wired_pins.add((info[0], info[1]))
                connected_pts.append((info[3], info[4]))
                conn_pts.extend(pts)
            term_mode = str(conn.get("terminal", "none"))
            if term_mode != "none":
                t_side = str(conn.get("terminal_side", "right")).lower()
                t_dir = (1, 0) if t_side == "right" else (-1, 0)
                t_pt = ordered[-1][3] if t_side == "right" else ordered[0][3]
                # Start from the outermost vertex of THIS connect island in `t_dir` (never another island's wire)
                net_pts = conn_pts
                if t_side == "right" and net_pts:
                    same_y = [p for p in net_pts if abs(p[1] - t_pt[1]) < 1e-4]
                    far_y = max(same_y, key=lambda p: p[0]) if same_y else t_pt
                    far_all = max(net_pts, key=lambda p: (p[0], -abs(p[1] - t_pt[1])))
                    t_pt = far_y if far_y[0] >= far_all[0] - 1e-4 else far_all
                elif t_side == "left" and net_pts:
                    same_y = [p for p in net_pts if abs(p[1] - t_pt[1]) < 1e-4]
                    far_y = min(same_y, key=lambda p: p[0]) if same_y else t_pt
                    far_all = min(net_pts, key=lambda p: (p[0], -abs(p[1] - t_pt[1])))
                    t_pt = far_y if far_y[0] <= far_all[0] + 1e-4 else far_all
                _attach_terminal(
                    draft, ctx, net, t_pt, t_dir, mode=term_mode, port_kind=str(conn.get("port_kind", "BI"))
                )
            continue

        raise ValueError(f"connect entry needs ['A.1','B.2'], from/to, or pins[]: {conn!r}")

    for w in blk_spec.get("wires", []):
        pts = [(_clean_num(p[0]), _clean_num(p[1])) for p in w["points"]]
        draft.add_wire(str(w["net"]), pts)

    for fl in blk_spec.get("flags", []):
        fnet = str(fl["net"])
        fkind = str(fl.get("kind") or ctx.rail_flag_kind(fnet))
        draft.add_flag(fnet, fl["at"][0], fl["at"][1], fkind)

    for po in blk_spec.get("ports", []):
        pnet = str(po["net"])
        if ctx.is_rail(pnet):
            raise ValueError(f"Explicit port on rail net {pnet!r} is forbidden (G_SCH15); use flags[]")
        pdir = (int(po["direction"][0]), int(po["direction"][1]))
        draft.add_port(pnet, po["at"][0], po["at"][1], str(po.get("kind", "BI")), pdir)


# ---------------------------------------------------------------------------
# Global T-Junction Segment Splitter & Canonicalizer
# ---------------------------------------------------------------------------


def _canonicalize_sheet_wires(
    sheet: int,
    raw_wires: list[tuple[str, list[tuple[int | float, int | float]]]],
    sheet_pin_pts: dict[str, list[tuple[int | float, int | float]]],
    sheet_term_pts: dict[str, list[tuple[int | float, int | float]]],
    sheet_labeled_stubs: list[
        tuple[str, tuple[int | float, int | float], tuple[int | float, int | float], tuple[int, int]]
    ]
    | None = None,
) -> list[dict[str, Any]]:
    """Merge collinear segments, split T-junctions/pins/terminals, and preserve outward labeled stub orientation."""
    h_by_net_y: dict[tuple[str, float], list[tuple[float, float]]] = defaultdict(list)
    v_by_net_x: dict[tuple[str, float], list[tuple[float, float]]] = defaultdict(list)
    nets_seen: set[str] = set()

    labeled_nets: set[str] = set()
    stub_orient: dict[tuple[str, tuple[int | float, int | float], tuple[int | float, int | float]], tuple[tuple[int | float, int | float], tuple[int | float, int | float]]] = {}
    for snet, ssp, sep, _sdir in sheet_labeled_stubs or ():
        labeled_nets.add(snet)
        a = (_clean_num(ssp[0]), _clean_num(ssp[1]))
        b = (_clean_num(sep[0]), _clean_num(sep[1]))
        lo, hi = (a, b) if a <= b else (b, a)
        stub_orient[(snet, lo, hi)] = (a, b)

    for net, pts in raw_wires:
        nets_seen.add(net)
        for a, b in zip(pts, pts[1:], strict=False):
            x1, y1, x2, y2 = float(a[0]), float(a[1]), float(b[0]), float(b[1])
            if abs(x1 - x2) < 1e-4 and abs(y1 - y2) < 1e-4:
                continue
            if abs(y1 - y2) < 1e-4:
                h_by_net_y[(net, round(y1, 3))].append((min(x1, x2), max(x1, x2)))
            elif abs(x1 - x2) < 1e-4:
                v_by_net_x[(net, round(x1, 3))].append((min(y1, y2), max(y1, y2)))
            else:
                raise ValueError(f"Sheet {sheet} non-orthogonal wire on net {net!r}: {a} -> {b}")

    def _merge_intervals(ivs: list[tuple[float, float]]) -> list[tuple[float, float]]:
        if not ivs:
            return []
        s = sorted(ivs)
        out = [s[0]]
        for lo, hi in s[1:]:
            if lo <= out[-1][1] + 1e-4:
                out[-1] = (out[-1][0], max(out[-1][1], hi))
            else:
                out.append((lo, hi))
        return out

    merged_h: dict[str, list[tuple[float, float, float]]] = defaultdict(list)
    merged_v: dict[str, list[tuple[float, float, float]]] = defaultdict(list)
    for (net, y), ivs in h_by_net_y.items():
        for x1, x2 in _merge_intervals(ivs):
            merged_h[net].append((y, x1, x2))
    for (net, x), ivs in v_by_net_x.items():
        for y1, y2 in _merge_intervals(ivs):
            merged_v[net].append((x, y1, y2))

    out_wires: list[dict[str, Any]] = []
    for net in sorted(nets_seen):
        hs = merged_h.get(net, [])
        vs = merged_v.get(net, [])
        key_pts = list(sheet_pin_pts.get(net, [])) + list(sheet_term_pts.get(net, []))
        is_labeled = net in labeled_nets

        h_splits: list[set[float]] = [{x1, x2} for _y, x1, x2 in hs]
        v_splits: list[set[float]] = [{y1, y2} for _x, y1, y2 in vs]

        # Intersections between same-net horizontal and vertical segments
        for hi, (hy, hx1, hx2) in enumerate(hs):
            for vi, (vx, vy1, vy2) in enumerate(vs):
                if hx1 - 1e-4 <= vx <= hx2 + 1e-4 and vy1 - 1e-4 <= hy <= vy2 + 1e-4:
                    h_splits[hi].add(round(vx, 3))
                    v_splits[vi].add(round(hy, 3))

        # Pins, flags, ports, and labeled stub anchors landing on segments
        for px, py in key_pts:
            fpx, fpy = float(px), float(py)
            for hi, (hy, hx1, hx2) in enumerate(hs):
                if abs(fpy - hy) < 1e-3 and hx1 - 1e-4 <= fpx <= hx2 + 1e-4:
                    h_splits[hi].add(round(fpx, 3))
            for vi, (vx, vy1, vy2) in enumerate(vs):
                if abs(fpx - vx) < 1e-3 and vy1 - 1e-4 <= fpy <= vy2 + 1e-4:
                    v_splits[vi].add(round(fpy, 3))

        seen_seg: set[tuple[int | float, int | float, int | float, int | float]] = set()
        normal_segs: list[dict[str, Any]] = []
        tail_stub_segs: list[dict[str, Any]] = []
        for (hy, _hx1, _hx2), sp in zip(hs, h_splits, strict=True):
            xs = sorted(sp)
            cy = _clean_num(hy)
            for a, b in zip(xs, xs[1:], strict=False):
                if b - a < 1e-3:
                    continue
                ca, cb = _clean_num(a), _clean_num(b)
                k = (ca, cy, cb, cy)
                if k not in seen_seg:
                    seen_seg.add(k)
                    p_lo, p_hi = (ca, cy), (cb, cy)
                    orient = stub_orient.get((net, p_lo, p_hi))
                    if orient is not None:
                        tail_stub_segs.append(
                            {
                                "net": net,
                                "sheet": sheet,
                                "points": [[orient[0][0], orient[0][1]], [orient[1][0], orient[1][1]]],
                                "label": True,
                            }
                        )
                    else:
                        normal_segs.append(
                            {"net": net, "sheet": sheet, "points": [[ca, cy], [cb, cy]], "label": is_labeled}
                        )
        for (vx, _vy1, _vy2), sp in zip(vs, v_splits, strict=True):
            ys = sorted(sp)
            cx = _clean_num(vx)
            for a, b in zip(ys, ys[1:], strict=False):
                if b - a < 1e-3:
                    continue
                ca, cb = _clean_num(a), _clean_num(b)
                k = (cx, ca, cx, cb)
                if k not in seen_seg:
                    seen_seg.add(k)
                    p_lo, p_hi = (cx, ca), (cx, cb)
                    orient = stub_orient.get((net, p_lo, p_hi))
                    if orient is not None:
                        tail_stub_segs.append(
                            {
                                "net": net,
                                "sheet": sheet,
                                "points": [[orient[0][0], orient[0][1]], [orient[1][0], orient[1][1]]],
                                "label": True,
                            }
                        )
                    else:
                        normal_segs.append(
                            {"net": net, "sheet": sheet, "points": [[cx, ca], [cx, cb]], "label": is_labeled}
                        )
        # Emit interior segments first and labeled outward stubs LAST so EasyEDA wireBlock anchors NET labels on stubs!
        out_wires.extend(normal_segs)
        out_wires.extend(tail_stub_segs)

    return out_wires


# ---------------------------------------------------------------------------
# Sheet Bento Packing & Title-Block Avoidance (G_SCH13 = 0)
# ---------------------------------------------------------------------------


def _pack_sheet_blocks(
    sheet: int,
    entries: list[tuple[BlockDraft, dict[str, Any], tuple[float, float, float, float], int, int]],
    paper: str,
    title_block: bool,
    grid: int = 10,
) -> dict[int, tuple[int, int, int, int]]:
    """Assign non-overlapping Bento rects inside sheet safe area avoiding Title Block.

    Each entry is `(draft, blk_spec, local_vb, req_w, req_h)`.
    Returns `{draft.block_idx: (bx1, by1, bx2, by2)}`. Raises ValueError on overflow or collision.
    """
    w_sheet, h_sheet = PAPER_DIMS.get(paper, (1170, 825))
    x_min, x_max = 20, _floor_grid(w_sheet - 20, grid)
    y_min, y_max = 20, _floor_grid(h_sheet - 20, grid)
    tb = TITLE_BLOCK_KEEPOUTS.get(paper) if title_block else None
    # Padded title-block keepout on grid-10: x > tb_x_safe and y < tb_y_safe is forbidden!
    tb_x_safe = _floor_grid(tb[0] - 10, grid) if tb else x_max
    tb_y_safe = _ceil_grid(tb[3] + 10, grid) if tb else y_min
    gap = 10

    assigned: dict[int, tuple[int, int, int, int]] = {}

    def _check_rect_legal(
        title: str,
        rect: tuple[int, int, int, int],
        req_w: int,
        req_h: int,
    ) -> None:
        rx1, ry1, rx2, ry2 = rect
        if rx1 >= rx2 or ry1 >= ry2:
            raise ValueError(f"Sheet {sheet} block '{title}': invalid rect {rect}")
        if rx1 < x_min or rx2 > x_max or ry1 < y_min or ry2 > y_max:
            raise ValueError(
                f"Sheet {sheet} block '{title}' rect {rect} exceeds {paper} safe bounds "
                f"[{x_min}, {y_min}, {x_max}, {y_max}]"
            )
        if tb is not None and rect_overlap(rect, (tb[0] - 5, tb[1], tb[2], tb[3] + 5), eps=0.5):
            raise ValueError(
                f"Sheet {sheet} block '{title}' rect {rect} overlaps {paper} Title Block keepout {tb} (G_SCH13)"
            )
        if (rx2 - rx1) < req_w or (ry2 - ry1) < req_h:
            raise ValueError(
                f"Sheet {sheet} block '{title}' explicit rect {rect} ({rx2 - rx1}x{ry2 - ry1}) "
                f"is smaller than required content size ({req_w}x{req_h})"
            )
        for oidx, orect in assigned.items():
            if rect_overlap(rect, orect, eps=0.5):
                raise ValueError(
                    f"Sheet {sheet} block '{title}' rect {rect} overlaps block #{oidx} rect {orect}"
                )

    # 1. Explicit rects first
    auto_entries: list[tuple[BlockDraft, dict[str, Any], tuple[float, float, float, float], int, int]] = []
    for ent in entries:
        draft, bspec, _vb, req_w, req_h = ent
        if "rect" in bspec and bspec["rect"] is not None:
            raw_r = bspec["rect"]
            if not isinstance(raw_r, (list, tuple)) or len(raw_r) != 4:
                raise ValueError(f"Block '{draft.title}' rect must be [x1, y1, x2, y2]")
            rect = (_snap(raw_r[0], grid), _snap(raw_r[1], grid), _snap(raw_r[2], grid), _snap(raw_r[3], grid))
            _check_rect_legal(draft.title, rect, req_w, req_h)
            assigned[draft.block_idx] = rect
        else:
            auto_entries.append(ent)

    if not auto_entries:
        return assigned

    # 2. Row/Col explicit grid packing OR deterministic L-safe shelf packing
    has_rows = any("row" in bspec or "col" in bspec for _d, bspec, *_ in auto_entries)
    if has_rows:
        rows_map: dict[int, list[tuple[BlockDraft, dict[str, Any], tuple[float, float, float, float], int, int]]] = defaultdict(list)
        for ent in auto_entries:
            rows_map[int(ent[1].get("row", 0))].append(ent)
        y_top = y_max
        for r_idx in sorted(rows_map.keys()):
            row_ents = sorted(rows_map[r_idx], key=lambda e: (int(e[1].get("col", 0)), e[0].block_idx))
            row_h = max(e[4] for e in row_ents)
            cur_x = x_min
            max_used_h = 0
            for draft, _bspec, _vb, req_w, req_h in row_ents:
                # Match full row height when it clears the Title Block; otherwise keep block's own height above Title Block
                y_bot_full = y_top - row_h
                y_bot_own = y_top - req_h
                if tb is not None and (cur_x + req_w > tb_x_safe) and y_bot_full < tb_y_safe:
                    if y_bot_own < tb_y_safe:
                        raise ValueError(
                            f"Sheet {sheet} block '{draft.title}' ({req_w}x{req_h}) overflows row {r_idx} "
                            f"above {paper} Title Block keepout {tb} (y_top={y_top}, need y1>={tb_y_safe})"
                        )
                    y_bot_blk = y_bot_own
                else:
                    y_bot_blk = y_bot_full
                if y_bot_blk < y_min:
                    raise ValueError(
                        f"Sheet {sheet} row {r_idx} block '{draft.title}' overflows {paper} bottom margin: "
                        f"needs height {req_h}, remaining y=[{y_min}, {y_top}]"
                    )
                avail_x_max = tb_x_safe if (tb is not None and y_bot_blk < tb_y_safe) else x_max
                if cur_x + req_w > avail_x_max:
                    raise ValueError(
                        f"Sheet {sheet} block '{draft.title}' (width {req_w}) overflows row {r_idx} "
                        f"safe X limit {avail_x_max} (cursor={cur_x}, Title Block keepout={tb})"
                    )
                rect = (cur_x, y_bot_blk, cur_x + req_w, y_top)
                _check_rect_legal(draft.title, rect, req_w, req_h)
                assigned[draft.block_idx] = rect
                cur_x += req_w + gap
                max_used_h = max(max_used_h, y_top - y_bot_blk)
            y_top = y_top - max_used_h - gap
        return assigned

    # Deterministic shelf packing inside L-shaped safe zone (top-down, left-to-right)
    # Respects existing explicit rects too by scanning free horizontal spans per shelf
    y_cursor = y_max
    shelf: list[tuple[BlockDraft, int, int]] = []
    shelf_x = x_min
    shelf_h = 0

    def _flush_shelf() -> None:
        nonlocal y_cursor, shelf, shelf_x, shelf_h
        if not shelf:
            return
        y_bot = y_cursor - shelf_h
        cur_x = x_min
        for d, bw, bh in shelf:
            rect = (cur_x, y_bot, cur_x + bw, y_cursor)
            _check_rect_legal(d.title, rect, bw, bh)
            assigned[d.block_idx] = rect
            cur_x += bw + gap
        y_cursor = y_bot - gap
        shelf = []
        shelf_x = x_min
        shelf_h = 0

    for draft, _bspec, _vb, req_w, req_h in auto_entries:
        # Check if fits on current shelf
        cand_h = max(shelf_h, req_h)
        cand_y_bot = y_cursor - cand_h
        avail_x = tb_x_safe if (tb is not None and cand_y_bot < tb_y_safe) else x_max
        if shelf and (shelf_x + req_w > avail_x):
            _flush_shelf()
            cand_h = req_h
            cand_y_bot = y_cursor - cand_h
            avail_x = tb_x_safe if (tb is not None and cand_y_bot < tb_y_safe) else x_max
        if cand_y_bot < y_min:
            raise ValueError(
                f"Sheet {sheet} block '{draft.title}' ({req_w}x{req_h}) overflows {paper} safe area: "
                f"remaining vertical space y=[{y_min}, {y_cursor}] (height {y_cursor - y_min})"
            )
        if shelf_x + req_w > avail_x:
            raise ValueError(
                f"Sheet {sheet} block '{draft.title}' ({req_w}x{req_h}) exceeds available safe width "
                f"{avail_x - x_min} at y=[{cand_y_bot}, {y_cursor}] (Title Block keepout={tb})"
            )
        shelf.append((draft, req_w, req_h))
        shelf_x += req_w + gap
        shelf_h = cand_h
    _flush_shelf()
    return assigned


# ---------------------------------------------------------------------------
# Spec Normalization, Pass-1 Geometry Probe, and Full Composition Entry Point
# ---------------------------------------------------------------------------


def _normalize_parts(raw_parts: list[dict[str, Any]], strict: bool) -> list[dict[str, Any]]:
    if not isinstance(raw_parts, list) or not raw_parts:
        raise ValueError("sch-compose spec requires a non-empty 'parts' list")
    parts: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    bad_placeholders: list[str] = []
    blank_discrete_boxes: list[str] = []
    for idx, p in enumerate(raw_parts):
        if not isinstance(p, dict):
            raise ValueError(f"parts[{idx}] must be an object")
        pc = copy.deepcopy(p)
        ref = str(pc.get("id") or "").strip()
        if not ref:
            raise ValueError(f"parts[{idx}] missing non-empty 'id'")
        if ref in seen_ids:
            raise ValueError(f"Duplicate part id: {ref!r}")
        seen_ids.add(ref)
        is_syslib = bool(pc.get("ic") or pc.get("libraryRef"))
        if _DISCRETE_2PIN_RE.match(ref) and not is_syslib:
            sym = pc.get("symbol")
            if isinstance(sym, dict) and not sym.get("raw"):
                n_sym_pins = len(sym.get("pins") or []) or len(pc.get("pins") or {})
                if n_sym_pins == 2:
                    blank_discrete_boxes.append(f"{ref}({sym.get('name') or 'inline'})")
        if _PASSIVE_DISCRETE_RE.match(ref):
            val = str(pc.get("value") or "").strip()
            if is_syslib:
                if val and val.upper() in _GENERIC_PLACEHOLDERS:
                    bad_placeholders.append(f"{ref}={val!r}")
                elif val:
                    pc["displayValue"] = True
            else:
                if val.upper() in _GENERIC_PLACEHOLDERS:
                    bad_placeholders.append(f"{ref}={val!r}")
                else:
                    pc["displayValue"] = True
        parts.append(pc)
    if strict and blank_discrete_boxes:
        raise ValueError(
            f"Unstandardized inline blank box on 2-pin discrete part(s) (G_SCH17): "
            f"{', '.join(blank_discrete_boxes)}. Use real SYS_LIB (`ic`+`lcsc`+`--live`) "
            f"or standard discrete presets (FUSE/DIODE/LED/SWITCH/RES/CAP/IND)."
        )
    if strict and bad_placeholders:
        raise ValueError(
            f"Generic placeholder or empty value on passive/discrete part(s) (G_SCH16): "
            f"{', '.join(bad_placeholders)}. Provide real engineering values (e.g. 10k, 100nF, 8.2uH)."
        )
    return parts


def _probe_part_geometries(
    parts: list[dict[str, Any]],
    frame: dict[str, Any],
    name: str,
    *,
    live: bool = False,
) -> dict[str, PartGeom]:
    """Pass 1: Invoke `draw_schematic(..., out=None)` to obtain exact real symbol pin offsets."""
    part_by_id = {p["id"]: p for p in parts}
    probe_design = {
        "name": name,
        "sheets": 1,
        "frame": frame,
        "blocks": [{"title": "probe", "sheet": 1, "parts": [p["id"] for p in parts]}],
        "parts": parts,
        "sch": {
            "place": {p["id"]: [0, 0, 0] for p in parts},
            "wires": [],
            "flags": [],
            "ports": [],
            "frames": {},
        },
    }
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        probe_path = Path(tmp) / "probe.json"
        probe_path.write_text(json.dumps(probe_design, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        geo = draw_schematic(probe_path, out=None, live=live)

    geoms: dict[str, PartGeom] = {}
    for entry in geo.get("parts", []):
        ref = str(entry["ref"])
        part = part_by_id[ref]
        bb = entry.get("bbox") or {"x1": -10, "y1": -10, "x2": 10, "y2": 10}
        bbox = (float(bb["x1"]), float(bb["y1"]), float(bb["x2"]), float(bb["y2"]))
        pins: dict[str, PinGeom] = {}
        pin_order: list[str] = []
        for p in entry.get("pins", []):
            num = str(p["num"])
            at = p.get("at") or [0, 0]
            od = p.get("outwardDir") or [-1, 0]
            net = str(part.get("pins", {}).get(num) or p.get("net") or "")
            pins[num] = PinGeom(
                num=num,
                name=str(p.get("name") or num),
                net=net,
                lx=float(at[0]),
                ly=float(at[1]),
                rotation=float(p.get("rotation") or 0.0),
                length=float(p.get("length") or 10.0),
                ox=int(od[0]),
                oy=int(od[1]),
            )
            pin_order.append(num)
        geoms[ref] = PartGeom(ref=ref, part=part, bbox=bbox, pins=pins, pin_order=pin_order)
    return geoms


def _collect_item_refs(item: dict[str, Any]) -> list[str]:
    itype = str(item.get("type", "")).lower().strip()
    refs: list[str] = []
    if itype == "series_chain":
        if item.get("start_part"):
            refs.append(str(item["start_part"]["ref"]))
        refs.extend(str(r) for r in item.get("refs", []))
        for sh in item.get("shunts", []):
            if "refs" in sh:
                refs.extend(str(r) for r in sh["refs"])
            elif "ref" in sh:
                refs.append(str(sh["ref"]))
        if item.get("end_part"):
            refs.append(str(item["end_part"]["ref"]))
    elif itype in {"cap_comb", "shunt_array"}:
        refs.extend(str(r) for r in item.get("refs", []))
    elif itype == "divider":
        refs.extend([str(item["top_ref"]), str(item["bot_ref"])])
        if item.get("shunt_cap"):
            refs.append(str(item["shunt_cap"]))
    elif itype in {"ic_fanout", "butterfly_fanout"}:
        refs.append(str(item["ref"]))
        for att in item.get("attachments", []):
            if "ref" in att:
                refs.append(str(att["ref"]))
            for sh in att.get("shunts", []):
                if "ref" in sh:
                    refs.append(str(sh["ref"]))
    elif itype == "esd_column":
        raw_esd_refs = item.get("refs") if item.get("refs") is not None else ([item["ref"]] if item.get("ref") else [])
        refs.extend(str(r) for r in raw_esd_refs)
    elif itype == "place":
        refs.append(str(item["ref"]))
    elif itype in {"cell_row", "cell_grid"}:
        for cell in item.get("cells", []):
            refs.extend(_collect_item_refs(cell))
    elif itype == "group":
        for sub in item.get("items", []):
            refs.extend(_collect_item_refs(sub))
    return refs


def compose_schematic_design(
    spec: dict[str, Any],
    *,
    live: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Compile an `agent-eda-flow/sch-compose/v1` spec into a standard `draw-sch` design dict."""
    if not isinstance(spec, dict):
        raise ValueError("sch-compose spec must be a JSON object")
    if spec.get("links"):
        from .sch_links_guard import expand_pin_links

        spec = expand_pin_links(spec)
    strict = bool(spec.get("strict", True))
    grid = int(spec.get("grid", 10))
    if grid <= 0 or grid % 5 != 0:
        raise ValueError(f"grid must be a positive multiple of 5, got {grid!r}")

    name = str(spec.get("name") or "ComposedSchematic").strip()
    frame = {
        "paper": "A4",
        "standardPaper": True,
        "tightGrid": True,
        "cleanSchematic": True,
        "zoneStyle": "carbon",
        "zoneStroke": "SHORT_DASH",
        "zoneTitleInset": 14,
        "titleBlock": True,
        **(spec.get("frame") or {}),
    }
    paper = str(frame.get("paper") or "A4").upper()
    if paper not in PAPER_DIMS:
        raise ValueError(f"Unsupported paper size {paper!r}; expected one of {sorted(PAPER_DIMS)}")
    title_block = bool(frame.get("titleBlock", True))

    parts = _normalize_parts(spec.get("parts") or [], strict=strict)
    part_ids = {p["id"] for p in parts}

    if spec.get("blocks") and spec.get("modules"):
        raise ValueError("sch-compose spec must specify either 'blocks' or 'modules', not both")
    raw_blocks = spec.get("modules") or spec.get("blocks") or []
    if not isinstance(raw_blocks, list) or not raw_blocks:
        raise ValueError("sch-compose spec requires a non-empty 'blocks' (or 'modules') list")
    sheets = int(spec.get("sheets") or max(int(b.get("sheet", 1)) for b in raw_blocks))
    if sheets < 1:
        raise ValueError(f"sheets must be >= 1, got {sheets}")
    sheet_names = [str(s) for s in (spec.get("sheetNames") or [])]

    cross_mode = str(spec.get("cross_module_mode") or "").strip().lower()
    if cross_mode in {"net_label", "net_labels", "label", "labels"}:
        cross_module_net_labels = True
        explicit_force_labels = True
    elif cross_mode in {"opc", "port", "ports"}:
        cross_module_net_labels = False
        explicit_force_labels = False
    elif cross_mode:
        raise ValueError(
            f"Unsupported cross_module_mode {cross_mode!r}; expected 'net_label' or 'opc'"
        )
    elif "cross_module_net_labels" in spec:
        cross_module_net_labels = bool(spec["cross_module_net_labels"])
        explicit_force_labels = cross_module_net_labels
    else:
        cross_module_net_labels = True
        explicit_force_labels = False

    dual_side_net_labels = bool(spec.get("dual_side_net_labels", True))

    def _collect_explicit_opc_hints(items: list[dict[str, Any]]) -> set[str]:
        hints: set[str] = set()
        for it in items:
            hints.update(str(n) for n in (it.get("port_nets") or []))
            hints.update(str(k) for k in (it.get("pin_port_kinds") or {}).keys())
            if it.get("items"):
                hints |= _collect_explicit_opc_hints(list(it["items"]))
            if it.get("cells"):
                hints |= _collect_explicit_opc_hints(list(it["cells"]))
        return hints

    explicit_opc_nets: set[str] = set()
    if not explicit_force_labels:
        for bspec in raw_blocks:
            explicit_opc_nets |= _collect_explicit_opc_hints(list(bspec.get("items") or bspec.get("groups") or []))

    # Pre-scan block membership & sheet/block net maps for accurate cross-sheet/cross-block OPC detection
    block_refs_list: list[list[str]] = []
    ref_to_block: dict[str, int] = {}
    for b_idx, bspec in enumerate(raw_blocks, start=1):
        b_sheet = int(bspec.get("sheet", 1))
        if not (1 <= b_sheet <= sheets):
            raise ValueError(f"Block {b_idx} '{bspec.get('title')}' sheet {b_sheet} out of 1..{sheets}")
        b_items = list(bspec.get("items") or bspec.get("groups") or [])
        refs_in_blk: list[str] = []
        for it in b_items:
            refs_in_blk.extend(_collect_item_refs(it))
        for r in refs_in_blk:
            if r not in part_ids:
                raise ValueError(f"Block {b_idx} '{bspec.get('title')}' references unknown part {r!r}")
            if r in ref_to_block:
                raise ValueError(
                    f"Part {r!r} assigned to multiple blocks (#{ref_to_block[r]} and #{b_idx})"
                )
            ref_to_block[r] = b_idx
        block_refs_list.append(refs_in_blk)

    missing_parts = [p["id"] for p in parts if p["id"] not in ref_to_block]
    if missing_parts:
        raise ValueError(
            f"Unplaced part(s) not assigned to any block item: {missing_parts[:15]}"
            + (f" (+{len(missing_parts) - 15} more)" if len(missing_parts) > 15 else "")
        )

    # Pass 1: Real `--geometry` pin probe (never guess pin offsets!)
    geoms = _probe_part_geometries(parts, frame, name, live=live)

    # Classify GND rails, power rails, and cross-sheet / cross-block nets
    all_nets: set[str] = {
        p.net for pg in geoms.values() for p in pg.pins.values() if not _is_nc(p.net)
    }
    explicit_gnd = {str(n) for n in (spec.get("gnd_rails") or [])}
    explicit_pwr = {str(n) for n in (spec.get("power_rails") or [])}
    for pname, pstyle in (spec.get("powers") or {}).items():
        if str(pstyle).lower() == "down":
            explicit_gnd.add(str(pname))
        else:
            explicit_pwr.add(str(pname))
    explicit_sig = {str(n) for n in (spec.get("signal_nets") or [])}

    gnd_rails = set(explicit_gnd)
    for n in all_nets:
        if n not in explicit_pwr and n not in explicit_sig and _DEFAULT_GND_RE.match(n):
            gnd_rails.add(n)

    if explicit_pwr:
        power_rails = set(explicit_pwr) - gnd_rails
    else:
        power_rails = {n for n in all_nets if n not in gnd_rails and n not in explicit_sig and _DEFAULT_PWR_RE.match(n)}

    net_sheets: dict[str, set[int]] = defaultdict(set)
    net_blocks: dict[str, set[int]] = defaultdict(set)
    for b_idx, (bspec, refs_in_blk) in enumerate(zip(raw_blocks, block_refs_list, strict=True), start=1):
        b_sheet = int(bspec.get("sheet", 1))
        for r in refs_in_blk:
            for p in geoms[r].pins.values():
                if not _is_nc(p.net):
                    net_sheets[p.net].add(b_sheet)
                    net_blocks[p.net].add(b_idx)

    ctx = ComposeContext(
        geoms=geoms,
        gnd_rails=gnd_rails,
        power_rails=power_rails,
        net_sheets=net_sheets,
        net_blocks=net_blocks,
        grid=grid,
        cross_module_net_labels=cross_module_net_labels,
        explicit_opc_nets=explicit_opc_nets,
        dual_side_net_labels=dual_side_net_labels,
    )

    # Compile each Bento block locally
    compiled_by_sheet: dict[
        int, list[tuple[BlockDraft, dict[str, Any], tuple[float, float, float, float], int, int]]
    ] = defaultdict(list)
    all_drafts: list[BlockDraft] = []

    for b_idx, bspec in enumerate(raw_blocks, start=1):
        b_sheet = int(bspec.get("sheet", 1))
        b_title = str(bspec.get("title") or f"Block_{b_idx}")
        b_desc = str(bspec.get("desc") or "")
        draft = BlockDraft(block_idx=b_idx, sheet=b_sheet, title=b_title, desc=b_desc)

        b_items = list(bspec.get("items") or bspec.get("groups") or [])
        b_layout = str(bspec.get("layout", "vertical")).lower()
        item_gap = max(20, _snap(int(bspec.get("item_gap", 30)), grid))

        for it in b_items:
            sd = _compile_item(it, ctx)
            if "origin" in it or "at" in it:
                draft.merge_from(sd, 0, 0)
            else:
                svb = sd.visual_bbox(geoms)
                if not draft.part_refs:
                    dx = _snap(-svb[0], grid)
                    dy = _snap(-svb[3], grid)
                    draft.merge_from(sd, dx, dy)
                elif b_layout == "horizontal":
                    dvb = draft.visual_bbox(geoms)
                    dx = _ceil_grid(dvb[2] + item_gap - svb[0], grid)
                    dy = _snap(dvb[3] - svb[3], grid)
                    draft.merge_from(sd, dx, dy)
                else:
                    dvb = draft.visual_bbox(geoms)
                    dx = _snap(dvb[0] - svb[0], grid)
                    dy = _floor_grid(dvb[1] - item_gap - svb[3], grid)
                    draft.merge_from(sd, dx, dy)

        _apply_block_connects_and_extras(draft, bspec, ctx)

        # Verify zero unwired non-NC pins inside this block.
        # Same-sheet cross-module signal pins on placed parts automatically emit clean outward
        # semantic net-label stubs (never piercing dashed module borders); intra-module pins
        # still Fail-Fast if left unwired!
        unwired: list[str] = []
        net_wire_pts: dict[str, set[tuple[int | float, int | float]]] = defaultdict(set)
        for wn, wpts in draft.wires:
            for wp in wpts:
                net_wire_pts[wn].add((_clean_num(wp[0]), _clean_num(wp[1])))
        for ref, (cx, cy, rot) in draft.places.items():
            pg = geoms[ref]
            for pn, p in pg.pins.items():
                if _is_nc(p.net):
                    continue
                if (ref, pn) in draft.wired_pins:
                    continue
                wtip = pg.pin_world(pn, cx, cy, rot)
                if wtip in net_wire_pts.get(p.net, set()):
                    draft.wired_pins.add((ref, pn))
                    continue
                if ctx.needs_net_label(p.net):
                    od = pg.pin_outward(pn, rot)
                    _attach_terminal(draft, ctx, p.net, wtip, od, mode="net_label")
                    draft.wired_pins.add((ref, pn))
                    continue
                unwired.append(f"{ref}.{pn}({p.net})")
        if unwired:
            raise ValueError(
                f"Block {b_idx} '{b_title}' has unwired pin(s): {unwired[:12]}. "
                "Add explicit 'connect', 'attachments', or 'wires' inside the block."
            )

        vb = draft.visual_bbox(geoms)
        pad_raw = bspec.get("padding")
        if isinstance(pad_raw, (list, tuple)) and len(pad_raw) == 4:
            pad_l, pad_b, pad_r, pad_t = [int(v) for v in pad_raw]
        else:
            pad_l, pad_b, pad_r, pad_t = 20, 20, 20, 40
        pad_t = max(pad_t, 40 if not b_desc else 55)
        title_w = measure_text_width(b_title, 14.0) + 30.0
        min_sz = bspec.get("min_size") or [0, 0]
        req_w = max(_ceil_grid(vb[2] - vb[0] + pad_l + pad_r, grid), _ceil_grid(title_w, grid), _ceil_grid(min_sz[0], grid))
        req_h = max(_ceil_grid(vb[3] - vb[1] + pad_b + pad_t, grid), _ceil_grid(min_sz[1], grid))
        compiled_by_sheet[b_sheet].append((draft, bspec, vb, req_w, req_h))
        all_drafts.append(draft)

    # Pack Bento frames on every sheet and translate block drafts by exact grid-10 deltas
    frames_out: dict[str, list[int]] = {}
    for s_no in range(1, sheets + 1):
        entries = compiled_by_sheet.get(s_no, [])
        if not entries:
            continue
        rects = _pack_sheet_blocks(s_no, entries, paper, title_block, grid)
        for draft, bspec, vb, _rw, _rh in entries:
            bx1, by1, bx2, by2 = rects[draft.block_idx]
            pad_raw = bspec.get("padding")
            if isinstance(pad_raw, (list, tuple)) and len(pad_raw) == 4:
                pad_l, pad_b, pad_r, pad_t = [int(v) for v in pad_raw]
            else:
                pad_l, pad_b, pad_r, pad_t = 20, 20, 20, 40
            pad_t = max(pad_t, 40 if not draft.desc else 55)
            # Center content cleanly inside the padded inner zone on an exact grid-10 shift
            inner_w = (bx2 - pad_r) - (bx1 + pad_l)
            inner_h = (by2 - pad_t) - (by1 + pad_b)
            content_w = vb[2] - vb[0]
            content_h = vb[3] - vb[1]
            extra_x = max(0.0, 0.5 * (inner_w - content_w))
            extra_y = max(0.0, 0.5 * (inner_h - content_h))
            tx = _ceil_grid(bx1 + pad_l + extra_x - vb[0], grid)
            ty = _floor_grid(by2 - pad_t - extra_y - vb[3], grid)
            # Clamp inside padded bounds if rounding nudged slightly
            if vb[0] + tx < bx1 + 8:
                tx += grid
            if vb[2] + tx > bx2 - 8:
                tx -= grid
            if vb[1] + ty < by1 + 8:
                ty += grid
            if vb[3] + ty > by2 - 28:
                ty -= grid
            draft.translate(tx, ty)
            frames_out[str(draft.block_idx)] = [bx1, by1, bx2, by2]

    # Assemble global schematic records & canonicalize all T-junctions per sheet
    place_out: dict[str, list[int]] = {}
    blocks_out: list[dict[str, Any]] = []
    flags_out: list[dict[str, Any]] = []
    ports_out: list[dict[str, Any]] = []
    wires_out: list[dict[str, Any]] = []

    raw_wires_by_sheet: dict[int, list[tuple[str, list[tuple[int | float, int | float]]]]] = defaultdict(list)
    pin_pts_by_sheet: dict[int, dict[str, list[tuple[int | float, int | float]]]] = defaultdict(lambda: defaultdict(list))
    term_pts_by_sheet: dict[int, dict[str, list[tuple[int | float, int | float]]]] = defaultdict(lambda: defaultdict(list))
    labeled_stubs_by_sheet: dict[
        int,
        list[tuple[str, tuple[int | float, int | float], tuple[int | float, int | float], tuple[int, int]]],
    ] = defaultdict(list)
    dual_side_decoupled_parts: set[str] = set()

    for draft in sorted(all_drafts, key=lambda d: d.block_idx):
        b_entry: dict[str, Any] = {
            "title": draft.title,
            "sheet": draft.sheet,
            "parts": list(draft.part_refs),
        }
        if draft.desc:
            b_entry["desc"] = draft.desc
        blocks_out.append(b_entry)
        dual_side_decoupled_parts |= draft.dual_side_parts
        for ref in draft.part_refs:
            cx, cy, rot = draft.places[ref]
            place_out[ref] = [cx, cy, rot]
            pg = geoms[ref]
            for pn, p in pg.pins.items():
                if not _is_nc(p.net):
                    pin_pts_by_sheet[draft.sheet][p.net].append(pg.pin_world(pn, cx, cy, rot))
        raw_wires_by_sheet[draft.sheet].extend(draft.wires)
        for fnet, fx, fy, fkind in draft.flags:
            flags_out.append({"net": fnet, "sheet": draft.sheet, "at": [fx, fy], "kind": fkind})
            term_pts_by_sheet[draft.sheet][fnet].append((fx, fy))
        for pnet, px, py, pkind, pdir in draft.ports:
            ports_out.append(
                {
                    "net": pnet,
                    "sheet": draft.sheet,
                    "at": [px, py],
                    "kind": pkind,
                    "direction": [pdir[0], pdir[1]],
                }
            )
            term_pts_by_sheet[draft.sheet][pnet].append((px, py))
        for lnet, lsp, lep, ldir in draft.labeled_stubs:
            labeled_stubs_by_sheet[draft.sheet].append((lnet, lsp, lep, ldir))
            term_pts_by_sheet[draft.sheet][lnet].append(lsp)
            term_pts_by_sheet[draft.sheet][lnet].append(lep)

    for s_no in range(1, sheets + 1):
        wires_out.extend(
            _canonicalize_sheet_wires(
                s_no,
                raw_wires_by_sheet.get(s_no, []),
                pin_pts_by_sheet.get(s_no, {}),
                term_pts_by_sheet.get(s_no, {}),
                labeled_stubs_by_sheet.get(s_no, []),
            )
        )

    # Hard assertion: zero micro-stub wires (<= 2.5 units)
    micro_stubs = [
        w
        for w in wires_out
        if abs(w["points"][1][0] - w["points"][0][0]) + abs(w["points"][1][1] - w["points"][0][1]) <= 2.5
    ]
    if micro_stubs:
        raise ValueError(f"Internal ruler invariant violated: {len(micro_stubs)} micro-stub wire(s): {micro_stubs[:5]}")

    design: dict[str, Any] = {
        "name": name,
        "sheets": sheets,
        "frame": frame,
        "blocks": blocks_out,
        "parts": parts,
        "sch": {
            "place": place_out,
            "wires": wires_out,
            "flags": flags_out,
            "ports": ports_out,
            "frames": frames_out,
        },
    }
    if spec.get("notes"):
        design["notes"] = list(spec["notes"])
    if sheet_names:
        design["sheetNames"] = sheet_names
    if spec.get("board"):
        design["board"] = copy.deepcopy(spec["board"])
    if spec.get("pcb"):
        design["pcb"] = copy.deepcopy(spec["pcb"])

    total_labeled_stubs = sum(len(v) for v in labeled_stubs_by_sheet.values())
    cross_module_nets = sorted(n for n in all_nets if ctx.is_cross_module_same_sheet(n) and not ctx.is_rail(n))
    stats = {
        "sheets": sheets,
        "blocks": len(blocks_out),
        "parts": len(parts),
        "wire_segments": len(wires_out),
        "flags": len(flags_out),
        "ports": len(ports_out),
        "labeled_stubs": total_labeled_stubs,
        "cross_module_net_labels": cross_module_net_labels,
        "cross_module_nets": cross_module_nets,
        "dual_side_decoupled_parts": sorted(dual_side_decoupled_parts),
        "gnd_rails": sorted(gnd_rails),
        "power_rails": sorted(power_rails),
        "micro_stubs": 0,
    }
    return design, stats


def compose_schematic(
    spec: dict[str, Any] | Path,
    *,
    emit_design: Path | None = None,
    out: Path | None = None,
    base: Path | None = None,
    extend_base: Path | None = None,
    live: bool = False,
) -> dict[str, Any]:
    """Compose a `sch-compose/v1` spec into standard `draw-sch` JSON and optionally build + audit."""
    if isinstance(spec, Path):
        spec_obj = json.loads(spec.read_text(encoding="utf-8-sig"))
    elif isinstance(spec, dict):
        spec_obj = spec
    else:
        raise ValueError("spec must be a dict or Path to JSON file")

    if (base or extend_base) and out is None:
        raise ValueError("--base / --extend-base requires --out")

    design, stats = compose_schematic_design(spec_obj, live=live)

    emitted_path: str | None = None
    if emit_design is not None:
        emit_design.parent.mkdir(parents=True, exist_ok=True)
        emit_design.write_text(json.dumps(design, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        emitted_path = str(emit_design.resolve())

    if out is None:
        result: dict[str, Any] = {
            "ok": True,
            "schema": SCHEMA,
            "name": design["name"],
            "compose_stats": stats,
            "emit_design": emitted_path,
        }
        if emit_design is None:
            result["design"] = design
        return result

    # Pass 2: Build and strictly audit via `manual_design.draw_schematic`
    with tempfile.TemporaryDirectory(dir=out.resolve().parent, ignore_cleanup_errors=True) as tmp:
        design_file = Path(tmp) / "composed_design.json"
        design_file.write_text(json.dumps(design, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        built = draw_schematic(
            design_file,
            out,
            base=base,
            extend_base=extend_base,
            live=live,
        )

    ok = bool(built["canvas"]["delivery_ready"] and not any(built["erc"].values()))
    return {
        "ok": ok,
        "schema": SCHEMA,
        "emit_design": emitted_path,
        "compose_stats": stats,
        **built,
    }
