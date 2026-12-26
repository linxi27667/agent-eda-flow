"""v6.1 Autonomous Part Selection, Physical Contract Verification & Reselection Impact Tests.

Includes an independent free-selection industrial project (24V -> 5V / 3.3V Dual-Rail DAQ
& Fieldbus Controller, unrelated to any flagship SBC reference) demonstrating:
  - >=3 genuinely distinct BOM architectures (Low-Cost Basic 0603 vs Compact High-Density 0402
    vs High-Reliability Industrial Derated) with real cost, area, derating, and thermal metrics;
  - Structured rejection reasons (voltage/current/power/thermal/DC-bias derating, assembly tier,
    out-of-stock, budget cap, PartFactsStore engineering fact);
  - Physical contract verification (pin/ball map, pad count, polarity pin, real body outline
    strictly prohibiting pad-bbox substitution, courtyard enclosure, datasheet provenance);
  - Honest `no_alternative_rationale` when <=1 feasible architecture exists;
  - Full-chain `analyze_reselection_impact` across power tree, protection, boot/reset/debug,
    clocks, interfaces, MCU PinMux (`mcu_pinmux_validator`), firmware contract (`board_pins.h`),
    and `invalidated_evidence`;
  - Structured `SelectionSession` persistence with 100% legacy `update()` compatibility.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from agent_eda_flow import handoff, parts_catalog
from agent_eda_flow.part_facts import PartFactsStore, SelectionSession
from agent_eda_flow.part_selector import (
    ArchitectureCandidate,
    PartCandidate,
    RejectionCode,
    analyze_reselection_impact,
    generate_part_candidates,
    verify_candidate_physical_contract,
)

# ---------------------------------------------------------------------------
# Realistic Industrial DAQ Controller Candidate Pool (100% real catalog LCSC)
# ---------------------------------------------------------------------------


def _build_industrial_daq_catalog_pool() -> list[PartCandidate]:
    """Curated pool of real verified parts from `standard_parts.json` / `verified_ic_pinouts.json`."""
    return [
        # ---- Role: tvs_24v (24V industrial surge protection) ----
        PartCandidate(
            role="tvs_24v",
            category="protection",
            mpn="SMBJ33CA",
            lcsc="C143164",
            package="SMB_L4.6-W3.6-LS5.3-BI",
            cost_usd=0.045,
            jlcpcb_class="Basic Part",
            availability="in_stock",
            stock_qty=45000,
            rated_voltage_v=33.0,
            power_rating_w=600.0,
            pin_count=2,
            pad_count=2,
            pin_map={"1": "1", "2": "2"},
            polarity_pin=None,
            is_polarized=False,
            body_outline_mm=(4.6, 3.6),
            courtyard_mm=(5.8, 4.1),
            datasheet_source="Littelfuse SMBJ Series Datasheet (Vrwm=33V, Vc=53.3V)",
            assembly_tier="basic_smt",
            notes="600W bidirectional 33V TVS (JLCPCB Basic)",
        ),
        PartCandidate(
            role="tvs_24v",
            category="protection",
            mpn="SMAJ33CA",
            lcsc="C356744",
            package="SMA_L4.4-W2.6-LS5.0-BI",
            cost_usd=0.040,
            jlcpcb_class="Extended Part",
            availability="in_stock",
            stock_qty=18000,
            rated_voltage_v=33.0,
            power_rating_w=400.0,
            pin_count=2,
            pad_count=2,
            pin_map={"1": "1", "2": "2"},
            polarity_pin=None,
            is_polarized=False,
            body_outline_mm=(4.4, 2.6),
            courtyard_mm=(5.4, 3.1),
            datasheet_source="Littelfuse SMAJ Series Datasheet (Vrwm=33V, 400W)",
            assembly_tier="standard",
            notes="Compact 400W bidirectional 33V TVS in SMA",
        ),
        PartCandidate(
            role="tvs_24v",
            category="protection",
            mpn="SMCJ33CA",
            lcsc="C356787",
            package="SMC_L6.9-W5.9-LS7.9-BI",
            cost_usd=0.14,
            jlcpcb_class="Extended Part",
            availability="in_stock",
            stock_qty=12000,
            rated_voltage_v=33.0,
            power_rating_w=3000.0,
            pin_count=2,
            pad_count=2,
            pin_map={"1": "1", "2": "2"},
            polarity_pin=None,
            is_polarized=False,
            body_outline_mm=(6.9, 5.9),
            courtyard_mm=(8.4, 6.4),
            datasheet_source="Littelfuse SMCJ Series Datasheet (Vrwm=33V, 3000W)",
            assembly_tier="standard",
            notes="Heavy-duty 3000W bidirectional 33V industrial surge TVS",
        ),
        # Negative candidate: 12V TVS on 24V rail -> must be rejected for VOLTAGE_DERATING_INSUFFICIENT
        PartCandidate(
            role="tvs_24v",
            category="protection",
            mpn="SMBJ12A",
            lcsc="C356757",
            package="SMB_L4.6-W3.6-LS5.4-RD",
            cost_usd=0.03,
            jlcpcb_class="Extended Part",
            availability="in_stock",
            stock_qty=20000,
            rated_voltage_v=12.0,
            power_rating_w=600.0,
            pin_count=2,
            pad_count=2,
            pin_map={"1": "K", "2": "A"},
            polarity_pin="1:K",
            is_polarized=True,
            body_outline_mm=(4.6, 3.6),
            courtyard_mm=(5.8, 4.1),
            datasheet_source="Littelfuse SMBJ12A Datasheet (12V standoff)",
            assembly_tier="standard",
            notes="12V TVS — under-rated for 24V industrial bus",
        ),
        # ---- Role: diode_24v (24V reverse-polarity / Buck freewheeling Schottky) ----
        PartCandidate(
            role="diode_24v",
            category="diode",
            mpn="SS310SMA",
            lcsc="C511856",
            package="SMA_L4.3-W2.6-LS5.0-RD",
            cost_usd=0.055,
            jlcpcb_class="Extended Part",
            availability="in_stock",
            stock_qty=30000,
            rated_voltage_v=100.0,
            rated_current_a=3.0,
            pin_count=2,
            pad_count=2,
            pin_map={"1": "K", "2": "A"},
            polarity_pin="1:K",
            is_polarized=True,
            body_outline_mm=(4.3, 2.6),
            courtyard_mm=(5.5, 3.2),
            datasheet_source="SS310SMA 100V/3A Schottky Datasheet",
            assembly_tier="standard",
            notes="100V 3A SMA Schottky surviving 53.3V SMBJ33CA clamping",
        ),
        PartCandidate(
            role="diode_24v",
            category="diode",
            mpn="SS510C",
            lcsc="C123944",
            package="SMC_L7.1-W6.2-LS8.1-RD",
            cost_usd=0.11,
            jlcpcb_class="Extended Part",
            availability="in_stock",
            stock_qty=16000,
            rated_voltage_v=100.0,
            rated_current_a=5.0,
            pin_count=2,
            pad_count=2,
            pin_map={"1": "K", "2": "A"},
            polarity_pin="1:K",
            is_polarized=True,
            body_outline_mm=(7.1, 6.2),
            courtyard_mm=(8.6, 6.8),
            datasheet_source="SS510C 100V/5A SMC Schottky Datasheet",
            assembly_tier="standard",
            notes="100V 5A high-current industrial Schottky",
        ),
        # Negative candidate: cheap Basic 40V SS34 on 24V rail (required >=2.5x = 60V for 53.3V surge!)
        PartCandidate(
            role="diode_24v",
            category="diode",
            mpn="SS34",
            lcsc="C8678",
            package="SMA",
            cost_usd=0.018,
            jlcpcb_class="Basic Part",
            availability="in_stock",
            stock_qty=100000,
            rated_voltage_v=40.0,
            rated_current_a=3.0,
            pin_count=2,
            pad_count=2,
            pin_map={"1": "K", "2": "A"},
            polarity_pin="1:K",
            is_polarized=True,
            body_outline_mm=(4.3, 2.6),
            courtyard_mm=(5.5, 3.2),
            datasheet_source="SS34 40V/3A Schottky Datasheet",
            assembly_tier="basic_smt",
            notes="40V Schottky — unsafe on 24V surge rail despite low Basic cost",
        ),
        # ---- Role: reg_24v_5v (24V -> 5V, 1.5A primary Buck) ----
        PartCandidate(
            role="reg_24v_5v",
            category="power_ic",
            mpn="TPS54360DDAR",
            lcsc="C44377",
            package="SOIC-8_L5.0-W4.0-P1.27-LS6.0-BL-EP2.0",
            cost_usd=0.95,
            jlcpcb_class="Extended Part",
            availability="in_stock",
            stock_qty=9500,
            vin_min_v=4.5,
            vin_max_v=60.0,
            vout_range_v=(0.8, 58.0),
            vref_v=0.8,
            regulator_topology="buck",
            efficiency=0.90,
            rated_voltage_v=60.0,
            rated_current_a=3.5,
            thermal_rja_c_w=42.0,
            max_tj_c=150.0,
            pin_count=8,
            pad_count=9,
            has_exposed_pad=True,
            pin_map={
                "1": "BOOT",
                "2": "VIN",
                "3": "EN",
                "4": "RT/CLK",
                "5": "FB",
                "6": "COMP",
                "7": "GND",
                "8": "SW",
                "9": "EP",
            },
            polarity_pin="1",
            body_outline_mm=(5.0, 4.0),
            courtyard_mm=(6.6, 5.4),
            datasheet_source="TI SLVSBK0 TPS54360 60V 3.5A Step-Down Regulator Datasheet",
            assembly_tier="standard",
        ),
        # Negative candidate 1: SY8113BADC max Vin=18V fails 24V industrial rail
        PartCandidate(
            role="reg_24v_5v",
            category="power_ic",
            mpn="SY8113BADC",
            lcsc="C78989",
            package="TSOT-23-6_L2.9-W1.6-P0.95-LS2.8-BR",
            cost_usd=0.16,
            jlcpcb_class="Extended Part",
            availability="in_stock",
            stock_qty=32000,
            vin_min_v=4.5,
            vin_max_v=18.0,
            vout_range_v=(0.6, 15.0),
            vref_v=0.6,
            regulator_topology="buck",
            efficiency=0.92,
            rated_voltage_v=18.0,
            rated_current_a=3.0,
            thermal_rja_c_w=110.0,
            pin_count=6,
            pad_count=6,
            pin_map={"1": "BS", "2": "GND", "3": "FB", "4": "EN", "5": "IN", "6": "LX"},
            polarity_pin="1",
            body_outline_mm=(2.9, 1.6),
            courtyard_mm=(3.4, 3.2),
            datasheet_source="Silergy SY8113B 18V 3A Buck Datasheet",
            assembly_tier="standard",
        ),
        # Negative candidate 2: MP8759GD-P rated 26V fails 1.25x derating (needs >=30V on 24V rail!)
        PartCandidate(
            role="reg_24v_5v",
            category="power_ic",
            mpn="MP8759GD-P",
            lcsc="C500419",
            package="QFN-12_L3.0-W2.0-P0.50-TL",
            cost_usd=0.62,
            jlcpcb_class="Extended Part",
            availability="in_stock",
            stock_qty=8000,
            vin_min_v=4.5,
            vin_max_v=26.0,
            vout_range_v=(0.6, 12.0),
            vref_v=0.6,
            regulator_topology="buck",
            efficiency=0.93,
            rated_voltage_v=26.0,
            rated_current_a=8.0,
            thermal_rja_c_w=45.0,
            pin_count=12,
            pad_count=12,
            pin_map={str(i): f"P{i}" for i in range(1, 13)},
            polarity_pin="1",
            body_outline_mm=(3.0, 2.0),
            courtyard_mm=(3.6, 2.6),
            datasheet_source="MPS MP8759 26V 8A Synchronous Buck Datasheet",
            assembly_tier="fine_pitch",
        ),
        # ---- Role: reg_5v_3v3 (5V -> 3.3V, 0.45A secondary rail @ Ta=55°C) ----
        PartCandidate(
            role="reg_5v_3v3",
            category="power_ic",
            mpn="AMS1117-3.3",
            lcsc="C6186",
            package="SOT-223_L6.5-W3.5-P2.30-LS7.0-BR",
            cost_usd=0.05,
            jlcpcb_class="Basic Part",
            availability="in_stock",
            stock_qty=200000,
            vin_min_v=4.5,
            vin_max_v=15.0,
            vout_v=3.3,
            regulator_topology="ldo",
            rated_voltage_v=15.0,
            rated_current_a=1.0,
            thermal_rja_c_w=60.0,
            max_tj_c=125.0,
            pin_count=4,
            pad_count=4,
            pin_map={"1": "GND", "2": "VOUT", "3": "VIN", "4": "VOUT"},
            polarity_pin="1",
            body_outline_mm=(6.5, 3.5),
            courtyard_mm=(7.5, 7.6),
            datasheet_source="AMS1117-3.3 1A Fixed LDO Datasheet (JLCPCB Basic)",
            assembly_tier="basic_smt",
        ),
        PartCandidate(
            role="reg_5v_3v3",
            category="power_ic",
            mpn="SY8089AAAC",
            lcsc="C78988",
            package="SOT-23-5_L3.0-W1.7-P0.95-LS2.8-BR",
            cost_usd=0.14,
            jlcpcb_class="Extended Part",
            availability="in_stock",
            stock_qty=65000,
            vin_min_v=2.7,
            vin_max_v=5.5,
            vout_range_v=(0.6, 5.0),
            vref_v=0.6,
            regulator_topology="buck",
            efficiency=0.92,
            rated_voltage_v=6.0,
            rated_current_a=2.0,
            thermal_rja_c_w=180.0,
            max_tj_c=125.0,
            pin_count=5,
            pad_count=5,
            pin_map={"1": "EN", "2": "GND", "3": "LX", "4": "IN", "5": "FB"},
            polarity_pin="1",
            body_outline_mm=(3.0, 1.7),
            courtyard_mm=(3.5, 3.3),
            datasheet_source="Silergy SY8089A 5.5V 2A 1.5MHz Synchronous Buck Datasheet",
            assembly_tier="standard",
        ),
        PartCandidate(
            role="reg_5v_3v3",
            category="power_ic",
            mpn="TLV62569DBVR",
            lcsc="C141836",
            package="SOT-23-5_L3.0-W1.7-P0.95-LS2.8-BR",
            cost_usd=0.28,
            jlcpcb_class="Extended Part",
            availability="in_stock",
            stock_qty=40000,
            vin_min_v=2.5,
            vin_max_v=5.5,
            vout_range_v=(0.6, 5.0),
            vref_v=0.6,
            regulator_topology="buck",
            efficiency=0.93,
            rated_voltage_v=6.5,
            rated_current_a=2.0,
            thermal_rja_c_w=155.0,
            max_tj_c=150.0,
            pin_count=5,
            pad_count=5,
            pin_map={"1": "EN", "2": "GND", "3": "SW", "4": "VIN", "5": "FB"},
            polarity_pin="1",
            body_outline_mm=(3.0, 1.7),
            courtyard_mm=(3.5, 3.3),
            datasheet_source="TI SLVSD97 TLV62569 2A High-Efficiency Buck Datasheet",
            assembly_tier="standard",
        ),
        # Negative candidate: cheap 250mA LDO fails 0.45A load current derating!
        PartCandidate(
            role="reg_5v_3v3",
            category="power_ic",
            mpn="ME6217C33M5G",
            lcsc="C427602",
            package="SOT-23-5_L3.0-W1.7-P0.95-LS2.8-BR",
            cost_usd=0.025,
            jlcpcb_class="Extended Part",
            availability="in_stock",
            stock_qty=55000,
            vin_min_v=3.5,
            vin_max_v=6.5,
            vout_v=3.3,
            regulator_topology="ldo",
            rated_voltage_v=6.5,
            rated_current_a=0.25,
            thermal_rja_c_w=200.0,
            max_tj_c=125.0,
            pin_count=5,
            pad_count=5,
            pin_map={"1": "VIN", "2": "VSS", "3": "CE", "4": "NC", "5": "VOUT"},
            polarity_pin="1",
            body_outline_mm=(3.0, 1.7),
            courtyard_mm=(3.5, 3.3),
            datasheet_source="Microne ME6217C33 250mA CMOS LDO Datasheet",
            assembly_tier="standard",
        ),
        # ---- Role: cap_24v_in (24V bulk input decoupling, >=4.5uF effective under 24V DC bias) ----
        PartCandidate(
            role="cap_24v_in",
            category="capacitor",
            value="10uF/50V",
            mpn="CL31A106KBHNNNE",
            lcsc="C13585",
            package="C1206",
            cost_usd=0.032,
            jlcpcb_class="Basic Part",
            availability="in_stock",
            stock_qty=180000,
            rated_voltage_v=50.0,
            dc_bias_effective_uf=5.8,
            pin_count=2,
            pad_count=2,
            pin_map={"1": "1", "2": "2"},
            is_polarized=False,
            body_outline_mm=(3.2, 1.6),
            courtyard_mm=(4.2, 2.2),
            datasheet_source="Samsung CL31A106KBHNNNE 10uF 50V X5R 1206 DC-Bias Curve",
            assembly_tier="basic_smt",
        ),
        PartCandidate(
            role="cap_24v_in",
            category="capacitor",
            value="47uF/63V",
            mpn="RV63V47M6X8",
            lcsc="C48971005",
            package="CAP-SMD_BD6.3-L6.6-W6.6-RD",
            cost_usd=0.09,
            jlcpcb_class="Extended Part",
            availability="in_stock",
            stock_qty=14000,
            rated_voltage_v=63.0,
            dc_bias_effective_uf=42.0,
            pin_count=2,
            pad_count=2,
            pin_map={"1": "+", "2": "-"},
            polarity_pin="1:+",
            is_polarized=True,
            body_outline_mm=(6.6, 6.6),
            courtyard_mm=(7.6, 7.6),
            datasheet_source="RV63V47M6X8 47uF 63V 105C SMD Electrolytic Datasheet",
            assembly_tier="standard",
        ),
        # Negative candidate: 10uF/25V C0805 on 24V rail -> fails BOTH 2x voltage derating & DC bias!
        PartCandidate(
            role="cap_24v_in",
            category="capacitor",
            value="10uF/25V",
            mpn="CL21A106KAYNNNE",
            lcsc="C15850",
            package="C0805",
            cost_usd=0.015,
            jlcpcb_class="Basic Part",
            availability="in_stock",
            stock_qty=300000,
            rated_voltage_v=25.0,
            dc_bias_effective_uf=1.8,
            pin_count=2,
            pad_count=2,
            pin_map={"1": "1", "2": "2"},
            is_polarized=False,
            body_outline_mm=(2.0, 1.25),
            courtyard_mm=(2.9, 1.8),
            datasheet_source="Samsung CL21A106KAYNNNE 10uF 25V 0805 DC-Bias Curve",
            assembly_tier="basic_smt",
        ),
        # ---- Role: decap_3v3 (3.3V digital decoupling, qty=8) ----
        PartCandidate(
            role="decap_3v3",
            category="capacitor",
            value="100nF/50V",
            mpn="CC0603KRX7R9BB104",
            lcsc="C14663",
            package="C0603",
            cost_usd=0.004,
            jlcpcb_class="Basic Part",
            availability="in_stock",
            stock_qty=900000,
            rated_voltage_v=50.0,
            dc_bias_effective_uf=0.092,
            pin_count=2,
            pad_count=2,
            pin_map={"1": "1", "2": "2"},
            is_polarized=False,
            body_outline_mm=(1.6, 0.8),
            courtyard_mm=(2.4, 1.3),
            datasheet_source="YAGEO CC0603KRX7R9BB104 100nF 50V X7R Datasheet",
            assembly_tier="basic_smt",
        ),
        PartCandidate(
            role="decap_3v3",
            category="capacitor",
            value="100nF/16V",
            mpn="CL05B104KO5NNNC",
            lcsc="C1525",
            package="C0402",
            cost_usd=0.003,
            jlcpcb_class="Basic Part",
            availability="in_stock",
            stock_qty=850000,
            rated_voltage_v=16.0,
            dc_bias_effective_uf=0.082,
            pin_count=2,
            pad_count=2,
            pin_map={"1": "1", "2": "2"},
            is_polarized=False,
            body_outline_mm=(1.0, 0.5),
            courtyard_mm=(1.6, 0.9),
            datasheet_source="Samsung CL05B104KO5NNNC 100nF 16V X7R 0402 Datasheet",
            assembly_tier="basic_smt",
        ),
        PartCandidate(
            role="decap_3v3",
            category="capacitor",
            value="100nF/50V",
            mpn="CL21B104KBCNNNC",
            lcsc="C1710",
            package="C0805",
            cost_usd=0.006,
            jlcpcb_class="Basic Part",
            availability="in_stock",
            stock_qty=220000,
            rated_voltage_v=50.0,
            dc_bias_effective_uf=0.096,
            pin_count=2,
            pad_count=2,
            pin_map={"1": "1", "2": "2"},
            is_polarized=False,
            body_outline_mm=(2.0, 1.25),
            courtyard_mm=(2.9, 1.8),
            datasheet_source="Samsung CL21B104KBCNNNC 100nF 50V X7R 0805 Datasheet",
            assembly_tier="basic_smt",
        ),
        # ---- Role: res_pullup (10kΩ pull-ups & dividers, qty=10) ----
        PartCandidate(
            role="res_pullup",
            category="resistor",
            value="10kΩ",
            mpn="0603WAF1002T5E",
            lcsc="C25804",
            package="R0603",
            cost_usd=0.002,
            jlcpcb_class="Basic Part",
            availability="in_stock",
            stock_qty=1000000,
            rated_voltage_v=75.0,
            power_rating_w=0.10,
            pin_count=2,
            pad_count=2,
            pin_map={"1": "1", "2": "2"},
            is_polarized=False,
            body_outline_mm=(1.6, 0.8),
            courtyard_mm=(2.4, 1.3),
            datasheet_source="UNI-ROYAL 0603WAF1002T5E 10k 1% 100mW Datasheet",
            assembly_tier="basic_smt",
        ),
        PartCandidate(
            role="res_pullup",
            category="resistor",
            value="10kΩ",
            mpn="0402WGF1002TCE",
            lcsc="C25744",
            package="R0402",
            cost_usd=0.0018,
            jlcpcb_class="Basic Part",
            availability="in_stock",
            stock_qty=950000,
            rated_voltage_v=50.0,
            power_rating_w=0.0625,
            pin_count=2,
            pad_count=2,
            pin_map={"1": "1", "2": "2"},
            is_polarized=False,
            body_outline_mm=(1.0, 0.5),
            courtyard_mm=(1.6, 0.9),
            datasheet_source="UNI-ROYAL 0402WGF1002TCE 10k 1% 62.5mW Datasheet",
            assembly_tier="basic_smt",
        ),
        PartCandidate(
            role="res_pullup",
            category="resistor",
            value="10kΩ",
            mpn="0805W8F1002T5E",
            lcsc="C17414",
            package="R0805",
            cost_usd=0.003,
            jlcpcb_class="Basic Part",
            availability="in_stock",
            stock_qty=400000,
            rated_voltage_v=150.0,
            power_rating_w=0.125,
            pin_count=2,
            pad_count=2,
            pin_map={"1": "1", "2": "2"},
            is_polarized=False,
            body_outline_mm=(2.0, 1.25),
            courtyard_mm=(2.9, 1.8),
            datasheet_source="UNI-ROYAL 0805W8F1002T5E 10k 1% 125mW Datasheet",
            assembly_tier="basic_smt",
        ),
        # ---- Role: can_bus (industrial CAN / CAN-FD transceiver) ----
        PartCandidate(
            role="can_bus",
            category="bus_ic",
            mpn="SN65HVD230DR",
            lcsc="C12084",
            package="SOIC-8_L4.9-W3.9-P1.27-LS6.0-BL",
            cost_usd=0.45,
            jlcpcb_class="Extended Part",
            availability="in_stock",
            stock_qty=22000,
            rated_voltage_v=3.6,
            max_speed_mbps=1.0,
            pin_count=8,
            pad_count=8,
            pin_map={"1": "D", "2": "GND", "3": "VCC", "4": "R", "5": "VREF", "6": "CANL", "7": "CANH", "8": "RS"},
            polarity_pin="1",
            body_outline_mm=(4.9, 3.9),
            courtyard_mm=(6.5, 5.4),
            datasheet_source="TI SLOS346 SN65HVD230 3.3V CAN Transceiver Datasheet",
            assembly_tier="standard",
        ),
        PartCandidate(
            role="can_bus",
            category="bus_ic",
            mpn="TCAN1044VDRBRQ1",
            lcsc="C5215851",
            package="VSON-8_L3.0-W3.0-P0.65-BR-EP",
            cost_usd=0.72,
            jlcpcb_class="Extended Part",
            availability="in_stock",
            stock_qty=14000,
            rated_voltage_v=5.5,
            max_speed_mbps=5.0,
            pin_count=8,
            pad_count=9,
            has_exposed_pad=True,
            pin_map={
                "1": "TXD",
                "2": "GND",
                "3": "VCC",
                "4": "RXD",
                "5": "VIO",
                "6": "CANL",
                "7": "CANH",
                "8": "STB",
                "9": "EP",
            },
            polarity_pin="1",
            body_outline_mm=(3.0, 3.0),
            courtyard_mm=(3.8, 3.8),
            datasheet_source="TI SLLSF90 TCAN1044V-Q1 5Mbps CAN-FD Transceiver Datasheet",
            assembly_tier="standard",
        ),
        # ---- Role: ind_5v (24V->5V Buck power inductor) ----
        PartCandidate(
            role="ind_5v",
            category="inductor",
            value="8.2uH",
            mpn="FXL0630-8R2-M",
            lcsc="C167222",
            package="IND-SMD_L7.0-W6.6_FXL0630",
            cost_usd=0.22,
            jlcpcb_class="Extended Part",
            availability="in_stock",
            stock_qty=12000,
            rated_current_a=6.5,
            pin_count=2,
            pad_count=2,
            pin_map={"1": "1", "2": "2"},
            is_polarized=False,
            body_outline_mm=(7.0, 6.6),
            courtyard_mm=(8.0, 7.6),
            datasheet_source="FXL0630-8R2-M 8.2uH 6.5A Molded Shielded Inductor Datasheet",
            assembly_tier="standard",
        ),
        # Negative candidate: out-of-stock compact inductor -> OUT_OF_STOCK_OR_UNAVAILABLE
        PartCandidate(
            role="ind_5v",
            category="inductor",
            value="8.2uH",
            mpn="SWPA6045S8R2MT",
            lcsc="C83455",
            package="IND-SMD_L6.0-W6.0",
            cost_usd=0.14,
            jlcpcb_class="Extended Part",
            availability="out_of_stock",
            stock_qty=0,
            rated_current_a=3.5,
            pin_count=2,
            pad_count=2,
            pin_map={"1": "1", "2": "2"},
            is_polarized=False,
            body_outline_mm=(6.0, 6.0),
            courtyard_mm=(6.8, 6.8),
            datasheet_source="Sunlord SWPA6045 Shielded Power Inductor Datasheet",
            assembly_tier="standard",
        ),
    ]


def _build_industrial_daq_requirements(**overrides: Any) -> dict[str, Any]:
    req: dict[str, Any] = {
        "project_name": "industrial_24v_daq_controller",
        "ambient_temp_c": 55.0,
        "budget_usd": 6.50,
        "batch_qty": 10,
        "density_tier": "standard",
        "assembly_process": "jlcpcb_smt_standard",
        "strict_physical_verification": True,
        "roles": [
            {"role": "tvs_24v", "category": "protection", "operating_voltage_v": 24.0, "min_voltage_derating": 1.2},
            {
                "role": "diode_24v",
                "category": "diode",
                "operating_voltage_v": 24.0,
                "operating_current_a": 1.5,
                "min_voltage_derating": 2.5,  # Must survive SMBJ33CA Vc=53.3V!
            },
            {
                "role": "reg_24v_5v",
                "category": "power_ic",
                "vin_v": 24.0,
                "vout_v": 5.0,
                "operating_voltage_v": 24.0,
                "operating_current_a": 1.5,
                "min_voltage_derating": 1.25,
            },
            {
                "role": "reg_5v_3v3",
                "category": "power_ic",
                "vin_v": 5.0,
                "vout_v": 3.3,
                "operating_voltage_v": 5.0,
                "operating_current_a": 0.45,
                "min_voltage_derating": 1.15,
            },
            {
                "role": "cap_24v_in",
                "category": "capacitor",
                "operating_voltage_v": 24.0,
                "min_voltage_derating": 2.0,
                "min_effective_uf": 4.5,
            },
            {
                "role": "decap_3v3",
                "category": "capacitor",
                "operating_voltage_v": 3.3,
                "min_voltage_derating": 2.0,
                "quantity": 8,
            },
            {
                "role": "res_pullup",
                "category": "resistor",
                "operating_voltage_v": 3.3,
                "operating_power_w": 0.015,
                "quantity": 10,
            },
            {
                "role": "can_bus",
                "category": "bus_ic",
                "operating_voltage_v": 3.3,
                "min_voltage_derating": 1.05,
                "speed_mbps": 1.0,
            },
            {
                "role": "ind_5v",
                "category": "inductor",
                "operating_current_a": 2.2,
                "min_current_derating": 1.3,
            },
        ],
    }
    req.update(overrides)
    return req


# ---------------------------------------------------------------------------
# Test 1: parts_catalog.query_compatible_parts (Electrical + Package + Basic)
# ---------------------------------------------------------------------------


def test_v61_query_compatible_parts_electrical_package_derating_and_basic_first() -> None:
    # 1. 100nF capacitors on 3.3V rail (1.5x derating >= 4.95V) -> returns both 0603 (50V) and 0402 (16V)
    caps_3v3 = parts_catalog.query_compatible_parts(
        category="capacitor",
        value="100nF",
        operating_voltage_v=3.3,
        voltage_derating_factor=1.5,
    )
    lcscs_3v3 = {c["lcsc"] for c in caps_3v3}
    assert {"C14663", "C1525"}.issubset(lcscs_3v3)
    assert all(c["voltage_derating_ratio"] >= 1.5 for c in caps_3v3)

    # 2. 100nF capacitors on 24V rail (2.0x derating >= 48V) -> keeps C14663 (50V), rejects C1525 (16V)
    caps_24v = parts_catalog.query_compatible_parts(
        category="capacitor",
        value="100nF",
        operating_voltage_v=24.0,
        voltage_derating_factor=2.0,
        include_rejected=True,
    )
    assert [c["lcsc"] for c in caps_24v["compatible"]] == ["C14663"]
    rej_lcscs = {r["entry"]["lcsc"]: r["reasons"] for r in caps_24v["rejected"]}
    assert "C1525" in rej_lcscs
    assert any("VOLTAGE_DERATING_INSUFFICIENT" in msg for msg in rej_lcscs["C1525"])

    # 3. Package filtering preserves v6.0 strict R0201 guard & metric alias support
    res_0402_0603 = parts_catalog.query_compatible_parts(
        category="resistor",
        value="10k",
        packages=["1005", "R0603"],  # Metric 1005 == 0402!
        basic_only=True,
    )
    assert {r["lcsc"] for r in res_0402_0603} == {"C25744", "C25804"}
    assert parts_catalog.query_compatible_parts(category="resistor", value="10k", packages=["R0201"]) == []

    # 4. 24V TVS protection filter: Basic SMBJ33CA ranks ahead of Extended SMCJ33CA; 12V SMBJ12A rejected
    tvs_24v = parts_catalog.query_compatible_parts(
        category="protection",
        query="tvs",
        operating_voltage_v=24.0,
        voltage_derating_factor=1.2,
        include_rejected=True,
    )
    comp_tvs = [c["lcsc"] for c in tvs_24v["compatible"]]
    assert "C143164" in comp_tvs and "C356787" in comp_tvs
    assert comp_tvs.index("C143164") < comp_tvs.index("C356787")
    assert any(r["entry"]["lcsc"] == "C356757" for r in tvs_24v["rejected"])

    # 5. Backward compatibility: v6.0 standardize_part_spec R0201 negative & R0402 positive unchanged
    r0201, bound = parts_catalog.standardize_part_spec(
        {"id": "R1", "ref_prefix": "R", "footprint": "R0201", "value": "10k", "pins": {"1": "A", "2": "B"}}
    )
    assert bound is False and not r0201.get("lcsc") and r0201["part_match_status"] == "UNMATCHED_PACKAGE"


# ---------------------------------------------------------------------------
# Test 2: Physical Contract Verification (Pin/Ball, Polarity, Body, Courtyard)
# ---------------------------------------------------------------------------


def test_v61_verify_candidate_physical_contract_positive_and_negative_guards() -> None:
    # Positive 1: Real verified TPS54360DDAR matching verified_ic_pinouts.json
    tps = PartCandidate(
        mpn="TPS54360DDAR",
        lcsc="C44377",
        package="SOIC-8_L5.0-W4.0-P1.27-LS6.0-BL-EP2.0",
        category="power_ic",
        pin_count=8,
        pad_count=9,
        has_exposed_pad=True,
        pin_map={
            "1": "BOOT",
            "2": "VIN",
            "3": "EN",
            "4": "RT/CLK",
            "5": "FB",
            "6": "COMP",
            "7": "GND",
            "8": "SW",
            "9": "EP",
        },
        polarity_pin="1",
        body_outline_mm=(5.0, 4.0),
        courtyard_mm=(6.5, 5.4),
        datasheet_source="TI SLVSBK0",
    )
    v_tps = verify_candidate_physical_contract(tps)
    assert v_tps["status"] == "PASS" and v_tps["ok"] is True

    # Positive 2: Real polarized Schottky diode SS310SMA (verified Pin 1=K, Pin 2=A)
    ss310 = PartCandidate(
        mpn="SS310SMA",
        lcsc="C511856",
        package="SMA_L4.3-W2.6-LS5.0-RD",
        category="diode",
        pin_count=2,
        pad_count=2,
        pin_map={"1": "K", "2": "A"},
        polarity_pin="1:K",
        body_outline_mm=(4.3, 2.6),
        courtyard_mm=(5.5, 3.2),
        datasheet_source="SS310SMA Datasheet",
    )
    assert verify_candidate_physical_contract(ss310)["status"] == "PASS"

    # Negative 1: Missing body_outline_mm / courtyard_mm -> PENDING_VERIFICATION (never silent PASS!)
    missing_geom = copy.deepcopy(ss310)
    missing_geom.body_outline_mm = None
    missing_geom.courtyard_mm = None
    v_pend = verify_candidate_physical_contract(missing_geom)
    assert v_pend["status"] == "PENDING_VERIFICATION" and v_pend["ok"] is False
    assert v_pend["checks"]["body_outline"] == "PENDING_VERIFICATION"
    assert v_pend["checks"]["courtyard"] == "PENDING_VERIFICATION"

    # Negative 2: Pad bounding box used as body outline -> FAIL (strictly prohibited!)
    pad_bbox_cand = copy.deepcopy(ss310)
    pad_bbox_cand.body_source = "pad_bbox"
    v_padbox = verify_candidate_physical_contract(pad_bbox_cand)
    assert v_padbox["status"] == "FAIL"
    assert RejectionCode.UNVERIFIED_BODY_OUTLINE.value in v_padbox["rejection_codes"]

    # Negative 3: Shrunk Layer-48 body outline discrepancy (e.g. 7.26x7.26 vs 11.5x13.0) -> FAIL
    bga_cand = PartCandidate(
        mpn="KLMAG1JETD-B041",
        lcsc="C493026",
        package="FBGA-153_L13.0-W11.5-P0.50",
        category="memory",
        pin_count=153,
        pad_count=153,
        pin_map={"A1": "NC", "A3": "DAT0", "M6": "CLK", "M5": "CMD"},
        polarity_pin="A1",
        body_outline_mm=(13.0, 11.5),
        courtyard_mm=(13.8, 12.3),
        datasheet_source="Samsung eMMC 5.1 FBGA-153 Mechanical Drawing",
    )
    v_shrunk = verify_candidate_physical_contract(
        bga_cand,
        footprint_records={
            "KLMAG1JETD-B041": {
                "pad_count": 153,
                "actual_body_outline_mm": (7.258, 7.258),
                "balls": ["A1", "A3", "M5", "M6"],
            }
        },
    )
    assert v_shrunk["status"] == "FAIL"
    assert RejectionCode.UNVERIFIED_BODY_OUTLINE.value in v_shrunk["rejection_codes"]

    # Negative 4: BGA ball number mismatch ("Z99" missing in footprint balls) -> FAIL
    bga_bad_ball = copy.deepcopy(bga_cand)
    bga_bad_ball.pin_map["Z99"] = "DAT7"
    v_ball = verify_candidate_physical_contract(
        bga_bad_ball,
        footprint_records={
            "KLMAG1JETD-B041": {
                "pad_count": 153,
                "actual_body_outline_mm": (13.0, 11.5),
                "balls": ["A1", "A3", "M5", "M6"],
            }
        },
    )
    assert v_ball["status"] == "FAIL"
    assert RejectionCode.PIN_OR_BALL_INCOMPATIBLE.value in v_ball["rejection_codes"]

    # Negative 5: Polarity mismatch against verified datasheet pinout & footprint record -> FAIL
    bad_pol = copy.deepcopy(ss310)
    bad_pol.polarity_pin = "1:A"  # Swapped! Verified SS310SMA Pin 1 is Cathode (K)
    v_pol = verify_candidate_physical_contract(bad_pol)
    assert v_pol["status"] == "FAIL"
    assert RejectionCode.POLARITY_MISMATCH.value in v_pol["rejection_codes"]

    v_pol_fp = verify_candidate_physical_contract(
        ss310, footprint_records={"C511856": {"pad_count": 2, "polarity_pin": "2:K"}}
    )
    assert v_pol_fp["status"] == "FAIL"
    assert RejectionCode.POLARITY_MISMATCH.value in v_pol_fp["rejection_codes"]

    # Negative 6: Swapped verified IC pin (Pin 2 VIN falsely mapped as GND) -> FAIL
    swapped_tps = copy.deepcopy(tps)
    swapped_tps.pin_map["2"] = "GND"
    v_swap = verify_candidate_physical_contract(swapped_tps)
    assert v_swap["status"] == "FAIL"
    assert RejectionCode.PIN_OR_BALL_INCOMPATIBLE.value in v_swap["rejection_codes"]

    # Negative 7: Courtyard smaller than physical body -> FAIL
    tight_cy = copy.deepcopy(tps)
    tight_cy.courtyard_mm = (4.5, 3.8)
    v_cy = verify_candidate_physical_contract(tight_cy)
    assert v_cy["status"] == "FAIL"
    assert RejectionCode.COURTYARD_INVALID_OR_TOO_TIGHT.value in v_cy["rejection_codes"]

    # Negative 8: Fabricated placeholder LCSC code C99999 -> FAIL
    fake_lcsc = copy.deepcopy(ss310)
    fake_lcsc.lcsc = "C99999"
    v_fake = verify_candidate_physical_contract(fake_lcsc)
    assert v_fake["status"] == "FAIL"
    assert RejectionCode.FABRICATED_PART_NUMBER.value in v_fake["rejection_codes"]


# ---------------------------------------------------------------------------
# Test 3: Free-Selection Real Project (>=3 Distinct Architectures + Persistence)
# ---------------------------------------------------------------------------


def test_v61_free_selection_24v_industrial_daq_controller_three_architectures(tmp_path: Path) -> None:
    pool = _build_industrial_daq_catalog_pool()
    req = _build_industrial_daq_requirements()

    result = generate_part_candidates(req, pool)
    assert result.ok is True
    assert result.status == "SELECTED"
    assert result.selected is not None
    assert result.no_alternative_rationale is None

    # Must produce >= 3 genuinely distinct feasible architectures!
    assert len(result.candidates) >= 3
    sigs = [c.bom_signature() for c in result.candidates]
    assert len(set(sigs)) == len(result.candidates), "Every candidate architecture must be genuinely distinct!"

    by_profile = {c.strategy_profile: c for c in result.candidates}
    assert {"low_cost_basic_0603", "compact_high_density_0402", "high_reliability_derated"} <= set(by_profile)

    low_cost = by_profile["low_cost_basic_0603"]
    compact = by_profile["compact_high_density_0402"]
    hi_rel = by_profile["high_reliability_derated"]

    # Verify real engineering differentiation across the 3 architectures:
    assert low_cost.parts_by_role["reg_5v_3v3"].mpn == "AMS1117-3.3"
    assert low_cost.parts_by_role["decap_3v3"].package == "C0603"
    assert low_cost.parts_by_role["tvs_24v"].mpn == "SMBJ33CA"

    assert compact.parts_by_role["reg_5v_3v3"].mpn == "SY8089AAAC"
    assert compact.parts_by_role["decap_3v3"].package == "C0402"
    assert compact.parts_by_role["res_pullup"].package == "R0402"
    assert compact.parts_by_role["can_bus"].mpn == "TCAN1044VDRBRQ1"

    assert hi_rel.parts_by_role["reg_5v_3v3"].mpn == "TLV62569DBVR"
    assert hi_rel.parts_by_role["tvs_24v"].mpn == "SMCJ33CA"
    assert hi_rel.parts_by_role["diode_24v"].mpn == "SS510C"
    assert hi_rel.parts_by_role["cap_24v_in"].mpn == "RV63V47M6X8"

    # Quantitative engineering trade-offs hold in real physical units:
    assert low_cost.bom_cost_usd < hi_rel.bom_cost_usd
    assert compact.board_area_estimate_mm2 < low_cost.board_area_estimate_mm2
    assert compact.board_area_estimate_mm2 < hi_rel.board_area_estimate_mm2
    assert hi_rel.worst_thermal_tj_c is not None and low_cost.worst_thermal_tj_c is not None
    assert hi_rel.worst_thermal_tj_c < low_cost.worst_thermal_tj_c
    assert all(c.hard_constraints_passed for c in result.candidates)
    assert all(
        pv["status"] == "PASS"
        for c in result.candidates
        for pv in c.physical_verifications.values()
    )

    # Every under-rated / out-of-stock part MUST be rejected with exact reason codes (never rescued by low cost!)
    rej_by_mpn = {r.mpn: r for r in result.rejected_alternatives}
    assert RejectionCode.VOLTAGE_DERATING_INSUFFICIENT.value in rej_by_mpn["SMBJ12A"].reason_codes
    assert RejectionCode.VOLTAGE_DERATING_INSUFFICIENT.value in rej_by_mpn["SS34"].reason_codes
    assert RejectionCode.VIN_RANGE_MISMATCH.value in rej_by_mpn["SY8113BADC"].reason_codes
    assert RejectionCode.VOLTAGE_DERATING_INSUFFICIENT.value in rej_by_mpn["MP8759GD-P"].reason_codes
    assert RejectionCode.CURRENT_DERATING_INSUFFICIENT.value in rej_by_mpn["ME6217C33M5G"].reason_codes
    assert RejectionCode.VOLTAGE_DERATING_INSUFFICIENT.value in rej_by_mpn["CL21A106KAYNNNE"].reason_codes
    assert RejectionCode.DC_BIAS_CAPACITANCE_INSUFFICIENT.value in rej_by_mpn["CL21A106KAYNNNE"].reason_codes
    assert RejectionCode.OUT_OF_STOCK_OR_UNAVAILABLE.value in rej_by_mpn["SWPA6045S8R2MT"].reason_codes

    # Persist into SelectionSession and verify round-trip + legacy `update()` compatibility
    session = SelectionSession(tmp_path / "run_daq")
    saved = session.record_selection_result(result, scope="industrial_daq")
    assert saved["rev"] == 1
    assert saved["selected_architecture_id"] == result.selected.candidate_id
    assert len(session.get_candidate_matrix()) == len(result.candidates)
    assert len(session.get_physical_verifications()) >= len(result.selected.parts_by_role)
    assert len(saved["decisions"]) == len(result.selected.parts_by_role)
    assert len(saved["rejected_alternatives"]) >= 7

    # Legacy update() must remain 100% compatible without clobbering v6.1 fields
    after_legacy = session.update(
        decisions=[{"module": "mcu", "mpn": "STM32H750VBT6", "lcsc": "C404010"}],
        rejected_alternatives=[{"module": "mcu", "mpn": "STM32F103C8T6", "reason": "No Ethernet MAC"}],
    )
    assert after_legacy["rev"] == 2
    assert len(after_legacy["candidate_matrix"]) == len(result.candidates)
    assert any(d["mpn"] == "STM32H750VBT6" for d in after_legacy["decisions"])


# ---------------------------------------------------------------------------
# Test 4: Hard-Constraint Guards (Thermal, Assembly Tier, Budget, PartFactsStore)
# ---------------------------------------------------------------------------


def test_v61_derating_thermal_assembly_budget_and_part_facts_guards(tmp_path: Path) -> None:
    pool = _build_industrial_daq_catalog_pool()

    # 1. Higher 3.3V load (0.75A @ Ta=60°C) pushes AMS1117-3.3 Tj=136.5°C > 125°C -> thermally rejected!
    req_hot = _build_industrial_daq_requirements(ambient_temp_c=60.0)
    for r in req_hot["roles"]:
        if r["role"] == "reg_5v_3v3":
            r["operating_current_a"] = 0.75
    res_hot = generate_part_candidates(req_hot, pool)
    assert res_hot.ok is True
    rej_hot = {r.mpn: r for r in res_hot.rejected_alternatives}
    assert "AMS1117-3.3" in rej_hot
    assert RejectionCode.THERMAL_MARGIN_INSUFFICIENT.value in rej_hot["AMS1117-3.3"].reason_codes
    assert all(c.parts_by_role["reg_5v_3v3"].mpn in {"SY8089AAAC", "TLV62569DBVR"} for c in res_hot.candidates)

    # 2. Assembly process minimum chip size 0603 rejects 0402 parts cleanly
    req_asm = _build_industrial_daq_requirements(min_chip_size="0603")
    res_asm = generate_part_candidates(req_asm, pool)
    assert res_asm.ok is True
    rej_asm = {r.mpn: r for r in res_asm.rejected_alternatives}
    assert RejectionCode.PACKAGE_NOT_ASSEMBLABLE.value in rej_asm["CL05B104KO5NNNC"].reason_codes
    assert RejectionCode.PACKAGE_NOT_ASSEMBLABLE.value in rej_asm["0402WGF1002TCE"].reason_codes

    # 3. Budget cap too low for any valid architecture -> NO_FEASIBLE_CANDIDATE (cost never overrides derating!)
    req_tight_budget = _build_industrial_daq_requirements(budget_usd=0.80)
    res_budget = generate_part_candidates(req_tight_budget, pool)
    assert res_budget.ok is False
    assert res_budget.status == "NO_FEASIBLE_CANDIDATE"
    assert res_budget.selected is None
    assert res_budget.no_alternative_rationale and "budget" in res_budget.no_alternative_rationale.lower()
    assert any(RejectionCode.COST_OVER_BUDGET.value in r.reason_codes for r in res_budget.rejected_alternatives)

    # 4. PartFactsStore cross-project verified voltage limit overrides optimistic catalog metadata
    facts_store = PartFactsStore(tmp_path / "facts")
    facts_store.save_fact(
        {
            "mpn": "SY8089AAAC",
            "lcsc": "C78988",
            "category": "power_ic",
            "voltage_limits": "VIN 2.7V-5.5V max",
            "source_ref": "Silergy SY8089A Datasheet Table 1",
        }
    )
    req_fact = _build_industrial_daq_requirements()
    for r in req_fact["roles"]:
        if r["role"] == "reg_5v_3v3":
            r["operating_voltage_v"] = 5.0
            r["min_voltage_derating"] = 1.20  # Requires >=6.0V; stored fact caps SY8089 at 5.5V!
    res_fact = generate_part_candidates(req_fact, pool, part_facts_store=facts_store)
    rej_fact = {r.mpn: r for r in res_fact.rejected_alternatives}
    assert "SY8089AAAC" in rej_fact
    assert RejectionCode.VOLTAGE_DERATING_INSUFFICIENT.value in rej_fact["SY8089AAAC"].reason_codes
    assert "PartFactsStore" in rej_fact["SY8089AAAC"].summary


# ---------------------------------------------------------------------------
# Test 5: Honest `no_alternative_rationale` (1 feasible & 0 feasible)
# ---------------------------------------------------------------------------


def test_v61_honest_no_alternative_rationale_when_single_or_zero_feasible() -> None:
    # Case A: Exactly 1 feasible candidate survives (all others fail derating or missing body outline)
    single_pool = [
        PartCandidate(
            role="reg_24v_5v",
            category="power_ic",
            mpn="TPS54360DDAR",
            lcsc="C44377",
            package="SOIC-8_L5.0-W4.0-P1.27-LS6.0-BL-EP2.0",
            cost_usd=0.95,
            rated_voltage_v=60.0,
            rated_current_a=3.5,
            vin_min_v=4.5,
            vin_max_v=60.0,
            vout_range_v=(0.8, 58.0),
            regulator_topology="buck",
            efficiency=0.90,
            thermal_rja_c_w=42.0,
            pin_count=8,
            pad_count=9,
            has_exposed_pad=True,
            pin_map={
                "1": "BOOT",
                "2": "VIN",
                "3": "EN",
                "4": "RT/CLK",
                "5": "FB",
                "6": "COMP",
                "7": "GND",
                "8": "SW",
                "9": "EP",
            },
            polarity_pin="1",
            body_outline_mm=(5.0, 4.0),
            courtyard_mm=(6.5, 5.4),
            datasheet_source="TI SLVSBK0",
        ),
        PartCandidate(
            role="reg_24v_5v",
            category="power_ic",
            mpn="SY8113BADC",
            lcsc="C78989",
            package="TSOT-23-6_L2.9-W1.6-P0.95-LS2.8-BR",
            cost_usd=0.16,
            rated_voltage_v=18.0,
            rated_current_a=3.0,
            vin_min_v=4.5,
            vin_max_v=18.0,
            pin_count=6,
            pad_count=6,
            pin_map={"1": "BS", "2": "GND", "3": "FB", "4": "EN", "5": "IN", "6": "LX"},
            polarity_pin="1",
            body_outline_mm=(2.9, 1.6),
            courtyard_mm=(3.4, 3.2),
            datasheet_source="Silergy SY8113B",
        ),
        PartCandidate(
            role="reg_24v_5v",
            category="power_ic",
            mpn="TPS54360DDAR-UNVERIFIED",
            lcsc="C44377",
            package="SOIC-8_L5.0-W4.0-P1.27-LS6.0-BL-EP2.0",
            cost_usd=0.80,
            rated_voltage_v=60.0,
            rated_current_a=3.5,
            pin_count=8,
            pad_count=9,
            has_exposed_pad=True,
            pin_map={"1": "BOOT", "2": "VIN"},
            polarity_pin="1",
            body_outline_mm=None,  # Missing physical body outline!
            courtyard_mm=None,
            datasheet_source="TI SLVSBK0",
        ),
    ]
    req_single = {
        "roles": [
            {
                "role": "reg_24v_5v",
                "category": "power_ic",
                "vin_v": 24.0,
                "vout_v": 5.0,
                "operating_voltage_v": 24.0,
                "operating_current_a": 1.5,
            }
        ],
        "strict_physical_verification": True,
    }
    res_one = generate_part_candidates(req_single, single_pool)
    assert res_one.ok is True
    assert res_one.status == "SELECTED_NO_ALTERNATIVE"
    assert len(res_one.candidates) == 1
    assert res_one.selected is not None and res_one.selected.parts_by_role["reg_24v_5v"].mpn == "TPS54360DDAR"
    assert res_one.no_alternative_rationale is not None
    assert "Only 1 genuinely distinct feasible architecture" in res_one.no_alternative_rationale
    assert "UNVERIFIED_BODY_OUTLINE" in res_one.no_alternative_rationale

    # Case B: Zero feasible candidates -> NO_FEASIBLE_CANDIDATE with bottleneck explanation
    res_zero = generate_part_candidates(req_single, single_pool[1:])
    assert res_zero.ok is False
    assert res_zero.status == "NO_FEASIBLE_CANDIDATE"
    assert res_zero.selected is None
    assert res_zero.no_alternative_rationale is not None
    assert "reg_24v_5v" in res_zero.no_alternative_rationale


# ---------------------------------------------------------------------------
# Test 6: Full-Chain Reselection Impact (Power + Protection + Clock + Boot +
#         Interfaces + PinMux + Firmware board_pins.h + Invalidated Evidence)
# ---------------------------------------------------------------------------


def _mk_comp(
    cid: str,
    des: str,
    mpn: str,
    lcsc: str,
    fp: str,
    val: str,
    pins: dict[str, tuple[str, str]],
) -> dict[str, Any]:
    return {
        "props": {
            "Designator": des,
            "Manufacturer Part": mpn,
            "Supplier Part": lcsc,
            "FootprintName": fp,
            "Value": val,
            "Add into BOM": "yes",
        },
        "pinInfoMap": {pno: {"name": pname, "net": net} for pno, (pname, net) in pins.items()},
    }


def _build_industrial_daq_enet_baseline() -> dict[str, Any]:
    """Complete, PinMux-clean, power-graph-valid `.enet` for our 24V->5V/3.3V STM32H750 DAQ Controller."""
    comps: dict[str, Any] = {
        "j1": _mk_comp(
            "j1",
            "CN1",
            "WJ2EDGVC-5.08-02P-14-00A",
            "C8445",
            "CONN-TH_WJ2EDGVC-5.08-2P",
            "24V_IN",
            {"1": ("1", "VIN_24V_RAW"), "2": ("2", "GND")},
        ),
        "d1": _mk_comp(
            "d1",
            "D1",
            "SMBJ33CA",
            "C143164",
            "SMB_L4.6-W3.6-LS5.3-BI",
            "SMBJ33CA",
            {"1": ("1", "VIN_24V_RAW"), "2": ("2", "GND")},
        ),
        "d2": _mk_comp(
            "d2",
            "D2",
            "SS310SMA",
            "C511856",
            "SMA_L4.3-W2.6-LS5.0-RD",
            "SS310SMA",
            {"1": ("K", "VDD24V"), "2": ("A", "VIN_24V_RAW")},
        ),
        # 24V -> 5.0V TPS54360 Buck (Vref=0.8V: 52.3k / 10k -> 4.984V)
        "u1": _mk_comp(
            "u1",
            "U1",
            "TPS54360DDAR",
            "C44377",
            "SOIC-8_L5.0-W4.0-P1.27-LS6.0-BL-EP2.0",
            "TPS54360DDAR",
            {
                "1": ("BOOT", "BUCK5V_BOOT"),
                "2": ("VIN", "VDD24V"),
                "3": ("EN", "BUCK5V_EN"),
                "4": ("RT/CLK", "BUCK5V_RT"),
                "5": ("FB", "BUCK5V_FB"),
                "6": ("COMP", "BUCK5V_COMP"),
                "7": ("GND", "GND"),
                "8": ("SW", "BUCK5V_SW"),
                "9": ("EP", "GND"),
            },
        ),
        "l1": _mk_comp(
            "l1",
            "L1",
            "FXL0630-8R2-M",
            "C167222",
            "IND-SMD_L7.0-W6.6_FXL0630",
            "8.2uH",
            {"1": ("1", "BUCK5V_SW"), "2": ("2", "VCC5V")},
        ),
        "r1": _mk_comp(
            "r1",
            "R1",
            "0603WAF5232T5E",
            "C23199",
            "R0603",
            "52.3kΩ",
            {"1": ("1", "VCC5V"), "2": ("2", "BUCK5V_FB")},
        ),
        "r2": _mk_comp(
            "r2",
            "R2",
            "0603WAF1002T5E",
            "C25804",
            "R0603",
            "10kΩ",
            {"1": ("1", "BUCK5V_FB"), "2": ("2", "GND")},
        ),
        "c1": _mk_comp(
            "c1",
            "C1",
            "CL31A106KBHNNNE",
            "C13585",
            "C1206",
            "10uF/50V",
            {"1": ("1", "VDD24V"), "2": ("2", "GND")},
        ),
        "c2": _mk_comp(
            "c2",
            "C2",
            "CL21A226MAQNNNE",
            "C45783",
            "C0805",
            "22uF/25V",
            {"1": ("1", "VCC5V"), "2": ("2", "GND")},
        ),
        # 5V -> 3.3V Fixed LDO (baseline: TLV1117LV33DCYR in SOT-223)
        "u2": _mk_comp(
            "u2",
            "U2",
            "TLV1117LV33DCYR",
            "C15578",
            "SOT-223_L6.7-W3.5-P2.30-BR",
            "TLV1117LV33DCYR",
            {"1": ("ADJ/GND", "GND"), "2": ("OUT", "VDD3V3"), "3": ("IN", "VCC5V"), "4": ("OUT", "VDD3V3")},
        ),
        "c3": _mk_comp(
            "c3",
            "C3",
            "CC0603KRX7R9BB104",
            "C14663",
            "C0603",
            "100nF/50V",
            {"1": ("1", "VDD3V3"), "2": ("2", "GND")},
        ),
        # 8 MHz HSE crystal (baseline)
        "x1": _mk_comp(
            "x1",
            "X1",
            "X32258MSB4SI",
            "C2682774",
            "CRYSTAL-SMD_4P-L3.2-W2.5-BL",
            "8MHz",
            {"1": ("1", "HSE_IN"), "2": ("GND", "GND"), "3": ("3", "HSE_OUT"), "4": ("GND", "GND")},
        ),
        # MCU: STM32H750VBT6 LQFP-100 with verified pin numbers
        "u3": _mk_comp(
            "u3",
            "U3",
            "STM32H750VBT6",
            "C404010",
            "LQFP-100_L14.0-W14.0-P0.50-LS16.0-BL",
            "STM32H750VBT6",
            {
                "10": ("VSS", "GND"),
                "11": ("VDD", "VDD3V3"),
                "12": ("PH0-OSC_IN", "HSE_IN"),
                "13": ("PH1-OSC_OUT", "HSE_OUT"),
                "14": ("NRST", "MCU_NRST"),
                "24": ("PA2", "RS485_TX"),
                "25": ("PA3", "RS485_RX"),
                "48": ("VCAP", "MCU_VCAP1"),
                "72": ("PA13", "SWDIO"),
                "73": ("VCAP", "MCU_VCAP2"),
                "76": ("PA14", "SWCLK"),
                "94": ("BOOT0", "MCU_BOOT0"),
                "95": ("PB8", "CAN1_RX"),
                "96": ("PB9", "CAN1_TX"),
            },
        ),
        "c_vcap1": _mk_comp(
            "c_vcap1",
            "C4",
            "CL21B225KAFNNNE",
            "C19110",
            "C0805",
            "2.2uF/25V",
            {"1": ("1", "MCU_VCAP1"), "2": ("2", "GND")},
        ),
        "c_vcap2": _mk_comp(
            "c_vcap2",
            "C5",
            "CL21B225KAFNNNE",
            "C19110",
            "C0805",
            "2.2uF/25V",
            {"1": ("1", "MCU_VCAP2"), "2": ("2", "GND")},
        ),
        "r_boot": _mk_comp(
            "r_boot",
            "R3",
            "0603WAF1002T5E",
            "C25804",
            "R0603",
            "10kΩ",
            {"1": ("1", "MCU_BOOT0"), "2": ("2", "GND")},
        ),
        # RS-485 transceiver
        "u4": _mk_comp(
            "u4",
            "U4",
            "THVD1410DR",
            "C2671345",
            "SOIC-8_L4.9-W3.9-P1.27-LS6.0-BL",
            "THVD1410DR",
            {
                "1": ("R", "RS485_RX"),
                "2": ("RE#", "GND"),
                "3": ("DE", "VDD3V3"),
                "4": ("D", "RS485_TX"),
                "5": ("GND", "GND"),
                "6": ("A", "RS485_A"),
                "7": ("B", "RS485_B"),
                "8": ("VCC", "VDD3V3"),
            },
        ),
        # CAN transceiver (baseline: SN65HVD230DR SOIC-8)
        "u5": _mk_comp(
            "u5",
            "U5",
            "SN65HVD230DR",
            "C12084",
            "SOIC-8_L4.9-W3.9-P1.27-LS6.0-BL",
            "SN65HVD230DR",
            {
                "1": ("D", "CAN1_TX"),
                "2": ("GND", "GND"),
                "3": ("VCC", "VDD3V3"),
                "4": ("R", "CAN1_RX"),
                "5": ("VREF", "CAN_VREF"),
                "6": ("CANL", "CAN_L"),
                "7": ("CANH", "CAN_H"),
                "8": ("RS", "GND"),
            },
        ),
    }
    return {"components": comps}


def test_v61_reselection_impact_full_chain_power_pinmux_clock_protection_and_firmware(tmp_path: Path) -> None:
    before_enet = _build_industrial_daq_enet_baseline()
    fw_dir = tmp_path / "fw_before"
    hw_out = handoff.write_handoff_files(before_enet, fw_dir, project_name="industrial_daq")
    board_pins_h = Path(hw_out["files"]["board_pins_h"])
    assert board_pins_h.is_file()

    # Create post-reselection netlist (switching 3.3V reg LDO->Buck, 0603->0402 decap,
    # SMBJ->SMCJ TVS, 8MHz->25MHz XTAL, SN65HVD230->TCAN1044V, R_boot 0603->0402,
    # and remapping RS485_TX from PA2 to legal UART2_TX PD5!)
    after_enet = copy.deepcopy(before_enet)
    ac = after_enet["components"]
    ac["d1"] = _mk_comp(
        "d1",
        "D1",
        "SMCJ33CA",
        "C356787",
        "SMC_L6.9-W5.9-LS7.9-BI",
        "SMCJ33CA",
        {"1": ("1", "VIN_24V_RAW"), "2": ("2", "GND")},
    )
    ac["u2"] = _mk_comp(
        "u2",
        "U2",
        "SY8089AAAC",
        "C78988",
        "SOT-23-5_L3.0-W1.7-P0.95-LS2.8-BR",
        "SY8089AAAC",
        {"1": ("EN", "VCC5V"), "2": ("GND", "GND"), "3": ("LX", "BUCK3V3_SW"), "4": ("IN", "VCC5V"), "5": ("FB", "BUCK3V3_FB")},
    )
    ac["l2"] = _mk_comp(
        "l2",
        "L2",
        "SWPA3015S2R2MT",
        "C43389",
        "IND-SMD_L3.0-W3.0",
        "2.2uH",
        {"1": ("1", "BUCK3V3_SW"), "2": ("2", "VDD3V3")},
    )
    ac["r_fb3_top"] = _mk_comp(
        "r_fb3_top",
        "R4",
        "0402WGF4532TCE",
        "C26980",
        "R0402",
        "45.3kΩ",
        {"1": ("1", "VDD3V3"), "2": ("2", "BUCK3V3_FB")},
    )
    ac["r_fb3_bot"] = _mk_comp(
        "r_fb3_bot",
        "R5",
        "0402WGF1002TCE",
        "C25744",
        "R0402",
        "10kΩ",
        {"1": ("1", "BUCK3V3_FB"), "2": ("2", "GND")},
    )
    ac["c3"] = _mk_comp(
        "c3",
        "C3",
        "CL05B104KO5NNNC",
        "C1525",
        "C0402",
        "100nF/16V",
        {"1": ("1", "VDD3V3"), "2": ("2", "GND")},
    )
    ac["x1"] = _mk_comp(
        "x1",
        "X1",
        "X322525MOB4SI",
        "C9006",
        "CRYSTAL-SMD_4P-L3.2-W2.5-BL",
        "25MHz",
        {"1": ("OSC1", "HSE_IN"), "2": ("GND", "GND"), "3": ("OSC2", "HSE_OUT"), "4": ("GND", "GND")},
    )
    ac["r_boot"] = _mk_comp(
        "r_boot",
        "R3",
        "0402WGF1002TCE",
        "C25744",
        "R0402",
        "10kΩ",
        {"1": ("1", "MCU_BOOT0"), "2": ("2", "GND")},
    )
    ac["u5"] = _mk_comp(
        "u5",
        "U5",
        "TCAN1044VDRBRQ1",
        "C5215851",
        "VSON-8_L3.0-W3.0-P0.65-BR-EP",
        "TCAN1044VDRBRQ1",
        {
            "1": ("TXD", "CAN1_TX"),
            "2": ("GND", "GND"),
            "3": ("VCC", "VCC5V"),
            "4": ("RXD", "CAN1_RX"),
            "5": ("NC/VIO", "VDD3V3"),
            "6": ("CANL", "CAN_L"),
            "7": ("CANH", "CAN_H"),
            "8": ("STB", "GND"),
            "9": ("EP", "GND"),
        },
    )
    # Remap RS485_TX on STM32H750 from PA2 (Pin 24) to PD5 (Pin 86, legal USART2_TX!)
    del ac["u3"]["pinInfoMap"]["24"]
    ac["u3"]["pinInfoMap"]["86"] = {"name": "PD5", "net": "RS485_TX"}

    impact = analyze_reselection_impact(
        before_enet,
        after_enet,
        firmware_header_path=board_pins_h,
    )

    # All 7 engineering domains must be detected accurately!
    expected_domains = {
        "power_tree",
        "protection",
        "boot_reset_debug",
        "clock",
        "interfaces",
        "pinmux",
        "firmware",
    }
    assert expected_domains == set(impact["impacted_domains"])
    assert impact["summary"]["requires_schematic_recheck"] is True
    assert impact["summary"]["requires_pcb_relayout"] is True
    assert impact["summary"]["requires_firmware_update"] is True

    # Power tree details: LDO -> adjustable Buck (Vref=0.6V, Vout=3.32V) + C0603 -> C0402 decap
    pt = impact["domains"]["power_tree"]
    assert any(r["ref"] == "U2" for r in pt["regulators_changed"])
    assert any(f["ref"] == "U2" and f["after_vref_v"] == 0.6 for f in pt["feedback_divider_impact"])
    assert any(d.get("ref") == "C3" and d.get("after_package") == "C0402" for d in pt["decoupling_and_derating_impact"])

    # Clock details: 8MHz -> 25MHz
    clk = impact["domains"]["clock"]
    assert clk["before_hse_mhz"] == 8 and clk["after_hse_mhz"] == 25

    # PinMux details: legal remap PA2 -> PD5 passes mcu_pinmux_validator!
    pm = impact["domains"]["pinmux"]
    assert pm["before_passed"] is True
    assert pm["after_passed"] is True
    assert pm["new_errors"] == []
    assert any(d["pin"] == "86" and d["after_net"] == "RS485_TX" for d in pm["pin_diffs"])

    # Firmware contract details: detects PA2 -> PD5 pin drift + SHA-256 mismatch against old board_pins.h!
    fw = impact["domains"]["firmware"]
    assert fw["drift_detected"] is True
    assert fw["requires_board_pins_regen"] is True
    assert fw["before_spec_sha256"] != fw["after_spec_sha256"]
    assert any(
        p["macro"] == "BOARD_RS485_TX" and p["before_pin"] == "PA2" and p["after_pin"] == "PD5"
        for p in fw["affected_pins"]
    )
    fw_codes = {f["code"] for f in fw["findings"]}
    assert "PIN_NUMBER_MISMATCH" in fw_codes
    assert "PIN_CONTRACT_SHA256_MISMATCH" in fw_codes

    # Invalidated evidence covers schematic, PCB placement/DRC, power, clock, protection, PinMux & firmware
    inv = set(impact["invalidated_evidence"])
    assert {
        "BOM_AND_CPL",
        "PCB_PLACEMENT_AND_COURTYARD",
        "POWER_GRAPH_AND_DERATING",
        "SURGE_ESD_PROTECTION_AUDIT",
        "BOOT_STRAP_AND_DEBUG_CONTRACT",
        "CLOCK_TREE_AND_XTAL_LOAD_CHECK",
        "INTERFACE_TOPOLOGY_AND_SI_BUDGET",
        "MCU_PINMUX_VALIDATION",
        "FIRMWARE_PIN_CONTRACT",
    } <= inv

    # Persist reselection impact in SelectionSession and confirm reload
    sess = SelectionSession(tmp_path / "run_impact")
    saved_imp = sess.record_reselection_impact(impact, label="ldo_to_buck_and_0402_compact", before_ref="revA", after_ref="revB")
    assert saved_imp["rev"] == 1
    assert len(sess.get_reselection_impacts()) == 1
    assert sess.get_reselection_impacts()[0]["label"] == "ldo_to_buck_and_0402_compact"

    # Negative PinMux reselection test: moving RS485_TX to non-UART pin PB0 (Pin 34) MUST FAIL PinMux!
    bad_pinmux_enet = copy.deepcopy(before_enet)
    del bad_pinmux_enet["components"]["u3"]["pinInfoMap"]["24"]
    bad_pinmux_enet["components"]["u3"]["pinInfoMap"]["34"] = {"name": "PB0", "net": "RS485_TX"}
    bad_imp = analyze_reselection_impact(before_enet, bad_pinmux_enet, firmware_header_path=board_pins_h)
    assert bad_imp["summary"]["severity"] == "CRITICAL"
    assert bad_imp["domains"]["pinmux"]["after_passed"] is False
    assert any(e.get("gate") == "G7_ILLEGAL_PINMUX_AF" for e in bad_imp["domains"]["pinmux"]["new_errors"])

    # ArchitectureCandidate-to-ArchitectureCandidate diff works even before full `.enet` authoring!
    pool = _build_industrial_daq_catalog_pool()
    sel_res = generate_part_candidates(_build_industrial_daq_requirements(), pool)
    arch_by_prof: dict[str, ArchitectureCandidate] = {c.strategy_profile: c for c in sel_res.candidates}
    arch_impact = analyze_reselection_impact(
        arch_by_prof["low_cost_basic_0603"],
        arch_by_prof["compact_high_density_0402"],
    )
    assert "power_tree" in arch_impact["impacted_domains"]
    assert "protection" in arch_impact["impacted_domains"]
    assert "interfaces" in arch_impact["impacted_domains"]
    assert "POWER_GRAPH_AND_DERATING" in arch_impact["invalidated_evidence"]
    assert "PCB_PLACEMENT_AND_COURTYARD" in arch_impact["invalidated_evidence"]


def test_v61_reselection_mcu_model_downgrade_and_priority_ranking() -> None:
    # 1. Priority ranking switches selected architecture cleanly among feasible options
    pool = _build_industrial_daq_catalog_pool()
    res_cost = generate_part_candidates(_build_industrial_daq_requirements(priority="cost"), pool)
    res_compact = generate_part_candidates(_build_industrial_daq_requirements(priority="compact"), pool)
    res_rel = generate_part_candidates(_build_industrial_daq_requirements(priority="reliability"), pool)
    assert res_cost.selected is not None and res_cost.selected.strategy_profile == "low_cost_basic_0603"
    assert res_compact.selected is not None and res_compact.selected.strategy_profile == "compact_high_density_0402"
    assert res_rel.selected is not None and res_rel.selected.strategy_profile == "high_reliability_derated"

    # 2. Automatic role synthesis from `power_rails` + `interfaces` (without explicit `roles`)
    auto_req = {
        "ambient_temp_c": 55.0,
        "power_rails": [{"name": "5V_TO_3V3", "vin_v": 5.0, "vout_v": 3.3, "load_current_a": 0.45}],
        "interfaces": [{"name": "CAN", "protocol": "can", "speed_mbps": 1.0, "voltage_v": 3.3}],
    }
    auto_pool = [
        copy.deepcopy(p)
        for p in pool
        if p.role in {"reg_5v_3v3", "can_bus"}
    ]
    for p in auto_pool:
        p.role = ""  # Force category-based matching against auto-synthesized roles
    res_auto = generate_part_candidates(auto_req, auto_pool)
    assert res_auto.ok is True and len(res_auto.candidates) >= 2
    assert set(res_auto.selected.parts_by_role.keys()) == {"reg_5v_to_3v3", "iface_can"}

    # 3. `mcu_model` downgrade check: board with LAN8720A RMII PHY downgraded to STM32F103C8T6
    eth_enet = _build_industrial_daq_enet_baseline()
    eth_enet["components"]["u_phy"] = _mk_comp(
        "u_phy",
        "U6",
        "LAN8720A-CP-TR",
        "C45223",
        "QFN-24_L4.0-W4.0-P0.50-BL-EP2.6",
        "LAN8720A-CP-TR",
        {"1": ("VDD2A", "VDD3V3"), "19": ("VDD1A", "VDD3V3"), "25": ("EP", "GND")},
    )
    downgrade_imp = analyze_reselection_impact(eth_enet, eth_enet, mcu_model="STM32F103C8T6")
    assert downgrade_imp["summary"]["severity"] == "CRITICAL"
    assert downgrade_imp["domains"]["pinmux"]["after_passed"] is False
    assert any(
        e.get("gate") == "G7_MCU_MISSING_PERIPHERAL"
        for e in downgrade_imp["domains"]["pinmux"]["new_errors"]
    )
    assert downgrade_imp["domains"]["boot_reset_debug"]["impacted"] is True
    assert downgrade_imp["domains"]["firmware"]["impacted"] is True
    assert "MCU_PINMUX_VALIDATION" in downgrade_imp["invalidated_evidence"]
    assert "FIRMWARE_PIN_CONTRACT" in downgrade_imp["invalidated_evidence"]

