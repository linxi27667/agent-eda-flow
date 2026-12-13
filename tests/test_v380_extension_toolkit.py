"""Regression tests for `v3.8.0` EasyEDA Pro Companion Extension hardware engineering toolkit."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_CORE_JS = REPO_ROOT / "extension" / "iframe" / "app_core.js"


def _run_core_js(expr: str) -> dict:
    script = f"""
const Core = require({json.dumps(str(APP_CORE_JS))});
const result = (() => {{
{expr}
}})();
console.log(JSON.stringify(result));
"""
    proc = subprocess.run(
        ["node", "-e", script],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return json.loads(proc.stdout)


def test_v380_net_classifier_rules_and_signal_exclusions() -> None:
    """Net classifier detects USB 90Ω, MIPI/ETH/CAN 100Ω, RF 50Ω, power rails & equal-length groups without misclassifying `_EN`/`_FB`/`_SW`."""
    res = _run_core_js(
        """
        return Core.classifyNetsForRules([
            "GND", "AGND", "VDD_3V3", "VDD_HP", "+5V",
            "VDD_3V3_EN", "VDD_3V3_FB", "VDD_3V3_SW", "VDD_HP_PG",
            "USB1_DP", "USB1_DN", "USB_OTG_D+", "USB_OTG_D-",
            "MIPI_CSI_D0_P", "MIPI_CSI_D0_N", "MIPI_CSI_D1_P", "MIPI_CSI_D1_N",
            "MIPI_CSI_CLK_P", "MIPI_CSI_CLK_N",
            "CANH", "CANL", "RS485_A", "RS485_B",
            "WIFI_ANT", "RF_2G4",
            "QSPI_D0", "QSPI_D1", "QSPI_D2", "QSPI_D3", "QSPI_CLK",
            "$1N42"
        ]);
        """
    )
    assert len(res["usb90Pairs"]) == 2
    assert len(res["diff100Pairs"]) == 5  # 3 MIPI + CAN + RS485
    assert set(res["rf50Nets"]) == {"WIFI_ANT", "RF_2G4"}
    assert set(res["powerNets"]) == {"VDD_3V3", "VDD_HP", "+5V"}
    for bad in ("VDD_3V3_EN", "VDD_3V3_FB", "VDD_3V3_SW", "VDD_HP_PG"):
        assert bad not in res["powerNets"]
    eq_names = {g["name"] for g in res["eqGroups"]}
    assert "EQ_MIPI_CSI" in eq_names
    assert "EQ_QSPI_FLASH" in eq_names


def test_v380_outline_bbox_and_collision_free_gnd_stitch_planner() -> None:
    """Outline extractor handles ['R', ...] & tokenized polylines, and GND stitch planner avoids pads/vias/tracks/corners."""
    res = _run_core_js(
        """
        const bbox = Core.extractOutlineBBox([["R", 0, 2800, 3900, 2800, 0, 0]], []);
        const obs = {
            pads: [{ x: 300, y: 75, r: 30 }, { x: 1000, y: 1000, r: 35 }],
            vias: [{ x: 550, y: 75, r: 15 }],
            lines: [{ x1: 200, y1: 1500, x2: 3700, y2: 1500, hw: 8 }],
            keepouts: [{ minX: 1800, minY: 1800, maxX: 2200, maxY: 2200 }]
        };
        const plan = Core.planGndStitchVias(bbox, obs, {
            pitchMil: 250, edgeInsetMil: 75, cornerKeepoutMil: 150,
            clearanceMil: 18, includeInterior: true, interiorPitchMil: 300
        });
        // Verify every planned via respects clearance from the blocked pad at (300, 75) & keepout box
        const hitPad = plan.vias.some(v => Math.hypot(v.x - 300, v.y - 75) < 55);
        const hitKo = plan.vias.some(v => v.x >= 1780 && v.x <= 2220 && v.y >= 1780 && v.y <= 2220);
        return { bbox, perimeterCount: plan.perimeterCount, interiorCount: plan.interiorCount, hitPad, hitKo };
        """
    )
    assert abs(res["bbox"]["widthMm"] - 99.06) < 0.1
    assert abs(res["bbox"]["heightMm"] - 71.12) < 0.1
    assert res["perimeterCount"] >= 20
    assert res["interiorCount"] >= 20
    assert res["hitPad"] is False
    assert res["hitKo"] is False


def test_v380_schematic_typo_detector_hardware_checks_and_board_pins_h() -> None:
    """Schematic analyzer catches Levenshtein<=2 typos, shorted Type-C CC, missing I2C pull-up, and emits valid C11 board_pins.h."""
    res = _run_core_js(
        """
        const comps = [
            {
                designator: "U1", pid: "pU1", name: "ESP32-P4", value: "ESP32-P4", lcsc: "C123456", footprint: "QFN104",
                pins: [
                    { number: "1", name: "VDD", net: "VDD_3V3" },
                    { number: "2", name: "GND", net: "GND" },
                    { number: "3", name: "GPIO1", net: "UART1_TX" },
                    { number: "4", name: "GPIO2", net: "I2C0_SDA" },
                    { number: "5", name: "GPIO3", net: "I2C0_SCL" },
                    { number: "6", name: "GPIO4", net: "SPI_MOSI" }
                ]
            },
            {
                designator: "U2", pid: "pU2", name: "CH343P", value: "CH343P", lcsc: "C2845340", footprint: "ESSOP10",
                pins: [
                    { number: "1", name: "RXD", net: "UART1_TXD" },
                    { number: "2", name: "SDA", net: "I2C0_SDA" },
                    { number: "3", name: "SCL", net: "I2C0_SCL" },
                    { number: "4", name: "MOSI", net: "SPI_MOSI" }
                ]
            },
            {
                designator: "CN1", pid: "pCN1", name: "TYPE-C-16P", value: "TYPE-C-16P", lcsc: "", footprint: "USB-C-SMD",
                pins: [
                    { number: "A5", name: "CC1", net: "USB_CC_SHORT" },
                    { number: "B5", name: "CC2", net: "USB_CC_SHORT" }
                ]
            }
        ];
        const analysis = Core.analyzeSchematicData(comps);
        const header = Core.generateBoardPinsArtifacts("U1", "ESP32-P4", comps[0].pins);
        const silk = Core.auditSilkscreenItems([
            { pid: "s1", text: "R1", rotation: 180, fontSize: 30, lineWidth: 5 },
            { pid: "s2", text: "C1", rotation: 0, fontSize: 18, lineWidth: 3.0 },
            { pid: "s3", text: "U1", rotation: 90, fontSize: 35, lineWidth: 5 }
        ], { minFontMil: 22, minStrokeMil: 3.8 });
        return { analysis, header, silk };
        """
    )
    typos = res["analysis"]["suspectedTypos"]
    assert any(
        {t["hangingNet"], t["candidateNet"]} == {"UART1_TX", "UART1_TXD"} for t in typos
    ), typos
    hw_rules = {w["rule"] for w in res["analysis"]["hardwareWarnings"]}
    assert "TYPEC_CC_SHORTED" in hw_rules
    assert "I2C_MISSING_PULLUP" in hw_rules
    assert len(res["analysis"]["missingLcsc"]) == 1
    assert '#define PIN_UART1_TX' in res["header"]["headerCode"]
    assert res["header"]["signalCount"] == 4
    silk_kinds = {(s["pid"], s["kind"]) for s in res["silk"]}
    assert ("s1", "UPSIDE_DOWN") in silk_kinds
    assert ("s2", "TINY_FONT") in silk_kinds
    assert not any(s["pid"] == "s3" for s in res["silk"])


def test_v380_parse_easyeda_v4_netlist_json() -> None:
    """Parser reads EasyEDA Pro V4.1.128 `sch_Netlist.getNetlist()` JSON (`components.*.props` + `pinInfoMap`)."""
    res = _run_core_js(
        """
        const sample = JSON.stringify({
            version: "2.0.0",
            components: {
                gge1: {
                    props: { Designator: "CN1", Name: "PWR_24V", Value: "24V_IN", "Supplier Part": "C8465", FootprintName: "HDR_2P", "Add into BOM": "yes" },
                    pinInfoMap: {
                        "1": { number: "1", name: "VDD24V", net: "VDD24V" },
                        "2": { number: "2", name: "GND", net: "GND" }
                    }
                },
                gge2: {
                    props: { Designator: "R1", Name: "RES", Value: "100kΩ", "Supplier Part": "C25803", FootprintName: "R0603", "Add into BOM": "yes" },
                    pinInfoMap: {
                        "1": { number: "1", name: "1", net: "VDD24V" },
                        "2": { number: "2", name: "2", net: "MCU_ADC0" }
                    }
                }
            }
        });
        const pidMap = new Map([["CN1", "pid_cn1"], ["R1", "pid_r1"]]);
        return Core.parseEasyEdaNetlistJson(sample, pidMap);
        """
    )
    assert len(res) == 2
    assert res[0]["designator"] == "CN1"
    assert res[0]["pid"] == "pid_cn1"
    assert res[0]["lcsc"] == "C8465"
    assert res[0]["pins"][0]["net"] == "VDD24V"
    assert res[1]["pins"][1]["net"] == "MCU_ADC0"


def test_v380_extension_readme_no_raw_latex_and_v4_menu_path() -> None:
    """Extension README must not contain unrendered LaTeX `$...$` (EasyEDA Pro doesn't render KaTeX) and must document V4 menu path."""
    txt = (REPO_ROOT / "extension" / "README.md").read_text(encoding="utf-8")
    assert "$\\Delta" not in txt
    assert "高级(A)" in txt and "扩展管理器(E)" in txt
