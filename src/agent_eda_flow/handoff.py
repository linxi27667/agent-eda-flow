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

import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any

from .board_plan import BoardPlan
from .eprj3_parser import ParsedPcb, PcbComponent, load_project_docs, parse_pcb_from_docs
from .physics_solver import GND_NETS, parse_eng_value
from .si_pi_engine import JLCPCB_STACKUPS

MIL_TO_MM = 0.0254
TALL_COMPONENT_MIN_HEIGHT_MM = 2.5

_STACKUP_THICKNESS_RE = re.compile(r"(\d+(?:\.\d+)?)\s*mm", re.IGNORECASE)
_STACKUP_CODE_THICK_RE = re.compile(r"^JLC0[46](08|10|12|16)", re.IGNORECASE)
_MOUNTING_HOLE_REF_RE = re.compile(r"^(?:TP[1-4]|(?:M2(?:\.5)?|M3|M4|MH|HOLE|MOUNT)\d*)$", re.IGNORECASE)
_MOUNTING_HOLE_FP_RE = re.compile(
    r"(MOUNTING[-_]?HOLE|M[234](?:\.5)?[-_]?HOLE|NPTH[-_]?M[234]|HOLE[-_]?M[234])",
    re.IGNORECASE,
)
_CONNECTOR_DES_RE = re.compile(r"^(CN|J|TB|USB|SMA|CON|JP|ANT|RF)\d*", re.IGNORECASE)
_NON_CONNECTOR_DES_RE = re.compile(
    r"^(R|C|L|D|Q|U|F|X|Y|LED|TVS|RV|RLY|TP|MARK|FB|ZD)\d+",
    re.IGNORECASE,
)
_CONNECTOR_FP_RE = re.compile(
    r"(RJ45|HR9111|TYPE[-_]?C|USB[-_]?|SMA[-_]?[KJ]?|SMA[-_]?RF|U\.?FL|WJ2EDG|WJ15EDG|"
    r"KF301|MAINS|HDR|CONN|PH2\.?0|XH2\.?54|JST|FPC|MICROSD|TF[-_]?0|PINHD)",
    re.IGNORECASE,
)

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
    "ESP32-S31": (16384, 512, 320),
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


def _detect_hse_mhz(comps: dict[str, Any], mcu_comp: dict[str, Any] | None = None) -> int:
    """Detect actual primary MCU crystal frequency in MHz from connected crystal nets & part value/MPN."""
    mcu_nets: set[str] = set()
    if mcu_comp is not None:
        for v in (mcu_comp.get("pinInfoMap") or {}).values():
            n = str(v.get("net") or "").strip().upper()
            if n:
                mcu_nets.add(n)

    def _parse_xtal_mhz(pr: dict[str, Any]) -> int | None:
        txt = f"{pr.get('Value', '')} {pr.get('Manufacturer Part', '')}".upper()
        if "KHZ" in txt or "32.768" in txt:
            return None
        m = re.search(r"(\d+(?:\.\d+)?)\s*M(?:HZ)?\b", txt)
        if m:
            val_f = float(m.group(1))
            if 1.0 <= val_f <= 200.0:
                return int(round(val_f))
        # Fallback for part numbers encoding MHz directly (e.g. X322540MOB4SI / 40MHz)
        m2 = re.search(r"(\d+)\s*M", txt)
        if m2:
            val_i = int(m2.group(1))
            if 1 <= val_i <= 200:
                return val_i
        return None

    fallback_mhz: int | None = None
    for comp in comps.values():
        pr = comp.get("props") or {}
        des = str(pr.get("Designator") or "").upper()
        if not des.startswith(("X", "Y")):
            continue
        pins = comp.get("pinInfoMap") or {}
        pin_nets = {str(v.get("net") or "").strip().upper() for v in pins.values() if str(v.get("net") or "").strip()}
        nets_joined = " ".join(sorted(pin_nets))
        mhz = _parse_xtal_mhz(pr)
        if mhz is None:
            continue
        # Tier 1: Crystal shares an oscillation net directly with the target MCU
        if mcu_nets and (pin_nets & mcu_nets):
            return mhz
        # Tier 2: Crystal net matches standard HSE/XTAL/OSC keywords
        if any(k in nets_joined for k in ("HSE", "MCU_OSC", "OSC_IN", "OSC_OUT", "RCC_OSC", "XTAL", "XIN", "XOUT", "CLKIN")):
            if fallback_mhz is None:
                fallback_mhz = mhz
        elif fallback_mhz is None:
            fallback_mhz = mhz
    return fallback_mhz if fallback_mhz is not None else 8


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
    hse_mhz = _detect_hse_mhz(comps, mcu_comp=mcu_comp)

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
    hw_bytes = _canonical_hardware_spec_bytes(hardware_spec)
    spec_sha256 = hashlib.sha256(hw_bytes).hexdigest()
    safe_mcu_c = mcu_mpn.replace("\\", "\\\\").replace('"', '\\"')

    header_lines = [
        "/* Auto-generated from EasyEDA Pro finalized schematic netlist (.enet) — DO NOT EDIT MANUALLY */",
        "#ifndef BOARD_PINS_H",
        "#define BOARD_PINS_H",
        "",
        f"/* Target MCU: {mcu_mpn} ({actual_mcu_des}), HSE={hse_mhz}MHz, Active Signal Pins={len(c_macros)} */",
        f'#define BOARD_PINS_MCU_NAME      "{safe_mcu_c}"',
        f'#define BOARD_PINS_SPEC_SHA256   "{spec_sha256}"',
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
        "board_pins_h": "\n".join(header_lines).replace("\r\n", "\n"),
        "pcb_constraints": pcb_constraints,
        "spec_sha256": spec_sha256,
    }


def _canonical_hardware_spec_bytes(hardware_spec: dict[str, Any]) -> bytes:
    """Serialize `hardware_spec` deterministically (UTF-8 + LF) so SHA-256 matches on Windows and Linux."""
    return (json.dumps(hardware_spec, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def write_handoff_files(
    enet: dict[str, Any], out_dir: Path, project_name: str = "board_ctrl", mcu_des: str | None = None
) -> dict[str, Any]:
    bundle = generate_handoff_bundle(enet, project_name=project_name, mcu_des=mcu_des)
    out_dir.mkdir(parents=True, exist_ok=True)
    hw_path = out_dir / "hardware_spec.json"
    h_path = out_dir / "board_pins.h"
    pcb_path = out_dir / "pcb_constraints.json"

    hw_bytes = _canonical_hardware_spec_bytes(bundle["hardware_spec"])
    hw_path.write_bytes(hw_bytes)
    h_path.write_bytes(bundle["board_pins_h"].replace("\r\n", "\n").encode("utf-8"))
    pcb_path.write_bytes(
        (json.dumps(bundle["pcb_constraints"], ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    )
    return {
        "ok": True,
        "mcu": bundle["hardware_spec"]["mcu"],
        "active_pin_count": len(bundle["hardware_spec"]["pins"]),
        "spec_sha256": bundle["spec_sha256"],
        "files": {
            "hardware_spec": str(hw_path.resolve()),
            "board_pins_h": str(h_path.resolve()),
            "pcb_constraints": str(pcb_path.resolve()),
        },
    }


def _scan_firmware_files(firmware_path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract pin macro declarations and `BOARD_PINS_SPEC_SHA256` metadata from C/C++ headers/sources or `.ioc`."""
    files: list[Path] = []
    if firmware_path.is_file():
        files.append(firmware_path)
    elif firmware_path.is_dir():
        for ext in ("*.h", "*.hpp", "*.c", "*.cpp", "*.ioc"):
            files.extend(sorted(firmware_path.rglob(ext)))

    decls: list[dict[str, Any]] = []
    sha_entries: list[dict[str, Any]] = []
    board_ports: dict[tuple[str, str], tuple[str, int]] = {}
    board_pins: dict[tuple[str, str], tuple[str, int]] = {}
    cubemx_ports: dict[tuple[str, str], tuple[str, int]] = {}
    cubemx_pins: dict[tuple[str, str], tuple[str, int]] = {}

    re_b_mcu = re.compile(r'^\s*#define\s+BOARD_PINS_MCU_NAME\s+(?:"([^"]*)"|(\S+))')
    re_b_sha = re.compile(r'^\s*#define\s+BOARD_PINS_SPEC_SHA256\s+(?:"([^"]*)"|(\S+))')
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
            if re_b_mcu.match(line):
                continue
            m_sha = re_b_sha.match(line)
            if m_sha:
                sha_val = (m_sha.group(1) if m_sha.group(1) is not None else (m_sha.group(2) or "")).strip()
                sha_entries.append({"sha256": sha_val, "file": fstr, "line": lno})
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

    return decls, sha_entries


def _scan_firmware_pin_macros(firmware_path: Path) -> list[dict[str, Any]]:
    """Extract `(label, pin_code, source_file, line_no)` declarations from C/C++ headers or CubeMX `.ioc`."""
    decls, _sha = _scan_firmware_files(firmware_path)
    return decls


def verify_firmware_pin_contract(
    enet: dict[str, Any],
    firmware_path: Path | None = None,
    *,
    mcu_des: str | None = None,
    expected_spec_sha256: str | None = None,
) -> dict[str, Any]:
    """Bidirectionally verify firmware pin macros, spec SHA-256 contract, multi-controller contention & I2C straps."""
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
    spec_sha256_found: str | None = None
    expected_norm = expected_spec_sha256.strip().lower() if expected_spec_sha256 else None
    if firmware_path is not None:
        decls, sha_entries = _scan_firmware_files(firmware_path)
        if sha_entries:
            preferred_sha = next((e for e in sha_entries if e["file"].lower() == "board_pins.h"), sha_entries[0])
            spec_sha256_found = preferred_sha["sha256"]

        if expected_norm:
            if not sha_entries:
                add(
                    "PIN_CONTRACT_SHA256_MISSING",
                    "error",
                    "BOARD_PINS_SPEC_SHA256",
                    f"Expected BOARD_PINS_SPEC_SHA256 '{expected_norm}' in firmware sources, but macro was not found.",
                    "Regenerate board_pins.h via `agent-eda handoff` so BOARD_PINS_SPEC_SHA256 matches hardware_spec.json.",
                )
            else:
                mismatched_shas = [e for e in sha_entries if e["sha256"].lower() != expected_norm]
                if mismatched_shas:
                    first_bad = mismatched_shas[0]
                    spec_sha256_found = first_bad["sha256"]
                    add(
                        "PIN_CONTRACT_SHA256_MISMATCH",
                        "error",
                        f"BOARD_PINS_SPEC_SHA256 ({first_bad['file']}:{first_bad['line']})",
                        (
                            f"Firmware BOARD_PINS_SPEC_SHA256='{first_bad['sha256']}' does not match "
                            f"hardware_spec.json SHA-256 '{expected_norm}'."
                        ),
                        "Regenerate board_pins.h via `agent-eda handoff` after schematic changes.",
                    )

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
        "spec_sha256_found": spec_sha256_found,
        "i2c_buses": i2c_report,
        "i2c_address_straps": address_straps,
        "summary": {
            "error_count": len(errors),
            "warning_count": len(warnings),
        },
        "findings": findings,
    }


def _resolve_pcb_thickness_mm(stackup: str | None = None, explicit: Any = None) -> float:
    if explicit is not None:
        val = float(explicit)
        if not math.isfinite(val) or val <= 0:
            raise ValueError(f"pcb_thickness_mm must be positive finite, got {explicit!r}")
        return round(val, 3)
    if stackup:
        key = str(stackup).strip().upper()
        preset = JLCPCB_STACKUPS.get(key)
        if preset is None:
            for k, v in JLCPCB_STACKUPS.items():
                if key in k.upper():
                    preset = v
                    break
        if preset is not None:
            m = _STACKUP_THICKNESS_RE.search(preset.description)
            if m:
                return round(float(m.group(1)), 3)
        m_txt = _STACKUP_THICKNESS_RE.search(key)
        if m_txt:
            return round(float(m_txt.group(1)), 3)
        m_code = _STACKUP_CODE_THICK_RE.match(key)
        if m_code:
            return round(int(m_code.group(1)) / 10.0, 3)
    return 1.6


def _is_connector_designator(des: str, mpn: str = "", footprint: str = "", value: str = "") -> bool:
    ud = des.strip().upper()
    if _CONNECTOR_DES_RE.match(ud):
        return True
    if _NON_CONNECTOR_DES_RE.match(ud):
        return False
    return bool(_CONNECTOR_FP_RE.search(f"{mpn} {footprint} {value}"))


def _is_mounting_hole_comp(des: str, comp: PcbComponent) -> bool:
    ud = des.strip().upper()
    meta = f"{comp.mpn} {comp.footprint_name} {comp.value}"
    if _MOUNTING_HOLE_FP_RE.search(meta) and len(comp.pads) <= 1:
        return True
    if _MOUNTING_HOLE_REF_RE.match(ud) and len(comp.pads) <= 1:
        if ud.startswith("TP") and comp.pads and comp.pads[0].hole_d < 70.0:
            return False
        return True
    if len(comp.pads) == 1 and comp.pads[0].hole_d >= 75.0 and not _is_connector_designator(
        des, comp.mpn, comp.footprint_name, comp.value
    ):
        return True
    return False


def _mounting_hole_diameter_mm(comp: PcbComponent) -> float:
    if comp.pads and comp.pads[0].hole_d > 0:
        return round(comp.pads[0].hole_d * MIL_TO_MM, 3)
    meta = f"{comp.mpn} {comp.footprint_name} {comp.value}".upper()
    for pat, diam in (("M2.5", 2.7), ("M2", 2.2), ("M3", 3.2), ("M4", 4.2)):
        if pat in meta:
            return diam
    m_num = re.search(r"(?:HOLE|NPTH|D)[-_]?(\d+(?:\.\d+)?)\s*(?:MM)?", meta)
    if m_num:
        cand = float(m_num.group(1))
        if 1.0 <= cand <= 12.0:
            return round(cand, 3)
    bw = abs(comp.bbox[2] - comp.bbox[0]) * MIL_TO_MM
    bh = abs(comp.bbox[3] - comp.bbox[1]) * MIL_TO_MM
    est = min(bw, bh)
    if 1.5 <= est <= 8.0:
        return round(est, 3)
    return 3.2


def _estimate_component_height_mm(
    des: str, mpn: str = "", footprint: str = "", value: str = "", explicit_height: Any = None
) -> float:
    if explicit_height is not None:
        val = float(explicit_height)
        if not math.isfinite(val) or val <= 0:
            raise ValueError(f"component height_mm must be positive finite, got {explicit_height!r}")
        return round(val, 2)
    des_u = des.strip().upper()
    txt = f"{des_u} {mpn} {footprint} {value}".upper()
    if des_u.startswith("RLY") or re.search(r"(RELAY|HF32F|SRD-|HK4100|G5LE|JQ1P)", txt):
        return 16.0
    if re.search(r"(RJ45|HR9111)", txt):
        return 13.5
    if re.search(r"(WJ2EDG|WJ15EDG|KF301|MAINS|5\.08|3\.81|TERM)", txt) or des_u.startswith("TB"):
        return 12.5
    if re.search(r"(RV63V|CAP-SMD_BD|CAP-TH|ECAP|RADIAL|BD6\.3|BD8|BD10)", txt) or (
        des_u.startswith("C")
        and re.search(r"(47UF|100UF|220UF|470UF|1000UF)", txt)
        and not re.search(r"(C0[468]0[235]|1206|1210)", txt)
    ):
        return 10.5
    if re.search(r"(SMA[-_]?[KJ]|SMA[-_]?RF|BNC)", txt) and not re.search(r"(DO-214|SS310|SS510)", txt):
        return 9.5
    if re.search(r"(PH2\.0|JST|SH1\.0|GH1\.25)", txt):
        return 6.5
    if re.search(r"(XH2\.54|PZ254|HDR|PINHD|HEADER|CONN-TH)", txt):
        return 8.5
    if (des_u.startswith("L") and not des_u.startswith("LED")) or re.search(
        r"(SWPA|CDRH|NR\d{4}|IND-SMD|POWER[-_]?IND)", txt
    ):
        return 4.5
    if des_u.startswith("SW") or re.search(r"(TACT|SW-SMD|SW-TH|BUTTON)", txt):
        return 3.5
    if re.search(r"(TYPE[-_]?C|USB[-_]?C|MICRO[-_]?USB|\bUSB\b)", txt):
        return 3.2
    if re.search(r"(HC-?49|HC49)", txt):
        return 3.5
    if re.search(r"(TF[-_]?0|MICROSD|FPC|FFC|AFA07|U\.?FL|IPEX)", txt):
        return 2.0
    if _is_connector_designator(des, mpn, footprint, value):
        return 8.5
    if des_u.startswith("U") or re.search(r"(SOIC|LQFP|QFN|TSSOP|BGA)", txt):
        return 1.6
    return 0.8


def _nearest_board_edge(x_mm: float, y_mm: float, length_mm: float, width_mm: float) -> tuple[str, float]:
    dists = {
        "WEST": abs(x_mm),
        "EAST": abs(length_mm - x_mm),
        "SOUTH": abs(y_mm),
        "NORTH": abs(width_mm - y_mm),
    }
    return min(dists.items(), key=lambda kv: kv[1])


def _clean_outline_polygon(pts: list[list[float]]) -> list[list[float]]:
    if len(pts) > 3 and math.isclose(pts[0][0], pts[-1][0], abs_tol=1e-6) and math.isclose(
        pts[0][1], pts[-1][1], abs_tol=1e-6
    ):
        return pts[:-1]
    return pts


def _envelope_from_parsed_pcb(
    pcb: ParsedPcb,
    *,
    project_name: str | None = None,
    stackup: str | None = None,
    pcb_thickness_mm: Any = None,
) -> dict[str, Any]:
    bx1, by1, bx2, by2 = pcb.board_bbox
    if bx2 <= bx1 or by2 <= by1:
        if not pcb.board_outline:
            raise ValueError("ParsedPcb has empty board_bbox and board_outline.")
        xs = [pt[0] for pt in pcb.board_outline]
        ys = [pt[1] for pt in pcb.board_outline]
        bx1, by1, bx2, by2 = min(xs), min(ys), max(xs), max(ys)

    length_mm = round((bx2 - bx1) * MIL_TO_MM, 3)
    width_mm = round((by2 - by1) * MIL_TO_MM, 3)
    raw_outline = pcb.board_outline or [(bx1, by1), (bx2, by1), (bx2, by2), (bx1, by2)]
    outline_mm = _clean_outline_polygon(
        [[round((x - bx1) * MIL_TO_MM, 3), round((y - by1) * MIL_TO_MM, 3)] for x, y in raw_outline]
    )

    if stackup is None:
        copper_layers = {lid for lid in pcb.layers if lid in {1, 2} or 15 <= lid <= 46}
        if len(copper_layers) >= 6:
            stackup = "JLC06161H-3313"
        elif len(copper_layers) >= 4:
            stackup = "JLC04161H-7628"
        else:
            stackup = "JLC-2L-1.6MM"
    thickness = _resolve_pcb_thickness_mm(stackup=stackup, explicit=pcb_thickness_mm)

    mounting_holes_mm: list[dict[str, Any]] = []
    tall_components_mm: list[dict[str, Any]] = []
    edge_connectors_mm: list[dict[str, Any]] = []
    edge_limit_mm = max(15.0, min(length_mm, width_mm) * 0.25)

    for des, comp in sorted(pcb.components.items()):
        cx_mm = round((comp.x - bx1) * MIL_TO_MM, 3)
        cy_mm = round((comp.y - by1) * MIL_TO_MM, 3)
        cw_mm = round(max(0.0, comp.bbox[2] - comp.bbox[0]) * MIL_TO_MM, 3)
        cl_mm = round(max(0.0, comp.bbox[3] - comp.bbox[1]) * MIL_TO_MM, 3)

        if _is_mounting_hole_comp(des, comp):
            mounting_holes_mm.append(
                {
                    "ref": comp.designator or des,
                    "x_mm": cx_mm,
                    "y_mm": cy_mm,
                    "diameter_mm": _mounting_hole_diameter_mm(comp),
                    "plated": bool(comp.pads[0].plated) if comp.pads else False,
                }
            )
            continue

        est_h = _estimate_component_height_mm(des, comp.mpn, comp.footprint_name, comp.value)
        is_conn = _is_connector_designator(des, comp.mpn, comp.footprint_name, comp.value)
        if is_conn:
            edge, edge_dist = _nearest_board_edge(cx_mm, cy_mm, length_mm, width_mm)
            if edge_dist <= edge_limit_mm:
                edge_connectors_mm.append(
                    {
                        "ref": comp.designator or des,
                        "mpn": comp.mpn or comp.value,
                        "footprint": comp.footprint_name,
                        "edge": edge,
                        "x_mm": cx_mm,
                        "y_mm": cy_mm,
                        "width_mm": cw_mm,
                        "length_mm": cl_mm,
                        "height_mm": est_h,
                        "angle_deg": round(comp.angle % 360.0, 2),
                    }
                )

        if comp.add_into_bom and est_h >= TALL_COMPONENT_MIN_HEIGHT_MM:
            tall_components_mm.append(
                {
                    "ref": comp.designator or des,
                    "mpn": comp.mpn or comp.value,
                    "footprint": comp.footprint_name,
                    "x_mm": cx_mm,
                    "y_mm": cy_mm,
                    "width_mm": cw_mm,
                    "length_mm": cl_mm,
                    "height_mm": est_h,
                }
            )

    for idx, (hx1, hy1, hx2, hy2) in enumerate(pcb.footprint_holes, start=1):
        hw_mm = abs(hx2 - hx1) * MIL_TO_MM
        hh_mm = abs(hy2 - hy1) * MIL_TO_MM
        if abs(hw_mm - hh_mm) <= 0.3 and 1.5 <= min(hw_mm, hh_mm) <= 8.0:
            cx_mm = round(((hx1 + hx2) / 2.0 - bx1) * MIL_TO_MM, 3)
            cy_mm = round(((hy1 + hy2) / 2.0 - by1) * MIL_TO_MM, 3)
            if not any(math.hypot(cx_mm - h["x_mm"], cy_mm - h["y_mm"]) <= 0.5 for h in mounting_holes_mm):
                mounting_holes_mm.append(
                    {
                        "ref": f"HOLE_{idx}",
                        "x_mm": cx_mm,
                        "y_mm": cy_mm,
                        "diameter_mm": round((hw_mm + hh_mm) / 2.0, 3),
                        "plated": False,
                    }
                )

    tall_components_mm.sort(key=lambda item: (-float(item["height_mm"]), str(item["ref"])))
    proj = project_name or (pcb.title if pcb.title and pcb.title.upper() != "PCB1" else "board_ctrl")
    return {
        "project": proj,
        "pcb_thickness_mm": thickness,
        "board_mm": {"length_mm": length_mm, "width_mm": width_mm},
        "outline_mm": outline_mm,
        "mounting_holes_mm": mounting_holes_mm,
        "tall_components_mm": tall_components_mm,
        "edge_connectors_mm": edge_connectors_mm,
    }


def _coord_from_item(item: dict[str, Any], mm_key: str, mil_key: str, plain_key: str, *, default_mil: bool = False) -> float:
    if item.get(mm_key) is not None:
        return round(float(item[mm_key]), 3)
    if item.get(mil_key) is not None:
        return round(float(item[mil_key]) * MIL_TO_MM, 3)
    if item.get(plain_key) is not None:
        val = float(item[plain_key])
        return round(val * MIL_TO_MM if default_mil else val, 3)
    raise ValueError(f"Missing coordinate key {mm_key!r} / {mil_key!r} in {item!r}")


def _part_footprint_dims_mm(pinfo: dict[str, Any]) -> tuple[float, float]:
    fp_obj = pinfo.get("footprint")
    if isinstance(fp_obj, dict):
        ol = fp_obj.get("outline")
        if isinstance(ol, (list, tuple)) and len(ol) == 4:
            w = abs(float(ol[2]) - float(ol[0])) * MIL_TO_MM
            h = abs(float(ol[3]) - float(ol[1])) * MIL_TO_MM
            if w > 0 and h > 0:
                return (round(w, 3), round(h, 3))
    return (5.0, 5.0)


def _iter_placed_refs(anchors: list[Any], places: dict[str, Any]) -> list[tuple[str, float, float, float]]:
    items: list[tuple[str, float, float, float]] = []
    seen: set[str] = set()
    for a in anchors:
        if not isinstance(a, dict):
            continue
        ref = str(a.get("ref") or "").strip()
        if not ref or ref in seen or a.get("x") is None or a.get("y") is None:
            continue
        seen.add(ref)
        items.append((ref, float(a["x"]), float(a["y"]), float(a.get("angle", 0.0))))
    for ref, xy in sorted(places.items()):
        if ref in seen or not isinstance(xy, (list, tuple)) or len(xy) < 2:
            continue
        seen.add(ref)
        ang = float(xy[2]) if len(xy) >= 3 else 0.0
        items.append((ref, float(xy[0]), float(xy[1]), ang))
    return items


def _envelope_from_dict(
    data: dict[str, Any],
    *,
    project_name: str | None = None,
    stackup: str | None = None,
    default_project: str = "board_ctrl",
) -> dict[str, Any]:
    hw_spec = data.get("hardware_spec") if isinstance(data.get("hardware_spec"), dict) else {}
    pcb_c = data.get("pcb_constraints") if isinstance(data.get("pcb_constraints"), dict) else {}
    board_obj = data.get("board") if isinstance(data.get("board"), dict) else {}
    pcb_obj = data.get("pcb") if isinstance(data.get("pcb"), dict) else {}

    proj = (
        project_name
        or data.get("project")
        or data.get("board_name")
        or data.get("name")
        or data.get("title")
        or hw_spec.get("project")
        or pcb_c.get("project")
        or default_project
    )
    eff_stackup = (
        stackup
        or data.get("stackup")
        or board_obj.get("stackup")
        or pcb_c.get("recommended_stackup")
    )
    explicit_thick = (
        data.get("pcb_thickness_mm")
        if data.get("pcb_thickness_mm") is not None
        else data.get("thickness_mm")
        if data.get("thickness_mm") is not None
        else board_obj.get("thickness_mm")
        if board_obj.get("thickness_mm") is not None
        else pcb_obj.get("thickness_mm")
    )
    thickness = _resolve_pcb_thickness_mm(stackup=eff_stackup, explicit=explicit_thick)

    outline_mm: list[list[float]] = []
    length_mm: float | None = None
    width_mm: float | None = None
    ox_mm, oy_mm = 0.0, 0.0
    ox_mil, oy_mil = 0.0, 0.0

    raw_outline_mm = data.get("outline_mm")
    if isinstance(raw_outline_mm, list) and len(raw_outline_mm) >= 3:
        pts_mm: list[list[float]] = []
        for pt in raw_outline_mm:
            if isinstance(pt, dict):
                pts_mm.append([float(pt["x_mm"]), float(pt["y_mm"])])
            else:
                pts_mm.append([float(pt[0]), float(pt[1])])
        xs = [p[0] for p in pts_mm]
        ys = [p[1] for p in pts_mm]
        min_x, max_x = min(xs), max(xs)
        min_y, max_y = min(ys), max(ys)
        ox_mm, oy_mm = min_x, min_y
        outline_mm = _clean_outline_polygon(
            [[round(p[0] - ox_mm, 3), round(p[1] - oy_mm, 3)] for p in pts_mm]
        )
        length_mm = round(max_x - min_x, 3)
        width_mm = round(max_y - min_y, 3)

    board_mm_val = data.get("board_mm")
    if isinstance(board_mm_val, dict):
        if board_mm_val.get("length_mm") is not None and board_mm_val.get("width_mm") is not None:
            length_mm = round(float(board_mm_val["length_mm"]), 3)
            width_mm = round(float(board_mm_val["width_mm"]), 3)
        elif board_mm_val.get("width_mm") is not None and board_mm_val.get("height_mm") is not None:
            length_mm = round(float(board_mm_val["width_mm"]), 3)
            width_mm = round(float(board_mm_val["height_mm"]), 3)
    elif isinstance(board_mm_val, (list, tuple)) and len(board_mm_val) == 2:
        length_mm = round(float(board_mm_val[0]), 3)
        width_mm = round(float(board_mm_val[1]), 3)

    if length_mm is None or width_mm is None:
        if board_obj.get("length_mm") is not None and board_obj.get("width_mm") is not None:
            length_mm = round(float(board_obj["length_mm"]), 3)
            width_mm = round(float(board_obj["width_mm"]), 3)
        elif board_obj.get("width_mm") is not None and board_obj.get("height_mm") is not None:
            length_mm = round(float(board_obj["width_mm"]), 3)
            width_mm = round(float(board_obj["height_mm"]), 3)
        elif board_obj.get("width_mil") is not None and board_obj.get("height_mil") is not None:
            length_mm = round(float(board_obj["width_mil"]) * MIL_TO_MM, 3)
            width_mm = round(float(board_obj["height_mil"]) * MIL_TO_MM, 3)
        elif board_obj.get("width") is not None and board_obj.get("height") is not None:
            length_mm = round(float(board_obj["width"]) * MIL_TO_MM, 3)
            width_mm = round(float(board_obj["height"]) * MIL_TO_MM, 3)
        elif isinstance(data.get("board_bbox_mil") or data.get("board_bbox"), (list, tuple)):
            bx1, by1, bx2, by2 = (float(v) for v in (data.get("board_bbox_mil") or data.get("board_bbox")))
            ox_mil, oy_mil = bx1, by1
            length_mm = round((bx2 - bx1) * MIL_TO_MM, 3)
            width_mm = round((by2 - by1) * MIL_TO_MM, 3)
        elif isinstance(data.get("board_outline"), list) and len(data["board_outline"]) >= 3:
            pts_mil = [(float(p[0]), float(p[1])) for p in data["board_outline"]]
            bx1 = min(p[0] for p in pts_mil)
            by1 = min(p[1] for p in pts_mil)
            bx2 = max(p[0] for p in pts_mil)
            by2 = max(p[1] for p in pts_mil)
            ox_mil, oy_mil = bx1, by1
            length_mm = round((bx2 - bx1) * MIL_TO_MM, 3)
            width_mm = round((by2 - by1) * MIL_TO_MM, 3)
            outline_mm = _clean_outline_polygon(
                [[round((x - bx1) * MIL_TO_MM, 3), round((y - by1) * MIL_TO_MM, 3)] for x, y in pts_mil]
            )

    anchors = data.get("anchors") if isinstance(data.get("anchors"), list) else []
    places = pcb_obj.get("place") if isinstance(pcb_obj.get("place"), dict) else {}
    placed_refs = _iter_placed_refs(anchors, places)

    if length_mm is None or width_mm is None:
        if not placed_refs:
            raise ValueError(
                "Cannot determine board geometry: supply board_mm, board, outline_mm, board_bbox, or anchors."
            )
        length_mm = round((max(x for _, x, _, _ in placed_refs) + 250.0) * MIL_TO_MM, 3)
        width_mm = round((max(y for _, _, y, _ in placed_refs) + 250.0) * MIL_TO_MM, 3)

    if length_mm <= 0 or width_mm <= 0:
        raise ValueError(f"Board dimensions must be positive, got length_mm={length_mm}, width_mm={width_mm}")

    if not outline_mm:
        outline_mm = [[0.0, 0.0], [length_mm, 0.0], [length_mm, width_mm], [0.0, width_mm]]

    # 1. Mounting holes
    mounting_holes_mm: list[dict[str, Any]] = []
    raw_holes = data.get("mounting_holes_mm") if data.get("mounting_holes_mm") is not None else data.get("mounting_holes")
    if isinstance(raw_holes, list):
        default_mil = data.get("mounting_holes_mm") is None
        for idx, h in enumerate(raw_holes, start=1):
            if not isinstance(h, dict):
                continue
            has_mm = h.get("x_mm") is not None or h.get("y_mm") is not None
            use_mil = default_mil and not has_mm and h.get("unit", "mm") == "mil"
            xmm = _coord_from_item(h, "x_mm", "x_mil", "x", default_mil=use_mil)
            ymm = _coord_from_item(h, "y_mm", "y_mil", "y", default_mil=use_mil)
            if h.get("diameter_mm") is not None:
                dmm = round(float(h["diameter_mm"]), 3)
            elif h.get("hole_d_mm") is not None:
                dmm = round(float(h["hole_d_mm"]), 3)
            elif h.get("diameter_mil") is not None:
                dmm = round(float(h["diameter_mil"]) * MIL_TO_MM, 3)
            elif h.get("diameter") is not None:
                dmm = round(float(h["diameter"]) * (MIL_TO_MM if use_mil else 1.0), 3)
            else:
                dmm = 3.2
            mounting_holes_mm.append(
                {
                    "ref": str(h.get("ref") or h.get("designator") or f"MH{idx}"),
                    "x_mm": round(xmm - ox_mm, 3) if ox_mm else xmm,
                    "y_mm": round(ymm - oy_mm, 3) if oy_mm else ymm,
                    "diameter_mm": dmm,
                    "plated": bool(h.get("plated", False)),
                }
            )
    else:
        for ref, xm, ym, _ang in placed_refs:
            if _MOUNTING_HOLE_REF_RE.match(ref):
                mounting_holes_mm.append(
                    {
                        "ref": ref,
                        "x_mm": round((xm - ox_mil) * MIL_TO_MM, 3),
                        "y_mm": round((ym - oy_mil) * MIL_TO_MM, 3),
                        "diameter_mm": 3.2,
                        "plated": False,
                    }
                )

    parts_by_id: dict[str, dict[str, Any]] = {}
    for p in data.get("parts") or []:
        if isinstance(p, dict) and p.get("id"):
            parts_by_id[str(p["id"])] = p

    # 2. Edge connectors
    edge_connectors_mm: list[dict[str, Any]] = []
    raw_conns = data.get("edge_connectors_mm") if data.get("edge_connectors_mm") is not None else data.get("edge_connectors")
    if isinstance(raw_conns, list):
        for c in raw_conns:
            if not isinstance(c, dict):
                continue
            xmm = round(_coord_from_item(c, "x_mm", "x_mil", "x") - ox_mm, 3)
            ymm = round(_coord_from_item(c, "y_mm", "y_mil", "y") - oy_mm, 3)
            edge = str(c.get("edge") or "").strip().upper()
            if edge not in {"NORTH", "SOUTH", "EAST", "WEST"}:
                edge, _ = _nearest_board_edge(xmm, ymm, length_mm, width_mm)
            ref = str(c.get("ref") or c.get("designator") or "J1")
            mpn = str(c.get("mpn") or "")
            fp = str(c.get("footprint") or "")
            edge_connectors_mm.append(
                {
                    "ref": ref,
                    "mpn": mpn,
                    "footprint": fp,
                    "edge": edge,
                    "x_mm": xmm,
                    "y_mm": ymm,
                    "width_mm": round(float(c.get("width_mm", 5.0)), 3),
                    "length_mm": round(float(c.get("length_mm", 5.0)), 3),
                    "height_mm": _estimate_component_height_mm(ref, mpn, fp, "", c.get("height_mm")),
                    "angle_deg": round(float(c.get("angle_deg", c.get("angle", 0.0))) % 360.0, 2),
                }
            )
    else:
        edge_limit_mm = max(15.0, min(length_mm, width_mm) * 0.25)
        anchor_refs = {str(a.get("ref") or "") for a in anchors if isinstance(a, dict)}
        for ref, xm, ym, ang in placed_refs:
            pinfo = parts_by_id.get(ref, {})
            mpn = str(pinfo.get("mpn") or pinfo.get("value") or "")
            fp_raw = pinfo.get("footprint")
            fp = str(fp_raw if isinstance(fp_raw, str) else (fp_raw or {}).get("name") or "")
            if _is_connector_designator(ref, mpn, fp):
                xmm = round((xm - ox_mil) * MIL_TO_MM, 3)
                ymm = round((ym - oy_mil) * MIL_TO_MM, 3)
                edge, dist_mm = _nearest_board_edge(xmm, ymm, length_mm, width_mm)
                if ref in anchor_refs or dist_mm <= edge_limit_mm:
                    w_mm, l_mm = _part_footprint_dims_mm(pinfo)
                    edge_connectors_mm.append(
                        {
                            "ref": ref,
                            "mpn": mpn,
                            "footprint": fp,
                            "edge": edge,
                            "x_mm": xmm,
                            "y_mm": ymm,
                            "width_mm": w_mm,
                            "length_mm": l_mm,
                            "height_mm": _estimate_component_height_mm(ref, mpn, fp, str(pinfo.get("value") or "")),
                            "angle_deg": round(ang % 360.0, 2),
                        }
                    )

    # 3. Tall components
    tall_components_mm: list[dict[str, Any]] = []
    raw_tall = data.get("tall_components_mm") if data.get("tall_components_mm") is not None else data.get("tall_components")
    if isinstance(raw_tall, list):
        for tc in raw_tall:
            if not isinstance(tc, dict):
                continue
            ref = str(tc.get("ref") or tc.get("designator") or "COMP")
            mpn = str(tc.get("mpn") or "")
            fp = str(tc.get("footprint") or "")
            xmm = round(_coord_from_item(tc, "x_mm", "x_mil", "x") - ox_mm, 3)
            ymm = round(_coord_from_item(tc, "y_mm", "y_mil", "y") - oy_mm, 3)
            tall_components_mm.append(
                {
                    "ref": ref,
                    "mpn": mpn,
                    "footprint": fp,
                    "x_mm": xmm,
                    "y_mm": ymm,
                    "width_mm": round(float(tc.get("width_mm", 5.0)), 3),
                    "length_mm": round(float(tc.get("length_mm", 5.0)), 3),
                    "height_mm": _estimate_component_height_mm(
                        ref, mpn, fp, str(tc.get("value") or ""), tc.get("height_mm", tc.get("height"))
                    ),
                }
            )
    else:
        for ref, xm, ym, _ang in placed_refs:
            if _MOUNTING_HOLE_REF_RE.match(ref):
                continue
            pinfo = parts_by_id.get(ref, {})
            mpn = str(pinfo.get("mpn") or pinfo.get("value") or "")
            fp_raw = pinfo.get("footprint")
            fp = str(fp_raw if isinstance(fp_raw, str) else (fp_raw or {}).get("name") or "")
            est_h = _estimate_component_height_mm(ref, mpn, fp, str(pinfo.get("value") or ""))
            if est_h >= TALL_COMPONENT_MIN_HEIGHT_MM:
                w_mm, l_mm = _part_footprint_dims_mm(pinfo)
                tall_components_mm.append(
                    {
                        "ref": ref,
                        "mpn": mpn,
                        "footprint": fp,
                        "x_mm": round((xm - ox_mil) * MIL_TO_MM, 3),
                        "y_mm": round((ym - oy_mil) * MIL_TO_MM, 3),
                        "width_mm": w_mm,
                        "length_mm": l_mm,
                        "height_mm": est_h,
                    }
                )

    tall_components_mm.sort(key=lambda item: (-float(item["height_mm"]), str(item["ref"])))
    return {
        "project": str(proj),
        "pcb_thickness_mm": thickness,
        "board_mm": {"length_mm": length_mm, "width_mm": width_mm},
        "outline_mm": outline_mm,
        "mounting_holes_mm": mounting_holes_mm,
        "tall_components_mm": tall_components_mm,
        "edge_connectors_mm": edge_connectors_mm,
    }


def export_mechanical_envelope(
    board_plan_or_spec: Any,
    *,
    stackup: str | None = None,
    project_name: str | None = None,
) -> dict[str, Any]:
    """Export a clean mechanical envelope JSON dict consumable by `agent-solidworks-flow`'s `eda_bridge.py`."""
    if isinstance(board_plan_or_spec, (str, Path)):
        p = Path(board_plan_or_spec)
        if not p.exists():
            raise FileNotFoundError(f"Mechanical envelope source not found: {p}")
        if p.is_dir() or p.suffix.lower() in {".epro2", ".eprj3"}:
            pcb = parse_pcb_from_docs(load_project_docs(p))
            eff_stackup = stackup
            eff_proj = project_name
            eff_thick = None
            if p.is_dir():
                eprj_files = sorted(p.glob("*.eprj3"))
                if eff_proj is None and eprj_files:
                    eff_proj = eprj_files[0].stem
                for cand in ("board_plan.json", "board-plan.json", "agent_sch_spec.json", "design.json"):
                    cp = p / cand
                    if cp.is_file():
                        try:
                            meta = json.loads(cp.read_text(encoding="utf-8-sig"))
                        except (OSError, ValueError):
                            meta = {}
                        if isinstance(meta, dict):
                            eff_stackup = eff_stackup or meta.get("stackup") or (meta.get("board") or {}).get("stackup")
                            eff_proj = eff_proj or meta.get("project") or meta.get("board_name") or meta.get("name")
                            eff_thick = eff_thick or meta.get("pcb_thickness_mm") or meta.get("thickness_mm")
            return _envelope_from_parsed_pcb(
                pcb,
                project_name=eff_proj or (p.stem if p.is_file() else p.name),
                stackup=eff_stackup,
                pcb_thickness_mm=eff_thick,
            )
        if p.suffix.lower() == ".json":
            loaded = json.loads(p.read_text(encoding="utf-8-sig"))
            if not isinstance(loaded, dict):
                raise ValueError(f"Expected JSON object in {p}")
            return _envelope_from_dict(
                loaded,
                project_name=project_name,
                stackup=stackup,
                default_project=p.stem,
            )
        raise ValueError(f"Unsupported file type for mechanical envelope: {p}")

    if isinstance(board_plan_or_spec, ParsedPcb):
        return _envelope_from_parsed_pcb(board_plan_or_spec, project_name=project_name, stackup=stackup)

    if isinstance(board_plan_or_spec, BoardPlan):
        plan_dict: dict[str, Any] = {
            "stackup": stackup or board_plan_or_spec.stackup,
            "anchors": [
                {"ref": a.ref, "x": a.x, "y": a.y, "angle": a.angle}
                for a in board_plan_or_spec.anchors
            ],
        }
        return _envelope_from_dict(plan_dict, project_name=project_name)

    if isinstance(board_plan_or_spec, dict):
        return _envelope_from_dict(board_plan_or_spec, project_name=project_name, stackup=stackup)

    raise TypeError(
        "export_mechanical_envelope expects a Path/str (.eprj3/.epro2/.json), ParsedPcb, BoardPlan, or dict."
    )
