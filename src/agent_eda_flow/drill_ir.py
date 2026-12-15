"""Through-hole Excellon subset. A drill with unknown plating/span is not a conductor."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path


@dataclass
class DrillHit:
    x_mm: float
    y_mm: float
    diam_mm: float
    plated: bool | None
    source_file: str
    line: int = 0
    end_mm: tuple[float, float] | None = None
    span: tuple[int, int] | None = None
    through: bool = False
    quantum_nm: int = 1

    def key(self):
        return self.x_mm, self.y_mm, self.diam_mm, self.plated, self.end_mm, self.span, self.through


class UnknownDrill(ValueError):
    def __init__(self, code, line):
        self.code = code
        self.line = line
        super().__init__(f"{code} at line {line}")


def parse_excellon_drill(text: str, filename: str = "") -> list[DrillHit]:
    name = Path(filename).stem.upper()
    through = bool(re.search(r"(?:^|[_-])(?:PTH_THROUGH|NPTH)(?:[_-]|$)", name))
    plated = False if "NPTH" in name else True if "PTH" in name else None
    if re.search(r"BLIND|BURIED|MICROVIA|L\d+[_-]L?\d+", name):
        raise UnknownDrill("FAB_UNSUPPORTED_SPAN", 1)
    span = None
    scale = None
    fmt = None
    zeros = None
    tools = {}
    current = None
    hits = []
    pos = (None, None)
    ended = False
    limit = 50_000
    for line, raw in enumerate(text.splitlines(), 1):
        token = raw.strip().upper()
        if not token:
            continue
        if token.startswith(";"):
            info = re.search(r"FILEFUNCTION,(PLATED|NONPLATED),(\d+),(\d+),([A-Z]+)", token)
            if info:
                flag = info[1] == "PLATED"
                if info[4] not in ("PTH", "NPTH") or flag != (info[4] == "PTH"):
                    raise UnknownDrill("FAB_UNSUPPORTED_SPAN", line)
                if (plated is not None and plated != flag) or hits or span is not None:
                    raise UnknownDrill("FAB_DRILL_CONFLICT", line)
                span = (int(info[2]), int(info[3]))
                through, plated = True, flag
            elif token.startswith(";TYPE="):
                if token not in (";TYPE=PLATED", ";TYPE=NON_PLATED", ";TYPE=NONPLATED"):
                    raise UnknownDrill("FAB_UNSUPPORTED_SPAN", line)
                flag = token == ";TYPE=PLATED"
                if hits or (plated is not None and flag != plated):
                    raise UnknownDrill("FAB_DRILL_CONFLICT", line)
                plated = flag  # Plating says nothing about the depth.
            elif token.startswith(";LAYER:"):
                role = token.partition(":")[2].strip()
                if role not in {"PTH_THROUGH", "PTH_THROUGH_VIA", "NPTH", "NPTH_THROUGH"}:
                    raise UnknownDrill("FAB_UNSUPPORTED_SPAN", line)
                flag = role.startswith("PTH")
                if hits or (plated is not None and flag != plated):
                    raise UnknownDrill("FAB_DRILL_CONFLICT", line)
                plated, through = flag, True
            elif re.search(r"BLIND|BURIED|FILEFUNCTION|NON_PLATED|NPTH|TYPE=PLATED", token):
                raise UnknownDrill("FAB_UNSUPPORTED_SPAN", line)
            spec = re.search(r"FILE_FORMAT=(\d):(\d)", token)
            if spec:
                fmt = int(spec[1]), int(spec[2])
            continue
        if ended:
            raise ValueError("data after M30")
        if token == "M30":
            ended = True
            continue
        if token in {"M48", "%", "G90", "G05"}:
            continue
        units = re.fullmatch(r"(METRIC|INCH)(?:,(LZ|TZ))?(?:,(0+)\.(0+))?", token)
        if units:
            if hits or tools:
                raise UnknownDrill("FAB_UNSUPPORTED_DRILL", line)
            scale = 1 if units[1] == "METRIC" else 25.4
            zeros = units[2]
            if units[3]:
                fmt = len(units[3]), len(units[4])
            continue
        tool = re.fullmatch(r"(T\d+)C(\d*\.?\d+)", token)
        if tool and scale:
            value = float(tool[2]) * scale
            if not 0 < value <= 100 or tool[1] in tools:
                raise ValueError("invalid drill tool")
            tools[tool[1]] = value
            continue
        if re.fullmatch(r"T\d+", token):
            current = token
            continue
        if not scale or current not in tools or token.count("G85") > 1:
            raise UnknownDrill("FAB_UNSUPPORTED_DRILL", line)
        parts = token.split("G85")
        pts = []
        quantum = 1
        for part in parts:
            match = re.fullmatch(r"(?:X([-+]?\d*\.?\d+))?(?:Y([-+]?\d*\.?\d+))?", part)
            if not match or not part:
                raise UnknownDrill("FAB_UNSUPPORTED_DRILL", line)
            xy = []
            for i, num in enumerate(match.groups()):
                if num is None:
                    if pos[i] is None:
                        raise UnknownDrill("FAB_UNSUPPORTED_DRILL", line)
                    xy.append(pos[i])
                    continue
                if "." in num:
                    digits = len(num.partition(".")[2])
                    if fmt:
                        digits = max(fmt[1], digits)
                    v = float(num)
                elif fmt:
                    digits = fmt[1]
                    sign = -1 if num.startswith("-") else 1
                    raw_digits = num.lstrip("+-")
                    if len(raw_digits) > sum(fmt) or (
                        len(raw_digits) != sum(fmt) and zeros is None
                    ):
                        raise UnknownDrill("FAB_DRILL_FORMAT", line)
                    if zeros == "LZ":
                        raw_digits = raw_digits.ljust(sum(fmt), "0")
                    v = sign * int(raw_digits) / 10**digits
                else:
                    raise UnknownDrill("FAB_DRILL_FORMAT", line)
                if abs(v * scale) > 100_000:
                    raise ValueError("drill coordinate out of range")
                xy.append(round(v * scale, 6))
                quantum = max(quantum, round(scale * 1_000_000 / 10**digits))
            pos = tuple(xy)
            pts.append(pos)
        if len(hits) >= limit:
            raise UnknownDrill("FAB_GEOMETRY_LIMIT", line)
        hits.append(
            DrillHit(
                *pts[0],
                round(tools[current], 6),
                plated,
                filename,
                line,
                pts[1] if len(pts) > 1 else None,
                span,
                through,
                quantum,
            )
        )
    if not ended:
        raise ValueError("truncated drill file")
    return hits
