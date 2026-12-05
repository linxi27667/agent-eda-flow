"""EasyEDA Pro V4 Schematic Geometry & SDK Primitives."""

from __future__ import annotations

import re
from typing import Any

from .env_paths import SYS_LIB_UUID

OPC_UUIDS = {
    "IN": "bed46b7cdddf4defa46951916dc9c79a",
    "OUT": "22970181b9784aec90f48431d44fe574",
    "BI": "70a6d6e07799410ea05c3fa9610272d9",
}

OPC_ROTATION_TABLE: dict[tuple[str, str], int] = {
    ("LEFT", "IN"): 0,
    ("LEFT", "OUT"): 180,
    ("LEFT", "BI"): 180,
    ("RIGHT", "IN"): 180,
    ("RIGHT", "OUT"): 0,
    ("RIGHT", "BI"): 0,
}

HEX32_RE = re.compile(r"^[0-9a-f]{32}$", re.IGNORECASE)


def snap5(val: float | int) -> int:
    return int(round(float(val) / 5.0) * 5)


def is_valid_sys_lib_uuid(uuid_str: str) -> bool:
    return bool(HEX32_RE.match(uuid_str or ""))


def get_opc_spec(side: str, direction: str, net_name: str, x: float, y: float) -> dict[str, Any]:
    norm_side = side.strip().upper()
    norm_dir = direction.strip().upper()
    if (norm_side, norm_dir) not in OPC_ROTATION_TABLE:
        raise ValueError(f"Invalid (side, direction)=({side!r}, {direction!r}); expected LEFT/RIGHT and IN/OUT/BI.")
    if not net_name or not net_name.strip():
        raise ValueError("Off-Page-Connector net_name must not be empty.")
    return {
        "libraryUuid": SYS_LIB_UUID,
        "uuid": OPC_UUIDS[norm_dir],
        "side": norm_side,
        "direction": norm_dir,
        "net": net_name.strip(),
        "x": snap5(x),
        "y": snap5(y),
        "rotation": OPC_ROTATION_TABLE[(norm_side, norm_dir)],
    }


def compute_bento_frame_rect(
    element_boxes: list[tuple[float, float, float, float]],
    pad_left: float = 30.0,
    pad_right: float = 30.0,
    pad_bottom: float = 25.0,
    pad_top: float = 55.0,
) -> dict[str, int]:
    if not element_boxes:
        raise ValueError("element_boxes cannot be empty.")
    ux0 = min(b[0] for b in element_boxes)
    uy0 = min(b[1] for b in element_boxes)
    ux1 = max(b[2] for b in element_boxes)
    uy1 = max(b[3] for b in element_boxes)
    return {
        "minX": snap5(ux0 - pad_left - 2.5),
        "minY": snap5(uy0 - pad_bottom - 2.5),
        "maxX": snap5(ux1 + pad_right + 2.5),
        "maxY": snap5(uy1 + pad_top + 2.5),
    }


def check_boxes_against_frames(
    items: list[dict[str, Any]],
    wire_segments: list[tuple[float, float, float, float]],
    frames: list[dict[str, Any]],
    pad_inner: float = 4.0,
) -> list[str]:
    fboxes = [
        (
            f.get("id", ""),
            f.get("title", ""),
            float(f["rect"]["minX"]),
            float(f["rect"]["minY"]),
            float(f["rect"]["maxX"]),
            float(f["rect"]["maxY"]),
        )
        for f in frames
    ]

    def inside_any(bx0: float, by0: float, bx1: float, by1: float) -> bool:
        return any(
            bx0 >= fx0 + pad_inner and by0 >= fy0 + pad_inner and bx1 <= fx1 - pad_inner and by1 <= fy1 - pad_inner
            for _, _, fx0, fy0, fx1, fy1 in fboxes
        )

    overflows: list[str] = []
    for it in items:
        bx0, by0, bx1, by1 = it["box"]
        if not inside_any(bx0, by0, bx1, by1):
            overflows.append(f"{it['kind']} bbox=({bx0:.0f},{by0:.0f},{bx1:.0f},{by1:.0f}) overflows frame")
    for wx0, wy0, wx1, wy1 in wire_segments:
        if not inside_any(wx0, wy0, wx1, wy1):
            overflows.append(f"wire ({wx0:.0f},{wy0:.0f})->({wx1:.0f},{wy1:.0f}) crosses or exits frame")
    return overflows


def build_4pin_crystal_plan(
    cx: float,
    cy: float,
    xtal_pins: dict[str, dict[str, float]],
    left_cap_pins: tuple[tuple[float, float], tuple[float, float]],
    right_cap_pins: tuple[tuple[float, float], tuple[float, float]],
    left_sig: tuple[str, str],
    right_sig: tuple[str, str],
    xtal_pin_nums: tuple[str, str] = ("1", "3"),
    gnd_pin_nums: tuple[str, str] = ("2", "4"),
) -> dict[str, Any]:
    cx_s, cy_s = snap5(cx), snap5(cy)
    p0, p1 = xtal_pins[str(xtal_pin_nums[0])], xtal_pins[str(xtal_pin_nums[1])]
    p_xl, p_xr = (p0, p1) if p0["x"] < p1["x"] else (p1, p0)
    (cl_top_x, cl_top_y), (cl_bot_x, cl_bot_y) = left_cap_pins
    (cr_top_x, cr_top_y), (cr_bot_x, cr_bot_y) = right_cap_pins

    wires: list[list[int]] = []
    flags: list[tuple[str, str, int, int, int]] = []
    opcs: list[dict[str, Any]] = []

    opc_lx, opc_rx = cx_s - 95, cx_s + 95
    yl, yr = round(p_xl["y"]), round(p_xr["y"])

    wires.append([opc_lx, yl, round(cl_top_x), yl, round(p_xl["x"]), yl])
    wires.append([round(cl_top_x), round(cl_top_y), round(cl_top_x), yl])
    wires.append([round(cl_bot_x), round(cl_bot_y), round(cl_bot_x), snap5(cl_bot_y - 20)])
    flags.append(("GND", "GND", round(cl_bot_x), snap5(cl_bot_y - 20), 0))
    opcs.append(get_opc_spec("LEFT", left_sig[0], left_sig[1], opc_lx, yl))

    wires.append([round(p_xr["x"]), yr, round(cr_top_x), yr, opc_rx, yr])
    wires.append([round(cr_top_x), round(cr_top_y), round(cr_top_x), yr])
    wires.append([round(cr_bot_x), round(cr_bot_y), round(cr_bot_x), snap5(cr_bot_y - 20)])
    flags.append(("GND", "GND", round(cr_bot_x), snap5(cr_bot_y - 20), 0))
    opcs.append(get_opc_spec("RIGHT", right_sig[0], right_sig[1], opc_rx, yr))

    for gnum in gnd_pin_nums:
        gp = xtal_pins[str(gnum)]
        gx, gy = round(gp["x"]), round(gp["y"])
        step_x = gx - 15 if gx < cx_s else gx + 15
        if gy >= cy_s:
            gnd_y = snap5(gy + 20)
            wires.append([gx, gy, step_x, gy, step_x, gnd_y])
            flags.append(("GND", "GND", step_x, gnd_y, 180))
        else:
            gnd_y = snap5(gy - 15)
            wires.append([gx, gy, step_x, gy, step_x, gnd_y])
            flags.append(("GND", "GND", step_x, gnd_y, 0))

    return {"wires": wires, "flags": flags, "opcs": opcs}


def compute_pin_gap_bridges(
    old_pins: dict[str, tuple[float, float]],
    new_pins: dict[str, tuple[float, float]],
) -> list[list[int]]:
    bridges: list[list[int]] = []
    for pno, (ox, oy) in old_pins.items():
        if pno not in new_pins:
            continue
        nx, ny = new_pins[pno]
        if abs(ox - nx) >= 1.0 or abs(oy - ny) >= 1.0:
            if round(ox) == round(nx) or round(oy) == round(ny):
                bridges.append([round(nx), round(ny), round(ox), round(oy)])
            else:
                bridges.append([round(nx), round(ny), round(ox), round(ny), round(ox), round(oy)])
    return bridges
