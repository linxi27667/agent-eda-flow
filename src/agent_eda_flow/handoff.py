"""Schematic-to-PCB & Bidirectional Firmware Pin-Contract Engine (`v0.8.0`).

Natively compatible with `agent-mcu-flow`, plus deterministic reverse verification:
  1. Forward (`generate_handoff_bundle` / `write_handoff_files`):
     Emits `hardware_spec.json`, C11 `board_pins.h` & 4-layer `pcb_constraints.json`;
  2. Reverse (`verify_firmware_pin_contract`):
     Scans existing C/C++ firmware headers/sources (`BOARD_*`, CubeMX `*_GPIO_Port/*_Pin`,
     ESP-IDF `GPIO_NUM_*`, direct `PA5` macros) and STM32CubeMX `.ioc` files against the
     schematic netlist to catch post-revision pin drift (`PIN_NUMBER_MISMATCH`), reserved-pin
     misuse (`FIRMWARE_PIN_ON_RESERVED`), duplicate pin macros (`FIRMWARE_PIN_DUPLICATE`),
     multi-MCU bus contention (`MULTI_CONTROLLER_CONTENTION`), and I2C pull-up / strap errors.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .physics_solver import GND_NETS, parse_eng_value

STM32_PIN_RE = re.compile(r"^P([A-I])(\d{1,2})(?:$|[^0-9])", re.IGNORECASE)
ESP_PIN_RE = re.compile(r"^(?:GPIO|IO)(\d{1,2})(?:$|[^0-9])", re.IGNORECASE)
RESERVED_FUNC_RE = re.compile(
    r"^(NRST|RESET|CHIP_PU|EN|BOOT\d*|SWDIO|SWCLK|JTMS|JTCK|OSC_IN|OSC_OUT|HSE_IN|HSE_OUT|USB_D[PMN]|VCAP\d*)$",
    re.IGNORECASE,
)

MCU_KEYWORDS = ("STM32", "ESP32", "GD32", "CH32V", "MSPM0", "NRF52", "RP2040")

MCU_MEMORY_DEFAULTS: dict[str, tuple[int, int, int]] = {
    "STM32F407ZE": (512, 128, 168),
    "STM32F407ZG": (1024, 128, 168),
    "STM32F407VE": (512, 128, 168),
    "STM32F407VG": (1024, 128, 168),
    "STM32F103C8": (64, 20, 72),
    "STM32F103CB": (128, 20, 72),
    "STM32F103RC": (256, 48, 72),
    "STM32G431CB": (128, 32, 170),
    "STM32H743ZI": (2048, 1024, 480),
    "STM32H743VI": (2048, 1024, 480),
    "STM32H743II": (2048, 1024, 480),
    "STM32H743BI": (2048, 1024, 480),
    "STM32H743XI": (2048, 1024, 480),
    "STM32H743ZG": (1024, 1024, 480),
    "STM32H743VG": (1024, 1024, 480),
    "STM32H743IG": (1024, 1024, 480),
    "STM32H743BG": (1024, 1024, 480),
    "STM32H743AG": (1024, 1024, 480),
    "STM32H750VB": (128, 1024, 480),
    "STM32H750ZB": (128, 1024, 480),
    "STM32H750IB": (128, 1024, 480),
    "STM32H750XB": (128, 1024, 480),
    "STM32H723ZG": (1024, 564, 550),
    "STM32H723VG": (1024, 564, 550),
    "STM32H723ZE": (512, 564, 550),
    "STM32H723VE": (512, 564, 550),
    "ESP32-S3": (8192, 512, 240),
    "ESP32-P4": (16384, 768, 400),
    "ESP32-C6": (4096, 512, 160),
}

_STM32_FLASH_DENSITY_KB: dict[str, int] = {
    "4": 16,
    "6": 32,
    "8": 64,
    "B": 128,
    "C": 256,
    "D": 384,
    "E": 512,
    "F": 768,
    "G": 1024,
    "H": 1536,
    "I": 2048,
}

# Datasheet SRAM partition tables (KB) for complex multi-bus MCUs (e.g. ST DS12110 §2.2 for STM32H743/H750)
_STM32H743_H750_SRAM_PARTITIONS_KB: dict[str, int] = {
    "itcm": 64,
    "dtcm": 128,
    "axi_sram": 512,
    "sram1": 128,
    "sram2": 128,
    "sram3": 32,
    "sram4": 64,
    "backup_sram": 4,
}


def _resolve_mcu_hardware_profile(mcu_mpn: str) -> dict[str, Any]:
    """Resolve Flash/RAM/clock limits from exact prefix table + STM32 density-code datasheet fallback."""
    up = (mcu_mpn or "").strip().upper()
    flash_kb, ram_kb, sysclk_mhz = (512, 128, 168)
    matched = False
    for prefix, vals in sorted(MCU_MEMORY_DEFAULTS.items(), key=lambda kv: len(kv[0]), reverse=True):
        if up.startswith(prefix):
            flash_kb, ram_kb, sysclk_mhz = vals
            matched = True
            break

    if not matched:
        m_h7 = re.match(r"^STM32H7(4[23]|5[03]|2[35]|3[035])[A-Z]([468BCDEFGHI])", up)
        if m_h7:
            sub, dens = m_h7.group(1), m_h7.group(2)
            flash_kb = _STM32_FLASH_DENSITY_KB.get(dens, 1024)
            if sub in {"23", "25", "30", "33", "35"}:
                ram_kb, sysclk_mhz = (564, 550)
            else:
                ram_kb, sysclk_mhz = (1024, 480)
        else:
            m_f4 = re.match(r"^STM32F4(0[57]|1[57]|2[79]|3[79])[A-Z]([468BCDEFGHI])", up)
            if m_f4:
                flash_kb = _STM32_FLASH_DENSITY_KB.get(m_f4.group(2), 512)
                ram_kb = 256 if m_f4.group(1) in {"27", "29", "37", "39"} else 128
                sysclk_mhz = 180 if m_f4.group(1) in {"27", "29", "37", "39"} else 168
            else:
                m_f1 = re.match(r"^STM32F10[123][A-Z]([468BCDEFGHI])", up)
                if m_f1:
                    flash_kb = _STM32_FLASH_DENSITY_KB.get(m_f1.group(1), 64)
                    ram_kb, sysclk_mhz = (48 if flash_kb >= 256 else 20, 72)

    # STM32H7 clock tree (DS12110 Table 122): SYSCLK up to 480/550 MHz, AHB/HCLK = SYSCLK/2 (max 240/275 MHz),
    # APB1/APB2/APB3/APB4 = HCLK/2 (max 120/137.5 MHz — APB2 MUST NOT exceed 120 MHz on H743/H750!).
    if up.startswith("STM32H7"):
        ahb_mhz = min(275 if sysclk_mhz >= 520 else 240, sysclk_mhz // 2)
        apb_mhz = ahb_mhz // 2
        clock_cfg: dict[str, int] = {
            "target_sysclk_mhz": sysclk_mhz,
            "ahb_mhz": ahb_mhz,
            "apb1_mhz": apb_mhz,
            "apb2_mhz": apb_mhz,
            "apb3_mhz": apb_mhz,
            "apb4_mhz": apb_mhz,
        }
    else:
        clock_cfg = {
            "target_sysclk_mhz": sysclk_mhz,
            "apb1_mhz": sysclk_mhz // 4 if sysclk_mhz >= 120 else sysclk_mhz // 2,
            "apb2_mhz": sysclk_mhz // 2 if sysclk_mhz >= 120 else sysclk_mhz,
        }

    sram_partitions: dict[str, int] | None = None
    if re.match(r"^STM32H7(?:4[23]|5[03])", up):
        sram_partitions = dict(_STM32H743_H750_SRAM_PARTITIONS_KB)

    return {
        "flash_kb": flash_kb,
        "ram_kb": ram_kb,
        "clock": clock_cfg,
        "sram_partitions_kb": sram_partitions,
    }


def _detect_all_mcus(comps: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    by_des = {str((v.get("props") or {}).get("Designator") or ""): v for v in comps.values()}
    found: list[tuple[str, dict[str, Any]]] = []
    for des, comp in sorted(by_des.items()):
        if not des:
            continue
        mpn = str((comp.get("props") or {}).get("Manufacturer Part") or "").upper()
        val = str((comp.get("props") or {}).get("Value") or "").upper()
        if any(k in mpn or k in val for k in MCU_KEYWORDS):
            found.append((des, comp))
    return found


def _detect_mcu_component(comps: dict[str, Any], mcu_des: str | None = None) -> tuple[str, dict[str, Any]] | None:
    by_des = {str((v.get("props") or {}).get("Designator") or ""): v for v in comps.values()}
    if mcu_des and mcu_des in by_des:
        return mcu_des, by_des[mcu_des]
    mcus = _detect_all_mcus(comps)
    return mcus[0] if mcus else None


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
    for bus in ("UART", "USART", "SPI", "QSPI", "QUADSPI", "I2C", "CAN", "ETH", "USB", "ADC", "FMC", "SDRAM", "SAI", "I2S", "SDMMC", "SDIO", "TIM"):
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
        if any(k in nets for k in ("HSE", "MCU_OSC", "OSC_IN", "OSC_OUT", "RCC_OSC")):
            txt = f"{pr.get('Value', '')} {pr.get('Manufacturer Part', '')}".upper()
            m = re.search(r"(\d+)\s*M", txt)
            if m:
                return int(m.group(1))
    return 8


def _parse_pin_code(pname: str) -> tuple[str, str, str] | None:
    token = pname.strip().split("/")[0].split("(")[0].strip()
    m_stm = STM32_PIN_RE.match(token)
    if m_stm:
        port_l, bit_n = m_stm.group(1).upper(), str(int(m_stm.group(2)))
        return (port_l, bit_n, f"P{port_l}{bit_n}")
    m_esp = ESP_PIN_RE.match(token)
    if m_esp:
        bit_n = str(int(m_esp.group(1)))
        return ("GPIO", bit_n, f"GPIO{bit_n}")
    return None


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

    mcu_profile = _resolve_mcu_hardware_profile(mcu_mpn)
    flash_kb = int(mcu_profile["flash_kb"])
    ram_kb = int(mcu_profile["ram_kb"])
    clock_fields: dict[str, int] = dict(mcu_profile["clock"])

    pins_spec: list[dict[str, str]] = []
    c_macros: list[tuple[str, str, str, str, str]] = []
    peripherals_seen: set[str] = set()

    for _, pinfo in sorted(
        (mcu_comp.get("pinInfoMap") or {}).items(),
        key=lambda kv: int(kv[0]) if str(kv[0]).isdigit() else 999,
    ):
        pname = str(pinfo.get("name") or "").strip()
        net = str(pinfo.get("net") or "").strip()
        if (
            not net
            or net.startswith("$")
            or net.upper() in ("NC", "N/C", "NO_CONNECT", "GND", "VDD3V3", "VCC3V3", "VDDA_3V3", "VBAT", "VSSA")
        ):
            continue

        parsed = _parse_pin_code(pname)
        if not parsed:
            continue
        port_letter, bit_num, pin_code = parsed

        role = _infer_signal_role(net)
        label = _sanitize_c_ident(net)
        pins_spec.append({"pin": pin_code, "signal": role, "label": label, "net": net})
        c_macros.append((label, port_letter, bit_num, pin_code, net))

        for periph_pat in (
            r"(U?SART\d+)",
            r"(QUADSPI|QSPI)",
            r"(SPI\d+)",
            r"(I2C\d+)",
            r"(FDCAN\d+|CAN\d+)",
            r"(ETH)",
            r"(ADC\d*)",
            r"(FMC)",
            r"(SAI\d+)",
            r"(SDMMC\d+)",
            r"(I2S\d+)",
            r"(USB(?:_OTG_[FH]S)?)",
        ):
            mp = re.search(periph_pat, net.upper())
            if mp:
                peripherals_seen.add(mp.group(1))

    mem_budget: dict[str, Any] = {
        "flash_kb": flash_kb,
        "ram_kb": ram_kb,
        "max_flash_pct": 85.0,
        "max_ram_pct": 85.0,
        "max_func_stack_bytes": 512,
    }
    if mcu_profile.get("sram_partitions_kb"):
        mem_budget["sram_partitions_kb"] = mcu_profile["sram_partitions_kb"]

    hardware_spec = {
        "project": project_name,
        "mcu": mcu_mpn,
        "mcu_designator": actual_mcu_des,
        "clock": {
            "hse_mhz": hse_mhz,
            **clock_fields,
        },
        "memory_budget": mem_budget,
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

    needs_6layer = (
        any(n.upper().startswith(("FMC_", "SDRAM_")) for n in all_nets)
        or len(pins_spec) >= 70
    )
    recommended_stackup = (
        "JLC06161H-3313 (6-Layer: L1_SIG / L2_SOLID_GND / L3_SIG / L4_PWR / L5_SOLID_GND / L6_SIG)"
        if needs_6layer
        else "JLC04161H-7628 (4-Layer: L1_SIG / L2_SOLID_GND / L3_PWR / L4_SIG)"
    )

    pcb_constraints = {
        "project": project_name,
        "recommended_stackup": recommended_stackup,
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
                ("USB_OTG_FS_DP", "USB_OTG_FS_DM"),
                ("USB_HS_DP", "USB_HS_DM"),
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


def _scan_firmware_pin_macros(firmware_path: Path) -> list[dict[str, Any]]:
    """Extract `(label, pin_code, source_file, line_no)` declarations from C/C++ headers or CubeMX `.ioc`."""
    files: list[Path] = []
    if firmware_path.is_file():
        files.append(firmware_path)
    elif firmware_path.is_dir():
        for ext in ("*.h", "*.hpp", "*.c", "*.cpp", "*.ioc"):
            files.extend(sorted(firmware_path.rglob(ext)))

    decls: list[dict[str, Any]] = []
    board_ports: dict[tuple[str, str], tuple[str, int]] = {}
    board_pins: dict[tuple[str, str], tuple[str, int]] = {}
    cubemx_ports: dict[tuple[str, str], tuple[str, int]] = {}
    cubemx_pins: dict[tuple[str, str], tuple[str, int]] = {}

    re_b_port = re.compile(r'^\s*#define\s+BOARD_([A-Za-z0-9_]+)_PORT_NAME\s+"?GPIO([A-I])"?')
    re_b_pin = re.compile(r"^\s*#define\s+BOARD_([A-Za-z0-9_]+)_PIN_NUM\s+\(?(\d+)U?\)?")
    re_b_esp = re.compile(r"^\s*#define\s+BOARD_([A-Za-z0-9_]+)_GPIO_NUM\s+\(?(\d+)U?\)?")
    re_cmx_port = re.compile(r"^\s*#define\s+([A-Za-z0-9_]+)_GPIO_Port\s+GPIO([A-I])\b")
    re_cmx_pin = re.compile(r"^\s*#define\s+([A-Za-z0-9_]+)_Pin\s+GPIO_PIN_(\d+)\b")
    re_direct_stm = re.compile(
        r'^\s*#define\s+(?:BOARD_)?([A-Za-z0-9_]+?)(?:_PIN_CODE|_PIN|_GPIO_CODE|_GPIO)?\s+"?P([A-I])(\d{1,2})"?\b'
    )
    re_direct_esp = re.compile(
        r"^\s*#define\s+(?:BOARD_)?([A-Za-z0-9_]+?)(?:_PIN_CODE|_PIN|_GPIO_CODE|_GPIO)?\s+\(?(?:GPIO_NUM_|IO)(\d{1,2})\)?\b"
    )
    re_ioc_lbl = re.compile(r"^P([A-I])(\d{1,2})\.GPIO_Label=(.+)$")

    for fp in files:
        txt = fp.read_text(encoding="utf-8", errors="replace")
        fstr = fp.name
        if fp.suffix.lower() == ".ioc":
            for lno, raw in enumerate(txt.splitlines(), 1):
                m_ioc = re_ioc_lbl.match(raw.strip())
                if m_ioc:
                    pcode = f"P{m_ioc.group(1).upper()}{int(m_ioc.group(2))}"
                    lbl = _sanitize_c_ident(m_ioc.group(3))
                    decls.append({"label": lbl, "pin": pcode, "file": fstr, "line": lno})
            continue

        for lno, raw in enumerate(txt.splitlines(), 1):
            line = raw.split("/*")[0].split("//")[0].strip()
            if not line.startswith("#define"):
                continue
            m = re_b_port.match(line)
            if m:
                board_ports[(fstr, m.group(1).upper())] = (m.group(2).upper(), lno)
                continue
            m = re_b_pin.match(line)
            if m:
                board_pins[(fstr, m.group(1).upper())] = (str(int(m.group(2))), lno)
                continue
            m = re_b_esp.match(line)
            if m:
                decls.append({"label": m.group(1).upper(), "pin": f"GPIO{int(m.group(2))}", "file": fstr, "line": lno})
                continue
            m = re_cmx_port.match(line)
            if m:
                cubemx_ports[(fstr, _sanitize_c_ident(m.group(1)))] = (m.group(2).upper(), lno)
                continue
            m = re_cmx_pin.match(line)
            if m:
                cubemx_pins[(fstr, _sanitize_c_ident(m.group(1)))] = (str(int(m.group(2))), lno)
                continue
            m = re_direct_stm.match(line)
            if m:
                decls.append(
                    {
                        "label": _sanitize_c_ident(m.group(1)),
                        "pin": f"P{m.group(2).upper()}{int(m.group(3))}",
                        "file": fstr,
                        "line": lno,
                    }
                )
                continue
            m = re_direct_esp.match(line)
            if m:
                decls.append(
                    {
                        "label": _sanitize_c_ident(m.group(1)),
                        "pin": f"GPIO{int(m.group(2))}",
                        "file": fstr,
                        "line": lno,
                    }
                )

    for (fstr, lbl), (port_l, _lno) in sorted(board_ports.items()):
        if (fstr, lbl) in board_pins:
            bit_n, plno = board_pins[(fstr, lbl)]
            decls.append({"label": lbl, "pin": f"P{port_l}{bit_n}", "file": fstr, "line": plno})

    for (fstr, lbl), (port_l, _lno) in sorted(cubemx_ports.items()):
        if (fstr, lbl) in cubemx_pins:
            bit_n, plno = cubemx_pins[(fstr, lbl)]
            decls.append({"label": lbl, "pin": f"P{port_l}{bit_n}", "file": fstr, "line": plno})

    return decls


def verify_firmware_pin_contract(
    enet: dict[str, Any],
    firmware_path: Path | None = None,
    *,
    mcu_des: str | None = None,
) -> dict[str, Any]:
    """Bidirectionally verify firmware pin macros, multi-controller contention & I2C bus straps against schematic `.enet`."""
    comps = enet.get("components") or {}
    findings: list[dict[str, Any]] = []

    def add(code: str, severity: str, item: str, msg: str, fix: str = "") -> None:
        findings.append({"code": code, "severity": severity, "item": item, "msg": msg, "fix": fix})

    # 1. Multi-controller contention check
    mcus = _detect_all_mcus(comps)
    OPEN_DRAIN_OR_SHARED_RE = re.compile(r"(I2C|SDA|SCL|CAN|RS485|485_|SWD|NRST|RESET|GND|VCC|VDD|VBAT|VBUS)", re.IGNORECASE)
    if len(mcus) >= 2:
        net_controllers: dict[str, list[str]] = {}
        for mdes, mcomp in mcus:
            for pno, pinfo in (mcomp.get("pinInfoMap") or {}).items():
                net = str((pinfo or {}).get("net") or "").strip()
                if not net or net.upper() in GND_NETS or OPEN_DRAIN_OR_SHARED_RE.search(net):
                    continue
                net_controllers.setdefault(net, []).append(f"{mdes}.{pinfo.get('name') or pno}")
        for net, endpoints in sorted(net_controllers.items()):
            ctrl_set = {ep.split(".")[0] for ep in endpoints}
            # Allow point-to-point UART/SPI cross-links if signal name denotes directional bridge, flag general shared GPIO/TX-TX
            if len(ctrl_set) >= 2 and not re.search(r"(UART|USART|SPI|BRIDGE|LINK)", net, re.IGNORECASE):
                add(
                    "MULTI_CONTROLLER_CONTENTION",
                    "error",
                    net,
                    f"Net '{net}' is directly shared across multiple MCU controllers {endpoints}, risking push-pull driver contention.",
                    "Insert series current-limiting resistor or explicitly partition master/slave open-drain direction.",
                )

    # 2. I2C bus parallel pull-up resistance & slave hardware address-strap decoding
    resistors: list[tuple[str, float, str, str]] = []
    net_members: dict[str, list[tuple[str, str, str]]] = {}
    for _cid, comp in comps.items():
        pr = comp.get("props") or {}
        des = str(pr.get("Designator") or "").strip()
        if not des:
            continue
        add_bom = str(pr.get("Add into BOM") or "yes").strip().lower() not in {"no", "false", "0"}
        p_clean: list[tuple[str, str, str]] = []
        for pno, pinfo in (comp.get("pinInfoMap") or {}).items():
            pn = str((pinfo or {}).get("name") or pno)
            nt = str((pinfo or {}).get("net") or "").strip()
            if nt and nt.upper() != "NC":
                p_clean.append((str(pno), pn, nt))
                net_members.setdefault(nt, []).append((des, str(pno), pn))
        if add_bom and re.match(r"^R\d+$", des.upper()) and len(p_clean) == 2:
            rv = parse_eng_value(str(pr.get("Value") or pr.get("Manufacturer Part") or ""), expected_kind="R")
            if rv and rv > 0:
                resistors.append((des, rv, p_clean[0][2], p_clean[1][2]))

    i2c_nets = sorted(
        n for n in net_members if re.search(r"(^|_)(I2C\d*_(?:SDA|SCL)|SDA\d*|SCL\d*)($|_)", n, re.IGNORECASE)
    )
    i2c_report: list[dict[str, Any]] = []
    i2c_attached_ics: set[str] = set()
    for inet in i2c_nets:
        ic_touches = [d for d, _, _ in net_members[inet] if d.upper().startswith("U")]
        i2c_attached_ics.update(ic_touches)
        pullups: list[tuple[str, float, str]] = []
        for rdes, rval, n1, n2 in resistors:
            other = n2 if n1 == inet else (n1 if n2 == inet else "")
            if other and other.upper() not in GND_NETS and any(k in other.upper() for k in ("VCC", "VDD", "3V3", "5V", "1V8", "PWR")):
                pullups.append((rdes, rval, other))
        if not pullups and len(ic_touches) >= 2:
            add(
                "I2C_PULLUP_MISSING",
                "error",
                inet,
                f"I2C open-drain bus '{inet}' connects {ic_touches} with 0 pull-up resistors to a power rail.",
                "Add 2.2kΩ–4.7kΩ pull-up resistor to the bus logic rail.",
            )
            req_ohm = None
        elif pullups:
            inv_sum = sum(1.0 / rv for _, rv, _ in pullups)
            req_ohm = round(1.0 / inv_sum, 1)
            if req_ohm < 680.0 or req_ohm > 22000.0:
                add(
                    "I2C_PULLUP_OUT_OF_RANGE",
                    "warning",
                    inet,
                    f"I2C bus '{inet}' parallel equivalent pull-up is {req_ohm:.0f} Ω (from {[p[0] for p in pullups]}), outside 680Ω..22kΩ.",
                    "Adjust parallel pull-up resistors so equivalent R_eq sits between 1.8kΩ and 4.7kΩ.",
                )
        else:
            req_ohm = None
        i2c_report.append(
            {
                "net": inet,
                "devices": sorted(set(ic_touches)),
                "pullups": [f"{rd}={rv:g}Ω->{rl}" for rd, rv, rl in pullups],
                "equivalent_pullup_ohm": req_ohm,
            }
        )

    address_straps: dict[str, dict[str, str]] = {}
    by_des_comp = {str((c.get("props") or {}).get("Designator") or ""): c for c in comps.values()}
    for ic_des in sorted(i2c_attached_ics):
        cobj = by_des_comp.get(ic_des)
        if not cobj:
            continue
        straps: dict[str, str] = {}
        for _pno, pinfo in (cobj.get("pinInfoMap") or {}).items():
            pn = str((pinfo or {}).get("name") or "").strip().upper()
            nt = str((pinfo or {}).get("net") or "").strip()
            if re.match(r"^(A[0-2]|AD[0-1]|ADDR|SA0)$", pn) and nt:
                if nt.upper() in GND_NETS:
                    straps[pn] = "0 (GND)"
                elif any(k in nt.upper() for k in ("VCC", "VDD", "3V3", "5V", "1V8")):
                    straps[pn] = f"1 ({nt})"
                else:
                    straps[pn] = f"NET:{nt}"
        if straps:
            address_straps[ic_des] = straps

    # 3. Firmware source/header reverse drift audit
    mcu_found = _detect_mcu_component(comps, mcu_des)
    fw_checked_count = 0
    if firmware_path is not None:
        if not mcu_found:
            add("NO_MCU_IN_SCHEMATIC", "error", "MCU", "Cannot verify firmware macros: no supported MCU found in schematic.")
        else:
            actual_des, mcu_comp = mcu_found
            sch_label_to_pin: dict[str, tuple[str, str]] = {}
            reserved_pin_codes: dict[str, str] = {}

            for _pno, pinfo in (mcu_comp.get("pinInfoMap") or {}).items():
                pname = str((pinfo or {}).get("name") or "").strip()
                net = str((pinfo or {}).get("net") or "").strip()
                parsed = _parse_pin_code(pname)
                pcode = parsed[2] if parsed else pname.upper()
                if RESERVED_FUNC_RE.match(pname) or RESERVED_FUNC_RE.match(net):
                    if pcode:
                        reserved_pin_codes[pcode] = net or pname
                if not parsed or not net or net.upper() in GND_NETS or net.upper() in {"NC", "N/C", "NO_CONNECT"}:
                    continue
                lbl = _sanitize_c_ident(net)
                sch_label_to_pin[lbl] = (pcode, net)
                sch_label_to_pin[_sanitize_c_ident(net.replace("MCU_", ""))] = (pcode, net)

            decls = _scan_firmware_pin_macros(firmware_path)
            fw_checked_count = len(decls)
            pin_owners: dict[str, list[tuple[str, str, int]]] = {}

            for d in decls:
                lbl = d["label"]
                fpin = d["pin"]
                loc = f"{d['file']}:{d['line']}"
                pin_owners.setdefault(fpin, []).append((lbl, d["file"], d["line"]))

                res_lbl = _sanitize_c_ident(reserved_pin_codes[fpin]) if fpin in reserved_pin_codes else ""
                if (
                    fpin in reserved_pin_codes
                    and lbl != res_lbl
                    and lbl not in {"SWDIO", "SWCLK", "NRST", "RESET", "OSC_IN", "OSC_OUT", "HSE_IN", "HSE_OUT"}
                ):
                    add(
                        "FIRMWARE_PIN_ON_RESERVED",
                        "error",
                        f"{lbl} ({loc})",
                        f"Firmware macro '{lbl}' targets hardware-reserved pin {fpin} ({reserved_pin_codes[fpin]}) on {actual_des}.",
                        f"Reassign '{lbl}' in {d['file']} to its dedicated GPIO pin.",
                    )
                    continue

                if lbl in sch_label_to_pin:
                    expected_pin, net_orig = sch_label_to_pin[lbl]
                    if fpin != expected_pin:
                        add(
                            "PIN_NUMBER_MISMATCH",
                            "error",
                            f"{lbl} ({loc})",
                            f"Pin drift on net '{net_orig}': schematic connects {actual_des}.{expected_pin}, but firmware '{lbl}' specifies {fpin} ({loc}).",
                            f"Update '{lbl}' in {d['file']} from {fpin} to {expected_pin}.",
                        )
                else:
                    add(
                        "NET_NOT_IN_SCHEMATIC",
                        "warning",
                        f"{lbl} ({loc})",
                        f"Firmware macro '{lbl}' ({fpin} at {loc}) has no matching net on schematic MCU {actual_des}.",
                        "Verify whether the schematic net was renamed or removed.",
                    )

            for fpin, owners in sorted(pin_owners.items()):
                distinct_labels = sorted({o[0] for o in owners})
                if len(distinct_labels) >= 2:
                    add(
                        "FIRMWARE_PIN_DUPLICATE",
                        "error",
                        f"{fpin} ({distinct_labels})",
                        f"Physical MCU pin {fpin} is claimed by multiple distinct firmware signal macros: {distinct_labels}.",
                        "Ensure each physical GPIO pin maps to a single signal role.",
                    )

    errors = [f for f in findings if f["severity"] == "error"]
    warnings = [f for f in findings if f["severity"] == "warning"]
    passed = len(errors) == 0

    return {
        "passed": passed,
        "verdict": "PASS" if passed else "FAIL",
        "exit_code": 0 if passed else 1,
        "controllers_detected": [m[0] for m in mcus],
        "firmware_macros_checked": fw_checked_count,
        "i2c_buses": i2c_report,
        "i2c_address_straps": address_straps,
        "summary": {
            "error_count": len(errors),
            "warning_count": len(warnings),
        },
        "findings": findings,
    }
