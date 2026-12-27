"""Comprehensive tests for Track B (v5.2): Modern High-Density Parts Tier, Batched Live LCSC Discovery,
RK3588/STM32H743-176/Verified-SYS_LIB PinMux & Physics Solvers, and 7 Flagship Schematic Fixes.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from agent_eda_flow import (
    carbon_decomposer,
    carbon_topologies,
    cli,
    eda_client_bridge,
    mcu_pinmux_validator,
    parts_catalog,
    physics_solver,
    sch_builder,
    sch_topology_layout,
)
from agent_eda_flow.eprj3_parser import load_project_docs, parse_pcb_from_docs

# ---------------------------------------------------------------------------
# 1. Curated Modern Commercial High-Density Parts Catalog
# ---------------------------------------------------------------------------


def test_v52_modern_compact_parts_catalog_integrity() -> None:
    cat = parts_catalog.load_standard_parts()
    parts = cat.get("parts") or []
    lcsc_list = [str(p.get("lcsc") or "").strip().upper() for p in parts if str(p.get("lcsc") or "").strip()]
    assert len(lcsc_list) == len(set(lcsc_list)), "Duplicate non-empty LCSC codes found in standard_parts.json"
    assert "C72041" not in lcsc_list, "Discontinued C72041 must not exist in standard_parts.json"

    by_lcsc = {str(p.get("lcsc") or "").strip().upper(): p for p in parts if p.get("lcsc")}
    required_modern_codes = [
        # 0402 resistors & caps
        "C25105", "C25120", "C25094", "C25884", "C24289",
        "C1525", "C52923", "C15525", "C307443", "C1555",
        # Modern ESD & protection
        "C5350875", "C2687116", "C252436", "C384887", "C15771", "C32677", "C143164", "C356757",
        # Modern compact crystals & XO
        "C15643", "C9006", "C32346", "C1986396", "C390511",
        # Modern compact power & PMICs
        "C78988", "C141836", "C78989", "C43590", "C500419", "C44377",
        "C24833806", "C5156483", "C6054592", "C23380874", "C34771", "C43389", "C14709",
        # Modern sleek I/O & storage
        "C165948", "C709359", "C54570367", "C12074", "C54408", "C91145",
        "C97521", "C2763561", "C2846043", "C717681", "C3013605", "C365736", "C49234124",
        "C72043", "C2286",
    ]
    missing = [c for c in required_modern_codes if c not in by_lcsc]
    assert not missing, f"Missing required v5.2 modern commercial C-codes: {missing}"

    for code in required_modern_codes:
        tier = by_lcsc[code].get("density_tier")
        assert tier in {"compact", "commercial"}, f"{code} missing density_tier metadata: {by_lcsc[code]}"

    basic_count = sum(1 for p in parts if p.get("basic"))
    assert basic_count >= 79, f"Backward-compatible basic_part_count regressed: {basic_count}"

    # Verify package_filter and basic_only filtering in lcsc_search_parts
    res_0402 = eda_client_bridge.lcsc_search_parts("10k", package_filter="0402", basic_only=True, limit=10)
    assert res_0402["ok"] and res_0402["count"] >= 1
    assert all("0402" in str(it.get("footprint") or "").upper() and it.get("basic") for it in res_0402["items"])

    res_dfn = eda_client_bridge.lcsc_search_parts("ESD", package_filter="DFN", limit=10)
    assert res_dfn["ok"] and any(it.get("lcsc") == "C5350875" for it in res_dfn["items"])


# ---------------------------------------------------------------------------
# 2. Batched Live LCSC Discovery, Stale Snapshot Bypass & CLI Wiring
# ---------------------------------------------------------------------------


def test_v52_batched_live_lcsc_pins_single_session_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    hyd_cache = tmp_path / "hydrated_pinouts.json"
    geo_cache = tmp_path / "geo_cache.json"
    pins_cache = tmp_path / "pins_cache.json"

    monkeypatch.setattr(eda_client_bridge, "get_live_jlc_bridge", lambda: None)
    monkeypatch.setattr(eda_client_bridge, "_pins_cache_path", lambda: pins_cache)
    monkeypatch.setattr(eda_client_bridge, "get_hydrated_pinouts_cache_path", lambda cache_path=None: hyd_cache)
    monkeypatch.setattr(eda_client_bridge, "get_syslib_geo_cache_path", lambda geo_cache_path=None: geo_cache)

    calls: list[list[str]] = []

    def _fake_batch_fetch(idents: list[str], *, timeout_ms: int = 120_000) -> dict[str, dict[str, Any]]:
        calls.append(list(idents))
        return {
            "C43590": {
                "name": "TPS62130RGTR",
                "manufacturerPart": "TPS62130RGTR",
                "supplierId": "C43590",
                "footprintName": "QFN-16_L3.0-W3.0-P0.50-TL-EP1.7",
                "symbol": {
                    "pins": [{"pinNumber": str(i), "pinName": f"P{i}", "side": "left"} for i in range(1, 17)]
                },
                "footprint": {
                    "pads": [{"padNumber": str(i), "x": i * 20.0, "y": 0.0, "width": 12.0, "height": 20.0} for i in range(1, 17)]
                },
            },
            "C500419": {
                "name": "MP8759GD-P",
                "manufacturerPart": "MP8759GD-P",
                "supplierId": "C500419",
                "footprintName": "QFN-12_L3.0-W2.0-P0.50-TL",
                "symbol": {
                    "pins": [{"pinNumber": str(i), "pinName": f"PIN{i}", "side": "left"} for i in range(1, 13)]
                },
                "footprint": {
                    "pads": [{"padNumber": str(i), "x": i * 20.0, "y": 0.0, "width": 12.0, "height": 20.0} for i in range(1, 13)]
                },
            },
            "C404010": {"error": "simulated single-item live miss"},
            "C99999999": {"error": "not found"},
        }

    monkeypatch.setattr(eda_client_bridge, "_fetch_syslib_devices_multipart_batch_live", _fake_batch_fetch)

    res = eda_client_bridge.lcsc_get_pins_batch(
        ["C43590", "C500419", "C404010", "C99999999"],
        live=True,
        cache_path=hyd_cache,
        geo_cache_path=geo_cache,
    )
    assert res["ok"] is True
    assert res["session_count"] == 1
    assert len(calls) == 1, "All batch identifiers must be resolved in ONE bridge session"
    assert res["resolved_count"] == 3
    assert res["failed_count"] == 1
    assert res["by_code"]["C43590"]["pin_count"] == 16
    assert res["by_code"]["C500419"]["pin_count"] == 12
    # Graceful per-item fallback to verified offline snapshot for C404010 (STM32H750VBT6)
    assert res["by_code"]["C404010"]["ok"] is True
    assert res["by_code"]["C404010"]["source"] == "verified_sys_lib_snapshot_fallback"
    assert res["by_code"]["C99999999"]["ok"] is False

    # S1 PP-NEW-13: explicit live=True in lcsc_get_pins must bypass stale hydrated snapshot!
    stale_dev = {
        "mpn": "TPS62130RGTR",
        "aliases": ["TPS62130RGTR"],
        "lcsc": "C43590",
        "footprintName": "STALE_FP",
        "pins": [{"num": "1", "name": "STALE_1", "side": "left"}, {"num": "2", "name": "STALE_2", "side": "right"}],
        "pads": [["1", 0, 0, 12, 20], ["2", 20, 0, 12, 20]],
        "outline": [-20, -20, 40, 20],
        "source": "easyeda_sys_lib_live_hydrated",
    }
    eda_client_bridge.save_hydrated_device_pinout(stale_dev, cache_path=hyd_cache)

    off_res = eda_client_bridge.lcsc_get_pins("C43590", live=False)
    assert off_res["pin_count"] == 2 and off_res["pins"][0]["name"] == "STALE_1"

    monkeypatch.setattr(
        eda_client_bridge,
        "_fetch_syslib_device_multipart_live",
        lambda ident, timeout_ms=90_000: _fake_batch_fetch([ident])[ident],
    )
    live_res = eda_client_bridge.lcsc_get_pins("C43590", live=True)
    assert live_res["ok"] is True
    assert live_res["source"] == "easyeda_sys_lib_live"
    assert live_res["pin_count"] == 16


def test_v52_batched_parts_search_and_cli_flags(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(eda_client_bridge, "get_live_jlc_bridge", lambda: None)
    search_calls: list[list[str]] = []

    def _fake_search_batch(queries: list[str], *, limit: int = 12, timeout_ms: int = 120_000) -> dict[str, list[dict[str, Any]]]:
        search_calls.append(list(queries))
        return {
            "TPS62130": [
                {
                    "supplierId": "C43590",
                    "manufacturerPart": "TPS62130RGTR",
                    "footprintName": "QFN-16_L3.0-W3.0-P0.50-TL-EP1.7",
                    "description": "3A Buck QFN-16",
                },
                {
                    "supplierId": "C111111",
                    "manufacturerPart": "TPS62130-DIP-MOCK",
                    "footprintName": "DIP-16",
                    "description": "Mock DIP",
                },
            ],
            "ESD5304D": [
                {
                    "supplierId": "C5350875",
                    "manufacturerPart": "ESD5304D",
                    "footprintName": "DFN2510-10_L2.5-W1.0-P0.50-BL",
                    "description": "DFN2510 ESD",
                }
            ],
        }

    monkeypatch.setattr(eda_client_bridge, "_search_syslib_parts_batch_live", _fake_search_batch)

    bres = eda_client_bridge.lcsc_search_parts_batch(
        ["TPS62130", "ESD5304D"],
        live=True,
        package_filter="QFN,DFN",
        limit=5,
    )
    assert bres["ok"] is True
    assert bres["session_count"] == 1
    assert len(search_calls) == 1
    assert all("QFN" in str(it.get("footprint") or "").upper() for it in bres["by_query"]["TPS62130"]["items"])
    assert all("DFN" in str(it.get("footprint") or "").upper() for it in bres["by_query"]["ESD5304D"]["items"])

    # CLI `parts --batch --package --limit`
    rc = cli.main(["parts", "--batch", "100nF,TPS62130", "--package", "0402,QFN", "--limit", "3"])
    assert rc == 0
    out_parts = json.loads(capsys.readouterr().out)
    assert out_parts["ok"] is True and out_parts["count"] == 2
    assert len(out_parts["by_query"]["100nF"]["items"]) <= 3

    # CLI `lcsc-pins --batch`
    rc2 = cli.main(["lcsc-pins", "--batch", "C404010,C25105"])
    assert rc2 == 0
    out_pins = json.loads(capsys.readouterr().out)
    assert out_pins["ok"] is True and out_pins["resolved_count"] == 2

    # CLI `pcb-place --density` forwards safely both WITH and WITHOUT `density_mode` in signature
    captured_with_dm: dict[str, Any] = {}

    def _explicit_place_with_dm(
        path: Path,
        *,
        out_path: Path | None = None,
        seed: int = 42,
        auto_resize_board: bool = False,
        board_plan: Any = None,
        auto_plan: bool = False,
        corner_radius_mil: float = 0.0,
        compact: bool = False,
        dual_side: bool = False,
        single_side: bool = False,
        decongest: bool = False,
        allow_nudge_anchors: bool = False,
        density_mode: str = "standard",
    ) -> dict[str, Any]:
        captured_with_dm["density_mode"] = density_mode
        captured_with_dm["compact"] = compact
        return {"ok": True}

    monkeypatch.setattr(cli, "run_pcb_place_file", _explicit_place_with_dm)
    assert cli.main(["pcb-place", "--legacy-auto", "--path", str(tmp_path), "--density", "commercial"]) == 0
    capsys.readouterr()
    assert captured_with_dm["density_mode"] == "commercial"

    captured_legacy: dict[str, Any] = {}

    def _legacy_place_no_dm(
        path: Path,
        *,
        out_path: Path | None = None,
        seed: int = 42,
        auto_resize_board: bool = False,
        board_plan: Any = None,
        auto_plan: bool = False,
        corner_radius_mil: float = 0.0,
        compact: bool = False,
        dual_side: bool = False,
        single_side: bool = False,
        decongest: bool = False,
        allow_nudge_anchors: bool = False,
    ) -> dict[str, Any]:
        captured_legacy["compact"] = compact
        return {"ok": True}

    monkeypatch.setattr(cli, "run_pcb_place_file", _legacy_place_no_dm)
    assert cli.main(["pcb-place", "--legacy-auto", "--path", str(tmp_path), "--density", "compact"]) == 0
    capsys.readouterr()
    assert captured_legacy["compact"] is True


# ---------------------------------------------------------------------------
# 3. Unshackled Flagship SoC PinMux Validator & Modern Physics Solver
# ---------------------------------------------------------------------------


def test_v52_rk3588_stm32h743_176_and_verified_syslib_soc_pinmux() -> None:
    # A. RK3588 clean power domains + clocks + boot -> PASS
    rk_pins: dict[str, dict[str, str]] = {
        "A1": {"name": "VDD_CPU_BIG0_1", "net": "VDD_CPU_BIG0"},
        "A2": {"name": "VDD_CPU_BIG1_1", "net": "VDD_CPU_BIG1"},
        "A3": {"name": "VDD_GPU_1", "net": "VDD_GPU"},
        "A4": {"name": "VDD_NPU_1", "net": "VDD_NPU"},
        "A5": {"name": "VDD_LOG_1", "net": "VDD_LOG"},
        "A6": {"name": "VDD_DDR_1", "net": "VDD_DDR"},
        "A7": {"name": "OSC_24M_IN", "net": "OSC_24M_IN"},
        "A8": {"name": "CLK_32K_IN", "net": "CLK_32K_IN"},
        "A9": {"name": "NPOR_u", "net": "PMIC_RESET_L"},
        "A10": {"name": "FSPI_CLK_M0", "net": "FSPI_CLK"},
        "A11": {"name": "VSS_1", "net": "GND"},
    }
    for i in range(12, 24):
        rk_pins[f"B{i}"] = {"name": f"GPIO0_A{i % 8}", "net": f"SIG_{i}"}

    rk_enet = {
        "components": {
            "u1": {
                "props": {
                    "Designator": "U1",
                    "Manufacturer Part": "RK3588",
                    "Supplier Part": "C5149927",
                    "Footprint": "FCBGA-1088",
                },
                "pinInfoMap": rk_pins,
            }
        }
    }
    rk_res = mcu_pinmux_validator.validate_mcu_and_board_pinmux(rk_enet)
    assert rk_res["passed"] is True, rk_res
    assert any(m["family"] == "RK3588" for m in rk_res["checked_mcus"])

    # RK3588 core overvoltage fault detection (5V on VDD_CPU_BIG0)
    rk_bad = json.loads(json.dumps(rk_enet))
    rk_bad["components"]["u1"]["pinInfoMap"]["A1"]["net"] = "VCC5V"
    rk_bad_res = mcu_pinmux_validator.validate_mcu_and_board_pinmux(rk_bad)
    assert rk_bad_res["passed"] is False
    assert any(e["gate"] == "G7_RK3588_CORE_OVERVOLTAGE" for e in rk_bad_res["errors"])

    # B. STM32H743 LQFP-176 complete FMC Bank 1 (PH2/PH3/PH5) & VCAP1(81)/VCAP2(125)
    h7_enet = {
        "components": {
            "u1": {
                "props": {
                    "Designator": "U1",
                    "Manufacturer Part": "STM32H743IIT6",
                    "Supplier Part": "C89597",
                    "Footprint": "LQFP-176_L24.0-W24.0-P0.50",
                },
                "pinInfoMap": {
                    "43": {"name": "PH2", "net": "FMC_SDCKE0"},
                    "44": {"name": "PH3", "net": "FMC_SDNE0"},
                    "46": {"name": "PH5", "net": "FMC_SDNWE"},
                    "81": {"name": "VCAP1", "net": "VCAP1"},
                    "125": {"name": "VCAP2", "net": "VCAP2"},
                    "32": {"name": "VDD", "net": "VDD3V3"},
                    "31": {"name": "VSS", "net": "GND"},
                },
            },
            "c1": {
                "props": {"Designator": "C1", "Value": "2.2uF", "Manufacturer Part": "CL05A225MP5NSNC"},
                "pinInfoMap": {"1": {"name": "1", "net": "VCAP1"}, "2": {"name": "2", "net": "GND"}},
            },
            "c2": {
                "props": {"Designator": "C2", "Value": "2.2uF", "Manufacturer Part": "CL05A225MP5NSNC"},
                "pinInfoMap": {"1": {"name": "1", "net": "VCAP2"}, "2": {"name": "2", "net": "GND"}},
            },
        }
    }
    h7_res = mcu_pinmux_validator.validate_mcu_and_board_pinmux(h7_enet)
    assert h7_res["passed"] is True, h7_res
    assert h7_res["checked_mcus"][0]["max_pins"] == 176

    # C. Verified SYS_LIB SoC/FPGA (Zynq-7020 / K230D) emits info notice instead of hard-fail
    zynq_pins = {f"A{i}": {"name": f"IO_L{i}P_T0_34", "net": f"PL_IO_{i}"} for i in range(1, 21)}
    zynq_enet = {
        "components": {
            "u1": {
                "props": {
                    "Designator": "U1",
                    "Manufacturer Part": "XC7Z020-2CLG400I",
                    "Supplier Part": "C134785",
                    "Footprint": "CLG400",
                },
                "pinInfoMap": zynq_pins,
            }
        }
    }
    zynq_res = mcu_pinmux_validator.validate_mcu_and_board_pinmux(zynq_enet)
    assert zynq_res["passed"] is True, zynq_res
    assert any(w["gate"] == "G7_SYSLIB_SOC_COVERAGE_NOTICE" and w["severity"] == "info" for w in zynq_res["warnings"])

    # Unverified 1-pin mock SoC without LCSC still hard-fails G7_UNSUPPORTED_MCU_UNCOVERED
    unver_enet = {
        "components": {
            "u1": {
                "props": {"Designator": "U1", "Manufacturer Part": "RP2040", "Footprint": "QFN-56"},
                "pinInfoMap": {"1": {"name": "IOVDD", "net": "VDD3V3"}},
            }
        }
    }
    unver_res = mcu_pinmux_validator.validate_mcu_and_board_pinmux(unver_enet)
    assert unver_res["passed"] is False
    assert any(e["gate"] == "G7_UNSUPPORTED_MCU_UNCOVERED" for e in unver_res["errors"])


def test_v52_physics_solver_modern_flagship_regulators_and_pmic() -> None:
    enet = {
        "components": {
            # 1. TPS62130 (Vref=0.80V): 100k / 32k -> 0.80 * (1 + 100/32) = 3.30V
            "u_tps": {
                "props": {"Designator": "U1", "Manufacturer Part": "TPS62130RGTR", "Value": "TPS62130"},
                "pinInfoMap": {
                    "1": {"name": "SW", "net": "SW_3V3"},
                    "5": {"name": "FB", "net": "FB_3V3"},
                    "11": {"name": "PVIN", "net": "VIN_12V"},
                    "15": {"name": "GND", "net": "GND"},
                },
            },
            "r_tps_top": {
                "props": {"Designator": "R1", "Value": "100k"},
                "pinInfoMap": {"1": {"name": "1", "net": "VDD3V3"}, "2": {"name": "2", "net": "FB_3V3"}},
            },
            "r_tps_bot": {
                "props": {"Designator": "R2", "Value": "32k"},
                "pinInfoMap": {"1": {"name": "1", "net": "FB_3V3"}, "2": {"name": "2", "net": "GND"}},
            },
            # 2. MP8759 (Vref=0.60V): 73.2k / 10k -> 0.60 * 8.32 = 4.992V (~5V)
            "u_mp": {
                "props": {"Designator": "U2", "Manufacturer Part": "MP8759GD-P", "Value": "MP8759"},
                "pinInfoMap": {
                    "1": {"name": "SW", "net": "SW_5V"},
                    "4": {"name": "FB", "net": "FB_5V"},
                    "2": {"name": "VIN", "net": "VIN_12V"},
                    "3": {"name": "GND", "net": "GND"},
                },
            },
            "r_mp_top": {
                "props": {"Designator": "R3", "Value": "73.2k"},
                "pinInfoMap": {"1": {"name": "1", "net": "VCC5V"}, "2": {"name": "2", "net": "FB_5V"}},
            },
            "r_mp_bot": {
                "props": {"Designator": "R4", "Value": "10k"},
                "pinInfoMap": {"1": {"name": "1", "net": "FB_5V"}, "2": {"name": "2", "net": "GND"}},
            },
            # 3. SY8113 (Vref=0.60V): 20k / 10k -> 1.80V
            "u_sy": {
                "props": {"Designator": "U3", "Manufacturer Part": "SY8113BADC", "Value": "SY8113B"},
                "pinInfoMap": {
                    "2": {"name": "GND", "net": "GND"},
                    "3": {"name": "FB", "net": "FB_1V8"},
                    "5": {"name": "IN", "net": "VCC5V"},
                    "6": {"name": "LX", "net": "LX_1V8"},
                },
            },
            "r_sy_top": {
                "props": {"Designator": "R5", "Value": "20k"},
                "pinInfoMap": {"1": {"name": "1", "net": "VDD1V8"}, "2": {"name": "2", "net": "FB_1V8"}},
            },
            "r_sy_bot": {
                "props": {"Designator": "R6", "Value": "10k"},
                "pinInfoMap": {"1": {"name": "1", "net": "FB_1V8"}, "2": {"name": "2", "net": "GND"}},
            },
            # 4. LP5907MFX-3.3 fixed LDO
            "u_lp": {
                "props": {"Designator": "U4", "Manufacturer Part": "LP5907MFX-3.3", "Value": "LP5907MFX-3.3"},
                "pinInfoMap": {
                    "1": {"name": "IN", "net": "VCC5V"},
                    "2": {"name": "GND", "net": "GND"},
                    "3": {"name": "EN", "net": "VCC5V"},
                    "5": {"name": "OUT", "net": "VDDA_3V3"},
                },
            },
            # 5. LM27762 dual +/-5V charge-pump LDO (+1.20V -> +5.0V, -1.22V -> -5.0V)
            "u_lm": {
                "props": {"Designator": "U5", "Manufacturer Part": "LM27762DSSR", "Value": "LM27762"},
                "pinInfoMap": {
                    "1": {"name": "VIN", "net": "VCC5V"},
                    "2": {"name": "OUT+", "net": "AVDD_5V"},
                    "3": {"name": "FB+", "net": "LM_FBP"},
                    "4": {"name": "OUT-", "net": "AVEE_5V"},
                    "5": {"name": "FB-", "net": "LM_FBN"},
                    "6": {"name": "GND", "net": "GND"},
                },
            },
            "r_lm_pt": {
                "props": {"Designator": "R7", "Value": "31.6k"},
                "pinInfoMap": {"1": {"name": "1", "net": "AVDD_5V"}, "2": {"name": "2", "net": "LM_FBP"}},
            },
            "r_lm_pb": {
                "props": {"Designator": "R8", "Value": "10k"},
                "pinInfoMap": {"1": {"name": "1", "net": "LM_FBP"}, "2": {"name": "2", "net": "GND"}},
            },
            "r_lm_nt": {
                "props": {"Designator": "R9", "Value": "31k"},
                "pinInfoMap": {"1": {"name": "1", "net": "AVEE_5V"}, "2": {"name": "2", "net": "LM_FBN"}},
            },
            "r_lm_nb": {
                "props": {"Designator": "R10", "Value": "10k"},
                "pinInfoMap": {"1": {"name": "1", "net": "LM_FBN"}, "2": {"name": "2", "net": "GND"}},
            },
            # 6. TPS51200 DDR VTT termination LDO (VDDQ 1.2V -> VTT 0.6V)
            "u_vtt": {
                "props": {"Designator": "U6", "Manufacturer Part": "TPS51200DRCR", "Value": "TPS51200"},
                "pinInfoMap": {
                    "1": {"name": "REFIN", "net": "DDR_VREF_0V6"},
                    "2": {"name": "VLDOIN", "net": "VDD_1V2"},
                    "3": {"name": "VO", "net": "VTT_0V6"},
                    "4": {"name": "PGND", "net": "GND"},
                    "5": {"name": "VOSNS", "net": "VTT_0V6"},
                    "10": {"name": "VIN", "net": "VDD3V3"},
                },
            },
            "r_vtt_t": {
                "props": {"Designator": "R11", "Value": "10k"},
                "pinInfoMap": {"1": {"name": "1", "net": "VDD_1V2"}, "2": {"name": "2", "net": "DDR_VREF_0V6"}},
            },
            "r_vtt_b": {
                "props": {"Designator": "R12", "Value": "10k"},
                "pinInfoMap": {"1": {"name": "1", "net": "DDR_VREF_0V6"}, "2": {"name": "2", "net": "GND"}},
            },
            # 7. RK806-1 multi-buck/LDO PMIC
            "u_pmic": {
                "props": {"Designator": "U7", "Manufacturer Part": "RK806-1", "Value": "RK806-1"},
                "pinInfoMap": {
                    "1": {"name": "SW1", "net": "PMIC_SW1"},
                    "2": {"name": "FB1", "net": "VDD_CPU_BIG0"},
                    "3": {"name": "PLDO1", "net": "VDD_1V8_PMIC"},
                    "4": {"name": "GND", "net": "GND"},
                },
            },
            "l_pmic": {
                "props": {"Designator": "L1", "Value": "0.47uH"},
                "pinInfoMap": {"1": {"name": "1", "net": "PMIC_SW1"}, "2": {"name": "2", "net": "VDD_CPU_BIG0"}},
            },
        }
    }

    res = physics_solver.solve_schematic_physics(enet)
    assert res["passed"] is True, res
    regs = {r["ic"]: r for r in res["regulators"]}
    assert abs(regs["U1"]["computed_vout_v"] - 3.3) < 0.05
    assert abs(regs["U2"]["computed_vout_v"] - 5.0) < 0.05
    assert abs(regs["U3"]["computed_vout_v"] - 1.8) < 0.05
    assert abs(regs["U4"]["computed_vout_v"] - 3.3) < 0.01
    u5_regs = [r for r in res["regulators"] if r["ic"] == "U5"]
    assert len(u5_regs) == 2
    assert any(abs(r["computed_vout_v"] - 5.0) < 0.1 for r in u5_regs)
    assert any(abs(r["computed_vout_v"] + 5.0) < 0.1 for r in u5_regs)
    assert abs(regs["U6"]["computed_vout_v"] - 0.6) < 0.02
    assert regs["U7"]["status"] == "ok" and "VDD_CPU_BIG0" in regs["U7"]["rails"]


# ---------------------------------------------------------------------------
# 4. All 7 Flagship Schematic Fixes
# ---------------------------------------------------------------------------


def test_v52_sch_builder_layers_named_nets_and_preserve_pin_order(tmp_path: Path) -> None:
    # A. Top-level pcb_layers / stackup resolution (S5 PP-02)
    assert sch_builder._resolve_board_layers_and_stackup({"pcb_layers": 6}) == (6, "JLC06161H-3313")
    assert sch_builder._resolve_board_layers_and_stackup({"stackup": "JLC08161H-3313"}) == (8, "JLC08161H-3313")
    assert sch_builder._resolve_board_layers_and_stackup({"board": {"layers": 6, "stackup": "JLC06161H-7628"}}) == (
        6,
        "JLC06161H-7628",
    )

    # B. Full schematic build checking: (1) top-level pcb_layers=6 -> 6L PCB + 0402 default,
    #    (2) intra-block named nets preserved as native ATTR key="NET" (S3 P1-7),
    #    (3) schematic_units preserve_pin_order=true preserves non-monotonic numeric pin order (S5 PP-10)
    caller_pin_order = ["42", "43", "11", "12", "5", "6"]
    u1_pin_defs = {
        "42": "FMC_D14",
        "43": "FMC_D15",
        "11": "FMC_A0",
        "12": "FMC_A1",
        "5": "USB_DP",
        "6": "USB_DM",
        "1": "VDD3V3",
        "2": "GND",
    }
    u1_pads = [[int(k), i * 25.0, 0.0, 14.0, 24.0] for i, k in enumerate(u1_pin_defs)]
    spec = {
        "board_name": "v52_flagship_test",
        "preset": "carbon-a4",
        "pcb_layers": 6,
        "stackup": "JLC06161H-3313",
        "diff_pairs": [["USB_DP", "USB_DM"]],
        "power_nets": ["BUCK_SW_3V3"],
        "rf_nets": ["RF_ANT_50R"],
        "sheets": ["01_Core"],
        "blocks": [
            {"title": "Core_And_USB", "sheet": 1, "parts": ["U1", "R1", "R2", "R3", "R4"], "decompose": False},
        ],
        "schematic_units": {
            "U1": [
                {
                    "id": "1",
                    "name": "FMC_USB_ORDERED",
                    "sheet": 1,
                    "block": "Core_And_USB",
                    "pins": caller_pin_order,
                    "preserve_pin_order": True,
                },
                {
                    "id": "2",
                    "name": "PWR",
                    "sheet": 1,
                    "block": "Core_And_USB",
                    "pins": ["1", "2"],
                    "power": True,
                },
            ]
        },
        "parts": [
            {
                "id": "U1",
                "mpn": "CUSTOM_SOC_6L",
                "value": "CUSTOM_SOC_6L",
                "pin_defs": u1_pin_defs,
                "footprint": {"name": "FP_CUSTOM_SOC_8P", "designator": "U", "pads": u1_pads, "outline": [-20, -30, 220, 30]},
                "pins": {
                    "42": "BUCK_SW_3V3",
                    "43": "RF_ANT_50R",
                    "11": "FMC_A0",
                    "12": "FMC_A1",
                    "5": "USB_DP",
                    "6": "USB_DM",
                    "1": "VDD3V3",
                    "2": "GND",
                },
            },
            {"id": "R1", "value": "33R", "pins": {"1": "USB_DP", "2": "USB_DM"}},
            {"id": "R2", "value": "33R", "pins": {"1": "BUCK_SW_3V3", "2": "RF_ANT_50R"}},
            {"id": "R3", "value": "10k", "pins": {"1": "FMC_A0", "2": "VDD3V3"}},
            {"id": "R4", "value": "10k", "pins": {"1": "FMC_A1", "2": "GND"}},
        ],
    }

    out_dir = tmp_path / "proj_v52"
    res = sch_builder.build_schematic_from_spec(spec, out_dir, use_client_lib=False, auto_hydrate=False)
    assert res["structural_ok"] is True, res

    saved_spec = json.loads((out_dir / "agent_sch_spec.json").read_text(encoding="utf-8"))
    assert saved_spec["board"]["layers"] == 6
    assert saved_spec["board"]["stackup"] == "JLC06161H-3313"
    # Default passive package for 6L board is 0402
    r1_saved = next(p for p in saved_spec["parts"] if p["id"] == "R1")
    assert "0402" in str(r1_saved.get("footprint") or "").upper()

    docs = load_project_docs(out_dir)
    pcb = parse_pcb_from_docs(docs)
    copper_lids = [lid for lid in pcb.layers if lid in {1, 2} or 15 <= lid <= 44]
    assert len(copper_lids) >= 6, f"Expected >=6 copper layers in PCB, got {sorted(pcb.layers)}"

    # Native ATTR key="NET" emitted for intra-block USB_DP / USB_DM / BUCK_SW_3V3 / RF_ANT_50R
    net_attr_vals: set[str] = set()
    for doc in docs:
        if doc.doc_type == "SCH_PAGE":
            for _, rtype, body in doc.records.values():
                if rtype == "ATTR" and body.get("key") == "NET" and body.get("value"):
                    net_attr_vals.add(str(body["value"]))
    for expected_net in ("USB_DP", "USB_DM", "BUCK_SW_3V3", "RF_ANT_50R"):
        assert expected_net in net_attr_vals, f"Intra-block named net '{expected_net}' lost native NET attr: {net_attr_vals}"

    # Verify preserve_pin_order in auto_split_multi_unit_parts emits exact order + monotonic JS groups
    dp_in = [{
        "id": "U1",
        "name": "SOC",
        "value": "SOC",
        "symbol": {"name": "SYM_U1", "designator": "U", "pins": [f"{k}:{v}" for k, v in u1_pin_defs.items()]},
        "footprint": {"auto": "QFP48"},
        "pins": {k: "NC" for k in u1_pin_defs},
    }]
    split_parts, _, _ = sch_topology_layout.auto_split_multi_unit_parts(
        dp_in,
        [{"title": "Core_And_USB", "sheet": 1, "parts": ["U1"]}],
        unit_groups=spec["schematic_units"],
    )
    u1_unit1 = split_parts[0]["units"][0]
    assert list(u1_unit1["pins"].keys()) == caller_pin_order
    assert u1_unit1["pinOrder"] == caller_pin_order
    assert "groups" in u1_unit1 and len(u1_unit1["groups"]) == 3
    flattened_groups = [p for g in u1_unit1["groups"] for p in g["pins"].keys()]
    assert flattened_groups == caller_pin_order


def test_v52_sch_topology_rk3588_truncation_diode_boxes_shunts_and_grid10() -> None:
    # 1. RK3588 105-char pin name truncation (S2 P1-2)
    long_pin = (
        "I2S1_SDO0_M1/CPU_BIG0_AVS/PCIE20X1_2_CLKREQn_M1/UART6_TX_M2/"
        "SPI4_MOSI_M2/PWM10_M2/CAN2_TX_M1/GPIO0_D1_u"
    )
    assert len(long_pin) > 100
    short = sch_topology_layout.truncate_mux_pin_name(long_pin, max_len=28)
    assert len(short) <= 28
    assert "I2S1_SDO0_M1" in short and "GPIO0_D1" in short

    # 2. Series power diode horizontal + VIN_/VBUS_/VBAT_ power recognition (S2 P1-3)
    for rail in ("VIN_12V", "VIN_24V", "VBUS", "VBUS_5V", "VBUS_IN", "VBAT", "VBAT_3V7"):
        assert sch_builder._is_power_up_net(rail) is True
    for non_rail in ("VBUS_C1", "VBUS_F1", "VIN_P", "VIN_N"):
        assert sch_builder._is_power_up_net(non_rail) is False

    diode_parts = [
        {
            "id": "D1",
            "symbol": "DIODE",
            "pins": {"1": "VIN_12V", "2": "VIN_PROT_NODE"},
            "name": "SS510C",
            "value": "SS510C",
        },
        {
            "id": "C1",
            "symbol": "CAP",
            "pins": {"1": "VIN_12V", "2": "GND"},
            "name": "10uF",
            "value": "10uF",
        },
    ]
    sch_place_d, _ = sch_topology_layout.plan_landscape_bento_placements(
        diode_parts,
        [{"title": "DDR4_VDDQ_DECOUPLING_BANK_01", "sheet": 1, "parts": ["D1", "C1"]}],
        is_power_up_fn=sch_builder._is_power_up_net,
        is_gnd_down_fn=sch_builder._is_gnd_down_net,
    )
    assert sch_place_d["D1"][2] in (0, 180), f"Series diode D1 must stay horizontal, got rot={sch_place_d['D1'][2]}"
    assert sch_place_d["C1"][2] in (90, 270), "Shunt cap C1 must remain vertical"

    # 3. Shunt slot overlap guard across mixed passive orientations (kills C214/C215 overlap)
    mixed_parts = [
        {
            "id": "U1",
            "symbol": {"name": "SYM_U1", "pins": ["1:A", "2:B", "3:C", "4:D"]},
            "pins": {"1": "SIG_A", "2": "SIG_B", "3": "SIG_C", "4": "GND"},
        },
        {"id": "C214", "symbol": "CAP", "pins": {"1": "SIG_A", "2": "GND"}},
        {"id": "C215", "symbol": "CAP", "pins": {"1": "SIG_B", "2": "GND"}},
        {"id": "C216", "symbol": "CAP", "pins": {"1": "SIG_C", "2": "GND"}},
    ]
    sch_place_m, _ = sch_topology_layout.plan_landscape_bento_placements(
        mixed_parts,
        [{"title": "Mixed_Shunts", "sheet": 1, "parts": ["U1", "C214", "C215", "C216"]}],
        is_power_up_fn=sch_builder._is_power_up_net,
        is_gnd_down_fn=sch_builder._is_gnd_down_net,
        forced_rotations={"C214": 0, "C215": 270, "C216": 0},
        compact_sections=True,
    )
    flat_m = sch_topology_layout._expand_flat_parts(mixed_parts)
    boxes_m: list[tuple[str, tuple[float, float, float, float]]] = []
    for ref, (px, py, prot) in sch_place_m.items():
        w, h = sch_topology_layout._estimate_part_size(flat_m[ref], int(prot), compact=True)
        boxes_m.append((ref, (px - w / 2.0, py - h / 2.0, px + w / 2.0, py + h / 2.0)))
    for i in range(len(boxes_m)):
        for j in range(i + 1, len(boxes_m)):
            ra, ba = boxes_m[i]
            rb, bb = boxes_m[j]
            ov = min(ba[2], bb[2]) > max(ba[0], bb[0]) + 0.5 and min(ba[3], bb[3]) > max(ba[1], bb[1]) + 0.5
            assert not ov, f"Mixed-orientation parts {ra} and {rb} overlapped: {ba} vs {bb}"

    # 4. Dashed-box min width >= title_text_width + 30 (S2 P1-4) AND 10-unit grid flag snapping (NETOBJECTONGRID)
    long_title = "DDR4_VDDQ_DECOUPLING_CAPACITOR_BANK"
    geom_half_grid = [
        {
            "ref": "C99",
            "sheet": 1,
            "place": [205.0, 205.0, 270],
            "bbox": {"x1": -20, "y1": -10, "x2": 20, "y2": 10},
            "pins": [
                {"num": "1", "name": "1", "net": "VDD3V3", "sheetAt": [205.0, 225.0]},
                {"num": "2", "name": "2", "net": "GND", "sheetAt": [205.0, 185.0]},
            ],
        }
    ]
    _, flags_out, _, frames_out, _ = sch_topology_layout.route_datasheet_schematic_wires(
        geom_half_grid,
        [{"title": long_title, "sheet": 1, "parts": ["C99"]}],
        {"VDD3V3": "up", "GND": "down"},
        is_power_up_fn=sch_builder._is_power_up_net,
        is_gnd_down_fn=sch_builder._is_gnd_down_net,
        compact_frames=True,
    )
    fbox = frames_out["1"]
    min_req_w = sch_topology_layout._estimate_title_text_width(long_title, compact=True) + 30.0
    assert (fbox[2] - fbox[0]) >= min_req_w, f"Frame width {fbox[2] - fbox[0]} < title+30 ({min_req_w})"
    assert len(flags_out) == 2
    for fl in flags_out:
        fx, fy = fl["at"]
        assert abs(fx % 10.0) < 0.05 and abs(fy % 10.0) < 0.05, f"Off-10-grid flag {fl}"


def test_v52_carbon_decomposer_tiny_orphans_and_usbc_no_fuse_diode() -> None:
    # A. carbon_decomposer auto-wraps/chunks tiny_orphans so row width <= 1200 (S1 PP-NEW-5)
    orphan_parts: list[dict[str, Any]] = []
    orphan_ids: list[str] = []
    for i in range(1, 21):
        rid = f"R{i}"
        orphan_ids.append(rid)
        orphan_parts.append(
            {
                "id": rid,
                "symbol": "RES",
                "name": "10k",
                "value": "10k",
                "pins": {"1": "VDD3V3", "2": f"LONG_BUS_SIGNAL_{i:02d}"},
            }
        )
    subblocks = carbon_decomposer.decompose_carbon_subblocks(
        orphan_parts,
        [{"title": "Misc_Pullups", "sheet": 1, "parts": orphan_ids}],
    )
    assert len(subblocks) >= 3, f"Expected 20 long-net tiny orphans to chunk into >=3 rows, got {len(subblocks)}"
    for sb in subblocks:
        assert len(sb["parts"]) <= 8, f"Chunk too wide ({len(sb['parts'])} parts): {sb['title']}"

    # B. carbon_topologies _detect_usbc_entry with f_ref=None + series diode D1 + input caps_raw (S1 PP-NEW-6)
    usbc_parts = {
        "J1": {
            "id": "J1",
            "ref_prefix": "J",
            "mpn": "TYPE-C-31-M-12",
            "value": "TYPE-C-31-M-12",
            "pin_count": 16,
            "is_two_pin": False,
            "pins": {
                "A1B12": "GND",
                "B1A12": "GND",
                "A4B9": "VBUS_RAW",
                "B4A9": "VBUS_RAW",
                "A5": "USB_CC1",
                "B5": "USB_CC2",
                "A6": "USB_DP",
                "B6": "USB_DP",
                "A7": "USB_DM",
                "B7": "USB_DM",
                "S1": "GND",
                "S2": "GND",
            },
        },
        "R1": {"id": "R1", "ref_prefix": "R", "mpn": "5.1k", "value": "5.1k", "pin_count": 2, "is_two_pin": True, "pins": {"1": "USB_CC1", "2": "GND"}},
        "R2": {"id": "R2", "ref_prefix": "R", "mpn": "5.1k", "value": "5.1k", "pin_count": 2, "is_two_pin": True, "pins": {"1": "USB_CC2", "2": "GND"}},
        "C1": {"id": "C1", "ref_prefix": "C", "mpn": "100nF", "value": "100nF", "pin_count": 2, "is_two_pin": True, "pins": {"1": "VBUS_RAW", "2": "GND"}},
        "C2": {"id": "C2", "ref_prefix": "C", "mpn": "10uF", "value": "10uF", "pin_count": 2, "is_two_pin": True, "pins": {"1": "VBUS_RAW", "2": "GND"}},
        "D1": {"id": "D1", "ref_prefix": "D", "mpn": "B5819W", "value": "B5819W", "pin_count": 2, "is_two_pin": True, "pins": {"1": "VBUS_RAW", "2": "VCC5V"}},
        "C3": {"id": "C3", "ref_prefix": "C", "mpn": "22uF", "value": "22uF", "pin_count": 2, "is_two_pin": True, "pins": {"1": "VCC5V", "2": "GND"}},
    }
    res_usbc = carbon_topologies.carbon_block_layout(usbc_parts)
    assert res_usbc is not None, "_detect_usbc_entry failed to match no-fuse diode USB-C entry"
    layout_u, topo_u = res_usbc
    assert topo_u["kind"] == "usbc_entry"
    assert topo_u["f_ref"] is None and topo_u["d_ref"] == "D1"
    # Input caps C1/C2 MUST sit strictly to the LEFT of diode D1 (never across D1's body!)
    assert layout_u["C1"][0] < layout_u["D1"][0], f"C1 ({layout_u['C1']}) must be left of D1 ({layout_u['D1']})"
    assert layout_u["C2"][0] < layout_u["D1"][0], f"C2 ({layout_u['C2']}) must be left of D1 ({layout_u['D1']})"
    assert layout_u["C3"][0] > layout_u["D1"][0], f"Output C3 ({layout_u['C3']}) must be right of D1 ({layout_u['D1']})"
