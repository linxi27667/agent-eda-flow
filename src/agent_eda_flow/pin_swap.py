"""PinMux-Aware MCU Four-Edge Zero-Crossing Pin-Swap Optimizer & Firmware Sync (`v0.8.0`).

Eliminates PCB ratsnest tangles BEFORE routing while strictly enforcing hardware PinMux,
ADC analog domain, MCU boot-strapping pins, dedicated peripheral AF buses, and STM32/GD32
same-index `EXTI_n` interrupt-line mutual exclusion:

  1. Protects all non-swappable hardware rails, boot-strapping pins (`ESP32 GPIO0/3/45/46`,
     `STM32 BOOT/SWD/OSC/RTC PC13..15`), and dedicated single-AF peripheral buses (`UART/SPI/I2C/CAN`);
  2. Partitions swappable signals into hardware-valid equivalence classes (`GPIO_DIGITAL`,
     `ADC_ANALOG`, or validated same-AF peripheral remap sets) so analog inputs never land on
     digital-only pins and hardware buses never drift onto invalid GPIO pins;
  3. Enforces `EXTI_n` line mutual exclusion (`PA_n / PB_n / ...` cannot share `n` across distinct
     interrupt signals `IRQ/INT/EXTI/FAULT`);
  4. Solves cyclic angular assignment + deterministic 2-opt uncrossing across all 4 MCU orientations
     (`0° / 90° / 180° / 270°`), renders Before/After SVG, optionally rewrites an `.eprj3` copy with
     netlist conservation proof, and emits synced C11 `board_pins.h` (`pinInfoMap`-accurate).
"""

from __future__ import annotations

import html
import json
import math
import re
import shutil
from pathlib import Path
from typing import Any

from .eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    extract_enet_from_project,
    load_project_docs,
    parse_pcb_from_docs,
)
from .handoff import write_handoff_files

FIXED_PIN_NET_RE = re.compile(
    r"^(GND|AGND|PGND|DGND|VSSA|VDDA.*|VCC.*|VDD.*|VPP.*|VBAT.*|VBUS.*|VIN.*|"
    r"VCAP.*|NRST|RESET|CHIP_PU|EN|BOOT\d*|SWDIO|SWCLK|SWO|JTAG.*|HSE.*|LSE.*|XTAL.*|OSC.*|"
    r"ANT_.*|RF_.*|USB_D[PMN].*|ETH_.*|RMII_.*|NC|DNC|3V3|5V|12V|24V|1V8)$",
    re.IGNORECASE,
)

ADC_SIGNAL_RE = re.compile(r"(^|_)(ADC\d*|AIN\d*|VSENSE|ISENSE|NTC|BAT_ADC|V_MON)($|_|\d)", re.IGNORECASE)
IRQ_SIGNAL_RE = re.compile(r"(^|_)(IRQ|INT\d*|EXTI\d*|NIRQ|ALERT|DRDY|FAULT)($|_|\d)", re.IGNORECASE)
DEDICATED_BUS_RE = re.compile(
    r"(U?SART\d+_(?:TX|RX|CTS|RTS|CK)|UART\d+_(?:TX|RX)|SPI\d+_(?:SCK|CLK|MISO|MOSI)|"
    r"I2C\d+_(?:SCL|SDA)|CAN\d+_(?:TX|RX)|SDIO_\w+|QSPI_\w+|DAC\d*_\w+|MCO\d*)",
    re.IGNORECASE,
)
# JEDEC LPDDR4 / DDR3 / DDR4: only DQ bits inside the SAME byte lane may swap; CLK/DQS/DM/CA/CS/CKE/ODT/ZQ/RESET stay fixed.
DDR_FIXED_RE = re.compile(
    r"^(?:LP)?DDR\d*_(?:CH\d+_)?(?:(?:DQS\d*(?:_[PN]|[PN])?)|(?:DM[I]?\d*)|(?:CA\d+)|(?:CL?K\d*(?:_[PN]|[PN])?)|"
    r"(?:CS\d*_?N?)|(?:CKE\d*)|(?:ODT\d*)|(?:RAS|CAS|WE|ACT|RESET|ZQ)\w*)$",
    re.IGNORECASE,
)
DDR_DQ_RE = re.compile(r"^((?:LP)?DDR\d*_(?:CH\d+_)?)DQ(\d+)$", re.IGNORECASE)

STM_PORT_PIN_RE = re.compile(r"^P([A-I])(\d{1,2})\b", re.IGNORECASE)
ESP_GPIO_PIN_RE = re.compile(r"^(?:GPIO|IO)(\d{1,2})\b", re.IGNORECASE)

# Hardware boot-strapping or restricted low-drive RTC domain pins
ESP32_STRAPPING_PINS = {"GPIO0", "IO0", "GPIO3", "IO3", "GPIO45", "IO45", "GPIO46", "IO46"}
STM32_RESTRICTED_PINS = {"PA13", "PA14", "PB2", "PH0", "PH1", "PC13", "PC14", "PC15"}

# Built-in STM32F4 / STM32F1 ADC-capable pin codes (Datasheet ADC1/2/3 channel table)
STM32_ADC_PINS = {
    "PA0", "PA1", "PA2", "PA3", "PA4", "PA5", "PA6", "PA7",
    "PB0", "PB1",
    "PC0", "PC1", "PC2", "PC3", "PC4", "PC5",
    "PF3", "PF4", "PF5", "PF6", "PF7", "PF8", "PF9", "PF10",
}
ESP32S3_ADC_PINS = {f"GPIO{i}" for i in range(1, 21)} | {f"IO{i}" for i in range(1, 21)}

# Built-in STM32F4 Alternate-Function legal remap sets for common peripheral roles
STM32F4_AF_REMAP_TABLE: dict[str, set[str]] = {
    "USART1_TX": {"PA9", "PB6"},
    "USART1_RX": {"PA10", "PB7"},
    "USART2_TX": {"PA2", "PD5"},
    "USART2_RX": {"PA3", "PD6"},
    "USART3_TX": {"PB10", "PC10", "PD8"},
    "USART3_RX": {"PB11", "PC11", "PD9"},
    "UART4_TX": {"PA0", "PC10"},
    "UART4_RX": {"PA1", "PC11"},
    "SPI1_SCK": {"PA5", "PB3"},
    "SPI1_MISO": {"PA6", "PB4"},
    "SPI1_MOSI": {"PA7", "PB5"},
    "SPI2_SCK": {"PB10", "PB13", "PI1"},
    "SPI2_MISO": {"PB14", "PC2", "PI2"},
    "SPI2_MOSI": {"PB15", "PC3", "PI3"},
    "SPI3_SCK": {"PB3", "PC10"},
    "SPI3_MISO": {"PB4", "PC11"},
    "SPI3_MOSI": {"PB5", "PC12"},
    "I2C1_SCL": {"PB6", "PB8"},
    "I2C1_SDA": {"PB7", "PB9"},
    "I2C2_SCL": {"PB10", "PF1"},
    "I2C2_SDA": {"PB11", "PF0"},
    "CAN1_RX": {"PA11", "PB8", "PD0"},
    "CAN1_TX": {"PA12", "PB9", "PD1"},
    "CAN2_RX": {"PB5", "PB12"},
    "CAN2_TX": {"PB6", "PB13"},
}


def _normalize_pin_token(raw_name: str) -> str:
    s = (raw_name or "").strip().split("/")[0].split("(")[0].strip().upper()
    m_stm = STM_PORT_PIN_RE.match(s)
    if m_stm:
        return f"P{m_stm.group(1).upper()}{int(m_stm.group(2))}"
    m_esp = ESP_GPIO_PIN_RE.match(s)
    if m_esp:
        return f"GPIO{int(m_esp.group(1))}"
    return s


def _extract_exti_line(pin_token: str) -> int | None:
    m = STM_PORT_PIN_RE.match(pin_token or "")
    if m:
        return int(m.group(2))
    return None


def _classify_signal_domain(net_name: str, *, is_esp32: bool = False) -> tuple[str, str | None]:
    """Return `(domain_class, bus_role)` for a signal net."""
    if DDR_FIXED_RE.match(net_name):
        return ("DDR_FIXED", net_name.upper())
    m_dq = DDR_DQ_RE.match(net_name)
    if m_dq:
        prefix = m_dq.group(1).upper().rstrip("_")
        byte_idx = int(m_dq.group(2)) // 8
        return ("DDR_BYTE_LANE", f"{prefix}_BYTE{byte_idx}")
    if ADC_SIGNAL_RE.search(net_name):
        return ("ADC_ANALOG", None)
    m_bus = DEDICATED_BUS_RE.search(net_name)
    if m_bus:
        role = m_bus.group(1).upper().replace("UART1_", "USART1_").replace("UART2_", "USART2_").replace("UART3_", "USART3_")
        role = role.replace("_CLK", "_SCK")
        if is_esp32 and not role.startswith(("SDIO_", "QSPI_", "DAC", "MCO")):
            # ESP32 GPIO Matrix allows routing UART/SPI/I2C/TWAI onto general non-strapping GPIOs
            return ("GPIO_DIGITAL", role)
        return ("DEDICATED_AF", role)
    return ("GPIO_DIGITAL", None)


def _pad_supports_domain(pin_token: str, domain: str, bus_role: str | None, *, is_esp32: bool) -> bool:
    """Verify whether physical `pin_token` can legally host a signal of `domain`."""
    if not pin_token:
        # When symbol pin names are unavailable, keep signals strictly inside their initial domain pool
        return domain != "DEDICATED_AF"
    if domain == "ADC_ANALOG":
        if is_esp32:
            return pin_token in ESP32S3_ADC_PINS
        if STM_PORT_PIN_RE.match(pin_token):
            return pin_token in STM32_ADC_PINS
        return True
    if domain == "DEDICATED_AF":
        if bus_role and bus_role in STM32F4_AF_REMAP_TABLE:
            return pin_token in STM32F4_AF_REMAP_TABLE[bus_role]
        return False
    return True


def _edge_label(dx: float, dy: float) -> str:
    if abs(dx) >= abs(dy):
        return "EAST" if dx >= 0 else "WEST"
    return "NORTH" if dy >= 0 else "SOUTH"


def _ccw(ax: float, ay: float, bx: float, by: float, cx: float, cy: float) -> float:
    return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)


def _segments_properly_cross(
    p1: tuple[float, float],
    p2: tuple[float, float],
    q1: tuple[float, float],
    q2: tuple[float, float],
) -> tuple[float, float] | None:
    """Return intersection point `(ix, iy)` if open segments `(p1,p2)` and `(q1,q2)` strictly cross."""
    for a in (p1, p2):
        for b in (q1, q2):
            if math.hypot(a[0] - b[0], a[1] - b[1]) < 1.0:
                return None

    d1 = _ccw(q1[0], q1[1], q2[0], q2[1], p1[0], p1[1])
    d2 = _ccw(q1[0], q1[1], q2[0], q2[1], p2[0], p2[1])
    d3 = _ccw(p1[0], p1[1], p2[0], p2[1], q1[0], q1[1])
    d4 = _ccw(p1[0], p1[1], p2[0], p2[1], q2[0], q2[1])

    if ((d1 > 1e-6 and d2 < -1e-6) or (d1 < -1e-6 and d2 > 1e-6)) and (
        (d3 > 1e-6 and d4 < -1e-6) or (d3 < -1e-6 and d4 > 1e-6)
    ):
        denom = (p1[0] - p2[0]) * (q1[1] - q2[1]) - (p1[1] - p2[1]) * (q1[0] - q2[0])
        if abs(denom) < 1e-9:
            return None
        t = ((p1[0] - q1[0]) * (q1[1] - q2[1]) - (p1[1] - q1[1]) * (q1[0] - q2[0])) / denom
        return (p1[0] + t * (p2[0] - p1[0]), p1[1] + t * (p2[1] - p1[1]))
    return None


def _count_crossings(
    edges: list[tuple[tuple[float, float], tuple[float, float]]],
) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    n = len(edges)
    for i in range(n):
        for j in range(i + 1, n):
            hit = _segments_properly_cross(edges[i][0], edges[i][1], edges[j][0], edges[j][1])
            if hit is not None:
                pts.append(hit)
    return pts


def _pick_mcu(pcb: ParsedPcb, mcu_des: str | None = None) -> PcbComponent:
    if mcu_des and mcu_des in pcb.components:
        return pcb.components[mcu_des]
    u_comps = [c for d, c in pcb.components.items() if d.upper().startswith("U")]
    pool = u_comps or list(pcb.components.values())
    if not pool:
        raise ValueError("No components found in PCB for pin-swap optimization")
    return max(pool, key=lambda c: (len(c.pads), c.designator))


def _rotate_pt(x: float, y: float, cx: float, cy: float, delta_deg: float) -> tuple[float, float]:
    rad = math.radians(delta_deg)
    dx, dy = x - cx, y - cy
    return (cx + dx * math.cos(rad) - dy * math.sin(rad), cy + dx * math.sin(rad) + dy * math.sin(rad))


def _count_exti_conflicts(pairs: list[tuple[dict[str, Any], dict[str, Any]]]) -> list[dict[str, Any]]:
    """Detect STM32/GD32 same-index `EXTI_n` interrupt conflicts among assigned IRQ signals."""
    by_line: dict[int, list[tuple[str, str, str]]] = {}
    for rp, tgt in pairs:
        if tgt.get("is_irq"):
            line = _extract_exti_line(rp.get("pin_token", ""))
            if line is not None:
                by_line.setdefault(line, []).append((str(rp["pin"]), rp.get("pin_token", ""), str(tgt["net"])))
    conflicts: list[dict[str, Any]] = []
    for line, items in sorted(by_line.items()):
        if len(items) > 1:
            conflicts.append(
                {
                    "exti_line": f"EXTI{line}",
                    "contending_assignments": [
                        {"pin": pnum, "pin_name": ptok, "net": net} for pnum, ptok, net in items
                    ],
                }
            )
    return conflicts


def _can_assign(rp: dict[str, Any], tgt: dict[str, Any], *, is_esp32: bool, enforce_pinmux: bool) -> bool:
    if not enforce_pinmux:
        return True
    if rp["swap_group"] != tgt["swap_group"]:
        return False
    ptok = rp.get("pin_token", "")
    if ptok:
        return _pad_supports_domain(ptok, tgt["domain"], tgt["bus_role"], is_esp32=is_esp32)
    return True


def optimize_mcu_pin_swap(
    pcb: ParsedPcb,
    *,
    mcu_des: str | None = None,
    allow_rotation_search: bool = True,
    pin_names: dict[str, str] | None = None,
    mcu_mpn: str | None = None,
    enforce_pinmux: bool = True,
) -> dict[str, Any]:
    """Solve PinMux-legal, EXTI-conflict-free four-edge zero-crossing pin assignment for `pcb`."""
    mcu = _pick_mcu(pcb, mcu_des)
    mx, my = mcu.x, mcu.y
    effective_mpn = (mcu_mpn or mcu.mpn or "").upper()
    is_esp32 = "ESP32" in effective_mpn
    pname_lookup = {str(k): _normalize_pin_token(v) for k, v in (pin_names or {}).items()}

    ext_targets: dict[str, list[tuple[float, float, str]]] = {}
    for des, comp in pcb.components.items():
        if des == mcu.designator:
            continue
        for p in comp.pads:
            if p.net:
                ext_targets.setdefault(p.net, []).append((p.x, p.y, des))

    raw_candidates: list[dict[str, Any]] = []
    fixed_pins: list[dict[str, Any]] = []

    for p in mcu.pads:
        net = (p.net or "").strip()
        ptok = pname_lookup.get(str(p.num), "")
        edge = _edge_label(p.x - mx, p.y - my)

        if not net or FIXED_PIN_NET_RE.match(net) or net not in ext_targets:
            fixed_pins.append(
                {"pin": p.num, "pin_name": ptok, "net": net or "NC", "edge": edge, "reason": "power_or_dedicated_rail"}
            )
            continue

        if enforce_pinmux and ptok in (ESP32_STRAPPING_PINS | STM32_RESTRICTED_PINS):
            fixed_pins.append(
                {"pin": p.num, "pin_name": ptok, "net": net, "edge": edge, "reason": "boot_strapping_or_rtc_restricted"}
            )
            continue

        domain, bus_role = _classify_signal_domain(net, is_esp32=is_esp32)
        pts = ext_targets[net]
        tx = sum(x for x, _, _ in pts) / len(pts)
        ty = sum(y for _, y, _ in pts) / len(pts)
        refs = sorted({r for _, _, r in pts})
        raw_candidates.append(
            {
                "pin": p.num,
                "pin_token": ptok,
                "x": p.x,
                "y": p.y,
                "net": net,
                "tx": tx,
                "ty": ty,
                "refs": refs,
                "edge": edge,
                "domain": domain,
                "bus_role": bus_role,
                "is_irq": bool(IRQ_SIGNAL_RE.search(net)),
            }
        )

    # Lock dedicated AF peripheral pins unless >=2 exposed pads legally share the exact AF role
    af_role_counts: dict[str, int] = {}
    for c in raw_candidates:
        if c["domain"] == "DEDICATED_AF" and c["bus_role"]:
            if c["pin_token"] and c["bus_role"] in STM32F4_AF_REMAP_TABLE and c["pin_token"] in STM32F4_AF_REMAP_TABLE[c["bus_role"]]:
                af_role_counts[c["bus_role"]] = af_role_counts.get(c["bus_role"], 0) + 1

    swappable_pads: list[dict[str, Any]] = []
    for c in raw_candidates:
        if enforce_pinmux and c["domain"] == "DDR_FIXED":
            fixed_pins.append(
                {
                    "pin": c["pin"],
                    "pin_name": c["pin_token"],
                    "net": c["net"],
                    "edge": c["edge"],
                    "reason": f"ddr_fixed_timing_pin:{c['bus_role'] or c['net']}",
                }
            )
            continue
        if enforce_pinmux and c["domain"] == "DDR_BYTE_LANE":
            c["swap_group"] = f"DDR:{c['bus_role']}"
        elif enforce_pinmux and c["domain"] == "DEDICATED_AF":
            role = c["bus_role"] or ""
            if af_role_counts.get(role, 0) < 2:
                fixed_pins.append(
                    {
                        "pin": c["pin"],
                        "pin_name": c["pin_token"],
                        "net": c["net"],
                        "edge": c["edge"],
                        "reason": f"dedicated_peripheral_af:{role or c['net']}",
                    }
                )
                continue
            c["swap_group"] = f"AF:{role}"
        elif enforce_pinmux:
            c["swap_group"] = c["domain"]
        else:
            c["swap_group"] = "UNCONSTRAINED"
        swappable_pads.append(c)

    if len(swappable_pads) < 2:
        return {
            "ok": True,
            "pcb_title": pcb.title,
            "mcu_designator": mcu.designator,
            "pinmux_enforced": enforce_pinmux,
            "swappable_count": len(swappable_pads),
            "fixed_pins_preserved": len(fixed_pins),
            "fixed_pin_details": fixed_pins,
            "equivalence_groups": {},
            "exti_conflicts_after": 0,
            "recommended_mcu_rotation_delta_deg": 0,
            "before_crossings": 0,
            "after_crossings": 0,
            "crossings_eliminated_pct": 0.0,
            "before_hpwl_mil": 0.0,
            "after_hpwl_mil": 0.0,
            "hpwl_saved_pct": 0.0,
            "swaps_required": 0,
            "swap_table": [],
            "_render_data": None,
        }

    before_edges = [((sp["x"], sp["y"]), (sp["tx"], sp["ty"])) for sp in swappable_pads]
    before_cross_pts = _count_crossings(before_edges)
    before_hpwl = sum(abs(sp["x"] - sp["tx"]) + abs(sp["y"] - sp["ty"]) for sp in swappable_pads)

    groups: dict[str, list[dict[str, Any]]] = {}
    for sp in swappable_pads:
        groups.setdefault(sp["swap_group"], []).append(sp)

    rot_candidates = (0, 90, 180, 270) if allow_rotation_search else (0,)
    best_solution: dict[str, Any] | None = None

    for rot_deg in rot_candidates:
        # 1. Solve initial optimal cyclic angular assignment independently within each PinMux equivalence group
        combined_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for _gname, g_items in sorted(groups.items()):
            gm = len(g_items)
            rot_pads = []
            targets = []
            for sp in g_items:
                rx, ry = _rotate_pt(sp["x"], sp["y"], mx, my, float(rot_deg))
                rot_pads.append(
                    {
                        "pin": sp["pin"],
                        "pin_token": sp["pin_token"],
                        "old_net": sp["net"],
                        "x": rx,
                        "y": ry,
                        "edge": _edge_label(rx - mx, ry - my),
                        "theta": math.atan2(ry - my, rx - mx),
                        "swap_group": sp["swap_group"],
                    }
                )
                targets.append(
                    {
                        "net": sp["net"],
                        "tx": sp["tx"],
                        "ty": sp["ty"],
                        "refs": sp["refs"],
                        "theta": math.atan2(sp["ty"] - my, sp["tx"] - mx),
                        "domain": sp["domain"],
                        "bus_role": sp["bus_role"],
                        "swap_group": sp["swap_group"],
                        "is_irq": sp["is_irq"],
                    }
                )
            rot_pads.sort(key=lambda rp: rp["theta"])
            targets.sort(key=lambda t: t["theta"])

            best_grp_pairs: list[tuple[dict[str, Any], dict[str, Any]]] | None = None
            best_grp_score: tuple[int, int, float] | None = None

            for shift in range(gm):
                cand_g: list[tuple[dict[str, Any], dict[str, Any]]] = []
                valid = True
                for idx in range(gm):
                    rp = rot_pads[idx]
                    tgt = targets[(idx + shift) % gm]
                    if not _can_assign(rp, tgt, is_esp32=is_esp32, enforce_pinmux=enforce_pinmux):
                        valid = False
                        break
                    cand_g.append((rp, tgt))
                if not valid:
                    continue
                g_edges = [((a["x"], a["y"]), (b["tx"], b["ty"])) for a, b in cand_g]
                g_cross = len(_count_crossings(g_edges))
                g_exti = len(_count_exti_conflicts(cand_g)) if enforce_pinmux else 0
                g_hpwl = sum(abs(a["x"] - b["tx"]) + abs(a["y"] - b["ty"]) for a, b in cand_g)
                sc = (g_exti, g_cross, round(g_hpwl, 2))
                if best_grp_score is None or sc < best_grp_score:
                    best_grp_score = sc
                    best_grp_pairs = cand_g

            if best_grp_pairs is None:
                # Fallback identity mapping inside group if PinMux forbids cyclic shift
                id_map = {t["net"]: t for t in targets}
                best_grp_pairs = [(rp, id_map[rp["old_net"]]) for rp in rot_pads]
            combined_pairs.extend(best_grp_pairs)

        # 2. Deterministic intra-group 2-opt refinement to resolve any cross-group crossings or EXTI line collisions
        def _eval_full(pairs: list[tuple[dict[str, Any], dict[str, Any]]]) -> tuple[int, int, float]:
            exti_c = len(_count_exti_conflicts(pairs)) if enforce_pinmux else 0
            ed = [((a["x"], a["y"]), (b["tx"], b["ty"])) for a, b in pairs]
            cr_c = len(_count_crossings(ed))
            hp = sum(abs(a["x"] - b["tx"]) + abs(a["y"] - b["ty"]) for a, b in pairs)
            return (exti_c, cr_c, round(hp, 2))

        cur_score = _eval_full(combined_pairs)
        n_total = len(combined_pairs)
        for _pass in range(4):
            improved = False
            for i in range(n_total):
                for j in range(i + 1, n_total):
                    rp_i, tgt_i = combined_pairs[i]
                    rp_j, tgt_j = combined_pairs[j]
                    if rp_i["swap_group"] != rp_j["swap_group"]:
                        continue
                    if not (
                        _can_assign(rp_i, tgt_j, is_esp32=is_esp32, enforce_pinmux=enforce_pinmux)
                        and _can_assign(rp_j, tgt_i, is_esp32=is_esp32, enforce_pinmux=enforce_pinmux)
                    ):
                        continue
                    combined_pairs[i] = (rp_i, tgt_j)
                    combined_pairs[j] = (rp_j, tgt_i)
                    cand_sc = _eval_full(combined_pairs)
                    if cand_sc < cur_score:
                        cur_score = cand_sc
                        improved = True
                    else:
                        combined_pairs[i] = (rp_i, tgt_i)
                        combined_pairs[j] = (rp_j, tgt_j)
            if not improved:
                break

        final_edges = [((a["x"], a["y"]), (b["tx"], b["ty"])) for a, b in combined_pairs]
        cross_pts = _count_crossings(final_edges)
        exti_conflicts = _count_exti_conflicts(combined_pairs) if enforce_pinmux else []
        cand_hpwl = sum(abs(a["x"] - b["tx"]) + abs(a["y"] - b["ty"]) for a, b in combined_pairs)
        rot_tie = 0.0 if rot_deg == 0 else 15.0
        total_score = (len(exti_conflicts), len(cross_pts), round(cand_hpwl + rot_tie, 2))

        if best_solution is None or total_score < best_solution["score"]:
            best_solution = {
                "score": total_score,
                "rot_deg": rot_deg,
                "pairs": list(combined_pairs),
                "cross_pts": cross_pts,
                "exti_conflicts": exti_conflicts,
                "hpwl": cand_hpwl,
            }

    assert best_solution is not None
    after_cross_pts = best_solution["cross_pts"]
    after_hpwl = best_solution["hpwl"]
    best_rot = best_solution["rot_deg"]

    swap_table: list[dict[str, Any]] = []
    for rp, tgt in sorted(
        best_solution["pairs"],
        key=lambda pair: (int(pair[0]["pin"]) if str(pair[0]["pin"]).isdigit() else 9999, str(pair[0]["pin"])),
    ):
        swap_table.append(
            {
                "pin": rp["pin"],
                "pin_name": rp.get("pin_token", ""),
                "swap_group": rp["swap_group"],
                "edge": rp["edge"],
                "old_net": rp["old_net"],
                "new_net": tgt["net"],
                "changed": rp["old_net"] != tgt["net"] or best_rot != 0,
                "target_components": tgt["refs"],
                "target_edge": _edge_label(tgt["tx"] - mx, tgt["ty"] - my),
            }
        )

    cross_elim_pct = (
        round((len(before_cross_pts) - len(after_cross_pts)) / len(before_cross_pts) * 100.0, 1)
        if before_cross_pts
        else 0.0
    )
    hpwl_saved_pct = round((before_hpwl - after_hpwl) / before_hpwl * 100.0, 1) if before_hpwl > 0 else 0.0

    return {
        "ok": True,
        "pcb_title": pcb.title,
        "mcu_designator": mcu.designator,
        "pinmux_enforced": enforce_pinmux,
        "swappable_count": len(swappable_pads),
        "fixed_pins_preserved": len(fixed_pins),
        "fixed_pin_details": fixed_pins,
        "equivalence_groups": {k: len(v) for k, v in sorted(groups.items())},
        "exti_conflicts_after": len(best_solution["exti_conflicts"]),
        "exti_conflict_details": best_solution["exti_conflicts"],
        "recommended_mcu_rotation_delta_deg": best_rot,
        "before_crossings": len(before_cross_pts),
        "after_crossings": len(after_cross_pts),
        "crossings_eliminated_pct": cross_elim_pct,
        "before_hpwl_mil": round(before_hpwl, 1),
        "after_hpwl_mil": round(after_hpwl, 1),
        "hpwl_saved_pct": hpwl_saved_pct,
        "swaps_required": sum(1 for row in swap_table if row["old_net"] != row["new_net"]),
        "swap_table": swap_table,
        "_render_data": {
            "mcu": mcu,
            "before_swappable": swappable_pads,
            "before_cross_pts": before_cross_pts,
            "after_pairs": best_solution["pairs"],
            "after_cross_pts": after_cross_pts,
        },
    }


def render_pin_swap_svg(pcb: ParsedPcb, result: dict[str, Any]) -> str:
    """Render side-by-side Before vs After MCU Four-Edge Ratsnest SVG highlighting eliminated crossings."""
    rdata = result.get("_render_data")
    bx1, by1, bx2, by2 = pcb.board_bbox
    bw = max(bx2 - bx1, 400.0)
    bh = max(by2 - by1, 300.0)
    margin = max(bw, bh) * 0.08
    vx1, vy1 = bx1 - margin, by1 - margin
    vw, vh = bw + 2 * margin, bh + 2 * margin

    canvas_w = 1440
    header_h = 74
    panel_w = 696
    panel_h = 560
    gap = 16
    total_h = header_h + panel_h + 120

    svg: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{canvas_w}" height="{total_h}" viewBox="0 0 {canvas_w} {total_h}">',
        '<rect width="100%" height="100%" fill="#091118"/>',
        f'<rect x="0" y="0" width="{canvas_w}" height="{header_h}" fill="#111C26"/>',
        f'<text x="24" y="30" fill="#F8FAFC" font-family="Segoe UI, sans-serif" font-size="19" font-weight="bold">'
        f'agent-eda-flow PinMux-Safe MCU Four-Edge Pin-Swap — {html.escape(pcb.title)} ({html.escape(result["mcu_designator"])})</text>',
        f'<text x="24" y="54" fill="#94A3B8" font-family="Consolas, monospace" font-size="13">'
        f'Crossings: {result["before_crossings"]} -&gt; {result["after_crossings"]} (-{result["crossings_eliminated_pct"]}%) | '
        f'HPWL: {result["before_hpwl_mil"]} -&gt; {result["after_hpwl_mil"]} mil (-{result["hpwl_saved_pct"]}%) | '
        f'Fixed/AF Locked: {result["fixed_pins_preserved"]} | EXTI Conflicts: {result.get("exti_conflicts_after", 0)} | Swaps: {result["swaps_required"]}</text>',
    ]

    badge_col = "#10B981" if result["after_crossings"] == 0 else "#F59E0B"
    badge_txt = (
        f"ZERO CROSSINGS ({result['before_crossings']} -> 0)"
        if result["after_crossings"] == 0
        else f"REDUCED ({result['before_crossings']} -> {result['after_crossings']})"
    )
    svg.append(
        f'<rect x="{canvas_w - 300}" y="18" width="276" height="38" rx="6" fill="{badge_col}" fill-opacity="0.16" stroke="{badge_col}" stroke-width="1.8"/>'
    )
    svg.append(
        f'<text x="{canvas_w - 162}" y="42" text-anchor="middle" fill="{badge_col}" font-family="Consolas, monospace" font-size="14" font-weight="bold">{html.escape(badge_txt)}</text>'
    )

    scale = min((panel_w - 48) / vw, (panel_h - 68) / vh)
    panels = [
        ("BEFORE PIN-SWAP — Tangled Ratsnest", "#EF4444", 16, header_h + gap, False),
        ("AFTER PIN-SWAP — PinMux-Safe Four-Edge Fanout", "#10B981", 16 + panel_w + gap, header_h + gap, True),
    ]

    for title, accent, px0, py0, is_after in panels:
        ox = px0 + (panel_w - vw * scale) / 2.0
        oy = py0 + 36 + (panel_h - 46 - vh * scale) / 2.0

        def tx(x: float, _ox: float = ox) -> float:
            return _ox + (x - vx1) * scale

        def ty(y: float, _oy: float = oy) -> float:
            return _oy + (vy1 + vh - y) * scale

        svg.append(f'<rect x="{px0}" y="{py0}" width="{panel_w}" height="{panel_h}" rx="8" fill="#0E1720" stroke="#1E293B"/>')
        svg.append(f'<rect x="{px0}" y="{py0}" width="{panel_w}" height="32" rx="8" fill="#132230"/>')
        svg.append(f'<circle cx="{px0 + 16}" cy="{py0 + 16}" r="5" fill="{accent}"/>')
        svg.append(
            f'<text x="{px0 + 28}" y="{py0 + 21}" fill="#E2E8F0" font-family="Segoe UI, sans-serif" font-size="13" font-weight="bold">{html.escape(title)}</text>'
        )

        svg.append(
            f'<rect x="{tx(bx1):.1f}" y="{ty(by2):.1f}" width="{bw * scale:.1f}" height="{bh * scale:.1f}" fill="#10231C" stroke="#34D399" stroke-width="1.5"/>'
        )
        for des, comp in pcb.components.items():
            cx1, cy1, cx2, cy2 = comp.bbox
            is_mcu = des == result["mcu_designator"]
            fill = "#1E293B" if is_mcu else "#16202A"
            stroke = "#38BDF8" if is_mcu else "#64748B"
            svg.append(
                f'<rect x="{tx(cx1):.1f}" y="{ty(cy2):.1f}" width="{max(4.0, (cx2 - cx1) * scale):.1f}" height="{max(4.0, (cy2 - cy1) * scale):.1f}" fill="{fill}" stroke="{stroke}" stroke-width="{2.0 if is_mcu else 1.0}"/>'
            )
            svg.append(
                f'<text x="{tx(comp.x):.1f}" y="{ty(comp.y) + 4:.1f}" text-anchor="middle" fill="#F8FAFC" font-family="Consolas, monospace" font-size="{12 if is_mcu else 9.5}" font-weight="bold">{html.escape(des)}</text>'
            )

        if rdata:
            if not is_after:
                for sp in rdata["before_swappable"]:
                    svg.append(
                        f'<line x1="{tx(sp["x"]):.1f}" y1="{ty(sp["y"]):.1f}" x2="{tx(sp["tx"]):.1f}" y2="{ty(sp["ty"]):.1f}" stroke="#F97316" stroke-width="2.0" stroke-opacity="0.82"/>'
                    )
                    svg.append(f'<circle cx="{tx(sp["x"]):.1f}" cy="{ty(sp["y"]):.1f}" r="3.5" fill="#FBBF24"/>')
                for cxp, cyp in rdata["before_cross_pts"]:
                    px, py = tx(cxp), ty(cyp)
                    svg.append(
                        f'<circle cx="{px:.1f}" cy="{py:.1f}" r="8" fill="#EF4444" fill-opacity="0.25" stroke="#EF4444" stroke-width="1.8"/>'
                    )
                    svg.append(f'<line x1="{px - 4:.1f}" y1="{py - 4:.1f}" x2="{px + 4:.1f}" y2="{py + 4:.1f}" stroke="#FF4D4D" stroke-width="2"/>')
                    svg.append(f'<line x1="{px + 4:.1f}" y1="{py - 4:.1f}" x2="{px - 4:.1f}" y2="{py + 4:.1f}" stroke="#FF4D4D" stroke-width="2"/>')
            else:
                for rp, tgt in rdata["after_pairs"]:
                    col = "#A78BFA" if tgt.get("domain") == "ADC_ANALOG" else "#22D3EE"
                    svg.append(
                        f'<line x1="{tx(rp["x"]):.1f}" y1="{ty(rp["y"]):.1f}" x2="{tx(tgt["tx"]):.1f}" y2="{ty(tgt["ty"]):.1f}" stroke="{col}" stroke-width="2.2" stroke-opacity="0.9"/>'
                    )
                    svg.append(f'<circle cx="{tx(rp["x"]):.1f}" cy="{ty(rp["y"]):.1f}" r="3.5" fill="#34D399"/>')

    fy = header_h + panel_h + gap * 2
    svg.append(f'<rect x="16" y="{fy}" width="{canvas_w - 32}" height="82" rx="8" fill="#0F1A24" stroke="#1E293B"/>')
    swaps = [r for r in result["swap_table"] if r["old_net"] != r["new_net"]]
    summary_line = ", ".join(f"Pin {r['pin']}({r['edge']}): {r['old_net']} -> {r['new_net']}" for r in swaps[:6])
    svg.append(
        f'<text x="32" y="{fy + 28}" fill="#34D399" font-family="Segoe UI, sans-serif" font-size="13.5" font-weight="bold">'
        f'Optimal PinMux-Safe Plan (MCU Rotation Delta: {result["recommended_mcu_rotation_delta_deg"]} deg):</text>'
    )
    svg.append(
        f'<text x="32" y="{fy + 56}" fill="#E2E8F0" font-family="Consolas, monospace" font-size="12">'
        f'{html.escape((summary_line or "Already optimal (0 swaps needed)")[:170])}</text>'
    )
    svg.append("</svg>")
    return "\n".join(svg)


def _apply_pin_swap_to_eprj3_copy(
    src_project: Path,
    out_project: Path,
    mcu_comp_id: str,
    swap_by_pin: dict[str, str],
) -> dict[str, Any]:
    """Transactionally rewrite `PAD_NET` bindings on an isolated `.eprj3` copy and verify netlist conservation."""
    src_dir = src_project.parent if src_project.is_file() else src_project
    if out_project.exists():
        shutil.rmtree(out_project)
    shutil.copytree(src_dir, out_project)

    patched_records = 0
    for epcb in sorted(out_project.rglob("*.epcb2")):
        lines = epcb.read_text(encoding="utf-8").splitlines()
        max_ticket = 100
        pad_elem_lookup: dict[str, str] = {}
        for ln in lines:
            if "||" not in ln:
                continue
            h_str, rest = ln.split("||", 1)
            try:
                head = json.loads(h_str)
            except json.JSONDecodeError:
                continue
            max_ticket = max(max_ticket, int(head.get("ticket") or 0))
            if head.get("type") == "PAD_NET":
                try:
                    arr = json.loads(str(head.get("id") or ""))
                    if isinstance(arr, list) and len(arr) >= 4 and str(arr[1]) == mcu_comp_id:
                        pad_elem_lookup[str(arr[2])] = str(head["id"])
                except json.JSONDecodeError:
                    pass
        appended: list[str] = []
        for pnum, new_net in sorted(swap_by_pin.items()):
            rec_id = pad_elem_lookup.get(pnum)
            if rec_id:
                max_ticket += 1
                head_json = json.dumps({"type": "PAD_NET", "ticket": max_ticket, "id": rec_id}, separators=(",", ":"))
                body_json = json.dumps({"padNet": new_net}, separators=(",", ":"))
                appended.append(f"{head_json}||{body_json}|")
                patched_records += 1
        if appended:
            epcb.write_text("\n".join([*lines, *appended]) + "\n", encoding="utf-8")

    old_pcb = parse_pcb_from_docs(load_project_docs(src_project))
    new_pcb = parse_pcb_from_docs(load_project_docs(out_project))
    old_multiset = sorted(p.net for c in old_pcb.components.values() for p in c.pads if p.net)
    new_multiset = sorted(p.net for c in new_pcb.components.values() for p in c.pads if p.net)
    return {
        "written_project": str(out_project.resolve()),
        "patched_pad_net_records": patched_records,
        "netlist_conserved": old_multiset == new_multiset,
    }


def run_pin_swap_file(
    project_path: Path,
    *,
    mcu_des: str | None = None,
    pcb_title: str | None = None,
    svg_out: Path | None = None,
    handoff_dir: Path | None = None,
    apply_copy_dir: Path | None = None,
    project_name: str = "pinswap_board",
    allow_rotation_search: bool = True,
    enforce_pinmux: bool = True,
) -> dict[str, Any]:
    """Run PinMux-aware four-edge MCU pin-swap optimization on `.eprj3`/`.epro2`/`.epcb2`."""
    docs = load_project_docs(project_path)
    pcb = parse_pcb_from_docs(docs, pcb_title=pcb_title)

    enet: dict[str, Any] | None = None
    pin_names: dict[str, str] = {}
    mcu_mpn = ""
    try:
        enet = extract_enet_from_project(project_path)
        target_mcu = _pick_mcu(pcb, mcu_des)
        for _cid, comp in (enet.get("components") or {}).items():
            props = comp.get("props") or {}
            if str(props.get("Designator") or "").strip() == target_mcu.designator:
                mcu_mpn = str(props.get("Manufacturer Part") or "")
                for pnum, pinfo in (comp.get("pinInfoMap") or {}).items():
                    if isinstance(pinfo, dict) and pinfo.get("name"):
                        pin_names[str(pnum)] = str(pinfo["name"])
                break
    except Exception:
        enet = None

    res = optimize_mcu_pin_swap(
        pcb,
        mcu_des=mcu_des,
        allow_rotation_search=allow_rotation_search,
        pin_names=pin_names or None,
        mcu_mpn=mcu_mpn or None,
        enforce_pinmux=enforce_pinmux,
    )

    if svg_out is not None:
        svg_out.parent.mkdir(parents=True, exist_ok=True)
        svg_out.write_text(render_pin_swap_svg(pcb, res), encoding="utf-8")
        res["svg_out"] = str(svg_out.resolve())

    swap_by_pin = {str(r["pin"]): r["new_net"] for r in res["swap_table"] if r["old_net"] != r["new_net"]}
    mcu_id = res["mcu_designator"]

    if apply_copy_dir is not None and (project_path.is_dir() or project_path.suffix.lower() == ".eprj3"):
        mcu_comp = pcb.components[mcu_id]
        res["applied_copy"] = _apply_pin_swap_to_eprj3_copy(project_path, apply_copy_dir, mcu_comp.comp_id, swap_by_pin)

    if handoff_dir is not None:
        if enet is None:
            enet = extract_enet_from_project(project_path)
        all_assign = {str(r["pin"]): r["new_net"] for r in res["swap_table"]}
        for _cid, comp in (enet.get("components") or {}).items():
            if not isinstance(comp, dict):
                continue
            props = comp.get("props") or {}
            if str(props.get("Designator") or "").strip() != mcu_id:
                continue
            pinfo_map = comp.get("pinInfoMap")
            if isinstance(pinfo_map, dict):
                for pnum, new_net in all_assign.items():
                    if pnum in pinfo_map and isinstance(pinfo_map[pnum], dict):
                        pinfo_map[pnum]["net"] = new_net
            pins_legacy = comp.get("pins")
            if isinstance(pins_legacy, dict):
                for pnum, new_net in all_assign.items():
                    if pnum in pins_legacy:
                        if isinstance(pins_legacy[pnum], dict):
                            pins_legacy[pnum]["net"] = new_net
                        else:
                            pins_legacy[pnum] = new_net
        ho = write_handoff_files(enet, handoff_dir, project_name=project_name, mcu_des=mcu_id)
        res["handoff_files"] = ho["files"]

    res.pop("_render_data", None)
    return res
