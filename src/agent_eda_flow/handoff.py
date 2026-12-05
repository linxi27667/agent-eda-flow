"""Schematic-to-PCB & Firmware Handoff Exporter (natively compatible with `agent-mcu-flow`)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

STM32_PIN_RE = re.compile(r"^P([A-I])(\d{1,2})\b")
ESP_PIN_RE = re.compile(r"^(?:GPIO|IO)(\d{1,2})\b", re.IGNORECASE)

MCU_MEMORY_DEFAULTS: dict[str, tuple[int, int, int]] = {
    "STM32F407ZE": (512, 128, 168),
    "STM32F407VE": (512, 128, 168),
    "STM32F407VG": (1024, 128, 168),
    "STM32F103C8": (64, 20, 72),
    "STM32F103RC": (256, 48, 72),
    "STM32G431CB": (128, 32, 170),
    "STM32H743VI": (2048, 1024, 480),
}


def _detect_mcu_component(comps: dict[str, Any], mcu_des: str | None = None) -> tuple[str, dict[str, Any]] | None:
    by_des = {str((v.get("props") or {}).get("Designator") or ""): v for v in comps.values()}
    if mcu_des and mcu_des in by_des:
        return mcu_des, by_des[mcu_des]
    for des, comp in sorted(by_des.items()):
        mpn = str((comp.get("props") or {}).get("Manufacturer Part") or "").upper()
        if any(k in mpn for k in ("STM32", "ESP32", "GD32", "CH32V", "MSPM0")):
            return des, comp
    return None


def _infer_signal_role(net_name: str) -> str:
    up = net_name.upper()
    if "SWDIO" in up:
        return "SYS_JTMS-SWDIO"
    if "SWCLK" in up:
        return "SYS_JTCK-SWCLK"
    if "HSE_IN" in up or "OSC_IN" in up:
        return "RCC_OSC_IN"
    if "HSE_OUT" in up or "OSC_OUT" in up:
        return "RCC_OSC_OUT"
    for bus in ("UART", "USART", "SPI", "I2C", "CAN", "ETH", "USB", "ADC"):
        if bus in up:
            return net_name
    if any(k in up for k in ("INPUT", "IRQ", "KEY", "SW", "FAULT", "RX")):
        return "GPIO_Input"
    return "GPIO_Output"


def _sanitize_c_ident(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_]+", "_", name.strip()).strip("_").upper()
    if cleaned.startswith("MCU_"):
        cleaned = cleaned[4:]
    if not cleaned or cleaned[0].isdigit():
        cleaned = "SIG_" + cleaned
    return cleaned


def _detect_hse_mhz(comps: dict[str, Any]) -> int:
    for comp in comps.values():
        pr = comp.get("props") or {}
        if not str(pr.get("Designator") or "").startswith("X"):
            continue
        pins = comp.get("pinInfoMap") or {}
        nets = " ".join(str(v.get("net") or "") for v in pins.values()).upper()
        if "HSE" in nets or "MCU_OSC" in nets:
            txt = f"{pr.get('Value', '')} {pr.get('Manufacturer Part', '')}".upper()
            m = re.search(r"(\d+)\s*M", txt)
            if m:
                return int(m.group(1))
    return 8


def generate_handoff_bundle(
    enet: dict[str, Any], project_name: str = "board_ctrl", mcu_des: str | None = None
) -> dict[str, Any]:
    comps = enet.get("components") or {}
    mcu_found = _detect_mcu_component(comps, mcu_des)
    if not mcu_found:
        raise ValueError("No supported MCU component (STM32/ESP32/GD32/CH32V/MSPM0) found in netlist.")

    actual_mcu_des, mcu_comp = mcu_found
    mcu_mpn = str((mcu_comp.get("props") or {}).get("Manufacturer Part") or "STM32F407ZET6").strip()
    hse_mhz = _detect_hse_mhz(comps)

    flash_kb, ram_kb, sysclk_mhz = (512, 128, 168)
    for prefix, vals in MCU_MEMORY_DEFAULTS.items():
        if mcu_mpn.upper().startswith(prefix):
            flash_kb, ram_kb, sysclk_mhz = vals
            break

    pins_spec: list[dict[str, str]] = []
    c_macros: list[tuple[str, str, str, str, str]] = []
    peripherals_seen: set[str] = set()

    for _, pinfo in sorted(
        (mcu_comp.get("pinInfoMap") or {}).items(),
        key=lambda kv: int(kv[0]) if str(kv[0]).isdigit() else 999,
    ):
        pname = str(pinfo.get("name") or "").strip()
        net = str(pinfo.get("net") or "").strip()
        if not net or net.startswith("$") or net.upper() in ("GND", "VDD3V3", "VCC3V3", "VDDA_3V3", "VBAT", "VSSA"):
            continue

        m_stm = STM32_PIN_RE.match(pname)
        m_esp = ESP_PIN_RE.match(pname)
        if m_stm:
            port_letter, bit_num = m_stm.group(1), m_stm.group(2)
            pin_code = f"P{port_letter}{bit_num}"
        elif m_esp:
            port_letter, bit_num = "GPIO", m_esp.group(1)
            pin_code = f"GPIO{bit_num}"
        else:
            continue

        role = _infer_signal_role(net)
        label = _sanitize_c_ident(net)
        pins_spec.append({"pin": pin_code, "signal": role, "label": label, "net": net})
        c_macros.append((label, port_letter, bit_num, pin_code, net))

        for periph_pat in (r"(U?SART\d+)", r"(SPI\d+)", r"(I2C\d+)", r"(CAN\d+)", r"(ETH)", r"(ADC\d*)"):
            mp = re.search(periph_pat, net.upper())
            if mp:
                peripherals_seen.add(mp.group(1))

    hardware_spec = {
        "project": project_name,
        "mcu": mcu_mpn,
        "mcu_designator": actual_mcu_des,
        "clock": {
            "hse_mhz": hse_mhz,
            "target_sysclk_mhz": sysclk_mhz,
            "apb1_mhz": sysclk_mhz // 4 if sysclk_mhz >= 120 else sysclk_mhz // 2,
            "apb2_mhz": sysclk_mhz // 2 if sysclk_mhz >= 120 else sysclk_mhz,
        },
        "memory_budget": {
            "flash_kb": flash_kb,
            "ram_kb": ram_kb,
            "max_flash_pct": 85.0,
            "max_ram_pct": 85.0,
            "max_func_stack_bytes": 512,
        },
        "debug": {
            "interface": "SWD",
            "probe": "J-Link",
            "log_channel": "USART1_115200 + SEGGER_RTT_CH0",
        },
        "peripherals": [{"ip": ip} for ip in sorted(peripherals_seen)],
        "pins": pins_spec,
    }

    header_lines = [
        "/* Auto-generated from EasyEDA Pro finalized schematic netlist (.enet) — DO NOT EDIT MANUALLY */",
        "#ifndef BOARD_PINS_H",
        "#define BOARD_PINS_H",
        "",
        f"/* Target MCU: {mcu_mpn} ({actual_mcu_des}), HSE={hse_mhz}MHz, Active Signal Pins={len(c_macros)} */",
        "",
    ]
    used_labels: set[str] = set()
    for label, port_letter, bit_num, pin_code, net in sorted(c_macros, key=lambda x: x[0]):
        uniq_label = label if label not in used_labels else f"{label}_{pin_code}"
        used_labels.add(uniq_label)
        if port_letter == "GPIO":
            header_lines.append(f"#define BOARD_{uniq_label}_GPIO_NUM   ({bit_num}U)  /* Net: {net} */")
        else:
            header_lines.append(f'#define BOARD_{uniq_label}_PORT_NAME  "GPIO{port_letter}"  /* {pin_code} -> Net: {net} */')
            header_lines.append(f"#define BOARD_{uniq_label}_PIN_NUM    ({bit_num}U)")
    header_lines.extend(["", "#endif /* BOARD_PINS_H */", ""])

    all_nets: set[str] = set()
    dnp_parts: list[str] = []
    hv_parts: list[str] = []
    tantalum_parts: list[str] = []
    for comp in comps.values():
        pr = comp.get("props") or {}
        des = str(pr.get("Designator") or "")
        mpn = str(pr.get("Manufacturer Part") or "")
        add_bom = str(pr.get("Add into BOM") or "yes").lower() == "yes"
        if not add_bom and not des.startswith(("TP", "MARK")):
            dnp_parts.append(des)
        if any(k in mpn.upper() for k in ("HF32F", "HR911105", "EL357", "PC817")):
            hv_parts.append(f"{des} ({mpn})")
        if mpn.upper().startswith(("TAJA", "TAJB", "TAJC")):
            tantalum_parts.append(f"{des} ({mpn})")
        for pinfo in (comp.get("pinInfoMap") or {}).values():
            n = str(pinfo.get("net") or "").strip()
            if n:
                all_nets.add(n)

    pcb_constraints = {
        "project": project_name,
        "recommended_stackup": "JLC04161H-7628 (4-Layer: L1_SIG / L2_SOLID_GND / L3_PWR / L4_SIG)",
        "power_rails": sorted(n for n in all_nets if any(k in n.upper() for k in ("24V", "VCC", "VDD", "VBUS"))),
        "rf_50ohm_cpwg_nets": sorted(n for n in all_nets if n.upper().startswith(("ANT_", "NFC_TX"))),
        "dnp_collinear_zero_stub_parts": sorted(dnp_parts),
        "diff_pairs": [
            {"pos": p, "neg": n, "impedance_ohm": 90 if "DP" in p or "USB" in p else 100}
            for p, n in [
                ("ETH_TXP", "ETH_TXN"),
                ("ETH_RXP", "ETH_RXN"),
                ("4G_DP", "4G_DN"),
                ("USB_DP", "USB_DM"),
            ]
            if p in all_nets and n in all_nets
        ],
        "isolation_and_creepage_parts": sorted(hv_parts),
        "polarized_tantalum_caps_pin1_plus": sorted(tantalum_parts),
    }

    return {
        "hardware_spec": hardware_spec,
        "board_pins_h": "\n".join(header_lines),
        "pcb_constraints": pcb_constraints,
    }


def write_handoff_files(
    enet: dict[str, Any], out_dir: Path, project_name: str = "board_ctrl", mcu_des: str | None = None
) -> dict[str, Any]:
    bundle = generate_handoff_bundle(enet, project_name=project_name, mcu_des=mcu_des)
    out_dir.mkdir(parents=True, exist_ok=True)
    hw_path = out_dir / "hardware_spec.json"
    h_path = out_dir / "board_pins.h"
    pcb_path = out_dir / "pcb_constraints.json"

    hw_path.write_text(json.dumps(bundle["hardware_spec"], ensure_ascii=False, indent=2), encoding="utf-8")
    h_path.write_text(bundle["board_pins_h"], encoding="utf-8")
    pcb_path.write_text(json.dumps(bundle["pcb_constraints"], ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "ok": True,
        "mcu": bundle["hardware_spec"]["mcu"],
        "active_pin_count": len(bundle["hardware_spec"]["pins"]),
        "files": {
            "hardware_spec": str(hw_path.resolve()),
            "board_pins_h": str(h_path.resolve()),
            "pcb_constraints": str(pcb_path.resolve()),
        },
    }
