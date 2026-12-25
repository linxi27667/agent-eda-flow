"""Regression tests for v4.6 schematic & topology hardening (PP2–PP8)."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from agent_eda_flow import sch_builder
from agent_eda_flow.audit import VALID_PREFIX_RE, audit_enet_data
from agent_eda_flow.carbon_topologies import (
    _detect_sync_buck,
    _detect_usbc_entry,
    _wire_sync_buck,
    _wire_usbc_entry,
)
from agent_eda_flow.sch_builder import (
    _align_live_split_syslib_devices,
    _find_pinout_with_syslib_fallback,
    build_schematic_from_spec,
    resolve_multi_unit_splits,
)
from agent_eda_flow.sch_topology_layout import route_datasheet_schematic_wires


def _pt_on_seg(px: float, py: float, x1: float, y1: float, x2: float, y2: float, eps: float = 0.5) -> bool:
    dx, dy = x2 - x1, y2 - y1
    l2 = dx * dx + dy * dy
    if l2 <= 1e-9:
        return math.hypot(px - x1, py - y1) <= eps
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / l2))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy)) <= eps


def _segs_intersect(
    a1: tuple[float, float],
    a2: tuple[float, float],
    b1: tuple[float, float],
    b2: tuple[float, float],
    eps: float = 0.5,
) -> bool:
    """Return True if two orthogonal segments touch/cross anywhere (endpoints, T-junctions, overlaps, or crosses)."""
    if (
        _pt_on_seg(a1[0], a1[1], b1[0], b1[1], b2[0], b2[1], eps)
        or _pt_on_seg(a2[0], a2[1], b1[0], b1[1], b2[0], b2[1], eps)
        or _pt_on_seg(b1[0], b1[1], a1[0], a1[1], a2[0], a2[1], eps)
        or _pt_on_seg(b2[0], b2[1], a1[0], a1[1], a2[0], a2[1], eps)
    ):
        return True
    ah = abs(a1[1] - a2[1]) < 0.05
    bh = abs(b1[1] - b2[1]) < 0.05
    if ah == bh:
        return False
    if ah:
        hy, hx1, hx2 = a1[1], min(a1[0], a2[0]), max(a1[0], a2[0])
        vx, vy1, vy2 = b1[0], min(b1[1], b2[1]), max(b1[1], b2[1])
    else:
        hy, hx1, hx2 = b1[1], min(b1[0], b2[0]), max(b1[0], b2[0])
        vx, vy1, vy2 = a1[0], min(a1[1], a2[1]), max(a1[1], a2[1])
    return (hx1 - eps <= vx <= hx2 + eps) and (vy1 - eps <= hy <= vy2 + eps)


def _expand_segments(wires: list[tuple[str, list[tuple[float, float]]]]) -> list[tuple[str, tuple[float, float], tuple[float, float]]]:
    out: list[tuple[str, tuple[float, float], tuple[float, float]]] = []
    for net, verts in wires:
        for a, b in zip(verts, verts[1:], strict=False):
            if math.hypot(a[0] - b[0], a[1] - b[1]) > 0.05:
                out.append((net, a, b))
    return out


def _build_points_2pin(placed: dict[str, tuple[float, float, int]], parts: dict[str, dict[str, Any]], ref: str, span: float = 20.0) -> dict[str, dict[str, Any]]:
    cx, cy, rot = placed[ref]
    rad = math.radians(rot)
    ca, sa = math.cos(rad), math.sin(rad)
    p1x, p1y = cx + (-span) * ca, cy + (-span) * sa
    p2x, p2y = cx + span * ca, cy + span * sa
    return {
        "1": {"x": round(p1x, 2), "y": round(p1y, 2), "cx": cx, "cy": cy, "net": parts[ref]["pins"]["1"]},
        "2": {"x": round(p2x, 2), "y": round(p2y, 2), "cx": cx, "cy": cy, "net": parts[ref]["pins"]["2"]},
    }


def _build_usblc6_points(placed: dict[str, tuple[float, float, int]], parts: dict[str, dict[str, Any]], ref: str, pin_x: float = 55.0) -> dict[str, dict[str, Any]]:
    cx, cy, _rot = placed[ref]
    coords = {
        "1": (-pin_x, 10.0),
        "2": (-pin_x, 0.0),
        "3": (-pin_x, -10.0),
        "4": (pin_x, -10.0),
        "5": (pin_x, 0.0),
        "6": (pin_x, 10.0),
    }
    return {
        pno: {"x": cx + dx, "y": cy + dy, "cx": cx, "cy": cy, "net": parts[ref]["pins"][pno]}
        for pno, (dx, dy) in coords.items()
    }


def _assert_no_foreign_net_shorts(
    wires: list[tuple[str, list[tuple[float, float]]]],
    flags: list[tuple[str, tuple[float, float], str]],
    ports: list[tuple[str, tuple[float, float], str, int]],
    points: dict[str, dict[str, Any]],
) -> None:
    """Assert zero flag-on-foreign-wire, port-on-foreign-wire, or pin-on-foreign-wire shorts."""
    segs = _expand_segments(wires)
    # 1. Power/GND flags must never touch a foreign-net wire or foreign-net flag body
    for f_net, (fx, fy), f_kind in flags:
        f_box = (fx - 8.0, fy - 18.0, fx + 8.0, fy) if f_kind == "down" else (fx - 8.0, fy, fx + 8.0, fy + 14.0)
        for s_net, a, b in segs:
            if s_net.upper() == f_net.upper():
                continue
            assert not _pt_on_seg(fx, fy, a[0], a[1], b[0], b[1], eps=1.5), (
                f"SHORT: flag {f_net}@({fx},{fy}) touched wire {s_net} {a}->{b}"
            )
            # Sample inside flag symbol body too
            for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
                sx = a[0] + (b[0] - a[0]) * frac
                sy = a[1] + (b[1] - a[1]) * frac
                assert not (f_box[0] < sx < f_box[2] and f_box[1] < sy < f_box[3]), (
                    f"FLAG_BODY_HIT: wire {s_net} {a}->{b} hits flag {f_net} box {f_box}"
                )
    # 2. Ports must never touch a foreign-net wire
    for p_net, (px, py), _pk, _dx in ports:
        for s_net, a, b in segs:
            if s_net.upper() == p_net.upper():
                continue
            assert not _pt_on_seg(px, py, a[0], a[1], b[0], b[1], eps=1.5), (
                f"SHORT: port {p_net}@({px},{py}) touched wire {s_net} {a}->{b}"
            )
    # 3. Pins must never touch a foreign-net wire
    for ref, pmap in points.items():
        for pno, info in pmap.items():
            pn = str(info["net"]).strip().upper()
            if not pn or pn == "NC":
                continue
            for s_net, a, b in segs:
                if s_net.upper() == pn:
                    continue
                assert not _pt_on_seg(info["x"], info["y"], a[0], a[1], b[0], b[1], eps=1.5), (
                    f"SHORT: pin {ref}.{pno} ({pn})@({info['x']},{info['y']}) touched wire {s_net} {a}->{b}"
                )


def _assert_zero_foreign_crossings_in_pair(
    wires: list[tuple[str, list[tuple[float, float]]]],
    net_a: str,
    net_b: str,
) -> None:
    segs = _expand_segments(wires)
    for na, a1, a2 in segs:
        if na.upper() != net_a.upper():
            continue
        for nb, b1, b2 in segs:
            if nb.upper() != net_b.upper():
                continue
            assert not _segs_intersect(a1, a2, b1, b2), (
                f"CROSS/SHORT between {net_a} ({a1}->{a2}) and {net_b} ({b1}->{b2})"
            )


# ---------------------------------------------------------------------------
# PP4 [P0]: Dual-USBLC6 USB-C entry must never short USB0_CC1 <-> VBUS_5V
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("pin_x", [55.0, 65.0])  # C2687116 (±55) and C7519 (±65)
def test_pp4_usbc_dual_usblc6_no_cc_vbus_short(pin_x: float) -> None:
    parts: dict[str, dict[str, Any]] = {
        "CN1": {
            "ref_prefix": "CN",
            "mpn": "TYPE-C-31-M-12",
            "value": "TYPE-C-OTG",
            "pins": {
                "1": "GND", "2": "GND", "3": "GND", "4": "GND",
                "A1B12": "GND", "B1A12": "GND",
                "A4B9": "VBUS_RAW", "B4A9": "VBUS_RAW",
                "A5": "USB0_CC1", "B5": "USB0_CC2",
                "A6": "USB0_DP", "B6": "USB0_DP",
                "A7": "USB0_DN", "B7": "USB0_DN",
                "A8": "NC", "B8": "NC",
            },
        },
        "F1": {"ref_prefix": "F", "mpn": "BSMD1206-200", "value": "2A", "pins": {"1": "VBUS_RAW", "2": "VBUS_5V"}},
        "C1": {"ref_prefix": "C", "mpn": "22uF", "value": "22uF", "pins": {"1": "VBUS_5V", "2": "GND"}},
        "R1": {"ref_prefix": "R", "mpn": "5.1k", "value": "5.1k", "pins": {"1": "USB0_CC1", "2": "GND"}},
        "R2": {"ref_prefix": "R", "mpn": "5.1k", "value": "5.1k", "pins": {"1": "USB0_CC2", "2": "GND"}},
        "U10": {
            "ref_prefix": "U",
            "mpn": "USBLC6-2SC6",
            "value": "USBLC6-2SC6",
            "pins": {"1": "USB0_DP", "2": "GND", "3": "USB0_DN", "4": "USB0_DN", "5": "VBUS_5V", "6": "USB0_DP"},
        },
        "U21": {
            "ref_prefix": "U",
            "mpn": "USBLC6-2SC6",
            "value": "USBLC6-2SC6",
            "pins": {"1": "USB0_CC1", "2": "GND", "3": "USB0_CC2", "4": "USB0_CC2", "5": "VBUS_5V", "6": "USB0_CC1"},
        },
    }
    hit = _detect_usbc_entry(parts)
    assert hit is not None
    placed, topo = hit
    assert topo["esd_ref"] == "U10"
    assert topo["esd_cc"] == "U21"

    cx_cn, cy_cn, _ = placed["CN1"]
    cn_offsets = {
        "1": (-40, 30), "2": (-40, 10), "3": (-40, -10), "4": (-40, -30),
        "A1B12": (40, 55), "A4B9": (40, 45), "A5": (40, 35), "A6": (40, 25),
        "A7": (40, 15), "B6": (40, 5), "B7": (40, -5), "A8": (40, -15),
        "B8": (40, -25), "B5": (40, -35), "B4A9": (40, -45), "B1A12": (40, -55),
    }
    points: dict[str, dict[str, Any]] = {
        "CN1": {
            pno: {"x": cx_cn + dx, "y": cy_cn + dy, "cx": cx_cn, "cy": cy_cn, "net": parts["CN1"]["pins"][pno]}
            for pno, (dx, dy) in cn_offsets.items()
        },
        "F1": _build_points_2pin(placed, parts, "F1"),
        "C1": _build_points_2pin(placed, parts, "C1"),
        "R1": _build_points_2pin(placed, parts, "R1"),
        "R2": _build_points_2pin(placed, parts, "R2"),
        "U10": _build_usblc6_points(placed, parts, "U10", pin_x=pin_x),
        "U21": _build_usblc6_points(placed, parts, "U21", pin_x=pin_x),
    }
    wires, flags, ports = _wire_usbc_entry(topo, points)
    _assert_no_foreign_net_shorts(wires, flags, ports, points)
    _assert_zero_foreign_crossings_in_pair(wires, "USB0_CC1", "VBUS_5V")
    _assert_zero_foreign_crossings_in_pair(wires, "USB0_CC2", "VBUS_5V")
    _assert_zero_foreign_crossings_in_pair(wires, "USB0_DP", "VBUS_5V")
    _assert_zero_foreign_crossings_in_pair(wires, "USB0_DN", "VBUS_5V")
    # Both CC1 and CC2 exit cleanly as BI Off-Page Connectors
    assert {p[0] for p in ports if p[0] in {"USB0_CC1", "USB0_CC2"}} == {"USB0_CC1", "USB0_CC2"}


def test_pp4_usbc_non_interleaved_esd_ref_and_single_sided_esd_cc() -> None:
    parts: dict[str, dict[str, Any]] = {
        "CN1": {
            "ref_prefix": "CN",
            "mpn": "TYPE-C-31-M-12",
            "value": "TYPE-C",
            "pins": {
                "1": "GND", "2": "GND", "3": "GND", "4": "GND",
                "A1B12": "GND", "B1A12": "GND",
                "A4B9": "VBUS_RAW", "B4A9": "VBUS_RAW",
                "A5": "USB0_CC1", "B5": "USB0_CC2",
                "A6": "USB0_DP", "B6": "USB0_DP",
                "A7": "USB0_DN", "B7": "USB0_DN",
                "A8": "NC", "B8": "NC",
            },
        },
        "F1": {"ref_prefix": "F", "mpn": "BSMD1206-200", "value": "2A", "pins": {"1": "VBUS_RAW", "2": "VBUS_5V"}},
        "R1": {"ref_prefix": "R", "mpn": "5.1k", "value": "5.1k", "pins": {"1": "USB0_CC1", "2": "GND"}},
        "R2": {"ref_prefix": "R", "mpn": "5.1k", "value": "5.1k", "pins": {"1": "USB0_CC2", "2": "GND"}},
        "U10": {
            "ref_prefix": "U",
            "mpn": "USBLC6-2SC6",
            "value": "USBLC6-2SC6",
            "pins": {"1": "USB0_DP", "2": "GND", "3": "USB0_DN", "4": "USB0_DN", "5": "VBUS_5V", "6": "USB0_DP"},
        },
        "U21": {
            "ref_prefix": "U",
            "mpn": "USBLC6-2SC6",
            "value": "USBLC6-2SC6",
            "pins": {"1": "USB0_CC1", "2": "GND", "3": "USB0_CC2", "4": "NC", "5": "VBUS_5V", "6": "NC"},
        },
    }
    hit = _detect_usbc_entry(parts)
    assert hit is not None
    placed, topo = hit
    cx_cn, cy_cn, _ = placed["CN1"]
    # Non-interleaved DP/DN pin ordering (A6, B6 above A7, B7)
    cn_offsets = {
        "1": (-40, 30), "2": (-40, 10), "3": (-40, -10), "4": (-40, -30),
        "A1B12": (40, 55), "A4B9": (40, 45), "A5": (40, 35), "A6": (40, 25),
        "B6": (40, 15), "A7": (40, 5), "B7": (40, -5), "A8": (40, -15),
        "B8": (40, -25), "B5": (40, -35), "B4A9": (40, -45), "B1A12": (40, -55),
    }
    points: dict[str, dict[str, Any]] = {
        "CN1": {
            pno: {"x": cx_cn + dx, "y": cy_cn + dy, "cx": cx_cn, "cy": cy_cn, "net": parts["CN1"]["pins"][pno]}
            for pno, (dx, dy) in cn_offsets.items()
        },
        "F1": _build_points_2pin(placed, parts, "F1"),
        "R1": _build_points_2pin(placed, parts, "R1"),
        "R2": _build_points_2pin(placed, parts, "R2"),
        "U10": _build_usblc6_points(placed, parts, "U10", pin_x=55.0),
        "U21": _build_usblc6_points(placed, parts, "U21", pin_x=55.0),
    }
    wires, flags, ports = _wire_usbc_entry(topo, points)
    _assert_no_foreign_net_shorts(wires, flags, ports, points)
    _assert_zero_foreign_crossings_in_pair(wires, "USB0_DP", "VBUS_5V")
    _assert_zero_foreign_crossings_in_pair(wires, "USB0_CC1", "VBUS_5V")
    _assert_zero_foreign_crossings_in_pair(wires, "USB0_CC2", "VBUS_5V")


# ---------------------------------------------------------------------------
# PP5 [P1]: _wire_sync_buck keeps EN outside SY8089AAAC 45-unit pin zone
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("with_en_pd", [False, True])
def test_pp5_sync_buck_en_clears_pin_zone(with_en_pd: bool) -> None:
    parts: dict[str, dict[str, Any]] = {
        "U2": {
            "ref_prefix": "U",
            "mpn": "SY8089AAAC",
            "value": "SY8089AAAC",
            "pins": {"1": "BUCK_3V3_EN", "2": "GND", "3": "BUCK_3V3_LX", "4": "VBUS_5V", "5": "BUCK_3V3_FB"},
        },
        "L1": {"ref_prefix": "L", "mpn": "2.2uH", "value": "2.2uH", "pins": {"1": "BUCK_3V3_LX", "2": "VDD_3V3"}},
        "C1": {"ref_prefix": "C", "mpn": "10uF", "value": "10uF", "pins": {"1": "VBUS_5V", "2": "GND"}},
        "C2": {"ref_prefix": "C", "mpn": "22uF", "value": "22uF", "pins": {"1": "VDD_3V3", "2": "GND"}},
        "R1": {"ref_prefix": "R", "mpn": "100k", "value": "100k", "pins": {"1": "VBUS_5V", "2": "BUCK_3V3_EN"}},
        "R2": {"ref_prefix": "R", "mpn": "45.3k", "value": "45.3k", "pins": {"1": "VDD_3V3", "2": "BUCK_3V3_FB"}},
        "R3": {"ref_prefix": "R", "mpn": "10k", "value": "10k", "pins": {"1": "BUCK_3V3_FB", "2": "GND"}},
    }
    if with_en_pd:
        parts["R4"] = {"ref_prefix": "R", "mpn": "100k", "value": "100k", "pins": {"1": "BUCK_3V3_EN", "2": "GND"}}

    hit = _detect_sync_buck(parts)
    assert hit is not None
    placed, topo = hit
    assert placed["U2"][2] == 180

    # Real SYS_LIB SY8089AAAC geometry rotated 180 deg around (0, 0)
    points: dict[str, dict[str, Any]] = {
        "U2": {
            "1": {"x": 40.0, "y": -10.0, "cx": 0.0, "cy": 0.0, "net": "BUCK_3V3_EN"},
            "2": {"x": 40.0, "y": 0.0, "cx": 0.0, "cy": 0.0, "net": "GND"},
            "3": {"x": 40.0, "y": 10.0, "cx": 0.0, "cy": 0.0, "net": "BUCK_3V3_LX"},
            "4": {"x": -40.0, "y": 10.0, "cx": 0.0, "cy": 0.0, "net": "VBUS_5V"},
            "5": {"x": -40.0, "y": -10.0, "cx": 0.0, "cy": 0.0, "net": "BUCK_3V3_FB"},
        },
        **{ref: _build_points_2pin(placed, parts, ref) for ref in parts if ref != "U2"},
    }
    wires, flags, ports = _wire_sync_buck(topo, points)
    _assert_no_foreign_net_shorts(wires, flags, ports, points)

    # Pin zone of U2 (bbox [-40, -22, 40, 22]) expanded by 45 units -> [-85, -67, 85, 67]
    pz = (-85.0, -67.0, 85.0, 67.0)
    segs = _expand_segments(wires)
    for na, a1, a2 in segs:
        for nb, b1, b2 in segs:
            if na >= nb:
                continue
            ah = abs(a1[1] - a2[1]) < 0.05
            bv = abs(b1[0] - b2[0]) < 0.05
            av = abs(a1[0] - a2[0]) < 0.05
            bh = abs(b1[1] - b2[1]) < 0.05
            if ah and bv:
                hy, hx1, hx2 = a1[1], min(a1[0], a2[0]), max(a1[0], a2[0])
                vx, vy1, vy2 = b1[0], min(b1[1], b2[1]), max(b1[1], b2[1])
            elif av and bh:
                hy, hx1, hx2 = b1[1], min(b1[0], b2[0]), max(b1[0], b2[0])
                vx, vy1, vy2 = a1[0], min(a1[1], a2[1]), max(a1[1], a2[1])
            else:
                continue
            if (hx1 + 1.0 < vx < hx2 - 1.0) and (vy1 + 1.0 < hy < vy2 - 1.0):
                assert not (pz[0] <= vx <= pz[2] and pz[1] <= hy <= pz[3]), (
                    f"G_SCH10 pin-zone crossing at ({vx},{hy}) between {na} and {nb}"
                )


# ---------------------------------------------------------------------------
# PP2 [P1]: Unified cache lookup + live hydration before split in Case B
# ---------------------------------------------------------------------------
def test_pp2_unified_pinout_cache_and_case_b_hydration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty_hyd = tmp_path / "hydrated_pinouts.json"
    syslib_geo = tmp_path / "agent-eda-syslib-geo-cache-v1.json"
    pins = [
        {"pinNumber": f"A{i + 1}", "pinName": f"IO_{i}", "side": "left", "direction": "IN"}
        for i in range(64)
    ]
    pads = [
        {"padNumber": f"A{i + 1}", "x": (i % 8) * 25.0, "y": (i // 8) * 25.0, "width": 12.0, "height": 12.0}
        for i in range(64)
    ]
    syslib_geo.write_text(
        json.dumps(
            {
                json.dumps(["C9988776", "", ""]): {
                    "name": "SOC_TEST64",
                    "uuid": "dev_uuid_64",
                    "libraryUuid": "lib_uuid_01",
                    "designator": "U?",
                    "supplierId": "C9988776",
                    "symbolName": "SOC_TEST64",
                    "footprintName": "BGA-64_L8.0-W8.0-P0.65-BL",
                    "manufacturer": "TestSemi",
                    "description": "64-ball test SoC",
                    "supplierFootprint": "BGA-64_8x8x0.65P",
                    "symbol": {"pins": pins},
                    "footprint": {"pads": pads, "bbox": [-100, -100, 100, 100]},
                }
            }
        ),
        encoding="utf-8",
    )

    hit = _find_pinout_with_syslib_fallback(
        "C9988776",
        hydrated_cache_path=empty_hyd,
        syslib_cache_path=syslib_geo,
    )
    assert hit is not None
    assert hit["mpn"] == "SOC_TEST64"
    assert hit["footprintName"] == "BGA-64_L8.0-W8.0-P0.65-BL"
    assert hit["manufacturer"] == "TestSemi"
    assert hit["supplierFootprint"] == "BGA-64_8x8x0.65P"
    assert hit["description"] == "64-ball test SoC"
    assert hit["libraryUuid"] == "lib_uuid_01"
    assert len(hit["pins"]) == 64

    # Verify Case B (use_client_lib=True) invokes hydrate_device_pinout_live() before split when missing!
    calls: list[str] = []

    def _fake_hydrate(ident: str, *, cache_path: Path | None = None, force_live: bool = False) -> dict[str, Any]:
        calls.append(ident)
        assert cache_path == empty_hyd
        return {
            "mpn": "SOC_HYDRATED",
            "lcsc": "C8877665",
            "uuid": "uuid_hyd_64",
            "libraryUuid": "lib_hyd",
            "footprintName": "BGA-64_REAL_FP",
            "manufacturer": "HydSemi",
            "description": "Hydrated test SoC",
            "supplierFootprint": "BGA-64_P0.65",
            "pins": [{"num": f"B{i + 1}", "name": f"SIG_{i}", "side": "left"} for i in range(64)],
            "pads": [[f"B{i + 1}", (i % 8) * 25.0, (i // 8) * 25.0, 12.0, 12.0] for i in range(64)],
            "outline": [-100, -100, 100, 100],
        }

    monkeypatch.setattr(sch_builder, "hydrate_device_pinout_live", _fake_hydrate)
    dp_in = [
        {
            "id": "U1",
            "ic": "SOC_HYDRATED",
            "lcsc": "C8877665",
            "mpn": "SOC_HYDRATED",
            "value": "SOC_HYDRATED",
            "autoNC": True,
            "pins": {"B1": "CLK_IN", "B2": "GND"},
        }
    ]
    blocks = [{"title": "CORE", "sheet": 1, "parts": ["U1"]}]
    res_parts, _res_blocks, mu_map = resolve_multi_unit_splits(
        dp_in,
        blocks,
        use_client_lib=True,
        auto_multi_unit=True,
        auto_hydrate=True,
        hydrated_cache_path=empty_hyd,
        syslib_cache_path=syslib_geo,
    )
    assert calls == ["C8877665"]
    assert "U1" in mu_map
    assert res_parts[0]["footprint"]["name"] == "BGA-64_REAL_FP"
    assert res_parts[0]["manufacturer"] == "HydSemi"
    assert res_parts[0]["supplierFootprint"] == "BGA-64_P0.65"
    assert res_parts[0]["description"] == "Hydrated test SoC"


# ---------------------------------------------------------------------------
# PP6 [P1]: _align_live_split_syslib_devices removes ATTRMATCHCODE mismatches
# ---------------------------------------------------------------------------
def test_pp6_align_live_split_syslib_devices(tmp_path: Path) -> None:
    def _rec(h: dict[str, Any], b: dict[str, Any]) -> str:
        return json.dumps(h, separators=(",", ":")) + "||" + json.dumps(b, ensure_ascii=False, separators=(",", ":")) + "|"

    esch = tmp_path / "sch" / "Schematic1" / "P1.esch2"
    esch.parent.mkdir(parents=True)
    lines = [
        _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "FOOTPRINT", "uuid": "fp_u1"}),
        _rec({"type": "META", "ticket": 2, "id": "META"}, {"title": "FP_U1_K230D"}),
        _rec({"type": "DOCHEAD", "ticket": 3}, {"docType": "DEVICE", "uuid": "dev_u1"}),
        _rec(
            {"type": "META", "ticket": 4, "id": "META"},
            {
                "title": "K230D",
                "source": "fake_src|owner",
                "attributes": {
                    "Designator": "U?",
                    "Name": "K230D",
                    "Value": "K230D",
                    "Footprint": "fp_u1",
                    "FootprintName": json.dumps({"name": "FP_U1_K230D", "uuid": "fp_u1", "source": ""}),
                    "Add into BOM": "yes",
                    "Convert to PCB": "yes",
                },
            },
        ),
        _rec({"type": "DOCHEAD", "ticket": 5}, {"docType": "SCH_PAGE", "uuid": "page_1"}),
        _rec({"type": "COMPONENT", "ticket": 6, "id": "cid_u1"}, {"deviceUuid": "dev_u1", "footprintUuid": "fp_u1"}),
        _rec({"type": "ATTR", "ticket": 7, "id": "a1"}, {"parentId": "cid_u1", "key": "Designator", "value": "U1.PWR"}),
        _rec({"type": "ATTR", "ticket": 8, "id": "a2"}, {"parentId": "cid_u1", "key": "Value", "value": "K230D"}),
        _rec({"type": "ATTR", "ticket": 9, "id": "a3"}, {"parentId": "cid_u1", "key": "Add into BOM", "value": "yes"}),
        _rec({"type": "ATTR", "ticket": 10, "id": "a4"}, {"parentId": "cid_u1", "key": "Convert to PCB", "value": "yes"}),
        _rec({"type": "ATTR", "ticket": 11, "id": "a5"}, {"parentId": "cid_u1", "key": "Footprint", "value": "FP_U1_K230D"}),
    ]
    esch.write_text("\n".join(lines) + "\n", encoding="utf-8")

    updated = _align_live_split_syslib_devices(
        tmp_path,
        {
            "U1": {
                "designator": "U",
                "mpn": "K230D",
                "lcsc": "C42414902",
                "supplier": "LCSC",
                "manufacturer": "Canaan(嘉楠)",
                "description": "CPU内核:RISC-V;CPU最大主频:1.6GHz;CPU位数:64 Bit;",
                "supplierFootprint": "BGA-256_11x11x0.65P",
                "footprintName": "BGA-256_L11.0-W11.0-P0.65-BL",
                "deviceUuid": "3de67e721b054813a1d4c82dedf99f72",
                "libraryUuid": "0819f05c4eef4c71ace90d822a990e87",
                "deviceSource": "",
                "dnp": False,
            }
        },
    )
    assert updated >= 6

    recs = [
        (json.loads(ln.split("||", 1)[0]), json.loads(ln.split("||", 1)[1].rstrip("|")))
        for ln in esch.read_text(encoding="utf-8").splitlines()
    ]
    fp_meta = next(b for h, b in recs if h["type"] == "META" and b.get("title") == "BGA-256_L11.0-W11.0-P0.65-BL")
    assert fp_meta["title"] == "BGA-256_L11.0-W11.0-P0.65-BL"
    dev_meta = next(b for h, b in recs if h["type"] == "META" and b.get("title") == "K230D")
    assert dev_meta["source"] == "3de67e721b054813a1d4c82dedf99f72|0819f05c4eef4c71ace90d822a990e87"
    da = dev_meta["attributes"]
    assert da["Name"] == "={Manufacturer Part}"
    assert da["Manufacturer"] == "Canaan(嘉楠)"
    assert da["Supplier Footprint"] == "BGA-256_11x11x0.65P"
    assert da["Description"].startswith("CPU内核:RISC-V")
    assert "Value" not in da
    assert json.loads(da["FootprintName"])["name"] == "BGA-256_L11.0-W11.0-P0.65-BL"

    sch_attrs = {b["key"]: b["value"] for h, b in recs if h["type"] == "ATTR"}
    assert "Value" not in sch_attrs
    assert "Add into BOM" not in sch_attrs
    assert "Convert to PCB" not in sch_attrs
    assert sch_attrs["Footprint"] is None


# ---------------------------------------------------------------------------
# PP3 [P2]: schematic_units bypasses decompose_carbon_subblocks only on split units
# ---------------------------------------------------------------------------
def test_pp3_schematic_units_scopes_decompose_bypass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen_block_titles: list[str] = []

    def _spy_decompose(design_parts: list[dict[str, Any]], norm_blocks: list[dict[str, Any]], **_kw: Any) -> list[dict[str, Any]]:
        seen_block_titles.extend(str(b["title"]) for b in norm_blocks)
        return norm_blocks

    monkeypatch.setattr(sch_builder, "decompose_carbon_subblocks", _spy_decompose)

    # 8-pin synthetic IC split into 2 units on Sheet 1, plus an unrelated peripheral block on Sheet 2
    u1_pins = {str(i): (f"SIG_{i}" if i <= 4 else ("VDD_3V3" if i <= 6 else "GND")) for i in range(1, 9)}
    spec = {
        "board_name": "PP3_Scope_Test",
        "preset": "carbon-a4",
        "schematic_only": True,
        "sheets": ["Core", "Peripherals"],
        "blocks": [
            {"sheet": 1, "title": "Core_U1", "parts": ["U1"]},
            {"sheet": 2, "title": "Periphs", "parts": ["R1", "R2"]},
        ],
        "schematic_units": {
            "U1": [
                {"id": "1", "name": "IO", "sheet": 1, "block": "Core_U1", "pins": ["1", "2", "3", "4"]},
                {"id": "P", "name": "PWR", "sheet": 1, "block": "Core_U1_PWR", "power": True, "pins": ["5", "6", "7", "8"]},
            ]
        },
        "parts": [
            {
                "id": "U1",
                "ref_prefix": "U",
                "mpn": "MINI_SOC",
                "value": "MINI_SOC",
                "sheet": 1,
                "footprint": {"auto": "SOP8"},
                "pin_defs": {str(i): (f"IO{i}" if i <= 4 else ("VDD" if i <= 6 else "GND")) for i in range(1, 9)},
                "pins": u1_pins,
            },
            {"id": "R1", "ref_prefix": "R", "value": "10k", "footprint": "R0603", "sheet": 2, "pins": {"1": "VDD_3V3", "2": "SIG_1"}},
            {"id": "R2", "ref_prefix": "R", "value": "10k", "footprint": "R0603", "sheet": 2, "pins": {"1": "VDD_3V3", "2": "SIG_2"}},
        ],
    }
    res = build_schematic_from_spec(spec, tmp_path / "pp3_proj", use_client_lib=False)
    assert res["eprj3_validate_ok"] is True
    assert "Periphs" in seen_block_titles
    assert "Core_U1" not in seen_block_titles


# ---------------------------------------------------------------------------
# PP7 [P2]: Multi-rail power:true unit allocates distinct horizontal flag columns
# ---------------------------------------------------------------------------
def test_pp7_multi_rail_power_unit_no_flag_collision() -> None:
    pins_geom = [
        {"num": "1", "name": "VDD_3V3_A", "net": "VDD_3V3", "sheetAt": [300.0, 460.0], "rotation": 180},
        {"num": "2", "name": "VDD_3V3_B", "net": "VDD_3V3", "sheetAt": [300.0, 450.0], "rotation": 180},
        {"num": "3", "name": "VDD_1V8_A", "net": "VDD_1V8", "sheetAt": [300.0, 430.0], "rotation": 180},
        {"num": "4", "name": "VDD_1V8_B", "net": "VDD_1V8", "sheetAt": [300.0, 420.0], "rotation": 180},
        {"num": "5", "name": "VDD_0V8_CORE_A", "net": "VDD_0V8_CORE", "sheetAt": [300.0, 400.0], "rotation": 180},
        {"num": "6", "name": "VDD_0V8_CORE_B", "net": "VDD_0V8_CORE", "sheetAt": [300.0, 390.0], "rotation": 180},
        {"num": "7", "name": "VSS_1", "net": "GND", "sheetAt": [460.0, 400.0], "rotation": 0},
        {"num": "8", "name": "VSS_2", "net": "GND", "sheetAt": [460.0, 390.0], "rotation": 0},
    ]
    geom_parts = [
        {
            "ref": "U1.PWR",
            "sheet": 1,
            "place": [380.0, 425.0, 0],
            "bbox": {"x1": -70.0, "y1": -50.0, "x2": 70.0, "y2": 50.0},
            "pins": pins_geom,
        }
    ]
    blocks = [{"title": "U1 Core Power", "sheet": 1, "parts": ["U1.PWR"]}]
    _wires, flags, _ports, _frames, _meta = route_datasheet_schematic_wires(
        geom_parts,
        blocks,
        {"VDD_3V3": "up", "VDD_1V8": "up", "VDD_0V8_CORE": "up", "GND": "down"},
        is_power_up_fn=lambda n: n.startswith("VDD"),
        is_gnd_down_fn=lambda n: n == "GND",
        link_all_islands=True,
        compact_frames=True,
    )
    pos_flags = [f for f in flags if f["kind"] == "up"]
    assert {f["net"] for f in pos_flags} == {"VDD_3V3", "VDD_1V8", "VDD_0V8_CORE"}
    # Distinct horizontal columns spaced well apart so flag symbol/text boxes never collide
    xs = sorted(f["at"][0] for f in pos_flags)
    assert all((xs[i + 1] - xs[i]) >= 55.0 for i in range(len(xs) - 1)), f"Crowded positive rail flags: {pos_flags}"
    for i in range(len(flags)):
        for j in range(i + 1, len(flags)):
            fa, fb = flags[i], flags[j]
            dist = math.hypot(fa["at"][0] - fb["at"][0], fa["at"][1] - fb["at"][1])
            assert dist >= 15.0, f"G_SCH9_FLAG_COLLISION: {fa} vs {fb}"


def test_pp7_single_pin_per_rail_power_unit_distinct_columns() -> None:
    pins_geom = [
        {"num": "1", "name": "VDD_3V3", "net": "VDD_3V3", "sheetAt": [300.0, 440.0], "rotation": 180},
        {"num": "2", "name": "VDD_1V8", "net": "VDD_1V8", "sheetAt": [300.0, 430.0], "rotation": 180},
        {"num": "3", "name": "VDD_0V8_KPU", "net": "VDD_0V8_KPU", "sheetAt": [300.0, 420.0], "rotation": 180},
        {"num": "4", "name": "VSS", "net": "GND", "sheetAt": [460.0, 420.0], "rotation": 0},
    ]
    geom_parts = [
        {
            "ref": "U1.PWR",
            "sheet": 1,
            "place": [380.0, 430.0, 0],
            "bbox": {"x1": -70.0, "y1": -30.0, "x2": 70.0, "y2": 30.0},
            "pins": pins_geom,
        }
    ]
    blocks = [{"title": "U1 Rails", "sheet": 1, "parts": ["U1.PWR"]}]
    _wires, flags, _ports, _frames, _meta = route_datasheet_schematic_wires(
        geom_parts,
        blocks,
        {"VDD_3V3": "up", "VDD_1V8": "up", "VDD_0V8_KPU": "up", "GND": "down"},
        is_power_up_fn=lambda n: n.startswith("VDD"),
        is_gnd_down_fn=lambda n: n == "GND",
        link_all_islands=True,
        compact_frames=True,
    )
    pos_flags = [f for f in flags if f["kind"] == "up"]
    assert {f["net"] for f in pos_flags} == {"VDD_3V3", "VDD_1V8", "VDD_0V8_KPU"}
    xs = sorted(f["at"][0] for f in pos_flags)
    assert all((xs[i + 1] - xs[i]) >= 55.0 for i in range(len(xs) - 1)), f"Crowded positive rail flags: {pos_flags}"


# ---------------------------------------------------------------------------
# PP8 [P2]: G3_DESIGNATOR accepts standard IPC/IEEE prefixes
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "des",
    ["U1", "R1", "C10", "L2", "D3", "Q1", "F1", "FB1", "CN1", "J1", "JP2", "H1", "MH4", "ANT1", "SW1", "LED1", "RLY1", "X1", "Y2", "TP1", "MARK1"],
)
def test_pp8_designator_regex_accepts_standard_prefixes(des: str) -> None:
    assert VALID_PREFIX_RE.match(des) is not None


@pytest.mark.parametrize("bad_des", ["ZZ1", "U?", "123", "FOO9", ""])
def test_pp8_designator_regex_rejects_invalid_prefixes(bad_des: str) -> None:
    assert VALID_PREFIX_RE.match(bad_des) is None


def test_pp8_audit_enet_accepts_j_fb_h_mh_ant_tp_y() -> None:
    enet = {
        "components": {
            "c1": {"props": {"Designator": "J1", "Manufacturer Part": "HDR-2P", "Supplier Part": "C124375", "FootprintName": "HDR-2P", "Add into BOM": "yes"}, "pinInfoMap": {"1": {"net": "SIG_A", "name": "1"}, "2": {"net": "GND", "name": "2"}}},
            "c2": {"props": {"Designator": "FB1", "Manufacturer Part": "BLM18PG121SN1D", "Supplier Part": "C14709", "FootprintName": "L0603", "Add into BOM": "yes"}, "pinInfoMap": {"1": {"net": "SIG_A", "name": "1"}, "2": {"net": "SIG_B", "name": "2"}}},
            "c3": {"props": {"Designator": "ANT1", "Manufacturer Part": "2450AT18A100", "Supplier Part": "C99999", "FootprintName": "ANT", "Add into BOM": "yes"}, "pinInfoMap": {"1": {"net": "SIG_B", "name": "1"}, "2": {"net": "GND", "name": "2"}}},
            "c4": {"props": {"Designator": "Y1", "Manufacturer Part": "24MHz", "Supplier Part": "C9002", "FootprintName": "SMD3225", "Add into BOM": "yes"}, "pinInfoMap": {"1": {"net": "CLK_P", "name": "1"}, "2": {"net": "GND", "name": "2"}}},
            "c5": {"props": {"Designator": "H1", "Manufacturer Part": "M3", "Supplier Part": "", "FootprintName": "M3", "Add into BOM": "no"}, "pinInfoMap": {"1": {"net": "GND", "name": "1"}}},
            "c6": {"props": {"Designator": "MH1", "Manufacturer Part": "M3", "Supplier Part": "", "FootprintName": "M3", "Add into BOM": "no"}, "pinInfoMap": {"1": {"net": "GND", "name": "1"}}},
            "c7": {"props": {"Designator": "TP1", "Manufacturer Part": "TP", "Supplier Part": "", "FootprintName": "TP1", "Add into BOM": "no"}, "pinInfoMap": {"1": {"net": "CLK_P", "name": "1"}}},
        }
    }
    res = audit_enet_data(enet)
    des_errors = [e for e in res["errors"] if e["gate"] == "G3_DESIGNATOR"]
    assert des_errors == []
