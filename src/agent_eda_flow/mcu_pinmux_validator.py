"""Deterministic MCU Resource, Package-Pin & Datasheet PinMux/AF Legality Validator (`v1.1.0`).

Acts as the authoritative hardware guardrail for AI Agents designing or patching schematics:
  - Instead of guessing pins via brittle offline regexes, `agent-eda-flow` lets the AI Agent choose
    the MCU and author the schematic, then validates every MCU pin assignment against vendor datasheet
    ground truth (`STM32F103`, `STM32F407`, `STM32H750`, `ESP32-S3-WROOM-1/1U`):
      1. `G7_MCU_MISSING_PERIPHERAL`: Rejects connecting Ethernet RMII (`LAN8720A` / `ETH_*`) to an MCU
         without an Ethernet MAC (e.g. `STM32F103` or `ESP32-S3`), or Quad-SPI XIP (`QSPI_*`) to an MCU
         without `QUADSPI`, returning concrete upgrade recommendations (`STM32H750VBT6 C404010`);
      2. `G7_NONEXISTENT_PACKAGE_PIN`: Rejects pins outside the physical package (e.g. `PC0..PC12` or
         pin `>48` on `LQFP-48`);
      3. `G7_ILLEGAL_PINMUX_AF`: Validates dedicated peripheral signals (`USB_DM/DP`, `ETH_RMII_*`,
         `QSPI_*`, `CAN/FDCAN`, `SPI1..3`, `I2C1..3`, `USART/UART`, `ADC`) and `ESP32-S3-N8R8` Octal-PSRAM
         reserved pins (`IO35..37`), returning `legal_candidates` so the Agent can self-heal in one patch;
      4. `G7_RESTRICTED_PIN_MISUSE` & `G7_VCAP_MISWIRED`: Protects `PC14/PC15` (32kHz LSE), `OSC_IN/OUT`,
         `SWDIO/SWCLK`, `BOOT0`, and enforces `VCAP` core-LDO capacitor wiring (`never NC, never 3.3V`);
      5. `G7_SHARED_CHANNEL_CONTROL_NET`: Catches multiple independent relay / high-side solenoid channels
         accidentally shorted to the same single MCU control net.
"""

from __future__ import annotations

import re
from typing import Any

from .eda_client_bridge import find_verified_device_pinout
from .power_graph import evaluate_device_power_rules, parts_and_pins_from_enet

UNCOVERED_MCU_RE = re.compile(
    r"(?:STM32|ESP32|ESP8266|RP2040|RP2350|NRF5[234]|GD32|CH32|ATMEGA|ATXMEGA|SAMD\d|"
    r"IMXRT|IMX8|I\.MX8|RK3[35]|RV11\d\d|K230|ZYNQ|XC7[AZKS]|LPC[15]\d|MSP430|AT32|"
    r"MM32|HC32|TMS320|CC26\d|CC13\d|EFR32|EFM32|PIC(?:16|18|24|32))",
    re.IGNORECASE,
)

RK3588_CORE_POWER_DOMAINS: tuple[str, ...] = (
    "VDD_CPU_BIG0",
    "VDD_CPU_BIG1",
    "VDD_GPU",
    "VDD_NPU",
    "VDD_LOG",
    "VDD_DDR",
)
RK3588_HIGH_VOLTAGE_RAIL_RE = re.compile(
    r"(?:^|_|VCC|VDD|VPP|VIN)(?:3V3|3\.3V|5V|5\.0V|12V|24V)(?:$|_)|(?:^|_)(?:VBUS|VPP24V)(?:$|_)",
    re.IGNORECASE,
)

STM_GPIO_RE = re.compile(r"(?:^|[^A-Z0-9])P([A-I])(\d{1,2})(?:$|[^0-9])", re.IGNORECASE)
ESP_IO_RE = re.compile(r"(?:^|[^A-Z0-9])(?:GPIO|IO)(\d{1,2})(?:$|[^0-9])", re.IGNORECASE)

POWER_AND_GND_NETS = {
    "GND",
    "AGND",
    "PGND",
    "DGND",
    "VSSA",
    "VDD3V3",
    "VCC3V3",
    "VDD3V3_ETH",
    "VDDA",
    "VDDA_3V3",
    "VCC5V",
    "VDD5V",
    "VBUS",
    "VDD24V",
    "VPP24V",
    "VCC3V8",
    "VBAT",
}

# Legal GPIO ports/pins on LQFP-48 STM32F103C8/CB
STM32F103_LQFP48_GPIOS: set[str] = (
    {f"PA{i}" for i in range(16)}
    | {f"PB{i}" for i in range(16)}
    | {"PC13", "PC14", "PC15", "PD0", "PD1"}
)

# Legal GPIO ports/pins on LQFP-100 STM32F407VE / STM32H750VB / STM32H743VI
STM32_LQFP100_GPIOS: set[str] = (
    {f"PA{i}" for i in range(16)}
    | {f"PB{i}" for i in range(16)}
    | {f"PC{i}" for i in range(16)}
    | {f"PD{i}" for i in range(16)}
    | {f"PE{i}" for i in range(16)}
    | {"PH0", "PH1"}
)

# Legal GPIO ports/pins on LQFP-144 STM32F407ZE / STM32H743ZI (114 GPIOs per ST STM32H743ZITx.xml)
STM32_LQFP144_GPIOS: set[str] = (
    STM32_LQFP100_GPIOS
    | {f"PF{i}" for i in range(16)}
    | {f"PG{i}" for i in range(16)}
)

# Legal GPIO ports/pins on LQFP-176 STM32H743II / STM32H743IG (140 GPIOs per ST STM32H743IITx.xml)
STM32_LQFP176_GPIOS: set[str] = (
    STM32_LQFP144_GPIOS
    | {f"PH{i}" for i in range(16)}
    | {f"PI{i}" for i in range(12)}
)

STM32_ADC_LEGAL_GPIOS: set[str] = {
    "PA0", "PA1", "PA2", "PA3", "PA4", "PA5", "PA6", "PA7",
    "PB0", "PB1",
    "PC0", "PC1", "PC2", "PC3", "PC4", "PC5",
    "PF3", "PF4", "PF5", "PF6", "PF7", "PF8", "PF9", "PF10",
}

STM32_ETH_RMII_TABLE: dict[str, set[str]] = {
    "REF_CLK": {"PA1"},
    "MDIO": {"PA2"},
    "MDC": {"PC1"},
    "CRS_DV": {"PA7"},
    "RXD0": {"PC4"},
    "RXD1": {"PC5"},
    "TX_EN": {"PB11", "PG11"},
    "TXD0": {"PB12", "PG13"},
    "TXD1": {"PB13", "PG14"},
}

STM32H7_QSPI_TABLE: dict[str, set[str]] = {
    "CLK": {"PB2", "PF10"},
    "NCS": {"PB6", "PB10", "PC11", "PG6"},
    "IO0": {"PD11", "PC9", "PF8"},
    "IO1": {"PD12", "PC10", "PF9"},
    "IO2": {"PE2", "PF7"},
    "IO3": {"PD13", "PA1", "PF6"},
}

# Verified against ST official STM32H743ZITx.xml (SHA prefix 7e1473ff)
STM32H7_SAI1_TABLE: dict[str, set[str]] = {
    "MCLK_A": {"PE2", "PG7"},
    "FS_A": {"PE4"},
    "SCK_A": {"PE5"},
    "SD_A": {"PE6", "PC1", "PB2", "PD6"},
    "SD_B": {"PE3", "PF6"},
    "MCLK_B": {"PF7"},
    "SCK_B": {"PF8"},
    "FS_B": {"PF9"},
}

STM32H7_SDMMC1_TABLE: dict[str, set[str]] = {
    "CK": {"PC12"},
    "CMD": {"PD2"},
    "D0": {"PC8"},
    "D1": {"PC9"},
    "D2": {"PC10"},
    "D3": {"PC11"},
}

STM32H7_FMC_SDRAM_TABLE: dict[str, set[str]] = {
    "SDCLK": {"PG8"},
    "SDNRAS": {"PF11"},
    "SDNCAS": {"PG15"},
    "SDNWE": {"PC0", "PA7", "PH5"},
    "SDNE0": {"PC4", "PC2", "PH3"},
    "SDCKE0": {"PC5", "PC3", "PH2"},
    "SDNE1": {"PB6", "PH6"},
    "SDCKE1": {"PB5", "PH7"},
    "BA0": {"PG4"},
    "BA1": {"PG5"},
    "NBL0": {"PE0"},
    "NBL1": {"PE1"},
    "NBL2": {"PI4"},
    "NBL3": {"PI5"},
}

STM32_UART_TX_PINS = {"PA0", "PA2", "PA9", "PB6", "PB10", "PC6", "PC10", "PC12", "PD5", "PD8", "PE1", "PE8", "PF7", "PG14"}
STM32_UART_RX_PINS = {"PA1", "PA3", "PA10", "PB7", "PB11", "PC7", "PC11", "PD2", "PD6", "PD9", "PE0", "PE7", "PF6", "PG9"}

STM32_AF_ROLE_TABLE: dict[str, set[str]] = {
    "USB_DM": {"PA11", "PB14"},
    "USB_DP": {"PA12", "PB15"},
    "CAN1_RX": {"PA11", "PB8", "PD0"},
    "CAN1_TX": {"PA12", "PB9", "PD1"},
    "CAN2_RX": {"PB5", "PB12"},
    "CAN2_TX": {"PB6", "PB13"},
    "SPI1_SCK": {"PA5", "PB3"},
    "SPI1_MISO": {"PA6", "PB4"},
    "SPI1_MOSI": {"PA7", "PB5"},
    "SPI2_SCK": {"PB10", "PB13", "PD3", "PI1"},
    "SPI2_MISO": {"PB14", "PC2", "PI2"},
    "SPI2_MOSI": {"PB15", "PC1", "PC3", "PI3"},
    "SPI3_SCK": {"PB3", "PC10"},
    "SPI3_MISO": {"PB4", "PC11"},
    "SPI3_MOSI": {"PB5", "PC12", "PD6"},
    "I2C1_SCL": {"PB6", "PB8"},
    "I2C1_SDA": {"PB7", "PB9"},
    "I2C2_SCL": {"PB10", "PF1", "PH4"},
    "I2C2_SDA": {"PB11", "PF0", "PH5"},
    "I2C3_SCL": {"PA8", "PH7"},
    "I2C3_SDA": {"PC9", "PH8"},
    "USART1_TX": {"PA9", "PB6"},
    "USART1_RX": {"PA10", "PB7"},
    "USART2_TX": {"PA2", "PD5"},
    "USART2_RX": {"PA3", "PD6"},
    "USART3_TX": {"PB10", "PC10", "PD8"},
    "USART3_RX": {"PB11", "PC11", "PD9"},
}


def _detect_mcu_profile(mpn: str, footprint: str) -> dict[str, Any] | None:
    u = (mpn or "").upper()
    fp = (footprint or "").upper()
    if "STM32F103" in u:
        is_48 = "48" in fp or any(s in u for s in ("C8", "CB", "C6"))
        return {
            "family": "STM32F103",
            "max_pins": 48 if is_48 else (64 if "R" in u else 100),
            "legal_gpios": STM32F103_LQFP48_GPIOS if is_48 else None,
            "has_eth": False,
            "has_qspi": False,
            "has_usb": True,
            "usb_dm": {"PA11"},
            "usb_dp": {"PA12"},
            "vcap_pins": set(),
        }
    if "STM32F407" in u or "STM32F405" in u:
        has_eth = "407" in u
        is_100 = "100" in fp or "V" in u[8:10]
        return {
            "family": "STM32F407",
            "max_pins": 100 if is_100 else 144,
            "legal_gpios": STM32_LQFP100_GPIOS if is_100 else None,
            "has_eth": has_eth,
            "has_qspi": False,
            "has_usb": True,
            "usb_dm": {"PA11", "PB14"},
            "usb_dp": {"PA12", "PB15"},
            "vcap_pins": {"49", "73"} if is_100 else {"71", "106"},
        }
    if "STM32H750" in u or "STM32H743" in u:
        is_100 = "100" in fp or "VB" in u or "VI" in u or "VG" in u
        is_176 = "176" in fp or "II" in u or "IG" in u or "IB" in u
        is_h743 = "STM32H743" in u
        return {
            "family": "STM32H743" if is_h743 else "STM32H750",
            "max_pins": 100 if is_100 else (176 if is_176 else 144),
            "legal_gpios": (
                STM32_LQFP100_GPIOS
                if is_100
                else (STM32_LQFP176_GPIOS if is_176 else STM32_LQFP144_GPIOS)
            ),
            "has_eth": True,
            "has_qspi": True,
            "has_sai": True,
            "has_sdmmc": True,
            "has_fmc": True,
            "has_usb": True,
            "usb_dm": {"PA11", "PB14"},
            "usb_dp": {"PA12", "PB15"},
            # Verified against ST official STM32H743VITx/H750VBTx.xml (48/73),
            # STM32H743ZITx.xml (71/106), and STM32H743IITx.xml / C89597 (81/125)
            "vcap_pins": {"48", "73"} if is_100 else ({"81", "125"} if is_176 else {"71", "106"}),
        }
    if "RK3588" in u:
        is_rk3588s = "RK3588S" in u or "766" in fp
        return {
            "family": "RK3588S" if is_rk3588s else "RK3588",
            "max_pins": 766 if is_rk3588s else 1088,
            "is_soc_flexible_iomux": True,
            "legal_gpios": None,
            "has_eth": True,
            "has_qspi": True,
            "has_sdmmc": True,
            "has_usb": True,
            "usb_dm": set(),
            "usb_dp": set(),
            "vcap_pins": set(),
            "power_domains": RK3588_CORE_POWER_DOMAINS,
            "clocks": ("OSC_24M", "32K"),
            "boot_signals": ("NPOR", "SARADC_VIN0", "FSPI"),
        }
    if "ESP32-S31" in u:
        is_module = any(tok in u or tok in fp for tok in ("WROOM", "WROVER", "MINI", "WIRELM", "MODULE"))
        is_qfn80 = ("80" in fp) or ("QFN80" in u) or ("QFN-80" in u) or (not is_module)
        return {
            "family": "ESP32-S31",
            "max_pins": 81 if is_qfn80 else 65,
            "is_module": is_module,
            "legal_gpios": None,
            "has_eth": False,
            "has_qspi": True,
            "has_usb": True,
            "usb_dm": {"DM", "USB_DM", "IO31", "GPIO31"},
            "usb_dp": {"DP", "USB_DP", "IO32", "GPIO32"},
            "vcap_pins": set(),
        }
    if re.search(r"ESP32-S3(?![0-9])", u):
        has_octal_psram = "R8" in u or "R16" in u
        is_module = any(tok in u or tok in fp for tok in ("WROOM", "WROVER", "MINI", "WIRELM", "MODULE"))
        is_qfn56 = ("QFN" in fp and "56" in fp) or ("QFN56" in u) or (not is_module)
        max_pins = 41 if is_module else (57 if is_qfn56 else 57)
        return {
            "family": "ESP32-S3",
            "max_pins": max_pins,
            "is_module": is_module,
            "legal_gpios": None,
            "has_eth": False,
            "has_qspi": False,
            "has_usb": True,
            "has_octal_psram": has_octal_psram,
            "psram_reserved_ios": {"IO35", "IO36", "IO37", "GPIO35", "GPIO36", "GPIO37"} if has_octal_psram else set(),
            "usb_dm": {"IO19", "GPIO19"},
            "usb_dp": {"IO20", "GPIO20"},
            "vcap_pins": set(),
        }
    if "ESP32-P4" in u:
        return {
            "family": "ESP32-P4",
            "max_pins": 105,
            "is_module": False,
            "legal_gpios": None,
            "has_eth": True,
            "has_qspi": True,
            "has_usb": True,
            "usb_dm": {"DM", "USB_DM", "USB_OTG_DM", "IO24", "GPIO24", "IO26", "GPIO26"},
            "usb_dp": {"DP", "USB_DP", "USB_OTG_DP", "IO25", "GPIO25", "IO27", "GPIO27"},
            "vcap_pins": set(),
        }
    if "ESP32-C6" in u:
        is_module = any(tok in u or tok in fp for tok in ("WROOM", "MINI", "MODULE"))
        is_qfn40 = ("40" in fp) or ("QFN40" in u) or ("QFN-40" in u)
        return {
            "family": "ESP32-C6",
            "max_pins": 41 if is_qfn40 else 33,
            "is_module": is_module,
            "legal_gpios": None,
            "has_eth": False,
            "has_qspi": False,
            "has_usb": True,
            "usb_dm": {"IO12", "GPIO12", "DM", "USB_DM"},
            "usb_dp": {"IO13", "GPIO13", "DP", "USB_DP"},
            "vcap_pins": set(),
        }
    return None


def _extract_gpio_token(pin_name: str) -> str:
    s = (pin_name or "").strip().upper()
    if s in {"TXD0"}:
        return "IO43"
    if s in {"RXD0"}:
        return "IO44"
    m_stm = STM_GPIO_RE.search(s)
    if m_stm:
        return f"P{m_stm.group(1).upper()}{int(m_stm.group(2))}"
    m_esp = ESP_IO_RE.search(s)
    if m_esp:
        return f"IO{int(m_esp.group(1))}"
    return s.split("-")[0].split("/")[0].strip()


def _infer_required_af_role(net_name: str) -> tuple[str | None, str | None]:
    """Infer `(category, specific_role)` from an Agent-authored schematic net name."""
    raw_u = (net_name or "").strip().upper()
    if not raw_u or raw_u == "NC":
        return (None, None)
    # Strip internal block-instance prefix `_<block_slug>_<idx>_` so block names like `..._qspi_0_SWCLK` don't pollute signal tokens
    u = re.sub(r"^_[A-Z0-9_]+?_\d+_", "", raw_u)
    if any(u == k or u.endswith(f"_{k}") for k in ("SWDIO", "SWCLK", "JTMS", "JTCK", "HSE_IN", "HSE_OUT", "NRST", "BOOT0", "VDDA")) or u.startswith("VCAP"):
        return (None, None)

    # Ethernet RMII
    if "ETH_" in u or "RMII_" in u:
        for role_k in ("REF_CLK", "CRS_DV", "RXD0", "RXD1", "TX_EN", "TXD0", "TXD1", "MDIO", "MDC"):
            if role_k in u:
                return ("ETH_RMII", role_k)
        if u.endswith("NRST") or u.endswith("RST") or "INT" in u:
            return ("GPIO", None)

    # Quad-SPI (accept both QSPI_* and QUADSPI_*)
    if "QSPI_" in u or "QUADSPI_" in u:
        if "CLK" in u or "SCK" in u:
            return ("QSPI", "CLK")
        if "NCS" in u or "CS" in u:
            return ("QSPI", "NCS")
        for io_i in ("IO0", "IO1", "IO2", "IO3"):
            if io_i in u:
                return ("QSPI", io_i)

    # STM32H7 SAI1 (Audio TDM / I2S Master Clock & Serial Data)
    if "SAI1_" in u:
        for role_k in ("MCLK_A", "MCLK_B", "FS_A", "FS_B", "SCK_A", "SCK_B", "SD_A", "SD_B"):
            if role_k in u:
                return ("SAI1", role_k)
        if "MCLK" in u:
            return ("SAI1", "MCLK_A")
        if "_FS" in u or u.endswith("FS"):
            return ("SAI1", "FS_A")
        if "SCK" in u or "BCLK" in u:
            return ("SAI1", "SCK_A")
        if "_SD" in u:
            return ("SAI1", "SD_A")

    # STM32H7 SDMMC1 (4-bit SDIO / microSD)
    if "SDMMC1_" in u:
        for role_k in ("CMD", "CK", "D0", "D1", "D2", "D3"):
            if re.search(rf"(^|_){role_k}($|_)", u):
                return ("SDMMC1", role_k)

    # STM32H7 FMC SDRAM control pins
    if "FMC_" in u:
        for role_k in ("SDCLK", "SDNRAS", "SDNCAS", "SDNWE", "SDNE0", "SDCKE0", "SDNE1", "SDCKE1", "BA0", "BA1", "NBL0", "NBL1", "NBL2", "NBL3"):
            if re.search(rf"(^|_){role_k}($|_)", u):
                return ("FMC_SDRAM", role_k)

    # Native USB D+/D-
    if re.search(r"(^|_)USB_(?:OTG_[FH]S_)?(DM|DN|D-)($|_)", u):
        return ("USB", "USB_DM")
    if re.search(r"(^|_)USB_(?:OTG_[FH]S_)?(DP|D\+)($|_)", u):
        return ("USB", "USB_DP")

    # CAN / FDCAN
    if re.search(r"(^|_)(FD)?CAN2_RX($|_)", u):
        return ("AF", "CAN2_RX")
    if re.search(r"(^|_)(FD)?CAN2_TX($|_)", u):
        return ("AF", "CAN2_TX")
    if re.search(r"(^|_)(FD)?CAN1?_RX($|_)", u):
        return ("AF", "CAN1_RX")
    if re.search(r"(^|_)(FD)?CAN1?_TX($|_)", u):
        return ("AF", "CAN1_TX")

    # Dedicated SPI1..3
    for spi_idx in ("1", "2", "3"):
        if f"SPI{spi_idx}_" in u:
            if "SCK" in u or "CLK" in u:
                return ("AF", f"SPI{spi_idx}_SCK")
            if "MISO" in u:
                return ("AF", f"SPI{spi_idx}_MISO")
            if "MOSI" in u:
                return ("AF", f"SPI{spi_idx}_MOSI")

    # Dedicated I2C1..3
    for i2c_idx in ("1", "2", "3"):
        if f"I2C{i2c_idx}_" in u:
            if "SCL" in u:
                return ("AF", f"I2C{i2c_idx}_SCL")
            if "SDA" in u:
                return ("AF", f"I2C{i2c_idx}_SDA")

    # Explicit USART1..3
    for u_idx in ("1", "2", "3"):
        if f"USART{u_idx}_TX" in u or f"UART{u_idx}_TX" in u:
            return ("AF", f"USART{u_idx}_TX")
        if f"USART{u_idx}_RX" in u or f"UART{u_idx}_RX" in u:
            return ("AF", f"USART{u_idx}_RX")

    # Generic RS485 / RS232 / ESP UART TX/RX -> must land on ANY hardware UART TX / RX pin on STM32!
    if re.search(r"(RS485|RS232|UART).*_TX$", u):
        return ("ANY_UART_TX", "UART_TX")
    if re.search(r"(RS485|RS232|UART).*_RX$", u):
        return ("ANY_UART_RX", "UART_RX")

    # Analog ADC
    if re.search(r"(^|_)(ADC\d*|AIN\d*|VSENSE|ISENSE)($|_|\d)", u):
        return ("ADC", "ADC_IN")

    return (None, None)


def validate_mcu_and_board_pinmux(enet: dict[str, Any]) -> dict[str, Any]:
    """Validate MCU capabilities, physical package pins, PinMux/AF assignments, and multi-channel isolation."""
    comps = enet.get("components") or {}
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    checked_mcus: list[dict[str, Any]] = []

    has_eth_phy_on_board = any(
        any(k in str((c.get("props") or {}).get("Manufacturer Part") or "").upper() for k in ("LAN8720", "DP83848", "RTL8201", "YT8512"))
        for c in comps.values()
    )

    # Multi-channel independent output collision tracker
    relay_coil_nets: list[tuple[str, str]] = []
    uln_in_nets: list[tuple[str, str]] = []

    for _cid, comp in sorted(comps.items()):
        props = comp.get("props") or {}
        des = str(props.get("Designator") or "").strip()
        mpn = str(props.get("Manufacturer Part") or "").strip()
        lcsc = str(props.get("Supplier Part") or "").strip()
        fp = str(props.get("FootprintName") or "").strip()
        pmap = comp.get("pinInfoMap") or {}

        mpn_u = mpn.upper()
        if des.startswith("RLY") or "HF32F" in mpn_u:
            c_net = str((pmap.get("2") or {}).get("net") or "")
            if c_net and c_net.upper() not in POWER_AND_GND_NETS:
                relay_coil_nets.append((des, c_net))
        if "ULN2003" in mpn_u:
            in1_net = str((pmap.get("1") or {}).get("net") or "")
            if in1_net and in1_net.upper() != "NC":
                uln_in_nets.append((des, in1_net))

        prof = _detect_mcu_profile(mpn, fp)
        if prof is None:
            if UNCOVERED_MCU_RE.search(mpn):
                verified_soc = find_verified_device_pinout(lcsc or mpn)
                verified_pin_cnt = len((verified_soc or {}).get("pins") or [])
                has_lcsc_code = bool(re.fullmatch(r"C\d{4,}", lcsc, re.IGNORECASE))
                named_pins_in_enet = sum(
                    1
                    for pk, pi in pmap.items()
                    if isinstance(pi, dict)
                    and str(pi.get("name") or "").strip()
                    and str(pi.get("name") or "").strip() != str(pk).strip()
                )
                has_verified_real_pinout = (verified_pin_cnt >= 8) or (has_lcsc_code and named_pins_in_enet >= 16)
                if has_verified_real_pinout:
                    effective_pin_cnt = max(verified_pin_cnt, len(pmap))
                    warnings.append(
                        {
                            "gate": "G7_SYSLIB_SOC_COVERAGE_NOTICE",
                            "code": "G7_SYSLIB_SOC_COVERAGE_NOTICE",
                            "severity": "info",
                            "item": f"{des} ({mpn})",
                            "ref": des,
                            "mpn": mpn,
                            "lcsc": lcsc,
                            "verified_pin_count": effective_pin_cnt,
                            "msg": (
                                f"Verified SYS_LIB SoC/FPGA '{des}' ({mpn}, {lcsc or 'verified-catalog'}, "
                                f"{effective_pin_cnt} pins) validated with real pinout metadata; "
                                "vendor-specific PinMux AF table is not hardcoded (review datasheet IOMUX)."
                            ),
                        }
                    )
                    base_des_soc = re.sub(r"\.(?:\d+|P)$", "", des)
                    if not any(m["designator"] == base_des_soc for m in checked_mcus):
                        checked_mcus.append(
                            {
                                "designator": base_des_soc,
                                "mpn": mpn,
                                "family": "VERIFIED_SYSLIB_SOC",
                                "coverage_mode": "verified_syslib_generic",
                                "max_pins": effective_pin_cnt,
                                "active_connected_pins": sum(
                                    1
                                    for pi in pmap.values()
                                    if str((pi or {}).get("net") or "").strip()
                                    and str((pi or {}).get("net") or "").strip().upper() != "NC"
                                ),
                            }
                        )
                else:
                    errors.append(
                        {
                            "gate": "G7_UNSUPPORTED_MCU_UNCOVERED",
                            "code": "G7_UNSUPPORTED_MCU_UNCOVERED",
                            "item": f"{des} ({mpn})",
                            "ref": des,
                            "msg": (
                                f"MCU/SoC '{des}' ({mpn}) has no verified pinmux/power profile in mcu_pinmux_validator; "
                                "refusing silent pass with empty coverage."
                            ),
                        }
                    )
            continue

        verified = find_verified_device_pinout(lcsc or mpn)
        official_pin_by_num: dict[str, str] = {}
        m_mini_fp = re.match(r"^(?:SOIC|SOP|TSSOP|DIP)-(\d+)\b", fp.upper())
        is_mini_mock_fp = bool(m_mini_fp and int(m_mini_fp.group(1)) <= 16 < int(prof["max_pins"]))
        if verified is not None and not is_mini_mock_fp:
            official_pin_by_num = {str(p["num"]): str(p["name"]) for p in (verified.get("pins") or [])}

        fam = prof["family"]
        active_pins = 0

        # Check board-level Ethernet PHY vs MCU without ETH MAC (unless a second ETH-capable MCU exists)
        has_eth_nets_on_this_mcu = any(
            any(k in str((pi or {}).get("net") or "").upper() for k in ("ETH_REF_CLK", "ETH_RXD", "ETH_TXD", "RMII_"))
            for pi in pmap.values()
        )
        if has_eth_nets_on_this_mcu and not prof["has_eth"]:
            errors.append(
                {
                    "gate": "G7_MCU_MISSING_PERIPHERAL",
                    "item": f"{des} ({mpn})",
                    "msg": (
                        f"MCU '{des}' ({mpn}) has NO Ethernet MAC peripheral, yet Ethernet RMII signals are wired to it! "
                        "Upgrade MCU to STM32H750VBT6 (C404010, LQFP-100) or STM32F407VET6 (C28730)."
                    ),
                    "recommended_mcus": ["STM32H750VBT6 (C404010)", "STM32F407VET6 (C28730)"],
                }
            )
        elif has_eth_phy_on_board and not prof["has_eth"]:
            # Only error if there is NO other ETH-capable MCU on the board
            other_eth_mcu = any(
                (_detect_mcu_profile(str((oc.get("props") or {}).get("Manufacturer Part") or ""), "") or {}).get("has_eth")
                for oc in comps.values()
            )
            if not other_eth_mcu:
                errors.append(
                    {
                        "gate": "G7_MCU_MISSING_PERIPHERAL",
                        "item": f"{des} ({mpn})",
                        "msg": "Board includes an RMII Ethernet PHY (e.g. LAN8720A), but no MCU on the board has an Ethernet MAC!",
                        "recommended_mcus": ["STM32H750VBT6 (C404010)", "STM32F407VET6 (C28730)"],
                    }
                )

        # Check VCAP pins on STM32F4 / STM32H7
        for vcap_pno in sorted(prof["vcap_pins"]):
            if vcap_pno in pmap or vcap_pno in official_pin_by_num:
                vnet = str((pmap.get(vcap_pno) or {}).get("net") or "").strip()
                if not vnet or vnet.upper() == "NC":
                    errors.append(
                        {
                            "gate": "G7_VCAP_MISWIRED",
                            "item": f"{des}.Pin{vcap_pno}",
                            "msg": f"{fam} internal core-LDO pin {des}.Pin{vcap_pno} (VCAP) is unconnected/NC! Connect a dedicated 2.2uF~4.7uF low-ESR MLCC to GND.",
                        }
                    )
                elif vnet.upper() in POWER_AND_GND_NETS:
                    errors.append(
                        {
                            "gate": "G7_VCAP_MISWIRED",
                            "item": f"{des}.Pin{vcap_pno}",
                            "msg": f"{fam} internal core-LDO output {des}.Pin{vcap_pno} (VCAP) is shorted to power/GND rail '{vnet}'! Must connect ONLY to stabilization cap.",
                        }
                    )

        # Build helper to list physical pin candidates `(GPIO (pin N))` on THIS chip
        def _candidates_for(
            gpio_set: set[str],
            pin_map: dict[str, str] = official_pin_by_num,
            occupied: set[str] | None = None,
            legal_pkg: set[str] | None = prof["legal_gpios"],
        ) -> list[str]:
            allowed = (gpio_set & legal_pkg) if legal_pkg is not None else set(gpio_set)
            if occupied:
                free_allowed = allowed - occupied
                if free_allowed:
                    allowed = free_allowed
            if not pin_map:
                return sorted(allowed)
            out_c: list[str] = []
            for p_num, p_nm in pin_map.items():
                gtok = _extract_gpio_token(p_nm)
                if gtok in allowed:
                    out_c.append(f"{gtok} (pin {p_num})")
            return sorted(out_c) or sorted(allowed)

        def _legal_set_for_role(
            cat_v: str | None,
            role_v: str | None,
            _prof: dict[str, Any] = prof,
        ) -> set[str] | None:
            if cat_v == "USB":
                return _prof["usb_dm"] if role_v == "USB_DM" else _prof["usb_dp"]
            if cat_v == "ETH_RMII" and role_v in STM32_ETH_RMII_TABLE:
                return STM32_ETH_RMII_TABLE[role_v]
            if cat_v == "QSPI" and role_v in STM32H7_QSPI_TABLE:
                return STM32H7_QSPI_TABLE[role_v]
            if cat_v == "SAI1" and role_v in STM32H7_SAI1_TABLE:
                return STM32H7_SAI1_TABLE[role_v]
            if cat_v == "SDMMC1" and role_v in STM32H7_SDMMC1_TABLE:
                return STM32H7_SDMMC1_TABLE[role_v]
            if cat_v == "FMC_SDRAM" and role_v in STM32H7_FMC_SDRAM_TABLE:
                return STM32H7_FMC_SDRAM_TABLE[role_v]
            if cat_v == "AF" and role_v in STM32_AF_ROLE_TABLE:
                return STM32_AF_ROLE_TABLE[role_v]
            return None

        # Pre-index occupied GPIO pins and nets on this MCU so conflict suggestions only offer free legal pins
        mcu_gpio_to_info: dict[str, tuple[str, str, str | None, str | None]] = {}
        mcu_connected_nets: set[str] = set()
        for pno_i, pinfo_i in pmap.items():
            net_i = str((pinfo_i or {}).get("net") or "").strip()
            if not net_i or net_i.upper() == "NC":
                continue
            mcu_connected_nets.add(net_i)
            ap_i = official_pin_by_num.get(str(pno_i), str((pinfo_i or {}).get("name") or "").strip())
            gt_i = _extract_gpio_token(ap_i)
            if STM_GPIO_RE.match(gt_i) or ESP_IO_RE.match(gt_i):
                c_i, r_i = _infer_required_af_role(net_i)
                mcu_gpio_to_info[gt_i] = (str(pno_i), net_i, c_i, r_i)
        occupied_gpios: set[str] = set(mcu_gpio_to_info.keys())

        # Rockchip RK3588 / RK3588S power-domain, clock, and boot profile validation
        if prof.get("is_soc_flexible_iomux") and fam.startswith("RK3588"):
            rk_domains_seen: set[str] = set()
            rk_clocks_seen: set[str] = set()
            rk_boot_seen: set[str] = set()
            for pno_r, pinfo_r in sorted(pmap.items()):
                net_r = str((pinfo_r or {}).get("net") or "").strip()
                if not net_r or net_r.upper() == "NC":
                    continue
                active_pins += 1
                pname_r = official_pin_by_num.get(str(pno_r), str((pinfo_r or {}).get("name") or "").strip())
                pn_up = pname_r.upper()
                net_up = net_r.upper()
                for dom in RK3588_CORE_POWER_DOMAINS:
                    if dom in pn_up or dom in net_up:
                        rk_domains_seen.add(dom)
                        if net_up in {"GND", "AGND", "PGND", "DGND", "VSS"}:
                            errors.append(
                                {
                                    "gate": "G7_RK3588_POWER_SHORT",
                                    "item": f"{des}.{pno_r} ({pname_r})",
                                    "msg": f"{fam} core power domain pin {des}.{pno_r} ({pname_r}) is shorted to ground '{net_r}'!",
                                }
                            )
                        elif RK3588_HIGH_VOLTAGE_RAIL_RE.search(net_up):
                            errors.append(
                                {
                                    "gate": "G7_RK3588_CORE_OVERVOLTAGE",
                                    "item": f"{des}.{pno_r} ({pname_r})",
                                    "msg": f"{fam} low-voltage core domain {dom} ({des}.{pno_r}) is wired to high-voltage rail '{net_r}' (max ~1.1V)!",
                                }
                            )
                if any(k in pn_up or k in net_up for k in ("XIN_OSC", "XOUT_OSC", "OSC_24M", "24M_IN", "24M_OUT", "XTAL_24M", "CLK_24M")):
                    rk_clocks_seen.add("OSC_24M")
                if any(k in pn_up or k in net_up for k in ("CLK32K", "OSC_32K", "32K_IN", "32K_OUT", "RTC_32K")):
                    rk_clocks_seen.add("32K")
                if any(k in pn_up or k in net_up for k in ("NPOR", "RESETN", "SARADC_VIN0", "RECOVERY", "FSPI_")):
                    rk_boot_seen.add(next(k for k in ("NPOR", "RESETN", "SARADC_VIN0", "RECOVERY", "FSPI_") if k in pn_up or k in net_up))

            if active_pins >= 20:
                missing_doms = [d for d in RK3588_CORE_POWER_DOMAINS if d not in rk_domains_seen]
                if missing_doms:
                    warnings.append(
                        {
                            "gate": "G7_RK3588_DOMAIN_COVERAGE",
                            "severity": "warning",
                            "item": f"{des} ({mpn})",
                            "msg": f"{fam} schematic unit(s) missing core power domain(s): {missing_doms}.",
                        }
                    )
                missing_clks = [c for c in ("OSC_24M", "32K") if c not in rk_clocks_seen]
                if missing_clks:
                    warnings.append(
                        {
                            "gate": "G7_RK3588_CLOCK_COVERAGE",
                            "severity": "warning",
                            "item": f"{des} ({mpn})",
                            "msg": f"{fam} missing reference clock net(s): {missing_clks} (24MHz main crystal + 32.768kHz RTC).",
                        }
                    )

            base_des = re.sub(r"\.(?:\d+|P)$", "", des)
            existing_rk = next((m for m in checked_mcus if m["designator"] == base_des), None)
            if existing_rk is None:
                checked_mcus.append(
                    {
                        "designator": base_des,
                        "mpn": mpn,
                        "family": fam,
                        "max_pins": prof["max_pins"],
                        "active_connected_pins": active_pins,
                        "power_domains_detected": sorted(rk_domains_seen),
                        "clocks_detected": sorted(rk_clocks_seen),
                        "boot_signals_detected": sorted(rk_boot_seen),
                    }
                )
            else:
                existing_rk["active_connected_pins"] += active_pins
                existing_rk["power_domains_detected"] = sorted(set(existing_rk.get("power_domains_detected") or []) | rk_domains_seen)
                existing_rk["clocks_detected"] = sorted(set(existing_rk.get("clocks_detected") or []) | rk_clocks_seen)
                existing_rk["boot_signals_detected"] = sorted(set(existing_rk.get("boot_signals_detected") or []) | rk_boot_seen)
            continue

        # Validate every connected pin on this MCU
        f103_usb_used = False
        f103_can_pa11_12 = False

        for pno, pinfo in sorted(pmap.items(), key=lambda kv: (int(kv[0]) if str(kv[0]).isdigit() else 9999, str(kv[0]))):
            net = str((pinfo or {}).get("net") or "").strip()
            sym_pname = str((pinfo or {}).get("name") or "").strip()
            if not net or net.upper() == "NC":
                continue
            active_pins += 1

            # 1. Physical pin number existence check (respect actual verified/official pinout if present)
            eff_max_pins = prof["max_pins"]
            if official_pin_by_num:
                num_keys = [int(k) for k in official_pin_by_num if str(k).isdigit()]
                if num_keys:
                    eff_max_pins = max(eff_max_pins, max(num_keys))
            if str(pno).isdigit() and int(pno) > eff_max_pins:
                errors.append(
                    {
                        "gate": "G7_NONEXISTENT_PACKAGE_PIN",
                        "item": f"{des}.Pin{pno}",
                        "msg": f"Pin number {pno} exceeds {mpn} physical package pin count ({eff_max_pins})!",
                    }
                )
                continue

            # Detect fabricated sequential pin names vs official `SYS_LIB` pinout!
            auth_pname = official_pin_by_num.get(str(pno), sym_pname)
            sym_gpio = _extract_gpio_token(sym_pname)
            auth_gpio = _extract_gpio_token(auth_pname)
            if (
                official_pin_by_num
                and sym_pname
                and (STM_GPIO_RE.match(sym_gpio) or ESP_IO_RE.match(sym_gpio))
                and auth_gpio != sym_gpio
                and auth_pname.upper() != sym_pname.upper()
            ):
                errors.append(
                    {
                        "gate": "G7_FAKE_SEQUENTIAL_PINOUT",
                        "item": f"{des}.Pin{pno}",
                        "msg": (
                            f"Symbol pin {des}.Pin{pno} is labeled '{sym_pname}', but on real {mpn} datasheet Pin {pno} is '{auth_pname}'! "
                            "Never renumber or sequentially fabricate IC pinouts."
                        ),
                    }
                )

            gpio_tok = auth_gpio
            if prof["legal_gpios"] is not None and STM_GPIO_RE.match(gpio_tok) and gpio_tok not in prof["legal_gpios"]:
                errors.append(
                    {
                        "gate": "G7_NONEXISTENT_PACKAGE_PIN",
                        "item": f"{des}.Pin{pno} ({gpio_tok})",
                        "msg": f"GPIO '{gpio_tok}' does not exist on {mpn} ({prof['max_pins']}-pin package)!",
                    }
                )
                continue

            # Skip power/ground nets on power pins
            if net.upper() in POWER_AND_GND_NETS:
                continue

            # ESP32-S3-N8R8 Octal PSRAM reserved IO35..37 check
            if fam == "ESP32-S3" and gpio_tok in prof.get("psram_reserved_ios", set()):
                errors.append(
                    {
                        "gate": "G7_ILLEGAL_PINMUX_AF",
                        "item": f"{des}.Pin{pno} ({gpio_tok})",
                        "msg": (
                            f"ESP32-S3 Octal-PSRAM module ({mpn}) reserves {gpio_tok} internally for PSRAM/Flash SPI! "
                            f"Rewire '{net}' to a free general IO (e.g. IO4..IO18, IO21, IO38..IO42)."
                        ),
                    }
                )
                continue

            # Restricted 32.768kHz LSE pins PC14 / PC15 misuse check
            if fam.startswith("STM32") and gpio_tok in {"PC14", "PC15"} and not any(k in net.upper() for k in ("LSE", "OSC32", "RTC")):
                if any(k in net.upper() for k in ("USB", "ETH", "SPI", "UART", "USART", "RS485", "CAN", "QSPI", "I2C", "PWM")):
                    errors.append(
                        {
                            "gate": "G7_RESTRICTED_PIN_MISUSE",
                            "item": f"{des}.Pin{pno} ({gpio_tok})",
                            "msg": f"High-speed/bus net '{net}' is wired to restricted 32.768kHz LSE low-drive pin {gpio_tok} ({des}.Pin{pno})!",
                        }
                    )

            # Peripheral AF legality checks
            cat, role = _infer_required_af_role(net)
            if cat is None:
                continue

            if cat == "USB":
                legal_usb = prof["usb_dm"] if role == "USB_DM" else prof["usb_dp"]
                if gpio_tok not in legal_usb:
                    errors.append(
                        {
                            "gate": "G7_ILLEGAL_PINMUX_AF",
                            "item": f"{des}.Pin{pno} ({auth_pname})",
                            "msg": f"Net '{net}' ({role}) cannot use {des}.Pin{pno} ({auth_pname}); legal {mpn} pins: {_candidates_for(legal_usb)}",
                            "legal_candidates": _candidates_for(legal_usb),
                        }
                    )
                elif fam == "STM32F103":
                    f103_usb_used = True

            elif cat == "ETH_RMII" and prof["has_eth"] and fam.startswith("STM32") and role in STM32_ETH_RMII_TABLE:
                legal_eth = STM32_ETH_RMII_TABLE[role]
                if gpio_tok not in legal_eth:
                    errors.append(
                        {
                            "gate": "G7_ILLEGAL_PINMUX_AF",
                            "item": f"{des}.Pin{pno} ({auth_pname})",
                            "msg": f"Ethernet RMII '{net}' ({role}) is illegal on {des}.Pin{pno} ({auth_pname}); legal pins: {_candidates_for(legal_eth)}",
                            "legal_candidates": _candidates_for(legal_eth),
                        }
                    )

            elif cat == "QSPI":
                if not prof["has_qspi"]:
                    errors.append(
                        {
                            "gate": "G7_MCU_MISSING_PERIPHERAL",
                            "item": f"{des} ({mpn})",
                            "msg": f"Quad-SPI net '{net}' wired to {mpn}, which lacks a hardware QUADSPI peripheral! Use STM32H750VBT6 (C404010).",
                        }
                    )
                elif fam.startswith("STM32") and role in STM32H7_QSPI_TABLE and gpio_tok not in STM32H7_QSPI_TABLE[role]:
                    legal_q = STM32H7_QSPI_TABLE[role]
                    cands_q = _candidates_for(legal_q, occupied=occupied_gpios)
                    errors.append(
                        {
                            "gate": "G7_ILLEGAL_PINMUX_AF",
                            "item": f"{des}.Pin{pno} ({auth_pname})",
                            "msg": f"Quad-SPI '{net}' ({role}) is illegal on {des}.Pin{pno} ({auth_pname}); legal pins: {cands_q}",
                            "legal_candidates": cands_q,
                        }
                    )

            elif cat == "SAI1" and fam.startswith("STM32") and role in STM32H7_SAI1_TABLE:
                legal_sai = STM32H7_SAI1_TABLE[role]
                if gpio_tok not in legal_sai:
                    cands = _candidates_for(legal_sai, occupied=occupied_gpios)
                    relocate_hints: list[str] = []
                    for lpin in sorted(legal_sai):
                        if lpin in mcu_gpio_to_info:
                            _opno, onet, ocat, orole = mcu_gpio_to_info[lpin]
                            olegal = _legal_set_for_role(ocat, orole)
                            if olegal:
                                ofree = _candidates_for(olegal, occupied=occupied_gpios)
                                if ofree:
                                    relocate_hints.append(f"move '{onet}' off {lpin} -> {ofree}")
                    extra_msg = f" (conflict resolution: {'; '.join(relocate_hints)})" if relocate_hints else ""
                    errors.append(
                        {
                            "gate": "G7_ILLEGAL_PINMUX_AF",
                            "item": f"{des}.Pin{pno} ({auth_pname})",
                            "msg": f"SAI1 audio '{net}' ({role}) is illegal on {des}.Pin{pno} ({auth_pname}); legal pins: {cands}{extra_msg}",
                            "legal_candidates": cands,
                            **({"relocate_hints": relocate_hints} if relocate_hints else {}),
                        }
                    )

            elif cat == "SDMMC1" and fam.startswith("STM32") and role in STM32H7_SDMMC1_TABLE:
                legal_sd = STM32H7_SDMMC1_TABLE[role]
                if gpio_tok not in legal_sd:
                    cands = _candidates_for(legal_sd, occupied=occupied_gpios)
                    errors.append(
                        {
                            "gate": "G7_ILLEGAL_PINMUX_AF",
                            "item": f"{des}.Pin{pno} ({auth_pname})",
                            "msg": f"SDMMC1 '{net}' ({role}) is illegal on {des}.Pin{pno} ({auth_pname}); legal pins: {cands}",
                            "legal_candidates": cands,
                        }
                    )

            elif cat == "FMC_SDRAM" and fam.startswith("STM32") and role in STM32H7_FMC_SDRAM_TABLE:
                legal_fmc = STM32H7_FMC_SDRAM_TABLE[role]
                if gpio_tok not in legal_fmc:
                    cands = _candidates_for(legal_fmc, occupied=occupied_gpios)
                    errors.append(
                        {
                            "gate": "G7_ILLEGAL_PINMUX_AF",
                            "item": f"{des}.Pin{pno} ({auth_pname})",
                            "msg": f"FMC SDRAM '{net}' ({role}) is illegal on {des}.Pin{pno} ({auth_pname}); legal pins: {cands}",
                            "legal_candidates": cands,
                        }
                    )

            elif cat == "AF" and fam.startswith("STM32") and role in STM32_AF_ROLE_TABLE:
                legal_af = STM32_AF_ROLE_TABLE[role]
                if gpio_tok not in legal_af:
                    errors.append(
                        {
                            "gate": "G7_ILLEGAL_PINMUX_AF",
                            "item": f"{des}.Pin{pno} ({auth_pname})",
                            "msg": f"Peripheral net '{net}' ({role}) cannot map to {des}.Pin{pno} ({auth_pname}); legal {fam} AF pins: {_candidates_for(legal_af)}",
                            "legal_candidates": _candidates_for(legal_af),
                        }
                    )
                elif fam == "STM32F103" and role in {"CAN1_RX", "CAN1_TX"} and gpio_tok in {"PA11", "PA12"}:
                    f103_can_pa11_12 = True

            elif cat == "ANY_UART_TX" and fam.startswith("STM32"):
                if gpio_tok not in STM32_UART_TX_PINS:
                    errors.append(
                        {
                            "gate": "G7_ILLEGAL_PINMUX_AF",
                            "item": f"{des}.Pin{pno} ({auth_pname})",
                            "msg": f"UART transmit net '{net}' on {des}.Pin{pno} ({auth_pname}) is not a hardware U(S)ART_TX pin; legal TX pins: {_candidates_for(STM32_UART_TX_PINS)}",
                            "legal_candidates": _candidates_for(STM32_UART_TX_PINS),
                        }
                    )

            elif cat == "ANY_UART_RX" and fam.startswith("STM32"):
                if gpio_tok not in STM32_UART_RX_PINS:
                    errors.append(
                        {
                            "gate": "G7_ILLEGAL_PINMUX_AF",
                            "item": f"{des}.Pin{pno} ({auth_pname})",
                            "msg": f"UART receive net '{net}' on {des}.Pin{pno} ({auth_pname}) is not a hardware U(S)ART_RX pin; legal RX pins: {_candidates_for(STM32_UART_RX_PINS)}",
                            "legal_candidates": _candidates_for(STM32_UART_RX_PINS),
                        }
                    )

            elif cat == "ADC":
                if fam.startswith("STM32") and gpio_tok not in STM32_ADC_LEGAL_GPIOS:
                    errors.append(
                        {
                            "gate": "G7_ILLEGAL_PINMUX_AF",
                            "item": f"{des}.Pin{pno} ({auth_pname})",
                            "msg": f"Analog ADC net '{net}' landed on digital-only pin {des}.Pin{pno} ({auth_pname}); legal ADC pins: {_candidates_for(STM32_ADC_LEGAL_GPIOS)}",
                            "legal_candidates": _candidates_for(STM32_ADC_LEGAL_GPIOS),
                        }
                    )
                elif fam == "ESP32-S3" and ESP_IO_RE.match(gpio_tok):
                    io_n = int(gpio_tok.replace("GPIO", "").replace("IO", ""))
                    if not (1 <= io_n <= 20):
                        errors.append(
                            {
                                "gate": "G7_ILLEGAL_PINMUX_AF",
                                "item": f"{des}.Pin{pno} ({auth_pname})",
                                "msg": f"Analog ADC net '{net}' on {gpio_tok} is invalid; ESP32-S3 ADC only supports IO1..IO10 (ADC1) or IO11..IO20 (ADC2).",
                            }
                        )
                    elif 11 <= io_n <= 20:
                        warnings.append(
                            {
                                "gate": "G7_ESP32_ADC2_WIFI_CONFLICT",
                                "item": f"{des}.Pin{pno} ({gpio_tok})",
                                "msg": f"Analog net '{net}' uses ESP32-S3 ADC2 ({gpio_tok}), which conflicts with active Wi-Fi; prefer ADC1 (IO1..IO10).",
                            }
                        )

        # Cross-peripheral PinMux collision check on this MCU:
        # 1) External IC expects a dedicated MCU bus signal (e.g. SAI1_MCLK_A on PCM3168A) that is MISSING from the MCU
        #    because one of its legal pins (e.g. PE2) was overwritten by another peripheral (e.g. QSPI_IO2).
        # 2) Same MCU pin net physically shorts two mutually exclusive peripheral ICs (e.g. QSPI Flash + Audio Codec).
        if fam.startswith("STM32"):
            ext_net_owners: dict[str, list[tuple[str, str, str]]] = {}
            for ocid, ocomp in comps.items():
                if ocid == _cid:
                    continue
                oprops = ocomp.get("props") or {}
                odes = str(oprops.get("Designator") or "").strip()
                ompn = str(oprops.get("Manufacturer Part") or "").strip()
                if not odes or _detect_mcu_profile(ompn, str(oprops.get("FootprintName") or "")) is not None:
                    continue
                for opno, opinfo in (ocomp.get("pinInfoMap") or {}).items():
                    onet = str((opinfo or {}).get("net") or "").strip()
                    if not onet or onet.upper() in POWER_AND_GND_NETS or onet.upper() == "NC":
                        continue
                    opname = str((opinfo or {}).get("name") or opno).strip()
                    ext_net_owners.setdefault(onet, []).append((odes, ompn, opname))

            # (a) Displaced / orphaned peripheral signal whose legal pin is occupied on this MCU by a DIFFERENT role
            mcu_active_roles = {
                (rcat, rrole)
                for _p, _n, rcat, rrole in mcu_gpio_to_info.values()
                if rcat is not None and rrole is not None
            }
            for ext_net, owners in sorted(ext_net_owners.items()):
                if ext_net in mcu_connected_nets:
                    continue
                ecat, erole = _infer_required_af_role(ext_net)
                if ecat not in {"SAI1", "QSPI", "SDMMC1", "FMC_SDRAM", "ETH_RMII", "USB"}:
                    continue
                if (ecat, erole) in mcu_active_roles:
                    # MCU already drives this exact peripheral role (e.g. via series damping resistor R_ser)
                    continue
                elegal = _legal_set_for_role(ecat, erole)
                if not elegal:
                    continue
                pkg_legal = (elegal & prof["legal_gpios"]) if prof["legal_gpios"] is not None else set(elegal)
                colliding_pins = sorted(
                    pin
                    for pin in (pkg_legal & occupied_gpios)
                    if (mcu_gpio_to_info[pin][2], mcu_gpio_to_info[pin][3]) != (ecat, erole)
                )
                if not colliding_pins:
                    continue
                free_for_ext = _candidates_for(pkg_legal, occupied=occupied_gpios)
                reloc_map: dict[str, list[str]] = {}
                conflict_parts: list[str] = []
                for cpin in colliding_pins:
                    _cpno, occ_net, ocat, orole = mcu_gpio_to_info[cpin]
                    olegal = _legal_set_for_role(ocat, orole)
                    ofree = _candidates_for(olegal, occupied=occupied_gpios) if olegal else []
                    if ofree:
                        reloc_map[occ_net] = ofree
                    conflict_parts.append(
                        f"{cpin} occupied by '{occ_net}'" + (f" (free alternatives: {ofree})" if ofree else "")
                    )
                owner_lbl = ",".join(sorted({o[0] for o in owners}))
                reloc_flat = sorted({cand for cands in reloc_map.values() for cand in cands})
                errors.append(
                    {
                        "gate": "G7_PINMUX_SIGNAL_CONFLICT",
                        "item": f"{des} ({ext_net} <- {owner_lbl})",
                        "msg": (
                            f"Dedicated peripheral net '{ext_net}' ({ecat}.{erole} from {owner_lbl}) is disconnected from {des} "
                            f"while its legal pin(s) conflict: {'; '.join(conflict_parts)}."
                        ),
                        "occupied_pins": colliding_pins,
                        "legal_candidates": free_for_ext,
                        "relocate_occupying_candidates": reloc_flat,
                        "relocate_by_net": reloc_map,
                    }
                )

            # (b) Same MCU pin net physically shorted across two incompatible dedicated peripheral ICs (e.g. Flash + Audio Codec)
            _FLASH_IC_RE = re.compile(r"(W25Q|GD25|MX25|S25FL|IS25LP|MT25Q|NOR_?FLASH|QSPI_?FLASH)", re.IGNORECASE)
            _AUDIO_IC_RE = re.compile(r"(PCM3168|PCM51|PCM18|WM89|ES83|CS42|CS43|AK44|AK45|AK55|TLV320|ADAU|NAU88|MAX98)", re.IGNORECASE)
            for gtok, (gpno, gnet, gcat, grole) in sorted(mcu_gpio_to_info.items()):
                owners = ext_net_owners.get(gnet) or []
                if len(owners) < 2:
                    continue
                has_flash_ic = any(_FLASH_IC_RE.search(f"{ompn} {opn}") for _, ompn, opn in owners)
                has_audio_ic = any(_AUDIO_IC_RE.search(f"{ompn} {opn}") for _, ompn, opn in owners)
                if has_flash_ic and has_audio_ic:
                    qspi_alt = _candidates_for(STM32H7_QSPI_TABLE["IO2"], occupied=occupied_gpios) if gtok in STM32H7_QSPI_TABLE["IO2"] else (
                        _candidates_for(_legal_set_for_role(gcat, grole) or set(), occupied=occupied_gpios)
                    )
                    sai_alt = _candidates_for(STM32H7_SAI1_TABLE["MCLK_A"], occupied=occupied_gpios) if gtok in STM32H7_SAI1_TABLE["MCLK_A"] else []
                    owner_desc = [f"{d}({m}).{p}" for d, m, p in owners]
                    errors.append(
                        {
                            "gate": "G7_PINMUX_BUS_CONFLICT",
                            "item": f"{des}.Pin{gpno} ({gtok})",
                            "msg": (
                                f"MCU pin {des}.Pin{gpno} ({gtok}, net '{gnet}') shorts incompatible QSPI Flash and Audio/SAI ICs together: {owner_desc}. "
                                f"Split nets and relocate QSPI signal to {qspi_alt or ['PF7']} (or SAI MCLK to {sai_alt or ['PG7']})."
                            ),
                            "legal_candidates": qspi_alt or sai_alt,
                            "qspi_candidates": qspi_alt,
                            "sai_candidates": sai_alt,
                        }
                    )

        if f103_usb_used and f103_can_pa11_12:
            errors.append(
                {
                    "gate": "G7_F103_USB_CAN_CONFLICT",
                    "item": f"{des} (PA11/PA12)",
                    "msg": "STM32F103 cannot run USB and CAN1 simultaneously on PA11/PA12; remap CAN1 to PB8/PB9 or upgrade to STM32F407/H750.",
                }
            )

        base_des = re.sub(r"\.(?:\d+|P)$", "", des)
        if not any(m["designator"] == base_des for m in checked_mcus):
            checked_mcus.append(
                {
                    "designator": base_des,
                    "mpn": mpn,
                    "family": fam,
                    "max_pins": prof["max_pins"],
                    "active_connected_pins": active_pins,
                }
            )

    # Run generalized DC power-path & physical-pin semiconductor supply/control rules across the board netlist
    pg_parts, pg_pins = parts_and_pins_from_enet(enet)
    pg_findings, _pg_rules = evaluate_device_power_rules(pg_parts, pg_pins)
    for pf in pg_findings:
        errors.append(
            {
                "gate": str(pf["code"]),
                "code": str(pf["code"]),
                "item": str(pf.get("ref") or ""),
                "ref": str(pf.get("ref") or ""),
                "msg": str(pf.get("message") or ""),
                "source": str(pf.get("source") or ""),
                "evidence": pf.get("evidence"),
            }
        )

    # Check shared multi-channel relay / driver control nets
    for group_pairs in (uln_in_nets, relay_coil_nets):
        if len(group_pairs) >= 2:
            by_net: dict[str, list[str]] = {}
            for u_des, u_net in group_pairs:
                by_net.setdefault(u_net, []).append(u_des)
            for shared_net, u_list in by_net.items():
                if len(u_list) >= 2:
                    errors.append(
                        {
                            "gate": "G7_SHARED_CHANNEL_CONTROL_NET",
                            "item": ",".join(u_list),
                            "msg": f"Multiple relay/driver channels {u_list} are shorted to the same control net '{shared_net}'; assign independent MCU_RELAY<k>_EN nets.",
                        }
                    )

    return {
        "passed": len(errors) == 0,
        "checked_mcus": checked_mcus,
        "error_count": len(errors),
        "warning_count": len(warnings),
        "errors": errors,
        "warnings": warnings,
    }
