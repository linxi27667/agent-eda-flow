"""Ordered positive-image Gerber subset. Coordinates and dimensions are integer nm.

Metadata stays with the operation for diagnostics. It is excluded from the geometry key.
Unsupported image operations invalidate the layer, never silently disappear.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

MM = 1_000_000
Point = tuple[int, int]
MAX_VERTICES = 2_000_000
MAX_OBJECTS = 50_000


@dataclass(frozen=True)
class Aperture:
    code: int
    shape: str
    width: int
    height: int
    hole: int = 0
    polygons: tuple[tuple[Point, ...], ...] = ()


@dataclass(frozen=True)
class Stroke:
    kind: str
    paths: tuple[tuple[Point, ...], ...]
    aperture: Aperture | None
    dark: bool
    line: int
    offset: int
    sequence: int
    unit: str
    fmt: str
    interpolation: str
    transform: str = "identity"

    def semantic(self):
        ap = self.aperture
        dims = (ap.shape, ap.width, ap.height, ap.hole) if ap else None
        return self.kind, self.dark, dims, self.paths

    def location(self, layer):
        return {
            "file": layer.filename,
            "layer": layer.layer_id,
            "operation": self.sequence,
            "line": self.line,
            "offset": self.offset,
            "kind": self.kind,
            "polarity": "dark" if self.dark else "clear",
            "aperture": self.aperture.code if self.aperture else None,
        }


@dataclass
class GerberFlash:
    x_mm: float
    y_mm: float
    w_mm: float
    h_mm: float
    shape: str


@dataclass
class GerberSegment:
    x1_mm: float
    y1_mm: float
    x2_mm: float
    y2_mm: float
    width_mm: float


@dataclass
class GerberLayerData:
    layer_id: int
    filename: str
    flashes: list[GerberFlash] = field(default_factory=list)
    segments: list[GerberSegment] = field(default_factory=list)
    regions: list[list[tuple[float, float]]] = field(default_factory=list)
    gaps: set[str] = field(default_factory=set)
    errors: set[str] = field(default_factory=set)
    operations: list[Stroke] = field(default_factory=list)
    diagnostics: dict[str, dict] = field(default_factory=dict)
    quantum_nm: int = 1
    arc_error_nm: int = 0
    original: str = field(default="", repr=False)
    declared_layer: tuple[int, str, int] | None = None

    def semantic(self):
        return [op.semantic() for op in self.operations]


def _arc(start, end, vector, clockwise, sag, quantum):
    cx, cy = start[0] + vector[0], start[1] + vector[1]
    r = math.hypot(*vector)
    mismatch = abs(math.dist(end, (cx, cy)) - r)
    # Independent RS-274X integer quantization of start, end, and (I, J) can shift
    # |dist(end, center) - r| by up to 2*sqrt(2)*quantum (~2.83*quantum, e.g. ~21 nm at 4.5 mm format).
    # Allow up to 3*quantum (capped at 5% of radius for tiny degenerate arcs) while still
    # propagating exact `mismatch` into `arc_error_nm` so uncertainty bounds stay sound.
    max_quant_err = max(2 * quantum, min(3 * quantum, 0.05 * r))
    if r == 0 or mismatch > max_quant_err:
        raise ValueError("invalid radius")
    a = math.atan2(start[1] - cy, start[0] - cx)
    b = math.atan2(end[1] - cy, end[0] - cx)
    sign = -1 if clockwise else 1
    sweep = ((b - a) * sign) % math.tau if start != end else math.tau
    if sweep == 0:
        raise ValueError("ambiguous sweep")
    # Chord sagitta r(1-cos(theta/2)) <= r * theta**2 / 8.
    n = max(8, math.ceil(sweep * math.sqrt(r / (8 * sag))))
    if n > MAX_VERTICES:
        raise OverflowError
    points = [start]
    for k in range(1, n):
        angle = a + sign * sweep * k / n
        points.append((round(cx + r * math.cos(angle)), round(cy + r * math.sin(angle))))
    return points + [end], sag + math.ceil(mismatch) + 1


def _parse_outline_polygon_macro(
    body_blocks: list[str], scale: int
) -> tuple[tuple[Point, ...], ...] | None:
    """Parse RS-274X Aperture Macro containing Outline Polygon primitive(s) (Code 4, e.g. EasyEDA Pro `%AMPolygonMacro*`)."""
    rings: list[tuple[Point, ...]] = []
    for blk in body_blocks:
        blk = blk.strip()
        if not blk or blk.startswith("0 "):
            continue
        parts = [p.strip() for p in blk.split(",")]
        if not parts or parts[0] != "4":
            return None
        if len(parts) < 9 or any("$" in p for p in parts):
            return None
        try:
            exposure = int(Decimal(parts[1]))
            n_verts = int(Decimal(parts[2]))
        except (InvalidOperation, ValueError):
            return None
        if exposure != 1 or n_verts < 3:
            return None
        expected_coords = 2 * (n_verts + 1)
        # Primitive 4 layout: 4, exposure, n_verts, x0, y0, ..., xn, yn [, rotation_deg]
        if len(parts) not in (3 + expected_coords, 4 + expected_coords):
            return None
        try:
            rot_deg = float(Decimal(parts[3 + expected_coords])) if len(parts) == 4 + expected_coords else 0.0
            rad = math.radians(rot_deg)
            cos_r, sin_r = math.cos(rad), math.sin(rad)
            ring: list[Point] = []
            for k in range(n_verts + 1):
                xv = float(Decimal(parts[3 + 2 * k]) * scale)
                yv = float(Decimal(parts[4 + 2 * k]) * scale)
                if abs(rot_deg) > 1e-9:
                    rx = round(xv * cos_r - yv * sin_r)
                    ry = round(xv * sin_r + yv * cos_r)
                else:
                    rx, ry = round(xv), round(yv)
                ring.append((rx, ry))
        except (InvalidOperation, ValueError, OverflowError):
            return None
        if ring[0] != ring[-1]:
            ring.append(ring[0])
        if len(ring) < 4:
            return None
        rings.append(tuple(ring))
    return tuple(rings) if rings else None


def parse_rs274x_gerber(
    text: str, layer_id: int, filename: str = "", *, sag_nm: int = 250
) -> GerberLayerData:
    layer = GerberLayerData(layer_id, filename, original=text)
    aps: dict[int, Aperture] = {}
    polygon_macros: dict[str, tuple[tuple[Point, ...], ...]] = {}
    ap = None
    unit = fmt = ""
    scale = MM
    dec = 4
    mode = 1
    dark = True
    end_seen = False
    cur = None
    contours = None
    region_start = None
    arc_in_region = False
    vertices = 0
    line = 1
    offset = 0
    cmd = ""

    def issue(code, hard=False):
        (layer.errors if hard else layer.gaps).add(code)
        layer.diagnostics.setdefault(code, {"line": line, "offset": offset, "command": cmd[:100]})

    def coord(raw):
        if len(raw.lstrip("+-")) > 10:
            raise OverflowError
        return round(Decimal(raw) * scale / (10**dec))

    def emit(kind, paths, where, interpolation):
        nonlocal vertices
        vertices += sum(map(len, paths))
        if vertices > MAX_VERTICES or len(layer.operations) >= MAX_OBJECTS:
            raise OverflowError
        op = Stroke(
            kind,
            tuple(tuple(p) for p in paths),
            None if kind == "region" else ap,
            dark,
            *where,
            len(layer.operations) + 1,
            unit,
            fmt,
            interpolation,
        )
        layer.operations.append(op)
        # Backward-compatible diagnostic views. Never compose copper from these lists.
        if kind == "region":
            layer.regions.extend([[(x / MM, y / MM) for x, y in p] for p in paths])
        elif kind == "flash":
            x, y = paths[0][0]
            layer.flashes.append(
                GerberFlash(x / MM, y / MM, ap.width / MM, ap.height / MM, ap.shape)
            )
        else:
            for (x, y), (u, v) in zip(paths[0], paths[0][1:], strict=False):
                layer.segments.append(GerberSegment(x / MM, y / MM, u / MM, v / MM, ap.width / MM))

    try:
        # Consume the entire stream, including incomplete tokens. A newline is not a delimiter.
        last = 0
        for token in re.finditer(r"%[^%]*%|[^%*]+\*?|[%*]", text):
            raw = token.group()
            offset = token.start() + len(raw) - len(raw.lstrip())
            line += text.count("\n", last, offset)
            last = offset
            cmd = raw.strip().replace("\r", "").replace("\n", "")
            if not cmd or cmd.startswith("G04"):
                continue
            if end_seen:
                issue("FAB_AFTER_END", True)
                break
            if cmd == "M02*":
                end_seen = True
                continue
            if cmd in ("%MOMM*%", "%MOIN*%", "G70*", "G71*"):
                if layer.operations or contours is not None or aps:
                    issue("FAB_UNSUPPORTED_FORMAT")
                unit = "IN" if cmd in ("%MOIN*%", "G70*") else "MM"
                scale = 25_400_000 if unit == "IN" else MM
                continue
            fs = re.fullmatch(r"%FSLAX(\d)(\d)Y\1\2\*%", cmd)
            if fs:
                if layer.operations or contours is not None:
                    issue("FAB_UNSUPPORTED_FORMAT")
                fmt = cmd
                dec = int(fs[2])
                continue
            if cmd.startswith("%TF.FileFunction,"):
                cu = re.fullmatch(
                    r"%TF.FileFunction,Copper,L(\d+),(Top|Inr|Bot)(?:,[^*]*)?\*%", cmd
                )
                if not cu or layer.declared_layer is not None:
                    issue("FAB_UNSUPPORTED_LAYER_DECLARATION")
                else:
                    layer.declared_layer = (int(cu[1]), cu[2], line)
                continue
            if cmd.startswith(("%TF.FilePolarity,Negative", "%IPNEG")):
                issue("FAB_UNSUPPORTED_NEGATIVE")
                continue
            if re.fullmatch(r"%(?:TF[.]|TA[.]|TO[.]|TD)[^*]*[*]%", cmd) or cmd in (
                "G75*",
                "G90*",
                "%IPPOS*%",
            ):
                continue
            if cmd in ("%LPD*%", "%LPC*%"):
                if contours is not None:
                    issue("FAB_INVALID_REGION", True)
                dark = cmd == "%LPD*%"
                continue
            add = re.fullmatch(r"%ADD(\d+)([CRO]),([0-9.X]+)\*%", cmd)
            if add:
                code, shape = int(add[1]), add[2]
                dims = [round(Decimal(x) * scale) for x in add[3].split("X")]
                n = 1 if shape == "C" else 2
                if (
                    not unit
                    or max(dims) > 10**11
                    or len(dims) not in (n, n + 1)
                    or min(dims) <= 0
                    or code in aps
                ):
                    issue("FAB_INVALID_APERTURE", True)
                    continue
                hole = dims[-1] if len(dims) > n else 0
                if hole >= min(dims[:n]):
                    issue("FAB_INVALID_APERTURE", True)
                aps[code] = Aperture(code, shape, dims[0], dims[n - 1], hole)
                continue
            if cmd.startswith("%AM") and cmd.endswith("*%"):
                am_inner = cmd[3:-2]
                am_blocks = [b for b in am_inner.split("*") if b.strip()]
                if am_blocks and unit:
                    m_name = am_blocks[0].strip()
                    parsed_rings = _parse_outline_polygon_macro(am_blocks[1:], scale)
                    if parsed_rings is not None and m_name:
                        polygon_macros[m_name] = parsed_rings
                        continue
            add_macro = re.fullmatch(r"%ADD(\d+)([A-Za-z_.$][A-Za-z0-9_.$]*)\*%", cmd)
            if add_macro and add_macro[2] in polygon_macros:
                code = int(add_macro[1])
                rings = polygon_macros[add_macro[2]]
                if not unit or code in aps:
                    issue("FAB_INVALID_APERTURE", True)
                    continue
                xs_m = [pt[0] for rg in rings for pt in rg]
                ys_m = [pt[1] for rg in rings for pt in rg]
                w_m = max(1, max(xs_m) - min(xs_m))
                h_m = max(1, max(ys_m) - min(ys_m))
                aps[code] = Aperture(code, "P", w_m, h_m, 0, polygons=rings)
                continue
            if cmd.startswith("%"):
                code = next(
                    (
                        code
                        for prefix, code in (
                            (("%AM", "%ADD"), "MACRO"),
                            (("%AB",), "BLOCK"),
                            (("%SR",), "REPEAT"),
                            (("%LM", "%LR", "%LS", "%MI", "%OF", "%SF", "%AS", "%IR"), "TRANSFORM"),
                            (("%FS",), "FORMAT"),
                        )
                        if cmd.startswith(prefix)
                    ),
                    "COMMAND",
                )
                issue("FAB_UNSUPPORTED_" + code)
                continue
            if cmd == "G36*":
                if contours is not None:
                    issue("FAB_INVALID_REGION", True)
                contours = []
                region_start = (line, offset)
                arc_in_region = False
                continue
            if cmd == "G37*":
                if not contours or any(len(p) < 4 or p[0] != p[-1] for p in contours):
                    issue("FAB_INVALID_REGION", True)
                else:
                    emit("region", contours, region_start, "mixed" if arc_in_region else "linear")
                contours = None
                continue
            select = re.fullmatch(r"(?:G54)?D(\d+)\*", cmd)
            if select and int(select[1]) >= 10:
                ap = aps.get(int(select[1]))
                if ap is None and "FAB_UNSUPPORTED_MACRO" not in layer.gaps:
                    issue("FAB_UNSUPPORTED_APERTURE")
                continue
            draw = re.fullmatch(
                r"(?:G0?([123]))?(?:X([+-]?\d+))?(?:Y([+-]?\d+))?(?:I([+-]?\d+))?(?:J([+-]?\d+))?(?:D0?([123]))?\*",
                cmd,
            )
            if not draw:
                issue("FAB_UNSUPPORTED_COMMAND")
                continue
            if draw[1]:
                mode = int(draw[1])
            if not draw[6]:
                if any(draw.groups()[1:5]) or not draw[1]:
                    issue("FAB_UNSUPPORTED_MODAL")
                continue
            if not fmt or not unit:
                issue("FAB_UNSUPPORTED_FORMAT")
            layer.quantum_nm = max(1, math.ceil(scale / (10**dec)))
            if cur is None and not (draw[2] and draw[3]):
                issue("FAB_MISSING_COORDINATE", True)
                continue
            xy = tuple(coord(draw[k]) if draw[k] else cur[k - 2] for k in (2, 3))
            if max(map(abs, xy)) > 10**11:
                raise OverflowError
            d = draw[6]
            start, cur = cur, xy
            if d != "1" and (draw[4] or draw[5]):
                issue("FAB_UNSUPPORTED_COMMAND")
            if d == "2":
                if contours is not None:
                    contours.append([xy])
                continue
            if contours is None and ap is None:
                if "FAB_UNSUPPORTED_MACRO" not in layer.gaps:
                    issue("FAB_UNSUPPORTED_APERTURE")
                continue
            if d == "3":
                if contours is not None:
                    issue("FAB_INVALID_REGION", True)
                elif ap is not None and ap.shape == "P" and ap.polygons:
                    fx, fy = xy
                    translated = [
                        [(fx + px, fy + py) for px, py in rg]
                        for rg in ap.polygons
                    ]
                    emit("region", translated, (line, offset), "linear")
                    layer.flashes.append(
                        GerberFlash(fx / MM, fy / MM, ap.width / MM, ap.height / MM, "P")
                    )
                else:
                    emit("flash", [[xy]], (line, offset), "none")
                continue
            if start is None:
                issue("FAB_MISSING_COORDINATE", True)
                continue
            path = [start, xy]
            if mode != 1:
                try:
                    path, err = _arc(
                        start,
                        xy,
                        (coord(draw[4] or "0"), coord(draw[5] or "0")),
                        mode == 2,
                        sag_nm,
                        layer.quantum_nm,
                    )
                except ValueError:
                    issue("FAB_INVALID_ARC", True)
                    continue
                layer.arc_error_nm = max(layer.arc_error_nm, err)
            elif draw[4] or draw[5]:
                issue("FAB_UNSUPPORTED_COMMAND")
            if contours is not None:
                if not contours:
                    issue("FAB_INVALID_REGION", True)
                else:
                    contours[-1].extend(path[1:])
                    arc_in_region |= mode != 1
                    vertices += len(path) - 1
                    if vertices > MAX_VERTICES:
                        raise OverflowError
            elif ap.hole or ap.shape not in ("C", "R") or (mode != 1 and ap.shape != "C"):
                issue("FAB_UNSUPPORTED_APERTURE")
            else:
                emit("arc" if mode != 1 else "draw", [path], (line, offset), f"G0{mode}")
    except OverflowError:
        issue("FAB_GEOMETRY_LIMIT")
        return layer
    except (InvalidOperation, ValueError, IndexError):
        issue("FAB_INVALID_GERBER", True)
    if contours is not None:
        issue("FAB_INVALID_REGION", True)
    if not end_seen:
        issue("FAB_TRUNCATED_GERBER", True)
    return layer
